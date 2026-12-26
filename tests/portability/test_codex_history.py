from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ringleader.portability import codex_history
from ringleader.portability.codex_history import (
    Destination,
    ForeignIdentity,
    History,
    Unfinished,
    Unsupported,
)
from ringleader.portability.native import jsonl, records

type Row = dict[str, Any]
type Rows = list[Row]

FIXTURE = Path(__file__).parents[1] / "fixtures" / "codex-0.179.0-ordinary.jsonl"
SOURCE_ID = "01a2b1fb-c2a9-73d3-ac54-6cd9713db1bb"
PARENT_ID = "01a2b1fb-0000-7000-8000-000000000001"
FORK_ID = "6e4ad1f3-37c3-4f4a-af73-aa7f8e98f891"
HERE = Destination("smoke", "ringleader-recorded-model")
OTHER_MODEL = Destination("smoke", "another-model")
OTHER_PROVIDER = Destination("elsewhere", "ringleader-recorded-model")
SUMMARY = "Another language model"
PNG = "data:image/png;base64,iVBORw0KGgo="
PASSTHROUGH = codex_history.PASSTHROUGH


def fixture() -> Rows:
    return records(FIXTURE.read_bytes())


def sealed(rows: Rows) -> bytes:
    """The rows numbered from zero, with each later file's base set to where it now begins."""
    lines: list[bytes] = []
    start = 0
    for ordinal, original in enumerate(rows):
        row = {**original, "ordinal": ordinal}
        if row["type"] == "session_meta":
            here = sum(map(len, lines))
            if base := row["payload"].get("history_base"):
                moved = {**base, "end_ordinal_exclusive": ordinal, "end_byte_offset": here - start}
                row["payload"] = {**row["payload"], "history_base": moved}
            start = here
        lines.append(jsonl([row]))
    return b"".join(lines)


def read(data: bytes | Rows, destination: Destination = HERE) -> History:
    rows, offsets = codex_history.parse(data if isinstance(data, bytes) else sealed(data))
    return codex_history.read(rows, offsets, SOURCE_ID, destination)


def said(item: Row) -> Row:
    return {key: value for key, value in item.items() if key not in ("id", PASSTHROUGH)}


def event(kind: str, **fields: Any) -> Row:
    return {"timestamp": "", "type": "event_msg", "payload": {"type": kind, **fields}}


def item(kind: str, **fields: Any) -> Row:
    return {"timestamp": "", "type": "response_item", "payload": {"type": kind, **fields}}


def spoken(role: str, *parts: tuple[str, str | None]) -> Row:
    kinds = [kind for _, kind in parts]
    content = [{"type": "input_text", "text": text} for text, _ in parts]
    metadata = {PASSTHROUGH: {"content_item_kinds": kinds}} if None not in kinds else {}
    return item("message", role=role, content=content, **metadata)


def last_answer(rows: Rows) -> int:
    return max(index for index, row in enumerate(rows) if row["payload"].get("role") == "assistant")


def inside(*added: Row) -> Rows:
    """The session with rows added before the last answer of its last turn."""
    rows = fixture()
    end = last_answer(rows)
    return [*rows[:end], *added, *rows[end:]]


def added_context(rows: Rows, destination: Destination = HERE) -> list[Row]:
    before = [said(value) for value in read(fixture(), destination).context]
    context = list(read(rows, destination).context)
    assert [said(value) for value in context[: len(before) - 1]] == before[:-1]
    return [said(value) for value in context[len(before) - 1 : -1]]


def written(history: History) -> Rows:
    return codex_history.written(history, {"id": FORK_ID, "timestamp": "now"})


def test_a_working_session_keeps_what_the_model_sees() -> None:
    history = read(FIXTURE.read_bytes())
    said = [
        value["content"][0]["text"] if value["type"] == "message" else value["type"]
        for value in history.context
    ]
    assert said[3].startswith(SUMMARY)
    assert [*said[:3], *said[4:]] == [
        "SYNTHETIC_FIRST_QUESTION",
        "SYNTHETIC_SECOND_QUESTION TOOL",
        "SYNTHETIC_THIRD_QUESTION",
        "SYNTHETIC_FOURTH_QUESTION TOOL",
        "function_call",
        "function_call",
        "function_call_output",
        "function_call_output",
        "SYNTHETIC_TOOL_ANSWER",
    ]
    assert history.omitted == (
        "base_instructions",
        "harness_context",
        "reasoning",
        "review_records",
        "thread_settings",
        "token_usage",
        "turn_context",
        "world_state",
    )
    assert history.hidden == (("user_message:compaction.summary", 1),)
    assert history.preview == "SYNTHETIC_FIRST_QUESTION"
    assert history.multi_agent_version == "v1"
    shown = json.dumps(history.visible)
    assert shown.count('"ContextCompaction"') == 1
    assert shown.count('"UserMessage"') == 4
    assert shown.count('"CommandExecution"') == 2
    assert "ANSWER TO SYNTHETIC_FIRST_QUESTION" in shown


