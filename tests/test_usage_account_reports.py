import io
import json
import shlex
import shutil
import sys
from datetime import UTC, datetime, timedelta

import pytest
from ringleader.cli import main
from ringleader.config import Config, save_config
from ringleader.paths import state_dir
from ringleader.usage import remote_cache, remote_http, secret_store
from ringleader.usage.remote_types import HttpReply
from tests.test_usage_subscription import CODEX_BODY, fake_codex  # noqa: F401

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
KEY = "sk-or-canary-key-55aa"
MANAGEMENT = "sk-or-canary-mgmt-66bb"
KEY_BODY = {
    "data": {
        "usage": 12.5,
        "usage_daily": 0.5,
        "usage_weekly": 3,
        "usage_monthly": 9,
        "byok_usage": 0,
        "byok_usage_daily": 0,
        "byok_usage_weekly": 0,
        "byok_usage_monthly": 0,
        "limit": 50,
        "limit_remaining": 37.5,
        "limit_reset": "monthly",
        "include_byok_in_limit": False,
    }
}
CREDITS_BODY = {"data": {"total_credits": 20, "total_usage": 7.25}}
ACTIVITY_BODY = {
    "data": [
        {
            "date": "2026-11-27",
            "model": "anthropic/claude-sonnet-5.5",
            "model_permaslug": "anthropic/claude-sonnet-5.5-20261001",
            "provider_name": "Anthropic",
            "endpoint_id": "ep-1",
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
            "requests": 3,
            "usage": 0.42,
            "byok_usage_inference": 0,
        }
    ]
}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = {"value": NOW}
    monkeypatch.setattr(remote_cache, "utc_now", lambda: now["value"])
    return now


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "world"
    root.mkdir()
    (root / ".gui-world").write_text("")
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(root / "secrets.json"))
    return root / "secrets.json"


@pytest.fixture
def http(monkeypatch):
    calls = []
    bodies = {
        "https://openrouter.ai/api/v1/key": KEY_BODY,
        "https://openrouter.ai/api/v1/credits": CREDITS_BODY,
        "https://openrouter.ai/api/v1/activity": ACTIVITY_BODY,
    }
    replies = {}

    def fake(url, headers, *, deadline):
        calls.append((url, headers["Authorization"]))
        if url in replies:
            return replies[url]
        return HttpReply(200, {}, json.dumps(bodies[url]).encode())

    monkeypatch.setattr(remote_http, "get", fake)
    return calls, replies


def _usage(capsys, monkeypatch, *argv, stdin=b""):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    code = main(["usage", *argv])
    out = capsys.readouterr().out
    assert code == 0
    return json.loads(out)


def _add_openrouter(capsys, monkeypatch, secrets):
    return _usage(
        capsys,
        monkeypatch,
        "account",
        "add",
        "--json",
        "--provider=openrouter",
        "--label=Team",
        stdin=json.dumps(secrets).encode(),
    )["account"]


def _capture(age: timedelta, *, five=42, resets=timedelta(hours=2)):
    captured = NOW - age
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int(captured.timestamp()),
                "rate_limits": {
                    "five_hour": {
                        "used_percentage": five,
                        "resets_at": int((captured + resets).timestamp()),
                    },
                    "seven_day": {
                        "used_percentage": 10,
                        "resets_at": int((captured + timedelta(days=3)).timestamp()),
                    },
                },
            }
        )
    )


def _claude_id(capsys, monkeypatch):
    accounts = _usage(capsys, monkeypatch, "account", "list", "--json")["accounts"]
    return next(a["id"] for a in accounts if a["provider"] == "claude")


def test_claude_account_reports_its_capture(capsys, monkeypatch):
    _capture(timedelta(seconds=30))
    account = _claude_id(capsys, monkeypatch)
    doc = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account}", "--refresh")
    assert doc["kind"] == "subscription" and doc["diagnostic"] is None
    assert doc["account"]["id"] == account
    [result] = doc["results"]
    assert result["account"] == doc["account"]
    assert (result["status"], result["cached"], result["stale"]) == ("ok", True, False)
    assert result["fetched_at"] == (NOW - timedelta(seconds=30)).isoformat()
    assert [(w["key"], w["used_percent"]) for w in result["data"]["windows"]] == [
        ("five_hour", 42.0),
        ("seven_day", 10.0),
    ]


