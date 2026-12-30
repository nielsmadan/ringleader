import asyncio
import dataclasses
import json
import threading
from pathlib import Path

import pytest
from ringleader import slimetrail
from ringleader.agents import display_agent
from ringleader.contentsearch import ContentMatch
from ringleader.picker import transcripts
from ringleader.picker.app import PickerApp, PickerScreen, SearchLanded
from ringleader.picker.transcripts import (
    HIGHLIGHT,
    Found,
    KeyHints,
    Progress,
    Searched,
    TranscriptSearch,
)
from ringleader.resume import Scope
from ringleader.slimetrail import Hit, SearchOutcome, Snippet
from textual.app import App
from textual.geometry import Region
from textual.widgets import Input, Label, OptionList, Static

from tui_helpers import send_key_burst, until

pytestmark = pytest.mark.usefixtures("quick_keys")

CWD = "/work/repo"
SCANNED = "2026-05-05T12:00:00+00:00"


def _thread(session_id, *, source="claude-code", project=CWD, title=None, mtime="2026-01-01"):
    return {
        "sessionId": session_id,
        "source": source,
        "file": f"/transcripts/{session_id}.jsonl",
        "project": project,
        "title": title or session_id,
        "aiTitle": None,
        "lastPrompt": f"last prompt for {session_id}",
        "summary": None,
        "mtime": f"{mtime}T00:00:00+00:00",
        "status": "unfinished",
        "decision": "keep",
    }


def _threads():
    return [
        _thread("s0", title="alpha", mtime="2026-03-03"),
        _thread("s1", source="codex", title="bravo", mtime="2026-02-02"),
        _thread("s2", project=f"{CWD}/sub", title="charlie", mtime="2026-01-01"),
    ]


def _hit(sid, *, agent="claude-code", snippets=("[user/message] the flaky test",), **kw):
    fields = {
        "agent": agent,
        "id": sid,
        "ref": f"{display_agent(agent)}:{sid}",
        "title": None,
        "cwd": CWD,
        "last_ts": "2026-05-04T12:00:00Z",
        "parent": None,
        "archived": False,
        "matches": len(snippets),
        "snippets": tuple(Snippet(text, i) for i, text in enumerate(snippets)),
        "first_match_ts": "2026-05-04T11:00:00Z",
    }
    fields.update(kw)
    return Hit(**fields)


def _outcome(*hits, incomplete=False, limited=False, diagnostics=()):
    return SearchOutcome(tuple(hits), incomplete, diagnostics, limited=limited)


class FakeSearch:
    """Answers by query. `hold(query)` keeps that query's search running until the test
    sets the event it returns; `answered` lists the queries whose answer has been sent."""

    def __init__(self, answers=None, default=None):
        self.answers = answers or {}
        self.default = default if default is not None else _outcome()
        self.requests = []
        self.gates = {}
        self.answered = []
        self.completed = threading.Event()

    def hold(self, query):
        gate = self.gates[query] = threading.Event()
        return gate

    def __call__(self, request, runner):
        self.requests.append(request)
        gate = self.gates.get(request.query)
        if gate is not None:
            gate.wait(5)
        answer = self.answers.get(request.query, self.default)
        self.answered.append(request.query)
        self.completed.set()
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeRunner:
    def __init__(self):
        self.killed = False

    def kill(self):
        self.killed = True


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def _seams(
    search,
    *,
    runners=None,
    agents=("claude-code", "codex"),
    index_absent=False,
    started=None,
    clock=None,
):
    made = runners if runners is not None else []

    def runner(timeout):
        made.append(FakeRunner())
        return made[-1]

    def start_index(agents, *, settle=0.5):
        if started is not None:
            started.append(agents)

    return TranscriptSearch(
        search=search,
        agents=lambda: agents,
        start_index=start_index,
        index_absent=lambda: index_absent,
        runner=runner,
        clock=clock or FakeClock(),
    )


def _seed(tmp_path, threads, archived=()):
    path = tmp_path / "registry.json"
    reg = {"version": 2, "threads": threads, "archived": list(archived), "deleted": []}
    path.write_text(json.dumps(reg), encoding="utf-8")
    return path


def _scanned(path, threads=None):
    reg = json.loads(path.read_text(encoding="utf-8"))
    if threads is not None:
        reg = {**reg, "threads": threads}
    return {**reg, "lastScan": SCANNED}