def test_the_fork_is_one_numbered_file_with_its_own_identity() -> None:
    rows = written(read(FIXTURE.read_bytes()))
    assert [row["ordinal"] for row in rows] == list(range(len(rows)))
    assert [row["type"] for row in rows].count("session_meta") == 1
    text = json.dumps(rows)
    assert SOURCE_ID not in text
    assert "SOURCE_ONLY" not in text
    completed = [row["payload"] for row in rows if row["payload"].get("type") == "item_completed"]
    assert {payload["thread_id"] for payload in completed} == {FORK_ID}


def test_item_ids_change_together_and_stay_the_same_on_a_repeat() -> None:
    source, history = fixture(), read(FIXTURE.read_bytes())
    rows = written(history)
    old = {row["payload"]["id"] for row in source if row["type"] == "response_item"}
    new = {row["payload"]["id"] for row in rows if row["type"] == "response_item"}
    assert len(new) == len([row for row in rows if row["type"] == "response_item"])
    assert not old & new
    assert {value.partition("_")[0] for value in new} == {"msg", "fc", "fco"}
    answers = [
        row["payload"]["item"]["id"]
        for row in rows
        if row["payload"].get("item", {}).get("type") == "AgentMessage"
    ]
    assert set(answers) <= new
    [compacted] = [row["payload"] for row in rows if row["type"] == "compacted"]
    kept = {value["id"] for value in compacted["replacement_history"]}
    beside = [row["metadata"] for row in rows if "metadata" in row]
    for metadata, known in (
        (beside, new),
        (compacted["replacement_history_metadata"], kept),
    ):
        retained = {
            value["retained_source"]["id"]["message_id"]
            for value in metadata
            if "retained_source" in value
        }
        assert retained
        assert retained <= known
    assert written(history) == rows


def test_a_compaction_keeps_its_window_and_drops_setup() -> None:
    [compacted] = [row["payload"] for row in written(read(fixture())) if row["type"] == "compacted"]
    assert set(compacted) == {
        "message",
        "replacement_history",
        "replacement_history_metadata",
        "window_number",
    }
    assert compacted["window_number"] == 1
    assert len(compacted["replacement_history"]) == len(compacted["replacement_history_metadata"])
    assert [value["role"] for value in compacted["replacement_history"]] == ["user"] * 4


CARRIED: dict[str, Row] = {
    "namespaced call": item(
        "function_call", name="spawn", namespace="collaboration", arguments="{}", call_id="c1"
    ),
    "structured result": item(
        "function_call_output",
        call_id="c1",
        output=[
            {"type": "input_text", "text": "é 雪 \u2028"},
            {"type": "input_image", "image_url": PNG, "detail": "original"},
        ],
    ),
    "free call": item(
        "custom_tool_call", name="exec", input="*** x", call_id="c2", status="completed"
    ),
    "free result": item("custom_tool_call_output", call_id="c2", name="exec", output="text"),
    "shell": item(
        "local_shell_call",
        call_id="c3",
        status="completed",
        action={"type": "exec", "command": ["ls"]},
    ),
    "tool search": item(
        "tool_search_call", call_id="c4", execution="client", arguments={"query": "x"}
    ),
    "tool search result": item(
        "tool_search_output", call_id="c4", status="completed", execution="client", tools=[{}]
    ),
    "web search": item(
        "web_search_call", status="completed", action={"type": "search", "query": "x"}
    ),
    "picture": item("image_generation_call", status="completed", result="aGk="),
    "sub-agent": item(
        "agent_message",
        author="/root/a",
        recipient="/root",
        content=[{"type": "input_text", "text": "done"}],
    ),
    "aborted turn": spoken("user", ("<turn_aborted>\nx\n</turn_aborted>", "generic.turn_aborted")),
    "comment": item(
        "message",
        role="assistant",
        phase="commentary",
        content=[{"type": "output_text", "text": "on it"}],
    ),
    "older compaction mark": item("context_compaction"),
}


@pytest.mark.parametrize("name", CARRIED)
def test_a_model_item_is_carried_as_it_is(name: str) -> None:
    row = {**CARRIED[name], "payload": {**CARRIED[name]["payload"], "id": "x_1"}}
    history = read(inside(row))
    assert added_context(inside(row)) == [said(row["payload"])]
    assert any(
        said(value["payload"]) == said(row["payload"]) and value["payload"]["id"] != "x_1"
        for value in written(history)
    )


