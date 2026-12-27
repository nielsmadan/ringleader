"""Unattended clean-up of the sessions a caller names, and of no others.

Read listed conversations and check Codex rollout headers for fork references.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, cast

from . import (
    archive_paths,
    codex_history,
    decisions,
    errorlog,
    exclusions,
    export,
    gitinfo,
    harvesting,
    overview,
    paths,
    prune,
    publish_git,
    registry,
    resume,
    revalidate,
    scanner,
    search,
    session_env,
    stateio,
)
from .agents import SESSION_AGENTS, canonical_agent, source_of
from .compressed import open_text, prefer_plain, uncompressed_path
from .config import load_config, never_delete, quiet_for
from .durations import Duration, cutoff
from .presence import PresenceClient, PresenceUnavailable
from .progress import never_cancelled
from .revalidate import Identity
from .sources.base import (
    NamedDiscoverySource,
    NormalizedSession,
    StoredSource,
    stat_fingerprint,
)
from .sources.codex import (
    CodexSource,
    RolloutInventory,
    excluded_threads,
    parse_codex_rollout,
)

VERSION: Final = 1
LIST_KIND: Final = "cleanup_sessions"
LIST_BYTES: Final = 16 * 1024 * 1024
DEFAULT_LIMIT: Final = 20
DEFAULT_MAX_CHARS: Final = 40_000
# cursor's hooks do not report every session it has open, so silence proves nothing
PRESENCE_PROVES: Final = frozenset({"claude", "codex", "droid", "pi"})
_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}")
_HEAD_SHARE: Final = 4

type Outcome = Literal["harvested", "nothing", "unfinished", "worthless"]
type Action = Literal["archive", "delete"]
type Step = Literal["judge", "archive", "delete", "would_delete"]
type Skip = Literal[
    "already_archived",
    "already_deleted",
    "ambiguous",
    "changed",
    "excluded",
    "fork_history",
    "kept",
    "multiple_rollouts",
    "not_a_session",
    "not_found",
    "other_home",
    "presence_unknown",
    "recent",
    "running",
    "snoozed",
    "split_archive",
    "too_young_to_delete",
    "unfinished",
    "unreadable",
    "unsupported_agent",
]
OUTCOMES: Final[tuple[Outcome, ...]] = ("harvested", "nothing", "unfinished", "worthless")


class SessionListError(ValueError):
    """The caller's list is missing, empty or malformed. Never read this as "all"."""


class NotDue(RuntimeError):
    pass


@dataclass(frozen=True)
class Listed:
    agent: str
    native_id: str
    home: Path | None = None

    @property
    def identity(self) -> Identity:
        return self.agent, self.native_id

    @property
    def qualified(self) -> str:
        return f"{self.agent}:{self.native_id}"


def _listed(raw: object) -> Listed:
    if not isinstance(raw, dict) or not {"agent", "id"} <= raw.keys() <= {"agent", "id", "home"}:
        raise SessionListError('each session needs "agent" and "id", and may have "home"')
    agent, native, home = raw["agent"], raw["id"], raw.get("home")
    if not isinstance(agent, str) or canonical_agent(agent) not in SESSION_AGENTS:
        raise SessionListError(f"unknown agent {agent!r}")
    if not isinstance(native, str) or _ID.fullmatch(native) is None:
        raise SessionListError(f"{native!r} is not a full session ID")
    if home is not None and (not isinstance(home, str) or not Path(home).is_absolute()):
        raise SessionListError('"home" must be an absolute path')
    return Listed(canonical_agent(agent), native, Path(home) if home else None)


def parse_list(text: str) -> tuple[Listed, ...]:
    try:
        data = stateio.loads_strict(text)
    except (ValueError, RecursionError) as error:
        raise SessionListError(f"not valid JSON: {error}") from error
    if not isinstance(data, dict) or data.keys() != {"version", "kind", "sessions"}:
        raise SessionListError('expected an object with "version", "kind" and "sessions"')
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise SessionListError(f'"version" must be {VERSION}')
    if data["kind"] != LIST_KIND:
        raise SessionListError(f'"kind" must be "{LIST_KIND}"')
    if not isinstance(data["sessions"], list) or not data["sessions"]:
        raise SessionListError("it names no session")
    entries = tuple(dict.fromkeys(map(_listed, data["sessions"])))
    if len({entry.identity for entry in entries}) != len(entries):
        raise SessionListError("it names a session twice with different homes")
    return entries


@dataclass(frozen=True)
class Presence:
    """`live` is None when hooklinesinker gave no complete answer."""

    live: frozenset[Identity] | None
    proven: frozenset[str]

    def reason(self, agent: str, native_id: str) -> Skip | None:
        name = resume.agent_name(agent)
        if self.live is not None and (name, native_id) in self.live:
            return "running"
        if (agent, native_id) in session_env.known_sessions():
            return "running"
        return "presence_unknown" if self.live is None or name not in self.proven else None


def read_presence(agents: Iterable[str]) -> Presence:
    client = PresenceClient()
    try:
        live = client.require_complete_running_session_ids()
    except (PresenceUnavailable, OSError):
        return Presence(None, frozenset())
    names = {resume.agent_name(agent) for agent in agents} & PRESENCE_PROVES
    return Presence(
        live, frozenset(name for name in names if client.hook_state(name) == "installed")
    )


@dataclass(frozen=True)
class Policy:
    delete: bool
    quiet: Duration
    never_delete: tuple[str, ...]


def load_policy() -> Policy:
    cfg = load_config()
    return Policy(cfg.cleanup_delete is True, quiet_for(cfg), never_delete(cfg))


def _protected(thread: Mapping[str, Any], folders: tuple[str, ...]) -> bool:
    if not folders:
        return False
    kept = exclusions.Exclusions(paths=tuple(map(Path, folders)))
    places = (thread.get("project"), thread.get("gitRoot"), thread.get("file"))
    return any(kept.covers(place) for place in places if isinstance(place, str) and place)


def _outcome(thread: Mapping[str, Any]) -> Outcome | None:
    """What was recorded for exactly this content; a later write makes it void."""
    record = thread.get("cleanup")
    if not isinstance(record, dict) or record.get("outcome") not in OUTCOMES:
        return None
    seen = record.get("fingerprint")
    return record["outcome"] if seen and seen == thread.get("fileFingerprint") else None


def _attempts(thread: Mapping[str, Any]) -> int:
    record = thread.get("cleanup")
    value = record.get("attempts") if isinstance(record, dict) else None
    return value if type(value) is int else 0


def _raise_walk_error(error: OSError) -> None:
    raise error


def _companion_files_with_content(
    source_name: str | None, file_path: str | Path, *, companions: Iterable[Path] | None = None
) -> int:
    if companions is None:
        companions = scanner.companion_paths(source_name, file_path)
    count = 0
    for companion in companions:
        if not os.path.lexists(companion):
            continue
        if companion.is_symlink():
            count += 1
        elif companion.is_dir():
            for parent, dirnames, filenames in os.walk(companion, onerror=_raise_walk_error):
                for dirname in dirnames:
                    if (Path(parent) / dirname).is_symlink():
                        count += 1
                for filename in filenames:
                    path = Path(parent) / filename
                    if path.is_symlink() or path.stat().st_size > 0:
                        count += 1
        elif companion.stat().st_size > 0:
            count += 1
    return count


