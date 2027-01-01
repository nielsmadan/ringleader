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
    UsageCode,
    UsageCounts,
    UsageCoverage,
    UsageDiagnostic,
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
    assert daily["day_complete"] is True
    assert daily["undated_gaps"] == 0
    assert daily["day_missing_usage"] == 0
    assert daily["undated_missing_usage"] == 0
    assert [
        (row["harness"], row["complete"], row["day_complete"]) for row in daily["coverage"]
    ] == [
        ("claude", True, True),
        ("codex", True, True),
        ("pi", True, True),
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
        document["day_complete"],
        document["undated_gaps"],
        document["increments"],
        document["observations"],
        document["unallocated"],
    ) == (False, False, 0, [], [], [])
    assert [(row["day_complete"], row["undated_gaps"]) for row in document["coverage"]] == [
        (False, 0)
    ] * 4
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


@pytest.mark.parametrize("totals", [False, True])
@pytest.mark.parametrize("pathless", [(1,), (3,), (1, 2), (0,)])
def test_daily_counts_excluded_subagents_and_parent_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    totals: bool,
    pathless: tuple[int, ...],
) -> None:
    parent = "11111111-1111-4111-8111-111111111111"
    args = ["usage", "daily", *DAY_ARGS]
    for index in range(len(pathless)):
        root = tmp_path.resolve() / str(index)
        root.mkdir()
        args.extend(["--source", "antigravity", "exclusive", str(root)])
    if totals:
        args.append("--totals")

    def read(sources: list[UsageSource], *, exclude_file: Path) -> UsageRead:
        reports = []
        for source, count in zip(sources, pathless, strict=True):
            brain = source.root / "brain" / parent
            database = source.root / "conversations" / f"{parent}.db"
            diagnostics = (
                UsageDiagnostic(UsageCode.EXCLUDED, brain, None, None),
                UsageDiagnostic(UsageCode.EXCLUDED, database, None, None),
                *(UsageDiagnostic(UsageCode.EXCLUDED, None, None, None) for _ in range(count)),
            )
            reports.append(UsageCoverage(source.agent, source.root, False, diagnostics))
        return UsageRead((), tuple(reports), False)

    monkeypatch.setattr(daily_cli, "read_usage", read)
    status = main(args)
    output = capsys.readouterr()
    assert parent not in output.out + output.err
    doc = json.loads(output.out)
    assert (status, doc["complete"], doc["day_complete"]) == (0, True, True)
    assert doc["excluded_sessions"] == 1 + sum(pathless)
    rows = doc["coverage"]
    assert all(row["complete"] and row["day_complete"] for row in rows)
    if totals:
        [row] = rows
        assert row["excluded_sessions"] == 1 + sum(pathless)
        assert (row["reason"], row["gaps"]) == (None, {})
    else:
        assert [row["excluded_sessions"] for row in rows] == [1 + n for n in pathless]
        assert [row["diagnostics"] for row in rows] == [[] for _ in pathless]


