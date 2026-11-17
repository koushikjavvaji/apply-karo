"""Stage 2: raw posts -> structured jobs (fast model, batched)."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import config, db, llm
from .prefilter import content_hash, find_emails, find_urls, looks_like_job

# Posts per extraction call: bounded by count AND characters so one long digest does not blow the output budget.
BATCH = 10
BATCH_CHARS = 16000
POST_CHARS = 5000

JOB_ITEM = {
    "type": "object",
    "properties": {
        "company": {"type": "string", "description": "Hiring company. If unnamed, infer it from the apply email/link domain "
                    "(talent@lendingkart.com -> 'Lendingkart'). '' if truly unknown or an agency hiring for an undisclosed client"},
        "role": {"type": "string", "description": "Job title as written, cleaned, e.g. 'Backend Engineer (SDE-1)'"},
        "location": {"type": "string"},
        "work_mode": {"type": "string", "enum": ["onsite", "hybrid", "remote", "unknown"]},
        "exp_min": {"type": ["number", "null"], "description": "Minimum years required; 0 for freshers/batch hiring; null if not stated"},
        "exp_max": {"type": ["number", "null"], "description": "Maximum years; null for 'X+ yrs' or not stated"},
        "salary": {"type": "string", "description": "As stated, e.g. '8-12 LPA', '' if none"},
        "skills": {"type": "array", "items": {"type": "string"}, "description": "Max 10 key skills"},
        "apply_emails": {"type": "array", "items": {"type": "string"},
                         "description": "Every email the post says to send a CV/resume to (incl. cc and recruiters' personal gmail). "
                                        "De-obfuscate 'hr [at] x [dot] com' -> 'hr@x.com'. Exclude emails the post says NOT to use."},
        "apply_links": {"type": "array", "items": {"type": "string"},
                        "description": "This job's own apply/careers/form links, copied exactly (not group invites, social profiles, 'see all jobs', unsubscribe)"},
        "deadline": {"type": "string"},
        "summary": {"type": "string", "description": "<=30 words: what the team does and what they want"},
        "batch_or_freshers": {"type": "boolean", "description": "True if explicitly for freshers / a graduation batch"},
        "batches": {"type": "array", "items": {"type": "integer"},
                    "description": "Graduation years the post is RESTRICTED to, e.g. [2025, 2026]; [] if no batch restriction"},
        "email_subject_hint": {"type": "string", "description": "Exact subject line format if the post asks for one, else ''"},
        "special_instructions": {"type": "string", "description": "Anything the applicant MUST do (mention X in subject, attach GitHub, fill form first...), else ''"},
    },
    "required": ["company", "role", "location", "work_mode", "exp_min", "exp_max", "salary", "skills",
                 "apply_emails", "apply_links", "deadline", "summary", "batch_or_freshers", "batches",
                 "email_subject_hint", "special_instructions"],
}

SCHEMA = {
    "type": "object",
    "properties": {
        "posts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "idx": {"type": "integer"},
                    "kind": {"type": "string", "enum": ["job", "not_job", "spam_or_paid"],
                             "description": "spam_or_paid = candidate must pay (registration/training/processing fee, "
                                            "paid referral, 'guaranteed job'), task/like-videos scams, fake offers"},
                    "jobs": {"type": "array", "items": JOB_ITEM},
                },
                "required": ["idx", "kind", "jobs"],
            },
        }
    },
    "required": ["posts"],
}

SYSTEM = """You read raw job posts from Telegram/WhatsApp groups, LinkedIn posts and job-alert emails (mostly India tech hiring).
For each post decide kind and extract every distinct job opening in it (a digest can list many companies; one company can list several roles: one entry per role).

