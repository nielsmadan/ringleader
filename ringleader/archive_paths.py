from __future__ import annotations

import glob
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import exclusions
from .agents import source_of
from .compressed import is_transcript, other_form, prefer_plain, uncompressed_path
from .sources.codex import named_rollouts


@dataclass(frozen=True)
class ArchiveMatch:
    matches: tuple[Path, ...] = ()
    excluded: bool = False

    @property
    def path(self) -> Path | None:
        return self.matches[0] if len(self.matches) == 1 else None


def under(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def resolved_uncompressed(path: Path) -> Path:
    return uncompressed_path(path.resolve())


def existing_live(raw: str | None) -> Path | None:
    if not isinstance(raw, str) or not raw:
        return None
    dest = Path(raw)
    return next((p for p in (dest, other_form(dest)) if p is not None and p.exists()), None)


def interrupted_restore_reason(record: dict[str, Any], archived: Path | None) -> str | None:
    if archived is not None or record.get("originalsRemovedAt") or not record.get("archivePath"):
        return None
    live = existing_live(record.get("originalPath"))
    if live is None:
        return None
    return (
        f"kept the transcript at {live} and any companions beside {record['archivePath']}. "
        "See Restoring after an interrupted unarchive in docs/user/archives-and-retention.md"
    )


def lifecycle_thread(record: dict[str, Any]) -> dict[str, Any]:
    return record.get("thread") or {
        "sessionId": record.get("sessionId"),
        "source": source_of(record),
        "file": record.get("originalPath") or record.get("archivePath"),
    }


def recorded_locations(record: dict[str, Any], archive_root: Path) -> list[Path]:
    recorded = record.get("archivePath")
    if not recorded:
        return []
    path = Path(recorded)
    relocated = [archive_root / path.parent.name / path.name] if path.parent.name else []
    return [p for p in (path, *relocated) if under(p, archive_root)]


def session_glob(record: dict[str, Any], archive_root: Path, suffix: str) -> list[Path]:
    session_id = record.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        return []
    pattern = f"{glob.escape(str(archive_root))}/*/{glob.escape(session_id)}{suffix}"
    return [Path(m) for m in glob.glob(pattern) if under(Path(m), archive_root)]


def _existing(path: Path, archive_root: Path) -> Path | None:
    found = [
        p
        for p in (path, other_form(path))
        if p is not None and p.is_file() and under(p, archive_root) and is_transcript(p)
    ]
    return prefer_plain(found)[0] if found else None


def archive_file(
    record: dict[str, Any], archive_root: Path, *, recorded_only: bool = False
) -> Path | None:
    for location in recorded_locations(record, archive_root):
        if (found := _existing(location, archive_root)) is not None:
            return found
    if recorded_only:
        return None
    matches = session_transcripts(record, archive_root)
    if len({uncompressed_path(m) for m in matches}) != 1:
        return None
    return prefer_plain(matches)[0]


def session_transcripts(record: dict[str, Any], archive_root: Path) -> list[Path]:
    return [p for p in session_glob(record, archive_root, ".jsonl*") if is_transcript(p)]


def repair_archive_paths(reg: dict[str, Any], archive_root: Path) -> int:
    repaired = 0
    for record in reg.get("archived", []):
        recorded = record.get("archivePath")
        if not recorded or under(Path(recorded), archive_root):
            continue
        found = archive_file(record, archive_root)
        if found is not None:
            record["archivePath"] = str(found)
            repaired += 1
    return repaired


def claimed_archive_paths(reg: Mapping[str, Any], archive_root: Path) -> set[Path]:
    claimed: set[Path] = set()
    for row in reg.get("archived", ()):
        if not isinstance(row, dict):
            continue
        locs = recorded_locations(row, archive_root)
        claimed.update(resolved_uncompressed(p) for p in locs)
        if (
            not row.get("originalsRemovedAt")
            and not any(_existing(p, archive_root) for p in locs)
            and (found := archive_file(row, archive_root)) is not None
        ):
            claimed.add(resolved_uncompressed(found))
    return claimed


def _candidate_names(thread: Mapping[str, Any]) -> tuple[str, ...]:
    raw_file = thread.get("file")
    if not isinstance(raw_file, str) or not raw_file:
        return ()
    base = Path(raw_file)
    names = [base.name]
    if source_of(thread) == "codex" and (alt := other_form(base)) is not None:
        names.append(alt.name)
    return tuple(dict.fromkeys(names))


def unrecorded_archive_for_thread(
    thread: Mapping[str, Any],
    archive_root: Path,
    *,
    claimed: Collection[Path] = (),
    excluded: exclusions.Exclusions | None = None,
) -> ArchiveMatch:
    """Find an unclaimed transcript under `archive_root/*/` matching `thread['file']`'s name
    (plus its `.zst` / plain counterpart for Codex). Never opens any file."""
    active_excluded = exclusions.current() if excluded is None else excluded
    if active_excluded.covers_record(thread):
        return ArchiveMatch(excluded=True)
    if not archive_root.is_dir():
        return ArchiveMatch()
    names = _candidate_names(thread)
    if not names:
        return ArchiveMatch()
    escaped_root = glob.escape(str(archive_root))
    found = [
        candidate
        for name in names
        for raw in glob.glob(f"{escaped_root}/*/{glob.escape(name)}", include_hidden=True)
        if (candidate := Path(raw)).is_file()
        and under(candidate, archive_root)
        and is_transcript(candidate)
        and resolved_uncompressed(candidate) not in claimed
    ]
    candidates = prefer_plain(found)
    if not candidates:
        return ArchiveMatch()
    visible = [
        p
        for p in candidates
        if not active_excluded.covers(p)
        and not active_excluded.covers(uncompressed_path(p).with_suffix(""))
    ]
    if not visible:
        return ArchiveMatch(excluded=True)
    return ArchiveMatch(matches=tuple(visible))


def check_not_unrecorded_archive(
    reg: Mapping[str, Any], thread: Mapping[str, Any], archive_root: Path
) -> None:
    if not archive_root.is_dir():
        return
    if source_of(thread) == "codex" and named_rollouts(archive_root, thread["sessionId"]):
        raise RuntimeError(
            "kept Codex rollouts split across the live store and archive. Finish archiving first"
        )
    excluded = exclusions.current(getattr(reg, "path", None))
    match = unrecorded_archive_for_thread(
        thread, archive_root, claimed=claimed_archive_paths(reg, archive_root), excluded=excluded
    )
    if match.excluded:
        raise exclusions.SessionExcluded(
            f"{source_of(thread)}:{thread.get('sessionId')} is an excluded session"
        )
    if match.matches:
        raise RuntimeError("transcript is in the archive")


def archived_record_from_thread(
    thread: Mapping[str, Any], archive_path: Path, now_iso: str
) -> dict[str, Any]:
    finished = dict(thread)
    finished.pop("finishOnExit", None)
    finished.pop("finishedAt", None)
    raw_file = thread.get("file")
    original = (
        str(Path(raw_file).with_name(archive_path.name))
        if isinstance(raw_file, str) and raw_file
        else None
    )
    return {
        "sessionId": thread["sessionId"],
        "source": source_of(thread),
        "archivedAt": now_iso,
        "archivePath": str(archive_path),
        "harvestPath": finished.get("harvestPath"),
        "summary": finished.get("whatItIs"),
        "project": finished.get("gitProjectLabel") or finished.get("project"),
        "originalPath": original,
        "thread": finished,
    }
