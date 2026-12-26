"""Refusing to copy or convert a session whose own transcript names an excluded parent."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
import zstandard
from ringleader import cli, exclusions, registry
from ringleader.commands import conversion
from ringleader.portability import native, private
from ringleader.portability.capabilities import SourceRequest
from ringleader.portability.service import ConversionRequest
from ringleader.portability.snapshot import check_source_parents
from tests.portability import test_claude_checkpoint as claude_checkpoint
from tests.portability import test_pi_checkpoint as pi_checkpoint
from tests.portability.test_claude_checkpoint import world as claude_staged  # noqa: F401
from tests.portability.test_cli import (  # noqa: F401
    environment,
    invoke,
    output,
    seed,
    tree,
)
from tests.portability.test_codex import initialized as codex_initialized
from tests.portability.test_native_adapters import roots as native_roots
from tests.portability.test_opencode import roots as opencode_roots  # noqa: F401
from tests.portability.test_pi_checkpoint import world as staged  # noqa: F401
from tests.portability.test_service import Crash, service
from tests.portability.test_service import request as service_request

import cleanup_world as world


@pytest.fixture(autouse=True)
def _default_codex_sqlite_location(monkeypatch):
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)


PARENT_UUID = "11111111-1111-4111-8111-111111111111"
OTHER_UUID = "22222222-2222-4222-8222-222222222222"
OPENCODE_PARENT = "ses_0123456789abParentSession0"
OPENCODE_OTHER = "ses_0123456789abOtherSession00"


def _set_pi_parent(path: Path, parent: object) -> bytes:
    rows = native.records(path.read_bytes())
    rows[0] = {**rows[0], "parentSession": parent}
    return native.jsonl(rows)


def _set_claude_row(path: Path, index: int, updates: dict[str, object]) -> bytes:
    rows = native.records(path.read_bytes())
    rows[index] = {**rows[index], **updates}
    return native.jsonl(rows)


def _assert_not_named(text: str, *secrets: str) -> None:
    for secret in secrets:
        assert secret not in text


def _register(reg_path: Path, *, agent: str, native_id: str, file: Path, cwd: Path) -> None:
    reg = registry.load_registry(reg_path)
    reg["threads"].append(
        {
            "sessionId": native_id,
            "source": agent,
            "file": str(file),
            "project": str(cwd),
            "status": "active",
            "mtime": datetime.now(UTC).isoformat(),
        }
    )
    reg_path.write_text(json.dumps(reg))


# ---------------------------------------------------------------------------
# Pi fork-checkpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "parent_value"),
    [
        ("id", f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
        ("path", f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
        ("folder", f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
        ("relative_id", f"../missing/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
        ("relative_path", f"2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
    ],
)
def test_pi_fork_checkpoint_refuses_excluded_parent(
    mode,
    parent_value,
    staged,  # noqa: F811
    tmp_path,
    capsys,
):
    staged.seal(_set_pi_parent(staged.source, parent_value))
    if mode in ("id", "relative_id"):
        world.exclude(tmp_path, sessions=[("pi", PARENT_UUID)])
    elif mode == "path":
        world.exclude(tmp_path, folders=[parent_value])
    elif mode == "folder":
        world.exclude(tmp_path, folders=["/gone/pi/sessions/--proj--"])
    elif mode == "relative_path":
        world.exclude(
            tmp_path,
            folders=[f"/some/other/dir/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"],
        )

    argv = pi_checkpoint._argv("fork-checkpoint", staged.flags())
    code, out, err = world.rl(capsys, *argv)

    payload = json.loads(out)
    assert code == 1
    assert payload["status"] == "refused"
    assert payload["error"]["code"] == "publication_failed"
    _assert_not_named(out + err, PARENT_UUID, str(parent_value))
    assert staged.children() == []
    assert staged.private() == []
    assert staged.leaks() == []
    assert not staged.journal.exists() or list(staged.journal.iterdir()) == []


@pytest.mark.parametrize(
    "parent_value", [None, f"/ok/pi/2026-04-01T10-00-00-000Z_{OTHER_UUID}.jsonl"]
)
def test_pi_fork_checkpoint_allows_unlisted_or_absent_parent(
    parent_value,
    staged,  # noqa: F811
    tmp_path,
    capsys,
):
    if parent_value is not None:
        staged.seal(_set_pi_parent(staged.source, parent_value))
    world.exclude(tmp_path, sessions=[("pi", PARENT_UUID)])

    argv = pi_checkpoint._argv("fork-checkpoint", staged.flags())
    code, out, _err = world.rl(capsys, *argv)

    assert code == 0
    assert json.loads(out)["status"] == "created"
    assert len(staged.children()) == 1


@pytest.mark.parametrize("bad_parent", [123, "", {}, ["x"], f"/bad/path\0/{PARENT_UUID}.jsonl"])
def test_pi_fork_checkpoint_fails_closed_on_unreadable_parent(
    bad_parent,
    staged,  # noqa: F811
    tmp_path,
    capsys,
):
    staged.seal(_set_pi_parent(staged.source, bad_parent))
    world.exclude(tmp_path, sessions=[("pi", PARENT_UUID)])

    argv = pi_checkpoint._argv("fork-checkpoint", staged.flags())
    code, out, _err = world.rl(capsys, *argv)

    payload = json.loads(out)
    assert code == 1
    assert payload["error"]["code"] == "publication_failed"
    assert staged.children() == []
    assert not staged.journal.exists() or list(staged.journal.iterdir()) == []


def test_pi_fork_checkpoint_fails_closed_on_corrupt_row_with_exclusions(
    staged,  # noqa: F811
    tmp_path,
    capsys,
):
    raw = staged.source.read_bytes() + b"{not-json\n"
    staged.seal(raw)
    world.exclude(tmp_path, sessions=[("pi", PARENT_UUID)])

    argv = pi_checkpoint._argv("fork-checkpoint", staged.flags())
    code, out, _err = world.rl(capsys, *argv)

    payload = json.loads(out)
    assert code == 1
    assert payload["error"]["code"] == "publication_failed"
    assert staged.children() == []
    assert not staged.journal.exists() or list(staged.journal.iterdir()) == []


def test_pi_fork_checkpoint_retry_refused_and_discard_allowed_when_parent_listed_later(
    staged,  # noqa: F811
    tmp_path,
    capsys,
    monkeypatch,
):
    parent_path = f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"
    staged.seal(_set_pi_parent(staged.source, parent_path))

    def crash(_service, name, _operation):
        if name == "after:create":
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(private.PrivateConversionService, "_point", crash)
        with pytest.raises(Crash):
            cli.main(pi_checkpoint._argv("fork-checkpoint", staged.flags()))
    assert staged.copy().exists()

    world.exclude(tmp_path, sessions=[("pi", PARENT_UUID)])

    code, out, err = world.rl(capsys, *pi_checkpoint._argv("fork-checkpoint", staged.flags()))
    assert code == 1
    assert json.loads(out)["error"]["code"] == "publication_failed"
    _assert_not_named(out + err, PARENT_UUID, parent_path)
    assert staged.children() == []

    flags = {"operations": str(staged.journal), "operation_id": pi_checkpoint.OPERATION}
    code, _out, _err = world.rl(capsys, *pi_checkpoint._argv("fork-checkpoint-discard", flags))
    assert code == 0
    assert not staged.copy().exists()
    assert staged.leaks() == []


# ---------------------------------------------------------------------------
# Claude Code fork-checkpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "row_index"),
    [
        ("id", 0),
        ("id", -1),
        ("path", 0),
        ("path", -1),
        ("foreign_session_id", -1),
    ],
)
def test_claude_fork_checkpoint_refuses_excluded_parent(
    mode,
    row_index,
    claude_staged,  # noqa: F811
    tmp_path,
    capsys,
):
    if mode == "foreign_session_id":
        claude_staged.seal(
            _set_claude_row(claude_staged.source, row_index, {"sessionId": PARENT_UUID})
        )
    else:
        claude_staged.seal(
            _set_claude_row(
                claude_staged.source, row_index, {"forkedFrom": {"sessionId": PARENT_UUID}}
            )
        )
    if mode in ("id", "foreign_session_id"):
        world.exclude(tmp_path, sessions=[("claude-code", PARENT_UUID)])
    else:
        world.exclude(tmp_path, folders=[f"/gone/claude/projects/-proj/{PARENT_UUID}.jsonl"])

    argv = claude_checkpoint._argv("fork-checkpoint", claude_staged.flags())
    code, out, err = world.rl(capsys, *argv)

    payload = json.loads(out)
    assert code == 1
    assert payload["status"] == "refused"
    assert payload["error"]["code"] == "publication_failed"
    _assert_not_named(out + err, PARENT_UUID)
    assert claude_staged.children() == []
    assert claude_staged.private() == []
    assert claude_staged.leaks() == []
    assert claude_staged.copies() == []
    assert not claude_staged.journal.exists() or list(claude_staged.journal.iterdir()) == []


@pytest.mark.parametrize("parent_id", [None, OTHER_UUID])
def test_claude_fork_checkpoint_allows_unlisted_or_absent_parent(
    parent_id,
    claude_staged,  # noqa: F811
    tmp_path,
    capsys,
):
    if parent_id is not None:
        claude_staged.seal(
            _set_claude_row(claude_staged.source, -1, {"forkedFrom": {"sessionId": parent_id}})
        )
    world.exclude(tmp_path, sessions=[("claude-code", PARENT_UUID)])

    argv = claude_checkpoint._argv("fork-checkpoint", claude_staged.flags())
    code, out, _err = world.rl(capsys, *argv)

    assert code == 0
    assert json.loads(out)["status"] == "created"
    assert len(claude_staged.children()) == 1


@pytest.mark.parametrize("bad_forked_from", [123, "", {}, {"sessionId": ""}, {"sessionId": 42}])
def test_claude_fork_checkpoint_fails_closed_on_unreadable_parent(
    bad_forked_from,
    claude_staged,  # noqa: F811
    tmp_path,
    capsys,
):
    claude_staged.seal(_set_claude_row(claude_staged.source, -1, {"forkedFrom": bad_forked_from}))
    world.exclude(tmp_path, sessions=[("claude-code", PARENT_UUID)])

    argv = claude_checkpoint._argv("fork-checkpoint", claude_staged.flags())
    code, out, _err = world.rl(capsys, *argv)

    payload = json.loads(out)
    assert code == 1
    assert payload["error"]["code"] == "publication_failed"
    assert claude_staged.children() == []
    assert not claude_staged.journal.exists() or list(claude_staged.journal.iterdir()) == []


def test_claude_fork_checkpoint_retry_refused_and_discard_allowed_when_parent_listed_later(
    claude_staged,  # noqa: F811
    tmp_path,
    capsys,
    monkeypatch,
):
    claude_staged.seal(
        _set_claude_row(claude_staged.source, -1, {"forkedFrom": {"sessionId": PARENT_UUID}})
    )

    def crash(_service, name, _operation):
        if name == "after:create":
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(private.PrivateConversionService, "_point", crash)
        with pytest.raises(Crash):
            cli.main(claude_checkpoint._argv("fork-checkpoint", claude_staged.flags()))
    assert claude_staged.copies()

    world.exclude(tmp_path, sessions=[("claude-code", PARENT_UUID)])

    code, out, err = world.rl(
        capsys, *claude_checkpoint._argv("fork-checkpoint", claude_staged.flags())
    )
    assert code == 1
    assert json.loads(out)["error"]["code"] == "publication_failed"
    _assert_not_named(out + err, PARENT_UUID)
    assert claude_staged.children() == []

    flags = {
        "operations": str(claude_staged.journal),
        "operation_id": claude_checkpoint.OPERATION,
    }
    code, _out, _err = world.rl(capsys, *claude_checkpoint._argv("fork-checkpoint-discard", flags))
    assert code == 0
    assert claude_staged.copies() == []
    assert claude_staged.leaks() == []


# ---------------------------------------------------------------------------
# Ordinary conversion: Pi, Claude Code, Codex, OpenCode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "parent_value"),
    [
        ("id", f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
        ("path", f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
        ("folder", f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"),
        ("unlisted", f"/ok/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{OTHER_UUID}.jsonl"),
        ("none", None),
    ],
)
def test_convert_pi_parent_exclusion(
    mode,
    parent_value,
    environment,  # noqa: F811
    capsys,
):
    path, reg = seed(environment)
    row = reg["threads"][0]
    src = Path(row["file"])
    if parent_value is not None:
        src.write_bytes(_set_pi_parent(src, parent_value))
    if mode == "id":
        world.exclude(environment, sessions=[("pi", PARENT_UUID)])
    elif mode == "path":
        world.exclude(environment, folders=[parent_value])
    elif mode == "folder":
        world.exclude(environment, folders=["/gone/pi/sessions/--proj--"])
    elif mode == "unlisted":
        world.exclude(environment, sessions=[("pi", PARENT_UUID)])

    before = tree(environment)
    code = invoke(path, "session", "convert", row["sessionId"], "--to", "claude", "--json")
    captured = capsys.readouterr()

    if mode in ("id", "path", "folder"):
        assert code == 1
        assert tree(environment) == before
        _assert_not_named(captured.out + captured.err, PARENT_UUID, str(parent_value))
    else:
        assert code == 0
        assert json.loads(captured.out)["results"]


@pytest.mark.parametrize(
    ("mode", "row_index"),
    [
        ("id", 0),
        ("id", -1),
        ("path", -1),
        ("folder", -1),
        ("unlisted", -1),
        ("none", 0),
    ],
)
def test_convert_claude_parent_exclusion(
    mode,
    row_index,
    environment,  # noqa: F811
    capsys,
):
    path, reg = seed(environment)
    assert (
        invoke(
            path, "session", "convert", reg["threads"][0]["sessionId"], "--to", "claude", "--json"
        )
        == 0
    )
    created = output(capsys)["results"][0]
    cid = created["target"]["native_id"]
    thread = registry.find_session(registry.load_registry(path), cid)
    src = Path(thread["file"])
    if mode in ("id", "path", "folder"):
        src.write_bytes(_set_claude_row(src, row_index, {"forkedFrom": {"sessionId": PARENT_UUID}}))
    elif mode == "unlisted":
        src.write_bytes(_set_claude_row(src, row_index, {"forkedFrom": {"sessionId": OTHER_UUID}}))

    if mode == "id":
        world.exclude(environment, sessions=[("claude-code", PARENT_UUID)])
    elif mode == "path":
        world.exclude(environment, folders=[f"/gone/claude/projects/-proj/{PARENT_UUID}.jsonl"])
    elif mode == "folder":
        _register(
            path,
            agent="claude-code",
            native_id=PARENT_UUID,
            file=Path(f"/gone/claude/projects/-proj/{PARENT_UUID}.jsonl"),
            cwd=Path(thread["project"]),
        )
        world.exclude(environment, folders=["/gone/claude/projects/-proj"])
    elif mode == "unlisted":
        world.exclude(environment, sessions=[("claude-code", PARENT_UUID)])

    before = tree(environment)
    code = invoke(path, "session", "convert", cid, "--to", "pi", "--json")
    captured = capsys.readouterr()

    if mode in ("id", "path", "folder"):
        assert code == 1
        assert tree(environment) == before
        _assert_not_named(captured.out + captured.err, PARENT_UUID)
    else:
        assert code == 0
        assert json.loads(captured.out)["results"]


@pytest.mark.parametrize(
    ("field", "mode", "compress"),
    [
        ("forked_from_id", "id", False),
        ("forked_from_id", "path", False),
        ("forked_from_id", "id", True),
        ("parent_thread_id", "id", False),
        ("thread_spawn", "id", False),
        ("forked_from_id", "unlisted", False),
        ("none", "none", False),
    ],
)
def test_convert_codex_parent_exclusion(
    field,
    mode,
    compress,
    environment,  # noqa: F811
    capsys,
):
    worker = service(environment)
    codex_roots = codex_initialized(environment / "codex-store")
    created = worker.convert(service_request(environment / "seed", "codex", target=codex_roots))
    rollout = codex_roots.store / created.source_ref
    rows = native.records(rollout.read_bytes())
    parent = PARENT_UUID if mode in ("id", "path") else OTHER_UUID
    if field == "forked_from_id":
        rows[0]["payload"]["forked_from_id"] = parent
    elif field == "parent_thread_id":
        rows[0]["payload"]["parent_thread_id"] = parent
    elif field == "thread_spawn":
        rows[0]["payload"]["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}
    encoded = native.jsonl(rows)
    if compress:
        rollout.unlink()
        rollout = rollout.with_name(rollout.name + ".zst")
        rollout.write_bytes(zstandard.ZstdCompressor().compress(encoded))
    else:
        rollout.write_bytes(encoded)

    if mode == "id":
        world.exclude(environment, sessions=[("codex", PARENT_UUID)])
    elif mode == "path":
        world.exclude(
            environment,
            folders=[
                f"/gone/codex/sessions/2026/04/01/rollout-2026-04-01T10-00-00-{PARENT_UUID}.jsonl"
            ],
        )
    elif mode == "unlisted":
        world.exclude(environment, sessions=[("codex", PARENT_UUID)])

    target_roots = native_roots(environment / "target-pi")
    conv = ConversionRequest(
        SourceRequest(created.target, codex_roots, str(rollout)), "pi", target_roots
    )
    before = tree(environment)
    if mode in ("id", "path"):
        with pytest.raises(exclusions.SessionExcluded) as exc_info:
            worker.convert(conv)
        _assert_not_named(str(exc_info.value), PARENT_UUID)
        assert tree(environment) == before
    else:
        result = worker.convert(conv)
        assert result.lifecycle == "active"


@pytest.mark.parametrize("mode", ["id", "unlisted", "none"])
def test_convert_opencode_parent_exclusion(
    mode,
    environment,  # noqa: F811
    opencode_roots,  # noqa: F811
):
    worker = service(environment)
    oc_roots = opencode_roots
    created = worker.convert(service_request(environment / "seed", "opencode", target=oc_roots))
    db_path = oc_roots.store / "opencode.db"
    if mode in ("id", "unlisted"):
        parent = OPENCODE_PARENT if mode == "id" else OPENCODE_OTHER
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE session SET parent_id=? WHERE id=?", (parent, created.target.native_id)
            )
            conn.commit()
    if mode in ("id", "unlisted"):
        world.exclude(environment, sessions=[("opencode", OPENCODE_PARENT)])

    target_roots = native_roots(environment / "target-pi")
    conv = ConversionRequest(
        SourceRequest(created.target, oc_roots, str(db_path)), "pi", target_roots
    )
    before = tree(environment)
    if mode == "id":
        with pytest.raises(exclusions.SessionExcluded) as exc_info:
            worker.convert(conv)
        _assert_not_named(str(exc_info.value), OPENCODE_PARENT)
        assert tree(environment) == before
    else:
        result = worker.convert(conv)
        assert result.lifecycle == "active"


def test_interrupted_conversion_resume_refused_and_rollback_allowed_when_parent_listed_later(
    environment,  # noqa: F811
    monkeypatch,
    capsys,
):
    path, reg = seed(environment)
    [row] = reg["threads"]
    src = Path(row["file"])
    parent_path = f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"
    src.write_bytes(_set_pi_parent(src, parent_path))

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
        invoke(path, "session", "convert", row["sessionId"], "--to", "claude")
    monkeypatch.setattr(conversion, "service", make)
    assert invoke(path, "data", "transaction", "list", "--json") == 0
    [operation] = output(capsys)

    world.exclude(environment, sessions=[("pi", PARENT_UUID)])
    before_jsonl = set(environment.rglob("*.jsonl"))

    code = invoke(path, "data", "transaction", "resume", operation["id"], "--json")
    captured = capsys.readouterr()
    assert code == 1
    assert set(environment.rglob("*.jsonl")) == before_jsonl
    _assert_not_named(captured.out + captured.err, PARENT_UUID, parent_path)

    assert invoke(path, "data", "transaction", "rollback", operation["id"], "--json") == 0
    assert output(capsys)["state"] == "rolled_back"


def test_empty_missing_and_unreadable_exclusion_list(
    environment,  # noqa: F811
    capsys,
):
    path, reg = seed(environment)
    row = reg["threads"][0]
    src = Path(row["file"])
    src.write_bytes(
        _set_pi_parent(
            src, f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"
        )
    )

    # missing config -> allowed
    world.set_config(exclude_file=None)
    assert (
        invoke(
            path, "session", "convert", row["sessionId"], "--to", "claude", "--dry-run", "--json"
        )
        == 0
    )
    capsys.readouterr()

    # empty list -> allowed
    world.exclude(environment)
    assert (
        invoke(
            path, "session", "convert", row["sessionId"], "--to", "claude", "--dry-run", "--json"
        )
        == 0
    )
    capsys.readouterr()

    # unreadable list -> stops command
    bad = environment / "broken-exclude.json"
    bad.write_text("{not json")
    world.set_config(exclude_file=str(bad))
    before = tree(environment)
    code = invoke(path, "session", "convert", row["sessionId"], "--to", "claude", "--json")
    capsys.readouterr()
    assert code == 1
    assert tree(environment) == before


@pytest.mark.parametrize(
    "payload",
    [
        {"id": OTHER_UUID, "history_base": {"thread_id": PARENT_UUID}},
        {"id": OTHER_UUID, "history_base": "bad"},
        {"id": OTHER_UUID, "history_base": {}},
        {"id": OTHER_UUID, "forked_from_id": 123},
        {"id": OTHER_UUID, "parent_thread_id": ""},
        {"id": OTHER_UUID, "source": {"subagent": {"thread_spawn": {"parent_thread_id": 99}}}},
    ],
)
def test_check_source_parents_codex_history_base_and_fail_closed(
    payload,
    environment,  # noqa: F811
):
    world.exclude(environment, sessions=[("codex", PARENT_UUID)])
    data = (json.dumps({"type": "session_meta", "payload": payload}) + "\n").encode()
    with pytest.raises(exclusions.SessionExcluded) as exc_info:
        check_source_parents("codex", OTHER_UUID, data)
    _assert_not_named(str(exc_info.value), PARENT_UUID)


def test_check_source_parents_opencode_fail_closed(
    environment,  # noqa: F811
):
    world.exclude(environment, sessions=[("opencode", OPENCODE_PARENT)])
    for raw in (b"{bad", b"{}", json.dumps({"session": {"parent_id": 42}}).encode()):
        with pytest.raises(exclusions.SessionExcluded):
            check_source_parents("opencode", OPENCODE_OTHER, raw)


def test_check_source_parents_skips_parsing_when_no_exclusions(
    environment,  # noqa: F811
):
    world.set_config(exclude_file=None)
    check_source_parents("claude-code", OTHER_UUID, b"{not valid json at all\n")
    world.exclude(environment)
    check_source_parents("pi", OTHER_UUID, b"{not valid json at all\n")


def test_check_source_parents_allows_explicit_null_and_checks_droid(
    environment,  # noqa: F811
):
    world.exclude(
        environment,
        sessions=[
            ("pi", PARENT_UUID),
            ("claude-code", PARENT_UUID),
            ("codex", PARENT_UUID),
            ("opencode", OPENCODE_PARENT),
            ("droid", PARENT_UUID),
        ],
    )
    check_source_parents(
        "pi", OTHER_UUID, (json.dumps({"type": "session", "parentSession": None}) + "\n").encode()
    )
    check_source_parents(
        "claude-code",
        OTHER_UUID,
        (json.dumps({"type": "user", "sessionId": OTHER_UUID, "forkedFrom": None}) + "\n").encode(),
    )
    check_source_parents(
        "codex",
        OTHER_UUID,
        (
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": OTHER_UUID,
                        "forked_from_id": None,
                        "parent_thread_id": None,
                        "history_base": None,
                        "source": {"subagent": "review"},
                    },
                }
            )
            + "\n"
        ).encode(),
    )
    check_source_parents(
        "opencode", OPENCODE_OTHER, json.dumps({"session": {"parent_id": None}}).encode()
    )
    check_source_parents(
        "droid",
        OTHER_UUID,
        (json.dumps({"type": "session_start", "callingSessionId": None}) + "\n").encode(),
    )
    with pytest.raises(exclusions.SessionExcluded) as exc_info:
        check_source_parents(
            "droid",
            OTHER_UUID,
            (
                json.dumps({"type": "session_start", "callingSessionId": PARENT_UUID}) + "\n"
            ).encode(),
        )
    _assert_not_named(str(exc_info.value), PARENT_UUID)


def test_check_source_parents_rejects_duplicate_keys_and_padded_ids(
    environment,  # noqa: F811
):
    world.exclude(
        environment,
        sessions=[("pi", PARENT_UUID), ("claude-code", PARENT_UUID)],
    )
    dup = (
        f'{{"type":"session","parentSession":"/gone/{PARENT_UUID}.jsonl","parentSession":null}}\n'
    ).encode()
    with pytest.raises(exclusions.SessionExcluded):
        check_source_parents("pi", OTHER_UUID, dup)
    padded = (
        json.dumps({"type": "user", "forkedFrom": {"sessionId": f" {PARENT_UUID} "}}) + "\n"
    ).encode()
    with pytest.raises(exclusions.SessionExcluded):
        check_source_parents("claude-code", OTHER_UUID, padded)


def test_resume_to_and_fork_refuse_excluded_parent_without_fallback(
    environment,  # noqa: F811
    capsys,
    monkeypatch,
):
    from ringleader.portability import native_resume as nr
    from tests.portability.test_service import OfflineRunner

    monkeypatch.setattr(nr, "ProbeRunner", OfflineRunner)
    path, reg = seed(environment)
    row = reg["threads"][0]
    src = Path(row["file"])
    parent_path = f"/gone/pi/sessions/--proj--/2026-04-01T10-00-00-000Z_{PARENT_UUID}.jsonl"
    src.write_bytes(_set_pi_parent(src, parent_path))
    world.exclude(environment, sessions=[("pi", PARENT_UUID)])

    before = tree(environment)
    for argv in (
        ("resume", row["sessionId"], "--to", "claude", "--dry-run"),
        ("resume", row["sessionId"], "--to", "claude"),
        ("session", "fork", row["sessionId"], "--to", "claude", "--json"),
        ("session", "handoff", row["sessionId"], "--to", "claude", "--json"),
    ):
        code = invoke(path, *argv)
        captured = capsys.readouterr()
        assert code == 1
        assert tree(environment) == before
        _assert_not_named(captured.out + captured.err, PARENT_UUID, parent_path)
        assert "fallback" not in (captured.out + captured.err).lower()


def test_fork_checkpoint_stops_on_unreadable_exclusion_list(
    staged,  # noqa: F811
    tmp_path,
    capsys,
):
    bad = tmp_path / "broken-exclude.json"
    bad.write_text("{not json")
    world.set_config(exclude_file=str(bad))

    code, _out, _err = world.rl(capsys, *pi_checkpoint._argv("fork-checkpoint", staged.flags()))
    assert code == 1
    assert staged.children() == []
    assert not staged.journal.exists() or list(staged.journal.iterdir()) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"id": PARENT_UUID},
        {"id": OTHER_UUID, "session_id": PARENT_UUID},
        {"id": 123},
        {"id": OTHER_UUID, "session_id": ""},
    ],
)
def test_check_source_parents_codex_foreign_id_and_session_id(
    payload,
    environment,  # noqa: F811
):
    world.exclude(environment, sessions=[("codex", PARENT_UUID)])
    data = (json.dumps({"type": "session_meta", "payload": payload}) + "\n").encode()
    with pytest.raises(exclusions.SessionExcluded) as exc_info:
        check_source_parents("codex", OTHER_UUID, data)
    _assert_not_named(str(exc_info.value), PARENT_UUID)


def test_check_source_parents_refuses_unknown_agent_when_exclusions_active(
    environment,  # noqa: F811
):
    world.set_config(exclude_file=None)
    check_source_parents("future-agent", OTHER_UUID, b"{}\n")

    world.exclude(environment, sessions=[("pi", PARENT_UUID)])
    with pytest.raises(exclusions.SessionExcluded):
        check_source_parents("future-agent", OTHER_UUID, b"{}\n")


def test_prepare_refuses_snapshot_without_files_when_exclusions_active(
    environment,  # noqa: F811
):
    from dataclasses import replace

    worker = service(environment)
    conv = service_request(environment / "seed", "claude-code")
    snap = worker.adapters.reader(conv.source.identity.agent).snapshot(conv.source)
    empty = replace(snap, files=())
    world.exclude(environment, sessions=[("pi", PARENT_UUID)])

    with pytest.raises(exclusions.SessionExcluded):
        worker.prepare(conv, snapshot=empty)
    with pytest.raises(exclusions.SessionExcluded):
        worker.reusable(conv, snapshot=empty)
