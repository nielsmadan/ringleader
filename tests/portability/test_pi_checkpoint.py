from __future__ import annotations

import base64
import json
import os
import re
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from ringleader.cli import main
from ringleader.paths import checkpoint_registry, default_registry
from ringleader.portability import checkpoint, operations, pi_checkpoint, private
from ringleader.portability.capabilities import (
    AdapterRegistry,
    NativeRoots,
    RunRequest,
    RunResult,
    SourceRequest,
)
from ringleader.portability.diagnostics import unfinished_rows
from ringleader.portability.model import Identity
from ringleader.portability.native import jsonl, records
from ringleader.portability.operations import Operation, OperationStore, digest
from ringleader.portability.pi import SUMMARY_PREFIX
from ringleader.portability.private import PrivateConversionService
from ringleader.portability.service import ConversionRequest, ConversionService, LineageMirror
from ringleader.portability.verification import (
    HARNESS_VERSION,
    TIERS,
    VerificationRecord,
    _input_names,
    harness_inputs,
    record_verified,
)

FIXTURE = Path(__file__).parents[1] / "fixtures" / "pi-1.11.0-checkpoint.jsonl"
SOURCE_ID = "7c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f"
OPERATION = "0000000000000000000000000000000a"
PROVIDER = "destination-provider"
MODEL = "next-model"
ISO = "2026-12-26T09:00:00.000Z"
MILLIS = 1798275600000
CONTENT = b"SRC_"
ENCODED = re.compile(rb"[A-Za-z0-9+/]{24,}={0,2}")
PACKAGE = Path("node_modules/@earendil-works/pi-coding-agent")
Rows = list[dict[str, Any]]
Call = Callable[..., dict[str, Any]]


def _holds_content(data: bytes) -> bool:
    """Journals store file bytes as base64, which a plain search never matches."""
    encoded = (run.group() for run in ENCODED.finditer(data))
    return CONTENT in data or any(
        CONTENT in base64.b64decode(run[: len(run) - len(run) % 4]) for run in encoded
    )


@dataclass(frozen=True)
class World:
    root: Path
    source: Path
    destination: Path
    cwd: Path
    verified: Path
    journal: Path
    executable: Path

    @property
    def bundle(self) -> Path:
        return self.executable.parents[1] / PACKAGE / "dist/bundle/cli.js"

    def seal(self, data: bytes) -> None:
        self.source.unlink(missing_ok=True)
        self.source.write_bytes(data)
        self.source.chmod(0o400)

    def flags(self, **overrides: str) -> dict[str, str]:
        return {
            "source_home": str(self.source.parent),
            "source_file": self.source.name,
            "source_agent": "pi",
            "source_id": SOURCE_ID,
            "source_sha256": digest(self.source.read_bytes()),
            "destination_home": str(self.destination),
            "destination_cwd": str(self.cwd),
            "destination_provider": PROVIDER,
            "destination_model": MODEL,
            "operation_id": OPERATION,
            "verified": str(self.verified),
            "operations": str(self.journal),
            **overrides,
        }

    def request(self) -> checkpoint.CheckpointRequest:
        paths = {"source_home", "destination_home", "destination_cwd", "verified", "operations"}
        values = {key: Path(v) if key in paths else v for key, v in self.flags().items()}
        return checkpoint.CheckpointRequest(**values)  # type: ignore[arg-type]

    def children(self) -> list[Path]:
        return sorted(self.destination.glob("sessions/*/*.jsonl"))

    def private(self) -> list[Path]:
        return sorted(self.destination.rglob("*.pending"))

    def leaks(self, *allowed: Path) -> list[Path]:
        return sorted(
            path
            for path in self.root.rglob("*")
            if path.is_file()
            and path not in (self.source, *allowed)
            and _holds_content(path.read_bytes())
        )

    def copy(self) -> Path:
        return self.journal / OPERATION / "artifacts.json"


def _argv(command: str, flags: dict[str, str]) -> list[str]:
    options = [item for key, v in flags.items() for item in (f"--{key.replace('_', '-')}", v)]
    return ["session", command, *options]


def _version(world: World, output: bytes = b"1.11.0\n") -> Callable[..., RunResult]:
    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        assert request.argv == (str(world.executable), "--version")
        return RunResult(0, output, b"")

    return probe


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    root = tmp_path.resolve()
    result = World(
        root,
        root / "staging" / "complete.jsonl",
        root / "pi-agent",
        root / "work",
        root / "verified.json",
        root / "ops",
        root / "installed" / "bin" / "pi",
    )
    package = root / "installed" / PACKAGE
    for path in (
        result.source.parent,
        result.destination,
        result.cwd,
        result.executable.parent,
        package / "dist/core",
        package / "dist/bundle",
    ):
        path.mkdir(parents=True)
    result.executable.write_bytes(b"#!/usr/bin/env node\n")
    result.executable.chmod(0o755)
    for name in (
        "package.json",
        "dist/core/session-manager.js",
        "dist/core/messages.js",
        "dist/bundle/cli.js",
    ):
        (package / name).write_text(f"synthetic {name}")
    result.seal(FIXTURE.read_bytes())
    monkeypatch.setattr(shutil, "which", lambda _: str(result.executable))
    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", _version(result))
    _verify(result)
    return result


def _verify(world: World, **changes: Any) -> None:
    values = {
        "agent": "pi",
        "version": "1.11.0",
        "harness_version": HARNESS_VERSION["pi"],
        "tier": TIERS["pi"],
        "verified_at": "2026-12-26T00:00:00+00:00",
        "inputs": harness_inputs("pi"),
        "installation": pi_checkpoint.installation_identity(str(world.executable)),
        **changes,
    }
    world.verified.unlink(missing_ok=True)
    record_verified(world.verified, VerificationRecord(**values))


@pytest.fixture
def call(capsys: pytest.CaptureFixture[str]) -> Call:
    def run(argv: list[str], exit_code: int = 0) -> dict[str, Any]:
        assert main(argv) == exit_code
        capture = capsys.readouterr()
        assert capture.err == ""
        assert CONTENT.decode() not in capture.out
        result: dict[str, Any] = json.loads(capture.out)
        assert result.pop("version") == 1
        return result

    return run


@pytest.fixture
def fork(world: World, call: Call) -> Call:
    return lambda **flags: call(_argv("fork-checkpoint", world.flags(**flags)))


@pytest.fixture
def refuse(world: World, call: Call) -> Call:
    def run(code: str, exit_code: int = 1, **flags: str) -> str:
        result = call(_argv("fork-checkpoint", world.flags(**flags)), exit_code)
        assert (result["status"], result["error"]["code"]) == ("refused", code), result
        message: str = result["error"]["message"]
        return message

    return run


@pytest.fixture
def discard(world: World, call: Call) -> Call:
    def run(operation_id: str = OPERATION, exit_code: int = 0) -> dict[str, Any]:
        flags = {"operations": str(world.journal), "operation_id": operation_id}
        return call(_argv("fork-checkpoint-discard", flags), exit_code)

    return run


