import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from ringleader.portability import claude, native
from ringleader.portability.adapters import builtin_adapters
from ringleader.portability.capabilities import NativeRoots, RunResult, SourceRequest, TargetRequest
from ringleader.portability.claude import PROFILE as CLAUDE_PROFILE
from ringleader.portability.claude import ClaudeAdapter, _images
from ringleader.portability.claude import read as read_claude
from ringleader.portability.compare import compare
from ringleader.portability.model import (
    Attachment,
    AttachmentRef,
    Checkpoint,
    Conversation,
    HistoricalTimestamp,
    Identity,
    Instruction,
    Message,
    PreservationError,
    Provenance,
    Text,
    ToolCall,
    ToolOmission,
    ToolResult,
)
from ringleader.portability.pi import PROFILE as PI_PROFILE
from ringleader.portability.pi import SUMMARY_PREFIX, SUMMARY_SUFFIX, PiAdapter
from ringleader.portability.pi import read as read_pi
from tests.portability.fixtures import SESSION_ID, TIMESTAMP, claude_records, pi_records

ADAPTERS = ((ClaudeAdapter(), CLAUDE_PROFILE), (PiAdapter(), PI_PROFILE))


def roots(tmp_path):
    return NativeRoots(
        tmp_path / "home",
        tmp_path / "store",
        tmp_path / "cwd",
        tmp_path / "config",
        tmp_path / "cache",
    )


def shared():
    source = Identity("source", "original")
    provenance = Provenance("authored", source, "message")
    history = native.linked(
        [
            Message(
                "1",
                "user",
                (
                    Text("literal # AGENTS.md instruction"),
                    AttachmentRef("img"),
                    Instruction("Use tabs.", "user", provenance),
                ),
                provenance,
            ),
            Message(
                "2",
                "assistant",
                (Text("Checking"), ToolCall("call", "read", '{ "path": "a" }', "json")),
                provenance,
            ),
            Message(
                "3",
                "tool",
                (ToolResult("call", (Text("Image result"), AttachmentRef("img")), False),),
                provenance,
            ),
            Message(
                "4", "assistant", (Text("Finished"), ToolOmission(("old_tool",), 1, 1)), provenance
            ),
        ]
    )
    return Conversation(
        source,
        "4",
        history,
        history,
        attachments=(Attachment("img", "image/png", b"image bytes", "capture.png"),),
        title="Imported example",
    )


def stage_for(adapter, profile, tmp_path, conversation=None):
    conversation = conversation or shared()
    request = TargetRequest(
        Identity(profile.agent, str(uuid4())), roots(tmp_path), profile, conversation.title
    )
    return adapter.stage(conversation, request)


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
def test_native_roundtrip_preserves_content_provenance_and_owned_bytes(adapter, profile, tmp_path):
    original = shared()
    stage = stage_for(adapter, profile, tmp_path, original)
    compare(original, adapter.read_stage(stage), adapter.normalizations(profile))
    assert list(tmp_path.iterdir()) == []
    rows = native.records(stage.files[0].data)
    messages = [row["message"] for row in rows if "message" in row]
    assert messages[0]["content"][0]["text"] == "literal # AGENTS.md instruction"
    assert "Historical user instruction" in messages[0]["content"][2]["text"]
    assert all(message["role"] in ("user", "assistant", "toolResult") for message in messages)
    assert stage.files[0].visibility
    assert stage.source_ref.startswith(
        "projects/" if profile.agent == "claude-code" else "sessions/"
    )
    for message in messages:
        if message["role"] == "assistant":
            assert all(value == 0 for key, value in message["usage"].items() if key != "cost")


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
def test_native_annotation_cannot_restore_modified_historical_content(adapter, profile, tmp_path):
    stage = stage_for(adapter, profile, tmp_path)
    rows = native.records(stage.files[0].data)
    row = next(row for row in rows if "message" in row)
    row["message"]["content"][2]["text"] = "dropped instruction"
    changed = replace(stage, files=(replace(stage.files[0], data=native.jsonl(rows)),))
    with pytest.raises(PreservationError, match="annotation disagrees"):
        adapter.read_stage(changed)


def _freeform(original):
    messages = list(original.history)
    calls = [
        index
        for index, item in enumerate(messages)
        if any(isinstance(part, ToolCall) for part in item.content)
    ]
    call = next(part for part in messages[calls[0]].content if isinstance(part, ToolCall))
    messages[calls[0]] = replace(
        messages[calls[0]],
        content=tuple(
            replace(part, arguments="read a", argument_format="freeform") if part == call else part
            for part in messages[calls[0]].content
        ),
    )
    return replace(original, history=tuple(messages), context=tuple(messages)), call


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
def test_freeform_tools_are_written_as_object_input_and_restored(adapter, profile, tmp_path):
    original, call = _freeform(shared())
    stage = stage_for(adapter, profile, tmp_path, original)
    compare(original, adapter.read_stage(stage), adapter.normalizations(profile))
    blocks = [
        block
        for row in native.records(stage.files[0].data)
        if "message" in row
        for block in row["message"].get("content", [])
        if isinstance(block, dict) and block.get("id") == call.call_id
    ]
    key = "input" if profile.agent == "claude-code" else "arguments"
    assert [block[key] for block in blocks] == [{"input": "read a"}]


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
def test_source_snapshot_is_owned_and_version_probe_is_separate(adapter, profile, tmp_path):
    stage = stage_for(adapter, profile, tmp_path)
    source = tmp_path / "source.jsonl"
    source.write_bytes(stage.files[0].data)
    snapshot = adapter.snapshot(SourceRequest(stage.identity, stage.roots, str(source)))
    source.unlink()
    assert snapshot.conversation.attachments[0].data == b"image bytes"
    assert snapshot.identity() == snapshot.identity()
    assert adapter.launch_request(stage.identity, stage.roots).argv == (
        adapter.executable,
        "--resume" if profile.agent == "claude-code" else "--session",
        stage.identity.native_id,
    )
    assert adapter.launch_request(stage.identity, stage.roots).cwd == stage.roots.cwd


def _settings(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)


def _converted(tmp_path, *appended):
    stage = stage_for(ClaudeAdapter(), CLAUDE_PROFILE, tmp_path)
    rows = [*native.records(stage.files[0].data), *appended]
    _settings(stage.roots.store / stage.source_ref, native.jsonl(rows).decode())
    return stage


