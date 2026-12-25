import json
import os
import subprocess
from pathlib import Path

import pytest
from ringleader import contentsearch, jsonout, refresh, registry, searchview, slimetrail, slug
from ringleader.agents import display_agent
from ringleader.commands import search as search_cmd
from ringleader.slimetrail import (
    Diagnostic,
    Hit,
    SearchOutcome,
    SearchRequest,
    SlimetrailError,
    SlimetrailNotStaged,
    SlimetrailTimeout,
    SlimetrailUnavailable,
    Snippet,
)

NOW = "2026-12-11T12:00:00+00:00"


def _hit(agent="codex", sid="t1", **kw):
    texts = kw.pop("snippets", ("[user/message] the flaky test",))
    locations = kw.pop("snippet_locations", tuple(range(2, 2 + len(texts))))
    fields = {
        "agent": agent,
        "id": sid,
        "ref": f"{display_agent(agent)}:{sid}",
        "title": None,
        "cwd": "/w/api",
        "last_ts": "2026-12-09T12:00:00Z",
        "parent": None,
        "archived": False,
        "matches": 1,
        "snippets": tuple(Snippet(t, loc) for t, loc in zip(texts, locations, strict=True)),
        "first_match_ts": "2026-12-09T11:00:00Z",
    }
    fields.update(kw)
    return Hit(**fields)


def _thread(sid, source="codex", **kw):
    thread = {
        "sessionId": sid,
        "source": source,
        "project": "/w/api",
        "status": "unfinished",
        "decision": None,
        "mtime": "2026-12-08T12:00:00+00:00",
        "title": None,
        "suggestedName": None,
        "sizeBytes": 10,
        "filteredBy": None,
    }
    thread.update(kw)
    return thread


def _reg(*threads, archived=()):
    return {"threads": list(threads), "archived": list(archived)}


def _join(reg, hits, max_snippets=3):
    return contentsearch.join(reg, hits, max_snippets=max_snippets)


def _texts(m):
    return tuple(s.text for s in m.snippets)


def _locations(m):
    return tuple(s.location for s in m.snippets)


def _archived(sid, source="codex", **thread_kw):
    return {
        "sessionId": sid,
        "source": source,
        "archivedAt": "2026-12-01T00:00:00+00:00",
        "thread": _thread(sid, source, **thread_kw),
    }


# --- join ---------------------------------------------------------------------


def test_a_hit_on_a_live_session_carries_its_registry_thread():
    [m] = _join(_reg(_thread("t1", title="flaky-fix")), [_hit()])
    assert m.registered
    assert m.thread["title"] == "flaky-fix"
    assert (m.archived, m.filtered, m.matches, m.subagent_hits) == (False, False, 1, 0)
    assert _texts(m) == ("[user/message] the flaky test",)
    assert _locations(m) == (2,)


def test_a_hit_on_an_archived_session_is_labelled_from_the_registry():
    [m] = _join(_reg(archived=[_archived("t1", title="old")]), [_hit()])
    assert m.archived is True
    assert m.thread["title"] == "old"


def test_the_live_thread_wins_over_an_archived_record_of_the_same_session():
    reg = _reg(_thread("t1", title="live"), archived=[_archived("t1", title="stale")])
    [m] = _join(reg, [_hit()])
    assert (m.thread["title"], m.archived) == ("live", False)


def test_a_claude_hit_matches_the_claude_code_thread():
    [m] = _join(_reg(_thread("c1", source="claude-code")), [_hit("claude-code", "c1")])
    assert m.thread["sessionId"] == "c1"


def test_subagent_hits_fold_into_the_session_that_spawned_them():
    hits = [
        _hit("claude-code", "agent-a", parent=("claude-code", "c1"), matches=2),
        _hit("claude-code", "c1", snippets=("[user/message] parent text",), snippet_locations=(7,)),
        _hit("claude-code", "agent-b", parent=("claude-code", "c1")),
    ]
    [m] = _join(_reg(_thread("c1", source="claude-code")), hits)
    assert m.thread["sessionId"] == "c1"
    assert (m.matches, m.subagent_hits, m.has_own_hit) == (4, 2, True)
    assert m.hit.id == "c1"
    assert _texts(m) == (
        "[user/message] parent text",
        "[subagent user/message] the flaky test",
        "[subagent user/message] the flaky test",
    )
    assert _locations(m) == (7, None, None)


