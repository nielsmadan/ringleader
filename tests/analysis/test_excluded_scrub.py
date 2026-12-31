from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ringleader import cli, exclusions, paths
from ringleader.analysis import ingest, store
from ringleader.analysis.adapters import Roots
from ringleader.analysis.facts import TranscriptRef
from tests.analysis import factories

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
CANARY = "EXCLUDED-CANARY-TEXT-71dd5741"
OPEN_TEXT = "OPEN-SESSION-TEXT-71dd5741"


def _raw_index_bytes(index_dir: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(index_dir.glob("index-v*.sqlite*")))


def _seed_index(tmp_path: Path, index_dir: Path) -> tuple[Path, Roots]:
    roots = Roots(tmp_path / "claude", tmp_path / "codex", tmp_path / "archive")
    for folder in (roots.claude, roots.codex, roots.archive):
        folder.mkdir(parents=True, exist_ok=True)
    conn, _ = store.open_index_for_write(index_dir, NOW.isoformat(), roots.folders())
    hidden_path = roots.claude / "p" / "ses-hidden.jsonl"
    open_path = roots.claude / "p" / "ses-open.jsonl"
    f_hidden = factories.facts(
        ref=TranscriptRef(hidden_path, "claude-code", "claude", False, "fp-hidden"),
        session_id="ses-hidden",
        thread_key="ses-hidden",
        user_messages=(factories.message(0, text=CANARY),),
        final_text=CANARY,
    )
    f_open = factories.facts(
        ref=TranscriptRef(open_path, "claude-code", "claude", False, "fp-open"),
        session_id="ses-open",
        thread_key="ses-open",
        user_messages=(factories.message(0, text=OPEN_TEXT),),
        final_text=OPEN_TEXT,
    )
    with closing(conn):
        with store.transaction(conn):
            for fact in (f_hidden, f_open):
                store.replace_transcript(conn, fact, *ingest.derive(fact))
        store.finish_cold_build(conn)
        with store.transaction(conn):
            store.mark_complete(conn, NOW.isoformat())
    return paths.analysis_index_path(store.FACTS_VERSION, index_dir), roots


def _write_exclusion_file(tmp_path: Path, sessions: list[str]) -> Path:
    file = tmp_path / "exclusions.json"
    entries = ", ".join(f'"{s}"' for s in sessions)
    file.write_text(f'{{"version": 1, "sessions": [{entries}], "paths": []}}\n')
    return file


def _set_exclusions(tmp_path: Path, sessions: list[str]) -> Path:
    excl_file = _write_exclusion_file(tmp_path, sessions)
    config_file = paths.config_path()
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(json.dumps({"exclude_file": str(excl_file)}))
    return excl_file


@contextmanager
def _hold_readonly_reader(db_path: Path) -> Iterator[None]:
    uri = db_path.absolute().as_uri() + "?mode=ro"
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sqlite3, sys; "
                f"c = sqlite3.connect({uri!r}, uri=True, isolation_level=None); "
                "c.execute('PRAGMA query_only = ON'); "
                "c.execute('BEGIN'); "
                "c.execute('SELECT count(*) FROM transcripts').fetchone(); "
                "print('HELD', flush=True); "
                "sys.stdin.readline(); "
                "c.close()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline().strip() == "HELD"
            yield
        finally:
            if proc.stdin is not None:
                proc.stdin.write("\n")
                proc.stdin.flush()
            proc.wait(timeout=5)


