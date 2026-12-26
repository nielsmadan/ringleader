import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from ringleader.cli import main
from ringleader.portability import codex_history
from ringleader.usage import daily_cli
from slugline import Agent, SessionKey
from slugline.usage import (
    UsageAdmission,
    UsageCounts,
    UsageFact,
    UsageField,
    UsageKind,
    UsageRead,
    UsageSource,
)

DAY_ARGS = ("--day", "2026-07-02", "--zone", "Europe/Berlin")
CWD = "/synthetic/checkout"


def _jsonl(path: Path, *records: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _build_native_sources(base: Path) -> tuple[str, ...]:
    root = base.resolve()
    _jsonl(
        root / "claude/project/11111111-1111-4111-8111-111111111111.jsonl",
        {
            "type": "assistant",
            "sessionId": "Exact-ID",
            "cwd": CWD,
            "timestamp": "2026-07-01T22:01:00Z",
            "message": {"id": "claude-after", "usage": {"input_tokens": 0}},
        },
    )
    _jsonl(
        root
        / "codex/sessions/2026/07/01/rollout-2026-07-01T21-59-00-22222222-2222-4222-8222-222222222222.jsonl",
        {"type": "session_meta", "payload": {"id": "Exact-ID", "cwd": CWD + "/src"}},
        {"type": "turn_context", "payload": {"model": "codex-example", "effort": "high"}},
        *[
            {
                "type": "event_msg",
                "timestamp": f"2026-07-01T22:0{index}:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 4},
                        "total_token_usage": {"input_tokens": count},
                    },
                },
            }
            for index, count in enumerate([120, 8], 1)
        ],
    )
    _jsonl(
        root / "pi/project/2026-07-01T21-58-00.000Z_44444444-4444-4444-8444-444444444444.jsonl",
        {"type": "session", "version": 3, "id": "Pi-Exact", "cwd": CWD + "-sibling"},
        {
            "type": "thinking_level_change",
            "id": "thinking",
            "parentId": None,
            "thinkingLevel": "high",
        },
        {
            "type": "message",
            "id": "pi-before",
            "parentId": "thinking",
            "timestamp": "2026-07-01T22:01:00Z",
            "message": {
                "role": "assistant",
                "timestamp": 1782943140000,
                "responseModel": "pi-actual",
                "provider": "pi-provider",
                "providerThinkingLevel": "native-high",
                "usage": {"input": 5},
                "content": "SYNTHETIC_CONTENT_CANARY",
            },
        },
        {"type": "usage", "id": "pi-untimed", "usage": {"output": 7}},
    )
    return tuple(
        value
        for harness in ("claude", "codex", "pi")
        for value in ("--source", harness, "exclusive", str(root / harness))
    )


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ringleader", "usage", "daily", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )


def _json(result: subprocess.CompletedProcess[str], code: int = 0) -> dict:
    assert (result.returncode, result.stderr) == (code, "")
    return json.loads(result.stdout)


