"""What this platform puts on a computer, app by app, and how all of it is taken away again.

One declaration, two readers. A person sees it before connecting: the desktop application and
the download page of the web application show `footprint_document()`, which the platform's
renderer of the footprint writes into the shared contracts package as `client-footprint.json`.
The words for each place are that package's (`client-footprint.ts`), so the client keeps no
sentence of a screen. The disconnect removes by the same places (`remove_platform_footprint`,
called by sync_disconnect.remove_local_access). Every place has a way out (`REMOVERS`). The test
of the footprint installs every app into a disposable home. It holds what the installers wrote
to the places declared here, and the home after a disconnect to what it was.

Where the platform is active decides where it is put (the computer's activation scope, the
owner's choice, sync_activation.py): in every project it goes into the apps' own homes; in the
selected projects it goes into a private home and from there into the selected folders
(sync_activation_folders.py). A place says which scope writes it (`scope`), so a person is shown
the places of the scope chosen, and the same removers serve both ways out: the computer that
moves to the selected projects loses the places of every project from the apps' homes
(`retire_from_app_homes`), the computer that leaves loses everything (`remove_platform_footprint`).

The paths the installers write live in their own files; where the client has the name itself
it is taken from there, and where the name belongs to an adapter that is not part of the client
a test holds the two equal.

A person's own things are never removed: an entry is ours by its marker or by the record the
installer kept; a platform skill the person edited is moved to the backups, not deleted.

This file is a part of `sync_client.py`, the entry point. Of the client it imports the base, the
project checkouts and the activation folders; the installer of managed servers is imported where
it is used.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from sync_activation_folders import SCOPES, activation_root, clear_selected, person_organization_records
from sync_base import _read_local_json, skill_digest
from sync_project_checkouts import CODE_FOLDERS

FOOTPRINT_VERSION = 1

# A whole file or folder of the platform's; or a part of a file of the person's (a block, an
# entry, a setting) — removed alone, the rest of that file stays as it was.
WHOLE, PART = "whole", "part"
KINDS = ("rules", "skills", "hooks", "connections", "settings", "program", "record", "schedule", "keys")
# When a place is written only sometimes: a connection made in the terminal, an agent that takes
# ready tasks, a folder matched to a project, a project with profiles.
CONDITIONS = ("terminal_connection", "agent_work", "project_folder", "project_profiles")


class Place(NamedTuple):
    id: str
    path: str  # as on macOS, "~" for the home folder
    kind: str
    ownership: str
    windows: str | None = None  # where Windows differs; otherwise the same path with "\\"
    # Home-relative globs of what the installers write here, "<project>/" for a project folder
    # (the conformance test reads them).
    writes: tuple[str, ...] = ()
    # Only under this condition (CONDITIONS); always otherwise.
    condition: str | None = None
    # Only in this activation scope (SCOPES): "all_projects", the apps' own homes while the
    # platform is in every project; "selected_projects", the private home and the selected
    # folders. In both when None (a launcher, the client itself, Claude Code's config).
    scope: str | None = None


# Codex's profiles of the three modes (adapters/codex/profiles/*.config.toml; a test holds them equal).
CODEX_PROFILES = ("balanced-economy.config.toml", "economy.config.toml", "optimal.config.toml")
# Launchers of the modes (adapters/<app>/install.py install_launcher).
MODE_LAUNCHERS = {"claude": ("claude-mode",), "kimi": ("kimi-mode",), "opencode": ("opencode-mode", "opencode-mode.cmd")}
LAUNCHER_MARKER = "agent-platform/scripts/run_mode.py"
# Every Claude Code hook the platform installs runs a script from here (adapters/claude/install.py MANAGED_HOOK_MARKER).
CLAUDE_HOOK_MARKER = "agent-platform/scripts/"
# The status line the platform puts in its place keeps the person's own (adapters/claude/install.py).
CLAUDE_STATUSLINE_MARKER = "agent-platform/scripts/usage_statusline.py"
CLAUDE_SETTINGS_ENV = ("AGENT_SKILLS_ROOT", "AGENT_LEARNING_GATE_ROOT")
# Kimi's hooks block in its config.toml (adapters/kimi/install.py HOOK_BLOCK_ID).
KIMI_HOOK_BLOCK = "kimi-hooks"
# The receipt Kimi Code and OpenCode keep of the platform skills (adapters/*/install.py SKILLS_RECEIPT).
FOLLOWER_SKILLS_RECEIPT = "agent-platform-skills.json"
RELEASE_RECEIPT = "agent-platform-install.json"
OPENCODE_PLUGIN = "plugins/agent-platform.js"
# The platform's plugin in Antigravity's customization root (adapters/antigravity/install.py).
ANTIGRAVITY_PLUGIN = "plugins/artificial-memory"
# Project folders (agent_platform_core.local_skills PROJECT_SKILL_DIRECTORIES).
PROJECT_SKILL_DIRECTORIES = {"codex": ".agents/skills", "claude": ".claude/skills"}
PROFILE_GRANTS = ".agent-platform/profile-grants"
# What the hourly job of the operating system is made of (sync_schedule.install_scheduled_task).
SCHEDULE_FILES = ("sync-client.sh", "sync-client.ps1", "sync-client.vbs", "sync-client.arguments.json",
                  "sync-client-guard.py", "scheduled-task.json")
# What waits for the agreement of the owner of this computer (sync_consents.py). What the owner
# agreed to stays: it is their decision, kept as the uninstall keeps it (command_line.py).
CONSENT_FILES = ("pending-consents.json",)

_HTML_BLOCK = re.compile(
    r"\n*<!-- (agent-platform|codex-tools):([a-z0-9][a-z0-9._-]{0,120}):start -->.*?<!-- \1:\2:end -->\n?", re.DOTALL)
_HASH_BLOCK = re.compile(
    r"\n*# agent-platform:([a-z0-9][a-z0-9._-]{0,120}):start\n.*?# agent-platform:\1:end\n?", re.DOTALL)


# The folders of each app the platform writes into, as the one line a person reads first; every
# place of the app lies in one of them (a test holds them so).
APP_FOLDERS: dict[str, tuple[tuple[str, str], ...]] = {
    "claude": (("~/.claude/", "%USERPROFILE%\\.claude\\"), ("~/.claude.json", "%USERPROFILE%\\.claude.json"),
               ("~/.local/bin/", "%USERPROFILE%\\.local\\bin\\")),
    "codex": (("~/.codex/", "%USERPROFILE%\\.codex\\"),),
    "kimi": (("~/.kimi-code/", "%USERPROFILE%\\.kimi-code\\"), ("~/.local/bin/", "%USERPROFILE%\\.local\\bin\\")),
    "opencode": (("~/.config/opencode/", "%USERPROFILE%\\.config\\opencode\\"),
                 ("~/.local/bin/", "%USERPROFILE%\\.local\\bin\\")),
    "cursor": (("~/.cursor/", "%USERPROFILE%\\.cursor\\"),),
    "antigravity": (("~/.gemini/config/plugins/artificial-memory/", "%USERPROFILE%\\.gemini\\config\\plugins\\artificial-memory\\"),),
    "zcode": (("~/.zcode/", "%USERPROFILE%\\.zcode\\"),),
    "claude-desktop": (("~/Library/Application Support/Claude/", "%APPDATA%\\Claude\\"),),
}

# The apps' own homes hold these only while the platform is in every project.
ALL, SELECTED = SCOPES

APPS: dict[str, tuple[Place, ...]] = {
    'claude': (
        Place('claude-rules', '~/.claude/CLAUDE.md', 'rules', PART,
              writes=('.claude/CLAUDE.md',), scope=ALL),
        Place('claude-skills', '~/.claude/skills/', 'skills', PART,
              writes=('.claude/skills/*',), scope=ALL),
        Place('claude-hooks', '~/.claude/settings.json', 'hooks', PART,
              writes=('.claude/settings.json',), scope=ALL),
        Place('claude-connections', '~/.claude.json', 'connections', PART,
              writes=('.claude.json',)),
        Place('claude-program', '~/.claude/agent-platform/', 'program', WHOLE,
              writes=('.claude/agent-platform/**',), scope=ALL),
        Place('claude-record', '~/.claude/agent-platform-install.json', 'record', WHOLE,
              writes=('.claude/agent-platform-install.json',), scope=ALL),
        Place('claude-mode', '~/.local/bin/claude-mode', 'program', WHOLE,
              writes=('.local/bin/claude-mode',)),
    ),
    'codex': (
        Place('codex-rules', '~/.codex/AGENTS.md', 'rules', PART,
              writes=('.codex/AGENTS.md',), scope=ALL),
        Place('codex-skills', '~/.codex/skills/', 'skills', PART,
              writes=('.codex/skills/*',), scope=ALL),
        Place('codex-hooks', '~/.codex/hooks.json', 'hooks', PART,
              writes=('.codex/hooks.json',), scope=ALL),
        Place('codex-connections', '~/.codex/config.toml', 'connections', PART,
              writes=('.codex/config.toml',), scope=ALL),
        Place('codex-profiles', '~/.codex/{economy,balanced-economy,optimal}.config.toml', 'settings', WHOLE,
              writes=('.codex/balanced-economy.config.toml', '.codex/economy.config.toml', '.codex/optimal.config.toml'), scope=ALL),
        Place('codex-program', '~/.codex/agent-platform/', 'program', WHOLE,
              writes=('.codex/agent-platform/**',), scope=ALL),
        Place('codex-record', '~/.codex/agent-platform-install.json', 'record', WHOLE,
              writes=('.codex/agent-platform-install.json',), scope=ALL),
    ),
    'kimi': (
        Place('kimi-rules', '~/.kimi-code/AGENTS.md', 'rules', PART,
              writes=('.kimi-code/AGENTS.md',), scope=ALL),
        Place('kimi-skills', '~/.kimi-code/skills/', 'skills', PART,
              writes=('.kimi-code/skills/*',), scope=ALL),
        Place('kimi-hooks', '~/.kimi-code/config.toml', 'hooks', PART,
              writes=('.kimi-code/config.toml',), scope=ALL),
        Place('kimi-connections', '~/.kimi-code/mcp.json', 'connections', PART,
              writes=('.kimi-code/mcp.json',), scope=ALL),
        Place('kimi-program', '~/.kimi-code/agent-platform/', 'program', WHOLE,
              writes=('.kimi-code/agent-platform/**',), scope=ALL),
        Place('kimi-record', '~/.kimi-code/agent-platform-skills.json', 'record', WHOLE,
              writes=('.kimi-code/agent-platform-skills.json',), scope=ALL),
        Place('kimi-mode', '~/.local/bin/kimi-mode', 'program', WHOLE,
              writes=('.local/bin/kimi-mode',)),
    ),
    'opencode': (
        Place('opencode-program', '~/.config/opencode/agent-platform/', 'rules', WHOLE,
              windows='%USERPROFILE%\\.config\\opencode\\agent-platform\\', writes=('.config/opencode/agent-platform/**',), scope=ALL),
        Place('opencode-skills', '~/.config/opencode/skills/', 'skills', PART,
              windows='%USERPROFILE%\\.config\\opencode\\skills\\', writes=('.config/opencode/skills/*',), scope=ALL),
        Place('opencode-plugin', '~/.config/opencode/plugins/agent-platform.js', 'hooks', WHOLE,
              windows='%USERPROFILE%\\.config\\opencode\\plugins\\agent-platform.js', writes=('.config/opencode/plugins/agent-platform.js',), scope=ALL),
        Place('opencode-connections', '~/.config/opencode/opencode.json', 'connections', PART,
              windows='%USERPROFILE%\\.config\\opencode\\opencode.json', writes=('.config/opencode/opencode.json', '.config/opencode/opencode.jsonc'), scope=ALL),
        Place('opencode-record', '~/.config/opencode/agent-platform-skills.json', 'record', WHOLE,
              windows='%USERPROFILE%\\.config\\opencode\\agent-platform-skills.json', writes=('.config/opencode/agent-platform-skills.json',), scope=ALL),
        Place('opencode-mode', '~/.local/bin/opencode-mode', 'program', WHOLE,
              windows='%USERPROFILE%\\.local\\bin\\opencode-mode.cmd', writes=('.local/bin/opencode-mode', '.local/bin/opencode-mode.cmd')),
    ),
    'cursor': (
        Place('cursor-hooks', '~/.cursor/hooks.json', 'hooks', PART,
              writes=('.cursor/hooks.json',), scope=ALL),
        Place('cursor-connections', '~/.cursor/mcp.json', 'connections', PART,
              writes=('.cursor/mcp.json',), scope=ALL),
        Place('cursor-program', '~/.cursor/agent-platform/', 'program', WHOLE,
              writes=('.cursor/agent-platform/**',), scope=ALL),
    ),
    # ZCode reads one user configuration root, ~/.zcode: skills beside a receipt, the person's
    # own AGENTS.md between managed markers, and the hooks and channels of cli/config.json
    # (adapters/zcode/install.py).
    'zcode': (
        Place('zcode-rules', '~/.zcode/AGENTS.md', 'rules', PART,
              writes=('.zcode/AGENTS.md',), scope=ALL),
        Place('zcode-skills', '~/.zcode/skills/', 'skills', PART,
              writes=('.zcode/skills/**',), scope=ALL),
        Place('zcode-skills-record', '~/.zcode/agent-platform-skills.json', 'skills', WHOLE,
              writes=('.zcode/agent-platform-skills.json',), scope=ALL),
        Place('zcode-connections', '~/.zcode/cli/config.json', 'connections', PART,
              writes=('.zcode/cli/config.json',), scope=ALL),
        Place('zcode-hooks', '~/.zcode/cli/config.json', 'hooks', PART,
              writes=('.zcode/cli/config.json',), scope=ALL),
        Place('zcode-program', '~/.zcode/agent-platform/', 'program', WHOLE,
              writes=('.zcode/agent-platform/**',), scope=ALL),
    ),
    # Antigravity and Antigravity IDE read one customization root, ~/.gemini/config; everything
    # the platform gives them is its own plugin there (adapters/antigravity/install.py).
    'antigravity': (
        Place('antigravity-rules', f'~/.gemini/config/{ANTIGRAVITY_PLUGIN}/rules/AGENTS.md', 'rules', WHOLE,
              writes=(f'.gemini/config/{ANTIGRAVITY_PLUGIN}/rules/AGENTS.md',), scope=ALL),
        Place('antigravity-skills', f'~/.gemini/config/{ANTIGRAVITY_PLUGIN}/skills/', 'skills', WHOLE,
              writes=(f'.gemini/config/{ANTIGRAVITY_PLUGIN}/skills/**',), scope=ALL),
        Place('antigravity-connections', f'~/.gemini/config/{ANTIGRAVITY_PLUGIN}/mcp_config.json', 'connections', WHOLE,
              writes=(f'.gemini/config/{ANTIGRAVITY_PLUGIN}/mcp_config.json',), scope=ALL),
        Place('antigravity-program', f'~/.gemini/config/{ANTIGRAVITY_PLUGIN}/', 'program', WHOLE,
              writes=(f'.gemini/config/{ANTIGRAVITY_PLUGIN}/plugin.json', f'.gemini/config/{ANTIGRAVITY_PLUGIN}/install.json',
                      f'.gemini/config/{ANTIGRAVITY_PLUGIN}/hooks.json',
                      f'.gemini/config/{ANTIGRAVITY_PLUGIN}/scripts/work_session_hook.py',
                      f'.gemini/config/{ANTIGRAVITY_PLUGIN}/{FOLLOWER_SKILLS_RECEIPT}'), scope=ALL),
    ),
    'claude-desktop': (
        Place('claude-desktop-connections', '~/Library/Application Support/Claude/claude_desktop_config.json', 'connections', PART,
              windows='%APPDATA%\\Claude\\claude_desktop_config.json', writes=('Library/Application Support/Claude/claude_desktop_config.json', 'AppData/Roaming/Claude/claude_desktop_config.json'), scope=ALL),
    ),
}

COMPUTER: tuple[Place, ...] = (
    Place('computer-client', '~/.agent-platform/client/', 'program', WHOLE,
          writes=('.agent-platform/client/**',)),
    Place('computer-keys', '~/.agent-platform/agents/', 'keys', WHOLE,
          writes=('.agent-platform/agents/**',)),
    Place('computer-releases', '~/.agent-platform/releases/', 'program', WHOLE,
          writes=('.agent-platform/releases/**',)),
    Place('computer-space', '~/.agent-platform/organization-skills/, projects/, context-passports/', 'record', WHOLE,
          writes=('.agent-platform/organization-skills/**', '.agent-platform/projects/**', '.agent-platform/context-passports/**', '.agent-platform/onboarding/**', '.agent-platform/learning-loop/**', '.agent-platform/work-sessions/**', '.agent-platform/usage/**')),
    Place('computer-schedule', '~/Library/LaunchAgents/com.artificial-memory.sync.<id>.plist', 'schedule', WHOLE,
          windows='Task Scheduler: Artificial Memory Sync (<id>)', writes=('Library/LaunchAgents/*.plist',), condition='terminal_connection'),
    Place('computer-agent-work', '~/.agent-platform/client/agent-work/', 'schedule', WHOLE,
          writes=('.agent-platform/client/agent-work/**',), condition='agent_work'),
    # The private home the release is installed into, and the record of what each folder got.
    Place('computer-activation', '~/.agent-platform/activation/', 'program', WHOLE,
          writes=('.agent-platform/activation/**',), scope=SELECTED),
)

PROJECTS: tuple[Place, ...] = (
    Place('project-skills', '<project>/.claude/skills/, <project>/.agents/skills/', 'skills', PART,
          writes=('<project>/.claude/skills/*', '<project>/.agents/skills/*', '<project>/.git/info/exclude'), condition='project_folder'),
    Place('project-grants', '<project>/.agent-platform/profile-grants/', 'settings', WHOLE,
          writes=('<project>/.agent-platform/profile-grants/*',), condition='project_profiles'),
    # What each app reads at project level (sync_activation_folders.py), in the selected folders.
    Place('project-activation', '<project>/.claude/, <project>/.codex/, <project>/.agents/skills/, <project>/.cursor/, '
          '<project>/.opencode/, <project>/.kimi-code/, <project>/.agents/plugins/artificial-memory/', 'rules', PART,
          writes=('<project>/.claude/rules/artificial-memory.md', '<project>/.claude/settings.local.json',
                  '<project>/.claude/skills/*', '<project>/.codex/config.toml', '<project>/.codex/hooks.json',
                  '<project>/.agents/skills/*', '<project>/.cursor/mcp.json', '<project>/.cursor/hooks.json',
                  '<project>/.opencode/opencode.json', '<project>/.opencode/skills/*', '<project>/.kimi-code/AGENTS.md',
                  '<project>/.kimi-code/skills/*', '<project>/.kimi-code/mcp.json',
                  '<project>/.agents/plugins/artificial-memory/**', '<project>/.git/info/exclude'),
          scope=SELECTED),
)


def _windows_path(place: Place) -> str:
    if place.windows:
        return place.windows
    path = place.path
    return ("%USERPROFILE%" + path[1:] if path.startswith("~") else path).replace("/", "\\")


def _place(place: Place) -> dict:
    value = {"id": place.id, "kind": place.kind, "ownership": place.ownership,
             "path": {"macos": place.path, "windows": _windows_path(place)}}
    if place.condition:
        value["condition"] = place.condition
    if place.scope:
        value["scope"] = place.scope
    return value


def footprint_places() -> list[Place]:
    return [place for places in APPS.values() for place in places] + list(COMPUTER) + list(PROJECTS)


def footprint_document() -> dict:
    """The places, for the applications that show them; the words for each are theirs (see the top)."""

    return {
        "version": FOOTPRINT_VERSION,
        "apps": [{"id": app, "folders": {"macos": [mac for mac, _ in APP_FOLDERS[app]],
                                          "windows": [windows for _, windows in APP_FOLDERS[app]]},
                  "places": [_place(place) for place in places]}
                 for app, places in APPS.items()],
        "computer": [_place(place) for place in COMPUTER],
        "projects": [_place(place) for place in PROJECTS],
        # Where the client looks for a project's folder when an agent takes its tasks (reads).
        "codeFolders": [f"~/{name}" for name in CODE_FOLDERS],
    }


def claude_desktop_configs(home: Path) -> list[Path]:
    """The Claude chat app's config wherever it can be: macOS, Windows, Linux."""
    configs = [home / "Library/Application Support/Claude/claude_desktop_config.json",
               home / "AppData/Roaming/Claude/claude_desktop_config.json",
               home / ".config/Claude/claude_desktop_config.json"]
    # Windows: where the installer wrote it (sync_app_agents.claude_desktop_config), which is
    # %APPDATA% and not always the roaming folder under the home.
    appdata = os.environ.get("APPDATA")
    if appdata and home == Path.home() and sys.platform == "win32":
        configured = Path(appdata) / "Claude" / "claude_desktop_config.json"
        if configured not in configs:
            configs.append(configured)
    return configs


