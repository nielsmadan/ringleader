from __future__ import annotations

import errno
import os
import shutil
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import zstandard
from ringleader import exclusions, overview, paths, registry
from ringleader.sources import codex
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
from tests.test_archive_recovery import (
    _add_codex_state_row,
    _codex_archived_flag,
    _sigkill_lifecycle,
)

WORKER = "worker-" + "a" * 32


@pytest.fixture
def rollouts(request):
    first = add("codex", "three-rollouts")
    thread_id = session_id("codex", "three-rollouts")
    root = Path(os.environ["CODEX_SESSIONS_DIR"])
    payload = first.read_bytes()
    second, third = (
        root
        / "2026"
        / "09"
        / f"{day:02d}"
        / (f"rollout-2026-09-{day:02d}T10-00-00-{thread_id}_{uuid.UUID(int=day)}{suffix}")
        for day, suffix in [(2, ".jsonl.zst"), (3, ".jsonl")]
    )
    for path in (second, third):
        path.parent.mkdir(parents=True)
        path.write_bytes(
            zstandard.ZstdCompressor().compress(payload) if path == second else payload
        )
        age(path, 30)
    files = (first, second, third)
    if getattr(request, "param", False):
        nested = tuple(root / WORKER / path.relative_to(root) for path in files)
        for part, destination in zip(files, nested, strict=True):
            _move_rollout(part, destination)
        files = nested
    return f"codex:{thread_id}", files


