from __future__ import annotations

import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..paths import state_dir
from .remote_types import QuotaWindow, object_dict, timestamp

CAPTURE_VERSION = 1
DEFAULT_TTL_SECONDS = 600
MAX_CAPTURE_BYTES = 64 * 1024
MAX_BUCKETS = 32
_FUTURE_TOLERANCE = timedelta(seconds=60)
BUCKET_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
WINDOW_LABELS = {
    "gemini-weekly": "Gemini weekly",
    "gemini-5h": "Gemini 5-hour",
    "3p-weekly": "Third-party weekly",
    "3p-5h": "Third-party 5-hour",
}
_WEEK_MINUTES = 7 * 24 * 60


class CaptureError(Exception):
    pass


def default_capture_path() -> Path:
    return state_dir() / "antigravity-limits.json"


def _read(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CaptureError from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CaptureError
        with os.fdopen(fd, "rb", closefd=False) as handle:
            encoded = handle.read(MAX_CAPTURE_BYTES + 1)
    except OSError as exc:
        raise CaptureError from exc
    finally:
        os.close(fd)
    if len(encoded) > MAX_CAPTURE_BYTES:
        raise CaptureError
    return encoded


def _captured_at(value: object, now: datetime) -> str:
    if type(value) is not int or value <= 0:
        raise CaptureError
    try:
        captured = datetime.fromtimestamp(value, UTC)
    except (OverflowError, ValueError, OSError) as exc:
        raise CaptureError from exc
    if captured > now + _FUTURE_TOLERANCE:
        raise CaptureError
    return min(captured, now.astimezone(UTC)).isoformat()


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
    encoded = _read(path)
    if encoded is None:
        return None
    try:
        body = object_dict(json.loads(encoded))
        quota = object_dict(body.get("quota"))
    except (ValueError, RecursionError) as exc:
        raise CaptureError from exc
    version = body.get("version")
    if type(version) is not int or version != CAPTURE_VERSION or len(quota) > MAX_BUCKETS:
        raise CaptureError
    captured = _captured_at(body.get("captured_at"), now)
    windows = tuple(
        _window(name, quota[name]) for name in sorted(quota) if BUCKET_PATTERN.fullmatch(name)
    )
    return captured, windows