@pytest.fixture
def convert(world: World, fork: Call) -> Callable[..., Rows]:
    def run(*entries: dict[str, Any]) -> Rows:
        world.seal(jsonl(_session(*entries)))
        return records(Path(fork()["native_path"]).read_bytes())

    return run


def _rows() -> Rows:
    return records(FIXTURE.read_bytes())


def _text(rows: Any) -> str:
    return json.dumps(rows, ensure_ascii=False)


def _said(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": [_said(text)]}


def _answer(*content: dict[str, Any] | str, **fields: Any) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [_said(item) if isinstance(item, str) else item for item in content],
        "api": "openai-responses",
        "provider": "source-provider",
        "model": "source-model",
        "stopReason": "stop",
        **fields,
    }


def _calls(*ids: str) -> dict[str, Any]:
    calls = [{"type": "toolCall", "id": key, "name": "read", "arguments": {}} for key in ids]
    return _answer(*calls, stopReason="toolUse")


def _result(call_id: str, text: str) -> dict[str, Any]:
    return {
        "role": "toolResult",
        "toolCallId": call_id,
        "toolName": "read",
        "content": [_said(text)],
        "isError": False,
    }


def _session(*entries: dict[str, Any]) -> Rows:
    """A linear session; entry N has the ID `N` in eight digits."""
    header = {"type": "session", "version": 3, "id": SOURCE_ID, "timestamp": ISO, "cwd": "/work"}
    return [
        header,
        *(
            {
                **(
                    entry
                    if "type" in entry
                    else {"type": "message", "message": {**entry, "timestamp": MILLIS + index}}
                ),
                "id": f"{index:08d}",
                "parentId": f"{index - 1:08d}" if index > 1 else None,
                "timestamp": ISO,
            }
            for index, entry in enumerate(entries, start=1)
        ),
    ]


def _spoken(rows: Rows) -> list[tuple[str, str]]:
    """Role and text of every row that holds conversation."""
    return [
        (
            row["type"] if row["type"] != "message" else row["message"]["role"],
            row["summary"]
            if row["type"] == "compaction"
            else "".join(
                block.get("text", "")
                for block in row.get("content") or row.get("message", {}).get("content", [])
            ),
        )
        for row in rows
        if row["type"] in ("message", "custom_message", "compaction")
    ]


def _service(world: World) -> PrivateConversionService:
    return PrivateConversionService(
        checkpoint.AdapterRegistry(),
        pi_checkpoint.ProbeRunner(),
        registry_path=world.destination / ".ringleader-checkpoints" / "registry.json",
        operations_path=world.journal,
    )


def _crash_at(
    monkeypatch: pytest.MonkeyPatch, label: str, error: type[BaseException] = OSError
) -> None:
    def interrupt(_: ConversionService, name: str, operation: Operation) -> None:
        if name == label:
            raise error("SRC_interrupted")

    monkeypatch.setattr(ConversionService, "_point", interrupt)


def test_fork_keeps_the_conversation_and_leaves_no_copy(world: World, fork: Call) -> None:
    source = world.source.read_bytes()
    result = fork()
    [child] = world.children()
    assert result == {
        "status": "created",
        "operation_id": OPERATION,
        "harness": "pi",
        "session_id": result["session_id"],
        "destination_home": str(world.destination),
        "cwd": str(world.cwd),
        "native_path": str(child),
        "destination_provider": PROVIDER,
        "destination_model": MODEL,
        "omitted_setup": [
            "excluded_commands",
            "extension_state",
            "failed_turns",
            "labels",
            "message_details",
            "other_branches",
            "reasoning",
            "session_settings",
            "system_prompt",
            "title",
            "usage_records",
        ],
        "hidden_context": [{"kind": "custom_message:fork-check", "count": 1}],
    }
    rows = records(child.read_bytes())
    assert (rows[0]["id"], rows[0]["cwd"]) == (result["session_id"], str(world.cwd))
    assert rows[0]["ringleaderCheckpoint"] == {"importedUsage": "synthetic-zero"}
    shell = "Ran `SRC_SHELL`\n```\nSRC_SHELL_OUTPUT\n```\n\nCommand exited with code 2"
    assert _spoken(rows) == [
        ("user", "SRC_FIRST_QUESTION"),
        ("assistant", ""),
        ("toolResult", "SRC_FIRST_OUTPUT"),
        ("assistant", "SRC_FIRST_ANSWER"),
        ("user", "SRC_SECOND_QUESTION"),
        ("assistant", "SRC_SECOND_ANSWER"),
        ("compaction", "SRC_SUMMARY\n\n<read-files>\n/work/first.txt\n</read-files>"),
        ("custom_message", "SRC_SHOWN_NOTE"),
        ("user", "SRC_THIRD_QUESTION"),
        ("assistant", ""),
        ("toolResult", "SRC_LEFT_OUTPUT"),
        ("toolResult", "SRC_RIGHT_OUTPUT"),
        ("assistant", "SRC_THIRD_ANSWER"),
        ("custom_message", "SRC_HIDDEN_NOTE"),
        ("user", "SRC_FOURTH_QUESTION"),
        ("assistant", "SRC_FOURTH_ANSWER"),
        ("user", shell),
        ("user", "SRC_FAILED_QUESTION"),
        ("user", "SRC_LAST_QUESTION 雪"),
        ("assistant", ""),
        ("toolResult", "SRC_FAILED_OUTPUT"),
        ("assistant", "SRC_LAST_ANSWER"),
    ]
    assert world.source.read_bytes() == source
    assert child.stat().st_mode & 0o777 == 0o600
    assert fork() == {**result, "status": "already_created"}
    assert world.children() == [child]


def test_nothing_that_is_left_out_reaches_the_fork(world: World, fork: Call) -> None:
    child = Path(fork()["native_path"])
    left_out = [
        "SRC_SYSTEM_PROMPT",
        "SRC_REASONING",
        "SRC_SIGNATURE",
        "SRC_OTHER_BRANCH",
        "SRC_TITLE",
        "SRC_EXTENSION_STATE",
        "SRC_LABEL",
        "SRC_EXCLUDED",
        "SRC_PARTIAL",
        "SRC_ERROR",
        "SRC_DETAILS",
        "|fc_",
    ]
    source, written = world.source.read_text(), child.read_text()
    assert [item for item in left_out if item not in source] == []
    assert [item for item in left_out if item in written] == []


