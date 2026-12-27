from __future__ import annotations

import glob
import hashlib
import os
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from .. import codex_history, exclusions, scanner
from ..agents import source_of
from ..archive_paths import (
    archive_file,
    claimed_archive_paths,
    interrupted_restore_reason,
    lifecycle_thread,
    recorded_locations,
    resolved_uncompressed,
    session_glob,
    session_transcripts,
    under,
)
from ..compressed import is_transcript, other_form, prefer_plain, uncompressed_path
from ..durations import Duration, is_past
from ..overview import parse_instant
from ..stateio import atomic_write_text, sync_directory
from .render import RENDER_VERSION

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


def digest_path(transcript: Path) -> Path:
    return transcript.parent / (_stem(transcript) + DIGEST_SUFFIX)


def document_sha256(document: str) -> str:
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def staged_temps(transcript: Path) -> list[Path]:
    stem = glob.escape(_stem(transcript))
    parent = glob.escape(str(transcript.parent))
    patterns = (f"{parent}/{stem}.compact.*.tmp", f"{parent}/.{stem}.compact.*.tmp")
    return sorted({Path(match) for pattern in patterns for match in glob.glob(pattern)})


def _digest_beside(transcript: Path) -> Path | None:
    found = digest_path(transcript)
    return found if found.is_file() else None


def recorded_digest(record: dict[str, Any], archive_root: Path) -> Path | None:
    located = [d for d in map(digest_path, recorded_locations(record, archive_root)) if d.is_file()]
    return located[0] if located else None


def archived_digest(record: dict[str, Any], archive_root: Path) -> Path | None:
    removed = bool(record.get("originalsRemovedAt"))
    if not removed and (transcript := archive_file(record, archive_root)) is not None:
        return _digest_beside(transcript)
    if (located := recorded_digest(record, archive_root)) is not None:
        return located
    if removed and (transcript := archive_file(record, archive_root)) is not None:
        return _digest_beside(transcript)
    matches = session_glob(record, archive_root, DIGEST_SUFFIX)
    return matches[0] if len(matches) == 1 else None


def transcript_beside_digest(record: dict[str, Any], digest: Path) -> Path:
    stem = digest.name.removesuffix(DIGEST_SUFFIX)
    recorded = record.get("archivePath")
    name = Path(recorded).name if recorded else ""
    if name and uncompressed_path(Path(name)).stem == stem:
        return digest.with_name(name)
    return digest.with_name(stem + ".jsonl")


def _missing_reason(record: dict[str, Any], archive_root: Path) -> str:
    forms = {uncompressed_path(m) for m in session_transcripts(record, archive_root)}
    if len(forms) > 1:
        return f"ambiguous archived transcript: {len(forms)} matches under the archive"
    return "archived transcript not found under the archive"


def _skip_reason(record: dict[str, Any], archive_root: Path) -> str | None:
    source = scanner.source_for_thread(lifecycle_thread(record))
    if source is None or "filesystem_lifecycle" not in source.capabilities:
        return f"unsupported source: {source_of(record)} has no filesystem transcript lifecycle"
    if not record.get("archivePath"):
        return "no recorded archivePath, so purge could not delete its files"
    found = archive_file(record, archive_root)
    if found is None:
        return _missing_reason(record, archive_root)
    try:
        _check_codex_compaction(record, found, archive_root)
    except (RuntimeError, OSError) as error:
        return str(error)
    return None


def _check_codex_compaction(record: dict[str, Any], transcript: Path, root: Path) -> None:
    thread = lifecycle_thread(record)
    if scanner.codex_archive_is_split(thread, transcript):
        raise RuntimeError(scanner.CODEX_SPLIT)
    parts = scanner.codex_archive_parts(thread, transcript, root)
    if len({uncompressed_path(p) for p in parts}) > 1:
        raise RuntimeError("compaction requires one Codex rollout. Kept all parts")


def _recorded_refusal(record: dict[str, Any]) -> str | None:
    skipped = record.get("compactionSkipped")
    if not isinstance(skipped, dict) or skipped.get("renderVersion") != RENDER_VERSION:
        return None
    return (
        f"refused when rendered on {str(skipped.get('at'))[:10]} ({skipped.get('reason')}); "
        "retried after a renderer change"
    )


