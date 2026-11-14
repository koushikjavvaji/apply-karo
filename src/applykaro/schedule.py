"""macOS launchd job: runs `applykaro run` daily at 21:15 (and on wake if the Mac was asleep at that time)."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path

from . import config

LABEL = "com.applykaro.daily"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
DASH_LABEL = "com.applykaro.dashboard"
DASH_PLIST = Path.home() / "Library/LaunchAgents" / f"{DASH_LABEL}.plist"
PROJECT = Path(__file__).resolve().parents[2]  # the uv project (pyproject.toml lives here)


def _find(name: str, extra: list[str]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for cand in extra:
        p = Path(os.path.expanduser(cand))
        if p.exists():
            return str(p)
    return None


def build_plist(hour: int = 21, minute: int = 15, dashboard: bool = False) -> tuple[bytes, list[str]]:
    """Return (plist bytes, warnings). launchd starts jobs with a bare PATH, so we bake in where uv and claude live."""
    warnings = []
    uv = _find("uv", ["~/.local/bin/uv", "~/.cargo/bin/uv", "/opt/homebrew/bin/uv", "/usr/local/bin/uv"])
    if not uv:
        uv = str(Path.home() / ".local/bin/uv")
        warnings.append(f"`uv` not found in PATH; assuming {uv}")
    claude = _find("claude", ["~/.local/bin/claude", "~/.claude/local/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"])
    if not claude and not config.env("ANTHROPIC_API_KEY"):
        warnings.append("`claude` CLI not found and no ANTHROPIC_API_KEY: scheduled runs will collect posts but cannot extract/score")
    dirs = [str(Path(uv).parent)]
    if claude:
        dirs.append(str(Path(claude).parent))
    dirs += [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    path = ":".join(dict.fromkeys(dirs))
    plist = {
        "Label": DASH_LABEL if dashboard else LABEL,
        "ProgramArguments": [uv, "run", "--project", str(PROJECT), "applykaro", "serve" if dashboard else "run"],
        "WorkingDirectory": str(config.ROOT),
        "EnvironmentVariables": {
            "PATH": path,
            "HOME": str(Path.home()),
            "APPLYKARO_HOME": str(config.ROOT),
            # launchd gives no locale: without these, printing a non-ASCII job post can crash the run
            "LANG": "en_US.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
        },
        "StartCalendarInterval": {"Hour": int(hour), "Minute": int(minute)},
        "StandardOutPath": str(config.LOGS / "daily.log"),
        "StandardErrorPath": str(config.LOGS / "daily.err.log"),
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }
    if dashboard:  # always-on local dashboard: starts at login, restarts if it crashes (so the 📥 bookmark always works)
        del plist["StartCalendarInterval"], plist["LowPriorityIO"]
        plist.update({"RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30,
                      "ProcessType": "Interactive",
                      "StandardOutPath": str(config.LOGS / "dashboard.log"),
                      "StandardErrorPath": str(config.LOGS / "dashboard.err.log")})
    return plistlib.dumps(plist), warnings


def install(hour: int = 21, minute: int = 15, plist_path: Path | None = None, load: bool = True,
            with_dashboard: bool = False) -> Path:
    """Write the plist (default ~/Library/LaunchAgents) and load it. plist_path/load=False are for dry runs."""
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise SystemExit("time must be HH:MM (24h)")
    data, warnings = build_plist(hour, minute)
    for w in warnings:
        print(f"  warning: {w}")
    target = plist_path or PLIST
    target.parent.mkdir(parents=True, exist_ok=True)
    if load:
        subprocess.run(["launchctl", "unload", str(target)], capture_output=True)
    target.write_bytes(data)
    if not load:
        print(f"Wrote {target} (not loaded)")
        return target
    r = subprocess.run(["launchctl", "load", "-w", str(target)], capture_output=True, text=True)
    if r.returncode != 0 or any(w in (r.stderr or "").lower() for w in ("error", "failed")):
        raise SystemExit(f"launchctl load failed: {r.stderr.strip() or r.returncode}")
    print(f"Scheduled daily at {hour:02d}:{minute:02d} (runs on wake if the Mac was asleep).")
    print(f"Logs: {config.LOGS / 'daily.log'}   Remove: uv run applykaro uninstall-schedule")
    if plist_path is None and with_dashboard:
        install_dashboard()
    return target


def install_dashboard() -> None:
    """Keep the dashboard running in the background (http://127.0.0.1:8765), started at login."""
    data, _ = build_plist(dashboard=True)
    subprocess.run(["launchctl", "unload", str(DASH_PLIST)], capture_output=True)
    DASH_PLIST.write_bytes(data)
    r = subprocess.run(["launchctl", "load", "-w", str(DASH_PLIST)], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  warning: dashboard agent not loaded: {r.stderr.strip()}")
    else:
        print("Dashboard always on at http://127.0.0.1:8765 (starts at login). Open it anytime: uv run applykaro serve --open")


def uninstall() -> None:
    for plist, what in ((PLIST, "Daily schedule"), (DASH_PLIST, "Always-on dashboard")):
        if plist.exists():
            subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
            plist.unlink()
            print(f"{what} removed.")


def installed() -> bool:
    return PLIST.exists()