def test_real_cli_preserves_native_rows(tmp_path):
    sources = _build_native_sources(tmp_path)
    run = _run(*sources, *DAY_ARGS)
    daily = _json(run)
    assert (daily["version"], daily["kind"], daily["day"], daily["zone"]) == (
        1,
        "usage_daily",
        "2026-07-02",
        "Europe/Berlin",
    )
    assert daily["complete"] is True
    assert [(row["harness"], row["complete"]) for row in daily["coverage"]] == [
        ("claude", True),
        ("codex", True),
        ("pi", True),
    ]
    assert [
        (row["harness"], row["session_id"], row["tokens"]["input_tokens"])
        for row in daily["increments"]
    ] == [("claude", "Exact-ID", 0), ("codex", "Exact-ID", 4), ("codex", "Exact-ID", 4)]
    assert daily["increments"][0]["tokens"]["output_tokens"] is None
    observations = daily["observations"]
    assert [row["tokens"]["input_tokens"] for row in observations] == [120, 8]
    assert [row["native_field"] for row in observations] == ["codex_total_token_usage"] * 2
    assert [row["effort"] for row in observations] == ["high"] * 2
    assert (
        observations[0]["counter_series"]
        == observations[1]["counter_series"]
        == {
            "harness": "codex",
            "session_id": "Exact-ID",
            "source": observations[0]["source"],
            "scope": "reported_session_in_source",
        }
    )
    assert [
        (row["native_event_id"], row["timestamp_ms"], row["kind"]) for row in daily["unallocated"]
    ] == [
        ("pi-untimed", None, "incremental"),
    ]
    previous = _json(_run(*sources, "--day", "2026-07-01", "--zone", "Europe/Berlin"))
    [pi] = previous["increments"]
    assert pi["native_event_id"] == "pi-before"
    assert pi["record_timestamp_ms"] - pi["timestamp_ms"] == 120_000
    assert (pi["provider"], pi["model"], pi["effort"], pi["provider_effort"]) == (
        "pi-provider",
        "pi-actual",
        "high",
        "native-high",
    )
    assert "SYNTHETIC_CONTENT_CANARY" not in run.stdout


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ("--folder", ["claude"]),
        ("--tree", ["claude", "codex", "codex"]),
        ("--repo", ["claude", "codex", "codex"]),
    ],
)
def test_cli_filters_recorded_path_lexically(tmp_path, selector, expected):
    sources = _build_native_sources(tmp_path)
    daily = _json(_run(*sources, *DAY_ARGS, selector, CWD))
    assert daily["filter"] == {"kind": selector[2:], "path": CWD}
    assert [row["harness"] for row in daily["increments"]] == expected
    assert daily["unallocated"] == []
    empty = _json(_run(*sources, *DAY_ARGS, selector, CWD + "/missing"))
    assert (empty["complete"], empty["increments"], empty["observations"]) == (True, [], [])


def test_mixed_batch_passed_once_to_native_reader(tmp_path, monkeypatch, capsys):
    sources = _build_native_sources(tmp_path)
    mixed = tmp_path.resolve() / "unread"
    calls: list[tuple[UsageSource, ...]] = []
    real_read = daily_cli.read_usage

    def record(batch, *, exclude_file=None):
        calls.append(tuple(batch))
        assert exclude_file is not None
        return real_read(batch, exclude_file=exclude_file)

    monkeypatch.setattr(daily_cli, "read_usage", record)
    args = (*sources, "--source", "codex", "mixed_or_unknown", str(mixed), *DAY_ARGS)
    assert main(["usage", "daily", *args]) == 1
    assert len(calls) == 1
    assert [(source.agent, source.admission) for source in calls[0]] == [
        (agent, UsageAdmission.EXCLUSIVE) for agent in (Agent.CLAUDE, Agent.CODEX, Agent.PI)
    ] + [(Agent.CODEX, UsageAdmission.MIXED_OR_UNKNOWN)]
    document = _json(_run(*args), 1)
    assert document == json.loads(capsys.readouterr().out)
    assert (
        document["complete"],
        document["increments"],
        document["observations"],
        document["unallocated"],
    ) == (False, [], [], [])
    assert [row["diagnostics"][0]["code"] for row in document["coverage"]] == [
        "conflicting_admission",
        "conflicting_admission",
        "conflicting_admission",
        "mixed_or_unknown",
    ]


def test_exclusion_ids_skip_listed_sessions_and_echo_excluded_ids(tmp_path, capsys):
    sources = _build_native_sources(tmp_path)
    codex_id = "22222222-2222-4222-8222-222222222222"
    pi_id = "44444444-4444-4444-8444-444444444444"
    args = (
        *sources,
        *DAY_ARGS,
        "--exclude-id",
        "codex",
        codex_id,
        "--exclude-id",
        "pi",
        pi_id,
    )
    assert main(["usage", "daily", *args]) == 0
    document = _json(_run(*args), 0)
    assert document == json.loads(capsys.readouterr().out)
    assert document["complete"] is True
    assert document["excluded_sessions"] == 2
    assert document["excluded_ids"] == [
        {"harness": "codex", "session_id": codex_id},
        {"harness": "pi", "session_id": pi_id},
    ]
    assert [
        (row["harness"], row["complete"], row["excluded_sessions"]) for row in document["coverage"]
    ] == [
        ("claude", True, 0),
        ("codex", True, 1),
        ("pi", True, 1),
    ]
    assert [row["diagnostics"] for row in document["coverage"]] == [[], [], []]
    assert [row["harness"] for row in document["increments"]] == ["claude"]
    assert document["observations"] == []
    assert document["unallocated"] == []


