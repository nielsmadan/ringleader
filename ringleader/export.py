from __future__ import annotations

import json
import os
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

from . import exclusions, scanner
from .agents import source_of
from .compressed import is_zstd, moved_form, open_text
from .sources.base import ConversationRenderingSource, Source
from .sources.cursor import prompt_text
from .transcript import text_blocks


def _turn(role: object, txt: str) -> str | None:
    if not txt:
        return None
    if role == "user":
        return f"## USER\n\n{txt}\n"
    if role == "assistant":
        return f"## ASSISTANT\n\n{txt}\n"
    return None


def _tool_note(msg: dict[str, Any]) -> str | None:
    content = msg.get("content")
    if not isinstance(content, list):
        return None
    names = [
        name
        for b in content
        if isinstance(b, dict)
        and b.get("type") == "tool_use"
        and isinstance(name := b.get("name"), str)
        and name
    ]
    return f"_(tools: {', '.join(names)})_\n" if names else None


def _codex_text(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if not isinstance(content, list):
        return ""
    return " ".join(
        text for c in content if isinstance(c, dict) and isinstance(text := c.get("text"), str)
    ).strip()


def _cursor_chunks(o: dict[str, Any]) -> list[str]:
    msg = o.get("message")
    if not isinstance(msg, dict):
        return []
    if o["role"] == "user":
        return [c for c in (_turn("user", prompt_text(text_blocks(msg).strip())),) if c]
    return [c for c in (_turn("assistant", text_blocks(msg).strip()), _tool_note(msg)) if c]


def record_chunks(o: dict[str, Any], *, include_cleanup_extras: bool = False) -> list[str]:
    t = o.get("type")
    if t == "user":
        return [c for c in (_turn("user", text_blocks(o.get("message", {})).strip()),) if c]
    if t == "assistant":
        msg = o.get("message", {})
        return [c for c in (_turn("assistant", text_blocks(msg).strip()), _tool_note(msg)) if c]
    if t == "message":  # pi and droid
        msg = o.get("message")
        return (
            [c for c in (_turn(msg.get("role"), text_blocks(msg).strip()),) if c]
            if isinstance(msg, dict)
            else []
        )
    if t is None and o.get("role") in ("user", "assistant"):
        return _cursor_chunks(o)
    if (
        t == "response_item"
        and isinstance(payload := o.get("payload"), dict)
        and payload.get("type") == "message"
    ):  # codex
        return [c for c in (_turn(payload.get("role"), _codex_text(payload)),) if c]
    if include_cleanup_extras:
        from .compaction.render import cleanup_record_chunks  # noqa: PLC0415

        return cleanup_record_chunks(o)
    return []


TAIL_CHUNK_BYTES = 262_144


def _parse_line(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        record = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def _chunks(lines: Iterable[str]) -> Iterator[str]:
    return (
        chunk
        for line in lines
        if (record := _parse_line(line)) is not None
        for chunk in record_chunks(record)
    )


def _line_chunks(lines: Iterable[str], prepare: Callable[[str], str]) -> list[str]:
    return [prepare(chunk) for chunk in _chunks(lines)]


def _render_jsonl(path: str | Path) -> str:
    with open_text(path, errors="replace") as fh:
        return "\n".join(_chunks(fh))


def _render_jsonl_for_cleanup(path: str | Path) -> tuple[str, int]:
    from .compaction.render import is_injected_record  # noqa: PLC0415

    kept: list[str] = []
    injected_chars = 0
    with open_text(path, errors="replace") as fh:
        for line in fh:
            if (record := _parse_line(line)) is None:
                continue
            chunks = record_chunks(record, include_cleanup_extras=True)
            if chunks and is_injected_record(record):
                injected_chars += sum(len(chunk) for chunk in chunks)
            else:
                kept.extend(chunks)
    return "\n".join(kept), injected_chars


def _last(text: str, max_chars: int) -> str:
    return text[-max_chars:] if max_chars > 0 else ""


def _decoded(data: bytes) -> list[str]:
    return [line.decode("utf-8", errors="replace") for line in data.split(b"\n")]


def _streamed_tail(path: str | Path, max_chars: int, prepare: Callable[[str], str]) -> str:
    """A compressed stream cannot seek, so read it through, keeping only the chunks
    the tail needs."""
    kept: deque[str] = deque()
    joined = -1  # len("\n".join(kept))
    with open_text(path, errors="replace") as fh:
        for chunk in map(prepare, _chunks(fh)):
            kept.append(chunk)
            joined += len(chunk) + 1
            while len(kept) > 1 and joined - len(kept[0]) - 1 >= max_chars:
                joined -= len(kept.popleft()) + 1
    return _last("\n".join(kept), max_chars)


def _jsonl_tail(path: str | Path, max_chars: int, prepare: Callable[[str], str]) -> str:
    if is_zstd(path):
        return _streamed_tail(path, max_chars, prepare)
    chunks: list[str] = []
    window = TAIL_CHUNK_BYTES
    exclusions.check(path)
    with Path(path).open("rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        end = size
        while True:
            start = max(0, size - window)
            fh.seek(start)
            data = fh.read(end - start)
            if start > 0:
                cut = data.find(b"\n")
                if cut >= 0:
                    chunks = _line_chunks(_decoded(data[cut + 1 :]), prepare) + chunks
                    end = start + cut + 1
            else:
                chunks = _line_chunks(_decoded(data), prepare) + chunks
            text = "\n".join(chunks)
            if start == 0 or len(text) >= max_chars:
                return _last(text, max_chars)
            window *= 2


def _jsonl_file(subject: dict[str, Any], source_name: str) -> str:
    file_path = subject.get("file")
    if not isinstance(file_path, str) or not file_path:
        raise RuntimeError(f"{source_name} session has no readable conversation")
    moved = moved_form(file_path)
    return str(moved) if moved is not None else file_path


def _native_renderer(subject: dict[str, Any], source: Source | None) -> Source | None:
    src = source or scanner.source_for_thread(subject)
    return src if src and "renders_conversation" in src.capabilities else None


def render_conversation(
    subject: dict[str, Any] | str | Path, *, source: Source | None = None
) -> str:
    if not isinstance(subject, dict):
        return _render_jsonl(subject)
    exclusions.check_record(subject)

    source_name = source_of(subject)
    src = _native_renderer(subject, source)
    if src is not None:
        if not isinstance(src, ConversationRenderingSource):
            raise RuntimeError(f"{source_name} advertises conversation rendering but cannot render")
        source_ref = subject.get("sourceRef") or subject.get("file")
        if not isinstance(source_ref, str) or not source_ref:
            raise RuntimeError(f"{source_name} session has no source ref")
        return src.render_conversation(source_ref)

    return _render_jsonl(_jsonl_file(subject, source_name))


def render_conversation_for_cleanup(
    subject: dict[str, Any] | str | Path, *, source: Source | None = None
) -> tuple[str, int]:
    if not isinstance(subject, dict):
        return _render_jsonl_for_cleanup(subject)
    exclusions.check_record(subject)

    source_name = source_of(subject)
    src = _native_renderer(subject, source)
    if src is not None:
        return render_conversation(subject, source=src), 0

    return _render_jsonl_for_cleanup(_jsonl_file(subject, source_name))


def render_tail(
    thread: dict[str, Any], max_chars: int, *, prepare: Callable[[str], str] = str
) -> str:
    exclusions.check_record(thread)
    src = _native_renderer(thread, None)
    if src is not None:
        return _last(prepare(render_conversation(thread, source=src)), max_chars)
    return _jsonl_tail(_jsonl_file(thread, source_of(thread)), max_chars, prepare)
