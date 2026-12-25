"""Exclusions in commands that need a setting of their own: interrupted conversions,
checkpoints, Codex memories, forks, archived companions and an old analysis index."""

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ringleader import cli, exclusions, harvests, paths, registry
from ringleader.commands import conversion
from ringleader.memory_types import MemoryRef
from ringleader.models.base import ModelError
from tests.portability import test_claude_checkpoint as claude_checkpoint
from tests.portability import test_pi_checkpoint as checkpoint
from tests.portability.test_claude_checkpoint import world as claude_staged  # noqa: F401 -- a fixture
from tests.portability.test_cli import environment, invoke, output, seed  # noqa: F401 -- a fixture
from tests.portability.test_pi_checkpoint import world as staged  # noqa: F401 -- a fixture
from tests.portability.test_service import Crash

import cleanup_world as world
import memory_helpers
import test_rl_mem
from cleanup_world import add, rl, rl_json, session_id
from memory_helpers import KEY
from memory_helpers import OTHER as KEPT
from publish_worktree_helpers import git, queue, write_harvest
from test_publish_worktree import template  # noqa: F401 -- a fixture
from test_publish_worktree import world as repository  # noqa: F401 -- a fixture
from test_rl_mem import _guard, pinned_codex_cli  # noqa: F401 -- a fixture


def _asked(monkeypatch):
    """What each model call would have been given."""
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
    args = staged.args()
    if excluded:
        world.exclude(tmp_path, sessions=[("pi", checkpoint.SOURCE_ID)])

    with world.opened_files() as opened:
        code, _out, _err = rl(capsys, *args)

    read = any(name.endswith(staged.source.name) for name in opened)
    assert (code, read, bool(staged.child_paths())) == (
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
    prompts = _asked(monkeypatch)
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


@pytest.mark.parametrize("end", ["sessions", "folders"])
def test_a_fork_of_an_excluded_session_is_excluded_too(
    end,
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
    shutil.copy(path, paths.default_registry())
    named = {"sessions": [(row["source"], row["sessionId"])], "folders": [row["file"]]}
    world.exclude(tmp_path, **{end: named[end]})

    for thread in known:
        capsys.readouterr()
        with world.opened_files() as opened:
            code = cli.main(["data", "export", f"pi:{thread['sessionId']}"])
        assert (code, capsys.readouterr().out) == (1, "")
        assert [name for name in opened if thread["file"] in name] == []
        assert exclusions.current().covers(thread["file"])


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


@pytest.mark.parametrize("excluded", [False, True])
def test_a_companion_excluded_by_path_stays_closed_in_the_archive(excluded, tmp_path, capsys):
    side = add("claude-code", "s").with_suffix("") / "subagents" / "agent-a1.jsonl"
    rl(capsys, "session", "refresh")
    who = f"claude-code:{session_id('claude-code', 's')}"
    assert rl(capsys, "session", "archive", who)[0] == 0
    [row] = registry.load_registry(paths.default_registry())["archived"]
    moved = Path(row["archivePath"]).with_suffix("") / "subagents" / side.name
    assert moved.is_file()
    if excluded:
        world.exclude(tmp_path, folders=[side])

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
    prompts = _asked(monkeypatch)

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


HIDDEN_ID = "3f2a7c1e-5b7d-4e55-9d0a-6f1f0f6f2b11"


@pytest.mark.parametrize("excluded", [False, True])
def test_a_harvest_of_an_excluded_session_is_not_published(
    excluded,
    repository,  # noqa: F811
    tmp_path,
    capsys,
):
    hidden, other = write_harvest(HIDDEN_ID, "private text"), write_harvest("s2", "cache the token")
    if excluded:
        world.exclude(tmp_path, sessions=[("codex", HIDDEN_ID)])
    expected = {other.harvest_id} if excluded else {hidden.harvest_id, other.harvest_id}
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
    assert ("private text" in listed, code) == ((False, 1) if excluded else (True, 0))
    if excluded:
        assert "harvest of an excluded session" in err
        taken = repository.begin()["publication"]["harvests"]
        assert {item["harvestId"] for item in taken} == expected
        assert "private text" not in repository.bundle.read_text()
        assert queue() == {hidden.harvest_id, other.harvest_id}


@pytest.mark.parametrize("verb", ["commit", "prepare"])
def test_a_publication_begun_before_the_exclusion_makes_no_commit(
    verb,
    repository,  # noqa: F811
    tmp_path,
    capsys,
):
    item = write_harvest(HIDDEN_ID, "private text")
    receipt = repository.begin()["publication"]
    repository.edit()
    world.exclude(tmp_path, sessions=[("codex", HIDDEN_ID)])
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
