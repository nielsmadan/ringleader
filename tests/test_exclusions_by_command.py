"""Exclusions in commands that need a setting of their own: interrupted conversions,
checkpoints, Codex memories, forks, archived companions and an old analysis index."""

import io
import json
import os
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ringleader import cli, exclusions, harvests, paths, registry
from ringleader.commands import conversion
from ringleader.memory_types import MemoryRef
from ringleader.models.base import ModelError
from tests.portability import test_claude_checkpoint as claude_checkpoint
from tests.portability import test_codex_checkpoint as codex_checkpoint
from tests.portability import test_pi_checkpoint as checkpoint
from tests.portability.test_claude_checkpoint import world as claude_staged  # noqa: F401 -- a fixture
from tests.portability.test_cli import environment, invoke, output, seed  # noqa: F401 -- a fixture
from tests.portability.test_codex_checkpoint import world as codex_staged  # noqa: F401 -- a fixture
from tests.portability.test_pi_checkpoint import world as staged  # noqa: F401 -- a fixture
from tests.portability.test_service import Crash

import cleanup_world as world
import memory_helpers
import test_rl_mem
from cleanup_world import AGENTS, add, canary, rl, rl_json, session_id
from memory_helpers import KEY
from memory_helpers import OTHER as KEPT
from publish_worktree_helpers import git, queue
from test_publish_worktree import template  # noqa: F401 -- a fixture
from test_publish_worktree import world as repository  # noqa: F401 -- a fixture
from test_rl_mem import _guard, pinned_codex_cli  # noqa: F401 -- a fixture


def _asked(monkeypatch, tmp_path):
    """What each model call would have been given."""
    world.install_stub_agents(tmp_path / "bin", monkeypatch)
    prompts = []

    def ask(_argv, *, stdin_text, **_options):
        prompts.append(stdin_text)
        raise ModelError("no model runs here")

    monkeypatch.setattr("ringleader.models.proc.run_model_process", ask)
    return prompts


@pytest.mark.parametrize("excluded", [None, "id", "path"])
def test_an_interrupted_conversion_of_an_excluded_session_stays_put(
    excluded,
    environment,  # noqa: F811
    monkeypatch,
    capsys,
    tmp_path,
):
    path, reg = seed(environment)
    [row] = reg["threads"]
    make = conversion.service

    def crash(name, operation):
        if name == "after:create":
            raise Crash(operation.id)

    def crashing(args):
        worker = make(args)
        worker.fault = crash
        return worker

    monkeypatch.setattr(conversion, "service", crashing)
    with pytest.raises(Crash):
        invoke(path, "session", "convert", row["sessionId"], "--to", "pi")
    monkeypatch.setattr(conversion, "service", make)
    assert invoke(path, "data", "transaction", "list", "--json") == 0
    [operation] = output(capsys)
    if excluded == "id":
        world.exclude(tmp_path, sessions=[(row["source"], row["sessionId"])])
    elif excluded == "path":
        world.exclude(tmp_path, folders=[row["file"]])
    before = set(tmp_path.rglob("*.jsonl"))

    code = invoke(path, "data", "transaction", "resume", operation["id"], "--json")

    capsys.readouterr()
    assert (code, set(tmp_path.rglob("*.jsonl")) == before) == (
        (1, True) if excluded else (0, False)
    )
    if excluded:
        assert invoke(path, "data", "transaction", "rollback", operation["id"], "--json") == 0
        assert output(capsys)["state"] == "rolled_back"


@pytest.mark.parametrize("excluded", [False, True])
def test_a_checkpoint_of_an_excluded_session_is_not_opened(
    excluded,
    staged,  # noqa: F811
    tmp_path,
    capsys,
):
    argv = checkpoint._argv("fork-checkpoint", staged.flags())
    if excluded:
        world.exclude(tmp_path, sessions=[("pi", checkpoint.SOURCE_ID)])

    with world.opened_files() as opened:
        code, _out, _err = rl(capsys, *argv)

    read = any(name.endswith(staged.source.name) for name in opened)
    assert (code, read, bool(staged.children())) == (
        (1, False, False) if excluded else (0, True, True)
    )