def compaction_candidates(
    reg: dict[str, Any], now: datetime, policy: RetentionPolicy, archive_root: Path
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    excluded = exclusions.current()
    due = [
        row
        for row in reg.get("archived", [])
        if not excluded.covers_record(row)
        and not row.get("compactedAt")
        and is_past(row.get("archivedAt"), now, policy.compact_after)
        and not is_past(row.get("archivedAt"), now, policy.delete_after)
    ]
    reasons = [(row, _recorded_refusal(row) or _skip_reason(row, archive_root)) for row in due]
    eligible = [row for row, reason in reasons if reason is None]
    eligible.sort(key=lambda row: parse_instant(row["archivedAt"]))
    skipped = [(row, reason) for row, reason in reasons if reason is not None]
    return eligible, skipped


def grace_expired(
    reg: dict[str, Any],
    now: datetime,
    archive_root: Path,
    *,
    selected: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    excluded = exclusions.current()
    return [
        row
        for row in (reg.get("archived", []) if selected is None else selected)
        if not excluded.covers_record(row)
        and row.get("compactedAt")
        and not row.get("originalsRemovedAt")
        and is_past(row.get("compactedAt"), now, _GRACE)
    ]


def _named_title(record: dict[str, Any]) -> str | None:
    thread = record.get("thread") or {}
    named = (
        thread.get("title")
        or thread.get("suggestedName")
        or thread.get("name")
        or record.get("summary")
    )
    return str(named) if named else None


def record_title(record: dict[str, Any]) -> str:
    return _named_title(record) or str(record.get("sessionId"))[:8]


def ratio(part: int, whole: int) -> str:
    return f"{part / whole:.1%}" if whole else "n/a"


def _size_line(stats: CompactionStats) -> str:
    raw = ratio(stats.digest_chars, stats.raw_bytes)
    readable = ratio(stats.digest_chars, stats.input_chars)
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
        f"# {_named_title(record) or record.get('sessionId')}",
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
    if outside := next((t for t in targets if not under(t, archive_root)), None):
        return f"{outside} is outside the archive root"
    return None


def archive_deletion_target(record: dict[str, Any], root: Path, reg: dict[str, Any]) -> Path | None:
    if found := archive_file(record, root, recorded_only=True):
        return found
    if digest := recorded_digest(record, root):
        return transcript_beside_digest(record, digest)
    matches = prefer_plain([p for p in session_transcripts(record, root) if p.is_file()])
    for digest in session_glob(record, root, DIGEST_SUFFIX):
        if digest.is_file():
            matches.append(transcript_beside_digest(record, digest))
    if not matches:
        return None
    places = {resolved_uncompressed(path) for path in matches}
    buckets = ("threads", "archived", "deleted")
    others = [row for bucket in buckets for row in reg.get(bucket, ()) if row is not record]
    claims = {"archived": [row for row in others if row.get("archivePath")]}
    duplicate_id = any(row["sessionId"] == record["sessionId"] for row in others)
    if len(places) != 1 or duplicate_id or places & claimed_archive_paths(claims, root):
        raise RuntimeError(f"ambiguous archive lookup for {record['sessionId']}; kept {matches[0]}")
    return matches[0]


def remove_originals(
    record: dict[str, Any],
    archive_root: Path,
    report: Callable[[str], None],
    *,
    reg: dict[str, Any] | None = None,
) -> int | None:
    exclusions.check_record(record)
    session_id = record.get("sessionId")
    transcript = archive_deletion_target(record, archive_root, reg or {})
    if reason := interrupted_restore_reason(
        record, transcript if transcript is not None and transcript.is_file() else None
    ):
        report(f"kept originals of {session_id}: {reason}")
        return None
    if transcript is None:
        missing = _missing_reason(record, archive_root)
        report(f"kept originals of {session_id}: {missing}, and no digest was found")
        return None
    _check_codex_compaction(record, transcript, archive_root)
    alternate = other_form(transcript)
    companions = scanner.companion_paths(source_of(record), transcript)
    exclusions.check(transcript)
    scanner.check_companions(companions)
    others = [p for p in (alternate, *companions) if p is not None and os.path.lexists(p)]
    targets = [*others, *([transcript] if os.path.lexists(transcript) else [])]
    if reason := _removal_refusal(record, transcript, targets, archive_root):
        report(f"kept originals of {session_id}: {reason}")
        return None
    try:
        for warning in (
            codex_history.References(reg or {}, archive=archive_root, fresh=True)
            .check(lifecycle_thread(record))
            .require()
        ):
            report(warning)
    except codex_history.ForkHistoryError as error:
        report(f"kept originals of {session_id}: {error}")
        return None
    scanner.remove_companions(others)
    if left := [str(p) for p in others if os.path.lexists(p)]:
        report(f"kept the transcript of {session_id}: could not remove {', '.join(left)}")
        return None
    transcript.unlink(missing_ok=True)
    return len(targets)
