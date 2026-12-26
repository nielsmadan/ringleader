from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ..devin_db import default_devin_db
from ..opencode_db import default_opencode_db
from ..sources.claude_code import default_projects_dir as default_claude_projects_dir
from ..sources.codex import default_codex_dir as default_codex_sessions_dir
from ..sources.droid import default_sessions_dir as default_droid_sessions_dir
from ..sources.pi import default_sessions_dir as default_pi_sessions_dir

DEFAULT_HOME: Final = "default"
USAGE_SOURCES: Final[tuple[str, ...]] = ("claude", "codex", "devin", "droid", "opencode", "pi")
CONFIG_SOURCES: Final[tuple[str, ...]] = (*USAGE_SOURCES, "antigravity")
HOME_LABEL: Final = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class HomeError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class UsageHome:
    label: str
    source: str
    path: Path


@dataclass(frozen=True, slots=True)
class HomeEntry:
    label: str
    source: str
    path: Path | None


def validate_label(label: str) -> str:
    if label == DEFAULT_HOME:
        raise HomeError(f"home label {DEFAULT_HOME!r} is reserved for the default home")
    if HOME_LABEL.fullmatch(label) is None:
        raise HomeError(f"invalid home label {label!r}; use lowercase letters, digits, '-' or '_'")
    return label


def validate_source(source: str, valid_sources: Collection[str]) -> str:
    if source not in valid_sources:
        allowed = ", ".join(sorted(valid_sources))
        raise HomeError(f"unknown source {source!r}; expected one of {allowed}")
    return source


def validate_path(raw: str) -> Path:
    if not raw or "\x00" in raw or any(not c.isprintable() for c in raw):
        raise HomeError("home path must be a non-empty printable absolute path")
    try:
        path = Path(raw).expanduser()
    except (RuntimeError, ValueError) as exc:
        raise HomeError(str(exc)) from exc
    if not path.is_absolute() or ".." in path.parts:
        raise HomeError(f"home path {raw!r} must be an absolute path without '..'")
    return path


def parse_config_homes(
    raw: object, valid_sources: Collection[str] = USAGE_SOURCES
) -> tuple[tuple[UsageHome, ...], tuple[str, ...]]:
    if raw == {}:
        return (), ()
    if not isinstance(raw, dict):
        return (), ('"usage_homes" must be an object',)
    found: list[UsageHome] = []
    problems: list[str] = []
    for label, mapping in sorted(raw.items(), key=lambda kv: str(kv[0])):
        if not isinstance(label, str):
            problems.append(f"home label {label!r} must be a string")
            continue
        try:
            validate_label(label)
        except HomeError as exc:
            problems.append(str(exc))
            continue
        if not isinstance(mapping, dict) or not mapping:
            problems.append(
                f"usage_homes.{label} must be a non-empty object mapping source to path"
            )
            continue
        for source, path_value in sorted(mapping.items(), key=lambda kv: str(kv[0])):
            if not isinstance(source, str) or not isinstance(path_value, str):
                problems.append(f"usage_homes.{label}.{source} must map a source name to a path")
                continue
            try:
                validate_source(source, valid_sources)
                path = validate_path(path_value)
            except HomeError as exc:
                problems.append(f"usage_homes.{label}.{source}: {exc}")
                continue
            found.append(UsageHome(label, source, path))
    return tuple(found), tuple(problems)


def parse_home_arg(raw: str, valid_sources: Collection[str]) -> UsageHome | str:
    if "=" not in raw:
        name = raw.strip()
        if not name:
            raise HomeError("home name cannot be empty")
        if name != DEFAULT_HOME:
            validate_label(name)
        return name
    head, path_str = raw.split("=", 1)
    if ":" in head:
        source, label = head.split(":", 1)
        validate_source(source, valid_sources)
        path = validate_path(path_str)
        validate_label(label)
    else:
        source = head
        validate_source(source, valid_sources)
        path = validate_path(path_str)
        label = path.name.lower()
        validate_label(label)
    return UsageHome(label, source, path)


