#!/usr/bin/env python3
"""Install the platform's own part of ZCode: skills, rules and the work-session hooks.

ZCode keeps its user configuration under `~/.zcode`: user skills in `~/.zcode/skills/`
(discovered with every session), user default instructions in `~/.zcode/AGENTS.md` (loaded in
every workspace), and MCP servers, hooks and plugin state in `~/.zcode/cli/config.json`
(`mcp.servers.<name>` and `hooks.events.<Event>`; the server schema is strict, an unknown key
drops the entry). The managed client writes the channels of ZCode's own agent into the same
config.json (tools/install_app_agent_channels.py --zcode-config), never this file.

This adapter installs:

- the platform's and the organization's skills into `~/.zcode/skills/` (managed copies,
  tracked by a receipt; a skill of the person's with the same name stays);
- the platform's rules into `~/.zcode/AGENTS.md` between managed markers
  `<!-- agent-platform:...:start/end -->`: the person's own instructions stay, in their place
  and order, and the organization's blocks the client adds survive a new release;
- the shared work-session script under `~/.zcode/agent-platform/scripts/` and one hook entry
  per work-session event in config.json under `hooks.events`, as a `type: "process"` entry (an
  argument vector, no shell, the same on every system). Configuration-file hooks stay off
  until `hooks.enabled` is true; the platform switches it on only when that starts nothing but
  its own hooks, and records what it did in the receipt (zcode_hooks.py, "The runner switch").

A hook entry is the platform's when its argument vector names a script under
`~/.zcode/agent-platform/scripts/`; every other hook, the person's own and another tool's,
stays exactly as it is, and so does every other key of config.json. A config.json that is not
a JSON object, or whose `hooks` the platform does not understand, is left alone and ZCode
fails alone. A run that changes nothing writes nothing. `--uninstall` takes out only what the
platform's receipts record and gives `hooks.enabled` back as it was. ZCode reads config.json
when a session starts, so a change asks for a restart.

    python adapters/zcode/install.py --platform-root <release> [--zcode-root ~/.zcode] [--python <interpreter>]
    python adapters/zcode/install.py --uninstall
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

CORE_PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "packages/python/agent-platform-core"
if str(CORE_PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(CORE_PACKAGE_ROOT))

# The platform's hooks in ZCode's config.json: one reading, which the managed client's
# disconnect uses too (a part of the client, delivered in the same release).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client" / "scripts"))
import sync_zcode_hooks as zcode_hooks  # noqa: E402
from agent_platform_core.hook_interpreter import interpreter  # noqa: E402
from agent_platform_core.managed_skills import (  # noqa: E402
    default_backup_root,
    platform_skill_sources,
    reconcile_skills,
    recorded_from_receipt,
)
from agent_platform_core.skill_delivery import (  # noqa: E402
    RETIRED_POLICY_BLOCK_IDS,
    delivered_policies,
    delivered_skill_sources,
    load_skill_delivery_manifest,
    policy_block_id,
    remove_managed_blocks,
)

# The moments of a conversation both hooks watch (adapters/common/work_session_hook.py reports
# the thread alive; adapters/zcode/scripts/learning_gate_hook.py keeps the defect-learning gate).
HOOK_EVENTS = zcode_hooks.HOOK_EVENTS
HOOK_SCRIPT = "work_session_hook.py"
GATE_SCRIPT = "learning_gate_hook.py"
RULES_FILE = "AGENTS.md"
SKILLS_RECEIPT = "agent-platform-skills.json"
RECEIPT = zcode_hooks.RECEIPT
HOOK_TIMEOUT_MS = 30_000
# The organization's blocks the client places after the platform's rules (sync_rules.py).
RULE_BLOCK = re.compile(
    r"<!-- agent-platform:(rules-[a-z0-9][a-z0-9._-]{0,120}):start -->.*?<!-- agent-platform:\1:end -->",
    re.DOTALL,
)


def default_zcode_root() -> Path:
    # ~/.zcode on macOS, Linux and Windows alike (%USERPROFILE%\.zcode).
    return Path.home() / ".zcode"


def config_path(zcode_root: Path) -> Path:
    return zcode_root / "cli" / "config.json"


def runtime_root(zcode_root: Path) -> Path:
    return zcode_root / "agent-platform"


def scripts_root(zcode_root: Path) -> Path:
    return runtime_root(zcode_root) / "scripts"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--platform-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--zcode-root", type=Path, default=default_zcode_root())
    # The managed client's interpreter: the hook loads the agent's identity, which needs the
    # client's dependencies. Absolute, since ZCode promises no PATH to a hook.
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--skill-delivery-manifest", type=Path)
    parser.add_argument("--skill-backup-root", type=Path, default=default_backup_root("zcode"))
    parser.add_argument("--release-id")
    parser.add_argument("--agent-platform-sha")
    parser.add_argument("--uninstall", action="store_true")
    return parser.parse_args(argv)


def read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise SystemExit(f"expected a JSON object: {path}")
    return value


write_text = zcode_hooks.write_text


def script_path(zcode_root: Path, windows: bool | None = None) -> str:
    return str(zcode_hooks.scripts_directory(zcode_root, windows) / HOOK_SCRIPT)


def hook_entry(python: str, zcode_root: Path) -> dict[str, Any]:
    """One work-session hook as ZCode reads it: a process entry, an argument vector without a
    shell, the same words on every system."""
    return {"type": "process", "command": python,
            "args": [script_path(zcode_root), "--provider", "zcode"], "timeoutMs": HOOK_TIMEOUT_MS}


def gate_entry(python: str, zcode_root: Path) -> dict[str, Any]:
    """The defect-learning gate the same way; it takes no arguments and reads its state under
    ~/.agent-platform/learning-loop (adapters/zcode/scripts/learning_gate_hook.py)."""
    script = str(zcode_hooks.scripts_directory(zcode_root) / GATE_SCRIPT)
    return {"type": "process", "command": python, "args": [script], "timeoutMs": HOOK_TIMEOUT_MS}


def is_ours(entry: Any, zcode_root: Path, windows: bool | None = None) -> bool:
    return zcode_hooks.is_platform_hook(entry, zcode_root, windows)


def read_config(path: Path) -> tuple[dict[str, Any], str | None]:
    """The config file and its text; refuses anything but a JSON object, so a file the platform
    does not understand is never rewritten."""
    try:
        return zcode_hooks.read_config(path.parent.parent)
    except zcode_hooks.ZCodeHooksError as error:
        raise SystemExit(str(error)) from error


def install_scripts(platform_root: Path, zcode_root: Path) -> None:
    sources = {"common": platform_root / "adapters" / "common" / HOOK_SCRIPT,
               "gate": platform_root / "adapters" / "zcode" / "scripts" / GATE_SCRIPT}
    for source in sources.values():
        if not source.is_file():
            raise SystemExit(f"invalid agent-platform root: {platform_root}")
    for source in sources.values():
        target = scripts_root(zcode_root) / source.name
        content = source.read_bytes()
        if not target.is_file() or target.read_bytes() != content:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("wb", delete=False, dir=target.parent, prefix=f".{target.name}-") as handle:
                handle.write(content)
                staged = Path(handle.name)
            try:
                staged.replace(target)
            finally:
                staged.unlink(missing_ok=True)


def instruction_blocks(platform_root: Path) -> dict[str, str]:
    blocks = {"zcode-base": (platform_root / "adapters/zcode/ZCODE_AGENTS.md").read_text(encoding="utf-8")}
    for policy in delivered_policies(platform_root):
        blocks[policy_block_id(policy)] = policy.read_text(encoding="utf-8")
    return blocks


def install_rules(platform_root: Path, zcode_root: Path) -> bool:
    """The platform's rules between managed markers; the person's own instructions and the
    organization's blocks stay. True when the file changed."""
    target = zcode_root / RULES_FILE
    current = target.read_text(encoding="utf-8") if target.is_file() else ""
    updated = remove_managed_blocks(current, RETIRED_POLICY_BLOCK_IDS)
    for block_id, body in instruction_blocks(platform_root).items():
        start = f"<!-- agent-platform:{block_id}:start -->"
        end = f"<!-- agent-platform:{block_id}:end -->"
        rendered = f"{start}\n{body.strip()}\n{end}"
        pattern = re.compile(f"{re.escape(start)}.*?{re.escape(end)}", re.DOTALL)
        updated = pattern.sub(rendered, updated) if pattern.search(updated) else f"{updated.rstrip()}\n\n{rendered}\n"
    updated = updated.strip() + "\n" if updated.strip() else ""
    if updated == (current.strip() + "\n" if current.strip() else ""):
        return False
    if updated:
        write_text(target, updated)
    elif target.is_file():
        target.unlink()
    return True


