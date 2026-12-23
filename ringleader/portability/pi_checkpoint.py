from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import native
from .capabilities import (
    Adapter,
    AdapterRegistry,
    Compatibility,
    NativeRoots,
    NativeStage,
    Runner,
    SourceRequest,
    TargetRequest,
)
from .launch import ProbeRunner
from .model import Conversation, Identity, PreservationError
from .operations import OPERATION_ID, digest
from .pi import PROFILE, SESSION_VERSION, PiAdapter, read
from .service import ConversionRequest, ConversionService, OperationConflict, TargetChanged
from .snapshot import SourceSnapshot
from .verification import TIERS, VerificationRecord, load_verified
from .verify.common import VerificationFailed
from .verify.pi import installation_identity

TARGET_VERSION = "1.11.0"
MAX_CHECKPOINT_BYTES = 16 * 1024 * 1024
MAX_TIMESTAMP_MS = 253_402_300_799_999
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
ENTRY_ID = re.compile(r"[0-9a-f]{8}")
SELECTOR_ID = re.compile(r"[A-Za-z0-9@][A-Za-z0-9_.@:/-]{0,255}")
ENTRY_FIELDS = {"type", "id", "parentId", "timestamp"}
USER_FIELDS = {"role", "content", "timestamp"}
ASSISTANT_FIELDS = USER_FIELDS | {
    "api",
    "provider",
    "model",
    "usage",
    "stopReason",
    "responseId",
    "rawStopReason",
    "durationMs",
    "thinkingLevel",
}
SETUP_FIELDS = {
    "model_change": {"provider", "modelId"},
    "thinking_level_change": {"thinkingLevel"},
}


class CheckpointRefusal(PreservationError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CheckpointRequest:
    source_home: Path
    source_file: str
    source_agent: str
    source_id: str
    source_sha256: str
    destination_home: Path
    destination_cwd: Path
    destination_provider: str
    destination_model: str
    operation_id: str
    verified: Path
    operations: Path


@dataclass(frozen=True)
class CheckpointResult:
    status: str
    operation_id: str
    harness: str
    session_id: str
    destination_home: str
    cwd: str
    native_path: str
    destination_provider: str
    destination_model: str
    omitted_setup: tuple[str, ...]


@dataclass(frozen=True)
class AssistantOrigin:
    api: str
    provider: str
    model: str


@dataclass(frozen=True)
class CheckpointProjection:
    snapshot: SourceSnapshot
    omitted_setup: tuple[str, ...]
    assistant_origins: tuple[AssistantOrigin, ...]


def _absolute(path: Path) -> Path:
    try:
        if path.is_absolute() and path.resolve() == path:
            return path
    except (OSError, RuntimeError) as exc:
        raise CheckpointRefusal("unsafe_path", "Could not resolve the supplied path") from exc
    raise CheckpointRefusal("unsafe_path", "Use canonical absolute paths without symlinks")


def _directory_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CheckpointRefusal("unsafe_path", "Could not inspect a root directory") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise CheckpointRefusal("unsafe_path", "Expected a directory in the root path")
    return info.st_dev, info.st_ino


def _within(path: Path, root: Path) -> bool:
    identity = _directory_identity(root)
    return path.is_relative_to(root) or (
        identity is not None
        and any(_directory_identity(ancestor) == identity for ancestor in (path, *path.parents))
    )


def _disjoint(first: Path, second: Path) -> bool:
    return not (_within(first, second) or _within(second, first))


def _source_path(request: CheckpointRequest) -> Path:
    home = _absolute(request.source_home)
    relative = Path(request.source_file)
    if (
        not relative.parts
        or relative.is_absolute()
        or str(relative) != request.source_file
        or ".." in relative.parts
        or relative.suffix != ".jsonl"
        or any(part.casefold() in {".pi", "sessions"} for part in (*home.parts, *relative.parts))
    ):
        raise CheckpointRefusal(
            "unsafe_path",
            "Source must be a relative JSONL in detached staging, outside a Pi session store",
        )
    return home / relative


def _open_at(path: Path, stack: ExitStack) -> int:
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, directory_flags)
    stack.callback(os.close, descriptor)
    for component in path.parts[1:-1]:
        descriptor = os.open(component, directory_flags, dir_fd=descriptor)
        stack.callback(os.close, descriptor)
    return os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=descriptor)