def _companions_clear(
    thread: dict[str, Any],
    *,
    codex_groups: RolloutInventory | None = None,
    companions: tuple[Path, ...] | None = None,
) -> bool:
    try:
        if companions is None and codex_groups is not None and thread.get("source") == "codex":
            companions = _companions(
                scanner.source_for_thread(thread), Path(thread["file"]), codex_groups
            )
        return (
            _companion_files_with_content(
                thread.get("source"), thread["file"], companions=companions
            )
            == 0
        )
    except OSError:
        return False


def _known_message_count(thread: Mapping[str, Any]) -> int | None:
    count = thread.get("messageCount")
    return count if type(count) is int else None


_CLAUDE_EMPTY_TYPES: Final = frozenset(
    {
        "permission-mode",
        "mode",
        "ai-title",
        "custom-title",
        "agent-name",
        "pr-link",
        "cost-state",
        "file-history-snapshot",
        "file-history-delta",
    }
)
_CODEX_EMPTY_TYPES: Final = frozenset({"session_meta", "turn_context"})
_CODEX_EMPTY_EVENT_TYPES: Final = frozenset({"token_count"})
_PI_EMPTY_TYPES: Final = frozenset(
    {"session", "model_change", "thinking_level_change", "session_info"}
)
_TOOL_BLOCK_TYPES: Final = frozenset({"tool_use", "tool_result", "toolCall", "toolResult"})
_THINKING_BLOCK_TYPES: Final = frozenset({"thinking", "redacted_thinking"})
_CODEX_TOOL_PAYLOAD_TYPES: Final = frozenset(
    {
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "web_search_call",
        "local_shell_call",
    }
)


def _type_name(mapping: Mapping[str, Any]) -> str | None:
    value = mapping.get("type")
    return value if isinstance(value, str) else None


def _classify_blocks(content: object) -> tuple[int, int, int]:
    """Return (left_out, tool_items, thinking_items) for a list of content blocks."""
    if isinstance(content, str):
        return 0, 0, 0
    if not isinstance(content, list):
        return 1, 0, 0
    left_out = tools = thinking = 0
    for block in content:
        if not isinstance(block, dict):
            left_out += 1
            continue
        btype = _type_name(block)
        if btype is None:
            left_out += 1
            continue
        if btype == "text":
            if not isinstance(block.get("text"), str):
                left_out += 1
            continue
        if btype in _TOOL_BLOCK_TYPES:
            tools += 1
        elif btype in _THINKING_BLOCK_TYPES:
            thinking += 1
        else:
            left_out += 1
    return left_out, tools, thinking


_QUEUE_OP_EMPTY_KEYS: Final = frozenset({"type", "operation", "timestamp", "sessionId"})
_QUEUE_OP_TEXT_KEYS: Final = _QUEUE_OP_EMPTY_KEYS | {"content", "prompt", "isMeta", "origin"}
_CLAUDE_ATTACHMENT_ROW_KEYS: Final = frozenset(
    {
        "type",
        "attachment",
        "uuid",
        "parentUuid",
        "timestamp",
        "sessionId",
        "cwd",
        "gitBranch",
        "version",
        "isSidechain",
        "userType",
        "slug",
        "entrypoint",
        "isMeta",
        "origin",
    }
)
_CLAUDE_QUEUED_COMMAND_KEYS: Final = frozenset(
    {"type", "prompt", "commandMode", "origin", "isMeta"}
)
_CLAUDE_SUMMARY_KEYS: Final = frozenset(
    {"type", "summary", "leafUuid", "timestamp", "sessionId", "uuid", "parentUuid"}
)
_CODEX_RESPONSE_ITEM_KEYS: Final = frozenset({"type", "payload", "timestamp", "ordinal"})
_CODEX_AGENT_MESSAGE_KEYS: Final = frozenset(
    {"type", "author", "recipient", "content", "id", "phase"}
)
_CODEX_COMPACTED_ROW_KEYS: Final = frozenset({"type", "payload", "timestamp", "ordinal"})
_CODEX_COMPACTED_FLAT_KEYS: Final = frozenset({"type", "message", "timestamp", "ordinal"})
_CODEX_COMPACTED_PAYLOAD_KEYS: Final = frozenset(
    {
        "message",
        "replacement_history",
        "replacement_history_metadata",
        "window_number",
        "first_window_id",
        "previous_window_id",
    }
)
_LAST_PROMPT_EMPTY_KEYS: Final = frozenset({"type", "sessionId", "timestamp"})
_PROGRESS_EMPTY_KEYS: Final = frozenset(
    {"type", "data", "timestamp", "uuid", "parentUuid", "sessionId", "toolUseID", "parentToolUseID"}
)
_PROGRESS_EMPTY_DATA_KEYS: Final = frozenset(
    {
        "type",
        "hookEvent",
        "hookName",
        "toolUseID",
        "parentToolUseID",
        "elapsedTimeSeconds",
        "totalLines",
        "count",
        "status",
    }
)
_PI_MESSAGE_KEYS: Final = frozenset(
    {"role", "content", "timestamp", "api", "provider", "model", "usage", "stopReason"}
)
_PI_COMPACTION_KEYS: Final = frozenset(
    {"type", "id", "parentId", "timestamp", "summary", "tokensBefore", "firstKeptEntryId"}
)
_PI_BRANCH_SUMMARY_KEYS: Final = frozenset(
    {"type", "id", "parentId", "timestamp", "fromId", "summary"}
)
_PI_CUSTOM_MESSAGE_KEYS: Final = frozenset(
    {"type", "id", "parentId", "timestamp", "customType", "content", "display"}
)


_ORIGIN_KEYS: Final = frozenset({"kind", "from", "msg_id", "producer"})
_PI_CUSTOM_TEXT_BLOCK_EXTRAS: Final = frozenset({"textSignature"})


def _is_primitive(value: object) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _is_origin(value: object) -> bool:
    return value is None or (
        isinstance(value, dict)
        and value.keys() <= _ORIGIN_KEYS
        and all(_is_primitive(v) for v in value.values())
    )


def _strict_text_blocks_ok(
    content: object,
    *,
    block_types: frozenset[str],
    extra_keys: frozenset[str] = frozenset(),
) -> bool:
    if isinstance(content, str):
        return True
    if not isinstance(content, list):
        return False
    allowed = frozenset({"type", "text"}) | extra_keys
    for block in content:
        if not isinstance(block, dict) or not (block.keys() <= allowed):
            return False
        if _type_name(block) not in block_types or not isinstance(block.get("text"), str):
            return False
        if any(k in block and not isinstance(block[k], str) for k in extra_keys):
            return False
    return True


