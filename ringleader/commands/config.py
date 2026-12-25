from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Callable
from pathlib import Path

from .. import exclusions, launchers, namefilter, paths, registry
from ..agents import display_agent
from ..camlock_connection import camlock_client, connection_settings, inference_model_id
from ..compaction.engine import EFFORTS
from ..config import (
    DEFAULT_CLEANUP_QUIET,
    DEFAULT_COMPACT_EFFORT,
    DEFAULT_COMPACT_MODEL,
    USAGE_DEFAULTS,
    Config,
    check_order,
    cleanup_switch,
    debug_setting,
    key_preset,
    load_config,
    never_delete,
    quiet_for,
    save_config,
    usage_preference,
)
from ..durations import parse_duration
from ..models import active_model, describe
from ..paths import config_path
from ..usage import homes as usage_homes
from . import default_registry

_VALID_ENGINES = ("claude", "codex", "llm", "camlock")
_SET_ARGC = 2
_MEMORY_PATHS = {
    "memory.codex_sqlite_home": "memory_codex_sqlite_home",
    "memory.claude_trust_file": "memory_claude_trust_file",
}
_ARCHIVE_DURATIONS = {
    "archive.compact_after": "archive_compact_after",
    "archive.delete_after": "archive_delete_after",
}
_COMPACT_KEYS = ("compact.model", "compact.effort")
_SESSION_KEYS = (
    exclusions.SETTING,
    "cleanup.delete",
    "cleanup.quiet_for",
    "cleanup.never_delete",
)
_REPLACED_KEYS = {"archive.retention_days": "archive.compact_after and archive.delete_after"}


def cmd_config(argv: list[str]) -> int:
    if not argv:
        print(f"usage: rl config <{'|'.join(SUBCOMMANDS)}> [args]", file=sys.stderr)
        return 2
    sub, rest = argv[0], argv[1:]
    action = _ACTIONS.get(sub)
    if action is None:
        print(f"rl config: unknown subcommand '{sub}'", file=sys.stderr)
        return 2
    return action(rest)


def _show() -> int:
    cfg = load_config()
    print(f"ai: {cfg.ai}")
    print(f"model: {cfg.model}")
    print(f"ai.command_prefix: {shlex.join(cfg.ai_command_prefix) or 'none'}")
    print(f"enrich.model: {cfg.enrich_model or 'default'}")
    print(f"analyze.model: {cfg.analyze_model or 'default'}")
    print(f"llm.provider: {cfg.llm_provider}")
    print(f"archive.compact_after: {cfg.archive_compact_after}")
    print(f"archive.delete_after: {cfg.archive_delete_after}")
    print(f"compact.model: {cfg.compact_model}")
    print(f"compact.effort: {cfg.compact_effort}")
    _show_connection(cfg)
    print(f"memory.recovery_retention_days: {cfg.memory_recovery_retention_days}")
    for label, field in _MEMORY_PATHS.items():
        print(f"{label}: {getattr(cfg, field) or 'default'}")
    print(f"{exclusions.SETTING}: {cfg.exclude_file or 'none'}")
    print(f"cleanup.delete: {'on' if cfg.cleanup_delete is True else 'off'}")
    print(f"cleanup.quiet_for: {cfg.cleanup_quiet_for}")
    print(f"cleanup.never_delete: {os.pathsep.join(cfg.cleanup_never_delete) or 'none'}")
    print(f"session.filters: {', '.join(cfg.session_filters) or 'none'}")
    configured, problems = launchers.parse(cfg.launchers, _launcher_agents())
    invalid = f" (invalid: {'; '.join(problems)})" if problems else ""
    print(f"launchers: {', '.join(item.name for item in configured) or 'none'}{invalid}")
    print(f"inbox.keys: {cfg.inbox_keys}")
    print(f"debug: on — errors go to {paths.error_log_path()}" if cfg.debug else "debug: off")
    for key in USAGE_DEFAULTS:
        try:
            preference = usage_preference(key, getattr(cfg, key.replace(".", "_")))
        except ValueError:
            preference = "invalid — use rl config set"
        print(f"{key}: {preference}")
    configured_homes, home_problems = usage_homes.parse_config_homes(
        cfg.usage_homes, usage_homes.CONFIG_SOURCES
    )
    home_summary = ", ".join(f"{h.label}:{h.source}={h.path}" for h in configured_homes) or "none"
    home_invalid = f" (invalid: {'; '.join(home_problems)})" if home_problems else ""
    print(f"usage.homes: {home_summary}{home_invalid}")
    for task in ("enrich", "harvest", "analyze"):
        model = active_model(cfg, task)
        print(
            f"{task} model: {describe(model) if model else 'none — no model configured/available'}"
        )
    return 0


