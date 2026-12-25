from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .. import scanner
from ..agents import CLAUDE_CODE, source_of
from ..compressed import open_text
from ..export import record_chunks
from .redact import redact

RENDER_VERSION: Final = 1
TOOL_ARGS_CHARS: Final = 300
RESULT_HEAD_CHARS: Final = 600
RESULT_TAIL_CHARS: Final = 200

_STRUCTURED: Final = frozenset({CLAUDE_CODE, "codex"})
_CODEX_INJECTED: Final = ("<environment_context>", "<skill>", "# AGENTS.md instructions")
_TURN_HEADINGS: Final = ("## USER\n", "## ASSISTANT\n")
_DROPPED_TYPES: Final = frozenset(
    {
        "system",
        "attachment",
        "summary",
        "progress",
        "last-prompt",
        "permission-mode",
        "mode",
        "ai-title",
        "custom-title",
        "agent-name",
        "pr-link",
        "cost-state",
        "queue-operation",
        "file-history-snapshot",
        "file-history-delta",
        "event_msg",
        "turn_context",
        "world_state",
        "inter_agent_communication_metadata",
        "atis-latch",
        "session_meta",
    }
)


@dataclass(frozen=True, slots=True)
class RenderedSession:
    text: str
    raw_bytes: int
    turns: int
    lines: int
    skipped_lines: int
    redactions: int
    transcript_stat: tuple[int, int]


@dataclass(slots=True)
class _Out:
    parts: list[str] = field(default_factory=list)
    role: str | None = None
    turns: int = 0
    lines: int = 0
    skipped: int = 0
    redactions: int = 0
    tool_names: dict[str, str] = field(default_factory=dict)

    def heading(self, role: str) -> None:
        if self.role != role:
            self.parts.append(f"## {role}\n")
            self.role = role
            self.turns += 1

    def text(self, role: str, text: str) -> None:
        clean, found = redact(text.strip())
        self.redactions += found
        if clean:
            self.heading(role)
            self.parts.append(f"{clean}\n")

    def section(self, title: str, text: str) -> None:
        clean, found = redact(text.strip())
        self.redactions += found
        if clean:
            self.parts.append(f"## {title}\n{clean}\n")
            self.role = None

    def tool_call(self, call_id: object, name: object, arguments: str) -> None:
        label = name if isinstance(name, str) and name else "unknown"
        if isinstance(call_id, str):
            self.tool_names[call_id] = label
        self.heading("ASSISTANT")
        clean, found = redact(arguments)
        self.redactions += found
        self.parts.append(f"### TOOL {label}\n{_clip(clean, TOOL_ARGS_CHARS)}\n")

    def tool_result(self, call_id: object, output: str, *, error: bool = False) -> None:
        name = self.tool_names.pop(call_id, "unknown") if isinstance(call_id, str) else "unknown"
        clean, found = redact(output.strip())
        self.redactions += found
        clipped = _clip(clean, RESULT_HEAD_CHARS, RESULT_TAIL_CHARS)
        suffix = " error" if error else ""
        self.parts.append(f"### TOOL {name} result{suffix}\n{clipped}\n")


def _clip(text: str, head: int, tail: int = 0) -> str:
    elided = len(text) - head - tail
    if elided <= 0:
        return text
    end = text[-tail:] if tail else ""
    return f"{text[:head]}\n[... {elided} chars elided ...]\n{end}".rstrip("\n")


def _block_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        text
        for block in content
        if isinstance(block, dict)
        and block.get("type") in ("text", "input_text", "output_text")
        and isinstance(text := block.get("text"), str)
    )


def _parsed(lines: Iterable[str]) -> Iterator[dict[str, Any] | None]:
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            yield None
            continue
        yield record if isinstance(record, dict) else None


def _feed(lines: Iterable[str], handle: Callable[[dict[str, Any], _Out], None], out: _Out) -> None:
    for record in _parsed(lines):
        out.lines += 1
        if record is None:
            out.skipped += 1
        else:
            handle(record, out)


def _claude_blocks(record: dict[str, Any]) -> list[Any] | None:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return content
    return None


def _claude(record: dict[str, Any], out: _Out) -> None:
    if record.get("isMeta"):
        return
    blocks = _claude_blocks(record)
    if blocks is None:
        out.skipped += 1
        return
    if record.get("isCompactSummary"):
        out.section("EARLIER SUMMARY", _block_text(blocks))
        return
    role = "USER" if record["type"] == "user" else "ASSISTANT"
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(text := block.get("text"), str):
            out.text(role, text)
        elif kind == "tool_use":
            arguments = json.dumps(block.get("input"), ensure_ascii=False)
            out.tool_call(block.get("id"), block.get("name"), arguments)
        elif kind == "tool_result":
            output = _block_text(block.get("content"))
            out.tool_result(block.get("tool_use_id"), output, error=bool(block.get("is_error")))


