import json
import sqlite3

import pytest
from ringleader import export, refresh, registry, scanner
from ringleader.scanner import scan
from ringleader.sources.devin import DevinSource

from devin_helpers import (
    T0,
    add_chain,
    add_node,
    add_session,
    create,
    message,
    prompt,
    reply,
)

NOW = "2026-12-05T12:00:00+00:00"


def _parse(source, session_id):
    ref = next(r for r in source.discover() if r.source_ref == session_id)
    return source.parse(ref)


def _store(tmp_path):
    return create(tmp_path / "devin" / "cli" / "sessions.db")


def test_discover_yields_one_source_owned_ref_per_session_row(tmp_path):
    db = _store(tmp_path)
    add_session(db, "serious-camp", last=T0 + 60)
    add_session(db, "zesty-gram", last=T0 + 120)

    refs = list(DevinSource(db_path=db).discover())

    assert [(r.source, r.source_ref, r.file) for r in refs] == [
        ("devin", "serious-camp", None),
        ("devin", "zesty-gram", None),
    ]
    assert refs[1].mtime == "2026-11-30T00:55:20+00:00"


def test_parse_reads_title_cwd_start_and_the_kept_conversation(tmp_path):
    db = _store(tmp_path)
    head = add_chain(
        db,
        "serious-camp",
        [
            message("system", "You are Devin", source="sysprompt"),
            prompt("restore opencode support"),
            reply("Looking at the reader now."),
            message("tool", "src/sources/opencode.rs"),
            prompt("go"),
            reply("Done."),
        ],
    )
    add_session(db, "serious-camp", cwd="/work/slimetrail", title=" Restore OpenCode ", head=head)

    session = _parse(DevinSource(db_path=db), "serious-camp")

    assert (session.custom_title, session.cwd, session.started_at) == (
        "Restore OpenCode",
        "/work/slimetrail",
        "2026-11-30T00:53:20+00:00",
    )
    assert session.message_count == 4
    assert session.last_prompt == "go"
    assert session.tail_text == (
        "USER: restore opencode support\nASSISTANT: Looking at the reader now.\n"
        "USER: go\nASSISTANT: Done."
    )


def test_injected_user_messages_are_not_prompts(tmp_path):
    db = _store(tmp_path)
    head = add_chain(
        db,
        "s",
        [
            prompt("explore the repo"),
            message("user", "Find the config loader", source="subagent_task", is_user_input=True),
            message("user", "Summarize the conversation", source="user"),
            reply("It is in config.rs"),
        ],
    )
    add_session(db, "s", head=head)

    session = _parse(DevinSource(db_path=db), "s")

    assert session.tail_text == "USER: explore the repo\nASSISTANT: It is in config.rs"
    assert session.message_count == 2


def test_a_reverted_branch_off_the_main_chain_is_left_out(tmp_path):
    db = _store(tmp_path)
    add_chain(db, "s", [prompt("first"), reply("one")])
    add_node(db, "s", 2, 1, prompt("abandoned"))
    add_node(db, "s", 3, 2, reply("abandoned reply"))
    add_node(db, "s", 4, 1, prompt("kept"))
    add_node(db, "s", 5, 4, reply("kept reply"))
    add_session(db, "s", head=5)

    session = _parse(DevinSource(db_path=db), "s")

    assert session.tail_text == "USER: first\nASSISTANT: one\nUSER: kept\nASSISTANT: kept reply"


def test_compaction_restores_the_summarised_turns_and_drops_their_copies(tmp_path):
    """The shape observed in a real store: the compaction node shares the system prefix,
    points back at the old head, and the turn after it re-sends a copy of an earlier one."""
    db = _store(tmp_path)
    add_chain(db, "s", [message("system", "You are Devin"), prompt("before"), reply("early")])
    summary = message("system", "You are continuing work", source="compaction")
    add_node(db, "s", 3, 0, summary, summarized_from=2)
    add_node(db, "s", 4, 3, prompt("before"), prior_ids=[1])
    add_node(db, "s", 5, 4, prompt("after"))
    add_node(db, "s", 6, 5, reply("late"))
    add_session(db, "s", head=6)

    session = _parse(DevinSource(db_path=db), "s")

    assert session.tail_text == "USER: before\nASSISTANT: early\nUSER: after\nASSISTANT: late"
    assert session.message_count == 4


def test_subagent_turns_stay_out_of_the_parent_conversation(tmp_path):
    db = _store(tmp_path)
    head = add_chain(db, "s", [prompt("delegate this"), reply("Delegated.")])
    add_node(
        db, "s", 10, None, message("user", "explore", source="subagent_task", is_user_input=True)
    )
    add_node(db, "s", 11, 10, reply("subagent findings"))
    with sqlite3.connect(db) as connection:
        connection.execute("INSERT INTO subagent_heads VALUES ('s', 'c60f7cde', 11, ?)", (T0,))
    connection.close()
    add_session(db, "s", head=head)

    refs = list(DevinSource(db_path=db).discover())
    session = DevinSource(db_path=db).parse(refs[0])

    assert [r.source_ref for r in refs] == ["s"]
    assert session.tail_text == "USER: delegate this\nASSISTANT: Delegated."


def test_malformed_nodes_are_skipped_not_fatal(tmp_path):
    db = _store(tmp_path)
    add_node(db, "s", 0, None, prompt("hello"))
    add_node(db, "s", 1, 0, "{not json")
    add_node(db, "s", 2, 1, json.dumps(["a", "list"]))
    add_node(db, "s", 3, 2, reply("still here"))
    add_session(db, "s", head=3)

    session = _parse(DevinSource(db_path=db), "s")

    assert session.tail_text == "USER: hello\nASSISTANT: still here"


