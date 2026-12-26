"""The rows of a sealed Codex session as a fork of it holds them."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple
from uuid import UUID, uuid5

from .codex_items import (
    BOOTSTRAP_KINDS,
    BOOTSTRAP_MARKERS,
    CARRIED_KINDS,
    CARRIED_MARKERS,
    PASSTHROUGH,
    marked,
)
from .model import PreservationError, unique_object

Row = dict[str, Any]
type Names = frozenset[str]
type Account = tuple[str | None, str]

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
ITEM_ID = re.compile(r"(?P<prefix>[a-z]{1,8})_.+", re.DOTALL)
UNRECOGNIZED = "unrecognized"
ENCRYPTED = "encrypted_content"
ENCRYPTED_COMPACTION = "encrypted_compaction"
NOTHING: Names = frozenset()
NO_ACCOUNT: frozenset[Account] = frozenset()
LEFT_OUT = "[encrypted result left out]"
BYTES_PER_TOKEN = 4
MEDIA_TOKENS = 2000

COMMON = frozenset({"type", "id", PASSTHROUGH})
UNSAID_FIELDS = frozenset({"id", PASSTHROUGH, "encrypted_function_args", "id_allocation"})
ITEM_FIELDS = {
    "message": COMMON | {"role", "content", "phase", "status", "encrypted_content"},
    "agent_message": COMMON | {"author", "recipient", "content"},
    "function_call": COMMON
    | {
        "name",
        "namespace",
        "arguments",
        "call_id",
        "status",
        "encrypted_content",
        "encrypted_function_args",
    },
    "function_call_output": COMMON | {"call_id", "name", "namespace", "output"},
    "custom_tool_call": COMMON
    | {"name", "namespace", "input", "call_id", "status", "encrypted_content"},
    "custom_tool_call_output": COMMON | {"call_id", "name", "output"},
    "local_shell_call": COMMON | {"call_id", "status", "action", "encrypted_content"},
    "tool_search_call": COMMON
    | {"call_id", "status", "execution", "arguments", "encrypted_content"},
    "tool_search_output": COMMON | {"call_id", "status", "execution", "tools"},
    "web_search_call": COMMON | {"status", "action", "encrypted_content"},
    "image_generation_call": COMMON | {"status", "revised_prompt", "result", "encrypted_content"},
    "compaction": COMMON | {"encrypted_content"},
    "context_compaction": COMMON | {"encrypted_content"},
}
# the codec's own allocation record sits beside the item and never reaches the model
IGNORED_ITEM_FIELDS = frozenset({"id_allocation"})
COMPACTIONS = ("compaction", "context_compaction")
OMITTED_ITEMS = {
    "reasoning": "reasoning",
    "additional_tools": "tool_declarations",
    "configuration_update": "reasoning_effort",
}
BLOCK_FIELDS = {
    "input_text": frozenset({"type", "text"}),
    "output_text": frozenset({"type", "text", "annotations", "logprobs"}),
    "input_image": frozenset({"type", "image_url", "file_id", "detail"}),
    "input_audio": frozenset({"type", "audio_url", "file_id"}),
    "encrypted_content": frozenset({"type", "encrypted_content"}),
}
MESSAGE_BLOCKS = {kind: BLOCK_FIELDS[kind] for kind in BLOCK_FIELDS if kind != ENCRYPTED}
KEPT_METADATA = frozenset(
    {
        "additional_context_tool_output",
        "client_authored",
        "compaction_model_hash",
        "compaction_output",
        "compaction_without_file_error_sources",
        "fallback_token_limit_override",
        "file_audio_transcripts",
        "history_sequence",
        "image_replay_sources",
        "inherited_user_message",
        "inline_audio_transcripts",
        "omitted_tool_audio_transcripts",
        "retain_across_windows",
        "retain_in_children",
        "retained_source",
        "sampled_through_sequence",
        "tool_audio_budget_applied",
        "user_input_order",
    }
)
DROPPED_METADATA = frozenset(
    {
        "delivered_assistant_message",
        "delivered_assistant_message_incomplete",
        "guardian_mcp_handoff",
        "guardian_retained_omissions",
        "guardian_review_ids",
        "guardian_source_order_guidance",
        "guardian_sources",
        "harness_authored_configuration",
        "history_truncation_token_limit",
        "mcp_attribution",
        "model_search_state",
        "producer_bounded_tool_audio",
        "realtime_handoff",
        "realtime_session_end_input",
        "realtime_session_input",
        "sender_user_messages",
    }
)
SETUP_KINDS = BOOTSTRAP_KINDS | {
    "generic.content_filter_guidance",
    "guardian.approved_action",
    "persistent_mode.turn_budget",
    "token_budget.reminder",
}
CARRIED_DEVELOPER_KINDS = CARRIED_KINDS | {
    "audio.unsupported",
    "compaction.summary",
    "extension.internal_context",
    "images.preparation_error",
    "images.resize_notice",
    "images.unsupported",
    "multi_agent.inter_agent_completion_message",
    "multi_agent.inter_agent_message",
    "realtime_conversation.delegation",
    "user.answered_question",
    "user.goal",
    "user.goal.omitted",
}
SHOWN_KINDS = frozenset({"user.text", "user.image", "user.audio"})

REFUSED_ROWS = frozenset({"inter_agent_communication", "realtime_item"})
OMITTED_ROWS = {
    "dynamic_tools_updated": "dynamic_tools",
    "retained_context": "review_records",
    "security_risk_score": "review_records",
    "token_usage_record": "token_usage",
    "turn_context": "turn_context",
    "world_state": "world_state",
}
COMPACTED_FIELDS = {
    "message": None,
    "replacement_history": None,
    "replacement_history_metadata": None,
    "window_number": None,
    "first_window_id": None,
    "previous_window_id": None,
    "window_id": None,
    "compaction_response_id": None,
    "resume_metadata": None,
    "guardian_history": "review_records",
    "retained_context": "review_records",
    "mcp_resource_origins": None,
    "latest_token_usage_record": "token_usage",
}
OMITTED_EVENTS = {
    "raw_response_completed": "response_records",
    "thread_goal_updated": "goal_state",
    "thread_settings_applied": "thread_settings",
    "token_count": "token_usage",
}
TURN_EVENTS = {
    "task_started": frozenset(
        {"turn_id", "started_at", "model_context_window", "collaboration_mode_kind"}
    ),
    "task_complete": frozenset(
        {
            "turn_id",
            "last_agent_message",
            "error",
            "started_at",
            "completed_at",
            "duration_ms",
            "time_to_first_token_ms",
        }
    ),
    "turn_aborted": frozenset({"turn_id", "reason", "completed_at", "duration_ms"}),
}
EVENT_ALIASES = {"turn_started": "task_started", "turn_complete": "task_complete"}
TURN_ITEMS = frozenset(
    {
        "AgentMessage",
        "CollabAgentToolCall",
        "CommandExecution",
        "ContextCompaction",
        "DynamicToolCall",
        "EnteredReviewMode",
        "ExitedReviewMode",
        "Extension",
        "FileChange",
        "FunctionCallOutput",
        "HookPrompt",
        "ImageGeneration",
        "ImageView",
        "McpToolCall",
        "Plan",
        "SubAgentActivity",
        "UserMessage",
        "WebSearch",
    }
)


class Unsupported(PreservationError):
    """A refusal whose message holds nothing from the session but names of record kinds."""


class Unfinished(Unsupported):
    pass


class ForeignIdentity(Unsupported):
    pass


@dataclass(frozen=True)
class Destination:
    provider: str
    model: str


@dataclass(frozen=True)
class Annotated:
    item: Row
    metadata: Row | None


@dataclass(frozen=True)
class History:
    rows: tuple[Row, ...]
    context: tuple[Row, ...]
    visible: tuple[Row, ...]
    unfiltered: tuple[Row, ...]
    omitted: tuple[str, ...]
    hidden: tuple[tuple[str, int], ...]
    preview: str | None
    multi_agent_version: str | None


@dataclass(frozen=True)
class _Turns:
    """The turn that each row belongs to, and the providers and models that each turn used."""

    destination: Destination
    at: tuple[str | None, ...]
    accounts: Mapping[str | None, frozenset[Account]]

    def readable(self, turn: Any) -> bool:
        """Whether a turn ran on the destination's provider and exact model, and nothing else."""
        here = (self.destination.provider, self.destination.model)
        return isinstance(turn, str) and self.accounts.get(turn, NO_ACCOUNT) == frozenset({here})


