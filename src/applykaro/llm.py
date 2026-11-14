"""One function, `ask_json`, that returns schema-valid JSON from Claude.

Backends:
  - "cli": the local `claude` CLI in headless mode -> uses your Claude subscription, no API key.
  - "api": Anthropic API (set ANTHROPIC_API_KEY in .env).
  - "gateway": Vercel AI Gateway (cloud version; AI_GATEWAY_API_KEY, or the deployment's OIDC token).
  - "free": no-card free APIs, OpenAI-compatible: Groq (GROQ_API_KEY), then Google Gemini (GEMINI_API_KEY).
  - "auto": free if a free key is present in the cloud, else gateway in the cloud, else api/cli locally.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import config

API_MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5",
              "fable": "claude-fable-5-2"}
# AI Gateway IDs (from https://ai-gateway.vercel.sh/v1/models)
GATEWAY_MODELS = {"haiku": "anthropic/claude-haiku-5.5", "sonnet": "anthropic/claude-sonnet-5.5",
                  "opus": "anthropic/claude-opus-5.5", "fable": "anthropic/claude-fable-5.2"}
GATEWAY_URL = "https://ai-gateway.vercel.sh"

# No-card free providers (OpenAI-compatible chat completions). Models are env-overridable because free
# catalogs change often: FREE_MODEL_FAST / FREE_MODEL_SMART (per provider: GROQ_MODEL_*, GEMINI_MODEL_*).
FREE_PROVIDERS = [
    # Groq free tier: 1000 requests/day and 8000 tokens/minute PER MODEL, so sorting and writing use
    # different models to get two separate per-minute budgets.
    # Model lists are tried in order; on a per-minute limit the next model is used at once (separate budget).
    {"name": "groq", "key": "GROQ_API_KEY", "url": "https://api.groq.com/openai/v1",
     "fast": "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b",
     "smart": "qwen/qwen3.8-27b,openai/gpt-oss-120b"},
    {"name": "gemini", "key": "GEMINI_API_KEY", "url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "fast": "gemini-flash-lite-latest", "smart": "gemini-flash-latest"},
]
OIDC_TOKEN: dict = {"value": ""}  # set by the web app from the x-vercel-oidc-token request header

# Test hook: tests set this to a callable(system, prompt, schema, model) -> dict
FAKE = None


class LLMError(RuntimeError):
    pass


class LLMFatal(LLMError):
    """Retrying will not help (not logged in, usage limit reached, CLI missing)."""


class LLMRateLimited(LLMError):
    """429/529/overloaded: retry after a longer pause."""


class LLMModelUnavailable(LLMError):
    """The model isn't covered (free tier subset) or credit/budget ran out: try the cheap model instead."""


class LLMTimeout(LLMError):
    """The call ran past its timeout (retried once only: the same prompt usually times out again)."""


# Cap concurrent model calls across all threads (each CLI call is a separate node process; the subscription
# has concurrency limits). Nested map_parallel calls share this cap.
MAX_CONCURRENT = int(os.environ.get("APPLYKARO_LLM_CONCURRENCY", "4"))
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)

_FATAL = re.compile(r"(?i)(usage limit|limit reached|hit your .{0,30}limit|\d+-hour limit|weekly limit|\bresets\b|"
                    r"/login|not logged in|invalid api key|authentication|unauthori[sz]ed|credit balance|billing|"
                    r"permission denied|organization has been disabled)")

# Circuit breaker: after a fatal error (usage limit, logged out) every call fails fast for a while instead of
# spawning more CLI processes that will fail the same way.
FATAL_COOLDOWN_S = 15 * 60
_fatal: dict = {"until": 0.0, "msg": ""}
_RATE = re.compile(r"(?i)(rate.?limit|\b429\b|\b529\b|overloaded|too many requests|capacity)")


def _classify(msg: str) -> LLMError:
    if _FATAL.search(msg):
        return LLMFatal(msg)
    if _RATE.search(msg):
        return LLMRateLimited(msg)
    return LLMError(msg)