def _move_rollout(part, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    part.rename(destination)


def _ok(capsys, *args):
    code, out, err = rl(capsys, *args)
    assert code == 0, (out, err)
    return out, err


def _refresh(capsys, selector):
    _ok(capsys, "session", "refresh")
    reg = registry.load_registry(paths.default_registry())
    return registry.find_session(reg, selector)


def _put_in_archive(capsys, selector, files):
    _refresh(capsys, selector)
    _ok(capsys, "session", "archive", selector)
    reg = registry.load_registry(paths.default_registry())
    record = registry.find_session(reg, selector, bucket="archived")
    assert record is not None
    folder = Path(record["archivePath"]).parent
    assert sorted(folder.glob("*.jsonl*")) == sorted(folder / path.name for path in files)
    assert not any(path.exists() for path in files)
    return folder


def _expire(selector):
    reg = registry.load_registry(paths.default_registry())
    record = registry.find_session(reg, selector, bucket="archived")
    assert record is not None
    record["archivedAt"] = (datetime.now(UTC) - timedelta(days=60)).isoformat()
    registry.commit_registry(paths.default_registry(), reg)
    set_config(archive_compact_after="0", archive_delete_after="30d")


def test_archive_moves_every_part_and_hides_the_rollout_in_sqlite(capsys, rollouts):
    selector, files = rollouts
    sid = selector.partition(":")[2]
    db_path = _add_codex_state_row(sid, files[1].with_suffix(""))
    chosen = _refresh(capsys, selector)
    assert chosen["file"] == str(files[-1])
    _ok(capsys, "session", "archive", selector)
    assert sorted(p.name for p in paths.archive_root().rglob("*.jsonl*")) == sorted(
        p.name for p in files
    )
    assert not any(path.exists() for path in files)
    assert _codex_archived_flag(db_path, sid) == 1
    assert _refresh(capsys, selector) is None


@pytest.mark.parametrize("rollouts", [False, True], ids=["flat", "nested"], indirect=True)
def test_unarchive_restores_original_directories_and_contents(capsys, rollouts):
    selector, files = rollouts
    before = {path: path.read_bytes() for path in files}
    sid = selector.partition(":")[2]
    db_path = _add_codex_state_row(sid, files[1].with_suffix(""))
    _put_in_archive(capsys, selector, files)
    _ok(capsys, "session", "unarchive", selector)
    assert {path: path.read_bytes() for path in files if path.exists()} == before
    assert list(paths.archive_root().rglob("*.jsonl*")) == []
    assert _codex_archived_flag(db_path, sid) == 0


@pytest.mark.parametrize(
    ("relative", "message"),
    [
        ("other", "outside its dated directory"),
        ("2026/09/04", "outside its dated directory"),
        (f"{WORKER}/2026/09/03", "split across"),
    ],
    ids=["undated-primary", "mismatched-primary-date", "split-folders"],
)
def test_archive_refuses_invalid_group_without_moving_rollouts(capsys, rollouts, relative, message):
    selector, files = rollouts
    root = Path(os.environ["CODEX_SESSIONS_DIR"])
    misplaced = root / relative / files[-1].name
    _move_rollout(files[-1], misplaced)
    parts = (*files[:-1], misplaced)
    before = {part: part.read_bytes() for part in parts}
    sid = selector.partition(":")[2]
    db = _add_codex_state_row(sid, misplaced)
    assert _refresh(capsys, selector)["file"] == str(misplaced)

    code, _, err = rl(capsys, "session", "archive", selector)

    assert code == 1 and message in err
    assert {part: part.read_bytes() for part in parts} == before
    assert _codex_archived_flag(db, sid) == 0


@pytest.mark.parametrize(
    "relative",
    ["other", "2026/09/03", f"{WORKER}/2026/09/02"],
    ids=["undated", "mismatched-date", "other-folder"],
)
def test_picker_refuses_rollout_outside_the_sessions_dated_folder(rollouts, relative):
    selector, files = rollouts
    root = Path(os.environ["CODEX_SESSIONS_DIR"])
    sid = selector.partition(":")[2]
    other = root / relative / files[1].name
    _move_rollout(files[1], other)
    db = _add_codex_state_row(sid, other)

    with pytest.raises(codex.CodexStateError, match="picker path is outside"):
        codex.CodexSource(root).hide_from_picker(sid, str(files[-1]))

    assert _codex_archived_flag(db, sid) == 0


@pytest.mark.parametrize("recorded", [True, False], ids=["origins", "interrupted-archive"])
def test_unarchive_refuses_a_legacy_archive_with_rollouts_from_different_folders(
    capsys, rollouts, recorded
):
    selector, files = rollouts
    folder = _put_in_archive(capsys, selector, files)
    root = Path(os.environ["CODEX_SESSIONS_DIR"])
    nested_primary = root / WORKER / files[-1].relative_to(root)
    reg = registry.load_registry(paths.default_registry())
    record = registry.find_session(reg, selector, bucket="archived")
    assert record["originalPath"] == str(files[-1])
    record["originalPath"] = record["thread"]["file"] = str(nested_primary)
    originals = [*map(str, files[:-1]), str(nested_primary)]
    if recorded:
        record["originalRolloutPaths"] = originals
    else:
        del record["originalRolloutPaths"]
        stamps = record["thread"]["rolloutStamps"]
        stamps[str(nested_primary)] = stamps.pop(str(files[-1]))
    registry.commit_registry(paths.default_registry(), reg)
    before = {part: part.read_bytes() for part in folder.glob("*.jsonl*")}

    code, _, err = rl(capsys, "session", "unarchive", selector)

    assert code == 1 and "split across session folders" in err
    assert {part: part.read_bytes() for part in folder.glob("*.jsonl*")} == before


@pytest.mark.parametrize("rollouts", [True], ids=["nested"], indirect=True)
@pytest.mark.parametrize("command", ["delete", "prune"])
@pytest.mark.parametrize("layout", ["stray-copy", "split-folders"])
def test_remove_rollouts_across_folders_with_a_valid_picker(
    capsys, monkeypatch, rollouts, command, layout
):
    selector, files = rollouts
    root = Path(os.environ["CODEX_SESSIONS_DIR"])
    if layout == "stray-copy":
        stray = root / "backup" / files[0].name
        stray.parent.mkdir()
        shutil.copy2(files[0], stray)
        parts = (*files, stray)
    else:
        flat = root / files[0].relative_to(root / WORKER)
        _move_rollout(files[0], flat)
        parts = (flat, *files[1:])

    sid = selector.partition(":")[2]
    db = _add_codex_state_row(sid, files[1].with_suffix(""))
    assert _refresh(capsys, selector)["file"] == str(files[-1])

    if command == "delete":
        _ok(capsys, "session", "delete", selector)
    else:
        monkeypatch.setattr("builtins.input", lambda _: "y")
        _ok(capsys, "prune", "--delete")

    assert not any(part.exists() for part in parts)
    assert _codex_archived_flag(db, sid) == 1


@pytest.mark.parametrize("rollouts", [True], ids=["nested"], indirect=True)
@pytest.mark.parametrize("command", ["delete", "prune"])
def test_remove_rollouts_keeps_every_part_when_picker_refuses(
    capsys, monkeypatch, rollouts, command
):
    selector, files = rollouts
    root = Path(os.environ["CODEX_SESSIONS_DIR"])
    misplaced = root / "backup" / files[1].name
    _move_rollout(files[1], misplaced)
    sid = selector.partition(":")[2]
    db = _add_codex_state_row(sid, misplaced.with_suffix(""))
    before = {part: part.read_bytes() for part in (files[0], misplaced, files[2])}
    assert _refresh(capsys, selector)["file"] == str(files[-1])

    if command == "delete":
        code, _, err = rl(capsys, "session", "delete", selector)
        assert code == 1
    else:
        monkeypatch.setattr("builtins.input", lambda _: "y")
        _, err = _ok(capsys, "prune", "--delete")

    assert "Codex picker path is outside" in err
    assert {part: part.read_bytes() for part in before} == before
    assert _codex_archived_flag(db, sid) == 0


@pytest.mark.parametrize("verb", ["archive", "unarchive"])
def test_retry_completes_after_sigkill_between_rollouts(capsys, rollouts, verb):
    selector, files = rollouts
    before = {path.name: path.read_bytes() for path in files}
    _refresh(capsys, selector)
    if verb == "unarchive":
        folder = _put_in_archive(capsys, selector, files)
    else:
        folder = paths.archive_root() / "app"
    _sigkill_lifecycle(selector, paths.default_registry(), verb=verb, after_transcript=True)
    assert [p for p in files if p.exists()] == list(files[1:] if verb == "archive" else files)
    assert sorted(p.name for p in folder.glob("*.jsonl*")) == sorted(
        p.name for p in (files if verb == "archive" else files[1:])
    )
    for path in files:
        placed = path if path.exists() else folder / path.name
        assert placed.read_bytes() == before[path.name]
    _refresh(capsys, selector)
    _ok(capsys, "session", verb, selector)
    for path in files:
        placed = path if verb == "unarchive" else folder / path.name
        assert placed.read_bytes() == before[path.name]
        origin = path if verb == "archive" else folder / path.name
        assert not origin.exists()


@pytest.mark.parametrize("rollouts", [False, True], ids=["flat", "nested"], indirect=True)
@pytest.mark.parametrize("command", ["delete", "prune", "retention"])
def test_delete_prune_and_retention_remove_every_part(capsys, monkeypatch, rollouts, command):
    selector, files = rollouts
    sid = selector.partition(":")[2]
    db = _add_codex_state_row(sid, files[1].with_suffix(""))
    if command == "retention":
        _put_in_archive(capsys, selector, files)
        _expire(selector)
        _ok(capsys, "retention", "--apply", "--yes", "--limit", "0")
    else:
        _refresh(capsys, selector)
        if command == "delete":
            _ok(capsys, "session", "delete", selector)
        else:
            monkeypatch.setattr("builtins.input", lambda _: "y")
            _ok(capsys, "prune", "--delete")
    assert _codex_archived_flag(db, sid) == 1
    assert not any(path.exists() for path in files)
    assert list(paths.archive_root().rglob("*.jsonl*")) == []
    assert _refresh(capsys, selector) is None


@pytest.mark.parametrize("command", ["prune", "retention", "cleanup"])
def test_legacy_split_archive_keeps_every_part(capsys, monkeypatch, tmp_path, rollouts, command):
    selector, files = rollouts
    folder = _put_in_archive(capsys, selector, files)
    for path in files[:-1]:
        shutil.move(folder / path.name, path)
    retained = (*files[:-1], folder / files[-1].name)
    before = [path.read_bytes() for path in retained]
    _expire(selector)
    if command == "prune":
        monkeypatch.setattr("builtins.input", lambda _: "y")
        _, err = _ok(capsys, "prune", "--delete")
    elif command == "retention":
        _, err = _ok(capsys, "retention", "--apply", "--yes", "--limit", "0")
    else:
        set_presence()
        listed = allow(tmp_path, ("codex", selector.partition(":")[2]))
        code, result = rl_json(capsys, "cleanup", "apply", "--sessions", listed)
        assert code == 0, result
        err = result["sessions"][0]["reason"]
    assert [path.read_bytes() for path in retained] == before
    assert "split" in err


def test_excluding_a_rollout_folder_keeps_the_whole_thread_unopened(capsys, tmp_path, rollouts):
    selector, files = rollouts
    _refresh(capsys, selector)
    exclude(tmp_path, folders=[files[1].parent])
    with opened_files() as opened:
        _ok(capsys, "session", "refresh")
        code, _, err = rl(capsys, "session", "archive", selector)
        export_code, exported, export_err = rl(capsys, "data", "export", selector)
        overview, _ = _ok(capsys, "overview", "--no-scan", "--sessions", "--json")
    assert export_code == 1 and "excluded" in export_err
    assert "canary" not in exported
    assert selector.partition(":")[2] not in overview
    assert set(map(str, files)).isdisjoint(opened)
    assert code == 1 and "excluded" in err
    assert all(path.exists() for path in files)


def test_dual_forms_move_together_and_subagent_rollout_stays_live(capsys, rollouts):
    selector, files = rollouts
    first = files[0]
    twin = first.with_suffix(".jsonl.zst")
    twin.write_bytes(zstandard.ZstdCompressor().compress(first.read_bytes()))
    child = add("codex", "three-rollouts-child")
    parent_id = selector.partition(":")[2]
    child_rows = child.read_text().splitlines()
    child_rows[0] = child_rows[0].replace(
        '"source": "cli"', f'"source": {{"subagent": {{"parent_thread_id": "{parent_id}"}}}}'
    )
    child.write_text("\n".join(child_rows) + "\n")
    before_child = child.read_bytes()
    _refresh(capsys, selector)
    _ok(capsys, "session", "archive", selector)
    assert sorted(p.name for p in paths.archive_root().rglob("*.jsonl*")) == sorted(
        p.name for p in (*files, twin)
    )
    assert child.read_bytes() == before_child
    _ok(capsys, "session", "unarchive", selector)
    assert sorted(
        p.name for p in Path(os.environ["CODEX_SESSIONS_DIR"]).rglob("*.jsonl*")
    ) == sorted(p.name for p in (*files, twin, child))


def test_archive_checks_all_destinations_before_hiding_picker(capsys, rollouts):
    selector, files = rollouts
    sid = selector.partition(":")[2]
    db_path = _add_codex_state_row(sid, files[-1])
    _refresh(capsys, selector)
    collision = paths.archive_root() / "app" / files[1].name
    collision.parent.mkdir(parents=True)
    collision.write_bytes(b"keep the existing file")
    before = [p.read_bytes() for p in files]
    code, _, err = rl(capsys, "session", "archive", selector)
    assert code == 1 and "already exists" in err
    assert [p.read_bytes() for p in files] == before
    assert collision.read_bytes() == b"keep the existing file"
    assert _codex_archived_flag(db_path, sid) == 0


def test_delete_stops_at_failed_part_and_retries_from_the_registry(capsys, monkeypatch, rollouts):
    selector, files = rollouts
    _refresh(capsys, selector)
    unlink = Path.unlink

    def fail_on_second(path, *args, **kwargs):
        if path == files[1]:
            raise PermissionError(f"cannot remove {path.name}")
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as faults:
        faults.setattr(Path, "unlink", fail_on_second)
        code, _, err = rl(capsys, "session", "delete", selector)
    assert code == 1 and files[1].name in err and "kept the registry entry" in err.casefold()
    reg = registry.load_registry(paths.default_registry())
    assert registry.find_session(reg, selector)["file"] == str(files[-1])
    assert sorted(p for p in files if p.exists()) == list(files[1:])
    _ok(capsys, "session", "delete", selector)
    assert _refresh(capsys, selector) is None


@pytest.mark.parametrize("verb", ["archive", "unarchive"])
def test_retry_completes_after_sigkill_between_link_and_unlink(
    capsys, monkeypatch, tmp_path, rollouts, verb
):
    selector, files = rollouts
    _refresh(capsys, selector)
    if verb == "unarchive":
        folder = _put_in_archive(capsys, selector, files)
        _expire(selector)
    else:
        folder = paths.archive_root() / "app"
    _sigkill_lifecycle(selector, paths.default_registry(), verb=verb, after_link=True)
    assert files[0].samefile(folder / files[0].name)
    existing = [p for p in (*files, *(folder / f.name for f in files)) if p.exists()]
    before = {path: path.read_bytes() for path in existing}
    _refresh(capsys, selector)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    _ok(capsys, "prune", "--delete")
    set_presence()
    listed = allow(tmp_path, ("codex", selector.partition(":")[2]))
    code, report = rl_json(capsys, "cleanup", "apply", "--sessions", listed)
    assert code == 0, report
    assert report["sessions"][0]["reason"] == "split_archive"
    assert {path: path.read_bytes() for path in existing} == before
    _ok(capsys, "session", verb, selector)
    for path in files:
        landing = path if verb == "unarchive" else folder / path.name
        origin = path if verb == "archive" else folder / path.name
        assert landing.read_bytes() == before[landing if landing in before else origin]
        assert not origin.exists()


def test_failed_link_leaves_all_sources_and_picker_in_place(capsys, monkeypatch, rollouts):
    selector, files = rollouts
    sid = selector.partition(":")[2]
    db_path = _add_codex_state_row(sid, files[-1])
    _refresh(capsys, selector)
    link = os.link

    def fail_link(source, destination, **kwargs):
        if source == files[1]:
            raise OSError(errno.EXDEV, "different filesystem")
        return link(source, destination, **kwargs)

    monkeypatch.setattr(os, "link", fail_link)
    code, _, err = rl(capsys, "session", "archive", selector)
    assert code == 1 and "different filesystem" in err
    assert [p for p in files if p.exists()] == list(files)
    assert list(paths.archive_root().rglob("*.jsonl*")) == []
    assert _codex_archived_flag(db_path, sid) == 0


def test_single_rollout_still_moves_across_filesystems(capsys, monkeypatch):
    first = add("codex", "single-rollout")
    selector = f"codex:{session_id('codex', 'single-rollout')}"
    before = first.read_bytes()
    _refresh(capsys, selector)
    rename = os.rename

    def cross_device(source, destination, **kwargs):
        if Path(source).name == first.name:
            raise OSError(errno.EXDEV, "different filesystem")
        return rename(source, destination, **kwargs)

    monkeypatch.setattr(os, "rename", cross_device)
    _ok(capsys, "session", "archive", selector)
    [saved] = paths.archive_root().rglob(first.name)
    assert saved.read_bytes() == before
    _ok(capsys, "session", "unarchive", selector)
    assert first.read_bytes() == before


def test_prune_reports_the_sum_of_rollout_turns_and_sizes(capsys, rollouts):
    selector, files = rollouts
    _refresh(capsys, selector)
    out, _ = _ok(capsys, "prune")
    assert f"{overview.human_size(sum(p.stat().st_size for p in files))}, 6 msgs" in out
    out, _ = _ok(capsys, "prune", "--max-turns", "6")
    assert "nothing to prune" in out


@pytest.mark.parametrize("when", ["after_refresh", "at_prompt"])
def test_prune_keeps_a_sibling_changed_since_the_scan(capsys, monkeypatch, rollouts, when):
    selector, files = rollouts
    _refresh(capsys, selector)

    def edit():
        with files[0].open("ab") as handle:
            handle.write(b"{}\n")
        age(files[0], 30)

    def confirm(_):
        if when == "at_prompt":
            edit()
        return "y"

    if when == "after_refresh":
        edit()
    monkeypatch.setattr("builtins.input", confirm)
    _, err = _ok(capsys, "prune", "--delete")
    assert "Codex rollouts changed" in err
    assert [p for p in files if p.exists()] == list(files)
    assert files[0].read_bytes().endswith(b"{}\n")


@pytest.mark.parametrize("rollouts", [False, True], ids=["flat", "nested"], indirect=True)
def test_unattended_cleanup_skips_multipart_judgment_without_opening_it(capsys, tmp_path, rollouts):
    selector, files = rollouts
    set_presence()
    listed = allow(tmp_path, ("codex", selector.partition(":")[2]))
    with opened_files() as opened:
        code, result = rl_json(capsys, "cleanup", "apply", "--sessions", listed)
    assert code == 0, result
    assert result["sessions"] == [
        {"id": selector, "outcome": None, "result": "skipped", "reason": "multiple_rollouts"}
    ]
    assert set(map(str, files)).isdisjoint(opened)


def test_cleanup_archives_both_forms_of_a_nested_rollout(capsys, tmp_path):
    flat = add("codex", "both-forms")
    sid = session_id("codex", "both-forms")
    root = Path(os.environ["CODEX_SESSIONS_DIR"])
    live = root / WORKER / flat.relative_to(root)
    _move_rollout(flat, live)
    compressed = live.with_suffix(".jsonl.zst")
    compressed.write_bytes(zstandard.ZstdCompressor().compress(live.read_bytes()))
    age(compressed, 30)
    set_presence()
    listed = allow(tmp_path, ("codex", sid))

    selector = f"codex:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", selector, "--sessions", listed)
    assert code == 0, doc
    code, doc = rl_json(
        capsys, "cleanup", "record", selector, "--sessions", listed,
        "--outcome", "nothing", "--if-fingerprint", doc["fingerprint"],
    )  # fmt: skip
    assert code == 0, doc

    code, result = rl_json(capsys, "cleanup", "apply", "--sessions", listed)

    assert code == 0 and result["sessions"][0]["result"] == "archived", result
    assert {path.name for path in paths.archive_root().rglob("*.jsonl*")} == {
        live.name,
        compressed.name,
    }
    assert not live.exists() and not compressed.exists()


