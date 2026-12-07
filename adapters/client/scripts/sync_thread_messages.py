#!/usr/bin/env python3
"""Read visible messages from native agent sessions."""

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable


if __package__:
    from .release_transport import open_credential_request
else:  # The installed Companion launches this file directly.
    from release_transport import open_credential_request


_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")
_MAX_RECORD_BYTES = 1024 * 1024
_MAX_BATCH_BYTES = 4 * _MAX_RECORD_BYTES
_MAX_BATCH_MESSAGES = 20
# Console rejects a body over 256 KiB (BODY_LIMIT.action); stay below it. One message is at most ~96 KiB.
_MAX_REQUEST_BYTES = 240 * 1024
# Console accepts only this shape (its thread-sync route checks the same pattern).
# Anything sent to it that does not match is answered 400 on every poll, so it is dropped here.
_CONSOLE_IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
_UUID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
_CODEX_ROLLOUT = re.compile(rf"rollout-.+-(?P<thread>{_UUID})(?P<replacement>_{_UUID})?\.jsonl", re.IGNORECASE)
_ANTIGRAVITY_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
_ANTIGRAVITY_HOMES = ("antigravity", "antigravity-ide", "antigravity-cli")
# One iteration of the scheduled run, in seconds, and the monotonic instant it must end by.
_ITERATION_SECONDS = 3
_REQUEST_SECONDS = 3
_iteration_deadline: float | None = None


def _identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def _console_identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and _CONSOLE_IDENTIFIER.fullmatch(value) else None


def _timestamp(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if parsed.tzinfo is not None else None


def _text(item: dict, block_type: str) -> str:
    blocks = item.get("content")
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        block["text"] for block in blocks
        if isinstance(block, dict) and block.get("type") == block_type
        and isinstance(block.get("text"), str)
    ).strip()


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def _message(key: str, role: str, text: str, timestamp: Any) -> dict[str, str] | None:
    occurred_at = _timestamp(timestamp)
    if occurred_at is None or not text.strip():
        return None
    if len(key) > 200:
        key = key.split(":", 1)[0] + ":" + _digest(key).hex()
    return {"key": key, "role": role, "text": text, "occurredAt": occurred_at}


@dataclass
class CodexMessageReader:
    """Read only the named session and keep no message text in the checkpoint.

    Rollouts also contain synthetic user-role items such as injected workspace
    context. Only completed, user-visible items can supply a chat message.
    A completed assistant item is a candidate until the turn confirms the final
    answer. Interrupted turns and progress commentary never supply a reply.
    """

    session_id: str
    header_seen: bool = False
    turn_id: str | None = None
    reply_digest: bytes | None = None

    def feed(self, line: bytes) -> dict[str, str] | None:
        """Consume one complete JSONL record. The caller owns the byte offset."""
        if not line.endswith(b"\n"):
            raise ValueError("a rollout record must end with a newline")
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            return None
        if not isinstance(record, dict) or not isinstance(payload := record.get("payload"), dict):
            return None
        if record.get("type") == "session_meta":
            if _identifier(payload.get("id")) != self.session_id:
                raise ValueError("rollout metadata does not match the selected Codex session")
            self.header_seen = True
            return None
        if not self.header_seen or record.get("type") != "event_msg":
            return None
        kind = payload.get("type")
        turn = _identifier(payload.get("turn_id"))
        if turn is None:
            return None
        if kind == "task_started":
            self.turn_id, self.reply_digest = turn, None
            return None
        if turn != self.turn_id:
            return None
        if kind in ("task_complete", "task_completed", "turn_aborted"):
            return self._finish(kind, payload, record.get("timestamp"))
        if kind != "item_completed" or payload.get("thread_id") != self.session_id:
            return None
        item = payload.get("item")
        if not isinstance(item, dict) or _identifier(item.get("id")) is None:
            return None
        if item.get("type") == "UserMessage":
            return _message(f"codex:{turn}:{item['id']}:person", "person",
                            _text(item, "text"), record.get("timestamp"))
        if item.get("type") == "AgentMessage" and item.get("phase") in (None, "final_answer"):
            text = _text(item, "Text")
            self.reply_digest = _digest(text) if text else None
        return None

    def _finish(self, kind: str, payload: dict, timestamp: Any) -> dict[str, str] | None:
        turn, digest = self.turn_id, self.reply_digest
        self.turn_id, self.reply_digest = None, None
        text = payload.get("last_agent_message")
        if kind == "turn_aborted" or digest is None or not isinstance(text, str):
            return None
        text = text.strip()
        if _digest(text) != digest:
            return None
        return _message(f"codex:{turn}:final", "agent", text, timestamp)