@pytest.mark.parametrize("totals", [False, True])
@pytest.mark.parametrize(
    ("admission", "code"),
    [("excluded", UsageCode.EXCLUDED), ("exclusive", UsageCode.SOURCE_CHANGED)],
)
def test_daily_pathless_gap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    totals: bool,
    admission: str,
    code: UsageCode,
) -> None:
    def read(sources: list[UsageSource], *, exclude_file: Path) -> UsageRead:
        [source] = sources
        diagnostic = UsageDiagnostic(code, None, None, None)
        report = UsageCoverage(source.agent, source.root, False, (diagnostic,))
        return UsageRead((), (report,), False)

    monkeypatch.setattr(daily_cli, "read_usage", read)
    args = [
        "usage",
        "daily",
        *DAY_ARGS,
        "--source",
        "antigravity",
        admission,
        str(tmp_path.resolve()),
    ]
    if totals:
        args.append("--totals")
    assert main(args) == 1
    doc = json.loads(capsys.readouterr().out)
    assert (doc["complete"], doc["day_complete"], doc["excluded_sessions"]) == (False, False, 0)
    [row] = doc["coverage"]
    if totals:
        assert (row["reason"], row["gaps"]) == (code.value, {code.value: 1})
    else:
        assert row["diagnostics"][0]["code"] == code.value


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
            {
                "code": "malformed_record",
                "source": str(malformed),
                "record_line": 1,
                "record_timestamp_ms": None,
            },
            {
                "code": "missing_session_id",
                "source": str(malformed),
                "record_line": None,
                "record_timestamp_ms": None,
            },
        ],
        [
            {
                "code": "unsupported_harness",
                "source": None,
                "record_line": None,
                "record_timestamp_ms": None,
            }
        ],
    ]
    assert result["complete"] is False
    assert result["day_complete"] is False
    assert result["undated_gaps"] == 2
    assert result["day_missing_usage"] == 0
    assert result["undated_missing_usage"] == 0
    assert [
        (row["harness"], row["day_complete"], row["undated_gaps"]) for row in result["coverage"]
    ] == [
        ("claude", True, 2),
        ("droid", False, 0),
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


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


def test_day_complete_old_gap_on_day_gap_and_non_utc_midnight(tmp_path):
    root = tmp_path.resolve() / "claude"
    sid = "11111111-1111-4111-8111-111111111111"
    transcript = root / "project" / f"{sid}.jsonl"
    # 2026-07-01T21:59:59Z is 2026-07-01 23:59:59+02:00 (July 1 in Europe/Berlin).
    # 2026-07-01T22:00:00Z is 2026-07-02 00:00:00+02:00 (July 2 in Europe/Berlin).
    _jsonl(
        transcript,
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-06-15T12:00:00Z",
            "message": {"id": "old-bad", "usage": "not-an-object"},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-01T21:59:59Z",
            "message": {"id": "before-midnight-bad", "usage": "not-an-object"},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {"id": "ok-day2", "usage": {"input_tokens": 10}},
        },
    )
    src = ("--source", "claude", "exclusive", str(root))

    # Asking for 2026-07-02: both gaps landed before Berlin midnight -> day_complete True!
    day2 = _json(_run(*src, "--day", "2026-07-02", "--zone", "Europe/Berlin"), 1)
    assert day2["complete"] is False
    assert day2["day_complete"] is True
    assert day2["undated_gaps"] == 0
    assert day2["day_missing_usage"] == 0
    assert day2["undated_missing_usage"] == 0
    assert day2["coverage"][0]["day_complete"] is True
    assert day2["coverage"][0]["undated_gaps"] == 0
    assert [d["record_timestamp_ms"] for d in day2["coverage"][0]["diagnostics"]] == [
        _ms("2026-06-15T12:00:00+00:00"),
        _ms("2026-07-01T21:59:59+00:00"),
    ]

    # Asking for 2026-07-01 in Berlin: 21:59:59Z lands on July 1 -> day_complete False.
    day1 = _json(_run(*src, "--day", "2026-07-01", "--zone", "Europe/Berlin"), 1)
    assert day1["complete"] is False
    assert day1["day_complete"] is False
    assert day1["undated_gaps"] == 0
    assert day1["coverage"][0]["day_complete"] is False

    # Replace with a single gap at 2026-07-01T22:00:00Z (midnight in Berlin = July 2, still July 1 in UTC).
    _jsonl(
        transcript,
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-01T22:00:00Z",
            "message": {"id": "at-berlin-midnight-bad", "usage": "not-an-object"},
        },
    )
    berlin_day2 = _json(_run(*src, "--day", "2026-07-02", "--zone", "Europe/Berlin"), 1)
    berlin_day1 = _json(_run(*src, "--day", "2026-07-01", "--zone", "Europe/Berlin"), 1)
    utc_day2 = _json(_run(*src, "--day", "2026-07-02", "--zone", "UTC"), 1)
    utc_day1 = _json(_run(*src, "--day", "2026-07-01", "--zone", "UTC"), 1)
    assert (berlin_day2["day_complete"], berlin_day2["coverage"][0]["day_complete"]) == (
        False,
        False,
    )
    assert (berlin_day1["day_complete"], berlin_day1["coverage"][0]["day_complete"]) == (True, True)
    assert (utc_day2["day_complete"], utc_day2["coverage"][0]["day_complete"]) == (True, True)
    assert (utc_day1["day_complete"], utc_day1["coverage"][0]["day_complete"]) == (False, False)


