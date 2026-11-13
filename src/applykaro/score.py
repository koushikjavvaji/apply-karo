"""Stage 3: fit score 0-100 per job = LLM judgment of fit + deterministic adjustments."""
from __future__ import annotations

from datetime import datetime, timezone

from . import config, db, llm, profile as profile_mod

BATCH = 15

SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "fit": {"type": "integer", "minimum": 0, "maximum": 100,
                            "description": "How likely this candidate gets an interview if they apply well"},
                    "reasons": {"type": "array", "items": {"type": "string"}, "description": "2-3 short reasons, strongest first"},
                    "red_flags": {"type": "array", "items": {"type": "string"},
                                  "description": "e.g. 'needs 5+ yrs', 'unpaid', 'sales role', 'suspicious: fee'"},
                },
                "required": ["id", "fit", "reasons", "red_flags"],
            },
        }
    },
    "required": ["scores"],
}

SYSTEM = """You are a sharp tech recruiter in India scoring job fit for ONE candidate.
Score each job 0-100 for the chance this candidate gets shortlisted:
 90+ near-perfect (role, stack, seniority, domain all match)
 70-89 strong (minor gaps)
 50-69 plausible stretch
 <50 weak (wrong function, far too senior, unrelated stack)
Be strict about seniority: a 1-yr engineer for a '5+ yrs' role is <40. Non-engineering roles (sales, BPO, HR, support) are <15.
Reasons must reference specifics from the candidate's profile (skills, domains, proof points)."""


def _job_line(j: dict) -> str:
    exp = f"{j['exp_min'] if j['exp_min'] is not None else '?'}-{j['exp_max'] if j['exp_max'] is not None else '?'} yrs"
    return (f"[id={j['id']}] {j['role']} @ {j['company'] or '?'} | {j['location'] or '?'} ({j['work_mode']}) | {exp}"
            f" | skills: {', '.join(db.pj(j['skills']))[:200]} | {j['summary'][:300]}")


def adjust(base: int, j: dict, settings: dict, prof: dict) -> tuple[int, list[str]]:
    notes = []
    s = base
    yrs = float(prof.get("total_experience_years") or 0)
    if j.get("exp_min") is not None and j["exp_min"] > max(yrs + 1.5, settings.get("max_experience_years", 3)):
        s -= 15
        notes.append(f"asks {j['exp_min']:g}+ yrs")
    loc = (j.get("location") or "").lower()
    prefs = [p.lower() for p in settings.get("preferred_locations", [])]
    if loc and prefs and (j.get("work_mode") == "remote" or any(p in loc for p in prefs)):
        s += 3
    if j.get("apply_method") in ("email", "both"):
        s += 4  # direct-to-recruiter mail: far less competition than a portal
        notes.append("direct email to recruiter")
    if (j.get("seen_count") or 1) >= 3:
        s += 2
    try:
        posted = datetime.fromisoformat((j.get("posted_at") or "").replace("Z", "+00:00"))
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - posted).days
        if age_days > 10:
            s -= 10
            notes.append(f"posted {age_days}d ago")
        elif age_days <= 1:
            s += 2
    except ValueError:
        pass
    if j.get("apply_method") == "unknown":
        s -= 20
        notes.append("no way to apply found")
    return max(0, min(100, s)), notes


def score_pending(log=print) -> dict:
    settings = config.load_settings()
    prof = profile_mod.load_profile()
    if not prof:
        log("[score] no profile yet (add resume.pdf) - skipping scoring")
        return {"scored": 0}
    with db.tx() as c:
        jobs = [dict(r) for r in c.execute("SELECT * FROM jobs WHERE fit_score IS NULL ORDER BY id DESC LIMIT 400").fetchall()]
    if not jobs:
        return {"scored": 0}
    batches = [jobs[i:i + BATCH] for i in range(0, len(jobs), BATCH)]
    log(f"[score] {len(jobs)} jobs in {len(batches)} batches")
    pc = profile_mod.compact(prof)
    prefs = (f"Candidate preferences: roles={', '.join(settings['target_roles'][:12])}; "
             f"locations={', '.join(settings['preferred_locations'])}")

    def run(batch):
        prompt = f"CANDIDATE:\n{pc}\n{prefs}\n\nJOBS:\n" + "\n".join(_job_line(j) for j in batch)
        return llm.ask_json(SYSTEM, prompt, SCHEMA, model=settings.get("model_fast", "haiku"))

    results = llm.map_parallel(run, batches, workers=4)
    n = 0
    with db.tx() as c:
        for batch, res in zip(batches, results):
            if isinstance(res, Exception):
                log(f"[score] batch failed: {res}")
                continue
            by_id = {r["id"]: r for r in res.get("scores", [])}
            for j in batch:
                r = by_id.get(j["id"])
                if not r:
                    continue
                final, notes = adjust(int(r["fit"]), j, settings, prof)
                flags = list(dict.fromkeys(r.get("red_flags", []) + [x for x in notes if x != "direct email to recruiter"]))
                reasons = r.get("reasons", []) + (["direct email to recruiter"] if "direct email to recruiter" in notes else [])
                c.execute("UPDATE jobs SET fit_score=?, fit_reasons=?, red_flags=?, updated_at=datetime('now') WHERE id=?",
                          (final, db.jl(reasons), db.jl(flags), j["id"]))
                n += 1
    log(f"[score] scored {n}")
    return {"scored": n}
