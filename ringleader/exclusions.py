"""The sessions the user told ringleader never to touch.

Transcripts are matched by path, before anything opens them: an excluded session's own
header cannot say that it is excluded. The file format is shared with slimetrail and
slugline, so one list can serve all three.
"""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from .agents import SESSION_AGENTS, canonical_agent, display_agent, session_lineage, source_of
from .config import ConfigError, _parse
from .paths import checkpoint_registry, claude_config_dir, config_path, default_registry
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
_UUID_DISPLAY_AGENTS: Final = tuple(display_agent(a) for a in sorted(_UUID_AGENTS))
# no dot, so a file name is not taken for an ID it would never match
_ID: Final = re.compile(r"[A-Za-z0-9_-]+")
_DEVIN_ID: Final = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?")
_UUID: Final = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_UUID_CI: Final = re.compile(_UUID.pattern, re.IGNORECASE)
_JSONL_EXT: Final = re.compile(r"\.jsonl", re.IGNORECASE)
_SHORT_ID_LEN: Final = 4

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


def _jsonl_stem(raw: str) -> str | None:
    path = Path(raw)
    name = path.name
    match = _JSONL_EXT.search(name)
    if match is None or match.start() <= 0:
        return None
    return str(path.with_name(name[: match.start()]))


def _forms(path: str | Path) -> frozenset[str]:
    lexical = os.path.abspath(path)
    forms = {_key(lexical), _key(os.path.realpath(lexical))}
    if lexical != os.fspath(path):
        forms.add(_key(os.path.realpath(path)))
    return frozenset(forms)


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


_CHECKPOINT_AGENTS: Final = frozenset({"claude", "codex", "pi"})


def _end(lineage: Mapping[str, Any], end: str) -> Session:
    if not isinstance(lineage, Mapping):
        raise TypeError("lineage entry must be an object")
    side = lineage[end]
    if not isinstance(side, Mapping):
        raise TypeError(f"lineage {end} must be an object")
    agent, native_id = side["agent"], side["nativeId"]
    if not isinstance(agent, str) or not agent or not isinstance(native_id, str) or not native_id:
        raise TypeError(f"lineage {end} must hold non-empty string agent and nativeId")
    return agent, native_id


def _lineage_parent_paths(lineage: Mapping[str, Any]) -> tuple[str, ...]:
    raw = lineage.get("sourceParentPaths")
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(path, str) for path in raw):
        raise TypeError("sourceParentPaths must be a list of strings")
    if any("\0" in path for path in raw):
        raise ValueError("sourceParentPaths must not contain NUL bytes")
    return tuple(path for path in raw if path)


def _lineage_parent_sessions(lineage: Mapping[str, Any]) -> tuple[Session, ...]:
    found: list[Session] = []
    raw = lineage.get("sourceParents")
    if raw is not None:
        if not isinstance(raw, list):
            raise TypeError("sourceParents must be a list")
        for item in raw:
            if not isinstance(item, Mapping):
                raise TypeError("sourceParents entry must be an object")
            agent, native_id = item["agent"], item["nativeId"]
            if (
                not isinstance(agent, str)
                or not agent
                or not isinstance(native_id, str)
                or not native_id
            ):
                raise TypeError("sourceParents entry must hold non-empty string agent and nativeId")
            found.append((agent, native_id))
    parent_paths = _lineage_parent_paths(lineage)
    if parent_paths:
        agent, _ = _end(lineage, "source")
        found.extend((agent, pid) for pid in ids_in_names(parent_paths))
    return tuple(found)


def _row_paths(record: Mapping[str, Any]) -> tuple[str, ...]:
    embedded = record.get("thread")
    found = (
        *(record.get(field) for field in ("file", "originalPath", "archivePath")),
        embedded.get("file") if isinstance(embedded, dict) else None,
    )
    rollouts = record.get("rolloutStamps")
    if rollouts is None and isinstance(embedded, Mapping):
        rollouts = embedded.get("rolloutStamps")
    if isinstance(rollouts, Mapping):
        found = (*found, *rollouts)
    originals = record.get("originalRolloutPaths")
    if isinstance(originals, list):
        found = (*found, *originals)
    return tuple(dict.fromkeys(path for path in found if isinstance(path, str) and path))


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
    _codex_stores: tuple[Path, ...] = ()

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
        sessions = (
            _row_session(record),
            *((_end(made, "source"), *_lineage_parent_sessions(made)) if made else ()),
        )
        if any(self.covers_session(*session) for session in sessions):
            return True
        paths = (*_row_paths(record), *(_lineage_parent_paths(made) if made else ()))
        return any(map(self.covers, paths))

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

    def redact(self, text: str, replacement: str = "<excluded>") -> str:
        """Replace any excluded path, session ref, or session ID appearing in `text`."""
        if not self or not text:
            return text
        path_re, id_re = _redaction_patterns(self)
        result = unicodedata.normalize("NFC", text)
        if path_re is not None:
            result = path_re.sub(lambda _: replacement, result)
        if id_re is not None:
            result = id_re.sub(lambda _: replacement, result)
        return result


