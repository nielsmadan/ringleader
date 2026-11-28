import io
import json
import sys
from datetime import UTC, datetime

from ringleader.cli import main
from ringleader.paths import state_dir
from ringleader.usage import account_cli, accounts, secret_store
from tests.test_contract_golden import _check

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)


def _json(capsys, monkeypatch, *argv, stdin=b""):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    assert main(["usage", *argv]) == 0
    return json.loads(capsys.readouterr().out)


def _stable_ids(doc, ids):
    text = json.dumps(doc)
    for index, real in enumerate(ids, 1):
        text = text.replace(real, f"account-{index}")
    return json.loads(text)


def test_account_documents_match_the_committed_goldens(monkeypatch, tmp_path, capsys):
    world = tmp_path / "world"
    world.mkdir()
    (world / ".gui-world").write_text("")
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(world / "secrets.json"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fixture")
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text("{}")
    monkeypatch.setattr(account_cli, "_now", lambda: NOW)
    tokens = iter(("0a1b2c3d4e5f6071", "8293a4b5c6d7e8f9"))
    monkeypatch.setattr(accounts.secrets, "token_hex", lambda n: next(tokens))

    added = _json(
        capsys,
        monkeypatch,
        "account",
        "add",
        "--json",
        "--provider=droid",
        "--label=Work",
        stdin=b'{"api_key":"fk-fixture"}',
    )
    _json(capsys, monkeypatch, "account", "add", "--json", "--provider=codex", "--label=Second")
    listing = _json(capsys, monkeypatch, "account", "list", "--json")
    ids = [account["id"] for account in listing["accounts"]]
    roots = [str(tmp_path), str(tmp_path.resolve())]
    _check("contract-usage-account.json", _stable_ids(added, ids), roots)
    _check("contract-usage-accounts.json", _stable_ids(listing, ids), roots)


def test_report_documents_match_the_committed_goldens(monkeypatch, tmp_path, capsys):
    from datetime import timedelta

    from ringleader.commands import usage as usage_cmd
    from ringleader.usage import remote_cache, remote_http
    from ringleader.usage.remote_types import HttpReply
    from tests.test_rl_usage import _rec
    from tests.test_usage_account_reports import ACTIVITY_BODY, CREDITS_BODY, KEY_BODY

    world = tmp_path / "world"
    world.mkdir()
    (world / ".gui-world").write_text("")
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(world / "secrets.json"))
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)
    monkeypatch.setattr(account_cli, "_now", lambda: NOW)
    records = [
        _rec(project="alpha", ts="2026-11-27T10:00:00Z", model="claude-sonnet-5-5"),
        _rec(project="beta", ts="2026-11-28T09:00:00Z", model="claude-haiku-5-5", inp=7),
        _rec(source="codex", project="alpha", ts="2026-11-28T08:00:00Z", model="gpt-6"),
    ]
    monkeypatch.setattr(usage_cmd, "collect", lambda sources, dirs=None, **_: list(records))
    captured = NOW - timedelta(seconds=30)
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int(captured.timestamp()),
                "rate_limits": {
                    "five_hour": {"used_percentage": 42, "resets_at": int(NOW.timestamp()) + 3600},
                    "seven_day": {"used_percentage": 10, "resets_at": int(NOW.timestamp()) - 60},
                },
            }
        )
    )
    bodies = {
        "https://openrouter.ai/api/v1/key": KEY_BODY,
        "https://openrouter.ai/api/v1/credits": CREDITS_BODY,
        "https://openrouter.ai/api/v1/activity": ACTIVITY_BODY,
    }
    monkeypatch.setattr(
        remote_http,
        "get",
        lambda url, headers, *, deadline: HttpReply(200, {}, json.dumps(bodies[url]).encode()),
    )
    monkeypatch.setattr(accounts.secrets, "token_hex", lambda n: "0a1b2c3d4e5f6071")
    _json(
        capsys,
        monkeypatch,
        "account",
        "add",
        "--json",
        "--provider=openrouter",
        "--label=Team",
        stdin=b'{"api_key":"sk-or-fixture","management_key":"sk-or-mgmt-fixture"}',
    )
    listing = _json(capsys, monkeypatch, "account", "list", "--json")["accounts"]
    ids = [account["id"] for account in listing]
    claude, team = ids
    local = _json(
        capsys, monkeypatch, "local", "--json", "--since=2026-11-27", "--by=project", "--breakdown"
    )
    subscription = _json(capsys, monkeypatch, "subscription", "--json", f"--account={claude}")
    token = _json(capsys, monkeypatch, "token", "--json", f"--account={team}", "--refresh")
    roots = [str(tmp_path), str(tmp_path.resolve())]
    _check("contract-usage-local.json", local, roots)
    _check("contract-usage-subscription.json", _stable_ids(subscription, ids), roots)
    _check("contract-usage-token.json", _stable_ids(token, ids), roots)