def named(value: Any) -> str:
    return value if isinstance(value, str) and NAME.fullmatch(value) else UNRECOGNIZED


def _object(value: Any, what: str) -> Row:
    if not isinstance(value, dict):
        raise Unsupported(f"A Codex {what} is not an object")
    return value


def _array(value: Any, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise Unsupported(f"A Codex {what} is not a list")
    return value


def _event(row: Row) -> str | None:
    if row["type"] != "event_msg":
        return None
    kind = row["payload"].get("type")
    return EVENT_ALIASES.get(kind, kind) if isinstance(kind, str) else UNRECOGNIZED


def parse(data: bytes) -> tuple[list[Row], list[int]]:
    """The records and the byte offset of each."""
    if not data.endswith(b"\n"):
        raise Unfinished("its last row is cut off")
    rows: list[Row] = []
    offsets: list[int] = []
    offset = 0
    for line in data[:-1].split(b"\n"):
        row = json.loads(line, object_pairs_hook=unique_object)
        if not isinstance(row, dict) or not isinstance(row.get("type"), str):
            raise Unsupported("A Codex record has no kind")
        _object(row.get("payload"), "record")
        rows.append(row)
        offsets.append(offset)
        offset += len(line) + 1
    return rows, offsets


def _is_subagent(meta: Row) -> bool:
    return (
        (isinstance(meta.get("source"), dict) and "subagent" in meta["source"])
        or meta.get("thread_source") in ("subagent", "guardian_review")
        or any(
            meta.get(key) is not None
            for key in ("parent_thread_id", "agent_path", "subagent_history_start_ordinal")
        )
    )


def threads_in_rows(rows: Iterable[Row]) -> frozenset[str]:
    """The sessions that rows below the headers say they were written in."""
    named = (row["payload"].get("thread_id") for row in rows if row["type"] != "session_meta")
    return frozenset(value for value in named if isinstance(value, str))


def _continues(older: Row, newer: Row, base: Row, original: str | None) -> bool:
    """Whether a file may follow the older one, by the IDs that their headers show.

    A file that continues its own thread has a rollout ID that only its name shows.
    """
    rollout = base.get("thread_id")
    same_thread = newer.get("id") == older.get("id")
    if not same_thread and not newer.get("forked_from_id"):
        return False
    return rollout == original if original is not None else isinstance(rollout, str)


def _check_headers(metas: list[Row], source_id: str) -> None:
    if metas[-1].get("id") != source_id:
        raise ForeignIdentity("The copy does not belong to the supplied session UUID")
    if any(_is_subagent(meta) for meta in metas):
        raise Unsupported("The copy is a sub-agent's own thread; fork the main session instead")
    if any(meta.get("history_mode") != "paginated" for meta in metas):
        raise Unsupported("The copy uses Codex's former history format; only paginated works")
    if metas[0].get("history_base") is not None:
        raise Unsupported(
            "The copy lacks the older rollout that its history_base names; join them first"
        )


def check_joined(rows: list[Row], offsets: list[int], source_id: str) -> None:
    """Each file joined to an older one must continue it exactly where its header says."""
    starts = [index for index, row in enumerate(rows) if row["type"] == "session_meta"]
    if not starts or starts[0] != 0:
        raise Unsupported("The copy does not start with a Codex session header")
    metas = [rows[index]["payload"] for index in starts]
    _check_headers(metas, source_id)
    if any(
        type(row.get("ordinal")) is not int or row["ordinal"] != ordinal
        for ordinal, row in enumerate(rows)
    ):
        raise Unsupported("The copy has a gap in its row numbers")
    original: str | None = None
    for older, start, previous, meta in zip(
        starts[:-1], starts[1:], metas[:-1], metas[1:], strict=True
    ):
        base = _object(meta.get("history_base"), "history_base")
        if (
            not _continues(previous, meta, base, original)
            or base.get("end_ordinal_exclusive") != rows[start]["ordinal"]
            or base.get("end_byte_offset") != offsets[start] - offsets[older]
        ):
            raise Unsupported("The joined rollouts do not fit their history_base")
        # the first file of a session made with Codex's own fork is named after the session
        original = meta["id"] if meta.get("id") != previous.get("id") else None


def check_end(rows: list[Row]) -> None:
    """The copy must end with a completed turn."""
    current: str | None = None
    ended = -1
    problem: str | None = "it holds no completed turn"
    for index, row in enumerate(rows):
        event, payload = _event(row), row["payload"]
        if event == "task_started":
            current, problem = _turn(payload), "its last turn is still running"
        elif current is None:
            continue
        elif event == "turn_aborted" and payload.get("turn_id") in (None, current):
            current, problem, ended = None, "its last turn was interrupted", index
        elif event == "task_complete" and payload.get("turn_id") == current:
            current, ended = None, index
            problem = "its last turn failed" if payload.get("error") else None
    if problem is not None:
        raise Unfinished(problem)
    if any(
        row["type"] in ("response_item", "compacted", "inter_agent_communication")
        or _event(row) == "item_completed"
        for row in rows[ended + 1 :]
    ):
        raise Unfinished("rows of the conversation follow its last completed turn")


def _turn(payload: Row) -> str:
    turn = payload.get("turn_id")
    if not isinstance(turn, str) or not turn:
        raise Unsupported("A Codex turn has no ID")
    return turn


def _turns(rows: list[Row], destination: Destination) -> _Turns:
    provider: str | None = None
    turn: str | None = None
    at: list[str | None] = []
    accounts: dict[str | None, set[Account]] = defaultdict(set)
    for row in rows:
        kind, payload, event = row["type"], row["payload"], _event(row)
        if kind == "session_meta":
            provider = payload.get("model_provider")
        elif event == "thread_settings_applied":
            settings = payload.get("thread_settings")
            chosen = settings.get("model_provider_id") if isinstance(settings, dict) else None
            provider = chosen or provider
        elif event == "task_started":
            turn = _turn(payload)
        elif kind in ("turn_context", "token_usage_record") and payload.get("model") is not None:
            accounts[payload.get("turn_id") or turn].add((provider, str(payload["model"])))
        at.append(turn)
    return _Turns(
        destination, tuple(at), {turn: frozenset(used) for turn, used in accounts.items()}
    )


def _only(value: Row, fields: frozenset[str], what: str) -> None:
    unknown = value.keys() - fields
    if unknown:
        raise Unsupported(f"Unknown field {named(min(unknown))} in a Codex {what}")


def _all(names: Iterable[Names]) -> Names:
    return NOTHING.union(*names)


def _block(value: Any, readable: bool, fields_by_kind: Mapping[str, Names]) -> Row | None:
    block = _object(value, "content block")
    kind = block.get("type")
    fields = fields_by_kind.get(kind) if isinstance(kind, str) else None
    if fields is None:
        raise Unsupported(f"Unknown Codex content block {named(kind)}")
    _only(block, fields | {"ringleaderName"}, named(kind))
    if not readable and "file_id" in block:
        raise Unsupported("The copy refers to an uploaded file of another provider or model")
    return block if readable or kind != ENCRYPTED else None


def _blocks(value: Any, readable: bool, what: str) -> tuple[list[Row], Names]:
    blocks = [_block(raw, readable, BLOCK_FIELDS) for raw in _array(value, what)]
    kept = [block for block in blocks if block is not None]
    return kept, NOTHING if len(kept) == len(blocks) else frozenset({ENCRYPTED})


def _kinds(item: Row, count: int) -> list[str | None]:
    passthrough = item.get(PASSTHROUGH)
    kinds = passthrough.get("content_item_kinds") if isinstance(passthrough, dict) else None
    return (
        [kind if isinstance(kind, str) else None for kind in kinds]
        if isinstance(kinds, list) and len(kinds) == count
        else [None] * count
    )


def _setup(role: Any, kind: str | None, text: str) -> str | None:
    """The name under which a part of a message is left out, or None to keep it."""
    if kind == "model.base_instructions":
        return "base_instructions"
    if kind in SETUP_KINDS:
        return "harness_context"
    unclassified = kind in (None, "unknown")
    if role == "user":
        return "harness_context" if unclassified and marked(text, BOOTSTRAP_MARKERS) else None
    if kind in CARRIED_DEVELOPER_KINDS or (unclassified and marked(text, CARRIED_MARKERS)):
        return None
    return "unrecognized_context"


def _chosen(item: Row, keep: list[int]) -> Row:
    """The message with some of its parts, and their positional records kept in step."""
    content = item["content"]
    result = {**item, "content": [content[index] for index in keep]}
    passthrough = item.get(PASSTHROUGH)
    if isinstance(passthrough, dict):
        result[PASSTHROUGH] = {
            key: [value[index] for index in keep]
            if key in ("content_item_kinds", "content_item_metadata")
            and isinstance(value, list)
            and len(value) == len(content)
            else value
            for key, value in passthrough.items()
        }
    return result


def _message(item: Row, readable: bool) -> tuple[Row | None, Names]:
    content = [
        _object(_block(block, readable, MESSAGE_BLOCKS), "content block")
        for block in _array(item.get("content"), "message")
    ]
    role = item.get("role")
    if role == "assistant":
        return item, NOTHING
    if role not in ("user", "developer", "system"):
        raise Unsupported(f"Unknown Codex message role {named(role)}")
    names = [
        _setup(role, kind, str(block.get("text") or ""))
        for kind, block in zip(_kinds(item, len(content)), content, strict=True)
    ]
    keep = [index for index, name in enumerate(names) if name is None]
    return (
        _chosen(item, keep) if keep else None,
        frozenset(name for name in names if name is not None),
    )


def _output(item: Row, readable: bool) -> tuple[Row, Names]:
    output = item.get("output")
    if isinstance(output, str):
        return item, NOTHING
    kept, names = _blocks(output, readable, "tool result")
    return {**item, "output": kept if kept or not output else LEFT_OUT}, names


def _agent_message(item: Row, readable: bool) -> tuple[Row | None, Names]:
    content, names = _blocks(item.get("content"), readable, "agent message")
    return {**item, "content": content} if content else None, names


def _compaction_item(item: Row, readable: bool) -> tuple[Row | None, Names]:
    if not item.get("encrypted_content"):
        return item if item["type"] == "context_compaction" else None, NOTHING
    return (item, NOTHING) if readable else (None, frozenset({ENCRYPTED_COMPACTION}))


def _carried_item(item: Row, readable: bool) -> tuple[Row | None, Names]:
    """An item as the fork holds it, and the names of what it leaves out of it."""
    kind = item.get("type")
    if kind == "compaction_trigger":
        return None, NOTHING
    if isinstance(kind, str) and kind in OMITTED_ITEMS:
        return None, frozenset({OMITTED_ITEMS[kind]})
    fields = ITEM_FIELDS.get(kind) if isinstance(kind, str) else None
    if fields is None:
        raise Unsupported(f"Unknown Codex model item {named(kind)}")
    _only(item, fields | IGNORED_ITEM_FIELDS, named(kind))
    item = {key: value for key, value in item.items() if key not in IGNORED_ITEM_FIELDS}
    if kind in COMPACTIONS:
        return _compaction_item(item, readable)
    # the text beside it says the same, and only the account that wrote it can read it
    item.pop("encrypted_content", None)
    if kind == "message":
        return _message(item, readable)
    if kind == "agent_message":
        return _agent_message(item, readable)
    if kind in ("function_call_output", "custom_tool_call_output"):
        return _output(item, readable)
    if item.get("encrypted_function_args") and not readable:
        del item["encrypted_function_args"]
        return item, frozenset({ENCRYPTED})
    return item, NOTHING


def _carried(value: Annotated, readable: bool) -> tuple[Annotated | None, Names]:
    item, names = _carried_item(value.item, readable)
    if item is None:
        return None, names
    metadata = value.metadata or {}
    if metadata.keys() - KEPT_METADATA - DROPPED_METADATA:
        names |= {"unrecognized_records"}
    kept = {key: item for key, item in metadata.items() if key in KEPT_METADATA}
    return Annotated(item, kept or None), names


def _replacement(payload: Row) -> list[Annotated]:
    items = payload.get("replacement_history")
    if not isinstance(items, list) or type(payload.get("window_number")) is not int:
        raise Unsupported("A Codex compaction does not record what it left")
    metadata = payload.get("replacement_history_metadata")
    if metadata is None:
        metadata = [None] * len(items)
    if not isinstance(metadata, list) or len(metadata) != len(items):
        raise Unsupported("A Codex compaction does not fit its records")
    return [
        Annotated(_object(item, "model item"), entry if isinstance(entry, dict) else None)
        for item, entry in zip(items, metadata, strict=True)
    ]


def _annotated(row: Row) -> Annotated:
    metadata = row.get("metadata")
    return Annotated(row["payload"], metadata if isinstance(metadata, dict) else None)


def _encrypted(items: Iterable[Annotated]) -> bool:
    return any(
        value.item.get("type") in COMPACTIONS and value.item.get("encrypted_content")
        for value in items
    )


def _latest_compaction(rows: list[Row], dropped: frozenset[int]) -> int | None:
    return next(
        (
            index
            for index in range(len(rows) - 1, -1, -1)
            if rows[index]["type"] == "compacted" and index not in dropped
        ),
        None,
    )


def _replayed(rows: list[Row], dropped: frozenset[int]) -> Iterator[tuple[int, Annotated]]:
    """The model's input as Codex rebuilds it, with the row that each part comes from."""
    start = _latest_compaction(rows, dropped)
    if start is not None:
        yield from ((start, value) for value in _replacement(rows[start]["payload"]))
    for index in range(0 if start is None else start + 1, len(rows)):
        if rows[index]["type"] == "response_item":
            yield index, _annotated(rows[index])


def _readable(rows: list[Row], index: int, value: Annotated, turns: _Turns) -> bool:
    """Whether the destination can read what is encrypted in an item that a row holds.

    A compaction also holds items of the turns before it, each under the ID of its own turn.
    """
    row, turn = rows[index], turns.at[index]
    if row["type"] != "compacted" or value.item.get("type") in COMPACTIONS:
        return turns.readable(turn)
    passthrough = value.item.get(PASSTHROUGH)
    written = passthrough.get("turn_id") if isinstance(passthrough, dict) else None
    return turns.readable(written or turn)


def _size(value: Any) -> int:
    """Tokens as Codex estimates them; inline media count as a fixed amount."""
    if isinstance(value, str):
        if value.startswith("data:"):
            return MEDIA_TOKENS * BYTES_PER_TOKEN
        return len(value.encode("utf-8", "surrogatepass"))
    if isinstance(value, dict):
        return sum(len(key) + _size(item) for key, item in value.items() if key != PASSTHROUGH)
    if isinstance(value, list):
        return sum(map(_size, value))
    return len(str(value))


def _context(rows: list[Row], turns: _Turns, dropped: frozenset[int]) -> list[Annotated]:
    carried = (
        _carried(value, _readable(rows, index, value, turns))[0]
        for index, value in _replayed(rows, dropped)
    )
    return [value for value in carried if value is not None]


def _tokens(context: Iterable[Annotated]) -> int:
    return sum(_size(value.item) for value in context) // BYTES_PER_TOKEN


def _window(rows: list[Row]) -> int | None:
    sizes = [
        row["payload"].get("model_context_window")
        for row in rows
        if _event(row) == "task_started" and row["payload"].get("model_context_window") is not None
    ]
    return sizes[-1] if sizes and type(sizes[-1]) is int else None


def _unreadable_compactions(rows: list[Row], turns: _Turns) -> frozenset[int]:
    return frozenset(
        index
        for index, row in enumerate(rows)
        if row["type"] == "compacted"
        and not turns.readable(turns.at[index])
        and _encrypted(_replacement(row["payload"]))
    )


def _expanded_size(rows: list[Row], turns: _Turns, dropped: frozenset[int]) -> int | None:
    """The tokens of the history that comes back in place of the newest compaction, if one does."""
    newest = _latest_compaction(rows, frozenset())
    if newest is None or newest not in dropped:
        return None
    if not any(row["type"] == "response_item" for row in rows[:newest]):
        raise Unsupported(
            "The copy has an encrypted compaction of another provider or model, "
            "and not the messages it replaced"
        )
    window, tokens = _window(rows), _tokens(_context(rows, turns, dropped))
    if window is None or tokens >= window:
        raise Unsupported(
            "The copy has an encrypted compaction of another provider or model, "
            "and the messages it replaced do not fit the context window"
        )
    return tokens


def _compacted(rows: list[Row], index: int, turns: _Turns) -> tuple[Row, Names]:
    payload = rows[index]["payload"]
    _only(payload, frozenset(COMPACTED_FIELDS), "compaction")
    carried = [
        _carried(value, _readable(rows, index, value, turns)) for value in _replacement(payload)
    ]
    kept = [value for value, _ in carried if value is not None]
    names = _all(names for _, names in carried) | {
        name for field, name in COMPACTED_FIELDS.items() if name is not None and payload.get(field)
    }
    return {
        "message": payload.get("message") or "",
        "replacement_history": [value.item for value in kept],
        "replacement_history_metadata": [value.metadata or {} for value in kept],
        "window_number": payload["window_number"],
    }, names


def _completed(payload: Row, expanded: bool) -> tuple[Row | None, Names]:
    kind = _object(payload.get("item"), "completed item").get("type")
    if kind == "Reasoning":
        return None, frozenset({"reasoning"})
    if kind not in TURN_ITEMS:
        return None, frozenset({"unrecognized_records"})
    if kind == "ContextCompaction" and expanded:
        return None, NOTHING
    fields = ("type", "thread_id", "turn_id", "item", "started_at_ms", "completed_at_ms")
    return {key: payload[key] for key in fields if key in payload}, NOTHING


def _kept_event(row: Row, expanded: bool) -> tuple[Row | None, Names]:
    event, payload = _event(row), row["payload"]
    if event == "thread_rolled_back":
        raise Unsupported(
            "The copy takes turns back with a row that Codex no longer writes in this format"
        )
    if event == "item_completed":
        return _completed(payload, expanded)
    if event not in TURN_EVENTS:
        return None, frozenset({OMITTED_EVENTS.get(event or "", "unrecognized_records")})
    fields = TURN_EVENTS[event]
    return {"type": event, **{key: payload[key] for key in payload if key in fields}}, NOTHING


def _kept(
    rows: list[Row],
    index: int,
    turns: _Turns,
    dropped: frozenset[int],
    expanded: frozenset[str | None],
) -> tuple[Row | None, Names]:
    """A row as the fork holds it, and the names of what it leaves out of it.

    In an expanded turn a dropped compaction gave way to what it had replaced.
    """
    row = rows[index]
    kind, payload = row["type"], row["payload"]
    base = {"timestamp": row.get("timestamp"), "type": kind}
    if kind == "response_item":
        value = _annotated(row)
        item, names = _carried(value, _readable(rows, index, value, turns))
        if item is None:
            return None, names
        metadata = {"metadata": item.metadata} if item.metadata else {}
        return {**base, "payload": item.item, **metadata}, names
    if kind == "compacted":
        if index in dropped:
            return None, frozenset({ENCRYPTED_COMPACTION})
        compacted, names = _compacted(rows, index, turns)
        return {**base, "payload": compacted}, names
    if kind == "event_msg":
        event, names = _kept_event(row, turns.at[index] in expanded)
        return {**base, "payload": event} if event is not None else None, names
    if kind == "inter_agent_communication_metadata":
        return {**base, "payload": payload}, NOTHING
    if kind == "session_meta":
        setup = ("base_instructions", "dynamic_tools")
        return None, frozenset(name for name in setup if payload.get(name))
    if kind in REFUSED_ROWS:
        raise Unsupported(f"The copy holds a Codex {kind} record, which cannot be carried")
    return None, frozenset({OMITTED_ROWS.get(kind, "unrecognized_records")})


def _usage(rows: list[Row], estimate: int | None) -> Row | None:
    """The size of the last request, by which Codex decides when to compact."""
    zero = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 0,
    }
    infos = [
        row["payload"]["info"]
        for row in rows
        if _event(row) == "token_count" and isinstance(row["payload"].get("info"), dict)
    ]
    if estimate is not None:
        last: Any = {**zero, "input_tokens": estimate, "total_tokens": estimate}
    elif infos:
        last = infos[-1].get("last_token_usage")
    else:
        return None
    return {
        "type": "token_count",
        "info": {
            "total_token_usage": zero,
            "last_token_usage": last,
            "last_usage_includes_reasoning": True,
            "model_context_window": _window(rows),
        },
        "rate_limits": None,
    }


