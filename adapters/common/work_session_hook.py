#!/usr/bin/env python3
"""Tell Artificial Memory that this AI app thread is alive.

Run by the app's own hooks (Claude Code, Codex, Cursor, ZCode). It reports the thread's start, a heartbeat when the
person sends a prompt or the app finishes a turn, and the end. It sends the repository's remote
address, branch and commit, and the thread's title as the app shows it (2026-10-28,
work-152282fd): the name a person gave a Claude Code thread (the last `custom-title` line of its
transcript, read from the file's tail only) or Codex's thread name (`session_index.jsonl`).
Nothing else of the conversation is read or sent: never a prompt, an answer, a file, or a local
path. Cursor and ZCode give a hook no title that is documented, so their threads send none.

A hook must never get in the way of the person's work, so this script:
- waits a few seconds at most and gives up without a word to the app;
- prints only what the app expects from a hook and always exits 0;
- does nothing on a computer that is not connected.

Giving up leaves a trace, though: `~/.agent-platform/work-sessions/<provider>/last-error.json`,
the stable code of the last failure and its time, never a prompt, a path or a token. The next
event the service accepts takes it away. 26.10.2026 (work-ff811520): the hooks of Claude Code
and Codex ran an interpreter without the client's packages, every event ended in an ImportError
nobody saw, and Agent Platform showed no thread of theirs. The client's connection check reads
the trace (sync_connection_check.work_sessions) and names the app whose threads do not arrive.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

TIMEOUT_SECONDS = 4
GIT_TIMEOUT_SECONDS = 2
# A heartbeat extends a 15-minute lease; one a minute is more than enough.
HEARTBEAT_SECONDS = 60
STATE_KEEP_SECONDS = 7 * 86_400
END_EVENTS = {"SessionEnd"}
LIVE_EVENTS = {"SessionStart", "UserPromptSubmit", "Stop"}
# What the thread does after the event: a prompt starts a turn; a new session and a finished
# turn wait for the person (2026-10-21, agent threads). A change is sent at once, not throttled.
ACTIVITY = {"SessionStart": "waiting", "UserPromptSubmit": "working", "Stop": "waiting"}
# Cursor's hooks name the same moments in camelCase (https://cursor.com/docs/agent/hooks).
CURSOR_EVENTS = {"sessionStart": "SessionStart", "beforeSubmitPrompt": "UserPromptSubmit",
                 "stop": "Stop", "sessionEnd": "SessionEnd"}
ANTIGRAVITY_EVENTS = {"SessionStart": "SessionStart", "PreInvocation": "UserPromptSubmit", "Stop": "Stop"}
ANTIGRAVITY_CONVERSATION = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
ANTIGRAVITY_HOMES = ("antigravity", "antigravity-ide", "antigravity-cli")
# A thread's title: at most this many characters, read from at most this much of a file's end.
# A Claude Code transcript grows past 100 MB, and it repeats the current title near its end.
TITLE_CHARACTERS = 200
TITLE_TAIL_BYTES = 4 * 1024 * 1024


def normalized_title(value: object) -> str | None:
    """One line of at most TITLE_CHARACTERS: control characters and runs of spaces become one space."""
    if not isinstance(value, str):
        return None
    text = "".join(" " if unicodedata.category(character) == "Cc" else character for character in value)
    return " ".join(text.split())[:TITLE_CHARACTERS].rstrip() or None


def tail_lines(path: Path) -> list[bytes]:
    """The complete lines of the last TITLE_TAIL_BYTES of a file, the newest last."""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - TITLE_TAIL_BYTES)
        handle.seek(start)
        lines = handle.read(TITLE_TAIL_BYTES).split(b"\n")
    # A line cut by the start of the tail is not a line.
    return lines[1:] if start else lines


def last_record(path: Path, marker: bytes, matches: Any) -> dict[str, Any] | None:
    """The newest JSON line of the file's tail that carries `marker` and that `matches` accepts."""
    for line in reversed(tail_lines(path)):
        if marker not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and matches(record):
            return record
    return None


def claude_title(event: dict) -> str | None:
    """A renamed Claude Code thread appends `{"type":"custom-title","customTitle":…}` to its
    transcript; the last such line is the current name."""
    transcript = event.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        return None
    record = last_record(Path(transcript), b'"custom-title"', lambda item: item.get("type") == "custom-title")
    return normalized_title(record.get("customTitle")) if record else None


def codex_title(thread_id: str, home: Path) -> str | None:
    """Codex names its threads in `$CODEX_HOME/session_index.jsonl`; the last line of the thread wins."""
    root = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else home / ".codex"
    record = last_record(root / "session_index.jsonl", thread_id.encode("utf-8"),
                         lambda item: item.get("id") == thread_id)
    return normalized_title(record.get("thread_name")) if record else None


