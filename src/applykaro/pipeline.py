"""The daily run: collect -> dedupe -> extract -> score -> shortlist+draft -> replies -> follow-ups."""
from __future__ import annotations

import json
import threading
import time
import traceback

from . import config, db, drafter, extract, mailer, profile as profile_mod, score
from .sources import telegram, whatsapp

_lock = threading.Lock()
STATE = {"running": False, "log": [], "last": None}


def _log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    STATE["log"].append(line)
    STATE["log"] = STATE["log"][-300:]


def available_sources() -> list[str]:
    s = config.load_settings()
    out = ["whatsapp"]
    if config.env("TELEGRAM_API_ID") and s.get("telegram_chats"):
        out.append("telegram")
    if mailer.configured():
        out.append("gmail")
    return out


def collect(sources: list[str]) -> dict:
    s = config.load_settings()
    stats = {}
    for name in sources:
        try:
            if name == "telegram":
                items = telegram.fetch(s)
            elif name == "gmail":
                items = mailer.fetch_alert_emails(s)
            elif name == "whatsapp":
                items = whatsapp.fetch(s)
            else:
                continue
            res = extract.ingest(items)
            stats[name] = {"fetched": len(items), **res}
            _log(f"[collect] {name}: {len(items)} fetched, {res['new']} new job-like, {res['dup']} dupes, {res['skipped']} non-job")
        except Exception as e:  # one source failing must not kill the run
            stats[name] = {"error": str(e)}
            _log(f"[collect] {name} FAILED: {e}")
    return stats


def run_daily(sources: list[str] | None = None, draft: bool = True) -> dict:
    if not _lock.acquire(blocking=False):
        _log("run already in progress")
        return {"error": "already running"}
    STATE["running"] = True
    STATE["log"] = []
    started = db.now()
    stats: dict = {}
    try:
        _log("Apply Karo daily run started")
        try:
            prof = profile_mod.build_profile()
            stats["profile"] = bool(prof)
            if not prof:
                _log("[profile] no resume.pdf found: jobs will be collected but not scored/drafted")
        except Exception as e:  # noqa: BLE001
            _log(f"[profile] failed: {e}")
        stats["collect"] = collect(sources or available_sources())
        stats["extract"] = extract.extract_pending(log=_log)
        # retry posts that errored in earlier runs (once)
        with db.tx() as c:
            c.execute("UPDATE raw_posts SET status='new' WHERE status='error' AND created_at >= datetime('now','-2 days')")
        stats["extract_retry"] = extract.extract_pending(log=_log)
        stats["score"] = score.score_pending(log=_log)
        stats["draft"] = drafter.shortlist_and_draft(log=_log, draft=draft)
        if mailer.configured():
            try:
                stats["replies"] = mailer.check_replies()
                _log(f"[replies] {stats['replies']}")
            except Exception as e:  # noqa: BLE001
                _log(f"[replies] failed: {e}")
        stats["followups"] = drafter.draft_followups(log=_log)
        _log("Done. Open the dashboard: uv run applykaro serve --open")
    except Exception as e:  # noqa: BLE001
        stats["fatal"] = str(e)
        _log(f"FATAL: {e}\n{traceback.format_exc()}")
    finally:
        with db.tx() as c:
            c.execute("INSERT INTO runs(started_at, finished_at, stats, log) VALUES(?,?,?,?)",
                      (started, db.now(), json.dumps(stats), "\n".join(STATE["log"])))
        STATE["running"] = False
        STATE["last"] = stats
        _lock.release()
    return stats


def run_in_background(**kw) -> bool:
    if STATE["running"]:
        return False
    threading.Thread(target=run_daily, kwargs=kw, daemon=True).start()
    return True
