from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import exclusions, registry
from ..agents import session_lineage
from ..paths import conversion_operations_dir, default_registry
from .capabilities import (
    AdapterRegistry,
    NativeIndexIntent,
    NativeMetadata,
    NativeRoots,
    NativeStage,
    NativeWriter,
    Runner,
    RunRequest,
    RunResult,
    SourceRequest,
    TargetRequest,
)
from .compact import PORTABLE_TRANSFORM_VERSION, CompactReport, compact, portable
from .compare import Normalization, compare
from .model import Conversation, Identity, PreservationError
from .operations import (
    OPERATION_VERSION,
    Artifacts,
    Operation,
    OperationStore,
    Step,
    StoredRoots,
    StoredStage,
    UnreadableOperation,
    digest,
    durable_directory,
    encode,
    fsync_directory,
    publisher_path,
)
from .snapshot import (
    SourceParents,
    SourceSnapshot,
    TransformOptions,
    check_source_parents,
    read_source_parents,
)


@dataclass(frozen=True)
class ConversionRequest:
    source: SourceRequest
    target_agent: str
    target_roots: NativeRoots
    compact: bool = False
    fork: bool = False
    title: str | None = None
    workspace: Path | None = None

    def target_cwd(self, source_cwd: Path) -> Path:
        return self.workspace or source_cwd


@dataclass(frozen=True)
class ConversionResult:
    operation_id: str | None
    source: Identity
    target: Identity
    lifecycle: str
    source_ref: str
    reused: bool = False
    dry_run: bool = False
    report: CompactReport | None = None
    diagnostics: tuple[str, ...] = ()
    normalizations: tuple[str, ...] = ()


Probes = tuple[tuple[tuple[str, ...], RunResult], ...]


@dataclass(frozen=True)
class PreparedConversion:
    source: Identity
    target: Identity
    artifacts: Artifacts
    # prepare() read the stage back and probed the target; publish reuses both
    checked: bool = False
    probes: Probes = ()


class _Recording:
    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self.results: dict[tuple[str, ...], RunResult] = {}

    def run(self, request: RunRequest) -> RunResult:
        result = self.runner.run(request)
        self.results[request.argv] = result
        return result


class _Replay:
    # keyed by argv: each probe runs in its own scratch roots, so env and cwd always differ
    def __init__(self, runner: Runner, probes: Probes) -> None:
        self.runner = runner
        self.probes = dict(probes)

    def run(self, request: RunRequest) -> RunResult:
        if request.argv in self.probes:
            return self.probes[request.argv]
        return self.runner.run(request)


@dataclass(frozen=True)
class BatchResult:
    source: Identity
    result: ConversionResult | None = None
    error: str | None = None


def _applied(writer: NativeWriter, stage: NativeStage) -> tuple[Normalization, ...]:
    if stage.normalizations is None:
        # a journal written before normalizations were recorded predates today's
        # declared set; a writer that narrowed its set since then exposes the
        # wider, pre-recording one so a stage flattened at write time still compares
        legacy = getattr(writer, "legacy_normalizations", None)
        return legacy(stage.profile) if legacy is not None else writer.normalizations(stage.profile)
    return stage.normalizations


def _check_stage(expected: Conversation, writer: NativeWriter, stage: NativeStage) -> None:
    actual = writer.read_stage(stage)
    applied = _applied(writer, stage)
    if (
        stage.normalizations is not None
        and expected.checkpoints
        and not actual.checkpoints
        and all(item.kind != "flattened-checkpoint" for item in applied)
    ):
        raise PreservationError("Native stage dropped checkpoints without recording a flattening")
    compare(expected, actual, applied)


def _reuse_identity(artifacts: Artifacts) -> tuple[object, ...]:
    return (
        artifacts.snapshot.identity(artifacts.options),
        (artifacts.stage.roots.store, artifacts.stage.roots.cwd),
        artifacts.stage.profile,
        artifacts.conversation.title,
    )


RETIRED = frozenset({"archived", "deleted", "missing"})


class OperationConflict(PreservationError):
    pass


class TargetChanged(PreservationError):
    pass


@dataclass(frozen=True)
class LineageMirror:
    path: Path
    lock_timeout: float | None = None


