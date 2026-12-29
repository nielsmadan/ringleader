import json
import os
import random
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pexpect
import pytest
from ringleader import registry
from ringleader.devtools.tui_fixture import Fixture, build_fixture
from ringleader.home.state import project_queue
from ringleader.sources.base import stat_fingerprint

from tui_e2e import (
    KEY_ENTER,
    KEY_SHIFT_TAB,
    Expect,
    ExpectExit,
    Scenario,
    Send,
    _Terminal,
    isolated_env,
    make_fake_agents,
    run_scenario,
)

NOW = datetime(2026, 10, 15, 12, tzinfo=UTC)


def _world(tmp_path: Path) -> tuple[Fixture, dict[str, str], dict[str, Path]]:
    bin_dir = tmp_path / "bin"
    records = make_fake_agents(bin_dir)
    env = isolated_env(tmp_path, bin_dir)
    fixture = build_fixture(tmp_path, threads=40, now=NOW, transcripts=True)
    return fixture, env, records


def _plain_session(fixture: Fixture) -> dict:
    threads = registry.load_registry(fixture.registry_path)["threads"]
    return next(
        t
        for t in threads
        if t.get("title")
        and not t.get("snoozedUntil")
        and not t.get("keep")
        and not t.get("filteredBy")
        and not t.get("finishOnExit")
        and not t.get("harvestedAt")
    )


def _first_project(fixture: Fixture):
    reg = registry.load_registry(fixture.registry_path)
    return project_queue(reg["threads"], NOW.isoformat())[0]


def _triage_steps():
    return (
        Expect("Next:"),
        Send("2"),
        Expect("Projects · Repos —"),
        Send("t"),
        Expect("with which agent?"),
        Send(KEY_ENTER),
        ExpectExit(),
    )


def test_inbox_starts_and_quits(tmp_path):
    fixture, env, _ = _world(tmp_path)

    result = run_scenario(
        Scenario(
            argv=("inbox", "--registry", str(fixture.registry_path)),
            env=env,
            steps=(Expect("Next:"), Send("q"), ExpectExit()),
        )
    )

    assert result.exit_status == 0


def test_bare_rl_opens_the_inbox_on_the_default_registry(tmp_path):
    _, env, _ = _world(tmp_path)

    result = run_scenario(
        Scenario(argv=(), env=env, steps=(Expect("Next:"), Send("q"), ExpectExit()))
    )

    assert result.exit_status == 0


def test_usage_view_switch_and_refresh_in_a_real_terminal(tmp_path):
    fixture, env, _ = _world(tmp_path)
    capture = Path(env["XDG_DATA_HOME"]) / "ringleader" / "claude-limits.json"
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text('{"captured_at": 1, "rate_limits": {}}')
    result = run_scenario(
        Scenario(
            argv=("inbox", "--registry", str(fixture.registry_path)),
            env=env,
            steps=(
                Expect("Next:"),
                Send("7"),
                Expect("exit 0"),
                Send("\t"),
                Expect("Claude Code"),
                Send("\t"),
                Expect("No usage accounts. Add one with rl usage account add."),
                Send(KEY_SHIFT_TAB),
                Expect("Claude Code"),
                Expect("Saved reports · r to refresh"),
                Send("r"),
                Expect("Refresh complete · r to refresh"),
                Send("1"),
                Expect("Next:"),
                Send("q"),
                ExpectExit(),
            ),
        )
    )

    assert result.exit_status == 0
    refresh_screen = result.screens[-3]
    assert "Refresh complete · r to refresh" in refresh_screen
    assert "Claude subscription" in refresh_screen
    assert "Previous report" not in refresh_screen


def test_resuming_a_session_from_the_picker_execs_its_agent(tmp_path):
    fixture, env, records = _world(tmp_path)
    session = _plain_session(fixture)
    title = session["title"]

    result = run_scenario(
        Scenario(
            argv=("inbox", "--registry", str(fixture.registry_path)),
            env=env,
            steps=(
                Expect("Next:"),
                Send("3"),
                Expect("filter…"),
                Send(title),
                Expect(title),
                Send(KEY_ENTER),
                Expect("open it where it is"),
                Send("1"),
                Expect("resume with which agent?"),
                Send(KEY_ENTER),
                ExpectExit(),
            ),
        )
    )

    assert result.exit_status == 0
    assert records["claude"].read_text().splitlines() == [
        session["project"],
        "--resume",
        session["sessionId"],
    ]


