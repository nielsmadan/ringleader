from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, tzinfo
from types import MappingProxyType
from typing import NamedTuple

from .base import UsageRecord
from .claude import prefer_original
from .export_core import DayFacts, UsageFact, timestamp_on_day
from .pricing import estimate

REASON_PRIORITY = (
    "source_unavailable",
    "invalid_root",
    "unsafe_path",
    "unsupported_harness",
    "unsupported_format",
    "excluded",
    "mixed_or_unknown",
    "conflicting_admission",
    "source_changed",
    "malformed_record",
    "incomplete_record",
    "missing_session_id",
    "invalid_timestamp",
    "invalid_usage",
    "unallocated_facts",
    "cumulative_only",
    "incomplete",
    # Must stay last: any real gap takes precedence over missing_usage.
    "missing_usage",
)
_REASONS = frozenset(REASON_PRIORITY)

_CLAUDE_FIELDS = frozenset({"claude_message_usage"})
_CODEX_INCREMENT_FIELDS = frozenset({"codex_last_token_usage"})
_CODEX_CUMULATIVE_FIELDS = frozenset({"codex_total_token_usage"})
_PI_FIELDS = frozenset(
    {
        "pi_message_usage",
        "pi_usage_entry",
        "pi_compaction_usage",
        "pi_branch_summary_usage",
        "pi_tool_result_usage",
    }
)
_ANTIGRAVITY_FIELDS = frozenset(
    {"antigravity_planner_response_usage", "antigravity_checkpoint_usage"}
)
_INCREMENT_FIELDS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "claude": _CLAUDE_FIELDS,
        "codex": _CODEX_INCREMENT_FIELDS,
        "pi": _PI_FIELDS,
        "antigravity": _ANTIGRAVITY_FIELDS,
    }
)
_TOKEN_SIGNATURE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_write_input_tokens",
    "cache_write_5m_input_tokens",
    "cache_write_1h_input_tokens",
    "reasoning_output_tokens",
    "image_output_tokens",
    "total_tokens",
)

type ExcludedKey = tuple[str, str, str]
type _TokenSignature = tuple[int | None, ...]


class _TokenCounts(NamedTuple):
    input: int
    output: int
    cache_read: int
    cache_write: int
    cache_write_1h: int = 0


@dataclass(frozen=True, kw_only=True)
class SourceCoverageInput:
    harness: str
    complete: bool = True
    day_complete: bool = True
    undated_gaps: int = 0
    day_missing_usage: int = 0
    undated_missing_usage: int = 0
    diagnostic_codes: tuple[str, ...] = ()
    excluded_keys: frozenset[ExcludedKey] | None = frozenset()


@dataclass(frozen=True)
class SessionModelTotal:
    harness: str
    session_id: str
    parent_session_id: str | None
    root_session_id: str | None
    model: str | None
    input: int
    output: int
    cache_read: int
    cache_write: int
    requests: int
    cost: float | None
    cost_partial: bool


@dataclass(frozen=True)
class HarnessCoverage:
    harness: str
    complete: bool
    reason: str | None
    day_complete: bool
    undated_gaps: int
    day_missing_usage: int
    undated_missing_usage: int
    excluded_sessions: int | None
    gaps: Mapping[str, int]


@dataclass(frozen=True)
class DailyTotalsResult:
    complete: bool
    day_complete: bool
    totals: tuple[SessionModelTotal, ...]
    coverage: tuple[HarnessCoverage, ...]
    unknown_folder_facts: int


@dataclass(frozen=True)
class _Event:
    harness: str
    session_id: str
    parent_session_id: str | None
    root_session_id: str | None
    folder: str | None
    model: str | None
    provider: str | None
    native_field: str
    native_event_id: str | None
    source: str | None
    record_line: int | None
    timestamp_ms: int
    counts: _TokenCounts
    raw_signature: _TokenSignature


