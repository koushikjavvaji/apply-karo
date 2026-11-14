"""Telegram source: reads your job groups/channels via the official MTProto API (Telethon).

Read-only: never sends, joins or marks anything as read.
"""
from __future__ import annotations

import asyncio
import os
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

MAX_PER_CHAT = 500        # newest messages scanned per chat per run
# seconds we are willing to sleep on a FloodWait; longer -> skip that chat this run (cloud functions have a 5-min cap)
MAX_FLOOD_WAIT = 20 if config.CLOUD else 120


def _client():
    from telethon import TelegramClient

    api_id = config.env("TELEGRAM_API_ID")
    api_hash = config.env("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise RuntimeError("Telegram not configured. Run: uv run applykaro telegram-login")
    string_session = config.env("TELEGRAM_SESSION")
    if string_session:  # cloud: the session is an env var (StringSession), not a file
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(string_session), int(api_id), api_hash)
    else:
        client = TelegramClient(str(config.TELEGRAM_SESSION), int(api_id), api_hash)
    client.flood_sleep_threshold = 15 if config.CLOUD else 60  # Telethon sleeps through short flood waits itself
    return client


def configured() -> bool:
    return bool(config.env("TELEGRAM_API_ID") and config.env("TELEGRAM_API_HASH")
                and (config.env("TELEGRAM_SESSION") or config.TELEGRAM_SESSION.with_suffix(".session").exists()))


CLOUD_SESSION_FILE = config.DATA / "telegram_cloud_session.txt"


