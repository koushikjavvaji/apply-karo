"""`applykaro cloud-push`: copy your local Apply Karo (jobs, emails, settings, profile, resume) into the cloud DB.

Run with TURSO_DATABASE_URL / TURSO_AUTH_TOKEN in the environment (e.g. from `vercel env pull`).
Safe to re-run: rows are upserted by primary key; files are overwritten with the local versions.
"""
from __future__ import annotations

import json
import os
import sqlite3

from . import config

TABLES = ["raw_posts", "jobs", "emails", "replies", "runs", "kv"]  # parents before children (foreign keys)


def push(include_history: bool = True) -> dict:
    url, token = os.environ.get("TURSO_DATABASE_URL", ""), os.environ.get("TURSO_AUTH_TOKEN", "")
    if not url:
        raise SystemExit("TURSO_DATABASE_URL is not set (run `vercel env pull .env.cloud` and export it).")
    import libsql

    local = sqlite3.connect(config.DB_FILE)
    local.row_factory = sqlite3.Row
    remote = libsql.connect(url, auth_token=token)

    from . import db
    remote.executescript(db.SCHEMA)
    for table, col, ddl in db.MIGRATIONS:
        cols = {r[1] for r in remote.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            remote.execute(ddl)
    remote.commit()

    counts = {}
    for t in TABLES if include_history else ["kv"]:
        rows = local.execute(f"SELECT * FROM {t}").fetchall()
        if t == "kv":
            rows = [r for r in rows if r["k"] not in ("run_lock", "run_state")]
        if not rows:
            counts[t] = 0
            continue
        cols = rows[0].keys()
        sql = f"INSERT OR REPLACE INTO {t}({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})"
        for i in range(0, len(rows), 200):
            for r in rows[i:i + 200]:
                remote.execute(sql, tuple(r[c] for c in cols))
            remote.commit()
        counts[t] = len(rows)

    # small files: settings (cloud defaults: Sonnet writes, Haiku sorts), profile, resume
    import base64
    files = {}
    settings = config.load_settings()
    settings["model_fast"] = "haiku"
    settings["model_smart"] = "sonnet"
    settings["llm_backend"] = "auto"
    files["data/settings.json"] = json.dumps(settings, indent=2, ensure_ascii=False).encode()
    prof = config.store_get("data/profile.json")
    if prof:
        files["data/profile.json"] = prof
    from . import profile as profile_mod
    rp = profile_mod.resume_path()
    if rp:
        files["resume.pdf"] = rp.read_bytes()
    for name, data in files.items():
        remote.execute("INSERT INTO files(name, data, updated_at) VALUES(?,?,datetime('now'))"
                       " ON CONFLICT(name) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                       (name, base64.b64encode(data).decode("ascii")))
    remote.commit()
    counts["files"] = sorted(files)
    return counts
