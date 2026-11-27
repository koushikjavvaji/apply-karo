"""Local dashboard (FastAPI). Binds to 127.0.0.1 only.

Security model (it is a local app, but any website you visit can talk to localhost):
- Host header must be 127.0.0.1 / localhost / [::1]          -> blocks DNS-rebinding attacks;
- every /api/ request must carry `X-Requested-With: applykaro` -> a cross-site page cannot add that header
  without a CORS preflight, which this app never grants, so CSRF (e.g. a hidden form that triggers a send) fails;
- a present Origin / Sec-Fetch-Site must be this very origin    -> belt and braces for the above;
- strict CSP + frame-ancestors 'none'                           -> no clickjacking of the Send button, no foreign scripts;
- uploads are size-capped, type-checked and saved under a sanitised name.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from .. import actions, config, db, doctor, drafter, extract, llm, mailer, pipeline, profile as profile_mod
from ..sources import whatsapp

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Apply Karo", docs_url=None, redoc_url=None, openapi_url=None)

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "applykaro"
MAX_BODY = 30 * 1024 * 1024          # any request
MAX_WHATSAPP = 25 * 1024 * 1024      # an exported chat .zip without media is usually < 2 MB
MAX_RESUME = 10 * 1024 * 1024
KNOWN_SOURCES = {"telegram", "gmail", "whatsapp"}

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'; "
       "object-src 'none'")
SEC_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def _host_ok(host: str) -> bool:
    if not host:
        return False
    if host.startswith("["):  # [::1]:8765
        name = host.split("]")[0] + "]"
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return name.lower() in ALLOWED_HOSTS


def _deny(msg: str, code: int = 403) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=code, headers=SEC_HEADERS)


# ------------------------------------------------------------------ cloud login (Vercel)
# Locally the app is bound to 127.0.0.1 and needs no login. In the cloud it has a public URL, so every page
# and API call needs a session cookie, obtained with APP_PASSWORD. The cron endpoint uses CRON_SECRET instead.
SESSION_COOKIE = "ak_session"
SESSION_DAYS = 30
PUBLIC_PATHS = {"/login", "/api/cron/daily", "/favicon.ico"}


def _session_key() -> bytes:
    secret = config.env("SESSION_SECRET") or config.env("APP_PASSWORD")
    return hashlib.sha256(("applykaro-session:" + secret).encode()).digest()


def _make_session() -> str:
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    sig = hmac.new(_session_key(), exp.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _session_ok(value: str | None) -> bool:
    if not value or "." not in value:
        return False
    exp, sig = value.split(".", 1)
    good = hmac.new(_session_key(), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good) and exp.isdigit() and int(exp) > time.time()


LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Apply Karo · Sign in</title>
<style>:root{--bg:#f7f7f5;--panel:#fff;--ink:#1d1d1b;--muted:#686863;--line:#e4e4df;--btn:#262624;--btn-ink:#fff;--bad:#9f3030}
@media (prefers-color-scheme:dark){:root{--bg:#161616;--panel:#1e1e1e;--ink:#e8e8e6;--muted:#9b9b96;--line:#2e2e2d;--btn:#e8e8e6;--btn-ink:#161616;--bad:#d98b87}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--ink);padding:16px;
font:15px/1.5 ui-sans-serif,-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
form{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:28px 26px;width:100%;max-width:350px}
h1{font-size:21px;letter-spacing:-.02em;margin:0 0 4px}h1 span{color:var(--muted);font-weight:600}p{color:var(--muted);margin:0 0 18px;font-size:13.5px}
input{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit}
input:focus{outline:2px solid var(--muted);outline-offset:1px}
button{margin-top:12px;width:100%;padding:10px;border:0;border-radius:8px;background:var(--btn);color:var(--btn-ink);font:inherit;font-weight:600;cursor:pointer}
.err{color:var(--bad);font-size:13px;margin-top:10px}</style></head><body>
<form method="post" action="/login"><h1>Apply <span>Karo</span></h1><p>Your private job dashboard.</p>
<input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password" required>
<input type="hidden" name="next" value="__NEXT__"><button type="submit">Sign in</button>__ERR__</form></body></html>"""


