"""Remove the text ringleader copied out of sessions that are now excluded."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import exclusions, registry
from .analysis import store
from .paths import analysis_dir, analysis_lock_path

TEXT_FIELDS: Final = (
    "title",
    "aiTitle",
    "summary",
    "lastPrompt",
    "whatItIs",
    "suggestedName",
    "appliedName",
)


@dataclass(frozen=True)
class Stored:
    registry_ids: tuple[str, ...]
    index_transcripts: int


def _copies(row: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield row
    if isinstance(embedded := row.get("thread"), dict):
        yield embedded


def _rows(reg: dict[str, Any], excluded: exclusions.Exclusions) -> list[dict[str, Any]]:
    return [
        row
        for bucket in ("threads", "archived", "deleted")
        for row in reg.get(bucket, [])
        if excluded.covers_record(row)
        and any(copy.get(field) for copy in _copies(row) for field in TEXT_FIELDS)
    ]


def _indexes() -> list[Path]:
    return sorted(analysis_dir().glob("index-v*.sqlite"))


def _indexed(conn: sqlite3.Connection, excluded: exclusions.Exclusions) -> list[str]:
    known = conn.execute("SELECT path, agent, session_id FROM transcripts").fetchall()
    failed = conn.execute("SELECT path FROM failures").fetchall()
    return [
        *(r[0] for r in known if excluded.covers(r[0]) or excluded.covers_session(r[1], r[2])),
        *(r[0] for r in failed if excluded.covers(r[0])),
    ]


def find(registry_path: str) -> Stored:
    excluded = exclusions.current()
    if not excluded:
        return Stored((), 0)
    rows = _rows(registry.load_registry(registry_path), excluded)
    found = 0
    for path in _indexes():
        conn = store.connect(path, read_only=True)
        try:
            found += len(_indexed(conn, excluded))
        finally:
            conn.close()
    return Stored(tuple(dict.fromkeys(map(registry.qualified_id, rows))), found)


def forget(registry_path: str) -> Stored:
    before = find(registry_path)
    excluded = exclusions.current()

    def blank(reg: dict[str, Any]) -> None:
        for row in _rows(reg, excluded):
            for copy in _copies(row):
                copy.update({field: None for field in TEXT_FIELDS if field in copy})

    if before.registry_ids:
        registry.mutate_registry(registry_path, blank)
    if before.index_transcripts:
        with store.index_write_lock(analysis_lock_path(analysis_dir()), wait=True):
            for path in _indexes():
                _clear_index(path, excluded)
    return before


def _clear_index(path: Path, excluded: exclusions.Exclusions) -> None:
    conn = store.connect(path)
    try:
        conn.execute("PRAGMA secure_delete = ON")
        with store.transaction(conn):
            store.drop_transcripts(conn, _indexed(conn, excluded))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
