import fcntl
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ringleader import cli, exclusions, paths
from ringleader.analysis import ingest, store
from tests.analysis.factories import write_claude, write_jsonl
from tests.cleanup_world import exclude

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)
A1 = "aaaaaaaa-1111-4111-8111-111111111111"
A2 = "aaaaaaaa-2222-4222-8222-222222222222"
B1 = "bbbbbbbb-1111-4111-8111-111111111111"
OLD = "cccccccc-1111-4111-8111-111111111111"
SECRET = "secret-command-71dd5741"


@pytest.fixture
def home_a(tmp_path):
    roots = ingest.Roots(tmp_path / "a", tmp_path / "codex", tmp_path / "archive")
    for folder in (roots.claude, roots.codex, roots.archive):
        folder.mkdir()
    write_claude(roots.claude, A1)
    write_claude(roots.claude, A2, (SECRET,))
    return roots


@pytest.fixture
def home_b(home_a, tmp_path):
    roots = replace(home_a, claude=tmp_path / "b")
    write_claude(roots.claude, B1)
    return roots


@pytest.fixture
def index_dir(tmp_path):
    return tmp_path / "index"


def _run(index_dir, roots, **kwargs):
    options = {"refresh": True, "rebuild": False, "notice": lambda _m: None, **kwargs}
    return ingest.prepare_index(index_dir, roots=roots, now=NOW, **options)


def _sessions(stats):
    with closing(store.connect(Path(stats.path), read_only=True)) as conn:
        return {r[0] for r in conn.execute("SELECT session_id FROM transcripts")}


def _forget_folders(stats):
    with closing(store.connect(Path(stats.path))) as conn:
        conn.execute("DELETE FROM meta WHERE key = ?", (store.FOLDERS_KEY,))


def _exclude(tmp_path, *sessions):
    exclude(tmp_path, sessions=[("claude-code", session) for session in sessions])


def _write_codex(folder, thread, name="2026/10/02"):
    path = folder / name / f"rollout-2026-10-02T10-00-00-{thread}.jsonl"
    meta = {"id": thread, "cwd": "/c"}
    return write_jsonl(
        path, [{"type": "session_meta", "timestamp": "2026-10-02T10:00:00Z", "payload": meta}]
    )


def test_a_run_under_another_home_leaves_the_first_index_alone(home_a, home_b, index_dir):
    _run(index_dir, home_a)
    other = _run(index_dir, home_b)
    again = _run(index_dir, home_a)
    assert (other.changed, other.removed, _sessions(other)) == (1, 0, {B1})
    assert (again.changed, again.removed, _sessions(again)) == (0, 0, {A1, A2})


def test_no_refresh_answers_for_its_own_home(home_a, home_b, index_dir):
    for roots in (home_a, home_b):
        _run(index_dir, roots)
    read_a, read_b = (_run(index_dir, r, refresh=False) for r in (home_a, home_b))
    assert (_sessions(read_a), read_a.folders) == ({A1, A2}, home_a.folders())
    assert (_sessions(read_b), read_b.folders) == ({B1}, home_b.folders())


def test_no_refresh_under_a_home_without_an_index_says_what_to_run(home_a, home_b, index_dir):
    _run(index_dir, home_a)
    with pytest.raises(store.IndexUnavailable, match="run without --no-refresh") as caught:
        _run(index_dir, home_b, refresh=False)
    assert caught.value.exit_code == store.EXIT_NO_INDEX
    assert str(home_b.claude) in str(caught.value)


def test_a_session_deleted_from_a_home_leaves_only_that_index(home_a, home_b, index_dir):
    for roots in (home_a, home_b):
        _run(index_dir, roots)
    write_claude(home_a.claude, A2).unlink()
    assert _run(index_dir, home_a).removed == 1
    assert _sessions(_run(index_dir, home_b)) == {B1}


def test_an_index_without_recorded_folders_goes_to_the_home_its_rows_are_from(
    home_a, home_b, index_dir
):
    released = _run(index_dir, home_a)
    _forget_folders(released)
    assert _run(index_dir, home_b).path != released.path
    kept = _run(index_dir, home_a)
    assert (kept.path, kept.changed) == (released.path, 0)