@pytest.mark.parametrize("head", [None, 99])
def test_a_missing_chain_head_gives_an_empty_conversation(tmp_path, head):
    db = _store(tmp_path)
    add_chain(db, "s", [prompt("orphan")])
    add_session(db, "s", title="Probe", head=head)

    session = _parse(DevinSource(db_path=db), "s")

    assert (session.custom_title, session.message_count, session.tail_text) == ("Probe", 0, "")


def test_a_cycle_in_the_parent_links_ends_the_walk(tmp_path):
    db = _store(tmp_path)
    add_node(db, "s", 0, 1, prompt("loop a"))
    add_node(db, "s", 1, 0, reply("loop b"))
    add_session(db, "s", head=1)

    assert _parse(DevinSource(db_path=db), "s").tail_text == "USER: loop a\nASSISTANT: loop b"


def test_tail_text_is_capped(tmp_path):
    db = _store(tmp_path)
    head = add_chain(db, "s", [prompt("x" * 5000), reply("y" * 5000)])
    add_session(db, "s", head=head)

    session = _parse(DevinSource(db_path=db), "s")

    assert len(session.tail_text) == 6000
    assert session.tail_text.endswith("y" * 5000)


def test_fingerprint_changes_when_a_node_is_added_or_the_title_changes(tmp_path):
    db = _store(tmp_path)
    head = add_chain(db, "s", [prompt("hello")])
    add_session(db, "s", head=head)
    source = DevinSource(db_path=db)
    first = next(source.discover())
    add_node(db, "s", 1, 0, reply("hi"))
    second = next(source.discover())
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE sessions SET title = 'Renamed' WHERE id = 's'")
    connection.close()
    third = next(source.discover())

    assert len({first.fingerprint, second.fingerprint, third.fingerprint}) == 3
    assert second.size_bytes > first.size_bytes


def test_scan_cache_reparses_only_the_changed_session(tmp_path, monkeypatch):
    db = _store(tmp_path)
    add_session(db, "a", head=add_chain(db, "a", [prompt("first")]))
    add_session(db, "b", head=add_chain(db, "b", [prompt("other")]))
    source = DevinSource(db_path=db)
    real_parse = source.parse
    parsed = []

    def record_parse(ref):
        parsed.append(ref.source_ref)
        return real_parse(ref)

    monkeypatch.setattr(source, "parse", record_parse)
    reg = registry.reconcile(
        registry.empty_registry(), scan(sources=[source], git_resolver=lambda cwd: None), NOW
    )
    parsed.clear()
    add_node(db, "a", 1, 0, prompt("later"))
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE sessions SET main_chain_id = 1 WHERE id = 'a'")
    connection.close()

    sessions = scan(sources=[source], cached_threads=reg["threads"], git_resolver=lambda cwd: None)

    assert parsed == ["a"]
    assert {s.session_id: s.last_prompt for s in sessions} == {"a": "later", "b": "other"}


def test_render_conversation_routes_through_the_devin_store(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    db = _store(tmp_path)
    add_session(db, "s", head=add_chain(db, "s", [prompt("question"), reply("answer")]))
    thread = {"source": "devin", "sourceRef": "s", "sessionId": "s", "file": None}

    assert export.render_conversation(thread) == ("## USER\n\nquestion\n\n## ASSISTANT\n\nanswer\n")


def test_available_needs_the_schema_and_an_unlocked_store(tmp_path):
    wrong = tmp_path / "wrong.db"
    sqlite3.connect(wrong).close()
    db = _store(tmp_path)
    lock = sqlite3.connect(db)
    lock.execute("BEGIN EXCLUSIVE")
    try:
        assert DevinSource(db_path=tmp_path / "missing.db").available() is False
        assert DevinSource(db_path=wrong).available() is False
        assert DevinSource(db_path=db).available() is False
    finally:
        lock.rollback()
        lock.close()
    assert DevinSource(db_path=db).available() is True


def test_scanner_finds_the_store_under_xdg_data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    add_session(_store(tmp_path), "s")

    assert scanner.source_by_name("devin").root == tmp_path / "devin" / "cli" / "sessions.db"
    assert "devin" in {source.name for source in scanner.active_sources()}


def test_a_locked_store_keeps_its_cached_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    db = _store(tmp_path)
    add_session(db, "s", head=add_chain(db, "s", [prompt("hello")]))
    registry_path = tmp_path / "registry.json"
    refresh.auto_refresh(registry_path, NOW, git_resolver=lambda cwd: None)
    lock = sqlite3.connect(db)
    lock.execute("BEGIN EXCLUSIVE")
    try:
        reg, _note = refresh.auto_refresh(
            registry_path, "2026-12-05T12:01:00+00:00", git_resolver=lambda cwd: None
        )
    finally:
        lock.rollback()
        lock.close()

    assert [t["sessionId"] for t in reg["threads"] if t.get("source") == "devin"] == ["s"]
    assert reg["deleted"] == []


def test_the_store_is_opened_read_only(tmp_path):
    db = _store(tmp_path)
    add_session(db, "s", head=add_chain(db, "s", [prompt("hello")]))
    before = db.read_bytes()
    source = DevinSource(db_path=db)

    list(source.discover())
    _parse(source, "s")
    source.render_conversation("s")

    assert db.read_bytes() == before
