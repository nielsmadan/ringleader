import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from ringleader import codex_history, paths, registry, scanner
from tests.cleanup_world import (
    add,
    age,
    allow,
    exclude,
    opened_files,
    rl,
    rl_json,
    session_id,
    set_config,
    set_presence,
)
from tests.test_archive_recovery import _add_codex_state_row, _codex_archived_flag
from tests.test_codex_rollout_lifecycle import _expire, _ok


def _sid(name):
    return session_id("codex", name)


def _link(path, base, *, instructions=""):
    header, *body = path.read_text().splitlines()
    row = json.loads(header)
    row["payload"]["history_mode"] = "paginated"
    if instructions:
        row["payload"]["base_instructions"] = instructions
    row["payload"]["history_base"] = {
        "thread_id": base,
        "end_ordinal_exclusive": 3,
        "end_byte_offset": 300,
    }
    path.write_text("\n".join([json.dumps(row), *body]) + "\n")
    age(path, 30)


@pytest.mark.parametrize("verb", ["archive", "delete", "finish", "complete"])
def test_single_operation_reports_the_fork(capsys, verb):
    original = add("codex", "original")
    fork = add("codex", "fork")
    _link(fork, _sid("original"))
    _ok(capsys, "session", "refresh")
    extra = ("--force",) if verb == "finish" else ()
    code, _, error = rl(capsys, "session", verb, _sid("original"), *extra)
    assert (code, original.exists(), _sid("fork") in error) == (1, True, True)
    thread = registry.find_session(
        registry.load_registry(paths.default_registry()), _sid("original")
    )
    assert thread is not None and not thread.get("finishOnExit")


@pytest.mark.parametrize("at_prompt", [False, True])
def test_fork_created_after_scan_stops_prune_and_delete(capsys, monkeypatch, at_prompt):
    original = add("codex", "original")
    _ok(capsys, "session", "refresh")

    def fork():
        _link(add("codex", "fork"), _sid("original"))
        return "y"

    if not at_prompt:
        fork()
    monkeypatch.setattr("builtins.input", (lambda _: fork()) if at_prompt else (lambda _: "y"))
    _, error = _ok(capsys, "prune", "--delete")
    assert original.exists() and _sid("fork") in error
    _ok(capsys, "session", "refresh")
    _ok(capsys, "session", "delete", _sid("fork"))
    _ok(capsys, "session", "delete", _sid("original"))
    assert {
        row["sessionId"] for row in registry.load_registry(paths.default_registry())["deleted"]
    } == {_sid("fork"), _sid("original")}


@pytest.mark.parametrize("archive_fork", [False, True])
def test_archived_original_is_not_purged(capsys, archive_fork):
    original = add("codex", "original")
    _ok(capsys, "session", "refresh")
    _ok(capsys, "session", "archive", _sid("original"))
    fork = add("codex", "fork")
    _link(fork, _sid("original"))
    if archive_fork:
        _ok(capsys, "session", "refresh")
        _ok(capsys, "session", "archive", _sid("fork"))
    _expire(_sid("original"))
    _, error = _ok(capsys, "retention", "--apply", "--yes", "--limit", "0")
    assert [path.name for path in paths.archive_root().rglob(original.name)] == [original.name]
    assert _sid("fork") in error


def test_sweep_rechecks_history_after_finish(capsys):
    original = add("codex", "original")
    _ok(capsys, "session", "refresh")
    _ok(capsys, "session", "finish", _sid("original"), "--force")
    fork = add("codex", "fork")
    _link(fork, _sid("original"))
    code, _, error = rl(capsys, "session", "sweep", "--grace", "0")
    assert (code, original.exists(), _sid("fork") in error) == (1, True, True)


@pytest.mark.parametrize("resume_batch", [False, True])
def test_multiple_archives_put_the_full_chain_in_order(capsys, resume_batch):
    original = add("codex", "original")
    fork = add("codex", "fork")
    grandchild = add("codex", "grandchild")
    _link(fork, _sid("original"))
    _link(grandchild, _sid("fork"))
    _ok(capsys, "session", "refresh")
    if resume_batch:
        _ok(capsys, "session", "archive", _sid("grandchild"))
    output, _ = _ok(
        capsys, "session", "archive", _sid("original"), _sid("fork"), _sid("grandchild")
    )
    expected = ["fork", "original"] if resume_batch else ["grandchild", "fork", "original"]
    assert [line.split()[1] for line in output.splitlines()] == [_sid(name) for name in expected]
    assert sorted(p.name for p in paths.archive_root().rglob("*.jsonl")) == sorted(
        p.name for p in (original, fork, grandchild)
    )