def test_old_capture_is_stale_and_keeps_its_elapsed_window(capsys, monkeypatch):
    _capture(timedelta(hours=3))
    account = _claude_id(capsys, monkeypatch)
    [result] = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account}")[
        "results"
    ]
    assert (result["status"], result["stale"]) == ("ok", True)
    five = result["data"]["windows"][0]
    assert datetime.fromisoformat(five["resets_at"]) < NOW


def test_invalid_capture_is_an_error(capsys, monkeypatch):
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text("{not json")
    account = _claude_id(capsys, monkeypatch)
    [result] = _usage(
        capsys, monkeypatch, "subscription", "--json", f"--account={account}", "--cached"
    )["results"]
    assert (result["status"], result["diagnostic"]["code"]) == ("error", "capture_invalid")


def test_unknown_and_wrong_scope_accounts(capsys, monkeypatch, world):
    for argv, code in (
        (["subscription", "--json", "--account=0123456789abcdef"], "unknown_account"),
        (["token", "--json", "--account=Not_An_Id"], "invalid_account_id"),
    ):
        doc = _usage(capsys, monkeypatch, *argv)
        assert (doc["account"], doc["results"], doc["diagnostic"]["code"]) == (None, [], code)
    team = _add_openrouter(capsys, monkeypatch, {"api_key": KEY})
    doc = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={team['id']}")
    assert (doc["account"]["id"], doc["results"], doc["diagnostic"]["code"]) == (
        team["id"],
        [],
        "wrong_scope",
    )


