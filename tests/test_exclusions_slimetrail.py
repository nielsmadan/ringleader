"""End-to-end exclusion tests against the real slimetrail 0.5.0 binary on synthetic stores."""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from ringleader import paths, registry, slimetrail
from ringleader.picker import transcripts
from ringleader.resume import Scope
from ringleader.slug import slugify

import cleanup_world as world
from cleanup_world import rl, rl_json, session_id


def _real_slimetrail() -> Path:
    try:
        binary = slimetrail.staged_binary()
    except slimetrail.SlimetrailNotStaged:
        pytest.skip("no slimetrail binary staged for this platform")
    reported = slimetrail.version(binary)
    assert reported is not None and slimetrail.supports_exclusions(reported), (
        f"expected staged slimetrail >= 0.5.0, got {reported!r} at {binary}"
    )
    return binary


def _wait_for_background_refresh(index_dir: Path, timeout: float = 15.0) -> None:
    """Wait until slimetrail's search-refresh queue drains and its index is settled."""
    queue = index_dir / "search-refresh-queue.json"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not queue.exists():
            return
        try:
            data = json.loads(queue.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.05)
            continue
        if not data.get("jobs"):
            return
        time.sleep(0.05)
    pytest.fail(f"slimetrail background refresh did not finish within {timeout}s")