def test_a_folded_row_reports_the_earliest_match_across_its_hits():
    hits = [
        _hit(
            "claude-code",
            "kid",
            parent=("claude-code", "c1"),
            first_match_ts="2026-12-01T09:00:00Z",
        ),
        _hit("claude-code", "c1", first_match_ts="2026-12-02T09:00:00Z"),
    ]
    [m] = _join(_reg(_thread("c1", source="claude-code")), hits)
    assert m.first_match_ts == "2026-12-01T09:00:00Z"


def test_folded_snippets_stop_at_the_cap():
    snippets = tuple(f"[user/message] flaky {n}" for n in range(3))
    hits = [_hit(sid="t1", snippets=snippets, snippet_locations=(1, 2, 3))]
    hits.append(
        _hit(sid="kid", parent=("codex", "t1"), snippets=snippets, snippet_locations=(4, 5, 6))
    )
    [m] = _join(_reg(_thread("t1")), hits, max_snippets=2)
    assert _texts(m) == ("[user/message] flaky 0", "[user/message] flaky 1")
    assert _locations(m) == (1, 2)


def test_a_subagent_folds_into_an_untracked_session_that_matched_too():
    hits = [
        _hit(sid="kid", parent=("codex", "p1"), title="child"),
        _hit(sid="p1", title="parent"),
    ]
    [m] = _join(_reg(), hits)
    assert (m.registered, m.hit.title, m.subagent_hits) == (False, "parent", 1)


def test_nested_subagents_fold_all_the_way_up_to_the_tracked_session():
    hits = [
        _hit(sid="grandchild", parent=("codex", "child")),
        _hit(sid="child", parent=("codex", "t1")),
    ]
    [m] = _join(_reg(_thread("t1")), hits)
    assert (m.thread["sessionId"], m.subagent_hits, m.has_own_hit) == ("t1", 2, False)


def test_nested_subagents_fold_into_the_topmost_untracked_session_that_matched():
    hits = [
        _hit(sid="grandchild", parent=("codex", "child")),
        _hit(sid="child", parent=("codex", "root")),
        _hit(sid="root", title="root"),
    ]
    [m] = _join(_reg(), hits)
    assert (m.hit.title, m.subagent_hits, m.has_own_hit) == ("root", 2, True)


def test_a_hit_that_names_itself_as_its_parent_keeps_its_own_row():
    [m] = _join(_reg(), [_hit(sid="loop", parent=("codex", "loop"))])
    assert (m.hit.id, m.subagent_hits, m.has_own_hit) == ("loop", 0, True)


def test_a_tracked_session_with_a_parent_keeps_its_own_row():
    reg = _reg(_thread("p1"), _thread("fork"))
    hits = [_hit(sid="p1"), _hit(sid="fork", parent=("codex", "p1"))]
    assert [m.thread["sessionId"] for m in _join(reg, hits)] == ["p1", "fork"]


def test_a_subagent_of_a_session_ringleader_does_not_track_keeps_its_own_row():
    [m] = _join(_reg(), [_hit("codex", "child", parent=("codex", "unknown"))])
    assert not m.registered
    assert m.hit.id == "child"
    assert m.subagent_hits == 0


def test_an_untracked_session_is_kept_with_slimetrails_archive_flag():
    [m] = _join(_reg(), [_hit(archived=True)])
    assert (m.registered, m.archived) == (False, True)


def test_a_filtered_session_is_labelled():
    [m] = _join(_reg(_thread("t1", filteredBy="scratch-*")), [_hit()])
    assert m.filtered is True


def test_control_characters_in_snippets_never_reach_the_output():
    hit = _hit(
        snippets=("[user/message] red \x1b[31mtext\x1b[0m\nnext", "\x07"), snippet_locations=(2, 3)
    )
    [m] = _join(_reg(), [hit])
    assert _texts(m) == ("[user/message] red [31mtext [0m next",)


