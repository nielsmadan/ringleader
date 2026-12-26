from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from .. import registry
from .model import PreservationError
from .operations import (
    OPERATION_VERSION,
    Artifacts,
    DiscardRecord,
    Operation,
    OperationStore,
    Receipt,
    Step,
    digest,
    encode,
    fsync_directory,
    publisher_path,
)
from .service import ConversionService, OperationConflict, PreparedConversion


class OperationDiscarded(PreservationError):
    pass


class CleanupFailed(PreservationError):
    pass


class DiscardIncomplete(PreservationError):
    pass


UNREADABLE = (OSError, ValueError, RuntimeError, LookupError)


@runtime_checkable
class PrivateRegistration(Protocol):
    """A harness that also lists its sessions outside their files."""

    def is_published(self, receipt: Receipt) -> bool: ...


@dataclass(frozen=True)
class PrivatePublication:
    receipt: Receipt
    reused: bool


@dataclass(frozen=True)
class Discard:
    repeated: bool
    session_id: str | None = None
    native_path: str | None = None
    unverified_files: tuple[str, ...] = ()


def _load(store: OperationStore, operation_id: str) -> tuple[Operation, Receipt | None]:
    """The receipt is None while nothing was published; an interrupted rewrite may leave it stale."""
    try:
        operation = store.load(operation_id)
        started = operation.steps or operation.state == "complete" or store.has_copy(operation_id)
        return operation, store.receipt(operation) if started else None
    except FileNotFoundError as exc:
        raise OperationConflict("Operation ID has an incomplete journal") from exc


def _foreign(store: OperationStore, operation_id: str) -> str:
    """How an operation without a receipt stands; it cannot be continued on the private path."""
    start = "Operation ID belongs to another command or an earlier version, which cannot continue"
    look = "Look for it in the destination before you use a new operation ID"
    copies = (
        f"The conversation may also be in {store.directory(operation_id)} and in a file "
        f".ringleader-{operation_id}-*.pending in the destination"
    )
    try:
        operation = store.load(operation_id)
    except UNREADABLE:
        stand = f"its journal is unreadable, so its session may already exist. {look}"
        return f"{start}: {stand}. {copies}"
    session = operation.target.native_id
    if operation.state == "complete":
        stand = f"it published session {session}. Use a new operation ID for another one"
    elif any(
        step.name != "lineage" and not step.name.startswith("prepare:") for step in operation.steps
    ):
        stand = f"it was interrupted and session {session} may already exist. {look}"
    else:
        stand = f"it was interrupted before it published session {session}. Use a new operation ID"
    return f"{start}: {stand}. {copies}"


def _not_deleted(store: OperationStore, operation_id: str, error: OSError) -> str:
    reason = os.strerror(error.errno) if error.errno else type(error).__name__
    return (
        f"private copy in {store.directory(operation_id)} could not be deleted: {reason}. "
        "Fix access to that folder, then repeat this command"
    )


def _delete_copy(store: OperationStore, receipt: Receipt) -> None:
    try:
        store.delete_copy(receipt.operation_id)
    except OSError as exc:
        raise CleanupFailed(
            f"Session {receipt.session_id} exists at {receipt.native_path}, but its "
            f"{_not_deleted(store, receipt.operation_id, exc)} or run "
            "rl session fork-checkpoint-discard to delete the copy"
        ) from exc


def _matches(path: Path, step: Step | None) -> bool:
    if step is None or not step.inode or path.is_symlink() or not path.is_file():
        return False
    stat = path.stat()
    return (stat.st_dev, stat.st_ino) == (step.device, step.inode)


def _unchanged(operation: Operation, receipt: Receipt) -> bool:
    for index, item in enumerate(receipt.files):
        path = Path(receipt.destination_home) / item.relative_path
        if (
            path.parent.resolve() != path.parent
            or not _matches(path, operation.step(f"file:{index}"))
            or path.stat().st_size != item.size
        ):
            return False
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != item.sha256:
                return False
    return True