def test_undated_gap_keeps_day_complete_and_counts_undated_gaps(tmp_path):
    root = tmp_path.resolve() / "claude"
    sid = "11111111-1111-4111-8111-111111111111"
    transcript = root / "project" / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": sid,
                "timestamp": "2026-07-02T10:00:00Z",
                "message": {"id": "ok", "usage": {"input_tokens": 3}},
            }
        )
        + "\n{broken\n",
        encoding="utf-8",
    )
    doc = _json(_run("--source", "claude", "exclusive", str(root), *DAY_ARGS), 1)
    assert doc["complete"] is False
    assert doc["day_complete"] is True
    assert doc["undated_gaps"] == 1
    assert doc["day_missing_usage"] == 0
    assert doc["undated_missing_usage"] == 0
    assert doc["coverage"][0]["day_complete"] is True
    assert doc["coverage"][0]["undated_gaps"] == 1
    assert doc["coverage"][0]["diagnostics"] == [
        {
            "code": "malformed_record",
            "source": str(transcript),
            "record_line": 2,
            "record_timestamp_ms": None,
        }
    ]


def test_missing_usage_on_day_other_day_and_undated_sums_across_sources(tmp_path):
    root = tmp_path.resolve()
    claude_root = root / "claude"
    pi_root = root / "pi"
    sid = "11111111-1111-4111-8111-111111111111"
    pi_sid = "22222222-2222-4222-8222-222222222222"
    transcript = claude_root / "project" / f"{sid}.jsonl"
    _jsonl(
        transcript,
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-02T09:00:00Z",
            "message": {"id": "ok", "usage": {"input_tokens": 5}},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {"id": "missing-today", "usage": None},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-01T10:00:00Z",
            "message": {"id": "missing-yesterday", "usage": None},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "message": {"id": "missing-undated", "usage": None},
        },
    )
    pi_file = pi_root / "project" / f"2026-07-02T10-00-00.000Z_{pi_sid}.jsonl"
    pi_file.parent.mkdir(parents=True, exist_ok=True)
    pi_file.write_text(
        "".join(
            json.dumps(r) + "\n"
            for r in (
                {"type": "session", "version": 3, "id": pi_sid},
                {
                    "type": "message",
                    "id": "p-miss-day",
                    "timestamp": "2026-07-02T11:00:00Z",
                    "message": {"role": "assistant", "usage": None},
                },
                {
                    "type": "message",
                    "id": "p-miss-undated",
                    "message": {"role": "assistant", "usage": None},
                },
            )
        )
        + "{bad json\n",
        encoding="utf-8",
    )
    # Also add an undated malformed line in claude so both sources have non-zero undated_gaps.
    with transcript.open("a", encoding="utf-8") as stream:
        stream.write("{broken\n")

    doc = _json(
        _run(
            "--source",
            "claude",
            "exclusive",
            str(claude_root),
            "--source",
            "pi",
            "exclusive",
            str(pi_root),
            *DAY_ARGS,
        ),
        1,
    )
    assert doc["complete"] is False
    assert doc["day_complete"] is True
    assert doc["undated_gaps"] == 2
    assert doc["day_missing_usage"] == 2
    assert doc["undated_missing_usage"] == 2
    assert [
        (
            row["harness"],
            row["complete"],
            row["day_complete"],
            row["undated_gaps"],
            row["day_missing_usage"],
            row["undated_missing_usage"],
        )
        for row in doc["coverage"]
    ] == [
        ("claude", False, True, 1, 1, 1),
        ("pi", False, True, 1, 1, 1),
    ]
    assert [
        (d["code"], d["record_line"], d["record_timestamp_ms"])
        for d in doc["coverage"][0]["diagnostics"]
    ] == [
        ("missing_usage", 2, _ms("2026-07-02T10:00:00+00:00")),
        ("missing_usage", 3, _ms("2026-07-01T10:00:00+00:00")),
        ("missing_usage", 4, None),
        ("malformed_record", 5, None),
    ]