@pytest.mark.parametrize(
    ("row", "name"),
    [
        (item("reasoning", summary=[], encrypted_content="SECRET"), "reasoning"),
        (item("additional_tools", role="developer", tools=[{"SECRET": 1}]), "tool_declarations"),
        (item("configuration_update", reasoning={"effort": "SECRET"}), "reasoning_effort"),
        (spoken("developer", ("SECRET", "permissions.instructions")), "harness_context"),
        (spoken("developer", ("SECRET", "model.base_instructions")), "base_instructions"),
        (spoken("developer", ("SECRET", None)), "unrecognized_context"),
        (spoken("developer", ("SECRET", "unknown")), "unrecognized_context"),
        (spoken("developer", ("SECRET", "something.new")), "unrecognized_context"),
        (spoken("user", ("SECRET", "agents_md.instructions")), "harness_context"),
        (
            spoken("user", ("<environment_context>SECRET</environment_context>", None)),
            "harness_context",
        ),
        ({"type": "world_state", "payload": {"SECRET": 1}}, "world_state"),
        ({"type": "dynamic_tools_updated", "payload": {"SECRET": 1}}, "dynamic_tools"),
        ({"type": "retained_context", "payload": {"SECRET": 1}}, "review_records"),
        ({"type": "something_new", "payload": {"SECRET": 1}}, "unrecognized_records"),
        (event("something_new", SECRET=1), "unrecognized_records"),
        (event("raw_response_completed", SECRET=1), "response_records"),
        (
            {
                "type": "compacted",
                "payload": {
                    "message": "",
                    "replacement_history": [],
                    "window_number": 9,
                    "guardian_history": {"SECRET": 1},
                },
            },
            "review_records",
        ),
        (
            {**spoken("user", ("kept", "user.text")), "metadata": {"something_new": "SECRET"}},
            "unrecognized_records",
        ),
        (event("thread_goal_updated", SECRET=1), "goal_state"),
        (
            event("item_completed", item={"type": "Something", "x": "SECRET"}),
            "unrecognized_records",
        ),
        (event("item_completed", item={"type": "Reasoning", "x": "SECRET"}), "reasoning"),
    ],
)
def test_what_is_left_out_is_named(row: Row, name: str) -> None:
    plain = [
        _without_setup(value)
        for value in fixture()
        if name not in _names(value)
        and (value["type"] in KEPT_ROWS or value["type"] != row["type"])
    ]
    end = last_answer(plain)
    history = read([*plain[:end], row, *plain[end:]])
    assert name in history.omitted
    assert name not in read(plain).omitted
    assert "SECRET" not in json.dumps(written(history))


KEPT_ROWS = ("session_meta", "response_item", "event_msg", "compacted")


def _without_setup(row: Row) -> Row:
    """A header or a compaction of the fixture without the parts that a fork leaves out."""
    payload = row["payload"]
    if row["type"] == "session_meta":
        kept = {key: value for key, value in payload.items() if key != "base_instructions"}
        return {**row, "payload": kept}
    if row["type"] == "compacted":
        said = [
            value
            for value in payload["replacement_history"]
            if value["role"] == "user" and "SOURCE_ONLY" not in json.dumps(value)
        ]
        changed = {
            "replacement_history": said,
            "replacement_history_metadata": None,
            "retained_context": None,
        }
        return {**row, "payload": {**payload, **changed}}
    return row


def _names(row: Row) -> set[str]:
    """The names under which a fork leaves out a row of the fixture, or a part of it."""
    if "SOURCE_ONLY" in json.dumps(row["payload"].get("content")):
        return {"harness_context", "base_instructions"}
    is_reasoning = row["payload"].get("type") == "reasoning" or (
        row["payload"].get("item", {}).get("type") == "Reasoning"
    )
    return {"reasoning"} if is_reasoning else set()


@pytest.mark.parametrize(
    "kind",
    [
        "hooks.additional_context",
        "shell.user_command",
        "skills.selected_skill_instructions",
        "multi_agent.inter_agent_completion_message",
        "user.goal",
    ],
)
@pytest.mark.parametrize("role", ["developer", "user"])
def test_context_that_belongs_to_the_conversation_is_carried_and_counted(
    role: str, kind: str
) -> None:
    rows = inside(spoken(role, ("setup", "permissions.instructions"), ("kept", kind)))
    [value] = added_context(rows)
    assert value["content"] == [{"type": "input_text", "text": "kept"}]
    assert (f"{role}_message:{kind}", 1) in read(rows).hidden
    [carried] = [
        row["payload"]
        for row in written(read(rows))
        if '"kept"' in json.dumps(row["payload"]) and row["type"] == "response_item"
    ]
    assert carried[PASSTHROUGH]["content_item_kinds"] == [kind]


@pytest.mark.parametrize(
    ("text", "kind", "count"),
    [
        ("kept", "SRC odd kind", 1),
        ("<subagent_notification>kept</subagent_notification>", None, 1),
        ("<subagent_notification>kept</subagent_notification>", "unknown", 1),
        ("kept", None, None),
        ("kept", "unknown", None),
        ("kept", "user.text", None),
    ],
)
def test_a_user_part_that_codex_does_not_show_counts_as_hidden(
    text: str, kind: str | None, count: int | None
) -> None:
    rows = inside(spoken("user", (text, kind)))
    assert added_context(rows)[0]["content"][0]["text"] == text
    hidden = dict(read(rows).hidden)
    assert hidden.get("user_message:unrecognized") == count
    assert "SRC" not in json.dumps(read(rows).hidden)


def test_the_encrypted_replay_of_plain_text_is_dropped() -> None:
    call = item("custom_tool_call", name="exec", input="x", call_id="c", encrypted_content="SECRET")
    assert added_context(inside(call)) == [
        {"type": "custom_tool_call", "name": "exec", "input": "x", "call_id": "c"}
    ]


SECRET_PART = {"type": "encrypted_content", "encrypted_content": "SECRET"}
ENCRYPTED_ITEMS = [
    item(
        "agent_message",
        author="a",
        recipient="b",
        content=[{"type": "input_text", "text": "header"}, SECRET_PART],
    ),
    item(
        "function_call",
        name="n",
        arguments="{}",
        call_id="c",
        encrypted_function_args=["message"],
    ),
    item("function_call_output", call_id="c", output=[SECRET_PART]),
]


