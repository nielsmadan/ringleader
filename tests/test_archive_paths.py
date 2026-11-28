from pathlib import Path

from ringleader.archive_paths import archive_file, repair_archive_paths

GONE_ROOT = "/nonexistent/session-tracker/archive"


def _file(root: Path, slug: str, name: str) -> Path:
    path = root / slug / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    return path


def _legacy(sid: str, slug: str = "repo", name: str | None = None) -> dict:
    return {
        "sessionId": sid,
        "archivePath": f"{GONE_ROOT}/{slug}/{name or sid + '.jsonl'}",
        "harvestPath": None,
        "archivedAt": "2026-06-23T21:01:30+00:00",
    }


def test_a_recorded_path_under_the_root_is_returned(tmp_path):
    f = _file(tmp_path, "repo", "a.jsonl")

    assert archive_file({"sessionId": "a", "archivePath": str(f)}, tmp_path) == f


def test_a_legacy_row_is_found_under_its_slug(tmp_path):
    f = _file(tmp_path, "repo", "a.jsonl")

    assert archive_file(_legacy("a"), tmp_path) == f


def test_the_compressed_form_is_found_when_the_plain_one_is_recorded(tmp_path):
    f = _file(tmp_path, "repo", "a.jsonl.zst")

    assert archive_file(_legacy("a"), tmp_path) == f


def test_the_plain_form_wins_while_both_exist(tmp_path):
    _file(tmp_path, "repo", "a.jsonl.zst")
    plain = _file(tmp_path, "repo", "a.jsonl")

    assert archive_file(_legacy("a"), tmp_path) == plain


def test_the_id_glob_finds_a_file_under_another_slug(tmp_path):
    f = _file(tmp_path, "renamed-repo", "a.jsonl")

    assert archive_file(_legacy("a"), tmp_path) == f


def test_a_row_without_an_archive_path_is_found_by_id(tmp_path):
    f = _file(tmp_path, "repo", "a.jsonl")

    assert archive_file({"sessionId": "a"}, tmp_path) == f


def test_ambiguous_ids_yield_none(tmp_path):
    _file(tmp_path, "one", "a.jsonl")
    _file(tmp_path, "two", "a.jsonl")

    assert archive_file(_legacy("a", slug="three"), tmp_path) is None


def test_an_absent_file_yields_none(tmp_path):
    _file(tmp_path, "repo", "other.jsonl")

    assert archive_file(_legacy("a"), tmp_path) is None


def test_a_summary_next_to_a_compressed_transcript_is_not_a_match(tmp_path):
    _file(tmp_path, "repo", "a.jsonl.md")

    assert archive_file({"sessionId": "a"}, tmp_path) is None


def test_repair_rewrites_outside_paths_and_is_idempotent(tmp_path):
    found = _file(tmp_path, "repo", "a.jsonl")
    inside = _file(tmp_path, "repo", "b.jsonl")
    reg = {
        "archived": [
            _legacy("a"),
            {"sessionId": "b", "archivePath": str(inside)},
            _legacy("missing"),
            {"sessionId": "none", "archivePath": None},
        ]
    }

    assert repair_archive_paths(reg, tmp_path) == 1
    assert reg["archived"][0]["archivePath"] == str(found)
    assert reg["archived"][2]["archivePath"].startswith(GONE_ROOT)
    assert repair_archive_paths(reg, tmp_path) == 0


def test_a_dotdot_slug_cannot_resolve_outside_the_root(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (tmp_path / "victim.jsonl").write_text("{}")
    record = {"sessionId": "zzz", "archivePath": "/gone/root/../victim.jsonl"}

    assert archive_file(record, root) is None