def _is_empty_progress(record: dict[str, Any]) -> bool:
    if not (record.keys() <= _PROGRESS_EMPTY_KEYS):
        return False
    data = record.get("data")
    if data is None:
        return True
    if not isinstance(data, dict):
        return False
    return data.keys() <= _PROGRESS_EMPTY_DATA_KEYS and all(_is_primitive(v) for v in data.values())


def _is_empty_metadata_row(record: dict[str, Any], allowed_keys: frozenset[str]) -> bool:
    return record.keys() <= allowed_keys and all(_is_primitive(v) for v in record.values())


def _is_claude_queue_operation(record: dict[str, Any]) -> bool:
    if _is_empty_metadata_row(record, _QUEUE_OP_EMPTY_KEYS):
        return True
    if not (record.keys() <= _QUEUE_OP_TEXT_KEYS):
        return False
    if "content" in record and "prompt" in record:
        return False
    if not all(
        _is_primitive(v) for k, v in record.items() if k not in ("content", "prompt", "origin")
    ):
        return False
    if not _is_origin(record.get("origin")):
        return False
    if "content" in record:
        return _strict_text_blocks_ok(record["content"], block_types=frozenset({"text"}))
    return "prompt" in record and isinstance(record["prompt"], str)


def _is_claude_queued_command(record: dict[str, Any]) -> bool:
    if not (record.keys() <= _CLAUDE_ATTACHMENT_ROW_KEYS):
        return False
    if not all(_is_primitive(v) for k, v in record.items() if k not in ("attachment", "origin")):
        return False
    if not _is_origin(record.get("origin")):
        return False
    att = record.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return False
    if not (att.keys() <= _CLAUDE_QUEUED_COMMAND_KEYS) or not isinstance(att.get("prompt"), str):
        return False
    return all(_is_primitive(v) for k, v in att.items() if k != "origin") and _is_origin(
        att.get("origin")
    )


def _classify_claude_record(record: dict[str, Any]) -> tuple[int, int, int]:
    t = _type_name(record)
    if t in ("user", "assistant"):
        msg = record.get("message")
        if not isinstance(msg, dict):
            return 1, 0, 0
        return _classify_blocks(msg.get("content"))
    if t == "queue-operation":
        return (0, 0, 0) if _is_claude_queue_operation(record) else (1, 0, 0)
    if t == "attachment":
        return (0, 0, 0) if _is_claude_queued_command(record) else (1, 0, 0)
    if t == "summary":
        ok = (
            record.keys() <= _CLAUDE_SUMMARY_KEYS
            and isinstance(record.get("summary"), str)
            and all(_is_primitive(v) for v in record.values())
        )
        return (0, 0, 0) if ok else (1, 0, 0)
    if t == "progress":
        return (0, 0, 0) if _is_empty_progress(record) else (1, 0, 0)
    if t == "last-prompt":
        return (0, 0, 0) if _is_empty_metadata_row(record, _LAST_PROMPT_EMPTY_KEYS) else (1, 0, 0)
    return (0, 0, 0) if t in _CLAUDE_EMPTY_TYPES else (1, 0, 0)


def _classify_codex_agent_message(
    record: dict[str, Any], payload: dict[str, Any]
) -> tuple[int, int, int]:
    if not (record.keys() <= _CODEX_RESPONSE_ITEM_KEYS):
        return 1, 0, 0
    if not all(_is_primitive(v) for k, v in record.items() if k != "payload"):
        return 1, 0, 0
    if not (payload.keys() <= _CODEX_AGENT_MESSAGE_KEYS):
        return 1, 0, 0
    if not all(_is_primitive(v) for k, v in payload.items() if k != "content"):
        return 1, 0, 0
    content = payload.get("content")
    if not isinstance(content, list):
        return 1, 0, 0
    ok = _strict_text_blocks_ok(
        content, block_types=frozenset({"text", "input_text", "output_text"})
    )
    return (0, 0, 0) if ok else (1, 0, 0)


def _classify_codex_compacted(record: dict[str, Any]) -> tuple[int, int, int]:
    if "payload" not in record:
        ok = (
            record.keys() <= _CODEX_COMPACTED_FLAT_KEYS
            and isinstance(record.get("message"), str)
            and all(_is_primitive(v) for v in record.values())
        )
        return (0, 0, 0) if ok else (1, 0, 0)
    if not (record.keys() <= _CODEX_COMPACTED_ROW_KEYS):
        return 1, 0, 0
    if not all(_is_primitive(v) for k, v in record.items() if k != "payload"):
        return 1, 0, 0
    payload = record.get("payload")
    if not isinstance(payload, dict) or not (payload.keys() <= _CODEX_COMPACTED_PAYLOAD_KEYS):
        return 1, 0, 0
    if not isinstance(payload.get("message"), str):
        return 1, 0, 0
    if payload.get("replacement_history") not in (None, []) or payload.get(
        "replacement_history_metadata"
    ) not in (None, []):
        return 1, 0, 0
    ok = all(
        _is_primitive(v)
        for k, v in payload.items()
        if k not in ("replacement_history", "replacement_history_metadata")
    )
    return (0, 0, 0) if ok else (1, 0, 0)


def _classify_codex_response_item(record: dict[str, Any], payload: object) -> tuple[int, int, int]:
    if not isinstance(payload, dict):
        return 1, 0, 0
    ptype = _type_name(payload)
    if ptype == "message":
        if payload.get("role") not in ("user", "assistant"):
            return 1, 0, 0
        content = payload.get("content")
        if not isinstance(content, list):
            return 1, 0, 0
        left_out = sum(
            1 for c in content if not (isinstance(c, dict) and isinstance(c.get("text"), str))
        )
        return left_out, 0, 0
    if ptype == "agent_message":
        return _classify_codex_agent_message(record, payload)
    if ptype in _CODEX_TOOL_PAYLOAD_TYPES:
        return 0, 1, 0
    if ptype == "reasoning":
        return 0, 0, 1
    return 1, 0, 0


def _classify_codex_record(record: dict[str, Any]) -> tuple[int, int, int]:
    t = _type_name(record)
    if t is None:
        return 1, 0, 0
    if t in _CODEX_EMPTY_TYPES:
        return 0, 0, 0
    if t == "compacted":
        return _classify_codex_compacted(record)
    if t == "event_msg":
        payload = record.get("payload")
        if isinstance(payload, dict) and _type_name(payload) in _CODEX_EMPTY_EVENT_TYPES:
            return 0, 0, 0
        return 1, 0, 0
    if t == "response_item":
        return _classify_codex_response_item(record, record.get("payload"))
    return 1, 0, 0


def _is_pi_summary_record(record: dict[str, Any], allowed: frozenset[str]) -> bool:
    return (
        record.keys() <= allowed
        and isinstance(record.get("summary"), str)
        and all(_is_primitive(v) for v in record.values())
    )