def _encrypted_rows() -> Rows:
    return inside(*ENCRYPTED_ITEMS)


@pytest.mark.parametrize("row", ENCRYPTED_ITEMS, ids=lambda row: row["payload"]["type"])
def test_each_encrypted_part_that_is_left_out_is_named(row: Row) -> None:
    assert "encrypted_content" not in read(inside(row)).omitted
    assert "encrypted_content" in read(inside(row), OTHER_MODEL).omitted


def test_encrypted_parts_stay_with_the_model_that_wrote_them() -> None:
    history = read(_encrypted_rows())
    message, call, result = history.context[-4:-1]
    assert [part["type"] for part in message["content"]] == ["input_text", "encrypted_content"]
    assert call["encrypted_function_args"] == ["message"]
    assert result["output"] == [{"type": "encrypted_content", "encrypted_content": "SECRET"}]
    assert dict(history.hidden)["encrypted_content"] == 3
    assert "encrypted_content" not in history.omitted


@pytest.mark.parametrize("destination", [OTHER_MODEL, OTHER_PROVIDER])
def test_encrypted_parts_are_left_out_elsewhere(destination: Destination) -> None:
    history = read(_encrypted_rows(), destination)
    message, call, result = history.context[-4:-1]
    assert message["content"] == [{"type": "input_text", "text": "header"}]
    assert "encrypted_function_args" not in call
    assert result["output"] == codex_history.LEFT_OUT
    assert "encrypted_content" in history.omitted
    assert "encrypted_content" not in dict(history.hidden)
    assert "SECRET" not in json.dumps(written(history))


@pytest.mark.parametrize("destination", [HERE, OTHER_MODEL])
def test_a_message_with_an_encrypted_part_is_refused(destination: Destination) -> None:
    secret = {"type": "encrypted_content", "encrypted_content": "SRC"}
    with pytest.raises(Unsupported, match="Unknown Codex content block encrypted_content"):
        read(inside(item("message", role="user", content=[secret])), destination)


def test_a_sub_agent_message_that_is_only_encrypted_goes_as_a_whole() -> None:
    secret = {"type": "encrypted_content", "encrypted_content": "SECRET"}
    rows = inside(item("agent_message", author="a", recipient="b", content=[secret]))
    assert len(added_context(rows)) == 1
    assert added_context(rows, OTHER_MODEL) == []
    history = read(rows, OTHER_MODEL)
    assert "encrypted_content" in history.omitted
    fork = codex_history.replay(written(history))
    codex_history.check_replay(history.unfiltered, fork, frozenset(history.omitted))
    with pytest.raises(Unsupported, match="would lack a Codex agent_message"):
        unnamed = frozenset(history.omitted) - {"encrypted_content"}
        codex_history.check_replay(history.unfiltered, fork, unnamed)


def test_an_item_that_a_compaction_kept_belongs_to_the_model_of_its_own_turn() -> None:
    rows = fixture()
    turns = [row["payload"] for row in rows if row["type"] == "turn_context"]
    [compacted] = [row["payload"] for row in rows if row["type"] == "compacted"]
    secret = {"type": "encrypted_content", "encrypted_content": "SECRET"}
    text = {"type": "input_text", "text": "header"}
    compacted["replacement_history"][0] = {
        "type": "agent_message",
        "author": "a",
        "recipient": "b",
        "content": [text, secret],
        PASSTHROUGH: {"turn_id": turns[0]["turn_id"]},
    }
    assert read(rows).context[0]["content"] == [text, secret]
    for row in rows:
        if row["payload"].get("turn_id") == turns[0]["turn_id"] and "model" in row["payload"]:
            row["payload"]["model"] = "the-model-before"
    history = read(rows)
    assert history.context[0]["content"] == [text]
    assert "encrypted_content" in history.omitted


def test_an_item_of_the_destinations_model_stays_in_a_compaction_by_another() -> None:
    rows = fixture()
    turns = [row["payload"] for row in rows if row["type"] == "turn_context"]
    [index] = [index for index, row in enumerate(rows) if row["type"] == "compacted"]
    compacted = rows[index]["payload"]
    started = [
        row["payload"]["turn_id"]
        for row in rows[:index]
        if row["payload"].get("type") == "task_started"
    ]
    kept = item("agent_message", author="a", recipient="b", content=[SECRET_PART])["payload"]
    compacted["replacement_history"][0] = {**kept, PASSTHROUGH: {"turn_id": turns[0]["turn_id"]}}
    for row in rows:
        if row["payload"].get("turn_id") == started[-1] and "model" in row["payload"]:
            row["payload"]["model"] = "another-model"
    assert read(rows).context[0]["content"] == [SECRET_PART]


def _encrypted_compaction(rows: Rows) -> Rows:
    [compacted] = [row for row in rows if row["type"] == "compacted"]
    compacted["payload"]["replacement_history"][-1] = {
        "type": "compaction",
        "id": "cmp_1",
        "encrypted_content": "SECRET",
    }
    return rows


