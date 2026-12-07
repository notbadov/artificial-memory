"""Where Artificial Memory is active on this computer: in every project, or in the selected ones.

The owner of the computer chooses it (when connecting, and on the computer's card in the web
application); the service keeps the choice and sends it in the desired state as `activation`:
the scope and the projects of the computer. This client never decides it:

- `all_projects` (also when a service sends nothing): the platform is installed into each app's
  own home, as it always was, and every session of the app has it;
- `selected_projects`: the run installs the very same into a private home no app reads
  (`app_homes`, sync_base.py), and then carries it into the folder of each project of the
  computer (the folders sync_project_checkouts.py finds, or the one a person set on the card)
  by the means each app has at project level (sync_activation_folders.py). A session outside
  those folders runs as without Artificial Memory.

When the scope changes the run takes the platform out of where it no longer belongs, once the
new place has it: out of the apps' own homes on the way to the selected projects (the person's
own skills, instructions, hooks and servers stay), out of the folders and the private home on
the way back. What each folder got is reported project by project, in codes, never a path.

What leaves the apps' own homes on the way to the selected projects is what the client's footprint
declares for the scope of every project (sync_footprint.py), taken out by the removers a
disconnect uses: one declaration of what the platform puts where, and one way to take it out.

This file is a part of `sync_client.py`, the entry point. Of the client it imports the base, the
folders of the projects, the footprint and the removal of access; the part that writes the
folders (sync_activation_folders.py) is imported where it is used.
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

from sync_base import antigravity_is_installed, app_homes, person_app_homes
from sync_disconnect import remove_config_access, remove_cursor_hooks
from sync_footprint import retire_from_app_homes
from sync_project_checkouts import default_candidates, local_checkouts, resolve_checkouts

ACTIVATION_SCOPES = ("all_projects", "selected_projects")
DEFAULT_ACTIVATION_SCOPE = "all_projects"
# The apps that can have the platform in a project folder (Claude Desktop has no folders).
PROJECT_APPS = ("claude", "codex", "cursor", "opencode", "kimi", "antigravity", "kiro", "deepseek")
MAX_ACTIVATION_PROJECTS = 100
PROJECT_ID = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?")
# The client's records that describe what is in the apps' own homes: they go with it.
PERSON_HOME_RECORDS = ("managed-mcp-state.json", "managed-mcp-mirror.json", "kimi-app-agent-channels.json",
                       "mirrored-apps.json")


def desired_activation(desired: dict) -> dict:
    """The scope and the projects the service sent; every project of a service that sends none."""
    value = desired.get("activation")
    if not isinstance(value, dict) or value.get("scope") not in ACTIVATION_SCOPES:
        return {"scope": DEFAULT_ACTIVATION_SCOPE, "projects": [], "sent": False}
    projects = []
    for item in value.get("projects") or []:
        if (isinstance(item, dict) and isinstance(item.get("projectId"), str)
                and PROJECT_ID.fullmatch(item["projectId"])
                and isinstance(item.get("repositoryUrls", []), list)
                and (item.get("localPath") is None or isinstance(item.get("localPath"), str))):
            projects.append(item)
    return {"scope": value["scope"], "projects": projects[:MAX_ACTIVATION_PROJECTS], "sent": True}


def _tool():
    import sync_activation_folders
    return sync_activation_folders


def enter_activation_scope(args: argparse.Namespace, desired: dict, home: Path | None = None) -> dict:
    """At the start of a run: which scope it brings the computer to, and which it was in.

    In the scope of selected projects every installer of the run is pointed at the private home
    (`args.activation_home`); the directories of the apps that are on this computer are made
    there, so that each installer finds its app as it would in the person's home."""
    home = home or Path.home()
    tool = _tool()
    activation = desired_activation(desired)
    state = tool.read_state(home)
    previous = state.get("scope", DEFAULT_ACTIVATION_SCOPE)
    if state.get("leaving") and activation["scope"] == "selected_projects":
        # A run on the way back to every project may have installed into the apps' own homes
        # already: going to the selected projects again takes the platform out of them again.
        previous = DEFAULT_ACTIVATION_SCOPE
    args.activation = {**activation, "previous": previous}
    args.activation_home = None
    if activation["scope"] == "selected_projects":
        staged = tool.staging_home(home)
        args.activation_home = staged
        person = person_app_homes(args, home)
        homes = app_homes(args)
        for own, private in ((person.opencode_root, homes.opencode_root), (person.kimi_home, homes.kimi_home),
                             (person.cursor_root, homes.cursor_root), (person.zcode_root, homes.zcode_root)):
            if own.is_dir():
                private.mkdir(parents=True, exist_ok=True)
        if antigravity_is_installed(home):
            # Antigravity's customization root in the private home: its plugin is made there.
            homes.antigravity_root.mkdir(parents=True, exist_ok=True)
        homes.client_state.mkdir(parents=True, exist_ok=True)
        if previous != "selected_projects":
            tool.set_aside_organization_records(home)
    elif previous == "selected_projects" and not state.get("leaving"):
        # The records of the organization's skills describe the private home, which goes at the
        # end of this run: the install into the apps' own homes starts records of its own. Once:
        # a run that ends before the private home goes leaves the next one the records it made.
        tool.forget_private_organization_records(home)
        tool.write_state(home, "selected_projects", leaving=True)
    return args.activation


