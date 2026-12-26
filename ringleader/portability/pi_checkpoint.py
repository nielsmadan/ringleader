from __future__ import annotations

import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import native, pi_history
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
    PrivateProjection,
    hiding_content,
    publish_checkpoint,
)
from .compare import attachment_ids, flattened, model_view
from .launch import ProbeRunner
from .model import Checkpoint, Conversation, Identity, PreservationError
from .operations import ContextCount, digest, encode
from .pi import PROFILE, PiAdapter, read_rows
from .snapshot import SourceSnapshot, pi_parents_from_rows
from .verification import TIERS, VerificationRecord, load_verified
from .verify.wrapper import with_wrapper_hint

AGENT = "pi"
MAX_BYTES = 128 * 1024 * 1024
UNSUPPORTED = "Expected a complete Pi session that this version can convert"
UNRECOGNIZED = "unrecognized"
KIND = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class AssistantOrigin:
    api: str
    provider: str
    model: str


@dataclass(frozen=True)
class CustomKind:
    name: str
    shown: bool


@dataclass(frozen=True)
class PiProjection(PrivateProjection):
    origins: dict[str, AssistantOrigin]
    customs: dict[str, CustomKind]


def _refuse_unfinished(problem: str) -> CheckpointRefusal:
    return CheckpointRefusal(
        "unfinished_turn",
        f"The copy must end with the last row of a completed turn: {problem}",
    )


def _origins(path: list[dict[str, Any]]) -> dict[str, AssistantOrigin]:
    return {
        row["id"]: AssistantOrigin(
            *(native.string(message.get(field), field) for field in ("api", "provider", "model"))
        )
        for row in path
        if (message := pi_history.message_of(row)) is not None
        and message.get("role") == "assistant"
        and message.get("stopReason") not in pi_history.FAILED
    }


def _customs(path: list[dict[str, Any]]) -> dict[str, CustomKind]:
    return {
        row["id"]: CustomKind(name, pi_history.is_shown(row))
        for row in path
        if (name := pi_history.custom_type(row)) is not None
    }


def _hidden(conversation: Conversation, customs: dict[str, CustomKind]) -> tuple[ContextCount, ...]:
    names = [
        custom.name if KIND.fullmatch(custom.name) else UNRECOGNIZED
        for message in conversation.context
        if (custom := customs.get(message.id)) is not None and not custom.shown
    ]
    return tuple(
        ContextCount(f"custom_message:{name}", count)
        for name, count in sorted(Counter(names).items())
    )


def _expressible(checkpoint: Checkpoint, positions: dict[str, int]) -> bool:
    retained = [positions[key] for key in checkpoint.retained_message_ids]
    end = positions[checkpoint.after_message_id] + 1
    return (
        checkpoint.retained_context is None
        and checkpoint.following_context is None
        and retained == list(range(end - len(retained), end))
    )


def _viewed(conversation: Conversation) -> Conversation:
    """The history as the model sees it, without images that an edit took out."""
    viewed = model_view(conversation, hides=False)
    used = attachment_ids(viewed.history)
    kept = tuple(item for item in viewed.attachments if item.id in used)
    return replace(viewed, attachments=kept)


def _expressed(conversation: Conversation) -> Conversation:
    """The conversation with only checkpoints that a Pi file can hold; Pi reads the last one only."""
    if not conversation.checkpoints:
        return _viewed(conversation)
    positions = {message.id: index for index, message in enumerate(conversation.history)}
    *older, latest = conversation.checkpoints
    if not _expressible(latest, positions):
        return flattened(conversation)
    kept = tuple(item for item in older if _expressible(item, positions))
    return replace(conversation, checkpoints=(*kept, latest))


def _reduced(before: Conversation, after: Conversation) -> Iterator[str]:
    if len(after.checkpoints) < len(before.checkpoints):
        yield "superseded_summaries"
    if before.checkpoints and not after.checkpoints:
        yield "summarized_history"


