from __future__ import annotations

import json
import subprocess
from pathlib import Path

from ringleader.commands import analyze, tokens, usage
from ringleader.usage import daily_cli


def _claude_row(  # noqa: PLR0913 -- test data-builder helper, one arg per fixture field
    session_id: str,
    uuid: str,
    msg_id: str,
    req_id: str,
    *,
    cwd: str,
    inp: int,
    out: int,
    ts: str = "2026-10-05T10:00:00.000Z",
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "type": "assistant",
        "uuid": uuid,
        "parentUuid": None,
        "sessionId": session_id,
        "requestId": req_id,
        "timestamp": ts,
        "cwd": cwd,
        "message": {
            "id": msg_id,
            "model": "claude-sonnet-4-5-20250929",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        },
    }
    if extra:
        row.update(extra)
    return row


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", str(path)],
        check=True,
        stdin=subprocess.DEVNULL,
    )


def _setup_world(tmp_path: Path, monkeypatch) -> tuple[Path, dict[str, str], dict[str, Path]]:
    claude_config = tmp_path / "claude_config"
    claude_dir = claude_config / "projects"
    codex_dir = tmp_path / "codex_sessions"
    codex_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    monkeypatch.delenv("SESSION_TRACKER_PROJECTS_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_config))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(state_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    orig_id = "22222222-2222-4222-8222-222222222222"
    before_id = "11111111-1111-4111-8111-111111111111"
    after_id = "33333333-3333-4333-8333-333333333333"
    repos = {
        "before": tmp_path / "repos" / "repo-before",
        "orig": tmp_path / "repos" / "repo-orig",
        "after": tmp_path / "repos" / "repo-after",
    }
    for repo in repos.values():
        _init_repo(repo)

    orig_shared = _claude_row(
        orig_id, "u-orig", "msg-orig", "req-orig", cwd=str(repos["orig"]), inp=1000, out=200
    )
    before_copy = _claude_row(
        before_id,
        "u-before-copy",
        "msg-orig",
        "req-orig",
        cwd=str(repos["before"]),
        inp=1000,
        out=200,
        extra={"requestSessionId": orig_id},
    )
    before_own = _claude_row(
        before_id,
        "u-before-own",
        "msg-before",
        "req-before",
        cwd=str(repos["before"]),
        inp=300,
        out=50,
        ts="2026-10-05T10:05:00.000Z",
    )
    after_copy = _claude_row(
        after_id,
        "u-after-copy",
        "msg-orig",
        "req-orig",
        cwd=str(repos["after"]),
        inp=1000,
        out=200,
        extra={"forkedFrom": {"sessionId": orig_id, "messageUuid": "u-orig"}},
    )
    after_own = _claude_row(
        after_id,
        "u-after-own",
        "msg-after",
        "req-after",
        cwd=str(repos["after"]),
        inp=400,
        out=60,
        ts="2026-10-05T10:10:00.000Z",
    )

    _write_jsonl(claude_dir / "-before" / f"{before_id}.jsonl", [before_copy, before_own])
    _write_jsonl(claude_dir / "-orig" / f"{orig_id}.jsonl", [orig_shared])
    _write_jsonl(claude_dir / "-after" / f"{after_id}.jsonl", [after_copy, after_own])
    return claude_dir, {"before": before_id, "orig": orig_id, "after": after_id}, repos


def test_daily_local_tokens_session_and_analyze_agree_on_copied_claude_messages(
    tmp_path, monkeypatch, capsys
):
    claude_dir, ids, repos = _setup_world(tmp_path, monkeypatch)
    expected = {ids["orig"]: 1200, ids["before"]: 350, ids["after"]: 460}

    assert (
        daily_cli.cmd_daily(
            [
                "--source",
                "claude",
                "exclusive",
                str(claude_dir.resolve()),
                "--day",
                "2026-10-05",
                "--zone",
                "UTC",
                "--totals",
            ],
            "rl usage daily",
        )
        == 0
    )
    daily_doc = json.loads(capsys.readouterr().out)
    daily_by_session = {
        row["session_id"]: row["input"] + row["output"] + row["cache_read"] + row["cache_write"]
        for row in daily_doc["totals"]
    }
    assert daily_by_session == expected

    assert (
        usage.local_summary(
            ["--source", "claude", "--all", "--by", "session", "--json"], prog="rl usage local"
        )
        == 0
    )
    local_sess = json.loads(capsys.readouterr().out)
    local_by_session = {
        next(sid for sid in ids.values() if row["key"].startswith(sid[:8])): row["tokens"]
        for row in local_sess["rows"]
    }
    assert local_by_session == expected
    assert local_sess["total_tokens"] == sum(expected.values())

    assert (
        usage.local_summary(
            ["--source", "claude", "--all", "--by", "project", "--json"], prog="rl usage local"
        )
        == 0
    )
    local_proj = {row["key"]: row["tokens"] for row in json.loads(capsys.readouterr().out)["rows"]}
    assert local_proj == {
        str(repos["orig"]): 1200,
        str(repos["before"]): 350,
        str(repos["after"]): 460,
    }

    assert (
        usage.local_summary(
            ["--source", "claude", "--all", "--by", "repo", "--json"], prog="rl usage local"
        )
        == 0
    )
    local_repo = json.loads(capsys.readouterr().out)
    local_repo_by_name = {Path(row["key"]).name: row["tokens"] for row in local_repo["rows"]}
    assert local_repo_by_name == {
        "repo-orig": 1200,
        "repo-before": 350,
        "repo-after": 460,
    }
    assert local_repo["total_tokens"] == sum(expected.values())

    assert tokens.cmd_tokens(["--all", "--by", "session", "--json"]) == 0
    tokens_doc = json.loads(capsys.readouterr().out)
    tokens_by_session = {
        next(sid for sid in ids.values() if row["key"].startswith(sid[:8])): row["tokens"]
        for row in tokens_doc["rows"]
    }
    assert tokens_by_session == expected

    for sid, expected_total in expected.items():
        assert usage.cmd_usage(["session", sid, "--json"]) == 0
        sess_doc = json.loads(capsys.readouterr().out)
        assert sess_doc["session_id"] == sid
        assert sess_doc["tokens"] == expected_total

    index_dir = tmp_path / "analysis-index"
    assert (
        analyze.cmd_analyze(
            ["--source", "claude", "--all", "--by", "folder", "--json", "--index", str(index_dir)]
        )
        == 0
    )
    analyze_doc = json.loads(capsys.readouterr().out)
    analyze_by_folder = {
        row["key"]: row["tokens"]["total"] for row in analyze_doc["rollups"]["folder"]
    }
    assert analyze_by_folder == {
        str(repos["orig"]): 1200,
        str(repos["before"]): 350,
        str(repos["after"]): 460,
    }
    assert analyze_doc["totals"]["tokens"]["total"] == sum(expected.values())

    assert (
        daily_cli.cmd_daily(
            [
                "--source",
                "claude",
                "exclusive",
                str(claude_dir.resolve()),
                "--day",
                "2026-10-05",
                "--zone",
                "UTC",
                "--folder",
                str(repos["before"]),
                "--totals",
            ],
            "rl usage daily",
        )
        == 0
    )
    daily_scoped = json.loads(capsys.readouterr().out)
    assert sum(r["input"] + r["output"] for r in daily_scoped["totals"]) == 350

    assert (
        analyze.cmd_analyze(
            [
                str(repos["before"]),
                "--source",
                "claude",
                "--all",
                "--json",
                "--no-refresh",
                "--index",
                str(index_dir),
            ]
        )
        == 0
    )
    analyze_scoped = json.loads(capsys.readouterr().out)
    assert analyze_scoped["totals"]["tokens"]["total"] == 350

    for sid, expected_total in expected.items():
        assert (
            analyze.cmd_analyze(
                ["session", sid, "--json", "--no-refresh", "--index", str(index_dir)]
            )
            == 0
        )
        detail_doc = json.loads(capsys.readouterr().out)
        assert detail_doc["session_id"] == sid
        assert detail_doc["tokens"]["total"] == expected_total


def test_archived_original_beats_live_fork_in_usage_and_analyze(tmp_path, monkeypatch, capsys):
    claude_dir, ids, repos = _setup_world(tmp_path, monkeypatch)
    orig_id = ids["orig"]
    live_orig = claude_dir / "-orig" / f"{orig_id}.jsonl"
    archived_orig = tmp_path / "state" / "ringleader" / "archive" / "-orig" / f"{orig_id}.jsonl"
    archived_orig.parent.mkdir(parents=True, exist_ok=True)
    archived_orig.write_bytes(live_orig.read_bytes())
    live_orig.unlink()

    expected = {orig_id: 1200, ids["before"]: 350, ids["after"]: 460}
    assert (
        usage.local_summary(
            ["--source", "claude", "--all", "--archived", "--by", "session", "--json"],
            prog="rl usage local",
        )
        == 0
    )
    local_doc = json.loads(capsys.readouterr().out)
    local_by_session = {
        next(sid for sid in ids.values() if row["key"].startswith(sid[:8])): row["tokens"]
        for row in local_doc["rows"]
    }
    assert local_by_session == expected

    index_dir = tmp_path / "analysis-index"
    assert (
        analyze.cmd_analyze(
            [
                "--source",
                "claude",
                "--all",
                "--archived",
                "--by",
                "folder",
                "--json",
                "--index",
                str(index_dir),
            ]
        )
        == 0
    )
    analyze_doc = json.loads(capsys.readouterr().out)
    analyze_by_folder = {
        row["key"]: row["tokens"]["total"] for row in analyze_doc["rollups"]["folder"]
    }
    assert analyze_by_folder == {
        str(repos["orig"]): 1200,
        str(repos["before"]): 350,
        str(repos["after"]): 460,
    }


def _turn_rows(  # noqa: PLR0913 -- test data-builder helper, one arg per fixture field
    session_id: str,
    prefix: str,
    *,
    parent_uuid: str | None,
    count: int,
    cwd: str,
    request_session_id: str | None = None,
    with_tool: bool = False,
) -> tuple[list[dict[str, object]], str | None]:
    rows: list[dict[str, object]] = []
    prev = parent_uuid
    for i in range(count):
        u_uuid = f"{prefix}-u-{i}"
        a_uuid = f"{prefix}-a-{i}"
        rows.append(
            {
                "type": "user",
                "uuid": u_uuid,
                "parentUuid": prev,
                "sessionId": session_id,
                "timestamp": f"2026-10-05T10:{i:02d}:00.000Z",
                "cwd": cwd,
                "message": {"role": "user", "content": f"prompt {prefix} {i}"},
            }
        )
        content: list[dict[str, object]] = [{"type": "text", "text": "ok"}]
        if with_tool and i == 0:
            content.append(
                {
                    "type": "tool_use",
                    "id": f"tool-{prefix}-{i}",
                    "name": "Bash",
                    "input": {"command": "ls"},
                }
            )
        extra = {"requestSessionId": request_session_id} if request_session_id else None
        asst = _claude_row(
            session_id,
            a_uuid,
            f"msg-{prefix}-{i}",
            f"req-{prefix}-{i}",
            cwd=cwd,
            inp=100,
            out=20,
            ts=f"2026-10-05T10:{i:02d}:05.000Z",
            extra=extra,
        )
        asst["parentUuid"] = u_uuid
        msg = asst["message"]
        assert isinstance(msg, dict)
        msg["content"] = content
        rows.append(asst)
        prev = a_uuid
        if with_tool and i == 0:
            tr_uuid = f"{prefix}-tr-{i}"
            rows.append(
                {
                    "type": "user",
                    "uuid": tr_uuid,
                    "parentUuid": a_uuid,
                    "sessionId": session_id,
                    "timestamp": f"2026-10-05T10:{i:02d}:06.000Z",
                    "cwd": cwd,
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": f"tool-{prefix}-{i}",
                                "content": "ok",
                            }
                        ],
                    },
                }
            )
            prev = tr_uuid
    return rows, prev


