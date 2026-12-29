from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from ringleader.cli import main
from ringleader.config import Config, save_config
from ringleader.paths import error_log_path
from ringleader.portability import (
    checkpoint,
    claude_checkpoint,
    operations,
    pi_checkpoint,
    private,
)
from ringleader.portability.capabilities import RunRequest, RunResult
from ringleader.portability.diagnostics import unfinished_rows
from ringleader.portability.native import jsonl, records
from ringleader.portability.operations import Operation, OperationStore, digest
from ringleader.portability.private import PrivateConversionService
from ringleader.portability.verification import (
    HARNESS_VERSION,
    TIERS,
    VerificationRecord,
    harness_inputs,
    record_verified,
)

FIXTURE = Path(__file__).parents[1] / "fixtures" / "claude-2.1.355-checkpoint.jsonl"
SOURCE_ID = "5e0c1f2a-9b34-4d56-8e71-2a3b4c5d6e7f"
OPERATION = "0000000000000000000000000000000a"
MODEL = "claude-opus-5-6[1m]"
CONTENT = "SRC_"
OMITTED = [
    "SRC_SYSTEM_PROMPT",
    "SRC_REASONING",
    "SRC_ENVIRONMENT",
    "SRC_SUBAGENT",
    "SRC_TITLE",
]
Rows = list[dict[str, Any]]
Call = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class World:
    root: Path
    source: Path
    destination: Path
    cwd: Path
    verified: Path
    journal: Path
    executable: Path

    def seal(self, data: bytes) -> None:
        self.source.unlink(missing_ok=True)
        self.source.write_bytes(data)
        self.source.chmod(0o400)

    def flags(self, **overrides: str) -> dict[str, str]:
        return {
            "source_home": str(self.source.parent),
            "source_file": self.source.name,
            "source_agent": "claude",
            "source_id": SOURCE_ID,
            "source_sha256": digest(self.source.read_bytes()),
            "destination_home": str(self.destination),
            "destination_cwd": str(self.cwd),
            "destination_provider": "anthropic",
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
        return sorted(self.destination.glob("projects/*/*.jsonl"))

    def private(self) -> list[Path]:
        return sorted(self.destination.rglob("*.pending"))

    def leaks(self, *allowed: Path) -> list[Path]:
        return [
            path
            for path in self.root.rglob("*")
            if path.is_file()
            and path not in (self.source, *allowed)
            and CONTENT.encode() in path.read_bytes()
        ]

    def copies(self) -> list[str]:
        return [path.name for path in self.journal.glob(f"{OPERATION}/*artifacts*")]


def _argv(command: str, flags: dict[str, str]) -> list[str]:
    options = [item for key, v in flags.items() for item in (f"--{key.replace('_', '-')}", v)]
    return ["session", command, *options]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    root = tmp_path.resolve()
    result = World(
        root,
        root / "staging" / "complete.jsonl",
        root / "claude-home",
        root / "work",
        root / "verified.json",
        root / "ops",
        root / "bin" / "claude",
    )
    for path in (result.source.parent, result.destination, result.cwd, result.executable.parent):
        path.mkdir()
    result.executable.write_bytes(b"synthetic claude executable")
    result.executable.chmod(0o755)
    result.seal(FIXTURE.read_bytes())
    monkeypatch.setattr(shutil, "which", lambda _: str(result.executable))

    def probe(_: claude_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        assert request.argv == (str(result.executable), "--version")
        return RunResult(0, b"2.1.355 (Claude Code)\n", b"")

    monkeypatch.setattr(claude_checkpoint.ProbeRunner, "run", probe)
    _verify(result)
    return result


def _verify(world: World, **changes: Any) -> None:
    values = {
        "agent": "claude-code",
        "version": "2.1.355",
        "harness_version": HARNESS_VERSION["claude-code"],
        "tier": TIERS["claude-code"],
        "verified_at": "2026-12-25T00:00:00+00:00",
        "inputs": harness_inputs("claude-code"),
        "installation": digest(world.executable.read_bytes()),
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
        assert CONTENT not in capture.out
        result: dict[str, Any] = json.loads(capture.out)
        assert result.pop("version") == 1
        return result

    return run


@pytest.fixture
def fork(world: World, call: Call) -> Call:
    return lambda **flags: call(_argv("fork-checkpoint", world.flags(**flags)))


@pytest.fixture
def refuse(world: World, call: Call) -> Call:
    def run(code: str, exit_code: int = 1, **flags: str) -> dict[str, Any]:
        result = call(_argv("fork-checkpoint", world.flags(**flags)), exit_code)
        assert (result["status"], result["error"]["code"]) == ("refused", code), result
        return result

    return run


@pytest.fixture
def discard(world: World, call: Call) -> Call:
    def run(operation_id: str = OPERATION, exit_code: int = 0) -> dict[str, Any]:
        flags = {"operations": str(world.journal), "operation_id": operation_id}
        return call(_argv("fork-checkpoint-discard", flags), exit_code)

    return run


def _service(world: World) -> PrivateConversionService:
    return PrivateConversionService(
        checkpoint.AdapterRegistry(),
        pi_checkpoint.ProbeRunner(),
        registry_path=world.destination / ".ringleader-checkpoints" / "registry.json",
        operations_path=world.journal,
    )


def _rows() -> Rows:
    return records(FIXTURE.read_bytes())


def _text(rows: Rows) -> str:
    return json.dumps(rows, ensure_ascii=False)


def _crash_at(
    monkeypatch: pytest.MonkeyPatch, label: str, error: type[BaseException]
) -> pytest.MonkeyPatch:
    def interrupt(_: PrivateConversionService, name: str, operation: Operation) -> None:
        if name == label:
            raise error(f"{CONTENT}interrupted")

    monkeypatch.setattr(PrivateConversionService, "_point", interrupt)
    return monkeypatch


def test_fork_keeps_the_conversation_and_leaves_no_copy(world: World, fork: Call) -> None:
    source = world.source.read_bytes()
    result = fork()
    [child] = world.children()
    assert result == {
        "status": "created",
        "operation_id": OPERATION,
        "harness": "claude-code",
        "session_id": child.stem,
        "destination_home": str(world.destination),
        "cwd": str(world.cwd),
        "native_path": str(child),
        "destination_provider": "anthropic",
        "destination_model": MODEL,
        "omitted_setup": [
            "file_history",
            "generated_context",
            "reasoning",
            "request_records",
            "session_settings",
            "subagent_messages",
            "system_prompt",
            "title",
        ],
        "hidden_context": [
            {"kind": "attachment:nested_memory", "count": 1},
            {"kind": "meta", "count": 1},
        ],
    }
    rows = records(child.read_bytes())
    written = _text(rows)
    kept = ["QUESTION_ONE", "TOOL_OUTPUT_ONE", "MEMORY", "ANSWER_TWO", "SUMMARY", "HIDDEN"]
    assert [item for item in [*kept, "TOOL_OUTPUT_TWO 雪"] if f"SRC_{item}" not in written] == []
    assert [item for item in OMITTED if item in written] == []
    answers = [row["message"] for row in rows if row["type"] == "assistant"]
    assert (answers[-1]["content"], answers[-1]["model"]) == (
        [{"type": "text", "text": "SRC_ANSWER_THREE"}],
        "claude-opus-5-6",
    )
    assert rows[-1]["customTitle"] == f"Fork of {SOURCE_ID}"
    assert world.leaks(child) == []
    kept_records = sorted(path.name for path in (world.journal / OPERATION).iterdir())
    assert kept_records == ["journal.json", "receipt.json"]
    assert world.source.read_bytes() == source
    assert child.stat().st_mode & 0o777 == 0o600
    assert fork() == {**result, "status": "already_created"}
    assert world.children() == [child]


def test_retry_accepts_a_new_sealed_copy_of_the_same_bytes(world: World, fork: Call) -> None:
    created = fork()
    world.seal(FIXTURE.read_bytes())
    assert fork() == {**created, "status": "already_created"}


def test_changed_requests_conflict_with_the_operation_id(
    world: World, fork: Call, refuse: Call
) -> None:
    fork()
    other = world.root / "other"
    other.mkdir()
    refuse("operation_conflict", destination_home=str(other))
    refuse("operation_conflict", destination_cwd=str(other))
    refuse("operation_conflict", destination_model="claude-opus-5-6")
    refuse("operation_conflict", title="Different title")
    rows = _rows()
    rows[-1]["message"]["content"][0]["text"] = "SRC_CHANGED"
    world.seal(jsonl(rows))
    refuse("operation_conflict")
    assert len(world.children()) == 1
    assert list(other.iterdir()) == []


def test_custom_title_is_written_and_bound_to_the_operation(
    world: World, fork: Call, refuse: Call
) -> None:
    title = "Release prep — Café"
    created = fork(title=title)
    [child] = world.children()
    assert set(created) == {
        "status",
        "operation_id",
        "harness",
        "session_id",
        "destination_home",
        "cwd",
        "native_path",
        "destination_provider",
        "destination_model",
        "omitted_setup",
        "hidden_context",
    }
    rows = records(child.read_bytes())
    assert [row["customTitle"] for row in rows if row.get("type") == "custom-title"] == [
        title,
        title,
    ]
    escaped_title = json.dumps(title)[1:-1].encode()
    for name in ("journal.json", "receipt.json"):
        raw = (world.journal / OPERATION / name).read_bytes()
        assert title.encode() not in raw
        assert escaped_title not in raw
        assert b"Release prep" not in raw
    assert fork(title=title) == {**created, "status": "already_created"}
    refuse("operation_conflict", title="Another title")
    refuse("operation_conflict")
    assert world.children() == [child]


def test_explicit_default_title_matches_no_title_operation(world: World, fork: Call) -> None:
    created = fork()
    assert fork(title=f"Fork of {SOURCE_ID}") == {**created, "status": "already_created"}
    assert len(world.children()) == 1


@pytest.mark.parametrize(
    "title",
    [
        "",
        " leading",
        "trailing ",
        "   ",
        "line\nbreak",
        "line\rbreak",
        "tab\there",
        "ctrl\x00char",
        "esc\x1bseq",
        "del\x7fchar",
        "sep\u2028char",
        "a" * 201,
    ],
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


def test_accepts_max_length_title(world: World, fork: Call) -> None:
    title = "a" * 200
    created = fork(title=title)
    rows = records(Path(created["native_path"]).read_bytes())
    assert rows[-1]["customTitle"] == title


def _cut_newline(rows: Rows) -> bytes:
    return jsonl(rows)[:-1]


def _cut_row(rows: Rows) -> bytes:
    return jsonl(rows)[:-40]


def _open_call(rows: Rows) -> bytes:
    call = {"type": "tool_use", "id": "toolu_open", "name": "Bash", "input": {"command": "SRC_"}}
    rows[-2]["message"]["content"] = [call]
    return jsonl(rows)


def _last(**message: Any) -> Callable[[Rows], bytes]:
    def change(rows: Rows) -> bytes:
        rows[-1]["message"].update(message)
        return jsonl(rows)

    return change


@pytest.mark.parametrize(
    "change",
    [
        _cut_newline,
        lambda rows: jsonl(rows[:-1]),
        lambda rows: jsonl(rows[:-2]),
        lambda rows: jsonl(rows[:-3]),
        lambda rows: jsonl([*rows, {"type": "last-prompt", "sessionId": SOURCE_ID}]),
        lambda rows: jsonl([*rows[:-1], {**rows[-1], "isSidechain": True}]),
        lambda rows: jsonl([*rows[:-1], {**rows[-1], "uuid": "SRC_ID"}]),
        _open_call,
        _last(stop_reason="tool_use"),
        _last(stop_reason="max_tokens"),
        _last(stop_reason=None),
        _last(model="<synthetic>"),
        _last(content=[{"type": "tool_use", "id": "toolu_x", "name": "Bash", "input": {}}]),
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
        _cut_row,
        lambda rows: b"SRC_ not json\n" + jsonl(rows),
        lambda rows: b'["SRC_"]\n' + jsonl(rows),
        lambda rows: b'{"SRC_":1,"SRC_":2}\n' + jsonl(rows),
        lambda rows: b"\xff\xfeSRC_\n" + jsonl(rows),
        lambda rows: b'{"a":' * 100_000 + b"\n" + jsonl(rows),
        lambda rows: jsonl([row for row in rows if row.get("type") != "assistant"] + rows[-1:]),
        lambda rows: jsonl([row for row in rows if "SRC_TOOL_OUTPUT_TWO" not in _text([row])]),
        _replaced(2, type="SRC_unknown"),
        _replaced(2, type=7),
        _replaced(2, message="SRC_"),
        _replaced(2, timestamp="SRC_"),
        _replaced(9, message={"role": "assistant", "content": [{"type": "SRC_block"}]}),
        _replaced(-3, attachment={"type": "nested_memory", "SRC_": 1}, rendered=None),
        _replaced(-3, attachment=["SRC_"]),
        _replaced(-1, parentUuid="SRC_missing"),
        lambda rows: jsonl(
            [{"type": "content-replacement", "replacements": ["SRC_"], "sessionId": None}, *rows]
        ),
    ],
)
def test_refuses_broken_content_without_quoting_it(
    world: World, refuse: Call, change: Callable[[Rows], bytes]
) -> None:
    world.seal(change(_rows()))
    result = refuse("unsupported_history")
    assert " at " in result["error"]["message"]
    assert list(world.destination.iterdir()) == []
    assert world.leaks() == []


def test_unknown_records_are_skipped_and_reported_without_their_names(
    world: World, fork: Call
) -> None:
    rows = _rows()
    rows.insert(0, {"type": "SRC_new_record", "sessionId": SOURCE_ID, "value": "SRC_NEW"})
    memory = next(row for row in rows if "SRC_MEMORY" in _text([row]))
    memory["attachment"] = {"type": "SRC_ new kind"}
    hidden = next(row for row in rows if row.get("isMeta"))
    unrendered = {**hidden, "type": "attachment", "attachment": {"type": "new_kind"}}
    del unrendered["message"], unrendered["isMeta"]
    rows[rows.index(hidden)] = unrendered
    world.seal(jsonl(rows))
    result = fork()
    assert "unrecognized_records" in result["omitted_setup"]
    assert result["hidden_context"] == [{"kind": "attachment:unrecognized", "count": 1}]
    assert "SRC_NEW" not in world.children()[0].read_text()


def test_an_unnamed_system_record_outside_the_conversation_is_skipped(
    world: World, fork: Call
) -> None:
    rows = _rows()
    stray = {
        "type": "system",
        "uuid": "99999999-9999-4999-8999-999999999999",
        "parentUuid": None,
        "sessionId": SOURCE_ID,
        "timestamp": rows[-1]["timestamp"],
    }
    world.seal(jsonl([*rows[:-1], stray, rows[-1]]))
    result = fork()
    assert result["status"] == "created"
    assert "unrecognized_records" in result["omitted_setup"]


def test_reports_a_missing_claude(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert refuse("unsupported_writer")["error"]["message"] == "Claude Code is not on PATH"


def test_refuses_another_sessions_rows(world: World, refuse: Call) -> None:
    refuse("source_identity_mismatch", source_id="6e4ad1f3-37c3-4f4a-af73-aa7f8e98f891")
    rows = _rows()
    del rows[-1]["sessionId"]
    world.seal(jsonl(rows))
    refuse("source_identity_mismatch")


def test_refuses_unsealed_or_misplaced_sources(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse("source_changed", source_sha256="0" * 64)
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
    for name in (".claude", "Projects"):
        store = world.root / name
        store.mkdir()
        os.link(world.source, store / world.source.name)
        refuse("unsafe_path", source_home=str(store))
        (store / world.source.name).unlink()
    refuse("unsafe_path", destination_home=str(world.source.parent))
    refuse("unsafe_path", operations=str(world.destination / "ops"))
    size = world.source.stat().st_size
    harness = checkpoint.replace(claude_checkpoint.HARNESS, max_bytes=size - 1)
    monkeypatch.setattr(claude_checkpoint, "HARNESS", harness)
    refuse("unsafe_source")
    assert list(world.destination.iterdir()) == []


@pytest.mark.parametrize("model", ["opus", "default", "claude-opus-5-6[2m]", "claude-", "Claude-x"])
def test_refuses_inexact_models(world: World, refuse: Call, model: str) -> None:
    refuse("invalid_request", destination_model=model)


def test_refuses_other_destinations(world: World, refuse: Call) -> None:
    refuse("unsupported_destination", destination_provider="bedrock")
    deep = world.root.joinpath(*["d" * 60] * 4)
    deep.mkdir(parents=True)
    refuse("unsafe_path", destination_cwd=str(deep))
    (world.destination / "projects").symlink_to(world.cwd, target_is_directory=True)
    refuse("unsafe_path")
    assert list(world.cwd.iterdir()) == []


@pytest.mark.parametrize(
    "record",
    [
        {"installation": "0" * 64},
        {"installation": None},
        {"version": "2.1.354"},
        {"inputs": "stale"},
        {"harness_version": 1},
    ],
)
def test_requires_a_passing_check_of_this_installation(
    world: World, refuse: Call, record: dict[str, Any]
) -> None:
    _verify(world, **record)
    result = refuse("unsupported_writer")
    assert "rl doctor --verify-conversion claude" in result["error"]["message"]
    assert "every Claude update" in result["error"]["message"]


def test_refuses_an_installation_that_changes_during_identity_check(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mutating_identity(executable: str) -> str:
        value = checkpoint.executable_identity(executable)
        world.executable.write_bytes(b"updated claude executable!!")
        return value

    monkeypatch.setattr(
        claude_checkpoint,
        "INSTALLATION",
        checkpoint.replace(claude_checkpoint.INSTALLATION, identity=mutating_identity),
    )
    refuse("writer_changed")
    assert list(world.destination.iterdir()) == []


def test_refuses_an_installation_that_changes_during_the_fork(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(_: claude_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        world.executable.write_bytes(b"updated claude executable!!")
        return RunResult(0, b"2.1.355 (Claude Code)\n", b"")

    monkeypatch.setattr(claude_checkpoint.ProbeRunner, "run", probe)
    refuse("writer_changed")
    assert list(world.destination.iterdir()) == []


def test_refuses_a_source_replaced_during_conversion(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(_: claude_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        world.seal(FIXTURE.read_bytes())
        return RunResult(0, b"2.1.355 (Claude Code)\n", b"")

    monkeypatch.setattr(claude_checkpoint.ProbeRunner, "run", probe)
    refuse("source_changed")
    assert list(world.destination.iterdir()) == []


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
    monkeypatch.setattr(
        PrivateConversionService, "_point", lambda _, name, operation: seen.append(name)
    )
    fork()
    assert seen == ["before:create", *BEFORE_LINK, *AFTER_LINK, *COMPLETE]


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
    copy = world.journal / OPERATION / "artifacts.json"
    assert world.leaks(*visible, *world.private(), copy) == []
    result = fork()
    assert result["status"] == ("created" if label == "before:create" else "already_created")
    [child] = world.children()
    assert visible in ([], [child])
    assert (result["native_path"], world.copies()) == (str(child), [])
    unproven = 1 if label == "before:prepare:0:owner" else 0
    assert [path.stat().st_size for path in world.private()] == [0] * unproven
    assert world.leaks(child) == []


@pytest.mark.parametrize(
    "interrupted",
    [
        ["receipt.json"],
        ["journal.json"],
        ["artifacts.json"],
        ["artifacts.json", "receipt.json"],
        ["artifacts.json", "journal.json"],
        ["artifacts.json", "artifacts.json"],
    ],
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
        result = refuse("publication_failed")
    assert "ValueError at " in result["error"]["message"]
    assert OperationStore(world.journal).load(OPERATION).last_error == "ValueError"


def test_the_error_log_stays_free_of_content(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_config(Config(debug=True))
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:registry:action", RuntimeError)
        refuse("publication_failed")
    rows = _rows()
    rows[2]["type"] = "SRC_unknown"
    world.seal(jsonl(rows))
    refuse("unsupported_history")
    log = error_log_path()
    assert CONTENT not in (log.read_text() if log.exists() else "")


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
        message = refuse("cleanup_failed")["error"]["message"]
        [child] = world.children()
        assert (str(child) in message, "Permission denied" in message) == (True, True)
        refuse("cleanup_failed")
        assert discard(exit_code=1)["error"]["code"] == "cleanup_failed"
    assert world.copies() == ["artifacts.json"]
    assert discard()["status"] == "already_created"
    assert world.copies() == []
    assert fork()["native_path"] == str(child)


@pytest.mark.parametrize("change", ["missing", "changed", "replaced"])
def test_a_changed_child_conflicts_and_is_left_alone(
    world: World, fork: Call, refuse: Call, change: str
) -> None:
    child = Path(fork()["native_path"])
    data = child.read_bytes()
    child.rename(world.root / "moved")
    if change != "missing":
        child.write_bytes(data + (b"\n" if change == "changed" else b""))
    before = child.read_bytes() if child.exists() else None
    refuse("operation_conflict")
    assert (child.read_bytes() if child.exists() else None) == before


def test_a_damaged_copy_stops_recovery(
    world: World, refuse: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action", OSError)
        refuse("publication_failed")
    copy = world.journal / OPERATION / "artifacts.json"
    copy.write_bytes(copy.read_bytes() + b"SRC_")
    refuse("publication_failed")
    copy.unlink()
    refuse("operation_conflict")
    assert world.children() == []


def test_concurrent_retries_publish_one_child(world: World) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claude_checkpoint.fork_checkpoint, [world.request()] * 4))
    assert sorted(result.status for result in results) == ["already_created"] * 3 + ["created"]
    assert [str(path) for path in world.children()] == list(
        {result.native_path for result in results}
    )
    assert world.copies() == []


def test_discard_blocks_an_id_that_never_ran(world: World, refuse: Call, discard: Call) -> None:
    assert discard(exit_code=1)["error"]["code"] == "unsafe_path"
    world.journal.mkdir()
    empty = {"operation_id": OPERATION, "session_id": None, "native_path": None}
    expected = {**empty, "unverified_files": []}
    assert discard() == {"status": "discarded", **expected}
    assert discard() == {"status": "already_discarded", **expected}
    refuse("operation_discarded")
    assert list(world.destination.iterdir()) == []
    assert discard("not-an-id", exit_code=2)["error"]["code"] == "invalid_request"


@pytest.mark.parametrize("label", [*BEFORE_LINK, *AFTER_LINK])
def test_discard_deletes_the_copy_of_an_interrupted_fork(
    world: World, refuse: Call, discard: Call, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, label, KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            main(_argv("fork-checkpoint", world.flags()))
    unproven = [str(path) for path in world.private()] if label == "before:prepare:0:owner" else []
    children = world.children()
    result = discard()
    assert result == {
        "status": "discarded",
        "operation_id": OPERATION,
        "session_id": children[0].stem if children else None,
        "native_path": str(children[0]) if children else None,
        "unverified_files": unproven,
    }
    assert [path.stat().st_size for path in world.private()] == [0 for _ in unproven]
    assert (world.children(), world.copies(), world.leaks(*children)) == (children, [], [])
    assert discard() == {**result, "status": "already_discarded"}
    refuse("operation_discarded")
    assert world.children() == children
    assert len(unfinished_rows(_service(world))) == len(unproven)


def test_an_interrupted_discard_already_blocks_the_id_and_can_be_repeated(
    world: World,
    refuse: Call,
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action", OSError)
        refuse("publication_failed")
    with monkeypatch.context() as patch:

        def fail(*_: Any) -> None:
            raise OSError("interrupted")

        patch.setattr(OperationStore, "delete_copy", fail)
        error = discard(exit_code=1)["error"]
        assert error["code"] == "discard_failed"
        assert str(world.journal / OPERATION) in error["message"]
    assert _require_listed(world) in _transactions(world, capsys)
    refuse("operation_discarded")
    assert discard()["status"] == "already_discarded"
    assert (world.copies(), world.private()) == ([], [])
    assert unfinished_rows(_service(world)) == []


def _transactions(world: World, capsys: pytest.CaptureFixture[str]) -> str:
    assert main(["data", "transaction", "list", "--operations", str(world.journal)]) == 0
    return capsys.readouterr().out


def _require_listed(world: World) -> str:
    [row] = unfinished_rows(_service(world))
    problem = (
        "discarded, but private files are left; end it with: rl session fork-checkpoint-discard "
        f"--operations {world.journal} --operation-id {OPERATION}"
    )
    assert row["error"] == problem
    return problem


def test_a_discard_interrupted_after_the_copy_stays_listed(
    world: World,
    refuse: Call,
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action", OSError)
        refuse("publication_failed")
    with monkeypatch.context() as patch:

        def interrupt(*_: Any) -> None:
            raise KeyboardInterrupt

        patch.setattr(private, "_discard_publishers", interrupt)
        with pytest.raises(KeyboardInterrupt):
            discard()
    assert (world.copies(), len(world.private())) == ([], 1)
    assert _require_listed(world) in _transactions(world, capsys)
    assert discard()["unverified_files"] == []
    assert (world.private(), unfinished_rows(_service(world))) == ([], [])
    assert _transactions(world, capsys) == "No conversion transactions.\n"


def _damage(path: Path, how: str) -> None:
    if how == "broken":
        path.write_text(f"{{{CONTENT}")
    else:
        path.write_text(json.dumps({**json.loads(path.read_text()), "version": 99}))


@pytest.mark.parametrize("how", ["version", "broken"])
def test_discard_deletes_the_copy_when_the_journal_cannot_be_read(
    world: World, refuse: Call, discard: Call, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action", OSError)
        refuse("publication_failed")
    _damage(world.journal / OPERATION / "journal.json", how)
    [pending] = world.private()
    result = discard()
    assert result == {
        "status": "discarded",
        "operation_id": OPERATION,
        "session_id": None,
        "native_path": None,
        "unverified_files": [str(pending)],
    }
    assert (world.copies(), world.private()) == ([], [pending])
    assert discard() == {**result, "status": "already_discarded"}
    refuse("operation_discarded")
    _require_listed(world)
    pending.unlink()
    assert discard()["unverified_files"] == []
    assert unfinished_rows(_service(world)) == []


def test_discard_reports_a_session_it_cannot_prove_and_an_unreadable_receipt(
    world: World, fork: Call, discard: Call
) -> None:
    session = fork()["native_path"]
    folder = world.journal / OPERATION
    _damage(folder / "journal.json", "version")
    assert discard()["unverified_files"] == [session]
    assert unfinished_rows(_service(world)) == []
    _damage(folder / "receipt.json", "broken")
    assert discard()["unverified_files"] == [str(folder / "receipt.json")]
    assert world.children() == [Path(session)]


def test_doctor_lists_a_private_fork_until_it_is_finished_or_discarded(
    world: World,
    fork: Call,
    refuse: Call,
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = _service(world)
    command = f"fork-checkpoint-discard --operations {world.journal} --operation-id {OPERATION}"
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:cleanup", KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            main(_argv("fork-checkpoint", world.flags()))
    [row] = unfinished_rows(service)
    assert (row["state"], world.copies()) == ("complete", ["artifacts.json"])
    assert row["error"].endswith(command)
    assert fork()["status"] == "already_created"
    assert (unfinished_rows(service), world.copies()) == ([], [])

    second = "0000000000000000000000000000000b"
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action", OSError)
        refuse("publication_failed", operation_id=second)
    [row] = unfinished_rows(service)
    assert (row["id"], row["state"]) == (second, "running")
    assert row["error"].startswith("OSError; repeat the fork, or end it with: ")
    discard(second)
    assert unfinished_rows(service) == []
    listed = _transactions(world, capsys)
    assert OPERATION in listed
    assert second not in listed


def test_discard_never_removes_a_created_session(world: World, fork: Call, discard: Call) -> None:
    created = fork()
    assert discard() == {**created, "status": "already_created"}
    assert fork() == {**created, "status": "already_created"}


def test_discard_and_transactions_keep_to_their_own_operations(
    world: World, fork: Call, discard: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    fork()
    service = _service(world)
    for action in (service.resume, service.rollback):
        with pytest.raises(checkpoint.PreservationError, match="fork-checkpoint-discard"):
            action(OPERATION)
    ordinary = world.journal / ("b" * 32)
    ordinary.mkdir()
    (ordinary / "journal.json").write_text("{}")
    assert discard("b" * 32, exit_code=1)["error"]["code"] == "operation_conflict"
    assert [path.name for path in ordinary.iterdir()] == ["journal.json"]
