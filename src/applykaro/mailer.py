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


def _ssl_ctx() -> ssl.SSLContext:
    """TLS context with certifi's CA bundle: python.org / uv Pythons on macOS often ship with no CA certs,
    which fails every Gmail login with CERTIFICATE_VERIFY_FAILED."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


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
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=_ssl_ctx(), timeout=20) as s:
            s.login(user, pw)
        m = imaplib.IMAP4_SSL(IMAP_HOST, ssl_context=_ssl_ctx())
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
    msg["Subject"] = " ".join((subject or "").split())  # a newline in a header is an injection / crash
    msg["Date"] = email.utils.formatdate(localtime=True)
    mid = email.utils.make_msgid(domain=user.split("@")[-1])
    msg["Message-ID"] = mid
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    if attachment is not None:
        attachment = Path(attachment)
        if not attachment.is_file():
            raise FileNotFoundError(f"attachment not found: {attachment}")  # never send "resume attached" without it
        ctype, _ = mimetypes.guess_type(attachment.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(attachment.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=attachment.name)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=_ssl_ctx(), timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)
    return mid


# ---------------------------------------------------------------- reading

def _dec(v) -> str:
    if not v:
        return ""
    try:
        out = str(make_header(decode_header(v)))
    except Exception:
        out = str(v)
    return re.sub(r"\s*\r?\n[ \t]*", " ", out).strip()  # unfold long headers ("Javvaji\r\n Venkata")


# zero-width / soft-hyphen padding that LinkedIn & co. stuff into preheaders ("&zwnj;&#847;&nbsp;" x 100)
_INVISIBLE = re.compile("[\u200b\u200c\u200d\u034f\u00ad\ufeff\u2060]")


def _link(m: re.Match) -> str:
    href = m.group(2).strip()
    label = re.sub(r"<[^>]+>", " ", m.group(3))
    label = re.sub(r"\s+", " ", unescape(label)).strip()
    if not href or href.startswith(("#", "javascript:")):
        return label
    if href.lower().startswith("mailto:"):
        href = href[7:].split("?")[0]
    if not label or label == href or label == unescape(href):
        return f" {href} "
    return f"{label} ({href})"


def html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<!--.*?-->", " ", html or "")
    html = re.sub(r"(?is)<(script|style|head|title)\b.*?</\1\s*>", " ", html)
    # keep link targets: <a href="X">label</a> -> label (X)
    html = re.sub(r"""(?is)<a\b[^>]*?\bhref\s*=\s*(["'])(.*?)\1[^>]*>(.*?)</a\s*>""", _link, html)
    html = re.sub(r"(?i)<br\s*/?>|<hr\b[^>]*>|</p\s*>|</div\s*>|</tr\s*>|</td\s*>|</li\s*>|</h\d\s*>|</table\s*>", "\n", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    text = _INVISIBLE.sub("", text)
    text = re.sub(r"[ \t\xa0\u202f]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{2,}", "\n\n", text).strip()


def body_text(msg: email.message.Message) -> str:
    plain, html = "", ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart" or part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() not in ("text/plain", "text/html"):
            continue
        try:
            payload = part.get_payload(decode=True)
        except Exception:
            continue
        if payload is None:
            continue
        try:
            txt = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:  # bogus charset label ("unknown-8bit", "utf8mb4"...): still readable as utf-8
            txt = payload.decode("utf-8", errors="replace")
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
    m = imaplib.IMAP4_SSL(IMAP_HOST, ssl_context=_ssl_ctx())
    m.login(user, pw)
    return m


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def imap_date(d: datetime) -> str:
    """IMAP SINCE date ("05-Nov-2026"). Built by hand: strftime('%b') follows the OS locale."""
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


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


_JOB_END = re.compile(r"(?i)^\s*(?:view job|apply now|see job|view details|apply here)\b")
_RULE = re.compile(r"^\s*[-_=*\u2014\u2500]{3,}\s*$")


def split_alert(text: str) -> list[str]:
    """A LinkedIn alert email lists many jobs; split into per-job chunks ending at each 'View job' line.

    The 'View job: <url>' line stays INSIDE its job's chunk: for alert emails that link is the only way to apply.
    """
    chunks, cur = [], []
    for line in (text or "").splitlines():
        if _RULE.match(line):
            continue
        cur.append(line)
        if _JOB_END.match(line):
            chunks.append("\n".join(cur).strip())
            cur = []
    jobs = [c for c in chunks if len(c) > 60]
    if len(jobs) > 1:
        return jobs  # whatever follows the last "View job" is the footer ("See all jobs", Premium ads)
    return [text]


def fetch_alert_emails(settings: dict, days: int = 2) -> list[dict]:
    """Job alert / job-post emails (LinkedIn, Naukri, ...) from the last `days` days."""
    if not configured():
        return []
    since = imap_date(datetime.now() - timedelta(days=days))
    items = []
    m = _imap()
    try:
        m.select("INBOX", readonly=True)
        uids: list[bytes] = []
        for sender in settings.get("gmail_alert_senders", []):
            # a quote/backslash/newline would break the IMAP command; non-ASCII needs a CHARSET Gmail may refuse
            sender = re.sub(r'["\\\r\n]', "", str(sender)).strip()
            if not sender or not sender.isascii():
                continue
            try:
                found = _search(m, f'(SINCE {since} FROM "{sender}")')
            except imaplib.IMAP4.error as e:  # one bad sender must not lose every alert
                print(f"[gmail] search for {sender!r} failed: {e}")
                continue
            for u in found:
                if u not in uids:
                    uids.append(u)
        uids.sort(key=int)  # newest last (per-sender order would otherwise drop recent mails)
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
                    "source_ref": f"gm:{(msg.get('Message-ID') or uid.decode()).strip()}:{i}",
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


BOUNCE = re.compile(r"(?i)(mailer-daemon|postmaster@|delivery status notification|undeliverable|undelivered mail|"
                    r"mail delivery (failed|subsystem)|delivery (has )?failed|address not found|returned mail|"
                    r"message (was )?not delivered|recipient address rejected)")
OOO = re.compile(r"(?i)(auto(matic|mated)?[- ]?(reply|response)|^auto:|out of (the )?office|\booo\b|on leave|"
                 r"away from (my|the) (desk|office)|limited access to (my )?email)")
AUTO_REPLY = re.compile(r"(?i)(thank you for (applying|your (application|interest|email))|"
                        r"thanks for (applying|your application)|we (have )?received your (application|email|resume|cv)|"
                        r"application (has been |was )?(received|submitted)|this is an? (automated|auto-generated)|"
                        r"do not reply to this|no-?reply|(will|shall) (get back|reach out|contact you|be in touch)"
                        r"( to you| with you)? (if|once|should)|under review)")
# "If your profile is shortlisted, we will schedule an interview" is an ACK, not an invite
CONDITIONAL = re.compile(r"(?i)[^.!?\n]*\b(if|should|in case|once)\b[^.!?\n]*\b(profile|application|candidature|resume|cv|"
                         r"you are|you're|you get)\b[^.!?\n]*\b(shortlist|match|select|suitab|meet|fit|move|progress|"
                         r"align)\w*[^.!?\n]*[.!?]?")
REJECT = re.compile(r"(?i)(unfortunately|not (be )?moving forward|decided not to (move|proceed)|won'?t be (moving|proceeding)|"
                    r"not (be )?proceeding|move forward with other|other candidates|not (been )?shortlisted|"
                    r"regret to inform|position (has been|is now|was) (filled|closed)|no longer (open|available|hiring)|"
                    r"not (a|the right) (fit|match)|decided to go (ahead )?with)")
# Explicit next steps: only a human (or an ATS invite) writes these
POSITIVE_STRONG = re.compile(r"(?i)(invite you|like to (invite|schedule|set up|speak|talk|connect)|schedule (a|an|the|your) "
                             r"(call|interview|chat|discussion)|share (your|a few) (availability|available slots|slots)|"
                             r"(your|what is your|let me know your) availability|available for (a|an) (quick )?(call|interview|chat)|"
                             r"interview (is |has been )?(scheduled|confirmed)|re-?schedul|calendly\.com|meet\.google\.com|"
                             r"zoom\.us/|teams\.microsoft|next round|(assessment|test|assignment|hackerrank|hackerearth) link|"
                             r"take-?home|moved? (you )?to the next|shortlisted for)")
POSITIVE = re.compile(r"(?i)\b(interview|call|availability|available|next round|assessment|assignment|shortlisted|"
                      r"discuss|connect|test link|coding round|schedule|slot)\b")


def classify_reply(subject: str, text: str, from_addr: str = "") -> str:
    """bounce | rejection | auto_reply | positive | other."""
    subject, text = subject or "", text or ""
    blob = f"{subject}\n{text[:2000]}"
    if BOUNCE.search(f"{from_addr}\n{subject}") or BOUNCE.search(text[:300]):
        return "bounce"
    firm = CONDITIONAL.sub(" ", blob)  # positive cues must not come from "if shortlisted, we will call you"
    strong = POSITIVE_STRONG.search(firm)
    if OOO.search(blob) and not strong:
        return "auto_reply"
    if REJECT.search(blob) and not strong:
        return "rejection"
    if AUTO_REPLY.search(f"{from_addr}\n{blob}") and not strong:
        return "auto_reply"
    if strong or POSITIVE.search(firm):
        return "positive"
    return "other"


# replies from these domains match only by exact address, never by "@domain"
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.in", "ymail.com", "rediffmail.com",
             "outlook.com", "outlook.in", "hotmail.com", "hotmail.co.in", "live.com", "live.in", "msn.com",
             "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "zohomail.in", "zohomail.com", "gmx.com"}
JOBBY = re.compile(r"(?i)(application|applied|applying|position|\brole\b|resume|\bcv\b|candida|interview|opening|"
                   r"hiring|\bjob\b|opportunit|profile)")


def _utc(datestr: str | None) -> str | None:
    try:
        d = email.utils.parsedate_to_datetime(datestr)
    except Exception:  # noqa: BLE001
        return None
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _before(a: str, b: str | None, slack_min: int = 10) -> bool:
    """True if timestamp a is earlier than b (both 'YYYY-MM-DD HH:MM:SS' UTC), allowing for clock skew."""
    if not b:
        return False
    try:
        return datetime.fromisoformat(a) < datetime.fromisoformat(b) - timedelta(minutes=slack_min)
    except ValueError:
        return False


_UID_RE = re.compile(rb"UID (\d+)")


def _fetch_headers(m, uids: list[bytes], chunk: int = 200):
    """Yield (uid, header Message) using one IMAP round trip per `chunk` messages (one per message is very slow
    from India: ~250 ms each, minutes for a busy inbox)."""
    fields = "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE IN-REPLY-TO REFERENCES)])"
    for i in range(0, len(uids), chunk):
        part = uids[i:i + chunk]
        typ, data = m.uid("fetch", b",".join(part), fields)
        if typ != "OK" or not data:
            continue
        for item in data:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            mu = _UID_RE.search(item[0])
            if mu:
                yield mu.group(1), email.message_from_bytes(item[1])


def check_replies(days: int = 30) -> dict:
    """Match inbox messages to emails we sent (by thread headers or sender address)."""
    if not configured():
        return {"error": "gmail not configured"}
    me = creds()[0].lower()
    with db.tx() as c:
        sent = [dict(r) for r in c.execute(
            "SELECT id, job_id, to_addr, message_id, sent_at FROM emails WHERE status='sent' AND sent_at >= datetime('now', ?)"
            " ORDER BY sent_at, id", (f"-{days} days",)).fetchall()]
        seen = {r["imap_uid"] for r in c.execute("SELECT imap_uid FROM replies WHERE imap_uid LIKE 'inbox:%'")}
    if not sent:
        return {"checked": 0, "new_replies": 0}
    by_mid = {r["message_id"].strip(): r for r in sent if r["message_id"]}
    by_addr: dict[str, dict] = {}
    by_dom: dict[str, dict] = {}
    for r in sent:  # ordered oldest -> newest: the latest application to an address wins
        for addr in re.split(r"[,;]\s*", (r["to_addr"] or "").lower()):
            addr = email.utils.parseaddr(addr)[1]
            if "@" not in addr:
                continue
            by_addr[addr] = r
            dom = addr.split("@")[-1]
            if dom and dom not in FREE_MAIL:
                by_dom[dom] = r

    since = imap_date(datetime.now() - timedelta(days=days))
    found = 0
    m = _imap()
    try:
        m.select("INBOX", readonly=True)
        todo = [u for u in _search(m, f"(SINCE {since})")[-1500:] if f"inbox:{u.decode()}" not in seen]
        for uid, hdr in _fetch_headers(m, todo):
            key = f"inbox:{uid.decode()}"
            frm_addr = email.utils.parseaddr(_dec(hdr["From"]))[1].lower()
            if frm_addr and frm_addr == me:
                continue  # our own mail (cc to self, sent copies)
            refs = f"{hdr.get('In-Reply-To', '')} {hdr.get('References', '')}"
            match = next((r for mid, r in by_mid.items() if mid in refs), None)
            in_thread = match is not None
            by_domain_only = False
            full = None
            if not match:
                match = by_addr.get(frm_addr)
            if not match and BOUNCE.search(frm_addr):
                # Gmail bounces quote the original message (with our Message-ID) in the body
                full = _fetch_msg(m, uid)
                raw = full.as_string() if full else ""
                match = next((r for mid, r in by_mid.items() if mid in raw), None)
            if not match and "@" in frm_addr:
                match = by_dom.get(frm_addr.split("@")[-1])
                by_domain_only = match is not None
            if not match:
                continue
            rdate = _utc(hdr["Date"]) or db.now()
            if not in_thread and _before(rdate, match.get("sent_at")):
                continue  # older than our application (e.g. an old mass mail from that recruiter): not a reply
            if full is None:
                full = _fetch_msg(m, uid)
            text = body_text(full) if full else ""
            subj = _dec(hdr["Subject"])
            if by_domain_only and not JOBBY.search(f"{subj}\n{text[:3000]}"):
                continue  # same company, unrelated mail (OTP, receipts, newsletters)
            cls = classify_reply(subj, text, frm_addr)
            with db.tx() as c:
                cur = c.execute(
                    "INSERT OR IGNORE INTO replies(email_id, job_id, from_addr, subject, snippet, received_at, classification, imap_uid)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (match["id"], match["job_id"], frm_addr, subj, text[:800], rdate, cls, key))
                if cur.rowcount:
                    if cls == "positive":
                        c.execute("UPDATE jobs SET status='interview', updated_at=datetime('now') WHERE id=? AND status!='offer'",
                                  (match["job_id"],))
                    elif cls == "rejection":
                        c.execute("UPDATE jobs SET status='rejected', updated_at=datetime('now') WHERE id=? AND status!='offer'",
                                  (match["job_id"],))
                    elif cls == "other":
                        c.execute("UPDATE jobs SET status='replied', updated_at=datetime('now') WHERE id=?"
                                  " AND status IN ('new','shortlisted','drafted','applied')", (match["job_id"],))
                    elif cls == "bounce":
                        c.execute("UPDATE emails SET status='failed', error='bounced' WHERE id=?", (match["id"],))
                    found += 1
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return {"checked": len(sent), "new_replies": found}
