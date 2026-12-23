from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import native
from .capabilities import (
    Adapter,
    AdapterRegistry,
    Compatibility,
    NativeRoots,
    Runner,
    SourceRequest,
)
from .launch import ProbeRunner
from .model import Identity, PreservationError
from .operations import OPERATION_ID, digest
from .pi import PROFILE, SESSION_VERSION, PiAdapter, read
from .service import ConversionRequest, ConversionService, OperationConflict, TargetChanged
from .snapshot import SourceSnapshot
from .verification import TIERS, VerificationRecord, load_verified
from .verify.common import VerificationFailed
from .verify.pi import installation_identity

TARGET_VERSION = "1.11.0"
MAX_CHECKPOINT_BYTES = 16 * 1024 * 1024
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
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
    omitted_setup: tuple[str, ...]


def _absolute(path: Path) -> Path:
    try:
        if path.is_absolute() and path.resolve() == path:
            return path
    except (OSError, RuntimeError) as exc:
        raise CheckpointRefusal("unsafe_path", "Could not resolve the supplied path") from exc
    raise CheckpointRefusal("unsafe_path", "Use canonical absolute paths without symlinks")


def _source_path(request: CheckpointRequest) -> Path:
    home = _absolute(request.source_home)
    relative = Path(request.source_file)
    if (
        not relative.parts
        or relative.is_absolute()
        or str(relative) != request.source_file
        or ".." in relative.parts
        or relative.suffix != ".jsonl"
        or any(part in {".pi", "sessions"} for part in (*home.parts, *relative.parts))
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


def _snapshot(
    request: CheckpointRequest, data: bytes, identity: Identity
) -> tuple[SourceSnapshot, tuple[str, ...]]:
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
        or not isinstance(header["cwd"], str)
    ):
        raise _unsupported()
    parent = None
    seen: set[str] = set()
    messages: list[dict[str, Any]] = []
    omitted: list[str] = []
    role = "user"
    for row in rows[1:]:
        entry_id = row.get("id")
        if (
            not isinstance(entry_id, str)
            or not entry_id
            or entry_id in seen
            or "parentId" not in row
            or row["parentId"] != parent
            or not isinstance(row.get("timestamp"), str)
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
            or not _text(message)
            or (role == "assistant" and message.get("stopReason") != "stop")
        ):
            raise _unsupported()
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
    return snapshot, tuple(omitted)


class CheckpointWriter(PiAdapter):
    def __init__(self, executable: str, records: tuple[VerificationRecord, ...]) -> None:
        super().__init__(executable, records)
        self.installations = frozenset(record.schema_identity for record in records)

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
            target_configuration=(("executable", self.executable), ("installation", initial)),
        )


def _writer(verified: Path) -> CheckpointWriter:
    try:
        records = tuple(
            item
            for item in load_verified(verified)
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
    return CheckpointWriter(str(Path(executable).resolve()), records)


def fork_checkpoint(request: CheckpointRequest) -> CheckpointResult:
    if request.source_agent != "pi":
        raise CheckpointRefusal("unsupported_harness", "Only Pi is supported")
    if (
        not UUID.fullmatch(request.source_id)
        or not SHA256.fullmatch(request.source_sha256)
        or not OPERATION_ID.fullmatch(request.operation_id)
    ):
        raise CheckpointRefusal(
            "invalid_request",
            "Expected a canonical UUID, SHA-256, and 32 lowercase hex operation ID",
        )
    source_path = _source_path(request)
    home = _absolute(request.destination_home)
    cwd = _absolute(request.destination_cwd)
    verified = _absolute(request.verified)
    _absolute(home / "sessions")
    state = _absolute(home / ".ringleader-checkpoints")
    journal = _absolute(request.operations)
    registry = _absolute(state / "registry.json")
    _absolute(Path(str(registry) + ".lock"))
    source_home = request.source_home
    if (
        home.is_relative_to(source_home)
        or source_home.is_relative_to(home)
        or cwd.is_relative_to(source_home)
        or journal.is_relative_to(source_home)
        or source_home.is_relative_to(journal)
        or journal.is_relative_to(home)
        or home.is_relative_to(journal)
        or not cwd.is_dir()
        or not home.is_dir()
    ):
        raise CheckpointRefusal(
            "unsafe_path",
            "Use existing destination directories and separate source, destination and journal roots",
        )
    identity = Identity("pi", request.source_id)
    data, seal = _read_sealed(source_path, request.source_sha256)
    try:
        snapshot, omitted = _snapshot(request, data, identity)
    except CheckpointRefusal:
        raise
    except (ValueError, OverflowError, RecursionError) as exc:
        raise _unsupported() from exc
    roots = NativeRoots(home, home, cwd, state / "config", state / "cache")
    writer = _writer(verified)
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
        _, current = _read_sealed(source_path, request.source_sha256)
        if current != seal:
            raise CheckpointRefusal("source_changed", "Checkpoint changed before publication")

    try:
        prepared = service.prepare(conversion, snapshot=snapshot)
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
        omitted,
    )
