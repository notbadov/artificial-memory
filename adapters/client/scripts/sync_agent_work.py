"""The work dispatcher of this computer's apps: the mode "take ready tasks" (work-9fedaefe).

The owner switches the mode on in Console for an app of the computer that carries out a task
without a person. The service names those apps in the desired state (`agentWork`), and this
file keeps one background job per app that starts the dispatcher (`agent_work_dispatcher.py`,
installed with the client) as that app's own agent: the identity the run has just registered
(`sync_app_agents.configure_app_agent_channels`), its key, the task channel of the desired
state. The dispatcher needs neither the client's credential nor a connection made by hand.

On macOS the job is a LaunchAgent, `com.artificial-memory.agent-work.<app>.<id>`; on Windows a
Scheduled Task, `Artificial Memory Agent Work (<app>, <computer id>)`, that starts `pythonw.exe`,
which has no console and so no window (the lesson of 2026-10-13, adapters/agent-work/
agent_work_task.py). Either starts at sign-in and again after a failure, never after the
dispatcher ended as it was asked to (switched off, its agent refused). Switching the mode off
lets a task in progress finish: the dispatcher is asked to stop taking tasks (`control.json`
{"mode": "drain"}), and its job is removed once it has. A job whose definition changed (a new
release, another interpreter) is loaded again only while no task runs, for the same reason.
Ending the connection stops every job before the service is told, while the agent can still
complete its run (`stop_agent_work`, called by `sync_disconnect`): launchd's bootout sends the
dispatcher SIGTERM; Windows ends a task without a signal, so the dispatcher is first asked to
stop ({"mode": "stop"}) and given time to end its provider and complete the run.

What the dispatcher says of itself (`status.json`, codes and ids only) is what the run reports:
its state, and how many tasks it runs at once out of how many the connection allows.

How many tasks each dispatcher runs at once is the computer's own number, the owner's on its
card (`agentWork.maxParallel`, one unless chosen): this file writes it to `places.json` next to
the jobs on every run, and each dispatcher reads it at every poll and takes the smaller of it and
its connection's limit (2026-10-22, work-496a6c12: seven sessions at once under a limit of 32).

Which folder is which project the dispatcher reads from `projects.json` next to the jobs, which
this file writes on every run while the mode is on (sync_project_checkouts.py finds them); each
project is reported with what became of its folder. Without a folder for any project the
dispatcher waits and says so, and Console shows it.

This file is a part of `sync_client.py`, the entry point. Of the client it imports the base,
the places of Codex and the finding of project checkouts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.sax.saxutils
from collections.abc import Callable
from pathlib import Path

from sync_base import _private_write_text, client_platform, windows_system_tool, write_private_json
from sync_codex_versions import codex_binaries
from sync_project_checkouts import (
    default_candidates,
    desired_checkout_projects,
    local_checkouts,
    resolve_checkouts,
    write_checkouts,
)

# The apps that carry out a task with nobody at the keyboard, as the service names them.
AGENT_WORK_APPS = ("codex", "claude", "opencode")
# What this client can run, per system.
AGENT_WORK_SUPPORTED = {"macos": ("codex", "claude", "opencode"), "windows": ("codex", "claude", "opencode")}
DISPATCHER_FILE = "agent_work_dispatcher.py"
LAUNCH_AGENT_PREFIX = "com.artificial-memory.agent-work"
WINDOWLESS_PYTHON = "pythonw.exe"
# How long ending the connection waits on Windows for a dispatcher to end its task by itself.
STOP_WAIT_SECONDS = 30
# A job's state without a status from its dispatcher: nothing has been said yet.
NO_STATUS = {"state": None, "reason": None, "workItemId": None, "updatedAt": None}
# How many tasks a dispatcher runs at once and how many its connection allows: reported only
# to a service that names this field (clientReportFields).
PLACES_FIELD = "agentWork.places"
PROJECTS_FILE = "projects.json"
PLACES_FILE = "places.json"
# The computer's number of tasks at once without a word from the service, and the most it takes.
DEFAULT_COMPUTER_PLACES = 1
MAX_COMPUTER_PLACES = 8
# The worktrees of a dispatcher; one that is still there holds work and is not deleted.
WORKTREES = "worktrees"
STATES = frozenset({"starting", "idle", "running", "draining", "stopped", "failed"})
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
WORK_ITEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]{8,15}(Z|[+-][0-9]{2}:[0-9]{2})")
# launchd gives a job /usr/bin:/bin:/usr/sbin:/sbin; the app's own directory goes first.
SYSTEM_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")

Runner = Callable[..., subprocess.CompletedProcess]


def agent_work_root(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".agent-platform" / "client" / "agent-work"


def agent_work_projects(home: Path | None = None) -> Path:
    """The projects of this computer with their folders, as every dispatcher of it reads them."""
    return agent_work_root(home) / PROJECTS_FILE


def agent_work_places(home: Path | None = None) -> Path:
    """How many tasks each dispatcher of this computer runs at once, as every one of them reads it."""
    return agent_work_root(home) / PLACES_FILE


def desired_places(desired: dict) -> int:
    """The computer's number of tasks at once in the desired state; one when it says nothing
    (an older service) or anything outside what a computer may be given."""
    value = (desired.get("agentWork") or {}).get("maxParallel")
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_COMPUTER_PLACES:
        return value
    return DEFAULT_COMPUTER_PLACES


def dispatcher_label(client_id: str, provider: str) -> str:
    suffix = hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:16]
    return f"{LAUNCH_AGENT_PREFIX}.{provider}.{suffix}"


def dispatcher_plist(client_id: str, provider: str, home: Path | None = None) -> Path:
    return (home or Path.home()) / "Library" / "LaunchAgents" / (dispatcher_label(client_id, provider) + ".plist")


def dispatcher_task_name(client_id: str, provider: str) -> str:
    return f"Artificial Memory Agent Work ({provider}, {client_id})"


def claude_places(home: Path, which: Callable[[str], str | None] = shutil.which, system: str = "macos") -> list[Path]:
    """Where Claude Code's program may be: on the PATH of this run, where its own installer puts
    it, and the usual places of Homebrew, npm and nvm (the hourly job has no terminal's PATH)."""
    on_path = which("claude")
    places = [Path(on_path)] if on_path else []
    if system == "windows":
        appdata = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
        return places + [home / ".local/bin/claude.exe", appdata / "npm/claude.cmd"]
    places += [home / ".local/bin/claude", home / ".claude/local/claude", Path("/opt/homebrew/bin/claude"),
               Path("/usr/local/bin/claude"), home / ".npm-global/bin/claude", home / ".volta/bin/claude"]
    places += sorted((home / ".nvm/versions/node").glob("*/bin/claude"))
    return places


def opencode_places(home: Path, which: Callable[[str], str | None] = shutil.which, system: str = "macos") -> list[Path]:
    """Where OpenCode's program may be: on the PATH of this run, where its own installer puts it
    (`~/.opencode/bin`), and the usual places of Homebrew, npm, bun and nvm."""
    on_path = which("opencode")
    places = [Path(on_path)] if on_path else []
    if system == "windows":
        appdata = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
        return places + [home / ".opencode/bin/opencode.exe", home / ".bun/bin/opencode.exe", appdata / "npm/opencode.cmd"]
    places += [home / ".opencode/bin/opencode", Path("/opt/homebrew/bin/opencode"), Path("/usr/local/bin/opencode"),
               home / ".local/bin/opencode", home / ".bun/bin/opencode", home / ".npm-global/bin/opencode",
               home / ".volta/bin/opencode"]
    places += sorted((home / ".nvm/versions/node").glob("*/bin/opencode"))
    return places


def provider_program(provider: str, home: Path, system: str = "macos") -> Path | None:
    """The app's program, by its place: launchd's PATH would not find a Homebrew or npm one."""
    if provider == "codex":
        found = codex_binaries(home, system)
        return found[0] if found else None
    if provider == "claude":
        return next((place for place in claude_places(home, system=system) if place.is_file()), None)
    if provider == "opencode":
        return next((place for place in opencode_places(home, system=system) if place.is_file()), None)
    return None


def dispatcher_command(client_root: Path, provider: str, program: Path, channel: str, sha: str,
                       mappings: Path, state_dir: Path, python: str | None = None,
                       places: Path | None = None) -> list[str]:
    places = places or mappings.with_name(PLACES_FILE)
    return [
        python or sys.executable, str(client_root / DISPATCHER_FILE),
        "--app-agent", provider, "--provider", provider, "--provider-executable", str(program),
        "--mcp-url", channel, "--state-dir", str(state_dir),
        "--project-mappings", str(mappings), "--computer-places", str(places), "--agent-platform-sha", sha,
    ]


def _escaped(value: str) -> str:
    return xml.sax.saxutils.escape(value)


def launch_agent_source(label: str, command: list[str], program: Path, state_dir: Path) -> str:
    path = ":".join(dict.fromkeys([str(program.parent), *SYSTEM_PATH]))
    log = state_dir / "logs" / "launchd.log"
    arguments = "".join(f"<string>{_escaped(part)}</string>" for part in command)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>\n'
        f'<key>Label</key><string>{_escaped(label)}</string>\n'
        f'<key>ProgramArguments</key><array>{arguments}</array>\n'
        '<key>EnvironmentVariables</key><dict>'
        f'<key>PATH</key><string>{_escaped(path)}</string>'
        '<key>PYTHONUTF8</key><string>1</string></dict>\n'
        f'<key>WorkingDirectory</key><string>{_escaped(str(state_dir))}</string>\n'
        '<key>RunAtLoad</key><true/>\n'
        # Started again after a failure; not after it ended as it was asked to (exit code 0).
        '<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>\n'
        '<key>ThrottleInterval</key><integer>60</integer>\n'
        # Time to end the provider and complete its run as failed before launchd kills it.
        '<key>ExitTimeOut</key><integer>30</integer>\n'
        '<key>ProcessType</key><string>Background</string>\n'
        # What is printed before the dispatcher's own log is set up; the log is agent-work.log.
        f'<key>StandardOutPath</key><string>{_escaped(str(log))}</string>\n'
        f'<key>StandardErrorPath</key><string>{_escaped(str(log))}</string>\n'
        '</dict></plist>\n'
    )


