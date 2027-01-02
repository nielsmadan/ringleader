import contextlib
import fcntl
import io
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import termios
import time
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
        "vercel-token-pass",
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


def test_default_context_takes_the_antigravity_home_from_its_variable(tmp_path):
    ctx = accounts.default_context(
        {"HOME": str(tmp_path / "home"), "RINGLEADER_ANTIGRAVITY_HOME": str(tmp_path / "ag")}
    )
    assert ctx.default_antigravity_home == tmp_path / "ag"
    assert ctx.default_codex_home == tmp_path / "home" / ".codex"


@pytest.mark.parametrize("given", [{}, {"RINGLEADER_ANTIGRAVITY_HOME": ""}])
def test_default_context_without_the_variable_takes_the_antigravity_home_from_home(tmp_path, given):
    ctx = accounts.default_context({"HOME": str(tmp_path / "home"), **given})
    assert ctx.default_antigravity_home == tmp_path / "home"


def test_codex_capture_still_counts_for_the_home_codex_folder_with_the_variable_set(tmp_path):
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "codex-limits.json").write_text("{}", encoding="utf-8")
    ctx = accounts.default_context(
        {"HOME": str(tmp_path / "home"), "RINGLEADER_ANTIGRAVITY_HOME": str(tmp_path / "ag")}
    )
    found = accounts.detect(ctx)
    assert [(a.provider, a.signed_in) for a in found] == [("codex", False)]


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


@pytest.fixture(autouse=True)
def _end_fake_codex_after_test(tmp_path):
    # A fake started by a failed or timed-out test is reaped here, not left running.
    yield
    registry = tmp_path / "fake-codex-pids"
    if not registry.exists():
        return
    for text in registry.read_text().split():
        with contextlib.suppress(ProcessLookupError, PermissionError, ValueError):
            os.kill(int(text), signal.SIGKILL)