def test_cleanup_reports_the_unlisted_fork(capsys, tmp_path):
    set_presence()
    original = add("codex", "original")
    fork = add("codex", "fork")
    _link(fork, _sid("original"))
    with fork.open("ab") as transcript:
        transcript.write(b"\xff\n")
    selector = f"codex:{_sid('original')}"
    listed = allow(tmp_path, ("codex", _sid("original")))
    for verb in ("list", "apply"):
        code, result = rl_json(capsys, "cleanup", verb, "--sessions", listed)
        assert code == 0, result
        [row] = result["skipped" if verb == "list" else "sessions"]
        assert (row["id"], row["reason"], _sid("fork") in row["detail"]) == (
            selector,
            "fork_history",
            True,
        )
    assert original.is_file()


@pytest.mark.parametrize("verb", ["archive", "delete"])
def test_excluded_fork_is_unopened_and_warning_never_names_it(capsys, tmp_path, verb):
    original = add("codex", "original")
    fork = add("codex", "fork")
    _link(fork, _sid("original"))
    _ok(capsys, "session", "refresh")
    exclude(tmp_path, sessions=[("codex", _sid("fork"))])
    with opened_files() as opened:
        output, error = _ok(capsys, "session", verb, _sid("original"))
    assert str(fork) not in opened
    assert _sid("fork") not in output + error
    assert "excluded Codex sessions were not checked" in error
    assert not original.exists()
    assert len(list(paths.archive_root().rglob(original.name))) == int(verb == "archive")


@pytest.mark.parametrize(
    "bad_header", ["corrupt", "undecodable", "malformed_base", "blank_first_row"]
)
def test_unreadable_history_blocks_deletion_until_repaired(capsys, bad_header):
    original = add("codex", "original")
    broken = add("codex", "broken")
    _ok(capsys, "session", "refresh")
    before = broken.read_bytes()
    if bad_header == "malformed_base":
        _link(broken, " ")
    elif bad_header == "undecodable":
        broken.write_bytes(b'{"type":"session_meta","payload":{"instructions":"\xff"}}\n')
    else:
        broken.write_bytes(
            b"\n" + before if bad_header == "blank_first_row" else b"not a Codex header\n"
        )
    if bad_header == "blank_first_row":
        _ok(capsys, "session", "refresh")
        _, error = _ok(capsys, "prune")
        assert broken.name in error
    code, _, error = rl(capsys, "session", "delete", _sid("original"))
    assert (code, original.is_file(), broken.name in error) == (1, True, True)
    broken.write_bytes(before)
    _ok(capsys, "session", "delete", _sid("original"))
    assert (broken.is_file(), original.is_file()) == (True, False)


def test_reference_to_a_compressed_revert_rollout_in_native_archive(capsys):
    import zstandard

    original = add("codex", "original")
    revert_id = str(UUID(int=83))
    revert = original.with_stem(f"{original.stem}_{revert_id}").with_suffix(".jsonl.zst")
    revert.write_bytes(zstandard.ZstdCompressor().compress(original.read_bytes()))
    age(revert, 30)
    fork = add("codex", "fork")
    _link(fork, revert_id)
    native_archive = Path(os.environ["CODEX_SESSIONS_DIR"]).parent / "archived_sessions"
    native_archive.mkdir()
    fork.rename(native_archive / fork.name)
    _ok(capsys, "session", "refresh")
    code, _, error = rl(capsys, "session", "archive", _sid("original"))
    assert (code, revert.is_file(), _sid("fork") in error) == (1, True, True)


