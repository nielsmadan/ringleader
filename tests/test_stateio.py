import multiprocessing
import os
import signal
import threading
import time

import pytest
from ringleader import stateio


def test_atomic_write_bytes_replaces_complete_file(tmp_path):
    target = tmp_path / "state.json"
    target.write_bytes(b"old")
    stateio.atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"new"
    assert target.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.glob(".state.json.*.tmp")) == []


def test_atomic_write_bytes_keeps_old_file_when_replace_fails(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    target.write_bytes(b"old")
    monkeypatch.setattr(os, "replace", lambda *_: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError, match="boom"):
        stateio.atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"old"
    assert list(tmp_path.glob(".state.json.*.tmp")) == []


def _try_lock(state_root, ready_path, entered_path):
    os.environ["XDG_DATA_HOME"] = state_root
    ready_path.write_text("ready")
    with stateio.publish_lock():
        entered_path.write_text("entered")


def _wait_for_path(path):
    for _ in range(20):
        if path.exists():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {path}")


def test_publish_lock_blocks_another_process(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    context = multiprocessing.get_context("fork")
    ready = tmp_path / "ready"
    entered = tmp_path / "entered"
    with stateio.publish_lock():
        child = context.Process(target=_try_lock, args=(str(tmp_path), ready, entered))
        child.start()
        _wait_for_path(ready)
        time.sleep(0.1)
        assert entered.exists() is False
    _wait_for_path(entered)
    child.join(2)
    assert child.exitcode == 0


def test_atomic_write_bytes_succeeds_through_symlinked_parent(tmp_path):
    parent = tmp_path / "actual"
    parent.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(parent, target_is_directory=True)
    target = parent / "state.json"
    target.write_bytes(b"previous")
    stateio.atomic_write_bytes(alias / target.name, b"new")
    assert target.read_bytes() == b"new"


def test_sigterm_deferred_holds_signal_across_threads_until_section_closes():
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def worker():
        with stateio.sigterm_deferred():
            entered.set()
            release.wait(timeout=5.0)
            finished.set()

    previous = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(143)))
    try:
        with stateio.deferrable_signals():
            thread = threading.Thread(target=worker)
            thread.start()
            assert entered.wait(timeout=2.0)
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
            assert finished.is_set() is False
            release.set()
            with pytest.raises(SystemExit) as exited:
                thread.join(timeout=2.0)
                time.sleep(0.2)
            assert exited.value.code == 143
            assert finished.is_set()
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_sigterm_deferred_bound_terminates_hung_section(monkeypatch):
    monkeypatch.setattr(stateio._STATE, "bound_seconds", 0.05)
    entered = threading.Event()
    release = threading.Event()

    def worker():
        with stateio.sigterm_deferred():
            entered.set()
            release.wait(timeout=2.0)

    previous = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(143)))
    thread = threading.Thread(target=worker, daemon=True)
    try:
        with stateio.deferrable_signals():
            thread.start()
            assert entered.wait(timeout=2.0)
            os.kill(os.getpid(), signal.SIGTERM)
            with pytest.raises(SystemExit) as exited:
                time.sleep(1.0)
            assert exited.value.code == 143
            assert stateio._STATE.defer_expired is True
        assert stateio._STATE.defer_expired is False
    finally:
        release.set()
        thread.join(timeout=2.0)
        signal.signal(signal.SIGTERM, previous)
