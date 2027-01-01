from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import sys
import tempfile
import threading
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path, PurePosixPath
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from slugline import Agent, SessionKey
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
from ..agents import canonical_agent
from ..sources.codex import parse_codex_rollout
from .claude import is_copied_row
from .claude import norm_id as _norm_id
from .codex import is_fork_seed_usage
from .daily_totals import ExcludedKey, SourceCoverageInput, count_day
from .export_core import (
    CounterSeries,
    UsageFact,
    partition_day,
    timestamp_on_day,
)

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


def _fact(native: NativeFact, *, root_session_id: str | None = None) -> UsageFact:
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
        parent_session_id=None if native.parent is None else native.parent.id,
        root_session_id=root_session_id,
    )


_CODEX_LAST_FIELD = "codex_last_token_usage"
_CODEX_TOTAL_FIELD = "codex_total_token_usage"


def _drop_codex_fork_seed_facts(facts: Sequence[UsageFact]) -> list[UsageFact]:
    by_row: dict[tuple[Path, int], dict[str, UsageFact]] = {}
    for fact in facts:
        if (
            fact.harness == "codex"
            and fact.source is not None
            and type(fact.record_line) is int
            and fact.record_line >= 1
            and fact.native_field in (_CODEX_LAST_FIELD, _CODEX_TOTAL_FIELD)
            and isinstance(fact.tokens, Mapping)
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
            and type(fact.record_line) is int
            and (fact.source, fact.record_line) in seed_rows
        )
    ]


def _rows(facts: Sequence[UsageFact], scope: Scope | None) -> tuple[list[dict[str, object]], int]:
    rows: list[dict[str, object]] = []
    unknown = 0
    folder_cache: dict[str | None, bool | None] = {}
    for fact in facts:
        if scope is None:
            match: bool | None = True
        else:
            folder = fact.folder
            if folder not in folder_cache:
                folder_cache[folder] = scope.matches(folder)
            match = folder_cache[folder]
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


def _source_index_for_fact(sources: Sequence[UsageSource], fact: NativeFact) -> int | None:
    matches = [
        (len(source.root.parts), idx)
        for idx, source in enumerate(sources)
        if source.agent == fact.session.agent and fact.source.is_relative_to(source.root)
    ]
    return max(matches)[1] if matches else None


_SESSION_DEPTH = 2
_CLAUDE_SUBAGENT_DEPTH = 4
_CLAUDE_WORKFLOW_STEP_DEPTH = 5
_CLAUDE_WORKFLOW_AGENT_DEPTH = 6
_CODEX_LIVE_DEPTH = 5
_CODEX_WORKER_DEPTH = _CODEX_LIVE_DEPTH + 1
_CODEX_ARCHIVE_DEPTH = 2
_CODEX_WORKER = re.compile(r"worker-[0-9a-f]{32}")
_CODEX_DATE = re.compile(r"[0-9]{4}/[0-9]{2}/[0-9]{2}")
_CODEX_ROLLOUT_UUID = re.compile(
    r"rollout-.{2,}[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\.jsonl"
)
_PI_SUBAGENT_DEPTH = 3
_ANTIGRAVITY_LOG_DEPTH = 5
_ANTIGRAVITY_LOGS = frozenset({"transcript_full.jsonl", "transcript.jsonl"})


type _SessionNode = tuple[str, str]


def _is_list_excluded(source: UsageSource, diagnostic: UsageDiagnostic) -> bool:
    return source.admission == UsageAdmission.EXCLUSIVE and diagnostic.code == UsageCode.EXCLUDED


def _excluded_session_key(source: UsageSource, path: Path) -> ExcludedKey:
    harness = source.agent.value
    try:
        rel = path.relative_to(source.root)
    except ValueError:
        rel = None
    if source.agent == Agent.CLAUDE and rel is not None and len(rel.parts) >= _SESSION_DEPTH:
        return (harness, "session", _norm_id(rel.parts[1].removesuffix(".jsonl")))
    if source.agent == Agent.ANTIGRAVITY and rel is not None:
        if len(rel.parts) >= _SESSION_DEPTH and rel.parts[0] == "brain":
            return (harness, "session", _norm_id(rel.parts[1]))
        if rel.parent == Path("conversations") and rel.suffix == ".db":
            return (harness, "session", _norm_id(rel.stem))
    if source.agent == Agent.CODEX and (rollout := parse_codex_rollout(path)):
        return (harness, "session", _norm_id(rollout.thread_id))
    if (
        source.agent == Agent.CODEX or (source.agent == Agent.PI and path.name.endswith(".jsonl"))
    ) and (ids := exclusion_list.ids_in_names((path,))):
        return (harness, "session", ids[-1])
    return (harness, "path", _norm_id(str(path)))


