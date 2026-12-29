from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from ringleader.portability import codex_history
from ringleader.usage import daily_cli
from ringleader.usage.daily_cli import Scope
from ringleader.usage.daily_totals import (
    _CODEX_CUMULATIVE_FIELDS,
    _INCREMENT_FIELDS,
    _TOKEN_SIGNATURE_KEYS,
    REASON_PRIORITY,
    HarnessCoverage,
    SessionModelTotal,
    SourceCoverageInput,
    count_day,
)
from ringleader.usage.export_core import DayFacts, UsageFact
from slugline import Agent, SessionKey
from slugline.usage import (
    UsageCode,
    UsageCounts,
    UsageField,
    UsageKind,
)
from slugline.usage import UsageFact as NativeFact

import cleanup_world as world
from cleanup_world import rl

BERLIN = ZoneInfo("Europe/Berlin")
DAY_ARGS = ("--day", "2026-07-02", "--zone", "Europe/Berlin")
CWD = "/synthetic/checkout"


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


def _jsonl(path: Path, *records: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ringleader", "usage", "daily", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )


def _json(result: subprocess.CompletedProcess[str], code: int = 0) -> dict[str, Any]:
    assert (result.returncode, result.stderr) == (code, "")
    loaded: dict[str, Any] = json.loads(result.stdout)
    return loaded


def test_claude_streaming_answer_matches_local_usage(tmp_path, monkeypatch, capsys):
    from test_usage_claude import _assistant, _write

    projects = tmp_path.resolve() / "projects"
    for session in ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"):
        rows = [dict(_assistant("m", "r", out=out), sessionId=session) for out in (2, 10, 37)]
        _write(projects, "project", session, rows)

    daily = _json(
        _run(
            "--source",
            "claude",
            "exclusive",
            str(projects),
            "--day",
            "2026-08-17",
            "--zone",
            "UTC",
            "--totals",
        )
    )
    (answer,) = daily["totals"]
    assert (answer["requests"], answer["output"]) == (1, 37)
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(projects))
    code, out, err = rl(capsys, "usage", "local", "--source", "claude", "--all", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out)["total_tokens"] == sum(
        answer[k] for k in ("input", "output", "cache_read", "cache_write")
    )


def test_slugline_usage_contracts_are_pinned_in_daily_totals() -> None:
    slugline_codes = {code.value for code in UsageCode}
    assert slugline_codes <= set(REASON_PRIORITY)

    known_fields = set(_CODEX_CUMULATIVE_FIELDS).union(*_INCREMENT_FIELDS.values())
    assert {field.value for field in UsageField} == known_fields

    counts_fields = {f.name for f in dataclasses.fields(UsageCounts)}
    assert set(_TOKEN_SIGNATURE_KEYS) == counts_fields


def test_codex_dedup_cached_input_identical_turns_and_never_adds_cumulative() -> None:
    day = date(2026, 3, 29)
    ts1 = _ms("2026-03-29T00:30:00+01:00")
    ts1_repeat = _ms("2026-03-29T00:30:01+01:00")
    ts2 = _ms("2026-03-29T23:30:00+02:00")
    ts3 = _ms("2026-03-29T23:31:00+02:00")
    src = Path("/synthetic/codex/sessions/2026/03/29/rollout-a.jsonl")
    src_copy = Path("/synthetic/codex/archived_sessions/rollout-a.jsonl")

    t1_tokens = {
        "input_tokens": 1000,
        "output_tokens": 110,
        "cache_read_input_tokens": 200,
        "cache_write_input_tokens": None,
        "reasoning_output_tokens": 40,
        "total_tokens": 1110,
    }
    obs1 = {"input_tokens": 1000, "output_tokens": 110, "cache_read_input_tokens": 200}
    # Turn 2 has the exact same last_token_usage as turn 1, distinguished ONLY by total_token_usage.
    obs2 = {"input_tokens": 2000, "output_tokens": 220, "cache_read_input_tokens": 400}
    t3_tokens = {
        "input_tokens": 500,
        "output_tokens": 50,
        "cache_read_input_tokens": 500,  # cache_read == input_tokens -> 0 uncached input
        "cache_write_input_tokens": 0,
        "reasoning_output_tokens": 10,
        "total_tokens": 550,
    }
    obs3 = {"input_tokens": 2500, "output_tokens": 270, "cache_read_input_tokens": 900}

    facts = DayFacts(
        increments=(
            UsageFact(
                "codex",
                "codex-s1",
                "incremental",
                t1_tokens,
                timestamp_ms=ts1,
                model="gpt-6.3-astra",
                source=src,
                record_line=5,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "incremental",
                t1_tokens,
                timestamp_ms=ts1_repeat,
                model="gpt-6.3-astra",
                source=src,
                record_line=6,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "incremental",
                t1_tokens,
                timestamp_ms=ts1,
                model="gpt-6.3-astra",
                source=src_copy,
                record_line=5,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "incremental",
                t1_tokens,
                timestamp_ms=ts2,
                model="gpt-6.3-astra",
                source=src,
                record_line=10,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "incremental",
                t3_tokens,
                timestamp_ms=ts3,
                model="gpt-6.3-astra",
                source=src,
                record_line=15,
                native_field="codex_last_token_usage",
            ),
        ),
        observations=(
            UsageFact(
                "codex",
                "codex-s1",
                "cumulative",
                obs1,
                timestamp_ms=ts1,
                source=src,
                record_line=5,
                native_field="codex_total_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "cumulative",
                obs1,
                timestamp_ms=ts1_repeat,
                source=src,
                record_line=6,
                native_field="codex_total_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "cumulative",
                obs1,
                timestamp_ms=ts1,
                source=src_copy,
                record_line=5,
                native_field="codex_total_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "cumulative",
                obs2,
                timestamp_ms=ts2,
                source=src,
                record_line=10,
                native_field="codex_total_token_usage",
            ),
            UsageFact(
                "codex",
                "codex-s1",
                "cumulative",
                obs3,
                timestamp_ms=ts3,
                source=src,
                record_line=15,
                native_field="codex_total_token_usage",
            ),
        ),
        unallocated=(),
    )

    excluded = frozenset({("codex", "session", "e1"), ("codex", "session", "e2")})
    result = count_day(
        facts,
        [SourceCoverageInput(harness="codex", excluded_keys=excluded)],
        day=day,
        zone=BERLIN,
    )
    assert result.complete is True
    assert result.day_complete is True
    assert result.coverage == (
        HarnessCoverage(
            harness="codex",
            complete=True,
            reason=None,
            day_complete=True,
            undated_gaps=0,
            day_missing_usage=0,
            undated_missing_usage=0,
            excluded_sessions=2,
            gaps={},
        ),
    )
    assert result.totals == (
        SessionModelTotal(
            harness="codex",
            session_id="codex-s1",
            parent_session_id=None,
            root_session_id=None,
            model="gpt-6.3-astra",
            input=1600,
            output=270,
            cache_read=900,
            cache_write=0,
            requests=3,
            cost=pytest.approx(0.02396),
            cost_partial=False,
        ),
    )


def test_claude_streaming_and_fork_dedup_handles_unsorted_inputs() -> None:
    day = date(2026, 3, 29)
    ts = _ms("2026-03-29T12:00:00+02:00")
    # Deliberately out of order: b.jsonl before a.jsonl, line 3 before line 2.
    facts = DayFacts(
        increments=(
            UsageFact(
                "claude",
                "cl-fork",
                "incremental",
                {"input_tokens": 100, "output_tokens": 999, "cache_read_input_tokens": 40},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=Path("/synthetic/claude/b.jsonl"),
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg_1",
            ),
            UsageFact(
                "claude",
                "cl-1",
                "incremental",
                {
                    "input_tokens": 100,
                    "output_tokens": 55,
                    "cache_read_input_tokens": 40,
                    "cache_write_input_tokens": 20,
                },
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=Path("/synthetic/claude/a.jsonl"),
                record_line=3,
                native_field="claude_message_usage",
                native_event_id="msg_1",
            ),
            UsageFact(
                "claude",
                "cl-1",
                "incremental",
                {
                    "input_tokens": 100,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 40,
                    "cache_write_input_tokens": 20,
                    "cache_write_5m_input_tokens": 15,
                    "cache_write_1h_input_tokens": 5,
                },
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=Path("/synthetic/claude/a.jsonl"),
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg_1",
            ),
        ),
        observations=(),
        unallocated=(),
    )
    result = count_day(
        facts,
        [
            SourceCoverageInput(
                harness="claude", excluded_keys=frozenset({("claude", "session", "x")})
            )
        ],
        day=day,
        zone=BERLIN,
    )
    assert result.complete is True
    assert result.totals == (
        SessionModelTotal(
            harness="claude",
            session_id="cl-1",
            parent_session_id=None,
            root_session_id=None,
            model="claude-opus-5-6",
            input=100,
            output=55,
            cache_read=40,
            cache_write=20,
            requests=1,
            cost=pytest.approx(0.00202),
            cost_partial=False,
        ),
    )


def test_pi_and_antigravity_dedup_fields_and_unmodified_models() -> None:
    day = date(2026, 3, 29)
    ts = _ms("2026-03-29T12:00:00+02:00")
    facts = DayFacts(
        increments=(
            UsageFact(
                "pi",
                "pi-1",
                "incremental",
                {
                    "input_tokens": 30,
                    "output_tokens": 12,
                    "cache_read_input_tokens": 90,
                    "cache_write_input_tokens": 10,
                    "cache_write_1h_input_tokens": 10,
                    "reasoning_output_tokens": 4,
                },
                timestamp_ms=ts,
                model="anthropic/claude-sonnet-4-5",
                source=Path("/synthetic/pi/p1.jsonl"),
                record_line=4,
                native_field="pi_message_usage",
                native_event_id="e1",
            ),
            UsageFact(
                "pi",
                "pi-1",
                "incremental",
                {
                    "input_tokens": 30,
                    "output_tokens": 12,
                    "cache_read_input_tokens": 90,
                    "cache_write_input_tokens": 10,
                },
                timestamp_ms=ts,
                model="anthropic/claude-sonnet-4-5",
                source=Path("/synthetic/pi/p2.jsonl"),
                record_line=4,
                native_field="pi_message_usage",
                native_event_id="e1",
            ),
            UsageFact(
                "pi",
                "pi-1",
                "incremental",
                {"input_tokens": 10, "output_tokens": 3},
                timestamp_ms=ts,
                model=None,
                source=Path("/synthetic/pi/p1.jsonl"),
                record_line=5,
                native_field="pi_compaction_usage",
                native_event_id="e1",
            ),
            UsageFact(
                "antigravity",
                "ag-1",
                "incremental",
                {"input_tokens": 120, "output_tokens": 15, "cache_read_input_tokens": 30},
                timestamp_ms=ts,
                model="/unmodified/model name",
                source=Path("/synthetic/ag/brain/ag-1/.system_generated/logs/transcript.jsonl"),
                record_line=2,
                native_field="antigravity_planner_response_usage",
                native_event_id="1",
            ),
            UsageFact(
                "antigravity",
                "ag-1",
                "incremental",
                {"input_tokens": 120, "output_tokens": 15, "cache_read_input_tokens": 30},
                timestamp_ms=ts,
                model="/unmodified/model name",
                source=Path(
                    "/synthetic/ag/brain/ag-1/.system_generated/logs/transcript_full.jsonl"
                ),
                record_line=2,
                native_field="antigravity_planner_response_usage",
                native_event_id="1",
            ),
            UsageFact(
                "antigravity",
                "ag-1",
                "incremental",
                {"input_tokens": 25, "output_tokens": 5},
                timestamp_ms=ts,
                model="/unmodified/model name",
                source=Path(
                    "/synthetic/ag/brain/ag-1/.system_generated/logs/transcript_full.jsonl"
                ),
                record_line=3,
                native_field="antigravity_checkpoint_usage",
                native_event_id="1",
            ),
        ),
        observations=(),
        unallocated=(),
    )
    result = count_day(
        facts,
        [
            SourceCoverageInput(
                harness="antigravity",
                complete=False,
                day_complete=True,
                day_missing_usage=1,
                diagnostic_codes=("missing_usage",),
                excluded_keys=None,
            ),
            SourceCoverageInput(harness="pi"),
        ],
        day=day,
        zone=BERLIN,
    )
    assert result.complete is False
    assert result.day_complete is True
    assert result.coverage == (
        HarnessCoverage(
            harness="antigravity",
            complete=False,
            reason="missing_usage",
            day_complete=True,
            undated_gaps=0,
            day_missing_usage=1,
            undated_missing_usage=0,
            excluded_sessions=None,
            gaps={"missing_usage": 1},
        ),
        HarnessCoverage(
            harness="pi",
            complete=True,
            reason=None,
            day_complete=True,
            undated_gaps=0,
            day_missing_usage=0,
            undated_missing_usage=0,
            excluded_sessions=0,
            gaps={},
        ),
    )
    # Also verifies non-None model sorts before None within the same session (pi-1).
    assert result.totals == (
        SessionModelTotal(
            harness="antigravity",
            session_id="ag-1",
            parent_session_id=None,
            root_session_id=None,
            model="/unmodified/model name",
            input=145,
            output=20,
            cache_read=30,
            cache_write=0,
            requests=2,
            cost=None,
            cost_partial=False,
        ),
        SessionModelTotal(
            harness="pi",
            session_id="pi-1",
            parent_session_id=None,
            root_session_id=None,
            model="anthropic/claude-sonnet-4-5",
            input=30,
            output=12,
            cache_read=90,
            cache_write=10,
            requests=1,
            cost=pytest.approx(0.000357),
            cost_partial=False,
        ),
        SessionModelTotal(
            harness="pi",
            session_id="pi-1",
            parent_session_id=None,
            root_session_id=None,
            model=None,
            input=10,
            output=3,
            cache_read=0,
            cache_write=0,
            requests=1,
            cost=None,
            cost_partial=False,
        ),
    )


