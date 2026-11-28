from __future__ import annotations

from collections.abc import Iterator

_BOUNDARY = "\n## "


def _sections(text: str) -> Iterator[str]:
    start = 0
    while (cut := text.find(_BOUNDARY, start + 1)) >= 0:
        yield text[start : cut + 1]
        start = cut + 1
    yield text[start:]


def _pieces(section: str, max_chars: int) -> Iterator[str]:
    if len(section) <= max_chars:
        yield section
        return
    buffer = ""
    for line in section.splitlines(keepends=True):
        if len(buffer) + len(line) > max_chars and buffer:
            yield buffer
            buffer = ""
        if len(line) > max_chars:
            yield from (line[i : i + max_chars] for i in range(0, len(line), max_chars))
        else:
            buffer += line
    if buffer:
        yield buffer


def split_chunks(text: str, max_chars: int) -> list[str]:
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    chunks: list[str] = []
    current = ""
    for section in _sections(text):
        for piece in _pieces(section, max_chars):
            if current and len(current) + len(piece) > max_chars:
                chunks.append(current)
                current = ""
            current += piece
    if current:
        chunks.append(current)
    return chunks
