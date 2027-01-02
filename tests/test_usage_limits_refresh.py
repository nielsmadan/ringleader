import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ringleader.cli import main
from ringleader.config import Config, save_config
from ringleader.paths import state_dir
from ringleader.usage import (
    account_refresh,
    account_reports,
    accounts,
    remote_cache,
    remote_http,
    secret_store,
)
from ringleader.usage.accounts import detected_id
from ringleader.usage.provider_environment import REPORT_CREDENTIALS
from ringleader.usage.remote_cache import CacheKey, RemoteCache
from ringleader.usage.remote_types import (
    AccountRef,
    HttpReply,
    ProviderResult,
    QuotaWindow,
    SubscriptionData,
)

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
RESET = NOW + timedelta(days=3)
CODEX_A = "c0de000000000001"
CODEX_B = "c0de000000000002"
DROID_ID = "d401d00000000003"
OPENCODE_ID = "0c0de00000000004"
ANTIGRAVITY_ID = detected_id("antigravity", "statusline")


@pytest.fixture(autouse=True)
def _isolated_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = tmp_path / "world"
    world.mkdir()
    (world / ".gui-world").write_text("", encoding="utf-8")
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(world / "secrets.json"))
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)
    for var in REPORT_CREDENTIALS:
        monkeypatch.delenv(var, raising=False)


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["usage", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def _add_account(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    account_id: str,
    provider: str,
    label: str,
    secrets: dict[str, str] | None = None,
) -> None:
    monkeypatch.setattr(accounts.secrets, "token_hex", lambda _: account_id)
    stdin = io.BytesIO(json.dumps(secrets).encode() if secrets else b"")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stdin))
    code, out, _ = _run(
        capsys, "account", "add", "--json", f"--provider={provider}", f"--label={label}"
    )
    assert (code, json.loads(out)["status"]) == (0, "ok")


def _sign_in_codex(account_id: str) -> Path:
    home = state_dir() / "usage" / "codex-homes" / account_id
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text('{"tokens":{"access_token":"fake"}}', encoding="utf-8")
    return home


def _write_claude_capture(age: timedelta = timedelta(minutes=20)) -> None:
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - age).timestamp()),
                "rate_limits": {
                    "seven_day": {"used_percentage": 55, "resets_at": int(RESET.timestamp())}
                },
            }
        ),
        encoding="utf-8",
    )


