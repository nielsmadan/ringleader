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
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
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
_CANONICAL: Final = frozenset(map(canonical_agent, _AGENTS))
_UUID_AGENTS: Final = _CANONICAL - {"devin", "opencode"}
# no dot, so a file name is not taken for an ID it would never match
_ID: Final = re.compile(r"[A-Za-z0-9_-]+")
_DEVIN_ID: Final = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?")
_UUID: Final = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

type Session = tuple[str, str]


def parse_session_ref(raw: str) -> Session:
    agent, colon, native = raw.partition(":")
    canonical = canonical_agent(agent)
    if not colon or canonical not in _CANONICAL:
        raise ValueError(
            f"{raw!r} must be <agent>:<full id>, with one of {', '.join(_AGENTS)} (or claude-code)"
        )
    if canonical in _UUID_AGENTS:
        if _UUID.fullmatch(native.casefold()) is None:
            raise ValueError(f"{raw!r} must have a full session UUID")
    elif (_DEVIN_ID if canonical == "devin" else _ID).fullmatch(native) is None:
        raise ValueError(f"{raw!r} does not hold a full session ID")
    return canonical, native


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
    return frozenset({_key(lexical), _key(os.path.realpath(lexical)), _key(os.path.realpath(path))})


def _identity(session: Session) -> Session:
    return canonical_agent(session[0]), _key(session[1])


def _named(name: str, source: str | None = None) -> tuple[str | None, str]:
    """The agent, if one is known, and the ID of `<agent>:<id>` or of a bare ID."""
    agent, colon, native = name.partition(":")
    known = colon and canonical_agent(agent) in _CANONICAL
    return _identity((agent, native)) if known else (source and canonical_agent(source), _key(name))


def ids_in_names(paths: Iterable[str | Path]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(i for p in paths for i in _UUID.findall(_key(Path(p).name))))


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
    _transcripts: tuple[str, ...] = ()
    _ids: frozenset[str] = frozenset()
    _whole: frozenset[str] = frozenset()
    _prefixes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        whole = frozenset(form for path in (*self.paths, *self.files) for form in _forms(path))
        # a transcript named by path takes its other forms, sidecars and copies with it
        stems = [head for form in whole for head, dot, _ in [form.partition(".jsonl")] if dot]
        named = ids_in_names(stems)
        prefixes = (*(f"{w}/" for w in whole), *(f"{s}{end}" for s in stems for end in "./"))
        identities = frozenset(map(_identity, (*self.sessions, *self.derived)))
        object.__setattr__(self, "_identities", identities)
        object.__setattr__(self, "_transcripts", named)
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

    def covers_session(self, source: str | None, name: str) -> bool:
        """`name` is a bare ID or `<agent>:<id>`. Without any agent, the ID alone decides."""
        agent, native = _named(name, source)
        if agent is None:
            return native in self._ids
        return (agent, native) in self._identities or native in self._transcripts

    def including(self, source: str, native_ids: Iterable[str]) -> Exclusions:
        found = tuple((source, native) for native in native_ids)
        return replace(self, derived=(*self.derived, *found)) if found else self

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
        """For a query, which must compare them without regard to case."""
        known = (native for agent, native in (*self.sessions, *self.derived) if agent == source)
        return tuple(dict.fromkeys((*known, *self._transcripts)))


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
    value = _parse(path).get("exclude_file")
    pairs = json.loads(path.read_bytes(), object_pairs_hook=list)
    if [key for key, _ in pairs].count("exclude_file") > 1:
        raise ConfigError("exclude_file appears twice")
    return value


def configured_file() -> Path | None:
    config = config_path()
    try:
        value = _setting(config, _stamp(config.stat()))
    except FileNotFoundError as error:
        if config.is_symlink():
            raise ExclusionError(f"{config} links to a file that is gone") from error
        return None
    except (OSError, ConfigError, ValueError) as error:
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


@dataclass(frozen=True)
class _Registered:
    """What the registries say about sessions, their files and where forks came from."""

    rows: tuple[Mapping[str, Any], ...]
    archived: tuple[Mapping[str, Any], ...]
    lineages: tuple[Mapping[str, Any], ...]


def _registered(registries: Iterable[Mapping[str, Any]]) -> _Registered:
    registries = tuple(registries)
    rows = tuple(row for reg in registries for name in _BUCKETS for row in reg.get(name) or [])
    recorded = (
        made for reg in registries for made in (reg.get("conversionLineage") or {}).values()
    )
    own = (made for row in rows if (made := session_lineage(row)) is not None)
    archived = tuple(row for reg in registries for row in reg.get("archived") or [])
    return _Registered(rows, archived, (*recorded, *own))


def _derived(listed: Exclusions, known: _Registered) -> tuple[Session, ...]:
    """Every session the registries tie to an excluded one: by path, or as a fork of it."""
    forks = [(_identity(_end(made, "source")), _end(made, "target")) for made in known.lineages]
    covered = [_row_session(row) for row in known.rows if listed.covers_record(row)]
    found = {_identity(session): session for session in (*listed.sessions, *covered)}
    while fresh := {
        _identity(fork): fork
        for origin, fork in forks
        if (origin in found or listed.covers_session(*origin)) and _identity(fork) not in found
    }:
        found |= fresh
    return tuple(sorted(set(found.values()) - set(listed.sessions)))