def remove_rules(platform_root: Path, zcode_root: Path) -> None:
    """Take the platform's blocks out of the person's instructions; an empty file goes. The
    organization's blocks (rules-*) are the client's and stay for it to take
    (sync_disconnect.remove_instruction_rules)."""
    target = zcode_root / RULES_FILE
    if not target.is_file():
        return
    block_ids = ["zcode-base", *RETIRED_POLICY_BLOCK_IDS]
    if (platform_root / "shared/skills").is_dir():
        block_ids += list(instruction_blocks(platform_root))
    current = target.read_text(encoding="utf-8")
    updated = remove_managed_blocks(current, block_ids)
    if updated == current:
        # No block of the platform's: the person's file is not rewritten.
        return
    if updated.strip():
        write_text(target, updated.strip() + "\n")
    else:
        target.unlink()


def delivered_skills(platform_root: Path, delivery: dict) -> dict[str, Path]:
    # ZCode gets no external-skill state from Control Plane: registry defaults decide.
    registry = read_json(platform_root / "shared/external-skills/registry.json")
    defaults = {item["id"]: bool(item.get("defaultEnabled")) for item in registry.get("skills", [])}
    return delivered_skill_sources(platform_root, delivery, defaults)


def reconcile_zcode_skills(platform_root: Path, zcode_root: Path, desired: dict[str, Path],
                           delivery: dict, backup_root: Path) -> dict:
    """~/.zcode/skills: a user's own skill is never changed; platform copies are tracked."""
    receipt_path = zcode_root / SKILLS_RECEIPT
    recorded = recorded_from_receipt(read_json(receipt_path)) if receipt_path.is_file() else {}
    result = reconcile_skills(skills_root=zcode_root / "skills", desired=desired, recorded=recorded,
                              backup_root=backup_root, platform_sources=platform_skill_sources(platform_root))
    rendered = json.dumps({
        "version": 1, "managed_skill_digests": result["managed"], "skill_conflicts": result["conflicts"],
        "skill_backups": result["backups"], "skill_delivery": delivery,
    }, ensure_ascii=False, indent=2) + "\n"
    if result["managed"]:
        if not receipt_path.is_file() or receipt_path.read_text(encoding="utf-8") != rendered:
            write_text(receipt_path, rendered)
    elif receipt_path.is_file():
        receipt_path.unlink()
    for identifier in result["conflicts"]:
        print(f"left your own skill in place: {zcode_root / 'skills' / identifier} (a platform skill has the same name)")
    for backup in result["backups"]:
        print(f"kept the previous copy of {backup['id']} in {backup['path']}")
    return result


