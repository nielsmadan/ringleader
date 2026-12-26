from __future__ import annotations

import json
import queue
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

from .. import native, pi_checkpoint
from ..capabilities import NativeRoots
from ..checkpoint import CheckpointRefusal, CheckpointRequest, CheckpointResult
from ..operations import digest
from ..pi import ZERO_USAGE
from ..verification import (
    HARNESS_VERSION,
    TIERS,
    VerificationRecord,
    harness_inputs,
    record_verified,
)
from .common import (
    PNG,
    REPR_LIMIT,
    Reply,
    VerificationFailed,
    environment,
    isolated_roots,
    require,
    require_equal,
    serve,
)

AGENT = "pi"
PROVIDER = "fork-check"
MODEL = "fork-check-model"
OTHER_MODEL = "fork-check-other-model"
SELECTED = ("--provider", PROVIDER, "--model")
DEADLINE = 60
KEPT_TOKENS = 100
# Longer than KEPT_TOKENS, so that Pi compacts exactly up to a question that carries it.
PADDING = " padding" * 80
SOURCE_NOTICE = "FORK_SOURCE_NOTICE"
CHILD_NOTICES = ("FORK_CHILD_NOTICE_ONE", "FORK_CHILD_NOTICE_TWO")
REASONING = "FORK_REASONING"
FIRST_OUTPUT = "FORK_FIRST_OUTPUT"
ABANDONED = "FORK_OTHER_BRANCH"
SHOWN_NOTE = "FORK_SHOWN_NOTE"
HIDDEN_NOTE = "FORK_HIDDEN_NOTE"
SUMMARY = "FORK_SUMMARY"
CARRIED = (
    SUMMARY,
    "FORK_SECOND_QUESTION",
    "FORK_SECOND_ANSWER",
    SHOWN_NOTE,
    "FORK_THIRD_QUESTION",
    "FORK_LEFT_OUTPUT",
    "FORK_RIGHT_OUTPUT",
    "FORK_THIRD_ANSWER",
)
CHILD_QUESTION = "FORK_CHILD_QUESTION" + PADDING
AFTER_CUT = "FORK_AFTER_CUT"
EXTENSION = """
let marked;
export default function (pi) {
  pi.registerCommand("note", { handler: async (args) => {
    const [content, display] = args.split(" ");
    pi.sendMessage({ customType: "fork-check", content, display: display === "shown" });
  } });
  pi.registerCommand("mark", { handler: async (_, ctx) => {
    marked = ctx.sessionManager.getLeafId();
  } });
  pi.registerCommand("back", { handler: async (_, ctx) => {
    await ctx.navigateTree(marked, { summarize: false });
  } });
}
"""
Item = dict[str, Any]


def _text(text: str) -> Item:
    return {
        "type": "message",
        "id": f"msg_{uuid4().hex}",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _thinking() -> Item:
    return {
        "type": "reasoning",
        "id": f"rs_{uuid4().hex}",
        "summary": [{"type": "summary_text", "text": REASONING}],
        "encrypted_content": f"{REASONING}_ENCRYPTED",
    }


def _read(path: Path) -> Item:
    return {
        "type": "function_call",
        "id": f"fc_{uuid4().hex}",
        "call_id": f"call_{uuid4().hex}",
        "name": "read",
        "arguments": json.dumps({"path": str(path)}),
        "status": "completed",
    }


def _response_stream(items: list[Item]) -> bytes:
    response = {"id": f"resp_{uuid4().hex}", "status": "completed", "output": items}
    usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    events: list[dict[str, Any]] = [{"type": "response.created", "response": response}]
    for index, item in enumerate(items):
        for step in ("added", "done"):
            events.append(
                {"type": f"response.output_item.{step}", "output_index": index, "item": item}
            )
    events.append({"type": "response.completed", "response": {**response, "usage": usage}})
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


def _records(stream: IO[str], output: queue.Queue[dict[str, Any] | None]) -> None:
    for line in stream:
        output.put(json.loads(line))
    output.put(None)


@dataclass
class _Client:
    process: subprocess.Popen[str]
    output: queue.Queue[dict[str, Any] | None]
    sent: int = 0

    def _next(self) -> dict[str, Any]:
        try:
            event = self.output.get(timeout=DEADLINE)
        except queue.Empty:
            raise VerificationFailed(
                f"self-verification failed: Pi sent nothing for {DEADLINE} seconds"
            ) from None
        if event is None:
            raise VerificationFailed("self-verification failed: Pi ended during the fork check")
        return event

    def send(self, command: dict[str, Any]) -> None:
        self.sent += 1
        key = f"fork-{self.sent}"
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"id": key, **command}) + "\n")
        self.process.stdin.flush()
        settled = False
        while True:
            event = self._next()
            settled = settled or event["type"] == "agent_settled"
            if event["type"] == "response" and event.get("id") == key:
                break
        require(event["success"], f"Pi accepts {command['type']}: {event.get('error')}")
        started = (event.get("data") or {}).get("disposition") == "started"
        while started and not settled:
            settled = self._next()["type"] == "agent_settled"