@pytest.mark.parametrize("late", ["unreadable", "fork", "target_write", "picker_restore_fails"])
def test_cleanup_rechecks_forks_and_target_before_delete(capsys, tmp_path, monkeypatch, late):
    original = add("codex", "original", turns=0)
    other = add("codex", "other")
    set_config(cleanup_delete=True)
    set_presence()
    listed = allow(tmp_path, ("codex", _sid("original")))
    selector = f"codex:{_sid('original')}"
    code, read = rl_json(capsys, "cleanup", "read", selector, "--sessions", listed)
    assert code == 0, read
    _ok(
        capsys,
        "cleanup",
        "record",
        selector,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        read["fingerprint"],
    )
    db = _add_codex_state_row(_sid("original"), original)
    hide = scanner.hide_from_picker
    check = codex_history.References.check

    def before_hide(thread):
        if late == "fork":
            _link(other, _sid("original"))
        elif late in ("unreadable", "picker_restore_fails"):
            other.write_bytes(b"not a Codex header\n")
        return hide(thread)

    def after_scan(self, *args, **kwargs):
        result = check(self, *args, **kwargs)
        if late == "target_write" and _codex_archived_flag(db, _sid("original")) == 1:
            with original.open("ab") as transcript:
                transcript.write(b'{"new":"message during history scan"}\n')
        return result

    def fail_restore(*_args):
        raise OSError("picker restore failed")

    monkeypatch.setattr(scanner, "hide_from_picker", before_hide)
    monkeypatch.setattr(codex_history.References, "check", after_scan)
    if late == "picker_restore_fails":
        monkeypatch.setattr(scanner, "show_in_picker", fail_restore)
    code, result = rl_json(capsys, "cleanup", "apply", "--sessions", listed)
    assert code == 0, result
    [row] = result["sessions"]
    if late == "unreadable":
        assert row["result"] == "archived" and other.name in row["detail"]
        assert [path.name for path in paths.archive_root().rglob(original.name)] == [original.name]
    elif late == "picker_restore_fails":
        assert (row["result"], original.exists()) == ("failed", True)
    else:
        expected = "fork_history" if late == "fork" else "changed"
        assert (row["result"], row["reason"], original.exists()) == ("skipped", expected, True)
        assert _codex_archived_flag(db, _sid("original")) == 0


def test_grace_removal_keeps_an_original_needed_by_a_fork(capsys):
    from ringleader.compaction.apply import digest_path, document_sha256

    add("codex", "original")
    _ok(capsys, "session", "refresh")
    _ok(capsys, "session", "archive", _sid("original"))
    reg = registry.load_registry(paths.default_registry())
    [record] = reg["archived"]
    transcript = Path(record["archivePath"])
    document = "# Compacted\n"
    digest_path(transcript).write_text(document)
    record["compactedAt"] = (datetime.now(UTC) - timedelta(days=14)).isoformat()
    record["compaction"] = {"digestSha256": document_sha256(document)}
    registry.commit_registry(paths.default_registry(), reg)
    _link(add("codex", "fork"), _sid("original"))
    _, error = _ok(capsys, "retention", "--apply", "--yes", "--limit", "0")
    assert transcript.is_file() and _sid("fork") in error


@pytest.mark.parametrize("dotted_record", [False, True])
def test_delete_checks_forks_in_a_previously_selected_archive(capsys, tmp_path, dotted_record):
    original = add("codex", "original")
    fork = add("codex", "fork")
    _link(fork, _sid("original"))
    _ok(capsys, "session", "refresh")
    default_archive = paths.archive_root()
    other = (
        default_archive / ".." / "other-archive" if dotted_record else tmp_path / "other-archive"
    )
    _ok(capsys, "session", "archive", _sid("fork"), "--archive-root", str(other))
    other = other.resolve()
    if dotted_record:
        reg = registry.load_registry(paths.default_registry())
        [entry] = reg["archived"]
        archive = Path(entry["archivePath"])
        entry["archivePath"] = str(default_archive / ".." / archive.relative_to(other.parent))
        registry.commit_registry(paths.default_registry(), reg)
    code, _, error = rl(capsys, "session", "delete", _sid("original"))
    assert (code, original.exists(), _sid("fork") in error) == (1, True, True)
    assert [path.name for path in other.rglob(fork.name)] == [fork.name]