@pytest.mark.parametrize("excluded", [False, True])
def test_a_claude_checkpoint_of_an_excluded_session_is_not_opened(
    excluded,
    claude_staged,  # noqa: F811
    tmp_path,
    capsys,
):
    argv = claude_checkpoint._argv("fork-checkpoint", claude_staged.flags())
    if excluded:
        world.exclude(tmp_path, sessions=[("claude-code", claude_checkpoint.SOURCE_ID)])

    with world.opened_files() as opened:
        code, _out, _err = rl(capsys, *argv)

    read = any(name.endswith(claude_staged.source.name) for name in opened)
    assert (code, read, bool(claude_staged.children())) == (
        (1, False, False) if excluded else (0, True, True)
    )


@pytest.mark.parametrize("excluded", [False, True])
def test_a_codex_checkpoint_of_an_excluded_session_is_not_opened(
    excluded,
    codex_staged,  # noqa: F811
    tmp_path,
    capsys,
):
    argv = checkpoint._argv("fork-checkpoint", codex_staged.flags())
    if excluded:
        world.exclude(tmp_path, sessions=[("codex", codex_checkpoint.SOURCE_ID)])

    with world.opened_files() as opened:
        code, _out, _err = rl(capsys, *argv)

    read = any(name.endswith(codex_staged.source.name) for name in opened)
    assert (code, read, bool(codex_staged.children())) == (
        (1, False, False) if excluded else (0, True, True)
    )


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize(
    ("field", "otherwise"),
    [
        ("history_base", "created"),
        ("forked_from_id", "created"),
        ("session_id", "created"),
        ("row", "created"),
        ("parent_thread_id", "sub-agent's own thread"),
        ("older file", "do not fit"),
    ],
)
def test_a_codex_checkpoint_that_holds_part_of_an_excluded_session_is_refused(
    field,
    otherwise,
    listed,
    codex_staged,  # noqa: F811
    tmp_path,
    capsys,
):
    other = codex_checkpoint.PARENT_ID
    rows = codex_checkpoint._rows()
    headers = [row["payload"] for row in rows if row["type"] == "session_meta"]
    if field == "history_base":
        headers[1]["history_base"]["thread_id"] = other
    elif field == "row":
        next(row for row in rows if "thread_id" in row["payload"])["payload"]["thread_id"] = other
    elif field == "older file":
        headers[0]["id"] = other
    else:
        headers[1][field] = other
    codex_staged.seal(rows)
    if listed:
        world.exclude(tmp_path, sessions=[("codex", other)])

    code, out, err = rl(capsys, *checkpoint._argv("fork-checkpoint", codex_staged.flags()))

    assert ("an excluded session" if listed else otherwise) in out
    assert code == (0 if otherwise == "created" and not listed else 1)
    assert other not in out + err
    if listed:
        assert (codex_staged.seen(), codex_staged.leaks()) == (([], [], []), [])


@pytest.mark.parametrize("excluded", ["nothing", "origin", "fork"])
def test_a_codex_fork_can_be_forked_unless_it_or_its_origin_is_excluded(
    excluded,
    codex_staged,  # noqa: F811
    tmp_path,
    capsys,
):
    _, out, _ = rl(capsys, *checkpoint._argv("fork-checkpoint", codex_staged.flags()))
    first = json.loads(out)
    sessions = {"origin": codex_checkpoint.SOURCE_ID, "fork": first["session_id"]}
    if excluded in sessions:
        world.exclude(tmp_path, sessions=[("codex", sessions[excluded])])
    codex_staged.seal(Path(first["native_path"]).read_bytes())
    flags = codex_staged.flags(source_id=first["session_id"], operation_id="3" * 32)

    code, out, _err = rl(capsys, *checkpoint._argv("fork-checkpoint", flags))

    assert (code, len(codex_staged.children())) == ((0, 2) if excluded == "nothing" else (1, 1))
    assert ('"created"' in out) == (excluded == "nothing")


def test_a_private_copy_of_an_excluded_session_can_be_discarded(
    claude_staged,  # noqa: F811
    tmp_path,
    capsys,
    monkeypatch,
):
    def crash(_service, name, _operation):
        if name == "after:create":
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(claude_checkpoint.PrivateConversionService, "_point", crash)
        with pytest.raises(Crash):
            cli.main(claude_checkpoint._argv("fork-checkpoint", claude_staged.flags()))
    assert claude_staged.copies()
    world.exclude(tmp_path, sessions=[("claude-code", claude_checkpoint.SOURCE_ID)])
    flags = {"operations": str(claude_staged.journal), "operation_id": claude_checkpoint.OPERATION}

    with world.opened_files() as opened:
        code, _out, _err = rl(capsys, *claude_checkpoint._argv("fork-checkpoint-discard", flags))

    assert (code, claude_staged.copies(), claude_staged.leaks()) == (0, [], [])
    assert [name for name in opened if name.endswith(claude_staged.source.name)] == []