def _write_fake_codex(tmp_path: Path) -> Path:
    fake = tmp_path / "bin" / "codex"
    fake.parent.mkdir(exist_ok=True)
    registry = tmp_path / "fake-codex-pids"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, json, os, pathlib, signal, sys, time\n"
        "signal.alarm(int(os.environ.get('FAKE_CODEX_MAX_SECONDS') or 60))\n"
        f"with open({str(registry)!r}, 'a', encoding='utf-8') as _registry:\n"
        "    _registry.write(str(os.getpid()) + '\\n')\n"
        "argv = sys.argv[1:]\n"
        "log_path = os.environ.get('FAKE_CODEX_LOG')\n"
        "lock_path = os.environ.get('FAKE_CODEX_LOCK')\n"
        "lock_held = None\n"
        "if lock_path and os.path.exists(lock_path):\n"
        "    fd = os.open(lock_path, os.O_RDONLY)\n"
        "    try:\n"
        "        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "        lock_held = False\n"
        "        fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "    except BlockingIOError:\n"
        "        lock_held = True\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "if log_path:\n"
        "    with open(log_path, 'a', encoding='utf-8') as f:\n"
        "        f.write(json.dumps({\n"
        "            'argv': argv,\n"
        "            'codex_home': os.environ.get('CODEX_HOME'),\n"
        "            'has_openrouter': 'OPENROUTER_API_KEY' in os.environ,\n"
        "            'lock_held': lock_held,\n"
        "        }) + '\\n')\n"
        "if argv == ['--version']:\n"
        "    print('codex-cli 0.170.0')\n"
        "    sys.exit(0)\n"
        "if argv and argv[0] == 'login':\n"
        "    mode = os.environ.get('FAKE_CODEX_LOGIN_MODE', 'ok')\n"
        "    if mode == 'fail':\n"
        "        if '--device-auth' in argv:\n"
        "            print(\"error: unexpected argument '--device-auth' found\", file=sys.stderr)\n"
        "            sys.exit(2)\n"
        "        print('login failed', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    if mode == 'wait':\n"
        "        pid_file = os.environ.get('FAKE_CODEX_PID')\n"
        "        if pid_file:\n"
        "            pathlib.Path(pid_file).write_text(str(os.getpid()))\n"
        "        print('READY', flush=True)\n"
        "        while True:\n"
        "            time.sleep(0.1)\n"
        "    if mode == 'ignore_sigint':\n"
        "        signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "        pid_file = os.environ.get('FAKE_CODEX_PID')\n"
        "        if pid_file:\n"
        "            pathlib.Path(pid_file).write_text(str(os.getpid()))\n"
        "        print('READY', flush=True)\n"
        "        while True:\n"
        "            time.sleep(0.1)\n"
        "    if mode == 'auth_then_wait':\n"
        "        home = pathlib.Path(os.environ['CODEX_HOME'])\n"
        "        home.mkdir(parents=True, exist_ok=True)\n"
        "        (home / 'auth.json').write_text(json.dumps({'tokens': {'access_token': 'tok'}}))\n"
        "        print('READY', flush=True)\n"
        "        while True:\n"
        "            time.sleep(0.1)\n"
        "    home = pathlib.Path(os.environ['CODEX_HOME'])\n"
        "    home.mkdir(parents=True, exist_ok=True)\n"
        "    (home / 'auth.json').write_text(json.dumps({'tokens': {'access_token': 'tok'}}))\n"
        "    print('Logged in' + (' via device auth' if '--device-auth' in argv else ''))\n"
        "    sys.exit(0)\n"
        "if argv and argv[0] == 'app-server':\n"
        "    if os.environ.get('FAKE_CODEX_USAGE_MODE') == 'fail':\n"
        "        print('app-server failed', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    if os.environ.get('FAKE_CODEX_USAGE_MODE') == 'wait':\n"
        "        pid_file = os.environ.get('FAKE_CODEX_APP_PID')\n"
        "        if pid_file:\n"
        "            pathlib.Path(pid_file).write_text(str(os.getpid()))\n"
        "        while True:\n"
        "            time.sleep(0.1)\n"
        "    for line in sys.stdin:\n"
        "        msg = json.loads(line)\n"
        "        mid = msg.get('id')\n"
        "        method = msg.get('method')\n"
        "        if method == 'initialize':\n"
        "            print(json.dumps({'id': mid, 'result': {}}), flush=True)\n"
        "        elif method == 'account/rateLimits/read':\n"
        "            print(json.dumps({\n"
        "                'id': mid,\n"
        "                'result': {\n"
        "                    'rateLimits': {\n"
        "                        'planType': 'plus',\n"
        "                        'primary': {'usedPercent': 12, 'windowDurationMins': 300, 'resetsAt': 1900000000},\n"
        "                    }\n"
        "                },\n"
        "            }), flush=True)\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    fake.chmod(0o755)
    return fake


def _run_pty(
    argv: list[str],
    *,
    env: dict[str, str],
    send_ctrl_c_on: bytes | None = None,
    timeout: float = 10.0,
) -> tuple[int, str]:
    master, slave = pty.openpty()

    def attach_tty() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from ringleader.cli import main; sys.exit(main(sys.argv[1:]))",
            *argv,
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        preexec_fn=attach_tty,  # noqa: PLW1509
        close_fds=True,
    )
    os.close(slave)
    chunks: list[bytes] = []
    sent_sigint = False
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"PTY command timed out: {argv}\nOutput: {b''.join(chunks)!r}")
            ready, _, _ = select.select([master], [], [], min(0.05, remaining))
            if ready:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    data = b""
                if data:
                    chunks.append(data)
                    if send_ctrl_c_on and not sent_sigint and send_ctrl_c_on in b"".join(chunks):
                        os.write(master, b"\x03")
                        sent_sigint = True
                elif proc.poll() is not None:
                    break
            elif proc.poll() is not None:
                while select.select([master], [], [], 0.02)[0]:
                    try:
                        data = os.read(master, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                break
        return proc.wait(), b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        if proc.poll() is None:
            # proc is its own session leader, so the fake codex it spawned shares the group.
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                proc.kill()
            proc.wait()
        os.close(master)


def test_sign_in_runs_codex_login_as_child_with_lock_and_fetches_allowance(
    capsys, monkeypatch, world, tmp_path
):
    codex = _doc(capsys, monkeypatch, "add", "--provider=codex", "--label=C")["account"]
    fake = _write_fake_codex(tmp_path)
    log_path = tmp_path / "codex.log"
    home = str(state_dir() / "usage" / "codex-homes" / codex["id"])
    lock_path = accounts._home_lock_path(accounts.default_context(), home)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log_path))
    monkeypatch.setenv("FAKE_CODEX_LOCK", str(lock_path))
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)

    code, out, err = _run(capsys, monkeypatch, "sign-in", "--", codex["id"])
    assert code == 0, err
    assert "C  (codex," in out
    assert "12% used" in out

    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert entries[0]["argv"] == ["login"]
    assert entries[0]["codex_home"] == home
    assert entries[0]["has_openrouter"] is False
    assert entries[0]["lock_held"] is True

    # Lock must be released after sign-in finishes
    fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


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


