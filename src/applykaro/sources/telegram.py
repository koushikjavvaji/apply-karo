"""Telegram source: reads your job groups/channels via the official MTProto API (Telethon)."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

from .. import config
from ..prefilter import job_signal

LOGIN_HELP = """
=== Apply Karo: Telegram one-time login ===
1. Open https://my.telegram.org  -> log in with your phone number
2. Click "API development tools" -> create an app (any name, e.g. applykaro, platform: Desktop)
3. Copy the api_id (number) and api_hash (long hex string) below.
Telegram will then send a login code to your Telegram app.
"""


def _client():
    from telethon import TelegramClient

    api_id = config.env("TELEGRAM_API_ID")
    api_hash = config.env("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise RuntimeError("Telegram not configured. Run: uv run applykaro telegram-login")
    return TelegramClient(str(config.TELEGRAM_SESSION), int(api_id), api_hash)


def login() -> None:
    print(LOGIN_HELP)
    api_id = config.env("TELEGRAM_API_ID") or input("api_id: ").strip()
    api_hash = config.env("TELEGRAM_API_HASH") or input("api_hash: ").strip()
    if not re.fullmatch(r"\d+", api_id) or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise SystemExit("api_id must be digits and api_hash 32 hex chars. Try again.")
    config.set_env_var("TELEGRAM_API_ID", api_id)
    config.set_env_var("TELEGRAM_API_HASH", api_hash)

    async def run():
        client = _client()
        await client.start()  # prompts for phone, code, and 2FA password if set
        me = await client.get_me()
        print(f"\nLogged in as {me.first_name} (@{me.username}). Session saved locally.")
        print("Scanning your groups and channels for job posts (takes ~1 minute)...\n")
        chats = await discover_job_chats(client)
        await client.disconnect()
        s = config.load_settings()
        s["telegram_chats"] = chats
        config.save_settings(s)
        if chats:
            print(f"Found {len(chats)} job-looking chats (edit anytime in the dashboard):")
            for c in chats:
                print(f"  - {c['title']}  ({c['hits']} job-like posts of last {c['scanned']})")
        else:
            print("No job-looking chats found. You can pick chats later in the dashboard Settings.")
        print("\nAll set. You can go to sleep now :)")

    asyncio.run(run())


async def discover_job_chats(client, sample: int = 40, min_hits: int = 3) -> list[dict]:
    found = []
    async for d in client.iter_dialogs(limit=400):
        if d.is_user:
            continue  # only groups / channels
        hits, scanned = 0, 0
        try:
            async for m in client.iter_messages(d.entity, limit=sample):
                if m.message:
                    scanned += 1
                    if job_signal(m.message) >= 2:
                        hits += 1
        except Exception:
            continue
        if hits >= min_hits:
            found.append({"id": d.id, "title": d.name, "hits": hits, "scanned": scanned})
    found.sort(key=lambda c: -c["hits"])
    return found


async def list_all_chats() -> list[dict]:
    client = _client()
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Telegram session expired. Run: uv run applykaro telegram-login")
    out = []
    async for d in client.iter_dialogs(limit=400):
        if not d.is_user:
            out.append({"id": d.id, "title": d.name})
    await client.disconnect()
    return out


def _msg_link(entity, msg_id: int) -> str:
    username = getattr(entity, "username", None)
    if username:
        return f"https://t.me/{username}/{msg_id}"
    eid = getattr(entity, "id", None)
    return f"https://t.me/c/{eid}/{msg_id}" if eid else ""


async def _fetch(chats: list[dict], since: datetime) -> list[dict]:
    client = _client()
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Telegram session expired. Run: uv run applykaro telegram-login")
    items = []
    for c in chats:
        try:
            entity = await client.get_entity(c["id"])
        except Exception as e:  # left the group, etc.
            print(f"[telegram] skip {c.get('title')}: {e}")
            continue
        async for m in client.iter_messages(entity, limit=500):
            if m.date < since:
                break
            text = m.message or ""
            if not text.strip():
                continue
            # pull hidden hyperlinks (text_url entities) into the text so links are not lost
            urls = []
            for ent in m.entities or []:
                url = getattr(ent, "url", None)
                if url:
                    urls.append(url)
            if urls:
                text += "\n\nLinks: " + " ".join(urls)
            items.append({
                "source": "telegram",
                "source_ref": f"tg:{c['id']}:{m.id}",
                "channel": c.get("title", ""),
                "posted_at": m.date.isoformat(),
                "url": _msg_link(entity, m.id),
                "text": text,
            })
    await client.disconnect()
    return items


def fetch(settings: dict) -> list[dict]:
    chats = settings.get("telegram_chats") or []
    if not chats:
        return []
    since = datetime.now(timezone.utc) - timedelta(hours=settings.get("telegram_lookback_hours", 36))
    return asyncio.run(_fetch(chats, since))
