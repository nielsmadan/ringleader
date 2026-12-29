from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from .. import exclusions
from ..paths import checkpoint_registry, default_registry
from ..stateio import RegistryBusy
from .capabilities import Adapter, AdapterRegistry, NativeRoots, Runner, SourceRequest
from .model import Conversation, Identity, PreservationError
from .operations import (
    OPERATION_ID,
    RECEIPT_VERSION,
    ContextCount,
    OperationStore,
    PublishedFile,
    Receipt,
    digest,
)
from .private import (
    CleanupFailed,
    Discard,
    DiscardIncomplete,
    OperationDiscarded,
    PrivateConversionService,
    discard,
)
from .service import (
    ConversionRequest,
    LineageMirror,
    OperationConflict,
    PreparedConversion,
    TargetChanged,
)
from .snapshot import SourceParents, SourceSnapshot, check_source_parents
from .verification import TIERS, VerificationRecord, load_verified
from .verify.wrapper import with_wrapper_hint

MAX_CHECKPOINT_BYTES = 16 * 1024 * 1024
MAX_TITLE_CHARS = 200
LINEAGE_LOCK_TIMEOUT = 5.0
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
SELECTOR_ID = re.compile(r"[A-Za-z0-9@][A-Za-z0-9_.@:/-]{0,255}")


