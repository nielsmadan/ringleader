import io
import json
import os
import re
import sys
from pathlib import Path

import pytest
from ringleader.cli import main
from ringleader.paths import state_dir
from ringleader.usage import accounts, secret_store
from ringleader.usage.accounts import AccountError
from ringleader.usage.secret_store import (
    FileStore,
    KeychainStore,
    SecretStoreError,
    SecurityReply,
    open_store,
)

CANARY = "canary-SECRET-7f3a9c"
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "world"
    root.mkdir()
    (root / ".gui-world").write_text("")
    secrets_path = root / "secrets.json"
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(secrets_path))
    return secrets_path


def _stdin(monkeypatch, data: bytes) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))


def _run(capsys, monkeypatch, *argv, stdin=b""):
    _stdin(monkeypatch, stdin)
    code = main(["usage", "account", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _doc(capsys, monkeypatch, *argv, stdin=b""):
    code, out, _ = _run(capsys, monkeypatch, argv[0], "--json", *argv[1:], stdin=stdin)
    assert code == 0
    return json.loads(out)


def _secrets(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def _list_file() -> dict:
    return json.loads((state_dir() / "usage" / "accounts.json").read_text())


def _add_droid(capsys, monkeypatch, label="Work", secret="fk-test-123"):
    return _doc(
        capsys,
        monkeypatch,
        "add",
        "--provider=droid",
        f"--label={label}",
        stdin=json.dumps({"api_key": secret}).encode(),
    )


def test_empty_list_offers_every_addable_provider(capsys, monkeypatch):
    doc = _doc(capsys, monkeypatch, "list")
    assert doc == {
        "version": 1,
        "kind": "usage_accounts",
        "accounts": [],
        "providers": [s.to_json() for s in accounts.SETUPS.values()],
    }
    assert [p["provider"] for p in doc["providers"]] == [
        "codex",
        "droid",
        "opencode-go",
        "openrouter",
    ]


def test_detected_accounts_are_stable_ordinary_entries(capsys, monkeypatch, tmp_path):
    (state_dir()).mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text("{}")
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("FACTORY_API_KEY", "fk-env")
    monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY", "sk-or-env")
    first = _doc(capsys, monkeypatch, "list")["accounts"]
    assert _doc(capsys, monkeypatch, "list")["accounts"] == first
    assert [(a["provider"], a["credential"], a["origin"], a["signed_in"]) for a in first] == [
        ("claude", "claude_profile", "detected", None),
        ("codex", "codex_home", "detected", True),
        ("droid", "environment", "detected", None),
        ("openrouter", "environment", "detected", None),
    ]
    assert all(ID.fullmatch(a["id"]) and a["hidden"] is False for a in first)
    assert first[0]["scope"] == "subscription" and first[3]["scope"] == "token"


def test_add_stores_the_secret_and_lists_the_account(capsys, monkeypatch, world):
    outcome = _add_droid(capsys, monkeypatch)
    account = outcome["account"]
    assert outcome["status"] == "ok" and outcome["code"] == "ok"
    assert re.fullmatch(r"[a-f0-9]{16}", account["id"])
    assert account | {"id": "x", "created_at": "t"} == {
        "id": "x",
        "label": "Work",
        "provider": "droid",
        "origin": "added",
        "scope": "subscription",
        "credential": "token",
        "signed_in": None,
        "hidden": False,
        "created_at": "t",
    }
    assert _secrets(world) == {f"{account['id']}.api_key": "fk-test-123"}
    assert _doc(capsys, monkeypatch, "list")["accounts"] == [account]
    assert "fk-test-123" not in json.dumps(_list_file())


def test_codex_account_gets_its_own_profile_folder(capsys, monkeypatch, world):
    account = _doc(capsys, monkeypatch, "add", "--provider=codex", "--label=Second")["account"]
    home = state_dir() / "usage" / "codex-homes" / account["id"]
    assert home.is_dir() and oct(home.stat().st_mode & 0o777) == "0o700"
    assert account["signed_in"] is False
    (home / "auth.json").write_text("{}")
    assert _doc(capsys, monkeypatch, "list")["accounts"][0]["signed_in"] is True
    assert _secrets(world) == {}


@pytest.mark.parametrize(
    ("argv", "stdin", "code"),
    [
        (["--provider=claude", "--label=x"], b"{}", "unknown_provider"),
        (["--provider=gemini", "--label=x"], b"{}", "unknown_provider"),
        (["--provider=droid", "--label=-x"], b'{"api_key":"fk-1"}', "invalid_label"),
        (["--provider=droid", "--label=" + "a" * 65], b'{"api_key":"fk-1"}', "invalid_label"),
        (["--provider=droid", "--label=a\tb"], b'{"api_key":"fk-1"}', "invalid_label"),
        (["--provider=droid", "--label= a"], b'{"api_key":"fk-1"}', "invalid_label"),
        (["--provider=droid", "--label=x"], b"not json", "invalid_input"),
        (["--provider=droid", "--label=x"], b'["fk-1"]', "invalid_input"),
        (["--provider=droid", "--label=x"], b'{"api_key": 3}', "invalid_input"),
        (["--provider=droid", "--label=x"], b'{"token":"fk-1"}', "invalid_input"),
        (["--provider=droid", "--label=x"], b'{"api_key":"fk 1"}', "invalid_secret"),
        (["--provider=droid", "--label=x"], b'{"api_key":"fk\\"1"}', "invalid_secret"),
        (["--provider=droid", "--label=x"], b"{}", "missing_secret"),
        (["--provider=openrouter", "--label=x"], b'{"api_key":""}', "missing_secret"),
        (["--provider=droid", "--label=x"], b" " * 8193, "input_too_large"),
    ],
)
def test_add_refusals(capsys, monkeypatch, world, argv, stdin, code):
    doc = _doc(capsys, monkeypatch, "add", *argv, stdin=stdin)
    assert (doc["status"], doc["code"], doc["account"]) == ("refused", code, None)
    assert _secrets(world) == {}
    assert _doc(capsys, monkeypatch, "list")["accounts"] == []


def test_duplicate_labels_are_refused_per_provider(capsys, monkeypatch, world):
    _add_droid(capsys, monkeypatch, label="Work")
    assert _add_droid(capsys, monkeypatch, label="work")["code"] == "duplicate_label"
    monkeypatch.setenv("OPENCODE_API_KEY", "oc-env")
    clash = _doc(
        capsys,
        monkeypatch,
        "add",
        "--provider=opencode-go",
        "--label=OpenCode Go (environment)",
        stdin=b'{"api_key":"oc-1"}',
    )
    assert clash["code"] == "duplicate_label"
    other = _doc(
        capsys,
        monkeypatch,
        "add",
        "--provider=opencode-go",
        "--label=Work",
        stdin=b'{"api_key":"oc-1"}',
    )
    assert other["status"] == "ok"


def test_store_outside_a_world_is_refused(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(tmp_path / "secrets.json"))
    doc = _add_droid(capsys, monkeypatch)
    assert doc["code"] == "credential_store_unavailable"
    assert not (tmp_path / "secrets.json").exists()


def test_update_replaces_and_adds_secrets(capsys, monkeypatch, world):
    account = _doc(
        capsys,
        monkeypatch,
        "add",
        "--provider=openrouter",
        "--label=Keys",
        stdin=b'{"api_key":"sk-or-1"}',
    )["account"]
    before = _list_file()["accounts"][0]["fingerprints"]
    doc = _doc(
        capsys,
        monkeypatch,
        "update",
        "--",
        account["id"],
        stdin=b'{"api_key":"sk-or-2","management_key":"sk-or-m"}',
    )
    assert doc["status"] == "ok"
    assert _secrets(world) == {
        f"{account['id']}.api_key": "sk-or-2",
        f"{account['id']}.management_key": "sk-or-m",
    }
    after = _list_file()["accounts"][0]
    assert after["fields"] == ["api_key", "management_key"]
    assert after["fingerprints"]["api_key"] != before["api_key"]


def test_update_refusals(capsys, monkeypatch, world):
    codex = _doc(capsys, monkeypatch, "add", "--provider=codex", "--label=C")["account"]
    monkeypatch.setenv("FACTORY_API_KEY", "fk-env")
    detected = _doc(capsys, monkeypatch, "list")["accounts"][-1]
    for target, code in (
        (codex["id"], "not_updatable"),
        (detected["id"], "not_updatable"),
        ("0123456789abcdef", "unknown_account"),
        ("--json", "invalid_account_id"),
        ("Bad_ID", "invalid_account_id"),
    ):
        doc = _doc(capsys, monkeypatch, "update", "--", target, stdin=b'{"api_key":"fk-1"}')
        assert (doc["status"], doc["code"]) == ("refused", code)


def test_remove_deletes_added_and_hides_detected(capsys, monkeypatch, world):
    droid = _add_droid(capsys, monkeypatch)["account"]
    codex = _doc(capsys, monkeypatch, "add", "--provider=codex", "--label=C")["account"]
    home = state_dir() / "usage" / "codex-homes" / codex["id"]
    monkeypatch.setenv("FACTORY_API_KEY", "fk-env")
    detected = next(
        a for a in _doc(capsys, monkeypatch, "list")["accounts"] if a["origin"] == "detected"
    )
    assert _doc(capsys, monkeypatch, "remove", "--", droid["id"])["status"] == "ok"
    assert _doc(capsys, monkeypatch, "remove", "--", codex["id"])["status"] == "ok"
    hidden = _doc(capsys, monkeypatch, "remove", "--", detected["id"])
    assert hidden["account"]["hidden"] is True
    assert _secrets(world) == {} and not home.exists()
    assert _doc(capsys, monkeypatch, "list")["accounts"] == []
    assert _doc(capsys, monkeypatch, "list", "--all")["accounts"] == [hidden["account"]]
    shown = _doc(capsys, monkeypatch, "unhide", "--", detected["id"])
    assert shown["account"]["hidden"] is False
    assert _doc(capsys, monkeypatch, "list")["accounts"] == [shown["account"]]
    assert _list_file()["intents"] == []


def test_remove_waits_for_no_one_holding_the_profile_lock(capsys, monkeypatch, world):
    codex = _doc(capsys, monkeypatch, "add", "--provider=codex", "--label=C")["account"]
    context = accounts.default_context()
    home = str(context.codex_homes / codex["id"])
    with accounts.home_lock(context, home):
        doc = _doc(capsys, monkeypatch, "remove", "--", codex["id"])
    assert doc["code"] == "busy"
    assert Path(home).is_dir()
    assert _doc(capsys, monkeypatch, "list")["accounts"][0]["id"] == codex["id"]


def test_failed_secret_write_leaves_nothing_behind(capsys, monkeypatch, world):
    def broken(self, account_id, field, secret):
        raise SecretStoreError("credential_store_failed")

    monkeypatch.setattr(FileStore, "put", broken)
    assert _add_droid(capsys, monkeypatch)["code"] == "credential_store_failed"
    assert _list_file() == {"version": 1, "accounts": [], "hidden": [], "intents": []}


def test_failed_list_write_deletes_the_new_secret(capsys, monkeypatch, world):
    real = accounts._write_list
    calls = []

    def flaky(path, raw):
        calls.append(1)
        if len(calls) == 2:
            raise AccountError("list_failed", "The account list could not be saved.")
        real(path, raw)

    monkeypatch.setattr(accounts, "_write_list", flaky)
    assert _add_droid(capsys, monkeypatch)["code"] == "list_failed"
    assert _secrets(world) == {}
    assert _list_file()["accounts"] == [] and _list_file()["intents"] == []


def test_list_reconciles_a_secret_orphaned_by_a_crash(capsys, monkeypatch, world):
    path = state_dir() / "usage" / "accounts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    home = state_dir() / "usage" / "codex-homes" / "feedfacefeedface"
    home.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": [],
                "hidden": [],
                "intents": [
                    {"id": "0123456789abcdef", "fields": ["api_key"], "home": None},
                    {"id": "feedfacefeedface", "fields": [], "home": str(home)},
                ],
            }
        )
    )
    world.write_text(json.dumps({"0123456789abcdef.api_key": "fk-orphan"}))
    assert _doc(capsys, monkeypatch, "list")["accounts"] == []
    assert _secrets(world) == {} and not home.exists()
    assert _list_file()["intents"] == []


