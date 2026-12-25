from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, get_args

from .durations import NEVER, Duration, approximate_days, parse_duration
from .errorlog import debug_flag
from .paths import config_path
from .stateio import atomic_write_text

type KeyPreset = Literal["vim", "circus"]
KEY_PRESETS: Final[tuple[KeyPreset, ...]] = get_args(KeyPreset.__value__)
MAX_USAGE_CACHE_SECONDS = 3600
DEFAULT_COMPACT_AFTER: Final = "4mo"
DEFAULT_DELETE_AFTER: Final = "12mo"
DEFAULT_CLEANUP_QUIET: Final = "1d"
DEFAULT_COMPACT_MODEL: Final = "anthropic/claude-haiku-5.5"
DEFAULT_COMPACT_EFFORT: Final = "low"
DELETE_NOTICE_KEY: Final = "archive_delete_default_notice_shown"
SKIP_PURGE_WARNING: Final = "skipping the archive purge until a preview has shown it"


@dataclass
class Config:
    ai: str | None = None
    model: str | None = None
    ai_command_prefix: list[str] = field(default_factory=list)
    enrich_model: str | None = None
    analyze_model: str | None = None
    llm_provider: str = "anthropic"
    roundup_stale_hours: int = 8
    archive_compact_after: str = DEFAULT_COMPACT_AFTER
    archive_delete_after: str = DEFAULT_DELETE_AFTER
    compact_model: str = DEFAULT_COMPACT_MODEL
    compact_effort: str = DEFAULT_COMPACT_EFFORT
    ai_connection: dict[str, str] | None = None
    memory_recovery_retention_days: int = 30
    memory_codex_sqlite_home: str | None = None
    memory_claude_trust_file: str | None = None
    session_filters: list[str] = field(default_factory=list)
    launchers: object = field(default_factory=dict)
    inbox_keys: str = "vim"
    usage_claude_auth: str = "env"
    usage_codex_auth: str = "disabled"
    usage_antigravity_auth: str = "disabled"
    usage_cache_seconds: int = 60
    usage_homes: object = field(default_factory=dict)
    exclude_file: str | None = None
    cleanup_delete: bool = False
    cleanup_quiet_for: str = DEFAULT_CLEANUP_QUIET
    cleanup_never_delete: list[str] = field(default_factory=list)
    debug: bool = False


USAGE_DEFAULTS: Final[dict[str, str | int]] = {
    "usage.claude_auth": Config.usage_claude_auth,
    "usage.codex_auth": Config.usage_codex_auth,
    "usage.antigravity_auth": Config.usage_antigravity_auth,
    "usage.cache_seconds": Config.usage_cache_seconds,
}


def usage_preference(key: str, value: object) -> str | int:
    if key == "usage.cache_seconds":
        if type(value) is int and 0 <= value <= MAX_USAGE_CACHE_SECONDS:
            return value
        raise ValueError("usage.cache_seconds must be an integer from 0 to 3600")
    choices = {
        "usage.claude_auth": ("env", "agent"),
        "usage.codex_auth": ("disabled", "agent"),
        "usage.antigravity_auth": ("disabled", "agent"),
    }
    if key not in choices:
        raise ValueError("unknown usage preference")
    if isinstance(value, str) and value in choices[key]:
        return value
    raise ValueError(f"{key} must be one of {', '.join(choices[key])}")


def key_preset(value: object) -> KeyPreset:
    preset = next((p for p in KEY_PRESETS if p == value), None)
    if preset is None:
        raise ValueError(f"inbox.keys is {value!r}; it must be one of {', '.join(KEY_PRESETS)}")
    return preset


def cleanup_switch(value: str) -> bool:
    choices = {"on": True, "off": False, "default": Config.cleanup_delete}
    if value not in choices:
        raise ValueError(f"cleanup.delete is {value!r}; it must be on, off or default")
    return choices[value]


def debug_setting(value: str) -> bool:
    choices = {"on": True, "off": False, "default": Config.debug}
    if value not in choices:
        raise ValueError(f"debug is {value!r}; it must be on, off or default")
    return choices[value]


def _legacy_delete_after(data: dict[str, Any]) -> str | None:
    legacy_days = data.get("archive_retention_days", 0)
    if type(legacy_days) is int and legacy_days > 0:
        return str(Duration(legacy_days, "d"))
    return None


