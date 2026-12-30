import json
import os
import shutil
import signal
import stat
import subprocess
import time

import pytest
from ringleader.commands import statusline
from ringleader.paths import state_dir

BASE_CMD = "input=$(cat); echo \"$input\" | jq -r '.model.display_name'"
OLD_SNIPPET = (
    "printf '%s' \"$input\" | jq -c '{captured_at: (now|floor), rate_limits}' "
    '> "$D/claude-limits.json.tmp" 2>/dev/null && '
    'mv -f "$D/claude-limits.json.tmp" "$D/claude-limits.json";'
)


def _settings(tmp_path, cmd=BASE_CMD, extra=None):
    p = tmp_path / "settings.json"
    body = {"statusLine": {"type": "command", "command": cmd}, "model": "opus"}
    if extra:
        body.update(extra)
    p.write_text(json.dumps(body, indent=2), encoding="utf-8")
    return p


def test_install_inserts_snippet_and_preserves_everything_else(tmp_path):
    p = _settings(tmp_path)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    body = json.loads(p.read_text())
    assert rc == 0
    assert "ringleader-capture" in body["statusLine"]["command"]
    assert BASE_CMD in body["statusLine"]["command"]  # original command intact
    assert body["model"] == "opus"  # unrelated keys untouched
    assert body["statusLine"]["type"] == "command"


def test_install_ensures_state_dir_exists(tmp_path):
    p = _settings(tmp_path)

    statusline.cmd_install(["--settings", str(p), "--yes"])

    assert state_dir().exists()


def test_install_writes_a_backup(tmp_path):
    p = _settings(tmp_path)
    original = p.read_text()

    statusline.cmd_install(["--settings", str(p), "--yes"])

    backup = p.with_name(p.name + ".bak")
    assert backup.exists()
    assert backup.read_text() == original


def test_install_is_idempotent(tmp_path):
    p = _settings(tmp_path)
    statusline.cmd_install(["--settings", str(p), "--yes"])
    once = p.read_text()

    statusline.cmd_install(["--settings", str(p), "--yes"])

    assert p.read_text() == once


@pytest.mark.parametrize("escaped_keys", [False, True])
def test_uninstall_restores_the_original_exactly(tmp_path, escaped_keys):
    p = tmp_path / "settings.json"
    original = json.dumps(
        {
            "statusLine": {"type": "command", "command": BASE_CMD},
            "model": "opus",
            "note": "café raw unicode ☕",
        },
        indent=4,
        ensure_ascii=False,
    )
    if escaped_keys:
        original = original.replace('"statusLine"', r'"status\u004cine"').replace(
            '"command":', r'"comm\u0061nd":'
        )
    p.write_text(original, encoding="utf-8")
    statusline.cmd_install(["--settings", str(p), "--yes"])

    rc = statusline.cmd_uninstall(["--settings", str(p), "--yes"])

    assert rc == 0
    # raw bytes, not just parsed equality — a round-trip that re-dumps the whole
    # document (e.g. ensure_ascii escaping, a different indent) can pass a parsed
    # comparison while still mangling content this task promises to leave untouched.
    assert p.read_text(encoding="utf-8") == original


def test_refuses_when_no_statusline_configured(tmp_path, capsys):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"model": "opus"}), encoding="utf-8")

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc != 0
    assert "jq -c" in capsys.readouterr().out  # prints the snippet to paste
    assert json.loads(p.read_text()) == {"model": "opus"}  # unchanged


def test_refuses_when_the_command_does_not_capture_stdin(tmp_path, capsys):
    p = _settings(tmp_path, cmd="echo hello")

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc != 0
    assert json.loads(p.read_text())["statusLine"]["command"] == "echo hello"


def test_status_reports_not_installed(tmp_path, capsys):
    p = _settings(tmp_path)

    statusline.cmd_status(["--settings", str(p)])

    assert "not installed" in capsys.readouterr().out.lower()


DECOY_COMMAND = "DECOY-SHOULD-NOT-BE-TOUCHED"