# ---------------------------------------------------------------- taking it away

def _write(path: Path, content: str) -> None:
    from install_managed_mcp_servers import atomic_write

    mode = path.stat().st_mode & 0o777 if path.exists() else None
    atomic_write(path, content)
    if mode is not None:
        os.chmod(path, mode)


def _read_json(path: Path) -> dict | None:
    """A JSON object from a file, None when there is none; raises ValueError when it is not one."""
    if not path.is_file():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"not a JSON object: {path.name}")
    return value


def _write_json_or_remove(path: Path, value: dict, empty: tuple[str, ...] = ()) -> None:
    """Write `value` back; the containers in `empty` that are left empty go, and a file with
    nothing left in it goes too: the platform made it, or it said nothing before."""
    for key in empty:
        if key in value and value[key] in ({}, []):
            del value[key]
    if not value:
        path.unlink()
    else:
        _write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _remove_text_or_file(path: Path, content: str) -> None:
    if content.strip():
        _write(path, content)
    else:
        path.unlink()


def remove_marked_blocks(path: Path, style: str = "html") -> bool:
    """Every block this platform marked in a person's text file; the file goes when nothing else is in it."""
    if not path.is_file():
        return False
    original = path.read_text(encoding="utf-8")
    pattern = _HTML_BLOCK if style == "html" else _HASH_BLOCK
    updated = pattern.sub("\n", original).strip("\n")
    updated = updated + "\n" if updated.strip() else ""
    if updated == original:
        return False
    _remove_text_or_file(path, updated)
    return True


