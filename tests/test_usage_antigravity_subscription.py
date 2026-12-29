import json
import os
import shlex
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from ringleader.cli import main
from ringleader.config import Config, save_config
from ringleader.paths import state_dir
from ringleader.usage import accounts, antigravity_subscription
from ringleader.usage.provider_environment import REPORT_CREDENTIALS
from ringleader.usage.remote_cache import CacheKey, RemoteCache
from ringleader.usage.remote_types import (
    ProviderResult,
    QuotaWindow,
    SubscriptionData,
    fingerprint,
)

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
RESET_WEEKLY = "2030-01-07T10:00:00+00:00"
RESET_5H = "2030-01-01T12:00:00+00:00"

_FAKE_AGY = """\
import json
import os
import signal
import sys
import time
from pathlib import Path

mode_file = Path(os.environ["FAKE_AGY_MODE_FILE"])
mode = mode_file.read_text().strip() if mode_file.exists() else "ok"
log_file = os.environ.get("FAKE_AGY_LOG")
if log_file:
    with open(log_file, "a") as fh:
        fh.write(json.dumps({"home": os.environ.get("HOME"), "argv": sys.argv[1:]}) + "\\n")

if os.environ.get("FAKE_AGY_CHECK_ENV") == "1":
    assert sys.stdin.read() == ""
    for var in json.loads(os.environ["FAKE_AGY_FORBIDDEN_VARS"]):
        assert var not in os.environ, f"leaked {var}"

if mode == "sleep":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    pid_file = Path(os.environ["FAKE_AGY_PID_FILE"])
    tmp_file = pid_file.with_name(f"{pid_file.name}.tmp")
    tmp_file.write_text(str(os.getpid()))
    os.replace(tmp_file, pid_file)
    time.sleep(60)
elif mode == "not_signed_in":
    sys.stderr.write(
        "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in.\\n"
    )
    raise SystemExit(1)
elif mode == "old_version":
    sys.stderr.write("error: unknown command 'usage'\\n")
    raise SystemExit(2)
elif mode == "broken_json":
    sys.stdout.write("{not-valid-json")
    raise SystemExit(0)
elif mode == "untrusted":
    print(json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "description": "SECRET_PROVIDER_DESCRIPTION",
                "groups": [
                    {
                        "name": "Group",
                        "description": "SECRET_GROUP_DESCRIPTION",
                        "buckets": [
                            {"id": "bad-neg", "remaining_fraction": -0.1, "reset_time": "bad"},
                            {"id": "bad-high", "remaining_fraction": 1.2},
                            {"id": "bad-bool", "remaining_fraction": True},
                            {"id": "disabled-bucket", "remaining_fraction": 0.2, "reset_time": "2030-01-07T10:00:00Z", "disabled": True},
                            {"id": "custom-extra", "window": "12h", "remaining_fraction": 0.75},
                        ],
                    }
                ],
            },
        },
    }))
    sys.stderr.write("SECRET_STDERR_LINE\\n")
    raise SystemExit(0)
else:
    home = os.environ.get("HOME", "")
    frac = 0.25 if home.endswith("work-home") else 0.62
    print(json.dumps({
        "conversation_id": "",
        "status": "SUCCESS",
        "response": "<text table>",
        "duration_seconds": 0,
        "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "description": "SECRET_PROVIDER_DESCRIPTION",
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "SECRET_GROUP_DESCRIPTION",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "description": "SECRET_BUCKET_DESCRIPTION",
                                "window": "weekly",
                                "remaining_fraction": frac,
                                "reset_time": "2030-01-07T10:00:00Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.9,
                                "reset_time": "2030-01-01T12:00:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                        ],
                    },
                ],
            },
        },
    }))
"""


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    script = bin_dir / "agy"
    script.write_text(f"#!{sys.executable}\n{_FAKE_AGY}", encoding="utf-8")
    script.chmod(0o755)
    mode_file = tmp_path / "agy-mode.txt"
    mode_file.write_text("ok", encoding="utf-8")
    log_file = tmp_path / "agy-calls.jsonl"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_AGY_MODE_FILE", str(mode_file))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log_file))
    monkeypatch.setenv("FAKE_AGY_PID_FILE", str(tmp_path / "agy.pid"))
    return type("FakeAgy", (), {"mode": mode_file, "log": log_file, "pid": tmp_path / "agy.pid"})