def test_second_process_holding_index_finishes_scrub_on_next_run(tmp_path, monkeypatch):
    index_dir = tmp_path / "analysis"
    db_path, roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    monkeypatch.setattr(store, "BUSY_TIMEOUT_SECONDS", 0.2)
    assert CANARY.encode() in _raw_index_bytes(index_dir)

    with _hold_readonly_reader(db_path):
        with pytest.raises(store.IndexUnavailable) as raised:
            ingest.prepare_index(
                index_dir,
                refresh=False,
                rebuild=False,
                roots=roots,
                now=NOW,
                notice=lambda _m: None,
            )
        assert raised.value.reason == "unwritable"
        assert "excluded" in str(raised.value).lower()
        assert "the next run will finish it" in str(raised.value)
        with closing(store.connect(db_path, read_only=True)) as conn:
            meta_rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            blob = " ".join(f"{k}={v}" for k, v in meta_rows.items())
            assert CANARY not in blob
            assert "ses-hidden" not in blob

    stats = ingest.prepare_index(
        index_dir,
        refresh=False,
        rebuild=False,
        roots=roots,
        now=NOW,
        notice=lambda _m: None,
    )
    assert stats.transcripts == 1
    raw = _raw_index_bytes(index_dir)
    assert CANARY.encode() not in raw
    assert OPEN_TEXT.encode() in raw


@pytest.mark.parametrize("refresh", [True, False])
def test_kill_between_commit_and_vacuum_is_finished_on_next_run(tmp_path, refresh):
    index_dir = tmp_path / "analysis"
    db_path, roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    assert CANARY.encode() in _raw_index_bytes(index_dir)

    # Kill the real drop_excluded process right between COMMIT and VACUUM.
    code = (
        "import os, sqlite3\n"
        "from pathlib import Path\n"
        "from ringleader import exclusions\n"
        "from ringleader.analysis import ingest\n"
        "class KillOnVacuum(sqlite3.Connection):\n"
        "    def execute(self, sql, *args, **kwargs):\n"
        "        if sql.strip().upper() == 'VACUUM':\n"
        "            os._exit(9)\n"
        "        return super().execute(sql, *args, **kwargs)\n"
        "orig = sqlite3.connect\n"
        "sqlite3.connect = lambda *a, **kw: orig(*a, factory=KillOnVacuum, **kw)\n"
        f"ingest.drop_excluded(Path({str(db_path)!r}), exclusions.current())\n"
    )
    result = subprocess.run([sys.executable, "-c", code], check=False)
    assert result.returncode == 9

    # Rows are gone, yet raw bytes survive until VACUUM + WAL truncation finish.
    with closing(store.connect(db_path, read_only=True)) as conn:
        assert conn.execute("SELECT count(*) FROM transcripts").fetchone()[0] == 1
        assert store.scrub_pending(conn) is True
    assert CANARY.encode() in _raw_index_bytes(index_dir)

    ingest.prepare_index(
        index_dir,
        refresh=refresh,
        rebuild=False,
        roots=roots,
        now=NOW,
        notice=lambda _m: None,
    )

    with closing(store.connect(db_path, read_only=True)) as conn:
        assert store.scrub_pending(conn) is False
    assert CANARY.encode() not in _raw_index_bytes(index_dir)


def test_forget_finishes_interrupted_removal_and_reports_busy_index(tmp_path, capsys, monkeypatch):
    index_dir = paths.analysis_dir()
    db_path, _roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    monkeypatch.setattr(store, "BUSY_TIMEOUT_SECONDS", 0.2)
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text('{"version": 1, "threads": [], "archived": [], "deleted": []}\n')

    with _hold_readonly_reader(db_path):
        start = time.monotonic()
        rc = cli.main(["data", "exclusions", "--forget", "--registry", str(reg_path)])
        elapsed = time.monotonic() - start
        captured = capsys.readouterr()
        assert rc == 1
        assert elapsed < 5.0
        assert "excluded" in captured.err.lower()
        assert "rl data exclusions --forget" in captured.err

        rc_json = cli.main(
            ["data", "exclusions", "--forget", "--json", "--registry", str(reg_path)]
        )
        json_out = json.loads(capsys.readouterr().out)
        assert rc_json == 1
        assert (json_out["version"], json_out["kind"], json_out["forgotten"]) == (
            1,
            "session_exclusions",
            True,
        )
        assert json_out["scrubbedIndexes"] == []
        assert len(json_out["failedIndexes"]) == 1
        assert json_out["failedIndexes"][0]["path"] == str(db_path)
        assert "rl data exclusions --forget" in json_out["failedIndexes"][0]["error"]

    rc = cli.main(["data", "exclusions", "--forget", "--registry", str(reg_path)])
    capsys.readouterr()
    assert rc == 0
    assert CANARY.encode() not in _raw_index_bytes(index_dir)


