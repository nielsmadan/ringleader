"""The rows of a sealed Pi session as Pi would send them, in the forms its ordinary reader accepts."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from .model import PreservationError

Row = dict[str, Any]

FAILED = ("aborted", "error")
COMPLETED = ("stop", "length", "toolUse")
OPENAI_ITEM = re.compile(r"(?P<call>.+)\|(?:fc|ctc)_.*", re.DOTALL)
OMITTED_ROWS = {
    "custom": "extension_state",
    "context_edit": "edited_messages",
    "label": "labels",
    "model_change": "session_settings",
    "session_info": "title",
    "thinking_level_change": "session_settings",
    "usage": "usage_records",
}
ROW_FIELDS = frozenset({"type", "id", "parentId", "timestamp", "ringleader"})
EDITABLE = ("user", "assistant", "toolResult", "custom")
CARRIED_ROWS = {
    "branch_summary": ROW_FIELDS | {"summary"},
    "compaction": ROW_FIELDS | {"summary", "firstKeptEntryId", "systemMessage"},
    "custom_message": ROW_FIELDS | {"customType", "content", "display"},
}
MESSAGE_FIELDS = frozenset({"role", "content", "timestamp"})
CARRIED_MESSAGES = {
    "user": MESSAGE_FIELDS,
    "custom": MESSAGE_FIELDS | {"customType", "display"},
    "assistant": MESSAGE_FIELDS
    | {"api", "provider", "model", "stopReason", "errorMessage", "usage"},
    "toolResult": MESSAGE_FIELDS | {"toolCallId", "toolName", "isError"},
}
CARRIED_BLOCKS = {
    "text": frozenset({"type", "text"}),
    "image": frozenset({"type", "data", "mimeType", "ringleaderName"}),
    "toolCall": frozenset({"type", "id", "name", "arguments"}),
}


def message_of(row: Row) -> Row | None:
    message = row.get("message")
    return message if row.get("type") == "message" and isinstance(message, dict) else None


def _role(row: Row) -> Any:
    message = message_of(row)
    return message.get("role") if message is not None else None


def _blocks(message: Row, kind: str) -> list[Row]:
    content = message.get("content")
    return (
        [block for block in content if isinstance(block, dict) and block.get("type") == kind]
        if isinstance(content, list)
        else []
    )


def _failed(row: Row) -> bool:
    message = message_of(row)
    return (
        message is not None
        and message.get("role") == "assistant"
        and message.get("stopReason") in FAILED
    )


def unfinished(path: list[Row]) -> str | None:
    """What keeps the branch from ending with a completed answer, or None."""
    message = message_of(path[-1])
    if message is None or message.get("role") != "assistant":
        return "its last row is not an answer"
    if message.get("stopReason") != "stop":
        return "its last row does not end a turn"
    if not any(str(block.get("text") or "").strip() for block in _blocks(message, "text")):
        return "its last row holds no answer text"
    answered: set[Any] = set()
    for row in reversed(path):
        message, role = message_of(row), _role(row)
        if role == "toolResult" and message is not None:
            answered.add(message.get("toolCallId"))
        elif role == "assistant" and message is not None and not _failed(row):
            if any(block.get("id") not in answered for block in _blocks(message, "toolCall")):
                return "a tool call in its last turn has no result"
        elif role in ("user", "custom", "bashExecution") or row.get("type") in CARRIED_ROWS:
            break
    return None


def _bash_text(message: Row) -> str:
    """Pi's own bashExecutionToText."""
    command, output, code = message["command"], message.get("output"), message.get("exitCode")
    if not isinstance(command, str) or not isinstance(output, str | None):
        raise PreservationError("Invalid Pi bashExecution")
    text = f"Ran `{command}`\n" + (f"```\n{output}\n```" if output else "(no output)")
    if message.get("cancelled"):
        text += "\n\n(command cancelled)"
    elif code is not None and code != 0:
        text += f"\n\nCommand exited with code {code}"
    if message.get("truncated"):
        note = "Output truncated"
        if message.get("fullOutputPath"):
            note += f". Full output: {message['fullOutputPath']}"
        elif message.get("fullOutputError"):
            note += f". Could not save the full output: {message['fullOutputError']}"
        text += f"\n\n[{note}]"
    return text


def _superseded(path: list[Row]) -> set[str]:
    """Compactions inside a later one's kept range, which Pi leaves out of the context."""
    positions = {row["id"]: index for index, row in enumerate(path)}
    return {
        row["id"]
        for index, later in enumerate(path)
        if later.get("type") == "compaction"
        for row in path[positions.get(later.get("firstKeptEntryId"), index) : index]
        if row.get("type") == "compaction"
    }


def _call_ids(path: list[Row]) -> dict[str, dict[str, str]]:
    """New tool call IDs by row: distinct, and without OpenAI's item ID.

    OpenAI refuses an item ID that it paired with a reasoning item the request does not hold.
    """
    renamed: dict[str, dict[str, str]] = {}
    latest: dict[str, str] = {}
    used: set[str] = set()
    for row in path:
        message = message_of(row)
        if message is None:
            continue
        if message.get("role") == "assistant":
            names: dict[str, str] = {}
            for index, block in enumerate(_blocks(message, "toolCall")):
                original = block.get("id")
                if not isinstance(original, str) or original in names:
                    raise PreservationError("Missing or repeated Pi tool call ID")
                item = OPENAI_ITEM.fullmatch(original)
                short = item["call"] if item else original
                names[original] = f"call_{row['id']}_{index}" if short in used else short
                used.add(names[original])
            renamed[row["id"]] = names
            latest |= names
        elif message.get("role") == "toolResult" and isinstance(message.get("toolCallId"), str):
            original = str(message["toolCallId"])
            renamed[row["id"]] = {original: latest.get(original, original)}
    return renamed