class ConversionService:
    def __init__(
        self,
        adapters: AdapterRegistry,
        runner: Runner,
        *,
        registry_path: Path | None = None,
        operations_path: Path | None = None,
        lineage_mirror: LineageMirror | None = None,
        fault: Callable[[str, Operation], None] | None = None,
    ) -> None:
        self.adapters = adapters
        self.runner = runner
        self.registry_path = registry_path or default_registry()
        self.lineage_mirror = lineage_mirror
        self.store = OperationStore(operations_path or conversion_operations_dir())
        self.fault = fault

    def _lock(self) -> AbstractContextManager[None]:
        return self.store.lock()

    def _failure(self, error: Exception) -> str:
        return str(error)

    def _message_count(self, operation: Operation, artifacts: Artifacts) -> int:
        return len(artifacts.conversation.history)

    def _refuse_private(self, operation_id: str) -> None:
        if self.store.is_private(operation_id):
            raise PreservationError(
                "This is a private checkpoint fork; repeat rl session fork-checkpoint with the "
                "same operation ID, or run rl session fork-checkpoint-discard"
            )

    def _point(self, name: str, operation: Operation) -> None:
        if self.fault:
            self.fault(name, operation)

    def _save(self, operation: Operation, label: str) -> Operation:
        self._point(f"before:{label}", operation)
        self.store.save(operation)
        self._point(f"after:{label}", operation)
        return operation

    def _step(self, operation: Operation, step: Step) -> Operation:
        return self._save(operation.with_step(step), f"{step.name}:{step.phase}")

    def convert(self, request: ConversionRequest, *, dry_run: bool = False) -> ConversionResult:
        prepared = self.prepare(request)
        return self.preview(prepared) if dry_run else self.publish(prepared)

    def _source_snapshot(
        self,
        request: ConversionRequest,
        snapshot: SourceSnapshot | None,
        *,
        parents_checked: bool = False,
        source_parents: SourceParents | None = None,
        record_parents: bool = True,
    ) -> tuple[SourceRequest, SourceSnapshot, SourceParents]:
        exclusions.check_session(
            request.source.identity.agent, request.source.identity.native_id, self.registry_path
        )
        source = replace(request.source, roots=StoredRoots.capture(request.source.roots).native())
        if snapshot is None:
            snapshot = self.adapters.reader(source.identity.agent).snapshot(source)
        if snapshot.conversation.source != source.identity:
            raise PreservationError("Source snapshot identity disagrees with selection")
        active_exclusions = bool(exclusions.current(self.registry_path))
        if snapshot.files:
            if active_exclusions:
                parents = check_source_parents(
                    source.identity.agent,
                    source.identity.native_id,
                    snapshot.files[0].data,
                    registry=self.registry_path,
                )
            elif record_parents:
                parents = read_source_parents(
                    source.identity.agent,
                    source.identity.native_id,
                    snapshot.files[0].data,
                    strict=False,
                )
            else:
                parents = SourceParents()
        elif not parents_checked and active_exclusions:
            raise exclusions.SessionExcluded(
                f"{source.identity.agent}:{source.identity.native_id} "
                "could not be checked against the exclusion list"
            )
        else:
            parents = source_parents or SourceParents()
            if active_exclusions and (parents.ids or parents.paths):
                exclusions.check_parent(
                    source.identity.agent,
                    source.identity.native_id,
                    parent_ids=parents.ids,
                    parent_paths=parents.paths,
                    registry=self.registry_path,
                )
        return source, snapshot, parents

    def prepare(
        self,
        request: ConversionRequest,
        *,
        snapshot: SourceSnapshot | None = None,
        parents_checked: bool = False,
        source_parents: SourceParents | None = None,
    ) -> PreparedConversion:
        source, snapshot, parents = self._source_snapshot(
            request, snapshot, parents_checked=parents_checked, source_parents=source_parents
        )
        options = TransformOptions(
            compact=request.compact, portable_version=PORTABLE_TRANSFORM_VERSION
        )
        snapshot.identity(options)
        roots = StoredRoots.capture(
            replace(request.target_roots, cwd=request.target_cwd(source.roots.cwd))
        ).native()
        adapter = self.adapters.get(request.target_agent)
        writer = self.adapters.writer(adapter.agent)
        recording = _Recording(self.runner)
        compatibility = writer.inspect_target(roots, recording)
        profile = compatibility.require()
        original = portable(snapshot.conversation, adapter.agent)
        if request.title is not None:
            original = replace(original, title=request.title)
        transformed = compact(original) if options.compact else None
        conversation = transformed.conversation if transformed else original
        identity = (
            adapter.identity_allocator.allocate_identity()
            if adapter.identity_allocator
            else Identity(adapter.agent, str(uuid4()))
        )
        stage = writer.stage(
            conversation,
            TargetRequest(
                identity,
                roots,
                profile,
                conversation.title or "Imported session",
                compatibility.target_configuration,
                compatibility.runtime_version,
            ),
        )
        expected = replace(conversation, title=conversation.title or "Imported session")
        _check_stage(expected, writer, stage)
        self._metadata(stage, expected.title)
        if stage.identity != identity or stage.roots != roots or stage.profile != profile:
            raise PreservationError("Native stage disagrees with inspected target")
        if stage.schema_identity != compatibility.schema_identity:
            raise PreservationError("Native schema changed during staging")
        artifacts = Artifacts(
            OPERATION_VERSION,
            snapshot,
            expected,
            StoredStage.capture(stage),
            compatibility,
            adapter.index.index_intent(stage) if adapter.index else None,
            options,
            "fork" if request.fork else "convert",
            transformed.report if transformed else None,
            str(self.registry_path.resolve()),
            source_parents=parents.ids,
            source_parent_paths=parents.paths,
            source_parents_incomplete=parents.incomplete,
        )
        return PreparedConversion(
            source.identity,
            identity,
            artifacts,
            checked=True,
            probes=tuple(recording.results.items()),
        )

    def as_fork(self, prepared: PreparedConversion) -> PreparedConversion:
        return replace(prepared, artifacts=replace(prepared.artifacts, kind="fork"))

    def preview(self, prepared: PreparedConversion) -> ConversionResult:
        artifacts = prepared.artifacts
        diagnostics = (
            *artifacts.snapshot.warnings,
            *artifacts.compatibility.diagnostics,
            *artifacts.compatibility.warnings,
        )
        prior = None if artifacts.kind == "fork" else self._prior(artifacts.key())
        if prior is None:
            return ConversionResult(
                None,
                prepared.source,
                prepared.target,
                "preview",
                artifacts.stage.source_ref,
                dry_run=True,
                report=artifacts.report,
                diagnostics=diagnostics,
            )
        operation, prior_artifacts = prior
        self._check_registry(prior_artifacts)
        return ConversionResult(
            operation.id,
            operation.source,
            operation.target,
            self._prior_lifecycle(operation, prior_artifacts),
            prior_artifacts.stage.source_ref,
            reused=True,
            dry_run=True,
            report=prior_artifacts.report,
            diagnostics=diagnostics,
        )

    def publish(
        self,
        prepared: PreparedConversion,
        *,
        operation_id: str | None = None,
        guard: Callable[[], None] | None = None,
    ) -> ConversionResult:
        artifacts = prepared.artifacts
        reuse_key = artifacts.key()
        with self._lock():
            if operation_id is not None:
                if artifacts.kind != "fork":
                    raise PreservationError("An explicit operation ID requires a fork")
                self._configuration(artifacts)
            if guard is not None:
                guard()
            if operation_id is not None:
                prior_fork = self._explicit_fork(operation_id, artifacts)
                if prior_fork is not None:
                    return prior_fork
            elif artifacts.kind == "convert":
                prior = self._prior(reuse_key)
                if prior is not None:
                    return self._run(*prior, reused=True)
            encoded = encode(artifacts)
            operation = Operation(
                OPERATION_VERSION,
                operation_id or uuid4().hex,
                reuse_key,
                digest(encoded),
                prepared.source,
                prepared.target,
                datetime.now(UTC).isoformat(),
                "prepared",
                artifacts.registry_path,
            )
            self._point("before:create", operation)
            explicit = operation_id is not None
            create = self.store.create_explicit if explicit else self.store.create
            create(operation, encoded)
            self._point("after:create", operation)
            result = self._run(
                operation,
                artifacts,
                checked=prepared.checked,
                probes=prepared.probes,
                explicit=explicit,
            )
            if operation_id is not None:
                self._verify_explicit_files(self.store.load(operation_id), artifacts)
            return result

    def _explicit_fork(self, operation_id: str, requested: Artifacts) -> ConversionResult | None:
        if not self.store.directory(operation_id).exists():
            return None
        try:
            operation = self.store.load(operation_id)
            if operation.key != requested.key() or operation.state == "rolled_back":
                raise OperationConflict("Operation ID is already bound to another or retired fork")
            artifacts = self.store.artifacts(operation)
        except FileNotFoundError as exc:
            raise OperationConflict("Operation ID has an incomplete journal") from exc
        if (
            artifacts.kind != "fork"
            or artifacts.stage.roots != requested.stage.roots
            or artifacts.compatibility.runtime_version != requested.compatibility.runtime_version
        ):
            raise OperationConflict("Operation ID is already bound to another fork")
        self._verify_explicit_files(operation, artifacts)
        result = self._run(operation, artifacts, reused=True, explicit=True)
        if result.lifecycle != "active":
            raise OperationConflict("Existing fork is missing, changed, or retired")
        self._verify_explicit_files(self.store.load(operation_id), artifacts)
        return result

    def _verify_explicit_files(self, operation: Operation, artifacts: Artifacts) -> None:
        stage = artifacts.stage.native()
        for index, item in enumerate(stage.files):
            step = operation.step(f"file:{index}")
            if step is None:
                continue
            try:
                path = self._native_path(stage, item.relative_path)
                if step.phase == "intent" and not path.exists():
                    continue
                if not self._owned_file(path, step, item.data, exact=True):
                    raise OperationConflict("Existing fork is missing or changed")
            except (OSError, PreservationError) as exc:
                raise OperationConflict("Cannot verify the existing fork bytes") from exc

    def _prior(self, key: str) -> tuple[Operation, Artifacts] | None:
        for operation_id in self.store.matching(key=key):
            prior = self.store.load(operation_id)
            if prior.key == key and prior.state != "rolled_back":
                try:
                    prior_artifacts = self.store.artifacts(prior)
                except FileNotFoundError:
                    continue  # a concurrent publish wrote the journal but not artifacts.json yet
                if prior_artifacts.kind == "convert":
                    return prior, prior_artifacts
        return None

    def _prior_lifecycle(self, operation: Operation, artifacts: Artifacts) -> str:
        if operation.terminal_lifecycle:
            return operation.terminal_lifecycle
        lifecycle, _ = registry.session_lifecycle(
            registry.load_registry(self.registry_path),
            operation.target.native_id,
            source=operation.target.agent,
        )
        if lifecycle in ("archived", "deleted"):
            return lifecycle
        if operation.state != "complete":
            return "pending"
        return self._result(operation, artifacts, reused=True).lifecycle

    def reusable(
        self, request: ConversionRequest, *, snapshot: SourceSnapshot | None = None
    ) -> ConversionResult | None:
        source, snapshot, _ = self._source_snapshot(request, snapshot, record_parents=False)
        options = TransformOptions(
            compact=request.compact, portable_version=PORTABLE_TRANSFORM_VERSION
        )
        agent = self.adapters.get(request.target_agent).agent
        native_roots = replace(request.target_roots, cwd=request.target_cwd(source.roots.cwd))
        roots = StoredRoots.capture(native_roots)
        # a target that resumes only under its current configuration (Codex's provider) says so
        configured = getattr(self.adapters.writer(agent), "current_configuration", None)
        current = configured(native_roots) if configured else None
        wanted = (
            snapshot.identity(options),
            (roots.store, roots.cwd),
            self.adapters.writer(agent).profile,
            (request.title if request.title is not None else snapshot.conversation.title)
            or "Imported session",
        )
        candidates = sorted(
            (
                self.store.load(operation_id)
                for operation_id in self.store.matching(source=source.identity, target_agent=agent)
            ),
            key=lambda item: item.created_at,
            reverse=True,
        )
        forks: list[ConversionResult] = []
        for operation in candidates:
            if (
                operation.source != source.identity
                or operation.target.agent != agent
                or operation.state != "complete"
                or operation.registry_path != str(self.registry_path.resolve())
            ):
                continue
            try:
                artifacts = self.store.artifacts(operation)
            except FileNotFoundError:
                continue
            if _reuse_identity(artifacts) != wanted or (
                current is not None and artifacts.compatibility.target_configuration != current
            ):
                continue
            result = ConversionResult(
                operation.id,
                operation.source,
                operation.target,
                self._prior_lifecycle(operation, artifacts),
                artifacts.stage.source_ref,
                reused=True,
                report=artifacts.report,
                diagnostics=(
                    *snapshot.warnings,
                    *artifacts.compatibility.diagnostics,
                    *artifacts.compatibility.warnings,
                ),
                normalizations=tuple(item.kind for item in artifacts.stage.normalizations or ()),
            )
            if artifacts.kind == "fork":
                forks.append(result)
                continue
            if result.lifecycle not in RETIRED:
                return result
            # a fork made after this convert was retired replaces it for later resumes
            return next((item for item in forks if item.lifecycle not in RETIRED), result)
        return None

    def batch(
        self, requests: tuple[ConversionRequest, ...], *, dry_run: bool = False
    ) -> tuple[BatchResult, ...]:
        results = []
        for request in requests:
            try:
                results.append(
                    BatchResult(request.source.identity, self.convert(request, dry_run=dry_run))
                )
            except (OSError, ValueError, RuntimeError, TypeError, LookupError) as exc:
                results.append(BatchResult(request.source.identity, error=str(exc)))
        return tuple(results)

    def _check_registry(self, artifacts: Artifacts | Operation) -> None:
        if artifacts.registry_path != str(self.registry_path.resolve()):
            raise PreservationError(
                f"Conversion belongs to registry {artifacts.registry_path}; repeat with --registry {artifacts.registry_path}"
            )

    def _check_excluded(self, operation: Operation) -> None:
        reg = registry.load_registry(self.registry_path)
        for end in (operation.source, operation.target):
            exclusions.check_session(end.agent, end.native_id, self.registry_path)
            _, record = registry.session_lifecycle(reg, end.native_id, source=end.agent)
            if record is not None:
                exclusions.check_record(record, self.registry_path)

    def resume(self, operation_id: str) -> ConversionResult:
        with self._lock():
            self._refuse_private(operation_id)
            operation = self.store.load(operation_id)
            self._check_registry(operation)
            if operation.state == "rolled_back":
                raise PreservationError("Conversion was rolled back; start a new conversion")
            self._check_excluded(operation)
            artifacts = self.store.artifacts(operation)
            if artifacts.snapshot.files:
                check_source_parents(
                    operation.source.agent,
                    operation.source.native_id,
                    artifacts.snapshot.files[0].data,
                    registry=self.registry_path,
                )
            elif artifacts.source_parents or artifacts.source_parent_paths:
                exclusions.check_parent(
                    operation.source.agent,
                    operation.source.native_id,
                    parent_ids=artifacts.source_parents,
                    parent_paths=artifacts.source_parent_paths,
                    registry=self.registry_path,
                )
            return self._run(operation, artifacts, reused=True)

    def list_transactions(self) -> tuple[Operation | UnreadableOperation, ...]:
        return self.store.list_operations()

    def lineage(self, identity: Identity) -> tuple[dict[str, Any], ...]:
        return registry.conversion_lineage(
            registry.load_registry(self.registry_path), identity.native_id, source=identity.agent
        )

    def _metadata(self, stage: NativeStage, title: str | None) -> None:
        actual = self.adapters.writer(stage.identity.agent).stage_metadata(stage)
        if actual != NativeMetadata(stage.identity, str(stage.roots.cwd), title):
            raise PreservationError(
                "Native picker metadata does not preserve target identity, cwd and title"
            )

    def _configuration(self, artifacts: Artifacts, probes: Probes = ()) -> None:
        stage = artifacts.stage.native()
        current = self.adapters.writer(stage.identity.agent).inspect_target(
            stage.roots, _Replay(self.runner, probes)
        )
        if (current.require(), current.schema_identity, current.target_configuration) != (
            stage.profile,
            artifacts.compatibility.schema_identity,
            artifacts.compatibility.target_configuration,
        ):
            raise TargetChanged(
                "Target profile/schema/configuration changed; no further publication"
            )

    def _run(
        self,
        operation: Operation,
        artifacts: Artifacts,
        *,
        reused: bool = False,
        checked: bool = False,
        probes: Probes = (),
        explicit: bool = False,
    ) -> ConversionResult:
        self._check_registry(artifacts)
        try:
            return self._resume(
                operation,
                artifacts,
                reused=reused,
                checked=checked,
                probes=probes,
                explicit=explicit,
            )
        except (OSError, ValueError, RuntimeError, TypeError, LookupError) as exc:
            current = self.store.load(operation.id)
            self.store.save(replace(current, last_error=self._failure(exc)))
            raise

    def _resume(
        self,
        operation: Operation,
        artifacts: Artifacts,
        *,
        reused: bool = False,
        checked: bool = False,
        probes: Probes = (),
        explicit: bool = False,
    ) -> ConversionResult:
        lifecycle, record = registry.session_lifecycle(
            registry.load_registry(self.registry_path),
            operation.target.native_id,
            source=operation.target.agent,
        )
        if record is not None and not operation.steps:
            raise PreservationError("Registry target identity collision before publication")
        existing_lineage = session_lineage(record) if record is not None else None
        if existing_lineage is not None and existing_lineage.get("operationId") != operation.id:
            raise PreservationError("Registry target identity collision")
        if operation.state == "complete":
            return self._result(operation, artifacts, reused=reused)
        if operation.terminal_lifecycle or lifecycle in ("archived", "deleted"):
            operation = self._retire(operation, artifacts, lifecycle, record)
            return self._result(operation, artifacts, reused=reused)
        stage = artifacts.stage.native()
        registration = self.adapters.get(stage.identity.agent).registration
        if registration and registration.registration_status(stage) == "archived":
            operation = self._retire(operation, artifacts, "archived", record)
            return self._result(operation, artifacts, reused=reused)
        # the target's configuration and schema can still drift after prepare()
        self._configuration(artifacts, probes)
        if not checked:
            _check_stage(artifacts.conversation, self.adapters.writer(stage.identity.agent), stage)
            self._metadata(stage, artifacts.conversation.title)
        operation = self._lineage(operation, artifacts)
        operation = self._index(operation, stage, artifacts.index_intent, explicit=explicit)
        for index in range(len(stage.files)):
            operation = self._file(operation, stage, index, explicit=explicit)
        operation = self._database(operation, stage, explicit=explicit)
        operation = self._registry(operation, artifacts)
        operation = self._save(replace(operation, state="complete", last_error=None), "complete")
        return self._result(operation, artifacts, reused=reused)

    def _retire(
        self,
        operation: Operation,
        artifacts: Artifacts,
        lifecycle: str,
        record: dict[str, Any] | None,
    ) -> Operation:
        stage = artifacts.stage.native()
        if not operation.terminal_lifecycle:
            owned = (
                (session_lineage(record) or {}).get("operationId") == operation.id
                if record
                else False
            )
            registration = self.adapters.get(stage.identity.agent).registration
            if registration and registration.registration_status(stage) == "archived":
                owned = bool(operation.step("database") or operation.step("file:0"))
            if record is not None:
                archived_path = record.get("archivePath")
                original_path = (
                    record.get("originalPath")
                    or record.get("file")
                    or (record.get("thread") or {}).get("file")
                )
                for index, item in enumerate(stage.files):
                    step = operation.step(f"file:{index}")
                    same_path = (
                        original_path
                        and Path(original_path).resolve()
                        == (stage.roots.store / item.relative_path).resolve()
                    )
                    if (
                        same_path
                        and step
                        and (
                            step.phase == "done"
                            or (
                                archived_path
                                and self._owned_file(Path(archived_path), step, item.data)
                            )
                        )
                    ):
                        owned = True
            if not owned:
                raise PreservationError(
                    "Lifecycle target lacks durable publication ownership; inspect transaction"
                )
            if lifecycle not in ("archived", "deleted"):
                raise PreservationError("Unknown terminal conversion lifecycle")
            operation = self._save(
                replace(
                    operation,
                    terminal_lifecycle="archived" if lifecycle == "archived" else "deleted",
                ),
                "retire",
            )
        operation = self._registry(operation, artifacts, create_active=False)
        return self._save(replace(operation, state="complete", last_error=None), "complete")

    def _native_path(self, stage: NativeStage, relative: str) -> Path:
        path = stage.roots.store / relative
        if path.is_symlink() or path.parent.resolve() != path.parent:
            raise PreservationError("Native publication path changed or contains symlinks")
        return path

    def _index(
        self,
        operation: Operation,
        stage: NativeStage,
        intent: NativeIndexIntent | None,
        *,
        explicit: bool = False,
    ) -> Operation:
        index = self.adapters.get(stage.identity.agent).index
        if index is None and intent is None:
            return operation
        if index is None or intent is None or intent != index.index_intent(stage):
            raise PreservationError("Native index capability changed from durable intent")
        path = self._native_path(stage, intent.relative_path)
        data = path.read_bytes() if path.exists() else b""
        found = intent.data.rstrip(b"\n") in data.splitlines()
        step = operation.step("index")
        if step:
            if not found:
                # an explicit operation appends before anything else of the child is visible
                if not (explicit and step.phase == "intent"):
                    raise PreservationError(
                        "Name-index intent has missing evidence; inspect transaction, never reappend"
                    )
                index.append_index(stage)
            if step.phase == "intent":
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
                fsync_directory(path.parent)
                operation = self._step(operation, Step("index", "done"))
            return operation
        if found:
            raise PreservationError("Native name-index collision before publication")
        operation = self._step(operation, Step("index", "intent"))
        self._point("before:index:action", operation)
        index.append_index(stage)
        fsync_directory(path.parent)
        self._point("after:index:action", operation)
        return self._step(operation, Step("index", "done"))

    def _publisher(self, operation: Operation, target: Path, index: int) -> Path:
        return publisher_path(operation, target, index)

    def _prepare(self, operation: Operation, stage: NativeStage, index: int) -> Operation:
        item = stage.files[index]
        target = self._native_path(stage, item.relative_path)
        publisher = self._publisher(operation, target, index)
        name = f"prepare:{index}"
        previous = operation.step(name)
        if previous and previous.phase == "done":
            return operation
        if previous and (publisher.exists() or publisher.is_symlink()):
            if operation.step(f"file:{index}"):
                raise PreservationError(
                    "External file intent exists; private preparation cannot restart"
                )
            if (
                not previous.inode
                and not publisher.is_symlink()
                and publisher.read_bytes() == item.data
            ):
                with publisher.open("rb") as stream:
                    os.fsync(stream.fileno())
                    stat = os.fstat(stream.fileno())
                fsync_directory(publisher.parent)
                return self._step(
                    operation,
                    Step(name, "done", stat.st_dev, stat.st_ino, previous.publisher_token),
                )
            if not self._private_inode(publisher, previous):
                next_step = Step(name, "intent", publisher_token=uuid4().hex)
                operation = self._save(
                    replace(
                        operation.with_step(next_step),
                        abandoned_private=(*operation.abandoned_private, str(publisher)),
                    ),
                    f"{name}:abandon",
                )
                return self._prepare(operation, stage, index)
        if previous is None:
            operation = self._step(operation, Step(name, "intent"))
        self._point(f"before:{name}:action", operation)
        durable_directory(target.parent)
        flags = os.O_WRONLY if publisher.exists() else os.O_CREAT | os.O_EXCL | os.O_WRONLY
        descriptor = os.open(publisher, flags | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stat = os.fstat(stream.fileno())
            if stat.st_nlink != 1 or (
                flags == os.O_WRONLY
                and (
                    previous is None
                    or (stat.st_dev, stat.st_ino) != (previous.device, previous.inode)
                )
            ):
                raise PreservationError("Private publisher changed before opening")
            operation = self._save(
                operation.with_step(
                    Step(
                        name,
                        "intent",
                        stat.st_dev,
                        stat.st_ino,
                        previous.publisher_token if previous else "",
                    )
                ),
                f"{name}:owner",
            )
            stream.truncate()
            stream.write(item.data)
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(publisher.parent)
        self._point(f"after:{name}:action", operation)
        return self._step(
            operation,
            Step(
                name, "done", stat.st_dev, stat.st_ino, previous.publisher_token if previous else ""
            ),
        )

    def _private_inode(self, path: Path, step: Step) -> bool:
        if path.is_symlink() or not path.is_file():
            return False
        stat = path.stat()
        return (stat.st_dev, stat.st_ino, stat.st_nlink) == (step.device, step.inode, 1)

    def _owned_file(self, path: Path, step: Step, data: bytes, *, exact: bool = False) -> bool:
        if path.is_symlink() or not path.is_file():
            return False
        stat = path.stat()
        if (stat.st_dev, stat.st_ino) != (step.device, step.inode):
            return False
        with path.open("rb") as stream:
            return stream.read(len(data) + int(exact)) == data

    def _cleanup_publisher(
        self,
        operation: Operation,
        stage: NativeStage,
        index: int,
        *,
        abandon_unverified: bool = False,
    ) -> str | None:
        target = self._native_path(stage, stage.files[index].relative_path)
        publisher = self._publisher(operation, target, index)
        prepared = operation.step(f"prepare:{index}")
        if publisher.exists() or publisher.is_symlink():
            owned = prepared is not None and (
                self._private_inode(publisher, prepared)
                if abandon_unverified
                else self._owned_file(publisher, prepared, stage.files[index].data)
            )
            if not owned:
                if abandon_unverified:
                    return str(publisher)
                raise PreservationError("Private publisher changed; refusing cleanup")
            publisher.unlink()
            fsync_directory(publisher.parent)
        return None

    def _file(
        self, operation: Operation, stage: NativeStage, index: int, *, explicit: bool = False
    ) -> Operation:
        item = stage.files[index]
        target = self._native_path(stage, item.relative_path)
        operation = self._prepare(operation, stage, index)
        prepared = operation.step(f"prepare:{index}")
        assert prepared is not None
        publisher = self._publisher(operation, target, index)
        name = f"file:{index}"
        previous = operation.step(name)
        if previous:
            if (
                explicit
                and previous.phase == "intent"
                and not target.exists()
                and (previous.device, previous.inode) == (prepared.device, prepared.inode)
                and self._private_inode(publisher, prepared)
                and self._owned_file(publisher, prepared, item.data, exact=True)
            ):
                self._point(f"before:{name}:action", operation)
                os.link(publisher, target)
                self._point(f"after:{name}:action", operation)
            if not self._owned_file(target, prepared, item.data, exact=explicit):
                if explicit:
                    raise OperationConflict(
                        "Existing fork has no provable publisher or destination"
                    )
                raise PreservationError(
                    "Published target is missing, replaced or edited; inspect transaction, never recreate"
                )
            if previous.phase == "intent":
                fsync_directory(target.parent)
                operation = self._step(
                    operation, Step(name, "done", prepared.device, prepared.inode)
                )
        else:
            if not self._owned_file(publisher, prepared, item.data, exact=explicit):
                raise PreservationError("Private publisher is missing or changed")
            operation = self._step(operation, Step(name, "intent", prepared.device, prepared.inode))
            self._point(f"before:{name}:action", operation)
            os.link(publisher, target)
            fsync_directory(target.parent)
            self._point(f"after:{name}:action", operation)
            operation = self._step(operation, Step(name, "done", prepared.device, prepared.inode))
        self._cleanup_publisher(operation, stage, index)
        return operation

    def _database(
        self, operation: Operation, stage: NativeStage, *, explicit: bool = False
    ) -> Operation:
        registration = self.adapters.get(stage.identity.agent).registration
        if registration is None:
            return operation
        owned_files = bool(stage.files) and all(
            (step := operation.step(f"file:{index}")) is not None
            and step.phase == "done"
            and self._owned_file(self._native_path(stage, item.relative_path), step, item.data)
            for index, item in enumerate(stage.files)
        )
        previous = operation.step("database")
        if previous:
            status = registration.registration_status(stage)
            if explicit and previous.phase == "intent" and status == "absent" and owned_files:
                registration.register_stage(stage, recover=True)
                fsync_directory(stage.roots.store)
                status = registration.registration_status(stage)
            if status != "owned":
                raise PreservationError(
                    f"Database intent has {status} target; inspect transaction, never recreate"
                )
            if previous.phase == "intent":
                operation = self._step(operation, Step("database", "done"))
            return operation
        status = registration.registration_status(stage)
        if status != "absent" and not (status == "owned" and owned_files):
            raise PreservationError("Native database target identity collision")
        operation = self._step(operation, Step("database", "intent"))
        self._point("before:database:action", operation)
        if status == "absent":
            registration.register_stage(stage, recover=owned_files)
        fsync_directory(stage.roots.store)
        self._point("after:database:action", operation)
        return self._step(operation, Step("database", "done"))

    def _lineage_dict(
        self, operation: Operation, artifacts: Artifacts, profile_name: str
    ) -> dict[str, Any]:
        lineage: dict[str, Any] = {
            "operationId": operation.id,
            "kind": artifacts.kind,
            "source": {"agent": operation.source.agent, "nativeId": operation.source.native_id},
            "target": {"agent": operation.target.agent, "nativeId": operation.target.native_id},
            "snapshot": artifacts.snapshot.identity(artifacts.options),
            "branch": artifacts.snapshot.conversation.branch_id,
            "compact": artifacts.options.compact,
            "createdAt": operation.created_at,
            "profile": profile_name,
        }
        if artifacts.source_parents:
            lineage["sourceParents"] = [
                {"agent": operation.source.agent, "nativeId": pid}
                for pid in artifacts.source_parents
            ]
        if artifacts.source_parent_paths:
            lineage["sourceParentPaths"] = list(artifacts.source_parent_paths)
        if artifacts.source_parents_incomplete:
            lineage["sourceParentsIncomplete"] = True
        return lineage

    def _lineage(self, operation: Operation, artifacts: Artifacts) -> Operation:
        if (
            self.lineage_mirror is None
            or self.lineage_mirror.path.resolve() == self.registry_path.resolve()
        ):
            return operation
        lineage = self._lineage_dict(operation, artifacts, artifacts.stage.profile.name)

        def mutation(reg: dict[str, Any]) -> None:
            try:
                registry.record_conversion_lineage(reg, lineage)
            except ValueError as exc:
                raise OperationConflict(str(exc)) from exc

        previous = operation.step("lineage")
        # pre-upgrade journal past step 0, or already-completed lineage step: mirror without altering steps
        if (previous is None and operation.steps) or (previous and previous.phase == "done"):
            registry.mutate_registry(
                self.lineage_mirror.path, mutation, lock_timeout=self.lineage_mirror.lock_timeout
            )
            return operation
        if previous is None:
            operation = self._step(operation, Step("lineage", "intent"))
        self._point("before:lineage:action", operation)
        registry.mutate_registry(
            self.lineage_mirror.path, mutation, lock_timeout=self.lineage_mirror.lock_timeout
        )
        self._point("after:lineage:action", operation)
        return self._step(operation, Step("lineage", "done"))

    def _registry(
        self, operation: Operation, artifacts: Artifacts, *, create_active: bool = True
    ) -> Operation:
        previous = operation.step("registry")
        if previous and previous.phase == "done":
            return operation
        if previous is None:
            operation = self._step(operation, Step("registry", "intent"))
        stage = artifacts.stage.native()
        lineage = self._lineage_dict(operation, artifacts, stage.profile.name)

        metadata = {
            "source": operation.target.agent,
            "session_id": operation.target.native_id,
            "source_ref": operation.target.native_id,
            "file": str(stage.roots.store / stage.source_ref) if stage.files else None,
            "cwd": str(stage.roots.cwd),
            "mtime": operation.created_at,
            "custom_title": artifacts.conversation.title,
            "size_bytes": sum(len(item.data) for item in stage.files),
            "message_count": self._message_count(operation, artifacts),
        }

        def mutation(reg: dict[str, Any]) -> None:
            try:
                registry.register_conversion(
                    reg,
                    metadata,
                    lineage,
                    asdict(artifacts.stage.roots),
                    create_active=create_active,
                )
            except ValueError as exc:
                raise PreservationError(str(exc)) from exc

        self._point("before:registry:action", operation)
        registry.mutate_registry(self.registry_path, mutation)
        self._point("after:registry:action", operation)
        return self._step(operation, Step("registry", "done"))

    def _result(
        self, operation: Operation, artifacts: Artifacts, *, reused: bool
    ) -> ConversionResult:
        lifecycle, _ = registry.session_lifecycle(
            registry.load_registry(self.registry_path),
            operation.target.native_id,
            source=operation.target.agent,
        )
        stage = artifacts.stage.native()
        diagnostics = (
            *artifacts.snapshot.warnings,
            *artifacts.compatibility.diagnostics,
            *artifacts.compatibility.warnings,
        )
        if operation.abandoned_private:
            diagnostics += (
                "Unverified private artifacts retained: " + ", ".join(operation.abandoned_private),
            )
        if lifecycle not in ("archived", "deleted"):
            registration = self.adapters.get(operation.target.agent).registration
            registered = False
            if registration and (operation.step("database") or operation.terminal_lifecycle):
                status = registration.registration_status(stage)
                registered = status == "owned"
                if status != "owned":
                    lifecycle = {"absent": "missing", "archived": "archived"}.get(status, "changed")
            identified = registered and operation.state == "complete"
            for index, item in enumerate(stage.files) if lifecycle != "archived" else ():
                path = self._native_path(stage, item.relative_path)
                step = operation.step(f"file:{index}")
                if identified:
                    if not path.is_file():
                        lifecycle = "missing"
                elif step and not self._owned_file(path, step, item.data):
                    lifecycle = "changed" if path.exists() else "missing"
            if lifecycle == "missing":
                diagnostics += ("Existing conversion target is missing; it was not recreated",)
        return ConversionResult(
            operation.id,
            operation.source,
            operation.target,
            lifecycle,
            stage.source_ref,
            reused=reused,
            report=artifacts.report,
            diagnostics=diagnostics,
            normalizations=tuple(item.kind for item in artifacts.stage.normalizations or ()),
        )

    def rollback(self, operation_id: str) -> Operation:
        with self._lock():
            self._refuse_private(operation_id)
            operation = self.store.load(operation_id)
            self._check_registry(operation)
            if operation.state == "rolled_back":
                self.store.discard_artifacts(operation.id)
                return operation
            if any(
                step.name != "lineage" and not step.name.startswith("prepare:")
                for step in operation.steps
            ):
                raise PreservationError(
                    "External publication intent exists; rollback refused, use forward recovery"
                )
            abandoned = list(operation.abandoned_private)
            if operation.steps:
                artifacts = self.store.artifacts(operation)
                stage = artifacts.stage.native()
                for index in range(len(stage.files)):
                    path = self._cleanup_publisher(operation, stage, index, abandon_unverified=True)
                    if path:
                        abandoned.append(path)
            diagnostic = (
                "Unverified private artifacts retained: " + ", ".join(abandoned)
                if abandoned
                else None
            )
            operation = self._save(
                replace(
                    operation,
                    state="rolled_back",
                    last_error=diagnostic,
                    abandoned_private=tuple(abandoned),
                ),
                "rollback",
            )
            self.store.discard_artifacts(operation.id)
            return operation
