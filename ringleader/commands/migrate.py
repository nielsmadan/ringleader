from __future__ import annotations

import argparse
from pathlib import Path

from ..migrate import migrate, repair_registry_archive_paths


def cmd_migrate(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="rl data migrate",
        description="Move a legacy repo-root registry.json/archive/ into "
        "~/.local/share/ringleader (or $XDG_DATA_HOME/ringleader). No-op if state "
        "already lives there.",
    )
    ap.add_argument(
        "old_dir",
        nargs="?",
        default=".",
        help="directory holding the legacy registry.json/archive/ (default: cwd)",
    )
    args = ap.parse_args(argv)

    moved = migrate(Path(args.old_dir))
    for path in moved:
        print(f"moved -> {path}")
    repaired = repair_registry_archive_paths()
    if repaired:
        print(f"repaired {repaired} archive path(s)")
    if not moved and not repaired:
        print("rl-migrate: nothing to move")
    return 0
