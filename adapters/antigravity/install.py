#!/usr/bin/env python3
"""Install the platform's own part of Google Antigravity: one plugin of its own.

Antigravity (the agent app and Antigravity IDE alike) discovers a user's customizations under
`~/.gemini/config/`, and a plugin there is any folder `plugins/<name>/` with a `plugin.json`
(read from the documentation built into Antigravity's language server, see README.md). The
platform keeps everything it gives Antigravity in its own plugin, `plugins/artificial-memory/`:

- `plugin.json`, the marker of the plugin;
- `rules/AGENTS.md`, the platform's rules, always on while the plugin is enabled; the
  organization's rule blocks are placed after them by the managed client (sync_rules.py);
- `skills/<id>/`, the platform's and the organization's skills (managed copies);
- `mcp_config.json`, the channels of Antigravity's own agent, written by the managed client
  (tools/install_app_agent_channels.py --antigravity-config), never by this file;
- `agent-platform-skills.json` and `install.json`, what was installed.

Nothing else under `~/.gemini` is read or written: the person's own `mcp_config.json`,
`config.json` (where a plugin is switched off), their skills, rules and plugins stay as they
are. Antigravity caps a rule file at 24 000 bytes and cuts what is over on a line boundary, so
rules that would not fit are refused here instead of being cut.

    python adapters/antigravity/install.py --platform-root <release> [--config-root ~/.gemini/config]
    python adapters/antigravity/install.py --uninstall
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

CORE_PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "packages/python/agent-platform-core"
if str(CORE_PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(CORE_PACKAGE_ROOT))

from agent_platform_core.managed_skills import (  # noqa: E402
    default_backup_root,
    platform_skill_sources,
    reconcile_skills,
    recorded_from_receipt,
)
from agent_platform_core.hook_interpreter import interpreter, shell_word  # noqa: E402
from agent_platform_core.skill_delivery import (  # noqa: E402
    delivered_policies,
    delivered_skill_sources,
    load_skill_delivery_manifest,
)

# The folder of the plugin under <config root>/plugins, and the name Antigravity shows. Plugin
# names share one namespace, so the name is the product's and not a generic one.
PLUGIN = "artificial-memory"
PLUGIN_MANIFEST = {
    "name": PLUGIN,
    "description": "Artificial Memory: the organization's tasks, Agent Memory, project context, rules and skills.",
}
RULES_FILE = "rules/AGENTS.md"
MCP_CONFIG = "mcp_config.json"
SKILLS_RECEIPT = "agent-platform-skills.json"
RECEIPT = "install.json"
# Antigravity's cap on one rule file (bytes, after includes are expanded).
RULE_FILE_LIMIT = 24_000
# The organization's blocks the client places after the platform's rules (sync_rules.py).
RULE_BLOCK = re.compile(
    r"<!-- agent-platform:(rules-[a-z0-9][a-z0-9._-]{0,120}):start -->.*?<!-- agent-platform:\1:end -->",
    re.DOTALL,
)


def default_config_root() -> Path:
    # ~/.gemini/config on macOS, Linux and Windows alike (%USERPROFILE%\.gemini\config).
    return Path.home() / ".gemini" / "config"


def plugin_root(config_root: Path) -> Path:
    return config_root / "plugins" / PLUGIN


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--platform-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--config-root", type=Path, default=default_config_root())
    parser.add_argument("--skill-delivery-manifest", type=Path)
    parser.add_argument("--skill-backup-root", type=Path, default=default_backup_root("antigravity"))
    parser.add_argument("--release-id")
    parser.add_argument("--agent-platform-sha")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--uninstall", action="store_true")
    return parser.parse_args(argv)


def read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise SystemExit(f"expected a JSON object: {path}")
    return value


def atomic_write(path: Path, content: str) -> bool:
    """Write when the content differs; True when the file changed."""
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=path.parent, newline="") as handle:
        handle.write(content)
        staged = Path(handle.name)
    staged.replace(path)
    return True


def is_ours(root: Path) -> bool:
    """The plugin folder is the platform's when it carries the platform's receipt."""
    try:
        return read_json(root / RECEIPT).get("installedBy") == "agent-platform"
    except (OSError, ValueError, SystemExit):
        return False


def render_rules(platform_root: Path, current: str = "") -> str:
    """The platform's rules, then the organization's blocks the file already carries."""
    parts = [(platform_root / "adapters/antigravity/ANTIGRAVITY_AGENTS.md").read_text(encoding="utf-8")]
    parts.extend(path.read_text(encoding="utf-8") for path in delivered_policies(platform_root))
    content = "\n\n".join(part.strip() for part in parts) + "\n"
    blocks = [match.group(0) for match in RULE_BLOCK.finditer(current)]
    if blocks:
        content += "\n" + "\n\n".join(blocks) + "\n"
    if len(content.encode("utf-8")) > RULE_FILE_LIMIT:
        raise SystemExit(f"rules_too_large: Antigravity reads at most {RULE_FILE_LIMIT} bytes of {RULES_FILE}")
    return content


def install_work_session_hooks(root: Path, platform_root: Path, python: str) -> bool:
    """Google runs plugin hooks from the plugin root; only the code is copied to a project."""
    script = "./scripts/work_session_hook.py"
    executable = interpreter(python)
    source = platform_root / "adapters/common/work_session_hook.py"
    changed = atomic_write(root / script, source.read_text(encoding="utf-8"))
    handlers = {}
    for event in ("SessionStart", "PreInvocation", "Stop"):
        arguments = [script, "--provider", "antigravity", "--antigravity-event", event]
        command = (subprocess.list2cmdline([executable, *arguments]) if sys.platform == "win32"
                   else " ".join([shell_word(executable), *arguments]))
        handlers[event] = [{"type": "command", "command": command, "timeout": 10}]
    hooks = {"artificial-memory-work-session": handlers}
    return atomic_write(root / "hooks.json", json.dumps(hooks, indent=2) + "\n") or changed


def install(args: argparse.Namespace) -> dict[str, Any]:
    platform_root = args.platform_root.expanduser().resolve()
    if not (platform_root / "shared/skills").is_dir():
        raise SystemExit(f"invalid agent-platform root: {platform_root}")
    root = plugin_root(args.config_root.expanduser())
    if root.exists() and any(root.iterdir()) and not is_ours(root):
        # A plugin of that name the person made: it stays, and Antigravity gets nothing.
        raise SystemExit(f"name_taken: {root} is not the platform's")
    changed = atomic_write(root / "plugin.json", json.dumps(PLUGIN_MANIFEST, ensure_ascii=False, indent=2) + "\n")
    rules_path = root / RULES_FILE
    current = rules_path.read_text(encoding="utf-8") if rules_path.is_file() else ""
    changed = atomic_write(rules_path, render_rules(platform_root, current)) or changed
    changed = install_work_session_hooks(root, platform_root, args.python) or changed

    delivery = load_skill_delivery_manifest(args.skill_delivery_manifest)
    registry = read_json(platform_root / "shared/external-skills/registry.json")
    defaults = {item["id"]: bool(item.get("defaultEnabled")) for item in registry.get("skills", [])}
    receipt_path = root / SKILLS_RECEIPT
    skills = reconcile_skills(skills_root=root / "skills",
                              desired=delivered_skill_sources(platform_root, delivery, defaults),
                              recorded=recorded_from_receipt(read_json(receipt_path)) if receipt_path.is_file() else {},
                              backup_root=args.skill_backup_root.expanduser(),
                              platform_sources=platform_skill_sources(platform_root))
    atomic_write(receipt_path, json.dumps({
        "version": 1, "managed_skill_digests": skills["managed"], "skill_conflicts": skills["conflicts"],
        "skill_backups": skills["backups"], "skill_delivery": delivery,
    }, ensure_ascii=False, indent=2) + "\n")
    receipt = {"version": 1, "installedBy": "agent-platform", "plugin": PLUGIN,
               "releaseId": args.release_id, "agentPlatformSha": args.agent_platform_sha,
               "hook_python": interpreter(args.python)}
    atomic_write(root / RECEIPT, json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    return {"ok": True, "plugin": str(root), "skills": sorted(skills["managed"]),
            "skillConflicts": skills["conflicts"], "restartRequired": changed}


def uninstall(args: argparse.Namespace) -> dict[str, Any]:
    """The whole plugin folder goes, and only when it is the platform's."""
    root = plugin_root(args.config_root.expanduser())
    if not root.exists():
        return {"ok": True, "removed": False}
    if not is_ours(root):
        raise SystemExit(f"name_taken: {root} is not the platform's")
    shutil.rmtree(root)
    plugins = root.parent
    if plugins.is_dir() and not any(plugins.iterdir()):
        plugins.rmdir()
    return {"ok": True, "removed": True}


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    print(json.dumps(uninstall(args) if args.uninstall else install(args), ensure_ascii=False))


if __name__ == "__main__":
    main()
