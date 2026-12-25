from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

from . import codex_state, native
from .capabilities import (
    Adapter,
    Compatibility,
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
    Projection,
    publish_checkpoint,
)
from .codex import PROFILE, CodexAdapter, cli_version, read_rollout
from .launch import ProbeRunner
from .model import Conversation, Identity, PreservationError, Text
from .snapshot import SourceSnapshot
from .verification import TIERS, VerificationRecord, load_verified
from .verify.wrapper import with_wrapper_hint

TARGET_VERSION = "0.179.0"

ROW_FIELDS = {"timestamp", "ordinal", "type", "payload"}
META_REQUIRED = {
    "id",
    "session_id",
    "cli_version",
    "history_mode",
    "cwd",
    "timestamp",
    "source",
    "model_provider",
}
META_OPTIONAL = {
    "account_scoped",
    "base_instructions",
    "context_window",
    "git",
    "originator",
    "runtime_workspace_roots",
    "thread_source",
}
SOURCES = {"cli", "vscode", "exec"}
TURN_STARTED_FIELDS = {
    "type",
    "turn_id",
    "root_turn_id",
    "started_at",
    "turn_attribution",
    "model_context_window",
    "collaboration_mode_kind",
}
TURN_COMPLETE_FIELDS = {
    "type",
    "turn_id",
    "root_turn_id",
    "started_at",
    "completed_at",
    "duration_ms",
    "time_to_first_token_ms",
    "last_agent_message",
}
ITEM_EVENT_FIELDS = {"type", "thread_id", "turn_id", "item", "started_at_ms", "completed_at_ms"}
MESSAGE_FIELDS = {"type", "id", "role", "content", "internal_chat_message_metadata_passthrough"}
TOOL_DECLARATION_FIELDS = {"type", "id", "role", "tools"}
# harness-generated context the destination rebuilds for itself
CONTEXT_KINDS = {
    "developer": {
        "host_skills.instructions",
        "model.base_instructions",
        "multi_agent.mode_instructions",
        "multi_agent.role_instructions",
        "permissions.instructions",
        "tools.deferred_namespaces",
    },
    "user": {"agents_md.instructions", "environments.environment_context"},
}
BOOKKEEPING_ROWS = {
    "world_state": "world_state",
    "turn_context": "turn_context",
    "token_usage_record": "token_usage",
}
BOOKKEEPING_EVENTS = {"token_count": "token_usage", "thread_settings_applied": "thread_settings"}


def executable_identity(executable: str) -> str:
    with Path(executable).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _require(condition: object) -> None:
    if not condition:
        raise HARNESS.refuse_history()


def _record(value: Any) -> dict[str, Any]:
    _require(isinstance(value, dict))
    return dict(value)


def _list(value: Any) -> list[Any]:
    _require(isinstance(value, list) and value)
    return list(value)


def _nonempty(value: Any) -> str:
    _require(isinstance(value, str) and value)
    return str(value)


def _only_text(content: Any, kind: str, extra: dict[str, Any] | None = None) -> str:
    _require(isinstance(content, list) and len(content) == 1)
    block = _record(content[0])
    text = _nonempty(block.get("text"))
    _require(block == {"type": kind, "text": text, **(extra or {})})
    return text


def _message(payload: dict[str, Any], turn: str) -> tuple[str, str]:
    if payload.get("type") == "additional_tools":
        _require(set(payload) == TOOL_DECLARATION_FIELDS and payload["role"] == "developer")
        return "context", ""
    _require(set(payload) - {"phase"} == MESSAGE_FIELDS and payload["type"] == "message")
    passthrough = _record(payload["internal_chat_message_metadata_passthrough"])
    _require(passthrough.get("turn_id") == turn)
    kinds, content = _list(passthrough.get("content_item_kinds")), _list(payload["content"])
    _require(all(isinstance(kind, str) for kind in kinds))
    role, phase = payload["role"], payload.get("phase")
    if role == "assistant":
        _require(phase in (None, "final_answer"))
        return "answer", _only_text(content, "output_text")
    _require("phase" not in payload and isinstance(role, str) and role in CONTEXT_KINDS)
    if role == "user" and kinds == ["user.text"]:
        return "user", _only_text(content, "input_text")
    _require(set(kinds) <= CONTEXT_KINDS[role])
    _require(len(content) == len(kinds))
    _require(all(_record(block).get("type") == "input_text" for block in content))
    return "base_instructions" if "model.base_instructions" in kinds else "context", ""