def test_canary_secret_never_leaves_the_store(capsys, monkeypatch, world):
    seen = []

    def record(*argv, stdin=b""):
        _, out, err = _run(capsys, monkeypatch, *argv, stdin=stdin)
        seen.extend([out, err])
        _, out, err = _run(capsys, monkeypatch, argv[0], "--json", *argv[1:], stdin=stdin)
        seen.extend([out, err])

    secret = json.dumps({"api_key": CANARY}).encode()
    record("add", "--provider=droid", "--label=Canary", stdin=secret)
    added = next(
        a for a in accounts.list_accounts(accounts.default_context(), None, include_hidden=True)
    )
    record("add", "--provider=droid", "--label=canary", stdin=secret)
    record("add", "--provider=droid", "--label=-bad", stdin=secret)
    record("add", "--provider=claude", "--label=x", stdin=secret)
    record("add", "--provider=droid", "--label=x", stdin=json.dumps({"key": CANARY}).encode())
    record(
        "add",
        "--provider=droid",
        "--label=x",
        stdin=json.dumps({"api_key": CANARY + " x"}).encode(),
    )
    record(
        "add",
        "--provider=droid",
        "--label=x",
        stdin=(json.dumps({"api_key": CANARY}) + "x" * 9000).encode(),
    )
    record("update", "--", "0123456789abcdef", stdin=secret)
    record("update", "--", added.id, stdin=json.dumps({"bogus": CANARY}).encode())

    def broken_put(self, account_id, field, value):
        raise SecretStoreError("credential_store_failed")

    monkeypatch.setattr(FileStore, "put", broken_put)
    record("add", "--provider=droid", "--label=Other", stdin=secret)
    record("update", "--", added.id, stdin=secret)
    monkeypatch.undo()
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(world))

    def broken_write(path, raw):
        raise AccountError("list_failed", "The account list could not be saved.")

    monkeypatch.setattr(accounts, "_write_list", broken_write)
    record("add", "--provider=droid", "--label=Third", stdin=secret)
    record("list")
    record("list", "--all")
    on_disk = [
        p.read_text(errors="replace") for p in state_dir().rglob("*") if p.is_file() and p != world
    ]
    assert seen and all(CANARY not in text for text in [*seen, *on_disk])


