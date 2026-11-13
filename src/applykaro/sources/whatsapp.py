"""WhatsApp source: parses exported chats (.txt or .zip) dropped into inbox/whatsapp/.

Export on phone: open group -> ⋮ / name -> Export chat -> Without media -> save/AirDrop to Mac.
Re-exporting the same group later is fine: messages already seen are skipped.
"""
from __future__ import annotations

import hashlib
import re
import zipfile
from datetime import datetime
from pathlib import Path

from .. import config

# Android: "12/11/24, 9:15 pm - Name: text"   iOS: "[12/11/24, 9:15:32 PM] Name: text"
LINE_RE = re.compile(
    r"^‎?\[?(?P<date>\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}),?\s+(?P<time>\d{1,2}:\d{2}(?::\d{2})?\s*(?:[aApP]\.?\s?[mM]\.?)?)\]?\s*(?:-|–)?\s*"
    r"(?P<rest>.*)$"
)
SYSTEM_NOISE = re.compile(r"(?i)(messages and calls are end-to-end encrypted|joined using this group|left$|added|created group|changed the|<media omitted>|this message was deleted|image omitted|video omitted|sticker omitted|document omitted)")


def _parse_dt(d: str, t: str) -> str:
    t = t.replace(".", "").replace(" ", " ").upper().strip()
    for dfmt in ("%d/%m/%y", "%d/%m/%Y", "%m/%d/%y", "%m/%d/%Y", "%d.%m.%y", "%d.%m.%Y", "%d-%m-%y", "%d-%m-%Y"):
        for tfmt in ("%I:%M %p", "%I:%M:%S %p", "%H:%M", "%H:%M:%S", "%I:%M%p", "%I:%M:%S%p"):
            try:
                return datetime.strptime(f"{d} {t}", f"{dfmt} {tfmt}").isoformat()
            except ValueError:
                continue
    return ""


def parse_export(text: str, chat_name: str) -> list[dict]:
    msgs: list[dict] = []
    cur: dict | None = None
    for raw_line in text.splitlines():
        line = raw_line.replace("‎", "").replace(" ", " ")
        m = LINE_RE.match(line)
        if m:
            if cur:
                msgs.append(cur)
            rest = m.group("rest")
            sender, _, body = rest.partition(": ")
            if not body:  # system line like "X joined"
                cur = None
                continue
            cur = {"dt": _parse_dt(m.group("date"), m.group("time")), "sender": sender.strip(), "text": body}
        elif cur is not None:
            cur["text"] += "\n" + line
    if cur:
        msgs.append(cur)
    out = []
    for msg in msgs:
        body = msg["text"].strip()
        if not body or (len(body) < 80 and SYSTEM_NOISE.search(body)):
            continue
        ref = hashlib.sha1(f"{chat_name}|{msg['dt']}|{msg['sender']}|{body[:200]}".encode()).hexdigest()[:20]
        out.append({
            "source": "whatsapp",
            "source_ref": f"wa:{ref}",
            "channel": chat_name,
            "posted_at": msg["dt"],
            "url": "",
            "text": body,
        })
    return out


def _chat_name(p: Path) -> str:
    n = p.stem
    n = re.sub(r"(?i)^whatsapp chat (with|-)\s*", "", n)
    return n.strip(" -_") or "WhatsApp"


def fetch(settings: dict | None = None) -> list[dict]:
    items: list[dict] = []
    for p in sorted(config.WHATSAPP_DIR.glob("*")):
        try:
            if p.suffix.lower() == ".txt":
                items += parse_export(p.read_text(errors="replace"), _chat_name(p))
            elif p.suffix.lower() == ".zip":
                with zipfile.ZipFile(p) as z:
                    for name in z.namelist():
                        if name.endswith(".txt") and "/" not in name.strip("/"):
                            items += parse_export(z.read(name).decode("utf-8", errors="replace"), _chat_name(p))
        except Exception as e:  # noqa: BLE001
            print(f"[whatsapp] could not read {p.name}: {e}")
    return items


def from_paste(text: str, label: str = "pasted") -> list[dict]:
    """Paste box in the dashboard: either a WhatsApp export snippet or raw posts separated by blank lines/---."""
    parsed = parse_export(text, label)
    if parsed:
        for it in parsed:
            it["source"] = "manual"
        return parsed
    chunks = [c.strip() for c in re.split(r"\n\s*-{3,}\s*\n", text) if c.strip()]
    if len(chunks) == 1:
        chunks = [text.strip()]
    now = datetime.now().isoformat()
    return [{
        "source": "manual",
        "source_ref": "mn:" + hashlib.sha1(c.encode()).hexdigest()[:20],
        "channel": label,
        "posted_at": now,
        "url": "",
        "text": c,
    } for c in chunks]