def test_unarchive_refuses_an_independent_alternate_form(capsys, rollouts):
    selector, files = rollouts
    folder = _put_in_archive(capsys, selector, files)
    collision = files[1].with_suffix("")
    collision.write_bytes(b"new plain content")
    code, _, err = rl(capsys, "session", "unarchive", selector)
    assert code == 1 and "already exists" in err
    assert collision.read_bytes() == b"new plain content"
    assert sorted(p.name for p in folder.glob("*.jsonl*")) == sorted(p.name for p in files)


def test_retention_skips_compaction_for_a_multipart_thread(capsys, monkeypatch, rollouts):
    selector, files = rollouts
    folder = _put_in_archive(capsys, selector, files)
    _expire(selector)
    set_config(archive_compact_after="7d", archive_delete_after="90d")
    monkeypatch.setattr(
        "ringleader.commands.retention.fetch_pricing",
        lambda _: pytest.fail("must skip before querying the provider"),
    )
    out, _ = _ok(capsys, "retention", "--apply", "--yes", "--no-delete")
    assert "compaction requires one Codex rollout. Kept all parts" in out
    assert sorted(p.name for p in folder.glob("*.jsonl*")) == sorted(p.name for p in files)


def test_prune_keeps_an_old_part_added_after_scan(capsys, rollouts):
    selector, files = rollouts
    _refresh(capsys, selector)
    added = files[0].with_stem(files[0].stem + f"_{uuid.UUID(int=4)}")
    added.write_bytes(files[0].read_bytes())
    age(added, 30)
    _, err = _ok(capsys, "prune", "--delete")
    assert "Codex rollouts changed since the scan" in err
    assert [p for p in (*files, added) if p.exists()] == [*files, added]


