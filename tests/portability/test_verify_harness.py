from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from ringleader.portability.verify.claude import retried_messages
from ringleader.portability.verify.codex import with_base_instructions
from ringleader.portability.verify.codex_client import Client, client
from ringleader.portability.verify.common import VerificationFailed, require_outside_checkout

FAKE_CODEX = """#!/usr/bin/env python3
import json
import os
import sys


def main():
    with open("codex-fake.pid", "w") as fh:
        fh.write(str(os.getpid()))
    try:
        behavior = open("behavior.txt").read().strip()
    except OSError:
        behavior = "ok"
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = message.get("method")
        msg_id = message.get("id")
        if method == "initialize":
            if behavior == "reject":
                reply = {"id": msg_id, "error": {"message": "rejected by fake codex"}}
            else:
                reply = {"id": msg_id, "result": {}}
            print(json.dumps(reply), flush=True)
        elif method == "initialized":
            continue
        elif behavior == "hang":
            sys.stderr.write("fake codex stalled on " + str(method) + "\\n")
            sys.stderr.flush()
        else:
            print(json.dumps({"id": msg_id, "result": {}}), flush=True)


if __name__ == "__main__":
    main()
"""


def install_fake_codex(base: Path, behavior: str) -> str:
    fake = base / "fake-codex"
    fake.write_text(FAKE_CODEX)
    fake.chmod(0o755)
    cwd = base / "work" / "cwd"
    cwd.mkdir(parents=True)
    (cwd / "behavior.txt").write_text(behavior)
    return str(fake)


def wait_for_pid(pid_file: Path) -> int:
    deadline = time.monotonic() + 5
    while not pid_file.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"{pid_file} was never created")
        time.sleep(0.02)
    return int(pid_file.read_text())


@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_codex_handshake_failure_terminates_the_app_server(tmp_path):
    executable = install_fake_codex(tmp_path, "reject")
    base = tmp_path / "work"

    with pytest.raises(VerificationFailed, match="rejected by fake codex"):
        Client(executable, base)

    pid = wait_for_pid(base / "cwd" / "codex-fake.pid")
    # _terminate() waits on the process before returning, so by the time __init__
    # finishes raising, the child should already be gone.
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_codex_rpc_timeout_message_includes_exit_code_and_stderr_tail(tmp_path, monkeypatch):
    from ringleader.portability.verify import codex_client

    monkeypatch.setattr(codex_client, "RPC_TIMEOUT", 2.0)
    executable = install_fake_codex(tmp_path, "hang")
    base = tmp_path / "work"

    with (
        client(executable, base) as session,
        pytest.raises(
            VerificationFailed,
            match=r"codex thread/list timed out \(exit=None, stderr tail: '[^']*stalled on thread/list[^']*'\)",
        ),
    ):
        session.call("thread/list", {"limit": 10})


def test_require_outside_checkout_refuses_a_path_inside_a_git_tree(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    inside = tmp_path / "repo" / "nested" / "verify"
    with pytest.raises(
        VerificationFailed, match="self-verification workdir must be outside any git checkout"
    ):
        require_outside_checkout(inside)
    outside = tmp_path / "scratch" / "verify"
    assert require_outside_checkout(outside) == outside.resolve()


def _messages_request(text):
    return {
        "path": "/v1/messages?beta=true",
        "body": {"messages": [{"role": "user", "content": text}]},
    }


def test_claude_retries_of_the_same_request_count_as_one_capture():
    bodies = [_messages_request("hi"), _messages_request("hi"), _messages_request("hi")]
    assert retried_messages(bodies, "native") == [{"role": "user", "content": "hi"}]


def test_claude_retries_that_change_the_messages_fail_verification():
    with pytest.raises(VerificationFailed, match="client retries resend the same messages"):
        retried_messages([_messages_request("hi"), _messages_request("bye")], "native")


def _developer(text):
    return {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": text}],
    }


def test_codex_base_instructions_are_read_from_a_leading_developer_message():
    prompt = {"type": "message", "role": "user", "content": []}
    body = {"model": "m", "input": [_developer("BASE"), prompt]}
    assert with_base_instructions(body) == {"model": "m", "instructions": "BASE", "input": [prompt]}


def test_codex_top_level_instructions_are_kept_as_sent():
    body = {"instructions": "BASE", "input": [_developer("history")]}
    assert with_base_instructions(body) == body


def test_codex_request_without_base_instructions_fails_verification():
    with pytest.raises(VerificationFailed, match="base instructions lead the model request"):
        with_base_instructions({"input": [{"type": "message", "role": "user", "content": []}]})


def _harness_messages(tool):
    from ringleader.portability.verify.claude import IMAGE

    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Keep original history"},
                {"type": "text", "text": "Historical user instruction"},
                IMAGE,
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "working"},
                {
                    "type": "tool_use",
                    "id": "call",
                    "name": "read",
                    "input": {"path": "example.txt"},
                },
            ],
        },
        {"role": "user", "content": [tool]},
        {"role": "assistant", "content": [{"type": "text", "text": "Final answer"}]},
        {"role": "user", "content": [{"type": "text", "text": "tail"}]},
    ]


