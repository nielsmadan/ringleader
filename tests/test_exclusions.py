import io
import json
import os
import shutil
from pathlib import Path

import pytest
from ringleader import exclusions, export, paths, registry, scanner, slimetrail
from ringleader.commands import resume
from ringleader.picker.app import Choice
from ringleader.portability import snapshot

import cleanup_world as world
import devin_helpers
import test_sources_opencode
from cleanup_world import AGENTS, add, canary, rl, rl_json, session_id

BAD = [
    "",
    "[]",
    "{",
    '{"version": 1, "sessions": []}',
    '{"version": 1, "sessions": [], "paths": [], "more": 1}',
    '{"version": 2, "sessions": [], "paths": []}',
    '{"version": true, "sessions": [], "paths": []}',
    '{"version": 1, "sessions": ["nope:a"], "paths": []}',
    '{"version": 1, "sessions": ["claude-code:a"], "paths": []}',
    '{"version": 1, "sessions": ["codex:"], "paths": []}',
    '{"version": 1, "sessions": [{"agent": "codex", "id": "a"}], "paths": []}',
    '{"version": 1, "sessions": [], "paths": ["relative"]}',
    '{"version": 1, "sessions": [], "paths": ["/"]}',
    '{"version": 1, "sessions": [], "paths": ["/a/../b"]}',
    '{"version": 1, "sessions": [], "paths": ["~/a"]}',
]
# every command that reads or changes sessions, over the whole store and then on one
BULK = [
    ("session", "refresh"),
    ("session", "enrich"),
    ("session", "name"),
    ("session", "search", "canary"),
    ("overview",),
    ("triage",),
    ("prune",),
    ("prune", "--delete"),
    ("roundup", "--yes"),
    ("retention",),
    ("retention", "--apply", "--yes"),
    ("inbox", "--json"),
    ("inbox", "--json", "--scan"),
    ("usage", "local", "--all", "--json"),
    ("usage", "windows", "--json"),
    ("usage", "export"),
    ("data", "tokens", "--all"),
    ("analyze", "--all", "--label", "none", "--json"),
    ("analyze", "issues", "--json"),
    ("data", "exclusions", "--json"),
    ("doctor",),
    ("mem", "refresh"),
    ("workspace", "retarget", "{cwd}", "{new}", "--yes"),
    ("workspace", "move", "{cwd}", "{new}/moved", "--yes"),
]
ON_ONE = [
    ("data", "export", "{id}"),
    ("session", "harvest", "{id}", "--from-file", "{notes}"),
    ("session", "archive", "{id}"),
    ("session", "delete", "{id}"),
    ("session", "complete", "{id}"),
    ("session", "finish", "{id}", "--force"),
    ("session", "keep", "{id}"),
    ("session", "snooze", "{id}"),
    ("session", "set", "--session", "{id}", "--status", "finished", "--what", "x", "--name", "y"),
    ("session", "mark", "harvested", "{id}"),
    ("session", "mark", "reviewed", "{id}"),
    ("session", "relocate", "{id}", "{new}"),
    ("session", "resume", "{id}"),
    ("session", "fork", "{id}"),
    ("session", "convert", "{id}", "--to", "droid"),
    ("session", "handoff", "{id}", "--to", "droid"),
    ("resume", "{id}"),
    ("usage", "session", "{id}", "--json"),
    ("analyze", "session", "{id}", "--label", "none", "--json"),
]
# which of them reach an ordinary session here, so the list above is known to bite
REACHES = {
    "session refresh",
    "session enrich",
    "session name",
    "overview",
    "triage",
    "prune --delete",
    "roundup --yes",
    "inbox --json --scan",
    "usage local --all --json",
    "usage export",
    "data tokens --all",
    "analyze --all --label none --json",
    "workspace retarget",
    "workspace move",
    "data export",
    "session archive",
    "session delete",
    "session complete",
    "session relocate",
    "session fork",
    "session convert",
    "session handoff",
    "analyze session",
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Per agent, a session to exclude and one that stays."""
    monkeypatch.setenv("PI_SESSIONS_DIR", str(tmp_path / "_pi" / "sessions"))
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(tmp_path / "_claude" / "projects"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "hidden-project").mkdir()
    cwd = str(tmp_path / "hidden-project")
    files = {(a, "open"): add(a, "open") for a in AGENTS}
    return files | {(a, "hidden"): add(a, "hidden", cwd=cwd) for a in AGENTS}


def _hidden_files(files):
    return {
        str(p): p.read_bytes()
        for (_a, kind), transcript in files.items()
        if kind == "hidden"
        for p in world.owned_files(transcript)
        if p.exists()
    }


def _stubbed(monkeypatch, tmp_path):
    def refuse(*_args, **_options):
        raise RuntimeError("an agent would start here")

    monkeypatch.setattr("ringleader.models.proc.run_model_process", refuse)
    for name in ("execv", "execve", "execvp", "execvpe"):
        monkeypatch.setattr(os, name, refuse)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name in ("claude", "codex", "cursor-agent", "droid", "pi"):
        (stubs / name).write_text("#!/bin/sh\necho 1.0.0\n")
        (stubs / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}:/usr/bin:/bin")
    world.set_config(ai="claude")
    world.set_presence()


def _state(folders):
    files = (p for folder in folders for p in folder.rglob("*") if p.is_file())
    return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in files if p.suffix != ".lock"}


def _restore(pristine, folders):
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(pristine / folder.name, folder, symlinks=True)


def _reaching(capsys, monkeypatch, tmp_path, store, *, first_agent_only=False):
    """The commands that open or change a hidden session, each run on the same state."""
    _stubbed(monkeypatch, tmp_path)
    notes, new = tmp_path / "notes.md", tmp_path / "new"
    notes.write_text("# Notes\n")
    new.mkdir()
    hidden = _hidden_files(store)
    live = [d for d in sorted(tmp_path.iterdir()) if d.is_dir() and d.name != "bin"]
    for folder in live:
        shutil.copytree(folder, tmp_path / "pristine" / folder.name, symlinks=True)
    start = _state(live)
    reached, refused = {}, set()
    for argv in [*BULK, *ON_ONE]:
        for agent in AGENTS if argv in ON_ONE else AGENTS[:1]:
            monkeypatch.chdir(tmp_path)
            if _state(live) != start:
                _restore(tmp_path / "pristine", live)
            who = f"{agent}:{session_id(agent, 'hidden')}"
            places = {"id": who, "notes": notes, "new": new, "cwd": tmp_path / "hidden-project"}
            monkeypatch.setattr("sys.stdin", io.StringIO("y\n" * 20))
            with world.opened_files() as opened:
                try:
                    result = rl(capsys, *(part.format(**places) for part in argv))
                except (SystemExit, RuntimeError) as stop:
                    result = stop
            if isinstance(result, SystemExit) and result.code == 2:
                refused.add(argv)
            touched = {
                path
                for path, content in hidden.items()
                if any(path in name for name in opened)
                or not os.path.exists(path)
                or Path(path).read_bytes() != content
            }
            if touched:
                name = " ".join(part for part in argv if "{" not in part)
                reached.setdefault(name, set()).update(touched)
                if first_agent_only:
                    break
    assert refused == set()
    return reached


def _known(capsys):
    """The registry holds every session, and each hidden one has a name waiting to be applied."""
    rl(capsys, "session", "refresh")
    for agent in AGENTS:
        who = f"{agent}:{session_id(agent, 'hidden')}"
        named = ("--status", "unfinished", "--what", "x", "--name", f"named-{agent}")
        assert rl(capsys, "session", "set", "--session", who, *named)[0] == 0


def test_the_command_list_reaches_sessions_that_are_not_excluded(
    store, tmp_path, capsys, monkeypatch
):
    _known(capsys)

    reached = _reaching(capsys, monkeypatch, tmp_path, store, first_agent_only=True)

    assert {
        wanted for wanted in REACHES if not any(name.startswith(wanted) for name in reached)
    } == set()


@pytest.mark.parametrize("by", ["id", "path"])
def test_no_command_opens_or_changes_an_excluded_session(by, store, tmp_path, capsys, monkeypatch):
    _known(capsys)
    if by == "id":
        world.exclude(tmp_path, sessions=[(a, session_id(a, "hidden")) for a in AGENTS])
    else:
        chat = f"chats/*/{session_id('cursor', 'hidden')}"
        chats = Path(os.environ["CURSOR_CONFIG_DIR"]).glob(chat)
        folders = [store[a, "hidden"].parent for a in AGENTS if a != "codex"]
        world.exclude(tmp_path, folders=[*folders, *chats, store["codex", "hidden"]])
    before = paths.default_registry().read_bytes()
    hidden = {(a, session_id(a, "hidden")) for a in AGENTS}

    reached = _reaching(capsys, monkeypatch, tmp_path, store)

    assert reached == {}
    rows = {registry.identity(r): r for r in json.loads(before)["threads"]}
    rl(capsys, "session", "refresh")
    after = registry.load_registry(paths.default_registry())["threads"]
    kept = {registry.identity(r): r for r in after if registry.identity(r) in hidden}
    assert kept == {key: rows[key] for key in hidden}


@pytest.mark.parametrize("agent", AGENTS)
def test_a_scan_opens_the_others_and_not_the_excluded_one(agent, store, tmp_path, capsys):
    world.exclude(tmp_path, sessions=[(agent, session_id(agent, "hidden"))])

    with world.opened_files() as opened:
        rl(capsys, "session", "refresh")

    assert any(str(store[agent, "open"]) in name for name in opened)
    hidden = map(str, world.owned_files(store[agent, "hidden"]))
    assert [path for path in hidden if any(path in name for name in opened)] == []
    rows = {r["sessionId"] for r in registry.load_registry(paths.default_registry())["threads"]}
    assert session_id(agent, "open") in rows
    assert session_id(agent, "hidden") not in rows


@pytest.mark.parametrize("text", BAD)
def test_a_malformed_list_stops_every_command_that_reads_sessions(text, store, tmp_path, capsys):
    world.exclude(tmp_path).write_text(text)

    for argv in (("session", "refresh"), ("overview",), ("analyze",), ("usage", "local")):
        with world.opened_files() as opened:
            code, _out, err = rl(capsys, *argv)
        assert code == 1
        assert "nothing was read or changed" in err
        assert not {str(p) for p in store.values()} & set(opened)


def test_a_configured_file_that_is_missing_stops_every_command(tmp_path, capsys):
    world.exclude(tmp_path).unlink()

    code, _out, err = rl(capsys, "overview")

    assert code == 1
    assert "nothing was read or changed" in err


def test_no_configured_list_excludes_nothing():
    assert not exclusions.current()


def test_setting_the_list_validates_it_and_none_turns_it_off(tmp_path, capsys):
    target = tmp_path / "exclude.json"
    target.write_text("{")
    assert rl(capsys, "config", "set", "session.exclude_file", str(target))[0] == 2
    target.write_text('{"version": 1, "sessions": ["claude:abc"], "paths": []}')
    assert rl(capsys, "config", "set", "session.exclude_file", str(target))[0] == 0
    assert exclusions.current().sessions == (("claude-code", "abc"),)

    assert rl(capsys, "config", "set", "session.exclude_file", "none")[0] == 0

    assert not exclusions.current()


@pytest.mark.parametrize(
    ("path", "covered"),
    [
        ("/s/p/ABC-1.jsonl", True),
        ("/s/p/abc-1/subagents/agent-x.jsonl", True),
        ("/archive/rollout-2026-09-01T10-00-00-abc-1.jsonl.zst", True),
        ("/s/p/2026_abc-1.jsonl", True),
        ("/s/p/abc-2.jsonl", False),
        ("/private/x/one.jsonl", True),
        ("/private/x-other/one.jsonl", False),
        ("/f/named.jsonl", True),
        ("/f/named/side.jsonl", True),
        ("/f/named.jsonl.zst", True),
        ("/f/named-2.jsonl", False),
    ],
)
def test_which_paths_a_list_covers(path, covered):
    excluded = exclusions.Exclusions(
        (("claude-code", "abc-1"),), (Path("/private/x"), Path("/f/named.jsonl"))
    )

    assert excluded.covers(path) is covered


def test_a_path_is_covered_through_a_link(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)

    assert exclusions.Exclusions((), (real,)).covers(tmp_path / "link" / "a.jsonl")
    assert exclusions.Exclusions((), (tmp_path / "link",)).covers(real / "a.jsonl")


def test_a_scan_keeps_the_excluded_row_and_does_not_tombstone_it(store, tmp_path, capsys):
    rl(capsys, "session", "refresh")
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])

    rl(capsys, "session", "refresh")

    reg = registry.load_registry(paths.default_registry())
    assert session_id("codex", "hidden") in {r["sessionId"] for r in reg["threads"]}
    assert reg["deleted"] == []


def test_lower_level_readers_refuse_an_excluded_file(store, tmp_path):
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])
    path = store["codex", "hidden"]
    row = {"source": "codex", "sessionId": session_id("codex", "hidden"), "file": str(path)}
    with world.opened_files() as opened:
        for read in (
            lambda: export.render_conversation(row),
            lambda: export.render_conversation(path),
            lambda: export.render_tail(row, 100),
            lambda: scanner.filesystem_path(row, "archive"),
            lambda: snapshot.snapshot_files((("a", path),), max_bytes=1000),
        ):
            with pytest.raises(exclusions.SessionExcluded):
                read()

    assert str(path) not in opened


def test_devin_rows_of_an_excluded_session_are_not_read(tmp_path, capsys):
    db = devin_helpers.create(Path(os.environ["XDG_DATA_HOME"]) / "devin" / "cli" / "sessions.db")
    for name in ("calm-otter", "shy-lynx"):
        devin_helpers.add_session(db, name, title=f"canary-{name}")
    world.exclude(tmp_path, sessions=[("devin", "shy-lynx")])

    rl(capsys, "session", "refresh")

    text = paths.default_registry().read_text()
    assert "calm-otter" in text
    assert "shy-lynx" not in text


def test_opencode_rows_of_an_excluded_session_are_not_read(tmp_path, capsys):
    db = test_sources_opencode._create_db(
        Path(os.environ["XDG_DATA_HOME"]) / "opencode" / "opencode.db"
    )
    for name in ("open", "hidden"):
        test_sources_opencode._session(db, f"ses_{name}", title=f"canary-{name}")
    world.exclude(tmp_path, sessions=[("opencode", "ses_hidden")])

    rl(capsys, "session", "refresh")
    code, _out, err = rl(capsys, "data", "export", "opencode:ses_hidden")

    text = paths.default_registry().read_text()
    assert "canary-open" in text
    assert "ses_hidden" not in text
    assert code != 0
    assert "canary-hidden" not in err


def test_content_search_and_daily_usage_refuse_and_name_the_way_out(store, tmp_path, capsys):
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])

    for argv in (
        ("session", "search", "--content", "canary"),
        ("usage", "daily", "--source", "codex", "exclusive", str(tmp_path)),
    ):
        code, _out, err = rl(capsys, *argv)
        assert code != 0
        assert "cannot leave the excluded ones out" in err
        assert "rl config set session.exclude_file none" in err
    with pytest.raises(slimetrail.SlimetrailUnavailable, match="exclusion list has entries"):
        slimetrail.start_index(["codex"])


def _index_text():
    found = b""
    for path in paths.analysis_dir().glob("index-v*.sqlite*"):
        found += path.read_bytes()
    return found


def test_forget_removes_stored_text_without_opening_the_session(store, tmp_path, capsys):
    rl(capsys, "session", "refresh")
    rl(capsys, "analyze", "--json")
    hidden = canary("claude-code", "hidden")
    assert hidden in paths.default_registry().read_text()
    assert hidden.encode() in _index_text()
    world.exclude(tmp_path, sessions=[(a, session_id(a, "hidden")) for a in AGENTS])
    before = paths.default_registry().read_text()

    _code, preview = rl_json(capsys, "data", "exclusions")
    assert len(preview["registryText"]) == len(AGENTS)
    assert preview["indexTranscripts"] > 0
    assert paths.default_registry().read_text() == before

    with world.opened_files() as opened:
        assert rl_json(capsys, "data", "exclusions", "--forget")[0] == 0
        rl(capsys, "session", "refresh")
        rl(capsys, "analyze", "--json")

    for agent in AGENTS:
        assert canary(agent, "hidden") not in paths.default_registry().read_text()
        assert canary(agent, "open") in paths.default_registry().read_text()
        assert str(store[agent, "hidden"]) not in opened
    assert hidden.encode() not in _index_text()
    _code, after = rl_json(capsys, "data", "exclusions")
    assert (after["registryText"], after["indexTranscripts"]) == ([], 0)


def test_an_archived_session_that_is_excluded_is_never_purged(tmp_path, capsys):
    add("codex", "s")
    rl(capsys, "session", "refresh")
    assert rl(capsys, "session", "archive", f"codex:{session_id('codex', 's')}")[0] == 0
    [row] = registry.load_registry(paths.default_registry())["archived"]
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "s"))])
    reg = registry.load_registry(paths.default_registry())
    reg["archived"][0]["archivedAt"] = "2020-01-01T00:00:00+00:00"
    registry.commit_registry(paths.default_registry(), reg)
    world.set_config(archive_delete_after="1d")

    rl(capsys, "retention", "--apply", "--yes", "--limit", "0")

    assert os.path.exists(row["archivePath"])


def _resume(argv, choice=None):
    started = []
    try:
        code = resume.cmd_resume(
            list(argv),
            runner=lambda launched, _cwd: started.append(launched) or 0,
            picker=lambda *_args: choice,
            which=lambda name: f"/bin/{name}",
            presence=frozenset,
        )
    except exclusions.SessionExcluded:
        code = 1
    return code, [part for launched in started for part in launched]


@pytest.fixture
def two_here(tmp_path, monkeypatch):
    """Two sessions in the current folder, the newer one to be excluded."""
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(tmp_path / "_claude" / "projects"))
    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)
    add("claude-code", "older", days=9, cwd=str(here))
    add("claude-code", "newer", days=8, cwd=str(here))
    return session_id("claude-code", "older"), session_id("claude-code", "newer")


@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize(
    "query", ["{id}", "{prefix}", "claude-code:{id}", "{id} --fork", "{id} --to codex --markdown"]
)
def test_an_excluded_session_named_to_resume_is_not_started(
    query, excluded, two_here, tmp_path, capsys
):
    _older, newer = two_here
    rl(capsys, "session", "refresh")
    if excluded:
        world.exclude(tmp_path, sessions=[("claude-code", newer)])

    code, started = _resume(query.format(id=newer, prefix=newer[:12]).split())

    assert (code == 0, bool(started)) == (not excluded, not excluded)


def test_resume_last_takes_the_newest_session_that_is_not_excluded(two_here, tmp_path, capsys):
    older, newer = two_here
    rl(capsys, "session", "refresh")
    assert newer in _resume(["--last"])[1]
    world.exclude(tmp_path, sessions=[("claude-code", newer)])

    assert older in _resume(["--last"])[1]


def test_an_excluded_session_chosen_in_a_picker_is_not_started(two_here, tmp_path, capsys):
    _older, newer = two_here
    rl(capsys, "session", "refresh")
    rows = registry.load_registry(paths.default_registry())["threads"]
    [thread] = [row for row in rows if row["sessionId"] == newer]
    choice = Choice(thread=thread, target="claude-code")
    assert _resume([], choice)[1]
    world.exclude(tmp_path, sessions=[("claude-code", newer)])

    assert _resume([], choice) == (1, [])


@pytest.mark.parametrize("excluded", [False, True])
def test_a_folder_also_covers_the_sessions_archived_out_of_it(excluded, tmp_path, capsys):
    originals = {agent: add(agent, "s", cwd="/work/hidden") for agent in AGENTS}
    rl(capsys, "session", "refresh")
    for agent in AGENTS:
        assert rl(capsys, "session", "archive", f"{agent}:{session_id(agent, 's')}")[0] == 0
    if excluded:
        world.exclude(tmp_path, folders=[path.parent for path in originals.values()])

    with world.opened_files() as opened:
        for argv in (
            ("analyze", "--all", "--archived", "--label", "none"),
            ("analyze", "--all", "--label", "none"),
            ("usage", "local", "--all", "--archived"),
        ):
            rl(capsys, *argv)

    read = [name for name in opened if str(paths.archive_root()) in name and ".jsonl" in name]
    assert bool(read) != excluded


def test_a_registry_that_cannot_be_read_stops_a_list_with_folders(store, tmp_path, capsys):
    rl(capsys, "session", "refresh")
    world.exclude(tmp_path, folders=["/work/hidden"])
    paths.default_registry().write_text("{ bad")

    code, doc = rl_json(capsys, "usage", "local", "--all")

    assert code == 1
    assert "which archived sessions are excluded" in doc["message"]


def test_a_malformed_config_gives_json_callers_an_error_document(capsys):
    world.set_config()
    paths.config_path().write_text("{ bad")

    for argv in (("inbox",), ("cleanup", "list", "--sessions", "x"), ("usage",)):
        code, doc = rl_json(capsys, *argv)
        assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
        assert "not valid JSON" in doc["message"]
