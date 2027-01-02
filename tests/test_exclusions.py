import io
import json
import os
import shutil
from pathlib import Path

import pytest
from ringleader import commands, exclusions, export, paths, registry, scanner, slimetrail
from ringleader.commands import resume
from ringleader.models.base import ModelError
from ringleader.picker.app import Choice
from ringleader.portability import snapshot

import cleanup_world as world
import devin_helpers
import test_exclusions_by_command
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
    '{"version": 1, "sessions": ["codex:a.jsonl"], "paths": []}',
    '{"version": 1, "sessions": ["codex:a/b"], "paths": []}',
    '{"version": 1, "sessions": ["devin:a/b/c"], "paths": []}',
    '{"version": 1, "sessions": ["codex:a"], "paths": [], "sessions": []}',
    '{"version": 1, "sessions": [{"agent": "codex", "id": "a"}], "paths": []}',
    '{"version": 1, "sessions": [], "paths": ["relative"]}',
    '{"version": 1, "sessions": [], "paths": ["/"]}',
    '{"version": 1, "sessions": [], "paths": ["/a/../b"]}',
    '{"version": 1, "sessions": [], "paths": ["~/a"]}',
]
OUTCOME = ("--outcome", "nothing", "--if-fingerprint", "x")
# every command that can reach a session, over the whole store and then on one
BULK = [
    ("session", "refresh"),
    ("session", "enrich"),
    ("session", "name"),
    ("session", "search", "canary"),
    ("session", "search", "canary", "--json"),
    ("session", "search", "canary", "--archived", "--json"),
    ("overview",),
    ("overview", "--json"),
    ("overview", "--sessions", "--all"),
    ("overview", "--sessions", "--all", "--json"),
    ("overview", "--archived"),
    ("overview", "--kept"),
    ("overview", "{cwd}"),
    ("triage",),
    ("triage", "--json"),
    ("prune",),
    ("prune", "--delete"),
    ("roundup", "--yes"),
    ("retention",),
    ("retention", "--apply", "--yes"),
    ("inbox", "--json", "--scan"),
    ("usage", "local", "--all", "--json"),
    ("usage", "windows", "--json"),
    ("usage", "export"),
    ("data", "tokens", "--all"),
    ("analyze", "--all", "--label", "none", "--json"),
    ("analyze", "issues", "--json"),
    ("data", "exclusions", "--json"),
    ("doctor",),
    ("resume", "--last"),
    ("harvests",),
    ("harvests", "--json"),
    ("usage", "--json"),
    ("usage", "local", "--all", "--archived", "--json"),
    ("usage", "local", "session", "", "--json"),
    ("usage", "local", "windows", "--json"),
    ("usage", "local", "export"),
    ("usage", "daily", "--source", "codex", "exclusive", "{cwd}"),
    ("analyze", "--all", "--no-refresh", "--label", "all", "--json"),
    ("analyze", "--all", "--archived", "--label", "all", "--json"),
    ("session", "sweep", "--grace", "0"),
    ("cleanup", "list", "--sessions", "{allowed}"),
    ("cleanup", "apply", "--sessions", "{allowed}"),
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
    ("session", "sweep", "--session", "{id}"),
    ("session", "lineage", "{id}"),
    ("session", "unarchive", "{filed}"),
    ("cleanup", "read", "{id}", "--sessions", "{allowed}"),
    ("cleanup", "read", "{filed}", "--sessions", "{allowed}"),
    ("cleanup", "record", "{id}", "--sessions", "{allowed}", *OUTCOME),
    ("resume", "{id}", "--fork"),
    ("resume", "{filed}"),
    ("session", "fork", "{id}"),
    ("session", "convert", "{id}", "--to", "droid"),
    ("session", "handoff", "{id}", "--to", "droid"),
    ("resume", "{id}"),
    ("usage", "session", "{id}", "--json"),
    ("analyze", "session", "{id}", "--label", "none", "--json"),
]
# commands with a test of their own, which names what they could reach
ELSEWHERE = {
    "handoff triage": "test_a_project_with_only_excluded_sessions_is_not_handed_over",
    "session unkeep": "test_a_mark_on_an_excluded_session_stays",
    "session wake": "test_a_mark_on_an_excluded_session_stays",
    "mem overview": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem refresh": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "harvests": "test_a_harvest_of_an_excluded_session_is_not_published",
    "harvests assign": "test_the_harvest_of_an_excluded_codex_memory_is_not_published",
    "harvests begin": "test_a_harvest_of_an_excluded_session_is_not_published",
    "harvests prepare": "test_a_harvest_of_an_excluded_session_is_not_published",
    "harvests snapshot": "test_a_harvest_of_an_excluded_session_is_not_published",
    "harvests worktree begin": "test_a_harvest_of_an_excluded_session_is_not_published",
    "harvests worktree commit": "test_a_harvest_of_an_excluded_session_is_not_published",
    "data migrate": "test_a_legacy_archive_with_an_excluded_session_is_not_moved",
    "data transaction resume": "test_an_interrupted_conversion_of_an_excluded_session_stays_put",
    "session fork-checkpoint": "test_a_checkpoint_of_an_excluded_session_is_not_opened",
    "session fork-checkpoint-discard": "test_a_private_copy_of_an_excluded_session_can_be_discarded",
    "session locate": "test_session_locate_hides_an_excluded_session_without_paths",
    "mem complete": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem delete": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem detail": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem harvest": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem search": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem triage": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem mark harvested": "test_the_codex_memory_of_an_excluded_session_is_left_alone",
    "mem restore": "test_a_removed_memory_of_an_excluded_session_is_not_put_back",
    "mem recovery": "test_the_recovery_list_does_not_name_the_memory_of_an_excluded_session",
    "mem recover": "test_a_removed_memory_of_an_excluded_session_is_not_put_back",
}
_SETTINGS = "reads and writes ringleader's own settings"
_SETUP = "writes hooks, skills or a status line into an agent's settings"
_PROVIDER = "talks to the provider about an account or its limits"
_HARVESTS = "keeps the record of a publication that is already committed, or drops one"
_MARK = "writes a review mark into ringleader's registry"
UNTOUCHED = {
    "usage capture": "keeps the allowance figures an agent sends to its status line",
    "analyze reports": "lists the report files somebody saved",
    "config": _SETTINGS,
    "config connect": _SETTINGS,
    "config filter": _SETTINGS,
    "config launcher": _SETTINGS,
    "config set": _SETTINGS,
    "config show": _SETTINGS,
    "config usage-home": _SETTINGS,
    "data presence install": _SETUP,
    "data presence status": _SETUP,
    "data presence uninstall": _SETUP,
    "data transaction list": "reads the journal, which holds IDs and states",
    "data transaction rollback": "removes staged files that are not published yet",
    "harvests abandon": _HARVESTS,
    "harvests consume": _HARVESTS,
    "harvests recover": _HARVESTS,
    "harvests worktree": _HARVESTS,
    "harvests worktree release": _HARVESTS,
    "harvests worktree settle": _HARVESTS,
    "install": _SETUP,
    "install hooks": _SETUP,
    "install skills": _SETUP,
    "install statusline": _SETUP,
    "mem mark cleaned": _MARK,
    "mem mark reviewed": _MARK,
    "mem prune": "only explains what replaced it",
    "mem recovery prune": "deletes expired recovery copies, which are ringleader's own",
    "session mark cleaned": "writes the date a project was looked through",
    "session whoami": "reads the environment",
    "shell init": "prints a shell function",
    "start": "starts a new session",
    "uninstall": _SETUP,
    "uninstall hooks": _SETUP,
    "uninstall skills": _SETUP,
    "uninstall statusline": _SETUP,
    "update": _SETUP,
    "update hooks": _SETUP,
    "update skills": _SETUP,
    "usage account": _PROVIDER,
    "usage account add": _PROVIDER,
    "usage account list": _PROVIDER,
    "usage account remove": _PROVIDER,
    "usage account sign-in": _PROVIDER,
    "usage account unhide": _PROVIDER,
    "usage account update": _PROVIDER,
    "usage limits": _PROVIDER,
    "usage subscription": _PROVIDER,
    "usage token": _PROVIDER,
}
# every other command line reaches the session when no list is set
SILENT = {
    ("doctor",): "reports on the setup",
    ("data", "exclusions", "--json"): "tells only of sessions on the list",
    ("usage", "daily", "--source", "codex", "exclusive", "{cwd}"): (
        "reads in Slugline (tested in test_exclusions_daily.py)"
    ),
    ("session", "lineage", "{id}"): "gives the recorded IDs of forks",
    ("resume", "{filed}"): "asks to take the session out of the archive first",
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
    return files | {(a, k): add(a, k, cwd=cwd) for a in AGENTS for k in ("hidden", "filed")}


def _hidden_files(files):
    """Every file of a session to exclude, wherever it is now."""
    rows = registry.load_registry(paths.default_registry())["archived"]
    filed = {(r["source"], "filed"): Path(r["archivePath"]) for r in rows}
    return {
        str(p): p.read_bytes()
        for (_a, kind), transcript in (files | filed).items()
        if kind != "open"
        for p in world.owned_files(transcript)
        if p.exists()
    }


def _stubbed(monkeypatch, tmp_path):
    """No agent or model starts. Returns what each would have been given."""
    given = []

    def launch(_file, argv, *_env):
        given.append(" ".join(argv))
        raise SystemExit(0)

    def ask(argv, *, stdin_text, **_options):
        given.append(f"{' '.join(argv)} {stdin_text}")
        raise ModelError("no model runs here")

    monkeypatch.setattr("ringleader.models.proc.run_model_process", ask)
    for name in ("execv", "execve", "execvp", "execvpe"):
        monkeypatch.setattr(os, name, launch)
    world.install_stub_agents(tmp_path / "bin", monkeypatch)
    world.set_config(ai="claude", cleanup_delete=True, archive_delete_after="30d")
    world.set_presence()
    return given


def _rows():
    """What the registry holds about each session to exclude."""
    reg = registry.load_registry(paths.default_registry())
    ids = {session_id(a, kind) for a in AGENTS for kind in ("hidden", "filed")}
    named = ("threads", "archived", "deleted")
    return {(n, r["sessionId"]): r for n in named for r in reg[n] if r["sessionId"] in ids}


def _state(folders):
    files = (p for folder in folders for p in folder.rglob("*") if p.is_file())
    return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in files if p.suffix != ".lock"}