def _settings_with_nested_decoy(tmp_path, *, decoy_before: bool):
    real_status_line = {"statusLine": {"type": "command", "command": BASE_CMD}}
    decoy = {"someExtension": {"statusLine": {"command": DECOY_COMMAND}}}
    body = {**decoy, **real_status_line} if decoy_before else {**real_status_line, **decoy}
    body["model"] = "opus"
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(body, indent=2), encoding="utf-8")
    return p


def test_install_targets_top_level_statusline_not_a_decoy_before_it(tmp_path):
    p = _settings_with_nested_decoy(tmp_path, decoy_before=True)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    raw = p.read_text()
    body = json.loads(raw)
    assert rc == 0
    assert statusline.MARKER in body["statusLine"]["command"]
    assert BASE_CMD in body["statusLine"]["command"]
    assert body["someExtension"]["statusLine"]["command"] == DECOY_COMMAND
    assert raw.count(DECOY_COMMAND) == 1


def test_install_targets_top_level_statusline_not_a_decoy_after_it(tmp_path):
    p = _settings_with_nested_decoy(tmp_path, decoy_before=False)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    raw = p.read_text()
    body = json.loads(raw)
    assert rc == 0
    assert statusline.MARKER in body["statusLine"]["command"]
    assert BASE_CMD in body["statusLine"]["command"]
    assert body["someExtension"]["statusLine"]["command"] == DECOY_COMMAND
    assert raw.count(DECOY_COMMAND) == 1


BASE_SCRIPT = "#!/bin/bash\ninput=$(cat)\n\necho \"$input\" | jq -r '.model.display_name'\n"


def _script(tmp_path, content=BASE_SCRIPT, name="statusline.sh"):
    s = tmp_path / name
    s.write_text(content, encoding="utf-8")
    return s


def _settings_for_script(tmp_path, script, extra=None):
    return _settings(tmp_path, cmd=str(script), extra=extra)


def test_install_splices_into_a_script_file(tmp_path):
    script = _script(tmp_path)
    original = script.read_text()
    p = _settings_for_script(tmp_path, script)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc == 0
    new_content = script.read_text()
    lines = new_content.splitlines()
    idx = next(i for i, line in enumerate(lines) if "input=$(cat)" in line)
    assert lines[idx + 1] == statusline.MARKER
    assert lines[idx + 3] == statusline.MARKER
    assert "jq -c" in lines[idx + 2]
    # inserted immediately after the capture line, nothing else touched
    assert new_content.startswith("".join(original.splitlines(keepends=True)[: idx + 1]))
    assert new_content.endswith("".join(original.splitlines(keepends=True)[idx + 1 :]))
    # the settings file itself is untouched — it still just names the script
    assert json.loads(p.read_text())["statusLine"]["command"] == str(script)


def test_uninstall_from_script_restores_the_original_exactly(tmp_path):
    script = _script(tmp_path)
    original = script.read_text()
    p = _settings_for_script(tmp_path, script)
    statusline.cmd_install(["--settings", str(p), "--yes"])

    rc = statusline.cmd_uninstall(["--settings", str(p), "--yes"])

    assert rc == 0
    assert script.read_text() == original


def test_script_install_writes_a_backup(tmp_path):
    script = _script(tmp_path)
    original = script.read_text()
    p = _settings_for_script(tmp_path, script)

    statusline.cmd_install(["--settings", str(p), "--yes"])

    backup = script.with_name(script.name + ".bak")
    assert backup.exists()
    assert backup.read_text() == original


def test_script_install_is_idempotent(tmp_path):
    script = _script(tmp_path)
    p = _settings_for_script(tmp_path, script)
    statusline.cmd_install(["--settings", str(p), "--yes"])
    once = script.read_text()

    statusline.cmd_install(["--settings", str(p), "--yes"])

    assert script.read_text() == once


def test_script_install_refuses_when_the_referenced_file_is_missing(tmp_path, capsys):
    missing = tmp_path / "no-such-script.sh"
    p = _settings_for_script(tmp_path, missing)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc != 0
    assert not missing.exists()
    assert "jq -c" in capsys.readouterr().out


