from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from slugline import Agent
from slugline.usage import (
    UsageAdmission,
    UsageDiagnostic,
    UsageKind,
    UsageSource,
    read_usage,
)
from slugline.usage import UsageFact as NativeFact

from .. import exclusions as exclusion_list
from .export_core import CounterSeries, UsageFact, partition_day

_KINDS: dict[UsageKind, Literal["incremental", "cumulative", "whole_session"]] = {
    UsageKind.INCREMENTAL: "incremental",
    UsageKind.CUMULATIVE: "cumulative",
    UsageKind.WHOLE_SESSION: "whole_session",
}


@dataclass(frozen=True)
class Scope:
    kind: Literal["folder", "tree", "repo"]
    path: PurePosixPath

    def matches(self, folder: str | None) -> bool | None:
        cwd = PurePosixPath(folder) if folder and "\0" not in folder else None
        if cwd is None or cwd.anchor != "/" or ".." in cwd.parts:
            return None
        return cwd == self.path if self.kind == "folder" else cwd.is_relative_to(self.path)


@dataclass(frozen=True)
class ExcludedID:
    harness: Agent
    session_id: str


def _absolute(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.anchor != "/" or ".." in path.parts or "\0" in value:
        raise argparse.ArgumentTypeError("expected an absolute path without '..'")
    return path


def _source(harness: str, admission: str, value: str) -> UsageSource:
    root = _absolute(value)
    if str(root) != value:
        raise ValueError("source roots must be written as canonical absolute physical paths")
    value.encode("utf-8")
    return UsageSource(Agent(harness), Path(value), UsageAdmission(admission))


def _excluded_id(harness: str, session_id: str) -> ExcludedID:
    if not session_id:
        raise ValueError("excluded native session IDs must not be empty")
    return ExcludedID(Agent(harness), session_id)


def _zone(override: str | None, local_tz: str | None) -> tuple[ZoneInfo, str]:
    if override is not None:
        return ZoneInfo(override), override
    if local_tz is not None:
        name = local_tz.removeprefix(":") or "UTC"
        return ZoneInfo(name), name
    with Path("/etc/localtime").open("rb") as stream:
        return ZoneInfo.from_file(stream), "system-local"


def _day(value: str | None, now: datetime, zone: ZoneInfo) -> date:
    if value is None:
        return now.astimezone(zone).date() - timedelta(days=1)
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    return parsed


def _fact(native: NativeFact) -> UsageFact:
    harness, session_id = native.session.agent.value, native.session.id
    scope = native.counter_scope
    return UsageFact(
        harness=harness,
        session_id=session_id,
        kind=_KINDS[native.kind],
        tokens=asdict(native.counts),
        timestamp_ms=native.timestamp_ms,
        record_timestamp_ms=native.record_timestamp_ms,
        folder=native.cwd,
        model=native.model,
        provider=native.provider,
        effort=native.effort,
        provider_effort=native.provider_effort,
        source=native.source,
        record_line=native.record_line,
        counter_scope=scope,
        counter_series=CounterSeries(harness, session_id, native.source, scope) if scope else None,
        native_field=native.native_field,
        native_event_id=native.native_event_id,
    )


def _rows(facts: Sequence[UsageFact], scope: Scope | None) -> tuple[list[dict[str, object]], int]:
    rows: list[dict[str, object]] = []
    unknown = 0
    for fact in facts:
        match = True if scope is None else scope.matches(fact.folder)
        if match is None:
            unknown += 1
        elif match:
            row = asdict(fact)
            row["source"] = None if fact.source is None else str(fact.source)
            if fact.counter_series is not None:
                row["counter_series"]["source"] = str(fact.counter_series.source)
            rows.append(row)
    return rows, unknown


def _coverage(
    source: UsageSource, complete: bool, diagnostics: Sequence[UsageDiagnostic]
) -> dict[str, object]:
    return {
        "harness": source.agent.value,
        "root": str(source.root),
        "admission": source.admission.value,
        "complete": complete,
        "diagnostics": [
            {
                "code": diagnostic.code.value,
                "source": None if diagnostic.source is None else str(diagnostic.source),
                "record_line": diagnostic.record_line,
            }
            for diagnostic in diagnostics
        ],
    }


def _refused_coverage(source: UsageSource) -> dict[str, object]:
    return {
        **_coverage(source, False, ()),
        "diagnostics": [
            {"code": "exclusion_lineage_unverified", "source": None, "record_line": None}
        ],
    }


def _document(
    sources: Sequence[UsageSource],
    exclusions: Sequence[ExcludedID],
    scope: Scope | None,
    day: date,
    zone: ZoneInfo,
    zone_name: str,
) -> dict[str, object]:
    if exclusions:
        complete = False
        coverage = [_refused_coverage(source) for source in sources]
        facts: tuple[UsageFact, ...] = ()
    else:
        result = read_usage(sources)
        complete = result.complete
        coverage = [
            _coverage(source, report.complete, report.diagnostics)
            for source, report in zip(sources, result.coverage, strict=True)
        ]
        facts = tuple(_fact(fact) for fact in result.facts)
    selected = partition_day(facts, day=day, zone=zone)
    increments, unknown_increments = _rows(selected.increments, scope)
    observations, unknown_observations = _rows(selected.observations, scope)
    unallocated, unknown_unallocated = _rows(selected.unallocated, scope)
    return {
        "version": 1,
        "kind": "usage_daily",
        "day": day.isoformat(),
        "zone": zone_name,
        "filter": None if scope is None else {"kind": scope.kind, "path": str(scope.path)},
        "complete": complete,
        "coverage": coverage,
        "excluded_ids": [asdict(exclusion) for exclusion in exclusions],
        "increments": increments,
        "observations": observations,
        "unallocated": unallocated,
        "unknown_folder_facts": unknown_increments + unknown_observations + unknown_unallocated,
    }


def _parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Retrieve raw local usage facts as JSON. No default sources or totals.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--source",
        nargs=3,
        action="append",
        required=True,
        metavar=("HARNESS", "ADMISSION", "ROOT"),
        help="declare each whole root: exclusive, excluded, or mixed_or_unknown",
    )
    parser.add_argument(
        "--exclude-id",
        nargs=2,
        action="append",
        default=[],
        metavar=("HARNESS", "NATIVE_ID"),
        help="list an excluded session; any list refuses the entire batch before discovery",
    )
    parser.add_argument("--day", metavar="YYYY-MM-DD", help="local date (default: yesterday)")
    parser.add_argument("--zone", metavar="IANA_ZONE", help="override the caller's local time zone")
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument("--folder", type=_absolute, metavar="PATH", help="exact recorded folder")
    selector.add_argument("--tree", type=_absolute, metavar="PATH", help="folder and descendants")
    selector.add_argument(
        "--repo", type=_absolute, metavar="ROOT", help="caller-supplied checkout tree"
    )
    return parser


def cmd_daily(argv: list[str], prog: str) -> int:
    parser = _parser(prog)
    args = parser.parse_args(argv)
    try:
        sources = [_source(*source) for source in args.source]
        exclusions = [_excluded_id(*exclusion) for exclusion in args.exclude_id]
    except (ValueError, argparse.ArgumentTypeError) as error:
        parser.error(str(error))
    try:
        zone, zone_name = _zone(args.zone, os.environ.get("TZ"))
    except (OSError, ValueError, ZoneInfoNotFoundError):
        parser.error("time zone unavailable; supply --zone with an available IANA zone")
    try:
        day = _day(args.day, datetime.now(UTC), zone)
    except ValueError:
        parser.error("--day must be a calendar date in YYYY-MM-DD form")
    scope = (
        Scope("folder", args.folder)
        if args.folder is not None
        else Scope("tree", args.tree)
        if args.tree is not None
        else Scope("repo", args.repo)
        if args.repo is not None
        else None
    )
    if reason := exclusion_list.whole_store_refusal("`rl usage daily`", "slugline"):
        print(f"rl: {reason}", file=sys.stderr)
        return 1
    document = _document(sources, exclusions, scope, day, zone, zone_name)
    print(json.dumps(document))
    return 0 if document["complete"] else 1
