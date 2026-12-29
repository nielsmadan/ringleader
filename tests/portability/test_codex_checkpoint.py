from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ringleader.cli import main
from ringleader.paths import checkpoint_registry, default_registry
from ringleader.portability import checkpoint, codex_checkpoint, codex_history
from ringleader.portability.capabilities import (
    AdapterRegistry,
    NativeRoots,
    NativeStage,
    RunRequest,
    RunResult,
    SourceRequest,
)
from ringleader.portability.codex import CodexAdapter
from ringleader.portability.codex_state import inspect_database
from ringleader.portability.model import Identity, PreservationError
from ringleader.portability.native import jsonl, records
from ringleader.portability.operations import OperationStore, digest
from ringleader.portability.private import PrivateConversionService
from ringleader.portability.service import ConversionRequest, ConversionService, LineageMirror
from ringleader.portability.verification import (
    HARNESS_VERSION,
    TIERS,
    VerificationRecord,
    _input_names,
    harness_inputs,
    load_verified,
    record_verified,
)
from ringleader.portability.verify import codex as verify_codex
from ringleader.portability.verify.common import VerificationFailed
from ringleader.portability.verify.workflow import verify_and_record
from tests.portability.test_codex import initialized
from tests.portability.test_pi_checkpoint import _argv, _crash_at

FIXTURES = Path(__file__).parents[1] / "fixtures"
FIXTURE = FIXTURES / "codex-0.179.0-ordinary.jsonl"
PLAIN = FIXTURES / "codex-0.179.0-checkpoint.jsonl"
SOURCE_ID = "01a2b1fb-c2a9-73d3-ac54-6cd9713db1bb"
PLAIN_ID = "01a2a419-2ade-7381-813c-bf0582762373"
PARENT_ID = "01a2b1fb-0000-7000-8000-000000000001"
OPERATION = "00000000000000000000000000000002"
ISO = "2026-12-23T18:10:42.555Z"
PROVIDER = "destination-fixture"
MODEL = "next-model"
CONTENT = (b"SYNTHETIC_", b"SOURCE_ONLY")
ENCODED = re.compile(rb"[A-Za-z0-9+/]{24,}={0,2}")
Rows = list[dict[str, Any]]
Call = Callable[..., dict[str, Any]]


def _holds(data: bytes, markers: tuple[bytes, ...]) -> bool:
    """Journals store file bytes as base64, which a plain search never matches."""
    encoded = (run.group() for run in ENCODED.finditer(data))
    texts = [data, *(base64.b64decode(run[: len(run) - len(run) % 4]) for run in encoded)]
    return any(marker in text for marker in markers for text in texts)


def _rows() -> Rows:
    return records(FIXTURE.read_bytes())


