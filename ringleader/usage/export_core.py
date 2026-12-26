from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class CounterSeries:
    harness: str
    session_id: str
    source: Path
    scope: str


@dataclass(frozen=True)
class UsageFact:
    harness: str
    session_id: str
    kind: Literal["incremental", "cumulative", "whole_session"]
    tokens: Mapping[str, int | None]
    timestamp_ms: int | None = None
    record_timestamp_ms: int | None = None
    folder: str | None = None
    model: str | None = None
    provider: str | None = None
    effort: str | None = None
    provider_effort: str | None = None
    source: Path | None = None
    record_line: int | None = None
    counter_scope: str | None = None
    counter_series: CounterSeries | None = None
    native_field: str | None = None
    native_event_id: str | None = None
    parent_session_id: str | None = None
    root_session_id: str | None = None


@dataclass(frozen=True)
class SourceCoverage:
    harness: str
    root: Path
    status: str
    diagnostics: tuple[str, ...]
    complete: bool


@dataclass(frozen=True)
class UsageRead:
    facts: Sequence[UsageFact]
    coverage: Sequence[SourceCoverage]
    complete: bool


@dataclass(frozen=True)
class DayFacts:
    increments: tuple[UsageFact, ...]
    observations: tuple[UsageFact, ...]
    unallocated: tuple[UsageFact, ...]


@dataclass(frozen=True)
class DailyRetrieval:
    day: date
    increments: tuple[UsageFact, ...]
    observations: tuple[UsageFact, ...]
    unallocated: tuple[UsageFact, ...]
    coverage: tuple[SourceCoverage, ...]
    complete: bool


def retrieve_day(read: UsageRead, *, now: datetime, zone: tzinfo) -> DailyRetrieval:
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    day = now.astimezone(zone).date()
    selected = partition_day(read.facts, day=day, zone=zone)
    return DailyRetrieval(
        day=day,
        increments=selected.increments,
        observations=selected.observations,
        unallocated=selected.unallocated,
        coverage=tuple(read.coverage),
        complete=read.complete,
    )


def _timestamp_on_day(timestamp_ms: int, *, epoch_day: int, day: date, zone: tzinfo) -> bool:
    # Python timezone offsets are strictly less than 24 hours.
    return (
        abs(timestamp_ms // 86_400_000 - epoch_day) <= 1
        and (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=timestamp_ms))
        .astimezone(zone)
        .date()
        == day
    )


def timestamp_on_day(timestamp_ms: int, *, day: date, zone: tzinfo) -> bool:
    return _timestamp_on_day(
        timestamp_ms,
        epoch_day=(day - date(1970, 1, 1)).days,
        day=day,
        zone=zone,
    )


def partition_day(facts: Sequence[UsageFact], *, day: date, zone: tzinfo) -> DayFacts:
    epoch_day = (day - date(1970, 1, 1)).days
    increments: list[UsageFact] = []
    observations: list[UsageFact] = []
    unallocated: list[UsageFact] = []
    for fact in facts:
        if fact.kind not in ("incremental", "cumulative", "whole_session"):
            raise ValueError(f"unknown usage kind: {fact.kind!r}")
        if fact.kind == "whole_session" or fact.timestamp_ms is None:
            unallocated.append(fact)
        elif _timestamp_on_day(fact.timestamp_ms, epoch_day=epoch_day, day=day, zone=zone):
            if fact.kind == "incremental":
                increments.append(fact)
            elif fact.kind == "cumulative":
                observations.append(fact)
    return DayFacts(tuple(increments), tuple(observations), tuple(unallocated))