@lru_cache(maxsize=8)
def _redaction_patterns(
    excluded: Exclusions,
) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
    path_tokens: set[str] = set()
    for raw_path in (*excluded.paths, *excluded.files):
        lexical = os.path.abspath(raw_path)
        for candidate in (
            str(raw_path),
            lexical,
            os.path.realpath(lexical),
            os.path.realpath(raw_path),
        ):
            cleaned = unicodedata.normalize("NFC", candidate).rstrip("/")
            if not cleaned:
                continue
            path_tokens.add(cleaned)
            if (stem := _jsonl_stem(cleaned)) is not None and stem != "/":
                path_tokens.add(stem)
    path_re = (
        re.compile(
            "|".join(
                f"{re.escape(p)}(?:/[^\\s:,;\"')}}\\]]*(?:\\s+[^\\s:,;\"')}}\\]]*/[^\\s:,;\"')}}\\]]*)*)?"
                for p in sorted(path_tokens, key=len, reverse=True)
            ),
            re.IGNORECASE,
        )
        if path_tokens
        else None
    )

    all_sessions = (*excluded.sessions, *excluded.derived)
    refs = {
        unicodedata.normalize("NFC", f"{name}:{native}")
        for agent, native in all_sessions
        for name in (display_agent(agent), canonical_agent(agent), agent)
    }
    all_ids = {
        unicodedata.normalize("NFC", native)
        for native in (*(n for _, n in all_sessions), *excluded._transcripts)
    }
    long_ids = {native for native in all_ids if len(native) >= _SHORT_ID_LEN}
    short_ids = all_ids - long_ids
    patterns = [
        *(re.escape(token) for token in sorted(refs | long_ids, key=len, reverse=True)),
        *(
            rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])"
            for token in sorted(short_ids, key=len, reverse=True)
        ),
    ]
    id_re = re.compile("|".join(patterns), re.IGNORECASE) if patterns else None
    return path_re, id_re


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


def _list_error(path: Path, error: Exception) -> ExclusionError:
    return ExclusionError(
        f"cannot use the exclusion list {path}: {error}; nothing was read or changed. "
        f"Fix the file, or run `rl config set {SETTING} none` to exclude nothing"
    )


def _read_stamped(path: Path) -> tuple[Exclusions, _Stamp]:
    try:
        stamp = _stamp(path.stat())
        return _load(path, stamp), stamp
    except (OSError, ValueError, RecursionError) as error:
        raise _list_error(path, error) from error


def read(path: Path) -> Exclusions:
    return _read_stamped(path)[0]


@dataclass(frozen=True)
class _Registered:
    """What the registries say about sessions, their files and where forks came from."""

    rows: tuple[Mapping[str, Any], ...]
    archived: tuple[Mapping[str, Any], ...]
    lineages: tuple[Mapping[str, Any], ...]


@lru_cache(maxsize=4)
def _usage_home_paths(path: Path, _seen: _Stamp) -> tuple[Path, ...]:
    raw = _parse(path).get("usage_homes")
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ExclusionError(f"{path}: usage_homes must be an object")
    found: list[Path] = []
    for name, mapping in raw.items():
        if not isinstance(mapping, dict):
            raise ExclusionError(f"{path}: usage_homes.{name} must be an object")
        for source, value in mapping.items():
            if source not in _CHECKPOINT_AGENTS:
                continue
            if not isinstance(value, str) or "\0" in value:
                raise ExclusionError(f"{path}: usage_homes.{name}.{source} must be a path")
            try:
                candidate = Path(value).expanduser()
            except (RuntimeError, ValueError) as error:
                raise ExclusionError(
                    f"{path}: cannot resolve usage_homes.{name}.{source}: {error}"
                ) from error
            if not candidate.is_absolute() or ".." in candidate.parts:
                raise ExclusionError(
                    f"{path}: usage_homes.{name}.{source} must be an absolute path without '..'"
                )
            found.append(candidate)
    return tuple(dict.fromkeys(found))


