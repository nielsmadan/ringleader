from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from ..portability.diagnostics import unfinished_rows
from ..portability.operations import Operation, UnreadableOperation
from .conversion import parser, render_error, render_result, service


def _json_entry(entry: Operation | UnreadableOperation) -> dict[str, Any]:
    if isinstance(entry, UnreadableOperation):
        return {
            "id": entry.id,
            "path": str(entry.path),
            "state": "unreadable",
            "error": entry.error,
        }
    return asdict(entry)


def cmd_list(argv: list[str]) -> int:
    ap = parser(
        "data transaction list",
        "Read conversion journals without creating state or reading transcript bodies.",
    )
    args = ap.parse_args(argv)
    try:
        worker = service(args)
        entries = worker.list_transactions()
        unreadable = any(isinstance(entry, UnreadableOperation) for entry in entries)
        if args.json:
            print(json.dumps([_json_entry(entry) for entry in entries], indent=2))
        else:
            problems = {row["id"]: row["error"] for row in unfinished_rows(worker)}
            for entry in entries:
                if isinstance(entry, UnreadableOperation):
                    print(f"{entry.id}: unreadable ({entry.path}): {entry.error}")
                    continue
                print(
                    f"{entry.id}: {entry.state}; {entry.source.agent}:{entry.source.native_id} → {entry.target.agent}:{entry.target.native_id}"
                )
                if problem := problems.get(entry.id, entry.last_error):
                    print(f"  {problem}")
            if not entries:
                print("No conversion transactions.")
        return 1 if unreadable else 0
    except (OSError, ValueError, RuntimeError, TypeError, LookupError) as exc:
        return render_error(exc, json_output=args.json)


def _recover(argv: list[str], *, rollback: bool) -> int:
    verb = "rollback" if rollback else "resume"
    ap = parser(
        f"data transaction {verb}",
        "Rollback removes private staging only; published targets require forward resume.",
    )
    ap.add_argument("id", help="exact conversion transaction ID")
    args = ap.parse_args(argv)
    try:
        worker = service(args)
        if rollback:
            operation = worker.rollback(args.id)
            print(
                json.dumps(asdict(operation), indent=2)
                if args.json
                else f"{operation.id}: {operation.state}"
            )
            if operation.last_error and not args.json:
                print(operation.last_error)
        else:
            result = worker.resume(args.id)
            print(json.dumps(asdict(result), indent=2) if args.json else render_result(result))
        return 0
    except (OSError, ValueError, RuntimeError, TypeError, LookupError) as exc:
        return render_error(exc, json_output=args.json)


def cmd_resume(argv: list[str]) -> int:
    return _recover(argv, rollback=False)


def cmd_rollback(argv: list[str]) -> int:
    return _recover(argv, rollback=True)
