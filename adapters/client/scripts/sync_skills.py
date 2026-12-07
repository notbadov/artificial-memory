"""Skills on this computer beyond the ones a release installs into Codex and Claude Code.

The organization's skills and the owner's own are fetched from the service and installed by
the release's tool on every sync, because they change without a release. A skill the owner
asked for in the web application is handed over from the app's own folder. Kimi Code and
OpenCode follow the computer's release through their adapters: the platform's part of them and
the same skills are brought to them here, and each says what it has.

This file is a part of `sync_client.py`, the entry point. Of the client it imports the base,
the consents and the app agents (where Kimi's channels are kept).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from sync_app_agents import ANTIGRAVITY_PLUGIN, KIMI_APP_AGENT_CHANNELS, KIMI_CHANNELS_FILE
from sync_disconnect import remove_cursor_hooks
from sync_base import (_read_local_json, _write_json_atomic, antigravity_is_installed, app_chosen, app_homes,
                       installer_accepts, person_app_homes, release_transport, required_client_token)
from sync_consents import skills_the_owner_agreed_to
from sync_messages import text

DEFAULT_SKILL_DELIVERY = {"version": 1, "audiences": ["everyone"], "disabled": []}


def skill_delivery(desired: dict) -> dict:
    """Which platform skills this organization's computers receive; installers validate it.

    An older service sends none: then no platform skill is treated as switched off.
    """

    value = desired.get("skillDelivery")
    if isinstance(value, dict) and set(value) == set(DEFAULT_SKILL_DELIVERY):
        return value
    return dict(DEFAULT_SKILL_DELIVERY)


# One path segment, as the service names skills: no separators, no dots at the start.
ORGANIZATION_SKILL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")


def _safe_relative(path: str) -> Path:
    candidate = Path(path)
    if candidate.is_absolute() or not candidate.parts or ".." in candidate.parts or path.startswith(("/", "\\")):
        raise RuntimeError(f"organization skill file path is not allowed: {path}")
    return candidate


# A skill is up to 8 MiB; base64 and JSON escaping add to it. Under the general limit of a
# response (256 KiB) no larger skill would arrive.
SKILL_TRANSFER_BYTES = 17 * 1024 * 1024


def fetch_organization_skills(args: argparse.Namespace, client_id: str, delivered: list[dict], staging: Path) -> None:
    """Download each delivered skill (the organization's or the owner's) into staging/<id>; the installer checks digests."""

    staging_root = staging.resolve()
    for item in delivered:
        # The skill id comes from the service and is joined to the staging path. An absolute id
        # replaces the path it is joined to, so unchecked it would let a compromised or
        # impersonated service write any file the user can write.
        skill_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(skill_id, str) or not ORGANIZATION_SKILL_ID.fullmatch(skill_id):
            raise RuntimeError("organization skill id is not allowed")
        response = release_transport().request_json(args.control_plane_url, "/v1/client-session/organization-skill", {
            "clientId": client_id, "clientToken": required_client_token(args),
            "skillId": skill_id, "version": item["version"],
        }, limit=SKILL_TRANSFER_BYTES)
        skill = response.get("skill") if isinstance(response, dict) else None
        files = skill.get("files") if isinstance(skill, dict) else None
        if not isinstance(files, list):
            continue
        root = staging / skill_id
        for entry in files:
            target = root / _safe_relative(str(entry.get("path", "")))
            if not target.resolve().is_relative_to(staging_root / skill_id):
                raise RuntimeError("organization skill file path is not allowed")
            target.parent.mkdir(parents=True, exist_ok=True)
            content = entry.get("content", "")
            data = base64.b64decode(content) if entry.get("encoding") == "base64" else str(content).encode("utf-8")
            target.write_bytes(data)


def run_local_skills(platform_root: Path, arguments: list[str]) -> dict | None:
    """Organization skills and the skill inventory, from the release's own tool (None if absent)."""

    tool = platform_root / "tools" / "local_skills.py"
    if not tool.is_file():
        return None
    completed = subprocess.run([sys.executable, str(tool), *arguments], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return json.loads(completed.stdout)


def hand_over_skills(platform_root: Path, args: argparse.Namespace, desired: dict, client_id: str) -> None:
    """Send the skills the owner asked this computer for in the web application.

    Only a skill named in the desired state is read, and only from the app's own skills
    directory. A failure leaves the request waiting for the next sync.
    """

    requests = desired.get("skillImports")
    for item in requests if isinstance(requests, list) else []:
        provider, skill_id, request_id = item.get("provider"), item.get("skillId"), item.get("requestId")
        if provider not in {"codex", "claude"} or not isinstance(skill_id, str) or not isinstance(request_id, str):
            continue
        # A skill of the person's own is in the app's own home, in either scope.
        person = person_app_homes(args)
        root = person.codex_root if provider == "codex" else person.claude_root
        plugin_id = item.get("pluginId")
        try:
            exported = run_local_skills(platform_root, [
                "export", "--skills-root", str(root / "skills"), "--skill-id", skill_id,
                # From one of the app's plugins: the owner asked for a personal copy of its skill.
                *(["--provider", provider, "--plugin-id", plugin_id] if isinstance(plugin_id, str) else []),
            ])
            if exported is None:
                return
            response = release_transport().request_json(args.control_plane_url, "/v1/client-session/skill-import", {
                "clientId": client_id, "clientToken": required_client_token(args), "requestId": request_id,
                "files": exported.get("files"), "error": exported.get("error"),
                **({"pluginVersion": exported["pluginVersion"]} if exported.get("pluginVersion") else {}),
            })
        except (subprocess.CalledProcessError, ValueError, OSError):
            continue
        # The skill now belongs to the owner at the service: install it in this same sync, so the
        # folder is adopted at once instead of staying "only on this computer" until the next one.
        accepted = response.get("import", {}).get("skill") if isinstance(response.get("import"), dict) else None
        delivered = desired.get("organizationSkills")
        if isinstance(accepted, dict) and isinstance(delivered, list) and all(item.get("id") != accepted.get("id") for item in delivered):
            delivered.append(accepted)


# Apps that follow the computer's release through their adapter: Kimi Code, OpenCode, Cursor,
# Antigravity and ZCode.
FOLLOWER_APPS = ("kimi", "opencode", "cursor", "antigravity", "zcode")


def antigravity_root(homes=None) -> Path | None:
    """Antigravity's customization root (~/.gemini/config) when Antigravity is on this computer,
    in the homes of this run: the private one exists only for a computer that has the app."""
    homes = homes or app_homes()
    root = homes.antigravity_root
    if homes.staged:
        return root if root.is_dir() else None
    return root if antigravity_is_installed(root.parent.parent) else None


def antigravity_skills_root(homes=None) -> Path | None:
    """The skills of the platform's plugin in Antigravity, once its adapter installed it."""
    root = antigravity_root(homes)
    plugin = root / ANTIGRAVITY_PLUGIN if root is not None else None
    return plugin / "skills" if plugin is not None and (plugin / "plugin.json").is_file() else None


def zcode_root(homes=None) -> Path | None:
    """ZCode's user configuration root (~/.zcode on every system) when ZCode is on this
    computer, in the homes of this run."""
    root = (homes or app_homes()).zcode_root
    return root if root.is_dir() else None


def zcode_skills_root(homes=None) -> Path | None:
    """The skills of the platform in ZCode (~/.zcode/skills), once its adapter ran: they go
    with a receipt next to them, whoever filled it."""
    root = zcode_root(homes)
    return root / "skills" if root is not None and (root / "agent-platform-skills.json").is_file() else None


def cursor_root(homes=None) -> Path | None:
    """Cursor's directory when Cursor is on this computer (~/.cursor on every system), in the
    homes of this run."""
    root = (homes or app_homes()).cursor_root
    return root if root.is_dir() else None
EMPTY_SKILLS_DIGEST = hashlib.sha256(b"[]").hexdigest()


def follower_app_reports(platform_root: Path, apps: list[str], homes=None) -> list[dict]:
    """A receipt for each chosen app that follows the release, before its installer runs.

    Kimi Code and OpenCode send a receipt like Codex and Claude Code do: without one a computer
    with only one of them chosen could not synchronize at all, and with all four chosen a
    release could never be confirmed on it. A chosen app that is not on the computer is
    reported as failed with that reason; apply_mirrored_platform fills in the rest.
    """

    present = {provider for provider, _ in mirrored_skill_roots(platform_root, homes)}
    if kimi_desktop_homes(platform_root, homes):
        present.add("kimi")
    if cursor_root(homes) is not None:
        present.add("cursor")
    if antigravity_root(homes) is not None:
        present.add("antigravity")
    if zcode_root(homes) is not None:
        present.add("zcode")
    return [{
        "provider": provider, "releaseId": None, "agentPlatformSha": None, "skillCount": 0,
        "skillsDigest": EMPTY_SKILLS_DIGEST, "restartRequired": False, "durationMs": None,
        "status": "current" if provider in present else "failed",
        "error": None if provider in present else text("app_not_on_computer"),
    } for provider in apps if provider in FOLLOWER_APPS]


def follower_apps_need_update(desired: dict, apps: list[str], state_path: Path | None = None, homes=None) -> bool:
    """Whether a chosen follower app is not at the desired release and skill delivery yet."""

    wanted = {"releaseId": desired.get("release", {}).get("releaseId"), "skillDelivery": skill_delivery(desired)}
    state = _read_local_json(state_path or mirrored_platform_state(homes))
    return any(state.get(provider) != wanted for provider in apps if provider in FOLLOWER_APPS)


def _report_of(reports: list[dict], provider: str) -> dict:
    """The app's own receipt when it has one; otherwise the computer's first receipt."""

    return next((item for item in reports if item.get("provider") == provider), reports[0])


def _confirm_follower(report: dict, desired: dict, skills_root: Path | None, *, updated: bool) -> None:
    """The app is at the desired release: record it and what the platform installed there
    (Cursor gets no skills of its own yet: `skills_root` None)."""

    release = desired.get("release", {})
    receipt = _read_local_json(skills_root.parent / "agent-platform-skills.json") if skills_root is not None else {}
    managed = receipt.get("managed_skill_digests") if isinstance(receipt.get("managed_skill_digests"), dict) else {}
    names = sorted(name for name in managed if isinstance(name, str))
    report.update({
        "releaseId": release.get("releaseId"), "agentPlatformSha": release.get("agentPlatformSha"),
        "skillCount": len(names),
        "skillsDigest": hashlib.sha256(json.dumps(names, separators=(",", ":")).encode("utf-8")).hexdigest(),
        "skillConflicts": sorted(item for item in receipt.get("skill_conflicts") or [] if isinstance(item, str)),
    })
    if report.get("status") != "failed":
        report["status"] = "updated" if updated else "current"


def mirrored_skill_roots(platform_root: Path, homes=None) -> list[tuple[str, Path]]:
    """Skills directories of Kimi Code and OpenCode on this computer, when those apps are here.

    A release has no installer of its own for them as it has for Codex and Claude Code, but the
    organization's and the owner's skills belong in them too. In the scope of selected projects
    they are the directories of the private home, made there for the apps this computer has.
    """

    homes = homes or app_homes()
    if homes.staged:
        return [(provider, root / "skills") for provider, root in (("kimi", homes.kimi_home), ("opencode", homes.opencode_root))
                if root.is_dir()]
    roots: list[tuple[str, Path]] = []
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("agent_platform_kimi_install", platform_root / "adapters" / "kimi" / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        home = module.default_kimi_homes(False)[0]
        if home.is_dir():
            roots.append(("kimi", home / "skills"))
    except Exception:  # an absent or older adapter: Kimi simply gets nothing here
        pass
    opencode = homes.opencode_root
    if opencode.is_dir():
        roots.append(("opencode", opencode / "skills"))
    return roots


def apply_local_skills(
    platform_root: Path,
    args: argparse.Namespace,
    desired: dict,
    projects: list[dict],
    temporary: Path,
    reports: list[dict],
    client_id: str,
) -> None:
    """On every sync: bring the organization's skills to the desired state and list what each app has.

    Not only with a release update: organization skills change without a release, and one
    created in the web application must not wait for the next release to reach a computer.
    """

    hand_over_skills(platform_root, args, desired, client_id)
    organization_skills = desired.get("organizationSkills")
    staging = temporary / "organization-skills"
    fetch_error = None
    if isinstance(organization_skills, list):
        try:
            fetch_organization_skills(args, client_id, organization_skills, staging)
        except Exception as error:  # the installer reports each missing skill as not fetched
            fetch_error = str(error)[:300]
        # A skill with programs in it is installed only after the owner of this computer agreed.
        homes = app_homes(args)
        receipts = Path.home() / ".agent-platform" / "organization-skills"
        legacy_installs = tuple((home / "skills", receipts / f"{provider}.json")
                                for provider, home in (("codex", homes.codex_root), ("claude", homes.claude_root))
                                if any(report["provider"] == provider for report in reports))
        organization_skills = skills_the_owner_agreed_to(organization_skills, staging, legacy_installs=legacy_installs)
        (temporary / "organization-skills.json").write_text(json.dumps(organization_skills), encoding="utf-8")
        (temporary / "organization-projects.json").write_text(json.dumps(
            [{"projectId": item["projectId"], "projectRoot": str(item["projectRoot"])} for item in projects]), encoding="utf-8")
    homes = app_homes(args)
    person = person_app_homes(args)
    for report in reports:
        provider = report["provider"]
        root = homes.codex_root if provider == "codex" else homes.claude_root
        skills_root = root / "skills"
        if isinstance(organization_skills, list):
            try:
                summary = run_local_skills(platform_root, [
                    "install-organization", "--provider", provider, "--skills-root", str(skills_root),
                    "--staging", str(staging), "--delivered", str(temporary / "organization-skills.json"),
                    "--projects", str(temporary / "organization-projects.json"),
                ])
            except (subprocess.CalledProcessError, ValueError) as error:
                summary = {"conflicts": [], "failed": [{"id": "all", "reason": str(error)[:200]}], "installed": []}
            if summary is not None:
                report["skillConflicts"] = sorted(set(report.get("skillConflicts") or []) | set(summary["conflicts"]))
                failed = [f"{item['id']} ({item['reason']})" for item in summary["failed"]]
                if failed or fetch_error:
                    report["status"] = "failed"
                    report["error"] = ("organization skills: " + ", ".join(failed or [fetch_error]))[:1000]
                elif summary.get("installed") and report.get("status") == "current":
                    report["status"] = "updated"
        # Names only, never content: what this app really has, for the web application. In the
        # scope of selected projects the platform's skills and hooks are in the private home and
        # the person's own in the app's own home: the app has both.
        places = [root] if not homes.staged else [root, person.codex_root if provider == "codex" else person.claude_root]
        inventories, hook_inventories = [], []
        for place in places:
            try:
                inventories.append(run_local_skills(platform_root, [
                    "inventory", "--provider", provider, "--skills-root", str(place / "skills"),
                    "--platform-receipt", str(root / "agent-platform-install.json"),
                ]))
            except (subprocess.CalledProcessError, ValueError):
                inventories.append(None)
            try:
                # Hooks and mods of this app: events and owners only (a release without the command fails here).
                hook_inventories.append(run_local_skills(platform_root, [
                    "hooks", "--provider", provider, "--skills-root", str(place / "skills"),
                    "--platform-receipt", str(root / "agent-platform-install.json"),
                ]))
            except (subprocess.CalledProcessError, ValueError):
                hook_inventories.append(None)
        inventory = merged_inventories(inventories)
        if inventory is not None:
            report["skillInventory"] = inventory
        hooks = merged_inventories(hook_inventories)
        if hooks is not None:
            report["hookInventory"] = hooks
        else:
            report.pop("hookInventory", None)


def merged_inventories(inventories: list[dict | None]) -> dict | None:
    """Inventories of one app read in two homes, as one: each list once per name, in order.
    None when the first (the home the platform was installed into) could not be read."""
    if not inventories or inventories[0] is None:
        return None
    merged = json.loads(json.dumps(inventories[0]))
    for other in inventories[1:]:
        if not isinstance(other, dict):
            continue
        for key, value in other.items():
            if isinstance(value, list) and isinstance(merged.get(key), list):
                known = {json.dumps(item, sort_keys=True) for item in merged[key]}
                merged[key].extend(item for item in value if json.dumps(item, sort_keys=True) not in known)
            elif isinstance(value, bool) and isinstance(merged.get(key), bool):
                merged[key] = merged[key] or value  # hooks switched off in either home are off
            elif key not in merged:
                merged[key] = value
    return merged


MIRRORED_PLATFORM_STATE = Path.home() / ".agent-platform/client/mirrored-apps.json"
# In that record, next to the apps: app -> the digest of the connections its adapter last
# installed (follower_connections). Not inside the record of an app: a client of an earlier
# release compares that record as a whole with the release and the skill delivery, and would
# start the adapter again for every word it does not know. It passes over a name that is no app.
MIRRORED_CONNECTIONS = "connections"
# The servers the service assigns to Kimi, written by the installer of managed servers for
# Kimi's adapter to install.
KIMI_MANAGED_MIRROR = Path.home() / ".agent-platform/client/managed-mcp-mirror.json"


def mirrored_platform_state(homes=None) -> Path:
    """The record of the apps that follow the release, for the homes of this run."""
    homes = homes or app_homes()
    return homes.client_state / "mirrored-apps.json" if homes.staged else MIRRORED_PLATFORM_STATE


def kimi_channels_file(homes=None) -> Path:
    """The channels of Kimi's own agent the client writes for Kimi's adapter (sync_app_agents.py)."""
    homes = homes or app_homes()
    return homes.client_state / KIMI_CHANNELS_FILE if homes.staged else KIMI_APP_AGENT_CHANNELS


def kimi_managed_mirror(homes=None) -> Path:
    """The servers the service assigns to Kimi, as the installer of managed servers wrote them."""
    homes = homes or app_homes()
    return homes.client_state / "managed-mcp-mirror.json" if homes.staged else KIMI_MANAGED_MIRROR


def kimi_adapter_options(platform_root: Path, args: argparse.Namespace, homes, kimi_home: Path, *,
                         desktop: bool) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None]]]:
    """The options Kimi's adapter is started with for one home: (required, offered).

    The command-line home with --no-desktop, so that run never writes into the desktop app;
    a home of Kimi Desktop on its own, and only while the desktop app is closed
    (apply_kimi_desktop)."""

    required = [("--platform-root", str(platform_root))]
    required += [("--kimi-home", str(kimi_home))] if desktop else [("--no-desktop", None), ("--kimi-home", str(kimi_home))]
    offered = [("--app-agent-channels", str(kimi_channels_file(homes))),
               ("--managed-mcp-mirror", str(kimi_managed_mirror(homes)))]
    if memory_is_a_channel(args):
        # No owner's token is anywhere on this computer. Without the word the adapter
        # looks for one in the configs of Codex and Claude Code whenever Kimi has no
        # channel of its own (a new connection, an app that was not chosen, an agent
        # the owner paused) and stops there.
        offered.append(("--skip-memory", None))
    return required, offered


