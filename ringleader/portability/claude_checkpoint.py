from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from . import claude_attachments, native
from .capabilities import (
    Adapter,
    Compatibility,
    NativeRoots,
    NativeStage,
    Runner,
    TargetRequest,
)
from .checkpoint import (
    UUID,
    CheckpointHarness,
    CheckpointRefusal,
    CheckpointRequest,
    CheckpointResult,
    PrivateProjection,
    hiding_content,
    publish_checkpoint,
)
from .claude import IGNORED, PROFILE, SYSTEM_DROPPED, ClaudeAdapter, project_slug, read_rows
from .launch import ProbeRunner
from .model import Conversation, Identity, Message, PreservationError
from .operations import ContextCount
from .snapshot import SourceSnapshot, claude_parents_from_rows
from .verification import TIERS, VerificationRecord, load_verified
from .verify.wrapper import with_wrapper_hint

AGENT = "claude-code"
PROVIDER = "anthropic"
MAX_BYTES = 128 * 1024 * 1024
LARGE_CONTEXT = "[1m]"
UNSUPPORTED = "Expected a complete Claude Code session that this version can convert"
UNRECOGNIZED = "unrecognized"
KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
OMITTED_ROWS = {
    "agent-color": "session_settings",
    "agent-setting": "session_settings",
    "ai-title": "title",
    "agent-name": "title",
    "custom-title": "title",
    "file-history-delta": "file_history",
    "file-history-snapshot": "file_history",
    "memory-mode": "session_settings",
    "mode": "session_settings",
    "permission-mode": "session_settings",
    "summary": "title",
}
CONVERTED_ROWS = frozenset({"user", "assistant", "progress", "content-replacement"})
CONVERTED_SYSTEM = frozenset({"compact_boundary", "local_command"})


def _refuse_unfinished(problem: str) -> CheckpointRefusal:
    return CheckpointRefusal(
        "unfinished_turn",
        f"The copy must end with the last row of a completed turn: {problem}",
    )


def _blocks(row: dict[str, Any]) -> list[dict[str, Any]]:
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [item for item in content if isinstance(item, dict)] if isinstance(content, list) else []


def _is_subagent(row: dict[str, Any]) -> bool:
    return bool(row.get("isSidechain") or row.get("teamName"))


def _require_finished(data: bytes, last: dict[str, Any]) -> str:
    if not data.endswith(b"\n"):
        raise _refuse_unfinished("its last row is cut off")
    message = last.get("message")
    if last.get("type") != "assistant" or not isinstance(message, dict) or _is_subagent(last):
        raise _refuse_unfinished("its last row is not the session's own answer")
    if message.get("stop_reason") != "end_turn" or message.get("model") == "<synthetic>":
        raise _refuse_unfinished("its last row does not end a turn")
    if all(block.get("type") != "text" for block in _blocks(last)):
        raise _refuse_unfinished("its last row holds no answer text")
    uuid = last.get("uuid")
    if not isinstance(uuid, str) or not UUID.fullmatch(uuid):
        raise _refuse_unfinished("its last row has no row ID")
    return uuid


def _omitted_attachment(row: dict[str, Any]) -> Iterator[str]:
    disposition, unfamiliar = claude_attachments.classify(row)
    if disposition == "drop":
        yield "generated_context"
    elif unfamiliar is not None and not claude_attachments.rendered(row, False):
        yield "unrecognized_records"


def _omitted(row: dict[str, Any]) -> Iterator[str]:
    kind = row["type"]
    if _is_subagent(row):
        yield "subagent_messages"
    elif kind == "attachment":
        yield from _omitted_attachment(row)
    elif kind == "system":
        subtype = row.get("subtype")
        if subtype not in CONVERTED_SYSTEM:
            yield "session_records" if subtype in SYSTEM_DROPPED else "unrecognized_records"
    elif kind.startswith("api-request"):
        yield "request_records"
    elif kind in IGNORED:
        yield OMITTED_ROWS.get(kind, "session_records")
    elif kind not in CONVERTED_ROWS:
        yield "unrecognized_records"
    elif any(block.get("type") in ("thinking", "redacted_thinking") for block in _blocks(row)):
        yield "reasoning"


def _kind(message: Message) -> str:
    evidence = message.provenance.evidence or ""
    if evidence.startswith("isMeta"):
        return "meta"
    prefix, _, kind = evidence.partition(":")
    return f"{prefix}:{kind if KIND.fullmatch(kind) else UNRECOGNIZED}"


def _hidden(conversation: Conversation) -> tuple[ContextCount, ...]:
    streams = (
        conversation.context,
        *(
            messages
            for checkpoint in conversation.checkpoints
            for messages in (
                checkpoint.summary,
                checkpoint.retained_context or (),
                checkpoint.following_context or (),
            )
        ),
    )
    hidden = {
        message.id: _kind(message) for stream in streams for message in stream if message.hidden
    }
    return tuple(ContextCount(*item) for item in sorted(Counter(hidden.values()).items()))