def test_prune_checks_for_an_excluded_part_again_after_confirmation(capsys, tmp_path, monkeypatch):
    first = add("codex", "late-excluded")
    sid = session_id("codex", "late-excluded")
    folder = first.parent.parent / "02"
    folder.mkdir()
    late = folder / f"rollout-2026-09-02T10-00-00-{sid}_{uuid.UUID(int=2)}.jsonl"
    payload = first.read_bytes()
    db = _add_codex_state_row(sid, first)
    exclude(tmp_path, folders=[folder])
    _refresh(capsys, f"codex:{sid}")

    def confirm(prompt):
        assert "delete 1 sessions" in prompt
        late.write_bytes(payload)
        return "y"

    monkeypatch.setattr("builtins.input", confirm)
    with opened_files() as opened:
        out, err = _ok(capsys, "prune", "--delete")
    assert "deleted 0 sessions, skipped 1" in out
    assert f"codex:{sid} is an excluded session" in err
    assert [first.read_bytes(), late.read_bytes()] == [payload, payload]
    assert _codex_archived_flag(db, sid) == 0
    assert [path for path in opened if path in {str(first), str(late)}] == [str(late)]


def test_refresh_keeps_a_sibling_seen_after_excluded_folders_were_checked(
    capsys, tmp_path, monkeypatch
):
    first = add("codex", "late-inventory")
    sid = session_id("codex", "late-inventory")
    selector = f"codex:{sid}"
    before = _refresh(capsys, selector)
    folder = first.parent.parent / "02"
    folder.mkdir()
    late = folder / f"rollout-2026-09-02T10-00-00-{sid}_{uuid.UUID(int=2)}.jsonl"
    payload = first.read_bytes()
    exclude(tmp_path, folders=[folder])
    expand = codex.include_excluded_rollouts

    def add_sibling(*args, **kwargs):
        visible = expand(*args, **kwargs)
        if not late.exists():
            late.write_bytes(payload)
        return visible

    monkeypatch.setattr(codex, "include_excluded_rollouts", add_sibling)
    with opened_files() as opened:
        _ok(capsys, "session", "refresh")
    after = registry.load_registry(paths.default_registry())["threads"]
    assert after == [before]
    assert [path for path in opened if path in {str(first), str(late)}] == [str(late)]


