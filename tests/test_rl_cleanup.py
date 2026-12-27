import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import zstandard
from ringleader import cleanup, decisions, exclusions, paths, registry, scanner, stateio
from ringleader.sources.base import IndexUpdate

import cleanup_world as world
from cleanup_world import AGENTS, add, allow, canary, rl, rl_json, session_id

PROVES = cleanup.PRESENCE_PROVES


@pytest.fixture(autouse=True)
def _presence(monkeypatch):
    monkeypatch.setattr(cleanup, "PRESENCE_PROVES", cleanup.PRESENCE_PROVES | {"cursor"})
    world.set_presence()


def _ref(agent, name):
    return agent, session_id(agent, name)


def _name(agent, name):
    return f"{agent}:{session_id(agent, name)}"


def _reg():
    return registry.load_registry(paths.default_registry())


def _worklist(capsys, listed, *extra):
    code, doc = rl_json(capsys, "cleanup", "list", "--sessions", listed, *extra)
    assert code == 0, doc
    return doc


def _apply(capsys, listed, *extra):
    code, doc = rl_json(capsys, "cleanup", "apply", "--sessions", listed, *extra)
    assert code == 0, doc
    return {row["id"]: row for row in doc["sessions"]}


def _record(capsys, listed, who, outcome, notes=None):
    code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code == 0, doc
    extra = ("--from-file", notes) if notes else ()
    return rl_json(
        capsys, "cleanup", "record", who, "--sessions", listed,
        "--outcome", outcome, "--if-fingerprint", doc["fingerprint"], *extra,
    )  # fmt: skip


def _skips(doc):
    return {row["id"]: row["reason"] for row in doc["skipped"]}


def test_a_backlog_of_every_agent_and_kind(tmp_path, capsys):
    kinds = {
        "finished": {"turns": 30},
        "unfinished": {"turns": 30},
        "running": {},
        "recent": {"days": 0.1},
        "excluded": {},
        "protected": {"cwd": "/work/keep"},
        "empty": {},
        "unlisted": {},
    }
    files = {(a, k): add(a, k, **opts) for a in AGENTS for k, opts in kinds.items()}
    world.set_presence([_ref(a, "running") for a in AGENTS])
    world.exclude(tmp_path, sessions=[_ref(a, "excluded") for a in AGENTS])
    world.set_config(cleanup_delete=True, cleanup_never_delete=["/work/keep"])
    listed = allow(tmp_path, *(_ref(a, k) for a in AGENTS for k in kinds if k != "unlisted"))
    notes = tmp_path / "notes.md"
    notes.write_text("# Keep this\n")
    before = world.snapshot(tmp_path)

    doc = _worklist(capsys, listed, "--limit", "50")
    judge = {"finished", "unfinished", "protected", "empty"}
    assert {i["id"] for i in doc["items"]} == {_name(a, k) for a in AGENTS for k in judge}
    assert _skips(doc) == {
        _name(a, k): k for a in AGENTS for k in ("running", "recent", "excluded")
    }
    no_companions = {"codex", "pi"}
    for agent in AGENTS:
        assert _record(capsys, listed, _name(agent, "finished"), "harvested", str(notes))[0] == 0
        assert _record(capsys, listed, _name(agent, "unfinished"), "unfinished")[0] == 0
        assert _record(capsys, listed, _name(agent, "protected"), "nothing")[0] == 0
        empty_outcome = "worthless" if agent in no_companions else "nothing"
        assert _record(capsys, listed, _name(agent, "empty"), empty_outcome)[0] == 0
    report = _apply(capsys, listed, "--limit", "50")

    results = {
        "finished": "archived",
        "unfinished": "skipped",
        "running": "skipped",
        "recent": "skipped",
        "excluded": "skipped",
        "protected": "archived",
    }
    expected_results = {_name(a, k): result for a in AGENTS for k, result in results.items()}
    for agent in AGENTS:
        expected_results[_name(agent, "empty")] = "deleted" if agent == "pi" else "archived"
    assert report[_name("codex", "empty")]["detail"] == "excluded Codex sessions were not checked"
    assert {i: row["result"] for i, row in report.items()} == expected_results
    after = world.snapshot(tmp_path)
    for (_agent, kind), path in files.items():
        gone = kind in ("finished", "protected", "empty")
        assert path.exists() != gone, (path, kind)
        if not gone:
            for owned in filter(os.path.exists, world.owned_files(path)):
                key = str(owned.relative_to(tmp_path))
                assert after[key] == before[key]
    archived = {registry.qualified_id(row): row for row in _reg()["archived"]}
    assert archived.keys() == {_name(a, k) for a in AGENTS for k in ("finished", "protected")} | {
        _name(a, "empty") for a in AGENTS if a != "pi"
    }
    assert all(os.path.exists(row["archivePath"]) for row in archived.values())
    assert {registry.qualified_id(row) for row in _reg()["deleted"]} == {_name("pi", "empty")}


@pytest.fixture
def listed_and_not(tmp_path):
    """A listed session per agent, beside one that is not listed and one that is excluded."""
    paths_ = {(a, k): add(a, k) for a in AGENTS for k in ("listed", "other", "excluded")}
    world.exclude(tmp_path, sessions=[_ref(a, "excluded") for a in AGENTS])
    listed = allow(tmp_path, *(_ref(a, k) for a in AGENTS for k in ("listed", "excluded")))
    return paths_, listed


def _whole_run(capsys, listed):
    with world.opened_files() as opened:
        _worklist(capsys, listed)
        for agent in AGENTS:
            _record(capsys, listed, _name(agent, "listed"), "nothing")
        _apply(capsys, listed)
    return opened


def _touched(opened, files, kind):
    return {
        str(path)
        for (_agent, k), transcript in files.items()
        if k == kind
        for path in world.owned_files(transcript)
        if any(str(path) in name for name in opened)
    }


def test_only_listed_conversations_and_other_codex_headers_are_opened(
    listed_and_not, tmp_path, capsys
):
    files, listed = listed_and_not
    before = world.snapshot(tmp_path)

    opened = _whole_run(capsys, listed)

    assert len(_touched(opened, files, "listed")) >= len(AGENTS)
    assert _touched(opened, files, "other") == {str(files["codex", "other"])}
    assert _touched(opened, files, "excluded") == set()
    after = world.snapshot(tmp_path)
    for (_agent, kind), transcript in files.items():
        if kind != "listed":
            for path in filter(os.path.exists, world.owned_files(transcript)):
                key = str(path.relative_to(tmp_path))
                assert after[key] == before[key]
    known = {registry.qualified_id(row) for row in _reg()["threads"] + _reg()["archived"]}
    assert known <= {_name(a, "listed") for a in AGENTS}


def test_registry_rows_of_other_sessions_stay_as_they_are(listed_and_not, tmp_path, capsys):
    _files, listed = listed_and_not
    rl(capsys, "session", "refresh")
    others = {_name(a, "other") for a in AGENTS}
    for who in others:
        named = ("--status", "finished", "--what", "x", "--name", "nightly")
        assert rl(capsys, "session", "set", "--session", who, *named)[0] == 0
    world.set_config(session_filters=["nightly"])
    before = [row for row in _reg()["threads"] if registry.qualified_id(row) in others]

    _whole_run(capsys, listed)

    after = [row for row in _reg()["threads"] if registry.qualified_id(row) in others]
    assert len(after) == len(AGENTS)
    assert after == before
    assert _worklist(capsys, listed)["notListed"] == len(AGENTS)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "[]",
        "{",
        '{"version": 1, "kind": "cleanup_sessions", "sessions": []}',
        '{"version": 2, "kind": "cleanup_sessions", "sessions": [{"agent": "codex", "id": "a"}]}',
        '{"version": 1, "sessions": [{"agent": "codex", "id": "a"}]}',
        '{"version": 1, "kind": "cleanup_sessions", "sessions": [{"agent": "codex", "id": "*"}]}',
        '{"version": 1, "kind": "cleanup_sessions", "sessions": [{"agent": "codex", "id": "../a"}]}',
        '{"version": 1, "kind": "cleanup_sessions", "sessions": [{"agent": "nope", "id": "a"}]}',
        '{"version": 1, "kind": "cleanup_sessions", "sessions": ["codex:a"]}',
        '{"version": 1, "kind": "cleanup_sessions", "sessions": [{"agent": "pi", "agent": "codex", "id": "a"}]}',
        '{"version": 1, "kind": "cleanup_sessions", "sessions": [{"agent": "pi", "id": "a", "x": 1}]}',
    ],
)
@pytest.mark.parametrize("verb", ["list", "apply"])
def test_a_missing_empty_or_malformed_list_does_nothing(text, verb, tmp_path, capsys):
    transcript = add("codex", "a")
    target = tmp_path / "allow.json"
    if text is not None:
        target.write_text(text)

    with world.opened_files() as opened:
        code, doc = rl_json(capsys, "cleanup", verb, "--sessions", str(target))

    assert code == 1
    assert "nothing was done" in doc["message"]
    assert str(transcript) not in opened
    assert not paths.default_registry().exists()


@pytest.mark.parametrize("text", ["", "{", "{}", '{"version": 1, "sessions": []}'])
def test_an_unusable_exclusion_list_stops_the_run(text, tmp_path, capsys):
    transcript = add("codex", "a")
    world.exclude(tmp_path).write_text(text)
    listed = allow(tmp_path, _ref("codex", "a"))

    with world.opened_files() as opened:
        code, doc = rl_json(capsys, "cleanup", "apply", "--sessions", listed)

    assert code == 1
    assert "nothing was read or changed" in doc["message"]
    assert str(transcript) not in opened


def _judged(capsys, tmp_path, *, days=30.0, turns=2, cwd="/work/app", outcome="nothing"):
    path = add("codex", "s", days=days, turns=turns, cwd=cwd)
    listed = allow(tmp_path, _ref("codex", "s"))
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\n")
    code, doc = _record(
        capsys, listed, _name("codex", "s"), outcome, str(notes) if outcome == "harvested" else None
    )
    assert code == 0, doc
    return path, listed


def _result(capsys, listed):
    [row] = _apply(capsys, listed).values()
    return row["result"], row["reason"]


def test_deletes_when_every_condition_holds(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path, listed = _judged(capsys, tmp_path, outcome="worthless")

    assert _result(capsys, listed) == ("deleted", None)
    assert not path.exists()


def test_with_the_switch_off_it_lists_what_it_would_delete(tmp_path, capsys):
    path, listed = _judged(capsys, tmp_path, outcome="worthless")

    assert _worklist(capsys, listed)["wouldDelete"] == [_name("codex", "s")]
    assert _result(capsys, listed) == ("would_delete", None)
    assert path.exists()


@pytest.mark.parametrize("value", ["on", 1, "true", None])
def test_only_a_real_true_turns_deleting_on(value, tmp_path, capsys):
    path, listed = _judged(capsys, tmp_path, outcome="worthless")
    world.set_config(cleanup_delete=value)

    assert _result(capsys, listed) == ("would_delete", None)
    assert path.exists()


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"turns": 30}, ("archived", None)),
        ({"days": 3, "outcome": "worthless"}, ("skipped", "too_young_to_delete")),
        ({"outcome": "harvested"}, ("archived", None)),
        ({"outcome": "unfinished"}, ("skipped", "unfinished")),
        ({"cwd": "/work/keep/sub", "outcome": "worthless"}, ("archived", None)),
        ({"outcome": "nothing"}, ("archived", None)),
    ],
)
def test_no_delete_when_one_condition_fails(changes, expected, tmp_path, capsys):
    world.set_config(cleanup_delete=True, cleanup_never_delete=["/work/keep"])
    _path, listed = _judged(capsys, tmp_path, **changes)

    assert _result(capsys, listed) == expected
    assert _reg()["deleted"] == []