def test_codex_add_non_tty_names_sign_in_command(capsys, monkeypatch):
    code, out, err = _run(capsys, monkeypatch, "add", "--provider=codex", "--label=Work")
    assert code == 0, err
    listed = _doc(capsys, monkeypatch, "list")["accounts"]
    assert len(listed) == 1
    account_id = listed[0]["id"]
    assert f"added Work ({account_id})" in out
    assert f"rl usage account sign-in {account_id}" in out


def test_codex_add_pty_missing_codex_refuses_before_creating(tmp_path):
    env = {
        "PATH": "/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
    }
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Work"],
        env=env,
    )
    assert code == 1
    assert "Codex CLI is not installed" in out
    assert not (tmp_path / "xdg" / "ringleader" / "usage" / "accounts.json").exists()


def test_codex_add_pty_one_step_login_and_allowance_and_ssh_flags(tmp_path):
    fake = _write_fake_codex(tmp_path)
    log_path = tmp_path / "codex.log"
    base_env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_LOG": str(log_path),
    }

    # 1. Default (no SSH): plain codex login + allowance printed
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Work"],
        env=base_env,
    )
    assert code == 0, out
    assert "added Work (" in out
    assert "Work  (codex," in out
    assert "12% used" in out
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert entries[0]["argv"] == ["login"]

    # 2. SSH_TTY set -> --device-auth by default
    log_path.unlink()
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Remote"],
        env={**base_env, "SSH_TTY": "/dev/pts/0"},
    )
    assert code == 0, out
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert entries[0]["argv"] == ["login", "--device-auth"]

    # 3. SSH_CONNECTION set + --no-device-auth -> overrides to browser login
    log_path.unlink()
    code, out = _run_pty(
        [
            "usage",
            "account",
            "add",
            "--provider",
            "codex",
            "--label",
            "LocalTunnel",
            "--no-device-auth",
        ],
        env={**base_env, "SSH_CONNECTION": "1.2.3.4 1234 5.6.7.8 22"},
    )
    assert code == 0, out
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert entries[0]["argv"] == ["login"]

    # 4. --json on PTY: creates account only, no login
    log_path.unlink()
    code, out = _run_pty(
        ["usage", "account", "add", "--json", "--provider", "codex", "--label", "JsonOnly"],
        env=base_env,
    )
    assert code == 0, out
    doc = json.loads(out)
    assert doc["status"] == "ok" and doc["account"]["signed_in"] is False
    assert not log_path.exists()


def test_codex_add_pty_failed_login_and_old_codex_error(tmp_path):
    fake = _write_fake_codex(tmp_path)
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_LOGIN_MODE": "fail",
        "SSH_CLIENT": "1.2.3.4 1234 22",
    }
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Work"],
        env=env,
    )
    assert code != 0
    assert "unexpected argument '--device-auth'" in out
    assert "added but is not signed in" in out
    assert "rl usage account sign-in " in out

    # Account persists as not signed in
    accounts_data = json.loads(
        (tmp_path / "xdg" / "ringleader" / "usage" / "accounts.json").read_text()
    )
    assert len(accounts_data["accounts"]) == 1


