from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ringleader.cli import main
from ringleader.config import Config, save_config
from ringleader.paths import state_dir
from ringleader.usage import (
    accounts,
    codex_capture,
    codex_limits,
    remote_cache,
)
from ringleader.usage.accounts import detected_id
from ringleader.usage.remote_cache import CacheKey, RemoteCache
from ringleader.usage.remote_types import ProviderResult, QuotaWindow, SubscriptionData

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
RESET_5H = NOW + timedelta(hours=4)
RESET_WEEKLY = NOW + timedelta(days=5)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)
    monkeypatch.setattr(codex_capture.time, "time", NOW.timestamp)


def _default_codex_home(tmp_path: Path) -> Path:
    return tmp_path / "_home" / ".codex"


def _write_rollout(
    root: Path,
    session_id: str,
    lines: list[dict[str, object]],
    *,
    relative: str = "sessions/2027/01/02",
) -> Path:
    path = root / relative / f"rollout-2027-01-02T11-00-00-{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _token_event(
    at: datetime,
    *,
    plan_type: str | None = "pro",
    limit_id: str | None = None,
    limit_name: str | None = None,
    primary: dict[str, object] | None = None,
    secondary: dict[str, object] | None = None,
) -> dict[str, object]:
    limits: dict[str, object] = {}
    if plan_type is not None:
        limits["plan_type"] = plan_type
    if limit_id is not None:
        limits["limit_id"] = limit_id
    if limit_name is not None:
        limits["limit_name"] = limit_name
    if primary is not None:
        limits["primary"] = primary
    if secondary is not None:
        limits["secondary"] = secondary
    return {
        "timestamp": at.isoformat(),
        "type": "event_msg",
        "payload": {"type": "token_count", "rate_limits": limits},
    }


def _standard_rollout(
    root: Path,
    session_id: str,
    *,
    at: datetime | None = None,
    weekly: float = 47.0,
    five_hour: float = 12.0,
    weekly_reset: datetime | None = None,
) -> Path:
    event_at = NOW - timedelta(seconds=30) if at is None else at
    reset_weekly = RESET_WEEKLY if weekly_reset is None else weekly_reset
    return _write_rollout(
        root,
        session_id,
        [
            {
                "timestamp": event_at.isoformat(),
                "type": "session_meta",
                "payload": {"id": session_id},
            },
            _token_event(
                event_at,
                plan_type="pro",
                primary={
                    "used_percent": five_hour,
                    "window_minutes": 300,
                    "resets_at": int(RESET_5H.timestamp()),
                },
                secondary={
                    "used_percent": weekly,
                    "window_minutes": 10080,
                    "resets_at": int(reset_weekly.timestamp()),
                },
            ),
        ],
    )


def _save_codex_fetched(account_id: str, fetched_at: datetime, weekly: float) -> None:
    windows = (
        QuotaWindow("codex:primary", "codex primary", 5.0, 300, RESET_5H.isoformat()),
        QuotaWindow("codex:secondary", "codex secondary", weekly, 10080, RESET_WEEKLY.isoformat()),
    )
    result = ProviderResult(
        "codex",
        "subscription",
        None,
        "ok",
        fetched_at.isoformat(),
        False,
        False,
        SubscriptionData("plus", None, windows),
        None,
    )
    key = CacheKey("codex", "subscription", "f" * 64, account=account_id)
    RemoteCache(version=2, clock=lambda: NOW).save(key, result, now=fetched_at)


def _hook_payload(session_id: str, rollout: Path) -> str:
    return json.dumps(
        {
            "session_id": session_id,
            "transcript_path": str(rollout),
            "hook_event_name": "SessionEnd",
            "model": "gpt-secret-model",
            "cwd": "/private/secret/prompt-dir",
        }
    )


def _run_hook(capsys, monkeypatch, payload: str, *, registry: Path | None = None) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    argv = ["session", "sweep", "--from-hook"]
    if registry is not None:
        argv.extend(["--registry", str(registry)])
    code = main(argv)
    captured = capsys.readouterr()
    assert (code, captured.out, captured.err) == (0, "", "")
    return code


def _limits_json(capsys) -> dict[str, object]:
    code = main(["usage", "limits", "--json"])
    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    return json.loads(out)