# The dashboard's CSP forbids form submissions entirely (form-action 'none'); the login page is the one place
# that needs a real <form>, so it gets its own policy allowing a POST back to this same origin only.
LOGIN_CSP = CSP.replace("form-action 'none'", "form-action 'self'")


def _login_html(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers={"Content-Security-Policy": LOGIN_CSP})


def _safe_next(n: str) -> str:
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


@app.get("/login")
def login_page(next: str = "/"):
    from html import escape
    return _login_html(LOGIN_PAGE.replace("__NEXT__", escape(_safe_next(next))).replace("__ERR__", ""))


@app.post("/login")
async def login_submit(request: Request):
    from html import escape
    from urllib.parse import parse_qs
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    pw = (form.get("password") or [""])[0]
    nxt = _safe_next((form.get("next") or ["/"])[0])
    expected = config.env("APP_PASSWORD")
    if not expected or not hmac.compare_digest(pw.encode(), expected.encode()):
        time.sleep(1.0)  # slow down guessing
        return _login_html(LOGIN_PAGE.replace("__NEXT__", escape(nxt)).replace(
            "__ERR__", '<div class="err">Wrong password.</div>'), 401)
    resp = RedirectResponse(nxt, status_code=303)
    resp.set_cookie(SESSION_COOKIE, _make_session(), max_age=SESSION_DAYS * 86400, httponly=True,
                    secure=True, samesite="lax", path="/")
    return resp


@app.get("/api/cron/daily")
def cron_daily(request: Request):
    """Vercel Cron (vercel.json) calls this once a day with `Authorization: Bearer $CRON_SECRET`."""
    secret = config.env("CRON_SECRET")
    auth = request.headers.get("authorization", "")
    if not secret or not hmac.compare_digest(auth.encode(), f"Bearer {secret}".encode()):
        return _deny("unauthorized", 401)
    stats = pipeline.run_daily()
    return {"ok": not stats.get("error"), "stats": stats}


@app.middleware("http")
async def guard(request: Request, call_next):
    host = request.headers.get("host", "")
    path = request.url.path
    if config.CLOUD:
        oidc = request.headers.get("x-vercel-oidc-token")
        if oidc:
            llm.OIDC_TOKEN["value"] = oidc  # lets AI Gateway calls authenticate as this deployment
        if path not in PUBLIC_PATHS and not _session_ok(request.cookies.get(SESSION_COOKIE)):
            if path.startswith("/api/"):
                return _deny("not signed in", 401)
            from urllib.parse import quote
            return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
        if path in PUBLIC_PATHS:  # login form and cron do their own checks; no CSRF header on these
            response = await call_next(request)
            for k, v in SEC_HEADERS.items():
                response.headers.setdefault(k, v)
            return response
    elif not _host_ok(host):
        return _deny("bad Host header (Apply Karo only answers on 127.0.0.1 / localhost)", 421)
    if path.startswith("/api/"):
        if request.headers.get(CSRF_HEADER, "").lower() != CSRF_VALUE:
            return _deny("missing X-Requested-With header (cross-site requests are not allowed)")
        origin = request.headers.get("origin")
        if origin is not None:
            o = urlsplit(origin)
            if o.scheme != ("https" if config.CLOUD else "http") or o.netloc.lower() != host.lower():
                return _deny("cross-origin request blocked")
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return _deny("cross-site request blocked")
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > MAX_BODY:
            return _deny("request too large", 413)
    response = await call_next(request)
    for k, v in SEC_HEADERS.items():
        response.headers.setdefault(k, v)
    return response


@app.exception_handler(ValueError)
async def _value_error(_, exc: ValueError):
    return JSONResponse({"error": str(exc)}, status_code=400)


@app.exception_handler(llm.LLMError)
async def _llm_error(_, exc: Exception):
    return JSONResponse({"error": f"Claude call failed: {str(exc)[:400]}"}, status_code=502)


