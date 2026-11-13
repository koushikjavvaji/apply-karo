"""Stage 4: tailored application emails (smart model) and follow-ups (fast model)."""
from __future__ import annotations

import re

from . import config, db, llm, profile as profile_mod

EMAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "body": {"type": "string"},
        "angle": {"type": "string", "enum": ["domain_match", "stack_match", "impact_numbers", "ai_builder", "fresher_hunger", "other"],
                  "description": "The main pitch angle used (for A/B learning)"},
        "to": {"type": "string", "description": "Best email from the job's apply_emails"},
    },
    "required": ["subject", "body", "angle", "to"],
}

SYSTEM = """You write cold job-application emails for a software engineer in India that get replies from busy recruiters and founders.
Hard rules:
- 90-140 words in the body. Plain text. No markdown, no bullet symbols other than '- ', no emojis.
- Line 1: greeting ("Hi <Name>," if a name is known from the post, else "Hi <Company> team,").
- Sentence 1: the exact role + one hook connecting the candidate to THIS company's work.
- Then 2-3 lines of proof: pick the candidate's proof points that best match the job (numbers kept exactly as given). Never invent experience, numbers, or skills.
- Mention notice period/availability ONLY if given in the candidate notes.
- End with a low-friction ask ("Happy to do a quick call or take an assignment this week.") then sign-off with name, phone, LinkedIn/GitHub if available.
- Say the resume is attached.
- If the post gives a required subject format or special instruction, follow it EXACTLY.
- Subject: specific, < 70 chars, e.g. "SDE-1 Backend | 1.5 yrs payouts @ Pine Labs | Name".
- BANNED phrases: "I hope this email finds you well", "I am writing to express", "passionate", "esteemed organization", "kindly", "dear sir/madam", "I came across"."""

FOLLOWUP_SCHEMA = {
    "type": "object",
    "properties": {"body": {"type": "string"}},
    "required": ["body"],
}

FOLLOWUP_SYSTEM = """Write a short follow-up (40-70 words) to a job application email that got no reply.
Plain text, polite, confident, adds ONE new relevant detail or link not in the original, restates the role, and ends with a simple ask.
No guilt-tripping, no "just checking in", no "bumping this". Sign with the candidate's first name."""


def _signature(prof: dict) -> str:
    bits = [prof.get("name", "")]
    for k in ("phone", "linkedin", "github", "portfolio"):
        if prof.get(k):
            bits.append(prof[k])
    return "\n".join(b for b in bits if b)


def _clean_body(body: str) -> str:
    body = body.replace("\r\n", "\n")
    body = re.sub(r"\*\*(.+?)\*\*", r"\1", body)  # strip stray markdown bold
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def draft_for_job(job_id: int, model: str | None = None) -> dict:
    settings = config.load_settings()
    prof = profile_mod.load_profile()
    if not prof:
        raise RuntimeError("No profile. Add resume.pdf and run `applykaro profile`.")
    with db.tx() as c:
        job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        raw = c.execute("SELECT text FROM raw_posts WHERE id=?", (job["raw_id"],)).fetchone() if job else None
    if not job:
        raise ValueError(f"job {job_id} not found")
    j = db.job_dict(job)
    prompt = (
        f"CANDIDATE PROFILE:\n{profile_mod.compact(prof)}\n\nSIGNATURE TO USE:\n{_signature(prof)}\n\n"
        f"JOB (extracted): {j['role']} at {j['company']} | {j['location']} | exp {j['exp_min']}-{j['exp_max']}"
        f" | skills: {', '.join(j['skills'])}\nSummary: {j['summary']}\nApply emails: {', '.join(j['apply_emails']) or 'none'}\n"
        f"Why it fits (scorer): {'; '.join(j['fit_reasons'])}\n\n"
        f"ORIGINAL POST (for names, tone, and instructions):\n{(raw['text'] if raw else '')[:3000]}"
    )
    out = llm.ask_json(SYSTEM, prompt, EMAIL_SCHEMA, model=model or settings.get("model_smart", "opus"))
    to = out.get("to", "").strip().lower()
    if to not in j["apply_emails"]:
        to = j["apply_emails"][0] if j["apply_emails"] else ""
    body = _clean_body(out["body"])
    with db.tx() as c:
        c.execute("UPDATE emails SET status='discarded' WHERE job_id=? AND status='draft' AND kind='application'", (job_id,))
        cur = c.execute(
            "INSERT INTO emails(job_id, kind, to_addr, subject, body, angle, status) VALUES(?,?,?,?,?,?, 'draft')",
            (job_id, "application", to, out["subject"].strip(), body, out.get("angle", "other")))
        c.execute("UPDATE jobs SET status='drafted', updated_at=datetime('now') WHERE id=? AND status IN ('new','shortlisted')", (job_id,))
        eid = cur.lastrowid
    return {"email_id": eid, "to": to, "subject": out["subject"], "body": body}