def _is_claude_session_file(parts: tuple[str, ...]) -> bool:
    name = parts[-1] if parts else ""
    if not name.endswith(".jsonl"):
        return False
    if len(parts) == _SESSION_DEPTH:
        return True
    if len(parts) == _CLAUDE_SUBAGENT_DEPTH:
        return parts[2] == "subagents" and name.startswith("agent-")
    if parts[2:4] != ("subagents", "workflows"):
        return False
    return (len(parts) == _CLAUDE_WORKFLOW_STEP_DEPTH and name == "step.jsonl") or (
        len(parts) == _CLAUDE_WORKFLOW_AGENT_DEPTH and name.startswith("agent-")
    )


def _is_codex_worker_file(root: Path, parts: tuple[str, ...]) -> bool:
    live = (
        len(parts) == _CODEX_WORKER_DEPTH
        and parts[0] == "sessions"
        and _CODEX_DATE.fullmatch("/".join(parts[2:5])) is not None
    )
    archived = len(parts) == _CODEX_ARCHIVE_DEPTH + 1 and parts[0] == "archived_sessions"
    if (
        not (live or archived)
        or not _CODEX_WORKER.fullmatch(parts[1])
        or not parts[-1].isascii()
        or not _CODEX_ROLLOUT_UUID.fullmatch(parts[-1])
    ):
        return False
    try:
        return not root.joinpath(*parts[:2]).is_symlink()
    except OSError:
        return False


def _is_session_file(source: UsageSource, path: Path) -> bool:
    try:
        rel = path.relative_to(source.root)
    except ValueError:
        return False
    parts = rel.parts
    name = path.name
    if source.agent == Agent.CLAUDE:
        return _is_claude_session_file(parts)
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
                or _is_codex_worker_file(source.root, parts)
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


def _excluded_keys_for_path(source: UsageSource, path: Path) -> set[ExcludedKey] | None:
    try:
        rel = path.relative_to(source.root)
    except ValueError:
        rel = None
    if rel is not None and len(rel.parts) >= _SESSION_DEPTH:
        if source.agent == Agent.CLAUDE:
            return {(source.agent.value, "session", _norm_id(rel.parts[1].removesuffix(".jsonl")))}
        if source.agent == Agent.ANTIGRAVITY and rel.parts[0] == "brain":
            return {(source.agent.value, "session", _norm_id(rel.parts[1]))}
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


_WHOLE_SOURCE_CODES = frozenset(
    {
        UsageCode.EXCLUDED,
        UsageCode.MIXED_OR_UNKNOWN,
        UsageCode.CONFLICTING_ADMISSION,
        UsageCode.INVALID_ROOT,
        UsageCode.UNSUPPORTED_HARNESS,
    }
)

_READING_GAP_CODES = frozenset(
    {
        UsageCode.UNSUPPORTED_FORMAT,
        UsageCode.SOURCE_UNAVAILABLE,
        UsageCode.UNSAFE_PATH,
        UsageCode.SOURCE_CHANGED,
        UsageCode.MALFORMED_RECORD,
        UsageCode.INCOMPLETE_RECORD,
        UsageCode.MISSING_SESSION_ID,
        UsageCode.INVALID_USAGE,
        UsageCode.INVALID_TIMESTAMP,
    }
)


@dataclass(frozen=True)
class _DayCoverage:
    day_complete: bool
    undated_gaps: int
    day_missing_usage: int
    undated_missing_usage: int