@pytest.mark.parametrize("command", ["refresh", "prune", "cleanup"])
def test_codex_survey_walks_each_store_once(capsys, tmp_path, monkeypatch, command):
    names = [f"survey-{n}" for n in range(12)]
    files = [add("codex", name) for name in names]
    listed = allow(tmp_path, *(("codex", session_id("codex", name)) for name in names))
    live = Path(os.environ["CODEX_SESSIONS_DIR"]).resolve()
    archive = paths.archive_root().resolve()
    folder = files[0].parent.parent / "02"
    folder.mkdir()
    exclude(tmp_path, folders=[folder])
    set_presence()
    _ok(capsys, "session", "refresh")
    walks: Counter[Path] = Counter()
    walk_names = codex._rollout_names
    walk_stored = codex.stored_rollouts

    def names_walk(root, recursive, **kwargs):
        walks[root.resolve()] += 1
        return walk_names(root, recursive, **kwargs)

    def stored_walk(root):
        walks[root.resolve()] += 1
        return walk_stored(root)

    monkeypatch.setattr(codex, "_rollout_names", names_walk)
    monkeypatch.setattr(codex, "stored_rollouts", stored_walk)
    if command == "refresh":
        _ok(capsys, "session", "refresh")
    elif command == "prune":
        out, _ = _ok(capsys, "prune")
        assert "12 sessions," in out
    else:
        code, result = rl_json(capsys, "cleanup", "list", "--sessions", listed, "--limit", "20")
        assert code == 0, result
        assert len(result["items"]) == len(names)
    assert walks[live] == 1
    assert walks[archive] == (0 if command == "refresh" else 1)
    assert walks[folder.resolve()] == 1


