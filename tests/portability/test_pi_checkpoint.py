from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from ringleader.cli import main
from ringleader.portability import checkpoint, operations, pi_checkpoint
from ringleader.portability.capabilities import RunRequest, RunResult
from ringleader.portability.native import jsonl, records
from ringleader.portability.operations import Operation, OperationStore, digest
from ringleader.portability.service import ConversionService
from ringleader.portability.verification import (
    HARNESS_VERSION,
    TIERS,
    VerificationRecord,
    _input_names,
    harness_inputs,
    record_verified,
)

SOURCE_ID = "38ee11a6-757f-4720-8065-89f30228a646"
OPERATION = "00000000000000000000000000000001"
ISO = "2026-12-23T11:44:53.562Z"
MILLIS = 1798026293562
SOURCE_SYSTEM = "Source-only workspace instructions"
DEST_PROVIDER = "destination-fixture"
DEST_MODEL = "next-model"
NATIVE_TYPES = ["session", "message", "message", "session_info", "model_change"]


def _rows() -> list[dict[str, Any]]:
    body = [
        {"type": "model_change", "provider": "fixture", "modelId": "worker"},
        {"type": "thinking_level_change", "thinkingLevel": "off"},
        {
            "type": "message",
            "message": {
                "role": "system",
                "content": "",
                "sections": {"preamble": SOURCE_SYSTEM, "cwd": "<cwd>\n/old\n</cwd>"},
                "timestamp": MILLIS,
            },
        },
        {
            "type": "message",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "TURN_雪"}],
                "timestamp": MILLIS,
            },
        },
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "answer-0"}],
                "api": "openai-completions",
                "model": "worker",
                "provider": "fixture",
                "stopReason": "stop",
                "timestamp": MILLIS + 11,
                "responseId": "source-provider-response",
                "usage": {"totalTokens": 12345, "cost": {"total": 99}},
            },
        },
    ]
    return [
        {"type": "session", "version": 3, "id": SOURCE_ID, "timestamp": ISO, "cwd": "/old"},
        *(
            dict(row, id=f"{i:08x}", parentId=f"{i - 1:08x}" if i else None, timestamp=ISO)
            for i, row in enumerate(body)
        ),
    ]


@dataclass(frozen=True)
class World:
    root: Path
    source: Path
    destination: Path
    cwd: Path
    verified: Path
    journal: Path

    def seal(self, rows: list[dict[str, Any]]) -> None:
        self.source.unlink(missing_ok=True)
        self.source.write_bytes(jsonl(rows))
        self.source.chmod(0o400)

    def args(self, **overrides: str) -> list[str]:
        flags = {
            "source_home": str(self.source.parent),
            "source_file": self.source.name,
            "source_agent": "pi",
            "source_id": SOURCE_ID,
            "source_sha256": digest(self.source.read_bytes()),
            "destination_home": str(self.destination),
            "destination_cwd": str(self.cwd),
            "destination_provider": DEST_PROVIDER,
            "destination_model": DEST_MODEL,
            "operation_id": OPERATION,
            "verified": str(self.verified),
            "operations": str(self.journal),
        }
        flags.update(overrides)
        return [
            "session",
            "fork-checkpoint",
            *[
                item
                for key, value in flags.items()
                for item in (f"--{key.replace('_', '-')}", value)
            ],
        ]

    def child_paths(self) -> list[Path]:
        return sorted((self.destination / "sessions").rglob("*.jsonl"))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    root = tmp_path.resolve()
    source_home, destination, cwd = root / "checkpoint", root / "pi-agent", root / "cwd"
    for path in (source_home, destination, cwd):
        path.mkdir()
    world = World(
        root, source_home / "complete.jsonl", destination, cwd, root / "verified.json", root / "ops"
    )
    world.seal(_rows())
    monkeypatch.setattr(pi_checkpoint.shutil, "which", lambda _: "/installed/pi")
    monkeypatch.setattr(pi_checkpoint, "installation_identity", lambda _: "pi-installation")

    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        assert request.argv == ("/installed/pi", "--version")
        return RunResult(0, b"1.11.0\n", b"")

    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", probe)
    record_verified(
        world.verified,
        VerificationRecord(
            "pi",
            "1.11.0",
            HARNESS_VERSION["pi"],
            TIERS["pi"],
            ISO,
            "pi-installation",
            harness_inputs("pi"),
        ),
    )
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


def _refuse(world: World, capsys: pytest.CaptureFixture[str], code: str, **flags: str) -> None:
    result = _call(world.args(**flags), capsys, exit_code=1)
    assert result["status"] == "refused"
    assert result["error"]["code"] == code