def _classify_pi_message(msg: object) -> tuple[int, int, int]:
    if not isinstance(msg, dict):
        return 1, 0, 0
    role = msg.get("role")
    if role in ("toolResult", "bashExecution"):
        return 0, 1, 0
    if role in ("user", "assistant"):
        lo, tl, th = _classify_blocks(msg.get("content"))
        if not (msg.keys() <= _PI_MESSAGE_KEYS):
            lo += 1
        return lo, tl, th
    return 1, 0, 0


def _classify_pi_record(record: dict[str, Any]) -> tuple[int, int, int]:
    t = _type_name(record)
    if t in _PI_EMPTY_TYPES:
        return 0, 0, 0
    if t == "bashExecution":
        return 0, 1, 0
    if t == "compaction":
        return (0, 0, 0) if _is_pi_summary_record(record, _PI_COMPACTION_KEYS) else (1, 0, 0)
    if t == "branch_summary":
        return (0, 0, 0) if _is_pi_summary_record(record, _PI_BRANCH_SUMMARY_KEYS) else (1, 0, 0)
    if t == "custom_message":
        if not (record.keys() <= _PI_CUSTOM_MESSAGE_KEYS) or not all(
            _is_primitive(v) for k, v in record.items() if k != "content"
        ):
            return 1, 0, 0
        ok = _strict_text_blocks_ok(
            record.get("content"),
            block_types=frozenset({"text"}),
            extra_keys=_PI_CUSTOM_TEXT_BLOCK_EXTRAS,
        )
        return (0, 0, 0) if ok else (1, 0, 0)
    if t == "message":
        return _classify_pi_message(record.get("message"))
    return 1, 0, 0


_CLASSIFIERS: Final[dict[str, Callable[[dict[str, Any]], tuple[int, int, int]]]] = {
    "claude-code": _classify_claude_record,
    "codex": _classify_codex_record,
    "pi": _classify_pi_record,
}


def _read_counts(thread: Mapping[str, Any]) -> tuple[int | None, int | None, int | None]:
    """Return (leftOutItems, omittedToolItems, omittedThinkingItems) for `thread`."""
    classifier = _CLASSIFIERS.get(str(thread.get("source") or ""))
    file_path = thread.get("file")
    if classifier is None or not isinstance(file_path, str) or not file_path:
        return None, None, None

    left_out = tools = thinking = 0
    try:
        with open_text(file_path, errors="replace") as fh:
            for raw in fh:
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except ValueError:
                    left_out += 1
                    continue
                if not isinstance(record, dict):
                    left_out += 1
                    continue
                lo, tl, th = classifier(record)
                left_out += lo
                tools += tl
                thinking += th
    except OSError:
        return None, None, None
    return left_out, tools, thinking


def _read_in_full(thread: Mapping[str, Any], fingerprint: str | None = None) -> bool:
    record = thread.get("cleanup")
    if not isinstance(record, dict):
        return False
    read_info = record.get("read")
    if not isinstance(read_info, dict):
        return False
    expected = fingerprint if fingerprint is not None else thread.get("fileFingerprint")
    return (
        bool(expected)
        and read_info.get("fingerprint") == expected
        and read_info.get("leftOutChars") == 0
        and read_info.get("leftOutItems") == 0
    )


def next_step(
    thread: dict[str, Any],
    policy: Policy,
    now_iso: str,
    *,
    codex_groups: RolloutInventory | None = None,
) -> Step | Skip:
    if thread.get("decision") == "keep" or thread.get("keptAt"):
        return "kept"
    if overview.snooze_active(thread, now_iso):
        return "snoozed"
    outcome = _outcome(thread)
    if outcome is None:
        return "judge"
    if outcome == "unfinished":
        return "unfinished"
    if outcome in ("harvested", "nothing"):
        return "archive"
    count = _known_message_count(thread)
    candidates = []
    if (
        count is not None
        and count < prune.DEFAULT_MAX_TURNS
        and not _protected(thread, policy.never_delete)
    ):
        candidates = prune.prune_candidates(
            {"threads": [thread]},
            now_iso,
            older_than_days=0,
            codex_groups=codex_groups,
            check_history=False,
        )
    if (
        not candidates
        or not _companions_clear(thread, codex_groups=codex_groups)
        or not _read_in_full(thread)
    ):
        return "archive"
    metrics = candidates[0].get("pruneMetrics", thread)
    if any(
        overview.age_days(item["mtime"], now_iso) < prune.DEFAULT_OLDER_THAN_DAYS
        for item in (thread, metrics)
    ):
        return "too_young_to_delete"
    return "delete" if policy.delete else "would_delete"


def _newest_write(path: Path, companions: Iterable[Path]) -> float:
    def stamps() -> Iterator[float]:
        yield path.stat().st_mtime
        for companion in companions:
            if not os.path.lexists(companion):
                continue
            yield companion.lstat().st_mtime
            for parent, _, names in os.walk(companion):
                yield from ((Path(parent) / name).lstat().st_mtime for name in names)

    return max(stamps())


def _quiet(path: Path, companions: Iterable[Path], policy: Policy, now: datetime) -> bool:
    limit = cutoff(now, policy.quiet)
    return limit is not None and _newest_write(path, companions) <= limit.timestamp()


def _plain(path: Path, root: Path) -> bool:
    """No link between the store and the file, so its name says which session it is."""
    return path.resolve() == root.resolve() / path.relative_to(root)


def _check_entry(entry: Listed, registry_path: str | Path | None = None) -> StoredSource | Skip:
    excluded = (
        excluded_threads(registry_path)
        if entry.agent == "codex"
        else exclusions.current(registry_path)
    )
    if excluded.covers_session(*entry.identity):
        return "excluded"
    source = scanner.source_by_name(entry.agent)
    if not isinstance(source, NamedDiscoverySource):
        return "unsupported_agent"
    stored = cast(StoredSource, source)
    home = stored.root if entry.agent == "cursor" else stored.root.parent
    if entry.home is not None and entry.home.resolve() != home.resolve():
        return "other_home"
    return stored


def _locate(entry: Listed, codex_groups: RolloutInventory) -> tuple[StoredSource, Path] | Skip:
    stored = _check_entry(entry)
    if isinstance(stored, str):
        return stored
    found = (
        codex_groups(stored.root).get(entry.native_id, [])
        if isinstance(stored, CodexSource)
        else cast(NamedDiscoverySource, stored).files_named(entry.native_id)
    )
    if any(map(exclusions.current().covers, found)):
        return "excluded"
    if isinstance(stored, CodexSource):
        found = prefer_plain(found)
    if not found:
        return "not_found"
    if (len(found) != 1 and entry.agent != "codex") or not all(
        _plain(p, stored.root) for p in found
    ):
        return "ambiguous"
    return stored, found[-1]


def _parsed(
    entry: Listed, source: StoredSource, path: Path, row: dict[str, Any] | None, now: datetime
) -> NormalizedSession | Skip:
    refs = list(cast(NamedDiscoverySource, source).discover_files([path]))
    if [(ref.identity, ref.file) for ref in refs] != [(entry.native_id, str(path))]:
        return "not_a_session"
    sessions = scanner.scan(
        sources=[source],
        cached_threads=[row] if row else [],
        refs_of=lambda _source: refs,
        resolve_cached_git=False,
        now=now,
    )
    if [session.session_id for session in sessions] != [entry.native_id]:
        return "not_a_session"
    return sessions[0]


