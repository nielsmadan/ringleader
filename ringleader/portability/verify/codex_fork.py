from __future__ import annotations

import json
import queue
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import codex_checkpoint
from ..checkpoint import CheckpointRefusal, CheckpointRequest, executable_identity
from ..operations import digest
from ..verification import (
    HARNESS_VERSION,
    TIERS,
    VerificationRecord,
    harness_inputs,
    record_verified,
)
from .codex_client import Client, client, initialize
from .common import Capture, Reply, VerificationFailed, require, require_equal, serve

AGENT = "codex"
PROVIDER = "smoke"
MODEL = "ringleader-recorded-model"
REASONING = "FORK_REASONING"
WITHDRAWN = "FORK_WITHDRAWN"
AFTER_CUT = "FORK_AFTER_CUT"
SOURCE_BASE = "FORK_SOURCE_BASE"
SOURCE_RULE = "FORK_SOURCE_RULE"
SOURCE_ROLE = "FORK_SOURCE_ROLE"
CHILD_RULE = "FORK_CHILD_RULE"
CHILD_ROLE = "FORK_CHILD_ROLE"
OUTPUT = "FORK_OUTPUT"
USE_TOOL = "TOOL"
TOOL_ANSWER = "FORK_TOOL_ANSWER"
TOOLS_VERSION = "v2"
SETUP_STARTS = ("# AGENTS.md instructions", "<environment_context>")
Item = dict[str, Any]


def _answer(text: str) -> Item:
    return {
        "type": "message",
        "role": "assistant",
        "id": f"msg_{uuid4().hex}",
        "content": [{"type": "output_text", "text": text}],
    }


def _calls() -> list[Item]:
    key = uuid4().hex
    return [
        {
            "type": "reasoning",
            "id": f"rs_{key}",
            "summary": [{"type": "summary_text", "text": REASONING}],
            "encrypted_content": f"{REASONING}_ENCRYPTED",
        },
        {
            "type": "function_call",
            "id": f"fc_{key}",
            "call_id": f"call_{key}",
            "name": "exec_command",
            "arguments": json.dumps({"cmd": f"echo {OUTPUT}"}),
        },
        {
            "type": "function_call",
            "id": f"fc_{key}_other",
            "call_id": f"call_{key}_other",
            "name": "fork_check_unknown",
            "arguments": "{}",
        },
    ]


def _stream(items: list[Item]) -> bytes:
    response = {"id": f"resp_{uuid4().hex}"}
    usage = {"input_tokens": 1000, "output_tokens": 1, "total_tokens": 1001}
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": response},
        *({"type": "response.output_item.done", "item": item} for item in items),
        {"type": "response.completed", "response": {**response, "usage": usage}},
    ]
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


def _respond(body: bytes) -> Reply:
    """A model that calls tools when the question asks for it, and otherwise answers."""
    last = json.loads(body)["input"][-1]
    asked = last["content"][-1].get("text", "") if last["type"] == "message" else None
    if asked is None:
        items = [_answer(TOOL_ANSWER)]
    else:
        items = _calls() if USE_TOOL in asked else [_answer(f"ANSWER TO {asked[:40]}")]
    return 200, "text/event-stream", _stream(items)


def _drain(capture: Capture) -> list[dict[str, Any]]:
    bodies: list[dict[str, Any]] = []
    while True:
        try:
            _, _, body = capture.requests.get_nowait()
        except queue.Empty:
            return bodies
        bodies.append(json.loads(body))


def current_rollout(store: Path, thread: str) -> Path:
    with closing(sqlite3.connect(store / "state_5.sqlite")) as connection:
        row = connection.execute(
            "SELECT rollout_path FROM threads WHERE id=?", (thread,)
        ).fetchone()
    require(row is not None, "Codex lists the source session")
    return Path(row[0])


def _rollout_id(path: Path) -> str:
    return path.name.removesuffix(".jsonl")[-36:]


def joined(store: Path, path: Path) -> bytes:
    """A session's rows from its first file on, joined where each later file says."""
    data = path.read_bytes()
    base = json.loads(data.splitlines()[0])["payload"].get("history_base")
    if base is None:
        return data
    found = [
        item
        for item in (store / "sessions").rglob("*.jsonl")
        if _rollout_id(item) == base["thread_id"]
    ]
    require_equal(len(found), 1, "the older file that a later one names")
    before = joined(store, found[0])
    start = len(before) - found[0].stat().st_size
    return before[: start + base["end_byte_offset"]] + data