@dataclass
class ClaudeMessageReader:
    """Read the visible top-level records of a Claude Code conversation."""

    session_id: str

    def feed(self, line: bytes) -> dict[str, str] | None:
        if not line.endswith(b"\n"):
            raise ValueError("a transcript record must end with a newline")
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            return None
        if (not isinstance(record, dict) or record.get("sessionId") != self.session_id
                or any(record.get(flag) for flag in ("isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly"))):
            return None
        item_id = _identifier(record.get("uuid"))
        message = record.get("message")
        if item_id is None or not isinstance(message, dict):
            return None
        kind = record.get("type")
        if kind == "user" and message.get("role") == "user":
            origin = record.get("origin")
            if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
                return None
            content = message.get("content")
            if isinstance(content, list) and any(isinstance(block, dict) and block.get("type") == "tool_result"
                                                for block in content):
                return None
            text = content if isinstance(content, str) else _text(message, "text")
            return _message(f"claude:{item_id}:person", "person", text, record.get("timestamp"))
        if (kind == "assistant" and message.get("role") == "assistant"
                and message.get("stop_reason") in ("end_turn", "stop_sequence")):
            return _message(f"claude:{item_id}:agent", "agent", _text(message, "text"), record.get("timestamp"))
        return None


@dataclass
class AntigravityMessageReader:
    """Read the visible text steps of an Antigravity transcript selected by the server."""

    def feed(self, line: bytes) -> dict[str, str] | None:
        if not line.endswith(b"\n"):
            raise ValueError("a transcript record must end with a newline")
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            return None
        if not isinstance(record, dict) or record.get("status") != "DONE" or record.get("tool_calls") or record.get("error"):
            return None
        index, content = record.get("step_index"), record.get("content")
        if type(index) is not int or not 0 <= index < 2**53 or not isinstance(content, str):
            return None
        origin = (record.get("type"), record.get("source"))
        if origin == ("USER_INPUT", "USER_EXPLICIT"):
            role = "person"
        elif origin == ("PLANNER_RESPONSE", "MODEL"):
            role = "agent"
        else:
            return None
        return _message(f"antigravity:{index}:{role}", role, content, record.get("created_at"))


ThreadReader = CodexMessageReader | ClaudeMessageReader | AntigravityMessageReader


@dataclass(frozen=True)
class ThreadReadBatch:
    offset: int
    reader: ThreadReader
    discarding_record: bool
    messages: tuple[dict[str, str], ...]


def read_thread_batch(
    source: BinaryIO, reader: ThreadReader, *, offset: int = 0, discarding_record: bool = False,
    maximum_messages: int = _MAX_BATCH_MESSAGES, limit: int | None = None,
) -> ThreadReadBatch:
    """Read a bounded append-only batch. Commit the returned cursor after delivery.

    A partial line stays pending at its starting offset. Very large records are
    skipped across batches without retaining their contents in the cursor.
    """
    next_reader = replace(reader)
    source.seek(offset)
    start = offset
    messages = []
    while offset - start < _MAX_BATCH_BYTES and len(messages) < maximum_messages:
        available = _MAX_RECORD_BYTES + 1 if limit is None else min(_MAX_RECORD_BYTES + 1, limit - offset)
        if available <= 0:
            break
        line = source.readline(available)
        if not line:
            break
        complete = line.endswith(b"\n")
        if discarding_record or len(line) > _MAX_RECORD_BYTES:
            discarding_record = not complete
            offset += len(line)
            continue
        if not complete:
            break
        message = next_reader.feed(line)
        if message is not None:
            messages.append(message)
        offset += len(line)
    return ThreadReadBatch(offset, next_reader, discarding_record, tuple(messages))


def _checkpoint(path: Path, session_id: str, file_key: list[int], size: int, provider: str,
                first_offset: int = 0) -> ThreadReadBatch:
    if provider == "antigravity":
        reader: ThreadReader = AntigravityMessageReader()
    else:
        reader = ClaudeMessageReader(session_id) if provider == "claude" else CodexMessageReader(session_id)
    start = ThreadReadBatch(first_offset, reader, False, ())
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        offset = data["offset"]
        if data["file"] != file_key or type(offset) is not int or not first_offset <= offset <= size:
            return start
        if isinstance(reader, CodexMessageReader):
            reader.header_seen = data.get("headerSeen") is True
            reader.turn_id = _identifier(data.get("turnId"))
            reader.reply_digest = bytes.fromhex(data["replyDigest"]) if data.get("replyDigest") else None
        return ThreadReadBatch(offset, reader, bool(data.get("discardingRecord")), ())
    except (OSError, ValueError, TypeError, KeyError):
        return start


