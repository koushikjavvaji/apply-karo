"""One function, `ask_json`, that returns schema-valid JSON from Claude.

Backends:
  - "cli": the local `claude` CLI in headless mode -> uses your Claude subscription, no API key.
  - "api": Anthropic API (set ANTHROPIC_API_KEY in .env).
  - "auto": api if a key is present, else cli.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from . import config

API_MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5",
              "fable": "claude-fable-5-2"}

# Test hook: tests set this to a callable(system, prompt, schema, model) -> dict
FAKE = None


class LLMError(RuntimeError):
    pass


def backend() -> str:
    b = config.load_settings().get("llm_backend", "auto")
    if b == "auto":
        return "api" if config.env("ANTHROPIC_API_KEY") else "cli"
    return b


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
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout,
                          cwd=str(config.DATA), env=env)
    if proc.returncode != 0 and not proc.stdout.strip():
        raise LLMError(f"claude CLI failed ({proc.returncode}): {proc.stderr[-500:]}")
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise LLMError(f"claude CLI returned non-JSON: {proc.stdout[:300]}") from e
    if out.get("is_error"):
        raise LLMError(f"claude CLI error: {str(out.get('result'))[:300]}")
    if isinstance(out.get("structured_output"), dict):
        return out["structured_output"]
    try:
        return json.loads(out.get("result") or "")
    except json.JSONDecodeError as e:
        raise LLMError(f"No structured output: {str(out)[:300]}") from e


def _ask_api(system: str, prompt: str, schema: dict, model: str, timeout: int) -> dict:
    import anthropic

    client = anthropic.Anthropic(api_key=config.env("ANTHROPIC_API_KEY"), timeout=timeout)
    resp = client.messages.create(
        model=API_MODELS.get(model, model),
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": prompt}],
        tools=[{"name": "respond", "description": "Return the answer.", "input_schema": schema}],
        tool_choice={"type": "tool", "name": "respond"},
    )
    for block in resp.content:
        if block.type == "tool_use":
            return block.input
    raise LLMError("API returned no tool_use block")


def ask_json(system: str, prompt: str, schema: dict, model: str = "haiku",
             retries: int = 2, timeout: int = 240) -> dict:
    if FAKE is not None:
        return FAKE(system, prompt, schema, model)
    fn = _ask_api if backend() == "api" else _ask_cli
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return fn(system, prompt, schema, model, timeout)
        except (LLMError, subprocess.TimeoutExpired, Exception) as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (attempt + 1))
    raise LLMError(f"LLM failed after {retries + 1} attempts: {last}")


def map_parallel(fn, items: list, workers: int = 4) -> list:
    """Run fn over items concurrently; keeps order; exceptions are returned, not raised."""
    def safe(x):
        try:
            return fn(x)
        except Exception as e:  # noqa: BLE001
            return e
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(safe, items))
