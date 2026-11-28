from __future__ import annotations

import glob
from pathlib import Path
from typing import Any

from .agents import source_of
from .compressed import is_transcript, other_form, prefer_plain, uncompressed_path


def under(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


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
        if p is not None and p.exists() and under(p, archive_root) and is_transcript(p)
    ]
    return prefer_plain(found)[0] if found else None


def archive_file(record: dict[str, Any], archive_root: Path) -> Path | None:
    for location in recorded_locations(record, archive_root):
        if (found := _existing(location, archive_root)) is not None:
            return found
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