@pytest.mark.parametrize("mode", ["refresh", "readonly", "forget"])
def test_emptied_exclusion_list_still_finishes_pending_scrub(tmp_path, capsys, monkeypatch, mode):
    index_dir = paths.analysis_dir() if mode == "forget" else tmp_path / "analysis"
    db_path, roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    monkeypatch.setattr(store, "BUSY_TIMEOUT_SECONDS", 0.2)
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text('{"version": 1, "threads": [], "archived": [], "deleted": []}\n')

    with _hold_readonly_reader(db_path), pytest.raises(store.IndexUnavailable):
        ingest.leave_out_excluded(index_dir, db_path)

    # Empty the exclusion list before the next command runs.
    _set_exclusions(tmp_path, [])
    assert CANARY.encode() in _raw_index_bytes(index_dir)

    if mode == "refresh":
        ingest.prepare_index(
            index_dir, refresh=True, rebuild=False, roots=roots, now=NOW, notice=lambda _m: None
        )
    elif mode == "readonly":
        ingest.prepare_index(
            index_dir, refresh=False, rebuild=False, roots=roots, now=NOW, notice=lambda _m: None
        )
    else:
        rc = cli.main(["data", "exclusions", "--forget", "--registry", str(reg_path)])
        capsys.readouterr()
        assert rc == 0

    with closing(store.connect(db_path, read_only=True)) as conn:
        assert store.scrub_pending(conn) is False
    assert CANARY.encode() not in _raw_index_bytes(index_dir)


def test_three_concurrent_prepare_index_calls_wait_and_all_succeed(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    index_dir = tmp_path / "analysis"
    _db_path, roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    notices: list[str] = []

    def run_one(_i: int) -> ingest.IngestStats:
        return ingest.prepare_index(
            index_dir,
            refresh=False,
            rebuild=False,
            roots=roots,
            now=NOW,
            notice=notices.append,
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run_one, range(3)))

    assert [r.transcripts for r in results] == [1, 1, 1]
    assert CANARY.encode() not in _raw_index_bytes(index_dir)


def test_waiting_for_write_lock_emits_waiting_notice(tmp_path):
    import threading

    index_dir = tmp_path / "analysis"
    _db_path, roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    lock_path = paths.analysis_lock_path(index_dir)
    notices: list[str] = []

    ready = threading.Event()

    def hold_briefly() -> None:
        with store.index_write_lock(lock_path, wait=True):
            ready.set()
            time.sleep(0.2)

    holder = threading.Thread(target=hold_briefly)
    holder.start()
    assert ready.wait(timeout=2.0)
    try:
        stats = ingest.prepare_index(
            index_dir,
            refresh=False,
            rebuild=False,
            roots=roots,
            now=NOW,
            notice=notices.append,
        )
    finally:
        holder.join(timeout=5.0)
    assert stats.transcripts == 1
    assert ingest.WAITING_NOTICE in notices
    assert CANARY.encode() not in _raw_index_bytes(index_dir)


def test_marker_and_row_deletion_are_atomic_in_one_transaction(tmp_path, monkeypatch):
    index_dir = tmp_path / "analysis"
    db_path, _roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])

    def fail_marker(_conn: object) -> None:
        raise RuntimeError("injected failure after drop_transcripts")

    monkeypatch.setattr(store, "mark_scrub_pending", fail_marker)
    with pytest.raises(RuntimeError, match="injected failure"):
        ingest.drop_excluded(db_path, exclusions.current())

    with closing(store.connect(db_path, read_only=True)) as conn:
        assert conn.execute("SELECT count(*) FROM transcripts").fetchone()[0] == 2
        assert store.scrub_pending(conn) is False


