#!/usr/bin/env python3
"""The wake channel on a computer: Runtime says that something happened, within seconds.

Until 2026-10-26 a computer learned of a new task, a command for one of its threads or a
request to synchronize only by asking. Now it keeps one
long-poll open to the Console (`GET /api/agent/wake`) with the session of one of its app agents,
the same `aas_` session the work dispatcher speaks with, and is answered as soon as an event of
its organization is published.

The channel only wakes. An event names a kind and identifiers, never the data: whoever
subscribed fetches that with the calls it always made. So a lost connection loses nothing: this
file asks again with its cursor, and a cursor the service no longer knows is answered `resync`,
which is delivered as a wake of its own. Polling stays as the reserve, at its usual pace.

Two ways it runs. Inside the work dispatcher (`agent_work_dispatcher.py`), as a thread that
begins the next poll at once and lets the thread-command listener of Runtime 74 claim at once
(`subscribe`). And by itself, on a computer without a dispatcher (a Linux client, a terminal
connection): `python3 wake_channel.py --provider claude`, which starts the computer's own
synchronization job when the computer card's "sync now" is pressed (`request_sync`).

Standard library only; it is one of the managed files of the client (sync_client.py).
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import random
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from release_transport import open_credential_request
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger("wake_channel")
EVENT_KINDS = ("work_available", "work_cancelled", "thread_command", "sync_requested")
# A `resync` answer is delivered to subscribers as an event of this kind, and to every
# subscriber of "*": the computer has to fetch everything it may have missed.
RESYNC = "resync"
# How long one long-poll asks the service to hold it; the service allows 25 at most.
WAIT_SECONDS = 20
# The socket waits longer than the service: the Console answers a long-poll of WAIT_SECONDS
# within ten more seconds, and a request that takes longer than this has lost its connection.
REQUEST_TIMEOUT_SECONDS = WAIT_SECONDS + 20
# Failures are retried with an exponential pause, spread by a fifth so that computers that
# lost the service together do not come back together.
MIN_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 60.0
BACKOFF_SPREAD = 0.2
# A refusal's Retry-After is honoured up to this; without one the maximal pause is taken.
MAX_RETRY_AFTER_SECONDS = 300
MAX_RESPONSE_BYTES = 256 * 1024
WAKE_PATH = "/api/agent/wake"
# The same failure is written again only after this long.
SAME_FAILURE_SECONDS = 900


class WakeChannelError(Exception):
    """The service was not reached, or did not answer as a wake channel answers."""


class Unauthorized(WakeChannelError):
    """The session was refused: it ended, or the agent was revoked."""


class RateLimited(WakeChannelError):
    """The limit of channels is reached (`wake_channel_limit`); `retry_after` says when to ask again."""

    def __init__(self, retry_after: float, code: str) -> None:
        super().__init__(f"the wake channel was refused: {code}; asking again in {retry_after:.0f} s")
        self.retry_after = retry_after
        self.code = code


def wake_channel_url(identity: dict[str, Any] | None, fallback_origin: str | None = None) -> str | None:
    """Where this computer's channel is, from the app agent's registration (`wakeChannelUrl`),
    else next to the address the hooks report threads to (`workSessionUrl`), else at the origin
    of a service address given (the dispatcher's `--mcp-url`). None when nothing names it."""
    if identity:
        given = identity.get("wakeChannelUrl")
        if isinstance(given, str) and given.startswith("https://"):
            return given
        sessions = identity.get("workSessionUrl")
        if isinstance(sessions, str) and sessions.startswith("https://"):
            return _origin(sessions) + WAKE_PATH
    if isinstance(fallback_origin, str) and fallback_origin:
        parsed = urllib.parse.urlsplit(fallback_origin)
        if parsed.scheme == "https" and parsed.netloc or (
                parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}):
            return _origin(fallback_origin) + WAKE_PATH
    return None