def _claude_launch(stage):
    return ClaudeAdapter().launch_request(stage.identity, stage.roots).argv


def _claude_launch_model(tmp_path):
    stage = _converted(tmp_path)
    argv = _claude_launch(stage)
    assert argv[:4] == ("claude", "--resume", stage.identity.native_id, "--model")
    return argv[4]


def _assistant(model):
    message = {"role": "assistant", "model": model, "content": []}
    return {"type": "assistant", "isSidechain": False, "message": message}


def test_claude_launch_leaves_a_native_session_on_its_own_model(tmp_path):
    stage = _converted(tmp_path)
    rows = [
        {key: value for key, value in row.items() if key != "ringleader"}
        for row in native.records(stage.files[0].data)
    ]
    _settings(stage.roots.store / stage.source_ref, native.jsonl(rows).decode())
    assert _claude_launch(stage) == ("claude", "--resume", stage.identity.native_id)


def test_claude_launch_leaves_a_continued_conversion_on_its_latest_model(tmp_path):
    stage = _converted(tmp_path, _assistant("claude-opus-5-5"))
    assert _claude_launch(stage) == ("claude", "--resume", stage.identity.native_id)


def test_claude_launch_looks_past_a_synthetic_error_row(tmp_path):
    stage = _converted(tmp_path, _assistant("<synthetic>"))
    assert _claude_launch(stage)[3:] == ("--model", "default")


def test_claude_launch_without_a_transcript_passes_no_model(tmp_path):
    identity = Identity("claude-code", str(uuid4()))
    argv = ClaudeAdapter().launch_request(identity, roots(tmp_path)).argv
    assert argv == ("claude", "--resume", identity.native_id)


def test_claude_launch_prefers_a_settings_env_model(tmp_path, monkeypatch):
    _settings(
        tmp_path / "store" / "settings.json",
        '{"model": "opus", "env": {"ANTHROPIC_MODEL": "claude-sonnet-5-5"}}',
    )
    monkeypatch.setenv("ANTHROPIC_MODEL", "haiku")
    assert _claude_launch_model(tmp_path) == "claude-sonnet-5-5"


def test_claude_launch_names_the_user_settings_model(tmp_path):
    _settings(tmp_path / "store" / "settings.json", '{"model": "opus"}')
    assert _claude_launch_model(tmp_path) == "opus"


def test_claude_launch_prefers_project_settings_over_user_settings(tmp_path):
    _settings(tmp_path / "store" / "settings.json", '{"model": "opus"}')
    _settings(tmp_path / "cwd" / ".claude" / "settings.json", '{"model": "sonnet"}')
    _settings(tmp_path / "cwd" / ".claude" / "settings.local.json", '{"model": "haiku"}')
    assert _claude_launch_model(tmp_path) == "haiku"


def test_claude_launch_prefers_managed_settings(tmp_path, monkeypatch):
    managed = tmp_path / "managed-settings.json"
    _settings(managed, '{"model": "claude-opus-5-5"}')
    _settings(tmp_path / "cwd" / ".claude" / "settings.local.json", '{"model": "haiku"}')
    monkeypatch.setattr(claude, "MANAGED_SETTINGS", {sys.platform: managed})
    assert _claude_launch_model(tmp_path) == "claude-opus-5-5"


def test_claude_launch_prefers_anthropic_model_env(tmp_path, monkeypatch):
    _settings(tmp_path / "store" / "settings.json", '{"model": "opus"}')
    monkeypatch.setenv("ANTHROPIC_MODEL", "haiku")
    assert _claude_launch_model(tmp_path) == "haiku"


def test_claude_launch_skips_unreadable_and_modelless_settings(tmp_path):
    _settings(tmp_path / "cwd" / ".claude" / "settings.local.json", "{not json")
    _settings(tmp_path / "cwd" / ".claude" / "settings.json", '{"model": ""}')
    _settings(tmp_path / "store" / "settings.json", '{"model": "sonnet"}')
    assert _claude_launch_model(tmp_path) == "sonnet"


def test_claude_launch_falls_back_to_the_default_model(tmp_path):
    _settings(tmp_path / "store" / "settings.json", '{"theme": "dark"}')
    assert _claude_launch_model(tmp_path) == "default"


@pytest.mark.parametrize(
    ("adapter", "profile", "version"),
    [
        (ClaudeAdapter(), CLAUDE_PROFILE, "2.1.278 (Claude Code)"),
        (PiAdapter(), PI_PROFILE, "0.85.1"),
    ],
)
def test_writer_profile_requires_verified_version(adapter, profile, version, tmp_path):
    class Runner:
        def run(self, request):
            assert request.argv[-1] == "--version"
            return RunResult(0, version.encode(), b"")

    assert adapter.inspect_target(roots(tmp_path), Runner()).require() == profile
    version = "future unknown version"
    assert not adapter.inspect_target(roots(tmp_path), Runner()).supported


def test_pi_tree_selects_native_last_entry_and_explicit_branch(tmp_path):
    rows = pi_records(
        tmp_path,
        [
            {"role": "user", "content": "root"},
            {"role": "assistant", "content": [{"type": "text", "text": "left"}]},
        ],
    )
    rows.append(
        {
            "type": "message",
            "id": "right",
            "parentId": "00000000",
            "timestamp": TIMESTAMP,
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "right"}],
                "stopReason": "stop",
            },
        }
    )
    identity = Identity("pi", SESSION_ID)
    assert read_pi(native.jsonl(rows), identity).history[-1].content == (Text("right"),)
    assert read_pi(native.jsonl(rows), identity, "00000001").history[-1].content == (Text("left"),)
    with pytest.raises(PreservationError, match="Unknown selected branch"):
        read_pi(native.jsonl(rows), identity, "missing")
    rows[-1]["parentId"] = "right"
    with pytest.raises(PreservationError, match="cyclic"):
        read_pi(native.jsonl(rows), identity)


def test_pi_custom_context_and_branch_summary_are_not_extension_state(tmp_path):
    rows = pi_records(tmp_path, [{"role": "user", "content": "root"}])
    rows.extend(
        [
            {
                "type": "custom",
                "id": "state",
                "parentId": "00000000",
                "timestamp": TIMESTAMP,
                "customType": "state",
                "data": {"secret": 2},
            },
            {
                "type": "custom_message",
                "id": "context",
                "parentId": "state",
                "timestamp": TIMESTAMP,
                "customType": "context",
                "content": "keep context",
                "display": False,
            },
            {
                "type": "branch_summary",
                "id": "branch",
                "parentId": "context",
                "timestamp": TIMESTAMP,
                "fromId": "other",
                "summary": "other branch work",
            },
        ]
    )
    result = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert len(result.history) == 2
    assert result.context[1].content == (Text("keep context"),)
    assert result.context[2].content[0].text.endswith("other branch work</summary>")
    assert result.context[1].provenance.evidence == "custom_message:context;display=False"


