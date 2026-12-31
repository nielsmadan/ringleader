from __future__ import annotations

import fcntl
import json
import os
import shlex
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Literal

from .. import errorlog, exclusions, paths
from ..compressed import open_text, prefer_plain
from ..sources.base import stat_fingerprint
from ..sources.claude_code import default_projects_dir
from ..sources.codex import default_codex_dir
from ..usage.codex import StartCache
from . import store, taxonomy
from .adapters import ADAPTERS, ARCHIVE_GLOBS, BY_AGENT, Roots
from .codex import start_cache
from .episodes import Episode, episodes_for
from .facts import Agent, Root, TranscriptFacts, TranscriptRef
from .health import ThreadStats, thread_stats
from .signals import SignalHit, detect

COMMIT_EVERY = 200
FAILURE_RATIO_LIMIT = 0.20
FAILURE_RATIO_MIN_ATTEMPTED = 20
SNIFF_LINES = 20
SCRUB_BUSY_TIMEOUT_SECONDS = 0.5
WAITING_NOTICE = "waiting for another rl process to finish the analysis index…"
FOREIGN_FIRST_TYPES = frozenset({"session_start", "session"})


type Listed = Callable[[], exclusions.Exclusions]


@dataclass(frozen=True)
class Discovery:
    refs: tuple[TranscriptRef, ...]
    unavailable: frozenset[Root]
    roots: Roots
    listed: Listed


@dataclass(frozen=True)
class IngestStats:
    path: str
    facts_version: int
    derive_version: int
    transcripts: int
    attempted: int
    changed: int
    removed: int
    failed_now: int
    failed: int
    rederived: bool
    complete: bool
    stale: bool
    writable: bool
    seconds: float
    folders: store.Folders


type Extractor = Callable[[TranscriptRef], TranscriptFacts | None]
type Notice = Callable[[str], None]
type _Outcome = Literal["skipped", "changed", "failed"]


class _Unwritable(Exception):
    pass


def default_roots() -> Roots:
    return Roots(
        default_projects_dir().absolute(), default_codex_dir().absolute(), paths.archive_root()
    )


def _fingerprint(path: Path) -> str | None:
    try:
        own = stat_fingerprint(path.stat())
    except OSError:
        return None
    if "subagents" not in path.parts:
        return own
    try:
        return f"{own}|{stat_fingerprint(path.with_suffix('.meta.json').stat())}"
    except OSError:
        return own


def _listed() -> exclusions.Exclusions:
    return exclusions.current()


def _globbed(root: Path, patterns: Iterable[str], listed: Listed) -> list[Path]:
    found = (p for pattern in patterns for p in root.glob(pattern) if p.is_file())
    return prefer_plain(listed().visible(found))


type Known = Mapping[str, tuple[Agent, str]]


def _refs(
    files: Iterable[Path], agent_of: Callable[[Path], Agent | None], root: Root, known: Known
) -> Iterator[TranscriptRef]:
    for path in files:
        fingerprint = _fingerprint(path)
        if fingerprint is None:
            continue
        prior = known.get(str(path))
        agent = prior[0] if prior is not None and prior[1] == fingerprint else agent_of(path)
        if agent:
            yield TranscriptRef(path, agent, root, root == "archive", fingerprint)


def _sniff_record(record: object) -> Agent | Literal["foreign"] | None:
    if not isinstance(record, dict):
        return None
    found = next((a.agent for a in ADAPTERS if a.sniff(record)), None)
    if found is not None:
        return found
    return "foreign" if record.get("type") in FOREIGN_FIRST_TYPES else None


def _parsed(raw: str) -> object:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def sniff_agent(path: Path) -> Agent | None:
    try:
        with open_text(path, errors="replace") as fh:
            verdicts = (_sniff_record(_parsed(raw)) for raw in islice(fh, SNIFF_LINES))
            found = next((v for v in verdicts if v is not None), None)
    except OSError:
        return None
    return None if found == "foreign" else found


def _listable(root: Path) -> bool:
    try:
        with os.scandir(root):
            return True
    except OSError:
        return False


def _fixed(agent: Agent) -> Callable[[Path], Agent | None]:
    return lambda _path: agent