def test_unreadable_or_missing_root_and_empty_store_roots_mark_day_incomplete(tmp_path):
    root = tmp_path.resolve()
    missing_claude = root / "missing-claude"
    unreadable_pi = root / "unreadable-pi"
    unreadable_pi.mkdir()
    empty_codex = root / "empty-codex"
    empty_codex.mkdir()
    empty_agy = root / "empty-agy"
    empty_agy.mkdir()
    codex_bad_archive = root / "codex-bad-archive"
    (codex_bad_archive / "sessions").mkdir(parents=True)
    bad_archive = codex_bad_archive / "archived_sessions"
    bad_archive.mkdir()
    claude_bad_subdir = root / "claude-bad-subdir"
    bad_proj = claude_bad_subdir / "proj"
    bad_proj.mkdir(parents=True)

    unreadable_pi.chmod(0o000)
    bad_archive.chmod(0o000)
    bad_proj.chmod(0o000)
    try:
        doc = _json(
            _run(
                "--source",
                "claude",
                "exclusive",
                str(missing_claude),
                "--source",
                "pi",
                "exclusive",
                str(unreadable_pi),
                "--source",
                "codex",
                "exclusive",
                str(empty_codex),
                "--source",
                "antigravity",
                "exclusive",
                str(empty_agy),
                "--source",
                "codex",
                "exclusive",
                str(codex_bad_archive),
                "--source",
                "claude",
                "exclusive",
                str(claude_bad_subdir),
                *DAY_ARGS,
            ),
            1,
        )
    finally:
        unreadable_pi.chmod(0o700)
        bad_archive.chmod(0o700)
        bad_proj.chmod(0o700)

    assert doc["complete"] is False
    assert doc["day_complete"] is False
    assert doc["undated_gaps"] == 1
    assert [
        (
            row["harness"],
            row["day_complete"],
            row["undated_gaps"],
            [(d["code"], d["source"]) for d in row["diagnostics"]],
        )
        for row in doc["coverage"]
    ] == [
        ("claude", False, 0, [("source_unavailable", str(missing_claude))]),
        ("pi", False, 0, [("source_unavailable", str(unreadable_pi))]),
        ("codex", False, 0, [("source_unavailable", str(empty_codex / "sessions"))]),
        ("antigravity", False, 0, [("source_unavailable", str(empty_agy / "brain"))]),
        ("codex", False, 0, [("source_unavailable", str(bad_archive))]),
        ("claude", True, 1, [("source_unavailable", str(bad_proj))]),
    ]