def pi_compacted(tmp_path, retained_tail=False):
    rows = pi_records(
        tmp_path, [{"role": "user", "content": "old"}, {"role": "user", "content": "retained"}]
    )
    checkpoint = {
        "type": "compaction",
        "id": "compacted",
        "parentId": "00000001",
        "timestamp": TIMESTAMP,
        "summary": "summary",
        "tokensBefore": 42,
        "firstKeptEntryId": "00000001",
    }
    if retained_tail:
        checkpoint.pop("firstKeptEntryId")
        checkpoint["retainedTail"] = [{"role": "user", "content": "embedded replacement"}]
    rows.append(checkpoint)
    rows.append(
        {
            "type": "message",
            "id": "after",
            "parentId": "compacted",
            "timestamp": TIMESTAMP,
            "message": {"role": "user", "content": "after"},
        }
    )
    return read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))


def test_pi_both_checkpoint_forms_preserve_active_context(tmp_path):
    old = pi_compacted(tmp_path)
    assert [item.content[0].text for item in old.context] == [
        SUMMARY_PREFIX + "summary" + SUMMARY_SUFFIX,
        "retained",
        "after",
    ]
    stage = stage_for(PiAdapter(), PI_PROFILE, tmp_path, replace(old, title="Compacted"))
    compare(replace(old, title="Compacted"), PiAdapter().read_stage(stage))
    newer = pi_compacted(tmp_path, True)
    assert newer.checkpoints[0].retained_context[0].content == (Text("embedded replacement"),)
    assert newer.context[1].content == (Text("embedded replacement"),)
    flat = stage_for(PiAdapter(), PI_PROFILE, tmp_path, replace(newer, title="Compacted"))
    readback = PiAdapter().read_stage(flat)
    compare(replace(newer, title="Compacted"), readback, PiAdapter().normalizations(PI_PROFILE))
    assert readback.checkpoints == ()
    assert [item.content[0].text for item in readback.context] == [
        SUMMARY_PREFIX + "summary" + SUMMARY_SUFFIX,
        "embedded replacement",
        "after",
    ]


def test_claude_compaction_preserves_logical_history_and_active_chain(tmp_path):
    rows = claude_records(
        tmp_path,
        [
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": [{"type": "text", "text": "answer"}]},
        ],
    )
    rows.append(
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "boundary",
            "parentUuid": None,
            "logicalParentUuid": "entry-1",
            "sessionId": SESSION_ID,
            "timestamp": TIMESTAMP,
            "compactMetadata": {"trigger": "auto", "preTokens": 4},
        }
    )
    rows.append(
        {
            "type": "user",
            "uuid": "summary",
            "parentUuid": "boundary",
            "sessionId": SESSION_ID,
            "timestamp": TIMESTAMP,
            "isCompactSummary": True,
            "message": {"role": "user", "content": "summary"},
        }
    )
    rows.append(
        {
            "type": "assistant",
            "uuid": "after",
            "parentUuid": "summary",
            "sessionId": SESSION_ID,
            "timestamp": TIMESTAMP,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "after"}]},
        }
    )
    result = read_claude(native.jsonl(rows), Identity("claude-code", SESSION_ID))
    assert [item.content[0].text for item in result.history] == ["old", "answer", "after"]
    assert [item.content[0].text for item in result.context] == ["summary", "after"]
    original = replace(result, title="Compacted")
    stage = stage_for(ClaudeAdapter(), CLAUDE_PROFILE, tmp_path, original)
    compare(original, ClaudeAdapter().read_stage(stage))


def test_claude_retained_history_and_owned_context_roundtrip(tmp_path):
    original = shared()
    summary = Message("summary", "user", (Text("summary"),), original.history[0].provenance)
    checkpoint = Checkpoint("compact", "3", (summary,), ("1", "2", "3"))
    context = native.linked([summary, *original.history])
    original = replace(original, checkpoints=(checkpoint,), context=context)
    stage = stage_for(ClaudeAdapter(), CLAUDE_PROFILE, tmp_path, original)
    compare(
        original, ClaudeAdapter().read_stage(stage), ClaudeAdapter().normalizations(CLAUDE_PROFILE)
    )
    checkpoint = replace(
        checkpoint, retained_message_ids=(), retained_context=(replace(summary, id="retained"),)
    )
    original = replace(
        original,
        checkpoints=(checkpoint,),
        context=native.linked([summary, *checkpoint.retained_context, original.history[-1]]),
    )
    stage = stage_for(ClaudeAdapter(), CLAUDE_PROFILE, tmp_path, original)
    compare(
        original, ClaudeAdapter().read_stage(stage), ClaudeAdapter().normalizations(CLAUDE_PROFILE)
    )


def test_claude_sidechains_progress_explicit_branch_and_replacements(tmp_path):
    rows = claude_records(
        tmp_path,
        [
            {"role": "user", "content": "root"},
            {"role": "assistant", "content": [{"type": "text", "text": "left"}]},
        ],
    )
    rows.append(
        {"type": "progress", "uuid": "progress", "parentUuid": "entry-0", "sessionId": SESSION_ID}
    )
    rows.append(
        {
            **rows[1],
            "uuid": "right",
            "parentUuid": "progress",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "right"}],
                "stopReason": "stop",
            },
        }
    )
    rows.append({**rows[1], "uuid": "side", "isSidechain": True})
    identity = Identity("claude-code", SESSION_ID)
    assert read_claude(native.jsonl(rows), identity).history[-1].content == (Text("right"),)
    assert read_claude(native.jsonl(rows), identity, "entry-1").history[-1].content == (
        Text("left"),
    )
    rows.append(
        {
            "type": "content-replacement",
            "sessionId": SESSION_ID,
            "replacements": [{"unknown": "required content"}],
        }
    )
    with pytest.raises(PreservationError, match="content-replacement"):
        read_claude(native.jsonl(rows), identity)


