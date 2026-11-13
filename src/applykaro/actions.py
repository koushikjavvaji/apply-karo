"""User actions shared by the dashboard and CLI: send, mark applied, ignore, etc."""
from __future__ import annotations

from . import db, mailer, profile as profile_mod

VALID_STATUSES = {"new", "shortlisted", "drafted", "applied", "replied", "interview", "offer", "rejected", "ignored"}

# Send guards: never mail the same address twice for the same job, and cap daily volume (Gmail limits/spam safety)
DAILY_SEND_CAP = 40


def sent_today() -> int:
    with db.tx() as c:
        return c.execute("SELECT COUNT(*) n FROM emails WHERE status='sent' AND sent_at >= datetime('now','start of day')").fetchone()["n"]


def send_email(email_id: int, subject: str | None = None, body: str | None = None, to_addr: str | None = None) -> dict:
    with db.tx() as c:
        e = c.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
        if not e:
            raise ValueError("email not found")
        if e["status"] == "sent":
            raise ValueError("already sent")
        subject = (subject if subject is not None else e["subject"]).strip()
        body = (body if body is not None else e["body"]).strip()
        to_addr = (to_addr if to_addr is not None else e["to_addr"] or "").strip()
        if not to_addr or "@" not in to_addr:
            raise ValueError("no valid recipient")
        if e["kind"] == "application":
            dup = c.execute("SELECT 1 FROM emails WHERE job_id=? AND kind='application' AND status='sent' AND lower(to_addr)=lower(?)",
                            (e["job_id"], to_addr)).fetchone()
            if dup:
                raise ValueError("already applied to this address for this job")
        c.execute("UPDATE emails SET subject=?, body=?, to_addr=? WHERE id=?", (subject, body, to_addr, email_id))
    if sent_today() >= DAILY_SEND_CAP:
        raise ValueError(f"daily cap of {DAILY_SEND_CAP} sends reached (protects your Gmail from spam flags)")
    resume = profile_mod.resume_path()
    attach = resume if e["kind"] == "application" else None
    in_reply_to = e["message_id"] if e["kind"] == "followup" else None
    try:
        mid = mailer.send(to_addr, subject, body, attachment=attach, in_reply_to=in_reply_to)
    except Exception as ex:
        with db.tx() as c:
            c.execute("UPDATE emails SET status='draft', error=? WHERE id=?", (str(ex)[:500], email_id))
        raise
    with db.tx() as c:
        c.execute("UPDATE emails SET status='sent', message_id=?, sent_at=datetime('now'), error=NULL WHERE id=?", (mid, email_id))
        if e["kind"] == "application":
            c.execute("UPDATE jobs SET status='applied', updated_at=datetime('now') WHERE id=? AND status NOT IN ('replied','interview','offer','rejected')",
                      (e["job_id"],))
    return {"ok": True, "message_id": mid, "attached": attach.name if attach else None}


def set_status(job_id: int, status: str) -> None:
    if status not in VALID_STATUSES:
        raise ValueError(f"bad status {status}")
    with db.tx() as c:
        c.execute("UPDATE jobs SET status=?, updated_at=datetime('now') WHERE id=?", (status, job_id))
        if status in ("ignored", "rejected"):
            c.execute("UPDATE emails SET status='discarded' WHERE job_id=? AND status='draft'", (job_id,))


def update_draft(email_id: int, subject: str, body: str, to_addr: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE emails SET subject=?, body=?, to_addr=? WHERE id=? AND status='draft'",
                  (subject.strip(), body.strip(), to_addr.strip(), email_id))


def discard_draft(email_id: int) -> None:
    with db.tx() as c:
        c.execute("UPDATE emails SET status='discarded' WHERE id=? AND status='draft'", (email_id,))