def mirrored_platform_commands(platform_root: Path, args: argparse.Namespace, delivery_path: Path,
                               release: dict | None = None) -> list[tuple[str, list[str]]]:
    """The platform installers of Kimi Code and OpenCode for the apps present on this computer.

    Kimi's command-line home only: its desktop app overwrites its embedded runtime while it
    runs, so that one stays with its own bootstrap. OpenCode's connections are the client's
    job (app agent channels), so its installer leaves them and local models alone.
    """

    commands: list[tuple[str, list[str]]] = []
    homes = app_homes(args)
    for provider, skills_root in mirrored_skill_roots(platform_root, homes):
        installer = platform_root / "adapters" / provider / "install.py"
        if not installer.is_file():
            continue
        # Without these the adapter would install somewhere else or write what is not its to
        # write (the desktop app of Kimi, OpenCode's connections and local models). A release
        # whose adapter does not know one of them has no adapter this client can start.
        if provider == "kimi":
            required, offered = kimi_adapter_options(platform_root, args, homes, skills_root.parent, desktop=False)
        else:
            required = [("--platform-root", str(platform_root)), ("--config-root", str(skills_root.parent)),
                        ("--skip-memory", None), ("--skip-ollama", None)]
            offered = []
        offered += [("--codex-config", str(homes.codex_root / "config.toml")), ("--claude-config", str(homes.claude_config)),
                    ("--skill-delivery-manifest", str(delivery_path))]
        if not all(installer_accepts(installer, option) for option, _ in required):
            continue
        command = [sys.executable, str(installer)]
        for option, value in (*required, *(item for item in offered if installer_accepts(installer, item[0]))):
            command += [option] if value is None else [option, value]
        commands.append((provider, command))
    cursor = cursor_root(homes)
    installer = platform_root / "adapters" / "cursor" / "install.py"
    if cursor is not None and installer.is_file() and installer_accepts(installer, "--cursor-root"):
        # Cursor's hooks start the work-session script with this client's interpreter, which
        # has the dependencies of the agent's identity.
        command = [sys.executable, str(installer), "--platform-root", str(platform_root), "--cursor-root", str(cursor),
                   "--python", sys.executable]
        release = release or {}
        for option, key in (("--release-id", "releaseId"), ("--agent-platform-sha", "agentPlatformSha")):
            if isinstance(release.get(key), str):
                command += [option, release[key]]
        commands.append(("cursor", command))
    gemini = antigravity_root(homes)
    installer = platform_root / "adapters" / "antigravity" / "install.py"
    if gemini is not None and installer.is_file() and installer_accepts(installer, "--config-root"):
        command = [sys.executable, str(installer), "--platform-root", str(platform_root), "--config-root", str(gemini),
                   "--skill-delivery-manifest", str(delivery_path)]
        if installer_accepts(installer, "--python"):
            command.extend(["--python", sys.executable])
        release = release or {}
        for option, key in (("--release-id", "releaseId"), ("--agent-platform-sha", "agentPlatformSha")):
            if isinstance(release.get(key), str):
                command += [option, release[key]]
        commands.append(("antigravity", command))
    zcode = zcode_root(homes)
    installer = platform_root / "adapters" / "zcode" / "install.py"
    if zcode is not None and installer.is_file() and installer_accepts(installer, "--zcode-root"):
        # ZCode's hooks start the work-session script with this client's interpreter, which
        # has the dependencies of the agent's identity.
        command = [sys.executable, str(installer), "--platform-root", str(platform_root), "--zcode-root", str(zcode),
                   "--python", sys.executable, "--skill-delivery-manifest", str(delivery_path)]
        release = release or {}
        for option, key in (("--release-id", "releaseId"), ("--agent-platform-sha", "agentPlatformSha")):
            if isinstance(release.get(key), str):
                command += [option, release[key]]
        commands.append(("zcode", command))
    return commands