def test_a_legacy_archive_with_an_excluded_session_is_not_moved(tmp_path, capsys):
    old = tmp_path / "old" / "archive" / "app"
    old.mkdir(parents=True)
    by_id, by_path = session_id("codex", "one"), session_id("codex", "two")
    for sid in (by_id, by_path):
        (old / f"rollout-2026-09-01T10-00-00-{sid}.jsonl").write_text("{}\n")
    came_from = f"/work/hidden/rollout-2026-09-01T10-00-00-{by_path}.jsonl"
    row = {"sessionId": by_path, "source": "codex", "originalPath": came_from}
    reg = {**registry.empty_registry(), "archived": [row]}
    (tmp_path / "old" / "registry.json").write_text(json.dumps(reg))

    for excluded in ({"sessions": [("codex", by_id)]}, {"folders": ["/work/hidden"]}):
        world.exclude(tmp_path, **excluded)
        code, _out, err = rl(capsys, "data", "migrate", str(tmp_path / "old"))
        assert (code, len(list(old.iterdir()))) == (1, 2)
        assert "belongs to an excluded session" in err

    world.set_config(exclude_file=None)
    assert rl(capsys, "data", "migrate", str(tmp_path / "old"))[0] == 0
    assert not old.exists()


@pytest.fixture
def memories(tmp_path, monkeypatch, pinned_codex_cli):  # noqa: F811
    """A Codex memory of each of two threads: KEY, to be excluded, and KEPT."""
    mem_world, _root, db = memory_helpers.codex_world(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(mem_world.source.codex_home))
    monkeypatch.setattr(test_rl_mem.mem, "_now", lambda: memory_helpers.NOW)
    client = test_rl_mem.PresenceClient
    monkeypatch.setattr(client, "sessions", lambda _: mem_world.quiet.sessions)
    monkeypatch.setattr(client, "hook_status", lambda _, agent: mem_world.quiet.hooks)
    monkeypatch.setattr(test_rl_mem.session_env, "known_sessions", lambda: ())
    world.set_config(ai="claude", memory_codex_sqlite_home=str(db.parent))
    return mem_world, db


def _threads(capsys, *argv):
    return {row["sourceRef"] for row in rl_json(capsys, "mem", *argv)[1]["records"]}


def test_the_codex_memory_of_an_excluded_session_is_left_alone(
    memories, tmp_path, capsys, monkeypatch
):
    _mem_world, db = memories
    rows = rl_json(capsys, "mem", "refresh")[1]["records"]
    refs = {
        row["sourceRef"]: MemoryRef(
            "codex",
            *(row[k] for k in ("memoryId", "storeId", "sourceRef", "fingerprint")),
            row["incarnation"],
        )
        for row in rows
    }
    assert refs.keys() == {KEY, KEPT}
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\n")
    prompts = _asked(monkeypatch, tmp_path)
    rl(capsys, "mem", "harvest", refs[KEY].memory_id, "--dry-run")
    assert "source text" in "".join(prompts)
    prompts.clear()
    world.exclude(tmp_path, sessions=[("codex", KEY)])
    before = db.read_bytes()

    listed = [("overview",), ("triage",), ("search", "native"), ("refresh",)]
    for argv in [(*verb, *cached) for cached in (("--no-scan",), ()) for verb in listed[:3]]:
        assert _threads(capsys, *argv) == {KEPT}
    for argv in (
        ("detail",),
        ("detail", "--no-scan"),
        ("harvest", "--dry-run"),
        ("harvest", "--from-file", str(notes), *_guard(refs[KEY])),
        ("complete", "--from-file", str(notes), *_guard(refs[KEY])),
        ("delete", *_guard(refs[KEY])),
        ("mark", "harvested", "--from-file", str(notes), "--paths", str(notes), *_guard(refs[KEY])),
    ):
        verbs = argv[:2] if argv[0] == "mark" else argv[:1]
        code, out, _err = rl(capsys, "mem", *verbs, refs[KEY].memory_id, *argv[len(verbs) :])
        assert (argv, code != 0, "text" in out) == (argv, True, False)
    assert prompts == []
    assert db.read_bytes() == before
    assert _threads(capsys, "refresh") == {KEPT}