def _delete_after(data: dict[str, Any]) -> str:
    if "archive_delete_after" in data:
        return str(data["archive_delete_after"])
    return _legacy_delete_after(data) or DEFAULT_DELETE_AFTER


def _compact_after(data: dict[str, Any], delete_after: str) -> str:
    if "archive_compact_after" in data:
        return str(data["archive_compact_after"])
    try:
        limit = parse_duration(delete_after)
    except ValueError:
        return DEFAULT_COMPACT_AFTER
    default = parse_duration(DEFAULT_COMPACT_AFTER)
    if not limit.never and approximate_days(default) >= approximate_days(limit):
        return str(NEVER)
    return DEFAULT_COMPACT_AFTER


class ConfigError(ValueError):
    pass


_JSON_TYPES: Final[dict[type, str]] = {
    list: "an array",
    str: "a string",
    int: "a number",
    float: "a number",
    bool: "a boolean",
    type(None): "null",
}


def _parse(p: Path) -> dict[str, Any]:
    reset = "fix it, or replace it with {} to go back to the default settings"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{p} is not valid JSON ({e}); {reset}") from e
    if not isinstance(data, dict):
        found = _JSON_TYPES.get(type(data), type(data).__name__)
        raise ConfigError(f"{p} must hold a JSON object, not {found}; {reset}")
    return data


def load_config(path: Path | None = None) -> Config:
    p = Path(path) if path is not None else config_path()
    if not p.exists():
        return Config()
    data = _parse(p)
    ai = data.get("ai", data.get("backend"))  # back-compat: the key was once "backend"
    if ai == "api":  # back-compat: the "api" engine was renamed to "llm"
        ai = "llm"
    delete_after = _delete_after(data)
    return Config(
        ai=ai,
        model=data.get("model"),
        ai_command_prefix=list(data.get("ai_command_prefix", [])),
        enrich_model=data.get("enrich_model"),
        analyze_model=data.get("analyze_model"),
        llm_provider=data.get("llm_provider", data.get("api_provider", "anthropic")),
        roundup_stale_hours=data.get("roundup_stale_hours", 8),
        archive_compact_after=_compact_after(data, delete_after),
        archive_delete_after=delete_after,
        compact_model=data.get("compact_model", DEFAULT_COMPACT_MODEL),
        compact_effort=data.get("compact_effort", DEFAULT_COMPACT_EFFORT),
        ai_connection=data.get("ai_connection"),
        memory_recovery_retention_days=data.get("memory_recovery_retention_days", 30),
        memory_codex_sqlite_home=data.get("memory_codex_sqlite_home"),
        memory_claude_trust_file=data.get("memory_claude_trust_file"),
        session_filters=list(data.get("session_filters", [])),
        launchers=data.get("launchers", {}),
        inbox_keys=data.get("inbox_keys", "vim"),
        usage_claude_auth=data.get("usage_claude_auth", Config.usage_claude_auth),
        usage_codex_auth=data.get("usage_codex_auth", Config.usage_codex_auth),
        usage_antigravity_auth=data.get("usage_antigravity_auth", Config.usage_antigravity_auth),
        usage_cache_seconds=data.get("usage_cache_seconds", Config.usage_cache_seconds),
        usage_homes=data.get("usage_homes", {}),
        exclude_file=data.get("exclude_file"),
        cleanup_delete=data.get("cleanup_delete", False),
        cleanup_quiet_for=data.get("cleanup_quiet_for", DEFAULT_CLEANUP_QUIET),
        cleanup_never_delete=data.get("cleanup_never_delete", []),
        debug=debug_flag(data),
    )


def _read_object(p: Path) -> dict[str, Any]:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_COMPACT_DEFAULTS = {
    "compact_model": DEFAULT_COMPACT_MODEL,
    "compact_effort": DEFAULT_COMPACT_EFFORT,
}