def _write_capture(age: timedelta = timedelta(seconds=30), fraction: float = 0.5) -> Path:
    path = state_dir() / "antigravity-limits.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    captured_at = int((datetime.now(UTC) - age).timestamp())
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": captured_at,
                "quota": {
                    "gemini-weekly": {"remaining_fraction": fraction, "reset_time": RESET_WEEKLY}
                },
            }
        )
    )
    return path


def _make_antigravity_home(path: Path) -> Path:
    (path / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
    return path


def _assert_process_gone(pid: int, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() >= deadline:
            pytest.fail(f"process {pid} still alive after {timeout}s")
        time.sleep(0.02)


def _monotonic_after_file(ready_file: Path, *, startup_guard: float = 15.0):
    real_monotonic = time.monotonic
    fallback_start = real_monotonic()
    started_at: list[float] = []

    def clock() -> float:
        now = real_monotonic()
        if not started_at and (ready_file.exists() or now - fallback_start >= startup_guard):
            started_at.append(now)
        return now - started_at[0] if started_at else 0.0

    return SimpleNamespace(monotonic=clock)


def test_subscription_source_antigravity_text_and_json(fake_agy, capsys, monkeypatch):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent"))
    for var in REPORT_CREDENTIALS:
        monkeypatch.setenv(var, f"secret-{var}")
    monkeypatch.setenv("FAKE_AGY_CHECK_ENV", "1")
    monkeypatch.setenv("FAKE_AGY_FORBIDDEN_VARS", json.dumps(sorted(REPORT_CREDENTIALS)))

    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert (doc["version"], doc["kind"]) == (1, "subscription")
    (result,) = doc["results"]
    assert (result["provider"], result["status"], result["cached"]) == ("antigravity", "ok", False)
    assert [
        (w["key"], w["label"], w["used_percent"], w["resets_at"]) for w in result["data"]["windows"]
    ] == [
        ("gemini-weekly", "Gemini weekly", 38.0, RESET_WEEKLY),
        ("gemini-5h", "Gemini 5-hour", 10.0, RESET_5H),
        ("3p-weekly", "Third-party weekly", 0.0, None),
        ("3p-5h", "Third-party 5-hour", 0.0, None),
    ]

    assert main(["usage", "subscription", "--source", "antigravity", "--refresh"]) == 0
    text = capsys.readouterr().out
    assert "Antigravity subscription" in text
    assert f"Gemini weekly (10,080 min)   38% used   resets {RESET_WEEKLY}" in text
    assert "Third-party weekly (10,080 min)   0% used   reset unknown" in text


def test_subscription_source_antigravity_opt_in_required(fake_agy, capsys):
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 1
    (result,) = json.loads(capsys.readouterr().out)["results"]
    assert (result["status"], result["diagnostic"]["code"]) == ("not_configured", "not_configured")
    assert "usage.antigravity_auth agent" in result["diagnostic"]["message"]
    assert not fake_agy.log.exists()


def test_plain_subscription_does_not_run_agy_without_opt_in(fake_agy, capsys):
    main(["usage", "subscription", "--json"])
    results = json.loads(capsys.readouterr().out)["results"]
    assert [r["provider"] for r in results] == ["claude", "codex"]
    assert not fake_agy.log.exists()


def test_not_signed_in_old_version_broken_json_and_untrusted(fake_agy, capsys):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent", usage_cache_seconds=0))

    fake_agy.mode.write_text("not_signed_in")
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 1
    (res,) = json.loads(capsys.readouterr().out)["results"]
    assert (res["status"], res["diagnostic"]["code"]) == ("error", "not_signed_in")

    fake_agy.mode.write_text("old_version")
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 1
    (res,) = json.loads(capsys.readouterr().out)["results"]
    assert (res["status"], res["diagnostic"]["code"]) == ("error", "unsupported_version")
    assert "1.6.2" in res["diagnostic"]["message"]

    fake_agy.mode.write_text("broken_json")
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 1
    (res,) = json.loads(capsys.readouterr().out)["results"]
    assert (res["status"], res["diagnostic"]["code"]) == ("error", "antigravity_protocol")

    fake_agy.mode.write_text("untrusted")
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 0
    raw = capsys.readouterr().out
    assert "SECRET_PROVIDER_DESCRIPTION" not in raw
    assert "SECRET_GROUP_DESCRIPTION" not in raw
    assert "SECRET_STDERR_LINE" not in raw
    (res,) = json.loads(raw)["results"]
    assert [(w["key"], w["used_percent"], w["resets_at"]) for w in res["data"]["windows"]] == [
        ("bad-neg", None, None),
        ("bad-high", None, None),
        ("bad-bool", None, None),
        ("disabled-bucket", None, None),
        ("custom-extra", 25.0, None),
    ]


def test_timeout_kills_child_and_leaves_no_process(fake_agy, monkeypatch, capsys):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent"))
    monkeypatch.setattr(antigravity_subscription, "time", _monotonic_after_file(fake_agy.pid))
    monkeypatch.setattr(antigravity_subscription, "AGY_SECONDS", 0.25)
    fake_agy.mode.write_text("sleep")

    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 1
    (res,) = json.loads(capsys.readouterr().out)["results"]
    assert (res["status"], res["diagnostic"]["code"]) == ("error", "antigravity_timeout")
    pid = int(fake_agy.pid.read_text())
    _assert_process_gone(pid)


def test_limits_and_cached_stay_offline_and_pick_newer_figure(fake_agy, capsys):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent"))
    account_id = accounts.detected_id("antigravity", "statusline")

    # Fetch on demand -> saved for rl usage limits
    assert main(["usage", "subscription", "--source", "antigravity", "--refresh", "--json"]) == 0
    capsys.readouterr()
    calls_after_fetch = len(fake_agy.log.read_text().splitlines())

    # Older capture (5 min old) -> fetched figure (just now) is newer and wins
    _write_capture(age=timedelta(minutes=5), fraction=0.1)
    assert main(["usage", "limits", "--json"]) == 0
    (lim,) = json.loads(capsys.readouterr().out)["results"]
    assert lim["account"]["id"] == account_id
    assert lim["data"]["windows"][0] == {
        "key": "gemini-weekly",
        "label": "Gemini weekly",
        "used_percent": 38.0,
        "duration_minutes": 10080,
        "resets_at": RESET_WEEKLY,
    }
    assert lim["stale"] is False

    # Newer capture (written with +1s) -> capture wins; old capture (>10 min) is stale
    path = state_dir() / "antigravity-limits.json"
    future_ish = int((datetime.now(UTC) + timedelta(seconds=2)).timestamp())
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": future_ish,
                "quota": {"gemini-weekly": {"remaining_fraction": 0.1, "reset_time": RESET_WEEKLY}},
            }
        )
    )
    assert main(["usage", "subscription", f"--account={account_id}", "--cached", "--json"]) == 0
    (cached_res,) = json.loads(capsys.readouterr().out)["results"]
    assert cached_res["data"]["windows"][0]["used_percent"] == 90.0
    # Offline: no additional agy calls
    assert len(fake_agy.log.read_text().splitlines()) == calls_after_fetch


