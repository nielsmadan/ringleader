import fcntl
import json
import os
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

import pytest
from ringleader.usage import antigravity_capture as writer
from ringleader.usage.antigravity_limits import read_capture

GEMINI = {"remaining_fraction": 0.5, "reset_time": "2026-12-29T12:00:00.123456789Z"}
THIRD_PARTY = {"remaining_fraction": 0.5, "reset_time": "2026-12-30T12:00:00+01:00"}
REAL = [sys.executable, "-m", "ringleader", "usage", "capture", "antigravity"]
# a busy machine can spend the writer's own limit before it saves; that limit has its own tests
PATIENT = (
    "import sys\n"
    "from ringleader.usage import antigravity_capture as writer\n"
    "writer._DEADLINE_SECONDS = 30\n"
    "from ringleader.cli import main\n"
    "sys.exit(main())\n"
)
ARGV = [sys.executable, "-c", PATIENT, "usage", "capture", "antigravity"]


def _bytes(**quota):
    return json.dumps({"quota": {k.replace("_", "-"): v for k, v in quota.items()}}).encode()


def _run(folder, payload=None, *, argv=ARGV, **env):
    return subprocess.run(
        [*argv, "--state-dir", str(folder)],
        input=_bytes(gemini_weekly=GEMINI) if payload is None else payload,
        capture_output=True,
        env={**os.environ, **env},
        timeout=20,
        check=False,
    )


def _saved(folder):
    return json.loads((folder / writer.FILE_NAME).read_text(encoding="utf-8"))


def _outcome(result):
    return result.returncode, result.stdout, result.stderr


SILENT = (0, b"", b"")


@pytest.fixture
def folder(tmp_path):
    return tmp_path / "data" / "ringleader"


def test_the_command_writes_a_file_the_reader_shows(folder):
    before = int(time.time())

    assert _outcome(_run(folder)) == SILENT

    saved = _saved(folder)
    assert before <= saved["captured_at"] <= time.time()
    assert saved == {
        "version": 1,
        "captured_at": saved["captured_at"],
        "quota": {"gemini-weekly": GEMINI},
    }
    capture = read_capture(folder / writer.FILE_NAME, datetime.now(UTC))
    assert capture is not None
    assert [(w.key, w.used_percent) for w in capture[1]] == [("gemini-weekly", 50.0)]


def test_only_the_listed_fields_are_saved(folder):
    writer.capture(
        {
            "email": "someone@example.com",
            "cwd": "/private/project",
            "session_id": "abc",
            "model": {"display_name": "Gemini"},
            "quota": {"gemini-weekly": {**GEMINI, "account": "someone", "reset_in_seconds": 5}},
        },
        folder,
        1000,
    )

    assert _saved(folder) == {"version": 1, "captured_at": 1000, "quota": {"gemini-weekly": GEMINI}}


def test_a_disabled_bucket_keeps_only_the_flag():
    quota = {"a": {**GEMINI, "disabled": False}, "b": {**THIRD_PARTY, "disabled": True}}

    assert writer.captured_quota({"quota": quota}) == {"a": GEMINI, "b": {"disabled": True}}


@pytest.mark.parametrize("remaining", [None, -0.1, 1.1, "0.5", True, float("nan"), float("inf")])
def test_a_bucket_without_a_valid_fraction_is_dropped(remaining):
    quota = {"bad": {"remaining_fraction": remaining}, "good": GEMINI, "text": "garbage"}

    assert writer.captured_quota({"quota": quota}) == {"good": GEMINI}


def test_both_ends_of_the_fraction_range_are_kept():
    quota = {"low": {"remaining_fraction": 0}, "high": {"remaining_fraction": 1}}

    assert writer.captured_quota({"quota": quota}) == quota


@pytest.mark.parametrize(
    "reset",
    [
        None,
        1798113600,
        "soon",
        "2026-12-29",
        "2026-12-29T12:00:00",
        "2026-02-30T12:00:00Z",
        "2026-12-29T24:00:00Z",
        "2026-12-29T12:00:00+01:99",
        "2026-12-29 12:00:00Z",
    ],
)
def test_an_invalid_reset_time_is_left_out(reset):
    quota = {"x": {"remaining_fraction": 0.5, "reset_time": reset}}

    assert writer.captured_quota({"quota": quota}) == {"x": {"remaining_fraction": 0.5}}


def test_invalid_bucket_names_are_dropped():
    valid = {"a" * 64: GEMINI, "3p.5h_x": GEMINI}
    invalid = ("", "-x", ".x", "Gemini", "a b", "x\n", "a" * 65)

    assert writer.captured_quota({"quota": {**dict.fromkeys(invalid, GEMINI), **valid}}) == valid