@dataclass(frozen=True)
class _ScannedCoverage:
    source: UsageSource
    report: UsageCoverage
    kept: tuple[UsageDiagnostic, ...]
    excluded_keys: set[ExcludedKey]
    seeded_sessions: set[_SessionNode]
    count_unknown: bool
    saw_list_excluded: bool


@dataclass(frozen=True)
class _FilteredFacts:
    kept: list[NativeFact]
    lineage: _SessionLineage
    excluded: set[tuple[int | None, ExcludedKey]]
    purely_excluded_sources: frozenset[Path]
    mixed_excluded_sources: frozenset[Path]
    dropped_misnamed: bool


def _store_roots(source: UsageSource) -> tuple[Path, ...]:
    if source.agent == Agent.CODEX:
        return (source.root, source.root / "sessions", source.root / "archived_sessions")
    if source.agent == Agent.ANTIGRAVITY:
        index = source.root / "conversation_summaries.db"
        return (
            source.root,
            source.root / "brain",
            source.root / "conversations",
            *(index.with_name(index.name + suffix) for suffix in ("", "-wal", "-shm", "-journal")),
        )
    return (source.root,)


def _is_whole_source_diagnostic(diagnostic: UsageDiagnostic, store_roots: tuple[Path, ...]) -> bool:
    return (
        diagnostic.code in _WHOLE_SOURCE_CODES
        or diagnostic.source is None
        or (diagnostic.record_line is None and diagnostic.source in store_roots)
    )


def _classify_diagnostics(
    source: UsageSource,
    diagnostics: Sequence[UsageDiagnostic],
    *,
    complete: bool,
    day: date,
    zone: tzinfo,
    excluded: tuple[exclusion_list.Exclusions, frozenset[Path]],
) -> _DayCoverage:
    exclusions, mixed_excluded_sources = excluded
    day_complete = complete or bool(diagnostics)
    undated_gaps = 0
    day_missing_usage = 0
    undated_missing_usage = 0
    store_roots = _store_roots(source)
    for diagnostic in diagnostics:
        if _is_whole_source_diagnostic(diagnostic, store_roots):
            day_complete = False
            continue
        stamp = diagnostic.record_timestamp_ms
        if diagnostic.code == UsageCode.MISSING_USAGE:
            if stamp is None:
                undated_missing_usage += 1
            elif timestamp_on_day(stamp, day=day, zone=zone):
                day_missing_usage += 1
            continue
        if diagnostic.code not in _READING_GAP_CODES:
            day_complete = False
            continue
        if stamp is None:
            undated_gaps += 1
            path = diagnostic.source
            if diagnostic.code == UsageCode.SOURCE_CHANGED:
                day_complete = False
            elif (
                diagnostic.code == UsageCode.SOURCE_UNAVAILABLE
                and path is not None
                and _is_session_file(source, path)
                and path not in mixed_excluded_sources
                and not _agent_exclusions(exclusions, source.agent).covers(path)
            ):
                try:
                    path.stat()
                except (FileNotFoundError, NotADirectoryError):
                    day_complete = False
                except OSError:
                    pass
        elif timestamp_on_day(stamp, day=day, zone=zone):
            day_complete = False
    return _DayCoverage(
        day_complete=day_complete,
        undated_gaps=undated_gaps,
        day_missing_usage=day_missing_usage,
        undated_missing_usage=undated_missing_usage,
    )


def _session_node(key: SessionKey) -> _SessionNode:
    return key.agent.value, _norm_id(key.id)


def _agent_exclusions(
    effective: exclusion_list.Exclusions, agent: Agent
) -> exclusion_list.Exclusions:
    canonical = canonical_agent(agent.value)
    return exclusion_list.Exclusions(
        sessions=tuple(
            s
            for s in (*effective.sessions, *effective.derived)
            if canonical_agent(s[0]) == canonical
        ),
        paths=(*effective.paths, *effective.files),
    )


def _seeds_parent_session(source: UsageSource, path: Path) -> bool:
    if source.agent != Agent.CLAUDE:
        return True
    try:
        rel = path.relative_to(source.root)
    except ValueError:
        return False
    return len(rel.parts) <= _SESSION_DEPTH