def login_cloud_session() -> None:
    """Create a SEPARATE Telegram login for the cloud version, saved as a StringSession text file.

    Using the Mac's session from Vercel at the same time can make Telegram revoke it (AUTH_KEY_DUPLICATED),
    so the cloud gets its own device entry (visible in Telegram -> Settings -> Devices)."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id, api_hash = config.env("TELEGRAM_API_ID"), config.env("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise SystemExit("Run `uv run applykaro telegram-login` first (it saves your api_id/api_hash).")
    print("Logging in a second device for the cloud version. Telegram will send you a new code.")

    async def run():
        client = TelegramClient(StringSession(), int(api_id), api_hash, device_model="Apply Karo (Vercel)")
        await client.start()
        me = await client.get_me()
        value = client.session.save()
        await client.disconnect()
        CLOUD_SESSION_FILE.write_text(value)
        os.chmod(CLOUD_SESSION_FILE, 0o600)
        print(f"\nCloud session created for {me.first_name}. Saved to {CLOUD_SESSION_FILE} (private, git-ignored).")
        print("Tell Claude 'done': it uploads it to Vercel as the TELEGRAM_SESSION secret.")

    asyncio.run(run())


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
        try:
            me = await client.get_me()
            print(f"\nLogged in as {me.first_name} (@{me.username}). Session saved locally.")
            print("Scanning your groups and channels for job posts (takes ~1 minute)...\n")
            chats = await discover_job_chats(client)
        finally:
            await client.disconnect()
        s = config.load_settings()
        s["telegram_chats"] = chats
        config.save_settings(s)
        if chats:
            print(f"Found {len(chats)} job-looking chats (edit anytime in the dashboard Setup tab):")
            for c in chats:
                print(f"  - {c['title']}  ({c['hits']} job-like posts of last {c['scanned']})")
        else:
            print("No job-looking chats found. You can pick chats later in the dashboard Setup tab.")
        print("\nAll set. Next: uv run applykaro gmail-setup")

    asyncio.run(run())


async def _flood_safe(make_coro, what: str, log=print):
    """Await make_coro(); on a FloodWait sleep it out once if it is short, else re-raise."""
    from telethon.errors import FloodWaitError

    try:
        return await make_coro()
    except FloodWaitError as e:
        if e.seconds > MAX_FLOOD_WAIT:
            raise
        log(f"[telegram] rate limited on {what}; waiting {e.seconds}s")
        await asyncio.sleep(e.seconds + 1)
        return await make_coro()


async def discover_job_chats(client, sample: int = 40, min_hits: int = 3) -> list[dict]:
    from telethon.errors import FloodWaitError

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
        except FloodWaitError as e:
            if e.seconds > MAX_FLOOD_WAIT:
                print(f"Telegram asked us to slow down for {e.seconds}s; stopping the scan here.")
                break
            await asyncio.sleep(e.seconds + 1)
            continue
        except Exception:  # noqa: BLE001  private/forbidden chats etc.
            continue
        if hits >= min_hits:
            found.append({"id": d.id, "title": d.name, "hits": hits, "scanned": scanned})
    found.sort(key=lambda c: -c["hits"])
    return found


async def list_all_chats() -> list[dict]:
    client = _client()
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram session expired. Run: uv run applykaro telegram-login")
        out = []
        async for d in client.iter_dialogs(limit=400):
            if not d.is_user:
                out.append({"id": d.id, "title": d.name})
        return out
    finally:
        await client.disconnect()


def msg_link(entity, msg_id: int) -> str:
    """Public link to a message.

    Public chats: https://t.me/<username>/<id>. Private supergroups/channels: https://t.me/c/<channel_id>/<id>
    where channel_id is the bare Channel.id (the -100 prefix of the 'marked' peer id stripped).
    Small legacy groups (types.Chat) have no message links at all.
    """
    username = getattr(entity, "username", None)
    if not username:
        for u in getattr(entity, "usernames", None) or []:  # collectible / multiple usernames
            if getattr(u, "active", False):
                username = u.username
                break
    if username:
        return f"https://t.me/{username}/{msg_id}"
    from telethon.tl.types import Channel

    if isinstance(entity, Channel):
        return f"https://t.me/c/{entity.id}/{msg_id}"
    return ""


def _message_text(m) -> str:
    text = m.message or ""
    # pull hidden hyperlinks (MessageEntityTextUrl) into the text so apply links are not lost;
    # plain MessageEntityUrl links are already part of the text.
    urls = []
    for ent in m.entities or []:
        url = getattr(ent, "url", None)
        if url and url not in text and url not in urls:
            urls.append(url)
    # inline keyboard buttons ("Apply now") carry links too
    for row in getattr(getattr(m, "reply_markup", None), "rows", None) or []:
        for b in getattr(row, "buttons", None) or []:
            # older layers: KeyboardButtonUrl.url; newer layers: KeyboardButton(type=InlineButtonTypeUrl(url))
            url = getattr(b, "url", None) or getattr(getattr(b, "type", None), "url", None)
            if isinstance(url, str) and url and url not in text and url not in urls:
                urls.append(url)
    if urls:
        text += "\n\nLinks: " + " ".join(urls)
    return text


async def _fetch_chat(client, c: dict, since: datetime, log) -> list[dict]:
    try:
        entity = await _flood_safe(lambda: client.get_entity(c["id"]), f"get_entity {c.get('title')}", log)
    except ValueError:
        # "Could not find the input entity": the session cache lost it; listing dialogs refills the cache once
        if not getattr(client, "_applykaro_dialogs_loaded", False):
            client._applykaro_dialogs_loaded = True
            await _flood_safe(lambda: client.get_dialogs(limit=None), "dialog list", log)
        entity = await client.get_entity(c["id"])
    items = []

    async def scan():
        items.clear()
        # iter_messages yields newest first, so we can stop at the first message older than the cut-off
        async for m in client.iter_messages(entity, limit=MAX_PER_CHAT):
            if m.date is None or m.date < since:
                break
            text = _message_text(m)
            if not text.strip():
                continue
            items.append({
                "source": "telegram",
                "source_ref": f"tg:{c['id']}:{m.id}",
                "channel": c.get("title", ""),
                "posted_at": m.date.isoformat(),
                "url": msg_link(entity, m.id),
                "text": text,
            })

    await _flood_safe(scan, f"messages of {c.get('title')}", log)
    return items


async def _fetch(chats: list[dict], since: datetime, log=print) -> list[dict]:
    from telethon.errors import FloodWaitError

    client = _client()
    await client.connect()
    items: list[dict] = []
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram session expired. Run: uv run applykaro telegram-login")
        failed = 0
        for c in chats:
            try:
                got = await _fetch_chat(client, c, since, log)
                items += got
            except FloodWaitError as e:
                failed += 1
                log(f"[telegram] skip {c.get('title')}: rate limited for {e.seconds}s")
            except Exception as e:  # noqa: BLE001  left the group, chat deleted, banned...
                failed += 1
                log(f"[telegram] skip {c.get('title')}: {type(e).__name__}: {e}")
        if failed and failed == len(chats):
            raise RuntimeError(f"could not read any of the {failed} Telegram chats (see log above)")
    finally:
        await client.disconnect()
    return items


def fetch(settings: dict, log=print) -> list[dict]:
    chats = settings.get("telegram_chats") or []
    if not chats:
        return []
    since = datetime.now(timezone.utc) - timedelta(hours=float(settings.get("telegram_lookback_hours", 36)))
    return asyncio.run(_fetch(chats, since, log))