def test_no_delete_without_an_outcome(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path = add("codex", "s")

    assert _result(capsys, allow(tmp_path, _ref("codex", "s"))) == ("waiting", "not_judged")
    assert path.exists()


def test_an_outcome_counts_only_for_the_content_it_was_given_for(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path, listed = _judged(capsys, tmp_path)
    with path.open("a") as handle:
        handle.write("{}\n")
    world.age(path, 30)

    assert _result(capsys, listed) == ("waiting", "not_judged")
    assert path.exists()


@pytest.mark.parametrize(
    ("protect", "reason"),
    [
        (lambda _t: world.set_presence([_ref("codex", "s")]), "running"),
        (lambda _t: world.set_presence(state="missing"), "presence_unknown"),
        (lambda _t: world.set_presence(problems=["a store is unreadable"]), "presence_unknown"),
        (lambda t: world.exclude(t, sessions=[_ref("codex", "s")]), "excluded"),
        (lambda _t: world.set_config(cleanup_quiet_for="6w"), "recent"),
    ],
)
def test_a_protected_session_is_neither_archived_nor_deleted(protect, reason, tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path, listed = _judged(capsys, tmp_path)
    protect(tmp_path)

    assert _result(capsys, listed) == ("skipped", reason)
    assert path.exists()


@pytest.mark.parametrize(("verb", "reason"), [("keep", "kept"), ("snooze", "snoozed")])
def test_a_kept_or_snoozed_session_is_left_alone(verb, reason, tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path, listed = _judged(capsys, tmp_path)
    assert rl(capsys, "session", verb, _name("codex", "s"))[0] == 0

    assert _result(capsys, listed) == ("skipped", reason)
    assert path.exists()


def test_a_session_missing_from_todays_list_is_not_looked_at(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path, _yesterday = _judged(capsys, tmp_path)
    add("codex", "another")
    today = allow(tmp_path, _ref("codex", "another"))

    with world.opened_files() as opened:
        report = _apply(capsys, today)

    assert report.keys() == {_name("codex", "another")}
    assert path.exists()
    assert str(path) not in opened


@pytest.mark.parametrize("delete", [True, False])
def test_a_change_between_the_judgement_and_the_action_wins(delete, tmp_path, capsys, monkeypatch):
    world.set_config(cleanup_delete=delete)
    path, listed = _judged(capsys, tmp_path, turns=2 if delete else 30)
    execute = decisions.execute

    def write_first(op, ctx):
        stamp = path.stat().st_mtime_ns
        text = path.read_text()
        path.write_text(text.replace("line 0", "LINE 0"))
        os.utime(path, ns=(stamp, stamp))
        return execute(op, ctx)

    monkeypatch.setattr(decisions, "execute", write_first)

    assert _result(capsys, listed) == ("skipped", "changed")
    assert path.exists()


def test_a_session_that_starts_running_before_the_action_is_left(tmp_path, capsys, monkeypatch):
    path, listed = _judged(capsys, tmp_path, turns=30)
    execute = decisions.execute

    def start_first(op, ctx):
        world.set_presence([_ref("codex", "s")])
        return execute(op, ctx)

    monkeypatch.setattr(decisions, "execute", start_first)

    assert _result(capsys, listed) == ("skipped", "running")
    assert path.exists()


def test_the_judgement_must_name_the_current_content(tmp_path, capsys):
    path = add("codex", "s")
    listed, who = allow(tmp_path, _ref("codex", "s")), _name("codex", "s")
    _code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    with path.open("a") as handle:
        handle.write("{}\n")
    world.age(path, 30)

    code, answer = rl_json(
        capsys, "cleanup", "record", who, "--sessions", listed,
        "--outcome", "nothing", "--if-fingerprint", doc["fingerprint"],
    )  # fmt: skip

    assert code == 1
    assert "changed since it was read" in answer["message"]


def test_a_harvest_is_saved_once_for_the_same_content(tmp_path, capsys):
    _path, listed = _judged(capsys, tmp_path, outcome="harvested")
    row = next(iter(_reg()["threads"]))
    notes = tmp_path / "again.md"
    notes.write_text("# Again\n")

    code, doc = rl_json(
        capsys, "cleanup", "record", _name("codex", "s"), "--sessions", listed, "--outcome",
        "harvested", "--if-fingerprint", row["fileFingerprint"], "--from-file", str(notes),
    )  # fmt: skip

    assert code == 1
    assert "already harvested" in doc["message"]
    assert len(next(iter(_reg()["threads"]))["harvestPath"]) == 1


def test_a_stopped_run_continues_without_repeating_finished_work(tmp_path, capsys):
    names = ["a", "b", "c", "d"]
    for days, name in zip((40, 30, 20, 10), names, strict=True):
        add("codex", name, days=days, turns=30)
    listed = allow(tmp_path, *(_ref("codex", n) for n in names))
    first = _worklist(capsys, listed, "--limit", "2")
    assert [i["id"] for i in first["items"]] == [_name("codex", n) for n in "ab"]
    assert first["remaining"] == 2
    _record(capsys, listed, _name("codex", "a"), "nothing")
    rl_json(capsys, "cleanup", "read", _name("codex", "b"), "--sessions", listed)

    second = _worklist(capsys, listed, "--limit", "2")

    assert [i["id"] for i in second["items"]] == [_name("codex", n) for n in "cd"]
    assert second["ready"] == [_name("codex", "a")]
    third = _worklist(capsys, listed)
    assert [i["id"] for i in third["items"]] == [_name("codex", n) for n in "cdb"]


def test_a_failing_session_is_reported_and_does_not_block_the_others(tmp_path, capsys):
    for days, name in ((40, "bad"), (30, "good")):
        add("codex", name, days=days, turns=30)
    listed = allow(tmp_path, *(_ref("codex", n) for n in ("bad", "good")))
    for name in ("bad", "good"):
        _record(capsys, listed, _name("codex", name), "nothing")
    clash = paths.archive_root() / "app"
    clash.mkdir(parents=True)
    transcript = next(r for r in _reg()["threads"] if r["sessionId"] == session_id("codex", "bad"))
    (clash / os.path.basename(transcript["file"])).write_text("{}\n")

    first = _apply(capsys, listed, "--limit", "1")
    second = _apply(capsys, listed, "--limit", "1")

    assert first[_name("codex", "bad")]["result"] == "failed"
    assert second[_name("codex", "good")]["result"] == "archived"
    assert os.path.exists(transcript["file"])


def test_an_unreadable_session_is_reported_and_the_rest_goes_on(tmp_path, capsys):
    path = add("codex", "bad")
    add("codex", "good")
    path.chmod(0)
    listed = allow(tmp_path, *(_ref("codex", n) for n in ("bad", "good")))

    doc = _worklist(capsys, listed)
    path.chmod(0o600)

    assert [i["id"] for i in doc["items"]] == [_name("codex", "good")]
    assert _skips(doc).keys() == {_name("codex", "bad")}


def test_a_second_run_at_the_same_time_is_turned_away(tmp_path, capsys):
    path, listed = _judged(capsys, tmp_path, turns=30)

    with stateio.cleanup_lock() as free:
        assert free
        busy = subprocess.run(
            [sys.executable, "-P", "-m", "ringleader", "cleanup", "apply", "--sessions", listed, "--json"],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip

    assert busy.returncode == 1
    assert "another clean-up is running" in json.loads(busy.stdout)["message"]
    assert path.exists()
    assert _result(capsys, listed) == ("archived", None)


def test_nothing_in_the_worklist_or_report_shows_session_text(tmp_path, capsys):
    for agent in AGENTS:
        for name in ("listed", "excluded", "other"):
            add(agent, name)
    rl(capsys, "session", "refresh")
    world.exclude(tmp_path, sessions=[_ref(a, "excluded") for a in AGENTS])
    listed = allow(tmp_path, *(_ref(a, k) for a in AGENTS for k in ("listed", "excluded")))
    for verb in ("list", "apply"):
        for flags in ((), ("--json",)):
            code, out, err = rl(capsys, "cleanup", verb, "--sessions", listed, *flags)
            assert code == 0
            assert "canary" not in out + err
            assert all(session_id(a, "other") not in out for a in AGENTS)


def test_a_dry_run_changes_no_file(tmp_path, capsys):
    path, listed = _judged(capsys, tmp_path, turns=30)

    [row] = _apply(capsys, listed, "--dry-run").values()

    assert row["result"] == "would_archive"
    assert path.exists()


def test_a_link_or_a_second_file_with_the_same_id_is_left_alone(tmp_path, capsys):
    path = add("claude-code", "s")
    other = add("claude-code", "target")
    twin = path.parent.parent / "-elsewhere" / path.name
    twin.parent.mkdir()
    twin.write_text(path.read_text())
    linked = path.with_name(f"{session_id('claude-code', 'link')}.jsonl")
    linked.symlink_to(other)
    listed = allow(tmp_path, _ref("claude-code", "s"), _ref("claude-code", "link"))

    with world.opened_files() as opened:
        doc = _worklist(capsys, listed)

    assert set(_skips(doc).values()) == {"ambiguous"}
    assert not {str(path), str(twin), str(linked), str(other)} & set(opened)


def test_another_home_is_skipped(tmp_path, capsys):
    path = add("codex", "s")
    target = tmp_path / "allow.json"
    entry = {"agent": "codex", "id": session_id("codex", "s"), "home": str(tmp_path / "other")}
    target.write_text(json.dumps({"version": 1, "kind": "cleanup_sessions", "sessions": [entry]}))

    with world.opened_files() as opened:
        doc = _worklist(capsys, str(target))

    assert _skips(doc) == {_name("codex", "s"): "other_home"}
    assert str(path) not in opened


def test_agents_without_transcript_files_are_reported_as_unsupported(tmp_path, capsys):
    listed = allow(tmp_path, ("opencode", "ses_1"), ("devin", "calm-otter"))

    assert _skips(_worklist(capsys, listed)) == {
        "opencode:ses_1": "unsupported_agent",
        "devin:calm-otter": "unsupported_agent",
    }


def test_cursor_sessions_are_left_because_presence_cannot_prove_them_idle(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(cleanup, "PRESENCE_PROVES", PROVES)
    for agent in ("cursor", "codex"):
        add(agent, "s")

    sessions = allow(tmp_path, _ref("cursor", "s"), _ref("codex", "s"))
    _code, doc = rl_json(capsys, "cleanup", "list", "--sessions", sessions)

    assert doc["skipped"] == [{"id": _name("cursor", "s"), "reason": "presence_unknown"}]
    assert [item["id"] for item in doc["items"]] == [_name("codex", "s")]


def test_the_session_it_runs_inside_counts_as_running(tmp_path, capsys, monkeypatch):
    add("codex", "s")
    monkeypatch.setenv("CODEX_THREAD_ID", session_id("codex", "s"))

    doc = _worklist(capsys, allow(tmp_path, _ref("codex", "s")))

    assert _skips(doc) == {_name("codex", "s"): "running"}


def test_reading_shows_the_text_as_untrusted_and_shortens_it(tmp_path, capsys):
    add("codex", "s", turns=40)
    listed = allow(tmp_path, _ref("codex", "s"))

    _code, doc = rl_json(
        capsys, "cleanup", "read", session_id("codex", "s"), "--sessions", listed,
        "--max-chars", "200",
    )  # fmt: skip

    assert canary("codex", "s") in doc["untrustedText"]
    assert "characters left out" in doc["untrustedText"]
    assert doc["leftOutChars"] > 0


def test_exclusion_wins_over_the_callers_list(tmp_path, capsys):
    path = add("codex", "s")
    world.exclude(tmp_path, sessions=[_ref("codex", "s")])
    listed = allow(tmp_path, _ref("codex", "s"))

    with world.opened_files() as opened:
        code, doc = rl_json(capsys, "cleanup", "read", _name("codex", "s"), "--sessions", listed)

    assert code == 1
    assert "excluded" in doc["message"]
    assert str(path) not in opened
    with pytest.raises(exclusions.SessionExcluded):
        exclusions.check(path)


def test_the_list_can_come_from_stdin(tmp_path, capsys, monkeypatch):
    add("codex", "s")
    text = Path(allow(tmp_path, _ref("codex", "s"))).read_text()
    monkeypatch.setattr("sys.stdin", io.StringIO(text))

    code, doc = rl_json(capsys, "cleanup", "list", "--sessions", "-")

    assert code == 0
    assert [item["id"] for item in doc["items"]] == [_name("codex", "s")]


def test_the_settings_can_be_set_shown_and_reset(tmp_path, capsys):
    folders = f"{tmp_path / 'a'}{os.pathsep}{tmp_path / 'b'}"
    for key, value in (("delete", "on"), ("quiet_for", "3d"), ("never_delete", folders)):
        assert rl(capsys, "config", "set", f"cleanup.{key}", value)[0] == 0
    shown = rl(capsys, "config", "show")[1]
    assert "cleanup.delete: on\ncleanup.quiet_for: 3d\n" in shown
    assert f"cleanup.never_delete: {folders}\n" in shown

    for key, value in (("delete", "default"), ("quiet_for", "default"), ("never_delete", "none")):
        assert rl(capsys, "config", "set", f"cleanup.{key}", value)[0] == 0
    shown = rl(capsys, "config", "show")[1]
    assert "cleanup.delete: off\ncleanup.quiet_for: 1d\ncleanup.never_delete: none\n" in shown


@pytest.mark.parametrize(
    ("key", "value"), [("delete", "yes"), ("quiet_for", "0"), ("never_delete", "relative/folder")]
)
def test_a_wrong_setting_is_refused_and_not_saved(key, value, capsys):
    before = rl(capsys, "config", "show")[1]

    assert rl(capsys, "config", "set", f"cleanup.{key}", value)[0] != 0

    assert rl(capsys, "config", "show")[1] == before


def test_a_longer_quiet_time_leaves_a_session_unchanged_for_a_week(tmp_path, capsys):
    add("codex", "week", days=7)
    add("codex", "older", days=9)
    listed = allow(tmp_path, _ref("codex", "week"), _ref("codex", "older"))
    assert rl(capsys, "config", "set", "cleanup.quiet_for", "8d")[0] == 0

    doc = _worklist(capsys, listed)

    assert _skips(doc) == {_name("codex", "week"): "recent"}
    assert [item["id"] for item in doc["items"]] == [_name("codex", "older")]


@pytest.mark.parametrize("state", ["running", "kept"])
@pytest.mark.parametrize("agent", AGENTS)
def test_an_id_in_another_case_names_no_session(agent, state, tmp_path, capsys):
    path = add(agent, "s")
    rl(capsys, "session", "refresh")
    if state == "running":
        world.set_presence([(agent, session_id(agent, "s"))])
    else:
        assert rl(capsys, "session", "keep", _name(agent, "s"))[0] == 0
    world.set_config(cleanup_delete=True)
    assert _skips(_worklist(capsys, allow(tmp_path, _ref(agent, "s")))) == {
        _name(agent, "s"): state
    }
    typed = session_id(agent, "s").upper()

    doc = _worklist(capsys, allow(tmp_path, (agent, typed)))

    assert _skips(doc) == {f"{agent}:{typed}": "not_found"}
    assert path.exists()


def _append(path):
    with path.open("a") as fh:
        fh.write('{"type": "user", "message": {"role": "user", "content": "new"}}\n')


@pytest.mark.parametrize("query", [2, 3])
@pytest.mark.parametrize("delete", [False, True])
def test_a_line_written_while_presence_is_asked_for_wins(
    delete, query, tmp_path, capsys, monkeypatch
):
    path, listed = _judged(capsys, tmp_path, turns=2 if delete else 30)
    world.set_config(cleanup_delete=delete)
    ask, asked = cleanup.read_presence, []

    def write_then_answer(agents):
        answer = ask(agents)
        asked.append(answer)
        # the first is for the survey, the other two come right before the action
        if len(asked) == query:
            _append(path)
        return answer

    monkeypatch.setattr(cleanup, "read_presence", write_then_answer)

    assert _result(capsys, listed) == ("skipped", "changed")
    assert len(asked) == 3
    assert '"new"' in path.read_text()


@pytest.mark.parametrize("delete", [False, True])
def test_a_line_written_while_the_picker_is_updated_wins(delete, tmp_path, capsys, monkeypatch):
    path, listed = _judged(capsys, tmp_path, turns=2 if delete else 30)
    world.set_config(cleanup_delete=delete)
    shown = []

    def write_and_hide(_thread):
        _append(path)
        return IndexUpdate.UPDATED

    monkeypatch.setattr(scanner, "hide_from_picker", write_and_hide)
    monkeypatch.setattr(scanner, "show_in_picker", lambda _thread, file: shown.append(file))

    assert _result(capsys, listed) == ("skipped", "changed")
    assert '"new"' in path.read_text()
    assert shown == [str(path)]


def test_a_last_look_that_fails_lists_the_session_again(tmp_path, capsys, monkeypatch):
    path, listed = _judged(capsys, tmp_path, turns=30)
    shown = []

    def broken(*_args):
        raise OSError("the disk is gone")

    def hide(_thread):
        monkeypatch.setattr(cleanup, "_quiet", broken)
        return IndexUpdate.UPDATED

    monkeypatch.setattr(scanner, "hide_from_picker", hide)
    monkeypatch.setattr(scanner, "show_in_picker", lambda _thread, file: shown.append(file))

    result, _reason = _result(capsys, listed)

    assert (result, shown, path.exists()) == ("failed", [str(path)], True)


def _init_git_repo(path: Path, remote: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True, env=env
    )
    (path / "README.md").write_text("# Repo\n")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "init", "--no-gpg-sign"], check=True, env=env
    )
    if remote:
        subprocess.run(
            ["git", "-C", str(path), "remote", "add", "origin", remote], check=True, env=env
        )
    return path


def test_record_with_repo_and_refusals(tmp_path, capsys):
    parent = tmp_path / "workspace"
    parent.mkdir()
    repo_a = _init_git_repo(parent / "repo-a", "https://github.com/example/repo-a.git")
    repo_b = _init_git_repo(parent / "repo-b", "https://github.com/example/repo-b.git")
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()

    add("codex", "parent", cwd=str(parent))
    add("codex", "clear", cwd=str(repo_a))
    listed = allow(tmp_path, _ref("codex", "parent"), _ref("codex", "clear"))
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\n")

    code, doc = rl_json(capsys, "cleanup", "read", _name("codex", "parent"), "--sessions", listed)
    assert code == 0
    fp_parent = doc["fingerprint"]

    # Non-checkout folder is refused and saves nothing.
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        _name("codex", "parent"),
        "--sessions",
        listed,
        "--outcome",
        "harvested",
        "--if-fingerprint",
        fp_parent,
        "--from-file",
        str(notes),
        "--repo",
        str(non_repo),
    )
    assert code == 1 and "not a Git checkout" in err["message"]
    assert not list((Path(os.environ["XDG_DATA_HOME"]) / "ringleader" / "harvests").glob("*.md"))
    assert _reg()["threads"][0].get("cleanup", {}).get("outcome") is None

    # Valid --repo records the destination in the harvest file.
    code, recorded = rl_json(
        capsys,
        "cleanup",
        "record",
        _name("codex", "parent"),
        "--sessions",
        listed,
        "--outcome",
        "harvested",
        "--if-fingerprint",
        fp_parent,
        "--from-file",
        str(notes),
        "--repo",
        str(repo_b),
    )
    assert code == 0 and recorded["outcome"] == "harvested"
    harvest_path = Path(recorded["harvestPath"])
    text_before = harvest_path.read_text()
    assert f"folderPath: {repo_b.resolve()}" in text_before
    assert "repoUrl: github.com/example/repo-b" in text_before

    # A later scan does not overwrite the named repository.
    assert rl(capsys, "session", "refresh")[0] == 0
    assert harvest_path.read_text() == text_before

    # Clear destination cannot be silently replaced by another repository.
    code, clear_doc = rl_json(
        capsys, "cleanup", "read", _name("codex", "clear"), "--sessions", listed
    )
    assert code == 0
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        _name("codex", "clear"),
        "--sessions",
        listed,
        "--outcome",
        "harvested",
        "--if-fingerprint",
        clear_doc["fingerprint"],
        "--from-file",
        str(notes),
        "--repo",
        str(repo_b),
    )
    assert code == 1 and "already has a clear destination" in err["message"]
    assert (
        len(list((Path(os.environ["XDG_DATA_HOME"]) / "ringleader" / "harvests").glob("*.md"))) == 1
    )


def test_read_leaves_out_injected_instructions_and_gives_space_to_conversation(tmp_path, capsys):
    injected = (
        "# AGENTS.md instructions for /tmp/repo\n\n<INSTRUCTIONS>\n" + ("rule\n" * 200),
        "<environment_context>\n  <cwd>/tmp/repo</cwd>\n</environment_context>",
        "<skill>\n<name>demo</name>\n" + ("step\n" * 100) + "</skill>",
    )
    turns = [
        ("user", injected[0]),
        ("user", injected[1]),
        ("user", injected[2]),
        ("user", "Real user question about bug 42"),
        ("assistant", "Real assistant answer explaining the fix."),
    ]
    codex_sid = session_id("codex", "injected")
    codex_path = world._codex(codex_sid, "/tmp/repo", turns)
    old = world.NOW.timestamp() - 5 * 86400
    os.utime(codex_path, (old, old))
    # Also test Claude Code isMeta user message.
    claude_sid = session_id("claude-code", "meta")
    claude_path = Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"]) / "-tmp" / f"{claude_sid}.jsonl"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    claude_path.write_text(
        "".join(
            json.dumps(r) + "\n"
            for r in [
                {
                    "sessionId": claude_sid,
                    "cwd": "/tmp",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "type": "user",
                    "isMeta": True,
                    "uuid": "m1",
                    "message": {"role": "user", "content": "Injected skill " + ("x" * 300)},
                },
                {
                    "sessionId": claude_sid,
                    "cwd": "/tmp",
                    "timestamp": "2026-09-01T10:00:01Z",
                    "type": "user",
                    "isMeta": True,
                    "origin": {"kind": "peer", "from": "coordinator", "msg_id": "msg-1"},
                    "uuid": "m2",
                    "message": {"role": "user", "content": "Delivered task from peer"},
                },
                {
                    "sessionId": claude_sid,
                    "cwd": "/tmp",
                    "timestamp": "2026-09-01T10:00:02Z",
                    "type": "user",
                    "uuid": "u1",
                    "message": {"role": "user", "content": "Actual Claude prompt"},
                },
            ]
        )
    )
    old = world.NOW.timestamp() - 5 * 86400
    os.utime(claude_path, (old, old))

    listed = allow(tmp_path, _ref("codex", "injected"), ("claude-code", claude_sid))
    code, codex_doc = rl_json(
        capsys,
        "cleanup",
        "read",
        _name("codex", "injected"),
        "--sessions",
        listed,
        "--max-chars",
        "200",
    )
    assert code == 0
    assert codex_doc["leftOutInjectedChars"] > 1000
    assert "characters of injected instructions left out]" in codex_doc["untrustedText"]
    assert "Real user question about bug 42" in codex_doc["untrustedText"]
    assert "Real assistant answer explaining the fix." in codex_doc["untrustedText"]
    assert "# AGENTS.md instructions" not in codex_doc["untrustedText"]
    assert "<environment_context>" not in codex_doc["untrustedText"]
    assert "<skill>" not in codex_doc["untrustedText"]

    code, claude_doc = rl_json(
        capsys,
        "cleanup",
        "read",
        f"claude-code:{claude_sid}",
        "--sessions",
        listed,
        "--max-chars",
        "200",
    )
    assert code == 0
    assert claude_doc["leftOutInjectedChars"] > 300
    assert "Delivered task from peer" in claude_doc["untrustedText"]
    assert "Actual Claude prompt" in claude_doc["untrustedText"]
    assert "Injected skill" not in claude_doc["untrustedText"]

    # Regular export still keeps the full transcript.
    code, exported = rl_json(capsys, "data", "export", _name("codex", "injected"))
    assert code == 0
    assert "# AGENTS.md instructions" in exported["items"][0]["text"]


def test_read_again_across_outcomes_and_interrupted_run(tmp_path, capsys):
    path = add("codex", "again")
    add("codex", "excluded")
    world.exclude(tmp_path, sessions=[_ref("codex", "excluded")])
    listed = allow(tmp_path, _ref("codex", "again"), _ref("codex", "excluded"))
    notes = tmp_path / "notes.md"
    notes.write_text("# Harvested\n")
    name = _name("codex", "again")

    # Excluded session is never read even with --again.
    assert (
        rl_json(
            capsys, "cleanup", "read", _name("codex", "excluded"), "--sessions", listed, "--again"
        )[0]
        == 1
    )

    code, first = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0
    fp = first["fingerprint"]
    assert (
        rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "unfinished",
            "--if-fingerprint",
            fp,
        )[0]
        == 0
    )

    # Without --again, already-judged session is refused.
    assert rl_json(capsys, "cleanup", "read", name, "--sessions", listed)[0] == 1

    # Interrupted --again (read, never recorded) leaves old outcome in force.
    code, second = rl_json(capsys, "cleanup", "read", name, "--sessions", listed, "--again")
    assert code == 0 and second["fingerprint"] == fp
    row = registry.find_session(_reg(), name)
    assert row["cleanup"]["outcome"] == "unfinished"

    # Re-judge as nothing, then re-read with --again and re-judge as harvested.
    assert (
        rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "nothing",
            "--if-fingerprint",
            fp,
        )[0]
        == 0
    )
    assert rl_json(capsys, "cleanup", "read", name, "--sessions", listed, "--again")[0] == 0
    assert (
        rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "harvested",
            "--if-fingerprint",
            fp,
            "--from-file",
            str(notes),
        )[0]
        == 0
    )

    # harvested stays final even with --again.
    assert rl_json(capsys, "cleanup", "read", name, "--sessions", listed, "--again")[0] == 1

    # If the session changes on disk, it becomes readable again normally.
    _append(path)
    old = world.NOW.timestamp() - 5 * 86400
    os.utime(path, (old, old))
    assert rl_json(capsys, "cleanup", "read", name, "--sessions", listed)[0] == 0