def _scan_list_exclusions(
    source: UsageSource, report: UsageCoverage, source_index: int
) -> _ScannedCoverage:
    excluded_keys: set[ExcludedKey] = set()
    seeded_sessions: set[_SessionNode] = set()
    count_unknown = False
    saw_list_excluded = False
    kept: list[UsageDiagnostic] = []
    for index, diagnostic in enumerate(report.diagnostics):
        if _is_list_excluded(source, diagnostic):
            saw_list_excluded = True
            if diagnostic.source is None:
                excluded_keys.add((source.agent.value, "pathless", f"{source_index}:{index}"))
                continue
            found = _excluded_keys_for_path(source, diagnostic.source)
            if found is None:
                count_unknown = True
            else:
                excluded_keys.update(found)
                if _seeds_parent_session(source, diagnostic.source):
                    for harness, kind, session_id in found:
                        if kind == "session":
                            seeded_sessions.add((harness, session_id))
        else:
            kept.append(diagnostic)
    return _ScannedCoverage(
        source,
        report,
        tuple(kept),
        excluded_keys,
        seeded_sessions,
        count_unknown,
        saw_list_excluded,
    )


@dataclass(frozen=True)
class _SessionLineage:
    node_cache: dict[SessionKey, _SessionNode]
    children_of: dict[_SessionNode, set[_SessionNode]]
    observed_id: dict[_SessionNode, str]
    parents_of: dict[_SessionNode, set[_SessionNode]]
    roots_of: dict[_SessionNode, dict[_SessionNode, str]]


def _native_fact_order(fact: NativeFact) -> tuple[str, int]:
    return (str(fact.source), fact.record_line or 0)


def _build_lineage(facts: Sequence[NativeFact]) -> _SessionLineage:
    node_cache: dict[SessionKey, _SessionNode] = {}
    children_of: dict[_SessionNode, set[_SessionNode]] = {}
    observed_id: dict[_SessionNode, str] = {}
    parents_of: dict[_SessionNode, set[_SessionNode]] = {}
    roots_of: dict[_SessionNode, dict[_SessionNode, str]] = {}

    def node_of(key: SessionKey) -> _SessionNode:
        cached = node_cache.get(key)
        if cached is None:
            cached = _session_node(key)
            node_cache[key] = cached
        return cached

    for fact in sorted(facts, key=_native_fact_order):
        node = node_of(fact.session)
        observed_id.setdefault(node, fact.session.id)
        if fact.parent is not None and (parent := node_of(fact.parent)) != node:
            children_of.setdefault(parent, set()).add(node)
            parents_of.setdefault(node, set()).add(parent)
        if fact.root_session is not None and (root := node_of(fact.root_session)) != node:
            children_of.setdefault(root, set()).add(node)
            roots_of.setdefault(node, {}).setdefault(root, fact.root_session.id)
    return _SessionLineage(node_cache, children_of, observed_id, parents_of, roots_of)


def _resolve_root_session_id(
    fact: NativeFact,
    lineage: _SessionLineage,
    memo: dict[tuple[_SessionNode, _SessionNode], str | None] | None = None,
) -> str | None:
    node = lineage.node_cache[fact.session]
    if fact.root_session is not None:
        return None if lineage.node_cache[fact.root_session] == node else fact.root_session.id
    if fact.parent is None:
        return None
    parent_node = lineage.node_cache[fact.parent]
    cache_key = (node, parent_node)
    if memo is not None and cache_key in memo:
        return memo[cache_key]
    current = parent_node
    visited = {node}
    resolved: str | None = None
    while current not in visited:
        visited.add(current)
        if current not in lineage.observed_id:
            break
        known_roots = lineage.roots_of.get(current)
        if known_roots:
            if len(known_roots) == 1:
                [(root_node, root_id)] = known_roots.items()
                resolved = None if root_node in visited else root_id
            break
        known_parents = lineage.parents_of.get(current)
        if not known_parents:
            resolved = lineage.observed_id[current]
            break
        if len(known_parents) != 1:
            break
        [current] = known_parents
    if memo is not None:
        memo[cache_key] = resolved
    return resolved


