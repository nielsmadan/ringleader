from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ringleader.cli import main
from ringleader.portability import codex_checkpoint
from ringleader.portability.capabilities import (
    AdapterRegistry,
    NativeStage,
    RunRequest,
    RunResult,
)
from ringleader.portability.checkpoint import CheckpointRequest
from ringleader.portability.codex import CodexAdapter
from ringleader.portability.codex_state import inspect_database
from ringleader.portability.native import jsonl, records
from ringleader.portability.operations import Operation, OperationStore, digest
from ringleader.portability.service import ConversionService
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

FIXTURE = Path(__file__).parent.parent / "fixtures" / "codex-0.179.0-checkpoint.jsonl"
SOURCE_ID = "01a2a419-2ade-7381-813c-bf0582762373"
TURN_ID = "01a2a419-2ae6-72e0-aca0-4400eae6af85"
OPERATION = "00000000000000000000000000000002"
ISO = "2026-12-23T18:10:42.555Z"
PROVIDER = "destination-fixture"
MODEL = "next-model"
OMITTED = [
    "base_instructions",
    "harness_context",
    "thread_settings",
    "token_usage",
    "turn_context",
    "world_state",
]


def _rows() -> list[dict[str, Any]]:
    return records(FIXTURE.read_bytes())


def _ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**row, "ordinal": ordinal} for ordinal, row in enumerate(rows)]


