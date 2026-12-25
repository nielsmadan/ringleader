from __future__ import annotations

import argparse
import sys
from typing import Any

from .. import contract_io, exclusions, stored_text
from ..analysis import store
from . import default_registry


def cmd_exclusions(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="rl data exclusions",
        description="Show the exclusion list in use, and what ringleader still stores about "
        "the sessions on it. Never opens a session.",
    )
    ap.add_argument(
        "--forget",
        action="store_true",
        help="remove their stored titles, prompts and summaries, and their analysis",
    )
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--registry", default=str(default_registry()))
    args = ap.parse_args(argv)

    scrubbed = 0

    def work() -> dict[str, Any]:
        nonlocal scrubbed
        path, excluded = exclusions.configured_file(), exclusions.current()
        stored = (stored_text.forget if args.forget else stored_text.find)(args.registry)
        scrubbed = stored.scrubbed_indexes
        return {
            "version": 1,
            "kind": "session_exclusions",
            "file": None if path is None else str(path),
            "sessions": len(excluded.sessions),
            "paths": len(excluded.paths),
            "forgotten": args.forget,
            "registryText": list(stored.registry_ids),
            "indexTranscripts": stored.index_transcripts,
        }

    if args.json:
        return contract_io.run_json(work)
    try:
        doc = work()
    except store.IndexUnavailable as error:
        print(f"rl: {error}", file=sys.stderr)
        return 1
    if doc["file"] is None:
        if args.forget and scrubbed:
            noun = "file" if scrubbed == 1 else "files"
            print(
                f"scrubbed {scrubbed} analysis index {noun} (VACUUM and WAL truncation succeeded)"
            )
        print(f"no exclusion list — set one with `rl config set {exclusions.SETTING} <file>`")
        return 0
    verb = "removed" if args.forget else "still stored"
    print(f"{doc['file']}: {doc['sessions']} sessions, {doc['paths']} paths")
    print(
        f"{verb}: text of {len(doc['registryText'])} sessions in the registry, "
        f"{doc['indexTranscripts']} transcripts in the analysis index"
    )
    if args.forget and scrubbed:
        noun = "file" if scrubbed == 1 else "files"
        print(f"scrubbed {scrubbed} analysis index {noun} (VACUUM and WAL truncation succeeded)")
    if not args.forget and (doc["registryText"] or doc["indexTranscripts"]):
        print("run `rl data exclusions --forget` to remove it")
    return 0
