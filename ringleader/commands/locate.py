from __future__ import annotations

import argparse
import glob
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from .. import archive_paths, contract, contract_io, exclusions, paths, registry
from ..agents import source_of
from ..compressed import is_transcript, other_form, prefer_plain, uncompressed_path
from ..sources.claude_code import ClaudeCodeSource
from ..sources.codex import CodexSource, excluded_threads
from ..sources.pi import PiSource
from ..stateio import loads_strict

type LocationSource = Literal["claude-code", "codex", "pi"]
type LocationState = Literal["live", "archived", "deleted", "excluded", "unknown"]
type FilePlace = Literal["live", "archive"]

SOURCES: Final[tuple[LocationSource, ...]] = ("claude-code", "codex", "pi")
_BUCKETS: Final = ("threads", "archived", "deleted")
_CODEX_ROLLOUT_RE: Final = re.compile(
    r"^rollout-(?P<time>\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d)"
    r"-(?P<thread>[0-9A-Za-z-]+)(?:_(?P<rollout>[0-9A-Za-z-]+))?$"
)


@dataclass(frozen=True)
class CodexRollout:
    timestamp: str
    thread_id: str
    rollout_id: str


@dataclass(frozen=True)
class LocatedFile:
    path: Path
    place: FilePlace
    sort_key: str = ""
    thread_id: str | None = None
    rollout_id: str | None = None

    def to_dict(self, *, include_codex_ids: bool) -> dict[str, str]:
        entry: dict[str, str] = {"path": str(self.path), "place": self.place}
        if include_codex_ids:
            assert self.thread_id is not None and self.rollout_id is not None
            entry["threadId"] = self.thread_id
            entry["rolloutId"] = self.rollout_id
        return entry


@dataclass(frozen=True)
class _RecordSet:
    live: tuple[Mapping[str, Any], ...] = ()
    archived: tuple[Mapping[str, Any], ...] = ()
    deleted: tuple[Mapping[str, Any], ...] = ()

    @property
    def all_records(self) -> tuple[Mapping[str, Any], ...]:
        return (*self.live, *self.archived, *self.deleted)

    @property
    def archived_at(self) -> str | None:
        for row in self.archived:
            value = row.get("archivedAt")
            if isinstance(value, str) and value:
                return value
        return None


def parse_codex_rollout(path: Path) -> CodexRollout | None:
    match = _CODEX_ROLLOUT_RE.fullmatch(uncompressed_path(path).stem)
    if match is None:
        return None
    thread_id = match.group("thread")
    rollout_id = match.group("rollout") or thread_id
    return CodexRollout(match.group("time"), thread_id, rollout_id)


