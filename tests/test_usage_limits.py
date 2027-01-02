import io
import json
import os
import signal
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from ringleader.cli import main
from ringleader.paths import state_dir
from ringleader.usage import accounts, remote_cache, secret_store
from ringleader.usage.accounts import detected_id
from ringleader.usage.remote_cache import CacheKey, RemoteCache
from ringleader.usage.remote_types import ProviderResult, QuotaWindow, SubscriptionData
from tests.test_usage_antigravity import ACCOUNT as ANTIGRAVITY
from tests.test_usage_antigravity import NOW, RESET, write_capture

CODEX = "c0de000000000001"
DROID = "d401d00000000002"


@pytest.fixture(autouse=True)
def _world(tmp_path, monkeypatch):
    world = tmp_path / "world"
    world.mkdir()
    (world / ".gui-world").write_text("")
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(world / "secrets.json"))
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)
    ids = iter((CODEX, DROID))
    monkeypatch.setattr(accounts.secrets, "token_hex", lambda _: next(ids))


def _run(capsys, *argv):
    code = main(["usage", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def _limits(capsys):
    code, out, _ = _run(capsys, "limits", "--json")
    assert code == 0
    return json.loads(out)


def _add(capsys, monkeypatch, provider, label, secrets=None):
    stdin = io.BytesIO(json.dumps(secrets).encode() if secrets else b"")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stdin))
    code, out, _ = _run(
        capsys, "account", "add", "--json", f"--provider={provider}", f"--label={label}"
    )
    assert (code, json.loads(out)["status"]) == (0, "ok")


def _claude_capture():
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - timedelta(minutes=20)).timestamp()),
                "rate_limits": {
                    "seven_day": {"used_percentage": 64, "resets_at": int(RESET.timestamp())}
                },
            }
        )
    )


def _save_codex():
    fetched = NOW - timedelta(seconds=20)
    window = QuotaWindow("codex:primary", "Weekly", 12.0, 10080, RESET.isoformat())
    result = ProviderResult(
        "codex",
        "subscription",
        None,
        "ok",
        fetched.isoformat(),
        False,
        False,
        SubscriptionData("pro", None, (window,)),
        None,
    )
    key = CacheKey("codex", "subscription", "a" * 64, account=CODEX)
    RemoteCache(version=2, clock=lambda: NOW).save(key, result, now=fetched)


def _fleet(capsys, monkeypatch):
    _claude_capture()
    write_capture()
    _add(capsys, monkeypatch, "codex", "Fleet")
    _add(capsys, monkeypatch, "droid", "Spare", {"api_key": "fk-fixture"})
    _save_codex()


def _claude_id():
    return detected_id("claude", str(accounts.default_context().claude_profile))


def _summary(document):
    return [
        (
            result["account"]["label"],
            result["provider"],
            result["status"],
            result["stale"],
            [
                (window["key"], window["used_percent"], window["resets_at"])
                for window in (result["data"] or {"windows": []})["windows"]
            ],
        )
        for result in document["results"]
    ]