def tree_digest(root: Path) -> str:
    """agent_platform_core.project_profiles.tree_digest, word for word (a test holds them equal)."""
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def recorded_skills(receipt: dict | None) -> dict[str, str | None]:
    """agent_platform_core.managed_skills.recorded_from_receipt: what a receipt proves is ours."""
    receipt = receipt or {}
    digests = receipt.get("managed_skill_digests")
    if isinstance(digests, dict):
        return {key: value for key, value in digests.items() if isinstance(key, str) and isinstance(value, str)}
    recorded: dict[str, str | None] = {key: None for key in receipt.get("skills") or [] if isinstance(key, str)}
    external = receipt.get("managed_external_skill_digests")
    if isinstance(external, dict):
        recorded.update({key: value for key, value in external.items() if isinstance(key, str) and isinstance(value, str)})
    return recorded


_SKILL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def retire_skills(skills_root: Path, recorded: dict[str, str | None], backup_root: Path) -> tuple[list[str], list[str]]:
    """Take the platform's skills out of a skills folder, by the record its installer kept.

    The installers' own rule for a skill that is no longer delivered: an unchanged copy goes, a
    copy someone edited (or one recorded without a digest) is moved to the backups. Returns
    (removed, backed up). The folder goes when it is left empty."""
    removed, backed_up = [], []
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    for identifier, digest in sorted(recorded.items()):
        destination = skills_root / identifier
        if not _SKILL_ID.fullmatch(identifier) or not destination.is_dir() or destination.is_symlink():
            continue
        if digest is not None and skill_digest(destination) == digest:
            shutil.rmtree(destination)
            removed.append(identifier)
        else:
            target = backup_root / identifier / stamp
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(destination), str(target))
            backed_up.append(identifier)
    if skills_root.is_dir() and not any(skills_root.iterdir()):
        skills_root.rmdir()
    return removed, backed_up