def _write_antigravity_capture(
    age: timedelta = timedelta(minutes=2), fraction: float = 0.6
) -> None:
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "antigravity-limits.json").write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": int((NOW - age).timestamp()),
                "quota": {
                    "gemini-weekly": {
                        "remaining_fraction": fraction,
                        "reset_time": RESET.isoformat(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def _make_antigravity_home(home: Path) -> Path:
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
    return home


def _save_snapshot(
    provider: str,
    account_id: str,
    fingerprint_value: str,
    *,
    percent: float,
    age: timedelta,
    clock_now: datetime = NOW,
) -> str:
    fetched = clock_now - age
    window = QuotaWindow("weekly", "Weekly", percent, 10080, RESET.isoformat())
    result = ProviderResult(
        provider,  # type: ignore[arg-type]
        "subscription",
        None,
        "ok",
        fetched.isoformat(),
        False,
        False,
        SubscriptionData("pro", None, (window,)),
        None,
    )
    key = CacheKey(provider, "subscription", fingerprint_value, account=account_id)  # type: ignore[arg-type]
    RemoteCache(version=2, clock=lambda: clock_now).save(key, result, now=fetched)
    return fetched.isoformat()


def _write_fake_codex(
    bin_dir: Path,
    *,
    mode: str = "ok",
    pid_file: Path | None = None,
    env_file: Path | None = None,
    log_file: Path | None = None,
    used_percent: int = 33,
) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "codex"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, signal, sys, time\n"
        "signal.alarm(30)\n"
        f"mode = {mode!r}\n"
        f"pid_file = {str(pid_file) if pid_file else None!r}\n"
        f"env_file = {str(env_file) if env_file else None!r}\n"
        f"log_file = {str(log_file) if log_file else None!r}\n"
        "if log_file:\n"
        "    with open(log_file, 'a', encoding='utf-8') as f:\n"
        "        f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    if env_file:\n"
        "        with open(env_file, 'w', encoding='utf-8') as f:\n"
        "            json.dump(dict(os.environ), f)\n"
        "    print('codex-cli 0.175.0')\n"
        "    sys.exit(0)\n"
        "if pid_file:\n"
        "    with open(pid_file, 'w', encoding='utf-8') as f:\n"
        "        f.write(str(os.getpid()))\n"
        "if mode == 'hang':\n"
        "    time.sleep(25)\n"
        "    sys.exit(0)\n"
        "if mode == 'hang_ignore_term':\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    time.sleep(25)\n"
        "    sys.exit(0)\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'id': msg['id'], 'result': {}}), flush=True)\n"
        "    elif method == 'account/rateLimits/read':\n"
        "        res = {\n"
        "            'accountId': 'acct-codex-fake',\n"
        "            'rateLimits': {\n"
        "                'limitId': 'codex',\n"
        "                'limitName': 'Codex',\n"
        "                'planType': 'pro',\n"
        "                'primary': {\n"
        f"                    'usedPercent': {used_percent},\n"
        "                    'windowDurationMins': 300,\n"
        f"                    'resetsAt': {int(RESET.timestamp())},\n"
        "                },\n"
        "            },\n"
        "        }\n"
        "        print(json.dumps({'id': msg['id'], 'result': res}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _write_fake_agy(
    bin_dir: Path,
    *,
    mode: str = "ok",
    pid_file: Path | None = None,
    env_file: Path | None = None,
    log_file: Path | None = None,
    remaining_fraction: float = 0.75,
) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "agy"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, signal, sys, time\n"
        "signal.alarm(30)\n"
        f"mode = {mode!r}\n"
        f"pid_file = {str(pid_file) if pid_file else None!r}\n"
        f"env_file = {str(env_file) if env_file else None!r}\n"
        f"log_file = {str(log_file) if log_file else None!r}\n"
        "if log_file:\n"
        "    with open(log_file, 'a', encoding='utf-8') as f:\n"
        "        f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if env_file:\n"
        "    with open(env_file, 'w', encoding='utf-8') as f:\n"
        "        json.dump(dict(os.environ), f)\n"
        "if pid_file:\n"
        "    with open(pid_file, 'w', encoding='utf-8') as f:\n"
        "        f.write(str(os.getpid()))\n"
        "if mode == 'hang':\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    time.sleep(25)\n"
        "    sys.exit(0)\n"
        "payload = {\n"
        "    'status': 'SUCCESS',\n"
        "    'command': {\n"
        "        'name': 'usage',\n"
        "        'data': {\n"
        "            'groups': [{\n"
        "                'buckets': [{\n"
        "                    'id': 'gemini-weekly',\n"
        f"                    'remaining_fraction': {remaining_fraction},\n"
        f"                    'reset_time': {RESET.isoformat()!r},\n"
        "                    'window': 'weekly',\n"
        "                }]\n"
        "            }]\n"
        "        },\n"
        "    },\n"
        "}\n"
        "print(json.dumps(payload))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _factory_body(used_percent: float = 25.0) -> bytes:
    return json.dumps(
        {
            "limits": {
                "standard": {
                    "fiveHour": {"usedPercent": used_percent, "secondsRemaining": 3600},
                    "weekly": {"usedPercent": 40.0, "secondsRemaining": 86400},
                    "monthly": {"usedPercent": 10.0, "secondsRemaining": 604800},
                }
            }
        }
    ).encode()


def _opencode_body(percent: float = 18.0) -> bytes:
    return json.dumps(
        {
            "usage": {
                "rolling": {"percent": percent, "resetsAt": RESET.isoformat()},
                "weekly": {"percent": 22.0, "resetsAt": RESET.isoformat()},
            }
        }
    ).encode()


def _assert_dead(pid_file: Path) -> None:
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_flag_validation_and_plain_limits_unchanged(capsys: pytest.CaptureFixture[str]) -> None:
    for bad_args in (
        ("limits", "--older-than", "9m"),
        ("limits", "--timeout", "30s"),
        ("limits", "--strict"),
        ("limits", "--strict", "--json"),
        ("limits", "--refresh", "--older-than", "9"),
        ("limits", "--refresh", "--older-than", "-5m"),
        ("limits", "--refresh", "--older-than", "abc"),
        ("limits", "--refresh", "--timeout", "0s"),
        ("limits", "--refresh", "--timeout", "60"),
    ):
        with pytest.raises(SystemExit) as exc:
            _run(capsys, *bad_args)
        assert exc.value.code == 2

    code, out, _ = _run(capsys, "limits", "--json")
    assert code == 0
    doc = json.loads(out)
    assert set(doc) == {"version", "kind", "diagnostic", "results"}
    assert (doc["version"], doc["kind"]) == (1, "usage_limits")


def test_fresh_account_never_touches_keychain_or_provider(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Droid Fresh",
        secrets={"api_key": "fk-fresh-key"},
    )
    _add_account(capsys, monkeypatch, account_id=CODEX_A, provider="codex", label="Codex Fresh")
    _sign_in_codex(CODEX_A)

    # Saved 5 minutes ago: stale relative to usage.cache_seconds (60s), fresh relative to 9m!
    droid_fp = accounts.secret_fingerprint(DROID_ID, "api_key", "fk-fresh-key")
    droid_fetched = _save_snapshot(
        "droid", DROID_ID, droid_fp, percent=15.0, age=timedelta(minutes=5)
    )
    codex_fetched = _save_snapshot(
        "codex", CODEX_A, "a" * 64, percent=20.0, age=timedelta(minutes=5)
    )

    bin_dir = tmp_path / "bin"
    codex_log = tmp_path / "codex.log"
    _write_fake_codex(bin_dir, log_file=codex_log)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    keychain_calls = 0
    http_calls = 0

    def exploding_store() -> secret_store.SecretStore:
        nonlocal keychain_calls
        keychain_calls += 1
        raise AssertionError("keychain must not be opened for fresh accounts")

    def exploding_transport(url: str, headers: object, *, deadline: float) -> HttpReply:
        nonlocal http_calls
        http_calls += 1
        raise AssertionError("provider must not be contacted for fresh accounts")

    doc = account_refresh.refresh_limits(
        clock=lambda: NOW,
        older_than=9 * 60,
        transport=exploding_transport,
        store=exploding_store,
    )
    assert not doc.has_failures
    assert keychain_calls == 0
    assert http_calls == 0
    assert not codex_log.exists()

    parsed = json.loads(doc.to_json())
    assert [(e["account"]["id"], e["outcome"], e["code"]) for e in parsed["refresh"]] == [
        (CODEX_A, "fresh", None),
        (DROID_ID, "fresh", None),
    ]
    # stale flag still reflects usage.cache_seconds (60s), not --older-than (9m)
    assert [(r["account"]["id"], r["fetched_at"], r["stale"]) for r in parsed["results"]] == [
        (CODEX_A, codex_fetched, True),
        (DROID_ID, droid_fetched, True),
    ]


def test_refresh_without_older_than_fetches_even_recent_accounts(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Droid",
        secrets={"api_key": "fk-key"},
    )
    droid_fp = accounts.secret_fingerprint(DROID_ID, "api_key", "fk-key")
    _save_snapshot("droid", DROID_ID, droid_fp, percent=10.0, age=timedelta(seconds=10))

    calls = 0

    def fake_get(url: str, headers: object, *, deadline: float, cancel: object = None) -> HttpReply:
        nonlocal calls
        calls += 1
        return HttpReply(200, {}, _factory_body(used_percent=77.0))

    monkeypatch.setattr(remote_http, "get", fake_get)
    code, out, _ = _run(capsys, "limits", "--refresh", "--json")
    assert code == 0
    assert calls == 1
    doc = json.loads(out)
    assert doc["refresh"][0]["outcome"] == "refreshed"
    assert doc["results"][0]["data"]["windows"][0]["used_percent"] == 77.0


def test_antigravity_uses_newer_of_capture_and_fetch_for_due_decision(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent"))
    bin_dir = tmp_path / "bin"
    agy_log = tmp_path / "agy.log"
    _write_fake_agy(bin_dir, log_file=agy_log, remaining_fraction=0.25)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    # Old fetch (20m), fresh capture (2m) -> fresh, agy not called
    agy_fp = remote_cache.fingerprint("antigravity", os.path.abspath(str(Path.home())))
    _save_snapshot("antigravity", ANTIGRAVITY_ID, agy_fp, percent=50.0, age=timedelta(minutes=20))
    _write_antigravity_capture(age=timedelta(minutes=2), fraction=0.6)

    code, out, _ = _run(capsys, "limits", "--refresh", "--older-than", "9m", "--json")
    assert code == 0
    assert not agy_log.exists()
    assert json.loads(out)["refresh"][0]["outcome"] == "fresh"

    # Both capture (20m) and fetch (20m) old -> due, agy IS called
    _write_antigravity_capture(age=timedelta(minutes=20), fraction=0.6)
    code, out, _ = _run(capsys, "limits", "--refresh", "--older-than", "9m", "--json")
    assert code == 0
    assert agy_log.exists()
    doc = json.loads(out)
    assert doc["refresh"][0]["outcome"] == "refreshed"
    assert doc["results"][0]["data"]["windows"][0]["used_percent"] == 75.0


def test_not_fetchable_and_hidden_accounts_exit_zero(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_claude_capture()
    _make_antigravity_home(Path.home())
    _write_antigravity_capture(age=timedelta(minutes=20), fraction=0.5)
    # Added codex without auth.json -> not_signed_in
    _add_account(capsys, monkeypatch, account_id=CODEX_A, provider="codex", label="Unsigned")
    # Saved environment account whose env var is now unset -> missing_key, keeps old figure
    env_id = detected_id("opencode-go", "environment")
    old_env_time = _save_snapshot(
        "opencode-go",
        env_id,
        accounts.environment_fingerprint("OPENCODE_API_KEY", "oc-old"),
        percent=42.0,
        age=timedelta(minutes=30),
    )
    # Hidden account (remove detected antigravity? no, keep antigravity visible and add+hide claude)
    claude_id = detected_id("claude", str(accounts.default_context().claude_profile))

    code, out, _ = _run(capsys, "limits", "--refresh", "--older-than", "9m", "--json")
    assert code == 0
    doc = json.loads(out)
    outcomes = {e["account"]["id"]: (e["outcome"], e["code"]) for e in doc["refresh"]}
    assert outcomes == {
        claude_id: ("not_fetchable", "capture_only"),
        CODEX_A: ("not_fetchable", "not_signed_in"),
        ANTIGRAVITY_ID: ("not_fetchable", "opt_in_required"),
        env_id: ("not_fetchable", "missing_key"),
    }
    env_result = next(r for r in doc["results"] if r["account"]["id"] == env_id)
    assert (env_result["status"], env_result["fetched_at"]) == ("ok", old_env_time)

    # Text mode uses the exact same exit code (0)
    code_text, _, _ = _run(capsys, "limits", "--refresh", "--older-than", "9m")
    assert code_text == 0

    # Hiding Antigravity leaves it out completely
    _run(capsys, "account", "remove", ANTIGRAVITY_ID)
    code, out, _ = _run(capsys, "limits", "--refresh", "--json")
    assert code == 0
    assert ANTIGRAVITY_ID not in [e["account"]["id"] for e in json.loads(out)["refresh"]]


@pytest.mark.parametrize(
    ("code", "strict_failure"),
    [
        ("capture_only", False),
        ("opt_in_required", False),
        ("not_configured", True),
        ("not_signed_in", True),
        ("missing_key", True),
        ("some_new_code", True),
    ],
)
def test_strict_failures_by_not_fetchable_code(code: str, strict_failure: bool) -> None:
    ref = AccountRef(CODEX_A, "Codex", "codex", "added")
    entries = (
        account_refresh.RefreshEntry(ref, "refreshed"),
        account_refresh.RefreshEntry(ref, "fresh"),
        account_refresh.RefreshEntry(ref, "not_fetchable", code),
    )
    doc = account_refresh.RefreshLimitsDocument((), entries)
    assert (doc.has_failures, doc.has_strict_failures) == (False, strict_failure)


def test_strict_keeps_failed_entry() -> None:
    ref = AccountRef(CODEX_A, "Codex", "codex", "added")
    entries = (account_refresh.RefreshEntry(ref, "failed", "timeout"),)
    assert account_refresh.RefreshLimitsDocument((), entries).has_strict_failures


def test_strict_keeps_top_level_diagnostic() -> None:
    doc = account_refresh.RefreshLimitsDocument((), (), account_reports.INVALID_CONFIG)
    assert doc.has_strict_failures


@pytest.mark.parametrize("output", [(), ("--json",)], ids=["text", "json"])
@pytest.mark.parametrize("missing", ["not_configured", "not_signed_in", "missing_key"])
def test_strict_exits_one_for_unfetchable_account_with_same_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    output: tuple[str, ...],
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs"))
    _write_claude_capture()
    if missing == "missing_key":
        _save_snapshot(
            "opencode-go",
            detected_id("opencode-go", "environment"),
            accounts.environment_fingerprint("OPENCODE_API_KEY", "oc-old"),
            percent=42.0,
            age=timedelta(minutes=30),
        )
    else:
        _add_account(capsys, monkeypatch, account_id=CODEX_A, provider="codex", label="Codex")
    if missing == "not_configured":
        _sign_in_codex(CODEX_A)
    argv = ("limits", "--refresh", *output)
    plain = _run(capsys, *argv)
    strict = _run(capsys, *argv, "--strict")
    assert (plain[0], strict[0]) == (0, 1)
    assert strict[1:] == plain[1:]


def test_strict_exits_zero_when_fresh_figure_covers_a_missing_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_claude_capture()
    _make_antigravity_home(Path.home())
    _save_snapshot(
        "opencode-go",
        detected_id("opencode-go", "environment"),
        accounts.environment_fingerprint("OPENCODE_API_KEY", "oc-old"),
        percent=42.0,
        age=timedelta(minutes=5),
    )
    code, out, _ = _run(capsys, "limits", "--refresh", "--strict", "--older-than", "9m", "--json")
    assert code == 0
    assert sorted((e["outcome"], e["code"] or "") for e in json.loads(out)["refresh"]) == [
        ("fresh", ""),
        ("not_fetchable", "capture_only"),
        ("not_fetchable", "opt_in_required"),
    ]


def test_hanging_and_failing_beside_good_reaps_children_and_preserves_stale(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_account(capsys, monkeypatch, account_id=CODEX_A, provider="codex", label="Hanging Codex")
    _sign_in_codex(CODEX_A)
    old_codex_time = _save_snapshot(
        "codex", CODEX_A, "b" * 64, percent=11.0, age=timedelta(minutes=30)
    )

    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Good Droid",
        secrets={"api_key": "fk-good"},
    )
    _add_account(
        capsys,
        monkeypatch,
        account_id=OPENCODE_ID,
        provider="opencode-go",
        label="Failing OpenCode",
        secrets={"api_key": "oc-bad"},
    )
    oc_fp = accounts.secret_fingerprint(OPENCODE_ID, "api_key", "oc-bad")
    old_oc_time = _save_snapshot(
        "opencode-go", OPENCODE_ID, oc_fp, percent=61.0, age=timedelta(minutes=30)
    )

    bin_dir = tmp_path / "bin"
    codex_pid = tmp_path / "codex.pid"
    _write_fake_codex(bin_dir, mode="hang_ignore_term", pid_file=codex_pid)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def fake_get(url: str, headers: object, *, deadline: float, cancel: object = None) -> HttpReply:
        if "factory.ai" in url:
            return HttpReply(200, {}, _factory_body(used_percent=19.0))
        return HttpReply(500, {}, b"boom")

    monkeypatch.setattr(remote_http, "get", fake_get)

    start = time.monotonic()
    code, out, _ = _run(capsys, "limits", "--refresh", "--timeout", "1s", "--json")
    elapsed = time.monotonic() - start
    assert code == 1
    assert elapsed < 10.0

    doc = json.loads(out)
    by_refresh = {e["account"]["id"]: e for e in doc["refresh"]}
    assert by_refresh[DROID_ID]["outcome"] == "refreshed"
    assert (by_refresh[OPENCODE_ID]["outcome"], by_refresh[OPENCODE_ID]["code"]) == (
        "failed",
        "http_error",
    )
    assert (by_refresh[CODEX_A]["outcome"], by_refresh[CODEX_A]["code"]) == (
        "failed",
        "codex_timeout",
    )
    assert by_refresh[CODEX_A]["message"]

    # Hanging child process was ended and reaped
    _assert_dead(codex_pid)

    # Good result was saved; failing & timed-out accounts kept their original figures & times
    by_result = {r["account"]["id"]: r for r in doc["results"]}
    assert by_result[DROID_ID]["status"] == "ok"
    assert by_result[DROID_ID]["data"]["windows"][0]["used_percent"] == 19.0
    assert by_result[CODEX_A]["fetched_at"] == old_codex_time
    assert by_result[CODEX_A]["data"]["windows"][0]["used_percent"] == 11.0
    assert by_result[OPENCODE_ID]["fetched_at"] == old_oc_time
    assert by_result[OPENCODE_ID]["data"]["windows"][0]["used_percent"] == 61.0

    # Subsequent offline limits sees the newly saved Droid figure and the untouched Codex figure
    code_offline, out_offline, _ = _run(capsys, "limits", "--json")
    assert code_offline == 0
    offline_by_id = {r["account"]["id"]: r for r in json.loads(out_offline)["results"]}
    assert offline_by_id[DROID_ID]["data"]["windows"][0]["used_percent"] == 19.0
    assert offline_by_id[CODEX_A]["fetched_at"] == old_codex_time

    # Text mode returns the same exit code 1 when an account fails
    code_text, _, _ = _run(capsys, "limits", "--refresh", "--timeout", "1s")
    assert code_text == 1


def test_backoff_is_honored_without_contacting_provider(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Rate Limited",
        secrets={"api_key": "fk-rl"},
    )
    droid_fp = accounts.secret_fingerprint(DROID_ID, "api_key", "fk-rl")
    old_time = _save_snapshot("droid", DROID_ID, droid_fp, percent=30.0, age=timedelta(minutes=20))

    calls = 0

    def rate_limit_get(
        url: str, headers: object, *, deadline: float, cancel: object = None
    ) -> HttpReply:
        nonlocal calls
        calls += 1
        return HttpReply(429, {"Retry-After": "120"}, b"{}")

    monkeypatch.setattr(remote_http, "get", rate_limit_get)
    code1, out1, _ = _run(capsys, "limits", "--refresh", "--json")
    assert code1 == 1
    assert calls == 1
    entry1 = json.loads(out1)["refresh"][0]
    assert (entry1["outcome"], entry1["code"]) == ("failed", "rate_limited")
    assert entry1["retry_at"] is not None

    # Second call within retry_at must honor backoff without calling provider or keychain
    doc2 = account_refresh.refresh_limits(
        clock=lambda: NOW + timedelta(seconds=30),
        transport=lambda url, headers, *, deadline: (_ for _ in ()).throw(
            AssertionError("must not call provider during backoff")
        ),
        store=lambda: (_ for _ in ()).throw(
            AssertionError("must not open keychain during backoff")
        ),
    )
    assert doc2.has_failures
    parsed2 = json.loads(doc2.to_json())
    assert (parsed2["refresh"][0]["outcome"], parsed2["refresh"][0]["code"]) == (
        "failed",
        "backoff",
    )
    assert parsed2["refresh"][0]["retry_at"] == entry1["retry_at"]
    assert parsed2["results"][0]["fetched_at"] == old_time


def test_keys_and_environment_stay_isolated_per_provider(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent", usage_codex_auth="agent"))

    _add_account(capsys, monkeypatch, account_id=CODEX_A, provider="codex", label="Codex Iso")
    _sign_in_codex(CODEX_A)
    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Droid Iso",
        secrets={"api_key": "fk-secret-droid-only"},
    )
    _add_account(
        capsys,
        monkeypatch,
        account_id=OPENCODE_ID,
        provider="opencode-go",
        label="OpenCode Iso",
        secrets={"api_key": "oc-secret-opencode-only"},
    )

    monkeypatch.setenv("FACTORY_API_KEY", "fk-env-secret")
    monkeypatch.setenv("OPENCODE_API_KEY", "oc-env-secret")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "vck-env-secret")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-env-secret")
    monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY", "orm-env-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-env-secret")

    bin_dir = tmp_path / "bin"
    codex_env_file = tmp_path / "codex-env.json"
    agy_env_file = tmp_path / "agy-env.json"
    _write_fake_codex(bin_dir, env_file=codex_env_file)
    _write_fake_agy(bin_dir, env_file=agy_env_file)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    seen_http: list[tuple[str, str]] = []
    http_lock = threading.Lock()

    def recording_get(
        url: str, headers: dict[str, str], *, deadline: float, cancel: object = None
    ) -> HttpReply:
        with http_lock:
            seen_http.append((url, headers.get("Authorization", "")))
        if "factory.ai" in url:
            return HttpReply(200, {}, _factory_body())
        if "vercel.sh" in url:
            return HttpReply(200, {}, b'{"token_pass": null}')
        return HttpReply(200, {}, _opencode_body())

    monkeypatch.setattr(remote_http, "get", recording_get)

    code, out, _ = _run(capsys, "limits", "--refresh", "--json")
    assert code == 0
    doc = json.loads(out)
    assert all(e["outcome"] == "refreshed" for e in doc["refresh"])

    for env_path in (codex_env_file, agy_env_file):
        recorded = json.loads(env_path.read_text(encoding="utf-8"))
        for var in REPORT_CREDENTIALS:
            assert var not in recorded
        serialized = json.dumps(recorded)
        for secret in (
            "fk-secret-droid-only",
            "oc-secret-opencode-only",
            "fk-env-secret",
            "oc-env-secret",
            "vck-env-secret",
            "or-env-secret",
            "orm-env-secret",
            "claude-env-secret",
        ):
            assert secret not in serialized

    factory_auths = {auth for url, auth in seen_http if "factory.ai" in url}
    opencode_auths = {auth for url, auth in seen_http if "opencode.ai" in url}
    assert factory_auths == {"Bearer fk-secret-droid-only", "Bearer fk-env-secret"}
    assert opencode_auths == {"Bearer oc-secret-opencode-only", "Bearer oc-env-secret"}
    assert ("https://ai-gateway.vercel.sh/v1/credits", "Bearer vck-env-secret") in seen_http


def test_parallel_refresh_saves_all_accounts_and_respects_profile_lock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_antigravity_home(Path.home())
    save_config(Config(usage_antigravity_auth="agent"))

    _add_account(capsys, monkeypatch, account_id=CODEX_A, provider="codex", label="Codex 1")
    home_a = _sign_in_codex(CODEX_A)
    _add_account(capsys, monkeypatch, account_id=CODEX_B, provider="codex", label="Codex 2")
    _sign_in_codex(CODEX_B)
    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Droid 1",
        secrets={"api_key": "fk-1"},
    )
    _add_account(
        capsys,
        monkeypatch,
        account_id=OPENCODE_ID,
        provider="opencode-go",
        label="OpenCode 1",
        secrets={"api_key": "oc-1"},
    )

    bin_dir = tmp_path / "bin"
    _write_fake_codex(bin_dir, used_percent=44)
    _write_fake_agy(bin_dir, remaining_fraction=0.8)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(
        remote_http,
        "get",
        lambda url, headers, *, deadline, cancel=None: HttpReply(
            200, {}, _factory_body(31.0) if "factory.ai" in url else _opencode_body(27.0)
        ),
    )

    # First: all 5 refresh in parallel and every one is saved to remote-v2.json
    code, out, _ = _run(capsys, "limits", "--refresh", "--json")
    assert code == 0
    doc = json.loads(out)
    assert len(doc["refresh"]) == 5
    assert all(e["outcome"] == "refreshed" for e in doc["refresh"])

    code_off, out_off, _ = _run(capsys, "limits", "--json")
    assert code_off == 0
    offline_results = json.loads(out_off)["results"]
    assert len(offline_results) == 5
    assert all(r["status"] == "ok" for r in offline_results)

    # Second: hold home_lock on Codex 1 -> Codex 1 reports busy, others still refresh
    ctx = accounts.default_context()
    with accounts.home_lock(ctx, str(home_a)):
        code2, out2, _ = _run(capsys, "limits", "--refresh", "--json")
    assert code2 == 1
    by_id = {e["account"]["id"]: e for e in json.loads(out2)["refresh"]}
    assert (by_id[CODEX_A]["outcome"], by_id[CODEX_A]["code"]) == ("failed", "busy")
    assert by_id[CODEX_B]["outcome"] == "refreshed"
    assert by_id[ANTIGRAVITY_ID]["outcome"] == "refreshed"
    assert by_id[DROID_ID]["outcome"] == "refreshed"
    assert by_id[OPENCODE_ID]["outcome"] == "refreshed"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_stops_and_reaps_hanging_codex_and_agy_children(
    tmp_path: Path, sig: signal.Signals
) -> None:
    home = _make_antigravity_home(tmp_path / "home")
    data_home = tmp_path / "data"
    config_home = tmp_path / "config"
    rl_data = data_home / "ringleader"
    rl_data.mkdir(parents=True, exist_ok=True)
    (rl_data / "config.json").write_text(
        json.dumps({"usage_antigravity_auth": "agent", "usage_codex_auth": "agent"}),
        encoding="utf-8",
    )
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "auth.json").write_text('{"tokens":{"access_token":"fake"}}', encoding="utf-8")

    bin_dir = tmp_path / "bin"
    codex_pid_file = tmp_path / "codex.pid"
    agy_pid_file = tmp_path / "agy.pid"
    _write_fake_codex(bin_dir, mode="hang_ignore_term", pid_file=codex_pid_file)
    _write_fake_agy(bin_dir, mode="hang", pid_file=agy_pid_file)

    env = {k: v for k, v in os.environ.items() if k not in REPORT_CREDENTIALS}
    env["HOME"] = str(home)
    env["XDG_DATA_HOME"] = str(data_home)
    env["XDG_CONFIG_HOME"] = str(config_home)
    env["CODEX_HOME"] = str(codex_home)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    # Reset SIGINT to Python's foreground default so the test works even when pytest runs in the background.
    child_entry = (
        "import signal, sys; "
        "signal.signal(signal.SIGINT, signal.default_int_handler); "
        "from ringleader.cli import main; "
        "raise SystemExit(main(sys.argv[1:]))"
    )
    with subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-c",
            child_entry,
            "usage",
            "limits",
            "--refresh",
            "--timeout",
            "20s",
            "--json",
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        try:
            wait_until = time.monotonic() + 10.0
            while not (
                codex_pid_file.exists()
                and codex_pid_file.read_text(encoding="utf-8").strip()
                and agy_pid_file.exists()
                and agy_pid_file.read_text(encoding="utf-8").strip()
            ):
                assert time.monotonic() < wait_until
                assert proc.poll() is None
                time.sleep(0.05)

            os.kill(proc.pid, sig)
            returncode = proc.wait(timeout=10)
            if sig is signal.SIGTERM:
                assert returncode == -signal.SIGTERM
            else:
                assert returncode != 0
            _assert_dead(codex_pid_file)
            _assert_dead(agy_pid_file)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def test_uncooperative_transport_does_not_hold_pool_past_deadline_grace(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Stuck",
        secrets={"api_key": "fk-stuck"},
    )
    release = threading.Event()

    def stuck_transport(url: str, headers: object, *, deadline: float) -> HttpReply:
        release.wait(timeout=10.0)
        return HttpReply(200, {}, _factory_body())

    start = time.monotonic()
    try:
        doc = account_refresh.refresh_limits(
            clock=lambda: NOW,
            timeout=0.15,
            transport=stuck_transport,
        )
        elapsed = time.monotonic() - start
    finally:
        release.set()

    assert doc.has_failures
    assert elapsed < 5.0
    parsed = json.loads(doc.to_json())
    assert (parsed["refresh"][0]["outcome"], parsed["refresh"][0]["code"]) == (
        "failed",
        "refresh_timeout",
    )


def test_keychain_read_obeys_deadline_and_reaps_security_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_security = tmp_path / "security"
    sec_pid_file = tmp_path / "security.pid"
    fake_security.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "signal.alarm(30)\n"
        f"open({str(sec_pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(25)\n",
        encoding="utf-8",
    )
    fake_security.chmod(0o755)
    monkeypatch.setattr(secret_store, "SECURITY", str(fake_security))

    start = time.monotonic()
    with pytest.raises(secret_store.SecretStoreError) as exc:
        secret_store._run_security_bounded(
            ["find-generic-password", "-a", f"{DROID_ID}.api_key", "-s", "ringleader.usage", "-w"],
            b"",
            {},
            time.monotonic() + 3.0,
            None,
        )
    assert exc.value.code == "credential_store_failed"
    assert time.monotonic() - start < 8.0
    _assert_dead(sec_pid_file)