def shortlist_and_draft(log=print, draft: bool = True) -> dict:
    """Pick today's top N and draft emails for those that accept email."""
    settings = config.load_settings()
    n = int(settings.get("daily_top_n", 10))
    with db.tx() as c:
        top = c.execute(
            "SELECT id, apply_method FROM jobs WHERE status='new' AND fit_score IS NOT NULL AND fit_score >= 55"
            " ORDER BY fit_score DESC, seen_count DESC, id DESC LIMIT ?", (n,)).fetchall()
        for r in top:
            c.execute("UPDATE jobs SET status='shortlisted', updated_at=datetime('now') WHERE id=?", (r["id"],))
    to_draft = [r["id"] for r in top if r["apply_method"] in ("email", "both")]
    log(f"[draft] shortlisted {len(top)}; drafting {len(to_draft) if draft else 0} emails ({settings.get('model_smart')})")
    if not draft or not to_draft:
        return {"shortlisted": len(top), "drafted": 0}
    res = llm.map_parallel(draft_for_job, to_draft, workers=3)
    ok = sum(1 for r in res if not isinstance(r, Exception))
    for r in res:
        if isinstance(r, Exception):
            log(f"[draft] failed: {r}")
    return {"shortlisted": len(top), "drafted": ok}


def draft_followups(log=print) -> dict:
    """Create follow-up drafts for applications with no reply after N days."""
    settings = config.load_settings()
    days = int(settings.get("followup_after_days", 5))
    maxf = int(settings.get("max_followups", 1))
    prof = profile_mod.load_profile() or {}
    with db.tx() as c:
        due = c.execute(f"""
            SELECT e.* FROM emails e JOIN jobs j ON j.id=e.job_id
            WHERE e.kind='application' AND e.status='sent' AND e.sent_at <= datetime('now', '-{days} days')
              AND j.status='applied'
              AND NOT EXISTS (SELECT 1 FROM replies r WHERE r.job_id=e.job_id AND r.classification!='auto_reply')
              AND (SELECT COUNT(*) FROM emails f WHERE f.job_id=e.job_id AND f.kind='followup' AND f.status IN ('draft','sent')) < ?
              AND NOT EXISTS (SELECT 1 FROM emails f WHERE f.job_id=e.job_id AND f.kind='followup' AND f.status='draft')
              AND NOT EXISTS (SELECT 1 FROM emails f WHERE f.job_id=e.job_id AND f.kind='followup' AND f.status='sent'
                              AND f.sent_at > datetime('now', '-{days} days'))
        """, (maxf,)).fetchall()
    made = 0
    for e in due:
        try:
            out = llm.ask_json(
                FOLLOWUP_SYSTEM,
                f"CANDIDATE:\n{profile_mod.compact(prof) if prof else ''}\n\nORIGINAL EMAIL (subject: {e['subject']}):\n{e['body']}",
                FOLLOWUP_SCHEMA, model=settings.get("model_fast", "haiku"))
        except Exception as ex:  # noqa: BLE001
            log(f"[followup] failed for job {e['job_id']}: {ex}")
            continue
        subj = e["subject"] if e["subject"].lower().startswith("re:") else f"Re: {e['subject']}"
        with db.tx() as c:
            c.execute("INSERT INTO emails(job_id, kind, to_addr, subject, body, angle, status, message_id) VALUES(?,?,?,?,?,?,'draft',?)",
                      (e["job_id"], "followup", e["to_addr"], subj, _clean_body(out["body"]), e["angle"], e["message_id"]))
        made += 1
    log(f"[followup] {made} follow-up drafts ready")
    return {"followups": made}