def _remove_git_excludes(project_root: Path, patterns: set[str]) -> None:
    exclude = project_root / ".git" / "info" / "exclude"
    if not exclude.is_file():
        return
    lines = exclude.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line not in patterns]
    if len(kept) != len(lines):
        exclude.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")


def _remove_empty_dirs(*paths: Path) -> None:
    for path in paths:
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()


class Roots(NamedTuple):
    home: Path
    claude: Path
    codex: Path
    kimi: Path
    opencode: Path
    cursor: Path
    antigravity: Path
    zcode: Path
    bin: Path
    client: Path
    platform: Path
    # Per app, the records of the organization's skills that describe these homes (the private
    # home of the selected projects keeps records of its own, and goes as a whole).
    organization_records: dict[str, tuple[Path, ...]]

    @property
    def skills(self) -> dict[str, Path]:
        return {"claude": self.claude / "skills", "codex": self.codex / "skills",
                "kimi": self.kimi / "skills", "opencode": self.opencode / "skills"}


def roots_for(args: argparse.Namespace, home: Path, *, set_aside_only: bool = False) -> Roots:
    """The apps' own homes, as the arguments of a run name them (they always name those)."""
    configured_kimi = os.environ.get("KIMI_CODE_HOME")
    kimi = Path(configured_kimi).expanduser() if configured_kimi and home == Path.home() else home / ".kimi-code"
    records = {app: tuple(person_organization_records(home, app, set_aside_only=set_aside_only))
               for app in ("claude", "codex", "kimi", "opencode", "zcode")}
    return Roots(home=home,
                 claude=getattr(args, "claude_root", None) or home / ".claude",
                 codex=getattr(args, "codex_root", None) or home / ".codex",
                 kimi=kimi, opencode=home / ".config" / "opencode", cursor=home / ".cursor",
                 antigravity=home / ".gemini" / "config", zcode=home / ".zcode",
                 bin=getattr(args, "bin_dir", None) or home / ".local" / "bin",
                 client=home / ".agent-platform" / "client", platform=home / ".agent-platform",
                 organization_records=records)


