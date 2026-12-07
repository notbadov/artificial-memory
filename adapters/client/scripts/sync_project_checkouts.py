"""Where each project of this computer is checked out: the folder its ready tasks are run from.

The mode "take ready tasks" (sync_agent_work.py) needs, for every project ticked for the
computer in Console, the person's own checkout of it; the dispatcher makes a worktree of it for
each task and never works in it. The service names the projects with their repositories and,
where a person set one on the computer's card, the folder (`agentWork.projects` of the desired
state). For a project without a folder this file looks for it:

- among the folders the person's AI apps were used in (the projects of Codex's `config.toml`
  and of Claude Code's `~/.claude.json`), and in the usual places for code under the home
  folder, a few levels deep;
- a checkout is the project's when one of its remotes is one of the project's repositories
  (`git@host:owner/repo.git` and `https://host/owner/repo` are the same repository);
- one such checkout is the project's folder; several are said to be ambiguous, and a person
  chooses on the card. A worktree or a clone the dispatcher made is never chosen: it is
  followed to the checkout it belongs to.

The person's own `project-mappings.json`, kept by hand, is honoured too. What is found is
written for the dispatcher (`projects.json`) and reported to Console project by project, with a
code and never the path.

This file is a part of `sync_client.py`, the entry point. Of the client it imports the base.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path
from urllib.parse import urlsplit

from sync_base import write_private_json

# What happened to the folder of a project, as Console is told.
CHECKOUT_FOUND = "found"
CHECKOUT_STATUSES = frozenset({
    CHECKOUT_FOUND,
    "not_found",  # no checkout of its repositories was found here
    "ambiguous",  # several were: a person chooses one on the computer's card
    "no_repository",  # the project has no repository to look for: a person sets the folder
    "path_missing",  # the folder set for it does not exist here
    "path_not_repository",  # the folder set for it is no git checkout
    "path_other_repository",  # the folder set for it is a checkout of another repository
})
# Where the folder came from: set on the card, the person's own file, or found here.
CHECKOUT_SOURCES = frozenset({"console", "local_file", "discovered"})
# The usual places for code under the home folder, and how deep they are looked into.
CODE_FOLDERS = ("Desktop", "Documents", "Developer", "projects", "Projects", "src", "code", "Code", "dev",
                "repos", "work", "git", "GitHub", "source")
SCAN_DEPTH = 3
SCAN_LIMIT = 5_000
SKIPPED_FOLDERS = frozenset({"node_modules", "Library", "AppData", "__pycache__", "venv", "target", "dist", "build"})
MAX_PROJECTS = 100
BRANCH = re.compile(r"(?!-)(?!.*\.\.)(?!.*@\{)[A-Za-z0-9._/-]{1,200}(?<![./])")


def repository_identity(url: object) -> tuple[str, str] | None:
    """The host and the path of a repository, the same for each way of writing its address."""
    if not isinstance(url, str) or not url.strip() or len(url) > 500:
        return None
    url = url.strip()
    if "://" in url:
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http", "ssh", "git"} or not parsed.hostname:
            return None
        host, path = parsed.hostname, parsed.path
    else:
        # scp-like `git@host:owner/repo.git`; a one-letter "host" is a Windows drive.
        found = re.fullmatch(r"(?:[^@/\s]+@)?([^:/\s]{2,}):(?!/)(.+)", url)
        if not found:
            return None
        host, path = found.groups()
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return (host.lower(), path.lower()) if host and path else None


def git_remotes(config: Path) -> dict[str, str]:
    """The remotes a git config names, by name; nothing when it cannot be read."""
    try:
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    remotes: dict[str, str] = {}
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        header = re.fullmatch(r'\[\s*remote\s+"([^"]+)"\s*\]', line)
        if header:
            section = header.group(1)
            continue
        if line.startswith("["):
            section = None
            continue
        value = re.fullmatch(r"url\s*=\s*(.+)", line, re.IGNORECASE)
        if section and value:
            remotes.setdefault(section, value.group(1).strip().strip('"'))
    return remotes


def _git_file_target(dot_git: Path) -> Path | None:
    try:
        text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    target = Path(text[len("gitdir:"):].strip())
    return (target if target.is_absolute() else dot_git.parent / target).resolve()


def checkout_of(folder: Path, stop: Path | None = None) -> tuple[Path, Path] | None:
    """The checkout a folder belongs to and the config that names its remotes.

    A folder inside a checkout belongs to it; a linked worktree (an agent's, the dispatcher's)
    to the checkout it was made from; a submodule is a checkout of its own."""
    current = folder
    for _ in range(8):
        dot_git = current / ".git"
        if dot_git.is_dir():
            return current, dot_git / "config"
        if dot_git.is_file():
            git_dir = _git_file_target(dot_git)
            if git_dir is None:
                return None
            common_file = git_dir / "commondir"
            if common_file.is_file():
                try:
                    common = (git_dir / common_file.read_text(encoding="utf-8").strip()).resolve()
                except OSError:
                    return None
                if common.name != ".git":
                    return None  # a worktree of a bare repository: no person's checkout
                return common.parent, common / "config"
            return current, git_dir / "config"
        if current.parent == current or current == stop:
            return None
        current = current.parent
    return None


def app_folders(codex_config: Path, claude_config: Path) -> list[Path]:
    """The folders the person's Codex and Claude Code were used in, as the apps keep them."""
    folders: list[Path] = []
    try:
        projects = tomllib.loads(codex_config.read_text(encoding="utf-8")).get("projects")
        if isinstance(projects, dict):
            folders += [Path(key) for key in projects if isinstance(key, str)]
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        pass
    try:
        projects = json.loads(claude_config.read_text(encoding="utf-8")).get("projects")
        if isinstance(projects, dict):
            folders += [Path(key) for key in projects if isinstance(key, str)]
    except (OSError, UnicodeError, ValueError, AttributeError):
        pass
    return [folder for folder in folders if folder.is_absolute()]


