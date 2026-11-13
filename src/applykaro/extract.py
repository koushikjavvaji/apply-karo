"""Stage 2: raw posts -> structured jobs (fast model, batched)."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from . import config, db, llm
from .prefilter import content_hash, find_emails, find_urls, looks_like_job

BATCH = 12

JOB_ITEM = {
    "type": "object",
    "properties": {
        "company": {"type": "string", "description": "Hiring company; '' if truly unknown (not the recruiter agency unless it is the employer)"},
        "role": {"type": "string", "description": "Job title, cleaned, e.g. 'Backend Engineer (SDE-1)'"},
        "location": {"type": "string"},
        "work_mode": {"type": "string", "enum": ["onsite", "hybrid", "remote", "unknown"]},
        "exp_min": {"type": ["number", "null"], "description": "Minimum years required; 0 for freshers; null if not stated"},
        "exp_max": {"type": ["number", "null"]},
        "salary": {"type": "string", "description": "As stated, e.g. '8-12 LPA', '' if none"},
        "skills": {"type": "array", "items": {"type": "string"}, "description": "Max 10 key skills"},
        "apply_emails": {"type": "array", "items": {"type": "string"}, "description": "Emails to send applications to, exactly as written"},
        "apply_links": {"type": "array", "items": {"type": "string"}, "description": "Application / careers / form links (not the group invite, not shorteners for other groups)"},
        "deadline": {"type": "string"},
        "summary": {"type": "string", "description": "<=30 words: what the team does and what they want"},
        "batch_or_freshers": {"type": "boolean", "description": "True if explicitly for freshers / a graduation batch"},
        "email_subject_hint": {"type": "string", "description": "Exact subject line format if the post asks for one, else ''"},
        "special_instructions": {"type": "string", "description": "Anything the applicant MUST do (mention X in subject, attach portfolio, fill form first...), else ''"},
    },
    "required": ["company", "role", "location", "work_mode", "exp_min", "exp_max", "salary", "skills",
                 "apply_emails", "apply_links", "deadline", "summary", "batch_or_freshers",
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
                             "description": "spam_or_paid = fees asked, 'pay for referral', MLM, fake"},
                    "jobs": {"type": "array", "items": JOB_ITEM},
                },
                "required": ["idx", "kind", "jobs"],
            },
        }
    },
    "required": ["posts"],
}

SYSTEM = """You read raw job posts from Telegram/WhatsApp groups, LinkedIn posts and job-alert emails (mostly India tech hiring).
For each post decide kind and extract every distinct job opening in it (one post can list several companies or roles).
Rules:
- Copy emails and URLs EXACTLY from the text; never guess or construct an email/URL.
- Ignore links that are group invites, channel promos, or 'join our telegram' links.
- If a post is only a referral request, a meme, a course ad, or a 'DM me' with no company -> not_job.
- Posts asking candidates to pay money -> spam_or_paid.
- Years like '0-2 yrs', '2+ years', 'freshers', '2024/2025 batch' -> exp_min/exp_max (freshers => 0,1).
Return one entry per input idx."""


def _fmt(posts: list[dict]) -> str:
    parts = []
    for i, p in enumerate(posts):
        parts.append(f"<post idx={i} source={p['source']} channel={p.get('channel','')!r}>\n{p['text'][:3500]}\n</post>")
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


def dedupe_key(company: str, role: str, emails: list[str], links: list[str]) -> str:
    comp = _norm(company)
    if not comp:
        comp = (emails[0].split("@")[-1] if emails else "") or (links[0][:60] if links else "")
    return f"{comp}|{_role_norm(role)}"


def _clean_job(j: dict, raw_text: str) -> dict:
    # trust but verify: only keep emails/links that literally appear in the post
    text_emails = set(find_emails(raw_text))
    text_lower = raw_text.lower()
    j["apply_emails"] = [e.lower().strip(".") for e in j.get("apply_emails", []) if e.lower().strip(".") in text_emails]
    links = []
    for u in j.get("apply_links", []):
        u = u.strip().rstrip(".,)")
        if u and (u.lower() in text_lower or u.lower().split("?")[0] in text_lower) and not re.search(r"t\.me/|chat\.whatsapp\.com|wa\.me/", u):
            links.append(u)
    if not links and not j["apply_emails"]:
        # model may have shortened a URL; fall back to URLs in the post that are not group invites
        links = [u for u in find_urls(raw_text) if not re.search(r"t\.me/|chat\.whatsapp\.com|wa\.me/|youtube|instagram", u)][:2]
        if not j["apply_emails"]:
            j["apply_emails"] = list(text_emails)[:1] if len(text_emails) == 1 else []
    j["apply_links"] = links
    j["apply_method"] = ("both" if j["apply_emails"] and links else "email" if j["apply_emails"]
                         else "link" if links else "unknown")
    return j


def extract_pending(limit: int = 300, log=print) -> dict:
    settings = config.load_settings()
    with db.tx() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM raw_posts WHERE status='new' ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    if not rows:
        return {"posts": 0, "jobs": 0}
    batches = [rows[i:i + BATCH] for i in range(0, len(rows), BATCH)]
    log(f"[extract] {len(rows)} posts in {len(batches)} batches ({settings['model_fast']})")

    def run(batch):
        return llm.ask_json(SYSTEM, _fmt(batch), SCHEMA, model=settings.get("model_fast", "haiku"))

    results = llm.map_parallel(run, batches, workers=4)
    jobs_added = errors = 0
    with db.tx() as c:
        for batch, res in zip(batches, results):
            if isinstance(res, Exception):
                errors += len(batch)
                log(f"[extract] batch failed: {res}")
                for p in batch:
                    c.execute("UPDATE raw_posts SET status='error' WHERE id=?", (p["id"],))
                continue
            by_idx = {r.get("idx"): r for r in res.get("posts", [])}
            for i, p in enumerate(batch):
                r = by_idx.get(i)
                if not r:
                    c.execute("UPDATE raw_posts SET status='error' WHERE id=?", (p["id"],))
                    continue
                if r["kind"] != "job" or not r.get("jobs"):
                    c.execute("UPDATE raw_posts SET status='not_job' WHERE id=?", (p["id"],))
                    continue
                c.execute("UPDATE raw_posts SET status='extracted' WHERE id=?", (p["id"],))
                for j in r["jobs"]:
                    j = _clean_job(j, p["text"])
                    if not (j.get("company") or j["apply_emails"] or j["apply_links"]):
                        continue
                    key = dedupe_key(j.get("company", ""), j.get("role", ""), j["apply_emails"], j["apply_links"])
                    existing = c.execute("SELECT id, apply_emails, apply_links FROM jobs WHERE dedupe_key=?", (key,)).fetchone()
                    if existing:
                        # merge contact info from the repost
                        em = list(dict.fromkeys(db.pj(existing["apply_emails"]) + j["apply_emails"]))
                        ln = list(dict.fromkeys(db.pj(existing["apply_links"]) + j["apply_links"]))
                        method = "both" if em and ln else "email" if em else "link" if ln else "unknown"
                        c.execute("UPDATE jobs SET seen_count=seen_count+1, apply_emails=?, apply_links=?, apply_method=?,"
                                  " updated_at=datetime('now') WHERE id=?", (db.jl(em), db.jl(ln), method, existing["id"]))
                        continue
                    extra = " | ".join(x for x in (j.get("special_instructions"), j.get("email_subject_hint") and f"Subject format: {j['email_subject_hint']}") if x)
                    c.execute(
                        "INSERT INTO jobs(raw_id, dedupe_key, company, role, location, work_mode, exp_min, exp_max, salary,"
                        " skills, apply_emails, apply_links, apply_method, deadline, summary, source, channel, source_url, posted_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (p["id"], key, j.get("company", ""), j.get("role", ""), j.get("location", ""), j.get("work_mode", "unknown"),
                         j.get("exp_min"), j.get("exp_max"), j.get("salary", ""), db.jl(j.get("skills")),
                         db.jl(j["apply_emails"]), db.jl(j["apply_links"]), j["apply_method"], j.get("deadline", ""),
                         (j.get("summary", "") + (f"\nNOTE: {extra}" if extra else "")).strip(),
                         p["source"], p.get("channel", ""), p.get("url", ""), p.get("posted_at") or datetime.now(timezone.utc).isoformat()))
                    jobs_added += 1
    log(f"[extract] +{jobs_added} jobs, {errors} posts errored")
    return {"posts": len(rows), "jobs": jobs_added, "errors": errors}
