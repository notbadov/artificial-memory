"""What the threads of Codex and Claude Code consumed, read from the apps' own logs.

The usage contract of Runtime 73 (shared/schemas/agent-usage.schema.json) takes one sample per
turn of a provider thread and snapshots of the provider's usage windows. This part of the
client reads them where the apps write them and sends them with the app's own agent session
to the Console (`agentUsageUrl` of the app's identity, next to `workSessionUrl`):

- Codex: `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`. `session_meta` names the thread and
  the CLI version, `turn_context` the model and the effort, `event_msg` `task_started` and
  `task_complete` (or `turn_aborted`) bound a turn, `token_count` carries the thread's running
  totals, the context window and the rate limits (primary and secondary windows, the plan,
  credits). The format is the one of codex-cli 0.133 to 0.163 (CODEX_VERIFIED, checked against
  real logs of 0.133, 0.145, 0.153, 0.155, 0.162.1 and 0.163); a thread written by the additional builds in CODEX_ADDITIONAL_BUILDS use the same usage records). Archived and
  compressed rollouts keep their checkpoint; forked transcripts skip inherited history. An unknown
  version is not read, and status.json says `codex_cli_unverified`.
- Claude Code: `~/.claude/projects/<slug>/<session>.jsonl`. A turn begins at a person's prompt
  and ends at the Stop hook's summary or at the next prompt; its assistant messages carry the
  model, the effort and `message.usage`. Claude Code 2.1 (CLAUDE_VERIFIED); another version is
  `claude_code_unverified`. The five-hour and seven-day windows are not in the transcript: the
  status line command (adapters/claude/scripts/usage_statusline.py) keeps what Claude Code
  shows it, and this file sends those observations. With an API key Claude Code shows none:
  that is "no data" in status.json, never a window used at zero.

What is never read or sent. A Codex record that carries text (a message, a reasoning summary,
a tool's arguments or output) is recognised by the type at its head and skipped unparsed; the
three records that carry text beside numbers (`session_meta`, `turn_context`,
`task_complete`) give their numbers and identifiers through a structural match of their keys,
which a string's contents cannot produce (an unescaped quote cannot occur inside a JSON
string). A Claude Code line is decoded as a whole by the JSON parser, its numbers and
identifiers are taken and the rest is dropped at once. Nothing but the contract's fields is
ever sent; the tests of the readers prove it with text planted in every record.

Incremental by file offset: the owner keeps gigabytes of threads, so a file is read once, from
where the last run stopped, at most READ_BUDGET_BYTES a run. On the first run the threads not
touched for BASELINE_SECONDS are taken as read; one of them that grows later is counted once
(its turns, not its text) to keep the turn numbers right. A thread the dispatcher launched is
not read: the dispatcher reports it from the provider's own stream (`dispatched.json`).

State, per app, under `~/.agent-platform/usage/<provider>/`, next to the work sessions:
`state.json` (offsets, the turn in progress, what waits to be sent) and `status.json` (what the
last run did, as codes and counts, never a path or a text). Standard library only; it never
fails a synchronization.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

USAGE_VERSION = 1
# The CLI versions whose logs this reader was checked against, as (major, minor) bounds.
CODEX_ADDITIONAL_BUILDS = {
    "0.166.0-alpha.5.1", "0.167.0-alpha.3.2", "0.167.0-alpha.4.1",
    "0.169.0-alpha.11.1", "0.169.0", "0.169.1", "0.171.0-alpha.13",
}
CODEX_VERIFIED = ((0, 133), (0, 163))
CLAUDE_VERIFIED = ((2, 1), (2, 1))
READERS = {"codex": "codex-rollout-v1", "claude": "claude-transcript-v1"}
# At most this much is read per app and run; the rest is read by the next run.
READ_BUDGET_BYTES = 64 * 1024 * 1024
# On the first run, threads untouched for this long are taken as read.
BASELINE_SECONDS = 86_400
# A Claude Code turn still open in a file untouched for this long is closed: its thread ended
# without the Stop hook (the app was closed, the hook was not installed).
IDLE_TURN_SECONDS = 1_800
# A thread Runtime does not know (no work session reported it) is tried again for this long.
PENDING_SECONDS = 7 * 86_400
MAX_PENDING_SAMPLES = 2_000
MAX_SAMPLES_PER_BATCH = 200
MAX_SNAPSHOTS_PER_BATCH = 50
MAX_STATUSLINE_OBSERVATIONS = 50
MAX_BATCHES_PER_RUN = 40
TIMEOUT_SECONDS = 15
MAX_COUNT = 1_000_000_000_000
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}$")
CODE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
THREAD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
VERSION = re.compile(r"^(\d+)\.(\d+)(?:\.\d+)?(?:[-+][0-9A-Za-z.-]{0,40})?$")
# The head of a Codex record: when, what kind, and for an event or an item its own type.
CODEX_HEAD = re.compile(
    r'^\{"timestamp":"([0-9T:.+Z-]{10,40})",(?:"ordinal":\d+,)?"type":"([a-z_]{1,40})"'
    r'(?:,"payload":\{"type":"([a-z_]{1,40})")?')
# The Codex items that are a tool call; counted from the head, never parsed.
CODEX_TOOL_ITEMS = frozenset({"function_call", "custom_tool_call", "local_shell_call", "web_search_call",
                              "tool_search_call", "mcp_tool_call"})
CODEX_TURN_END = frozenset({"task_complete", "turn_aborted"})
CODEX_USAGE_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
                    "reasoning_output_tokens", "total_tokens")


# --- small helpers -------------------------------------------------------------------------

def usage_root(home: Path, provider: str | None = None) -> Path:
    root = home / ".agent-platform" / "usage"
    return root / provider if provider else root


def dispatched_path(home: Path) -> Path:
    """The threads the work dispatcher launched and reports itself (agent_work_dispatcher.py)."""
    return usage_root(home) / "dispatched.json"


def statusline_path(home: Path) -> Path:
    """What Claude Code's status line showed (adapters/claude/scripts/usage_statusline.py)."""
    return usage_root(home, "claude") / "statusline.json"