def _with_call_ids(content: Any, names: dict[str, str]) -> Any:
    if not isinstance(content, list):
        return content
    return [
        {**block, "id": names.get(block["id"], block["id"])}
        if isinstance(block, dict) and block.get("type") == "toolCall"
        else block
        for block in content
    ]


def _state(row: Row) -> Row:
    """A row that keeps its place in the chain and is not part of the conversation."""
    return {**{key: row.get(key) for key in ("id", "parentId", "timestamp")}, "type": "custom"}


def _message(row: Row, message: Row, names: dict[str, str]) -> Row:
    role = message.get("role")
    if role == "bashExecution":
        if message.get("excludeFromContext"):
            return _state(row)
        text = {"type": "text", "text": _bash_text(message)}
        changed = {"role": "user", "content": [text], "timestamp": message.get("timestamp")}
    elif role == "assistant":
        changed = {**message, "content": _with_call_ids(message.get("content"), names)}
        if message.get("stopReason") in COMPLETED:
            changed.pop("errorMessage", None)
    elif role == "toolResult":
        call = message.get("toolCallId")
        changed = {
            **message,
            "toolCallId": names.get(call, call) if isinstance(call, str) else call,
        }
    elif role == "custom":
        changed = {**message, "display": True}
    else:
        return row
    return {**row, "message": changed}


def _editable(path: list[Row]) -> dict[str, bool]:
    """Entries whose context an edit can change, and whether Pi also accepts new content for them."""
    summaries = [row["id"] for row in path if row.get("type") == "compaction"]
    messages = {
        row["id"]: message.get("role") in EDITABLE
        for row in path
        if (message := message_of(row)) is not None
        and message.get("role") in (*EDITABLE, "bashExecution")
        and not message.get("excludeFromContext")
    }
    others = {
        row["id"]: row["type"] == "custom_message"
        for row in path
        if row.get("type") in ("custom_message", "branch_summary") or row["id"] in summaries[-1:]
    }
    return messages | others


def _overridden(path: list[Row]) -> set[str]:
    """Edits that a later edit of the same entry replaces."""
    edits = [row for row in path if row.get("type") == "context_edit"]
    last = {str(row.get("targetId")): row["id"] for row in edits}
    return {row["id"] for row in edits} - set(last.values())


def _edit(row: Row, editable: dict[str, bool], calls: dict[str, dict[str, str]]) -> Row:
    target, replacement = row.get("targetId"), row.get("replacement")
    if not isinstance(target, str) or target not in editable:
        return _state(row)
    if not isinstance(replacement, dict) or "content" not in replacement:
        return row
    if not editable[target]:
        return _state(row)
    content = _with_call_ids(replacement["content"], calls.get(target, {}))
    return {**row, "replacement": {**replacement, "content": content}}


def readable(path: list[Row]) -> list[Row]:
    """The branch for Pi's ordinary reader; it takes hidden messages out of the history, so all
    of them are shown here and the writer hides them again."""
    calls, editable = _call_ids(path), _editable(path)
    without_effect = _superseded(path) | _overridden(path)

    def change(row: Row) -> Row:
        message = message_of(row)
        if message is not None:
            return _message(row, message, calls.get(row["id"], {}))
        kind = row.get("type")
        if row["id"] in without_effect:
            return _state(row)
        if kind == "context_edit":
            return _edit(row, editable, calls)
        return {**row, "display": True} if kind == "custom_message" else row

    return [
        {key: value for key, value in change(row).items() if key != "ringleader"} for row in path
    ]


def _block_details(message: Row) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        set(block) - CARRIED_BLOCKS.get(block.get("type", ""), frozenset(block))
        for block in content
        if isinstance(block, dict)
    )


def _omitted_message(row: Row, message: Row) -> Iterator[str]:
    role = message.get("role")
    if role == "system":
        yield "system_prompt"
        return
    if role == "bashExecution":
        if message.get("excludeFromContext"):
            yield "excluded_commands"
        return
    if any(_blocks(message, kind) for kind in ("thinking", "redacted_thinking")):
        yield "reasoning"
    if _failed(row):
        yield "failed_turns"
    elif message.get("errorMessage"):
        yield "error_details"
    if message.get("usage"):
        yield "usage_records"
    if not isinstance(role, str):
        return
    if set(message) - CARRIED_MESSAGES.get(role, frozenset(message)) or _block_details(message):
        yield "message_details"


def _omitted_row(row: Row) -> Iterator[str]:
    message, kind = message_of(row), row.get("type", "")
    if message is not None:
        yield from _omitted_message(row, message)
    elif kind in OMITTED_ROWS:
        yield OMITTED_ROWS[kind]
    elif set(row) - CARRIED_ROWS.get(kind, frozenset(row)):
        yield "message_details"
    if row.get("systemMessage"):
        yield "system_prompt"


def omitted(header: Row, rows: list[Row], path: list[Row]) -> set[str]:
    names = {name for row in path for name in _omitted_row(row)}
    if len(rows) > len(path):
        names.add("other_branches")
    if _superseded(path):
        names.add("superseded_summaries")
    if header.get("parentSession"):
        names.add("session_records")
    return names


def custom_type(row: Row) -> str | None:
    custom = row if row.get("type") == "custom_message" else message_of(row) or {}
    is_custom = row.get("type") == "custom_message" or custom.get("role") == "custom"
    kind = custom.get("customType")
    return kind if is_custom and isinstance(kind, str) else None


def is_shown(row: Row) -> bool:
    return bool((row if row.get("type") == "custom_message" else row["message"]).get("display"))