def test_order_follows_slimetrail_and_each_session_appears_once():
    reg = _reg(_thread("a"), _thread("b"))
    hits = [_hit(sid="b"), _hit(sid="a"), _hit(sid="b-child", parent=("codex", "b"))]
    assert [m.thread["sessionId"] for m in _join(reg, hits)] == ["b", "a"]


def test_an_untracked_hit_newer_than_the_last_scan_could_still_be_scanned_in():
    matches = _join(_reg(), [_hit(last_ts="2026-12-09T12:00:00Z")])
    assert contentsearch.untracked_since_scan(matches, "2026-12-08T00:00:00+00:00") is True
    assert contentsearch.untracked_since_scan(matches, "2026-12-09T12:00:00+00:00") is False
    assert contentsearch.untracked_since_scan(matches, "2026-12-10T00:00:00+00:00") is False
    assert contentsearch.untracked_since_scan(matches, None) is True


def test_an_untracked_hit_with_no_activity_time_never_asks_for_a_scan():
    matches = _join(_reg(), [_hit(last_ts=None)])
    assert contentsearch.untracked_since_scan(matches, None) is False


def test_tracked_hits_never_ask_for_a_scan():
    matches = _join(_reg(_thread("t1")), [_hit()])
    assert contentsearch.untracked_since_scan(matches, "2026-01-01T00:00:00+00:00") is False


# --- rendering ----------------------------------------------------------------


def _outcome(hits=(), *, incomplete=False, diagnostics=(), limited=False):
    return SearchOutcome(tuple(hits), incomplete, tuple(diagnostics), limited=limited)


def _render(matches, outcome=None, request=None, color=False):
    return searchview.render_content_search(
        matches,
        outcome or _outcome(m.hit for m in matches),
        request or SearchRequest("flaky", ("codex",)),
        NOW,
        color=color,
    )


def test_a_registered_hit_renders_ringleaders_view_of_the_session():
    [m] = _join(_reg(_thread("t1", title="flaky-fix")), [_hit()])
    assert _render([m]).splitlines() == [
        '=== transcript search "flaky" — 1 session ===',
        "flaky-fix · codex · 3d · unfinished · /w/api",
        "    t1",
        "    ↳ [user/message] the flaky test",
    ]


def test_an_untracked_hit_renders_slimetrails_title_and_ref():
    [m] = _join(_reg(), [_hit(title="Fix CI", archived=True)])
    assert _render([m]).splitlines()[1:3] == [
        "Fix CI · codex · 2d · [archived] · /w/api · [not in registry]",
        "    codex:t1",
    ]


def test_an_untracked_hit_without_a_title_or_directory_renders_placeholders():
    [m] = _join(_reg(), [_hit(title=None, cwd=None, last_ts=None)])
    assert _render([m]).splitlines()[1] == "(unnamed) · codex · (unknown) · [not in registry]"


def test_control_characters_in_titles_and_paths_never_reach_the_terminal():
    hit = _hit(title="evil \x1b]52;c;aGk=\x07 title", cwd="/tmp/x\x1b[31m", ref="codex:t1\x1b[2J")
    [m] = _join(_reg(), [hit])
    head, ref = _render([m]).splitlines()[1:3]
    assert head == "evil ]52;c;aGk= title · codex · 2d · /tmp/x [31m · [not in registry]"
    assert ref == "    codex:t1 [2J"


def test_a_registered_archived_filtered_session_is_labelled_in_its_header():
    reg = _reg(archived=[_archived("t1", title="old", filteredBy="scratch-*")])
    [m] = _join(reg, [_hit()])
    assert _render([m]).splitlines()[1] == "old · codex · 3d · [archived] · /w/api · [filtered]"


def test_the_query_is_highlighted_in_its_snippet_when_color_is_on():
    [m] = _join(_reg(_thread("t1")), [_hit()])
    out = _render([m], color=True)
    assert "the \x1b[1mflaky\x1b[0m test" in out


def test_a_query_with_extra_spaces_is_highlighted_across_the_snippets_collapsed_spaces():
    [m] = _join(_reg(_thread("t1")), [_hit()])
    out = _render([m], request=SearchRequest("flaky   test", ("codex",)), color=True)
    assert "the \x1b[1mflaky test\x1b[0m" in out


