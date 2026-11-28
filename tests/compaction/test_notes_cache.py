import os

import pytest
from ringleader.compaction.engine import notes_key
from ringleader.compaction.notes_cache import FileNotesCache


def test_notes_round_trip_through_files(tmp_path):
    directory = tmp_path / "compaction" / "notes"
    cache = FileNotesCache(directory)
    key = notes_key("chunk", "model", "low")

    assert cache.get(key) is None
    cache.put(key, "### Summary\n- did a thing\n")

    assert cache.get(key) == "### Summary\n- did a thing\n"
    assert (directory / f"{key}.md").stat().st_mode & 0o777 == 0o600
    assert FileNotesCache(directory).get(key) == "### Summary\n- did a thing\n"


def test_a_key_that_is_not_a_digest_is_refused(tmp_path):
    cache = FileNotesCache(tmp_path)
    with pytest.raises(ValueError, match="sha256"):
        cache.put("../escape", "notes")
    with pytest.raises(ValueError, match="sha256"):
        cache.get("ABC")


def test_prune_removes_only_entries_older_than_the_cutoff(tmp_path):
    cache = FileNotesCache(tmp_path / "notes")
    old, new = notes_key("a", "m", "low"), notes_key("b", "m", "low")
    cache.put(old, "x")
    cache.put(new, "y")
    os.utime(tmp_path / "notes" / f"{old}.md", (100, 100))

    assert cache.prune(1_000) == 1
    assert cache.get(old) is None
    assert cache.get(new) == "y"
