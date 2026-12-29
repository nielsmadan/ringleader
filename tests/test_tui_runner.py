import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from ringleader.tui import runner
from ringleader.tui.runner import run_rl


def _script(tmp_path, body):
    path = tmp_path / "fake-python"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_gone(pid, timeout=3.0):
    deadline = time.monotonic() + timeout
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not _alive(pid)


def test_help_runs_the_real_cli():
    run = run_rl(["--help"], cancelled=lambda: False, columns=80)
    assert run.returncode == 0
    assert "usage: rl" in run.output
    assert run.argv == ("--help",)


def test_a_ringleader_package_in_the_cwd_does_not_shadow_the_real_cli(tmp_path, monkeypatch):
    planted = tmp_path / "ringleader"
    planted.mkdir()
    (planted / "__init__.py").write_text("")
    (planted / "__main__.py").write_text("print('planted code ran')\n")
    monkeypatch.chdir(tmp_path)
    run = run_rl(["--help"], cancelled=lambda: False, columns=80)
    assert run.returncode == 0
    assert "usage: rl" in run.output


def test_columns_and_plain_terminal_reach_the_child(tmp_path):
    python = _script(tmp_path, 'echo "$COLUMNS $TERM $NO_COLOR"\n')
    run = run_rl(["x"], cancelled=lambda: False, columns=123, python=python)
    assert run.output.strip() == "123 dumb 1"


def test_an_explicit_env_replaces_the_inherited_one(tmp_path):
    python = _script(tmp_path, 'echo "$MARKER"\n')
    run = run_rl(
        ["x"], cancelled=lambda: False, columns=80, python=python, env={"MARKER": "isolated"}
    )
    assert run.output.strip() == "isolated"


def test_nonzero_exit_and_stderr_are_captured(tmp_path):
    python = _script(tmp_path, "echo oops >&2\nexit 3\n")
    run = run_rl(["x"], cancelled=lambda: False, columns=80, python=python)
    assert (run.returncode, run.output.strip()) == (3, "oops")


def test_cancelling_kills_the_child_and_its_grandchild(tmp_path):
    pids = tmp_path / "pids"
    python = _script(tmp_path, f"sleep 60 &\necho $! > {pids}\necho $$ >> {pids}\nwait\n")
    started = time.monotonic()

    def cancelled():
        return pids.exists() and len(pids.read_text().split()) == 2

    run = run_rl(["x"], cancelled=cancelled, columns=80, python=python)
    grandchild, child = (int(p) for p in Path(pids).read_text().split())
    assert run.returncode is None
    assert time.monotonic() - started < 3.0
    assert _wait_gone(child)
    assert _wait_gone(grandchild)


@pytest.mark.parametrize("failed_stage", ["reader", "cancel check"])
def test_an_exception_after_launch_reaps_the_child(tmp_path, monkeypatch, failed_stage):
    python = _script(tmp_path, "exec sleep 60\n")
    popen = runner.subprocess.Popen
    start = threading.Thread.start
    children = []

    def spawn(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    def start_reader(thread):
        if failed_stage == "reader" and thread.name == "rl-run-reader":
            raise RuntimeError("fixture launch failure")
        start(thread)

    def cancelled():
        raise RuntimeError("fixture launch failure")

    monkeypatch.setattr(runner.subprocess, "Popen", spawn)
    monkeypatch.setattr(threading.Thread, "start", start_reader)

    try:
        with pytest.raises(RuntimeError, match="fixture launch failure"):
            run_rl(["x"], cancelled=cancelled, columns=80, python=python, timeout=5)
        (child,) = children
        assert child.returncode in (-signal.SIGTERM, -signal.SIGKILL)
        with pytest.raises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
                child.wait(timeout=5)


def test_output_beyond_the_cap_is_truncated_with_a_marker(tmp_path, monkeypatch):
    monkeypatch.setattr("ringleader.tui.runner.MAX_OUTPUT_CHARS", 50)
    python = _script(tmp_path, "yes xxxxxxxxx | head -n 1000\n")
    run = run_rl(["x"], cancelled=lambda: False, columns=80, python=python)
    assert run.output.endswith("\n[output truncated]")
    assert run.output.count("x") <= 50


def test_structured_stdout_rejects_a_truncated_document(tmp_path, monkeypatch):
    monkeypatch.setattr("ringleader.tui.runner.MAX_OUTPUT_CHARS", 2)
    python = _script(tmp_path, "printf '[] '\nprintf 'diagnostic\\n' >&2\n")
    run = run_rl(["x"], cancelled=lambda: False, columns=80, python=python, stdout_only=True)
    assert (run.returncode, run.output) == (0, "")


def test_a_child_past_the_deadline_is_stopped_and_marked(tmp_path, monkeypatch):
    ready = tmp_path / "ready"
    python = _script(tmp_path, f"echo started\necho $$ > {ready}\nexec sleep 60\n")

    def clock():
        started = ready.exists() and ready.read_text().endswith("\n")
        return time.monotonic() + (5.0 if started else 0.0)

    monkeypatch.setattr(
        "ringleader.tui.runner.time", SimpleNamespace(monotonic=clock, sleep=time.sleep)
    )
    run = run_rl(["x"], cancelled=lambda: False, columns=80, python=python, timeout=5.0)
    assert run.returncode is None
    assert run.output.startswith("started")
    assert run.output.endswith("[timed out after 5s]")
    assert _wait_gone(int(ready.read_text()))


def test_non_utf8_bytes_are_replaced_not_fatal(tmp_path):
    python = _script(tmp_path, "printf 'a\\377b\\n'\n")
    run = run_rl(["x"], cancelled=lambda: False, columns=80, python=python)
    assert run.output.strip() == "a\ufffdb"


def test_a_grandchild_holding_the_pipe_open_does_not_leak_the_reader(tmp_path, monkeypatch):
    monkeypatch.setattr("ringleader.tui.runner.READER_JOIN_SECONDS", 0.2)
    pids = tmp_path / "pids"
    pids_tmp = tmp_path / "pids.tmp"
    escape = (
        "import os, pathlib, subprocess; "
        "p = subprocess.Popen(['sleep', '30'], start_new_session=True); "
        f"pathlib.Path({str(pids_tmp)!r}).write_text(str(p.pid)); "
        f"os.replace({str(pids_tmp)!r}, {str(pids)!r})"
    )
    python = _script(tmp_path, f'{sys.executable} -c "{escape}"\necho done\n')
    readers_before = _readers()
    started = time.monotonic()
    try:
        run = run_rl(["x"], cancelled=lambda: False, columns=80, python=python)
        elapsed = time.monotonic() - started
    finally:
        os.kill(int(pids.read_text()), signal.SIGKILL)
    assert (run.returncode, run.output.strip(), elapsed < 10.0) == (0, "done", True)
    assert _readers() == readers_before


def _readers():
    return sum(1 for thread in threading.enumerate() if thread.name == "rl-run-reader")


def _zombie(pid_file):
    text = pid_file.read_text().strip() if pid_file.exists() else ""
    if not text:
        return False
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", text], capture_output=True, text=True, check=False
    ).stdout
    return state.strip().startswith("Z")


def test_cancelling_a_child_that_already_exited_still_reaps_it(tmp_path):
    pid = tmp_path / "pid"
    python = _script(tmp_path, f"echo $$ > {pid}\nsleep 0.2\n")

    def cancelled():
        deadline = time.monotonic() + 10
        while not _zombie(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _zombie(pid)
        return True

    run = run_rl(["x"], cancelled=cancelled, columns=80, python=python)

    assert run.returncode is None
    assert not _alive(int(pid.read_text()))