def _project(request: CheckpointRequest, data: bytes, identity: Identity) -> PiProjection:
    with hiding_content("unsupported_history", UNSUPPORTED):
        rows = native.records(data)
        header = rows[0]
        if header.get("type") == "session" and header.get("id") != identity.native_id:
            raise CheckpointRefusal(
                "source_identity_mismatch", "The copy does not belong to the supplied session UUID"
            )
        if not data.endswith(b"\n"):
            raise _refuse_unfinished("its last row is cut off")
        if len(rows) == 1:
            raise _refuse_unfinished("it holds no answer")
        path = native.chain(rows[1:], "id", "parentId", None)
        problem = pi_history.unfinished(path)
        if problem is not None:
            raise _refuse_unfinished(problem)
        start = {key: value for key, value in header.items() if key != "ringleaderSession"}
        original = read_rows([start, *pi_history.readable(path)], identity)
        conversation = _expressed(original)
        customs = _customs(path)
        omitted = {
            "system_prompt",
            *pi_history.omitted(header, rows[1:], path),
            *_reduced(original, conversation),
        }
        parents = pi_parents_from_rows(rows, identity.native_id, strict=False)
        return PiProjection(
            SourceSnapshot(conversation, (), PROFILE.name),
            tuple(sorted(omitted)),
            _hidden(conversation, customs),
            _origins(path),
            customs,
            source_parents=parents,
        )


def session_module(executable: str) -> Path:
    path = Path(executable).resolve()
    package_name = "@earendil-works/pi-coding-agent"
    candidates = (
        *(parent for parent in path.parents if parent.as_posix().endswith(f"/{package_name}")),
        path.parent.parent / "node_modules" / package_name,
        path.parent.parent / package_name,
    )
    for package in candidates:
        module = package / "dist/core/session-manager.js"
        if module.is_file():
            return module.resolve()
    raise PreservationError(f"No Pi session-manager module beside {executable}")


def installation_files(executable: str) -> tuple[Path, ...]:
    module = session_module(executable)
    package = module.parents[2]
    return (
        Path(executable),
        module,
        package / "package.json",
        module.with_name("messages.js"),
        *sorted((package / "dist/bundle").rglob("*.js")),
    )


def installation_identity(executable: str) -> str:
    files = installation_files(executable)
    return digest(encode(tuple(digest(path.read_bytes()) for path in files)))


@dataclass(frozen=True)
class Installation:
    executable: str
    identity: str
    seal: tuple[tuple[int, ...], ...]


def _installed(executable: str | None = None) -> str | None:
    found = executable or shutil.which("pi")
    return str(Path(found).resolve()) if found else None