def _show_connection(cfg: Config) -> None:
    try:
        settings = connection_settings(cfg)
    except ValueError as error:
        print(f"connection: invalid ({error})")
        return
    if settings is None:
        print("connection: not configured — run rl config connect")
        return
    print(f"connection: {settings.provider.value} via {settings.credential_source.value}")
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    try:
        available = camlock_client().status(settings).key_available
    except camlock.CamlockError as error:
        print(f"key: unavailable ({error.code})")
        return
    print(f"key: {'available' if available else 'missing'}")


def _compact_model(value: str) -> str:
    if value == "default":
        return DEFAULT_COMPACT_MODEL
    if not value or any(c.isspace() for c in value):
        raise ValueError("compact.model must be a model level or id without whitespace")
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    levels = {level.value for level in camlock.ModelLevel}
    if value not in levels and value.lower() in levels:
        raise ValueError(f"compact.model levels are lowercase: use '{value.lower()}'")
    return value


def _compact_effort(value: str) -> str:
    if value == "default":
        return DEFAULT_COMPACT_EFFORT
    if value not in EFFORTS:
        raise ValueError(f"compact.effort must be one of {', '.join(EFFORTS)}")
    return value


def _connect() -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("rl config connect: needs an interactive terminal", file=sys.stderr)
        return 2
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    try:
        selected = camlock.configure_cli(camlock_client())
    except camlock.CamlockError as error:
        print(f"rl config connect: {error.code}: {error}", file=sys.stderr)
        return 1
    if selected is None:
        print("canceled")
        return 0
    cfg = load_config()
    cfg.ai_connection = selected.to_mapping()
    save_config(cfg)
    print(f"connected: {selected.provider.value} via {selected.credential_source.value}")
    return 0


def _retention_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError:
        days = -1
    if days < 0:
        raise ValueError(
            f"invalid value '{value}' (must be a non-negative integer; "
            "0 = expire on completed removal)"
        )
    return days


def _archive_duration(cfg: Config, key: str, value: str) -> None:
    duration = parse_duration(value)
    other_key = next(k for k in _ARCHIVE_DURATIONS if k != key)
    try:
        other = parse_duration(getattr(cfg, _ARCHIVE_DURATIONS[other_key]))
    except ValueError:
        other = None
    if other is not None:
        compact, delete = (duration, other) if key == "archive.compact_after" else (other, duration)
        check_order(compact, delete)
    setattr(cfg, _ARCHIVE_DURATIONS[key], str(duration))


def _memory_path(value: str) -> str | None:
    if value == "default":
        return None
    try:
        path = Path(value).expanduser()
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ValueError("use an absolute path without traversal or 'default'")
    return str(path)


def _set_storage(cfg: Config, key: str, value: str) -> None:
    if key == "compact.model":
        cfg.compact_model = _compact_model(value)
    elif key == "compact.effort":
        cfg.compact_effort = _compact_effort(value)
    elif key in _MEMORY_PATHS:
        setattr(cfg, _MEMORY_PATHS[key], _memory_path(value))
    elif key in _ARCHIVE_DURATIONS:
        _archive_duration(cfg, key, value)
    elif key in _SESSION_KEYS:
        _set_session(cfg, key, value)
    else:
        cfg.memory_recovery_retention_days = _retention_days(value)


def _set_preference(cfg: Config, key: str, value: str) -> None:
    if key == "inbox.keys":
        cfg.inbox_keys = key_preset(value)
        return
    if key == "debug":
        cfg.debug = debug_setting(value)
        return
    parsed: object = USAGE_DEFAULTS[key] if value == "default" else value
    if key == "usage.cache_seconds" and value != "default":
        try:
            parsed = int(value)
        except ValueError:
            raise ValueError("usage.cache_seconds must be an integer from 0 to 3600") from None
    setattr(cfg, key.replace(".", "_"), usage_preference(key, parsed))


