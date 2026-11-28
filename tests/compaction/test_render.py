import json
from pathlib import Path
from typing import Any

import pytest
from ringleader.compaction.render import (
    RESULT_HEAD_CHARS,
    RESULT_TAIL_CHARS,
    TOOL_ARGS_CHARS,
    render_for_compaction,
)
from tests.compaction.test_redact import COMMAND_SECRETS

from zstd_helpers import compress_like_codex

SECRET = "ghp_" + "Zx9" * 12


def _write(path: Path, records: list[Any], *, extra: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n" + extra, encoding="utf-8")
    return path


def _user(content: Any, **extra: Any) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def _assistant(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}}


def _claude_session(tmp_path: Path) -> Path:
    long_output = "HEAD" + "m" * 5_000 + "TAIL"
    return _write(
        tmp_path / "proj" / "sess-1.jsonl",
        [
            {"type": "custom-title", "customTitle": "t"},
            _user("Earlier work summarised here", isCompactSummary=True),
            _user("skill body injected", isMeta=True),
            {"type": "system", "content": "hook output"},
            {"type": "attachment", "attachment": {"type": "file", "content": "attached"}},
            _user("please fix the login bug"),
            _assistant({"type": "thinking", "thinking": "private musing"}),
            _assistant({"type": "text", "text": "Looking into it."}),
            _assistant(
                {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"cmd": "a" * 1_000}}
            ),
            {
                **_user([{"type": "tool_result", "tool_use_id": "tu1", "content": long_output}]),
                "toolUseResult": {"stdout": "DUPLICATE-OUTPUT"},
            },
            _assistant({"type": "text", "text": "Fixed it."}),
            _user([{"type": "text", "text": "thanks"}]),
        ],
    )


def test_claude_transcript_renders_turns_tools_and_summary(tmp_path):
    rendered = render_for_compaction({"source": "claude-code"}, _claude_session(tmp_path))
    text = rendered.text
    assert text.startswith("## EARLIER SUMMARY\nEarlier work summarised here")
    assert "## USER\n\nplease fix the login bug" in text
    assert "## ASSISTANT\n\nLooking into it." in text
    assert "### TOOL Bash\n" in text
    assert "### TOOL Bash result\nHEAD" in text
    assert "chars elided ...]" in text
    assert "TAIL" in text
    assert "Fixed it." in text
    assert "## USER\n\nthanks" in text
    assert rendered.turns == 3
    assert rendered.skipped_lines == 0
    for dropped in ("private musing", "skill body", "hook output", "attached", "DUPLICATE"):
        assert dropped not in text


def test_tool_arguments_and_results_are_truncated(tmp_path):
    text = render_for_compaction({"source": "claude-code"}, _claude_session(tmp_path)).text
    call = text.split("### TOOL Bash\n", 1)[1].split("\n[...", 1)[0]
    assert len(call) == TOOL_ARGS_CHARS
    result = text.split("### TOOL Bash result\n", 1)[1].split("\n\n", 1)[0]
    assert result.startswith("HEAD" + "m" * (RESULT_HEAD_CHARS - 4) + "\n[... ")
    assert result.endswith("m" * (RESULT_TAIL_CHARS - 4) + "TAIL")


def test_claude_subagents_are_appended_text_only(tmp_path):
    transcript = _claude_session(tmp_path)
    subagents = transcript.with_suffix("") / "subagents"
    _write(
        subagents / "agent-abc123.jsonl",
        [
            {**_user("investigate the auth module"), "timestamp": "2026-01-01T00:00:00Z"},
            _assistant({"type": "tool_use", "id": "s1", "name": "Grep", "input": {"q": "x"}}),
            _user([{"type": "tool_result", "tool_use_id": "s1", "content": "grep noise"}]),
            _assistant({"type": "text", "text": "The bug is in session.py"}),
        ],
    )
    (subagents / "agent-abc123.meta.json").write_text(
        json.dumps({"agentType": "Explore", "description": "find the bug"}), encoding="utf-8"
    )
    rendered = render_for_compaction({"source": "claude-code"}, transcript)
    section = rendered.text.split("## SUBAGENT abc123\n", 1)[1]
    assert section.startswith("_Explore: find the bug_\n")
    assert "### USER\n\ninvestigate the auth module" in section
    assert "### ASSISTANT\n\nThe bug is in session.py" in section
    assert "grep noise" not in section
    assert "Grep" not in section
    assert rendered.turns == 3
    assert rendered.raw_bytes == sum(p.stat().st_size for p in [transcript, *subagents.iterdir()])