def _seal(executable: str) -> tuple[tuple[int, ...], ...]:
    return tuple(
        (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        for path in installation_files(executable)
        for info in (path.stat(),)
    )


def installation(named: str | None = None) -> Installation | None:
    executable = _installed(named)
    if executable is None:
        return None
    seal = _seal(executable)
    return Installation(executable, installation_identity(executable), seal)


def _displayed(row: dict[str, Any], shown: bool) -> dict[str, Any]:
    annotations = row["ringleader"]
    provenance = annotations["provenance"]
    prefix, _, _ = provenance["evidence"].rpartition(";")
    evidence = f"{prefix};display={shown}"
    return {
        **row,
        "display": shown,
        "ringleader": {**annotations, "provenance": {**provenance, "evidence": evidence}},
    }


def _published_row(row: dict[str, Any], projection: PiProjection) -> dict[str, Any]:
    if row["type"] != "message":
        return row
    message = {**row["message"], "timestamp": round(row["message"]["timestamp"])}
    key = row["ringleader"]["provenance"]["locator"]
    if message["role"] == "assistant":
        origin = projection.origins[key]
        message |= {"api": origin.api, "provider": origin.provider, "model": origin.model}
    custom = projection.customs.get(key)
    # Pi's own result for an open call carries the locator of the row that came next
    if custom is None or message["role"] == "toolResult":
        return {**row, "message": message}
    entry = {name: value for name, value in row.items() if name != "message"}
    entry |= {
        "type": "custom_message",
        "customType": custom.name,
        "content": message["content"],
    }
    return _displayed(entry, custom.shown)


class CheckpointWriter(PiAdapter):
    def __init__(
        self,
        installed: Installation,
        records: tuple[VerificationRecord, ...],
        request: CheckpointRequest,
        projection: PiProjection,
        named: str | None = None,
    ) -> None:
        super().__init__(installed.executable, records)
        self.installed = installed
        self.named = named
        self.provider = request.destination_provider
        self.model = request.destination_model
        self.projection = projection

    def stage(self, conversation: Conversation, request: TargetRequest) -> NativeStage:
        stage = super().stage(conversation, request)
        if any(item.kind == "flattened-checkpoint" for item in stage.normalizations or ()):
            raise PreservationError("Pi staged fork reduced its history without naming it")
        (transcript,) = stage.files
        rows = [_published_row(row, self.projection) for row in native.records(transcript.data)]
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

    def read_stage(self, stage: NativeStage) -> Conversation:
        (transcript,) = stage.files
        rows = [
            _displayed(row, True) if row["type"] == "custom_message" else row
            for row in native.records(transcript.data)
        ]
        return read_rows(rows, stage.identity)

    def _require_unchanged(self) -> None:
        installed = self.installed
        if (
            _installed(self.named) != installed.executable
            or _seal(installed.executable) != installed.seal
        ):
            raise CheckpointRefusal(
                "writer_changed",
                with_wrapper_hint("The Pi installation changed", AGENT, installed.executable),
            )

    def inspect_target(self, roots: NativeRoots, runner: Runner) -> Compatibility:
        try:
            self._require_unchanged()
            result = super().inspect_target(roots, runner)
            self._require_unchanged()
        except CheckpointRefusal:
            raise
        except (OSError, subprocess.SubprocessError, PreservationError):
            raise CheckpointRefusal(
                "unsupported_writer",
                with_wrapper_hint(
                    "Could not check the installed Pi", AGENT, self.installed.executable
                ),
            ) from None
        if not result.supported or result.runtime_version not in self.verified:
            raise _unverified(self.installed.executable)
        return replace(
            result,
            target_configuration=(
                ("executable", self.installed.executable),
                ("installation", self.installed.identity),
                ("destination_provider", self.provider),
                ("destination_model", self.model),
            ),
        )


def _unverified(executable: str | None = None) -> CheckpointRefusal:
    return CheckpointRefusal(
        "unsupported_writer",
        with_wrapper_hint(
            "The installed Pi has no passing fork check. Run "
            "rl doctor --verify-conversion pi --verified PATH, and again after every Pi update",
            AGENT,
            executable,
        ),
    )


def _adapter(
    request: CheckpointRequest, projection: PiProjection, *, executable: str | None = None
) -> Adapter:
    try:
        installed = installation(executable)
        records = tuple(
            item
            for item in load_verified(request.verified)
            if installed is not None
            and (item.agent, item.tier) == (AGENT, TIERS[AGENT])
            and item.installation == installed.identity
        )
    except (OSError, PreservationError):
        raise CheckpointRefusal(
            "unsupported_writer",
            with_wrapper_hint(
                "Could not read the Pi installation or its verification",
                AGENT,
                executable or shutil.which("pi"),
            ),
        ) from None
    if installed is None:
        raise CheckpointRefusal("unsupported_writer", "Pi is not on PATH")
    if not records:
        raise _unverified(installed.executable)
    writer = CheckpointWriter(installed, records, request, projection, executable)
    return Adapter(AGENT, writer, writer)


HARNESS = CheckpointHarness(
    AGENT,
    "Pi",
    frozenset({".pi", "sessions"}),
    ("sessions",),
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
        raise CheckpointRefusal("unsupported_harness", "Only Pi is supported")
    harness = replace(HARNESS, adapter=partial(_adapter, executable=executable))
    return publish_checkpoint(request, harness, ProbeRunner(), lineage_registry=lineage_registry)
