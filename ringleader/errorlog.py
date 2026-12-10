from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import os
import shlex
import stat
import sys
import threading
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .paths import config_path, error_log_path

LOG_LIMIT = 1_000_000
ENTRY_LIMIT = 64_000
_OPEN_FLAGS = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
_ROTATE_ATTEMPTS = 3
_OWNER_ONLY = 0o600


def debug_flag(data: dict[str, Any]) -> bool:
    return data.get("debug") is True


def debug_enabled() -> bool:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and debug_flag(data)


def record(context: str, error: BaseException) -> None:
    try:
        if debug_enabled():
            _write_entry(context, "".join(traceback.format_exception(error)))
    except Exception:  # noqa: BLE001 -- the log must never replace the error it records
        return


def record_trace(context: str, trace: str) -> None:
    try:
        if debug_enabled():
            _write_entry(context, trace)
    except Exception:  # noqa: BLE001 -- the log must never replace the error it records
        return


def format_entry(
    context: str, trace: str, *, now: datetime, pid: int, version: str, argv: list[str]
) -> str:
    body = _capped(redacted(trace if trace.endswith("\n") else trace + "\n"))
    header = f"{now.isoformat()} pid {pid} rl {version} [{context}]\nargv: {shlex.join(argv)}\n"
    return f"{redacted(header)}{body}\n"


def redacted(text: str) -> str:
    from .compaction.redact import redact  # noqa: PLC0415 -- its patterns compile only on an error

    return redact(text)[0]


class ThreadCrashLog:
    def __init__(self, previous: Callable[[threading.ExceptHookArgs], object]) -> None:
        self._previous = previous

    def __call__(self, args: threading.ExceptHookArgs) -> None:
        if isinstance(args.exc_value, Exception):
            name = args.thread.name if args.thread is not None else "unknown"
            record(f"thread: {name}", args.exc_value)
        self._previous(args)


def append_rotating(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8", "replace")
    for _ in range(_ROTATE_ATTEMPTS):
        fd = os.open(path, _OPEN_FLAGS, _OWNER_ONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = os.fstat(fd)
            if current.st_size < LOG_LIMIT:
                if stat.S_IMODE(current.st_mode) != _OWNER_ONLY:
                    with contextlib.suppress(PermissionError):
                        os.fchmod(fd, _OWNER_ONLY)
                _write_all(fd, data)
                return
            if _same_file(current, path):
                os.replace(path, path.with_name(path.name + ".1"))
        finally:
            os.close(fd)


def _capped(body: str) -> str:
    if len(body) <= ENTRY_LIMIT:
        return body
    half = ENTRY_LIMIT // 2
    omitted = len(body) - 2 * half
    return f"{body[:half]}\n[{omitted} characters omitted]\n{body[-half:]}"


def _same_file(opened: os.stat_result, path: Path) -> bool:
    try:
        current = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


@functools.cache
def _version() -> str:
    from importlib import metadata  # noqa: PLC0415 -- only a written entry needs it

    try:
        return metadata.version("ringleader")
    except metadata.PackageNotFoundError:
        return "unknown"


def _write_entry(context: str, trace: str) -> None:
    text = format_entry(
        context, trace, now=datetime.now(UTC), pid=os.getpid(), version=_version(), argv=sys.argv
    )
    append_rotating(error_log_path(), text)