def _app(tmp_path, search, *, threads=None, archived=(), refresher=None, seams=None, **kwargs):
    path = _seed(tmp_path, _threads() if threads is None else threads, archived)
    return PickerApp(
        registry_path=str(path),
        cwd=CWD,
        refresher=refresher or (lambda p, now: (_scanned(path), None)),
        presence=frozenset,
        transcript_search=seams or _seams(search),
        **kwargs,
    )


def _screen(app):
    return next(s for s in app.screen_stack if isinstance(s, PickerScreen))


def _ids(app):
    return [t["sessionId"] for t in _screen(app)._rows]


def _rendered(widget):
    strips = widget.render_lines(Region(0, 0, widget.size.width, widget.size.height))
    return " ".join(" ".join(strip.text for strip in strips).split())


def _status(app):
    return str(_screen(app).query_one("#search-status", Label).render())


def _empty(app):
    return str(_screen(app).query_one("#empty", Label).render())


def _snippets(app):
    return _screen(app).query_one("#snippets", Static)


def _searched(app):
    screen = _screen(app)
    return screen._flight is None and screen._last is not None


def _footer(app):
    return {b.binding.key: b.binding.description for b in app.active_bindings.values() if b.enabled}


def _enter(app):
    shown = app.active_bindings["enter"]
    return shown.binding.description, shown.enabled


async def _type(pilot, text):
    for char in text:
        await pilot.press("space" if char == " " else char)


TWO = {
    "flaky": _outcome(
        _hit(
            "s1",
            agent="codex",
            snippets=("[user/message] a Flaky one", "[assistant/message] still flaky"),
        ),
        _hit("s0"),
    )
}


async def test_ctrl_f_searches_transcripts_for_the_typed_query_in_the_pickers_scope(tmp_path):
    search = FakeSearch(TWO)
    app = _app(tmp_path, search, query="flaky")
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("ctrl+f")
        await until(pilot, lambda: _searched(app) and _ids(app) == ["s1", "s0"])
        request = search.requests[0]
        assert (request.query, request.agents, request.archived) == (
            "flaky",
            ("claude-code", "codex"),
            "exclude",
        )
        assert (request.within, request.max_snippets) == (slimetrail.Within(CWD, "current"), 3)
        rows = _screen(app).query_one("#rows", OptionList)
        assert "bravo" in rows.render_line(0).text
        assert "2 matches" in rows.render_line(0).text
        assert _status(app) == '2 sessions match "flaky"'


async def test_the_footer_names_what_ctrl_f_and_enter_do_in_each_mode(tmp_path):
    app = _app(tmp_path, FakeSearch(TWO), query="flaky")
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: _ids(app) == [])
        assert (_footer(app)["ctrl+f"], _footer(app)["enter"]) == ("transcripts", "resume")
        await pilot.press("ctrl+f")
        await until(pilot, lambda: _searched(app) and _ids(app) == ["s1", "s0"])
        assert (_footer(app)["ctrl+f"], _footer(app)["enter"]) == ("names", "resume")
        await _type(pilot, "x")
        await until(pilot, lambda: _footer(app)["enter"] == "search")


async def test_the_preview_shows_the_highlighted_sessions_snippets_and_follows_the_cursor(
    tmp_path,
):
    app = _app(tmp_path, FakeSearch(TWO), query="flaky", content=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: _searched(app) and _snippets(app).display)
        await until(
            pilot,
            lambda: "a Flaky one [assistant/message] still flaky" in _rendered(_snippets(app)),
        )
        await pilot.press("down")
        await until(pilot, lambda: "the flaky test" in _rendered(_snippets(app)))
        assert "a Flaky one" not in _rendered(_snippets(app))


async def test_opening_in_transcript_mode_searches_the_opening_query_straight_away(tmp_path):
    search = FakeSearch(TWO)
    app = _app(tmp_path, search, query="flaky", content=True)
    async with app.run_test() as pilot:
        await until(pilot, lambda: _ids(app) == ["s1", "s0"])
        assert [r.query for r in search.requests] == ["flaky"]
        assert _screen(app).query_one("#filter", Input).placeholder.startswith("search transcripts")