def test_fork_keeps_row_details(world: World, fork: Call) -> None:
    source = _rows()
    rows = records(Path(fork()["native_path"]).read_bytes())
    parents = [row["parentId"] for row in rows[1:]]
    assert parents == [None, *(row["id"] for row in rows[1:-1])]
    notes = [row for row in rows if row["type"] == "custom_message"]
    assert [(row["customType"], row["display"]) for row in notes] == [
        ("fork-check", True),
        ("fork-check", False),
    ]
    [compaction] = [row for row in rows if row["type"] == "compaction"]
    [kept] = [row for row in rows if row["id"] == compaction["firstKeptEntryId"]]
    assert kept["message"]["content"] == [_said("SRC_SECOND_QUESTION")]
    result, last = (row["message"] for row in rows[-4:-2])
    assert (result["isError"], result["toolName"]) == (True, "screenshot")
    original = source[-2]["message"]["content"][1]
    assert {key: result["content"][1][key] for key in original} == original
    assert (last["api"], last["provider"], last["model"], last["timestamp"]) == (
        "openai-responses",
        "fork-check",
        "fork-check-model",
        source[-1]["message"]["timestamp"],
    )
    assert (last["usage"]["totalTokens"], last["usage"]["cost"]["total"]) == (0, 0)
    assert rows[-2]["name"] == f"Fork of {SOURCE_ID}"
    assert (rows[-1]["type"], rows[-1]["provider"], rows[-1]["modelId"]) == (
        "model_change",
        PROVIDER,
        MODEL,
    )


def test_a_plain_text_session_still_forks(convert: Callable[..., Rows]) -> None:
    rows = convert(_user("SRC_ASKED"), _answer("SRC_ANSWERED"))
    assert [row["type"] for row in rows] == [
        "session",
        "message",
        "message",
        "session_info",
        "model_change",
    ]


@pytest.mark.parametrize(
    ("fields", "text"),
    [
        ({}, "```\nSRC_OUT\n```"),
        ({"output": ""}, "(no output)"),
        ({"cancelled": True, "exitCode": 1}, "```\nSRC_OUT\n```\n\n(command cancelled)"),
        ({"exitCode": 3}, "```\nSRC_OUT\n```\n\nCommand exited with code 3"),
        ({"truncated": True}, "```\nSRC_OUT\n```\n\n[Output truncated]"),
        (
            {"truncated": True, "fullOutputPath": "/tmp/full"},
            "```\nSRC_OUT\n```\n\n[Output truncated. Full output: /tmp/full]",
        ),
        (
            {"truncated": True, "fullOutputError": "disk full"},
            "```\nSRC_OUT\n```\n\n[Output truncated. Could not save the full output: disk full]",
        ),
    ],
)
def test_a_shell_command_becomes_the_text_pi_sends(
    convert: Callable[..., Rows], fields: dict[str, Any], text: str
) -> None:
    shell = {"role": "bashExecution", "command": "SRC_RUN", "output": "SRC_OUT", "exitCode": 0}
    rows = convert(_user("SRC_ASKED"), _answer("SRC_A"), {**shell, **fields}, _answer("SRC_B"))
    assert _spoken(rows)[2] == ("user", f"Ran `SRC_RUN`\n{text}")


def _edited(target: int, replacement: Any) -> dict[str, Any]:
    return {"type": "context_edit", "targetId": f"{target:08d}", "replacement": replacement}


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (_edited(1, {"content": "SRC_NEW"}), ["SRC_NEW", "SRC_A", "Ran", "SRC_B"]),
        (_edited(2, {"content": [_said("SRC_NEW")]}), ["SRC_ASKED", "SRC_NEW", "Ran", "SRC_B"]),
        (_edited(1, None), ["SRC_A", "Ran", "SRC_B"]),
        (_edited(3, None), ["SRC_ASKED", "SRC_A", "SRC_B"]),
        (_edited(3, {"content": "SRC_NEW"}), ["SRC_ASKED", "SRC_A", "Ran", "SRC_B"]),
        (_edited(4, {"content": "SRC_NEW"}), ["SRC_ASKED", "SRC_A", "Ran", "SRC_B"]),
        (_edited(99, None), ["SRC_ASKED", "SRC_A", "Ran", "SRC_B"]),
    ],
)
def test_edits_apply_where_pi_applies_them(
    world: World, fork: Call, edit: dict[str, Any], expected: list[str]
) -> None:
    shell = {"role": "bashExecution", "command": "x", "output": "", "exitCode": 0}
    excluded = {**shell, "excludeFromContext": True}
    entries = (_user("SRC_ASKED"), _answer("SRC_A"), shell, excluded, edit, _answer("SRC_B"))
    world.seal(jsonl(_session(*entries)))
    result = fork()
    spoken = _spoken(records(Path(result["native_path"]).read_bytes()))
    assert [text.split(" ")[0] for _, text in spoken] == expected
    assert "edited_messages" in result["omitted_setup"]


@pytest.mark.parametrize(
    ("target", "first", "last", "expected"),
    [
        (1, None, {"content": "SRC_NEW"}, ["SRC_NEW", "Ran", "SRC_CAME_BACK", "SRC_A"]),
        (1, {"content": "SRC_NEW"}, None, ["Ran", "SRC_CAME_BACK", "SRC_A"]),
        (2, None, {"content": "SRC_NEW"}, ["SRC_ASKED", "Ran", "SRC_CAME_BACK", "SRC_A"]),
        (2, {"content": "SRC_NEW"}, None, ["SRC_ASKED", "SRC_CAME_BACK", "SRC_A"]),
        (3, None, {"content": "SRC_NEW"}, ["SRC_ASKED", "Ran", "SRC_CAME_BACK", "SRC_A"]),
        (3, {"content": "SRC_NEW"}, None, ["SRC_ASKED", "Ran", "SRC_A"]),
    ],
)
def test_the_last_edit_of_an_entry_counts(
    convert: Callable[..., Rows], target: int, first: Any, last: Any, expected: list[str]
) -> None:
    rows = convert(
        _user("SRC_ASKED"),
        {"role": "bashExecution", "command": "x", "output": "", "exitCode": 0},
        {"type": "branch_summary", "fromId": "root", "summary": "SRC_CAME_BACK"},
        _edited(target, first),
        _edited(target, last),
        _answer("SRC_A"),
    )
    words = ("SRC_ASKED", "SRC_NEW", "Ran", "SRC_CAME_BACK", "SRC_A")
    spoken = [next(word for word in words if word in text) for _, text in _spoken(rows)]
    assert spoken == expected


def _compaction(first: int, summary: str) -> dict[str, Any]:
    kept = f"{first:08d}"
    return {
        "type": "compaction",
        "firstKeptEntryId": kept,
        "summary": summary,
        "tokensBefore": 1,
    }


def test_an_older_compaction_in_the_kept_range_is_left_out(world: World, fork: Call) -> None:
    entries = (
        _user("SRC_OLD"),
        _answer("SRC_OLD_ANSWER"),
        _user("SRC_KEPT"),
        _answer("SRC_KEPT_ANSWER"),
        _compaction(3, "SRC_OLDER_SUMMARY"),
        _user("SRC_NEXT"),
        _answer("SRC_NEXT_ANSWER"),
        _compaction(3, "SRC_NEWER_SUMMARY"),
        _user("SRC_LAST"),
        _answer("SRC_DONE"),
    )
    world.seal(jsonl(_session(*entries)))
    result = fork()
    rows = records(Path(result["native_path"]).read_bytes())
    [compaction] = [row for row in rows if row["type"] == "compaction"]
    [kept] = [row for row in rows if row["id"] == compaction["firstKeptEntryId"]]
    assert (compaction["summary"], kept["message"]["content"]) == (
        "SRC_NEWER_SUMMARY",
        [_said("SRC_KEPT")],
    )
    assert "superseded_summaries" in result["omitted_setup"]