def _restore(pristine, folders):
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(pristine / folder.name, folder, symlinks=True)


def _reaching(capsys, monkeypatch, tmp_path, store, *, first_agent_only=False):
    """The commands that open, change, start or pass on a hidden session, each run on the
    same state."""
    given = _stubbed(monkeypatch, tmp_path)
    ids = [(a, session_id(a, kind)) for a in AGENTS for kind in ("hidden", "filed")]
    traces = [sid for _a, sid in ids] + [canary(a, k) for a in AGENTS for k in ("hidden", "filed")]
    private = [
        text(a, k)
        for text in (canary, _note, _given_name)
        for a in AGENTS
        for k in ("hidden", "filed")
    ]
    allowed = world.allow(tmp_path, *ids)
    notes, new = tmp_path / "notes.md", tmp_path / "new"
    notes.write_text("# Notes\n")
    new.mkdir()
    hidden = _hidden_files(store)
    live = [d for d in sorted(tmp_path.iterdir()) if d.is_dir() and d.name != "bin"]
    for folder in live:
        shutil.copytree(folder, tmp_path / "pristine" / folder.name, symlinks=True)
    start, rows = _state(live), _rows()
    reached, refused = {}, set()
    for argv in [*BULK, *ON_ONE]:
        for agent in AGENTS if argv in ON_ONE else AGENTS[:1]:
            monkeypatch.chdir(tmp_path)
            if _state(live) != start:
                _restore(tmp_path / "pristine", live)
            places = {
                "id": f"{agent}:{session_id(agent, 'hidden')}",
                "filed": f"{agent}:{session_id(agent, 'filed')}",
                "notes": notes,
                "new": new,
                "cwd": tmp_path / "hidden-project",
                "allowed": allowed,
            }
            given.clear()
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
            touched |= {trace for trace in traces if any(trace in text for text in given)}
            if isinstance(result, tuple):
                touched |= {f"shown {text}" for text in private if text in "".join(result[1:])}
            now = _rows()
            touched |= {f"row {key}" for key in rows.keys() | now if rows.get(key) != now.get(key)}
            if touched:
                reached.setdefault(argv, set()).update(touched)
                if first_agent_only:
                    break
    assert refused == set()
    return reached


