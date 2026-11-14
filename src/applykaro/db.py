"""Tiny SQLite store. One file, no server."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_posts (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,            -- telegram | gmail | whatsapp | manual
    source_ref TEXT UNIQUE,          -- stable id from the source; prevents re-ingest
    channel TEXT,
    posted_at TEXT,
    url TEXT,
    text TEXT NOT NULL,
    content_hash TEXT,
    status TEXT DEFAULT 'new',       -- new | skipped | dup | extracted | not_job | error
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_raw_status ON raw_posts(status);
CREATE INDEX IF NOT EXISTS ix_raw_hash ON raw_posts(content_hash);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    raw_id INTEGER REFERENCES raw_posts(id),
    dedupe_key TEXT UNIQUE,          -- company|role normalized
    company TEXT,
    role TEXT,
    location TEXT,
    work_mode TEXT,
    exp_min REAL,
    exp_max REAL,
    salary TEXT,
    skills TEXT,                     -- json list
    apply_emails TEXT,               -- json list
    apply_links TEXT,                -- json list
    apply_method TEXT,               -- email | link | both | unknown
    deadline TEXT,
    summary TEXT,
    source TEXT,
    channel TEXT,
    source_url TEXT,
    posted_at TEXT,
    seen_count INTEGER DEFAULT 1,    -- how many groups reposted it (popularity signal)
    fit_score INTEGER,
    fit_reasons TEXT,                -- json list
    red_flags TEXT,                  -- json list
    status TEXT DEFAULT 'new',       -- new | shortlisted | drafted | applied | replied | interview | rejected | ignored
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY,
    job_id INTEGER REFERENCES jobs(id),
    kind TEXT DEFAULT 'application', -- application | followup
    to_addr TEXT,
    subject TEXT,
    body TEXT,
    angle TEXT,                      -- which pitch angle was used (for learning what works)
    status TEXT DEFAULT 'draft',     -- draft | sent | failed | discarded
    message_id TEXT,
    sent_at TEXT,
    error TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_emails_job ON emails(job_id);

CREATE TABLE IF NOT EXISTS replies (
    id INTEGER PRIMARY KEY,
    email_id INTEGER REFERENCES emails(id),
    job_id INTEGER REFERENCES jobs(id),
    from_addr TEXT,
    subject TEXT,
    snippet TEXT,
    received_at TEXT,
    classification TEXT,             -- positive | rejection | auto_reply | other
    imap_uid TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT,
    finished_at TEXT,
    stats TEXT,
    log TEXT
);

CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def tx():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


MIGRATIONS = [
    # (table, column, DDL) - additive only, so existing databases upgrade in place
    ("jobs", "outreach", "ALTER TABLE jobs ADD COLUMN outreach TEXT"),  # json: referral kit for link-apply jobs
    ("emails", "auto", "ALTER TABLE emails ADD COLUMN auto INTEGER DEFAULT 0"),  # 1 = sent by auto-send, not by a click
]


def init() -> None:
    with tx() as c:
        c.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                c.execute(ddl)


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def jl(v) -> str:
    """JSON-encode a list column. A bare string (LLM said "Java, Spring" instead of a list) becomes [str]."""
    if isinstance(v, str):
        v = [v] if v.strip() else []
    elif isinstance(v, (tuple, set)):
        v = list(v)
    return json.dumps(v or [], ensure_ascii=False)


def pj(v, default=None):
    fallback = default if default is not None else []
    if isinstance(v, (list, dict)):
        return v  # already decoded
    if v is None or v == "" or isinstance(v, bytes) and not v:
        return fallback
    try:
        out = json.loads(v)
    except (json.JSONDecodeError, TypeError, ValueError):
        return fallback
    return fallback if out is None else out


def kv_get(key: str, default: str = "") -> str:
    with tx() as c:
        r = c.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return r["v"] if r else default


def kv_set(key: str, value: str) -> None:
    with tx() as c:
        c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))


def job_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("skills", "apply_emails", "apply_links", "fit_reasons", "red_flags"):
        d[k] = pj(d.get(k))
    if "outreach" in d:
        d["outreach"] = pj(d.get("outreach"), default={}) or None
    return d


init()