@dataclass(frozen=True)
class World:
    root: Path
    source: Path
    destination: Path
    cwd: Path
    verified: Path
    journal: Path
    executable: Path
    schema: str

    def seal(self, data: bytes | Rows) -> None:
        self.source.unlink(missing_ok=True)
        self.source.write_bytes(data if isinstance(data, bytes) else jsonl(data))
        self.source.chmod(0o400)

    def flags(self, **overrides: str) -> dict[str, str]:
        return {
            "source_home": str(self.source.parent),
            "source_file": self.source.name,
            "source_agent": "codex",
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

    def record(self, **changes: Any) -> None:
        record_verified(
            self.verified,
            VerificationRecord(
                **{
                    "agent": "codex",
                    "version": "0.179.0",
                    "harness_version": HARNESS_VERSION["codex"],
                    "tier": TIERS["codex"],
                    "verified_at": ISO,
                    "schema_identity": self.schema,
                    "inputs": harness_inputs("codex"),
                    "installation": checkpoint.executable_identity(str(self.executable)),
                    **changes,
                }
            ),
        )

    def children(self) -> list[Path]:
        return sorted((self.destination / "sessions").rglob("*.jsonl"))

    def private(self) -> list[Path]:
        return sorted(self.destination.rglob("*.pending"))

    def copy(self) -> Path:
        return self.journal / OPERATION / "artifacts.json"

    @property
    def state(self) -> Path:
        return self.destination / "state_5.sqlite"

    def leaks(self, markers: tuple[bytes, ...] = CONTENT) -> list[Path]:
        return sorted(
            path
            for path in self.root.rglob("*")
            if path.is_file() and path != self.source and _holds(path.read_bytes(), markers)
        )

    def database(self, sql: str, *values: Any) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(self.state)) as connection, connection:
            return connection.execute(sql, values).fetchall()

    def threads(self) -> list[tuple[Any, ...]]:
        return self.database("SELECT id,model,model_provider,cwd,rollout_path FROM threads")

    def index_names(self) -> list[str]:
        path = self.destination / "session_index.jsonl"
        return [row["id"] for row in records(path.read_bytes())] if path.exists() else []

    def seen(self) -> tuple[list[str], list[Path], list[tuple[Any, ...]]]:
        return self.index_names(), self.children(), self.threads()

    def target(self) -> str:
        return OperationStore(self.journal).load(OPERATION).target.native_id

    def assert_one_fork(self, session_id: str) -> None:
        [child] = self.children()
        assert self.threads() == [(session_id, MODEL, PROVIDER, str(self.cwd), str(child))]
        assert self.index_names() == [session_id]
        assert OperationStore(self.journal).load(OPERATION).state == "complete"
        assert self.leaks() == sorted([child, self.state])
        assert self.leaks((b"SOURCE_ONLY",)) == []


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    root = tmp_path.resolve()
    source_home, cwd = root / "checkpoint", root / "cwd"
    source_home.mkdir()
    cwd.mkdir()
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    target = initialized(root / "target")
    executable = root / "codex-binary"
    executable.write_bytes(b"synthetic codex executable")
    world = World(
        root,
        source_home / "complete.jsonl",
        target.store,
        cwd,
        root / "verified.json",
        root / "ops",
        executable,
        inspect_database(target, None),
    )
    world.seal(FIXTURE.read_bytes())
    world.record()
    monkeypatch.setattr(shutil, "which", lambda _: str(executable))

    def probe(_: codex_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        assert request.argv == (str(executable), "--version")
        return RunResult(0, b"codex-cli 0.179.0\n", b"")

    monkeypatch.setattr(codex_checkpoint.ProbeRunner, "run", probe)
    return world


@pytest.fixture
def call(capsys: pytest.CaptureFixture[str]) -> Call:
    def run(argv: list[str], exit_code: int = 0) -> dict[str, Any]:
        assert main(argv) == exit_code
        capture = capsys.readouterr()
        assert capture.err == ""
        assert not _holds(capture.out.encode(), CONTENT)
        result: dict[str, Any] = json.loads(capture.out)
        assert result.pop("version") == 1
        return result

    return run


@pytest.fixture
def fork(world: World, call: Call) -> Call:
    return lambda **flags: call(_argv("fork-checkpoint", world.flags(**flags)))


@pytest.fixture
def refuse(world: World, call: Call) -> Callable[..., str]:
    def run(code: str, exit_code: int = 1, **flags: str) -> str:
        result = call(_argv("fork-checkpoint", world.flags(**flags)), exit_code)
        assert (result["status"], result["error"]["code"]) == ("refused", code), result
        message: str = result["error"]["message"]
        return message

    return run


@pytest.fixture
def discard(world: World, call: Call) -> Call:
    def run(exit_code: int = 0) -> dict[str, Any]:
        flags = {"operations": str(world.journal), "operation_id": OPERATION}
        return call(_argv("fork-checkpoint-discard", flags), exit_code)

    return run


def test_fork_keeps_the_conversation_and_leaves_no_copy(world: World, fork: Call) -> None:
    source, before = world.source.read_bytes(), world.source.stat()
    result = fork()
    [child] = world.children()
    assert result == {
        "status": "created",
        "operation_id": OPERATION,
        "harness": "codex",
        "session_id": result["session_id"],
        "destination_home": str(world.destination),
        "cwd": str(world.cwd),
        "native_path": str(child),
        "destination_provider": PROVIDER,
        "destination_model": MODEL,
        "omitted_setup": [
            "base_instructions",
            "harness_context",
            "reasoning",
            "review_records",
            "thread_settings",
            "token_usage",
            "turn_context",
            "world_state",
        ],
        "hidden_context": [{"kind": "user_message:compaction.summary", "count": 1}],
    }
    rows = records(child.read_bytes())
    header = rows[0]["payload"]
    assert header["id"] == header["session_id"] == result["session_id"] != SOURCE_ID
    assert (header["cwd"], header["model_provider"]) == (str(world.cwd), PROVIDER)
    assert (header["history_mode"], header["multi_agent_version"]) == ("paginated", "v1")
    assert SOURCE_ID not in "".join(json.dumps(row) for row in rows[1:])
    assert [row["type"] for row in rows].count("compacted") == 1
    assert {row["payload"]["type"] for row in rows if row["type"] == "response_item"} == {
        "message",
        "function_call",
        "function_call_output",
    }
    assert world.database("SELECT preview,first_user_message,history_mode FROM threads") == [
        ("SYNTHETIC_FIRST_QUESTION", "SYNTHETIC_FIRST_QUESTION", "paginated")
    ]
    world.assert_one_fork(result["session_id"])
    store = OperationStore(world.journal)
    receipt = store.receipt(store.load(OPERATION))
    shown = [row["payload"].get("item", {}).get("type") for row in rows]
    assert receipt.message_count == shown.count("UserMessage") + shown.count("AgentMessage") == 8
    assert fork() == {**result, "status": "already_created"}
    world.assert_one_fork(result["session_id"])
    assert (world.source.read_bytes(), world.source.stat()) == (source, before)


def test_a_plain_text_session_still_forks(world: World, fork: Call) -> None:
    world.seal(PLAIN.read_bytes())
    result = fork(source_id=PLAIN_ID)
    spoken = [
        (row["payload"]["role"], row["payload"]["content"][0]["text"])
        for row in records(Path(result["native_path"]).read_bytes())
        if row["type"] == "response_item"
    ]
    assert spoken == [("user", "SYNTHETIC QUESTION A"), ("assistant", "SYNTHETIC ANSWER 1")]
    assert result["hidden_context"] == []


def test_a_fork_can_be_forked_again(world: World, fork: Call) -> None:
    first = fork()
    world.seal(Path(first["native_path"]).read_bytes())
    second = fork(source_id=first["session_id"], operation_id="0" * 31 + "3")
    before, after = (
        codex_history.replay(codex_history.parse(Path(result["native_path"]).read_bytes())[0])
        for result in (first, second)
    )
    assert before == after
    assert second["session_id"] != first["session_id"]
    assert len(world.threads()) == 2


def test_retry_accepts_a_new_sealed_copy_of_the_same_bytes(world: World, fork: Call) -> None:
    created = fork()
    world.seal(FIXTURE.read_bytes())
    assert fork() == {**created, "status": "already_created"}


def test_changed_requests_conflict_with_the_operation_id(
    world: World, fork: Call, refuse: Callable[..., str]
) -> None:
    created = fork()
    other = world.root / "other"
    other.mkdir()
    refuse("operation_conflict", destination_cwd=str(other))
    refuse("operation_conflict", destination_provider="other-provider")
    refuse("operation_conflict", destination_model="other-model")
    refuse("operation_conflict", title="Different title")
    world.seal(FIXTURE.read_bytes().replace(b"SYNTHETIC_TOOL_ANSWER", b"SYNTHETIC_TOOL_CHANGE"))
    refuse("operation_conflict")
    world.assert_one_fork(created["session_id"])


def test_custom_title_is_written_and_bound_to_the_operation(
    world: World, fork: Call, refuse: Callable[..., str]
) -> None:
    title = "Release prep — Codex"
    created = fork(title=title)
    [child] = world.children()
    rows = records(child.read_bytes())
    assert rows[0]["payload"]["ringleader_title"] == title
    index_rows = records((world.destination / "session_index.jsonl").read_bytes())
    assert [(row["id"], row["thread_name"]) for row in index_rows] == [
        (created["session_id"], title)
    ]
    assert world.database("SELECT title FROM threads WHERE id=?", created["session_id"]) == [
        (title,)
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
    world.assert_one_fork(created["session_id"])


def test_interrupted_custom_title_fork_conflicts_on_different_title_and_recovers_on_same(
    world: World, fork: Call, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    title = "Interrupted custom title"
    with monkeypatch.context() as patch:
        _crash_at(patch, "before:file:0:action", KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            main(_argv("fork-checkpoint", world.flags(title=title)))
    refuse("operation_conflict", title="Different title")
    refuse("operation_conflict")
    recovered = fork(title=title)
    assert recovered["status"] == "already_created"
    world.assert_one_fork(recovered["session_id"])
    index_rows = records((world.destination / "session_index.jsonl").read_bytes())
    assert [(row["id"], row["thread_name"]) for row in index_rows] == [
        (recovered["session_id"], title)
    ]


@pytest.mark.parametrize(
    "title",
    ["", " leading", "trailing ", "line\nbreak", "ctrl\x00char", "a" * 201],
)
def test_refuses_invalid_titles_before_opening_paths(
    world: World, refuse: Callable[..., str], title: str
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
    assert world.seen() == ([], [], [])
    assert not world.journal.exists()


def _added(row: dict[str, Any]) -> bytes:
    rows = _rows()
    end = max(i for i, item in enumerate(rows) if item["payload"].get("role") == "assistant")
    joined = [*rows[:end], {"timestamp": ISO, **row}, *rows[end:]]
    return jsonl([{**item, "ordinal": ordinal} for ordinal, item in enumerate(joined)])


def _seam() -> int:
    return next(index for index, row in enumerate(_rows()) if "history_base" in row["payload"])


REFUSED: dict[str, tuple[Callable[[], bytes], str, str]] = {
    "running": (lambda: jsonl(_rows()[:-1]), "unfinished_turn", "still running"),
    "cut off": (lambda: FIXTURE.read_bytes()[:-1], "unfinished_turn", "cut off"),
    "unknown item": (
        lambda: _added(
            {"type": "response_item", "payload": {"type": "new_item", "x": "SOURCE_ONLY"}}
        ),
        "unsupported_history",
        "Unknown Codex model item new_item",
    ),
    "unknown part": (
        lambda: _added(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "SOURCE_ONLY part", "text": "SOURCE_ONLY"}],
                },
            }
        ),
        "unsupported_history",
        "Unknown Codex content block unrecognized",
    ),
    "wrong older file": (
        lambda: (
            jsonl(_rows()[: _seam()]).replace(b"_FIRST_QUESTION", b"_OTHER_LONGER_QUESTION")
            + jsonl(_rows()[_seam() :])
        ),
        "unsupported_history",
        "do not fit",
    ),
    "forgotten older file": (
        lambda: jsonl(_rows()[_seam() :]),
        "unsupported_history",
        "lacks the older rollout",
    ),
    "sub-agent": (
        lambda: FIXTURE.read_bytes().replace(b'"source":"', b'"parent_thread_id":"x","source":"'),
        "unsupported_history",
        "sub-agent's own thread",
    ),
    "not JSON": (
        lambda: FIXTURE.read_bytes() + b"SOURCE_ONLY\n",
        "unsupported_history",
        "JSONDecodeError",
    ),
    "empty": (lambda: b"", "unfinished_turn", "cut off"),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_refused_copy_leaves_nothing_and_is_not_quoted(
    world: World, refuse: Callable[..., str], name: str
) -> None:
    data, code, problem = REFUSED[name]
    world.seal(data())
    assert problem in refuse(code)
    assert world.seen() == ([], [], [])
    assert world.leaks() == []


def _is_question(row: dict[str, Any]) -> bool:
    return row["payload"].get("role") == "user"


def _is_shown(row: dict[str, Any]) -> bool:
    return row["payload"].get("type") == "item_completed"


@pytest.mark.parametrize(
    ("lost", "problem"),
    [(_is_question, "would lack a Codex message"), (_is_shown, "")],
    ids=["model", "shown"],
)
def test_a_loss_during_conversion_is_found_before_anything_is_published(
    world: World,
    refuse: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    lost: Callable[[dict[str, Any]], bool],
    problem: str,
) -> None:
    write = codex_history.written

    def losing(*args: Any) -> Rows:
        rows = write(*args)
        last = max(index for index, row in enumerate(rows) if lost(row))
        kept = [*rows[:last], *rows[last + 1 :]]
        return [{**row, "ordinal": ordinal} for ordinal, row in enumerate(kept)]

    monkeypatch.setattr(codex_history, "written", losing)
    assert problem in refuse("unsupported_history")
    assert world.seen() == ([], [], [])
    assert world.leaks() == []


def test_a_part_that_the_reader_loses_without_a_name_is_found_as_well(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    carried = codex_history._carried_item

    def losing(item: dict[str, Any], readable: bool) -> Any:
        if item["type"] == "function_call_output":
            return None, codex_history.NOTHING
        return carried(item, readable)

    monkeypatch.setattr(codex_history, "_carried_item", losing)
    assert "would lack a Codex function_call_output" in refuse("unsupported_history")
    assert world.seen() == ([], [], [])


def test_refuses_another_session_and_invalid_coordinates(
    world: World, refuse: Callable[..., str]
) -> None:
    refuse("source_identity_mismatch", source_id=PARENT_ID)
    refuse("unsupported_harness", source_agent="droid")
    refuse("invalid_request", destination_model="two words")
    refuse("invalid_request", source_id="01a2b1fb")
    with pytest.raises(checkpoint.CheckpointRefusal, match="Only Codex is supported"):
        codex_checkpoint.fork_checkpoint(replace(world.request(), source_agent="pi"))
    assert world.seen() == ([], [], [])


def test_refuses_unsealed_or_misplaced_sources(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse("source_changed", source_sha256="0" * 64)
    for mode in (0o600, 0o440, 0o444, 0o500):
        world.source.chmod(mode)
        assert "mode 0400" in refuse("unsafe_source")
    world.source.chmod(0o400)
    alias = world.source.with_name("alias.jsonl")
    alias.symlink_to(world.source)
    refuse("unsafe_source", source_file=alias.name)
    alias.unlink()
    alias.hardlink_to(world.source)
    refuse("unsafe_source")
    alias.unlink()
    for name in (".codex", "Sessions", "archived_sessions"):
        store = world.root / name
        store.mkdir()
        os.link(world.source, store / world.source.name)
        refuse("unsafe_path", source_home=str(store))
        (store / world.source.name).unlink()
    size = world.source.stat().st_size
    harness = codex_checkpoint.HARNESS
    monkeypatch.setattr(codex_checkpoint, "HARNESS", replace(harness, max_bytes=size - 1))
    refuse("unsafe_source")
    assert world.seen() == ([], [], [])
    monkeypatch.setattr(codex_checkpoint, "HARNESS", replace(harness, max_bytes=size))
    assert codex_checkpoint.fork_checkpoint(world.request()).status == "created"


@pytest.mark.parametrize(
    "entry", ["sessions", "session_index.jsonl", "state_5.sqlite-wal", "state_5.sqlite-shm"]
)
def test_linked_destination_entries_are_not_written_through(
    world: World, refuse: Callable[..., str], entry: str
) -> None:
    outside = world.root / "outside"
    outside.mkdir()
    (world.destination / entry).symlink_to(outside / "target")
    refuse("unsafe_path")
    assert list(outside.iterdir()) == []


def test_a_linked_database_is_not_written_through(world: World, refuse: Callable[..., str]) -> None:
    outside = world.state.rename(world.root / "outside.sqlite")
    before = outside.read_bytes()
    world.state.symlink_to(outside)
    refuse("unsafe_path")
    assert outside.read_bytes() == before


@pytest.mark.parametrize(
    "proof",
    [
        "version",
        "failed-probe",
        "other-binary",
        "no-record",
        "no-installation",
        "no-schema",
        "stale-harness",
    ],
)
def test_writer_requires_verified_executable_version_and_harness(
    world: World, monkeypatch: pytest.MonkeyPatch, refuse: Callable[..., str], proof: str
) -> None:
    if proof == "version":
        monkeypatch.setattr(
            codex_checkpoint.ProbeRunner,
            "run",
            lambda *_: RunResult(0, b"codex-cli 0.180.0\n", b""),
        )
    elif proof == "failed-probe":
        monkeypatch.setattr(
            codex_checkpoint.ProbeRunner,
            "run",
            lambda *_: RunResult(1, b"codex-cli 0.179.0\n", b""),
        )
    elif proof == "other-binary":
        world.executable.write_bytes(b"another build")
    elif proof == "no-record":
        world.verified.unlink()
    elif proof == "no-installation":
        world.record(installation=None)
    elif proof == "no-schema":
        world.record(schema_identity=None)
    else:
        world.record(inputs="stale")
    refuse("unsupported_writer")
    assert world.seen() == ([], [], [])


def test_executable_changing_during_verification_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, refuse: Callable[..., str]
) -> None:
    def probe(*_: object) -> RunResult:
        world.executable.write_bytes(b"upgraded")
        return RunResult(0, b"codex-cli 0.179.0\n", b"")

    monkeypatch.setattr(codex_checkpoint.ProbeRunner, "run", probe)
    refuse("writer_changed")
    assert world.seen() == ([], [], [])


def test_another_codex_on_the_path_during_verification_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, refuse: Callable[..., str]
) -> None:
    other = world.root / "other-codex"
    other.write_bytes(world.executable.read_bytes())

    def probe(*_: object) -> RunResult:
        monkeypatch.setattr(shutil, "which", lambda _: str(other))
        return RunResult(0, b"codex-cli 0.179.0\n", b"")

    monkeypatch.setattr(codex_checkpoint.ProbeRunner, "run", probe)
    refuse("writer_changed")
    assert world.seen() == ([], [], [])


@pytest.mark.parametrize("state", ["uninitialized", "other-schema", "backfilling", "sqlite-home"])
def test_destination_must_be_initialized_and_compatible(
    world: World, refuse: Callable[..., str], state: str
) -> None:
    home = world.destination
    if state == "uninitialized":
        home = world.root / "empty-home"
        home.mkdir()
    elif state == "other-schema":
        world.database("CREATE TABLE unexpected (id TEXT)")
    elif state == "backfilling":
        world.database("UPDATE backfill_state SET status='running'")
    else:
        (home / "config.toml").write_text('sqlite_home = "/elsewhere"\n')
    refuse("unsupported_destination", destination_home=str(home))
    assert not (home / "sessions").exists()
    assert not (home / "session_index.jsonl").exists()


NOTHING = [
    "after:create",
    "before:lineage:intent",
    "after:lineage:intent",
    "before:lineage:action",
    "after:lineage:action",
    "before:lineage:done",
    "after:lineage:done",
    "before:index:intent",
    "after:index:intent",
    "before:index:action",
]
LISTED = [
    "after:index:action",
    "before:index:done",
    "after:index:done",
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
FILE = [
    "after:file:0:action",
    "before:file:0:done",
    "after:file:0:done",
    "before:database:intent",
    "after:database:intent",
    "before:database:action",
]
REGISTERED = [
    "after:database:action",
    "before:database:done",
    "after:database:done",
    "before:registry:intent",
    "after:registry:intent",
    "before:registry:action",
    "after:registry:action",
    "before:registry:done",
    "after:registry:done",
    "before:complete",
]
COMPLETE = ["after:complete", "before:cleanup", "after:cleanup"]
UNFINISHED = [*NOTHING, *LISTED, *FILE, *REGISTERED]


def _interrupt(world: World, monkeypatch: pytest.MonkeyPatch, label: str) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, label, KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            main(_argv("fork-checkpoint", world.flags()))


def test_every_publication_step_has_an_interruption_test(
    world: World, fork: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(ConversionService, "_point", lambda _, name, operation: seen.append(name))
    fork()
    assert seen == ["before:create", *UNFINISHED, *COMPLETE]


def test_the_leak_search_finds_every_place_that_can_hold_the_conversation(
    world: World, fork: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "before:file:0:action")
    [pending] = world.private()
    assert world.leaks() == sorted([world.copy(), pending])
    wal = world.state.with_name("state_5.sqlite-wal")
    with closing(sqlite3.connect(world.state)) as reader:
        assert reader.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        reader.execute("SELECT count(*) FROM threads").fetchone()
        child = Path(fork()["native_path"])
        assert world.leaks() == sorted([child, wal])
        assert world.leaks((b"SOURCE_ONLY",)) == []
        reader.execute("UPDATE threads SET preview='SOURCE_ONLY control'")
        reader.commit()
        assert world.leaks((b"SOURCE_ONLY",)) == [wal]
    assert sorted(path.name for path in (world.journal / OPERATION).iterdir()) == [
        "journal.json",
        "receipt.json",
    ]


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("label", ["before:create", *UNFINISHED, *COMPLETE])
def test_a_retry_finishes_an_interrupted_fork(
    world: World,
    fork: Call,
    refuse: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    error: type[BaseException],
) -> None:
    if error is OSError:
        with monkeypatch.context() as patch:
            _crash_at(patch, label, error)
            refuse("publication_failed")
    else:
        _interrupt(world, monkeypatch, label)
    names, children, threads = world.seen()
    assert (len(names), len(children), len(threads)) == (
        label not in ("before:create", *NOTHING),
        label in [*FILE, *REGISTERED, *COMPLETE],
        label in [*REGISTERED, *COMPLETE],
    )
    begun = label != "before:create"
    target = world.target() if begun else None
    result = fork()
    assert result["status"] == ("already_created" if begun else "created")
    assert target in (None, result["session_id"])
    assert children in ([], [Path(result["native_path"])])
    world.assert_one_fork(result["session_id"])


@pytest.mark.parametrize("label", UNFINISHED)
def test_discard_deletes_the_copy_and_leaves_what_is_visible(
    world: World,
    refuse: Callable[..., str],
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> None:
    _interrupt(world, monkeypatch, label)
    assert world.copy() in world.leaks()
    unproven = [str(path) for path in world.private()] if label == "before:prepare:0:owner" else []
    before = world.seen()
    children = before[1]
    result = discard()
    assert result == {
        "status": "discarded",
        "operation_id": OPERATION,
        "session_id": world.target() if children else None,
        "native_path": str(children[0]) if children else None,
        "unverified_files": unproven,
    }
    assert world.seen() == before
    assert world.leaks() == sorted([*children, *([world.state] if before[2] else [])])
    assert discard() == {**result, "status": "already_discarded"}
    refuse("operation_discarded")
    assert world.seen() == before


def test_discard_names_a_listed_fork_whose_file_was_moved(
    world: World, discard: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "after:database:action")
    [child] = world.children()
    child.rename(world.root / "moved")
    result = discard()
    assert (result["session_id"], result["native_path"]) == (world.target(), str(child))
    assert len(world.threads()) == 1


@pytest.mark.parametrize("label", COMPLETE)
def test_discard_of_a_published_fork_only_deletes_its_copy(
    world: World, fork: Call, discard: Call, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    _interrupt(world, monkeypatch, label)
    assert (world.copy() in world.leaks()) == (label != "after:cleanup")
    assert discard()["status"] == "already_created"
    session = fork()["session_id"]
    world.assert_one_fork(session)


def _staged(world: World) -> NativeStage:
    store = OperationStore(world.journal)
    return store.artifacts(store.load(OPERATION)).stage.native()


def _index_like_codex(world: World, model: str | None = None) -> None:
    """Insert the row Codex builds from a rollout it finds unregistered."""
    payload = json.loads(_staged(world).database_payload or b"")
    row = {**payload, "model": model, "title": "SYNTHETIC_FIRST_QUESTION", "name": None}
    columns = ",".join(row)
    marks = ",".join("?" for _ in row)
    world.database(f"INSERT INTO threads ({columns}) VALUES ({marks})", *row.values())


@pytest.mark.parametrize("label", FILE)
def test_a_retry_completes_the_row_codex_made_of_a_half_published_fork(
    world: World, fork: Call, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    _interrupt(world, monkeypatch, label)
    _index_like_codex(world)
    target = world.target()
    assert fork()["session_id"] == target
    world.assert_one_fork(target)


@pytest.mark.parametrize("label", FILE)
def test_discard_names_a_half_published_fork_that_codex_lists(
    world: World,
    refuse: Callable[..., str],
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> None:
    _interrupt(world, monkeypatch, label)
    _index_like_codex(world)
    before = world.seen()
    result = discard()
    assert (result["session_id"], result["native_path"]) == (world.target(), str(before[1][0]))
    assert world.seen() == before
    assert world.leaks() == sorted([before[1][0], world.state])
    refuse("operation_discarded")


def test_a_row_codex_adds_during_registration_is_completed(
    world: World, fork: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    register = CodexAdapter.register_stage

    def racing(adapter: CodexAdapter, stage: Any, *, recover: bool = False) -> bool:
        _index_like_codex(world)
        return register(adapter, stage, recover=recover)

    monkeypatch.setattr(CodexAdapter, "register_stage", racing)
    world.assert_one_fork(fork()["session_id"])


def test_a_row_with_another_model_is_never_taken_over(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "after:file:0:action")
    _index_like_codex(world, "someone-elses-model")
    before = world.database("SELECT * FROM threads")
    refuse("operation_conflict")
    assert world.database("SELECT * FROM threads") == before


UNCLAIMABLE: dict[str, Callable[[World, Path], object]] = {
    "continued": lambda _, child: child.write_bytes(child.read_bytes() + b"{}\n"),
    "model": lambda world, _: world.database("UPDATE threads SET model='switched'"),
    "path": lambda world, child: world.database(
        "UPDATE threads SET rollout_path=?", str(child.with_name("other.jsonl"))
    ),
    "provider": lambda world, _: world.database("UPDATE threads SET model_provider='other'"),
    "archived": lambda world, _: world.database("UPDATE threads SET archived=1"),
    "folder": lambda world, _: world.database("UPDATE threads SET cwd=?", str(world.root)),
    "source": lambda world, _: world.database("UPDATE threads SET source='mcp'"),
    "creation": lambda world, _: world.database("UPDATE threads SET created_at=created_at+1"),
}


@pytest.mark.parametrize("difference", UNCLAIMABLE)
def test_a_used_half_published_fork_is_left_alone(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch, difference: str
) -> None:
    _interrupt(world, monkeypatch, "after:file:0:action")
    _index_like_codex(world)
    [child] = world.children()
    UNCLAIMABLE[difference](world, child)
    before = (world.seen(), child.read_bytes())
    refuse("operation_conflict")
    assert (world.seen(), child.read_bytes()) == before


@pytest.mark.parametrize("difference", [*UNCLAIMABLE, "own model"])
def test_the_claim_itself_takes_only_an_untouched_row_of_the_untouched_file(
    world: World, monkeypatch: pytest.MonkeyPatch, difference: str
) -> None:
    _interrupt(world, monkeypatch, "after:file:0:action")
    _index_like_codex(world)
    [child] = world.children()
    writer = _writer(world)
    stage = _staged(world)
    if difference == "own model":
        world.database("UPDATE threads SET model=?", MODEL)
    else:
        UNCLAIMABLE[difference](world, child)
    before = world.database("SELECT * FROM threads")
    assert not writer._claim(stage)
    assert world.database("SELECT * FROM threads") == before


CHANGES: dict[str, Callable[[World, Path], object]] = {
    **{
        name: UNCLAIMABLE[name]
        for name in ("continued", "model", "provider", "path", "archived", "folder")
    },
    "file missing": lambda world, child: child.rename(world.root / "moved"),
    "row missing": lambda world, _: world.database("DELETE FROM threads"),
    "model removed": lambda world, _: world.database("UPDATE threads SET model=NULL"),
}


@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_fork_conflicts_and_is_left_alone(
    world: World, fork: Call, refuse: Callable[..., str], change: str
) -> None:
    CHANGES[change](world, Path(fork()["native_path"]))
    before = world.seen()
    refuse("operation_conflict")
    assert world.seen() == before


@pytest.mark.parametrize("label", ["after:database:done", "before:registry:action"])
def test_a_deleted_row_of_an_unfinished_fork_is_not_made_again(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    _interrupt(world, monkeypatch, label)
    world.database("DELETE FROM threads")
    refuse("operation_conflict")
    assert world.threads() == []


def test_a_replaced_file_is_not_registered(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "after:database:intent")
    [child] = world.children()
    data = child.read_bytes()
    child.rename(world.root / "moved")
    child.write_bytes(data)
    refuse("operation_conflict")
    assert world.threads() == []


def test_a_file_replaced_after_the_checks_is_not_registered(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "after:database:intent")
    [child] = world.children()
    register = ConversionService._database

    def replaced(service: ConversionService, *args: Any, **kwargs: Any) -> Any:
        data = child.read_bytes()
        child.rename(world.root / "moved")
        child.write_bytes(data)
        return register(service, *args, **kwargs)

    monkeypatch.setattr(ConversionService, "_database", replaced)
    refuse("publication_failed")
    assert world.threads() == []


def _writer(world: World) -> codex_checkpoint.CheckpointWriter:
    installed = codex_checkpoint.INSTALLATION.installation(str(world.executable))
    assert installed is not None
    request = world.request()
    projection = codex_checkpoint._project(
        request, world.source.read_bytes(), Identity("codex", SOURCE_ID)
    )
    return codex_checkpoint.CheckpointWriter(
        installed, load_verified(world.verified), request, projection
    )


ROWS: dict[str, tuple[str, str]] = {
    "ours": ("UPDATE threads SET model=model", "owned"),
    "no row": ("DELETE FROM threads", "absent"),
    "row by Codex": ("UPDATE threads SET model=NULL", "absent"),
    "other model": ("UPDATE threads SET model='switched'", "conflict"),
    "other provider": ("UPDATE threads SET model_provider='other'", "conflict"),
    "other provider, no model": (
        "UPDATE threads SET model=NULL, model_provider='other'",
        "conflict",
    ),
}


@pytest.mark.parametrize("name", ROWS)
def test_the_row_of_a_fork_is_told_apart(
    world: World, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    change, status = ROWS[name]
    _interrupt(world, monkeypatch, "before:registry:action")
    world.database(change)
    assert _writer(world).registration_status(_staged(world)) == status


def test_a_row_codex_made_is_no_proof_without_the_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "before:registry:action")
    world.database("UPDATE threads SET model=NULL")
    [child] = world.children()
    child.rename(world.root / "moved")
    assert _writer(world).registration_status(_staged(world)) == "conflict"


def test_a_database_with_another_schema_is_not_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "before:registry:action")
    store, writer = OperationStore(world.journal), _writer(world)
    receipt = store.receipt(store.load(OPERATION))
    assert writer.is_published(receipt)
    world.database("CREATE TABLE unexpected (id TEXT)")
    with pytest.raises(PreservationError):
        writer.is_published(receipt)


def test_a_row_deleted_between_two_looks_at_it_counts_as_absent(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "before:registry:action")
    status = CodexAdapter.registration_status

    def deleting(adapter: CodexAdapter, stage: NativeStage) -> str:
        result = status(adapter, stage)
        world.database("DELETE FROM threads")
        return result

    monkeypatch.setattr(CodexAdapter, "registration_status", deleting)
    assert _writer(world).registration_status(_staged(world)) == "absent"
    refuse("operation_conflict")
    assert world.threads() == []


def test_the_private_copy_goes_even_if_the_last_check_fails(
    world: World, fork: Call, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_: object) -> bool:
        raise PreservationError("Codex registration check failed")

    with monkeypatch.context() as patch:
        patch.setattr(codex_checkpoint.CheckpointWriter, "is_published", failing)
        refuse("publication_failed")
        assert not world.copy().exists()
    assert fork()["status"] == "already_created"
    world.assert_one_fork(world.target())


def test_the_private_copy_goes_even_if_the_registry_cannot_be_read(
    world: World, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupt(world, monkeypatch, "before:cleanup")
    assert world.copy().exists()
    [registry] = world.destination.rglob("registry.json")
    registry.write_text("{")
    refuse("publication_failed")
    assert not world.copy().exists()


@pytest.mark.parametrize(("registration", "passes"), [(None, True), (object(), False)])
def test_a_registration_that_cannot_be_checked_does_not_pass(
    world: World, fork: Call, registration: object, passes: bool
) -> None:
    fork()
    store = OperationStore(world.journal)
    operation = store.load(OPERATION)
    adapters = SimpleNamespace(get=lambda _: SimpleNamespace(registration=registration))
    service = cast(PrivateConversionService, SimpleNamespace(adapters=adapters))
    receipt = store.receipt(operation)
    assert PrivateConversionService._is_registered(service, operation, receipt) == passes


def test_a_locked_index_can_be_retried(
    world: World, fork: Call, refuse: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(*_: object) -> bool:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(CodexAdapter, "append_name", locked)
        refuse("publication_failed")
    assert fork()["status"] == "already_created"


def test_concurrent_retries_publish_one_child(world: World) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(codex_checkpoint.fork_checkpoint, [world.request()] * 4))
    assert sorted(result.status for result in results) == ["already_created"] * 3 + ["created"]
    [session_id] = {result.session_id for result in results}
    world.assert_one_fork(session_id)


@pytest.mark.parametrize("label", ["before:prepare:0:done", "after:file:0:action"])
def test_concurrent_retries_finish_one_interrupted_fork(
    world: World, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    _interrupt(world, monkeypatch, label)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(codex_checkpoint.fork_checkpoint, [world.request()] * 4))
    assert {(result.status, result.session_id) for result in results} == {
        ("already_created", world.target())
    }
    world.assert_one_fork(world.target())


def _fork_the_former_way(world: World) -> None:
    """Write the non-private journal an earlier rl version left on disk."""
    request = world.request()
    identity = Identity(codex_checkpoint.AGENT, request.source_id)
    projection = codex_checkpoint._project(request, world.source.read_bytes(), identity)
    home = request.destination_home
    cwd = request.destination_cwd
    state = home / ".ringleader-checkpoints"
    roots = NativeRoots(home, home, cwd, state / "config", state / "cache")
    adapters = AdapterRegistry()
    adapters.register(codex_checkpoint._adapter(request, projection))
    source_roots = NativeRoots(
        request.source_home, request.source_home, cwd, request.source_home, request.source_home
    )
    conversion = ConversionRequest(
        SourceRequest(identity, source_roots, str(world.source)),
        codex_checkpoint.AGENT,
        roots,
        fork=True,
    )
    service = ConversionService(
        adapters,
        codex_checkpoint.ProbeRunner(),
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


FORMER = {
    **dict.fromkeys(
        NOTHING[: NOTHING.index("after:index:intent")], "before it published session {session}"
    ),
    **dict.fromkeys(
        [*NOTHING[NOTHING.index("after:index:intent") :], *LISTED, *FILE, *REGISTERED],
        "session {session} may already",
    ),
    "after:complete": "it published session {session}",
}


@pytest.mark.parametrize("label", FORMER)
def test_an_operation_of_the_former_writer_is_refused_with_its_stand(
    world: World,
    refuse: Callable[..., str],
    discard: Call,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> None:
    with monkeypatch.context() as patch:
        _crash_at(patch, label, KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            _fork_the_former_way(world)
    before = (world.seen(), {path: path.read_bytes() for path in world.leaks()})
    stand = FORMER[label].format(session=world.target())
    message = refuse("operation_conflict")
    assert (stand in message, "new operation ID" in message) == (True, True)
    assert str(world.copy().parent) in message
    error = discard(exit_code=1)["error"]
    assert (error["code"], stand in error["message"]) == ("operation_conflict", True)
    assert (world.seen(), {path: path.read_bytes() for path in world.leaks()}) == before


def test_verification_record_keeps_the_executable_identity(world: World) -> None:
    [record] = load_verified(world.verified)
    assert record.installation == digest(world.executable.read_bytes())


@pytest.mark.parametrize(
    "broken",
    [
        None,
        VerificationFailed("synthetic"),
        ValueError("synthetic"),
        LookupError("synthetic"),
        OSError("synthetic"),
        sqlite3.OperationalError("synthetic"),
        subprocess.TimeoutExpired("synthetic", 1),
    ],
)
def test_a_failed_checkpoint_check_withholds_only_the_checkpoint_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: Exception | None
) -> None:
    executable = tmp_path / "codex"
    executable.write_bytes(b"synthetic codex executable")
    executable.chmod(0o700)
    verified = tmp_path / "verified.json"
    for name in (
        "candidate",
        "verify_multi_agent_version",
        "verify_native_sources",
        "verify_distinct_mcp_streams",
        "verify_paginated_source",
        "verify_encrypted_compaction",
        "verify_cold_reads",
        "verify_resumes",
        "originals",
    ):
        monkeypatch.setattr(verify_codex, name, lambda *_: None)
    monkeypatch.setattr(verify_codex, "probe", lambda *_: ("0.179.0", "schema"))
    monkeypatch.setattr(verify_codex, "probe_fresh", lambda *_: ("v2", {}))

    def checkpoint(*_: object) -> None:
        if broken is not None:
            raise broken

    monkeypatch.setattr(verify_codex, "verify_checkpoint_fork", checkpoint)
    adapters = SimpleNamespace(
        verifier=lambda _: SimpleNamespace(executable=str(executable), harness=verify_codex.run)
    )
    lines: list[str] = []
    record = verify_and_record(cast(AdapterRegistry, adapters), "codex", verified, lines.append)
    assert load_verified(verified) == (record,)
    assert record.schema_identity == "schema"
    warnings = [line for line in lines if line.startswith("!")]
    if broken is not None:
        assert record.installation is None
        assert warnings == [f"! codex: {record.warning}"]
        assert "synthetic" in warnings[0]
    else:
        assert record.installation == digest(executable.read_bytes())
        assert warnings == []


def test_the_fork_check_depends_on_its_own_files() -> None:
    names = ["codex_history.py", "codex_checkpoint.py", "service.py", "verify/codex_fork.py"]
    assert set(names) < set(_input_names(names, "codex"))
    assert _input_names(names, "pi") == _input_names(["service.py"], "pi")