def _item(payload: dict[str, Any], turn: str, thread: str) -> tuple[str, str]:
    _require(set(payload) <= ITEM_EVENT_FIELDS)
    _require(payload.get("turn_id") == turn and payload.get("thread_id") == thread)
    item = _record(payload.get("item"))
    if item.get("type") == "UserMessage":
        _require(set(item) <= {"type", "id", "client_id", "content"})
        return "user_item", _only_text(item.get("content"), "text", {"text_elements": []})
    _require(item.get("type") == "AgentMessage")
    _require(set(item) <= {"type", "id", "content", "phase", "delivery", "questions"})
    _require(item.get("phase") in (None, "final_answer"))
    _require(not item.get("delivery") and not item.get("questions"))
    return "answer_item", _only_text(item.get("content"), "Text")


def _completed(payload: dict[str, Any], seen: dict[str, str]) -> tuple[str, str]:
    _require(set(payload) <= TURN_COMPLETE_FIELDS)
    _require(set(seen) == {"user", "user_item", "answer", "answer_item"})
    _require(seen["user"] == seen["user_item"])
    _require(seen["answer"] == seen["answer_item"] == payload.get("last_agent_message"))
    return seen["user"], seen["answer"]


def _completed_turns(
    rows: list[dict[str, Any]], thread: str
) -> tuple[list[tuple[str, str]], set[str]]:
    turns: list[tuple[str, str]] = []
    omitted: set[str] = set()
    started: set[str] = set()
    turn: str | None = None
    seen: dict[str, str] = {}
    for row in rows:
        kind, payload = row["type"], _record(row["payload"])
        event = _nonempty(payload.get("type")) if kind == "event_msg" else None
        if event in BOOKKEEPING_EVENTS:
            _require(turn is not None or event == "thread_settings_applied")
            omitted.add(BOOKKEEPING_EVENTS[event])
        elif turn is None:
            _require(event == "task_started" and set(payload) <= TURN_STARTED_FIELDS)
            turn = _nonempty(payload.get("turn_id"))
            _require(turn not in started and payload.get("root_turn_id") in (None, turn))
            started.add(turn)
            seen = {}
        elif event == "task_complete":
            _require(payload.get("turn_id") == turn)
            turns.append(_completed(payload, seen))
            turn = None
        elif event == "item_completed":
            slot, text = _item(payload, turn, thread)
            # both item events follow the authored input they belong to
            _require(slot not in seen and "user" in seen)
            seen[slot] = text
        elif kind == "response_item":
            slot, text = _message(payload, turn)
            if slot in ("context", "base_instructions"):
                _require("user" not in seen)
                omitted.add("harness_context" if slot == "context" else slot)
            else:
                _require(slot not in seen and (slot == "user" or "user_item" in seen))
                seen[slot] = text
        else:
            _require(kind in BOOKKEEPING_ROWS)
            _require(kind != "turn_context" or payload.get("turn_id") == turn)
            omitted.add(BOOKKEEPING_ROWS[kind])
    _require(turn is None and turns)
    _require(rows[-1]["type"] == "event_msg" and rows[-1]["payload"]["type"] == "task_complete")
    return turns, omitted


def _rows(data: bytes) -> list[dict[str, Any]]:
    _require(data.endswith(b"\n") and all(line.strip() for line in data[:-1].split(b"\n")))
    rows = native.records(data)
    for ordinal, row in enumerate(rows):
        _require(set(row) - {"metadata"} == ROW_FIELDS)
        _require(type(row["ordinal"]) is int and row["ordinal"] == ordinal)
        _require(isinstance(row["type"], str) and isinstance(row["timestamp"], str))
        _require("metadata" not in row or row["type"] == "response_item")
    return rows