def code_folders(home: Path, depth: int = SCAN_DEPTH, limit: int = SCAN_LIMIT) -> list[Path]:
    """The checkouts in the usual places for code, a few levels deep, at most `limit` folders looked at."""
    found: list[Path] = []
    seen = 0
    level = [home / name for name in CODE_FOLDERS]
    for _ in range(depth + 1):
        following: list[Path] = []
        for folder in level:
            if seen >= limit:
                return found
            seen += 1
            try:
                if (folder / ".git").exists():
                    found.append(folder)
                    continue
                if not folder.is_dir() or folder.is_symlink():
                    continue
                following += sorted(child for child in folder.iterdir()
                                    if child.is_dir() and not child.name.startswith(".")
                                    and child.name not in SKIPPED_FOLDERS)
            except OSError:
                continue
        level = following
    return found


def _remote_for(remotes: dict[str, str], wanted: set[tuple[str, str]]) -> str | None:
    matching = sorted(name for name, url in remotes.items() if repository_identity(url) in wanted)
    if not matching:
        return None
    return "origin" if "origin" in matching else matching[0]


def _checked(folder: Path, wanted: set[tuple[str, str]], source: str) -> tuple[dict, dict | None]:
    """A folder a person named: whether it is a checkout of the project's repository."""
    if not folder.is_absolute() or not folder.is_dir():
        return {"status": "path_missing", "source": source}, None
    found = checkout_of(folder)
    if found is None:
        return {"status": "path_not_repository", "source": source}, None
    root, config = found
    remotes = git_remotes(config)
    if wanted:
        remote = _remote_for(remotes, wanted)
        if remote is None:
            return {"status": "path_other_repository", "source": source}, None
    else:
        remote = "origin" if "origin" in remotes else (sorted(remotes)[0] if remotes else "origin")
    return {"status": CHECKOUT_FOUND, "source": source}, {"localPath": str(root), "remote": remote}


