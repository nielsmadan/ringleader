from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from . import exclusions, registry
from .agents import source_of
from .compressed import moved_form
from .gitinfo import GitIdentity, GitResolver, git_identities, lookup_git_project
from .sources.base import (
    AvailabilitySource,
    CachedMetadataSource,
    CompanionFileSource,
    DiscoveryCacheSource,
    IndexUpdate,
    NormalizedSession,
    PickerHidingSource,
    PickerShowingSource,
    RawRef,
    ScopedDiscoverySource,
    Source,
    SourceUnavailableError,
    SplitStoreSource,
    StoredSource,
    WorkspaceRebindingSource,
    WorkspaceRelocatingSource,
)
from .sources.claude_code import ClaudeCodeSource
from .sources.codex import (
    CodexSource,
    RolloutInventory,
    excluded_threads,
    named_rollouts,
    parse_codex_rollout,
)
from .sources.cursor import CursorSource
from .sources.devin import DevinSource
from .sources.droid import DroidSource
from .sources.opencode import OpenCodeSource
from .sources.pi import PiSource

SOURCE_TYPES = (
    ClaudeCodeSource,
    CodexSource,
    DroidSource,
    OpenCodeSource,
    PiSource,
    CursorSource,
    DevinSource,
)


def _new_sources() -> list[StoredSource]:
    return [source_type() for source_type in SOURCE_TYPES]


def active_sources(
    *,
    unavailable_sources: set[str] | None = None,
    recorded_threads: Iterable[dict[str, Any]] = (),
) -> list[StoredSource]:
    active = []
    candidates = _new_sources()

    def source_key(source: StoredSource) -> tuple[str, Path]:
        return source.name, source.root.resolve()

    known = {source_key(source) for source in candidates}
    for thread in recorded_threads:
        if not thread.get("nativeRoots"):
            continue
        recorded_source = source_for_thread(thread)
        if recorded_source is not None and source_key(recorded_source) not in known:
            candidates.append(recorded_source)
            known.add(source_key(recorded_source))
    for source in candidates:
        root = source.root
        try:
            root.stat()
        except FileNotFoundError:
            continue
        except OSError as error:
            if unavailable_sources is not None:
                unavailable_sources.add(source.name)
            print(f"skipped {source.name} source at {root}: {error}", file=sys.stderr)
            continue
        try:
            present = source.available() if isinstance(source, AvailabilitySource) else True
        except OSError as error:
            if unavailable_sources is not None:
                unavailable_sources.add(source.name)
            print(f"skipped {source.name} source at {root}: {error}", file=sys.stderr)
            continue
        if present:
            active.append(source)
            continue
        if unavailable_sources is not None:
            unavailable_sources.add(source.name)
        print(f"skipped {source.name} source at {root}: unavailable", file=sys.stderr)
    return active


@dataclass
class SourcePool:
    """Keeps the active sources across scans. A source equal to one the last scan used
    is that same instance, so what it memoised about unchanged files survives."""

    held: list[StoredSource] = field(default_factory=list)

    def active(
        self,
        *,
        unavailable_sources: set[str] | None = None,
        recorded_threads: Iterable[dict[str, Any]] = (),
    ) -> list[StoredSource]:
        current = [
            next((held for held in self.held if held == source), source)
            for source in active_sources(
                unavailable_sources=unavailable_sources, recorded_threads=recorded_threads
            )
        ]
        self.held = current
        return current


def source_by_name(name: str) -> Any:
    source_type = next((st for st in SOURCE_TYPES if st.name == name), None)
    return source_type() if source_type else None


def storage_slug(name: str, cwd: str) -> str:
    """The directory `name`'s agent files a session launched in `cwd` under."""
    source = source_by_name(name)
    if not supports(source, "relocates_workspace", WorkspaceRelocatingSource):
        raise ValueError(f"{name} does not file sessions under a workspace directory")
    return cast(WorkspaceRelocatingSource, source).storage_for(cwd).name