def _propagate_exclusions(
    facts: Sequence[NativeFact],
    lineage: _SessionLineage,
    effective: exclusion_list.Exclusions,
    seeded_excluded: set[_SessionNode],
) -> tuple[set[_SessionNode], set[_SessionNode]]:
    path_only = exclusion_list.Exclusions(paths=(*effective.paths, *effective.files))
    session_cache: dict[_SessionNode, bool] = {}
    path_cache: dict[Path, bool] = {}

    def session_covered(node: _SessionNode) -> bool:
        cached = session_cache.get(node)
        if cached is None:
            cached = effective.covers_session(node[0], node[1])
            session_cache[node] = cached
        return cached

    def path_covered(path: Path) -> bool:
        cached = path_cache.get(path)
        if cached is None:
            cached = bool(path_only) and path_only.covers(path)
            path_cache[path] = cached
        return cached

    directly_excluded = {
        node
        for fact in facts
        if session_covered(node := lineage.node_cache[fact.session]) or path_covered(fact.source)
    }

    seeds = (
        directly_excluded
        | seeded_excluded
        | {anc for anc in lineage.children_of if session_covered(anc)}
    )
    excluded_descendants: set[_SessionNode] = set(seeded_excluded - directly_excluded)
    queue = deque(seeds)
    visited = set(seeds)
    while queue:
        current = queue.popleft()
        for child in lineage.children_of.get(current, ()):
            if child not in visited:
                visited.add(child)
                excluded_descendants.add(child)
                queue.append(child)
    return directly_excluded, excluded_descendants


def _filter_facts(
    facts: Sequence[NativeFact],
    sources: Sequence[UsageSource],
    effective: exclusion_list.Exclusions,
    seeded_excluded: set[_SessionNode],
) -> _FilteredFacts:
    lineage = _build_lineage(facts)
    if not effective and not seeded_excluded:
        return _FilteredFacts(
            list(facts),
            lineage,
            set(),
            frozenset(),
            frozenset(),
            False,
        )
    directly_excluded, excluded_descendants = _propagate_exclusions(
        facts, lineage, effective, seeded_excluded
    )
    source_idx_cache: dict[tuple[Agent, Path], int | None] = {}
    kept_facts: list[NativeFact] = []
    excluded: set[tuple[int | None, ExcludedKey]] = set()
    kept_sources: set[Path] = set()
    dropped_sources: set[Path] = set()
    dropped_misnamed = False
    for native_fact in facts:
        node = lineage.node_cache[native_fact.session]
        if node in directly_excluded:
            dropped_misnamed = True
        elif node not in excluded_descendants:
            kept_sources.add(native_fact.source)
            kept_facts.append(native_fact)
            continue
        dropped_sources.add(native_fact.source)
        cache_key = (native_fact.session.agent, native_fact.source)
        if cache_key not in source_idx_cache:
            source_idx_cache[cache_key] = _source_index_for_fact(sources, native_fact)
        excluded.add((source_idx_cache[cache_key], (node[0], "session", node[1])))
    return _FilteredFacts(
        kept=kept_facts,
        lineage=lineage,
        excluded=excluded,
        purely_excluded_sources=frozenset(dropped_sources - kept_sources),
        mixed_excluded_sources=frozenset(dropped_sources & kept_sources),
        dropped_misnamed=dropped_misnamed,
    )


def _select_day_facts(
    kept: Sequence[NativeFact],
    lineage: _SessionLineage,
    *,
    day: date,
    zone: tzinfo,
) -> list[UsageFact]:
    root_memo: dict[tuple[_SessionNode, _SessionNode], str | None] = {}
    selected: list[UsageFact] = []
    for native_fact in kept:
        if (
            native_fact.kind == UsageKind.WHOLE_SESSION
            or native_fact.timestamp_ms is None
            or timestamp_on_day(native_fact.timestamp_ms, day=day, zone=zone)
        ):
            root_id = _resolve_root_session_id(native_fact, lineage, root_memo)
            selected.append(_fact(native_fact, root_session_id=root_id))
    return selected


