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
# Course / training / webinar ads reuse every job keyword ("full stack developer batch, placement assistance").
AD_WORDS = re.compile(
    r"(?i)\b(enrol+(?:ment)?|course fees?|certification course|bootcamp|masterclass|webinar|"
    r"live classes|placement (?:assistance|guarantee|support)|100% placement|job guarantee|"
    r"pay after placement|limited seats|discount|coupon|% off|emi)\b"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
# Telegram/Instagram handles like "@techjobs_india" (an email's "@" is preceded by a word char)
HANDLE_RE = re.compile(r"(?<![\w.%+-])@\w+")
# Footer lines that differ between groups forwarding the same post
PROMO_LINE_RE = re.compile(
    r"(?i)^.*\b(join|follow|share|subscribe)\b.*(\b(telegram|whatsapp|channel|group|instagram|youtube)\b"
    r"|(?<![\w.%+-])@\w+|t\.me/|chat\.whatsapp\.com).*$"
)


def job_signal(text: str) -> int:
    """Number of distinct job-ish keywords in the text."""
    return len({m.group(0).lower()[:6] for m in JOB_WORDS.finditer(text or "")})


def looks_like_job(text: str) -> bool:
    if not text or len(text.strip()) < 40:
        return False
    sig = job_signal(text)
    has_email = bool(find_emails(text))
    has_contact = has_email or bool(URL_RE.search(text))
    # A course/training ad needs a real apply email to survive; links alone are usually the sales page.
    if len({m.group(0).lower() for m in AD_WORDS.finditer(text)}) >= 2 and not has_email:
        return False
    return sig >= 3 or (sig >= 2 and has_contact)


def normalize(text: str) -> str:
    t = (text or "").lower()
    lines = [ln for ln in t.splitlines() if ln.strip()]
    if len(lines) > 1:  # never blank out a one-line post ("hiring java dev, share cv on whatsapp")
        kept = [ln for ln in lines if not (len(ln) <= 120 and PROMO_LINE_RE.match(ln))]
        t = "\n".join(kept or lines)
    t = URL_RE.sub(" ", t)
    t = HANDLE_RE.sub(" ", t)
    # keep letters of every script (Hindi posts must not all collapse to ""), drop emoji/punctuation
    t = re.sub(r"[^\w@.]+|_", " ", t)
    # dots only matter inside emails/domains/versions ("hr@x.co.in", "node.js"), not as punctuation
    t = re.sub(r"(?<!\w)\.+|\.+(?!\w)", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def content_hash(text: str) -> str:
    """Hash of normalized text; the same post forwarded to 5 groups collapses to one."""
    return hashlib.sha1(normalize(text)[:1500].encode()).hexdigest()


_BAD_EMAIL_PARTS = ("example.com", "sentry", "noreply", "no-reply", "no_reply", "donotreply",
                    "do-not-reply", "do_not_reply", "mailer-daemon", "postmaster@")
_FILE_TLDS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "heic", "pdf", "doc", "docx", "mp4", "js", "css"}


def find_emails(text: str) -> list[str]:
    out = []
    for e in EMAIL_RE.findall(text or ""):
        e = e.strip(".").lower()
        tld = e.rsplit(".", 1)[-1]
        if tld in _FILE_TLDS or any(b in e for b in _BAD_EMAIL_PARTS):
            continue  # "logo@2x.png", "noreply@...": not an inbox a human reads
        if e not in out:
            out.append(e)
    return out


def find_urls(text: str) -> list[str]:
    out = []
    for u in URL_RE.findall(text or ""):
        u = u.rstrip(".,;:!*")
        if u not in out:
            out.append(u)
    return out
