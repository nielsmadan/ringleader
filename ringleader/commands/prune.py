from __future__ import annotations

import argparse
import os
import stat
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from .. import (
    archive_paths,
    codex_history,
    exclusions,
    overview,
    projects,
    prune,
    registry,
    scanner,
    stateio,
)
from ..config import (
    announce_delete_gate,
    delete_after_or_never,
    delete_default_notice,
    delete_gate,
    load_config,
)
from ..durations import Duration
from ..paths import archive_root, handoffs_dir
from ..sources.base import NormalizedSession, stat_fingerprint
from . import default_registry


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _label(t: dict[str, Any]) -> str:
    return cast(str, t.get("title") or t.get("suggestedName") or t["sessionId"][:8])


def _project_shim(s: NormalizedSession) -> dict[str, Any]:
    """`projects.filter_by_projects` matches against registry-shaped dicts; a stub
    candidate is a `NormalizedSession` from a live scan, so translate its identity
    fields into the same shape rather than duplicating `matches()`'s logic."""
    return {
        "project": s.cwd,
        "gitProjectLabel": s.git_project_label,
        "gitProjectKey": s.git_project_key,
        "gitRoot": s.git_root,
    }


def _scope_stubs(
    stubs: list[NormalizedSession], selectors: list[str] | None
) -> list[NormalizedSession]:
    pairs = [(s, _project_shim(s)) for s in stubs]
    kept = {
        id(shim) for shim in projects.filter_by_projects([shim for _, shim in pairs], selectors)
    }
    return [s for s, shim in pairs if id(shim) in kept]


def _find_stubs(reg: dict[str, Any], selectors: list[str] | None = None) -> list[NormalizedSession]:
    archived = {registry.identity(row): row for row in reg["archived"]}
    if not archived:
        return []
    scanned = scanner.scan(
        sources=scanner.active_sources(recorded_threads=reg["threads"]),
        cached_threads=reg["threads"],
    )
    candidates = [s for s in scanned if (s.source, s.session_id) in archived]
    scoped = _scope_stubs(candidates, selectors) if selectors else candidates
    stubs = []
    root = archive_root()
    for session in scoped:
        if not session.file:
            continue
        try:
            _stub_archive(Path(session.file), archived[session.source, session.session_id], root)
        except (OSError, RuntimeError) as error:
            _warn(f"skipped {session.session_id}: {error}")
        else:
            stubs.append(session)
    return stubs


def _report_stubs(stubs: list[NormalizedSession]) -> None:
    for s in stubs:
        print(f"  resurrected {s.session_id[:8]}  {s.file}  (transcript recreated after archive)")
    print(f"\n{len(stubs)} resurrected archived transcript(s)")


type CompanionEntry = tuple[Path, os.stat_result]


def _same_contents(path: Path, copy: Path) -> bool:
    with path.open("rb") as live, copy.open("rb") as archived:
        return all(
            chunk == archived.read(len(chunk)) for chunk in iter(lambda: live.read(65536), b"")
        ) and not archived.read(1)


def _verified_entries(live: Path, archived: Path) -> list[CompanionEntry]:
    pending = [(live, archived)]
    checked = []
    while pending:
        path, copy = pending.pop()
        file, backup = path.lstat(), copy.lstat()
        if stat.S_ISDIR(file.st_mode) and stat.S_ISDIR(backup.st_mode):
            pending.extend((child, copy / child.name) for child in path.iterdir())
        elif (
            not stat.S_ISREG(file.st_mode)
            or not stat.S_ISREG(backup.st_mode)
            or file.st_size != backup.st_size
            or not _same_contents(path, copy)
        ):
            raise RuntimeError(f"{path} differs from {copy}")
        checked.append((path, file))
    return checked


def _remove_verified_entries(entries: list[CompanionEntry]) -> None:
    for path, before in reversed(entries):
        current = path.lstat()
        if stat.S_ISDIR(before.st_mode) and os.path.samestat(before, current):
            path.rmdir()
        elif stat.S_ISREG(before.st_mode) and stat_fingerprint(before) == stat_fingerprint(current):
            path.unlink()
        else:
            raise RuntimeError(f"kept changed companion {path}")