def _refresh_json(capsys, *extra: str) -> tuple[int, dict[str, object]]:
    code = main(["usage", "limits", "--refresh", "--json", *extra])
    out, err = capsys.readouterr()
    assert err == ""
    return code, json.loads(out)


def test_capture_stores_only_windows_time_and_plan_with_mode_0600(tmp_path):
    sid = "11111111-1111-1111-1111-111111111111"
    rollout = _standard_rollout(_default_codex_home(tmp_path), sid, weekly=47.0, five_hour=12.0)
    assert codex_capture.capture_from_hook_payload(_hook_payload(sid, rollout), now=NOW.timestamp())
    capture_path = codex_limits.default_capture_path()
    mode = capture_path.stat().st_mode & 0o777
    assert mode == 0o600
    raw_text = capture_path.read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    assert set(parsed) == {"version", "captured_at", "plan_type", "limits"}
    assert parsed["version"] == 1
    assert parsed["plan_type"] == "pro"
    assert set(parsed["limits"]) == {"codex"}
    assert set(parsed["limits"]["codex"]) == {"primary", "secondary"}
    for forbidden in (sid, str(rollout), "gpt-secret-model", "prompt-dir"):
        assert forbidden not in raw_text


def test_hook_captures_unmarked_session_without_auth_and_with_auth(tmp_path, capsys, monkeypatch):
    sid = "22222222-2222-2222-2222-222222222222"
    home = _default_codex_home(tmp_path)
    rollout = _standard_rollout(home, sid, weekly=47.0)
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home / "sessions"))
    assert _limits_json(capsys)["results"] == []

    _run_hook(capsys, monkeypatch, _hook_payload(sid, rollout))
    doc = _limits_json(capsys)
    assert (doc["version"], doc["kind"], doc["diagnostic"]) == (1, "usage_limits", None)
    [result] = doc["results"]
    assert result["provider"] == "codex"
    assert result["status"] == "ok"
    assert result["cached"] is True
    assert result["data"]["plan"] == "pro"
    assert [
        (w["key"], w["label"], w["used_percent"], w["duration_minutes"])
        for w in result["data"]["windows"]
    ] == [
        ("codex:primary", "codex primary", 12.0, 300),
        ("codex:secondary", "codex secondary", 47.0, 10080),
    ]

    listed = json.loads(
        (main(["usage", "account", "list", "--json"]) == 0) and capsys.readouterr().out
    )
    assert listed["accounts"][0]["signed_in"] is False

    (home / "auth.json").write_text("{}", encoding="utf-8")
    doc_with_auth = _limits_json(capsys)
    assert doc_with_auth["results"][0]["status"] == "ok"
    assert doc_with_auth["results"][0]["data"]["windows"][1]["used_percent"] == 47.0


def test_refresh_disabled_shows_capture_and_reports_not_fetchable(tmp_path, capsys, monkeypatch):
    sid = "33333333-3333-3333-3333-333333333333"
    home = _default_codex_home(tmp_path)
    rollout = _standard_rollout(home, sid, weekly=47.0)
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home / "sessions"))
    _run_hook(capsys, monkeypatch, _hook_payload(sid, rollout))

    code, doc = _refresh_json(capsys, "--older-than=1h")
    assert code == 0
    [result] = doc["results"]
    [entry] = doc["refresh"]
    assert result["status"] == "ok"
    assert result["data"]["windows"][1]["used_percent"] == 47.0
    assert (entry["outcome"], entry["code"]) == ("not_fetchable", "opt_in_required")


def test_newer_fetched_and_newer_capture_each_win(tmp_path, capsys, monkeypatch):
    sid = "44444444-4444-4444-4444-444444444444"
    home = _default_codex_home(tmp_path)
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text("{}", encoding="utf-8")
    account_id = detected_id("codex", str(home))

    older_rollout = _standard_rollout(home, sid, at=NOW - timedelta(minutes=5), weekly=21.0)
    _run_hook(capsys, monkeypatch, _hook_payload(sid, older_rollout))
    _save_codex_fetched(account_id, NOW - timedelta(minutes=1), weekly=63.0)

    [winner] = _limits_json(capsys)["results"]
    assert winner["data"]["windows"][1]["used_percent"] == 63.0
    assert winner["data"]["plan"] == "plus"

    newer_rollout = _standard_rollout(home, sid, at=NOW - timedelta(seconds=10), weekly=78.0)
    _run_hook(capsys, monkeypatch, _hook_payload(sid, newer_rollout))
    [winner2] = _limits_json(capsys)["results"]
    assert winner2["data"]["windows"][1]["used_percent"] == 78.0
    assert winner2["data"]["plan"] == "pro"

    save_config(Config(usage_codex_auth="agent"))
    code, refreshed = _refresh_json(capsys, "--older-than=1m")
    assert code == 0
    assert refreshed["refresh"][0]["outcome"] == "fresh"
    assert refreshed["results"][0]["data"]["windows"][1]["used_percent"] == 78.0


