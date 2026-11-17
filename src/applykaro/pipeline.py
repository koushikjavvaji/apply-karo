"""The daily run: collect -> dedupe -> extract -> score -> shortlist+draft -> replies -> follow-ups.

Robustness rules:
- every stage is isolated: one failing source or stage is logged and the rest of the run continues;
- only one run at a time, across threads (dashboard) AND processes (launchd run vs. dashboard run);
- posts whose extraction errored get exactly one retry in the next run, then are parked as 'failed'.
"""
from __future__ import annotations

import fcntl
import json
import os
import threading
import time
import traceback

from . import actions, config, db, drafter, extract, mailer, profile as profile_mod, score
from .sources import telegram, whatsapp

_lock = threading.Lock()
STATE: dict = {"running": False, "log": [], "last": None, "started_at": None, "pending": None}
LOCK_FILE = config.DATA / "run.lock"


# Cloud (Vercel) functions get at most 300 s on the Hobby plan: stop starting new stages after this budget
# and let the next run continue (everything is resumable: posts stay 'new', jobs stay unscored).
CLOUD_BUDGET_S = 230
EXTRACT_RESERVE_S = 100  # of the budget, kept free for scoring/drafting after extraction


def _log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    STATE["log"].append(line)
    STATE["log"] = STATE["log"][-300:]
    if config.CLOUD:
        _persist_state()


def _persist_state() -> None:
    """Cloud: the dashboard polls from other instances, so progress lives in the database, not in memory."""
    try:
        db.kv_set("run_state", json.dumps({"running": STATE["running"], "log": STATE["log"][-120:],
                                           "started_at": STATE.get("started_at")}))
    except Exception as e:  # noqa: BLE001
        print(f"could not persist run state: {e}", flush=True)


def run_status() -> dict:
    """What the dashboard shows: is a run going, and its log."""
    if not config.CLOUD:
        return {"running": STATE["running"], "log": STATE["log"][-80:], "last": STATE["last"]}
    try:
        st = json.loads(db.kv_get("run_state") or "{}")
    except json.JSONDecodeError:
        st = {}
    running = bool(st.get("running")) and _DbLock.held()
    return {"running": running, "log": (st.get("log") or [])[-80:], "last": STATE["last"]}


def available_sources() -> list[str]:
    s = config.load_settings()
    out = ["whatsapp"]
    if s.get("telegram_chats") and telegram.configured():
        out.append("telegram")
    if mailer.configured():
        out.append("gmail")
    return out


def collect(sources: list[str]) -> dict:
    s = config.load_settings()
    stats = {}
    for name in sources:
        t0 = time.time()
        try:
            if name == "telegram":
                items = telegram.fetch(s, log=_log)
            elif name == "gmail":
                items = mailer.fetch_alert_emails(s)
            elif name == "whatsapp":
                items = whatsapp.fetch(s)
            else:
                _log(f"[collect] unknown source {name!r} ignored")
                continue
            res = extract.ingest(items)
            stats[name] = {"fetched": len(items), **res}
            _log(f"[collect] {name}: {len(items)} fetched, {res['new']} new job-like, {res['dup']} dupes,"
                 f" {res['skipped']} non-job ({time.time() - t0:.1f}s)")
        except Exception as e:  # noqa: BLE001  one source failing must not kill the run
            stats[name] = {"error": f"{type(e).__name__}: {e}"[:300]}
            _log(f"[collect] {name} FAILED: {type(e).__name__}: {e}")
    return stats


def llm_blocked() -> str:
    """Message of a fatal LLM error (usage limit / auth) still in cooldown, else ''."""
    from . import llm
    return llm._fatal["msg"] if time.time() < llm._fatal["until"] else ""


def _stage(stats: dict, key: str, fn, *a, **kw):
    """Run one stage; record its result or its error, never raise."""
    deadline = STATE.get("deadline")
    if deadline and time.time() > deadline:
        stats[key] = {"skipped": "time limit"}
        _log(f"[{key}] skipped: near the cloud time limit; it continues on the next run")
        return None
    t0 = time.time()
    try:
        stats[key] = fn(*a, **kw)
    except Exception as e:  # noqa: BLE001
        stats[key] = {"error": f"{type(e).__name__}: {e}"[:300]}
        _log(f"[{key}] FAILED: {type(e).__name__}: {e}")
        print(traceback.format_exc(), flush=True)
    else:
        if time.time() - t0 > 2:
            _log(f"[{key}] took {time.time() - t0:.0f}s")
    return stats.get(key)


