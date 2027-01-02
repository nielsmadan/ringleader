from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from pathlib import Path

from ..paths import state_dir
from .capture import (
    DEFAULT_TTL_SECONDS,
    FUTURE_TOLERANCE,
    MAX_CAPTURE_BYTES,
    CaptureError,
    optional_epoch_iso,
    parse_captured_at,
    read_capture_json,
    window_issue,
)
from .remote_types import QuotaWindow, object_dict

__all__ = [
    "CAPTURE_VERSION",
    "DEFAULT_TTL_SECONDS",
    "LIMIT_ID_PATTERN",
    "MAX_BUCKETS",
    "MAX_CAPTURE_BYTES",
    "CaptureError",
    "default_capture_path",
    "read_capture",
    "read_capture_report",
]

CAPTURE_VERSION = 1
MAX_BUCKETS = 32
LIMIT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SLOTS = ("primary", "secondary")
_PERCENT_MAX = 1000
_MAX_LABEL_LENGTH = 64


def default_capture_path() -> Path:
    return state_dir() / "codex-limits.json"


def _pct(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    return float(value) if 0 <= value <= _PERCENT_MAX else None


def _minutes(value: object) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    if type(value) is int and value >= 0:
        return value, None
    return None, "invalid window duration"


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CaptureError("The Codex capture metadata field is invalid.")
    cleaned = "".join(char for char in value if char.isprintable()).strip()
    if not cleaned or len(cleaned) > _MAX_LABEL_LENGTH:
        return None
    return cleaned


def _captured_iso(value: object, now: datetime) -> str:
    validated = parse_captured_at(value, now, allow_float=True)
    if isinstance(value, float):
        precise = datetime.fromtimestamp(round(value, 6), UTC)
        if precise > now + FUTURE_TOLERANCE:
            raise CaptureError("The capture timestamp is in the future.")
        return min(precise, now.astimezone(UTC)).isoformat()
    return validated


def _window(bucket: str, label: str, slot: str, value: object) -> tuple[QuotaWindow, str | None]:
    key = f"{bucket}:{slot}"
    window_label = f"{label} {slot}"
    if value is None:
        return QuotaWindow(key, window_label, None, None, None), None
    if not isinstance(value, dict):
        return (
            QuotaWindow(key, window_label, None, None, None),
            f"{window_label} window has an invalid format.",
        )
    raw_pct = value.get("used_percent")
    raw_reset = value.get("resets_at")
    pct = _pct(raw_pct)
    reset = optional_epoch_iso(raw_reset)
    minutes, minutes_issue = _minutes(value.get("window_minutes"))
    issues = [
        part
        for part in (
            window_issue(
                window_label,
                raw_pct=raw_pct,
                parsed_pct=pct,
                raw_reset=raw_reset,
                parsed_reset=reset,
            ),
            f"{window_label} window has an invalid duration."
            if minutes_issue is not None
            else None,
        )
        if part is not None
    ]
    return QuotaWindow(key, window_label, pct, minutes, reset), " ".join(issues) if issues else None


def read_capture_report(
    path: Path, now: datetime
) -> tuple[str, str | None, tuple[QuotaWindow, ...], tuple[str, ...]] | None:
    """The capture's time, plan, windows, and any per-window issues; None when absent."""
    body = read_capture_json(path, follow_symlinks=False)
    if body is None:
        return None
    version = body.get("version")
    if type(version) is not int or version != CAPTURE_VERSION:
        raise CaptureError("The Codex capture version is unsupported.")
    try:
        limits = object_dict(body.get("limits"))
    except ValueError as exc:
        raise CaptureError("The Codex capture limits section is invalid.") from exc
    if len(limits) > MAX_BUCKETS:
        raise CaptureError("The Codex capture has too many limit buckets.")
    captured = _captured_iso(body.get("captured_at"), now)
    plan = _clean_text(body.get("plan_type"))
    windows: list[QuotaWindow] = []
    issues: list[str] = []
    for bucket in sorted(limits):
        if LIMIT_ID_PATTERN.fullmatch(bucket) is None:
            continue
        entry = limits[bucket]
        if not isinstance(entry, dict):
            issues.append(f"{bucket} bucket has an invalid format.")
            continue
        raw_name = entry.get("limit_name")
        label = _clean_text(raw_name) or bucket
        for slot in _SLOTS:
            if slot not in entry:
                continue
            window, issue = _window(bucket, label, slot, entry[slot])
            windows.append(window)
            if issue is not None:
                issues.append(issue)
    return captured, plan, tuple(windows), tuple(issues)


def read_capture(
    path: Path, now: datetime
) -> tuple[str, str | None, tuple[QuotaWindow, ...]] | None:
    """The capture's time, plan, and windows, however old; None when absent."""
    report = read_capture_report(path, now)
    if report is None:
        return None
    captured, plan, windows, _ = report
    return captured, plan, windows