def test_every_subscription_account_in_one_document(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    monkeypatch.setattr(accounts.secrets, "token_hex", lambda _: "0b0b000000000003")
    _add(capsys, monkeypatch, "openrouter", "Spend", {"api_key": "sk-or-fixture"})
    document = _limits(capsys)
    reset = RESET.isoformat()
    assert (document["version"], document["kind"], document["diagnostic"]) == (
        1,
        "usage_limits",
        None,
    )
    assert _summary(document) == [
        ("Claude Code", "claude", "ok", True, [("seven_day", 64.0, reset)]),
        ("Fleet", "codex", "ok", False, [("codex:primary", 12.0, reset)]),
        (
            "Antigravity",
            "antigravity",
            "ok",
            False,
            [("3p-weekly", 10.0, reset), ("gemini-weekly", 40.0, reset)],
        ),
        ("Spare", "droid", "uncached", False, []),
    ]
    assert [result["account"]["id"] for result in document["results"]] == [
        _claude_id(),
        CODEX,
        ANTIGRAVITY,
        DROID,
    ]


def test_each_account_is_answered_as_its_own_cached_report(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    for result in _limits(capsys)["results"]:
        account = result["account"]["id"]
        _, out, _ = _run(capsys, "subscription", "--json", f"--account={account}", "--cached")
        assert json.loads(out)["results"] == [result]


def test_text_shows_one_block_per_account(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    code, out, _ = _run(capsys, "limits")
    claude = (NOW - timedelta(minutes=20)).isoformat()
    codex = (NOW - timedelta(seconds=20)).isoformat()
    antigravity = (NOW - timedelta(seconds=30)).isoformat()
    reset = RESET.isoformat()
    assert code == 0
    assert out == (
        f"Claude Code  (claude, {_claude_id()})\n"
        "Claude subscription\n"
        f"  last fetched at {claude} (cached) (stale)\n"
        f"  Weekly (10,080 min)   64% used   resets {reset}\n"
        "\n"
        f"Fleet  (codex, {CODEX})\n"
        "Codex subscription\n"
        f"  last fetched at {codex} (cached)\n"
        "  Plan pro\n"
        f"  Weekly (10,080 min)   12% used   resets {reset}\n"
        "\n"
        f"Antigravity  (antigravity, {ANTIGRAVITY})\n"
        "Antigravity subscription\n"
        f"  last fetched at {antigravity} (cached)\n"
        f"  Third-party weekly (10,080 min)   10% used   resets {reset}\n"
        f"  Gemini weekly (10,080 min)   40% used   resets {reset}\n"
        "\n"
        f"Spare  (droid, {DROID})\n"
        "Droid subscription\n"
        "  No saved report for this account. Refresh to fetch usage.\n"
    )


def test_no_accounts_is_an_empty_report(capsys):
    assert _limits(capsys)["results"] == []
    assert _run(capsys, "limits") == (0, "no usage accounts\n", "")


def test_a_hidden_account_is_left_out(capsys):
    write_capture()
    _run(capsys, "account", "remove", ANTIGRAVITY)
    assert _limits(capsys)["results"] == []


def test_an_unreadable_account_list_is_reported(capsys):
    write_capture()
    (state_dir() / "usage").mkdir(parents=True)
    (state_dir() / "usage" / "accounts.json").write_text("{")
    document = _limits(capsys)
    assert (document["results"], document["diagnostic"]["code"]) == ([], "list_unreadable")
    assert _run(capsys, "limits") == (1, "", "The account list is invalid.\n")


def test_an_interrupted_add_is_not_cleaned_up(capsys):
    (state_dir() / "usage").mkdir(parents=True)
    path = state_dir() / "usage" / "accounts.json"
    intent = {"id": CODEX, "fields": [], "home": None}
    path.write_text(json.dumps({"version": 1, "accounts": [], "hidden": [], "intents": [intent]}))
    before = path.read_bytes()
    _limits(capsys)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "broken",
    ['{"captured_at": ' + "9" * 5000 + "}", "{not json", "[" * 30000],
    ids=["huge-number", "not-json", "deep-nesting"],
)
def test_a_broken_capture_leaves_the_other_accounts(capsys, monkeypatch, broken):
    _fleet(capsys, monkeypatch)
    (state_dir() / "claude-limits.json").write_text(broken)
    results = _limits(capsys)["results"]
    assert [(r["provider"], r["status"]) for r in results] == [
        ("claude", "error"),
        ("codex", "ok"),
        ("antigravity", "ok"),
        ("droid", "uncached"),
    ]
    assert results[0]["diagnostic"]["code"] == "capture_invalid"


def test_a_broken_report_cache_leaves_the_captures(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    (state_dir() / "usage" / "remote-v2.json").write_text("{")
    results = _limits(capsys)["results"]
    assert [(r["provider"], r["status"]) for r in results] == [
        ("claude", "ok"),
        ("codex", "error"),
        ("antigravity", "ok"),
        ("droid", "error"),
    ]
    assert results[1]["diagnostic"]["code"] == "cache_invalid"


def test_an_account_that_cannot_be_reported_leaves_the_rest(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    path = state_dir() / "usage" / "accounts.json"
    listed = json.loads(path.read_text())
    listed["accounts"][0]["label"] = "x" * 65
    path.write_text(json.dumps(listed))
    results = _limits(capsys)["results"]
    assert [(r["account"]["label"], r["status"]) for r in results] == [
        ("Claude Code", "ok"),
        (CODEX, "error"),
        ("Antigravity", "ok"),
        ("Spare", "uncached"),
    ]
    assert results[1]["diagnostic"]["code"] == "report_failed"


def test_an_unreadable_codex_profile_leaves_the_other_accounts(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    home = state_dir() / "usage" / "codex-homes" / CODEX
    home.chmod(0)
    try:
        results = _limits(capsys)["results"]
    finally:
        home.chmod(0o700)
    assert [(r["provider"], r["status"]) for r in results] == [
        ("claude", "ok"),
        ("codex", "ok"),
        ("antigravity", "ok"),
        ("droid", "uncached"),
    ]


def _locked_link(path, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "capture.json").write_text("{}")
    path.symlink_to(locked / "capture.json")
    locked.chmod(0)


_UNREADABLE = {
    "link-into-locked-folder": _locked_link,
    "fifo": lambda path, _: os.mkfifo(path),
    "directory": lambda path, _: path.mkdir(),
    "dangling-link": lambda path, tmp_path: path.symlink_to(tmp_path / "gone"),
}


@pytest.fixture
def _deadline():
    previous = signal.signal(signal.SIGALRM, lambda *_: pytest.fail("a capture read blocked"))
    signal.alarm(20)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


@pytest.mark.usefixtures("_deadline")
@pytest.mark.parametrize("kind", list(_UNREADABLE))
@pytest.mark.parametrize("provider", ["claude", "antigravity"])
def test_a_capture_that_cannot_be_read_stays_listed(capsys, monkeypatch, tmp_path, provider, kind):
    _fleet(capsys, monkeypatch)
    capture = state_dir() / f"{provider}-limits.json"
    capture.unlink()
    _UNREADABLE[kind](capture, tmp_path)
    try:
        results = _limits(capsys)["results"]
        code, out, err = _run(capsys, "account", "list", "--json")
    finally:
        if (tmp_path / "locked").exists():
            (tmp_path / "locked").chmod(0o700)
    codes = {r["provider"]: (r["diagnostic"] or {}).get("code") for r in results}
    assert codes == {
        "claude": None,
        "codex": None,
        "antigravity": None,
        "droid": "cache_miss",
        provider: "capture_invalid",
    }
    assert (code, err) == (0, "")
    assert [a["provider"] for a in json.loads(out)["accounts"]] == [
        "claude",
        "codex",
        "antigravity",
        "droid",
    ]


@pytest.mark.parametrize("provider", ["claude", "antigravity"])
def test_an_absent_capture_is_no_account(capsys, monkeypatch, provider):
    _fleet(capsys, monkeypatch)
    (state_dir() / f"{provider}-limits.json").unlink()
    providers = [r["provider"] for r in _limits(capsys)["results"]]
    assert providers == [p for p in ("claude", "codex", "antigravity", "droid") if p != provider]


def _tree(root, *, skip):
    """Every path under root with its mode, modification time and bytes."""
    found = {}
    for path in sorted(root.rglob("*")):
        if path == skip:
            continue
        info = path.lstat()
        content = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
        found[str(path.relative_to(root))] = (info.st_mode, info.st_mtime_ns, content)
    return found


_AUDITED = """
import json, sys
events, watched = [], {
    "open", "os.listdir", "os.scandir", "os.exec", "os.fork", "os.forkpty", "os.posix_spawn",
    "os.spawn", "os.system", "subprocess.Popen", "socket.connect", "socket.getaddrinfo",
    "ctypes.dlopen", "os.rename", "os.remove",
}
recording = True

def record(event, args):
    if recording and event in watched:
        first = args[0] if args else None
        events.append([event, first.decode() if isinstance(first, bytes) else str(first)])

sys.addaudithook(record)
from ringleader.cli import main
code = main(["usage", "limits", "--json"])
recording = False
with open(sys.argv[1], "w") as handle:
    json.dump({"code": code, "events": events}, handle)
"""


def test_the_combined_report_opens_only_saved_usage(capsys, monkeypatch, tmp_path):
    _fleet(capsys, monkeypatch)
    codex_home = state_dir() / "usage" / "codex-homes" / CODEX
    default_home = tmp_path / "_home" / ".codex"
    transcripts = [
        tmp_path / "_claude-config" / "projects" / "-work" / "session.jsonl",
        tmp_path / "_codex" / "sessions" / "2026" / "rollout.jsonl",
        codex_home / "sessions" / "rollout.jsonl",
    ]
    for path in (*transcripts, codex_home / "auth.json", default_home / "auth.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    assert (tmp_path / "world" / "secrets.json").is_file()
    log = tmp_path / "audit.json"
    before = _tree(tmp_path, skip=log)

    completed = subprocess.run(
        [sys.executable, "-P", "-c", _AUDITED, str(log)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    assert _tree(tmp_path, skip=log) == before
    audit = json.loads(log.read_text())
    providers = [result["provider"] for result in json.loads(completed.stdout)["results"]]
    assert (audit["code"], providers) == (
        0,
        ["claude", "codex", "codex", "antigravity", "droid"],
    )
    under_world = {
        (event, str(Path(target).relative_to(tmp_path)))
        for event, target in audit["events"]
        if Path(target).is_relative_to(tmp_path)
    }
    saved = "_data/ringleader"
    assert under_world == {
        ("open", f"{saved}/usage/accounts.json"),
        ("open", f"{saved}/claude-limits.json"),
        ("open", f"{saved}/codex-limits.json"),
        ("open", f"{saved}/antigravity-limits.json"),
        ("open", f"{saved}/usage/remote-v2.json"),
    }
    assert {event for event, _ in audit["events"]} <= {"open", "os.listdir", "os.scandir"}


@pytest.mark.parametrize(
    "capture",
    [
        {
            "captured_at": int((NOW + timedelta(minutes=5)).timestamp()),
            "rate_limits": {
                "five_hour": {"used_percentage": 10, "resets_at": int(RESET.timestamp())}
            },
        },
    ],
)
def test_future_claude_capture_is_rejected_across_limits_and_subscription(
    capsys, monkeypatch, capture
):
    _fleet(capsys, monkeypatch)
    (state_dir() / "claude-limits.json").write_text(json.dumps(capture))
    results = _limits(capsys)["results"]
    assert [(r["provider"], r["status"]) for r in results] == [
        ("claude", "error"),
        ("codex", "ok"),
        ("antigravity", "ok"),
        ("droid", "uncached"),
    ]
    assert results[0]["diagnostic"]["code"] == "capture_invalid"
    assert "future" in results[0]["diagnostic"]["message"].lower()

    code, out, _ = _run(capsys, "subscription", "--json", f"--account={_claude_id()}", "--cached")
    assert code == 0
    sub_doc = json.loads(out)
    assert sub_doc["results"][0]["status"] == "error"
    assert sub_doc["results"][0]["diagnostic"]["code"] == "capture_invalid"


def test_negative_claude_percentage_does_not_crash_subscription_or_limits(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
                "rate_limits": {
                    "five_hour": {"used_percentage": -5, "resets_at": int(RESET.timestamp())},
                    "seven_day": {"used_percentage": 64, "resets_at": int(RESET.timestamp())},
                },
            }
        )
    )
    results = _limits(capsys)["results"]
    assert [(r["provider"], r["status"]) for r in results] == [
        ("claude", "ok"),
        ("codex", "ok"),
        ("antigravity", "ok"),
        ("droid", "uncached"),
    ]
    claude_windows = {w["key"]: w["used_percent"] for w in results[0]["data"]["windows"]}
    assert claude_windows == {"five_hour": None, "seven_day": 64.0}

    code, out, _ = _run(capsys, "subscription", "--json", f"--account={_claude_id()}", "--cached")
    assert code == 0
    sub_doc = json.loads(out)
    assert sub_doc["results"][0]["status"] == "ok"


def test_damaged_claude_capture_reported_in_windows_text_and_json(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    (state_dir() / "claude-limits.json").write_text(
        '{"captured_at": ' + "9" * 5000 + ', "rate_limits": {}}'
    )
    code, out, _ = _run(capsys, "windows", "--json")
    assert code == 0
    payload = json.loads(out)
    assert "claude_error" in payload
    assert payload["claude"] == {}

    code, out, _ = _run(capsys, "windows")
    assert code == 0
    assert "claude:" in out
    assert "no windows captured yet" not in out


def test_plain_error_never_leaks_capture_contents(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    secret_marker = "sk-ant-secret-account-detail-12345"
    (state_dir() / "claude-limits.json").write_text(
        f'{{"captured_at": "bad-{secret_marker}", "rate_limits": {{}}}}'
    )
    results = _limits(capsys)["results"]
    assert secret_marker not in results[0]["diagnostic"]["message"]
    code, out, err = _run(capsys, "limits")
    assert code == 0
    assert secret_marker not in out and secret_marker not in err
    code, out, err = _run(capsys, "windows")
    assert code == 0
    assert secret_marker not in out and secret_marker not in err


def test_damaged_window_figures_reported_in_windows_limits_and_subscription(capsys, monkeypatch):
    from ringleader.commands import usage as usage_cmd

    monkeypatch.setattr(usage_cmd, "_now", lambda: NOW)
    _fleet(capsys, monkeypatch)
    # All windows damaged in a readable capture: windows must not say "no windows captured yet"
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
                "rate_limits": {
                    "five_hour": {"used_percentage": -5, "resets_at": int(RESET.timestamp())},
                    "seven_day": {
                        "used_percentage": float("nan"),
                        "resets_at": int(RESET.timestamp()),
                    },
                },
            }
        )
    )
    code, out, _ = _run(capsys, "windows")
    assert code == 0
    assert "no windows captured yet" not in out
    assert "5-hour window has an invalid percentage." in out
    assert "Weekly window has an invalid percentage." in out

    code, out, _ = _run(capsys, "windows", "--json")
    assert code == 0
    payload = json.loads(out)
    assert payload["claude"] == {}
    assert "5-hour" in payload["claude_error"] and "Weekly" in payload["claude_error"]

    # One bad window (reset time) + one good window: show the good one and name the bad one
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
                "rate_limits": {
                    "five_hour": {"used_percentage": 12, "resets_at": "bad-reset"},
                    "seven_day": {"used_percentage": 64, "resets_at": int(RESET.timestamp())},
                },
            }
        )
    )
    code, out, _ = _run(capsys, "windows")
    assert code == 0
    assert "64.0% used" in out
    assert "5-hour window has an invalid reset time." in out

    code, out, _ = _run(capsys, "windows", "--json")
    assert code == 0
    payload = json.loads(out)
    assert payload["claude"]["weekly"]["used_percent"] == 64.0
    assert "reset time" in payload["claude_error"]

    limits_doc = _limits(capsys)
    assert limits_doc["results"][0]["diagnostic"]["code"] == "capture_partial"
    assert "5-hour" in limits_doc["results"][0]["diagnostic"]["message"]
    assert "reset time" in limits_doc["results"][0]["diagnostic"]["message"]

    code, out, _ = _run(capsys, "subscription", "--json", f"--account={_claude_id()}", "--cached")
    assert code == 0
    sub_doc = json.loads(out)
    assert sub_doc["results"][0]["diagnostic"]["code"] == "capture_partial"
    assert "5-hour" in sub_doc["results"][0]["diagnostic"]["message"]


@pytest.mark.parametrize(
    ("claude_limits_body", "antigravity_quota"),
    [
        (
            {
                "five_hour": {"used_percentage": None, "resets_at": None},
                "seven_day": {"used_percentage": 64, "resets_at": int(RESET.timestamp())},
            },
            {
                "gemini-weekly": {"remaining_fraction": 0.6},
                "3p-weekly": {"remaining_fraction": None, "reset_time": None},
            },
        ),
        (
            {"seven_day": {"used_percentage": 64, "resets_at": int(RESET.timestamp())}},
            {"gemini-weekly": {"remaining_fraction": 0.6, "reset_time": RESET.isoformat()}},
        ),
        (
            {
                "five_hour": None,
                "seven_day": {"used_percentage": 64, "resets_at": int(RESET.timestamp())},
            },
            {
                "gemini-weekly": {"remaining_fraction": 0.6, "reset_time": RESET.isoformat()},
                "3p-weekly": None,
            },
        ),
    ],
    ids=["null-fields", "absent-fields", "null-window"],
)
def test_absent_or_null_capture_fields_stay_quiet_across_commands(
    capsys, monkeypatch, claude_limits_body, antigravity_quota
):
    from ringleader.commands import usage as usage_cmd

    monkeypatch.setattr(usage_cmd, "_now", lambda: NOW)
    _fleet(capsys, monkeypatch)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
                "rate_limits": claude_limits_body,
            }
        )
    )
    write_capture(
        {
            "version": 1,
            "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
            "quota": antigravity_quota,
        }
    )
    limits_doc = _limits(capsys)
    assert limits_doc["results"][0]["diagnostic"] is None
    assert limits_doc["results"][2]["diagnostic"] is None

    code, out, _ = _run(capsys, "windows", "--json")
    assert code == 0
    assert "claude_error" not in json.loads(out)

    code, out, _ = _run(capsys, "subscription", "--json", f"--account={_claude_id()}", "--cached")
    assert code == 0
    assert json.loads(out)["results"][0]["diagnostic"] is None