def test_triage_handoff_launches_the_agent_in_the_project(tmp_path):
    fixture, env, records = _world(tmp_path)
    project = _first_project(fixture)

    result = run_scenario(
        Scenario(
            argv=("inbox", "--registry", str(fixture.registry_path)),
            env=env,
            steps=_triage_steps(),
        )
    )

    lines = records["claude"].read_text().splitlines()
    assert result.exit_status == 0
    assert lines[0] == project.key
    assert "ringleader-triage" in "\n".join(lines[1:])


def test_read_only_handoff_prints_a_dry_run_and_launches_nothing(tmp_path):
    fixture, env, records = _world(tmp_path)

    result = run_scenario(
        Scenario(
            argv=("inbox", "--read-only", "--registry", str(fixture.registry_path)),
            env=env,
            steps=_triage_steps(),
        )
    )

    assert result.exit_status == 0
    assert "dry run — nothing launched" in result.screens[-1]
    assert [name for name, record in records.items() if record.exists()] == []


_ARCHIVE_HOOK_SITECUSTOMIZE = """
import os
import time
from pathlib import Path
from ringleader import lifecycle, stateio


def _write_marker_and_hold(marker: str, value: str) -> None:
    tmp = Path(f"{marker}.tmp")
    tmp.write_text(value, encoding="utf-8")
    os.replace(tmp, marker)
    if os.environ.get("RL_HOOK_WAIT_SIGNAL"):
        deadline = time.monotonic() + float(os.environ.get("RL_HOOK_TIMEOUT", "15.0"))
        while stateio._STATE.pending_signal is None and time.monotonic() < deadline:
            time.sleep(0.01)
        signalled = os.environ.get("RL_HOOK_SIGNALLED")
        if signalled and stateio._STATE.pending_signal is not None:
            sig_tmp = Path(f"{signalled}.tmp")
            sig_tmp.write_text(str(stateio._STATE.pending_signal), encoding="utf-8")
            os.replace(sig_tmp, signalled)
    else:
        time.sleep(float(os.environ.get("RL_HOOK_SLEEP", "0.3")))


_real_archive_thread = lifecycle.archive_thread

def _hooked_archive_thread(*args, **kwargs):
    result = _real_archive_thread(*args, **kwargs)
    marker = os.environ.get("RL_HOOK_MOVED")
    if marker:
        _write_marker_and_hold(marker, result.path)
    return result

lifecycle.archive_thread = _hooked_archive_thread

_real_restore = lifecycle.restore

def _hooked_restore(*args, **kwargs):
    result = _real_restore(*args, **kwargs)
    marker = os.environ.get("RL_HOOK_MOVED")
    if marker:
        _write_marker_and_hold(marker, str(result[0]))
    return result

lifecycle.restore = _hooked_restore

if os.environ.get("RL_HOOK_COMPLETE"):
    from ringleader.commands import harvest as _harvest_mod
    _harvest_mod.prepare_harvest = lambda *args, **kwargs: (0, "# Summary\\n- done\\n")
"""


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_inbox_signal_between_move_and_commit_still_records_archive(tmp_path, sig):
    fixture, env, _ = _world(tmp_path)
    hls = tmp_path / "bin" / "hooklinesinker"
    hls.write_text(
        '#!/bin/sh\necho \'{"protocol": 1, "sessions": [], "problems": []}\'\n',
        encoding="utf-8",
    )
    hls.chmod(0o755)

    hook_dir = tmp_path / "hook"
    hook_dir.mkdir()
    (hook_dir / "sitecustomize.py").write_text(_ARCHIVE_HOOK_SITECUSTOMIZE, encoding="utf-8")
    moved_marker = tmp_path / "moved.marker"
    signalled_marker = tmp_path / "signalled.marker"

    env["PYTHONPATH"] = f"{hook_dir}:{env.get('PYTHONPATH', '')}".rstrip(":")
    env["RL_HOOK_MOVED"] = str(moved_marker)
    env["RL_HOOK_WAIT_SIGNAL"] = "1"
    env["RL_HOOK_SIGNALLED"] = str(signalled_marker)

    child = pexpect.spawn(
        sys.executable,
        ["-P", "-m", "ringleader", "inbox", "--registry", str(fixture.registry_path)],
        env=env,
        dimensions=(30, 100),
        encoding=None,
    )
    terminal = _Terminal(child, 30, 100)
    try:
        terminal.pump(lambda: "Next steps" in terminal.display(), 15.0, "Next steps")
        child.send(b"2")
        terminal.pump(lambda: "tab next view" in terminal.display(), 15.0, "ProjectsScreen")
        child.send(b"\r")
        terminal.pump(lambda: "archive" in terminal.display(), 15.0, "TriageScreen")
        child.send(b"a")

        deadline = time.monotonic() + 15.0
        while not moved_marker.exists():
            if time.monotonic() > deadline:
                raise AssertionError(f"moved marker not created; screen:\n{terminal.display()}")
            time.sleep(0.02)

        archived_path = Path(moved_marker.read_text(encoding="utf-8"))
        os.kill(child.pid, sig)
        terminal.pump(lambda: terminal.eof, 15.0, "exit")
        child.close()
    finally:
        if child.isalive():
            child.terminate(force=True)

    assert child.signalstatus == sig
    assert signalled_marker.exists()
    assert archived_path.exists()
    reg = registry.load_registry(fixture.registry_path)
    sid = archived_path.stem
    assert not any(t.get("sessionId") == sid for t in reg.get("threads", []))
    assert any(a.get("sessionId") == sid for a in reg.get("archived", []))