@dataclass
class _HarnessState:
    gaps: Counter[str] = field(default_factory=Counter)
    day_complete: bool = True
    undated_gaps: int = 0
    day_missing_usage: int = 0
    undated_missing_usage: int = 0
    excluded_keys: set[ExcludedKey] = field(default_factory=set)
    excluded_unknown: bool = False

    def record_counting_gap(self, code: str, count: int = 1) -> None:
        if count > 0:
            self.gaps[code] += count
            self.day_complete = False

    def to_coverage(self, harness: str) -> HarnessCoverage:
        gap_map = dict(sorted(self.gaps.items()))
        return HarnessCoverage(
            harness=harness,
            complete=not gap_map,
            reason=None if not gap_map else _pick_reason(gap_map),
            day_complete=self.day_complete,
            undated_gaps=self.undated_gaps,
            day_missing_usage=self.day_missing_usage,
            undated_missing_usage=self.undated_missing_usage,
            excluded_sessions=None if self.excluded_unknown else len(self.excluded_keys),
            gaps=gap_map,
        )


@dataclass
class _Bucket:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    requests: int = 0
    cost: float = 0.0
    priced: int = 0
    unpriced: int = 0

    @property
    def cost_partial(self) -> bool:
        return bool(self.priced and self.unpriced)

    @property
    def cost_or_none(self) -> float | None:
        return self.cost if self.priced else None

    def add(self, counts: _TokenCounts, cost: float | None) -> None:
        self.input += counts.input
        self.output += counts.output
        self.cache_read += counts.cache_read
        self.cache_write += counts.cache_write
        self.requests += 1
        if cost is None:
            self.unpriced += 1
        else:
            self.cost += cost
            self.priced += 1