@pytest.mark.parametrize("again", [False, True])
def test_read_refuses_when_session_changes_while_read(again, tmp_path, capsys, monkeypatch):
    from ringleader import export

    path = add("codex", "racing")
    listed = allow(tmp_path, _ref("codex", "racing"))
    name = _name("codex", "racing")
    if again:
        code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
        assert code == 0
        assert (
            rl_json(
                capsys,
                "cleanup",
                "record",
                name,
                "--sessions",
                listed,
                "--outcome",
                "nothing",
                "--if-fingerprint",
                doc["fingerprint"],
            )[0]
            == 0
        )

    real_render = export.render_conversation_for_cleanup

    def mutate_during_read(thread, *, source=None):
        result = real_render(thread, source=source)
        _append(path)
        return result

    monkeypatch.setattr(export, "render_conversation_for_cleanup", mutate_during_read)
    extra = ("--again",) if again else ()
    code, err = rl_json(capsys, "cleanup", "read", name, "--sessions", listed, *extra)
    assert code == 1 and "changed while it was read" in err["message"]


def test_worthless_refused_without_prior_read(tmp_path, capsys):
    add("codex", "unread")
    listed = allow(tmp_path, _ref("codex", "unread"))
    name = _name("codex", "unread")
    doc = _worklist(capsys, listed)
    fp = doc["items"][0]["fingerprint"]

    code, err = rl_json(
        capsys, "cleanup", "record", name, "--sessions", listed,
        "--outcome", "worthless", "--if-fingerprint", fp,
    )  # fmt: skip
    assert code == 1
    assert "must be read" in err["message"]
    assert registry.find_session(_reg(), name).get("cleanup", {}).get("outcome") is None


