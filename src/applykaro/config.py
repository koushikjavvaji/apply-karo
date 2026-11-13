"""Paths, environment and user settings for Apply Karo."""
from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(os.environ.get("APPLYKARO_HOME", Path(__file__).resolve().parents[2]))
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
    ],
    # LLM: "auto" uses ANTHROPIC_API_KEY if set, else the local `claude` CLI (your subscription)
    "llm_backend": "auto",
    "model_fast": "haiku",
    "model_smart": "opus",
    "resume_file": "resume.pdf",
}


def load_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        try:
            s.update(json.loads(SETTINGS_FILE.read_text()))
        except json.JSONDecodeError:
            pass
    return s


def save_settings(s: dict) -> None:
    SETTINGS_FILE.write_text(json.dumps(s, indent=2, ensure_ascii=False))


def set_env_var(name: str, value: str) -> None:
    """Upsert KEY=value into .env (kept local, gitignored)."""
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    out, found = [], False
    for line in lines:
        if line.split("=", 1)[0].strip() == name:
            out.append(f"{name}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{name}={value}")
    ENV_FILE.write_text("\n".join(out) + "\n")
    os.environ[name] = value