def test_older_capture_does_not_replace_newer_capture(tmp_path):
    home = _default_codex_home(tmp_path)
    newer = _standard_rollout(
        home, "55555555-5555-5555-5555-555555555555", at=NOW - timedelta(seconds=20), weekly=55.0
    )
    older = _standard_rollout(
        home, "66666666-6666-6666-6666-666666666666", at=NOW - timedelta(minutes=5), weekly=11.0
    )
    assert codex_capture.capture_from_hook_payload(
        _hook_payload("55555555-5555-5555-5555-555555555555", newer), now=NOW.timestamp()
    )
    assert not codex_capture.capture_from_hook_payload(
        _hook_payload("66666666-6666-6666-6666-666666666666", older), now=NOW.timestamp()
    )
    _, _, windows = codex_limits.read_capture(codex_limits.default_capture_path(), NOW)
    assert windows[1].used_percent == 55.0


def test_primary_only_weekly_and_multiple_limit_ids_are_preserved(tmp_path):
    sid = "77777777-7777-7777-7777-777777777777"
    at = NOW - timedelta(seconds=15)
    rollout = _write_rollout(
        _default_codex_home(tmp_path),
        sid,
        [
            _token_event(
                at,
                plan_type="team",
                limit_id="codex",
                primary={
                    "used_percent": 39.0,
                    "window_minutes": 10080,
                    "resets_at": int(RESET_WEEKLY.timestamp()),
                },
            ),
            _token_event(
                at + timedelta(milliseconds=100),
                plan_type="team",
                limit_id="codex_other",
                limit_name="Other Limit",
                primary={
                    "used_percent": 82.0,
                    "window_minutes": 300,
                    "resets_at": int(RESET_5H.timestamp()),
                },
            ),
        ],
    )
    assert codex_capture.capture_from_hook_payload(_hook_payload(sid, rollout), now=NOW.timestamp())
    _, plan, windows = codex_limits.read_capture(codex_limits.default_capture_path(), NOW)
    assert plan == "team"
    assert [(w.key, w.label, w.used_percent, w.duration_minutes) for w in windows] == [
        ("codex:primary", "codex primary", 39.0, 10080),
        ("codex_other:primary", "Other Limit primary", 82.0, 300),
    ]


def test_other_codex_home_and_symlink_escape_leave_no_capture(tmp_path, monkeypatch):
    sid = "88888888-8888-8888-8888-888888888888"
    other = tmp_path / "other-codex"
    other_rollout = _standard_rollout(other, sid, weekly=91.0)
    monkeypatch.setenv("CODEX_HOME", str(other))
    assert not codex_capture.capture_from_hook_payload(
        _hook_payload(sid, other_rollout), now=NOW.timestamp()
    )
    assert not codex_limits.default_capture_path().exists()

    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert not codex_capture.capture_from_hook_payload(
        _hook_payload(sid, other_rollout), now=NOW.timestamp()
    )
    assert not codex_limits.default_capture_path().exists()

    link = (
        _default_codex_home(tmp_path)
        / "sessions"
        / "2027"
        / "01"
        / "02"
        / f"rollout-2027-01-02T11-00-00-{sid}.jsonl"
    )
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(other_rollout)
    assert not codex_capture.capture_from_hook_payload(
        _hook_payload(sid, link), now=NOW.timestamp()
    )
    assert not codex_limits.default_capture_path().exists()