def _until(data: bytes, answer: str) -> bytes:
    """The rows up to the end of the last turn that gives an answer."""
    lines = data.splitlines(keepends=True)
    rows = [json.loads(line)["payload"] for line in lines]
    said = [index for index, row in enumerate(rows) if answer in json.dumps(row)]
    ends = [
        index
        for index, row in enumerate(rows)
        if said and index >= said[-1] and row.get("type") == "task_complete"
    ]
    require(ends, f"a completed turn answers {answer}")
    return b"".join(lines[: ends[0] + 1])


def _is_setup(item: Item) -> bool:
    if item["type"] in ("reasoning", "additional_tools"):
        return True
    if item["type"] != "message":
        return False
    texts = [str(block.get("text", "")) for block in item["content"]]
    return item["role"] in ("developer", "system") or any(
        text.startswith(SETUP_STARTS) for text in texts
    )


def conversation(body: dict[str, Any]) -> list[Item]:
    """What the model is sent, without setup, reasoning and the IDs a fork gives anew."""
    return [
        {
            key: value
            for key, value in item.items()
            if key not in ("id", "internal_chat_message_metadata_passthrough")
        }
        for item in body["input"]
        if not _is_setup(item)
    ]


def _tools(body: dict[str, Any]) -> list[Any]:
    declared = [item["tools"] for item in body["input"] if item["type"] == "additional_tools"]
    return [body.get("tools"), declared[-1] if declared else None]


@dataclass(frozen=True)
class _Home:
    executable: str
    base: Path
    url: str
    capture: Capture
    role: str

    @contextmanager
    def resumed(self, thread: str) -> Iterator[Client]:
        """A freshly started Codex that has the session open."""
        with client(self.executable, self.base, self.url) as session:
            resumed = session.call(
                "thread/resume", {"threadId": thread, "developerInstructions": self.role}
            )
            require_equal(
                (resumed["model"], resumed["modelProvider"]),
                (MODEL, PROVIDER),
                "recorded model selection",
            )
            yield session

    def ask(self, session: Client, thread: str, question: str) -> dict[str, Any]:
        """The last request that Codex sends for a turn."""
        _drain(self.capture)
        session.turn(thread, question)
        bodies = _drain(self.capture)
        require(bodies, "Codex sent a model request")
        (self.base / f"request-{question.split(maxsplit=1)[0]}.json").write_text(
            json.dumps(bodies[-1], indent=2)
        )
        return bodies[-1]

    def continued(self, thread: str) -> dict[str, dict[str, Any]]:
        """What Codex sends at the moments when it could lose or repeat its instructions."""
        with self.resumed(thread) as session:
            first = self.ask(session, thread, "FORK_FIRST_TURN")
        with self.resumed(thread) as session:
            session.compact(thread)
            compacted = self.ask(session, thread, "FORK_COMPACTED_TURN")
            session.compact(thread)
        with self.resumed(thread) as session:
            restarted = self.ask(session, thread, "FORK_RESTARTED_TURN")
        return {
            "first turn": first,
            "after a compaction in the same run": compacted,
            "after a compaction and a restart": restarted,
        }


def _take_back(session: Client, thread: str) -> None:
    turns = session.call("thread/turns/list", {"threadId": thread, "limit": 1})["data"]
    session.call("thread/revert", {"threadId": thread, "beforeTurnId": turns[0]["id"]})


def _write_source(home: _Home) -> tuple[str, bytes]:
    """A session that Codex writes itself, and the copy of it that ends before its last turn."""
    roots = initialize(home.executable, home.base, home.url)
    (roots.cwd / "AGENTS.md").write_text(f"{SOURCE_RULE}\n")
    with client(home.executable, home.base, home.url) as session:
        started = session.call(
            "thread/start",
            {
                "cwd": str(roots.cwd),
                "model": MODEL,
                "baseInstructions": SOURCE_BASE,
                "developerInstructions": SOURCE_ROLE,
                # a later start without it keeps these tools only through the session's own record
                "config": {"features": {"multi_agent_v2": True}},
            },
        )
        thread: str = started["thread"]["id"]
        session.turn(thread, "FORK_FIRST_QUESTION")
        session.turn(thread, f"FORK_SECOND_QUESTION {USE_TOOL}")
        session.turn(thread, WITHDRAWN)
        _take_back(session, thread)
        session.turn(thread, "FORK_THIRD_QUESTION")
        session.compact(thread)
        seen = json.dumps(home.ask(session, thread, f"FORK_FOURTH_QUESTION {USE_TOOL}"))
        session.turn(thread, AFTER_CUT)
    for marker in (REASONING, SOURCE_BASE, SOURCE_RULE, SOURCE_ROLE, OUTPUT):
        require(marker in seen, f"{marker} reaches the model in the source")
    whole = joined(roots.store, current_rollout(roots.store, thread))
    data = _until(whole, TOOL_ANSWER)
    require(AFTER_CUT.encode() in whole[len(data) :], "the copy ends before the last turn")
    require(WITHDRAWN.encode() not in data, "the joined copy holds no withdrawn turn")
    require_equal(data.count(b'"history_base"'), 1, "Codex continued the session in a new file")
    recorded = f'"multi_agent_version":"{TOOLS_VERSION}"'
    require(recorded.encode() in data, "the session records its version of the sub-agent tools")
    with home.resumed(thread) as session:
        _take_back(session, thread)
    return thread, data


