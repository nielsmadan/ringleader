"""`rl usage capture codex`: save rate limits from one ended Codex rollout.

Runs from the session-end hook (3 s budget for Codex), so it reads only the rollout named
in the payload, scanning uncompressed `.jsonl` files backward from the end. The file's
rules are in docs/tech/json-contract.md, "Codex session-end capture".
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import signal
import stat
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from .. import exclusions
from ..compressed import is_transcript, is_zstd, open_text, uncompressed_path
from ..paths import state_dir

FILE_NAME = "codex-limits.json"
_LOCK_NAME = "codex-limits.lock"
_TEMPORARY_PREFIX = ".codex-limits."
_VERSION = 1
_DEFAULT_LIMIT_ID = "codex"
_LIMIT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MAX_BUCKETS = 32
_FUTURE_TOLERANCE_SECONDS = 60
_PERCENT_MAX = 1000
_MAX_MINUTES = 10_000_000
_MAX_LABEL_LENGTH = 64
_UUID_DASH_PARTS = 5
_SLOTS = ("primary", "secondary")
_TURN_BURST_SECONDS = 10.0
_MAX_PAYLOAD_BYTES = 1024 * 1024
_MAX_PREVIOUS_BYTES = 64 * 1024
_CHUNK_BYTES = 256 * 1024
_MAX_TAIL_BYTES = 16 * 1024 * 1024
_DEADLINE_SECONDS = 0.5
_LOCK_WAIT_SECONDS = 0.25
_LOCK_POLL_SECONDS = 0.005
_CLEANUP_SECONDS = 0.1
_SESSION_ID_KEYS = ("session_id", "sessionId")

type _SlotEntry = tuple[float, str | None, str | None, dict[str, int | float | None]]
type _Collected = dict[tuple[str, str], _SlotEntry]


def _rollout_session_id(path: Path) -> str:
    stem = uncompressed_path(path).stem
    parts = stem.split("-")
    return "-".join(parts[-_UUID_DASH_PARTS:]) if len(parts) >= _UUID_DASH_PARTS else stem


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except (OverflowError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _as_percent(value: object) -> float | None:
    numeric = _finite_float(value)
    if numeric is None or numeric < 0 or numeric > _PERCENT_MAX:
        return None
    return numeric


def _as_minutes(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_MINUTES else None


def _as_epoch(value: object) -> int | float | None:
    numeric = _finite_float(value)
    if numeric is None or numeric <= 0:
        return None
    try:
        datetime.fromtimestamp(int(numeric), UTC)
    except (OverflowError, ValueError, OSError):
        return None
    return int(numeric) if numeric.is_integer() else numeric


def _parse_iso_epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return round(parsed.timestamp(), 6)


def _clean_text(value: object, *, limit: int = _MAX_LABEL_LENGTH) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(char for char in value if char.isprintable()).strip()
    if not cleaned or len(cleaned) > limit:
        return None
    return cleaned


def _limit_id(limits: dict[str, Any]) -> str | None:
    raw = limits.get("limit_id")
    if raw is None or raw == "":
        return _DEFAULT_LIMIT_ID
    if not isinstance(raw, str) or _LIMIT_ID.fullmatch(raw) is None:
        return None
    return raw


def _default_codex_home() -> Path:
    return Path(os.path.realpath(Path.home() / ".codex"))


def _is_default_codex_env() -> bool:
    override = os.environ.get("CODEX_HOME")
    if not override:
        return True
    return Path(os.path.realpath(os.path.abspath(override))) == _default_codex_home()


def _default_rollout_path(raw_path: object) -> tuple[Path, Path] | None:
    if not isinstance(raw_path, str) or not raw_path or "\0" in raw_path:
        return None
    if not os.path.isabs(raw_path) or not _is_default_codex_env():
        return None
    rollout = Path(raw_path)
    if not is_transcript(rollout) or not uncompressed_path(rollout).name.startswith("rollout-"):
        return None
    sessions_root = Path(os.path.realpath(_default_codex_home() / "sessions"))
    resolved = Path(os.path.realpath(rollout))
    if not resolved.is_relative_to(sessions_root):
        return None
    return rollout, resolved


def _payload_session_id(payload: dict[str, Any]) -> str | None:
    for key in _SESSION_ID_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _is_excluded(rollout: Path, resolved: Path, session_id: str | None) -> bool:
    try:
        excluded = exclusions.current()
    except exclusions.ExclusionError:
        return True
    if not excluded:
        return False
    return (
        excluded.covers(rollout)
        or excluded.covers(resolved)
        or excluded.covers_session("codex", _rollout_session_id(rollout))
        or (session_id is not None and excluded.covers_session("codex", session_id))
    )


def _parse_token_record(line: bytes | str) -> tuple[float | None, dict[str, Any] | None]:
    if isinstance(line, bytes):
        if b'"token_count"' not in line:
            return None, None
    elif '"token_count"' not in line:
        return None, None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(record, dict):
        return None, None
    line_ts = _parse_iso_epoch(record.get("timestamp"))
    if line_ts is None:
        return None, None
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return line_ts, None
    limits = payload.get("rate_limits")
    return line_ts, limits if isinstance(limits, dict) else None


def _merge_slots(
    collected: _Collected, line: bytes | str, *, prefer_equal: bool = False
) -> tuple[float | None, float | None]:
    line_ts, limits = _parse_token_record(line)
    if line_ts is None or limits is None:
        return None, line_ts
    bucket = _limit_id(limits)
    if bucket is None:
        return None, line_ts
    limit_name = _clean_text(limits.get("limit_name"))
    if limit_name == bucket:
        limit_name = None
    plan = _clean_text(limits.get("plan_type"))
    found_ts: float | None = None
    for slot in _SLOTS:
        raw = limits.get(slot)
        if not isinstance(raw, dict):
            continue
        used = _as_percent(raw.get("used_percent"))
        if used is None:
            continue
        minutes = _as_minutes(raw.get("window_minutes"))
        resets = _as_epoch(raw.get("resets_at"))
        entry: dict[str, int | float | None] = {
            "used_percent": used,
            "window_minutes": minutes,
            "resets_at": resets,
        }
        found_ts = line_ts
        key = (bucket, slot)
        previous = collected.get(key)
        if previous is None or (line_ts >= previous[0] if prefer_equal else line_ts > previous[0]):
            collected[key] = (line_ts, limit_name, plan, entry)
    return found_ts, line_ts


def _scan_plain_backwards(path: Path) -> _Collected:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return _read_chunks_backwards(handle)
    finally:
        os.close(fd)


def _scan_body_backwards(
    body: bytes, collected: _Collected, newest_ts: float | None
) -> tuple[float | None, bool]:
    if b'"token_count"' not in body:
        return newest_ts, False
    for line in reversed(body.splitlines()):
        found_ts, line_ts = _merge_slots(collected, line)
        if found_ts is not None:
            if newest_ts is None or found_ts > newest_ts:
                newest_ts = found_ts
            elif newest_ts - found_ts > _TURN_BURST_SECONDS:
                return newest_ts, True
            continue
        if (
            newest_ts is not None
            and line_ts is not None
            and newest_ts - line_ts > _TURN_BURST_SECONDS
        ):
            return newest_ts, True
    return newest_ts, False


def _read_chunks_backwards(handle: BinaryIO) -> _Collected:
    pos = handle.seek(0, os.SEEK_END)
    collected: _Collected = {}
    newest_ts: float | None = None
    tail_parts: list[bytes] = []
    tail_bytes = 0
    tail_overflow = False
    while pos > 0:
        read_size = min(_CHUNK_BYTES, pos)
        pos -= read_size
        handle.seek(pos)
        chunk = handle.read(read_size)
        if not chunk:
            break
        if tail_overflow:
            newline = chunk.rfind(b"\n")
            if newline == -1:
                continue
            chunk = chunk[:newline]
            tail_parts = []
            tail_bytes = 0
            tail_overflow = False
        if pos > 0:
            newline = chunk.find(b"\n")
            if newline == -1:
                if tail_bytes + len(chunk) > _MAX_TAIL_BYTES:
                    tail_parts = []
                    tail_bytes = 0
                    tail_overflow = True
                else:
                    tail_parts.append(chunk)
                    tail_bytes += len(chunk)
                continue
            if tail_parts:
                tail_parts.append(chunk[newline + 1 :])
                body = b"".join(reversed(tail_parts))
                tail_parts = []
                tail_bytes = 0
            else:
                body = chunk[newline + 1 :]
            tail_parts.append(chunk[:newline])
            tail_bytes = newline
        elif tail_parts:
            tail_parts.append(chunk)
            body = b"".join(reversed(tail_parts))
            tail_parts = []
            tail_bytes = 0
        else:
            body = chunk
        newest_ts, done = _scan_body_backwards(body, collected, newest_ts)
        if done:
            return collected
    return collected


def _scan_zstd(path: Path) -> _Collected:
    collected: _Collected = {}
    with open_text(path, errors="replace") as handle:
        for line in handle:
            _merge_slots(collected, line, prefer_equal=True)
    return collected


def _build_snapshot(collected: _Collected, now: float) -> dict[str, Any] | None:
    if not collected:
        return None
    captured_at = max(ts for ts, _n, _p, _e in collected.values())
    if captured_at <= 0 or captured_at > now + _FUTURE_TOLERANCE_SECONDS:
        return None
    cutoff = captured_at - _TURN_BURST_SECONDS
    current = {key: value for key, value in collected.items() if value[0] >= cutoff}
    buckets: dict[str, dict[str, Any]] = {}
    plans: set[str] = set()
    for (bucket, slot), (_ts, limit_name, plan, entry) in sorted(current.items()):
        if bucket not in buckets and len(buckets) >= _MAX_BUCKETS:
            continue
        group = buckets.setdefault(bucket, {})
        if limit_name is not None and "limit_name" not in group:
            group["limit_name"] = limit_name
        group[slot] = entry
        if plan is not None:
            plans.add(plan)
    if not buckets:
        return None
    return {
        "version": _VERSION,
        "captured_at": captured_at,
        "plan_type": next(iter(plans)) if len(plans) == 1 else None,
        "limits": buckets,
    }


def snapshot_from_rollout(path: Path, now: float) -> dict[str, Any] | None:
    """Read the newest rate-limit snapshot from one Codex rollout."""
    collected = _scan_zstd(path) if is_zstd(path) else _scan_plain_backwards(path)
    return _build_snapshot(collected, now)


def keeps_previous(previous: object, snapshot: dict[str, Any], now: float) -> bool:
    """Whether the saved capture stands: it is valid and at least as new as `snapshot`."""
    if not isinstance(previous, dict) or previous.get("version") != _VERSION:
        return False
    previous_time = _finite_float(previous.get("captured_at"))
    if previous_time is None or not isinstance(previous.get("limits"), dict):
        return False
    if previous_time <= 0 or previous_time > now + _FUTURE_TOLERANCE_SECONDS:
        return False
    return float(snapshot["captured_at"]) <= previous_time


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
            json.dump(snapshot, handle, allow_nan=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _acquire_lock(path: Path, *, wait_seconds: float) -> int | None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        end = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= end:
                    os.close(fd)
                    return None
                time.sleep(_LOCK_POLL_SECONDS)
    except BaseException:
        os.close(fd)
        raise


def save_snapshot(snapshot: dict[str, Any], folder: Path, now: float) -> bool:
    """Atomically save `snapshot` under `folder` if it is newer than the saved file."""
    folder.mkdir(parents=True, exist_ok=True)
    lock = _acquire_lock(folder / _LOCK_NAME, wait_seconds=_LOCK_WAIT_SECONDS)
    if lock is None:
        return False
    try:
        path = folder / FILE_NAME
        if keeps_previous(_previous(path), snapshot, now):
            return False
        _replace(path, snapshot)
        return True
    finally:
        os.close(lock)


class _Deadline(BaseException):
    """Unwinds past handlers so any temporary file is removed on the way out."""


def _exit_now(*_: object) -> None:
    os._exit(0)


def _raise_deadline(*_: object) -> None:
    raise _Deadline


def _give_up_and_exit(*_: object) -> None:
    signal.signal(signal.SIGALRM, _exit_now)
    signal.setitimer(signal.ITIMER_REAL, _CLEANUP_SECONDS)
    raise _Deadline


def _capture_payload(raw: str | bytes, folder: Path, now: float) -> bool:
    if len(raw) > _MAX_PAYLOAD_BYTES:
        return False
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        return False
    located = _default_rollout_path(payload.get("transcript_path"))
    if located is None:
        return False
    rollout, resolved = located
    if _is_excluded(rollout, resolved, _payload_session_id(payload)):
        return False
    snapshot = snapshot_from_rollout(resolved, now)
    if snapshot is None:
        return False
    return save_snapshot(snapshot, folder, now)


def capture_from_hook_payload(
    raw: str | bytes,
    folder: Path | None = None,
    *,
    now: float | None = None,
    deadline_seconds: float = _DEADLINE_SECONDS,
) -> bool:
    """Capture rate limits from one Codex session-end hook payload. Never raises."""
    current_time = time.time() if now is None else now
    use_alarm = threading.current_thread() is threading.main_thread()
    previous_handler: Any = None
    previous_timer: tuple[float, float] = (0.0, 0.0)
    if use_alarm:
        previous_handler = signal.getsignal(signal.SIGALRM)
        previous_timer = signal.getitimer(signal.ITIMER_REAL)
        signal.signal(signal.SIGALRM, _raise_deadline)
        signal.setitimer(signal.ITIMER_REAL, deadline_seconds)
    try:
        with contextlib.suppress(OSError, ValueError, RecursionError, exclusions.SessionExcluded):
            target = state_dir() if folder is None else folder
            return _capture_payload(raw, target, current_time)
    except _Deadline:
        return False
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
            if previous_timer[0] > 0:
                signal.setitimer(signal.ITIMER_REAL, previous_timer[0], previous_timer[1])
    return False


def _read_stdin_bounded(stream: BinaryIO) -> bytes | None:
    encoded = stream.read(_MAX_PAYLOAD_BYTES + 1)
    if len(encoded) > _MAX_PAYLOAD_BYTES:
        while stream.read(_MAX_PAYLOAD_BYTES):
            pass
        return None
    return encoded


def _parsed_state_dir(argv: list[str]) -> str | None:
    import argparse  # noqa: PLC0415

    ap = argparse.ArgumentParser(
        prog="rl usage capture codex",
        description=(
            "Save rate limits from the rollout named by a Codex SessionEnd payload on stdin. "
            "Prints nothing, gives up after about half a second and exits 0 whether or not it "
            "saved anything; 2 means bad arguments."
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
    signal.signal(signal.SIGALRM, _give_up_and_exit)
    signal.setitimer(signal.ITIMER_REAL, _DEADLINE_SECONDS)
    try:
        chosen = _state_dir_argument(argv)
        with contextlib.suppress(OSError, ValueError, RecursionError, exclusions.SessionExcluded):
            folder = state_dir() if chosen is None else Path(chosen)
            raw = _read_stdin_bounded(sys.stdin.buffer)
            if raw is not None:
                _capture_payload(raw, folder, time.time())
    except _Deadline:
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return 0
