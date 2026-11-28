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
