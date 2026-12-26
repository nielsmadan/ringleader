from __future__ import annotations

import fcntl
import json
import os
import signal
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

from .paths import ensure_state_dir

# Only guards against a hung protected section; never meant to cut a slow disk short.
DEFER_BOUND_SECONDS = 60.0
_DEFERRED_SIGNALS: tuple[int, ...] = (
    (signal.SIGTERM, signal.SIGHUP) if hasattr(signal, "SIGHUP") else (signal.SIGTERM,)
)


@dataclass
class _SignalState:
    lock: threading.RLock = field(default_factory=threading.RLock)
    defer_depth: int = 0
    pending_signal: int | None = None
    defer_expired: bool = False
    bound_timer: threading.Timer | None = None
    bound_seconds: float = DEFER_BOUND_SECONDS
    installed_depth: int = 0
    saved_handlers: dict[int, Any] = field(default_factory=dict)


_STATE = _SignalState()


@contextmanager
def publish_lock() -> Iterator[None]:
    lock_path = ensure_state_dir() / "publish.lock"
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _cancel_bound_timer_locked() -> None:
    if _STATE.bound_timer is not None:
        _STATE.bound_timer.cancel()
        _STATE.bound_timer = None


def _on_bound_expired() -> None:
    with _STATE.lock:
        if _STATE.defer_depth <= 0 or _STATE.pending_signal is None:
            return
        _STATE.defer_expired = True
        pending = _STATE.pending_signal
    os.kill(os.getpid(), pending)


def _start_bound_timer_locked() -> None:
    _cancel_bound_timer_locked()
    timer = threading.Timer(_STATE.bound_seconds, _on_bound_expired)
    timer.daemon = True
    _STATE.bound_timer = timer
    timer.start()


def _on_signal(signum: int, frame: FrameType | None) -> None:
    with _STATE.lock:
        if _STATE.defer_depth > 0 and not _STATE.defer_expired:
            if _STATE.pending_signal is None:
                _STATE.pending_signal = signum
                _start_bound_timer_locked()
            return
        _cancel_bound_timer_locked()
        prev = _STATE.saved_handlers.get(signum, signal.SIG_DFL)
        if not (callable(prev) and prev is not _on_signal):
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
    prev(signum, frame)


@contextmanager
def deferrable_signals() -> Iterator[None]:
    """Install process-wide SIGTERM/SIGHUP handlers that respect `sigterm_deferred`."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    with _STATE.lock:
        if _STATE.installed_depth == 0:
            _STATE.defer_expired = False
            for sig in _DEFERRED_SIGNALS:
                prev = signal.getsignal(sig)
                _STATE.saved_handlers[sig] = prev
                if prev is not signal.SIG_IGN and prev is not _on_signal:
                    signal.signal(sig, _on_signal)
        _STATE.installed_depth += 1
    try:
        yield
    finally:
        with _STATE.lock:
            _STATE.installed_depth -= 1
            if _STATE.installed_depth == 0:
                _cancel_bound_timer_locked()
                _STATE.pending_signal = None
                _STATE.defer_expired = False
                for sig, prev in _STATE.saved_handlers.items():
                    signal.signal(sig, prev)
                _STATE.saved_handlers.clear()


@contextmanager
def sigterm_deferred() -> Iterator[None]:
    """Defer SIGTERM and SIGHUP across all threads while this section is active."""
    with deferrable_signals():
        with _STATE.lock:
            _STATE.defer_depth += 1
        try:
            yield
        finally:
            pending: int | None = None
            with _STATE.lock:
                _STATE.defer_depth -= 1
                if _STATE.defer_depth == 0:
                    _cancel_bound_timer_locked()
                    pending = _STATE.pending_signal
                    _STATE.pending_signal = None
            if pending is not None:
                os.kill(os.getpid(), pending)


@contextmanager
def _try_lock(name: str) -> Iterator[bool]:
    lock_path = ensure_state_dir() / name
    with lock_path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def roundup_lock() -> AbstractContextManager[bool]:
    return _try_lock("roundup.lock")


def cleanup_lock() -> AbstractContextManager[bool]:
    return _try_lock("cleanup.lock")


def retention_lock() -> AbstractContextManager[bool]:
    return _try_lock("retention.lock")


class RegistryBusy(TimeoutError):
    """Another process held the registry lock past the caller's wait bound."""


@contextmanager
def registry_lock(path: Path, *, timeout: float | None = None) -> Iterator[None]:
    path = path.resolve()
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if timeout is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, timeout)
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RegistryBusy(
                            f"registry lock busy after {timeout:g}s: {lock_path}"
                        ) from exc
                    time.sleep(min(0.02, remaining))
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def sync_directory(path: Path, *, follow_symlinks: bool = False) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(raw_tmp)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        sync_directory(path.parent, follow_symlinks=True)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _distinct(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key appears twice in one object")
    return found


def loads_strict(text: str | bytes) -> Any:
    """JSON in which a repeated key is an error; `json.loads` lets the last one win."""
    return json.loads(text, object_pairs_hook=_distinct)