# In the record of the apps that follow the release: each runtime home of Kimi Desktop -> what
# its adapter last installed there, and the digest of the connections it installed. No app has
# this name: a client of an earlier release passes over it.
KIMI_DESKTOP_STATE = "kimi-desktop"


def kimi_adapter(platform_root: Path):
    """The release's adapter of Kimi as a module, or None when it cannot be loaded."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("agent_platform_kimi_install", platform_root / "adapters" / "kimi" / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:  # an absent or broken adapter: Kimi gets nothing from it
        return None


def kimi_desktop_homes(platform_root: Path, homes=None) -> list[Path]:
    """The runtime homes of Kimi Desktop on this computer, found the way its adapter finds them.

    None in the scope of selected projects: Kimi Desktop has no project folders. None either
    with an adapter that cannot read what Kimi Desktop has of the plugin (desktop_plugin_state):
    then nothing here could tell an installed plugin from a lost one."""
    homes = homes or app_homes()
    module = kimi_adapter(platform_root)
    needed = ("discover_desktop_homes", "default_desktop_data_roots", "desktop_plugin_state", "kimi_desktop_is_running")
    if homes.staged or module is None or not all(hasattr(module, name) for name in needed):
        return []
    try:
        return list(module.discover_desktop_homes(module.default_desktop_data_roots()))
    except OSError:
        return []


def kimi_plugin_problem(state: dict) -> str:
    """The first thing wrong with Kimi Desktop's plugin, as a person reads it."""
    # In the order a person would fix it; each message asked for by its own key (sync_messages.py).
    if not state.get("registered"):
        return text("kimi_plugin_unregistered")
    if not state.get("enabled"):
        return text("kimi_plugin_disabled")
    if not state.get("onDisk") or not state.get("registeredRootMatches"):
        return text("kimi_plugin_files_missing")
    return text("kimi_plugin_files_changed")