def backup_root(roots: Roots, app: str) -> Path:
    return roots.platform / "backups" / "skills" / app


# Each remover takes the roots and the report and says what it did. A place that cannot be
# read or rewritten safely is left alone and named in report["left"].

def _rules(attribute: str, name: str, style: str = "html"):
    return lambda roots, report: remove_marked_blocks(getattr(roots, attribute) / name, style)


def _app_skills(app: str, root_attribute: str, receipt: str):
    """The platform's skills of an app and the organization's (and personal) skills there, by
    the records that describe this home (Roots.organization_records)."""
    def remover(roots: Roots, report: dict) -> bool:
        app_root = getattr(roots, root_attribute)
        skills_root = app_root / "skills"
        changed = False
        for receipt_path in (app_root / receipt, *roots.organization_records[app]):
            try:
                recorded = recorded_skills(_read_json(receipt_path))
            except (OSError, ValueError):
                report["left"].append(f"{app}-skills")
                continue
            removed, backed_up = retire_skills(skills_root, recorded, backup_root(roots, app))
            report["backedUp"].extend(f"{app}:{identifier}" for identifier in backed_up)
            changed = changed or bool(removed or backed_up)
        return changed
    return remover


def _codex_hooks(roots: Roots, report: dict) -> bool:
    """~/.codex/hooks.json: the entries that run a script of the platform or of one of its skills."""
    path = roots.codex / "hooks.json"
    value = _read_json(path)
    if value is None:
        return False
    hooks = value.get("hooks")
    if not isinstance(hooks, dict):
        return False
    skills = recorded_skills(_read_json(roots.codex / RELEASE_RECEIPT))
    markers = [".codex/agent-platform/scripts/", *(f".codex/skills/{skill}/" for skill in skills)]
    changed = False
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        kept = [entry for entry in entries
                if not any(marker in json.dumps(entry, ensure_ascii=False).replace("\\\\", "/") for marker in markers)]
        if len(kept) != len(entries):
            changed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if changed:
        _write_json_or_remove(path, value, ("hooks",))
    return changed


