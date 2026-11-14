"""`applykaro doctor`: shows what's configured and what's missing."""
from __future__ import annotations

from . import config, db, llm, mailer, profile as profile_mod, schedule


def checks() -> list[tuple[str, bool, str]]:
    s = config.load_settings()
    out = []
    rp = profile_mod.resume_path()
    out.append(("Resume", bool(rp), rp.name if rp else "put resume.pdf in the project folder"))
    prof = profile_mod.load_profile()
    out.append(("Profile", bool(prof), prof.get("headline", "") if prof else "built automatically on next run"))
    try:
        b = llm.backend()
        if b == "cli":
            llm._claude_bin()
        elif b == "gateway" and not llm._gateway_key() and not config.CLOUD:
            raise RuntimeError("AI_GATEWAY_API_KEY missing")
        out.append(("Claude", True, f"backend={b} fast={s['model_fast']} smart={s['model_smart']}"))
    except Exception as e:  # noqa: BLE001
        out.append(("Claude", False, str(e)))
    from .sources import telegram
    tg = telegram.configured()
    out.append(("Telegram", tg, f"{len(s.get('telegram_chats', []))} chats watched" if tg else "run: uv run applykaro telegram-login"))
    out.append(("Gmail", mailer.configured(), config.env("GMAIL_ADDRESS") or "run: uv run applykaro gmail-setup"))
    if config.CLOUD:
        out.append(("WhatsApp exports", True, "upload them under Add posts"))
        out.append(("Daily schedule", bool(config.env("CRON_SECRET")), "Vercel Cron, 21:15 IST" if config.env("CRON_SECRET") else "CRON_SECRET not set"))
    else:
        wa = list(config.WHATSAPP_DIR.glob("*.txt")) + list(config.WHATSAPP_DIR.glob("*.zip"))
        out.append(("WhatsApp exports", True, f"{len(wa)} files in inbox/whatsapp/"))
        out.append(("Daily schedule", schedule.installed(), "21:15 daily" if schedule.installed() else "run: uv run applykaro install-schedule"))
    with db.tx() as c:
        n = c.execute("SELECT COUNT(*) n FROM jobs").fetchone()["n"]
    out.append(("Jobs in DB", True, str(n)))
    return out


def run(live: bool = False) -> None:
    for name, ok, detail in checks():
        print(f"  {'✅' if ok else '⚠️ '} {name:<17} {detail}")
    if mailer.configured():
        print("  " + mailer.test_connection()[1])