def kimi_desktop_command(platform_root: Path, args: argparse.Namespace, homes, delivery_path: Path,
                         kimi_home: Path) -> list[str] | None:
    """The adapter's command for one runtime home of Kimi Desktop; None for an adapter that does
    not know an option it must have, or cannot check the plugin it installs."""
    installer = platform_root / "adapters" / "kimi" / "install.py"
    if not installer.is_file() or not installer_accepts(installer, "--check-desktop-plugin"):
        return None
    required, offered = kimi_adapter_options(platform_root, args, homes, kimi_home, desktop=True)
    offered += [("--codex-config", str(homes.codex_root / "config.toml")), ("--claude-config", str(homes.claude_config)),
                ("--skill-delivery-manifest", str(delivery_path))]
    if not all(installer_accepts(installer, option) for option, _ in required):
        return None
    command = [sys.executable, str(installer)]
    for option, value in (*required, *(item for item in offered if installer_accepts(installer, item[0]))):
        command += [option] if value is None else [option, value]
    return command


def apply_kimi_desktop(platform_root: Path, args: argparse.Namespace, desired: dict, wanted: dict, state: dict,
                       report: dict | None, delivery_path: Path) -> tuple[bool, bool]:
    """Keep the platform's plugin in Kimi Desktop, as it is on disk and not as it was recorded.

    24.10.2026: Kimi Desktop rebuilt its runtime home; plugins/installed.json kept the
    platform's plugin as enabled while plugins/managed/agent-platform was gone, Kimi loaded
    none of its tools, and every synchronization said the app was current: the desktop app was
    left to its own bootstrap, and the record of what was installed was all that was compared.
    Now the adapter runs for a home when the release, the skill delivery or the connections
    changed, and also whenever the plugin in that home is not the one it built
    (desktop_plugin_state). Kimi Desktop rewrites its runtime while it runs, so nothing is
    written while it is open: a plugin that is not in place is then reported on Kimi's receipt
    and put back by the first synchronization after Kimi is closed.

    Returns (handled, changed): whether a home of Kimi Desktop was looked at, and whether the
    record changed."""

    homes = app_homes(args)
    if report is None or not app_chosen(desired, "kimi"):
        return False, False
    desktop_homes = kimi_desktop_homes(platform_root, homes)
    if not desktop_homes:
        return False, False
    module = kimi_adapter(platform_root)
    recorded = state.get(KIMI_DESKTOP_STATE)
    recorded = dict(recorded) if isinstance(recorded, dict) else {}
    connections = follower_connections("kimi", homes)
    changed = updated = False
    for kimi_home in desktop_homes:
        key = str(kimi_home)
        plugin = module.desktop_plugin_state(kimi_home)
        before = recorded.get(key) if isinstance(recorded.get(key), dict) else {}
        if plugin["intact"] and before == {**wanted, "connections": connections}:
            continue
        if module.kimi_desktop_is_running():
            if not plugin["intact"]:
                report["status"] = "failed"
                report["error"] = text("kimi_desktop_plugin_missing", problem=kimi_plugin_problem(plugin))[:1000]
            # An outdated plugin that is in place waits for Kimi to close; the record stays, so it is tried again.
            continue
        command = kimi_desktop_command(platform_root, args, homes, delivery_path, kimi_home)
        if command is None:
            if not plugin["intact"]:
                report["status"] = "failed"
                report["error"] = text("app_without_installer")
            continue
        reason = None
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
        except subprocess.CalledProcessError as error:
            reason = ((error.stderr or error.stdout or "").strip().splitlines()[-1:] or ["installer failed"])[0]
        after = module.desktop_plugin_state(kimi_home)
        if reason is None and not after["intact"]:
            reason = "kimi_desktop_plugin_not_in_place"
        if reason is not None:
            report["status"] = "failed"
            report["error"] = text("kimi_desktop_plugin_not_restored", problem=kimi_plugin_problem(after if not after["intact"] else plugin),
                                   reason=reason)[:1000]
            continue
        recorded[key] = {**wanted, "connections": connections}
        changed = updated = True
    if changed:
        state[KIMI_DESKTOP_STATE] = recorded
    if updated and report.get("status") == "current":
        report["status"] = "updated"
    return True, changed


