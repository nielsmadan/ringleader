from __future__ import annotations

import math
from datetime import UTC, datetime
from pathlib import Path

from ..paths import state_dir
from .base import WindowSnapshot, as_dict
from .capture import (
    DEFAULT_TTL_SECONDS,
    CaptureError,
    optional_epoch_iso,
    parse_captured_at,
    read_capture_json,
    window_issue,
)
from .remote_types import QuotaWindow

__all__ = [
    "DEFAULT_TTL_SECONDS",
    "CaptureError",
    "default_capture_path",
    "read_capture",
    "read_capture_report",
    "read_windows",
    "read_windows_report",
]

_EPOCH_LEAK_FLOOR = 1000  # above this a "percentage" is the leaked resets_at epoch
_PERCENT_MAX = 100
_WINDOWS = {"five_hour": ("5h", 300), "seven_day": ("weekly", 10080)}
_QUOTA_WINDOWS = {"five_hour": ("5-hour", 300), "seven_day": ("Weekly", 10080)}


def default_capture_path() -> Path:
    return state_dir() / "claude-limits.json"


def _pct(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    if value < 0 or value > _EPOCH_LEAK_FLOOR:
        return None
    return float(_PERCENT_MAX) if value > _PERCENT_MAX else float(value)


def _window(key: str, label: str, minutes: int, value: object) -> tuple[QuotaWindow, str | None]:
    if value is None:
        return QuotaWindow(key, label, None, minutes, None), None
    if not isinstance(value, dict):
        return (
            QuotaWindow(key, label, None, minutes, None),
            f"{label} window has an invalid format.",
        )
    raw_pct = value.get("used_percentage")
    raw_reset = value.get("resets_at")
    pct = _pct(raw_pct)
    reset = optional_epoch_iso(raw_reset)
    issue = window_issue(
        label, raw_pct=raw_pct, parsed_pct=pct, raw_reset=raw_reset, parsed_reset=reset
    )
    return QuotaWindow(key, label, pct, minutes, reset), issue


def read_capture_report(
    path: Path, now: datetime | None = None
) -> tuple[str, tuple[QuotaWindow, ...], tuple[str, ...]] | None:
    """The capture's time, windows, and any per-window issues; None when there is no capture file."""
    body = read_capture_json(path, follow_symlinks=True)
    if body is None:
        return None
    current_time = datetime.now(UTC) if now is None else now
    captured = parse_captured_at(body.get("captured_at"), current_time, allow_float=True)
    limits = as_dict(body.get("rate_limits"))
    parsed = [
        _window(key, label, minutes, limits.get(key))
        for key, (label, minutes) in _QUOTA_WINDOWS.items()
        if key in limits
    ]
    windows = tuple(window for window, _ in parsed)
    issues = tuple(issue for _, issue in parsed if issue is not None)
    return captured, windows, issues


def read_capture(
    path: Path, now: datetime | None = None
) -> tuple[str, tuple[QuotaWindow, ...]] | None:
    """The capture's time and windows, however old; None when there is no capture file."""
    report = read_capture_report(path, now)
    if report is None:
        return None
    captured, windows, _ = report
    return captured, windows


def read_windows_report(
    path: str | Path, now: datetime, *, ttl_seconds: int = DEFAULT_TTL_SECONDS
) -> tuple[list[WindowSnapshot], str | None]:
    """Read current Claude windows and any plain-word capture or window error."""
    try:
        report = read_capture_report(Path(path), now)
    except CaptureError as exc:
        return [], str(exc)
    if report is None:
        return [], None
    captured, windows, issues = report
    age = now.timestamp() - datetime.fromisoformat(captured).timestamp()
    if age > ttl_seconds:
        return [], None
    out = [
        WindowSnapshot(
            source="claude",
            timestamp=captured,
            plan_type=None,
            window=_WINDOWS[window.key][0],
            window_minutes=_WINDOWS[window.key][1],
            used_percent=window.used_percent,
            resets_at=window.resets_at,
        )
        for window in windows
        if window.used_percent is not None and window.resets_at is not None
    ]
    return out, " ".join(issues) if issues else None


def read_windows(
    path: str | Path, now: datetime, *, ttl_seconds: int = DEFAULT_TTL_SECONDS
) -> list[WindowSnapshot]:
    windows, _ = read_windows_report(path, now, ttl_seconds=ttl_seconds)
    return windows