@dataclass(frozen=True)
class Item:
    entry: Listed
    step: Step | Skip
    thread: dict[str, Any] | None = None
    detail: str | None = None

    @property
    def order(self) -> tuple[int, str, str]:
        thread = self.thread or {}
        return _attempts(thread), thread.get("mtime") or "", self.entry.qualified


def _absent(reg: dict[str, Any], entry: Listed, reason: Skip) -> Skip:
    if reason != "not_found":
        return reason
    for bucket, skip in (("archived", "already_archived"), ("deleted", "already_deleted")):
        if any(registry.identity(row) == entry.identity for row in reg.get(bucket, [])):
            return cast(Skip, skip)
    return reason


@dataclass(frozen=True)
class Survey:
    items: tuple[Item, ...]
    not_listed: int
    policy: Policy

    def steps(self, *wanted: Step) -> list[Item]:
        return sorted((i for i in self.items if i.step in wanted), key=lambda i: i.order)


def _companions(
    source: StoredSource | None, path: Path, codex_groups: RolloutInventory
) -> tuple[Path, ...]:
    if isinstance(source, CodexSource) and (name := parse_codex_rollout(path)):
        return tuple(p for p in codex_groups(source.root).get(name.thread_id, []) if p != path)
    return scanner.companion_paths(source, path)


def _multiple_rollouts(source: StoredSource, path: Path, companions: Iterable[Path]) -> bool:
    return source.name == "codex" and any(
        uncompressed_path(companion) != uncompressed_path(path) for companion in companions
    )


def _scan_one(
    entry: Listed,
    reg: dict[str, Any],
    presence: Presence,
    policy: Policy,
    now: datetime,
    codex_groups: RolloutInventory,
) -> NormalizedSession | Skip:
    found = _locate(entry, codex_groups)
    if isinstance(found, str):
        return _absent(reg, entry, found)
    source, path = found
    if archived := next(
        (row for row in reg["archived"] if registry.identity(row) == entry.identity), None
    ):
        archived_path = archived.get("archivePath")
        split = archived_path and scanner.codex_archive_is_split(
            archive_paths.lifecycle_thread(archived), Path(archived_path), groups=codex_groups
        )
        return "split_archive" if split else "already_archived"
    companions = _companions(source, path, codex_groups)
    if entry.agent == "codex":
        archived_parts = codex_groups(paths.archive_root()).get(entry.native_id, [])
        if any(map(exclusions.current().covers, archived_parts)):
            return "excluded"
        if any(part.name != path.name or part.samefile(path) for part in archived_parts):
            return "split_archive"
        if _multiple_rollouts(source, path, companions):
            return "multiple_rollouts"
    if reason := presence.reason(*entry.identity):
        return reason
    if not _quiet(path, companions, policy, now):
        return "recent"
    row = next((row for row in reg["threads"] if registry.identity(row) == entry.identity), None)
    return _parsed(entry, source, path, row, now)


def _scan_safely(
    entry: Listed,
    reg: dict[str, Any],
    presence: Presence,
    policy: Policy,
    now: datetime,
    codex_groups: RolloutInventory,
) -> NormalizedSession | Skip:
    try:
        return _scan_one(entry, reg, presence, policy, now, codex_groups)
    except exclusions.ExclusionError:
        raise
    except exclusions.SessionExcluded:
        return "excluded"
    except Exception as error:  # noqa: BLE001 -- one bad transcript must not stop the run
        errorlog.record(f"cleanup: {entry.qualified}", error)
        return "unreadable"


@exclusions.rollout_snapshot()
def survey(
    entries: Iterable[Listed],
    registry_path: str,
    presence: Presence,
    now: datetime,
    *,
    check_history: bool = True,
) -> Survey:
    """Read the listed sessions that may be read, and say what is next for each entry."""
    policy = load_policy()
    entries = tuple(entries)
    reg = registry.load_registry(registry_path)
    codex_groups = RolloutInventory()
    scanned = {
        entry.identity: _scan_safely(entry, reg, presence, policy, now, codex_groups)
        for entry in entries
    }
    sessions = [found for found in scanned.values() if isinstance(found, NormalizedSession)]
    if sessions:
        reg = registry.reconcile(reg, sessions, now.isoformat(), partial=True)
        listed = [
            row
            for row in reg["threads"]
            if isinstance(scanned.get(registry.identity(row)), NormalizedSession)
        ]
        registry.apply_name_filters({"threads": listed}, load_config().session_filters)
        registry.commit_registry(registry_path, reg)
    rows = {registry.identity(row): row for row in reg["threads"]}
    history = codex_history.References(reg, codex_groups)

    def item(entry: Listed) -> Item:
        found = scanned[entry.identity]
        if isinstance(found, str):
            return Item(entry, found)
        thread = rows[entry.identity]
        step = next_step(thread, policy, now.isoformat(), codex_groups=codex_groups)
        if (
            not check_history
            or entry.agent != "codex"
            or step not in ("judge", "archive", "delete", "would_delete")
        ):
            return Item(entry, step, thread)
        check = history.check(thread, archiving=step in ("judge", "archive"))
        if blocker := check.blocker:
            return Item(entry, "fork_history", thread, blocker)
        return Item(entry, step, thread, " ".join(check.warnings) or None)

    named = {entry.identity for entry in entries}
    return Survey(tuple(map(item, entries)), sum(key not in named for key in rows), policy)


def _skipped(items: Iterable[Item]) -> list[dict[str, str]]:
    return [
        {"id": item.entry.qualified, "reason": item.step} | _detail(item.detail)
        for item in items
        if item.step not in ("judge", "archive", "delete", "would_delete")
    ]


def _ids(items: Iterable[Item]) -> list[str]:
    return [item.entry.qualified for item in items]


def worklist(found: Survey, *, limit: int, now: datetime) -> dict[str, Any]:
    due = found.steps("judge")
    return {
        "version": VERSION,
        "kind": "cleanup_worklist",
        "createdAt": now.isoformat(),
        "deleteEnabled": found.policy.delete,
        "limit": limit,
        "items": [
            {
                "id": item.entry.qualified,
                "mtime": thread["mtime"],
                "fingerprint": thread["fileFingerprint"],
                "messageCount": thread.get("messageCount") or 0,
                "attempts": _attempts(thread),
            }
            for item in due[:limit]
            if (thread := item.thread) is not None
        ],
        "remaining": max(0, len(due) - limit),
        "ready": _ids(found.steps("archive", "delete")),
        "wouldDelete": _ids(found.steps("would_delete")),
        "skipped": _skipped(found.items),
        "notListed": found.not_listed,
    }


