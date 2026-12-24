import json
import subprocess
from pathlib import Path

import pytest
from ringleader.commands import usage as usage_cmd
from ringleader.gitinfo import GitLookupFailedError, GitProject
from ringleader.usage.base import UsageRecord


def _rec(  # noqa: PLR0913, PLR0917 -- test data-builder helper, one arg per fixture field
    source="claude",
    session="s1",
    project="p",
    ts="2026-08-17T10:00:00Z",
    model="claude-opus-5",
    inp=100,
    out=20,
    cr=500,
    cw=50,
    reasoning=0,
    cost=None,
):
    return UsageRecord(
        source=source,
        session_id=session,
        project=project,
        timestamp=ts,
        provider=None,
        model=model,
        input=inp,
        output=out,
        cache_read=cr,
        cache_write=cw,
        reasoning=reasoning,
        total=inp + out + cr + cw,
        cost=cost,
    )


@pytest.fixture
def fake_records(monkeypatch):
    recs = []
    monkeypatch.setattr(usage_cmd, "collect", lambda sources, dirs=None, **_: list(recs))
    return recs


def test_json_output_totals_and_rows(fake_records, capsys):
    fake_records += [_rec(project="alpha"), _rec(project="beta", inp=1, out=1, cr=1, cw=1)]

    rc = usage_cmd.cmd_usage(["--all", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["total_tokens"] == 670 + 4
    assert {r["key"] for r in out["rows"]} == {"alpha", "beta"}
    assert out["by"] == "project"


def test_by_session_and_source_grouping(fake_records, capsys):
    fake_records += [_rec(source="codex", session="c1"), _rec(source="pi", session="p1")]

    usage_cmd.cmd_usage(["--all", "--by", "source", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert {r["key"] for r in out["rows"]} == {"codex", "pi"}


def test_breakdown_includes_every_split(fake_records, capsys):
    fake_records += [_rec(reasoning=7)]

    usage_cmd.cmd_usage(["--all", "--breakdown", "--json"])

    row = json.loads(capsys.readouterr().out)["rows"][0]
    assert row["input"] == 100 and row["output"] == 20
    assert row["cache_read"] == 500 and row["cache_write"] == 50
    assert row["reasoning"] == 7


def test_window_filters_by_day(fake_records, capsys):
    fake_records += [_rec(ts="2026-08-01T10:00:00Z"), _rec(ts="2026-08-17T10:00:00Z")]

    usage_cmd.cmd_usage(["--since", "2026-08-10", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert out["rows"][0]["records"] == 1


def test_until_bounds_the_window_and_is_echoed_as_a_day(fake_records, capsys):
    fake_records += [_rec(ts="2026-08-01T10:00:00Z", inp=1), _rec(ts="2026-08-17T10:00:00Z")]

    usage_cmd.cmd_usage(["--until", "2026-08-10", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert (out["since"], out["until"]) == (None, "2026-08-10")
    assert out["per_day"] == {"2026-08-01": 571}


@pytest.mark.parametrize("flag", ["--since", "--until"])
@pytest.mark.parametrize("value", ["2026-13-01", "2026-8-1", "last-week", "2026-08-10T00:00"])
def test_a_malformed_window_day_is_a_usage_error(fake_records, capsys, flag, value):
    with pytest.raises(SystemExit) as exit_info:
        usage_cmd.cmd_usage([flag, value, "--json"])

    assert exit_info.value.code == 2
    assert f"argument {flag}: {value!r} is not a YYYY-MM-DD date" in capsys.readouterr().err


def test_source_filter_is_passed_through(monkeypatch, capsys):
    seen = {}

    def fake_collect(sources, dirs=None, **_):
        seen["sources"] = sources
        return [_rec()]

    monkeypatch.setattr(usage_cmd, "collect", fake_collect)
    usage_cmd.cmd_usage(["--source", "codex", "--all", "--json"])

    assert seen["sources"] == ["codex"]


def test_text_output_is_human_readable(fake_records, capsys):
    fake_records += [_rec(project="alpha")]

    usage_cmd.cmd_usage(["--all"])

    text = capsys.readouterr().out
    assert "alpha" in text and "by project" in text


def test_empty_state(fake_records, capsys):
    usage_cmd.cmd_usage(["--all"])
    assert "no usage data" in capsys.readouterr().out


def test_costless_scope_reports_null_not_zero(fake_records, capsys):
    fake_records += [_rec(source="codex", model="gpt-5-codex")]

    usage_cmd.cmd_usage(["--all", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert out["total_cost"] is None


def test_empty_json_output_is_parseable(fake_records, capsys):
    usage_cmd.cmd_usage(["--all", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert out["total_tokens"] == 0
    assert out["total_cost"] is None
    assert out["rows"] == []


def test_mixed_priced_and_unpriced_scope_is_flagged_partial(fake_records, capsys):
    fake_records += [_rec(), _rec(source="codex", model=None)]

    usage_cmd.cmd_usage(["--all", "--by", "source", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert out["cost_partial"] is True
    assert out["total_cost"] is not None


def test_fully_priced_scope_is_not_flagged_partial(fake_records, capsys):
    fake_records += [_rec(), _rec(project="beta")]

    usage_cmd.cmd_usage(["--all", "--json"])

    assert json.loads(capsys.readouterr().out)["cost_partial"] is False


def test_partial_row_carries_its_own_marker(fake_records, capsys):
    fake_records += [_rec(project="alpha"), _rec(project="alpha", source="codex", model=None)]

    usage_cmd.cmd_usage(["--all", "--json"])

    row = json.loads(capsys.readouterr().out)["rows"][0]
    assert row["key"] == "alpha"
    assert row["cost_partial"] is True


def test_text_total_says_the_cost_is_partial(fake_records, capsys):
    fake_records += [_rec(inp=10_000_000), _rec(source="codex", model=None)]

    usage_cmd.cmd_usage(["--all"])

    assert "partial" in capsys.readouterr().out


def test_archived_flag_adds_the_archive_records(monkeypatch, capsys):
    monkeypatch.setattr(
        usage_cmd,
        "collect",
        lambda sources, dirs=None, **_: [_rec(session="s-live", project="live")],
    )
    monkeypatch.setattr(
        usage_cmd,
        "collect_archived",
        lambda sources=None: [_rec(session="s-archived", project="archived")],
    )

    usage_cmd.cmd_usage(["--all", "--archived", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert {r["key"] for r in out["rows"]} == {"live", "archived"}


def test_archived_dedupes_a_session_present_in_both_trees(monkeypatch, tmp_path, capsys):
    def write_session(root):
        d = root / "-Users-x-wrksp-foo"
        d.mkdir(parents=True)
        (d / "dup-session.jsonl").write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "requestId": "r1",
                    "timestamp": "2026-08-17T10:00:00.000Z",
                    "cwd": "/Users/x/wrksp/foo",
                    "message": {
                        "id": "m1",
                        "model": "claude-opus-5",
                        "usage": {"input_tokens": 7, "output_tokens": 1},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

    live_dir = tmp_path / "live"
    archive_dir = tmp_path / "archive"
    write_session(live_dir)
    write_session(archive_dir)

    from ringleader.usage.claude import ClaudeUsageReader

    live_records = list(ClaudeUsageReader(projects_dir=live_dir).records())
    monkeypatch.setattr(usage_cmd, "collect", lambda sources, dirs=None, **_: list(live_records))
    monkeypatch.setattr(usage_cmd, "archive_root", lambda: archive_dir)

    usage_cmd.cmd_usage(["--all", "--archived", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert out["total_tokens"] == 8
    assert out["rows"][0]["records"] == 1


def test_archive_is_left_out_unless_asked_for(monkeypatch, capsys):
    monkeypatch.setattr(
        usage_cmd, "collect", lambda sources, dirs=None, **_: [_rec(project="live")]
    )
    monkeypatch.setattr(
        usage_cmd, "collect_archived", lambda sources=None: [_rec(project="archived")]
    )

    usage_cmd.cmd_usage(["--all", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert {r["key"] for r in out["rows"]} == {"live"}


def test_collect_archived_reads_the_archive_root(monkeypatch, tmp_path):
    d = tmp_path / "-Users-x-wrksp-foo"
    d.mkdir(parents=True)
    (d / "sess1.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "requestId": "r1",
                "timestamp": "2026-08-17T10:00:00.000Z",
                "cwd": "/Users/x/wrksp/foo",
                "message": {
                    "id": "m1",
                    "model": "claude-opus-5",
                    "usage": {"input_tokens": 7, "output_tokens": 1},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(usage_cmd, "archive_root", lambda: tmp_path)

    recs = usage_cmd.collect_archived()

    assert [r.input for r in recs] == [7]


def _write_claude_transcript(path: Path, *, inp: int, out: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "requestId": "r-claude",
                "timestamp": "2026-08-17T10:00:00.000Z",
                "cwd": "/Users/x/wrksp/foo",
                "message": {
                    "id": "m-claude",
                    "model": "claude-opus-5",
                    "usage": {"input_tokens": inp, "output_tokens": out},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _write_droid_session(path: Path, *, inp: int, out: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "session_start",
                "id": path.stem,
                "cwd": "/Users/x/wrksp/foo",
                "callingSessionId": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    usage = {"inputTokens": inp, "outputTokens": out}
    path.with_name(path.stem + ".settings.json").write_text(
        json.dumps({"model": "auto", "inclusiveTokenUsage": usage, "tokenUsage": usage}),
        encoding="utf-8",
    )
    path.with_name(path.stem + ".settings.json.bak").write_text("{}", encoding="utf-8")


def _write_codex_transcript(path: Path, *, inp: int, cached: int, out: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-08-17T11:00:00.000Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": inp,
                            "cached_input_tokens": cached,
                            "cache_write_input_tokens": 0,
                            "output_tokens": out,
                            "reasoning_output_tokens": 0,
                            "total_tokens": inp + out,
                        },
                        "total_token_usage": {
                            "input_tokens": inp,
                            "cached_input_tokens": cached,
                            "cache_write_input_tokens": 0,
                            "output_tokens": out,
                            "reasoning_output_tokens": 0,
                            "total_tokens": inp + out,
                        },
                    },
                    "rate_limits": {},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_collect_reads_droid_sessions_through_the_reader_registry(tmp_path):
    _write_droid_session(
        tmp_path / "-Users-x-wrksp-foo" / "44444444-4444-4444-8444-444444444444.jsonl",
        inp=100,
        out=10,
    )

    recs = usage_cmd.collect(["droid"], dirs={"droid": {"sessions_dir": tmp_path}})

    assert [(r.source, r.total) for r in recs] == [("droid", 110)]


def test_collect_archived_covers_claude_codex_and_droid(monkeypatch, tmp_path):
    _write_claude_transcript(tmp_path / "-Users-x-wrksp-foo" / "sess-claude.jsonl", inp=9, out=1)
    _write_codex_transcript(
        tmp_path
        / "proj"
        / "rollout-2026-08-17T11-00-00-019fe602-6c5d-7190-abca-ce9c8c8543c1.jsonl",
        inp=20,
        cached=6,
        out=5,
    )
    _write_droid_session(
        tmp_path / "-Users-x-wrksp-bar" / "44444444-4444-4444-8444-444444444444.jsonl",
        inp=100,
        out=10,
    )
    monkeypatch.setattr(usage_cmd, "archive_root", lambda: tmp_path)

    recs = usage_cmd.collect_archived()
    by_source = {r.source: r for r in recs}

    assert by_source["claude"].total == 10
    assert (
        by_source["codex"].total == 25
    )  # 20 input (incl 6 cached) -> 14+6 + 5 out; total stays 25
    assert by_source["droid"].total == 110
    # No double counting: each file only yields its own source, sources differ, ids differ.
    assert {r.source for r in recs} == {"claude", "codex", "droid"}
    assert len({r.session_id for r in recs}) == 3


def test_archived_merges_claude_and_codex_without_double_counting(monkeypatch, tmp_path, capsys):
    _write_claude_transcript(tmp_path / "-Users-x-wrksp-foo" / "sess-claude.jsonl", inp=9, out=1)
    _write_codex_transcript(
        tmp_path
        / "proj"
        / "rollout-2026-08-17T11-00-00-019fe602-6c5d-7190-abca-ce9c8c8543c1.jsonl",
        inp=20,
        cached=6,
        out=5,
    )
    monkeypatch.setattr(usage_cmd, "archive_root", lambda: tmp_path)
    monkeypatch.setattr(usage_cmd, "collect", lambda sources, dirs=None, **_: [])

    usage_cmd.cmd_usage(["--all", "--archived", "--by", "source", "--json"])

    out = json.loads(capsys.readouterr().out)
    rows = {r["key"]: r for r in out["rows"]}
    assert rows["claude"]["tokens"] == 10
    assert rows["codex"]["tokens"] == 25
    assert out["total_tokens"] == 35


def test_ambiguous_session_prefix_refuses_instead_of_merging(monkeypatch, capsys):
    monkeypatch.setattr(
        usage_cmd,
        "collect",
        lambda sources, dirs=None, **_: [_rec(session="ab111"), _rec(session="ab222")],
    )

    rc = usage_cmd.cmd_usage(["session", "ab"])

    text = capsys.readouterr().out
    assert rc == 1
    assert "ambiguous" in text
    assert "ab111" in text and "ab222" in text


def test_unambiguous_session_prefix_still_reports(monkeypatch, capsys):
    monkeypatch.setattr(
        usage_cmd,
        "collect",
        lambda sources, dirs=None, **_: [_rec(session="ab111"), _rec(session="ab111")],
    )

    rc = usage_cmd.cmd_usage(["session", "ab"])

    assert rc == 0
    assert "ab111" in capsys.readouterr().out


def _nested(rec):
    rec.nested = True
    return rec


def test_session_with_subagents_labels_the_main_thread_sections(monkeypatch, capsys):
    records = [
        _rec(session="ab111", ts="2026-08-17T10:00:00Z"),
        _nested(_rec(session="ab111", ts="2026-08-17T10:01:00Z", inp=9000)),
        _rec(session="ab111", ts="2026-08-17T10:02:00Z"),
    ]
    monkeypatch.setattr(usage_cmd, "collect", lambda sources, dirs=None, **_: list(records))

    assert usage_cmd.cmd_usage(["session", "ab"]) == 0
    text = capsys.readouterr().out
    assert "3 turns: 2 main, 1 subagent" in text
    assert "top main-thread turns by tokens" in text
    assert "over 2 main-thread turns" in text

    usage_cmd.cmd_usage(["session", "ab", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert (doc["turns"], doc["main_turns"]) == (3, 2)


def test_cmd_usage_total_includes_subagent_tokens(tmp_path, capsys):
    def line(msg_id):
        return json.dumps(
            {
                "type": "assistant",
                "requestId": f"r-{msg_id}",
                "timestamp": "2026-08-17T10:00:00.000Z",
                "cwd": "/x/foo",
                "message": {
                    "id": msg_id,
                    "model": "claude-opus-5",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                },
            }
        )

    proj = tmp_path / "_claude" / "-x-foo"
    (proj / "sid" / "subagents").mkdir(parents=True)
    (proj / "sid.jsonl").write_text(line("m1") + "\n", encoding="utf-8")
    (proj / "sid" / "subagents" / "agent-a.jsonl").write_text(line("m2") + "\n", encoding="utf-8")

    rc = usage_cmd.cmd_usage(["--all", "--json", "--source", "claude"])

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["total_tokens"] == 240


@pytest.mark.parametrize(
    "flags",
    [
        ["--all"],
        ["--all", "--breakdown", "--json"],
        ["--since", "2026-08-02", "--until", "2026-08-18", "--json"],
        ["--days", "2", "--archived", "--json"],
    ],
)
def test_local_alias_is_byte_identical_to_legacy_report(fake_records, monkeypatch, capsys, flags):
    fake_records += [_rec(ts="2026-08-01T10:00:00Z"), _rec(ts="2026-08-17T10:00:00Z")]
    monkeypatch.setattr(usage_cmd, "collect_archived", lambda _: [_rec(session="archived")])
    assert usage_cmd.cmd_usage(flags) == 0
    legacy = capsys.readouterr().out
    assert usage_cmd.cmd_usage(["local", *flags]) == 0
    assert capsys.readouterr().out == legacy


@pytest.mark.parametrize(
    "suffix", [["session", "s1", "--json"], ["windows", "--json"], ["windows"]]
)
def test_local_nested_aliases_are_byte_identical(fake_records, monkeypatch, capsys, suffix):
    fake_records.append(_rec())
    monkeypatch.setattr(usage_cmd, "collect_windows", list)
    monkeypatch.setattr(usage_cmd, "collect_claude_windows", list)
    assert usage_cmd.cmd_usage(suffix) == 0
    legacy = capsys.readouterr().out
    assert usage_cmd.cmd_usage(["local", *suffix]) == 0
    assert capsys.readouterr().out == legacy


def test_local_export_and_merge_preserve_legacy_bytes(fake_records, tmp_path, capsys):
    from ringleader.usage.transfer import write_export

    fake_records.append(_rec())
    out = tmp_path / "machine.json"
    assert usage_cmd.cmd_usage(["export", "--out", str(out)]) == 0
    legacy_export = out.read_bytes()
    legacy_message = capsys.readouterr().out
    assert usage_cmd.cmd_usage(["local", "export", "--out", str(out)]) == 0
    assert out.read_bytes() == legacy_export
    assert capsys.readouterr().out == legacy_message
    write_export(
        [_rec(session="remote", project="exported", inp=10, out=5, cr=0, cw=0)],
        tmp_path / "exported.json",
        machine="fixture-other-machine",
    )
    flags = ["--merge", str(tmp_path), "--all", "--json"]
    assert usage_cmd.cmd_usage(flags) == 0
    legacy = capsys.readouterr().out
    merged = json.loads(legacy)
    assert merged["total_tokens"] == 685
    assert {row["key"] for row in merged["rows"]} == {"p", "exported"}
    assert usage_cmd.cmd_usage(["local", *flags]) == 0
    assert capsys.readouterr().out == legacy


def test_data_tokens_remains_local_and_has_identical_claude_json(fake_records, capsys):
    from ringleader.commands.tokens import cmd_tokens

    fake_records.append(_rec())
    assert usage_cmd.cmd_usage(["--source", "claude", "--all", "--json"]) == 0
    legacy = capsys.readouterr().out
    assert cmd_tokens(["--all", "--json"]) == 0
    assert capsys.readouterr().out == legacy


def test_usage_paths_are_enumerated_and_visible_in_help(capsys):
    from ringleader.commands import command_paths
    from ringleader.commands.tokens import cmd_tokens

    assert {path for path in command_paths() if path == "usage" or path.startswith("usage ")} == {
        "usage",
        "usage session",
        "usage windows",
        "usage export",
        "usage local",
        "usage local session",
        "usage local windows",
        "usage local export",
        "usage capture",
        "usage daily",
        "usage subscription",
        "usage token",
        "usage limits",
        "usage account",
        "usage account list",
        "usage account add",
        "usage account update",
        "usage account remove",
        "usage account unhide",
        "usage account sign-in",
    }
    for prefix, commands in (
        (
            [],
            (
                "session, windows, export, local, daily, subscription, token, limits, capture, account, "
                "local session, local windows, local export, account list, account add, account update, "
                "account remove, account unhide, account sign-in"
            ),
        ),
        (["local"], "session, windows, export"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            usage_cmd.cmd_usage([*prefix, "--help"])
        assert exit_info.value.code == 0
        text = " ".join(capsys.readouterr().out.split())
        assert text.endswith(f"Commands: {commands}.")
    with pytest.raises(SystemExit) as alias_help:
        cmd_tokens(["--help"])
    assert alias_help.value.code == 0
    text = capsys.readouterr().out
    assert text.startswith("usage: rl data tokens ")
    assert "Commands:" not in text
    assert "--source" in text


def _git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)


def test_by_repo_groups_directories_by_their_remote(fake_records, tmp_path, capsys):
    circus, scratch, plain = tmp_path / "circus", tmp_path / "scratch", tmp_path / "plain"
    _git("init", "-q", str(circus))
    _git("-C", str(circus), "remote", "add", "origin", "git@github.com:nielsmadan/circus.git")
    (circus / "app").mkdir()
    _git("init", "-q", str(scratch))
    plain.mkdir()
    fake_records += [
        _rec(project=str(circus), inp=1, out=0, cr=0, cw=0),
        _rec(project=str(circus / "app"), inp=2, out=0, cr=0, cw=0),
        _rec(project=str(scratch / "."), inp=4, out=0, cr=0, cw=0),
        _rec(project=str(plain), inp=8, out=0, cr=0, cw=0),
        _rec(project=str(tmp_path / "gone"), inp=16, out=0, cr=0, cw=0),
        _rec(project=None, inp=32, out=0, cr=0, cw=0),
    ]

    usage_cmd.cmd_usage(["--all", "--by", "repo", "--json"])

    out = json.loads(capsys.readouterr().out)
    assert out["by"] == "repo"
    assert {r["key"]: r["tokens"] for r in out["rows"]} == {
        "github.com/nielsmadan/circus": 3,
        str(scratch.resolve()): 4,
        str(plain): 8,
        str(tmp_path / "gone"): 16,
        "(unknown)": 32,
    }


def test_by_repo_looks_each_directory_up_once_and_survives_a_failed_lookup():
    asked = []

    def resolver(cwd):
        asked.append(cwd)
        if cwd == "/slow":
            raise GitLookupFailedError(cwd)
        return GitProject(root=cwd, remote=None, key=f"repo:{cwd}", label=cwd)

    records = [_rec(project="/a"), _rec(project="/a"), _rec(project="/slow")]

    key = usage_cmd._grouping("repo", records, resolver)

    assert [key(r) for r in records] == ["repo:/a", "repo:/a", "/slow"]
    assert sorted(asked) == ["/a", "/slow"]
