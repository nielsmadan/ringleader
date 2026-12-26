import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ringleader.cli import main
from ringleader.config import Config, load_config, save_config
from ringleader.paths import archive_root, config_path
from ringleader.usage import (
    aggregate,
    codex_subscription,
    homes,
    remote_cache,
    remote_http,
    transfer,
)
from ringleader.usage.base import UsageRecord
from ringleader.usage.remote_types import HttpReply, InvalidPayload, result_from_dict

from test_usage_claude import _assistant
from test_usage_claude import _write as _write_claude
from test_usage_codex import _token_count
from test_usage_codex import _write as _write_codex
from test_usage_window_pushdown import _pi_file

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def _isolate_default_homes(monkeypatch, tmp_path):
    default_root = tmp_path / "default"
    for var in (
        "SESSION_TRACKER_PROJECTS_DIR",
        "CODEX_SESSIONS_DIR",
        "PI_SESSIONS_DIR",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(default_root / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(default_root / "codex"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(default_root / "pi"))
    monkeypatch.setenv("FACTORY_HOME_OVERRIDE", str(default_root / "factory"))
    monkeypatch.setenv("XDG_DATA_HOME", str(default_root / "xdg"))
    return default_root


def _claude_msg(msg_id, req_id, *, inp, out, ts="2026-12-19T09:00:00.000Z"):
    rec = _assistant(msg_id, req_id, inp=inp, out=out, cr=0, cw=0)
    rec["timestamp"] = ts
    return rec


def _turn_context(model: str, ts: str) -> dict[str, object]:
    return {"type": "turn_context", "timestamp": ts, "payload": {"model": model}}


def test_usage_sources_match_aggregate_readers():
    assert set(homes.USAGE_SOURCES) == set(aggregate.READERS)


def test_reader_kwargs_covers_all_six_sources(tmp_path):
    assert homes.reader_kwargs("claude", tmp_path) == {"projects_dir": tmp_path / "projects"}
    assert homes.reader_kwargs("codex", tmp_path) == {"sessions_dir": tmp_path / "sessions"}
    assert homes.reader_kwargs("pi", tmp_path) == {"sessions_dir": tmp_path / "sessions"}
    assert homes.reader_kwargs("droid", tmp_path, exists=lambda _: False) == {
        "sessions_dir": tmp_path / "sessions"
    }
    assert homes.reader_kwargs("droid", tmp_path, exists=lambda p: p == tmp_path / ".factory") == {
        "sessions_dir": tmp_path / ".factory" / "sessions"
    }
    assert homes.reader_kwargs("devin", tmp_path, exists=lambda _: False) == {
        "db_path": tmp_path / "sessions.db"
    }
    assert homes.reader_kwargs(
        "devin", tmp_path, exists=lambda p: p == tmp_path / "devin" / "cli" / "sessions.db"
    ) == {"db_path": tmp_path / "devin" / "cli" / "sessions.db"}
    assert homes.reader_kwargs("opencode", tmp_path, exists=lambda _: False) == {
        "db_path": tmp_path / "opencode.db"
    }
    assert homes.reader_kwargs(
        "opencode", tmp_path, exists=lambda p: p == tmp_path / "opencode" / "opencode.db"
    ) == {"db_path": tmp_path / "opencode" / "opencode.db"}


def test_parse_home_arg_validates_path_before_label_and_rejects_control_chars(monkeypatch):
    with pytest.raises(homes.HomeError, match="absolute path"):
        homes.parse_home_arg("codex=", homes.USAGE_SOURCES)
    with pytest.raises(homes.HomeError, match=r"without '\.\.'"):
        homes.parse_home_arg("codex=/tmp/../etc", homes.USAGE_SOURCES)
    with pytest.raises(homes.HomeError, match="printable"):
        homes.parse_home_arg("codex:fleet=/tmp/a\x1b[31m", homes.USAGE_SOURCES)
    with pytest.raises(homes.HomeError, match="printable"):
        homes.parse_home_arg("codex=~foo\x00bar", homes.USAGE_SOURCES)
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setattr(
        Path, "expanduser", lambda self: (_ for _ in ()).throw(RuntimeError("no home"))
    )
    with pytest.raises(homes.HomeError, match="no home"):
        homes.parse_home_arg("codex=~/fleet", homes.USAGE_SOURCES)


def test_config_usage_home_add_list_show_remove_and_duplicate_refusal(tmp_path, capsys):
    fleet_claude = tmp_path / "fleet" / "claude"
    fleet_codex = tmp_path / "fleet" / "codex"

    assert main(["config", "usage-home", "list"]) == 0
    assert "no usage homes" in capsys.readouterr().out

    assert main(["config", "usage-home", "add", "fleet", "claude", str(fleet_claude)]) == 0
    assert "added usage home fleet (claude)" in capsys.readouterr().out
    assert main(["config", "usage-home", "add", "fleet", "claude", str(fleet_claude)]) == 2
    assert "already has a 'claude' home" in capsys.readouterr().err
    assert main(["config", "usage-home", "add", "fleet", "codex", str(fleet_codex)]) == 0
    capsys.readouterr()

    assert main(["config", "usage-home", "list"]) == 0
    listed = capsys.readouterr().out
    assert f"fleet  claude   {fleet_claude}" in listed
    assert f"fleet  codex    {fleet_codex}" in listed

    assert main(["config", "show"]) == 0
    shown = capsys.readouterr().out
    assert f"fleet:claude={fleet_claude}" in shown
    assert f"fleet:codex={fleet_codex}" in shown

    assert main(["config", "usage-home", "remove", "fleet", "claude"]) == 0
    capsys.readouterr()
    assert load_config().usage_homes == {"fleet": {"codex": str(fleet_codex)}}

    assert main(["config", "usage-home", "remove", "fleet"]) == 0
    capsys.readouterr()
    assert load_config().usage_homes == {}


@pytest.mark.parametrize(
    "argv",
    [
        ["config", "usage-home", "add", "default", "codex", "/tmp/x"],
        ["config", "usage-home", "add", "BAD", "codex", "/tmp/x"],
        ["config", "usage-home", "add", "-lead", "codex", "/tmp/x"],
        ["config", "usage-home", "add", "fleet", "bogus", "/tmp/x"],
        ["config", "usage-home", "add", "fleet", "codex", "relative/path"],
        ["config", "usage-home", "add", "fleet", "codex", "/tmp/../etc"],
        ["config", "usage-home", "remove", "missing"],
    ],
)
def test_config_usage_home_rejects_invalid_inputs(argv, capsys):
    assert main(argv) == 2
    assert capsys.readouterr().err


def test_corrupt_config_handling_and_null_label_removal(monkeypatch, tmp_path, capsys):
    _isolate_default_homes(monkeypatch, tmp_path)
    save_config(Config(usage_homes={"fleet": None}))
    assert main(["config", "usage-home", "list"]) == 0
    assert "invalid:" in capsys.readouterr().out
    assert main(["config", "usage-home", "remove", "fleet"]) == 0
    capsys.readouterr()
    assert load_config().usage_homes == {}

    config_path().write_text('{"session_filters": null, "usage_homes": "bad"}', encoding="utf-8")
    assert main(["usage", "local", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total_tokens"] == 0


def test_usage_local_combines_default_and_configured_homes(monkeypatch, tmp_path, capsys):
    default_root = _isolate_default_homes(monkeypatch, tmp_path)
    fleet_root = tmp_path / "fleet"

    _write_claude(
        default_root / "claude" / "projects",
        "proj-default",
        "s-default",
        [_claude_msg("m1", "r1", inp=100, out=20, ts="2026-12-19T09:00:00.000Z")],
    )
    _write_claude(
        fleet_root / "claude" / "projects",
        "proj-fleet",
        "s-fleet",
        [_claude_msg("m2", "r2", inp=100_000, out=10_000, ts="2026-12-19T10:00:00.000Z")],
    )
    _write_codex(
        fleet_root / "codex" / "sessions",
        [
            _turn_context("gpt-6.2-sol", "2026-12-19T10:29:00Z"),
            _token_count(500_000, 0, 0, 50_000, 0, ts="2026-12-19T10:30:00Z"),
        ],
    )
    _pi_file(fleet_root / "pi" / "sessions", "pi-fleet", "2026-12-19")

    save_config(
        Config(
            usage_homes={
                "fleet": {
                    "claude": str(fleet_root / "claude"),
                    "codex": str(fleet_root / "codex"),
                    "pi": str(fleet_root / "pi"),
                }
            }
        )
    )

    assert main(["usage", "local", "--by", "home", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["homes"] == ["default", "fleet"]
    rows = {row["key"]: row for row in doc["rows"]}
    assert rows["default"]["tokens"] == 120
    assert rows["fleet"]["tokens"] == 110_000 + 550_000 + 3
    assert rows["fleet"]["cost"] == pytest.approx(0.75 + 1.50, abs=0.01)

    assert main(["usage", "local", "--by", "home"]) == 0
    text = capsys.readouterr().out
    assert "homes: default, fleet" in text
    assert "default" in text
    assert "fleet" in text


def test_usage_local_cli_home_flag_adds_and_filters_including_archived_and_merge(
    monkeypatch, tmp_path, capsys
):
    default_root = _isolate_default_homes(monkeypatch, tmp_path)
    extra_codex = tmp_path / "extra-codex"

    _write_codex(
        default_root / "codex" / "sessions",
        [
            _turn_context("gpt-6.2-sol", "2026-12-19T07:59:00Z"),
            _token_count(100, 0, 0, 10, 0, ts="2026-12-19T08:00:00Z"),
        ],
    )
    _write_codex(
        extra_codex / "sessions",
        [
            _turn_context("gpt-6.2-astra", "2026-12-19T08:59:00Z"),
            _token_count(400, 0, 0, 50, 0, ts="2026-12-19T09:00:00Z"),
        ],
    )
    _write_claude(
        archive_root(),
        "proj-arch",
        "s-arch",
        [_claude_msg("m-arch", "r-arch", inp=900, out=100, ts="2026-12-19T07:00:00.000Z")],
    )

    assert (
        main(
            [
                "usage",
                "local",
                "--source",
                "codex",
                "--home",
                f"codex:fleet={extra_codex}",
                "--by",
                "home",
                "--json",
            ]
        )
        == 0
    )
    both = json.loads(capsys.readouterr().out)
    assert both["homes"] == ["default", "fleet"]
    assert {row["key"]: row["tokens"] for row in both["rows"]} == {"default": 110, "fleet": 450}

    assert (
        main(
            [
                "usage",
                "local",
                "--home",
                f"codex:fleet={extra_codex}",
                "--home",
                "fleet",
                "--archived",
                "--by",
                "home",
                "--json",
            ]
        )
        == 0
    )
    only_fleet = json.loads(capsys.readouterr().out)
    assert only_fleet["homes"] == ["fleet"]
    assert {row["key"]: row["tokens"] for row in only_fleet["rows"]} == {"fleet": 450}

    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    save_config(Config(usage_homes={"fleet": {"codex": str(extra_codex)}}))
    assert main(["usage", "export", "--out", str(export_dir / "host.json")]) == 0
    capsys.readouterr()
    assert (
        main(
            [
                "usage",
                "local",
                "--home",
                "fleet",
                "--merge",
                str(export_dir),
                "--by",
                "home",
                "--json",
            ]
        )
        == 0
    )
    merged_fleet = json.loads(capsys.readouterr().out)
    assert {row["key"]: row["tokens"] for row in merged_fleet["rows"]} == {"fleet": 450}

    with pytest.raises(SystemExit) as exc:
        main(["usage", "local", "--home", "unknown"])
    assert exc.value.code == 2


def test_usage_session_finds_extra_home_and_detects_cross_home_ambiguity(
    monkeypatch, tmp_path, capsys
):
    default_root = _isolate_default_homes(monkeypatch, tmp_path)
    fleet_claude = tmp_path / "fleet" / "claude"
    sid = "deadbeef-1111-2222-3333-444444444444"
    _write_claude(
        fleet_claude / "projects",
        "proj",
        sid,
        [_claude_msg("m1", "r1", inp=200, out=50, ts="2026-12-19T09:00:00.000Z")],
    )
    save_config(Config(usage_homes={"fleet": {"claude": str(fleet_claude)}}))

    assert main(["usage", "session", "deadbeef", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["session_id"] == sid
    assert rep["tokens"] == 250

    _write_claude(
        default_root / "claude" / "projects",
        "proj",
        sid,
        [_claude_msg("m2", "r2", inp=100, out=25, ts="2026-12-19T09:05:00.000Z")],
    )
    assert main(["usage", "session", "deadbeef"]) == 1
    out = capsys.readouterr().out
    assert "ambiguous" in out
    assert "claude (default)" in out
    assert "claude (fleet)" in out


def test_usage_windows_reports_extra_codex_home(monkeypatch, tmp_path, capsys):
    default_root = _isolate_default_homes(monkeypatch, tmp_path)
    fleet_codex = tmp_path / "fleet" / "codex"
    _write_codex(
        default_root / "codex" / "sessions",
        [
            _token_count(
                10,
                0,
                0,
                5,
                0,
                ts="2026-12-19T08:00:00Z",
                rate_limits={
                    "plan_type": "pro",
                    "primary": {
                        "used_percent": 12.0,
                        "window_minutes": 300,
                        "resets_at": 1893456000,
                    },
                },
            )
        ],
    )
    _write_codex(
        fleet_codex / "sessions",
        [
            _token_count(
                10,
                0,
                0,
                5,
                0,
                ts="2026-12-19T09:00:00Z",
                rate_limits={
                    "plan_type": "pro",
                    "primary": {
                        "used_percent": 68.0,
                        "window_minutes": 300,
                        "resets_at": 1893456000,
                    },
                },
            )
        ],
    )
    save_config(Config(usage_homes={"fleet": {"codex": str(fleet_codex)}}))

    assert main(["usage", "windows", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["codex"]["5h"]["used_percent"] == 12.0
    assert doc["codex_homes"]["fleet"]["codex"]["5h"]["used_percent"] == 68.0

    assert main(["usage", "windows"]) == 0
    text = capsys.readouterr().out
    assert "codex subscription windows (default, plan: pro)" in text
    assert "codex subscription windows (fleet, plan: pro)" in text


def test_usage_subscription_codex_homes_cache_isolation_and_no_default_leak(
    monkeypatch, tmp_path, capsys
):
    _isolate_default_homes(monkeypatch, tmp_path)
    fleet_codex = tmp_path / "fleet" / "codex"
    fleet_codex.mkdir(parents=True)
    (fleet_codex / "auth.json").write_text("{}", encoding="utf-8")
    save_config(Config(usage_codex_auth="agent"))
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)

    seen_homes: list[str | None] = []

    def fake_read_rate_limits(home: str | None = None) -> dict[str, object]:
        seen_homes.append(home)
        used = 75 if home == str(fleet_codex) else 15
        return {
            "rateLimitsByLimitId": {
                "codex": {
                    "planType": "pro",
                    "primary": {
                        "usedPercent": used,
                        "windowDurationMins": 300,
                        "resetsAt": int(NOW.timestamp()) + 3600,
                    },
                }
            }
        }

    monkeypatch.setattr(codex_subscription, "read_rate_limits", fake_read_rate_limits)

    assert (
        main(
            [
                "usage",
                "subscription",
                "--source",
                "codex",
                "--home",
                f"codex:fleet={fleet_codex}",
                "--json",
            ]
        )
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert seen_homes == [None, str(fleet_codex)]
    assert [
        (r["home"], r["status"], r["data"]["windows"][0]["used_percent"]) for r in doc["results"]
    ] == [("default", "ok", 15.0), ("fleet", "ok", 75.0)]

    assert main(["usage", "subscription", "--source", "codex", "--cached", "--json"]) == 0
    single = json.loads(capsys.readouterr().out)
    assert len(single["results"]) == 1
    assert "home" not in single["results"][0]
    assert single["results"][0]["data"]["windows"][0]["used_percent"] == 15.0

    save_config(
        Config(usage_codex_auth="agent", usage_homes={"fleet": {"codex": str(fleet_codex)}})
    )
    assert main(["usage", "subscription", "--source", "codex", "--cached"]) == 0
    text = capsys.readouterr().out
    assert "Codex subscription (default)" in text
    assert "Codex subscription (fleet)" in text
    assert "15% used" in text
    assert "75% used" in text

    assert (
        main(
            [
                "usage",
                "subscription",
                "--source",
                "codex",
                "--home",
                "fleet",
                "--cached",
                "--json",
            ]
        )
        == 0
    )
    filtered = json.loads(capsys.readouterr().out)
    assert [(r["home"], r["data"]["windows"][0]["used_percent"]) for r in filtered["results"]] == [
        ("fleet", 75.0)
    ]


def test_usage_subscription_codex_extra_home_without_auth_json_skips_spawn(
    monkeypatch, tmp_path, capsys
):
    _isolate_default_homes(monkeypatch, tmp_path)
    empty_codex = tmp_path / "empty-codex"
    empty_codex.mkdir()
    save_config(
        Config(usage_codex_auth="agent", usage_homes={"fleet": {"codex": str(empty_codex)}})
    )
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)
    monkeypatch.setattr(
        codex_subscription,
        "read_rate_limits",
        lambda home=None: pytest.fail("should not spawn codex without auth.json"),
    )

    assert main(["usage", "subscription", "--source", "codex", "--home", "fleet", "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["results"][0]["status"] == "not_configured"
    assert doc["results"][0]["diagnostic"]["code"] == "not_signed_in"


def test_usage_subscription_claude_extra_home_isolation_and_secret_safety(
    monkeypatch, tmp_path, capsys
):
    default_root = _isolate_default_homes(monkeypatch, tmp_path)
    fleet_claude = tmp_path / "fleet" / "claude"
    (default_root / "claude").mkdir(parents=True)
    fleet_claude.mkdir(parents=True)
    expiry_ms = int((NOW.timestamp() + 7200) * 1000)

    def _creds(token: str) -> str:
        return json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": token,
                    "expiresAt": expiry_ms,
                    "scopes": ["user:profile"],
                    "subscriptionType": "max",
                }
            }
        )

    (default_root / "claude" / ".credentials.json").write_text(_creds("tok-default-secret"))
    (fleet_claude / ".credentials.json").write_text(_creds("tok-fleet-secret"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-ambient-env-secret")
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)

    # env auth mode must NOT bleed ambient token into extra Claude home
    save_config(
        Config(usage_claude_auth="env", usage_homes={"fleet": {"claude": str(fleet_claude)}})
    )
    monkeypatch.setattr(
        remote_http,
        "get",
        lambda url, headers, *, deadline: pytest.fail("must not send ambient token for extra home"),
    )
    assert main(["usage", "subscription", "--source", "claude", "--home", "fleet", "--json"]) == 1
    env_doc = json.loads(capsys.readouterr().out)
    assert env_doc["results"][0]["status"] == "not_configured"
    assert "usage.claude_auth agent" in env_doc["results"][0]["diagnostic"]["message"]

    # agent auth mode reads fleet/.credentials.json even on darwin and never leaks the token
    save_config(
        Config(usage_claude_auth="agent", usage_homes={"fleet": {"claude": str(fleet_claude)}})
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    seen_headers: list[dict[str, str]] = []

    def fake_get(url, headers, *, deadline):
        seen_headers.append(dict(headers))
        return HttpReply(
            200,
            {},
            json.dumps(
                {"five_hour": {"utilization": 33, "resets_at": "2026-12-19T15:00:00Z"}}
            ).encode(),
        )

    monkeypatch.setattr(remote_http, "get", fake_get)
    assert main(["usage", "subscription", "--source", "claude", "--home", "fleet", "--json"]) == 0
    raw_out = capsys.readouterr().out
    assert "tok-fleet-secret" not in raw_out
    assert "tok-default-secret" not in raw_out
    assert "tok-ambient-env-secret" not in raw_out
    assert seen_headers[0]["Authorization"] == "Bearer tok-fleet-secret"
    cache_text = remote_cache.RemoteCache().path.read_text(encoding="utf-8")
    assert "tok-fleet-secret" not in cache_text

    # symlinked .credentials.json is refused (O_NOFOLLOW)
    target = tmp_path / "outside.json"
    target.write_text(_creds("tok-symlink-secret"))
    (fleet_claude / ".credentials.json").unlink()
    (fleet_claude / ".credentials.json").symlink_to(target)
    assert (
        main(
            [
                "usage",
                "subscription",
                "--source",
                "claude",
                "--home",
                "fleet",
                "--refresh",
                "--json",
            ]
        )
        == 1
    )
    sym_doc = json.loads(capsys.readouterr().out)
    assert sym_doc["results"][0]["status"] == "error"
    assert sym_doc["results"][0]["diagnostic"]["code"] == "credentials_read"


def test_usage_subscription_home_flag_validation(monkeypatch, tmp_path):
    _isolate_default_homes(monkeypatch, tmp_path)
    save_config(Config(usage_homes={"fleet": {"pi": str(tmp_path / "pi")}}))
    with pytest.raises(SystemExit) as exc:
        main(["usage", "subscription", "--source", "claude", "--home", "fleet"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main(["usage", "subscription", "--account", "acc1", "--home", "fleet"])
    assert exc.value.code == 2


def test_remote_types_rejects_invalid_home_label():
    payload = {
        "provider": "codex",
        "scope": "subscription",
        "identity": None,
        "status": "uncached",
        "fetched_at": None,
        "cached": False,
        "stale": False,
        "data": None,
        "diagnostic": None,
        "home": "BAD/HOME",
    }
    with pytest.raises(InvalidPayload):
        result_from_dict(payload)


def test_transfer_dedupe_separates_homes_but_dedupes_default_and_archived():
    a = UsageRecord(
        "claude",
        "s1",
        "/p",
        "2026-12-19T00:00:00Z",
        "anthropic",
        "claude-opus-5",
        10,
        5,
        0,
        0,
        0,
        15,
        record_id="m1|r1",
        home="default",
    )
    b = UsageRecord(
        "claude",
        "s1",
        "/p",
        "2026-12-19T00:00:00Z",
        "anthropic",
        "claude-opus-5",
        10,
        5,
        0,
        0,
        0,
        15,
        record_id="m1|r1",
        home=None,
    )
    c = UsageRecord(
        "claude",
        "s1",
        "/p",
        "2026-12-19T00:00:00Z",
        "anthropic",
        "claude-opus-5",
        10,
        5,
        0,
        0,
        0,
        15,
        record_id="m1|r1",
        home="fleet",
    )
    got = transfer.dedupe([a, b, c])
    assert len(got) == 2
    assert {r.home for r in got} == {"default", "fleet"}


def test_usage_local_deduplicates_default_when_env_matches_configured_home(
    monkeypatch, tmp_path, capsys
):
    default_root = _isolate_default_homes(monkeypatch, tmp_path)
    work_claude = tmp_path / "work" / "claude"
    work_codex = tmp_path / "work" / "codex"
    _write_claude(
        work_claude / "projects",
        "proj-work",
        "s-claude-work",
        [_claude_msg("m1", "r1", inp=100_000, out=10_000, ts="2026-12-19T10:00:00.000Z")],
    )
    _write_codex(
        work_codex / "sessions",
        [
            _turn_context("gpt-6.2-sol", "2026-12-19T10:29:00Z"),
            _token_count(500_000, 0, 0, 50_000, 0, ts="2026-12-19T10:30:00Z"),
        ],
    )
    _pi_file(default_root / "pi" / "sessions", "pi-default", "2026-12-19")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work_claude))
    monkeypatch.setenv("CODEX_HOME", str(work_codex))
    save_config(
        Config(
            usage_homes={
                "work": {
                    "claude": str(work_claude),
                    "codex": str(work_codex),
                }
            }
        )
    )

    # Claude alone: default is omitted, work is shown, matches --home work
    assert main(["usage", "local", "--source", "claude", "--by", "home", "--json"]) == 0
    claude_all = json.loads(capsys.readouterr().out)
    assert (
        main(["usage", "local", "--source", "claude", "--home", "work", "--by", "home", "--json"])
        == 0
    )
    claude_work = json.loads(capsys.readouterr().out)
    assert claude_all["homes"] == ["work"]
    assert claude_all["total_tokens"] == claude_work["total_tokens"] == 110_000
    assert claude_all["total_cost"] == claude_work["total_cost"]
    assert claude_all["rows"] == claude_work["rows"]

    # Codex alone: default is omitted, work is shown, matches --home work
    assert main(["usage", "local", "--source", "codex", "--by", "home", "--json"]) == 0
    codex_all = json.loads(capsys.readouterr().out)
    assert (
        main(["usage", "local", "--source", "codex", "--home", "work", "--by", "home", "--json"])
        == 0
    )
    codex_work = json.loads(capsys.readouterr().out)
    assert codex_all["homes"] == ["work"]
    assert codex_all["total_tokens"] == codex_work["total_tokens"] == 550_000
    assert codex_all["total_cost"] == codex_work["total_cost"]
    assert codex_all["rows"] == codex_work["rows"]

    # All sources together: pi keeps its default while claude and codex are counted once under work
    assert main(["usage", "local", "--by", "home", "--json"]) == 0
    combined = json.loads(capsys.readouterr().out)
    assert combined["homes"] == ["default", "work"]
    by_home = {row["key"]: row for row in combined["rows"]}
    assert by_home["default"]["tokens"] == 3
    assert by_home["work"]["tokens"] == 110_000 + 550_000
    assert by_home["work"]["records"] == 2
    assert combined["total_tokens"] == 110_000 + 550_000 + 3


def test_usage_local_home_filters_when_default_matches_configured(monkeypatch, tmp_path, capsys):
    _isolate_default_homes(monkeypatch, tmp_path)
    work_claude = tmp_path / "work" / "claude"
    _write_claude(
        work_claude / "projects",
        "proj",
        "s-1",
        [_claude_msg("m1", "r1", inp=10_000, out=2_000, ts="2026-12-19T10:00:00.000Z")],
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work_claude))
    save_config(Config(usage_homes={"work": {"claude": str(work_claude)}}))

    assert (
        main(
            [
                "usage",
                "local",
                "--source",
                "claude",
                "--home",
                "default",
                "--by",
                "home",
                "--json",
            ]
        )
        == 0
    )
    only_default = json.loads(capsys.readouterr().out)
    assert only_default["homes"] == ["default"]
    assert only_default["total_tokens"] == 12_000
    assert only_default["rows"][0]["key"] == "default"

    assert (
        main(["usage", "local", "--source", "claude", "--home", "work", "--by", "home", "--json"])
        == 0
    )
    only_work = json.loads(capsys.readouterr().out)
    assert only_work["homes"] == ["work"]
    assert only_work["total_tokens"] == 12_000
    assert only_work["rows"][0]["key"] == "work"

    assert (
        main(
            [
                "usage",
                "local",
                "--source",
                "claude",
                "--home",
                "default",
                "--home",
                "work",
                "--by",
                "home",
                "--json",
            ]
        )
        == 0
    )
    both = json.loads(capsys.readouterr().out)
    assert both["homes"] == ["work"]
    assert both["total_tokens"] == only_work["total_tokens"] == 12_000
    assert both["total_cost"] == only_work["total_cost"]
    assert both["rows"] == only_work["rows"]

    _write_claude(
        archive_root(),
        "proj-arch",
        "s-arch",
        [_claude_msg("m-arch", "r-arch", inp=900, out=100, ts="2026-12-19T08:00:00.000Z")],
    )
    assert (
        main(
            [
                "usage",
                "local",
                "--source",
                "claude",
                "--home",
                "default",
                "--home",
                "work",
                "--archived",
                "--by",
                "home",
                "--json",
            ]
        )
        == 0
    )
    both_archived = json.loads(capsys.readouterr().out)
    assert both_archived["total_tokens"] == 13_000
    assert {row["key"]: row["tokens"] for row in both_archived["rows"]} == {
        "default": 1_000,
        "work": 12_000,
    }


def test_usage_local_deduplicates_symlink_and_trailing_slash_homes(monkeypatch, tmp_path, capsys):
    _isolate_default_homes(monkeypatch, tmp_path)
    real_codex = tmp_path / "real-codex"
    link_codex = tmp_path / "link-codex"
    _write_codex(
        real_codex / "sessions",
        [
            _turn_context("gpt-6.2-sol", "2026-12-19T10:00:00Z"),
            _token_count(400, 0, 0, 50, 0, ts="2026-12-19T10:01:00Z"),
        ],
    )
    link_codex.symlink_to(real_codex)
    monkeypatch.setenv("CODEX_HOME", f"{real_codex}/")
    save_config(Config(usage_homes={"work": {"codex": f"{link_codex}/"}}))

    assert main(["usage", "local", "--source", "codex", "--by", "home", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["homes"] == ["work"]
    assert doc["total_tokens"] == 450
    assert [(row["key"], row["records"]) for row in doc["rows"]] == [("work", 1)]


def test_usage_local_deduplicates_two_configured_labels_for_same_folder(
    monkeypatch, tmp_path, capsys
):
    _isolate_default_homes(monkeypatch, tmp_path)
    shared_claude = tmp_path / "shared" / "claude"
    _write_claude(
        shared_claude / "projects",
        "proj",
        "s-1",
        [_claude_msg("m1", "r1", inp=300, out=100, ts="2026-12-19T10:00:00.000Z")],
    )
    save_config(
        Config(
            usage_homes={
                "zebra": {"claude": str(shared_claude)},
                "alpha": {"claude": str(shared_claude)},
            }
        )
    )

    assert main(["usage", "local", "--source", "claude", "--by", "home", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["homes"] == ["default", "alpha"]
    assert doc["total_tokens"] == 400
    assert [(row["key"], row["tokens"]) for row in doc["rows"]] == [("alpha", 400)]

    assert (
        main(["usage", "local", "--source", "claude", "--home", "zebra", "--by", "home", "--json"])
        == 0
    )
    only_zebra = json.loads(capsys.readouterr().out)
    assert only_zebra["homes"] == ["zebra"]
    assert [(row["key"], row["tokens"]) for row in only_zebra["rows"]] == [("zebra", 400)]

    assert (
        main(
            [
                "usage",
                "local",
                "--source",
                "claude",
                "--home",
                "zebra",
                "--home",
                "alpha",
                "--by",
                "home",
                "--json",
            ]
        )
        == 0
    )
    both_labels = json.loads(capsys.readouterr().out)
    assert both_labels["homes"] == ["alpha"]
    assert [(row["key"], row["tokens"]) for row in both_labels["rows"]] == [("alpha", 400)]


def test_usage_local_missing_configured_folder_does_not_error(monkeypatch, tmp_path, capsys):
    _isolate_default_homes(monkeypatch, tmp_path)
    missing = tmp_path / "does-not-exist" / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(missing))
    save_config(
        Config(
            usage_homes={
                "ghost": {"claude": str(missing)},
                "other": {"codex": str(tmp_path / "also-missing" / "codex")},
            }
        )
    )

    assert main(["usage", "local", "--source", "claude", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["homes"] == ["ghost"]
    assert doc["total_tokens"] == 0
    assert doc["rows"] == []


def test_usage_local_distinct_folders_are_both_counted(monkeypatch, tmp_path, capsys):
    default_root = _isolate_default_homes(monkeypatch, tmp_path)
    other_claude = tmp_path / "other" / "claude"
    _write_claude(
        default_root / "claude" / "projects",
        "proj-a",
        "s-a",
        [_claude_msg("m1", "r1", inp=100, out=20, ts="2026-12-19T09:00:00.000Z")],
    )
    _write_claude(
        other_claude / "projects",
        "proj-b",
        "s-b",
        [_claude_msg("m2", "r2", inp=200, out=30, ts="2026-12-19T10:00:00.000Z")],
    )
    save_config(Config(usage_homes={"other": {"claude": str(other_claude)}}))

    assert main(["usage", "local", "--source", "claude", "--by", "home", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["homes"] == ["default", "other"]
    assert doc["total_tokens"] == 350
    assert {row["key"]: row["tokens"] for row in doc["rows"]} == {"default": 120, "other": 230}


def test_usage_session_and_export_deduplicate_when_env_matches_configured(
    monkeypatch, tmp_path, capsys
):
    _isolate_default_homes(monkeypatch, tmp_path)
    work_claude = tmp_path / "work" / "claude"
    sid = "cafebabe-1111-2222-3333-444444444444"
    _write_claude(
        work_claude / "projects",
        "proj",
        sid,
        [_claude_msg("m1", "r1", inp=200, out=50, ts="2026-12-19T09:00:00.000Z")],
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work_claude))
    save_config(Config(usage_homes={"work": {"claude": str(work_claude)}}))

    assert main(["usage", "session", "cafebabe", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["session_id"] == sid
    assert rep["tokens"] == 250

    out_file = tmp_path / "export.json"
    assert main(["usage", "export", "--out", str(out_file)]) == 0
    capsys.readouterr()
    exported = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(exported["records"]) == 1
    assert exported["records"][0]["home"] == "work"


def test_usage_windows_deduplicates_codex_home_matching_default_and_duplicate_labels(
    monkeypatch, tmp_path, capsys
):
    _isolate_default_homes(monkeypatch, tmp_path)
    work_codex = tmp_path / "work" / "codex"
    _write_codex(
        work_codex / "sessions",
        [
            _token_count(
                10,
                0,
                0,
                5,
                0,
                ts="2026-12-19T09:00:00Z",
                rate_limits={
                    "plan_type": "pro",
                    "primary": {
                        "used_percent": 68.0,
                        "window_minutes": 300,
                        "resets_at": 1893456000,
                    },
                },
            )
        ],
    )
    monkeypatch.setenv("CODEX_HOME", str(work_codex))
    save_config(
        Config(
            usage_homes={
                "work": {"codex": str(work_codex)},
                "alias": {"codex": str(work_codex)},
            }
        )
    )

    assert main(["usage", "windows", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["codex"]["5h"]["used_percent"] == 68.0
    assert doc["codex_expired"] == {}
    assert list(doc["codex_homes"]) == ["alias", "work"]
    assert doc["codex_homes"]["alias"]["codex"]["5h"]["used_percent"] == 68.0
    assert doc["codex_homes"]["work"]["codex"]["5h"]["used_percent"] == 68.0

    assert main(["usage", "windows"]) == 0
    text = capsys.readouterr().out
    assert "codex subscription windows (alias, plan: pro)" in text
    assert "codex subscription windows (default" not in text
    assert "codex subscription windows (work" not in text
