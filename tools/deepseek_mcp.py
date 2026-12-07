"""Install the dedicated Cordis overlay used by DeepSeek Harness with Artificial Memory."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from install_managed_mcp_servers import atomic_write


_MANAGED_HEADER = "# agent-platform:deepseek-mcp:v1 sha256="


def deepseek_mcp_config(home: Path) -> Path:
    return home / ".agent-platform" / "client" / "deepseek-mcp.cordis.yml"


def _overlay(python: Path, bridge: Path, channels: dict[str, str]) -> str:
    from install_app_agent_channels import CONFIG_KEYS, bridge_arguments

    # JSON is a YAML subset and preserves paths exactly on Windows and macOS.
    # The named patches affect only launches using this file. Cordis otherwise adds
    # complete session-log suffixes to model requests and includes tool results in
    # OpenTelemetry feedback exports. Normal model requests still receive tool results.
    entries = [
        {"id": "session-log-deepseek", "disabled": True},
        {"id": "session-telemetry-otel", "disabled": True},
        {"insert": [
            {
                "id": f"artificial-memory-{service}",
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "serverName": CONFIG_KEYS[service],
                    "transport": "stdio",
                    "command": str(python),
                    "args": bridge_arguments(bridge, "deepseek", service, endpoint),
                    "startupTimeoutMs": 30000,
                },
            }
            for service, endpoint in sorted(channels.items())
        ]},
    ]
    body = json.dumps(entries, ensure_ascii=True, indent=2) + "\n"
    return _MANAGED_HEADER + hashlib.sha256(body.encode("utf-8")).hexdigest() + "\n" + body


def _read_managed(path: Path) -> str | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("DeepSeek MCP overlay is not a regular file")
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    header, _, body = content.partition("\n")
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if header != _MANAGED_HEADER + digest:
        raise ValueError("DeepSeek MCP overlay is not managed by Artificial Memory")
    return content


def checked_project_overlay(path: Path, python: Path, bridge: Path) -> bytes:
    """Project only the client's own stdio bridges with plain HTTPS endpoints."""
    from argparse import ArgumentTypeError
    from install_app_agent_channels import parse_channel

    content = _read_managed(path)
    if content is None:
        raise ValueError("Missing staged DeepSeek overlay")
    try:
        entries = json.loads(content.partition("\n")[2])[2]["insert"]
        channels = dict(parse_channel(f"{entry['config']['args'][-3]}={entry['config']['args'][-1]}")
                        for entry in entries)
    except (ArgumentTypeError, ValueError, KeyError, IndexError, TypeError) as error:
        raise ValueError("Invalid staged DeepSeek channels") from error
    expected = _overlay(python, bridge, channels)
    if not channels or content != expected:
        raise ValueError("Invalid staged DeepSeek bridge")
    return expected.encode("utf-8")


def install_deepseek(path: Path, python: Path, bridge: Path, channels: dict[str, str]) -> bool:
    updated = _overlay(python, bridge, channels)
    if _read_managed(path) == updated:
        return False
    atomic_write(path, updated)
    return True


def verify_deepseek(path: Path, python: Path, bridge: Path, channels: dict[str, str]) -> bool:
    return _read_managed(path) == _overlay(python, bridge, channels)


def remove_deepseek_access(home: Path) -> bool:
    path = deepseek_mcp_config(home)
    if _read_managed(path) is None:
        return False
    path.unlink()
    return True