def write_receipt(zcode_root: Path, release_id: str | None, sha: str | None, skills: list[str],
                  runner: str) -> None:
    # hooksRunner: what the platform did with hooks.enabled, so that leaving gives the person's
    # switch back as it was (zcode_hooks.without_platform_hooks).
    receipt = {"version": 1, "installedBy": "agent-platform", "releaseId": release_id,
               "agentPlatformSha": sha, "skills": skills, "hooks": list(HOOK_EVENTS),
               zcode_hooks.RUNNER_KEY: runner}
    rendered = json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
    path = runtime_root(zcode_root) / RECEIPT
    if not path.is_file() or path.read_text(encoding="utf-8") != rendered:
        write_text(path, rendered)


def install(args: argparse.Namespace) -> dict[str, Any]:
    platform_root = args.platform_root.expanduser().resolve()
    if not (platform_root / "shared/skills").is_dir() or not (platform_root / "adapters/zcode").is_dir():
        raise SystemExit(f"invalid agent-platform root: {platform_root}")
    zcode_root = args.zcode_root.expanduser()
    if not zcode_root.is_dir():
        raise SystemExit(f"ZCode is not on this computer: {zcode_root}")
    python = interpreter(args.python)

    # Read before anything is written: what an earlier installation did with the runner switch.
    runner_before = zcode_hooks.recorded_runner(zcode_hooks.read_receipt(zcode_root))
    read_config(config_path(zcode_root))
    install_scripts(platform_root, zcode_root)
    entries = [hook_entry(python, zcode_root), gate_entry(python, zcode_root)]
    try:
        changed, runner = zcode_hooks.place_platform_hooks(zcode_root, entries, runner_before)
    except zcode_hooks.ZCodeHooksError as error:
        raise SystemExit(str(error)) from error
    changed = install_rules(platform_root, zcode_root) or changed
    delivery = load_skill_delivery_manifest(args.skill_delivery_manifest)
    skills = reconcile_zcode_skills(platform_root, zcode_root, delivered_skills(platform_root, delivery),
                                    delivery, args.skill_backup_root.expanduser())
    write_receipt(zcode_root, args.release_id, args.agent_platform_sha, sorted(skills["managed"]), runner)

    # Read back: exactly one entry of ours per event, with this interpreter.
    config, _ = read_config(config_path(zcode_root))
    events = config.get("hooks", {}).get("events", {})
    for event in HOOK_EVENTS:
        ours = [item for group in events.get(event, []) for item in group.get("hooks", [])
                if is_ours(item, zcode_root)]
        if ours != entries:
            raise SystemExit(f"ZCode hook {event} is not the platform's after installation")
    # "off": the person's hooks.enabled is not true, so ZCode runs no hook of the file, the
    # platform's included, until they switch it on; the hook inventory reports it as disabled.
    return {"ok": True, "zcodeRoot": str(zcode_root), "skills": sorted(skills["managed"]),
            "skillConflicts": skills["conflicts"], "hooks": "changed" if changed else "current",
            "hooksRunner": "on" if config["hooks"].get("enabled") is True else "off",
            "restartRequired": changed}