@dataclass
class _Session:
    executable: str
    roots: NativeRoots
    evidence: Path
    runs: int = 0
    replies: list[list[Item]] = field(default_factory=list)

    def _respond(self, _: bytes) -> Reply:
        items = self.replies.pop(0) if self.replies else [_text("FORK_UNEXPECTED_REQUEST")]
        return 200, "text/event-stream", _response_stream(items)

    def _configure(self, url: str) -> None:
        model = {
            "reasoning": True,
            "input": ["text", "image"],
            "contextWindow": 200_000,
            "maxTokens": 8192,
        }
        provider = {
            "baseUrl": f"{url}/v1",
            "api": "openai-responses",
            "apiKey": "offline-not-a-credential",
            "models": [{**model, "id": name} for name in (MODEL, OTHER_MODEL)],
        }
        (self.roots.store / "models.json").write_text(
            json.dumps({"providers": {PROVIDER: provider}})
        )
        (self.roots.store / "settings.json").write_text(
            json.dumps({"compaction": {"keepRecentTokens": KEPT_TOKENS}})
        )

    @contextmanager
    def _client(self, args: tuple[str, ...], notice: str, folder: Path) -> Iterator[_Client]:
        argv = [
            self.executable,
            *("--mode", "rpc"),
            "--offline",
            "--no-extensions",
            "--no-mcp",
            "--no-skills",
            "--no-prompt-templates",
            "--no-context-files",
            "--no-approve",
            *("--append-system-prompt", notice),
            *("--tools", "read"),
            *args,
        ]
        with (
            (folder / "errors.txt").open("w") as errors,
            subprocess.Popen(
                argv,
                cwd=self.roots.cwd,
                env=environment(self.roots, AGENT, {"PI_OFFLINE": "1"}),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
                encoding="utf-8",
            ) as process,
        ):
            output: queue.Queue[dict[str, Any] | None] = queue.Queue()
            assert process.stdout is not None
            reader = threading.Thread(target=_records, args=(process.stdout, output), daemon=True)
            reader.start()
            try:
                yield _Client(process, output)
                assert process.stdin is not None
                process.stdin.close()
                process.wait(timeout=DEADLINE)
            finally:
                if process.poll() is None:
                    process.kill()
                reader.join(timeout=DEADLINE)

    def run(
        self, *args: str, notice: str, commands: list[dict[str, Any]], replies: list[list[Item]]
    ) -> list[dict[str, Any]]:
        self.runs += 1
        self.replies = list(replies)
        folder = self.evidence / f"run-{self.runs}"
        folder.mkdir(parents=True)
        with serve(self._respond) as capture:
            self._configure(capture.url)
            with self._client(args, notice, folder) as client:
                for command in commands:
                    client.send(command)
            bodies = []
            while not capture.requests.empty():
                bodies.append(json.loads(capture.requests.get()[2]))
        (folder / "requests.json").write_text(json.dumps(bodies, indent=2))
        errors = (folder / "errors.txt").read_text()[-REPR_LIMIT:]
        require_equal(client.process.returncode, 0, f"pi exit status ({errors})")
        require_equal(len(bodies), len(replies), f"model requests (fork run {self.runs})")
        return bodies

    def resume(self, path: Path, notice: str, question: str, *args: str) -> dict[str, Any]:
        [body] = self.run(
            *("--session", str(path), *args),
            notice=notice,
            commands=[_prompt(question)],
            replies=[[_text("FORK_CHILD_ANSWER")]],
        )
        return body


