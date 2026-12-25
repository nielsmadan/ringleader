"""Remove the text ringleader copied out of sessions that are now excluded."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from . import exclusions, registry
from .analysis import ingest, store
from .paths import analysis_dir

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
class IndexScrubFailure:
    path: str
    error: str


@dataclass(frozen=True)
class Stored:
    registry_ids: tuple[str, ...]
    index_transcripts: int
    scrubbed_indexes: tuple[str, ...] = ()
    failed_indexes: tuple[IndexScrubFailure, ...] = ()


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
        with closing(store.connect(path, read_only=True)) as conn:
            found += len(ingest.excluded_transcripts(conn, excluded))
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
    index_dir = analysis_dir()
    scrubbed: list[str] = []
    failed: list[IndexScrubFailure] = []
    for path in _indexes():
        try:
            if ingest.leave_out_excluded(index_dir, path, excluded, always_scrub=True):
                scrubbed.append(str(path))
        except store.IndexUnavailable as error:
            failed.append(IndexScrubFailure(str(path), str(error)))
    return replace(before, scrubbed_indexes=tuple(scrubbed), failed_indexes=tuple(failed))
