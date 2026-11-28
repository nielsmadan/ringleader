import pytest
from ringleader.compaction.chunking import split_chunks


def _session(*sections: str) -> str:
    return "\n".join(sections)


def test_small_text_is_one_chunk():
    text = _session("## USER\nhi\n", "## ASSISTANT\nhello\n")
    assert split_chunks(text, 1_000) == [text]


def test_sections_are_packed_up_to_the_cap_and_split_at_headings():
    sections = [f"## USER\n{'x' * 40}\n" for _ in range(6)]
    text = _session(*sections)
    chunks = split_chunks(text, 100)
    assert "".join(chunks) == text
    assert all(len(c) <= 100 for c in chunks)
    assert all(c.startswith("## USER") for c in chunks)
    assert len(chunks) == 3


def test_an_oversized_section_splits_at_lines_then_characters():
    lines = "".join(f"line {i:03d} {'y' * 20}\n" for i in range(20))
    text = _session("## USER\nshort\n", f"## ASSISTANT\n{lines}", "## USER\n" + "z" * 250 + "\n")
    chunks = split_chunks(text, 90)
    assert "".join(chunks) == text
    assert all(len(c) <= 90 for c in chunks)
    assert any(c.startswith("line ") and c.endswith("\n") for c in chunks)
    assert "z" * 90 in chunks


def test_empty_text_has_no_chunks():
    assert split_chunks("", 10) == []


def test_cap_must_be_positive():
    with pytest.raises(ValueError, match="max_chars"):
        split_chunks("x", 0)