def is_our_server(entry: Any) -> bool:
    """A channel entry the platform's client wrote: the local bridge started as ZCode's agent."""
    if not isinstance(entry, dict):
        return False
    arguments = entry.get("args")
    if not isinstance(arguments, list):
        return False
    return any(first == "--provider" and second == "zcode" for first, second in zip(arguments, arguments[1:]))


def remove_channels(zcode_root: Path) -> bool:
    """Take the platform's channel entries out of mcp.servers; the person's servers stay."""
    path = config_path(zcode_root)
    config, _ = read_config(path)
    mcp = config.get("mcp")
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    if not isinstance(servers, dict):
        return False
    ours = sorted(name for name, entry in servers.items() if is_our_server(entry))
    for name in ours:
        del servers[name]
    if not ours:
        return False
    rendered = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    if not path.is_file() or path.read_text(encoding="utf-8") != rendered:
        write_text(path, rendered)
    return True


def uninstall(args: argparse.Namespace) -> dict[str, Any]:
    """Take out what the platform's records say is its own. On a ZCode the platform never
    installed into (no receipt) the hooks are not even read, and a file with nothing of the
    platform's in it is never written: the client runs this on every sync while ZCode is not
    chosen."""
    zcode_root = args.zcode_root.expanduser()
    try:
        changed = zcode_hooks.remove_platform_hooks(zcode_root)
    except zcode_hooks.ZCodeHooksError as error:
        raise SystemExit(str(error)) from error
    changed = remove_channels(zcode_root) or changed
    platform_root = args.platform_root.expanduser().resolve()
    remove_rules(platform_root, zcode_root)
    had_skills = (zcode_root / SKILLS_RECEIPT).is_file()
    if (platform_root / "shared/skills").is_dir():
        reconcile_zcode_skills(platform_root, zcode_root, {}, {}, args.skill_backup_root.expanduser())
    if runtime_root(zcode_root).is_dir():
        shutil.rmtree(runtime_root(zcode_root))
    skills_dir = zcode_root / "skills"
    # The skills folder goes only when the platform's skills were what emptied it.
    if had_skills and skills_dir.is_dir() and not any(skills_dir.iterdir()):
        skills_dir.rmdir()
    return {"ok": True, "zcodeRoot": str(zcode_root), "hooks": "removed" if changed else "current",
            "restartRequired": changed}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print(json.dumps(uninstall(args) if args.uninstall else install(args), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
