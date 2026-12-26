from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from ringleader.usage.export_core import (
    CounterSeries,
    SourceCoverage,
    UsageFact,
    UsageRead,
    retrieve_day,
    timestamp_on_day,
)


def ms(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp() * 1000)


@pytest.mark.parametrize(
    ("now", "start", "end", "hours"),
    [
        ("2026-03-08T12:00:00+00:00", "2026-03-08T05:00:00+00:00", "2026-03-09T04:00:00+00:00", 23),
        ("2026-11-01T12:00:00+00:00", "2026-11-01T04:00:00+00:00", "2026-11-02T05:00:00+00:00", 25),
        ("2026-01-02T02:00:00+00:00", "2026-01-01T05:00:00+00:00", "2026-01-02T05:00:00+00:00", 24),
    ],
)
def test_local_day_bounds(now, start, end, hours):
    start_ms, end_ms = ms(start), ms(end)
    facts = [
        UsageFact("pi", str(i), "incremental", {"input": i}, timestamp_ms=stamp)
        for i, stamp in enumerate((start_ms - 1, start_ms, end_ms - 1, end_ms))
    ]
    result = retrieve_day(
        UsageRead(facts, [], True),
        now=datetime.fromisoformat(now),
        zone=ZoneInfo("America/New_York"),
    )
    assert result.increments == (facts[1], facts[2])
    assert end_ms - start_ms == hours * 3600 * 1000


def test_facts_are_retrieved_without_summing_or_attribution():
    zone = ZoneInfo("America/New_York")
    source = Path("/synthetic/codex.jsonl")
    series = CounterSeries("codex", "native/session:1", source, "reported_session_in_source")
    before = UsageFact(
        "codex", "native/session:1", "incremental", {"input": 7}, ms("2026-01-02T04:59:59+00:00")
    )
    first = UsageFact(
        "codex",
        "native/session:1",
        "cumulative",
        {"input": 120},
        ms("2026-01-02T04:59:59+00:00"),
        source=source,
        record_line=3,
        counter_series=series,
        native_field="input",
    )
    snapshot = UsageFact(
        "codex",
        "native/session:1",
        "cumulative",
        {"input": 150},
        ms("2026-01-02T05:00:00+00:00"),
        source=source,
        record_line=7,
        counter_series=series,
        native_field="input",
    )
    increment = UsageFact(
        "codex",
        "native/session:1",
        "incremental",
        {"input": 12, "output": 0, "cache": None},
        ms("2026-01-02T05:00:00+00:00"),
        source=source,
        record_line=7,
        native_event_id="event",
        effort="high",
        provider_effort="medium",
    )
    decreased = UsageFact(
        "codex",
        "native/session:1",
        "cumulative",
        {"input": 8},
        ms("2026-01-02T06:00:00+00:00"),
        source=source,
        record_line=11,
        counter_series=series,
        native_field="input",
    )
    end = UsageFact("codex", "other", "incremental", {"input": 99}, ms("2026-01-03T05:00:00+00:00"))
    untimed = UsageFact("pi", "exact-id", "incremental", {"input": None})
    whole = UsageFact(
        "pi", "exact-id", "whole_session", {"input": 55}, ms("2025-01-01T00:00:00+00:00")
    )
    coverage = SourceCoverage("pi", Path("/synthetic/skipped"), "skipped", ("not admitted",), False)
    read = UsageRead(
        [before, first, snapshot, increment, decreased, end, untimed, whole], [coverage], False
    )

    result = retrieve_day(read, now=datetime(2026, 1, 2, 12, tzinfo=UTC), zone=zone)
    assert result.increments == (increment,)
    assert result.observations == (snapshot, decreased)
    assert result.unallocated == (untimed, whole)
    assert result.coverage == (coverage,)
    assert result.complete is False
    assert result.increments[0].session_id == "native/session:1"
    assert result.increments[0].tokens == {"input": 12, "output": 0, "cache": None}
    assert (result.increments[0].effort, result.increments[0].provider_effort) == ("high", "medium")
    assert result.observations[0].counter_series == series
    previous = retrieve_day(read, now=datetime(2026, 1, 1, 12, tzinfo=UTC), zone=zone)
    assert previous.increments == (before,)
    assert previous.observations == (first,)
    assert previous.unallocated == (untimed, whole)


def test_midnight_rollback_uses_local_date_not_nominal_midnight_bounds():
    zone = ZoneInfo("America/St_Johns")
    stamps = (
        "2009-11-01T02:29:00+00:00",
        "2009-11-01T02:30:00+00:00",
        "2009-11-01T03:00:00+00:00",
        "2009-11-01T03:30:00+00:00",
    )
    facts = [
        UsageFact("pi", str(i), "incremental", {"input": i}, timestamp_ms=ms(stamp))
        for i, stamp in enumerate(stamps)
    ]
    read = UsageRead(facts, [], True)
    october = retrieve_day(read, now=datetime(2009, 10, 31, 12, tzinfo=UTC), zone=zone)
    november = retrieve_day(read, now=datetime(2009, 11, 1, 12, tzinfo=UTC), zone=zone)
    assert october.day == date(2009, 10, 31)
    assert october.increments == (facts[0], facts[2])
    assert november.day == date(2009, 11, 1)
    assert november.increments == (facts[1], facts[3])