@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize("verb", ["restore", "recover"])
def test_a_removed_memory_of_an_excluded_session_is_not_put_back(
    verb, excluded, memories, tmp_path, capsys
):
    _mem_world, db = memories
    rows = rl_json(capsys, "mem", "refresh")[1]["records"]
    [row] = [row for row in rows if row["sourceRef"] == KEY]
    guard = ("--if-fingerprint", row["fingerprint"], "--if-incarnation", row["incarnation"])
    removed = rl_json(capsys, "mem", "delete", row["memoryId"], *guard)[1]["outcome"]
    if excluded:
        world.exclude(tmp_path, sessions=[("codex", KEY)])
    before = db.read_bytes()

    rl(capsys, "mem", verb, removed["operationId"], "--json")

    if excluded:
        assert db.read_bytes() == before
    elif verb == "restore":
        assert KEY in _threads(capsys, "refresh")


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("end", ["sessions", "folders"])
def test_a_fork_of_an_excluded_session_is_excluded_too(
    end,
    named,
    environment,  # noqa: F811
    tmp_path,
    capsys,
):
    path, reg = seed(environment)
    [row] = reg["threads"]
    assert invoke(path, "session", "fork", row["sessionId"]) == 0
    [fork] = [
        found
        for found in registry.load_registry(path)["threads"]
        if found["sessionId"] != row["sessionId"]
    ]
    assert invoke(path, "session", "fork", f"pi:{fork['sessionId']}") == 0
    known = registry.load_registry(path)["threads"]
    assert len(known) == 3
    paths.default_registry().parent.mkdir(parents=True, exist_ok=True)
    if not named:
        shutil.copy(path, paths.default_registry())
    entries = {"sessions": [(row["source"], row["sessionId"])], "folders": [row["file"]]}
    world.exclude(tmp_path, **{end: entries[end]})

    for thread in known:
        capsys.readouterr()
        with world.opened_files() as opened:
            at = ("--registry", str(path)) if named else ()
            code = cli.main(["data", "export", f"pi:{thread['sessionId']}", *at])
        assert (code, capsys.readouterr().out) == (1, "")
        assert [name for name in opened if thread["file"] in name] == []
        assert exclusions.current(path).covers(thread["file"])


def test_a_transcript_named_after_another_id_is_covered_by_its_session_id(tmp_path, capsys):
    other = "11111111-1111-4111-8111-111111111111"
    for agent in ("codex", "droid", "pi"):
        path = add(agent, "s")
        path.rename(path.with_name(path.name.replace(session_id(agent, "s"), other)))
    rl(capsys, "session", "refresh")
    rows = registry.load_registry(paths.default_registry())["threads"]
    assert {(r["sessionId"] == session_id(r["source"], "s"), other in r["file"]) for r in rows} == {
        (True, True)
    }
    world.exclude(tmp_path, sessions=[(row["source"], row["sessionId"]) for row in rows])

    with world.opened_files() as opened:
        for argv in (
            ("session", "refresh"),
            ("usage", "local", "--all"),
            ("analyze", "--all", "--label", "none"),
        ):
            rl(capsys, *argv)

    assert [name for name in opened if other in name] == []


@pytest.mark.parametrize("behind_a_link", [False, True])
@pytest.mark.parametrize("excluded", [False, True])
def test_a_companion_excluded_by_path_stays_closed_in_the_archive(
    excluded, behind_a_link, tmp_path, capsys, monkeypatch
):
    if behind_a_link:
        (tmp_path / "real").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "real")
        monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(tmp_path / "link"))
    side = add("claude-code", "s").with_suffix("") / "subagents" / "agent-a1.jsonl"
    rl(capsys, "session", "refresh")
    who = f"claude-code:{session_id('claude-code', 's')}"
    assert rl(capsys, "session", "archive", who)[0] == 0
    [row] = registry.load_registry(paths.default_registry())["archived"]
    moved = Path(row["archivePath"]).with_suffix("") / "subagents" / side.name
    assert moved.is_file()
    if excluded:
        world.exclude(tmp_path, folders=[Path(os.path.realpath(side.parent)) / side.name])

    with world.opened_files() as opened:
        rl(capsys, "usage", "local", "--all", "--archived")
        rl(capsys, "analyze", "--all", "--label", "none")

    assert (str(moved) in opened, row["archivePath"] in opened) == (not excluded, True)