def test_no_refresh_reads_an_unrecorded_index_in_a_read_only_folder_that_has_wal_files(
    home_a, index_dir
):
    write_claude(home_a.archive, OLD)
    released = _run(index_dir, home_a)
    _forget_folders(released)
    before = Path(released.path).read_bytes()
    with closing(store.connect(Path(released.path), read_only=True)) as conn:
        store.counts(conn)
        index_dir.chmod(0o500)
        try:
            read = _run(index_dir, home_a, refresh=False)
        finally:
            index_dir.chmod(0o700)
    assert _sessions(read) == {A1, A2, OLD}
    assert Path(released.path).read_bytes() == before


@pytest.mark.parametrize("archived", [(), (OLD,)], ids=["no rows", "archived rows only"])
def test_an_index_that_fits_every_home_stays_with_the_first_to_refresh_it(
    archived, tmp_path, home_a, home_b, index_dir
):
    empty = replace(home_a, claude=tmp_path / "empty")
    empty.claude.mkdir()
    for session in archived:
        write_claude(home_a.archive, session)
    released = _run(index_dir, empty)
    _forget_folders(released)

    first = _run(index_dir, empty)
    with pytest.raises(store.IndexUnavailable):
        _run(index_dir, home_b, refresh=False)
    second = _run(index_dir, home_b)

    assert first.path == released.path
    assert second.path != first.path
    assert _sessions(second) == {B1, *archived}
    assert _sessions(_run(index_dir, empty, refresh=False)) == set(archived)


def test_an_index_refilled_by_a_release_without_the_record_is_not_trusted(
    home_a, home_b, index_dir
):
    first = _run(index_dir, home_a)
    with closing(store.connect(Path(first.path))) as conn:
        ingest.refresh(
            conn, ingest.discover(home_b), now_iso=NOW.isoformat(), notice=lambda _m: None
        )
    with pytest.raises(store.IndexUnavailable):
        _run(index_dir, home_a, refresh=False)
    assert _sessions(_run(index_dir, home_b, refresh=False)) == {B1}
    assert _sessions(_run(index_dir, home_a)) == {A1, A2}


def test_a_home_that_cannot_be_listed_keeps_its_rows(home_a, home_b, index_dir):
    for roots in (home_a, home_b):
        _run(index_dir, roots)
    shutil.move(home_a.claude, home_a.claude.with_name("away"))
    assert _sessions(_run(index_dir, home_a)) == {A1, A2}


def test_an_unrecorded_index_drops_the_failures_of_other_homes(home_a, home_b, index_dir):
    def broken(ref):
        raise ValueError(ref.path.name)

    failed = _run(index_dir, home_a, extractor=broken)
    _forget_folders(failed)
    taken = _run(index_dir, home_b)
    assert (taken.path, taken.failed) == (failed.path, 0)


@pytest.mark.parametrize("refresh", [True, False])
def test_an_excluded_session_leaves_the_index_of_a_home_not_looked_at(
    refresh, tmp_path, home_a, home_b, index_dir
):
    of_a = Path(_run(index_dir, home_a).path)
    _run(index_dir, home_b)
    assert SECRET.encode() in of_a.read_bytes()
    _exclude(tmp_path, A2)

    _run(index_dir, home_b, refresh=refresh)

    stored = b"".join(p.read_bytes() for p in index_dir.glob("index-v*"))
    assert SECRET.encode() not in stored
    assert _sessions(_run(index_dir, home_a, refresh=False)) == {A1}


def test_other_homes_indexes_are_not_rewritten_when_nothing_listed_is_in_them(
    tmp_path, home_a, home_b, index_dir
):
    of_a = Path(_run(index_dir, home_a).path)
    _run(index_dir, home_b)
    _exclude(tmp_path, OLD)
    before = of_a.stat().st_mtime_ns
    _run(index_dir, home_b)
    assert of_a.stat().st_mtime_ns == before


@contextmanager
def _held(index):
    with store.lock_path_for(index).open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        release = threading.Timer(5, lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN))
        release.start()
        try:
            yield
        finally:
            release.cancel()
            release.join()


def test_a_busy_index_of_another_home_is_left_for_the_next_run(tmp_path, home_a, home_b, index_dir):
    of_a = Path(_run(index_dir, home_a).path)
    _run(index_dir, home_b)
    _exclude(tmp_path, A2)
    notices = []
    with _held(of_a):
        read = _run(index_dir, home_b, refresh=False, notice=notices.append)
    assert _sessions(read) == {B1}
    assert ingest.WAITING_NOTICE not in notices
    assert "the next run will finish it" in "".join(notices)
    _run(index_dir, home_b, refresh=False)
    assert _sessions(_run(index_dir, home_a, refresh=False)) == {A1}


