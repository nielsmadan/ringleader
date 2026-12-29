import contextlib
import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from ringleader.commands import setup, statusline
from ringleader.commands import statusline_antigravity as antigravity
from ringleader.paths import state_dir

RL = Path(sys.executable).parent / "rl"
PAYLOAD = json.dumps(
    {
        "quota": {
            "gemini-weekly": {"remaining_fraction": 0.6, "reset_time": "2030-01-01T00:00:00Z"}
        },
        "cwd": "/private/pröject",
    },
    ensure_ascii=False,
).encode()

# a status line with quotes, arguments, stderr and its own exit code
ORIGINAL = """printf 'line %s\\n' "a b" 'c'; cat; echo warn >&2; exit 7  # trailing"""


def _stand_in(path, change):
    """An `rl` that is this checkout's, with one thing about the capture writer changed."""
    path.parent.mkdir()
    path.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "from ringleader.usage import antigravity_capture as writer\n"
        f"{change}\n"
        "from ringleader.cli import main\n"
        "sys.exit(main())\n"
    )
    path.chmod(0o755)
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("RINGLEADER_ANTIGRAVITY_SETTINGS")
    monkeypatch.setenv("RINGLEADER_CLAUDE_SETTINGS", str(tmp_path / "no-claude" / "s.json"))
    # a busy machine can spend the capture's own limit before it saves; that has its own tests
    patient = _stand_in(tmp_path / "patient" / "rl", "writer._DEADLINE_SECONDS = 30")
    monkeypatch.setattr(sys, "argv", [str(patient)])
    return home


@pytest.fixture
def settings(home):
    return home / ".gemini" / "antigravity-cli" / "settings.json"


def _document(command, **status_line):
    entry = {"type": "command", "command": command, **status_line}
    return json.dumps({"model": "Gemini", "statusLine": entry}, indent=2) + "\n"


def _write(settings, text):
    settings.write_bytes(text.encode())
    return settings


def _install(*args):
    return statusline.cmd_install(["--agent", "antigravity", "--yes", *args])


def _uninstall(*args):
    return statusline.cmd_uninstall(["--agent", "antigravity", "--yes", *args])


def _command(settings):
    return json.loads(settings.read_bytes())["statusLine"]["command"]


def _environment(tmp_path, **extra):
    """An environment whose HOME is not the installer's, with its own temporary folder."""
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    home = str(tmp_path / "elsewhere")
    return {"HOME": home, "PATH": os.environ["PATH"], "TMPDIR": str(scratch), **extra}


def _start(command, tmp_path, env=None, **options):
    return subprocess.Popen(
        ["sh", "-c", command],  # as Antigravity runs it
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env or _environment(tmp_path),
        start_new_session=True,
        **options,
    )


