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
from ..prefilter import find_emails, find_urls, job_signal

# Android: "12/11/24, 9:15 pm - Name: text"   iOS: "[12/11/24, 9:15:32 PM] Name: text"
# Also: 24h clocks, "a.m."/"p. m." locales, "." or "-" date separators, "21.15" times.
LINE_RE = re.compile(
    r"^\[?(?P<date>\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}),?\s+"
    r"(?P<time>\d{1,2}[:.]\d{2}(?:[:.]\d{2})?(?:\s*[aApP]\.?\s?[mM]\.?)?)\]?\s*(?:-|–)?\s*"
    r"(?P<rest>.*)$"
)
SENDER_RE = re.compile(r"^(?P<sender>[^:\n]{1,100}?):(?:\s+|$)(?P<body>.*)$")
# Invisible marks WhatsApp sprinkles into exports (LRM/RLM, bidi embeds around phone numbers, BOM, ZW spaces)
INVISIBLE_RE = re.compile("[‎‏‪-‮⁦-⁩﻿​]")
SPACES_RE = re.compile("[    ]")
MEDIA_RE = re.compile(
    r"(?im)^\s*(?:<media omitted>|<attached: [^>]*>|(?:image|video|audio|sticker|gif|document|contact card) omitted"
    r"|\S+\.(?:jpe?g|png|webp|gif|mp4|opus|pdf|vcf) \(file attached\)|null)\s*$"
    r"|<this message was edited>|this message was deleted\.?|you deleted this message\.?"
)
SYSTEM_NOISE = re.compile(
    r"(?i)(messages and calls are end-to-end encrypted|joined using this group|\bleft$|\badded\b|\bremoved\b|"
    r"created (this )?group|changed the (subject|group|settings)|changed this group|security code|"
    r"is now an admin|pinned a message|disappearing messages|waiting for this message)"
)


def _clean_line(line: str) -> str:
    return SPACES_RE.sub(" ", INVISIBLE_RE.sub("", line))


def _date_order(dates: list[str]) -> str:
    """'dmy' or 'mdy' for the whole file: one unambiguous date decides it (India default: dmy)."""
    for d in dates:
        a, b = (int(x) for x in re.split(r"[/.-]", d)[:2])
        if a > 12 >= b:
            return "dmy"
        if b > 12 >= a:
            return "mdy"
    return "dmy"


def _norm_time(t: str) -> str:
    t = SPACES_RE.sub(" ", t).strip()
    m = re.search(r"(?i)([ap])\.?\s?m\.?$", t)
    suffix = ""
    if m:
        suffix = " " + m.group(1).upper() + "M"
        t = t[:m.start()].strip()
    return t.replace(".", ":") + suffix


def _parse_dt(d: str, t: str, order: str = "dmy") -> str:
    parts = re.split(r"[/.-]", d)
    if len(parts) != 3:
        return ""
    day, mon = (parts[0], parts[1]) if order == "dmy" else (parts[1], parts[0])
    year = parts[2]
    t = _norm_time(t)
    ds = f"{int(day):02d}/{int(mon):02d}/{year}"
    for dfmt in ("%d/%m/%y", "%d/%m/%Y"):
        for tfmt in ("%I:%M %p", "%I:%M:%S %p", "%H:%M", "%H:%M:%S"):
            try:
                return datetime.strptime(f"{ds} {t}", f"{dfmt} {tfmt}").isoformat()
            except ValueError:
                continue
    return ""