def source_for_thread(thread: dict[str, Any]) -> StoredSource | None:
    name = source_of(thread)
    stored = thread.get("nativeRoots")
    if not stored:
        return cast(StoredSource | None, source_by_name(name))
    store = Path(stored["store"])
    if not store.is_absolute():
        raise ValueError("Recorded native store must be absolute")
    factories: dict[str, Callable[[], StoredSource]] = {
        "claude-code": lambda: ClaudeCodeSource(projects_dir=store / "projects"),
        "codex": lambda: CodexSource(sessions_dir=store / "sessions"),
        "pi": lambda: PiSource(sessions_dir=store / "sessions"),
        "droid": lambda: DroidSource(sessions_dir=store / "sessions"),
        "opencode": lambda: OpenCodeSource(db_path=store / "opencode.db"),
        "cursor": lambda: CursorSource(config_dir=store, data_dir=store),
    }
    factory = factories.get(name)
    return factory() if factory else cast(StoredSource | None, source_by_name(name))


def supports(source: Source | None, capability: str, protocol: type) -> bool:
    """Both halves of an opt-in capability: the string says the source means to offer
    it, the protocol says it actually can. They are declared separately, so checking
    only one lets a source with a typo'd capability be dropped in silence."""
    if not source:
        return False
    return capability in source.capabilities and isinstance(source, protocol)


def sources_with(capability: str, protocol: type) -> dict[str, Any]:
    """Every active source offering `capability`, keyed by name."""
    return {s.name: s for s in active_sources() if supports(s, capability, protocol)}


type Operation = Literal[
    "archive",
    "complete",
    "delete",
    "finish",
    "harvest",
    "prune",
    "purge",
    "revalidate",
    "sweep",
    "unarchive",
]

_CONFINED_OPERATIONS: frozenset[Operation] = frozenset({"delete", "prune"})
# these act on what was selected, so a transcript that moved since is a changed session
_EXACT_OPERATIONS: frozenset[Operation] = frozenset({"delete", "prune", "revalidate"})


class TranscriptMovedError(RuntimeError):
    """The recorded transcript is gone and its other form is there: the agent compressed
    or decompressed it in place after the last scan, so the registry is stale."""


def _strictly_under(path: Path, root: Path) -> bool:
    placed = path.parent.resolve() / path.name
    return placed != root and placed.is_relative_to(root)


def _outside_store(source: StoredSource, owned: tuple[Path, ...]) -> Path | None:
    roots = source.store_roots if isinstance(source, SplitStoreSource) else (source.root,)
    stores = [root.resolve() for root in roots]
    return next((p for p in owned if not any(_strictly_under(p, s) for s in stores)), None)


def filesystem_path(
    thread: dict[str, Any], operation: Operation, *, preflight: bool = True
) -> Path:
    source_name = source_of(thread)
    source = source_for_thread(thread)
    file_path = thread.get("file")
    if (
        source is None
        or "filesystem_lifecycle" not in source.capabilities
        or not isinstance(file_path, str)
        or not file_path
    ):
        raise RuntimeError(
            f"cannot {operation} {source_name} session {thread.get('sessionId')}: "
            "the source has no filesystem transcript lifecycle"
        )
    path = Path(file_path)
    mutation = preflight and operation in ("archive", "delete", "prune", "purge", "unarchive")
    checked = (
        excluded_threads(sessions_dir=source.root, fresh=mutation)
        if isinstance(source, CodexSource) and preflight
        else None
    )
    exclusions.check_record(thread, excluded=checked)
    inspect_companions = operation not in ("revalidate", "sweep") and (
        preflight or not isinstance(source, CodexSource)
    )
    companions = companion_paths(source, path) if inspect_companions else ()
    if isinstance(source, CodexSource) and (name := parse_codex_rollout(path)):
        if name.thread_id != thread["sessionId"]:
            raise RuntimeError(f"{path} belongs to a different Codex thread")
        if mutation:
            if named_rollouts(source.root.parent / "archived_sessions", name.thread_id):
                raise RuntimeError("kept Codex rollouts split across its live and archived stores")
            check_rollout_paths(
                (p for p in (path, *companions) if os.path.lexists(p)),
                source.root,
                excluded=checked,
            )
            if companions and operation in ("delete", "prune", "unarchive"):
                source.check_rollout_layout(path, companions)
    check_companions(companions)
    if (
        operation in _CONFINED_OPERATIONS
        and (stray := _outside_store(source, (path, *companions))) is not None
    ):
        raise RuntimeError(
            f"cannot {operation} {source_name} session {thread.get('sessionId')}: "
            f"{stray} is outside the {source_name} session store"
        )
    moved = moved_form(path) if "compresses_in_place" in source.capabilities else None
    if moved is None:
        return path
    if operation in _EXACT_OPERATIONS:
        raise TranscriptMovedError(
            f"cannot {operation} {source_name} session {thread.get('sessionId')}: "
            f"its transcript is now {moved.name}. Run `rl session refresh` and retry"
        )
    return moved