def test_current_form_fork_keeps_original_user_messages_in_analyze_session(
    tmp_path, monkeypatch, capsys
):
    claude_config = tmp_path / "claude_config"
    claude_dir = claude_config / "projects"
    codex_dir = tmp_path / "codex_sessions"
    codex_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    monkeypatch.delenv("SESSION_TRACKER_PROJECTS_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_config))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(state_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    orig_id = "99999999-9999-4999-8999-999999999999"
    before_id = "11111111-1111-4111-8111-111111111111"
    after_id = "ffffffff-ffff-4fff-8fff-ffffffffffff"

    orig_rows, _ = _turn_rows(
        orig_id, "orig", parent_uuid=None, count=4, cwd="/w/p", with_tool=True
    )
    before_copied, before_tail = _turn_rows(
        before_id,
        "orig",
        parent_uuid=None,
        count=4,
        cwd="/w/p",
        request_session_id=orig_id,
        with_tool=True,
    )
    before_own, _ = _turn_rows(before_id, "bef", parent_uuid=before_tail, count=2, cwd="/w/p")
    after_copied, after_tail = _turn_rows(
        after_id,
        "orig",
        parent_uuid=None,
        count=4,
        cwd="/w/p",
        request_session_id=orig_id,
        with_tool=True,
    )
    after_own, _ = _turn_rows(after_id, "aft", parent_uuid=after_tail, count=2, cwd="/w/p")

    _write_jsonl(claude_dir / "-w-p" / f"{before_id}.jsonl", [*before_copied, *before_own])
    _write_jsonl(claude_dir / "-w-p" / f"{orig_id}.jsonl", orig_rows)
    _write_jsonl(claude_dir / "-w-p" / f"{after_id}.jsonl", [*after_copied, *after_own])

    index_dir = tmp_path / "analysis-index"
    assert (
        analyze.cmd_analyze(["--source", "claude", "--all", "--json", "--index", str(index_dir)])
        == 0
    )
    capsys.readouterr()

    counts = {}
    for sid in (orig_id, before_id, after_id):
        assert (
            analyze.cmd_analyze(
                ["session", sid, "--json", "--no-refresh", "--index", str(index_dir)]
            )
            == 0
        )
        doc = json.loads(capsys.readouterr().out)
        counts[sid] = (doc["user_messages"]["unlabelled"], doc["tokens"]["total"])

    assert counts == {
        orig_id: (4, 480),
        before_id: (2, 240),
        after_id: (2, 240),
    }
