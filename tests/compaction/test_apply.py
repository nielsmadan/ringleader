from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ringleader import lifecycle
from ringleader.compaction.apply import (
    CompactionStats,
    archived_digest,
    compaction_candidates,
    digest_document,
    digest_path,
    document_sha256,
    grace_expired,
    publish_digest,
    record_title,
    remove_originals,
    stage_digest,
)
from ringleader.compaction.engine import Digest
from ringleader.config import RetentionPolicy
from ringleader.durations import Duration
from ringleader.paths import archive_root

NOW = datetime(2026, 11, 28, tzinfo=UTC)
POLICY = RetentionPolicy(compact_after=Duration(4, "mo"), delete_after=Duration(12, "mo"))
AT_COMPACT_CUTOFF = "2026-07-28T00:00:00+00:00"
JUST_BEFORE_COMPACT_CUTOFF = "2026-07-28T00:00:01+00:00"
AT_DELETE_CUTOFF = "2025-11-28T00:00:00+00:00"
JUST_BEFORE_DELETE_CUTOFF = "2025-11-28T00:00:01+00:00"


def _row(sid: str, archived_at: str, root: Path, **extra: Any) -> dict[str, Any]:
    return {
        "sessionId": sid,
        "source": "claude-code",
        "archivedAt": archived_at,
        "archivePath": str(root / "repo" / f"{sid}.jsonl"),
        **extra,
    }


def _transcript(root: Path, name: str, slug: str = "repo") -> Path:
    path = root / slug / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"type":"user"}\n')
    return path


def _stats(sha: str = "") -> CompactionStats:
    return CompactionStats(
        model="openai/test-model",
        effort="low",
        raw_bytes=812_345,
        input_chars=90_123,
        digest_chars=8_800,
        calls=1,
        input_tokens=23_000,
        output_tokens=2_400,
        cost_usd=0.0123,
        redactions=2,
        digest_sha256=sha,
        render_version=1,
        prompt_version=1,
    )


def _compact(row: dict[str, Any], transcript: Path, body: str = "## Summary\nDone.") -> Path:
    digest = Digest(body, "openai/test-model", 1, 10, 10, 0.01)
    document = digest_document(row, digest, _stats(), "2026-11-01T00:00:00+00:00")
    published = publish_digest(stage_digest(transcript, document), transcript, {})
    row["compactedAt"] = "2026-11-01T00:00:00+00:00"
    row["compaction"] = _stats(document_sha256(document)).to_json()
    return published


def test_candidates_honour_both_cutoffs_and_come_oldest_first(tmp_path):
    root = tmp_path / "archive"
    rows = [
        _row("newer", AT_COMPACT_CUTOFF, root),
        _row("too-new", JUST_BEFORE_COMPACT_CUTOFF, root),
        _row("past-delete", AT_DELETE_CUTOFF, root),
        _row("older", JUST_BEFORE_DELETE_CUTOFF, root),
        _row("done", AT_COMPACT_CUTOFF, root, compactedAt="2026-10-01T00:00:00+00:00"),
        _row("undated", "", root),
    ]
    for row in rows:
        _transcript(root, f"{row['sessionId']}.jsonl")

    eligible, skipped = compaction_candidates({"archived": rows}, NOW, POLICY, root)

    assert [row["sessionId"] for row in eligible] == ["older", "newer"]
    assert skipped == []


def test_never_compacting_selects_nothing(tmp_path):
    root = tmp_path / "archive"
    row = _row("a", AT_DELETE_CUTOFF, root)
    _transcript(root, "a.jsonl")
    policy = RetentionPolicy(compact_after=Duration(0, "d"), delete_after=Duration(0, "d"))

    assert compaction_candidates({"archived": [row]}, NOW, policy, root) == ([], [])


def test_a_legacy_row_is_eligible_through_its_slug_under_the_root(tmp_path):
    root = tmp_path / "archive"
    _transcript(root, "a.jsonl")
    row = {
        "sessionId": "a",
        "archivedAt": AT_COMPACT_CUTOFF,
        "archivePath": "/gone/session-tracker/archive/repo/a.jsonl",
    }

    eligible, skipped = compaction_candidates({"archived": [row]}, NOW, POLICY, root)

    assert eligible == [row] and skipped == []