def test_failed_fetch_keeps_newer_capture_and_good_figure(fake_agy, capsys):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent", usage_cache_seconds=0))
    account_id = accounts.detected_id("antigravity", "statusline")

    # Initial successful fetch (38% used)
    assert main(["usage", "subscription", f"--account={account_id}", "--refresh", "--json"]) == 0
    capsys.readouterr()

    # Failed fetch preserves good figure as stale
    fake_agy.mode.write_text("broken_json")
    assert main(["usage", "subscription", f"--account={account_id}", "--refresh", "--json"]) == 0
    (err_res,) = json.loads(capsys.readouterr().out)["results"]
    assert (err_res["status"], err_res["cached"], err_res["stale"]) == ("error", True, True)
    assert err_res["data"]["windows"][0]["used_percent"] == 38.0

    # Newer capture is not hidden by older saved figure after a failed fetch
    path = state_dir() / "antigravity-limits.json"
    newer = int((datetime.now(UTC) + timedelta(seconds=2)).timestamp())
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": newer,
                "quota": {"gemini-weekly": {"remaining_fraction": 0.2, "reset_time": RESET_WEEKLY}},
            }
        )
    )
    assert main(["usage", "subscription", f"--account={account_id}", "--refresh", "--json"]) == 0
    (err_res2,) = json.loads(capsys.readouterr().out)["results"]
    assert (err_res2["status"], err_res2["cached"], err_res2["stale"]) == ("error", True, True)
    assert err_res2["data"]["windows"][0]["used_percent"] == 80.0