def _due(entry: Listed, registry_path: str, now: datetime) -> dict[str, Any]:
    [item] = survey(
        [entry], registry_path, read_presence([entry.agent]), now, check_history=False
    ).items
    if item.thread is None or item.step in ("kept", "snoozed"):
        raise NotDue(f"{entry.qualified} is left alone: {item.step}")
    return item.thread


def _on_disk(thread: Mapping[str, Any]) -> str | None:
    try:
        return stat_fingerprint(Path(thread["file"]).stat())
    except OSError:
        return None


def _add_attempt(thread: dict[str, Any]) -> None:
    record = thread.get("cleanup")
    kept = record if isinstance(record, dict) else {}
    thread["cleanup"] = {**kept, "attempts": _attempts(thread) + 1}


def _count_attempt(registry_path: str, entry: Listed) -> None:
    def attempt(reg: dict[str, Any]) -> None:
        thread = registry.find_session(reg, entry.qualified)
        if thread is not None:
            _add_attempt(thread)

    registry.mutate_registry(registry_path, attempt)


def _shortened(text: str, max_chars: int) -> tuple[str, int]:
    left_out = len(text) - max_chars
    if left_out <= 0:
        return text, 0
    head = max_chars // _HEAD_SHARE
    tail = text[len(text) - (max_chars - head) :]
    return f"{text[:head]}\n\n[{left_out} characters left out]\n\n{tail}", left_out


def _record_read(
    registry_path: str,
    entry: Listed,
    fingerprint: str,
    left_out: int,
    left_out_items: int | None,
    now: datetime,
) -> None:
    def save(reg: dict[str, Any]) -> None:
        thread = registry.find_session(reg, entry.qualified)
        if thread is None:
            return
        existing = thread.get("cleanup")
        kept = existing if isinstance(existing, dict) else {}
        thread["cleanup"] = {
            **kept,
            "read": {
                "fingerprint": fingerprint,
                "leftOutChars": left_out,
                "leftOutItems": left_out_items,
                "readAt": now.isoformat(),
            },
        }

    registry.mutate_registry(registry_path, save)


def _validate_archived_jsonl(path: Path, qualified: str) -> None:
    saw_non_empty = False
    try:
        with open_text(path, errors="replace") as fh:
            for raw in fh:
                stripped = raw.strip()
                if not stripped:
                    continue
                saw_non_empty = True
                try:
                    record = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    return
    except exclusions.SessionExcluded:
        raise NotDue(f"{qualified} is left alone: excluded") from None
    except OSError as error:
        raise RuntimeError(
            f"archived transcript for {qualified} could not be read: {error}"
        ) from error
    if saw_non_empty:
        raise RuntimeError(f"archived transcript for {qualified} is damaged: no valid JSON records")


def _archived_mtime(
    thread: Mapping[str, Any], record: Mapping[str, Any], st: os.stat_result
) -> str:
    mtime = thread.get("mtime") or record.get("archivedAt")
    if isinstance(mtime, str) and mtime:
        return mtime
    return datetime.fromtimestamp(st.st_mtime, UTC).isoformat()


def _readable_archive(
    entry: Listed, record: dict[str, Any], root: Path, excluded: exclusions.Exclusions
) -> Path:
    path = archive_paths.archive_file(record, root)
    if path is None:
        forms = {uncompressed_path(m) for m in archive_paths.session_transcripts(record, root)}
        if len(forms) > 1:
            raise RuntimeError(f"archived transcript for {entry.qualified} is ambiguous")
        raise RuntimeError(f"archived transcript for {entry.qualified} is missing")
    if excluded.covers(path):
        raise NotDue(f"{entry.qualified} is left alone: excluded")
    if entry.agent == "codex":
        parts = scanner.codex_archive_parts(archive_paths.lifecycle_thread(record), path, root)
        if len({uncompressed_path(p) for p in parts}) > 1:
            raise NotDue(f"{entry.qualified} is left alone: multiple_rollouts")
    return path


def _read_archived(
    entry: Listed,
    records: list[dict[str, Any]],
    registry_path: str,
    *,
    archive_root_path: str | Path | None,
    max_chars: int,
) -> dict[str, Any]:
    checked = _check_entry(entry, registry_path)
    if isinstance(checked, str):
        raise NotDue(f"{entry.qualified} is left alone: {checked}")
    excluded = exclusions.current(registry_path)
    if any(excluded.covers_record(row) for row in records):
        raise NotDue(f"{entry.qualified} is left alone: excluded")
    live_found = cast(NamedDiscoverySource, checked).files_named(entry.native_id)
    if any(map(excluded.covers, live_found)):
        raise NotDue(f"{entry.qualified} is left alone: excluded")
    if live_found:
        raise NotDue(f"{entry.qualified} has both an archived record and a live session file")
    if len(records) > 1:
        raise RuntimeError(f"{entry.qualified} has multiple archive records in the registry")
    record = records[0]
    if record.get("compactedAt") and record.get("originalsRemovedAt"):
        raise RuntimeError(
            f"{entry.qualified} was compacted and its archived transcript was removed"
        )
    root = paths.archive_root() if archive_root_path is None else Path(archive_root_path)
    path = _readable_archive(entry, record, root, excluded)
    try:
        st = path.stat()
    except OSError as error:
        raise RuntimeError(
            f"archived transcript for {entry.qualified} could not be read: {error}"
        ) from error
    _validate_archived_jsonl(path, entry.qualified)
    view = search.archived_thread(record)
    view["file"] = str(path)
    view["source"] = source_of(record)
    try:
        rendered, injected_chars = export.render_conversation_for_cleanup(view)
    except exclusions.SessionExcluded:
        raise NotDue(f"{entry.qualified} is left alone: excluded") from None
    except OSError as error:
        raise RuntimeError(
            f"archived transcript for {entry.qualified} could not be read: {error}"
        ) from error
    text, left_out = _shortened(rendered, max_chars)
    if injected_chars:
        note = f"[{injected_chars} characters of injected instructions left out]"
        text = f"{note}\n\n{text}" if text else note
    companions: int | None
    try:
        companions = _companion_files_with_content(view.get("source"), uncompressed_path(path))
    except OSError:
        companions = None
    left_out_items, omitted_tools, omitted_thinking = _read_counts(view)
    return {
        "version": VERSION,
        "kind": "cleanup_session",
        "id": entry.qualified,
        "archived": True,
        "mtime": _archived_mtime(view, record, st),
        "fingerprint": stat_fingerprint(st),
        "project": view.get("project"),
        "messageCount": view.get("messageCount") or 0,
        "leftOutChars": left_out,
        "leftOutInjectedChars": injected_chars,
        "leftOutItems": left_out_items,
        "companionFiles": companions,
        "omittedToolItems": omitted_tools,
        "omittedThinkingItems": omitted_thinking,
        "untrustedText": text,
    }