def parse_export(text: str, chat_name: str) -> list[dict]:
    msgs: list[dict] = []
    cur: dict | None = None
    for raw_line in (text or "").splitlines():
        line = _clean_line(raw_line)
        m = LINE_RE.match(line)
        if m:
            if cur:
                msgs.append(cur)
            sm = SENDER_RE.match(m.group("rest"))
            # system line like "X joined using this group's invite link" / 'X changed the subject to "Jobs: BLR"'
            if not sm or SYSTEM_NOISE.search(sm.group("sender")):
                cur = None
                continue
            cur = {"date": m.group("date"), "time": m.group("time"),
                   "sender": sm.group("sender").strip(), "text": sm.group("body")}
        elif cur is not None:
            cur["text"] += "\n" + line
    if cur:
        msgs.append(cur)
    order = _date_order([x["date"] for x in msgs])
    out = []
    for msg in msgs:
        body = MEDIA_RE.sub("", msg["text"]).strip()
        body = re.sub(r"\n{3,}", "\n\n", body)
        if not body or (len(body) < 120 and SYSTEM_NOISE.search(body) and job_signal(body) < 2):
            continue
        # ref uses the raw timestamp text so a later export (where date-order inference might differ) maps to the same ref
        stamp = re.sub(r"\s+", "", f"{msg['date']}|{msg['time']}").upper()
        ref = hashlib.sha1(f"{chat_name}|{stamp}|{msg['sender']}|{body[:200]}".encode()).hexdigest()[:20]
        out.append({
            "source": "whatsapp",
            "source_ref": f"wa:{ref}",
            "channel": chat_name,
            "posted_at": _parse_dt(msg["date"], msg["time"], order),
            "url": "",
            "text": body,
        })
    return out


def _chat_name(p: Path) -> str:
    n = p.stem
    n = re.sub(r"(?i)^whatsapp chat (with|-)\s*", "", n)
    n = re.sub(r"\s*\(\d+\)$", "", n)  # "Jobs Group (1).txt" is a re-download of the same chat
    return n.strip(" -_") or "WhatsApp"


def _decode(b: bytes) -> str:
    return b.decode("utf-8-sig", errors="replace")


MAX_CHAT_BYTES = 50 * 2**20  # a years-long busy group export is ~10 MB; guards against zip bombs


def fetch(settings: dict | None = None) -> list[dict]:
    items: list[dict] = []
    for p in sorted(config.WHATSAPP_DIR.glob("*")):
        try:
            if p.suffix.lower() in (".txt", ".zip") and p.stat().st_size > MAX_CHAT_BYTES:
                print(f"[whatsapp] skip {p.name}: larger than {MAX_CHAT_BYTES // 2**20} MB")
                continue
            if p.suffix.lower() == ".txt":
                items += parse_export(_decode(p.read_bytes()), _chat_name(p))
            elif p.suffix.lower() == ".zip":
                with zipfile.ZipFile(p) as z:
                    for name in z.namelist():
                        base = name.rsplit("/", 1)[-1]
                        if (name.lower().endswith(".txt") and "/" not in name.strip("/")
                                and not base.startswith("._")):
                            if z.getinfo(name).file_size > MAX_CHAT_BYTES:
                                print(f"[whatsapp] skip {p.name}/{name}: larger than {MAX_CHAT_BYTES // 2**20} MB")
                                continue
                            items += parse_export(_decode(z.read(name)), _chat_name(p))
        except Exception as e:  # noqa: BLE001
            print(f"[whatsapp] could not read {p.name}: {e}")
    return items


SEPARATOR_RE = re.compile(r"(?m)^[ \t]*-{3,}[ \t]*$")


def from_paste(text: str, label: str = "pasted") -> list[dict]:
    """Paste box in the dashboard: either a WhatsApp export snippet or raw posts separated by '---' lines."""
    parsed = parse_export(text, label)
    if parsed:
        for it in parsed:
            it["source"] = "manual"
        return parsed
    parts = [c.strip() for c in SEPARATOR_RE.split(text or "") if c.strip()]
    # a tiny fragment means the dashes were a decorative divider inside one post ("🚀 HIRING 🚀\n-----\nCompany: X")
    chunks: list[str] = []
    carry = ""
    for c in parts:
        c = f"{carry}\n{c}".strip() if carry else c
        if len(c) < 30 and not find_emails(c) and not find_urls(c):
            carry = c
            continue
        chunks.append(c)
        carry = ""
    if carry:
        if chunks:
            chunks[-1] = f"{chunks[-1]}\n{carry}"
        else:
            chunks.append(carry)
    now = datetime.now().isoformat()
    return [{
        "source": "manual",
        "source_ref": "mn:" + hashlib.sha1(c.encode()).hexdigest()[:20],
        "channel": label,
        "posted_at": now,
        "url": "",
        "text": c,
    } for c in chunks]