def thread_title(provider: str, event: dict, thread_id: str, home: Path) -> str | None:
    """The thread's title as its app shows it, or None. Never raises: a title is a courtesy."""
    try:
        if provider == "claude":
            return claude_title(event)
        if provider == "codex":
            return codex_title(thread_id, home)
    except Exception:  # noqa: BLE001 - an unreadable file or a strange line means no title, never a failure
        return None
    return None


def runs_inside_cursor(event: object) -> bool:
    """Whether Cursor started this hook. Cursor loads Claude Code's hooks too
    (https://cursor.com/docs/reference/third-party-hooks), and a Claude hook it runs must not
    count Cursor's conversation as a Claude Code session.

    Cursor names itself in the input of every hook it runs, `cursor_version` ("Common input
    fields", https://cursor.com/docs/agent/hooks). `conversation_id` and `generation_id` come
    with it, but those are generic names another tool may send, so they decide nothing alone."""
    version = event.get("cursor_version") if isinstance(event, dict) else None
    return isinstance(version, str) and bool(version.strip())


def cursor_position(event: dict) -> str | None:
    """The project of a Cursor conversation: its first workspace root. A user hook runs from
    ~/.cursor, so the directory the hook was started in says nothing about the project."""
    roots = event.get("workspace_roots")
    first = roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], str) else None
    return first or os.environ.get("CURSOR_PROJECT_DIR") or None


def antigravity_context(event: dict, thread_id: str, home: Path) -> dict[str, str] | None:
    """Bind a conversation to one workspace and one documented transcript location."""
    roots, transcript = event.get("workspacePaths"), event.get("transcriptPath")
    if (not isinstance(roots, list) or len(roots) != 1 or not isinstance(roots[0], str)
            or not Path(roots[0]).is_absolute() or not isinstance(transcript, str)):
        return None
    gemini = home.resolve() / ".gemini"
    for app in ANTIGRAVITY_HOMES:
        path = gemini / app / "brain" / thread_id / ".system_generated" / "logs" / "transcript.jsonl"
        # On macOS /var may be a system alias for /private/var, so compare the actual targets.
        if Path(transcript).is_absolute() and Path(transcript).resolve() == path and path.resolve() == path:
            return {"workspace": str(Path(roots[0]).resolve()), "transcript": str(path)}
    return None


def state_root(home: Path) -> Path:
    return home / ".agent-platform" / "work-sessions"


# The last failure of a provider's hook (read by sync_connection_check.work_sessions).
LAST_ERROR_FILE = "last-error.json"


def error_path(home: Path, provider: str) -> Path:
    return state_root(home) / provider / LAST_ERROR_FILE