def test_non_object_window_is_reported_as_invalid_format(capsys, monkeypatch):
    from ringleader.commands import usage as usage_cmd

    monkeypatch.setattr(usage_cmd, "_now", lambda: NOW)
    _fleet(capsys, monkeypatch)
    (state_dir() / "claude-limits.json").write_text(
        json.dumps(
            {
                "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
                "rate_limits": {
                    "five_hour": "bad",
                    "seven_day": {"used_percentage": 64, "resets_at": int(RESET.timestamp())},
                },
            }
        )
    )
    write_capture(
        {
            "version": 1,
            "captured_at": int((NOW - timedelta(seconds=30)).timestamp()),
            "quota": {"gemini-weekly": [1, 2]},
        }
    )
    limits_doc = _limits(capsys)
    assert limits_doc["results"][0]["diagnostic"]["code"] == "capture_partial"
    assert (
        "5-hour window has an invalid format." in limits_doc["results"][0]["diagnostic"]["message"]
    )
    assert limits_doc["results"][2]["diagnostic"]["code"] == "capture_partial"
    assert (
        "Gemini weekly window has an invalid format."
        in limits_doc["results"][2]["diagnostic"]["message"]
    )

    code, out, _ = _run(capsys, "windows", "--json")
    assert code == 0
    assert "5-hour window has an invalid format." in json.loads(out)["claude_error"]