def scheduled_task_source(command: list[str], state_dir: Path, user: str) -> str:
    """The task: at this user's sign-in, for as long as they stay signed in, started again after
    a failure. `command[0]` is pythonw.exe; the key of the app's agent is sealed by DPAPI for this
    user, so the task runs only while they are signed in, as the hourly one does."""
    if Path(command[0]).name.lower() != WINDOWLESS_PYTHON:
        raise ValueError("the task must start pythonw.exe: a console program would be given a window")
    arguments = subprocess.list2cmdline(command[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Artificial Memory: this app's agent takes ready tasks and runs them. Log: .agent-platform\\client\\agent-work</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{_escaped(user)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{_escaped(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{_escaped(command[0])}</Command>
      <Arguments>{_escaped(arguments)}</Arguments>
      <WorkingDirectory>{_escaped(str(state_dir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def read_status(state_dir: Path) -> dict:
    """What the dispatcher last said of itself, reduced to what may be reported."""
    value = _status_document(state_dir)
    if value is None:
        return dict(NO_STATUS)

    def kept(key: str, pattern: re.Pattern) -> str | None:
        item = value.get(key)
        return item if isinstance(item, str) and pattern.fullmatch(item) else None

    def count(key: str) -> int | None:
        item = value.get(key)
        return item if isinstance(item, int) and not isinstance(item, bool) and 0 <= item <= 32 else None

    return {"state": value["state"], "reason": kept("reason", CODE), "workItemId": kept("workItemId", WORK_ITEM),
            "updatedAt": kept("updatedAt", TIMESTAMP), "active": count("active"), "limit": count("limit")}


def _status_document(state_dir: Path) -> dict | None:
    try:
        raw = (state_dir / "status.json").read_bytes()
        value = json.loads(raw) if len(raw) <= 4096 else None
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(value, dict) or value.get("version") != 1 or value.get("state") not in STATES:
        return None
    return value


def _domain() -> str:
    return f"gui/{getattr(os, 'getuid', lambda: 0)()}"


def _launchctl(run: Runner, *arguments: str) -> subprocess.CompletedProcess:
    return run(["launchctl", *arguments], capture_output=True, text=True, encoding="utf-8",
               errors="replace", check=False)


def job_state(label: str, run: Runner) -> str | None:
    """"running", "stopped" (loaded, its process ended) or None when launchd does not have it."""
    printed = _launchctl(run, "print", f"{_domain()}/{label}")
    if printed.returncode != 0:
        return None
    return "running" if re.search(r"^\s*state = running\s*$", printed.stdout or "", re.MULTILINE) else "stopped"


def _without_os_scheduler(command, *positional, **options) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(command, 0, "", "")


def windows_process_alive(pid: int) -> bool:  # pragma: no cover - exercised on Windows
    """Whether a process of this id still runs (OpenProcess and its exit code, no console)."""
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class LaunchAgentJob:
    """The dispatcher of one app as a LaunchAgent of this user."""

    def __init__(self, client_id: str, provider: str, home: Path, run: Runner) -> None:
        self.label = dispatcher_label(client_id, provider)
        self.path = dispatcher_plist(client_id, provider, home)
        self.run = run

    def present(self) -> bool:
        return self.path.is_file() or self.path.is_symlink()

    def current(self) -> str | None:
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError:
            return None

    def definition(self, command: list[str], program: Path, state_dir: Path) -> str:
        return launch_agent_source(self.label, command, program, state_dir)

    def state(self) -> str | None:
        return job_state(self.label, self.run)

    def install(self, source: str) -> bool:
        _private_write_text(self.path, source)
        _launchctl(self.run, "bootout", f"{_domain()}/{self.label}")
        return _launchctl(self.run, "bootstrap", _domain(), str(self.path)).returncode == 0

    def start(self) -> None:
        _launchctl(self.run, "kickstart", f"{_domain()}/{self.label}")

    def remove(self) -> None:
        # bootout sends the dispatcher SIGTERM and waits for it (ExitTimeOut).
        _launchctl(self.run, "bootout", f"{_domain()}/{self.label}")
        self.path.unlink(missing_ok=True)


class ScheduledTaskJob:
    """The dispatcher of one app as a Scheduled Task of this user, started with pythonw.exe.

    What was registered is kept next to the dispatcher's state (`task.xml`), so a run compares
    texts instead of reading back what schtasks prints in the console's code page. Whether the
    dispatcher runs is its own process, named in its status."""

    def __init__(self, client_id: str, provider: str, state_dir: Path, run: Runner,
                 alive: Callable[[int], bool]) -> None:
        self.name = dispatcher_task_name(client_id, provider)
        self.state_dir = state_dir
        self.record = state_dir / "task.xml"
        self.run = run
        self.alive = alive

    def _schtasks(self, *arguments: str) -> subprocess.CompletedProcess:
        return self.run([windows_system_tool("schtasks.exe"), *arguments], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def present(self) -> bool:
        return self.record.is_file()

    def current(self) -> str | None:
        try:
            return self.record.read_text(encoding="utf-8")
        except OSError:
            return None

    def definition(self, command: list[str], program: Path, state_dir: Path) -> str:
        domain, name = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
        if not name:
            raise ValueError("USERNAME is not set")
        windowless = str(Path(command[0]).with_name(WINDOWLESS_PYTHON))
        return scheduled_task_source([windowless, *command[1:]], state_dir, f"{domain}\\{name}" if domain else name)

    def state(self) -> str | None:
        if self._schtasks("/Query", "/TN", self.name).returncode != 0:
            return None
        status = _status_document(self.state_dir)
        if status is None:
            # Registered and started, and nothing said yet: a dispatcher writes its state first.
            return "running"
        pid = status.get("pid")
        running = (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
                   and status.get("state") != "stopped" and self.alive(pid))
        return "running" if running else "stopped"

    def install(self, source: str) -> bool:
        windowless = re.search(r"<Command>([^<]+)</Command>", source)
        if not windowless or not Path(xml.sax.saxutils.unescape(windowless.group(1))).is_file():
            raise FileNotFoundError("pythonw.exe")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.state_dir) as directory:
            definition = Path(directory) / "agent-work-task.xml"
            definition.write_text(source, encoding="utf-16")
            if self._schtasks("/Create", "/F", "/TN", self.name, "/XML", str(definition)).returncode != 0:
                return False
        _private_write_text(self.record, source)
        return self._schtasks("/Run", "/TN", self.name).returncode == 0

    def start(self) -> None:
        self._schtasks("/Run", "/TN", self.name)

    def remove(self) -> None:
        self._schtasks("/End", "/TN", self.name)
        self._schtasks("/Delete", "/F", "/TN", self.name)
        self.record.unlink(missing_ok=True)


def _job(system: str, client_id: str, provider: str, home: Path, run: Runner, alive: Callable[[int], bool]):
    if system == "windows":
        return ScheduledTaskJob(client_id, provider, agent_work_root(home) / provider, run, alive)
    return LaunchAgentJob(client_id, provider, home, run)


def _receipt(job: str, status: dict, reason: str | None = None) -> dict:
    return {"job": job, **status, **({"reason": reason} if reason is not None else {})}


def _reportable(receipt: dict, places: bool) -> dict:
    """A receipt with the fields this service takes: the places only where it names them."""
    if places:
        return {"active": None, "limit": None, **receipt}
    return {key: value for key, value in receipt.items() if key not in {"active", "limit"}}


def _remove(job, state_dir: Path) -> None:
    job.remove()
    (state_dir / "control.json").unlink(missing_ok=True)


def _apply_one(args: argparse.Namespace, provider: str, wanted: bool, supported: bool, desired: dict,
               channel_receipts: dict, channels: dict, home: Path, job,
               find_program: Callable[[str, Path], Path | None]) -> dict | None:
    client_root = home / ".agent-platform" / "client"
    state_dir = agent_work_root(home) / provider
    present = supported and job.present()
    status = read_status(state_dir)
    if not wanted or not supported:
        if not present:
            return _receipt("failed", dict(NO_STATUS), "not_supported_here") if wanted else None
        if job.state() == "running" and status["state"] == "running":
            # A task is in progress: it is finished, and no other is taken.
            write_private_json(state_dir / "control.json", {"version": 1, "mode": "drain"})
            return _receipt("running", status, "disabled")
        _remove(job, state_dir)
        return _receipt("removed", status, "disabled")
    reason = None
    program = find_program(provider, home)
    if (channel_receipts.get(provider) or {}).get("status") != "configured" or "collaboration" not in channels:
        reason = "app_agent_unavailable"  # its agent was not registered or cannot reach the task channel
    elif program is None:
        reason = "provider_missing"
    elif not (client_root / DISPATCHER_FILE).is_file():
        reason = "dispatcher_missing"
    if reason is not None:
        if present:
            _remove(job, state_dir)
        return _receipt("failed", status, reason)
    (state_dir / "control.json").unlink(missing_ok=True)
    command = dispatcher_command(client_root, provider, program, channels["collaboration"],
                                 desired["release"]["agentPlatformSha"], agent_work_projects(home), state_dir)
    source = job.definition(command, program, state_dir)
    state = job.state()
    if job.current() != source or state is None:
        if state == "running" and status["state"] == "running":
            # Loading it again now would end the running task; the next run does it.
            return _receipt("running", status, "update_waits")
        (state_dir / "logs").mkdir(parents=True, exist_ok=True)
        try:
            if not job.install(source):
                return _receipt("failed", status, "job_not_loaded")
        except FileNotFoundError:
            return _receipt("failed", status, "windowless_python_missing")
    elif state == "stopped":
        # It ended (switched off before, or its agent was refused); the mode is on and its
        # agent has just been registered, so it is started again.
        job.start()
    return _receipt("running" if job.state() == "running" else "stopped", status)


def apply_agent_work(args: argparse.Namespace, desired: dict, channel_receipts: dict, channels: dict, *,
                     run: Runner | None = None, platform: str | None = None,
                     find_program: Callable[[str, Path], Path | None] | None = None,
                     alive: Callable[[int], bool] = windows_process_alive) -> dict:
    """Start, keep or stop the dispatcher of each app as the desired state says; per app, what
    its job and its dispatcher are doing. Only apps that are on, or whose job this run removed,
    are named. Never raises for one app: a run of the client does not fail for this mode."""
    run = run or subprocess.run
    home = Path.home()
    system = platform or client_platform()
    find = find_program or (lambda provider, place: provider_program(provider, place, system))
    chosen = set((desired.get("agentWork") or {}).get("providers") or [])
    places = PLACES_FIELD in (desired.get("clientReportFields") or [])
    report: dict = {}
    if chosen:
        try:
            # Before the jobs: a dispatcher started this run reads it at its first poll.
            write_private_json(agent_work_places(home), {"version": 1, "maxParallel": desired_places(desired)})
        except OSError:
            # The dispatchers keep the number they read last, or one task without any.
            pass
    for provider in AGENT_WORK_APPS:
        supported = provider in AGENT_WORK_SUPPORTED.get(system, ())
        try:
            receipt = _apply_one(args, provider, provider in chosen, supported, desired, channel_receipts,
                                 channels, home, _job(system, args.client_id, provider, home, run, alive), find)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            receipt = _receipt("failed", dict(NO_STATUS), "job_not_written")
        if receipt is not None:
            report[provider] = _reportable(receipt, places)
    return report


def apply_agent_work_projects(args: argparse.Namespace, desired: dict, *,
                              candidates: Callable[[], list[Path]] | None = None) -> list[dict] | None:
    """Write which folder is which project for the dispatchers, while the mode is on for an app
    this computer runs; per project, what became of its folder. None while the mode is off.

    Before the jobs: a dispatcher started this run reads the file at once. Never raises: a run
    of the client does not fail for this mode; a file that cannot be written leaves the
    dispatchers saying they have no project, and the projects unreported."""
    home = Path.home()
    system = client_platform()
    chosen = set((desired.get("agentWork") or {}).get("providers") or [])
    if not chosen & set(AGENT_WORK_SUPPORTED.get(system, ())):
        return None
    look = candidates or default_candidates(home, args.codex_root / "config.toml", args.claude_config)
    try:
        entries, report = resolve_checkouts(desired_checkout_projects(desired),
                                            local=local_checkouts(args.project_mappings), candidates=look)
        write_checkouts(agent_work_projects(home), entries)
    except OSError:
        return None
    return report


def stop_agent_work(client_id: str | None, home: Path | None = None, *, run: Runner | None = None,
                    platform: str | None = None, alive: Callable[[int], bool] = windows_process_alive,
                    wait_seconds: float = STOP_WAIT_SECONDS, sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """Ending the connection: every dispatcher of this computer is stopped (its task is ended and
    its run completed as failed while its agent still has its key) and its files go."""
    home = home or Path.home()
    system = platform or client_platform()
    if run is None:
        # The OS scheduler is asked only about the jobs of the person's own home; a home given
        # for another (a test, an installer's dry run) has its files removed and nothing else.
        run = subprocess.run if home == Path.home() else _without_os_scheduler
    removed: list[str] = []
    kept: list[Path] = []
    if client_id and system in AGENT_WORK_SUPPORTED:
        for provider in AGENT_WORK_APPS:
            state_dir = agent_work_root(home) / provider
            job = _job(system, client_id, provider, home, run, alive)
            if not job.present():
                continue
            if system == "windows" and job.state() == "running":
                # Windows ends a task without a signal: the dispatcher ends its provider and
                # completes the run itself when asked, and is waited for a while.
                write_private_json(state_dir / "control.json", {"version": 1, "mode": "stop"})
                deadline = time.monotonic() + wait_seconds
                while job.state() == "running" and time.monotonic() < deadline:
                    sleep(1.0)
            _remove(job, state_dir)
            removed.append(provider)
    root = agent_work_root(home)
    if root.is_dir():
        for state_dir in root.iterdir():
            if (state_dir / WORKTREES).is_dir() and any((state_dir / WORKTREES).iterdir()):
                # A dispatcher that was killed left a task's worktree: the work in it is the
                # person's to keep, and git still knows it (`git worktree list`).
                kept.append(state_dir / WORKTREES)
        for item in root.iterdir():
            if item.is_dir() and not item.is_symlink():
                if item / WORKTREES in kept:
                    for inner in item.iterdir():
                        if inner.name != WORKTREES:
                            shutil.rmtree(inner) if inner.is_dir() and not inner.is_symlink() else inner.unlink()
                else:
                    shutil.rmtree(item)
            else:
                item.unlink()
        if not kept:
            root.rmdir()
        if not removed:
            removed.append("files")
    return removed