def test_a_long_snippet_is_windowed_around_the_match_keeping_its_label():
    text = "[tool/tool] " + "x" * 300 + " flaky " + "y" * 300
    [m] = _join(_reg(_thread("t1")), [_hit(snippets=(text,))])
    line = _render([m]).splitlines()[3]
    assert line.startswith("    ↳ [tool/tool] …")
    assert "flaky" in line
    assert line.endswith("…")


def test_a_regex_query_is_shown_unhighlighted():
    [m] = _join(_reg(_thread("t1")), [_hit()])
    out = _render([m], request=SearchRequest("fl.ky", ("codex",), regex=True), color=True)
    assert "    ↳ [user/message] the flaky test" in out.splitlines()


def test_subagent_matches_are_counted_under_the_session():
    hits = [_hit(sid="t1"), _hit(sid="kid", parent=("codex", "t1"))]
    [m] = _join(_reg(_thread("t1")), hits)
    assert "    ↳ also matched in 1 subagent" in _render([m]).splitlines()


def test_a_session_that_matched_only_in_subagents_says_so():
    hits = [_hit(sid="k1", parent=("codex", "t1")), _hit(sid="k2", parent=("codex", "t1"))]
    [m] = _join(_reg(_thread("t1")), hits)
    assert "    ↳ matched in 2 subagents" in _render([m]).splitlines()


def test_an_incomplete_compact_capped_search_says_so():
    outcome = _outcome(
        [_hit()],
        incomplete=True,
        diagnostics=[Diagnostic(None, "search_coverage", "…")],
        limited=True,
    )
    out = _render([], outcome)
    assert out.splitlines() == [
        'no transcript matches "flaky"',
        "(newest matches only — raise --limit to see more)",
        "search incomplete: some sessions could not be read",
        "(compact coverage: reasoning, and tool output before its last 2 KB, were not searched)",
    ]


# --- json ---------------------------------------------------------------------


def test_json_rows_carry_the_session_and_why_it_matched():
    reg = _reg(_thread("t1", title="flaky-fix"))
    outcome = _outcome(
        [_hit(), _hit(sid="u1", title="Other")],
        incomplete=True,
        diagnostics=[Diagnostic("cursor", "source_unavailable", "/private/path")],
        limited=True,
    )
    payload = jsonout.content_search_json(_join(reg, outcome.hits), outcome, NOW)
    assert (payload["incomplete"], payload["limited"]) == (True, True)
    assert payload["diagnostics"] == [{"agent": "cursor", "code": "source_unavailable"}]
    assert payload["count"] == 2
    first, second = payload["matches"]
    assert first["session_id"] == "t1"
    assert first["name"] == "flaky-fix"
    assert first["status"] == "unfinished"
    assert (first["source"], first["registered"], first["archived"]) == ("codex", True, False)
    assert first["snippets"] == ["[user/message] the flaky test"]
    assert first["snippet_locations"] == [2]
    assert first["first_match_ts"] == "2026-12-09T11:00:00Z"
    assert first["match_count"] == 1
    assert (second["session_id"], second["name"], second["registered"]) == ("u1", "Other", False)
    assert second["project"] == "/w/api"
    assert second["status"] is None
    assert set(first) == set(second)


def test_json_names_an_untitled_untracked_session_by_its_id_and_says_when_not_limited():
    outcome = _outcome([_hit(sid="abcdef123456")])
    payload = jsonout.content_search_json(_join(_reg(), outcome.hits), outcome, NOW)
    assert payload["matches"][0]["name"] == "abcdef12"
    assert payload["limited"] is False


# --- the command --------------------------------------------------------------


@pytest.fixture
def registry_file(tmp_path):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(_reg(_thread("t1", title="flaky-fix"))))
    return path


@pytest.fixture
def fake_search(monkeypatch):
    calls = []
    answer = {"outcome": _outcome([_hit()])}

    def fake(request, *, binary=None):
        calls.append(request)
        if isinstance(answer["outcome"], Exception):
            raise answer["outcome"]
        return answer["outcome"]

    monkeypatch.setattr(
        slimetrail,
        "resolve_binary",
        lambda: slimetrail.BinaryChoice(Path("/v/slimetrail"), "bundled"),
    )
    monkeypatch.setattr(slimetrail, "search", fake)
    monkeypatch.setattr(contentsearch, "available_agents", lambda: ["claude-code", "codex"])
    return calls, answer


