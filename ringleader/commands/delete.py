from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from .. import archive_paths, codex_history, guard_args, paths, registry, scanner
from ..stateio import publish_lock
from . import default_registry


def _now() -> str:
    return datetime.now(UTC).isoformat()


def cmd_delete(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl session delete")
    ap.add_argument("id")
    ap.add_argument("--registry", default=str(default_registry()))
    guard_args.add_guard_args(ap)
    args = ap.parse_args(argv)
    if guard_args.guarded_requested(args):
        from .. import contract_io  # noqa: PLC0415 -- keeps the plain verb off the decision stack

        return contract_io.run_guarded(ap, args, action="delete", verb="delete", rejected=())

    with publish_lock():
        return _delete(args.registry, args.id)


def _delete(registry_path: str, selector: str) -> int:
    reg = registry.load_registry(registry_path)
    t = registry.find_session(reg, selector)
    if t is None:
        print(f"rl-delete: unknown session {selector}", file=sys.stderr)
        return 1
    try:
        f = scanner.filesystem_path(t, "delete")
        archive_paths.check_not_unrecorded_archive(reg, t, paths.archive_root())
        companions = scanner.companion_paths(scanner.source_for_thread(t), f)

        def ready(current: dict[str, object]) -> None:
            for warning in codex_history.References(reg, fresh=True).check(current).require():
                print(f"rl-delete: {warning}", file=sys.stderr)

        scanner.hide_for_good(t, ready)
        if t.get("source") == "codex":
            scanner.unlink_rollouts(companions)
            companions = ()
        f.unlink(missing_ok=True)
        scanner.remove_companions(companions)
    except (RuntimeError, OSError) as e:
        print(f"rl-delete: {e}. Kept the registry entry", file=sys.stderr)
        return 1
    registry.prune_session(reg, selector, _now(), reason="deleted")
    registry.commit_registry(registry_path, reg)
    print(f"deleted {selector}")
    return 0