def test_excluded_session_and_unusable_exclusion_list_never_open_rollout(tmp_path, monkeypatch):
    sid = "99999999-9999-9999-9999-999999999999"
    rollout = _standard_rollout(_default_codex_home(tmp_path), sid, weekly=44.0)
    exclude_file = tmp_path / "exclude.json"
    exclude_file.write_text(json.dumps({"version": 1, "sessions": [f"codex:{sid}"], "paths": []}))
    save_config(Config(exclude_file=str(exclude_file)))

    opened: list[str] = []
    real_open = os.open

    def spy_open(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    assert not codex_capture.capture_from_hook_payload(
        _hook_payload(sid, rollout), now=NOW.timestamp()
    )
    assert str(rollout) not in opened
    assert not codex_limits.default_capture_path().exists()

    exclude_file.write_text("{broken")
    assert not codex_capture.capture_from_hook_payload(
        _hook_payload(sid, rollout), now=NOW.timestamp()
    )
    assert str(rollout) not in opened
    assert not codex_limits.default_capture_path().exists()


def test_reader_does_not_attach_default_capture_when_codex_home_differs(
    tmp_path, monkeypatch, capsys
):
    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    default_home = _default_codex_home(tmp_path)
    rollout = _standard_rollout(default_home, sid, weekly=47.0)
    assert codex_capture.capture_from_hook_payload(_hook_payload(sid, rollout), now=NOW.timestamp())

    other = tmp_path / "other-codex"
    other.mkdir()
    (other / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(other))
    [result] = _limits_json(capsys)["results"]
    assert (result["status"], result["diagnostic"]["code"]) == ("not_configured", "opt_in_required")
    assert accounts.default_context().default_codex_home == other


def test_damaged_capture_errors_only_codex_and_expired_window_reads_expired(tmp_path, capsys):
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
                "rate_limits": {
                    "seven_day": {"used_percentage": 22, "resets_at": int(RESET_WEEKLY.timestamp())}
                },
            }
        )
    )
    codex_limits.default_capture_path().write_text("{not json")
    results = _limits_json(capsys)["results"]
    assert [(r["provider"], r["status"]) for r in results] == [("claude", "ok"), ("codex", "error")]
    assert results[1]["diagnostic"]["code"] == "capture_invalid"

    sid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    past = NOW - timedelta(hours=2)
    rollout = _standard_rollout(_default_codex_home(tmp_path), sid, weekly=47.0, weekly_reset=past)
    assert codex_capture.capture_from_hook_payload(_hook_payload(sid, rollout), now=NOW.timestamp())
    assert main(["usage", "limits"]) == 0
    out = capsys.readouterr().out
    assert f"codex secondary (10,080 min)   expired at {past.isoformat()}" in out


def test_sweep_still_archives_when_capture_lock_is_held(tmp_path, capsys, monkeypatch):
    sid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    home = _default_codex_home(tmp_path)
    rollout = _standard_rollout(home, sid, weekly=47.0)
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home / "sessions"))
    reg = tmp_path / "registry.json"
    reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [
                    {
                        "sessionId": sid,
                        "file": str(rollout),
                        "project": str(tmp_path),
                        "source": "codex",
                        "decision": "harvested",
                        "finishOnExit": True,
                    }
                ],
                "archived": [],
                "deleted": [],
            }
        )
    )
    state_dir().mkdir(parents=True, exist_ok=True)
    lock_path = state_dir() / "codex-limits.lock"
    with lock_path.open("w") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        _run_hook(capsys, monkeypatch, _hook_payload(sid, rollout), registry=reg)
        elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert not rollout.exists()
    assert len(json.loads(reg.read_text())["archived"]) == 1
    assert not codex_limits.default_capture_path().exists()


