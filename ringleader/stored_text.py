"""Remove the text ringleader copied out of sessions that are now excluded."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import exclusions, registry, slimetrail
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
class IndexScrubFailure:
    path: str
    error: str


@dataclass(frozen=True)
class Stored:
    registry_ids: tuple[str, ...]
    index_transcripts: int
    remaining_index_transcripts: int = 0
    scrubbed_indexes: tuple[str, ...] = ()
    removed_sidecars: tuple[str, ...] = ()
    failed_indexes: tuple[IndexScrubFailure, ...] = ()
    scrubbed_search_index: str | None = None
    removed_search_sessions: int | None = None
    search_index: slimetrail.SearchIndexCheck | None = None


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


def _indexes(index_dir: Path) -> list[Path]:
    return sorted(index_dir.glob("index-v*.sqlite"))


def _main_for_sidecar(path: Path) -> Path:
    if path.name.endswith("-wal"):
        return path.with_name(path.name.removesuffix("-wal"))
    return path.with_name(path.name.removesuffix("-shm"))


def _orphan_sidecars(index_dir: Path) -> list[Path]:
    if not index_dir.is_dir():
        return []
    candidates = sorted(
        (*index_dir.glob("index-v*.sqlite-wal"), *index_dir.glob("index-v*.sqlite-shm"))
    )
    return [p for p in candidates if not _main_for_sidecar(p).exists()]


def _count_excluded(path: Path, excluded: exclusions.Exclusions) -> tuple[int, str | None]:
    try:
        if not path.stat().st_size:
            return 0, f"the analysis index at {path} is empty (0 bytes)"
        with closing(store.connect(path, read_only=True)) as conn:
            return len(ingest.excluded_transcripts(conn, excluded)), None
    except (OSError, sqlite3.Error) as error:
        return 0, str(error)


def check_search_index(excluded: exclusions.Exclusions) -> slimetrail.SearchIndexCheck:
    return slimetrail.check_forget(excluded=excluded)


def find(registry_path: str) -> Stored:
    excluded = exclusions.current()
    if not excluded:
        return Stored((), 0, search_index=check_search_index(excluded))
    rows = _rows(registry.load_registry(registry_path), excluded)
    found = 0
    failed: list[IndexScrubFailure] = []
    for path in _indexes(analysis_dir()):
        count, err = _count_excluded(path, excluded)
        if err is not None:
            failed.append(IndexScrubFailure(str(path), err))
        else:
            found += count
    return Stored(
        registry_ids=tuple(dict.fromkeys(map(registry.qualified_id, rows))),
        index_transcripts=found,
        failed_indexes=tuple(failed),
        search_index=check_search_index(excluded),
    )


def _remove_orphan_sidecars(
    index_dir: Path,
) -> tuple[list[str], list[IndexScrubFailure]]:
    orphans = _orphan_sidecars(index_dir)
    if not orphans:
        return [], []
    removed: list[str] = []
    failed: list[IndexScrubFailure] = []
    try:
        with store.index_write_lock(analysis_lock_path(index_dir), wait=True):
            for sidecar in orphans:
                if _main_for_sidecar(sidecar).exists():
                    continue
                try:
                    sidecar.unlink(missing_ok=True)
                except OSError as error:
                    failed.append(
                        IndexScrubFailure(
                            str(sidecar),
                            f"could not remove orphan sidecar {sidecar} ({error});"
                            " run `rl data exclusions --forget` again",
                        )
                    )
                else:
                    removed.append(str(sidecar))
    except OSError as error:
        for sidecar in orphans:
            failed.append(
                IndexScrubFailure(
                    str(sidecar),
                    f"could not lock analysis directory to remove orphan sidecar {sidecar}"
                    f" ({error}); run `rl data exclusions --forget` again",
                )
            )
    return removed, failed


def _forget_search_index(
    excluded: exclusions.Exclusions,
) -> tuple[str | None, int | None, list[IndexScrubFailure]]:
    if not excluded:
        slimetrail.cleanup_exclude_file(excluded=excluded)
        return None, None, []
    search_dir = slimetrail.index_dir()
    if slimetrail.index_state(search_dir) == "absent":
        return None, None, []
    try:
        forgotten = slimetrail.forget(excluded=excluded)
    except (
        slimetrail.SlimetrailUnavailable,
        slimetrail.SlimetrailError,
        exclusions.ExclusionError,
    ) as error:
        return None, None, [IndexScrubFailure(str(search_dir), str(error))]
    if forgotten is None:
        return None, None, []
    if forgotten.unrecognized_files:
        names = ", ".join(forgotten.unrecognized_files)
        return (
            None,
            forgotten.removed,
            [
                IndexScrubFailure(
                    str(search_dir),
                    f"unrecognized files remain in search index directory: {names}",
                )
            ],
        )
    return str(search_dir), forgotten.removed, []


def forget(registry_path: str) -> Stored:
    excluded = exclusions.current()
    registry_ids: tuple[str, ...] = ()
    if excluded:
        rows = _rows(registry.load_registry(registry_path), excluded)
        registry_ids = tuple(dict.fromkeys(map(registry.qualified_id, rows)))

        def blank(reg: dict[str, Any]) -> None:
            for row in _rows(reg, excluded):
                for copy in _copies(row):
                    copy.update({field: None for field in TEXT_FIELDS if field in copy})

        if registry_ids:
            registry.mutate_registry(registry_path, blank)

    index_dir = analysis_dir()
    removed_transcripts = 0
    remaining_transcripts = 0
    scrubbed: list[str] = []
    failed: list[IndexScrubFailure] = []
    for path in _indexes(index_dir):
        before_count = 0
        if excluded:
            before_count, read_err = _count_excluded(path, excluded)
            if read_err is not None:
                failed.append(
                    IndexScrubFailure(
                        str(path),
                        f"{read_err}; delete it or run `rl data exclusions --forget` again",
                    )
                )
                continue
        try:
            if ingest.leave_out_excluded(index_dir, path, excluded, always_scrub=True):
                removed_transcripts += before_count
                scrubbed.append(str(path))
        except store.IndexUnavailable as error:
            failed.append(IndexScrubFailure(str(path), str(error)))
            if before_count > 0:
                after_count, after_err = _count_excluded(path, excluded)
                if after_err is not None:
                    remaining_transcripts += before_count
                else:
                    removed_transcripts += max(0, before_count - after_count)
                    remaining_transcripts += after_count

    removed_sidecars, sidecar_failed = _remove_orphan_sidecars(index_dir)
    failed.extend(sidecar_failed)

    scrubbed_search_index, removed_search_sessions, search_failed = _forget_search_index(excluded)
    failed.extend(search_failed)

    return Stored(
        registry_ids=registry_ids,
        index_transcripts=removed_transcripts,
        remaining_index_transcripts=remaining_transcripts,
        scrubbed_indexes=tuple(scrubbed),
        removed_sidecars=tuple(removed_sidecars),
        failed_indexes=tuple(failed),
        scrubbed_search_index=scrubbed_search_index,
        removed_search_sessions=removed_search_sessions,
    )