def test_an_edit_can_remove_an_image(convert: Callable[..., Rows]) -> None:
    old, kept = (
        {"type": "image", "mimeType": "image/png", "data": base64.b64encode(data).decode()}
        for data in (b"SRC_old image", b"SRC_kept image")
    )
    rows = convert(
        {"role": "user", "content": [_said("SRC_OLD"), old]},
        _answer("SRC_A"),
        {"role": "user", "content": [_said("SRC_KEPT"), kept]},
        _edited(1, {"content": "SRC_NEW"}),
        _answer("SRC_B"),
    )
    assert [text for _, text in _spoken(rows)] == ["SRC_NEW", "SRC_A", "SRC_KEPT", "SRC_B"]
    images = [
        block["data"]
        for row in rows
        if row["type"] == "message"
        for block in row["message"]["content"]
        if block["type"] == "image"
    ]
    assert images == [kept["data"]]


def test_edits_of_rows_that_pi_does_not_send_change_nothing(convert: Callable[..., Rows]) -> None:
    rows = convert(
        _user("SRC_OLD"),
        _answer("SRC_A"),
        {"type": "custom", "customType": "state", "data": 1},
        _compaction(1, "SRC_OLDER_SUMMARY"),
        _user("SRC_ASKED"),
        _compaction(1, "SRC_SUMMARY"),
        _edited(3, {"content": "SRC_NEW"}),
        _edited(4, None),
        _edited(9, None),
        {"role": "system", "content": "SRC_PROMPT"},
        _answer("SRC_DONE"),
    )
    assert _spoken(rows) == [
        ("user", "SRC_OLD"),
        ("assistant", "SRC_A"),
        ("user", "SRC_ASKED"),
        ("compaction", "SRC_SUMMARY"),
        ("assistant", "SRC_DONE"),
    ]


def test_refuses_a_session_whose_summary_was_removed(world: World, refuse: Call) -> None:
    entries = (
        _user("SRC_OLD"),
        _answer("SRC_A"),
        _compaction(1, "SRC_SUMMARY"),
        _edited(3, None),
        _answer("SRC_DONE"),
    )
    world.seal(jsonl(_session(*entries)))
    refuse("unsupported_history")


def test_separate_compactions_are_all_kept(convert: Callable[..., Rows]) -> None:
    rows = convert(
        _user("SRC_ONE"),
        _answer("SRC_A"),
        _compaction(2, "SRC_FIRST_SUMMARY"),
        _user("SRC_TWO"),
        _answer("SRC_B"),
        _compaction(5, "SRC_SECOND_SUMMARY"),
        _user("SRC_THREE"),
        _answer("SRC_C"),
    )
    assert [row["summary"] for row in rows if row["type"] == "compaction"] == [
        "SRC_FIRST_SUMMARY",
        "SRC_SECOND_SUMMARY",
    ]


def test_a_compaction_with_an_edit_after_it_becomes_ordinary_history(
    world: World, fork: Call
) -> None:
    entries = (
        _user("SRC_OLD"),
        _answer("SRC_OLD_ANSWER"),
        _user("SRC_KEPT"),
        _answer("SRC_KEPT_ANSWER"),
        _compaction(3, "SRC_SUMMARY"),
        _edited(3, {"content": "SRC_EDITED"}),
        _user("SRC_LAST"),
        _answer("SRC_DONE"),
    )
    world.seal(jsonl(_session(*entries)))
    result = fork()
    spoken = _spoken(records(Path(result["native_path"]).read_bytes()))
    assert spoken == [
        ("user", f"{SUMMARY_PREFIX}SRC_SUMMARY\n</summary>"),
        ("user", "SRC_EDITED"),
        ("assistant", "SRC_KEPT_ANSWER"),
        ("user", "SRC_LAST"),
        ("assistant", "SRC_DONE"),
    ]
    assert {"edited_messages", "summarized_history"} <= set(result["omitted_setup"])


def test_failed_turns_go_and_a_noted_error_leaves_its_answer(world: World, fork: Call) -> None:
    entries = (
        _user("SRC_ASKED"),
        _answer("SRC_STOPPED", stopReason="aborted", errorMessage="SRC_ERROR"),
        _user("SRC_AGAIN"),
        _answer("SRC_ANSWERED", errorMessage="SRC_ERROR"),
    )
    world.seal(jsonl(_session(*entries)))
    result = fork()
    assert _spoken(records(Path(result["native_path"]).read_bytes())) == [
        ("user", "SRC_ASKED"),
        ("user", "SRC_AGAIN"),
        ("assistant", "SRC_ANSWERED"),
    ]
    assert {"failed_turns", "error_details"} <= set(result["omitted_setup"])


def test_a_call_that_an_earlier_turn_left_open_gets_pis_own_result(
    convert: Callable[..., Rows],
) -> None:
    rows = convert(_user("SRC_ASKED"), _calls("open"), _user("SRC_AGAIN"), _answer("SRC_DONE"))
    result = rows[3]["message"]
    assert (result["toolCallId"], result["isError"], result["content"]) == (
        "open",
        True,
        [_said("No result provided")],
    )


def test_pis_own_result_before_a_custom_message_stays_a_result(world: World, fork: Call) -> None:
    note = {"type": "custom_message", "customType": "note", "content": "SRC_NOTE", "display": False}
    world.seal(jsonl(_session(_user("SRC_ASKED"), _calls("open"), note, _answer("SRC_DONE"))))
    result = fork()
    assert _spoken(records(Path(result["native_path"]).read_bytes())) == [
        ("user", "SRC_ASKED"),
        ("assistant", ""),
        ("toolResult", "No result provided"),
        ("custom_message", "SRC_NOTE"),
        ("assistant", "SRC_DONE"),
    ]
    assert result["hidden_context"] == [{"kind": "custom_message:note", "count": 1}]


def _pairs(rows: Rows) -> list[tuple[str, str]]:
    return [
        (row["message"]["toolCallId"], row["message"]["content"][0]["text"])
        for row in rows
        if row.get("message", {}).get("role") == "toolResult"
    ]


def _called(rows: Rows) -> list[str]:
    return [
        block["id"]
        for row in rows
        if row.get("message", {}).get("role") == "assistant"
        for block in row["message"]["content"]
        if block["type"] == "toolCall"
    ]


