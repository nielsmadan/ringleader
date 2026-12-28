from __future__ import annotations

import json
import math
import os
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress

from .antigravity_limits import BUCKET_PATTERN, WINDOW_LABELS
from .provider_environment import REPORT_CREDENTIALS
from .remote_types import (
    MAX_WINDOWS,
    Diagnostic,
    InvalidPayload,
    QuotaWindow,
    SubscriptionData,
    object_dict,
    timestamp,
)

AGY_SECONDS = 20.0
MAX_OUTPUT = 2 * 1024 * 1024
MAX_STDERR = 16 * 1024
CHUNK_BYTES = 65536
QUIT_GRACE = 0.2
_WEEK_MINUTES = 7 * 24 * 60
_WINDOW_MINUTES = {"weekly": _WEEK_MINUTES, "5h": 5 * 60}
_UNSUPPORTED_MARKERS = (
    "unknown command",
    "unknown option",
    "unknown argument",
    "unrecognized option",
    "unrecognized command",
    "invalid option",
    "unexpected argument",
    "usage: agy",
)


class AntigravityUsageError(Exception):
    def __init__(self, code: str) -> None:
        self.diagnostic = Diagnostic(
            code,
            {
                "not_configured": (
                    "Install Antigravity CLI (agy) 1.6.2 or newer to read Antigravity subscription usage."
                ),
                "unsupported_version": "Antigravity subscription usage requires agy 1.6.2 or newer.",
                "not_signed_in": "Sign in to Antigravity to read its subscription usage.",
                "antigravity_timeout": "Antigravity subscription lookup exceeded its deadline.",
                "antigravity_output_limit": "Antigravity CLI exceeded its output limit.",
                "antigravity_protocol": "Antigravity CLI returned an invalid usage response.",
            }.get(code, "Antigravity CLI could not read subscription usage."),
        )
        super().__init__(self.diagnostic.message)


def _signal_group(pid: int, sig: int) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def _stop(child: subprocess.Popen[bytes]) -> None:
    _signal_group(child.pid, signal.SIGTERM)
    if child.poll() is None:
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=QUIT_GRACE)
    _signal_group(child.pid, signal.SIGKILL)
    if child.poll() is None:
        child.wait()
    for pipe in (child.stdin, child.stdout, child.stderr):
        if pipe is not None:
            pipe.close()


class _SignalExit(BaseException):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(128 + signum)


@contextmanager
def _piped_session(
    argv: Sequence[str], *, environment: Mapping[str, str]
) -> Iterator[subprocess.Popen[bytes]]:
    received: int | None = None
    ready = False

    def handle(signum: int, frame: object) -> None:
        nonlocal received
        if received is not None:
            return
        received = signum
        if ready:
            raise _SignalExit(signum)

    with ExitStack() as handlers:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous = signal.getsignal(signum)
                if previous != signal.SIG_IGN:
                    handlers.callback(signal.signal, signum, previous)
                    signal.signal(signum, handle)
        with suppress(_SignalExit), ExitStack() as cleanup:
            child = subprocess.Popen(
                list(argv),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
                start_new_session=True,
            )
            cleanup.callback(_stop, child)
            ready = True
            if received is not None:
                raise _SignalExit(received)
            yield child
    if received is not None:
        signal.raise_signal(received)
        raise AntigravityUsageError("antigravity_error")


def _drain_pipe(pipe_fd: int, buf: bytearray, *, limit: int) -> bool:
    while True:
        try:
            chunk = os.read(pipe_fd, CHUNK_BYTES)
        except BlockingIOError:
            return False
        if not chunk:
            return True
        buf.extend(chunk)
        if len(buf) > limit:
            raise AntigravityUsageError("antigravity_output_limit")


