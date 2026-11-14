"""Turns resume.pdf into a structured profile used for scoring and drafting. Cached by file hash."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

from . import config, db, llm

PROFILE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "email": {"type": "string"},
        "phone": {"type": "string"},
        "linkedin": {"type": "string"},
        "github": {"type": "string"},
        "portfolio": {"type": "string"},
        "location": {"type": "string"},
        "headline": {"type": "string", "description": "One line, e.g. 'Backend engineer, 1.5 yrs, fintech payouts'"},
        "total_experience_years": {"type": "number"},
        "current_role": {"type": "string"},
        "current_company": {"type": "string"},
        "education": {"type": "string"},
        "graduation_year": {"type": "integer"},
        "core_skills": {"type": "array", "items": {"type": "string"}},
        "domains": {"type": "array", "items": {"type": "string"}, "description": "e.g. fintech, payments, GenAI"},
        "proof_points": {
            "type": "array",
            "description": "4-8 concrete, quantified achievements, each reusable as one email sentence",
            "items": {
                "type": "object",
                "properties": {
                    "point": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"},
                             "description": "lowercase topics this proves: backend, payments, ai, scale, java..."},
                },
                "required": ["point", "tags"],
            },
        },
    },
    "required": ["name", "headline", "total_experience_years", "core_skills", "domains", "proof_points"],
}


def resume_path() -> Path | None:
    if config.CLOUD:
        return _cloud_resume_path()
    s = config.load_settings()
    p = config.ROOT / s.get("resume_file", "resume.pdf")
    if p.exists():
        return p
    cands = sorted(config.ROOT.glob("*.pdf"), key=lambda x: x.stat().st_mtime, reverse=True)
    for c in cands:
        if "resume" in c.name.lower() or "cv" in c.name.lower():
            return c
    return cands[0] if cands else None


_cloud_resume: dict = {}


def _cloud_resume_path() -> Path | None:
    """Cloud: the resume lives in the database; materialise it in /tmp (re-fetched when it changes)."""
    stamp = db.file_updated_at("resume.pdf")
    if not stamp:
        return None
    p = config.ROOT / "resume.pdf"
    if _cloud_resume.get("stamp") != stamp or not p.exists():
        data = config.store_get("resume.pdf")
        if not data:
            return None
        p.write_bytes(data)
        _cloud_resume["stamp"] = stamp
    return p


def save_resume(data: bytes) -> Path:
    """Store an uploaded resume (local: project folder; cloud: database)."""
    name = Path(config.load_settings().get("resume_file") or "resume.pdf").name
    if config.CLOUD or not name.lower().endswith(".pdf"):
        name = "resume.pdf"
    config.store_put(name, data)
    return resume_path()


def resume_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    text = "\n".join((pg.extract_text() or "") for pg in reader.pages)
    # include hyperlink targets (LinkedIn/GitHub are often hidden behind icons)
    links = []
    for pg in reader.pages:
        for a in pg.get("/Annots") or []:
            try:
                uri = a.get_object().get("/A", {}).get("/URI")
                if uri and uri not in links:
                    links.append(str(uri))
            except Exception:
                pass
    if links:
        text += "\n\nLinks in resume: " + " ".join(links)
    return text.strip()


def load_profile() -> dict | None:
    raw = config.store_get("data/profile.json")
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def save_profile(prof: dict) -> None:
    config.store_put("data/profile.json", json.dumps(prof, indent=2, ensure_ascii=False).encode("utf-8"))


def build_profile(force: bool = False) -> dict | None:
    path = resume_path()
    existing = load_profile()
    if not path:
        return existing
    digest = hashlib.sha1(path.read_bytes()).hexdigest()
    if existing and existing.get("_resume_sha1") == digest and not force:
        return existing
    text = resume_text(path)
    if len(text) < 100:
        raise RuntimeError(f"Could not read text from {path.name} (scanned image PDF?). Export a text PDF.")
    prof = llm.ask_json(
        system=("You turn a resume into a precise structured profile. Never invent facts. "
                "Proof points must be specific and keep the numbers from the resume exactly. "
                "total_experience_years = full-time work experience up to today (roles marked 'Present' run until today), "
                "rounded to 0.5; internships do not count unless they are the only experience. "
                "Copy phone, LinkedIn and GitHub exactly as written (they go into email signatures)."),
        prompt=f"TODAY: {date.today().isoformat()}\n\nRESUME:\n{text[:20000]}",
        schema=PROFILE_SCHEMA,
        model=config.load_settings().get("model_smart", "opus"),
    )
    if existing and existing.get("_manual_notes"):
        prof["_manual_notes"] = existing["_manual_notes"]
    prof["_resume_sha1"] = digest
    prof["_resume_file"] = path.name
    prof["_resume_text"] = text[:20000]
    save_profile(prof)
    return prof


def summary(p: dict | None) -> str:
    if not p:
        return "No profile yet. Put resume.pdf in the project folder."
    pts = "\n".join(f"  - {x['point']}" for x in p.get("proof_points", []))
    return (f"{p.get('name')} | {p.get('headline')}\n"
            f"Experience: {p.get('total_experience_years')} yrs | Skills: {', '.join(p.get('core_skills', [])[:15])}\n"
            f"Domains: {', '.join(p.get('domains', []))}\nProof points:\n{pts}")


def compact(p: dict) -> str:
    """Short profile text for prompts (keeps token use low)."""
    lines = [
        f"Name: {p.get('name')}",
        f"Headline: {p.get('headline')}",
        f"Experience: {p.get('total_experience_years')} years; current: {p.get('current_role', '')} at {p.get('current_company', '')}",
        f"Education: {p.get('education', '')} ({p.get('graduation_year', '')})",
        f"Location: {p.get('location', '')}",
        f"Skills: {', '.join(p.get('core_skills', []))}",
        f"Domains: {', '.join(p.get('domains', []))}",
        "Proof points:",
    ] + [f"- {x['point']} [tags: {', '.join(x.get('tags', []))}]" for x in p.get("proof_points", [])]
    if p.get("_manual_notes"):
        lines.append(f"Extra notes from candidate: {p['_manual_notes']}")
    return "\n".join(lines)