def _parse_json_text(txt: str) -> dict:
    """Model text -> dict; tolerates ```json fences and prose around a single JSON object."""
    t = (txt or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        out = json.loads(t)
    except json.JSONDecodeError:
        a, b = t.find("{"), t.rfind("}")
        if a < 0 or b <= a:
            raise
        out = json.loads(t[a:b + 1])
    if not isinstance(out, dict):
        raise json.JSONDecodeError("not an object", t, 0)
    return out


def _free_providers() -> list[dict]:
    return [p for p in FREE_PROVIDERS if config.env(p["key"])]


def backend() -> str:
    b = config.env("APPLYKARO_LLM_BACKEND") or config.load_settings().get("llm_backend", "auto")
    if b == "auto":
        if config.CLOUD and _free_providers():
            return "free"
        if config.CLOUD or config.env("AI_GATEWAY_API_KEY"):
            return "gateway"
        return "api" if config.env("ANTHROPIC_API_KEY") else "cli"
    return b


def _free_models(p: dict, model: str) -> list[str]:
    tier = "smart" if model in ("sonnet", "opus", "fable") else "fast"
    up = p["name"].upper()
    raw = config.env(f"{up}_MODEL_{tier.upper()}") or config.env(f"FREE_MODEL_{tier.upper()}") or p[tier]
    return [m.strip() for m in raw.split(",") if m.strip()]


def _free_model(p: dict, model: str) -> str:
    return _free_models(p, model)[0]


_RETRY_IN = re.compile(r"(?i)try again in (?:(\d+)m)?([\d.]+)s")


def _retry_after(text: str, headers) -> float:
    """Seconds the provider asks us to wait ('Please try again in 13.19s' / retry-after header)."""
    m = _RETRY_IN.search(text or "")
    if m:
        return int(m.group(1) or 0) * 60 + float(m.group(2))
    try:
        return float(headers.get("retry-after", "")) if headers else 0.0
    except ValueError:
        return 0.0


def _ask_free(system: str, prompt: str, schema: dict, model: str, timeout: int) -> dict:
    """OpenAI-compatible JSON call; tries each configured free provider in order (Groq, then Gemini)."""
    import httpx

    errors = []
    attempts = [(p, m) for p in _free_providers() for m in _free_models(p, model)]
    for p, m in attempts:
        body = {
            "model": m,
            "messages": [
                {"role": "system", "content": system + "\n\nRespond with ONE JSON object only (no prose, no code "
                 "fences) that matches this JSON Schema exactly, including every required key:\n" + json.dumps(schema)},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        if "gpt-oss" in body["model"]:
            body["reasoning_effort"] = "low"  # reasoning tokens count against the per-minute budget
            body["include_reasoning"] = False
        try:
            r = httpx.post(f"{p['url']}/chat/completions", json=body, timeout=timeout,
                           headers={"Authorization": f"Bearer {config.env(p['key'])}"})
        except httpx.TimeoutException as e:
            errors.append(LLMTimeout(f"{p['name']}: timed out"))
            continue
        except httpx.HTTPError as e:
            errors.append(LLMError(f"{p['name']}: {e}"))
            continue
        if r.status_code == 200:
            try:
                txt = r.json()["choices"][0]["message"]["content"]
                return _parse_json_text(txt)
            except (KeyError, IndexError, ValueError, json.JSONDecodeError) as e:
                errors.append(LLMError(f"{p['name']}: bad JSON: {str(e)[:120]}"))
                continue
        msg = f"{p['name']} {m} {r.status_code}: {r.text[:300]}"
        if r.status_code in (401, 403):
            errors.append(LLMFatal(msg))
        elif r.status_code in (429, 500, 502, 503, 529):
            e = LLMRateLimited(msg)
            e.retry_after = _retry_after(r.text, r.headers)
            errors.append(e)  # next model/provider has its own per-minute budget: try it right away
        elif r.status_code in (400, 404) and ("model" in r.text.lower() and ("not found" in r.text.lower()
                                                                          or "decommission" in r.text.lower())):
            errors.append(LLMError(msg))  # model retired from the free catalog: try the next one
        else:
            errors.append(LLMError(msg))
    if not errors:
        raise LLMFatal("no free AI key configured (GROQ_API_KEY or GEMINI_API_KEY)")
    # every provider failed: report the most actionable error (rate limit -> retry later; all auth -> fatal)
    if all(isinstance(e, LLMFatal) for e in errors):
        raise LLMFatal("; ".join(str(e) for e in errors))
    raise next((e for e in errors if isinstance(e, LLMRateLimited)), errors[-1])


def _gateway_key() -> str:
    return config.env("AI_GATEWAY_API_KEY") or config.env("VERCEL_OIDC_TOKEN") or OIDC_TOKEN["value"]


def _claude_bin() -> str:
    path = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    if not os.path.exists(path):
        for cand in ("/opt/homebrew/bin/claude", "/usr/local/bin/claude", os.path.expanduser("~/.claude/local/claude")):
            if os.path.exists(cand):
                return cand
        raise LLMError("`claude` CLI not found. Install Claude Code or set ANTHROPIC_API_KEY.")
    return path


def _ask_cli(system: str, prompt: str, schema: dict, model: str, timeout: int) -> dict:
    cmd = [
        _claude_bin(), "-p", "--model", model, "--output-format", "json",
        "--tools", "", "--no-session-persistence", "--setting-sources", "",
        "--strict-mcp-config", "--system-prompt", system,
        "--json-schema", json.dumps(schema),
    ]
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)  # make sure the CLI uses the subscription login
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout,
                              cwd=str(config.DATA), env=env)
    except subprocess.TimeoutExpired as e:
        raise LLMTimeout(f"claude CLI timed out after {timeout}s") from e
    except OSError as e:
        raise LLMFatal(f"could not start claude CLI: {e}") from e
    if proc.returncode != 0 and not proc.stdout.strip():
        raise _classify(f"claude CLI failed ({proc.returncode}): {proc.stderr[-500:]}")
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise _classify(f"claude CLI returned non-JSON: {proc.stdout[:300]} {proc.stderr[-200:]}") from e
    if not isinstance(out, dict):
        raise LLMError(f"claude CLI returned unexpected output: {str(out)[:300]}")
    if out.get("is_error"):
        raise _classify(f"claude CLI error ({out.get('subtype', '')}): {str(out.get('result'))[:300]}")
    if isinstance(out.get("structured_output"), dict):
        return out["structured_output"]
    try:
        return _parse_json_text(out.get("result") or "")
    except json.JSONDecodeError as e:
        raise LLMError(f"No structured output: {str(out)[:300]}") from e


def _ask_api(system: str, prompt: str, schema: dict, model: str, timeout: int) -> dict:
    import anthropic

    client = anthropic.Anthropic(api_key=config.env("ANTHROPIC_API_KEY"), timeout=timeout, max_retries=0)
    try:
        resp = _api_create(client, system, prompt, schema, model)
    except anthropic.AuthenticationError as e:
        raise LLMFatal(f"API auth failed: {e}") from e
    except (anthropic.RateLimitError, anthropic.InternalServerError) as e:
        raise LLMRateLimited(str(e)[:300]) from e
    except anthropic.APIError as e:
        raise _classify(str(e)[:300]) from e
    for block in resp.content:
        if block.type == "tool_use":
            return block.input
    raise LLMError("API returned no tool_use block")


def _ask_gateway(system: str, prompt: str, schema: dict, model: str, timeout: int) -> dict:
    import anthropic

    key = _gateway_key()
    if not key:
        raise LLMFatal("AI Gateway credentials missing (AI_GATEWAY_API_KEY / Vercel OIDC token)")
    client = anthropic.Anthropic(api_key=key, base_url=GATEWAY_URL, timeout=timeout, max_retries=0)
    try:
        resp = _api_create(client, system, prompt, schema, GATEWAY_MODELS.get(model, model))
    except anthropic.AuthenticationError as e:
        raise LLMFatal(f"AI Gateway auth failed: {e}") from e
    except anthropic.APIStatusError as e:
        msg = str(e)[:400]
        if e.status_code in (402, 403):
            # 403 = model outside the free tier / verification needed; 402 = no credit or budget reached
            raise LLMModelUnavailable(f"AI Gateway {e.status_code}: {msg}") from e
        if e.status_code in (429, 500, 502, 503, 529):
            raise LLMRateLimited(msg) from e
        raise _classify(msg) from e
    except anthropic.APIError as e:
        raise _classify(str(e)[:300]) from e
    for block in resp.content:
        if block.type == "tool_use":
            return block.input
    raise LLMError("AI Gateway returned no tool_use block")


def _api_create(client, system: str, prompt: str, schema: dict, model: str):
    return client.messages.create(
        model=API_MODELS.get(model, model),
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": prompt}],
        tools=[{"name": "respond", "description": "Return the answer.", "input_schema": schema}],
        tool_choice={"type": "tool", "name": "respond"},
    )


def _missing_required(out: dict, schema: dict) -> list[str]:
    return [k for k in schema.get("required", []) if k not in out]


def ask_json(system: str, prompt: str, schema: dict, model: str = "haiku",
             retries: int = 2, timeout: int = 240) -> dict:
    if FAKE is not None:
        return FAKE(system, prompt, schema, model)
    if time.time() < _fatal["until"]:
        raise LLMFatal(f"skipped: earlier call failed fatally ({_fatal['msg'][:200]})")
    b = backend()
    fn = {"api": _ask_api, "gateway": _ask_gateway, "free": _ask_free}.get(b, _ask_cli)
    last: Exception | None = None
    timeouts = 0
    for attempt in range(retries + 1):
        try:
            with _slots:
                out = fn(system, prompt, schema, model, timeout)
            miss = _missing_required(out, schema)
            if miss:
                raise LLMError(f"response missing required keys {miss}")
            return out
        except LLMFatal as e:
            _fatal.update(until=time.time() + FATAL_COOLDOWN_S, msg=str(e))
            raise  # retrying cannot fix login/usage-limit problems; surface it now
        except LLMModelUnavailable as e:
            if "customer_verification_required" in str(e):
                msg = ("AI Gateway needs a card on file to unlock the free monthly credit (no charge unless you buy "
                       "credits): Vercel dashboard -> AI Gateway -> add card.")
            elif model != "haiku":  # free tier / credit: the cheap model usually still works
                return ask_json(system, prompt, schema, model="haiku", retries=retries, timeout=timeout)
            else:
                msg = f"AI Gateway credit used up ({str(e)[:160]}). It comes back with next month's free credit."
            _fatal.update(until=time.time() + FATAL_COOLDOWN_S, msg=msg)
            raise LLMFatal(msg) from e
        except Exception as e:  # noqa: BLE001
            last = e
            timeouts += isinstance(e, LLMTimeout)
            if attempt == retries or timeouts >= 2:
                break
            if isinstance(e, LLMRateLimited):
                wait = getattr(e, "retry_after", 0) or 0
                # provider told us exactly how long (Groq: "try again in 13.2s"); otherwise back off
                time.sleep(min(wait + 1.0, 45) if wait else 20 * (attempt + 1) + random.uniform(0, 10))
            else:
                time.sleep(2 * (attempt + 1) + random.uniform(0, 1))
    raise LLMError(f"LLM failed after {retries + 1} attempts: {last}")


def free_mode() -> bool:
    """Free no-card APIs have small per-minute token limits: callers go sequential and use smaller batches."""
    try:
        return backend() == "free"
    except Exception:  # noqa: BLE001
        return False


def map_parallel(fn, items: list, workers: int = 4) -> list:
    """Run fn over items concurrently; keeps order; exceptions are returned, not raised.

    Model calls inside fn are additionally capped by MAX_CONCURRENT, so nesting cannot overload the account."""
    if not items:
        return []
    workers = 1 if free_mode() else max(1, min(workers, len(items)))
    def safe(x):
        try:
            return fn(x)
        except Exception as e:  # noqa: BLE001
            return e
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(safe, items))
