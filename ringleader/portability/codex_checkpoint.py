from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal, NamedTuple

from .. import exclusions
from ..paths import checkpoint_registry
from . import codex_history, codex_state, native
from .capabilities import (
    Adapter,
    Compatibility,
    NativeFile,
    NativeRoots,
    NativeStage,
    Runner,
    TargetRequest,
)
from .checkpoint import (
    CheckpointHarness,
    CheckpointRefusal,
    CheckpointRequest,
    CheckpointResult,
    PrivateProjection,
    hiding_content,
    publish_checkpoint,
)
from .codex import PROFILE, CodexAdapter, cli_version, registration_payload, rollout_ref
from .launch import ProbeRunner
from .model import (
    Conversation,
    Identity,
    Message,
    PreservationError,
    Provenance,
    Text,
    canonical_json,
)
from .operations import ContextCount, Receipt
from .snapshot import SourceSnapshot, codex_parents_from_rows
from .verification import TIERS, VerificationRecord, load_verified
from .verify.wrapper import with_wrapper_hint

AGENT = "codex"
MAX_BYTES = 128 * 1024 * 1024
UNSUPPORTED = "Expected a complete paginated Codex session that this version can convert"


@dataclass(frozen=True)
class CodexProjection(PrivateProjection):
    history: codex_history.History


def _messages(
    groups: Iterable[tuple[dict[str, Any], ...]], place: str, source: Identity
) -> tuple[Message, ...]:
    return tuple(
        Message(
            f"{place}:{index}",
            "assistant",
            tuple(Text(canonical_json(row)) for row in rows),
            Provenance("native", source, f"{place}:{index}"),
        )
        for index, rows in enumerate(groups)
    )


def _viewed(
    visible: tuple[dict[str, Any], ...],
    context: tuple[dict[str, Any], ...],
    source: Identity,
    title: str | None = None,
) -> Conversation:
    """What Codex shows and what the model gets, each row as its own canonical text."""
    return Conversation(
        source,
        source.native_id,
        _messages(codex_history.by_message(visible), "visible", source),
        _messages(((row,) for row in context), "context", source),
        title=title,
    )


def _check_rows(rows: list[dict[str, Any]], *, registry: Path | None = None) -> None:
    """The headers were checked before; a row can name a session that no header does."""
    excluded = exclusions.current(registry)
    if any(excluded.covers_session(AGENT, id_) for id_ in codex_history.threads_in_rows(rows)):
        raise exclusions.SessionExcluded("The copy holds rows of an excluded session")


def _project(request: CheckpointRequest, data: bytes, identity: Identity) -> CodexProjection:
    destination = codex_history.Destination(request.destination_provider, request.destination_model)
    with hiding_content("unsupported_history", UNSUPPORTED), _refusing():
        rows, offsets = codex_history.parse(data)
    _check_rows(rows, registry=checkpoint_registry(request.destination_home))
    with hiding_content("unsupported_history", UNSUPPORTED), _refusing():
        history = codex_history.read(rows, offsets, identity.native_id, destination)
        parents = codex_parents_from_rows(rows, identity.native_id, strict=False)
        return CodexProjection(
            SourceSnapshot(_viewed(history.visible, history.context, identity), (), PROFILE.name),
            history.omitted,
            tuple(ContextCount(name, count) for name, count in history.hidden),
            history,
            source_parents=parents,
        )


@contextmanager
def _refusing() -> Iterator[None]:
    try:
        yield
    except codex_history.Unfinished as exc:
        raise CheckpointRefusal(
            "unfinished_turn",
            f"The copy must end with the last row of a completed turn: {exc}",
        ) from None
    except codex_history.ForeignIdentity as exc:
        raise CheckpointRefusal("source_identity_mismatch", str(exc)) from None
    except codex_history.Unsupported as exc:
        raise CheckpointRefusal("unsupported_history", str(exc)) from None


@dataclass(frozen=True)
class Installation:
    executable: str
    identity: str
    seal: tuple[int, ...]


def executable_identity(executable: str) -> str:
    with Path(executable).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _seal(executable: str) -> tuple[int, ...]:
    info = Path(executable).stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _installed(executable: str | None = None) -> str | None:
    found = executable or shutil.which(AGENT)
    return str(Path(found).resolve()) if found else None


def installation(named: str | None = None) -> Installation | None:
    executable = _installed(named)
    if executable is None:
        return None
    seal = _seal(executable)
    return Installation(executable, executable_identity(executable), seal)


class ThreadRow(NamedTuple):
    """What Codex's index says of a session."""

    rollout_path: str
    cwd: str
    source: str
    created_at: int
    model: str | None
    provider: str | None
    archived: int

    def is_at(self, rollout_path: str, cwd: str) -> bool:
        return (Path(self.rollout_path).resolve(), Path(self.cwd).resolve()) == (
            Path(rollout_path).resolve(),
            Path(cwd).resolve(),
        )