def test_cli_retains_diagnostic_location_and_unsupported_source(tmp_path):
    root = tmp_path.resolve()
    malformed = root / "claude/project/11111111-1111-4111-8111-111111111111.jsonl"
    malformed.parent.mkdir(parents=True)
    malformed.write_text("not JSON\n", encoding="utf-8")
    result = _json(
        _run(
            *DAY_ARGS,
            "--source",
            "claude",
            "exclusive",
            str(root / "claude"),
            "--source",
            "droid",
            "exclusive",
            str(root / "unsupported"),
        ),
        1,
    )
    assert [row["diagnostics"] for row in result["coverage"]] == [
        [
            {"code": "malformed_record", "source": str(malformed), "record_line": 1},
            {"code": "missing_session_id", "source": str(malformed), "record_line": None},
        ],
        [{"code": "unsupported_harness", "source": None, "record_line": None}],
    ]


def test_cli_keeps_whole_session_outside_daily_totals_and_counts_unknown_scope(
    tmp_path, monkeypatch, capsys
):
    # The pinned reader emits no whole-session records; exercise the adapter with the public type.
    raw = UsageFact(
        session=SessionKey(Agent.CLAUDE, "Exact-Whole"),
        source=tmp_path / "synthetic.jsonl",
        record_line=5,
        timestamp_ms=0,
        record_timestamp_ms=None,
        kind=UsageKind.WHOLE_SESSION,
        counter_scope=None,
        native_field=UsageField.CLAUDE_MESSAGE_USAGE,
        native_event_id=None,
        counts=UsageCounts(input_tokens=42),
        cwd=None,
        model=None,
        provider=None,
        effort=None,
        provider_effort=None,
    )
    sources = _build_native_sources(tmp_path)
    real_read = daily_cli.read_usage

    def with_whole_session(batch, *, exclude_file=None):
        assert exclude_file is not None
        result = real_read(batch, exclude_file=exclude_file)
        return UsageRead(
            (*result.facts, raw, replace(raw, cwd=CWD)), result.coverage, result.complete
        )

    monkeypatch.setattr(daily_cli, "read_usage", with_whole_session)
    assert main(["usage", "daily", *sources, *DAY_ARGS, "--folder", CWD]) == 0
    daily = json.loads(capsys.readouterr().out)
    [whole] = daily["unallocated"]
    assert (whole["kind"], whole["timestamp_ms"], whole["tokens"]["input_tokens"]) == (
        "whole_session",
        0,
        42,
    )
    assert daily["unknown_folder_facts"] == 1


def test_yesterday_uses_zone_before_calendar_subtraction():
    zone, name = daily_cli._zone(None, "Europe/Berlin")
    assert name == "Europe/Berlin"
    assert daily_cli._day(None, datetime(2026, 7, 1, 22, 5, tzinfo=UTC), zone) == date(2026, 7, 1)


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--source", "pi", "exclusive", "relative"),
        ("--source", "pi", "/missing"),
        ("--source", "pi", "unknown", "/missing"),
        ("--source", "pi", "exclusive", "/missing", "--zone", "Not/AZone"),
        ("--source", "pi", "exclusive", "/missing", "--day", "20260702"),
    ],
)
def test_usage_errors_produce_no_document(args):
    result = _run(*args)
    assert result.returncode == 2
    assert "rl usage daily: error:" in result.stderr
    assert result.stdout == ""