def test_worthless_refused_when_truncated_and_keeps_existing_outcome(tmp_path, capsys):
    add("codex", "cut", turns=4)
    listed = allow(tmp_path, _ref("codex", "cut"))
    name = _name("codex", "cut")

    code, first = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and first["leftOutChars"] == 0
    assert (
        rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "unfinished",
            "--if-fingerprint",
            first["fingerprint"],
        )[0]
        == 0
    )

    code, truncated = rl_json(
        capsys, "cleanup", "read", name, "--sessions", listed, "--again", "--max-chars", "20"
    )
    assert code == 0 and truncated["leftOutChars"] > 0

    code, err = rl_json(
        capsys, "cleanup", "record", name, "--sessions", listed,
        "--outcome", "worthless", "--if-fingerprint", truncated["fingerprint"],
    )  # fmt: skip
    assert code == 1
    assert "left out" in err["message"]
    assert registry.find_session(_reg(), name)["cleanup"]["outcome"] == "unfinished"


def test_worthless_refused_at_12_messages(tmp_path, capsys):
    add("codex", "eleven", turns=11)
    add("codex", "twelve", turns=12)
    listed = allow(tmp_path, _ref("codex", "eleven"), _ref("codex", "twelve"))

    assert _record(capsys, listed, _name("codex", "eleven"), "worthless")[0] == 0
    code, err = _record(capsys, listed, _name("codex", "twelve"), "worthless")
    assert code == 1
    assert "12 messages" in err["message"]
    assert (
        registry.find_session(_reg(), _name("codex", "twelve")).get("cleanup", {}).get("outcome")
        is None
    )


def test_read_reports_companions_and_worthless_refuses_them(tmp_path, capsys):
    add("claude-code", "with_sub")
    listed = allow(tmp_path, _ref("claude-code", "with_sub"))
    name = _name("claude-code", "with_sub")

    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["companionFiles"] == 1

    code, out, _err = rl(capsys, "cleanup", "read", name, "--sessions", listed, "--again")
    assert code == 0 and "[1 companion file not shown]" in out

    code, err = rl_json(
        capsys, "cleanup", "record", name, "--sessions", listed,
        "--outcome", "worthless", "--if-fingerprint", doc["fingerprint"],
    )  # fmt: skip
    assert code == 1
    assert "companion" in err["message"]
    assert registry.find_session(_reg(), name).get("cleanup", {}).get("outcome") is None


def test_empty_companion_dir_allows_worthless(tmp_path, capsys):
    path = add("pi", "empty_runs")
    (path.with_suffix("") / "runs").mkdir(parents=True)
    world.age(path, 30)
    listed = allow(tmp_path, _ref("pi", "empty_runs"))
    name = _name("pi", "empty_runs")

    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["companionFiles"] == 0
    assert (
        rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "worthless",
            "--if-fingerprint",
            doc["fingerprint"],
        )[0]
        == 0
    )


def test_companion_appearing_between_record_and_apply_archives_instead_of_deleting(
    tmp_path, capsys
):
    world.set_config(cleanup_delete=True)
    path = add("pi", "late_sub")
    listed = allow(tmp_path, _ref("pi", "late_sub"))
    name = _name("pi", "late_sub")

    assert _record(capsys, listed, name, "worthless")[0] == 0

    run_file = path.with_suffix("") / "runs" / "sub.jsonl"
    run_file.parent.mkdir(parents=True, exist_ok=True)
    run_file.write_text('{"role": "assistant", "content": "hi"}\n')
    old = path.stat().st_mtime
    for target in (run_file, run_file.parent, path.with_suffix("")):
        os.utime(target, (old, old))

    assert _result(capsys, listed) == ("archived", None)
    assert _reg()["deleted"] == []
    assert len(_reg()["archived"]) == 1


def test_companion_appearing_during_apply_skips_instead_of_deleting(tmp_path, capsys, monkeypatch):
    world.set_config(cleanup_delete=True)
    path = add("pi", "racing_sub")
    listed = allow(tmp_path, _ref("pi", "racing_sub"))
    name = _name("pi", "racing_sub")
    assert _record(capsys, listed, name, "worthless")[0] == 0

    execute = decisions.execute

    def add_companion_first(op, ctx):
        run_file = path.with_suffix("") / "runs" / "sub.jsonl"
        run_file.parent.mkdir(parents=True, exist_ok=True)
        run_file.write_text('{"role": "assistant", "content": "hi"}\n')
        old = path.stat().st_mtime
        for target in (run_file, run_file.parent, path.with_suffix("")):
            os.utime(target, (old, old))
        return execute(op, ctx)

    monkeypatch.setattr(decisions, "execute", add_companion_first)

    assert _result(capsys, listed) == ("skipped", "changed")
    assert path.exists()
    assert _reg()["deleted"] == []
    monkeypatch.setattr(decisions, "execute", execute)
    assert _result(capsys, listed) == ("archived", None)
    assert _reg()["deleted"] == []


def test_write_after_worthless_record_voids_outcome(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path, listed = _judged(capsys, tmp_path, outcome="worthless")
    _append(path)
    world.age(path, 30)

    assert _result(capsys, listed) == ("waiting", "not_judged")
    assert path.exists()
    assert _reg()["deleted"] == []


def test_excluded_worthless_session_is_not_deleted(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path, listed = _judged(capsys, tmp_path, outcome="worthless")
    world.exclude(tmp_path, sessions=[_ref("codex", "s")])

    assert _result(capsys, listed) == ("skipped", "excluded")
    assert path.exists()
    assert _reg()["deleted"] == []


def test_unreadable_companion_folder_refuses_worthless_and_never_deletes(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    path = add("pi", "locked_runs")
    locked = path.with_suffix("") / "runs"
    locked.mkdir(parents=True)
    (locked / "sub.jsonl").write_text('{"role": "assistant", "content": "hi"}\n')
    old = path.stat().st_mtime
    for target in (locked / "sub.jsonl", locked, path.with_suffix("")):
        os.utime(target, (old, old))
    listed = allow(tmp_path, _ref("pi", "locked_runs"))
    name = _name("pi", "locked_runs")

    # Read succeeds with null companionFiles when companion folder is unreadable,
    # worthless is refused cleanly, and nothing can still be recorded.
    locked.chmod(0)
    try:
        code, unread_doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
        assert code == 0 and unread_doc["companionFiles"] is None
        code, out, _err = rl(capsys, "cleanup", "read", name, "--sessions", listed)
        assert code == 0 and "companion files could not be read" in out

        code, err = rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "worthless",
            "--if-fingerprint",
            unread_doc["fingerprint"],
        )
        assert code == 1 and "could not be read" in err["message"]
        assert registry.find_session(_reg(), name).get("cleanup", {}).get("outcome") is None

        # Even if worthless was recorded while readable, locking the folder prevents deletion.
        locked.chmod(0o700)
        (locked / "sub.jsonl").unlink()
        os.utime(locked, (old, old))
        os.utime(path.with_suffix(""), (old, old))
        assert (
            rl_json(
                capsys,
                "cleanup",
                "record",
                name,
                "--sessions",
                listed,
                "--outcome",
                "worthless",
                "--if-fingerprint",
                unread_doc["fingerprint"],
            )[0]
            == 0
        )
        locked.chmod(0)
        _apply(capsys, listed)
        assert _reg()["deleted"] == []
    finally:
        if locked.exists():
            locked.chmod(0o700)


def test_unreadable_companion_folder_allows_recording_nothing(tmp_path, capsys):
    path = add("pi", "locked_nothing")
    locked = path.with_suffix("") / "runs"
    locked.mkdir(parents=True)
    old = path.stat().st_mtime
    for target in (locked, path.with_suffix("")):
        os.utime(target, (old, old))
    listed = allow(tmp_path, _ref("pi", "locked_nothing"))
    name = _name("pi", "locked_nothing")
    locked.chmod(0)
    try:
        code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
        assert code == 0 and doc["companionFiles"] is None
        assert (
            rl_json(
                capsys,
                "cleanup",
                "record",
                name,
                "--sessions",
                listed,
                "--outcome",
                "nothing",
                "--if-fingerprint",
                doc["fingerprint"],
            )[0]
            == 0
        )
    finally:
        locked.chmod(0o700)


def test_read_reports_null_omitted_tool_items_when_unreadable(tmp_path, capsys, monkeypatch):
    add("codex", "tool_err")
    listed = allow(tmp_path, _ref("codex", "tool_err"))
    name = _name("codex", "tool_err")

    def broken_open(*_args, **_kwargs):
        raise OSError("unreadable")

    monkeypatch.setattr(cleanup, "open_text", broken_open)
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["omittedToolItems"] is None and doc["leftOutItems"] is None
    code, out, _err = rl(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and "tool calls and output could not be counted" in out


def test_droid_session_has_null_left_out_items_and_refuses_worthless(tmp_path, capsys):
    path = add("droid", "no_list")
    side = path.with_suffix(".settings.json")
    if side.exists():
        side.unlink()
    listed = allow(tmp_path, _ref("droid", "no_list"))
    name = _name("droid", "no_list")
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["leftOutItems"] is None
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "unshown items" in err["message"]


@pytest.mark.parametrize(
    "case",
    [
        "codex_compacted",
        "codex_agent_message",
        "codex_developer",
        "codex_web_search_call",
        "codex_local_shell_call",
        "claude_queued_command",
        "claude_system",
        "claude_summary",
        "claude_thinking",
        "claude_image",
        "pi_custom_message",
        "pi_compaction",
        "pi_branch_summary",
        "pi_bash_execution",
        "pi_other_role",
        "torn_json_line",
    ],
)
def test_unshown_row_and_block_cases(case, tmp_path, capsys):
    if case.startswith("codex_") or case == "torn_json_line":
        agent = "codex"
        sid = session_id(agent, case)
        path = (
            Path(os.environ["CODEX_SESSIONS_DIR"])
            / "2026"
            / "09"
            / "01"
            / f"rollout-2026-09-01T10-00-00-{sid}.jsonl"
        )
        base = [
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": sid,
                        "cwd": "/work/app",
                        "timestamp": "2026-09-01T10:00:00Z",
                        "source": "cli",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "text", "text": "hello"}],
                    },
                }
            ),
        ]
        extra = {
            "codex_compacted": json.dumps({"type": "compacted", "message": "secret summary"}),
            "codex_agent_message": json.dumps(
                {
                    "type": "event_msg",
                    "payload": {"type": "agent_message", "message": "subagent report"},
                }
            ),
            "codex_developer": json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "text", "text": "dev note"}],
                    },
                }
            ),
            "codex_web_search_call": json.dumps(
                {
                    "type": "response_item",
                    "payload": {"type": "web_search_call", "action": {"query": "x"}},
                }
            ),
            "codex_local_shell_call": json.dumps(
                {
                    "type": "response_item",
                    "payload": {"type": "local_shell_call", "action": {"command": ["ls"]}},
                }
            ),
            "torn_json_line": "{not valid json",
        }[case]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([*base, extra]) + "\n")
    elif case.startswith("claude_"):
        agent = "claude-code"
        sid = session_id(agent, case)
        path = Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"]) / "-work-app" / f"{sid}.jsonl"
        base = [
            json.dumps(
                {
                    "sessionId": sid,
                    "cwd": "/work/app",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "type": "user",
                    "uuid": "u1",
                    "message": {"role": "user", "content": "hello"},
                }
            ),
        ]
        extra = {
            "claude_queued_command": json.dumps(
                {
                    "type": "attachment",
                    "attachment": {"type": "queued_command", "prompt": "queued user input"},
                }
            ),
            "claude_system": json.dumps({"type": "system", "content": "system notice"}),
            "claude_summary": json.dumps({"type": "summary", "summary": "session summary"}),
            "claude_thinking": json.dumps(
                {
                    "sessionId": sid,
                    "cwd": "/work/app",
                    "timestamp": "2026-09-01T10:00:01Z",
                    "type": "assistant",
                    "uuid": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "thinking", "thinking": "hmm"}],
                    },
                }
            ),
            "claude_image": json.dumps(
                {
                    "sessionId": sid,
                    "cwd": "/work/app",
                    "timestamp": "2026-09-01T10:00:01Z",
                    "type": "user",
                    "uuid": "u2",
                    "message": {
                        "role": "user",
                        "content": [{"type": "image", "source": {"type": "base64", "data": "abc"}}],
                    },
                }
            ),
        }[case]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([*base, extra]) + "\n")
    else:
        agent = "pi"
        sid = session_id(agent, case)
        path = (
            Path(os.environ["PI_SESSIONS_DIR"])
            / "-work-app"
            / f"2026-09-01T10-00-00-000Z_{sid}.jsonl"
        )
        base = [
            json.dumps(
                {
                    "type": "session",
                    "id": sid,
                    "timestamp": "2026-09-01T10:00:00Z",
                    "cwd": "/work/app",
                }
            ),
            json.dumps(
                {
                    "type": "message",
                    "id": "m1",
                    "timestamp": "2026-09-01T10:00:01Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
                }
            ),
        ]
        extra = {
            "pi_custom_message": json.dumps({"type": "custom_message", "content": "custom"}),
            "pi_compaction": json.dumps({"type": "compaction", "summary": "compacted"}),
            "pi_branch_summary": json.dumps({"type": "branch_summary", "summary": "branch"}),
            "pi_bash_execution": json.dumps(
                {
                    "type": "message",
                    "id": "m2",
                    "timestamp": "2026-09-01T10:00:02Z",
                    "message": {"role": "bashExecution", "command": "ls", "output": "a"},
                }
            ),
            "pi_other_role": json.dumps(
                {
                    "type": "message",
                    "id": "m2",
                    "timestamp": "2026-09-01T10:00:02Z",
                    "message": {"role": "custom", "content": [{"type": "text", "text": "other"}]},
                }
            ),
        }[case]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([*base, extra]) + "\n")

    world.age(path, 30)
    listed = allow(tmp_path, (agent, sid))
    name = f"{agent}:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0

    if case in (
        "codex_compacted",
        "claude_queued_command",
        "claude_summary",
        "pi_custom_message",
        "pi_compaction",
        "pi_branch_summary",
    ):
        expected = {
            "codex_compacted": ("## EARLIER SUMMARY", "secret summary"),
            "claude_queued_command": ("## QUEUED", "queued user input"),
            "claude_summary": ("## SUMMARY", "session summary"),
            "pi_custom_message": ("## CUSTOM MESSAGE", "custom"),
            "pi_compaction": ("## EARLIER SUMMARY", "compacted"),
            "pi_branch_summary": ("## BRANCH SUMMARY", "branch"),
        }[case]
        assert doc["leftOutItems"] == 0
        assert expected[0] in doc["untrustedText"] and expected[1] in doc["untrustedText"]
        assert (
            rl_json(
                capsys,
                "cleanup",
                "record",
                name,
                "--sessions",
                listed,
                "--outcome",
                "worthless",
                "--if-fingerprint",
                doc["fingerprint"],
            )[0]
            == 0
        )
    elif case in ("codex_web_search_call", "codex_local_shell_call", "pi_bash_execution"):
        assert doc["leftOutItems"] == 0 and doc["omittedToolItems"] == 1
        code, out, _err = rl(capsys, "cleanup", "read", name, "--sessions", listed)
        assert code == 0 and "[1 tool call/output item not shown]" in out
        assert (
            rl_json(
                capsys,
                "cleanup",
                "record",
                name,
                "--sessions",
                listed,
                "--outcome",
                "worthless",
                "--if-fingerprint",
                doc["fingerprint"],
            )[0]
            == 0
        )
    elif case == "claude_thinking":
        assert doc["leftOutItems"] == 0 and doc["omittedThinkingItems"] == 1
        code, out, _err = rl(capsys, "cleanup", "read", name, "--sessions", listed)
        assert code == 0 and "[1 thinking/reasoning block not shown]" in out
        assert (
            rl_json(
                capsys,
                "cleanup",
                "record",
                name,
                "--sessions",
                listed,
                "--outcome",
                "worthless",
                "--if-fingerprint",
                doc["fingerprint"],
            )[0]
            == 0
        )
    else:
        assert doc["leftOutItems"] >= 1
        code, err = rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "worthless",
            "--if-fingerprint",
            doc["fingerprint"],
        )
        assert code == 1 and "unshown items" in err["message"]