@app.exception_handler(RuntimeError)
async def _runtime_error(_, exc: RuntimeError):
    # used across the app for "not configured" style problems (no resume, no Gmail, Telegram session...)
    return JSONResponse({"error": str(exc)[:500]}, status_code=400)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/clip")
def clip():
    """Opened by the 📥 bookmarklet from any site. Shows what will be added; only the user's click POSTs it (same origin)."""
    return FileResponse(STATIC / "clip.html", headers={"Cache-Control": "no-store"})


def _int(v, name: str, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a whole number") from None
    if not lo <= n <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return n


def _str_list(v, name: str, max_items: int = 60) -> list[str]:
    if isinstance(v, str):
        v = v.split(",")
    if not isinstance(v, list):
        raise ValueError(f"{name} must be a list")
    out = [str(x).strip()[:80] for x in v if str(x).strip()]
    return list(dict.fromkeys(out))[:max_items]


# ------------------------------------------------------------------ read

@app.get("/api/overview")
def overview():
    s = config.load_settings()
    with db.tx() as c:
        counts = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
        drafts = c.execute("SELECT COUNT(*) n FROM emails WHERE status='draft'").fetchone()["n"]
        followups = c.execute("SELECT COUNT(*) n FROM emails WHERE status='draft' AND kind='followup'").fetchone()["n"]
        sent = c.execute("SELECT COUNT(DISTINCT job_id) n FROM emails WHERE status='sent' AND kind='application'").fetchone()["n"]
        replied_jobs = c.execute("""SELECT COUNT(DISTINCT r.job_id) n FROM replies r
            WHERE r.classification IN ('positive','rejection','other')
              AND EXISTS (SELECT 1 FROM emails e WHERE e.job_id=r.job_id AND e.kind='application' AND e.status='sent')""").fetchone()["n"]
        positive = c.execute("SELECT COUNT(DISTINCT job_id) n FROM replies WHERE classification='positive'").fetchone()["n"]
        today_new = c.execute("SELECT COUNT(*) n FROM jobs WHERE created_at >= datetime('now','-1 day')").fetchone()["n"]
        unscored = c.execute("SELECT COUNT(*) n FROM jobs WHERE fit_score IS NULL").fetchone()["n"]
        queued = c.execute("SELECT COUNT(*) n FROM raw_posts WHERE status IN ('new','error')").fetchone()["n"]
        last_run = c.execute("SELECT started_at, finished_at, stats FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        angles = [dict(r) for r in c.execute("""
            SELECT COALESCE(e.angle,'other') angle, COUNT(*) sent,
                   SUM(CASE WHEN EXISTS(SELECT 1 FROM replies r WHERE r.job_id=e.job_id AND r.classification IN ('positive','other','rejection')) THEN 1 ELSE 0 END) replies,
                   SUM(CASE WHEN EXISTS(SELECT 1 FROM replies r WHERE r.job_id=e.job_id AND r.classification='positive') THEN 1 ELSE 0 END) positive
            FROM emails e WHERE e.kind='application' AND e.status='sent' GROUP BY 1 ORDER BY sent DESC""")]
        sources = [dict(r) for r in c.execute("""
            SELECT j.source, COUNT(*) jobs, ROUND(AVG(j.fit_score)) avg_fit,
                   SUM(CASE WHEN j.status IN ('applied','replied','interview','offer','rejected') THEN 1 ELSE 0 END) applied,
                   SUM(CASE WHEN j.status IN ('replied','interview','offer','rejected') THEN 1 ELSE 0 END) replies
            FROM jobs j GROUP BY j.source ORDER BY jobs DESC""")]
        daily = [dict(r) for r in c.execute("""
            SELECT date(sent_at) d, COUNT(*) n FROM emails WHERE status='sent' AND sent_at >= datetime('now','-14 days')
            GROUP BY date(sent_at) ORDER BY d""")]
    return {
        "counts": counts, "drafts": drafts, "followups_due": followups, "sent": sent,
        "replied": replied_jobs, "positive": positive, "today_new": today_new, "unscored": unscored, "queued": queued,
        "reply_rate": round(100 * replied_jobs / sent, 1) if sent else None,
        "last_run": dict(last_run) if last_run else None,
        "angles": angles, "sources": sources, "daily_sends": daily,
        "running": pipeline.run_status()["running"], "cloud": config.CLOUD, "sent_today": actions.sent_today(), "daily_cap": actions.DAILY_SEND_CAP,
        "daily_top_n": s.get("daily_top_n", 10), "followup_after_days": s.get("followup_after_days", 5),
        "setup": {
            "resume": bool(profile_mod.resume_path()), "profile": bool(profile_mod.load_profile()),
            "gmail": mailer.configured(), "telegram": "telegram" in pipeline.available_sources(),
        },
    }


JOB_VIEWS = {
    "today": "j.status IN ('shortlisted','drafted')",
    "all": "j.status NOT IN ('ignored')",
    "new": "j.status='new'",
    "applied": "j.status='applied'",
    "pipeline": "j.status IN ('replied','interview','offer','rejected')",
    "ignored": "j.status='ignored'",
    "email_only": "j.apply_method IN ('email','both') AND j.status IN ('new','shortlisted','drafted')",
}


@app.get("/api/jobs")
def jobs(view: str = "today", q: str = "", limit: int = 200):
    if view not in JOB_VIEWS:
        raise ValueError(f"unknown view {view!r}")
    limit = max(1, min(int(limit), 1000))
    where, args = [JOB_VIEWS[view]], []
    q = q.strip()[:100]
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(" + " OR ".join(f"j.{col} LIKE ? ESCAPE '\\'" for col in
                                        ("company", "role", "location", "skills", "summary", "channel")) + ")")
        args += [like] * 6
    sql = f"""SELECT j.*, (SELECT COUNT(*) FROM emails e WHERE e.job_id=j.id AND e.status='draft') AS n_drafts,
                     (SELECT COUNT(*) FROM emails e WHERE e.job_id=j.id AND e.status='sending') AS n_sending,
                     (SELECT MAX(sent_at) FROM emails e WHERE e.job_id=j.id AND e.status='sent') AS last_sent,
                     (SELECT classification FROM replies r WHERE r.job_id=j.id ORDER BY received_at DESC LIMIT 1) AS reply_class
              FROM jobs j WHERE {' AND '.join(where)}
              ORDER BY COALESCE(j.fit_score,-1) DESC, j.id DESC LIMIT ?"""
    with db.tx() as c:
        return [db.job_dict(r) for r in c.execute(sql, (*args, limit)).fetchall()]


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: int):
    with db.tx() as c:
        j = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not j:
            raise HTTPException(404, "job not found")
        raw = c.execute("SELECT text, url, channel, source FROM raw_posts WHERE id=?", (j["raw_id"],)).fetchone()
        emails = [dict(r) for r in c.execute("SELECT * FROM emails WHERE job_id=? AND status!='discarded' ORDER BY id", (job_id,))]
        replies = [dict(r) for r in c.execute("SELECT * FROM replies WHERE job_id=? ORDER BY received_at", (job_id,))]
    return {"job": db.job_dict(j), "raw": dict(raw) if raw else None, "emails": emails, "replies": replies}


@app.get("/api/drafts")
def drafts():
    with db.tx() as c:
        return [dict(r) for r in c.execute("""
            SELECT e.*, j.company, j.role, j.fit_score, j.location, j.status AS job_status FROM emails e JOIN jobs j ON j.id=e.job_id
            WHERE e.status='draft' ORDER BY e.kind DESC, COALESCE(j.fit_score,-1) DESC, e.id""")]


@app.get("/api/run")
def run_status():
    st = pipeline.STATE
    return {**pipeline.run_status(), "started_at": st.get("started_at"), "queued_rerun": st.get("pending") is not None}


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
    sources = payload.get("sources")
    if sources is not None:
        if not isinstance(sources, list) or any(x not in KNOWN_SOURCES for x in sources):
            raise ValueError(f"sources must be a list of {sorted(KNOWN_SOURCES)}")
        sources = sources or None  # [] from the UI means "everything configured"
    started = pipeline.run_in_background(sources=sources, draft=bool(payload.get("draft", True)))
    return {"started": started, "running": True, "message": None if started else "A run is already in progress"}


def _job_exists(job_id: int) -> None:
    with db.tx() as c:
        if not c.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
            raise HTTPException(404, "job not found")


@app.post("/api/jobs/{job_id}/status")
def job_status(job_id: int, payload: dict = Body(...)):
    _job_exists(job_id)
    actions.set_status(job_id, str(payload.get("status", "")))
    return {"ok": True}


@app.post("/api/jobs/{job_id}/outreach")
def job_outreach(job_id: int, payload: dict = Body(default={})):
    _job_exists(job_id)
    model = payload.get("model")
    if model is not None and model not in llm.API_MODELS:
        raise ValueError(f"model must be one of {sorted(llm.API_MODELS)}")
    return drafter.draft_outreach(job_id, model=model)


@app.post("/api/jobs/{job_id}/draft")
def job_draft(job_id: int, payload: dict = Body(default={})):
    _job_exists(job_id)
    model = payload.get("model")
    if model is not None and model not in llm.API_MODELS:
        raise ValueError(f"model must be one of {sorted(llm.API_MODELS)}")
    return drafter.draft_for_job(job_id, model=model)


def _email_row(email_id: int):
    with db.tx() as c:
        e = c.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
    if not e:
        raise HTTPException(404, "email not found")
    return e


def _clean_fields(payload: dict, e) -> tuple[str, str, str]:
    """Missing fields keep their stored value (a partial update must never blank a draft)."""
    subject = payload.get("subject", e["subject"]) or ""
    body = payload.get("body", e["body"]) or ""
    to_addr = payload.get("to_addr", e["to_addr"]) or ""
    if not all(isinstance(x, str) for x in (subject, body, to_addr)):
        raise ValueError("subject, body and to_addr must be text")
    if re.search(r"[\r\n]", subject + to_addr):
        raise ValueError("subject and recipient must be a single line")
    if len(subject) > 300 or len(body) > 20000 or len(to_addr) > 320:
        raise ValueError("email too long")
    return subject, body, to_addr


@app.post("/api/emails/{email_id}")
def email_update(email_id: int, payload: dict = Body(...)):
    e = _email_row(email_id)
    if e["status"] != "draft":
        raise ValueError(f"this email is already {e['status']}; it can't be edited")
    subject, body, to_addr = _clean_fields(payload, e)
    actions.update_draft(email_id, subject, body, to_addr)
    return {"ok": True}


_sending: set[int] = set()
_sending_lock = threading.Lock()


@app.post("/api/emails/{email_id}/send")
def email_send(email_id: int, payload: dict = Body(default={})):
    e = _email_row(email_id)
    if e["status"] == "discarded":
        raise ValueError("this draft was discarded")
    subject, body, to_addr = _clean_fields(payload, e)
    with _sending_lock:  # a double click must never send twice
        if email_id in _sending:
            raise ValueError("this email is already being sent")
        _sending.add(email_id)
    try:
        return actions.send_email(email_id, subject, body, to_addr)
    except ValueError:
        raise
    except Exception as ex:  # SMTP errors etc.
        raise HTTPException(502, detail=f"Send failed: {ex}") from ex
    finally:
        with _sending_lock:
            _sending.discard(email_id)


@app.post("/api/emails/{email_id}/discard")
def email_discard(email_id: int):
    _email_row(email_id)
    actions.discard_draft(email_id)
    return {"ok": True}


@app.post("/api/paste")
def paste(payload: dict = Body(...)):
    text = (payload.get("text") or "").strip()
    if len(text) < 20:
        raise ValueError("paste at least one full job post")
    if len(text) > 500_000:
        raise ValueError("that's a lot of text; paste at most ~500 KB at a time")
    label = str(payload.get("label") or "pasted").strip()[:80] or "pasted"
    items = whatsapp.from_paste(text, label)
    res = extract.ingest(items)
    # pasted posts are explicitly chosen by you: never drop them as 'non-job' by the keyword pre-filter
    refs = [it["source_ref"] for it in items]
    revived = 0
    if refs:
        with db.tx() as c:
            for i in range(0, len(refs), 500):
                chunk = refs[i:i + 500]
                revived += c.execute(
                    f"UPDATE raw_posts SET status='new' WHERE status='skipped' AND source='manual'"
                    f" AND source_ref IN ({','.join('?' * len(chunk))})", chunk).rowcount
    res = {**res, "new": res["new"] + revived, "skipped": res["skipped"] - revived}
    started = queued = False
    if payload.get("process", True):
        started = pipeline.run_in_background(sources=[], draft=True, queue=True)
        queued = not started
    return {"items": len(items), **res, "processing": started, "queued": queued}


def _safe_name(name: str, exts: tuple[str, ...], default: str) -> str:
    base = Path((name or "").replace("\\", "/")).name
    base = re.sub(r"[^\w .()+-]", "_", base).strip(" .")[:120]
    if not base.lower().endswith(exts):
        raise ValueError(f"upload a {' or '.join(exts)} file")
    return base or default


async def _read_capped(file: UploadFile, cap: int) -> bytes:
    chunks, total = [], 0
    while True:
        chunk = await file.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise ValueError(f"file too large (max {cap // (1024 * 1024)} MB)")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/upload/whatsapp")
async def upload_whatsapp(file: UploadFile):
    name = _safe_name(file.filename or "chat.txt", (".txt", ".zip"), "chat.txt")
    data = await _read_capped(file, MAX_WHATSAPP)
    if name.lower().endswith(".zip"):
        import io
        import zipfile
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                txts = [i for i in z.infolist() if i.filename.lower().endswith(".txt")]
                if not txts:
                    raise ValueError("that zip has no chat .txt inside (use Export chat > Without media)")
                if sum(i.file_size for i in txts) > 100 * 1024 * 1024:
                    raise ValueError("the chat inside that zip is too large")
        except zipfile.BadZipFile:
            raise ValueError("that file is not a valid .zip") from None
    elif b"\x00" in data[:4096]:
        raise ValueError("that doesn't look like a WhatsApp text export")
    dest = (config.WHATSAPP_DIR / name).resolve()
    if dest.parent != config.WHATSAPP_DIR.resolve():
        raise ValueError("bad file name")
    dest.write_bytes(data)
    if config.CLOUD:
        # cloud: /tmp is per-instance and temporary, so ingest right now instead of leaving it for the next run
        try:
            res = extract.ingest(whatsapp.fetch())
        finally:
            dest.unlink(missing_ok=True)
        return {"saved": name, "bytes": len(data), **res}
    return {"saved": name, "bytes": len(data)}


@app.post("/api/upload/resume")
async def upload_resume(file: UploadFile):
    _safe_name(file.filename or "", (".pdf",), "resume.pdf")
    data = await _read_capped(file, MAX_RESUME)
    if not data.startswith(b"%PDF-"):
        raise ValueError("that file is not a PDF")
    saved = profile_mod.save_resume(data)
    prof = profile_mod.build_profile(force=True)
    return {"ok": True, "saved": saved.name if saved else "resume.pdf",
            "profile": {k: v for k, v in (prof or {}).items() if k != "_resume_text"}}


@app.post("/api/settings")
def save_settings(payload: dict = Body(...)):
    s = config.load_settings()
    unknown = set(payload) - {"target_roles", "preferred_locations", "max_experience_years", "daily_top_n",
                              "followup_after_days", "max_followups", "telegram_chats", "telegram_lookback_hours",
                              "model_fast", "model_smart", "llm_backend", "auto_send"}
    if unknown:
        raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    if "target_roles" in payload:
        s["target_roles"] = _str_list(payload["target_roles"], "target_roles")
    if "preferred_locations" in payload:
        s["preferred_locations"] = _str_list(payload["preferred_locations"], "preferred_locations")
    for key, lo, hi in (("max_experience_years", 0, 40), ("daily_top_n", 1, 50), ("followup_after_days", 1, 60),
                        ("max_followups", 0, 5), ("telegram_lookback_hours", 1, 24 * 30)):
        if key in payload:
            s[key] = _int(payload[key], key, lo, hi)
    for key in ("model_fast", "model_smart"):
        if key in payload:
            if payload[key] not in llm.API_MODELS:
                raise ValueError(f"{key} must be one of {sorted(llm.API_MODELS)}")
            s[key] = payload[key]
    if "llm_backend" in payload:
        if payload["llm_backend"] not in ("auto", "cli", "api"):
            raise ValueError("llm_backend must be auto, cli or api")
        s["llm_backend"] = payload["llm_backend"]
    if "auto_send" in payload:
        a = payload["auto_send"]
        if not isinstance(a, dict):
            raise ValueError("auto_send must be {enabled, min_fit, max_per_day}")
        s["auto_send"] = {"enabled": bool(a.get("enabled", False)),
                          "min_fit": _int(a.get("min_fit", 80), "min_fit", 60, 100),
                          "max_per_day": _int(a.get("max_per_day", 5), "max_per_day", 1, 20)}
    if "telegram_chats" in payload:
        chats = payload["telegram_chats"]
        if not isinstance(chats, list):
            raise ValueError("telegram_chats must be a list")
        clean = []
        for ch in chats[:300]:
            if not isinstance(ch, dict):
                raise ValueError("each telegram chat must be {id, title}")
            clean.append({"id": _int(ch.get("id"), "chat id", -(10 ** 15), 10 ** 15), "title": str(ch.get("title", ""))[:120]})
        s["telegram_chats"] = clean
    config.save_settings(s)
    return {"ok": True, "settings": s}


@app.post("/api/profile/notes")
def profile_notes(payload: dict = Body(...)):
    notes = payload.get("notes") or ""
    if not isinstance(notes, str) or len(notes) > 4000:
        raise ValueError("notes must be text under 4000 characters")
    prof = profile_mod.load_profile() or {}
    prof["_manual_notes"] = notes.strip()
    profile_mod.save_profile(prof)
    return {"ok": True}


@app.get("/api/telegram/chats")
def telegram_chats():
    import asyncio

    from ..sources import telegram
    try:
        return asyncio.run(telegram.list_all_chats())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, detail=str(e)) from e


@app.post("/api/replies/check")
def replies_check():
    if pipeline.run_status()["running"]:
        raise ValueError("a run is in progress (it checks replies too); try again when it finishes")
    try:
        res = mailer.check_replies()
    except Exception as e:  # noqa: BLE001  IMAP down, auth failed...
        res = {"error": f"Gmail check failed: {e}"}
    f = drafter.draft_followups()
    return {**res, **f}


def serve(port: int = 8765, open_browser: bool = False) -> None:
    import uvicorn

    import socket
    import urllib.request

    url = f"http://127.0.0.1:{port}"
    with socket.socket() as sock:
        busy = sock.connect_ex(("127.0.0.1", port)) == 0
    if busy:  # the always-on dashboard (or another `serve`) already has the port: just open it
        try:
            with urllib.request.urlopen(url + "/clip", timeout=3) as r:
                ours = b"Send to Apply Karo" in r.read()
        except Exception:  # noqa: BLE001
            ours = False
        if not ours:
            raise SystemExit(f"Port {port} is used by another program. Try: uv run applykaro serve --port {port + 1}")
        print(f"Apply Karo dashboard is already running: {url}")
        if open_browser:
            webbrowser.open(url)
        return
    print(f"Apply Karo dashboard: {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", server_header=False,
                proxy_headers=False, forwarded_allow_ips="")
