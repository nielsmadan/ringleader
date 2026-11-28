from __future__ import annotations

import glob
import hashlib
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from .. import scanner
from ..agents import source_of
from ..archive_paths import archive_file, session_transcripts
from ..compressed import is_transcript, other_form, uncompressed_path
from ..durations import Duration, is_past
from ..overview import parse_instant
from ..stateio import atomic_write_text, sync_directory

if TYPE_CHECKING:
    from ..config import RetentionPolicy
    from .engine import Digest

COMPACT_GRACE_DAYS: Final = 7
DIGEST_SUFFIX: Final = ".compact.md"
_GRACE: Final = Duration(COMPACT_GRACE_DAYS, "d")


@dataclass(frozen=True, slots=True)
class CompactionStats:
    model: str
    effort: str
    raw_bytes: int
    input_chars: int
    digest_chars: int
    calls: int
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    redactions: int
    digest_sha256: str
    render_version: int
    prompt_version: int

    def to_json(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "effort": self.effort,
            "rawBytes": self.raw_bytes,
            "inputChars": self.input_chars,
            "digestChars": self.digest_chars,
            "calls": self.calls,
            "inputTokens": self.input_tokens,
            "outputTokens": self.output_tokens,
            "costUsd": self.cost_usd,
            "redactions": self.redactions,
            "digestSha256": self.digest_sha256,
            "renderVersion": self.render_version,
            "promptVersion": self.prompt_version,
        }


def _stem(transcript: Path) -> str:
    return uncompressed_path(transcript).stem


