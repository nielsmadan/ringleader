from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime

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

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
_METERS = (("rolling", "5-hour", 300), ("weekly", "Weekly", 10080), ("monthly", "Monthly", None))


def fetch(
    key: str, *, transport: JsonGet, clock: Callable[[], datetime], deadline: float | None = None
) -> bytes:
    return get_json(
        USAGE_URL, key, name="OpenCode Go", transport=transport, clock=clock, deadline=deadline
    )


def parse(body: bytes, *, secrets: Sequence[str] = ()) -> SubscriptionData:
    """OpenCode Go's usage meters: the rolling 5-hour, weekly and monthly limits."""
    try:
        if any(secret and secret in body.decode("utf-8", "replace") for secret in secrets):
            raise InvalidPayload
        usage = object_dict(object_dict(json.loads(body))["usage"])
        windows = tuple(
            QuotaWindow(
                key,
                label,
                min(100.0, number(object_dict(usage[key])["percent"], nonnegative=True)),
                minutes,
                optional_timestamp(object_dict(usage[key]).get("resetsAt")),
            )
            for key, label, minutes in _METERS
            if usage.get(key) is not None
        )
        return SubscriptionData("Go", None, windows)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise InvalidPayload from None
