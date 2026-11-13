"""macOS launchd job: runs `applykaro run` daily at 21:15 (and on wake if the Mac was asleep)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from . import config

LABEL = "com.applykaro.daily"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def install(hour: int = 21, minute: int = 15) -> None:
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    claude_dir = str(Path(shutil.which("claude") or "/usr/local/bin/claude").parent)
    path = ":".join(dict.fromkeys([claude_dir, str(Path(uv).parent), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]))
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>{uv}</string><string>run</string><string>--project</string><string>{config.ROOT}</string>
    <string>applykaro</string><string>run</string>
  </array>
  <key>WorkingDirectory</key><string>{config.ROOT}</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>{path}</string>
    <key>HOME</key><string>{Path.home()}</string>
  </dict>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>{hour}</integer><key>Minute</key><integer>{minute}</integer>
  </dict>
  <key>StandardOutPath</key><string>{config.LOGS / 'daily.log'}</string>
  <key>StandardErrorPath</key><string>{config.LOGS / 'daily.err.log'}</string>
</dict></plist>
"""
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["launchctl", "unload", str(PLIST)], capture_output=True)
    PLIST.write_text(plist)
    r = subprocess.run(["launchctl", "load", str(PLIST)], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"launchctl load failed: {r.stderr}")
    print(f"Scheduled daily at {hour:02d}:{minute:02d}. Logs: {config.LOGS / 'daily.log'}")


def uninstall() -> None:
    if PLIST.exists():
        subprocess.run(["launchctl", "unload", str(PLIST)], capture_output=True)
        PLIST.unlink()
        print("Daily schedule removed.")
    else:
        print("No schedule installed.")


def installed() -> bool:
    return PLIST.exists()