def _corrected(path):
    """A conversation in which a command fails and the user says so."""
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    begin = datetime.now(UTC) - timedelta(days=2)
    call = {"type": "tool_use", "name": "Bash", "input": {"command": "false"}}
    for n, row in enumerate(rows):
        row["timestamp"] = (begin + timedelta(minutes=n)).isoformat().replace("+00:00", "Z")
        row["parentUuid"] = rows[n - 1]["uuid"] if n else None
        if row["type"] == "user":
            row["message"]["content"] = f"no, that is wrong, private-{n}"
            row |= {"promptId": f"p{n}", "origin": {"kind": "human"}}
        else:
            usage = {"input_tokens": 10, "output_tokens": 5}
            content = [{"type": "text", "text": "ok"}, {**call, "id": f"t{n}"}]
            row["message"] |= {"id": f"m{n}", "model": "claude", "usage": usage, "content": content}
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.mark.parametrize("excluded", [False, True])
def test_an_index_built_before_the_exclusion_gives_nothing_away(
    excluded, tmp_path, capsys, monkeypatch
):
    _corrected(add("claude-code", "s", turns=6))
    sid = session_id("claude-code", "s")
    world.set_config(ai="claude")
    assert rl(capsys, "analyze", "--all", "--label", "none")[0] == 0
    if excluded:
        world.exclude(tmp_path, sessions=[("claude-code", sid)])
    prompts = _asked(monkeypatch, tmp_path)

    rl(capsys, "analyze", "--all", "--no-refresh", "--label", "all")
    code, _out, err = rl(capsys, "analyze", "session", sid, "--no-refresh", "--label", "none")

    assert ("private-" in "".join(prompts)) == (not excluded)
    assert ("no analysis data" in err, code) == ((True, 1) if excluded else (False, 0))
    stored = b"".join(p.read_bytes() for p in paths.analysis_dir().glob("index-v*.sqlite*"))
    assert (b"private-" in stored) == (not excluded)


def test_a_config_link_that_leads_nowhere_stops_every_command(tmp_path, capsys):
    path = add("codex", "s")
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "s"))])
    paths.config_path().unlink()
    paths.config_path().symlink_to(tmp_path / "gone.json")

    with world.opened_files() as opened:
        code, _out, err = rl(capsys, "session", "refresh")

    assert (code, str(path) in opened) == (1, False)
    assert "links to a file that is gone" in err


def _harvested(capsys, checkout, agent, name, text, *, then=None):
    """A harvest as the commands leave it, of a session that worked in the checkout."""
    path = add(agent, name, cwd=str(checkout.main))
    at = ("--registry", str(checkout.registry))
    assert rl(capsys, "session", "refresh", *at)[0] == 0
    notes = checkout.root / "notes.md"
    notes.write_text(f"{text}\n")
    who = f"{agent}:{session_id(agent, name)}"
    assert rl(capsys, "session", "harvest", who, "--from-file", str(notes), *at)[0] == 0
    if then:
        assert rl(capsys, "session", then, who, *at)[0] == 0
    [item] = [item for item in harvests.load_harvests() if text in item.content]
    return path, item


def _exclude(tmp_path, by, agent, name, path):
    if by == "id":
        world.exclude(tmp_path, sessions=[(agent, session_id(agent, name))])
    elif by == "path":
        world.exclude(tmp_path, folders=[path])