def _prompt(message: str) -> dict[str, Any]:
    return {"type": "prompt", "message": message}


@dataclass(frozen=True)
class _Source:
    session_id: str
    shown: bytes
    hidden: bytes


def _write_source(source: _Session) -> _Source:
    cwd = source.roots.cwd
    for name in ("first", "left", "right"):
        (cwd / f"{name}.txt").write_text(f"FORK_{name.upper()}_OUTPUT")
    extension = cwd.parent / "fork-check-extension.js"
    extension.write_text(EXTENSION)
    bodies = source.run(
        *(*SELECTED, MODEL, "--extension", str(extension)),
        notice=SOURCE_NOTICE,
        commands=[
            _prompt("FORK_FIRST_QUESTION"),
            _prompt("FORK_SECOND_QUESTION" + PADDING),
            {"type": "compact"},
            _prompt("/mark"),
            _prompt(ABANDONED),
            _prompt("/back"),
            _prompt(f"/note {SHOWN_NOTE} shown"),
            _prompt("FORK_THIRD_QUESTION"),
            _prompt(f"/note {HIDDEN_NOTE} hidden"),
            _prompt("FORK_FOURTH_QUESTION"),
            _prompt(AFTER_CUT),
        ],
        replies=[
            [_thinking(), _read(cwd / "first.txt")],
            [_thinking(), _text("FORK_FIRST_ANSWER")],
            [_thinking(), _text("FORK_SECOND_ANSWER")],
            [_text(SUMMARY)],
            [_thinking(), _text(ABANDONED)],
            [_thinking(), _read(cwd / "left.txt"), _read(cwd / "right.txt")],
            [_thinking(), _text("FORK_THIRD_ANSWER")],
            [_thinking(), _text("FORK_FOURTH_ANSWER")],
            [_text(AFTER_CUT)],
        ],
    )
    seen = json.dumps(bodies)
    for marker in (REASONING, SOURCE_NOTICE, FIRST_OUTPUT, ABANDONED, HIDDEN_NOTE, AFTER_CUT):
        require(marker in seen, f"{marker} reaches the model in the source")
    [path] = source.roots.store.glob("sessions/*/*.jsonl")
    lines = path.read_bytes().splitlines(keepends=True)

    def until(answer: str) -> bytes:
        [end] = [
            index
            for index, line in enumerate(lines)
            if (message := json.loads(line).get("message"))
            and message["role"] == "assistant"
            and any(block.get("text") == answer for block in message["content"])
        ]
        return b"".join(lines[: end + 1])

    return _Source(
        json.loads(lines[0])["id"], until("FORK_THIRD_ANSWER"), until("FORK_FOURTH_ANSWER")
    )


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def _assistant(*blocks: Item, stop: str = "stop", **fields: Any) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": list(blocks),
        "api": "openai-responses",
        "provider": PROVIDER,
        "model": MODEL,
        "usage": ZERO_USAGE,
        "stopReason": stop,
        **fields,
    }


def _answer(text: str) -> Item:
    return {"type": "text", "text": text}


