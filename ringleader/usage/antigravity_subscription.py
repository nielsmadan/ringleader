from __future__ import annotations

import json
import math
import os
import selectors
import shutil
import subprocess
import time
from collections.abc import Mapping
from contextlib import suppress

from . import remote_http
from .provider_environment import REPORT_CREDENTIALS
from .remote_types import (
    MAX_WINDOWS,
    Diagnostic,
    InvalidPayload,
    QuotaWindow,
    SubscriptionData,
    object_dict,
    safe_string,
    timestamp,
)

AGY_SECONDS = 20.0
MAX_OUTPUT = 2 * 1024 * 1024
MAX_STDERR = 16 * 1024
CHUNK_BYTES = 65536
QUIT_GRACE = 0.2
_WEEK_MINUTES = 7 * 24 * 60
_WINDOW_MINUTES = {"weekly": _WEEK_MINUTES, "5h": 5 * 60}
_LABELS = {"gemini-weekly": "Gemini weekly", "3p-weekly": "Third-party weekly"}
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


def _stop(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        with suppress(ProcessLookupError):
            child.terminate()
        try:
            child.wait(timeout=QUIT_GRACE)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                child.kill()
            child.wait()
    for pipe in (child.stdin, child.stdout, child.stderr):
        if pipe is not None:
            pipe.close()


def _run_agy(
    executable: str, *, deadline: float, environment: Mapping[str, str]
) -> tuple[int, bytes, bytes]:
    if deadline <= time.monotonic():
        raise AntigravityUsageError("antigravity_timeout")
    argv = [executable, "usage", "--json"]
    with (
        remote_http.piped_child(argv, _stop, environment=environment) as child,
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
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AntigravityUsageError("antigravity_timeout")
            ready = selector.select(remaining)
            if not ready:
                raise AntigravityUsageError("antigravity_timeout")
            for key, _ in ready:
                chunk = os.read(key.fd, CHUNK_BYTES)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if key.fileobj is child.stdout:
                    stdout.extend(chunk)
                    if len(stdout) > MAX_OUTPUT:
                        raise AntigravityUsageError("antigravity_output_limit")
                else:
                    stderr.extend(chunk)
                    if len(stderr) > MAX_STDERR:
                        raise AntigravityUsageError("antigravity_output_limit")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AntigravityUsageError("antigravity_timeout")
        try:
            returncode = child.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise AntigravityUsageError("antigravity_timeout") from None
        return returncode, bytes(stdout), bytes(stderr)


def _classify_failure(stdout: bytes, stderr: bytes) -> AntigravityUsageError:
    combined = (stderr + b"\n" + stdout).decode("utf-8", errors="replace").lower()
    if "please sign in to view account usage" in combined or "not signed in" in combined:
        return AntigravityUsageError("not_signed_in")
    if any(marker in combined for marker in _UNSUPPORTED_MARKERS):
        return AntigravityUsageError("unsupported_version")
    return AntigravityUsageError("antigravity_error")


def read_usage(home: str | None = None) -> dict[str, object]:
    deadline = time.monotonic() + AGY_SECONDS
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
            executable, deadline=deadline, environment=environment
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


def _window(raw_bucket: object) -> QuotaWindow:
    bucket = object_dict(raw_bucket)
    raw_id = bucket.get("id")
    bucket_id = safe_string(raw_id, limit=128)
    if not bucket_id or bucket_id != raw_id:
        raise InvalidPayload
    disabled = bucket.get("disabled", False) is not False
    used = None if disabled else _used_percent(bucket.get("remaining_fraction"))
    resets_at = None if disabled else _reset_time(bucket.get("reset_time"))
    window_kind = bucket.get("window")
    duration = _WINDOW_MINUTES.get(window_kind) if isinstance(window_kind, str) else None
    if duration is None and bucket_id.endswith("-weekly"):
        duration = _WEEK_MINUTES
    return QuotaWindow(bucket_id, _LABELS.get(bucket_id, bucket_id), used, duration, resets_at)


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
        for raw_group in groups:
            group = object_dict(raw_group)
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                raise InvalidPayload
            for raw_bucket in buckets:
                if len(windows) >= MAX_WINDOWS:
                    raise InvalidPayload
                windows.append(_window(raw_bucket))
        return SubscriptionData(None, None, tuple(windows))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise InvalidPayload from None
