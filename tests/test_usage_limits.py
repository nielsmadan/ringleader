import io
import json
import os
import signal
import stat
import subprocess
import sys
from datetime import timedelta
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