def _with_rare_rows(data: bytes) -> bytes:
    """The copy, continued with rows that need an extension, a failure or a shell to come about."""
    parent = native.records(data)[-1]["id"]
    call = {"type": "toolCall", "id": "call_rare|fc_rare", "name": "read", "arguments": {}}
    shell = {"role": "bashExecution", "output": "FORK_SHELL_OUTPUT", "cancelled": False}
    failed = {
        "role": "toolResult",
        "toolCallId": call["id"],
        "toolName": "read",
        "content": [
            _answer("FORK_FAILED_OUTPUT"),
            {"type": "image", "data": PNG, "mimeType": "image/png"},
        ],
        "isError": True,
    }
    kept = f"{1:08x}"
    compaction = {"type": "compaction", "firstKeptEntryId": kept, "tokensBefore": 1}
    messages: list[dict[str, Any]] = [
        _user("FORK_KEPT_QUESTION"),
        _assistant(call, stop="toolUse"),
        failed,
        _assistant(_answer("FORK_NOTED_ANSWER"), errorMessage="FORK_ERROR"),
        {**shell, "command": "FORK_SHELL", "exitCode": 1, "truncated": True},
        {**shell, "command": "FORK_EXCLUDED", "exitCode": 0, "excludeFromContext": True},
        {**compaction, "summary": "FORK_SUPERSEDED"},
        _user("FORK_ORIGINAL_TEXT"),
        _assistant(_answer("FORK_PARTIAL"), stop="error", errorMessage="FORK_ERROR"),
        {
            "type": "context_edit",
            "targetId": f"{8:08x}",
            "replacement": {"content": "FORK_EDITED_TEXT"},
        },
        {**compaction, "summary": "FORK_NEWEST_SUMMARY"},
        _user("FORK_RARE_QUESTION"),
        _assistant(_answer("FORK_RARE_ANSWER")),
    ]
    rows = []
    for index, item in enumerate(messages, start=1):
        payload = (
            item
            if "type" in item
            else {"type": "message", "message": {**item, "timestamp": 1_800_000_000_000 + index}}
        )
        key = f"{index:08x}"
        rows.append(
            {**payload, "id": key, "parentId": parent, "timestamp": "2027-01-15T08:00:00.000Z"}
        )
        parent = key
    return data + native.jsonl(rows)


def _conversation(body: dict[str, Any]) -> list[Item]:
    """What the model is sent, without the parts a fork leaves out or numbers anew."""
    items = [
        {key: value for key, value in item.items() if key != "id"}
        for item in body["input"]
        if item.get("type") != "reasoning" and item.get("role") not in ("system", "developer")
    ]
    calls = list(dict.fromkeys(item["call_id"] for item in items if "call_id" in item))
    return [
        {**item, "call_id": calls.index(item["call_id"])} if "call_id" in item else item
        for item in items
    ]


def _require_no_content(paths: list[Path], allowed: Path) -> None:
    for root in paths:
        for path in root.rglob("*"):
            if path.is_file() and path != allowed:
                require(b"FORK_" not in path.read_bytes(), "no session content outside the fork")


@dataclass(frozen=True)
class _Fork:
    executable: str
    base: Path
    request: CheckpointRequest
    child: _Session

    def create(self) -> CheckpointResult:
        return pi_checkpoint.fork_checkpoint(
            self.request, self.executable, lineage_registry=self.base / "lineage-registry.json"
        )

    def unforked(self) -> dict[str, Any]:
        """The next request that Pi sends when it continues the copy itself."""
        twin = _Session(
            self.executable, isolated_roots(self.base / "twin"), self.base / "twin-runs"
        )
        copy = self.base / "twin.jsonl"
        copy.write_bytes((self.request.source_home / self.request.source_file).read_bytes())
        model = self.request.destination_model
        return twin.resume(copy, CHILD_NOTICES[0], CHILD_QUESTION, *SELECTED, model)


def _fork(
    base: Path, source_id: str, data: bytes, record: VerificationRecord, child: _Session, model: str
) -> _Fork:
    staging = base / "staging"
    staging.mkdir()
    sealed = staging / "complete.jsonl"
    sealed.write_bytes(data)
    sealed.chmod(0o400)
    verified = base / "verified.json"
    record_verified(verified, record)
    request = CheckpointRequest(
        staging,
        sealed.name,
        AGENT,
        source_id,
        digest(data),
        child.roots.store,
        child.roots.cwd,
        PROVIDER,
        model,
        uuid4().hex,
        verified,
        base / "operations",
    )
    return _Fork(child.executable, base, request, child)


def _require_history(fork: _Fork, body: dict[str, Any], carried: tuple[str, ...]) -> None:
    sent = json.dumps(body)
    require_equal(
        body["model"], fork.request.destination_model, "the fork starts with its recorded model"
    )
    require(CHILD_NOTICES[0] in sent, "the notice of the first resume reaches the model")
    conversation = json.dumps(_conversation(body))
    places = [conversation.find(item) for item in (*carried, CHILD_QUESTION)]
    require(-1 not in places, f"converted history reaches the model: {places}")
    require_equal(places, sorted(places), "the history keeps its order")
    for absent in (REASONING, SOURCE_NOTICE, FIRST_OUTPUT, ABANDONED, AFTER_CUT):
        require(absent not in sent, f"{absent} stays out of the fork")
    require(
        all("id" not in item for item in body["input"] if item.get("type") == "function_call"),
        "tool calls do not name the reasoning they were paired with",
    )
    require_equal(
        _conversation(body), _conversation(fork.unforked()), "the fork continues as the source does"
    )


