from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .. import exclusions
from .capabilities import Adapter, AdapterRegistry, NativeRoots, Runner, SourceRequest
from .model import Identity, PreservationError
from .operations import OPERATION_ID, digest
from .service import ConversionRequest, ConversionService, OperationConflict, TargetChanged
from .snapshot import SourceSnapshot

MAX_CHECKPOINT_BYTES = 16 * 1024 * 1024
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
SELECTOR_ID = re.compile(r"[A-Za-z0-9@][A-Za-z0-9_.@:/-]{0,255}")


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
class Projection:
    snapshot: SourceSnapshot
    omitted_setup: tuple[str, ...]


@dataclass(frozen=True)
class CheckpointHarness[P: Projection]:
    agent: str
    name: str
    store_parts: frozenset[str]
    destination_entries: tuple[str, ...]
    unsupported_history: str
    project: Callable[[CheckpointRequest, bytes, Identity], P]
    adapter: Callable[[CheckpointRequest, P], Adapter]

    def refuse_history(self) -> CheckpointRefusal:
        return CheckpointRefusal("unsupported_history", self.unsupported_history)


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


def _source_path(request: CheckpointRequest, name: str, store_parts: frozenset[str]) -> Path:
    home = _absolute(request.source_home)
    relative = Path(request.source_file)
    if (
        not relative.parts
        or relative.is_absolute()
        or str(relative) != request.source_file
        or ".." in relative.parts
        or relative.suffix != ".jsonl"
        or any(part.casefold() in store_parts for part in (*home.parts, *relative.parts))
    ):
        raise CheckpointRefusal(
            "unsafe_path",
            f"Source must be a relative JSONL in detached staging, outside a {name} session store",
        )
    exclusions.check(home / relative)
    exclusions.check_session(request.source_agent, request.source_id)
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


def publish_checkpoint[P: Projection](
    request: CheckpointRequest, harness: CheckpointHarness[P], runner: Runner
) -> CheckpointResult:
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
    source_path = _source_path(request, harness.name, harness.store_parts)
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
            *(home / name for name in harness.destination_entries),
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
    identity = Identity(harness.agent, request.source_id)
    data, seal = _read_sealed(source_path, request.source_sha256)
    try:
        projection = harness.project(request, data, identity)
    except CheckpointRefusal:
        raise
    except (ValueError, OverflowError, RecursionError) as exc:
        raise harness.refuse_history() from exc
    roots = NativeRoots(home, home, cwd, state / "config", state / "cache")
    adapters = AdapterRegistry()
    adapters.register(harness.adapter(request, projection))
    service = ConversionService(adapters, runner, registry_path=registry, operations_path=journal)
    source_roots = NativeRoots(source_home, source_home, cwd, source_home, source_home)
    conversion = ConversionRequest(
        SourceRequest(identity, source_roots, str(source_path)), harness.agent, roots, fork=True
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
        harness.agent,
        result.target.native_id,
        str(home),
        str(cwd),
        str(home / result.source_ref),
        request.destination_provider,
        request.destination_model,
        projection.omitted_setup,
    )
