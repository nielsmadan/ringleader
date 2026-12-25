from __future__ import annotations

import argparse
from typing import Any

from .. import contract_io, exclusions, stored_text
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

    def work() -> dict[str, Any]:
        path, excluded = exclusions.configured_file(), exclusions.current()
        stored = (stored_text.forget if args.forget else stored_text.find)(args.registry)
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
    doc = work()
    if doc["file"] is None:
        print(f"no exclusion list — set one with `rl config set {exclusions.SETTING} <file>`")
        return 0
    verb = "removed" if args.forget else "still stored"
    print(f"{doc['file']}: {doc['sessions']} sessions, {doc['paths']} paths")
    print(
        f"{verb}: text of {len(doc['registryText'])} sessions in the registry, "
        f"{doc['indexTranscripts']} transcripts in the analysis index"
    )
    if not args.forget and (doc["registryText"] or doc["indexTranscripts"]):
        print("run `rl data exclusions --forget` to remove it")
    return 0