def _tool_result(is_error, content):
    return {"type": "tool_result", "tool_use_id": "call", "is_error": is_error, "content": content}


def test_failed_image_negative_accepts_legacy_and_rewritten_forms():
    from ringleader.portability.verify.claude import IMAGE, assert_request

    rewritten = _tool_result(
        False,
        [
            {"type": "text", "text": "This tool call failed.\n"},
            {"type": "text", "text": "read failed"},
            IMAGE,
        ],
    )
    for tool in (
        _tool_result(True, [{"type": "text", "text": "read failed"}]),
        _tool_result(True, "read failed"),
        rewritten,
    ):
        assert_request(_harness_messages(tool), False, "failed-image-negative")


@pytest.mark.parametrize(
    "tool",
    [
        _tool_result(
            True,
            [
                {"type": "text", "text": "read failed"},
                {"type": "image", "source": {}},
            ],
        ),
        _tool_result(False, [{"type": "text", "text": "read failed"}]),
        _tool_result(True, [{"type": "text", "text": "different"}]),
    ],
)
def test_failed_image_negative_rejects_verbatim_and_unexpected_payloads(tool):
    from ringleader.portability.verify.claude import assert_request

    with pytest.raises(VerificationFailed, match="mutates error/image semantics"):
        assert_request(_harness_messages(tool), False, "failed-image-negative")


def test_claude_assert_request_success_image_and_textual_failure():
    from ringleader.portability.verify.claude import IMAGE, assert_request

    assert_request(
        _harness_messages(_tool_result(False, [{"type": "text", "text": "read failed"}, IMAGE])),
        False,
        "success-image",
    )
    with pytest.raises(VerificationFailed, match="tool error flag"):
        assert_request(
            _harness_messages(_tool_result(True, [{"type": "text", "text": "read failed"}, IMAGE])),
            False,
            "success-image",
        )
    assert_request(_harness_messages(_tool_result(True, "read failed")), False, "textual-failure")
    rewritten = _tool_result(
        False,
        [
            {"type": "text", "text": "This tool call failed.\n"},
            {"type": "text", "text": "read failed"},
            IMAGE,
        ],
    )
    with pytest.raises(VerificationFailed, match="tool error flag"):
        assert_request(_harness_messages(rewritten), False, "textual-failure")
    with pytest.raises(VerificationFailed, match="drops its image"):
        assert_request(
            _harness_messages(_tool_result(True, [{"type": "text", "text": "read failed"}, IMAGE])),
            False,
            "textual-failure",
        )


def test_opencode_runs_a_private_server_when_the_cli_offers_one():
    from ringleader.portability.verify.opencode import standalone_flags

    assert standalone_flags("  --standalone   Run with a private server") == ("--standalone",)
    assert standalone_flags("  --format string") == ()


