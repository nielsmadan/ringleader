from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from .. import contract_io, exclusions, search, slimetrail, stored_text
from ..analysis.store import INDEX_FILE
from . import default_registry


def _run_check(ap: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.forget:
        ap.error("--check cannot be combined with --forget")
    if args.index:
        ap.error("--check cannot be combined with --index")
    if args.path is not None and (not args.path or "\0" in args.path):
        ap.error("--path must be a non-empty path without NUL bytes")
    try:
        agent, native_id = exclusions.parse_session_ref(args.check)
    except ValueError as error:
        ap.error(str(error))
    qualified = f"{agent}:{native_id}"

    def check_work() -> dict[str, Any]:
        excluded = exclusions.current(args.registry)
        if args.registry is not None and excluded and not Path(args.registry).exists():
            raise exclusions.ExclusionError(
                f"cannot tell which sessions in {args.registry} are excluded: "
                "registry file not found; nothing was read or changed"
            )
        covered = excluded.covers_session(agent, native_id) or (
            args.path is not None and excluded.covers(args.path)
        )
        return {
            "version": 1,
            "kind": "session_exclusion_check",
            "session": qualified,
            "excluded": covered,
        }

    if args.json:
        return contract_io.run_json(check_work)
    result = check_work()
    state = "excluded" if result["excluded"] else "not excluded"
    print(f"{result['session']}: {state}")
    return 0


def _print_forget_details(doc: dict[str, Any]) -> None:
    scrubbed = doc.get("scrubbedIndexes", [])
    sidecars = doc.get("removedSidecars", [])
    failed = doc.get("failedIndexes", [])
    for index_path in scrubbed:
        print(f"scrubbed analysis index: {index_path}")
    for sidecar_path in sidecars:
        print(f"removed orphan sidecar: {sidecar_path}")
    search_scrubbed = doc.get("scrubbedSearchIndex")
    if search_scrubbed:
        removed_count = doc.get("removedSearchSessions")
        detail = (
            f" ({removed_count} {'session' if removed_count == 1 else 'sessions'} removed)"
            if isinstance(removed_count, int)
            else ""
        )
        print(f"scrubbed search index: {search_scrubbed}{detail}")
    for item in failed:
        err_text = search.clean(item["error"]) or item["error"]
        print(f"not scrubbed: {item['path']}: {err_text}", file=sys.stderr)
    if not (scrubbed or sidecars or search_scrubbed or failed):
        print("no analysis index to scrub")


_SEARCH_INDEX_REASONS = {
    "no_exclusions": "nothing to check",
    "not_cleared": (
        "no listed session was found, but earlier text is not confirmed gone; "
        "run `rl data exclusions --forget` to settle it"
    ),
    "other_index_versions": (
        "index files from another slimetrail version are present; "
        "run `rl data exclusions --forget` to scrub it"
    ),
    "index_busy": "index is busy; try again in a moment",
    "index_unavailable": "index is unavailable",
    "slimetrail_unavailable": "needs slimetrail 0.7.0 or newer",
    "unsupported_slimetrail": "installed slimetrail is too old; needs slimetrail 0.7.0 or newer",
    "timeout": "timed out waiting for slimetrail; try again",
    "unreadable_output": "could not read slimetrail output",
}


def _search_index_json(check: slimetrail.SearchIndexCheck) -> dict[str, Any]:
    if check.status == "not_checked":
        return {"status": "not_checked", "sessions": None, "reason": check.reason}
    return {"status": check.status, "sessions": check.sessions}


def _format_search_index_line(check: slimetrail.SearchIndexCheck) -> str:
    if check.status == "clear":
        return "search index: clear"
    if check.status == "holds" and check.sessions is not None:
        noun = "session" if check.sessions == 1 else "sessions"
        return (
            f"search index: holds {check.sessions} listed {noun} "
            "(run `rl data exclusions --forget` to scrub it)"
        )
    if check.reason == "not_cleared":
        base = _SEARCH_INDEX_REASONS["not_cleared"]
        if (cmd := slimetrail.antigravity_index_command()) is not None:
            return f"search index: not checked ({base}; if it stays not cleared, run `{cmd}`)"
        return f"search index: not checked ({base})"
    detail = (
        _SEARCH_INDEX_REASONS.get(check.reason, "reason unknown")
        if check.reason is not None
        else "reason unknown"
    )
    return f"search index: not checked ({detail})"


def _print_exclusions_report(
    doc: dict[str, Any],
    *,
    forget: bool,
    index_flags: str = "",
    search_index: slimetrail.SearchIndexCheck | None = None,
) -> None:
    remaining = doc.get("remainingIndexTranscripts", 0)
    if doc["file"] is None:
        print(f"no exclusion list — set one with `rl config set {exclusions.SETTING} <file>`")
    else:
        verb = "removed" if forget else "still stored"
        print(f"{doc['file']}: {doc['sessions']} sessions, {doc['paths']} paths")
        print(
            f"{verb}: text of {len(doc['registryText'])} sessions in the registry, "
            f"{doc['indexTranscripts']} transcripts in the analysis index"
        )
        if forget and remaining:
            print(f"not removed: {remaining} transcripts in the analysis index", file=sys.stderr)
        if not forget and search_index is not None:
            print(_format_search_index_line(search_index))
            if doc["registryText"] or doc["indexTranscripts"]:
                print(f"run `rl data exclusions --forget{index_flags}` to remove it")
    if forget:
        _print_forget_details(doc)
    else:
        for item in doc.get("failedIndexes", []):
            print(f"unreadable analysis index: {item['path']}: {item['error']}", file=sys.stderr)


def _not_an_index_dir(given: str) -> str | None:
    if not given:
        return "must name a directory"
    try:
        names = os.listdir(given)
    except OSError as error:
        return error.strerror or str(error)
    if not any(INDEX_FILE.match(name) for name in names):
        return "holds no analysis index"
    return None


def cmd_exclusions(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="rl data exclusions",
        description="Show the exclusion list in use, and what ringleader still stores about "
        "the sessions on it. Never opens a session.",
    )
    ap.add_argument(
        "--forget",
        action="store_true",
        help="remove their stored titles, prompts and summaries, and scrub them from the analysis and search indexes; an analysis index kept elsewhere needs --index",
    )
    ap.add_argument(
        "--index",
        action="append",
        default=[],
        metavar="DIR",
        help="also look in this directory, as given to `rl analyze --index` (repeatable)",
    )
    ap.add_argument(
        "--check",
        metavar="AGENT:ID",
        help="report whether one session (<agent>:<full session ID>) is excluded",
    )
    ap.add_argument(
        "--path",
        metavar="PATH",
        help="transcript path to check alongside --check (never opened)",
    )
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--registry", default=None)
    args = ap.parse_args(argv)

    if args.check is not None:
        return _run_check(ap, args)
    if args.path is not None:
        ap.error("--path requires --check")

    kept = [Path(index_dir) for index_dir in args.index]
    for given in args.index:
        if problem := _not_an_index_dir(given):
            ap.error(f"--index {given!r}: {problem}")

    registry_path = args.registry if args.registry is not None else str(default_registry())

    def work() -> tuple[dict[str, Any], slimetrail.SearchIndexCheck | None]:
        path, excluded = exclusions.configured_file(), exclusions.current()
        stored = (stored_text.forget if args.forget else stored_text.find)(registry_path, kept)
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
            doc["scrubbedSearchIndex"] = stored.scrubbed_search_index
            doc["removedSearchSessions"] = stored.removed_search_sessions
            doc["failedIndexes"] = [
                {"path": item.path, "error": item.error} for item in stored.failed_indexes
            ]
            return doc, None
        assert stored.search_index is not None
        doc["searchIndex"] = _search_index_json(stored.search_index)
        if stored.failed_indexes:
            doc["failedIndexes"] = [
                {"path": item.path, "error": item.error} for item in stored.failed_indexes
            ]
        return doc, stored.search_index

    if args.json:
        emitted: list[dict[str, Any]] = []

        def run() -> dict[str, Any]:
            result, _ = work()
            emitted.append(result)
            return result

        code = contract_io.run_json(run)
        if code != 0:
            return code
        return 1 if emitted and emitted[0].get("failedIndexes") else 0
    if args.forget and sys.stderr.isatty():
        print(
            "scrubbing the indexes; on a large search index this can take several minutes",
            file=sys.stderr,
        )
    doc, search_index = work()
    _print_exclusions_report(
        doc,
        forget=args.forget,
        index_flags="".join(f" --index {shlex.quote(given)}" for given in args.index),
        search_index=search_index,
    )
    return 1 if doc.get("failedIndexes") else 0