def _save_checkpoint(path: Path, file_key: list[int], batch: ThreadReadBatch) -> None:
    data = {
        "file": file_key, "offset": batch.offset,
        "discardingRecord": batch.discarding_record,
    }
    if isinstance(batch.reader, CodexMessageReader):
        data.update(headerSeen=batch.reader.header_seen, turnId=batch.reader.turn_id,
                    replyDigest=batch.reader.reply_digest.hex() if batch.reader.reply_digest else None)
    _write_json(path, data)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    staging = Path(pending.name)
    try:
        with pending:
            json.dump(data, pending)
            pending.flush()
            os.fsync(pending.fileno())
        # Windows requires the staging file to be closed before it can be replaced.
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def sync_thread_target(
    path: Path, checkpoint: Path, target: dict[str, str],
    deliver: Callable[[dict[str, Any]], dict[str, Any]], *, provider: str = "codex",
    approved_snapshot: dict[str, Any] | None = None,
) -> int:
    """Deliver one batch, advancing the local checkpoint only after every message is acknowledged."""
    with path.open("rb") as source:
        info = os.fstat(source.fileno())
        file_key = [info.st_dev, info.st_ino, int(info.st_birthtime)] if hasattr(info, "st_birthtime") else [info.st_dev, info.st_ino]
        if approved_snapshot is not None and (file_key != approved_snapshot["file"] or info.st_size < approved_snapshot["size"]):
            return 0
        limit = approved_snapshot["size"] if approved_snapshot is not None else None
        first_offset = approved_snapshot["start"] if approved_snapshot is not None else 0
        accepted = _checkpoint(checkpoint, target["providerSessionId"], file_key,
                               limit if limit is not None else info.st_size, provider, first_offset)
        # Take everything pending (at most the Console's 20 per request) that fits its body
        # limit. Reading is deterministic, so a batch that is too big is re-read with one
        # message fewer; the offset then ends exactly after the last message that is sent.
        count = _MAX_BATCH_MESSAGES
        while True:
            batch = read_thread_batch(
                source, accepted.reader, offset=accepted.offset, discarding_record=accepted.discarding_record,
                maximum_messages=count, limit=limit,
            )
            # Keep an extra character so Runtime can still mark each long message as truncated.
            bounded = [dict(message, text=message["text"][:16_001]) for message in batch.messages]
            size = len(json.dumps({**target, "messages": bounded}, ensure_ascii=False).encode("utf-8"))
            if size <= _MAX_REQUEST_BYTES or len(bounded) <= 1:
                break
            count = len(bounded) - 1
    if batch.messages:
        receipt = deliver({**target, "messages": bounded})
        counts = [receipt.get(key) for key in ("recorded", "repeated", "outsideHistory")]
        if (receipt.get("sessionId") != target["sessionId"]
                or not all(type(count) is int and 0 <= count <= len(bounded) for count in counts)
                or sum(counts) != len(bounded)):
            raise ValueError("native conversation receipt is incomplete")
    if batch.offset != accepted.offset:
        _save_checkpoint(checkpoint, file_key, batch)
    return len(batch.messages)