def test_parent_session_id_across_agents_and_forks(tmp_path):
    root = tmp_path.resolve()
    claude_parent = "11111111-1111-4111-8111-111111111111"
    codex_parent = "22222222-2222-4222-8222-222222222222"
    codex_child = "22222222-2222-4222-8222-222222222223"
    codex_fork = "22222222-2222-4222-8222-222222222224"
    pi_parent = "33333333-3333-4333-8333-333333333331"
    pi_child = "33333333-3333-4333-8333-333333333332"
    pi_fork = "33333333-3333-4333-8333-333333333333"
    agy_id = "44444444-4444-4444-8444-444444444444"

    def codex_token_event(ts: str, tokens: int) -> dict:
        return {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": tokens},
                    "total_token_usage": {"input_tokens": tokens},
                },
            },
        }

    def pi_msg(event_id: str, ts: str, tokens: int) -> dict:
        return {
            "type": "message",
            "id": event_id,
            "timestamp": ts,
            "message": {
                "role": "assistant",
                "timestamp": _ms(ts.replace("Z", "+00:00")),
                "usage": {"input": tokens},
            },
        }

    _jsonl(
        root / "claude/proj" / f"{claude_parent}.jsonl",
        {
            "type": "assistant",
            "sessionId": claude_parent,
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {"id": "c-main", "usage": {"input_tokens": 10}},
        },
    )
    _jsonl(
        root / "claude/proj" / claude_parent / "subagents/agent-a1b2c3.jsonl",
        {
            "type": "assistant",
            "agentId": "a1b2c3",
            "sessionId": claude_parent,
            "isSidechain": True,
            "timestamp": "2026-07-02T10:01:00Z",
            "message": {"id": "c-sub", "usage": {"input_tokens": 20}},
        },
    )
    _jsonl(
        root / "codex/sessions/2026/07/02" / f"rollout-2026-07-02T10-00-00-{codex_parent}.jsonl",
        {"type": "session_meta", "payload": {"id": codex_parent}},
        codex_token_event("2026-07-02T10:00:00Z", 30),
    )
    _jsonl(
        root / "codex/sessions/2026/07/02" / f"rollout-2026-07-02T10-01-00-{codex_child}.jsonl",
        {
            "type": "session_meta",
            "payload": {
                "id": codex_child,
                "parent_thread_id": codex_parent,
                "session_id": codex_parent,
            },
        },
        codex_token_event("2026-07-02T10:01:00Z", 40),
    )
    _jsonl(
        root / "codex/sessions/2026/07/02" / f"rollout-2026-07-02T10-02-00-{codex_fork}.jsonl",
        {"type": "session_meta", "payload": {"id": codex_fork, "forked_from_id": codex_parent}},
        codex_token_event("2026-07-02T10:02:00Z", 50),
    )
    _jsonl(
        root / "pi/proj" / f"2026-07-02T10-00-00.000Z_{pi_parent}.jsonl",
        {"type": "session", "version": 3, "id": pi_parent},
        pi_msg("p-main", "2026-07-02T10:00:00Z", 60),
    )
    _jsonl(
        root / "pi/proj/subagents" / f"2026-07-02T10-01-00.000Z_{pi_child}.jsonl",
        {
            "type": "session",
            "version": 3,
            "id": pi_child,
            "isSubagent": True,
            "parentSessionId": pi_parent,
        },
        pi_msg("p-sub", "2026-07-02T10:01:00Z", 70),
        {"type": "usage", "id": "p-sub-untimed", "usage": {"output": 7}},
    )
    _jsonl(
        root / "pi/proj" / f"2026-07-02T10-02-00.000Z_{pi_fork}.jsonl",
        {"type": "session", "version": 3, "id": pi_fork, "parentSession": pi_parent},
        pi_msg("p-fork", "2026-07-02T10:02:00Z", 80),
    )
    _jsonl(
        root / "antigravity/brain" / agy_id / ".system_generated/logs/transcript_full.jsonl",
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-07-02T10:00:00Z",
            "input_tokens": 90,
        },
    )

    doc = _json(
        _run(
            "--source",
            "claude",
            "exclusive",
            str(root / "claude"),
            "--source",
            "codex",
            "exclusive",
            str(root / "codex"),
            "--source",
            "pi",
            "exclusive",
            str(root / "pi"),
            "--source",
            "antigravity",
            "exclusive",
            str(root / "antigravity"),
            *DAY_ARGS,
        )
    )
    assert doc["complete"] is True
    assert doc["day_complete"] is True
    assert {
        (row["harness"], row["session_id"]): (row["parent_session_id"], row["root_session_id"])
        for row in doc["increments"]
    } == {
        ("claude", claude_parent): (None, None),
        ("claude", "a1b2c3"): (claude_parent, claude_parent),
        ("codex", codex_parent): (None, None),
        ("codex", codex_child): (codex_parent, codex_parent),
        ("codex", codex_fork): (None, None),
        ("pi", pi_parent): (None, None),
        ("pi", pi_child): (pi_parent, pi_parent),
        ("pi", pi_fork): (None, None),
        ("antigravity", agy_id): (None, None),
    }
    assert {
        row["session_id"]: (row["parent_session_id"], row["root_session_id"])
        for row in doc["observations"]
    } == {
        codex_parent: (None, None),
        codex_child: (codex_parent, codex_parent),
        codex_fork: (None, None),
    }
    assert [
        (row["session_id"], row["parent_session_id"], row["root_session_id"])
        for row in doc["unallocated"]
    ] == [(pi_child, pi_parent, pi_parent)]