def _prepare_source_coverage(
    scanned: _ScannedCoverage,
    filtered: _FilteredFacts,
    *,
    day: date,
    zone: tzinfo,
    exclusions: exclusion_list.Exclusions,
) -> tuple[bool, tuple[UsageDiagnostic, ...], _DayCoverage, SourceCoverageInput]:
    saw_excluded = scanned.saw_list_excluded
    kept: list[UsageDiagnostic] = []
    for diagnostic in scanned.kept:
        if diagnostic.source is not None and diagnostic.source in filtered.purely_excluded_sources:
            saw_excluded = True
        else:
            kept.append(diagnostic)
    complete = scanned.report.complete or (not kept and saw_excluded)
    day_coverage = _classify_diagnostics(
        scanned.source,
        kept,
        complete=complete,
        day=day,
        zone=zone,
        excluded=(exclusions, filtered.mixed_excluded_sources),
    )
    coverage_input = SourceCoverageInput(
        harness=scanned.source.agent.value,
        complete=complete,
        day_complete=day_coverage.day_complete,
        undated_gaps=day_coverage.undated_gaps,
        day_missing_usage=day_coverage.day_missing_usage,
        undated_missing_usage=day_coverage.undated_missing_usage,
        diagnostic_codes=tuple(diagnostic.code.value for diagnostic in kept),
        excluded_keys=None if scanned.count_unknown else frozenset(scanned.excluded_keys),
    )
    return complete, tuple(kept), day_coverage, coverage_input


def _format_raw_coverage_row(
    scanned: _ScannedCoverage,
    filtered: _FilteredFacts,
    agent_exclusions: exclusion_list.Exclusions,
    *,
    complete: bool,
    kept: Sequence[UsageDiagnostic],
    day_coverage: _DayCoverage,
) -> dict[str, object]:
    redaction_cache: dict[Path, bool] = {}

    def redact(path: Path | None) -> str | None:
        if path is None or path in filtered.mixed_excluded_sources:
            return None
        cached = redaction_cache.get(path)
        if cached is None:
            cached = bool(agent_exclusions) and agent_exclusions.covers(path)
            redaction_cache[path] = cached
        return None if cached else str(path)

    return {
        "harness": scanned.source.agent.value,
        "root": str(scanned.source.root),
        "admission": scanned.source.admission.value,
        "complete": complete,
        "day_complete": day_coverage.day_complete,
        "undated_gaps": day_coverage.undated_gaps,
        "day_missing_usage": day_coverage.day_missing_usage,
        "undated_missing_usage": day_coverage.undated_missing_usage,
        "excluded_sessions": None if scanned.count_unknown else len(scanned.excluded_keys),
        "diagnostics": [
            {
                "code": diagnostic.code.value,
                "source": redact(diagnostic.source),
                "record_line": diagnostic.record_line,
                "record_timestamp_ms": diagnostic.record_timestamp_ms,
            }
            for diagnostic in kept
        ],
    }


@dataclass(frozen=True)
class _DailyRequest:
    sources: Sequence[UsageSource]
    exclusions: Sequence[ExcludedID]
    scope: Scope | None
    day: date
    zone: ZoneInfo
    zone_name: str
    totals: bool = False


def _classify_claude_copy_row(
    raw: bytes,
    *,
    expected_event_id: str,
    fallback_session_id: str,
) -> bool | None:
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("type") != "assistant":
        return None
    message = parsed.get("message")
    if not isinstance(message, Mapping) or message.get("id") != expected_event_id:
        return None
    return is_copied_row(parsed, fallback_session_id)


def _open_regular_readonly(path: Path) -> int:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _scan_claude_copied_rows(
    path: Path,
    targets: Mapping[int, tuple[str, str]],
) -> tuple[set[tuple[str, int, str]], set[str]]:
    copied: set[tuple[str, int, str]] = set()
    if not targets:
        return copied, set()
    all_events = {event_id for event_id, _sid in targets.values()}
    unverifiable: set[str] = set()
    seen_lines: set[int] = set()
    max_line = max(targets)
    path_str = str(path)
    try:
        fd = _open_regular_readonly(path)
        with os.fdopen(fd, "rb") as stream:
            for lineno, raw in enumerate(stream, 1):
                if target := targets.get(lineno):
                    seen_lines.add(lineno)
                    expected_event_id, fallback_session_id = target
                    verdict = _classify_claude_copy_row(
                        raw,
                        expected_event_id=expected_event_id,
                        fallback_session_id=fallback_session_id,
                    )
                    if verdict is None:
                        unverifiable.add(expected_event_id)
                    elif verdict:
                        copied.add((path_str, lineno, expected_event_id))
                if lineno >= max_line:
                    break
    except OSError:
        return set(), all_events
    for lineno, (event_id, _sid) in targets.items():
        if lineno not in seen_lines:
            unverifiable.add(event_id)
    return copied, unverifiable


