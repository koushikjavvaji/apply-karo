"""Local dashboard (FastAPI). Binds to 127.0.0.1 only."""
from __future__ import annotations

import webbrowser
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from .. import actions, config, db, doctor, drafter, extract, mailer, pipeline, profile as profile_mod
from ..sources import whatsapp

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Apply Karo", docs_url=None, redoc_url=None)


@app.exception_handler(ValueError)
async def _value_error(_, exc: ValueError):
    return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


# ------------------------------------------------------------------ read

@app.get("/api/overview")
def overview():
    with db.tx() as c:
        counts = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
        drafts = c.execute("SELECT COUNT(*) n FROM emails WHERE status='draft'").fetchone()["n"]
        followups = c.execute("SELECT COUNT(*) n FROM emails WHERE status='draft' AND kind='followup'").fetchone()["n"]
        sent = c.execute("SELECT COUNT(*) n FROM emails WHERE status='sent' AND kind='application'").fetchone()["n"]
        replied_jobs = c.execute("SELECT COUNT(DISTINCT job_id) n FROM replies WHERE classification IN ('positive','rejection','other')").fetchone()["n"]
        positive = c.execute("SELECT COUNT(DISTINCT job_id) n FROM replies WHERE classification='positive'").fetchone()["n"]
        today_new = c.execute("SELECT COUNT(*) n FROM jobs WHERE created_at >= datetime('now','-1 day')").fetchone()["n"]
        last_run = c.execute("SELECT started_at, finished_at, stats FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        angles = [dict(r) for r in c.execute("""
            SELECT e.angle, COUNT(*) sent,
                   SUM(CASE WHEN EXISTS(SELECT 1 FROM replies r WHERE r.job_id=e.job_id AND r.classification IN ('positive','other')) THEN 1 ELSE 0 END) replies,
                   SUM(CASE WHEN EXISTS(SELECT 1 FROM replies r WHERE r.job_id=e.job_id AND r.classification='positive') THEN 1 ELSE 0 END) positive
            FROM emails e WHERE e.kind='application' AND e.status='sent' GROUP BY e.angle ORDER BY sent DESC""")]
        sources = [dict(r) for r in c.execute("""
            SELECT j.source, COUNT(*) jobs, ROUND(AVG(j.fit_score)) avg_fit,
                   SUM(CASE WHEN j.status IN ('applied','replied','interview','offer','rejected') THEN 1 ELSE 0 END) applied,
                   SUM(CASE WHEN j.status IN ('replied','interview','offer') THEN 1 ELSE 0 END) replies
            FROM jobs j GROUP BY j.source ORDER BY jobs DESC""")]
        daily = [dict(r) for r in c.execute("""
            SELECT date(sent_at) d, COUNT(*) n FROM emails WHERE status='sent' AND sent_at >= datetime('now','-14 days')
            GROUP BY date(sent_at) ORDER BY d""")]
    return {
        "counts": counts, "drafts": drafts, "followups_due": followups, "sent": sent,
        "replied": replied_jobs, "positive": positive, "today_new": today_new,
        "reply_rate": round(100 * replied_jobs / sent, 1) if sent else None,
        "last_run": dict(last_run) if last_run else None,
        "angles": angles, "sources": sources, "daily_sends": daily,
        "running": pipeline.STATE["running"], "sent_today": actions.sent_today(), "daily_cap": actions.DAILY_SEND_CAP,
    }


@app.get("/api/jobs")
def jobs(view: str = "today", q: str = "", limit: int = 200):
    where, args = [], []
    views = {
        "today": "j.status IN ('shortlisted','drafted')",
        "all": "j.status NOT IN ('ignored')",
        "new": "j.status='new'",
        "applied": "j.status='applied'",
        "pipeline": "j.status IN ('replied','interview','offer','rejected')",
        "ignored": "j.status='ignored'",
        "email_only": "j.apply_method IN ('email','both') AND j.status IN ('new','shortlisted','drafted')",
    }
    where.append(views.get(view, views["today"]))
    if q:
        where.append("(j.company LIKE ? OR j.role LIKE ? OR j.location LIKE ? OR j.skills LIKE ? OR j.summary LIKE ?)")
        args += [f"%{q}%"] * 5
    sql = f"""SELECT j.*, (SELECT COUNT(*) FROM emails e WHERE e.job_id=j.id AND e.status='draft') AS n_drafts,
                     (SELECT MAX(sent_at) FROM emails e WHERE e.job_id=j.id AND e.status='sent') AS last_sent,
                     (SELECT classification FROM replies r WHERE r.job_id=j.id ORDER BY received_at DESC LIMIT 1) AS reply_class
              FROM jobs j WHERE {' AND '.join(where)}
              ORDER BY COALESCE(j.fit_score,-1) DESC, j.id DESC LIMIT ?"""
    with db.tx() as c:
        rows = [db.job_dict(r) for r in c.execute(sql, (*args, limit)).fetchall()]
    return rows


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: int):
    with db.tx() as c:
        j = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not j:
            raise HTTPException(404)
        raw = c.execute("SELECT text, url, channel, source FROM raw_posts WHERE id=?", (j["raw_id"],)).fetchone()
        emails = [dict(r) for r in c.execute("SELECT * FROM emails WHERE job_id=? AND status!='discarded' ORDER BY id", (job_id,))]
        replies = [dict(r) for r in c.execute("SELECT * FROM replies WHERE job_id=? ORDER BY received_at", (job_id,))]
    return {"job": db.job_dict(j), "raw": dict(raw) if raw else None, "emails": emails, "replies": replies}


@app.get("/api/drafts")
def drafts():
    with db.tx() as c:
        rows = [dict(r) for r in c.execute("""
            SELECT e.*, j.company, j.role, j.fit_score, j.location FROM emails e JOIN jobs j ON j.id=e.job_id
            WHERE e.status='draft' ORDER BY e.kind DESC, j.fit_score DESC""")]
    return rows


@app.get("/api/run")
def run_status():
    return {"running": pipeline.STATE["running"], "log": pipeline.STATE["log"][-80:], "last": pipeline.STATE["last"]}


@app.get("/api/settings")
def get_settings():
    s = config.load_settings()
    prof = profile_mod.load_profile()
    return {
        "settings": s,
        "profile": {k: v for k, v in (prof or {}).items() if k != "_resume_text"} if prof else None,
        "doctor": [{"name": n, "ok": ok, "detail": d} for n, ok, d in doctor.checks()],
        "sources": pipeline.available_sources(),
    }


# ------------------------------------------------------------------ write

@app.post("/api/run")
def run_now(payload: dict = Body(default={})):
    started = pipeline.run_in_background(sources=payload.get("sources") or None, draft=payload.get("draft", True))
    return {"started": started, "running": True}


@app.post("/api/jobs/{job_id}/status")
def job_status(job_id: int, payload: dict = Body(...)):
    actions.set_status(job_id, payload["status"])
    return {"ok": True}


@app.post("/api/jobs/{job_id}/draft")
def job_draft(job_id: int, payload: dict = Body(default={})):
    with db.tx() as c:
        j = c.execute("SELECT apply_emails FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not j:
        raise HTTPException(404)
    return drafter.draft_for_job(job_id, model=payload.get("model"))


@app.post("/api/emails/{email_id}")
def email_update(email_id: int, payload: dict = Body(...)):
    actions.update_draft(email_id, payload.get("subject", ""), payload.get("body", ""), payload.get("to_addr", ""))
    return {"ok": True}


@app.post("/api/emails/{email_id}/send")
def email_send(email_id: int, payload: dict = Body(default={})):
    try:
        return actions.send_email(email_id, payload.get("subject"), payload.get("body"), payload.get("to_addr"))
    except ValueError:
        raise
    except Exception as e:  # SMTP errors etc.
        raise HTTPException(502, detail=str(e))


@app.post("/api/emails/{email_id}/discard")
def email_discard(email_id: int):
    actions.discard_draft(email_id)
    return {"ok": True}


@app.post("/api/paste")
def paste(payload: dict = Body(...)):
    text = (payload.get("text") or "").strip()
    if len(text) < 20:
        raise ValueError("paste at least one full job post")
    items = whatsapp.from_paste(text, payload.get("label") or "pasted")
    res = extract.ingest(items)
    # pasted posts are explicitly chosen by you: never drop them as 'non-job' by the keyword pre-filter
    with db.tx() as c:
        c.execute("UPDATE raw_posts SET status='new' WHERE status='skipped' AND source='manual'")
    if payload.get("process", True):
        pipeline.run_in_background(sources=[], draft=True)
    return {"items": len(items), **res}


@app.post("/api/upload/whatsapp")
async def upload_whatsapp(file: UploadFile):
    name = Path(file.filename or "chat.txt").name
    if not name.lower().endswith((".txt", ".zip")):
        raise ValueError("upload the exported .txt or .zip")
    dest = config.WHATSAPP_DIR / name
    dest.write_bytes(await file.read())
    return {"saved": name}


@app.post("/api/upload/resume")
async def upload_resume(file: UploadFile):
    if not (file.filename or "").lower().endswith(".pdf"):
        raise ValueError("resume must be a PDF")
    dest = config.ROOT / "resume.pdf"
    dest.write_bytes(await file.read())
    prof = profile_mod.build_profile(force=True)
    return {"ok": True, "profile": {k: v for k, v in (prof or {}).items() if k != "_resume_text"}}


@app.post("/api/settings")
def save_settings(payload: dict = Body(...)):
    s = config.load_settings()
    allowed = {"target_roles", "preferred_locations", "max_experience_years", "daily_top_n", "followup_after_days",
               "max_followups", "telegram_chats", "telegram_lookback_hours", "model_fast", "model_smart", "llm_backend"}
    for k, v in payload.items():
        if k in allowed:
            s[k] = v
    config.save_settings(s)
    return {"ok": True}


@app.post("/api/profile/notes")
def profile_notes(payload: dict = Body(...)):
    prof = profile_mod.load_profile() or {}
    prof["_manual_notes"] = (payload.get("notes") or "").strip()
    import json
    config.PROFILE_FILE.write_text(json.dumps(prof, indent=2, ensure_ascii=False))
    return {"ok": True}


@app.get("/api/telegram/chats")
def telegram_chats():
    import asyncio
    from ..sources import telegram
    try:
        return asyncio.run(telegram.list_all_chats())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, detail=str(e))


@app.post("/api/replies/check")
def replies_check():
    res = mailer.check_replies()
    f = drafter.draft_followups()
    return {**res, **f}


def serve(port: int = 8765, open_browser: bool = False) -> None:
    import uvicorn

    url = f"http://127.0.0.1:{port}"
    print(f"Apply Karo dashboard: {url}")
    if open_browser:
        webbrowser.open(url)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
