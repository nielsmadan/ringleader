from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from slugline import Agent
from slugline.errors import SluglineError
from slugline.usage import (
    UsageAdmission,
    UsageCode,
    UsageCoverage,
    UsageDiagnostic,
    UsageKind,
    UsageSource,
    read_usage,
)
from slugline.usage import UsageFact as NativeFact

from .. import exclusions as exclusion_list
from .codex import is_fork_seed_usage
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


_CODEX_LAST_FIELD = "codex_last_token_usage"
_CODEX_TOTAL_FIELD = "codex_total_token_usage"


def _drop_codex_fork_seed_facts(facts: Sequence[UsageFact]) -> list[UsageFact]:
    by_row: dict[tuple[Path, int], dict[str, UsageFact]] = {}
    for fact in facts:
        if (
            fact.harness == "codex"
            and fact.source is not None
            and fact.record_line is not None
            and fact.native_field in (_CODEX_LAST_FIELD, _CODEX_TOTAL_FIELD)
        ):
            by_row.setdefault((fact.source, fact.record_line), {})[fact.native_field] = fact
    seed_rows = {
        key
        for key, pair in by_row.items()
        if _CODEX_LAST_FIELD in pair
        and _CODEX_TOTAL_FIELD in pair
        and is_fork_seed_usage(
            pair[_CODEX_LAST_FIELD].tokens,
            pair[_CODEX_TOTAL_FIELD].tokens,
        )
    }
    if not seed_rows:
        return list(facts)
    return [
        fact
        for fact in facts
        if not (
            fact.harness == "codex"
            and fact.native_field == _CODEX_LAST_FIELD
            and fact.source is not None
            and fact.record_line is not None
            and (fact.source, fact.record_line) in seed_rows
        )
    ]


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


@contextmanager
def _unlink_on_sigterm(path: Path) -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_sigterm(signum: int, _frame: object) -> None:
        path.unlink(missing_ok=True)
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def _temp_exclude_file(payload: dict[str, object]) -> Iterator[Path]:
    fd, raw_path = tempfile.mkstemp(prefix="rl-exclude-", suffix=".json")
    path = Path(raw_path)
    try:
        with _unlink_on_sigterm(path):
            try:
                os.fchmod(fd, 0o600)
            except BaseException:
                os.close(fd)
                raise
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream)
            yield path
    finally:
        path.unlink(missing_ok=True)


def _expand_for_slugline(payload: dict[str, object]) -> dict[str, object]:
    raw_sessions = payload["sessions"]
    raw_paths = payload["paths"]
    sessions = list(raw_sessions) if isinstance(raw_sessions, list) else []
    paths = list(raw_paths) if isinstance(raw_paths, list) else []
    extra_paths: list[str] = []
    extra_sessions: list[str] = []
    for raw_path in paths:
        if isinstance(raw_path, str):
            stem, dot, _ = raw_path.partition(".jsonl")
            if dot and stem and stem != "/":
                extra_paths.append(stem)
                for uid in exclusion_list.ids_in_names((stem,)):
                    extra_sessions.extend(
                        f"{agent}:{uid}" for agent in ("claude", "codex", "pi", "antigravity")
                    )
    return {
        "version": payload["version"],
        "sessions": list(dict.fromkeys((*sessions, *extra_sessions))),
        "paths": list(dict.fromkeys((*paths, *extra_paths))),
    }


def _source_index_for_fact(sources: Sequence[UsageSource], fact: NativeFact) -> int | None:
    matches = [
        (len(source.root.parts), idx)
        for idx, source in enumerate(sources)
        if source.agent == fact.session.agent and fact.source.is_relative_to(source.root)
    ]
    return max(matches)[1] if matches else None


_SESSION_DEPTH = 2
_CLAUDE_SUBAGENT_DEPTH = 4
_CODEX_LIVE_DEPTH = 5
_CODEX_ARCHIVE_DEPTH = 2
_PI_SUBAGENT_DEPTH = 3
_ANTIGRAVITY_LOG_DEPTH = 5
_ANTIGRAVITY_LOGS = frozenset({"transcript_full.jsonl", "transcript.jsonl"})


