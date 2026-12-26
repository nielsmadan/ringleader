"""Exclusion propagation across checkpoint forks, multiple homes, and source parents."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ringleader import cli, exclusions, paths, prune, registry
from ringleader.commands import conversion as conversion_cmd
from ringleader.commands import retention as retention_cmd
from ringleader.portability import (
    checkpoint,
    codex_checkpoint,
    native,
    private,
    snapshot,
)
from ringleader.portability.capabilities import RunRequest, RunResult
from ringleader.portability.operations import OperationStore
from tests.portability import test_claude_checkpoint as claude_cp
from tests.portability import test_codex_checkpoint as codex_cp
from tests.portability import test_pi_checkpoint as pi_cp
from tests.portability.test_claude_checkpoint import world as claude_world  # noqa: F401
from tests.portability.test_cli import environment, invoke, seed  # noqa: F401
from tests.portability.test_codex import initialized as codex_initialized
from tests.portability.test_codex_checkpoint import world as codex_world  # noqa: F401
from tests.portability.test_pi_checkpoint import world as pi_world  # noqa: F401
from tests.portability.test_service import Crash

import cleanup_world as world
from cleanup_world import rl, rl_json

PARENT_UUID = "11111111-1111-4111-8111-111111111111"
OTHER_UUID = "22222222-2222-4222-8222-222222222222"
_REAL_WHICH = shutil.which
OP_1 = "1" * 32
OP_2 = "2" * 32
OP_3 = "3" * 32


@dataclass(frozen=True)
class AgentFixture:
    agent: str
    source_id: str
    world: Any

    def make_home(self, path: Path) -> Path:
        if self.agent == "codex":
            return codex_initialized(path).store
        path.mkdir(parents=True, exist_ok=True)
        return path

    def children_in(self, home: Path) -> list[Path]:
        if self.agent == "claude-code":
            return sorted(home.glob("projects/*/*.jsonl"))
        return sorted((home / "sessions").rglob("*.jsonl"))

    def argv(self, **overrides: str) -> list[str]:
        return pi_cp._argv("fork-checkpoint", self.world.flags(**overrides))

    def seal_fork_copy(self, transcript: Path) -> None:
        raw = transcript.read_bytes()
        if self.agent == "claude-code":
            rows = native.records(raw)
            while rows and rows[-1].get("type") != "assistant":
                rows.pop()
            self.world.seal(native.jsonl(rows))
        elif self.agent == "pi":
            rows = native.records(raw)
            while rows and rows[-1].get("type") != "message":
                rows.pop()
            self.world.seal(native.jsonl(rows))
        else:
            self.world.seal(raw)

    def set_home_env(self, monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
        if self.agent == "claude-code":
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
            monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(home / "projects"))
        elif self.agent == "codex":
            monkeypatch.setenv("CODEX_HOME", str(home))
            monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home / "sessions"))
        else:
            monkeypatch.setenv("PI_CODING_AGENT_DIR", str(home))
            monkeypatch.setenv("PI_SESSIONS_DIR", str(home / "sessions"))


@pytest.fixture(params=["claude-code", "codex", "pi"])
def agent_fixture(request: pytest.FixtureRequest) -> AgentFixture:
    agent: str = request.param
    if agent == "claude-code":
        return AgentFixture(agent, claude_cp.SOURCE_ID, request.getfixturevalue("claude_world"))
    if agent == "codex":
        return AgentFixture(agent, codex_cp.SOURCE_ID, request.getfixturevalue("codex_world"))
    return AgentFixture(agent, pi_cp.SOURCE_ID, request.getfixturevalue("pi_world"))


def _fork_argv(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any], str]:
    code, out, err = rl(capsys, *argv)
    return code, json.loads(out), err


def _fork(
    capsys: pytest.CaptureFixture[str], af: AgentFixture, **overrides: str
) -> tuple[int, dict[str, Any], str]:
    return _fork_argv(capsys, af.argv(**overrides))


def _check(capsys: pytest.CaptureFixture[str], ref: str, *extra: str) -> tuple[int, dict[str, Any]]:
    return rl_json(capsys, "data", "exclusions", "--check", ref, *extra)


def _with_in_agent_parent(agent: str, data: bytes, parent_id: str, parent_path: str) -> bytes:
    rows = native.records(data)
    if agent == "claude-code":
        rows[0] = {**rows[0], "forkedFrom": {"sessionId": parent_id}}
    elif agent == "codex":
        headers = [row["payload"] for row in rows if row["type"] == "session_meta"]
        headers[-1]["forked_from_id"] = parent_id
    else:
        rows[0] = {**rows[0], "parentSession": parent_path}
    return native.jsonl(rows)


def _stub_pinned_pi_converter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_pi = tmp_path / "stub-bin" / "pi"
    fake_pi.parent.mkdir(parents=True, exist_ok=True)
    fake_pi.write_text("#!/bin/sh\necho 0.87.1\n", encoding="utf-8")
    fake_pi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_pi.parent}:{Path('/usr/bin')}")
    pi_target = tmp_path / "pi-target"
    (pi_target / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_target))
    monkeypatch.setenv("PI_SESSIONS_DIR", str(pi_target / "sessions"))

    class _PiProbe:
        def run(self, request: RunRequest) -> RunResult:
            return RunResult(0, b"0.87.1\n", b"")

    monkeypatch.setattr(conversion_cmd, "ProbeRunner", _PiProbe)


def _assert_downstream_commands(
    capsys: pytest.CaptureFixture[str],
    agent: str,
    fork_id: str,
    fork_path: Path,
    tmp_path: Path,
    *,
    excluded: bool,
) -> None:
    search_code, search_doc = rl_json(capsys, "session", "search", "Fork")
    assert search_code == 0
    found_ids = {row["session_id"] for row in search_doc["matches"]}
    assert (fork_id in found_ids) == (not excluded)

    usage_code, usage_doc = rl_json(capsys, "usage", "local", "--all")
    assert usage_code == 0
    if excluded:
        assert usage_doc.get("excluded_sessions", 0) >= 1
    else:
        assert usage_doc.get("excluded_sessions", 0) == 0

    world.set_presence()
    old_ts = (datetime.now(UTC) - timedelta(days=3)).timestamp()
    os.utime(fork_path, (old_ts, old_ts))
    allowed = world.allow(tmp_path, (agent, fork_id))
    with world.opened_files() as opened:
        cleanup_code, cleanup_out, cleanup_err = rl(
            capsys, "cleanup", "read", f"{agent}:{fork_id}", "--sessions", str(allowed)
        )
    if excluded:
        assert cleanup_code != 0
        assert str(fork_path) not in opened
    else:
        assert cleanup_code == 0, cleanup_out + cleanup_err
        assert cleanup_out


# ---------------------------------------------------------------------------
# 1. Observed case for all three agents (same home and second home) + controls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize("same_home", [True, False])
def test_fork_into_same_or_second_home_excluded_after_source_listed(
    agent_fixture: AgentFixture,
    same_home: bool,
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_home = agent_fixture.world.destination
    second_home = first_home if same_home else agent_fixture.make_home(tmp_path / "second-home")
    third_home = first_home if same_home else agent_fixture.make_home(tmp_path / "third-home")
    source_id = agent_fixture.source_id
    if agent_fixture.agent == "codex":
        agent_fixture.world.seal(codex_cp.PLAIN.read_bytes())
        source_id = codex_cp.PLAIN_ID

    code, first, err = _fork(
        capsys,
        agent_fixture,
        source_id=source_id,
        destination_home=str(second_home),
        operation_id=OP_1,
    )
    assert (code, first["status"], err) == (0, "created", "")
    fork_id = first["session_id"]
    fork_path = Path(first["native_path"])
    assert fork_path.is_file()

    exe = str(agent_fixture.world.executable)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, path=None: (
            exe if name in ("claude", "codex", "pi") else _REAL_WHICH(name, path=path)
        ),
    )
    agent_fixture.set_home_env(monkeypatch, second_home)
    assert rl(capsys, "session", "refresh")[0] == 0

    if excluded:
        world.exclude(tmp_path, sessions=[(agent_fixture.agent, source_id)])

    check_code, check_doc = _check(capsys, f"{agent_fixture.agent}:{fork_id}")
    assert (check_code, check_doc["excluded"]) == (0, excluded)

    agent_fixture.seal_fork_copy(fork_path)
    fork_argv = agent_fixture.argv(
        source_id=fork_id,
        destination_home=str(third_home),
        operation_id=OP_2,
    )
    with world.opened_files() as opened:
        fork_code, fork_doc, fork_err = _fork_argv(capsys, fork_argv)
    if excluded:
        assert fork_code == 1
        assert (fork_doc["status"], fork_doc["error"]["code"]) == ("refused", "excluded_session")
        assert source_id not in json.dumps(fork_doc) + fork_err
        assert not any(Path(name).name == agent_fixture.world.source.name for name in opened)
        assert len(agent_fixture.children_in(third_home)) == (1 if same_home else 0)
    else:
        assert (fork_code, fork_doc["status"]) == (0, "created")
        assert any(Path(name).name == agent_fixture.world.source.name for name in opened)
        assert len(agent_fixture.children_in(third_home)) == (2 if same_home else 1)

    with monkeypatch.context() as conv_patch:
        _stub_pinned_pi_converter(conv_patch, tmp_path)
        with world.opened_files() as opened:
            conv_code, conv_out, conv_err = rl(
                capsys,
                "session",
                "convert",
                f"{agent_fixture.agent}:{fork_id}",
                "--to",
                "pi",
                "--dry-run",
            )
    if excluded:
        assert conv_code == 1
        assert "excluded" in (conv_out + conv_err).lower()
        assert str(fork_path) not in opened
    else:
        assert conv_code == 0, conv_out + conv_err

    _assert_downstream_commands(
        capsys, agent_fixture.agent, fork_id, fork_path, tmp_path, excluded=excluded
    )


# ---------------------------------------------------------------------------
# 2. Fork of a fork across three homes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("excluded", [False, True])
def test_fork_of_a_fork_across_three_homes(
    agent_fixture: AgentFixture,
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_2 = agent_fixture.make_home(tmp_path / "home-2")
    home_3 = agent_fixture.make_home(tmp_path / "home-3")
    home_4 = agent_fixture.make_home(tmp_path / "home-4")

    c1, fork_1, _ = _fork(capsys, agent_fixture, destination_home=str(home_2), operation_id=OP_1)
    assert (c1, fork_1["status"]) == (0, "created")

    agent_fixture.seal_fork_copy(Path(fork_1["native_path"]))
    c2, fork_2, _ = _fork(
        capsys,
        agent_fixture,
        source_id=fork_1["session_id"],
        destination_home=str(home_3),
        operation_id=OP_2,
    )
    assert (c2, fork_2["status"]) == (0, "created")

    if excluded:
        world.exclude(tmp_path, sessions=[(agent_fixture.agent, agent_fixture.source_id)])

    check_code, check_doc = _check(capsys, f"{agent_fixture.agent}:{fork_2['session_id']}")
    assert (check_code, check_doc["excluded"]) == (0, excluded)

    agent_fixture.seal_fork_copy(Path(fork_2["native_path"]))
    argv_3 = agent_fixture.argv(
        source_id=fork_2["session_id"],
        destination_home=str(home_4),
        operation_id=OP_3,
    )
    with world.opened_files() as opened:
        c3, fork_3, err_3 = _fork_argv(capsys, argv_3)
    if excluded:
        assert c3 == 1
        assert (fork_3["status"], fork_3["error"]["code"]) == ("refused", "excluded_session")
        assert agent_fixture.source_id not in json.dumps(fork_3) + err_3
        assert fork_1["session_id"] not in json.dumps(fork_3) + err_3
        assert not any(Path(name).name == agent_fixture.world.source.name for name in opened)
        assert agent_fixture.children_in(home_4) == []
    else:
        assert (c3, fork_3["status"]) == (0, "created")
        assert any(Path(name).name == agent_fixture.world.source.name for name in opened)
        assert len(agent_fixture.children_in(home_4)) == 1


# ---------------------------------------------------------------------------
# 3. Parent named by source inside agent, listed later (checkpoint + ordinary)
#    Also verifies downward-only propagation: P listed -> C and F excluded;
#    C listed -> F excluded, P NOT excluded.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("excluded", [False, True])
def test_checkpoint_fork_records_source_parent_listed_later(
    agent_fixture: AgentFixture,
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent_path = f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"
    raw = agent_fixture.world.source.read_bytes()
    agent_fixture.world.seal(
        _with_in_agent_parent(agent_fixture.agent, raw, PARENT_UUID, parent_path)
    )
    home_2 = agent_fixture.make_home(tmp_path / "home-2")
    home_3 = agent_fixture.make_home(tmp_path / "home-3")

    # Fork C -> F BEFORE P is listed (no exclusion list active at all)
    c1, first, _ = _fork(capsys, agent_fixture, destination_home=str(home_2), operation_id=OP_1)
    assert (c1, first["status"]) == (0, "created")
    fork_id = first["session_id"]
    fork_path = Path(first["native_path"])

    # No extra parent field written into the published native session file
    assert PARENT_UUID not in fork_path.read_text(encoding="utf-8")

    # List P later
    if excluded:
        world.exclude(tmp_path, sessions=[(agent_fixture.agent, PARENT_UUID)])

    # Both F and C (the source that named P) are excluded without opening any transcript
    with world.opened_files() as opened:
        check_f_code, check_f_doc = _check(capsys, f"{agent_fixture.agent}:{fork_id}")
        check_c_code, check_c_doc = _check(
            capsys, f"{agent_fixture.agent}:{agent_fixture.source_id}"
        )
    assert (check_f_code, check_f_doc["excluded"]) == (0, excluded)
    assert (check_c_code, check_c_doc["excluded"]) == (0, excluded)
    assert str(fork_path) not in opened
    assert str(agent_fixture.world.source) not in opened

    agent_fixture.seal_fork_copy(fork_path)
    argv_2 = agent_fixture.argv(
        source_id=fork_id,
        destination_home=str(home_3),
        operation_id=OP_2,
    )
    with world.opened_files() as opened:
        c2, second, err_2 = _fork_argv(capsys, argv_2)
    if excluded:
        assert c2 == 1
        assert (second["status"], second["error"]["code"]) == ("refused", "excluded_session")
        assert PARENT_UUID not in json.dumps(second) + err_2
        assert not any(Path(name).name == agent_fixture.world.source.name for name in opened)
        assert agent_fixture.children_in(home_3) == []
    else:
        assert (c2, second["status"]) == (0, "created")
        assert any(Path(name).name == agent_fixture.world.source.name for name in opened)
        assert len(agent_fixture.children_in(home_3)) == 1

    # Listing C only excludes downwards (F), never upwards (P)
    world.exclude(tmp_path, sessions=[(agent_fixture.agent, agent_fixture.source_id)])
    assert _check(capsys, f"{agent_fixture.agent}:{fork_id}")[1]["excluded"] is True
    assert _check(capsys, f"{agent_fixture.agent}:{PARENT_UUID}")[1]["excluded"] is False


@pytest.mark.parametrize("excluded", [False, True])
def test_pi_checkpoint_fork_parent_excluded_by_path_only_later(
    pi_world: Any,  # noqa: F811
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent_dir = "/gone/private-folder"
    parent_path = f"{parent_dir}/custom-session-without-uuid.jsonl"
    af = AgentFixture("pi", pi_cp.SOURCE_ID, pi_world)
    rows = native.records(pi_world.source.read_bytes())
    rows[0] = {**rows[0], "parentSession": parent_path}
    pi_world.seal(native.jsonl(rows))

    home_2 = af.make_home(tmp_path / "home-2")
    c1, first, _ = _fork(capsys, af, destination_home=str(home_2), operation_id=OP_1)
    assert (c1, first["status"]) == (0, "created")

    if excluded:
        world.exclude(tmp_path, folders=[parent_dir])

    assert _check(capsys, f"pi:{first['session_id']}") == (
        0,
        {
            "version": 1,
            "kind": "session_exclusion_check",
            "session": f"pi:{first['session_id']}",
            "excluded": excluded,
        },
    )
    assert _check(capsys, f"pi:{pi_cp.SOURCE_ID}")[1]["excluded"] is excluded


@pytest.mark.parametrize("excluded", [False, True])
def test_ordinary_conversion_records_source_parent_listed_later(
    environment: Path,  # noqa: F811
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reg_path, reg = seed(environment)
    [row] = reg["threads"]
    src = Path(row["file"])
    parent_path = f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"
    rows = native.records(src.read_bytes())
    rows[0] = {**rows[0], "parentSession": parent_path}
    src.write_bytes(native.jsonl(rows))

    # Ordinary fork C -> F before P is listed
    assert invoke(reg_path, "session", "fork", row["sessionId"]) == 0
    capsys.readouterr()
    [fork] = [
        t for t in registry.load_registry(reg_path)["threads"] if t["sessionId"] != row["sessionId"]
    ]
    assert PARENT_UUID not in Path(fork["file"]).read_text(encoding="utf-8")

    if excluded:
        world.exclude(tmp_path, sessions=[("pi", PARENT_UUID)])

    check_f_code, check_f_doc = _check(
        capsys, f"pi:{fork['sessionId']}", "--registry", str(reg_path)
    )
    check_c_code, check_c_doc = _check(
        capsys, f"pi:{row['sessionId']}", "--registry", str(reg_path)
    )
    assert (check_f_code, check_f_doc["excluded"]) == (0, excluded)
    assert (check_c_code, check_c_doc["excluded"]) == (0, excluded)

    code = invoke(reg_path, "session", "fork", f"pi:{fork['sessionId']}")
    out = capsys.readouterr()
    if excluded:
        assert code == 1
        assert "excluded" in (out.out + out.err).lower()
        assert PARENT_UUID not in out.out + out.err
    else:
        assert code == 0


def test_unreadable_parent_without_exclusion_list_marks_incomplete_and_does_not_exclude_later(
    claude_world: Any,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    rows = native.records(claude_world.source.read_bytes())
    rows[0] = {**rows[0], "forkedFrom": 123}
    claude_world.seal(native.jsonl(rows))

    code, first, err = _fork(capsys, af, operation_id=OP_1)
    assert (code, first["status"], err) == (0, "created", "")
    entry = registry.load_registry(paths.default_registry())["conversionLineage"][OP_1]
    assert entry.get("sourceParentsIncomplete") is True

    # Adding an unrelated session to the exclusion list later does NOT exclude F
    world.exclude(tmp_path, sessions=[("claude-code", OTHER_UUID)])
    assert _check(capsys, f"claude-code:{first['session_id']}")[1]["excluded"] is False


# ---------------------------------------------------------------------------
# 4. Interrupted publication, retry, and discard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "point", ["after:lineage:action", "after:file:0:action", "before:registry:action"]
)
def test_interrupted_publication_and_retry_records_lineage_once(
    claude_world: Any,  # noqa: F811
    point: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)

    def crash(_service: Any, name: str, _operation: Any) -> None:
        if name == point:
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(private.PrivateConversionService, "_point", crash)
        with pytest.raises(Crash):
            cli.main(af.argv(operation_id=OP_1))

    # Lineage is already in default_registry() once before any visible file exists
    default_reg = registry.load_registry(paths.default_registry())
    assert list(default_reg.get("conversionLineage", {}).keys()) == [OP_1]

    # Retry finishes cleanly and records lineage once (no second session)
    code, retried, err = _fork(capsys, af, operation_id=OP_1)
    assert (code, retried["status"], err) == (0, "already_created", "")
    assert len(claude_world.children()) == 1

    default_reg_after = registry.load_registry(paths.default_registry())
    assert list(default_reg_after.get("conversionLineage", {}).keys()) == [OP_1]
    assert default_reg_after["threads"] == []


def test_interrupted_visible_publication_then_exclude_and_discard_keeps_lineage(
    claude_world: Any,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)

    def crash(_service: Any, name: str, _operation: Any) -> None:
        if name == "after:file:0:action":
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(private.PrivateConversionService, "_point", crash)
        with pytest.raises(Crash):
            cli.main(af.argv(operation_id=OP_1))

    # File is already visible in destination
    [visible_child] = claude_world.children()

    # Now exclude source S BEFORE discarding
    world.exclude(tmp_path, sessions=[("claude-code", claude_cp.SOURCE_ID)])

    # Discard must still work for an excluded session and report the visible session
    discard_argv = pi_cp._argv(
        "fork-checkpoint-discard",
        {"operations": str(claude_world.journal), "operation_id": OP_1},
    )
    d_code, d_out, d_err = rl(capsys, *discard_argv)
    d_doc = json.loads(d_out)
    assert (d_code, d_doc["status"], d_err) == (0, "discarded", "")
    assert d_doc["native_path"] == str(visible_child)
    fork_id = d_doc["session_id"]
    assert fork_id is not None

    # Lineage was recorded once, so the kept visible session is covered by exclusion
    default_reg = registry.load_registry(paths.default_registry())
    assert list(default_reg.get("conversionLineage", {}).keys()) == [OP_1]
    assert _check(capsys, f"claude-code:{fork_id}")[1]["excluded"] is True

    af.seal_fork_copy(visible_child)
    f_code, f_doc, _ = _fork(
        capsys,
        af,
        source_id=fork_id,
        destination_home=str(af.make_home(tmp_path / "other")),
        operation_id=OP_2,
    )
    assert (f_code, f_doc["status"], f_doc["error"]["code"]) == (1, "refused", "excluded_session")


# ---------------------------------------------------------------------------
# 5. Unwritable or busy default registry: no session without lineage, no second session
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure_mode", ["readonly_dir", "corrupt_registry"])
def test_unwritable_default_registry_publishes_no_session_and_retry_creates_one(
    codex_world: Any,  # noqa: F811
    failure_mode: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("codex", codex_cp.SOURCE_ID, codex_world)
    default_reg = paths.default_registry()
    default_reg.parent.mkdir(parents=True, exist_ok=True)

    if failure_mode == "readonly_dir":
        default_reg.parent.chmod(stat.S_IRUSR | stat.S_IXUSR)
    else:
        default_reg.write_text("{corrupt json", encoding="utf-8")

    try:
        c1, d1, _ = _fork(capsys, af, operation_id=OP_1)
        assert (c1, d1["status"], d1["error"]["code"]) == (1, "refused", "publication_failed")
        assert codex_world.seen() == ([], [], [])
        assert codex_world.private() == []

        c2, d2, _ = _fork(capsys, af, operation_id=OP_1)
        assert (c2, d2["status"], d2["error"]["code"]) == (1, "refused", "publication_failed")
        assert codex_world.seen() == ([], [], [])
    finally:
        default_reg.parent.chmod(0o700)
        if failure_mode == "corrupt_registry":
            default_reg.unlink(missing_ok=True)

    c3, d3, err3 = _fork(capsys, af, operation_id=OP_1)
    assert (c3, d3["status"], err3) == (0, "already_created", "")
    assert len(codex_world.children()) == 1
    assert len(codex_world.threads()) == 1
    assert len(codex_world.index_names()) == 1
    assert OperationStore(codex_world.journal).load(OP_1).state == "complete"
    stored = registry.load_registry(default_reg)
    assert list(stored.get("conversionLineage", {}).keys()) == [OP_1]
    assert stored["threads"] == []


@contextmanager
def _hold_lock_in_other_process(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    script = (
        "import fcntl, sys\n"
        "f = open(sys.argv[1], 'a+b')\n"
        "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
        "sys.stdout.write('LOCKED\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline().strip() == "LOCKED"
            yield
        finally:
            if proc.stdin is not None:
                proc.stdin.write("\n")
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=5)


def test_busy_default_registry_refuses_with_registry_busy_and_discard_does_not_wait(
    claude_world: Any,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    monkeypatch.setattr(checkpoint, "LINEAGE_LOCK_TIMEOUT", 0.1)
    lock_path = paths.default_registry().resolve().with_name("registry.json.lock")

    with _hold_lock_in_other_process(lock_path):
        c1, d1, _ = _fork(capsys, af, operation_id=OP_1)
        assert (c1, d1["status"], d1["error"]["code"]) == (1, "refused", "registry_busy")
        assert claude_world.children() == []
        assert claude_world.private() == []
        assert (claude_world.journal / OP_1 / "artifacts.json").is_file()

        # Discard must not wait on the default registry lock and must delete the private copy
        discard_argv = pi_cp._argv(
            "fork-checkpoint-discard",
            {"operations": str(claude_world.journal), "operation_id": OP_1},
        )
        d_code, d_out, d_err = rl(capsys, *discard_argv)
        d_doc = json.loads(d_out)
        assert (d_code, d_doc["status"], d_err) == (0, "discarded", "")
        assert not (claude_world.journal / OP_1 / "artifacts.json").exists()

        # Start another operation while busy, then retry once lock releases: creates one session
        c2, d2, _ = _fork(capsys, af, operation_id=OP_2)
        assert (c2, d2["status"], d2["error"]["code"]) == (1, "refused", "registry_busy")
        assert claude_world.children() == []

    c3, d3, err3 = _fork(capsys, af, operation_id=OP_2)
    assert (c3, d3["status"], err3) == (0, "already_created", "")
    assert len(claude_world.children()) == 1
    assert list(registry.load_registry(paths.default_registry())["conversionLineage"].keys()) == [
        OP_2
    ]


def test_unwritable_default_registry_then_discard_leaves_no_session(
    pi_world: Any,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("pi", pi_cp.SOURCE_ID, pi_world)
    default_reg = paths.default_registry()
    default_reg.parent.mkdir(parents=True, exist_ok=True)
    default_reg.write_text("{corrupt json", encoding="utf-8")

    try:
        c1, d1, _ = _fork(capsys, af, operation_id=OP_1)
        assert (c1, d1["status"], d1["error"]["code"]) == (1, "refused", "publication_failed")
        assert pi_world.children() == []
    finally:
        default_reg.unlink(missing_ok=True)

    discard_argv = pi_cp._argv(
        "fork-checkpoint-discard",
        {"operations": str(pi_world.journal), "operation_id": OP_1},
    )
    d_code, d_out, _ = rl(capsys, *discard_argv)
    d_doc = json.loads(d_out)
    assert (d_code, d_doc["status"], d_doc["session_id"], d_doc["native_path"]) == (
        0,
        "discarded",
        None,
        None,
    )
    assert pi_world.children() == []

    c2, d2, _ = _fork(capsys, af, operation_id=OP_1)
    assert (c2, d2["status"], d2["error"]["code"]) == (1, "refused", "operation_discarded")
    assert pi_world.children() == []


# ---------------------------------------------------------------------------
# 6. Pre-existing forks (only in <home>/.ringleader-checkpoints/registry.json),
#    missing vs damaged checkpoint registries, and codex _check_rows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize("via", ["default_home", "usage_home"])
def test_pre_existing_fork_in_known_home_covered_without_default_registry_entry(
    agent_fixture: AgentFixture,
    via: str,
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_2 = agent_fixture.make_home(tmp_path / "known-home")
    c1, first, _ = _fork(capsys, agent_fixture, destination_home=str(home_2), operation_id=OP_1)
    assert (c1, first["status"]) == (0, "created")
    fork_id = first["session_id"]

    # Simulate a fork created before this change: wipe default_registry(), keep old checkpoint registry
    paths.default_registry().unlink(missing_ok=True)
    assert (home_2 / ".ringleader-checkpoints" / "registry.json").is_file()

    if via == "default_home":
        agent_fixture.set_home_env(monkeypatch, home_2)
    else:
        source_name = "claude" if agent_fixture.agent == "claude-code" else agent_fixture.agent
        world.set_config(usage_homes={"second": {source_name: str(home_2)}})

    if excluded:
        world.exclude(tmp_path, sessions=[(agent_fixture.agent, agent_fixture.source_id)])

    with world.opened_files() as opened:
        check_code, check_doc = _check(capsys, f"{agent_fixture.agent}:{fork_id}")
    assert (check_code, check_doc["excluded"]) == (0, excluded)
    assert first["native_path"] not in opened

    agent_fixture.seal_fork_copy(Path(first["native_path"]))
    home_3 = agent_fixture.make_home(tmp_path / "home-3")
    argv_2 = agent_fixture.argv(
        source_id=fork_id,
        destination_home=str(home_3),
        operation_id=OP_2,
    )
    with world.opened_files() as opened:
        f_code, f_doc, _ = _fork_argv(capsys, argv_2)
    if excluded:
        assert (f_code, f_doc["status"], f_doc["error"]["code"]) == (
            1,
            "refused",
            "excluded_session",
        )
        assert not any(Path(name).name == agent_fixture.world.source.name for name in opened)
    else:
        assert (f_code, f_doc["status"]) == (0, "created")
        assert any(Path(name).name == agent_fixture.world.source.name for name in opened)


def test_missing_configured_usage_home_allowed_but_damaged_checkpoint_registry_named(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_home = tmp_path / "does-not-exist"
    world.set_config(usage_homes={"missing": {"codex": str(missing_home)}})
    world.exclude(tmp_path, sessions=[("codex", PARENT_UUID)])

    # Non-existent configured home must not stop commands
    code, doc = _check(capsys, f"codex:{OTHER_UUID}")
    assert (code, doc["excluded"]) == (0, False)

    # Damaged checkpoint registry beside a configured home must stop commands and name that file
    damaged_home = tmp_path / "damaged-home"
    bad_reg = damaged_home / ".ringleader-checkpoints" / "registry.json"
    bad_reg.parent.mkdir(parents=True)
    bad_reg.write_text("{corrupt", encoding="utf-8")
    world.set_config(usage_homes={"broken": {"codex": str(damaged_home)}})
    world.exclude(tmp_path, sessions=[("codex", PARENT_UUID)])

    code, out, err = rl(capsys, "data", "exclusions", "--check", f"codex:{OTHER_UUID}")
    assert code == 1
    assert out == ""
    assert str(bad_reg.resolve()) in err
    assert "Fix or remove" in err


@pytest.mark.parametrize("excluded", [False, True])
def test_codex_check_rows_consults_destination_checkpoint_registry(
    codex_world: Any,  # noqa: F811
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("codex", codex_cp.SOURCE_ID, codex_world)
    c1, first, _ = _fork(capsys, af, operation_id=OP_1)
    assert (c1, first["status"]) == (0, "created")
    fork_id = first["session_id"]
    cp_reg = paths.checkpoint_registry(codex_world.destination)

    # Remove from default_registry() so ONLY destination/.ringleader-checkpoints/registry.json knows S -> F
    paths.default_registry().unlink(missing_ok=True)
    if excluded:
        world.exclude(tmp_path, sessions=[("codex", codex_cp.SOURCE_ID)])

    rows = codex_cp._rows()
    next(r for r in rows if "thread_id" in r["payload"])["payload"]["thread_id"] = fork_id
    other_id = "01a2b1fb-0000-7000-8000-000000000099"
    for row in rows:
        if row["type"] == "session_meta":
            row["payload"]["id"] = other_id
            row["payload"]["session_id"] = other_id
            if row["payload"].get("history_base"):
                row["payload"]["history_base"]["thread_id"] = other_id
        elif (
            isinstance(row["payload"], dict)
            and row["payload"].get("thread_id") == codex_cp.SOURCE_ID
        ):
            row["payload"]["thread_id"] = other_id

    # Direct check of codex_checkpoint._check_rows with the destination checkpoint registry
    if excluded:
        with pytest.raises(exclusions.SessionExcluded) as exc_info:
            codex_checkpoint._check_rows(rows, registry=cp_reg)
        assert codex_cp.SOURCE_ID not in str(exc_info.value)
        assert fork_id not in str(exc_info.value)
    else:
        codex_checkpoint._check_rows(rows, registry=cp_reg)

    codex_world.seal(rows)
    c2, d2, err2 = _fork(capsys, af, source_id=other_id, operation_id=OP_2)
    if excluded:
        assert (c2, d2["status"], d2["error"]["code"]) == (1, "refused", "excluded_session")
        assert codex_cp.SOURCE_ID not in json.dumps(d2) + err2
        assert fork_id not in json.dumps(d2) + err2
    else:
        assert (c2, d2["status"]) == (0, "created")


# ---------------------------------------------------------------------------
# 7. Retention, archive, prune, and lists treat checkpoint forks as before
# ---------------------------------------------------------------------------


def test_default_registry_lineage_does_not_affect_retention_archive_prune_or_lists(
    claude_world: Any,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    second_home = af.make_home(tmp_path / "second-home")
    c1, second_fork, _ = _fork(capsys, af, destination_home=str(second_home), operation_id=OP_1)
    assert (c1, second_fork["status"]) == (0, "created")
    second_id = second_fork["session_id"]

    reg = registry.load_registry(paths.default_registry())
    assert OP_1 in reg.get("conversionLineage", {})
    assert reg["threads"] == []
    assert reg["archived"] == []
    assert reg["deleted"] == []

    future = (datetime.now(UTC) + timedelta(days=400)).isoformat()
    assert prune.prune_candidates(reg, future) == []
    assert (
        prune.archive_purge_candidates(
            reg,
            future,
            delete_after=retention_cmd.retention_policy(retention_cmd.load_config()).delete_after,
        )
        == []
    )
    assert rl_json(capsys, "overview", "--sessions", "--all", "--no-scan")[1] == []
    assert rl_json(capsys, "triage", "--no-scan")[1] == []
    assert rl_json(capsys, "session", "search", "Fork")[1]["matches"] == []
    assert rl(capsys, "session", "archive", f"claude-code:{second_id}")[0] != 0

    default_home = af.make_home(tmp_path / "default-claude")
    af.set_home_env(monkeypatch, default_home)
    c2, default_fork, _ = _fork(capsys, af, destination_home=str(default_home), operation_id=OP_2)
    assert (c2, default_fork["status"]) == (0, "created")
    default_id = default_fork["session_id"]

    assert registry.load_registry(paths.default_registry())["threads"] == []

    assert rl(capsys, "session", "refresh")[0] == 0
    reg_after = registry.load_registry(paths.default_registry())
    thread_ids = [row["sessionId"] for row in reg_after["threads"]]
    assert thread_ids == [default_id]
    assert set(reg_after.get("conversionLineage", {}).keys()) == {OP_1, OP_2}

    ov_sessions = rl_json(capsys, "overview", "--sessions", "--all", "--no-scan")[1]
    assert [s["session_id"] for s in ov_sessions] == [default_id]


# ---------------------------------------------------------------------------
# 8. Hardening and regression tests
# ---------------------------------------------------------------------------


def test_pre_upgrade_interrupted_journal_recovers_and_records_lineage(
    claude_world: Any,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)

    def crash_before_file(_service: Any, name: str, _operation: Any) -> None:
        if name == "before:file:0:action":
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(private.PrivateConversionService, "_point", crash_before_file)
        with pytest.raises(Crash):
            cli.main(af.argv(operation_id=OP_1))

    # Strip the lineage step and wipe default_registry to simulate a pre-upgrade interrupted journal
    store = OperationStore(claude_world.journal)
    op = store.load(OP_1)
    pre_upgrade_steps = tuple(step for step in op.steps if step.name != "lineage")
    assert pre_upgrade_steps and pre_upgrade_steps[0].name == "prepare:0"
    store.save(replace(op, steps=pre_upgrade_steps))
    paths.default_registry().unlink(missing_ok=True)

    # Interrupt recovery once more at file:0:action to prove steps stay valid for repeated retry
    with monkeypatch.context() as patch:
        patch.setattr(private.PrivateConversionService, "_point", crash_before_file)
        with pytest.raises(Crash):
            cli.main(af.argv(operation_id=OP_1))

    assert OP_1 in registry.load_registry(paths.default_registry())["conversionLineage"]
    assert all(step.name != "lineage" for step in store.load(OP_1).steps)

    # Final retry finishes cleanly
    code, retried, err = _fork(capsys, af, operation_id=OP_1)
    assert (code, retried["status"], err) == (0, "already_created", "")
    assert len(claude_world.children()) == 1
    assert OP_1 in registry.load_registry(paths.default_registry())["conversionLineage"]


def test_default_registry_lineage_collision_refuses_with_operation_conflict(
    claude_world: Any,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    conflicting = {
        "operationId": OP_1,
        "kind": "fork",
        "source": {"agent": "claude-code", "nativeId": OTHER_UUID},
        "target": {"agent": "claude-code", "nativeId": PARENT_UUID},
        "snapshot": "0" * 64,
        "branch": None,
        "compact": False,
        "createdAt": "2026-04-01T00:00:00+00:00",
        "profile": "claude-code",
    }
    registry.mutate_registry(
        paths.default_registry(), lambda reg: registry.record_conversion_lineage(reg, conflicting)
    )

    code, doc, _ = _fork(capsys, af, operation_id=OP_1)
    assert (code, doc["status"], doc["error"]["code"]) == (1, "refused", "operation_conflict")
    assert claude_world.children() == []


def test_checkpoint_registry_symlink_rejected_before_exclusions_open_it(
    claude_world: Any,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    secret = tmp_path / "secret-session.jsonl"
    secret.write_text('{"secret": "do-not-open"}\n', encoding="utf-8")
    world.exclude(tmp_path, folders=[secret])

    cp_reg = paths.checkpoint_registry(claude_world.destination)
    cp_reg.parent.mkdir(parents=True, exist_ok=True)
    cp_reg.symlink_to(secret)

    argv = af.argv(operation_id=OP_1)
    with world.opened_files() as opened:
        code, doc, _ = _fork_argv(capsys, argv)
    assert (code, doc["status"], doc["error"]["code"]) == (1, "refused", "unsafe_path")
    assert str(secret) not in opened
    assert claude_world.children() == []


def test_exclusion_added_before_guard_refuses_without_publishing(
    claude_world: Any,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    real_publish = private.PrivateConversionService.publish_private

    def exclude_then_publish(self: Any, prepared: Any, receipt: Any, *, guard: Any) -> Any:
        world.exclude(tmp_path, sessions=[("claude-code", claude_cp.SOURCE_ID)])
        return real_publish(self, prepared, receipt, guard=guard)

    monkeypatch.setattr(private.PrivateConversionService, "publish_private", exclude_then_publish)
    code, doc, _ = _fork(capsys, af, operation_id=OP_1)
    assert (code, doc["status"], doc["error"]["code"]) == (1, "refused", "excluded_session")
    assert claude_world.children() == []
    assert not paths.default_registry().exists()


@pytest.mark.parametrize("excluded", [False, True])
def test_pi_excluded_session_id_mismatch_refuses_with_excluded_session(
    pi_world: Any,  # noqa: F811
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("pi", pi_cp.SOURCE_ID, pi_world)
    if excluded:
        world.exclude(tmp_path, sessions=[("pi", pi_cp.SOURCE_ID)])

    code, doc, err = _fork(capsys, af, source_id=OTHER_UUID, operation_id=OP_1)
    assert code == 1
    if excluded:
        assert (doc["status"], doc["error"]["code"]) == ("refused", "excluded_session")
        assert pi_cp.SOURCE_ID not in json.dumps(doc) + err
    else:
        assert (doc["status"], doc["error"]["code"]) == ("refused", "source_identity_mismatch")


@pytest.mark.parametrize("excluded", [False, True])
def test_codex_non_meta_row_thread_id_listed_later(
    codex_world: Any,  # noqa: F811
    excluded: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("codex", codex_cp.SOURCE_ID, codex_world)
    rows = codex_cp._rows()
    next(r for r in rows if r["type"] != "session_meta" and "thread_id" in r["payload"])["payload"][
        "thread_id"
    ] = PARENT_UUID
    codex_world.seal(rows)

    c1, first, _ = _fork(capsys, af, operation_id=OP_1)
    assert (c1, first["status"]) == (0, "created")

    if excluded:
        world.exclude(tmp_path, sessions=[("codex", PARENT_UUID)])

    assert _check(capsys, f"codex:{first['session_id']}")[1]["excluded"] is excluded
    assert _check(capsys, f"codex:{codex_cp.SOURCE_ID}")[1]["excluded"] is excluded


def test_read_source_parents_strict_false_handles_droid_opencode_pi_and_codex() -> None:
    droid_ok = json.dumps({"type": "session_start", "callingSessionId": PARENT_UUID}).encode()
    assert snapshot.read_source_parents("droid", OTHER_UUID, droid_ok, strict=False) == (
        snapshot.SourceParents(ids=(PARENT_UUID,))
    )
    droid_bad = json.dumps({"type": "session_start", "callingSessionId": 42}).encode()
    assert snapshot.read_source_parents("droid", OTHER_UUID, droid_bad, strict=False).incomplete

    oc_ok = json.dumps({"session": {"parent_id": "ses_parent"}}).encode()
    assert snapshot.read_source_parents("opencode", "ses_child", oc_ok, strict=False) == (
        snapshot.SourceParents(ids=("ses_parent",))
    )
    oc_bad = json.dumps({"session": {"parent_id": 99}}).encode()
    assert snapshot.read_source_parents("opencode", "ses_child", oc_bad, strict=False).incomplete

    pi_bad = json.dumps({"type": "session", "id": OTHER_UUID, "parentSession": 123}).encode()
    assert snapshot.read_source_parents("pi", OTHER_UUID, pi_bad, strict=False).incomplete

    codex_bad = json.dumps(
        {"type": "session_meta", "payload": {"id": OTHER_UUID, "history_base": "bad"}}
    ).encode()
    assert snapshot.read_source_parents("codex", OTHER_UUID, codex_bad, strict=False).incomplete


def test_checkpoint_registry_fail_closed_and_unconfigured_home_edge_cases(
    claude_world: Any,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Damaged checkpoint registry must NOT stop commands when no exclusion list is active
    damaged_home = tmp_path / "damaged-no-list"
    bad_reg = paths.checkpoint_registry(damaged_home)
    bad_reg.parent.mkdir(parents=True)
    bad_reg.write_text("{corrupt", encoding="utf-8")
    world.set_config(usage_homes={"broken": {"claude": str(damaged_home)}})
    assert _check(capsys, f"claude-code:{OTHER_UUID}") == (
        0,
        {
            "version": 1,
            "kind": "session_exclusion_check",
            "session": f"claude-code:{OTHER_UUID}",
            "excluded": False,
        },
    )

    # 2. Valid symlinked .ringleader-checkpoints dir with no registry.json is allowed,
    #    while a broken symlink fails closed when an exclusion list is active
    valid_target = tmp_path / "valid-cp-dir"
    valid_target.mkdir()
    valid_link_home = tmp_path / "valid-link-home"
    valid_link_home.mkdir()
    (valid_link_home / ".ringleader-checkpoints").symlink_to(valid_target)
    world.set_config(usage_homes={"validlink": {"claude": str(valid_link_home)}})
    world.exclude(tmp_path, sessions=[("claude-code", PARENT_UUID)])
    assert _check(capsys, f"claude-code:{OTHER_UUID}")[1]["excluded"] is False

    symlink_home = tmp_path / "broken-link-home"
    symlink_home.mkdir()
    (symlink_home / ".ringleader-checkpoints").symlink_to(tmp_path / "nonexistent-target")
    world.set_config(usage_homes={"symlinked": {"claude": str(symlink_home)}})
    world.exclude(tmp_path, sessions=[("claude-code", PARENT_UUID)])
    code, _, err = rl(capsys, "data", "exclusions", "--check", f"claude-code:{OTHER_UUID}")
    assert code == 1
    assert str(paths.checkpoint_registry(symlink_home)) in err

    # 3. Malformed schema (conversionLineage: []) fails closed instead of silently ignoring
    schema_home = tmp_path / "bad-schema-home"
    schema_reg = paths.checkpoint_registry(schema_home)
    schema_reg.parent.mkdir(parents=True)
    schema_reg.write_text(json.dumps({"conversionLineage": []}), encoding="utf-8")
    world.set_config(usage_homes={"schema": {"claude": str(schema_home)}})
    world.exclude(tmp_path, sessions=[("claude-code", PARENT_UUID)])
    code, _, err = rl(capsys, "data", "exclusions", "--check", f"claude-code:{OTHER_UUID}")
    assert code == 1
    assert str(schema_reg.resolve()) in err

    # 4. Unconfigured pre-existing home is unseen without --registry, seen with --registry
    world.set_config(usage_homes={})
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    unconfigured = af.make_home(tmp_path / "unconfigured-home")
    c1, first, _ = _fork(capsys, af, destination_home=str(unconfigured), operation_id=OP_1)
    assert (c1, first["status"]) == (0, "created")
    fork_id = first["session_id"]
    paths.default_registry().unlink(missing_ok=True)
    world.exclude(tmp_path, sessions=[("claude-code", claude_cp.SOURCE_ID)])

    assert _check(capsys, f"claude-code:{fork_id}")[1]["excluded"] is False
    assert (
        _check(
            capsys,
            f"claude-code:{fork_id}",
            "--registry",
            str(paths.checkpoint_registry(unconfigured)),
        )[1]["excluded"]
        is True
    )


def test_exclusions_forget_preserves_conversion_lineage(
    claude_world: Any,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    af = AgentFixture("claude-code", claude_cp.SOURCE_ID, claude_world)
    home_2 = af.make_home(tmp_path / "second-home")
    c1, first, _ = _fork(capsys, af, destination_home=str(home_2), operation_id=OP_1)
    assert (c1, first["status"]) == (0, "created")
    fork_id = first["session_id"]

    world.exclude(tmp_path, sessions=[("claude-code", claude_cp.SOURCE_ID)])
    code, _, err = rl(capsys, "data", "exclusions", "--forget")
    assert code == 0, err
    assert OP_1 in registry.load_registry(paths.default_registry())["conversionLineage"]
    assert _check(capsys, f"claude-code:{fork_id}")[1]["excluded"] is True