def _known_checkpoint_registries(extra_homes: Iterable[Path]) -> tuple[Path, ...]:
    homes: list[Path] = [
        *extra_homes,
        claude_config_dir(),
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"),
        Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent"),
    ]
    config = config_path()
    try:
        homes.extend(_usage_home_paths(config, _stamp(config.stat())))
    except FileNotFoundError as error:
        if config.is_symlink():
            raise ExclusionError(f"{config} links to a file that is gone") from error
    except ExclusionError:
        raise
    except (OSError, ConfigError, ValueError) as error:
        raise ExclusionError(f"cannot read {config}: {error}") from error
    return tuple(dict.fromkeys(checkpoint_registry(home) for home in homes))


def _registry_error(place: Path, error: Exception, *, checkpoint: bool) -> ExclusionError:
    if checkpoint:
        return ExclusionError(
            f"cannot tell which sessions in {place} are excluded: {error}; "
            f"nothing was read or changed. Fix or remove {place} "
            "(or remove the home with `rl config usage-home remove`), or run "
            f"`rl config set {SETTING} none` to exclude nothing"
        )
    return ExclusionError(
        f"cannot tell which sessions in {place} are excluded: {error}; nothing was read or changed"
    )


def _registered_one(reg: Mapping[str, Any]) -> _Registered:
    if not isinstance(reg, Mapping):
        raise TypeError("registry root must be an object")
    rows_list: list[Mapping[str, Any]] = []
    for name in _BUCKETS:
        bucket = reg.get(name)
        if bucket is None:
            continue
        if not isinstance(bucket, list):
            raise TypeError(f"{name} must be a list")
        for row in bucket:
            if not isinstance(row, Mapping):
                raise TypeError("registry row must be an object")
            rows_list.append(row)
    rows = tuple(rows_list)
    raw_lineages = reg.get("conversionLineage")
    if raw_lineages is None:
        recorded: tuple[Mapping[str, Any], ...] = ()
    elif not isinstance(raw_lineages, Mapping):
        raise TypeError("conversionLineage must be an object")
    else:
        recorded = tuple(raw_lineages.values())
    own = tuple(found for row in rows if (found := session_lineage(row)) is not None)
    lineages = (*recorded, *own)
    for entry in lineages:
        _end(entry, "source")
        _end(entry, "target")
        _lineage_parent_sessions(entry)
    archived = tuple(reg.get("archived") or ())
    return _Registered(rows, archived, lineages)


def _registered(registries: Iterable[tuple[Path, Mapping[str, Any], bool]]) -> _Registered:
    rows: list[Mapping[str, Any]] = []
    archived: list[Mapping[str, Any]] = []
    lineages: list[Mapping[str, Any]] = []
    for place, data, is_checkpoint in registries:
        try:
            part = _registered_one(data)
        except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
            raise _registry_error(place, error, checkpoint=is_checkpoint) from error
        rows.extend(part.rows)
        archived.extend(part.archived)
        lineages.extend(part.lineages)
    return _Registered(tuple(rows), tuple(archived), tuple(lineages))


def _derived(listed: Exclusions, known: _Registered) -> tuple[Session, ...]:
    """Every session the registries tie to an excluded one: by path, or as a fork of it."""
    edges: dict[Session, list[Session]] = {}
    seeds: list[Session] = list(listed.sessions)
    for made in known.lineages:
        src = _end(made, "source")
        dst = _end(made, "target")
        edges.setdefault(_identity(src), []).append(dst)
        for parent in _lineage_parent_sessions(made):
            edges.setdefault(_identity(parent), []).append(src)
        if any(listed.covers(p) for p in _lineage_parent_paths(made)):
            seeds.append(src)
    seeds.extend(_row_session(row) for row in known.rows if listed.covers_record(row))
    found: dict[Session, Session] = {_identity(session): session for session in seeds}
    queue: deque[Session] = deque(found)
    for origin, targets in edges.items():
        if origin not in found and listed.covers_session(*origin):
            for target in targets:
                tid = _identity(target)
                if tid not in found:
                    found[tid] = target
                    queue.append(tid)
    while queue:
        current_id = queue.popleft()
        for target in edges.get(current_id, ()):
            tid = _identity(target)
            if tid not in found:
                found[tid] = target
                queue.append(tid)
    return tuple(sorted(set(found.values()) - set(listed.sessions)))


def _strip_prefix_preserving_case(raw_form: str, before: str) -> str | None:
    raw_nfc = unicodedata.normalize("NFC", raw_form)
    before_nfc = unicodedata.normalize("NFC", before)
    if raw_nfc.startswith(before_nfc):
        return raw_nfc[len(before_nfc) :]
    raw_folded, before_folded = raw_nfc.casefold(), before_nfc.casefold()
    if not raw_folded.startswith(before_folded):
        return None
    if len(raw_nfc) == len(raw_folded) and len(before_nfc) == len(before_folded):
        return raw_nfc[len(before_nfc) :]
    return raw_folded.removeprefix(before_folded)