async def test_transcript_mode_with_nothing_typed_says_how_to_search(tmp_path):
    search = FakeSearch(TWO)
    app = _app(tmp_path, search)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.press("ctrl+f")
        await until(pilot, lambda: _screen(app).query_one("#empty", Label).display)
        assert _status(app) == (
            "Transcript search — type what was said, then press enter · ctrl+f for names"
        )
        assert _empty(app) == (
            "type what was said, then press enter to search transcripts · ctrl+f for names"
        )
        await pilot.press("ctrl+a")
        await pilot.press("enter")
        await pilot.pause()
    assert search.requests == []


@pytest.mark.parametrize("focus_rows", [False, True])
async def test_enter_resumes_the_highlighted_hit_once_its_search_has_landed(tmp_path, focus_rows):
    app = _app(tmp_path, FakeSearch(TWO), query="flaky", content=True, target="codex")
    async with app.run_test() as pilot:
        await until(pilot, lambda: _ids(app) == ["s1", "s0"])
        if focus_rows:
            await pilot.press("tab")
            assert isinstance(app.focused, OptionList)
        await pilot.press("down", "enter")
    assert app.return_value.thread["sessionId"] == "s0"


async def test_enter_after_editing_the_query_searches_again_instead_of_resuming(tmp_path):
    search = FakeSearch({**TWO, "flaky tests": _outcome(_hit("s2"))})
    app = _app(tmp_path, search, query="flaky", content=True, scope=Scope.RECURSIVE)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: _ids(app) == ["s1", "s0"])
        await _type(pilot, " tests")
        await until(
            pilot,
            lambda: _status(app).startswith('enter searches "flaky tests" · showing 2 sessions'),
        )
        await pilot.press("enter")
        await until(pilot, lambda: _ids(app) == ["s2"])
        assert app.is_running
        assert [r.query for r in search.requests] == ["flaky", "flaky tests"]
        assert search.requests[1].within == slimetrail.Within(CWD, "subtree")


@pytest.mark.parametrize("running", [False, True])
async def test_enter_searches_for_the_query_submitted_in_a_key_burst(tmp_path, running):
    search = FakeSearch({**TWO, "flaky tests": _outcome(_hit("s2"))})
    gate = search.hold("flaky") if running else None
    app = _app(tmp_path, search, query="flaky", content=True, scope=Scope.RECURSIVE)
    async with app.run_test() as pilot:
        try:
            if running:
                await until(pilot, lambda: _enter(app) == ("resume", False))
            else:
                await until(pilot, lambda: _ids(app) == ["s1", "s0"])
            field = _screen(app).query_one("#filter", Input)
            await send_key_burst(app, field, "space", *"tests", "enter", "x")
            await until(pilot, lambda: _ids(app) == ["s2"], timeout=1.5)
            assert [r.query for r in search.requests] == ["flaky", "flaky tests"]
            assert field.value == "flaky testsx"
        finally:
            if gate is not None:
                gate.set()


async def test_enter_before_toggling_modes_submits_in_name_mode(tmp_path):
    app = _app(tmp_path, FakeSearch(TWO), query="bravo", target="codex")
    async with app.run_test() as pilot:
        await until(pilot, lambda: _ids(app) == ["s1"])
        field = _screen(app).query_one("#filter", Input)
        await send_key_burst(app, field, "enter", "ctrl+f")
        await until(pilot, lambda: app.return_value is not None, timeout=1.5)
    assert app.return_value.thread["sessionId"] == "s1"


async def test_switching_to_transcripts_uses_text_already_typed(tmp_path):
    search = FakeSearch(TWO)
    app = _app(tmp_path, search)
    async with app.run_test() as pilot:
        field = _screen(app).query_one("#filter", Input)
        await send_key_burst(app, field, *"flaky", "ctrl+f")
        await until(pilot, lambda: _ids(app) == ["s1", "s0"], timeout=1.5)
        assert [r.query for r in search.requests] == ["flaky"]


async def test_enter_before_widening_scope_cannot_select_a_row_outside_it(tmp_path):
    app = _app(tmp_path, FakeSearch(TWO), query="charlie", target="codex")
    async with app.run_test() as pilot:
        picker = _screen(app)
        await until(pilot, lambda: picker.query_one("#empty", Label).display)
        await send_key_burst(app, picker.query_one("#filter", Input), "enter", "ctrl+t")
        await until(pilot, lambda: _ids(app) == ["s2"], timeout=1.5)
        await pilot.pause()
        assert app.screen is picker
        await pilot.press("enter")
    assert app.return_value.thread["sessionId"] == "s2"