def test_usage_code_classification_covers_every_slugline_code():
    whole = daily_cli._WHOLE_SOURCE_CODES
    gaps = daily_cli._READING_GAP_CODES
    missing = {UsageCode.MISSING_USAGE}
    assert whole.isdisjoint(gaps)
    assert whole.isdisjoint(missing)
    assert gaps.isdisjoint(missing)
    assert whole | gaps | missing == set(UsageCode)


@pytest.mark.parametrize("totals", [False, True])
@pytest.mark.parametrize("other_facts", [False, True])
@pytest.mark.parametrize("code", [UsageCode.SOURCE_CHANGED, UsageCode.SOURCE_UNAVAILABLE])
def test_dropped_file_makes_day_incomplete(
    tmp_path, monkeypatch, capsys, totals, other_facts, code
):
    root = tmp_path.resolve() / "claude"
    path = root / "project" / "11111111-1111-4111-8111-111111111111.jsonl"
    path.parent.mkdir(parents=True)
    if code == UsageCode.SOURCE_CHANGED:
        path.write_text("", encoding="utf-8")
    if other_facts:
        _jsonl(
            root / "project" / "22222222-2222-4222-8222-222222222222.jsonl",
            {
                "type": "assistant",
                "sessionId": "22222222-2222-4222-8222-222222222222",
                "timestamp": "2026-07-02T10:00:00Z",
                "message": {"id": "ok", "model": "synthetic", "usage": {"input_tokens": 3}},
            },
        )
    real_read = daily_cli.read_usage

    def dropped(sources, *, exclude_file=None):
        result = real_read(sources, exclude_file=exclude_file)
        diagnostic = UsageDiagnostic(code, path, None, None)
        coverage = replace(result.coverage[0], complete=False, diagnostics=(diagnostic,))
        return replace(result, complete=False, coverage=(coverage, *result.coverage[1:]))

    monkeypatch.setattr(daily_cli, "read_usage", dropped)
    args = ["usage", "daily", "--source", "claude", "exclusive", str(root), *DAY_ARGS]
    if totals:
        args.append("--totals")
    assert main(args) == 1
    doc = json.loads(capsys.readouterr().out)
    row = doc["coverage"][0]
    assert (doc["version"], doc["complete"], doc["day_complete"]) == (1, False, False)
    assert (row["complete"], row["day_complete"], row["undated_gaps"]) == (False, False, 1)
    if totals:
        assert (row["reason"], row["gaps"]) == (code.value, {code.value: 1})
    else:
        assert (doc["undated_gaps"], row["diagnostics"][0]["code"]) == (1, code.value)


