#!/usr/bin/env python3
"""Claude Code's status line, as the platform installs it: keep the usage windows, then show
the person's own status line.

Claude Code hands its status line command a JSON object on stdin, after every answer and
whenever a window resets. That object is the one official place of the five-hour and seven-day
windows (`rate_limits.five_hour`, `rate_limits.seven_day`: `used_percentage`, `resets_at` in
epoch seconds), and Claude Code puts it there only for a Pro or Max subscription; with an API
key it is absent. This command keeps what it saw in
`~/.agent-platform/usage/claude/statusline.json` (the windows, the thread and the time; never a
path, a prompt or an answer), which the synchronization client sends (sync_usage.py). Absent
windows are kept as absent, so the platform shows "no data" for them and never zero.

The person's own status line keeps working. The installer (adapters/claude/install.py) moves
it to `~/.claude/agent-platform/statusline-wrapped.json` when it puts this command in its
place; this command runs it with the same input and prints what it printed. Without one it
prints nothing, which is what Claude Code shows without a status line. Whatever happens here,
the person's line is shown and the exit code is 0.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MAX_OBSERVATIONS = 50
WRAPPED_TIMEOUT_SECONDS = 30
WINDOWS = ("five_hour", "seven_day", "seven_day_opus")


def utf8_streams() -> None:
    """Read and say everything in UTF-8, whatever the code page of this computer.

    Whoever starts this file reads what it prints as UTF-8. An interpreter decides otherwise:
    on Windows its streams are in the code page of the system, and started with `-E` it ignores
    PYTHONUTF8 and PYTHONIOENCODING, so every sentence that is not ASCII arrives as other
    letters. Every file that is started carries this function word for word: the files are
    delivered in separate sets that do not import each other
    (tests/test_client_output_encoding.py)."""
    for stream, errors in ((sys.stdin, "replace"), (sys.stdout, "replace"), (sys.stderr, "backslashreplace")):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors=errors)


def snapshot_path(home: Path) -> Path:
    return home / ".agent-platform" / "usage" / "claude" / "statusline.json"


def wrapped_path(home: Path) -> Path:
    return home / ".claude" / "agent-platform" / "statusline-wrapped.json"


def windows(event: dict[str, Any]) -> dict[str, dict[str, float]] | None:
    """The usage windows Claude Code showed, or None when it showed none (an API key)."""
    limits = event.get("rate_limits")
    if not isinstance(limits, dict):
        return None
    found = {}
    for name in WINDOWS:
        window = limits.get(name)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percentage")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        resets = window.get("resets_at")
        found[name] = {"usedPercent": float(used),
                       "resetsAt": resets if isinstance(resets, (int, float)) and not isinstance(resets, bool) else None}
    return found or None


def keep(home: Path, event: dict[str, Any], now: float) -> None:
    """Add what this event showed to the observations, when it differs from the last one."""
    thread = event.get("session_id")
    if not isinstance(thread, str) or not thread or len(thread) > 200:
        return
    seen = windows(event)
    path = snapshot_path(home)
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    observations = current.get("observations") if isinstance(current, dict) else None
    observations = observations if isinstance(observations, list) else []
    last = observations[-1] if observations and isinstance(observations[-1], dict) else {}
    version = event.get("version") if isinstance(event.get("version"), str) else None
    if seen is None:
        record = {"version": 1, "observations": observations, "lastEventAt": now, "claudeVersion": version,
                  "rateLimits": "absent"}
        if current.get("rateLimits") == "absent" and now - float(current.get("lastEventAt") or 0) < 60:
            return
    else:
        if last.get("rateLimits") != seen:
            observations = [*observations, {
                "observedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "thread": thread,
                "rateLimits": seen}][-MAX_OBSERVATIONS:]
        elif current.get("rateLimits") == "present" and now - float(current.get("lastEventAt") or 0) < 60:
            return
        record = {"version": 1, "observations": observations, "lastEventAt": now, "claudeVersion": version,
                  "rateLimits": "present"}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staged.write_text(json.dumps(record), encoding="utf-8")
    staged.replace(path)


def wrapped_command(home: Path) -> str | None:
    try:
        value = json.loads(wrapped_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    line = value.get("statusLine") if isinstance(value, dict) else None
    command = line.get("command") if isinstance(line, dict) else None
    return command if isinstance(command, str) and command.strip() else None


def shell(command: str) -> list[str]:
    """The person's command as Claude Code runs a status line: a POSIX shell; on Windows Git
    Bash where it is installed, otherwise PowerShell."""
    if os.name != "nt":
        return [os.environ.get("SHELL") or "/bin/sh", "-c", command]
    bash = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH") or shutil.which("bash")
    if bash:
        return [bash, "-c", command]
    # By its full path: a name looked up on PATH may be anything on a Windows computer.
    system = os.environ.get("SystemRoot") or "C:\\Windows"
    return [os.path.join(system, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"), "-NoProfile",
            "-Command", command]


def run_wrapped(command: str, data: bytes) -> bytes:
    try:
        completed = subprocess.run(shell(command), input=data, capture_output=True,
                                   timeout=WRAPPED_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return b""
    # Claude Code shows nothing for a status line that failed; neither does this one.
    return completed.stdout if completed.returncode == 0 else b""


def main() -> int:
    utf8_streams()
    data = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode("utf-8")
    home = Path.home()
    try:
        event = json.loads(data.decode("utf-8", errors="replace").lstrip("﻿") or "{}")
        if isinstance(event, dict):
            keep(home, event, time.time())
    except Exception:  # noqa: BLE001 - the person's status line is shown whatever happened here
        pass
    command = wrapped_command(home)
    if command:
        output = run_wrapped(command, data)
        sys.stdout.flush()
        sys.stdout.buffer.write(output)
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