def discover(roots: Roots, known: Known | None = None, *, listed: Listed = _listed) -> Discovery:
    seen: Known = known or {}
    located: tuple[tuple[Root, Path], ...] = (
        *((a.root, a.live_dir(roots)) for a in ADAPTERS),
        ("archive", roots.archive),
    )
    unavailable = frozenset(name for name, d in located if not _listable(d))
    refs = (
        *(
            ref
            for a in ADAPTERS
            for ref in _refs(
                _globbed(a.live_dir(roots), a.globs, listed), _fixed(a.agent), a.root, seen
            )
        ),
        *_refs(_globbed(roots.archive, ARCHIVE_GLOBS, listed), sniff_agent, "archive", seen),
    )
    return Discovery(refs=refs, unavailable=unavailable, roots=roots, listed=listed)


def extract(ref: TranscriptRef, starts: StartCache | None = None) -> TranscriptFacts | None:
    adapter = BY_AGENT.get(ref.agent)
    return adapter.extract(ref, starts) if adapter is not None else None


def run_extractor() -> Extractor:
    starts = start_cache()
    return lambda ref: extract(ref, starts)


def derive(
    facts: TranscriptFacts,
) -> tuple[tuple[SignalHit, ...], tuple[Episode, ...], ThreadStats]:
    hits = detect(facts)
    episodes = episodes_for(facts, hits)
    return hits, episodes, thread_stats(facts, episodes)


def _ingest_one(
    conn: sqlite3.Connection, ref: TranscriptRef, extractor: Extractor, now_iso: str, notice: Notice
) -> _Outcome:
    conn.execute("SAVEPOINT transcript")
    try:
        facts = extractor(ref)
        if facts is not None:
            store.replace_transcript(conn, facts, *derive(facts))
    except Exception as error:  # noqa: BLE001 -- any failure is recorded against its transcript
        errorlog.record(f"analyze: indexing {ref.path}", error)
        conn.execute("ROLLBACK TO transcript")
        conn.execute("RELEASE transcript")
        store.record_failure(conn, ref, f"{type(error).__name__}: {error}", now_iso)
        notice(
            f"rl analyze: could not index {taxonomy.printable(str(ref.path))}:"
            f" {taxonomy.printable(str(error))}"
        )
        return "failed"
    conn.execute("RELEASE transcript")
    return "skipped" if facts is None else "changed"


def _todo(conn: sqlite3.Connection, discovery: Discovery) -> list[TranscriptRef]:
    stored = store.fingerprints(conn)
    failed = store.failed_paths(conn)
    return [
        ref
        for ref in discovery.refs
        if stored.get(str(ref.path)) != ref.fingerprint
        and failed.get(str(ref.path)) != (ref.fingerprint, store.FACTS_VERSION)
    ]


def _missing(path: str) -> bool:
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _vanished(conn: sqlite3.Connection, discovery: Discovery) -> tuple[list[str], list[str]]:
    current = {str(ref.path) for ref in discovery.refs}
    stored = store.stored_roots(conn)
    gone = sorted(
        path
        for path, root in stored.items()
        if path not in current and root not in discovery.unavailable
    )
    stale_failures = sorted(
        path
        for path in store.failed_paths(conn)
        if path not in current
        and path not in stored
        and (_missing(path) or not discovery.roots.hold(path))
    )
    return gone, stale_failures