@pytest.mark.parametrize(
    ("reader", "builder", "agent"),
    [(read_claude, claude_records, "claude-code"), (read_pi, pi_records, "pi")],
)
def test_unknown_blocks_malformed_json_and_incomplete_tools_are_fatal(
    reader, builder, agent, tmp_path
):
    identity = Identity(agent, SESSION_ID)
    rows = builder(
        tmp_path, [{"role": "user", "content": [{"type": "future", "payload": "must preserve"}]}]
    )
    with pytest.raises(PreservationError, match=r"Unsupported .* block"):
        reader(native.jsonl(rows), identity)
    with pytest.raises(PreservationError, match="Invalid native JSONL"):
        reader(native.jsonl(rows) + b"{broken", identity)
    if agent != "claude-code":
        return
    block = {"type": "tool_use", "id": "call", "name": "read", "input": {}}
    messages = [
        {"role": "assistant", "content": [block, {**block, "id": "done"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "done"}]},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": "ok"},
    ]
    rows = builder(tmp_path, messages)
    with pytest.raises(PreservationError, match="Incomplete tool exchanges"):
        reader(native.jsonl(rows), identity)


def test_pi_resolves_an_incomplete_tool_exchange_by_synthesizing_its_result(tmp_path):
    identity = Identity("pi", SESSION_ID)
    block = {"type": "toolCall", "id": "call", "name": "read", "arguments": {}}
    rows = pi_records(tmp_path, [{"role": "assistant", "content": [block]}])
    conversation = read_pi(native.jsonl(rows), identity)
    assert conversation.history[-1].content == (
        ToolResult("call", (Text("No result provided"),), True),
    )


def test_registry_factory_has_independent_capabilities():
    registry = builtin_adapters()
    assert registry.reader("claude") is registry.writer("claude-code")
    assert registry.launcher("pi").executable == "pi"


@pytest.mark.parametrize("excluded", [True, False])
def test_pi_bash_execution_fails_explicitly_for_both_context_modes(tmp_path, excluded):
    rows = pi_records(
        tmp_path,
        [{"role": "bashExecution", "command": "ls", "output": "a", "excludeFromContext": excluded}],
    )
    with pytest.raises(
        PreservationError, match=f"Unsupported Pi bashExecution with excludeFromContext={excluded}"
    ):
        read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
def test_historical_authority_remains_labeled_user_history(adapter, profile, tmp_path):
    original = shared()
    provenance = original.history[0].provenance
    instruction = Message(
        "historical-policy",
        "developer",
        (Instruction("Original project policy", "developer", provenance),),
        provenance,
    )
    history = native.linked([instruction, *original.history])
    original = replace(original, history=history, context=history)
    stage = stage_for(adapter, profile, tmp_path, original)
    compare(original, adapter.read_stage(stage), adapter.normalizations(profile))
    first = next(row["message"] for row in native.records(stage.files[0].data) if "message" in row)
    assert first["role"] == "user"
    assert first["content"][0]["text"].startswith(
        "[Historical developer instruction; origin source:original at message]"
    )


def test_hidden_pi_context_is_staged_in_the_target_model_view(tmp_path):
    rows = pi_records(tmp_path, [{"role": "user", "content": "visible"}])
    rows.append(
        {
            "type": "custom_message",
            "id": "hidden",
            "parentId": "00000000",
            "timestamp": TIMESTAMP,
            "customType": "context",
            "content": "hidden context",
            "display": False,
        }
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert tuple(message.content for message in conversation.history) == ((Text("visible"),),)
    assert tuple(message.content for message in conversation.context) == (
        (Text("visible"),),
        (Text("hidden context"),),
    )
    assert conversation.context[1].hidden is True
    for adapter, profile in ADAPTERS:
        native_stage = stage_for(adapter, profile, tmp_path, conversation)
        staged = adapter.read_stage(native_stage)
        if profile is CLAUDE_PROFILE:
            # Claude has a native hidden form (isMeta): the hidden context stays out of
            # history and comes back marked hidden in context, never a visible row.
            assert tuple(message.content for message in staged.history) == ((Text("visible"),),)
            assert tuple(message.content for message in staged.context) == (
                (Text("visible"),),
                (Text("hidden context"),),
            )
            assert staged.context[1].hidden is True
            hidden_row = next(
                row
                for row in native.records(native_stage.files[0].data)
                if row.get("message", {}).get("content", [{}])[0].get("text") == "hidden context"
            )
            assert hidden_row["isMeta"] is True
        else:
            assert tuple(message.content for message in staged.history) == (
                (Text("visible"),),
                (Text("hidden context"),),
            )
        compare(conversation, staged, adapter.normalizations(profile))


def test_claude_meta_context_remains_hidden_and_selected_after_visible_parent(tmp_path):
    rows = claude_records(
        tmp_path,
        [{"role": "user", "content": "visible"}, {"role": "user", "content": "hidden context"}],
    )
    rows[-1]["isMeta"] = True
    result = read_claude(native.jsonl(rows), Identity("claude-code", SESSION_ID))
    assert tuple(message.content for message in result.history) == ((Text("visible"),),)
    assert tuple(message.content for message in result.context) == (
        (Text("visible"),),
        (Text("hidden context"),),
    )


@pytest.mark.parametrize(("source_adapter", "source_profile"), ADAPTERS)
@pytest.mark.parametrize(("target_adapter", "target_profile"), ADAPTERS)
def test_same_and_cross_agent_source_independence(
    source_adapter, source_profile, target_adapter, target_profile, tmp_path
):
    source_stage = stage_for(source_adapter, source_profile, tmp_path)
    source_path = tmp_path / "source.jsonl"
    source_path.write_bytes(source_stage.files[0].data)
    snapshot = source_adapter.snapshot(
        SourceRequest(source_stage.identity, source_stage.roots, str(source_path))
    )
    source_path.unlink()
    target = stage_for(target_adapter, target_profile, tmp_path, snapshot.conversation)
    compare(
        snapshot.conversation,
        target_adapter.read_stage(target),
        target_adapter.normalizations(target_profile),
    )
    assert target_adapter.read_stage(target).attachments[0].data == b"image bytes"


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
def test_version_preflight_cannot_initialize_the_destination_store(adapter, profile, tmp_path):
    target_roots = roots(tmp_path)
    homes = []

    class Runner:
        def run(self, request):
            environment = dict(request.env)
            home = Path(environment["HOME"])
            assert home != target_roots.home
            assert request.cwd != target_roots.cwd
            (home / "eager-native-startup-config").write_text("probe only")
            homes.append(home)
            version = "2.1.278 (Claude Code)" if profile.agent == "claude-code" else "0.85.1"
            return RunResult(0, version.encode(), b"")

    assert adapter.inspect_target(target_roots, Runner()).supported
    assert list(tmp_path.iterdir()) == []
    assert all(not home.exists() for home in homes)


@pytest.mark.parametrize("reason", ["pending", "future", "", None])
@pytest.mark.parametrize("error_message", [None, ""])
def test_pi_rejects_incomplete_and_unknown_assistant_states(tmp_path, reason, error_message):
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": "partial answer"}],
        "stopReason": reason,
    }
    if error_message is not None:
        message["errorMessage"] = error_message
    rows = pi_records(tmp_path, [{"role": "user", "content": "question"}, message])
    with pytest.raises(PreservationError, match="Pi assistant stopReason"):
        read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))