def test_capture_cli_and_session_end_sh_work_end_to_end(tmp_path):
    sid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    home = tmp_path / "home"
    data = tmp_path / "data"
    config = tmp_path / "config"
    state = tmp_path / "state"
    rollout = _standard_rollout(home / ".codex", sid, weekly=47.0)
    payload = _hook_payload(sid, rollout)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_DATA_HOME": str(data),
        "XDG_CONFIG_HOME": str(config),
        "XDG_STATE_HOME": str(state),
    }

    cap = subprocess.run(
        [sys.executable, "-m", "ringleader", "usage", "capture", "codex"],
        input=payload,
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=10,
    )
    assert (cap.returncode, cap.stdout, cap.stderr) == (0, "", "")
    assert (data / "ringleader" / "codex-limits.json").is_file()

    # Legacy session_end.sh with a stub `rl` binary on PATH pointing to this checkout
    legacy_home = tmp_path / "legacy-home"
    legacy_data = tmp_path / "legacy-data"
    legacy_bin = tmp_path / "legacy-bin"
    legacy_bin.mkdir()
    rl_stub = legacy_bin / "rl"
    rl_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m ringleader "$@"\n', encoding="utf-8")
    rl_stub.chmod(0o755)
    legacy_rollout = _standard_rollout(legacy_home / ".codex", sid, weekly=49.0)
    legacy_env = {
        "PATH": f"{legacy_bin}:{os.environ['PATH']}",
        "HOME": str(legacy_home),
        "XDG_DATA_HOME": str(legacy_data),
        "XDG_CONFIG_HOME": str(tmp_path / "legacy-config"),
        "XDG_STATE_HOME": str(tmp_path / "legacy-state"),
    }
    sh_path = Path(__file__).resolve().parent.parent / "ringleader" / "hooks" / "session_end.sh"
    res = subprocess.run(
        ["/bin/sh", str(sh_path)],
        input=_hook_payload(sid, legacy_rollout),
        text=True,
        capture_output=True,
        check=False,
        env=legacy_env,
        timeout=10,
    )
    assert (res.returncode, res.stdout, res.stderr) == (0, "", "")
    saved = json.loads((legacy_data / "ringleader" / "codex-limits.json").read_text())
    assert saved["limits"]["codex"]["secondary"]["used_percent"] == 49.0

    # Bad args exit 2; --state-dir writes to chosen directory; unwritable data dir exits 0
    bad = subprocess.run(
        [sys.executable, "-m", "ringleader", "usage", "capture", "codex", "--bogus"],
        input="",
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=10,
    )
    assert bad.returncode == 2
    alt = tmp_path / "alt-state"
    custom = subprocess.run(
        [sys.executable, "-m", "ringleader", "usage", "capture", "codex", "--state-dir", str(alt)],
        input=payload,
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=10,
    )
    assert (custom.returncode, custom.stdout, custom.stderr) == (0, "", "")
    assert (alt / "codex-limits.json").is_file()
    readonly_file = tmp_path / "not-a-dir"
    readonly_file.write_text("", encoding="utf-8")
    unwritable = subprocess.run(
        [sys.executable, "-m", "ringleader", "usage", "capture", "codex"],
        input=payload,
        text=True,
        capture_output=True,
        check=False,
        env={**env, "XDG_DATA_HOME": str(readonly_file)},
        timeout=10,
    )
    assert (unwritable.returncode, unwritable.stdout, unwritable.stderr) == (0, "", "")


def test_symlinked_sessions_dir_still_captures(tmp_path):
    sid = "f1f1f1f1-f1f1-f1f1-f1f1-f1f1f1f1f1f1"
    real_sessions = tmp_path / "real-sessions"
    real_sessions.mkdir()
    home = _default_codex_home(tmp_path)
    home.mkdir(parents=True, exist_ok=True)
    (home / "sessions").symlink_to(real_sessions)
    rollout = _standard_rollout(home, sid, weekly=41.0)
    assert codex_capture.capture_from_hook_payload(_hook_payload(sid, rollout), now=NOW.timestamp())


def test_backward_scan_crosses_chunk_boundary_with_large_line(tmp_path):
    home = _default_codex_home(tmp_path)
    big_sid = "f2f2f2f2-f2f2-f2f2-f2f2-f2f2f2f2f2f2"
    big = _write_rollout(
        home,
        big_sid,
        [
            _token_event(
                NOW - timedelta(seconds=20),
                primary={
                    "used_percent": 33.0,
                    "window_minutes": 300,
                    "resets_at": int(RESET_5H.timestamp()),
                },
            ),
            {
                "timestamp": NOW.isoformat(),
                "type": "response_item",
                "payload": {"text": "y" * (300 * 1024)},
            },
        ],
    )
    snap = codex_capture.snapshot_from_rollout(big, NOW.timestamp())
    assert snap is not None and snap["limits"]["codex"]["primary"]["used_percent"] == 33.0


def test_fractional_future_captured_at_is_rejected():
    path = codex_limits.default_capture_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": NOW.timestamp() + 60.9,
                "plan_type": "pro",
                "limits": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(codex_limits.CaptureError):
        codex_limits.read_capture_report(path, NOW)