def test_an_encrypted_compaction_stays_with_the_model_that_wrote_it() -> None:
    history = read(_encrypted_compaction(fixture()))
    assert {"type": "compaction", "encrypted_content": "SECRET"} in history.context
    assert dict(history.hidden)["encrypted_compaction"] == 1
    assert "encrypted_compaction" not in history.omitted


@pytest.mark.parametrize("kind", ["compaction", "context_compaction"])
def test_a_compaction_item_beside_its_history_needs_the_same_model(kind: str) -> None:
    rows = inside(item(kind, encrypted_content="SECRET"))
    assert added_context(rows) == [{"type": kind, "encrypted_content": "SECRET"}]
    assert added_context(rows, OTHER_MODEL) == []
    history = read(rows, OTHER_MODEL)
    assert "encrypted_compaction" in history.omitted
    assert "SECRET" not in json.dumps(written(history))


def _other_turn_model(rows: Rows) -> Rows:
    index = next(index for index, row in enumerate(rows) if row["type"] == "compacted")
    context = next(row for row in rows[index:] if row["type"] == "turn_context")
    context["payload"]["model"] = "the-model-of-that-turn"
    return rows


def _switched_provider(rows: Rows) -> Rows:
    index = next(index for index, row in enumerate(rows) if row["type"] == "compacted")
    start = max(
        position
        for position, row in enumerate(rows[:index])
        if row["payload"].get("type") == "task_started"
    )
    switch = event("thread_settings_applied", thread_settings={"model_provider_id": "elsewhere"})
    return [*rows[:start], switch, *rows[start:]]


def _no_turn_model(rows: Rows) -> Rows:
    index = next(index for index, row in enumerate(rows) if row["type"] == "compacted")
    context = next(row for row in rows[index:] if row["type"] == "turn_context")
    turn = context["payload"]["turn_id"]
    return [
        row
        for row in rows
        if row["type"] not in ("turn_context", "token_usage_record")
        or row["payload"].get("turn_id") != turn
    ]


@pytest.mark.parametrize(
    ("change", "destination"),
    [
        (lambda rows: rows, OTHER_MODEL),
        (lambda rows: rows, OTHER_PROVIDER),
        (_other_turn_model, HERE),
        (_no_turn_model, HERE),
        (_switched_provider, HERE),
    ],
    ids=[
        "other-model",
        "other-provider",
        "written-by-another-model",
        "unknown-model",
        "switched-provider",
    ],
)
def test_an_unreadable_compaction_gives_way_to_what_it_replaced(
    change: Callable[[Rows], Rows], destination: Destination
) -> None:
    source = _encrypted_compaction(fixture())
    for row in source:
        if row["payload"].get("type") == "token_count":
            row["payload"]["info"]["last_token_usage"]["total_tokens"] = 250_000
    history = read(change(source), destination)
    text = json.dumps(history.context)
    assert "ANSWER TO SYNTHETIC_FIRST_QUESTION" in text
    assert text.count("SYNTHETIC_FIRST_QUESTION") == 2
    assert "encrypted_compaction" in history.omitted
    rows = written(history)
    assert "SECRET" not in json.dumps(rows)
    assert "compacted" not in [row["type"] for row in rows]
    assert "ContextCompaction" not in json.dumps(rows)
    usage = rows[-1]["payload"]["info"]["last_token_usage"]["total_tokens"]
    assert 100 < usage < 5000


def test_a_compaction_after_a_change_of_provider_belongs_to_the_new_one() -> None:
    rows = _encrypted_compaction(_switched_provider(fixture()))
    history = read(rows, OTHER_PROVIDER)
    assert {"type": "compaction", "encrypted_content": "SECRET"} in history.context


def test_settings_without_a_provider_and_a_turn_without_a_model_change_nothing() -> None:
    rows = _encrypted_compaction(fixture())
    [index] = [index for index, row in enumerate(rows) if row["type"] == "compacted"]
    turn = next(
        row["payload"]["turn_id"]
        for row in reversed(rows[:index])
        if row["payload"].get("type") == "task_started"
    )
    settings = event("thread_settings_applied", thread_settings={"model": "x"})
    unnamed = {"type": "token_usage_record", "payload": {"turn_id": turn, "model": None}}
    rows = [*rows[:index], unnamed, settings, *rows[index:]]
    assert {"type": "compaction", "encrypted_content": "SECRET"} in read(rows).context


def _twice_compacted(older: str, newer: str) -> Rows:
    """The session with a second compaction by its last turn, each written by a given model."""
    rows = _encrypted_compaction(fixture())
    [first] = [row for row in rows if row["type"] == "compacted"]
    second = json.loads(json.dumps(first).replace("SECRET", "SECOND"))
    turns = [row["payload"]["turn_id"] for row in rows if row["type"] == "turn_context"]
    models = {turns[-2]: older, turns[-1]: newer}
    for row in rows:
        if "model" in row["payload"] and row["payload"].get("turn_id") in models:
            row["payload"]["model"] = models[row["payload"]["turn_id"]]
    second["payload"]["window_number"] = 2
    end = last_answer(rows)
    return [*rows[:end], second, *rows[end:]]