@pytest.mark.parametrize("reason", ["aborted", "error"])
def test_pi_drops_aborted_or_error_assistants_from_both_streams(tmp_path, reason):
    rows = pi_records(
        tmp_path,
        [
            {"role": "user", "content": "question"},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "partial answer"}],
                "stopReason": reason,
            },
        ],
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert [message.content for message in conversation.history] == [(Text("question"),)]
    assert [message.content for message in conversation.context] == [(Text("question"),)]


@pytest.mark.parametrize("reason", ["aborted", "error"])
def test_pi_synthesizes_no_result_for_calls_pending_before_a_dropped_turn(tmp_path, reason):
    rows = pi_records(
        tmp_path,
        [
            {
                "role": "assistant",
                "content": [{"type": "toolCall", "id": "a", "name": "read", "arguments": {}}],
                "stopReason": "toolUse",
            },
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "gone"}],
                "stopReason": reason,
            },
        ],
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert len(conversation.history) == 2
    synthetic = conversation.history[-1]
    assert synthetic.content == (ToolResult("a", (Text("No result provided"),), True),)
    assert synthetic.provenance.origin == "harness"
    assert conversation.context[-1] == synthetic


@pytest.mark.parametrize("reason", ["aborted", "error"])
def test_pi_refuses_dropped_turn_whose_calls_were_answered_later(tmp_path, reason):
    rows = pi_records(
        tmp_path,
        [
            {
                "role": "assistant",
                "content": [{"type": "toolCall", "id": "a", "name": "read", "arguments": {}}],
                "stopReason": reason,
            },
            {
                "role": "toolResult",
                "toolCallId": "a",
                "toolName": "read",
                "content": [{"type": "text", "text": "late result"}],
                "isError": False,
            },
        ],
    )
    with pytest.raises(PreservationError, match="answered later"):
        read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))


@pytest.mark.parametrize(
    ("kind", "row_extra"),
    [
        ("custom_message", {"customType": "note", "content": "keep going", "display": True}),
        ("branch_summary", {"fromId": "other", "summary": "other branch work"}),
        ("compaction", {"summary": "summary", "tokensBefore": 0, "firstKeptEntryId": "boundary"}),
    ],
)
def test_pi_closes_pending_tool_call_before_custom_branch_and_compaction_entries(
    tmp_path, kind, row_extra
):
    rows = pi_records(
        tmp_path,
        [
            {
                "role": "assistant",
                "content": [{"type": "toolCall", "id": "a", "name": "read", "arguments": {}}],
                "stopReason": "toolUse",
            }
        ],
    )
    rows.append(
        {
            "type": kind,
            "id": "boundary",
            "parentId": "00000000",
            "timestamp": TIMESTAMP,
            **row_extra,
        }
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    synthetic = conversation.history[1]
    assert synthetic.content == (ToolResult("a", (Text("No result provided"),), True),)
    assert synthetic.provenance.origin == "harness"


def test_pi_drops_system_messages_as_regenerated_harness_bootstrap(tmp_path):
    rows = pi_records(
        tmp_path,
        [
            {"role": "system", "content": "current environment and tool catalog"},
            {"role": "user", "content": "question"},
        ],
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert [message.content for message in conversation.history] == [(Text("question"),)]
    assert [message.content for message in conversation.context] == [(Text("question"),)]


def test_pi_ignores_usage_entries(tmp_path):
    rows = pi_records(tmp_path, [{"role": "user", "content": "question"}])
    rows.append(
        {
            "type": "usage",
            "id": "usage-1",
            "parentId": "00000000",
            "timestamp": TIMESTAMP,
            "kind": "turn",
            "provider": "anthropic",
            "model": "claude-sonnet-4-5",
            "usage": {"input": 10, "output": 5},
        }
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert [message.content for message in conversation.history] == [(Text("question"),)]


def test_pi_context_edit_replaces_target_content_leaving_history_intact(tmp_path):
    rows = pi_records(tmp_path, [{"role": "user", "content": "original"}])
    rows.append(
        {
            "type": "context_edit",
            "id": "edit",
            "parentId": "00000000",
            "timestamp": TIMESTAMP,
            "targetId": "00000000",
            "replacement": {"content": "edited"},
        }
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert conversation.history[0].content == (Text("original"),)
    assert conversation.context[0].content == (Text("edited"),)


def test_pi_context_edit_null_removes_target_from_context_only(tmp_path):
    rows = pi_records(
        tmp_path, [{"role": "user", "content": "keep"}, {"role": "user", "content": "drop"}]
    )
    rows.append(
        {
            "type": "context_edit",
            "id": "edit",
            "parentId": "00000001",
            "timestamp": TIMESTAMP,
            "targetId": "00000001",
            "replacement": None,
        }
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert [message.content[0].text for message in conversation.history] == ["keep", "drop"]
    assert [message.content[0].text for message in conversation.context] == ["keep"]


def test_pi_context_edit_unknown_target_fails_explicitly(tmp_path):
    rows = pi_records(tmp_path, [{"role": "user", "content": "keep"}])
    rows.append(
        {
            "type": "context_edit",
            "id": "edit",
            "parentId": "00000000",
            "timestamp": TIMESTAMP,
            "targetId": "missing",
            "replacement": None,
        }
    )
    with pytest.raises(PreservationError, match="context_edit targets an unknown entry"):
        read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))


def test_pi_context_edit_applies_to_retained_window_and_tail_after_checkpoint(tmp_path):
    rows = pi_records(
        tmp_path, [{"role": "user", "content": "old"}, {"role": "user", "content": "retained"}]
    )
    rows.append(
        {
            "type": "compaction",
            "id": "compacted",
            "parentId": "00000001",
            "timestamp": TIMESTAMP,
            "summary": "summary",
            "tokensBefore": 42,
            "firstKeptEntryId": "00000001",
        }
    )
    rows.append(
        {
            "type": "message",
            "id": "after",
            "parentId": "compacted",
            "timestamp": TIMESTAMP,
            "message": {"role": "user", "content": "after"},
        }
    )
    rows.append(
        {
            "type": "context_edit",
            "id": "edit-retained",
            "parentId": "after",
            "timestamp": TIMESTAMP,
            "targetId": "00000001",
            "replacement": {"content": "EDITED RETAINED CONTENT"},
        }
    )
    rows.append(
        {
            "type": "context_edit",
            "id": "edit-tail",
            "parentId": "edit-retained",
            "timestamp": TIMESTAMP,
            "targetId": "after",
            "replacement": {"content": "EDITED TAIL CONTENT"},
        }
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert [item.content[0].text for item in conversation.context] == [
        SUMMARY_PREFIX + "summary" + SUMMARY_SUFFIX,
        "EDITED RETAINED CONTENT",
        "EDITED TAIL CONTENT",
    ]
    assert conversation.history[1].content == (Text("retained"),)


def read_pi_chain(tmp_path, entries):
    rows = pi_records(tmp_path, [{"role": "user", "content": "root"}])
    parent = rows[-1]["id"]
    for entry in entries:
        rows.append({"parentId": parent, "timestamp": TIMESTAMP, **entry})
        parent = entry["id"]
    return read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))


def pi_user(key, text):
    return {"type": "message", "id": key, "message": {"role": "user", "content": text}}


def pi_hidden(key, text):
    return {
        "type": "custom_message",
        "id": key,
        "customType": "notify",
        "content": text,
        "display": False,
    }


def pi_call(key, call_id, reason="toolUse"):
    block = {"type": "toolCall", "id": call_id, "name": "read", "arguments": {}}
    return {
        "type": "message",
        "id": key,
        "message": {"role": "assistant", "content": [block], "stopReason": reason},
    }


def pi_compaction(first_kept=None, key="compacted", **extra):
    return {
        "type": "compaction",
        "id": key,
        "summary": key,
        "tokensBefore": 42,
        **({"firstKeptEntryId": first_kept} if first_kept else {}),
        **extra,
    }


def pi_edit(key, target, replacement=None):
    return {"type": "context_edit", "id": key, "targetId": target, "replacement": replacement}


def text_visibility(messages):
    return [(message.content[0].text, message.hidden) for message in messages]


def summary_of(key):
    return (SUMMARY_PREFIX + key + SUMMARY_SUFFIX, False)


def test_pi_hidden_custom_context_follows_the_checkpoint_model_view(tmp_path):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_hidden("early", "early note"),
            pi_user("old", "old"),
            pi_user("kept", "retained"),
            pi_hidden("kept-note", "kept note"),
            pi_compaction("kept"),
            pi_user("after", "after"),
            pi_hidden("after-note", "after note"),
        ],
    )
    assert text_visibility(conversation.history) == [
        ("root", False),
        ("old", False),
        ("retained", False),
        ("after", False),
    ]
    assert text_visibility(conversation.context) == [
        summary_of("compacted"),
        ("retained", False),
        ("kept note", True),
        ("after", False),
        ("after note", True),
    ]
    checkpoint = conversation.checkpoints[-1]
    assert text_visibility(checkpoint.retained_context) == [
        ("retained", False),
        ("kept note", True),
    ]
    assert text_visibility(checkpoint.following_context) == [("after", False), ("after note", True)]