def _meta(row: dict[str, Any], identity: Identity) -> dict[str, Any]:
    meta = _record(row["payload"])
    if meta.get("id") != identity.native_id:
        raise CheckpointRefusal(
            "source_identity_mismatch", "Checkpoint header does not match the supplied source ID"
        )
    _require(row["type"] == "session_meta")
    _require(META_REQUIRED <= set(meta) <= META_REQUIRED | META_OPTIONAL)
    _require(meta["session_id"] == identity.native_id)
    _require(meta["cli_version"] == TARGET_VERSION and meta["history_mode"] == "paginated")
    _require(isinstance(meta["source"], str) and meta["source"] in SOURCES)
    _require(meta.get("thread_source") in (None, "user"))
    _require(all(isinstance(meta[key], str) for key in ("cwd", "timestamp", "model_provider")))
    base = meta.get("base_instructions")
    _require(base is None or isinstance(_record(base).get("text"), str))
    return meta


def _project(request: CheckpointRequest, data: bytes, identity: Identity) -> Projection:
    rows = _rows(data)
    meta = _meta(rows[0], identity)
    turns, omitted = _completed_turns(rows[1:], identity.native_id)
    if meta.get("base_instructions"):
        omitted.add("base_instructions")
    conversation = read_rollout(data, identity, strict=True)
    expected = [
        (role, (Text(text),))
        for user, answer in turns
        for role, text in (("user", user), ("assistant", answer))
    ]
    _require([(message.role, message.content) for message in conversation.history] == expected)
    snapshot = SourceSnapshot(
        replace(conversation, context=conversation.history),
        (),
        PROFILE.name,
        (
            ("detached-codex-checkpoint", str(request.source_home)),
            ("checkpoint-file", request.source_file),
            ("checkpoint-sha256", request.source_sha256),
        ),
    )
    return Projection(snapshot, tuple(sorted(omitted)))


class CheckpointWriter(CodexAdapter):
    def __init__(
        self, executable: str, record: VerificationRecord, request: CheckpointRequest
    ) -> None:
        super().__init__(executable, (record,))
        self.installation = record.installation
        self.schemas = frozenset({record.schema_identity or ""})
        self.provider = request.destination_provider
        self.model = request.destination_model

    def inspect_target(self, roots: NativeRoots, runner: Runner) -> Compatibility:
        try:
            if executable_identity(self.executable) != self.installation:
                raise CheckpointRefusal(
                    "unsupported_writer",
                    with_wrapper_hint(
                        "This Codex executable does not match the offline verification",
                        "codex",
                        self.executable,
                    ),
                )
            result = native.probe_version(self.executable, "codex", runner)
            output = result.stdout.decode(errors="replace").strip()
            if result.returncode != 0 or cli_version(output) != TARGET_VERSION:
                raise CheckpointRefusal(
                    "unsupported_writer",
                    with_wrapper_hint(
                        f"Requires an offline-verified Codex {TARGET_VERSION}",
                        "codex",
                        self.executable,
                    ),
                )
            try:
                schema = codex_state.inspect_database(roots, self.schemas)
            except (PreservationError, OSError, sqlite3.Error) as exc:
                raise CheckpointRefusal(
                    "unsupported_destination",
                    f"Initialize the destination CODEX_HOME with Codex {TARGET_VERSION} first: {exc}",
                ) from exc
            if executable_identity(self.executable) != self.installation:
                raise CheckpointRefusal(
                    "writer_changed", "Codex executable changed during verification"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise CheckpointRefusal(
                "unsupported_writer", "Could not verify the installed Codex writer"
            ) from exc
        return Compatibility(
            True,
            PROFILE,
            (),
            output,
            schema,
            (
                ("executable", self.executable),
                ("installation", self.installation or ""),
                ("model_provider", self.provider),
                ("destination_model", self.model),
            ),
        )

    def stage(self, conversation: Conversation, request: TargetRequest) -> NativeStage:
        stage = super().stage(conversation, request)
        payload = json.loads(stage.database_payload or "null")
        payload["model"] = self.model
        return replace(stage, database_payload=json.dumps(payload, separators=(",", ":")).encode())

    def registration_status(
        self, stage: NativeStage
    ) -> Literal["absent", "owned", "archived", "conflict"]:
        try:
            status = super().registration_status(stage)
            if status != "owned":
                return status
            with closing(self._connect(stage, "ro")) as connection:
                row = connection.execute(
                    "SELECT model,model_provider FROM threads WHERE id=?",
                    (stage.identity.native_id,),
                ).fetchone()
                if row is None or (row[0] is None and self._unclaimed(stage, connection)):
                    return "absent"
        except sqlite3.Error as exc:
            raise PreservationError(f"Codex registration check failed: {exc}") from exc
        return "owned" if row == (self.model, self.provider) else "conflict"

    def register_stage(self, stage: NativeStage, *, recover: bool = False) -> bool:
        if recover and self._claim(stage):
            return True
        inserted = super().register_stage(stage, recover=recover)
        # Codex may have indexed the published rollout itself between the two writes
        return self._claim(stage) or inserted

    def _connect(self, stage: NativeStage, mode: str) -> sqlite3.Connection:
        path = codex_state.database_path(stage.roots).resolve()
        return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)

    def _unclaimed(self, stage: NativeStage, connection: sqlite3.Connection) -> bool:
        """A row Codex built from our untouched rollout, which carries no model."""
        payload = json.loads(stage.database_payload or "null")
        transcript = next(item for item in stage.files if item.relative_path == stage.source_ref)
        row = connection.execute(
            "SELECT rollout_path,cwd,source,created_at,model,archived FROM threads WHERE id=?",
            (stage.identity.native_id,),
        ).fetchone()
        return (
            row is not None
            and row[4] is None
            and not row[5]
            and Path(row[0]).resolve() == Path(payload["rollout_path"]).resolve()
            and Path(row[1]).resolve() == Path(payload["cwd"]).resolve()
            and row[2:4] == (payload["source"], payload["created_at"])
            and (stage.roots.store / stage.source_ref).read_bytes() == transcript.data
        )

    def _claim(self, stage: NativeStage) -> bool:
        try:
            with closing(self._connect(stage, "rw")) as connection:
                connection.execute("BEGIN IMMEDIATE")
                codex_state.schema_identity(connection, self.schemas)
                if not self._unclaimed(stage, connection):
                    return False
                payload = json.loads(stage.database_payload or "null")
                thread = payload.pop("id")
                assignments = ",".join(f'"{column}"=?' for column in payload)
                connection.execute(
                    f"UPDATE threads SET {assignments} WHERE id=?",
                    (*payload.values(), thread),
                )
                connection.commit()
                return True
        except sqlite3.Error as exc:
            raise PreservationError(f"Codex registration failed: {exc}") from exc