def test_codex_add_pty_ctrl_c_reaps_child_and_keeps_account(tmp_path):
    fake = _write_fake_codex(tmp_path)
    pid_file = tmp_path / "codex.pid"
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_LOGIN_MODE": "wait",
        "FAKE_CODEX_PID": str(pid_file),
    }
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Work"],
        env=env,
        send_ctrl_c_on=b"READY",
    )
    assert code != 0
    assert "added but is not signed in" in out
    assert "rl usage account sign-in " in out
    child_pid = int(pid_file.read_text())
    # Give OS a moment to reap, then verify child process is gone
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"codex child {child_pid} still alive after Ctrl-C")


def test_codex_add_pty_failed_fetch_keeps_login_and_exits_zero(tmp_path):
    fake = _write_fake_codex(tmp_path)
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_USAGE_MODE": "fail",
    }
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Work"],
        env=env,
    )
    assert code == 0, out
    assert "account and login stand" in out

    # Account is signed in, and sign-in renewal with --device-auth succeeds when usage works
    accounts_data = json.loads(
        (tmp_path / "xdg" / "ringleader" / "usage" / "accounts.json").read_text()
    )
    account_id = accounts_data["accounts"][0]["id"]
    auth_file = Path(accounts_data["accounts"][0]["home"]) / "auth.json"
    assert auth_file.is_file()

    env["FAKE_CODEX_USAGE_MODE"] = "ok"
    code, out = _run_pty(
        ["usage", "account", "sign-in", "--device-auth", account_id],
        env=env,
    )
    assert code == 0, out
    assert "Logged in via device auth" in out
    assert "12% used" in out


def test_codex_add_double_ctrl_c_under_parent_stops_codex_and_frees_lock(tmp_path):
    fake = _write_fake_codex(tmp_path)
    pid_file = tmp_path / "codex.pid"
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_LOGIN_MODE": "ignore_sigint",
        "FAKE_CODEX_PID": str(pid_file),
    }
    # Run with a parent shell-like process that stays alive, puts rl in its own foreground
    # process group on a PTY, and sends two Ctrl-C characters while codex ignores SIGINT.
    driver = tmp_path / "parent.py"
    driver.write_text(
        "import os, pty, select, signal, subprocess, sys, termios, time, fcntl\n"
        "master, slave = pty.openpty()\n"
        "fcntl.ioctl(slave, termios.TIOCSCTTY, 0)\n"
        "proc = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import sys; from ringleader.cli import main; sys.exit(main(sys.argv[1:]))',\n"
        "     'usage', 'account', 'add', '--provider', 'codex', '--label', 'Work'],\n"
        "    stdin=slave, stdout=slave, stderr=slave, process_group=0, close_fds=True,\n"
        ")\n"
        "os.close(slave)\n"
        "os.tcsetpgrp(master, proc.pid)\n"
        "buf = b''\n"
        "sent = 0\n"
        "deadline = time.monotonic() + 10.0\n"
        "while time.monotonic() < deadline:\n"
        "    if select.select([master], [], [], 0.05)[0]:\n"
        "        try:\n"
        "            data = os.read(master, 4096)\n"
        "        except OSError:\n"
        "            data = b''\n"
        "        if data:\n"
        "            buf += data\n"
        "            if sent == 0 and b'READY' in buf:\n"
        "                os.write(master, b'\\x03')\n"
        "                sent = 1\n"
        "                time.sleep(0.15)\n"
        "                os.write(master, b'\\x03')\n"
        "                sent = 2\n"
        "    if proc.poll() is not None:\n"
        "        break\n"
        "code = proc.wait()\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        "os.close(master)\n"
        "sys.stdout.buffer.write(buf)\n"
        "sys.exit(code)\n"
    )
    proc = subprocess.run(
        [sys.executable, str(driver)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        start_new_session=True,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "added but is not signed in" in proc.stdout
    assert "rl usage account sign-in " in proc.stdout

    child_pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    locks = list((tmp_path / "xdg" / "ringleader" / "usage" / "locks").glob("codex-home-*.lock"))
    assert len(locks) == 1
    fd = os.open(locks[0], os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_codex_add_pty_ctrl_c_during_fetch_exits_zero_without_traceback(tmp_path):
    fake = _write_fake_codex(tmp_path)
    app_pid = tmp_path / "app.pid"
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_USAGE_MODE": "wait",
        "FAKE_CODEX_APP_PID": str(app_pid),
    }
    master, slave = pty.openpty()

    def attach_tty() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from ringleader.cli import main; sys.exit(main(sys.argv[1:]))",
            "usage",
            "account",
            "add",
            "--provider",
            "codex",
            "--label",
            "Work",
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        preexec_fn=attach_tty,  # noqa: PLW1509
        close_fds=True,
    )
    os.close(slave)
    chunks: list[bytes] = []
    sent = False
    deadline = time.monotonic() + 10.0
    try:
        while time.monotonic() < deadline:
            if not sent and app_pid.exists():
                os.write(master, b"\x03")
                sent = True
            if select.select([master], [], [], 0.05)[0]:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    data = b""
                if data:
                    chunks.append(data)
            if proc.poll() is not None:
                break
        code = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(master)
    out = b"".join(chunks).decode("utf-8", errors="replace")
    assert code == 0, out
    assert "Traceback" not in out
    assert "account and login stand" in out


def test_codex_add_pty_ctrl_c_after_auth_written_does_not_say_not_signed_in(tmp_path):
    fake = _write_fake_codex(tmp_path)
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_LOGIN_MODE": "auth_then_wait",
    }
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Work"],
        env=env,
        send_ctrl_c_on=b"READY",
    )
    assert code == 1
    assert "not signed in" not in out
    assert "is signed in" in out