def _find(rows: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    return next(row for row in rows if row["payload"].get("type") == kind)


def _spoken(rows: list[dict[str, Any]], role: str) -> dict[str, Any]:
    return next(
        row
        for row in rows
        if row["payload"].get("role") == role
        and row["payload"]["content"][0]["text"].startswith("SYNTHETIC")
    )


def _item(rows: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    return next(
        row["payload"] for row in rows if row["payload"].get("item", {}).get("type") == kind
    )


def _second_turn(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turn = "01a2a419-9999-7000-8000-000000000002"
    start = next(i for i, row in enumerate(rows) if row["payload"].get("type") == "task_started")
    text = (
        jsonl(rows[start:])
        .decode()
        .replace(TURN_ID, turn)
        .replace("QUESTION A", "QUESTION B\\né 雪")
        .replace("ANSWER 1", "ANSWER 2")
    )
    return _ordered([*rows, *records(text.encode())])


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

    def seal(self, data: bytes | list[dict[str, Any]]) -> None:
        self.source.unlink(missing_ok=True)
        self.source.write_bytes(data if isinstance(data, bytes) else jsonl(data))
        self.source.chmod(0o400)

    def fields(self, **overrides: str) -> dict[str, str]:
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

    def args(self, **overrides: str) -> list[str]:
        return [
            "session",
            "fork-checkpoint",
            *[
                item
                for key, value in self.fields(**overrides).items()
                for item in (f"--{key.replace('_', '-')}", value)
            ],
        ]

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
                    "installation": codex_checkpoint.executable_identity(str(self.executable)),
                    **changes,
                }
            ),
        )

    def child_paths(self) -> list[Path]:
        return sorted((self.destination / "sessions").rglob("*.jsonl"))

    def database(self, sql: str, *values: Any) -> list[tuple[Any, ...]]:
        path = self.destination / "state_5.sqlite"
        with closing(sqlite3.connect(path)) as connection, connection:
            return connection.execute(sql, values).fetchall()

    def threads(self) -> list[tuple[Any, ...]]:
        return self.database("SELECT id,model,model_provider,cwd FROM threads")

    def index_names(self) -> list[str]:
        path = self.destination / "session_index.jsonl"
        return [row["id"] for row in records(path.read_bytes())] if path.exists() else []

    def untouched(self) -> None:
        assert self.child_paths() == []
        assert self.threads() == []
        assert self.index_names() == []


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    root = tmp_path.resolve()
    source_home, cwd = root / "checkpoint", root / "cwd"
    source_home.mkdir()
    cwd.mkdir()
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
    monkeypatch.setattr(codex_checkpoint.shutil, "which", lambda _: str(executable))

    def probe(_: codex_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        assert request.argv == (str(executable), "--version")
        return RunResult(0, b"codex-cli 0.179.0\n", b"")

    monkeypatch.setattr(codex_checkpoint.ProbeRunner, "run", probe)
    return world


def _call(
    args: list[str], capsys: pytest.CaptureFixture[str], exit_code: int = 0
) -> dict[str, Any]:
    assert main(args) == exit_code
    capture = capsys.readouterr()
    assert capture.err == ""
    result: dict[str, Any] = json.loads(capture.out)
    assert result["version"] == 1
    return result


def _refuse(world: World, capsys: pytest.CaptureFixture[str], code: str, **flags: str) -> str:
    result = _call(world.args(**flags), capsys, exit_code=1)
    assert (result["status"], result["error"]["code"]) == ("refused", code), result["error"]
    return str(result["error"]["message"])


def _messages(child: Path) -> list[tuple[str, str]]:
    return [
        (row["payload"]["role"], row["payload"]["content"][0]["text"])
        for row in records(child.read_bytes())
        if row["type"] == "response_item"
    ]


def test_fork_and_retry_project_authored_turn_without_setup(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    source_bytes, source_stat = world.source.read_bytes(), world.source.stat()
    result = _call(world.args(), capsys)
    assert result == {
        "version": 1,
        "status": "created",
        "operation_id": OPERATION,
        "harness": "codex",
        "session_id": result["session_id"],
        "destination_home": str(world.destination),
        "cwd": str(world.cwd),
        "native_path": result["native_path"],
        "destination_provider": PROVIDER,
        "destination_model": MODEL,
        "omitted_setup": OMITTED,
    }
    assert result["session_id"] != SOURCE_ID
    [child] = world.child_paths()
    assert Path(result["native_path"]) == child
    meta = records(child.read_bytes())[0]["payload"]
    assert (meta["id"], meta["cwd"], meta["model_provider"], meta["base_instructions"]) == (
        result["session_id"],
        str(world.cwd),
        PROVIDER,
        None,
    )
    assert _messages(child) == [
        ("user", "SYNTHETIC QUESTION A"),
        ("assistant", "SYNTHETIC ANSWER 1"),
    ]
    assert world.threads() == [(result["session_id"], MODEL, PROVIDER, str(world.cwd))]
    assert world.index_names() == [result["session_id"]]
    assert _call(world.args(), capsys) == {**result, "status": "already_created"}
    assert world.child_paths() == [child]
    assert len(world.threads()) == 1
    assert world.source.read_bytes() == source_bytes
    assert world.source.stat().st_mtime_ns == source_stat.st_mtime_ns
    assert b"SOURCE_ONLY" not in child.read_bytes()
    assert "SOURCE_ONLY" not in (world.journal / OPERATION / "artifacts.json").read_text()


def test_every_completed_turn_of_the_prefix_is_carried(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _second_turn(_rows())
    between = dict(_find(rows, "thread_settings_applied"))
    end = next(i for i, row in enumerate(rows) if row["payload"].get("type") == "task_complete")
    world.seal(_ordered([*rows[: end + 1], between, *rows[end + 1 :]]))
    result = _call(world.args(), capsys)
    assert _messages(Path(result["native_path"])) == [
        ("user", "SYNTHETIC QUESTION A"),
        ("assistant", "SYNTHETIC ANSWER 1"),
        ("user", "SYNTHETIC QUESTION B\né 雪"),
        ("assistant", "SYNTHETIC ANSWER 2"),
    ]


def test_changed_inputs_conflict_and_leave_one_child(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    created = _call(world.args(), capsys)
    other = initialized(world.root / "other").store
    _refuse(world, capsys, "operation_conflict", destination_home=str(other))
    assert not (other / "sessions").exists()
    _refuse(world, capsys, "operation_conflict", destination_cwd=str(world.root))
    _refuse(world, capsys, "operation_conflict", destination_provider="alternate")
    _refuse(world, capsys, "operation_conflict", destination_model="other-model")
    world.seal(_second_turn(_rows()))
    _refuse(world, capsys, "operation_conflict")
    assert world.child_paths() == [Path(created["native_path"])]
    assert len(world.threads()) == 1


Change = Callable[[list[dict[str, Any]]], object]


def _append(payload: dict[str, Any], kind: str = "event_msg") -> Change:
    def change(rows: list[dict[str, Any]]) -> None:
        rows.append({"timestamp": ISO, "type": kind, "payload": payload})

    return change


def _inside(payload: dict[str, Any], kind: str = "response_item") -> Change:
    def change(rows: list[dict[str, Any]]) -> None:
        rows.insert(-1, {"timestamp": ISO, "type": kind, "payload": payload})

    return change


def _without(kind: str) -> Change:
    return lambda rows: rows.remove(_find(rows, kind))


def _meta(**values: Any) -> Change:
    return lambda rows: rows[0]["payload"].update(values)


def _content(rows: list[dict[str, Any]], role: str) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = _spoken(rows, role)["payload"]["content"]
    return content


def _last_message(value: Any) -> Change:
    return lambda rows: rows[-1]["payload"].update(last_agent_message=value)


UNSUPPORTED: dict[str, Change] = {
    "failed-turn": lambda rows: rows[-1]["payload"].update(error={"message": "SYNTHETIC"}),
    "aborted-turn": _inside({"type": "turn_aborted", "turn_id": TURN_ID}, "event_msg"),
    "unfinished-turn": _without("task_complete"),
    "trailing-partial-turn": _append({"type": "task_started", "turn_id": "next"}),
    "trailing-settings": _append({"type": "thread_settings_applied"}),
    "reasoning": _inside({"type": "reasoning", "summary": [], "encrypted_content": "x"}),
    "tool-call": _inside({"type": "function_call", "call_id": "c", "name": "n", "arguments": "{}"}),
    "compaction": _inside({"message": "", "replacement_history": []}, "compacted"),
    "unknown-row": _inside({}, "mystery"),
    "unknown-event": _inside({"type": "mystery"}, "event_msg"),
    "image": lambda rows: _content(rows, "user").append(
        {"type": "input_image", "image_url": "data:image/png;base64,AA=="}
    ),
    "two-inputs": lambda rows: rows.insert(-1, dict(_spoken(rows, "user"))),
    "two-answers": lambda rows: rows.insert(-1, dict(_spoken(rows, "assistant"))),
    "no-answer": lambda rows: rows.remove(_spoken(rows, "assistant")),
    "item-disagrees": lambda rows: _item(rows, "UserMessage")["item"]["content"][0].update(
        text="something else"
    ),
    "mentions": lambda rows: _item(rows, "UserMessage")["item"]["content"][0].update(
        text_elements=[{"start": 0}]
    ),
    "completion-disagrees": _last_message("something else"),
    "commentary": lambda rows: _spoken(rows, "assistant")["payload"].update(phase="commentary"),
    "unknown-context": lambda rows: rows[4]["payload"][
        "internal_chat_message_metadata_passthrough"
    ].update(content_item_kinds=["mystery.instructions"] * 3),
    "unhashable-role": lambda rows: rows[4]["payload"].update(role=["developer"]),
    "unhashable-event": _inside({"type": {}}, "event_msg"),
    "other-turn": lambda rows: _find(rows, "item_completed").update(
        payload={**_find(rows, "item_completed")["payload"], "turn_id": "other"}
    ),
    "forked-history": _meta(history_base={"thread_id": SOURCE_ID}),
    "legacy-history": _meta(history_mode="legacy"),
    "other-version": _meta(cli_version="0.172.0"),
    "subagent": _meta(source={"subagent": "review"}),
    "extra-row-field": lambda rows: rows[-1].update(extra=1),
    "extra-assistant-payload-field": lambda rows: _spoken(rows, "assistant")["payload"].update(
        extra=1
    ),
}


@pytest.mark.parametrize("variant", UNSUPPORTED)
def test_unsupported_history_refuses_without_echoing_or_writing(
    world: World, capsys: pytest.CaptureFixture[str], variant: str
) -> None:
    rows = _rows()
    UNSUPPORTED[variant](rows)
    world.seal(_ordered(rows))
    message = _refuse(world, capsys, "unsupported_history")
    assert message == codex_checkpoint.HARNESS.unsupported_history
    world.untouched()


@pytest.mark.parametrize(
    "damage",
    [
        lambda data: data[:-1],
        lambda data: data + b"\n",
        lambda data: b"".join(data.splitlines(keepends=True)[:-4]),
        lambda data: b"".join(
            line for i, line in enumerate(data.splitlines(keepends=True)) if i != 7
        ),
        lambda data: data.replace(b'"ordinal":3,', b'"ordinal":"3",'),
        lambda data: data + b"not json\n",
    ],
)
def test_incomplete_or_damaged_prefix_refuses(
    world: World, capsys: pytest.CaptureFixture[str], damage: Callable[[bytes], bytes]
) -> None:
    world.seal(damage(FIXTURE.read_bytes()))
    _refuse(world, capsys, "unsupported_history")
    world.untouched()


def test_identity_source_and_path_refusals(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _refuse(
        world, capsys, "source_identity_mismatch", source_id="6e4ad1f3-37c3-4f4a-af73-aa7f8e98f891"
    )
    _refuse(world, capsys, "source_changed", source_sha256="0" * 64)
    _refuse(world, capsys, "unsupported_harness", source_agent="droid")
    _refuse(world, capsys, "invalid_request", destination_model="two words")
    world.source.chmod(0o600)
    _refuse(world, capsys, "unsafe_source")
    for name in (".codex", "Sessions", "archived_sessions"):
        store = world.root / name
        store.mkdir()
        (store / world.source.name).write_bytes(world.source.read_bytes())
        _refuse(world, capsys, "unsafe_path", source_home=str(store))
    world.untouched()


@pytest.mark.parametrize(
    "entry", ["sessions", "session_index.jsonl", "state_5.sqlite-wal", "state_5.sqlite-shm"]
)
def test_linked_destination_entries_are_not_written_through(
    world: World, capsys: pytest.CaptureFixture[str], entry: str
) -> None:
    outside = world.root / "outside"
    outside.mkdir()
    (world.destination / entry).symlink_to(outside / "target")
    _refuse(world, capsys, "unsafe_path")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    "proof", ["version", "other-binary", "no-record", "no-installation", "stale-harness"]
)
def test_writer_requires_verified_executable_version_and_harness(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], proof: str
) -> None:
    if proof == "version":
        monkeypatch.setattr(
            codex_checkpoint.ProbeRunner,
            "run",
            lambda *_: RunResult(0, b"codex-cli 0.180.0\n", b""),
        )
    elif proof == "other-binary":
        world.executable.write_bytes(b"another build")
    elif proof == "no-record":
        world.verified.unlink()
    elif proof == "no-installation":
        world.record(installation=None)
    else:
        world.record(inputs="stale")
    _refuse(world, capsys, "unsupported_writer")
    world.untouched()


def test_executable_changing_during_verification_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def probe(*_: object) -> RunResult:
        world.executable.write_bytes(b"upgraded")
        return RunResult(0, b"codex-cli 0.179.0\n", b"")

    monkeypatch.setattr(codex_checkpoint.ProbeRunner, "run", probe)
    _refuse(world, capsys, "writer_changed")
    world.untouched()


@pytest.mark.parametrize("state", ["uninitialized", "other-schema", "backfilling", "sqlite-home"])
def test_destination_must_be_initialized_and_compatible(
    world: World, capsys: pytest.CaptureFixture[str], state: str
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
    _refuse(world, capsys, "unsupported_destination", destination_home=str(home))
    assert not (home / "sessions").exists()
    assert not (home / "session_index.jsonl").exists()


BOUNDARIES = [
    "after:create",
    "before:index:action",
    "after:index:action",
    "before:prepare:0:action",
    "after:prepare:0:action",
    "before:file:0:action",
    "after:file:0:action",
    "after:database:intent",
    "before:database:action",
    "after:database:action",
    "before:registry:action",
    "after:registry:action",
    "before:complete",
]


def _interrupt(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    boundary: str,
) -> None:
    def fail(_: ConversionService, name: str, operation: Operation) -> None:
        if name == boundary:
            raise OSError("interrupted at durable boundary")

    with monkeypatch.context() as patch:
        patch.setattr(ConversionService, "_point", fail)
        _refuse(world, capsys, "publication_failed")


def _assert_one_complete_child(world: World, session_id: str) -> None:
    [child] = world.child_paths()
    assert world.threads() == [(session_id, MODEL, PROVIDER, str(world.cwd))]
    assert world.index_names() == [session_id]
    assert OperationStore(world.journal).load(OPERATION).state == "complete"
    assert _messages(child)[-1] == ("assistant", "SYNTHETIC ANSWER 1")


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_retry_converges_after_interruption(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    boundary: str,
) -> None:
    _interrupt(world, monkeypatch, capsys, boundary)
    target = OperationStore(world.journal).load(OPERATION).target.native_id
    result = _call(world.args(), capsys)
    assert (result["status"], result["session_id"]) == ("already_created", target)
    _assert_one_complete_child(world, target)


def _index_like_codex(world: World, model: str | None = None) -> None:
    """Insert the row Codex builds from a rollout it finds unregistered."""
    store = OperationStore(world.journal)
    payload = json.loads(store.artifacts(store.load(OPERATION)).stage.database_payload or "")
    row = {**payload, "model": model, "title": "SYNTHETIC QUESTION A", "name": None}
    columns = ",".join(row)
    marks = ",".join("?" for _ in row)
    world.database(f"INSERT INTO threads ({columns}) VALUES ({marks})", *row.values())


@pytest.mark.parametrize(
    "boundary", ["after:file:0:action", "after:database:intent", "before:database:action"]
)
def test_retry_claims_the_row_codex_built_from_an_unregistered_child(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    boundary: str,
) -> None:
    _interrupt(world, monkeypatch, capsys, boundary)
    _index_like_codex(world)
    target = OperationStore(world.journal).load(OPERATION).target.native_id
    assert _call(world.args(), capsys)["session_id"] == target
    _assert_one_complete_child(world, target)


def test_row_built_between_the_claim_and_insert_is_claimed(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    register = CodexAdapter.register_stage

    def racing(adapter: CodexAdapter, stage: Any, *, recover: bool = False) -> bool:
        _index_like_codex(world)
        return register(adapter, stage, recover=recover)

    monkeypatch.setattr(CodexAdapter, "register_stage", racing)
    result = _call(world.args(), capsys)
    _assert_one_complete_child(world, result["session_id"])


def test_row_with_another_model_is_never_taken_over(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _interrupt(world, monkeypatch, capsys, "after:file:0:action")
    _index_like_codex(world, model="someone-elses-model")
    _refuse(world, capsys, "publication_failed")
    assert [row[1] for row in world.threads()] == ["someone-elses-model"]


@pytest.mark.parametrize(
    "mutation", ["appended", "missing", "model", "row-deleted", "row-unclaimed-after-append"]
)
def test_retry_after_the_child_changed_conflicts_without_recreating(
    world: World, capsys: pytest.CaptureFixture[str], mutation: str
) -> None:
    child = Path(_call(world.args(), capsys)["native_path"])
    if mutation in ("appended", "row-unclaimed-after-append"):
        child.write_bytes(child.read_bytes() + b"{}\n")
    if mutation == "missing":
        child.rename(child.with_suffix(".removed"))
    elif mutation == "model":
        world.database("UPDATE threads SET model='switched'")
    elif mutation == "row-deleted":
        world.database("DELETE FROM threads")
    elif mutation == "row-unclaimed-after-append":
        world.database("UPDATE threads SET model=NULL")
    before = (world.child_paths(), world.threads())
    _refuse(world, capsys, "operation_conflict")
    assert (world.child_paths(), world.threads()) == before


def test_a_row_deleted_after_registration_is_not_recreated(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _interrupt(world, monkeypatch, capsys, "before:registry:action")
    world.database("DELETE FROM threads")
    _refuse(world, capsys, "publication_failed")
    assert world.threads() == []


def test_row_deleted_between_the_status_reads_refuses_in_json(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _interrupt(world, monkeypatch, capsys, "before:registry:action")
    status = CodexAdapter.registration_status

    def deleting(adapter: CodexAdapter, stage: NativeStage) -> str:
        result = status(adapter, stage)
        world.database("DELETE FROM threads")
        return result

    monkeypatch.setattr(CodexAdapter, "registration_status", deleting)
    assert "absent target" in _refuse(world, capsys, "publication_failed")
    assert world.threads() == []


UNCLAIMABLE: dict[str, Callable[[World, Path], object]] = {
    "file-bytes": lambda _, child: child.write_bytes(child.read_bytes() + b"{}\n"),
    "model-set": lambda world, _: world.database("UPDATE threads SET model=?", MODEL),
    "other-path": lambda world, child: world.database(
        "UPDATE threads SET rollout_path=?", str(child.with_name("other.jsonl"))
    ),
    "archived": lambda world, _: world.database("UPDATE threads SET archived=1"),
    "other-cwd": lambda world, _: world.database("UPDATE threads SET cwd=?", str(world.root)),
    "other-source": lambda world, _: world.database("UPDATE threads SET source='mcp'"),
    "other-creation": lambda world, _: world.database("UPDATE threads SET created_at=created_at+1"),
    "no-row": lambda world, _: world.database("DELETE FROM threads"),
}


@pytest.mark.parametrize("difference", UNCLAIMABLE)
def test_only_an_untouched_row_for_the_untouched_child_is_unclaimed(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    difference: str,
) -> None:
    _interrupt(world, monkeypatch, capsys, "after:file:0:action")
    _index_like_codex(world)
    [child] = world.child_paths()
    [record] = load_verified(world.verified)
    writer = codex_checkpoint.CheckpointWriter(str(world.executable), record, _request(world))
    stage = _staged(world)
    with closing(writer._connect(stage, "ro")) as connection:
        assert writer._unclaimed(stage, connection)
        UNCLAIMABLE[difference](world, child)
        assert not writer._unclaimed(stage, connection)


def test_database_recovery_does_not_register_a_child_it_no_longer_owns(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _interrupt(world, monkeypatch, capsys, "after:database:intent")
    [child] = world.child_paths()
    database = ConversionService._database

    def replaced(service: ConversionService, *args: Any, **kwargs: Any) -> Operation:
        # same bytes in a new inode, after the earlier file checks have passed
        data = child.read_bytes()
        child.rename(child.with_suffix(".moved"))
        child.write_bytes(data)
        return database(service, *args, **kwargs)

    monkeypatch.setattr(ConversionService, "_database", replaced)
    assert "absent target" in _refuse(world, capsys, "publication_failed")
    assert world.threads() == []


def test_locked_destination_database_refuses_in_json(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def locked(*_: object) -> bool:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(CodexAdapter, "append_name", locked)
        _refuse(world, capsys, "publication_failed")
    assert _call(world.args(), capsys)["status"] == "already_created"


def _request(world: World) -> CheckpointRequest:
    fields: dict[str, Any] = world.fields()
    for name in ("source_home", "destination_home", "destination_cwd", "verified", "operations"):
        fields[name] = Path(fields[name])
    return CheckpointRequest(**fields)


def _staged(world: World) -> NativeStage:
    store = OperationStore(world.journal)
    return store.artifacts(store.load(OPERATION)).stage.native()


def test_concurrent_retries_publish_one_child(world: World) -> None:
    request = _request(world)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(codex_checkpoint.fork_checkpoint, (request, request)))
    assert {result.status for result in results} == {"created", "already_created"}
    [session_id] = {result.session_id for result in results}
    _assert_one_complete_child(world, session_id)


def test_verification_record_keeps_the_executable_identity(world: World) -> None:
    [record] = load_verified(world.verified)
    assert record.installation == digest(world.executable.read_bytes())


@pytest.mark.parametrize("broken", [False, True])
def test_a_failed_checkpoint_check_withholds_only_the_checkpoint_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    executable = tmp_path / "codex"
    executable.write_bytes(b"synthetic codex executable")
    executable.chmod(0o700)
    verified = tmp_path / "verified.json"
    for name in (
        "candidate",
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

    def checkpoint(*_: object) -> None:
        if broken:
            raise VerificationFailed("self-verification failed: synthetic")

    monkeypatch.setattr(verify_codex, "verify_checkpoint_fork", checkpoint)
    adapters = SimpleNamespace(
        verifier=lambda _: SimpleNamespace(executable=str(executable), harness=verify_codex.run)
    )
    lines: list[str] = []
    record = verify_and_record(cast(AdapterRegistry, adapters), "codex", verified, lines.append)
    assert load_verified(verified) == (record,)
    assert record.schema_identity == "schema"
    warnings = [line for line in lines if line.startswith("!")]
    if broken:
        assert record.installation is None
        assert warnings == [f"! codex: {record.warning}"]
        assert "self-verification failed: synthetic" in warnings[0]
    else:
        assert record.installation == digest(executable.read_bytes())
        assert warnings == []


def test_checkpoint_verification_inputs_stay_with_their_agent() -> None:
    files = ["checkpoint.py", "codex_checkpoint.py", "service.py"]
    assert _input_names(files, "codex")[:3] == ("checkpoint.py", "codex.py", "codex_checkpoint.py")
    assert "codex_checkpoint.py" not in _input_names(files, "pi")
    assert "checkpoint.py" not in _input_names(files, "droid")