def test_codex_invalid_cached_input_does_not_double_report_cumulative_only() -> None:
    day = date(2026, 3, 29)
    ts = _ms("2026-03-29T12:00:00+02:00")
    src = Path("/synthetic/codex/r.jsonl")
    facts = DayFacts(
        increments=(
            UsageFact(
                "codex",
                "c1",
                "incremental",
                {"input_tokens": 10, "cache_read_input_tokens": 50, "output_tokens": 5},
                timestamp_ms=ts,
                source=src,
                record_line=2,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "c2",
                "incremental",
                {"input_tokens": None, "cache_read_input_tokens": 10, "output_tokens": 5},
                timestamp_ms=ts,
                source=src,
                record_line=3,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "c3",
                "incremental",
                {"input_tokens": None, "cache_read_input_tokens": 0, "output_tokens": 5},
                timestamp_ms=ts,
                source=src,
                record_line=4,
                native_field="codex_last_token_usage",
            ),
        ),
        observations=(
            # Paired with rejected increment on line 2: must NOT also add cumulative_only.
            UsageFact(
                "codex",
                "c1",
                "cumulative",
                {"input_tokens": 100, "output_tokens": 5},
                timestamp_ms=ts,
                source=src,
                record_line=2,
                native_field="codex_total_token_usage",
            ),
        ),
        unallocated=(),
    )
    result = count_day(facts, [SourceCoverageInput(harness="codex")], day=day, zone=BERLIN)
    assert [(t.session_id, t.input, t.output, t.requests) for t in result.totals] == [
        ("c3", 0, 5, 1)
    ]
    assert result.complete is False
    assert result.day_complete is False
    assert result.coverage[0].reason == "invalid_usage"
    assert result.coverage[0].gaps == {"invalid_usage": 2}


def test_berlin_dst_boundary_unallocated_and_cumulative_only_including_all_none_obs() -> None:
    day = date(2026, 3, 29)
    in_day = _ms("2026-03-29T21:59:59Z")
    next_day = _ms("2026-03-29T22:00:00Z")
    facts = DayFacts(
        increments=(
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": 50, "output_tokens": 10},
                timestamp_ms=in_day,
                model="claude-opus-5-6",
                source=Path("/synthetic/claude/a.jsonl"),
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="m1",
            ),
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": 999, "output_tokens": 999},
                timestamp_ms=next_day,
                model="claude-opus-5-6",
                source=Path("/synthetic/claude/a.jsonl"),
                record_line=3,
                native_field="claude_message_usage",
                native_event_id="m2",
            ),
        ),
        observations=(
            UsageFact(
                "codex",
                "cx1",
                "cumulative",
                {"input_tokens": 400, "output_tokens": 20},
                timestamp_ms=in_day,
                source=Path("/synthetic/codex/r.jsonl"),
                record_line=7,
                native_field="codex_total_token_usage",
            ),
            # Empty/all-None cumulative observation is NOT an all-zero fork baseline.
            UsageFact(
                "codex",
                "cx2",
                "cumulative",
                {"input_tokens": None, "output_tokens": None},
                timestamp_ms=in_day,
                source=Path("/synthetic/codex/r.jsonl"),
                record_line=8,
                native_field="codex_total_token_usage",
            ),
        ),
        unallocated=(
            UsageFact("pi", "pi-u1", "whole_session", {"input_tokens": 77}),
            UsageFact("pi", "pi-u2", "incremental", {"output_tokens": 3}, timestamp_ms=None),
        ),
    )
    result = count_day(
        facts,
        [
            SourceCoverageInput(harness="claude"),
            SourceCoverageInput(harness="codex"),
            SourceCoverageInput(harness="pi"),
        ],
        day=day,
        zone=BERLIN,
    )
    assert [(t.harness, t.input, t.requests) for t in result.totals] == [("claude", 50, 1)]
    cov = {c.harness: c for c in result.coverage}
    assert cov["claude"].reason == "invalid_timestamp"
    assert cov["claude"].day_complete is False
    assert cov["claude"].gaps == {"invalid_timestamp": 1}
    assert cov["codex"].reason == "cumulative_only"
    assert cov["codex"].day_complete is False
    assert cov["codex"].gaps == {"cumulative_only": 2}
    assert cov["pi"].reason == "unallocated_facts"
    assert cov["pi"].day_complete is False
    assert cov["pi"].gaps == {"unallocated_facts": 2}


def test_codex_fork_seed_validates_before_dropping_and_ignores_all_zero_baseline() -> None:
    day = date(2026, 3, 29)
    ts = _ms("2026-03-29T12:00:00+02:00")
    src = Path("/synthetic/codex/fork.jsonl")
    zero_obs = UsageFact(
        "codex",
        "fork-1",
        "cumulative",
        {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": None,
            "reasoning_output_tokens": 0,
            "total_tokens": 0,
        },
        timestamp_ms=ts,
        source=src,
        record_line=4,
        native_field="codex_total_token_usage",
    )
    seed_inc = UsageFact(
        "codex",
        "fork-1",
        "incremental",
        {
            "input_tokens": 9000,
            "output_tokens": 100,
            "cache_read_input_tokens": 2000,
            "total_tokens": 9100,
        },
        timestamp_ms=ts,
        source=src,
        record_line=4,
        native_field="codex_last_token_usage",
    )

    # Valid paired seed increment dropped, all-zero baseline not cumulative_only.
    both = count_day(
        DayFacts(increments=(seed_inc,), observations=(zero_obs,), unallocated=()),
        [SourceCoverageInput(harness="codex")],
        day=day,
        zone=BERLIN,
    )
    assert (both.complete, both.day_complete, both.totals, both.coverage[0].gaps) == (
        True,
        True,
        (),
        {},
    )

    # Already-dropped seed increment with remaining all-zero baseline.
    obs_only = count_day(
        DayFacts(increments=(), observations=(zero_obs,), unallocated=()),
        [SourceCoverageInput(harness="codex")],
        day=day,
        zone=BERLIN,
    )
    assert (
        obs_only.complete,
        obs_only.day_complete,
        obs_only.totals,
        obs_only.coverage[0].gaps,
    ) == (
        True,
        True,
        (),
        {},
    )

    # Malformed increment paired with all-zero observation is still reported as invalid_usage.
    bad_inc = UsageFact(
        "codex",
        "fork-1",
        "incremental",
        {"input_tokens": 10, "cache_read_input_tokens": 50, "output_tokens": 5},
        timestamp_ms=ts,
        source=src,
        record_line=4,
        native_field="codex_last_token_usage",
    )
    bad_res = count_day(
        DayFacts(increments=(bad_inc,), observations=(zero_obs,), unallocated=()),
        [SourceCoverageInput(harness="codex")],
        day=day,
        zone=BERLIN,
    )
    assert bad_res.complete is False
    assert bad_res.coverage[0].gaps == {"invalid_usage": 1}


def test_reason_priority_unknown_code_beats_missing_usage_and_multi_source_merges() -> None:
    day = date(2026, 3, 29)
    k_shared = ("codex", "session", "s-shared")
    k_only_b = ("codex", "session", "s-only-b")
    k_extra = ("codex", "session", "s-extra")

    result = count_day(
        DayFacts(increments=(), observations=(), unallocated=()),
        [
            SourceCoverageInput(
                harness="antigravity",
                complete=False,
                day_complete=False,
                diagnostic_codes=("future_unknown_code", "missing_usage"),
            ),
            SourceCoverageInput(
                harness="claude",
                complete=True,
                day_complete=False,
                diagnostic_codes=(),
            ),
            SourceCoverageInput(
                harness="codex",
                undated_gaps=1,
                day_missing_usage=2,
                undated_missing_usage=3,
                excluded_keys=frozenset({k_shared}),
            ),
            SourceCoverageInput(
                harness="codex",
                undated_gaps=4,
                day_missing_usage=5,
                undated_missing_usage=6,
                excluded_keys=frozenset({k_shared, k_only_b}),
            ),
            SourceCoverageInput(
                harness="pi",
                excluded_keys=frozenset({("pi", "session", "p1")}),
            ),
            SourceCoverageInput(
                harness="pi",
                excluded_keys=None,
            ),
        ],
        day=day,
        zone=BERLIN,
        extra_excluded={"codex": [k_shared, k_extra]},
    )
    cov = {c.harness: c for c in result.coverage}
    assert [c.harness for c in result.coverage] == ["antigravity", "claude", "codex", "pi"]
    assert cov["antigravity"].reason == "incomplete"
    assert cov["antigravity"].gaps == {"future_unknown_code": 1, "missing_usage": 1}
    assert cov["claude"].complete is False
    assert cov["claude"].day_complete is False
    assert cov["claude"].reason == "incomplete"
    assert cov["claude"].gaps == {"incomplete": 1}
    assert cov["codex"] == HarnessCoverage(
        harness="codex",
        complete=True,
        reason=None,
        day_complete=True,
        undated_gaps=5,
        day_missing_usage=7,
        undated_missing_usage=9,
        excluded_sessions=3,
        gaps={},
    )
    assert cov["pi"].excluded_sessions is None

    # Unknown harness in extra_excluded fails fast.
    with pytest.raises(ValueError, match="unknown harness"):
        count_day(
            DayFacts((), (), ()),
            [SourceCoverageInput(harness="claude")],
            day=day,
            zone=BERLIN,
            extra_excluded={"codex": [k_extra]},
        )