def test_fork_and_retry_project_authored_turn_without_setup(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    source_bytes = world.source.read_bytes()
    source_stat = world.source.stat()
    result = _call(world.args(), capsys)
    assert result == {
        "version": 1,
        "status": "created",
        "operation_id": OPERATION,
        "harness": "pi",
        "session_id": result["session_id"],
        "destination_home": str(world.destination),
        "cwd": str(world.cwd),
        "native_path": result["native_path"],
        "destination_provider": DEST_PROVIDER,
        "destination_model": DEST_MODEL,
        "omitted_setup": ["model_change", "thinking_level_change", "system"],
    }
    assert result["session_id"] != SOURCE_ID
    [child] = world.child_paths()
    assert Path(result["native_path"]) == child
    native = records(child.read_bytes())
    assert (native[0]["id"], native[0]["cwd"]) == (result["session_id"], str(world.cwd))
    assert [row["type"] for row in native] == NATIVE_TYPES
    assert native[0]["ringleaderCheckpoint"] == {"importedUsage": "synthetic-zero"}
    assistant = native[2]["message"]
    assert (assistant["api"], assistant["provider"], assistant["model"]) == (
        "openai-completions",
        "fixture",
        "worker",
    )
    assert assistant["usage"]["totalTokens"] == 0
    assert assistant["usage"]["cost"]["total"] == 0
    assert "responseId" not in assistant
    assert (native[-1]["provider"], native[-1]["modelId"], native[-1]["parentId"]) == (
        DEST_PROVIDER,
        DEST_MODEL,
        native[-2]["id"],
    )
    assert [
        (row["message"]["role"], row["message"]["content"][0]["text"], row["message"]["timestamp"])
        for row in native[1:3]
    ] == [("user", "TURN_雪", MILLIS), ("assistant", "answer-0", MILLIS + 11)]
    assert _call(world.args(), capsys) == {**result, "status": "already_created"}
    assert world.child_paths() == [child]
    assert world.source.read_bytes() == source_bytes
    assert world.source.stat().st_mtime_ns == source_stat.st_mtime_ns
    assert SOURCE_SYSTEM not in (world.journal / OPERATION / "artifacts.json").read_text()


def test_explicit_id_conflicts_across_home_and_changed_valid_source(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    created = _call(world.args(), capsys)
    alternate = world.root / "other-agent"
    alternate.mkdir()
    _refuse(world, capsys, "operation_conflict", destination_home=str(alternate))
    assert list(alternate.iterdir()) == []
    _refuse(world, capsys, "operation_conflict", destination_cwd=str(alternate))
    _refuse(world, capsys, "operation_conflict", destination_provider="alternate")
    _refuse(world, capsys, "operation_conflict", destination_model="other-model")
    rows = _rows()
    rows[-1]["message"]["content"][0]["text"] = "different complete answer"
    world.seal(rows)
    _refuse(world, capsys, "operation_conflict")
    assert world.child_paths() == [Path(created["native_path"])]


def test_retry_recovers_published_file_after_registry_failure(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_registry(_: ConversionService, name: str, operation: Operation) -> None:
        if name == "before:registry:action":
            raise OSError("simulated registry failure")

    with monkeypatch.context() as patch:
        patch.setattr(ConversionService, "_point", fail_registry)
        _refuse(world, capsys, "publication_failed")
    [child] = world.child_paths()
    complete_bytes = child.read_bytes()
    assert [row["type"] for row in records(complete_bytes)] == NATIVE_TYPES
    recovered = _call(world.args(), capsys)
    assert (recovered["status"], recovered["native_path"]) == ("already_created", str(child))
    assert world.child_paths() == [child]
    assert child.read_bytes() == complete_bytes


def test_retry_after_interrupted_journal_initialization(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    atomic_write = operations.atomic_write_bytes

    def interrupt_artifact_write(path: Path, data: bytes) -> None:
        atomic_write(path, data)
        if path.name == "artifacts.json":
            raise OSError("interrupted before journal became visible")

    with monkeypatch.context() as patch:
        patch.setattr(operations, "atomic_write_bytes", interrupt_artifact_write)
        _refuse(world, capsys, "publication_failed")
    assert OperationStore(world.journal).ids() == ()
    assert list(world.destination.iterdir()) == []
    result = _call(world.args(), capsys)
    assert result["status"] == "created"
    assert _call(world.args(), capsys) == {**result, "status": "already_created"}
    assert world.child_paths() == [Path(result["native_path"])]


@pytest.mark.parametrize(
    "boundary, visible",
    [
        ("after:create", False),
        ("before:file:0:action", False),
        ("after:file:0:action", True),
    ],
)
def test_retry_completes_durable_intent_once(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    boundary: str,
    visible: bool,
) -> None:
    def interrupt(_: ConversionService, name: str, operation: Operation) -> None:
        if name == boundary:
            raise OSError("interrupted at durable boundary")

    with monkeypatch.context() as patch:
        patch.setattr(ConversionService, "_point", interrupt)
        _refuse(world, capsys, "publication_failed")
    store = OperationStore(world.journal)
    operation = store.load(OPERATION)
    stage = store.artifacts(operation).stage
    target = world.destination / stage.source_ref
    assert world.child_paths() == ([target] if visible else [])
    _refuse(world, capsys, "operation_conflict", destination_model="other-model")
    assert world.child_paths() == ([target] if visible else [])
    result = _call(world.args(), capsys)
    assert (result["status"], result["session_id"], result["native_path"]) == (
        "already_created",
        operation.target.native_id,
        str(target),
    )
    assert world.child_paths() == [target]
    assert target.read_bytes() == stage.files[0].data
    assert store.load(OPERATION).state == "complete"


def test_retry_with_unowned_private_publisher_does_not_delete_or_publish(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupt(_: ConversionService, name: str, operation: Operation) -> None:
        if name == "before:file:0:action":
            raise OSError("interrupted before link")

    with monkeypatch.context() as patch:
        patch.setattr(ConversionService, "_point", interrupt)
        _refuse(world, capsys, "publication_failed")
    [publisher] = list(world.destination.rglob("*.pending"))
    displaced = publisher.with_suffix(".unclaimed")
    publisher.rename(displaced)
    original = displaced.read_bytes()
    publisher.write_bytes(original)
    _refuse(world, capsys, "operation_conflict")
    assert world.child_paths() == []
    assert publisher.read_bytes() == displaced.read_bytes() == original


def test_retry_refuses_missing_child(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    result = _call(world.args(), capsys)
    child = Path(result["native_path"])
    child.rename(child.with_suffix(".removed"))
    _refuse(world, capsys, "operation_conflict")
    assert world.child_paths() == []


def test_retry_refuses_changed_child(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    result = _call(world.args(), capsys)
    child = Path(result["native_path"])
    child.write_bytes(child.read_bytes() + b"\n")
    _refuse(world, capsys, "operation_conflict")
    assert world.child_paths() == [child]


def test_concurrent_retries_publish_one_child(world: World) -> None:
    request = pi_checkpoint.CheckpointRequest(
        world.source.parent,
        world.source.name,
        "pi",
        SOURCE_ID,
        digest(world.source.read_bytes()),
        world.destination,
        world.cwd,
        DEST_PROVIDER,
        DEST_MODEL,
        OPERATION,
        world.verified,
        world.journal,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pi_checkpoint.fork_checkpoint, (request, request)))
    assert {result.status for result in results} == {"created", "already_created"}
    [child] = world.child_paths()
    assert {result.native_path for result in results} == {str(child)}
    assert len({result.session_id for result in results}) == 1


@pytest.mark.parametrize(
    "variant",
    [
        "branched",
        "active",
        "aborted",
        "late-system",
        "opaque-system",
        "image",
        "unknown",
        "signed-text",
        "thinking",
        "tool",
        "duplicate-id",
        "malformed-id",
        "invalid-ms",
        "invalid-entry-time",
        "missing-model",
    ],
)
def test_unsupported_history_refuses_before_writing(
    world: World, capsys: pytest.CaptureFixture[str], variant: str
) -> None:
    rows = _rows()
    if variant == "branched":
        rows[-1]["parentId"] = rows[3]["id"]
    elif variant == "active":
        rows.append(dict(rows[-2], id="deadbeef", parentId=rows[-1]["id"]))
    elif variant == "aborted":
        rows[-1]["message"]["stopReason"] = "aborted"
    elif variant == "late-system":
        rows.append(dict(rows[3], id="deadbeef", parentId=rows[-1]["id"]))
    elif variant == "opaque-system":
        rows[3]["message"] = {"role": "system", "content": SOURCE_SYSTEM, "timestamp": MILLIS}
    elif variant == "image":
        rows[-2]["message"]["content"] = [
            {"type": "image", "data": "AA==", "mimeType": "image/png"}
        ]
    elif variant == "signed-text":
        rows[-1]["message"]["content"][0]["textSignature"] = "signature"
    elif variant in ("thinking", "tool"):
        rows[-1]["message"]["content"].append(
            {"type": "thinking" if variant == "thinking" else "toolCall"}
        )
    elif variant == "duplicate-id":
        rows[-1]["id"] = rows[-2]["id"]
    elif variant == "malformed-id":
        rows[-1]["id"] = "non-native-id"
    elif variant == "invalid-ms":
        rows[-1]["message"]["timestamp"] = 10**20
    elif variant == "invalid-entry-time":
        rows[-1]["timestamp"] = "not-a-time"
    elif variant == "missing-model":
        del rows[-1]["message"]["model"]
    else:
        rows.append(
            {"type": "custom", "id": "deadbeef", "parentId": rows[-1]["id"], "timestamp": ISO}
        )
    world.seal(rows)
    _refuse(world, capsys, "unsupported_history")
    assert list(world.destination.iterdir()) == []


@pytest.mark.parametrize("location", ["header", "assistant-row", "assistant-message"])
def test_refuses_extra_fields_in_header_or_assistant_row(
    world: World, capsys: pytest.CaptureFixture[str], location: str
) -> None:
    rows = _rows()
    if location == "header":
        rows[0]["extra"] = "unexpected"
    elif location == "assistant-row":
        rows[-1]["extra"] = "unexpected"
    else:
        rows[-1]["message"]["extra"] = "unexpected"
    world.seal(rows)
    _refuse(world, capsys, "unsupported_history")
    assert list(world.destination.iterdir()) == []


def test_refuses_missing_final_newline(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.source.unlink()
    world.source.write_bytes(jsonl(_rows())[:-1])
    world.source.chmod(0o400)
    _refuse(world, capsys, "unsupported_history")
    assert list(world.destination.iterdir()) == []


def test_refuses_unsealed_aliases_and_wrong_identity(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _refuse(
        world, capsys, "source_identity_mismatch", source_id="6e4ad1f3-37c3-4f4a-af73-aa7f8e98f891"
    )
    _refuse(world, capsys, "source_changed", source_sha256="0" * 64)
    _refuse(world, capsys, "unsupported_harness", source_agent="droid")
    _refuse(world, capsys, "unsupported_writer", verified=str(world.root / "unverified.json"))
    _refuse(world, capsys, "unsafe_path", source_file="../complete.jsonl")
    alias = world.source.with_name("alias.jsonl")
    alias.symlink_to(world.source)
    _refuse(world, capsys, "unsafe_source", source_file=alias.name)
    alias.unlink()
    alias.hardlink_to(world.source)
    _refuse(world, capsys, "unsafe_source")
    alias.unlink()
    world.source.chmod(0o600)
    _refuse(world, capsys, "unsafe_source")
    assert list(world.destination.iterdir()) == []


@pytest.mark.parametrize(
    "flag, relative",
    [
        ("destination_home", "checkpoint"),
        ("destination_home", "checkpoint/sub"),
        ("destination_home", "."),
        ("destination_cwd", "checkpoint"),
        ("destination_cwd", "checkpoint/sub"),
        ("destination_cwd", "missing"),
        ("operations", "checkpoint/ops"),
        ("operations", "pi-agent/ops"),
        ("operations", "."),
    ],
)
def test_refuses_unsafe_root_relationships(
    world: World, capsys: pytest.CaptureFixture[str], flag: str, relative: str
) -> None:
    (world.source.parent / "sub").mkdir()
    source_bytes = world.source.read_bytes()
    _refuse(world, capsys, "unsafe_path", **{flag: str(world.root / relative)})
    assert world.source.read_bytes() == source_bytes
    assert list(world.destination.iterdir()) == []
    assert sorted(path.name for path in world.source.parent.iterdir()) == ["complete.jsonl", "sub"]
    assert sorted(path.name for path in world.root.iterdir()) == [
        "checkpoint",
        "cwd",
        "pi-agent",
        "verified.json",
        "verified.json.lock",
    ]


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


def test_native_store_case_alias_is_not_source_staging(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    store = world.root / "SeSsIoNs"
    store.mkdir()
    native = store / world.source.name
    native.write_bytes(world.source.read_bytes())
    native.chmod(0o400)
    _refuse(world, capsys, "unsafe_path", source_home=str(store))
    assert list(world.destination.iterdir()) == []
    assert native.read_bytes() == world.source.read_bytes()


@pytest.mark.parametrize("unsafe", ["owner", "size"])
def test_source_security_metadata_is_checked(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unsafe: str
) -> None:
    if unsafe == "owner":
        monkeypatch.setattr(checkpoint.os, "geteuid", lambda: world.source.stat().st_uid + 1)
    else:
        monkeypatch.setattr(checkpoint, "MAX_CHECKPOINT_BYTES", world.source.stat().st_size - 1)
    _refuse(world, capsys, "unsafe_source")
    assert list(world.destination.iterdir()) == []


@pytest.mark.parametrize(
    "flags",
    [
        {"source_id": "38ee11a6"},
        {"operation_id": "../other"},
        {"source_sha256": "a" * 63},
        {"destination_provider": "provider *"},
        {"destination_model": "model\nother"},
    ],
)
def test_invalid_coordinates_are_refused(
    world: World, capsys: pytest.CaptureFixture[str], flags: dict[str, str]
) -> None:
    _refuse(world, capsys, "invalid_request", **flags)
    assert list(world.destination.iterdir()) == []


@pytest.mark.parametrize("proof", ["version", "unverified-binary", "stale-harness"])
def test_writer_requires_exact_version_installation_and_current_harness(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], proof: str
) -> None:
    if proof == "version":
        monkeypatch.setattr(
            pi_checkpoint.ProbeRunner, "run", lambda *_: RunResult(0, b"1.10.0\n", b"")
        )
    elif proof == "unverified-binary":
        monkeypatch.setattr(pi_checkpoint, "installation_identity", lambda _: "unknown")
    else:
        record_verified(
            world.verified,
            VerificationRecord(
                "pi",
                "1.11.0",
                HARNESS_VERSION["pi"],
                TIERS["pi"],
                ISO,
                "pi-installation",
                "stale",
            ),
        )
    _refuse(world, capsys, "unsupported_writer")
    assert list(world.destination.iterdir()) == []


def test_checkpoint_verification_input_is_pi_specific() -> None:
    filenames = ["pi_checkpoint.py", "pi.py", "service.py"]
    assert _input_names(filenames, "pi") == (
        "checkpoint.py",
        "pi.py",
        "pi_checkpoint.py",
        "private.py",
        "service.py",
        "verify/pi.py",
    )
    assert all(
        "pi_checkpoint.py" not in _input_names(filenames, agent)
        for agent in ("codex", "claude-code", "droid", "opencode")
    )


def test_refuses_symlink_destination_store(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    unrelated = world.root / "unrelated"
    unrelated.mkdir()
    (world.destination / "sessions").symlink_to(unrelated, target_is_directory=True)
    _refuse(world, capsys, "unsafe_path")
    assert list(unrelated.iterdir()) == []


def test_refuses_source_replacement_during_probe(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    once = True

    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        nonlocal once
        if once:
            once = False
            world.seal(_rows())
        return RunResult(0, b"1.11.0\n", b"")

    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", probe)
    _refuse(world, capsys, "source_changed")
    assert list(world.destination.iterdir()) == []


def test_refuses_changed_installation(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        monkeypatch.setattr(pi_checkpoint, "installation_identity", lambda _: "changed")
        return RunResult(0, b"1.11.0\n", b"")

    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", probe)
    _refuse(world, capsys, "writer_changed")
    assert list(world.destination.iterdir()) == []


def test_refuses_root_folder_replaced_during_preparation(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    moved = world.root / "replaced-destination"
    once = True

    def probe(_: pi_checkpoint.ProbeRunner, request: RunRequest) -> RunResult:
        nonlocal once
        if once:
            once = False
            world.destination.rename(moved)
            world.destination.mkdir()
        return RunResult(0, b"1.11.0\n", b"")

    monkeypatch.setattr(pi_checkpoint.ProbeRunner, "run", probe)
    _refuse(world, capsys, "unsafe_path")
    assert list(world.destination.iterdir()) == []
    assert list(moved.iterdir()) == []


@pytest.mark.parametrize("retain_artifacts", [False, True])
def test_retry_refuses_rolled_back_journal(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    retain_artifacts: bool,
) -> None:
    def interrupt(_: ConversionService, name: str, operation: Operation) -> None:
        if name == "after:create":
            raise OSError("interrupted before publication")

    with monkeypatch.context() as patch:
        patch.setattr(ConversionService, "_point", interrupt)
        _refuse(world, capsys, "publication_failed")
    registry = world.destination / ".ringleader-checkpoints" / "registry.json"
    rollback_args = [
        "data",
        "transaction",
        "rollback",
        OPERATION,
        "--operations",
        str(world.journal),
        "--registry",
        str(registry),
    ]
    if retain_artifacts:
        with monkeypatch.context() as patch:
            patch.setattr(OperationStore, "discard_artifacts", lambda *_: None)
            assert main(rollback_args) == 0
    else:
        assert main(rollback_args) == 0
    capsys.readouterr()
    assert OperationStore(world.journal).load(OPERATION).state == "rolled_back"
    _refuse(world, capsys, "operation_conflict")
    assert list(world.destination.iterdir()) == []
