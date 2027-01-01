from __future__ import annotations

import json
import re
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

CREDITS_URL = "https://ai-gateway.vercel.sh/v1/credits"
_DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")


def fetch(
    key: str, *, transport: JsonGet, clock: Callable[[], datetime], deadline: float | None = None
) -> bytes:
    return get_json(
        CREDITS_URL,
        key,
        name="Vercel AI Gateway",
        transport=transport,
        clock=clock,
        deadline=deadline,
    )


def _amount(value: object) -> float:
    if isinstance(value, str):
        if _DECIMAL.fullmatch(value) is None:
            raise InvalidPayload
        return number(float(value))
    return number(value)


def _percent(used: float, limit: float) -> float:
    if limit <= 0:
        raise InvalidPayload
    return min(100.0, max(0.0, used / limit * 100))


def _rolling(window: dict[str, object]) -> QuotaWindow:
    used = _percent(_amount(window["used"]), _amount(window["limit"]))
    return QuotaWindow("rolling", "5-hour", used, 300, optional_timestamp(window.get("resets_at")))


def _monthly(token_pass: dict[str, object]) -> QuotaWindow:
    remaining = _amount(token_pass["remaining"])
    raw_granted = token_pass.get("granted")
    used = None
    if raw_granted is not None:
        granted = _amount(raw_granted)
        used = _percent(granted - remaining, granted)
    return QuotaWindow(
        "monthly", "Monthly", used, None, optional_timestamp(token_pass.get("resets_at"))
    )


def parse(body: bytes, *, secrets: Sequence[str] = ()) -> SubscriptionData:
    """Vercel Token Pass's limits; an account without the pass has no windows."""
    try:
        if any(secret and secret in body.decode("utf-8", "replace") for secret in secrets):
            raise InvalidPayload
        payload = object_dict(json.loads(body)).get("token_pass")
        if payload is None:
            return SubscriptionData(None, None, ())
        token_pass = object_dict(payload)
        window = token_pass.get("window")
        rolling = () if window is None else (_rolling(object_dict(window)),)
        return SubscriptionData("Token Pass", None, (*rolling, _monthly(token_pass)))
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise InvalidPayload from None
