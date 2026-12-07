"""Artificial Memory in the selected project folders only, by the means each AI app has there.

A computer is in one of two activation scopes (the owner's choice, kept by the service):

- ``all_projects``: the client installs the platform into each app's home (~/.claude, ~/.codex,
  ...), and every session of the app, in any folder, has it;
- ``selected_projects``: the client installs the very same into a private home no app reads
  (``~/.agent-platform/activation/home``), and this file carries that installation into each
  selected project folder in the form the app reads there. A session outside those folders
  runs as if Artificial Memory were not on the computer.

What each app reads at project level, and so what goes where:

- Claude Code: ``.claude/rules/artificial-memory.md`` (instructions), ``.claude/skills/<id>/``,
  the hooks and their environment in ``.claude/settings.local.json``, and the MCP servers in the
  person's ``~/.claude.json`` under ``projects["<folder>"].mcpServers`` (the "local" scope: never
  in the folder, found from every subfolder and every worktree of the repository);
- Codex: ``.agents/skills/<id>/`` and ``.codex/config.toml`` (``developer_instructions`` and the
  ``mcp_servers`` tables) with ``.codex/hooks.json``. Codex reads a project's config and hooks
  only once the person trusted the project in Codex; skills it reads either way;
- Cursor: ``.cursor/mcp.json`` and ``.cursor/hooks.json``;
- OpenCode: ``.opencode/opencode.json`` (servers, the instructions file and the plugin, both kept
  in the private home) and ``.opencode/skills/<id>/``;
- Antigravity: the platform's plugin ``.agents/plugins/artificial-memory/`` (its rules, skills and
  MCP servers), a copy of the one in the private home; Antigravity discovers the plugins of a
  workspace under ``.agents/plugins/`` from the folder up to the repository root;
- Kimi Code: ``.kimi-code/AGENTS.md``, ``.kimi-code/skills/<id>/`` and ``.kimi-code/mcp.json``
  (Kimi reads that one only when a session starts in the folder itself); Kimi has no hooks of a
  project.

Rules that hold for every app:

- nothing of the person's is changed: a file that git tracks is never written, a skill, a server
  or a file of the same name that is not ours is left and reported, and a config of the person's
  gets only our entries, which are taken out again exactly;
- nothing written here reaches git: every file this file creates in a working copy is listed in
  the repository's ``info/exclude`` (never in the person's ``.gitignore``);
- no secret is written into a working copy: a server entry with headers or environment (a token)
  goes only where the app keeps it outside the folder (Claude Code), and is reported elsewhere;
- what was written is recorded per folder (``~/.agent-platform/activation/folders/<id>.json``),
  and is what is taken out when the folder leaves, the scope changes or the computer disconnects.

This file is a part of `sync_client.py`, the entry point, and imports nothing of the client: the
run of a sync (sync_activation.py), the disconnect and the work dispatchers (for the worktree of a
task) all use it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

SCOPES = ("all_projects", "selected_projects")
APPS = ("claude", "codex", "cursor", "opencode", "kimi", "antigravity", "kiro", "deepseek")
RECEIPT_VERSION = 1
STATE_VERSION = 1
# What a folder's apps report, in codes (Console says what each means).
ISSUES = frozenset({
    "tracked_file",       # a file the app reads there is tracked by git: left as it is
    "name_taken",         # a skill, a server or a file of that name is the person's: left as it is
    "config_unreadable",  # a config of the person's that is not plain JSON or TOML: left as it is
    "untrusted",          # Codex reads the project's config and hooks only once the person trusts it
    "instructions_taken",  # the project's Codex config has developer_instructions of the person's
    "secret_not_in_project",  # a server with a token is never written into a working copy
    "mcp_folder_only",    # Kimi reads the project's servers only in a session started in the folder
    "hooks_unsupported",  # the app has no hooks of a project (Kimi)
})
IGNORED_NAMES = {"__pycache__", ".DS_Store"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}
EXCLUDE_START = "# agent-platform:activation:{id}:start"
EXCLUDE_END = "# agent-platform:activation:{id}:end"
TOML_TOP = ("# agent-platform:activation:start", "# agent-platform:activation:end")
TOML_TABLES = ("# agent-platform:activation-servers:start", "# agent-platform:activation-servers:end")
MARKDOWN_BLOCK = ("<!-- agent-platform:activation:start -->", "<!-- agent-platform:activation:end -->")
SECRET_FIELDS = frozenset({"headers", "http_headers", "env", "env_http_headers", "environment"})
CLAUDE_RULES_FILE = ".claude/rules/artificial-memory.md"
# The folder of the platform's plugin in Antigravity (adapters/antigravity/install.py).
ANTIGRAVITY_PLUGIN = "artificial-memory"
# The record of the organization's skills in an app's own home, set aside while the private home's
# install keeps the usual one (organization-skills/<app>.json).
PERSON_RECORD_SUFFIX = ".person.json"


# --- where things are ----------------------------------------------------------------------------

def activation_root(home: Path) -> Path:
    return home / ".agent-platform" / "activation"


def staging_home(home: Path) -> Path:
    """The private home the platform is installed into in the scope of selected projects."""
    return activation_root(home) / "home"


def state_path(home: Path) -> Path:
    return activation_root(home) / "state.json"


def folder_id(folder: Path) -> str:
    return hashlib.sha256(str(folder).encode("utf-8")).hexdigest()[:16]


def receipt_path(home: Path, folder: Path) -> Path:
    return activation_root(home) / "folders" / f"{folder_id(folder)}.json"


class Homes(NamedTuple):
    """The homes of the apps: the person's own, or the private one of the selected scope. A run
    may name the homes of Claude Code and Codex itself (`--claude-root` and the others)."""
    root: Path
    kimi: Path | None = None
    claude_dir: Path | None = None
    claude_json: Path | None = None
    codex_dir: Path | None = None

    @property
    def claude(self) -> Path:
        return self.claude_dir or self.root / ".claude"

    @property
    def claude_config(self) -> Path:
        return self.claude_json or self.root / ".claude.json"

    @property
    def codex(self) -> Path:
        return self.codex_dir or self.root / ".codex"

    @property
    def cursor(self) -> Path:
        return self.root / ".cursor"

    @property
    def antigravity(self) -> Path:
        return self.root / ".gemini" / "config"

    @property
    def opencode(self) -> Path:
        return self.root / ".config" / "opencode"

    @property
    def kimi_home(self) -> Path:
        return self.kimi or self.root / ".kimi-code"


def person_homes(home: Path, *, claude_root: Path | None = None, claude_config: Path | None = None,
                 codex_root: Path | None = None) -> Homes:
    """The apps' own homes; Kimi's follows KIMI_CODE_HOME only for the real home of this process."""
    configured = os.environ.get("KIMI_CODE_HOME")
    kimi = Path(configured).expanduser() if configured and home == Path.home() else None
    return Homes(home, kimi, claude_root, claude_config, codex_root)


# --- small tools ---------------------------------------------------------------------------------

def now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def read_json_object(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_text(path: Path, content: str) -> None:
    """Replace a file in one step, private to the person (it may name their folders)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json(path: Path, value: Any) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _ignored(relative: PurePosixPath) -> bool:
    return any(part in IGNORED_NAMES for part in relative.parts) or relative.suffix in IGNORED_SUFFIXES


