"""Remove the text ringleader copied out of sessions that are now excluded."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import exclusions, registry, slimetrail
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


def _index_dirs(kept: Sequence[Path]) -> list[Path]:
    places: dict[Path, Path] = {}
    for index_dir in (analysis_dir(), *kept):
        places.setdefault(index_dir.resolve(), index_dir)
    return list(places.values())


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


def _exclusions_in(
    index_dir: Path, listed: exclusions.Exclusions
) -> tuple[exclusions.Exclusions, str | None]:
    try:
        return ingest.exclusions_for(index_dir), None
    except exclusions.ExclusionError as error:
        return listed, str(error)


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


def find(registry_path: str, kept: Sequence[Path] = ()) -> Stored:
    excluded = exclusions.current()
    if not excluded:
        return Stored((), 0, search_index=check_search_index(excluded))
    rows = _rows(registry.load_registry(registry_path), excluded)
    found = 0
    failed: list[IndexScrubFailure] = []
    for index_dir in _index_dirs(kept):
        active, unclear = _exclusions_in(index_dir, excluded)
        for path in store.index_files_of_any_version(index_dir):
            count, err = _count_excluded(path, active)
            found += count
            if problem := err or unclear:
                failed.append(IndexScrubFailure(str(path), problem))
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
    again = f"run `{ingest.forget_command(index_dir)}` again"
    for sidecar in orphans:
        main = _main_for_sidecar(sidecar)
        try:
            with store.index_write_lock(store.lock_path_for(main), wait=True):
                if main.exists():
                    continue
                sidecar.unlink(missing_ok=True)
        except OSError as error:
            failed.append(
                IndexScrubFailure(
                    str(sidecar), f"could not remove orphan sidecar {sidecar} ({error}); {again}"
                )
            )
        else:
            removed.append(str(sidecar))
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


@dataclass(frozen=True)
class _Scrub:
    removed: int
    remaining: int
    indexes: tuple[str, ...]
    sidecars: tuple[str, ...]
    failed: tuple[IndexScrubFailure, ...]


def _scrub_dir(index_dir: Path, excluded: exclusions.Exclusions) -> _Scrub:
    removed_transcripts = 0
    remaining_transcripts = 0
    scrubbed: list[str] = []
    failed: list[IndexScrubFailure] = []
    active, unclear = _exclusions_in(index_dir, excluded)
    for path in store.index_files_of_any_version(index_dir):
        before_count = 0
        if excluded:
            before_count, read_err = _count_excluded(path, active)
            if read_err is not None:
                failed.append(
                    IndexScrubFailure(
                        str(path),
                        f"{read_err}; delete it or run `{ingest.forget_command(index_dir)}` again",
                    )
                )
                continue
        try:
            if ingest.leave_out_excluded(index_dir, path, active, always_scrub=True):
                removed_transcripts += before_count
                scrubbed.append(str(path))
                if unclear is not None:
                    failed.append(IndexScrubFailure(str(path), unclear))
        except store.IndexUnavailable as error:
            failed.append(IndexScrubFailure(str(path), str(error)))
            if before_count > 0:
                after_count, after_err = _count_excluded(path, active)
                if after_err is not None:
                    remaining_transcripts += before_count
                else:
                    removed_transcripts += max(0, before_count - after_count)
                    remaining_transcripts += after_count

    removed_sidecars, sidecar_failed = _remove_orphan_sidecars(index_dir)
    failed.extend(sidecar_failed)
    return _Scrub(
        removed=removed_transcripts,
        remaining=remaining_transcripts,
        indexes=tuple(scrubbed),
        sidecars=tuple(removed_sidecars),
        failed=tuple(failed),
    )


def forget(registry_path: str, kept: Sequence[Path] = ()) -> Stored:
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

    scrubs = [_scrub_dir(index_dir, excluded) for index_dir in _index_dirs(kept)]

    scrubbed_search_index, removed_search_sessions, search_failed = _forget_search_index(excluded)

    return Stored(
        registry_ids=registry_ids,
        index_transcripts=sum(s.removed for s in scrubs),
        remaining_index_transcripts=sum(s.remaining for s in scrubs),
        scrubbed_indexes=tuple(p for s in scrubs for p in s.indexes),
        removed_sidecars=tuple(p for s in scrubs for p in s.sidecars),
        failed_indexes=(*(f for s in scrubs for f in s.failed), *search_failed),
        scrubbed_search_index=scrubbed_search_index,
        removed_search_sessions=removed_search_sessions,
    )
