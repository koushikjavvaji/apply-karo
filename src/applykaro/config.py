"""Paths, environment and user settings for Apply Karo."""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from pathlib import Path

from dotenv import load_dotenv

# Cloud mode (Vercel): code is read-only, only /tmp is writable and nothing persists between invocations.
# Persistent state lives in the database (Turso); see store_get/store_put.
CLOUD = bool(os.environ.get("VERCEL")) or os.environ.get("APPLYKARO_CLOUD") == "1"
ROOT = (Path("/tmp/applykaro") if CLOUD and not os.environ.get("APPLYKARO_HOME")
        else Path(os.environ.get("APPLYKARO_HOME") or Path(__file__).resolve().parents[2])).expanduser().resolve()
DATA = ROOT / "data"
INBOX = ROOT / "inbox"  # drop WhatsApp exports / text files here
WHATSAPP_DIR = INBOX / "whatsapp"
LOGS = ROOT / "logs"
ENV_FILE = ROOT / ".env"
SETTINGS_FILE = DATA / "settings.json"
DB_FILE = DATA / "applykaro.db"
TELEGRAM_SESSION = DATA / "telegram"  # telethon appends .session
PROFILE_FILE = DATA / "profile.json"

for d in (DATA, INBOX, WHATSAPP_DIR, LOGS):
    d.mkdir(parents=True, exist_ok=True)

load_dotenv(ENV_FILE)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ------------------------------------------------------------------ persistent small files
# Local mode: plain files under ROOT. Cloud mode: rows in the `files` table (base64), because the
# function filesystem is wiped between invocations and differs between instances.

def _path(name: str) -> Path:
    return ROOT / name


def store_get(name: str) -> bytes | None:
    if CLOUD:
        from . import db
        return db.file_get(name)
    p = _path(name)
    try:
        return p.read_bytes() if p.is_file() else None
    except OSError:
        return None


def store_put(name: str, data: bytes) -> None:
    if CLOUD:
        from . import db
        db.file_put(name, data)
        return
    p = _path(name)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


DEFAULT_SETTINGS: dict = {
    # What you are looking for. Used by the pre-filter and the fit scorer.
    "target_roles": [
        "software engineer", "backend engineer", "sde", "full stack",
        "ai engineer", "ml engineer", "genai", "llm", "python developer",
        "java developer", "golang", "node", "platform engineer",
    ],
    "preferred_locations": ["bangalore", "bengaluru", "hyderabad", "remote", "pune", "chennai"],
    "max_experience_years": 3,
    "daily_top_n": 10,
    "followup_after_days": 5,
    "max_followups": 1,
    "telegram_chats": [],  # list of {"id": int, "title": str}
    "telegram_lookback_hours": 36,
    "gmail_alert_senders": [
        "jobalerts-noreply@linkedin.com", "jobs-listings@linkedin.com",
        "messages-noreply@linkedin.com", "notifications-noreply@linkedin.com",
        "naukri", "instahyre", "wellfound", "cutshort",
        "indeed", "hirist", "foundit", "internshala", "unstop",
    ],
    # LLM: "auto" uses ANTHROPIC_API_KEY if set, else the local `claude` CLI (your subscription)
    "llm_backend": "auto",
    "model_fast": "haiku",
    "model_smart": "opus",
    "resume_file": "resume.pdf",
    # OFF by default: when on, the daily run sends top-fit application emails without your click
    "auto_send": {"enabled": False, "min_fit": 80, "max_per_day": 5},
}


_INT_KEYS = {"max_experience_years": (0, 50), "daily_top_n": (1, 200), "followup_after_days": (1, 60),
             "max_followups": (0, 5), "telegram_lookback_hours": (1, 24 * 30)}
_LIST_KEYS = ("target_roles", "preferred_locations", "gmail_alert_senders")


def _coerce(s: dict) -> dict:
    """Settings come from a hand-edited JSON file and a web form: fix types so callers can trust them."""
    for k, (lo, hi) in _INT_KEYS.items():
        v = s.get(k)
        try:
            num = float(v)
            if num != num:  # NaN
                raise ValueError
        except (TypeError, ValueError):
            s[k] = DEFAULT_SETTINGS[k]
            continue
        num = min(max(num, lo), hi)
        s[k] = num if k == "max_experience_years" and num != int(num) else int(num)
    for k in _LIST_KEYS:
        v = s.get(k)
        if isinstance(v, str):
            v = [x for x in re.split(r"[,\n]", v)]
        if not isinstance(v, list):
            v = copy.deepcopy(DEFAULT_SETTINGS[k])
        s[k] = [str(x).strip() for x in v if str(x).strip()]
    a = s.get("auto_send")
    a = dict(a) if isinstance(a, dict) else {}
    try:
        min_fit = min(max(int(a.get("min_fit", 80)), 60), 100)
        max_day = min(max(int(a.get("max_per_day", 5)), 1), 20)
    except (TypeError, ValueError):
        min_fit, max_day = 80, 5
    s["auto_send"] = {"enabled": a.get("enabled") is True, "min_fit": min_fit, "max_per_day": max_day}
    if not isinstance(s.get("telegram_chats"), list):
        s["telegram_chats"] = []
    for k in ("llm_backend", "model_fast", "model_smart", "resume_file"):
        if not isinstance(s.get(k), str) or not s[k].strip():
            s[k] = DEFAULT_SETTINGS[k]
    return s


def load_settings() -> dict:
    s = copy.deepcopy(DEFAULT_SETTINGS)  # deep: callers mutating a list must not change the defaults
    raw = store_get("data/settings.json")
    if raw:
        try:
            saved = json.loads(raw.decode("utf-8"))
            if isinstance(saved, dict):
                s.update(saved)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            pass
    return _coerce(s)


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_settings(s: dict) -> None:
    # atomic: a crash mid-write must not leave half a JSON file (which would silently reset everything)
    store_put("data/settings.json", json.dumps(_coerce(copy.deepcopy(s)), indent=2, ensure_ascii=False).encode("utf-8"))


def set_env_var(name: str, value: str) -> None:
    """Upsert KEY=value into .env (kept local, gitignored, owner-only permissions)."""
    if CLOUD:
        raise RuntimeError(f"{name} is a Vercel environment variable in the cloud version: set it with `vercel env add {name}`")
    value = value.replace("\r", "").replace("\n", "")
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    out, found = [], False
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key == name:
            if not found:
                out.append(f"{name}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{name}={value}")
    _atomic_write(ENV_FILE, "\n".join(out) + "\n", mode=0o600)
    os.environ[name] = value