def test_unavailable_excluded_path_is_not_probed(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo

    from ringleader.exclusions import Exclusions

    root = tmp_path.resolve() / "claude"
    path = root / "project" / "11111111-1111-4111-8111-111111111111.jsonl"
    source = UsageSource(Agent.CLAUDE, root, UsageAdmission.EXCLUSIVE)
    diagnostic = UsageDiagnostic(UsageCode.SOURCE_UNAVAILABLE, path, None, None)
    exclusions = Exclusions(sessions=(("claude", path.stem),))
    real_stat = Path.stat

    def guarded_stat(self, *args, **kwargs):
        assert self != path
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", guarded_stat)
    coverage = daily_cli._classify_diagnostics(
        source,
        [diagnostic],
        complete=False,
        day=date(2026, 7, 2),
        zone=ZoneInfo("UTC"),
        excluded=(exclusions, frozenset()),
    )
    assert (coverage.day_complete, coverage.undated_gaps) == (True, 1)


def test_unavailable_existing_session_keeps_day_complete(tmp_path):
    from zoneinfo import ZoneInfo

    from ringleader.exclusions import Exclusions

    root = tmp_path.resolve() / "claude"
    path = root / "project" / "11111111-1111-4111-8111-111111111111.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("", encoding="utf-8")
    coverage = daily_cli._classify_diagnostics(
        UsageSource(Agent.CLAUDE, root, UsageAdmission.EXCLUSIVE),
        [UsageDiagnostic(UsageCode.SOURCE_UNAVAILABLE, path, None, None)],
        complete=False,
        day=date(2026, 7, 2),
        zone=ZoneInfo("UTC"),
        excluded=(Exclusions(), frozenset()),
    )
    assert (coverage.day_complete, coverage.undated_gaps) == (True, 1)


def test_undated_damaged_line_in_the_totals_form(tmp_path):
    root = tmp_path.resolve() / "claude"
    path = root / "project" / "11111111-1111-4111-8111-111111111111.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": path.stem,
                "timestamp": "2026-07-02T10:00:00Z",
                "message": {"id": "ok", "usage": {"input_tokens": 3}},
            }
        )
        + "\n{broken\n",
        encoding="utf-8",
    )
    doc = _json(_run("--source", "claude", "exclusive", str(root), *DAY_ARGS, "--totals"), 1)
    assert (doc["day_complete"], doc["coverage"][0]["day_complete"]) == (True, True)
    assert doc["coverage"][0]["undated_gaps"] == 1


def test_other_harness_exclusion_does_not_hide_missing_file(tmp_path):
    from zoneinfo import ZoneInfo

    from ringleader.exclusions import Exclusions

    root = tmp_path.resolve() / "claude"
    path = root / "project" / "11111111-1111-4111-8111-111111111111.jsonl"
    coverage = daily_cli._classify_diagnostics(
        UsageSource(Agent.CLAUDE, root, UsageAdmission.EXCLUSIVE),
        [UsageDiagnostic(UsageCode.SOURCE_UNAVAILABLE, path, None, None)],
        complete=False,
        day=date(2026, 7, 2),
        zone=ZoneInfo("UTC"),
        excluded=(Exclusions(sessions=(("codex", path.stem),)), frozenset()),
    )
    assert (coverage.day_complete, coverage.undated_gaps) == (False, 1)


@pytest.mark.parametrize("relative", ["run-1/agent-a1.jsonl", "step.jsonl"])
def test_missing_workflow_file_makes_day_incomplete(tmp_path, relative):
    from zoneinfo import ZoneInfo

    from ringleader.exclusions import Exclusions

    root = tmp_path.resolve() / "claude"
    session = root / "project" / "11111111-1111-4111-8111-111111111111"
    path = session / "subagents/workflows" / relative
    coverage = daily_cli._classify_diagnostics(
        UsageSource(Agent.CLAUDE, root, UsageAdmission.EXCLUSIVE),
        [UsageDiagnostic(UsageCode.SOURCE_UNAVAILABLE, path, None, None)],
        complete=False,
        day=date(2026, 7, 2),
        zone=ZoneInfo("UTC"),
        excluded=(Exclusions(), frozenset()),
    )
    assert (coverage.day_complete, coverage.undated_gaps) == (False, 1)