def _claude_settings(roots: Roots, report: dict) -> bool:
    """~/.claude/settings.json: the platform's hooks and the two settings its installer added."""
    path = roots.claude / "settings.json"
    value = _read_json(path)
    if value is None:
        return False
    changed = False
    hooks = value.get("hooks")
    if isinstance(hooks, dict):
        for event in list(hooks):
            entries = hooks[event]
            if not isinstance(entries, list):
                continue
            kept = [entry for entry in entries if CLAUDE_HOOK_MARKER not in json.dumps(entry, ensure_ascii=False)]
            if len(kept) != len(entries):
                changed = True
                if kept:
                    hooks[event] = kept
                else:
                    del hooks[event]
    line = value.get("statusLine")
    if isinstance(line, dict) and CLAUDE_STATUSLINE_MARKER in str(line.get("command", "")).replace("\\", "/"):
        # The platform's status line gives the person's own back, as it was before.
        wrapped = _read_json(roots.claude / "agent-platform" / "statusline-wrapped.json") or {}
        own = wrapped.get("statusLine")
        if isinstance(own, dict):
            value["statusLine"] = own
        else:
            del value["statusLine"]
        changed = True
    environment = value.get("env")
    if isinstance(environment, dict):
        expected = {"AGENT_SKILLS_ROOT": roots.claude / "skills",
                    "AGENT_LEARNING_GATE_ROOT": roots.home / ".agent-platform" / "learning-loop" / "state"}
        for key, path_value in expected.items():
            current = environment.get(key)
            if isinstance(current, str) and Path(current).resolve() == path_value.resolve():
                del environment[key]
                changed = True
    if changed:
        _write_json_or_remove(path, value, ("hooks", "env"))
    return changed


def _kimi_hooks(roots: Roots, report: dict) -> bool:
    return remove_marked_blocks(roots.kimi / "config.toml", "hash")


def _opencode_instructions(roots: Roots, report: dict) -> bool:
    """The entry of OpenCode's config that points at the platform's rules."""
    ours = (roots.opencode / "agent-platform" / "AGENTS.md").resolve()
    changed = False
    for path in (roots.opencode / "opencode.json", roots.opencode / "opencode.jsonc"):
        if not path.is_file():
            continue
        try:
            value = _read_json(path)
        except ValueError:
            # Comments: the installer writes plain JSON, so the person wrote these. Not ours to rewrite.
            if str(ours) in path.read_text(encoding="utf-8"):
                report["left"].append("opencode-instructions")
            continue
        instructions = value.get("instructions") if value else None
        if not isinstance(instructions, list):
            continue
        kept = [item for item in instructions if not (isinstance(item, str) and Path(item).resolve() == ours)]
        if len(kept) != len(instructions):
            value["instructions"] = kept
            _write_json_or_remove(path, value, ("instructions", "mcp"))
            changed = True
    return changed


def _whole(*relative: str, root: str = "home"):
    """Files and folders that are the platform's alone."""
    def remover(roots: Roots, report: dict) -> bool:
        base = getattr(roots, root)
        changed = False
        for name in relative:
            path = base / name
            if path.is_symlink() or path.is_file():
                path.unlink()
                changed = True
            elif path.is_dir():
                shutil.rmtree(path)
                changed = True
        # A folder the platform's file was the only thing in (OpenCode's plugins).
        _remove_empty_dirs(*{(base / name).parent for name in relative if (base / name).parent != base})
        return changed
    return remover


def _launchers(app: str):
    """The mode commands in ~/.local/bin, recognized by the runner they start."""
    def remover(roots: Roots, report: dict) -> bool:
        changed = False
        for name in MODE_LAUNCHERS[app]:
            path = roots.bin / name
            try:
                content = path.read_text(encoding="utf-8") if path.is_file() else ""
            except (OSError, UnicodeError):
                continue
            if LAUNCHER_MARKER in content.replace("\\", "/"):
                path.unlink()
                changed = True
        _remove_empty_dirs(roots.bin)
        return changed
    return remover


def _prune(path: Path, keys: tuple[str, ...]) -> bool:
    """Drop the containers in `keys` that are empty; the file goes when nothing else is left in it."""
    try:
        value = _read_json(path)
    except (OSError, ValueError):
        return False
    emptied = [key for key in keys if value is not None and key in value and value[key] in ({}, [])]
    if not emptied:
        return False
    for key in emptied:
        del value[key]
    # Cursor's hooks file carries its format version and nothing else once the hooks are out.
    if not value or (path.name == "hooks.json" and value == {"version": 1}):
        path.unlink()
    else:
        _write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    return True


def _empty_containers(app: str):
    """What the removal of the connections (sync_disconnect) leaves empty in a file the platform
    may have made: an empty server list goes, and the file with it when nothing else is in it."""

    def files(roots: Roots) -> list[tuple[Path, tuple[str, ...]]]:
        if app == "claude-desktop":
            return [(path, ("mcpServers",)) for path in claude_desktop_configs(roots.home)]
        return {"claude": [(roots.home / ".claude.json", ("mcpServers",))],
                "codex": [],
                "kimi": [(roots.kimi / "mcp.json", ("mcpServers",))],
                "opencode": [(roots.opencode / "opencode.json", ("mcp", "instructions"))],
                "cursor": [(roots.cursor / "mcp.json", ("mcpServers",)), (roots.cursor / "hooks.json", ("hooks",))]}[app]

    def remover(roots: Roots, report: dict) -> bool:
        changed = False
        for path, keys in files(roots):
            changed = _prune(path, keys) or changed
        if app == "codex":
            config = roots.codex / "config.toml"
            if config.is_file() and not config.read_text(encoding="utf-8").strip():
                config.unlink()
                changed = True
        return changed
    return remover


