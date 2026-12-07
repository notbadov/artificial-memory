"""Whether each AI app on this computer reaches tasks, memory and project context — the way the app does.

20.10.2026: to find out whether everything worked, a new person was told to ask Claude Code in
a chat whether it is connected. This check answers it for every app at once and says why not.

For every app it reads back the entries the client wrote into that app's own config and starts
each one exactly as the app starts it: the local bridge (mcp_bridge.py) with the interpreter and
the arguments in the config, speaking MCP over stdio as that app's agent. Each service is asked
to `initialize` and to list its tools; project context is also asked for the projects this app
can see, which is what an agent would read first. A failure is a stable reason code, with the
sentence the bridge gives the app itself when there is one (in the language of the computer).

Where the entries are depends on where Artificial Memory works on the computer (the owner's
choice, sync_activation.py). In every project they are in each app's own config. In the selected
projects they are in each selected folder, in the form the app reads there
(sync_activation_folders.py): Claude Code's under the folder in ~/.claude.json, the others' in the
folder's own config, and Codex reads those only once the person trusted the project. Every
selected folder is checked for each app it was given, by its project id (never its path), and the
services are asked through the entries of that app. Chat-wide bridges use their ordinary app config
and Control Plane resolves project access for each request.

The check is not the app's contact: the bridge does not report it as one (mcp_bridge.CHECK_CLIENT_NAME).
Nothing is changed by it except its own record, `connection-check.json`.

This file is a part of `sync_client.py`, the entry point. Of the client it imports the base and the
activation folders; the installer of the app channels, next to the client, is imported where it is
used.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sync_activation_folders import claude_project_key, codex_trusts, read_state, recorded_folders
from sync_base import iso_now, write_private_json

CONNECTION_CHECK_VERSION = 1
CONNECTION_CHECK_FILE = "connection-check.json"
# The clientInfo name of the check; the bridge does not count it as the app's contact.
CHECK_CLIENT = {"name": "artificial-memory-connection-check", "version": "1"}
CHECK_SERVICES = ("collaboration", "agentMemory", "projectContext")
CHECK_APPS = ("codex", "claude", "kimi", "opencode", "cursor", "antigravity", "zcode", "claude-desktop", "kiro", "kiro-crew", "deepseek")
SERVICE_TIMEOUT_SECONDS = 45
MAX_PROJECTS_SHOWN = 20
# Where each app reads a project's servers from inside the folder (sync_activation_folders.py);
# Claude Code's are in ~/.claude.json under the folder.
PROJECT_CONFIGS = {"codex": ".codex/config.toml", "cursor": ".cursor/mcp.json",
                   "antigravity": ".agents/plugins/artificial-memory/mcp_config.json",
                   "kiro": ".kiro/settings/mcp.json", "deepseek": ".agent-platform/deepseek-mcp.cordis.yml",
                   "opencode": ".opencode/opencode.json", "kimi": ".kimi-code/mcp.json"}
CHAT_CONFIG_APPS = ("claude-desktop", "kiro-crew", "zcode")
# The apps whose hooks report their threads (adapters/common/work_session_hook.py), with the
# receipt their installer rewrites each time it installs the hooks.
WORK_SESSION_RECEIPTS = {"claude": ".claude/agent-platform-install.json",
                         "codex": ".codex/agent-platform-install.json",
                         "cursor": ".cursor/agent-platform/install.json",
                         "antigravity": ".gemini/config/plugins/artificial-memory/install.json",
                         "zcode": ".zcode/agent-platform/install.json"}
# The reason of an app whose threads do not reach Agent Platform.
WORK_SESSIONS_NOT_SENT = "work_sessions_not_sent"


def app_config(provider: str, home: Path) -> Path:
    """The config each app reads its MCP servers from, where the client writes its entries."""
    if provider == "deepseek":
        from deepseek_mcp import deepseek_mcp_config
        return deepseek_mcp_config(home)
    if provider in {"kiro", "kiro-crew"}:
        from sync_disconnect import kiro_mcp_config
        return kiro_mcp_config(home, provider)
    if provider == "codex":
        return home / ".codex" / "config.toml"
    if provider == "claude":
        return home / ".claude.json"
    if provider == "opencode":
        root = home / ".config" / "opencode"
        return root / "opencode.json" if (root / "opencode.json").is_file() or not (root / "opencode.jsonc").is_file() \
            else root / "opencode.jsonc"
    if provider == "kimi":
        configured = os.environ.get("KIMI_CODE_HOME")
        kimi = Path(configured).expanduser() if configured and home == Path.home() else home / ".kimi-code"
        return kimi / "mcp.json"
    if provider == "cursor":
        return home / ".cursor" / "mcp.json"
    if provider == "antigravity":
        # The platform's plugin in Antigravity's customization root (sync_app_agents.py).
        return home / ".gemini" / "config" / "plugins" / "artificial-memory" / "mcp_config.json"
    if provider == "zcode":
        # ZCode's user configuration: the channels are mcp.servers of config.json.
        return home / ".zcode" / "cli" / "config.json"
    from sync_footprint import claude_desktop_configs
    configs = claude_desktop_configs(home)
    return next((path for path in configs if path.is_file()), configs[0])


def app_entries(provider: str, path: Path, home: Path) -> dict[str, dict]:
    """key -> {"command": str, "args": [str], ...} as the app reads them."""
    if provider == "deepseek":
        from deepseek_mcp import checked_project_overlay
        content = checked_project_overlay(path, Path(sys.executable), home / ".agent-platform/client/mcp_bridge.py")
        configs = [item["config"] for item in json.loads(content.partition(b"\n")[2])[2]["insert"]]
        return {item["serverName"]: item for item in configs}
    text = path.read_text(encoding="utf-8")
    if provider == "codex":
        servers = tomllib.loads(text).get("mcp_servers", {})
    else:
        if path.suffix == ".jsonc":
            from sync_disconnect import _without_jsonc_comments
            text = _without_jsonc_comments(text)
        value = json.loads(text)
        servers = (value.get("mcp") if provider == "opencode" else value.get("mcpServers")) if isinstance(value, dict) else None
        if provider == "zcode" and isinstance(value, dict):
            mcp = value.get("mcp")
            servers = mcp.get("servers") if isinstance(mcp, dict) else None
    entries: dict[str, dict] = {}
    for key, entry in (servers or {}).items() if isinstance(servers, dict) else ():
        if not isinstance(entry, dict):
            continue
        if provider in {"kiro", "kiro-crew"}:
            from install_app_agent_channels import CONFIG_KEYS, bridge_arguments, parse_channel
            from argparse import ArgumentTypeError
            args = entry.get("args")
            if entry.get("disabled") or not isinstance(args, list) or not args:
                continue
            service = next((name for name, reserved in CONFIG_KEYS.items() if reserved == key), None)
            if not service or not isinstance(args[-1], str):
                continue
            try:
                parse_channel(f"{service}={args[-1]}")
            except ArgumentTypeError:
                continue
            bridge = home / ".agent-platform/client/mcp_bridge.py"
            if entry.get("command") != sys.executable or args != bridge_arguments(bridge, provider, service, args[-1]):
                continue
        command = entry.get("command")
        if provider == "opencode" and isinstance(command, list) and command:
            entry = {**entry, "command": command[0], "args": command[1:]}
        entries[key] = entry
    return entries


def _bridge_command(entry: dict) -> list[str] | None:
    command, arguments = entry.get("command"), entry.get("args", [])
    if not isinstance(command, str) or not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
        return None
    if not any(Path(item).name == "mcp_bridge.py" for item in arguments):
        return None
    return [command, *arguments]


class _Session:
    """One MCP conversation over a bridge's stdin and stdout, answers matched by id."""

    def __init__(self, command: list[str]) -> None:
        startup = {}
        if os.name == "nt":
            startup["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding="utf-8", errors="replace", **startup)
        self.answers: queue.Queue = queue.Queue()
        self.stderr: list[str] = []
        self.readers = [threading.Thread(target=self._read_answers, daemon=True),
                        threading.Thread(target=self._read_stderr, daemon=True)]
        for reader in self.readers:
            reader.start()

    def _read_answers(self) -> None:
        for line in self.process.stdout:
            try:
                self.answers.put(json.loads(line))
            except ValueError:
                continue
        self.answers.put(None)

    def _read_stderr(self) -> None:
        for line in self.process.stderr:
            self.stderr.append(line.strip())

    def send(self, message: dict) -> None:
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def ask(self, identifier: int, method: str, params: dict, deadline: float) -> dict:
        self.send({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            try:
                answer = self.answers.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError from None
            if answer is None:
                raise EOFError
            if isinstance(answer, dict) and answer.get("id") == identifier:
                return answer

    def bridge_reason(self) -> str | None:
        """The stable reason the bridge printed last ("agent-platform bridge: <reason>")."""
        for line in reversed(self.stderr):
            if line.startswith("agent-platform bridge: "):
                return line.removeprefix("agent-platform bridge: ").strip()[:120] or None
        return None

    def close(self) -> None:
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        for reader in self.readers:
            reader.join(timeout=2)
        for stream in (self.process.stdout, self.process.stderr):
            try:
                stream.close()
            except OSError:
                pass


def _projects(answer: dict) -> list[dict]:
    """The projects in list_project_contexts' answer: names and the repository, nothing else."""
    try:
        text = answer["result"]["content"][0]["text"]
        value = json.loads(text)
    except (KeyError, IndexError, TypeError, ValueError):
        return []
    projects = []
    for item in [*(value.get("projects") or []), *(value.get("sharedProjects") or [])][:MAX_PROJECTS_SHOWN]:
        if not isinstance(item, dict) or not isinstance(item.get("displayName"), str):
            continue
        repository = item.get("repository") if isinstance(item.get("repository"), dict) else None
        projects.append({
            "id": str(item.get("id", ""))[:120],
            "name": item["displayName"][:200],
            "repository": f"{repository.get('owner')}/{repository.get('name')}"[:200] if repository else None,
            "shared": "ownerOrganization" in item,
        })
    return projects


def check_service(command: list[str], service: str, timeout: float = SERVICE_TIMEOUT_SECONDS) -> dict:
    """Start one configured entry and talk to its service the way the app does."""
    result: dict = {"service": service, "status": "failed", "reason": None, "message": None, "tools": None}
    try:
        session = _Session(command)
    except OSError:
        result["reason"] = "bridge_not_started"
        return result
    deadline = time.monotonic() + timeout
    try:
        answer = session.ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": CHECK_CLIENT}, deadline)
        if "result" not in answer:
            raise LookupError(answer)
        session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = session.ask(2, "tools/list", {}, deadline)
        if "result" not in tools:
            raise LookupError(tools)
        listed = tools["result"].get("tools") if isinstance(tools["result"], dict) else None
        result["tools"] = len(listed) if isinstance(listed, list) else 0
        if service == "projectContext":
            projects = session.ask(3, "tools/call", {"name": "list_project_contexts", "arguments": {}}, deadline)
            if "result" not in projects or projects["result"].get("isError"):
                raise LookupError(projects)
            result["projects"] = _projects(projects)
        result["status"] = "ok"
    except TimeoutError:
        result["reason"] = "timeout"
    except EOFError:
        result["reason"] = session.bridge_reason() or "bridge_stopped"
    except LookupError as error:
        answer = error.args[0] if error.args and isinstance(error.args[0], dict) else {}
        message = (answer.get("error") or {}).get("message") if isinstance(answer.get("error"), dict) else None
        result["reason"] = session.bridge_reason() or "service_refused"
        result["message"] = message[:600] if isinstance(message, str) else None
    except (OSError, ValueError):
        result["reason"] = session.bridge_reason() or "bridge_stopped"
    finally:
        session.close()
    # The bridge prints its reason on stderr before it answers on stdout, and the two are read by
    # separate threads: only once the session is closed is all of stderr in. A generic reason
    # gives way to the bridge's own then (2026-10-21: under load the gate saw "service_refused"
    # where the bridge had said "mcp_endpoint_unreachable").
    if result["status"] != "ok" and result["reason"] in (None, "bridge_stopped", "service_refused"):
        result["reason"] = session.bridge_reason() or result["reason"] or "bridge_stopped"
    return result


def _check_entries(entries: dict[str, dict], timeout: float, provider: str = "") -> list[dict]:
    """Every service through the entry the app has for it, all at once."""
    from install_app_agent_channels import config_keys_for

    keys = config_keys_for(provider)
    planned: list[tuple[str, list[str] | None, str | None]] = []
    for service in CHECK_SERVICES:
        entry = entries.get(keys[service])
        if entry is None:
            planned.append((service, None, "entry_missing"))
        elif _bridge_command(entry) is None:
            # A connection from before the app agents (a URL with the owner's token): the app
            # does not start it through this computer, so it is not checked as one that does.
            planned.append((service, None, "entry_not_bridge"))
        else:
            planned.append((service, _bridge_command(entry), None))
    services = []
    with ThreadPoolExecutor(max_workers=len(planned)) as pool:
        futures = [(service, reason, pool.submit(check_service, command, service, timeout) if command else None)
                   for service, command, reason in planned]
        for service, reason, future in futures:
            services.append(future.result() if future else
                            {"service": service, "status": "failed", "reason": reason, "message": None, "tools": None})
    return services


def work_sessions(provider: str, home: Path) -> dict | None:
    """Whether the app's hook reports its threads, from the trace the hook leaves when it gives
    up (work_session_hook.record_failure: a stable code and a time, nothing of the conversation).

    26.10.2026 (work-ff811520): the hooks of Claude Code and Codex failed on every event without
    a word and nobody could tell. None for an app without such a hook, and when there is no
    trace. A trace older than the latest installation of the hooks is reported as `superseded`:
    the hooks were installed again since, and the next thread says whether that helped."""
    receipt = WORK_SESSION_RECEIPTS.get(provider)
    if receipt is None:
        return None
    path = home / ".agent-platform" / "work-sessions" / provider / "last-error.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("code"), str):
        return None
    at = value.get("at") if isinstance(value.get("at"), str) else None
    try:
        superseded = (home / receipt).stat().st_mtime > path.stat().st_mtime
    except OSError:
        superseded = False
    return {"status": "superseded" if superseded else "failed", "reason": WORK_SESSIONS_NOT_SENT,
            "code": value["code"][:120], "at": at[:40] if at else None}


def _with_work_sessions(report: dict, home: Path) -> list[dict]:
    """The app's work sessions in its report; as a failure to settle with when they fail."""
    trace = work_sessions(report["provider"], home)
    if trace is None:
        return []
    report["workSessions"] = trace
    return [trace] if trace["status"] == "failed" else []


def _settle(report: dict, extra: list[dict] = ()) -> dict:
    failed = [item for item in [*report["services"], *extra] if item["status"] != "ok"]
    report["status"] = "ok" if report["services"] and not failed else "failed"
    report["reason"] = failed[0]["reason"] if failed else report["reason"]
    return report


def check_app(provider: str, home: Path, timeout: float = SERVICE_TIMEOUT_SECONDS) -> dict:
    path = app_config(provider, home)
    report: dict = {"provider": provider, "status": "failed", "reason": None, "services": []}
    if not path.is_file():
        report["reason"] = "config_missing"
        return report
    try:
        entries = app_entries(provider, path, home)
    except (OSError, ValueError, UnicodeError):
        report["reason"] = "config_unreadable"
        return report
    report["services"] = _check_entries(entries, timeout, provider)
    return _settle(report, _with_work_sessions(report, home))


def selected_folders(home: Path) -> list[dict] | None:
    """The folders of the selected projects with the apps each was given, when Artificial Memory
    works only there; None when it works in every project. A task's worktree is its dispatcher's."""
    state = read_state(home)
    if state.get("scope") != "selected_projects" or state.get("leaving"):
        return None
    return [receipt for receipt in recorded_folders(home) if receipt.get("owner", "sync") == "sync"]


def project_entries(provider: str, folder: Path, home: Path) -> dict[str, dict]:
    """The servers `provider` reads in a selected folder; FileNotFoundError when it has no config there."""
    if provider == "claude":
        value = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
        project = (value.get("projects") or {}).get(claude_project_key(folder)) if isinstance(value, dict) else None
        servers = project.get("mcpServers") if isinstance(project, dict) else None
        if not isinstance(servers, dict):
            raise FileNotFoundError(folder)
        return {key: entry for key, entry in servers.items() if isinstance(entry, dict)}
    return app_entries(provider, folder / PROJECT_CONFIGS[provider], home)


def check_app_in_folders(provider: str, home: Path, folders: list[dict],
                         timeout: float = SERVICE_TIMEOUT_SECONDS) -> dict:
    """An app in the scope of selected projects: every folder it was given holds the platform's
    channels, and the services answer through them (they are the same entries in every folder)."""
    from install_app_agent_channels import config_keys_for

    keys = config_keys_for(provider)
    report: dict = {"provider": provider, "status": "failed", "reason": None, "services": [], "projects": []}
    if provider in CHAT_CONFIG_APPS:
        return check_app(provider, home, timeout)
    # By project, as a person reads them (the records are named by a digest of the folder's path).
    given = sorted((receipt for receipt in folders if provider in (receipt.get("apps") or [])),
                   key=lambda receipt: str(receipt.get("projectId") or ""))
    if not given:
        report["reason"] = "no_project_folder"
        return report
    # The entries the services are asked through: of a folder that has them all, if one does.
    candidates: list[dict[str, dict]] = []
    for receipt in given:
        folder = Path(receipt["folder"])
        item = {"projectId": receipt.get("projectId"), "status": "failed", "reason": None}
        try:
            entries = project_entries(provider, folder, home)
        except FileNotFoundError:
            item["reason"] = "config_missing"
        except (OSError, ValueError, UnicodeError):
            item["reason"] = "config_unreadable"
        else:
            if not all(keys[service] in entries for service in CHECK_SERVICES):
                item["reason"] = "entry_missing"
            elif provider == "codex" and not codex_trusts(home / ".codex" / "config.toml", folder):
                # Codex reads a project's config only once the person trusted the project.
                item["reason"] = "untrusted"
            else:
                item["status"] = "ok"
            candidates.append(entries)
        report["projects"].append(item)
    if candidates:
        complete = [entries for entries in candidates if all(keys[service] in entries for service in CHECK_SERVICES)]
        report["services"] = _check_entries((complete or candidates)[0], timeout, provider)
    return _settle(report, [*report["projects"], *_with_work_sessions(report, home)])


def connected_apps(home: Path, folders: list[dict] | None = None) -> list[str]:
    """The apps whose config holds an entry of the platform's channels, when none were named; in
    the selected projects, the apps the folders were given."""
    from install_app_agent_channels import config_keys_for

    found = {app for receipt in folders or [] for app in receipt.get("apps") or []}
    for provider in (CHAT_CONFIG_APPS if folders is not None else CHECK_APPS):
        path = app_config(provider, home)
        try:
            entries = app_entries(provider, path, home) if path.is_file() else {}
        except (OSError, ValueError, UnicodeError):
            entries = {}
        if any(key in entries for key in config_keys_for(provider).values()):
            found.add(provider)
    return [provider for provider in CHECK_APPS if provider in found]


def check_connection(providers: list[str] | None = None, home: Path | None = None,
                     timeout: float = SERVICE_TIMEOUT_SECONDS) -> dict:
    """Check every app (the ones named, or the ones the client wrote channels into) and keep the outcome."""
    home = home or Path.home()
    folders = selected_folders(home)
    apps = [app for app in dict.fromkeys(providers or connected_apps(home, folders)) if app in CHECK_APPS]

    def check(app: str) -> dict:
        return check_app(app, home, timeout) if folders is None else check_app_in_folders(app, home, folders, timeout)
    with ThreadPoolExecutor(max_workers=max(1, len(apps))) as pool:
        reports = list(pool.map(check, apps))
    outcome = {"version": CONNECTION_CHECK_VERSION, "checkedAt": iso_now(),
               "scope": "all_projects" if folders is None else "selected_projects", "apps": reports,
               "status": "ok" if reports and all(item["status"] == "ok" for item in reports) else "failed"}
    try:
        write_private_json(home / ".agent-platform" / "client" / CONNECTION_CHECK_FILE, outcome)
    except OSError:
        pass
    return outcome


def print_connection_check(providers: list[str] | None) -> int:
    outcome = check_connection(providers)
    sys.stdout.write(json.dumps(outcome, ensure_ascii=False) + "\n")
    return 0
