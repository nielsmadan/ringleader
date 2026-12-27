"""`rl cleanup`: the unattended clean-up of the sessions a caller names."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import cleanup, contract_io
from ..config import ConfigError
from ..paths import archive_root
from . import default_registry

_EPILOG = """\
SESSIONS is a JSON file, or - for stdin:
  {"version": 1, "kind": "cleanup_sessions",
   "sessions": [{"agent": "codex", "id": "<full session ID>"}]}
Only listed conversations are read or changed. Codex fork checks also read other rollout headers.
A missing, empty or malformed list is an error.
"""


def _now() -> datetime:
    return datetime.now(UTC)


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _parser(verb: str, about: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=f"rl cleanup {verb}",
        description=about,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--sessions", required=True, help="the sessions to work on; see below")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--registry", default=str(default_registry()))
    return ap


def _text(source: str) -> str:
    if source == "-":
        return sys.stdin.read(cleanup.LIST_BYTES + 1)
    with Path(source).open(encoding="utf-8") as handle:
        return handle.read(cleanup.LIST_BYTES + 1)


def _entries(source: str) -> tuple[cleanup.Listed, ...]:
    try:
        text = _text(source)
        if len(text) > cleanup.LIST_BYTES:
            raise ValueError("it is too large")
        return cleanup.parse_list(text)
    except (OSError, ValueError) as error:
        raise cleanup.SessionListError(
            f"cannot use the session list {source}: {error}; nothing was done"
        ) from error


def _entry(source: str, selector: str) -> cleanup.Listed:
    entries = _entries(source)
    matches = [entry for entry in entries if selector in (entry.qualified, entry.native_id)]
    if len(matches) != 1:
        raise cleanup.SessionListError(f"{selector} is not one session on the list")
    return matches[0]


def _run(
    args: argparse.Namespace,
    work: Callable[[], dict[str, Any]],
    render: Callable[[dict[str, Any]], str],
) -> int:
    if args.json:
        return contract_io.run_json(work)
    try:
        doc = work()
    except ConfigError:
        raise
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(f"rl cleanup: {error}", file=sys.stderr)
        return 1
    print(render(doc))
    return 0


def cmd_list(argv: list[str]) -> int:
    ap = _parser("list", "Show which of the listed sessions to judge now, oldest first.")
    ap.add_argument("--limit", type=_positive, default=cleanup.DEFAULT_LIMIT)
    args = ap.parse_args(argv)

    def work() -> dict[str, Any]:
        entries, now = _entries(args.sessions), _now()
        presence = cleanup.read_presence({entry.agent for entry in entries})
        found = cleanup.survey(entries, args.registry, presence, now)
        return cleanup.worklist(found, limit=args.limit, now=now)

    return _run(args, work, cleanup.render_worklist)


def _render_read(doc: dict[str, Any]) -> str:
    lines = [doc["fingerprint"]]
    if doc.get("archived"):
        lines.append("[archived]")
    companions = doc["companionFiles"]
    if companions is None:
        lines.append("[companion files could not be read]")
    elif companions:
        noun = "file" if companions == 1 else "files"
        lines.append(f"[{companions} companion {noun} not shown]")
    left_out_items = doc["leftOutItems"]
    if left_out_items is None:
        lines.append("[unshown items could not be counted]")
    elif left_out_items:
        noun = "item" if left_out_items == 1 else "items"
        lines.append(f"[{left_out_items} unshown {noun} not shown]")
    tools = doc["omittedToolItems"]
    if tools is None:
        lines.append("[tool calls and output could not be counted]")
    elif tools:
        noun = "item" if tools == 1 else "items"
        lines.append(f"[{tools} tool call/output {noun} not shown]")
    thinking = doc["omittedThinkingItems"]
    if thinking is None:
        lines.append("[thinking/reasoning blocks could not be counted]")
    elif thinking:
        noun = "block" if thinking == 1 else "blocks"
        lines.append(f"[{thinking} thinking/reasoning {noun} not shown]")
    header = "\n".join(lines)
    return f"{header}\n\n{doc['untrustedText']}"


def cmd_read(argv: list[str]) -> int:
    ap = _parser("read", "Print one listed session's conversation, and its fingerprint.")
    ap.add_argument("id")
    ap.add_argument("--max-chars", type=_positive, default=cleanup.DEFAULT_MAX_CHARS)
    ap.add_argument(
        "--again",
        action="store_true",
        help="read a session whose outcome is `nothing`, `worthless` or `unfinished` again",
    )
    args = ap.parse_args(argv)

    def work() -> dict[str, Any]:
        entry = _entry(args.sessions, args.id)
        return cleanup.read(
            entry,
            args.registry,
            max_chars=args.max_chars,
            now=_now(),
            again=args.again,
            archive_root_path=str(archive_root()),
        )

    return _run(args, work, _render_read)


def cmd_record(argv: list[str]) -> int:
    ap = _parser("record", "Record what was found in one listed session.")
    ap.add_argument("id")
    ap.add_argument("--outcome", required=True, choices=cleanup.OUTCOMES)
    ap.add_argument(
        "--if-fingerprint", required=True, help="the fingerprint `rl cleanup read` printed"
    )
    ap.add_argument("--from-file", help="the notes to save with `harvested` ('-' for stdin)")
    ap.add_argument("--repo", type=Path, help="Git checkout the `harvested` notes are for")
    args = ap.parse_args(argv)
    if (args.outcome == "harvested") != (args.from_file is not None):
        ap.error("--from-file goes with --outcome harvested, and only with it")
    if args.repo is not None and args.outcome != "harvested":
        ap.error("--repo goes with --outcome harvested, and only with it")
    if args.sessions == args.from_file == "-":
        ap.error("--sessions and --from-file cannot both read stdin")

    def work() -> dict[str, Any]:
        return cleanup.record(
            _entry(args.sessions, args.id),
            args.registry,
            args.outcome,
            fingerprint=args.if_fingerprint,
            notes=None if args.from_file is None else _text(args.from_file),
            now=_now(),
            repo=args.repo,
        )

    return _run(args, work, lambda doc: f"{doc['outcome']}  {doc['id']}")


def cmd_apply(argv: list[str]) -> int:
    ap = _parser(
        "apply",
        "Archive the listed sessions that have an outcome, and report on every listed one. "
        "Deletes only with `rl config set cleanup.delete on`.",
    )
    ap.add_argument("--limit", type=_positive, default=cleanup.DEFAULT_LIMIT)
    ap.add_argument("--dry-run", action="store_true", help="report without archiving or deleting")
    args = ap.parse_args(argv)

    def work() -> dict[str, Any]:
        return cleanup.apply(
            _entries(args.sessions),
            args.registry,
            str(archive_root()),
            limit=args.limit,
            dry_run=args.dry_run,
        )

    return _run(args, work, cleanup.render_report)