def _note(agent, kind):
    return f"harvested-{agent}-{kind}"


def _given_name(agent, kind):
    return f"named-{agent}-{kind}"


def _known(capsys, tmp_path):
    """Ringleader's own commands stored what they store about a session: the registry row,
    a harvest, an export for a handoff and the analysis. Of each agent, one to exclude is
    archived, and one is finished and has a name waiting to be applied."""
    rl(capsys, "session", "refresh")
    for agent, kind in ((a, k) for a in AGENTS for k in ("hidden", "filed", "open")):
        notes = tmp_path / "harvest.md"
        notes.write_text(f"# Notes\n\n{_note(agent, kind)}\n")
        who = f"{agent}:{session_id(agent, kind)}"
        assert rl(capsys, "session", "harvest", who, "--from-file", str(notes))[0] == 0
    for agent in AGENTS:
        for kind in ("hidden", "filed", "open"):
            who = f"{agent}:{session_id(agent, kind)}"
            name = _given_name(agent, kind)
            named = ("--status", "unfinished", "--what", name, "--name", name)
            assert rl(capsys, "session", "set", "--session", who, *named)[0] == 0
        filed = f"{agent}:{session_id(agent, 'filed')}"
        assert rl(capsys, "session", "archive", filed)[0] == 0

    def finish(reg):
        for row in reg["threads"]:
            row["finishOnExit"] = row["sessionId"] in {session_id(a, "hidden") for a in AGENTS}
        for row in reg["archived"]:
            row["archivedAt"] = "2026-01-01T00:00:00+00:00"

    registry.mutate_registry(paths.default_registry(), finish)
    assert rl(capsys, "analyze", "--all", "--archived", "--label", "none")[0] == 0


