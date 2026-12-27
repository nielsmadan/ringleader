from __future__ import annotations

import argparse
import contextlib
import sys
from datetime import UTC, datetime
from pathlib import Path

from .. import archive_paths, codex_history, exclusions, guard_args, lifecycle, registry
from ..paths import archive_root
from ..stateio import publish_lock, sigterm_deferred
from . import default_registry


@codex_history.reuse_headers()
def cmd_archive(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl session archive")
    ap.add_argument("id")
    ap.add_argument("more_ids", metavar="id", nargs="*")
    ap.add_argument("--registry", default=str(default_registry()))
    ap.add_argument("--archive-root", default=None)
    ap.add_argument(
        "--summary-file",
        default=None,
        help="markdown summary to store next to the archived transcript",
    )
    guard_args.add_guard_args(ap)
    args = ap.parse_args(argv)
    if args.more_ids:
        if guard_args.guarded_requested(args) or args.summary_file is not None:
            ap.error("guarded archive and --summary-file require one session ID")
        reg = registry.load_registry(args.registry)
        threads = {}
        selectors = {}
        root = Path(args.archive_root) if args.archive_root is not None else archive_root()
        for selector in (args.id, *args.more_ids):
            thread = registry.find_session(reg, selector)
            if thread is None:
                archived = registry.find_session(reg, selector, bucket="archived")
                if archived and (
                    file := archive_paths.archive_file(archived, root, recorded_only=True)
                ):
                    exclusions.check_record(archived)
                    exclusions.check(file)
                    continue
                print(f"rl-archive: unknown session {selector}", file=sys.stderr)
                return 1
            key = registry.qualified_id(thread)
            threads[key] = thread
            selectors[key] = selector
        return max(
            (
                _archive(args, selectors[registry.qualified_id(thread)])
                for thread in codex_history.archive_order(reg, list(threads.values()))
            ),
            default=0,
        )
    if guard_args.guarded_requested(args):
        from .. import contract_io  # noqa: PLC0415 -- keeps the plain verb off the decision stack

        return contract_io.run_guarded(
            ap, args, action="archive", verb="archive", rejected=("archive_root", "summary_file")
        )

    return _archive(args, args.id)


def _archive(args: argparse.Namespace, selector: str) -> int:
    warnings: tuple[str, ...] = ()
    saved = False
    try:
        with publish_lock(), sigterm_deferred():
            reg = registry.load_registry(args.registry)
            t = registry.find_session(reg, selector)
            if t is None:
                print(f"rl-archive: unknown session {selector}", file=sys.stderr)
                return 1

            try:
                result = lifecycle.archive_thread(
                    reg,
                    t,
                    archive_root_path=str(archive_root())
                    if args.archive_root is None
                    else args.archive_root,
                    now_iso=datetime.now(UTC).isoformat(),
                    summary_file=args.summary_file,
                )
            except (RuntimeError, OSError) as e:
                print(f"rl-archive: {e}", file=sys.stderr)
                return 1

            warnings = result.warnings
            registry.commit_registry(args.registry, reg)
            saved = True
    finally:
        if warnings:
            ctx = contextlib.nullcontext() if saved else contextlib.suppress(OSError)
            with ctx:
                for warning in warnings:
                    print(f"rl-archive: {warning}", file=sys.stderr)
    dest = result.path
    summary_path = Path(dest).with_suffix(".md")
    extra = f" (+summary {summary_path.name})" if summary_path.exists() else ""
    print(f"archived {selector} -> {dest}{extra}")
    return 0