def test_openai_item_ids_go_and_results_stay_with_their_calls(
    convert: Callable[..., Rows],
) -> None:
    rows = convert(
        _user("SRC_ASKED"),
        _calls("call_1|fc_1", "call_2|ctc_2"),
        _result("call_2|ctc_2", "SRC_TWO"),
        _result("call_1|fc_1", "SRC_ONE"),
        _answer("SRC_DONE"),
    )
    assert _called(rows) == ["call_1", "call_2"]
    assert _pairs(rows) == [("call_2", "SRC_TWO"), ("call_1", "SRC_ONE")]


def test_equal_shortened_call_ids_stay_distinct(convert: Callable[..., Rows]) -> None:
    rows = convert(
        _user("SRC_ASKED"),
        _calls("same|fc_1", "same|fc_2"),
        _result("same|fc_1", "SRC_ONE"),
        _result("same|fc_2", "SRC_TWO"),
        _calls("same|fc_1"),
        _result("same|fc_1", "SRC_THREE"),
        _answer("SRC_DONE"),
    )
    called = _called(rows)
    assert len(set(called)) == 3
    assert _pairs(rows) == list(zip(called, ["SRC_ONE", "SRC_TWO", "SRC_THREE"], strict=True))


def test_custom_messages_keep_their_type_and_report_only_plain_names(
    world: World, fork: Call
) -> None:
    note = {"type": "custom_message", "content": "SRC_NOTE"}
    entries = (
        _user("SRC_ASKED"),
        {**note, "customType": "plan-mode.v2", "display": False},
        {**note, "customType": "SRC_ secret words", "display": False},
        {**note, "customType": "old-file"},
        {"role": "custom", "customType": "stored", "content": "SRC_NOTE", "display": True},
        _answer("SRC_DONE"),
    )
    world.seal(jsonl(_session(*entries)))
    result = fork()
    assert result["hidden_context"] == [
        {"kind": "custom_message:old-file", "count": 1},
        {"kind": "custom_message:plan-mode.v2", "count": 1},
        {"kind": "custom_message:unrecognized", "count": 1},
    ]
    rows = records(Path(result["native_path"]).read_bytes())
    assert [
        (row["customType"], row["display"]) for row in rows if row["type"] == "custom_message"
    ] == [
        ("plan-mode.v2", False),
        ("SRC_ secret words", False),
        ("old-file", False),
        ("stored", True),
    ]


def test_a_branch_summary_stays_in_the_history(convert: Callable[..., Rows]) -> None:
    rows = convert(
        _user("SRC_ASKED"),
        {"type": "branch_summary", "fromId": "root", "summary": "SRC_CAME_BACK"},
        _answer("SRC_DONE"),
    )
    role, text = _spoken(rows)[1]
    assert (role, "SRC_CAME_BACK" in text) == ("user", True)


def test_a_fork_can_be_forked_again(world: World, fork: Call) -> None:
    first = fork()
    rows = records(Path(first["native_path"]).read_bytes())
    turn = _session(_user("SRC_CONTINUED"), _answer("SRC_CONTINUED_ANSWER"))[1:]
    turn[0]["parentId"] = rows[-1]["id"]
    world.seal(jsonl([*rows, *turn]))
    second = fork(source_id=first["session_id"], operation_id="b" * 32)
    again = records(Path(second["native_path"]).read_bytes())
    assert _spoken(again) == [
        *_spoken(rows),
        ("user", "SRC_CONTINUED"),
        ("assistant", "SRC_CONTINUED_ANSWER"),
    ]
    assert second["hidden_context"] == first["hidden_context"]


def test_retry_accepts_a_new_sealed_copy_of_the_same_bytes(world: World, fork: Call) -> None:
    created = fork()
    world.seal(FIXTURE.read_bytes())
    assert fork() == {**created, "status": "already_created"}


def test_custom_title_is_written_and_bound_to_the_operation(
    world: World, fork: Call, refuse: Call
) -> None:
    title = "Release prep — Pi"
    created = fork(title=title)
    [child] = world.children()
    rows = records(child.read_bytes())
    assert [row["name"] for row in rows if row.get("type") == "session_info"] == [title]
    assert fork(title=title) == {**created, "status": "already_created"}
    refuse("operation_conflict", title="Another title")
    refuse("operation_conflict")
    assert world.children() == [child]


def test_no_title_fork_uses_default_title_and_conflicts_with_custom_title(
    world: World, fork: Call, refuse: Call
) -> None:
    created = fork()
    rows = records(Path(created["native_path"]).read_bytes())
    assert [row["name"] for row in rows if row.get("type") == "session_info"] == [
        f"Fork of {SOURCE_ID}"
    ]
    refuse("operation_conflict", title="Different title")
    assert len(world.children()) == 1


@pytest.mark.parametrize(
    "title",
    ["", " leading", "trailing ", "line\nbreak", "ctrl\x00char", "a" * 201],
)
def test_refuses_invalid_titles_before_opening_paths(
    world: World, refuse: Call, title: str
) -> None:
    missing = world.root / "missing"
    refuse(
        "invalid_request",
        exit_code=2,
        source_home=str(missing / "src"),
        destination_home=str(missing / "dst"),
        operations=str(missing / "ops"),
        title=title,
    )
    assert not missing.exists()
    assert list(world.destination.iterdir()) == []
    assert not world.journal.exists()


def test_changed_requests_conflict_with_the_operation_id(
    world: World, fork: Call, refuse: Call
) -> None:
    fork()
    other = world.root / "other"
    other.mkdir()
    refuse("operation_conflict", destination_home=str(other))
    refuse("operation_conflict", destination_cwd=str(other))
    refuse("operation_conflict", destination_provider="other-provider")
    refuse("operation_conflict", destination_model="other-model")
    rows = _rows()
    rows[-1]["message"]["content"][0]["text"] = "SRC_CHANGED"
    world.seal(jsonl(rows))
    refuse("operation_conflict")
    assert len(world.children()) == 1
    assert list(other.iterdir()) == []


def _last(**message: Any) -> Callable[[Rows], bytes]:
    def change(rows: Rows) -> bytes:
        rows[-1]["message"].update(message)
        return jsonl(rows)

    return change


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: jsonl(rows)[:-1],
        lambda rows: jsonl(rows[:1]),
        lambda rows: jsonl(rows[:-1]),
        lambda rows: jsonl(rows[:-2]),
        lambda rows: jsonl(rows[:-3]),
        lambda rows: jsonl(
            [*rows, {**rows[-1], "id": "0000ffff", "parentId": rows[-1]["id"], "type": "custom"}]
        ),
        lambda rows: jsonl([*rows[:-2], {**rows[-1], "parentId": rows[-3]["id"]}]),
        _last(stopReason="toolUse"),
        _last(stopReason="length"),
        _last(stopReason="aborted"),
        _last(stopReason="error"),
        _last(stopReason=None),
        _last(role="user"),
        _last(content=[]),
        _last(content=[{"type": "text", "text": " \n"}]),
        _last(content=[{"type": "thinking", "thinking": "SRC_"}]),
        _last(
            content=[_said("SRC_"), {"type": "toolCall", "id": "x", "name": "y", "arguments": {}}]
        ),
    ],
)
def test_refuses_an_unfinished_last_turn(
    world: World, refuse: Call, change: Callable[[Rows], bytes]
) -> None:
    world.seal(change(_rows()))
    refuse("unfinished_turn")
    assert list(world.destination.iterdir()) == []