async def test_a_search_landing_behind_enter_does_not_resume_a_hit(tmp_path, monkeypatch):
    search = FakeSearch(TWO)
    gate = search.hold("flaky")
    app = _app(tmp_path, search, query="flaky", content=True, target="codex")
    async with app.run_test() as pilot:
        picker = _screen(app)
        delivered = asyncio.Event()
        land = picker._search_landed

        def record_landing(flight, result):
            land(flight, result)
            picker.call_later(delivered.set)

        async def finish_search():
            gate.set()
            await asyncio.wait_for(delivered.wait(), timeout=2)

        monkeypatch.setattr(picker, "_search_landed", record_landing)
        try:
            await until(pilot, lambda: _enter(app) == ("resume", False))
            await send_key_burst(
                app, picker.query_one("#filter", Input), "enter", before_release=finish_search
            )
            await until(pilot, lambda: _ids(app) == ["s1", "s0"], timeout=1.5)
            await pilot.pause()
            assert app.screen is picker
            await pilot.press("down", "enter")
        finally:
            gate.set()
    assert app.return_value.thread["sessionId"] == "s0"


async def test_a_running_search_counts_the_seconds_and_enter_waits_for_it(tmp_path):
    search = FakeSearch(TWO)
    gate = search.hold("flaky")
    clock = FakeClock()
    app = _app(tmp_path, search, query="flaky", content=True, seams=_seams(search, clock=clock))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: _status(app) == 'Searching transcripts for "flaky"… 0s')
        assert _ids(app) == []
        assert _empty(app) == "searching…"
        clock.now += 7
        _screen(app)._show_search_status()
        assert _status(app) == 'Searching transcripts for "flaky"… 7s'
        assert _enter(app) == ("resume", False)
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        assert len(search.requests) == 1
        gate.set()
        await until(pilot, lambda: _ids(app) == ["s1", "s0"])
        assert app.is_running


async def test_the_first_search_without_an_index_warns_it_can_take_minutes(tmp_path):
    search = FakeSearch(TWO)
    gate = search.hold("flaky")
    app = _app(
        tmp_path, search, query="flaky", content=True, seams=_seams(search, index_absent=True)
    )
    async with app.run_test(size=(200, 40)) as pilot:
        await until(pilot, lambda: "slimetrail has no index yet" in _status(app))
        gate.set()


async def test_a_newer_search_kills_the_older_one_and_its_late_answer_is_dropped(tmp_path):
    runners = []
    search = FakeSearch({**TWO, "other": _outcome(_hit("s0"))})
    old = search.hold("flaky")
    app = _app(tmp_path, search, query="flaky", content=True, seams=_seams(search, runners=runners))
    async with app.run_test() as pilot:
        await until(pilot, lambda: len(search.requests) == 1)
        _screen(app).query_one("#filter", Input).value = "other"
        await pilot.press("enter")
        await until(pilot, lambda: _searched(app) and _ids(app) == ["s0"])
        assert [r.killed for r in runners] == [True, False]
        old.set()
        await until(pilot, lambda: search.answered == ["other", "flaky"])
        await pilot.pause()
        await pilot.pause()
        assert _ids(app) == ["s0"]
        assert _screen(app)._last == Searched("other", _outcome(_hit("s0")))


async def test_cancelling_a_search_that_has_no_index_yet_starts_building_one(tmp_path):
    started = []
    search = FakeSearch(TWO)
    gate = search.hold("flaky")
    seams = _seams(search, index_absent=True, started=started)
    app = _app(tmp_path, search, query="flaky", content=True, seams=seams)
    async with app.run_test() as pilot:
        await until(pilot, lambda: len(search.requests) == 1)
        await pilot.press("ctrl+f")
        assert started == [("claude-code", "codex")]
    gate.set()


async def test_a_search_replaced_before_there_is_an_index_builds_it_once_when_abandoned(tmp_path):
    started = []
    search = FakeSearch()
    gates = [search.hold("flaky"), search.hold("other")]
    seams = _seams(search, index_absent=True, started=started)
    app = _app(tmp_path, search, query="flaky", content=True, seams=seams)
    async with app.run_test() as pilot:
        await until(pilot, lambda: len(search.requests) == 1)
        _screen(app).query_one("#filter", Input).value = "other"
        await pilot.press("enter")
        await until(pilot, lambda: len(search.requests) == 2)
        await pilot.press("escape")
    for gate in gates:
        gate.set()
    assert started == [("claude-code", "codex")]


