from __future__ import annotations

import hashlib
import json
import os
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
from ringleader import archive_paths, lifecycle, paths, registry
from tests.cleanup_world import (
    AGENTS,
    add,
    exclude,
    opened_files,
    owned_files,
    rl,
    session_id,
    set_presence,
)

REPO = Path(__file__).resolve().parent.parent

_KILL_RUNNER = """\
import signal, sys
from ringleader import registry
from ringleader.commands import archive

def _pause(*args, **kwargs):
    print("READY", flush=True)
    signal.pause()

registry.commit_registry = _pause
archive.cmd_archive(sys.argv[1:])
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sigkill_archive(selector: str, reg_path: Path) -> None:
    with subprocess.Popen(
        [sys.executable, "-c", _KILL_RUNNER, selector, "--registry", str(reg_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=REPO,
        env=os.environ.copy(),
    ) as proc:
        try:
            assert proc.stdout is not None
            ready = proc.stdout.readline().strip()
            assert ready == "READY", proc.stderr.read() if proc.stderr else ""
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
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

    _sigkill_archive(selector, reg_path)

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