def _write_private(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        staged.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.chmod(staged, 0o600)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_COUNT else 0


def _code(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    lowered = value.strip().lower()
    return lowered if CODE.fullmatch(lowered) else None


def _model(value: Any) -> str | None:
    return value if isinstance(value, str) and MODEL_NAME.fullmatch(value) else None


def verified(version: str | None, bounds: tuple[tuple[int, int], tuple[int, int]]) -> bool:
    match = VERSION.fullmatch(version or "")
    if not match:
        return False
    current = (int(match.group(1)), int(match.group(2)))
    return bounds[0] <= current <= bounds[1]


def verified_reader(provider: str, version: str | None) -> bool:
    if provider == "codex":
        return version in CODEX_ADDITIONAL_BUILDS or verified(version, CODEX_VERIFIED)
    return verified(version, CLAUDE_VERIFIED)


def _field(line: str, key: str) -> Any:
    """The first value of `key` as a key of the record's structure, never inside a string.

    A quote inside a JSON string is always escaped, so `{"key":` or `,"key":` with a bare quote
    is structure. Only scalars: a string, a number, true, false, null."""
    match = re.search(r'[{,]"' + re.escape(key) + r'":("(?:[^"\\]|\\.){0,400}"|-?\d+(?:\.\d+)?|true|false|null)',
                      line)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except ValueError:
        return None


def _tokens(value: Any) -> dict[str, int]:
    source = value if isinstance(value, dict) else {}
    return {key: _count(source.get(key)) for key in CODEX_USAGE_KEYS}


def _limit_window(minutes: Any, limit_id: Any) -> str | None:
    if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes <= 0:
        return None
    name = {300: "five_hour", 10_080: "weekly"}.get(minutes, f"window_{minutes}m")
    prefix = _code(limit_id)
    return name if prefix in (None, "codex") else _code(f"{prefix}_{name}"[:64])


def _snapshot(window: str, observed_at: str, used: Any, resets: Any, plan: Any) -> dict[str, Any] | None:
    if not isinstance(used, (int, float)) or isinstance(used, bool) or not 0 <= used <= 1000:
        return None
    resets_at = _iso(resets) if isinstance(resets, (int, float)) and not isinstance(resets, bool) and resets > 0 else None
    return {"window": window, "observedAt": observed_at, "usedPercent": float(used), "resetsAt": resets_at,
            "planKind": _code(plan)}


def codex_limits(rate_limits: Any, observed_at: str) -> list[dict[str, Any]]:
    """The windows of one `token_count`'s rate limits; nothing for a window it does not name."""
    if not isinstance(rate_limits, dict):
        return []
    plan = rate_limits.get("plan_type")
    found = []
    for side in ("primary", "secondary"):
        window = rate_limits.get(side)
        if not isinstance(window, dict):
            continue
        name = _limit_window(window.get("window_minutes"), rate_limits.get("limit_id"))
        snapshot = _snapshot(name, observed_at, window.get("used_percent"), window.get("resets_at"), plan) if name else None
        if snapshot:
            found.append(snapshot)
    credits = rate_limits.get("credits")
    if isinstance(credits, dict) and credits.get("has_credits") is True and not credits.get("unlimited"):
        try:
            balance = float(credits.get("balance"))
        except (TypeError, ValueError):
            balance = None
        if balance is not None:
            # A balance has no share used; its remaining credits are what it says.
            found.append({"window": "credits", "observedAt": observed_at, "usedPercent": 0.0, "resetsAt": None,
                          "planKind": _code(plan), "creditsRemaining": balance, "creditsUnit": "credits"})
    return found


# --- Codex ---------------------------------------------------------------------------------

def codex_root(home: Path) -> Path:
    return Path(os.environ.get("CODEX_HOME") or home / ".codex") / "sessions"


def codex_files(root: Path) -> list[Path]:
    # A move to the archive or compression preserves a rollout's identity. Prefer
    # the active, plain copy when both exist during a move.
    found = {}
    for folder, pattern in ((root, "*/*/*/rollout-*"), (root.parent / "archived_sessions", "rollout-*")):
        for path in sorted(folder.glob(pattern)):
            name = path.name.removesuffix(".zst")
            if re.fullmatch(r"rollout-\d{4}-\d{2}-\d{2}T[0-9-]+-[0-9a-fA-F-]{36}\.jsonl", name) and not path.is_symlink():
                found.setdefault(name, path)
    return [found[name] for name in sorted(found)]


def _file_key(provider: str, root: Path, path: Path) -> str:
    if provider == "codex":
        name = path.name.removesuffix(".zst")
        # Keep the keys written for active files by previous clients.
        if path.parent != root.parent / "archived_sessions":
            relative = path.relative_to(root).with_name(name).as_posix()
        else:
            relative = "/".join([*name[8:18].split("-"), name])
    else:
        relative = path.relative_to(root).as_posix()
    return hashlib.sha256(relative.encode("utf-8")).hexdigest()[:32]


class PackedUsageUnavailable(OSError):
    pass


@contextmanager
def _open_rollout(path: Path):
    if path.suffix != ".zst":
        with path.open("rb") as stream:
            yield stream
        return
    try:
        from compression import zstd
    except ImportError:
        try:
            from backports import zstd
        except ImportError:
            raise PackedUsageUnavailable("zstd_unavailable") from None
    try:
        with zstd.open(path, mode="rb") as stream:
            yield stream
    except (zstd.ZstdError, EOFError) as error:
        raise OSError("invalid_compressed_rollout") from error


def new_codex_state() -> dict[str, Any]:
    return {"offset": 0, "turns": 0, "thread": None, "version": None, "model": None, "effort": None,
            "base": _tokens(None), "total": _tokens(None), "context": None, "window": None, "open": None}


def codex_line(state: dict[str, Any], line: str, emit: Callable[[dict[str, Any]], None],
               observe: Callable[[dict[str, Any]], None]) -> str | None:
    """Take one record of a rollout. Returns a code when the file cannot be read further."""
    head = CODEX_HEAD.match(line)
    if not head:
        return None
    timestamp, kind, sub = head.group(1), head.group(2), head.group(3)
    boundary = state.get("historyStart")
    if boundary is not None:
        ordinal = _field(line[:120], "ordinal")
        if not isinstance(ordinal, int):
            return "codex_history_boundary_unreadable"
        if ordinal < boundary:
            return None
        del state["historyStart"]
    if kind == "session_meta":
        if state["thread"] is None:
            thread = _field(line, "id")
            version = _field(line, "cli_version")
            state["version"] = version if isinstance(version, str) else None
            if not verified_reader("codex", state["version"]):
                return "codex_cli_unverified"
            if not isinstance(thread, str) or not THREAD.fullmatch(thread):
                return "codex_thread_unreadable"
            if state.get("expectedThread", thread) != thread:
                return "codex_thread_mismatch"
            boundary = _field(line, "subagent_history_start_ordinal")
            if isinstance(boundary, int) and boundary > 0:
                state["historyStart"] = boundary
            elif _field(line, "forked_from_id") and state["version"] in CODEX_ADDITIONAL_BUILDS:
                return "codex_history_boundary_unreadable"
            state["thread"] = thread
        return None
    if state["thread"] is None:
        # Nothing is read before the thread is named: a file that does not start with it is foreign.
        return "codex_thread_unreadable"
    if kind == "turn_context":
        state["model"] = _model(_field(line, "model")) or state["model"]
        state["effort"] = _code(_field(line, "effort")) or state["effort"]
    elif kind == "compacted":
        _codex_open(state, timestamp)["compactions"] += 1
    elif kind == "response_item":
        if sub in CODEX_TOOL_ITEMS:
            _codex_open(state, timestamp)["tools"] += 1
    elif kind == "event_msg":
        if sub == "task_started":
            state["open"] = {"tools": 0, "compactions": 0, "startedAt": timestamp}
        elif sub == "context_compacted":
            _codex_open(state, timestamp)["compactions"] += 1
        elif sub == "token_count":
            try:
                payload = json.loads(line).get("payload") or {}
            except ValueError:
                return None
            info = payload.get("info")
            if isinstance(info, dict):
                state["total"] = _tokens(info.get("total_token_usage"))
                last = _tokens(info.get("last_token_usage"))
                state["context"] = last["total_tokens"] or None
                window = info.get("model_context_window")
                state["window"] = _count(window) or state["window"]
            for snapshot in codex_limits(payload.get("rate_limits"), timestamp):
                observe(snapshot)
        elif sub in CODEX_TURN_END:
            duration = _field(line, "duration_ms")
            _codex_close(state, timestamp, duration if isinstance(duration, int) else None, emit)
    return None


def _codex_open(state: dict[str, Any], timestamp: str) -> dict[str, Any]:
    if state["open"] is None:
        state["open"] = {"tools": 0, "compactions": 0, "startedAt": timestamp}
    return state["open"]


def _codex_close(state: dict[str, Any], timestamp: str, duration: int | None,
                 emit: Callable[[dict[str, Any]], None]) -> None:
    turn = _codex_open(state, timestamp)
    total, base = state["total"], state["base"]
    # The thread's totals only grow; a thread whose totals began again (a new process) counts from zero.
    delta = ({key: total[key] for key in total} if any(total[key] < base[key] for key in total)
             else {key: total[key] - base[key] for key in total})
    state["base"], state["open"] = dict(total), None
    index = state["turns"]
    state["turns"] += 1
    if duration is None:
        started, ended = _epoch(turn["startedAt"]), _epoch(timestamp)
        duration = int((ended - started) * 1000) if started is not None and ended is not None and ended >= started else None
    if state["model"] is None:
        return
    cached, written = delta["cached_input_tokens"], delta["cache_write_input_tokens"]
    emit({
        "providerSessionId": state["thread"], "turnIndex": index, "occurredAt": timestamp,
        "model": state["model"], "effort": state["effort"],
        # OpenAI counts cached input inside input_tokens; the contract counts it apart.
        "inputTokens": max(0, delta["input_tokens"] - cached - written),
        "cacheReadTokens": cached, "cacheWriteTokens": written,
        # Reasoning is part of the output in Codex's numbers and is named apart too.
        "outputTokens": delta["output_tokens"], "reasoningTokens": delta["reasoning_output_tokens"],
        "cost": None, "durationMs": _count(duration) if duration is not None else None,
        "toolCalls": turn["tools"], "contextCompactions": turn["compactions"],
        "contextTokens": state["context"], "contextWindowTokens": state["window"],
    })


def codex_replay(path: Path, end: int) -> dict[str, Any]:
    """The state of a thread taken as read on the first run, up to `end`, for when it grows:
    its turns, model, effort and running totals, so that its next turn is numbered and counted
    right. The same reading as ever, with nothing emitted."""
    state = new_codex_state()
    read = 0
    with _open_rollout(path) as handle:
        for raw in handle:
            read += len(raw)
            if read > end:
                break
            if codex_line(state, raw.decode("utf-8", errors="replace"), lambda sample: None, lambda snapshot: None):
                break
    state["offset"] = end
    return state


# --- Claude Code ---------------------------------------------------------------------------

def claude_root(home: Path) -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "projects"


def claude_files(root: Path) -> list[Path]:
    # The session files only; a subagent's own file (<session>/subagents/...) is deeper.
    return sorted(root.glob("*/*.jsonl")) if root.is_dir() else []


def new_claude_state() -> dict[str, Any]:
    return {"offset": 0, "turns": 0, "thread": None, "version": None, "open": None, "effort": None}


def _claude_prompt(record: dict[str, Any]) -> bool:
    """Whether a user record is a person's prompt, which begins a turn (not a tool's result)."""
    if record.get("isMeta") or record.get("isCompactSummary"):
        return False
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return False
    content = (record.get("message") or {}).get("content") if isinstance(record.get("message"), dict) else None
    if isinstance(content, list):
        return not any(isinstance(item, dict) and item.get("type") == "tool_result" for item in content)
    return isinstance(content, str)


def claude_line(state: dict[str, Any], line: str, emit: Callable[[dict[str, Any]], None]) -> str | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("isSidechain") is True:
        return None
    version = record.get("version")
    if isinstance(version, str):
        state["version"] = version
        if not verified(version, CLAUDE_VERIFIED):
            return "claude_code_unverified"
    thread = record.get("sessionId")
    if isinstance(thread, str) and state["thread"] is None:
        if not THREAD.fullmatch(thread):
            return "claude_thread_unreadable"
        state["thread"] = thread
    kind, timestamp = record.get("type"), record.get("timestamp")
    if not isinstance(timestamp, str) or _epoch(timestamp) is None:
        return None
    if kind == "user":
        if record.get("isCompactSummary"):
            _claude_open(state, timestamp)["compactions"] += 1
        elif _claude_prompt(record):
            claude_close(state, emit)
            state["open"] = _claude_turn(timestamp)
    elif kind == "assistant":
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        turn = _claude_open(state, timestamp)
        model = _model(message.get("model"))
        if model and not model.startswith("<"):
            turn["model"] = model
        effort = _code(record.get("effort"))
        if effort:
            turn["effort"] = state["effort"] = effort
        identifier = message.get("id") if isinstance(message.get("id"), str) else f"line-{len(turn['usage'])}"
        usage = message.get("usage")
        if isinstance(usage, dict):
            details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
            # A message written in several records repeats its usage: the last one counts.
            turn["usage"][identifier[:120]] = [
                _count(usage.get("input_tokens")), _count(usage.get("cache_read_input_tokens")),
                _count(usage.get("cache_creation_input_tokens")), _count(usage.get("output_tokens")),
                _count(details.get("thinking_tokens")),
            ]
            turn["last"] = identifier[:120]
        content = message.get("content")
        if isinstance(content, list):
            turn["tools"] += sum(1 for item in content if isinstance(item, dict) and item.get("type") == "tool_use")
        turn["endedAt"] = timestamp
    elif kind == "system":
        subtype = record.get("subtype")
        if subtype == "compact_boundary":
            _claude_open(state, timestamp)["compactions"] += 1
        elif subtype == "stop_hook_summary":
            claude_close(state, emit)
    return None


def _claude_turn(timestamp: str) -> dict[str, Any]:
    return {"startedAt": timestamp, "endedAt": timestamp, "model": None, "effort": None, "usage": {},
            "last": None, "tools": 0, "compactions": 0}


def _claude_open(state: dict[str, Any], timestamp: str) -> dict[str, Any]:
    if state["open"] is None:
        state["open"] = _claude_turn(timestamp)
    return state["open"]


def claude_close(state: dict[str, Any], emit: Callable[[dict[str, Any]], None]) -> None:
    turn, state["open"] = state["open"], None
    if turn is None or not turn["usage"]:
        # A prompt that reached no model (a command, an interrupted start) is no turn.
        return
    index = state["turns"]
    state["turns"] += 1
    model = turn["model"]
    if model is None or state["thread"] is None:
        return
    sums = [sum(values[position] for values in turn["usage"].values()) for position in range(5)]
    last = turn["usage"].get(turn["last"]) if turn["last"] else None
    started, ended = _epoch(turn["startedAt"]), _epoch(turn["endedAt"])
    emit({
        "providerSessionId": state["thread"], "turnIndex": index, "occurredAt": turn["endedAt"],
        "model": model, "effort": turn["effort"] or state["effort"],
        "inputTokens": sums[0], "cacheReadTokens": sums[1], "cacheWriteTokens": sums[2],
        "outputTokens": sums[3], "reasoningTokens": sums[4],
        # Claude Code writes no price into its transcript; an unpriced turn says so by its null.
        "cost": None,
        "durationMs": int((ended - started) * 1000) if started is not None and ended is not None and ended >= started else None,
        "toolCalls": turn["tools"], "contextCompactions": turn["compactions"],
        "contextTokens": (last[0] + last[1] + last[2]) if last else None, "contextWindowTokens": None,
    })


def claude_replay(path: Path, end: int) -> dict[str, Any]:
    """The state of a Claude Code thread up to `end` (see codex_replay)."""
    state = new_claude_state()
    read = 0
    with path.open("rb") as handle:
        for raw in handle:
            read += len(raw)
            if read > end:
                break
            claude_line(state, raw.decode("utf-8", errors="replace"), lambda sample: None)
    state["offset"] = end
    return state


def statusline_snapshots(home: Path) -> tuple[list[tuple[str, dict[str, Any]]], str]:
    """The windows Claude Code's status line showed, each with the thread it showed them in,
    and whether there were any: "reported", or "no_data" (an API key, or no status line yet)."""
    value = _read(statusline_path(home))
    observations = value.get("observations") if isinstance(value.get("observations"), list) else []
    found: list[tuple[str, dict[str, Any]]] = []
    for item in observations[-MAX_STATUSLINE_OBSERVATIONS:]:
        if not isinstance(item, dict) or not isinstance(item.get("thread"), str) or not THREAD.fullmatch(item["thread"]):
            continue
        observed = item.get("observedAt")
        windows = item.get("rateLimits")
        if not isinstance(observed, str) or not isinstance(windows, dict):
            continue
        for source, window in (("five_hour", "five_hour"), ("seven_day", "weekly"), ("seven_day_opus", "weekly_opus")):
            entry = windows.get(source)
            if isinstance(entry, dict):
                snapshot = _snapshot(window, observed, entry.get("usedPercent"), entry.get("resetsAt"), None)
                if snapshot:
                    found.append((item["thread"], snapshot))
    # The newest event decides: windows shown now, or none (an API key shows none at all).
    return found, "reported" if value.get("rateLimits") == "present" else "no_data"


# --- the run -------------------------------------------------------------------------------

class UsageSender:
    """POST {threadId, samples, limitSnapshots} with the app's agent session; (status, body)."""

    def __init__(self, identity: Any, url: str) -> None:
        self.identity, self.url = identity, url

    def _post(self, token: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        from release_transport import open_credential_request

        request = urllib.request.Request(
            self.url, data=json.dumps(payload, separators=(",", ":")).encode("utf-8"), method="POST",
            headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
        )
        try:
            with open_credential_request(request, timeout=TIMEOUT_SECONDS) as response:
                return response.status, json.loads(response.read(65_536).decode("utf-8") or "{}")
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read(4096).decode("utf-8") or "{}")
            except ValueError:
                body = {}
            return error.code, body if isinstance(body, dict) else {}

    def __call__(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, body = self._post(self.identity.access_token(), payload)
        if status == 401:
            status, body = self._post(self.identity.access_token(force_refresh=True), payload)
        return status, body


def file_thread(provider: str, path: Path) -> str:
    """The thread a file is named after: `rollout-<time>-<id>.jsonl`, `<id>.jsonl`."""
    return path.name.removesuffix(".zst").removesuffix(".jsonl")[-36:] if provider == "codex" else path.stem


def _dispatched(home: Path, provider: str) -> set[str]:
    sessions = _read(dispatched_path(home)).get(provider)
    return set(sessions) if isinstance(sessions, dict) else set()


def _note(status: dict[str, Any], code: str) -> None:
    status["codes"][code] = status["codes"].get(code, 0) + 1


def _read_file(provider: str, path: Path, entry: dict[str, Any], budget: int, now: float,
               emit: Callable[[dict[str, Any]], None], observe: Callable[[dict[str, Any]], None],
               status: dict[str, Any], queue_full: Callable[[], bool]) -> int:
    """Read what was added to one file since its offset; the bytes read."""
    used = 0
    with _open_rollout(path) as handle:
        handle.seek(entry["offset"])
        while used < budget and not queue_full():
            raw = handle.readline()
            if not raw and path.suffix == ".zst":
                entry["packedSize"] = path.stat().st_size
            if not raw or not raw.endswith(b"\n"):
                # The app is writing this line now: it is read whole by the next run.
                break
            used += len(raw)
            line = raw.decode("utf-8", errors="replace")
            code = (codex_line(entry, line, emit, observe) if provider == "codex"
                    else claude_line(entry, line, emit))
            if code:
                entry["code"] = code
                _note(status, code)
                if entry.get("version") and code.endswith("_unverified"):
                    status["unverifiedVersions"] = sorted({*status["unverifiedVersions"], str(entry["version"])[:40]})
                return used
            entry["offset"] += len(raw)
    if provider == "claude" and not queue_full() and entry["open"] is not None and now - path.stat().st_mtime > IDLE_TURN_SECONDS:
        claude_close(entry, emit)
    return used


def read_provider(provider: str, home: Path, state: dict[str, Any], status: dict[str, Any], now: float) -> None:
    """Read every file of one app as far as the budget goes; samples and snapshots go to pending."""
    files = state.setdefault("files", {})
    pending = state.setdefault("pending", {})
    state.setdefault("startedAt", now)
    skip = _dispatched(home, provider)
    budget = READ_BUDGET_BYTES
    root = codex_root(home) if provider == "codex" else claude_root(home)
    paths = codex_files(root) if provider == "codex" else claude_files(root)
    indexed = {_file_key(provider, root, path): path for path in paths}
    for key, path in indexed.items():
        packed = path.suffix == ".zst"
        try:
            stat = path.stat()
        except OSError:
            continue
        entry = files.get(key)
        if entry is None:
            entry = new_codex_state() if provider == "codex" else new_claude_state()
            if stat.st_mtime < state["startedAt"] - BASELINE_SECONDS:
                # Taken as read: the owner's history is not read again for analytics it predates.
                if packed:
                    entry["ignoreBefore"] = state["startedAt"]
                else:
                    entry.update({"offset": stat.st_size, "baseline": True})
            files[key] = entry
        if provider == "codex":
            entry["expectedThread"] = file_thread(provider, path)
        if str(entry.get("code", "")).endswith("_unverified") and verified_reader(provider, entry.get("version")):
            # A reader that learned this version reads on from where it stopped.
            del entry["code"]
            if provider == "codex" and entry["offset"] and not entry.get("thread"):
                entry["baseline"] = True
        if entry.get("code") or entry.get("thread") in skip or file_thread(provider, path) in skip:
            status["files"]["skipped"] += 1
            continue
        if not packed and stat.st_size < entry["offset"]:
            # The file was rewritten: it is read again from its start.
            entry.clear()
            entry.update(new_codex_state() if provider == "codex" else new_claude_state())
        def queue_full(entry: dict[str, Any] = entry) -> bool:
            queued = pending.get(entry.get("thread"))
            return bool(queued and len(queued["samples"]) >= MAX_PENDING_SAMPLES)

        if queue_full():
            _note(status, "pending_full")
            continue
        if (packed and stat.st_size == entry.get("packedSize")) or (not packed and stat.st_size == entry["offset"]):
            if provider == "claude" and entry.get("open") is not None and now - stat.st_mtime > IDLE_TURN_SECONDS:
                claude_close(entry, lambda sample: _pend(pending, sample["providerSessionId"], sample, None, now))
            continue
        if budget <= 0:
            _note(status, "read_budget_reached")
            break
        try:
            if entry.get("baseline"):
                replayed = (codex_replay if provider == "codex" else claude_replay)(path, entry["offset"])
                entry.clear()
                entry.update(replayed)
                if provider == "codex" and not verified_reader("codex", entry["version"]):
                    entry["code"] = "codex_cli_unverified"
                    _note(status, entry["code"])
                    continue
                if entry.get("thread") in skip:
                    continue

            def emit(sample: dict[str, Any], entry: dict[str, Any] = entry) -> None:
                if entry.get("ignoreBefore") and (_epoch(sample["occurredAt"]) or 0) < entry["ignoreBefore"]:
                    return
                _pend(pending, sample["providerSessionId"], sample, None, now)

            def observe(snapshot: dict[str, Any], entry: dict[str, Any] = entry) -> None:
                if entry.get("ignoreBefore") and (_epoch(snapshot["observedAt"]) or 0) < entry["ignoreBefore"]:
                    return
                if entry.get("thread"):
                    _pend(pending, entry["thread"], None, snapshot, now)

            budget -= _read_file(provider, path, entry, budget, now, emit, observe, status, queue_full)
            status["files"]["read"] += 1
        except PackedUsageUnavailable:
            _note(status, "zstd_unavailable")
        except OSError:
            _note(status, "file_unreadable")
    for key in files.keys() - indexed.keys():
        # A thread the app removed: nothing more can be read from it.
        del files[key]


def _pend(pending: dict[str, Any], thread: str, sample: dict[str, Any] | None,
          snapshot: dict[str, Any] | None, now: float) -> None:
    entry = pending.setdefault(thread, {"samples": [], "limitSnapshots": [], "since": now})
    if sample is not None:
        entry["samples"].append(sample)
    if snapshot is not None:
        # Of each window only its newest observation waits: the history between is not kept.
        entry["limitSnapshots"] = [item for item in entry["limitSnapshots"] if item["window"] != snapshot["window"]]
        entry["limitSnapshots"].append(snapshot)


def send_pending(state: dict[str, Any], status: dict[str, Any], send: Callable[[dict[str, Any]], tuple[int, dict]],
                 now: float) -> None:
    pending = state.get("pending", {})
    batches = 0
    # A backlog of unknown threads must not consume every delivery slot forever.
    for thread in sorted(pending, key=lambda name: (pending[name].get("lastTriedAt", 0), pending[name].get("since", now))):
        entry = pending[thread]
        batch_size = entry.get("batchSize", MAX_SAMPLES_PER_BATCH)
        while (entry["samples"] or entry["limitSnapshots"]) and batches < MAX_BATCHES_PER_RUN:
            samples = entry["samples"][:batch_size]
            # The thread is named once, by the batch; the Console binds every sample to it.
            sent_samples = [{key: value for key, value in sample.items() if key != "providerSessionId"}
                            for sample in samples]
            snapshots = entry["limitSnapshots"][:min(batch_size, MAX_SNAPSHOTS_PER_BATCH)]
            if samples and batch_size < MAX_SAMPLES_PER_BATCH:
                snapshots = []
            payload: dict[str, Any] = {"threadId": thread}
            if samples:
                payload["samples"] = sent_samples
            if snapshots:
                payload["limitSnapshots"] = snapshots
            batches += 1
            entry["lastTriedAt"] = now
            try:
                code, _ = send(payload)
            except (OSError, urllib.error.URLError, TimeoutError):
                _note(status, "network_unreachable")
                return
            except Exception as error:  # noqa: BLE001 - the identity's own refusal has a stable code
                reason = error.args[0] if type(error).__name__ == "AgentIdentityError" and error.args else type(error).__name__
                _note(status, f"identity:{reason}"[:120])
                return
            if code == 200:
                entry["samples"] = entry["samples"][len(samples):]
                entry["limitSnapshots"] = entry["limitSnapshots"][len(snapshots):]
                status["sent"]["samples"] += len(samples)
                status["sent"]["limitSnapshots"] += len(snapshots)
                batch_size = MAX_SAMPLES_PER_BATCH
                entry.pop("batchSize", None)
                continue
            if code == 404:
                # No work session of this agent names the thread yet (its hook did not report it).
                _note(status, "thread_unknown")
                if now - entry.get("since", now) > PENDING_SECONDS:
                    _note(status, "thread_unknown_dropped")
                    entry["samples"], entry["limitSnapshots"] = [], []
                break
            if code in (400, 409, 413):
                # Runtime rolls the whole request back. Isolate one bad observation
                # so it cannot discard its neighbours or prevent later turns arriving.
                count = len(samples) + len(snapshots)
                if count > 1:
                    batch_size = max(1, min(batch_size // 2, count // 2))
                    entry["batchSize"] = batch_size
                    continue
                _note(status, "usage_conflict" if code == 409 else "usage_invalid")
                entry["samples"] = entry["samples"][len(samples):]
                entry["limitSnapshots"] = entry["limitSnapshots"][len(snapshots):]
                batch_size = MAX_SAMPLES_PER_BATCH
                entry.pop("batchSize", None)
                continue
            if code == 403:
                _note(status, "agent_mismatch")
                entry["samples"], entry["limitSnapshots"] = [], []
                break
            _note(status, f"http_{code}")
            return
    for thread in [name for name, entry in pending.items() if not entry["samples"] and not entry["limitSnapshots"]]:
        del pending[thread]


def run_provider(provider: str, home: Path, *, identity: Any = None,
                 send: Callable[[dict[str, Any]], tuple[int, dict]] | None = None,
                 now: float | None = None) -> dict[str, Any]:
    """One app: read its new turns and send what waits. Returns the status written."""
    now = time.time() if now is None else now
    root = usage_root(home, provider)
    status: dict[str, Any] = {
        "version": USAGE_VERSION, "provider": provider, "reader": READERS[provider], "checkedAt": _iso(now),
        "verifiedVersions": "-".join(".".join(map(str, bound)) for bound in
                                     (CODEX_VERIFIED if provider == "codex" else CLAUDE_VERIFIED)),
        **({"verifiedBuilds": sorted(CODEX_ADDITIONAL_BUILDS)} if provider == "codex" else {}),
        "codes": {}, "unverifiedVersions": [], "files": {"read": 0, "skipped": 0},
        "sent": {"samples": 0, "limitSnapshots": 0}, "pending": {"threads": 0, "samples": 0},
    }
    if send is None:
        url = str((identity.recorded() or {}).get("agentUsageUrl", "")) if identity is not None else ""
        if not url.startswith("https://"):
            # A service that names no address takes no usage: nothing is read, so nothing is lost.
            _note(status, "usage_url_missing")
            _write_private(root / "status.json", status)
            return status
        send = UsageSender(identity, url)
    state = _read(root / "state.json")
    if state.get("version") != USAGE_VERSION:
        state = {"version": USAGE_VERSION}
    read_provider(provider, home, state, status, now)
    if provider == "claude":
        snapshots, status["limits"] = statusline_snapshots(home)
        sent = state.setdefault("sentLimits", [])
        for thread, snapshot in snapshots:
            identity_key = f"{snapshot['window']}@{snapshot['observedAt']}"
            if identity_key not in sent:
                _pend(state.setdefault("pending", {}), thread, None, snapshot, now)
                sent.append(identity_key)
        state["sentLimits"] = sent[-4 * MAX_STATUSLINE_OBSERVATIONS:]
    send_pending(state, status, send, now)
    pending = state.get("pending", {})
    status["pending"] = {"threads": len(pending), "samples": sum(len(item["samples"]) for item in pending.values())}
    _write_private(root / "state.json", state)
    _write_private(root / "status.json", status)
    return status


def report_agent_usage(home: Path | None = None) -> dict[str, Any]:
    """Each app with an agent on this computer: what its threads consumed. Never raises."""
    home = home or Path.home()
    report: dict[str, Any] = {}
    for provider in READERS:
        try:
            from agent_identity import AppAgentIdentity  # noqa: PLC0415 - the client's own module
            identity = AppAgentIdentity(provider, home=home)
            if not (identity.recorded() or {}).get("participantId"):
                continue
            status = run_provider(provider, home, identity=identity)
            report[provider] = {"codes": status["codes"], "sent": status["sent"]}
        except Exception as error:  # noqa: BLE001 - usage never fails a synchronization
            report[provider] = {"codes": {f"unexpected:{type(error).__name__}"[:120]: 1}}
            try:
                _write_private(usage_root(home, provider) / "status.json", {
                    "version": USAGE_VERSION, "provider": provider, "checkedAt": _iso(time.time()),
                    "codes": report[provider]["codes"]})
            except OSError:
                pass
    return report