class _Part(NamedTuple):
    """One piece of what an item says to the model, and the name it is left out under if setup."""

    said: tuple[str, str, Any]
    setup: str | None = None


def _parts(item: Row) -> Iterator[_Part]:
    kind, role = str(item.get("type")), str(item.get("role") or "")
    if kind == "message":
        content = item.get("content") or []
        for name, block in zip(_kinds(item, len(content)), content, strict=True):
            text = str(block.get("text") or "")
            yield _Part(
                (kind, role, block), None if role == "assistant" else _setup(role, name, text)
            )
        return
    bare = {
        key: [block for block in value if block.get("type") != "encrypted_content"]
        if key in ("content", "output") and isinstance(value, list)
        else value
        for key, value in item.items()
        if key not in UNSAID_FIELDS and not (key == "encrypted_content" and kind not in COMPACTIONS)
    }
    if item.get("output") and not bare["output"]:
        bare["output"] = LEFT_OUT
    yield _Part((kind, "", bare))


def _explained(part: _Part, omitted: frozenset[str]) -> bool:
    kind, _, value = part.said
    if kind in OMITTED_ITEMS:
        return OMITTED_ITEMS[kind] in omitted
    if kind == "message":
        return part.setup in omitted
    if kind in COMPACTIONS:
        return not value.get("encrypted_content") or ENCRYPTED_COMPACTION in omitted
    if kind == "agent_message":
        return not value["content"] and "encrypted_content" in omitted
    return kind == "compaction_trigger"