def activation_changes(args: argparse.Namespace) -> bool:
    """Whether this run moves the computer to another scope: the release is then installed into
    the new place whatever the update policy says, as at a first installation."""
    activation = getattr(args, "activation", None) or {}
    return activation.get("scope", DEFAULT_ACTIVATION_SCOPE) != activation.get("previous", DEFAULT_ACTIVATION_SCOPE)


def project_apps(args: argparse.Namespace, chosen: list[str]) -> list[str]:
    """The apps a folder gets: the chosen ones that have a project level of their own."""
    return [app for app in PROJECT_APPS if app in chosen and app not in getattr(args, "inactive_folder_apps", ())]


def apply_activation(args: argparse.Namespace, desired: dict, chosen: list[str], *, home: Path | None = None,
                     candidates=None) -> dict:
    """After everything of the run is installed: the platform in the selected folders only, or
    in the apps' own homes only. Returns the report for the service (codes, never a path)."""
    home = home or Path.home()
    tool = _tool()
    activation = getattr(args, "activation", None) or {**desired_activation(desired), "previous": DEFAULT_ACTIVATION_SCOPE}
    scope = activation["scope"]
    person = person_app_homes(args, home)
    if scope != "selected_projects":
        # Every project: the folders give back what they were given, and the private home and the
        # record of the scope go. A computer that was never in the selected scope has none of it.
        if tool.activation_root(home).exists():
            tool.clear_selected(home)
            shutil.rmtree(tool.activation_root(home), ignore_errors=True)
        return {"scope": scope, "projects": []}
    look = candidates or default_candidates(home, person.codex_root / "config.toml", person.claude_config)
    entries, checkouts = resolve_checkouts(activation["projects"], local=local_checkouts(args.project_mappings),
                                           candidates=look)
    applied = {item["projectId"]: item for item in tool.apply_selected(entries, project_apps(args, desired.get("appAgentProviders", chosen)), home=home,
                                                                         person=_person(args, home))}
    if activation["previous"] != "selected_projects":
        # The selected folders have it now: out of the apps' own homes with it.
        keep = tuple(app for app in getattr(args, "configured_app_channels", ())
                     if app in {"kiro-crew", "claude-desktop", "zcode"} and desired.get("projectScopedAppGrants") is True)
        retire_person_homes(args, home, keep_apps=keep)
    tool.write_state(home, scope)
    projects = []
    for checkout in checkouts:
        result = applied.get(checkout["projectId"], {})
        projects.append({"projectId": checkout["projectId"], "folder": checkout["status"],
                         "status": result.get("status"), "apps": result.get("apps", {})})
    return {"scope": scope, "projects": projects}


def retire_person_homes(args: argparse.Namespace, home: Path, *, keep_apps: tuple[str, ...] = ()) -> dict:
    """Take the platform out of the apps' own homes: the entries of its servers and channels
    (sync_disconnect.py), Cursor's hooks, then every place the footprint declares for the scope of
    every project (sync_footprint.py), and the client's records of what it had written there.
    What the person made stays."""
    report = {"configs": remove_config_access(args, home, keep_apps=keep_apps)}
    person = person_app_homes(args, home)
    if person.cursor_root.is_dir():
        try:
            remove_cursor_hooks(person.cursor_root)
        except (OSError, ValueError):
            report.setdefault("left", []).append("cursor-hooks")
    report["files"] = retire_from_app_homes(args, home)
    for name in PERSON_HOME_RECORDS:
        (person.client_state / name).unlink(missing_ok=True)
    return report


def _person(args: argparse.Namespace, home: Path):
    """The apps' own homes as the activation part names them, from the arguments of the run."""
    person = person_app_homes(args, home)
    return _tool().person_homes(home, claude_root=person.claude_root, claude_config=person.claude_config,
                                codex_root=person.codex_root)


def clear_activation(home: Path | None = None) -> list[str]:
    """Ending the connection: the folders lose what they were given and the private home goes."""
    return _tool().clear_selected(home or Path.home())