def _request(url: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    timeout = _REQUEST_SECONDS
    if _iteration_deadline is not None:
        # A call never outlives what is left of the iteration, so the sum of calls stays in budget.
        timeout = min(timeout, _iteration_deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("native sync iteration elapsed")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers)
    with open_credential_request(request, timeout=timeout) as response:
        result = json.loads(response.read(512 * 1024))
    if not isinstance(result, dict):
        raise ValueError("native sync response must be an object")
    return result


def _permanent_rejection(error: urllib.error.HTTPError) -> bool:
    return 400 <= error.code < 500 and error.code not in (408, 425, 429)


def _codex_index(directory: Path) -> Path:
    return Path(os.environ.get("CODEX_SQLITE_HOME") or directory) / "state_5.sqlite"


def _local_sessions(home: Path, provider: str) -> dict[str, Path]:
    if provider == "claude":
        directory = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "projects"
        return {path.stem: path for path in directory.glob("*/*.jsonl") if not path.is_symlink()}
    directory = Path(os.environ.get("CODEX_HOME") or home / ".codex").absolute()
    archived, recent = directory / "archived_sessions", directory / "sessions"
    physical_directory = directory.resolve()
    roots = (physical_directory / "archived_sessions", physical_directory / "sessions")
    paths = {}
    for matches in (archived.glob("rollout-*.jsonl"), recent.glob("*/*/*/rollout-*.jsonl")):
        for path in matches:
            match = _CODEX_ROLLOUT.fullmatch(path.name)
            if match and not match["replacement"] and not path.is_symlink():
                resolved = path.resolve()
                if any(resolved.is_relative_to(root) for root in roots):
                    paths[match["thread"].lower()] = path
    database = _codex_index(directory)
    if not database.is_file():
        return paths
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            indexed = db.execute("SELECT id, rollout_path FROM threads").fetchall()
    except (OSError, sqlite3.Error):
        # A busy index cannot tell us which of several rollouts is current. Retry on the next poll.
        return {}
    for identifier, recorded_path in indexed:
        # Once indexed, the logical thread may point away from its original on-disk filename.
        paths.pop(identifier, None)
        if not isinstance(recorded_path, str) or not recorded_path:
            continue
        path = Path(recorded_path)
        match = _CODEX_ROLLOUT.fullmatch(path.name)
        if not match or match["thread"].lower() != identifier or not any(
            path.is_relative_to(folder) for folder in (archived, recent)
        ):
            continue
        try:
            resolved = path.resolve()
            if not path.is_symlink() and path.is_file() and any(resolved.is_relative_to(root) for root in roots):
                paths[identifier] = path
        except (OSError, RuntimeError, ValueError):
            continue
    return paths


def _codex_location(home: Path, identifier: str, transcript: Path | None) -> str | None:
    database = _codex_index(home)
    if database.is_file():
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                row = db.execute("SELECT archived FROM threads WHERE id=?", (identifier,)).fetchone()
            if row is not None:
                return "archive" if row[0] else "chats"
            if transcript is None:
                return "unconfirmed"
        except sqlite3.Error:
            return None
    if transcript is not None:
        return "archive" if transcript.parent == home / "archived_sessions" else "chats"
    return None


def _antigravity_transcript(home: Path, session: str) -> Path | None:
    if _ANTIGRAVITY_ID.fullmatch(session) is None:
        return None
    gemini = home.resolve() / ".gemini"
    paths = [gemini / app / "brain" / session / ".system_generated" / "logs" / "transcript.jsonl"
             for app in _ANTIGRAVITY_HOMES]
    found = [path for path in paths if path.is_file() and path.resolve() == path]
    # Distinct provider data homes share a roster. An ambiguous conversation id cannot be read.
    return found[0] if len(found) == 1 else None


def _approved_antigravity_snapshot(home: Path, target: dict[str, str], path: Path) -> dict[str, Any] | None:
    """Only read the bytes a completed hook in the same workspace made eligible."""
    digest = _digest(target["providerSessionId"]).hex()[:32]
    state = home / ".agent-platform" / "work-sessions" / "antigravity" / (digest + ".json")
    try:
        receipt = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(receipt, dict) or receipt.get("sessionId") != target["sessionId"]
            or receipt.get("antigravityBlocked")):
        return None
    binding = receipt.get("antigravityBinding")
    snapshot = receipt.get("antigravitySnapshot")
    if (not isinstance(binding, dict) or binding.get("transcript") != str(path) or not isinstance(snapshot, dict)
            or not isinstance(snapshot.get("file"), list) or type(snapshot.get("size")) is not int
            or type(snapshot.get("start")) is not int or not 0 <= snapshot["start"] < snapshot["size"]):
        return None
    return snapshot


def _valid_target(target: Any) -> bool:
    return (isinstance(target, dict) and set(target) == {"sessionId", "providerSessionId", "revision"}
            and all(_console_identifier(value) for value in target.values()))


def _history_target(
    url: str, token: str, position: Path, handled: set[str],
) -> tuple[dict[str, str] | None, str | None]:
    query = {"history": "1"}
    try:
        cursor = _console_identifier(json.loads(position.read_text(encoding="utf-8")).get("after"))
    except (FileNotFoundError, ValueError, AttributeError):
        cursor = None
    if cursor:
        query["after"] = cursor
    page = _request(url + "?" + urllib.parse.urlencode(query), token)
    targets = page.get("sessions")
    if not isinstance(targets, list):
        raise ValueError("native history target page must contain sessions")
    for index, target in enumerate(targets):
        if _valid_target(target) and target["sessionId"] not in handled:
            has_more = index + 1 < len(targets) or page.get("nextCursor") is not None
            return target, target["sessionId"] if has_more else None
    return None, _console_identifier(page.get("nextCursor"))


def _archive_binding(cwd: str, projects: list[dict[str, Any]], folders: dict[str, Path]) -> dict[str, str] | None:
    """Match to an opted-in local checkout, including its linked worktrees."""
    from sync_project_checkouts import checkout_of

    folder = Path(cwd)
    if not folder.is_absolute():
        return None
    checkout = checkout_of(folder)
    if checkout is None:
        return None
    _, config = checkout
    root = config.parent.parent.resolve()
    choices = [scope for scope in projects if folders.get(scope["projectId"]) == root]
    return choices[0] if len(choices) == 1 else None


