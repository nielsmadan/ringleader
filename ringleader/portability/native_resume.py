from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from .. import exclusions, naming, registry
from ..agents import display_agent
from . import native
from .adapters import builtin_adapters
from .capabilities import NeedsVerification, RunRequest
from .launch import ExecLauncher, ProbeRunner
from .model import Identity, PreservationError
from .operations import StoredRoots
from .selection import SelectedSession, native_roots, resolve, sessions, source_request
from .service import (
    RETIRED,
    ConversionRequest,
    ConversionResult,
    ConversionService,
    PreparedConversion,
)
from .snapshot import SourceSnapshot
from .verification import (
    HARNESS_VERSION,
    USER_OVERRIDE,
    VerificationRecord,
    harness_inputs,
    load_verified,
)
from .verify.workflow import HarnessFailed, Report, verify_and_record

Outcome = Literal["converted", "reused", "forked", "refused", "would-convert", "would-verify"]
_ERRORS = (OSError, ValueError, RuntimeError, TypeError, LookupError, AttributeError)
_EXCLUSION_ERRORS = (exclusions.SessionExcluded, exclusions.ExclusionError)
_REFUSALS = (PreservationError, OSError)
_UNKNOWN_VERSION = "(unknown version)"

type ConfirmUnverified = Callable[[str, str], bool]


@dataclass(frozen=True)
class _Ready:
    worker: ConversionService
    prepared: PreparedConversion
    overridden: bool = False


@dataclass(frozen=True)
class NativeResume:
    outcome: Outcome
    target: Identity | None
    launch: RunRequest | None
    reason: str | None
    warnings: tuple[str, ...] = ()
    version: str | None = None
    previous: str | None = None


class ConversionFailure(RuntimeError):
    pass


@dataclass(frozen=True)
class _Paths:
    registry: Path
    operations: Path
    verified: Path


def _service(paths: _Paths, extra: tuple[VerificationRecord, ...] = ()) -> ConversionService:
    return ConversionService(
        builtin_adapters((*load_verified(paths.verified), *extra)),
        ProbeRunner(),
        registry_path=paths.registry,
        operations_path=paths.operations,
    )


def _refused(reason: str) -> NativeResume:
    return NativeResume("refused", None, None, reason)


def _unexpected(target: str, error: Exception) -> ConversionFailure:
    return ConversionFailure(
        f"native conversion to {display_agent(target)} failed: {type(error).__name__}: {error}; "
        "nothing was published"
    )


def _recovery(paths: _Paths, operation_id: str) -> str:
    flags = (
        "--registry",
        str(paths.registry),
        "--operations",
        str(paths.operations),
        "--verified",
        str(paths.verified),
    )
    resume = shlex.join(("rl", "data", "transaction", "resume", operation_id, *flags))
    rollback = shlex.join(("rl", "data", "transaction", "rollback", operation_id, *flags))
    return f"transaction {operation_id}; finish it with `{resume}` or undo it with `{rollback}`"


def _failure(
    paths: _Paths,
    target: str,
    error: Exception,
    operation_id: str | None,
    *,
    overridden: bool = False,
) -> str:
    where = (
        _recovery(paths, operation_id)
        if operation_id
        else f"inspect `rl data transaction list --operations {shlex.quote(str(paths.operations))}`"
    )
    note = (
        "; this conversion skipped self-verification, so finishing it needs that agent "
        "verified first: roll it back, or rerun rl resume and convert anyway again"
        if overridden and operation_id
        else ""
    )
    return f"native conversion to {display_agent(target)} failed: {error}; {where}{note}"


def _operation_id(worker: ConversionService, key: str, before: frozenset[str]) -> str | None:
    try:
        operations = [worker.store.load(item) for item in worker.store.matching(key=key)]
    except _ERRORS:
        return None
    fresh = [item for item in operations if item.id not in before]
    chosen = sorted(fresh or operations, key=lambda item: item.created_at)
    return chosen[-1].id if chosen else None


def _installed_version(executable: str, agent: str) -> str:
    try:
        result = native.probe_version(executable, agent, ProbeRunner())
    except (OSError, subprocess.SubprocessError, KeyError):
        return _UNKNOWN_VERSION
    match = re.search(r"\d+(?:\.\d+)+", result.stdout.decode(errors="replace"))
    return match.group(0) if match else _UNKNOWN_VERSION