def test_script_install_refuses_when_the_script_has_no_stdin_capture(tmp_path, capsys):
    script = _script(tmp_path, content="#!/bin/bash\necho hello\n")
    original = script.read_text()
    p = _settings_for_script(tmp_path, script)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc != 0
    assert script.read_text() == original
    assert "jq -c" in capsys.readouterr().out


def test_status_reports_script_target_and_snippet_state(tmp_path, capsys):
    script = _script(tmp_path)
    p = _settings_for_script(tmp_path, script)

    statusline.cmd_status(["--settings", str(p)])
    lines = capsys.readouterr().out.splitlines()
    assert f"target: script ({script})" in lines
    assert "snippet: not installed" in lines

    statusline.cmd_install(["--settings", str(p), "--yes"])

    statusline.cmd_status(["--settings", str(p)])
    assert "snippet: installed" in capsys.readouterr().out.splitlines()


def test_status_reports_inline_target(tmp_path, capsys):
    p = _settings(tmp_path)

    statusline.cmd_status(["--settings", str(p)])

    assert "target: inline command" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("second_key", ["statusLine", r"status\u004cine"])
def test_install_refuses_on_duplicate_top_level_statusline_key(tmp_path, capsys, second_key):
    p = tmp_path / "settings.json"
    raw = (
        '{"statusLine": {"type": "command", "command": "DECOY"}, '
        f'"{second_key}": {{"type": "command", "command": {json.dumps(BASE_CMD)}}}}}'
    )
    p.write_text(raw, encoding="utf-8")

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc != 0
    assert p.read_text() == raw
    assert "duplicate" in capsys.readouterr().err.lower()


def test_install_refuses_on_non_string_command(tmp_path, capsys):
    p = _settings(tmp_path, extra=None)
    body = json.loads(p.read_text())
    body["statusLine"]["command"] = 123
    original = json.dumps(body, indent=2)
    p.write_text(original, encoding="utf-8")

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc != 0
    assert p.read_text() == original
    assert "not a string" in capsys.readouterr().err.lower()


def test_status_refuses_on_non_string_command(tmp_path, capsys):
    p = _settings(tmp_path)
    body = json.loads(p.read_text())
    body["statusLine"]["command"] = 123
    p.write_text(json.dumps(body, indent=2), encoding="utf-8")

    rc = statusline.cmd_status(["--settings", str(p)])

    assert rc != 0
    assert "not a string" in capsys.readouterr().err.lower()


def test_script_install_preserves_the_scripts_mode(tmp_path):
    script = _script(tmp_path)
    script.chmod(0o755)
    p = _settings_for_script(tmp_path, script)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    assert rc == 0
    assert stat.S_IMODE(script.stat().st_mode) == 0o755


def test_install_writes_through_a_symlinked_settings_file(tmp_path):
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    real = _settings(dotfiles)
    link = tmp_path / "settings.json"
    link.symlink_to(real)

    rc = statusline.cmd_install(["--settings", str(link), "--yes"])

    assert rc == 0
    assert link.is_symlink()
    assert "ringleader-capture" in json.loads(real.read_text())["statusLine"]["command"]