def companion_paths(source_name: str | Source | None, file_path: str | Path) -> tuple[Path, ...]:
    """The companions of the transcript at `file_path`. Empty for a source that
    keeps none, so archive/delete/prune can treat every source the same."""
    src = (
        source_by_name(source_name or "claude-code")
        if isinstance(source_name, str) or source_name is None
        else source_name
    )
    if not supports(src, "companion_files", CompanionFileSource):
        return ()
    return tuple(cast(CompanionFileSource, src).companion_paths(str(file_path)))


def companion_moves(
    source_name: str | Source | None, file_path: str | Path, destination: str | Path
) -> tuple[tuple[Path, Path], ...]:
    """Each existing companion of the transcript at `file_path`, paired with where it goes
    when the transcript moves to `destination`."""
    src = (
        source_by_name(source_name or "claude-code")
        if isinstance(source_name, str) or source_name is None
        else source_name
    )
    if not supports(src, "companion_files", CompanionFileSource):
        return ()
    source = cast(CompanionFileSource, src)
    return tuple(
        (companion, source.companion_destination(companion, str(destination)))
        for companion in source.companion_paths(str(file_path))
        if companion.exists(follow_symlinks=False)
    )


def check_rollout_paths(
    parts: Iterable[Path], root: Path, *, excluded: exclusions.Exclusions | None = None
) -> None:
    for path in parts:
        if excluded is None:
            exclusions.check(path)
        elif excluded.covers(path):
            raise exclusions.SessionExcluded(f"{path.name} belongs to an excluded session")
        if (
            path.is_symlink()
            or not _strictly_under(path, root.resolve())
            or not path.is_file()
            or not os.access(path, os.R_OK)
        ):
            raise RuntimeError(f"kept Codex rollouts: {path} is unreadable or outside {root}")


def codex_archive_parts(thread: dict[str, Any], transcript: Path, root: Path) -> tuple[Path, ...]:
    name = parse_codex_rollout(transcript) if source_of(thread) == "codex" else None
    if name is None:
        return ()
    if name.thread_id != thread["sessionId"]:
        raise RuntimeError(f"{transcript} belongs to a different Codex thread")
    parts = named_rollouts(root, name.thread_id)
    check_rollout_paths(parts, root)
    source = source_for_thread(thread)
    if isinstance(source, CodexSource):
        for part in parts:
            exclusions.check(source.companion_destination(part, thread["file"]))
    if any(p.parent.resolve() != transcript.parent.resolve() for p in parts):
        raise RuntimeError("kept Codex rollouts split across archive directories")
    return tuple(parts)


CODEX_SPLIT = (
    "kept Codex rollouts split across the live store and archive. Run `rl session unarchive`"
)