def test_next_step_guards_for_worthless(tmp_path, capsys):
    path = add("codex", "guards")
    listed = allow(tmp_path, _ref("codex", "guards"))
    name = _name("codex", "guards")
    assert _record(capsys, listed, name, "worthless")[0] == 0
    row = registry.find_session(_reg(), name)
    policy = cleanup.Policy(delete=True, quiet=cleanup.load_policy().quiet, never_delete=())
    now_iso = world.NOW.isoformat()

    assert cleanup.next_step(row, policy, now_iso) == "delete"
    assert cleanup.next_step({**row, "messageCount": 12}, policy, now_iso) == "archive"
    no_read = {**row, "cleanup": {k: v for k, v in row["cleanup"].items() if k != "read"}}
    assert cleanup.next_step(no_read, policy, now_iso) == "archive"
    bad_fp = {
        **row,
        "cleanup": {**row["cleanup"], "read": {**row["cleanup"]["read"], "fingerprint": "wrong"}},
    }
    assert cleanup.next_step(bad_fp, policy, now_iso) == "archive"
    bad_chars = {
        **row,
        "cleanup": {**row["cleanup"], "read": {**row["cleanup"]["read"], "leftOutChars": 5}},
    }
    assert cleanup.next_step(bad_chars, policy, now_iso) == "archive"
    bad_items = {
        **row,
        "cleanup": {**row["cleanup"], "read": {**row["cleanup"]["read"], "leftOutItems": 1}},
    }
    assert cleanup.next_step(bad_items, policy, now_iso) == "archive"
    null_items = {
        **row,
        "cleanup": {**row["cleanup"], "read": {**row["cleanup"]["read"], "leftOutItems": None}},
    }
    assert cleanup.next_step(null_items, policy, now_iso) == "archive"
    assert path.exists()


def test_record_refuses_worthless_when_read_was_for_older_fingerprint(tmp_path, capsys):
    path = add("codex", "stale_read")
    listed = allow(tmp_path, _ref("codex", "stale_read"))
    name = _name("codex", "stale_read")
    code, first = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0

    _append(path)
    world.age(path, 30)
    work = _worklist(capsys, listed)
    new_fp = work["items"][0]["fingerprint"]
    assert new_fp != first["fingerprint"]

    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        new_fp,
    )
    assert code == 1 and "must be read" in err["message"]


def test_symlinked_companion_file_refuses_worthless_and_archives(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    external = tmp_path / "external.jsonl"
    external.write_text('{"role": "assistant", "content": "hi"}\n')
    path = add("pi", "linked_file")
    runs_dir = path.with_suffix("") / "runs"
    runs_dir.mkdir(parents=True)
    link = runs_dir / "sub.jsonl"
    link.symlink_to(external)
    old = path.stat().st_mtime
    for target in (runs_dir, path.with_suffix("")):
        os.utime(target, (old, old))
    os.utime(link, (old, old), follow_symlinks=False)
    listed = allow(tmp_path, _ref("pi", "linked_file"))
    name = _name("pi", "linked_file")

    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["companionFiles"] == 1
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "companion" in err["message"]

    link.unlink()
    os.utime(runs_dir, (old, old))
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0
    assert (
        rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "worthless",
            "--if-fingerprint",
            doc["fingerprint"],
        )[0]
        == 0
    )

    link.symlink_to(external)
    os.utime(runs_dir, (old, old))
    os.utime(link, (old, old), follow_symlinks=False)
    assert _result(capsys, listed) == ("archived", None)
    assert _reg()["deleted"] == []


def test_last_look_catches_companion_or_switch_off_in_hide_from_picker(
    tmp_path, capsys, monkeypatch
):
    world.set_config(cleanup_delete=True)
    path = add("pi", "last_look_sub")
    listed = allow(tmp_path, _ref("pi", "last_look_sub"))
    name = _name("pi", "last_look_sub")
    assert _record(capsys, listed, name, "worthless")[0] == 0

    shown = []
    real_hide = scanner.hide_from_picker

    def add_companion_in_hide(thread):
        run_file = path.with_suffix("") / "runs" / "sub.jsonl"
        run_file.parent.mkdir(parents=True, exist_ok=True)
        run_file.write_text('{"role": "assistant", "content": "hi"}\n')
        old = path.stat().st_mtime
        for target in (run_file, run_file.parent, path.with_suffix("")):
            os.utime(target, (old, old))
        return real_hide(thread)

    monkeypatch.setattr(scanner, "hide_from_picker", add_companion_in_hide)
    monkeypatch.setattr(scanner, "show_in_picker", lambda _thread, file: shown.append(file))

    assert _result(capsys, listed) == ("skipped", "changed")
    assert path.exists() and (path.with_suffix("") / "runs" / "sub.jsonl").exists()
    assert _reg()["deleted"] == []

    monkeypatch.setattr(scanner, "hide_from_picker", real_hide)
    assert _result(capsys, listed) == ("archived", None)
    assert _reg()["deleted"] == []

    # Switch turned off after guard, before last look.
    path2 = add("codex", "last_look_switch")
    listed2 = allow(tmp_path, _ref("codex", "last_look_switch"))
    name2 = _name("codex", "last_look_switch")
    assert _record(capsys, listed2, name2, "worthless")[0] == 0

    def flip_switch_in_hide(thread):
        world.set_config(cleanup_delete=False)
        return real_hide(thread)

    monkeypatch.setattr(scanner, "hide_from_picker", flip_switch_in_hide)
    assert _result(capsys, listed2) == ("would_delete", None)
    assert path2.exists() and _reg()["deleted"] == []


@pytest.mark.parametrize(
    ("row", "should_block"),
    [
        ({"type": "queue-operation", "operation": "enqueue", "content": "queued text"}, False),
        (
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "content": [{"type": "image", "source": {"data": "x"}}],
            },
            True,
        ),
        ({"type": "queue-operation", "operation": "enqueue", "prompt": "queued text"}, False),
        ({"type": "queue-operation", "operation": "dequeue"}, False),
        ({"type": "progress", "data": {"type": "bash_progress", "output": "cmd output"}}, True),
        (
            {
                "type": "progress",
                "data": {"message": {"content": [{"type": "image", "source": {"data": "x"}}]}},
            },
            True,
        ),
        ({"type": "progress", "data": {"type": "hook_progress", "unknownNote": "extra"}}, True),
        ({"type": "progress", "data": {"type": "hook_progress"}}, False),
        ({"type": "last-prompt", "lastPrompt": "unshown prompt"}, True),
        ({"type": "last-prompt", "lastPrompt": ["list prompt"]}, True),
        ({"type": "last-prompt"}, False),
        (
            {
                "type": "user",
                "isMeta": True,
                "message": {
                    "role": "user",
                    "content": [{"type": "image", "source": {"data": "x"}}],
                },
            },
            True,
        ),
        (
            {
                "type": "user",
                "isMeta": True,
                "message": {
                    "role": "user",
                    "content": [{"type": "document", "source": {"data": "x"}}],
                },
            },
            True,
        ),
        (
            {
                "type": "user",
                "isMeta": True,
                "message": {"role": "user", "content": "injected text"},
            },
            False,
        ),
        (
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": {"value": "bad"}}],
                },
            },
            True,
        ),
        (
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "content": "missing text"}],
                },
            },
            True,
        ),
    ],
)
def test_claude_conditional_empty_rows(row, should_block, tmp_path, capsys):
    sid = session_id("claude-code", "cond")
    path = Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"]) / "-work-app" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "sessionId": sid,
                        "cwd": "/work/app",
                        "timestamp": "2026-09-01T10:00:00Z",
                        "type": "user",
                        "uuid": "u1",
                        "message": {"role": "user", "content": "hello"},
                    }
                ),
                json.dumps(row),
            ]
        )
        + "\n"
    )
    world.age(path, 30)
    listed = allow(tmp_path, ("claude-code", sid))
    name = f"claude-code:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0
    if should_block:
        assert doc["leftOutItems"] == 1
        code, err = rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "worthless",
            "--if-fingerprint",
            doc["fingerprint"],
        )
        assert code == 1 and "unshown items" in err["message"]
    else:
        assert doc["leftOutItems"] == 0
        assert (
            rl_json(
                capsys,
                "cleanup",
                "record",
                name,
                "--sessions",
                listed,
                "--outcome",
                "worthless",
                "--if-fingerprint",
                doc["fingerprint"],
            )[0]
            == 0
        )