async def test_cancelling_a_search_with_an_index_leaves_it_to_slimetrail(tmp_path):
    started = []
    search = FakeSearch(TWO)
    gate = search.hold("flaky")
    app = _app(tmp_path, search, query="flaky", content=True, seams=_seams(search, started=started))
    async with app.run_test() as pilot:
        await until(pilot, lambda: len(search.requests) == 1)
        await pilot.press("ctrl+f")
        await until(pilot, lambda: _screen(app)._flight is None)
        await pilot.pause(0.1)
    gate.set()
    assert started == []


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (slimetrail.SlimetrailUnavailable("no bundled binaries for x/y"), "no bundled binaries"),
        (slimetrail.SlimetrailError("slimetrail search failed: boom"), "search failed: boom"),
        (ValueError("bad\x1b[31m"), "transcript search failed: bad"),
    ],
)
async def test_a_search_that_fails_says_why_in_place_of_the_rows(tmp_path, error, shown):
    app = _app(tmp_path, FakeSearch({"flaky": error}), query="flaky", content=True)
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: _searched(app) and shown in _empty(app))
        assert _ids(app) == []
        assert "\x1b" not in _empty(app)


@pytest.mark.parametrize("typed", ["flaky", ""])
async def test_enter_after_a_failed_search_tries_the_same_query_again(tmp_path, typed):
    search = FakeSearch({"flaky": slimetrail.SlimetrailError("slimetrail search failed: boom")})
    app = _app(tmp_path, search, query="flaky", content=True)
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: _searched(app) and "boom" in _empty(app))
        assert _status(app) == "Search failed — enter tries again · ctrl+f for names"
        search.answers["flaky"] = TWO["flaky"]
        _screen(app).query_one("#filter", Input).value = typed
        await pilot.press("enter")
        await until(pilot, lambda: _ids(app) == ["s1", "s0"])
    assert [r.query for r in search.requests] == ["flaky", "flaky"]


async def test_a_timed_out_search_starts_the_index_build_and_says_so(tmp_path):
    started = []
    search = FakeSearch({"flaky": slimetrail.SlimetrailTimeout("timed out after 300s")})
    app = _app(tmp_path, search, query="flaky", content=True, seams=_seams(search, started=started))
    async with app.run_test(size=(200, 40)) as pilot:
        await until(pilot, lambda: "updating its index in the background" in _empty(app))
    assert started == [("claude-code", "codex")]


async def test_no_session_store_to_search_is_said_rather_than_searched(tmp_path):
    search = FakeSearch(TWO)
    app = _app(
        tmp_path, search, query="flaky", content=True, seams=_seams(search, agents=("qwen",))
    )
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: "no agent session stores found" in _empty(app))
    assert search.requests == []


async def test_hits_the_picker_cannot_resume_are_counted_in_the_status(tmp_path):
    archived = {**_thread("old"), "archivedAt": "2026-04-01T00:00:00+00:00"}
    moved = _thread("moved", project="/elsewhere")
    compact = slimetrail.Diagnostic(None, "search_coverage", "compact")
    outcome = _outcome(
        _hit("s0"),
        _hit("old"),
        _hit("stranger"),
        _hit("moved"),
        incomplete=True,
        limited=True,
        diagnostics=(compact,),
    )
    app = _app(
        tmp_path,
        FakeSearch(default=outcome),
        threads=[*_threads(), moved],
        query="flaky",
        content=True,
        archived=[archived],
    )
    async with app.run_test(size=(400, 40)) as pilot:
        await until(pilot, lambda: _searched(app) and _ids(app) == ["s0"])
        assert _status(app) == (
            '1 session match "flaky" · +1 filed elsewhere (ctrl+a) · +2 archived or untracked '
            "(rl session search --content) · newest matches only · "
            "partial: some sessions could not be read · "
            "compact index: reasoning and older tool output not searched"
        )


async def test_no_hit_in_scope_says_so_and_how_to_widen(tmp_path):
    app = _app(tmp_path, FakeSearch(), query="nothing", content=True)
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: _searched(app))
        await until(
            pilot,
            lambda: (
                _empty(app) == 'no session you can resume here mentions "nothing" — '
                "ctrl+t for this tree, ctrl+a for everywhere"
            ),
        )


