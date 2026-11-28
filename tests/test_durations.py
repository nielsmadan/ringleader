from datetime import UTC, datetime

import pytest
from ringleader.durations import NEVER, Duration, cutoff, is_past, parse_duration

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("text", ["0", "1d", "3w", "4mo", "12mo", "2y", "30d"])
def test_parse_round_trips_to_canonical_text(text):
    assert str(parse_duration(text)) == text


def test_parse_reads_count_and_unit():
    assert parse_duration("4mo") == Duration(4, "mo")
    assert parse_duration("0") == NEVER and NEVER.never


@pytest.mark.parametrize("text", ["-1", "4", "4m", "1.5w", "0d", "", "mo", "04d", " 4d", "4D"])
def test_parse_rejects_with_the_accepted_forms(text):
    with pytest.raises(ValueError, match="<n>mo"):
        parse_duration(text)


@pytest.mark.parametrize(
    ("duration", "expected"),
    [
        ("10d", datetime(2026, 11, 17, 12, 0, tzinfo=UTC)),
        ("2w", datetime(2026, 11, 13, 12, 0, tzinfo=UTC)),
        ("4mo", datetime(2026, 7, 27, 12, 0, tzinfo=UTC)),
        ("12mo", datetime(2025, 11, 27, 12, 0, tzinfo=UTC)),
        ("1y", datetime(2025, 11, 27, 12, 0, tzinfo=UTC)),
        ("11mo", datetime(2025, 12, 27, 12, 0, tzinfo=UTC)),
    ],
)
def test_cutoff_is_calendar_arithmetic(duration, expected):
    assert cutoff(NOW, parse_duration(duration)) == expected


def test_cutoff_clamps_the_day_to_month_end():
    assert cutoff(datetime(2026, 3, 31, tzinfo=UTC), Duration(1, "mo")) == datetime(
        2026, 2, 28, tzinfo=UTC
    )
    assert cutoff(datetime(2024, 2, 29, tzinfo=UTC), Duration(1, "y")) == datetime(
        2023, 2, 28, tzinfo=UTC
    )


def test_cutoff_is_none_when_never_and_minimal_when_out_of_range():
    assert cutoff(NOW, NEVER) is None
    assert cutoff(NOW, Duration(9999, "y")) == datetime.min.replace(tzinfo=UTC)


def test_is_past_includes_the_exact_cutoff():
    d = Duration(7, "d")
    assert is_past("2026-11-20T12:00:00+00:00", NOW, d)
    assert not is_past("2026-11-20T12:00:01+00:00", NOW, d)


def test_is_past_reads_naive_timestamps_as_utc():
    assert is_past("2026-01-01T00:00:00", NOW, Duration(4, "mo"))
    assert not is_past("2026-11-01T00:00:00", NOW, Duration(4, "mo"))


def test_is_past_accepts_offset_timestamps():
    assert is_past("2026-01-01T05:00:00+05:00", NOW, Duration(4, "mo"))


@pytest.mark.parametrize("stamp", [None, "", "garbage", "2026-13-45"])
def test_is_past_is_false_for_a_missing_or_unparseable_timestamp(stamp):
    assert is_past(stamp, NOW, Duration(1, "d")) is False


def test_is_past_is_false_when_never():
    assert is_past("2000-01-01T00:00:00+00:00", NOW, NEVER) is False
