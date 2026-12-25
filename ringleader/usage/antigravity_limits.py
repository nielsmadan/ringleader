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
    window_issue,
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
    "read_capture_report",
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


def _window(name: str, value: object) -> tuple[QuotaWindow, str | None]:
    label = WINDOW_LABELS.get(name, name)
    duration = _WEEK_MINUTES if name.endswith("-weekly") else None
    if value is None:
        return QuotaWindow(name, label, None, duration, None), None
    if not isinstance(value, dict):
        return QuotaWindow(
            name, label, None, duration, None
        ), f"{label} window has an invalid format."
    if value.get("disabled", False) is not False:
        return QuotaWindow(name, label, None, duration, None), None
    raw_pct = value.get("remaining_fraction")
    raw_reset = value.get("reset_time")
    pct = _used_percent(raw_pct)
    reset = _reset_time(raw_reset)
    issue = window_issue(
        label, raw_pct=raw_pct, parsed_pct=pct, raw_reset=raw_reset, parsed_reset=reset
    )
    return QuotaWindow(name, label, pct, duration, reset), issue


def read_capture_report(
    path: Path, now: datetime
) -> tuple[str, tuple[QuotaWindow, ...], tuple[str, ...]] | None:
    """The capture's time, windows, and any per-window issues; None when there is no capture file."""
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
    parsed = [
        _window(name, quota[name]) for name in sorted(quota) if BUCKET_PATTERN.fullmatch(name)
    ]
    windows = tuple(window for window, _ in parsed)
    issues = tuple(issue for _, issue in parsed if issue is not None)
    return captured, windows, issues


def read_capture(path: Path, now: datetime) -> tuple[str, tuple[QuotaWindow, ...]] | None:
    """The capture's time and windows, however old; None when there is no capture file."""
    report = read_capture_report(path, now)
    if report is None:
        return None
    captured, windows, _ = report
    return captured, windows