def test_a_compaction_by_the_model_of_the_turn_before_stays_as_codex_sends_it_on() -> None:
    rows = _encrypted_compaction(fixture())
    [compacted] = [row["payload"] for row in rows if row["type"] == "compacted"]
    compacted["latest_token_usage_record"]["model"] = "the-model-before"
    assert {"type": "compaction", "encrypted_content": "SECRET"} in read(rows).context


def test_a_failed_turn_keeps_the_error_that_tells_codex_which_audio_was_rejected() -> None:
    rows = fixture()
    error = {"message": "bad", "rejected_audio_file_ids": ["file-1"]}
    ends = [row["payload"] for row in rows if row["payload"].get("type") == "task_complete"]
    ends[0]["error"] = error
    assert error in [row["payload"].get("error") for row in written(read(rows))]


@pytest.mark.parametrize(
    ("older", "newer", "read_from", "kept"),
    [
        ("elsewhere", HERE.model, "SECOND", [2]),
        (HERE.model, "elsewhere", "SECRET", [1]),
        ("elsewhere", "elsewhere", None, []),
    ],
)
def test_of_two_compactions_only_the_readable_one_stays(
    older: str, newer: str, read_from: str | None, kept: list[int]
) -> None:
    history = read(_twice_compacted(older, newer))
    encrypted = [
        value["encrypted_content"] for value in history.context if value["type"] == "compaction"
    ]
    assert encrypted == ([read_from] if read_from else [])
    windows = [
        row["payload"]["window_number"] for row in written(history) if row["type"] == "compacted"
    ]
    assert windows == kept
    assert "encrypted_compaction" in history.omitted


def test_a_picture_counts_by_its_tokens_and_not_by_its_bytes() -> None:
    rows = _encrypted_compaction(fixture())
    picture = {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 4_000_000}
    end = last_answer(rows)
    shown = item("function_call_output", call_id="c", output=[picture])
    history = read([*rows[:end], shown, *rows[end:]], OTHER_MODEL)
    usage = written(history)[-1]["payload"]["info"]
    size = usage["last_token_usage"]["total_tokens"]
    assert codex_history.MEDIA_TOKENS < size < 2 * codex_history.MEDIA_TOKENS
    assert usage["model_context_window"] == 258_400


def test_an_unreadable_compaction_is_refused_when_what_it_replaced_is_too_large() -> None:
    rows = _encrypted_compaction(fixture())
    for row in rows:
        if row["payload"].get("type") == "task_started":
            row["payload"]["model_context_window"] = 200
    with pytest.raises(Unsupported, match="do not fit the context window"):
        read(rows, OTHER_MODEL)


def test_an_unreadable_compaction_is_refused_without_what_it_replaced() -> None:
    rows = _encrypted_compaction(fixture())
    index = next(index for index, row in enumerate(rows) if row["type"] == "compacted")
    kept = [
        row
        for position, row in enumerate(rows)
        if position > index or row["type"] != "response_item"
    ]
    with pytest.raises(Unsupported, match="not the messages it replaced"):
        read(kept, OTHER_MODEL)


def test_the_last_request_size_is_kept_for_codex_to_compact_in_time() -> None:
    rows = fixture()
    recorded = [row for row in rows if row["payload"].get("type") == "token_count"]
    for size, row in enumerate(recorded):
        row["payload"]["info"]["last_token_usage"]["total_tokens"] = size
    info = written(read(rows))[-1]["payload"]["info"]
    assert info["last_token_usage"]["total_tokens"] == len(recorded) - 1
    assert info["total_token_usage"]["total_tokens"] == 0


def test_the_sub_agent_version_of_the_last_turn_counts() -> None:
    rows = fixture()
    contexts = [row["payload"] for row in rows if row["type"] == "turn_context"]
    contexts[-1]["multi_agent_version"] = "v3"
    assert read(rows).multi_agent_version == "v3"


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (item("new_item", text="SRC"), "Unknown Codex model item new_item"),
        (item("SRC secret", text="SRC"), "Unknown Codex model item unrecognized"),
        (item("web_search_call", new_field="SRC"), "Unknown field new_field in a Codex web_search"),
        (
            item("function_call_output", call_id="c", output=[{"type": "new_part", "x": "SRC"}]),
            "Unknown Codex content block new_part",
        ),
        (
            item(
                "function_call_output",
                call_id="c",
                output=[{"type": "input_text", "text": "", "new_field": "SRC"}],
            ),
            "Unknown field new_field in a Codex input_text",
        ),
        (
            item("message", role="critic", content=[{"type": "input_text", "text": "SRC"}]),
            "Unknown Codex message role critic",
        ),
        (event("thread_rolled_back", num_turns=1), "takes turns back with a row"),
        (
            {
                "type": "compacted",
                "payload": {
                    "message": "",
                    "replacement_history": [],
                    "window_number": 1,
                    "new_field": "SRC",
                },
            },
            "Unknown field new_field in a Codex compaction",
        ),
        ({"type": "inter_agent_communication", "payload": {"x": "SRC"}}, "inter_agent_communi"),
        ({"type": "realtime_item", "payload": {"x": "SRC"}}, "realtime_item"),
        (
            {"type": "compacted", "payload": {"message": "SRC", "window_number": 1}},
            "compaction does not record what it left",
        ),
        (
            {"type": "compacted", "payload": {"message": "SRC", "replacement_history": []}},
            "compaction does not record what it left",
        ),
    ],
)
def test_what_could_reach_the_model_unseen_is_refused(row: Row, message: str) -> None:
    with pytest.raises(Unsupported, match=message) as caught:
        read(inside(row))
    assert "SRC" not in str(caught.value)