async def test_a_query_that_looks_like_markup_is_shown_as_typed(tmp_path):
    search = FakeSearch()
    app = _app(tmp_path, search, query="[/INST]", content=True)
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: _searched(app))
        await until(pilot, lambda: '"[/INST]"' in _empty(app))
        assert _status(app) == '0 sessions match "[/INST]"'


async def test_widening_the_scope_searches_again_in_the_wider_scope(tmp_path):
    search = FakeSearch(TWO)
    app = _app(tmp_path, search, query="flaky", content=True)
    async with app.run_test() as pilot:
        await until(pilot, lambda: _searched(app))
        await pilot.press("ctrl+a")
        await until(pilot, lambda: len(search.requests) == 2 and _searched(app))
    assert search.requests[1].within is None


async def test_a_scope_key_with_the_input_cleared_searches_the_last_query_in_the_new_scope(
    tmp_path,
):
    search = FakeSearch(TWO)
    app = _app(tmp_path, search, query="flaky", content=True)
    async with app.run_test() as pilot:
        await until(pilot, lambda: _searched(app))
        _screen(app).query_one("#filter", Input).value = ""
        await pilot.press("ctrl+a")
        await until(pilot, lambda: len(search.requests) == 2 and _searched(app))
    assert [(r.query, r.within) for r in search.requests] == [
        ("flaky", slimetrail.Within(CWD, "current")),
        ("flaky", None),
    ]


async def test_the_key_of_the_scope_already_shown_leaves_an_edited_query_for_enter(tmp_path):
    search = FakeSearch(TWO)
    app = _app(tmp_path, search, query="flaky", content=True, scope=Scope.ALL)
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: _searched(app))
        await _type(pilot, " tests")
        await pilot.press("ctrl+a")
        await until(pilot, lambda: _status(app).startswith('enter searches "flaky tests"'))
    assert [r.query for r in search.requests] == ["flaky"]


async def test_ctrl_f_again_goes_back_to_filtering_names(tmp_path):
    runners = []
    search = FakeSearch(TWO)
    gate = search.hold("char")
    app = _app(
        tmp_path,
        search,
        query="char",
        content=True,
        scope=Scope.RECURSIVE,
        seams=_seams(search, runners=runners),
    )
    async with app.run_test() as pilot:
        await until(pilot, lambda: len(search.requests) == 1)
        await pilot.press("ctrl+f")
        await until(pilot, lambda: _ids(app) == ["s2"])
        assert [r.killed for r in runners] == [True]
        assert not _screen(app).query_one("#search-status", Label).display
        assert not _snippets(app).display
        assert _screen(app).query_one("#filter", Input).placeholder == "filter…"
        gate.set()


async def test_leaving_the_picker_kills_a_running_search(tmp_path):
    runners = []
    search = FakeSearch(TWO)
    gate = search.hold("flaky")
    app = _app(tmp_path, search, query="flaky", content=True, seams=_seams(search, runners=runners))
    async with app.run_test() as pilot:
        await until(pilot, lambda: len(search.requests) == 1)
        await pilot.press("escape")
    gate.set()
    assert app.return_value is None
    assert [r.killed for r in runners] == [True]


async def test_a_hit_the_rescan_brings_in_becomes_a_row_without_searching_again(tmp_path):
    gate = threading.Event()
    path_threads = _threads()
    search = FakeSearch(default=_outcome(_hit("fresh"), _hit("s0")))

    def refresher(path, now):
        gate.wait(5)
        return _scanned(tmp_path / "registry.json", [*path_threads, _thread("fresh")]), None

    app = _app(tmp_path, search, query="flaky", content=True, refresher=refresher)
    async with app.run_test(size=(200, 40)) as pilot:
        await until(pilot, lambda: _searched(app) and _ids(app) == ["s0"])
        assert "+1 archived or untracked" in _status(app)
        gate.set()
        await until(pilot, lambda: _ids(app) == ["fresh", "s0"])
    assert len(search.requests) == 1


async def test_an_empty_name_filter_suggests_searching_transcripts(tmp_path):
    app = _app(tmp_path, FakeSearch(), query="zzz")
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: _screen(app).query_one("#empty", Label).display)
        assert "ctrl+f to search transcripts" in _empty(app)