kind:
- job: a real opening with a company (or an apply email/link). One job per role per company.
- spam_or_paid: the candidate is asked to pay anything (registration/training/processing fee, "refundable" deposit, paid referral, "backdoor" entry), "guaranteed job / no interview, direct joining" for fees, earn-daily task scams (like videos, reviews), or a big-company name with only a free-mail contact plus a fee. Return jobs: [].
- not_job: referral REQUESTS ("can someone refer me"), questions/chatter, channel/group promos, course/bootcamp/training ads (even if they say "hiring partners" or "job guarantee" -> spam_or_paid if they sell a paid program), "DM me" posts with no company and no apply email/link. Return jobs: [].
A colleague offering free referrals for named openings IS a job post.
One application process covering several cadres/tracks of the same drive (e.g. "TCS NQT: Ninja / Digital / Prime") is ONE job.

Apply contact rules (most important - a wrong email/link wastes the candidate's application):
- Copy emails and URLs EXACTLY from the post text; never guess, complete or construct one.
- Obfuscated emails: "careers [at] plivo [dot] com", "founders(at)kroop(dot)ai", "hr {at} x {dot} in" -> write the real address (careers@plivo.com).
- Include every address the post says to send a CV to, including cc'd addresses and recruiters' personal gmail ids. Exclude addresses the post says not to use.
- Telegram posts end with a "Links:" line holding hidden hyperlinks in the order their anchor texts ("Apply here") appear: map them to the jobs in that order.
- In digests, give each job ONLY its own link/email, never another company's.
- Exception: when a digest ends with ONE shared link/email for all its jobs ("Referral Link -", "Apply for all:", "Fill this form for any role"), put that shared link/email on EVERY job it covers.
- Never use group invites (t.me, chat.whatsapp.com, wa.me), Instagram/YouTube/X profiles, "see all jobs" or unsubscribe links as apply links.
- Job-alert email chunks (LinkedIn/Naukri): the "View job"/"Apply Now" URL is the apply link of the job right above it.

Other fields:
- company: if not named, infer from the apply email domain or careers URL (jobs@cashfree.com -> Cashfree). Agencies hiring for an undisclosed client -> ''.
- Experience: '0-2 yrs' -> 0,2; '2+ years' -> 2,null; 'freshers' or 'YYYY batch' -> 0,1; '0.6 - 2 yrs' -> 0.6,2; not stated -> null,null (do not guess from the title).
- batches: graduation years the post is restricted to ('2025/2026 batch', '2026 passouts') else [].
- email_subject_hint: the exact subject format the post asks for (e.g. 'Backend-JP', 'AI Engineer - <your name> - <github link>').
- special_instructions: anything the applicant must include or do (GitHub link, 'one thing you built', fill form first, mention role in subject).
Posts may be in Hinglish; translate meaning, keep names/emails as written. Return one entry per input idx."""


_TAG_LIKE = re.compile(r"<(\s*/?\s*post\b)", re.I)


def _safe(s: str) -> str:
    """Neutralize anything that looks like our <post> delimiters so a post cannot break batch boundaries.
    Other angle brackets stay: subject templates like '<your name>' must reach the model unchanged."""
    return _TAG_LIKE.sub(lambda m: "\u2039" + m.group(1), s or "")


def _fmt(posts: list[dict]) -> str:
    parts = []
    for i, p in enumerate(posts):
        channel = re.sub(r"[\r\n]+", " ", _safe(p.get("channel") or ""))[:120]
        parts.append(f"<post idx={i} source={p['source']} channel={channel!r}>\n{_safe(p['text'][:POST_CHARS])}\n</post>")
    return "\n\n".join(parts)


def ingest(items: list[dict]) -> dict:
    """Store raw items. Dedupe by source_ref and by normalized content hash."""
    new = dup = skipped = 0
    with db.tx() as c:
        for it in items:
            if c.execute("SELECT 1 FROM raw_posts WHERE source_ref=?", (it["source_ref"],)).fetchone():
                continue
            h = content_hash(it["text"])
            status = "new"
            prior = c.execute("SELECT id FROM raw_posts WHERE content_hash=? AND status!='dup' LIMIT 1", (h,)).fetchone()
            if prior:
                status = "dup"
                dup += 1
                c.execute("UPDATE jobs SET seen_count=seen_count+1 WHERE raw_id=?", (prior["id"],))
            elif not looks_like_job(it["text"]):
                status = "skipped"
                skipped += 1
            else:
                new += 1
            c.execute(
                "INSERT INTO raw_posts(source, source_ref, channel, posted_at, url, text, content_hash, status)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (it["source"], it["source_ref"], it.get("channel", ""), it.get("posted_at", ""),
                 it.get("url", ""), it["text"], h, status))
    return {"new": new, "dup": dup, "skipped": skipped}


def _norm(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"\b(pvt|private|ltd|limited|inc|llp|technologies|technology|tech|solutions|labs|india|software|services|the)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _role_norm(s: str) -> str:
    s = (s or "").lower().replace("software development engineer", "sde").replace("software engineer", "swe")
    s = re.sub(r"\b(role|position|opening|hiring|for)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


FREE_MAIL = {"gmail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com", "rediffmail.com", "icloud.com",
             "live.com", "proton.me", "protonmail.com"}


def dedupe_key(company: str, role: str, emails: list[str], links: list[str]) -> str:
    comp = _norm(company)
    if not comp:
        if emails:
            dom = emails[0].split("@")[-1]
            comp = emails[0] if dom in FREE_MAIL else dom
        else:
            comp = links[0][:60] if links else ""
    return f"{comp}|{_role_norm(role)}"


_LEVEL = {"senior", "sr", "lead", "staff", "principal", "intern", "internship", "trainee", "junior", "jr", "manager",
          "head", "director", "architect", "associate", "i", "ii", "iii", "iv", "1", "2", "3", "4"}
_ROLE_SYN = [(r"software development engineer|software engineer|sde|swe", " swe "), (r"developer|dev|engineer", " eng "),
             (r"\bback[- ]?end\b", " backend "), (r"\bfront[- ]?end\b", " frontend "), (r"full[- ]?stack", " fullstack ")]


def _role_parts(role: str) -> tuple[set[str], set[str]]:
    """(core tokens outside parentheses, seniority tokens anywhere) for fuzzy same-job matching."""
    r = (role or "").lower()
    for pat, rep in _ROLE_SYN:
        r = re.sub(pat, rep, r)
    toks_all = set(re.findall(r"[a-z0-9]+", r))
    core = set(re.findall(r"[a-z0-9]+", re.sub(r"\([^)]*\)", " ", r))) - {"role", "position", "opening", "hiring", "for", "the", "a"}
    return core - _LEVEL, toks_all & _LEVEL


def _same_job(role_a: str, role_b: str, shared_contact: bool) -> bool:
    core_a, lvl_a = _role_parts(role_a)
    core_b, lvl_b = _role_parts(role_b)
    if not core_a or not core_b or lvl_a != lvl_b:
        return False
    if core_a == core_b:
        return True
    return shared_contact and (core_a <= core_b or core_b <= core_a)


# ---------------------------------------------------------------- contact cleaning

JUNK_URL = re.compile(
    r"(?i)(t\.me/|telegram\.me/|chat\.whatsapp\.com|wa\.me/|whatsapp\.com/channel|instagram\.com|youtube\.com|youtu\.be|"
    r"facebook\.com|twitter\.com|(?:^|//|\.)x\.com/|linkedin\.com/in/|linkedin\.com/(?:comm/)?jobs/search|"
    r"linkedin\.com/(?:comm/)?feed(?!/update/urn)|psettings|unsubscribe|/hashtag/)")
_TRACKING = re.compile(r"(?i)^(utm_\w+|trackingid|refid|lipi|midtoken|midsig|trk|trkemail|eid|otptoken|fbclid|gclid|"
                       r"igshid|si|src|sid|xp|px|ref_src|mc_cid|mc_eid|_hsenc|_hsmi)$")


def deobfuscate(text: str) -> str:
    """'careers [at] plivo [dot] com' / 'founders(at)kroop(dot)ai' / 'hr {at} x {dot} in' -> real addresses.

    Only bracketed forms and the full 'name at domain dot tld' pattern are rewritten, so prose like
    'engineers at swiggy.in' never becomes an email."""
    t = re.sub(r"\s*[\[\(\{<]\s*(?:at|@)\s*[\]\)\}>]\s*", "@", text or "", flags=re.I)
    t = re.sub(r"\s*[\[\(\{<]\s*(?:dot|\.)\s*[\]\)\}>]\s*", ".", t, flags=re.I)
    t = re.sub(r"\b([A-Za-z0-9._%+-]+)\s+(?:at|AT)\s+([A-Za-z0-9-]+)((?:\s+(?:dot|DOT)\s+[A-Za-z0-9-]{2,})+)\b",
               lambda m: f"{m.group(1)}@{m.group(2)}" + re.sub(r"\s+(?:dot|DOT)\s+", ".", m.group(3)), t)
    return t


def _ukey(u: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", (u or "").strip().lower()).rstrip("/")


def clean_url(u: str) -> str:
    """Drop tracking params; LinkedIn email links -> canonical job view URL."""
    u = (u or "").strip().rstrip(".,;:!*)]")
    m = re.search(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", u)
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
    try:
        parts = urlsplit(u)
    except ValueError:
        return u
    if parts.query:
        q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)]
        u = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q, safe="/:@"), parts.fragment))
    return u.rstrip("?")


def _snap_url(u: str, text_urls: list[str], text_flat: str) -> str | None:
    """Return the post's own copy of a URL the model gave (models drop query strings or truncate)."""
    k = _ukey(u.rstrip(".,;:!*)]"))
    if len(k) < 6:
        return None
    for t in text_urls:
        if _ukey(t) == k:
            return t
    if "/" in k:
        cands = [t for t in text_urls if _ukey(t).startswith(k) or (k.startswith(_ukey(t)) and len(_ukey(t)) > 15)]
        if len(cands) == 1:
            return cands[0]
    if k in text_flat:  # URL written without scheme in the post ("careers.x.com/jobs/12")
        return u if u.lower().startswith("http") else "https://" + u
    return None


def _clean_job(j: dict, raw_text: str, n_jobs: int = 1) -> dict:
    """Trust but verify: keep only emails/links that are really in the post, cleaned."""
    text_emails = find_emails(deobfuscate(raw_text))
    allowed = set(text_emails)
    emails = []
    mailtos = [re.sub(r"(?i)^mailto:", "", u or "").split("?")[0] for u in j.get("apply_links") or []
               if (u or "").lower().startswith("mailto:")]
    for e in list(j.get("apply_emails") or []) + mailtos:
        e = (e or "").strip().strip(".,;:<>()[]").lower()
        e = re.sub(r"^mailto:", "", e)
        if e in allowed and e not in emails:
            emails.append(e)
    text_urls = find_urls(raw_text)
    text_flat = re.sub(r"https?://(www\.)?", "", raw_text.lower())
    links = []
    for u in j.get("apply_links") or []:
        if (u or "").lower().startswith("mailto:") or "@" in (u or "").split("/")[0]:
            continue
        src = _snap_url(u or "", text_urls, text_flat)
        if not src or JUNK_URL.search(src):
            continue
        cu = clean_url(src)
        if cu not in links:
            links.append(cu)
    if not links and not emails and n_jobs == 1:
        # single-job post where the model missed the contact: take the post's own non-junk URLs / single email
        links = [clean_url(u) for u in text_urls if not JUNK_URL.search(u)][:2]
        if not links and len(allowed) == 1:
            emails = list(allowed)
    j["apply_emails"] = emails
    j["apply_links"] = links
    j["apply_method"] = ("both" if emails and links else "email" if emails else "link" if links else "unknown")
    return j


def _batches(rows: list[dict]) -> list[list[dict]]:
    out, cur, size = [], [], 0
    # free no-card APIs allow ~8k tokens/minute: keep each call well under that
    max_n, max_chars = (5, 7000) if llm.free_mode() else (BATCH, BATCH_CHARS)
    for r in rows:
        n = min(len(r["text"]), POST_CHARS) + 100
        if cur and (len(cur) >= max_n or size + n > max_chars):
            out.append(cur)
            cur, size = [], 0
        cur.append(r)
        size += n
    if cur:
        out.append(cur)
    return out


def _find_existing(c, key: str, j: dict):
    row = c.execute("SELECT id, role, apply_emails, apply_links FROM jobs WHERE dedupe_key=?", (key,)).fetchone()
    if row:
        return row
    comp = key.split("|", 1)[0]
    if not comp:
        return None
    for row in c.execute("SELECT id, role, apply_emails, apply_links FROM jobs WHERE substr(dedupe_key, 1, ?)=?",
                         (len(comp) + 1, comp + "|")).fetchall():
        shared = bool(set(db.pj(row["apply_emails"])) & set(j["apply_emails"])
                      or set(db.pj(row["apply_links"])) & set(j["apply_links"]))
        if _same_job(row["role"], j.get("role", ""), shared):
            return row
    return None


def _extras(j: dict) -> str:
    batches = [int(b) for b in (j.get("batches") or []) if isinstance(b, (int, float)) and 1990 < b < 2100]
    bits = [j.get("special_instructions") or "",
            f"Subject format: {j['email_subject_hint']}" if j.get("email_subject_hint") else "",
            f"Eligible batches: {', '.join(str(b) for b in sorted(set(batches)))}" if batches else ""]
    return " | ".join(b.strip() for b in bits if b and b.strip())


class _OutOfTime(Exception):
    """The cloud run's time budget is used up: the batch was not attempted and stays queued for the next run."""


def extract_pending(limit: int = 300, log=print, deadline: float | None = None) -> dict:
    """deadline (epoch seconds, cloud only): stop starting AI calls once it passes. Finished batches are still
    saved and the rest stay 'new' for the next run, so a big backlog can never time out the whole run unsaved."""
    settings = config.load_settings()
    with db.tx() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM raw_posts WHERE status='new' ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    if not rows:
        return {"posts": 0, "jobs": 0}
    model = settings.get("model_fast", "haiku")
    batches = _batches(rows)
    log(f"[extract] {len(rows)} posts in {len(batches)} batches ({model})")

    def run(batch):
        if deadline is None:
            return llm.ask_json(SYSTEM, _fmt(batch), SCHEMA, model=model)
        left = deadline - time.time()
        if left < 15:
            raise _OutOfTime()
        return llm.ask_json(SYSTEM, _fmt(batch), SCHEMA, model=model, retries=1, timeout=int(min(60, left)))

    results = llm.map_parallel(run, batches, workers=4)
    answers: dict[int, dict] = {}
    missing: list[dict] = []
    rate_limited: set[int] = set()  # failed only because of a provider rate limit: retry next run, never park
    for batch, res in zip(batches, results):
        if isinstance(res, _OutOfTime):
            rate_limited.update(p["id"] for p in batch)  # not attempted: stays 'new' for the next run
            continue
        if isinstance(res, Exception):
            log(f"[extract] batch of {len(batch)} failed: {str(res)[:200]}")
            if isinstance(res, llm.LLMRateLimited) or "rate limit" in str(res).lower() or " 429" in str(res):
                rate_limited.update(p["id"] for p in batch)
                if llm.free_mode():
                    continue  # small re-batches would hit the same per-minute limit; next run picks them up
            missing += batch
            continue
        by_idx = {r.get("idx"): r for r in (res.get("posts") or []) if isinstance(r, dict)}
        for i, p in enumerate(batch):
            if by_idx.get(i) is not None:
                answers[p["id"]] = by_idx[i]
            else:
                missing.append(p)
    fatal = next((r for r in results if isinstance(r, llm.LLMFatal)), None)
    if missing and fatal:
        log(f"[extract] stopping: {fatal}")
    elif missing and deadline is not None and time.time() > deadline - 15:
        rate_limited.update(p["id"] for p in missing)  # no time left for the small-batch retry: next run
    elif missing:  # second chance in small batches (model skipped an idx, or a whole call failed)
        log(f"[extract] retrying {len(missing)} posts in small batches")
        small = [missing[i:i + 3] for i in range(0, len(missing), 3)]
        for batch, res in zip(small, llm.map_parallel(run, small, workers=4)):
            if isinstance(res, _OutOfTime):
                rate_limited.update(p["id"] for p in batch)
                continue
            if isinstance(res, Exception):
                log(f"[extract] retry batch of {len(batch)} failed: {str(res)[:200]}")
                if isinstance(res, llm.LLMRateLimited) or "rate limit" in str(res).lower() or " 429" in str(res):
                    rate_limited.update(p["id"] for p in batch)
                continue
            by_idx = {r.get("idx"): r for r in (res.get("posts") or []) if isinstance(r, dict)}
            for i, p in enumerate(batch):
                if by_idx.get(i) is not None:
                    answers[p["id"]] = by_idx[i]

    jobs_added = errors = merged = deferred = 0
    with db.tx() as c:
        for p in rows:
            r = answers.get(p["id"])
            if not r and p["id"] in rate_limited:
                deferred += 1  # stays 'new': the next run extracts it (rate limits are not the post's fault)
                continue
            if not r:
                errors += 1
                c.execute("UPDATE raw_posts SET status='error' WHERE id=?", (p["id"],))
                continue
            kind = r.get("kind")
            jobs = [j for j in (r.get("jobs") or []) if isinstance(j, dict)]
            if kind != "job" or not jobs:
                c.execute("UPDATE raw_posts SET status=? WHERE id=?",
                          ("spam" if kind == "spam_or_paid" else "not_job", p["id"]))
                continue
            c.execute("UPDATE raw_posts SET status='extracted' WHERE id=?", (p["id"],))
            # reposts that arrived before this post was extracted were marked 'dup' at ingest but had no job to
            # bump yet; count them now (later reposts bump seen_count in ingest())
            copies = c.execute("SELECT COUNT(*) n FROM raw_posts WHERE content_hash=? AND (id=? OR status='dup')",
                               (p.get("content_hash") or "", p["id"])).fetchone()["n"] or 1
            for j in jobs:
                j = _clean_job(j, p["text"], n_jobs=len(jobs))
                if not (j.get("company") or j["apply_emails"] or j["apply_links"]):
                    continue
                key = dedupe_key(j.get("company", ""), j.get("role", ""), j["apply_emails"], j["apply_links"])
                existing = _find_existing(c, key, j)
                if existing:
                    # merge contact info from the repost
                    em = list(dict.fromkeys(db.pj(existing["apply_emails"]) + j["apply_emails"]))
                    ln = list(dict.fromkeys(db.pj(existing["apply_links"]) + j["apply_links"]))
                    method = "both" if em and ln else "email" if em else "link" if ln else "unknown"
                    c.execute("UPDATE jobs SET seen_count=seen_count+?, apply_emails=?, apply_links=?, apply_method=?,"
                              " updated_at=datetime('now') WHERE id=?", (copies, db.jl(em), db.jl(ln), method, existing["id"]))
                    merged += 1
                    continue
                extra = _extras(j)
                c.execute(
                    "INSERT INTO jobs(raw_id, dedupe_key, company, role, location, work_mode, exp_min, exp_max, salary,"
                    " skills, apply_emails, apply_links, apply_method, deadline, summary, source, channel, source_url, posted_at,"
                    " seen_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (p["id"], key, j.get("company", ""), j.get("role", ""), j.get("location", ""), j.get("work_mode", "unknown"),
                     _num(j.get("exp_min")), _num(j.get("exp_max")), j.get("salary", ""), db.jl(j.get("skills")),
                     db.jl(j["apply_emails"]), db.jl(j["apply_links"]), j["apply_method"], j.get("deadline", ""),
                     ((j.get("summary") or "") + (f"\nNOTE: {extra}" if extra else "")).strip(),
                     p["source"], p.get("channel", ""), p.get("url", ""), p.get("posted_at") or datetime.now(timezone.utc).isoformat(),
                     copies))
                jobs_added += 1
    log(f"[extract] +{jobs_added} jobs ({merged} merged into existing), {errors} posts errored"
        + (f", {deferred} queued for the next run (AI rate/time limit)" if deferred else ""))
    return {"posts": len(rows), "jobs": jobs_added, "errors": errors, "deferred": deferred}


def _num(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None