def test_symlinked_companion_folder_refuses_worthless_and_archives(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    target_dir = tmp_path / "external_runs"
    target_dir.mkdir()
    (target_dir / "run.jsonl").write_text('{"role": "assistant", "content": "hi"}\n')
    path = add("pi", "linked_runs")
    comp_dir = path.with_suffix("")
    comp_dir.mkdir(parents=True)
    link = comp_dir / "runs"
    link.symlink_to(target_dir)
    old = path.stat().st_mtime
    os.utime(comp_dir, (old, old))
    os.utime(link, (old, old), follow_symlinks=False)
    listed = allow(tmp_path, _ref("pi", "linked_runs"))
    name = _name("pi", "linked_runs")

    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["companionFiles"] == 1
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "companion" in err["message"]

    # If the symlink appears after record, apply archives instead of deleting.
    link.unlink()
    os.utime(comp_dir, (old, old))
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0
    assert (
        rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "worthless",
            "--if-fingerprint",
            doc["fingerprint"],
        )[0]
        == 0
    )
    link.symlink_to(target_dir)
    os.utime(comp_dir, (old, old))
    os.utime(link, (old, old), follow_symlinks=False)

    assert _result(capsys, listed) == ("archived", None)
    assert _reg()["deleted"] == []


@pytest.mark.parametrize("bad_count", [None, "2", True])
def test_unknown_message_count_refuses_worthless_and_never_deletes(
    bad_count, tmp_path, capsys, monkeypatch
):
    world.set_config(cleanup_delete=True)
    path = add("codex", "unknown_count")
    listed = allow(tmp_path, _ref("codex", "unknown_count"))
    name = _name("codex", "unknown_count")
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0

    def corrupt_count(reg):
        row = registry.find_session(reg, name)
        if bad_count is None:
            row.pop("messageCount", None)
        else:
            row["messageCount"] = bad_count

    registry.mutate_registry(paths.default_registry(), corrupt_count)
    if bad_count is None:
        monkeypatch.setattr(cleanup, "_due", lambda *_a: None)
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "unknown message count" in err["message"]

    # Even if worthless was recorded earlier, an unknown messageCount at apply archives instead.
    def set_worthless_with_bad_count(reg):
        row = registry.find_session(reg, name)
        row["messageCount"] = 2
        row["cleanup"] = {
            "outcome": "worthless",
            "fingerprint": doc["fingerprint"],
            "recordedAt": world.NOW.isoformat(),
            "attempts": 0,
            "read": {
                "fingerprint": doc["fingerprint"],
                "leftOutChars": 0,
                "leftOutItems": 0,
                "readAt": world.NOW.isoformat(),
            },
        }
        corrupt_count(reg)

    registry.mutate_registry(paths.default_registry(), set_worthless_with_bad_count)
    assert (
        cleanup.next_step(
            registry.find_session(_reg(), name), cleanup.load_policy(), world.NOW.isoformat()
        )
        == "archive"
    )
    assert path.exists()


def test_read_reports_omitted_tool_items_for_claude_codex_and_pi(tmp_path, capsys):
    # Codex with function_call + function_call_output
    codex_sid = session_id("codex", "tools")
    codex_path = (
        Path(os.environ["CODEX_SESSIONS_DIR"])
        / "2026"
        / "09"
        / "01"
        / f"rollout-2026-09-01T10-00-00-{codex_sid}.jsonl"
    )
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": codex_sid,
                            "cwd": "/work/app",
                            "timestamp": "2026-09-01T10:00:00Z",
                            "source": "cli",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "text", "text": "run ls"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "function_call", "name": "shell", "arguments": "{}"},
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "function_call_output", "call_id": "1", "output": "ok"},
                    }
                ),
            ]
        )
        + "\n"
    )
    world.age(codex_path, 30)

    # Claude with tool_use + tool_result
    claude_sid = session_id("claude-code", "tools")
    claude_path = (
        Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"]) / "-work-app" / f"{claude_sid}.jsonl"
    )
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    claude_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "sessionId": claude_sid,
                        "cwd": "/work/app",
                        "timestamp": "2026-09-01T10:00:00Z",
                        "type": "assistant",
                        "uuid": "a1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "t1",
                                    "name": "Bash",
                                    "input": {"command": "ls"},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "sessionId": claude_sid,
                        "cwd": "/work/app",
                        "timestamp": "2026-09-01T10:00:01Z",
                        "type": "user",
                        "uuid": "u1",
                        "message": {
                            "role": "user",
                            "content": [
                                {"type": "tool_result", "tool_use_id": "t1", "content": "file.py"}
                            ],
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    world.age(claude_path, 30)

    # Pi with toolCall + toolResult
    pi_sid = session_id("pi", "tools")
    pi_path = (
        Path(os.environ["PI_SESSIONS_DIR"])
        / "-work-app"
        / f"2026-09-01T10-00-00-000Z_{pi_sid}.jsonl"
    )
    pi_path.parent.mkdir(parents=True, exist_ok=True)
    pi_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session",
                        "id": pi_sid,
                        "timestamp": "2026-09-01T10:00:00Z",
                        "cwd": "/work/app",
                    }
                ),
                json.dumps(
                    {
                        "type": "message",
                        "id": "m1",
                        "timestamp": "2026-09-01T10:00:01Z",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {}}
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "message",
                        "id": "m2",
                        "timestamp": "2026-09-01T10:00:02Z",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": "c1",
                            "content": [{"type": "text", "text": "out"}],
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    world.age(pi_path, 30)

    listed = allow(tmp_path, ("codex", codex_sid), ("claude-code", claude_sid), ("pi", pi_sid))
    for qual in (f"codex:{codex_sid}", f"claude-code:{claude_sid}", f"pi:{pi_sid}"):
        code, doc = rl_json(capsys, "cleanup", "read", qual, "--sessions", listed)
        assert code == 0 and doc["omittedToolItems"] == 2
        code, out, _err = rl(capsys, "cleanup", "read", qual, "--sessions", listed)
        assert code == 0 and "[2 tool call/output items not shown]" in out


def test_pi_error_message_and_non_string_text_block_block_worthless(tmp_path, capsys):
    for name_suffix, extra in [
        (
            "pi_err",
            {
                "type": "message",
                "id": "z",
                "message": {"role": "assistant", "content": [], "errorMessage": "boom"},
            },
        ),
        (
            "pi_bad_text",
            {
                "type": "message",
                "id": "z",
                "message": {"role": "user", "content": [{"type": "text", "text": ["not str"]}]},
            },
        ),
    ]:
        sid = session_id("pi", name_suffix)
        path = (
            Path(os.environ["PI_SESSIONS_DIR"])
            / "-work-app"
            / f"2026-09-01T10-00-00-000Z_{sid}.jsonl"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "id": sid,
                            "timestamp": "2026-09-01T10:00:00Z",
                            "cwd": "/work/app",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m1",
                            "timestamp": "2026-09-01T10:00:01Z",
                            "message": {
                                "role": "user",
                                "content": [{"type": "text", "text": "hello"}],
                            },
                        }
                    ),
                    json.dumps(extra),
                ]
            )
            + "\n"
        )
        world.age(path, 30)
        listed = allow(tmp_path, ("pi", sid))
        name = f"pi:{sid}"
        code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
        assert code == 0 and doc["leftOutItems"] == 1
        code, err = rl_json(
            capsys,
            "cleanup",
            "record",
            name,
            "--sessions",
            listed,
            "--outcome",
            "worthless",
            "--if-fingerprint",
            doc["fingerprint"],
        )
        assert code == 1 and "unshown items" in err["message"]


def test_codex_injected_with_image_blocks_worthless(tmp_path, capsys):
    sid = session_id("codex", "inj_img")
    path = (
        Path(os.environ["CODEX_SESSIONS_DIR"])
        / "2026"
        / "09"
        / "01"
        / f"rollout-2026-09-01T10-00-00-{sid}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": sid,
                            "cwd": "/work/app",
                            "timestamp": "2026-09-01T10:00:00Z",
                            "source": "cli",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": "<environment_context>a</environment_context>",
                                },
                                {"type": "input_image", "image_url": "https://example.com/a.png"},
                            ],
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    world.age(path, 30)
    listed = allow(tmp_path, ("codex", sid))
    name = f"codex:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["leftOutItems"] == 1
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "unshown items" in err["message"]


def _write_claude(sid: str, rows: list[dict]) -> Path:
    path = Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"]) / "-work-app" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    world.age(path, 30)
    return path


def _write_codex(sid: str, rows: list[dict]) -> Path:
    path = (
        Path(os.environ["CODEX_SESSIONS_DIR"])
        / "2026"
        / "09"
        / "01"
        / f"rollout-2026-09-01T10-00-00-{sid}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    world.age(path, 30)
    return path


def _write_pi(sid: str, rows: list[dict]) -> Path:
    path = (
        Path(os.environ["PI_SESSIONS_DIR"]) / "-work-app" / f"2026-09-01T10-00-00-000Z_{sid}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    world.age(path, 30)
    return path


def test_read_shows_and_marks_all_new_row_kinds_and_preserves_export_default(tmp_path, capsys):
    claude_sid = session_id("claude-code", "all_kinds")
    claude_path = _write_claude(
        claude_sid,
        [
            {
                "sessionId": claude_sid,
                "cwd": "/work/app",
                "timestamp": "2026-09-01T10:00:00Z",
                "type": "user",
                "uuid": "u1",
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "attachment",
                "uuid": "att1",
                "parentUuid": "u1",
                "sessionId": claude_sid,
                "timestamp": "2026-09-01T10:00:01Z",
                "attachment": {
                    "type": "queued_command",
                    "commandMode": "prompt",
                    "origin": {"kind": "human"},
                    "prompt": "follow up from human",
                },
            },
            {
                "type": "attachment",
                "uuid": "att2",
                "parentUuid": "att1",
                "sessionId": claude_sid,
                "timestamp": "2026-09-01T10:00:02Z",
                "attachment": {
                    "type": "queued_command",
                    "commandMode": "task-notification",
                    "prompt": "background job finished",
                },
            },
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "sessionId": claude_sid,
                "timestamp": "2026-09-01T10:00:03Z",
                "content": "enqueued correction",
            },
            {
                "type": "queue-operation",
                "operation": "dequeue",
                "sessionId": claude_sid,
                "timestamp": "2026-09-01T10:00:04Z",
            },
            {"type": "summary", "summary": "earlier claude work", "leafUuid": "u1"},
        ],
    )

    codex_sid = session_id("codex", "all_kinds")
    codex_path = _write_codex(
        codex_sid,
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": codex_sid,
                    "cwd": "/work/app",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "source": "cli",
                },
            },
            {
                "type": "compacted",
                "payload": {"message": "compacted codex summary", "replacement_history": []},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "agent_message",
                    "author": "/root/helper",
                    "recipient": "/root",
                    "content": [{"type": "output_text", "text": "subagent findings"}],
                },
            },
        ],
    )

    pi_sid = session_id("pi", "all_kinds")
    pi_path = _write_pi(
        pi_sid,
        [
            {"type": "session", "id": pi_sid, "timestamp": "2026-09-01T10:00:00Z", "cwd": "/work"},
            {
                "type": "compaction",
                "id": "c1",
                "parentId": "0",
                "timestamp": "2026-09-01T10:00:01Z",
                "summary": "pi compacted summary",
                "tokensBefore": 100,
                "firstKeptEntryId": "m1",
            },
            {
                "type": "branch_summary",
                "id": "b1",
                "parentId": "c1",
                "timestamp": "2026-09-01T10:00:02Z",
                "fromId": "other",
                "summary": "pi branch work",
            },
            {
                "type": "custom_message",
                "id": "cm1",
                "parentId": "b1",
                "timestamp": "2026-09-01T10:00:03Z",
                "customType": "note",
                "content": "pi custom note",
                "display": False,
            },
        ],
    )

    listed = allow(tmp_path, ("claude-code", claude_sid), ("codex", codex_sid), ("pi", pi_sid))

    code, c_doc = rl_json(
        capsys, "cleanup", "read", f"claude-code:{claude_sid}", "--sessions", listed
    )
    assert code == 0 and c_doc["leftOutItems"] == 0
    assert "## QUEUED (human)\n\nfollow up from human" in c_doc["untrustedText"]
    assert "## QUEUED (task-notification)\n\nbackground job finished" in c_doc["untrustedText"]
    assert "## QUEUED (enqueue)\n\nenqueued correction" in c_doc["untrustedText"]
    assert "## SUMMARY\n\nearlier claude work" in c_doc["untrustedText"]

    code, x_doc = rl_json(capsys, "cleanup", "read", f"codex:{codex_sid}", "--sessions", listed)
    assert code == 0 and x_doc["leftOutItems"] == 0
    assert "## EARLIER SUMMARY\n\ncompacted codex summary" in x_doc["untrustedText"]
    assert "## SUBAGENT helper\n\nsubagent findings" in x_doc["untrustedText"]

    code, p_doc = rl_json(capsys, "cleanup", "read", f"pi:{pi_sid}", "--sessions", listed)
    assert code == 0 and p_doc["leftOutItems"] == 0
    assert "## EARLIER SUMMARY\n\npi compacted summary" in p_doc["untrustedText"]
    assert "## BRANCH SUMMARY\n\npi branch work" in p_doc["untrustedText"]
    assert "## CUSTOM MESSAGE (note)\n\npi custom note" in p_doc["untrustedText"]

    # Default export.render_conversation stays unchanged for the newly added kinds.
    assert cleanup.export.render_conversation(claude_path) == "## USER\n\nstart\n"
    assert cleanup.export.render_conversation(codex_path) == ""
    assert cleanup.export.render_conversation(pi_path) == ""