def test_short_busy_timeout_does_not_wait_for_full_sqlite_timeout(tmp_path):
    index_dir = tmp_path / "analysis"
    db_path, _roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    assert store.BUSY_TIMEOUT_SECONDS >= 10.0

    with _hold_readonly_reader(db_path):
        start = time.monotonic()
        with pytest.raises(store.IndexUnavailable):
            ingest.leave_out_excluded(index_dir, db_path)
        elapsed = time.monotonic() - start
    assert elapsed < 6.0


def test_older_index_without_scrub_key_opens_without_rebuild(tmp_path):
    index_dir = tmp_path / "analysis"
    db_path, roots = _seed_index(tmp_path, index_dir)
    with closing(store.connect(db_path, read_only=True)) as conn:
        assert store.scrub_pending(conn) is False
        assert store.index_versions(conn) == (store.FACTS_VERSION, store.DERIVE_VERSION)
        assert store.is_complete(conn) is True
    stats = ingest.prepare_index(
        index_dir, refresh=False, rebuild=False, roots=roots, now=NOW, notice=lambda _m: None
    )
    assert (stats.complete, stats.rederived, stats.transcripts) == (True, False, 2)


def _seed_legacy_interrupted_index(tmp_path: Path, index_dir: Path) -> tuple[Path, Roots]:
    """Rows deleted without a scrub_pending marker, raw canary bytes still on disk."""
    db_path, roots = _seed_index(tmp_path, index_dir)
    with closing(store.connect(db_path)) as conn, store.transaction(conn):
        conn.execute("DELETE FROM transcripts WHERE session_id = ?", ("ses-hidden",))
    with closing(store.connect(db_path, read_only=True)) as conn:
        assert conn.execute("SELECT count(*) FROM transcripts").fetchone()[0] == 1
        assert store.scrub_pending(conn) is False
    assert CANARY.encode() in _raw_index_bytes(index_dir)
    return db_path, roots