def test_malformed_lines_are_counted_as_skipped(tmp_path):
    transcript = _write(
        tmp_path / "s.jsonl",
        [_user("hello"), "{not json", "[1, 2]", {"no": "type"}, {"type": "user", "message": 3}],
        extra='{"truncated": ',
    )
    rendered = render_for_compaction({"source": "claude-code"}, transcript)
    assert rendered.skipped_lines == 5
    assert rendered.turns == 1


def test_transcript_stat_records_size_and_mtime(tmp_path):
    transcript = _claude_session(tmp_path)
    st = transcript.stat()
    rendered = render_for_compaction({"source": "claude-code"}, transcript)
    assert rendered.transcript_stat == (st.st_size, st.st_mtime_ns)


def _codex_rollout(path: Path) -> Path:
    def item(payload: dict[str, Any]) -> dict[str, Any]:
        return {"type": "response_item", "payload": payload}

    def message(role: str, text: str) -> dict[str, Any]:
        kind = "output_text" if role == "assistant" else "input_text"
        return item({"type": "message", "role": role, "content": [{"type": kind, "text": text}]})

    return _write(
        path,
        [
            {"type": "session_meta", "payload": {"id": "r1", "cwd": "/w"}},
            message("developer", "sandbox rules"),
            message("user", "<environment_context>\n<cwd>/w</cwd>"),
            message("user", "run the tests"),
            item({"type": "reasoning", "summary": [{"type": "summary_text", "text": "ponder"}]}),
            item(
                {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "c1",
                    "arguments": json.dumps({"cmd": "just test"}),
                }
            ),
            item({"type": "function_call_output", "call_id": "c1", "output": "12 passed"}),
            item(
                {
                    "type": "custom_tool_call",
                    "name": "apply_patch",
                    "call_id": "c2",
                    "input": "*** Begin Patch",
                }
            ),
            item(
                {
                    "type": "custom_tool_call_output",
                    "call_id": "c2",
                    "output": [{"type": "input_text", "text": "Success"}],
                }
            ),
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "dup"}},
            message("assistant", "All green."),
        ],
    )


@pytest.mark.parametrize("compressed", [False, True])
def test_codex_rollout_renders_calls_and_drops_reasoning(tmp_path, compressed):
    transcript = _codex_rollout(tmp_path / "rollout-2026-01-01T00-00-00-r1.jsonl")
    if compressed:
        transcript = compress_like_codex(transcript)
    rendered = render_for_compaction({"source": "codex"}, transcript)
    text = rendered.text
    assert "## USER\n\nrun the tests" in text
    assert '### TOOL exec_command\n{"cmd": "just test"}' in text
    assert "### TOOL exec_command result\n12 passed" in text
    assert "### TOOL apply_patch\n*** Begin Patch" in text
    assert "### TOOL apply_patch result\nSuccess" in text
    assert "### TOOL apply_patch result\nSuccess\n\nAll green.\n" in text
    assert rendered.turns == 2
    for dropped in ("ponder", "sandbox rules", "environment_context", "dup"):
        assert dropped not in text


def test_text_only_sources_render_the_given_path_not_the_recorded_file(tmp_path):
    decoy = _write(
        tmp_path / "live" / "decoy.jsonl",
        [{"type": "message", "message": {"role": "user", "content": "DECOY"}}],
    )
    archived = _write(
        tmp_path / "archive" / "s.jsonl",
        [
            {"type": "session", "id": "s"},
            {"type": "message", "message": {"role": "user", "content": "why the 401"}},
            {"type": "message", "message": {"role": "assistant", "content": "token expired"}},
            "garbage",
        ],
    )
    record = {"source": "pi", "file": str(decoy), "thread": {"file": str(decoy)}}
    rendered = render_for_compaction(record, archived)
    assert "## USER\n\nwhy the 401" in rendered.text
    assert "## ASSISTANT\n\ntoken expired" in rendered.text
    assert "DECOY" not in rendered.text
    assert rendered.turns == 2
    assert rendered.skipped_lines == 1