def _set_session(cfg: Config, key: str, value: str) -> None:
    if key == exclusions.SETTING:
        path = None if value == "none" else Path(value).expanduser().absolute()
        if path is not None:
            exclusions.read(path)
        cfg.exclude_file = None if path is None else str(path)
    elif key == "cleanup.delete":
        cfg.cleanup_delete = cleanup_switch(value)
    elif key == "cleanup.quiet_for":
        cfg.cleanup_quiet_for = DEFAULT_CLEANUP_QUIET if value == "default" else value
        quiet_for(cfg)
    else:
        folders = [] if value == "none" else value.split(os.pathsep)
        cfg.cleanup_never_delete = [str(Path(folder).expanduser()) for folder in folders]
        never_delete(cfg)


def _pinned(key: str, value: str) -> list[str]:
    if key in _ARCHIVE_DURATIONS:
        return [_ARCHIVE_DURATIONS[key]]
    if key in _COMPACT_KEYS and value != "default":
        return [key.replace(".", "_")]
    return []


def _set(args: list[str]) -> int:
    if len(args) != _SET_ARGC:
        print("usage: rl config set <key> <value>", file=sys.stderr)
        return 2
    key, value = args
    cfg = load_config()
    if key == "ai":
        if value not in _VALID_ENGINES:
            print(
                f"rl config set ai: invalid value '{value}' "
                f"(must be one of {', '.join(_VALID_ENGINES)})",
                file=sys.stderr,
            )
            return 2
        cfg.ai = value
    elif key == "model":
        cfg.model = None if cfg.ai == "camlock" and value == "default" else value
    elif key == "ai.command_prefix":
        try:
            words = shlex.split(value)
        except ValueError as e:
            print(f"rl config set ai.command_prefix: {e}", file=sys.stderr)
            return 2
        cfg.ai_command_prefix = [] if words == ["none"] else words
    elif key == "enrich.model":
        cfg.enrich_model = None if value == "default" else value
    elif key == "analyze.model":
        cfg.analyze_model = None if value == "default" else value
    elif key == "llm.provider":
        cfg.llm_provider = value
    elif key in _REPLACED_KEYS:
        print(f"rl config set: {key} was replaced by {_REPLACED_KEYS[key]}", file=sys.stderr)
        return 2
    elif (
        key in _ARCHIVE_DURATIONS
        or key in _MEMORY_PATHS
        or key in _COMPACT_KEYS
        or key in _SESSION_KEYS
        or key == "memory.recovery_retention_days"
    ):
        try:
            _set_storage(cfg, key, value)
        except ValueError as exc:
            print(f"rl config set {key}: {exc}", file=sys.stderr)
            return 2
    elif key in USAGE_DEFAULTS or key in ("inbox.keys", "debug"):
        try:
            _set_preference(cfg, key, value)
        except ValueError as error:
            print(f"rl config set: {error}", file=sys.stderr)
            return 2
    else:
        print(f"rl config set: unknown key '{key}'", file=sys.stderr)
        return 2
    return _save_settings(cfg, key, value)


def _save_settings(cfg: Config, key: str, value: str) -> int:
    if cfg.ai == "camlock" and key in {"ai", "model", "analyze.model", "enrich.model"}:
        for label, name in (
            ("model", cfg.model),
            ("analyze.model", cfg.analyze_model),
            ("enrich.model", cfg.enrich_model),
        ):
            if name is None or key not in {"ai", label}:
                continue
            try:
                inference_model_id(name, label)
            except ValueError:
                print(
                    f"rl config: set {label} to a Camlock level or an OpenRouter model ID",
                    file=sys.stderr,
                )
                return 2
    save_config(cfg, pinned=_pinned(key, value))
    return 0


def _match_count(pattern: str) -> int | None:
    """How many live sessions the pattern hits right now, or None if unknowable —
    an anchored glob is easy to get subtly wrong, so `add` says what it caught."""
    try:
        reg = registry.load_registry(default_registry())
    except (OSError, ValueError):
        return None
    return sum(1 for t in reg["threads"] if namefilter.thread_match(t, [pattern]))