def test_unpaired_codex_unkeyed_dedupe_and_conflicting_lineage_isolation() -> None:
    day = date(2026, 3, 29)
    ts1 = _ms("2026-03-29T12:00:00+02:00")
    ts2 = _ms("2026-03-29T12:01:00+02:00")
    facts = DayFacts(
        increments=(
            # Unpaired Codex: same timestamp dedupes; different timestamp with same tokens counts twice.
            UsageFact(
                "codex",
                "cx-unpaired",
                "incremental",
                {"input_tokens": 100, "output_tokens": 10},
                timestamp_ms=ts1,
                model="m1",
                source=Path("/synthetic/codex/a.jsonl"),
                record_line=2,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "cx-unpaired",
                "incremental",
                {"input_tokens": 100, "output_tokens": 10},
                timestamp_ms=ts1,
                model="m1",
                source=Path("/synthetic/codex/b.jsonl"),
                record_line=2,
                native_field="codex_last_token_usage",
            ),
            UsageFact(
                "codex",
                "cx-unpaired",
                "incremental",
                {"input_tokens": 100, "output_tokens": 10},
                timestamp_ms=ts2,
                model="m1",
                source=None,
                record_line=None,
                native_field="codex_last_token_usage",
            ),
            # Conflicting parent_session_id where winning parent has root=None: must NOT borrow root-b.
            UsageFact(
                "claude",
                "cl-conflict",
                "incremental",
                {"input_tokens": 20, "output_tokens": 3},
                timestamp_ms=ts1,
                model="m-a",
                source=Path("/synthetic/claude/a.jsonl"),
                record_line=3,
                native_field="claude_message_usage",
                native_event_id=None,
                parent_session_id="parent-a",
                root_session_id=None,
            ),
            UsageFact(
                "claude",
                "cl-conflict",
                "incremental",
                {"input_tokens": 10, "output_tokens": 2},
                timestamp_ms=ts1,
                model="m-b",
                source=Path("/synthetic/claude/b.jsonl"),
                record_line=5,
                native_field="claude_message_usage",
                native_event_id=None,
                parent_session_id="parent-b",
                root_session_id="root-b",
            ),
            # Claude unkeyed duplicate on same (source, line) + unkeyed with source=None.
            UsageFact(
                "claude",
                "cl-conflict",
                "incremental",
                {"input_tokens": 20, "output_tokens": 3},
                timestamp_ms=ts1,
                model="m-a",
                source=Path("/synthetic/claude/a.jsonl"),
                record_line=3,
                native_field="claude_message_usage",
                native_event_id=None,
                parent_session_id="parent-a",
                root_session_id=None,
            ),
            UsageFact(
                "claude",
                "cl-nosrc",
                "incremental",
                {"input_tokens": 4, "output_tokens": 1},
                timestamp_ms=ts1,
                model="m-a",
                source=None,
                record_line=None,
                native_field="claude_message_usage",
                native_event_id="",
            ),
            # Pi unkeyed duplicate on same (source, line, field) + unkeyed with source=None.
            UsageFact(
                "pi",
                "pi-unkeyed",
                "incremental",
                {"input_tokens": 7, "output_tokens": 1},
                timestamp_ms=ts1,
                model=None,
                source=Path("/synthetic/pi/x.jsonl"),
                record_line=9,
                native_field="pi_usage_entry",
                native_event_id=None,
            ),
            UsageFact(
                "pi",
                "pi-unkeyed",
                "incremental",
                {"input_tokens": 7, "output_tokens": 1},
                timestamp_ms=ts1,
                model=None,
                source=Path("/synthetic/pi/x.jsonl"),
                record_line=9,
                native_field="pi_usage_entry",
                native_event_id=None,
            ),
            UsageFact(
                "pi",
                "pi-unkeyed",
                "incremental",
                {"input_tokens": 3, "output_tokens": 2},
                timestamp_ms=ts1,
                model=None,
                source=None,
                record_line=None,
                native_field="pi_usage_entry",
                native_event_id=None,
            ),
        ),
        observations=(),
        unallocated=(),
    )
    result = count_day(
        facts,
        [
            SourceCoverageInput(harness="claude"),
            SourceCoverageInput(harness="codex"),
            SourceCoverageInput(harness="pi"),
        ],
        day=day,
        zone=BERLIN,
    )
    assert result.complete is True
    assert result.totals == (
        SessionModelTotal(
            harness="claude",
            session_id="cl-conflict",
            parent_session_id="parent-a",
            root_session_id=None,
            model="m-a",
            input=20,
            output=3,
            cache_read=0,
            cache_write=0,
            requests=1,
            cost=None,
            cost_partial=False,
        ),
        SessionModelTotal(
            harness="claude",
            session_id="cl-conflict",
            parent_session_id="parent-a",
            root_session_id=None,
            model="m-b",
            input=10,
            output=2,
            cache_read=0,
            cache_write=0,
            requests=1,
            cost=None,
            cost_partial=False,
        ),
        SessionModelTotal(
            harness="claude",
            session_id="cl-nosrc",
            parent_session_id=None,
            root_session_id=None,
            model="m-a",
            input=4,
            output=1,
            cache_read=0,
            cache_write=0,
            requests=1,
            cost=None,
            cost_partial=False,
        ),
        SessionModelTotal(
            harness="codex",
            session_id="cx-unpaired",
            parent_session_id=None,
            root_session_id=None,
            model="m1",
            input=200,
            output=20,
            cache_read=0,
            cache_write=0,
            requests=2,
            cost=None,
            cost_partial=False,
        ),
        SessionModelTotal(
            harness="pi",
            session_id="pi-unkeyed",
            parent_session_id=None,
            root_session_id=None,
            model=None,
            input=10,
            output=3,
            cache_read=0,
            cache_write=0,
            requests=2,
            cost=None,
            cost_partial=False,
        ),
    )


def test_dedupe_runs_before_folder_filter_and_counts_unknown_and_invalid_folders() -> None:
    day = date(2026, 3, 29)
    ts = _ms("2026-03-29T12:00:00+02:00")
    facts = DayFacts(
        increments=(
            UsageFact(
                "claude",
                "s2",
                "incremental",
                {"input_tokens": 100, "output_tokens": 10},
                timestamp_ms=ts,
                folder="/synthetic/repo-b",
                model="m1",
                source=Path("/synthetic/claude/02-copy.jsonl"),
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg-shared",
            ),
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": 100, "output_tokens": 10},
                timestamp_ms=ts,
                folder="/synthetic/repo-a",
                model="m1",
                source=Path("/synthetic/claude/01-original.jsonl"),
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg-shared",
            ),
            UsageFact(
                "claude",
                "s3",
                "incremental",
                {"input_tokens": 50, "output_tokens": 5},
                timestamp_ms=ts,
                folder=None,
                model="m1",
                source=Path("/synthetic/claude/03-nofolder.jsonl"),
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg-nofolder",
            ),
            UsageFact(
                "claude",
                "s4",
                "incremental",
                {"input_tokens": 25, "output_tokens": 2},
                timestamp_ms=ts,
                folder="relative/../bad",
                model="m1",
                source=Path("/synthetic/claude/04-badfolder.jsonl"),
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg-badfolder",
            ),
        ),
        observations=(),
        unallocated=(),
    )
    repo_a = Scope("folder", PurePosixPath("/synthetic/repo-a"))
    repo_b = Scope("folder", PurePosixPath("/synthetic/repo-b"))

    res_a = count_day(
        facts,
        [SourceCoverageInput(harness="claude")],
        day=day,
        zone=BERLIN,
        folder_matcher=repo_a.matches,
    )
    assert [(t.session_id, t.input, t.requests) for t in res_a.totals] == [("s1", 100, 1)]
    assert res_a.unknown_folder_facts == 2

    res_b = count_day(
        facts,
        [SourceCoverageInput(harness="claude")],
        day=day,
        zone=BERLIN,
        folder_matcher=repo_b.matches,
    )
    assert res_b.totals == ()
    assert res_b.unknown_folder_facts == 2


def test_counting_errors_for_bad_tokens_observations_overflow_and_unknown_harness() -> None:
    day = date(2026, 3, 29)
    ts = _ms("2026-03-29T12:00:00+02:00")
    facts = DayFacts(
        increments=(
            UsageFact(
                "claude",
                "",
                "incremental",
                {"input_tokens": 1},
                timestamp_ms=ts,
                native_field="claude_message_usage",
            ),
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": -1},
                timestamp_ms=ts,
                native_field="claude_message_usage",
            ),
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": True},
                timestamp_ms=ts,
                native_field="claude_message_usage",
            ),
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": 1, "reasoning_output_tokens": -5},
                timestamp_ms=ts,
                native_field="claude_message_usage",
            ),
            UsageFact(
                "claude",
                "s1",
                "cumulative",
                {"input_tokens": 1},
                timestamp_ms=ts,
                native_field="claude_message_usage",
            ),
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": 1},
                timestamp_ms=ts,
                native_field="pi_message_usage",
            ),
            UsageFact(
                "claude",
                "s1",
                "incremental",
                {"input_tokens": 1},
                timestamp_ms=None,
                native_field="claude_message_usage",
            ),
        ),
        observations=(
            UsageFact(
                "pi",
                "p1",
                "cumulative",
                {"input_tokens": 10},
                timestamp_ms=ts,
                source=Path("/synthetic/pi/a.jsonl"),
                record_line=1,
                native_field="codex_total_token_usage",
            ),
            UsageFact(
                "codex",
                "c1",
                "cumulative",
                {"input_tokens": 10},
                timestamp_ms=ts,
                source=None,
                record_line=1,
                native_field="codex_total_token_usage",
            ),
            UsageFact(
                "codex",
                "c1",
                "cumulative",
                {"input_tokens": -2},
                timestamp_ms=ts,
                source=Path("/synthetic/codex/a.jsonl"),
                record_line=2,
                native_field="codex_total_token_usage",
            ),
            UsageFact(
                "codex",
                "c1",
                "cumulative",
                {"input_tokens": 10},
                timestamp_ms=None,
                source=Path("/synthetic/codex/a.jsonl"),
                record_line=3,
                native_field="codex_total_token_usage",
            ),
        ),
        unallocated=(),
    )
    res = count_day(
        facts,
        [
            SourceCoverageInput(harness="claude"),
            SourceCoverageInput(harness="codex"),
            SourceCoverageInput(harness="pi"),
            SourceCoverageInput(harness="antigravity", complete=False),
        ],
        day=day,
        zone=BERLIN,
    )
    cov = {c.harness: c for c in res.coverage}
    assert cov["claude"].gaps == {
        "invalid_timestamp": 1,
        "invalid_usage": 3,
        "missing_session_id": 1,
        "unsupported_format": 2,
    }
    assert cov["claude"].reason == "unsupported_format"
    assert cov["pi"].gaps == {"unsupported_format": 1}
    assert cov["codex"].gaps == {"invalid_timestamp": 1, "invalid_usage": 2}
    assert cov["antigravity"].gaps == {"incomplete": 1}
    assert cov["antigravity"].reason == "incomplete"

    # Overflowing timestamp on date.min safely becomes invalid_timestamp instead of raising.
    overflow = count_day(
        DayFacts(
            increments=(
                UsageFact(
                    "claude",
                    "s1",
                    "incremental",
                    {"input_tokens": 1},
                    timestamp_ms=-62135596800001,
                    native_field="claude_message_usage",
                ),
            ),
            observations=(),
            unallocated=(),
        ),
        [SourceCoverageInput(harness="claude")],
        day=date.min,
        zone=UTC,
    )
    assert overflow.coverage[0].gaps == {"invalid_timestamp": 1}

    for bad_facts in (
        DayFacts(
            increments=(
                UsageFact(
                    "pi",
                    "p1",
                    "incremental",
                    {"input_tokens": 1},
                    timestamp_ms=ts,
                    native_field="pi_message_usage",
                ),
            ),
            observations=(),
            unallocated=(),
        ),
        DayFacts(
            increments=(),
            observations=(
                UsageFact(
                    "pi",
                    "p1",
                    "cumulative",
                    {"input_tokens": 1},
                    timestamp_ms=ts,
                    native_field="codex_total_token_usage",
                ),
            ),
            unallocated=(),
        ),
        DayFacts(
            increments=(),
            observations=(),
            unallocated=(UsageFact("pi", "p1", "whole_session", {"input_tokens": 1}),),
        ),
    ):
        with pytest.raises(ValueError, match="unknown harness"):
            count_day(bad_facts, [SourceCoverageInput(harness="claude")], day=day, zone=BERLIN)