def _exact_file(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        return path.name in os.listdir(path.parent)
    except OSError:
        return False


def _abs_path(path: Path) -> Path:
    return Path(os.path.abspath(path))


def _validate_registry(path: Path, data: object) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise TypeError(f"registry {path} root must be an object")
    for bucket in _BUCKETS:
        rows = data.get(bucket)
        if rows is None:
            continue
        if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
            raise TypeError(f"registry {path}: {bucket} must be a list of objects")
        if bucket == "archived":
            for row in rows:
                arch_path = row.get("archivePath")
                if arch_path is not None and not isinstance(arch_path, str):
                    raise TypeError(f"registry {path}: archived.archivePath must be a string")
    return data


def _read_registry(path: Path) -> Mapping[str, Any]:
    if not path.exists() and not path.is_symlink():
        return registry.empty_registry()
    try:
        return _validate_registry(path, loads_strict(path.read_bytes()))
    except TypeError as error:
        raise ValueError(str(error)) from error


def _records_for(reg: Mapping[str, Any], source: str, session_ids: Iterable[str]) -> _RecordSet:
    wanted = set(session_ids)
    if not wanted:
        return _RecordSet()

    def matching(bucket: str) -> tuple[Mapping[str, Any], ...]:
        rows = reg.get(bucket) or ()
        return tuple(
            row for row in rows if source_of(row) == source and row.get("sessionId") in wanted
        )

    return _RecordSet(
        live=matching("threads"),
        archived=matching("archived"),
        deleted=matching("deleted"),
    )


def _existing_archive_forms(location: Path, arch_root: Path) -> list[Path]:
    found: list[Path] = []
    for candidate in (location, other_form(location)):
        if (
            candidate is not None
            and is_transcript(candidate)
            and archive_paths.under(candidate, arch_root)
            and _exact_file(candidate)
        ):
            found.append(_abs_path(candidate))
    return prefer_plain(found)


def _recorded_archive_files(
    archived_records: Iterable[Mapping[str, Any]], arch_root: Path
) -> list[Path]:
    if not arch_root.is_dir():
        return []
    found: list[Path] = []
    for record in archived_records:
        for location in archive_paths.recorded_locations(dict(record), arch_root):
            found.extend(_existing_archive_forms(location, arch_root))
    return prefer_plain(found)


def _locate_claude(
    session_id: str, archived_records: Iterable[Mapping[str, Any]], arch_root: Path
) -> list[LocatedFile]:
    escaped = glob.escape(session_id)
    live_paths = prefer_plain(
        _abs_path(p)
        for p in ClaudeCodeSource().files_named(escaped)
        if p.name == f"{session_id}.jsonl" and _exact_file(p)
    )
    archive_candidates: list[Path] = list(_recorded_archive_files(archived_records, arch_root))
    if arch_root.is_dir():
        archive_candidates.extend(
            _abs_path(p)
            for p in archive_paths.session_transcripts({"sessionId": session_id}, arch_root)
            if uncompressed_path(p).name == f"{session_id}.jsonl" and _exact_file(p)
        )
    archive_files = prefer_plain(archive_candidates)
    return [
        *(LocatedFile(p, "live", str(p)) for p in live_paths),
        *(LocatedFile(p, "archive", str(p)) for p in archive_files),
    ]


def _locate_pi(
    session_id: str, archived_records: Iterable[Mapping[str, Any]], arch_root: Path
) -> list[LocatedFile]:
    escaped = glob.escape(session_id)
    source = PiSource()
    live_candidates = (
        source.files_named(session_id)
        if escaped == session_id
        else source.sessions_dir.glob(f"*/*_{escaped}.jsonl")
    )
    live_paths = prefer_plain(
        _abs_path(p)
        for p in live_candidates
        if p.stem.split("_", 1)[-1] == session_id and _exact_file(p)
    )
    archive_candidates: list[Path] = list(_recorded_archive_files(archived_records, arch_root))
    if arch_root.is_dir():
        archive_candidates.extend(
            _abs_path(p)
            for p in arch_root.glob(f"*/*_{escaped}.jsonl*")
            if is_transcript(p)
            and archive_paths.under(p, arch_root)
            and uncompressed_path(p).stem.split("_", 1)[-1] == session_id
            and _exact_file(p)
        )
    archive_files = prefer_plain(archive_candidates)
    return [
        *(LocatedFile(p, "live", str(p)) for p in live_paths),
        *(LocatedFile(p, "archive", str(p)) for p in archive_files),
    ]


def _codex_glob_matches(root: Path, session_id: str, *, recursive: bool) -> list[Path]:
    if not root.is_dir():
        return []
    prefix = "**/" if recursive else "*/"
    escaped = glob.escape(session_id)
    patterns = (
        f"{prefix}rollout-*-{escaped}.jsonl*",
        f"{prefix}rollout-*-{escaped}_*.jsonl*",
        f"{prefix}rollout-*_{escaped}.jsonl*",
    )
    matched: list[Path] = []
    for pattern in patterns:
        for candidate in root.glob(pattern):
            if not is_transcript(candidate) or not _exact_file(candidate):
                continue
            if not archive_paths.under(candidate, root):
                continue
            parsed = parse_codex_rollout(candidate)
            if parsed is not None and session_id in (parsed.thread_id, parsed.rollout_id):
                matched.append(_abs_path(candidate))
    return prefer_plain(matched)


def _locate_codex(
    session_id: str, archived_records: Iterable[Mapping[str, Any]], arch_root: Path
) -> list[LocatedFile]:
    sessions_dir = CodexSource().sessions_dir
    archived_sessions_dir = sessions_dir.parent / "archived_sessions"
    live_paths = prefer_plain(
        (
            *_codex_glob_matches(sessions_dir, session_id, recursive=True),
            *_codex_glob_matches(archived_sessions_dir, session_id, recursive=True),
        )
    )
    archive_candidates = _codex_glob_matches(arch_root, session_id, recursive=False)
    for recorded in _recorded_archive_files(archived_records, arch_root):
        parsed = parse_codex_rollout(recorded)
        if parsed is None or session_id in (parsed.thread_id, parsed.rollout_id):
            archive_candidates.append(recorded)
    archive_files = prefer_plain(archive_candidates)

    entries: list[LocatedFile] = []
    groups: tuple[tuple[FilePlace, list[Path]], ...] = (
        ("live", live_paths),
        ("archive", archive_files),
    )
    for file_place, group in groups:
        for p in group:
            parsed = parse_codex_rollout(p)
            if parsed is not None:
                entries.append(
                    LocatedFile(
                        path=p,
                        place=file_place,
                        sort_key=parsed.timestamp,
                        thread_id=parsed.thread_id,
                        rollout_id=parsed.rollout_id,
                    )
                )
            else:
                entries.append(
                    LocatedFile(
                        path=p,
                        place=file_place,
                        sort_key="",
                        thread_id=session_id,
                        rollout_id=session_id,
                    )
                )
    entries.sort(key=lambda item: (item.sort_key, 0 if item.place == "live" else 1, str(item.path)))
    return entries


def _document(
    source: LocationSource,
    session_id: str,
    state: LocationState,
    archived_at: str | None,
    files: list[LocatedFile],
) -> dict[str, Any]:
    include_codex = source == "codex"
    return {
        "version": contract.CONTRACT_VERSION,
        "kind": "session_location",
        "session": f"{source}:{session_id}",
        "state": state,
        "archivedAt": archived_at,
        "files": [f.to_dict(include_codex_ids=include_codex) for f in files],
    }


def _classify(files: list[LocatedFile], records: _RecordSet) -> tuple[LocationState, str | None]:
    has_live = any(f.place == "live" for f in files)
    has_archive = any(f.place == "archive" for f in files)
    if has_live:
        return "live", records.archived_at
    if has_archive or records.archived:
        return "archived", records.archived_at
    if records.deleted:
        return "deleted", None
    return "unknown", None


def locate_session(
    source: LocationSource,
    session_id: str,
    *,
    registry_path: Path,
    archive_root_path: Path | None = None,
) -> dict[str, Any]:
    excluded = (
        excluded_threads(registry_path) if source == "codex" else exclusions.current(registry_path)
    )
    reg = _read_registry(registry_path)
    if excluded.covers_session(source, session_id):
        return _document(source, session_id, "excluded", None, [])

    records = _records_for(reg, source, (session_id,))
    if any(excluded.covers_record(row) for row in records.all_records):
        return _document(source, session_id, "excluded", None, [])

    arch_root = paths.archive_root() if archive_root_path is None else archive_root_path
    if source == "claude-code":
        files = _locate_claude(session_id, records.archived, arch_root)
    elif source == "pi":
        files = _locate_pi(session_id, records.archived, arch_root)
    else:
        files = _locate_codex(session_id, records.archived, arch_root)

    if any(excluded.covers(f.path) for f in files):
        return _document(source, session_id, "excluded", None, [])

    if source == "codex" and files:
        discovered_threads = tuple(
            dict.fromkeys(f.thread_id for f in files if f.thread_id is not None)
        )
        discovered_rollouts = tuple(
            dict.fromkeys(f.rollout_id for f in files if f.rollout_id is not None)
        )
        if any(
            excluded.covers_session("codex", candidate)
            for candidate in (*discovered_threads, *discovered_rollouts)
        ):
            return _document(source, session_id, "excluded", None, [])
        all_ids = tuple(dict.fromkeys((session_id, *discovered_threads)))
        records = _records_for(reg, source, all_ids)
        if any(excluded.covers_record(row) for row in records.all_records):
            return _document(source, session_id, "excluded", None, [])

    state, archived_at = _classify(files, records)
    return _document(source, session_id, state, archived_at, files)


def _format_human(doc: Mapping[str, Any]) -> str:
    lines = [
        f"session: {doc['session']}",
        f"state: {doc['state']}",
    ]
    if doc["archivedAt"] is not None:
        lines.append(f"archived: {doc['archivedAt']}")
    files: list[Mapping[str, str]] = doc["files"]
    if files:
        lines.append("files:")
        for entry in files:
            extra = ""
            if "threadId" in entry and "rolloutId" in entry:
                extra = f" (thread={entry['threadId']}, rollout={entry['rolloutId']})"
            lines.append(f"  {entry['place']:7s}  {entry['path']}{extra}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rl session locate",
        description="Locate a session's transcript files without opening any transcript.",
    )
    ap.add_argument("--source", required=True, choices=SOURCES, help="Agent source")
    ap.add_argument("id", help="Session ID (or Codex rollout ID)")
    ap.add_argument("--json", action="store_true", help="Emit a versioned JSON document")
    ap.add_argument("--registry", default=str(paths.default_registry()), help="Registry file path")
    return ap


def _validate_id(ap: argparse.ArgumentParser, session_id: str) -> None:
    if not session_id or "\0" in session_id or "/" in session_id or os.sep in session_id:
        ap.error(f"invalid session ID: {session_id!r}")


def cmd_locate(argv: list[str]) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    _validate_id(ap, args.id)
    source: LocationSource = args.source
    registry_path = Path(args.registry)

    def work() -> dict[str, Any]:
        return locate_session(source, args.id, registry_path=registry_path)

    if args.json:
        return contract_io.run_json(work)

    try:
        doc = work()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(f"rl: {error}", file=sys.stderr)
        return 1
    print(_format_human(doc))
    return 0