class _Host(App):
    def __init__(self, picker):
        super().__init__()
        self.picker = picker
        self.results = []

    def on_mount(self):
        self.push_screen(self.picker, callback=self.results.append)


def _hosted(tmp_path, search, *, runners=None):
    path = _seed(tmp_path, _threads())
    return _Host(
        PickerScreen(
            path,
            CWD,
            query="flaky",
            refresher=lambda p, now: (_scanned(path), None),
            presence=frozenset,
            target="codex",
            transcript_search=_seams(search, runners=runners),
        )
    )


async def test_a_hosted_picker_searches_transcripts_too(tmp_path):
    app = _hosted(tmp_path, FakeSearch(TWO))
    async with app.run_test() as pilot:
        await pilot.press("ctrl+f")
        await until(pilot, lambda: _ids(app) == ["s1", "s0"])
        await pilot.press("enter")
        await until(pilot, lambda: len(app.results) == 1)
    assert app.results[0].thread["sessionId"] == "s1"


async def test_a_hosted_picker_closed_by_its_host_kills_a_running_search(tmp_path):
    runners = []
    search = FakeSearch(TWO)
    gate = search.hold("flaky")
    app = _hosted(tmp_path, search, runners=runners)
    try:
        async with app.run_test() as pilot:
            await pilot.press("ctrl+f")
            await until(pilot, lambda: len(search.requests) == 1)
            app.exit()
            await pilot.pause()
    finally:
        gate.set()
    assert search.completed.wait(5)
    assert [r.killed for r in runners] == [True]


async def test_a_completed_hosted_picker_search_is_discarded_after_host_close(
    tmp_path, monkeypatch
):
    runners = []
    search = FakeSearch(TWO)
    before_post = threading.Event()
    release_post = threading.Event()
    after_post = threading.Event()
    posted = []
    post_message = PickerScreen.post_message

    def observe_post(screen, message):
        if isinstance(message, SearchLanded):
            before_post.set()
            assert release_post.wait(5)
            posted.append(post_message(screen, message))
            after_post.set()
            return posted[-1]
        return post_message(screen, message)

    monkeypatch.setattr(PickerScreen, "post_message", observe_post)
    app = _hosted(tmp_path, search, runners=runners)
    try:
        async with app.run_test() as pilot:
            await pilot.press("ctrl+f")
            await until(pilot, before_post.is_set)
            assert search.completed.is_set()
            app.exit()
            await pilot.pause()
    finally:
        release_post.set()
    assert after_post.wait(5)
    assert posted == [False]
    assert [r.killed for r in runners] == [True]


# -- the pure half ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "within", "argv_scope"),
    [
        (Scope.CWD, slimetrail.Within(CWD, "current"), "current"),
        (Scope.RECURSIVE, slimetrail.Within(CWD, "subtree"), "subtree"),
        (Scope.ALL, None, "all"),
    ],
)
def test_the_request_follows_the_pickers_scope(scope, within, argv_scope):
    request = transcripts.request("q", scope, CWD, ["codex"])
    assert (request.within, request.archived) == (within, "exclude")
    argv = slimetrail.search_argv(Path("/bin/st"), request)
    assert argv[argv.index("--scope") + 1] == argv_scope


def test_a_join_keeps_resumable_sessions_in_scope_and_counts_the_rest():
    reg = {
        "threads": [_thread("here"), _thread("away", project="/elsewhere"), _thread("")],
        "archived": [_thread("old")],
    }
    outcome = _outcome(_hit("away"), _hit("here"), _hit("old"), _hit("stranger"), _hit(""))
    found = transcripts.join(reg, outcome, scope=Scope.CWD, cwd=CWD)
    assert [thread["sessionId"] for thread in found.threads()] == ["here"]
    assert (found.unlisted, found.elsewhere) == (2, 1)


def test_a_timeout_after_the_picker_abandoned_the_search_starts_no_index_build():
    started = []
    search = FakeSearch({"q": slimetrail.SlimetrailTimeout("timed out after 300s")})
    runner = FakeRunner()
    runner.kill()
    request = transcripts.request("q", Scope.CWD, CWD, ["codex"])
    result = transcripts.run(_seams(search, started=started), request, runner)
    assert (result, started) == ("timed out after 300s", [])