def _cli_world(tmp_path: Path) -> tuple[Fixture, dict[str, str], Path]:
    fixture, env, _ = _world(tmp_path)
    hls = tmp_path / "bin" / "hooklinesinker"
    hls.write_text(
        '#!/bin/sh\necho \'{"protocol": 1, "sessions": [], "problems": []}\'\n',
        encoding="utf-8",
    )
    hls.chmod(0o755)
    hook_dir = tmp_path / "hook"
    hook_dir.mkdir()
    (hook_dir / "sitecustomize.py").write_text(_ARCHIVE_HOOK_SITECUSTOMIZE, encoding="utf-8")
    env["PYTHONPATH"] = f"{hook_dir}:{env.get('PYTHONPATH', '')}".rstrip(":")
    return fixture, env, tmp_path / "moved.marker"


def _cli_argv(cmd: str, thread: dict, sid: str) -> list[str]:
    table: dict[str, list[str]] = {
        "archive": ["session", "archive", sid],
        "archive-guarded": [
            "session",
            "archive",
            registry.qualified_id(thread),
            "--json",
            "--if-mtime",
            str(thread.get("mtime")),
            "--if-fingerprint",
            str(thread.get("fingerprint") or ""),
        ],
        "sweep": ["session", "sweep", "--session", sid],
        "unarchive": ["session", "unarchive", sid],
        "keep": ["session", "keep", sid, "--yes"],
        "roundup": ["roundup", "--yes", "--enrich", "none"],
        "complete": ["session", "complete", sid],
    }
    return table[cmd]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize(
    "cmd", ["archive", "archive-guarded", "sweep", "unarchive", "keep", "roundup", "complete"]
)
def test_cli_signal_between_move_and_commit_keeps_registry_in_sync(tmp_path, cmd, sig):
    fixture, env, moved = _cli_world(tmp_path)
    thread = _plain_session(fixture)
    sid = thread["sessionId"]
    reg_path = str(fixture.registry_path)

    if cmd == "archive-guarded":
        fp = stat_fingerprint(Path(thread["file"]).stat())
        raw = json.loads(fixture.registry_path.read_text(encoding="utf-8"))
        for row in raw["threads"]:
            if row.get("sessionId") == sid:
                row["fingerprint"] = fp
        fixture.registry_path.write_text(json.dumps(raw), encoding="utf-8")
        thread = {**thread, "fingerprint": fp}

    if cmd in ("sweep", "roundup"):
        raw = json.loads(fixture.registry_path.read_text(encoding="utf-8"))
        for row in raw["threads"]:
            if row.get("sessionId") == sid:
                row["finishOnExit"] = True
        fixture.registry_path.write_text(json.dumps(raw), encoding="utf-8")

    if cmd in ("unarchive", "keep"):
        subprocess.run(
            [
                sys.executable,
                "-P",
                "-m",
                "ringleader",
                "session",
                "archive",
                sid,
                "--registry",
                reg_path,
            ],
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=True,
        )

    argv = _cli_argv(cmd, thread, sid)

    signalled = tmp_path / "signalled.marker"
    proc_env = {
        **env,
        "RL_HOOK_MOVED": str(moved),
        "RL_HOOK_WAIT_SIGNAL": "1",
        "RL_HOOK_SIGNALLED": str(signalled),
    }
    if cmd == "complete":
        proc_env["RL_HOOK_COMPLETE"] = "1"

    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "ringleader", *argv, "--registry", reg_path],
        env=proc_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not moved.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert moved.exists(), f"{cmd} did not reach move: {proc.communicate(timeout=5)[0]}"
        proc.send_signal(sig)
        proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    moved_path = Path(moved.read_text(encoding="utf-8"))
    assert signalled.exists()
    assert moved_path.exists()
    reg = registry.load_registry(fixture.registry_path)
    in_threads = any(t.get("sessionId") == sid for t in reg.get("threads", []))
    in_archived = any(a.get("sessionId") == sid for a in reg.get("archived", []))
    if cmd in ("unarchive", "keep"):
        assert (in_threads, in_archived) == (True, False)
    else:
        assert (in_threads, in_archived) == (False, True)