def resolve_checkouts(projects: list[dict], *, local: dict[str, Path],
                      candidates: Callable[[], Iterable[Path]]) -> tuple[list[dict], list[dict]]:
    """The folder of each project, for the dispatcher, and what became of each, for Console.

    `projects` is `agentWork.projects` of the desired state, `local` the person's own file and
    `candidates` the folders to look in, asked for only when a project needs looking for."""
    entries: list[dict] = []
    report: list[dict] = []
    index: dict[tuple[str, str], dict[Path, str]] | None = None
    for project in projects[:MAX_PROJECTS]:
        project_id = project["projectId"]
        wanted = {identity for identity in map(repository_identity, project.get("repositoryUrls") or []) if identity}
        found: dict | None = None
        if project.get("localPath"):
            outcome, found = _checked(Path(project["localPath"]), wanted, "console")
        elif project_id in local:
            outcome, found = _checked(local[project_id], wanted, "local_file")
        elif not wanted:
            outcome = {"status": "no_repository", "source": None}
        else:
            if index is None:
                index = {}
                for folder in candidates():
                    checkout = checkout_of(folder)
                    if checkout is None:
                        continue
                    root, config = checkout
                    for name, url in git_remotes(config).items():
                        identity = repository_identity(url)
                        if identity:
                            index.setdefault(identity, {}).setdefault(root.resolve(), name)
            matches: dict[Path, str] = {}
            for identity in sorted(wanted):
                for root, name in index.get(identity, {}).items():
                    if matches.get(root) != "origin":
                        matches[root] = name
            if len(matches) == 1:
                root, remote = next(iter(matches.items()))
                outcome, found = {"status": CHECKOUT_FOUND, "source": "discovered"}, {"localPath": str(root), "remote": remote}
            else:
                outcome = {"status": "ambiguous" if matches else "not_found", "source": None}
        report.append({"projectId": project_id, **outcome})
        if found is not None:
            branch = project.get("baseBranch")
            entries.append({"projectId": project_id, **found,
                            **({"baseBranch": branch} if isinstance(branch, str) and BRANCH.fullmatch(branch) else {})})
    return entries, report


def desired_checkout_projects(desired: dict) -> list[dict]:
    """`agentWork.projects` of the desired state, the entries that are well formed."""
    value = (desired.get("agentWork") or {}).get("projects")
    if not isinstance(value, list):
        return []
    projects = []
    for item in value[:MAX_PROJECTS]:
        if (isinstance(item, dict) and isinstance(item.get("projectId"), str)
                and re.fullmatch(r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?", item["projectId"])
                and isinstance(item.get("repositoryUrls", []), list)
                and (item.get("localPath") is None or isinstance(item.get("localPath"), str))):
            projects.append(item)
    return projects


def local_checkouts(path: Path) -> dict[str, Path]:
    """The person's own `project-mappings.json`: project to folder, nothing when it cannot be read."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(value, dict) or not isinstance(value.get("projects"), list):
        return {}
    return {item["projectId"]: Path(item["localPath"]) for item in value["projects"]
            if isinstance(item, dict) and isinstance(item.get("projectId"), str)
            and isinstance(item.get("localPath"), str)}


def write_checkouts(path: Path, entries: list[dict]) -> None:
    """The file the dispatcher reads (agent_work_dispatcher.ProjectMappings)."""
    write_private_json(path, {"version": 1, "projects": entries})


def default_candidates(home: Path, codex_config: Path, claude_config: Path) -> Callable[[], list[Path]]:
    def candidates() -> list[Path]:
        excluded = home / ".agent-platform"
        folders = [*app_folders(codex_config, claude_config), *code_folders(home)]
        return [folder for folder in dict.fromkeys(folders)
                if excluded not in folder.parents and folder != excluded and os.path.isdir(folder)]
    return candidates
