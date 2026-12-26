from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import claude_checkpoint, native
from ..capabilities import NativeRoots
from ..checkpoint import CheckpointRefusal, CheckpointRequest, CheckpointResult
from ..operations import digest
from ..verification import (
    HARNESS_VERSION,
    TIERS,
    VerificationRecord,
    harness_inputs,
    record_verified,
)
from .common import Reply, environment, isolated_roots, require, require_equal, serve

AGENT = "claude-code"
MODEL = "claude-sonnet-4-5"
SOURCE_NOTICE = "FORK_SOURCE_NOTICE"
CHILD_NOTICES = ("FORK_CHILD_NOTICE_ONE", "FORK_CHILD_NOTICE_TWO")
REASONING = "FORK_REASONING"
BEFORE_COMPACTION = "FORK_FIRST_OUTPUT"
AFTER_CUT = "FORK_AFTER_CUT"
CARRIED = (
    "FORK_SUMMARY",
    "FORK_SECOND_QUESTION",
    "FORK_SECOND_OUTPUT",
    "FORK_SECOND_ANSWER",
)
CHILD_QUESTION = "FORK_CHILD_QUESTION"
Block = dict[str, Any]


def _text(text: str) -> Block:
    return {"type": "text", "text": text}


def _thinking() -> Block:
    return {"type": "thinking", "thinking": REASONING, "signature": "c3ludGhldGlj"}


def _read(path: Path) -> Block:
    return {
        "type": "tool_use",
        "id": f"toolu_{uuid4().hex[:20]}",
        "name": "Read",
        "input": {"file_path": str(path)},
    }


