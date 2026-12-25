"""The sessions the user told ringleader never to touch.

Transcripts are matched by path, before anything opens them: an excluded session's own
header cannot say that it is excluded. The file format is shared with slimetrail and
slugline, so one list can serve all three.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from .agents import SESSION_AGENTS, canonical_agent, display_agent, session_lineage, source_of
from .config import ConfigError, _parse
from .paths import config_path, default_registry
from .stateio import loads_strict

VERSION: Final = 1
SETTING: Final = "session.exclude_file"
MAX_BYTES: Final = 16 * 1024 * 1024
_BUCKETS: Final = ("threads", "archived", "deleted")
_FIELDS: Final = frozenset({"version", "sessions", "paths"})
# the format's own agent names; ringleader reads no antigravity sessions
_AGENTS: Final = (*map(display_agent, SESSION_AGENTS), "antigravity")
# no dot, so a file name is not taken for an ID it would never match
_ID: Final = re.compile(r"[A-Za-z0-9_-]+")
_DEVIN_ID: Final = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?")
_UUID: Final = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

type Session = tuple[str, str]


class ExclusionError(ConfigError):
    """The list exists but cannot be trusted. Never read this as "nothing is excluded"."""


class SessionExcluded(OSError, RuntimeError):
    """The session is on the exclusion list, so it is neither read nor changed."""


class _FormatError(ValueError):
    pass


def _session(raw: object) -> Session:
    agent, colon, native = raw.partition(":") if isinstance(raw, str) else ("", "", "")
    if not colon or agent not in _AGENTS:
        raise _FormatError(f"{raw!r} must be <agent>:<full id>, with one of {', '.join(_AGENTS)}")
    if (_DEVIN_ID if agent == "devin" else _ID).fullmatch(native) is None:
        raise _FormatError(f"{raw!r} does not hold a session ID")
    return canonical_agent(agent), native


def _absolute(raw: object) -> Path:
    if not isinstance(raw, str) or "\0" in raw:
        raise _FormatError(f"{raw!r} is not a path")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
        raise _FormatError(f"{raw!r} must be an absolute path without '..'")
    return path


def _key(path: str | Path) -> str:
    return unicodedata.normalize("NFC", str(path)).casefold()


def _forms(path: str | Path) -> frozenset[str]:
    lexical = os.path.abspath(path)
    return frozenset({_key(lexical), _key(os.path.realpath(lexical))})


def _identity(session: Session) -> Session:
    return canonical_agent(session[0]), _key(session[1])


def _row_session(record: Mapping[str, Any]) -> Session:
    return source_of(record), str(record.get("sessionId"))


def _end(lineage: Mapping[str, Any], end: str) -> Session:
    return str(lineage[end]["agent"]), str(lineage[end]["nativeId"])


def _row_paths(record: Mapping[str, Any]) -> tuple[str, ...]:
    embedded = record.get("thread")
    found = (
        *(record.get(field) for field in ("file", "originalPath", "archivePath")),
        embedded.get("file") if isinstance(embedded, dict) else None,
    )
    return tuple(path for path in found if isinstance(path, str) and path)


@dataclass(frozen=True)
class Exclusions:
    sessions: tuple[Session, ...] = ()
    paths: tuple[Path, ...] = ()
    # what the registry adds: sessions made from excluded ones, and where their files are now
    derived: tuple[Session, ...] = ()
    files: tuple[Path, ...] = ()
    _identities: frozenset[Session] = frozenset()
    _ids: frozenset[str] = frozenset()
    _whole: frozenset[str] = frozenset()
    _prefixes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        whole = frozenset(form for path in (*self.paths, *self.files) for form in _forms(path))
        # a transcript named by path takes its other forms, sidecars and copies with it
        stems = [head for form in whole for head, dot, _ in [form.partition(".jsonl")] if dot]
        named = [found for stem in stems for found in _UUID.findall(stem.rpartition("/")[2])]
        prefixes = (*(f"{w}/" for w in whole), *(f"{s}{end}" for s in stems for end in "./"))
        identities = frozenset(map(_identity, (*self.sessions, *self.derived)))
        object.__setattr__(self, "_identities", identities)
        object.__setattr__(self, "_ids", frozenset([*(i for _, i in identities), *named]))
        object.__setattr__(self, "_whole", whole | frozenset(stems))
        object.__setattr__(self, "_prefixes", prefixes)

    def __bool__(self) -> bool:
        return bool(self.sessions or self.paths)

    def covers(self, path: str | Path) -> bool:
        if not self:
            return False
        return any(
            form in self._whole
            or form.startswith(self._prefixes)
            or any(native in form for native in self._ids)
            for form in _forms(path)
        )

    def covers_session(self, source: str, native_id: str) -> bool:
        return _identity((source, native_id)) in self._identities

    def covers_native_id(self, native_id: str) -> bool:
        """For a place that records a session's ID without its agent."""
        return _key(native_id) in self._ids

    def covers_record(self, record: Mapping[str, Any]) -> bool:
        if not self:
            return False
        made = session_lineage(record)
        sessions = (_row_session(record), *([_end(made, "source")] if made else []))
        if any(self.covers_session(*session) for session in sessions):
            return True
        return any(map(self.covers, _row_paths(record)))

    def covers_memory(self, row: Mapping[str, Any]) -> bool:
        """Codex files a memory under its thread's ID, every other agent under a path."""
        agent, ref = source_of(row), str(row.get("sourceRef") or row.get("path") or "")
        return self.covers_session(agent, ref) if agent == "codex" else self.covers(ref)

    def visible(self, paths: Iterable[Path]) -> Iterable[Path]:
        return (path for path in paths if not self.covers(path)) if self else paths

    def hidden(self, paths: Iterable[Path]) -> Iterable[Path]:
        return (path for path in paths if self.covers(path)) if self else ()

    def native_ids(self, source: str) -> tuple[str, ...]:
        return tuple(native for agent, native in (*self.sessions, *self.derived) if agent == source)


