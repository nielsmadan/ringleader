from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import codex_history, exclusions, registry, scanner
from .agents import source_of
from .archive_paths import archive_file, interrupted_restore_reason
from .compaction.apply import archived_digest, digest_path
from .compressed import is_zstd, other_form, uncompressed_path
from .paths import archive_root
from .sources.base import IndexUpdate
from .sources.codex import CodexSource, parse_codex_rollout

GRACE_SECONDS = 120


@dataclass(frozen=True)
class ArchiveResult:
    path: str
    warnings: tuple[str, ...] = ()


_SESSION_HEADING = re.compile(r"(?i)^session\s+[0-9a-f-]+\s*[—-]\s*(.+)$")


def _summary_from_file(path: str | None) -> str | None:
    """Derive a one-line tombstone summary from a markdown summary file: the first
    non-empty line, with markdown heading hashes and any 'Session <id> — ' prefix
    stripped. Used as a fallback when the thread has no classified whatItIs."""
    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        s = line.strip().lstrip("#").strip()
        if not s:
            continue
        m = _SESSION_HEADING.match(s)
        return m.group(1).strip() if m else s
    return None


def _same_link(source: Path, destination: Path) -> bool:
    return (
        source.is_file()
        and destination.is_file()
        and not destination.is_symlink()
        and source.samefile(destination)
    )


def _check_rollout_moves(moves: list[tuple[Path, Path]], root: Path) -> None:
    sources = {destination: source for source, destination in moves}
    if len(sources) != len(moves):
        raise RuntimeError("multiple Codex rollouts would land at the same path")
    for source, destination in moves:
        exclusions.check(destination)
        if (
            not destination.is_relative_to(root)
            or destination.parent.resolve() != root.resolve() / destination.relative_to(root).parent
        ):
            raise RuntimeError(f"kept Codex rollouts: {destination} is outside {root}")
        linked = _same_link(source, destination)
        alternate = other_form(destination)
        if os.path.lexists(destination) and not linked:
            raise RuntimeError(f"{destination} already exists — kept the Codex rollouts")
        if (
            alternate is not None
            and os.path.lexists(alternate)
            and not linked
            and (alternate not in sources or not _same_link(sources[alternate], alternate))
        ):
            raise RuntimeError(f"{alternate} already exists — kept the Codex rollouts")
        parent = next(p for p in destination.parents if p.exists())
        if source.stat().st_dev != parent.stat().st_dev:
            raise RuntimeError("Codex rollout parts must be moved on the same filesystem")


def _link_rollouts(moves: list[tuple[Path, Path]]) -> None:
    linked: list[tuple[Path, Path]] = []
    try:
        for source, destination in moves:
            if not _same_link(source, destination):
                os.link(source, destination, follow_symlinks=False)
                linked.append((source, destination))
    except OSError as error:
        for source, destination in reversed(linked):
            if _same_link(source, destination):
                destination.unlink()
        raise RuntimeError(f"cannot hard-link the Codex rollouts: {error}") from error