class CheckpointRefusal(PreservationError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _validate_title(title: str | None) -> None:
    if title is None:
        return
    if not (0 < len(title) <= MAX_TITLE_CHARS and title.strip() == title and title.isprintable()):
        raise CheckpointRefusal(
            "invalid_request",
            f"Expected a single-line printable title of 1 to {MAX_TITLE_CHARS} characters "
            "without leading or trailing spaces",
        )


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
    title: str | None = None

    def __post_init__(self) -> None:
        _validate_title(self.title)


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
    hidden_context: tuple[ContextCount, ...]


@dataclass(frozen=True)
class DiscardResult:
    status: str
    operation_id: str
    session_id: str | None
    native_path: str | None
    unverified_files: tuple[str, ...]


@dataclass(frozen=True)
class Projection:
    snapshot: SourceSnapshot
    omitted_setup: tuple[str, ...]
    hidden_context: tuple[ContextCount, ...]
    source_parents: SourceParents = field(default_factory=SourceParents, kw_only=True)


@dataclass(frozen=True)
class Installation:
    executable: str
    identity: str
    seal: tuple[tuple[int, ...], ...]


def executable_identity(executable: str) -> str:
    with Path(executable).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _file_seal(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _single_file(executable: str) -> tuple[Path, ...]:
    return (Path(executable),)


def _any_record(_: VerificationRecord) -> bool:
    return True


@dataclass(frozen=True)
class InstallationCheck:
    agent: str
    command: str
    name: str
    update_name: str | None = None
    files: Callable[[str], tuple[Path, ...]] = _single_file
    identity: Callable[[str], str] = executable_identity
    accept_record: Callable[[VerificationRecord], bool] = _any_record

    def installed(self, executable: str | None = None) -> str | None:
        found = executable or shutil.which(self.command)
        return str(Path(found).resolve()) if found else None

    def seal(self, executable: str) -> tuple[tuple[int, ...], ...]:
        return tuple(_file_seal(path) for path in self.files(executable))

    def installation(self, named: str | None = None) -> Installation | None:
        executable = self.installed(named)
        if executable is None:
            return None
        seal = self.seal(executable)
        identity = self.identity(executable)
        if self.seal(executable) != seal:
            raise CheckpointRefusal(
                "writer_changed",
                with_wrapper_hint(f"The {self.name} installation changed", self.agent, executable),
            )
        return Installation(executable, identity, seal)

    def unverified(self, executable: str | None = None) -> CheckpointRefusal:
        updated = self.update_name or self.name
        return CheckpointRefusal(
            "unsupported_writer",
            with_wrapper_hint(
                f"The installed {self.name} has no passing fork check. Run "
                f"rl doctor --verify-conversion {self.command} --verified PATH, "
                f"and again after every {updated} update",
                self.agent,
                executable,
            ),
        )

    def require_unchanged(self, installed: Installation, named: str | None = None) -> None:
        if (
            self.installed(named) != installed.executable
            or self.seal(installed.executable) != installed.seal
        ):
            raise CheckpointRefusal(
                "writer_changed",
                with_wrapper_hint(
                    f"The {self.name} installation changed", self.agent, installed.executable
                ),
            )

    def check_failed(self, executable: str) -> CheckpointRefusal:
        return CheckpointRefusal(
            "unsupported_writer",
            with_wrapper_hint(f"Could not check the installed {self.name}", self.agent, executable),
        )

    def verified(
        self, verified_path: Path, executable: str | None = None
    ) -> tuple[Installation, tuple[VerificationRecord, ...]]:
        try:
            installed = self.installation(executable)
            records = tuple(
                item
                for item in load_verified(verified_path)
                if installed is not None
                and (item.agent, item.tier) == (self.agent, TIERS[self.agent])
                and item.installation == installed.identity
                and self.accept_record(item)
            )
        except CheckpointRefusal:
            raise
        except (OSError, PreservationError):
            raise CheckpointRefusal(
                "unsupported_writer",
                with_wrapper_hint(
                    f"Could not read the {self.name} installation or its verification",
                    self.agent,
                    executable or shutil.which(self.command),
                ),
            ) from None
        if installed is None:
            raise CheckpointRefusal("unsupported_writer", f"{self.name} is not on PATH")
        if not records:
            raise self.unverified(installed.executable)
        return installed, records


@dataclass(frozen=True)
class CheckpointHarness[P: Projection]:
    agent: str
    name: str
    store_parts: frozenset[str]
    destination_entries: tuple[str, ...]
    unsupported_history: str
    project: Callable[[CheckpointRequest, bytes, Identity], P]
    adapter: Callable[[CheckpointRequest, P], Adapter]
    max_bytes: int | None = None
    source_mode: int | None = None
    model_id: re.Pattern[str] = SELECTOR_ID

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


def _sealed_mode(mode: int, expected: int | None) -> bool:
    return not mode & 0o222 if expected is None else stat.S_IMODE(mode) == expected


def _expected_source(limit: int, mode: int | None) -> str:
    sealed = "read-only" if mode is None else f"mode {mode:04o}"
    return f"Expected an owned regular file, {sealed}, with one link and at most {limit} bytes"


def _read_sealed[P: Projection](
    path: Path, expected_digest: str, harness: CheckpointHarness[P]
) -> tuple[bytes, tuple[int, ...]]:
    limit = harness.max_bytes or MAX_CHECKPOINT_BYTES
    try:
        with ExitStack() as stack:
            descriptor = _open_at(path, stack)
            stream = stack.enter_context(os.fdopen(descriptor, "rb"))
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or not _sealed_mode(info.st_mode, harness.source_mode)
                or info.st_size > limit
            ):
                raise CheckpointRefusal(
                    "unsafe_source", _expected_source(limit, harness.source_mode)
                )
            data = stream.read(limit + 1)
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


def _origin(error: BaseException) -> str:
    """The function in our own code that refused; never a value it was given."""
    root = Path(__file__).parents[1]
    traceback, place = error.__traceback__, "ringleader"
    while traceback is not None:
        code = traceback.tb_frame.f_code
        if Path(code.co_filename).is_relative_to(root):
            place = f"{Path(code.co_filename).stem}.{code.co_name}"
        traceback = traceback.tb_next
    return place


def _content_free(error: Exception) -> str:
    reason = os.strerror(error.errno) if isinstance(error, OSError) and error.errno else None
    name = type(error).__name__
    return f"{f'{name}: {reason}' if reason else name} at {_origin(error)}"


@contextmanager
def hiding_content(code: str, message: str) -> Iterator[None]:
    try:
        yield
    except (CheckpointRefusal, exclusions.SessionExcluded, RegistryBusy):
        raise
    except Exception as exc:  # noqa: BLE001 -- any message may quote session content
        raise CheckpointRefusal(code, f"{message} ({_content_free(exc)})") from None


def _without_content(
    prepared: PreparedConversion, title: str, source_sha256: str
) -> PreparedConversion:
    """Journal the converted files only; the key then depends on the request alone."""
    snapshot = prepared.artifacts.snapshot
    empty = Conversation(prepared.source, snapshot.conversation.branch_id, (), (), (), (), title)
    return replace(
        prepared,
        artifacts=replace(
            prepared.artifacts,
            snapshot=SourceSnapshot(
                empty, (), snapshot.format_profile, (("checkpoint-sha256", source_sha256),)
            ),
            conversation=empty,
        ),
    )


def _receipt(
    request: CheckpointRequest,
    projection: Projection,
    prepared: PreparedConversion,
) -> Receipt:
    stage = prepared.artifacts.stage
    return Receipt(
        RECEIPT_VERSION,
        request.operation_id,
        prepared.source,
        request.source_sha256,
        prepared.target.native_id,
        str(request.destination_home),
        stage.roots.cwd,
        str(request.destination_home / stage.source_ref),
        request.destination_provider,
        request.destination_model,
        projection.omitted_setup,
        projection.hidden_context,
        len(prepared.artifacts.conversation.history),
        tuple(
            PublishedFile(item.relative_path, len(item.data), item.digest) for item in stage.files
        ),
    )


def _result(status: str, receipt: Receipt) -> CheckpointResult:
    return CheckpointResult(
        status,
        receipt.operation_id,
        receipt.source.agent,
        receipt.session_id,
        receipt.destination_home,
        receipt.cwd,
        receipt.native_path,
        receipt.destination_provider,
        receipt.destination_model,
        receipt.omitted_setup,
        receipt.hidden_context,
    )


def _publish_private(
    service: PrivateConversionService,
    request: CheckpointRequest,
    conversion: ConversionRequest,
    projection: Projection,
    guard: Callable[[], None],
    unsupported_history: str,
) -> CheckpointResult:
    title = request.title if request.title is not None else f"Fork of {request.source_id}"
    with hiding_content("unsupported_history", unsupported_history):
        prepared = service.prepare(
            replace(conversion, title=title),
            snapshot=projection.snapshot,
            parents_checked=True,
            source_parents=projection.source_parents,
        )
        receipt = _receipt(request, projection, prepared)
        prepared = _without_content(prepared, title, request.source_sha256)
    with hiding_content(
        "publication_failed",
        "Publication did not finish; repeat the command with the same operation ID, or discard it",
    ):
        try:
            result = service.publish_private(prepared, receipt, guard=guard)
        except RegistryBusy:
            raise CheckpointRefusal(
                "registry_busy",
                f"Default registry is busy after {LINEAGE_LOCK_TIMEOUT:g}s; "
                "repeat the command with the same operation ID",
            ) from None
        except OperationDiscarded as exc:
            raise CheckpointRefusal("operation_discarded", str(exc)) from None
        except CleanupFailed as exc:
            raise CheckpointRefusal("cleanup_failed", str(exc)) from None
        except OperationConflict as exc:
            raise CheckpointRefusal("operation_conflict", str(exc)) from None
        except TargetChanged as exc:
            raise CheckpointRefusal("writer_changed", str(exc)) from None
    return _result("already_created" if result.reused else "created", result.receipt)


def discard_checkpoint(operations: Path, operation_id: str) -> DiscardResult | CheckpointResult:
    if not OPERATION_ID.fullmatch(operation_id):
        raise CheckpointRefusal(
            "invalid_request", "Expected an operation ID of 32 lowercase hex digits"
        )
    if _directory_identity(_absolute(operations)) is None:
        raise CheckpointRefusal("unsafe_path", "The operations directory does not exist")
    with hiding_content(
        "discard_failed", "Discarding did not finish; repeat the command to finish it"
    ):
        try:
            result = discard(OperationStore(operations), operation_id)
        except DiscardIncomplete as exc:
            raise CheckpointRefusal("discard_failed", str(exc)) from None
        except CleanupFailed as exc:
            raise CheckpointRefusal("cleanup_failed", str(exc)) from None
        except OperationConflict as exc:
            raise CheckpointRefusal("operation_conflict", str(exc)) from None
    if isinstance(result, Discard):
        return DiscardResult(
            "already_discarded" if result.repeated else "discarded",
            operation_id,
            result.session_id,
            result.native_path,
            result.unverified_files,
        )
    return _result("already_created", result)


def _check_fork_exclusions(
    source_path: Path,
    agent: str,
    source_id: str,
    source_parents: SourceParents,
    registry: Path,
) -> None:
    exclusions.check(source_path)
    exclusions.check_session(agent, source_id, registry)
    if source_parents.incomplete and exclusions.current(registry):
        raise exclusions.SessionExcluded(
            f"{agent}:{source_id} could not be checked against the exclusion list"
        )
    exclusions.check_parent(
        agent,
        source_id,
        parent_ids=source_parents.ids,
        parent_paths=source_parents.paths,
        registry=registry,
    )


def publish_checkpoint[P: Projection](
    request: CheckpointRequest,
    harness: CheckpointHarness[P],
    runner: Runner,
    *,
    lineage_registry: Path | None = None,
) -> CheckpointResult:
    try:
        return _publish_checkpoint(request, harness, runner, lineage_registry=lineage_registry)
    except exclusions.SessionExcluded as exc:
        raise CheckpointRefusal("excluded_session", str(exc)) from None


def _publish_checkpoint[P: Projection](
    request: CheckpointRequest,
    harness: CheckpointHarness[P],
    runner: Runner,
    *,
    lineage_registry: Path | None = None,
) -> CheckpointResult:
    if (
        not UUID.fullmatch(request.source_id)
        or not SHA256.fullmatch(request.source_sha256)
        or not OPERATION_ID.fullmatch(request.operation_id)
        or not SELECTOR_ID.fullmatch(request.destination_provider)
        or not harness.model_id.fullmatch(request.destination_model)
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
    registry = checkpoint_registry(home)
    source_home = request.source_home
    shared_lineage = lineage_registry if lineage_registry is not None else default_registry()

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
    with exclusions.consulting(registry), exclusions.consulting(lineage_registry):
        exclusions.check(source_path)
        exclusions.check_session(harness.agent, request.source_id, registry)
        identity = Identity(harness.agent, request.source_id)
        data, seal = _read_sealed(source_path, request.source_sha256, harness)
        check_source_parents(harness.agent, request.source_id, data, registry=registry)
        try:
            projection = harness.project(request, data, identity)
        except (CheckpointRefusal, exclusions.SessionExcluded):
            raise
        except (ValueError, OverflowError, RecursionError) as exc:
            raise harness.refuse_history() from exc
        del data
        roots = NativeRoots(home, home, cwd, state / "config", state / "cache")
        adapters = AdapterRegistry()
        adapters.register(harness.adapter(request, projection))
        source_roots = NativeRoots(source_home, source_home, cwd, source_home, source_home)
        conversion = ConversionRequest(
            SourceRequest(identity, source_roots, str(source_path)),
            harness.agent,
            roots,
            fork=True,
        )

        def guard() -> None:
            if root_identities() != initial_roots:
                raise CheckpointRefusal("unsafe_path", "Handoff root changed before publication")
            _check_fork_exclusions(
                source_path, harness.agent, request.source_id, projection.source_parents, registry
            )
            _, current = _read_sealed(source_path, request.source_sha256, harness)
            if current != seal:
                raise CheckpointRefusal("source_changed", "Checkpoint changed before publication")

        mirror = LineageMirror(shared_lineage, LINEAGE_LOCK_TIMEOUT)
        return _publish_private(
            PrivateConversionService(
                adapters,
                runner,
                registry_path=registry,
                operations_path=journal,
                lineage_mirror=mirror,
            ),
            request,
            conversion,
            projection,
            guard,
            harness.unsupported_history,
        )