def uninstall_antigravity(platform_root: Path, config_root: Path) -> bool:
    """Take the platform's plugin out of Antigravity by the release's adapter; a folder of that
    name that is not the platform's stays. True when the plugin went."""
    installer = platform_root / "adapters" / "antigravity" / "install.py"
    if not installer.is_file():
        return False
    completed = subprocess.run([sys.executable, str(installer), "--uninstall", "--config-root", str(config_root)],
                               check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return completed.returncode == 0 and '"removed": true' in completed.stdout


def uninstall_zcode(platform_root: Path, zcode_root: Path) -> bool:
    """Take the platform's skills, rules and hooks out of ZCode by the release's adapter;
    a config.json the adapter does not understand stays. True when anything went."""
    installer = platform_root / "adapters" / "zcode" / "install.py"
    if not installer.is_file():
        return False
    completed = subprocess.run([sys.executable, str(installer), "--uninstall", "--zcode-root", str(zcode_root)],
                               check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return completed.returncode == 0 and '"ok": true' in completed.stdout


def memory_is_a_channel(args: argparse.Namespace) -> bool:
    """Whether the apps of this computer reach Agent Memory as agents of their own, through the
    local bridge. Then the owner's token is fetched for no app and written into no config."""

    return "agentMemory" in getattr(args, "app_agent_services", ())


def follower_connections(provider: str, homes=None) -> str | None:
    """A digest of the files an app's adapter writes the app's connections from; None for an
    app whose connections the client writes itself.

    Kimi's config is its adapter's: the channels of Kimi's own agent and the servers the
    service assigns reach it only when the adapter runs, from two files the client keeps. So
    the adapter runs again when either file is not what it last read, not only with a release:
    an app chosen after the release was installed would otherwise wait for the next one."""

    if provider in ("cursor", "zcode", "antigravity"):
        # These hooks name this client's interpreter: a new one installs them again.
        return hashlib.sha256(b"python\0" + sys.executable.encode("utf-8")).hexdigest()
    if provider != "kimi":
        return None
    digest = hashlib.sha256()
    for path in (kimi_channels_file(homes), kimi_managed_mirror(homes)):
        try:
            digest.update(b"file\0" + hashlib.sha256(path.read_bytes()).digest())
        except OSError:
            digest.update(b"absent\0")
    return digest.hexdigest()


def apply_mirrored_platform(platform_root: Path, args: argparse.Namespace, desired: dict, temporary: Path,
                            reports: list[dict], state_path: Path | None = None) -> None:
    """Keep the platform's own part of Kimi Code and OpenCode at the computer's release.

    A release is installed into Codex and Claude Code only; without this step Kimi and OpenCode
    would keep whatever was last installed by hand and fall behind with every release. Each
    app's installer runs when the release or the organization's skill delivery changed, when
    the connections it installs changed (follower_connections), and again at the next sync if
    it failed. The orchestrator calls this after the servers and the channels of the run are
    written: those are the connections.
    """

    if not reports:
        return
    homes = app_homes(args)
    state_path = state_path or mirrored_platform_state(homes)
    wanted = {"releaseId": desired.get("release", {}).get("releaseId"), "skillDelivery": skill_delivery(desired)}
    state = _read_local_json(state_path)
    delivery_path = temporary / "mirrored-skill-delivery.json"
    delivery_path.write_text(json.dumps(wanted["skillDelivery"], ensure_ascii=False), encoding="utf-8")
    roots = dict(mirrored_skill_roots(platform_root, homes))
    installed_connections = state.get(MIRRORED_CONNECTIONS)
    installed_connections = dict(installed_connections) if isinstance(installed_connections, dict) else {}
    own = {item.get("provider"): item for item in reports if item.get("provider") in FOLLOWER_APPS}
    installed = set()
    changed = False
    cursor = cursor_root(homes)
    if cursor is not None and not app_chosen(desired, "cursor"):
        # Cursor on this computer is no choice: nothing of the platform's is left in it.
        try:
            remove_cursor_hooks(cursor)
        except (OSError, ValueError):
            pass
    gemini = antigravity_root(homes)
    if gemini is not None and not app_chosen(desired, "antigravity"):
        # Nor in Antigravity: its plugin goes whole (the channels in it with it).
        uninstall_antigravity(platform_root, gemini)
    zcode = zcode_root(homes)
    if zcode is not None and not app_chosen(desired, "zcode"):
        # Nor in ZCode: its skills, rules and hooks go (the channels with them, by
        # sync_disconnect).
        uninstall_zcode(platform_root, zcode)
    for provider, command in mirrored_platform_commands(platform_root, args, delivery_path, desired.get("release")):
        if provider in ("cursor", "antigravity", "zcode") and not app_chosen(desired, provider):
            continue
        installed.add(provider)
        updated = False
        # Read before the adapter runs: this is what it is about to install.
        connections = follower_connections(provider, homes)
        if state.get(provider) != wanted or (connections is not None
                                             and installed_connections.get(provider) != connections):
            started_at = time.monotonic()
            try:
                subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
            except subprocess.CalledProcessError as error:
                reason = (error.stderr or error.stdout or "").strip().splitlines()[-1:] or ["installer failed"]
                # On the app's own receipt when it has one; otherwise on the computer's first.
                target = _report_of(reports, provider)
                target["status"] = "failed"
                target["error"] = f"{provider} adapter: {reason[0]}"[:1000]
                continue
            state[provider] = wanted
            if connections is not None:
                installed_connections[provider] = connections
                state[MIRRORED_CONNECTIONS] = installed_connections
            changed = updated = True
            if provider in own:
                own[provider]["durationMs"] = int((time.monotonic() - started_at) * 1000)
        if provider in own:
            failure = (getattr(args, "app_failures", None) or {}).get(provider)
            if failure:
                # An installer left the app's config as it was (it could not read it).
                own[provider]["status"] = "failed"
                own[provider]["error"] = text("app_config_unreadable", reason=failure)[:1000]
            skills_root = (antigravity_skills_root(homes) if provider == "antigravity"
                           else zcode_skills_root(homes) if provider == "zcode" else roots.get(provider))
            _confirm_follower(own[provider], desired, skills_root, updated=updated)
            if provider in (getattr(args, "restart_required_apps", None) or ()):
                # Its servers or channels changed in this run, and it reads them only when it starts.
                own[provider]["restartRequired"] = True
    # Kimi Desktop: by what its runtime home really has, every sync (apply_kimi_desktop).
    handled, desktop_changed = apply_kimi_desktop(platform_root, args, desired, wanted, state, own.get("kimi"), delivery_path)
    changed = changed or desktop_changed
    if handled and "kimi" not in installed:
        # Only the desktop app here: it confirms Kimi's receipt on its own.
        installed.add("kimi")
        _confirm_follower(own["kimi"], desired, None, updated=desktop_changed)
    for provider, report in own.items():
        # The app is here, but this release has no adapter for it: nothing confirmed its state.
        if provider not in installed and report.get("status") != "failed":
            report["status"] = "failed"
            report["error"] = text("app_without_installer")
    if changed:
        _write_json_atomic(state_path, state)


def apply_mirrored_skills(platform_root: Path, desired: dict, temporary: Path, reports: list[dict], homes=None) -> None:
    """Organization and personal skills for Kimi Code and OpenCode, from the files already fetched.

    Runs after apply_local_skills (which fetched and verified the same skills for Codex and
    Claude). A failure is reported on the app's own receipt when it has one, otherwise on the
    computer's first.
    """

    delivered = desired.get("organizationSkills")
    if not isinstance(delivered, list) or not reports:
        return
    empty = temporary / "no-projects.json"
    empty.write_text("[]", encoding="utf-8")
    mirrored: list[dict] = []
    roots = mirrored_skill_roots(platform_root, homes)
    antigravity = antigravity_skills_root(homes)
    if antigravity is not None and app_chosen(desired, "antigravity"):
        # Into the platform's plugin, which only a service that knows Antigravity has it choose.
        roots.append(("antigravity", antigravity))
    zcode = zcode_skills_root(homes)
    if zcode is not None and app_chosen(desired, "zcode"):
        # Into ZCode's user skills, which only a service that knows ZCode has it choose.
        roots.append(("zcode", zcode))
    for provider, skills_root in roots:
        try:
            summary = run_local_skills(platform_root, [
                "install-organization", "--provider", provider, "--skills-root", str(skills_root),
                "--staging", str(temporary / "organization-skills"), "--delivered", str(temporary / "organization-skills.json"),
                "--projects", str(empty),
            ])
        except (subprocess.CalledProcessError, ValueError) as error:
            summary = {"failed": [{"id": "all", "reason": str(error)[:200]}]}
        failed = [f"{item['id']} ({item['reason']})" for item in (summary or {}).get("failed", [])]
        if failed:
            target = _report_of(reports, provider)
            target["status"] = "failed"
            target["error"] = (f"organization skills ({provider}): " + ", ".join(failed))[:1000]
        try:
            # Names only, after the install: what this app has now, for the web application.
            inventory = run_local_skills(platform_root, [
                "inventory", "--provider", provider, "--skills-root", str(skills_root),
                "--platform-receipt", str(skills_root.parent / "agent-platform-skills.json"),
            ])
        except (subprocess.CalledProcessError, ValueError):
            inventory = None
        if inventory is not None:
            entry = {"app": provider, "skillInventory": inventory}
            try:
                # Kimi's [[hooks]] and OpenCode's code plugins: events and names, never commands.
                entry["hookInventory"] = run_local_skills(platform_root, [
                    "hooks", "--provider", provider, "--skills-root", str(skills_root),
                    "--platform-receipt", str(skills_root.parent / "agent-platform-skills.json"),
                ])
            except (subprocess.CalledProcessError, ValueError):
                pass
            mirrored.append(entry)
    if mirrored:
        reports[0]["mirroredApps"] = mirrored