@pytest.mark.parametrize("passes", [True, False])
def test_a_failed_claude_fork_check_withholds_only_forking(tmp_path, monkeypatch, passes):
    from ringleader.portability.verify import claude

    executable = tmp_path / "claude"
    executable.write_bytes(b"synthetic")
    for name in ("source_conversation", "native_case", "preserved_case", "attachment_case"):
        monkeypatch.setattr(claude, name, lambda *_: None)
    monkeypatch.setattr(claude, "probe", lambda *_: "2.1.355")

    def check(*_):
        if not passes:
            raise VerificationFailed("no notice")

    monkeypatch.setattr(claude, "verify_checkpoint_fork", check)
    result = claude.run(str(executable), tmp_path / "work")
    assert result.version == "2.1.355"
    if passes:
        assert (result.installation, result.warning) == (
            claude.executable_identity(str(executable)),
            None,
        )
    else:
        assert result.installation is None
        assert result.warning == "fork-checkpoint stays refused, its check did not pass: no notice"


def test_the_claude_fork_check_detects_what_a_wrong_fork_would_send():
    from ringleader.portability.verify import claude_fork as fork

    system = fork.CHILD_NOTICES[0]
    messages = " ".join((*fork.CARRIED, fork.CHILD_QUESTION))
    fork._require_history(system, messages)
    for wrong in (
        ("", messages),
        (system + fork.SOURCE_NOTICE, messages),
        (system, messages.replace(fork.CARRIED[2], "")),
        (system, messages + fork.REASONING),
        (system, messages + fork.AFTER_CUT),
        (system, fork.CHILD_QUESTION + messages.replace(fork.CHILD_QUESTION, "")),
    ):
        with pytest.raises(VerificationFailed):
            fork._require_history(*wrong)


@pytest.mark.parametrize("passes", [True, False])
def test_a_failed_pi_fork_check_withholds_only_forking(tmp_path, monkeypatch, passes):
    from ringleader.portability.verify import pi

    monkeypatch.setattr(pi.shutil, "which", lambda _: "/usr/bin/node")
    monkeypatch.setattr(pi, "installation_identity", lambda _: "identity")
    monkeypatch.setattr(pi, "source_conversation", lambda _: None)
    monkeypatch.setattr(pi, "native_case", lambda *_: None)
    replies = {"--version": "1.11.0", "--help": "--session"}
    monkeypatch.setattr(pi, "run_native", lambda argv, *_: replies[argv[-1]])

    def check(*_):
        if not passes:
            raise VerificationFailed("no notice")

    monkeypatch.setattr(pi, "verify_checkpoint_fork", check)
    result = pi.run("pi", tmp_path / "work")
    assert (result.schema_identity, result.installation, result.warning) == (
        ("identity", "identity", None)
        if passes
        else (
            "identity",
            None,
            "fork-checkpoint stays refused, its check did not pass: no notice",
        )
    )


def _pi_request(fork, *texts, **changes):
    system = {"role": "developer", "content": fork.CHILD_NOTICES[0]}
    call = {"type": "function_call", "call_id": "call_1", "name": "read"}
    output = {"type": "function_call_output", "call_id": "call_1", "output": "text"}
    said = [{"role": "user", "content": text} for text in texts]
    return {"model": fork.MODEL, "input": [system, call, output, *said], **changes}


def test_the_pi_fork_check_detects_what_a_wrong_fork_would_send(monkeypatch):
    from types import SimpleNamespace

    from ringleader.portability.verify import pi_fork as fork

    texts = (*fork.CARRIED, fork.CHILD_QUESTION)
    right = _pi_request(fork, *texts)
    checked = SimpleNamespace(
        request=SimpleNamespace(destination_model=fork.MODEL), unforked=lambda: right
    )
    fork._require_history(checked, right, fork.CARRIED)
    system, call, output, *said = right["input"]
    wrong = {
        "the fork starts with its recorded model": {**right, "model": fork.OTHER_MODEL},
        "the notice of the first resume": {**right, "input": right["input"][1:]},
        "converted history reaches the model": _pi_request(fork, *texts[1:]),
        "the history keeps its order": _pi_request(fork, *reversed(texts)),
        f"{fork.REASONING} stays out": _pi_request(fork, *texts, fork.REASONING),
        f"{fork.SOURCE_NOTICE} stays out": _pi_request(fork, *texts, fork.SOURCE_NOTICE),
        f"{fork.ABANDONED} stays out": _pi_request(fork, *texts, fork.ABANDONED),
        f"{fork.AFTER_CUT} stays out": _pi_request(fork, *texts, fork.AFTER_CUT),
        "tool calls do not name the reasoning": {
            **right,
            "input": [system, {**call, "id": "fc_1"}, output, *said],
        },
        "the fork continues as the source does": _pi_request(fork, *texts, "one more message"),
    }
    for problem, body in wrong.items():
        with pytest.raises(VerificationFailed, match=problem):
            fork._require_history(checked, body, fork.CARRIED)


