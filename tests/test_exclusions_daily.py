"""Exclusion-list behaviour for `rl usage daily` across all supported Slugline agents."""

from __future__ import annotations

import json
import os
import shutil
import signal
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


def _codex_rows(sid: str, tokens: int) -> tuple[dict, ...]:
    return (
        {"type": "session_meta", "payload": {"id": sid, "cwd": CWD}},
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


def _pi_rows(sid: str, tokens: int) -> tuple[dict, ...]:
    return (
        {"type": "session", "version": 3, "id": sid, "cwd": CWD},
        {
            "type": "message",
            "id": f"m-{sid}",
            "timestamp": "2026-07-01T22:01:00Z",
            "message": {
                "role": "assistant",
                "timestamp": 1782943260000,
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
        assert any(d["code"] == "source_unavailable" for d in doc_ctl["coverage"][0]["diagnostics"])

        # With exclusion list: never opened, succeeds cleanly.
        world.exclude(tmp_path, sessions=[("claude-code", CLAUDE_HIDDEN)])
        code, doc, out, err = _daily(capsys, *args)
        assert (code, err, doc["complete"], doc["excluded_sessions"]) == (0, "", True, 1)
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
        extra = UsageDiagnostic(UsageCode.UNSAFE_PATH, link, None)
        patched = UsageCoverage(first.agent, first.root, False, (*first.diagnostics, extra))
        return UsageRead(result.facts, (patched, *result.coverage[1:]), False)

    monkeypatch.setattr(daily_cli, "read_usage", with_unsafe_on_listed)
    code, doc, out, err = _daily(
        capsys, "--source", "claude", "exclusive", str(roots["claude"]), *DAY_ARGS
    )
    assert (code, err, doc["complete"]) == (1, "", False)
    assert doc["coverage"][0]["diagnostics"] == [
        {"code": "unsafe_path", "source": None, "record_line": None}
    ]
    assert CLAUDE_HIDDEN not in out
    assert str(link) not in out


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
        assert (code, err, doc["complete"], doc["excluded_sessions"]) == (1, "", False, 0)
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