def test_keychain_store_passes_secrets_on_stdin_only():
    calls = []
    stored = {}

    def fake(argv, stdin):
        calls.append((argv, stdin))
        if argv == ["-i"]:
            match = re.search(rb'-a "([^"]+)".* -w "([^"]+)"', stdin)
            stored[match.group(1).decode()] = match.group(2).decode()
            return SecurityReply(0, b"")
        item = argv[argv.index("-a") + 1]
        if argv[0] == "find-generic-password":
            return (
                SecurityReply(0, stored[item].encode() + b"\n")
                if item in stored
                else SecurityReply(44, b"")
            )
        stored.pop(item, None)
        return SecurityReply(0, b"")

    store = KeychainStore(fake)
    store.put("0123456789abcdef", "api_key", CANARY)
    assert store.get("0123456789abcdef", "api_key") == CANARY
    store.delete("0123456789abcdef", "api_key")
    store.delete("0123456789abcdef", "api_key")
    assert store.get("0123456789abcdef", "api_key") is None
    assert all(CANARY not in " ".join(argv) for argv, _ in calls)
    assert calls[0][1].startswith(b"add-generic-password -U ")
    assert b"-T" not in calls[0][1] and b" -A" not in calls[0][1]
    assert all("ringleader.usage" in argv or argv == ["-i"] for argv, _ in calls)