def test_pi_checkpoint_kept_from_a_hidden_custom_message(tmp_path):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_user("old", "old"),
            pi_hidden("first", "first note"),
            pi_user("kept", "kept"),
            pi_compaction("first"),
            pi_user("after", "after"),
        ],
    )
    assert text_visibility(conversation.context) == [
        summary_of("compacted"),
        ("first note", True),
        ("kept", False),
        ("after", False),
    ]


def test_pi_latest_checkpoint_keeps_hidden_context_from_its_own_window(tmp_path):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_hidden("early", "early note"),
            pi_user("a", "a"),
            pi_compaction("a", key="first"),
            pi_hidden("between", "between note"),
            pi_user("b", "b"),
            pi_compaction("between", key="second"),
            pi_user("after", "after"),
        ],
    )
    assert text_visibility(conversation.context) == [
        summary_of("second"),
        ("between note", True),
        ("b", False),
        ("after", False),
    ]


def test_pi_embedded_retained_tail_keeps_hidden_flags(tmp_path):
    tail = [
        {"role": "user", "content": "embedded"},
        {"role": "custom", "customType": "notify", "content": "tail note", "display": False},
    ]
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_hidden("before", "before note"),
            pi_user("old", "old"),
            pi_compaction(retainedTail=tail),
            pi_user("after", "after"),
            pi_hidden("after-note", "after note"),
        ],
    )
    checkpoint = conversation.checkpoints[-1]
    assert text_visibility(checkpoint.retained_context) == [
        ("embedded", False),
        ("tail note", True),
    ]
    assert text_visibility(checkpoint.following_context) == [("after", False), ("after note", True)]
    assert text_visibility(conversation.context)[1:] == [
        ("embedded", False),
        ("tail note", True),
        ("after", False),
        ("after note", True),
    ]


@pytest.mark.parametrize("replacement", [None, {"content": "edited note"}])
def test_pi_context_edit_of_a_retained_hidden_note(tmp_path, replacement):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_user("kept", "retained"),
            pi_hidden("note", "kept note"),
            pi_compaction("kept"),
            pi_user("after", "after"),
            pi_edit("edit", "note", replacement),
        ],
    )
    edited = [] if replacement is None else [("edited note", True)]
    assert text_visibility(conversation.context)[1:] == [
        ("retained", False),
        *edited,
        ("after", False),
    ]


def test_pi_retained_window_emptied_by_an_edit_keeps_nothing(tmp_path):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_user("old", "old"),
            pi_hidden("note", "kept note"),
            pi_compaction("note"),
            pi_user("after", "after"),
            pi_edit("edit", "note"),
        ],
    )
    checkpoint = conversation.checkpoints[-1]
    assert (checkpoint.retained_message_ids, checkpoint.retained_context) == ((), None)
    assert text_visibility(conversation.context) == [summary_of("compacted"), ("after", False)]