def test_a_renderer_change_makes_a_refused_row_eligible_again(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    row = _row(
        "odd",
        AT_COMPACT_CUTOFF,
        root,
        compactionSkipped={"reason": "too_large", "renderVersion": 1, "at": NOW.isoformat()},
    )
    _transcript(root, "odd.jsonl")
    monkeypatch.setattr("ringleader.compaction.apply.RENDER_VERSION", 1)

    eligible, skipped = compaction_candidates({"archived": [row]}, NOW, POLICY, root)

    assert (eligible, [reason for _, reason in skipped]) == (
        [],
        ["refused when rendered on 2026-11-28 (too_large); retried after a renderer change"],
    )

    monkeypatch.setattr("ringleader.compaction.apply.RENDER_VERSION", 2)

    assert compaction_candidates({"archived": [row]}, NOW, POLICY, root) == ([row], [])


def test_every_excluded_row_past_compact_after_gets_a_reason(tmp_path):
    root = tmp_path / "archive"
    missing = _row("missing", AT_COMPACT_CUTOFF, root)
    ambiguous = _row("dup", AT_COMPACT_CUTOFF, root)
    unrecorded = {"sessionId": "nopath", "archivedAt": AT_COMPACT_CUTOFF}
    _transcript(root, "nopath.jsonl")
    _transcript(root, "dup.jsonl", "one")
    _transcript(root, "dup.jsonl", "two")
    unsupported = {**_row("oc", AT_COMPACT_CUTOFF, root), "source": "opencode"}
    _transcript(root, "oc.jsonl")

    eligible, skipped = compaction_candidates(
        {"archived": [missing, ambiguous, unrecorded, unsupported]}, NOW, POLICY, root
    )

    assert eligible == []
    reasons = {row["sessionId"]: reason for row, reason in skipped}
    assert reasons["missing"] == "archived transcript not found under the archive"
    assert reasons["dup"].startswith("ambiguous archived transcript: 2 matches")
    assert reasons["nopath"] == "no recorded archivePath, so purge could not delete its files"
    assert reasons["oc"].startswith("unsupported source:")


@pytest.mark.parametrize(
    ("name", "expected"),
    [("a.jsonl", "a.compact.md"), ("rollout-1.jsonl.zst", "rollout-1.compact.md")],
)
def test_digest_path_sits_beside_the_transcript(tmp_path, name, expected):
    assert digest_path(tmp_path / name) == tmp_path / expected


def test_header_tolerates_a_row_without_thread():
    row = {
        "sessionId": "abc",
        "archivedAt": AT_COMPACT_CUTOFF,
        "archivePath": "/x/repo/abc.jsonl",
        "summary": "fixed the parser",
    }
    digest = Digest("## Summary\nBody text.", "m", 1, None, None, None)

    document = digest_document(row, digest, _stats(), "2026-11-28T10:00:00+00:00")

    header, body = document.split("\n---\n", 1)
    assert header.splitlines()[0] == "# fixed the parser"
    assert "- Session: claude-code:abc" in header
    assert "- Project: (unknown)" in header
    assert f"- Archived: {AT_COMPACT_CUTOFF}" in header
    assert "- Compacted: 2026-11-28T10:00:00+00:00" in header
    assert "- Model: openai/test-model (effort low)" in header
    assert "812,345 raw bytes → 90,123 readable chars → 8,800 digest chars" in header
    assert "(1.1% of raw, 9.8% of readable)" in header
    assert "- Redactions: 2" in header
    assert body.strip() == "## Summary\nBody text."


def test_an_untitled_row_is_listed_by_short_id_and_headed_by_its_full_id():
    sid = "0123456789abcdef-session"
    row = {"sessionId": sid, "archivedAt": AT_COMPACT_CUTOFF}
    digest = Digest("## Summary\nx", "m", 1, None, None, None)

    header = digest_document(row, digest, _stats(), "t").split("\n---\n", 1)[0]

    assert record_title(row) == "01234567"
    assert header.splitlines()[0] == f"# {sid}"


def test_header_names_the_thread_title_and_original_path():
    row = {
        "sessionId": "abc",
        "originalPath": "/proj/abc.jsonl",
        "thread": {"title": "parser-fix", "project": "/proj"},
    }
    digest = Digest("## Summary\nx", "m", 1, None, None, None)

    header = digest_document(row, digest, _stats(), "t").split("\n---\n", 1)[0]

    assert header.splitlines()[0] == "# parser-fix"
    assert "- Project: /proj" in header
    assert "- Original path: /proj/abc.jsonl" in header


def test_stage_then_publish_moves_the_temp_into_place(tmp_path):
    transcript = _transcript(tmp_path, "a.jsonl")

    staged = stage_digest(transcript, "doc")

    assert staged.name.startswith("a.compact.") and staged.suffix == ".tmp"
    assert publish_digest(staged, transcript, {}) == transcript.parent / "a.compact.md"
    assert (transcript.parent / "a.compact.md").read_text() == "doc"
    assert not staged.exists()


def test_publish_refuses_to_overwrite_a_digest_a_compacted_row_records(tmp_path):
    transcript = _transcript(tmp_path, "a.jsonl")
    digest_path(transcript).write_text("earlier")
    staged = stage_digest(transcript, "later")
    row = {"compactedAt": "2026-11-01", "compaction": {"digestSha256": document_sha256("earlier")}}

    with pytest.raises(RuntimeError, match="not overwriting"):
        publish_digest(staged, transcript, {"archived": [row]})

    assert digest_path(transcript).read_text() == "earlier"


def test_publish_replaces_a_digest_no_compacted_row_records(tmp_path):
    transcript = _transcript(tmp_path, "a.jsonl")
    digest_path(transcript).write_text("left by a crashed run")
    staged = stage_digest(transcript, "later")
    uncompacted = {"compaction": {"digestSha256": document_sha256("left by a crashed run")}}

    published = publish_digest(staged, transcript, {"archived": [uncompacted]})

    assert published.read_text() == "later"
    assert not staged.exists()


def test_publish_accepts_an_identical_existing_digest(tmp_path):
    transcript = _transcript(tmp_path, "a.jsonl")
    digest_path(transcript).write_text("same")
    staged = stage_digest(transcript, "same")

    assert publish_digest(staged, transcript, {}).read_text() == "same"
    assert not staged.exists()


def test_remove_originals_removes_transcript_and_companion_dir_and_keeps_summaries(tmp_path):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    (root / "repo" / "a" / "subagents").mkdir(parents=True)
    (root / "repo" / "a" / "subagents" / "s.jsonl").write_text("{}\n")
    (root / "repo" / "a.md").write_text("summary")
    row = _row("a", AT_COMPACT_CUTOFF, root)
    digest = _compact(row, transcript)
    messages: list[str] = []

    removed = remove_originals(row, root, messages.append)

    assert removed == 2 and messages == []
    assert not transcript.exists() and not (root / "repo" / "a").exists()
    assert (root / "repo" / "a.md").read_text() == "summary"
    assert digest.exists()


def test_remove_originals_refuses_a_digest_whose_hash_does_not_match(tmp_path):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    row = _row("a", AT_COMPACT_CUTOFF, root)
    digest = _compact(row, transcript)
    digest.write_text("tampered")
    messages: list[str] = []

    assert remove_originals(row, root, messages.append) is None

    assert transcript.exists()
    assert messages == [f"kept originals of a: digest {digest} does not match its recorded hash"]


def test_remove_originals_refuses_a_row_with_no_recorded_hash(tmp_path):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    row = _row("a", AT_COMPACT_CUTOFF, root)
    digest = _compact(row, transcript)
    del row["compaction"]["digestSha256"]
    messages: list[str] = []

    assert remove_originals(row, root, messages.append) is None

    assert transcript.exists()
    assert messages == [f"kept originals of a: digest {digest} does not match its recorded hash"]


def test_remove_originals_refuses_without_a_digest(tmp_path):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    row = _row("a", AT_COMPACT_CUTOFF, root)
    _compact(row, transcript).unlink()
    messages: list[str] = []

    assert remove_originals(row, root, messages.append) is None

    assert transcript.exists()
    assert messages == [f"kept originals of a: digest {digest_path(transcript)} is missing"]


def test_remove_originals_refuses_a_companion_outside_the_root(tmp_path):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("x")
    (root / "repo" / "a").symlink_to(elsewhere, target_is_directory=True)
    row = _row("a", AT_COMPACT_CUTOFF, root)
    _compact(row, transcript)
    messages: list[str] = []

    assert remove_originals(row, root, messages.append) is None

    assert transcript.exists() and (elsewhere / "keep.txt").exists()
    assert messages == [f"kept originals of a: {root / 'repo' / 'a'} is outside the archive root"]


def test_grace_expired_lists_compacted_rows_a_week_on_whatever_files_remain(tmp_path):
    root = tmp_path / "archive"
    week_ago = "2026-11-21T00:00:00+00:00"
    rows = [
        _row("due", "2026-01-01T00:00:00+00:00", root, compactedAt=week_ago),
        _row("young", "2026-01-01T00:00:00+00:00", root, compactedAt="2026-11-21T00:00:01+00:00"),
        _row("removed", "2026-01-01", root, compactedAt=week_ago, originalsRemovedAt=week_ago),
        _row("gone", "2026-01-01T00:00:00+00:00", root, compactedAt=week_ago),
        _row("plain", "2026-01-01T00:00:00+00:00", root),
    ]
    for sid in ("due", "young", "removed", "plain"):
        _transcript(root, f"{sid}.jsonl")

    due = grace_expired({"archived": rows}, NOW, root)

    assert [row["sessionId"] for row in due] == ["due", "gone"]


def test_remove_originals_finishes_an_interrupted_removal(tmp_path):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    (root / "repo" / "a").mkdir()
    (root / "repo" / "a" / "s.jsonl").write_text("{}\n")
    row = _row("a", AT_COMPACT_CUTOFF, root)
    _compact(row, transcript)
    transcript.unlink()
    messages: list[str] = []

    assert remove_originals(row, root, messages.append) == 1
    assert remove_originals(row, root, messages.append) == 0

    assert messages == [] and not (root / "repo" / "a").exists()


def test_remove_originals_keeps_the_transcript_while_a_companion_survives(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    (root / "repo" / "a").mkdir()
    row = _row("a", AT_COMPACT_CUTOFF, root)
    _compact(row, transcript)
    monkeypatch.setattr("ringleader.scanner.remove_companions", lambda paths: None)
    messages: list[str] = []

    assert remove_originals(row, root, messages.append) is None

    assert transcript.exists()
    assert messages == [f"kept the transcript of a: could not remove {root / 'repo' / 'a'}"]


def test_remove_originals_removes_both_compressed_forms(tmp_path):
    root = tmp_path / "archive"
    transcript = _transcript(root, "a.jsonl")
    zstd = _transcript(root, "a.jsonl.zst")
    row = _row("a", AT_COMPACT_CUTOFF, root)
    _compact(row, transcript)

    assert remove_originals(row, root, print) == 2

    assert not transcript.exists() and not zstd.exists()


def test_remove_originals_handles_a_compressed_only_transcript(tmp_path):
    root = tmp_path / "archive"
    zstd = _transcript(root, "a.jsonl.zst")
    row = _row("a", AT_COMPACT_CUTOFF, root)
    digest = _compact(row, zstd)

    assert remove_originals(row, root, print) == 1

    assert not zstd.exists() and digest == root / "repo" / "a.compact.md" and digest.exists()


def test_archived_digest_falls_back_to_a_unique_session_id_match(tmp_path):
    root = tmp_path / "archive"
    (root / "repo").mkdir(parents=True)
    digest = root / "repo" / "a.compact.md"
    digest.write_text("d")
    row = {"sessionId": "a", "archivePath": "/gone/archive/elsewhere/a.jsonl"}

    assert archived_digest(row, root) == digest
    (root / "other").mkdir()
    (root / "other" / "a.compact.md").write_text("d")
    assert archived_digest(row, root) is None


def _archived_session(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    root = archive_root()
    transcript = _transcript(root, "s1.jsonl", "proj")
    (root / "proj" / "s1").mkdir()
    (root / "proj" / "s1" / "note.txt").write_text("n")
    original = tmp_path / "proj" / "s1.jsonl"
    original.parent.mkdir()
    thread = {"sessionId": "s1", "source": "claude-code", "file": str(original)}
    row = {
        "sessionId": "s1",
        "source": "claude-code",
        "archivedAt": AT_COMPACT_CUTOFF,
        "archivePath": str(transcript),
        "originalPath": str(original),
        "thread": thread,
    }
    reg = {"version": 2, "threads": [], "archived": [row], "deleted": []}
    return reg, row, transcript, original


def test_restore_within_grace_restores_the_original_and_discards_the_digest(tmp_path):
    reg, row, transcript, original = _archived_session(tmp_path)
    digest = _compact(row, transcript)

    dest, _ = lifecycle.restore(reg, row)

    assert dest == str(original) and original.exists()
    assert (original.parent / "s1" / "note.txt").exists()
    assert not digest.exists()
    assert reg["archived"] == []
    assert [t["sessionId"] for t in reg["threads"]] == ["s1"]
    assert "compactedAt" not in row and "compaction" not in row


def test_restore_within_grace_handles_a_legacy_row_without_thread(tmp_path):
    reg, row, transcript, original = _archived_session(tmp_path)
    del row["thread"]
    digest = _compact(row, transcript)

    dest, _ = lifecycle.restore(reg, row)

    assert dest == str(original) and original.exists()
    assert not digest.exists()
    assert reg["archived"] == [] and "compactedAt" not in row


def test_restore_after_originals_were_removed_refuses_and_names_the_digest(tmp_path):
    reg, row, transcript, original = _archived_session(tmp_path)
    digest = _compact(row, transcript)
    assert remove_originals(row, archive_root(), print) == 2
    row["originalsRemovedAt"] = "2026-11-08T00:00:00+00:00"

    with pytest.raises(RuntimeError) as raised:
        lifecycle.restore(reg, row)

    assert str(raised.value) == (
        f"s1 was compacted on 2026-11-01; the transcript is gone — read {digest}, "
        "or `rl resume s1` starts a new session from it"
    )
    assert reg["archived"] == [row] and not original.exists()