def _run_agy(
    executable: str,
    *,
    deadline: float,
    environment: Mapping[str, str],
    cancel: threading.Event | None = None,
) -> tuple[int, bytes, bytes]:
    if (cancel is not None and cancel.is_set()) or deadline <= time.monotonic():
        raise AntigravityUsageError("antigravity_timeout")
    argv = [executable, "usage", "--json"]
    with (
        _piped_session(argv, environment=environment) as child,
        selectors.DefaultSelector() as selector,
    ):
        assert child.stdin is not None and child.stdout is not None and child.stderr is not None
        child.stdin.close()
        stdout = bytearray()
        stderr = bytearray()
        for pipe in (child.stdout, child.stderr):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ)
        while selector.get_map():
            if cancel is not None and cancel.is_set():
                raise AntigravityUsageError("antigravity_timeout")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AntigravityUsageError("antigravity_timeout")
            ready = selector.select(min(remaining, 0.05))
            for key, _ in ready:
                buf = stdout if key.fileobj is child.stdout else stderr
                limit = MAX_OUTPUT if key.fileobj is child.stdout else MAX_STDERR
                if _drain_pipe(key.fd, buf, limit=limit):
                    selector.unregister(key.fileobj)
            if child.poll() is not None:
                for key in list(selector.get_map().values()):
                    buf = stdout if key.fileobj is child.stdout else stderr
                    limit = MAX_OUTPUT if key.fileobj is child.stdout else MAX_STDERR
                    _drain_pipe(key.fd, buf, limit=limit)
                    selector.unregister(key.fileobj)
                break
        while child.poll() is None:
            if cancel is not None and cancel.is_set():
                raise AntigravityUsageError("antigravity_timeout")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AntigravityUsageError("antigravity_timeout")
            try:
                returncode = child.wait(timeout=min(remaining, 0.05))
                break
            except subprocess.TimeoutExpired:
                if deadline <= time.monotonic():
                    raise AntigravityUsageError("antigravity_timeout") from None
        else:
            returncode = child.returncode
        return returncode, bytes(stdout), bytes(stderr)


def _classify_failure(stdout: bytes, stderr: bytes) -> AntigravityUsageError:
    combined = (stderr + b"\n" + stdout).decode("utf-8", errors="replace").lower()
    if "please sign in to view account usage" in combined or "not signed in" in combined:
        return AntigravityUsageError("not_signed_in")
    if any(marker in combined for marker in _UNSUPPORTED_MARKERS):
        return AntigravityUsageError("unsupported_version")
    return AntigravityUsageError("antigravity_error")


def read_usage(
    home: str | None = None,
    *,
    deadline: float | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, object]:
    effective = time.monotonic() + AGY_SECONDS
    if deadline is not None:
        effective = min(effective, deadline)
    executable = shutil.which("agy")
    if executable is None:
        raise AntigravityUsageError("not_configured")
    environment = {
        name: value for name, value in os.environ.items() if name not in REPORT_CREDENTIALS
    }
    if home is not None:
        environment["HOME"] = home
    try:
        returncode, stdout, stderr = _run_agy(
            executable, deadline=effective, environment=environment, cancel=cancel
        )
    except OSError:
        raise AntigravityUsageError("antigravity_error") from None
    if returncode != 0:
        raise _classify_failure(stdout, stderr)
    try:
        parsed = json.loads(stdout)
        return object_dict(parsed)
    except (ValueError, TypeError, RecursionError):
        raise AntigravityUsageError("antigravity_protocol") from None


def _used_percent(remaining: object) -> float | None:
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        return None
    value = float(remaining)
    if not math.isfinite(value) or not 0 <= value <= 1:
        return None
    return round(100 * (1 - value), 2)


def _reset_time(value: object) -> str | None:
    if value is None:
        return None
    try:
        return timestamp(value)
    except (InvalidPayload, ValueError, OverflowError):
        return None


def _window(raw_bucket: object) -> QuotaWindow | None:
    bucket = object_dict(raw_bucket)
    raw_id = bucket.get("id")
    if not isinstance(raw_id, str) or BUCKET_PATTERN.fullmatch(raw_id) is None:
        return None
    bucket_id = raw_id
    disabled = bucket.get("disabled", False) is not False
    used = None if disabled else _used_percent(bucket.get("remaining_fraction"))
    resets_at = None if disabled else _reset_time(bucket.get("reset_time"))
    window_kind = bucket.get("window")
    duration = _WINDOW_MINUTES.get(window_kind) if isinstance(window_kind, str) else None
    if duration is None and bucket_id.endswith("-weekly"):
        duration = _WEEK_MINUTES
    return QuotaWindow(
        bucket_id, WINDOW_LABELS.get(bucket_id, bucket_id), used, duration, resets_at
    )


def parse_usage(payload: object) -> SubscriptionData:
    try:
        raw = object_dict(payload)
        if raw.get("status") != "SUCCESS":
            raise InvalidPayload
        command = object_dict(raw.get("command"))
        if command.get("name") != "usage":
            raise InvalidPayload
        data = object_dict(command.get("data"))
        groups = data.get("groups")
        if not isinstance(groups, list) or len(groups) > MAX_WINDOWS:
            raise InvalidPayload
        windows: list[QuotaWindow] = []
        seen: set[str] = set()
        for raw_group in groups:
            group = object_dict(raw_group)
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                raise InvalidPayload
            for raw_bucket in buckets:
                window = _window(raw_bucket)
                if window is None or window.key in seen:
                    continue
                if len(windows) >= MAX_WINDOWS:
                    raise InvalidPayload
                seen.add(window.key)
                windows.append(window)
        return SubscriptionData(None, None, tuple(windows))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise InvalidPayload from None