def _cli(registry_file, *argv):
    return search_cmd.cmd_search([*argv, "--registry", str(registry_file), "--color", "never"])


def test_content_search_prints_the_joined_hits(registry_file, fake_search, capsys):
    calls, _ = fake_search
    assert _cli(registry_file, "flaky", "--content") == 0
    out = capsys.readouterr().out
    assert "flaky-fix · codex" in out
    assert "↳ [user/message] the flaky test" in out
    [request] = calls
    assert (request.query, request.agents, request.archived) == (
        "flaky",
        ("claude-code", "codex"),
        "include",
    )


def test_content_search_maps_ringleaders_flags_onto_the_request(
    registry_file, fake_search, tmp_path, monkeypatch
):
    calls, _ = fake_search
    monkeypatch.chdir(tmp_path)
    argv = ["flaky", "--content", "--live", "--source", "claude", "--source", "pi"]
    argv += ["--regex", "--days", "3", "--cwd", "--limit", "9"]
    assert _cli(registry_file, *argv) == 0
    [request] = calls
    assert request.agents == ("claude-code", "pi")
    assert (request.archived, request.regex, request.days, request.limit) == (
        "exclude",
        True,
        3,
        9,
    )
    assert request.within == slimetrail.Within(str(tmp_path))


def test_archived_only_maps_to_slimetrails_archived_filter(registry_file, fake_search):
    calls, _ = fake_search
    assert _cli(registry_file, "flaky", "--content", "--archived") == 0
    assert calls[0].archived == "only"


def test_a_partial_search_prints_its_hits_its_problems_and_exits_one(
    registry_file, fake_search, capsys
):
    _, answer = fake_search
    answer["outcome"] = _outcome(
        [_hit()],
        incomplete=True,
        diagnostics=[Diagnostic("cursor", "source_unavailable", "store \x1b[2Jgone")],
    )
    assert _cli(registry_file, "flaky", "--content") == 1
    captured = capsys.readouterr()
    assert "flaky-fix" in captured.out
    assert "search incomplete" in captured.out
    assert "rl session search: source_unavailable: [cursor] store [2Jgone" in captured.err


def test_a_partial_json_search_exits_one_and_says_incomplete(registry_file, fake_search, capsys):
    _, answer = fake_search
    answer["outcome"] = _outcome([], incomplete=True)
    assert _cli(registry_file, "flaky", "--content", "--json") == 1
    payload = json.loads(capsys.readouterr().out)
    assert (payload["incomplete"], payload["count"]) == (True, 0)


@pytest.mark.parametrize(
    "error", [SlimetrailUnavailable("no slimetrail binary staged"), SlimetrailError("timed out")]
)
def test_a_search_slimetrail_cannot_answer_exits_two(registry_file, fake_search, capsys, error):
    _, answer = fake_search
    answer["outcome"] = error
    assert _cli(registry_file, "flaky", "--content") == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(error) in captured.err


def test_a_timed_out_search_starts_the_index_build_and_exits_two(
    registry_file, fake_search, capsys, monkeypatch
):
    _, answer = fake_search
    answer["outcome"] = SlimetrailTimeout("slimetrail search timed out after 300s")
    started = []
    started = []

    def record_start(agents, *, binary=None):
        started.append(agents)

    monkeypatch.setattr(slimetrail, "start_index", record_start)
    assert _cli(registry_file, "flaky", "--content") == 2
    assert started == [("claude-code", "codex")]
    assert "now updating its index in the background" in capsys.readouterr().err


def test_a_timed_out_search_whose_index_build_fails_says_why(
    registry_file, fake_search, capsys, monkeypatch
):
    _, answer = fake_search
    answer["outcome"] = SlimetrailTimeout("slimetrail search timed out after 300s")
    slimetrail.index_dir().mkdir(parents=True)

    def broken(agents, *, binary=None):
        raise SlimetrailUnavailable("slimetrail index exited with status 2")

    monkeypatch.setattr(slimetrail, "start_index", broken)
    assert _cli(registry_file, "flaky", "--content") == 2
    assert capsys.readouterr().err == (
        "rl session search: slimetrail search timed out after 300s; "
        "slimetrail index exited with status 2\n"
    )