def _require_shape(transcript: bytes) -> list[dict[str, Any]]:
    rows = native.records(transcript)
    require("FORK_FIRST_ANSWER" in json.dumps(rows), "the summarized history stays in the fork")
    require("compaction" in [row["type"] for row in rows], "the fork keeps its compaction")
    notes = [row for row in rows if row["type"] == "custom_message"]
    require(SHOWN_NOTE in json.dumps(notes), "the fork keeps its custom message")
    return notes


def _verify_shown(fork: _Fork) -> None:
    created = fork.create()
    require_equal(
        (created.status, fork.create().status), ("created", "already_created"), "fork and retry"
    )
    transcript = Path(created.native_path)
    published = transcript.read_bytes()
    _require_shape(published)
    require(REASONING.encode() not in published, "no reasoning in the transcript")
    _require_no_content([fork.request.operations, fork.child.roots.store], transcript)
    body = fork.child.resume(transcript, CHILD_NOTICES[0], CHILD_QUESTION)
    _require_history(fork, body, CARRIED)
    require(transcript.read_bytes().startswith(published), "Pi continues the forked transcript")
    try:
        fork.create()
    except CheckpointRefusal as exc:
        require_equal(exc.code, "operation_conflict", "retry after the fork has continued")
    else:
        require(False, "a retry after the fork has continued is refused")
    fork.child.run(
        *("--session", str(transcript)),
        notice=CHILD_NOTICES[0],
        commands=[{"type": "compact"}],
        replies=[[_text("FORK_CHILD_SUMMARY")]],
    )
    last = json.dumps(fork.child.resume(transcript, CHILD_NOTICES[1], "FORK_LAST"))
    require(CHILD_NOTICES[1] in last, "the notice reaches the model after a compaction")
    require("FORK_CHILD_SUMMARY" in last, "the fork compacts natively")
    require(CHILD_QUESTION in last, "the new turn stays in the compacted fork")


def _verify_hidden(fork: _Fork) -> None:
    created = fork.create()
    transcript = Path(created.native_path)
    [note] = [row for row in _require_shape(transcript.read_bytes()) if not row["display"]]
    require(HIDDEN_NOTE in json.dumps(note), "the hidden message stays hidden")
    body = fork.child.resume(transcript, CHILD_NOTICES[0], CHILD_QUESTION)
    _require_history(fork, body, (*CARRIED, HIDDEN_NOTE, "FORK_FOURTH_ANSWER"))


def _verify_rare(fork: _Fork) -> None:
    created = fork.create()
    body = fork.child.resume(Path(created.native_path), CHILD_NOTICES[0], CHILD_QUESTION)
    _require_history(
        fork,
        body,
        (
            "FORK_NEWEST_SUMMARY",
            "FORK_KEPT_QUESTION",
            "FORK_FAILED_OUTPUT",
            PNG,
            "FORK_NOTED_ANSWER",
            "Ran `FORK_SHELL`",
            "FORK_EDITED_TEXT",
            "FORK_RARE_ANSWER",
        ),
    )


def verify_checkpoint_fork(executable: str, base: Path, version: str, installation: str) -> None:
    source = _write_source(
        _Session(executable, isolated_roots(base / "source"), base / "source-runs")
    )
    record = VerificationRecord(
        AGENT,
        version,
        HARNESS_VERSION[AGENT],
        TIERS[AGENT],
        "fork check in progress",
        inputs=harness_inputs(AGENT),
        installation=installation,
    )
    for name, data, model, verify in (
        ("shown", source.shown, MODEL, _verify_shown),
        ("hidden", source.hidden, OTHER_MODEL, _verify_hidden),
        ("rare", _with_rare_rows(source.hidden), MODEL, _verify_rare),
    ):
        folder = base / name
        child = _Session(executable, isolated_roots(folder / "child"), folder / "child-runs")
        verify(_fork(folder, source.session_id, data, record, child, model))