def _command(argv):
    known = commands.command_paths()
    return next(path for n in range(len(argv), 0, -1) if (path := " ".join(argv[:n])) in known)


def test_every_command_is_tried_on_an_excluded_session_or_says_why_not():
    tried = {_command(argv) for argv in [*BULK, *ON_ONE]}

    assert tried | ELSEWHERE.keys() | UNTOUCHED.keys() == commands.command_paths()
    assert tried.isdisjoint(UNTOUCHED)
    assert all(hasattr(test_exclusions_by_command, name) for name in ELSEWHERE.values())


def test_every_command_line_reaches_a_session_that_is_not_excluded(
    store, tmp_path, capsys, monkeypatch
):
    _known(capsys, tmp_path)

    reached = _reaching(capsys, monkeypatch, tmp_path, store, first_agent_only=True)

    assert {argv for argv in [*BULK, *ON_ONE] if argv not in reached} == SILENT.keys()


@pytest.mark.parametrize("by", ["id", "path"])
def test_no_command_opens_or_changes_an_excluded_session(by, store, tmp_path, capsys, monkeypatch):
    _known(capsys, tmp_path)
    if by == "id":
        both = [(a, session_id(a, kind)) for a in AGENTS for kind in ("hidden", "filed")]
        world.exclude(tmp_path, sessions=both)
    else:
        chat = f"chats/*/{session_id('cursor', 'hidden')}"
        chats = Path(os.environ["CURSOR_CONFIG_DIR"]).glob(chat)
        folders = [store[a, k].parent for a in AGENTS if a != "codex" for k in ("hidden", "filed")]
        single = [store["codex", kind] for kind in ("hidden", "filed")]
        world.exclude(tmp_path, folders=[*folders, *chats, *single])
    before = paths.default_registry().read_bytes()
    hidden = {(a, session_id(a, "hidden")) for a in AGENTS}

    reached = _reaching(capsys, monkeypatch, tmp_path, store)

    assert sorted(reached) == []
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