def test_planning_error_isolates_broken_account_and_refreshes_others(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_account(capsys, monkeypatch, account_id=CODEX_A, provider="codex", label="Broken Codex")
    _add_account(
        capsys,
        monkeypatch,
        account_id=DROID_ID,
        provider="droid",
        label="Good Droid",
        secrets={"api_key": "fk-good"},
    )
    original_plan = account_refresh._plan_codex

    def failing_codex_plan(*args: object, **kwargs: object) -> object:
        raise PermissionError("unreadable profile")

    monkeypatch.setattr(account_refresh, "_plan_codex", failing_codex_plan)
    monkeypatch.setattr(
        remote_http,
        "get",
        lambda url, headers, *, deadline, cancel=None: HttpReply(
            200, {}, _factory_body(used_percent=21.0)
        ),
    )
    try:
        code, out, _ = _run(capsys, "limits", "--refresh", "--json")
    finally:
        monkeypatch.setattr(account_refresh, "_plan_codex", original_plan)

    assert code == 1
    doc = json.loads(out)
    by_refresh = {e["account"]["id"]: e for e in doc["refresh"]}
    assert (by_refresh[CODEX_A]["outcome"], by_refresh[CODEX_A]["code"]) == (
        "failed",
        "report_failed",
    )
    assert by_refresh[CODEX_A]["account"]["label"] == CODEX_A
    assert by_refresh[DROID_ID]["outcome"] == "refreshed"