def _moved(path: Path, row: Mapping[str, Any]) -> Path | None:
    """Where `path`, a file beside the original transcript, went when `row` was archived."""
    old, new = row.get("originalPath"), row.get("archivePath")
    if not (isinstance(old, str) and isinstance(new, str)):
        return None
    after = _jsonl_stem(new) or new
    old_stems = dict.fromkeys(
        _jsonl_stem(candidate) or candidate
        for candidate in (old, os.path.abspath(old), os.path.realpath(old))
    )
    path_forms = dict.fromkeys((str(path), os.path.abspath(path), os.path.realpath(path)))
    for before in old_stems:
        for raw_form in path_forms:
            rest = _strip_prefix_preserving_case(raw_form, before)
            if rest is not None and rest.startswith(("/", ".")):
                return Path(after + rest)
    return None


def _read_registry_json(place: Path, *, checkpoint: bool) -> Mapping[str, Any]:
    try:
        data = loads_strict(place.read_bytes())
    except (OSError, ValueError, RecursionError) as error:
        raise _registry_error(place, error, checkpoint=checkpoint) from error
    if not isinstance(data, Mapping):
        raise _registry_error(
            place, TypeError("registry root must be an object"), checkpoint=checkpoint
        )
    return data


@lru_cache(maxsize=4)
def _with_registries(
    path: Path, seen: _Stamp, registries: tuple[tuple[Path, _Stamp, bool], ...]
) -> Exclusions:
    try:
        listed = _load(path, seen)
    except (OSError, ValueError, RecursionError) as error:
        raise _list_error(path, error) from error
    known = _registered(
        (registry, _read_registry_json(registry, checkpoint=is_checkpoint), is_checkpoint)
        for registry, _, is_checkpoint in registries
    )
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
    codex_stores = {
        Path(roots["store"]) / "sessions"
        for row in known.rows
        if source_of(row) == "codex"
        and isinstance((roots := row.get("nativeRoots")), Mapping)
        and isinstance(roots.get("store"), str)
        and Path(roots["store"]).is_absolute()
    }
    return replace(
        excluded,
        files=tuple(dict.fromkeys((*own, *copies))),
        _codex_stores=tuple(sorted(codex_stores)),
    )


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


def has_consulted_registries() -> bool:
    return bool(_consulted)


def _registry_stamp(place: Path) -> tuple[Path, _Stamp] | None:
    try:
        st = place.stat()
        resolved = place.resolve()
    except FileNotFoundError:
        if place.is_symlink():
            raise
        if place.parent.is_symlink():
            place.parent.stat()
        return None
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"{place} is not a regular file")
    return resolved, _stamp(st)


def _directory_stamp(path: Path) -> _Stamp | None:
    try:
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise ExclusionError(f"cannot check Codex rollout exclusions: {error}") from error


@dataclass(frozen=True)
class _RolloutExclusions:
    excluded: Exclusions
    directories: dict[Path, _Stamp | None]

    @classmethod
    def scan(
        cls, excluded: Exclusions, stores: tuple[Path, ...], archive: Path
    ) -> _RolloutExclusions:
        from .sources.codex import include_excluded_rollouts  # noqa: PLC0415

        directories: dict[Path, _Stamp | None] = {}

        def watch(folder: Path) -> None:
            if folder not in directories:
                directories[folder] = _directory_stamp(folder)

        return cls(include_excluded_rollouts(excluded, stores, archive, watch=watch), directories)

    def unchanged(self) -> bool:
        return all(_directory_stamp(path) == stamp for path, stamp in self.directories.items())


type _RolloutSnapshot = dict[tuple[Exclusions, _Stamp, tuple[Path, ...], Path], _RolloutExclusions]


_rollout_snapshot: ContextVar[_RolloutSnapshot | None] = ContextVar(
    "rollout_snapshot", default=None
)


@contextmanager
def rollout_snapshot(*, enabled: bool = True) -> Iterator[None]:
    """Reuse folder-derived Codex IDs during a bounded survey."""
    if enabled and _rollout_snapshot.get() is not None:
        yield
        return
    token = _rollout_snapshot.set({} if enabled else None)
    try:
        yield
    finally:
        _rollout_snapshot.reset(token)