def test_key_account_fetches_caches_and_reads_exact_key(capsys, monkeypatch, world, http, clock):
    calls, _ = http
    team = _add_openrouter(capsys, monkeypatch, {"api_key": KEY})
    fetched = _usage(capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--refresh")
    assert [(r["scope"], r["status"]) for r in fetched["results"]] == [
        ("key", "ok"),
        ("activity", "not_configured"),
        ("credits", "not_configured"),
    ]
    assert fetched["results"][1]["diagnostic"]["code"] == "missing_key"
    assert calls == [("https://openrouter.ai/api/v1/key", f"Bearer {KEY}")]
    assert fetched["results"][0]["data"]["limit_remaining_usd"] == 37.5

    clock["value"] = NOW + timedelta(seconds=5)
    cached = _usage(capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--cached")
    key = cached["results"][0]
    assert (key["status"], key["cached"], key["fetched_at"]) == ("ok", True, NOW.isoformat())
    assert len(calls) == 1

    _usage(
        capsys,
        monkeypatch,
        "account",
        "update",
        "--json",
        "--",
        team["id"],
        stdin=json.dumps({"api_key": KEY + "2", "management_key": MANAGEMENT}).encode(),
    )
    replaced = _usage(capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--cached")
    assert [r["status"] for r in replaced["results"]] == ["uncached", "uncached", "uncached"]
    text = (state_dir() / "usage" / "remote-v2.json").read_text()
    assert KEY not in text and MANAGEMENT not in text


def test_management_reports_and_default_mode_reuses_fresh_snapshots(
    capsys, monkeypatch, world, http, clock
):
    calls, _ = http
    team = _add_openrouter(capsys, monkeypatch, {"management_key": MANAGEMENT})
    first = _usage(
        capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--report=credits"
    )
    assert first["results"][0]["data"]["balance_usd"] == 12.75
    again = _usage(
        capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--report=credits"
    )
    assert again["results"][0]["cached"] is True and len(calls) == 1
    activity = _usage(
        capsys,
        monkeypatch,
        "token",
        "--json",
        f"--account={team['id']}",
        "--report=activity",
        "--days=7",
    )["results"][0]
    assert (activity["data"]["since"], activity["data"]["until"]) == ("2026-11-21", "2026-11-27")
    assert len(activity["data"]["rows"]) == 1


def test_rate_limit_sets_backoff_and_keeps_stale_data(capsys, monkeypatch, world, http, clock):
    calls, replies = http
    team = _add_openrouter(capsys, monkeypatch, {"api_key": KEY})
    _usage(capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--report=key")
    replies["https://openrouter.ai/api/v1/key"] = HttpReply(429, {"Retry-After": "120"}, b"")
    clock["value"] = NOW + timedelta(minutes=5)
    limited = _usage(
        capsys,
        monkeypatch,
        "token",
        "--json",
        f"--account={team['id']}",
        "--report=key",
        "--refresh",
    )["results"][0]
    assert (limited["status"], limited["diagnostic"]["code"]) == ("error", "rate_limited")
    assert limited["diagnostic"]["retry_at"] == (NOW + timedelta(minutes=7)).isoformat()
    assert (limited["stale"], limited["fetched_at"]) == (True, NOW.isoformat())
    paused = _usage(
        capsys,
        monkeypatch,
        "token",
        "--json",
        f"--account={team['id']}",
        "--report=key",
        "--refresh",
    )["results"][0]
    assert paused["diagnostic"]["code"] == "backoff" and len(calls) == 2


def test_environment_account_reports_from_its_variable(capsys, monkeypatch, http):
    calls, _ = http
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    account = _usage(capsys, monkeypatch, "account", "list", "--json")["accounts"][0]
    assert account["credential"] == "environment"
    doc = _usage(
        capsys, monkeypatch, "token", "--json", f"--account={account['id']}", "--report=key"
    )
    assert doc["results"][0]["status"] == "ok"
    assert calls == [("https://openrouter.ai/api/v1/key", f"Bearer {KEY}")]


def test_unreadable_stored_key_is_reported(capsys, monkeypatch, world, http):
    team = _add_openrouter(capsys, monkeypatch, {"api_key": KEY})
    world.write_text("{}")
    [result] = _usage(
        capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--report=key"
    )["results"]
    assert (result["status"], result["diagnostic"]["code"]) == ("error", "credential_unreadable")


def test_remove_purges_the_account_reports(capsys, monkeypatch, world, http):
    team = _add_openrouter(capsys, monkeypatch, {"api_key": KEY})
    _usage(capsys, monkeypatch, "token", "--json", f"--account={team['id']}", "--report=key")
    cache = state_dir() / "usage" / "remote-v2.json"
    assert team["id"] in cache.read_text()
    _usage(capsys, monkeypatch, "account", "remove", "--json", "--", team["id"])
    assert json.loads(cache.read_text())["entries"] == {}


def _codex_account(capsys, monkeypatch, tmp_path, fake_codex):  # noqa: F811
    root = fake_codex()
    homes = root / "codex-homes.txt"
    wrapper = root / "bin" / "codex"
    original = wrapper.read_text().splitlines()[1]
    wrapper.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$CODEX_HOME" >> {shlex.quote(str(homes))}\n{original}\n'
    )
    account = _usage(
        capsys, monkeypatch, "account", "add", "--json", "--provider=codex", "--label=C"
    )["account"]
    return account, homes


def test_codex_account_runs_app_server_in_its_own_home(
    capsys,
    monkeypatch,
    tmp_path,
    world,
    fake_codex,  # noqa: F811
):
    account, homes = _codex_account(capsys, monkeypatch, tmp_path, fake_codex)
    home = state_dir() / "usage" / "codex-homes" / account["id"]
    unsigned = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}")
    assert unsigned["results"][0]["diagnostic"]["code"] == "not_signed_in"
    assert not homes.exists()
    (home / "auth.json").write_text("{}")
    [result] = _usage(
        capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}", "--refresh"
    )["results"]
    assert result["status"] == "ok" and result["data"]["plan"] == "plus"
    assert set(homes.read_text().split()) == {str(home)}
    cached = _usage(
        capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}", "--cached"
    )["results"][0]
    assert (cached["status"], cached["cached"]) == ("ok", True)


def test_codex_account_busy_lock_returns_stale_report(
    capsys,
    monkeypatch,
    tmp_path,
    world,
    fake_codex,  # noqa: F811
):
    from ringleader.usage import accounts

    account, _ = _codex_account(capsys, monkeypatch, tmp_path, fake_codex)
    home = state_dir() / "usage" / "codex-homes" / account["id"]
    (home / "auth.json").write_text("{}")
    _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}")
    with accounts.home_lock(accounts.default_context(), str(home)):
        [busy] = _usage(
            capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}", "--refresh"
        )["results"]
    assert (busy["status"], busy["diagnostic"]["code"], busy["stale"]) == ("error", "busy", True)


