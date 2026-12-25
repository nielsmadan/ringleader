from __future__ import annotations

import argparse
import sys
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
        doc: dict[str, Any] = {
            "version": 1,
            "kind": "session_exclusions",
            "file": None if path is None else str(path),
            "sessions": len(excluded.sessions),
            "paths": len(excluded.paths),
            "forgotten": args.forget,
            "registryText": list(stored.registry_ids),
            "indexTranscripts": stored.index_transcripts,
        }
        if args.forget:
            doc["remainingIndexTranscripts"] = stored.remaining_index_transcripts
            doc["scrubbedIndexes"] = list(stored.scrubbed_indexes)
            doc["removedSidecars"] = list(stored.removed_sidecars)
            doc["failedIndexes"] = [
                {"path": item.path, "error": item.error} for item in stored.failed_indexes
            ]
        elif stored.failed_indexes:
            doc["failedIndexes"] = [
                {"path": item.path, "error": item.error} for item in stored.failed_indexes
            ]
        return doc

    if args.json:
        emitted: list[dict[str, Any]] = []

        def run() -> dict[str, Any]:
            result = work()
            emitted.append(result)
            return result

        code = contract_io.run_json(run)
        if code != 0:
            return code
        return 1 if emitted and emitted[0].get("failedIndexes") else 0
    doc = work()
    failed = doc.get("failedIndexes", [])
    scrubbed = doc.get("scrubbedIndexes", [])
    sidecars = doc.get("removedSidecars", [])
    remaining = doc.get("remainingIndexTranscripts", 0)
    if doc["file"] is None:
        print(f"no exclusion list — set one with `rl config set {exclusions.SETTING} <file>`")
    else:
        verb = "removed" if args.forget else "still stored"
        print(f"{doc['file']}: {doc['sessions']} sessions, {doc['paths']} paths")
        print(
            f"{verb}: text of {len(doc['registryText'])} sessions in the registry, "
            f"{doc['indexTranscripts']} transcripts in the analysis index"
        )
        if args.forget and remaining:
            print(f"not removed: {remaining} transcripts in the analysis index", file=sys.stderr)
        if not args.forget and (doc["registryText"] or doc["indexTranscripts"]):
            print("run `rl data exclusions --forget` to remove it")
    if args.forget:
        for index_path in scrubbed:
            print(f"scrubbed analysis index: {index_path}")
        for sidecar_path in sidecars:
            print(f"removed orphan sidecar: {sidecar_path}")
        for item in failed:
            print(f"not scrubbed: {item['path']}: {item['error']}", file=sys.stderr)
        if not (scrubbed or sidecars or failed):
            print("no analysis index to scrub")
    else:
        for item in failed:
            print(f"unreadable analysis index: {item['path']}: {item['error']}", file=sys.stderr)
    return 1 if failed else 0