class CheckpointWriter(CodexAdapter):
    def __init__(
        self,
        installed: Installation,
        records: tuple[VerificationRecord, ...],
        request: CheckpointRequest,
        projection: CodexProjection,
        named: str | None = None,
    ) -> None:
        super().__init__(installed.executable, records)
        self.installed = installed
        self.named = named
        self.schemas = frozenset(item.schema_identity for item in records if item.schema_identity)
        self.provider = request.destination_provider
        self.model = request.destination_model
        self.projection = projection

    def _require_unchanged(self) -> None:
        installed = self.installed
        if (
            _installed(self.named) != installed.executable
            or _seal(installed.executable) != installed.seal
        ):
            raise CheckpointRefusal(
                "writer_changed",
                with_wrapper_hint("The Codex installation changed", AGENT, installed.executable),
            )

    def inspect_target(self, roots: NativeRoots, runner: Runner) -> Compatibility:
        try:
            self._require_unchanged()
            result = native.probe_version(self.executable, AGENT, runner)
            output = result.stdout.decode(errors="replace").strip()
            if result.returncode != 0 or cli_version(output) not in self.versions:
                raise _unverified(self.installed.executable)
            try:
                schema = codex_state.inspect_database(roots, self.schemas)
            except (PreservationError, OSError, sqlite3.Error) as exc:
                raise CheckpointRefusal(
                    "unsupported_destination",
                    f"Initialize the destination CODEX_HOME with the installed Codex first: {exc}",
                ) from exc
            self._require_unchanged()
        except (OSError, subprocess.SubprocessError):
            raise CheckpointRefusal(
                "unsupported_writer",
                with_wrapper_hint(
                    "Could not check the installed Codex", AGENT, self.installed.executable
                ),
            ) from None
        return Compatibility(
            True,
            PROFILE,
            (),
            output,
            schema,
            (
                ("executable", self.installed.executable),
                ("installation", self.installed.identity),
                ("destination_provider", self.provider),
                ("destination_model", self.model),
            ),
        )

    def stage(self, conversation: Conversation, request: TargetRequest) -> NativeStage:
        if request.profile != PROFILE or request.identity.agent != AGENT:
            raise PreservationError("Unsupported Codex target profile")
        schema = codex_state.inspect_database(request.roots, self.schemas)
        now = datetime.now(UTC)
        history, thread = self.projection.history, request.identity.native_id
        version = cli_version(request.runtime_version or "")
        header = {
            "id": thread,
            "session_id": thread,
            "timestamp": now.isoformat(),
            "cwd": str(request.roots.cwd),
            "originator": "ringleader",
            "cli_version": version,
            "source": "cli",
            "model_provider": self.provider,
            "history_mode": "paginated",
            "ringleader_title": request.title,
        }
        if history.multi_agent_version is not None:
            header["multi_agent_version"] = history.multi_agent_version
        ref = rollout_ref(thread, now)
        payload = registration_payload(
            request,
            ref,
            now,
            self.provider,
            version,
            history.preview or request.title,
        ) | {"history_mode": "paginated", "model": self.model}
        data = native.jsonl(codex_history.written(history, header))
        return NativeStage(
            request.identity,
            PROFILE,
            request.roots,
            (NativeFile(ref, data, visibility=True),),
            ref,
            json.dumps(payload, separators=(",", ":")).encode(),
            schema,
            (),
        )

    def read_stage(self, stage: NativeStage) -> Conversation:
        """Read the finished file as Codex will, and hold it against the copy itself."""
        (transcript,) = stage.files
        history = self.projection.history
        with _refusing():
            rows, _ = codex_history.parse(transcript.data)
            context = codex_history.replay(rows)
            codex_history.check_replay(history.unfiltered, context, frozenset(history.omitted))
        source = self.projection.snapshot.conversation.source
        title = rows[0]["payload"]["ringleader_title"]
        return _viewed(codex_history.visible(rows), context, source, title)

    def is_published(self, receipt: Receipt) -> bool:
        home = Path(receipt.destination_home)
        roots = NativeRoots(home, home, Path(receipt.cwd), home, home)
        try:
            with closing(self._connect(roots, "ro")) as connection:
                row = self._row(connection, receipt.session_id)
        except sqlite3.Error as exc:
            raise PreservationError("Codex registration check failed") from exc
        return (
            row is not None
            and row.is_at(receipt.native_path, receipt.cwd)
            and (row.model, row.provider) == (self.model, self.provider)
            and not row.archived
        )

    def registration_status(
        self, stage: NativeStage
    ) -> Literal["absent", "owned", "archived", "conflict"]:
        try:
            status = super().registration_status(stage)
            if status != "owned":
                return status
            with closing(self._connect(stage.roots, "ro")) as connection:
                row = self._row(connection, stage.identity.native_id)
        except sqlite3.Error as exc:
            raise PreservationError(f"Codex registration check failed: {exc}") from exc
        if row is None or self._is_unclaimed(row, stage):
            return "absent"
        return "owned" if (row.model, row.provider) == (self.model, self.provider) else "conflict"

    def register_stage(self, stage: NativeStage, *, recover: bool = False) -> bool:
        inserted = super().register_stage(stage, recover=recover)
        # Codex may have indexed the published rollout itself between the two writes
        return self._claim(stage) or inserted

    def _connect(self, roots: NativeRoots, mode: str) -> sqlite3.Connection:
        path = codex_state.database_path(roots).resolve()
        return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)

    def _row(self, connection: sqlite3.Connection, thread: str) -> ThreadRow | None:
        codex_state.schema_identity(connection, self.schemas)
        found = connection.execute(
            "SELECT rollout_path,cwd,source,created_at,model,model_provider,archived"
            " FROM threads WHERE id=?",
            (thread,),
        ).fetchone()
        return None if found is None else ThreadRow(*found)

    def _is_unclaimed(self, row: ThreadRow, stage: NativeStage) -> bool:
        """A row Codex built from our untouched rollout, which carries no model."""
        payload = json.loads(stage.database_payload or "null")
        (transcript,) = stage.files
        path = stage.roots.store / stage.source_ref
        return (
            row.model is None
            and not row.archived
            and row.is_at(payload["rollout_path"], payload["cwd"])
            and (row.source, row.created_at, row.provider)
            == (payload["source"], payload["created_at"], self.provider)
            and path.is_file()
            and path.read_bytes() == transcript.data
        )

    def _claim(self, stage: NativeStage) -> bool:
        try:
            with closing(self._connect(stage.roots, "rw")) as connection:
                connection.execute("BEGIN IMMEDIATE")
                payload = json.loads(stage.database_payload or "null")
                thread = payload.pop("id")
                row = self._row(connection, thread)
                if row is None or not self._is_unclaimed(row, stage):
                    return False
                assignments = ",".join(f'"{column}"=?' for column in payload)
                connection.execute(
                    f"UPDATE threads SET {assignments} WHERE id=?",
                    (*payload.values(), thread),
                )
                connection.commit()
                return True
        except sqlite3.Error as exc:
            raise PreservationError(f"Codex registration failed: {exc}") from exc