def _moved(path: Path, row: Mapping[str, Any]) -> Path | None:
    """Where `path`, a file beside the original transcript, went when `row` was archived."""
    old, new = row.get("originalPath"), row.get("archivePath")
    if not (isinstance(old, str) and isinstance(new, str)):
        return None
    after = _key(new).partition(".jsonl")[0]
    rests = (
        form.removeprefix(before)
        for before in (name.partition(".jsonl")[0] for name in _forms(old))
        for form in _forms(path)
        if form.startswith(before)
    )
    return next((Path(after + rest) for rest in rests if rest.startswith(("/", "."))), None)


@lru_cache(maxsize=4)
def _with_registries(
    path: Path, seen: _Stamp, registries: tuple[tuple[Path, _Stamp], ...]
) -> Exclusions:
    listed = _load(path, seen)
    known = _registered(json.loads(registry.read_bytes()) for registry, _ in registries)
    excluded = replace(listed, derived=_derived(listed, known))
    # a transcript may be named after another ID than the one its session goes by
    own = [
        Path(name)
        for row in known.rows
        if excluded.covers_session(*_row_session(row))
        for name in _row_paths(row)
        if ".jsonl" in name
    ]
    copies = [
        moved
        for row in known.archived
        for place in listed.paths
        if (moved := _moved(place, row)) is not None
    ]
    return replace(excluded, files=tuple(dict.fromkeys((*own, *copies))))


# not a context variable, because the threads a command starts must see it too
_consulted: list[Path] = []


@contextmanager
def consulting(registry: Path | None) -> Iterator[None]:
    """Every check inside also asks `registry`, the one a command was told to use."""
    named = [registry] if registry else []
    _consulted.extend(named)
    try:
        yield
    finally:
        del _consulted[len(_consulted) - len(named) :]


def _registry_stamp(place: Path) -> tuple[Path, _Stamp] | None:
    try:
        return place.resolve(), _stamp(place.stat())
    except FileNotFoundError:
        if place.is_symlink():
            raise
        return None


def current(registry: str | Path | None = None) -> Exclusions:
    path = configured_file()
    if path is None:
        return Exclusions()
    listed = read(path)
    if not listed:
        return listed
    asked = (default_registry(), *_consulted, *([Path(registry)] if registry else []))
    try:
        found = dict(stamped for place in asked if (stamped := _registry_stamp(place)) is not None)
        return _with_registries(path, _stamp(path.stat()), tuple(found.items()))
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        names = " or ".join(str(place) for place in asked)
        raise ExclusionError(
            f"cannot tell which sessions in {names} are excluded: {error}; "
            "nothing was read or changed"
        ) from error


def shown(reg: Mapping[str, Any]) -> dict[str, Any]:
    """`reg` for a command that prints rows: without those of excluded sessions, whose text
    was stored before the exclusion."""
    excluded = current()
    if not excluded:
        return dict(reg)
    rows = {name: reg[name] for name in ("threads", "archived") if name in reg}
    return dict(reg) | {
        name: [row for row in found if not excluded.covers_session(*_row_session(row))]
        for name, found in rows.items()
    }


def check(path: str | Path) -> None:
    if current().covers(path):
        raise SessionExcluded(f"{Path(path).name} belongs to an excluded session")


def check_session(source: str, native_id: str, registry: str | Path | None = None) -> None:
    if current(registry).covers_session(source, native_id):
        raise SessionExcluded(f"{source}:{native_id} is an excluded session")


def check_parent(
    source: str,
    native_id: str,
    *,
    parent_ids: Iterable[str] = (),
    parent_paths: Iterable[str | Path] = (),
    registry: str | Path | None = None,
) -> None:
    excluded = current(registry)
    if not excluded:
        return
    agent = canonical_agent(source)
    for parent_id in parent_ids:
        if excluded.covers_session(agent, parent_id):
            raise SessionExcluded(f"{agent}:{native_id} was forked from an excluded session")
    for parent_path in parent_paths:
        text = str(parent_path)
        if "\0" in text:
            raise SessionExcluded(
                f"{agent}:{native_id} could not be checked against the exclusion list"
            )
        if excluded.covers(text) or any(
            excluded.covers_session(agent, pid) for pid in ids_in_names((text,))
        ):
            raise SessionExcluded(f"{agent}:{native_id} was forked from an excluded session")


def check_record(record: Mapping[str, Any], registry: str | Path | None = None) -> None:
    if current(registry).covers_record(record):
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


def full_list(extra_sessions: Iterable[Session] = ()) -> dict[str, object]:
    """The exclusion list expanded with registry forks, moved archives and known files."""
    excluded = current()
    sessions = tuple(
        dict.fromkeys(
            f"{display_agent(agent)}:{native}"
            for agent, native in (*excluded.sessions, *excluded.derived, *extra_sessions)
        )
    )
    paths = tuple(dict.fromkeys(str(path) for path in (*excluded.paths, *excluded.files)))
    return {"version": VERSION, "sessions": list(sessions), "paths": list(paths)}