def test_configured_home_only_and_with_default_home(fake_agy, tmp_path, capsys):
    work_home = _make_antigravity_home(tmp_path / "work-home")
    save_config(
        Config(
            usage_antigravity_auth="agent",
            usage_homes={"work": {"antigravity": str(work_home)}},
        )
    )
    work_id = accounts.detected_id("antigravity", f"home:work:{work_home.resolve()}")

    # Default HOME has no Antigravity; configured home works everywhere
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 0
    (res,) = json.loads(capsys.readouterr().out)["results"]
    assert (res["home"], res["data"]["windows"][0]["used_percent"]) == ("work", 75.0)

    assert main(["usage", "limits", "--json"]) == 0
    (lim,) = json.loads(capsys.readouterr().out)["results"]
    assert (lim["account"]["id"], lim["data"]["windows"][0]["used_percent"]) == (work_id, 75.0)

    # Local usage commands do not fail or warn with configured antigravity home
    assert main(["usage", "--json"]) == 0
    capsys.readouterr()
    assert main(["usage", "windows", "--json"]) == 0
    capsys.readouterr()
    assert main(["usage", "--home", "work", "--json"]) == 0
    capsys.readouterr()

    # Now add default home + status-line capture: two logins stay separate and capture stays on default
    _make_antigravity_home(Path.home())
    _write_capture(age=timedelta(seconds=1), fraction=0.1)
    default_id = accounts.detected_id("antigravity", "statusline")
    assert main(["usage", "subscription", f"--account={default_id}", "--refresh", "--json"]) == 0
    capsys.readouterr()
    assert main(["usage", "limits", "--json"]) == 0
    by_id = {r["account"]["id"]: r for r in json.loads(capsys.readouterr().out)["results"]}
    assert by_id[default_id]["data"]["windows"][0]["used_percent"] == 38.0
    assert by_id[work_id]["data"]["windows"][0]["used_percent"] == 75.0


def test_concurrent_v2_cache_save_during_fetch_does_not_fail(fake_agy, monkeypatch, capsys):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent"))
    orig_read_usage = antigravity_subscription.read_usage

    def read_with_concurrent_save(home=None):
        import time

        payload = orig_read_usage(home)
        mid = datetime.now(UTC)
        other_cache = RemoteCache(clock=lambda: mid, version=2)
        other_key = CacheKey("codex", "subscription", fingerprint("other"), account="codex-other")
        other_res = ProviderResult(
            "codex",
            "subscription",
            None,
            "ok",
            mid.isoformat(),
            False,
            False,
            SubscriptionData(None, None, (QuotaWindow("codex:primary", "5h", 10.0, 300, None),)),
            None,
        )
        other_cache.save(other_key, other_res, now=mid)
        time.sleep(0.01)
        return payload

    monkeypatch.setattr(antigravity_subscription, "read_usage", read_with_concurrent_save)
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 0
    (res,) = json.loads(capsys.readouterr().out)["results"]
    assert (res["status"], res["diagnostic"]) == ("ok", None)
    assert main(["usage", "limits", "--json"]) == 0
    (lim,) = json.loads(capsys.readouterr().out)["results"]
    assert lim["data"]["windows"][0]["used_percent"] == 38.0