def test_at_most_32_buckets_are_saved():
    quota = {f"b{n}": GEMINI for n in range(40)}

    assert list(writer.captured_quota({"quota": quota})) == [f"b{n}" for n in range(32)]


def test_the_file_is_private_and_no_temporary_file_is_left(folder):
    folder.mkdir(parents=True)
    (folder / writer.FILE_NAME).write_text("{}")
    (folder / writer.FILE_NAME).chmod(0o644)

    _run(folder)

    assert stat.S_IMODE((folder / writer.FILE_NAME).stat().st_mode) == 0o600
    assert sorted(p.name for p in folder.iterdir()) == [
        "antigravity-limits.json",
        "antigravity-limits.lock",
    ]


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not json /private/project",
        b"\xff\xfe",
        b"[" * 100_000,
        b"[]",
        b"{}",
        b'{"quota": null}',
        b'{"quota": ["gemini-weekly"]}',
        b'{"quota": {"gemini-weekly": {"remaining_fraction": 2}}}',
    ],
)
def test_a_payload_with_nothing_to_save_changes_nothing_and_says_nothing(folder, payload):
    folder.mkdir(parents=True)
    (folder / writer.FILE_NAME).write_text("old")

    assert _outcome(_run(folder, payload)) == SILENT
    assert (folder / writer.FILE_NAME).read_text() == "old"


def test_a_payload_over_the_size_limit_is_read_and_ignored(folder):
    payload = _bytes(gemini_weekly=GEMINI) + b" " * (3 * 1024 * 1024)

    assert _outcome(_run(folder, payload)) == SILENT
    assert not folder.exists()


MORE = {**GEMINI, "remaining_fraction": 0.6}
LESS = {**GEMINI, "remaining_fraction": 0.4}
LATER = {**MORE, "reset_time": "2027-01-05T12:00:00Z"}


@pytest.mark.parametrize(
    ("quota", "now", "kept"),
    [
        ({"gemini-weekly": MORE}, 1599, True),
        ({"gemini-weekly": MORE}, 1600, False),
        ({"gemini-weekly": LATER}, 1010, False),
        ({"gemini-weekly": LESS}, 1010, False),
        ({"gemini-weekly": GEMINI}, 1010, False),
        ({"gemini-weekly": MORE, "other-weekly": LESS}, 1010, True),
        ({"gemini-weekly": LESS}, 999, True),
        ({"gemini-weekly": LESS}, 940, True),
        ({"gemini-weekly": LESS}, 939, False),
    ],
)
def test_the_older_figure_rule(folder, quota, now, kept):
    writer.capture({"quota": {"gemini-weekly": GEMINI, "other-weekly": GEMINI}}, folder, 1000)
    old = _saved(folder)

    writer.capture({"quota": quota}, folder, now)

    assert _saved(folder) == (old if kept else {"version": 1, "captured_at": now, "quota": quota})


def test_the_older_figure_rule_needs_a_reset_time(folder):
    writer.capture({"quota": {"x": {"remaining_fraction": 0.5}}}, folder, 1000)

    writer.capture({"quota": {"x": {"remaining_fraction": 0.6}}}, folder, 1010)

    assert _saved(folder)["captured_at"] == 1010


@pytest.mark.parametrize(
    "old",
    [
        "not json",
        "[]",
        "null",
        "[" * 100_000,
        '{"version": 2, "captured_at": 5000, "quota": {}}',
        '{"version": 1, "captured_at": "5000", "quota": {}}',
        '{"version": 1, "captured_at": 1000, "quota": []}',
        '{"version": 1, "captured_at": 1000, "quota": {"gemini-weekly": "garbage"}}',
    ],
)
def test_a_malformed_saved_file_is_overwritten(folder, old):
    folder.mkdir(parents=True)
    (folder / writer.FILE_NAME).write_text(old)

    writer.capture({"quota": {"gemini-weekly": GEMINI}}, folder, 1000)

    assert _saved(folder)["captured_at"] == 1000


def test_a_pipe_at_the_capture_path_is_replaced_without_waiting(folder):
    folder.mkdir(parents=True)
    os.mkfifo(folder / writer.FILE_NAME)

    assert _outcome(_run(folder)) == SILENT
    assert _saved(folder)["quota"] == {"gemini-weekly": GEMINI}


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to read-only folders")
def test_an_unwritable_folder_is_silent(folder):
    folder.mkdir(parents=True)
    folder.chmod(0o500)
    try:
        assert _outcome(_run(folder)) == SILENT
        assert list(folder.iterdir()) == []
    finally:
        folder.chmod(0o700)


