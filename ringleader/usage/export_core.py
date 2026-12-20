from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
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
class DailyRetrieval:
    start_ms: int
    end_ms: int
    increments: tuple[UsageFact, ...]
    observations: tuple[UsageFact, ...]
    unallocated: tuple[UsageFact, ...]
    coverage: tuple[SourceCoverage, ...]
    complete: bool


def _unix_ms(value: datetime) -> int:
    delta = value.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def retrieve_day(read: UsageRead, *, now: datetime, zone: tzinfo) -> DailyRetrieval:
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    day = now.astimezone(zone).date()
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    start_ms, end_ms = _unix_ms(start), _unix_ms(end)
    increments: list[UsageFact] = []
    observations: list[UsageFact] = []
    unallocated: list[UsageFact] = []
    for fact in read.facts:
        if fact.kind not in ("incremental", "cumulative", "whole_session"):
            raise ValueError(f"unknown usage kind: {fact.kind!r}")
        if fact.kind == "whole_session" or fact.timestamp_ms is None:
            unallocated.append(fact)
        elif start_ms <= fact.timestamp_ms < end_ms:
            if fact.kind == "incremental":
                increments.append(fact)
            elif fact.kind == "cumulative":
                observations.append(fact)
    return DailyRetrieval(
        start_ms=start_ms,
        end_ms=end_ms,
        increments=tuple(increments),
        observations=tuple(observations),
        unallocated=tuple(unallocated),
        coverage=tuple(read.coverage),
        complete=read.complete,
    )
