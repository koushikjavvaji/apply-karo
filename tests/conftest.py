"""Test isolation: every test runs against a throwaway APPLYKARO_HOME, no network, no real LLM.

APPLYKARO_HOME must be set BEFORE applykaro is imported: config.py resolves paths at import time and
db.py creates the schema at import time.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import os
import tempfile
from pathlib import Path

_HOME = tempfile.mkdtemp(prefix="applykaro-test-")
os.environ["APPLYKARO_HOME"] = _HOME
for _k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SENDER_NAME", "ANTHROPIC_API_KEY",
           "TELEGRAM_API_ID", "TELEGRAM_API_HASH"):
    os.environ.pop(_k, None)

import pytest  # noqa: E402

from applykaro import config, db, llm  # noqa: E402

assert Path(config.ROOT).resolve() == Path(_HOME).resolve(), "tests must never touch the real project data"

TABLES = ("replies", "emails", "jobs", "raw_posts", "runs", "kv")


def _no_llm(system, prompt, schema, model):
    raise AssertionError("unexpected LLM call in test (set llm.FAKE)")


class _NoNetwork:
    def __init__(self, *a, **kw):
        raise AssertionError("tests must not open real network connections")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """Clean DB + home dir, block network and the real LLM for every test."""
    with db.tx() as c:
        for t in TABLES:
            c.execute(f"DELETE FROM {t}")
    for p in (config.SETTINGS_FILE, config.PROFILE_FILE, config.ENV_FILE):
        p.unlink(missing_ok=True)
    for p in list(config.ROOT.glob("*.pdf")) + list(config.WHATSAPP_DIR.glob("*")):
        p.unlink()
    for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SENDER_NAME", "ANTHROPIC_API_KEY",
              "TELEGRAM_API_ID", "TELEGRAM_API_HASH"):
        monkeypatch.delenv(k, raising=False)
    import imaplib
    import smtplib
    monkeypatch.setattr(smtplib, "SMTP_SSL", _NoNetwork)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", _NoNetwork)
    monkeypatch.setattr(llm, "FAKE", _no_llm)
    yield


@pytest.fixture
def gmail(monkeypatch):
    monkeypatch.setenv("GMAIL_ADDRESS", "koushik.test@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setenv("SENDER_NAME", "Koushik Javvaji")
    return "koushik.test@gmail.com"


@pytest.fixture
def resume():
    p = config.ROOT / "resume.pdf"
    p.write_bytes(b"%PDF-1.4\n% fake resume for tests\n%%EOF\n")
    return p


# ------------------------------------------------------------------ data helpers

def insert_raw(text="Hiring backend engineer at Acme, 1-3 yrs, mail hr@acme.in", source="telegram", ref=None, status="extracted"):
    from applykaro.prefilter import content_hash
    with db.tx() as c:
        cur = c.execute("INSERT INTO raw_posts(source, source_ref, channel, text, content_hash, status) VALUES(?,?,?,?,?,?)",
                        (source, ref or f"t:{os.urandom(6).hex()}", "Test Jobs", text, content_hash(text), status))
        return cur.lastrowid


def insert_job(**kw) -> int:
    raw_id = kw.pop("raw_id", None) or insert_raw()
    row = {
        "raw_id": raw_id, "dedupe_key": f"k{os.urandom(6).hex()}", "company": "Razorpay", "role": "Backend Engineer (SDE-1)",
        "location": "Bengaluru", "work_mode": "hybrid", "exp_min": 1, "exp_max": 3, "salary": "18-25 LPA",
        "skills": db.jl(["Java", "Spring Boot", "Kafka"]), "apply_emails": db.jl(["careers@razorpay.com"]),
        "apply_links": db.jl([]), "apply_method": "email", "summary": "Payments infra team", "source": "telegram",
        "channel": "Test Jobs", "status": "new", "fit_score": 80,
    }
    row.update(kw)
    for k in ("skills", "apply_emails", "apply_links", "fit_reasons", "red_flags"):
        if isinstance(row.get(k), list):
            row[k] = db.jl(row[k])
    cols = ", ".join(row)
    with db.tx() as c:
        return c.execute(f"INSERT INTO jobs({cols}) VALUES({', '.join('?' * len(row))})", tuple(row.values())).lastrowid


def insert_email(job_id: int, **kw) -> int:
    row = {"job_id": job_id, "kind": "application", "to_addr": "careers@razorpay.com",
           "subject": "SDE-1 Backend | 1.5 yrs payouts @ Pine Labs | Koushik",
           "body": "Hi Razorpay team,\n\nI'd like to apply for the SDE-1 Backend role. Resume attached.\n\nKoushik",
           "angle": "domain_match", "status": "draft"}
    sent_ago = kw.pop("sent_days_ago", None)
    row.update(kw)
    cols = ", ".join(row)
    with db.tx() as c:
        eid = c.execute(f"INSERT INTO emails({cols}) VALUES({', '.join('?' * len(row))})", tuple(row.values())).lastrowid
        if sent_ago is not None:
            c.execute("UPDATE emails SET sent_at=datetime('now', ?) WHERE id=?", (f"-{sent_ago} days", eid))
    return eid


def fetchone(sql, *args):
    with db.tx() as c:
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None


def fetchall(sql, *args):
    with db.tx() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


# ------------------------------------------------------------------ fake mail servers

class FakeSMTP:
    """Stand-in for smtplib.SMTP_SSL that records what would have been sent."""
    sent: list = []
    logins: list = []
    fail_with: Exception | None = None

    def __init__(self, host, port, context=None, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, pw):
        FakeSMTP.logins.append((user, pw))

    def send_message(self, msg):
        if FakeSMTP.fail_with:
            raise FakeSMTP.fail_with
        FakeSMTP.sent.append(email.message_from_bytes(msg.as_bytes(), policy=email.policy.default))


@pytest.fixture
def fake_smtp(monkeypatch):
    import smtplib
    FakeSMTP.sent, FakeSMTP.logins, FakeSMTP.fail_with = [], [], None
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


class FakeIMAP:
    """Minimal imaplib.IMAP4_SSL: UID SEARCH (SINCE/FROM) and UID FETCH (headers or full body)."""

    def __init__(self, messages: dict[int, bytes]):
        self.messages = messages
        self.searches: list[str] = []
        self.fetches: list[tuple] = []
        self.selected = None
        self.logged_out = False

    def __call__(self, host, *a, **kw):  # used as the IMAP4_SSL "class"
        return self

    def login(self, user, pw):
        return "OK", [b"logged in"]

    def select(self, box, readonly=False):
        self.selected = (box, readonly)
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, cmd, *args):
        if cmd == "search":
            criteria = args[-1]
            self.searches.append(criteria)
            uids = sorted(self.messages)
            if 'FROM "' in criteria:
                who = criteria.split('FROM "', 1)[1].split('"', 1)[0].lower()
                uids = [u for u in uids if who in (email.message_from_bytes(self.messages[u])["From"] or "").lower()]
            return "OK", [b" ".join(str(u).encode() for u in uids)]
        if cmd == "fetch":
            uid, spec = args
            self.fetches.append((uid, spec))
            ids = uid.split(b",") if isinstance(uid, bytes) else str(uid).split(",")  # real IMAP accepts uid sets
            out = []
            for one in ids:
                raw = self.messages[int(one)]
                if "HEADER.FIELDS" in spec:
                    raw = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0] + b"\r\n\r\n"
                out += [(f"{int(one)} (UID {int(one)} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
            return "OK", out
        raise AssertionError(f"unexpected IMAP command {cmd}")

    def logout(self):
        self.logged_out = True
        return "BYE", [b""]


@pytest.fixture
def fake_imap(monkeypatch):
    import imaplib

    def install(messages: dict[int, bytes]) -> FakeIMAP:
        fake = FakeIMAP(messages)
        monkeypatch.setattr(imaplib, "IMAP4_SSL", fake)
        return fake
    return install


def make_mail(frm, subject, body, *, to="koushik.test@gmail.com", date=None,
              in_reply_to=None, references=None, html=None, message_id=None) -> bytes:
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"] = frm
    m["To"] = to
    m["Subject"] = subject
    m["Date"] = date or email.utils.formatdate(localtime=True)
    m["Message-ID"] = message_id or f"<{os.urandom(5).hex()}@mail.example.org>"
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
    if references:
        m["References"] = references
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    return m.as_bytes()
