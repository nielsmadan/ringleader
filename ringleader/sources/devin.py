from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from .. import exclusions
from ..devin_db import default_devin_db
from ..opencode_db import connect_read_only
from .base import NormalizedSession, RawRef, SourceUnavailableError

_SCHEMA_CHECK = """
SELECT
    s.id,
    s.working_directory,
    s.created_at,
    s.last_activity_at,
    s.title,
    s.main_chain_id,
    m.row_id,
    m.node_id,
    m.parent_node_id,
    m.chat_message,
    m.created_at,
    m.metadata
FROM sessions AS s
LEFT JOIN message_nodes AS m ON m.session_id = s.id
LIMIT 0
"""

_SESSION_SELECT = """
SELECT id, working_directory, created_at, last_activity_at, title, main_chain_id
FROM sessions
WHERE id = ?
"""

# octet_length() sizes a value from its record header without loading the payload
_PAYLOAD_BYTES = (
    "octet_length(chat_message)"
    if sqlite3.sqlite_version_info >= (3, 43, 0)
    else "length(CAST(chat_message AS BLOB))"
)

_SESSION_STATES_SQL = f"""
WITH node_state AS (
    SELECT
        session_id,
        COUNT(*) AS node_rows,
        MAX(node_id) AS max_node,
        MAX(row_id) AS max_row,
        MAX(created_at) AS node_updated,
        SUM({_PAYLOAD_BYTES}) AS node_bytes
    FROM message_nodes
    WHERE session_id COLLATE NOCASE NOT IN ({{excluded}})
    GROUP BY session_id
)
SELECT
    s.id,
    s.working_directory,
    s.created_at,
    s.last_activity_at,
    s.title,
    s.main_chain_id,
    COALESCE(n.node_rows, 0) AS node_rows,
    COALESCE(n.max_node, 0) AS max_node,
    COALESCE(n.max_row, 0) AS max_row,
    COALESCE(n.node_updated, 0) AS node_updated,
    COALESCE(n.node_bytes, 0) AS node_bytes
FROM sessions AS s
LEFT JOIN node_state AS n ON n.session_id = s.id
WHERE s.id COLLATE NOCASE NOT IN ({{excluded}})
ORDER BY s.last_activity_at, s.id
"""


class DevinSourceError(SourceUnavailableError):
    pass


@dataclass(frozen=True)
class _Node:
    parent: int | None
    message: dict[str, Any]
    summarized_from: int | None
    prior_ids: frozenset[int]


def _json_object(value: object) -> dict[str, Any]:
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(int(value), 0)


def _iso_seconds(value: object) -> str | None:
    seconds = _nonnegative_int(value)
    if not seconds:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _content_text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, list):
        return ""
    chunks = [
        item if isinstance(item, str) else item.get("text")
        for item in value
        if isinstance(item, str | dict)
    ]
    return "\n".join(chunk.strip() for chunk in chunks if isinstance(chunk, str) and chunk.strip())


def _feed(digest: hashlib._Hash, *values: object) -> None:
    for value in values:
        raw = str(value if value is not None else "").encode()
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)


def _ref_states(connection: sqlite3.Connection) -> list[tuple[sqlite3.Row, str, int, int]]:
    states = []
    excluded = exclusions.current().native_ids("devin")
    query = _SESSION_STATES_SQL.format(excluded=", ".join("?" * len(excluded)))
    for row in connection.execute(query, excluded * query.count("NOT IN")):
        digest = hashlib.sha256()
        _feed(digest, *row)
        updated = max(
            _nonnegative_int(row["created_at"]),
            _nonnegative_int(row["last_activity_at"]),
            _nonnegative_int(row["node_updated"]),
        )
        states.append((row, digest.hexdigest(), _nonnegative_int(row["node_bytes"]), updated))
    return states


def _node(row: sqlite3.Row) -> _Node:
    metadata = _json_object(row["metadata"])
    extensions = metadata.get("extensions")
    priors = extensions.get("compact/prior_node_ids") if isinstance(extensions, dict) else None
    return _Node(
        parent=_int_or_none(row["parent_node_id"]),
        message=_json_object(row["chat_message"]),
        summarized_from=_int_or_none(metadata.get("summarized_from")),
        prior_ids=frozenset(
            p for p in (priors if isinstance(priors, list) else []) if _int_or_none(p) is not None
        ),
    )


def _chain(nodes: dict[int, _Node], head: int) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    current: int | None = head
    while current is not None and current in nodes and current not in seen:
        seen.add(current)
        ids.append(current)
        current = nodes[current].parent
    return ids[::-1]


def kept_order(nodes: dict[int, _Node], head: int | None) -> list[int]:
    """Devin's kept conversation: the main chain, compactions expanded, copies dropped."""
    if head is None:
        return []
    order: list[int] = []
    expanded: set[int] = set()
    stack = [deque(_chain(nodes, head))]
    while stack:
        pending = stack[-1]
        if not pending:
            stack.pop()
            continue
        node_id = pending[0]
        previous = nodes[node_id].summarized_from
        if previous is not None and node_id not in expanded:
            expanded.add(node_id)
            stack.append(deque(_chain(nodes, previous)))
            continue
        pending.popleft()
        order.append(node_id)
    emitted: set[int] = set()
    kept = []
    for node_id in order:
        if node_id in emitted or nodes[node_id].prior_ids & emitted:
            continue
        emitted.add(node_id)
        kept.append(node_id)
    return kept