def check_replay(source: Iterable[Row], fork: Iterable[Row], omitted: frozenset[str]) -> None:
    """The fork must tell the model all that the source did, save what the result names."""
    said = (part for item in fork for part in _parts(item))
    following = next(said, None)
    for part in (part for item in source for part in _parts(item)):
        if following is not None and part.said == following.said:
            following = next(said, None)
        elif not _explained(part, omitted):
            raise Unsupported(f"The fork would lack a Codex {named(part.said[0])} of the copy")
    if following is not None:
        raise Unsupported(f"The fork would hold a Codex {named(following.said[0])} the copy lacks")


def _label(role: str, kind: str | None, block: Row) -> str | None:
    """The kind under which a part counts as hidden, or None if Codex shows it to the user."""
    unclassified = kind in (None, "unknown")
    if role == "user" and (
        kind in SHOWN_KINDS
        or (unclassified and not marked(str(block.get("text") or ""), CARRIED_MARKERS))
    ):
        return None
    return UNRECOGNIZED if unclassified else named(kind)


def _hidden_in(item: Row) -> Iterator[str]:
    kind = item["type"]
    if kind in COMPACTIONS:
        yield ENCRYPTED_COMPACTION
    elif kind == "agent_message":
        yield kind
    elif kind == "message" and item["role"] != "assistant":
        content = item["content"]
        for name, block in zip(_kinds(item, len(content)), content, strict=True):
            if (label := _label(item["role"], name, block)) is not None:
                yield f"{item['role']}_message:{label}"
    blocks = item.get("content") if kind == "agent_message" else item.get("output")
    if item.get("encrypted_function_args") or (
        isinstance(blocks, list) and any(block["type"] == ENCRYPTED for block in blocks)
    ):
        yield ENCRYPTED