def test_lineage_guards_self_root_conflicting_ancestors_root_cycle_and_canonical_casing() -> None:
    def nf(
        sid: str,
        *,
        source: str,
        line: int = 1,
        parent: str | None = None,
        root: str | None = None,
    ) -> NativeFact:
        return NativeFact(
            session=SessionKey(Agent.CODEX, sid),
            source=Path(source),
            record_line=line,
            timestamp_ms=_ms("2026-07-02T10:00:00+00:00"),
            record_timestamp_ms=None,
            kind=UsageKind.INCREMENTAL,
            counter_scope=None,
            native_field=UsageField.CODEX_LAST_TOKEN_USAGE,
            native_event_id=None,
            counts=UsageCounts(input_tokens=1),
            cwd=None,
            model=None,
            provider=None,
            effort=None,
            provider_effort=None,
            parent=None if parent is None else SessionKey(Agent.CODEX, parent),
            root_session=None if root is None else SessionKey(Agent.CODEX, root),
        )

    self_root = nf("s-self", source="/s/01.jsonl", root="S-SELF")
    conflict_root_a = nf("mid-r", source="/s/02.jsonl", root="r1")
    conflict_root_b = nf("mid-r", source="/s/03.jsonl", root="r2")
    child_of_conflict_root = nf("child-r", source="/s/04.jsonl", parent="mid-r")

    conflict_parent_a = nf("mid-p", source="/s/05.jsonl", parent="p1")
    conflict_parent_b = nf("mid-p", source="/s/06.jsonl", parent="p2")
    child_of_conflict_parent = nf("child-p", source="/s/07.jsonl", parent="mid-p")

    root_cyc_parent = nf("cyc-p", source="/s/08.jsonl", root="cyc-c")
    root_cyc_child = nf("cyc-c", source="/s/09.jsonl", parent="cyc-p")

    # Canonical casing: a.jsonl has lowercase "top-abc", b.jsonl has uppercase "TOP-ABC".
    # Passing b before a must still resolve to "top-abc" (sorted by source path).
    top_upper = nf("TOP-ABC", source="/s/b.jsonl")
    top_lower = nf("top-abc", source="/s/a.jsonl")
    child_case = nf("child-case", source="/s/c.jsonl", parent="TOP-ABC")

    facts = [
        self_root,
        conflict_root_a,
        conflict_root_b,
        child_of_conflict_root,
        conflict_parent_a,
        conflict_parent_b,
        child_of_conflict_parent,
        root_cyc_parent,
        root_cyc_child,
        top_upper,
        top_lower,
        child_case,
    ]
    lineage = daily_cli._build_lineage(facts)
    memo: dict[tuple[tuple[str, str], tuple[str, str]], str | None] = {}
    assert daily_cli._resolve_root_session_id(self_root, lineage, memo) is None
    assert daily_cli._resolve_root_session_id(child_of_conflict_root, lineage, memo) is None
    assert daily_cli._resolve_root_session_id(child_of_conflict_parent, lineage, memo) is None
    assert daily_cli._resolve_root_session_id(root_cyc_child, lineage, memo) is None
    assert daily_cli._resolve_root_session_id(child_case, lineage, memo) == "top-abc"
    # Second lookup hits memo and returns identical result.
    assert daily_cli._resolve_root_session_id(child_case, lineage, memo) == "top-abc"


def test_cli_totals_filters_cross_folder_copy_and_no_paths(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    claude_id = "11111111-1111-4111-8111-111111111111"
    claude_fork_id = "11111111-1111-4111-8111-111111111112"
    codex_id = "22222222-2222-4222-8222-222222222222"
    pi_id = "33333333-3333-4333-8333-333333333333"
    agy_id = "44444444-4444-4444-8444-444444444444"

    _jsonl(
        root / "claude/proj-a" / f"{claude_id}.jsonl",
        {
            "type": "assistant",
            "sessionId": claude_id,
            "cwd": CWD,
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {
                "id": "msg-shared",
                "model": "claude-opus-5-6",
                "usage": {"input_tokens": 100, "output_tokens": 5},
            },
        },
        {
            "type": "assistant",
            "sessionId": claude_id,
            "cwd": CWD,
            "timestamp": "2026-07-02T10:00:01Z",
            "message": {
                "id": "msg-shared",
                "model": "claude-opus-5-6",
                "usage": {"input_tokens": 100, "output_tokens": 25},
            },
        },
    )
    _jsonl(
        root / "claude/proj-b" / f"{claude_fork_id}.jsonl",
        {
            "type": "assistant",
            "sessionId": claude_fork_id,
            "cwd": CWD + "/other",
            "timestamp": "2026-07-02T10:00:01Z",
            "message": {
                "id": "msg-shared",
                "model": "claude-opus-5-6",
                "usage": {"input_tokens": 100, "output_tokens": 25},
            },
        },
    )
    _jsonl(
        root / "codex/sessions/2026/07/02" / f"rollout-2026-07-02T10-00-00-{codex_id}.jsonl",
        {"type": "session_meta", "payload": {"id": codex_id, "cwd": CWD + "/sub"}},
        {"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
        {
            "type": "event_msg",
            "timestamp": "2026-07-02T10:00:00Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 250,
                        "output_tokens": 40,
                    },
                    "total_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 250,
                        "output_tokens": 40,
                    },
                },
            },
        },
        {
            "type": "event_msg",
            "timestamp": "2026-07-02T10:00:01Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 250,
                        "output_tokens": 40,
                    },
                    "total_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 250,
                        "output_tokens": 40,
                    },
                },
            },
        },
    )
    _jsonl(
        root / "pi/proj" / f"2026-07-02T10-00-00.000Z_{pi_id}.jsonl",
        {"type": "session", "version": 3, "id": pi_id, "cwd": CWD + "/sub"},
        {
            "type": "message",
            "id": "p1",
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {
                "role": "assistant",
                "timestamp": _ms("2026-07-02T10:00:00+00:00"),
                "responseModel": "pi-model",
                "usage": {"input": 30, "output": 12, "cacheRead": 5, "cacheWrite": 2},
            },
        },
    )
    _jsonl(
        root / "antigravity/brain" / agy_id / ".system_generated/logs/transcript_full.jsonl",
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-07-02T10:00:00Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 80,
            "output_tokens": 10,
            "cache_read_tokens": 20,
        },
    )

    sources = (
        "--source",
        "pi",
        "exclusive",
        str(root / "pi"),
        "--source",
        "codex",
        "exclusive",
        str(root / "codex"),
        "--source",
        "claude",
        "exclusive",
        str(root / "claude"),
        "--source",
        "antigravity",
        "exclusive",
        str(root / "antigravity"),
    )

    raw_run = _run(*sources, *DAY_ARGS, "--totals")
    doc = _json(raw_run)
    assert set(doc) == {
        "version",
        "kind",
        "day",
        "zone",
        "filter",
        "complete",
        "day_complete",
        "excluded_sessions",
        "totals",
        "coverage",
        "excluded_ids",
        "unknown_folder_facts",
    }
    assert (doc["version"], doc["kind"], doc["complete"], doc["day_complete"]) == (
        1,
        "usage_daily_totals",
        True,
        True,
    )
    assert str(root) not in raw_run.stdout
    assert CWD not in raw_run.stdout
    assert [row["harness"] for row in doc["coverage"]] == ["antigravity", "claude", "codex", "pi"]
    assert doc["totals"] == [
        {
            "harness": "antigravity",
            "session_id": agy_id,
            "parent_session_id": None,
            "root_session_id": None,
            "model": "gemini-4-neon-high",
            "input": 80,
            "output": 10,
            "cache_read": 20,
            "cache_write": 0,
            "requests": 1,
            "cost": pytest.approx(0.000393),
            "cost_partial": False,
        },
        {
            "harness": "claude",
            "session_id": claude_id,
            "parent_session_id": None,
            "root_session_id": None,
            "model": "claude-opus-5-6",
            "input": 100,
            "output": 25,
            "cache_read": 0,
            "cache_write": 0,
            "requests": 1,
            "cost": pytest.approx(0.001125),
            "cost_partial": False,
        },
        {
            "harness": "codex",
            "session_id": codex_id,
            "parent_session_id": None,
            "root_session_id": None,
            "model": "gpt-6.3-astra",
            "input": 750,
            "output": 40,
            "cache_read": 250,
            "cache_write": 0,
            "requests": 1,
            "cost": pytest.approx(0.0077),
            "cost_partial": False,
        },
        {
            "harness": "pi",
            "session_id": pi_id,
            "parent_session_id": None,
            "root_session_id": None,
            "model": "pi-model",
            "input": 30,
            "output": 12,
            "cache_read": 5,
            "cache_write": 2,
            "requests": 1,
            "cost": None,
            "cost_partial": False,
        },
    ]

    folder_doc = _json(_run(*sources, *DAY_ARGS, "--totals", "--folder", CWD))
    assert folder_doc["filter"] == {"kind": "folder", "path": CWD}
    assert [(r["harness"], r["session_id"]) for r in folder_doc["totals"]] == [
        ("claude", claude_id)
    ]
    assert folder_doc["unknown_folder_facts"] == 1

    other_doc = _json(_run(*sources, *DAY_ARGS, "--totals", "--folder", CWD + "/other"))
    assert other_doc["totals"] == []
    assert other_doc["unknown_folder_facts"] == 1

    for flag in ("--tree", "--repo"):
        tree_doc = _json(_run(*sources, *DAY_ARGS, "--totals", flag, CWD))
        assert [(r["harness"], r["session_id"]) for r in tree_doc["totals"]] == [
            ("claude", claude_id),
            ("codex", codex_id),
            ("pi", pi_id),
        ]
        assert tree_doc["unknown_folder_facts"] == 1