def test_shell_wrapper_timeout_kills_group_and_stdout_helper_exits_cleanly(
    tmp_path, monkeypatch, capsys
):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent", usage_cache_seconds=0))
    bin_dir = tmp_path / "sh-bin"
    bin_dir.mkdir()
    agy = bin_dir / "agy"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    # 1. Timeout kills both the shell wrapper and its background child
    child_pid_file = tmp_path / "child.pid"
    child_pid_tmp = tmp_path / "child.pid.tmp"
    agy.write_text(
        f"#!/bin/sh\nsleep 60 &\necho $! > {shlex.quote(str(child_pid_tmp))} && "
        f"mv {shlex.quote(str(child_pid_tmp))} {shlex.quote(str(child_pid_file))}\nsleep 60\n",
        encoding="utf-8",
    )
    agy.chmod(0o755)
    monkeypatch.setattr(antigravity_subscription, "time", _monotonic_after_file(child_pid_file))
    monkeypatch.setattr(antigravity_subscription, "AGY_SECONDS", 0.25)
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 1
    (err,) = json.loads(capsys.readouterr().out)["results"]
    assert err["diagnostic"]["code"] == "antigravity_timeout"
    child_pid = int(child_pid_file.read_text().strip())
    _assert_process_gone(child_pid)

    # 2. Direct child exits 0 while a helper holds stdout open: succeeds without timeout and kills helper
    monkeypatch.setattr(antigravity_subscription, "time", time)
    helper_pid_file = tmp_path / "helper.pid"
    helper_pid_tmp = tmp_path / "helper.pid.tmp"
    payload = json.dumps(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "buckets": [
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.8}
                            ]
                        }
                    ]
                },
            },
        }
    )
    agy.write_text(
        "#!/bin/sh\n"
        "(sleep 60) &\n"
        f"echo $! > {shlex.quote(str(helper_pid_tmp))} && "
        f"mv {shlex.quote(str(helper_pid_tmp))} {shlex.quote(str(helper_pid_file))}\n"
        f"printf '%s\\n' '{payload}'\n"
        "exit 0\n",
        encoding="utf-8",
    )
    agy.chmod(0o755)
    monkeypatch.setattr(antigravity_subscription, "AGY_SECONDS", 15.0)
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 0
    (ok_res,) = json.loads(capsys.readouterr().out)["results"]
    assert (ok_res["status"], ok_res["data"]["windows"][0]["used_percent"]) == ("ok", 20.0)
    helper_pid = int(helper_pid_file.read_text().strip())
    _assert_process_gone(helper_pid)


def test_two_homes_sharing_xdg_data_home_do_not_cross_contaminate(
    fake_agy, tmp_path, monkeypatch, capsys
):
    home1 = _make_antigravity_home(tmp_path / "home1")
    home2 = _make_antigravity_home(tmp_path / "home2")
    save_config(Config(usage_antigravity_auth="agent"))
    account_id = accounts.detected_id("antigravity", "statusline")

    monkeypatch.setenv("HOME", str(home1))
    assert main(["usage", "subscription", f"--account={account_id}", "--refresh", "--json"]) == 0
    capsys.readouterr()

    monkeypatch.setenv("HOME", str(home2))
    assert main(["usage", "subscription", f"--account={account_id}", "--cached", "--json"]) == 0
    (res2,) = json.loads(capsys.readouterr().out)["results"]
    assert (res2["status"], res2["diagnostic"]["code"]) == ("uncached", "cache_miss")

    # Status-line capture in XDG_DATA_HOME stays readable
    _write_capture(age=timedelta(seconds=5), fraction=0.25)
    assert main(["usage", "subscription", f"--account={account_id}", "--cached", "--json"]) == 0
    (cap_res,) = json.loads(capsys.readouterr().out)["results"]
    assert (cap_res["status"], cap_res["data"]["windows"][0]["used_percent"]) == ("ok", 75.0)