@pytest.mark.parametrize("then", [None, "archive", "delete"])
@pytest.mark.parametrize("by", [None, "id", "path"])
@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_a_harvest_of_an_excluded_session_is_not_published(
    agent,
    by,
    then,
    repository,  # noqa: F811
    tmp_path,
    capsys,
):
    path, hidden = _harvested(capsys, repository, agent, "hidden", "private text", then=then)
    _path, other = _harvested(capsys, repository, "pi", "open", "cache the token")
    _exclude(tmp_path, by, agent, "hidden", path)
    expected = {other.harvest_id} if by else {hidden.harvest_id, other.harvest_id}
    at = ("--registry", str(repository.registry))

    items = json.loads(rl(capsys, "harvests", "snapshot", "--json", *at)[1])["items"]
    listed = rl(capsys, "harvests", "--json", *at)[1]
    base = git(repository.main, "rev-parse", "main")
    plain = ("--repo-key", hidden.repo_key, "--checkout", str(repository.main), "--base", base)
    code, _out, err = rl(
        capsys,
        *("harvests", "begin", *plain, "--branch", "refs/heads/main", "--item", hidden.token),
        *("--bundle", str(tmp_path / "plain.md"), *at),
    )

    assert {item["harvestId"] for item in items} == expected
    assert ("private text" in listed, code) == ((False, 1) if by else (True, 0))
    if by:
        assert "harvest of an excluded session" in err
        taken = repository.begin()["publication"]["harvests"]
        assert {item["harvestId"] for item in taken} == expected
        assert "private text" not in repository.bundle.read_text()
        assert queue() == {hidden.harvest_id, other.harvest_id}


@pytest.mark.parametrize("by", ["id", "path"])
@pytest.mark.parametrize("verb", ["commit", "prepare"])
def test_a_publication_begun_before_the_exclusion_makes_no_commit(
    verb,
    by,
    repository,  # noqa: F811
    tmp_path,
    capsys,
):
    path, item = _harvested(capsys, repository, "codex", "hidden", "private text")
    receipt = repository.begin()["publication"]
    repository.edit()
    _exclude(tmp_path, by, "codex", "hidden", path)
    argv = {
        "commit": ("worktree", "commit", receipt["receiptId"], "--report", str(repository.report)),
        "prepare": ("prepare", receipt["receiptId"], "--outcome", "no-change"),
    }[verb]
    if verb == "prepare":
        git(repository.tree, "checkout", "-q", "--", "README.md")

    code, out, err = rl(capsys, "harvests", *argv)

    assert code == 1
    assert "harvest of an excluded session" in out + err
    assert git(repository.tree, "rev-parse", "HEAD") == receipt["base"]
    assert queue() == {item.harvest_id}
    repository.ok("release", receipt["receiptId"])


@pytest.mark.parametrize("excluded", [False, True])
def test_the_harvest_of_an_excluded_codex_memory_is_not_published(
    excluded, memories, tmp_path, capsys
):
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\n")
    for row in rl_json(capsys, "mem", "refresh")[1]["records"]:
        argv = ("harvest", row["memoryId"], "--from-file", str(notes))
        assert rl(capsys, "mem", *argv)[0] == 0
    if excluded:
        world.exclude(tmp_path, sessions=[("codex", KEY)])
        rl(capsys, "mem", "refresh")
    tokens = {item.origin_id: item.token for item in harvests.load_harvests()}
    assert len(tokens) == 2

    shown = json.loads(rl(capsys, "harvests", "snapshot", "--json")[1])["items"]
    project = tmp_path / "checkout"
    project.mkdir()
    git(project, "init", "-q")
    errors = [
        rl(capsys, "harvests", "assign", token, "--project", str(project))[2]
        for token in tokens.values()
    ]

    assert len(shown) == (1 if excluded else 2)
    assert sum("excluded session" in error for error in errors) == (1 if excluded else 0)


# The project's whole path becomes one folder name, of at most 255 characters. Under macOS's
# default TMPDIR, tmp_path alone nearly fills that, so this folder is always under /tmp.
@pytest.fixture
def short_folder():
    with tempfile.TemporaryDirectory(prefix="rl-", dir="/tmp") as folder:
        yield Path(folder).resolve()