def test_a_file_reference_needs_the_same_model() -> None:
    uploaded = {"type": "input_image", "file_id": "file_1"}
    rows = inside(item("function_call_output", call_id="c", output=[uploaded]))
    assert added_context(rows)[0]["output"] == [uploaded]
    with pytest.raises(Unsupported, match="uploaded file"):
        read(rows, OTHER_MODEL)


def test_an_interrupted_turn_and_an_open_call_stay_as_they_are() -> None:
    rows = fixture()
    start = max(
        index for index, row in enumerate(rows) if row["payload"].get("type") == "task_started"
    )
    open_call = item("custom_tool_call", name="exec", input="x", call_id="open")
    note = spoken("user", ("<turn_aborted>\nx\n</turn_aborted>", "generic.turn_aborted"))
    aborted = [
        event("task_started", turn_id="stopped"),
        open_call,
        note,
        event("turn_aborted", turn_id="stopped", reason="interrupted"),
    ]
    history = read([*rows[:start], *aborted, *rows[start:]])
    values = [said(value) for value in history.context]
    assert said(open_call["payload"]) in values
    assert said(note["payload"]) in values
    assert "open" not in [value.get("call_id") for value in values if "output" in value["type"]]
    assert "turn_aborted" in [value["type"] for value in history.visible if "type" in value]


def _before_end(*added: Row) -> Callable[[Rows], Rows]:
    return lambda rows: [*rows[:-1], *added]


UNFINISHED: dict[str, tuple[Callable[[Rows], Rows], str]] = {
    "running": (lambda rows: rows[:-1], "still running"),
    "next turn": (lambda rows: [*rows, event("task_started", turn_id="next")], "still running"),
    "interrupted": (_before_end(event("turn_aborted", turn_id=None)), "interrupted"),
    "failed": (
        lambda rows: [
            *rows[:-1],
            {**rows[-1], "payload": {**rows[-1]["payload"], "error": {"message": "SRC"}}},
        ],
        "failed",
    ),
    "no turn": (lambda rows: rows[:1], "no completed turn"),
    "rows after the end": (lambda rows: [*rows, spoken("user", ("SRC", None))], "follow its last"),
    "end of no turn": (
        lambda rows: [rows[0], event("task_complete"), event("turn_aborted")],
        "no completed turn",
    ),
}


@pytest.mark.parametrize("name", UNFINISHED)
def test_the_copy_must_end_with_a_completed_turn(name: str) -> None:
    change, problem = UNFINISHED[name]
    with pytest.raises(Unfinished, match=problem) as caught:
        read(change(fixture()))
    assert "SRC" not in str(caught.value)


def test_a_cut_last_row_is_unfinished() -> None:
    with pytest.raises(Unfinished, match="cut off"):
        read(FIXTURE.read_bytes()[:-1])


def test_bookkeeping_may_follow_the_last_turn() -> None:
    settings = event("thread_settings_applied", thread_settings={"model_provider_id": "x"})
    assert read([*fixture(), settings]).context == read(fixture()).context


def test_a_turn_may_carry_the_names_that_older_versions_gave_its_events() -> None:
    text = FIXTURE.read_bytes()
    older = text.replace(b'"task_started"', b'"turn_started"').replace(
        b'"task_complete"', b'"turn_complete"'
    )
    assert older != text
    assert read(records(older)) == read(text)


def test_who_a_message_between_agents_was_for_is_carried_without_a_trace_elsewhere() -> None:
    note = {"type": "inter_agent_communication_metadata", "payload": {"trigger_turn": True}}
    history = read(inside(note, item("compaction_trigger")))
    assert history.context == read(fixture()).context
    assert history.omitted == read(fixture()).omitted
    assert note["payload"] in [row["payload"] for row in written(history)]


def test_metadata_that_only_the_source_needs_goes_without_a_name() -> None:
    row = {
        **spoken("user", ("kept", "user.text")),
        "metadata": {"guardian_sources": ["SECRET"], "client_authored": True},
    }
    history = read(inside(row))
    [kept] = [row["metadata"] for row in written(history) if '"kept"' in json.dumps(row["payload"])]
    assert kept == {"client_authored": True}
    assert history.omitted == read(fixture()).omitted


def _split(rows: Rows) -> int:
    return next(index for index, row in enumerate(rows) if "history_base" in row["payload"])


def _moved(rows: Rows, seam: int) -> bytes:
    rows[seam]["payload"]["history_base"]["end_ordinal_exclusive"] += 1
    return jsonl(rows)