def _settle(process):
    """Wait for everything the line left behind: the capture runs on after it."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass  # macOS, while the group holds only processes not yet reaped
        time.sleep(0.02)
    raise AssertionError("the capture did not end")


def _run(command, tmp_path, payload=PAYLOAD, env=None, **options):
    with _start(command, tmp_path, env, **options) as process:
        out, err = process.communicate(payload, timeout=60)
    _settle(process)
    assert not list((tmp_path / "scratch").glob("*"))
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


def _outcome(result):
    return result.returncode, result.stdout, result.stderr


def _used():
    result = subprocess.run(
        [str(RL), "usage", "limits"], capture_output=True, text=True, timeout=30, check=True
    )
    return result.stdout


def _captured():
    return state_dir() / "antigravity-limits.json"


@pytest.mark.parametrize(
    "original",
    [
        _document(ORIGINAL),
        _document(ORIGINAL).replace("\n", "\r\n"),
        '{"statusLine":{"command":"echo \\u0068i \\/ done","type":"command"},"a":1}',
        _document("cat <<'EOF'\nfrom a heredoc\nEOF"),
        _document("false ||\necho two lines"),
        _document("echo x \\"),
        _document('echo "unterminated'),
        _document("echo $0; exit 4"),
    ],
)
def test_an_existing_line_is_kept_captured_and_restored(settings, tmp_path, original):
    _write(settings, original)
    before = _run(_command(settings), tmp_path)

    assert _install() == 0
    after = _run(_command(settings), tmp_path)

    assert _outcome(after) == _outcome(before)
    assert "Gemini weekly (10,080 min)   40% used" in _used()
    assert _uninstall() == 0
    assert settings.read_bytes() == original.encode()


@pytest.mark.parametrize(
    "original",
    [
        '{\n  "model": "Gemini"\n}\n',
        '{"model":"Gemini"}',
        "{}\n",
        "{\n}",
        "{ }",
        '{\n\t"statusLine": {"type": "command"},\n\t"a": 1\n}\n',
        '{"statusLine": {"command": "", "padding": 1}}',
        '{"statusLine": {}}',
        '{"statusLine": false}',
        '{"statusLine": null}',
    ],
)
def test_with_no_line_a_capture_only_entry_stacks_under_the_built_in(settings, tmp_path, original):
    _write(settings, original)

    assert _install() == 0
    entry = json.loads(settings.read_bytes())["statusLine"]

    assert (entry["type"], entry["stack_with_default"]) == ("command", True)
    assert _outcome(_run(entry["command"], tmp_path)) == (0, b"", b"")
    assert "40% used" in _used()
    assert _uninstall() == 0
    assert settings.read_bytes() == original.encode()


def test_a_missing_settings_file_is_created_and_removed_again(settings, tmp_path):
    assert _install() == 0
    assert _outcome(_run(_command(settings), tmp_path)) == (0, b"", b"")
    assert "40% used" in _used()

    assert _uninstall() == 0
    assert not settings.exists()


def test_a_created_file_that_gained_settings_is_kept(settings):
    _install()
    document = json.loads(settings.read_bytes())
    _write(settings, json.dumps({**document, "model": "Gemini"}))

    assert _uninstall() == 0
    assert json.loads(settings.read_bytes()) == {"model": "Gemini"}


def test_the_command_receives_the_same_bytes(settings, tmp_path):
    _write(settings, _document("od -c"))
    payload = PAYLOAD + b"\n\n  x  \n\n"
    before = _run(_command(settings), tmp_path, payload)
    _install()

    assert _outcome(_run(_command(settings), tmp_path, payload)) == _outcome(before)


def test_the_command_sees_the_same_environment(settings, tmp_path):
    _write(settings, _document("env | grep -v '^_=' | sort"))
    before = _run(_command(settings), tmp_path)
    _install()

    assert _run(_command(settings), tmp_path).stdout == before.stdout


@pytest.mark.parametrize("ignore_sigpipe", [False, True])
def test_a_large_payload_an_original_never_reads(settings, tmp_path, ignore_sigpipe):
    _write(settings, _document("echo line; exit 3"))
    payload = PAYLOAD[:-1] + b', "pad": "' + b"x" * (512 * 1024) + b'"}'
    options = {"restore_signals": not ignore_sigpipe}
    before = _run(_command(settings), tmp_path, payload, **options)
    _install()

    after = _run(_command(settings), tmp_path, payload, **options)

    assert _outcome(after) == _outcome(before) == (3, b"line\n", b"")
    assert "40% used" in _used()


@pytest.mark.parametrize("payload", [b"", b"not json /private", b'{"quota": 3}'])
def test_a_malformed_payload_leaves_the_line_as_it_was(settings, tmp_path, payload):
    _write(settings, _document(ORIGINAL))
    before = _run(_command(settings), tmp_path, payload)
    _install()

    assert _outcome(_run(_command(settings), tmp_path, payload)) == _outcome(before)
    assert not _captured().exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to read-only folders")
def test_an_unwritable_folder_leaves_the_line_as_it_was(settings, tmp_path):
    _write(settings, _document(ORIGINAL))
    before = _run(_command(settings), tmp_path)
    _install()
    state_dir().chmod(0o500)

    try:
        assert _outcome(_run(_command(settings), tmp_path)) == _outcome(before)
    finally:
        state_dir().chmod(0o700)
    assert not _captured().exists()


def test_a_held_lock_leaves_the_line_as_it_was(settings, tmp_path):
    _write(settings, _document(ORIGINAL))
    before = _run(_command(settings), tmp_path)
    _install()

    with (state_dir() / "antigravity-limits.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        assert _outcome(_run(_command(settings), tmp_path)) == _outcome(before)

    assert not _captured().exists()


def test_concurrent_lines_all_print_and_leave_one_capture(settings, tmp_path):
    _write(settings, _document("echo line"))
    _install()

    running = [_start(_command(settings), tmp_path) for _ in range(12)]
    results = [(*p.communicate(PAYLOAD, timeout=60), p.returncode) for p in running]
    for process in running:
        _settle(process)

    assert results == [(b"line\n", b"", 0)] * 12
    assert "40% used" in _used()


def test_killing_the_line_ends_the_previous_command_and_keeps_the_capture(settings, tmp_path):
    started = tmp_path / "started"
    _write(settings, _document(f": > {shlex.quote(str(started))}; exec sleep 60"))
    _install()
    process = _start(_command(settings), tmp_path)
    assert process.stdin is not None
    process.stdin.write(PAYLOAD)
    process.stdin.close()
    process.stdin = None
    deadline = time.monotonic() + 30
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.02)

    # as Antigravity stops a line: the process it started, and nothing else
    process.kill()
    out, _ = process.communicate(timeout=20)
    _settle(process)

    assert (process.returncode, out) == (-signal.SIGKILL, b"")
    assert "40% used" in _used()


def test_a_line_killed_at_any_point_leaves_no_payload_in_a_file(settings, tmp_path):
    _write(settings, _document("echo line"))
    _install()
    payload = PAYLOAD[:-1] + b', "pad": "' + b"x" * (256 * 1024) + b'"}'
    scratch = tmp_path / "scratch"

    for step in range(60):
        process = _start(_command(settings), tmp_path)
        assert process.stdin is not None
        with contextlib.suppress(BrokenPipeError):
            process.stdin.write(payload[: len(payload) // 2])
            process.stdin.write(payload[len(payload) // 2 :])
            process.stdin.close()
        time.sleep(step * 0.002)
        process.kill()
        process.stdin = None
        process.communicate(timeout=30)
        _settle(process)

        assert [(f.name, f.stat().st_size) for f in scratch.iterdir() if f.stat().st_size] == []


def test_the_payload_is_written_only_to_a_file_without_a_name(settings, tmp_path):
    _write(settings, _document("cat"))
    _install()
    shim = tmp_path / "shim" / "rm"
    shim.parent.mkdir()
    sizes = tmp_path / "sizes"
    shim.write_text(f'#!/bin/sh\nwc -c < "$2" >> {shlex.quote(str(sizes))}\nexec /bin/rm "$@"\n')
    shim.chmod(0o755)
    env = _environment(tmp_path)
    env["PATH"] = f"{shim.parent}{os.pathsep}{env['PATH']}"

    assert _run(_command(settings), tmp_path, env=env).stdout == PAYLOAD
    assert sizes.read_text().split() == ["0"]


def test_without_a_temporary_folder_the_line_still_runs(settings, tmp_path):
    _write(settings, _document(ORIGINAL))
    env = _environment(tmp_path, TMPDIR=str(tmp_path / "missing"))
    before = _run(_command(settings), tmp_path, env=env)
    _install()

    assert _outcome(_run(_command(settings), tmp_path, env=env)) == _outcome(before)
    assert not _captured().exists()


@pytest.mark.parametrize("original", [_document(ORIGINAL), "{}"])
def test_the_line_survives_rl_being_removed(settings, tmp_path, monkeypatch, original):
    link = tmp_path / "bin" / "rl"
    link.parent.mkdir()
    link.symlink_to(sys.argv[0])
    monkeypatch.setattr(sys, "argv", [str(link)])
    _write(settings, original)
    before = _run(_command(settings), tmp_path) if original != "{}" else None
    _install()
    assert str(link) in _command(settings)
    link.unlink()

    after = _run(_command(settings), tmp_path)

    assert _outcome(after) == (_outcome(before) if before else (0, b"", b""))


def test_a_stuck_capture_does_not_hold_the_line(settings, tmp_path, monkeypatch):
    stuck = _stand_in(tmp_path / "stuck" / "rl", "writer.capture = lambda *a: time.sleep(60)")
    monkeypatch.setattr(sys, "argv", [str(stuck)])
    _write(settings, _document("echo line; exit 5"))
    _install()
    started = time.monotonic()

    with _start(_command(settings), tmp_path) as process:
        out, err = process.communicate(PAYLOAD, timeout=60)
    elapsed = time.monotonic() - started
    _settle(process)

    assert (process.returncode, out, err) == (5, b"line\n", b"")
    assert elapsed < 15


def test_a_second_install_changes_nothing(settings, capsys):
    _write(settings, _document(ORIGINAL))
    _install()
    once = settings.read_bytes()
    capsys.readouterr()

    assert _install() == 0
    assert settings.read_bytes() == once
    assert capsys.readouterr().out == "antigravity: already installed\n"


@pytest.mark.parametrize("original", [_document(ORIGINAL), '{"a": 1}'])
def test_install_again_follows_a_moved_rl(settings, tmp_path, monkeypatch, original):
    _write(settings, original)
    _install()
    moved = tmp_path / "new place" / "rl"
    moved.parent.mkdir()
    moved.symlink_to(sys.argv[0])
    monkeypatch.setattr(sys, "argv", [str(moved)])

    assert _install() == 0
    assert shlex.quote(str(moved)) in _command(settings)
    assert "40% used" not in _used()
    _run(_command(settings), tmp_path)
    assert "40% used" in _used()
    assert _uninstall() == 0
    assert settings.read_bytes() == original.encode()


def test_a_hand_edited_command_is_left_alone(settings, capsys):
    _write(settings, _document(ORIGINAL))
    _install()
    document = json.loads(settings.read_bytes())
    header, body = document["statusLine"]["command"].split("\n", 1)
    document["statusLine"]["command"] = header + "\n" + body.replace("exit 7", "exit 8")
    edited = json.dumps(document).encode()
    settings.write_bytes(edited)

    assert (_install(), _uninstall()) == (1, 1)
    assert settings.read_bytes() == edited
    assert "edited by hand" in capsys.readouterr().err


def test_uninstall_works_after_antigravity_rewrites_the_file(settings):
    _write(settings, _document(ORIGINAL))
    _install()
    document = json.loads(settings.read_bytes())
    rewritten = json.dumps({"colorScheme": "dark", **document}).replace(">", "\\u003e")
    _write(settings, rewritten)

    assert _uninstall() == 0
    assert json.loads(settings.read_bytes()) == {
        "colorScheme": "dark",
        "model": "Gemini",
        "statusLine": {"type": "command", "command": ORIGINAL},
    }


@pytest.mark.parametrize(
    ("original", "restored"),
    [
        ('{"a": 1}', {"a": 1, "statusLine": {"enabled": False, "padding": 2}, "b": 2}),
        (None, {"statusLine": {"enabled": False, "padding": 2}, "b": 2}),
        (
            '{"statusLine": {"padding": 1}}',
            {"statusLine": {"padding": 2, "enabled": False}, "b": 2},
        ),
    ],
)
def test_uninstall_keeps_what_was_added_to_a_capture_only_entry(settings, original, restored):
    if original is not None:
        _write(settings, original)
    _install()
    document = json.loads(settings.read_bytes())
    document["statusLine"].update({"enabled": False, "padding": 2})
    _write(settings, json.dumps({**document, "b": 2}))

    assert _uninstall() == 0
    assert json.loads(settings.read_bytes()) == restored


@pytest.mark.parametrize(
    ("original", "installed"),
    [(_document(ORIGINAL), False), (_document(ORIGINAL), True), (None, True), ("{}", False)],
)
def test_a_change_made_while_it_asks_is_not_overwritten(
    settings, monkeypatch, capsys, original, installed
):
    if original is not None:
        _write(settings, original)
    if installed:
        _install()
    changed = b'{"trustedWorkspaces": ["/w"]}'

    def answer(_):
        settings.write_bytes(changed)
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    act = statusline.cmd_uninstall if installed else statusline.cmd_install

    assert act(["--agent", "antigravity"]) == 1
    assert settings.read_bytes() == changed
    assert "changed while this was waiting" in capsys.readouterr().err


@pytest.mark.parametrize(
    "original", [_document(ORIGINAL, enabled=False), _document("", enabled=False)]
)
def test_a_status_line_that_is_off_stays_off(settings, capsys, original):
    _write(settings, original)

    assert _install() == 0
    assert json.loads(settings.read_bytes())["statusLine"]["enabled"] is False
    assert "nothing is captured" in capsys.readouterr().out
    assert statusline.cmd_status([]) == 0
    assert "nothing is captured" in capsys.readouterr().out


@pytest.mark.parametrize(
    "original",
    [
        "not json",
        "[]",
        '{"statusLine": {"command": 3}}',
        '{"statusLine": {}, "statusLine": {}}',
        '{"statusLine": {"command": "echo shadowed", "command": "echo live"}}',
    ],
)
def test_a_file_that_cannot_be_edited_safely_is_left_alone(settings, capsys, original):
    _write(settings, original)

    assert _install() == 1
    assert settings.read_bytes() == original.encode()
    assert "left" in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to read-only folders")
@pytest.mark.parametrize("installed", [False, True])
def test_a_folder_that_cannot_be_written_is_reported(settings, capsys, installed):
    _write(settings, _document(ORIGINAL))
    if installed:
        _install()
    before = settings.read_bytes()
    settings.parent.chmod(0o500)

    try:
        assert (_uninstall() if installed else _install()) == 1
    finally:
        settings.parent.chmod(0o700)
    assert settings.read_bytes() == before
    assert "could not write" in capsys.readouterr().err


def test_install_asks_first(settings, monkeypatch, capsys):
    _write(settings, _document(ORIGINAL))
    monkeypatch.setattr("builtins.input", lambda _: "n")

    assert statusline.cmd_install(["--agent", "antigravity"]) == 0
    assert settings.read_text() == _document(ORIGINAL)
    out = capsys.readouterr().out
    assert "+++" in out and "aborted" in out


def test_install_keeps_a_backup(settings):
    _write(settings, _document(ORIGINAL))
    _install()

    assert settings.with_name("settings.json.bak").read_text() == _document(ORIGINAL)


def test_a_file_loadout_generates_is_left_alone_and_the_entry_printed(settings, home, capsys):
    _write(settings, _document(ORIGINAL))
    record = home / ".config" / "loadout" / "written" / "antigravity.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"written": {str(settings): "hash"}}))

    assert _install() == 0
    assert settings.read_text() == _document(ORIGINAL)
    out = capsys.readouterr().out
    assert "left alone" in out
    entry = json.loads("{" + out[out.index('\n"statusLine": ') :] + "}")["statusLine"]
    assert entry["command"].startswith(antigravity.MARKER)
    assert "restart" not in out


@pytest.mark.parametrize("command", ["~/line", "$HOME/line", "{link}", "python3 {link} --flag"])
def test_a_script_that_already_captures_is_not_wrapped(settings, home, capsys, command):
    script = home / "repo" / "line.py"
    script.parent.mkdir()
    script.write_text("# runs rl usage capture antigravity\n")
    link = home / "line"
    link.symlink_to(script)
    _write(settings, _document(command.format(link=link)))

    assert _install() == 0
    assert settings.read_text() == _document(command.format(link=link))
    assert "already captured" in capsys.readouterr().out
    assert statusline.cmd_status([]) == 0
    assert "antigravity capture: run by" in capsys.readouterr().out
    assert _uninstall() == 0
    assert "yours to remove" in capsys.readouterr().out


@pytest.mark.parametrize("content", [b"\xff\xfe binary", None])
def test_a_script_that_cannot_be_read_is_wrapped(settings, home, content):
    script = home / "line"
    script.write_bytes(content or b"usage capture antigravity")
    if content is None:
        script.chmod(0)
    _write(settings, _document(str(script)))

    assert _install() == 0
    assert _command(settings).startswith(antigravity.MARKER)
    if content is None:
        script.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches any folder")
def test_a_word_inside_a_folder_that_cannot_be_searched(settings, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    _write(settings, _document(f"echo {locked}/x"))
    locked.chmod(0)

    try:
        assert _install() == 0
        assert _command(settings).startswith(antigravity.MARKER)
    finally:
        locked.chmod(0o700)


def test_doctor_reports_the_install_and_the_capture_age(settings, tmp_path, capsys):
    _write(settings, _document("echo line"))

    def doctor():
        capsys.readouterr()
        statusline.cmd_status([])
        return capsys.readouterr().out

    assert "antigravity capture: not installed" in doctor()
    _install()
    installed = doctor()
    assert "antigravity capture: installed\n" in installed
    assert f"antigravity capture file: none ({_captured()})" in installed
    _run(_command(settings), tmp_path)
    assert f"antigravity capture file: {_captured()} (age " in doctor()
    _captured().write_text("junk")
    assert f"antigravity capture file: {_captured()} (invalid)" in doctor()


def test_doctor_reports_a_missing_rl(settings, tmp_path, monkeypatch, capsys):
    link = tmp_path / "rl"
    link.symlink_to(sys.argv[0])
    monkeypatch.setattr(sys, "argv", [str(link)])
    _install()
    link.unlink()
    capsys.readouterr()

    statusline.cmd_status([])

    assert f"installed, but {link} is missing" in capsys.readouterr().out


def test_doctor_without_antigravity_says_so(tmp_path, capsys):
    statusline.cmd_status(["--settings", str(tmp_path / "claude.json")])

    assert "antigravity target: none (" in capsys.readouterr().out


def _claude(tmp_path, monkeypatch):
    claude = tmp_path / "claude" / "settings.json"
    claude.parent.mkdir()
    claude.write_text(
        json.dumps({"statusLine": {"type": "command", "command": "input=$(cat); echo c"}})
    )
    monkeypatch.setenv("RINGLEADER_CLAUDE_SETTINGS", str(claude))
    return claude


def test_plain_install_covers_both_agents(settings, tmp_path, monkeypatch):
    claude = _claude(tmp_path, monkeypatch)
    original = claude.read_bytes()
    _write(settings, _document("echo line"))

    assert setup.cmd_install(["statusline", "--yes"]) == 0
    assert statusline.MARKER in _command(claude)
    assert _command(settings).startswith(antigravity.MARKER)
    assert setup.cmd_uninstall(["statusline", "--yes"]) == 0
    assert claude.read_bytes() == original
    assert settings.read_text() == _document("echo line")


def test_plain_install_with_only_antigravity(settings, capsys):
    _write(settings, _document("echo line"))

    assert statusline.cmd_install(["--yes"]) == 0
    assert _command(settings).startswith(antigravity.MARKER)
    assert "claude: not found" in capsys.readouterr().out


def test_plain_install_with_only_claude(home, settings, tmp_path, monkeypatch, capsys):
    claude = _claude(tmp_path, monkeypatch)
    settings.parent.rmdir()

    assert statusline.cmd_install(["--yes"]) == 0
    assert statusline.MARKER in _command(claude)
    assert not settings.parent.exists()
    assert "antigravity: not found" in capsys.readouterr().out


def test_plain_install_with_neither_fails_as_it_did_for_claude(home, settings, capsys):
    settings.parent.rmdir()

    assert statusline.cmd_install(["--yes"]) == 1
    assert "could not read" in capsys.readouterr().err


def test_settings_alone_still_means_claude(settings, tmp_path, monkeypatch):
    claude = _claude(tmp_path, monkeypatch)
    _write(settings, _document("echo line"))

    assert statusline.cmd_install(["--settings", str(claude), "--yes"]) == 0
    assert statusline.MARKER in _command(claude)
    assert settings.read_text() == _document("echo line")


def test_another_antigravity_home_by_path(home, tmp_path):
    other = tmp_path / "other" / "settings.json"
    other.parent.mkdir()
    _write(other, _document("echo line"))

    assert _install("--settings", str(other)) == 0
    assert _command(other).startswith(antigravity.MARKER)
    assert _uninstall("--settings", str(other)) == 0
    assert other.read_text() == _document("echo line")


def test_antigravity_not_found(home, settings, capsys):
    settings.parent.rmdir()

    assert _install() == 1
    assert "not found" in capsys.readouterr().err
    assert not settings.parent.exists()


def test_windows_is_refused(settings, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")

    assert _install() == 1
    assert "Windows" in capsys.readouterr().err
    assert not settings.exists()
