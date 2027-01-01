"""Exclusion-list behaviour for `rl usage daily` across all supported Slugline agents."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from ringleader import cli, paths, registry
from ringleader.usage import daily_cli
from slugline.errors import IoError
from slugline.usage import UsageCode, UsageCoverage, UsageDiagnostic, UsageRead

import cleanup_world as world
from cleanup_world import rl

DAY_ARGS = ("--day", "2026-07-02", "--zone", "Europe/Berlin")
CWD = "/synthetic/work"

CLAUDE_OPEN = "11111111-1111-4111-8111-111111111111"
CLAUDE_HIDDEN = "22222222-2222-4222-8222-222222222222"
CODEX_OPEN = "33333333-3333-4333-8333-333333333333"
CODEX_HIDDEN = "44444444-4444-4444-8444-444444444444"
PI_OPEN = "55555555-5555-4555-8555-555555555555"
PI_HIDDEN = "66666666-6666-4666-8666-666666666666"
AGY_OPEN = "77777777-7777-4777-8777-777777777777"
AGY_HIDDEN = "88888888-8888-4888-8888-888888888888"


def _jsonl(path: Path, *records: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _claude_row(sid: str, tokens: int, msg_id: str) -> dict:
    return {
        "type": "assistant",
        "sessionId": sid,
        "cwd": CWD,
        "timestamp": "2026-07-01T22:01:00Z",
        "message": {"id": msg_id, "usage": {"input_tokens": tokens}},
    }


def _codex_rows(
    sid: str,
    tokens: int,
    *,
    parent_id: str | None = None,
    root_id: str | None = None,
    via_thread_spawn: bool = False,
) -> tuple[dict, ...]:
    payload: dict[str, object] = {"id": sid, "cwd": CWD}
    if parent_id is not None:
        if via_thread_spawn:
            payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent_id}}}
        else:
            payload["parent_thread_id"] = parent_id
    if root_id is not None:
        payload["session_id"] = root_id
    return (
        {"type": "session_meta", "payload": payload},
        {
            "type": "event_msg",
            "timestamp": "2026-07-01T22:01:00Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": tokens},
                    "total_token_usage": {"input_tokens": tokens},
                },
            },
        },
    )


def _pi_rows(
    sid: str,
    tokens: int,
    *,
    parent_id: str | None = None,
    timestamp: str = "2026-07-01T22:01:00Z",
    timestamp_ms: int = 1782943260000,
) -> tuple[dict, ...]:
    header: dict[str, object] = {"type": "session", "version": 3, "id": sid, "cwd": CWD}
    if parent_id is not None:
        header["isSubagent"] = True
        header["parentSessionId"] = parent_id
    return (
        header,
        {
            "type": "message",
            "id": f"m-{sid}",
            "timestamp": timestamp,
            "message": {
                "role": "assistant",
                "timestamp": timestamp_ms,
                "usage": {"input": tokens},
            },
        },
    )


def _agy_row(tokens: int) -> dict:
    return {
        "step_index": 0,
        "type": "PLANNER_RESPONSE",
        "timestamp": "2026-07-01T22:01:00Z",
        "input_tokens": tokens,
    }


def _build_all_agents(base: Path) -> tuple[dict[str, Path], dict[tuple[str, str], Path]]:
    root = base.resolve()
    roots = {
        "claude": root / "claude",
        "codex": root / "codex",
        "pi": root / "pi",
        "antigravity": root / "antigravity",
    }
    files: dict[tuple[str, str], Path] = {}
    files["claude", "open"] = _jsonl(
        roots["claude"] / "proj" / f"{CLAUDE_OPEN}.jsonl",
        _claude_row(CLAUDE_OPEN, 100, "m-open"),
    )
    files["claude", "hidden"] = _jsonl(
        roots["claude"] / "proj" / f"{CLAUDE_HIDDEN}.jsonl",
        _claude_row(CLAUDE_HIDDEN, 7, "m-hidden"),
    )
    files["claude", "hidden_subagent"] = _jsonl(
        roots["claude"] / "proj" / CLAUDE_HIDDEN / "subagents" / "agent-5ab0a.jsonl",
        {
            "type": "assistant",
            "agentId": "5ab0a",
            "isSidechain": True,
            "cwd": CWD,
            "timestamp": "2026-07-01T22:02:00Z",
            "message": {"id": "m-sub", "usage": {"input_tokens": 9}},
        },
    )
    files["codex", "open"] = _jsonl(
        roots["codex"] / "sessions/2026/07/01" / f"rollout-2026-07-01T22-00-00-{CODEX_OPEN}.jsonl",
        *_codex_rows(CODEX_OPEN, 200),
    )
    files["codex", "hidden"] = _jsonl(
        roots["codex"]
        / "sessions/2026/07/01"
        / f"rollout-2026-07-01T22-00-00-{CODEX_HIDDEN}.jsonl",
        *_codex_rows(CODEX_HIDDEN, 11),
    )
    files["codex", "hidden_archived"] = _jsonl(
        roots["codex"] / "archived_sessions" / f"rollout-2026-07-01T21-00-00-{CODEX_HIDDEN}.jsonl",
        *_codex_rows(CODEX_HIDDEN, 11),
    )
    files["pi", "open"] = _jsonl(
        roots["pi"] / "proj" / f"2026-07-01T22-00-00.000Z_{PI_OPEN}.jsonl",
        *_pi_rows(PI_OPEN, 300),
    )
    files["pi", "hidden"] = _jsonl(
        roots["pi"] / "proj" / f"2026-07-01T22-00-00.000Z_{PI_HIDDEN}.jsonl",
        *_pi_rows(PI_HIDDEN, 13),
    )
    files["antigravity", "open"] = _jsonl(
        roots["antigravity"] / "brain" / AGY_OPEN / ".system_generated/logs/transcript_full.jsonl",
        _agy_row(400),
    )
    files["antigravity", "hidden"] = _jsonl(
        roots["antigravity"]
        / "brain"
        / AGY_HIDDEN
        / ".system_generated/logs/transcript_full.jsonl",
        _agy_row(17),
    )
    return roots, files


def _source_args(roots: dict[str, Path]) -> tuple[str, ...]:
    return tuple(
        arg
        for harness in ("claude", "codex", "pi", "antigravity")
        for arg in ("--source", harness, "exclusive", str(roots[harness]))
    )


def _daily(capsys, *args: str) -> tuple[int, dict | None, str, str]:
    code, out, err = rl(capsys, "usage", "daily", *args)
    return code, (json.loads(out) if out.strip() else None), out, err


def _facts_of(doc: dict, keep_ids: set[str]) -> tuple[list[dict], list[dict], list[dict]]:
    return (
        [r for r in doc["increments"] if r["session_id"] in keep_ids],
        [r for r in doc["observations"] if r["session_id"] in keep_ids],
        [r for r in doc["unallocated"] if r["session_id"] in keep_ids],
    )


def test_every_agent_listed_by_id_keeps_other_facts_identical_and_counts_multi_file_once(
    tmp_path, capsys
):
    roots, files = _build_all_agents(tmp_path)
    args = (*_source_args(roots), *DAY_ARGS)
    code_all, doc_all, _out, err_all = _daily(capsys, *args)
    assert (code_all, err_all, doc_all["complete"], doc_all["excluded_sessions"]) == (
        0,
        "",
        True,
        0,
    )

    hidden_sessions = [
        ("claude-code", CLAUDE_HIDDEN),
        ("codex", CODEX_HIDDEN),
        ("pi", PI_HIDDEN),
        ("antigravity", AGY_HIDDEN),
        ("codex", "99999999-9999-4999-8999-999999999999"),  # absent from all sources
    ]
    world.exclude(tmp_path, sessions=hidden_sessions)

    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"]) == (0, "", True)
    assert doc["excluded_sessions"] == 4
    assert [
        (row["harness"], row["complete"], row["excluded_sessions"], row["diagnostics"])
        for row in doc["coverage"]
    ] == [
        ("claude", True, 1, []),
        ("codex", True, 1, []),
        ("pi", True, 1, []),
        ("antigravity", True, 1, []),
    ]
    open_ids = {CLAUDE_OPEN, CODEX_OPEN, PI_OPEN, AGY_OPEN}
    assert (doc["increments"], doc["observations"], doc["unallocated"]) == _facts_of(
        doc_all, open_ids
    )
    for secret in (
        CLAUDE_HIDDEN,
        CODEX_HIDDEN,
        PI_HIDDEN,
        AGY_HIDDEN,
        "99999999-9999-4999-8999-999999999999",
        str(files["claude", "hidden"]),
        str(files["codex", "hidden"]),
        str(files["pi", "hidden"]),
        str(files["antigravity", "hidden"]),
    ):
        assert secret not in out
        assert secret not in err


def test_every_agent_listed_by_path_skips_sessions_and_leaks_no_path(tmp_path, capsys):
    roots, files = _build_all_agents(tmp_path)
    args = (*_source_args(roots), *DAY_ARGS)
    _, doc_all, _, _ = _daily(capsys, *args)

    listed_paths = [
        files["claude", "hidden"],
        files["codex", "hidden"],
        files["pi", "hidden"],
        files["antigravity", "hidden"].parents[2],
    ]
    world.exclude(tmp_path, folders=listed_paths)

    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"], doc["excluded_sessions"]) == (0, "", True, 4)
    open_ids = {CLAUDE_OPEN, CODEX_OPEN, PI_OPEN, AGY_OPEN}
    assert (doc["increments"], doc["observations"], doc["unallocated"]) == _facts_of(
        doc_all, open_ids
    )
    for secret in (
        *map(str, listed_paths),
        str(files["claude", "hidden_subagent"]),
        str(files["codex", "hidden_archived"]),
        CLAUDE_HIDDEN,
        CODEX_HIDDEN,
        PI_HIDDEN,
        AGY_HIDDEN,
    ):
        assert secret not in out
        assert secret not in err


def test_ringleader_fork_and_moved_archive_are_skipped(tmp_path, capsys):
    roots, _files = _build_all_agents(tmp_path)
    fork_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    fork_file = _jsonl(
        roots["pi"] / "proj" / f"2026-07-01T22-05-00.000Z_{fork_id}.jsonl",
        *_pi_rows(fork_id, 55),
    )
    moved_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    original_path = tmp_path.resolve() / "old-store" / "proj" / f"{moved_id}.jsonl"
    archived_file = _jsonl(
        roots["claude"] / "archived-proj" / f"{moved_id}.jsonl",
        _claude_row(moved_id, 66, "m-moved"),
    )
    reg = {
        **registry.empty_registry(),
        "threads": [
            {
                "sessionId": fork_id,
                "source": "pi",
                "file": str(fork_file),
                "lineage": {
                    "source": {"agent": "pi", "nativeId": PI_HIDDEN},
                    "target": {"agent": "pi", "nativeId": fork_id},
                },
            }
        ],
        "archived": [
            {
                "sessionId": moved_id,
                "source": "claude-code",
                "originalPath": str(original_path),
                "archivePath": str(archived_file),
            }
        ],
    }
    paths.default_registry().parent.mkdir(parents=True, exist_ok=True)
    paths.default_registry().write_text(json.dumps(reg), encoding="utf-8")

    world.exclude(
        tmp_path,
        sessions=[("pi", PI_HIDDEN)],
        folders=[original_path],
    )

    args = (
        "--source",
        "claude",
        "exclusive",
        str(roots["claude"]),
        "--source",
        "pi",
        "exclusive",
        str(roots["pi"]),
        *DAY_ARGS,
    )
    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"]) == (0, "", True)
    seen_ids = {row["session_id"] for row in doc["increments"]}
    assert fork_id not in seen_ids
    assert PI_HIDDEN not in seen_ids
    assert moved_id not in seen_ids
    assert {CLAUDE_OPEN, PI_OPEN}.issubset(seen_ids)
    assert doc["excluded_sessions"] == 3
    for secret in (PI_HIDDEN, fork_id, moved_id, str(original_path), str(archived_file)):
        assert secret not in out
        assert secret not in err


def test_listed_file_is_never_opened_with_chmod_000_control(tmp_path, capsys):
    roots, files = _build_all_agents(tmp_path)
    target = files["claude", "hidden"]
    args = ("--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS)
    target.chmod(0o000)
    try:
        # Control: without exclusion list, Slugline attempts to open it and fails.
        code_ctl, doc_ctl, _out_ctl, _err_ctl = _daily(capsys, *args)
        assert code_ctl == 1
        assert doc_ctl["complete"] is False
        assert doc_ctl["day_complete"] is True
        assert doc_ctl["undated_gaps"] == 1
        assert any(d["code"] == "source_unavailable" for d in doc_ctl["coverage"][0]["diagnostics"])

        # With exclusion list: never opened, succeeds cleanly.
        world.exclude(tmp_path, sessions=[("claude-code", CLAUDE_HIDDEN)])
        code, doc, out, err = _daily(capsys, *args)
        assert (
            code,
            err,
            doc["complete"],
            doc["day_complete"],
            doc["undated_gaps"],
            doc["excluded_sessions"],
        ) == (
            0,
            "",
            True,
            True,
            0,
            1,
        )
        assert [row["session_id"] for row in doc["increments"]] == [CLAUDE_OPEN]
        assert CLAUDE_HIDDEN not in out
    finally:
        target.chmod(0o600)


def test_listed_folder_counts_multiple_sessions_and_unreadable_folder_reports_null(
    tmp_path, capsys
):
    roots, _files = _build_all_agents(tmp_path)
    extra_id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    _jsonl(
        roots["claude"] / "proj" / f"{extra_id}.jsonl",
        _claude_row(extra_id, 25, "m-extra"),
    )
    proj_dir = roots["claude"] / "proj"
    world.exclude(tmp_path, folders=[proj_dir])
    args = (
        "--source",
        "claude",
        "exclusive",
        str(roots["claude"]),
        "--source",
        "pi",
        "exclusive",
        str(roots["pi"]),
        *DAY_ARGS,
    )

    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"]) == (0, "", True)
    assert doc["excluded_sessions"] == 3
    assert [row["excluded_sessions"] for row in doc["coverage"]] == [3, 0]
    assert str(proj_dir) not in out

    # Whole root listed counts all distinct sessions inside (live + archived codex counts once).
    world.exclude(tmp_path, folders=[roots["codex"]])
    code_root, doc_root, _out_root, err_root = _daily(
        capsys, "--source", "codex", "exclusive", str(roots["codex"]), *DAY_ARGS
    )
    assert (code_root, err_root, doc_root["complete"], doc_root["excluded_sessions"]) == (
        0,
        "",
        True,
        2,
    )

    # Unreadable listed folder: cannot count -> null for source and total, complete stays True.
    world.exclude(tmp_path, folders=[proj_dir])
    proj_dir.chmod(0o000)
    try:
        code_unreadable, doc_unreadable, _out_u, err_u = _daily(capsys, *args)
        assert (code_unreadable, err_u, doc_unreadable["complete"]) == (0, "", True)
        assert doc_unreadable["excluded_sessions"] is None
        assert [row["excluded_sessions"] for row in doc_unreadable["coverage"]] == [None, 0]
    finally:
        proj_dir.chmod(0o700)


def test_same_session_in_two_sources_counts_once_in_total(tmp_path, capsys):
    roots, _files = _build_all_agents(tmp_path)
    second_codex = tmp_path.resolve() / "codex-copy"
    shutil.copytree(roots["codex"], second_codex)
    world.exclude(tmp_path, sessions=[("codex", CODEX_HIDDEN)])

    code, doc, _out, err = _daily(
        capsys,
        "--source",
        "codex",
        "exclusive",
        str(roots["codex"]),
        "--source",
        "codex",
        "exclusive",
        str(second_codex),
        *DAY_ARGS,
    )
    assert (code, err, doc["complete"]) == (0, "", True)
    assert [row["excluded_sessions"] for row in doc["coverage"]] == [1, 1]
    assert doc["excluded_sessions"] == 1


def test_other_diagnostic_on_listed_session_keeps_fault_but_redacts_path(
    tmp_path, capsys, monkeypatch
):
    roots, files = _build_all_agents(tmp_path)
    link = roots["claude"] / "proj" / f"link-{CLAUDE_HIDDEN}.jsonl"
    link.symlink_to(files["claude", "hidden"])
    world.exclude(tmp_path, sessions=[("claude-code", CLAUDE_HIDDEN)])

    # Also test a non-EXCLUDED diagnostic whose source holds a listed ID (e.g. UNSAFE_PATH).
    real_read = daily_cli.read_usage

    def with_unsafe_on_listed(batch, *, exclude_file=None):
        result = real_read(batch, exclude_file=exclude_file)
        first = result.coverage[0]
        extra = UsageDiagnostic(UsageCode.UNSAFE_PATH, link, None, None)
        patched = UsageCoverage(first.agent, first.root, False, (*first.diagnostics, extra))
        return UsageRead(result.facts, (patched, *result.coverage[1:]), False)

    monkeypatch.setattr(daily_cli, "read_usage", with_unsafe_on_listed)
    code, doc, out, err = _daily(
        capsys, "--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS
    )
    assert (code, err, doc["complete"], doc["day_complete"], doc["undated_gaps"]) == (
        1,
        "",
        False,
        True,
        1,
    )
    assert doc["coverage"][0]["diagnostics"] == [
        {
            "code": "unsafe_path",
            "source": None,
            "record_line": None,
            "record_timestamp_ms": None,
        }
    ]
    assert CLAUDE_HIDDEN not in out
    assert str(link) not in out

    # Also verify --exclude-id redacts a non-EXCLUDED diagnostic on that harness.
    world.exclude(tmp_path)
    code_flag, doc_flag, _out_flag, err_flag = _daily(
        capsys,
        "--source",
        "claude",
        "exclusive",
        str(roots["claude"]),
        "--exclude-id",
        "claude",
        CLAUDE_HIDDEN,
        *DAY_ARGS,
    )
    assert (code_flag, err_flag, doc_flag["complete"], doc_flag["day_complete"]) == (
        1,
        "",
        False,
        True,
    )
    assert doc_flag["coverage"][0]["diagnostics"] == [
        {
            "code": "unsafe_path",
            "source": None,
            "record_line": None,
            "record_timestamp_ms": None,
        }
    ]


def test_real_symlink_for_listed_session_never_leaks_path_or_id(tmp_path, capsys):
    roots, files = _build_all_agents(tmp_path)
    target = tmp_path.resolve() / "elsewhere.jsonl"
    target.write_text("{}\n", encoding="utf-8")
    files["claude", "hidden"].unlink()
    files["claude", "hidden"].symlink_to(target)
    world.exclude(tmp_path, sessions=[("claude-code", CLAUDE_HIDDEN)])

    code, doc, out, err = _daily(
        capsys, "--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS
    )
    assert (err, doc is not None) == ("", True)
    assert code in (0, 1)
    assert CLAUDE_HIDDEN not in out
    assert str(files["claude", "hidden"]) not in out
    assert CLAUDE_HIDDEN not in err


def test_exclude_file_always_passed_has_mode_0600_and_is_removed_on_success_refusal_interrupt(
    tmp_path, capsys, monkeypatch
):
    roots, _files = _build_all_agents(tmp_path)
    args = ("--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS)
    seen: list[tuple[Path, int]] = []
    real_read = daily_cli.read_usage

    def spy(batch, *, exclude_file=None):
        assert exclude_file is not None
        path = Path(exclude_file)
        seen.append((path, stat.S_IMODE(path.stat().st_mode)))
        return real_read(batch, exclude_file=exclude_file)

    monkeypatch.setattr(daily_cli, "read_usage", spy)

    # 1. Success without configured list: exclude_file still passed, 0600, removed after.
    code, doc, _out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"]) == (0, "", True)
    assert len(seen) == 1
    assert seen[0][1] == 0o600
    assert not seen[0][0].exists()

    # 2. Refusal by Slugline (invalid --exclude-id format): stops run, temp file removed.
    code_bad, doc_bad, out_bad, err_bad = _daily(
        capsys, *args, "--exclude-id", "claude", "bad.jsonl"
    )
    assert (code_bad, doc_bad, out_bad) == (1, None, "")
    assert "the usage reader failed (InvalidArgumentError)" in err_bad
    assert "exclusion list" in err_bad
    assert len(seen) == 2
    assert not seen[1][0].exists()

    # 3. Interruption (KeyboardInterrupt during read_usage): temp file removed.
    interrupted_paths: list[Path] = []

    def interrupt(_batch, *, exclude_file=None):
        assert exclude_file is not None
        interrupted_paths.append(Path(exclude_file))
        raise KeyboardInterrupt

    monkeypatch.setattr(daily_cli, "read_usage", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["usage", "daily", *args])
    assert len(interrupted_paths) == 1
    assert not interrupted_paths[0].exists()


def test_temp_file_removed_on_sigterm(tmp_path):
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    ready = tmp_path / "ready"
    script = (
        "import time\n"
        "from pathlib import Path\n"
        "from ringleader.usage import daily_cli\n"
        "payload = {'version': 1, 'sessions': [], 'paths': []}\n"
        "with daily_cli._temp_exclude_file(payload) as p:\n"
        f"    Path({str(ready)!r}).write_text(str(p))\n"
        "    time.sleep(30)\n"
    )
    env = {**os.environ, "TMPDIR": str(temp_dir)}
    proc = subprocess.Popen([sys.executable, "-c", script], env=env)
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        temp_file = Path(ready.read_text())
        assert temp_file.exists()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
        assert not temp_file.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_unreadable_exclusion_list_stops_before_opening_store(tmp_path, capsys, monkeypatch):
    roots, _files = _build_all_agents(tmp_path)
    world.exclude(tmp_path).write_text("{broken json", encoding="utf-8")

    def no_read(*_args, **_kwargs):
        pytest.fail("read_usage must not be called when exclusion list is unreadable")

    monkeypatch.setattr(daily_cli, "read_usage", no_read)
    code, doc, out, err = _daily(
        capsys, "--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS
    )
    assert (code, doc, out) == (1, None, "")
    assert "cannot use the exclusion list" in err


def test_uncheckable_listed_path_does_not_leak_in_stderr(tmp_path, capsys):
    roots, _files = _build_all_agents(tmp_path)
    secret_parent = tmp_path.resolve() / "secret-parent-dir"
    secret_parent.mkdir()
    secret_child = secret_parent / "secret-session-file.jsonl"
    world.exclude(tmp_path, folders=[secret_child])
    secret_parent.chmod(0o000)
    try:
        code, doc, out, err = _daily(
            capsys, "--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS
        )
        assert (code, doc, out) == (1, None, "")
        assert "secret-parent-dir" not in err
        assert "secret-session-file" not in err
        assert "secret-parent-dir" not in out
    finally:
        secret_parent.chmod(0o700)


def test_whole_root_excluded_and_mixed_still_refuse_batch(tmp_path, capsys):
    roots, _files = _build_all_agents(tmp_path)
    for admission in ("excluded", "mixed_or_unknown"):
        code, doc, _out, err = _daily(
            capsys,
            "--source",
            "claude",
            "exclusive",
            str(roots["claude"]),
            "--source",
            "codex",
            admission,
            str(roots["codex"]),
            *DAY_ARGS,
        )
        assert (
            code,
            err,
            doc["complete"],
            doc["day_complete"],
            doc["undated_gaps"],
            doc["excluded_sessions"],
        ) == (1, "", False, False, 0, 0)
        assert [(row["day_complete"], row["undated_gaps"]) for row in doc["coverage"]] == [
            (False, 0),
            (False, 0),
        ]
        assert [row["diagnostics"][0]["code"] for row in doc["coverage"]] == [
            "conflicting_admission",
            admission,
        ]
        assert doc["increments"] == []
        assert doc["observations"] == []


def test_listed_session_in_misnamed_file_is_dropped_counted_and_warned(tmp_path, capsys):
    roots, _files = _build_all_agents(tmp_path)
    other_claude = "dddddddd-1111-4111-8111-111111111111"
    other_codex = "dddddddd-2222-4222-8222-222222222222"
    other_pi = "dddddddd-3333-4333-8333-333333333333"
    only_misnamed_id = "eeeeeeee-1111-4111-8111-111111111111"
    only_misnamed_file_id = "eeeeeeee-2222-4222-8222-222222222222"
    # Copies of hidden sessions stored under unrelated file names (no registry entry).
    misnamed_claude = _jsonl(
        roots["claude"] / "proj" / f"{other_claude}.jsonl",
        _claude_row(CLAUDE_HIDDEN, 42, "m-copy"),
    )
    only_misnamed_claude = _jsonl(
        roots["claude"] / "proj" / f"{only_misnamed_file_id}.jsonl",
        _claude_row(only_misnamed_id, 45, "m-only"),
    )
    misnamed_codex = _jsonl(
        roots["codex"] / "sessions/2026/07/01" / f"rollout-2026-07-01T22-10-00-{other_codex}.jsonl",
        *_codex_rows(CODEX_HIDDEN, 43),
    )
    misnamed_pi = _jsonl(
        roots["pi"] / "proj" / f"2026-07-01T22-10-00.000Z_{other_pi}.jsonl",
        *_pi_rows(PI_HIDDEN, 44),
    )
    world.exclude(
        tmp_path,
        sessions=[
            ("claude-code", CLAUDE_HIDDEN),
            ("claude-code", only_misnamed_id),
            ("codex", CODEX_HIDDEN),
        ],
    )
    args = (
        "--source",
        "claude",
        "exclusive",
        str(roots["claude"]),
        "--source",
        "codex",
        "exclusive",
        str(roots["codex"]),
        "--source",
        "pi",
        "exclusive",
        str(roots["pi"]),
        "--exclude-id",
        "pi",
        PI_HIDDEN,
        *DAY_ARGS,
    )
    code, doc, out, err = _daily(capsys, *args)
    assert (code, doc["complete"]) == (0, True)
    # Each hidden session with both its own file and a misnamed copy counts once;
    # the session present only in a misnamed file also counts once.
    assert doc["excluded_sessions"] == 4
    assert [row["excluded_sessions"] for row in doc["coverage"]] == [2, 1, 1]
    assert {row["session_id"] for row in doc["increments"]} == {CLAUDE_OPEN, CODEX_OPEN, PI_OPEN}
    assert {row["session_id"] for row in doc["observations"]} == {CODEX_OPEN}
    assert "another name" in err
    assert "path" in err
    for secret in (
        CLAUDE_HIDDEN,
        only_misnamed_id,
        CODEX_HIDDEN,
        str(misnamed_claude),
        str(only_misnamed_claude),
        str(misnamed_codex),
        str(misnamed_pi),
        other_claude,
        only_misnamed_file_id,
        other_codex,
        other_pi,
    ):
        assert secret not in out
        assert secret not in err


def test_slugline_error_message_names_error_class_and_only_mentions_list_when_in_use(
    tmp_path, capsys, monkeypatch
):
    roots, _files = _build_all_agents(tmp_path)
    args = ("--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS)

    def fail_io(_batch, *, exclude_file=None):
        assert exclude_file is not None
        raise IoError("cannot stat /secret/path/here", path=Path("/secret/path/here"))

    monkeypatch.setattr(daily_cli, "read_usage", fail_io)

    # No exclusion list in use: names error class, does not blame exclusion list, leaks no path.
    code, doc, out, err = _daily(capsys, *args)
    assert (code, doc, out) == (1, None, "")
    assert "the usage reader failed (IoError)" in err
    assert "no report was made" in err
    assert "exclusion list" not in err
    assert "/secret/path/here" not in err

    # With exclusion list in use: names error class and mentions exclusion list, leaks no path.
    world.exclude(tmp_path, sessions=[("claude-code", CLAUDE_HIDDEN)])
    code_with, doc_with, out_with, err_with = _daily(capsys, *args)
    assert (code_with, doc_with, out_with) == (1, None, "")
    assert "the usage reader failed (IoError)" in err_with
    assert "no report was made" in err_with
    assert "exclusion list" in err_with
    assert "/secret/path/here" not in err_with
    assert CLAUDE_HIDDEN not in err_with


def test_subagent_exclusions_direct_parent_root_and_misnamed_claude(tmp_path, capsys):
    root = tmp_path.resolve()
    claude_root = root / "claude"
    codex_root = root / "codex"
    pi_root = root / "pi"

    claude_parent = "11111111-aaaa-4aaa-8aaa-111111111111"
    claude_other_dir = "11111111-bbbb-4bbb-8bbb-111111111111"
    codex_parent = "22222222-aaaa-4aaa-8aaa-222222222221"
    codex_child = "22222222-aaaa-4aaa-8aaa-222222222222"
    codex_root_listed = "22222222-bbbb-4bbb-8bbb-222222222221"
    codex_mid_unlisted = "22222222-bbbb-4bbb-8bbb-222222222222"
    codex_grandchild = "22222222-bbbb-4bbb-8bbb-222222222223"
    codex_open = "22222222-cccc-4ccc-8ccc-222222222221"
    pi_parent = "33333333-aaaa-4aaa-8aaa-333333333331"
    pi_child = "33333333-aaaa-4aaa-8aaa-333333333332"

    # Claude subagent in a differently named directory (so Slugline opens it, Python must catch parent).
    _jsonl(
        claude_root / "proj" / claude_other_dir / "subagents/agent-deadbeef.jsonl",
        {
            "type": "assistant",
            "agentId": "deadbeef",
            "sessionId": claude_parent,
            "isSidechain": True,
            "cwd": CWD,
            "timestamp": "2026-07-01T22:01:00Z",
            "message": {"id": "m-csub", "usage": {"input_tokens": 11}},
        },
    )
    # Codex direct parent listed + child.
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-00-00-{codex_parent}.jsonl",
        *_codex_rows(codex_parent, 20),
    )
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-01-00-{codex_child}.jsonl",
        *_codex_rows(
            codex_child, 21, parent_id=codex_parent, root_id=codex_parent, via_thread_spawn=True
        ),
    )
    # Codex grandchild with listed root and unlisted intermediate parent (intermediate absent from read).
    _jsonl(
        codex_root
        / "sessions/2026/07/01"
        / f"rollout-2026-07-01T22-02-00-{codex_grandchild}.jsonl",
        *_codex_rows(codex_grandchild, 22, parent_id=codex_mid_unlisted, root_id=codex_root_listed),
    )
    # Codex open control session.
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-03-00-{codex_open}.jsonl",
        *_codex_rows(codex_open, 23),
    )
    # Pi listed parent + direct subagent.
    _jsonl(
        pi_root / "proj" / f"2026-07-01T22-00-00.000Z_{pi_parent}.jsonl",
        *_pi_rows(pi_parent, 30),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T22-01-00.000Z_{pi_child}.jsonl",
        *_pi_rows(pi_child, 31, parent_id=pi_parent),
    )

    args = (
        "--source",
        "claude",
        "exclusive",
        str(claude_root),
        "--source",
        "codex",
        "exclusive",
        str(codex_root),
        "--source",
        "pi",
        "exclusive",
        str(pi_root),
        *DAY_ARGS,
    )

    # Control: without exclusion list, all subagents appear with their parent_session_id.
    code_ctl, doc_ctl, _out_ctl, err_ctl = _daily(capsys, *args)
    assert (code_ctl, err_ctl, doc_ctl["complete"], doc_ctl["day_complete"]) == (0, "", True, True)
    ctl_parents = {
        (r["harness"], r["session_id"]): r["parent_session_id"] for r in doc_ctl["increments"]
    }
    assert ctl_parents == {
        ("claude", "deadbeef"): claude_parent,
        ("codex", codex_parent): None,
        ("codex", codex_child): codex_parent,
        ("codex", codex_grandchild): codex_mid_unlisted,
        ("codex", codex_open): None,
        ("pi", pi_parent): None,
        ("pi", pi_child): pi_parent,
    }

    # With exclusion list (using uppercase IDs to verify case-insensitive matching).
    world.exclude(
        tmp_path,
        sessions=[
            ("claude-code", claude_parent.upper()),
            ("codex", codex_parent.upper()),
            ("codex", codex_root_listed.upper()),
            ("pi", pi_parent.upper()),
        ],
    )
    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert [r["session_id"] for r in doc["increments"]] == [codex_open]
    assert [r["session_id"] for r in doc["observations"]] == [codex_open]
    assert [row["excluded_sessions"] for row in doc["coverage"]] == [1, 3, 2]
    assert doc["excluded_sessions"] == 6
    for secret in (
        claude_parent,
        claude_parent.upper(),
        codex_parent,
        codex_parent.upper(),
        codex_root_listed,
        codex_root_listed.upper(),
        pi_parent,
        pi_parent.upper(),
    ):
        assert secret not in out
        assert secret not in err


def test_subagent_exclusions_via_exclude_id_flag_and_case_insensitive(tmp_path, capsys):
    root = tmp_path.resolve()
    codex_root = root / "codex"
    codex_parent = "55555555-aaaa-4aaa-8aaa-555555555551"
    codex_child = "55555555-aaaa-4aaa-8aaa-555555555552"
    codex_open = "55555555-aaaa-4aaa-8aaa-555555555553"

    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-01-00-{codex_child}.jsonl",
        *_codex_rows(codex_child, 10, parent_id=codex_parent),
    )
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-02-00-{codex_open}.jsonl",
        *_codex_rows(codex_open, 12),
    )
    base_args = ("--source", "codex", "exclusive", str(codex_root), *DAY_ARGS)

    # Control without --exclude-id.
    code_ctl, doc_ctl, _out_ctl, err_ctl = _daily(capsys, *base_args)
    assert (code_ctl, err_ctl) == (0, "")
    assert {r["session_id"] for r in doc_ctl["increments"]} == {codex_child, codex_open}

    # Exclude parent via --exclude-id in uppercase.
    code, doc, _out, err = _daily(capsys, *base_args, "--exclude-id", "codex", codex_parent.upper())
    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert [r["session_id"] for r in doc["increments"]] == [codex_open]
    assert [r["session_id"] for r in doc["observations"]] == [codex_open]
    assert doc["excluded_sessions"] == 1
    assert doc["coverage"][0]["excluded_sessions"] == 1
    assert codex_parent not in json.dumps(doc["increments"])
    assert codex_parent not in json.dumps(doc["observations"])
    assert codex_parent not in err
    assert codex_parent.upper() not in err


def test_pi_chain_of_two_codex_without_root_broken_chain_and_cycle(tmp_path, capsys):
    root = tmp_path.resolve()
    pi_root = root / "pi"
    codex_root = root / "codex"

    pi_root_id = "66666666-1111-4111-8111-666666666661"
    pi_mid_id = "66666666-1111-4111-8111-666666666662"
    pi_leaf_id = "66666666-1111-4111-8111-666666666663"
    pi_cyc_a = "66666666-2222-4222-8222-666666666661"
    pi_cyc_b = "66666666-2222-4222-8222-666666666662"
    codex_root_id = "77777777-1111-4111-8111-777777777771"
    codex_mid_id = "77777777-1111-4111-8111-777777777772"
    codex_leaf_id = "77777777-1111-4111-8111-777777777773"
    codex_missing_mid = "77777777-2222-4222-8222-777777777771"
    codex_orphan = "77777777-2222-4222-8222-777777777772"
    codex_cyc_a = "77777777-3333-4333-8333-777777777771"
    codex_cyc_b = "77777777-3333-4333-8333-777777777772"

    _jsonl(
        pi_root / "proj" / f"2026-07-01T10-00-00.000Z_{pi_root_id}.jsonl",
        *_pi_rows(pi_root_id, 1),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T10-05-00.000Z_{pi_mid_id}.jsonl",
        *_pi_rows(
            pi_mid_id,
            2,
            parent_id=pi_root_id,
            timestamp="2026-07-01T10:05:00Z",
            timestamp_ms=1782900300000,
        ),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T22-05-00.000Z_{pi_leaf_id}.jsonl",
        *_pi_rows(pi_leaf_id, 3, parent_id=pi_mid_id.upper()),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T22-06-00.000Z_{pi_cyc_a}.jsonl",
        *_pi_rows(pi_cyc_a, 4, parent_id=pi_cyc_b),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T22-07-00.000Z_{pi_cyc_b}.jsonl",
        *_pi_rows(pi_cyc_b, 5, parent_id=pi_cyc_a),
    )

    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-01-00-{codex_mid_id}.jsonl",
        *_codex_rows(codex_mid_id, 6, parent_id=codex_root_id),
    )
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-02-00-{codex_leaf_id}.jsonl",
        *_codex_rows(codex_leaf_id, 7, parent_id=codex_mid_id),
    )
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-03-00-{codex_orphan}.jsonl",
        *_codex_rows(codex_orphan, 8, parent_id=codex_missing_mid),
    )
    # Cycle attached to excluded root: codex_cyc_a <-> codex_cyc_b, with codex_cyc_b.root_session = codex_root_id.
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-04-00-{codex_cyc_a}.jsonl",
        *_codex_rows(codex_cyc_a, 9, parent_id=codex_cyc_b),
    )
    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-05-00-{codex_cyc_b}.jsonl",
        *_codex_rows(codex_cyc_b, 10, parent_id=codex_cyc_a, root_id=codex_root_id),
    )

    args = (
        "--source",
        "pi",
        "exclusive",
        str(pi_root),
        "--source",
        "codex",
        "exclusive",
        str(codex_root),
        *DAY_ARGS,
    )

    # Control: without exclusion list, all asked-day sessions appear.
    code_ctl, doc_ctl, _out_ctl, err_ctl = _daily(capsys, *args)
    assert (code_ctl, err_ctl, doc_ctl["complete"], doc_ctl["day_complete"]) == (0, "", True, True)
    assert {r["session_id"] for r in doc_ctl["increments"]} == {
        pi_root_id,
        pi_leaf_id,
        pi_cyc_a,
        pi_cyc_b,
        codex_mid_id,
        codex_leaf_id,
        codex_orphan,
        codex_cyc_a,
        codex_cyc_b,
    }

    # Exclude pi_root_id and codex_root_id: chains and excluded-root cycle caught; unexcluded cycle and orphan kept.
    world.exclude(
        tmp_path,
        sessions=[("pi", pi_root_id), ("codex", codex_root_id)],
    )
    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert {r["session_id"] for r in doc["increments"]} == {pi_cyc_a, pi_cyc_b, codex_orphan}
    assert {r["session_id"] for r in doc["observations"]} == {codex_orphan}
    # pi: pi_root_id + pi_mid_id + pi_leaf_id (3); codex: mid + leaf + cyc_a + cyc_b (4)
    assert [row["excluded_sessions"] for row in doc["coverage"]] == [3, 4]
    assert doc["excluded_sessions"] == 7
    for secret in (pi_root_id, codex_root_id):
        assert secret not in out
        assert secret not in err


def test_folder_and_path_excluded_parent_skips_cross_dir_subagent_and_suppresses_diagnostics(
    tmp_path, capsys
):
    root = tmp_path.resolve()
    codex_root = root / "codex"
    pi_root = root / "pi"

    codex_parent = "88888888-1111-4111-8111-888888888881"
    codex_child = "88888888-1111-4111-8111-888888888882"
    codex_open = "88888888-1111-4111-8111-888888888883"
    pi_parent = "88888888-2222-4222-8222-888888888881"
    pi_child = "88888888-2222-4222-8222-888888888882"

    # Codex parent in 2026/07/01 folder; child in 2026/07/02 folder AND child also has an invalid_usage line.
    day1_dir = codex_root / "sessions/2026/07/01"
    _jsonl(
        day1_dir / f"rollout-2026-07-01T21-00-00-{codex_parent}.jsonl",
        *_codex_rows(codex_parent, 10),
    )
    child_file = _jsonl(
        codex_root / "sessions/2026/07/02" / f"rollout-2026-07-02T01-00-00-{codex_child}.jsonl",
        *_codex_rows(codex_child, 15, parent_id=codex_parent),
        {
            "type": "event_msg",
            "timestamp": "2026-07-02T01:05:00Z",
            "payload": {"type": "token_count", "info": {}},
        },
    )
    _jsonl(
        codex_root / "sessions/2026/07/02" / f"rollout-2026-07-02T02-00-00-{codex_open}.jsonl",
        *_codex_rows(codex_open, 20),
    )
    # Pi parent excluded by exact file path; child in subagents/.
    pi_parent_file = _jsonl(
        pi_root / "proj" / f"2026-07-01T22-00-00.000Z_{pi_parent}.jsonl",
        *_pi_rows(pi_parent, 30),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T22-01-00.000Z_{pi_child}.jsonl",
        *_pi_rows(pi_child, 35, parent_id=pi_parent),
    )

    args = (
        "--source",
        "codex",
        "exclusive",
        str(codex_root),
        "--source",
        "pi",
        "exclusive",
        str(pi_root),
        *DAY_ARGS,
    )

    # Control: without exclusion list, both children appear and child_file's invalid_usage makes day_complete False.
    code_ctl, doc_ctl, _out_ctl, err_ctl = _daily(capsys, *args)
    assert (code_ctl, err_ctl, doc_ctl["complete"], doc_ctl["day_complete"]) == (
        1,
        "",
        False,
        False,
    )
    assert {r["session_id"] for r in doc_ctl["increments"]} >= {codex_child, codex_open, pi_child}
    assert any(
        d["code"] == "invalid_usage" and d["source"] == str(child_file)
        for d in doc_ctl["coverage"][0]["diagnostics"]
    )

    # Exclude Codex day1_dir (folder) and Pi parent file (path): both children skipped, child diagnostic suppressed.
    world.exclude(tmp_path, folders=[day1_dir, pi_parent_file])
    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"], doc["day_complete"], doc["undated_gaps"]) == (
        0,
        "",
        True,
        True,
        0,
    )
    assert [r["session_id"] for r in doc["increments"]] == [codex_open]
    assert [row["diagnostics"] for row in doc["coverage"]] == [[], []]
    assert [row["excluded_sessions"] for row in doc["coverage"]] == [2, 2]
    assert doc["excluded_sessions"] == 4
    for secret in (codex_parent, codex_child, str(child_file), pi_parent, str(pi_parent_file)):
        assert secret not in out
        assert secret not in err


def test_cross_agent_id_and_short_exclude_id_do_not_falsely_drop_other_harness(tmp_path, capsys):
    root = tmp_path.resolve() / "projmarker"
    codex_root = root / "codex"
    pi_root = root / "pi"

    shared_parent = "99999999-1111-4111-8111-999999999991"
    codex_child = "99999999-1111-4111-8111-999999999992"
    pi_child = "99999999-2222-4222-8222-999999999992"

    _jsonl(
        codex_root / "sessions/2026/07/01" / f"rollout-2026-07-01T22-01-00-{codex_child}.jsonl",
        *_codex_rows(codex_child, 10, parent_id=shared_parent),
    )
    _jsonl(
        pi_root / "proj/subagents" / f"2026-07-01T22-01-00.000Z_{pi_child}.jsonl",
        *_pi_rows(pi_child, 20, parent_id=shared_parent),
    )

    args = (
        "--source",
        "codex",
        "exclusive",
        str(codex_root),
        "--source",
        "pi",
        "exclusive",
        str(pi_root),
        *DAY_ARGS,
    )

    # Excluding codex:shared_parent drops codex_child but keeps pi_child (different harness).
    world.exclude(tmp_path, sessions=[("codex", shared_parent)])
    code, doc, _out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert [(r["harness"], r["session_id"]) for r in doc["increments"]] == [("pi", pi_child)]
    assert [row["excluded_sessions"] for row in doc["coverage"]] == [1, 0]

    # An --exclude-id matching a path ancestor ("projmarker") does not drop facts in Python via path_only.
    world.exclude(tmp_path)
    code2, doc2, _out2, err2 = _daily(capsys, *args, "--exclude-id", "codex", "projmarker")
    assert (code2, err2, doc2["complete"], doc2["day_complete"]) == (0, "", True, True)
    assert {(r["harness"], r["session_id"]) for r in doc2["increments"]} == {
        ("codex", codex_child),
        ("pi", pi_child),
    }


def test_re_review_regressions_derived_redaction_unreadable_sibling_folder_and_claude_subagent_path(
    tmp_path, capsys, monkeypatch
):
    root = tmp_path.resolve()
    codex_root = root / "codex"
    claude_root = root / "claude"

    # 1. Unreadable excluded folder + readable excluded folder in the same Codex source:
    #    readable folder's parent still seeds subagent exclusion, AND parent copy in archived_sessions is also dropped.
    codex_parent = "abababab-1111-4111-8111-abababababa1"
    codex_child = "abababab-1111-4111-8111-abababababa2"
    codex_open = "abababab-1111-4111-8111-abababababa3"
    unreadable_dir = codex_root / "sessions/2026/06/30"
    unreadable_dir.mkdir(parents=True)
    readable_dir = codex_root / "sessions/2026/07/01"
    _jsonl(
        readable_dir / f"rollout-2026-07-01T21-00-00-{codex_parent}.jsonl",
        *_codex_rows(codex_parent, 10),
    )
    _jsonl(
        codex_root / "archived_sessions" / f"rollout-2026-07-01T22-01-00-{codex_parent}.jsonl",
        *_codex_rows(codex_parent, 10),
    )
    _jsonl(
        codex_root / "sessions/2026/07/02" / f"rollout-2026-07-02T01-00-00-{codex_child}.jsonl",
        *_codex_rows(codex_child, 15, parent_id=codex_parent),
    )
    _jsonl(
        codex_root / "sessions/2026/07/02" / f"rollout-2026-07-02T02-00-00-{codex_open}.jsonl",
        *_codex_rows(codex_open, 20),
    )

    # 2. Excluding a single Claude subagent file by path does NOT exclude its parent or sibling subagent.
    claude_parent = "cdcdcdcd-1111-4111-8111-cdcdcdcdcdc1"
    sub_one = _jsonl(
        claude_root / "proj" / claude_parent / "subagents/agent-1111.jsonl",
        {
            "type": "assistant",
            "agentId": "1111",
            "sessionId": claude_parent,
            "isSidechain": True,
            "cwd": CWD,
            "timestamp": "2026-07-01T22:01:00Z",
            "message": {"id": "m-s1", "usage": {"input_tokens": 5}},
        },
    )
    _jsonl(
        claude_root / "proj" / claude_parent / "subagents/agent-2222.jsonl",
        {
            "type": "assistant",
            "agentId": "2222",
            "sessionId": claude_parent,
            "isSidechain": True,
            "cwd": CWD,
            "timestamp": "2026-07-01T22:02:00Z",
            "message": {"id": "m-s2", "usage": {"input_tokens": 6}},
        },
    )

    world.exclude(tmp_path, folders=[unreadable_dir, readable_dir, sub_one])
    unreadable_dir.chmod(0o000)
    try:
        code, doc, out, err = _daily(
            capsys,
            "--source",
            "codex",
            "exclusive",
            str(codex_root),
            "--source",
            "claude",
            "exclusive",
            str(claude_root),
            *DAY_ARGS,
        )
    finally:
        unreadable_dir.chmod(0o700)

    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert doc["excluded_sessions"] is None
    assert doc["coverage"][0]["excluded_sessions"] is None
    assert {(r["harness"], r["session_id"]) for r in doc["increments"]} == {
        ("codex", codex_open),
        ("claude", "2222"),
    }
    assert codex_parent not in out
    assert codex_child not in out

    # 3. Cross-agent derived fork (pi excluded -> claude derived fork) still redacts Claude diagnostics.
    pi_secret = "efefefef-1111-4111-8111-efefefefefe1"
    claude_fork = "efefefef-2222-4222-8222-efefefefefe2"
    fork_link = claude_root / "proj" / f"link-{claude_fork}.jsonl"
    reg = {
        **registry.empty_registry(),
        "threads": [
            {
                "sessionId": claude_fork,
                "source": "claude-code",
                "file": str(claude_root / "proj" / f"{claude_fork}.jsonl"),
                "lineage": {
                    "source": {"agent": "pi", "nativeId": pi_secret},
                    "target": {"agent": "claude-code", "nativeId": claude_fork},
                },
            }
        ],
    }
    paths.default_registry().parent.mkdir(parents=True, exist_ok=True)
    paths.default_registry().write_text(json.dumps(reg), encoding="utf-8")
    world.exclude(tmp_path, sessions=[("pi", pi_secret)])

    real_read = daily_cli.read_usage

    def with_derived_diag(batch, *, exclude_file=None):
        result = real_read(batch, exclude_file=exclude_file)
        first = result.coverage[0]
        extra = UsageDiagnostic(UsageCode.UNSAFE_PATH, fork_link, None, None)
        patched = UsageCoverage(first.agent, first.root, False, (*first.diagnostics, extra))
        return UsageRead(result.facts, (patched, *result.coverage[1:]), False)

    monkeypatch.setattr(daily_cli, "read_usage", with_derived_diag)
    code_d, doc_d, out_d, err_d = _daily(
        capsys, "--source", "claude", "exclusive", str(claude_root), *DAY_ARGS
    )
    assert (code_d, err_d, doc_d["complete"]) == (1, "", False)
    assert doc_d["coverage"][0]["diagnostics"] == [
        {
            "code": "unsafe_path",
            "source": None,
            "record_line": None,
            "record_timestamp_ms": None,
        }
    ]
    assert claude_fork not in out_d
    assert pi_secret not in out_d


def _workflow_store(tmp_path: Path) -> tuple[Path, str, str]:
    root = tmp_path.resolve() / "claude"
    parent = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
    orphan_parent = "aaaaaaaa-2222-4222-8222-aaaaaaaaaaaa"
    _jsonl(root / "-proj" / f"{parent}.jsonl", _claude_row(parent, 100, "m-main"))
    workflows = Path("subagents/workflows")
    for sid, relative, agent, tokens in (
        (parent, workflows / "run-1/agent-a1.jsonl", "a1", 10),
        (parent, workflows / "step.jsonl", "a2", 20),
        (orphan_parent, workflows / "run-1/agent-a3.jsonl", "a3", 40),
    ):
        _jsonl(
            root / "-proj" / sid / relative,
            _claude_row(sid, tokens, f"m-{agent}") | {"agentId": agent, "isSidechain": True},
        )
    return root, parent, orphan_parent


def test_excluded_codex_root_counts_sessions_in_real_worker_folders(tmp_path, capsys):
    root = tmp_path.resolve() / "codex"
    worker = "worker-" + "a" * 32
    for folder, sid in [
        (f"sessions/{worker}", CODEX_HIDDEN),
        (f"sessions/{worker}/extra", CODEX_OPEN),
        (f"archived_sessions/{worker}", CODEX_OPEN),
        ("sessions/worker-" + "C" * 32, CODEX_OPEN),
    ]:
        _jsonl(
            root / folder / "2026/07/01" / f"rollout-2026-07-01T22-00-00-{sid}.jsonl",
            *_codex_rows(sid, 10),
        )
    _jsonl(
        root
        / "sessions"
        / worker
        / "2026/07/02"
        / f"rollout-2026-07-02T22-00-00-{CODEX_HIDDEN}_{CODEX_OPEN}.jsonl",
        *_codex_rows(CODEX_HIDDEN, 10),
    )
    (root / "sessions" / ("worker-" + "b" * 32)).symlink_to(
        root / "archived_sessions" / worker, target_is_directory=True
    )
    world.exclude(tmp_path, folders=[root])

    code, doc, _out, err = _daily(capsys, "--source", "codex", "exclusive", str(root), *DAY_ARGS)

    assert (code, err, doc["day_complete"]) == (0, "", True)
    assert (doc["excluded_sessions"], doc["coverage"][0]["excluded_sessions"]) == (1, 1)


def _codex_worker_store(tmp_path: Path, store: str) -> tuple[Path, Path]:
    root = tmp_path.resolve() / "codex"
    worker = root / store / ("worker-" + "a" * 32)
    dated = "2026/07/01" if store == "sessions" else ""
    (root / "sessions").mkdir(parents=True)
    for folder, sid, tokens in (
        (root / store, CODEX_OPEN, 100),
        (worker, CODEX_HIDDEN, 7),
    ):
        _jsonl(
            folder / dated / f"rollout-2026-07-01T22-00-00-{sid}.jsonl",
            *_codex_rows(sid, tokens),
        )
    return root, worker


@pytest.mark.parametrize("store", ["sessions", "archived_sessions"])
def test_codex_worker_session_counts_beside_a_flat_one(tmp_path, capsys, store):
    root, _worker = _codex_worker_store(tmp_path, store)
    code, doc, _out, err = _daily(capsys, "--source", "codex", "exclusive", str(root), *DAY_ARGS)
    assert (code, err, doc["day_complete"]) == (0, "", True)
    assert sorted((r["session_id"], r["tokens"]["input_tokens"]) for r in doc["increments"]) == [
        (CODEX_OPEN, 100),
        (CODEX_HIDDEN, 7),
    ]


@pytest.mark.parametrize("store", ["sessions", "archived_sessions"])
@pytest.mark.parametrize("by", ["id", "folder"])
def test_excluded_codex_worker_session_leaves_the_flat_one(tmp_path, capsys, store, by):
    root, worker = _codex_worker_store(tmp_path, store)
    listed = {"sessions": [("codex", CODEX_HIDDEN)]} if by == "id" else {"folders": [worker]}
    world.exclude(tmp_path, **listed)
    code, doc, _out, err = _daily(capsys, "--source", "codex", "exclusive", str(root), *DAY_ARGS)
    assert (code, err, doc["day_complete"], doc["excluded_sessions"]) == (0, "", True, 1)
    assert {r["session_id"] for r in doc["increments"]} == {CODEX_OPEN}


def test_excluded_codex_worker_rollout_diagnostics_count_the_thread_once(
    tmp_path, capsys, monkeypatch
):
    root = tmp_path.resolve() / "codex"
    folder = root / "sessions" / ("worker-" + "a" * 32)
    files = [
        _jsonl(folder / "2026/07/01" / name, *_codex_rows(CODEX_HIDDEN, 10))
        for name in (
            f"rollout-2026-07-01T22-00-00-{CODEX_HIDDEN}.jsonl",
            f"rollout-2026-07-01T22-01-00-{CODEX_HIDDEN}_{CODEX_OPEN}.jsonl",
        )
    ]
    world.exclude(tmp_path, sessions=[("codex", CODEX_HIDDEN)])

    def worker_exclusions(batch, *, exclude_file=None):
        diagnostics = tuple(UsageDiagnostic(UsageCode.EXCLUDED, path, None, None) for path in files)
        return UsageRead((), (UsageCoverage(batch[0].agent, root, True, diagnostics),), True)

    monkeypatch.setattr(daily_cli, "read_usage", worker_exclusions)
    code, doc, _out, err = _daily(capsys, "--source", "codex", "exclusive", str(root), *DAY_ARGS)

    assert (code, err, doc["day_complete"]) == (0, "", True)
    assert (doc["excluded_sessions"], doc["coverage"][0]["excluded_sessions"]) == (1, 1)


def test_claude_workflow_agents_count_once_under_their_parent(tmp_path, capsys):
    root, parent, orphan_parent = _workflow_store(tmp_path)
    code, doc, _out, err = _daily(capsys, "--source", "claude", "exclusive", str(root), *DAY_ARGS)
    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert sorted(
        (
            r["session_id"],
            r["parent_session_id"],
            r["root_session_id"],
            r["tokens"]["input_tokens"],
        )
        for r in doc["increments"]
    ) == [
        ("a1", parent, parent, 10),
        ("a2", parent, parent, 20),
        ("a3", orphan_parent, orphan_parent, 40),
        (parent, None, None, 100),
    ]


@pytest.mark.parametrize(
    ("listed", "kept", "excluded"),
    [
        ("parent", ["a3"], 1),
        ("workflow", ["a3", "parent"], 1),
        ("project", [], 2),
    ],
)
def test_claude_workflow_agents_follow_exclusions(tmp_path, capsys, listed, kept, excluded):
    root, parent, _orphan_parent = _workflow_store(tmp_path)
    if listed == "parent":
        world.exclude(tmp_path, sessions=[("claude", parent)])
    else:
        project = root / "-proj"
        folder = project / parent / "subagents/workflows" if listed == "workflow" else project
        world.exclude(tmp_path, folders=[folder])
    code, doc, _out, err = _daily(capsys, "--source", "claude", "exclusive", str(root), *DAY_ARGS)
    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert sorted(r["session_id"] for r in doc["increments"]) == sorted(
        parent if sid == "parent" else sid for sid in kept
    )
    assert doc["excluded_sessions"] == excluded


def _antigravity_store(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "antigravity"
    for sid in (AGY_OPEN, AGY_HIDDEN):
        _jsonl(root / "brain" / sid / ".system_generated/logs/transcript_full.jsonl", _agy_row(400))
    (root / "conversations").mkdir()
    with sqlite3.connect(root / "conversations" / f"{AGY_OPEN}.db") as db:
        db.execute("CREATE TABLE trajectory_metadata_blob(id TEXT PRIMARY KEY, data BLOB)")
        size = bytes([len(AGY_HIDDEN)])
        links = b"\x2a" + size + AGY_HIDDEN.encode() + b"\x32" + size + AGY_HIDDEN.encode()
        db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (links,))
    db.close()
    return root


def test_antigravity_subagent_names_its_parent_and_follows_its_exclusion(tmp_path, capsys):
    root = _antigravity_store(tmp_path)
    args = ("--source", "antigravity", "exclusive", str(root), *DAY_ARGS)
    code, doc, _out, err = _daily(capsys, *args)
    assert (code, err, doc["day_complete"]) == (0, "", True)
    assert {
        r["session_id"]: (r["parent_session_id"], r["root_session_id"]) for r in doc["unallocated"]
    } == {AGY_OPEN: (AGY_HIDDEN, AGY_HIDDEN), AGY_HIDDEN: (None, None)}

    world.exclude(tmp_path, sessions=[("antigravity", AGY_HIDDEN)])
    code, doc, out, err = _daily(capsys, *args)
    assert (code, err, doc["complete"], doc["day_complete"]) == (0, "", True, True)
    assert (doc["unallocated"], doc["excluded_sessions"]) == ([], 2)
    assert AGY_HIDDEN not in out


@pytest.mark.parametrize("totals", [False, True])
@pytest.mark.parametrize("fault", ["index", "row", "journal", "folder"])
def test_unreadable_antigravity_metadata_makes_day_incomplete(tmp_path, capsys, fault, totals):
    root = _antigravity_store(tmp_path)
    index = root / "conversation_summaries.db"
    if fault == "folder":
        (root / "conversations").rename(tmp_path / "moved")
        (root / "conversations").symlink_to(tmp_path / "moved")
    elif fault == "row":
        with sqlite3.connect(index) as db:
            db.execute(
                "CREATE TABLE conversation_summaries"
                "(conversation_id TEXT, parent_conversation_id TEXT)"
            )
            db.execute("INSERT INTO conversation_summaries VALUES (x'ff', ?)", (AGY_HIDDEN,))
        db.close()
    else:
        index.write_bytes(b"not a database" * 100 if fault == "index" else b"")
        if fault == "journal":
            index.with_name(index.name + "-journal").write_bytes(b"pending")
    world.exclude(tmp_path, sessions=[("claude", CLAUDE_HIDDEN)])
    args = ["--source", "antigravity", "exclusive", str(root), *DAY_ARGS]
    code, doc, _out, _err = _daily(capsys, *args, *(["--totals"] if totals else []))
    assert (code, doc["complete"], doc["day_complete"]) == (1, False, False)
    assert doc["coverage"][0]["day_complete"] is False


def test_one_unreadable_antigravity_conversation_database_is_a_single_gap(tmp_path, capsys):
    root = _antigravity_store(tmp_path)
    (root / "conversations" / f"{AGY_OPEN}.db").write_bytes(b"not a database" * 100)
    world.exclude(tmp_path, sessions=[("claude", CLAUDE_HIDDEN)])
    code, doc, _out, _err = _daily(
        capsys, "--source", "antigravity", "exclusive", str(root), *DAY_ARGS
    )
    assert (code, doc["complete"], doc["day_complete"], doc["undated_gaps"]) == (1, False, True, 1)
    assert [r["session_id"] for r in doc["unallocated"]] == [AGY_HIDDEN]


def test_excluded_claude_original_is_never_opened_when_copies_collide(
    tmp_path, capsys, monkeypatch
):
    root = tmp_path.resolve() / "claude"
    orig_id = "55555555-5555-4555-8555-555555555555"
    copy_a = "11111111-1111-4111-8111-111111111111"
    copy_b = "99999999-9999-4999-8999-999999999999"

    orig_file = _jsonl(
        root / "proj" / f"{orig_id}.jsonl",
        _claude_row(orig_id, 100, "msg-shared"),
    )
    copy_a_file = _jsonl(
        root / "proj" / f"{copy_a}.jsonl",
        {**_claude_row(copy_a, 100, "msg-shared"), "requestSessionId": orig_id},
    )
    copy_b_file = _jsonl(
        root / "proj" / f"{copy_b}.jsonl",
        {**_claude_row(copy_b, 100, "msg-shared"), "requestSessionId": orig_id},
    )

    scanned_paths: list[Path] = []
    real_scan = daily_cli._scan_claude_copied_rows

    def spy_scan(
        path: Path, targets: dict[int, tuple[str, str]]
    ) -> tuple[set[tuple[str, int, str]], set[str]]:
        scanned_paths.append(path)
        return real_scan(path, targets)

    monkeypatch.setattr(daily_cli, "_scan_claude_copied_rows", spy_scan)
    world.exclude(tmp_path, sessions=[("claude-code", orig_id)])
    orig_file.chmod(0o000)
    try:
        code, doc, out, err = _daily(
            capsys,
            "--source",
            "claude",
            "exclusive",
            str(root),
            *DAY_ARGS,
            "--totals",
        )
        assert (code, err) == (0, "")
        assert (doc["complete"], doc["day_complete"], doc["excluded_sessions"]) == (True, True, 1)
        assert scanned_paths == [copy_a_file, copy_b_file]
        assert [(r["session_id"], r["input"], r["requests"]) for r in doc["totals"]] == [
            (copy_a, 100, 1)
        ]
        assert orig_id not in out
        assert orig_id not in err
        assert str(orig_file) not in out
        assert str(orig_file) not in err
    finally:
        orig_file.chmod(0o600)


def test_mixed_excluded_claude_file_is_not_reopened_on_second_look(tmp_path, capsys, monkeypatch):
    from dataclasses import replace

    from slugline import Agent, SessionKey

    root = tmp_path.resolve() / "claude"
    orig_id = "55555555-5555-4555-8555-555555555555"
    mixed_id = "11111111-1111-4111-8111-111111111111"
    hidden_id = "22222222-2222-4222-8222-222222222222"

    orig_file = _jsonl(
        root / "proj" / f"{orig_id}.jsonl",
        _claude_row(orig_id, 100, "msg-shared"),
    )
    mixed_file = _jsonl(
        root / "proj" / f"{mixed_id}.jsonl",
        {**_claude_row(mixed_id, 100, "msg-shared"), "requestSessionId": orig_id},
    )

    real_read = daily_cli.read_usage

    def with_mixed_hidden(batch, *, exclude_file=None):
        result = real_read(batch, exclude_file=exclude_file)
        mixed_fact = next(f for f in result.facts if f.source == mixed_file)
        hidden_fact = replace(
            mixed_fact,
            session=SessionKey(Agent.CLAUDE, hidden_id),
            native_event_id="msg-hidden",
        )
        return UsageRead((*result.facts, hidden_fact), result.coverage, result.complete)

    scanned_paths: list[Path] = []
    real_scan = daily_cli._scan_claude_copied_rows

    def spy_scan(
        path: Path, targets: dict[int, tuple[str, str]]
    ) -> tuple[set[tuple[str, int, str]], set[str]]:
        scanned_paths.append(path)
        return real_scan(path, targets)

    monkeypatch.setattr(daily_cli, "read_usage", with_mixed_hidden)
    monkeypatch.setattr(daily_cli, "_scan_claude_copied_rows", spy_scan)
    world.exclude(tmp_path, sessions=[("claude-code", hidden_id)])
    code, doc, out, err = _daily(
        capsys,
        "--source",
        "claude",
        "exclusive",
        str(root),
        *DAY_ARGS,
        "--totals",
    )
    assert code == 0
    assert (doc["complete"], doc["day_complete"], doc["excluded_sessions"]) == (True, True, 1)
    assert scanned_paths == [orig_file]
    assert mixed_file not in scanned_paths
    assert [(r["session_id"], r["input"], r["requests"]) for r in doc["totals"]] == [
        (mixed_id, 100, 1)
    ]
    assert hidden_id not in out
    assert hidden_id not in err