def _started(block: Block) -> tuple[Block, list[dict[str, Any]]]:
    if block["type"] == "text":
        return {**block, "text": ""}, [{"type": "text_delta", "text": block["text"]}]
    if block["type"] == "thinking":
        return {**block, "thinking": "", "signature": ""}, [
            {"type": "thinking_delta", "thinking": block["thinking"]},
            {"type": "signature_delta", "signature": block["signature"]},
        ]
    return {**block, "input": {}}, [
        {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
    ]


def _message_stream(blocks: list[Block]) -> bytes:
    calls = any(block["type"] == "tool_use" for block in blocks)
    message: dict[str, Any] = {
        "id": f"msg_{uuid4().hex[:20]}",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    events: list[dict[str, Any]] = [{"type": "message_start", "message": message}]
    for index, block in enumerate(blocks):
        start, deltas = _started(block)
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        events += [
            {"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas
        ]
        events.append({"type": "content_block_stop", "index": index})
    stop = {"stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None}
    events.append({"type": "message_delta", "delta": stop, "usage": {"output_tokens": 1}})
    events.append({"type": "message_stop"})
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


@dataclass
class _Session:
    executable: str
    roots: NativeRoots
    evidence: Path
    runs: int = 0
    replies: list[list[Block]] = field(default_factory=list)

    def _respond(self, _: bytes) -> Reply:
        blocks = self.replies.pop(0) if self.replies else [_text("FORK_UNEXPECTED_REQUEST")]
        return 200, "text/event-stream", _message_stream(blocks)

    def run(self, *args: str, notice: str, replies: list[list[Block]]) -> list[dict[str, Any]]:
        self.runs += 1
        self.replies = list(replies)
        argv = [
            self.executable,
            "--print",
            *("--model", MODEL),
            *("--system-prompt-snapshot", "off"),
            *("--append-system-prompt", notice),
            *("--tools", "Read"),
            "--allowedTools=Read",
            "--strict-mcp-config",
            *("--mcp-config", '{"mcpServers":{}}'),
            *("--settings", '{"disableAllHooks":true}'),
            *("--setting-sources", "project"),
            "--no-chrome",
            *args,
        ]
        with serve(self._respond) as capture:
            extra = {
                "ANTHROPIC_BASE_URL": capture.url,
                "ANTHROPIC_API_KEY": "offline-not-a-credential",
                "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL": "1",
            }
            result = subprocess.run(
                argv,
                cwd=self.roots.cwd,
                env=environment(self.roots, AGENT, extra),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            bodies = []
            while not capture.requests.empty():
                bodies.append(json.loads(capture.requests.get()[2]))
        folder = self.evidence / f"run-{self.runs}"
        folder.mkdir(parents=True)
        (folder / "output.txt").write_text(result.stdout + result.stderr)
        (folder / "requests.json").write_text(json.dumps(bodies, indent=2))
        require_equal(result.returncode, 0, f"claude exit status (fork run {self.runs})")
        require_equal(len(bodies), len(replies), f"model requests (fork run {self.runs})")
        return bodies

    def transcript(self, session_id: str) -> Path:
        [path] = self.roots.store.glob(f"projects/*/{session_id}.jsonl")
        return path


def _write_source(source: _Session, session_id: str) -> bytes:
    cwd = source.roots.cwd
    (cwd / "first.txt").write_text(BEFORE_COMPACTION)
    (cwd / "second.txt").write_text("FORK_SECOND_OUTPUT")
    source.run(
        *("--session-id", session_id, "FORK_FIRST_QUESTION"),
        notice=SOURCE_NOTICE,
        replies=[[_thinking(), _read(cwd / "first.txt")], [_thinking(), _text("FORK_FIRST")]],
    )
    source.run(
        *("--resume", session_id, "/compact"),
        notice=SOURCE_NOTICE,
        replies=[[_text("<summary>FORK_SUMMARY</summary>")]],
    )
    source.run(
        *("--resume", session_id, "FORK_SECOND_QUESTION"),
        notice=SOURCE_NOTICE,
        replies=[
            [_thinking(), _read(cwd / "second.txt")],
            [_thinking(), _text("FORK_SECOND_ANSWER")],
        ],
    )
    complete = source.transcript(session_id).read_bytes()
    source.run(
        *("--resume", session_id, AFTER_CUT), notice=SOURCE_NOTICE, replies=[[_text(AFTER_CUT)]]
    )
    whole = source.transcript(session_id).read_bytes()
    require(whole.startswith(complete), "Claude only appends to a transcript")
    lines = whole.splitlines(keepends=True)
    answers = [
        index
        for index, line in enumerate(lines)
        if (row := json.loads(line)).get("type") == "assistant"
        and any(block.get("text") == "FORK_SECOND_ANSWER" for block in row["message"]["content"])
    ]
    require_equal(len(answers), 1, "one row holds the last completed answer")
    return b"".join(lines[: answers[0] + 1])


def _seal(folder: Path, data: bytes) -> Path:
    folder.mkdir()
    path = folder / "complete.jsonl"
    path.write_bytes(data)
    path.chmod(0o400)
    return path


def _child_request(child: _Session, session_id: str, notice: str, question: str) -> tuple[str, str]:
    [body] = child.run(
        *("--resume", session_id, question), notice=notice, replies=[[_text("FORK_CHILD_ANSWER")]]
    )
    require_equal(body["model"], MODEL, "fork model")
    return json.dumps(body["system"]), json.dumps(body["messages"])


def _require_history(system: str, messages: str) -> None:
    require(CHILD_NOTICES[0] in system, "the notice of the first resume reaches the model")
    places = [messages.find(item) for item in (*CARRIED, CHILD_QUESTION)]
    require(-1 not in places, f"converted history reaches the model: {places}")
    require_equal(places[0], min(places), "the summary comes first")
    require_equal(places[-1], max(places), "the new question comes last")
    for absent in (REASONING, SOURCE_NOTICE, AFTER_CUT, BEFORE_COMPACTION):
        require(absent not in system + messages, f"{absent} stays out of the fork")


def _require_hidden(transcript: bytes, messages: str) -> None:
    hidden = [
        json.dumps(block["text"].strip())[1:-1]
        for row in native.records(transcript)
        if row.get("isMeta") and row["type"] == "user"
        for block in row["message"]["content"]
    ]
    require(hidden, "the fork holds a hidden harness message")
    require(all(text in messages for text in hidden), "hidden messages reach the model")


def _require_no_content(paths: list[Path], allowed: Path) -> None:
    for root in paths:
        for path in root.rglob("*"):
            if path.is_file() and path != allowed:
                require(b"FORK_" not in path.read_bytes(), "no session content outside the fork")


def verify_checkpoint_fork(executable: str, base: Path, version: str, installation: str) -> None:
    source = _Session(executable, isolated_roots(base / "source"), base / "source-runs")
    source_id = str(uuid4())
    sealed = _seal(base / "staging", _write_source(source, source_id))
    child = _Session(executable, isolated_roots(base / "child"), base / "child-runs")
    verified, operations = base / "verified.json", base / "operations"
    record_verified(
        verified,
        VerificationRecord(
            AGENT,
            version,
            HARNESS_VERSION[AGENT],
            TIERS[AGENT],
            "fork check in progress",
            inputs=harness_inputs(AGENT),
            installation=installation,
        ),
    )
    request = CheckpointRequest(
        sealed.parent,
        sealed.name,
        AGENT,
        source_id,
        digest(sealed.read_bytes()),
        child.roots.store,
        child.roots.cwd,
        claude_checkpoint.PROVIDER,
        MODEL,
        uuid4().hex,
        verified,
        operations,
    )

    def fork() -> CheckpointResult:
        return claude_checkpoint.fork_checkpoint(
            request, executable, lineage_registry=base / "lineage-registry.json"
        )

    created = fork()
    require_equal((created.status, fork().status), ("created", "already_created"), "fork and retry")
    transcript = Path(created.native_path)
    require_equal(child.transcript(created.session_id), transcript, "published transcript path")
    require(REASONING.encode() not in transcript.read_bytes(), "no reasoning in the transcript")
    _require_no_content([operations, child.roots.store], transcript)
    published = transcript.read_bytes()
    system, messages = _child_request(child, created.session_id, CHILD_NOTICES[0], CHILD_QUESTION)
    _require_history(system, messages)
    _require_hidden(published, messages)
    require(transcript.read_bytes().startswith(published), "Claude continues the forked transcript")
    try:
        fork()
    except CheckpointRefusal as exc:
        require_equal(exc.code, "operation_conflict", "retry after the fork has continued")
    else:
        require(False, "a retry after the fork has continued is refused")
    child.run(
        *("--resume", created.session_id, "/compact"),
        notice=CHILD_NOTICES[0],
        replies=[[_text("<summary>FORK_CHILD_SUMMARY</summary>")]],
    )
    system, messages = _child_request(child, created.session_id, CHILD_NOTICES[1], "FORK_LAST")
    require(CHILD_NOTICES[1] in system, "the notice reaches the model after a compaction")
    require("FORK_CHILD_SUMMARY" in messages, "the fork compacts natively")
