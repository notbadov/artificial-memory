"""The platform's hooks in ZCode's config.json, read, placed and taken out in one place.

ZCode keeps its hooks in `~/.zcode/cli/config.json` under `hooks.events.<Event>`: a list of
groups, each with a list `hooks` of entries. The runner is off until `hooks.enabled` is true.
The platform's entries are `type: "process"` entries whose argument vector names a script
under `~/.zcode/agent-platform/scripts/` (adapters/zcode/install.py writes them).

Both the ZCode adapter of a release (adapters/zcode/install.py: installation and
`--uninstall`) and the managed client's disconnect (sync_disconnect.py) use this file, a part of
the client (sync_client.MANAGED_CLIENT_PARTS) that imports nothing of it, the standard library
only.

What belongs to the person stays exactly as it is: their entries, their groups (an empty one
too), their events and every other key of the file. The platform takes out only its own
entries, a group or an event only when its removal emptied it, and `hooks.enabled` only when
the platform's receipt says the platform switched it on and it is still on. A file whose
content would not change is never written.

The runner switch. `hooks.enabled` is global: switching it on runs every hook in the file.
The platform switches it on only when that starts nothing but the platform's hooks: the key is
absent and the file has no hook of the person's. A person's `false`, any other value they set,
or an absent key beside hooks of theirs that have never run is their decision and is kept; the
platform's entries are placed anyway and wait for the person's switch, and the hook inventory
reports ZCode's hooks as off (agent_platform_core.hook_inventory, `disabled`).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
RECEIPT = "install.json"
# hooksRunner in the receipt: what the platform did with hooks.enabled.
RUNNER_KEY = "hooksRunner"
RUNNER_SWITCHED_ON = "switched_on"  # it was absent, no hook of the person's: the platform set it true
RUNNER_LEFT = "left"  # the person's value (or absence) stays
RUNNER_UNKNOWN = "unknown"  # a receipt of an earlier release, which set it true without recording what was there
RUNNERS = (RUNNER_SWITCHED_ON, RUNNER_LEFT, RUNNER_UNKNOWN)


class ZCodeHooksError(ValueError):
    """A config.json the platform does not understand: it is left as it is."""


def config_path(zcode_root: Path) -> Path:
    return zcode_root / "cli" / "config.json"


def receipt_path(zcode_root: Path) -> Path:
    return zcode_root / "agent-platform" / RECEIPT


def on_windows(windows: bool | None = None) -> bool:
    return os.name == "nt" if windows is None else windows


def scripts_directory(zcode_root: Path, windows: bool | None = None) -> PurePosixPath | PureWindowsPath:
    pure = PureWindowsPath if on_windows(windows) else PurePosixPath
    return pure(str(zcode_root)) / "agent-platform" / "scripts"


def is_platform_hook(entry: Any, zcode_root: Path, windows: bool | None = None) -> bool:
    """A process entry whose argument vector names a script under ~/.zcode/agent-platform/scripts:
    the work-session hook or the learning gate. Another tool's entry is never taken."""
    if not isinstance(entry, dict) or entry.get("type") != "process":
        return False
    arguments = entry.get("args")
    if not isinstance(arguments, list):
        return False
    windows = on_windows(windows)
    pure = PureWindowsPath if windows else PurePosixPath
    ours = scripts_directory(zcode_root, windows)

    def same(left: Any, right: Any) -> bool:
        return str(left).casefold() == str(right).casefold() if windows else left == right

    return any(same(pure(argument).parent, ours) for argument in arguments if isinstance(argument, str))


def read_config(zcode_root: Path) -> tuple[dict[str, Any], str | None]:
    """config.json and its text (None when there is no file); anything but a JSON object raises."""
    path = config_path(zcode_root)
    if not path.is_file():
        return {}, None
    text = path.read_text(encoding="utf-8")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise ZCodeHooksError(f"ZCode config is not valid JSON, left as it is: {path}: {error}") from error
    if not isinstance(value, dict):
        raise ZCodeHooksError(f"ZCode config is not a JSON object, left as it is: {path}")
    return value, text


def read_receipt(zcode_root: Path) -> dict[str, Any] | None:
    """The platform's installation record in ZCode; None when the platform never installed there."""
    path = receipt_path(zcode_root)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # A record that cannot be read still says the platform installed here; what it did with
        # the runner switch is unknown.
        return {}
    return value if isinstance(value, dict) else {}


def recorded_runner(receipt: dict[str, Any] | None) -> str | None:
    """What a receipt says the platform did with hooks.enabled; None without a receipt."""
    if receipt is None:
        return None
    runner = receipt.get(RUNNER_KEY)
    return runner if runner in RUNNERS else RUNNER_UNKNOWN


def _checked(hooks: Any) -> dict[str, Any]:
    if not isinstance(hooks, dict):
        raise ZCodeHooksError("ZCode config hooks is not an object")
    events = hooks.get("events")
    if events is None:
        return {}
    if not isinstance(events, dict):
        raise ZCodeHooksError("ZCode config hooks.events is not an object")
    for event, groups in events.items():
        if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
            raise ZCodeHooksError(f"ZCode config hooks event {event} is not a list of groups")
        for group in groups:
            if "hooks" in group and not isinstance(group["hooks"], list):
                raise ZCodeHooksError(f"ZCode config hooks event {event} has a group whose hooks is not a list")
    return events


