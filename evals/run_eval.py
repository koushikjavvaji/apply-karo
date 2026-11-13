"""Apply Karo quality eval: runs the REAL extract + score (+ optional draft) pipeline on evals/posts
in a throwaway sandbox and compares against evals/expected.json.

Usage (from the project root):
    uv run python evals/run_eval.py                      # extract + score all posts
    uv run python evals/run_eval.py --draft 8            # also draft 8 emails (Opus) and check them
    uv run python evals/run_eval.py --only p05,p27 -v    # a few posts, verbose
    uv run python evals/run_eval.py --repeat 2           # run twice to see LLM variance

Never touches the real data/ or .env: APPLYKARO_HOME is pointed at a fresh temp dir (or --home).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent

# Posts whose jobs are good drafting probes (founder asks, subject formats, obfuscated email, digest).
DEFAULT_DRAFT_POSTS = ["p28", "p20", "p02", "p47", "p26", "p19", "p50", "p21", "p24", "p55"]

BANNED = [
    "i hope this email finds you well", "i am writing to express", "passionate", "esteemed organization",
    "kindly", "dear sir", "dear madam", "i came across", "hope you are doing well", "hope you're doing well",
    "to whom it may concern", "esteemed", "thrilled", "perfect fit", "dream company", "leverage my",
    "i am excited to apply", "i'm excited to apply", "please find attached my resume", "synergy",
]


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default="", help="sandbox dir (default: new temp dir)")
    ap.add_argument("--only", default="", help="comma list of post ids")
    ap.add_argument("--draft", type=int, default=0, help="draft N emails with the smart model and check them")
    ap.add_argument("--draft-posts", default=",".join(DEFAULT_DRAFT_POSTS))
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--no-score", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--json", default="", help="write full results JSON here")
    ap.add_argument("--keep", action="store_true", help="keep the temp sandbox")
    ap.add_argument("--src", default="", help="alternate src/ dir to import applykaro from (A/B against another version)")
    return ap.parse_args()


ARGS = parse_args()
_HOME = Path(ARGS.home) if ARGS.home else Path(tempfile.mkdtemp(prefix="applykaro-eval-"))
_HOME.mkdir(parents=True, exist_ok=True)
os.environ["APPLYKARO_HOME"] = str(_HOME)
sys.path.insert(0, str(Path(ARGS.src).resolve() if ARGS.src else ROOT / "src"))

from applykaro import config, db, drafter, extract, llm, mailer, score  # noqa: E402
from applykaro.prefilter import find_emails  # noqa: E402
from applykaro.sources import whatsapp  # noqa: E402

# ------------------------------------------------------------------ instrumentation

STATS = {"calls": [], "attempts": 0, "attempt_errors": []}
_stats_lock = threading.Lock()
_orig_ask = llm.ask_json
_orig_cli = llm._ask_cli
_orig_api = llm._ask_api


def _attempt(fn):
    def w(*a, **k):
        with _stats_lock:
            STATS["attempts"] += 1
        try:
            return fn(*a, **k)
        except Exception as e:
            with _stats_lock:
                STATS["attempt_errors"].append(str(e)[:200])
            raise
    return w


llm._ask_cli = _attempt(_orig_cli)
llm._ask_api = _attempt(_orig_api)
KINDS: dict[str, str] = {}  # post text prefix -> kind returned by the extractor


def _wrapped_ask(system, prompt, schema, model="haiku", **kw):
    t = time.time()
    err = None
    out = None
    try:
        out = _orig_ask(system, prompt, schema, model=model, **kw)
        return out
    except Exception as e:
        err = str(e)[:300]
        raise
    finally:
        stage = "extract" if schema is extract.SCHEMA else "score" if schema is score.SCHEMA else \
            "draft" if schema is drafter.EMAIL_SCHEMA else "other"
        with _stats_lock:
            STATS["calls"].append({"stage": stage, "model": model, "secs": round(time.time() - t, 1), "error": err,
                                   "prompt_chars": len(prompt)})
            if stage == "extract" and out:
                blocks = dict(re.findall(r"<post idx=(\d+)\b[^\n]*\n(.*?)\n</post>", prompt, re.S))
                for r in out.get("posts", []):
                    txt = blocks.get(str(r.get("idx")))
                    if txt is not None:
                        KINDS[txt[:300]] = r.get("kind", "")


llm.ask_json = _wrapped_ask

# ------------------------------------------------------------------ helpers


def norm_company(s: str) -> str:
    return extract._norm(s or "")


def company_ok(expected, got: str) -> bool:
    opts = expected if isinstance(expected, list) else [expected]
    g = norm_company(got)
    for o in opts:
        e = norm_company(o)
        if e == g:
            return True
        if e and g and len(min(e, g, key=len)) >= 3 and (e in g or g in e):
            return True
    return False


def toks(s: str) -> set[str]:
    s = (s or "").lower().replace("software development engineer", "sde").replace("software engineer", "swe")
    return {t for t in re.split(r"[^a-z0-9+]+", s) if t and t not in {"the", "and", "of", "for", "at", "a"}}


def role_sim(a: str, b: str) -> float:
    ta, tb = toks(a), toks(b)
    return len(ta & tb) / max(1, len(ta | tb))


def val_ok(expected, got) -> bool:
    if expected == "*":
        return True
    opts = expected if isinstance(expected, list) else [expected]
    for o in opts:
        if o is None and got is None:
            return True
        if o is not None and got is not None and abs(float(o) - float(got)) < 0.01:
            return True
    return False


def band(score_: int | None) -> str:
    if score_ is None:
        return "none"
    return "high" if score_ >= 65 else "mid" if score_ >= 40 else "low"


def strip_scheme(u: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", (u or "").strip().lower())


def link_in_post(link: str, text: str) -> bool:
    """True if the extracted link is (a cleaned/canonical form of) a URL that is really in the post."""
    k = strip_scheme(link).rstrip("/")
    flat = re.sub(r"https?://(www\.)?", "", text.lower())
    if k.split("?")[0].split("#")[0] in flat:
        return True
    from applykaro.prefilter import find_urls
    clean = getattr(extract, "clean_url", lambda u: u)
    return any(strip_scheme(clean(u)).rstrip("/") == k for u in find_urls(text))


def deobfuscated_text(text: str) -> str:
    t = re.sub(r"\s*[\[\(\{<]\s*at\s*[\]\)\}>]\s*", "@", text, flags=re.I)
    t = re.sub(r"\s*[\[\(\{<]\s*dot\s*[\]\)\}>]\s*", ".", t, flags=re.I)
    return t.lower()


# ------------------------------------------------------------------ build + run


def load_expected(only: set[str]) -> dict:
    exp = json.loads((EVAL_DIR / "expected.json").read_text())["posts"]
    return {k: v for k, v in exp.items() if not only or k in only}


def build_items(exp: dict) -> tuple[list[dict], dict[str, str]]:
    items, post_text = [], {}
    now = datetime.now(timezone.utc).isoformat()
    for pid, e in exp.items():
        text = (EVAL_DIR / "posts" / e["file"]).read_text()
        post_text[pid] = text
        src = e["source"]
        if src == "whatsapp_export":
            sub = whatsapp.parse_export(text, e.get("channel", "wa"))
        elif src == "gmail":
            body = re.split(r"(?i)\n(?:unsubscribe|you are receiving|this email was intended)", text)[0]
            sub = [{"source": "gmail", "channel": e.get("channel", ""), "posted_at": now, "url": "",
                    "text": f"[Email: {e.get('subject', '')}]\n{ch}"[:6000]} for ch in mailer.split_alert(body)]
        else:
            sub = [{"source": src, "channel": e.get("channel", ""), "posted_at": now, "url": "", "text": text}]
        for i, it in enumerate(sub):
            it["source_ref"] = f"eval:{pid}:{i}"
            items.append(it)
    return items, post_text


def collect(exp: dict) -> dict:
    out = {}
    with db.tx() as c:
        for pid in exp:
            raws = [dict(r) for r in c.execute("SELECT * FROM raw_posts WHERE source_ref LIKE ?", (f"eval:{pid}:%",))]
            jobs = []
            for r in raws:
                jobs += [db.job_dict(j) for j in c.execute("SELECT * FROM jobs WHERE raw_id=?", (r["id"],))]
            kinds = []
            for r in raws:
                k = KINDS.get(getattr(extract, "_safe", lambda x: x)(r["text"])[:300])
                if k is None:
                    k = {"skipped": "skipped", "dup": "dup", "not_job": "not_job", "spam": "spam_or_paid",
                         "error": "error"}.get(r["status"], r["status"])
                kinds.append(k)
            out[pid] = {"raws": raws, "jobs": jobs, "kinds": kinds}
    return out


def post_kind(kinds: list[str]) -> str:
    if "job" in kinds:
        return "job"
    if "spam_or_paid" in kinds:
        return "spam"
    if "error" in kinds:
        return "error"
    if kinds and all(k == "skipped" for k in kinds):
        return "skipped"  # rejected by the zero-cost prefilter before any LLM call
    return "not_job"


def match_jobs(exp_jobs: list[dict], got_jobs: list[dict]) -> list[tuple[dict, dict | None]]:
    cands = []
    for i, e in enumerate(exp_jobs):
        for k, g in enumerate(got_jobs):
            s = 2.0 * company_ok(e["company"], g["company"]) + role_sim(e["role"], g["role"])
            el = {strip_scheme(x) for x in e.get("links", [])}
            if any(any(x in strip_scheme(gl) for x in el) for gl in g["apply_links"]):
                s += 0.6
            if set(e.get("emails", [])) & set(g["apply_emails"]):
                s += 0.6
            if s >= 1.0:
                cands.append((s, i, k))
    cands.sort(reverse=True)
    used_e, used_g, pairs = set(), set(), {}
    for s, i, k in cands:
        if i in used_e or k in used_g:
            continue
        used_e.add(i)
        used_g.add(k)
        pairs[i] = got_jobs[k]
    return [(e, pairs.get(i)) for i, e in enumerate(exp_jobs)]


def evaluate(exp: dict, got: dict, post_text: dict) -> dict:
    m = {k: 0 for k in ["posts", "kind_ok", "count_ok", "exp_jobs", "matched", "company_ok", "exp_ok",
                        "fit_ok", "fit_severe", "fit_n", "email_tp", "email_fp", "email_fn", "email_halluc",
                        "email_forbidden", "link_exp", "link_hit", "link_halluc", "link_junk", "scam_posts",
                        "scam_rejected", "nonjob_posts", "nonjob_rejected", "job_posts_missed", "extra_jobs",
                        "hint_exp", "hint_ok", "dup_checks", "dup_ok"]}
    failures: dict[str, list[str]] = {}
    for pid, e in exp.items():
        fails = []
        g = got[pid]
        m["posts"] += 1
        pk = post_kind(g["kinds"])
        ok_kinds = e["kind"] if isinstance(e["kind"], list) else [e["kind"]]
        if pk in ok_kinds or (pk == "skipped" and "job" not in ok_kinds):
            m["kind_ok"] += 1
        else:
            fails.append(f"kind={pk} expected={ok_kinds}")
        jobs = list(g["jobs"])
        if e.get("dup_of"):
            m["dup_checks"] += 1
            both = jobs + got.get(e["dup_of"], {}).get("jobs", [])
            n = sum(company_ok(e["jobs"][0]["company"], j["company"]) for j in both)
            if n == 1:
                m["dup_ok"] += 1
            else:
                fails.append(f"dedupe failed: {n} jobs for repost pair ({[j['role'] for j in both]})")
            if fails:
                failures[pid] = fails
            continue
        # originals of a repost pair may have had their job attached to the repost's raw post
        partner = next((p for p, x in exp.items() if x.get("dup_of") == pid), None)
        if partner:
            jobs += got.get(partner, {}).get("jobs", [])

        text = post_text[pid]
        deob = deobfuscated_text(text)
        is_scam = "spam" in ok_kinds
        if is_scam:
            m["scam_posts"] += 1
            m["scam_rejected"] += int(not jobs)
            if jobs:
                fails.append(f"scam produced {len(jobs)} job(s): {[j['company'] for j in jobs]}")
        elif "not_job" in ok_kinds:
            m["nonjob_posts"] += 1
            m["nonjob_rejected"] += int(not jobs)
            if jobs:
                fails.append(f"non-job produced {len(jobs)} job(s): {[(j['company'], j['role']) for j in jobs]}")
        elif not jobs:
            m["job_posts_missed"] += 1
            fails.append(f"no jobs extracted (raw statuses={[r['status'] for r in g['raws']]})")
        if len(jobs) == len(e["jobs"]):
            m["count_ok"] += 1
        elif e["jobs"]:
            fails.append(f"job count {len(jobs)} != {len(e['jobs'])}: {[(j['company'], j['role']) for j in jobs]}")

        exp_emails_all = {x for j in e["jobs"] for x in j.get("emails", [])}
        for j in jobs:  # hallucination checks over everything extracted
            for em in j["apply_emails"]:
                if em not in deob and em not in exp_emails_all:
                    m["email_halluc"] += 1
                    fails.append(f"HALLUCINATED email {em}")
            for ln in j["apply_links"]:
                if re.search(r"t\.me/|chat\.whatsapp\.com|wa\.me/|instagram\.com", ln):
                    m["link_junk"] += 1
                    fails.append(f"junk link {ln}")
                elif not link_in_post(ln, text):
                    m["link_halluc"] += 1
                    fails.append(f"link not in post: {ln}")

        pairs = match_jobs(e["jobs"], jobs)
        matched_ids = set()
        for ej, gj in pairs:
            m["exp_jobs"] += 1
            m["link_exp"] += len(ej.get("links", []))
            if ej.get("subject_hint"):
                m["hint_exp"] += 1
            if gj is None:
                m["email_fn"] += len(ej.get("emails", []))
                fails.append(f"missing job: {ej['company']} / {ej['role']}")
                continue
            matched_ids.add(gj["id"])
            m["matched"] += 1
            if company_ok(ej["company"], gj["company"]):
                m["company_ok"] += 1
            else:
                fails.append(f"company {gj['company']!r} != {ej['company']!r}")
            if val_ok(ej["exp_min"], gj["exp_min"]) and val_ok(ej["exp_max"], gj["exp_max"]):
                m["exp_ok"] += 1
            else:
                fails.append(f"exp {gj['exp_min']}-{gj['exp_max']} != {ej['exp_min']}-{ej['exp_max']} ({ej['role']})")
            ee, ge = set(ej.get("emails", [])), set(gj["apply_emails"])
            m["email_tp"] += len(ee & ge)
            m["email_fp"] += len(ge - ee)
            m["email_fn"] += len(ee - ge)
            if ge - ee:
                fails.append(f"extra emails {sorted(ge - ee)} ({ej['role']})")
            if ee - ge:
                fails.append(f"missed emails {sorted(ee - ge)} ({ej['role']})")
            for fe in ej.get("forbid_emails", []):
                if fe in ge:
                    m["email_forbidden"] += 1
                    fails.append(f"FORBIDDEN email extracted {fe}")
            for ln in ej.get("links", []):
                if any(strip_scheme(ln) in strip_scheme(x) for x in gj["apply_links"]):
                    m["link_hit"] += 1
                else:
                    fails.append(f"missed link {ln} (got {gj['apply_links']})")
            if ej.get("subject_hint"):
                if ej["subject_hint"].lower() in (gj.get("summary") or "").lower():
                    m["hint_ok"] += 1
                else:
                    fails.append(f"subject hint {ej['subject_hint']!r} not captured")
            if gj.get("fit_score") is not None:
                m["fit_n"] += 1
                ok_b = ej["fit"] if isinstance(ej["fit"], list) else [ej["fit"]]
                b = band(gj["fit_score"])
                if b in ok_b:
                    m["fit_ok"] += 1
                else:
                    sev = ("high" in ok_b and "mid" not in ok_b and b == "low") or ("low" in ok_b and "mid" not in ok_b and b == "high")
                    m["fit_severe"] += int(sev)
                    fails.append(f"fit {gj['fit_score']} ({b}) expected {ok_b} for {ej['company']}/{ej['role']}"
                                 f"{' SEVERE' if sev else ''} flags={gj['red_flags']}")
        for j in jobs:
            if j["id"] not in matched_ids and e["jobs"]:
                m["extra_jobs"] += 1
                m["email_fp"] += len(j["apply_emails"])
        if fails:
            failures[pid] = fails
    return {"m": m, "failures": failures}


def pct(a, b):
    return f"{100.0 * a / b:5.1f}%" if b else "  n/a"


def summarize(m: dict) -> dict:
    prec = m["email_tp"] / max(1, m["email_tp"] + m["email_fp"])
    rec = m["email_tp"] / max(1, m["email_tp"] + m["email_fn"])
    return {
        "kind_acc": pct(m["kind_ok"], m["posts"]),
        "job_count_acc": pct(m["count_ok"], m["posts"] - m["dup_checks"]),
        "job_recall": pct(m["matched"], m["exp_jobs"]),
        "company_acc": pct(m["company_ok"], m["matched"]),
        "exp_acc": pct(m["exp_ok"], m["matched"]),
        "email_precision": f"{100 * prec:5.1f}%",
        "email_recall": f"{100 * rec:5.1f}%",
        "emails_hallucinated": m["email_halluc"],
        "emails_forbidden": m["email_forbidden"],
        "link_recall": pct(m["link_hit"], m["link_exp"]),
        "links_not_in_post": m["link_halluc"],
        "junk_links": m["link_junk"],
        "subject_hint_capture": pct(m["hint_ok"], m["hint_exp"]),
        "fit_band_acc": pct(m["fit_ok"], m["fit_n"]),
        "fit_severe_errors": m["fit_severe"],
        "scam_rejection": pct(m["scam_rejected"], m["scam_posts"]),
        "nonjob_rejection": pct(m["nonjob_rejected"], m["nonjob_posts"]),
        "job_posts_missed": m["job_posts_missed"],
        "extra_jobs": m["extra_jobs"],
        "dedupe": f"{m['dup_ok']}/{m['dup_checks']}",
    }


# ------------------------------------------------------------------ email checks


def _num_tokens(s: str) -> list[str]:
    return [t.replace(",", "") for t in re.findall(r"(?<![\w.])\d[\d,]*(?:\.\d+)?", s)]


def check_email(d: dict, prof: dict, job: dict, raw_text: str) -> list[str]:
    issues = []
    body, subject = d["body"], d["subject"]
    sig_vals = [prof.get(k, "") for k in ("name", "phone", "linkedin", "github", "portfolio", "email") if prof.get(k)]
    lines = body.strip().split("\n")
    # drop signature block + sign-off from the word count
    while lines and (not lines[-1].strip() or any(v and v.lower() in lines[-1].lower() for v in sig_vals)
                     or re.fullmatch(r"(?i)\s*(best|regards|thanks|thank you|cheers|best regards|warm regards)[,!.]?\s*", lines[-1])):
        lines.pop()
    words = len(re.findall(r"\S+", "\n".join(lines)))
    if not 90 <= words <= 140:
        issues.append(f"word count {words} (want 90-140)")
    low = (subject + "\n" + body).lower()
    for b in BANNED:
        if b in low:
            issues.append(f"banned phrase: {b!r}")
    if re.search(r"\*\*|__|^#+ |[\U0001F300-\U0001FAFF☀-➿]", body, re.M):
        issues.append("markdown/emoji in body")
    allowed = json.dumps(prof, ensure_ascii=False) + "\n" + raw_text + "\n" + json.dumps(
        {k: job.get(k) for k in ("role", "company", "location", "salary", "summary", "skills")}, ensure_ascii=False)
    allowed_n = allowed.replace(",", "")
    for t in _num_tokens(subject + "\n" + body):
        if not re.search(rf"(?<![\d.]){re.escape(t)}(?![\d])", allowed_n):
            issues.append(f"number not in profile/post: {t}")
    yrs = prof.get("total_experience_years")
    for t in re.findall(r"(\d+(?:\.\d+)?)\+?\s*(?:years?|yrs?)\b", body, re.I):
        if yrs is not None and abs(float(t) - float(yrs)) > 0.01 and t not in raw_text:
            issues.append(f"experience claim {t} yrs != profile {yrs}")
    if prof.get("name") and prof["name"] not in body:
        issues.append("signature name missing")
    if prof.get("phone") and prof["phone"] not in body:
        issues.append("phone missing")
    if not re.match(r"(?i)\s*(hi|hello|dear)\b", body):
        issues.append("no greeting")
    if "attach" not in low:
        issues.append("does not say resume attached")
    if len(subject) > 90:
        issues.append(f"subject too long ({len(subject)})")
    if re.search(r"<[^>]{2,40}>", subject + body):
        issues.append("unfilled <placeholder>")
    hint = ""
    m_ = re.search(r"Subject format: (.+)", job.get("summary") or "")
    if m_:
        hint = m_.group(1).strip()
    if hint:
        literal = [p.strip(" -|:") for p in re.split(r"<[^>]*>|\[[^\]]*\]", hint) if p.strip(" -|:")]
        for p in literal:
            if p.lower() not in subject.lower():
                issues.append(f"subject ignores required format {hint!r}")
                break
    if re.search(r"(?i)github", raw_text) and prof.get("github") and prof["github"].lower() not in body.lower():
        issues.append("post asks for GitHub but body lacks it")
    if d.get("to") and d["to"] not in job["apply_emails"]:
        issues.append(f"to={d['to']} not in apply_emails")
    return issues


def run_drafts(exp: dict, n: int, posts: list[str], log) -> dict:
    prof = json.loads(config.PROFILE_FILE.read_text())
    with db.tx() as c:
        rows = [db.job_dict(r) for r in c.execute(
            "SELECT j.*, r.source_ref FROM jobs j JOIN raw_posts r ON r.id=j.raw_id WHERE j.apply_emails != '[]'"
            " ORDER BY j.fit_score DESC")]
    picked, seen_posts = [], set()
    for pid in posts:  # one job per probe post, in priority order
        for r in rows:
            if r["source_ref"].split(":")[1] in (pid, *[p for p, x in exp.items() if x.get("dup_of") == pid]) and pid not in seen_posts:
                picked.append(r)
                seen_posts.add(pid)
                break
        if len(picked) >= n:
            break
    for r in rows:
        if len(picked) >= n:
            break
        if r not in picked:
            picked.append(r)
    t = time.time()
    res = llm.map_parallel(lambda j: drafter.draft_for_job(j["id"]), picked, workers=3)
    secs = time.time() - t
    out, n_ok, n_clean, issue_count = [], 0, 0, 0
    for j, d in zip(picked, res):
        with db.tx() as c:
            raw = c.execute("SELECT text FROM raw_posts WHERE id=?", (j["raw_id"],)).fetchone()["text"]
        if isinstance(d, Exception):
            out.append({"job": f"{j['company']}/{j['role']}", "error": str(d)[:300]})
            continue
        n_ok += 1
        issues = check_email(d, prof, j, raw)
        n_clean += int(not issues)
        issue_count += len(issues)
        out.append({"job": f"{j['company']}/{j['role']}", "post": j["source_ref"], "fit": j["fit_score"],
                    "subject": d["subject"], "to": d["to"], "body": d["body"], "issues": issues})
    log(f"\n=== DRAFTS: {n_ok}/{len(picked)} drafted in {secs:.0f}s, {n_clean} with zero issues, {issue_count} issues total ===")
    for o in out:
        log(f"\n--- {o['job']} [{o.get('post')}] fit={o.get('fit')} -> {o.get('to')}")
        if "error" in o:
            log(f"ERROR {o['error']}")
            continue
        log(f"Subject: {o['subject']}\n{o['body']}")
        log(f"ISSUES: {o['issues'] or 'none'}")
    return {"drafted": n_ok, "clean": n_clean, "issues": issue_count, "items": out}


def one_run(run_no: int) -> dict:
    home = _HOME / f"run{run_no}" if ARGS.repeat > 1 else _HOME
    # fresh sandbox per run (config paths are module globals; repoint them)
    if home.exists() and home != _HOME:
        shutil.rmtree(home)
    for sub in ("data", "inbox/whatsapp", "logs"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    config.ROOT, config.DATA = home, home / "data"
    config.SETTINGS_FILE, config.DB_FILE, config.PROFILE_FILE = home / "data/settings.json", home / "data/applykaro.db", home / "data/profile.json"
    if config.DB_FILE.exists():
        for f in config.DATA.glob("applykaro.db*"):
            f.unlink()
    shutil.copy(EVAL_DIR / "profile.json", config.PROFILE_FILE)
    db.init()
    STATS["calls"].clear()
    STATS["attempts"] = 0
    STATS["attempt_errors"].clear()
    KINDS.clear()

    only = {x.strip() for x in ARGS.only.split(",") if x.strip()}
    exp = load_expected(only)
    items, post_text = build_items(exp)
    t0 = time.time()
    ing = extract.ingest(items)
    quiet = (lambda *_: None) if not ARGS.verbose else print
    t1 = time.time()
    ex = extract.extract_pending(log=quiet)
    t2 = time.time()
    sc = score.score_pending(log=quiet) if not ARGS.no_score else {}
    t3 = time.time()
    got = collect(exp)
    ev = evaluate(exp, got, post_text)
    summ = summarize(ev["m"])
    calls = STATS["calls"]
    timing = {"extract_s": round(t2 - t1, 1), "score_s": round(t3 - t2, 1), "total_s": round(t3 - t0, 1),
              "llm_calls": len(calls), "cli_attempts": STATS["attempts"],
              "llm_errors": len(STATS["attempt_errors"]),
              "by_stage": {s: sum(1 for c in calls if c["stage"] == s) for s in ("extract", "score", "draft")}}
    print(f"\n===== RUN {run_no}  sandbox={home}  code={Path(extract.__file__).parent} =====")
    print(f"ingest={ing} extract={ex} score={sc}")
    if ARGS.verbose or len(exp) <= 10:
        for pid in exp:
            for j in got[pid]["jobs"]:
                print(f"  {pid} | {j['company']} | {j['role']} | {j['exp_min']}-{j['exp_max']} | {j['apply_emails']} | "
                      f"{j['apply_links']} | fit={j['fit_score']} | {j['summary'][:120]!r}")
    print("\nPer-post failures:")
    for pid, fs in ev["failures"].items():
        print(f"  {pid}:")
        for f in fs:
            print(f"     - {f}")
    print("\nMetrics:")
    for k, v in summ.items():
        print(f"  {k:22s} {v}")
    print(f"  {'timing':22s} {timing}")
    if STATS["attempt_errors"]:
        print(f"  llm errors: {STATS['attempt_errors'][:5]}")
    result = {"summary": summ, "raw": ev["m"], "timing": timing, "failures": ev["failures"]}
    if ARGS.draft:
        result["drafts"] = run_drafts(exp, ARGS.draft, [p.strip() for p in ARGS.draft_posts.split(",") if p.strip()], print)
        result["timing"]["draft_calls"] = sum(1 for c in STATS["calls"] if c["stage"] == "draft")
    return result


def main():
    results = [one_run(i + 1) for i in range(ARGS.repeat)]
    if ARGS.repeat > 1:
        print("\n===== ACROSS RUNS =====")
        for k in results[0]["summary"]:
            print(f"  {k:22s} " + " | ".join(str(r["summary"][k]) for r in results))
    if ARGS.json:
        Path(ARGS.json).write_text(json.dumps(results, indent=2, ensure_ascii=False))
    if not ARGS.home and not ARGS.keep:
        shutil.rmtree(_HOME, ignore_errors=True)


if __name__ == "__main__":
    main()