def _seal(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_uid,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read_sealed(path: Path, expected_digest: str) -> tuple[bytes, tuple[int, ...]]:
    try:
        with ExitStack() as stack:
            descriptor = _open_at(path, stack)
            stream = stack.enter_context(os.fdopen(descriptor, "rb"))
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o222
                or info.st_size > MAX_CHECKPOINT_BYTES
            ):
                raise CheckpointRefusal(
                    "unsafe_source",
                    "Expected a bounded, read-only, owned regular file with one link",
                )
            data = stream.read(MAX_CHECKPOINT_BYTES + 1)
            if (
                len(data) != info.st_size
                or _seal(os.fstat(descriptor)) != _seal(info)
                or _seal(path.lstat()) != _seal(info)
                or path.resolve() != path
                or digest(data) != expected_digest
            ):
                raise CheckpointRefusal(
                    "source_changed", "Checkpoint changed or does not match the supplied digest"
                )
            return data, _seal(info)
    except (OSError, RuntimeError) as exc:
        raise CheckpointRefusal(
            "unsafe_source", "Could not open or recheck the sealed checkpoint"
        ) from exc


def _unsupported() -> CheckpointRefusal:
    return CheckpointRefusal(
        "unsupported_history", "Expected one Pi v3 branch of completed user/assistant text turns"
    )


def _text(message: dict[str, Any]) -> bool:
    content = message.get("content")
    if message.get("role") == "user" and isinstance(content, str):
        return bool(content)
    return (
        isinstance(content, list)
        and bool(content)
        and all(
            isinstance(block, dict)
            and set(block) == {"type", "text"}
            and block["type"] == "text"
            and isinstance(block["text"], str)
            for block in content
        )
    )


def _initial_system(message: dict[str, Any]) -> bool:
    sections = message.get("sections")
    return (
        set(message) == USER_FIELDS | {"sections"}
        and message.get("content") == ""
        and type(message.get("timestamp")) is int
        and isinstance(sections, dict)
        and {"preamble", "cwd"} <= set(sections)
        and all(
            re.fullmatch(r"[a-z][a-z0-9_-]*", key) and isinstance(value, str)
            for key, value in sections.items()
        )
    )


def _assistant_origin(message: dict[str, Any]) -> AssistantOrigin:
    api, provider, model = (message.get(field) for field in ("api", "provider", "model"))
    if not (
        isinstance(api, str)
        and SELECTOR_ID.fullmatch(api)
        and isinstance(provider, str)
        and SELECTOR_ID.fullmatch(provider)
        and isinstance(model, str)
        and SELECTOR_ID.fullmatch(model)
    ):
        raise _unsupported()
    return AssistantOrigin(api, provider, model)


