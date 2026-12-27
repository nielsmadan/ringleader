from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from typing import Any

from .. import archive_paths, exclusions, lifecycle, registry, stateio
from ..paths import archive_root
from ..sources.base import IndexUpdate
from . import default_registry


def _archived(reg: dict[str, Any], session_id: str) -> dict[str, Any] | None:
    return registry.find_session(reg, session_id, bucket="archived")


def _recover_or_hint(
    reg: dict[str, Any], selector: str, registry_path: str
) -> tuple[dict[str, Any] | None, str | None]:
    excluded = exclusions.current(registry_path)
    root = archive_root()
    claimed = archive_paths.claimed_archive_paths(reg, root)

    thread = registry.find_session(reg, selector, bucket="threads")
    if thread is not None:
        match = archive_paths.unrecorded_archive_for_thread(
            thread, root, claimed=claimed, excluded=excluded
        )
        if match.excluded:
            raise exclusions.SessionExcluded(f"{selector} is an excluded session")
        if len(match.matches) > 1:
            listed = ", ".join(str(p) for p in match.matches)
            return None, f"ambiguous unrecorded archive for {selector}: {listed}"
        if match.path is None:
            return None, None
        record = archive_paths.archived_record_from_thread(
            thread, match.path, datetime.now(UTC).isoformat()
        )
        if (taken := archive_paths.existing_live(record.get("originalPath"))) is not None:
            return None, f"{taken} already exists — not overwriting"
        with stateio.sigterm_deferred():
            reg["threads"].remove(thread)
            reg.setdefault("archived", []).append(record)
            registry.commit_registry(registry_path, reg)
        return _archived(reg, registry.qualified_id(record)) or record, None

    deleted = registry.find_session(reg, selector, bucket="deleted")
    stored = deleted.get("thread") if isinstance(deleted, dict) else None
    if not isinstance(stored, dict):
        return None, None
    match = archive_paths.unrecorded_archive_for_thread(
        stored, root, claimed=claimed, excluded=excluded
    )
    if match.excluded:
        raise exclusions.SessionExcluded(f"{selector} is an excluded session")
    if not match.matches:
        return None, None
    listed = ", ".join(str(p) for p in match.matches)
    return (
        None,
        (
            f"no archived record for {selector}, but found unrecorded file(s) in archive: "
            f"{listed} — restore by hand (docs/user/archives-and-retention.md → "
            "Restoring an archived session by hand)"
        ),
    )


def report_restored(session_id: str, dest: str, shown: IndexUpdate) -> None:
    print(f"restored {session_id} -> {dest}")
    if shown is IndexUpdate.NO_ENTRY:
        print(
            "  note: restored on disk, but the agent's picker entry could not be "
            "updated (it may have been archived by the agent itself)",
            file=sys.stderr,
        )


def cmd_unarchive(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="rl session unarchive",
        description="Undo `rl session archive`: move the transcript back where it was "
        "so the agent can resume it again, and drop the tombstone.",
    )
    ap.add_argument("id")
    ap.add_argument("--registry", default=str(default_registry()))
    args = ap.parse_args(argv)

    with stateio.publish_lock():
        reg = registry.load_registry(args.registry)
        ts = _archived(reg, args.id)
        if ts is None:
            ts, problem = _recover_or_hint(reg, args.id, args.registry)
            if problem is not None:
                print(f"rl-unarchive: {problem}", file=sys.stderr)
                return 1
            if ts is None:
                print(f"rl-unarchive: no archived session {args.id}", file=sys.stderr)
                return 1

        with stateio.sigterm_deferred():
            try:
                dest, shown = lifecycle.restore(reg, ts)
            except (RuntimeError, OSError) as e:
                print(f"rl-unarchive: {e}", file=sys.stderr)
                return 1
            registry.commit_registry(args.registry, reg)

    report_restored(args.id, dest, shown)
    return 0