def hidden_compacted(tmp_path):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_user("old", "old"),
            pi_user("kept", "retained"),
            pi_hidden("kept-note", "kept note"),
            pi_compaction("kept"),
            pi_user("after", "after"),
            pi_hidden("after-note", "after note"),
        ],
    )
    return replace(conversation, title="Compacted")


def test_pi_hidden_checkpoint_context_converts_to_claude_natively(tmp_path):
    original = hidden_compacted(tmp_path)
    adapter = ClaudeAdapter()
    stage = stage_for(adapter, CLAUDE_PROFILE, tmp_path, original)
    readback = adapter.read_stage(stage)
    compare(original, readback, stage.normalizations)
    assert len(readback.checkpoints) == 1
    assert text_visibility(readback.context)[1:] == text_visibility(original.context)[1:]
    rows = native.records(stage.files[0].data)
    meta = [
        row["message"]["content"][0]["text"]
        for row in rows
        if row.get("isMeta") and row.get("type") == "user"
    ]
    assert meta == ["kept note", "after note"]


def test_pi_hidden_checkpoint_context_roundtrips_through_pi_as_its_model_view(tmp_path):
    original = hidden_compacted(tmp_path)
    adapter = PiAdapter()
    stage = stage_for(adapter, PI_PROFILE, tmp_path, original)
    readback = adapter.read_stage(stage)
    compare(original, readback, stage.normalizations)
    assert "flattened-checkpoint" in [item.kind for item in stage.normalizations]
    assert [item.content[0].text for item in readback.history[-4:]] == [
        "retained",
        "kept note",
        "after",
        "after note",
    ]


def test_pi_retained_window_keeps_the_synthetic_result_of_an_unanswered_call(tmp_path):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_user("old", "old"),
            pi_call("call", "a"),
            pi_user("next", "next"),
            pi_compaction("call"),
            pi_user("after", "after"),
        ],
    )
    assert [message.role for message in conversation.context[1:]] == [
        "assistant",
        "tool",
        "user",
        "user",
    ]
    assert conversation.context[2].content == (
        ToolResult("a", (Text("No result provided"),), True),
    )
    assert conversation.checkpoints[-1].retained_message_ids == (
        "call",
        "no-result-a",
        "next",
    )
    stage = stage_for(PiAdapter(), PI_PROFILE, tmp_path, replace(conversation, title="Compacted"))
    assert len(PiAdapter().read_stage(stage).checkpoints) == 1


def test_pi_removing_an_unanswered_call_leaves_no_synthetic_result(tmp_path):
    conversation = read_pi_chain(
        tmp_path,
        [
            pi_user("old", "old"),
            pi_call("call", "a"),
            pi_user("next", "next"),
            pi_compaction("call"),
            pi_user("after", "after"),
            pi_edit("edit", "call"),
        ],
    )
    assert [message.role for message in conversation.context[1:]] == ["user", "user"]
    assert [message.role for message in conversation.history] == [
        "user",
        "user",
        "assistant",
        "tool",
        "user",
        "user",
    ]


@pytest.mark.parametrize("reason", ["aborted", "error"])
@pytest.mark.parametrize("replacement", [None, {"content": "revived"}])
def test_pi_context_edit_of_a_dropped_turn_is_a_no_op(tmp_path, reason, replacement):
    failed = {
        "type": "message",
        "id": "failed",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "partial"}],
            "stopReason": reason,
        },
    }
    edited = read_pi_chain(
        tmp_path, [failed, pi_edit("edit", "failed", replacement), pi_user("next", "next")]
    )
    plain = read_pi_chain(tmp_path, [failed, pi_user("next", "next")])
    expected = [("root", False), ("next", False)]
    assert text_visibility(edited.context) == text_visibility(plain.context) == expected
    assert text_visibility(edited.history) == text_visibility(plain.history) == expected


@pytest.mark.parametrize("target", [[], {"id": "x"}])
def test_pi_context_edit_with_a_malformed_target_fails_explicitly(tmp_path, target):
    with pytest.raises(PreservationError, match="context_edit targets an unknown entry"):
        read_pi_chain(tmp_path, [pi_edit("edit", target)])


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
@pytest.mark.parametrize("with_text", [True, False])
def test_assistant_images_fail_before_staging(adapter, profile, tmp_path, with_text):
    original = shared()
    content = (Text("answer"), AttachmentRef("img")) if with_text else (AttachmentRef("img"),)
    history = (replace(original.history[0], role="assistant", content=content, parent_id=None),)
    original = replace(original, history=history, context=history)
    with pytest.raises(PreservationError, match="assistant images are unsupported"):
        stage_for(adapter, profile, tmp_path, original)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("reader", "builder", "agent"),
    [(read_pi, pi_records, "pi"), (read_claude, claude_records, "claude-code")],
)
def test_source_assistant_images_fail_explicitly(reader, builder, agent, tmp_path):
    image = (
        {"type": "image", "data": "eA==", "mimeType": "image/png"}
        if agent == "pi"
        else {
            "type": "image",
            "source": {"type": "base64", "data": "eA==", "media_type": "image/png"},
        }
    )
    rows = builder(tmp_path, [{"role": "assistant", "content": [image]}])
    with pytest.raises(PreservationError, match="assistant images are unsupported"):
        reader(native.jsonl(rows), Identity(agent, SESSION_ID))


@pytest.mark.parametrize("interruption_role", ["user", "assistant"])
def test_pi_rejects_tool_exchange_interruption_in_writer_and_reader(tmp_path, interruption_role):
    original = shared()
    interruption = replace(
        original.history[-1],
        id="interrupt",
        role=interruption_role,
        content=(Text("interruption"),),
    )
    history = native.linked([*original.history[:2], interruption, *original.history[2:]])
    original = replace(original, history=history, context=history)
    with pytest.raises(PreservationError, match=r"tool results must follow.*contiguously"):
        stage_for(PiAdapter(), PI_PROFILE, tmp_path, original)
    rows = pi_records(
        tmp_path,
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Checking"},
                    {"type": "toolCall", "id": "a", "name": "read", "arguments": {}},
                ],
            },
            {"role": interruption_role, "content": [{"type": "text", "text": "interruption"}]},
            {
                "role": "toolResult",
                "toolCallId": "a",
                "toolName": "read",
                "content": [{"type": "text", "text": "result"}],
                "isError": False,
            },
        ],
    )
    with pytest.raises(PreservationError, match="answered later"):
        read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))