def test_invalid_and_duplicate_bucket_ids_are_skipped():
    data = antigravity_subscription.parse_usage(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "buckets": [
                                {"id": "bad id!", "remaining_fraction": 0.5},
                                {"id": "", "remaining_fraction": 0.5},
                                {"id": 123, "remaining_fraction": 0.5},
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.6,
                                },
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.1,
                                },
                                {"id": "custom-extra", "remaining_fraction": 0.75},
                            ]
                        }
                    ]
                },
            },
        }
    )
    assert [(w.key, w.used_percent) for w in data.windows] == [
        ("gemini-weekly", 40.0),
        ("custom-extra", 25.0),
    ]


def test_stop_sigkills_grandchild_ignoring_sigterm_when_direct_child_exits(
    tmp_path, monkeypatch, capsys
):
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent", usage_cache_seconds=0))
    bin_dir = tmp_path / "sh-bin"
    bin_dir.mkdir()
    agy = bin_dir / "agy"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    grand_pid_file = tmp_path / "grand.pid"
    grand_script = tmp_path / "grand.py"
    grand_script.write_text(
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pid_file = Path({str(grand_pid_file)!r})\n"
        "tmp_file = pid_file.with_name(f'{pid_file.name}.tmp')\n"
        "tmp_file.write_text(str(os.getpid()))\n"
        "os.replace(tmp_file, pid_file)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    payload = json.dumps(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "buckets": [
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.8}
                            ]
                        }
                    ]
                },
            },
        }
    )
    agy.write_text(
        "#!/bin/sh\n"
        f"{shlex.quote(sys.executable)} {shlex.quote(str(grand_script))} &\n"
        "grand=$!\n"
        f'while [ ! -f {shlex.quote(str(grand_pid_file))} ]; do kill -0 "$grand" 2>/dev/null || exit 1; sleep 0.02; done\n'
        f"printf '%s\\n' '{payload}'\n"
        "exit 0\n",
        encoding="utf-8",
    )
    agy.chmod(0o755)
    assert main(["usage", "subscription", "--source", "antigravity", "--json"]) == 0
    capsys.readouterr()
    grand_pid = int(grand_pid_file.read_text().strip())
    _assert_process_gone(grand_pid)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
@pytest.mark.parametrize("target", ["process", "group"])
def test_signal_to_rl_or_group_terminates_hanging_agy(tmp_path, sig, json_flag, target):
    home = _make_antigravity_home(tmp_path / "home")
    data_home = tmp_path / "data"
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["XDG_DATA_HOME"] = str(data_home)
    rl_cfg = data_home / "ringleader" / "config.json"
    rl_cfg.parent.mkdir(parents=True, exist_ok=True)
    rl_cfg.write_text(json.dumps({"usage_antigravity_auth": "agent"}))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agy_pid_file = tmp_path / "agy.pid"
    agy = bin_dir / "agy"
    agy.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pid_file = Path({str(agy_pid_file)!r})\n"
        "tmp_file = pid_file.with_name(f'{pid_file.name}.tmp')\n"
        "tmp_file.write_text(str(os.getpid()))\n"
        "os.replace(tmp_file, pid_file)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    agy.chmod(0o755)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    with subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-m",
            "ringleader",
            "usage",
            "subscription",
            "--source",
            "antigravity",
            *json_flag,
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        try:
            deadline = time.monotonic() + 15.0
            while not agy_pid_file.exists():
                assert time.monotonic() < deadline
                assert proc.poll() is None
                time.sleep(0.05)
            agy_pid = int(agy_pid_file.read_text().strip())
            if target == "group":
                os.killpg(proc.pid, sig)
            else:
                os.kill(proc.pid, sig)
            returncode = proc.wait(timeout=15)
            assert returncode == -sig
            _assert_process_gone(agy_pid)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