@pytest.mark.parametrize(
    ("agent", "row"),
    [
        (
            "claude-code",
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "prompt": "queued",
                    "inlinedImagePaths": ["/tmp/a.png"],
                },
            },
        ),
        (
            "claude-code",
            {
                "type": "attachment",
                "attachment": {"type": "queued_command", "prompt": "queued"},
                "unknownExtra": 1,
            },
        ),
        (
            "claude-code",
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "content": "queued",
                "unknownExtra": 1,
            },
        ),
        (
            "claude-code",
            {"type": "summary", "summary": "sum", "unknownExtra": 1},
        ),
        (
            "codex",
            {
                "type": "compacted",
                "payload": {
                    "message": "sum",
                    "replacement_history": [{"type": "message", "role": "user", "content": []}],
                },
            },
        ),
        (
            "codex",
            {"type": "compacted", "payload": {"message": "sum", "unknownExtra": 1}},
        ),
        (
            "codex",
            {
                "type": "response_item",
                "payload": {
                    "type": "agent_message",
                    "author": "worker",
                    "content": [{"type": "input_image", "image_url": "https://example.com/a.png"}],
                },
            },
        ),
        (
            "codex",
            {
                "type": "response_item",
                "payload": {
                    "type": "agent_message",
                    "author": "worker",
                    "content": [{"type": "output_text", "text": "ok"}],
                    "unknownExtra": 1,
                },
            },
        ),
        (
            "pi",
            {"type": "compaction", "summary": "sum", "unknownExtra": 1},
        ),
        (
            "pi",
            {"type": "branch_summary", "summary": "sum", "unknownExtra": 1},
        ),
        (
            "pi",
            {
                "type": "custom_message",
                "content": [{"type": "image", "source": {"data": "x"}}],
            },
        ),
        (
            "pi",
            {"type": "custom_message", "content": "note", "unknownExtra": 1},
        ),
        (
            "claude-code",
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "prompt": "queued",
                    "origin": {"kind": "human", "body": "hidden"},
                },
            },
        ),
        (
            "claude-code",
            {
                "type": "attachment",
                "origin": {"kind": "human", "body": "hidden"},
                "attachment": {"type": "queued_command", "prompt": "queued"},
            },
        ),
        (
            "claude-code",
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "origin": {"kind": "human", "body": "hidden"},
                "content": "queued",
            },
        ),
        (
            "claude-code",
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "content": [{"type": "text", "text": "queued", "body": "hidden"}],
            },
        ),
        (
            "pi",
            {
                "type": "custom_message",
                "content": [{"type": "text", "text": "note", "body": "hidden"}],
            },
        ),
        (
            "codex",
            {
                "type": "response_item",
                "payload": {
                    "type": "agent_message",
                    "author": "worker",
                    "content": [{"type": "output_text", "text": "ok", "body": "hidden"}],
                },
            },
        ),
        (
            "pi",
            {
                "type": "custom_message",
                "content": [{"type": "text", "text": "note", "textSignature": 123}],
            },
        ),
    ],
)
def test_new_row_kinds_with_image_or_unknown_key_still_block_worthless(
    agent, row, tmp_path, capsys
):
    sid = session_id(agent, "blocked")
    if agent == "claude-code":
        _write_claude(
            sid,
            [
                {
                    "sessionId": sid,
                    "cwd": "/work/app",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "type": "user",
                    "uuid": "u1",
                    "message": {"role": "user", "content": "hello"},
                },
                row,
            ],
        )
    elif agent == "codex":
        _write_codex(
            sid,
            [
                {
                    "type": "session_meta",
                    "payload": {
                        "id": sid,
                        "cwd": "/work/app",
                        "timestamp": "2026-09-01T10:00:00Z",
                        "source": "cli",
                    },
                },
                row,
            ],
        )
    else:
        _write_pi(
            sid,
            [
                {"type": "session", "id": sid, "timestamp": "2026-09-01T10:00:00Z", "cwd": "/work"},
                row,
            ],
        )

    listed = allow(tmp_path, (agent, sid))
    name = f"{agent}:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["leftOutItems"] >= 1
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "unshown items" in err["message"]


def test_injected_queued_messages_stay_left_out_and_new_text_counts_towards_max_chars(
    tmp_path, capsys
):
    sid = session_id("claude-code", "queued_inj")
    _write_claude(
        sid,
        [
            {
                "sessionId": sid,
                "cwd": "/work/app",
                "timestamp": "2026-09-01T10:00:00Z",
                "type": "user",
                "uuid": "u1",
                "message": {"role": "user", "content": "HEAD_START " + "a" * 80},
            },
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "isMeta": True,
                    "prompt": "SECRET_INJECTED_QUEUED_CMD",
                },
            },
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "isMeta": True,
                "content": "SECRET_INJECTED_QUEUE_OP",
            },
            {
                "type": "summary",
                "summary": "MIDDLE " + "b" * 160 + " TAIL_END",
            },
        ],
    )
    listed = allow(tmp_path, ("claude-code", sid))
    name = f"claude-code:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed, "--max-chars", "120")
    assert code == 0
    assert doc["leftOutItems"] == 0
    assert doc["leftOutInjectedChars"] > 0
    assert doc["leftOutChars"] > 0
    assert "SECRET_INJECTED_QUEUED_CMD" not in doc["untrustedText"]
    assert "SECRET_INJECTED_QUEUE_OP" not in doc["untrustedText"]
    assert "HEAD_START" in doc["untrustedText"]
    assert "TAIL_END" in doc["untrustedText"]
    assert "characters left out]" in doc["untrustedText"]


def test_pi_custom_message_text_signature_and_list_type_or_text_blocks(tmp_path, capsys):
    ok_sid = session_id("pi", "text_sig")
    _write_pi(
        ok_sid,
        [
            {"type": "session", "id": ok_sid, "timestamp": "2026-09-01T10:00:00Z", "cwd": "/work"},
            {
                "type": "custom_message",
                "content": [{"type": "text", "text": "signed note", "textSignature": "sig-1"}],
            },
        ],
    )
    bad_type_sid = session_id("claude-code", "list_type")
    _write_claude(
        bad_type_sid,
        [
            {
                "sessionId": bad_type_sid,
                "cwd": "/work/app",
                "timestamp": "2026-09-01T10:00:00Z",
                "type": "user",
                "uuid": "u1",
                "message": {"role": "user", "content": [{"type": ["text"], "text": "x"}]},
            }
        ],
    )
    listed = allow(tmp_path, ("pi", ok_sid), ("claude-code", bad_type_sid))
    code, ok_doc = rl_json(capsys, "cleanup", "read", f"pi:{ok_sid}", "--sessions", listed)
    assert code == 0 and ok_doc["leftOutItems"] == 0
    assert "signed note" in ok_doc["untrustedText"]

    code, bad_doc = rl_json(
        capsys, "cleanup", "read", f"claude-code:{bad_type_sid}", "--sessions", listed
    )
    assert code == 0 and bad_doc["leftOutItems"] == 1


def test_queued_command_with_unallowed_delivery_keys_shows_prompt_and_blocks(tmp_path, capsys):
    sid = session_id("claude-code", "qc_delivery")
    _write_claude(
        sid,
        [
            {
                "sessionId": sid,
                "cwd": "/work/app",
                "timestamp": "2026-09-01T10:00:00Z",
                "type": "user",
                "uuid": "u1",
                "message": {"role": "user", "content": "hello"},
            },
            {
                "type": "attachment",
                "delivery_id": "d1",
                "source_uuid": "u1",
                "rowSource": "queue",
                "rendered": [{"content": "rendered"}],
                "attachment": {"type": "queued_command", "prompt": "visible queued prompt"},
            },
        ],
    )
    listed = allow(tmp_path, ("claude-code", sid))
    name = f"claude-code:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["leftOutItems"] == 1
    assert "visible queued prompt" in doc["untrustedText"]
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "unshown items" in err["message"]


@pytest.mark.parametrize(
    ("agent", "row"),
    [
        (
            "claude-code",
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "content": [{"type": ["text"], "text": "x"}],
            },
        ),
        (
            "pi",
            {"type": "custom_message", "content": [{"type": ["text"], "text": "x"}]},
        ),
        (
            "codex",
            {
                "type": "response_item",
                "payload": {
                    "type": "agent_message",
                    "author": "worker",
                    "content": [{"type": ["output_text"], "text": "x"}],
                },
            },
        ),
        ("codex", {"type": "response_item", "payload": {"type": ["message"]}}),
        ("codex", {"type": "event_msg", "payload": {"type": ["token_count"]}}),
        ("claude-code", {"type": ["user"]}),
        ("codex", {"type": ["session_meta"]}),
        ("pi", {"type": ["session"]}),
    ],
)
def test_list_type_fields_count_as_left_out_without_crashing(agent, row, tmp_path, capsys):
    sid = session_id(agent, "list_type_all")
    if agent == "claude-code":
        _write_claude(
            sid,
            [
                {
                    "sessionId": sid,
                    "cwd": "/work/app",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "type": "user",
                    "uuid": "u1",
                    "message": {"role": "user", "content": "hello"},
                },
                row,
            ],
        )
    elif agent == "codex":
        _write_codex(
            sid,
            [
                {
                    "type": "session_meta",
                    "payload": {
                        "id": sid,
                        "cwd": "/work/app",
                        "timestamp": "2026-09-01T10:00:00Z",
                        "source": "cli",
                    },
                },
                row,
            ],
        )
    else:
        _write_pi(
            sid,
            [
                {"type": "session", "id": sid, "timestamp": "2026-09-01T10:00:00Z", "cwd": "/work"},
                row,
            ],
        )

    listed = allow(tmp_path, (agent, sid))
    name = f"{agent}:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0 and doc["leftOutItems"] == 1
    code, err = rl_json(
        capsys,
        "cleanup",
        "record",
        name,
        "--sessions",
        listed,
        "--outcome",
        "worthless",
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code == 1 and "unshown items" in err["message"]


def test_cleanup_read_codex_counts_non_object_payloads_as_left_out(tmp_path, capsys):
    sid = session_id("codex", "non-object-payloads")
    _write_codex(
        sid,
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": sid,
                    "cwd": "/work/app",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "source": "cli",
                },
            },
            {"type": "response_item", "payload": ["unexpected"]},
            {"type": "response_item", "payload": "unexpected"},
            {"type": "response_item", "payload": 123},
            {"type": "response_item", "payload": None},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "keep going"}],
                },
            },
        ],
    )
    listed = allow(tmp_path, ("codex", sid))
    name = f"codex:{sid}"
    code, doc = rl_json(capsys, "cleanup", "read", name, "--sessions", listed)
    assert code == 0
    assert doc["leftOutItems"] == 4
    assert "keep going" in doc["untrustedText"]


def _archive_via_cleanup(capsys, tmp_path, agent, name="arch", *, outcome="nothing"):
    """Archive a session through the normal `rl cleanup` flow."""
    listed = allow(tmp_path, _ref(agent, name))
    who = _name(agent, name)
    notes = tmp_path / f"notes-{agent}-{name}.md"
    if outcome == "harvested":
        notes.write_text("# Archived harvest notes\n")
    code, rec_doc = _record(
        capsys, listed, who, outcome, str(notes) if outcome == "harvested" else None
    )
    assert code == 0, rec_doc
    report = _apply(capsys, listed)
    assert report[who]["result"] == "archived", report
    row = next(r for r in _reg()["archived"] if registry.qualified_id(r) == who)
    return listed, who, row