def test_ringleader_codex_fork_drops_seed_increment_and_keeps_zero_baseline_observation(tmp_path):
    fixture = Path(__file__).parent / "fixtures" / "codex-0.179.0-ordinary.jsonl"
    source_id = "01a2b1fb-c2a9-73d3-ac54-6cd9713db1bb"
    fork_id = "6e4ad1f3-37c3-4f4a-af73-aa7f8e98f891"
    rows, offsets = codex_history.parse(fixture.read_bytes())
    history = codex_history.read(
        rows,
        offsets,
        source_id,
        codex_history.Destination("smoke", "ringleader-recorded-model"),
    )
    fork_rows = codex_history.written(
        history,
        {
            "id": fork_id,
            "timestamp": "2026-12-26T11:00:00Z",
            "cwd": CWD,
            "forked_from_id": source_id,
        },
    )
    codex_root = tmp_path.resolve() / "codex"
    rollout = (
        codex_root
        / "sessions"
        / "2026"
        / "12"
        / "26"
        / f"rollout-2026-12-26T11-00-00-{fork_id}.jsonl"
    )
    _jsonl(rollout, *fork_rows)
    args = (
        "--source",
        "codex",
        "exclusive",
        str(codex_root),
        "--day",
        "2026-12-26",
        "--zone",
        "UTC",
    )

    before = _json(_run(*args))
    assert (before["version"], before["complete"]) == (1, True)
    assert before["increments"] == []
    assert before["unallocated"] == []
    [baseline] = before["observations"]
    assert baseline["native_field"] == "codex_total_token_usage"
    assert (
        baseline["tokens"]["input_tokens"],
        baseline["tokens"]["output_tokens"],
        baseline["tokens"]["total_tokens"],
    ) == (0, 0, 0)

    real_call = {
        "type": "event_msg",
        "timestamp": "2026-12-26T12:00:00Z",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": 1200,
                    "cached_input_tokens": 200,
                    "output_tokens": 150,
                    "reasoning_output_tokens": 0,
                    "total_tokens": 1350,
                },
                "total_token_usage": {
                    "input_tokens": 1200,
                    "cached_input_tokens": 200,
                    "output_tokens": 150,
                    "reasoning_output_tokens": 0,
                    "total_tokens": 1350,
                },
            },
        },
    }
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(real_call) + "\n")

    after = _json(_run(*args))
    assert (after["version"], after["complete"]) == (1, True)
    [inc] = after["increments"]
    assert inc["native_field"] == "codex_last_token_usage"
    assert (inc["tokens"]["input_tokens"], inc["tokens"]["output_tokens"]) == (1200, 150)
    assert [
        (row["native_field"], row["tokens"]["input_tokens"], row["tokens"]["output_tokens"])
        for row in after["observations"]
    ] == [
        ("codex_total_token_usage", 0, 0),
        ("codex_total_token_usage", 1200, 150),
    ]


def test_daily_export_keeps_codex_call_without_total_token_usage(tmp_path):
    codex_root = tmp_path.resolve() / "codex"
    _jsonl(
        codex_root
        / "sessions/2026/07/01/rollout-2026-07-01T21-59-00-22222222-2222-4222-8222-222222222222.jsonl",
        {"type": "session_meta", "payload": {"id": "NoTotal", "cwd": CWD}},
        {
            "type": "event_msg",
            "timestamp": "2026-07-01T22:01:00Z",
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": {"input_tokens": 300, "output_tokens": 50}},
            },
        },
        {
            "type": "event_msg",
            "timestamp": "2026-07-01T22:02:00Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 400, "output_tokens": 60},
                    "total_token_usage": None,
                },
            },
        },
    )
    daily = _json(_run("--source", "codex", "exclusive", str(codex_root), *DAY_ARGS))
    assert [
        (row["tokens"]["input_tokens"], row["tokens"]["output_tokens"])
        for row in daily["increments"]
    ] == [(300, 50), (400, 60)]
