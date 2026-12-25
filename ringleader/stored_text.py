"""Remove the text ringleader copied out of sessions that are now excluded."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import exclusions, registry
from .analysis import ingest, store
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


def find(registry_path: str) -> Stored:
    excluded = exclusions.current()
    if not excluded:
        return Stored((), 0)
    rows = _rows(registry.load_registry(registry_path), excluded)
    found = 0
    for path in _indexes():
        conn = store.connect(path, read_only=True)
        try:
            found += len(ingest.excluded_transcripts(conn, excluded))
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
                ingest.drop_excluded(path, excluded)
    return before