def _stub_archive(live: Path, record: dict[str, Any], root: Path) -> Path:
    exclusions.check_record(record)
    archived = archive_paths.archive_file(record, root, recorded_only=True)
    if archived is None or archived.resolve() == live.resolve():
        reason = archive_paths.interrupted_restore_reason(record, None)
        raise RuntimeError(reason or f"kept {live}: no archived transcript could be verified")
    exclusions.check(archived)
    if scanner.codex_archive_is_split(archive_paths.lifecycle_thread(record), archived):
        raise RuntimeError(scanner.CODEX_SPLIT)
    return archived


def _stub_companions(source: str, live: Path, record: dict[str, Any]) -> list[CompanionEntry]:
    root = archive_root()
    archived = _stub_archive(live, record, root)
    entries = []
    for path, copy in scanner.companion_moves(source, live, archived):
        scanner.check_companions((copy,))
        try:
            if not archive_paths.under(copy, root) or copy.resolve() == path.resolve():
                raise RuntimeError("archive copy is not a separate path under the archive root")
            entries.extend(_verified_entries(path, copy))
        except (OSError, RuntimeError) as error:
            raise RuntimeError(
                f"kept {live} and {path}: could not verify an archived copy at {copy} ({error}). "
                "See What archiving does in docs/user/archives-and-retention.md"
            ) from error
    return entries


def _delete_stubs(
    reg: dict[str, Any],
    archived: dict[tuple[str, str], dict[str, Any]],
    stubs: list[NormalizedSession],
) -> int:
    removed = 0
    for s in stubs:
        thread = {"source": s.source, "sessionId": s.session_id, "file": s.file}
        try:
            record = archived.get((s.source, s.session_id))
            if record is None:
                raise RuntimeError(f"kept {s.file}: the session is no longer archived")
            f = scanner.filesystem_path(thread, "prune")
            companions = _stub_companions(s.source, f, record)

            # same order as prune.delete_sessions: deleting first would strand a live
            # entry in the agent's picker, pointing at a transcript that is gone
            def ready(current: dict[str, Any]) -> None:
                for warning in codex_history.References(reg, fresh=True).check(current).require():
                    _warn(warning)

            scanner.hide_for_good(thread, ready)
            _remove_verified_entries(companions)
            f.unlink(missing_ok=True)
        except (OSError, RuntimeError) as e:
            print(f"skipped {s.session_id}: {e}", file=sys.stderr)
            continue
        removed += 1
    return removed


def _prune_archives(
    registry_path: str, candidates: list[dict[str, Any]], stubs: list[NormalizedSession], now: str
) -> tuple[int, int]:
    with stateio.publish_lock():
        reg = registry.load_registry(registry_path)
        archived = {registry.identity(row): row for row in reg["archived"]}
        removed_stubs = _delete_stubs(reg, archived, stubs)
        selected = {registry.identity(row): row for row in candidates}
        unchanged = [row for key, row in archived.items() if selected.get(key) == row]
        purged = prune.purge_archived(reg, unchanged, now, archive_root_path=str(archive_root()))
        registry.commit_registry(registry_path, reg)
    return purged, removed_stubs


def _report_candidates(cands: list[dict[str, Any]], now: str, total: int) -> None:
    cands.sort(
        key=lambda t: overview.age_days(t.get("pruneMetrics", t)["mtime"], now), reverse=True
    )
    for t in cands:
        metrics = t.get("pruneMetrics", t)
        age = round(overview.age_days(metrics["mtime"], now))
        print(
            f"  [{overview.effective_status(t, now)}] {_label(t)} "
            f"({age}d, {overview.human_size(metrics.get('sizeBytes'))}, "
            f"{metrics.get('messageCount') or 0} msgs)  {t.get('project') or ''}"
        )
    print(f"\n{len(cands)} sessions, {overview.human_size(total)}")