def _project_folders(roots: Roots, report: dict) -> bool:
    """Skills and profile grants the platform placed in project folders, by the records it kept,
    and the lines it added to their .git/info/exclude."""
    changed = False
    organization = roots.platform / "organization-skills" / "projects"
    for receipt_path in sorted(organization.glob("*/*.json")) if organization.is_dir() else []:
        provider = receipt_path.stem
        try:
            receipt = _read_json(receipt_path) or {}
        except (OSError, ValueError):
            report["left"].append("project-skills")
            continue
        project_root = Path(receipt["projectRoot"]) if isinstance(receipt.get("projectRoot"), str) else None
        if provider not in PROJECT_SKILL_DIRECTORIES or project_root is None or not project_root.is_dir():
            continue
        recorded = recorded_skills(receipt)
        removed, backed_up = retire_skills(project_root / PROJECT_SKILL_DIRECTORIES[provider], recorded,
                                           backup_root(roots, provider))
        report["backedUp"].extend(f"{provider}:{identifier}" for identifier in backed_up)
        base = PROJECT_SKILL_DIRECTORIES[provider]
        _remove_git_excludes(project_root, {f"/{base}/{skill}/" for skill in recorded})
        _remove_empty_dirs(project_root / Path(base).parent)
        changed = changed or bool(removed or backed_up)
    # Profiles: the receipt names the folder by a digest of its path; the folders a person
    # mapped to projects are where to look for it.
    profiles = roots.platform / "projects"
    folders = [Path(item["localPath"]) for item in (_read_local_json(roots.platform / "project-mappings.json").get("projects") or [])
               if isinstance(item, dict) and isinstance(item.get("localPath"), str)]
    by_mapping = {hashlib.sha256(str(folder.resolve()).encode("utf-8")).hexdigest()[:16]: folder.resolve() for folder in folders}
    for receipt_path in sorted(profiles.glob("*/*/*.json")) if profiles.is_dir() else []:
        provider = receipt_path.stem
        project_root = by_mapping.get(receipt_path.parent.name)
        try:
            receipt = _read_json(receipt_path) or {}
        except (OSError, ValueError):
            receipt = {}
        components = [item for item in receipt.get("components") or [] if isinstance(item, dict)]
        if project_root is None or not project_root.is_dir() or provider not in PROJECT_SKILL_DIRECTORIES:
            if components:
                report["left"].append("project-profiles")
            continue
        skills_root = project_root / PROJECT_SKILL_DIRECTORIES[provider]
        for item in components:
            name = item.get("destination")
            destination = skills_root / name if isinstance(name, str) and _SKILL_ID.fullmatch(name) else None
            if destination is None or not destination.is_dir():
                continue
            if tree_digest(destination) == item.get("installedDigest"):
                shutil.rmtree(destination)
            else:
                target = backup_root(roots, provider) / name / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(destination), str(target))
                report["backedUp"].append(f"{provider}:{name}")
            changed = True
        for grant in receipt.get("grants") or []:
            profile = grant.get("profileId") if isinstance(grant, dict) else None
            if isinstance(profile, str) and _SKILL_ID.fullmatch(profile):
                path = project_root / PROFILE_GRANTS / f"{profile}.json"
                if path.is_file():
                    path.unlink()
                    changed = True
        _remove_git_excludes(project_root, {f"/{PROJECT_SKILL_DIRECTORIES[provider]}/agent-platform--*/",
                                            f"/{PROFILE_GRANTS}/"})
        _remove_empty_dirs(skills_root, skills_root.parent, project_root / PROFILE_GRANTS, project_root / ".agent-platform")
    return changed


def _schedule_files(roots: Roots, report: dict, client_id: str | None = None) -> bool:
    """The launcher of the hourly job, when it is this connection's (or nobody's)."""
    owner = _read_local_json(roots.client / "scheduled-task.json").get("clientId")
    if owner not in (None, client_id):
        return False
    changed = False
    for name in SCHEDULE_FILES:
        path = roots.client / name
        if path.is_file():
            path.unlink()
            changed = True
    return changed


def _activation(roots: Roots, report: dict) -> bool:
    """The selected project folders give back what they were given, by the record each keeps (and
    Claude Code's config its entries for them), and the private home goes with those records."""
    root = activation_root(roots.home)
    if not root.exists():
        return False
    clear_selected(roots.home)
    shutil.rmtree(root)
    return True


def _consents(roots: Roots, report: dict) -> bool:
    changed = False
    for name in CONSENT_FILES:
        path = roots.client / name
        if path.is_file():
            path.unlink()
            changed = True
    return changed


# Place -> what removes it. The connections themselves (MCP entries) and the keys, the
# credential, the hourly job and the dispatchers are removed by sync_disconnect and
# sync_agent_work; their places name that here so that nothing shown is left without a way out.
def _antigravity_plugin(roots: Roots, report: dict) -> bool:
    """The platform's plugin in Antigravity, as a whole: only when its receipt says it is ours."""
    plugin = roots.antigravity / ANTIGRAVITY_PLUGIN
    if not plugin.is_dir():
        return False
    receipt = _read_json(plugin / "install.json") or {}
    if receipt.get("installedBy") != "agent-platform":
        report["left"].append("antigravity-program")
        return False
    shutil.rmtree(plugin)
    _remove_empty_dirs(plugin.parent)
    return True


