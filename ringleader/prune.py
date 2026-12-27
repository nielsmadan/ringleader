from __future__ import annotations

import contextlib
import os
import shutil
import stat
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import codex_history, exclusions, overview, paths, registry, revalidate, scanner
from .archive_paths import (
    check_not_unrecorded_archive,
    interrupted_restore_reason,
    lifecycle_thread,
)
from .batch import Txn, apply_batch, no_presence, run_batch
from .compaction.apply import archive_deletion_target, digest_path, staged_temps
from .compressed import is_transcript, prefer_plain
from .durations import Duration, cutoff, is_past
from .progress import CancelCheck, never_cancelled
from .revalidate import PresenceProbe
from .sources.base import iso_mtime, stat_fingerprint
from .sources.codex import (
    CodexSource,
    RolloutInventory,
    _message_stats,
    parse_codex_rollout,
)

DEFAULT_OLDER_THAN_DAYS = 7
DEFAULT_MAX_TURNS = 12
DELETE_BATCH = 25

type SkipHandler = Callable[[dict[str, Any], str], None]
type Guard = Callable[[dict[str, Any], PresenceProbe], str | None]


@exclusions.rollout_snapshot()
def prune_candidates(  # noqa: PLR0913 -- selection and snapshot options are independent
    reg: dict[str, Any],
    now_iso: str,
    *,
    older_than_days: int = DEFAULT_OLDER_THAN_DAYS,
    max_turns: int = DEFAULT_MAX_TURNS,
    codex_groups: RolloutInventory | None = None,
    check_history: bool = True,
    selected: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    excluded = exclusions.current()
    groups = codex_groups if codex_groups is not None else RolloutInventory()
    history = codex_history.References(reg, groups)
    for t in reg["threads"] if selected is None else selected:
        if t.get("decision") in ("keep", "harvested") or excluded.covers_record(t):
            continue
        if overview.age_days(t["mtime"], now_iso) < older_than_days:
            continue
        # Tininess is message-count-driven, not byte-driven: sources differ wildly in
        # bytes-per-message (Codex transcripts embed full request/response payloads),
        # so byte size stays displayed but no longer gates eligibility.
        small = (t.get("messageCount") or 0) < max_turns
        if not small:
            continue
        source = scanner.source_for_thread(t) if t.get("source") == "codex" else None
        if not isinstance(source, CodexSource) or not parse_codex_rollout(
            Path(t.get("file") or "")
        ):
            out.append(t)
            continue
        try:
            parts = groups(source.root).get(t["sessionId"], [])
            stats = _prune_rollouts(t, parts, source.root, excluded)
            if (
                stats is not None
                and overview.age_days(stats["mtime"], now_iso) >= older_than_days
                and stats["messageCount"] < max_turns
                and (not check_history or history.allows(t, _warn))
            ):
                out.append({**t, "pruneMetrics": stats})
        except (OSError, RuntimeError) as error:
            _warn(f"skipped {t['sessionId']}: {error}")
    return out


def _rollout_stamps(parts: Sequence[Path]) -> dict[str, str]:
    return {str(path): stat_fingerprint(path.stat()) for path in parts}


def _prune_rollouts(
    thread: dict[str, Any], parts: list[Path], root: Path, excluded: exclusions.Exclusions
) -> dict[str, Any] | None:
    if not parts:
        return None
    if len(parts) == 1 and str(parts[0]) == thread.get("file"):
        path = parts[0]
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or not os.access(path, os.R_OK):
            raise RuntimeError(f"kept Codex rollouts: {path} is unreadable or outside {root}")
        stats = {path: st}
    else:
        scanner.check_rollout_paths(parts, root, excluded=excluded)
        stats = {path: path.stat() for path in parts}
    stamps = {str(path): stat_fingerprint(st) for path, st in stats.items()}
    known = thread.get("rolloutStamps")
    if (known is not None or len(parts) > 1) and stamps != known:
        raise RuntimeError(
            "Codex rollouts changed since the scan. Run `rl session refresh` and retry"
        )
    logical = parts if len(parts) == 1 else prefer_plain(parts)
    return {
        "mtime": iso_mtime(max(stats.values(), key=lambda st: st.st_mtime_ns)),
        "sizeBytes": sum(stats[p].st_size for p in logical),
        "messageCount": sum(_message_stats(p)[2] for p in logical)
        if len(logical) > 1
        else thread["messageCount"],
    }


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _disk_reason(candidate: dict[str, Any], file: Path) -> str | None:
    stamp = revalidate.content_stamp(candidate.get("fileFingerprint"))
    if stamp is None:
        return revalidate.NO_STAMP
    try:
        st = file.stat()
    except FileNotFoundError:
        return None
    return None if (st.st_size, st.st_mtime_ns) == stamp else "session changed since selection"


def _delete_candidate(
    txn: Txn,
    candidate: dict[str, Any],
    now_iso: str,
    *,
    guard: Guard | None,
    skip: Callable[[str], bool],
) -> bool:
    thread = txn.index.find(registry.qualified_id(candidate))
    fields = ("decision", "file", "sourceRef", "mtime", "messageCount", "project")
    if thread is None:
        return skip("session changed since selection")
    try:
        file = scanner.filesystem_path(thread, "prune")
        if thread.get("decision") in {"keep", "harvested"} or any(
            thread.get(field) != candidate.get(field) for field in fields
        ):
            return skip("session changed since selection")
        if changed := _disk_reason(candidate, file):
            return skip(changed)
        check_not_unrecorded_archive(txn.reg, thread, paths.archive_root())
        reason = guard(thread, txn.live) if guard is not None else None
        if reason:
            return skip(reason)
        companions = scanner.companion_paths(scanner.source_for_thread(thread), file)
        planned = candidate.get("rolloutStamps")
        if (planned is not None or (companions and thread.get("source") == "codex")) and (
            planned != thread.get("rolloutStamps")
            or planned != _rollout_stamps((file, *companions))
        ):
            return skip(
                "Codex rollouts changed since selection. Run `rl session refresh` and retry"
            )

        def ready(current: dict[str, Any]) -> str | None:
            check = codex_history.References(txn.reg, fresh=True).check(current)
            if reason := _disk_reason(candidate, file):
                return reason
            if planned is not None and planned != _rollout_stamps((file, *companions)):
                return "Codex rollouts changed since selection. Run `rl session refresh` and retry"
            for warning in check.require():
                _warn(warning)
            return None

        scanner.hide_for_good(thread, ready)
        if thread.get("source") == "codex":
            scanner.unlink_rollouts(companions)
            companions = ()
        file.unlink(missing_ok=True)
        scanner.remove_companions(companions)
    except (RuntimeError, OSError) as error:
        return skip(str(error))
    registry.prune_session(txn.reg, registry.qualified_id(thread), now_iso, index=txn.index)
    return True


def _delete_batch(  # noqa: PLR0913 -- one batch's shared state, passed down
    reg: dict[str, Any],
    batch: Sequence[dict[str, Any]],
    now_iso: str,
    *,
    report: Callable[[str], None],
    guard: Guard | None,
    presence: PresenceProbe,
    on_skip: SkipHandler | None,
) -> int:
    def skip(candidate: dict[str, Any], reason: str) -> bool:
        if on_skip is not None:
            on_skip(candidate, reason)
        else:
            report(f"skipped {candidate.get('sessionId')}: {reason}")
        return False

    def act(txn: Txn, candidate: dict[str, Any]) -> bool:
        return _delete_candidate(
            txn, candidate, now_iso, guard=guard, skip=lambda reason: skip(candidate, reason)
        )

    if isinstance(reg, registry.Registry) and reg.path is not None:
        run = run_batch(reg.path, batch, act, presence=presence, publish=True)
        if run.error is not None:
            raise run.error
        if run.committed is not None:
            reg.adopt(run.committed)
        ran, stopped = run.ran, None
    else:
        applied = apply_batch(reg, batch, act, presence=presence)
        ran, stopped = applied.ran, applied.stopped
    for candidate, result in ran:
        if isinstance(result, Exception):
            skip(candidate, str(result))
    if stopped is not None:
        raise stopped
    return sum(result is True for _, result in ran)


def delete_sessions(  # noqa: PLR0913 -- injection points the suite drives
    reg: dict[str, Any],
    candidates: Sequence[dict[str, Any]],
    now_iso: str,
    *,
    report: Callable[[str], None] = _warn,
    cancelled: CancelCheck = never_cancelled,
    progress: Callable[[int, int], None] | None = None,
    guard: Guard | None = None,
    presence: PresenceProbe = no_presence,
    batch_size: int = DELETE_BATCH,
    on_skip: SkipHandler | None = None,
) -> int:
    if batch_size < 1:
        raise ValueError(f"batch_size must be at least 1, not {batch_size}")
    deleted = done = 0
    for start in range(0, len(candidates), batch_size):
        if cancelled():
            break
        batch = candidates[start : start + batch_size]
        deleted += _delete_batch(
            reg,
            batch,
            now_iso,
            report=report,
            guard=guard,
            presence=presence,
            on_skip=on_skip,
        )
        done += len(batch)
        if progress is not None:
            progress(done, len(candidates))
    return deleted


def archive_purge_candidates(
    reg: dict[str, Any],
    now_iso: str,
    *,
    delete_after: Duration,
    archive: Path | None = None,
    selected: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if delete_after.never:
        return []
    now = overview.parse_instant(now_iso)
    excluded = exclusions.current()
    history = codex_history.References(reg, archive=archive)
    return [
        ts
        for ts in (reg.get("archived", []) if selected is None else selected)
        if is_past(ts.get("archivedAt"), now, delete_after)
        and not excluded.covers_record(ts)
        and history.allows(lifecycle_thread(ts), _warn)
    ]


def purge_archived(
    reg: dict[str, Any],
    candidates: list[dict[str, Any]],
    now_iso: str,
    *,
    archive_root_path: str,
    report: Callable[[str], None] = _warn,
) -> int:
    root = Path(archive_root_path).resolve()
    index = registry.SessionIndex(reg)
    purged = 0
    for ts in candidates:
        archive_path = ts.get("archivePath")
        if archive_path:
            thread = lifecycle_thread(ts)
            try:
                exclusions.check_record(ts)
                scanner.filesystem_path(thread, "purge")
                target = archive_deletion_target(ts, root, reg)
                present = target if target is not None and target.is_file() else None
                if reason := interrupted_restore_reason(ts, present):
                    raise RuntimeError(reason)
                rp = (target or Path(archive_path)).resolve()
                # The registry is hand-editable, so confine deletes to the archive.
                if not rp.is_relative_to(root) or not is_transcript(rp) or rp.is_dir():
                    raise RuntimeError(f"{archive_path} is not an archive-root .jsonl transcript")
                exclusions.check(rp)
                companions = scanner.companion_paths(thread.get("source"), rp)
                scanner.check_companions(companions)
                transcripts = (rp, *companions)
                if thread.get("source") == "codex":
                    scanner.codex_archive_parts(thread, rp, root)
                    if scanner.codex_archive_is_split(thread, rp):
                        raise RuntimeError(scanner.CODEX_SPLIT)
                    for warning in (
                        codex_history.References(reg, archive=root, fresh=True)
                        .check(thread)
                        .require()
                    ):
                        report(warning)
                    scanner.unlink_rollouts((*companions, rp))
                    transcripts = ()
            except (OSError, RuntimeError) as error:
                report(f"skipped archived {ts['sessionId']}: {error}")
                continue
            # Best-effort per artifact so one undeletable file can't strand the tombstone.
            compacted = (digest_path(rp), *staged_temps(rp))
            for target in (*transcripts, rp.with_suffix(".md"), *compacted):
                with contextlib.suppress(OSError):
                    if target.is_dir() and not target.is_symlink():
                        shutil.rmtree(target, ignore_errors=True)  # <id>/ sidecar dir
                    else:
                        target.unlink(missing_ok=True)  # <id>.jsonl / <id>.md
            with contextlib.suppress(OSError):
                rp.parent.rmdir()  # drop the slug dir only if it is now empty
        registry.purge_archived_session(reg, registry.qualified_id(ts), now_iso, index=index)
        purged += 1
    return purged


def _expired_handoff(
    directory: Path, path: Path, now_epoch: float, *, delete_after: Duration
) -> bool:
    limit = cutoff(datetime.fromtimestamp(now_epoch, UTC), delete_after)
    if limit is None or path.parent != directory or path.suffix != ".md":
        return False
    if exclusions.current().covers(path):
        return False
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_mtime < limit.timestamp()


def handoff_purge_candidates(
    directory: Path, now_epoch: float, *, delete_after: Duration
) -> list[Path]:
    if delete_after.never:
        return []
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    return [
        path
        for path in entries
        if _expired_handoff(directory, path, now_epoch, delete_after=delete_after)
    ]


def purge_handoffs(
    directory: Path,
    candidates: Sequence[Path],
    now_epoch: float,
    *,
    delete_after: Duration,
    report: Callable[[str], None] = _warn,
) -> int:
    purged = 0
    for path in candidates:
        if not _expired_handoff(directory, path, now_epoch, delete_after=delete_after):
            continue
        try:
            path.unlink()
        except OSError as error:
            report(f"skipped handoff {path.name}: {error}")
            continue
        purged += 1
    return purged
