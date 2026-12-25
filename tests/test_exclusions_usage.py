"""Local usage with an exclusion list, for every agent that stores token counts."""

import json
import os
import shutil
from pathlib import Path

import pytest
from ringleader import paths

import cleanup_world as world
import devin_helpers
import test_usage_devin
import test_usage_opencode_pi as opencode
from cleanup_world import add, rl, rl_json, session_id

FILE_AGENTS = {"claude": "claude-code", "codex": "codex", "droid": "droid", "pi": "pi"}
BY_SOURCE = ("usage", "--since", "2026-01-01", "--by", "source")


def _append(path, *records):
    with path.open("a") as fh:
        fh.writelines(json.dumps(record) + "\n" for record in records)


def _with_tokens(agent, name, tokens, **where):
    path = add(FILE_AGENTS[agent], name, **where)
    at = "2026-09-01T10:00:00Z"
    if agent == "claude":
        usage = {"input_tokens": tokens, "output_tokens": 0}
        message = {"id": f"m-{name}", "model": "claude-opus-5-6", "usage": usage}
        row = {"type": "assistant", "timestamp": at, "requestId": f"r-{name}", "message": message}
        _append(path, row)
    elif agent == "codex":
        info = {"last_token_usage": {"input_tokens": tokens, "output_tokens": 0}}
        payload = {"type": "token_count", "info": info}
        _append(path, {"type": "event_msg", "timestamp": at, "payload": payload})
    elif agent == "droid":
        usage = {"inputTokens": tokens, "outputTokens": 0}
        path.with_suffix(".settings.json").write_text(json.dumps({"tokenUsage": usage}))
    else:
        usage = {"input": tokens, "output": 0}
        _append(path, {"type": "message", "timestamp": at, "message": {"usage": usage}})
    return path


@pytest.fixture
def store(tmp_path):
    """Per agent, 100 tokens in a session that stays and 7 in one to exclude."""
    files = {}
    for agent in FILE_AGENTS:
        files[agent, "open"] = _with_tokens(agent, "open", 100)
        files[agent, "hidden"] = _with_tokens(agent, "hidden", 7, cwd="/work/hidden")
    data = Path(os.environ["XDG_DATA_HOME"])
    (data / "opencode").mkdir(parents=True, exist_ok=True)
    db = opencode._oc_db(data / "opencode")
    opencode._oc_session(db, "ses_open", tokens=(100, 0, 0, 0, 0))
    opencode._oc_session(db, "ses_hidden", tokens=(7, 0, 0, 0, 0))
    devin = devin_helpers.create(data / "devin" / "cli" / "sessions.db")
    for name, tokens in (("open", 100), ("hidden", 7)):
        answer = test_usage_devin._answer(f"r-{name}", tokens, 0, created_at="2026-09-01T10:00:00Z")
        devin_helpers.add_session(devin, name, head=devin_helpers.add_chain(devin, name, [answer]))
    return files


HIDDEN = [
    *((agent, session_id(agent, "hidden")) for agent in FILE_AGENTS.values()),
    ("opencode", "ses_hidden"),
    ("devin", "hidden"),
]


def _tokens(doc):
    return {row["key"]: row["tokens"] for row in doc["rows"]}


@pytest.mark.parametrize("spelled", [str, str.upper])
def test_totals_follow_the_list_although_earlier_runs_saved_their_figures(
    spelled, store, tmp_path, capsys
):
    everything = rl_json(capsys, *BY_SOURCE)
    assert set(_tokens(everything[1]).values()) == {107}
    assert len(everything[1]["rows"]) == len(HIDDEN)
    world.exclude(tmp_path, sessions=[(agent, spelled(sid)) for agent, sid in HIDDEN])

    with world.opened_files() as opened:
        first, second = rl_json(capsys, *BY_SOURCE), rl_json(capsys, *BY_SOURCE)

    code, doc = first
    assert code == 0
    assert set(_tokens(doc).values()) == {100}
    assert doc["excluded_sessions"] == len(HIDDEN)
    assert second == first
    hidden = [str(path) for (_agent, kind), path in store.items() if kind == "hidden"]
    assert [path for path in hidden if any(path in name for name in opened)] == []

    world.set_config(exclude_file=None)
    assert rl_json(capsys, *BY_SOURCE) == everything


def test_one_agent_counts_only_its_own_excluded_sessions(store, tmp_path, capsys):
    world.exclude(tmp_path, sessions=HIDDEN)

    _code, doc = rl_json(capsys, *BY_SOURCE, "--source", "codex")
    text = rl(capsys, *BY_SOURCE, "--source", "codex")[1]

    assert (_tokens(doc), doc["excluded_sessions"]) == ({"codex": 100}, 1)
    assert "without 1 excluded sessions" in text


def test_the_json_is_unchanged_without_a_list(store, capsys):
    _code, doc = rl_json(capsys, *BY_SOURCE)

    assert doc.keys() == {
        "version", "kind", "since", "until", "sources", "total_tokens", "total_cost",
        "cost_partial", "by", "per_day", "rows",
    }  # fmt: skip


def test_another_home_is_counted_with_its_excluded_sessions(store, tmp_path, capsys):
    home = tmp_path / "second"
    shutil.copytree(os.environ["SESSION_TRACKER_PROJECTS_DIR"], home / "projects")
    world.exclude(tmp_path, sessions=HIDDEN)

    code, doc = rl_json(capsys, *BY_SOURCE, "--source", "claude", "--home", f"claude:other={home}")

    assert code == 0
    assert doc["homes"] == ["default", "other"]
    assert doc["excluded_sessions"] == 1


@pytest.mark.parametrize("listed", [False, True])
def test_saved_limits_are_the_same_with_a_list(listed, store, tmp_path, capsys):
    before = rl(capsys, "usage", "limits", "--json")
    if listed:
        world.exclude(tmp_path, sessions=HIDDEN)

    assert rl(capsys, "usage", "limits", "--json") == before
    assert before[0] == 0


def test_figures_from_another_machine_leave_excluded_sessions_out(store, tmp_path, capsys):
    exported = tmp_path / "exports"
    exported.mkdir()
    assert rl(capsys, "usage", "export", "--out", str(exported / "a.json"))[0] == 0
    world.exclude(tmp_path, sessions=HIDDEN)

    _code, doc = rl_json(capsys, *BY_SOURCE, "--merge", str(exported))

    assert set(_tokens(doc).values()) == {100}


@pytest.mark.parametrize("name", ["opencode", "devin"])
def test_a_database_under_an_excluded_path_is_not_opened(name, store, tmp_path, capsys):
    folder = Path(os.environ["XDG_DATA_HOME"]) / name
    world.exclude(tmp_path, folders=[folder])

    with world.opened_files() as opened:
        _code, doc = rl_json(capsys, *BY_SOURCE)
        rl(capsys, "session", "refresh")

    assert name not in _tokens(doc)
    assert [p for p in opened if str(folder) in p] == []
    assert name not in {
        row["source"] for row in json.loads(paths.default_registry().read_text())["threads"]
    }