def _config_document(
    cfg: Config, existing: dict[str, Any], pinned: frozenset[str]
) -> dict[str, Any]:
    delete_after = _delete_after(existing)
    derived = {
        "archive_delete_after": delete_after,
        "archive_compact_after": _compact_after(existing, delete_after),
    }
    sticky = {key for key in derived if key in existing or key in pinned}
    if derived["archive_compact_after"] == str(NEVER):
        sticky.add("archive_compact_after")
    fields = {
        k: v for k, v in asdict(cfg).items() if k not in derived or k in sticky or v != derived[k]
    }
    unpinned_defaults = {
        key
        for key, default in _COMPACT_DEFAULTS.items()
        if key not in pinned and getattr(cfg, key) == default
    }
    return {k: v for k, v in {**existing, **fields}.items() if k not in unpinned_defaults}


def save_config(cfg: Config, path: Path | None = None, *, pinned: Iterable[str] = ()) -> None:
    p = Path(path) if path is not None else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    document = _config_document(cfg, _read_object(p), frozenset(pinned))
    atomic_write_text(p, json.dumps(document, indent=2) + "\n")


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    compact_after: Duration
    delete_after: Duration


def check_order(compact_after: Duration, delete_after: Duration) -> None:
    if (
        not compact_after.never
        and not delete_after.never
        and approximate_days(compact_after) >= approximate_days(delete_after)
    ):
        raise ValueError(
            f"archive.compact_after ({compact_after}) must be shorter than "
            f"archive.delete_after ({delete_after})"
        )


def _duration_setting(key: str, value: object) -> Duration:
    try:
        return parse_duration(value if isinstance(value, str) else f"{value!r}")
    except ValueError as error:
        raise ValueError(f"{key}: {error}") from error


def retention_policy(cfg: Config) -> RetentionPolicy:
    compact_after = _duration_setting("archive.compact_after", cfg.archive_compact_after)
    delete_after = _duration_setting("archive.delete_after", cfg.archive_delete_after)
    check_order(compact_after, delete_after)
    return RetentionPolicy(compact_after, delete_after)


def quiet_for(cfg: Config) -> Duration:
    found = _duration_setting("cleanup.quiet_for", cfg.cleanup_quiet_for)
    if found.never:
        raise ValueError("cleanup.quiet_for must be longer than zero")
    return found


def never_delete(cfg: Config) -> tuple[str, ...]:
    folders: object = cfg.cleanup_never_delete
    if not isinstance(folders, list) or not all(
        isinstance(folder, str) and Path(folder).is_absolute() for folder in folders
    ):
        raise ValueError("cleanup.never_delete must list absolute folders")
    return tuple(folders)


def delete_after_or_never(cfg: Config, report: Callable[[str], None]) -> Duration:
    try:
        return _duration_setting("archive.delete_after", cfg.archive_delete_after)
    except ValueError as error:
        report(f"{error}; skipping the archive purge")
        return NEVER


def delete_default_notice(path: Path | None = None) -> str | None:
    p = Path(path) if path is not None else config_path()
    data = _read_object(p)
    if data.get(DELETE_NOTICE_KEY) or "archive_delete_after" in data:
        return None
    if _legacy_delete_after(data) is not None:
        return None
    return (
        f"note: archived sessions are now purged {DEFAULT_DELETE_AFTER} after archiving "
        "(rl config set archive.delete_after 0 keeps them forever)"
    )


def acknowledge_delete_default_notice(path: Path | None = None) -> None:
    p = Path(path) if path is not None else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps({**_read_object(p), DELETE_NOTICE_KEY: True}, indent=2) + "\n")


@dataclass(frozen=True, slots=True)
class DeleteGate:
    delete_after: Duration
    notice: str | None
    acknowledge: bool

    @property
    def skipped(self) -> bool:
        return self.notice is not None and not self.acknowledge


def delete_gate(delete_after: Duration, notice: str | None, *, deleting: bool) -> DeleteGate:
    if notice is None:
        return DeleteGate(delete_after, None, acknowledge=False)
    if deleting:
        return DeleteGate(NEVER, notice, acknowledge=False)
    return DeleteGate(delete_after, notice, acknowledge=True)


def announce_delete_gate(
    gate: DeleteGate, show: Callable[[str], None], warn: Callable[[str], None]
) -> None:
    if gate.notice is None:
        return
    show(gate.notice)
    if gate.acknowledge:
        acknowledge_delete_default_notice()
    else:
        warn(SKIP_PURGE_WARNING)