def _hidden(context: Iterable[Annotated]) -> tuple[tuple[str, int], ...]:
    return tuple(
        sorted(Counter(name for value in context for name in _hidden_in(value.item)).items())
    )


def _preview(rows: Iterable[Row]) -> str | None:
    for item in visible(rows):
        if item.get("type") == "UserMessage":
            for part in item.get("content") or ():
                if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                    return str(part["text"])
    return None


def _multi_agent_version(rows: list[Row]) -> str | None:
    """Without it, Codex resumes with the sub-agent tools of its first version."""
    versions = (
        row["payload"].get("multi_agent_version")
        for row in reversed(rows)
        if row["type"] in ("turn_context", "session_meta")
    )
    return next((value for value in versions if isinstance(value, str)), None)


def seen(value: Annotated) -> Row:
    """One part of the model's input without the ID that a fork gives it anew."""
    return {key: item for key, item in value.item.items() if key != "id"}


def replay(rows: list[Row]) -> tuple[Row, ...]:
    return tuple(seen(value) for _, value in _replayed(rows, frozenset()))


def visible(rows: Iterable[Row]) -> tuple[Row, ...]:
    """What Codex shows of the session: turns and their items."""
    return tuple(
        {key: value for key, value in payload["item"].items() if key != "id"}
        if payload["type"] == "item_completed"
        else payload
        for row in rows
        if row["type"] == "event_msg" and (payload := row["payload"])["type"] != "token_count"
    )


