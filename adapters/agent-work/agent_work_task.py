#!/usr/bin/env python3
"""Register the work dispatcher as a Windows task that has no window.

Until 2026-10-13 the task «Artificial Memory Agent Work» on the one computer that runs the
dispatcher was made by hand: `powershell.exe -WindowStyle Hidden -File run-agent-work.ps1`,
started at sign-in. PowerShell and python.exe are console programs. A console program
started by the Task Scheduler gets a console of its own, and `-WindowStyle Hidden` hides its
window only after it exists; on a computer where Windows Terminal hosts consoles that window
is a Terminal window, and it showed everything the dispatcher printed.

The task this file registers runs `pythonw.exe`, which is not a console program: no console
is made, so there is no window to hide or to come back. The dispatcher writes what it has to
say to `<state-dir>/logs/agent-work.log` (`configure_logging` in agent_work_dispatcher.py),
and starts Codex and git without a window itself.

    python adapters/agent-work/agent_work_task.py install [-- <dispatcher arguments>]
    python adapters/agent-work/agent_work_task.py show    [-- <dispatcher arguments>]
    python adapters/agent-work/agent_work_task.py remove

`install` replaces a task of the same name, the hand-made one included, and starts it.
The task belongs to the person who runs this and runs only while that person is signed in:
the connection's private key is sealed by DPAPI for that user.

A connected computer does not need this: the synchronization client registers a task of its
own when the owner switches on «Брать готовые задачи» (adapters/client/scripts/sync_agent_work.py).
"""

from __future__ import annotations

import argparse
import ntpath
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

TASK_NAME = "Artificial Memory Agent Work"
DISPATCHER = Path(__file__).resolve().with_name("agent_work_dispatcher.py")
WINDOWLESS_PYTHON = "pythonw.exe"


def windowless_python(interpreter: str) -> Path:
    """`pythonw.exe` beside the interpreter that runs this: the same environment, no console."""
    return Path(interpreter).with_name(WINDOWLESS_PYTHON)


def task_xml(python: Path, dispatcher: Path, arguments: list[str], user: str) -> str:
    """The task: at this user's sign-in, for as long as they stay signed in, restarted if it stops."""
    if python.name.lower() != WINDOWLESS_PYTHON:
        raise SystemExit(
            f"the task must start {WINDOWLESS_PYTHON}: {python.name} is a console program and "
            "Windows would give it a window"
        )
    command_line = subprocess.list2cmdline([str(dispatcher), *arguments])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Artificial Memory: takes the tasks assigned to this computer's agent and runs them. Log: .agent-platform\\agent-work\\logs\\agent-work.log</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(user)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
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
      <Command>{escape(str(python))}</Command>
      <Arguments>{escape(command_line)}</Arguments>
      <WorkingDirectory>{escape(str(dispatcher.parent))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def current_user() -> str:
    domain, name = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
    if not name:
        raise SystemExit("USERNAME is not set: run this as the person the dispatcher works for")
    return f"{domain}\\{name}" if domain else name


def windows_system_tool(*parts: str) -> str:
    """The full path of a program of Windows itself, under System32 of this installation.

    Windows looks for a program named without a path in the directory of the process that
    starts it before it looks in PATH, so a `schtasks.exe` left there would run instead of the
    real one, in places with a secret in its environment. Without a SystemRoot that names a
    directory on a drive the system directory is unknown, and nothing is started. Every set of
    files delivered on its own carries this function word for word
    (tests/test_client_without_posix.py)."""
    root = os.environ.get("SystemRoot") or ""
    if not ntpath.isabs(root) or not ntpath.splitdrive(root)[0]:
        raise OSError("SystemRoot does not name the Windows directory; a system tool is not started")
    return ntpath.join(root, "System32", *parts)


def schtasks(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [windows_system_tool("schtasks.exe"), *arguments], check=check, capture_output=True, text=True,
        encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def install(xml: str) -> None:
    # The running dispatcher holds the old definition; a provider process it started is left
    # to finish (`/End` stops the task's own process only).
    schtasks("/End", "/TN", TASK_NAME, check=False)
    with tempfile.TemporaryDirectory() as directory:
        definition = Path(directory) / "agent-work-task.xml"
        definition.write_text(xml, encoding="utf-16")
        schtasks("/Create", "/F", "/TN", TASK_NAME, "/XML", str(definition))
    schtasks("/Run", "/TN", TASK_NAME)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("install", "show", "remove"))
    parser.add_argument("--python", type=Path, default=windowless_python(sys.executable),
                        help=f"{WINDOWLESS_PYTHON} of the environment the dispatcher runs in")
    parser.add_argument("dispatcher_arguments", nargs="*",
                        help="after `--`: arguments for agent_work_dispatcher.py, for example --poll-seconds 30")
    # Split at the explicit separator before parsing: argparse cannot reliably
    # resume a trailing positional after an optional argument on Python 3.11.
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--" in arguments:
        separator = arguments.index("--")
        args = parser.parse_args(arguments[:separator])
        args.dispatcher_arguments.extend(arguments[separator + 1:])
    else:
        args = parser.parse_args(arguments)
    if args.action == "remove":
        if os.name != "nt":
            raise SystemExit("the task exists only on Windows")
        schtasks("/End", "/TN", TASK_NAME, check=False)
        schtasks("/Delete", "/F", "/TN", TASK_NAME)
        print(f"removed: {TASK_NAME}")
        return
    if args.action == "show":
        user = current_user() if os.name == "nt" else "<DOMAIN\\user>"
        print(task_xml(args.python, DISPATCHER, args.dispatcher_arguments, user))
        return
    if os.name != "nt":
        raise SystemExit("the task can be registered only on Windows; `show` prints its definition anywhere")
    if not args.python.is_file():
        raise SystemExit(f"{args.python} does not exist; pass --python with the path of {WINDOWLESS_PYTHON}")
    install(task_xml(args.python, DISPATCHER, args.dispatcher_arguments, current_user()))
    print(f"registered and started: {TASK_NAME} ({args.python.name}, no console)")


if __name__ == "__main__":
    main()
