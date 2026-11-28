from __future__ import annotations

import glob
from pathlib import Path
from typing import Any

from .compressed import is_transcript, other_form, prefer_plain, uncompressed_path


def _under(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def _existing(path: Path, archive_root: Path) -> Path | None:
    found = [
        p
        for p in (path, other_form(path))
        if p is not None and p.exists() and _under(p, archive_root) and is_transcript(p)
    ]
    return prefer_plain(found)[0] if found else None


def archive_file(record: dict[str, Any], archive_root: Path) -> Path | None:
    recorded = record.get("archivePath")
    if recorded:
        path = Path(recorded)
        if _under(path, archive_root) and (found := _existing(path, archive_root)) is not None:
            return found
        if path.parent.name and (
            found := _existing(archive_root / path.parent.name / path.name, archive_root)
        ):
            return found
    matches = session_transcripts(record, archive_root)
    if len({uncompressed_path(m) for m in matches}) != 1:
        return None
    return prefer_plain(matches)[0]


def session_transcripts(record: dict[str, Any], archive_root: Path) -> list[Path]:
    session_id = record.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        return []
    pattern = f"{glob.escape(str(archive_root))}/*/{glob.escape(session_id)}.jsonl*"
    return [
        Path(m) for m in glob.glob(pattern) if is_transcript(m) and _under(Path(m), archive_root)
    ]


def repair_archive_paths(reg: dict[str, Any], archive_root: Path) -> int:
    repaired = 0
    for record in reg.get("archived", []):
        recorded = record.get("archivePath")
        if not recorded or _under(Path(recorded), archive_root):
            continue
        found = archive_file(record, archive_root)
        if found is not None:
            record["archivePath"] = str(found)
            repaired += 1
    return repaired