def _project(request: CheckpointRequest, data: bytes, identity: Identity) -> PrivateProjection:
    if request.destination_provider != PROVIDER:
        raise CheckpointRefusal(
            "unsupported_destination", f"Claude Code sessions need the provider {PROVIDER}"
        )
    with hiding_content("unsupported_history", UNSUPPORTED):
        rows = native.records(data)
        if any(row.get("sessionId") not in (None, identity.native_id) for row in rows) or (
            rows[-1].get("sessionId") != identity.native_id
        ):
            raise CheckpointRefusal(
                "source_identity_mismatch", "The copy does not belong to the supplied session UUID"
            )
        leaf = _require_finished(data, rows[-1])
        conversation, _ = read_rows(rows, identity, leaf)
        if any(
            message.provenance.evidence == "resume:interrupted-tool-result"
            for message in conversation.history
        ):
            raise _refuse_unfinished("a tool call in its last turn has no result")
        parents = claude_parents_from_rows(rows, identity.native_id, strict=False)
        omitted = {"system_prompt", *(category for row in rows for category in _omitted(row))}
        return PrivateProjection(
            SourceSnapshot(conversation, (), PROFILE.name),
            tuple(sorted(omitted)),
            _hidden(conversation),
            source_parents=parents,
        )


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
    found = executable or shutil.which("claude")
    return str(Path(found).resolve()) if found else None


def installation(named: str | None = None) -> Installation | None:
    executable = _installed(named)
    if executable is None:
        return None
    seal = _seal(executable)
    return Installation(executable, executable_identity(executable), seal)


def _with_model(data: bytes, model: str) -> bytes:
    """Claude resumes on the last answer's model when it is started without one."""
    end = len(data.rstrip(b"\n"))
    while end > 0:
        start = data.rfind(b"\n", 0, end) + 1
        row = json.loads(data[start:end])
        if row["type"] == "assistant":
            row["message"]["model"] = model.removesuffix(LARGE_CONTEXT)
            return b"".join((data[:start], native.jsonl([row]).rstrip(b"\n"), data[end:]))
        end = start - 1
    raise PreservationError("Claude staged transcript has no answer")


class CheckpointWriter(ClaudeAdapter):
    def __init__(
        self,
        installed: Installation,
        records: tuple[VerificationRecord, ...],
        request: CheckpointRequest,
        named: str | None = None,
    ) -> None:
        super().__init__(installed.executable, records)
        self.installed = installed
        self.named = named
        self.provider = request.destination_provider
        self.model = request.destination_model

    def stage(self, conversation: Conversation, request: TargetRequest) -> NativeStage:
        stage = super().stage(conversation, request)
        (transcript,) = stage.files
        return replace(
            stage, files=(replace(transcript, data=_with_model(transcript.data, self.model)),)
        )

    def _require_unchanged(self) -> None:
        installed = self.installed
        if (
            _installed(self.named) != installed.executable
            or _seal(installed.executable) != installed.seal
        ):
            raise CheckpointRefusal(
                "writer_changed",
                with_wrapper_hint(
                    "The Claude Code installation changed", AGENT, installed.executable
                ),
            )

    def inspect_target(self, roots: NativeRoots, runner: Runner) -> Compatibility:
        try:
            self._require_unchanged()
            result = super().inspect_target(roots, runner)
            self._require_unchanged()
        except (OSError, subprocess.SubprocessError):
            raise CheckpointRefusal(
                "unsupported_writer",
                with_wrapper_hint(
                    "Could not check the installed Claude Code", AGENT, self.installed.executable
                ),
            ) from None
        if not result.supported or result.runtime_version not in self._versions():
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

    def _versions(self) -> frozenset[str]:
        return frozenset(f"{version} (Claude Code)" for version in self.verified)


def _unverified(executable: str | None = None) -> CheckpointRefusal:
    return CheckpointRefusal(
        "unsupported_writer",
        with_wrapper_hint(
            "The installed Claude Code has no passing fork check. Run "
            "rl doctor --verify-conversion claude --verified PATH, and again after every Claude update",
            AGENT,
            executable,
        ),
    )


def _adapter(
    request: CheckpointRequest, _: PrivateProjection, *, executable: str | None = None
) -> Adapter:
    try:
        project_slug(request.destination_cwd)
    except PreservationError:
        raise CheckpointRefusal(
            "unsafe_path", "The destination directory's path is too long for Claude Code"
        ) from None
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
                "Could not read the Claude Code installation or its verification",
                AGENT,
                executable or shutil.which("claude"),
            ),
        ) from None
    if installed is None:
        raise CheckpointRefusal("unsupported_writer", "Claude Code is not on PATH")
    if not records:
        raise _unverified(installed.executable)
    writer = CheckpointWriter(installed, records, request, executable)
    return Adapter(AGENT, writer, writer)


HARNESS = CheckpointHarness(
    AGENT,
    "Claude Code",
    frozenset({".claude", "projects"}),
    ("projects",),
    UNSUPPORTED,
    _project,
    _adapter,
    max_bytes=MAX_BYTES,
    source_mode=0o400,
    model_id=re.compile(r"claude-[a-z0-9][a-z0-9.-]{0,127}(?:\[1m\])?"),
)


def fork_checkpoint(
    request: CheckpointRequest,
    executable: str | None = None,
    *,
    lineage_registry: Path | None = None,
) -> CheckpointResult:
    if request.source_agent not in ("claude", AGENT):
        raise CheckpointRefusal("unsupported_harness", "Only Claude Code is supported")
    harness = replace(HARNESS, adapter=partial(_adapter, executable=executable))
    return publish_checkpoint(request, harness, ProbeRunner(), lineage_registry=lineage_registry)