def test_codex_add_sigterm_to_rl_stops_codex_and_restores_handler(tmp_path):
    import signal

    from ringleader.usage import account_cli

    fake = _write_fake_codex(tmp_path)
    pid_file = tmp_path / "codex.pid"
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
        "FAKE_CODEX_LOGIN_MODE": "wait",
        "FAKE_CODEX_PID": str(pid_file),
    }
    master, slave = pty.openpty()

    def attach_tty() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from ringleader.cli import main; sys.exit(main(sys.argv[1:]))",
            "usage",
            "account",
            "add",
            "--provider",
            "codex",
            "--label",
            "Work",
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        preexec_fn=attach_tty,  # noqa: PLW1509
        close_fds=True,
    )
    os.close(slave)
    try:
        deadline = time.monotonic() + 10.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists()
        proc.terminate()
        code = proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(master)
    assert code == 1
    child_pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    # Also verify SIGTERM handler is restored after _run_login_child
    sentinel = signal.getsignal(signal.SIGTERM)
    lock_file = tmp_path / "test.lock"
    lock_file.write_text("")
    fd = os.open(lock_file, os.O_RDONLY)
    try:
        assert (
            account_cli._run_login_child(
                [sys.executable, "-c", "pass"], dict(os.environ), lock_fd=fd
            )
            == 0
        )
    finally:
        os.close(fd)
    assert signal.getsignal(signal.SIGTERM) is sentinel


def test_codex_sign_in_cancelled_renewal_checks_if_auth_json_changed(tmp_path):
    fake = _write_fake_codex(tmp_path)
    env = {
        "PATH": f"{fake.parent}:/usr/bin:/bin",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
        "TERM": "xterm-256color",
    }
    # Create and sign in first
    code, out = _run_pty(
        ["usage", "account", "add", "--provider", "codex", "--label", "Work"],
        env=env,
    )
    assert code == 0, out
    accounts_data = json.loads(
        (tmp_path / "xdg" / "ringleader" / "usage" / "accounts.json").read_text()
    )
    account_id = accounts_data["accounts"][0]["id"]

    # 1. Cancelled renewal with unchanged old auth.json -> plain cancelled message
    code, out = _run_pty(
        ["usage", "account", "sign-in", account_id],
        env={**env, "FAKE_CODEX_LOGIN_MODE": "wait"},
        send_ctrl_c_on=b"READY",
    )
    assert code == 1
    assert "codex login cancelled." in out
    assert "new login" not in out

    # 2. Cancelled renewal where codex writes a new auth.json before cancel -> says new login written
    code, out = _run_pty(
        ["usage", "account", "sign-in", account_id],
        env={**env, "FAKE_CODEX_LOGIN_MODE": "auth_then_wait"},
        send_ctrl_c_on=b"READY",
    )
    assert code == 1
    assert "new login was written" in out