def archive_thread(  # noqa: PLR0913 -- the summary, index and last look are optional
    reg: dict[str, Any],
    thread: dict[str, Any],
    *,
    archive_root_path: str | Path,
    now_iso: str,
    summary_file: str | None = None,
    index: registry.SessionIndex | None = None,
    last_look: Callable[[dict[str, Any]], str | None] = lambda _thread: None,
) -> ArchiveResult:
    """Move the transcript (+ sidecar/summary) into archive_root and record the tombstone.

    Returns the destination path and warnings. Raises RuntimeError on move-collision or path conflicts
    (the caller decides how to report that to the user)."""
    src = scanner.filesystem_path(thread, "archive")
    slug = (
        thread.get("gitProjectLabel")
        or (Path(thread["project"]).name if thread.get("project") else None)
        or thread.get("source")
        or "unknown"
    )
    root = Path(archive_root_path).resolve()
    dest_dir = root / slug
    dest = dest_dir / src.name
    source = scanner.source_for_thread(thread)
    companions = list(scanner.companion_moves(source, src, dest))
    archived = scanner.codex_archive_parts(thread, dest, root)
    grouped = isinstance(source, CodexSource) and bool(companions or archived)
    moves = [*companions, (src, dest)] if grouped else [(src, dest), *companions]
    moves = [(part, landing) for part, landing in moves if part.exists()]
    if grouped:
        assert isinstance(source, CodexSource)
        source.check_rollout_layout(src, (part for part, _ in companions))
        _check_rollout_moves(moves, root)
    if root.resolve() != archive_root().resolve():
        scanner.codex_archive_parts(thread, dest, archive_root())
    summary_source = Path(summary_file) if summary_file else None
    summary_dest = dest_dir / (src.stem + ".md") if summary_source else None
    summary_already_copied = False
    if not src.exists() and not dest.exists():
        raise RuntimeError(f"{src.name} is missing from both source and archive destination")
    if not grouped and (
        (src.exists() and dest.exists()) or any(c.exists() and d.exists() for c, d in companions)
    ):
        raise RuntimeError(f"{dest_dir} already has {src.name} or its sidecar, aborting")
    if summary_source and summary_source.exists() and summary_dest and summary_dest.exists():
        summary_already_copied = summary_source.read_bytes() == summary_dest.read_bytes()
        if not summary_already_copied:
            raise RuntimeError(f"{summary_dest} already exists, aborting")
    dest_dir.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = []

    def ready(current: dict[str, Any]) -> str | None:
        history = codex_history.References(reg, archive=root, fresh=True).check(
            current, archiving=True
        )
        if reason := last_look(current):
            return reason
        warnings.extend(history.require())
        if grouped:
            _link_rollouts(moves)
        return None

    scanner.hide_for_good(thread, ready)
    if not src.exists():
        warnings.append(f"{src} already gone, recording archive anyway")
    for part, landing in moves:
        if grouped:
            part.unlink()
        else:
            shutil.move(str(part), str(landing))

    summary_path = summary_dest if summary_dest and summary_dest.exists() else None
    if summary_source and summary_source.exists() and summary_dest and not summary_already_copied:
        shutil.copyfile(summary_source, summary_dest)
        summary_path = summary_dest

    summary = thread.get("whatItIs") or _summary_from_file(
        str(summary_path) if summary_path else summary_file
    )
    registry.archive_session(
        reg,
        registry.qualified_id(thread),
        str(dest),
        now_iso,
        summary=summary,
        project=thread.get("gitProjectLabel") or thread.get("project"),
        original_path=str(src),
        index=index,
    )
    if grouped and isinstance(source, CodexSource):
        record = registry.find_session(reg, registry.qualified_id(thread), bucket="archived")
        assert record is not None
        origins = {str(part) for part, _ in moves}
        origins.update(str(source.companion_destination(part, str(src))) for part in archived)
        record["originalRolloutPaths"] = sorted(origins)
    return ArchiveResult(str(dest), tuple(warnings))


def _restore_files(moves: list[tuple[Path, Path]], codex_root: Path | None) -> None:
    if codex_root is not None:
        _check_rollout_moves(moves, codex_root)
        for _, landing in moves:
            landing.parent.mkdir(parents=True, exist_ok=True)
        _link_rollouts(moves)
    else:
        for _, landing in moves[1:]:
            exclusions.check(landing)
            if landing.exists(follow_symlinks=False):
                raise RuntimeError(f"{landing} already exists — not overwriting")
    for part, landing in moves:
        if codex_root is not None:
            part.unlink()
        else:
            landing.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(part), str(landing))


def _check_recorded_rollout_layout(
    source: CodexSource, dest: Path, record: dict[str, Any], thread: dict[str, Any]
) -> None:
    originals = record.get("originalRolloutPaths")
    stamps = thread.get("rolloutStamps")
    if not isinstance(originals, list):
        originals = list(stamps) if isinstance(stamps, dict) and len(stamps) > 1 else []
    if not originals:
        return
    try:
        source.check_rollout_layout(
            dest, (Path(part) for part in originals if isinstance(part, str))
        )
    except RuntimeError as error:
        raise RuntimeError(
            f"{error}. See Restoring an archived session by hand in "
            "docs/user/archives-and-retention.md"
        ) from error