def test_healthy_capture_limits_json_matches_main_contract(capsys, monkeypatch):
    _fleet(capsys, monkeypatch)
    document = _limits(capsys)
    assert document["results"][0] == {
        "provider": "claude",
        "scope": "subscription",
        "identity": None,
        "status": "ok",
        "fetched_at": (NOW - timedelta(minutes=20)).isoformat(),
        "cached": True,
        "stale": True,
        "data": {
            "plan": None,
            "account_label": None,
            "windows": [
                {
                    "key": "seven_day",
                    "label": "Weekly",
                    "used_percent": 64.0,
                    "duration_minutes": 10080,
                    "resets_at": RESET.isoformat(),
                }
            ],
        },
        "diagnostic": None,
        "account": {
            "id": _claude_id(),
            "label": "Claude Code",
            "provider": "claude",
            "origin": "detected",
        },
    }


_ENV_PROVIDERS = [
    (
        "opencode-go",
        "OPENCODE_API_KEY",
        "OpenCode Go (environment)",
        "https://opencode.ai/inference/go/v1/usage",
        {
            "usage": {
                "rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-12-28T15:00:00.000Z"},
                "weekly": {"status": "ok", "percent": 65, "resetsAt": "2026-12-30T00:00:00.000Z"},
            }
        },
        [("rolling", 30.0), ("weekly", 65.0)],
    ),
    (
        "droid",
        "FACTORY_API_KEY",
        "Droid (Factory) (environment)",
        "https://api.factory.ai/api/billing/limits",
        {
            "usesTokenRateLimitsBilling": True,
            "limits": {
                "standard": {
                    "fiveHour": {"usedPercent": 24, "secondsRemaining": 3600},
                    "weekly": {"usedPercent": 50, "secondsRemaining": 86400},
                    "monthly": {"usedPercent": 10, "secondsRemaining": 604800},
                }
            },
            "extraUsageBalanceCents": 0,
            "extraUsageAllowed": False,
        },
        [
            ("standard:fiveHour", 24.0),
            ("standard:weekly", 50.0),
            ("standard:monthly", 10.0),
        ],
    ),
    (
        "vercel-token-pass",
        "AI_GATEWAY_API_KEY",
        "Vercel Token Pass (environment)",
        "https://ai-gateway.vercel.sh/v1/credits",
        {
            "balance": "3",
            "token_pass": {
                "granted": "80",
                "remaining": "64",
                "resets_at": "2027-02-01T00:00:00.000Z",
                "window": None,
            },
            "total_used": "7.5",
        },
        [("monthly", 20.0)],
    ),
]

