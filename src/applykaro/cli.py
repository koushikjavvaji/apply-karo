"""Command line entry point: `uv run applykaro <command>`."""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="applykaro", description="Apply Karo: a job closer, not a job finder.")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("telegram-login", help="One-time Telegram login + auto-detect job groups")
    sub.add_parser("gmail-setup", help="Store your Gmail address + app password in .env and test it")
    run = sub.add_parser("run", help="Run the daily pipeline now (collect, extract, score, draft)")
    run.add_argument("--no-draft", action="store_true", help="Skip drafting emails")
    run.add_argument("--sources", default="", help="Comma list: telegram,gmail,whatsapp (default: all configured)")
    sub.add_parser("profile", help="(Re)build your profile from resume.pdf")
    sub.add_parser("check-replies", help="Check Gmail for replies + mark follow-ups due")
    serve = sub.add_parser("serve", help="Start the dashboard")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--open", action="store_true")
    sub.add_parser("install-schedule", help="Run daily at 21:15 automatically (macOS launchd)")
    sub.add_parser("uninstall-schedule", help="Remove the daily schedule")
    sub.add_parser("doctor", help="Check what is configured and working")
    args = p.parse_args(argv)

    if args.cmd == "telegram-login":
        from .sources import telegram
        telegram.login()
    elif args.cmd == "gmail-setup":
        from . import mailer
        mailer.setup_interactive()
    elif args.cmd == "run":
        from . import pipeline
        srcs = [s.strip() for s in args.sources.split(",") if s.strip()] or None
        pipeline.run_daily(sources=srcs, draft=not args.no_draft)
    elif args.cmd == "profile":
        from . import profile
        prof = profile.build_profile(force=True)
        print(profile.summary(prof))
    elif args.cmd == "check-replies":
        from . import mailer
        print(mailer.check_replies())
    elif args.cmd == "serve":
        from .web import serve
        serve(port=args.port, open_browser=args.open)
    elif args.cmd == "install-schedule":
        from . import schedule
        schedule.install()
    elif args.cmd == "uninstall-schedule":
        from . import schedule
        schedule.uninstall()
    elif args.cmd == "doctor":
        from . import doctor
        doctor.run()
    else:
        p.print_help()
        sys.exit(1)
