import json

import pytest
from ringleader import cli
from ringleader.config import ConfigError, load_config


def test_config_roundtrip(tmp_path):
    from ringleader.config import Config, load_config, save_config

    p = tmp_path / "config.json"
    assert load_config(p) == Config()  # defaults when absent
    save_config(Config(ai="codex", model="gpt-x", archive_delete_after="30d"), p)
    got = load_config(p)
    assert got.ai == "codex" and got.model == "gpt-x"
    assert got.archive_delete_after == "30d"


def test_session_filters_roundtrip(tmp_path):
    from ringleader.config import Config, load_config, save_config

    p = tmp_path / "config.json"
    assert load_config(p).session_filters == []
    save_config(Config(session_filters=["[cadet-city]*"]), p)
    assert load_config(p).session_filters == ["[cadet-city]*"]


def test_config_instances_do_not_share_the_filter_list():
    from ringleader.config import Config

    a, b = Config(), Config()
    a.session_filters.append("x")
    assert b.session_filters == []


def test_ai_command_prefix_roundtrips(tmp_path):
    from ringleader.config import Config, load_config, save_config

    p = tmp_path / "c.json"
    assert load_config(p).ai_command_prefix == []
    save_config(Config(ai_command_prefix=["sops-exec"]), p)
    assert load_config(p).ai_command_prefix == ["sops-exec"]


def test_enrich_model_roundtrips(tmp_path):
    from ringleader.config import Config, load_config, save_config

    p = tmp_path / "c.json"
    save_config(Config(enrich_model="sonnet"), p)
    assert load_config(p).enrich_model == "sonnet"


def _write(p, data):
    import json

    p.write_text(json.dumps(data), encoding="utf-8")


def test_new_archive_defaults_when_config_is_absent(tmp_path):
    from ringleader.config import Config, load_config

    got = load_config(tmp_path / "config.json")

    assert (got.archive_compact_after, got.archive_delete_after) == ("4mo", "12mo")
    assert got == Config()


def test_legacy_retention_zero_or_absent_migrates_to_the_default(tmp_path):
    from ringleader.config import load_config

    p = tmp_path / "config.json"
    for data in ({}, {"archive_retention_days": 0}):
        _write(p, data)
        assert load_config(p).archive_delete_after == "12mo"


def test_legacy_retention_days_migrates_to_a_day_duration(tmp_path):
    from ringleader.config import load_config, retention_policy

    p = tmp_path / "config.json"
    _write(p, {"archive_retention_days": 30})

    got = load_config(p)

    assert got.archive_delete_after == "30d"
    assert got.archive_compact_after == "0"
    assert str(retention_policy(got).delete_after) == "30d"


def test_legacy_retention_longer_than_default_compaction_keeps_it(tmp_path):
    from ringleader.config import load_config

    p = tmp_path / "config.json"
    _write(p, {"archive_retention_days": 400})

    got = load_config(p)

    assert (got.archive_compact_after, got.archive_delete_after) == ("4mo", "400d")


def test_new_key_wins_over_the_legacy_one(tmp_path):
    from ringleader.config import load_config

    p = tmp_path / "config.json"
    _write(p, {"archive_retention_days": 30, "archive_delete_after": "2y"})

    assert load_config(p).archive_delete_after == "2y"


def test_load_config_never_writes(tmp_path):
    from ringleader.config import load_config

    p = tmp_path / "config.json"
    _write(p, {"archive_retention_days": 30})
    before = p.read_bytes()

    load_config(p)

    assert p.read_bytes() == before


def test_save_config_keeps_keys_it_does_not_know(tmp_path):
    import json

    from ringleader.config import Config, save_config

    p = tmp_path / "config.json"
    _write(p, {"future_key": {"a": 1}, "ai": "claude"})

    save_config(Config(ai="codex"), p)

    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["future_key"] == {"a": 1} and data["ai"] == "codex"


def test_save_config_writes_a_pinned_default(tmp_path):
    from ringleader.config import Config, save_config

    p = tmp_path / "config.json"
    _write(p, {"ai": "claude"})

    save_config(Config(ai="claude"), p, pinned=["archive_delete_after"])

    assert json.loads(p.read_text(encoding="utf-8"))["archive_delete_after"] == "12mo"


def test_retention_policy_parses_both_durations():
    from ringleader.config import Config, retention_policy

    policy = retention_policy(Config())

    assert (str(policy.compact_after), str(policy.delete_after)) == ("4mo", "12mo")


