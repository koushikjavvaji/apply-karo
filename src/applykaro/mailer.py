"""Gmail via SMTP (send) + IMAP (LinkedIn job alerts, reply tracking). Uses an app password."""
from __future__ import annotations

import email
import email.utils
import getpass
import imaplib
import mimetypes
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage
from html import unescape
from pathlib import Path

from . import config, db

SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
IMAP_HOST = "imap.gmail.com"


def creds() -> tuple[str, str]:
    user = config.env("GMAIL_ADDRESS")
    pw = config.env("GMAIL_APP_PASSWORD").replace(" ", "")
    return user, pw


def configured() -> bool:
    u, p = creds()
    return bool(u and p)


def setup_interactive() -> None:
    print("""
=== Apply Karo: Gmail setup ===
1. Turn on 2-Step Verification: https://myaccount.google.com/signinoptions/twosv
2. Create an app password:      https://myaccount.google.com/apppasswords
   (name it "applykaro"; Google shows a 16-letter password)
3. Make sure IMAP is on: Gmail -> Settings -> Forwarding and POP/IMAP -> Enable IMAP
Stored only in the local .env file.
""")
    addr = input("Gmail address: ").strip()
    pw = getpass.getpass("App password (16 letters, input hidden): ").replace(" ", "").strip()
    name = input("Your full name (shown as sender): ").strip()
    config.set_env_var("GMAIL_ADDRESS", addr)
    config.set_env_var("GMAIL_APP_PASSWORD", pw)
    if name:
        config.set_env_var("SENDER_NAME", name)
    ok, msg = test_connection()
    print(msg)
    if not ok:
        raise SystemExit(1)


def test_connection() -> tuple[bool, str]:
    user, pw = creds()
    if not (user and pw):
        return False, "Gmail not configured (GMAIL_ADDRESS / GMAIL_APP_PASSWORD missing in .env)"
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=20) as s:
            s.login(user, pw)
        m = imaplib.IMAP4_SSL(IMAP_HOST)
        m.login(user, pw)
        m.logout()
        return True, f"Gmail OK: SMTP + IMAP login works for {user}"
    except Exception as e:
        return False, f"Gmail login failed: {e}"


# ---------------------------------------------------------------- sending

def send(to_addr: str, subject: str, body: str, attachment: Path | None = None,
         in_reply_to: str | None = None) -> str:
    """Send one email. Returns the Message-ID."""
    user, pw = creds()
    if not (user and pw):
        raise RuntimeError("Gmail not configured. Run: uv run applykaro gmail-setup")
    msg = EmailMessage()
    sender_name = config.env("SENDER_NAME")
    msg["From"] = email.utils.formataddr((sender_name, user)) if sender_name else user
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    mid = email.utils.make_msgid(domain=user.split("@")[-1])
    msg["Message-ID"] = mid
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    if attachment and attachment.exists():
        ctype, _ = mimetypes.guess_type(attachment.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(attachment.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=attachment.name)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)
    return mid


# ---------------------------------------------------------------- reading

def _dec(v) -> str:
    if not v:
        return ""
    try:
        return str(make_header(decode_header(v)))
    except Exception:
        return str(v)