def test_a_build_for_another_home_does_not_hold_this_one_up(home_a, home_b, index_dir):
    first = Path(_run(index_dir, home_a).path)
    notices = []
    with _held(first):
        with pytest.raises(store.IndexUnavailable, match="no complete analysis index"):
            _run(index_dir, home_b, refresh=False, notice=notices.append)
        built = _run(index_dir, home_b, notice=notices.append)
    assert (built.changed, built.stale) == (1, False)
    assert ingest.WAITING_NOTICE not in notices


def test_pruning_leaves_an_old_index_that_is_in_use(tmp_path):
    busy, free = (tmp_path / f"index-v1-{key * 12}.sqlite" for key in "ab")
    busy.touch()
    free.touch()
    with _held(busy):
        assert store.prune_old_versions(tmp_path, 2) == (free,)
    assert busy.exists()


def test_two_homes_that_start_together_get_an_index_each(home_a, home_b, index_dir):
    with ThreadPoolExecutor(2) as pool:
        runs = [pool.submit(_run, index_dir, roots) for roots in (home_a, home_b)]
        built = [run.result(timeout=60) for run in runs]
    assert [_sessions(stats) for stats in built] == [{A1, A2}, {B1}]


def test_a_damaged_index_of_another_home_is_only_reported(tmp_path, home_a, home_b, index_dir):
    _run(index_dir, home_a)
    damaged = Path(_run(index_dir, home_b).path)
    for sidecar in ("-wal", "-shm"):
        damaged.with_name(damaged.name + sidecar).unlink(missing_ok=True)
    damaged.write_bytes(b"not a database" * 100)
    _exclude(tmp_path, OLD)
    notices = []
    assert _sessions(_run(index_dir, home_a, notice=notices.append)) == {A1, A2}
    assert str(damaged) in "".join(notices)


def test_a_damaged_own_index_does_not_stop_the_clean_up_of_others(
    tmp_path, home_a, home_b, index_dir
):
    damaged = Path(_run(index_dir, home_b).path)
    of_a = Path(_run(index_dir, home_a).path)
    damaged.write_bytes(b"not a database" * 100)
    _exclude(tmp_path, A2)
    with pytest.raises(store.IndexUnavailable, match="cannot read"):
        _run(index_dir, home_b)
    assert SECRET.encode() not in of_a.read_bytes()


def test_an_index_with_a_damaged_record_is_judged_by_its_rows(home_a, home_b, index_dir):
    first = _run(index_dir, home_a)
    with closing(store.connect(Path(first.path))) as conn:
        conn.execute("UPDATE meta SET value = '[1' WHERE key = ?", (store.FOLDERS_KEY,))
    assert _run(index_dir, home_b).path != first.path
    assert _run(index_dir, home_a).changed == 0


def test_codex_homes_are_kept_apart_too(tmp_path, home_a, index_dir):
    other = replace(home_a, codex=tmp_path / "codex-other")
    here, there = ("01a0118b-f3a9-7453-af81-02d2d94a4e6" + end for end in "45")
    _write_codex(home_a.codex, here)
    _write_codex(other.codex, there)
    _run(index_dir, home_a)
    _run(index_dir, other)
    assert _sessions(_run(index_dir, home_a, refresh=False)) == {A1, A2, here}
    assert _sessions(_run(index_dir, other, refresh=False)) == {A1, A2, there}


def test_a_folder_exclusion_reaches_the_rest_of_a_thread_in_another_codex_home(
    tmp_path, home_a, home_b, index_dir
):
    thread = "01a0118b-f3a9-7453-af81-02d2d94a4e64"
    _write_codex(home_a.codex, thread, "2026/10/01")
    _write_codex(home_a.codex, thread, "2026/10/02")
    of_a = _run(index_dir, home_a)
    elsewhere = replace(home_b, codex=tmp_path / "codex-other")
    elsewhere.codex.mkdir()
    exclude(tmp_path, folders=[home_a.codex.resolve() / "2026/10/01"])
    _run(index_dir, elsewhere)
    assert _sessions(of_a) == {A1, A2}


