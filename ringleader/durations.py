from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal, get_args

from .overview import parse_instant

type DurationUnit = Literal["d", "w", "mo", "y"]
UNITS: Final[tuple[DurationUnit, ...]] = get_args(DurationUnit.__value__)
ACCEPTED: Final = "0 (never) or <n>d, <n>w, <n>mo, <n>y with n >= 1"
_PATTERN: Final = re.compile(r"([1-9][0-9]*)(d|w|mo|y)")
_MONTHS_PER_YEAR: Final = 12
_APPROX_DAYS: Final[dict[DurationUnit, int]] = {"d": 1, "w": 7, "mo": 30, "y": 365}


@dataclass(frozen=True, slots=True)
class Duration:
    count: int
    unit: DurationUnit

    @property
    def never(self) -> bool:
        return self.count == 0

    def __str__(self) -> str:
        return "0" if self.never else f"{self.count}{self.unit}"


NEVER: Final = Duration(0, "d")


def parse_duration(text: str) -> Duration:
    if text == "0":
        return NEVER
    match = _PATTERN.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"invalid duration {text!r}: use {ACCEPTED}")
    unit = next(u for u in UNITS if u == match.group(2))
    return Duration(int(match.group(1)), unit)


def approximate_days(duration: Duration) -> int:
    return duration.count * _APPROX_DAYS[duration.unit]


def _minus_months(now: datetime, months: int) -> datetime:
    year, month = divmod(now.year * _MONTHS_PER_YEAR + now.month - 1 - months, _MONTHS_PER_YEAR)
    month += 1
    day = min(now.day, calendar.monthrange(year, month)[1])
    return now.replace(year=year, month=month, day=day)


def cutoff(now: datetime, duration: Duration) -> datetime | None:
    if duration.never:
        return None
    try:
        match duration.unit:
            case "d":
                return now - timedelta(days=duration.count)
            case "w":
                return now - timedelta(weeks=duration.count)
            case "mo":
                return _minus_months(now, duration.count)
            case "y":
                return _minus_months(now, duration.count * _MONTHS_PER_YEAR)
    except (ValueError, OverflowError):
        return datetime.min.replace(tzinfo=now.tzinfo)


def is_past(timestamp_iso: str | None, now: datetime, duration: Duration) -> bool:
    limit = cutoff(now, duration)
    if limit is None or not timestamp_iso:
        return False
    try:
        return parse_instant(timestamp_iso) <= limit
    except (ValueError, TypeError):
        return False
