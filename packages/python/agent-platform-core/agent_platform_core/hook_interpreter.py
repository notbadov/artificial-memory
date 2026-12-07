"""Which interpreter the AI apps' hooks start the platform's scripts with: one definition for
every adapter (Claude Code, Codex, Cursor, ZCode, Kimi; OpenCode and Antigravity install no
Python hook).

26.10.2026 (work-ff811520): Agent Platform saw no thread of Claude Code or Codex. Their hooks
ran `python3` from PATH, the system interpreter, which has none of the managed client's
packages; the work-session hook imports the agent's identity, which needs `cryptography`, and
the ImportError was swallowed (a hook never stops the person's work). Cursor's and ZCode's
hooks named the client's own interpreter and their threads were seen.

The rule, for every hook the platform writes:
- the command names the absolute path of the interpreter the managed client runs: the
  installer's own `sys.executable` (the client starts every installer with its interpreter),
  or `--python`. Never a name looked up on PATH (`python3`, `python`, `py`): which one that is
  differs per computer, per shell and per app, and on Windows `python3` may be the Store stub;
- the path is not resolved through links: the interpreter of a virtual environment is a link
  whose target does not have the environment's packages;
- when the client's runtime changes (a new release of it has another directory), the next
  synchronization installs the hooks again: the receipts record the interpreter (`hook_python`)
  and the client compares it with its own (sync_release.needs_update,
  sync_skills.follower_connections).

Hook fragments kept as files (adapters/<app>/hooks/*.json) start each command with
PLACEHOLDER; `render_hooks` puts the interpreter in its place. Claude Code and Codex run a hook
command with a POSIX shell (Git Bash on Windows, which the fragments' `$HOME` already assumes),
so the interpreter is one shell word there; a Windows path is written with forward slashes,
which Git Bash and Windows both accept.

The standard library only: every adapter imports this file.
"""

from __future__ import annotations

import copy
import json
import os
import posixpath
import shlex
import sys
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

# What a hook fragment's command starts with instead of an interpreter.
PLACEHOLDER = "@python@"
# Interpreter names a shell looks up on PATH: never the start of a platform hook.
BARE_INTERPRETERS = frozenset({"python", "python3", "py", "pythonw", "python.exe", "python3.exe", "py.exe",
                               "pythonw.exe"})


class HookInterpreterError(SystemExit):
    """An interpreter a hook cannot name, or a fragment that does not start with PLACEHOLDER."""


def is_absolute(value: str) -> bool:
    """Absolute on either kind of computer: a POSIX path or a Windows one with its drive."""
    return PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()


def interpreter(python: str | os.PathLike[str] | None = None) -> str:
    """The interpreter the platform's hooks name: `python` or this process's own, absolute and
    not resolved through links."""
    value = os.path.expanduser(os.fspath(python)) if python is not None else sys.executable
    if not value or not is_absolute(value):
        raise HookInterpreterError(
            "the hooks' interpreter must be an absolute path (the managed client's own): "
            f"{value or 'none'}; an app runs a hook without a promised PATH")
    return value if PureWindowsPath(value).drive else posixpath.normpath(value)


def shell_word(python: str) -> str:
    """The interpreter as one word of the POSIX shell Claude Code and Codex run hooks with."""
    windows = PureWindowsPath(python)
    return shlex.quote(windows.as_posix() if windows.drive else python)


def leading_word(command: str) -> tuple[str, str] | None:
    """The first word of a shell command as the shell reads it, and the rest exactly as written;
    None when it cannot be read."""
    stripped = command.lstrip()
    if not stripped:
        return None
    index, word, quote = 0, [], None
    while index < len(stripped):
        character = stripped[index]
        if quote:
            if character == quote:
                quote = None
            elif character == "\\" and quote == '"' and index + 1 < len(stripped):
                index += 1
                word.append(stripped[index])
            else:
                word.append(character)
        elif character in "'\"":
            quote = character
        elif character.isspace():
            break
        elif character == "\\" and index + 1 < len(stripped):
            index += 1
            word.append(stripped[index])
        else:
            word.append(character)
        index += 1
    if quote:
        return None
    return "".join(word), stripped[index:]


def is_bare(command: str) -> bool:
    """Whether a command starts with an interpreter looked up on PATH."""
    split = leading_word(command)
    if split is None:
        return False
    first = split[0]
    return not is_absolute(first) and PureWindowsPath(first).name.casefold() in BARE_INTERPRETERS


def render(template: str, python: str) -> str:
    """A fragment's command with the interpreter in place of PLACEHOLDER. A command that runs
    no Python stays as it is; one that names an interpreter on PATH is refused."""
    if template.startswith(PLACEHOLDER + " "):
        return shell_word(python) + template[len(PLACEHOLDER):]
    if is_bare(template):
        raise HookInterpreterError(
            f"a platform hook starts Python as {PLACEHOLDER}, never by a name on PATH: {template}")
    return template


def _commands(value: Any, change) -> Any:
    if isinstance(value, dict):
        return {key: change(item) if key == "command" and isinstance(item, str) else _commands(item, change)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_commands(item, change) for item in value]
    return copy.deepcopy(value)


def render_hooks(value: Any, python: str) -> Any:
    """A hook fragment (any JSON shape) with every `command` rendered for this interpreter."""
    return _commands(value, lambda command: render(command, python))


def without_interpreter(value: Any) -> Any:
    """An entry with the interpreter of each command replaced by PLACEHOLDER: an entry the
    platform installed with any interpreter, `python3` of earlier releases included, equals its
    fragment's template here."""

    def change(command: str) -> str:
        split = leading_word(command)
        return command if split is None else PLACEHOLDER + split[1]
    return _commands(value, change)


def same_hook(entry: Any, template: Any) -> bool:
    """Whether a hook entry is the platform's entry of `template`, whatever interpreter it names."""
    return (json.dumps(without_interpreter(entry), sort_keys=True)
            == json.dumps(without_interpreter(template), sort_keys=True))