def _is_list_excluded(source: UsageSource, diagnostic: UsageDiagnostic) -> bool:
    return (
        source.admission == UsageAdmission.EXCLUSIVE
        and diagnostic.code == UsageCode.EXCLUDED
        and diagnostic.source is not None
    )


def _excluded_session_key(source: UsageSource, path: Path) -> tuple[str, ...]:
    harness = source.agent.value
    try:
        rel = path.relative_to(source.root)
    except ValueError:
        rel = None
    if source.agent == Agent.CLAUDE and rel is not None and len(rel.parts) >= _SESSION_DEPTH:
        return (harness, "session", rel.parts[1].removesuffix(".jsonl").casefold())
    if (
        source.agent == Agent.ANTIGRAVITY
        and rel is not None
        and len(rel.parts) >= _SESSION_DEPTH
        and rel.parts[0] == "brain"
    ):
        return (harness, "session", rel.parts[1].casefold())
    if (
        source.agent == Agent.CODEX or (source.agent == Agent.PI and path.name.endswith(".jsonl"))
    ) and (ids := exclusion_list.ids_in_names((path,))):
        return (harness, "session", ids[-1])
    return (harness, "path", str(path).casefold())


def _is_session_file(source: UsageSource, path: Path) -> bool:
    try:
        rel = path.relative_to(source.root)
    except ValueError:
        return False
    parts = rel.parts
    name = path.name
    if source.agent == Agent.CLAUDE:
        return (len(parts) == _SESSION_DEPTH and name.endswith(".jsonl")) or (
            len(parts) == _CLAUDE_SUBAGENT_DEPTH
            and parts[2] == "subagents"
            and name.startswith("agent-")
            and name.endswith(".jsonl")
        )
    if source.agent == Agent.ANTIGRAVITY:
        return (
            len(parts) == _ANTIGRAVITY_LOG_DEPTH
            and parts[0] == "brain"
            and parts[2:4] == (".system_generated", "logs")
            and name in _ANTIGRAVITY_LOGS
        )
    if source.agent == Agent.CODEX:
        return (
            name.startswith("rollout-")
            and name.endswith(".jsonl")
            and (
                (len(parts) == _CODEX_LIVE_DEPTH and parts[0] == "sessions")
                or (len(parts) == _CODEX_ARCHIVE_DEPTH and parts[0] == "archived_sessions")
            )
        )
    if source.agent == Agent.PI:
        return name.endswith(".jsonl") and (
            len(parts) in (1, _SESSION_DEPTH)
            or (len(parts) == _PI_SUBAGENT_DEPTH and parts[1] == "subagents")
        )
    return False


def _walk_files_no_follow(root: Path) -> list[Path] | None:
    files: list[Path] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        files.append(Path(entry.path))
        except OSError:
            return None
    return files


def _excluded_keys_for_path(source: UsageSource, path: Path) -> set[tuple[str, ...]] | None:
    try:
        rel = path.relative_to(source.root)
    except ValueError:
        rel = None
    if rel is not None and len(rel.parts) >= _SESSION_DEPTH:
        if source.agent == Agent.CLAUDE:
            return {(source.agent.value, "session", rel.parts[1].removesuffix(".jsonl").casefold())}
        if source.agent == Agent.ANTIGRAVITY and rel.parts[0] == "brain":
            return {(source.agent.value, "session", rel.parts[1].casefold())}
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return {_excluded_session_key(source, path)}
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return {_excluded_session_key(source, path)}
    files = _walk_files_no_follow(path)
    if files is None:
        return None
    return {_excluded_session_key(source, f) for f in files if _is_session_file(source, f)}


def _coverage(
    source: UsageSource,
    report: UsageCoverage,
    configured: exclusion_list.Exclusions,
) -> tuple[dict[str, object], set[tuple[str, ...]] | None]:
    excluded_keys: set[tuple[str, ...]] | None = set()
    saw_list_excluded = False
    kept: list[UsageDiagnostic] = []
    for diagnostic in report.diagnostics:
        if _is_list_excluded(source, diagnostic) and diagnostic.source is not None:
            saw_list_excluded = True
            if excluded_keys is not None:
                found = _excluded_keys_for_path(source, diagnostic.source)
                if found is None:
                    excluded_keys = None
                else:
                    excluded_keys.update(found)
        else:
            kept.append(diagnostic)
    complete = report.complete or (not kept and saw_list_excluded)
    return (
        {
            "harness": source.agent.value,
            "root": str(source.root),
            "admission": source.admission.value,
            "complete": complete,
            "excluded_sessions": None if excluded_keys is None else len(excluded_keys),
            "diagnostics": [
                {
                    "code": diagnostic.code.value,
                    "source": (
                        None
                        if diagnostic.source is None or configured.covers(diagnostic.source)
                        else str(diagnostic.source)
                    ),
                    "record_line": diagnostic.record_line,
                }
                for diagnostic in kept
            ],
        },
        excluded_keys,
    )