def _would_verify(worker: ConversionService, target: str) -> NativeResume:
    version = _installed_version(worker.adapters.verifier(target).executable, target)
    return NativeResume("would-verify", None, None, None, version=version)


def _request(  # noqa: PLR0913 -- one keyword per request field
    worker: ConversionService,
    source: SelectedSession,
    target: str,
    *,
    strict: bool,
    fork: bool = False,
    workspace: Path | None = None,
    title: str | None = None,
) -> ConversionRequest:
    return ConversionRequest(
        source_request(worker.adapters, source, strict=strict),
        target,
        worker.adapters.roots(target, source.cwd),
        fork=fork,
        title=title,
        workspace=workspace,
    )


type _RequestFor = Callable[[ConversionService], ConversionRequest]


def _prepare(
    worker: ConversionService,
    request: ConversionRequest,
    *,
    snapshot: SourceSnapshot | None = None,
) -> PreparedConversion:
    target = request.target_agent
    try:
        return (
            worker.prepare(request, snapshot=snapshot)
            if snapshot is not None
            else worker.prepare(request)
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionFailure(
            f"native conversion to {display_agent(target)} failed: {exc}; nothing was published"
        ) from exc


def _snapshot(
    worker: ConversionService, source: SelectedSession, target: str, *, strict: bool
) -> SourceSnapshot | NativeResume:
    def read() -> SourceSnapshot:
        request = source_request(worker.adapters, source, strict=strict)
        captured = replace(request, roots=StoredRoots.capture(request.roots).native())
        return worker.adapters.reader(captured.identity.agent).snapshot(captured)

    return _attempt(target, read)


def _resumable(
    worker: ConversionService,
    source: SelectedSession,
    target: str,
    *,
    strict: bool,
    title: str | None = None,
    snapshot: SourceSnapshot | None = None,
) -> ConversionResult | None:
    try:
        existing = worker.reusable(
            _request(worker, source, target, strict=strict, title=title), snapshot=snapshot
        )
    except _EXCLUSION_ERRORS:
        raise
    except _REFUSALS:
        return None
    except _ERRORS as exc:
        raise _unexpected(target, exc) from exc
    return existing if existing is not None and existing.lifecycle not in RETIRED else None


def _resume_existing(
    worker: ConversionService,
    paths: _Paths,
    source: SelectedSession,
    existing: ConversionResult,
    *,
    dry_run: bool,
) -> NativeResume:
    target = existing.target.agent
    if dry_run:
        planned = _attempt(
            target,
            lambda: worker.adapters.launcher(target).launch_request(
                existing.target, worker.adapters.roots(target, source.cwd)
            ),
        )
        if isinstance(planned, NativeResume):
            return planned
        return NativeResume("reused", existing.target, planned, None, existing.diagnostics)
    refusal = _attempt(target, lambda: _validate(worker, target, source.cwd))
    if isinstance(refusal, NativeResume):
        return refusal
    return NativeResume(
        "reused", existing.target, _launch(worker, existing, paths), None, existing.diagnostics
    )


def _validate(worker: ConversionService, target: str, cwd: Path) -> None:
    adapter = worker.adapters.get(target)
    allocator = adapter.identity_allocator
    probe = allocator.allocate_identity() if allocator else Identity(adapter.agent, str(uuid4()))
    roots = worker.adapters.roots(target, cwd)
    ExecLauncher().validate(worker.adapters.launcher(target).launch_request(probe, roots))


def _attempt[T](target: str, action: Callable[[], T]) -> T | NativeResume:
    try:
        return action()
    except (ConversionFailure, *_EXCLUSION_ERRORS):
        raise
    except _REFUSALS as exc:
        return _refused(str(exc))
    except _ERRORS as exc:
        raise _unexpected(target, exc) from exc


def _publish(
    worker: ConversionService,
    prepared: PreparedConversion,
    paths: _Paths,
    *,
    overridden: bool = False,
) -> ConversionResult:
    before = frozenset(worker.store.ids())
    try:
        return worker.publish(prepared)
    except (*_ERRORS, subprocess.SubprocessError) as exc:
        key = prepared.artifacts.key()
        target = prepared.target.agent
        operation = _operation_id(worker, key, before)
        raise ConversionFailure(
            _failure(paths, target, exc, operation, overridden=overridden)
        ) from exc


def _launch(worker: ConversionService, result: ConversionResult, paths: _Paths) -> RunRequest:
    try:
        created = resolve(
            sessions(registry.load_registry(paths.registry)),
            f"{result.target.agent}:{result.target.native_id}",
        )
        if created.lifecycle != "active":
            raise PreservationError(f"Converted session is {created.lifecycle}; cannot resume")
        roots = native_roots(worker.adapters, created, launch=True)
        return worker.adapters.launcher(created.identity.agent).launch_request(
            created.identity, roots
        )
    except _ERRORS as exc:
        raise ConversionFailure(
            _failure(paths, result.target.agent, exc, result.operation_id)
        ) from exc


def _preview(
    worker: ConversionService, source: SelectedSession, prepared: PreparedConversion, paths: _Paths
) -> NativeResume:
    before = frozenset(worker.store.ids())
    try:
        result = worker.preview(prepared)
    except _ERRORS as exc:
        key = prepared.artifacts.key()
        target = prepared.target.agent
        raise ConversionFailure(
            _failure(paths, target, exc, _operation_id(worker, key, before))
        ) from exc
    if not result.reused:
        return NativeResume("would-convert", None, None, None, result.diagnostics)
    if result.lifecycle in RETIRED:
        return NativeResume(
            "forked", None, None, None, result.diagnostics, previous=result.lifecycle
        )
    planned = worker.adapters.launcher(result.target.agent).launch_request(
        result.target, worker.adapters.roots(result.target.agent, source.cwd)
    )
    return NativeResume("reused", result.target, planned, None, result.diagnostics)


def _override_record(agent: str, version: str, now: datetime) -> VerificationRecord:
    return VerificationRecord(
        agent,
        version,
        HARNESS_VERSION[agent],
        USER_OVERRIDE,
        now.isoformat(timespec="seconds"),
        inputs=harness_inputs(agent),
    )


def _without_verification(  # noqa: PLR0913
    worker: ConversionService,
    request_for: _RequestFor,
    target: str,
    paths: _Paths,
    refusal: NativeResume,
    confirm: ConfirmUnverified | None,
    *,
    snapshot: SourceSnapshot | None = None,
) -> _Ready | NativeResume:
    # Codex and OpenCode register into the agent's own database, so they never skip verification
    if confirm is None or worker.adapters.get(target).registration is not None:
        return refusal
    version = _installed_version(worker.adapters.verifier(target).executable, target)
    if version == _UNKNOWN_VERSION or not confirm(target, version):
        return refusal

    def prepared() -> _Ready:
        fresh = _service(paths, (_override_record(target, version, datetime.now(UTC)),))
        return _Ready(
            fresh, _prepare(fresh, request_for(fresh), snapshot=snapshot), overridden=True
        )

    return _attempt(target, prepared)


def _prepare_or_verify(  # noqa: PLR0913
    worker: ConversionService,
    request_for: _RequestFor,
    target: str,
    paths: _Paths,
    *,
    dry_run: bool,
    allow_verify: bool,
    report: Report,
    confirm_unverified: ConfirmUnverified | None,
    snapshot: SourceSnapshot | None = None,
) -> _Ready | NativeResume:
    try:
        return _Ready(worker, _prepare(worker, request_for(worker), snapshot=snapshot))
    except NeedsVerification as exc:
        if dry_run:
            return _attempt(target, lambda: _would_verify(worker, target))
        if not allow_verify:
            return _refused(str(exc))
    except (ConversionFailure, *_EXCLUSION_ERRORS):
        raise
    except _REFUSALS as exc:
        return _refused(str(exc))
    except _ERRORS as exc:
        raise _unexpected(target, exc) from exc

    try:
        verify_and_record(worker.adapters, target, paths.verified, report)
    except HarnessFailed as exc:
        return _without_verification(
            worker,
            request_for,
            target,
            paths,
            _refused(str(exc)),
            confirm_unverified,
            snapshot=snapshot,
        )
    except _EXCLUSION_ERRORS:
        raise
    except (PreservationError, OSError) as exc:
        return _refused(str(exc))
    except _ERRORS as exc:
        raise _unexpected(target, exc) from exc

    def verified() -> _Ready:
        fresh = _service(paths)
        return _Ready(fresh, _prepare(fresh, request_for(fresh), snapshot=snapshot))

    return _attempt(target, verified)


def _worker(paths: _Paths, agent: str) -> tuple[ConversionService, str] | NativeResume:
    try:
        worker = _service(paths)
        return worker, worker.adapters.get(agent).agent
    except _EXCLUSION_ERRORS:
        raise
    except _REFUSALS as exc:
        return _refused(str(exc))
    except _ERRORS as exc:
        raise _unexpected(agent, exc) from exc


type _Published = tuple[ConversionService, PreparedConversion, ConversionResult]


def _publish_new(  # noqa: PLR0913
    worker: ConversionService,
    source: SelectedSession,
    request_for: _RequestFor,
    paths: _Paths,
    *,
    target: str,
    cwd: Path,
    dry_run: bool,
    allow_verify: bool,
    report: Report,
    confirm_unverified: ConfirmUnverified | None,
    snapshot: SourceSnapshot | None = None,
) -> _Published | NativeResume:
    ready = _prepare_or_verify(
        worker,
        request_for,
        target,
        paths,
        dry_run=dry_run,
        allow_verify=allow_verify,
        report=report,
        confirm_unverified=confirm_unverified,
        snapshot=snapshot,
    )
    if isinstance(ready, NativeResume):
        return ready
    worker, prepared = ready.worker, ready.prepared
    if dry_run:
        return _preview(worker, source, prepared, paths)
    refusal = _attempt(target, lambda: _validate(worker, target, cwd))
    if isinstance(refusal, NativeResume):
        return refusal
    return worker, prepared, _publish(worker, prepared, paths, overridden=ready.overridden)


def native_resume(  # noqa: PLR0913
    source: SelectedSession,
    target_agent: str,
    *,
    registry_path: Path,
    operations_path: Path,
    verified_path: Path,
    dry_run: bool,
    allow_verify: bool,
    report: Report,
    strict: bool = False,
    confirm_unverified: ConfirmUnverified | None = None,
) -> NativeResume:
    paths = _Paths(registry_path, operations_path, verified_path)
    started = _worker(paths, target_agent)
    if isinstance(started, NativeResume):
        return started
    worker, target = started
    snapshot = _snapshot(worker, source, target, strict=strict)
    if isinstance(snapshot, NativeResume):
        return snapshot
    title = naming.resumed_session_name(
        source.thread,
        source=source.identity.agent,
        target=target,
        transcript_title=snapshot.conversation.title,
    )
    existing = _resumable(worker, source, target, strict=strict, title=title, snapshot=snapshot)
    if existing is None and title is not None:
        existing = _resumable(worker, source, target, strict=strict, title=None, snapshot=snapshot)
    if existing is not None:
        return _resume_existing(worker, paths, source, existing, dry_run=dry_run)
    published = _publish_new(
        worker,
        source,
        lambda w: _request(w, source, target, strict=strict, title=title),
        paths,
        target=target,
        cwd=source.cwd,
        dry_run=dry_run,
        allow_verify=allow_verify,
        report=report,
        confirm_unverified=confirm_unverified,
        snapshot=snapshot,
    )
    if isinstance(published, NativeResume):
        return published
    worker, prepared, result = published
    outcome: Outcome = "reused" if result.reused else "converted"
    previous = None
    if result.reused and result.lifecycle in RETIRED:
        previous = result.lifecycle
        result, outcome = _publish(worker, worker.as_fork(prepared), paths), "forked"
    return NativeResume(
        outcome,
        result.target,
        _launch(worker, result, paths),
        None,
        result.diagnostics,
        previous=previous,
    )


def native_fork(  # noqa: PLR0913
    source: SelectedSession,
    *,
    workspace: Path,
    title: str | None,
    registry_path: Path,
    operations_path: Path,
    verified_path: Path,
    dry_run: bool,
    allow_verify: bool,
    report: Report,
    strict: bool = False,
    confirm_unverified: ConfirmUnverified | None = None,
) -> NativeResume:
    paths = _Paths(registry_path, operations_path, verified_path)
    started = _worker(paths, source.identity.agent)
    if isinstance(started, NativeResume):
        return started
    worker, target = started
    published = _publish_new(
        worker,
        source,
        lambda w: _request(
            w, source, target, strict=strict, fork=True, workspace=workspace, title=title
        ),
        paths,
        target=target,
        cwd=workspace,
        dry_run=dry_run,
        allow_verify=allow_verify,
        report=report,
        confirm_unverified=confirm_unverified,
    )
    if isinstance(published, NativeResume):
        return published
    worker, _, result = published
    return NativeResume(
        "forked",
        result.target,
        _launch(worker, result, paths),
        None,
        result.diagnostics,
    )