def _origin(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def http_get(url: str, token: str, timeout: float) -> dict[str, Any]:
    """One long-poll over urllib. HTTPS only, except localhost for the tests."""
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password
            or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"})):
        raise WakeChannelError("the wake channel must be an HTTPS address")
    request = urllib.request.Request(url, headers={"Accept": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with open_credential_request(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        with error:
            code, body = error.code, _error_body(error)
            header = error.headers.get("Retry-After") if error.headers is not None else None
        if code == 401:
            raise Unauthorized("the session of this agent was refused") from None
        if code == 429:
            raise RateLimited(_retry_after(header, body), _error_code(code, body)) from None
        raise WakeChannelError(f"the wake channel answered HTTP {code}") from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
        # A connection that was lost halfway (the computer slept, the VPN reconnected) is a
        # failure to retry like an address that does not answer.
        reason = getattr(error, "reason", error)
        raise WakeChannelError(f"the wake channel was not reached: {reason}") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise WakeChannelError("the wake channel answered more than it may")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise WakeChannelError("the wake channel answered something other than JSON") from None
    if not isinstance(value, dict) or not isinstance(value.get("status"), str):
        raise WakeChannelError("the wake channel answered without a status")
    return value


def _retry_after(header: str | None, body: dict[str, Any]) -> float:
    for candidate in (header, body.get("retryAfterSeconds")):
        try:
            seconds = float(candidate)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return min(seconds, MAX_RETRY_AFTER_SECONDS)
    return MAX_RETRY_AFTER_SECONDS


def _error_code(status: int, body: dict[str, Any]) -> str:
    code = body.get("error")
    return code if isinstance(code, str) and code else f"http_{status}"


def _error_body(error: urllib.error.HTTPError) -> dict[str, Any]:
    try:
        value = json.loads(error.read(4_096).decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def backoff_seconds(failures: int, spread: float) -> float:
    """The pause after `failures` failures in a row; `spread` in [0, 1) spreads it by a fifth."""
    base = min(MAX_BACKOFF_SECONDS, MIN_BACKOFF_SECONDS * 2 ** max(0, failures - 1))
    return base * (1 + BACKOFF_SPREAD * (2 * spread - 1))


class WakeChannel:
    """One computer's channel: the long-poll loop, its cursor and whom it wakes."""

    def __init__(
        self, url: str, token_provider: Callable[[], str], *,
        renew_token: Callable[[], Any] | None = None,
        http: Callable[[str, str, float], dict[str, Any]] = http_get,
        spread: Callable[[], float] = random.random,
    ) -> None:
        self.url = url
        self.token_provider = token_provider
        # Asked once after a 401 to get a new session; a second refusal is a failure like any other.
        self.renew_token = renew_token
        self.http = http
        self.spread = spread
        self.cursor: int | None = None
        self.stop = threading.Event()
        self.connected = False
        self.superseded = False
        self.failures = 0
        self.answers = 0
        self._subscribers: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._lock = threading.Lock()
        self._last_failure = ""
        self._last_failure_at = 0.0

    def subscribe(self, kind: str, callback: Callable[[dict[str, Any]], None]) -> None:
        """Call `callback(event)` for every event of `kind` ("*" for every one, RESYNC for a
        lost cursor). Callbacks run on the channel's thread and must not block."""
        if kind not in (*EVENT_KINDS, RESYNC, "*"):
            raise ValueError(f"unknown wake event kind: {kind}")
        with self._lock:
            self._subscribers.setdefault(kind, []).append(callback)

    def start(self, name: str = "wake-channel") -> threading.Thread:
        thread = threading.Thread(target=self.run, name=name, daemon=True)
        thread.start()
        return thread

    def close(self) -> None:
        self.stop.set()

    def run(self) -> str:
        """Ask until stopped. "stopped" when `close` ended it, "superseded" when another process
        of this agent opened the channel and this one must not compete with it."""
        renewed = False
        while not self.stop.is_set():
            try:
                answer = self._ask()
            except Unauthorized as refused:
                if self.renew_token is not None and not renewed:
                    renewed = True
                    try:
                        self.renew_token()
                        continue
                    except Exception as error:  # noqa: BLE001 - the renewal's own failure is this failure
                        self._failed(f"the session could not be renewed: {error}")
                else:
                    self._failed(str(refused))
                self._pause(backoff_seconds(self.failures, self.spread()))
                continue
            except RateLimited as limited:
                self.connected = False
                self._failed(str(limited))
                self._pause(limited.retry_after)
                continue
            except WakeChannelError as error:
                self._failed(str(error))
                self._pause(backoff_seconds(self.failures, self.spread()))
                continue
            renewed = False
            self.answers += 1
            if self.failures or not self.connected:
                LOG.info("wake channel connected: %s", self.url)
            self.failures = 0
            self.connected = True
            status = answer["status"]
            if status == "superseded":
                self.superseded = True
                LOG.info("wake channel closed: another process of this agent holds it now")
                return "superseded"
            cursor = answer.get("cursor")
            if isinstance(cursor, int) and not isinstance(cursor, bool):
                self.cursor = cursor
            if status == RESYNC:
                self._deliver({"kind": RESYNC, "cursor": self.cursor})
            elif status == "events":
                for event in answer.get("events") or ():
                    if isinstance(event, dict) and event.get("kind") in EVENT_KINDS:
                        self._deliver(event)
            # "timeout": nothing happened; the next question goes out at once.
        return "stopped"

    def _ask(self) -> dict[str, Any]:
        query: dict[str, Any] = {"waitSeconds": WAIT_SECONDS}
        if self.cursor is not None:
            query["after"] = self.cursor
        return self.http(self.url + "?" + urllib.parse.urlencode(query), self.token_provider(), REQUEST_TIMEOUT_SECONDS)

    def _deliver(self, event: dict[str, Any]) -> None:
        with self._lock:
            callbacks = [*self._subscribers.get(str(event.get("kind")), ()), *self._subscribers.get("*", ())]
        for callback in callbacks:
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - one subscriber's failure must not end the channel
                LOG.exception("a wake subscriber failed on %s", event.get("kind"))

    def _failed(self, line: str) -> None:
        self.failures += 1
        self.connected = False
        now = time.monotonic()
        if line != self._last_failure or now - self._last_failure_at >= SAME_FAILURE_SECONDS:
            LOG.warning("wake channel: %s", line)
            self._last_failure, self._last_failure_at = line, now

    def _pause(self, seconds: float) -> None:
        self.stop.wait(max(0.0, seconds))


# --- "Sync now" on a computer without Desktop Companion ----------------------------------

def request_sync(home: Path, runner: Callable[..., Any] = subprocess.run) -> str:
    """Start this computer's synchronization job now, as its receipt names it.

    "started" when the job was asked to run; "companion" when Desktop Companion owns the
    schedule (it asks Control Plane itself); "manual" when background synchronization is off by
    the owner's choice; "no_schedule" without a receipt; "failed" when the system refused."""
    receipt_path = home / ".agent-platform" / "client" / "scheduled-task.json"
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "no_schedule"
    launcher = receipt.get("launcher") if isinstance(receipt, dict) else None
    task = receipt.get("taskName") if isinstance(receipt, dict) else None
    if launcher in {"companion", "manual"}:
        return str(launcher)
    if not isinstance(task, str) or not task:
        return "no_schedule"
    if launcher == "launchd":
        command = ["launchctl", "kickstart", f"gui/{os.getuid()}/{task}"]
    elif launcher == "wscript.exe":
        system_root = os.environ.get("SystemRoot", "")
        if not system_root:
            return "failed"
        command = [str(Path(system_root) / "System32" / "schtasks.exe"), "/Run", "/TN", task]
    else:
        return "no_schedule"
    try:
        result = runner(command, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return "failed"
    return "started" if getattr(result, "returncode", 1) == 0 else "failed"


# --- the standalone listener ------------------------------------------------------------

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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hold this computer's wake channel open as one of its app agents.")
    parser.add_argument("--provider", required=True, help="The app whose agent speaks: codex, claude, …")
    parser.add_argument("--home", type=Path, default=None, help="The home the client keeps its files in (by default, this user's)")
    parser.add_argument("--url", default=None, help="The channel's address; by default the one the registration named")
    return parser.parse_args(argv)


def main() -> int:
    utf8_streams()
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S")
    logging.Formatter.converter = time.gmtime
    from agent_identity import AgentIdentityError, AppAgentIdentity

    home = args.home or Path.home()
    try:
        identity = AppAgentIdentity(args.provider, home=args.home)
        recorded = identity.identity()
    except AgentIdentityError as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False), flush=True)
        return 1
    url = args.url or wake_channel_url(recorded)
    if not url:
        print(json.dumps({"status": "failed", "error": "wake_channel_url_unknown"}, ensure_ascii=False), flush=True)
        return 1
    channel = WakeChannel(url, identity.access_token, renew_token=lambda: identity.access_token(force_refresh=True))
    channel.subscribe("sync_requested", lambda event: LOG.info("synchronization requested: %s", request_sync(home)))
    channel.subscribe("work_available", lambda event: LOG.info("work available: %s", event.get("reference")))
    channel.subscribe("thread_command", lambda event: LOG.info("thread command: %s", event.get("reference")))
    channel.subscribe(RESYNC, lambda event: LOG.info("wake channel resynchronized at cursor %s", event.get("cursor")))
    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda number, frame: channel.close())
    LOG.info("wake channel listener started as %s: %s", recorded.get("participantId"), url)
    outcome = channel.run()
    LOG.info("wake channel listener ended: %s", outcome)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