def _adapter(
    request: CheckpointRequest, _: Projection, *, executable: str | None = None
) -> Adapter:
    try:
        records = tuple(
            item
            for item in load_verified(request.verified)
            if (item.agent, item.version, item.tier) == ("codex", TARGET_VERSION, TIERS["codex"])
            and item.installation
            and item.schema_identity
        )
    except PreservationError as exc:
        raise CheckpointRefusal("unsupported_writer", "Invalid Codex verification record") from exc
    found = executable or shutil.which("codex")
    if not records or not found:
        raise CheckpointRefusal(
            "unsupported_writer",
            with_wrapper_hint(
                f"Run rl doctor --verify-conversion codex --verified PATH with Codex {TARGET_VERSION} on PATH",
                "codex",
                found,
            ),
        )
    writer = CheckpointWriter(str(Path(found).resolve()), records[0], request)
    return Adapter("codex", writer, writer, writer, writer, writer)


HARNESS: CheckpointHarness[Projection] = CheckpointHarness(
    "codex",
    "Codex",
    frozenset({".codex", "sessions", "archived_sessions"}),
    (
        "sessions",
        "session_index.jsonl",
        "state_5.sqlite",
        "state_5.sqlite-wal",
        "state_5.sqlite-shm",
    ),
    "Expected a complete paginated Codex prefix of completed one-question, one-answer text turns",
    _project,
    _adapter,
)


def fork_checkpoint(request: CheckpointRequest, executable: str | None = None) -> CheckpointResult:
    if request.source_agent != "codex":
        raise CheckpointRefusal("unsupported_harness", "Only Codex is supported")
    harness = replace(HARNESS, adapter=partial(_adapter, executable=executable))
    return publish_checkpoint(request, harness, ProbeRunner())