class HookFailure(Exception):
    """A failure with a stable code: what last-error.json says."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def failure_code(error: BaseException) -> str | None:
    """The stable code of what made the hook give up; None for a computer that is not connected
    (no client, so no agent's identity to load), which is not a failure."""
    if isinstance(error, HookFailure):
        return error.code
    if isinstance(error, ImportError):
        if error.name == "agent_identity":
            return None
        return f"import_failed:{error.name or 'unknown'}"[:120]
    # agent_identity.AgentIdentityError carries a stable code (app_agent_not_registered, ...).
    if type(error).__name__ == "AgentIdentityError" and error.args and isinstance(error.args[0], str):
        return f"identity:{error.args[0]}"[:120]
    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        return None
    if isinstance(error, (TimeoutError, urllib.error.URLError, ConnectionError)):
        return "network_unreachable"
    if isinstance(error, OSError):
        return "io_error"
    return f"unexpected:{type(error).__name__}"[:120]


def write_state(target: Path, state: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".tmp", dir=target.parent)
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
        os.chmod(staged, 0o600)
        # On Windows another hook replacing the same target briefly denies rename access.
        for attempt in range(6):
            try:
                staged.replace(target)
                return
            except PermissionError as error:
                if getattr(error, "winerror", None) not in {5, 32} or attempt == 5:
                    raise
                time.sleep(0.01 * (2 ** attempt))
    finally:
        staged.unlink(missing_ok=True)


def record_failure(home: Path, provider: str, code: str, event_name: str) -> None:
    """Keep the last failure: its code, the event and the time, nothing of the conversation.
    Never raises."""
    try:
        write_state(error_path(home, provider), {
            "version": 1, "provider": provider, "code": code, "event": event_name[:40],
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        })
    except BaseException:  # noqa: BLE001 - the trace is a courtesy; the hook still never fails
        pass


def clear_failure(home: Path, provider: str) -> None:
    try:
        error_path(home, provider).unlink(missing_ok=True)
    except OSError:
        pass


def git(cwd: str, *arguments: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", cwd, *arguments], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def without_credentials(remote: str | None) -> str | None:
    """A remote may carry a user name or a token (https://user:token@host/…); neither is sent."""
    if not remote:
        return None
    return re.sub(r"^([a-z][a-z0-9+.-]*://)[^/@]+@", r"\1", remote, flags=re.IGNORECASE)


def position(cwd: str) -> dict[str, str]:
    branch = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    facts = {
        "repositoryUrl": without_credentials(git(cwd, "remote", "get-url", "origin")),
        # A detached HEAD has no branch name.
        "branch": None if branch == "HEAD" else branch,
        "headSha": git(cwd, "rev-parse", "HEAD"),
    }
    return {key: value for key, value in facts.items() if value}


def post(url: str, token: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 - https only, checked by the caller
            return response.status, json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        return error.code, {}


class Reporter:
    def __init__(self, provider: str, home: Path, identity: Any) -> None:
        self.provider, self.identity, self.home = provider, identity, home
        self.root = state_root(home) / provider
        self.url = str(identity.identity().get("workSessionUrl", ""))

    def path(self, thread_id: str) -> Path:
        return self.root / (hashlib.sha256(thread_id.encode("utf-8")).hexdigest()[:32] + ".json")

    def load(self, thread_id: str) -> dict[str, Any] | None:
        try:
            value = json.loads(self.path(thread_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) and isinstance(value.get("sessionId"), str) else None

    def save(self, thread_id: str, state: dict[str, Any]) -> None:
        write_state(self.path(thread_id), state)

    def forget(self, thread_id: str) -> None:
        self.path(thread_id).unlink(missing_ok=True)

    def prune(self, now: float) -> None:
        """Threads that ended without telling leave a file behind; Runtime closes them itself."""
        try:
            for path in self.root.glob("*.json"):
                if now - path.stat().st_mtime > STATE_KEEP_SECONDS:
                    path.unlink(missing_ok=True)
        except OSError:
            pass

    def send(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, body = post(self.url, self.identity.access_token(), payload)
        if status == 401:
            status, body = post(self.url, self.identity.access_token(force_refresh=True), payload)
        if status == 200:
            clear_failure(self.home, self.provider)
        elif status != 409:  # 409: the session ended on the server, and the hook starts another
            raise HookFailure(f"http_{status}")
        return status, body

    def report(self, event_name: str, thread_id: str, cwd: str, now: float, title: str | None = None,
               *, antigravity: dict[str, str] | None = None) -> None:
        if not self.url.startswith("https://"):
            return
        state = self.load(thread_id)
        if event_name in END_EVENTS:
            if state is not None:
                # Persist before networking: a short-lived end hook may time out or be killed.
                self.save(thread_id, {**state, "endPending": True})
                status, _ = self.send({"action": "end", "sessionId": state["sessionId"], "reason": "completed"})
                if status == 200:
                    self.forget(thread_id)
                else:
                    raise HookFailure("session_end_unconfirmed")
            return
        if event_name not in LIVE_EVENTS:
            return
        if state is not None and state.get("endPending") is True:
            # A resumed thread must not heartbeat an older session whose end was not delivered.
            status, _ = self.send({"action": "end", "sessionId": state["sessionId"], "reason": "completed"})
            if status != 200:
                raise HookFailure("session_end_unconfirmed")
            self.forget(thread_id)
            state = None
        facts = position(cwd)
        native: dict[str, Any] = {}
        if self.provider == "antigravity":
            context = {**(antigravity or {}), "repository": facts.get("repositoryUrl")}
            previous = (state or {}).get("antigravityBinding")
            if ((state or {}).get("antigravityBlocked") or not antigravity or not context["repository"]
                    or (previous is not None and previous != context)):
                self.save(thread_id, {**(state or {}), "sessionId": (state or {}).get("sessionId", ""),
                                      "antigravityBlocked": True})
                return
            native = {"antigravityBinding": context}
            path = Path(antigravity["transcript"])
            previous_snapshot = (state or {}).get("antigravitySnapshot")
            if isinstance(previous_snapshot, dict):
                native["antigravitySnapshot"] = previous_snapshot
            if (state is None or event_name == "Stop") and path.is_file() and path.resolve() == path:
                info = path.stat()
                file_key = [info.st_dev, info.st_ino, *([int(info.st_birthtime)] if hasattr(info, "st_birthtime") else [])]
                if previous_snapshot and (previous_snapshot["file"] != file_key or info.st_size < previous_snapshot["size"]):
                    self.save(thread_id, {**state, "antigravityBlocked": True})
                    return
                # A previous conversation opened mid-session has no trust history. Start at
                # the current boundary; only later completed turns are eligible for import.
                start = previous_snapshot["start"] if previous_snapshot else info.st_size if state is None else 0
                native["antigravitySnapshot"] = {"file": file_key, "start": start,
                                                   "size": info.st_size if event_name == "Stop" else start}
        activity = ACTIVITY[event_name]
        # A title the app no longer shows in what was read is not a removed one: the last sent stays.
        title = title or (state or {}).get("title")
        named = {"title": title} if title else {}
        if state is not None:
            moved = (state.get("branch"), state.get("headSha")) != (facts.get("branch"), facts.get("headSha"))
            # A renamed thread is told at once, like a change of activity.
            changed = state.get("activity") != activity or state.get("title") != title
            if not moved and not changed and now - float(state.get("beatAt", 0)) < HEARTBEAT_SECONDS:
                if native and event_name == "Stop":
                    self.save(thread_id, {**state, **native})
                return
            status, body = self.send({"action": "heartbeat", "sessionId": state["sessionId"], "activity": activity, **{
                key: facts[key] for key in ("branch", "headSha") if key in facts
            }, **named})
            if status == 200 and body.get("tracking") == "off":
                self.forget(thread_id)
                return
            if status == 200:
                self.save(thread_id, {
                    **state, "beatAt": now, "branch": facts.get("branch"), "headSha": facts.get("headSha"),
                    "activity": activity, "title": title, **native,
                })
                return
            if status != 409:
                return
            # The session ended on the server (it was silent too long): start again below.
            self.forget(thread_id)
        status, body = self.send({"action": "start", "threadId": thread_id, "activity": activity, **facts, **named})
        session = body.get("session") if status == 200 else None
        if isinstance(session, dict) and isinstance(session.get("id"), str):
            self.save(thread_id, {
                "sessionId": session["id"], "beatAt": now, "branch": facts.get("branch"), "headSha": facts.get("headSha"),
                "activity": activity, "title": title, **native,
            })
            self.prune(now)


def load_identity(provider: str, home: Path) -> Any:
    """The app's agent identity, kept by the managed client. Missing on an unconnected computer."""
    sys.path.insert(0, str(home / ".agent-platform" / "client"))
    from agent_identity import AppAgentIdentity  # noqa: PLC0415 - optional at run time

    return AppAgentIdentity(provider, home=home)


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


def main(argv: list[str] | None = None) -> int:
    utf8_streams()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=("claude", "codex", "cursor", "zcode", "antigravity"))
    parser.add_argument("--antigravity-event", choices=tuple(ANTIGRAVITY_EVENTS))
    args = parser.parse_args(argv)
    # What the app expects from a hook that has nothing to say.
    answer: dict[str, Any] = {"continue": True} if args.provider == "codex" else {}
    event_name = ""
    home = None
    try:
        home = Path.home()
        # PowerShell, which runs Cursor's hooks on Windows, may put a byte order mark before the input.
        event = json.loads(sys.stdin.read().lstrip("\ufeff"))
        if args.provider != "cursor" and runs_inside_cursor(event):
            # Another app's hook that Cursor loaded: Cursor's own hook reports this conversation.
            print(f"Artificial Memory: this {args.provider} work-session hook runs inside Cursor and records "
                  "nothing; Cursor's own hook reports Cursor's sessions.", file=sys.stderr)
        elif args.provider == "cursor":
            name = event_name = str(event.get("hook_event_name", ""))
            if name == "beforeSubmitPrompt":
                # Cursor may hold a prompt back on this hook's word; it is told to send it.
                answer = {"continue": True}
            thread_id = str(event.get("conversation_id") or "")
            if thread_id and name in CURSOR_EVENTS:
                Reporter(args.provider, home, load_identity(args.provider, home)).report(
                    CURSOR_EVENTS[name], thread_id, cursor_position(event) or os.getcwd(), time.time(),
                )
        elif args.provider == "antigravity":
            event_name = args.antigravity_event or ""
            thread_id = event.get("conversationId")
            if (event_name in ANTIGRAVITY_EVENTS and isinstance(thread_id, str)
                    and ANTIGRAVITY_CONVERSATION.fullmatch(thread_id)):
                context = antigravity_context(event, thread_id, home)
                Reporter(args.provider, home, load_identity(args.provider, home)).report(
                    ANTIGRAVITY_EVENTS[event_name], thread_id, context["workspace"] if context else "",
                    time.time(), antigravity=context,
                )
        else:
            thread_id = str(event.get("session_id") or event.get("thread_id") or "")
            if thread_id and isinstance(event, dict):
                event_name = str(event.get("hook_event_name", ""))
                Reporter(args.provider, home, load_identity(args.provider, home)).report(
                    str(event.get("hook_event_name", "")), thread_id, str(event.get("cwd") or os.getcwd()), time.time(),
                    thread_title(args.provider, event, thread_id, home),
                )
    except BaseException as error:  # noqa: BLE001 - a hook never fails the person's work, whatever happened
        code = failure_code(error)
        if code is not None and home is not None:
            record_failure(home, args.provider, code, event_name)
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
