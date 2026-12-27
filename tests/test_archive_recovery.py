from __future__ import annotations

import hashlib
import json
import os
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest
import zstandard
from ringleader import archive_paths, lifecycle, paths, registry, scanner
from ringleader.compaction.apply import digest_path
from tests.cleanup_world import (
    AGENTS,
    add,
    allow,
    exclude,
    opened_files,
    owned_files,
    rl,
    rl_json,
    session_id,
    set_config,
    set_presence,
    snapshot,
)

REPO = Path(__file__).resolve().parent.parent

_KILL_RUNNER = """\
import os, signal, sys
from pathlib import Path
from ringleader import cli, lifecycle, registry

def _pause(*args, **kwargs):
    print("READY", flush=True)
    signal.pause()

def _move_and_pause(src, dest):
    move(src, dest)
    if str(src).endswith(".jsonl"):
        _pause()

if sys.argv[1] == "move":
    move = lifecycle.shutil.move
    lifecycle.shutil.move = _move_and_pause
    unlink = Path.unlink

    def _unlink_and_pause(src, *args, **kwargs):
        unlink(src, *args, **kwargs)
        if src.name.startswith("rollout-"):
            _pause()
    Path.unlink = _unlink_and_pause
elif sys.argv[1] == "link":
    link = os.link

    def _link_and_pause(src, dest, **kwargs):
        link(src, dest, **kwargs)
        _pause()
    os.link = _link_and_pause
else:
    registry.commit_registry = _pause
sys.exit(cli.main(["session", *sys.argv[2:]]))
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sigkill_lifecycle(
    selector: str,
    reg_path: Path,
    *,
    verb: str = "archive",
    after_transcript: bool = False,
    after_link: bool = False,
) -> None:
    phase = "link" if after_link else "move" if after_transcript else "commit"
    with subprocess.Popen(
        [sys.executable, "-c", _KILL_RUNNER, phase, verb, selector, "--registry", str(reg_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=REPO,
        env=os.environ.copy(),
    ) as proc:
        ready = ""
        try:
            assert proc.stdout is not None
            if select.select([proc.stdout], [], [], 10)[0]:
                ready = proc.stdout.readline().strip()
            if ready == "READY":
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        assert ready == "READY", (ready, proc.stderr.read() if proc.stderr else "")
    assert proc.returncode == -signal.SIGKILL


def _add_codex_state_row(sid: str, rollout: Path) -> Path:
    db_path = Path(os.environ["CODEX_SESSIONS_DIR"]).parent / "state_5.sqlite"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER DEFAULT 0, "
            "archived_at INTEGER, updated_at INTEGER, cwd TEXT)"
        )
        db.execute(
            "INSERT INTO threads (id, rollout_path, archived, cwd) VALUES (?, ?, 0, ?)",
            (sid, str(rollout), "/work/app"),
        )
    return db_path


def _codex_archived_flag(db_path: Path, sid: str) -> int:
    with closing(sqlite3.connect(db_path)) as db:
        row = db.execute("SELECT archived FROM threads WHERE id = ?", (sid,)).fetchone()
        assert row is not None
        return int(row[0])


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("scan_first", [True, False])
def test_sigkill_gap_recovery_all_agents(capsys, agent: str, scan_first: bool) -> None:
    src = add(agent, f"kill-{scan_first}")
    sid = session_id(agent, f"kill-{scan_first}")
    selector = f"{agent}:{sid}"
    codex_db = _add_codex_state_row(sid, src) if agent == "codex" else None

    before_hashes = {p: _sha256(p) for p in owned_files(src) if p.exists()}
    assert src in before_hashes

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    reg_path = paths.default_registry()
    reg = registry.load_registry(reg_path)
    registry.apply_classification(
        reg,
        selector,
        status="unfinished",
        what_it_is=f"work on {agent}",
        suggested_name=f"{agent}-work",
    )
    registry.commit_registry(reg_path, reg)

    _sigkill_lifecycle(selector, reg_path)

    assert not src.exists()
    reg_after_kill = json.loads(reg_path.read_text(encoding="utf-8"))
    assert any(t["sessionId"] == sid for t in reg_after_kill["threads"])
    assert not any(a["sessionId"] == sid for a in reg_after_kill["archived"])
    if codex_db is not None:
        assert _codex_archived_flag(codex_db, sid) == 1

    if scan_first:
        code, _, err = rl(capsys, "session", "refresh")
        assert code == 0, err
        reg_after_scan = json.loads(reg_path.read_text(encoding="utf-8"))
        assert not any(d["sessionId"] == sid for d in reg_after_scan["deleted"])
        assert any(a["sessionId"] == sid for a in reg_after_scan["archived"])
        code, out, err = rl(capsys, "overview", "--archived")
        assert code == 0, err
        assert sid[:8] in out

    code, out, err = rl(capsys, "session", "unarchive", selector)
    assert code == 0, err
    assert str(src) in out

    for path, digest in before_hashes.items():
        assert path.exists(), f"missing restored file {path}"
        assert _sha256(path) == digest
    if codex_db is not None:
        assert _codex_archived_flag(codex_db, sid) == 0

    final_reg = json.loads(reg_path.read_text(encoding="utf-8"))
    assert final_reg["archived"] == []
    assert final_reg["deleted"] == []
    restored = next(t for t in final_reg["threads"] if t["sessionId"] == sid)
    assert restored["whatItIs"] == f"work on {agent}"


@pytest.mark.parametrize("agent", ["claude-code", "cursor"])
@pytest.mark.parametrize("scan_first", [False, True])
def test_sigkill_archive_before_companion_can_be_restored(
    capsys, agent: str, scan_first: bool
) -> None:
    src = add(agent, "split-restore")
    selector = f"{agent}:{src.stem}"
    (companion,) = scanner.companion_paths(agent, src)
    before = snapshot(companion)
    transcript = src.read_bytes()
    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    _sigkill_lifecycle(selector, paths.default_registry(), after_transcript=True)

    archived = paths.archive_root() / "app" / src.name
    assert archived.read_bytes() == transcript
    assert snapshot(companion) == before
    assert not src.exists()
    assert not archived.with_suffix("").exists()

    if scan_first:
        code, _, err = rl(capsys, "session", "refresh")
        assert code == 0, err
    code, out, err = rl(capsys, "session", "unarchive", selector)
    assert code == 0, err
    assert str(src) in out
    assert src.read_bytes() == transcript
    assert snapshot(companion) == before


def _change_companion_copy(
    state: str, agent: str, companion: Path, archived: Path, tmp_path: Path
) -> Path:
    rel = Path("meta.json" if agent == "cursor" else "subagents/agent-a1.jsonl")
    live_member, archive_member = companion / rel, archived / rel
    if state == "changed":
        info = live_member.stat()
        original = live_member.read_bytes()
        changed = original.replace(
            b"canary" if agent == "cursor" else b"side",
            b"CANARY" if agent == "cursor" else b"else",
        )
        assert len(original) == len(changed)
        assert original != changed
        live_member.write_bytes(changed)
        os.utime(live_member, ns=(info.st_atime_ns, info.st_mtime_ns))
        assert live_member.stat().st_mtime_ns == archive_member.stat().st_mtime_ns
    elif state == "symlink":
        archive_member.unlink()
        archive_member.symlink_to(live_member)
    else:
        exclude(tmp_path, folders=[archive_member])
    return archive_member


@pytest.mark.parametrize("agent", ["claude-code", "cursor"])
@pytest.mark.parametrize(
    "companion_state",
    ["copy", "interrupted", "changed", "symlink", "excluded", "unreadable", "late"],
)
def test_prune_stub_requires_archived_companion_copy(
    capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str, companion_state: str
) -> None:
    src = add(agent, "split-prune")
    selector = f"{agent}:{src.stem}"
    (companion,) = scanner.companion_paths(agent, src)
    transcript = src.read_bytes()
    _run_ok(capsys, "session", "refresh")
    archived = paths.archive_root() / "app" / src.name
    archived_companion = archived.with_suffix("")

    if companion_state == "interrupted":
        _sigkill_lifecycle(selector, paths.default_registry(), after_transcript=True)
    else:
        _run_ok(capsys, "session", "archive", selector)
    _run_ok(capsys, "session", "refresh")
    reg = registry.load_registry(paths.default_registry())
    row = registry.find_session(reg, selector, bucket="archived")
    assert row is not None
    if companion_state != "interrupted":
        shutil.copytree(archived_companion, companion)
    if companion_state in {"changed", "symlink", "excluded"}:
        archive_member = _change_companion_copy(
            companion_state, agent, companion, archived_companion, tmp_path
        )
    if companion_state == "excluded":
        set_config(archive_delete_after="30d")
        row["archivedAt"] = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        registry.commit_registry(paths.default_registry(), reg)
    before = snapshot(companion)
    assert before
    archived_before = snapshot(archived_companion)
    stub = transcript.splitlines(keepends=True)[0]
    src.write_bytes(stub)
    real_open = Path.open

    def guarded_open(path, *args, **kwargs):
        if path.is_relative_to(archived_companion):
            raise PermissionError("unreadable companion")
        return real_open(path, *args, **kwargs)

    def write_late(_thread):
        (companion / "late.txt").write_text("only copy")

    with monkeypatch.context() as patch, opened_files() as opened:
        if companion_state == "unreadable":
            patch.setattr(Path, "open", guarded_open)
        if companion_state == "late":
            patch.setattr(scanner, "hide_from_picker", write_late)
        patch.setattr("builtins.input", lambda _: "y")
        out, err = _run_ok(capsys, "prune", "--delete")

    assert archived.read_bytes() == transcript
    assert snapshot(archived_companion) == archived_before
    if companion_state == "copy":
        assert "removed 1 resurrected" in out
        assert not companion.exists()
        assert not src.exists()
    elif companion_state == "late":
        assert src.read_bytes() == stub
        assert (companion / "late.txt").read_text() == "only copy"
        assert f"skipped {src.stem}" in err
        assert str(companion) in err
    else:
        assert before == snapshot(companion)
        assert src.read_bytes() == stub
        if companion_state == "excluded":
            assert str(archive_member.resolve()) not in {os.path.realpath(p) for p in opened}
            assert "excluded session" in err
        else:
            assert "could not verify an archived copy" in err


def _run_ok(capsys, *args: str) -> tuple[str, str]:
    code, out, err = rl(capsys, *args)
    assert code == 0, err
    return out, err


def _prepare_retention(reg_path: Path, selector: str, retention: str) -> Path:
    reg = registry.load_registry(reg_path)
    record = registry.find_session(reg, selector, bucket="archived")
    assert record is not None
    archived = Path(record["archivePath"])
    if retention in {"expired", "collision"}:
        set_config(archive_delete_after="30d")
        record["archivedAt"] = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        if retention == "collision":
            foreign = paths.archive_root() / "other" / archived.name
            foreign.parent.mkdir()
            foreign.write_text("another source's transcript")
            reg["archived"].append(
                {
                    "archivePath": str(foreign),
                    "sessionId": record["sessionId"],
                    "source": "droid",
                    "archivedAt": datetime.now(UTC).isoformat(),
                }
            )
        registry.commit_registry(reg_path, reg)
    elif retention == "grace":
        digest = digest_path(archived)
        digest.write_text("## Summary\nSynthetic digest\n", encoding="utf-8")
        record["compactedAt"] = (datetime.now(UTC) - timedelta(days=8)).isoformat()
        record["compaction"] = {"digestSha256": _sha256(digest)}
        registry.commit_registry(reg_path, reg)
    return archived


@pytest.mark.parametrize("agent", ["claude-code", "cursor"])
@pytest.mark.parametrize("retention", ["fresh", "expired", "grace", "collision"])
def test_sigkill_unarchive_preserves_split_session(
    capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str, retention: str
) -> None:
    src = add(agent, "split-unarchive")
    selector = f"{agent}:{src.stem}"
    transcript = src.read_bytes()
    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    code, _, err = rl(capsys, "session", "archive", selector)
    assert code == 0, err
    reg_path = paths.default_registry()
    archived = _prepare_retention(reg_path, selector, retention)
    companion = archived.with_suffix("")
    before = snapshot(companion)
    assert before

    _sigkill_lifecycle(selector, reg_path, verb="unarchive", after_transcript=True)

    assert src.read_bytes() == transcript
    assert snapshot(companion) == before
    assert not archived.exists()
    for verb in ("archive", "unarchive"):
        code, _, err = rl(capsys, "session", verb, selector)
        assert code == 1, err
        assert (
            "unknown session" if verb == "archive" else "Restoring after an interrupted unarchive"
        ) in err
        assert src.read_bytes() == transcript
        assert snapshot(companion) == before

    monkeypatch.setattr("builtins.input", lambda _: "y")
    set_config(cleanup_delete=True)
    set_presence()
    listed = allow(tmp_path, (agent, src.stem))
    with opened_files() as opened:
        code, report = rl_json(capsys, "cleanup", "apply", "--sessions", listed)
    assert code == 0, report
    assert report["sessions"][0]["reason"] == "already_archived"
    assert str(src) not in opened
    assert snapshot(companion) == before
    assert src.read_bytes() == transcript

    code, out, err = rl(capsys, "prune", "--delete")

    assert code == 0, err
    assert "resurrected archived transcript(s)" not in out
    assert snapshot(companion) == before
    assert src.read_bytes() == transcript
    reg = registry.load_registry(reg_path)
    assert registry.find_session(reg, selector, bucket="archived") is not None
    if retention != "fresh":
        code, _, err = rl(capsys, "retention", "--apply", "--yes")
        assert code == 0, err
        expected = (
            "ambiguous archive lookup"
            if retention == "collision"
            else ("Restoring after an interrupted unarchive")
        )
        assert expected in err
        assert snapshot(companion) == before
        assert src.read_bytes() == transcript
        reg = registry.load_registry(reg_path)
        assert registry.find_session(reg, selector, bucket="archived") is not None
    if retention == "collision":
        assert (
            paths.archive_root() / "other" / src.name
        ).read_text() == "another source's transcript"


def test_codex_compressed_archive_recovery(capsys) -> None:
    src = add("codex", "zst-kill")
    sid = session_id("codex", "zst-kill")
    raw_bytes = src.read_bytes()

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    # Simulate archive holding the .jsonl.zst form while registry recorded .jsonl.
    arch_dir = paths.archive_root() / "app"
    arch_dir.mkdir(parents=True, exist_ok=True)
    arch_zst = arch_dir / f"{src.name}.zst"
    arch_zst.write_bytes(zstandard.ZstdCompressor().compress(raw_bytes))
    src.unlink()

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    reg = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    archived = next(a for a in reg["archived"] if a["sessionId"] == sid)
    assert archived["archivePath"] == str(arch_zst)
    assert archived["originalPath"] == str(src.with_name(arch_zst.name))

    code, _, err = rl(capsys, "session", "unarchive", f"codex:{sid}")
    assert code == 0, err
    restored_zst = src.with_name(arch_zst.name)
    assert restored_zst.exists()
    assert zstandard.ZstdDecompressor().decompress(restored_zst.read_bytes()) == raw_bytes


def test_live_file_at_original_path_is_never_overwritten(capsys) -> None:
    src = add("claude-code", "recreated")
    sid = session_id("claude-code", "recreated")

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    arch = paths.archive_root() / "app" / src.name
    arch.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, arch)
    arch_bytes = arch.read_bytes()
    src.write_text(src.read_text(encoding="utf-8") + '{"type":"user"}\n', encoding="utf-8")
    live_bytes = src.read_bytes()

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    reg = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    assert any(t["sessionId"] == sid for t in reg["threads"])
    assert reg["archived"] == []

    code, _, err = rl(capsys, "session", "unarchive", f"claude-code:{sid}")
    assert code == 1
    assert "already exists" in err
    assert src.read_bytes() == live_bytes
    assert arch.read_bytes() == arch_bytes


def test_ambiguous_archive_matches_reported_not_guessed(capsys) -> None:
    src = add("claude-code", "ambig")
    sid = session_id("claude-code", "ambig")

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    first = paths.archive_root() / "proj-a" / src.name
    second = paths.archive_root() / "proj-b" / src.name
    first.parent.mkdir(parents=True, exist_ok=True)
    second.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, first)
    shutil.move(str(src), str(second))

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    assert "ambiguous" in err
    assert sid in err
    reg = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    assert any(t["sessionId"] == sid for t in reg["threads"])
    assert reg["archived"] == []
    assert reg["deleted"] == []

    code, _, err = rl(capsys, "session", "unarchive", f"claude-code:{sid}")
    assert code == 1
    assert "ambiguous" in err
    assert str(first) in err
    assert str(second) in err
    assert first.exists() and second.exists()


@pytest.mark.parametrize("mode", ["session", "live_folder", "archive_folder"])
def test_excluded_unrecorded_archive_is_never_opened_or_recovered(
    capsys, tmp_path: Path, mode: str
) -> None:
    src = add("claude-code", f"excl-{mode}")
    sid = session_id("claude-code", f"excl-{mode}")

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    arch_dir = paths.archive_root() / "secret-proj"
    arch_dir.mkdir(parents=True, exist_ok=True)
    arch = arch_dir / src.name
    shutil.move(str(src), str(arch))

    if mode == "session":
        exclude(tmp_path, sessions=[("claude-code", sid)])
    elif mode == "live_folder":
        exclude(tmp_path, folders=[src.parent])
    else:
        exclude(tmp_path, folders=[arch_dir])

    with opened_files() as opened:
        code, _, err = rl(capsys, "session", "refresh")
        assert code == 0, err
        u_code, _, _ = rl(capsys, "session", "unarchive", f"claude-code:{sid}")
        assert u_code != 0

    resolved_arch = str(arch.resolve())
    assert all(os.path.realpath(p) != resolved_arch for p in opened)
    assert arch.exists()
    reg = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    assert any(t["sessionId"] == sid for t in reg["threads"])
    assert reg["archived"] == []
    assert reg["deleted"] == []


def test_already_deleted_session_points_to_hand_restore(capsys, tmp_path: Path) -> None:
    src = add("claude-code", "already-gc")
    sid = session_id("claude-code", "already-gc")

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    # Simulate an earlier scan that already marked the session gc, then file placed in archive.
    saved = tmp_path / src.name
    shutil.move(str(src), str(saved))
    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    reg = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    assert any(d["sessionId"] == sid and d["reason"] == "gc" for d in reg["deleted"])

    arch = paths.archive_root() / "app" / src.name
    arch.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(saved), str(arch))

    code, _, err = rl(capsys, "session", "unarchive", sid)
    assert code == 1
    assert str(arch) in err
    assert "Restoring an archived session by hand" in err
    assert arch.exists()
    reg_after = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    assert reg_after["archived"] == []

    # A deleted row without a stored thread falls back to the old "no archived session" message.
    reg_no_thread = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    for row in reg_no_thread["deleted"]:
        if row["sessionId"] == sid:
            row["thread"] = None
    paths.default_registry().write_text(json.dumps(reg_no_thread), encoding="utf-8")
    code, _, err = rl(capsys, "session", "unarchive", sid)
    assert code == 1
    assert f"no archived session {sid}" in err

    # Restore stored thread and verify excluded archive folder is not exposed.
    paths.default_registry().write_text(json.dumps(reg_after), encoding="utf-8")
    exclude(tmp_path, folders=[arch.parent])
    with opened_files() as opened:
        code, _, err = rl(capsys, "session", "unarchive", sid)
    assert code == 1
    assert str(arch) not in err
    assert all(os.path.realpath(p) != str(arch.resolve()) for p in opened)


def test_prune_delete_and_retention_never_destroy_unrecorded_or_recovered(
    capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = add("claude-code", "tiny-stale", days=400.0, turns=1)
    sid = session_id("claude-code", "tiny-stale")
    companion = src.with_suffix("") / "subagents" / "agent-a1.jsonl"
    assert companion.exists()

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    # Killed after moving transcript, before moving companion or committing registry.
    arch = paths.archive_root() / "app" / src.name
    arch.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(arch))

    monkeypatch.setattr("builtins.input", lambda _: "y")
    code, out, err = rl(capsys, "prune", "--delete")
    assert code == 0, err
    assert "transcript is in the archive" in (out + err)
    assert companion.exists()
    assert arch.exists()

    code, _, err = rl(capsys, "session", "delete", f"claude-code:{sid}")
    assert code == 1
    assert "transcript is in the archive" in err
    assert companion.exists()
    assert arch.exists()

    # Recover via scan: archivedAt must be now (not the 400-day-old transcript mtime),
    # so archive retention (12mo) does not purge it immediately.
    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    code, _, err = rl(capsys, "retention", "--apply", "--yes")
    assert code == 0, err
    assert arch.exists()


def test_normal_scan_makes_no_archive_lookup(tmp_path: Path) -> None:
    src = add("claude-code", "normal")
    sid = session_id("claude-code", "normal")
    reg = registry.empty_registry()
    reg["threads"].append({"sessionId": sid, "source": "claude-code", "file": str(src)})
    scanned = [
        registry.NormalizedSession(
            source="claude-code",
            session_id=sid,
            cwd="/work/app",
            started_at="2026-09-01T10:00:00Z",
            mtime="2026-09-01T10:00:00Z",
            size_bytes=10,
            custom_title=None,
            summary=None,
            last_prompt=None,
            file=str(src),
        )
    ]
    with mock.patch.object(archive_paths, "claimed_archive_paths") as claimed:
        registry.reconcile(
            reg,
            scanned,
            datetime.now(UTC).isoformat(),
            scanned_sources=("claude-code",),
            archive_root_path=tmp_path / "archive",
        )
    claimed.assert_not_called()


def test_concurrent_scan_and_archive_merge_cleanly() -> None:
    src = add("claude-code", "race")
    sid = session_id("claude-code", "race")
    reg_path = paths.default_registry()

    initial = registry.load_registry(reg_path)
    initial["threads"].append(
        {"sessionId": sid, "source": "claude-code", "file": str(src), "project": "/work/app"}
    )
    registry.commit_registry(reg_path, initial)

    # Writer loads before moving; concurrent scan runs after the file moved to archive.
    writer = registry.load_registry(reg_path)
    scanner_reg = registry.load_registry(reg_path)
    now = datetime.now(UTC).isoformat()

    result = lifecycle.archive_thread(
        writer,
        writer["threads"][0],
        archive_root_path=paths.archive_root(),
        now_iso=now,
    )
    scanned = registry.reconcile(
        scanner_reg,
        [],
        (datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
        scanned_sources=("claude-code",),
        archive_root_path=paths.archive_root(),
    )
    registry.commit_registry(reg_path, scanned)
    # Writer's commit must reconcile with the concurrent scan's recovered archived row.
    registry.commit_registry(reg_path, writer)

    after_archive = registry.load_registry(reg_path)
    assert len(after_archive["archived"]) == 1
    assert after_archive["archived"][0]["archivePath"] == result.path


def test_delete_and_prune_refuse_while_unrecorded_archive_exists(
    capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = add("claude-code", "stub-comp", days=400.0, turns=1)
    sid = session_id("claude-code", "stub-comp")
    selector = f"claude-code:{sid}"
    companion = src.with_suffix("") / "subagents" / "agent-a1.jsonl"
    assert companion.exists()

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    # File in archive without registry record, plus a tiny recreated stub at the live path.
    arch = paths.archive_root() / "app" / src.name
    arch.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(arch))
    stub_line = json.dumps(
        {
            "sessionId": sid,
            "cwd": "/work/app",
            "timestamp": "2026-09-01T10:00:00Z",
            "type": "user",
            "uuid": f"{sid}-stub",
            "message": {"role": "user", "content": "stub"},
        }
    )
    src.write_text(stub_line + "\n", encoding="utf-8")

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    reg = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    row = next(t for t in reg["threads"] if t["sessionId"] == sid)

    # 1) Plain delete refuses and keeps companion.
    code, _, err = rl(capsys, "session", "delete", selector)
    assert code == 1
    assert "transcript is in the archive" in err
    assert companion.exists()

    # 2) Guarded delete (decisions._delete_in) refuses and keeps companion.
    set_presence()
    code, _, err = rl(
        capsys,
        "session",
        "delete",
        selector,
        "--if-mtime",
        row["mtime"],
        "--if-fingerprint",
        row["fileFingerprint"],
    )
    assert code == 1
    assert "transcript is in the archive" in err
    assert companion.exists()

    # 3) Prune (stale tiny candidate) skips and keeps companion.
    monkeypatch.setattr("builtins.input", lambda _: "y")
    code, out, err = rl(capsys, "prune", "--delete", "--older-than", "0")
    assert code == 0, err
    assert "transcript is in the archive" in (out + err)
    assert companion.exists()
    assert arch.exists()


def test_dot_directory_slug_and_keep_before_refresh(capsys) -> None:
    src = add("claude-code", "dot-keep", cwd="/work/.dotfiles")
    sid = session_id("claude-code", "dot-keep")
    selector = f"claude-code:{sid}"
    before = _sha256(src)

    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err

    # Killed after moving into archive/.dotfiles/<id>.jsonl before commit.
    arch = paths.archive_root() / ".dotfiles" / src.name
    arch.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(arch))

    # `rl session keep` before refresh refuses and points at `rl session unarchive`.
    code, _, err = rl(capsys, "session", "keep", selector, "--yes")
    assert code == 1
    assert "rl session unarchive" in err
    assert arch.exists()

    # `rl session refresh` recovers dot-directory archive, and `unarchive` restores it.
    code, _, err = rl(capsys, "session", "refresh")
    assert code == 0, err
    reg_after = json.loads(paths.default_registry().read_text(encoding="utf-8"))
    assert reg_after["deleted"] == []
    assert any(
        a["sessionId"] == sid and a["archivePath"] == str(arch) for a in reg_after["archived"]
    )

    code, _, err = rl(capsys, "session", "unarchive", selector)
    assert code == 0, err
    assert src.exists()
    assert _sha256(src) == before