def _previous_errors() -> list[int]:
    """Posts whose extraction errored in an EARLIER run (captured before this run extracts anything)."""
    with db.tx() as c:
        # older than a week: give up quietly
        c.execute("UPDATE raw_posts SET status='failed' WHERE status='error' AND created_at < datetime('now','-7 days')")
        return [r["id"] for r in c.execute("SELECT id FROM raw_posts WHERE status='error' ORDER BY id DESC LIMIT 500")]


def _retry_errors(ids: list[int]) -> dict:
    """Give earlier failures exactly one more chance, then park them as 'failed' (no endless retry loop)."""
    if not ids:
        return {"retried": 0}
    marks = ",".join("?" * len(ids))
    with db.tx() as c:
        c.execute(f"UPDATE raw_posts SET status='new' WHERE status='error' AND id IN ({marks})", ids)
    _log(f"[extract] retrying {len(ids)} posts that failed in an earlier run")
    res = extract.extract_pending(log=_log, deadline=STATE.get("deadline"))
    if llm_blocked():
        # Claude itself was unavailable (usage limit / logged out): not the posts' fault, keep them for next run
        with db.tx() as c:
            c.execute(f"UPDATE raw_posts SET status='error' WHERE status IN ('error','new') AND id IN ({marks})", ids)
        return {"retried": len(ids), "failed": 0, "deferred": True, **res}
    with db.tx() as c:
        failed = c.execute(f"UPDATE raw_posts SET status='failed' WHERE status IN ('error','new') AND id IN ({marks})",
                           ids).rowcount
    if failed:
        _log(f"[extract] {failed} posts failed twice and were parked (status 'failed')")
    return {"retried": len(ids), "failed": failed, **res}


class _ProcessLock:
    """Cross-process lock (launchd run vs. dashboard run) on data/run.lock."""

    def __init__(self):
        self.fh = None

    def acquire(self) -> bool:
        self.fh = open(LOCK_FILE, "a+")
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            return False
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(str(os.getpid()))
        self.fh.flush()
        return True

    def release(self) -> None:
        if self.fh:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


class _DbLock:
    """Cloud lock: one run at a time across all function instances (cron vs. dashboard 'Run now').
    A lock older than 6 minutes is stale (functions are killed after 5) and can be taken over."""

    def acquire(self) -> bool:
        with db.tx() as c:
            n = c.execute("INSERT INTO kv(k, v) VALUES('run_lock', datetime('now')) ON CONFLICT(k) DO UPDATE"
                          " SET v=excluded.v WHERE kv.v < datetime('now','-6 minutes')").rowcount
        return n == 1

    def release(self) -> None:
        with db.tx() as c:
            c.execute("DELETE FROM kv WHERE k='run_lock'")

    @staticmethod
    def held() -> bool:
        with db.tx() as c:
            r = c.execute("SELECT 1 FROM kv WHERE k='run_lock' AND v >= datetime('now','-6 minutes')").fetchone()
        return r is not None