def _array(data: dict[str, Any], field: str) -> list[object]:
    value = data[field]
    if not isinstance(value, list):
        raise _FormatError(f'"{field}" must be an array')
    return value


def parse(data: object) -> Exclusions:
    if not isinstance(data, dict):
        raise _FormatError("expected a JSON object")
    if data.keys() != _FIELDS:
        raise _FormatError(f"expected exactly the keys {', '.join(sorted(_FIELDS))}")
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise _FormatError(f'"version" must be {VERSION}')
    return Exclusions(
        tuple(dict.fromkeys(map(_session, _array(data, "sessions")))),
        tuple(dict.fromkeys(map(_absolute, _array(data, "paths")))),
    )


type _Stamp = tuple[int, int, int, int]


def _stamp(st: os.stat_result) -> _Stamp:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


@lru_cache(maxsize=4)
def _load(path: Path, _seen: _Stamp) -> Exclusions:
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError(f"larger than {MAX_BYTES} bytes")
    return parse(loads_strict(raw))


@lru_cache(maxsize=4)
def _setting(path: Path, _seen: _Stamp) -> object:
    return _parse(path).get("exclude_file")


def configured_file() -> Path | None:
    config = config_path()
    try:
        value = _setting(config, _stamp(config.stat()))
    except FileNotFoundError as error:
        if config.is_symlink():
            raise ExclusionError(f"{config} links to a file that is gone") from error
        return None
    except (OSError, ConfigError) as error:
        raise ExclusionError(f"cannot read {config}: {error}") from error
    if value is None:
        return None
    try:
        return _absolute(value)
    except ValueError as error:
        raise ExclusionError(f"{SETTING}: {error}") from error


def read(path: Path) -> Exclusions:
    try:
        return _load(path, _stamp(path.stat()))
    except (OSError, ValueError, RecursionError) as error:
        raise ExclusionError(
            f"cannot use the exclusion list {path}: {error}; nothing was read or changed. "
            f"Fix the file, or run `rl config set {SETTING} none` to exclude nothing"
        ) from error