def _unverified(executable: str | None = None) -> CheckpointRefusal:
    return CheckpointRefusal(
        "unsupported_writer",
        with_wrapper_hint(
            "The installed Codex has no passing fork check. Run "
            "rl doctor --verify-conversion codex --verified PATH, and again after every Codex update",
            AGENT,
            executable,
        ),
    )


def _adapter(
    request: CheckpointRequest, projection: CodexProjection, *, executable: str | None = None
) -> Adapter:
    try:
        installed = installation(executable)
        records = tuple(
            item
            for item in load_verified(request.verified)
            if installed is not None
            and (item.agent, item.tier) == (AGENT, TIERS[AGENT])
            and item.installation == installed.identity
            and item.schema_identity
        )
    except (OSError, PreservationError):
        raise CheckpointRefusal(
            "unsupported_writer",
            with_wrapper_hint(
                "Could not read the Codex installation or its verification",
                AGENT,
                executable or shutil.which(AGENT),
            ),
        ) from None
    if installed is None:
        raise CheckpointRefusal("unsupported_writer", "Codex is not on PATH")
    if not records:
        raise _unverified(installed.executable)
    writer = CheckpointWriter(installed, records, request, projection, executable)
    return Adapter(AGENT, writer, writer, registration=writer, index=writer)


HARNESS = CheckpointHarness(
    AGENT,
    "Codex",
    frozenset({".codex", "sessions", "archived_sessions"}),
    (
        "sessions",
        "session_index.jsonl",
        "state_5.sqlite",
        "state_5.sqlite-wal",
        "state_5.sqlite-shm",
    ),
    UNSUPPORTED,
    _project,
    _adapter,
    max_bytes=MAX_BYTES,
    source_mode=0o400,
)


def fork_checkpoint(
    request: CheckpointRequest,
    executable: str | None = None,
    *,
    lineage_registry: Path | None = None,
) -> CheckpointResult:
    if request.source_agent != AGENT:
        raise CheckpointRefusal("unsupported_harness", "Only Codex is supported")
    harness = replace(HARNESS, adapter=partial(_adapter, executable=executable))
    return publish_checkpoint(request, harness, ProbeRunner(), lineage_registry=lineage_registry)