def _codex_arguments(payload: dict[str, Any]) -> str:
    for key in ("arguments", "input"):
        if isinstance(value := payload.get(key), str):
            return value
    rest = {k: v for k, v in payload.items() if k in ("action", "query", "command")}
    return json.dumps(rest, ensure_ascii=False)


def is_codex_injected(text: str) -> bool:
    return text.lstrip().startswith(_CODEX_INJECTED)


def is_injected_record(record: dict[str, Any]) -> bool:
    kind = record.get("type")
    if not isinstance(kind, str):
        return False
    if kind in ("user", "assistant", "queue-operation"):
        return bool(record.get("isMeta")) and not record.get("origin")
    if kind == "attachment":
        attachment = record.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            return (bool(attachment.get("isMeta")) and not attachment.get("origin")) or (
                bool(record.get("isMeta"))
                and not record.get("origin")
                and not attachment.get("origin")
            )
        return False
    if kind == "response_item":
        payload = record.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("type") == "message"
            and payload.get("role") == "user"
        ):
            return is_codex_injected(_block_text(payload.get("content")))
    return False


def _codex_compacted_text(record: dict[str, Any]) -> str:
    payload = record.get("payload")
    message = payload.get("message") if isinstance(payload, dict) else record.get("message")
    return message if isinstance(message, str) else ""


def _codex_agent_message_section(payload: dict[str, Any]) -> tuple[str, str]:
    author = str(payload.get("author") or "agent").rstrip("/").rsplit("/", 1)[-1]
    return f"SUBAGENT {author}", _block_text(payload.get("content"))


def _queued_command_title(attachment: dict[str, Any]) -> str:
    origin = attachment.get("origin")
    origin_kind = origin.get("kind") if isinstance(origin, dict) else None
    command_mode = attachment.get("commandMode")
    detail = (
        origin_kind
        if isinstance(origin_kind, str) and origin_kind
        else command_mode
        if isinstance(command_mode, str) and command_mode
        else None
    )
    return f"QUEUED ({detail})" if detail else "QUEUED"


def _cleanup_extra_section(record: dict[str, Any]) -> tuple[str, str] | None:
    kind = record.get("type")
    if not isinstance(kind, str):
        return None
    section: tuple[str, str] | None = None
    if kind == "attachment":
        attachment = record.get("attachment")
        if (
            isinstance(attachment, dict)
            and attachment.get("type") == "queued_command"
            and isinstance(prompt := attachment.get("prompt"), str)
        ):
            section = (_queued_command_title(attachment), prompt)
    elif kind == "queue-operation":
        op = record.get("operation")
        title = f"QUEUED ({op})" if isinstance(op, str) and op else "QUEUED"
        if isinstance(content := record.get("content"), str | list):
            section = (title, _block_text(content))
        elif isinstance(prompt := record.get("prompt"), str):
            section = (title, prompt)
    elif kind in ("summary", "compaction", "branch_summary"):
        if isinstance(summary := record.get("summary"), str):
            titles = {
                "summary": "SUMMARY",
                "compaction": "EARLIER SUMMARY",
                "branch_summary": "BRANCH SUMMARY",
            }
            section = (titles[kind], summary)
    elif kind == "compacted":
        section = ("EARLIER SUMMARY", _codex_compacted_text(record))
    elif kind == "response_item":
        payload = record.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "agent_message":
            section = _codex_agent_message_section(payload)
    elif kind == "custom_message":
        custom_type = record.get("customType")
        title = (
            f"CUSTOM MESSAGE ({custom_type})"
            if isinstance(custom_type, str) and custom_type
            else "CUSTOM MESSAGE"
        )
        section = (title, _block_text(record.get("content")))
    return section


def cleanup_record_chunks(record: dict[str, Any]) -> list[str]:
    section = _cleanup_extra_section(record)
    if section is None:
        return []
    title, text = section
    stripped = text.strip()
    return [f"## {title}\n\n{stripped}\n"] if stripped else []


def _codex_message(payload: dict[str, Any], out: _Out) -> None:
    role = payload.get("role")
    text = _block_text(payload.get("content"))
    if role == "assistant":
        out.text("ASSISTANT", text)
    elif role == "user" and not is_codex_injected(text):
        out.text("USER", text)


