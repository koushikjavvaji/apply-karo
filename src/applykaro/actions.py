"""User actions shared by the dashboard and CLI: send, mark applied, ignore, etc."""
from __future__ import annotations

import email.utils
import re

from . import db, mailer, profile as profile_mod

VALID_STATUSES = {"new", "shortlisted", "drafted", "applied", "replied", "interview", "offer", "rejected", "ignored"}

# Send guards: never mail the same address twice for the same job, and cap daily volume (Gmail limits/spam safety)
DAILY_SEND_CAP = 40

ADDR_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")


def sent_today() -> int:
    # "today" in the user's local day (IST), not UTC: otherwise the cap resets at 05:30 IST
    with db.tx() as c:
        return c.execute(
            "SELECT COUNT(*) n FROM emails WHERE status IN ('sent','sending')"
            " AND sent_at >= datetime('now','localtime','start of day','utc')").fetchone()["n"]


def normalize_recipients(raw: str) -> str:
    """'HR <HR@Acme.in>; mailto:jobs@acme.in?subject=x' -> 'hr@acme.in, jobs@acme.in'. ValueError if any is invalid."""
    raw = re.sub(r"(?i)mailto:([^\s,;?]+)(\?[^\s,;]*)?", r"\1", raw or "").replace(";", ",").strip()
    if "<" not in raw:
        raw = re.sub(r"[\s,]+", ",", raw)
    out: list[str] = []
    for name, addr in email.utils.getaddresses([raw]):
        addr = (addr or name).strip().strip("<>.").lower()
        if not addr:
            continue
        if not ADDR_RE.match(addr):
            raise ValueError(f"invalid recipient: {addr!r}")
        if addr not in out:
            out.append(addr)
    if not out:
        raise ValueError("no valid recipient")
    return ", ".join(out)


def send_email(email_id: int, subject: str | None = None, body: str | None = None, to_addr: str | None = None) -> dict:
    with db.tx() as c:
        e = c.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
        if not e:
            raise ValueError("email not found")
        if e["status"] in ("sent", "sending"):
            raise ValueError("already sent")
        if e["status"] == "discarded":
            raise ValueError("this draft was discarded")
        subject = " ".join((subject if subject is not None else e["subject"] or "").split())
        body = (body if body is not None else e["body"] or "").strip()
        to_addr = normalize_recipients(to_addr if to_addr is not None else e["to_addr"] or "")
        if not subject:
            raise ValueError("subject is empty")
        if not body:
            raise ValueError("body is empty")
        if e["kind"] == "application":
            prior = c.execute("SELECT to_addr FROM emails WHERE job_id=? AND kind='application' AND status IN ('sent','sending')"
                              " AND id!=?", (e["job_id"], email_id)).fetchall()
            already = {a.strip().lower() for r in prior for a in (r["to_addr"] or "").split(",")}
            if already & set(to_addr.split(", ")):
                raise ValueError("already applied to this address for this job")
        else:
            reply = c.execute("SELECT 1 FROM replies WHERE job_id=? AND classification NOT IN ('auto_reply','bounce')",
                              (e["job_id"],)).fetchone()
            if reply:
                raise ValueError("they already replied to this application; answer that thread instead of following up")
        c.execute("UPDATE emails SET subject=?, body=?, to_addr=? WHERE id=?", (subject, body, to_addr, email_id))
    if sent_today() >= DAILY_SEND_CAP:
        raise ValueError(f"daily cap of {DAILY_SEND_CAP} sends reached (protects your Gmail from spam flags)")
    attach = None
    if e["kind"] == "application":
        attach = profile_mod.resume_path()
        if not attach:
            raise ValueError("no resume PDF found: add resume.pdf before sending applications")
    in_reply_to = e["message_id"] if e["kind"] == "followup" else None
    # Claim the row atomically: a double-click / two tabs must not send the same email twice.
    with db.tx() as c:
        claimed = c.execute("UPDATE emails SET status='sending', sent_at=datetime('now') WHERE id=? AND status IN ('draft','failed')",
                            (email_id,)).rowcount
    if not claimed:
        raise ValueError("already sent")
    try:
        mid = mailer.send(to_addr, subject, body, attachment=attach, in_reply_to=in_reply_to)
    except Exception as ex:
        with db.tx() as c:
            c.execute("UPDATE emails SET status='draft', sent_at=NULL, error=? WHERE id=?", (str(ex)[:500], email_id))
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


def update_draft(email_id: int, subject: str | None, body: str | None, to_addr: str | None) -> None:
    """Save edits to a draft. None keeps the stored value (a partial update must not wipe the recipient)."""
    with db.tx() as c:
        c.execute("UPDATE emails SET subject=COALESCE(?, subject), body=COALESCE(?, body), to_addr=COALESCE(?, to_addr)"
                  " WHERE id=? AND status='draft'",
                  (None if subject is None else " ".join(subject.split()),
                   None if body is None else body.strip(),
                   None if to_addr is None else to_addr.strip(), email_id))


def discard_draft(email_id: int) -> None:
    with db.tx() as c:
        c.execute("UPDATE emails SET status='discarded' WHERE id=? AND status='draft'", (email_id,))