MISFITS: dict[str, tuple[Callable[[Rows, int], bytes], str]] = {
    "other bytes": (
        lambda rows, seam: (
            jsonl(rows[:seam]).replace(b"SYNTHETIC_FIRST_QUESTION", b"SYNTHETIC_LONGER_QUESTION_")
            + jsonl(rows[seam:])
        ),
        "do not fit",
    ),
    "other row number": (_moved, "do not fit"),
    "no older file": (lambda rows, seam: jsonl(rows[seam:]), "lacks the older rollout"),
    "a row too many": (
        lambda rows, seam: jsonl([*rows[:seam], {**rows[seam - 1], "ordinal": seam}, *rows[seam:]]),
        "gap in its row numbers",
    ),
    "a row too few": (
        lambda rows, seam: jsonl([*rows[: seam - 1], *rows[seam:]]),
        "gap in its row numbers",
    ),
}


@pytest.mark.parametrize("name", MISFITS)
def test_a_joined_file_must_begin_where_its_base_ends(name: str) -> None:
    change, problem = MISFITS[name]
    rows = fixture()
    with pytest.raises(Unsupported, match=problem):
        read(change(rows, _split(rows)))


def _native_fork(**header: Any) -> Rows:
    """A session that Codex's own fork made: its history begins in its parent's file."""
    rows = fixture()
    seam = _split(rows)
    text = jsonl(rows[:seam]).replace(SOURCE_ID.encode(), PARENT_ID.encode())
    newer = rows[seam]["payload"]
    newer["history_base"]["thread_id"] = PARENT_ID
    newer.update({"forked_from_id": PARENT_ID, **header})
    return [*records(text), *rows[seam:]]


def test_the_older_part_may_belong_to_the_session_it_was_forked_from() -> None:
    rows = _native_fork()
    assert read(rows).context == read(fixture()).context
    found, _ = codex_history.parse(sealed(rows))
    assert codex_history.threads_in_rows(found) == {SOURCE_ID, PARENT_ID}
    with pytest.raises(Unsupported, match="do not fit"):
        read(_native_fork(forked_from_id=None))


def test_a_row_that_another_session_wrote_names_it() -> None:
    row = event("item_completed", thread_id=PARENT_ID, item={"type": "Plan"})
    assert codex_history.threads_in_rows([*fixture(), row]) == {SOURCE_ID, PARENT_ID}


def test_a_later_file_must_name_the_file_before_it() -> None:
    rows = _native_fork()
    seam = _split(rows)
    third = json.loads(json.dumps(rows[seam]))
    third["payload"]["history_base"]["thread_id"] = SOURCE_ID
    turn = next(
        index
        for index, row in enumerate(rows)
        if index > seam and row["payload"].get("type") == "task_complete"
    )
    assert read([*rows[: turn + 1], third, *rows[turn + 1 :]]).context
    third["payload"]["history_base"]["thread_id"] = PARENT_ID
    with pytest.raises(Unsupported, match="do not fit"):
        read([*rows[: turn + 1], third, *rows[turn + 1 :]])


def test_a_header_inside_a_session_needs_a_base() -> None:
    rows = fixture()
    del rows[_split(rows)]["payload"]["history_base"]
    with pytest.raises(Unsupported, match="history_base is not an object"):
        read(rows)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"source": {"subagent": "review"}}, "sub-agent's own thread"),
        ({"thread_source": "subagent"}, "sub-agent's own thread"),
        ({"thread_source": "guardian_review"}, "sub-agent's own thread"),
        ({"parent_thread_id": PARENT_ID}, "sub-agent's own thread"),
        ({"agent_path": "/root/a"}, "sub-agent's own thread"),
        ({"subagent_history_start_ordinal": 3}, "sub-agent's own thread"),
        ({"history_mode": "legacy"}, "former history format"),
        ({"history_mode": None}, "former history format"),
    ],
)
def test_other_kinds_of_sessions_are_refused(fields: Row, message: str) -> None:
    rows = fixture()
    rows[_split(rows)]["payload"].update(fields)
    with pytest.raises(Unsupported, match=message):
        read(rows)


def test_another_session_is_refused() -> None:
    rows, offsets = codex_history.parse(FIXTURE.read_bytes())
    with pytest.raises(ForeignIdentity):
        codex_history.read(rows, offsets, PARENT_ID, HERE)


def test_the_read_back_finds_every_item_the_writer_lost_or_doubled() -> None:
    history = read(fixture())
    context, omitted = history.context, frozenset(history.omitted)
    codex_history.check_replay(history.unfiltered, context, omitted)
    for index, value in enumerate(context):
        with pytest.raises(Unsupported, match="would lack"):
            codex_history.check_replay(
                history.unfiltered, (*context[:index], *context[index + 1 :]), omitted
            )
        with pytest.raises(Unsupported, match=r"would (hold|lack)"):
            codex_history.check_replay(
                history.unfiltered, (*context[: index + 1], value, *context[index + 1 :]), omitted
            )


def test_the_read_back_accepts_only_setup_that_the_result_names() -> None:
    history = read(fixture())
    with pytest.raises(Unsupported, match="would lack a Codex message"):
        codex_history.check_replay(
            history.unfiltered, history.context, frozenset(history.omitted) - {"harness_context"}
        )


def test_what_codex_shows_is_grouped_by_message() -> None:
    history = read(fixture())
    groups = codex_history.by_message(history.visible)
    assert [row for group in groups for row in group] == list(history.visible)
    assert len(groups) == json.dumps(history.visible).count('Message"')
    assert codex_history.by_message([{"type": "task_started"}]) == (({"type": "task_started"},),)