def test_an_index_build_that_cannot_start_is_left_to_the_next_search():
    def start_index(agents, *, settle=0.5):
        raise slimetrail.SlimetrailUnavailable("no bundled binaries for x/y")

    seam = dataclasses.replace(_seams(FakeSearch()), start_index=start_index)
    assert transcripts.build_index(seam, ["codex"]) is None


@pytest.mark.parametrize(
    ("typed", "last", "running", "action"),
    [
        ("q", None, False, "search"),
        ("other", Searched("q"), True, "search"),
        ("q", Searched("q"), True, "wait"),
        ("", Searched("q"), True, "wait"),
        ("q", Searched("q", "boom"), False, "search"),
        ("", Searched("q", "boom"), False, "search"),
        ("q", Searched("q", _outcome()), False, "resume"),
        ("", Searched("q", _outcome()), False, "resume"),
        ("", None, False, "resume"),
    ],
)
def test_enter_searches_waits_or_resumes(typed, last, running, action):
    assert transcripts.enter_action(typed, last, running=running) == action


def test_the_status_never_shows_a_query_with_nothing_printable_as_none():
    keys = KeyHints(names="ctrl+f for names", everywhere="ctrl+a", widen=())
    status = transcripts.status(Searched("\x01"), "\x01", Found(), Progress(3, False), keys)
    assert status == 'Searching transcripts for ""… 3s'


@pytest.mark.parametrize(
    ("matches", "subagents", "detail"),
    [(1, 0, "1 match"), (3, 1, "3 matches · 1 subagent"), (2, 2, "2 matches · 2 subagents")],
)
def test_a_row_says_how_often_the_session_matched(matches, subagents, detail):
    match = _match("[user/message] q", subagent_hits=subagents)
    assert transcripts.row_detail(dataclasses.replace(match, matches=matches)) == detail


def _match(*texts, subagent_hits=0, has_own_hit=True):
    return ContentMatch(
        hit=_hit("s0"),
        thread=None,
        archived=False,
        filtered=False,
        has_own_hit=has_own_hit,
        matches=1,
        subagent_hits=subagent_hits,
        snippets=tuple(Snippet(t, None) for t in texts),
        first_match_ts=None,
    )


def _highlighted(text):
    return [text.plain[s.start : s.end] for s in text.spans if s.style == HIGHLIGHT]


def test_the_preview_highlights_every_occurrence_whatever_its_case():
    text = transcripts.preview(
        _match("[user/message] a Flaky test, then flaky again", "[assistant/message] FLAKY"),
        "flaky",
    )
    assert text.plain == (
        "[user/message] a Flaky test, then flaky again\n[assistant/message] FLAKY"
    )
    assert _highlighted(text) == ["Flaky", "flaky", "FLAKY"]
    assert [text.plain[s.start : s.end] for s in text.spans if s.style == "dim"] == [
        "[user/message] ",
        "[assistant/message] ",
    ]


def test_the_preview_matches_a_query_across_collapsed_whitespace():
    text = transcripts.preview(_match("[user/message] the flaky test"), "flaky   test")
    assert _highlighted(text) == ["flaky test"]


def test_the_preview_highlights_a_query_with_regex_characters_literally():
    text = transcripts.preview(_match("[user/message] call f(x) and fx"), "f(x)")
    assert _highlighted(text) == ["f(x)"]


def test_the_preview_shows_a_snippet_without_a_label_whole():
    text = transcripts.preview(_match("a flaky title"), "flaky")
    assert (text.plain, _highlighted(text)) == ("a flaky title", ["flaky"])


def test_the_preview_highlights_nothing_for_an_empty_query():
    text = transcripts.preview(_match("[user/message] flaky"), "")
    assert (text.plain, _highlighted(text)) == ("[user/message] flaky", [])


def test_the_preview_says_how_many_subagents_matched():
    text = transcripts.preview(_match(subagent_hits=2, has_own_hit=False), "q")
    assert text.plain == "matched in 2 subagents"


def test_the_preview_says_subagents_also_matched_after_the_sessions_own_snippets():
    text = transcripts.preview(_match("[user/message] q", subagent_hits=1), "q")
    assert text.plain == "[user/message] q\nalso matched in 1 subagent"


def test_a_match_without_snippets_says_so():
    assert transcripts.preview(_match(), "q").plain == "no snippet to show"