def read(
    entry: Listed,
    registry_path: str,
    *,
    max_chars: int,
    now: datetime,
    again: bool = False,
    archive_root_path: str | Path | None = None,
) -> dict[str, Any]:
    """The conversation, and the fingerprint its judgement must name. Counts as an
    attempt until an outcome is recorded, so one that cannot be judged moves to the back."""
    reg = registry.load_registry(registry_path)
    archived = [row for row in reg.get("archived", []) if registry.identity(row) == entry.identity]
    if archived:
        return _read_archived(
            entry,
            archived,
            registry_path,
            archive_root_path=archive_root_path,
            max_chars=max_chars,
        )
    thread = _due(entry, registry_path, now)
    outcome = _outcome(thread)
    if outcome == "harvested":
        raise NotDue(f"{entry.qualified} is already harvested for this content")
    if outcome is not None and not again:
        raise NotDue(f"{entry.qualified} already has an outcome for this content")
    _count_attempt(registry_path, entry)
    rendered, injected_chars = export.render_conversation_for_cleanup(thread)
    text, left_out = _shortened(rendered, max_chars)
    if injected_chars:
        note = f"[{injected_chars} characters of injected instructions left out]"
        text = f"{note}\n\n{text}" if text else note
    if _on_disk(thread) != thread["fileFingerprint"]:
        raise NotDue(f"{entry.qualified} changed while it was read")
    companions: int | None
    try:
        companions = _companion_files_with_content(thread.get("source"), thread["file"])
    except OSError:
        companions = None
    left_out_items, omitted_tools, omitted_thinking = _read_counts(thread)
    _record_read(registry_path, entry, thread["fileFingerprint"], left_out, left_out_items, now)
    return {
        "version": VERSION,
        "kind": "cleanup_session",
        "id": entry.qualified,
        "archived": False,
        "mtime": thread["mtime"],
        "fingerprint": thread["fileFingerprint"],
        "project": thread.get("project"),
        "messageCount": thread.get("messageCount") or 0,
        "leftOutChars": left_out,
        "leftOutInjectedChars": injected_chars,
        "leftOutItems": left_out_items,
        "companionFiles": companions,
        "omittedToolItems": omitted_tools,
        "omittedThinkingItems": omitted_thinking,
        "untrustedText": text,
    }


def record(  # noqa: PLR0913
    entry: Listed,
    registry_path: str,
    outcome: Outcome,
    *,
    fingerprint: str,
    notes: str | None,
    now: datetime,
    repo: Path | None = None,
) -> dict[str, Any]:
    if (outcome == "harvested") != (notes is not None and bool(notes.strip())):
        raise ValueError("`harvested` needs notes, and no other outcome takes them")
    destination: gitinfo.GitProject | None = None
    if repo is not None:
        if outcome != "harvested":
            raise ValueError("--repo goes with --outcome harvested")
        destination = gitinfo.resolve_git_project(str(repo.resolve()))
        if destination is None or destination.root is None:
            raise ValueError(f"not a Git checkout: {repo}")
    _due(entry, registry_path, now)

    def mark(thread: dict[str, Any]) -> None:
        if not (fingerprint == thread.get("fileFingerprint") == _on_disk(thread)):
            raise NotDue(f"{entry.qualified} changed since it was read")
        if _outcome(thread) == "harvested":
            raise NotDue(f"{entry.qualified} is already harvested for this content")
        if outcome == "worthless":
            existing = thread.get("cleanup")
            read_info = existing.get("read") if isinstance(existing, dict) else None
            if not isinstance(read_info, dict) or read_info.get("fingerprint") != fingerprint:
                raise ValueError(
                    f"{entry.qualified} must be read for this content before recording worthless"
                )
            if read_info.get("leftOutChars") != 0:
                raise ValueError(
                    f"{entry.qualified} had conversation text left out when read; cannot record worthless"
                )
            left_out_items = read_info.get("leftOutItems")
            if left_out_items is None or left_out_items != 0:
                raise ValueError(
                    f"{entry.qualified} had unshown items when read; cannot record worthless"
                )
            count = _known_message_count(thread)
            if count is None:
                raise ValueError(
                    f"{entry.qualified} has an unknown message count; cannot record worthless"
                )
            if count >= prune.DEFAULT_MAX_TURNS:
                raise ValueError(
                    f"{entry.qualified} has {count} messages "
                    f"(limit is under {prune.DEFAULT_MAX_TURNS}); cannot record worthless"
                )
            try:
                companions = _companion_files_with_content(thread.get("source"), thread["file"])
            except OSError as error:
                raise ValueError(
                    f"{entry.qualified} has companion files that could not be read; cannot record worthless"
                ) from error
            if companions > 0:
                raise ValueError(
                    f"{entry.qualified} has {companions} companion file(s) with content; cannot record worthless"
                )
        if destination is not None and destination.root is not None:
            existing_folder = thread.get("gitRoot") or thread.get("project")
            existing_remote = thread.get("gitRemote")
            if publish_git.destination_is_clear(
                existing_folder, existing_remote
            ) and not publish_git.destination_matches(
                existing_folder, existing_remote, destination.root, destination.remote
            ):
                raise ValueError(
                    f"{entry.qualified} already has a clear destination for another repository"
                )
        existing = thread.get("cleanup")
        read_info = existing.get("read") if isinstance(existing, dict) else None
        thread["cleanup"] = {
            "outcome": outcome,
            "fingerprint": fingerprint,
            "recordedAt": now.isoformat(),
            "attempts": 0,
            **({"read": read_info} if isinstance(read_info, dict) else {}),
        }

    def check(reg: dict[str, Any]) -> dict[str, Any]:
        thread = registry.find_session(reg, entry.qualified)
        if thread is None:
            raise NotDue(f"{entry.qualified} is no longer in the registry")
        return thread

    path: Path | None = None
    with stateio.publish_lock(), stateio.sigterm_deferred():
        if notes is None:
            registry.mutate_registry(registry_path, lambda reg: mark(check(reg)))
        else:
            mark(dict(check(registry.load_registry(registry_path))))
            _, path = harvesting.save_harvest_unlocked(
                entry.qualified,
                registry_path,
                notes,
                now_iso=now.isoformat(),
                mark=mark,
                destination=destination,
            )
    return {
        "version": VERSION,
        "kind": "cleanup_outcome",
        "id": entry.qualified,
        "outcome": outcome,
        "harvestPath": None if path is None else str(path),
    }


class Busy(RuntimeError):
    pass


@dataclass(frozen=True)
class _Acted:
    item: Item
    result: Literal["archived", "deleted", "would_archive", "would_delete", "skipped", "failed"]
    reason: str | None = None
    detail: str | None = None