def test_the_first_search_warns_that_an_index_build_follows(registry_file, fake_search, capsys):
    assert _cli(registry_file, "flaky", "--content") == 0
    assert "slimetrail has no search index yet" in capsys.readouterr().err


def test_a_built_index_needs_no_warning(registry_file, fake_search, capsys):
    slimetrail.index_dir().mkdir(parents=True)
    assert _cli(registry_file, "flaky", "--content") == 0
    assert capsys.readouterr().err == ""


def test_an_index_that_cannot_be_read_is_not_mistaken_for_a_first_run(
    registry_file, fake_search, capsys, monkeypatch
):
    monkeypatch.setattr(slimetrail, "index_state", lambda directory: "unreadable")
    assert _cli(registry_file, "flaky", "--content") == 0
    assert capsys.readouterr().err == ""


def test_a_terminal_sees_that_the_search_is_running(
    registry_file, fake_search, capsys, monkeypatch
):
    slimetrail.index_dir().mkdir(parents=True)
    monkeypatch.setattr(search_cmd.sys.stderr, "isatty", lambda: True)
    assert _cli(registry_file, "flaky", "--content") == 0
    assert capsys.readouterr().err == "searching transcripts…\n"


def test_no_agent_store_means_nothing_to_search(registry_file, fake_search, capsys, monkeypatch):
    calls, _ = fake_search
    monkeypatch.setattr(contentsearch, "available_agents", lambda: ["qwen"])
    assert _cli(registry_file, "flaky", "--content") == 2
    captured = capsys.readouterr()
    assert calls == []
    assert captured.err.strip() == "rl session search: no agent session stores found to search"


def test_agents_default_to_the_session_stores_ringleader_finds(monkeypatch, tmp_path):
    claude = tmp_path / "claude-projects"
    claude.mkdir()
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(claude))
    assert contentsearch.available_agents() == ["claude-code"]


def test_a_store_ringleader_cannot_read_is_still_searched_so_slimetrail_can_report_it(
    monkeypatch, tmp_path
):
    locked = tmp_path / "locked"
    locked.mkdir()
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(locked / "projects"))
    locked.chmod(0o000)
    try:
        agents = contentsearch.available_agents()
    finally:
        locked.chmod(0o700)
    assert agents == ["claude-code"]


@pytest.fixture
def rescan(monkeypatch, registry_file):
    calls = []

    result = [_reg(_thread("t1", title="flaky-fix"), _thread("new", title="fresh-one"))]

    def fake(path, now):
        calls.append(path)
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0], None

    monkeypatch.setattr(refresh, "auto_refresh", fake)
    return calls, result


def test_a_hit_on_a_session_newer_than_the_last_scan_scans_it_in(
    registry_file, fake_search, rescan, capsys
):
    _, answer = fake_search
    answer["outcome"] = _outcome([_hit(sid="new")])
    assert _cli(registry_file, "flaky", "--content") == 0
    assert rescan[0] == [str(registry_file)]
    assert "fresh-one · codex" in capsys.readouterr().out


@pytest.mark.parametrize(
    "error", [OSError("registry is read-only"), registry.RegistryConflict("changed under us")]
)
def test_a_rescan_that_fails_still_prints_the_hits(
    registry_file, fake_search, rescan, capsys, error
):
    _, answer = fake_search
    answer["outcome"] = _outcome([_hit(sid="new")])
    rescan[1][0] = error
    assert _cli(registry_file, "flaky", "--content") == 0
    captured = capsys.readouterr()
    assert "[not in registry]" in captured.out
    assert f"rl session search: could not rescan for new sessions: {error}" in captured.err


def test_no_scan_leaves_a_new_session_untracked(registry_file, fake_search, rescan, capsys):
    _, answer = fake_search
    answer["outcome"] = _outcome([_hit(sid="new")])
    assert _cli(registry_file, "flaky", "--content", "--no-scan") == 0
    assert rescan[0] == []
    assert "[not in registry]" in capsys.readouterr().out