def _nonneg_int(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError("invalid token count")
    return value


def _pick_reason(codes: Collection[str]) -> str | None:
    if not codes:
        return None
    has_unknown = any(code not in _REASONS for code in codes)
    for candidate in REASON_PRIORITY:
        if candidate == "missing_usage" and has_unknown:
            return "incomplete"
        if candidate in codes:
            return candidate
    return "incomplete"


def _safe_on_day(timestamp_ms: int, *, day: date, zone: tzinfo) -> bool:
    try:
        return timestamp_on_day(timestamp_ms, day=day, zone=zone)
    except (OverflowError, OSError, ValueError):
        return False


def _raw_token_signature(tokens: Mapping[str, object]) -> _TokenSignature:
    return tuple(_nonneg_int(tokens.get(key)) for key in _TOKEN_SIGNATURE_KEYS)


def _is_all_zero_signature(sig: _TokenSignature) -> bool:
    present = [value for value in sig if value is not None]
    return bool(present) and all(value == 0 for value in present)


def _has_positive_signature(sig: _TokenSignature) -> bool:
    return any(value is not None and value > 0 for value in sig)


def _extract_counts(harness: str, tokens: Mapping[str, object]) -> _TokenCounts:
    inp = _nonneg_int(tokens.get("input_tokens")) or 0
    out = _nonneg_int(tokens.get("output_tokens")) or 0
    cache_read = _nonneg_int(tokens.get("cache_read_input_tokens")) or 0
    cache_write = _nonneg_int(tokens.get("cache_write_input_tokens")) or 0
    cache_write_1h = _nonneg_int(tokens.get("cache_write_1h_input_tokens")) or 0
    if harness == "codex":
        if cache_read > inp:
            raise ValueError("cached input exceeds input")
        inp -= cache_read
    return _TokenCounts(inp, out, cache_read, cache_write, cache_write_1h)


def _index_observations(
    observations: Sequence[UsageFact],
    harnesses: frozenset[str],
    *,
    day: date,
    zone: tzinfo,
) -> tuple[dict[tuple[str, int], _TokenSignature], list[tuple[str, str]]]:
    codex_by_line: dict[tuple[str, int], _TokenSignature] = {}
    gap_events: list[tuple[str, str]] = []
    for fact in observations:
        harness = fact.harness
        if harness not in harnesses:
            raise ValueError(f"observation has unknown harness: {harness!r}")
        if (
            harness != "codex"
            or fact.kind != "cumulative"
            or fact.native_field not in _CODEX_CUMULATIVE_FIELDS
        ):
            gap_events.append((harness, "unsupported_format"))
            continue
        ts = fact.timestamp_ms
        if type(ts) is not int or not _safe_on_day(ts, day=day, zone=zone):
            gap_events.append(("codex", "invalid_timestamp"))
            continue
        source = None if fact.source is None else str(fact.source)
        line = fact.record_line
        if not source or type(line) is not int or line < 1 or not isinstance(fact.tokens, Mapping):
            gap_events.append(("codex", "invalid_usage"))
            continue
        try:
            codex_by_line[source, line] = _raw_token_signature(fact.tokens)
        except ValueError:
            gap_events.append(("codex", "invalid_usage"))
    return codex_by_line, gap_events


def _increment_error(fact: UsageFact, harness: str, *, day: date, zone: tzinfo) -> str | None:
    if fact.kind != "incremental":
        return "unsupported_format"
    if fact.native_field not in _INCREMENT_FIELDS.get(harness, frozenset()):
        return "unsupported_format"
    if not isinstance(fact.session_id, str) or not fact.session_id:
        return "missing_session_id"
    ts = fact.timestamp_ms
    if type(ts) is not int or not _safe_on_day(ts, day=day, zone=zone):
        return "invalid_timestamp"
    if not isinstance(fact.tokens, Mapping):
        return "invalid_usage"
    return None


def _parse_increment(
    fact: UsageFact,
    harnesses: frozenset[str],
    *,
    day: date,
    zone: tzinfo,
) -> _Event | str:
    harness = fact.harness
    if harness not in harnesses:
        raise ValueError(f"increment has unknown harness: {harness!r}")
    if error := _increment_error(fact, harness, day=day, zone=zone):
        return error
    try:
        counts = _extract_counts(harness, fact.tokens)
        sig = _raw_token_signature(fact.tokens)
    except ValueError:
        return "invalid_usage"
    source = str(fact.source) if fact.source is not None and str(fact.source) else None
    line = fact.record_line if type(fact.record_line) is int and fact.record_line >= 1 else None
    event_id = (
        fact.native_event_id
        if isinstance(fact.native_event_id, str) and fact.native_event_id
        else None
    )
    model = fact.model if isinstance(fact.model, str) else None
    provider = fact.provider.lower() if isinstance(fact.provider, str) and fact.provider else None
    assert fact.native_field is not None
    assert fact.timestamp_ms is not None
    return _Event(
        harness=harness,
        session_id=fact.session_id,
        parent_session_id=fact.parent_session_id,
        root_session_id=fact.root_session_id,
        folder=fact.folder,
        model=model,
        provider=provider,
        native_field=fact.native_field,
        native_event_id=event_id,
        source=source,
        record_line=line,
        timestamp_ms=fact.timestamp_ms,
        counts=counts,
        raw_signature=sig,
    )


def _event_order(event: _Event) -> tuple[str, int]:
    return (event.source or "", event.record_line or 0)


def _dedupe_claude(
    events: Sequence[_Event],
    copied_rows: Collection[tuple[str, int]] = (),
) -> list[_Event]:
    ordered = sorted(events, key=_event_order)
    by_file_event: dict[tuple[str, str], _Event] = {}
    unkeyed: list[_Event] = []
    seen_lines: set[tuple[str, int]] = set()
    for event in ordered:
        if event.native_event_id is not None:
            # Within one file, the last line carries the final block usage for a message.id.
            by_file_event[event.source or "", event.native_event_id] = event
        elif event.source is not None and event.record_line is not None:
            key = (event.source, event.record_line)
            if key not in seen_lines:
                seen_lines.add(key)
                unkeyed.append(event)
        else:
            unkeyed.append(event)
    copied = frozenset(copied_rows)
    chosen: dict[str, tuple[bool, str, _Event]] = {}
    for (source_key, event_id), event in sorted(by_file_event.items()):
        is_copy = (
            event.source is not None
            and event.record_line is not None
            and (event.source, event.record_line) in copied
        )
        existing = chosen.get(event_id)
        if existing is None or prefer_original(existing[0], existing[1], is_copy, source_key):
            chosen[event_id] = (is_copy, source_key, event)
    return [*(event for _is_copy, _source_key, event in chosen.values()), *unkeyed]


def _dedupe_codex(
    events: Sequence[_Event],
    obs_by_line: Mapping[tuple[str, int], _TokenSignature],
) -> tuple[list[_Event], set[tuple[str, int]]]:
    ordered = sorted(events, key=_event_order)
    kept: list[_Event] = []
    matched_lines: set[tuple[str, int]] = set()
    seen_cumulative: set[tuple[object, ...]] = set()
    seen_unpaired: set[tuple[object, ...]] = set()
    for event in ordered:
        obs: _TokenSignature | None = None
        if event.source is not None and event.record_line is not None:
            line_key = (event.source, event.record_line)
            obs = obs_by_line.get(line_key)
            if obs is not None:
                matched_lines.add(line_key)
                if _is_all_zero_signature(obs) and _has_positive_signature(event.raw_signature):
                    continue
        if obs is not None:
            cum_key = (event.session_id, obs, event.raw_signature)
            if cum_key in seen_cumulative:
                continue
            seen_cumulative.add(cum_key)
        else:
            unpaired_key = (event.session_id, event.timestamp_ms, event.raw_signature)
            if unpaired_key in seen_unpaired:
                continue
            seen_unpaired.add(unpaired_key)
        kept.append(event)
    return kept, matched_lines


def _dedupe_by_event_id(events: Sequence[_Event]) -> list[_Event]:
    ordered = sorted(events, key=_event_order)
    kept: list[_Event] = []
    seen_ids: set[tuple[str, str, str]] = set()
    seen_lines: set[tuple[str, int, str]] = set()
    for event in ordered:
        if event.native_event_id is not None:
            key = (event.session_id, event.native_field, event.native_event_id)
            if key in seen_ids:
                continue
            seen_ids.add(key)
        elif event.source is not None and event.record_line is not None:
            line_key = (event.source, event.record_line, event.native_field)
            if line_key in seen_lines:
                continue
            seen_lines.add(line_key)
        kept.append(event)
    return kept


def _dedupe_all(
    by_harness: Mapping[str, Sequence[_Event]],
    codex_obs: Mapping[tuple[str, int], _TokenSignature],
    rejected_codex_lines: frozenset[tuple[str, int]],
    claude_copied_rows: Collection[tuple[str, int]] = (),
) -> tuple[list[_Event], int]:
    deduped: list[_Event] = []
    cumulative_only = 0
    for harness, events in by_harness.items():
        if harness == "claude":
            deduped.extend(_dedupe_claude(events, claude_copied_rows))
        elif harness == "codex":
            codex_kept, matched = _dedupe_codex(events, codex_obs)
            deduped.extend(codex_kept)
            unmatched = codex_obs.keys() - matched - rejected_codex_lines
            cumulative_only = sum(
                1 for line_key in unmatched if not _is_all_zero_signature(codex_obs[line_key])
            )
        elif harness in ("antigravity", "pi"):
            deduped.extend(_dedupe_by_event_id(events))
        elif events:
            raise ValueError(f"no deduplication handler for harness: {harness!r}")
    return deduped, cumulative_only


def _filter_by_folder(
    events: Sequence[_Event],
    folder_matcher: Callable[[str | None], bool | None] | None,
) -> tuple[list[_Event], int]:
    if folder_matcher is None:
        return list(events), 0
    cache: dict[str | None, bool | None] = {}
    kept: list[_Event] = []
    unknown = 0
    for event in events:
        folder = event.folder
        if folder not in cache:
            cache[folder] = folder_matcher(folder)
        matched = cache[folder]
        if matched is None:
            unknown += 1
        elif matched:
            kept.append(event)
    return kept, unknown


def _session_lineage(
    events: Sequence[_Event],
) -> dict[tuple[str, str], tuple[str | None, str | None]]:
    by_session: dict[tuple[str, str], list[_Event]] = {}
    for event in sorted(events, key=_event_order):
        by_session.setdefault((event.harness, event.session_id), []).append(event)
    resolved: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    for key, session_events in by_session.items():
        parent = next(
            (e.parent_session_id for e in session_events if e.parent_session_id is not None),
            None,
        )
        root = next(
            (
                e.root_session_id
                for e in session_events
                if e.root_session_id is not None and e.parent_session_id == parent
            ),
            None,
        )
        if root is None:
            root = next(
                (
                    e.root_session_id
                    for e in session_events
                    if e.root_session_id is not None and e.parent_session_id is None
                ),
                None,
            )
        resolved[key] = (parent, root)
    return resolved


def _estimate_event(event: _Event) -> float | None:
    counts = event.counts
    return estimate(
        UsageRecord(
            source=event.harness,
            session_id=event.session_id,
            project=None,
            timestamp="",
            provider=event.provider,
            model=event.model,
            input=counts.input,
            output=counts.output,
            cache_read=counts.cache_read,
            cache_write=counts.cache_write,
            reasoning=0,
            total=0,
            cache_write_1h=counts.cache_write_1h,
        )
    )


def _group_events(events: Sequence[_Event]) -> tuple[SessionModelTotal, ...]:
    lineage = _session_lineage(events)
    buckets: dict[tuple[str, str, str | None], _Bucket] = {}
    for event in events:
        key = (event.harness, event.session_id, event.model)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = _Bucket()
            buckets[key] = bucket
        bucket.add(event.counts, _estimate_event(event))
    rows = [
        SessionModelTotal(
            harness=harness,
            session_id=session_id,
            parent_session_id=lineage[harness, session_id][0],
            root_session_id=lineage[harness, session_id][1],
            model=model,
            input=bucket.input,
            output=bucket.output,
            cache_read=bucket.cache_read,
            cache_write=bucket.cache_write,
            requests=bucket.requests,
            cost=bucket.cost_or_none,
            cost_partial=bucket.cost_partial,
        )
        for (harness, session_id, model), bucket in buckets.items()
    ]
    rows.sort(key=lambda r: (r.harness, r.session_id, r.model is None, r.model or ""))
    return tuple(rows)


def _merge_source_coverage(
    sources: Sequence[SourceCoverageInput],
    extra_excluded: Mapping[str, Collection[ExcludedKey]] | None,
) -> dict[str, _HarnessState]:
    states: dict[str, _HarnessState] = {}
    for src in sources:
        state = states.setdefault(src.harness, _HarnessState())
        if not src.day_complete:
            state.day_complete = False
        state.undated_gaps += src.undated_gaps
        state.day_missing_usage += src.day_missing_usage
        state.undated_missing_usage += src.undated_missing_usage
        if src.excluded_keys is None:
            state.excluded_unknown = True
        else:
            state.excluded_keys.update(src.excluded_keys)
        for code in src.diagnostic_codes:
            state.gaps[code] += 1
        if (not src.complete or not src.day_complete) and not src.diagnostic_codes:
            state.gaps["incomplete"] += 1
    if extra_excluded is not None:
        for harness, keys in extra_excluded.items():
            if harness not in states:
                raise ValueError(f"extra_excluded has unknown harness: {harness!r}")
            states[harness].excluded_keys.update(keys)
    return states


def count_day(  # noqa: PLR0913 -- every input is injected so counting stays pure
    facts: DayFacts,
    sources: Sequence[SourceCoverageInput],
    *,
    day: date,
    zone: tzinfo,
    folder_matcher: Callable[[str | None], bool | None] | None = None,
    extra_excluded: Mapping[str, Collection[ExcludedKey]] | None = None,
    claude_copied_rows: Collection[tuple[str, int]] = (),
) -> DailyTotalsResult:
    states = _merge_source_coverage(sources, extra_excluded)
    harnesses = frozenset(states)

    for fact in facts.unallocated:
        if fact.harness not in harnesses:
            raise ValueError(f"unallocated fact has unknown harness: {fact.harness!r}")
        states[fact.harness].record_counting_gap("unallocated_facts")

    codex_obs, obs_gaps = _index_observations(facts.observations, harnesses, day=day, zone=zone)
    for harness, code in obs_gaps:
        states[harness].record_counting_gap(code)

    by_harness: dict[str, list[_Event]] = {h: [] for h in harnesses}
    rejected_codex_lines: set[tuple[str, int]] = set()
    for fact in facts.increments:
        parsed = _parse_increment(fact, harnesses, day=day, zone=zone)
        if isinstance(parsed, str):
            states[fact.harness].record_counting_gap(parsed)
            if (
                fact.harness == "codex"
                and fact.native_field in _CODEX_INCREMENT_FIELDS
                and fact.source is not None
                and type(fact.record_line) is int
                and fact.record_line >= 1
            ):
                rejected_codex_lines.add((str(fact.source), fact.record_line))
        else:
            by_harness[parsed.harness].append(parsed)

    deduped, cumulative_only = _dedupe_all(
        by_harness,
        codex_obs,
        frozenset(rejected_codex_lines),
        claude_copied_rows=claude_copied_rows,
    )
    if cumulative_only:
        states["codex"].record_counting_gap("cumulative_only", cumulative_only)

    selected_events, unknown_folder_facts = _filter_by_folder(deduped, folder_matcher)
    totals = _group_events(selected_events)
    coverage = tuple(states[h].to_coverage(h) for h in sorted(harnesses))
    return DailyTotalsResult(
        complete=all(row.complete for row in coverage),
        day_complete=all(row.day_complete for row in coverage),
        totals=totals,
        coverage=coverage,
        unknown_folder_facts=unknown_folder_facts,
    )