def _filter(args: list[str]) -> int:
    if not args:
        print("usage: rl config filter <add|remove|list> [pattern]", file=sys.stderr)
        return 2
    sub, rest = args[0], args[1:]
    cfg = load_config()
    if sub == "list":
        for pattern in cfg.session_filters:
            print(pattern)
        if not cfg.session_filters:
            print("no session filters")
        return 0
    if sub not in ("add", "remove"):
        print(f"rl config filter: unknown subcommand '{sub}'", file=sys.stderr)
        return 2
    if len(rest) != 1 or not rest[0]:
        print(f"usage: rl config filter {sub} <pattern>", file=sys.stderr)
        return 2
    pattern = rest[0]
    if sub == "add":
        if pattern in cfg.session_filters:
            print(f"rl config filter add: '{pattern}' is already a filter", file=sys.stderr)
            return 2
        cfg.session_filters.append(pattern)
        save_config(cfg)
        hits = _match_count(pattern)
        suffix = "" if hits is None else f" — matches {hits} session(s)"
        print(f"filtering '{pattern}'{suffix}")
        return 0
    if pattern not in cfg.session_filters:
        print(f"rl config filter remove: '{pattern}' is not a filter", file=sys.stderr)
        return 2
    cfg.session_filters.remove(pattern)
    save_config(cfg)
    print(f"unfiltered '{pattern}'")
    return 0


_LAUNCHER_USAGE = {
    "add": "usage: rl config launcher add <name> <agent> [--] [args...]",
    "remove": "usage: rl config launcher remove <name>",
    "list": "usage: rl config launcher list",
}


def _launcher_line(item: launchers.Launcher) -> str:
    return f"{item.name}: {shlex.join((display_agent(item.agent), *item.args))}"


def _launcher_agents() -> dict[str, frozenset[str]]:
    from ..resume import launcher_agents  # noqa: PLC0415 -- loads every session source

    return launcher_agents()


def _launcher(args: list[str]) -> int:
    if not args:
        print(f"usage: rl config launcher <{'|'.join(_LAUNCHER_USAGE)}> ...", file=sys.stderr)
        return 2
    sub, rest = args[0], args[1:]
    if sub not in _LAUNCHER_USAGE:
        print(f"rl config launcher: unknown subcommand '{sub}'", file=sys.stderr)
        return 2
    cfg = load_config()
    raw = cfg.launchers
    if not isinstance(raw, dict):
        print(
            f'rl config launcher: "launchers" in {config_path()} must be an object; '
            "fix or delete that key",
            file=sys.stderr,
        )
        return 2
    if sub == "list" and not rest:
        for line in _launcher_lines(raw):
            print(line)
        if not raw:
            print("no launchers")
        return 0
    if sub == "remove" and len(rest) == 1:
        return _remove_launcher(cfg, raw, rest[0])
    if sub == "add" and len(rest) >= 2:  # noqa: PLR2004 -- name and agent
        extra = rest[2:]
        given = extra[1:] if extra[:1] == [launchers.END_OF_OPTIONS] else extra
        return _add_launcher(cfg, raw, rest[0], rest[1], tuple(given))
    print(_LAUNCHER_USAGE[sub], file=sys.stderr)
    return 2


def _launcher_lines(raw: dict[str, object]) -> list[str]:
    agents = _launcher_agents()
    lines = []
    for name, entry in raw.items():
        try:
            lines.append(_launcher_line(launchers.entry_launcher(name, entry, agents)))
        except launchers.LauncherError as error:
            lines.append(f"{name}: invalid — {error}")
    return lines


def _remove_launcher(cfg: Config, raw: dict[str, object], name: str) -> int:
    if name not in raw:
        print(f"rl config launcher remove: '{name}' is not a launcher", file=sys.stderr)
        return 2
    cfg.launchers = {key: value for key, value in raw.items() if key != name}
    save_config(cfg)
    print(f"removed launcher '{name}'")
    return 0


def _add_launcher(
    cfg: Config, raw: dict[str, object], name: str, agent: str, args: tuple[str, ...]
) -> int:
    if name in raw:
        print(f"rl config launcher add: '{name}' is already a launcher", file=sys.stderr)
        return 2
    try:
        added = launchers.launcher(name, agent, args, _launcher_agents())
    except launchers.LauncherError as error:
        print(f"rl config launcher add: {error}", file=sys.stderr)
        return 2
    cfg.launchers = {**raw, name: launchers.document(added)}
    save_config(cfg)
    print(f"added launcher {_launcher_line(added)}")
    return 0