def _request(base: Path, thread: str, data: bytes, child: _Home) -> CheckpointRequest:
    staging = base / "staging"
    staging.mkdir()
    sealed = staging / "complete.jsonl"
    sealed.write_bytes(data)
    sealed.chmod(0o400)
    return CheckpointRequest(
        staging,
        sealed.name,
        AGENT,
        thread,
        digest(data),
        child.base / "store",
        child.base / "cwd",
        PROVIDER,
        MODEL,
        uuid4().hex,
        base / "verified.json",
        base / "operations",
    )


def _require_same(child: dict[str, Any], source: dict[str, Any], label: str) -> None:
    require_equal(child["model"], source["model"], f"model ({label})")
    require(any(_tools(source)), f"the source declares tools ({label})")
    require_equal(_tools(child), _tools(source), f"tools ({label})")
    require_equal(conversation(child), conversation(source), f"the fork continues alike ({label})")
    named = [{item["id"] for item in body["input"] if "id" in item} for body in (child, source)]
    require(all(named), f"the items have IDs ({label})")
    require(named[0].isdisjoint(named[1]), f"the fork names its items anew ({label})")
    sent = json.dumps(child)
    require_equal(sent.count(CHILD_ROLE), 1, f"times that the fork's role text is sent ({label})")
    require(CHILD_RULE in sent, f"{CHILD_RULE} reaches the model in the fork ({label})")
    for absent in (SOURCE_BASE, SOURCE_RULE, SOURCE_ROLE, WITHDRAWN, AFTER_CUT):
        require(absent not in sent, f"{absent} stays out of the fork ({label})")


def _require_no_content(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            require(b"FORK_" not in path.read_bytes(), "no session content in the journal")


def verify_checkpoint_fork(executable: str, base: Path, version: str, schema: str) -> None:
    base.mkdir(parents=True, exist_ok=True)
    with serve(_respond) as capture:
        source = _Home(executable, base / "source", capture.url, capture, SOURCE_ROLE)
        thread, data = _write_source(source)
        child = _Home(executable, base / "child", capture.url, capture, CHILD_ROLE)
        roots = initialize(executable, child.base, capture.url)
        (roots.cwd / "AGENTS.md").write_text(f"{CHILD_RULE}\n")
        request = _request(base, thread, data, child)
        record_verified(
            request.verified,
            VerificationRecord(
                AGENT,
                version,
                HARNESS_VERSION[AGENT],
                TIERS[AGENT],
                datetime.now(UTC).isoformat(timespec="seconds"),
                schema,
                harness_inputs(AGENT),
                executable_identity(executable),
            ),
        )
        lineage_reg = base / "lineage-registry.json"
        created = codex_checkpoint.fork_checkpoint(
            request, executable, lineage_registry=lineage_reg
        )
        repeated = codex_checkpoint.fork_checkpoint(
            request, executable, lineage_registry=lineage_reg
        )
        require_equal(
            (created.status, repeated.status, repeated.session_id),
            ("created", "already_created", created.session_id),
            "fork and retry",
        )
        transcript = Path(created.native_path)
        published = transcript.read_bytes()
        require(REASONING.encode() not in published, "reasoning stays out of the fork")
        require(
            not {"unrecognized_context", "unrecognized_records"} & set(created.omitted_setup),
            "every record that Codex writes is known",
        )
        _require_no_content(request.operations)
        expected = source.continued(thread)
        for moment, body in child.continued(created.session_id).items():
            _require_same(body, expected[moment], moment)
        require(transcript.read_bytes().startswith(published), "Codex continues the forked file")
        require_equal(
            len(list((roots.store / "sessions").rglob("*.jsonl"))), 1, "one session in the end"
        )
        try:
            codex_checkpoint.fork_checkpoint(request, executable, lineage_registry=lineage_reg)
        except CheckpointRefusal as exc:
            require_equal(exc.code, "operation_conflict", "retry after the child changed")
        else:
            raise VerificationFailed("self-verification failed: changed child was accepted")