def test_cli_totals_excluded_parent_and_root_session_chains(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    pi_root = root / "pi"
    codex_root = root / "codex"

    pi_top = "66666666-aaaa-4aaa-8aaa-666666666661"
    pi_mid = "66666666-aaaa-4aaa-8aaa-666666666662"
    pi_leaf = "66666666-aaaa-4aaa-8aaa-666666666663"
    pi_orphan_parent = "66666666-aaaa-4aaa-8aaa-666666666668"
    pi_orphan = "66666666-aaaa-4aaa-8aaa-666666666669"
    pi_cyc_a = "66666666-bbbb-4bbb-8bbb-666666666661"
    pi_cyc_b = "66666666-bbbb-4bbb-8bbb-666666666662"

    codex_top = "77777777-aaaa-4aaa-8aaa-777777777771"
    codex_mid = "77777777-aaaa-4aaa-8aaa-777777777772"
    codex_leaf = "77777777-aaaa-4aaa-8aaa-777777777773"

    def pi_msg(event_id: str, ts_iso: str, tokens: int) -> dict[str, object]:
        return {
            "type": "message",
            "id": event_id,
            "timestamp": ts_iso,
            "message": {
                "role": "assistant",
                "timestamp": _ms(ts_iso.replace("Z", "+00:00")),
                "usage": {"input": tokens},
            },
        }

    def codex_tok(ts_iso: str, tokens: int) -> dict[str, object]:
        return {
            "type": "event_msg",
            "timestamp": ts_iso,
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": tokens},
                    "total_token_usage": {"input_tokens": tokens},
                },
            },
        }

    _jsonl(
        pi_root / "proj" / f"2026-07-01T10-00-00.000Z_{pi_top}.jsonl",
        {"type": "session", "version": 3, "id": pi_top, "cwd": CWD},
        pi_msg("m-top", "2026-07-01T10:00:00Z", 10),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T11-00-00.000Z_{pi_mid}.jsonl",
        {
            "type": "session",
            "version": 3,
            "id": pi_mid,
            "cwd": CWD,
            "isSubagent": True,
            "parentSessionId": pi_top,
        },
        pi_msg("m-mid", "2026-07-01T11:00:00Z", 20),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-02T10-00-00.000Z_{pi_leaf}.jsonl",
        {
            "type": "session",
            "version": 3,
            "id": pi_leaf,
            "cwd": CWD,
            "isSubagent": True,
            "parentSessionId": pi_mid.upper(),
        },
        pi_msg("m-leaf", "2026-07-02T10:00:00Z", 30),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-02T10-05-00.000Z_{pi_orphan}.jsonl",
        {
            "type": "session",
            "version": 3,
            "id": pi_orphan,
            "cwd": CWD,
            "isSubagent": True,
            "parentSessionId": pi_orphan_parent,
        },
        pi_msg("m-orphan", "2026-07-02T10:05:00Z", 40),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-02T10-06-00.000Z_{pi_cyc_a}.jsonl",
        {
            "type": "session",
            "version": 3,
            "id": pi_cyc_a,
            "cwd": CWD,
            "isSubagent": True,
            "parentSessionId": pi_cyc_b,
        },
        pi_msg("m-ca", "2026-07-02T10:06:00Z", 5),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-02T10-07-00.000Z_{pi_cyc_b}.jsonl",
        {
            "type": "session",
            "version": 3,
            "id": pi_cyc_b,
            "cwd": CWD,
            "isSubagent": True,
            "parentSessionId": pi_cyc_a,
        },
        pi_msg("m-cb", "2026-07-02T10:07:00Z", 6),
    )

    _jsonl(
        codex_root / "sessions/2026/07/02" / f"rollout-2026-07-02T10-00-00-{codex_mid}.jsonl",
        {
            "type": "session_meta",
            "payload": {"id": codex_mid, "parent_thread_id": codex_top, "session_id": codex_top},
        },
        codex_tok("2026-07-02T10:00:00Z", 50),
    )
    _jsonl(
        codex_root / "sessions/2026/07/02" / f"rollout-2026-07-02T10-01-00-{codex_leaf}.jsonl",
        {"type": "session_meta", "payload": {"id": codex_leaf, "parent_thread_id": codex_mid}},
        codex_tok("2026-07-02T10:01:00Z", 60),
    )

    args = (
        "--source",
        "pi",
        "exclusive",
        str(pi_root),
        "--source",
        "codex",
        "exclusive",
        str(codex_root),
        *DAY_ARGS,
        "--totals",
    )

    code_all, out_all, err_all = rl(capsys, "usage", "daily", *args)
    assert (code_all, err_all) == (0, "")
    doc_all = json.loads(out_all)
    lineage = {
        (r["harness"], r["session_id"]): (r["parent_session_id"], r["root_session_id"])
        for r in doc_all["totals"]
    }
    assert pi_mid.upper() != pi_mid
    assert lineage == {
        ("codex", codex_mid): (codex_top, codex_top),
        ("codex", codex_leaf): (codex_mid, codex_top),
        ("pi", pi_leaf): (pi_mid.upper(), pi_top),
        ("pi", pi_orphan): (pi_orphan_parent, None),
        ("pi", pi_cyc_a): (pi_cyc_b, None),
        ("pi", pi_cyc_b): (pi_cyc_a, None),
    }

    world.exclude(tmp_path, sessions=[("pi", pi_top)])
    code, out, err = rl(capsys, "usage", "daily", *args, "--exclude-id", "codex", codex_top)
    assert (code, err) == (0, "")
    doc = json.loads(out)
    assert (doc["complete"], doc["day_complete"]) == (True, True)
    assert doc["excluded_ids"] == [{"harness": "codex", "session_id": codex_top}]
    assert [(r["harness"], r["session_id"]) for r in doc["totals"]] == [
        ("pi", pi_orphan),
        ("pi", pi_cyc_a),
        ("pi", pi_cyc_b),
    ]
    cov = {c["harness"]: c for c in doc["coverage"]}
    assert cov["codex"]["excluded_sessions"] == 2
    assert cov["pi"]["excluded_sessions"] == 3
    assert doc["excluded_sessions"] == 5
    assert pi_top not in out


def test_cli_totals_two_sources_same_harness_dedupes_totals_and_excluded_sessions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    codex_a = root / "codex-a"
    codex_b = root / "codex-b"
    open_id = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaa1"
    hidden_shared = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaa2"
    hidden_b = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaa3"

    def codex_rows(sid: str, tokens: int) -> tuple[dict[str, object], ...]:
        return (
            {"type": "session_meta", "payload": {"id": sid, "cwd": CWD}},
            {"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
            {
                "type": "event_msg",
                "timestamp": "2026-07-02T10:00:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": tokens, "output_tokens": 10},
                        "total_token_usage": {"input_tokens": tokens, "output_tokens": 10},
                    },
                },
            },
        )

    _jsonl(
        codex_a / "sessions/2026/07/02" / f"rollout-2026-07-02T10-00-00-{open_id}.jsonl",
        *codex_rows(open_id, 200),
    )
    _jsonl(
        codex_b / "sessions/2026/07/02" / f"rollout-2026-07-02T10-00-00-{open_id}.jsonl",
        *codex_rows(open_id, 200),
    )
    _jsonl(
        codex_a / "sessions/2026/07/02" / f"rollout-2026-07-02T10-01-00-{hidden_shared}.jsonl",
        *codex_rows(hidden_shared, 50),
    )
    _jsonl(
        codex_b / "sessions/2026/07/02" / f"rollout-2026-07-02T10-01-00-{hidden_shared}.jsonl",
        *codex_rows(hidden_shared, 50),
    )
    _jsonl(
        codex_b / "sessions/2026/07/02" / f"rollout-2026-07-02T10-02-00-{hidden_b}.jsonl",
        *codex_rows(hidden_b, 60),
    )

    world.exclude(tmp_path, sessions=[("codex", hidden_shared), ("codex", hidden_b)])
    code, out, err = rl(
        capsys,
        "usage",
        "daily",
        "--source",
        "codex",
        "exclusive",
        str(codex_a),
        "--source",
        "codex",
        "exclusive",
        str(codex_b),
        *DAY_ARGS,
        "--totals",
    )
    assert (code, err) == (0, "")
    doc = json.loads(out)
    assert doc["complete"] is True
    assert doc["day_complete"] is True
    assert doc["excluded_sessions"] == 2
    assert doc["coverage"] == [
        {
            "harness": "codex",
            "complete": True,
            "reason": None,
            "day_complete": True,
            "undated_gaps": 0,
            "day_missing_usage": 0,
            "undated_missing_usage": 0,
            "excluded_sessions": 2,
            "gaps": {},
        }
    ]
    assert doc["totals"] == [
        {
            "harness": "codex",
            "session_id": open_id,
            "parent_session_id": None,
            "root_session_id": None,
            "model": "gpt-6.3-astra",
            "input": 200,
            "output": 10,
            "cache_read": 0,
            "cache_write": 0,
            "requests": 1,
            "cost": pytest.approx(0.002),
            "cost_partial": False,
        }
    ]

    # Unreadable excluded folder makes excluded_sessions null in --totals.
    unreadable = codex_a / "sessions/2026/07/01"
    unreadable.mkdir(parents=True)
    world.exclude(tmp_path, folders=[unreadable])
    unreadable.chmod(0o000)
    try:
        code_u, out_u, err_u = rl(
            capsys,
            "usage",
            "daily",
            "--source",
            "codex",
            "exclusive",
            str(codex_a),
            "--source",
            "codex",
            "exclusive",
            str(codex_b),
            *DAY_ARGS,
            "--totals",
        )
    finally:
        unreadable.chmod(0o700)
    assert (code_u, err_u) == (0, "")
    doc_u = json.loads(out_u)
    assert doc_u["excluded_sessions"] is None
    assert doc_u["coverage"][0]["excluded_sessions"] is None


def test_cli_totals_incomplete_sources_unallocated_admission_and_unsupported(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    claude_ok = root / "claude-ok"
    claude_missing = root / "claude-missing"
    pi_root = root / "pi"
    sid = "11111111-1111-4111-8111-111111111111"
    pi_sid = "33333333-3333-4333-8333-333333333333"

    _jsonl(
        claude_ok / "proj" / f"{sid}.jsonl",
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-01T12:00:00Z",
            "message": {"id": "old-bad", "usage": "broken"},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {"id": "good", "usage": {"input_tokens": 15, "output_tokens": 5}},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-07-02T10:05:00Z",
            "message": {"id": "missing-today", "usage": None},
        },
    )
    _jsonl(
        pi_root / "proj" / f"2026-07-02T10-00-00.000Z_{pi_sid}.jsonl",
        {"type": "session", "version": 3, "id": pi_sid, "cwd": CWD},
        {"type": "usage", "id": "pi-untimed", "usage": {"output": 7}},
    )

    expected_claude_row = [
        {
            "harness": "claude",
            "session_id": sid,
            "parent_session_id": None,
            "root_session_id": None,
            "model": None,
            "input": 15,
            "output": 5,
            "cache_read": 0,
            "cache_write": 0,
            "requests": 1,
            "cost": None,
            "cost_partial": False,
        }
    ]

    res_old = _run("--source", "claude", "exclusive", str(claude_ok), *DAY_ARGS, "--totals")
    doc_old = _json(res_old, 1)
    assert (doc_old["complete"], doc_old["day_complete"]) == (False, True)
    assert str(root) not in res_old.stdout
    assert doc_old["totals"] == expected_claude_row
    assert doc_old["coverage"] == [
        {
            "harness": "claude",
            "complete": False,
            "reason": "invalid_usage",
            "day_complete": True,
            "undated_gaps": 0,
            "day_missing_usage": 1,
            "undated_missing_usage": 0,
            "excluded_sessions": 0,
            "gaps": {"invalid_usage": 1, "missing_usage": 1},
        }
    ]

    res_missing = _run(
        "--source",
        "claude",
        "exclusive",
        str(claude_ok),
        "--source",
        "claude",
        "exclusive",
        str(claude_missing),
        "--source",
        "pi",
        "exclusive",
        str(pi_root),
        "--source",
        "droid",
        "exclusive",
        str(root / "unsupported"),
        *DAY_ARGS,
        "--totals",
    )
    doc_missing = _json(res_missing, 1)
    assert (doc_missing["complete"], doc_missing["day_complete"]) == (False, False)
    assert str(root) not in res_missing.stdout
    assert doc_missing["totals"] == expected_claude_row
    assert doc_missing["coverage"] == [
        {
            "harness": "claude",
            "complete": False,
            "reason": "source_unavailable",
            "day_complete": False,
            "undated_gaps": 0,
            "day_missing_usage": 1,
            "undated_missing_usage": 0,
            "excluded_sessions": 0,
            "gaps": {"invalid_usage": 1, "missing_usage": 1, "source_unavailable": 1},
        },
        {
            "harness": "droid",
            "complete": False,
            "reason": "unsupported_harness",
            "day_complete": False,
            "undated_gaps": 0,
            "day_missing_usage": 0,
            "undated_missing_usage": 0,
            "excluded_sessions": 0,
            "gaps": {"unsupported_harness": 1},
        },
        {
            "harness": "pi",
            "complete": False,
            "reason": "unallocated_facts",
            "day_complete": False,
            "undated_gaps": 0,
            "day_missing_usage": 0,
            "undated_missing_usage": 0,
            "excluded_sessions": 0,
            "gaps": {"unallocated_facts": 1},
        },
    ]

    # Whole-root admission refusal produces empty totals and mixed_or_unknown / conflicting_admission.
    res_refused = _run(
        "--source",
        "claude",
        "exclusive",
        str(claude_ok),
        "--source",
        "codex",
        "mixed_or_unknown",
        str(root / "mixed"),
        *DAY_ARGS,
        "--totals",
    )
    doc_refused = _json(res_refused, 1)
    assert (doc_refused["complete"], doc_refused["day_complete"], doc_refused["totals"]) == (
        False,
        False,
        [],
    )
    assert [(c["harness"], c["reason"], c["gaps"]) for c in doc_refused["coverage"]] == [
        ("claude", "conflicting_admission", {"conflicting_admission": 1}),
        ("codex", "mixed_or_unknown", {"mixed_or_unknown": 1}),
    ]