def _close_terminal_once(tmp: Path, seed: int) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    fixture, env, moved = _cli_world(tmp)
    env = {**env, "RL_HOOK_SLEEP": "0.05", "RL_HOOK_MOVED": str(moved)}
    child = pexpect.spawn(
        sys.executable,
        ["-P", "-m", "ringleader", "inbox", "--registry", str(fixture.registry_path)],
        env=env,
        dimensions=(30, 100),
        encoding=None,
    )
    terminal = _Terminal(child, 30, 100)
    try:
        terminal.pump(lambda: "Next steps" in terminal.display(), 20.0, "Next steps")
        child.send(b"2")
        terminal.pump(lambda: "tab next view" in terminal.display(), 15.0, "ProjectsScreen")
        child.send(b"\r")
        terminal.pump(lambda: "archive" in terminal.display(), 15.0, "TriageScreen")
        for _ in range(rng.randint(0, 4)):
            child.send(b"a")
            time.sleep(rng.random() * 0.08)
        time.sleep(rng.random() * 0.2)
        devnull = os.open("/dev/null", os.O_RDWR)
        os.dup2(devnull, child.child_fd)
        os.close(devnull)
        deadline = time.monotonic() + 15.0
        status = None
        while time.monotonic() < deadline:
            pid, st = os.waitpid(child.pid, os.WNOHANG)
            if pid:
                status = os.waitstatus_to_exitcode(st)
                child.ptyproc.terminated = True
                break
            time.sleep(0.02)
        assert status is not None, f"inbox did not exit after terminal close (seed={seed})"
    finally:
        if child.isalive():
            child.terminate(force=True)
    reg = registry.load_registry(fixture.registry_path)
    missing = [
        t["sessionId"]
        for t in reg.get("threads", [])
        if t.get("path") and not Path(t["path"]).exists()
    ]
    assert missing == []


def test_inbox_terminal_close_during_archive_exits_promptly(tmp_path):
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda s: _close_terminal_once(tmp_path / f"run-{s}", s), range(6)))


@pytest.mark.parametrize("cmd", ["sweep", "complete"])
def test_cli_terminal_close_between_move_and_commit_keeps_registry_in_sync(tmp_path, cmd):
    fixture, env, moved = _cli_world(tmp_path)
    thread = _plain_session(fixture)
    sid = thread["sessionId"]
    reg_path = str(fixture.registry_path)

    if cmd == "sweep":
        raw = json.loads(fixture.registry_path.read_text(encoding="utf-8"))
        for row in raw["threads"]:
            if row.get("sessionId") == sid:
                row["finishOnExit"] = True
        fixture.registry_path.write_text(json.dumps(raw), encoding="utf-8")

    argv = _cli_argv(cmd, thread, sid)
    signalled = tmp_path / "signalled.marker"
    proc_env = {
        **env,
        "RL_HOOK_MOVED": str(moved),
        "RL_HOOK_WAIT_SIGNAL": "1",
        "RL_HOOK_SIGNALLED": str(signalled),
    }
    if cmd == "complete":
        proc_env["RL_HOOK_COMPLETE"] = "1"

    child = pexpect.spawn(
        sys.executable,
        ["-P", "-m", "ringleader", *argv, "--registry", reg_path],
        env=proc_env,
        dimensions=(30, 100),
        encoding=None,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not moved.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert moved.exists(), f"{cmd} did not reach move"
        devnull = os.open("/dev/null", os.O_RDWR)
        os.dup2(devnull, child.child_fd)
        os.close(devnull)
        end = time.monotonic() + 15.0
        status = None
        while time.monotonic() < end:
            pid, st = os.waitpid(child.pid, os.WNOHANG)
            if pid:
                status = os.waitstatus_to_exitcode(st)
                child.ptyproc.terminated = True
                break
            time.sleep(0.02)
        assert status is not None, f"{cmd} did not exit after terminal close"
    finally:
        if child.isalive():
            child.terminate(force=True)

    moved_path = Path(moved.read_text(encoding="utf-8"))
    assert signalled.exists()
    assert moved_path.exists()
    reg = registry.load_registry(fixture.registry_path)
    assert not any(t.get("sessionId") == sid for t in reg.get("threads", []))
    assert any(a.get("sessionId") == sid for a in reg.get("archived", []))