def _under(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def digest_path(transcript: Path) -> Path:
    return transcript.parent / (_stem(transcript) + DIGEST_SUFFIX)


def document_sha256(document: str) -> str:
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def staged_temps(transcript: Path) -> list[Path]:
    stem = glob.escape(_stem(transcript))
    parent = glob.escape(str(transcript.parent))
    patterns = (f"{parent}/{stem}.compact.*.tmp", f"{parent}/.{stem}.compact.*.tmp")
    return sorted({Path(match) for pattern in patterns for match in glob.glob(pattern)})


def _recorded_locations(record: dict[str, Any], archive_root: Path) -> list[Path]:
    recorded = record.get("archivePath")
    if not recorded:
        return []
    path = Path(recorded)
    relocated = [archive_root / path.parent.name / path.name] if path.parent.name else []
    return [p for p in (path, *relocated) if _under(p, archive_root)]


def archived_digest(record: dict[str, Any], archive_root: Path) -> Path | None:
    transcript = archive_file(record, archive_root)
    if transcript is not None:
        found = digest_path(transcript)
        return found if found.is_file() else None
    located = [
        d for d in map(digest_path, _recorded_locations(record, archive_root)) if d.is_file()
    ]
    if located:
        return located[0]
    session_id = record.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        return None
    pattern = f"{glob.escape(str(archive_root))}/*/{glob.escape(session_id)}{DIGEST_SUFFIX}"
    matches = [Path(m) for m in glob.glob(pattern) if _under(Path(m), archive_root)]
    return matches[0] if len(matches) == 1 else None


def _lifecycle_thread(record: dict[str, Any]) -> dict[str, Any]:
    return record.get("thread") or {
        "sessionId": record.get("sessionId"),
        "source": source_of(record),
        "file": record.get("originalPath") or record.get("archivePath"),
    }


def _missing_reason(record: dict[str, Any], archive_root: Path) -> str:
    forms = {uncompressed_path(m) for m in session_transcripts(record, archive_root)}
    if len(forms) > 1:
        return f"ambiguous archived transcript: {len(forms)} matches under the archive"
    return "archived transcript not found under the archive"


def _skip_reason(record: dict[str, Any], archive_root: Path) -> str | None:
    source = scanner.source_for_thread(_lifecycle_thread(record))
    if source is None or "filesystem_lifecycle" not in source.capabilities:
        return f"unsupported source: {source_of(record)} has no filesystem transcript lifecycle"
    if not record.get("archivePath"):
        return "no recorded archivePath, so purge could not delete its files"
    found = archive_file(record, archive_root)
    if found is None:
        return _missing_reason(record, archive_root)
    return None


def compaction_candidates(
    reg: dict[str, Any], now: datetime, policy: RetentionPolicy, archive_root: Path
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    due = [
        row
        for row in reg.get("archived", [])
        if not row.get("compactedAt")
        and is_past(row.get("archivedAt"), now, policy.compact_after)
        and not is_past(row.get("archivedAt"), now, policy.delete_after)
    ]
    reasons = [(row, _skip_reason(row, archive_root)) for row in due]
    eligible = [row for row, reason in reasons if reason is None]
    eligible.sort(key=lambda row: parse_instant(row["archivedAt"]))
    skipped = [(row, reason) for row, reason in reasons if reason is not None]
    return eligible, skipped


def grace_expired(reg: dict[str, Any], now: datetime, archive_root: Path) -> list[dict[str, Any]]:
    return [
        row
        for row in reg.get("archived", [])
        if row.get("compactedAt")
        and not row.get("originalsRemovedAt")
        and is_past(row.get("compactedAt"), now, _GRACE)
    ]


def _title(record: dict[str, Any]) -> str:
    thread = record.get("thread") or {}
    return str(
        thread.get("title")
        or thread.get("suggestedName")
        or thread.get("name")
        or record.get("summary")
        or record.get("sessionId")
    )


def _ratio(part: int, whole: int) -> str:
    return f"{part / whole:.1%}" if whole else "n/a"


def _size_line(stats: CompactionStats) -> str:
    raw = _ratio(stats.digest_chars, stats.raw_bytes)
    readable = _ratio(stats.digest_chars, stats.input_chars)
    return (
        f"- Size: {stats.raw_bytes:,} raw bytes → {stats.input_chars:,} readable chars → "
        f"{stats.digest_chars:,} digest chars ({raw} of raw, {readable} of readable)"
    )


def digest_document(
    record: dict[str, Any], digest: Digest, stats: CompactionStats, compacted_at: str
) -> str:
    thread = record.get("thread") or {}
    project = record.get("project") or thread.get("project") or "(unknown)"
    original = record.get("originalPath") or thread.get("file")
    lines = [
        f"# {_title(record)}",
        "",
        f"- Session: {source_of(record)}:{record.get('sessionId')}",
        f"- Project: {project}",
        *([f"- Original path: {original}"] if original else []),
        f"- Archived: {record.get('archivedAt') or '(unknown)'}",
        f"- Compacted: {compacted_at}",
        f"- Model: {stats.model} (effort {stats.effort})",
        _size_line(stats),
        f"- Redactions: {stats.redactions}",
        "",
        "---",
        "",
        digest.markdown.strip(),
        "",
    ]
    return "\n".join(lines)


def stage_digest(transcript: Path, document: str) -> Path:
    staged = transcript.parent / f"{_stem(transcript)}.compact.{secrets.token_hex(8)}.tmp"
    atomic_write_text(staged, document)
    return staged


def _recorded_digests(reg: dict[str, Any]) -> set[str]:
    return {
        sha
        for row in reg.get("archived", [])
        if row.get("compactedAt") and (sha := (row.get("compaction") or {}).get("digestSha256"))
    }


def publish_digest(staged: Path, transcript: Path, reg: dict[str, Any]) -> Path:
    target = digest_path(transcript)
    try:
        os.link(staged, target)
    except FileExistsError:
        existing = target.read_bytes()
        if existing != staged.read_bytes():
            if hashlib.sha256(existing).hexdigest() in _recorded_digests(reg):
                raise RuntimeError(f"{target} already exists — not overwriting") from None
            os.replace(staged, target)
    staged.unlink(missing_ok=True)
    sync_directory(target.parent, follow_symlinks=True)
    return target


def _removal_refusal(
    record: dict[str, Any], transcript: Path, targets: list[Path], archive_root: Path
) -> str | None:
    digest = digest_path(transcript)
    expected = (record.get("compaction") or {}).get("digestSha256")
    if not digest.is_file():
        return f"digest {digest} is missing"
    if not expected or hashlib.sha256(digest.read_bytes()).hexdigest() != expected:
        return f"digest {digest} does not match its recorded hash"
    if not is_transcript(transcript):
        return f"{transcript} is not a transcript"
    if outside := next((t for t in targets if not _under(t, archive_root)), None):
        return f"{outside} is outside the archive root"
    return None


def _original_transcript(record: dict[str, Any], archive_root: Path) -> Path | None:
    found = archive_file(record, archive_root)
    if found is not None:
        return found
    digest = archived_digest(record, archive_root)
    if digest is None:
        return None
    return digest.with_name(digest.name.removesuffix(DIGEST_SUFFIX) + ".jsonl")


def remove_originals(
    record: dict[str, Any], archive_root: Path, report: Callable[[str], None]
) -> int | None:
    session_id = record.get("sessionId")
    transcript = _original_transcript(record, archive_root)
    if transcript is None:
        missing = _missing_reason(record, archive_root)
        report(f"kept originals of {session_id}: {missing}, and no digest was found")
        return None
    alternate = other_form(transcript)
    companions = scanner.companion_paths(source_of(record), transcript)
    others = [p for p in (alternate, *companions) if p is not None and os.path.lexists(p)]
    targets = [*others, *([transcript] if os.path.lexists(transcript) else [])]
    if reason := _removal_refusal(record, transcript, targets, archive_root):
        report(f"kept originals of {session_id}: {reason}")
        return None
    scanner.remove_companions(others)
    if left := [str(p) for p in others if os.path.lexists(p)]:
        report(f"kept the transcript of {session_id}: could not remove {', '.join(left)}")
        return None
    transcript.unlink(missing_ok=True)
    return len(targets)