def _archive_metadata(
    file: Path, provider_session_id: str, projects: list[dict[str, Any]], folders: dict[str, Path],
) -> dict[str, Any] | None:
    try:
        with file.open("rb") as source:
            header = json.loads(source.readline(_MAX_RECORD_BYTES))
            payload = header["payload"]
            if header["type"] != "session_meta" or payload["id"] != provider_session_id or isinstance(payload.get("source"), dict):
                return None
            start = _timestamp(payload.get("timestamp") or header.get("timestamp"))
            if start is None or not isinstance(payload.get("cwd"), str):
                return None
            binding = _archive_binding(payload["cwd"], projects, folders)
            if binding is None:
                return None
            offset = max(0, os.fstat(source.fileno()).st_size - 64 * 1024)
            source.seek(offset)
            if offset:
                source.readline()
            last = start
            for line in reversed(source.read(64 * 1024).splitlines()):
                try:
                    stamp = _timestamp(json.loads(line).get("timestamp"))
                except (ValueError, AttributeError):
                    continue
                if stamp is not None:
                    first = datetime.fromisoformat(start.replace("Z", "+00:00"))
                    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if first <= moment <= datetime.now(UTC):
                        last = stamp
                        break
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return {**binding, "operation": "archive", "providerSessionId": provider_session_id,
            "startedAt": start, "lastActivityAt": last}


def _discover_codex(
    home: Path, position: Path, url: str, token: str, known: set[str], paths: dict[str, Path],
) -> tuple[bool, dict[str, str] | None]:
    try:
        cursor = _console_identifier(json.loads(position.read_text(encoding="utf-8")).get("after"))
    except (FileNotFoundError, ValueError, AttributeError):
        cursor = None
    granted = _request(url + "?discovery=1", token).get("projects")
    if not isinstance(granted, list) or not granted:
        _write_json(position, {"after": None})
        return False, None
    mapping = home / ".agent-platform" / "client" / "agent-work" / "projects.json"
    try:
        entries = json.loads(mapping.read_text(encoding="utf-8"))["projects"]
        folders = {item["projectId"]: Path(item["localPath"]).resolve() for item in entries}
    except (OSError, ValueError, KeyError, TypeError):
        _write_json(position, {"after": cursor})
        return False, None
    projects = [scope for scope in granted if isinstance(scope, dict) and set(scope) == {"workspaceId", "projectId"}
                and all(_console_identifier(value) for value in scope.values())]
    archive = Path(os.environ.get("CODEX_HOME") or home / ".codex").absolute() / "archived_sessions"
    candidates = sorted((key, path) for key, path in paths.items() if path.parent == archive)
    remaining = [(key, path) for key, path in candidates if cursor is None or key > cursor]
    if not remaining:
        _write_json(position, {"after": None})
        return False, None
    after = None
    target = None
    for after, path in remaining[:20]:
        if after not in known and (metadata := _archive_metadata(path, after, projects, folders)):
            target = _request(url, token, metadata).get("target")
            break
    has_more = after != remaining[-1][0]
    _write_json(position, {"after": after if has_more else None})
    return has_more, target if _valid_target(target) else None