def _record_fork(home, source, target):
    registry = exclusions.checkpoint_registry(home)
    registry.parent.mkdir(parents=True)
    ends = {
        name: {"agent": "claude-code", "nativeId": session}
        for name, session in (("source", source), ("target", target))
    }
    registry.write_text(json.dumps({"version": 1, "conversionLineage": {"x": ends}}))


def test_a_fork_recorded_in_another_home_leaves_that_homes_index(tmp_path, home_b, index_dir):
    fork = replace(home_b, claude=tmp_path / "work" / "projects")
    write_claude(fork.claude, A1)
    write_claude(fork.claude, A2)
    of_fork = _run(index_dir, fork)
    _record_fork(tmp_path / "work", A1, A2)
    _exclude(tmp_path, A1)
    _run(index_dir, home_b)
    assert _sessions(of_fork) == set()


def test_an_archived_fork_recorded_in_another_home_stays_out_of_every_index(
    tmp_path, home_b, index_dir
):
    work = replace(home_b, claude=tmp_path / "work" / "projects")
    write_claude(work.claude, A1)
    write_claude(home_b.archive, A2)
    _run(index_dir, work)
    assert A2 in _sessions(_run(index_dir, home_b))
    _record_fork(tmp_path / "work", A1, A2)
    _exclude(tmp_path, A1)
    assert _sessions(_run(index_dir, home_b)) == {B1}
    notices = []
    assert _sessions(_run(index_dir, home_b, notice=notices.append)) == {B1}
    assert notices == []


def test_a_damaged_fork_record_of_another_home_stops_the_run_after_listed_sessions_are_gone(
    tmp_path, home_a, home_b, index_dir, capsys
):
    work = replace(home_a, claude=tmp_path / "work" / "projects")
    write_claude(work.claude, A1)
    write_claude(work.claude, A2)
    of_work = _run(index_dir, work)
    of_b = _run(index_dir, home_b)
    _record_fork(tmp_path / "work", A1, A2)
    exclusions.checkpoint_registry(tmp_path / "work").write_text("{")
    _exclude(tmp_path, A1, B1)
    with pytest.raises(exclusions.ExclusionError, match="delete its index file"):
        _run(index_dir, home_b)
    assert (_sessions(of_work), _sessions(of_b)) == ({A2}, set())


def test_forget_with_a_damaged_fork_record_removes_listed_sessions_and_fails(
    tmp_path, home_b, index_dir, capsys
):
    work = replace(home_b, claude=tmp_path / "work" / "projects")
    write_claude(work.claude, A1)
    of_work = _run(index_dir, work)
    _record_fork(tmp_path / "work", A1, A2)
    exclusions.checkpoint_registry(tmp_path / "work").write_text("{")
    _exclude(tmp_path, A1)
    assert cli.main(["data", "exclusions", "--forget", "--index", str(index_dir)]) == 1
    assert "delete its index file" in capsys.readouterr().err
    assert _sessions(of_work) == set()


def test_forget_finds_forks_of_a_home_whose_index_is_of_an_older_version(
    tmp_path, home_b, index_dir, monkeypatch, capsys
):
    work = replace(home_b, claude=tmp_path / "work" / "projects")
    write_claude(work.claude, A1)
    write_claude(work.claude, A2)
    of_work = _run(index_dir, work)
    _record_fork(tmp_path / "work", A1, A2)
    _exclude(tmp_path, A1)
    monkeypatch.setattr(store, "FACTS_VERSION", store.FACTS_VERSION + 1)
    assert cli.main(["data", "exclusions", "--forget", "--index", str(index_dir)]) == 0
    assert _sessions(of_work) == set()


def test_a_refresh_scrubs_what_its_discovery_lists_as_excluded(tmp_path, home_a, index_dir):
    built = _run(index_dir, home_a)
    _exclude(tmp_path, A2)
    listed = exclusions.current()
    (tmp_path / "exclude.json").write_text('{"version": 1, "sessions": [], "paths": []}')
    with closing(store.connect(Path(built.path))) as conn:
        discovery = ingest.discover(home_a, store.known_agents(conn), listed=lambda: listed)
        ingest.refresh(conn, discovery, now_iso=NOW.isoformat(), notice=lambda _m: None)
    assert _sessions(built) == {A1}
    assert SECRET.encode() not in Path(built.path).read_bytes()