def _is_prompt(message: dict[str, Any]) -> bool:
    metadata = message.get("metadata")
    if message.get("role") != "user" or not isinstance(metadata, dict):
        return False
    telemetry = metadata.get("telemetry")
    source = telemetry.get("source") if isinstance(telemetry, dict) else None
    return source == "user" and bool(metadata.get("is_user_input"))


def _turns(nodes: dict[int, _Node], head: int | None) -> tuple[list[tuple[str, str]], int]:
    turns = []
    counted = 0
    for node_id in kept_order(nodes, head):
        message = nodes[node_id].message
        role = message.get("role")
        if role == "assistant" or _is_prompt(message):
            counted += 1
            text = _content_text(message.get("content"))
            if text:
                turns.append((str(role), text))
    return turns, counted


def _render(turns: list[tuple[str, str]]) -> str:
    return "\n".join(f"## {role.upper()}\n\n{text}\n" for role, text in turns)


@dataclass
class DevinSource:
    parser_version: ClassVar[int] = 1
    db_path: Path = field(default_factory=default_devin_db)
    tail_turns: int = 30
    name: str = "devin"
    capabilities: frozenset[str] = field(
        default_factory=lambda: frozenset({"renders_conversation", "launches_sessions"})
    )

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)

    @property
    def root(self) -> Path:
        return self.db_path

    def resume_argv(self, session_id: str) -> tuple[str, ...]:
        return ("devin", "-r", session_id)

    def fork_argv(self, session_id: str) -> tuple[str, ...]:
        raise RuntimeError(f"devin cannot fork a session ({session_id})")

    def launch_argv(self, prompt: str | None = None) -> tuple[str, ...]:
        if prompt is None:
            return ("devin",)
        return ("devin", prompt)

    def available(self) -> bool:
        try:
            if not self.db_path.is_file():
                return False
            connection = connect_read_only(self.db_path)
            try:
                connection.execute(_SCHEMA_CHECK).fetchall()
            finally:
                connection.close()
        except (OSError, sqlite3.Error):
            return False
        return True

    def discover(self) -> Iterator[RawRef]:
        try:
            connection = connect_read_only(self.db_path)
            connection.row_factory = sqlite3.Row
            try:
                states = _ref_states(connection)
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as error:
            raise DevinSourceError(f"cannot read Devin store {self.db_path}: {error}") from error

        for row, fingerprint, size_bytes, updated in states:
            session_id = row["id"]
            if not isinstance(session_id, str) or not session_id:
                continue
            yield RawRef(
                source=self.name,
                source_ref=session_id,
                file=None,
                mtime=_iso_seconds(updated) or datetime.fromtimestamp(0, UTC).isoformat(),
                size_bytes=size_bytes,
                fingerprint=f"devin:{fingerprint}",
            )

    def _read(self, source_ref: str) -> tuple[sqlite3.Row, list[tuple[str, str]], int]:
        exclusions.check_session(self.name, source_ref)
        try:
            connection = connect_read_only(self.db_path)
            connection.row_factory = sqlite3.Row
            try:
                row = connection.execute(_SESSION_SELECT, (source_ref,)).fetchone()
                if row is None:
                    raise FileNotFoundError(f"Devin session {source_ref} disappeared")
                nodes = {
                    node["node_id"]: _node(node)
                    for node in connection.execute(
                        "SELECT node_id, parent_node_id, chat_message, metadata"
                        " FROM message_nodes WHERE session_id = ?",
                        (source_ref,),
                    )
                }
            finally:
                connection.close()
        except sqlite3.Error as error:
            raise DevinSourceError(f"cannot read Devin store {self.db_path}: {error}") from error
        turns, message_count = _turns(nodes, _int_or_none(row["main_chain_id"]))
        return row, turns, message_count

    def parse(self, ref: RawRef) -> NormalizedSession:
        source_ref = ref.identity
        if not source_ref:
            raise DevinSourceError("Devin ref has no session identity")
        row, turns, message_count = self._read(source_ref)
        last_prompt = next((text for role, text in reversed(turns) if role == "user"), None)
        tail = "\n".join(f"{role.upper()}: {text}" for role, text in turns[-self.tail_turns :])
        title = row["title"].strip() if isinstance(row["title"], str) else ""
        cwd = row["working_directory"]
        return NormalizedSession(
            source=self.name,
            source_ref=source_ref,
            session_id=source_ref,
            cwd=cwd if isinstance(cwd, str) and cwd else None,
            started_at=_iso_seconds(row["created_at"]),
            mtime=ref.mtime,
            size_bytes=ref.size_bytes,
            custom_title=title or None,
            summary=None,
            last_prompt=last_prompt[:500] if last_prompt else None,
            file=None,
            message_count=message_count,
            tail_text=tail[-6000:],
        )

    def render_conversation(self, source_ref: str) -> str:
        _row, turns, _message_count = self._read(source_ref)
        return _render(turns)