def read(rows: list[Row], offsets: list[int], source_id: str, destination: Destination) -> History:
    check_joined(rows, offsets, source_id)
    check_end(rows)
    turns = _turns(rows, destination)
    dropped = _unreadable_compactions(rows, turns)
    expanded = frozenset(turns.at[index] for index in dropped)
    carried = [_kept(rows, index, turns, dropped, expanded) for index in range(len(rows))]
    kept = [row for row, _ in carried if row is not None]
    context = _context(rows, turns, dropped)
    usage = _usage(rows, _expanded_size(rows, turns, dropped))
    if usage is not None:
        kept.append({"timestamp": rows[-1].get("timestamp"), "type": "event_msg", "payload": usage})
    return History(
        rows=tuple(kept),
        context=tuple(map(seen, context)),
        visible=visible(kept),
        unfiltered=tuple(value.item for _, value in _replayed(rows, dropped)),
        omitted=tuple(sorted(_all(names for _, names in carried))),
        hidden=_hidden(context),
        preview=_preview(kept),
        multi_agent_version=_multi_agent_version(rows),
    )


def by_message(shown: Iterable[Row]) -> tuple[tuple[Row, ...], ...]:
    """What Codex shows, one group to a message: the turns and tools before it, then itself."""
    groups: list[list[Row]] = [[]]
    for item in shown:
        groups[-1].append(item)
        if item.get("type") in ("UserMessage", "AgentMessage"):
            groups.append([])
    last = groups.pop()
    if groups:
        groups[-1].extend(last)
    return tuple(map(tuple, groups or [last]))