def test_invalid_percent_and_duration_are_both_reported():
    path = codex_limits.default_capture_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": int((NOW - timedelta(seconds=10)).timestamp()),
                "plan_type": "pro",
                "limits": {
                    "codex": {
                        "primary": {
                            "used_percent": -1,
                            "window_minutes": "bad",
                            "resets_at": int(RESET_5H.timestamp()),
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    _, _, _, issues = codex_limits.read_capture_report(path, NOW)
    assert "invalid percentage" in issues[0]
    assert "invalid duration" in issues[0]


def test_default_context_derives_codex_home_from_env_home(tmp_path):
    ctx = accounts.default_context({"HOME": str(tmp_path / "custom-home")})
    assert ctx.default_codex_home == tmp_path / "custom-home" / ".codex"


def test_compressed_zst_equal_timestamp_keeps_later_line(tmp_path):
    import zstandard

    home = _default_codex_home(tmp_path)
    zsid = "f3f3f3f3-f3f3-f3f3-f3f3-f3f3f3f3f3f3"
    at = NOW - timedelta(seconds=15)
    plain_z = _write_rollout(
        home,
        zsid,
        [
            _token_event(
                at,
                primary={
                    "used_percent": 10.0,
                    "window_minutes": 300,
                    "resets_at": int(RESET_5H.timestamp()),
                },
            ),
            _token_event(
                at,
                primary={
                    "used_percent": 25.0,
                    "window_minutes": 300,
                    "resets_at": int(RESET_5H.timestamp()),
                },
            ),
        ],
    )
    zfile = plain_z.with_name(plain_z.name + ".zst")
    zfile.write_bytes(zstandard.ZstdCompressor().compress(plain_z.read_bytes()))
    plain_z.unlink()
    zsnap = codex_capture.snapshot_from_rollout(zfile, NOW.timestamp())
    assert zsnap is not None and zsnap["limits"]["codex"]["primary"]["used_percent"] == 25.0


def test_agent_auth_without_auth_json_keeps_capture_as_stale(tmp_path, capsys):
    home = _default_codex_home(tmp_path)
    sid = "f5f5f5f5-f5f5-f5f5-f5f5-f5f5f5f5f5f5"
    rollout = _standard_rollout(home, sid, five_hour=25.0)
    assert codex_capture.capture_from_hook_payload(_hook_payload(sid, rollout), now=NOW.timestamp())
    save_config(Config(usage_codex_auth="agent"))
    account_id = detected_id("codex", str(home))
    code = main(["usage", "subscription", "--json", f"--account={account_id}"])
    assert code == 0
    [sub_result] = json.loads(capsys.readouterr().out)["results"]
    assert sub_result["status"] == "not_configured"
    assert sub_result["diagnostic"]["code"] == "not_signed_in"
    assert sub_result["data"]["windows"][0]["used_percent"] == 25.0
    assert sub_result["stale"] is True


def test_oversized_hook_payload_is_rejected_without_creating_state_dir():
    huge_payload = " " * (codex_capture._MAX_PAYLOAD_BYTES + 1)
    assert not codex_capture.capture_from_hook_payload(huge_payload, now=NOW.timestamp())
    assert not codex_limits.default_capture_path().parent.exists()


def test_sweep_still_archives_when_capture_raises(tmp_path, capsys, monkeypatch):
    def boom(_raw):
        raise RuntimeError("capture failed")

    monkeypatch.setattr(codex_capture, "capture_from_hook_payload", boom)
    swept_id = "f4f4f4f4-f4f4-f4f4-f4f4-f4f4f4f4f4f4"
    reg = tmp_path / "boom-reg.json"
    transcript = tmp_path / "t.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")
    reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [
                    {
                        "sessionId": swept_id,
                        "file": str(transcript),
                        "project": str(tmp_path),
                        "source": "claude-code",
                        "decision": "harvested",
                        "finishOnExit": True,
                    }
                ],
                "archived": [],
                "deleted": [],
            }
        ),
        encoding="utf-8",
    )
    _run_hook(capsys, monkeypatch, json.dumps({"session_id": swept_id}), registry=reg)
    assert not transcript.exists()