def test_archive_checks_indirect_dependencies_through_an_archived_fork(capsys):
    original = add("codex", "original")
    fork = add("codex", "fork")
    _link(fork, _sid("original"))
    _ok(capsys, "session", "refresh")
    _ok(capsys, "session", "archive", _sid("fork"))
    grandchild = add("codex", "grandchild")
    old_name = grandchild.with_name(grandchild.name.replace("2026-09-01", "2026-01-01"))
    grandchild.rename(old_name)
    _link(old_name, _sid("fork"))
    code, _, error = rl(capsys, "session", "archive", _sid("original"))
    assert (code, original.exists(), _sid("grandchild") in error) == (1, True, True)


@pytest.mark.parametrize("verb", ["archive", "delete"])
@pytest.mark.parametrize("late_write", [False, True])
def test_guarded_archive_and_delete_report_a_refusal(capsys, verb, late_write, monkeypatch):
    original = add("codex", "original")
    _link(add("codex", "fork"), _sid("original"))
    set_presence()
    _ok(capsys, "session", "refresh")
    check = codex_history.References.check

    def after_scan(self, *args, **kwargs):
        result = check(self, *args, **kwargs)
        with original.open("ab") as transcript:
            transcript.write(b'{"new":"message during history scan"}\n')
        return result

    if late_write:
        monkeypatch.setattr(codex_history.References, "check", after_scan)
    thread = registry.find_session(
        registry.load_registry(paths.default_registry()), _sid("original")
    )
    code, result = rl_json(
        capsys,
        "session",
        verb,
        f"codex:{_sid('original')}",
        "--if-mtime",
        thread["mtime"],
        "--if-fingerprint",
        thread["fileFingerprint"],
    )
    expected = "changed" if late_write else "lifecycle_blocked"
    assert (code, result["status"], result["code"]) == (0, "refused", expected)
    reason = "changed since you looked" if late_write else _sid("fork")
    assert reason in result["reason"] and original.is_file()


def test_archive_reads_a_large_valid_reference_header(capsys):
    original = add("codex", "original")
    _link(add("codex", "fork"), _sid("original"), instructions="x" * (4 * 1024 * 1024))
    _ok(capsys, "session", "refresh")
    code, _, error = rl(capsys, "session", "archive", _sid("original"))
    assert (code, original.exists(), _sid("fork") in error) == (1, True, True)


@pytest.mark.parametrize("header", ["legacy", "state", "empty", "unrelated_record"])
def test_headers_without_a_history_reference_leave_other_sessions_deletable(capsys, header):
    original = add("codex", "original")
    other = add("codex", "other")
    legacy = {"id": _sid("other"), "timestamp": "2025-06-01T10:00:00Z", "instructions": None}
    rows = {
        "legacy": [legacy],
        "state": [{"record_type": "state"}, legacy],
        "empty": [],
        "unrelated_record": [{"type": "event_msg", "payload": {"type": "user_message"}}],
    }
    contents = "".join(json.dumps(row) + "\n" for row in rows[header])
    other.write_text(contents)
    _ok(capsys, "session", "refresh")
    output, _ = _ok(capsys, "session", "delete", _sid("original"))
    assert output == f"deleted {_sid('original')}\n"
    assert not original.exists() and other.read_text() == contents


def test_prune_reuses_headers_but_reloads_a_changed_fork(capsys, monkeypatch):
    first = add("codex", "first")
    age(first, 40)
    original = add("codex", "original")
    fork = add("codex", "fork")
    unrelated = add("codex", "unrelated")
    _link(fork, _sid("nonexistent"))
    age(fork, 0)
    age(unrelated, 0)
    before = fork.stat()
    contents = fork.read_bytes()
    _ok(capsys, "session", "refresh")

    reads = []
    read_header = codex_history.read_history_base
    unlink = Path.unlink

    def record_read(path):
        reads.append(path)
        return read_header(path)

    def remove_and_update(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == first:
            fork.write_bytes(
                contents.replace(_sid("nonexistent").encode(), _sid("original").encode())
            )
            os.utime(fork, ns=(before.st_atime_ns, before.st_mtime_ns))

    monkeypatch.setattr(codex_history, "read_history_base", record_read)
    monkeypatch.setattr(Path, "unlink", remove_and_update)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    output, error = _ok(capsys, "prune", "--delete")
    assert "deleted 1 sessions, skipped 1" in output
    assert _sid("fork") in error and original.is_file()
    assert reads.count(fork) == 2
    assert reads.count(unrelated) == 1