@pytest.fixture
def synthetic_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point every home, XDG, and agent store variable at `tmp_path` so Ringleader and
    the real slimetrail 0.5.0 binary read only synthetic stores and a throwaway index."""
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "xdg-data"
    config = tmp_path / "xdg-config"
    cache = tmp_path / "xdg-cache"
    for folder in (data, config, cache):
        folder.mkdir()

    claude_dir = home / ".claude"
    codex_dir = home / ".codex"
    pi_dir = home / ".pi" / "agent"
    cursor_dir = home / ".cursor"

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(claude_dir / "projects"))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(codex_dir / "sessions"))
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(codex_dir / "sqlite"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))
    monkeypatch.setenv("PI_SESSIONS_DIR", str(pi_dir / "sessions"))
    monkeypatch.setenv("FACTORY_HOME_OVERRIDE", str(home))
    monkeypatch.setenv("CURSOR_CONFIG_DIR", str(cursor_dir))
    monkeypatch.setenv("CURSOR_DATA_DIR", str(cursor_dir))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    for var in (
        "SLIMETRAIL_CONFIG",
        "DEVIN_SESSIONS_DIR",
        "ANTIGRAVITY_DATA_DIR",
        "PI_CODING_AGENT_SESSION_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "tmp").mkdir()
    try:
        yield home
    finally:
        if (index_dir := data / "slimetrail").is_dir():
            _wait_for_background_refresh(index_dir)


def _write_claude_session(
    sid: str,
    cwd: str,
    word: str,
    *,
    subagent_word: str | None = None,
) -> Path:
    base = {"sessionId": sid, "cwd": cwd, "timestamp": "2026-09-01T10:00:00Z"}
    path = Path(os.environ["SESSION_TRACKER_PROJECTS_DIR"]) / slugify(cwd) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {**base, "type": "user", "uuid": f"{sid}-0", "message": {"role": "user", "content": word}},
        {
            **base,
            "type": "assistant",
            "uuid": f"{sid}-1",
            "message": {"role": "assistant", "content": f"reply about {word}"},
        },
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    if subagent_word is not None:
        sub = path.with_suffix("") / "subagents" / "agent-sub1.jsonl"
        sub.parent.mkdir(parents=True, exist_ok=True)
        sub_rec = {
            **base,
            "type": "user",
            "uuid": f"{sid}-sub-0",
            "message": {"role": "user", "content": subagent_word},
        }
        sub.write_text(json.dumps(sub_rec) + "\n", encoding="utf-8")
    return path


def _write_codex_session(sid: str, cwd: str, word: str) -> Path:
    name = f"rollout-2026-09-01T10-00-00-{sid}.jsonl"
    path = Path(os.environ["CODEX_SESSIONS_DIR"]) / "2026" / "09" / "01" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"id": sid, "cwd": cwd, "timestamp": "2026-09-01T10:00:00Z", "source": "cli"}
    records = [
        {"type": "session_meta", "payload": meta},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "text", "text": word}],
            },
        },
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _index_contains(index_dir: Path, needle: str) -> list[str]:
    if not index_dir.is_dir():
        return []
    raw = needle.encode("utf-8")
    return [
        str(p.relative_to(index_dir))
        for p in sorted(index_dir.rglob("*"))
        if p.is_file() and raw in p.read_bytes()
    ]


def _run_background_index_to_completion(binary: Path, agents: tuple[str, ...]) -> None:
    started: list[slimetrail.subprocess.Popen[bytes]] = []

    def capture_spawn(argv: list[str]) -> slimetrail.subprocess.Popen[bytes]:
        proc = slimetrail._detached(argv)
        started.append(proc)
        return proc

    slimetrail.start_index(agents, binary=binary, spawn=capture_spawn, settle=0.2)
    assert len(started) == 1
    try:
        assert started[0].wait(timeout=30) == 0
    finally:
        if started[0].poll() is None:
            started[0].terminate()
            started[0].wait(timeout=5)


def test_real_slimetrail_leaves_out_listed_session_and_never_indexes_it(
    synthetic_world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binary = _real_slimetrail()
    cwd = str(tmp_path / "proj")
    open_id = session_id("claude-code", "open-real")
    hidden_id = session_id("claude-code", "hidden-real")
    open_word = "emerald-open-token-71"
    hidden_word = "crimson-secret-token-92"

    _write_claude_session(open_id, cwd, open_word)
    _write_claude_session(hidden_id, cwd, hidden_word)
    assert rl(capsys, "session", "refresh")[0] == 0
    world.exclude(tmp_path, sessions=[("claude-code", hidden_id)])

    # Listed session is not found; unlisted session is found; no secret ID in output
    code_hidden, doc_hidden = rl_json(capsys, "session", "search", "--content", hidden_word)
    assert code_hidden == 0
    assert doc_hidden["incomplete"] is False
    assert doc_hidden["matches"] == []
    assert any(d["code"] == "sessions_excluded" for d in doc_hidden["diagnostics"])
    assert hidden_id not in json.dumps(doc_hidden)

    code_text, out_text, err_text = rl(capsys, "session", "search", "--content", open_word)
    assert code_text == 0
    assert open_id in out_text
    assert "exclusion list were left out" in out_text
    assert hidden_id not in out_text
    assert hidden_id not in err_text

    # Resume picker transcript search leaves out listed session and finds unlisted session
    seam = transcripts.default_transcript_search()
    hidden_outcome = transcripts.run(
        seam,
        transcripts.request(hidden_word, Scope.ALL, cwd, ("claude-code",)),
        seam.new_runner(),
    )
    assert isinstance(hidden_outcome, slimetrail.SearchOutcome)
    assert hidden_outcome.hits == ()
    assert hidden_outcome.incomplete is False
    assert hidden_outcome.excluded is True

    open_outcome = transcripts.run(
        seam,
        transcripts.request(open_word, Scope.ALL, cwd, ("claude-code",)),
        seam.new_runner(),
    )
    assert isinstance(open_outcome, slimetrail.SearchOutcome)
    assert [h.id for h in open_outcome.hits] == [open_id]

    # Wait for slimetrail's own background refresh AND run detached `slimetrail index`
    index_dir = slimetrail.index_dir()
    _wait_for_background_refresh(index_dir)
    assert _index_contains(index_dir, hidden_word) == []

    _run_background_index_to_completion(binary, ("claude-code",))
    assert _index_contains(index_dir, hidden_word) == []
    assert _index_contains(index_dir, open_word) != []

    # State exclude file is private (0600)
    state_file = paths.slimetrail_exclusions_path()
    assert state_file.is_file()
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    # Control without the list finds the session and removes the stale state exclude file
    world.set_config(exclude_file=None)
    code_ctrl, doc_ctrl = rl_json(capsys, "session", "search", "--content", hidden_word)
    assert code_ctrl == 0
    assert [m["session_id"] for m in doc_ctrl["matches"]] == [hidden_id]
    assert not state_file.exists()


def test_real_slimetrail_leaves_out_ringleader_known_fork_and_archived_copy(
    synthetic_world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binary = _real_slimetrail()
    cwd = str(tmp_path / "proj")
    parent_id = session_id("codex", "parent-orig")
    fork_id = session_id("codex", "fork-child")
    archived_id = session_id("claude-code", "archived-orig")
    path_listed_id = session_id("claude-code", "path-only")

    parent_word = "indigo-parent-token-11"
    fork_word = "amber-fork-token-22"
    archived_word = "cobalt-archived-token-33"
    path_main_word = "path-main-token-55"
    subagent_word = "violet-subagent-token-44"

    _write_codex_session(parent_id, cwd, parent_word)
    _write_codex_session(fork_id, cwd, fork_word)
    archived_path = _write_claude_session(archived_id, cwd, archived_word)
    path_listed = _write_claude_session(
        path_listed_id, cwd, path_main_word, subagent_word=subagent_word
    )

    assert rl(capsys, "session", "refresh")[0] == 0
    assert rl(capsys, "session", "archive", f"claude-code:{archived_id}")[0] == 0
    reg = registry.load_registry(paths.default_registry())
    reg.setdefault("conversionLineage", {})[f"codex:{fork_id}"] = {
        "source": {"agent": "codex", "nativeId": parent_id},
        "target": {"agent": "codex", "nativeId": fork_id},
    }
    registry.commit_registry(paths.default_registry(), reg)

    world.exclude(
        tmp_path,
        sessions=[("codex", parent_id)],
        folders=[archived_path, path_listed],
    )

    index_dir = slimetrail.index_dir()
    for word in (fork_word, archived_word, path_main_word, subagent_word):
        code, doc = rl_json(capsys, "session", "search", "--content", word)
        assert code == 0
        assert doc["matches"] == [], f"excluded word {word} leaked in search"
    code_arch, doc_arch = rl_json(
        capsys, "session", "search", "--content", "--archived", archived_word
    )
    assert code_arch == 0
    assert doc_arch["matches"] == []

    _wait_for_background_refresh(index_dir)
    _run_background_index_to_completion(binary, ("claude-code", "codex"))
    for word in (parent_word, fork_word, archived_word, path_main_word, subagent_word):
        assert _index_contains(index_dir, word) == [], f"excluded word {word} found in index"

    # Control without the list finds each expected session
    world.set_config(exclude_file=None)
    for word, expected_id in (
        (fork_word, fork_id),
        (archived_word, archived_id),
        (path_main_word, path_listed_id),
        (subagent_word, path_listed_id),
    ):
        code_ctrl, doc_ctrl = rl_json(capsys, "session", "search", "--content", word)
        assert code_ctrl == 0
        assert expected_id in [m["session_id"] for m in doc_ctrl["matches"]]


def test_real_slimetrail_clears_preindexed_session_on_search_and_forget(
    synthetic_world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binary = _real_slimetrail()
    cwd = str(tmp_path / "proj")
    open_id = session_id("codex", "open-pre")
    listed_a = session_id("codex", "preindexed-search")
    listed_b = session_id("codex", "preindexed-forget")
    open_word = "granite-open-token-61"
    word_a = "obsidian-search-scrub-62"
    word_b = "quartz-forget-scrub-63"

    _write_codex_session(open_id, cwd, open_word)
    _write_codex_session(listed_a, cwd, word_a)
    _write_codex_session(listed_b, cwd, word_b)
    assert rl(capsys, "session", "refresh")[0] == 0

    # Index everything BEFORE any exclusion list exists
    _run_background_index_to_completion(binary, ("codex",))
    index_dir = slimetrail.index_dir()
    assert _index_contains(index_dir, word_a) != []
    assert _index_contains(index_dir, word_b) != []
    code_before, doc_before = rl_json(capsys, "session", "search", "--content", word_a)
    assert code_before == 0
    assert [m["session_id"] for m in doc_before["matches"]] == [listed_a]

    # 1. Exclude listed_a -> searching clears it from the index and returns no hit
    world.exclude(tmp_path, sessions=[("codex", listed_a)])
    code_after, doc_after = rl_json(capsys, "session", "search", "--content", word_a)
    assert code_after == 0
    assert doc_after["matches"] == []
    _wait_for_background_refresh(index_dir)
    assert _index_contains(index_dir, word_a) == []
    assert _index_contains(index_dir, open_word) != []

    # 2. Add listed_b plus an unmatched ID -> `rl data exclusions --forget` runs `slimetrail forget`
    unmatched_id = "00000000-0000-4000-8000-000000000099"
    world.exclude(
        tmp_path,
        sessions=[("codex", listed_a), ("codex", listed_b), ("codex", unmatched_id)],
    )
    code_forget, forget_doc = rl_json(capsys, "data", "exclusions", "--forget")
    assert code_forget == 0
    assert forget_doc["scrubbedSearchIndex"] == str(index_dir)
    assert forget_doc["removedSearchSessions"] == 1
    assert unmatched_id not in json.dumps(forget_doc)
    assert "unmatched" not in forget_doc
    assert _index_contains(index_dir, word_b) == []
    assert _index_contains(index_dir, open_word) != []

    # Text output of --forget reports the scrubbed search index and never leaks unmatched IDs
    code_text, out_text, err_text = rl(capsys, "data", "exclusions", "--forget")
    assert code_text == 0
    assert f"scrubbed search index: {index_dir} (0 sessions removed)" in out_text
    assert unmatched_id not in out_text
    assert unmatched_id not in err_text

    # Clearing the list and running --forget removes the stale state exclude file
    world.set_config(exclude_file=None)
    assert paths.slimetrail_exclusions_path().is_file()
    assert rl_json(capsys, "data", "exclusions", "--forget")[0] == 0
    assert not paths.slimetrail_exclusions_path().exists()
