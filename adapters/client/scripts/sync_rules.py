"""Standing instructions of the organization, of its projects and of the computer's owner.

The service sends them as finished blocks. This client only places them in the instruction
file of each app, after the platform's own rules, and takes out the blocks that are gone.
Everything else in such a file belongs to its owner and is left as it was.

This file is a part of `sync_client.py`, the entry point, which takes these functions from
here. Of the client it imports the messages; the installer of managed servers is imported where
it is used.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from sync_base import app_homes, person_app_homes
from sync_messages import text

RULE_BLOCK_ID = re.compile(r"rules-[a-z0-9][a-z0-9._-]{0,120}")
RULE_BLOCK = re.compile(
    r"\n*<!-- agent-platform:(rules-[a-z0-9][a-z0-9._-]{0,120}):start -->.*?<!-- agent-platform:\1:end -->\n?",
    re.DOTALL,
)
MAX_RULE_BLOCKS_BYTES = 128 * 1024
# Antigravity reads at most this many bytes of one rule file and cuts the rest on a line boundary
# (adapters/antigravity/install.py, which a test holds equal): rules that would not fit are not
# placed there, and the app's receipt says so.
ANTIGRAVITY_RULES = Path("plugins") / "artificial-memory" / "rules" / "AGENTS.md"
ANTIGRAVITY_RULE_FILE_LIMIT = 24_000


def instruction_rule_blocks(desired: dict) -> list[tuple[str, str]] | None:
    """The blocks to place, or None when the service sent no decision (an older service)."""

    delivered = desired.get("instructionRules")
    if not isinstance(delivered, dict) or not isinstance(delivered.get("blocks"), list):
        return None
    blocks: list[tuple[str, str]] = []
    size = 0
    for item in delivered["blocks"]:
        block_id, body = (item.get("id"), item.get("text")) if isinstance(item, dict) else (None, None)
        # A text that carried the marker could close its block early and plant text outside it.
        if (not isinstance(block_id, str) or not RULE_BLOCK_ID.fullmatch(block_id)
                or not isinstance(body, str) or not body.strip() or "agent-platform:" in body):
            raise ValueError(text("rules_malformed"))
        size += len(body.encode("utf-8"))
        blocks.append((block_id, body.strip()))
    if size > MAX_RULE_BLOCKS_BYTES or len({block_id for block_id, _ in blocks}) != len(blocks):
        raise ValueError(text("rules_malformed"))
    return blocks


def with_instruction_rule_blocks(content: str, blocks: list[tuple[str, str]]) -> str:
    """`content` with exactly these rule blocks at its end; everything else is left as it was."""

    kept = RULE_BLOCK.sub("\n", content).rstrip()
    rendered = "\n\n".join(
        f"<!-- agent-platform:{block_id}:start -->\n{body}\n<!-- agent-platform:{block_id}:end -->"
        for block_id, body in blocks
    )
    if not rendered:
        return kept + "\n" if kept else ""
    return f"{kept}\n\n{rendered}\n" if kept else rendered + "\n"


def instruction_files(args: argparse.Namespace, providers: list[str], home: Path | None = None) -> list[Path]:
    """The instruction file of every app this computer has the platform in: in the homes this run
    installs into, or, for `home`, in the apps' own homes there (ending a connection)."""

    homes = app_homes(args) if home is None else person_app_homes(args, home)
    files: list[Path] = []
    if "claude" in providers:
        files.append(homes.claude_root / "CLAUDE.md")
    if "codex" in providers:
        files.append(homes.codex_root / "AGENTS.md")
    # Kimi Code and OpenCode: only where the platform already keeps an instruction file.
    for candidate in (homes.kimi_home / "AGENTS.md", homes.opencode_root / "agent-platform" / "AGENTS.md"):
        if candidate.is_file():
            files.append(candidate)
    # Antigravity last: rules too large for it fail it after every other app has them.
    if (homes.antigravity_root / ANTIGRAVITY_RULES).is_file():
        files.append(homes.antigravity_root / ANTIGRAVITY_RULES)
    if (homes.zcode_root / "AGENTS.md").is_file():
        files.append(homes.zcode_root / "AGENTS.md")
    return files


def apply_instruction_rules(args: argparse.Namespace, desired: dict, providers: list[str], reports: list[dict],
                            home: Path | None = None) -> None:
    """Place the blocks the service sent in every app. A failure is reported on the computer's
    first app, since the rules have no report of their own."""

    from install_managed_mcp_servers import atomic_write

    try:
        blocks = instruction_rule_blocks(desired)
        if blocks is None:
            return
        for path in instruction_files(args, providers, home):
            current = path.read_text(encoding="utf-8") if path.is_file() else ""
            updated = with_instruction_rule_blocks(current, blocks)
            if path.parts[-4:] == ANTIGRAVITY_RULES.parts and len(updated.encode("utf-8")) > ANTIGRAVITY_RULE_FILE_LIMIT:
                target = next((item for item in reports if item.get("provider") == "antigravity"), None)
                if target is not None:
                    target["status"] = "failed"
                    target["error"] = text("rules_too_large_for_app", limit=ANTIGRAVITY_RULE_FILE_LIMIT)[:1000]
                continue
            if updated != current and (updated or path.is_file()):
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(path, updated)
    except (OSError, ValueError) as error:
        if reports:
            reports[0]["status"] = "failed"
            reports[0]["error"] = text("rules_not_placed", error=error)[:1000]


def remove_instruction_rules(args: argparse.Namespace, home: Path) -> bool:
    """Take the organization's standing instructions out of every app (disconnect)."""

    from install_managed_mcp_servers import atomic_write

    removed = False
    for path in instruction_files(args, ["claude", "codex"], home):
        if path.parts[-4:] == ANTIGRAVITY_RULES.parts:
            continue  # the plugin goes whole with the app (sync_disconnect)
        if not path.is_file():
            continue
        try:
            current = path.read_text(encoding="utf-8")
            updated = with_instruction_rule_blocks(current, [])
            if updated != current:
                atomic_write(path, updated)
                removed = True
        except OSError:
            continue
    return removed