def _renamed(thread_id: str) -> Callable[[Any], str | None]:
    """New item IDs: OpenAI refuses one it paired with reasoning that the request lacks."""
    namespace = UUID(thread_id)

    def rename(value: Any) -> str | None:
        match = ITEM_ID.fullmatch(value) if isinstance(value, str) else None
        return f"{match['prefix']}_{uuid5(namespace, value)}" if match else None

    return rename


def _with_id(item: Row, rename: Callable[[Any], str | None]) -> Row:
    result = {key: value for key, value in item.items() if key != "id"}
    new = rename(item.get("id"))
    return result if new is None else {"type": result.pop("type"), "id": new, **result}


def _with_source(metadata: Row, rename: Callable[[Any], str | None]) -> Row:
    source = metadata.get("retained_source")
    if isinstance(source, dict) and isinstance(origin := source.get("id"), dict):
        new = rename(origin.get("message_id"))
        if new is not None:
            return {**metadata, "retained_source": {**source, "id": {**origin, "message_id": new}}}
    return {key: value for key, value in metadata.items() if key != "retained_source"}


def _items(row: Row) -> list[Row]:
    if row["type"] == "response_item":
        return [row["payload"]]
    return row["payload"]["replacement_history"] if row["type"] == "compacted" else []


def _item_ids(rows: Iterable[Row]) -> frozenset[str]:
    ids = (item.get("id") for row in rows for item in _items(row))
    return frozenset(value for value in ids if isinstance(value, str))