def test_cli_totals_ringleader_codex_fork_seed_is_not_request_or_cumulative_only(
    tmp_path: Path,
) -> None:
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
    rollout = codex_root / "sessions/2026/12/26" / f"rollout-2026-12-26T11-00-00-{fork_id}.jsonl"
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
        "--totals",
    )

    before = _json(_run(*args))
    assert (before["complete"], before["day_complete"], before["totals"]) == (True, True, [])
    assert before["coverage"][0]["gaps"] == {}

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
    assert (after["complete"], after["day_complete"]) == (True, True)
    assert after["coverage"][0]["gaps"] == {}
    assert after["totals"] == [
        {
            "harness": "codex",
            "session_id": fork_id,
            "parent_session_id": None,
            "root_session_id": None,
            "model": None,
            "input": 1000,
            "output": 150,
            "cache_read": 200,
            "cache_write": 0,
            "requests": 1,
            "cost": None,
            "cost_partial": False,
        }
    ]

    # A corrupt fork-seed row (cached_input > input) is validated before dropping in --totals.
    bad_seed = {
        "type": "event_msg",
        "timestamp": "2026-12-26T12:05:00Z",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": 10,
                    "cached_input_tokens": 50,
                    "output_tokens": 5,
                },
                "total_token_usage": {
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                },
            },
        },
    }
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(bad_seed) + "\n")
    corrupt = _json(_run(*args), 1)
    assert (corrupt["complete"], corrupt["day_complete"]) == (False, False)
    assert corrupt["coverage"][0]["gaps"] == {"invalid_usage": 1}


def test_cost_cache_write_split_unsplit_tiny_zero_and_dedup() -> None:
    day = date(2026, 7, 2)
    ts = _ms("2026-07-02T10:00:00+02:00")
    src_a = Path("/synthetic/claude/a.jsonl")
    src_b = Path("/synthetic/claude/b.jsonl")

    facts = DayFacts(
        increments=(
            # Streaming earlier line for m1 (overwritten by line 3; must not affect cost).
            UsageFact(
                "claude",
                "cl-cost",
                "incremental",
                {
                    "input_tokens": 1000,
                    "output_tokens": 10,
                    "cache_read_input_tokens": 0,
                    "cache_write_input_tokens": 1500,
                    "cache_write_5m_input_tokens": 0,
                    "cache_write_1h_input_tokens": 1500,
                },
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="anthropic",
                source=src_a,
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="m1",
            ),
            # Final line for m1: 1000 1h cache writes ($10/1M) + 500 5m cache writes ($6.25/1M).
            UsageFact(
                "claude",
                "cl-cost",
                "incremental",
                {
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cache_read_input_tokens": 4000,
                    "cache_write_input_tokens": 1500,
                    "cache_write_5m_input_tokens": 500,
                    "cache_write_1h_input_tokens": 1000,
                },
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="anthropic",
                source=src_a,
                record_line=3,
                native_field="claude_message_usage",
                native_event_id="m1",
            ),
            # Fork copy of m1 in b.jsonl (must be deduplicated and not double-charged).
            UsageFact(
                "claude",
                "cl-fork",
                "incremental",
                {
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cache_read_input_tokens": 4000,
                    "cache_write_input_tokens": 1500,
                    "cache_write_5m_input_tokens": 500,
                    "cache_write_1h_input_tokens": 1000,
                },
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="anthropic",
                source=src_b,
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="m1",
            ),
            # Unsplit cache_write (no 5m/1h keys): treated as 5m cache writes.
            UsageFact(
                "claude",
                "cl-cost",
                "incremental",
                {
                    "input_tokens": 200,
                    "output_tokens": 50,
                    "cache_read_input_tokens": 0,
                    "cache_write_input_tokens": 400,
                },
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="anthropic",
                source=src_a,
                record_line=4,
                native_field="claude_message_usage",
                native_event_id="m2",
            ),
            # Invalid fact (negative tokens): skipped and must not affect cost or cost_partial.
            UsageFact(
                "claude",
                "cl-cost",
                "incremental",
                {"input_tokens": -5, "output_tokens": 10},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="factory",
                source=src_a,
                record_line=5,
                native_field="claude_message_usage",
                native_event_id="m-bad",
            ),
            # Tiny priced observation: 1 cache-read token on gpt-6-luna = 0.01 / 1e6 = 1e-8 USD.
            UsageFact(
                "pi",
                "pi-tiny",
                "incremental",
                {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 1},
                timestamp_ms=ts,
                model="gpt-6-luna",
                provider="openai",
                source=Path("/synthetic/pi/tiny.jsonl"),
                record_line=2,
                native_field="pi_message_usage",
                native_event_id="p-tiny",
            ),
            # Zero-token priced observation: 0.0 (not None) and cost_partial False.
            UsageFact(
                "claude",
                "cl-zero",
                "incremental",
                {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_write_input_tokens": 0,
                },
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="anthropic",
                source=src_a,
                record_line=6,
                native_field="claude_message_usage",
                native_event_id="m-zero",
            ),
        ),
        observations=(),
        unallocated=(),
    )
    result = count_day(
        facts,
        [SourceCoverageInput(harness="claude"), SourceCoverageInput(harness="pi")],
        day=day,
        zone=BERLIN,
    )
    by_session = {(r.harness, r.session_id): r for r in result.totals}
    # opus: input $5/1M, output $25/1M, cw_5m $6.25/1M, cw_1h $10/1M, cr $0.5/1M
    expected_m1 = (
        1000 * 5 / 1e6 + 200 * 25 / 1e6 + 1000 * 10 / 1e6 + 500 * 6.25 / 1e6 + 4000 * 0.5 / 1e6
    )
    expected_m2 = 200 * 5 / 1e6 + 50 * 25 / 1e6 + 400 * 6.25 / 1e6
    cl_row = by_session["claude", "cl-cost"]
    assert (
        cl_row.input,
        cl_row.output,
        cl_row.cache_read,
        cl_row.cache_write,
        cl_row.requests,
    ) == (
        1200,
        250,
        4000,
        1900,
        2,
    )
    assert cl_row.cost == pytest.approx(expected_m1 + expected_m2)
    assert cl_row.cost_partial is False

    tiny_row = by_session["pi", "pi-tiny"]
    assert tiny_row.cost is not None
    assert tiny_row.cost > 0
    assert tiny_row.cost == pytest.approx(0.01 / 1e6)
    assert tiny_row.cost_partial is False

    zero_row = by_session["claude", "cl-zero"]
    assert zero_row.cost == 0.0
    assert zero_row.cost_partial is False


def test_cost_unknown_null_and_routed_provider_partial() -> None:
    day = date(2026, 7, 2)
    ts = _ms("2026-07-02T10:00:00+02:00")
    src = Path("/synthetic/pi/s.jsonl")
    facts = DayFacts(
        increments=(
            # Mixed row: one priced (anthropic) + one routed (factory) on the same model.
            UsageFact(
                "pi",
                "pi-mixed",
                "incremental",
                {"input_tokens": 1_000_000, "output_tokens": 0},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="anthropic",
                source=src,
                record_line=2,
                native_field="pi_message_usage",
                native_event_id="e1",
            ),
            UsageFact(
                "pi",
                "pi-mixed",
                "incremental",
                {"input_tokens": 2_000_000, "output_tokens": 0},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="Factory",
                source=src,
                record_line=3,
                native_field="pi_message_usage",
                native_event_id="e2",
            ),
            # Routed only: cost must be None (never 0) and cost_partial False.
            UsageFact(
                "pi",
                "pi-routed",
                "incremental",
                {"input_tokens": 1_000_000, "output_tokens": 0},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="devin",
                source=src,
                record_line=4,
                native_field="pi_message_usage",
                native_event_id="e3",
            ),
            # Duplicate of e1 with a routed provider: dropped by dedup, must not taint cost_partial.
            UsageFact(
                "pi",
                "pi-clean",
                "incremental",
                {"input_tokens": 1_000_000, "output_tokens": 0},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="anthropic",
                source=src,
                record_line=5,
                native_field="pi_message_usage",
                native_event_id="e-dup",
            ),
            UsageFact(
                "pi",
                "pi-clean",
                "incremental",
                {"input_tokens": 1_000_000, "output_tokens": 0},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                provider="factory",
                source=src,
                record_line=6,
                native_field="pi_message_usage",
                native_event_id="e-dup",
            ),
            # Unknown model -> None, cost_partial False.
            UsageFact(
                "pi",
                "pi-unknown",
                "incremental",
                {"input_tokens": 500_000, "output_tokens": 100_000},
                timestamp_ms=ts,
                model="no-such-model-9",
                provider="anthropic",
                source=src,
                record_line=7,
                native_field="pi_message_usage",
                native_event_id="e4",
            ),
            # Null model -> None, cost_partial False.
            UsageFact(
                "pi",
                "pi-null",
                "incremental",
                {"input_tokens": 500_000, "output_tokens": 100_000},
                timestamp_ms=ts,
                model=None,
                provider="anthropic",
                source=src,
                record_line=8,
                native_field="pi_message_usage",
                native_event_id="e5",
            ),
        ),
        observations=(),
        unallocated=(),
    )
    result = count_day(facts, [SourceCoverageInput(harness="pi")], day=day, zone=BERLIN)
    by_session = {r.session_id: r for r in result.totals}

    mixed = by_session["pi-mixed"]
    assert (mixed.input, mixed.requests) == (3_000_000, 2)
    assert mixed.cost == pytest.approx(5.0)
    assert mixed.cost_partial is True

    routed = by_session["pi-routed"]
    assert routed.cost is None
    assert routed.cost_partial is False

    clean = by_session["pi-clean"]
    assert clean.cost == pytest.approx(5.0)
    assert clean.cost_partial is False

    assert by_session["pi-unknown"].cost is None
    assert by_session["pi-unknown"].cost_partial is False
    assert by_session["pi-null"].cost is None
    assert by_session["pi-null"].cost_partial is False