def html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    # keep link targets: <a href="X">label</a> -> label (X)
    html = re.sub(r'(?is)<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', lambda m: f"{m.group(2)} ({m.group(1)})", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>", "\n", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def body_text(msg: email.message.Message) -> str:
    plain, html = "", ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            txt = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            continue
        if part.get_content_type() == "text/plain" and not plain:
            plain = txt
        elif part.get_content_type() == "text/html" and not html:
            html = txt
    # LinkedIn plain-text parts are fine; prefer html->text when plain is tiny
    if html and len(plain) < 200:
        return html_to_text(html)
    return plain or html_to_text(html)


def _imap():
    user, pw = creds()
    m = imaplib.IMAP4_SSL(IMAP_HOST)
    m.login(user, pw)
    return m


def _search(m, criteria: str) -> list[bytes]:
    typ, data = m.uid("search", None, criteria)
    if typ != "OK" or not data or not data[0]:
        return []
    return data[0].split()


def _fetch_msg(m, uid: bytes) -> email.message.Message | None:
    typ, data = m.uid("fetch", uid, "(BODY.PEEK[])")  # PEEK: never marks as read
    if typ != "OK" or not data or not isinstance(data[0], tuple):
        return None
    return email.message_from_bytes(data[0][1])


LINKEDIN_POST_SPLIT = re.compile(r"\n(?=[^\n]{3,90}\n[^\n]{2,80}\n[^\n]*(?:India|Remote|On-site|Hybrid|, )[^\n]*\n)")


def split_alert(text: str) -> list[str]:
    """A LinkedIn alert email lists many jobs; split into per-job chunks around 'View job' links."""
    chunks = re.split(r"(?i)\n\s*(?:view job|apply now|see job)[^\n]*\n", text)
    chunks = [c.strip() for c in chunks if len(c.strip()) > 60]
    return chunks if len(chunks) > 1 else [text]


def fetch_alert_emails(settings: dict, days: int = 2) -> list[dict]:
    """Job alert / job-post emails (LinkedIn, Naukri, ...) from the last `days` days."""
    if not configured():
        return []
    since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    items = []
    m = _imap()
    try:
        m.select("INBOX", readonly=True)
        uids: list[bytes] = []
        for sender in settings.get("gmail_alert_senders", []):
            for u in _search(m, f'(SINCE {since} FROM "{sender}")'):
                if u not in uids:
                    uids.append(u)
        for uid in uids[-200:]:
            msg = _fetch_msg(m, uid)
            if not msg:
                continue
            subj = _dec(msg["Subject"])
            frm = _dec(msg["From"])
            text = body_text(msg)
            date = msg["Date"]
            try:
                posted = email.utils.parsedate_to_datetime(date).isoformat()
            except Exception:
                posted = ""
            # cut the boilerplate footer
            text = re.split(r"(?i)\n(?:unsubscribe|you are receiving|this email was intended)", text)[0]
            chunks = split_alert(text)
            for i, ch in enumerate(chunks):
                items.append({
                    "source": "gmail",
                    "source_ref": f"gm:{msg.get('Message-ID', uid.decode())}:{i}",
                    "channel": f"{frm} / {subj}"[:200],
                    "posted_at": posted,
                    "url": "",
                    "text": f"[Email: {subj}]\n{ch}"[:6000],
                })
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return items


AUTO_REPLY = re.compile(r"(?i)(auto(matic)?[- ]?reply|out of (the )?office|delivery status|undeliverable|mail delivery|thank you for (applying|your application)|we have received)")
REJECT = re.compile(r"(?i)(unfortunately|not (be )?moving forward|other candidates|not shortlisted|regret to inform|position has been filled|not a fit)")
POSITIVE = re.compile(r"(?i)(interview|schedule|call|availability|next round|assessment|assignment|shortlisted|discuss|connect|test link|coding round)")


def classify_reply(subject: str, text: str) -> str:
    blob = f"{subject}\n{text[:1500]}"
    if re.search(r"(?i)mailer-daemon|delivery status notification|undeliverable", blob):
        return "bounce"
    if REJECT.search(blob):
        return "rejection"
    if AUTO_REPLY.search(blob) and not POSITIVE.search(text[:600]):
        return "auto_reply"
    if POSITIVE.search(blob):
        return "positive"
    return "other"


def check_replies(days: int = 30) -> dict:
    """Match inbox messages to emails we sent (by thread headers or sender address)."""
    if not configured():
        return {"error": "gmail not configured"}
    with db.tx() as c:
        sent = c.execute(
            "SELECT id, job_id, to_addr, message_id FROM emails WHERE status='sent' AND sent_at >= datetime('now', ?)",
            (f"-{days} days",)).fetchall()
    if not sent:
        return {"checked": 0, "new_replies": 0}
    by_mid = {r["message_id"]: r for r in sent if r["message_id"]}
    by_addr: dict[str, dict] = {}
    for r in sent:
        by_addr.setdefault((r["to_addr"] or "").lower(), r)
        dom = (r["to_addr"] or "").lower().split("@")[-1]
        if dom and dom not in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com"):
            by_addr.setdefault("@" + dom, r)

    since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    found = 0
    m = _imap()
    try:
        m.select("INBOX", readonly=True)
        for uid in _search(m, f"(SINCE {since})")[-1500:]:
            with db.tx() as c:
                if c.execute("SELECT 1 FROM replies WHERE imap_uid=?", (f"inbox:{uid.decode()}",)).fetchone():
                    continue
            typ, data = m.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE IN-REPLY-TO REFERENCES)])")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                continue
            hdr = email.message_from_bytes(data[0][1])
            refs = f"{hdr.get('In-Reply-To', '')} {hdr.get('References', '')}"
            match = next((by_mid[mid] for mid in by_mid if mid and mid in refs), None)
            frm_addr = email.utils.parseaddr(_dec(hdr["From"]))[1].lower()
            if not match:
                match = by_addr.get(frm_addr) or by_addr.get("@" + frm_addr.split("@")[-1])
            if not match:
                continue
            full = _fetch_msg(m, uid)
            text = body_text(full) if full else ""
            subj = _dec(hdr["Subject"])
            cls = classify_reply(subj, text)
            try:
                rdate = email.utils.parsedate_to_datetime(hdr["Date"]).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                rdate = db.now()
            with db.tx() as c:
                c.execute(
                    "INSERT OR IGNORE INTO replies(email_id, job_id, from_addr, subject, snippet, received_at, classification, imap_uid)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (match["id"], match["job_id"], frm_addr, subj, text[:800], rdate, cls, f"inbox:{uid.decode()}"))
                new_status = {"positive": "interview", "rejection": "rejected", "other": "replied"}.get(cls)
                if new_status:
                    c.execute("UPDATE jobs SET status=?, updated_at=datetime('now') WHERE id=? AND status NOT IN ('interview','offer')",
                              (new_status, match["job_id"]))
                if cls == "bounce":
                    c.execute("UPDATE emails SET status='failed', error='bounced' WHERE id=?", (match["id"],))
            found += 1
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return {"checked": len(sent), "new_replies": found}