def test_content_search_refuses_older_slimetrail_with_exclusions(
    store, tmp_path, capsys, monkeypatch
):
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])
    marker = tmp_path / "slimetrail-subcommand"
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "slimetrail"
    stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "slimetrail 0.4.0"; exit 0; fi\n'
        f'echo "$1" >> {marker}\n'
    )
    stub.chmod(0o755)
    monkeypatch.setenv("RINGLEADER_VENDOR_DIR", str(tmp_path / "_vendor"))
    monkeypatch.setenv("PATH", f"{stub_dir}:{slimetrail.os.environ.get('PATH', '')}")

    code, _out, err = rl(capsys, "session", "search", "--content", "canary")
    assert code != 0
    assert "0.5.0" in err
    assert "upgrade slimetrail" in err
    with pytest.raises(slimetrail.SlimetrailUnavailable, match=r"0\.5\.0"):
        slimetrail.start_index(["codex"])
    assert not marker.exists()


def _index_text():
    found = b""
    for path in paths.analysis_dir().glob("index-v*.sqlite*"):
        found += path.read_bytes()
    return found


def test_forget_removes_stored_text_without_opening_the_session(
    store, tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(
        slimetrail,
        "check_forget",
        lambda **_kw: slimetrail.SearchIndexCheck("clear", 0),
    )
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
    assert after["searchIndex"] == {"status": "clear", "sessions": 0}


def test_exclusions_readonly_checks_search_index(tmp_path, capsys, monkeypatch):
    def _no_forget(*_args, **_kwargs):
        raise AssertionError("slimetrail forget must not be called by read-only exclusions check")

    monkeypatch.setattr(slimetrail, "forget", _no_forget)
    monkeypatch.setattr(slimetrail, "search", _no_forget)

    code, empty_doc = rl_json(capsys, "data", "exclusions")
    assert code == 0
    assert empty_doc["searchIndex"] == {
        "status": "not_checked",
        "sessions": None,
        "reason": "no_exclusions",
    }

    empty_list = world.exclude(tmp_path, sessions=[])
    assert empty_list.exists()
    code_empty_list, empty_list_doc = rl_json(capsys, "data", "exclusions")
    assert code_empty_list == 0
    assert empty_list_doc["searchIndex"] == {
        "status": "not_checked",
        "sessions": None,
        "reason": "no_exclusions",
    }
    code_empty_text, out_empty_text, err_empty_text = rl(capsys, "data", "exclusions")
    assert code_empty_text == 0
    assert err_empty_text == ""
    assert "search index: not checked (nothing to check)" in out_empty_text

    index_dir = slimetrail.index_dir()
    index_dir.mkdir(parents=True, exist_ok=True)
    hidden_id = session_id("codex", "hidden")
    world.exclude(tmp_path, sessions=[("codex", hidden_id)])

    monkeypatch.setattr(
        slimetrail,
        "check_forget",
        lambda **_kw: slimetrail.SearchIndexCheck("clear", 0),
    )
    code, doc = rl_json(capsys, "data", "exclusions")
    assert code == 0
    assert doc["searchIndex"] == {"status": "clear", "sessions": 0}
    assert str(index_dir) not in str(doc)
    assert hidden_id not in str(doc)
    code_text, out_text, err_text = rl(capsys, "data", "exclusions")
    assert code_text == 0
    assert err_text == ""
    assert "search index: clear" in out_text
    assert str(index_dir) not in out_text
    assert hidden_id not in out_text

    monkeypatch.setattr(
        slimetrail,
        "check_forget",
        lambda **_kw: slimetrail.SearchIndexCheck("holds", 1),
    )
    code_one, doc_one = rl_json(capsys, "data", "exclusions")
    assert code_one == 0
    assert doc_one["searchIndex"] == {"status": "holds", "sessions": 1}
    code_one_text, out_one_text, _ = rl(capsys, "data", "exclusions")
    assert code_one_text == 0
    assert (
        "search index: holds 1 listed session (run `rl data exclusions --forget` to scrub it)"
        in out_one_text
    )

    monkeypatch.setattr(
        slimetrail,
        "check_forget",
        lambda **_kw: slimetrail.SearchIndexCheck("holds", 3),
    )
    code_many_text, out_many_text, _ = rl(capsys, "data", "exclusions")
    assert code_many_text == 0
    assert (
        "search index: holds 3 listed sessions (run `rl data exclusions --forget` to scrub it)"
        in out_many_text
    )

    index_dir.rmdir()
    code_forget, forget_doc = rl_json(capsys, "data", "exclusions", "--forget")
    assert code_forget == 0
    assert "searchIndex" not in forget_doc


@pytest.mark.parametrize(
    ("reason", "expected_text"),
    [
        (
            "not_cleared",
            (
                "no listed session was found, but earlier text is not confirmed gone; "
                "run `rl data exclusions --forget` to settle it"
            ),
        ),
        (
            "other_index_versions",
            (
                "index files from another slimetrail version are present; "
                "run `rl data exclusions --forget` to scrub it"
            ),
        ),
        ("index_busy", "index is busy; try again in a moment"),
        ("index_unavailable", "index is unavailable"),
        ("slimetrail_unavailable", "needs slimetrail 0.7.0 or newer"),
        (
            "unsupported_slimetrail",
            "installed slimetrail is too old; needs slimetrail 0.7.0 or newer",
        ),
        ("timeout", "timed out waiting for slimetrail; try again"),
        ("unreadable_output", "could not read slimetrail output"),
    ],
)
def test_exclusions_readonly_not_checked_reasons(
    reason, expected_text, tmp_path, capsys, monkeypatch
):
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])
    monkeypatch.setattr(
        slimetrail,
        "check_forget",
        lambda **_kw: slimetrail.SearchIndexCheck("not_checked", None, reason),
    )

    code, doc = rl_json(capsys, "data", "exclusions")
    assert code == 0
    assert doc["searchIndex"] == {"status": "not_checked", "sessions": None, "reason": reason}

    code_text, out_text, err_text = rl(capsys, "data", "exclusions")
    assert code_text == 0
    assert err_text == ""
    assert f"search index: not checked ({expected_text})" in out_text