def tree_digest(path: Path) -> str:
    """Digest of a directory's files (build caches never count); of a file, its bytes."""
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    entries = []
    for item in sorted(path.rglob("*"), key=lambda candidate: PurePosixPath(candidate.relative_to(path).as_posix()).parts):
        relative = PurePosixPath(item.relative_to(path).as_posix())
        if item.is_file() and not _ignored(relative):
            entries.append((relative.as_posix(), hashlib.sha256(item.read_bytes()).hexdigest()))
    return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode("utf-8")).hexdigest()


def copy_tree(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{destination.name}-", dir=destination.parent) as temporary:
        staged = Path(temporary) / destination.name
        shutil.copytree(source, staged, ignore=lambda _d, names: {
            name for name in names if name in IGNORED_NAMES or Path(name).suffix in IGNORED_SUFFIXES})
        if destination.exists():
            shutil.rmtree(destination)
        staged.rename(destination)


def has_secret(entry: object) -> bool:
    """A server entry that carries headers or environment: what a token travels in."""
    return isinstance(entry, dict) and bool(SECRET_FIELDS & {key for key, value in entry.items() if value})


def home_relative_prefix(target: Path, home: Path) -> str:
    """How a hook command names `target`: under $HOME when it is there, so the same command works
    in every shell the app runs hooks with."""
    try:
        return "$HOME/" + target.relative_to(home).as_posix()
    except ValueError:
        return target.as_posix()


def rewrite_hook_commands(value: Any, app_dir: str, staged: str) -> Any:
    """The hook entries of a staged home name the app's own home ($HOME/.claude/...); in a project
    they run the copy kept in the private home."""
    if isinstance(value, dict):
        return {key: rewrite_hook_commands(item, app_dir, staged) for key, item in value.items()}
    if isinstance(value, list):
        return [rewrite_hook_commands(item, app_dir, staged) for item in value]
    if isinstance(value, str):
        return value.replace(f"$HOME/{app_dir}/", f"{staged}/")
    return value


# --- git -----------------------------------------------------------------------------------------

class GitUnavailable(RuntimeError):
    pass


def git_common_dir(folder: Path) -> Path | None:
    """The git directory a checkout (or a worktree of one) keeps its info/exclude in."""
    dot_git = folder / ".git"
    if dot_git.is_dir():
        return dot_git
    if not dot_git.is_file():
        return None
    text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
    if not text.startswith("gitdir:"):
        return None
    git_dir = Path(text[len("gitdir:"):].strip())
    git_dir = (git_dir if git_dir.is_absolute() else folder / git_dir).resolve()
    common = git_dir / "commondir"
    if common.is_file():
        return (git_dir / common.read_text(encoding="utf-8").strip()).resolve()
    return git_dir


def tracked_paths(folder: Path, candidates: list[str]) -> set[str]:
    """Which of these folder-relative paths (a directory ends with /) git tracks, or tracks
    something under."""
    if not candidates:
        return set()
    git = shutil.which("git")
    if git is None:
        raise GitUnavailable("git is not on this computer's PATH")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    completed = subprocess.run(
        [git, "-C", str(folder), "ls-files", "-z", "--", *[path.rstrip("/") for path in candidates]],
        capture_output=True, check=False, creationflags=flags,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_LITERAL_PATHSPECS": "1"},
    )
    if completed.returncode != 0:
        raise GitUnavailable(completed.stderr.decode("utf-8", errors="replace").strip()[:300] or "git ls-files failed")
    listed = [item for item in completed.stdout.decode("utf-8", errors="replace").split("\0") if item]
    tracked = set()
    for candidate in candidates:
        bare = candidate.rstrip("/")
        if any(item == bare or item.startswith(bare + "/") for item in listed):
            tracked.add(candidate)
    return tracked


def place_exclude_block(folder: Path, patterns: list[str]) -> None:
    """This folder's block in the repository's info/exclude; nothing else in the file changes."""
    common = git_common_dir(folder)
    if common is None:
        return
    exclude = common / "info" / "exclude"
    identity = folder_id(folder)
    start, end = EXCLUDE_START.format(id=identity), EXCLUDE_END.format(id=identity)
    current = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    pattern = re.compile(rf"(?:^|\n){re.escape(start)}\n.*?{re.escape(end)}\n?", re.DOTALL)
    kept = pattern.sub(lambda match: "\n" if match.group(0).startswith("\n") else "", current)
    if patterns:
        block = "\n".join([start, *sorted(set(patterns)), end]) + "\n"
        updated = kept + ("" if not kept or kept.endswith("\n") else "\n") + block
    else:
        updated = kept
    if updated != current:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        if updated:
            write_text(exclude, updated)
        else:
            exclude.unlink(missing_ok=True)


# --- what a folder should have -------------------------------------------------------------------

# Plain classes, not dataclasses: this file is also loaded by path under a name of the loader's
# choosing (tests/test_client_module_boundaries.py), where a dataclass cannot find its module.
class JsonEdit:
    """Entries of ours in one JSON file: `objects` puts value under key of the object at pointer,
    `appends` adds a value to the list at pointer. `target` is folder-relative, or an absolute
    path for a file outside the folder."""

    def __init__(self, target: str) -> None:
        self.target = target
        self.objects: list[tuple[tuple[str, ...], str, Any]] = []
        self.appends: list[tuple[tuple[str, ...], Any]] = []


class TomlEdit:
    """Our key at the top of a Codex config (`top`, developer_instructions) and our server tables."""

    def __init__(self, target: str) -> None:
        self.target = target
        self.top: str | None = None
        self.tables: dict[str, str] = {}


class Plan:
    """What one folder should have for one app."""

    def __init__(self, app: str, issues: set[str] | None = None) -> None:
        self.app = app
        self.files: dict[str, bytes] = {}
        self.dirs: dict[str, Path] = {}
        self.json: list[JsonEdit] = []
        self.toml: list[TomlEdit] = []
        self.blocks: dict[str, str] = {}  # a file the person may have -> our block in it
        self.issues: set[str] = set(issues or ())


def _skills(skills_root: Path, base: str) -> dict[str, Path]:
    if not skills_root.is_dir():
        return {}
    return {f"{base}/{path.name}/": path for path in sorted(skills_root.iterdir())
            if path.is_dir() and (path / "SKILL.md").is_file() and not path.name.startswith(".")}


def plan_claude(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    if not (staged.claude / "agent-platform-install.json").is_file():
        return None
    plan = Plan("claude")
    instructions = staged.claude / "CLAUDE.md"
    if instructions.is_file() and instructions.read_text(encoding="utf-8").strip():
        plan.files[CLAUDE_RULES_FILE] = instructions.read_bytes()
    plan.dirs.update(_skills(staged.claude / "skills", ".claude/skills"))
    settings = read_json_object(staged.claude / "settings.json") or {}
    prefix = home_relative_prefix(staged.claude, home)
    local = JsonEdit(".claude/settings.local.json")
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    for event, groups in sorted(hooks.items()):
        for group in groups if isinstance(groups, list) else []:
            local.appends.append((("hooks", event), rewrite_hook_commands(group, ".claude", prefix)))
    environment = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for key, value in sorted(environment.items()):
        if isinstance(value, str):
            # The client's own records (the learning gate's state) stay where they always are.
            value = value.replace(str(staged.root / ".agent-platform"), str(home / ".agent-platform"))
        local.objects.append((("env",), key, value))
    if local.objects or local.appends:
        plan.json.append(local)
    servers = (read_json_object(staged.claude_config) or {}).get("mcpServers")
    if isinstance(servers, dict) and servers:
        # The "local" scope of Claude Code: kept in the person's ~/.claude.json, never in the folder.
        edit = JsonEdit(str(person.claude_config))
        for key, entry in sorted(servers.items()):
            edit.objects.append((("projects", claude_project_key(folder), "mcpServers"), key, entry))
        plan.json.append(edit)
    return plan


def claude_project_key(folder: Path) -> str:
    """How Claude Code names a project in ~/.claude.json: its path, with forward slashes on Windows."""
    return folder.as_posix() if os.name == "nt" else str(folder)


def codex_server_text(content: str, key: str) -> str:
    """The tables of one server in a Codex config (the same tables remove_codex_server removes)."""
    escaped = re.escape(key)
    pattern = re.compile(
        rf"(?ms)^\[mcp_servers\.{escaped}(?:\.[^\]]+)?\]\n.*?(?=^\[(?!mcp_servers\.{escaped}(?:\.|\]))|\Z)")
    return "".join(match.group(0) for match in pattern.finditer(content)).rstrip() + "\n"


def toml_string(text: str) -> str:
    """A TOML basic string: JSON's escapes are TOML's, once DEL is escaped too."""
    return json.dumps(text, ensure_ascii=True).replace("\x7f", "\\u007f")


def plan_codex(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    if not (staged.codex / "agent-platform-install.json").is_file():
        return None
    plan = Plan("codex")
    plan.dirs.update(_skills(staged.codex / "skills", ".agents/skills"))
    config = TomlEdit(".codex/config.toml")
    instructions = staged.codex / "AGENTS.md"
    if instructions.is_file() and instructions.read_text(encoding="utf-8").strip():
        config.top = "developer_instructions = " + toml_string(instructions.read_text(encoding="utf-8").strip() + "\n")
    staged_config = staged.codex / "config.toml"
    if staged_config.is_file():
        content = staged_config.read_text(encoding="utf-8")
        parsed = tomllib.loads(content)
        if set(parsed) - {"mcp_servers"}:
            raise ValueError("the private Codex config holds more than servers")
        for key, entry in sorted((parsed.get("mcp_servers") or {}).items()):
            if has_secret(entry):
                plan.issues.add("secret_not_in_project")
                continue
            plan_text = codex_server_text(content, key)
            config.tables[key] = plan_text
    if config.top or config.tables:
        plan.toml.append(config)
    hooks = read_json_object(staged.codex / "hooks.json") or {}
    if isinstance(hooks.get("hooks"), dict) and hooks["hooks"]:
        edit = JsonEdit(".codex/hooks.json")
        prefix = home_relative_prefix(staged.codex, home)
        for event, groups in sorted(hooks["hooks"].items()):
            for group in groups if isinstance(groups, list) else []:
                edit.appends.append((("hooks", event), rewrite_hook_commands(group, ".codex", prefix)))
        plan.json.append(edit)
    if not codex_trusts(person.codex / "config.toml", folder):
        plan.issues.add("untrusted")
    return plan


def codex_trusts(config: Path, folder: Path) -> bool:
    """Whether the person trusted this project in Codex (its own record in ~/.codex/config.toml)."""
    try:
        projects = tomllib.loads(config.read_text(encoding="utf-8")).get("projects")
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return False
    if not isinstance(projects, dict):
        return False
    for candidate in {str(folder), str(folder.resolve())}:
        entry = projects.get(candidate)
        if isinstance(entry, dict) and entry.get("trust_level") == "trusted":
            return True
    return False


def plan_cursor(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    if not (staged.cursor / "agent-platform" / "install.json").is_file():
        return None
    plan = Plan("cursor")
    servers = (read_json_object(staged.cursor / "mcp.json") or {}).get("mcpServers")
    if isinstance(servers, dict) and servers:
        edit = JsonEdit(".cursor/mcp.json")
        for key, entry in sorted(servers.items()):
            if has_secret(entry):
                plan.issues.add("secret_not_in_project")
                continue
            edit.objects.append((("mcpServers",), key, entry))
        if edit.objects:
            plan.json.append(edit)
    hooks = read_json_object(staged.cursor / "hooks.json") or {}
    if isinstance(hooks.get("hooks"), dict) and hooks["hooks"]:
        # The commands already name the scripts kept in the private home.
        edit = JsonEdit(".cursor/hooks.json")
        edit.objects.append(((), "version", 1))
        for event, entries in sorted(hooks["hooks"].items()):
            for entry in entries if isinstance(entries, list) else []:
                edit.appends.append((("hooks", event), entry))
        plan.json.append(edit)
    return plan


def plan_opencode(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    root = staged.opencode
    if not (root / "agent-platform-skills.json").is_file():
        return None
    plan = Plan("opencode")
    plan.dirs.update(_skills(root / "skills", ".opencode/skills"))
    edit = JsonEdit(".opencode/opencode.json")
    instructions = root / "agent-platform" / "AGENTS.md"
    if instructions.is_file():
        edit.appends.append((("instructions",), str(instructions)))
    plugin = root / "plugins" / "agent-platform.js"
    if plugin.is_file():
        # Loaded from the private home, where the plugin finds its scripts next to itself.
        edit.appends.append((("plugin",), plugin.resolve().as_uri()))
    config = read_json_object(root / "opencode.json") or {}
    for key, entry in sorted((config.get("mcp") or {}).items()):
        if has_secret(entry):
            plan.issues.add("secret_not_in_project")
            continue
        edit.objects.append((("mcp",), key, entry))
    if edit.objects or edit.appends:
        plan.json.append(edit)
    return plan


def plan_kimi(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    root = staged.kimi_home
    if not (root / "agent-platform-skills.json").is_file():
        return None
    plan = Plan("kimi", issues={"hooks_unsupported"})
    plan.dirs.update(_skills(root / "skills", ".kimi-code/skills"))
    instructions = root / "AGENTS.md"
    if instructions.is_file() and instructions.read_text(encoding="utf-8").strip():
        plan.blocks[".kimi-code/AGENTS.md"] = instructions.read_text(encoding="utf-8").strip()
    servers = (read_json_object(root / "mcp.json") or {}).get("mcpServers")
    if isinstance(servers, dict) and servers:
        edit = JsonEdit(".kimi-code/mcp.json")
        for key, entry in sorted(servers.items()):
            if has_secret(entry):
                plan.issues.add("secret_not_in_project")
                continue
            edit.objects.append((("mcpServers",), key, entry))
        if edit.objects:
            plan.json.append(edit)
            plan.issues.add("mcp_folder_only")
    return plan


def plan_antigravity(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    """The plugin as a whole: its MCP servers start the bridge and carry no token."""
    plugin = staged.antigravity / "plugins" / ANTIGRAVITY_PLUGIN
    if not (plugin / "plugin.json").is_file():
        return None
    servers = (read_json_object(plugin / "mcp_config.json") or {}).get("mcpServers")
    if isinstance(servers, dict) and any(has_secret(entry) for entry in servers.values()):
        return Plan("antigravity", issues={"secret_not_in_project"})
    plan = Plan("antigravity")
    plan.dirs[f".agents/plugins/{ANTIGRAVITY_PLUGIN}/"] = plugin
    return plan


def plan_kiro(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    path = ".kiro/settings/mcp.json"
    servers = (read_json_object(staged.root / path) or {}).get("mcpServers", {})
    if not isinstance(servers, dict) or not servers:
        return None
    from install_app_agent_channels import CONFIG_KEYS, bridge_arguments, parse_channel
    from argparse import ArgumentTypeError

    plan = Plan("kiro")
    edit = JsonEdit(path)
    bridge = home / ".agent-platform/client/mcp_bridge.py"
    for service, name in CONFIG_KEYS.items():
        if name not in servers:
            continue
        settings = servers[name]
        args = settings.get("args") if isinstance(settings, dict) else None
        if not isinstance(args, list) or not args or not isinstance(args[-1], str):
            raise ValueError("Invalid staged Kiro bridge")
        endpoint = args[-1]
        try:
            parse_channel(f"{service}={endpoint}")
        except ArgumentTypeError as error:
            raise ValueError("Invalid staged Kiro endpoint") from error
        expected = {"command": sys.executable, "args": bridge_arguments(bridge, "kiro", service, endpoint),
                    "disabled": False, "autoApprove": []}
        if settings != expected:
            raise ValueError("Invalid staged Kiro bridge")
        edit.objects.append((("mcpServers",), name, expected))
    if edit.objects:
        plan.json.append(edit)
    return plan


def plan_deepseek(staged: Homes, home: Path, folder: Path, person: Homes) -> Plan | None:
    source = staged.root / ".agent-platform/client/deepseek-mcp.cordis.yml"
    if not source.is_file():
        return None
    from deepseek_mcp import checked_project_overlay

    plan = Plan("deepseek")
    plan.files[".agent-platform/deepseek-mcp.cordis.yml"] = checked_project_overlay(
        source, Path(sys.executable), home / ".agent-platform/client/mcp_bridge.py",
    )
    return plan


PLANNERS = {"claude": plan_claude, "codex": plan_codex, "cursor": plan_cursor, "opencode": plan_opencode,
            "kimi": plan_kimi, "antigravity": plan_antigravity, "kiro": plan_kiro, "deepseek": plan_deepseek}


# --- applying a plan -----------------------------------------------------------------------------

def _container(value: dict, pointer: tuple[str, ...], kind: type, created: list[list[str]]) -> Any:
    """The object or list at pointer, made (and remembered as made) where it is missing."""
    current: Any = value
    for index, part in enumerate(pointer):
        if not isinstance(current, dict):
            raise ValueError("not an object")
        if part not in current:
            current[part] = kind() if index == len(pointer) - 1 else {}
            created.append(list(pointer[:index + 1]))
        current = current[part]
    if not isinstance(current, kind):
        raise ValueError("unexpected type")
    return current


def _lookup(value: Any, pointer: list[str] | tuple[str, ...]) -> Any:
    for part in pointer:
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _take_out(value: dict, record: dict) -> None:
    """Our entries of one JSON file out of its value, and the containers we made that are empty now."""
    for pointer, key, entry in record.get("objects", []):
        holder = _lookup(value, pointer)
        if isinstance(holder, dict) and key in holder and holder[key] == entry:
            del holder[key]
    for pointer, entry in record.get("appends", []):
        holder = _lookup(value, pointer)
        if isinstance(holder, list) and entry in holder:
            holder.remove(entry)
    for pointer in sorted(record.get("created", []), key=len, reverse=True):
        if not pointer:
            continue
        parent = _lookup(value, pointer[:-1])
        if isinstance(parent, dict) and parent.get(pointer[-1]) in ({}, []):
            del parent[pointer[-1]]


class Outcome:
    """What a folder has after a run: the record of it, the patterns git excludes, the issues."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.dirs: dict[str, str] = {}
        self.json: list[dict] = []
        self.toml: list[dict] = []
        self.blocks: list[dict] = []
        self.made_dirs: set[str] = set()
        self.exclude: set[str] = set()
        self.issues: dict[str, set[str]] = {}

    def issue(self, app: str, code: str) -> None:
        self.issues.setdefault(app, set()).add(code)


def _target_path(folder: Path, target: str) -> Path:
    path = Path(target)
    return path if path.is_absolute() else folder / PurePosixPath(target)


def _in_folder(target: str) -> bool:
    return not Path(target).is_absolute()


def _prepare_parent(folder: Path, relative: str, outcome: Outcome) -> None:
    """Make the directories a file of ours needs, remembering the ones made here: they go with it."""
    missing = []
    parent = PurePosixPath(relative).parent
    while str(parent) not in ("", "."):
        if not (folder / parent).is_dir():
            missing.append(parent.as_posix())
        parent = parent.parent
    (folder / PurePosixPath(relative)).parent.mkdir(parents=True, exist_ok=True)
    outcome.made_dirs.update(missing)


def _strip_toml(text: str, padded: bool) -> str:
    """The person's text of a Codex config, without our two blocks and the newline we added."""
    top = re.compile(rf"\A{re.escape(TOML_TOP[0])}\n.*?\n{re.escape(TOML_TOP[1])}\n", re.DOTALL)
    tables = re.compile(rf"{re.escape(TOML_TABLES[0])}\n.*?{re.escape(TOML_TABLES[1])}\n\Z", re.DOTALL)
    stripped = top.sub("", text)
    without_tables = tables.sub("", stripped)
    if without_tables != stripped and padded and without_tables.endswith("\n"):
        without_tables = without_tables[:-1]
    return without_tables


def _compose_toml(user: str, top: str | None, tables: list[str], padded: bool) -> str:
    text = user
    if top:
        text = f"{TOML_TOP[0]}\n{top}\n{TOML_TOP[1]}\n" + text
    if tables:
        text += ("\n" if padded else "") + TOML_TABLES[0] + "\n"
        text += "\n".join(item.rstrip("\n") + "\n" for item in tables) + TOML_TABLES[1] + "\n"
    return text


def _strip_markdown(text: str, separator: str) -> str:
    block = re.compile(rf"{re.escape(MARKDOWN_BLOCK[0])}\n.*?\n{re.escape(MARKDOWN_BLOCK[1])}\n\Z", re.DOTALL)
    stripped = block.sub("", text)
    if stripped != text and separator and stripped.endswith(separator):
        stripped = stripped[:-len(separator)]
    return stripped


def apply_folder(folder: Path, plans: list[Plan], previous: dict | None, home: Path) -> Outcome:
    """Bring one folder to `plans`, taking out what `previous` recorded and is no longer planned.

    Idempotent: a file is written only when its content changes, so an hourly sync that changes
    nothing touches nothing. With no plans it takes out everything recorded."""
    previous = previous or {}
    outcome = Outcome()
    outcome.made_dirs.update(item for item in previous.get("madeDirs", []) if isinstance(item, str))
    for plan in plans:
        for code in plan.issues:
            outcome.issue(plan.app, code)
    exists = folder.is_dir()
    owner_of: dict[str, str] = {}
    for plan in plans:
        for path in [*plan.files, *plan.dirs, *[e.target for e in plan.json if _in_folder(e.target)],
                     *[e.target for e in plan.toml], *plan.blocks]:
            owner_of[path] = plan.app
    candidates = sorted(set(owner_of))
    tracked = tracked_paths(folder, candidates) if exists else set()

    # Files and directories that are wholly ours.
    wanted_files = {path: content for plan in plans for path, content in plan.files.items()}
    wanted_dirs = {path: source for plan in plans for path, source in plan.dirs.items()}
    for wanted, recorded in ((wanted_files, previous.get("files", {})), (wanted_dirs, previous.get("dirs", {}))):
        for path, digest in recorded.items():
            if path in wanted:
                continue
            target = _target_path(folder, path)
            # One the person changed is theirs now: it stays, and is no longer ours.
            if target.exists() and tree_digest(target) == digest:
                shutil.rmtree(target) if target.is_dir() else target.unlink()
    for path, content in sorted(wanted_files.items()):
        target = _target_path(folder, path)
        app = owner_of[path]
        if not exists:
            continue
        if path in tracked:
            outcome.issue(app, "tracked_file")
            continue
        recorded = previous.get("files", {}).get(path)
        if target.exists() and (recorded is None or not target.is_file() or tree_digest(target) != recorded):
            outcome.issue(app, "name_taken")
            continue
        if not target.is_file() or target.read_bytes() != content:
            _prepare_parent(folder, path, outcome)
            write_text(target, content.decode("utf-8"))
        outcome.files[path] = tree_digest(target)
        outcome.exclude.add("/" + path)
    for path, source in sorted(wanted_dirs.items()):
        target = _target_path(folder, path)
        app = owner_of[path]
        if not exists:
            continue
        if path in tracked:
            outcome.issue(app, "tracked_file")
            continue
        recorded = previous.get("dirs", {}).get(path)
        if target.exists() and (recorded is None or not target.is_dir() or tree_digest(target) != recorded):
            outcome.issue(app, "name_taken")
            continue
        if not target.is_dir() or tree_digest(target) != tree_digest(source):
            _prepare_parent(folder, path.rstrip("/"), outcome)
            copy_tree(source, target)
        outcome.dirs[path] = tree_digest(target)
        outcome.exclude.add("/" + path)

    # JSON files that may hold entries of the person's.
    wanted_json: dict[str, list[tuple[str, JsonEdit]]] = {}
    for plan in plans:
        for edit in plan.json:
            wanted_json.setdefault(edit.target, []).append((plan.app, edit))
    recorded_json = {item["target"]: item for item in previous.get("json", [])}
    for target_name in sorted(set(wanted_json) | set(recorded_json)):
        target = _target_path(folder, target_name)
        record = recorded_json.get(target_name, {})
        in_folder = _in_folder(target_name)
        edits = wanted_json.get(target_name, []) if exists or not in_folder else []
        apps = {app for app, _ in edits}
        if in_folder and target_name in tracked:
            for app in apps:
                outcome.issue(app, "tracked_file")
            continue
        if not target.is_file() and not edits:
            continue
        original_text = target.read_text(encoding="utf-8") if target.is_file() else None
        value: Any = {}
        if original_text is not None:
            try:
                value = json.loads(original_text)
            except ValueError:
                value = None
            if not isinstance(value, dict):
                for app in apps:
                    outcome.issue(app, "config_unreadable")
                continue
        before = json.dumps(value, sort_keys=True)
        _take_out(value, record)
        created: list[list[str]] = [pointer for pointer in record.get("created", [])
                                    if _lookup(value, pointer) is not None]
        objects, appends = [], []
        for app, edit in edits:
            for pointer, key, entry in edit.objects:
                holder = _container(value, pointer, dict, created)
                if key in holder:
                    if holder[key] != entry and pointer != ():
                        outcome.issue(app, "name_taken")
                    continue  # the person's own entry, or a top-level value they already have
                holder[key] = entry
                objects.append([list(pointer), key, entry])
            for pointer, entry in edit.appends:
                holder = _container(value, pointer, list, created)
                if entry not in holder:
                    holder.append(entry)
                appends.append([list(pointer), entry])
        made = bool(record.get("made", original_text is None))
        ours = bool(objects or appends)
        # The person's own file of the folder, as they wrote it before our first entry: when ours
        # go and the rest is what it was, it gets its very text back, formatting included.
        own_text = record.get("ownText") if "ownText" in record else (
            original_text if in_folder and not made else None)
        if not ours and made and not any(_meaningful(item) for item in value.values()):
            target.unlink(missing_ok=True)
        elif not ours and isinstance(own_text, str) and _parses_to(own_text, value):
            if own_text != original_text:
                write_text(target, own_text)
        elif json.dumps(value, sort_keys=True) != before or (original_text is None and ours):
            if in_folder:
                _prepare_parent(folder, target_name, outcome)
            write_json(target, value)
        if ours:
            outcome.json.append({"target": target_name, "made": made, "objects": objects, "appends": appends,
                                 "created": created, **({"ownText": own_text} if isinstance(own_text, str) else {})})
            if made and in_folder:
                outcome.exclude.add("/" + target_name)

    # The Codex config: our key at its top, our tables at its end, the person's text between.
    wanted_toml = {edit.target: (plan.app, edit) for plan in plans for edit in plan.toml}
    recorded_toml = {item["target"]: item for item in previous.get("toml", [])}
    for target_name in sorted(set(wanted_toml) | set(recorded_toml)):
        target = _target_path(folder, target_name)
        record = recorded_toml.get(target_name, {})
        app, edit = wanted_toml.get(target_name, (None, None))
        if not exists:
            continue
        if target_name in tracked:
            if app:
                outcome.issue(app, "tracked_file")
            continue
        original = target.read_text(encoding="utf-8") if target.is_file() else None
        user = _strip_toml(original or "", bool(record.get("padded")))
        try:
            parsed = tomllib.loads(user)
        except tomllib.TOMLDecodeError:
            if app:
                outcome.issue(app, "config_unreadable")
            continue
        made = bool(record.get("made", original is None))
        top, tables = None, []
        if edit is not None:
            if edit.top:
                if "developer_instructions" in parsed:
                    outcome.issue(app, "instructions_taken")
                else:
                    top = edit.top
            servers = parsed.get("mcp_servers") if isinstance(parsed.get("mcp_servers"), dict) else {}
            for key, text in sorted(edit.tables.items()):
                if key in servers:
                    outcome.issue(app, "name_taken")
                    continue
                tables.append(text)
        if not top and not tables:
            if made and not user.strip():
                target.unlink(missing_ok=True)
            elif original is not None and user != original:
                write_text(target, user)
            continue
        padded = bool(tables) and bool(user) and not user.endswith("\n")
        composed = _compose_toml(user, top, tables, padded)
        tomllib.loads(composed)
        if composed != original:
            _prepare_parent(folder, target_name, outcome)
            write_text(target, composed)
        outcome.toml.append({"target": target_name, "made": made, "padded": padded})
        if made:
            outcome.exclude.add("/" + target_name)

    # A Markdown file the person may keep their own text in (Kimi's project AGENTS.md).
    recorded_blocks = {item["target"]: item for item in previous.get("blocks", [])}
    wanted_blocks = {path: (plan.app, body) for plan in plans for path, body in plan.blocks.items()}
    for target_name in sorted(set(wanted_blocks) | set(recorded_blocks)):
        target = _target_path(folder, target_name)
        record = recorded_blocks.get(target_name, {})
        app, body = wanted_blocks.get(target_name, (None, None))
        if not exists:
            continue
        if target_name in tracked:
            if app:
                outcome.issue(app, "tracked_file")
            continue
        original = target.read_text(encoding="utf-8") if target.is_file() else None
        user = _strip_markdown(original or "", str(record.get("separator", "")))
        made = bool(record.get("made", original is None))
        if body is None:
            if made and not user.strip():
                target.unlink(missing_ok=True)
            elif original is not None and user != original:
                write_text(target, user)
            continue
        separator = "" if not user else ("\n" if user.endswith("\n") else "\n\n")
        composed = user + separator + f"{MARKDOWN_BLOCK[0]}\n{body}\n{MARKDOWN_BLOCK[1]}\n"
        if composed != original:
            _prepare_parent(folder, target_name, outcome)
            write_text(target, composed)
        outcome.blocks.append({"target": target_name, "made": made, "separator": separator})
        if made:
            outcome.exclude.add("/" + target_name)

    # The directories made for our files go once they hold nothing.
    if exists:
        for relative in sorted(outcome.made_dirs, key=lambda item: len(PurePosixPath(item).parts), reverse=True):
            directory = folder / PurePosixPath(relative)
            try:
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
            except OSError:
                continue
        outcome.made_dirs = {item for item in outcome.made_dirs if (folder / PurePosixPath(item)).is_dir()}
        place_exclude_block(folder, sorted(outcome.exclude))
    return outcome


def _parses_to(text: str, value: Any) -> bool:
    try:
        return json.loads(text) == value
    except ValueError:
        return False


def _meaningful(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_meaningful(item) for item in value.values())
    if isinstance(value, list):
        return bool(value)
    return value not in (None, 1)


# --- one folder, all folders ---------------------------------------------------------------------

def activate_folder(folder: Path, apps: list[str], *, home: Path, owner: str = "sync",
                    project_id: str | None = None, person: Homes | None = None) -> dict:
    """Give one folder the apps' activation from the private home; returns its report."""
    folder = folder.resolve()
    staged = Homes(staging_home(home))
    person = person or person_homes(home)
    receipt_file = receipt_path(home, folder)
    previous = read_json_object(receipt_file)
    plans = []
    for app in apps:
        planner = PLANNERS.get(app)
        plan = planner(staged, home, folder, person) if planner else None
        if plan is not None:
            plans.append(plan)
    outcome = apply_folder(folder, plans, previous, home)
    receipt = {
        "version": RECEIPT_VERSION, "folder": str(folder), "owner": owner, "projectId": project_id,
        "apps": [plan.app for plan in plans], "files": outcome.files, "dirs": outcome.dirs,
        "json": outcome.json, "toml": outcome.toml, "blocks": outcome.blocks,
        "madeDirs": sorted(outcome.made_dirs), "updatedAt": now(),
    }
    write_json(receipt_file, receipt)
    return {"apps": {plan.app: {"status": "limited" if outcome.issues.get(plan.app) else "active",
                                "issues": sorted(outcome.issues.get(plan.app, set()))} for plan in plans}}


def deactivate_folder(folder: Path, *, home: Path) -> bool:
    """Take out of one folder (and the person's ~/.claude.json) everything recorded for it."""
    receipt_file = receipt_path(home, folder)
    previous = read_json_object(receipt_file)
    if previous is None:
        return False
    recorded_folder = Path(previous.get("folder") or folder)
    apply_folder(recorded_folder, [], previous, home)
    receipt_file.unlink(missing_ok=True)
    return True


def recorded_folders(home: Path) -> list[dict]:
    root = activation_root(home) / "folders"
    if not root.is_dir():
        return []
    receipts = []
    for path in sorted(root.glob("*.json")):
        value = read_json_object(path)
        if value and isinstance(value.get("folder"), str):
            receipts.append(value)
    return receipts


def apply_selected(folders: list[dict], apps: list[str], *, home: Path, person: Homes | None = None) -> list[dict]:
    """The scope of selected projects: every folder in `folders` ({projectId, localPath}) gets
    the apps' activation, and every folder recorded before that is no longer one of them loses
    it. A dispatcher's worktree stays while it exists (its dispatcher takes it out)."""
    wanted = {str(Path(item["localPath"]).resolve()): item for item in folders}
    reports = []
    for receipt in recorded_folders(home):
        folder = receipt["folder"]
        if folder in wanted:
            continue
        if receipt.get("owner") == "agent-work" and Path(folder).is_dir():
            continue
        deactivate_folder(Path(folder), home=home)
    for folder, item in sorted(wanted.items()):
        try:
            report = activate_folder(Path(folder), apps, home=home, project_id=item.get("projectId"), person=person)
            reports.append({"projectId": item.get("projectId"), "status": "active", **report})
        except GitUnavailable:
            reports.append({"projectId": item.get("projectId"), "status": "git_unavailable", "apps": {}})
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            reports.append({"projectId": item.get("projectId"), "status": "failed", "apps": {}})
    return reports


def clear_selected(home: Path) -> list[str]:
    """Leave the scope of selected projects: every folder loses what it was given, and the private
    home goes. Returns the folders that were cleaned."""
    cleaned = []
    for receipt in recorded_folders(home):
        if deactivate_folder(Path(receipt["folder"]), home=home):
            cleaned.append(receipt["folder"])
    root = activation_root(home)
    for name in ("home", "folders"):
        if (root / name).exists():
            shutil.rmtree(root / name)
    return cleaned


# --- the records of the organization's skills -----------------------------------------------------
# What the platform put into the apps' own homes is taken out by one declaration, the client's
# footprint (sync_footprint.py): when the computer moves to the selected projects and when it
# leaves. What this file adds to it is which record of the organization's skills describes which
# home while the two homes exist side by side.

ORGANIZATION_APPS = ("claude", "codex", "kimi", "opencode")


def set_aside_organization_records(home: Path) -> list[str]:
    """Entering the selected scope: the records of the organization's skills in the apps' own homes
    are kept apart, so the private home's install starts its own and the copies they name can be
    taken out once the folders have the platform. A record already set aside is the older one."""
    organization = home / ".agent-platform" / "organization-skills"
    moved = []
    for app in ORGANIZATION_APPS:
        record, aside = organization / f"{app}.json", organization / f"{app}{PERSON_RECORD_SUFFIX}"
        if record.is_file() and not aside.exists():
            record.replace(aside)
            moved.append(app)
    return moved


def forget_private_organization_records(home: Path) -> None:
    """Leaving the selected scope: the records of the organization's skills describe the private
    home, which goes; the install into the apps' own homes starts records of its own."""
    organization = home / ".agent-platform" / "organization-skills"
    for app in ORGANIZATION_APPS:
        (organization / f"{app}.json").unlink(missing_ok=True)


def person_organization_records(home: Path, app: str, *, set_aside_only: bool = False) -> list[Path]:
    """The records of the organization's skills that describe `app`'s own home.

    The one set aside on entering the selected scope always does. The usual one does too, unless
    the computer is in the selected scope (a run on the way back has already dropped it), where it
    describes the private home; `set_aside_only` is for the run that enters the scope, before its
    state says so."""
    organization = home / ".agent-platform" / "organization-skills"
    records = [organization / f"{app}{PERSON_RECORD_SUFFIX}"]
    state = read_state(home)
    in_selected = state.get("scope") == "selected_projects" and not state.get("leaving")
    if not set_aside_only and not in_selected:
        records.insert(0, organization / f"{app}.json")
    return records


# --- the record of the scope ---------------------------------------------------------------------

def read_state(home: Path) -> dict:
    value = read_json_object(state_path(home)) or {}
    return value if value.get("scope") in SCOPES else {}


def write_state(home: Path, scope: str, *, leaving: bool = False) -> None:
    """The scope the computer is in. `leaving`: a run has begun to bring it back to every project
    (what such a run does once is not done again by the next one)."""
    value = {"version": STATE_VERSION, "scope": scope, "updatedAt": now()}
    if leaving:
        value["leaving"] = True
    write_json(state_path(home), value)


def selected_scope_home(home: Path) -> Path | None:
    """The private home when this computer is in the scope of selected projects (for those that
    read the apps' receipts, such as the desktop application's status)."""
    return staging_home(home) if read_state(home).get("scope") == "selected_projects" else None