def test_reading_a_changed_exclusion_list_replaces_the_survey_result(tmp_path):
    first = add("codex", "changed-list")
    sid = session_id("codex", "changed-list")
    exclude(tmp_path, folders=[tmp_path / "outside"])
    with exclusions.rollout_snapshot():
        assert not exclusions.current().covers_session("codex", sid)
        exclude(tmp_path, folders=[first.parent])
        assert exclusions.current().covers_session("codex", sid)


def test_survey_uses_fresh_ids_when_an_excluded_folder_keeps_changing(
    tmp_path, monkeypatch, rollouts
):
    selector, files = rollouts
    folder = files[1].parent.resolve()
    exclude(tmp_path, folders=[folder])
    directory_stamp = exclusions._directory_stamp

    def changing_stamp(path):
        if path == folder:
            st = path.stat()
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        return directory_stamp(path)

    monkeypatch.setattr(exclusions, "_directory_stamp", changing_stamp)
    with exclusions.rollout_snapshot():
        assert exclusions.current().native_ids("codex") == (selector.partition(":")[2],)


@pytest.mark.parametrize("command", ["refresh", "cleanup"])
def test_survey_rechecks_excluded_descendants_before_opening_the_next_thread(
    capsys, tmp_path, monkeypatch, command
):
    first, second = sorted(add("codex", name) for name in ("survey-first", "survey-second"))
    first_name = codex.parse_codex_rollout(first)
    second_name = codex.parse_codex_rollout(second)
    folder = second.parent.parent / "02"
    nested = folder / "nested"
    nested.mkdir(parents=True)
    late = nested / f"rollout-2026-09-02T10-00-00-{second_name.thread_id}_{uuid.UUID(int=2)}.jsonl"
    exclude(tmp_path, folders=[folder])
    listed = allow(tmp_path, ("codex", first_name.thread_id), ("codex", second_name.thread_id))
    set_presence()
    payload = second.read_bytes()
    header = codex._header

    def add_sibling(path):
        if path == first and not late.exists():
            late.write_bytes(payload)
        return header(path)

    monkeypatch.setattr(codex, "_header", add_sibling)
    with opened_files() as opened:
        if command == "refresh":
            _ok(capsys, "session", "refresh")
            threads = registry.load_registry(paths.default_registry())["threads"]
            assert [thread["sessionId"] for thread in threads] == [first_name.thread_id]
        else:
            code, result = rl_json(capsys, "cleanup", "list", "--sessions", listed)
            assert code == 0, result
            assert result["skipped"] == [
                {"id": f"codex:{second_name.thread_id}", "reason": "excluded"}
            ]
    assert [path for path in opened if path in {str(second), str(late)}] == [str(late)]