def _replaced(index: int, **fields: Any) -> Callable[[Rows], bytes]:
    def change(rows: Rows) -> bytes:
        rows[index].update(fields)
        return jsonl(rows)

    return change


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: jsonl(rows)[:-40],
        lambda rows: b"SRC_ not json\n" + jsonl(rows),
        lambda rows: b'["SRC_"]\n' + jsonl(rows),
        lambda rows: b'{"SRC_":1,"SRC_":2}\n' + jsonl(rows),
        lambda rows: b"\xff\xfeSRC_\n" + jsonl(rows),
        lambda rows: jsonl(rows) + b'{"a":' * 100_000 + b"\n",
        _replaced(0, type="SRC_header"),
        _replaced(0, version=2),
        _replaced(5, type="SRC_unknown"),
        _replaced(5, type=7),
        _replaced(5, message="SRC_"),
        _replaced(5, message={"role": "SRC_role", "content": []}),
        _replaced(5, message={"role": "user", "content": [{"type": "SRC_block"}]}),
        _replaced(5, message={"role": "user", "content": {"SRC_": 1}}),
        _replaced(5, timestamp="SRC_", message={"role": "user", "content": "SRC_"}),
        _replaced(-1, parentId="SRC_missing"),
        _replaced(-1, id="000000a4"),
        _replaced(10, firstKeptEntryId="SRC_missing"),
        _last(model=None),
        _last(timestamp=10**20),
        lambda rows: jsonl(
            _session(_user("SRC_"), _calls("a", "a"), _result("a", "SRC_"), _answer("SRC_DONE"))
        ),
        lambda rows: jsonl(
            _session(
                _user("SRC_"),
                _calls("late"),
                _user("SRC_"),
                _result("late", "SRC_"),
                _answer("SRC_DONE"),
            )
        ),
    ],
)
def test_refuses_broken_content_without_quoting_it(
    world: World, refuse: Call, change: Callable[[Rows], bytes]
) -> None:
    world.seal(change(_rows()))
    assert " at " in refuse("unsupported_history")
    assert list(world.destination.iterdir()) == []
    assert world.leaks() == []


def test_refuses_another_session_and_another_harness(world: World, refuse: Call) -> None:
    refuse("source_identity_mismatch", source_id="6e4ad1f3-37c3-4f4a-af73-aa7f8e98f891")
    refuse("unsupported_harness", source_agent="droid")
    with pytest.raises(checkpoint.CheckpointRefusal, match="Only Pi is supported"):
        pi_checkpoint.fork_checkpoint(replace(world.request(), source_agent="codex"))


@pytest.mark.parametrize(
    "flags",
    [
        {"source_id": "7c1d2e3f"},
        {"operation_id": "../other"},
        {"source_sha256": "a" * 63},
        {"destination_provider": "provider *"},
        {"destination_model": "model\nother"},
    ],
)
def test_refuses_invalid_coordinates(world: World, refuse: Call, flags: dict[str, str]) -> None:
    refuse("invalid_request", **flags)
    assert list(world.destination.iterdir()) == []