def _report_archived(arch: list[dict[str, Any]], now: str, retention: Duration) -> None:
    arch.sort(key=lambda ts: ts.get("archivedAt") or "")
    for ts in arch:
        archived_at = ts.get("archivedAt")
        if not isinstance(archived_at, str):
            continue
        age = round(overview.age_days(archived_at, now))
        print(
            f"  archived {archived_at[:10]}  {ts.get('project') or '(unknown)'}"
            f"  {ts['sessionId'][:8]}  ({age}d, past {retention} retention)"
        )
    print(f"\n{len(arch)} archived session(s) past retention (archive.delete_after={retention})")


def _report_handoffs(handoffs: list[Path], retention: Duration) -> None:
    for path in handoffs:
        print(f"  handoff {path.name}")
    print(f"\n{len(handoffs)} handoff export(s) past retention (archive.delete_after={retention})")


@codex_history.reuse_headers()
def cmd_prune(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl prune")
    ap.add_argument("--registry", default=str(default_registry()))
    ap.add_argument(
        "--project",
        action="append",
        default=None,
        help="repo/dir selector; repeatable — scope the prune",
    )
    ap.add_argument(
        "--older-than",
        type=int,
        default=prune.DEFAULT_OLDER_THAN_DAYS,
        help="minimum age in days (default 7)",
    )
    ap.add_argument(
        "--max-turns",
        type=int,
        default=prune.DEFAULT_MAX_TURNS,
        help="'tiny' message-count ceiling (default 12)",
    )
    ap.add_argument(
        "--delete", action="store_true", help="actually delete (otherwise preview only)"
    )
    args = ap.parse_args(argv)

    now = _now()
    reg = registry.load_registry(args.registry)
    cands = prune.prune_candidates(
        reg,
        now,
        older_than_days=args.older_than,
        max_turns=args.max_turns,
        selected=projects.filter_by_projects(reg["threads"], args.project),
    )

    cfg = load_config()
    gate = delete_gate(
        delete_after_or_never(cfg, _warn), delete_default_notice(), deleting=args.delete
    )
    announce_delete_gate(gate, print, _warn)
    retention = gate.delete_after
    arch = prune.archive_purge_candidates(
        reg,
        now,
        delete_after=retention,
        selected=projects.filter_by_projects(reg.get("archived", []), args.project),
    )

    stubs = _find_stubs(reg, args.project)
    handoffs = (
        []
        if args.project
        else prune.handoff_purge_candidates(handoffs_dir(), time.time(), delete_after=retention)
    )

    if not cands and not arch and not stubs and not handoffs:
        print("nothing to prune")
        return 0

    total = sum(t.get("pruneMetrics", t).get("sizeBytes") or 0 for t in cands)
    if cands:
        _report_candidates(cands, now, total)
    if arch:
        _report_archived(arch, now, retention)
    if stubs:
        _report_stubs(stubs)
    if handoffs:
        _report_handoffs(handoffs, retention)

    if not args.delete:
        print("(preview — re-run with --delete to remove these)")
        return 0

    parts = []
    if cands:
        parts.append(f"delete {len(cands)} sessions ({overview.human_size(total)})")
    if arch:
        parts.append(f"purge {len(arch)} archived")
    if stubs:
        parts.append(f"remove {len(stubs)} resurrected archived transcript(s)")
    if handoffs:
        parts.append(f"remove {len(handoffs)} handoff export(s)")
    try:
        resp = input(f"Proceed to {' and '.join(parts)}? [y/N] ").strip().lower()
    except EOFError:
        resp = ""
    if resp not in ("y", "yes"):
        print("aborted, nothing deleted")
        return 0

    with exclusions.rollout_snapshot(enabled=False):
        deleted = prune.delete_sessions(reg, cands, now)
        purged, removed_stubs = _prune_archives(args.registry, arch, stubs, now)
        removed_handoffs = prune.purge_handoffs(
            handoffs_dir(), handoffs, time.time(), delete_after=retention
        )
    skipped = len(cands) - deleted
    summary = (
        f"deleted {deleted} sessions, skipped {skipped}, purged {purged} archived, "
        f"removed {removed_stubs} resurrected"
    )
    print(f"{summary}, {removed_handoffs} handoff export(s)" if handoffs else summary)
    return 0
