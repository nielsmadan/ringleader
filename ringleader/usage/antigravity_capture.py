"""`rl usage capture antigravity`: save the quota from a status-line payload.

Runs on every status-line redraw, so it imports little: no typing, and argparse only for
help and mistakes. The file's rules are in docs/tech/json-contract.md, "Antigravity
status-line capture".
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import sys
import time
from datetime import datetime
from itertools import islice
from pathlib import Path

from ..paths import state_dir

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any, BinaryIO

FILE_NAME = "antigravity-limits.json"
_LOCK_NAME = "antigravity-limits.lock"
_TEMPORARY_PREFIX = ".antigravity-limits."
_VERSION = 1
_TTL_SECONDS = 600
_FUTURE_TOLERANCE_SECONDS = 60
_MAX_BUCKETS = 32
_MAX_PAYLOAD_BYTES = 1024 * 1024
_MAX_PREVIOUS_BYTES = 64 * 1024
_DEADLINE_SECONDS = 0.9  # under 1 s with the interpreter's start
_CLEANUP_SECONDS = 0.1
_BUCKET = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_RESET_TIME = re.compile(
    r"\d{4}-\d\d-\d\dT([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?"
    r"(Z|[+-]([01]\d|2[0-3]):[0-5]\d)",
    re.ASCII,
)


def _is_fraction(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1  # type: ignore[operator]


def _is_reset_time(value: object) -> bool:
    if not isinstance(value, str) or not _RESET_TIME.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _captured_bucket(bucket: object) -> dict[str, Any] | None:
    if not isinstance(bucket, dict):
        return None
    if bucket.get("disabled") is True:
        return {"disabled": True}
    remaining = bucket.get("remaining_fraction")
    if not _is_fraction(remaining):
        return None
    reset = bucket.get("reset_time")
    if not _is_reset_time(reset):
        return {"remaining_fraction": remaining}
    return {"remaining_fraction": remaining, "reset_time": reset}


def captured_quota(payload: object) -> dict[str, dict[str, Any]]:
    """The buckets of a status-line payload worth saving, holding only the listed fields."""
    quota = payload.get("quota") if isinstance(payload, dict) else None
    if not isinstance(quota, dict):
        return {}
    qualifying: Iterator[tuple[str, dict[str, Any]]] = (
        (name, captured)
        for name, bucket in quota.items()
        if _BUCKET.fullmatch(name) and (captured := _captured_bucket(bucket))
    )
    return dict(islice(qualifying, _MAX_BUCKETS))


def _shows_more_remaining(previous: object, current: dict[str, Any]) -> bool:
    if not isinstance(previous, dict) or "reset_time" not in current:
        return False
    remaining = previous.get("remaining_fraction")
    return (
        previous.get("reset_time") == current["reset_time"]
        and _is_fraction(remaining)
        and current["remaining_fraction"] > remaining
    )


def keeps_previous(previous: object, snapshot: dict[str, Any]) -> bool:
    """Whether the saved capture stands: it is newer, or the new one looks like an idle
    session's older figure."""
    if not isinstance(previous, dict) or previous.get("version") != _VERSION:
        return False
    captured_at, quota = previous.get("captured_at"), previous.get("quota")
    if type(captured_at) is not int or not isinstance(quota, dict):
        return False
    age = snapshot["captured_at"] - captured_at
    if age < 0:
        return bool(-age <= _FUTURE_TOLERANCE_SECONDS)
    return age < _TTL_SECONDS and any(
        _shows_more_remaining(quota.get(name), bucket) for name, bucket in snapshot["quota"].items()
    )


def _previous(path: Path) -> object:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return json.loads(os.read(fd, _MAX_PREVIOUS_BYTES))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)


def _replace(path: Path, snapshot: dict[str, Any]) -> None:
    temporary = path.with_name(f"{_TEMPORARY_PREFIX}{os.getpid()}.{os.urandom(6).hex()}")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(snapshot, handle)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def capture(payload: object, folder: Path, now: int) -> None:
    """Save the payload's quota under `folder`. Raises rather than waits for the lock."""
    quota = captured_quota(payload)
    if not quota:
        return
    snapshot = {"version": _VERSION, "captured_at": now, "quota": quota}
    folder.mkdir(parents=True, exist_ok=True)
    lock = os.open(folder / _LOCK_NAME, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = folder / FILE_NAME
        if not keeps_previous(_previous(path), snapshot):
            _replace(path, snapshot)
    finally:
        os.close(lock)


def _payload(stream: BinaryIO) -> object:
    encoded = stream.read(_MAX_PAYLOAD_BYTES + 1)
    if len(encoded) > _MAX_PAYLOAD_BYTES:
        # drained, so the writer of the pipe never sees it close early
        while stream.read(_MAX_PAYLOAD_BYTES):
            pass
        return None
    return json.loads(encoded)


class _Deadline(BaseException):
    """Unwinds past every handler, so the temporary file is removed on the way out."""


def _exit_now(*_: object) -> None:
    os._exit(0)


def _give_up(*_: object) -> None:
    signal.signal(signal.SIGALRM, _exit_now)
    signal.setitimer(signal.ITIMER_REAL, _CLEANUP_SECONDS)
    raise _Deadline


def _parsed_state_dir(argv: list[str]) -> str | None:
    import argparse  # noqa: PLC0415

    ap = argparse.ArgumentParser(
        prog="rl usage capture antigravity",
        description=(
            "Save the quota from an Antigravity status-line payload read on stdin. Prints "
            "nothing, never waits for the lock, gives up after about a second and exits 0 "
            "whether or not it saved anything; 2 means bad arguments."
        ),
    )
    ap.add_argument(
        "--state-dir", help="folder for the capture file (default: ringleader's state folder)"
    )
    state: str | None = ap.parse_args(argv).state_dir
    return state


def _state_dir_argument(argv: list[str]) -> str | None:
    match argv:
        case []:
            return None
        case ["--state-dir", folder] if not folder.startswith("-"):
            return folder
    return _parsed_state_dir(argv)


def main(argv: list[str]) -> int:
    signal.signal(signal.SIGALRM, _give_up)
    signal.setitimer(signal.ITIMER_REAL, _DEADLINE_SECONDS)
    try:
        chosen = _state_dir_argument(argv)
        folder = state_dir() if chosen is None else Path(chosen)
        # the payload holds paths and session details: no error may repeat it
        with contextlib.suppress(OSError, ValueError, RecursionError):
            capture(_payload(sys.stdin.buffer), folder, int(time.time()))
    except _Deadline:
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return 0