def test_install_leaves_a_settings_file_loadout_generates(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    p = _settings(tmp_path)
    original = p.read_text()
    record = home / ".config" / "loadout" / "written" / "root.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"version": 1, "written": {str(p): {"kind": "text"}}}))

    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0

    assert p.read_text() == original
    assert f"left alone: {p} is generated by loadout" in capsys.readouterr().out


def _old_inline_cmd(state_path):
    resolved = OLD_SNIPPET.replace("$D", str(state_path))
    return f"{BASE_CMD}\n{statusline.MARKER}\n{resolved}\n{statusline.MARKER}"


def _old_script_text(state_path):
    resolved = OLD_SNIPPET.replace("$D", str(state_path))
    return (
        "#!/bin/bash\n"
        "input=$(cat)\n"
        f"{statusline.MARKER}\n{resolved}\n{statusline.MARKER}\n"
        "\necho \"$input\" | jq -r '.model.display_name'\n"
    )


def test_install_upgrades_old_inline_snippet_and_uninstall_restores(tmp_path, capsys):
    p = _settings(tmp_path, cmd=_old_inline_cmd(state_dir()))
    before = p.read_text()

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "updated capture snippet" in out
    updated_cmd = json.loads(p.read_text())["statusLine"]["command"]
    assert "prompt_cache" in updated_cmd
    assert updated_cmd.startswith(BASE_CMD + "\n" + statusline.MARKER)
    assert p.with_name(p.name + ".bak").read_text() == before

    # Re-running after upgrade is idempotent
    rc2 = statusline.cmd_install(["--settings", str(p), "--yes"])
    assert rc2 == 0
    assert "already installed" in capsys.readouterr().out

    # Uninstall restores the exact original command
    rc3 = statusline.cmd_uninstall(["--settings", str(p), "--yes"])
    assert rc3 == 0
    assert json.loads(p.read_text())["statusLine"]["command"] == BASE_CMD


def test_install_upgrades_old_script_snippet_and_uninstall_restores(tmp_path, capsys):
    script = _script(tmp_path, content=_old_script_text(state_dir()))
    before = script.read_text()
    p = _settings_for_script(tmp_path, script)

    rc = statusline.cmd_install(["--settings", str(p), "--yes"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "updated capture snippet" in out
    updated = script.read_text()
    assert "prompt_cache" in updated
    assert updated.count(statusline.MARKER) == 2
    assert script.with_name(script.name + ".bak").read_text() == before

    rc2 = statusline.cmd_install(["--settings", str(p), "--yes"])
    assert rc2 == 0
    assert "already installed" in capsys.readouterr().out

    rc3 = statusline.cmd_uninstall(["--settings", str(p), "--yes"])
    assert rc3 == 0
    assert script.read_text() == BASE_SCRIPT


def test_uninstall_removes_old_inline_and_script_snippets(tmp_path):
    inline_dir = tmp_path / "inline"
    inline_dir.mkdir()
    inline_settings = _settings(inline_dir, cmd=_old_inline_cmd(state_dir()))
    script = _script(tmp_path, content=_old_script_text(state_dir()))
    script_settings = _settings_for_script(tmp_path, script)

    assert statusline.cmd_uninstall(["--settings", str(inline_settings), "--yes"]) == 0
    assert json.loads(inline_settings.read_text())["statusLine"]["command"] == BASE_CMD

    assert statusline.cmd_uninstall(["--settings", str(script_settings), "--yes"]) == 0
    assert script.read_text() == BASE_SCRIPT


def test_install_and_uninstall_refuse_malformed_single_marker_inline(tmp_path, capsys):
    broken = f"{BASE_CMD}\n{statusline.MARKER}\necho broken"
    p = _settings(tmp_path, cmd=broken)
    original = p.read_text()

    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 1
    assert p.read_text() == original
    assert "not a matching block" in capsys.readouterr().err

    assert statusline.cmd_uninstall(["--settings", str(p), "--yes"]) == 1
    assert p.read_text() == original
    assert "not a matching block" in capsys.readouterr().err

    assert statusline.cmd_status(["--settings", str(p)]) == 0
    out = capsys.readouterr().out
    assert "installed, malformed" in out
    assert "older form" not in out


def test_install_refuses_malformed_single_marker_script(tmp_path, capsys):
    broken = f"#!/bin/bash\ninput=$(cat)\n{statusline.MARKER}\necho broken\n"
    script = _script(tmp_path, content=broken)
    p = _settings_for_script(tmp_path, script)

    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 1
    assert script.read_text() == broken
    assert "not a matching block" in capsys.readouterr().err


def test_status_reports_older_snippet_form(tmp_path, capsys):
    p_inline = _settings(tmp_path, cmd=_old_inline_cmd(state_dir()))
    assert statusline.cmd_status(["--settings", str(p_inline)]) == 0
    out_inline = capsys.readouterr().out
    assert "installed, older form" in out_inline
    assert "rl install statusline" in out_inline

    script = _script(tmp_path, content=_old_script_text(state_dir()))
    p_script = _settings_for_script(tmp_path, script)
    assert statusline.cmd_status(["--settings", str(p_script)]) == 0
    out_script = capsys.readouterr().out
    assert "installed, older form" in out_script
    assert "rl install statusline" in out_script


def test_status_reports_capture_age_from_captured_at_and_invalid(tmp_path, capsys):
    p = _settings(tmp_path)
    statusline.cmd_install(["--settings", str(p), "--yes"])
    capsys.readouterr()

    capture = state_dir() / "claude-limits.json"
    now = int(time.time())
    capture.write_text(
        json.dumps(
            {
                "captured_at": now - 120,
                "rate_limits": {
                    "five_hour": {"used_percentage": 15, "resets_at": now + 3600},
                },
            }
        ),
        encoding="utf-8",
    )

    assert statusline.cmd_status(["--settings", str(p)]) == 0
    out = capsys.readouterr().out
    assert "age 12" in out
    assert "windows current: yes" in out

    capture.write_text("{not json", encoding="utf-8")
    assert statusline.cmd_status(["--settings", str(p)]) == 0
    bad_out = capsys.readouterr().out
    assert "(invalid)" in bad_out
    assert "windows current: no" in bad_out


def _payload(
    *,
    prompt_cache: object = ...,
    five_pct: float = 12.0,
    resets_at: int | None = None,
    model: str = "Opus",
) -> str:
    now = int(time.time())
    body: dict[str, object] = {
        "model": {"display_name": model},
        "rate_limits": {
            "five_hour": {"used_percentage": five_pct, "resets_at": resets_at or now + 3600},
        },
    }
    if prompt_cache is not ...:
        body["prompt_cache"] = prompt_cache
    return json.dumps(body)


def _run_script(script: object, payload_str: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script)],
        input=payload_str,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_snippet_saves_request_time_and_guards_stale(tmp_path):
    strict_script = (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "input=$(cat)\n"
        "echo \"$input\" | jq -r '.model.display_name'\n"
    )
    script = _script(tmp_path, content=strict_script)
    p = _settings_for_script(tmp_path, script)
    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0

    capture = state_dir() / "claude-limits.json"
    now = int(time.time())

    # 1. Fresh request (5m TTL): captured_at == expires_at - 300
    expires_1 = now + 200
    expected_1 = expires_1 - 300
    resets = now + 3600
    payload_1 = _payload(
        prompt_cache={"ttl": "5m", "expires_at": expires_1}, five_pct=20, resets_at=resets
    )
    res = _run_script(script, payload_1)
    assert res.returncode == 0
    assert res.stdout == "Opus\n"
    assert res.stderr == ""
    saved = json.loads(capture.read_text(encoding="utf-8"))
    assert saved["captured_at"] == expected_1
    assert saved["rate_limits"]["five_hour"]["used_percentage"] == 20

    # 2. Idle redraw (same request time, same figure): saved content unchanged
    before_redraw = capture.read_text(encoding="utf-8")
    res = _run_script(script, payload_1)
    assert res.returncode == 0
    assert res.stdout == "Opus\n"
    assert res.stderr == ""
    assert capture.read_text(encoding="utf-8") == before_redraw

    # 3. Same request time, higher figure (subagent request): saved
    res = _run_script(
        script, _payload(prompt_cache={"ttl": "5m", "expires_at": expires_1}, five_pct=25)
    )
    assert res.returncode == 0
    assert res.stdout == "Opus\n"
    saved = json.loads(capture.read_text(encoding="utf-8"))
    assert saved["captured_at"] == expected_1
    assert saved["rate_limits"]["five_hour"]["used_percentage"] == 25

    # 4. Newer request (1h TTL): overwrites with expires_at - 3600
    expires_2 = now + 3550
    expected_2 = expires_2 - 3600
    assert expected_2 > expected_1
    res = _run_script(
        script, _payload(prompt_cache={"ttl": "1h", "expires_at": expires_2}, five_pct=35)
    )
    assert res.returncode == 0
    saved = json.loads(capture.read_text(encoding="utf-8"))
    assert saved["captured_at"] == expected_2
    assert saved["rate_limits"]["five_hour"]["used_percentage"] == 35

    # 5. Older session does not overwrite newer figure
    res = _run_script(
        script, _payload(prompt_cache={"ttl": "5m", "expires_at": expires_1}, five_pct=10)
    )
    assert res.returncode == 0
    assert res.stdout == "Opus\n"
    saved = json.loads(capture.read_text(encoding="utf-8"))
    assert saved["captured_at"] == expected_2
    assert saved["rate_limits"]["five_hour"]["used_percentage"] == 35

    # 6. Request time in the future is capped at now
    res = _run_script(
        script,
        _payload(prompt_cache={"ttl": "5m", "expires_at": now + 500}, five_pct=45),
    )
    assert res.returncode == 0
    saved = json.loads(capture.read_text(encoding="utf-8"))
    assert saved["captured_at"] <= int(time.time())
    assert saved["captured_at"] >= now - 1
    assert saved["rate_limits"]["five_hour"]["used_percentage"] == 45

    # 7. Corrupt future captured_at (> now + 60) is healed by a valid request
    capture.write_text(json.dumps({"captured_at": now + 3600, "rate_limits": {}}), encoding="utf-8")
    res = _run_script(
        script, _payload(prompt_cache={"ttl": "5m", "expires_at": expires_1}, five_pct=50)
    )
    assert res.returncode == 0
    saved = json.loads(capture.read_text(encoding="utf-8"))
    assert saved["captured_at"] == expected_1
    assert saved["rate_limits"]["five_hour"]["used_percentage"] == 50


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_snippet_ignores_missing_null_or_unknown_prompt_cache(tmp_path):
    strict_script = (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "input=$(cat)\n"
        "echo \"$input\" | jq -r '.model.display_name'\n"
    )
    script = _script(tmp_path, content=strict_script)
    p = _settings_for_script(tmp_path, script)
    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0

    capture = state_dir() / "claude-limits.json"
    now = int(time.time())
    res = _run_script(
        script, _payload(prompt_cache={"ttl": "5m", "expires_at": now + 200}, five_pct=20)
    )
    assert res.returncode == 0
    before_bad = capture.read_text(encoding="utf-8")

    bad_cases: list[object] = [
        ...,
        None,
        "not-an-object",
        {},
        {"ttl": "10m", "expires_at": now + 600},
        {"ttl": None, "expires_at": now + 300},
        {"ttl": "5m", "expires_at": None},
        {"ttl": "5m", "expires_at": str(now + 300)},
        {"ttl": "5m", "expires_at": 100},
    ]
    for bad_cache in bad_cases:
        res = _run_script(script, _payload(prompt_cache=bad_cache, five_pct=99))
        assert res.returncode == 0, bad_cache
        assert res.stdout == "Opus\n", bad_cache
        assert res.stderr == "", bad_cache
        assert capture.read_text(encoding="utf-8") == before_bad, bad_cache
    assert not list(state_dir().glob("claude-limits.json.tmp*"))


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_snippet_saves_nothing_without_existing_file_on_missing_prompt_cache(tmp_path):
    script = _script(tmp_path)
    p = _settings_for_script(tmp_path, script)
    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0

    capture = state_dir() / "claude-limits.json"
    res = _run_script(script, _payload(prompt_cache=..., five_pct=15))
    assert res.returncode == 0
    assert res.stdout == "Opus\n"
    assert res.stderr == ""
    assert not capture.exists()
    assert not list(state_dir().glob("claude-limits.json.tmp*"))


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_inline_command_executes_snippet_and_preserves_stdout(tmp_path):
    p = _settings(tmp_path)
    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0
    cmd = json.loads(p.read_text(encoding="utf-8"))["statusLine"]["command"]

    now = int(time.time())
    expires = now + 240
    res = subprocess.run(
        ["sh", "-c", cmd],
        input=_payload(prompt_cache={"ttl": "5m", "expires_at": expires}, five_pct=18),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0
    assert res.stdout == "Opus\n"
    assert res.stderr == ""
    saved = json.loads((state_dir() / "claude-limits.json").read_text(encoding="utf-8"))
    assert saved["captured_at"] == expires - 300
    assert saved["rate_limits"]["five_hour"]["used_percentage"] == 18


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_snippet_ignores_missing_null_or_non_numeric_rate_limits(tmp_path):
    strict_script = (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "input=$(cat)\n"
        "echo \"$input\" | jq -r '.model.display_name'\n"
    )
    script = _script(tmp_path, content=strict_script)
    p = _settings_for_script(tmp_path, script)
    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0

    capture = state_dir() / "claude-limits.json"
    now = int(time.time())
    res = _run_script(
        script,
        _payload(prompt_cache={"ttl": "5m", "expires_at": now + 100}, five_pct=40),
    )
    assert res.returncode == 0
    before = capture.read_text(encoding="utf-8")

    newer_cache = {"ttl": "5m", "expires_at": now + 250}
    bad_limits: list[object] = [
        ...,
        None,
        "not-an-object",
        [],
        {},
        {"five_hour": None},
        {"five_hour": {"used_percentage": None, "resets_at": now + 3600}},
        {"five_hour": {"used_percentage": "40", "resets_at": now + 3600}},
        {"five_hour": {"used_percentage": True, "resets_at": now + 3600}},
    ]
    for bad in bad_limits:
        body: dict[str, object] = {
            "model": {"display_name": "Opus"},
            "prompt_cache": newer_cache,
        }
        if bad is not ...:
            body["rate_limits"] = bad
        res = _run_script(script, json.dumps(body))
        assert res.returncode == 0, bad
        assert res.stdout == "Opus\n", bad
        assert res.stderr == "", bad
        assert capture.read_text(encoding="utf-8") == before, bad

    # Zero is a valid numeric used_percentage; a valid second window alongside a bad one also saves
    zero_body = {
        "model": {"display_name": "Opus"},
        "prompt_cache": newer_cache,
        "rate_limits": {
            "five_hour": "bad",
            "seven_day": {"used_percentage": 0, "resets_at": now + 86400},
        },
    }
    res = _run_script(script, json.dumps(zero_body))
    assert res.returncode == 0
    saved = json.loads(capture.read_text(encoding="utf-8"))
    assert saved["captured_at"] == (now + 250) - 300
    assert saved["rate_limits"]["seven_day"]["used_percentage"] == 0


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_snippet_leaves_no_temp_file_when_killed_during_jq(tmp_path):
    script = _script(tmp_path)
    p = _settings_for_script(tmp_path, script)
    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    started = tmp_path / "jq-started"
    fake_jq = fake_bin / "jq"
    fake_jq.write_text(
        f"#!/bin/sh\ntouch {started!s}\nsleep 10\n",
        encoding="utf-8",
    )
    fake_jq.chmod(0o755)

    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
    now = int(time.time())
    payload = _payload(prompt_cache={"ttl": "5m", "expires_at": now + 200}, five_pct=25)
    with subprocess.Popen(
        ["bash", str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    ) as proc:
        assert proc.stdin is not None
        proc.stdin.write(payload.encode("utf-8"))
        proc.stdin.close()
        deadline = time.monotonic() + 5
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started.exists()
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

    assert not list(state_dir().glob("claude-limits.json.tmp*"))


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
def test_snippet_cleans_dead_pid_temp_files_and_keeps_live_or_non_pid_files(tmp_path):
    script = _script(tmp_path)
    p = _settings_for_script(tmp_path, script)
    assert statusline.cmd_install(["--settings", str(p), "--yes"]) == 0

    dead_tmp = state_dir() / "claude-limits.json.tmp.99999999"
    live_tmp = state_dir() / f"claude-limits.json.tmp.{os.getpid()}"
    other_tmp = state_dir() / "claude-limits.json.tmp.keep"
    for f in (dead_tmp, live_tmp, other_tmp):
        f.write_text("partial", encoding="utf-8")

    now = int(time.time())
    res = _run_script(
        script,
        _payload(prompt_cache={"ttl": "5m", "expires_at": now + 200}, five_pct=30),
    )
    assert res.returncode == 0
    assert not dead_tmp.exists()
    assert live_tmp.exists()
    assert other_tmp.exists()