def _entry_time(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _snapshot(request: CheckpointRequest, data: bytes, identity: Identity) -> CheckpointProjection:
    if not data.endswith(b"\n"):
        raise _unsupported()
    rows = native.records(data)
    header = rows[0]
    if header.get("id") != identity.native_id:
        raise CheckpointRefusal(
            "source_identity_mismatch", "Checkpoint header does not match the supplied source ID"
        )
    if (
        set(header) != {"type", "version", "id", "timestamp", "cwd"}
        or header["type"] != "session"
        or type(header["version"]) is not int
        or header["version"] != SESSION_VERSION
        or not _entry_time(header["timestamp"])
        or not isinstance(header["cwd"], str)
        or not Path(header["cwd"]).is_absolute()
    ):
        raise _unsupported()
    parent = None
    seen: set[str] = set()
    messages: list[dict[str, Any]] = []
    omitted: list[str] = []
    assistant_origins: list[AssistantOrigin] = []
    role = "user"
    for row in rows[1:]:
        entry_id = row.get("id")
        if (
            not isinstance(entry_id, str)
            or not ENTRY_ID.fullmatch(entry_id)
            or entry_id in seen
            or "parentId" not in row
            or row["parentId"] != parent
            or not _entry_time(row.get("timestamp"))
        ):
            raise _unsupported()
        seen.add(entry_id)
        parent = entry_id
        kind = row.get("type")
        if isinstance(kind, str) and kind in SETUP_FIELDS and not messages:
            fields = SETUP_FIELDS[kind]
            if (
                kind in omitted
                or "system" in omitted
                or set(row) != ENTRY_FIELDS | fields
                or not all(isinstance(row[k], str) for k in fields)
            ):
                raise _unsupported()
            omitted.append(kind)
            continue
        message = row.get("message")
        if (
            kind != "message"
            or set(row) != ENTRY_FIELDS | {"message"}
            or not isinstance(message, dict)
        ):
            raise _unsupported()
        if message.get("role") == "system":
            if messages or tuple(omitted) != tuple(SETUP_FIELDS) or not _initial_system(message):
                raise _unsupported()
            omitted.append("system")
            continue
        fields = USER_FIELDS if role == "user" else ASSISTANT_FIELDS
        if (
            message.get("role") != role
            or not USER_FIELDS <= set(message) <= fields
            or type(message["timestamp"]) is not int
            or not 0 <= message["timestamp"] <= MAX_TIMESTAMP_MS
            or not _text(message)
            or (role == "assistant" and message.get("stopReason") != "stop")
        ):
            raise _unsupported()
        if role == "assistant":
            assistant_origins.append(_assistant_origin(message))
        messages.append(row)
        role = "assistant" if role == "user" else "user"
    if not messages or role != "user":
        raise _unsupported()
    linear = [
        header,
        *[
            dict(row, parentId=messages[i - 1]["id"] if i else None)
            for i, row in enumerate(messages)
        ],
    ]
    conversation = read(native.jsonl(linear), identity)
    snapshot = SourceSnapshot(
        conversation,
        (),
        PROFILE.name,
        (
            ("detached-pi-checkpoint", str(request.source_home)),
            ("checkpoint-file", request.source_file),
            ("checkpoint-sha256", request.source_sha256),
        ),
    )
    return CheckpointProjection(snapshot, tuple(omitted), tuple(assistant_origins))


class CheckpointWriter(PiAdapter):
    def __init__(
        self,
        executable: str,
        records: tuple[VerificationRecord, ...],
        request: CheckpointRequest,
        projection: CheckpointProjection,
    ) -> None:
        super().__init__(executable, records)
        self.installations = frozenset(record.schema_identity for record in records)
        self.provider = request.destination_provider
        self.model = request.destination_model
        self.origins = projection.assistant_origins

    def stage(self, conversation: Conversation, request: TargetRequest) -> NativeStage:
        stage = super().stage(conversation, request)
        (transcript,) = stage.files
        rows = native.records(transcript.data)
        messages = [row["message"] for row in rows if row["type"] == "message"]
        for message in messages:
            message["timestamp"] = round(message["timestamp"])
        assistants = [message for message in messages if message["role"] == "assistant"]
        for message, origin in zip(assistants, self.origins, strict=True):
            message.update(asdict(origin))
        rows[0]["ringleaderCheckpoint"] = {"importedUsage": "synthetic-zero"}
        selection_id = uuid4().hex[:8]
        if any(row["id"] == selection_id for row in rows):
            raise PreservationError("Pi staged model selection entry identity collision")
        rows.append(
            {
                "type": "model_change",
                "id": selection_id,
                "parentId": rows[-1]["id"],
                "timestamp": rows[0]["timestamp"],
                "provider": self.provider,
                "modelId": self.model,
            }
        )
        return replace(stage, files=(replace(transcript, data=native.jsonl(rows)),))

    def inspect_target(self, roots: NativeRoots, runner: Runner) -> Compatibility:
        try:
            initial = installation_identity(self.executable)
            if initial not in self.installations:
                raise CheckpointRefusal(
                    "unsupported_writer",
                    "This Pi installation does not match the offline verification",
                )
            result = super().inspect_target(roots, runner)
            if result.runtime_version != TARGET_VERSION or not result.supported:
                raise CheckpointRefusal(
                    "unsupported_writer", "Requires an offline-verified Pi 1.11.0 writer"
                )
            if installation_identity(self.executable) != initial:
                raise CheckpointRefusal(
                    "writer_changed", "Pi installation changed during verification"
                )
        except (OSError, subprocess.SubprocessError, VerificationFailed) as exc:
            raise CheckpointRefusal(
                "unsupported_writer", "Could not verify the installed Pi writer"
            ) from exc
        return replace(
            result,
            target_configuration=(
                ("executable", self.executable),
                ("installation", initial),
                ("destination_provider", self.provider),
                ("destination_model", self.model),
            ),
        )


def _writer(request: CheckpointRequest, projection: CheckpointProjection) -> CheckpointWriter:
    try:
        records = tuple(
            item
            for item in load_verified(request.verified)
            if item.agent == "pi" and item.version == TARGET_VERSION and item.tier == TIERS["pi"]
        )
    except PreservationError as exc:
        raise CheckpointRefusal("unsupported_writer", "Invalid Pi verification record") from exc
    executable = shutil.which("pi")
    if not records or not executable:
        raise CheckpointRefusal(
            "unsupported_writer",
            "Run rl doctor --verify-conversion pi --verified PATH with Pi 1.11.0 on PATH",
        )
    return CheckpointWriter(str(Path(executable).resolve()), records, request, projection)


def fork_checkpoint(request: CheckpointRequest) -> CheckpointResult:
    if request.source_agent != "pi":
        raise CheckpointRefusal("unsupported_harness", "Only Pi is supported")
    if (
        not UUID.fullmatch(request.source_id)
        or not SHA256.fullmatch(request.source_sha256)
        or not OPERATION_ID.fullmatch(request.operation_id)
        or not SELECTOR_ID.fullmatch(request.destination_provider)
        or not SELECTOR_ID.fullmatch(request.destination_model)
    ):
        raise CheckpointRefusal(
            "invalid_request",
            "Expected a canonical UUID, SHA-256, 32 lowercase hex operation ID, and exact destination provider/model IDs",
        )
    source_path = _source_path(request)
    home = _absolute(request.destination_home)
    cwd = _absolute(request.destination_cwd)
    _absolute(request.verified)
    state = home / ".ringleader-checkpoints"
    journal = _absolute(request.operations)
    registry = state / "registry.json"
    source_home = request.source_home

    def root_identities() -> tuple[tuple[int, int] | None, ...]:
        for path in (
            source_home,
            home,
            cwd,
            journal,
            home / "sessions",
            registry,
            registry.with_name("registry.json.lock"),
        ):
            _absolute(path)
        identities = tuple(_directory_identity(path) for path in (source_home, home, cwd))
        if (
            None in identities
            or not _disjoint(home, source_home)
            or _within(cwd, source_home)
            or not _disjoint(journal, source_home)
            or not _disjoint(journal, home)
        ):
            raise CheckpointRefusal(
                "unsafe_path",
                "Use existing destination directories and separate source, destination and journal roots",
            )
        return identities

    initial_roots = root_identities()
    identity = Identity("pi", request.source_id)
    data, seal = _read_sealed(source_path, request.source_sha256)
    try:
        projection = _snapshot(request, data, identity)
    except CheckpointRefusal:
        raise
    except (ValueError, OverflowError, RecursionError) as exc:
        raise _unsupported() from exc
    roots = NativeRoots(home, home, cwd, state / "config", state / "cache")
    writer = _writer(request, projection)
    adapters = AdapterRegistry()
    adapters.register(Adapter("pi", writer, writer))
    service = ConversionService(
        adapters, ProbeRunner(), registry_path=registry, operations_path=journal
    )
    source_roots = NativeRoots(source_home, source_home, cwd, source_home, source_home)
    conversion = ConversionRequest(
        SourceRequest(identity, source_roots, str(source_path)), "pi", roots, fork=True
    )

    def guard() -> None:
        if root_identities() != initial_roots:
            raise CheckpointRefusal("unsafe_path", "Handoff root changed before publication")
        _, current = _read_sealed(source_path, request.source_sha256)
        if current != seal:
            raise CheckpointRefusal("source_changed", "Checkpoint changed before publication")

    try:
        prepared = service.prepare(conversion, snapshot=projection.snapshot)
        result = service.publish(prepared, operation_id=request.operation_id, guard=guard)
    except OperationConflict as exc:
        raise CheckpointRefusal("operation_conflict", str(exc)) from exc
    except TargetChanged as exc:
        raise CheckpointRefusal("writer_changed", str(exc)) from exc
    if result.lifecycle != "active":
        raise CheckpointRefusal("operation_conflict", "Cannot verify the published child")
    return CheckpointResult(
        "already_created" if result.reused else "created",
        request.operation_id,
        "pi",
        result.target.native_id,
        str(home),
        str(cwd),
        str(home / result.source_ref),
        request.destination_provider,
        request.destination_model,
        projection.omitted_setup,
    )