def refresh(
    conn: sqlite3.Connection,
    discovery: Discovery,
    *,
    now_iso: str,
    notice: Notice,
    extractor: Extractor | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> IngestStats:
    start = time.monotonic()
    run = extractor or run_extractor()
    cold = store.is_cold(conn)
    todo = _todo(conn, discovery)
    outcomes: list[_Outcome] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        vanished, stale_failures = _vanished(conn, discovery)
        excluded = discovery.listed()
        excl_paths = excluded_transcripts(conn, excluded) if excluded else ()
        to_drop = list(dict.fromkeys([*vanished, *stale_failures, *excl_paths]))
        dropped_excluded = bool(
            excl_paths or (excluded and any(excluded.covers(p) for p in to_drop))
        )
        store.drop_transcripts(conn, to_drop)
        if dropped_excluded:
            store.mark_scrub_pending(conn)
        for ref in todo:
            outcomes.append(_ingest_one(conn, ref, run, now_iso, notice))
            if len(outcomes) % COMMIT_EVERY == 0:
                conn.execute("COMMIT")
                conn.execute("BEGIN IMMEDIATE")
            if progress is not None:
                progress(len(outcomes), len(todo))
        for adapter in ADAPTERS:
            if adapter.after_ingest is not None:
                adapter.after_ingest(conn)
        if not cold:
            store.mark_complete(conn, now_iso)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if cold:
        store.finish_cold_build(conn)
        with store.transaction(conn):
            store.mark_complete(conn, now_iso)
    if store.scrub_pending(conn):
        timeout_ms = int(min(store.BUSY_TIMEOUT_SECONDS, SCRUB_BUSY_TIMEOUT_SECONDS) * 1000)
        prev_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        try:
            _finish_scrub(conn)
        except sqlite3.Error as error:
            raise store.IndexUnavailable(
                f"the analysis index at {_db_path(conn)} could not finish removing excluded"
                f" sessions ({error}); the next run will finish it",
                reason="unwritable",
                path=Path(_db_path(conn)),
            ) from error
        finally:
            conn.execute(f"PRAGMA busy_timeout = {prev_ms}")
    transcripts, failed = store.counts(conn)
    facts_version, derive_version = store.index_versions(conn)
    return IngestStats(
        path=str(_db_path(conn)),
        facts_version=facts_version or 0,
        derive_version=derive_version or 0,
        transcripts=transcripts,
        attempted=sum(1 for o in outcomes if o != "skipped"),
        changed=outcomes.count("changed"),
        removed=len(vanished),
        failed_now=outcomes.count("failed"),
        failed=failed,
        rederived=False,
        complete=True,
        stale=False,
        writable=True,
        seconds=time.monotonic() - start,
        folders=discovery.roots.folders(),
    )


def _db_path(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return str(row["file"])


def _current(stats: IngestStats) -> bool:
    return stats.complete and (stats.facts_version, stats.derive_version) == (
        store.FACTS_VERSION,
        store.DERIVE_VERSION,
    )


def _snapshot(path: Path, folders: store.Folders) -> IngestStats | None:
    if not path.is_file():
        return None
    try:
        with closing(store.connect(path, read_only=True)) as conn:
            facts_version, derive_version = store.index_versions(conn)
            if facts_version is None or not store.serves(conn, folders):
                return None
            transcripts, failed = store.counts(conn)
            complete = store.is_complete(conn)
    except sqlite3.Error as error:
        raise store.unreadable(path, error) from error
    return IngestStats(
        path=str(path),
        facts_version=facts_version,
        derive_version=derive_version or 0,
        transcripts=transcripts,
        attempted=0,
        changed=0,
        removed=0,
        failed_now=0,
        failed=failed,
        rederived=False,
        complete=complete,
        stale=False,
        writable=True,
        seconds=0.0,
        folders=folders,
    )


def _mismatch(path: Path) -> store.IndexUnavailable:
    return store.IndexUnavailable(
        f"analysis index {path} was built by a different rl version; run without --no-refresh",
        reason="mismatch",
        path=path,
    )


def _wait_for_writer(lock_path: Path, notice: Notice) -> None:
    try:
        handle = lock_path.open("rb")
    except OSError:
        return
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            notice(WAITING_NOTICE)
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_without_refresh(index_dir: Path, notice: Notice, folders: store.Folders) -> IngestStats:
    path = store.index_path_for(index_dir, folders)
    found = _snapshot(path, folders)
    if found is None or not _current(found):
        _wait_for_writer(store.lock_path_for(path), notice)
        path = store.index_path_for(index_dir, folders)
        found = _snapshot(path, folders)
    if found is not None and found.complete:
        if _current(found):
            return found
        raise _mismatch(path)
    raise store.IndexUnavailable(
        f"no complete analysis index of {' and '.join(folders.values())}"
        f" at {path}; run without --no-refresh to build it",
        reason="missing",
        path=path,
    )


def _read_unwritable(path: Path, error: BaseException, folders: store.Folders) -> IngestStats:
    try:
        found = _snapshot(path, folders)
    except store.IndexUnavailable:
        found = None
    if found is not None and _current(found):
        return replace(found, writable=False)
    raise store.IndexUnavailable(
        f"cannot write the analysis index at {path}: {error}", reason="unwritable", path=path
    )


def _acquire(stack: ExitStack, index_path: Path, *, wait: bool) -> bool:
    try:
        paths.ensure_analysis_dir(index_path.parent)
        return stack.enter_context(
            store.index_write_lock(store.lock_path_for(index_path), wait=wait)
        )
    except OSError as error:
        raise _Unwritable(error) from error


@dataclass(frozen=True)
class _Build:
    index_dir: Path
    path: Path
    rebuild: bool
    roots: Roots
    now_iso: str
    notice: Notice
    extractor: Extractor | None
    progress: Callable[[int, int], None] | None

    def __call__(self) -> IngestStats:
        start = time.monotonic()
        try:
            conn, _ = store.open_index_for_write(self.index_dir, self.now_iso, self.roots.folders())
        except (OSError, sqlite3.OperationalError) as error:
            raise _Unwritable(error) from error
        except sqlite3.DatabaseError as error:
            raise store.unreadable(self.path, error) from error
        with closing(conn):
            if self.rebuild:
                store.reset_fingerprints(conn)
            rederived = store.index_versions(conn)[1] != store.DERIVE_VERSION
            if rederived:
                store.rederive(conn, derive, self.now_iso, self.notice)
            stats = refresh(
                conn,
                discover(
                    self.roots,
                    store.known_agents(conn),
                    listed=partial(exclusions_for, self.index_dir),
                ),
                now_iso=self.now_iso,
                notice=self.notice,
                extractor=self.extractor,
                progress=self.progress,
            )
        return replace(stats, rederived=rederived, seconds=time.monotonic() - start)


def excluded_transcripts(
    conn: sqlite3.Connection, excluded: exclusions.Exclusions
) -> tuple[str, ...]:
    known = conn.execute("SELECT path, agent, session_id FROM transcripts").fetchall()
    failed = conn.execute("SELECT path FROM failures").fetchall()
    return (
        *(r[0] for r in known if excluded.covers(r[0]) or excluded.covers_session(r[1], r[2])),
        *(r[0] for r in failed if excluded.covers(r[0])),
    )


def _truncate_wal(conn: sqlite3.Connection) -> None:
    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if row is None or row[0] != 0 or row[1] > 0:
        raise sqlite3.OperationalError(
            "another process is using the analysis index; WAL could not be truncated"
        )


def _finish_scrub(conn: sqlite3.Connection) -> None:
    # secure_delete leaves copies behind in pages that were rebalanced
    conn.execute("VACUUM")
    _truncate_wal(conn)
    with store.transaction(conn):
        store.clear_scrub_pending(conn)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def drop_excluded(
    path: Path, excluded: exclusions.Exclusions, *, always_scrub: bool = False
) -> None:
    timeout = min(store.BUSY_TIMEOUT_SECONDS, SCRUB_BUSY_TIMEOUT_SECONDS)
    with closing(store.connect(path, busy_timeout=timeout)) as conn:
        conn.execute("PRAGMA secure_delete = ON")
        with store.transaction(conn):
            to_drop = excluded_transcripts(conn, excluded) if excluded else ()
            if to_drop:
                store.drop_transcripts(conn, to_drop)
                store.mark_scrub_pending(conn)
            elif always_scrub:
                store.mark_scrub_pending(conn)
            elif not store.scrub_pending(conn):
                return
        _finish_scrub(conn)


def _has_scrub_marker(path: Path) -> bool:
    try:
        with closing(store.connect(path, read_only=True)) as conn:
            return store.scrub_pending(conn)
    except sqlite3.Error:
        return False


def _run_under_write_lock(
    lock_path: Path, notice: Notice | None, action: Callable[[], None], *, wait: bool
) -> None:
    with store.index_write_lock(lock_path, wait=False) as acquired:
        if acquired:
            action()
            return
    if not wait:
        raise BlockingIOError("another rl process is updating the analysis index")
    if notice is not None:
        notice(WAITING_NOTICE)
    with store.index_write_lock(lock_path, wait=True):
        action()


def forget_command(index_dir: Path) -> str:
    command = "rl data exclusions --forget"
    if index_dir.resolve() == paths.analysis_dir().resolve():
        return command
    return f"{command} --index {shlex.quote(str(index_dir))}"


def _folders_in(path: Path) -> store.Folders:
    try:
        with closing(store.connect(path, read_only=True)) as conn:
            return store.recorded_folders(conn) or {}
    except sqlite3.Error:
        return {}


def exclusions_for(index_dir: Path) -> exclusions.Exclusions:
    # every index holds the whole archive, so a fork that only one home recorded concerns all
    listed = exclusions.current()
    if not listed:
        return listed
    recorded = [_folders_in(path) for path in store.index_files_of_any_version(index_dir)]
    try:
        return exclusions.current(
            extra_homes=[
                Path(folder).parent for folders in recorded for folder in folders.values()
            ],
            extra_codex_dirs=[Path(folders["codex"]) for folders in recorded if "codex" in folders],
        )
    except exclusions.ExclusionError as error:
        raise exclusions.ExclusionError(
            f"{error}. Homes with an analysis index in {index_dir} are checked too; to leave one"
            " out, delete its index file"
        ) from error


def leave_out_excluded(
    index_dir: Path,
    path: Path,
    excluded: exclusions.Exclusions | None = None,
    *,
    always_scrub: bool = False,
    notice: Notice | None = None,
    wait: bool = True,
) -> bool:
    if not path.is_file():
        return False
    if not path.stat().st_size:
        if always_scrub:
            raise store.IndexUnavailable(
                f"the analysis index at {path} is empty (0 bytes);"
                f" delete it or run `{forget_command(index_dir)}` again",
                reason="unwritable",
                path=path,
            )
        return False
    if excluded is None:
        try:
            active = exclusions_for(index_dir)
        except exclusions.ExclusionError:
            # what is listed can go even while the forks cannot be told
            leave_out_excluded(index_dir, path, exclusions.current(), notice=notice, wait=wait)
            raise
    else:
        active = excluded
    if not always_scrub:
        try:
            with closing(store.connect(path, read_only=True)) as conn:
                has_rows = bool(active and excluded_transcripts(conn, active))
                if not has_rows and not store.scrub_pending(conn):
                    return False
        except sqlite3.Error as error:
            raise store.unreadable(path, error) from error
        if notice is not None:
            notice(f"removing excluded sessions from the analysis index at {path}…")
    try:
        _run_under_write_lock(
            store.lock_path_for(path),
            notice,
            lambda: drop_excluded(path, active, always_scrub=always_scrub),
            wait=wait,
        )
    except (OSError, sqlite3.Error) as error:
        busy = isinstance(error, BlockingIOError)
        if busy or (not always_scrub and _has_scrub_marker(path)):
            hint = "the next run will finish it"
        else:
            hint = f"run `{forget_command(index_dir)}`{' again' if always_scrub else ''}"
        raise store.IndexUnavailable(
            f"the analysis index at {path} could not finish removing excluded sessions"
            f" ({error}); {hint}",
            reason="unwritable",
            path=path,
        ) from error
    return True


def _leave_out_everywhere(index_dir: Path, folders: store.Folders, notice: Notice) -> Path:
    """Clean the other homes' indexes first, so that no trouble with this run's own stops it."""
    try:
        own = store.index_path_for(index_dir, folders)
        unusable = None
    except store.IndexUnavailable as error:
        own, unusable = error.path, error
    unclear: exclusions.ExclusionError | None = None
    for path in store.index_files(index_dir):
        if path == own:
            continue
        try:
            leave_out_excluded(index_dir, path, notice=notice, wait=False)
        except store.IndexUnavailable as error:
            notice(f"rl analyze: {error}")
        except exclusions.ExclusionError as error:
            unclear = error
    if unusable is not None:
        raise unusable
    leave_out_excluded(index_dir, own, notice=notice)
    if unclear is not None:
        raise unclear
    return own


def prepare_index(  # noqa: PLR0913 -- injection points the suite drives
    index_dir: Path,
    *,
    refresh: bool,
    rebuild: bool,
    roots: Roots,
    now: datetime,
    notice: Notice,
    extractor: Extractor | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> IngestStats:
    folders = roots.folders()
    path = _leave_out_everywhere(index_dir, folders, notice)
    if not refresh:
        return _read_without_refresh(index_dir, notice, folders)
    wait = False
    while True:
        build = _Build(
            index_dir, path, rebuild, roots, now.isoformat(), notice, extractor, progress
        )
        try:
            with ExitStack() as stack:
                acquired = _acquire(stack, path, wait=wait)
                # another home may have taken the first index before this run held its lock
                chosen = store.index_path_for(index_dir, folders)
                if acquired and chosen == path:
                    return build()
        except _Unwritable as error:
            return _read_unwritable(path, error.__cause__ or error, folders)
        if chosen != path:
            path, wait = chosen, False
            continue
        found = _snapshot(path, folders)
        if found is not None and _current(found) and not rebuild:
            return replace(found, stale=True)
        notice(WAITING_NOTICE)
        wait = True