_USAGE_HOME_USAGE = {
    "add": "usage: rl config usage-home add <label> <source> <path>",
    "remove": "usage: rl config usage-home remove <label> [<source>]",
    "list": "usage: rl config usage-home list",
}


def _usage_home(args: list[str]) -> int:
    if not args:
        print(
            f"usage: rl config usage-home <{'|'.join(_USAGE_HOME_USAGE)}> ...",
            file=sys.stderr,
        )
        return 2
    sub, rest = args[0], args[1:]
    if sub not in _USAGE_HOME_USAGE:
        print(f"rl config usage-home: unknown subcommand '{sub}'", file=sys.stderr)
        return 2
    cfg = load_config()
    raw = cfg.usage_homes
    if not isinstance(raw, dict):
        print(
            f'rl config usage-home: "usage_homes" in {config_path()} must be an object; '
            "fix or delete that key",
            file=sys.stderr,
        )
        return 2
    if sub == "list" and not rest:
        if not raw:
            print("no usage homes")
            return 0
        configured, problems = usage_homes.parse_config_homes(raw, usage_homes.CONFIG_SOURCES)
        for item in configured:
            print(f"{item.label}  {item.source:<8} {item.path}")
        for problem in problems:
            print(f"invalid: {problem}")
        return 0
    if sub == "add" and len(rest) == 3:  # noqa: PLR2004 -- label, source, path
        return _add_usage_home(cfg, raw, rest[0], rest[1], rest[2])
    if sub == "remove" and len(rest) in (1, 2):
        return _remove_usage_home(cfg, raw, rest[0], rest[1] if len(rest) == 2 else None)  # noqa: PLR2004
    print(_USAGE_HOME_USAGE[sub], file=sys.stderr)
    return 2


def _add_usage_home(
    cfg: Config, raw: dict[str, object], label: str, source: str, path_str: str
) -> int:
    try:
        usage_homes.validate_label(label)
        usage_homes.validate_source(source, usage_homes.CONFIG_SOURCES)
        path = usage_homes.validate_path(path_str)
    except usage_homes.HomeError as exc:
        print(f"rl config usage-home add: {exc}", file=sys.stderr)
        return 2
    existing = raw.get(label)
    if existing is not None and not isinstance(existing, dict):
        print(
            f'rl config usage-home add: "usage_homes.{label}" in {config_path()} must be an object',
            file=sys.stderr,
        )
        return 2
    group = dict(existing) if isinstance(existing, dict) else {}
    if source in group:
        print(
            f"rl config usage-home add: '{label}' already has a '{source}' home",
            file=sys.stderr,
        )
        return 2
    group[source] = str(path)
    cfg.usage_homes = {**raw, label: group}
    save_config(cfg)
    print(f"added usage home {label} ({source}): {path}")
    return 0


def _remove_usage_home(cfg: Config, raw: dict[str, object], label: str, source: str | None) -> int:
    if label not in raw:
        print(f"rl config usage-home remove: '{label}' is not a usage home", file=sys.stderr)
        return 2
    existing = raw[label]
    if source is None:
        cfg.usage_homes = {k: v for k, v in raw.items() if k != label}
        save_config(cfg)
        print(f"removed usage home '{label}'")
        return 0
    if not isinstance(existing, dict) or source not in existing:
        print(
            f"rl config usage-home remove: '{label}' has no '{source}' home",
            file=sys.stderr,
        )
        return 2
    remaining = {k: v for k, v in existing.items() if k != source}
    cfg.usage_homes = (
        {**raw, label: remaining} if remaining else {k: v for k, v in raw.items() if k != label}
    )
    save_config(cfg)
    print(f"removed usage home '{label}' ({source})")
    return 0


# dispatched from, and enumerated by `commands.command_paths()`: one declaration, so a
# subcommand cannot exist without the coverage gate seeing it
_ACTIONS: dict[str, Callable[[list[str]], int]] = {
    "show": lambda rest: _show(),
    "set": _set,
    "filter": _filter,
    "launcher": _launcher,
    "usage-home": _usage_home,
    "connect": lambda rest: _connect(),
}
SUBCOMMANDS: tuple[str, ...] = tuple(_ACTIONS)