@pytest.mark.parametrize(
    "signals",
    [(signal.SIGINT, signal.SIGINT), (signal.SIGTERM, signal.SIGINT)],
)
def test_double_signal_does_not_interrupt_cleanup(tmp_path, signals):
    home = _make_antigravity_home(tmp_path / "home")
    data_home = tmp_path / "data"
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["XDG_DATA_HOME"] = str(data_home)
    rl_cfg = data_home / "ringleader" / "config.json"
    rl_cfg.parent.mkdir(parents=True, exist_ok=True)
    rl_cfg.write_text(json.dumps({"usage_antigravity_auth": "agent"}))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agy_pid_file = tmp_path / "agy.pid"
    agy = bin_dir / "agy"
    agy.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pid_file = Path({str(agy_pid_file)!r})\n"
        "tmp_file = pid_file.with_name(f'{pid_file.name}.tmp')\n"
        "tmp_file.write_text(str(os.getpid()))\n"
        "os.replace(tmp_file, pid_file)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    agy.chmod(0o755)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    with subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-m",
            "ringleader",
            "usage",
            "subscription",
            "--source",
            "antigravity",
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        try:
            deadline = time.monotonic() + 15.0
            while not agy_pid_file.exists():
                assert time.monotonic() < deadline
                assert proc.poll() is None
                time.sleep(0.05)
            agy_pid = int(agy_pid_file.read_text().strip())
            first, second = signals
            os.kill(proc.pid, first)
            time.sleep(0.02)
            os.kill(proc.pid, second)
            proc.wait(timeout=15)
            _assert_process_gone(agy_pid)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def test_old_signal_handler_that_returns_raises_antigravity_error(fake_agy, monkeypatch):
    import threading

    _make_antigravity_home(Path.home())
    fake_agy.mode.write_text("sleep")
    seen = []
    previous = signal.signal(signal.SIGTERM, lambda s, _f: seen.append(s))

    def send_sigterm():
        deadline = time.monotonic() + 15.0
        while not fake_agy.pid.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    sender = threading.Thread(target=send_sigterm)
    sender.start()
    try:
        with pytest.raises(antigravity_subscription.AntigravityUsageError) as exc_info:
            antigravity_subscription.read_usage()
        assert exc_info.value.diagnostic.code == "antigravity_error"
        assert seen == [signal.SIGTERM]
    finally:
        sender.join(timeout=15)
        signal.signal(signal.SIGTERM, previous)


def test_signal_during_popen_stops_child_and_raises_signal(fake_agy, monkeypatch):
    _make_antigravity_home(Path.home())
    fake_agy.mode.write_text("sleep")
    orig_popen = subprocess.Popen
    spawned = []

    def popen_with_sigterm(*args, **kwargs):
        proc = orig_popen(*args, **kwargs)
        spawned.append(proc.pid)
        os.kill(os.getpid(), signal.SIGTERM)
        return proc

    monkeypatch.setattr(subprocess, "Popen", popen_with_sigterm)
    seen = []
    previous = signal.signal(signal.SIGTERM, lambda s, _f: seen.append(s))
    try:
        with pytest.raises(antigravity_subscription.AntigravityUsageError) as exc_info:
            antigravity_subscription.read_usage()
        assert exc_info.value.diagnostic.code == "antigravity_error"
        assert seen == [signal.SIGTERM]
        assert len(spawned) == 1
        _assert_process_gone(spawned[0])
    finally:
        signal.signal(signal.SIGTERM, previous)