def test_a_folder_that_is_a_file_is_silent(tmp_path):
    (tmp_path / "data").write_text("file")

    assert _outcome(_run(tmp_path / "data" / "ringleader")) == SILENT


def test_a_held_lock_is_not_waited_for(folder):
    refused = []

    def attempt():
        try:
            writer.capture({"quota": {"gemini-weekly": GEMINI}}, folder, 1000)
        except BlockingIOError as error:
            refused.append(error)

    folder.mkdir(parents=True)
    in_process = threading.Thread(target=attempt, daemon=True)
    with (folder / "antigravity-limits.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        in_process.start()
        in_process.join(timeout=5)
        waited = in_process.is_alive()
        assert _outcome(_run(folder)) == SILENT
        assert not (folder / writer.FILE_NAME).exists()
    in_process.join(timeout=5)

    assert not waited
    assert len(refused) == 1


def test_concurrent_runs_leave_one_whole_capture(folder):
    running = [
        subprocess.Popen(
            [*ARGV, "--state-dir", str(folder)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(20)
    ]
    results = [
        (*process.communicate(_bytes(gemini_weekly=GEMINI), timeout=30), process.returncode)
        for process in running
    ]

    assert results == [(b"", b"", 0)] * 20
    assert _saved(folder)["quota"] == {"gemini-weekly": GEMINI}
    assert sorted(p.name for p in folder.iterdir()) == [
        "antigravity-limits.json",
        "antigravity-limits.lock",
    ]


def test_stdin_that_never_closes_is_given_up_on(folder):
    started = time.monotonic()
    process = subprocess.Popen(
        [*REAL, "--state-dir", str(folder)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.wait(timeout=10) == 0
        assert time.monotonic() - started < 3
    finally:
        process.kill()
        process.communicate()


def test_a_capture_stuck_on_the_disk_is_given_up_on(folder):
    stuck = (
        "import sys, time\n"
        "from ringleader.usage import antigravity_capture as writer\n"
        "writer.capture = lambda *a: time.sleep(60)\n"
        "from ringleader.cli import main\n"
        "sys.exit(main())\n"
    )
    started = time.monotonic()

    result = _run(folder, argv=[sys.executable, "-c", stuck, "usage", "capture", "antigravity"])

    assert _outcome(result) == SILENT
    assert time.monotonic() - started < 3


def test_giving_up_during_the_write_leaves_no_temporary_file(folder):
    stuck = (
        "import os, sys, time\n"
        "os.replace = lambda *a: time.sleep(60)\n"
        "from ringleader.cli import main\n"
        "sys.exit(main())\n"
    )
    started = time.monotonic()

    result = _run(folder, argv=[sys.executable, "-c", stuck, "usage", "capture", "antigravity"])

    assert _outcome(result) == SILENT
    assert time.monotonic() - started < 3
    assert [p.name for p in folder.iterdir()] == ["antigravity-limits.lock"]


def test_the_default_folder_follows_xdg_data_home_then_home(tmp_path):
    def run(**env):
        return subprocess.run(
            ARGV,
            input=_bytes(gemini_weekly=GEMINI),
            env={**os.environ, **env},
            capture_output=True,
            timeout=20,
            check=False,
        )

    run(HOME=str(tmp_path / "home"), XDG_DATA_HOME="")
    run(HOME=str(tmp_path / "home"), XDG_DATA_HOME=str(tmp_path / "xdg"))

    assert _saved(tmp_path / "home" / ".local" / "share" / "ringleader")["version"] == 1
    assert _saved(tmp_path / "xdg" / "ringleader")["version"] == 1


def test_a_bad_argument_exits_2(folder):
    result = _run(folder, argv=[*ARGV, "--nonsense"])

    assert result.returncode == 2
    assert result.stdout == b""


@pytest.mark.parametrize(("args", "code"), [(["--help"], 0), ([], 2), (["claude"], 2)])
def test_capture_without_a_known_agent_prints_usage(args, code):
    result = subprocess.run(
        [sys.executable, "-m", "ringleader", "usage", "capture", *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert result.returncode == code
    assert "rl usage capture antigravity" in result.stdout + result.stderr


def test_the_capture_path_does_not_load_the_registry(folder):
    probe = (
        "import sys\n"
        "from ringleader.cli import main\n"
        "main()\n"
        "print('ringleader.registry' in sys.modules)\n"
    )

    result = _run(folder, argv=[sys.executable, "-c", probe, "usage", "capture", "antigravity"])

    assert result.stdout == b"False\n"