def _run_locked(sources: list[str] | None, draft: bool, reset_log: bool = True) -> dict:
    """Body of a run. Caller holds _lock and has set STATE['running']."""
    plock = _DbLock() if config.CLOUD else _ProcessLock()
    if not plock.acquire():
        _log("Another Apply Karo run (e.g. the scheduled one) is in progress; try again in a few minutes.")
        return {"error": "another run in progress"}
    if reset_log:
        STATE["log"] = []
    started = db.now()
    t0 = time.time()
    STATE["deadline"] = t0 + CLOUD_BUDGET_S if config.CLOUD else None
    stats: dict = {}
    try:
        _log("Apply Karo run started")
        try:
            prof = profile_mod.build_profile()
            stats["profile"] = bool(prof)
            if not prof:
                _log("[profile] no resume.pdf found: jobs will be collected but not scored/drafted")
        except Exception as e:  # noqa: BLE001
            stats["profile"] = False
            _log(f"[profile] failed: {e}")
        prev_errors = _previous_errors()
        srcs = available_sources() if sources is None else sources
        if srcs:
            _log(f"[collect] sources: {', '.join(srcs)}")
        stats["collect"] = collect(srcs)
        # cloud: stop extracting early enough that scoring the new jobs still fits before the function is killed
        # (a run killed mid-stage leaves a stale lock that blocks every run for 6 minutes)
        dl = STATE.get("deadline")
        _stage(stats, "extract", extract.extract_pending, log=_log, deadline=dl - EXTRACT_RESERVE_S if dl else None)
        _stage(stats, "extract_retry", _retry_errors, prev_errors)
        _stage(stats, "score", score.score_pending, log=_log)
        _stage(stats, "draft", drafter.shortlist_and_draft, log=_log, draft=draft)
        if draft:
            _stage(stats, "auto_send", actions.auto_send, log=_log)
        if mailer.configured():
            r = _stage(stats, "replies", mailer.check_replies)
            if r is not None:
                _log(f"[replies] {r}")
        _stage(stats, "followups", drafter.draft_followups, log=_log)
        blocked = llm_blocked()
        if blocked:
            stats["llm_blocked"] = blocked
            _log("⚠️  Claude was unavailable during this run: " + blocked[:240]
                 + "\n    Nothing is lost: unprocessed posts are retried automatically on the next run.")
        errs =[k for k, v in stats.items() if isinstance(v, dict) and "error" in v]
        errs += [f"collect.{k}" for k, v in (stats.get("collect") or {}).items() if "error" in v]
        _log(f"Done in {time.time() - t0:.0f}s" + (f" with problems in: {', '.join(errs)}" if errs else "")
             + ("" if config.CLOUD else ". Dashboard: uv run applykaro serve --open"))
    except Exception as e:  # noqa: BLE001  (defensive: stages already isolate their errors)
        stats["fatal"] = str(e)
        _log(f"FATAL: {e}\n{traceback.format_exc()}")
    finally:
        try:
            with db.tx() as c:
                c.execute("INSERT INTO runs(started_at, finished_at, stats, log) VALUES(?,?,?,?)",
                          (started, db.now(), json.dumps(stats, default=str), "\n".join(STATE["log"])))
        except Exception as e:  # noqa: BLE001
            _log(f"could not record run: {e}")
        plock.release()
    return stats


def run_daily(sources: list[str] | None = None, draft: bool = True, _locked: bool = False) -> dict:
    """Run the pipeline. sources=None means every configured source; [] means only process what is queued."""
    if not _locked:
        if not _lock.acquire(blocking=False):
            _log("run already in progress")
            return {"error": "already running"}
        STATE["running"] = True
        STATE["started_at"] = db.now()
    try:
        stats = _run_locked(sources, draft)
        # a request that arrived mid-run (e.g. a paste) gets its own short follow-up pass
        while STATE["pending"] is not None:
            pend, STATE["pending"] = STATE["pending"], None
            _log("Processing what was added during the run…")
            stats = _run_locked(pend["sources"], pend["draft"], reset_log=False)
        STATE["last"] = stats
        return stats
    finally:
        STATE["running"] = False
        _lock.release()
        if config.CLOUD:
            _persist_state()


def run_in_background(sources: list[str] | None = None, draft: bool = True, queue: bool = False) -> bool:
    """Start a run in a thread. Returns False if one is already running.

    With queue=True a busy pipeline remembers the request and runs it right after the current run
    (used by the paste box so pasted posts are never silently left unprocessed).
    """
    if config.CLOUD:
        # Vercel freezes an instance once its response is sent, so a background thread would stall.
        # Run inline: the request returns when the run is done (the dashboard polls progress meanwhile).
        stats = run_daily(sources=sources, draft=draft)
        return not stats.get("error")
    if not _lock.acquire(blocking=False):
        if queue:
            pend = STATE["pending"]
            if pend is None:
                STATE["pending"] = {"sources": sources, "draft": draft}
            elif sources is None or pend["sources"] is None:
                pend["sources"] = None
            else:
                pend["sources"] = sorted(set(pend["sources"]) | set(sources))
        return False
    # mark running synchronously so a client polling right after the POST never sees running=False
    STATE["running"] = True
    STATE["started_at"] = db.now()
    STATE["log"] = []
    threading.Thread(target=run_daily, kwargs={"sources": sources, "draft": draft, "_locked": True},
                     daemon=True, name="applykaro-run").start()
    return True