def test_a_home_that_loses_the_first_index_while_it_waits_builds_under_its_own_lock(
    tmp_path, home_a, home_b, index_dir
):
    of_a = Path(_run(tmp_path / "elsewhere", home_a).path)
    index_dir.mkdir()
    first = index_dir / of_a.name
    waiting = threading.Event()
    own_lock_held = []

    def extractor(ref):
        own = store.lock_path_for(store.index_path_for(index_dir, home_b.folders()))
        with store.index_write_lock(own, wait=False) as acquired:
            own_lock_held.append((own.name != "index.lock", not acquired))
        return ingest.extract(ref)

    def notice(message):
        if message == ingest.WAITING_NOTICE:
            waiting.set()

    with ThreadPoolExecutor(1) as pool:
        with _held(first):
            run = pool.submit(_run, index_dir, home_b, notice=notice, extractor=extractor)
            assert waiting.wait(4)
            shutil.copy(of_a, first)
        built = run.result(timeout=60)
    assert own_lock_held == [(True, True)]
    assert (_sessions(built), Path(built.path) != first) == ({B1}, True)


def test_a_new_facts_version_removes_the_indexes_of_every_home(
    home_a, home_b, index_dir, monkeypatch
):
    old = [Path(_run(index_dir, roots).path) for roots in (home_a, home_b)]
    sidecar = old[1].with_name(f"{old[1].name}-wal")
    sidecar.touch()
    monkeypatch.setattr(store, "FACTS_VERSION", store.FACTS_VERSION + 1)
    _run(index_dir, home_a)
    assert [p.exists() for p in (*old, sidecar)] == [False, False, False]


def test_a_relative_home_finds_the_same_index(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name, folder in (("CLAUDE_CONFIG_DIR", "claude"), ("CODEX_HOME", "codex")):
        monkeypatch.setenv(name, folder)
    for name in ("SESSION_TRACKER_PROJECTS_DIR", "CODEX_SESSIONS_DIR"):
        monkeypatch.delenv(name)
    assert ingest.default_roots().folders() == {
        "claude": str(tmp_path / "claude" / "projects"),
        "codex": str(tmp_path / "codex" / "sessions"),
    }


def test_the_exclusions_report_covers_a_kept_index_and_names_it(
    tmp_path, home_a, index_dir, capsys
):
    _run(index_dir, home_a)
    _exclude(tmp_path, A2)
    assert cli.main(["data", "exclusions", "--index", str(index_dir)]) == 0
    out = capsys.readouterr().out
    assert "1 transcripts in the analysis index" in out
    assert f"--forget --index {index_dir}` to remove it" in out


def test_forget_scrubs_the_state_dir_and_every_kept_index_once(tmp_path, home_a, capsys):
    dirs = [paths.analysis_dir(), tmp_path / "kept1", tmp_path / "kept2"]
    files = [Path(_run(d, home_a).path) for d in dirs]
    _exclude(tmp_path, A2)
    named = [arg for d in (dirs[1], dirs[2], dirs[0]) for arg in ("--index", str(d))]
    assert cli.main(["data", "exclusions", "--forget", "--json", *named]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert (doc["indexTranscripts"], doc["scrubbedIndexes"]) == (3, [str(f) for f in files])
    assert [SECRET.encode() in f.read_bytes() for f in files] == [False] * 3


@pytest.mark.parametrize("name", ["", "typo", "empty", "locks"])
def test_exclusions_refuses_a_folder_without_an_index(name, tmp_path, capsys):
    (tmp_path / "empty").mkdir()
    (tmp_path / "locks").mkdir()
    (tmp_path / "locks" / "index-v11-0123456789ab.lock").touch()
    given = str(tmp_path / name) if name else ""
    with pytest.raises(SystemExit, match="2"):
        cli.main(["data", "exclusions", "--forget", "--index", given])
    assert f"--index {given!r}" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [(), ("session", A1), ("issues",)], ids=str)
def test_every_view_names_its_folders(argv, tmp_path, home_a, index_dir, monkeypatch, capsys):
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(home_a.claude))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home_a.codex))
    shared = ["analyze", *argv, "--index", str(index_dir)]
    assert cli.main([*shared, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["index"]["folders"] == home_a.folders()
    assert cli.main(shared) == 0
    assert f"folders: claude {home_a.claude}, codex {home_a.codex}" in capsys.readouterr().out