def _collect_claude_copied_rows(
    increments: Sequence[UsageFact],
    *,
    skip_paths: frozenset[Path] = frozenset(),
    claude_exclusions: exclusion_list.Exclusions | None = None,
) -> frozenset[tuple[str, int]]:
    sources_by_event: dict[str, set[Path]] = {}
    for fact in increments:
        if (
            fact.harness == "claude"
            and fact.kind == "incremental"
            and fact.native_field == "claude_message_usage"
            and fact.native_event_id
            and fact.source is not None
        ):
            sources_by_event.setdefault(fact.native_event_id, set()).add(fact.source)
    colliding_events = {event_id for event_id, paths in sources_by_event.items() if len(paths) > 1}
    if not colliding_events:
        return frozenset()
    targets_by_path: dict[Path, dict[int, tuple[str, str]]] = {}
    unverifiable_events: set[str] = set()
    for fact in increments:
        if (
            fact.harness == "claude"
            and fact.kind == "incremental"
            and fact.native_field == "claude_message_usage"
            and fact.native_event_id in colliding_events
            and fact.source is not None
        ):
            if type(fact.record_line) is int and fact.record_line >= 1:
                targets_by_path.setdefault(fact.source, {})[fact.record_line] = (
                    fact.native_event_id,
                    fact.parent_session_id or fact.session_id,
                )
            else:
                unverifiable_events.add(fact.native_event_id)
    copied: set[tuple[str, int, str]] = set()
    for path in sorted(targets_by_path):
        targets = targets_by_path[path]
        if path in skip_paths or (claude_exclusions is not None and claude_exclusions.covers(path)):
            unverifiable_events.update(event_id for event_id, _sid in targets.values())
            continue
        file_copied, file_unverifiable = _scan_claude_copied_rows(path, targets)
        copied.update(file_copied)
        unverifiable_events.update(file_unverifiable)
    return frozenset(
        (path_str, lineno)
        for path_str, lineno, event_id in copied
        if event_id not in unverifiable_events
    )