def written(history: History, header: Row) -> list[Row]:
    """The fork's rows under its own identity."""
    thread_id = header["id"]
    rename = _renamed(thread_id)
    known = _item_ids(history.rows)
    result: list[Row] = [
        {
            "timestamp": header["timestamp"],
            "ordinal": 0,
            "type": "session_meta",
            "payload": header,
        }
    ]
    for ordinal, kept in enumerate(history.rows, 1):
        payload = kept["payload"]
        row: Row = {"timestamp": kept["timestamp"], "ordinal": ordinal, **kept}
        if row["type"] == "response_item":
            row["payload"] = _with_id(payload, rename)
            if "metadata" in kept:
                row["metadata"] = _with_source(kept["metadata"], rename)
        elif row["type"] == "compacted":
            row["payload"] = {
                **payload,
                "replacement_history": [
                    _with_id(item, rename) for item in payload["replacement_history"]
                ],
                "replacement_history_metadata": [
                    _with_source(item, rename) for item in payload["replacement_history_metadata"]
                ],
            }
        elif payload.get("type") == "item_completed":
            item = payload["item"]
            if item.get("id") in known and rename(item["id"]) is not None:
                item = {**item, "id": rename(item["id"])}
            row["payload"] = {**payload, "thread_id": thread_id, "item": item}
        result.append(row)
    return result