def test_forget_always_scrubs_index_with_gone_rows_and_no_marker(tmp_path, capsys):
    index_dir = paths.analysis_dir()
    db_path, _roots = _seed_legacy_interrupted_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text('{"version": 1, "threads": [], "archived": [], "deleted": []}\n')

    rc = cli.main(["data", "exclusions", "--forget", "--registry", str(reg_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert f"scrubbed analysis index: {db_path}" in out
    with closing(store.connect(db_path, read_only=True)) as conn:
        assert store.scrub_pending(conn) is False
    assert CANARY.encode() not in _raw_index_bytes(index_dir)
    assert OPEN_TEXT.encode() in _raw_index_bytes(index_dir)


def test_failed_forget_on_unmarked_index_sets_marker_for_next_command(
    tmp_path, capsys, monkeypatch
):
    index_dir = paths.analysis_dir()
    db_path, roots = _seed_legacy_interrupted_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, [])
    monkeypatch.setattr(store, "BUSY_TIMEOUT_SECONDS", 0.2)
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text('{"version": 1, "threads": [], "archived": [], "deleted": []}\n')

    with _hold_readonly_reader(db_path):
        rc = cli.main(["data", "exclusions", "--forget", "--registry", str(reg_path)])
        err = capsys.readouterr().err
        assert rc == 1
        assert "excluded" in err.lower()
        with closing(store.connect(db_path, read_only=True)) as conn:
            assert store.scrub_pending(conn) is True

    ingest.prepare_index(
        index_dir, refresh=False, rebuild=False, roots=roots, now=NOW, notice=lambda _m: None
    )
    with closing(store.connect(db_path, read_only=True)) as conn:
        assert store.scrub_pending(conn) is False
    assert CANARY.encode() not in _raw_index_bytes(index_dir)


def test_forget_without_an_index_says_so(tmp_path, capsys):
    _set_exclusions(tmp_path, ["claude:00000000-0000-4000-8000-000000000001"])

    assert cli.main(["data", "exclusions", "--forget"]) == 0

    assert "no analysis index to scrub" in capsys.readouterr().out


def _seed_two_indexes(tmp_path: Path, index_dir: Path) -> tuple[Path, Path]:
    current_path, _roots = _seed_index(tmp_path, index_dir)
    older_path = index_dir / f"index-v{store.FACTS_VERSION - 1}.sqlite"
    older_path.write_bytes(current_path.read_bytes())
    return older_path, current_path


def _raw_file_bytes(db_path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(db_path.parent.glob(f"{db_path.name}*")))


@pytest.mark.parametrize("held_which", ["first", "second"])
def test_forget_with_two_indexes_finishes_the_free_one(tmp_path, capsys, monkeypatch, held_which):
    index_dir = paths.analysis_dir()
    older_path, current_path = _seed_two_indexes(tmp_path, index_dir)
    held_path, free_path = (
        (older_path, current_path) if held_which == "first" else (current_path, older_path)
    )
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    monkeypatch.setattr(store, "BUSY_TIMEOUT_SECONDS", 0.2)
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text('{"version": 1, "threads": [], "archived": [], "deleted": []}\n')

    with _hold_readonly_reader(held_path):
        rc = cli.main(["data", "exclusions", "--forget", "--registry", str(reg_path)])
        captured = capsys.readouterr()
        assert rc == 1
        assert f"scrubbed analysis index: {free_path}" in captured.out
        assert f"not scrubbed: {held_path}" in captured.err
        assert "rl data exclusions --forget" in captured.err
        assert "next run" not in captured.err

        rc_json = cli.main(
            ["data", "exclusions", "--forget", "--json", "--registry", str(reg_path)]
        )
        doc = json.loads(capsys.readouterr().out)
        assert rc_json == 1
        assert doc["kind"] == "session_exclusions"
        assert doc["scrubbedIndexes"] == [str(free_path)]
        assert [item["path"] for item in doc["failedIndexes"]] == [str(held_path)]
        assert "rl data exclusions --forget" in doc["failedIndexes"][0]["error"]

    # The free file was scrubbed immediately even though the other was held.
    assert CANARY.encode() not in _raw_file_bytes(free_path)
    assert OPEN_TEXT.encode() in _raw_file_bytes(free_path)

    # Once the held file is free, running --forget again finishes both.
    rc = cli.main(["data", "exclusions", "--forget", "--json", "--registry", str(reg_path)])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert doc["scrubbedIndexes"] == sorted([str(older_path), str(current_path)])
    assert doc["failedIndexes"] == []
    assert CANARY.encode() not in _raw_index_bytes(index_dir)


def test_forget_counts_removed_and_not_removed_transcripts(tmp_path, capsys):
    index_dir = paths.analysis_dir()
    db_path, _roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text('{"version": 1, "threads": [], "archived": [], "deleted": []}\n')

    # Make the index read-only so DELETE cannot run and rows remain unremoved.
    db_path.chmod(0o400)
    try:
        rc = cli.main(["data", "exclusions", "--forget", "--registry", str(reg_path)])
        captured = capsys.readouterr()
        assert rc == 1
        assert "0 transcripts in the analysis index" in captured.out
        assert "not removed: 1 transcripts in the analysis index" in captured.err

        rc_json = cli.main(
            ["data", "exclusions", "--forget", "--json", "--registry", str(reg_path)]
        )
        doc = json.loads(capsys.readouterr().out)
        assert rc_json == 1
        assert doc["indexTranscripts"] == 0
        assert doc["remainingIndexTranscripts"] == 1
        assert doc["scrubbedIndexes"] == []
        assert [item["path"] for item in doc["failedIndexes"]] == [str(db_path)]
    finally:
        db_path.chmod(0o600)


def _make_bad_index(path: Path, kind: str) -> None:
    if kind == "corrupt":
        path.write_bytes(b"not a sqlite file" * 100)
    elif kind == "empty":
        path.write_bytes(b"")
    elif kind == "foreign":
        import sqlite3

        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            conn.commit()
    elif kind == "unreadable":
        path.write_bytes(b"secret")
        path.chmod(0o000)


@pytest.mark.parametrize("kind", ["corrupt", "unreadable", "foreign", "empty"])
def test_bad_index_file_does_not_abort_forget_or_find(tmp_path, capsys, kind):
    index_dir = paths.analysis_dir()
    good_path, _roots = _seed_index(tmp_path, index_dir)
    bad_path = index_dir / f"index-v{store.FACTS_VERSION - 1}.sqlite"
    _make_bad_index(bad_path, kind)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text(
        json.dumps(
            {
                "version": 1,
                "threads": [
                    {
                        "source": "claude-code",
                        "sessionId": "ses-hidden",
                        "title": CANARY,
                        "summary": CANARY,
                    }
                ],
                "archived": [],
                "deleted": [],
            }
        )
    )
    try:
        rc_find = cli.main(["data", "exclusions", "--registry", str(reg_path)])
        find_cap = capsys.readouterr()
        assert rc_find == 1
        assert str(bad_path) in find_cap.err

        rc_forget = cli.main(
            ["data", "exclusions", "--forget", "--json", "--registry", str(reg_path)]
        )
        doc = json.loads(capsys.readouterr().out)
        assert rc_forget == 1
        assert doc["registryText"] == ["claude-code:ses-hidden"]
        assert doc["indexTranscripts"] == 1
        assert doc["scrubbedIndexes"] == [str(good_path)]
        assert [item["path"] for item in doc["failedIndexes"]] == [str(bad_path)]
        assert CANARY not in reg_path.read_text()
        assert CANARY.encode() not in _raw_file_bytes(good_path)
    finally:
        if bad_path.exists():
            bad_path.chmod(0o600)


def test_orphan_sidecar_is_removed_by_forget_and_prune_removes_sidecars_first(tmp_path, capsys):
    index_dir = paths.analysis_dir()
    index_dir.mkdir(parents=True, exist_ok=True)
    orphan_wal = index_dir / f"index-v{store.FACTS_VERSION - 1}.sqlite-wal"
    orphan_shm = index_dir / f"index-v{store.FACTS_VERSION - 1}.sqlite-shm"
    orphan_wal.write_bytes(b"WAL-HEADER" + CANARY.encode())
    orphan_shm.write_bytes(b"SHM-HEADER")
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    reg_path = paths.default_registry()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text('{"version": 1, "threads": [], "archived": [], "deleted": []}\n')

    rc = cli.main(["data", "exclusions", "--forget", "--json", "--registry", str(reg_path)])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert not orphan_wal.exists()
    assert not orphan_shm.exists()
    assert sorted(doc["removedSidecars"]) == sorted([str(orphan_wal), str(orphan_shm)])
    assert CANARY.encode() not in _raw_index_bytes(index_dir)

    prune_dir = tmp_path / "prune"
    prune_dir.mkdir()
    for name in ("index-v0.sqlite", "index-v0.sqlite-shm", "index-v0.sqlite-wal"):
        (prune_dir / name).write_bytes(b"x")
    removed = [p.name for p in store.prune_old_versions(prune_dir, 1)]
    assert removed.index("index-v0.sqlite-wal") < removed.index("index-v0.sqlite")
    assert removed.index("index-v0.sqlite-shm") < removed.index("index-v0.sqlite")


def test_refresh_dropping_excluded_rows_as_vanished_sets_marker_and_scrubs(tmp_path):
    index_dir = tmp_path / "analysis"
    db_path, roots = _seed_index(tmp_path, index_dir)
    _set_exclusions(tmp_path, ["claude:ses-hidden"])
    assert CANARY.encode() in _raw_index_bytes(index_dir)

    with closing(store.connect(db_path)) as conn:
        discovery = ingest.discover(roots, store.known_agents(conn))
        ingest.refresh(conn, discovery, now_iso=NOW.isoformat(), notice=lambda _m: None)

    with closing(store.connect(db_path, read_only=True)) as conn:
        assert store.scrub_pending(conn) is False
    assert CANARY.encode() not in _raw_index_bytes(index_dir)