def test_codex_account_with_unwritable_lock_dir_reports_list_failed(
    capsys,
    monkeypatch,
    tmp_path,
    world,
    fake_codex,  # noqa: F811
):
    account, homes = _codex_account(capsys, monkeypatch, tmp_path, fake_codex)
    home = state_dir() / "usage" / "codex-homes" / account["id"]
    (home / "auth.json").write_text("{}")
    locks = state_dir() / "usage" / "locks"
    if locks.exists():
        shutil.rmtree(locks)
    locks.write_text("")
    document = _usage(
        capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}", "--refresh"
    )
    [result] = document["results"]
    assert (result["status"], result["diagnostic"]["code"]) == ("error", "list_failed")
    assert result["account"]["id"] == account["id"]
    assert not homes.exists()


def test_detected_codex_home_keeps_its_opt_in(capsys, monkeypatch, tmp_path, fake_codex):  # noqa: F811
    root = fake_codex()
    home = root / "default-codex"
    home.mkdir()
    (home / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(home))
    account = _usage(capsys, monkeypatch, "account", "list", "--json")["accounts"][0]
    off = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}")
    assert off["results"][0]["diagnostic"]["code"] == "opt_in_required"
    save_config(Config(usage_codex_auth="agent"))
    on = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}")
    assert on["results"][0]["status"] == "ok"


def test_legacy_documents_keep_their_shape(capsys, monkeypatch):
    doc = _usage(capsys, monkeypatch, "token", "--json", "--cached")
    assert set(doc) == {"version", "kind", "results"}
    assert [set(result) for result in doc["results"]] == [
        {
            "provider",
            "scope",
            "identity",
            "status",
            "fetched_at",
            "cached",
            "stale",
            "data",
            "diagnostic",
        }
    ] * 3


def test_text_mode_names_the_account(capsys, monkeypatch):
    _capture(timedelta(seconds=30))
    account = _claude_id(capsys, monkeypatch)
    assert main(["usage", "subscription", f"--account={account}"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"Claude Code  (claude, {account})") and "42% used" in out


def test_account_conflicts_with_source(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["usage", "subscription", "--account=abc", "--source=claude"])
    assert exit_info.value.code == 2


def test_local_json_carries_version_and_kind(capsys):
    assert main(["usage", "local", "--json", "--since=2026-11-01"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert (doc["version"], doc["kind"], doc["since"]) == (1, "usage_local", "2026-11-01")


def test_inbox_lists_every_visible_account_of_the_view(capsys, monkeypatch, world, http):
    from ringleader.usage.remote_render import inbox_reports

    _capture(timedelta(seconds=30))
    team = _add_openrouter(capsys, monkeypatch, {"api_key": KEY})
    monkeypatch.setenv("FACTORY_API_KEY", "fk-env")
    hidden = next(
        a["id"]
        for a in _usage(capsys, monkeypatch, "account", "list", "--json")["accounts"]
        if a["provider"] == "droid"
    )
    _usage(capsys, monkeypatch, "account", "remove", "--json", "--", hidden)
    assert main(["usage", "subscription", "--cached", "--_inbox", "--_accounts"]) == 0
    subscription = inbox_reports(capsys.readouterr().out)
    assert [(r.result.account.label, r.result.status) for r in subscription] == [
        ("Claude Code", "ok")
    ]
    assert main(["usage", "token", "--cached", "--_inbox", "--_accounts"]) == 0
    token = inbox_reports(capsys.readouterr().out)
    assert {r.result.account.id for r in token} == {team["id"]}
    assert [r.result.scope for r in token] == ["key", "activity", "credits"]


def test_inbox_accounts_mode_needs_the_inbox_flag(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["usage", "token", "--cached", "--_accounts"])
    assert exit_info.value.code == 2


def test_environment_key_with_surrounding_space_is_cached_under_one_fingerprint(
    capsys, monkeypatch, http, clock
):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY + "\n")
    account = _usage(capsys, monkeypatch, "account", "list", "--json")["accounts"][0]["id"]
    _usage(capsys, monkeypatch, "token", "--json", f"--account={account}", "--report=key")
    [cached] = _usage(
        capsys, monkeypatch, "token", "--json", f"--account={account}", "--report=key", "--cached"
    )["results"]
    assert (cached["status"], cached["cached"]) == ("ok", True)
