from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CLAUDE_CODE = "claude-code"
CLAUDE_ALIAS = "claude"
SESSION_AGENTS = (CLAUDE_CODE, "codex", "cursor", "devin", "droid", "opencode", "pi")


def canonical_agent(name: str) -> str:
    return CLAUDE_CODE if name == CLAUDE_ALIAS else name


def display_agent(name: str) -> str:
    return CLAUDE_ALIAS if name == CLAUDE_CODE else name


def source_of(record: Mapping[str, Any]) -> str:
    embedded = record.get("thread") or {}
    return record.get("source") or embedded.get("source") or CLAUDE_CODE


def session_lineage(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The conversion or fork that made this session, if rl made it."""
    while record:
        if record.get("lineage"):
            lineage: dict[str, Any] = record["lineage"]
            return lineage
        record = record.get("thread") or {}
    return None