@pytest.mark.parametrize("interruption_role", ["user", "assistant"])
def test_pi_synthesizes_no_result_for_a_call_interrupted_and_never_answered(
    tmp_path, interruption_role
):
    rows = pi_records(
        tmp_path,
        [
            {
                "role": "assistant",
                "content": [{"type": "toolCall", "id": "a", "name": "read", "arguments": {}}],
                "stopReason": "toolUse",
            },
            {"role": interruption_role, "content": [{"type": "text", "text": "moving on"}]},
        ],
    )
    conversation = read_pi(native.jsonl(rows), Identity("pi", SESSION_ID))
    assert conversation.history[1].content == (
        ToolResult("a", (Text("No result provided"),), True),
    )
    assert conversation.history[2].content == (Text("moving on"),)
    assert conversation.context == conversation.history


def test_pi_supports_prose_with_calls_and_contiguous_multiple_results(tmp_path):
    rows = pi_records(
        tmp_path,
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Checking both"},
                    {"type": "toolCall", "id": "a", "name": "read", "arguments": {}},
                    {"type": "toolCall", "id": "b", "name": "read", "arguments": {}},
                ],
                "stopReason": "toolUse",
            },
            {
                "role": "toolResult",
                "toolCallId": "a",
                "toolName": "read",
                "content": [{"type": "text", "text": "first"}],
                "isError": False,
            },
            {
                "role": "toolResult",
                "toolCallId": "b",
                "toolName": "read",
                "content": [{"type": "text", "text": "second"}],
                "isError": True,
            },
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "done"}],
                "stopReason": "length",
            },
        ],
    )
    source = replace(read_pi(native.jsonl(rows), Identity("pi", SESSION_ID)), title="Ordered tools")
    stage = stage_for(PiAdapter(), PI_PROFILE, tmp_path, source)
    compare(source, PiAdapter().read_stage(stage))
    assert source.history[0].content[0] == Text("Checking both")
    assert [message.content[0].call_id for message in source.history[1:3]] == ["a", "b"]


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
@pytest.mark.parametrize("value", ["2020-01-02T03:04:05.000Z", "1577934245000"])
def test_native_historical_timestamps_survive_import(adapter, profile, tmp_path, value):
    original = shared()
    historical = HistoricalTimestamp(
        value, Provenance("native", Identity("pi", "old"), "old timestamp")
    )
    history = tuple(replace(message, timestamp=historical) for message in original.history)
    original = replace(original, history=history, context=history)
    before = datetime.now(UTC)
    stage = stage_for(adapter, profile, tmp_path, original)
    after = datetime.now(UTC)
    rows = native.records(stage.files[0].data)
    native_messages = [row for row in rows if "message" in row]
    expected = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert all(datetime.fromisoformat(row["timestamp"]) == expected for row in native_messages)
    if profile.agent == "pi":
        assert all(row["message"]["timestamp"] == 1577934245000 for row in native_messages)
    created = datetime.fromisoformat(rows[0]["timestamp"])
    assert before.timestamp() - 0.001 <= created.timestamp() <= after.timestamp()
    compare(original, adapter.read_stage(stage), adapter.normalizations(profile))


@pytest.mark.parametrize(("adapter", "profile"), ADAPTERS)
def test_unrepresentable_historical_time_is_not_silently_redated(adapter, profile, tmp_path):
    original = shared()
    historical = HistoricalTimestamp("yesterday afternoon", original.history[0].provenance)
    history = tuple(replace(message, timestamp=historical) for message in original.history)
    original = replace(original, history=history, context=history)
    with pytest.raises(PreservationError, match="Cannot preserve native historical timestamp"):
        stage_for(adapter, profile, tmp_path, original)


def test_claude_failed_images_refused_in_source_and_target(tmp_path):
    original = shared()
    history = tuple(
        replace(
            message,
            content=tuple(
                replace(item, is_error=True) if isinstance(item, ToolResult) else item
                for item in message.content
            ),
        )
        for message in original.history
    )
    with pytest.raises(PreservationError, match="strips failed tool-result images"):
        stage_for(
            ClaudeAdapter(),
            CLAUDE_PROFILE,
            tmp_path,
            replace(original, history=history, context=history),
        )
    stage = stage_for(ClaudeAdapter(), CLAUDE_PROFILE, tmp_path)
    rows = native.records(stage.files[0].data)
    result = next(
        row
        for row in rows
        if row.get("message", {}).get("content", [{}])[0].get("type") == "tool_result"
    )
    result["message"]["content"][0]["is_error"] = True
    with pytest.raises(PreservationError, match="strips failed tool-result images"):
        read_claude(native.jsonl(rows), stage.identity)


def test_claude_textual_failure_and_successful_images_preserved(tmp_path):
    original = shared()
    extra = [
        Message(
            "error-call",
            "assistant",
            (ToolCall("error", "read", "{}", "json"),),
            original.history[0].provenance,
        ),
        Message(
            "error-result",
            "tool",
            (ToolResult("error", (Text("permission denied"),), True),),
            original.history[0].provenance,
        ),
    ]
    history = native.linked([*original.history, *extra])
    original = replace(original, history=history, context=history)
    stage = stage_for(ClaudeAdapter(), CLAUDE_PROFILE, tmp_path, original)
    compare(
        original, ClaudeAdapter().read_stage(stage), ClaudeAdapter().normalizations(CLAUDE_PROFILE)
    )
    rows = native.records(stage.files[0].data)
    images = [image for row in rows for image in _images(row.get("message", {}).get("content"))]
    assert [set(image) for image in images] == [{"type", "source"}, {"type", "source"}]
    assert ClaudeAdapter().read_stage(stage).attachments[0].name == "capture.png"


@pytest.mark.parametrize("field,value", [("sha256", "0" * 64), ("media_type", "image/jpeg")])
def test_claude_attachment_annotations_validate_native_bytes_and_mime(tmp_path, field, value):
    stage = stage_for(ClaudeAdapter(), CLAUDE_PROFILE, tmp_path)
    rows = native.records(stage.files[0].data)
    first = next(row for row in rows if row.get("ringleaderAttachments"))
    first["ringleaderAttachments"][0][field] = value
    with pytest.raises(PreservationError, match="disagrees with native bytes or MIME"):
        read_claude(native.jsonl(rows), stage.identity)