def _derived(listed: Exclusions, reg: Mapping[str, Any]) -> tuple[Session, ...]:
    """Every session the registry ties to an excluded one: by path, or as a fork of it."""
    rows = [row for bucket in _BUCKETS for row in reg.get(bucket) or []]
    lineages = [
        *(reg.get("conversionLineage") or {}).values(),
        *(made for row in rows if (made := session_lineage(row)) is not None),
    ]
    forks = [(_identity(_end(made, "source")), _end(made, "target")) for made in lineages]
    covered = [_row_session(row) for row in rows if listed.covers_record(row)]
    found = {_identity(session): session for session in (*listed.sessions, *covered)}
    while fresh := {
        _identity(fork): fork
        for origin, fork in forks
        if origin in found and _identity(fork) not in found
    }:
        found |= fresh
    return tuple(sorted(set(found.values()) - set(listed.sessions)))


def _moved(path: Path, row: Mapping[str, Any]) -> Path | None:
    """Where `path`, a file beside the original transcript, went when `row` was archived."""
    old, new = row.get("originalPath"), row.get("archivePath")
    if not (isinstance(old, str) and isinstance(new, str)):
        return None
    before, after = (_key(name).partition(".jsonl")[0] for name in (old, new))
    rest = _key(path).removeprefix(before)
    return Path(after + rest) if rest != _key(path) and rest.startswith(("/", ".")) else None


@lru_cache(maxsize=4)
def _with_registry(path: Path, seen: _Stamp, registry: Path, _registry_seen: _Stamp) -> Exclusions:
    listed = _load(path, seen)
    reg = json.loads(registry.read_bytes())
    known = replace(listed, derived=_derived(listed, reg))
    rows = [row for bucket in _BUCKETS for row in reg.get(bucket) or []]
    # a transcript may be named after another ID than the one its session goes by
    own = [
        Path(name)
        for row in rows
        if known.covers_session(*_row_session(row))
        for name in _row_paths(row)
        if ".jsonl" in name
    ]
    copies = [
        moved
        for row in reg.get("archived") or []
        for place in listed.paths
        if (moved := _moved(place, row)) is not None
    ]
    return replace(known, files=tuple(dict.fromkeys((*own, *copies))))


def current(registry: Path | None = None) -> Exclusions:
    path = configured_file()
    if path is None:
        return Exclusions()
    listed = read(path)
    if not listed:
        return listed
    registry = registry or default_registry()
    try:
        return _with_registry(path, _stamp(path.stat()), registry, _stamp(registry.stat()))
    except FileNotFoundError:
        return read(path)
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        raise ExclusionError(
            f"cannot tell which sessions in {registry} are excluded: {error}; "
            "nothing was read or changed"
        ) from error


def check(path: str | Path) -> None:
    if current().covers(path):
        raise SessionExcluded(f"{Path(path).name} belongs to an excluded session")


def check_session(source: str, native_id: str) -> None:
    if current().covers_session(source, native_id):
        raise SessionExcluded(f"{source}:{native_id} is an excluded session")


def check_record(record: Mapping[str, Any]) -> None:
    if current().covers_record(record):
        raise SessionExcluded(
            f"{source_of(record)}:{record.get('sessionId')} is an excluded session"
        )


def check_tree(root: Path, registry: Path | None = None) -> None:
    """Refuse a directory that holds an excluded session, from names alone."""
    excluded = current(registry)
    if not excluded:
        return
    for parent, folders, files in os.walk(root):
        for name in (*folders, *files):
            if excluded.covers(Path(parent) / name):
                raise SessionExcluded(f"{name} in {root} belongs to an excluded session")


def whole_store_refusal(feature: str, tool: str) -> str | None:
    """Why `feature` cannot run: `tool` reads whole stores and cannot leave a session out."""
    if not current():
        return None
    return (
        f"{feature} is off while the exclusion list has entries: {tool} reads every session "
        "itself and cannot leave the excluded ones out. Emptying the list, or "
        f"`rl config set {SETTING} none`, turns it back on"
    )