def current(
    registry: str | Path | None = None,
    *,
    codex_dir: Path | None = None,
    extra_homes: Iterable[Path] = (),
    extra_codex_dirs: Iterable[Path] = (),
    fresh_rollouts: bool = False,
) -> Exclusions:
    path = configured_file()
    if path is None:
        return Exclusions()
    listed, list_stamp = _read_stamped(path)
    if not listed:
        return listed
    primary: tuple[tuple[Path, bool], ...] = tuple(
        (place, False)
        for place in (default_registry(), *_consulted, *([Path(registry)] if registry else []))
    )
    known_checkpoints: tuple[tuple[Path, bool], ...] = tuple(
        (place, True) for place in _known_checkpoint_registries(extra_homes)
    )
    found: dict[Path, tuple[_Stamp, bool]] = {}
    for place, is_checkpoint in (*primary, *known_checkpoints):
        try:
            stamped = _registry_stamp(place)
        except (OSError, RuntimeError) as error:
            raise _registry_error(place, error, checkpoint=is_checkpoint) from error
        if stamped is not None:
            resolved, st = stamped
            prev = found.get(resolved)
            found[resolved] = (st, prev[1] and is_checkpoint if prev is not None else is_checkpoint)
    entries = tuple((resolved, st, is_cp) for resolved, (st, is_cp) in found.items())
    excluded = _with_registries(path, list_stamp, entries)
    if not excluded.paths:
        return excluded
    from .paths import archive_root  # noqa: PLC0415
    from .sources.codex import default_codex_dir, include_excluded_rollouts  # noqa: PLC0415

    stores = tuple(dict.fromkeys((default_codex_dir(), *excluded._codex_stores, *extra_codex_dirs)))
    if codex_dir is not None and codex_dir not in stores:
        stores = (*stores, codex_dir)
    archive = archive_root()
    snapshot = _rollout_snapshot.get()
    if snapshot is None:
        return include_excluded_rollouts(excluded, stores, archive)
    key = excluded, list_stamp, stores, archive
    cached = snapshot.get(key)
    if not fresh_rollouts and cached is not None and cached.unchanged():
        return cached.excluded
    for _ in range(2):
        view = _RolloutExclusions.scan(excluded, stores, archive)
        if view.unchanged():
            snapshot[key] = view
            return view.excluded
    return view.excluded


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


def check_record(
    record: Mapping[str, Any],
    registry: str | Path | None = None,
    *,
    excluded: Exclusions | None = None,
) -> None:
    active = current(registry) if excluded is None else excluded
    if active.covers_record(record):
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


def full_list(
    extra_sessions: Iterable[Session] = (),
    *,
    excluded: Exclusions | None = None,
) -> dict[str, object]:
    """The exclusion list expanded with registry forks, moved archives and known files."""
    active = current() if excluded is None else excluded
    sessions = tuple(
        dict.fromkeys(
            f"{display_agent(agent)}:{native}"
            for agent, native in (*active.sessions, *active.derived, *extra_sessions)
        )
    )
    paths = tuple(dict.fromkeys(str(path) for path in (*active.paths, *active.files)))
    return {"version": VERSION, "sessions": list(sessions), "paths": list(paths)}


def _string_sequence(value: object, field: str) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise TypeError(f'"{field}" must be a sequence of strings')
    items = list(value)
    if not all(isinstance(item, str) for item in items):
        raise TypeError(f'"{field}" must contain only strings')
    return items


def expand_for_tool(
    payload: Mapping[str, object],
    *,
    agents: Iterable[str] = _UUID_DISPLAY_AGENTS,
) -> dict[str, object]:
    """Widen `.jsonl` paths in an exclusion payload for external tools that do not derive
    companion folders or UUID session refs from file paths."""
    sessions = _string_sequence(payload["sessions"], "sessions")
    paths = _string_sequence(payload["paths"], "paths")
    agent_names = tuple(dict.fromkeys(display_agent(canonical_agent(a)) for a in agents))
    extra_paths: list[str] = []
    extra_sessions: list[str] = []
    for raw_path in paths:
        stem = _jsonl_stem(raw_path)
        if stem is None or stem == "/":
            continue
        extra_paths.append(stem)
        name = unicodedata.normalize("NFC", Path(stem).name)
        uids = dict.fromkeys(
            uid for match in _UUID_CI.findall(name) for uid in (match, match.casefold())
        )
        extra_sessions.extend(f"{agent}:{uid}" for uid in uids for agent in agent_names)
    return {
        "version": payload["version"],
        "sessions": list(dict.fromkeys((*sessions, *extra_sessions))),
        "paths": list(dict.fromkeys((*paths, *extra_paths))),
    }