DISCONNECT_OWNED = "sync_disconnect"
REMOVERS = {
    "claude-rules": _rules("claude", "CLAUDE.md"),
    "claude-skills": _app_skills("claude", "claude", RELEASE_RECEIPT),
    "claude-hooks": _claude_settings,
    "claude-connections": _empty_containers("claude"),
    "claude-program": _whole("agent-platform", root="claude"),
    "claude-record": _whole(RELEASE_RECEIPT, root="claude"),
    "claude-mode": _launchers("claude"),
    "codex-rules": _rules("codex", "AGENTS.md"),
    "codex-skills": _app_skills("codex", "codex", RELEASE_RECEIPT),
    "codex-hooks": _codex_hooks,
    "codex-connections": _empty_containers("codex"),
    "codex-profiles": _whole(*CODEX_PROFILES, root="codex"),
    "codex-program": _whole("agent-platform", root="codex"),
    "codex-record": _whole(RELEASE_RECEIPT, root="codex"),
    "kimi-rules": _rules("kimi", "AGENTS.md"),
    "kimi-skills": _app_skills("kimi", "kimi", FOLLOWER_SKILLS_RECEIPT),
    "kimi-hooks": _kimi_hooks,
    "kimi-connections": _empty_containers("kimi"),
    "kimi-program": _whole("agent-platform", root="kimi"),
    "kimi-record": _whole(FOLLOWER_SKILLS_RECEIPT, root="kimi"),
    "kimi-mode": _launchers("kimi"),
    "opencode-program": _whole("agent-platform", root="opencode"),
    "opencode-skills": _app_skills("opencode", "opencode", FOLLOWER_SKILLS_RECEIPT),
    "opencode-plugin": _whole(OPENCODE_PLUGIN, root="opencode"),
    "opencode-connections": lambda roots, report: _opencode_instructions(roots, report) | _empty_containers("opencode")(roots, report),
    "opencode-record": _whole(FOLLOWER_SKILLS_RECEIPT, root="opencode"),
    "opencode-mode": _launchers("opencode"),
    "cursor-hooks": DISCONNECT_OWNED,  # sync_disconnect.remove_cursor_hooks
    "cursor-connections": _empty_containers("cursor"),
    "cursor-program": DISCONNECT_OWNED,  # sync_disconnect.remove_cursor_hooks
    "antigravity-rules": _antigravity_plugin,
    "antigravity-skills": _antigravity_plugin,
    "antigravity-connections": _antigravity_plugin,
    "antigravity-program": _antigravity_plugin,
    "zcode-rules": _rules("zcode", "AGENTS.md"),
    "zcode-skills": _app_skills("zcode", "zcode", FOLLOWER_SKILLS_RECEIPT),
    "zcode-skills-record": _whole(FOLLOWER_SKILLS_RECEIPT, root="zcode"),
    "zcode-connections": DISCONNECT_OWNED,  # sync_disconnect.remove_zcode_access
    "zcode-hooks": DISCONNECT_OWNED,  # sync_disconnect.remove_zcode_hooks
    "zcode-program": _whole("agent-platform", root="zcode"),
    "claude-desktop-connections": _empty_containers("claude-desktop"),  # the entries: sync_disconnect
    "computer-client": DISCONNECT_OWNED,  # its records go there; the program itself stays (REMOVAL)
    "computer-keys": DISCONNECT_OWNED,  # ACCESS_DIRECTORIES
    "computer-releases": "kept",  # the verified releases stay (REMOVAL)
    "computer-space": DISCONNECT_OWNED,  # ACCESS_DIRECTORIES, after the skills above were retired by their records
    "computer-schedule": DISCONNECT_OWNED,  # the job; its launcher files: _schedule_files
    "computer-agent-work": "sync_agent_work",  # stop_agent_work
    "project-skills": _project_folders,
    "project-grants": _project_folders,
    "project-activation": _activation,
    "computer-activation": _activation,
}
# Run once whatever the places: the order matters where one record leads to another.
ORDER = (
    # The selected folders and the private home first: their records name nothing in the apps' homes.
    "project-activation",
    # Records first read, then removed: skills by their receipts, hooks by the skills.
    "codex-hooks", "claude-skills", "codex-skills", "kimi-skills", "opencode-skills", "zcode-skills",
    "project-skills", "zcode-rules",
    "claude-rules", "codex-rules", "kimi-rules", "claude-hooks", "kimi-hooks", "opencode-connections",
    "claude-program", "codex-program", "kimi-program", "opencode-program", "opencode-plugin",
    "zcode-program", "zcode-skills-record",
    "claude-record", "codex-record", "kimi-record", "opencode-record", "codex-profiles",
    "claude-mode", "kimi-mode", "opencode-mode",
    "claude-connections", "codex-connections", "kimi-connections", "cursor-connections", "claude-desktop-connections",
    "antigravity-program",
)


def _remove(roots: Roots, places: set[str], report: dict[str, list[str]]) -> None:
    done: set[object] = set()
    for place in ORDER:
        remover = REMOVERS[place]
        if place not in places or remover in done:
            continue
        done.add(remover)
        try:
            if remover(roots, report):
                report["removed"].append(place)
        except (OSError, ValueError, UnicodeError, RuntimeError):
            report["left"].append(place)


def remove_platform_footprint(args: argparse.Namespace, home: Path | None = None) -> dict[str, list[str]]:
    """Take everything this platform put into the apps and project folders out again (disconnect).

    Runs before sync_disconnect removes the records under ~/.agent-platform, which say what is
    ours, and after it took out the connections. Returns {"removed": [place ids], "left":
    [what could not be removed safely], "backedUp": ["app:skill"]}."""
    home = home or Path.home()
    # Which records describe the apps' homes is read before the private home and its state go.
    roots = roots_for(args, home)
    report: dict[str, list[str]] = {"removed": [], "left": [], "backedUp": []}
    _remove(roots, set(REMOVERS), report)
    try:
        if _schedule_files(roots, report, getattr(args, "client_id", None)):
            report["removed"].append("schedule-launcher")
        if _consents(roots, report):
            report["removed"].append("consents")
    except OSError:
        report["left"].append("client-records")
    return report


def retire_from_app_homes(args: argparse.Namespace, home: Path | None = None) -> dict[str, list[str]]:
    """The computer moves to the selected projects: the places of every project leave the apps'
    own homes, by the same removers as a disconnect. The selected folders have the platform by
    then (sync_activation.apply_activation), installed from the private home.

    The connections themselves and Cursor's hooks are taken out by sync_disconnect first
    (sync_activation.retire_person_homes), so the containers they leave empty go here. The
    records of the organization's skills are the ones set aside for these homes on entering the
    scope (the usual ones describe the private home by now); each goes once its skills did."""
    home = home or Path.home()
    roots = roots_for(args, home, set_aside_only=True)
    report: dict[str, list[str]] = {"removed": [], "left": [], "backedUp": []}
    places = {place.id for place in footprint_places() if place.scope == ALL}
    _remove(roots, places, report)
    for app, records in roots.organization_records.items():
        if f"{app}-skills" not in report["left"]:
            for record in records:
                record.unlink(missing_ok=True)
    return report
