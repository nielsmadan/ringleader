import json
from pathlib import Path

from slugline import Agent, SessionKey
from slugline.usage import (
    UsageAdmission,
    UsageCode,
    UsageCounts,
    UsageField,
    UsageKind,
    UsageSource,
    read_usage,
)


def test_read_usage_from_admitted_claude_root(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    project = root / "project"
    project.mkdir(parents=True)
    transcript = project / "11111111-1111-4111-8111-111111111111.jsonl"
    record = {
        "type": "assistant",
        "sessionId": "native-session-id",
        "timestamp": "2026-12-20T23:59:00Z",
        "message": {
            "id": "message-id",
            "usage": {
                "input_tokens": 0,
                "output_tokens": 8,
                "cache_creation_input_tokens": 5,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 4,
                    "ephemeral_1h_input_tokens": 1,
                },
            },
        },
    }
    transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")

    result = read_usage([UsageSource(Agent.CLAUDE, root, UsageAdmission.EXCLUSIVE)])

    assert result.complete
    assert len(result.coverage) == 1
    assert result.coverage[0].complete
    assert result.coverage[0].diagnostics == ()
    assert len(result.facts) == 1
    fact = result.facts[0]
    assert fact.session == SessionKey(Agent.CLAUDE, "native-session-id")
    assert fact.source == transcript
    assert fact.record_line == 1
    assert fact.native_event_id == "message-id"
    assert fact.native_field == UsageField.CLAUDE_MESSAGE_USAGE
    assert fact.kind == UsageKind.INCREMENTAL
    assert fact.timestamp_ms == 1797811140000
    assert fact.counts == UsageCounts(
        input_tokens=0,
        output_tokens=8,
        cache_write_input_tokens=5,
        cache_write_5m_input_tokens=4,
        cache_write_1h_input_tokens=1,
    )


def test_read_usage_skips_mixed_or_unknown_root(tmp_path: Path) -> None:
    root = tmp_path / "mixed"
    project = root / "project"
    project.mkdir(parents=True)
    transcript = project / "11111111-1111-4111-8111-111111111111.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "withheld-session",
                "message": {"usage": {"input_tokens": 9}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    result = read_usage([UsageSource(Agent.CLAUDE, root, UsageAdmission.MIXED_OR_UNKNOWN)])

    assert not result.complete
    assert result.facts == ()
    assert len(result.coverage) == 1
    assert result.coverage[0].root == root
    assert not result.coverage[0].complete
    assert [diagnostic.code for diagnostic in result.coverage[0].diagnostics] == [
        UsageCode.MIXED_OR_UNKNOWN
    ]