def restore(reg: dict[str, Any], ts: dict[str, Any]) -> tuple[str, IndexUpdate]:
    """Put an archived transcript back and clear its archived record.

    Ordering is deliberately the reverse of archiving: the agent's picker index still
    points at the ORIGINAL path and the update is pinned to it, so the file has to be
    back in place before the index is touched. Archiving has to do the opposite (index
    first — Codex refuses to archive a session whose rollout is already gone), so don't
    "harmonise" the two.

    Returns (restored path, picker outcome). Raises RuntimeError if it can't move."""
    exclusions.check_record(ts)
    session_id = ts["sessionId"]
    root = archive_root()
    if ts.get("compactedAt") and ts.get("originalsRemovedAt"):
        seed = archived_digest(ts, root) or "its digest (missing from the archive)"
        raise RuntimeError(
            f"{session_id} was compacted on {str(ts['compactedAt'])[:10]}; the transcript is "
            f"gone — read {seed}, or `rl resume {session_id}` starts a new session from it"
        )
    original = ts.get("originalPath")
    if not original:
        raise RuntimeError(
            f"{session_id} was archived before ringleader recorded its original path; "
            "move the transcript back by hand (docs/user/archives-and-retention.md → "
            "Restoring an archived session by hand)"
        )
    thread = ts.get("thread") or {
        "sessionId": session_id,
        "source": source_of(ts),
        "file": original,
    }
    scanner.filesystem_path(thread, "unarchive")
    src = archive_file(ts, root) or Path(ts["archivePath"])
    digest = digest_path(src) if ts.get("compactedAt") else None
    dest = Path(original)
    source = scanner.source_for_thread(thread)
    scanner.codex_archive_parts(thread, src, root)
    codex = isinstance(source, CodexSource) and parse_codex_rollout(src) is not None
    if codex:
        assert isinstance(source, CodexSource)
        _check_recorded_rollout_layout(source, dest, ts, thread)
        dest = uncompressed_path(dest)
        if is_zstd(src):
            dest = dest.with_name(dest.name + ".zst")
    companions = scanner.companion_moves(source, src, dest)
    same_link = codex and _same_link(src, dest)
    grouped = codex and (bool(companions) or same_link)
    considered = (dest, other_form(dest))
    if (taken := next((p for p in considered if p and p.exists()), None)) and not grouped:
        reason = interrupted_restore_reason(ts, archive_file(ts, root, recorded_only=True))
        raise RuntimeError(f"{taken} already exists — {reason or 'not overwriting'}")
    if not src.is_file():
        raise RuntimeError(f"archived transcript is gone: {src}")

    exclusions.check(src)
    scanner.check_companions(scanner.companion_paths(source, src))
    moves = [*companions, (src, dest)] if grouped else [(src, dest), *companions]
    if isinstance(source, CodexSource):
        source.check_restore_picker(session_id, dest, (landing for _, landing in moves))
    _restore_files(moves, source.root if grouped and isinstance(source, CodexSource) else None)

    shown = scanner.show_in_picker(thread, str(dest))
    # The workspace may have moved while this session sat in the archive, in which case
    # its registry project is already the new path but the agent's index is not.
    project = thread.get("project")
    if project:
        scanner.rebind_workspace(thread, str(dest), project)

    if digest is not None:
        registry.clear_compaction(reg, registry.qualified_id(ts))
        digest.unlink(missing_ok=True)
    registry.restore_session(reg, registry.qualified_id(ts), str(dest))
    if ts.get("thread"):
        # belt and braces: `archive_session` strips the finish mark before storing, but
        # a record archived by an earlier build still carries it
        restored = registry.without_finish_mark(ts["thread"])
        restored["file"] = str(dest)
        reg["threads"].append(restored)
    return str(dest), shown


def mtime(path: str) -> float | None:
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def due(
    reg: dict[str, Any], now: float, *, grace_seconds: int = GRACE_SECONDS
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    excluded = exclusions.current()
    for t in reg.get("threads", []):
        if not t.get("finishOnExit") or excluded.covers_record(t):
            continue
        try:
            path = scanner.filesystem_path(t, "sweep")
        except RuntimeError:
            out.append(t)
            continue
        m = mtime(str(path))
        # a transcript already gone is still due: archive_thread records it either way
        if m is None or now - m >= grace_seconds:
            out.append(t)
    return out
