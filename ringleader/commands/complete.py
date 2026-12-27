from __future__ import annotations

import argparse
import contextlib
import sys
from datetime import UTC, datetime

from .. import codex_history, harvesting, lifecycle, registry, scanner
from ..paths import archive_root
from ..stateio import publish_lock, sigterm_deferred
from . import default_registry
from . import harvest as harvest_mod


def cmd_complete(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl session complete")
    ap.add_argument("id")
    ap.add_argument("--registry", default=str(default_registry()))
    args = ap.parse_args(argv)

    initial = registry.load_registry(args.registry)
    initial_thread = registry.find_session(initial, args.id)
    if initial_thread is not None:
        try:
            scanner.filesystem_path(initial_thread, "complete")
            codex_history.References(initial).check(initial_thread, archiving=True).require()
        except RuntimeError as error:
            print(f"rl-complete: {error}", file=sys.stderr)
            return 1

    rc, markdown = harvest_mod.prepare_harvest(args.id, args.registry, prog="rl-complete")
    if rc != 0:
        return rc
    if markdown is None:
        print("not completed: nothing was harvested (configure a model with `rl config`)")
        return 0

    harvest_line: str | None = None
    warnings: tuple[str, ...] = ()
    saved = False
    try:
        with publish_lock(), sigterm_deferred():
            try:
                harvested_thread, path = harvesting.save_harvest_unlocked(
                    args.id, args.registry, markdown, now_iso=datetime.now(UTC).isoformat()
                )
            except KeyError:
                print(f"rl-complete: unknown session {args.id}", file=sys.stderr)
                return 1
            harvest_line = f"harvested {harvested_thread['sessionId']} -> {path}"

            reg = registry.load_registry(args.registry)
            thread = registry.find_session(reg, args.id)
            if thread is None or thread.get("decision") != "harvested":
                print("not completed: nothing was harvested (configure a model with `rl config`)")
                return 0
            result = lifecycle.archive_thread(
                reg,
                thread,
                archive_root_path=str(archive_root()),
                now_iso=datetime.now(UTC).isoformat(),
            )
            warnings = result.warnings
            registry.commit_registry(args.registry, reg)
        saved = True
    except codex_history.ForkHistoryError as error:
        print(f"rl-complete: {error}", file=sys.stderr)
        return 1
    finally:
        ctx = contextlib.nullcontext() if saved else contextlib.suppress(OSError)
        with ctx:
            if harvest_line is not None:
                print(harvest_line)
            for warning in warnings:
                print(f"rl-complete: {warning}", file=sys.stderr)
    print(f"completed {args.id} (archived -> {result.path})")
    return 0
