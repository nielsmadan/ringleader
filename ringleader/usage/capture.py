from __future__ import annotations

import errno
import json
import math
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .remote_types import object_dict

DEFAULT_TTL_SECONDS = 600
MAX_CAPTURE_BYTES = 64 * 1024
FUTURE_TOLERANCE = timedelta(seconds=60)


class CaptureError(Exception):
    def __init__(self, reason: str = "The capture file is invalid.") -> None:
        super().__init__(reason)


def read_capture_json(path: Path, *, follow_symlinks: bool = False) -> dict[str, object] | None:
    """Read and parse a status-line capture JSON object, returning None if absent."""
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        if follow_symlinks and os.path.islink(path):
            raise CaptureError("The capture link target does not exist.") from exc
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CaptureError("The capture file is a symlink, which is not allowed.") from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise CaptureError("The capture file is not readable.") from exc
        if exc.errno == errno.EISDIR:
            raise CaptureError("The capture path is a directory, not a file.") from exc
        raise CaptureError("The capture file could not be read.") from exc

    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            raise CaptureError("The capture path is a directory, not a file.")
        if not stat.S_ISREG(mode):
            raise CaptureError("The capture path is not a regular file.")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            encoded = handle.read(MAX_CAPTURE_BYTES + 1)
    except OSError as exc:
        raise CaptureError("The capture file could not be read.") from exc
    finally:
        os.close(fd)

    if len(encoded) > MAX_CAPTURE_BYTES:
        raise CaptureError("The capture file is too large.")
    if not encoded.strip():
        raise CaptureError("The capture file is empty.")
    try:
        parsed = json.loads(encoded.decode("utf-8", errors="replace"))
        return object_dict(parsed)
    except (ValueError, RecursionError) as exc:
        raise CaptureError("The capture file is not valid JSON.") from exc


def parse_captured_at(value: object, now: datetime, *, allow_float: bool = False) -> str:
    """Validate and normalize a capture epoch timestamp, rejecting future times beyond tolerance."""
    if isinstance(value, bool):
        raise CaptureError("The capture timestamp is missing or invalid.")
    if not isinstance(value, (int, float) if allow_float else int):
        raise CaptureError("The capture timestamp is missing or invalid.")
    if isinstance(value, float):
        try:
            if not math.isfinite(value):
                raise CaptureError("The capture timestamp is missing or invalid.")
        except OverflowError as exc:
            raise CaptureError("The capture timestamp is out of range.") from exc
    if value <= 0:
        raise CaptureError("The capture timestamp is missing or invalid.")
    try:
        captured = datetime.fromtimestamp(int(value), UTC)
    except (OverflowError, ValueError, OSError) as exc:
        raise CaptureError("The capture timestamp is out of range.") from exc
    if captured > now + FUTURE_TOLERANCE:
        raise CaptureError("The capture timestamp is in the future.")
    return min(captured, now.astimezone(UTC)).isoformat()


def optional_epoch_iso(value: object) -> str | None:
    """Convert an optional finite epoch timestamp to an ISO-8601 UTC string."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
        return datetime.fromtimestamp(int(value), UTC).isoformat()
    except (OverflowError, ValueError, OSError):
        return None


def window_issue(
    label: str,
    *,
    raw_pct: object,
    parsed_pct: float | None,
    raw_reset: object,
    parsed_reset: str | None,
) -> str | None:
    """Plain-word description when a present window field is unusable; None when valid or absent."""
    bad_pct = raw_pct is not None and parsed_pct is None
    bad_reset = raw_reset is not None and parsed_reset is None
    if bad_pct and bad_reset:
        return f"{label} window has an invalid percentage and reset time."
    if bad_pct:
        return f"{label} window has an invalid percentage."
    if bad_reset:
        return f"{label} window has an invalid reset time."
    return None