def has_person_hooks(hooks: Any, zcode_root: Path) -> bool:
    """Whether the hooks object has an entry that is not the platform's."""
    return any(not is_platform_hook(entry, zcode_root)
               for groups in _checked(hooks).values() for group in groups for entry in group.get("hooks", []))


def _without_ours(hooks: dict[str, Any], zcode_root: Path) -> tuple[dict[str, Any], bool]:
    """The hooks object with the platform's entries out. A group or an event goes only when the
    removal emptied it; one of the person's, empty or not, stays the same object in its place."""
    events = _checked(hooks)
    kept_events: dict[str, Any] = {}
    removed = False
    for event, groups in events.items():
        kept_groups = []
        touched = False
        for group in groups:
            inner = group.get("hooks", [])
            kept = [entry for entry in inner if not is_platform_hook(entry, zcode_root)]
            if len(kept) == len(inner):
                kept_groups.append(group)
                continue
            touched = removed = True
            if kept:
                kept_groups.append({**group, "hooks": kept})
        if kept_groups or not touched:
            kept_events[event] = kept_groups
    if not removed:
        return hooks, False
    if kept_events:
        return {**hooks, "events": kept_events}, True
    return {key: value for key, value in hooks.items() if key != "events"}, True


def with_platform_hooks(hooks: Any, zcode_root: Path, entries: list[dict[str, Any]],
                        runner_before: str | None) -> tuple[dict[str, Any], str]:
    """The hooks object with the platform's entries in place, one group per work-session event
    at the end of its list, and what the platform did with the runner switch now."""
    hooks, _ = _without_ours(hooks if hooks is not None else {}, zcode_root)
    enabled_present = "enabled" in hooks
    if runner_before == RUNNER_SWITCHED_ON:
        # Still on: the platform's switch. Turned off since: the person's decision.
        runner = RUNNER_SWITCHED_ON if hooks.get("enabled") is True else RUNNER_LEFT
    elif runner_before == RUNNER_UNKNOWN:
        runner = RUNNER_UNKNOWN
    elif not enabled_present and not has_person_hooks(hooks, zcode_root):
        runner = RUNNER_SWITCHED_ON
        hooks = {**hooks, "enabled": True}
    else:
        runner = RUNNER_LEFT
    events = {event: list(groups) for event, groups in _checked(hooks).items()}
    for event in HOOK_EVENTS:
        events.setdefault(event, []).append({"hooks": [dict(item) for item in entries]})
    return {**hooks, "events": events}, runner


def without_platform_hooks(hooks: Any, zcode_root: Path, runner: str | None) -> tuple[dict[str, Any], bool]:
    """The hooks object with the platform's entries out and hooks.enabled as the person had it."""
    hooks, changed = _without_ours(hooks, zcode_root)
    if hooks.get("enabled") is True:
        restore = runner == RUNNER_SWITCHED_ON or (
            # An earlier release switched it on without a record: it goes only when nothing but
            # the switch is left, as that release did.
            runner == RUNNER_UNKNOWN and changed and set(hooks) == {"enabled"})
        if restore:
            hooks = {key: value for key, value in hooks.items() if key != "enabled"}
            changed = True
    return hooks, changed


def render(config: dict[str, Any]) -> str:
    return json.dumps(config, ensure_ascii=False, indent=2) + "\n"


def write_text(path: Path, content: str) -> None:
    """Replace a text file in one step (UTF-8, newlines as written), keeping its permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.is_file() else 0o644
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=path.parent,
                                     prefix=f".{path.name}-", newline="") as handle:
        handle.write(content)
        staged = Path(handle.name)
    try:
        staged.chmod(mode)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _store(zcode_root: Path, config: dict[str, Any], before: str | None, hooks: dict[str, Any] | None) -> bool:
    """config.json with `hooks` replaced (None or {} after a removal: the key goes); written only
    when its content changes. True when written."""
    updated = {**config, "hooks": hooks} if hooks else {key: value for key, value in config.items() if key != "hooks"}
    if before is not None and json.loads(before) == updated:
        return False
    if before is None and not updated:
        return False
    write_text(config_path(zcode_root), render(updated))
    return True


def place_platform_hooks(zcode_root: Path, entries: list[dict[str, Any]], runner_before: str | None) -> tuple[bool, str]:
    """Bring config.json's hooks to the platform's entries. (written, runner)."""
    config, before = read_config(zcode_root)
    hooks, runner = with_platform_hooks(config.get("hooks"), zcode_root, entries, runner_before)
    return _store(zcode_root, config, before, hooks), runner


def remove_platform_hooks(zcode_root: Path) -> bool:
    """Take the platform's hooks out of config.json, if the platform's receipt says it installed
    there; nothing is read or written otherwise. True when the file changed."""
    receipt = read_receipt(zcode_root)
    if receipt is None:
        return False
    config, before = read_config(zcode_root)
    if before is None or config.get("hooks") is None:
        return False
    hooks, changed = without_platform_hooks(config["hooks"], zcode_root, recorded_runner(receipt))
    # A hooks object the removal emptied goes with the key; one that was the person's stays.
    return changed and _store(zcode_root, config, before, hooks)