def test_keychain_store_reports_unreadable_and_failed_writes():
    store = KeychainStore(lambda argv, stdin: SecurityReply(51, b""))
    with pytest.raises(SecretStoreError) as read:
        store.get("0123456789abcdef", "api_key")
    assert read.value.code == "credential_unreadable"
    with pytest.raises(SecretStoreError) as write:
        store.put("0123456789abcdef", "api_key", CANARY)
    assert CANARY not in str(write.value)


def test_store_selection(tmp_path):
    marked = tmp_path / "w"
    marked.mkdir()
    (marked / ".gui-world").write_text("")
    assert isinstance(open_store({secret_store.FILE_VARIABLE: str(marked / "s.json")}), FileStore)
    for env, platform in (
        ({secret_store.FILE_VARIABLE: str(tmp_path / "s.json")}, "darwin"),
        ({secret_store.FILE_VARIABLE: "relative.json"}, "darwin"),
        ({}, "linux"),
    ):
        with pytest.raises(SecretStoreError) as refused:
            open_store(env, platform=platform)
        assert refused.value.code == "credential_store_unavailable"
    assert isinstance(open_store({}, platform="darwin"), KeychainStore)


def test_sign_in_execs_codex_login_with_its_home(capsys, monkeypatch, world, tmp_path):
    codex = _doc(capsys, monkeypatch, "add", "--provider=codex", "--label=C")["account"]
    fake = tmp_path / "bin" / "codex"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
    launched = {}

    def execve(path, argv, env):
        launched.update(path=path, argv=argv, env=env)
        raise SystemExit(0)

    monkeypatch.setattr(os, "execve", execve)
    with pytest.raises(SystemExit):
        main(["usage", "account", "sign-in", "--", codex["id"]])
    home = str(state_dir() / "usage" / "codex-homes" / codex["id"])
    assert launched["argv"] == [str(fake), "login"]
    assert launched["env"]["CODEX_HOME"] == home
    assert "OPENROUTER_API_KEY" not in launched["env"]


