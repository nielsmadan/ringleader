from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import native
from .capabilities import (
    Adapter,
    Compatibility,
    NativeRoots,
    NativeStage,
    Runner,
    TargetRequest,
)
from .checkpoint import (
    SELECTOR_ID,
    CheckpointHarness,
    CheckpointRefusal,
    CheckpointRequest,
    CheckpointResult,
    Projection,
    publish_checkpoint,
)
from .launch import ProbeRunner
from .model import Conversation, Identity, PreservationError
from .pi import PROFILE, SESSION_VERSION, PiAdapter, read
from .snapshot import SourceSnapshot
from .verification import TIERS, VerificationRecord, load_verified
from .verify.common import VerificationFailed
from .verify.pi import installation_identity
from .verify.wrapper import with_wrapper_hint

TARGET_VERSION = "1.11.0"
MAX_TIMESTAMP_MS = 253_402_300_799_999
ENTRY_ID = re.compile(r"[0-9a-f]{8}")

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


@dataclass(frozen=True)
class AssistantOrigin:
    api: str
    provider: str
    model: str


@dataclass(frozen=True)
class CheckpointProjection(Projection):
    assistant_origins: tuple[AssistantOrigin, ...]


def _unsupported() -> CheckpointRefusal:
    return HARNESS.refuse_history()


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
                    with_wrapper_hint(
                        "This Pi installation does not match the offline verification",
                        "pi",
                        self.executable,
                    ),
                )
            result = super().inspect_target(roots, runner)
            if result.runtime_version != TARGET_VERSION or not result.supported:
                raise CheckpointRefusal(
                    "unsupported_writer",
                    with_wrapper_hint(
                        "Requires an offline-verified Pi 1.11.0 writer", "pi", self.executable
                    ),
                )
            if installation_identity(self.executable) != initial:
                raise CheckpointRefusal(
                    "writer_changed",
                    with_wrapper_hint(
                        "Pi installation changed during verification", "pi", self.executable
                    ),
                )
        except (OSError, subprocess.SubprocessError, VerificationFailed) as exc:
            raise CheckpointRefusal(
                "unsupported_writer",
                with_wrapper_hint(
                    "Could not verify the installed Pi writer", "pi", self.executable
                ),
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
            with_wrapper_hint(
                "Run rl doctor --verify-conversion pi --verified PATH with Pi 1.11.0 on PATH",
                "pi",
                executable,
            ),
        )
    return CheckpointWriter(str(Path(executable).resolve()), records, request, projection)


def _adapter(request: CheckpointRequest, projection: CheckpointProjection) -> Adapter:
    writer = _writer(request, projection)
    return Adapter("pi", writer, writer)


HARNESS = CheckpointHarness(
    "pi",
    "Pi",
    frozenset({".pi", "sessions"}),
    ("sessions",),
    "Expected one Pi v3 branch of completed user/assistant text turns",
    _snapshot,
    _adapter,
)


def fork_checkpoint(request: CheckpointRequest) -> CheckpointResult:
    if request.source_agent != "pi":
        raise CheckpointRefusal("unsupported_harness", "Only Pi is supported")
    return publish_checkpoint(request, HARNESS, ProbeRunner())