@pytest.mark.parametrize(
    ("folder", "vanished", "complete"),
    [
        ("sessions/worker-" + "a" * 32 + "/2026/07/02", False, False),
        ("sessions/worker-" + "a" * 32 + "/2026/07/02", True, False),
        ("sessions/worker-" + "A" * 32 + "/2026/07/02", False, True),
        ("sessions/worker-" + "a" * 31 + "/2026/07/02", False, True),
        ("sessions/worker-" + "a" * 32 + "/extra/2026/07/02", False, True),
        ("sessions/worker-" + "a" * 32, False, True),
        ("sessions/worker-" + "a" * 32 + "/2026/07/xx", False, True),
        ("archived_sessions/worker-" + "a" * 32, False, False),
        ("archived_sessions/worker-" + "A" * 32, False, True),
        ("archived_sessions/worker-" + "a" * 32 + "/2026/07/02", False, True),
    ],
    ids=[
        "worker",
        "vanished-worker",
        "uppercase",
        "short",
        "deeper",
        "undated",
        "not-a-date",
        "archived",
        "archived-uppercase",
        "archived-dated",
    ],
)
def test_missing_codex_session_file_marks_only_supported_folders_incomplete(
    tmp_path, folder, vanished, complete
):
    from zoneinfo import ZoneInfo

    from ringleader.exclusions import Exclusions

    root = tmp_path.resolve() / "codex"
    path = root / folder / "rollout-2026-07-02T10-00-00-11111111-1111-4111-8111-111111111111.jsonl"
    path.parent.mkdir(parents=True)
    if vanished:
        (root / "sessions").rename(tmp_path / "vanished-sessions")
    coverage = daily_cli._classify_diagnostics(
        UsageSource(Agent.CODEX, root, UsageAdmission.EXCLUSIVE),
        [UsageDiagnostic(UsageCode.SOURCE_UNAVAILABLE, path, None, None)],
        complete=False,
        day=date(2026, 7, 2),
        zone=ZoneInfo("UTC"),
        excluded=(Exclusions(), frozenset()),
    )
    assert (coverage.day_complete, coverage.undated_gaps) == (complete, 1)


@pytest.mark.parametrize(
    "name",
    [
        "rollout-bad.jsonl",
        "rollout-\uff12026-07-02T10-00-00-11111111-1111-4111-8111-111111111111.jsonl",
    ],
    ids=["no-thread-id", "non-ascii-digit"],
)
def test_codex_worker_file_needs_a_native_rollout_name(tmp_path, name):
    source = UsageSource(Agent.CODEX, tmp_path, UsageAdmission.EXCLUSIVE)
    path = tmp_path / "sessions" / ("worker-" + "a" * 32) / "2026/07/02" / name
    assert not daily_cli._is_session_file(source, path)


@pytest.mark.parametrize(
    ("store", "dated"),
    [("sessions", "2026/07/02"), ("archived_sessions", "")],
    ids=["live", "archived"],
)
def test_codex_worker_symlink_is_outside_daily_scan(tmp_path, store, dated):
    root = tmp_path / "codex"
    target = tmp_path / "elsewhere"
    target.mkdir()
    folder = root / store / ("worker-" + "a" * 32)
    folder.parent.mkdir(parents=True)
    folder.symlink_to(target, target_is_directory=True)
    path = folder / dated / "rollout-2026-07-02T10-00-00-11111111-1111-4111-8111-111111111111.jsonl"

    source = UsageSource(Agent.CODEX, root, UsageAdmission.EXCLUSIVE)
    assert not daily_cli._is_session_file(source, path)