def test_refuses_unsealed_or_misplaced_sources(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse("source_changed", source_sha256="0" * 64)
    refuse("unsafe_path", source_file="../complete.jsonl")
    for mode in (0o600, 0o440, 0o444, 0o500):
        world.source.chmod(mode)
        refuse("unsafe_source")
    world.source.chmod(0o400)
    alias = world.source.with_name("alias.jsonl")
    alias.symlink_to(world.source)
    refuse("unsafe_source", source_file=alias.name)
    alias.unlink()
    alias.hardlink_to(world.source)
    refuse("unsafe_source")
    alias.unlink()
    for name in (".pi", "SeSsIoNs"):
        store = world.root / name
        store.mkdir()
        os.link(world.source, store / world.source.name)
        refuse("unsafe_path", source_home=str(store))
        (store / world.source.name).unlink()
    with monkeypatch.context() as patch:
        patch.setattr(checkpoint.os, "geteuid", lambda: world.source.stat().st_uid + 1)
        refuse("unsafe_source")
    limit = world.source.stat().st_size - 1
    monkeypatch.setattr(pi_checkpoint, "HARNESS", replace(pi_checkpoint.HARNESS, max_bytes=limit))
    refuse("unsafe_source")
    assert list(world.destination.iterdir()) == []


@pytest.mark.parametrize(
    ("flag", "relative"),
    [
        ("destination_home", "staging"),
        ("destination_home", "staging/sub"),
        ("destination_home", "."),
        ("destination_cwd", "staging"),
        ("destination_cwd", "staging/sub"),
        ("destination_cwd", "missing"),
        ("operations", "staging/ops"),
        ("operations", "pi-agent/ops"),
        ("operations", "."),
    ],
)
def test_refuses_unsafe_root_relationships(
    world: World, refuse: Call, flag: str, relative: str
) -> None:
    (world.source.parent / "sub").mkdir()
    refuse("unsafe_path", **{flag: str(world.root / relative)})
    assert world.source.read_bytes() == FIXTURE.read_bytes()
    assert list(world.destination.iterdir()) == []
    assert sorted(path.name for path in world.source.parent.iterdir()) == ["complete.jsonl", "sub"]
    assert world.journal.exists() is False


def test_containment_uses_physical_ancestor_identity(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    actual = world.source.parent
    case_alias = actual.with_name(actual.name.upper())
    nested = case_alias / "sub" / "new-ops"
    identity = checkpoint._directory_identity

    def insensitive(path: Path) -> tuple[int, int] | None:
        if path.is_relative_to(case_alias):
            path = actual / path.relative_to(case_alias)
        return identity(path)

    monkeypatch.setattr(checkpoint, "_directory_identity", insensitive)
    assert checkpoint._within(nested, actual)
    assert checkpoint._within(actual / "sub", case_alias)
    assert checkpoint._disjoint(nested, world.destination)


def test_refuses_a_symlinked_session_store(world: World, refuse: Call) -> None:
    unrelated = world.root / "unrelated"
    unrelated.mkdir()
    (world.destination / "sessions").symlink_to(unrelated, target_is_directory=True)
    refuse("unsafe_path")
    assert list(unrelated.iterdir()) == []


@pytest.mark.parametrize(
    "record",
    [
        {"installation": "0" * 64},
        {"installation": None},
        {"version": "1.10.0"},
        {"inputs": "stale"},
        {"harness_version": 2},
    ],
)
def test_requires_a_passing_check_of_this_installation(
    world: World, refuse: Call, record: dict[str, Any]
) -> None:
    _verify(world, **record)
    assert "rl doctor --verify-conversion pi" in refuse("unsupported_writer")
    assert list(world.destination.iterdir()) == []


def test_requires_a_check_of_the_program_that_pi_runs(world: World, refuse: Call) -> None:
    world.bundle.write_text("updated in place")
    refuse("unsupported_writer")


def test_reports_a_missing_or_incomplete_pi(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    (world.bundle.parents[1] / "core/session-manager.js").unlink()
    assert "Could not read the Pi installation" in refuse("unsupported_writer")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert refuse("unsupported_writer") == "Pi is not on PATH"


def test_refuses_an_installation_that_changes_during_the_fork(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        world.bundle.write_text("updated during the fork")
        return RunResult(0, b"1.11.0\n", b"")

    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", probe)
    refuse("writer_changed")
    assert list(world.destination.iterdir()) == []


def test_refuses_a_source_replaced_during_conversion(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        world.seal(FIXTURE.read_bytes())
        return RunResult(0, b"1.11.0\n", b"")

    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", probe)
    refuse("source_changed")
    assert list(world.destination.iterdir()) == []


def test_refuses_a_root_folder_replaced_during_conversion(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = world.root / "moved"

    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        if not moved.exists():
            world.destination.rename(moved)
            world.destination.mkdir()
        return RunResult(0, b"1.11.0\n", b"")

    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", probe)
    refuse("unsafe_path")
    assert (list(world.destination.iterdir()), list(moved.iterdir())) == ([], [])


BEFORE_LINK = [
    "after:create",
    "before:lineage:intent",
    "after:lineage:intent",
    "before:lineage:action",
    "after:lineage:action",
    "before:lineage:done",
    "after:lineage:done",
    "before:prepare:0:intent",
    "after:prepare:0:intent",
    "before:prepare:0:action",
    "before:prepare:0:owner",
    "after:prepare:0:owner",
    "after:prepare:0:action",
    "before:prepare:0:done",
    "after:prepare:0:done",
    "before:file:0:intent",
    "after:file:0:intent",
    "before:file:0:action",
]
AFTER_LINK = [
    "after:file:0:action",
    "before:file:0:done",
    "after:file:0:done",
    "before:registry:intent",
    "after:registry:intent",
    "before:registry:action",
    "after:registry:action",
    "before:registry:done",
    "after:registry:done",
    "before:complete",
]
COMPLETE = ["after:complete", "before:cleanup", "after:cleanup"]


def test_every_publication_step_has_an_interruption_test(
    world: World, fork: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(ConversionService, "_point", lambda _, name, operation: seen.append(name))
    fork()
    assert seen == ["before:create", *BEFORE_LINK, *AFTER_LINK, *COMPLETE]


def test_the_leak_search_finds_each_private_file(
    world: World, fork: Call, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action")
        refuse("publication_failed")
    [pending] = world.private()
    assert world.leaks() == sorted([world.copy(), pending])
    child = Path(fork()["native_path"])
    assert world.leaks() == [child]
    kept = sorted(path.name for path in (world.journal / OPERATION).iterdir())
    assert kept == ["journal.json", "receipt.json"]


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("label", ["before:create", *BEFORE_LINK, *AFTER_LINK, *COMPLETE])
def test_a_retry_finishes_an_interrupted_fork(
    world: World,
    fork: Call,
    refuse: Call,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    error: type[BaseException],
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, label, error)
        if error is OSError:
            refuse("publication_failed")
        else:
            with pytest.raises(KeyboardInterrupt):
                main(_argv("fork-checkpoint", world.flags()))
    visible = world.children()
    assert len(visible) == (label in [*AFTER_LINK, *COMPLETE])
    assert world.leaks(*visible, *world.private(), world.copy()) == []
    result = fork()
    assert result["status"] == ("created" if label == "before:create" else "already_created")
    [child] = world.children()
    assert visible in ([], [child])
    assert result["native_path"] == str(child)
    unproven = 1 if label == "before:prepare:0:owner" else 0
    assert [path.stat().st_size for path in world.private()] == [0] * unproven
    assert world.leaks() == [child]


@pytest.mark.parametrize(
    "interrupted",
    [["receipt.json"], ["journal.json"], ["artifacts.json"], ["artifacts.json", "receipt.json"]],
)
def test_a_crash_while_writing_the_journal_converts_again(
    world: World,
    fork: Call,
    refuse: Call,
    monkeypatch: pytest.MonkeyPatch,
    interrupted: list[str],
) -> None:
    write = operations.atomic_write_bytes

    def before(name: str) -> Callable[..., None]:
        def interrupt(path: Path, data: bytes, **options: Any) -> None:
            if path.name == name:
                raise OSError("interrupted")
            write(path, data, **options)

        return interrupt

    for name in interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(operations, "atomic_write_bytes", before(name))
            refuse("publication_failed")
    assert world.leaks() == []
    result = fork()
    assert result["status"] == "created"
    assert fork() == {**result, "status": "already_created"}
    assert len(world.children()) == 1


def test_errors_never_store_their_message(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:registry:action", ValueError)
        assert "ValueError at " in refuse("publication_failed")
    assert OperationStore(world.journal).load(OPERATION).last_error == "ValueError"


def test_a_replaced_private_file_is_neither_published_nor_deleted(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action")
        refuse("publication_failed")
    [pending] = world.private()
    data = pending.read_bytes()
    pending.rename(world.root / "displaced")
    pending.write_bytes(data)
    refuse("operation_conflict")
    assert (world.children(), pending.read_bytes()) == ([], data)


def test_an_undeletable_copy_is_reported_and_deleted_later(
    world: World, fork: Call, refuse: Call, discard: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    unlink = Path.unlink

    def deny(path: Path, *, missing_ok: bool = False) -> None:
        if path.name == "artifacts.json":
            raise PermissionError(13, "Permission denied", str(path))
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny)
        message = refuse("cleanup_failed")
        [child] = world.children()
        assert (str(child) in message, "Permission denied" in message) == (True, True)
        assert discard(exit_code=1)["error"]["code"] == "cleanup_failed"
    assert world.leaks() == sorted([world.copy(), child])
    assert discard()["status"] == "already_created"
    assert world.leaks() == [child]
    assert fork()["native_path"] == str(child)


@pytest.mark.parametrize("change", ["missing", "continued", "replaced"])
def test_a_changed_child_conflicts_and_is_left_alone(
    world: World, fork: Call, refuse: Call, change: str
) -> None:
    child = Path(fork()["native_path"])
    data = child.read_bytes()
    child.rename(world.root / "moved")
    if change != "missing":
        child.write_bytes(data + (b"{}\n" if change == "continued" else b""))
    before = child.read_bytes() if child.exists() else None
    refuse("operation_conflict")
    assert (child.read_bytes() if child.exists() else None) == before


def test_a_damaged_copy_stops_recovery(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action")
        refuse("publication_failed")
    world.copy().write_bytes(world.copy().read_bytes() + b"SRC_")
    refuse("publication_failed")
    world.copy().unlink()
    refuse("operation_conflict")
    assert world.children() == []


def test_concurrent_retries_publish_one_child(world: World) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(pi_checkpoint.fork_checkpoint, [world.request()] * 4))
    assert sorted(result.status for result in results) == ["already_created"] * 3 + ["created"]
    [child] = world.children()
    assert {result.native_path for result in results} == {str(child)}
    assert world.leaks() == [child]


def _fork_the_former_way(world: World) -> None:
    """Write the non-private journal an earlier rl version left on disk."""
    request = world.request()
    identity = Identity(pi_checkpoint.AGENT, request.source_id)
    projection = pi_checkpoint._project(request, world.source.read_bytes(), identity)
    home = request.destination_home
    cwd = request.destination_cwd
    state = home / ".ringleader-checkpoints"
    roots = NativeRoots(home, home, cwd, state / "config", state / "cache")
    adapters = AdapterRegistry()
    adapters.register(pi_checkpoint._adapter(request, projection))
    source_roots = NativeRoots(
        request.source_home, request.source_home, cwd, request.source_home, request.source_home
    )
    conversion = ConversionRequest(
        SourceRequest(identity, source_roots, str(world.source)),
        pi_checkpoint.AGENT,
        roots,
        fork=True,
    )
    service = ConversionService(
        adapters,
        pi_checkpoint.ProbeRunner(),
        registry_path=checkpoint_registry(home),
        operations_path=request.operations,
        lineage_mirror=LineageMirror(default_registry(), checkpoint.LINEAGE_LOCK_TIMEOUT),
    )
    prepared = service.prepare(
        conversion,
        snapshot=projection.snapshot,
        parents_checked=True,
        source_parents=projection.source_parents,
    )
    service.publish(prepared, operation_id=request.operation_id)


@pytest.mark.parametrize(
    ("label", "stand"),
    [
        *(
            (label, "before it published session {session}")
            for label in BEFORE_LINK[: BEFORE_LINK.index("before:file:0:intent")]
        ),
        *(
            (label, "session {session} may already exist")
            for label in [*BEFORE_LINK[BEFORE_LINK.index("after:file:0:intent") :], *AFTER_LINK]
        ),
        ("after:complete", "it published session {session}"),
    ],
)
def test_an_operation_of_the_former_writer_is_refused_with_its_stand(
    world: World,
    refuse: Call,
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    stand: str,
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, label, KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            _fork_the_former_way(world)
    assert not (world.journal / OPERATION / "receipt.json").exists()
    children = world.children()
    session = OperationStore(world.journal).load(OPERATION).target.native_id
    files = {path: path.read_bytes() for path in world.leaks()}
    message = refuse("operation_conflict")
    assert stand.format(session=session) in message
    assert "new operation ID" in message
    assert str(world.copy().parent) in message
    assert f".ringleader-{OPERATION}-*.pending" in message
    error = discard(exit_code=1)["error"]
    assert (error["code"], stand.format(session=session) in error["message"]) == (
        "operation_conflict",
        True,
    )
    assert world.children() == children
    assert {path: path.read_bytes() for path in world.leaks()} == files


def test_an_unreadable_operation_of_the_former_writer_may_have_a_session(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "after:create", KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            _fork_the_former_way(world)
    (world.journal / OPERATION / "journal.json").write_text("{SRC_")
    message = refuse("operation_conflict")
    assert "its session may already exist" in message
    assert f".ringleader-{OPERATION}-*.pending" in message
    assert world.children() == []


def test_discard_blocks_an_id_that_never_ran(world: World, refuse: Call, discard: Call) -> None:
    world.journal.mkdir()
    expected = {
        "operation_id": OPERATION,
        "session_id": None,
        "native_path": None,
        "unverified_files": [],
    }
    assert discard() == {"status": "discarded", **expected}
    assert discard() == {"status": "already_discarded", **expected}
    refuse("operation_discarded")
    assert list(world.destination.iterdir()) == []


@pytest.mark.parametrize("label", [*BEFORE_LINK, *AFTER_LINK])
def test_discard_deletes_the_copy_of_an_interrupted_fork(
    world: World, refuse: Call, discard: Call, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, label, KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            main(_argv("fork-checkpoint", world.flags()))
    assert world.copy() in world.leaks()
    unproven = [str(path) for path in world.private()] if label == "before:prepare:0:owner" else []
    children = world.children()
    result = discard()
    assert result == {
        "status": "discarded",
        "operation_id": OPERATION,
        "session_id": records(children[0].read_bytes())[0]["id"] if children else None,
        "native_path": str(children[0]) if children else None,
        "unverified_files": unproven,
    }
    assert [path.stat().st_size for path in world.private()] == [0 for _ in unproven]
    assert (world.children(), world.leaks()) == (children, children)
    assert discard() == {**result, "status": "already_discarded"}
    refuse("operation_discarded")
    assert world.children() == children
    assert len(unfinished_rows(_service(world))) == len(unproven)


@pytest.mark.parametrize("label", COMPLETE)
def test_discard_of_a_published_fork_only_deletes_its_copy(
    world: World,
    fork: Call,
    refuse: Call,
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, label)
        refuse("publication_failed")
    [child] = world.children()
    assert (world.copy() in world.leaks()) == (label != "after:cleanup")
    assert discard()["status"] == "already_created"
    assert world.leaks() == [child]
    assert fork()["native_path"] == str(child)


@pytest.mark.parametrize("stage", ["copy", "publisher"])
def test_an_interrupted_discard_already_blocks_the_id_and_can_be_repeated(
    world: World, refuse: Call, discard: Call, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action")
        refuse("publication_failed")
    [pending] = world.private()

    def fail(*_: Any) -> None:
        raise OSError("SRC_interrupted")

    with monkeypatch.context() as patch:
        if stage == "copy":
            patch.setattr(OperationStore, "delete_copy", fail)
        else:
            patch.setattr(private, "_discard_publishers", fail)
        assert discard(exit_code=1)["error"]["code"] == "discard_failed"
    assert world.leaks() == ([world.copy(), pending] if stage == "copy" else [pending])
    refuse("operation_discarded")
    assert discard()["status"] == "already_discarded"
    assert (world.leaks(), unfinished_rows(_service(world))) == ([], [])


def test_the_fork_check_depends_on_its_own_files() -> None:
    names = ["pi_history.py", "pi_checkpoint.py", "pi.py", "service.py", "verify/pi_fork.py"]
    assert _input_names(names, "pi") == (
        "checkpoint.py",
        "pi.py",
        "pi_checkpoint.py",
        "pi_history.py",
        "private.py",
        "service.py",
        "verify/pi.py",
        "verify/pi_fork.py",
    )
    assert _input_names(names, "codex") == _input_names(["service.py"], "codex")