@pytest.mark.parametrize("agent", ("claude-code", "codex", "pi"))
def test_cleanup_read_reads_archived_session_and_marks_it_without_writing(agent, tmp_path, capsys):
    add(agent, "arch", turns=6)
    listed, who, row = _archive_via_cleanup(capsys, tmp_path, agent, outcome="harvested")
    archive_path = Path(row["archivePath"])
    assert archive_path.exists()

    reg_path = paths.default_registry()
    before_tree = world.snapshot(tmp_path)
    before_reg_bytes = reg_path.read_bytes()
    before_mtime_ns = archive_path.stat().st_mtime_ns

    code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code == 0, doc
    assert doc["kind"] == "cleanup_session"
    assert doc["id"] == who
    assert doc["archived"] is True
    assert canary(agent, "arch") in doc["untrustedText"]
    assert doc["fingerprint"]

    code_txt, out_txt, err_txt = rl(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code_txt == 0, err_txt
    header, _, body = out_txt.partition("\n\n")
    assert doc["fingerprint"] in header
    assert "[archived]" in header
    assert canary(agent, "arch") in body

    assert world.snapshot(tmp_path) == before_tree
    assert reg_path.read_bytes() == before_reg_bytes
    assert archive_path.stat().st_mtime_ns == before_mtime_ns


def test_cleanup_read_live_session_reports_archived_false(tmp_path, capsys):
    add("codex", "live")
    listed = allow(tmp_path, _ref("codex", "live"))
    who = _name("codex", "live")

    code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code == 0, doc
    assert doc["archived"] is False

    code_txt, out_txt, err_txt = rl(capsys, "cleanup", "read", who, "--sessions", listed, "--again")
    assert code_txt == 0, err_txt
    header = out_txt.partition("\n\n")[0]
    assert "[archived]" not in header


@pytest.mark.parametrize("outcome", ("nothing", "worthless", "unfinished"))
def test_cleanup_record_still_refuses_archived_session(outcome, tmp_path, capsys):
    add("codex", "arch")
    listed, who, _row = _archive_via_cleanup(capsys, tmp_path, "codex")

    code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code == 0 and doc["archived"] is True

    reg_before = paths.default_registry().read_bytes()
    code_rec, err = rl_json(
        capsys,
        "cleanup",
        "record",
        who,
        "--sessions",
        listed,
        "--outcome",
        outcome,
        "--if-fingerprint",
        doc["fingerprint"],
    )
    assert code_rec == 1
    assert "already_archived" in err["message"]
    assert paths.default_registry().read_bytes() == reg_before


def test_cleanup_apply_still_skips_archived_session_even_with_delete_on(tmp_path, capsys):
    world.set_config(cleanup_delete=True)
    add("codex", "arch")
    listed, who, row = _archive_via_cleanup(capsys, tmp_path, "codex")
    archive_path = Path(row["archivePath"])

    code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code == 0 and doc["archived"] is True

    before = world.snapshot(tmp_path)
    report = _apply(capsys, listed)
    assert report[who]["result"] == "skipped"
    assert report[who]["reason"] == "already_archived"
    assert archive_path.exists()
    assert world.snapshot(tmp_path) == before


def test_cleanup_read_archived_requires_session_on_list(tmp_path, capsys):
    add("codex", "arch")
    add("codex", "other")
    _listed, who, row = _archive_via_cleanup(capsys, tmp_path, "codex", name="arch")
    other_list = allow(tmp_path, _ref("codex", "other"))

    with world.opened_files() as opened:
        code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", other_list)

    assert code == 1
    assert "not one session on the list" in doc["message"]
    assert row["archivePath"] not in opened


def test_cleanup_read_archived_respects_home_limit(tmp_path, capsys):
    add("codex", "arch")
    _listed, who, row = _archive_via_cleanup(capsys, tmp_path, "codex")
    other_home_list = tmp_path / "other-home.json"
    other_home_list.write_text(
        json.dumps(
            {
                "version": 1,
                "kind": "cleanup_sessions",
                "sessions": [
                    {
                        "agent": "codex",
                        "id": session_id("codex", "arch"),
                        "home": str(tmp_path / "different-home"),
                    }
                ],
            }
        )
    )

    with world.opened_files() as opened:
        code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", str(other_home_list))

    assert code == 1
    assert "other_home" in doc["message"]
    assert row["archivePath"] not in opened


@pytest.mark.parametrize(
    "mode", ("id", "archive_file", "archive_dir", "original_file", "original_dir")
)
@pytest.mark.parametrize("agent", ("claude-code", "codex", "pi"))
def test_cleanup_read_archived_refuses_excluded_before_opening(agent, mode, tmp_path, capsys):
    original = add(agent, "arch")
    listed, who, row = _archive_via_cleanup(capsys, tmp_path, agent)
    archived = Path(row["archivePath"])

    if mode == "id":
        world.exclude(tmp_path, sessions=[_ref(agent, "arch")])
    elif mode == "archive_file":
        world.exclude(tmp_path, folders=[archived])
    elif mode == "archive_dir":
        world.exclude(tmp_path, folders=[archived.parent])
    elif mode == "original_file":
        world.exclude(tmp_path, folders=[original])
    else:
        world.exclude(tmp_path, folders=[original.parent])

    with world.opened_files() as opened:
        code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)

    assert code == 1
    assert "excluded" in doc["message"]
    assert str(archived) not in opened


def test_cleanup_read_archived_preserves_unshown_counts_and_truncation(tmp_path, capsys):
    sid = session_id("claude-code", "counts")
    _write_claude(
        sid,
        [
            {
                "sessionId": sid,
                "cwd": "/work/app",
                "timestamp": "2026-09-01T10:00:00Z",
                "type": "user",
                "uuid": "u0",
                "isMeta": True,
                "message": {"role": "user", "content": "Injected skill " + ("x" * 200)},
            },
            {
                "sessionId": sid,
                "cwd": "/work/app",
                "timestamp": "2026-09-01T10:00:01Z",
                "type": "user",
                "uuid": "u1",
                "message": {"role": "user", "content": "Real user prompt " + ("a" * 150)},
            },
            {
                "sessionId": sid,
                "cwd": "/work/app",
                "timestamp": "2026-09-01T10:00:02Z",
                "type": "assistant",
                "uuid": "a1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "deep thought"},
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
                        {"type": "image", "source": {}},
                        {"type": "text", "text": "Real assistant reply " + ("b" * 150)},
                    ],
                },
            },
        ],
    )
    transcript = (
        Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"])
        / world.slugify("/work/app")
        / f"{sid}.jsonl"
    )
    side = transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text('{"type": "user", "message": {"role": "user", "content": "sub"}}\n')
    world.age(transcript, 30)

    listed = allow(tmp_path, ("claude-code", sid))
    who = f"claude-code:{sid}"
    code_live, live_doc = rl_json(
        capsys, "cleanup", "read", who, "--sessions", listed, "--max-chars", "120"
    )
    assert code_live == 0, live_doc
    assert live_doc["archived"] is False

    code_rec, rec_doc = rl_json(
        capsys,
        "cleanup",
        "record",
        who,
        "--sessions",
        listed,
        "--outcome",
        "nothing",
        "--if-fingerprint",
        live_doc["fingerprint"],
    )
    assert code_rec == 0, rec_doc
    assert _apply(capsys, listed)[who]["result"] == "archived"

    code_arch, arch_doc = rl_json(
        capsys, "cleanup", "read", who, "--sessions", listed, "--max-chars", "120"
    )
    assert code_arch == 0, arch_doc
    assert arch_doc["archived"] is True
    for key in (
        "leftOutChars",
        "leftOutInjectedChars",
        "leftOutItems",
        "companionFiles",
        "omittedToolItems",
        "omittedThinkingItems",
        "untrustedText",
    ):
        assert arch_doc[key] == live_doc[key], key
    assert arch_doc["leftOutChars"] > 0
    assert arch_doc["leftOutInjectedChars"] > 0
    assert arch_doc["leftOutItems"] == 1
    assert arch_doc["companionFiles"] == 1
    assert arch_doc["omittedToolItems"] == 1
    assert arch_doc["omittedThinkingItems"] == 1


@pytest.mark.parametrize("agent", ("claude-code", "codex", "pi"))
def test_cleanup_read_archived_compressed_and_companions(agent, tmp_path, capsys):
    sid = session_id(agent, "zst")
    if agent == "claude-code":
        transcript = add("claude-code", "zst", turns=4)
    elif agent == "pi":
        transcript = add("pi", "zst", turns=4)
        pi_sub = transcript.with_suffix("") / "run-1.json"
        pi_sub.parent.mkdir(parents=True, exist_ok=True)
        pi_sub.write_text('{"ok": true}\n')
        world.age(transcript, 30)
    else:
        _write_codex(
            sid,
            [
                {
                    "type": "session_meta",
                    "payload": {
                        "id": sid,
                        "cwd": "/work/app",
                        "timestamp": "2026-09-01T10:00:00Z",
                        "source": "cli",
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": f"{canary('codex', 'zst')} hello"}
                        ],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "agent_message",
                        "author": "helper",
                        "content": [{"type": "output_text", "text": "subagent report text"}],
                    },
                },
            ],
        )

    listed, who, row = _archive_via_cleanup(capsys, tmp_path, agent, name="zst")
    archived = Path(row["archivePath"])
    compressed = archived.with_name(archived.name + ".zst")
    compressed.write_bytes(zstandard.ZstdCompressor().compress(archived.read_bytes()))
    archived.unlink()

    before = world.snapshot(tmp_path)
    code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code == 0, doc
    assert doc["archived"] is True
    assert canary(agent, "zst") in doc["untrustedText"]
    if agent in ("claude-code", "pi"):
        assert doc["companionFiles"] == 1
    else:
        assert doc["companionFiles"] == 0
        assert "## SUBAGENT helper\n\nsubagent report text" in doc["untrustedText"]
    assert world.snapshot(tmp_path) == before


@pytest.mark.parametrize("damage", ("missing", "corrupt_zst", "corrupt_jsonl", "compacted"))
def test_cleanup_read_archived_missing_or_damaged_gives_plain_message(damage, tmp_path, capsys):
    add("codex", "bad")
    listed, who, row = _archive_via_cleanup(capsys, tmp_path, "codex", name="bad")
    archived = Path(row["archivePath"])

    if damage == "missing":
        archived.unlink()
        expected = "missing"
    elif damage == "corrupt_zst":
        archived.with_name(archived.name + ".zst").write_bytes(b"not a valid zstd frame")
        archived.unlink()
        expected = "could not be read"
    elif damage == "corrupt_jsonl":
        archived.write_bytes(b"not valid json at all\n\xff\xfe\n")
        expected = "damaged"
    else:
        archived.unlink()

        def mark_compacted(reg):
            rec = next(r for r in reg["archived"] if registry.qualified_id(r) == who)
            rec["compactedAt"] = "2026-09-10T00:00:00+00:00"
            rec["originalsRemovedAt"] = "2026-09-18T00:00:00+00:00"

        registry.mutate_registry(paths.default_registry(), mark_compacted)
        expected = "compacted"

    before = world.snapshot(tmp_path)
    code_json, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code_json == 1
    assert doc["kind"] == "error"
    assert expected in doc["message"]

    code_txt, out_txt, err_txt = rl(capsys, "cleanup", "read", who, "--sessions", listed)
    assert code_txt == 1
    assert out_txt == ""
    assert expected in err_txt
    assert world.snapshot(tmp_path) == before


@pytest.mark.parametrize("agent", ("claude-code", "codex", "pi"))
def test_cleanup_read_refuses_when_archived_and_live_both_exist(agent, tmp_path, capsys):
    add(agent, "both")
    listed, who, row = _archive_via_cleanup(capsys, tmp_path, agent, name="both")
    archived = Path(row["archivePath"])
    live = add(agent, "both", turns=4)

    before = world.snapshot(tmp_path)
    with world.opened_files() as opened:
        code_json, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
        code_txt, out_txt, err_txt = rl(capsys, "cleanup", "read", who, "--sessions", listed)

    assert code_json == 1
    assert doc["kind"] == "error"
    assert "both an archived record and a live session file" in doc["message"]
    assert code_txt == 1
    assert out_txt == ""
    assert "both an archived record and a live session file" in err_txt
    assert str(archived) not in opened
    assert str(live) not in opened
    assert world.snapshot(tmp_path) == before


def test_cleanup_read_archived_and_live_respects_exclusion_on_live_path(tmp_path, capsys):
    add("codex", "both-excl")
    listed, who, row = _archive_via_cleanup(capsys, tmp_path, "codex", name="both-excl")
    archived = Path(row["archivePath"])
    live = add("codex", "both-excl", turns=4)
    # Put the live file in a different date folder so excluding it does not match originalPath.
    moved_live = live.parent.parent / "02" / live.name
    moved_live.parent.mkdir(parents=True, exist_ok=True)
    live.rename(moved_live)
    world.exclude(tmp_path, folders=[moved_live.parent])

    with world.opened_files() as opened:
        code, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)

    assert code == 1
    assert "excluded" in doc["message"]
    assert str(archived) not in opened
    assert str(moved_live) not in opened


def test_cleanup_read_refuses_multiple_archive_records_for_same_id(tmp_path, capsys):
    add("codex", "dup")
    listed, who, row = _archive_via_cleanup(capsys, tmp_path, "codex", name="dup")
    archived = Path(row["archivePath"])

    def duplicate(reg):
        reg["archived"].append(dict(row))

    registry.mutate_registry(paths.default_registry(), duplicate)

    before = world.snapshot(tmp_path)
    with world.opened_files() as opened:
        code_json, doc = rl_json(capsys, "cleanup", "read", who, "--sessions", listed)
        code_txt, out_txt, err_txt = rl(capsys, "cleanup", "read", who, "--sessions", listed)

    assert code_json == 1
    assert doc["kind"] == "error"
    assert "multiple archive records" in doc["message"]
    assert code_txt == 1
    assert out_txt == ""
    assert "multiple archive records" in err_txt
    assert str(archived) not in opened
    assert world.snapshot(tmp_path) == before