def codex_archive_is_split(
    thread: dict[str, Any], archived: Path, *, groups: RolloutInventory | None = None
) -> bool:
    source = source_for_thread(thread)
    if not isinstance(source, CodexSource) or parse_codex_rollout(archived) is None:
        return False
    native = thread["sessionId"]
    return any(
        groups(root).get(native) if groups is not None else named_rollouts(root, native)
        for root in (source.root, source.root.parent / "archived_sessions")
    )


def check_companions(paths: Iterable[Path]) -> None:
    for path in paths:
        exclusions.check(path)
        exclusions.check_tree(path)


def remove_companions(paths: Iterable[Path]) -> None:
    for path in paths:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


def unlink_rollouts(paths: Iterable[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


def hide_from_picker(thread: dict[str, Any]) -> IndexUpdate:
    """Clear the agent's own resume-picker entry for a thread, for sources that
    keep an index alongside the transcripts. Raises if the source has such an
    index but cannot be updated — callers must not then move or delete the
    transcript, or the picker is left pointing at a file that is gone."""
    src = source_for_thread(thread)
    if not supports(src, "hides_from_picker", PickerHidingSource):
        return IndexUpdate.NO_INDEX
    return cast(PickerHidingSource, src).hide_from_picker(thread["sessionId"], thread["file"])


def hide_for_good(
    thread: dict[str, Any], last_look: Callable[[dict[str, Any]], str | None]
) -> None:
    """Hide the thread, then ask once more whether its transcript may go. On a refusal it
    is listed again and this raises, so nothing may come between this and the move."""
    hidden = hide_from_picker(thread)
    reason: str | None = "the last check did not finish"
    try:
        reason = last_look(thread)
    finally:
        if reason is not None and hidden is IndexUpdate.UPDATED:
            show_in_picker(thread, thread["file"])
    if reason is not None:
        raise RuntimeError(reason)


def show_in_picker(thread: dict[str, Any], original_path: str) -> IndexUpdate:
    """Restore a picker entry hidden by `hide_from_picker`. `original_path` is where
    the transcript lived when it was hidden — the index still points there — so the
    file must be back at that path before calling this."""
    src = source_for_thread(thread)
    if not supports(src, "shows_in_picker", PickerShowingSource):
        return IndexUpdate.NO_INDEX
    return cast(PickerShowingSource, src).show_in_picker(thread["sessionId"], original_path)


def rebind_workspace(thread: dict[str, Any], file_path: str, new_cwd: str) -> IndexUpdate:
    """Point the agent's own index at a session's new workspace, for sources that
    record it separately from the transcript. `file_path` is where the index believes
    the transcript lives, which after an archive is not where it is now."""
    src = source_for_thread(thread)
    if not supports(src, "rebinds_workspace", WorkspaceRebindingSource):
        return IndexUpdate.NO_INDEX
    return cast(WorkspaceRebindingSource, src).rebind_workspace(
        thread["sessionId"], file_path, new_cwd
    )


def _load_session(
    src: Source, ref: RawRef, threads_by_ref: dict[tuple[str, str], dict[str, Any]]
) -> tuple[NormalizedSession | None, bool]:
    source_ref = ref.identity
    if not source_ref:
        print(f"skipped {ref.source} ref with no identity", file=sys.stderr)
        return None, False
    thread = threads_by_ref.get((ref.source, source_ref))
    if thread is None and ref.file:
        thread = threads_by_ref.get((ref.source, ref.file))
    parser_version = getattr(src, "parser_version", None)
    session = registry.cached_session(thread, ref, parser_version)
    cached = session is not None
    if session is None:
        try:
            session = src.parse(ref)
        except SourceUnavailableError:
            raise
        except OSError as error:
            print(
                f"skipped {ref.file or f'{ref.source}:{source_ref}'}: {error}",
                file=sys.stderr,
            )
            return None, False
        except Exception as error:
            error.add_note(f"while parsing {ref.source} session {ref.file or source_ref}")
            raise
        session.cache_version = parser_version
        session.file_fingerprint = ref.fingerprint
    elif isinstance(src, CachedMetadataSource):
        try:
            src.refresh_cached_metadata(session)
        except Exception as error:
            error.add_note(f"while refreshing {ref.source} session {ref.file or source_ref}")
            raise
    session.source_ref = source_ref
    session.rollout_stamps = ref.rollout_stamps
    session.codex_history_base = ref.codex_history_base
    return session, cached


def _attach_git(session: NormalizedSession, identity: GitIdentity) -> None:
    session.git_checked_at = identity.checked_at
    session.git_resolved = identity.replaces_recorded
    project = identity.project
    if project is None:
        return
    session.git_project_key = project.key
    session.git_project_label = project.label
    session.git_root = project.root
    session.git_remote = project.remote
    session.git_clone_url = project.clone_url


def scoped_refs(
    src: Source,
    cwd: str | None,
    *,
    recursive: bool,
    since: datetime,
    known: frozenset[str],
) -> Iterable[RawRef]:
    """What may hold a session in `cwd` (anywhere, with none) changed after `since`: the
    source's own narrow discovery where it has one, else everything it discovers,
    filtered on mtime. `known` is the registry's in-scope files for this source."""
    if supports(src, "discovers_scoped", ScopedDiscoverySource):
        return cast(ScopedDiscoverySource, src).discover_scoped(
            cwd, recursive=recursive, since=since, known=known
        )
    return (ref for ref in src.discover() if datetime.fromisoformat(ref.mtime) >= since)


def _cached_sessions(src: Source, threads: Iterable[dict[str, Any]]) -> Iterable[NormalizedSession]:
    for thread in threads:
        if source_of(thread) != src.name:
            continue
        ref = RawRef(
            source=src.name,
            file=thread.get("file"),
            mtime=thread.get("mtime") or "",
            size_bytes=thread.get("sizeBytes") or 0,
            fingerprint=thread.get("fileFingerprint"),
            source_ref=thread.get("sourceRef"),
        )
        session = registry.cached_session(thread, ref, getattr(src, "parser_version", None))
        if session is not None:
            yield session


@exclusions.rollout_snapshot()
def scan(  # noqa: PLR0913
    sources: Iterable[Source] | None = None,
    git_resolver: GitResolver | None = None,
    cached_threads: Iterable[dict[str, Any]] | None = None,
    *,
    unavailable_sources: set[str] | None = None,
    refs_of: Callable[[Source], Iterable[RawRef]] | None = None,
    resolve_cached_git: bool = True,
    now: datetime | None = None,
) -> list[NormalizedSession]:
    if sources is None:
        sources = _new_sources()
    if git_resolver is None:
        git_resolver = lookup_git_project
    if now is None:
        now = datetime.now(UTC)
    threads = list(cached_threads or [])
    threads_by_ref: dict[tuple[str, str], dict[str, Any]] = {}
    for thread in threads:
        source_name = source_of(thread)
        for source_ref in (thread.get("sourceRef"), thread.get("file")):
            if source_ref:
                threads_by_ref[(source_name, source_ref)] = thread
    out: list[NormalizedSession] = []
    resolve: list[NormalizedSession] = []
    for src in sources:
        try:
            if supports(src, "seeds_discovery", DiscoveryCacheSource):
                cast(DiscoveryCacheSource, src).seed_discovery(_cached_sessions(src, threads))
            for ref in refs_of(src) if refs_of is not None else src.discover():
                session, cached = _load_session(src, ref, threads_by_ref)
                if session is None:
                    continue
                out.append(session)
                if resolve_cached_git or not cached:
                    resolve.append(session)
        except SourceUnavailableError as error:
            if unavailable_sources is not None:
                unavailable_sources.add(src.name)
            print(f"skipped {src.name} source: {error}", file=sys.stderr)
    cwds = [s.cwd for s in resolve if s.cwd is not None]
    identities = git_identities(cwds, threads, git_resolver, now)
    for session in resolve:
        if session.cwd is not None:
            _attach_git(session, identities[session.cwd])
    return out