class PrivateConversionService(ConversionService):
    """Publishes a fork whose converted copy lives only until publication is confirmed."""

    def _failure(self, error: Exception) -> str:
        return type(error).__name__

    def _message_count(self, operation: Operation, artifacts: Artifacts) -> int:
        return self.store.receipt(operation).message_count

    def publish_private(
        self, prepared: PreparedConversion, receipt: Receipt, *, guard: Callable[[], None]
    ) -> PrivatePublication:
        artifacts = prepared.artifacts
        with self._lock():
            self._configuration(artifacts)
            guard()
            prior = self._stored(receipt.operation_id, artifacts)
            if prior is None:
                encoded = encode(artifacts)
                operation = Operation(
                    OPERATION_VERSION,
                    receipt.operation_id,
                    artifacts.key(),
                    digest(encoded),
                    prepared.source,
                    prepared.target,
                    datetime.now(UTC).isoformat(),
                    "prepared",
                    artifacts.registry_path,
                )
                self._point("before:create", operation)
                self.store.create_private(operation, receipt, encoded)
                self._point("after:create", operation)
                self._run(operation, artifacts, checked=True, probes=prepared.probes, explicit=True)
            else:
                operation, receipt = prior
                if operation.state != "complete":
                    self._recover(operation, receipt)
            self._finish(receipt)
            return PrivatePublication(receipt, prior is not None)

    def _stored(self, operation_id: str, requested: Artifacts) -> tuple[Operation, Receipt] | None:
        if not self.store.directory(operation_id).exists():
            return None
        if self.store.is_discarded(operation_id):
            raise OperationDiscarded("Operation ID was discarded; use a new operation ID")
        if not self.store.is_private(operation_id):
            raise OperationConflict(_foreign(self.store, operation_id))
        operation, receipt = _load(self.store, operation_id)
        if operation.key != requested.key() or operation.registry_path != requested.registry_path:
            raise OperationConflict("Operation ID is already bound to another fork")
        if receipt is None:
            return None
        if operation.state != "complete" and not self.store.has_copy(operation_id):
            raise OperationConflict("Operation ID has an incomplete journal")
        return operation, receipt

    def _recover(self, operation: Operation, receipt: Receipt) -> None:
        artifacts = self.store.artifacts(operation)
        files = artifacts.stage.files
        if [(item.relative_path, len(item.data), item.digest) for item in files] != [
            (item.relative_path, item.size, item.sha256) for item in receipt.files
        ]:
            raise OperationConflict("Operation ID has a receipt that does not match its copy")
        self._verify_explicit_files(operation, artifacts)
        self._verify_registration(operation, artifacts)
        self._run(operation, artifacts, reused=True, checked=True, explicit=True)

    def _verify_registration(self, operation: Operation, artifacts: Artifacts) -> None:
        registration = self.adapters.get(operation.target.agent).registration
        if registration is None:
            return
        step = operation.step("database")
        registered = step is not None and step.phase == "done"
        status = registration.registration_status(artifacts.stage.native())
        if status in ("archived", "conflict") or (registered and status == "absent"):
            raise OperationConflict("Existing fork is missing, changed, or retired")

    def _is_registered(self, operation: Operation, receipt: Receipt) -> bool:
        registration = self.adapters.get(operation.target.agent).registration
        return registration is None or (
            isinstance(registration, PrivateRegistration) and registration.is_published(receipt)
        )

    def _finish(self, receipt: Receipt) -> None:
        operation = self.store.load(receipt.operation_id)
        try:
            lifecycle, _ = registry.session_lifecycle(
                registry.load_registry(self.registry_path),
                operation.target.native_id,
                source=operation.target.agent,
            )
            published = (
                operation.state == "complete"
                and lifecycle == "active"
                and _unchanged(operation, receipt)
                and self._is_registered(operation, receipt)
            )
        finally:
            if operation.state == "complete":
                self._point("before:cleanup", operation)
                _delete_copy(self.store, receipt)
                self._point("after:cleanup", operation)
        if not published:
            raise OperationConflict("Existing fork is missing, changed, or retired")


def _discard_publishers(operation: Operation, receipt: Receipt) -> tuple[str, ...]:
    unverified = [path for path in operation.abandoned_private if Path(path).exists()]
    for index, item in enumerate(receipt.files):
        target = Path(receipt.destination_home) / item.relative_path
        publisher = publisher_path(operation, target, index)
        if target.parent.resolve() != target.parent:
            unverified.append(str(publisher))
        elif _matches(publisher, operation.step(f"prepare:{index}")):
            publisher.unlink()
            fsync_directory(publisher.parent)
        elif publisher.exists() or publisher.is_symlink():
            unverified.append(str(publisher))
    return tuple(unverified)


def _visible(operation: Operation, receipt: Receipt) -> bool:
    return operation.step("database") is not None or any(
        _matches(Path(receipt.destination_home) / item.relative_path, step)
        for index, item in enumerate(receipt.files)
        if (step := operation.step(f"file:{index}")) is not None
    )


def _begun(store: OperationStore, operation_id: str) -> tuple[Operation, Receipt] | None:
    if not (store.directory(operation_id) / "journal.json").exists():
        return None
    operation, receipt = _load(store, operation_id)
    return (operation, receipt) if receipt is not None else None


def _left_behind(store: OperationStore, operation_id: str) -> tuple[tuple[str, ...], ...]:
    """Private and published files that may belong to an operation with an unreadable journal."""
    try:
        receipt = store.read_receipt(operation_id)
    except UNREADABLE:
        path = store.directory(operation_id) / "receipt.json"
        return ((str(path),) if path.exists() else ()), ()
    targets = [Path(receipt.destination_home) / item.relative_path for item in receipt.files]
    private = {
        path
        for target in targets
        for path in target.parent.glob(f".ringleader-{operation_id}-*.pending")
    }
    published = {path for path in targets if path.exists() or path.is_symlink()}
    return tuple(map(str, sorted(private))), tuple(map(str, sorted(published)))


def _record(store: OperationStore, operation_id: str, *, finished: bool) -> None:
    now = datetime.now(UTC).isoformat()
    store.record_discard(DiscardRecord(OPERATION_VERSION, operation_id, now, finished))


def discard(store: OperationStore, operation_id: str) -> Discard | Receipt:
    with store.lock():
        if store.directory(operation_id).exists() and not store.is_private(operation_id):
            raise OperationConflict(
                f"Only a private checkpoint fork can be discarded. {_foreign(store, operation_id)}"
            )
        readable, begun = True, None
        try:
            begun = _begun(store, operation_id)
        except UNREADABLE:
            readable = False
        if begun is not None and begun[0].state == "complete":
            _delete_copy(store, begun[1])
            return begun[1]
        repeated = store.is_discarded(operation_id)
        if not repeated:
            _record(store, operation_id, finished=False)
        try:
            store.delete_copy(operation_id)
        except OSError as exc:
            raise DiscardIncomplete(
                f"The operation is blocked, but its {_not_deleted(store, operation_id, exc)}"
            ) from exc
        private: tuple[str, ...] = ()
        published: tuple[str, ...] = ()
        session: Receipt | None = None
        if not readable:
            private, published = _left_behind(store, operation_id)
        elif begun is not None:
            private = _discard_publishers(*begun)
            session = begun[1] if _visible(*begun) else None
        if not private:
            _record(store, operation_id, finished=True)
        return Discard(
            repeated,
            session.session_id if session else None,
            session.native_path if session else None,
            (*private, *published),
        )