@pytest.mark.parametrize("extra", [1, 22, 75, 113])
@pytest.mark.parametrize("route", ["forget", "analyze"])
def test_no_byte_of_an_excluded_session_stays_in_the_index(
    route, extra, tmp_path, short_folder, capsys, monkeypatch
):
    """The length of the paths decides how the index is laid out, and so what is left over."""
    base = short_folder / ("d" * extra)
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(base / "claude"))
    monkeypatch.setenv("PI_SESSIONS_DIR", str(base / "pi"))
    for name in ("open", "hidden", "filed"):
        for agent in AGENTS:
            add(agent, name, cwd="/work/app" if name == "open" else str(base / "project"))
    assert rl(capsys, "analyze", "--all", "--label", "none")[0] == 0

    def stored(name):
        raw = [p.read_bytes() for p in paths.analysis_dir().glob("index-v*.sqlite*")]
        marks = [mark(a, name).encode() for a in AGENTS for mark in (session_id, canary)]
        return sum(mark in text for mark in marks for text in raw)

    assert stored("hidden") > 0
    world.exclude(tmp_path, sessions=[(agent, session_id(agent, "hidden")) for agent in AGENTS])

    if route == "forget":
        assert rl(capsys, "data", "exclusions", "--forget")[0] == 0
    else:
        rl(capsys, "analyze", "--all", "--no-refresh", "--label", "none")

    assert (stored("hidden"), stored("open") > 0) == (0, True)


def test_an_empty_index_file_is_no_index(tmp_path, capsys):
    add("codex", "s")
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "other"))])
    assert rl(capsys, "analyze", "--all", "--label", "none")[0] == 0
    [index] = paths.analysis_dir().glob("index-v*.sqlite")
    index.write_bytes(b"")

    assert rl(capsys, "analyze", "--all", "--label", "none")[0] == 0


@pytest.mark.parametrize("folder", ["sessions", "archived_sessions"])
@pytest.mark.parametrize("excluded", [False, True])
def test_the_memory_of_a_thread_in_an_excluded_folder_is_left_alone(
    excluded, folder, memories, tmp_path, capsys, monkeypatch
):
    """Ringleader never scanned the thread, so only the rollout's name says where it lies."""
    mem_world, _db = memories
    monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
    day = mem_world.source.codex_home / folder / "2026" / "09" / "01"
    day.mkdir(parents=True)
    rollout = day / f"rollout-2026-09-01T10-00-00-{KEY}.jsonl"
    rollout.write_text("not to be read\n")
    ids = {r["sourceRef"]: r["memoryId"] for r in rl_json(capsys, "mem", "refresh")[1]["records"]}
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\n")
    assert rl(capsys, "mem", "harvest", ids[KEY], "--from-file", str(notes))[0] == 0
    if excluded:
        world.exclude(tmp_path, folders=[day])
    prompts = _asked(monkeypatch, tmp_path)

    with world.opened_files() as opened:
        seen = _threads(capsys, "overview"), _threads(capsys, "overview", "--no-scan")
        rl(capsys, "mem", "harvest", ids[KEY], "--dry-run")
        queued = json.loads(rl(capsys, "harvests", "snapshot", "--json")[1])["items"]

    left = {KEPT} if excluded else {KEY, KEPT}
    assert (seen, bool(prompts), len(queued)) == ((left, left), not excluded, 0 if excluded else 1)
    assert [name for name in opened if rollout.name in name] == []


@pytest.mark.parametrize("excluded", [False, True])
def test_the_recovery_list_does_not_name_the_memory_of_an_excluded_session(
    excluded, memories, tmp_path, capsys
):
    rows = rl_json(capsys, "mem", "refresh")[1]["records"]
    [row] = [row for row in rows if row["sourceRef"] == KEY]
    guard = ("--if-fingerprint", row["fingerprint"], "--if-incarnation", row["incarnation"])
    assert rl(capsys, "mem", "delete", row["memoryId"], *guard)[0] == 0
    if excluded:
        world.exclude(tmp_path, sessions=[("codex", KEY)])

    listed = rl_json(capsys, "mem", "recovery")[1]["records"]

    assert len(listed) == (0 if excluded else 1)


def test_a_legacy_archive_is_not_moved_after_its_registry_was(tmp_path, capsys):
    path = add("codex", "s")
    rl(capsys, "session", "refresh")
    who = f"codex:{session_id('codex', 's')}"
    assert rl(capsys, "session", "archive", who)[0] == 0
    old = tmp_path / "old"
    old.mkdir()
    paths.archive_root().rename(old / "archive")
    world.exclude(tmp_path, folders=[path.parent])

    code, _out, err = rl(capsys, "data", "migrate", str(old))

    assert (code, (old / "archive").is_dir(), paths.archive_root().exists()) == (1, True, False)
    assert "belongs to an excluded session" in err