def _document(request: _DailyRequest) -> tuple[dict[str, object], bool]:
    configured = exclusion_list.current()
    extra = tuple((ex.harness.value, ex.session_id) for ex in request.exclusions)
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
    payload = exclusion_list.expand_for_tool(
        exclusion_list.full_list(extra, excluded=configured),
        agents=("claude", "codex", "pi", "antigravity"),
    )
    with _temp_exclude_file(payload) as exclude_path:
        result = read_usage(request.sources, exclude_file=exclude_path)
    scanned = [
        _scan_list_exclusions(source, report, index)
        for index, (source, report) in enumerate(zip(request.sources, result.coverage, strict=True))
    ]
    all_excluded: set[ExcludedKey] | None = set()
    seeded_excluded: set[_SessionNode] = set()
    for item in scanned:
        seeded_excluded.update(item.seeded_sessions)
        if item.count_unknown:
            all_excluded = None
        elif all_excluded is not None:
            all_excluded.update(item.excluded_keys)
    filtered = _filter_facts(result.facts, request.sources, effective, seeded_excluded)
    extra_excluded: dict[str, set[ExcludedKey]] = {}
    for idx, key in filtered.excluded:
        if idx is not None:
            if not scanned[idx].count_unknown:
                scanned[idx].excluded_keys.add(key)
        else:
            extra_excluded.setdefault(key[0], set()).add(key)
        if all_excluded is not None:
            all_excluded.add(key)
    prepared = [
        (
            item,
            *_prepare_source_coverage(
                item,
                filtered,
                day=request.day,
                zone=request.zone,
                exclusions=effective,
            ),
        )
        for item in scanned
    ]
    day_facts = _select_day_facts(
        filtered.kept, filtered.lineage, day=request.day, zone=request.zone
    )
    partition_input = day_facts if request.totals else _drop_codex_fork_seed_facts(day_facts)
    selected = partition_day(tuple(partition_input), day=request.day, zone=request.zone)
    base_header: dict[str, object] = {
        "version": 1,
        "day": request.day.isoformat(),
        "zone": request.zone_name,
        "filter": (
            None
            if request.scope is None
            else {"kind": request.scope.kind, "path": str(request.scope.path)}
        ),
        "excluded_sessions": None if all_excluded is None else len(all_excluded),
        "excluded_ids": [asdict(exclusion) for exclusion in request.exclusions],
    }
    if request.totals:
        claude_copied_rows = _collect_claude_copied_rows(
            selected.increments,
            skip_paths=filtered.mixed_excluded_sources,
            claude_exclusions=_agent_exclusions(effective, Agent.CLAUDE),
        )
        counted = count_day(
            selected,
            [coverage_input for _item, _c, _k, _d, coverage_input in prepared],
            day=request.day,
            zone=request.zone,
            folder_matcher=None if request.scope is None else request.scope.matches,
            extra_excluded=extra_excluded,
            claude_copied_rows=claude_copied_rows,
        )
        return (
            {
                "version": base_header["version"],
                "kind": "usage_daily_totals",
                "day": base_header["day"],
                "zone": base_header["zone"],
                "filter": base_header["filter"],
                "complete": counted.complete,
                "day_complete": counted.day_complete,
                "excluded_sessions": base_header["excluded_sessions"],
                "totals": [asdict(row) for row in counted.totals],
                "coverage": [asdict(row) for row in counted.coverage],
                "excluded_ids": base_header["excluded_ids"],
                "unknown_folder_facts": counted.unknown_folder_facts,
            },
            filtered.dropped_misnamed,
        )
    agent_exclusions_cache: dict[Agent, exclusion_list.Exclusions] = {}
    coverage: list[dict[str, object]] = []
    for item, complete, kept, day_coverage, _input in prepared:
        agent = item.source.agent
        if agent not in agent_exclusions_cache:
            agent_exclusions_cache[agent] = _agent_exclusions(effective, agent)
        coverage.append(
            _format_raw_coverage_row(
                item,
                filtered,
                agent_exclusions_cache[agent],
                complete=complete,
                kept=kept,
                day_coverage=day_coverage,
            )
        )
    increments, unknown_increments = _rows(selected.increments, request.scope)
    observations, unknown_observations = _rows(selected.observations, request.scope)
    unallocated, unknown_unallocated = _rows(selected.unallocated, request.scope)
    return (
        {
            "version": base_header["version"],
            "kind": "usage_daily",
            "day": base_header["day"],
            "zone": base_header["zone"],
            "filter": base_header["filter"],
            "complete": all(bool(row["complete"]) for row in coverage),
            "day_complete": all(day_cov.day_complete for _i, _c, _k, day_cov, _in in prepared),
            "undated_gaps": sum(day_cov.undated_gaps for _i, _c, _k, day_cov, _in in prepared),
            "day_missing_usage": sum(
                day_cov.day_missing_usage for _i, _c, _k, day_cov, _in in prepared
            ),
            "undated_missing_usage": sum(
                day_cov.undated_missing_usage for _i, _c, _k, day_cov, _in in prepared
            ),
            "excluded_sessions": base_header["excluded_sessions"],
            "coverage": coverage,
            "excluded_ids": base_header["excluded_ids"],
            "increments": increments,
            "observations": observations,
            "unallocated": unallocated,
            "unknown_folder_facts": unknown_increments + unknown_observations + unknown_unallocated,
        },
        filtered.dropped_misnamed,
    )


def _parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Retrieve local usage facts or deduplicated daily totals as JSON. No default sources.",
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
    parser.add_argument(
        "--totals",
        action="store_true",
        help="return deduplicated, non-overlapping per-session and per-model totals",
    )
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
        document, dropped_misnamed = _document(
            _DailyRequest(
                sources=sources,
                exclusions=exclusions,
                scope=scope,
                day=day,
                zone=zone,
                zone_name=zone_name,
                totals=args.totals,
            )
        )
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
