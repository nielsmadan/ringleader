from __future__ import annotations

import json
import math
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from ..paths import state_dir
from .base import WindowSnapshot, as_dict
from .remote_types import QuotaWindow

DEFAULT_TTL_SECONDS = 600
_EPOCH_LEAK_FLOOR = 1000  # above this a "percentage" is the leaked resets_at epoch
_PERCENT_MAX = 100
_WINDOWS = {"five_hour": ("5h", 300), "seven_day": ("weekly", 10080)}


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
    if value > _EPOCH_LEAK_FLOOR:
        return None
    return float(_PERCENT_MAX) if value > _PERCENT_MAX else float(value)


def _epoch_iso(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    try:
        return datetime.fromtimestamp(int(value), UTC).isoformat()
    except (OverflowError, ValueError, OSError):
        return None


def read_windows(
    path: str | Path, now: datetime, *, ttl_seconds: int = DEFAULT_TTL_SECONDS
) -> list[WindowSnapshot]:
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    body = as_dict(body)
    captured = _epoch_iso(body.get("captured_at"))
    if captured is None:
        return []
    age = now.timestamp() - datetime.fromisoformat(captured).timestamp()
    if age > ttl_seconds:
        return []

    out = []
    limits = as_dict(body.get("rate_limits"))
    for key, (window, minutes) in _WINDOWS.items():
        w = as_dict(limits.get(key))
        pct = _pct(w.get("used_percentage"))
        resets = _epoch_iso(w.get("resets_at"))
        if pct is None or resets is None:
            continue
        out.append(
            WindowSnapshot(
                source="claude",
                timestamp=captured,
                plan_type=None,
                window=window,
                window_minutes=minutes,
                used_percent=pct,
                resets_at=resets,
            )
        )
    return out


class CaptureError(Exception):
    pass


_QUOTA_WINDOWS = {"five_hour": ("5-hour", 300), "seven_day": ("Weekly", 10080)}


def _read_text(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        if os.path.islink(path):
            raise CaptureError from exc
        return None
    except OSError as exc:
        raise CaptureError from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CaptureError
        with os.fdopen(fd, encoding="utf-8", errors="replace", closefd=False) as handle:
            return handle.read()
    except OSError as exc:
        raise CaptureError from exc
    finally:
        os.close(fd)


def read_capture(path: Path) -> tuple[str, tuple[QuotaWindow, ...]] | None:
    """The capture's time and windows, however old; None when there is no capture file."""
    text = _read_text(path)
    if text is None:
        return None
    try:
        body = as_dict(json.loads(text))
    except (ValueError, RecursionError) as exc:
        raise CaptureError from exc
    captured = _epoch_iso(body.get("captured_at"))
    if captured is None:
        raise CaptureError
    limits = as_dict(body.get("rate_limits"))
    windows = tuple(
        QuotaWindow(
            key,
            label,
            _pct(as_dict(limits.get(key)).get("used_percentage")),
            minutes,
            _epoch_iso(as_dict(limits.get(key)).get("resets_at")),
        )
        for key, (label, minutes) in _QUOTA_WINDOWS.items()
        if key in limits
    )
    return captured, windows