def test_prune_uses_the_newest_write_across_rollouts(capsys, rollouts):
    selector, files = rollouts
    age(files[0], 1)
    _refresh(capsys, selector)
    out, _ = _ok(capsys, "prune", "--delete")
    assert "nothing to prune" in out
    assert [p for p in files if p.exists()] == list(files)


def test_retention_honors_the_original_folder_of_an_archived_part(capsys, tmp_path, rollouts):
    selector, files = rollouts
    folder = _put_in_archive(capsys, selector, files)
    _expire(selector)
    exclude(tmp_path, folders=[files[1].parent])
    with opened_files() as opened:
        _ok(capsys, "retention", "--apply", "--yes", "--limit", "0")
    originals = [folder / p.name for p in files]
    assert sorted(folder.glob("*.jsonl*")) == sorted(originals)
    assert set(map(str, originals)).isdisjoint(opened)


def test_cleanup_read_skips_an_archived_multipart_thread(capsys, tmp_path, rollouts):
    selector, files = rollouts
    folder = _put_in_archive(capsys, selector, files)
    listed = allow(tmp_path, ("codex", selector.partition(":")[2]))
    with opened_files() as opened:
        code, _, err = rl(capsys, "cleanup", "read", selector, "--sessions", listed)
    assert code == 1 and "multiple_rollouts" in err
    assert {str(folder / p.name) for p in files}.isdisjoint(opened)