def test_sign_in_refusals(capsys, monkeypatch, world):
    droid = _add_droid(capsys, monkeypatch)["account"]
    code, _, err = _run(capsys, monkeypatch, "sign-in", "--", droid["id"])
    assert code == 1 and "Only Codex profile accounts" in err
    codex = _doc(capsys, monkeypatch, "add", "--provider=codex", "--label=C")["account"]
    monkeypatch.setenv("PATH", "")
    code, _, err = _run(capsys, monkeypatch, "sign-in", "--", codex["id"])
    assert code == 1 and "not installed" in err


def test_text_mode_exit_codes(capsys, monkeypatch, world):
    code, out, _ = _run(
        capsys, monkeypatch, "add", "--provider=droid", "--label=T", stdin=b'{"api_key":"fk-1"}'
    )
    assert code == 0 and out.startswith("added T (")
    code, _, err = _run(
        capsys, monkeypatch, "add", "--provider=droid", "--label=T", stdin=b'{"api_key":"fk-1"}'
    )
    assert code == 1 and "label" in err
    code, out, _ = _run(capsys, monkeypatch, "list")
    assert code == 0 and "droid" in out and "T  (added)" in out


def _openrouter(capsys, monkeypatch, secrets):
    return _doc(
        capsys,
        monkeypatch,
        "add",
        "--provider=openrouter",
        "--label=Keys",
        stdin=json.dumps(secrets).encode(),
    )["account"]


def test_an_interrupted_update_leaves_no_unlisted_key(capsys, monkeypatch, world):
    account = _openrouter(capsys, monkeypatch, {"api_key": "sk-or-1"})
    real_put = FileStore.put

    def interrupted(self, account_id, field, secret):
        real_put(self, account_id, field, secret)
        raise KeyboardInterrupt

    monkeypatch.setattr(FileStore, "put", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _run(
            capsys,
            monkeypatch,
            "update",
            "--json",
            "--",
            account["id"],
            stdin=b'{"management_key":"sk-or-m"}',
        )
    monkeypatch.setattr(FileStore, "put", real_put)
    _doc(capsys, monkeypatch, "list")
    assert _secrets(world) == {f"{account['id']}.api_key": "sk-or-1"}
    assert _list_file()["intents"] == []


def test_a_failed_update_write_deletes_the_new_key(capsys, monkeypatch, world):
    account = _openrouter(capsys, monkeypatch, {"api_key": "sk-or-1"})
    real = accounts._write_list
    calls = []

    def flaky(path, raw):
        calls.append(1)
        if len(calls) == 2:
            raise AccountError("list_failed", "The account list could not be saved.")
        real(path, raw)

    monkeypatch.setattr(accounts, "_write_list", flaky)
    doc = _doc(
        capsys, monkeypatch, "update", "--", account["id"], stdin=b'{"management_key":"sk-or-m"}'
    )
    assert doc["code"] == "list_failed"
    assert f"{account['id']}.management_key" not in _secrets(world)


def test_remove_reports_a_key_it_could_not_delete_and_list_retries(capsys, monkeypatch, world):
    account = _add_droid(capsys, monkeypatch)["account"]
    real_delete = FileStore.delete

    def refused_delete(self, account_id, field):
        raise SecretStoreError("credential_store_failed")

    monkeypatch.setattr(FileStore, "delete", refused_delete)
    doc = _doc(capsys, monkeypatch, "remove", "--", account["id"])
    assert (doc["status"], doc["code"]) == ("refused", "credential_store_failed")
    assert _list_file()["accounts"] == [] and _secrets(world)
    monkeypatch.setattr(FileStore, "delete", real_delete)
    assert _doc(capsys, monkeypatch, "list")["accounts"] == []
    assert _secrets(world) == {} and _list_file()["intents"] == []


def test_a_profile_folder_intent_is_reconciled_without_a_store(capsys, monkeypatch):
    context = accounts.default_context()
    home = context.codex_homes / "feedfacefeedface"
    home.mkdir(parents=True)
    context.store_path.write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": [],
                "hidden": [],
                "intents": [{"id": "feedfacefeedface", "fields": [], "home": str(home)}],
            }
        )
    )
    assert accounts.list_accounts(context, None, include_hidden=True) == []
    assert not home.exists()
