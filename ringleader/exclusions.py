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

from .agents import SESSION_AGENTS, canonical_agent, display_agent, source_of
from .config import ConfigError, _parse
from .paths import config_path, default_registry

VERSION: Final = 1
SETTING: Final = "session.exclude_file"
MAX_BYTES: Final = 16 * 1024 * 1024
_FIELDS: Final = frozenset({"version", "sessions", "paths"})
# the format's own agent names; ringleader reads no antigravity sessions
_AGENTS: Final = (*map(display_agent, SESSION_AGENTS), "antigravity")
_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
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
    if _ID.fullmatch(native) is None:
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


@dataclass(frozen=True)
class Exclusions:
    sessions: tuple[Session, ...] = ()
    paths: tuple[Path, ...] = ()
    # an archived copy no longer lies under the excluded folder its session came from
    archived: frozenset[str] = frozenset()
    _ids: frozenset[str] = frozenset()
    _whole: frozenset[str] = frozenset()
    _prefixes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        whole = frozenset(form for path in self.paths for form in _forms(path))
        # a transcript named by path takes its other forms, sidecars and copies with it
        stems = [head for form in whole for head, dot, _ in [form.partition(".jsonl")] if dot]
        named = [found for stem in stems for found in _UUID.findall(stem.rpartition("/")[2])]
        prefixes = (*(f"{w}/" for w in whole), *(f"{s}{end}" for s in stems for end in "./"))
        object.__setattr__(
            self,
            "_ids",
            frozenset([*(_key(i) for _, i in self.sessions), *map(_key, self.archived), *named]),
        )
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
        return (canonical_agent(source), native_id) in self.sessions

    def covers_record(self, record: Mapping[str, Any]) -> bool:
        if not self:
            return False
        if self.covers_session(source_of(record), str(record.get("sessionId"))):
            return True
        embedded = record.get("thread")
        paths = (
            *(record.get(field) for field in ("file", "originalPath", "archivePath")),
            embedded.get("file") if isinstance(embedded, dict) else None,
        )
        return any(self.covers(path) for path in paths if isinstance(path, str) and path)

    def visible(self, paths: Iterable[Path]) -> Iterable[Path]:
        return (path for path in paths if not self.covers(path)) if self else paths

    def hidden(self, paths: Iterable[Path]) -> Iterable[Path]:
        return (path for path in paths if self.covers(path)) if self else ()

    def native_ids(self, source: str) -> tuple[str, ...]:
        return tuple(native for agent, native in self.sessions if agent == source)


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
    return parse(json.loads(raw))


@lru_cache(maxsize=4)
def _setting(path: Path, _seen: _Stamp) -> object:
    return _parse(path).get("exclude_file")


def configured_file() -> Path | None:
    config = config_path()
    try:
        value = _setting(config, _stamp(config.stat()))
    except FileNotFoundError:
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


@lru_cache(maxsize=4)
def _with_archived(path: Path, seen: _Stamp, registry: Path, _registry_seen: _Stamp) -> Exclusions:
    listed = _load(path, seen)
    rows = json.loads(registry.read_bytes()).get("archived") or []
    covered = (str(row["sessionId"]) for row in rows if listed.covers_record(row))
    return replace(listed, archived=frozenset(covered))


def current() -> Exclusions:
    path = configured_file()
    if path is None:
        return Exclusions()
    listed = read(path)
    if not listed.paths:
        return listed
    registry = default_registry()
    try:
        return _with_archived(path, _stamp(path.stat()), registry, _stamp(registry.stat()))
    except FileNotFoundError:
        return read(path)
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        raise ExclusionError(
            f"cannot tell which archived sessions are excluded from {registry}: {error}; "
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


def check_tree(root: Path) -> None:
    """Refuse a directory that holds an excluded session, from names alone."""
    excluded = current()
    if not excluded:
        return
    for parent, folders, files in os.walk(root):
        for name in (*folders, *files):
            check(Path(parent) / name)


def whole_store_refusal(feature: str, tool: str) -> str | None:
    """Why `feature` cannot run: `tool` reads whole stores and cannot leave a session out."""
    if not current():
        return None
    return (
        f"{feature} is off while the exclusion list has entries: {tool} reads every session "
        "itself and cannot leave the excluded ones out. Emptying the list, or "
        f"`rl config set {SETTING} none`, turns it back on"
    )
