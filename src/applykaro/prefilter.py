"""Cheap, zero-cost filters that run before any LLM call."""
from __future__ import annotations

import hashlib
import re

JOB_WORDS = re.compile(
    r"\b(hiring|we'?re hiring|job|opening|openings|vacanc|role|position|apply|"
    r"recruit|walk-?in|fresher|freshers|batch|experience|exp\b|yrs|years|ctc|lpa|"
    r"stipend|intern|internship|engineer|developer|sde|backend|frontend|full ?stack|"
    r"location|jd\b|job description|resume|cv\b|referral|off ?campus|drive)\w*",
    re.I,
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")


def job_signal(text: str) -> int:
    """Number of distinct job-ish keywords in the text."""
    return len({m.group(0).lower()[:6] for m in JOB_WORDS.finditer(text or "")})


def looks_like_job(text: str) -> bool:
    if not text or len(text) < 40:
        return False
    sig = job_signal(text)
    has_contact = bool(EMAIL_RE.search(text) or URL_RE.search(text))
    return sig >= 3 or (sig >= 2 and has_contact)


def normalize(text: str) -> str:
    t = (text or "").lower()
    t = URL_RE.sub(" ", t)
    t = re.sub(r"[^a-z0-9@. ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def content_hash(text: str) -> str:
    """Hash of normalized text; the same post forwarded to 5 groups collapses to one."""
    return hashlib.sha1(normalize(text)[:1500].encode()).hexdigest()


def find_emails(text: str) -> list[str]:
    bad = (".png", ".jpg", ".jpeg", ".gif", ".webp", "example.com", "sentry", "noreply", "no-reply")
    out = []
    for e in EMAIL_RE.findall(text or ""):
        e = e.strip(".").lower()
        if not any(b in e for b in bad) and e not in out:
            out.append(e)
    return out


def find_urls(text: str) -> list[str]:
    out = []
    for u in URL_RE.findall(text or ""):
        u = u.rstrip(".,;")
        if u not in out:
            out.append(u)
    return out