def _codex(record: dict[str, Any], out: _Out) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict):
        out.skipped += 1
        return
    if record["type"] == "compacted":
        out.section("EARLIER SUMMARY", _codex_compacted_text(record))
        return
    kind = payload.get("type")
    if not isinstance(kind, str):
        out.skipped += 1
    elif kind == "reasoning":
        return
    elif kind == "message":
        _codex_message(payload, out)
    elif kind == "agent_message":
        title, text = _codex_agent_message_section(payload)
        out.section(title, text)
    elif kind.endswith("_call"):
        out.tool_call(
            payload.get("call_id"), payload.get("name") or kind, _codex_arguments(payload)
        )
    elif kind.endswith("_output"):
        out.tool_result(payload.get("call_id"), _block_text(payload.get("output")))
    else:
        out.skipped += 1


def _structured(record: dict[str, Any], out: _Out) -> None:
    kind = record.get("type")
    if not isinstance(kind, str):
        out.skipped += 1
    elif kind in ("user", "assistant"):
        _claude(record, out)
    elif kind in ("response_item", "compacted"):
        _codex(record, out)
    elif kind not in _DROPPED_TYPES:
        out.skipped += 1


def _text_only(record: dict[str, Any], out: _Out) -> None:
    for chunk in record_chunks(record):
        clean, found = redact(chunk)
        out.redactions += found
        out.parts.append(clean if clean.endswith("\n") else f"{clean}\n")
        if clean.startswith(_TURN_HEADINGS):
            role = clean.split("\n", 1)[0].removeprefix("## ")
            if out.role != role:
                out.turns += 1
            out.role = role


def _subagent(record: dict[str, Any], role_out: _Out) -> None:
    if record.get("type") not in ("user", "assistant") or record.get("isMeta"):
        return
    blocks = _claude_blocks(record)
    if blocks is None:
        role_out.skipped += 1
        return
    text = "\n".join(
        t
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(t := b.get("text"), str)
    )
    clean, found = redact(text.strip())
    role_out.redactions += found
    if clean:
        role = "USER" if record["type"] == "user" else "ASSISTANT"
        if role_out.role != role:
            role_out.parts.append(f"### {role}\n")
            role_out.role = role
        role_out.parts.append(f"{clean}\n")


def _subagent_header(path: Path) -> tuple[str, int]:
    agent_id = path.stem.removeprefix("agent-")
    meta = path.with_name(f"{path.stem}.meta.json")
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        return f"## SUBAGENT {agent_id}\n", 0
    kind, description = data.get("agentType"), data.get("description")
    label = ": ".join(str(v) for v in (kind, description) if isinstance(v, str) and v)
    clean, found = redact(label)
    return f"## SUBAGENT {agent_id}\n" + (f"_{clean}_\n" if label else ""), found


def _first_timestamp(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and isinstance(ts := record.get("timestamp"), str):
                    return ts
    except OSError:
        return ""
    return ""


def _subagent_files(transcript: Path) -> list[Path]:
    found = [
        path
        for companion in scanner.companion_paths(CLAUDE_CODE, transcript)
        if (directory := companion / "subagents").is_dir()
        for path in directory.glob("*.jsonl")
        if not path.name.startswith("agent-acompact-")
    ]
    return sorted(found, key=lambda p: (_first_timestamp(p), p.name))


def _render_subagents(transcript: Path, out: _Out) -> None:
    for path in _subagent_files(transcript):
        section = _Out()
        with open_text(path, errors="replace") as fh:
            _feed(fh, _subagent, section)
        out.lines += section.lines
        out.skipped += section.skipped
        out.redactions += section.redactions
        if section.parts:
            header, found = _subagent_header(path)
            out.redactions += found
            out.parts.append(header)
            out.parts.extend(section.parts)
            out.role = None


def _tree_bytes(path: Path) -> int:
    if path.is_symlink() or not path.exists():
        return 0
    if not path.is_dir():
        return path.stat().st_size
    return sum(
        (Path(root) / name).lstat().st_size
        for root, _dirs, files in os.walk(path)
        for name in files
    )


def on_disk_bytes(source: str, transcript: Path, size: int) -> int:
    return size + sum(_tree_bytes(p) for p in scanner.companion_paths(source, transcript))


def render_for_compaction(record: dict[str, Any], transcript: Path) -> RenderedSession:
    stat = transcript.stat()
    source = source_of(record)
    out = _Out()
    handle = _structured if source in _STRUCTURED else _text_only
    with open_text(transcript, errors="replace") as fh:
        _feed(fh, handle, out)
    if source == CLAUDE_CODE:
        _render_subagents(transcript, out)
    return RenderedSession(
        text="\n".join(out.parts),
        raw_bytes=on_disk_bytes(source, transcript, stat.st_size),
        turns=out.turns,
        lines=out.lines,
        skipped_lines=out.skipped,
        redactions=out.redactions,
        transcript_stat=(stat.st_size, stat.st_mtime_ns),
    )