def test_a_setting_that_is_given_twice_is_not_read_as_none(tmp_path, capsys):
    path = add("codex", "s")
    target = world.exclude(tmp_path, sessions=[("codex", session_id("codex", "s"))])
    paths.config_path().write_text(f'{{"exclude_file": "{target}", "exclude_file": null}}')

    with world.opened_files() as opened:
        code, _out, err = rl(capsys, "session", "refresh")

    assert (code, str(path) in opened) == (1, False)
    assert "exclude_file appears twice" in err


@pytest.mark.parametrize("by", [None, "id", "path"])
@pytest.mark.parametrize("argv", [("prune", "--delete"), ("retention", "--apply", "--yes")])
def test_the_handoff_export_of_an_excluded_session_is_not_deleted(
    argv, by, tmp_path, capsys, monkeypatch
):
    path = add("codex", "s")
    rl(capsys, "session", "refresh")
    export = paths.ensure_handoffs_dir() / f"{session_id('codex', 's')}-20260101.md"
    export.write_text("private text")
    os.utime(export, (0, 0))
    world.set_config(archive_delete_after="30d")
    _exclude(tmp_path, by, "codex", "s", path)
    monkeypatch.setattr("builtins.input", lambda *_: "y")

    rl(capsys, *argv)

    assert export.exists() == (by is not None)


def test_a_status_line_is_captured_while_the_list_is_damaged(tmp_path, capsys, monkeypatch):
    world.exclude(tmp_path).write_text("{")
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"{}")))

    code, _out, err = rl(capsys, "usage", "capture", "antigravity", "--state-dir", str(tmp_path))

    assert (code, err) == (0, "")


@pytest.mark.parametrize("by", [None, "id", "path"])
@pytest.mark.parametrize(
    "argv", [("triage",), ("triage", "--no-scan", "--json"), ("inbox", "--json")]
)
def test_an_excluded_session_does_not_wait_for_a_decision(argv, by, tmp_path, capsys):
    path = add("claude-code", "hidden")
    add("claude-code", "open")
    rl(capsys, "session", "refresh")
    _exclude(tmp_path, by, "claude-code", "hidden", path)

    out = rl(capsys, *argv)[1]

    ids = [session_id("claude-code", name)[:8] in out for name in ("hidden", "open")]
    assert ids == [by is None, True]


def test_a_project_with_only_excluded_sessions_is_not_handed_over(tmp_path, capsys, monkeypatch):
    world.install_stub_agents(tmp_path / "bin", monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    add("codex", "hidden", cwd=str(project))
    rl(capsys, "session", "refresh")
    argv = ("handoff", "triage", "--project", str(project), "--agent", "claude", "--dry-run")
    assert rl(capsys, *argv)[0] == 0
    world.exclude(tmp_path, sessions=[("codex", session_id("codex", "hidden"))])

    code, _out, err = rl(capsys, *argv)

    assert code == 1
    assert "are waiting for triage" in err


@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize(("mark", "undo"), [("keep", "unkeep"), ("snooze", "wake")])
def test_a_mark_on_an_excluded_session_stays(mark, undo, excluded, tmp_path, capsys):
    add("codex", "s")
    rl(capsys, "session", "refresh")
    who = f"codex:{session_id('codex', 's')}"
    assert rl(capsys, "session", mark, who)[0] == 0
    marked = registry.load_registry(paths.default_registry())["threads"]
    if excluded:
        world.exclude(tmp_path, sessions=[("codex", session_id("codex", "s"))])

    code = rl(capsys, "session", undo, who)[0]

    now = registry.load_registry(paths.default_registry())["threads"]
    assert (code != 0, now == marked) == (excluded, excluded)


@pytest.mark.parametrize("agent", ["claude-code", "codex", "pi"])
def test_session_locate_hides_an_excluded_session_without_paths(agent, tmp_path, capsys):
    path = add(agent, "hidden")
    sid = session_id(agent, "hidden")
    world.exclude(tmp_path, sessions=[(agent, sid)])

    with world.opened_files() as opened:
        code, out, err = rl(capsys, "session", "locate", "--source", agent, sid, "--json")

    assert code == 0
    assert err == ""
    assert str(path) not in out and str(path) not in err
    assert str(path) not in opened
    assert json.loads(out) == {
        "version": 1,
        "kind": "session_location",
        "session": f"{agent}:{sid}",
        "state": "excluded",
        "archivedAt": None,
        "files": [],
    }