def _codex_request(fork, said, mark="a", role=None, **changes):
    texts = [fork.CHILD_RULE, role or fork.CHILD_ROLE]
    setup = {"type": "message", "role": "developer", "content": [{"text": " ".join(texts)}]}
    messages = [
        {
            "type": "message",
            "id": f"msg_{mark}{index}",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }
        for index, text in enumerate(said)
    ]
    return {
        "model": fork.MODEL,
        "tools": [{"name": "exec_command"}],
        "input": [setup, *messages],
        **changes,
    }


def test_the_codex_fork_check_detects_what_a_wrong_fork_would_send():
    from ringleader.portability.verify import codex_fork as fork

    said = ("one", "two")
    source = _codex_request(fork, said, "b", fork.SOURCE_ROLE)
    right = _codex_request(fork, said)
    fork._require_same(right, source, "now")
    wrong = {
        "model": {**right, "model": "another"},
        "tools": {**right, "tools": []},
        "continues alike": _codex_request(fork, said[:1]),
        "names its items anew": _codex_request(fork, said, "b"),
        "items have IDs": {
            **right,
            "input": [
                {key: value for key, value in item.items() if key != "id"}
                for item in right["input"]
            ],
        },
        "times that the fork's role text is sent": _codex_request(fork, said, role="none"),
        "stays out of the fork": _codex_request(fork, said, instructions=fork.SOURCE_BASE),
        f"{fork.SOURCE_ROLE} stays out": _codex_request(
            fork, said, role=f"{fork.CHILD_ROLE} {fork.SOURCE_ROLE}"
        ),
        f"{fork.AFTER_CUT} stays out": _codex_request(fork, said, metadata=fork.AFTER_CUT),
        f"{fork.SOURCE_RULE} stays out": _codex_request(fork, said, metadata=fork.SOURCE_RULE),
        f"{fork.WITHDRAWN} stays out": _codex_request(fork, said, metadata=fork.WITHDRAWN),
        f"{fork.CHILD_RULE} reaches": json.loads(
            json.dumps(right).replace(fork.CHILD_RULE, "none")
        ),
        r"tools \(now\)": {
            **right,
            "input": [
                {"type": "additional_tools", "role": "developer", "tools": [{"name": "more"}]},
                *right["input"],
            ],
        },
    }
    for problem, body in wrong.items():
        with pytest.raises(VerificationFailed, match=problem):
            fork._require_same(body, source, "now")
    twice = _codex_request(fork, said, role=f"{fork.CHILD_ROLE} {fork.CHILD_ROLE}")
    with pytest.raises(VerificationFailed, match="role text"):
        fork._require_same(twice, source, "now")
    toolless = {**source, "tools": []}
    with pytest.raises(VerificationFailed, match="declares tools"):
        fork._require_same({**right, "tools": []}, toolless, "now")


def _rollout(store, name, said, base=None):
    header = {"type": "session_meta", "payload": {"history_base": base} if base else {}}
    rows = [header, *({"type": "event_msg", "payload": {"text": text}} for text in said)]
    path = store / "sessions" / f"rollout-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(row).encode() + b"\n" for row in rows]
    path.write_bytes(b"".join(lines))
    return path, lines


