from ringleader.home.screens.memories import _DraftDocument


def test_an_edit_keeps_control_characters_on_its_row():
    document = _DraftDocument("a\x1bb\x1bc")
    document.replace_range((0, 2), (0, 3), "B")
    assert document.text == "a\x1bB\x1bc"


def test_replacing_rows_with_one_line_keeps_the_break_after_them():
    document = _DraftDocument("A\r\nB\nC")
    document.replace_range((0, 0), (1, 1), "x")
    assert document.text == "x\nC"


def test_replacing_across_mixed_line_breaks_can_be_undone():
    raw = "First\r\nSecond\nThird\r\n"
    document = _DraftDocument(raw)
    start = (0, len("First"))
    edit = document.replace_range(start, (1, 1), "\nInserted\r\nS")
    assert document.text == "First\nInserted\r\nSecond\nThird\r\n"
    document.replace_range(start, edit.end_location, edit.replaced_text)
    assert document.text == raw


def test_undo_keeps_an_adjacent_cr_and_lf_on_separate_rows():
    document = _DraftDocument("A\rB\nC")
    document.replace_range((1, 0), (1, 1), "")
    edit = document.replace_range((0, 1), (2, 0), " + ")
    assert document.text == "A + C"
    document.replace_range((0, 1), edit.end_location, edit.replaced_text)
    assert (document.text, document.lines) == ("A\r\nC", ["A", "", "C"])