_FETCH_PROCESS = """
import json, sys
from datetime import datetime
from ringleader.cli import main
from ringleader.usage import remote_cache, remote_http
from ringleader.usage.remote_types import HttpReply

provider_url, body_json, account_id, now_iso = sys.argv[1:5]
now = datetime.fromisoformat(now_iso)
remote_cache.utc_now = lambda: now

def _fake_get(url, headers, *, deadline):
    assert url == provider_url, f"unexpected url {url!r}"
    return HttpReply(200, {}, body_json.encode())

remote_http.get = _fake_get
sys.exit(main(["usage", "subscription", "--account=" + account_id, "--refresh", "--json"]))
"""

_LIMITS_PROCESS = """
import sys
from datetime import datetime
from ringleader.cli import main
from ringleader.usage import remote_cache

now = datetime.fromisoformat(sys.argv[1])
remote_cache.utc_now = lambda: now
sys.exit(main(["usage", "limits", *sys.argv[2:]]))
"""


def _subprocess_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "FACTORY_API_KEY",
            "OPENCODE_API_KEY",
            "AI_GATEWAY_API_KEY",
            "OPENROUTER_API_KEY",
            "OPENROUTER_MANAGEMENT_KEY",
        )
    }
    env["HOME"] = str(tmp_path / "home")
    env["XDG_DATA_HOME"] = str(tmp_path / "data")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "config")
    if extra:
        env.update(extra)
    return env


