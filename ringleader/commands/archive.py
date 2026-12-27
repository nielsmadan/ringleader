from __future__ import annotations

import argparse
import contextlib
import sys
from datetime import UTC, datetime
from pathlib import Path

from .. import guard_args, lifecycle, registry
from ..paths import archive_root
from ..stateio import publish_lock, sigterm_deferred
from . import default_registry


def cmd_archive(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl session archive")
    ap.add_argument("id")
    ap.add_argument("--registry", default=str(default_registry()))
    ap.add_argument("--archive-root", default=None)
    ap.add_argument(
        "--summary-file",
        default=None,
        help="markdown summary to store next to the archived transcript",
    )
    guard_args.add_guard_args(ap)
    args = ap.parse_args(argv)
    if guard_args.guarded_requested(args):
        from .. import contract_io  # noqa: PLC0415 -- keeps the plain verb off the decision stack

        return contract_io.run_guarded(
            ap, args, action="archive", verb="archive", rejected=("archive_root", "summary_file")
        )

    warnings: tuple[str, ...] = ()
    saved = False
    try:
        with publish_lock(), sigterm_deferred():
            reg = registry.load_registry(args.registry)
            t = registry.find_session(reg, args.id)
            if t is None:
                print(f"rl-archive: unknown session {args.id}", file=sys.stderr)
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
    print(f"archived {args.id} -> {dest}{extra}")
    return 0