def test_exclusions_not_cleared_prints_index_command_when_state_file_current(
    tmp_path, capsys, monkeypatch
):
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])
    slimetrail.prepare_exclude_file(exclusions.current())
    fake_bin = tmp_path / "slimetrail"
    monkeypatch.setattr(
        slimetrail,
        "resolve_binary",
        lambda: slimetrail.BinaryChoice(fake_bin, "bundled"),
    )
    monkeypatch.setattr(
        slimetrail,
        "check_forget",
        lambda **_kw: slimetrail.SearchIndexCheck("not_checked", None, "not_cleared"),
    )

    code, out, err = rl(capsys, "data", "exclusions")
    assert code == 0
    assert err == ""
    expected_cmd = (
        f"{fake_bin} index --format json --exclude-file "
        f"{paths.slimetrail_exclusions_path()} --agent antigravity"
    )
    assert f"if it stays not cleared, run `{expected_cmd}`" in out


def test_exclusions_not_cleared_omits_index_command_when_state_file_stale(
    tmp_path, capsys, monkeypatch
):
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])
    slimetrail.prepare_exclude_file(exclusions.current())
    world.exclude(
        tmp_path,
        sessions=[
            ("codex", session_id("codex", "hidden")),
            ("codex", session_id("codex", "other")),
        ],
    )
    fake_bin = tmp_path / "slimetrail"
    monkeypatch.setattr(
        slimetrail,
        "resolve_binary",
        lambda: slimetrail.BinaryChoice(fake_bin, "bundled"),
    )
    monkeypatch.setattr(
        slimetrail,
        "check_forget",
        lambda **_kw: slimetrail.SearchIndexCheck("not_checked", None, "not_cleared"),
    )

    code, out, err = rl(capsys, "data", "exclusions")
    assert code == 0
    assert err == ""
    assert (
        "search index: not checked (no listed session was found, but earlier text is not "
        "confirmed gone; run `rl data exclusions --forget` to settle it)"
    ) in out