@pytest.mark.parametrize(
    ("compact", "delete", "named"),
    [
        ("12mo", "12mo", "archive.compact_after"),
        ("1y", "6mo", "archive.compact_after"),
        ("nope", "12mo", "archive.compact_after"),
        ("4mo", "nope", "archive.delete_after"),
    ],
)
def test_retention_policy_rejects_bad_values_naming_the_key(compact, delete, named):
    from ringleader.config import Config, retention_policy

    cfg = Config(archive_compact_after=compact, archive_delete_after=delete)

    with pytest.raises(ValueError, match=named.replace(".", r"\.")):
        retention_policy(cfg)


def test_retention_policy_allows_never_on_either_side():
    from ringleader.config import Config, retention_policy

    assert retention_policy(Config(archive_compact_after="0", archive_delete_after="1d"))
    assert retention_policy(Config(archive_compact_after="3y", archive_delete_after="0"))


def test_delete_after_or_never_reports_an_invalid_value_and_skips():
    from ringleader.config import Config, delete_after_or_never

    reported = []

    got = delete_after_or_never(Config(archive_delete_after="soon"), reported.append)

    assert got.never and len(reported) == 1 and "archive.delete_after" in reported[0]


def test_default_notice_is_shown_once_then_acknowledged(tmp_path):
    from ringleader.config import (
        acknowledge_delete_default_notice,
        delete_default_notice,
        load_config,
        save_config,
    )

    p = tmp_path / "config.json"
    notice = delete_default_notice(p)
    assert notice is not None and "12mo" in notice

    acknowledge_delete_default_notice(p)
    save_config(load_config(p), p)

    assert delete_default_notice(p) is None


def test_default_notice_is_not_shown_to_a_configured_user(tmp_path):
    from ringleader.config import delete_default_notice

    p = tmp_path / "config.json"
    for data in ({"archive_delete_after": "2y"}, {"archive_retention_days": 30}):
        _write(p, data)
        assert delete_default_notice(p) is None


def test_saving_an_unrelated_key_does_not_pin_the_derived_archive_defaults(tmp_path):
    from ringleader.config import delete_default_notice, load_config, save_config

    p = tmp_path / "config.json"
    cfg = load_config(p)
    cfg.llm_provider = "openai"
    save_config(cfg, p)

    saved = json.loads(p.read_text())
    assert "archive_delete_after" not in saved and "archive_compact_after" not in saved
    assert delete_default_notice(p) is not None


def test_setting_delete_after_on_a_migrated_legacy_config_keeps_compaction_off(tmp_path):
    from ringleader.config import load_config, save_config

    p = tmp_path / "config.json"
    _write(p, {"archive_retention_days": 30})
    cfg = load_config(p)
    assert (cfg.archive_compact_after, cfg.archive_delete_after) == ("0", "30d")
    cfg.archive_delete_after = "12mo"
    save_config(cfg, p, pinned=["archive_delete_after"])

    saved = json.loads(p.read_text())
    assert (saved["archive_compact_after"], saved["archive_delete_after"]) == ("0", "12mo")
    got = load_config(p)
    assert (got.archive_compact_after, got.archive_delete_after) == ("0", "12mo")


@pytest.mark.parametrize(("days", "compact_after"), [(120, "0"), (121, "4mo")])
def test_legacy_retention_at_the_compaction_boundary(tmp_path, days, compact_after):
    from ringleader.config import load_config, retention_policy

    p = tmp_path / "config.json"
    _write(p, {"archive_retention_days": days})

    got = load_config(p)

    assert got.archive_compact_after == compact_after
    assert str(retention_policy(got).delete_after) == f"{days}d"


@pytest.mark.parametrize(
    ("content", "problem"),
    [("[]", "must hold a JSON object, not an array"), ('{"ai": ', "is not valid JSON")],
)
def test_a_broken_config_file_is_refused_naming_the_file(tmp_path, content, problem):
    p = tmp_path / "config.json"
    p.write_text(content, encoding="utf-8")

    with pytest.raises(ConfigError, match=problem) as raised:
        load_config(p)

    assert str(p) in str(raised.value)
    assert "replace it with {}" in str(raised.value)


def test_rl_reports_a_broken_config_file_instead_of_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    (tmp_path / "ringleader").mkdir()
    (tmp_path / "ringleader" / "config.json").write_text("[]", encoding="utf-8")

    assert cli.main(["config", "show"]) == 1
    assert capsys.readouterr().err.startswith(
        f"rl: {tmp_path / 'ringleader' / 'config.json'} must hold a JSON object"
    )