def test_the_codex_fork_check_joins_a_session_from_all_its_files(tmp_path):
    from ringleader.portability.verify import codex_fork as fork

    names = [str(number) * 36 for number in range(3)]
    _, first = _rollout(tmp_path, names[0], ["a", "withdrawn"])
    base = {"thread_id": names[0], "end_byte_offset": len(b"".join(first[:2]))}
    _, second = _rollout(tmp_path, names[1], ["b", "withdrawn"], base)
    base = {"thread_id": names[1], "end_byte_offset": len(b"".join(second[:2]))}
    path, third = _rollout(tmp_path, names[2], ["c"], base)
    assert fork.joined(tmp_path, path) == b"".join([*first[:2], *second[:2], *third])
    (tmp_path / "sessions" / f"rollout-{names[0]}.jsonl").unlink()
    with pytest.raises(VerificationFailed, match="older file"):
        fork.joined(tmp_path, path)


def test_the_codex_fork_check_cuts_after_the_turn_that_gives_the_answer():
    from ringleader.portability.verify import codex_fork as fork

    rows = [
        {"payload": {"text": "ANSWER"}},
        {"payload": {"type": "task_complete", "last_agent_message": "ANSWER"}},
        {"payload": {"text": "ANSWER"}},
        {"payload": {"type": "task_complete", "last_agent_message": "ANSWER"}},
        {"payload": {"text": "later"}},
        {"payload": {"type": "task_complete", "last_agent_message": "later"}},
    ]
    lines = [json.dumps(row).encode() + b"\n" for row in rows]
    assert fork._until(b"".join(lines), "ANSWER") == b"".join(lines[:4])
    with pytest.raises(VerificationFailed, match="answers MISSING"):
        fork._until(b"".join(lines), "MISSING")


def test_codex_assert_model_checks_v2_multi_agent_bootstrap():
    import base64
    from copy import deepcopy
    from dataclasses import replace

    from ringleader.portability.verify import codex as codex_verify
    from ringleader.portability.verify.fixtures import conversation as verify_conversation

    body = json.loads(Path("tests/portability/codex-smoke-payload.json").read_text())
    raw = verify_conversation()
    original = replace(
        raw, attachments=(replace(raw.attachments[0], data=base64.b64decode(codex_verify.PIXEL)),)
    )
    role = {
        "type": "message",
        "id": "msg_role",
        "role": "developer",
        "content": [{"type": "input_text", "text": "<multi_agent_role>root</multi_agent_role>"}],
    }
    mode = {
        "type": "message",
        "id": "msg_mode",
        "role": "developer",
        "content": [
            {"type": "input_text", "text": "<multi_agent_mode>explicit</multi_agent_mode>"}
        ],
    }
    v2_body = deepcopy(body)
    v2_body["input"][-2:-2] = [role, mode]
    codex_verify.assert_model(
        v2_body, original, Path("/native-probe/cwd"), multi_agent_version="v2"
    )
    with pytest.raises(VerificationFailed, match="model request item count"):
        codex_verify.assert_model(
            body, original, Path("/native-probe/cwd"), multi_agent_version="v2"
        )
    broken = deepcopy(v2_body)
    broken["input"][-4]["content"][0]["text"] = "not a role block"
    with pytest.raises(VerificationFailed, match="multi-agent role bootstrap"):
        codex_verify.assert_model(
            broken, original, Path("/native-probe/cwd"), multi_agent_version="v2"
        )


def test_codex_tool_surface_distinguishes_v1_and_v2():
    from ringleader.portability.verify.codex import _tool_surface

    v1 = {
        "tools": [],
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": "<tools>\n- goals\n- multi_agent_v1\n</tools>",
                    }
                ],
            }
        ],
    }
    v2 = {
        "tools": [],
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [
                    {"type": "input_text", "text": "<tools>\n- goals\n</tools>"},
                    {"type": "input_text", "text": "<multi_agent_role>root"},
                    {"type": "input_text", "text": "<multi_agent_mode>explicit"},
                ],
            }
        ],
    }
    assert _tool_surface(v1) != _tool_surface(v2)
    assert _tool_surface(v2)[2] == ("<multi_agent_role>", "<multi_agent_mode>")