def test_content_flags_without_content_are_refused(registry_file, capsys):
    with pytest.raises(SystemExit) as exc:
        _cli(registry_file, "flaky", "--regex", "--days", "2")
    assert exc.value.code == 2
    assert "--regex, --days needs --content" in capsys.readouterr().err


def test_no_scan_is_accepted_for_a_name_search_that_never_scans(registry_file, capsys):
    assert _cli(registry_file, "flaky", "--no-scan") == 0
    assert "flaky-fix" in capsys.readouterr().out


def test_an_empty_content_query_is_refused(registry_file, fake_search, capsys):
    calls, _ = fake_search
    assert _cli(registry_file, "  ", "--content") == 2
    assert calls == []
    assert "the query is empty" in capsys.readouterr().err


# --- the real binary ------------------------------------------------------------


def _jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _claude_record(role, text, sid, **extra):
    return {
        "type": role,
        "sessionId": sid,
        "cwd": "/w/api",
        "timestamp": "2026-12-01T10:00:00.000Z",
        "uuid": f"{sid}-{role}-{text}",
        "message": {"role": role, "content": text},
        **extra,
    }


def _codex_rollout(sessions, thread_id, source, text):
    record = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
    _jsonl(
        sessions / "2026" / "12" / "01" / f"rollout-2026-12-01T10-00-00-{thread_id}.jsonl",
        [
            {
                "timestamp": "2026-12-01T10:00:00.000Z",
                "type": "session_meta",
                "payload": {
                    "id": thread_id,
                    "cwd": "/w/api",
                    "timestamp": "2026-12-01T10:00:00.000Z",
                    "source": source,
                    "model_provider": "openai",
                },
            },
            {"timestamp": "2026-12-01T10:00:01.000Z", "type": "response_item", "payload": record},
        ],
    )


def test_the_bundled_binary_finds_sessions_under_ringleaders_own_ids(tmp_path, monkeypatch, capsys):
    """slimetrail and ringleader each read the stores themselves; this pins that they
    agree on every session's id and on which subagent belongs to which session."""
    try:
        binary = slimetrail.staged_binary()
    except SlimetrailNotStaged:
        pytest.skip("no slimetrail binary staged for this platform")
    claude_id, parent_id, child_id = (
        "c0000000-0000-4000-8000-000000000001",
        "019a0000-0000-7000-8000-000000000002",
        "019a0000-0000-7000-8000-000000000003",
    )
    project = tmp_path / "_claude" / slug.slugify("/w/api")
    _jsonl(project / f"{claude_id}.jsonl", [_claude_record("user", "zebrafish here", claude_id)])
    _jsonl(
        project / claude_id / "subagents" / "agent-abc.jsonl",
        [_claude_record("user", "zebrafish below", claude_id, isSidechain=True, agentId="abc")],
    )
    sessions = tmp_path / "_codex" / "sessions"
    _codex_rollout(sessions, parent_id, "cli", "zebrafish codex")
    spawn = {"subagent": {"thread_spawn": {"parent_thread_id": parent_id, "depth": 1}}}
    _codex_rollout(sessions, child_id, spawn, "zebrafish child")
    reg_path = tmp_path / "registry.json"
    refresh.auto_refresh(reg_path, NOW, git_resolver=lambda cwd: None)
    # build the index first so the search leaves no background refresh behind in tmp_path
    built = subprocess.run(
        [str(binary), "index", "--format", "json", "--agent", "claude,codex"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=os.environ,
    )
    assert built.returncode == 0, built.stderr

    argv = ["zebrafish", "--content", "--json", "--source", "claude-code", "--source", "codex"]
    assert search_cmd.cmd_search([*argv, "--registry", str(reg_path)]) == 0

    payload = json.loads(capsys.readouterr().out)
    rows = {(m["source"], m["session_id"]): m for m in payload["matches"]}
    assert set(rows) == {("claude-code", claude_id), ("codex", parent_id)}
    assert all(m["registered"] for m in rows.values())
    assert rows["claude-code", claude_id]["subagent_hits"] == 1
    assert rows["codex", parent_id]["subagent_hits"] == 1