def _act(
    item: Item, registry_path: str, archive_root: str, clock: Callable[[], datetime]
) -> _Acted:
    thread = item.thread
    assert thread is not None
    entry = item.entry
    refusals: list[str] = []

    def untouched(current: dict[str, Any]) -> str | None:
        source = scanner.source_for_thread(current)
        assert source is not None
        policy = load_policy()
        if _on_disk(current) != thread["fileFingerprint"]:
            refusals.append("changed")
            return "changed"
        path = Path(current["file"])
        companions = scanner.companion_paths(source, path)
        if _multiple_rollouts(source, path, companions):
            refusals.append("multiple_rollouts")
        elif not _quiet(path, companions, policy, clock()):
            refusals.append("recent")
        elif item.step == "delete" and not policy.delete:
            refusals.append("would_delete")
        elif item.step == "delete" and not _companions_clear(current, companions=companions):
            refusals.append("changed")
        return refusals[-1] if refusals else None

    def guard(current: dict[str, Any]) -> str | None:
        step = next_step(current, load_policy(), clock().isoformat())
        reason = read_presence([entry.agent]).reason(*entry.identity) or (
            None if step == item.step else "changed" if step == "judge" else step
        )
        if reason is not None:
            refusals.append(reason)
        # last, because asking for presence takes long enough for a line to be written
        return reason or untouched(current)

    seen = replace(revalidate.seen(thread), label=entry.qualified)
    ctx = decisions.OpContext(
        registry_path=registry_path,
        archive_root_path=archive_root,
        now_iso=lambda: clock().isoformat(),
        now_epoch=lambda: clock().timestamp(),
        presence=lambda: read_presence([entry.agent]).live,
        unknown="refuse",
        cancelled=never_cancelled,
        progress=lambda _progress: None,
        guard=guard,
        last_look=untouched,
        require_complete_history=True,
    )
    archiving = item.step == "archive"
    outcome = decisions.execute(
        decisions.ArchiveOp(seen) if archiving else decisions.DeleteOp(seen), ctx
    )
    fallback = outcome.warnings if outcome.incomplete_history else ()
    if fallback:
        archiving = True
        outcome = decisions.execute(decisions.ArchiveOp(seen), ctx)
    if outcome.ok:
        detail = " ".join(dict.fromkeys((*fallback, *outcome.warnings))) or None
        return _Acted(item, "archived" if archiving else "deleted", detail=detail)
    if outcome.code == "lifecycle_blocked":
        return _Acted(item, "skipped", "fork_history", outcome.message)
    reason = refusals[0] if refusals else outcome.code
    if reason == "would_delete":
        return _Acted(item, "would_delete")
    if reason == "archive":
        return _Acted(item, "skipped", "changed")
    if reason in (
        "changed",
        "running",
        "presence_unknown",
        "recent",
        "kept",
        "snoozed",
        "multiple_rollouts",
    ):
        return _Acted(item, "skipped", reason)
    errorlog.record(f"cleanup: {entry.qualified}", RuntimeError(outcome.message))
    return _Acted(item, "failed", reason if reason and reason != "other" else "not_applied")


def _act_safely(
    item: Item, registry_path: str, archive_root: str, clock: Callable[[], datetime]
) -> _Acted:
    try:
        acted = _act(item, registry_path, archive_root, clock)
    except exclusions.SessionExcluded:
        return _Acted(item, "skipped", "excluded")
    except Exception as error:  # noqa: BLE001 -- the other sessions still get their turn
        errorlog.record(f"cleanup: {item.entry.qualified}", error)
        acted = _Acted(item, "failed", "not_applied")
    if acted.result == "failed":
        try:
            _count_attempt(registry_path, item.entry)
        except (RuntimeError, OSError) as error:
            errorlog.record(f"cleanup: {item.entry.qualified}", error)
    return acted


def _detail(detail: str | None) -> dict[str, str]:
    return {"detail": detail} if detail else {}


def _row(item: Item, acted: _Acted | None) -> dict[str, Any]:
    outcome = _outcome(item.thread) if item.thread else None
    result: str
    reason: str | None
    if acted is not None:
        result, reason = acted.result, acted.reason
    elif item.step == "would_delete":
        result, reason = "would_delete", None
    elif item.step in ("archive", "delete"):
        result, reason = "waiting", "limit"
    elif item.step == "judge":
        failed = item.thread is not None and _attempts(item.thread) > 0
        result, reason = ("failed", "no_outcome") if failed else ("waiting", "not_judged")
    elif item.step == "unreadable":
        result, reason = "failed", item.step
    else:
        result, reason = "skipped", item.step
    return {
        "id": item.entry.qualified,
        "outcome": outcome,
        "result": result,
        "reason": reason,
    } | _detail(acted.detail if acted else item.detail)


@codex_history.reuse_headers()
def apply(
    entries: Iterable[Listed],
    registry_path: str,
    archive_root: str,
    *,
    limit: int,
    dry_run: bool,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    entries = tuple(entries)
    with stateio.cleanup_lock() as free:
        if not free:
            raise Busy("another clean-up is running")
        started = clock()
        found = survey(
            entries, registry_path, read_presence({entry.agent for entry in entries}), started
        )
        ready = found.steps("archive", "delete")[:limit]
        done = [
            _Acted(
                item,
                "would_archive" if item.step == "archive" or item.detail else "would_delete",
                detail=item.detail,
            )
            if dry_run
            else _act_safely(item, registry_path, archive_root, clock)
            for item in ready
        ]
    by_id = {acted.item.entry.identity: acted for acted in done}
    rows = [_row(item, by_id.get(item.entry.identity)) for item in found.items]
    results = [row["result"] for row in rows]
    outcomes = [row["outcome"] for row in rows]
    return {
        "version": VERSION,
        "kind": "cleanup_report",
        "startedAt": started.isoformat(),
        "finishedAt": clock().isoformat(),
        "dryRun": dry_run,
        "deleteEnabled": found.policy.delete,
        "limit": limit,
        "counts": {name: results.count(name) for name in sorted(set(results))},
        "outcomes": {name: outcomes.count(name) for name in OUTCOMES if name in outcomes},
        "sessions": rows,
        "notListed": found.not_listed,
    }


def _untouched(doc: dict[str, Any]) -> str:
    return f"{doc['notListed']} known sessions not listed and not touched"


def render_worklist(doc: dict[str, Any]) -> str:
    more = f"{doc['remaining']} more after the limit of {doc['limit']}"
    lines = [
        *(
            f"judge   {item['id']}  {item['mtime'][:16]}  {item['messageCount']} messages"
            for item in doc["items"]
        ),
        *(f"ready   {name}" for name in doc["ready"]),
        *(f"would delete  {name}" for name in doc["wouldDelete"]),
        *(
            "  ".join(filter(None, ("skipped", row["id"], row["reason"], row.get("detail"))))
            for row in doc["skipped"]
        ),
        f"{len(doc['items'])} to judge, {more}, {_untouched(doc)}",
    ]
    return "\n".join(lines)


def render_report(doc: dict[str, Any]) -> str:
    lines = [
        "  ".join(
            filter(
                None, (row["result"], row["id"], row["outcome"], row["reason"], row.get("detail"))
            )
        )
        for row in doc["sessions"]
    ]
    counts = ", ".join(f"{count} {name}" for name, count in doc["counts"].items())
    switch = "on" if doc["deleteEnabled"] else "off"
    prefix = "preview: " if doc["dryRun"] else ""
    return "\n".join([*lines, f"{prefix}{counts}; deleting is {switch}; {_untouched(doc)}"])