def test_cli_totals_cost_all_harnesses_key_order_and_local_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    claude_dir = root / "claude"
    claude_projects = claude_dir / "projects"
    codex_dir = root / "codex"
    pi_dir = root / "pi"
    agy_dir = root / "antigravity"
    xdg_data = root / "xdg_data"

    cl_sid = "11111111-1111-4111-8111-111111111111"
    cx_sid = "22222222-2222-4222-8222-222222222222"
    pi_sid = "33333333-3333-4333-8333-333333333333"
    ag_sid = "44444444-4444-4444-8444-444444444444"

    _jsonl(
        claude_projects / "proj" / f"{cl_sid}.jsonl",
        {
            "type": "assistant",
            "sessionId": cl_sid,
            "cwd": CWD,
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {
                "id": "msg-1",
                "model": "claude-opus-5-6",
                "usage": {
                    "input_tokens": 10_000,
                    "output_tokens": 2_000,
                    "cache_read_input_tokens": 50_000,
                    "cache_creation_input_tokens": 15_000,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 5_000,
                        "ephemeral_1h_input_tokens": 10_000,
                    },
                },
            },
        },
        {
            "type": "assistant",
            "sessionId": cl_sid,
            "cwd": CWD,
            "timestamp": "2026-07-02T10:05:00Z",
            "message": {
                "id": "msg-2",
                "model": "claude-opus-5-6",
                "usage": {
                    "input_tokens": 5_000,
                    "output_tokens": 1_000,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 4_000,
                },
            },
        },
    )
    _jsonl(
        codex_dir / "sessions/2026/07/02" / f"rollout-2026-07-02T10-00-00-{cx_sid}.jsonl",
        {"type": "session_meta", "payload": {"id": cx_sid, "cwd": CWD}},
        {"type": "turn_context", "payload": {"model": "gpt-6.3-astra", "effort": "medium"}},
        {
            "type": "event_msg",
            "timestamp": "2026-07-02T10:00:00Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": 20_000,
                        "cached_input_tokens": 12_000,
                        "output_tokens": 3_000,
                        "total_tokens": 23_000,
                    },
                    "total_token_usage": {
                        "input_tokens": 20_000,
                        "cached_input_tokens": 12_000,
                        "output_tokens": 3_000,
                        "total_tokens": 23_000,
                    },
                },
            },
        },
    )
    _jsonl(
        pi_dir / "proj" / f"2026-07-02T10-00-00.000Z_{pi_sid}.jsonl",
        {"type": "session", "version": 3, "id": pi_sid, "cwd": CWD},
        {
            "type": "message",
            "id": "pi-1",
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {
                "role": "assistant",
                "timestamp": _ms("2026-07-02T10:00:00+00:00"),
                "model": "claude-sonnet-5",
                "responseModel": "claude-sonnet-5",
                "provider": "anthropic",
                "usage": {"input": 10_000, "output": 1_000, "cacheRead": 20_000, "cacheWrite": 0},
            },
        },
        {
            "type": "message",
            "id": "pi-2",
            "timestamp": "2026-07-02T10:01:00Z",
            "message": {
                "role": "assistant",
                "timestamp": _ms("2026-07-02T10:01:00+00:00"),
                "model": "claude-sonnet-5",
                "responseModel": "claude-sonnet-5",
                "provider": "factory",
                "usage": {"input": 5_000, "output": 500, "cacheRead": 0, "cacheWrite": 0},
            },
        },
    )
    _jsonl(
        agy_dir / "brain" / ag_sid / ".system_generated/logs/transcript_full.jsonl",
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-07-02T10:00:00Z",
            "model": "gemini-4-neon-medium",
            "input_tokens": 10_000,
            "output_tokens": 1_000,
            "cache_read_tokens": 5_000,
        },
    )

    sources = (
        "--source",
        "claude",
        "exclusive",
        str(claude_projects),
        "--source",
        "codex",
        "exclusive",
        str(codex_dir),
        "--source",
        "pi",
        "exclusive",
        str(pi_dir),
        "--source",
        "antigravity",
        "exclusive",
        str(agy_dir),
    )

    # Raw form without --totals stays free of prices.
    raw_doc = _json(_run(*sources, "--day", "2026-07-02", "--zone", "UTC"))
    for row in raw_doc["increments"]:
        assert "cost" not in row
        assert "cost_partial" not in row

    # Totals form carries cost and cost_partial on every row in fixed key order.
    totals_doc = _json(_run(*sources, "--day", "2026-07-02", "--zone", "UTC", "--totals"))
    assert (totals_doc["version"], totals_doc["complete"], totals_doc["day_complete"]) == (
        1,
        True,
        True,
    )
    expected_keys = [
        "harness",
        "session_id",
        "parent_session_id",
        "root_session_id",
        "model",
        "input",
        "output",
        "cache_read",
        "cache_write",
        "requests",
        "cost",
        "cost_partial",
    ]
    for row in totals_doc["totals"]:
        assert list(row.keys()) == expected_keys

    by_harness = {row["harness"]: row for row in totals_doc["totals"]}

    expected_claude = (
        15_000 * 5 / 1e6
        + 3_000 * 25 / 1e6
        + 10_000 * 10 / 1e6
        + (5_000 + 4_000) * 6.25 / 1e6
        + 50_000 * 0.5 / 1e6
    )
    expected_codex = 8_000 * 8 / 1e6 + 3_000 * 40 / 1e6 + 12_000 * 0.4 / 1e6
    expected_pi = 10_000 * 3 / 1e6 + 1_000 * 15 / 1e6 + 20_000 * 0.3 / 1e6
    expected_agy = 10_000 * 3 / 1e6 + 1_000 * 15 / 1e6 + 5_000 * 0.15 / 1e6

    assert by_harness["claude"]["cost"] == pytest.approx(expected_claude)
    assert by_harness["claude"]["cost_partial"] is False
    assert by_harness["codex"]["cost"] == pytest.approx(expected_codex)
    assert by_harness["codex"]["cost_partial"] is False
    assert by_harness["pi"]["cost"] == pytest.approx(expected_pi)
    assert by_harness["pi"]["cost_partial"] is True
    assert by_harness["antigravity"]["cost"] == pytest.approx(expected_agy)
    assert by_harness["antigravity"]["cost_partial"] is False

    # Parity with `rl usage local --json` on the same made-up Claude, Codex, and Pi stores.
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(claude_projects))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(codex_dir / "sessions"))
    monkeypatch.setenv("PI_SESSIONS_DIR", str(pi_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    code, out, err = rl(
        capsys,
        "usage",
        "local",
        "--source",
        "claude",
        "--source",
        "codex",
        "--source",
        "pi",
        "--by",
        "source",
        "--json",
    )
    assert (code, err) == (0, "")
    local_doc = json.loads(out)
    local_by_source = {row["key"]: row for row in local_doc["rows"]}
    assert local_by_source["claude"]["cost"] == round(by_harness["claude"]["cost"], 2)
    assert local_by_source["codex"]["cost"] == round(by_harness["codex"]["cost"], 2)
    assert local_by_source["pi"]["cost"] == round(by_harness["pi"]["cost"], 2)
    assert local_by_source["pi"]["cost_partial"] is True


def _claude_msg(
    sid: str,
    msg_id: str,
    *,
    inp: int = 100,
    out: int = 20,
    cwd: str = CWD,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "type": "assistant",
        "sessionId": sid,
        "cwd": cwd,
        "timestamp": "2026-07-02T10:00:00Z",
        "message": {
            "id": msg_id,
            "model": "claude-opus-5-6",
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        },
    }
    if extra:
        row.update(extra)
    return row


def _day_model_sums(
    doc: dict[str, Any],
) -> dict[tuple[str, str | None], tuple[int, int, int, int, int]]:
    sums: dict[tuple[str, str | None], list[int]] = {}
    for row in doc["totals"]:
        key = (row["harness"], row["model"])
        acc = sums.setdefault(key, [0, 0, 0, 0, 0])
        acc[0] += row["input"]
        acc[1] += row["output"]
        acc[2] += row["cache_read"]
        acc[3] += row["cache_write"]
        acc[4] += row["requests"]
    return {k: (v[0], v[1], v[2], v[3], v[4]) for k, v in sums.items()}


def test_count_day_claude_copied_rows_pure_precedence() -> None:
    day = date(2026, 7, 2)
    ts = _ms("2026-07-02T12:00:00+02:00")
    copy_before = Path("/synthetic/claude/01-copy.jsonl")
    orig = Path("/synthetic/claude/02-orig.jsonl")
    copy_after = Path("/synthetic/claude/03-copy.jsonl")

    facts = DayFacts(
        increments=(
            UsageFact(
                "claude",
                "copy-before",
                "incremental",
                {"input_tokens": 100, "output_tokens": 5},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=copy_before,
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg_shared",
            ),
            UsageFact(
                "claude",
                "copy-before",
                "incremental",
                {"input_tokens": 100, "output_tokens": 25},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=copy_before,
                record_line=3,
                native_field="claude_message_usage",
                native_event_id="msg_shared",
            ),
            UsageFact(
                "claude",
                "orig",
                "incremental",
                {"input_tokens": 100, "output_tokens": 5},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=orig,
                record_line=4,
                native_field="claude_message_usage",
                native_event_id="msg_shared",
            ),
            UsageFact(
                "claude",
                "orig",
                "incremental",
                {"input_tokens": 100, "output_tokens": 25},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=orig,
                record_line=5,
                native_field="claude_message_usage",
                native_event_id="msg_shared",
            ),
            UsageFact(
                "claude",
                "copy-before",
                "incremental",
                {"input_tokens": 40, "output_tokens": 10},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=copy_before,
                record_line=6,
                native_field="claude_message_usage",
                native_event_id="msg_all_copied",
            ),
            UsageFact(
                "claude",
                "copy-after",
                "incremental",
                {"input_tokens": 40, "output_tokens": 10},
                timestamp_ms=ts,
                model="claude-opus-5-6",
                source=copy_after,
                record_line=2,
                native_field="claude_message_usage",
                native_event_id="msg_all_copied",
            ),
        ),
        observations=(),
        unallocated=(),
    )

    result = count_day(
        facts,
        [SourceCoverageInput(harness="claude")],
        day=day,
        zone=BERLIN,
        claude_copied_rows={
            (str(copy_before), 3),
            (str(copy_before), 6),
            (str(copy_after), 2),
        },
    )
    assert [(t.session_id, t.input, t.output, t.requests) for t in result.totals] == [
        ("copy-before", 40, 10, 1),
        ("orig", 100, 25, 1),
    ]


@pytest.mark.parametrize(
    "copy_marker",
    [
        lambda orig_id: {"requestSessionId": orig_id},
        lambda orig_id: {"requestSessionId": orig_id.upper()},
        lambda orig_id: {"forkedFrom": {"sessionId": orig_id.upper(), "messageUuid": "u1"}},
    ],
    ids=["requestSessionId", "requestSessionId-case-insensitive", "forkedFrom-case-insensitive"],
)
def test_claude_copied_message_credits_original_before_and_after_in_path_order(
    tmp_path: Path, copy_marker: Any
) -> None:
    projects = tmp_path.resolve() / "claude"
    orig_id = "55555555-aaaa-4555-8555-555555555555"
    copy_before_id = "11111111-bbbb-4111-8111-111111111111"
    copy_after_id = "99999999-cccc-4999-8999-999999999999"

    _jsonl(
        projects / "proj" / f"{orig_id}.jsonl",
        _claude_msg(orig_id, "msg_orig", inp=100, out=5),
        _claude_msg(orig_id, "msg_orig", inp=100, out=25),
        _claude_msg(
            orig_id,
            "msg_self_marker",
            inp=50,
            out=10,
            extra=copy_marker(orig_id),
        ),
    )
    _jsonl(
        projects / "proj" / f"{copy_before_id}.jsonl",
        _claude_msg(copy_before_id, "msg_orig", inp=100, out=5, extra=copy_marker(orig_id)),
        _claude_msg(copy_before_id, "msg_orig", inp=100, out=25, extra=copy_marker(orig_id)),
        _claude_msg(copy_before_id, "msg_self_marker", inp=50, out=10, extra=copy_marker(orig_id)),
        _claude_msg(copy_before_id, "msg_copy_before", inp=200, out=30),
    )
    _jsonl(
        projects / "proj" / f"{copy_after_id}.jsonl",
        _claude_msg(copy_after_id, "msg_orig", inp=100, out=25, extra=copy_marker(orig_id)),
        _claude_msg(copy_after_id, "msg_copy_after", inp=300, out=40),
    )

    doc = _json(_run("--source", "claude", "exclusive", str(projects), *DAY_ARGS, "--totals"))
    assert (doc["complete"], doc["day_complete"]) == (True, True)
    by_session = {
        row["session_id"]: (row["input"], row["output"], row["requests"]) for row in doc["totals"]
    }
    assert by_session == {
        copy_before_id: (200, 30, 1),
        orig_id: (150, 35, 2),
        copy_after_id: (300, 40, 1),
    }
    assert _day_model_sums(doc) == {("claude", "claude-opus-5-6"): (650, 105, 0, 0, 4)}


def test_claude_copy_of_copy_credits_each_message_to_origin_session(tmp_path: Path) -> None:
    projects = tmp_path.resolve() / "claude"
    orig_id = "55555555-5555-4555-8555-555555555555"
    fork1_id = "99999999-9999-4999-8999-999999999999"
    fork2_id = "00000000-0000-4000-8000-000000000001"

    _jsonl(
        projects / "proj" / f"{orig_id}.jsonl",
        _claude_msg(orig_id, "msg_orig", inp=111, out=21),
    )
    _jsonl(
        projects / "proj" / f"{fork1_id}.jsonl",
        _claude_msg(fork1_id, "msg_orig", inp=111, out=21, extra={"requestSessionId": orig_id}),
        _claude_msg(fork1_id, "msg_fork1", inp=222, out=22),
    )
    _jsonl(
        projects / "proj" / f"{fork2_id}.jsonl",
        _claude_msg(fork2_id, "msg_orig", inp=111, out=21, extra={"requestSessionId": orig_id}),
        _claude_msg(fork2_id, "msg_fork1", inp=222, out=22, extra={"requestSessionId": fork1_id}),
        _claude_msg(fork2_id, "msg_fork2", inp=333, out=23),
    )

    doc = _json(_run("--source", "claude", "exclusive", str(projects), *DAY_ARGS, "--totals"))
    assert (doc["complete"], doc["day_complete"]) == (True, True)
    by_session = {
        row["session_id"]: (row["input"], row["output"], row["requests"]) for row in doc["totals"]
    }
    assert by_session == {
        fork2_id: (333, 23, 1),
        orig_id: (111, 21, 1),
        fork1_id: (222, 22, 1),
    }
    assert _day_model_sums(doc) == {("claude", "claude-opus-5-6"): (666, 66, 0, 0, 3)}


def test_claude_missing_original_keeps_single_copy_and_uses_path_order_for_multiple_copies(
    tmp_path: Path,
) -> None:
    projects = tmp_path.resolve() / "claude"
    missing_orig = "55555555-5555-4555-8555-555555555555"
    copy_a = "22222222-2222-4222-8222-222222222222"
    copy_b = "88888888-8888-4888-8888-888888888888"

    _jsonl(
        projects / "proj" / f"{copy_b}.jsonl",
        _claude_msg(copy_b, "msg_orig", inp=111, out=21, extra={"requestSessionId": missing_orig}),
    )
    single_doc = _json(
        _run("--source", "claude", "exclusive", str(projects), *DAY_ARGS, "--totals")
    )
    assert [
        (r["session_id"], r["input"], r["output"], r["requests"]) for r in single_doc["totals"]
    ] == [(copy_b, 111, 21, 1)]

    _jsonl(
        projects / "proj" / f"{copy_a}.jsonl",
        _claude_msg(copy_a, "msg_orig", inp=111, out=21, extra={"requestSessionId": missing_orig}),
    )
    both_doc = _json(_run("--source", "claude", "exclusive", str(projects), *DAY_ARGS, "--totals"))
    assert [
        (r["session_id"], r["input"], r["output"], r["requests"]) for r in both_doc["totals"]
    ] == [(copy_a, 111, 21, 1)]
    assert _day_model_sums(both_doc) == _day_model_sums(single_doc)


def test_claude_ringleader_fork_gets_fresh_message_id_and_leaves_original_credit_intact(
    tmp_path: Path,
) -> None:
    from ringleader.portability.capabilities import NativeRoots, TargetRequest
    from ringleader.portability.claude import PROFILE, ClaudeAdapter, read
    from ringleader.portability.model import Identity

    root = tmp_path.resolve()
    projects = root / "claude" / "projects"
    orig_id = "55555555-5555-4555-8555-555555555555"
    fork_id = "11111111-1111-4111-8111-111111111111"
    work_dir = root / "work"
    work_dir.mkdir()

    orig_path = _jsonl(
        projects / "proj" / f"{orig_id}.jsonl",
        {
            "type": "user",
            "uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "parentUuid": None,
            "sessionId": orig_id,
            "cwd": str(work_dir),
            "timestamp": "2026-07-02T10:00:00Z",
            "message": {"role": "user", "content": "hello"},
        },
        {
            "type": "assistant",
            "uuid": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "parentUuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "sessionId": orig_id,
            "cwd": str(work_dir),
            "timestamp": "2026-07-02T10:00:01Z",
            "message": {
                "id": "msg_orig_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-6",
                "content": [{"type": "text", "text": "answer"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 120, "output_tokens": 30},
            },
        },
    )
    conversation = read(orig_path.read_bytes(), Identity("claude-code", orig_id))
    stage = ClaudeAdapter().stage(
        conversation,
        TargetRequest(
            identity=Identity("claude-code", fork_id),
            roots=NativeRoots(
                root / "claude", root / "claude", work_dir, root / "cfg", root / "cache"
            ),
            profile=PROFILE,
            title="Fork of orig",
        ),
    )
    (staged_file,) = stage.files
    fork_path = root / "claude" / staged_file.relative_path
    fork_path.parent.mkdir(parents=True, exist_ok=True)
    fork_path.write_bytes(staged_file.data)

    fork_assistant_rows = [
        row
        for line in fork_path.read_text(encoding="utf-8").splitlines()
        if (row := json.loads(line)).get("type") == "assistant"
    ]
    assert len(fork_assistant_rows) == 1
    assert fork_assistant_rows[0]["message"]["id"] != "msg_orig_1"
    assert fork_assistant_rows[0]["message"]["usage"] == {"input_tokens": 0, "output_tokens": 0}

    doc = _json(_run("--source", "claude", "exclusive", str(projects), *DAY_ARGS, "--totals"))
    assert (doc["complete"], doc["day_complete"]) == (True, True)
    by_session = {row["session_id"]: row for row in doc["totals"]}
    assert (
        by_session[orig_id]["input"],
        by_session[orig_id]["output"],
        by_session[orig_id]["requests"],
    ) == (120, 30, 1)
    assert (
        by_session[fork_id]["input"],
        by_session[fork_id]["output"],
    ) == (0, 0)


def test_claude_folder_filter_after_origin_dedup_credits_original_folder_without_double_count(
    tmp_path: Path,
) -> None:
    projects = tmp_path.resolve() / "claude"
    orig_id = "55555555-5555-4555-8555-555555555555"
    copy_id = "11111111-1111-4111-8111-111111111111"
    orig_dir = "/synthetic/repo-orig"
    copy_dir = "/synthetic/repo-copy"

    _jsonl(
        projects / "proj-orig" / f"{orig_id}.jsonl",
        _claude_msg(orig_id, "msg_orig", inp=150, out=30, cwd=orig_dir),
    )
    _jsonl(
        projects / "proj-copy" / f"{copy_id}.jsonl",
        _claude_msg(
            copy_id,
            "msg_orig",
            inp=150,
            out=30,
            cwd=copy_dir,
            extra={"requestSessionId": orig_id},
        ),
        _claude_msg(copy_id, "msg_copy_own", inp=70, out=15, cwd=copy_dir),
    )

    all_doc = _json(_run("--source", "claude", "exclusive", str(projects), *DAY_ARGS, "--totals"))
    orig_doc = _json(
        _run(
            "--source",
            "claude",
            "exclusive",
            str(projects),
            "--folder",
            orig_dir,
            *DAY_ARGS,
            "--totals",
        )
    )
    copy_doc = _json(
        _run(
            "--source",
            "claude",
            "exclusive",
            str(projects),
            "--folder",
            copy_dir,
            *DAY_ARGS,
            "--totals",
        )
    )

    assert [
        (r["session_id"], r["input"], r["output"], r["requests"]) for r in orig_doc["totals"]
    ] == [(orig_id, 150, 30, 1)]
    assert [
        (r["session_id"], r["input"], r["output"], r["requests"]) for r in copy_doc["totals"]
    ] == [(copy_id, 70, 15, 1)]
    assert (
        orig_doc["totals"][0]["input"] + copy_doc["totals"][0]["input"],
        orig_doc["totals"][0]["output"] + copy_doc["totals"][0]["output"],
        orig_doc["totals"][0]["requests"] + copy_doc["totals"][0]["requests"],
    ) == (
        sum(r["input"] for r in all_doc["totals"]),
        sum(r["output"] for r in all_doc["totals"]),
        sum(r["requests"] for r in all_doc["totals"]),
    )


@pytest.mark.parametrize(
    "mutation",
    ["deleted", "deleted_later_copy", "symlink", "changed_message_id", "truncated", "malformed"],
)
def test_claude_second_look_missing_or_changed_file_falls_back_to_path_order_without_gap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mutation: str,
) -> None:
    projects = tmp_path.resolve() / "claude"
    orig_id = "55555555-5555-4555-8555-555555555555"
    copy_id = "11111111-1111-4111-8111-111111111111"
    later_copy_id = "22222222-2222-4222-8222-222222222222"

    _jsonl(
        projects / "proj" / f"{orig_id}.jsonl",
        _claude_msg(orig_id, "msg_orig", inp=100, out=25),
    )
    copy_path = _jsonl(
        projects / "proj" / f"{copy_id}.jsonl",
        _claude_msg(copy_id, "msg_orig", inp=100, out=25, extra={"requestSessionId": orig_id}),
    )
    later_copy_path = (
        _jsonl(
            projects / "proj" / f"{later_copy_id}.jsonl",
            _claude_msg(
                later_copy_id, "msg_orig", inp=100, out=25, extra={"requestSessionId": orig_id}
            ),
        )
        if mutation == "deleted_later_copy"
        else None
    )

    real_read_usage = daily_cli.read_usage

    def read_then_mutate(*args: Any, **kwargs: Any) -> Any:
        result = real_read_usage(*args, **kwargs)
        if mutation == "deleted":
            copy_path.unlink()
        elif mutation == "deleted_later_copy" and later_copy_path is not None:
            later_copy_path.unlink()
        elif mutation == "symlink":
            symlink_target = tmp_path / "copy-target.jsonl"
            copy_path.rename(symlink_target)
            copy_path.symlink_to(symlink_target)
        elif mutation == "changed_message_id":
            _jsonl(
                copy_path,
                _claude_msg(
                    copy_id, "msg_different", inp=100, out=25, extra={"requestSessionId": orig_id}
                ),
            )
        elif mutation == "truncated":
            copy_path.write_text("", encoding="utf-8")
        elif mutation == "malformed":
            copy_path.write_text("{not-json\n", encoding="utf-8")
        return result

    monkeypatch.setattr(daily_cli, "read_usage", read_then_mutate)
    code, out, err = rl(
        capsys,
        "usage",
        "daily",
        "--source",
        "claude",
        "exclusive",
        str(projects),
        *DAY_ARGS,
        "--totals",
    )
    assert (code, err) == (0, "")
    doc = json.loads(out)
    assert (doc["complete"], doc["day_complete"]) == (True, True)
    assert doc["coverage"][0]["gaps"] == {}
    assert [(r["session_id"], r["input"], r["output"], r["requests"]) for r in doc["totals"]] == [
        (copy_id, 100, 25, 1)
    ]