def reader_kwargs(
    source: str, home: Path, *, exists: Callable[[Path], bool] = Path.exists
) -> dict[str, Path]:
    if source == "claude":
        return {"projects_dir": home / "projects"}
    if source in ("codex", "pi"):
        return {"sessions_dir": home / "sessions"}
    if source == "droid":
        nested = home / ".factory" / "sessions"
        return {"sessions_dir": nested if exists(home / ".factory") else home / "sessions"}
    if source == "devin":
        nested = home / "devin" / "cli" / "sessions.db"
        return {"db_path": nested if exists(nested) else home / "sessions.db"}
    if source == "opencode":
        nested = home / "opencode" / "opencode.db"
        return {"db_path": nested if exists(nested) else home / "opencode.db"}
    raise HomeError(f"unsupported source {source!r}")


def canonical_path(path: Path) -> Path:
    try:
        expanded = path.expanduser()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(path))
    try:
        return expanded.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(expanded))


def store_path(
    source: str, home: Path | None, *, exists: Callable[[Path], bool] = Path.exists
) -> Path:
    if home is not None:
        return next(iter(reader_kwargs(source, home, exists=exists).values()))
    if source == "claude":
        return default_claude_projects_dir()
    if source == "codex":
        return default_codex_sessions_dir()
    if source == "pi":
        return default_pi_sessions_dir()
    if source == "droid":
        return default_droid_sessions_dir()
    if source == "devin":
        return default_devin_db()
    if source == "opencode":
        return default_opencode_db()
    raise HomeError(f"unsupported source {source!r}")


def _entry_priority(entry: HomeEntry) -> tuple[int, str]:
    return (1 if entry.label == DEFAULT_HOME else 0, entry.label)


def resolve_homes(
    sources: Sequence[str],
    configured: Sequence[UsageHome],
    cli_args: Sequence[str] = (),
    *,
    valid_sources: Collection[str],
    require_filter_match: bool = False,
    store_key: Callable[[str, Path | None], Path] | None = store_path,
) -> tuple[tuple[HomeEntry, ...], tuple[str, ...]]:
    extras: dict[tuple[str, str], UsageHome] = {
        (h.label, h.source): h for h in configured if h.source in valid_sources
    }
    filters: list[str] = []
    for raw in cli_args:
        parsed = parse_home_arg(raw, valid_sources)
        if isinstance(parsed, UsageHome):
            extras[(parsed.label, parsed.source)] = parsed
        elif parsed not in filters:
            filters.append(parsed)
    known_labels = sorted({*(label for label, _source in extras), *(h.label for h in configured)})
    allowed_labels = {DEFAULT_HOME, *known_labels}
    for name in filters:
        if name not in allowed_labels:
            available = ", ".join([DEFAULT_HOME, *known_labels])
            raise HomeError(f"unknown usage home {name!r}; known homes: {available}")
    ordered_labels = filters or [DEFAULT_HOME, *known_labels]
    candidates: list[HomeEntry] = []
    for label in ordered_labels:
        matched = False
        for source in sources:
            if label == DEFAULT_HOME:
                candidates.append(HomeEntry(DEFAULT_HOME, source, None))
                matched = True
            elif (item := extras.get((label, source))) is not None:
                candidates.append(HomeEntry(label, source, item.path))
                matched = True
        if not matched and require_filter_match and label in filters:
            wanted = ", ".join(sources)
            raise HomeError(f"usage home {label!r} has no configured source matching {wanted}")
    if store_key is not None:
        keyed = [
            (entry, (entry.source, canonical_path(store_key(entry.source, entry.path))))
            for entry in candidates
        ]
        winners: dict[tuple[str, Path], str] = {}
        for entry, key in sorted(keyed, key=lambda pair: _entry_priority(pair[0])):
            winners.setdefault(key, entry.label)
        entries = tuple(entry for entry, key in keyed if winners[key] == entry.label)
    else:
        entries = tuple(candidates)
    active_labels = tuple(dict.fromkeys(entry.label for entry in entries))
    return entries, active_labels
