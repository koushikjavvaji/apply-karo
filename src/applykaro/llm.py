"""One function, `ask_json`, that returns schema-valid JSON from Claude.

Backends:
  - "cli": the local `claude` CLI in headless mode -> uses your Claude subscription, no API key.
  - "api": Anthropic API (set ANTHROPIC_API_KEY in .env).
  - "gateway": Vercel AI Gateway (cloud version; AI_GATEWAY_API_KEY, or the deployment's OIDC token).
  - "auto": gateway in the cloud / with a gateway key, else api if a key is present, else cli.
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


def backend() -> str:
    b = config.load_settings().get("llm_backend", "auto")
    if b == "auto":
        if config.CLOUD or config.env("AI_GATEWAY_API_KEY"):
            return "gateway"
        return "api" if config.env("ANTHROPIC_API_KEY") else "cli"
    return b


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
    fn = {"api": _ask_api, "gateway": _ask_gateway}.get(b, _ask_cli)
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
                time.sleep(20 * (attempt + 1) + random.uniform(0, 10))
            else:
                time.sleep(2 * (attempt + 1) + random.uniform(0, 1))
    raise LLMError(f"LLM failed after {retries + 1} attempts: {last}")


def map_parallel(fn, items: list, workers: int = 4) -> list:
    """Run fn over items concurrently; keeps order; exceptions are returned, not raised.

    Model calls inside fn are additionally capped by MAX_CONCURRENT, so nesting cannot overload the account."""
    if not items:
        return []
    workers = max(1, min(workers, len(items)))
    def safe(x):
        try:
            return fn(x)
        except Exception as e:  # noqa: BLE001
            return e
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(safe, items))
