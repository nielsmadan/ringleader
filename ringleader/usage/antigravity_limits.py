from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from ..paths import state_dir
from .capture import (
    DEFAULT_TTL_SECONDS,
    MAX_CAPTURE_BYTES,
    CaptureError,
    parse_captured_at,
    read_capture_json,
)
from .remote_types import QuotaWindow, object_dict, timestamp

__all__ = [
    "BUCKET_PATTERN",
    "CAPTURE_VERSION",
    "DEFAULT_TTL_SECONDS",
    "MAX_BUCKETS",
    "MAX_CAPTURE_BYTES",
    "WINDOW_LABELS",
    "CaptureError",
    "default_capture_path",
    "read_capture",
]

CAPTURE_VERSION = 1
MAX_BUCKETS = 32
BUCKET_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
WINDOW_LABELS = {
    "gemini-weekly": "Gemini weekly",
    "gemini-5h": "Gemini 5-hour",
    "3p-weekly": "Third-party weekly",
    "3p-5h": "Third-party 5-hour",
}
_WEEK_MINUTES = 7 * 24 * 60


def default_capture_path() -> Path:
    return state_dir() / "antigravity-limits.json"


def _used_percent(remaining: object) -> float | None:
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        return None
    return round(100 * (1 - remaining), 2) if 0 <= remaining <= 1 else None


def _reset_time(value: object) -> str | None:
    try:
        return timestamp(value)
    except (ValueError, OverflowError):
        return None


def _window(name: str, value: object) -> QuotaWindow:
    bucket = value if isinstance(value, dict) else {}
    if bucket.get("disabled", False) is not False:
        bucket = {}
    return QuotaWindow(
        name,
        WINDOW_LABELS.get(name, name),
        _used_percent(bucket.get("remaining_fraction")),
        _WEEK_MINUTES if name.endswith("-weekly") else None,
        _reset_time(bucket.get("reset_time")),
    )


def read_capture(path: Path, now: datetime) -> tuple[str, tuple[QuotaWindow, ...]] | None:
    """The capture's time and windows, however old; None when there is no capture file."""
    body = read_capture_json(path, follow_symlinks=False)
    if body is None:
        return None
    try:
        quota = object_dict(body.get("quota"))
    except ValueError as exc:
        raise CaptureError("The Antigravity capture quota section is invalid.") from exc
    version = body.get("version")
    if type(version) is not int or version != CAPTURE_VERSION:
        raise CaptureError("The Antigravity capture version is unsupported.")
    if len(quota) > MAX_BUCKETS:
        raise CaptureError("The Antigravity capture has too many quota buckets.")
    captured = parse_captured_at(body.get("captured_at"), now, allow_float=False)
    windows = tuple(
        _window(name, quota[name]) for name in sorted(quota) if BUCKET_PATTERN.fullmatch(name)
    )
    return captured, windows