def test_slimetrail_check_forget_older_missing_timeout_and_bad_output(tmp_path, monkeypatch):
    import subprocess

    from ringleader.presence import RunResult

    excluded = exclusions.Exclusions((("codex", session_id("codex", "hidden")),), ())
    fake_bin = tmp_path / "slimetrail"

    # Older slimetrail (0.6.0): never invokes `forget` at all
    called: list[list[str]] = []

    def old_runner(argv: list[str]) -> RunResult:
        called.append(argv)
        if argv[1:] == ["--version"]:
            return RunResult(0, "slimetrail 0.6.0\n", "")
        raise AssertionError(f"unexpected call: {argv}")

    assert slimetrail.check_forget(binary=fake_bin, runner=old_runner, excluded=excluded) == (
        slimetrail.SearchIndexCheck("not_checked", None, "unsupported_slimetrail")
    )
    assert called == [[str(fake_bin), "--version"]]
    assert not paths.slimetrail_exclusions_path().exists()

    # Missing slimetrail
    monkeypatch.setattr(
        slimetrail,
        "resolve_binary",
        lambda *_a, **_kw: (_ for _ in ()).throw(slimetrail.SlimetrailNotStaged("not staged")),
    )
    assert slimetrail.check_forget(excluded=excluded) == slimetrail.SearchIndexCheck(
        "not_checked", None, "slimetrail_unavailable"
    )

    # Timeout
    def timeout_runner(argv: list[str]) -> RunResult:
        if argv[1:] == ["--version"]:
            return RunResult(0, "slimetrail 0.7.0\n", "")
        assert "--check" in argv
        raise subprocess.TimeoutExpired(argv, 30)

    assert slimetrail.check_forget(binary=fake_bin, runner=timeout_runner, excluded=excluded) == (
        slimetrail.SearchIndexCheck("not_checked", None, "timeout")
    )

    # Exit 2 refusing --check (never falls back to plain forget)
    exit2_calls: list[list[str]] = []

    def exit2_runner(argv: list[str]) -> RunResult:
        exit2_calls.append(argv)
        if argv[1:] == ["--version"]:
            return RunResult(0, "slimetrail 0.7.0\n", "")
        assert "--check" in argv
        return RunResult(2, "", "error: unexpected argument '--check' found\n")

    assert slimetrail.check_forget(binary=fake_bin, runner=exit2_runner, excluded=excluded) == (
        slimetrail.SearchIndexCheck("not_checked", None, "unsupported_slimetrail")
    )
    assert len(exit2_calls) == 2

    # Unreadable output, unknown status, unknown reason, bad shapes
    for result in (
        RunResult(0, "{bad json", ""),
        RunResult(
            0,
            json.dumps(
                {
                    "version": 2,
                    "incomplete": False,
                    "diagnostics": [],
                    "data": {"status": "clear", "sessions": 0},
                }
            ),
            "",
        ),
        RunResult(
            0,
            json.dumps(
                {
                    "version": 1,
                    "incomplete": True,
                    "diagnostics": [],
                    "data": {"status": "clear", "sessions": 0},
                }
            ),
            "",
        ),
        RunResult(
            0,
            json.dumps(
                {
                    "version": 1,
                    "incomplete": False,
                    "diagnostics": [],
                    "data": {"status": "maybe", "sessions": 0},
                }
            ),
            "",
        ),
        RunResult(
            0,
            json.dumps(
                {
                    "version": 1,
                    "incomplete": False,
                    "diagnostics": [],
                    "data": {"status": "not_checked", "sessions": None, "reason": "brand_new"},
                }
            ),
            "",
        ),
        RunResult(
            0,
            json.dumps(
                {
                    "version": 1,
                    "incomplete": False,
                    "diagnostics": [],
                    "data": {"status": "clear", "sessions": 1},
                }
            ),
            "",
        ),
        RunResult(
            0,
            json.dumps(
                {
                    "version": 1,
                    "incomplete": False,
                    "diagnostics": [],
                    "data": {"status": "holds", "sessions": 0},
                }
            ),
            "",
        ),
        RunResult(1, "", "boom"),
    ):
        assert slimetrail.parse_forget_check(result) == slimetrail.SearchIndexCheck(
            "not_checked", None, "unreadable_output"
        )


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
    assert "which sessions in" in doc["message"]


def test_a_malformed_config_gives_json_callers_an_error_document(capsys):
    world.set_config()
    paths.config_path().write_text("{ bad")

    for argv in (("inbox",), ("cleanup", "list", "--sessions", "x"), ("usage",)):
        code, doc = rl_json(capsys, *argv)
        assert (code, doc["version"], doc["kind"]) == (1, 1, "error")
        assert "not valid JSON" in doc["message"]