def _kiro_title(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    title = value.strip()
    return title if title and len(title) <= 200 and title.isprintable() else None


def import_kiro_bundle(file: Path, workspace: str, project: str, call: Callable[..., dict[str, Any]],
                       *, title: str | None = None) -> dict[str, int]:
    """Import visible messages from a person-selected Kiro Crew export."""
    if file.suffix.casefold() != ".kcsession" or not all(map(_console_identifier, (workspace, project))):
        raise ValueError("expected a .kcsession file and stable workspace and project identifiers")
    with file.open("rb") as source:
        raw = source.read(16 * _MAX_RECORD_BYTES + 1)
    if len(raw) > 16 * _MAX_RECORD_BYTES:
        raise ValueError("export exceeds the import size limit")
    bundle = json.loads(raw)
    if not isinstance(bundle, dict) or bundle.get("bundle_version") != 2 or not isinstance(bundle.get("messages"), list):
        raise ValueError("expected Kiro Crew export version 2")
    if "layer_b" in bundle or "layer_b_kas" in bundle:
        raise ValueError("export the session with model context turned off")
    rows = []
    for index, row in enumerate(bundle["messages"]):
        if not isinstance(row, dict) or row.get("role") not in ("user", "assistant") or not isinstance(row.get("content"), str):
            raise ValueError("export contains an invalid visible message")
        phase = "person" if row["role"] == "user" else "agent"
        message = _message(f"kiro:{index}", phase, row["content"][:16_001], row.get("ts"))
        if message:
            rows.append(message)
    if not rows:
        raise ValueError("export contains no visible messages with timestamps")
    # The file does not identify the original chat. Its first timestamped
    # message identifies repeated exports of the same unedited conversation.
    anchor = rows[0]
    identifier = "kiro-" + _digest(f"{anchor['role']}:{anchor['occurredAt']}:{anchor['text']}").hex()[:48]
    rows.sort(key=lambda row: datetime.fromisoformat(row["occurredAt"].replace("Z", "+00:00")))
    return _send_kiro_rows(identifier, workspace, project, rows[0]["occurredAt"], rows[-1]["occurredAt"], rows, call,
                           title=_kiro_title(bundle.get("title")) or title)


def _send_kiro_rows(identifier, workspace, project, started, last, rows, call, *, title=None, clear_title=False):
    registration = {
        "operation": "archive", "workspaceId": workspace, "projectId": project,
        "providerSessionId": identifier, "startedAt": started, "lastActivityAt": last,
    }
    if title or clear_title:
        registration["title"] = title
    target = call(registration).get("target")
    if not _valid_target(target):
        raise ValueError("this project or thread is unavailable for import")
    totals = {"recorded": 0, "repeated": 0, "outsideHistory": 0}
    # shortcut: only the newest 20 rows are sent (also _kiro_snapshot's tail and the 40 confirmed
    # keys of a watch). A Crew chat that gains more than 20 visible messages between two polls
    # loses the older ones from the Console view. Lift all three together with a catch-up cursor.
    recent = rows[-20:]
    for index in range(0, len(recent), 2):
        messages = recent[index:index + 2]
        receipt = call({**target, "messages": messages})
        values = [receipt.get(key) for key in totals]
        if (receipt.get("sessionId") != target["sessionId"]
                or not all(type(value) is int and 0 <= value <= len(messages) for value in values)
                or sum(values) != len(messages)):
            raise ValueError("Kiro Crew conversation receipt is incomplete")
        for key, value in zip(totals, values):
            totals[key] += value
    return totals


class KiroWatchBindingChanged(ValueError):
    """A selected session no longer has the expected privacy or project scope."""


def _kiro_instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _kiro_snapshot(path: Path, expected_checkout: Path) -> tuple[str, str | None, list[dict[str, str]]]:
    """Read a persistent, local dashboard's atomically replaced chat snapshot."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("select a local Crew transcript file")
    with path.open("rb") as source:
        metadata = json.loads(source.readline(_MAX_RECORD_BYTES))
        root = metadata.get("project") if isinstance(metadata, dict) else None
        if (not isinstance(root, str) or not Path(root).is_absolute()
                or Path(root).resolve() != expected_checkout
                or metadata.get("_type") != "metadata" or metadata.get("memory_mode") != "persistent"
                or any(metadata.get(key) for key in ("linked_session_key", "executor", "app_agent_owner"))):
            raise KiroWatchBindingChanged("Crew transcript is outside the selected local persistent project")
        created = _timestamp(metadata.get("created_at"))
        if created is None:
            raise ValueError("Crew transcript is missing its creation identity")
        # Crew publishes whole snapshots. Read only the tail of long conversations.
        start = source.tell()
        tail = max(start, os.fstat(source.fileno()).st_size - 4 * _MAX_RECORD_BYTES)
        split_record = False
        if tail > start:
            source.seek(tail - 1)
            split_record = source.read(1) != b"\n"
        raw_tail = source.read(4 * _MAX_RECORD_BYTES)
        if split_record:
            raw_tail = raw_tail.partition(b"\n")[2]
        rows = []
        for raw in raw_tail.splitlines():
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            if (not isinstance(row, dict) or not isinstance(row.get("content"), str)
                    or row.get("role") not in ("user", "assistant")
                    or row.get("source_thread") != "dashboard" or row.get("source_user") != "dashboard"):
                continue
            if row["role"] == "assistant" and metadata.get("turn_in_flight_generation"):
                continue
            phase = "person" if row["role"] == "user" else "agent"
            key = _digest(f"{row.get('ts')}:{phase}:{row['content']}").hex()
            message = _message(f"kiro:{key}", phase, row["content"][:16_001], row.get("ts"))
            if message:
                rows.append(message)
    rows.sort(key=lambda row: _kiro_instant(row["occurredAt"]))
    # Same 20-message limit as _send_kiro_rows: older rows of a long gap between polls are not sent.
    return created, _kiro_title(metadata.get("title")), rows[-20:]


def _kiro_watch_dir(home: Path) -> Path:
    return home / ".agent-platform" / "thread-sync" / "kiro-crew"


def _kiro_transcript(home: Path, name: str) -> Path:
    if not re.fullmatch(r"dashboard_[A-Za-z0-9_-]{1,100}", name):
        raise ValueError("choose a Crew dashboard session")
    return Path(os.environ.get("KIROCREW_HOME") or home / ".kiro" / "crew") / "sessions" / (name + ".jsonl")


def _kiro_checkout(home: Path, project: str) -> Path:
    mapping = home / ".agent-platform" / "client" / "agent-work" / "projects.json"
    entries = json.loads(mapping.read_text(encoding="utf-8"))["projects"]
    folders = {Path(item["localPath"]).resolve() for item in entries if item["projectId"] == project}
    if len(folders) != 1:
        raise ValueError("link the Crew project's checkout to the computer first")
    return folders.pop()


def _enroll_kiro(home: Path, session: str, workspace: str, project: str, *, title: str | None = None) -> None:
    checkout = _kiro_checkout(home, project)
    created, _, _ = _kiro_snapshot(_kiro_transcript(home, session), checkout)
    path = _kiro_watch_dir(home) / (session + ".json")
    scope = {"created": created, "checkout": str(checkout), "workspaceId": workspace, "projectId": project}
    binding = {**scope, "after": datetime.now(UTC).isoformat()}
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not existing.get("paused") and all(existing.get(key) == value for key, value in scope.items()):
            binding = existing
    if title is not None:
        binding["fallbackTitle"] = title
    _write_json(path, binding)


def _sync_kiro_watches(home: Path, url: str, token: str) -> bool:
    directory = _kiro_watch_dir(home)
    watches = sorted(directory.glob("dashboard_*.json"))
    if not watches:
        return False
    projects = _request(url + "?discovery=1", token).get("projects", [])
    grants = {(item.get("workspaceId"), item.get("projectId")) for item in projects
              if isinstance(item, dict) and _console_identifier(item.get("workspaceId")) and _console_identifier(item.get("projectId"))}
    for watch in watches:
        try:
            binding = json.loads(watch.read_text(encoding="utf-8"))
            scope = (binding["workspaceId"], binding["projectId"])
            if scope not in grants or binding.get("paused") is True:
                continue
            try:
                checkout = _kiro_checkout(home, scope[1])
                if str(checkout) != binding["checkout"]:
                    raise KiroWatchBindingChanged("the computer's project folder changed")
                created, native_title, rows = _kiro_snapshot(_kiro_transcript(home, watch.stem), checkout)
                if binding["created"] != created:
                    raise KiroWatchBindingChanged("Crew transcript was replaced")
            except KiroWatchBindingChanged:
                _write_json(watch, {**binding, "paused": True})
                continue
            after = _kiro_instant(binding["after"])
            eligible = [row for row in rows if _kiro_instant(row["occurredAt"]) > after]
            seen = set(binding.get("confirmedKeys", []))
            pending = [row for row in eligible if row["key"] not in seen]
            title = native_title or _kiro_title(binding.get("fallbackTitle"))
            title_digest = _digest(title).hex() if title else None
            renamed = binding.get("titleDigest") != title_digest
            # Existing watches also need their name when the chat has not gained a message.
            if not pending and not (seen and renamed):
                continue
            last = eligible[-1]["occurredAt"] if eligible else created
            identifier = "kiro-watch-" + _digest(f"{watch.stem}:{created}").hex()[:48]
            _send_kiro_rows(identifier, *scope, created, last, pending, lambda body: _request(url, token, body),
                            title=title, clear_title=renamed and title is None)
            confirmed = list(dict.fromkeys([*binding.get("confirmedKeys", []), *(row["key"] for row in pending)]))
            _write_json(watch, {**binding, "confirmedKeys": confirmed[-40:], "titleDigest": title_digest})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return bool(grants)


def _import_kiro() -> int:
    import argparse
    from agent_identity import AgentIdentityError, AppAgentIdentity

    parser = argparse.ArgumentParser(description="Import an export or sync a selected local Kiro Crew chat.")
    parser.add_argument("file", nargs="?", type=Path)
    parser.add_argument("--watch", metavar="DASHBOARD_SESSION")
    parser.add_argument("--title", help="Name to show in Console when the selected chat has no native title.")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(sys.argv[2:])
    if (args.file is None) == (args.watch is None) or not all(map(_console_identifier, (args.workspace, args.project))):
        parser.error("select one session export or watch, and a valid project")
    if args.title is not None and not _kiro_title(args.title):
        parser.error("--title must be a single line of up to 200 printable characters")
    try:
        identity = AppAgentIdentity("kiro-crew")
        url = identity.identity().get("threadSyncUrl")
        if not isinstance(url, str) or not url.startswith("https://"):
            return 77
        token = identity.access_token()
        if args.watch:
            grants = _request(url + "?discovery=1", token).get("projects", [])
            if {"workspaceId": args.workspace, "projectId": args.project} not in grants:
                raise ValueError("enable Kiro Crew sync for this project first")
            _enroll_kiro(Path.home(), args.watch, args.workspace, args.project, title=_kiro_title(args.title))
            return 0
        result = import_kiro_bundle(args.file, args.workspace, args.project, lambda body: _request(url, token, body),
                                    title=_kiro_title(args.title))
    except (AgentIdentityError, OSError, ValueError):
        print("Kiro Crew setup failed. Check the selected chat, computer connection and project sync settings.", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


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


def main() -> int:
    utf8_streams()
    from agent_identity import AgentIdentityError, AppAgentIdentity

    if sys.argv[1:2] == ["kiro-crew"] and len(sys.argv) > 2:
        return _import_kiro()
    if len(sys.argv) != 2 or sys.argv[1] not in ("codex", "claude", "kiro-crew", "antigravity"):
        return 77
    provider = sys.argv[1]
    home = Path.home()
    identity = AppAgentIdentity(provider)
    try:
        config = identity.identity()
        url = config.get("threadSyncUrl")
        if not isinstance(url, str) or not url.startswith("https://"):
            return 77
        token = identity.access_token()
        if provider == "kiro-crew":
            return 0 if _sync_kiro_watches(home, url, token) else 77
        roster = _request(url, token)
    except (AgentIdentityError, OSError, ValueError):
        return 1
    targets = roster.get("sessions")
    if not isinstance(targets, list):
        return 77
    state_dir = home / ".agent-platform" / "thread-sync"
    discovery = state_dir / (_digest(f"{config['connectionId']}:archive").hex() + ".json")
    try:
        discovery_due = time.time() - discovery.stat().st_mtime >= 15
    except FileNotFoundError:
        discovery_due = True
    paths = _local_sessions(home, provider) if (targets and provider != "antigravity") or (provider == "codex" and discovery_due) else {}
    position = state_dir / (_digest(f"{config['connectionId']}:history").hex() + ".json")
    failed = False
    global _iteration_deadline
    deadline = _iteration_deadline = time.monotonic() + _ITERATION_SECONDS
    handled: set[str] = set()

    def sync_target(target: dict[str, str]) -> None:
        local_id = target["providerSessionId"]
        path = _antigravity_transcript(home, local_id) if provider == "antigravity" else paths.get(local_id)
        approved_snapshot = _approved_antigravity_snapshot(home, target, path) if provider == "antigravity" and path is not None else None
        if provider == "antigravity" and approved_snapshot is None:
            return
        key = _digest(f"{config['connectionId']}:{target['sessionId']}").hex()

        def deliver(body: dict[str, Any]) -> dict[str, Any]:
            if time.monotonic() >= deadline:
                raise TimeoutError("native sync iteration elapsed")
            return _request(url, token, body)

        checkpoint = state_dir / (key + ".json")
        if path is not None:
            sync_thread_target(path, checkpoint, target, deliver, provider=provider,
                               approved_snapshot=approved_snapshot)
        if provider == "codex" and roster.get("catalogLocation") is True:
            codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
            location = _codex_location(codex_home, target["providerSessionId"], path)
            receipt_file = state_dir / (key + ".location.json")
            checked = False
            if path and checkpoint.is_file():
                progress = json.loads(checkpoint.read_text(encoding="utf-8"))
                checked = progress.get("headerSeen") is True and progress.get("offset") == path.stat().st_size
            record = {"revision": target["revision"], "location": location, "historyChecked": checked}
            if location:
                try:
                    previous = json.loads(receipt_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    previous = None
                if previous != record:
                    answer = deliver({**target, "location": location, "historyChecked": checked})
                    if answer.get("sessionId") != target["sessionId"] or answer.get("location") != location:
                        raise ValueError("invalid catalog location receipt")
                    _write_json(receipt_file, record)

    for target in targets:
        if time.monotonic() >= deadline:
            break
        if not _valid_target(target):
            continue
        try:
            sync_target(target)
            handled.add(target["sessionId"])
        except (OSError, ValueError):
            failed = True
    more = False
    if provider == "codex" and discovery_due and time.monotonic() < deadline:
        try:
            more, target = _discover_codex(home, discovery, url, token, {
                item["providerSessionId"] for item in targets if _valid_target(item)
            }, paths)
            if target is not None:
                if target["providerSessionId"] not in paths:
                    paths = _local_sessions(home, provider)
                sync_target(target)
        except (OSError, ValueError):
            failed = True
    if roster.get("hasHistory") is True and time.monotonic() < deadline:
        try:
            target, after = _history_target(url, token, position, handled)
            try:
                if target is not None:
                    sync_target(target)
            except urllib.error.HTTPError as error:
                # A 4xx the Console will repeat forever must not pin the catalog on this target.
                if not _permanent_rejection(error):
                    raise
                failed = True
            # The cursor moves only after the target was delivered (or can never be). On a
            # network error or a 5xx the same target is offered again on the next run.
            _write_json(position, {"after": after})
        except (OSError, ValueError):
            failed = True
    if targets or more:
        return int(failed and not handled)
    return 1 if failed else 77


if __name__ == "__main__":
    raise SystemExit(main())