def test_compressed_zst_rollout_and_partial_or_invalid_captures(tmp_path, capsys):
    import zstandard

    sid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    home = _default_codex_home(tmp_path)
    plain = _standard_rollout(home, sid, weekly=33.0, five_hour=9.0)
    compressed = plain.with_name(plain.name + ".zst")
    compressed.write_bytes(zstandard.ZstdCompressor().compress(plain.read_bytes()))
    plain.unlink()

    assert codex_capture.capture_from_hook_payload(
        _hook_payload(sid, compressed), now=NOW.timestamp()
    )
    _, plan, windows = codex_limits.read_capture(codex_limits.default_capture_path(), NOW)
    assert plan == "pro"
    assert [(w.key, w.used_percent) for w in windows] == [
        ("codex:primary", 9.0),
        ("codex:secondary", 33.0),
    ]

    # Invalid window field keeps sibling window and reports capture_partial
    path = codex_limits.default_capture_path()
    broken = json.loads(path.read_text(encoding="utf-8"))
    broken["limits"]["codex"]["primary"]["used_percent"] = -5
    path.write_text(json.dumps(broken), encoding="utf-8")
    [partial] = _limits_json(capsys)["results"]
    assert (partial["status"], partial["diagnostic"]["code"]) == ("ok", "capture_partial")
    assert [w["used_percent"] for w in partial["data"]["windows"]] == [None, 33.0]

    # Symlink capture is rejected without being followed
    target = tmp_path / "target.json"
    target.write_text(json.dumps(broken), encoding="utf-8")
    path.unlink()
    path.symlink_to(target)
    [invalid] = _limits_json(capsys)["results"]
    assert (invalid["status"], invalid["diagnostic"]["code"]) == ("error", "capture_invalid")


def test_concurrent_captures_keep_the_newer_snapshot(tmp_path):
    older_id = "12121212-1212-1212-1212-121212121212"
    newer_id = "34343434-3434-3434-3434-343434343434"
    home = tmp_path / "home"
    data = tmp_path / "data"
    config = tmp_path / "config"
    state = tmp_path / "state"
    older = _standard_rollout(home / ".codex", older_id, at=NOW - timedelta(minutes=2), weekly=18.0)
    newer = _standard_rollout(
        home / ".codex", newer_id, at=NOW - timedelta(seconds=10), weekly=74.0
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_DATA_HOME": str(data),
        "XDG_CONFIG_HOME": str(config),
        "XDG_STATE_HOME": str(state),
    }
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "ringleader", "usage", "capture", "codex"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for _ in range(2)
    ]
    for proc, sid, path in zip(procs, (older_id, newer_id), (older, newer), strict=True):
        assert proc.stdin is not None
        proc.stdin.write(_hook_payload(sid, path))
        proc.stdin.close()
    for proc in procs:
        out, err = proc.communicate(timeout=15)
        assert (proc.returncode, out, err) == (0, "", "")
    saved = json.loads((data / "ringleader" / "codex-limits.json").read_text(encoding="utf-8"))
    assert saved["limits"]["codex"]["secondary"]["used_percent"] == 74.0


def test_null_rate_limits_and_future_file_recovery(tmp_path):
    sid = "56565656-5656-5656-5656-565656565656"
    at = NOW - timedelta(seconds=45)
    rollout = _write_rollout(
        _default_codex_home(tmp_path),
        sid,
        [
            _token_event(
                at,
                plan_type="plus",
                primary={
                    "used_percent": 15.0,
                    "window_minutes": 300,
                    "resets_at": int(RESET_5H.timestamp()),
                },
            ),
            {
                "timestamp": (at + timedelta(seconds=5)).isoformat(),
                "type": "event_msg",
                "payload": {"type": "token_count", "rate_limits": None},
            },
        ],
    )
    capture_path = codex_limits.default_capture_path()
    capture_path.parent.mkdir(parents=True, exist_ok=True)
    capture_path.write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": int((NOW + timedelta(hours=2)).timestamp()),
                "plan_type": "bad",
                "limits": {},
            }
        ),
        encoding="utf-8",
    )
    assert codex_capture.capture_from_hook_payload(_hook_payload(sid, rollout), now=NOW.timestamp())
    saved = json.loads(capture_path.read_text(encoding="utf-8"))
    assert saved["plan_type"] == "plus"
    assert saved["limits"]["codex"]["primary"]["used_percent"] == 15.0