@pytest.mark.parametrize("case", _ENV_PROVIDERS, ids=["opencode-go", "droid", "vercel-token-pass"])
def test_environment_account_saved_in_one_process_shows_in_another_without_key(tmp_path, case):
    provider, env_var, label, url, body, expected_windows = case
    account_id = detected_id(provider, "environment")
    fetched_at = NOW - timedelta(minutes=5)

    fetch = subprocess.run(
        [
            sys.executable,
            "-P",
            "-c",
            _FETCH_PROCESS,
            url,
            json.dumps(body),
            account_id,
            fetched_at.isoformat(),
        ],
        env=_subprocess_env(tmp_path, {env_var: "fake-key-process-one"}),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    fetched_doc = json.loads(fetch.stdout)
    assert fetched_doc["results"][0]["status"] == "ok"

    limits_json = subprocess.run(
        [sys.executable, "-P", "-c", _LIMITS_PROCESS, NOW.isoformat(), "--json"],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    document = json.loads(limits_json.stdout)
    assert (document["version"], document["kind"], document["diagnostic"]) == (
        1,
        "usage_limits",
        None,
    )
    assert len(document["results"]) == 1
    result = document["results"][0]
    assert result["account"] == {
        "id": account_id,
        "label": label,
        "provider": provider,
        "origin": "detected",
    }
    assert (result["status"], result["cached"], result["stale"], result["fetched_at"]) == (
        "ok",
        True,
        True,
        fetched_at.isoformat(),
    )
    assert [(w["key"], w["used_percent"]) for w in result["data"]["windows"]] == expected_windows

    limits_text = subprocess.run(
        [sys.executable, "-P", "-c", _LIMITS_PROCESS, NOW.isoformat()],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert f"{label}  ({provider}, {account_id})" in limits_text.stdout
    assert f"last fetched at {fetched_at.isoformat()} (cached) (stale)" in limits_text.stdout
    assert f"{int(expected_windows[0][1])}% used" in limits_text.stdout


def _save_env_subscription(
    provider: str,
    env_var: str,
    key_value: str,
    *,
    percent: float,
    fetched: datetime,
) -> str:
    account_id = detected_id(provider, "environment")
    window = QuotaWindow("rolling", "Rolling", percent, 300, RESET.isoformat())
    result = ProviderResult(
        provider,
        "subscription",
        None,
        "ok",
        fetched.isoformat(),
        False,
        False,
        SubscriptionData("Go" if provider == "opencode-go" else None, None, (window,)),
        None,
    )
    cache_key = CacheKey(
        provider,
        "subscription",
        accounts.environment_fingerprint(env_var, key_value),
        account=account_id,
    )
    RemoteCache(version=2, clock=lambda: NOW).save(cache_key, result, now=fetched)
    return account_id


def test_environment_account_never_fetched_or_only_failed_stays_absent(capsys, monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("FACTORY_API_KEY", raising=False)
    assert _limits(capsys)["results"] == []

    account_id = detected_id("opencode-go", "environment")
    failed = ProviderResult(
        "opencode-go",
        "subscription",
        None,
        "error",
        None,
        False,
        False,
        None,
        remote_cache.CacheError("cache_read").diagnostic,
    )
    cache_key = CacheKey(
        "opencode-go",
        "subscription",
        accounts.environment_fingerprint("OPENCODE_API_KEY", "fake-key"),
        account=account_id,
    )
    RemoteCache(version=2, clock=lambda: NOW).save(
        cache_key, failed, now=NOW - timedelta(seconds=10)
    )
    assert _limits(capsys)["results"] == []
    _, out, _ = _run(capsys, "account", "list", "--json")
    assert json.loads(out)["accounts"] == []


def test_environment_account_remove_and_unhide_without_variable(capsys, monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    account_id = _save_env_subscription(
        "opencode-go",
        "OPENCODE_API_KEY",
        "fake-oc-1",
        percent=45.0,
        fetched=NOW - timedelta(seconds=20),
    )

    _, out, _ = _run(capsys, "account", "list", "--json")
    listed = json.loads(out)["accounts"]
    assert [(a["id"], a["label"], a["hidden"]) for a in listed] == [
        (account_id, "OpenCode Go (environment)", False)
    ]

    code, out, _ = _run(capsys, "account", "remove", account_id, "--json")
    assert (code, json.loads(out)["status"], json.loads(out)["account"]["hidden"]) == (
        0,
        "ok",
        True,
    )
    assert _limits(capsys)["results"] == []
    _, out, _ = _run(capsys, "account", "list", "--json")
    assert json.loads(out)["accounts"] == []
    _, out, _ = _run(capsys, "account", "list", "--all", "--json")
    assert [(a["id"], a["hidden"]) for a in json.loads(out)["accounts"]] == [(account_id, True)]

    monkeypatch.setenv("OPENCODE_API_KEY", "fake-oc-1")
    assert _limits(capsys)["results"] == []
    monkeypatch.delenv("OPENCODE_API_KEY")

    code, out, _ = _run(capsys, "account", "unhide", account_id, "--json")
    assert (code, json.loads(out)["status"], json.loads(out)["account"]["hidden"]) == (
        0,
        "ok",
        False,
    )
    results = _limits(capsys)["results"]
    assert [(r["account"]["id"], r["status"], r["stale"]) for r in results] == [
        (account_id, "ok", False)
    ]


def test_environment_account_two_keys_newest_without_var_and_current_only_with_var(
    capsys, monkeypatch
):
    account_id = _save_env_subscription(
        "opencode-go",
        "OPENCODE_API_KEY",
        "key-old",
        percent=20.0,
        fetched=NOW - timedelta(minutes=10),
    )
    _save_env_subscription(
        "opencode-go",
        "OPENCODE_API_KEY",
        "key-new",
        percent=80.0,
        fetched=NOW - timedelta(seconds=20),
    )

    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    [without_var] = _limits(capsys)["results"]
    assert (without_var["account"]["id"], without_var["status"], without_var["stale"]) == (
        account_id,
        "ok",
        False,
    )
    assert without_var["data"]["windows"][0]["used_percent"] == 80.0

    monkeypatch.setenv("OPENCODE_API_KEY", "key-old")
    [with_old] = _limits(capsys)["results"]
    assert (with_old["status"], with_old["stale"]) == ("ok", True)
    assert with_old["data"]["windows"][0]["used_percent"] == 20.0

    monkeypatch.setenv("OPENCODE_API_KEY", "key-unfetched")
    [with_unfetched] = _limits(capsys)["results"]
    assert (with_unfetched["status"], with_unfetched["diagnostic"]["code"]) == (
        "uncached",
        "cache_miss",
    )


def test_environment_account_subscription_and_inbox_without_variable(capsys, monkeypatch):
    monkeypatch.delenv("FACTORY_API_KEY", raising=False)
    account_id = _save_env_subscription(
        "droid", "FACTORY_API_KEY", "fake-fk-1", percent=55.0, fetched=NOW - timedelta(seconds=30)
    )

    _, out, _ = _run(capsys, "subscription", "--json", f"--account={account_id}", "--cached")
    [cached] = json.loads(out)["results"]
    assert (cached["status"], cached["cached"], cached["stale"]) == ("ok", True, False)
    assert cached["data"]["windows"][0]["used_percent"] == 55.0

    for extra in ((), ("--refresh",)):
        _, out, _ = _run(capsys, "subscription", "--json", f"--account={account_id}", *extra)
        [missing] = json.loads(out)["results"]
        assert (missing["status"], missing["diagnostic"]["code"]) == (
            "not_configured",
            "missing_key",
        )

    code, out, _ = _run(capsys, "subscription", "--cached", "--_inbox", "--_accounts")
    assert code == 0
    [inbox_cached] = json.loads(out)
    assert (inbox_cached["result"]["account"]["id"], inbox_cached["result"]["status"]) == (
        account_id,
        "ok",
    )

    code, out, _ = _run(capsys, "subscription", "--refresh", "--_inbox", "--_accounts")
    assert code == 0
    [inbox_refresh] = json.loads(out)
    assert (
        inbox_refresh["result"]["status"],
        inbox_refresh["result"]["diagnostic"]["code"],
    ) == (
        "not_configured",
        "missing_key",
    )


@pytest.mark.parametrize("mode", ["corrupt", "unreadable"])
def test_unreadable_cache_does_not_break_other_accounts_when_env_unset(capsys, monkeypatch, mode):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    _claude_capture()
    write_capture()
    _save_env_subscription(
        "opencode-go",
        "OPENCODE_API_KEY",
        "fake-oc",
        percent=10.0,
        fetched=NOW - timedelta(seconds=10),
    )
    cache_path = state_dir() / "usage" / "remote-v2.json"
    if mode == "corrupt":
        cache_path.write_text("{corrupt")
    else:
        cache_path.chmod(0)
    try:
        results = _limits(capsys)["results"]
        code, out, err = _run(capsys, "account", "list", "--json")
    finally:
        if mode == "unreadable":
            cache_path.chmod(0o600)

    assert [(r["provider"], r["status"]) for r in results] == [
        ("claude", "ok"),
        ("antigravity", "ok"),
    ]
    assert (code, err) == (0, "")
    assert [a["provider"] for a in json.loads(out)["accounts"]] == ["claude", "antigravity"]


def test_openrouter_environment_account_stays_absent_without_variable(capsys, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_MANAGEMENT_KEY", raising=False)
    account_id = detected_id("openrouter", "environment")
    key_result = ProviderResult(
        "openrouter",
        "key",
        None,
        "ok",
        (NOW - timedelta(seconds=20)).isoformat(),
        False,
        False,
        None,
        None,
    )
    cache_key = CacheKey(
        "openrouter",
        "key",
        accounts.environment_fingerprint("OPENROUTER_API_KEY", "sk-or-fake"),
        account=account_id,
    )
    RemoteCache(version=2, clock=lambda: NOW).save(
        cache_key, key_result, now=NOW - timedelta(seconds=20)
    )
    _, out, _ = _run(capsys, "account", "list", "--json")
    assert json.loads(out)["accounts"] == []
