from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

from .key_http import get_json
from .remote_types import (
    InvalidPayload,
    JsonGet,
    QuotaWindow,
    SubscriptionData,
    number,
    object_dict,
    optional_timestamp,
)

LIMITS_URL = "https://api.factory.ai/api/billing/limits"
_POOLS = (("standard", "Standard"), ("core", "Droid Core"))
_WINDOWS = (("fiveHour", "5-hour", 300), ("weekly", "Weekly", 10080), ("monthly", "Monthly", None))


def fetch(
    key: str, *, transport: JsonGet, clock: Callable[[], datetime], deadline: float | None = None
) -> bytes:
    return get_json(
        LIMITS_URL, key, name="Factory", transport=transport, clock=clock, deadline=deadline
    )


def _reset(raw: dict[str, object], now: datetime) -> str | None:
    remaining = raw.get("secondsRemaining")
    if remaining is not None and number(remaining, nonnegative=True) > 0:
        return (now + timedelta(seconds=number(remaining))).astimezone(UTC).isoformat()
    end = optional_timestamp(raw.get("windowEnd"))
    return end if end is not None and datetime.fromisoformat(end) > now else None


def _window(key: str, label: str, minutes: int | None, raw: object, now: datetime) -> QuotaWindow:
    window = object_dict(raw)
    used = min(100.0, number(window["usedPercent"], nonnegative=True))
    resets = _reset(window, now)
    if resets is None and window.get("windowEnd") is not None:
        used = 0.0
    return QuotaWindow(key, label, used, minutes, resets)


def parse(body: bytes, *, now: datetime, secrets: Sequence[str] = ()) -> SubscriptionData:
    """Factory's billing limits: Standard and, when present, Droid Core windows."""
    try:
        raw = object_dict(json.loads(body))
        if any(secret and secret in body.decode("utf-8", "replace") for secret in secrets):
            raise InvalidPayload
        limits = raw.get("limits")
        if limits is None:
            return SubscriptionData(None, None, ())
        pools = object_dict(limits)
        windows = tuple(
            _window(
                f"{pool}:{slot}",
                title if pool == "standard" else f"{label} {title}",
                minutes,
                object_dict(pools[pool])[slot],
                now,
            )
            for pool, label in _POOLS
            if pools.get(pool) is not None
            for slot, title, minutes in _WINDOWS
        )
        return SubscriptionData(None, None, windows)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise InvalidPayload from None
