from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .. import exclusions
from ..devin_db import default_devin_db
from ..opencode_db import connect_read_only, stored_ids
from ..sources.base import iso_timestamp
from .base import UsageRecord, as_dict, as_int, record_day, total_of
from .checkpoint import Checkpoint

# compaction and forks copy nodes, so the oldest session holding a request paid for it
_ASSISTANT_SELECT = """
SELECT
    m.session_id,
    m.node_id,
    m.created_at,
    s.working_directory,
    s.model AS session_model,
    json_extract(m.chat_message, '$.message_id') AS message_id,
    json_extract(m.chat_message, '$.metadata.request_id') AS request_id,
    json_extract(m.chat_message, '$.metadata.metrics') AS metrics,
    json_extract(m.chat_message, '$.metadata.generation_model') AS model,
    json_extract(m.chat_message, '$.metadata.created_at') AS stamp
FROM message_nodes AS m
JOIN sessions AS s ON s.id = m.session_id
WHERE m.session_id COLLATE NOCASE NOT IN ({excluded})
  AND json_valid(m.chat_message) AND json_extract(m.chat_message, '$.role') = 'assistant'
ORDER BY s.created_at, s.id, m.node_id
"""


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _metrics(value: object) -> dict[str, Any]:
    if not isinstance(value, str):
        return {}
    try:
        return as_dict(json.loads(value))
    except json.JSONDecodeError:
        return {}


def _timestamp(stamp: object, seconds: object) -> str:
    parsed = iso_timestamp(stamp)
    if parsed is not None:
        return parsed
    epoch = as_int(seconds)
    if epoch <= 0:
        return ""
    try:
        return datetime.fromtimestamp(epoch, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _record(row: sqlite3.Row) -> UsageRecord | None:
    session_id = _text(row["session_id"])
    if session_id is None:
        return None
    metrics = _metrics(row["metrics"])
    inp = max(as_int(metrics.get("input_tokens")), 0)
    out = max(as_int(metrics.get("output_tokens")), 0)
    cache_read = max(as_int(metrics.get("cache_read_tokens")), 0)
    cache_write = max(as_int(metrics.get("cache_creation_tokens")), 0)
    total = total_of(input=inp, cache_read=cache_read, cache_write=cache_write, output=out)
    if total <= 0:
        return None
    request = _text(row["request_id"]) or _text(row["message_id"])
    return UsageRecord(
        source="devin",
        session_id=session_id,
        project=_text(row["working_directory"]),
        timestamp=_timestamp(row["stamp"], row["created_at"]),
        provider="devin",
        model=_text(row["model"]) or _text(row["session_model"]),
        input=inp,
        output=out,
        cache_read=cache_read,
        cache_write=cache_write,
        reasoning=0,
        total=total,
        record_id=request or f"{session_id}:{row['node_id']}",
    )


def first_requests(rows: Iterable[sqlite3.Row]) -> Iterator[UsageRecord]:
    """Each request once, from the first row (in the caller's order) that carries it."""
    seen: set[str] = set()
    for row in rows:
        record = _record(row)
        key = record.record_id if record else None
        if record is None or key is None or key in seen:
            continue
        seen.add(key)
        yield record


@dataclass
class DevinUsageReader:
    name: str = "devin"
    db_path: Path = field(default_factory=default_devin_db)

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)

    def available(self) -> bool:
        try:
            if not self.db_path.is_file():
                return False
            connection = connect_read_only(self.db_path)
            try:
                connection.execute(_ASSISTANT_SELECT.format(excluded="") + " LIMIT 0").fetchall()
            finally:
                connection.close()
        except (OSError, sqlite3.Error):
            return False
        return True

    def records(
        self, since: date | None = None, session_prefix: str | None = None
    ) -> Iterator[UsageRecord]:
        try:
            target = self.db_path.resolve()
        except (OSError, RuntimeError):
            return
        with Checkpoint(self.name, self.db_path, [target]) as checkpoint:
            every = checkpoint.records(
                target,
                lambda: list(self._records(target)),
                companions=(_wal(target),),
                variant=json.dumps(exclusions.current().native_ids("devin")),
            )
            yield from (
                record
                for record in every
                if (since is None or record_day(record) >= since.isoformat())
                and (not session_prefix or record.session_id.startswith(session_prefix))
            )

    def _records(self, target: Path) -> Iterator[UsageRecord]:
        connection = connect_read_only(target)
        connection.row_factory = sqlite3.Row
        try:
            excluded = exclusions.current().native_ids("devin")
            query = _ASSISTANT_SELECT.format(excluded=", ".join("?" * len(excluded)))
            yield from first_requests(connection.execute(query, excluded))
        finally:
            connection.close()

    def excluded_sessions(self) -> set[str]:
        return stored_ids(self.db_path, "sessions", exclusions.current().native_ids("devin"))

    def latest_day(self) -> str | None:
        days = [record_day(record) for record in self.records()]
        return max((day for day in days if day), default=None)


def _wal(path: Path) -> Path:
    return path.with_name(path.name + "-wal")