def test_out_of_range_timestamps_do_not_abort_a_valid_day():
    fact = UsageFact("pi", "valid", "incremental", {"input": 1}, ms("2026-01-02T12:00:00+00:00"))
    high = UsageFact("pi", "high", "incremental", {"input": 2}, 2**63 - 1)
    low = UsageFact("pi", "low", "cumulative", {"input": 3}, -(2**63))
    just_past_max = UsageFact("pi", "past-max", "incremental", {"input": 4}, 253402300800000)
    result = retrieve_day(
        UsageRead([high, fact, low, just_past_max], [], True),
        now=datetime(2026, 1, 2, tzinfo=UTC),
        zone=UTC,
    )
    assert result.increments == (fact,)
    assert result.observations == ()


@pytest.mark.parametrize(
    ("day", "timestamp_ms"),
    [(date.min, -62135596800001), (date.max, 253402300800000)],
)
def test_calendar_endpoint_with_adjacent_unrepresentable_timestamp_overflows(day, timestamp_ms):
    from ringleader.usage.export_core import partition_day

    fact = UsageFact("pi", "endpoint", "incremental", {"input": 1}, timestamp_ms)
    with pytest.raises(OverflowError):
        partition_day([fact], day=day, zone=UTC)


def test_pi_request_start_is_the_only_day_assignment():
    zone = ZoneInfo("America/New_York")
    fact = UsageFact(
        "pi",
        "native-pi-id",
        "incremental",
        {"input": 4},
        timestamp_ms=ms("2026-01-02T04:59:59+00:00"),
        record_timestamp_ms=ms("2026-01-02T05:00:01+00:00"),
    )
    missing = UsageFact(
        "pi", "second", "incremental", {"input": 1}, record_timestamp_ms=fact.record_timestamp_ms
    )
    read = UsageRead([fact, missing], [], True)
    start_day = retrieve_day(read, now=datetime(2026, 1, 1, 12, tzinfo=UTC), zone=zone)
    record_day = retrieve_day(read, now=datetime(2026, 1, 2, 12, tzinfo=UTC), zone=zone)
    assert start_day.increments == (fact,)
    assert record_day.increments == ()
    assert start_day.unallocated == record_day.unallocated == (missing,)
    assert start_day.increments[0].record_timestamp_ms == ms("2026-01-02T05:00:01+00:00")


def test_skipped_coverage_does_not_disappear_when_no_facts_exist():
    coverage = SourceCoverage("pi", Path("/synthetic/home"), "skipped", ("excluded",), False)
    result = retrieve_day(
        UsageRead([], [coverage], False), now=datetime(2026, 1, 1, tzinfo=UTC), zone=UTC
    )
    assert (result.increments, result.observations, result.unallocated) == ((), (), ())
    assert result.coverage == (coverage,)
    assert result.complete is False


def test_naive_clock_is_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        retrieve_day(UsageRead([], [], True), now=datetime(2026, 1, 1), zone=UTC)


def test_timestamp_on_day_matches_zone_bounds_and_ignores_out_of_range():
    berlin = ZoneInfo("Europe/Berlin")
    assert timestamp_on_day(ms("2026-07-01T21:59:59+00:00"), day=date(2026, 7, 1), zone=berlin)
    assert not timestamp_on_day(ms("2026-07-01T21:59:59+00:00"), day=date(2026, 7, 2), zone=berlin)
    assert timestamp_on_day(ms("2026-07-01T22:00:00+00:00"), day=date(2026, 7, 2), zone=berlin)
    assert not timestamp_on_day(ms("2026-07-01T22:00:00+00:00"), day=date(2026, 7, 1), zone=berlin)
    assert not timestamp_on_day(2**63 - 1, day=date(2026, 7, 2), zone=berlin)
    assert not timestamp_on_day(-(2**63), day=date(2026, 7, 2), zone=berlin)


def test_parent_session_id_preserved_through_retrieve_day():
    fact = UsageFact(
        "claude",
        "agent-1",
        "incremental",
        {"input": 5},
        timestamp_ms=ms("2026-07-01T22:05:00+00:00"),
        parent_session_id="top-session",
    )
    result = retrieve_day(
        UsageRead([fact], [], True),
        now=datetime(2026, 7, 2, 12, tzinfo=UTC),
        zone=ZoneInfo("Europe/Berlin"),
    )
    assert result.increments == (fact,)
    assert result.increments[0].parent_session_id == "top-session"