def test_secrets_are_redacted_before_truncation(tmp_path):
    cut_point = RESULT_HEAD_CHARS - 15
    output = "x" * cut_point + " " + SECRET + " " + "y" * 5_000
    transcript = _write(
        tmp_path / "s.jsonl",
        [
            _user(f"my token is {SECRET}"),
            _assistant({"type": "tool_use", "id": "t", "name": "Read", "input": {"k": SECRET}}),
            _user([{"type": "tool_result", "tool_use_id": "t", "content": output}]),
        ],
    )
    text = render_for_compaction({"source": "claude-code"}, transcript).text
    assert "Zx9" not in text
    assert "ghp_" not in text
    assert text.count("[REDACTED:github_token]") == 2
    assert "x" * cut_point + " [REDACTED:git" in text


def test_redactions_are_counted_across_every_path(tmp_path):
    transcript = _write(
        tmp_path / "s.jsonl",
        [
            _user(f"my token is {SECRET}"),
            _assistant(
                {
                    "type": "tool_use",
                    "id": "t",
                    "name": "Bash",
                    "input": {"command": 'export OPENAI_API_KEY="' + "Ab3" * 12 + '"'},
                }
            ),
            _user([{"type": "tool_result", "tool_use_id": "t", "content": SECRET}]),
        ],
    )
    subagents = tmp_path / "s" / "subagents"
    _write(subagents / "agent-a1.jsonl", [_user(f"sub {SECRET}")])
    rendered = render_for_compaction({"source": "claude-code"}, transcript)
    assert rendered.redactions == 4
    assert "Ab3Ab3" not in rendered.text
    assert "Zx9" not in rendered.text


@pytest.mark.parametrize(("kind", "command", "secret"), COMMAND_SECRETS)
def test_command_credentials_in_a_claude_tool_call_are_redacted(tmp_path, kind, command, secret):
    tool_use = {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": command}}
    transcript = _write(tmp_path / "s.jsonl", [_user("run it"), _assistant(tool_use)])
    rendered = render_for_compaction({"source": "claude-code"}, transcript)
    assert secret not in rendered.text
    assert f"[REDACTED:{kind}]" in rendered.text
    assert rendered.redactions == 1


def test_codex_arguments_outputs_and_subagent_messages_are_redacted(tmp_path):
    def item(payload):
        return {"type": "response_item", "payload": payload}

    transcript = _write(
        tmp_path / "rollout.jsonl",
        [
            item(
                {
                    "type": "function_call",
                    "name": "exec",
                    "call_id": "c1",
                    "arguments": json.dumps({"cmd": 'DB_PASSWORD="' + "Ab3" * 12 + '"'}),
                }
            ),
            item({"type": "function_call_output", "call_id": "c1", "output": SECRET}),
            item(
                {
                    "type": "agent_message",
                    "author": "/root/worker",
                    "content": [{"type": "output_text", "text": f"found {SECRET}"}],
                }
            ),
        ],
    )
    rendered = render_for_compaction({"source": "codex"}, transcript)
    assert rendered.redactions == 3
    assert "## SUBAGENT worker\nfound [REDACTED:github_token]" in rendered.text
    assert "Ab3Ab3" not in rendered.text


def test_text_only_path_redacts_and_counts(tmp_path):
    transcript = _write(
        tmp_path / "s.jsonl",
        [
            {"type": "message", "message": {"role": "user", "content": f"key {SECRET}"}},
            {"type": "message", "message": {"role": "assistant", "content": "ok"}},
            {"type": "message", "message": {"role": "assistant", "content": "again"}},
        ],
    )
    rendered = render_for_compaction({"source": "pi"}, transcript)
    assert rendered.redactions == 1
    assert "Zx9" not in rendered.text
    assert rendered.turns == 2


def test_unknown_record_types_count_as_skipped(tmp_path):
    transcript = _write(
        tmp_path / "s.jsonl",
        [_user("hi"), {"type": "brand-new"}, {"type": "custom-title", "customTitle": "t"}],
    )
    assert render_for_compaction({"source": "claude-code"}, transcript).skipped_lines == 1


def test_auto_compaction_subagent_is_not_rendered(tmp_path):
    transcript = _write(tmp_path / "s.jsonl", [_user("hi")])
    subagents = tmp_path / "s" / "subagents"
    _write(subagents / "agent-acompact-1.jsonl", [_user("COMPACTION INSTRUCTIONS")])
    rendered = render_for_compaction({"source": "claude-code"}, transcript)
    assert "COMPACTION INSTRUCTIONS" not in rendered.text
