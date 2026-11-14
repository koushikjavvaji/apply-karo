"""Stage 4: tailored application emails (smart model) and follow-ups (fast model)."""
from __future__ import annotations

import json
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
- Body: 90-130 words BEFORE the signature block. Plain text. No markdown, no bullet symbols other than '- ', no emojis.
- Line 1: greeting ("Hi <Name>," if a person's name is known from the post, else "Hi <Company> team,").
- Sentence 1: the exact role + one concrete hook linking the candidate's real work to what THIS post says the team does.
  Use only company facts stated in the post (or truly common knowledge); no flattery, no generic lines like "I care about quality".
- Then 2-3 proof points that best match THIS job (payments/scale for fintech backend, the RAG/LLM work for AI roles),
  numbers copied exactly from the profile. Never invent experience, numbers, employers, skills or links.
- Do not volunteer missing skills or weaknesses; at most one short clause if the post makes that skill a hard requirement.
- Mention notice period/availability ONLY if given in the candidate notes.
- Say the resume is attached. End with a low-friction ask ("Happy to do a quick call or take an assignment this week."),
  then "Thanks," and the signature block exactly as given.
- Follow every instruction in the post literally (include GitHub, "3 lines on the hardest thing you built", "one thing you're proud of",
  no cover letter, mention a code) - these posts filter on it.
- Subject (< 80 chars): if the post gives a full template ("AI Engineer - <your name> - <github link>"), fill it exactly with the
  candidate's details and nothing else. If it only asks to mention a code/keyword ("mention Backend-JP in subject"), start the subject
  with that code, then " | " and a specific line. Otherwise "<exact role> | <one real proof point from the profile> | <name>".
  Every number in the subject must come from the profile (years of experience exactly as given there).
  Never leave <placeholders> unfilled.
- BANNED phrases: "I hope this email finds you well", "I am writing to express", "passionate", "esteemed organization", "kindly",
  "dear sir/madam", "I came across", "I'm excited to apply", "perfect fit", "thrilled"."""

FOLLOWUP_SCHEMA = {
    "type": "object",
    "properties": {"body": {"type": "string"}},
    "required": ["body"],
}

FOLLOWUP_SYSTEM = """Write a short follow-up (40-70 words) to a job application email that got no reply.
Plain text, polite, confident, restates the role, and ends with a simple ask.
You may add ONE more relevant achievement, but ONLY one that is literally in the candidate profile below and not already in
the original email. NEVER invent links, articles, case studies, projects, offers or events. Only links that appear in the
profile may be used. No guilt-tripping, no "just checking in", no "bumping this".
Start with a greeting line: "Hi <recruiter first name>," if the original email names one, else "Hi <Company> team,".
Do NOT end with a sign-off or signature ("Thanks, <name>"): that is appended automatically."""


# ------------------------------------------------------------------ fact guard
# Free and paid models both occasionally "improve" an email with facts that aren't true (a made-up case-study link,
# "1.5 yrs" for 1 year). Every number and link in generated text must appear in the resume/profile/post/original mail.
_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>()\"']+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|in|io|ai|dev|app|co|org|net|me)(?:/[^\s<>()\"']*)?")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")


def _norm_url(u: str) -> str:
    u = re.sub(r"(?i)^https?://", "", u.strip().rstrip(".,;:!?)\u2019'\""))
    u = re.sub(r"(?i)^www\.", "", u)
    return u.rstrip("/").lower()


def _norm_num(n: str) -> str:
    n = n.replace(",", "")
    return n[:-2] if n.endswith(".0") else n


def _facts(text: str) -> tuple[set[str], set[str]]:
    text = (text or "").replace("\u2011", "-").replace("\u2010", "-").replace("\u2013", "-")
    urls = {_norm_url(u) for u in _URL.findall(text)}
    stripped = _URL.sub(" ", text)
    nums = {_norm_num(n) for n in _NUM.findall(stripped)}
    return urls, nums


def unsupported_facts(generated: str, sources: str) -> list[str]:
    """Links/numbers in `generated` that appear nowhere in `sources`."""
    g_urls, g_nums = _facts(generated)
    s_urls, s_nums = _facts(sources)
    s_text = (sources or "").lower()
    bad = [f"link {u}" for u in sorted(g_urls) if u not in s_urls and u not in s_text]
    bad += [f"number {n}" for n in sorted(g_nums) if n not in s_nums]
    return bad


def _drop_bad_sentences(text: str, bad: list[str]) -> str:
    """Last resort: remove any sentence/line that still contains an unsupported link or number."""
    tokens = [b.split(" ", 1)[1] for b in bad]
    out_lines = []
    for line in text.split("\n"):
        parts = re.split(r"(?<=[.!?])\s+", line)
        keep = []
        for sent in parts:
            u, n = _facts(sent)
            if any(t in u or t in n for t in tokens):
                continue
            keep.append(sent)
        if keep or not line.strip():
            out_lines.append(" ".join(keep))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()


def ask_checked(system: str, prompt: str, schema: dict, model: str, fields: list[str], sources: str) -> dict:
    """ask_json + fact guard: one corrective retry, then strip any sentence that is still unsupported."""
    out = llm.ask_json(system, prompt, schema, model=model)
    bad = unsupported_facts("\n".join(str(out.get(f, "")) for f in fields), sources)
    if not bad:
        return out
    retry = (prompt + "\n\nIMPORTANT: your previous draft contained facts that are NOT in the profile or the post: "
             + ", ".join(bad) + ". Rewrite it using ONLY numbers and links that appear above. Do not invent anything.")
    out = llm.ask_json(system, retry, schema, model=model)
    bad = unsupported_facts("\n".join(str(out.get(f, "")) for f in fields), sources)
    for f in fields:
        if bad and isinstance(out.get(f), str):
            out[f] = _drop_bad_sentences(out[f], bad)
    return out


def _sources(prof: dict, *extra: str) -> str:
    return "\n".join([profile_mod.compact(prof), prof.get("_resume_text", ""), _signature(prof), *extra])


def _signature(prof: dict) -> str:
    bits = [prof.get("name", "")]
    for k in ("phone", "linkedin", "github", "portfolio"):
        if prof.get(k):
            bits.append(prof[k])
    return "\n".join(b for b in bits if b)


_SIGNOFF = re.compile(r"(?is)\n\s*(?:thanks|thank you|regards|best regards|best|cheers|sincerely|warm regards)"
                      r"[ \t]*[,!.]?[ \t]*(?:\n[^\n]{0,60}){0,2}\s*$")


def _followup_body(body: str, prof: dict) -> str:
    """The model's text without any sign-off it added, plus 'Thanks,' and the candidate's full name (never a guessed
    'first name': for 'Javvaji Venkata Koushik' a model picks the surname)."""
    body = _SIGNOFF.sub("", _clean_body(body)).rstrip()
    body = re.sub(r"^((?:Hi|Hello|Dear) [^,\n]{1,60},)[ \t]*\n?[ \t]*(?=\S)", r"\1\n\n", body)  # greeting on its own line
    name = (prof or {}).get("name", "").strip()
    return body + "\n\nThanks,\n" + name if name else body


def _clean_body(body: str) -> str:
    body = body.replace("\r\n", "\n")
    body = re.sub(r"\*\*(.+?)\*\*", r"\1", body)  # strip stray markdown bold
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def _fix_subject(subject: str, summary: str) -> str:
    """Guarantee a literal subject code the post asked for ("mention Backend-JP in subject") is in the subject."""
    m = re.search(r"Subject format: ([^|\n]+)", summary)
    hint = m.group(1).strip().strip('"\'') if m else ""
    if not hint or len(hint) > 40 or re.search(r"(?i)[<\[{]|name|role|position|exp|years|your", hint):
        return subject  # a template, not a literal code: the model fills it
    if hint.lower() not in subject.lower():
        subject = f"{hint} | {subject}"
    return subject


def draft_for_job(job_id: int, model: str | None = None) -> dict:
    settings = config.load_settings()
    prof = profile_mod.load_profile()
    if not prof:
        raise RuntimeError("No profile. Add resume.pdf and run `applykaro profile`.")
    with db.tx() as c:
        job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        raw = c.execute("SELECT text FROM raw_posts WHERE id=?", (job["raw_id"],)).fetchone() if job else None
        done = c.execute("SELECT to_addr FROM emails WHERE job_id=? AND kind='application' AND status IN ('sent','sending')",
                         (job_id,)).fetchall() if job else []
    if not job:
        raise ValueError(f"job {job_id} not found")
    j = db.job_dict(job)
    # the same job reposted with a new address: write only to the new one(s); sending would refuse the old address anyway
    applied = {a.strip().lower() for r in done for a in (r["to_addr"] or "").split(",") if a.strip()}
    fresh = [a for a in j["apply_emails"] if a.lower() not in applied]
    if applied and fresh:
        j["apply_emails"] = fresh
    prompt = (
        f"CANDIDATE PROFILE:\n{profile_mod.compact(prof)}\n\nSIGNATURE TO USE:\n{_signature(prof)}\n\n"
        f"JOB (extracted): {j['role']} at {j['company']} | {j['location']} | exp {j['exp_min']}-{j['exp_max']}"
        f" | skills: {', '.join(j['skills'])}\nSummary: {j['summary']}\nApply emails: {', '.join(j['apply_emails']) or 'none'}\n"
        f"Why it fits (scorer): {'; '.join(j['fit_reasons'])}\n\n"
        f"ORIGINAL POST (for names, tone, and instructions):\n{(raw['text'] if raw else '')[:3000]}"
    )
    out = ask_checked(SYSTEM, prompt, EMAIL_SCHEMA, model or settings.get("model_smart", "opus"), ["subject", "body"],
                      _sources(prof, raw["text"] if raw else "", json.dumps(j, default=str)))
    to = out.get("to", "").strip().lower()
    if to not in j["apply_emails"]:
        to = j["apply_emails"][0] if j["apply_emails"] else ""
    # posts like "send CV to hr@x.com, cc rahul@x.com" want every address: best one first, max 3 (editable in the UI)
    if to:
        to = ", ".join(([to] + [a for a in j["apply_emails"] if a != to])[:3])
    body = _clean_body(out["body"])
    subject = _fix_subject(out["subject"].strip(), j.get("summary") or "")
    with db.tx() as c:
        c.execute("UPDATE emails SET status='discarded' WHERE job_id=? AND status='draft' AND kind='application'", (job_id,))
        cur = c.execute(
            "INSERT INTO emails(job_id, kind, to_addr, subject, body, angle, status) VALUES(?,?,?,?,?,?, 'draft')",
            (job_id, "application", to, subject, body, out.get("angle", "other")))
        c.execute("UPDATE jobs SET status='drafted', updated_at=datetime('now') WHERE id=? AND status IN ('new','shortlisted')", (job_id,))
        eid = cur.lastrowid
    return {"email_id": eid, "to": to, "subject": subject, "body": body}


OUTREACH_SCHEMA = {
    "type": "object",
    "properties": {
        "poster_name": {"type": "string", "description": "Name of the person who wrote the post if they offer referrals/are hiring, else ''"},
        "connect_note": {"type": "string", "description": "LinkedIn connection-request note, max 280 characters"},
        "referral_dm": {"type": "string", "description": "LinkedIn message asking an employee (or the poster) for a referral, 60-100 words"},
        "cover_note": {"type": "string", "description": "Answer for 'Why are you a fit / additional info' boxes in application forms, 70-110 words"},
        "search_titles": {"type": "array", "items": {"type": "string"},
                          "description": "2-3 job titles of people at this company worth messaging, e.g. 'Software Engineer', 'Engineering Manager', 'Technical Recruiter'"},
    },
    "required": ["poster_name", "connect_note", "referral_dm", "cover_note", "search_titles"],
}

OUTREACH_SYSTEM = """You write referral outreach for a software engineer in India applying to a job that has an apply link (portal), not an email.
Referred candidates get shortlisted far more often than cold portal applicants, so this kit matters.
Rules for every text:
- Plain text, no emojis, no markdown, warm but direct. Use only facts from the candidate profile and the post. Never invent.
- Name the exact role (and job ID/link if the post has one).
- Pick the 1-2 proof points that best match THIS job (numbers copied exactly).
- connect_note: <= 280 characters (hard limit). Who you are + the role + one proof point + ask to connect.
- referral_dm: 60-100 words. If the post was written by a person offering referrals or hiring for their team, address them
  ("Hi <first name>, saw your post about ...") and follow any instructions they gave (form, comment, resume format).
  Otherwise write it for an engineer at the company ("Hi <first name>,"; keep the literal "<first name>" placeholder).
  Ask whether they'd be open to referring you, offer to send resume + a 2-line summary, make saying yes easy.
- cover_note: first person, for an application form's free-text box: why this role, 2 proof points, availability if in notes.
- BANNED: "I hope this message finds you well", "passionate", "esteemed", "kindly", "I came across", "dear sir/madam", "perfect fit"."""


def linkedin_people_search(company: str, title: str) -> str:
    from urllib.parse import quote
    return f"https://www.linkedin.com/search/results/people/?keywords={quote(f'{company} {title}'.strip())}"


def draft_outreach(job_id: int, model: str | None = None) -> dict:
    """Referral kit for a link-apply job: connection note, referral DM, form cover note, people-search links."""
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
        f"CANDIDATE PROFILE:\n{profile_mod.compact(prof)}\n\n"
        f"JOB: {j['role']} at {j['company']} | {j['location']} | exp {j['exp_min']}-{j['exp_max']}"
        f" | skills: {', '.join(j['skills'])}\nSummary: {j['summary']}\nApply link: {(j['apply_links'] or [''])[0]}\n"
        f"Why it fits: {'; '.join(j['fit_reasons'])}\n\nORIGINAL POST:\n{(raw['text'] if raw else '')[:3000]}"
    )
    out = ask_checked(OUTREACH_SYSTEM, prompt, OUTREACH_SCHEMA, model or settings.get("model_smart", "opus"),
                      ["connect_note", "referral_dm", "cover_note"],
                      _sources(prof, raw["text"] if raw else "", json.dumps(j, default=str)))
    note = " ".join(out["connect_note"].split())
    if len(note) > 300:  # LinkedIn rejects longer notes: cut at the last sentence that fits
        cut = note[:297]
        note = cut[: cut.rfind(". ") + 1] if ". " in cut else cut.rstrip() + "..."
    company = j.get("company") or ""
    titles = [t for t in out.get("search_titles", []) if t.strip()][:3] or ["Software Engineer", "Engineering Manager"]
    kit = {
        "poster_name": out.get("poster_name", "").strip(),
        "connect_note": note,
        "referral_dm": _clean_body(out["referral_dm"]),
        "cover_note": _clean_body(out["cover_note"]),
        "people": [{"title": t, "url": linkedin_people_search(company, t)} for t in titles] if company else [],
        "model": model or settings.get("model_smart", "opus"),
    }
    with db.tx() as c:
        c.execute("UPDATE jobs SET outreach=?, updated_at=datetime('now') WHERE id=?",
                  (json.dumps(kit, ensure_ascii=False), job_id))
    return kit


def shortlist_and_draft(log=print, draft: bool = True) -> dict:
    """Pick today's top N and draft emails for those that accept email."""
    settings = config.load_settings()
    n = int(settings.get("daily_top_n", 10))
    with db.tx() as c:
        # Today is a queue of at most N open jobs: top it up instead of stacking a fresh N on every run.
        # Untouched shortlisted jobs go back to the pool after 7 days, and a clearly better new job (+5 fit)
        # bumps the weakest untouched one, so the queue stays fresh without growing.
        c.execute("UPDATE jobs SET status='new' WHERE status='shortlisted' AND updated_at < datetime('now','-7 days')")
        pending = c.execute("SELECT COUNT(*) n FROM jobs WHERE status IN ('shortlisted','drafted')").fetchone()["n"]
        cands = c.execute(
            "SELECT id, apply_method, fit_score FROM jobs WHERE status='new' AND fit_score IS NOT NULL AND fit_score >= 55"
            " ORDER BY fit_score DESC, seen_count DESC, id DESC LIMIT ?", (n,)).fetchall()
        free = max(0, n - pending)
        top, rest = list(cands[:free]), list(cands[free:])
        weakest = c.execute("SELECT id, fit_score FROM jobs WHERE status='shortlisted' ORDER BY fit_score ASC, id ASC").fetchall()
        for cand in rest:
            if not weakest or cand["fit_score"] < weakest[0]["fit_score"] + 5:
                break
            c.execute("UPDATE jobs SET status='new' WHERE id=?", (weakest.pop(0)["id"],))
            top.append(cand)
        for r in top:
            c.execute("UPDATE jobs SET status='shortlisted', updated_at=datetime('now') WHERE id=?", (r["id"],))
    to_draft = [r["id"] for r in top if r["apply_method"] in ("email", "both")]
    to_kit = [r["id"] for r in top if r["apply_method"] not in ("email", "both")]
    if llm.free_mode():
        # free APIs: tight per-minute limits and a 5-minute cloud run. Pre-write only the 3 best emails;
        # everything else (more emails, all referral kits) is written when you click it in the dashboard.
        to_draft, to_kit = to_draft[:3], []
    log(f"[draft] shortlisted {len(top)}; drafting {len(to_draft) if draft else 0} emails and"
        f" {len(to_kit) if draft else 0} referral kits ({settings.get('model_smart')})")
    if not draft or not top:
        return {"shortlisted": len(top), "drafted": 0, "referral_kits": 0}
    res = llm.map_parallel(draft_for_job, to_draft, workers=3) if to_draft else []
    kits = llm.map_parallel(draft_outreach, to_kit, workers=3) if to_kit else []
    for r in list(res) + list(kits):
        if isinstance(r, Exception):
            log(f"[draft] failed: {r}")
    return {"shortlisted": len(top), "drafted": sum(1 for r in res if not isinstance(r, Exception)),
            "referral_kits": sum(1 for r in kits if not isinstance(r, Exception))}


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
    # one follow-up per JOB (a job applied to at two addresses must not get two): keep the latest sent email
    latest: dict[int, object] = {}
    for e in due:
        prev = latest.get(e["job_id"])
        if prev is None or (e["sent_at"] or "", e["id"]) > (prev["sent_at"] or "", prev["id"]):
            latest[e["job_id"]] = e
    made = 0
    for e in latest.values():
        try:
            out = ask_checked(
                FOLLOWUP_SYSTEM,
                f"CANDIDATE:\n{profile_mod.compact(prof) if prof else ''}\n\nORIGINAL EMAIL (subject: {e['subject']}):\n{e['body']}",
                FOLLOWUP_SCHEMA, settings.get("model_fast", "haiku"), ["body"],
                _sources(prof, e["subject"] or "", e["body"] or "") if prof else (e["body"] or ""))
        except Exception as ex:  # noqa: BLE001
            log(f"[followup] failed for job {e['job_id']}: {ex}")
            continue
        subj = e["subject"] if e["subject"].lower().startswith("re:") else f"Re: {e['subject']}"
        with db.tx() as c:
            n_prior = c.execute("SELECT COUNT(*) n FROM emails WHERE job_id=? AND kind='followup' AND status IN ('draft','sent')",
                                (e["job_id"],)).fetchone()["n"]
            if n_prior >= maxf:  # re-check: a concurrent run may have drafted one meanwhile
                continue
            c.execute("INSERT INTO emails(job_id, kind, to_addr, subject, body, angle, status, message_id) VALUES(?,?,?,?,?,?,'draft',?)",
                      (e["job_id"], "followup", e["to_addr"], subj, _followup_body(out["body"], prof), e["angle"], e["message_id"]))
        made += 1
    log(f"[followup] {made} follow-up drafts ready")
    return {"followups": made}