def _document(
    sources: Sequence[UsageSource],
    exclusions: Sequence[ExcludedID],
    scope: Scope | None,
    day: date,
    zone: ZoneInfo,
    zone_name: str,
) -> tuple[dict[str, object], bool]:
    configured = exclusion_list.current()
    extra = tuple((exclusion.harness.value, exclusion.session_id) for exclusion in exclusions)
    effective = (
        exclusion_list.Exclusions(
            sessions=(*configured.sessions, *extra),
            paths=configured.paths,
            derived=configured.derived,
            files=configured.files,
        )
        if extra
        else configured
    )
    payload = _expand_for_slugline(exclusion_list.full_list(extra))
    with _temp_exclude_file(payload) as exclude_path:
        result = read_usage(sources, exclude_file=exclude_path)
    coverage: list[dict[str, object]] = []
    source_excluded: list[set[tuple[str, ...]] | None] = []
    all_excluded: set[tuple[str, ...]] | None = set()
    for source, report in zip(sources, result.coverage, strict=True):
        row, excluded_keys = _coverage(source, report, configured)
        coverage.append(row)
        source_excluded.append(excluded_keys)
        if excluded_keys is None:
            all_excluded = None
        elif all_excluded is not None:
            all_excluded.update(excluded_keys)
    kept_facts: list[UsageFact] = []
    dropped_misnamed = False
    for native_fact in result.facts:
        if effective.covers_session(
            native_fact.session.agent.value, native_fact.session.id
        ) or effective.covers(native_fact.source):
            dropped_misnamed = True
            key = (native_fact.session.agent.value, "session", native_fact.session.id.casefold())
            idx = _source_index_for_fact(sources, native_fact)
            if idx is not None and (bucket := source_excluded[idx]) is not None:
                bucket.add(key)
                coverage[idx]["excluded_sessions"] = len(bucket)
            if all_excluded is not None:
                all_excluded.add(key)
        else:
            kept_facts.append(_fact(native_fact))
    complete = all(bool(row["complete"]) for row in coverage)
    selected = partition_day(tuple(_drop_codex_fork_seed_facts(kept_facts)), day=day, zone=zone)
    increments, unknown_increments = _rows(selected.increments, scope)
    observations, unknown_observations = _rows(selected.observations, scope)
    unallocated, unknown_unallocated = _rows(selected.unallocated, scope)
    return (
        {
            "version": 1,
            "kind": "usage_daily",
            "day": day.isoformat(),
            "zone": zone_name,
            "filter": None if scope is None else {"kind": scope.kind, "path": str(scope.path)},
            "complete": complete,
            "excluded_sessions": None if all_excluded is None else len(all_excluded),
            "coverage": coverage,
            "excluded_ids": [asdict(exclusion) for exclusion in exclusions],
            "increments": increments,
            "observations": observations,
            "unallocated": unallocated,
            "unknown_folder_facts": unknown_increments + unknown_observations + unknown_unallocated,
        },
        dropped_misnamed,
    )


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
        help="skip a session by harness and native ID",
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
    has_list = bool(exclusions) or exclusion_list.configured_file() is not None
    try:
        document, dropped_misnamed = _document(sources, exclusions, scope, day, zone, zone_name)
    except SluglineError as error:
        detail = f"the usage reader failed ({type(error).__name__})"
        if has_list:
            detail += "; check the exclusion list"
        print(f"rl: {detail}; no report was made", file=sys.stderr)
        return 1
    if dropped_misnamed:
        print(
            "rl: a listed session was found in a file with another name; "
            "list its path too so the reader does not open it",
            file=sys.stderr,
        )
    print(json.dumps(document))
    return 0 if document["complete"] else 1
