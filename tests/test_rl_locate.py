import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import zstandard
from ringleader import cli, paths, registry

import cleanup_world as world
from cleanup_world import add, rl, rl_json, session_id

LOCATE_AGENTS = ("claude-code", "codex", "pi")


def _locate_json(capsys, source, sid, *extra):
    return rl_json(capsys, "session", "locate", "--source", source, sid, *extra)


def _locate_raw(capsys, source, sid, *extra):
    return rl(capsys, "session", "locate", "--source", source, sid, *extra)


def _write_codex_rollout(
    root: Path,
    date_path: str,
    timestamp: str,
    thread_id: str,
    *,
    rollout_id: str | None = None,
    compressed: bool = False,
) -> Path:
    suffix = f"_{rollout_id}" if rollout_id is not None else ""
    stem = f"rollout-{timestamp}-{thread_id}{suffix}"
    path = root / date_path / f"{stem}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(
        json.dumps(r) + "\n"
        for r in (
            {
                "type": "session_meta",
                "payload": {
                    "id": thread_id,
                    "cwd": "/work/proj",
                    "timestamp": "2026-09-01T10:00:00Z",
                    "source": "cli",
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
        )
    ).encode("utf-8")
    if compressed:
        zst = path.with_name(path.name + ".zst")
        zst.write_bytes(zstandard.ZstdCompressor().compress(lines))
        return zst
    path.write_bytes(lines)
    return path


@pytest.mark.parametrize("agent", LOCATE_AGENTS)
def test_locate_live_never_scanned_and_scanned(agent, tmp_path, capsys):
    path = add(agent, "live")
    sid = session_id(agent, "live")

    code, doc = _locate_json(capsys, agent, sid)
    assert code == 0
    assert doc["version"] == 1
    assert doc["kind"] == "session_location"
    assert doc["session"] == f"{agent}:{sid}"
    assert doc["state"] == "live"
    assert doc["archivedAt"] is None
    assert len(doc["files"]) == 1
    assert doc["files"][0]["path"] == str(path)
    assert doc["files"][0]["place"] == "live"
    if agent == "codex":
        assert doc["files"][0]["threadId"] == sid
        assert doc["files"][0]["rolloutId"] == sid
    else:
        assert "threadId" not in doc["files"][0]
        assert "rolloutId" not in doc["files"][0]

    assert rl(capsys, "session", "refresh")[0] == 0
    code, scanned_doc = _locate_json(capsys, agent, sid)
    assert code == 0
    assert scanned_doc == doc


@pytest.mark.parametrize("agent", LOCATE_AGENTS)
def test_locate_archived_deleted_and_unknown(agent, tmp_path, capsys):
    add(agent, "arch")
    add(agent, "del")
    sid_arch = session_id(agent, "arch")
    sid_del = session_id(agent, "del")
    sid_unknown = session_id(agent, "unknown")

    assert rl(capsys, "session", "refresh")[0] == 0
    assert rl(capsys, "session", "archive", f"{agent}:{sid_arch}")[0] == 0
    assert rl(capsys, "session", "delete", f"{agent}:{sid_del}")[0] == 0

    reg = registry.load_registry(paths.default_registry())
    [arch_row] = [r for r in reg["archived"] if r["sessionId"] == sid_arch]

    code, doc = _locate_json(capsys, agent, sid_arch)
    assert code == 0
    assert doc["state"] == "archived"
    assert doc["archivedAt"] == arch_row["archivedAt"]
    assert len(doc["files"]) == 1
    assert doc["files"][0]["path"] == arch_row["archivePath"]
    assert doc["files"][0]["place"] == "archive"

    code, doc_del = _locate_json(capsys, agent, sid_del)
    assert code == 0
    assert doc_del == {
        "version": 1,
        "kind": "session_location",
        "session": f"{agent}:{sid_del}",
        "state": "deleted",
        "archivedAt": None,
        "files": [],
    }

    code, doc_unk = _locate_json(capsys, agent, sid_unknown)
    assert code == 0
    assert doc_unk == {
        "version": 1,
        "kind": "session_location",
        "session": f"{agent}:{sid_unknown}",
        "state": "unknown",
        "archivedAt": None,
        "files": [],
    }


@pytest.mark.parametrize("agent", LOCATE_AGENTS)
def test_locate_archived_compacted_or_missing_and_stale_live_record(agent, tmp_path, capsys):
    live_path = add(agent, "stale")
    add(agent, "compacted")
    sid_stale = session_id(agent, "stale")
    sid_compacted = session_id(agent, "compacted")

    assert rl(capsys, "session", "refresh")[0] == 0
    assert rl(capsys, "session", "archive", f"{agent}:{sid_compacted}")[0] == 0

    reg = registry.load_registry(paths.default_registry())
    [arch_row] = [r for r in reg["archived"] if r["sessionId"] == sid_compacted]
    Path(arch_row["archivePath"]).unlink()
    live_path.unlink()

    code, doc_compacted = _locate_json(capsys, agent, sid_compacted)
    assert code == 0
    assert doc_compacted == {
        "version": 1,
        "kind": "session_location",
        "session": f"{agent}:{sid_compacted}",
        "state": "archived",
        "archivedAt": arch_row["archivedAt"],
        "files": [],
    }

    code, doc_stale = _locate_json(capsys, agent, sid_stale)
    assert code == 0
    assert doc_stale == {
        "version": 1,
        "kind": "session_location",
        "session": f"{agent}:{sid_stale}",
        "state": "unknown",
        "archivedAt": None,
        "files": [],
    }


def test_locate_compressed_live_and_archived_prefers_plain(tmp_path, capsys):
    codex_dir = Path(os.environ["CODEX_SESSIONS_DIR"])
    tid = session_id("codex", "zst-live")
    zst = _write_codex_rollout(codex_dir, "2026/09/01", "2026-09-01T10-00-00", tid, compressed=True)

    code, doc = _locate_json(capsys, "codex", tid)
    assert code == 0
    assert doc["state"] == "live"
    assert doc["files"] == [{"path": str(zst), "place": "live", "threadId": tid, "rolloutId": tid}]

    plain = _write_codex_rollout(
        codex_dir, "2026/09/01", "2026-09-01T10-00-00", tid, compressed=False
    )
    code, doc_both = _locate_json(capsys, "codex", tid)
    assert code == 0
    assert doc_both["files"] == [
        {"path": str(plain), "place": "live", "threadId": tid, "rolloutId": tid}
    ]

    zst.unlink()
    assert rl(capsys, "session", "refresh")[0] == 0
    assert rl(capsys, "session", "archive", f"codex:{tid}")[0] == 0
    reg = registry.load_registry(paths.default_registry())
    [arch_row] = [r for r in reg["archived"] if r["sessionId"] == tid]
    arch_plain = Path(arch_row["archivePath"])
    arch_zst = arch_plain.with_name(arch_plain.name + ".zst")
    arch_zst.write_bytes(zstandard.ZstdCompressor().compress(arch_plain.read_bytes()))
    arch_plain.unlink()

    code, doc_arch_zst = _locate_json(capsys, "codex", tid)
    assert code == 0
    assert doc_arch_zst["state"] == "archived"
    assert doc_arch_zst["archivedAt"] == arch_row["archivedAt"]
    assert doc_arch_zst["files"] == [
        {"path": str(arch_zst), "place": "archive", "threadId": tid, "rolloutId": tid}
    ]


def test_locate_codex_multipart_all_live_and_legacy_split_archive(tmp_path, capsys):
    codex_dir = Path(os.environ["CODEX_SESSIONS_DIR"])
    tid = session_id("codex", "multi")
    r2 = session_id("codex", "multi-r2")
    r3 = session_id("codex", "multi-r3")

    p1 = _write_codex_rollout(codex_dir, "2026/09/01", "2026-09-01T10-00-00", tid)
    p2 = _write_codex_rollout(codex_dir, "2026/09/02", "2026-09-02T11-00-00", tid, rollout_id=r2)
    p3 = _write_codex_rollout(
        codex_dir, "2026/09/03", "2026-09-03T12-00-00", tid, rollout_id=r3, compressed=True
    )

    code, doc = _locate_json(capsys, "codex", tid)
    assert code == 0
    assert doc["state"] == "live"
    assert doc["archivedAt"] is None
    assert doc["files"] == [
        {"path": str(p1), "place": "live", "threadId": tid, "rolloutId": tid},
        {"path": str(p2), "place": "live", "threadId": tid, "rolloutId": r2},
        {"path": str(p3), "place": "live", "threadId": tid, "rolloutId": r3},
    ]

    assert rl(capsys, "session", "refresh")[0] == 0
    assert rl(capsys, "session", "archive", f"codex:{tid}")[0] == 0
    reg = registry.load_registry(paths.default_registry())
    [arch_row] = [r for r in reg["archived"] if r["sessionId"] == tid]

    for live in (p1, p2):
        (Path(arch_row["archivePath"]).parent / live.name).rename(live)

    code, split_doc = _locate_json(capsys, "codex", tid)
    assert code == 0
    assert split_doc["state"] == "live"
    assert split_doc["archivedAt"] == arch_row["archivedAt"]
    assert len(split_doc["files"]) == 3
    places = [f["place"] for f in split_doc["files"]]
    assert "archive" in places and "live" in places
    assert [f["rolloutId"] for f in split_doc["files"]] == [tid, r2, r3]


def test_locate_codex_by_rollout_id_live_archived_and_excluded(tmp_path, capsys):
    codex_dir = Path(os.environ["CODEX_SESSIONS_DIR"])
    tid = session_id("codex", "rollout-thread")
    r2 = session_id("codex", "rollout-part2")

    p1 = _write_codex_rollout(codex_dir, "2026/09/01", "2026-09-01T10-00-00", tid)
    p2 = _write_codex_rollout(codex_dir, "2026/09/02", "2026-09-02T11-00-00", tid, rollout_id=r2)

    code, doc_live = _locate_json(capsys, "codex", r2)
    assert code == 0
    assert doc_live == {
        "version": 1,
        "kind": "session_location",
        "session": f"codex:{r2}",
        "state": "live",
        "archivedAt": None,
        "files": [{"path": str(p2), "place": "live", "threadId": tid, "rolloutId": r2}],
    }

    assert rl(capsys, "session", "refresh")[0] == 0
    assert rl(capsys, "session", "archive", f"codex:{tid}")[0] == 0
    reg = registry.load_registry(paths.default_registry())
    [arch_row] = [r for r in reg["archived"] if r["sessionId"] == tid]
    arch_dir = Path(arch_row["archivePath"]).parent
    arch_p2 = arch_dir / p2.name

    code, doc_arch = _locate_json(capsys, "codex", r2)
    assert code == 0
    assert doc_arch == {
        "version": 1,
        "kind": "session_location",
        "session": f"codex:{r2}",
        "state": "archived",
        "archivedAt": arch_row["archivedAt"],
        "files": [{"path": str(arch_p2), "place": "archive", "threadId": tid, "rolloutId": r2}],
    }

    # Exclude the parent thread ID; querying by rollout ID must reveal nothing (no threadId, no path).
    world.exclude(tmp_path, sessions=[("codex", tid)])
    code, out, err = _locate_raw(capsys, "codex", r2, "--json")
    assert code == 0
    assert err == ""
    assert tid not in out and tid not in err
    assert str(arch_p2) not in out and str(p1) not in out
    assert json.loads(out) == {
        "version": 1,
        "kind": "session_location",
        "session": f"codex:{r2}",
        "state": "excluded",
        "archivedAt": None,
        "files": [],
    }

    # Unexclude and remove archived file: rollout ID alone cannot name the thread -> unknown.
    world.set_config(exclude_file=None)
    arch_p2.unlink()
    code, doc_gone = _locate_json(capsys, "codex", r2)
    assert code == 0
    assert doc_gone["state"] == "unknown"
    assert doc_gone["archivedAt"] is None
    assert doc_gone["files"] == []


@pytest.mark.parametrize("agent", LOCATE_AGENTS)
@pytest.mark.parametrize("by", ["id", "path", "folder"])
def test_locate_excluded_by_id_path_and_folder_reveals_nothing(agent, by, tmp_path, capsys):
    path = add(agent, "secret")
    sid = session_id(agent, "secret")
    if by == "id":
        world.exclude(tmp_path, sessions=[(agent, sid)])
    elif by == "path":
        world.exclude(tmp_path, folders=[path])
    else:
        world.exclude(tmp_path, folders=[path.parent])

    code, out, err = _locate_raw(capsys, agent, sid, "--json")
    assert code == 0
    assert err == ""
    assert str(path) not in out and str(path) not in err
    assert json.loads(out) == {
        "version": 1,
        "kind": "session_location",
        "session": f"{agent}:{sid}",
        "state": "excluded",
        "archivedAt": None,
        "files": [],
    }

    code_h, out_h, err_h = _locate_raw(capsys, agent, sid)
    assert code_h == 0
    assert err_h == ""
    assert str(path) not in out_h and str(path) not in err_h
    assert "state: excluded" in out_h


def test_locate_excluded_by_lineage_reveals_nothing(tmp_path, capsys):
    parent_path = add("claude-code", "parent")
    child_path = add("pi", "child")
    parent_id = session_id("claude-code", "parent")
    child_id = session_id("pi", "child")

    assert rl(capsys, "session", "refresh")[0] == 0

    def attach_lineage(reg):
        for row in reg["threads"]:
            if row["sessionId"] == child_id:
                row["lineage"] = {
                    "source": {"agent": "claude-code", "nativeId": parent_id},
                    "target": {"agent": "pi", "nativeId": child_id},
                }

    registry.mutate_registry(paths.default_registry(), attach_lineage)
    world.exclude(tmp_path, sessions=[("claude-code", parent_id)])

    code, out, err = _locate_raw(capsys, "pi", child_id, "--json")
    assert code == 0
    assert err == ""
    assert str(child_path) not in out and str(parent_path) not in out
    assert parent_id not in out and parent_id not in err
    assert json.loads(out) == {
        "version": 1,
        "kind": "session_location",
        "session": f"pi:{child_id}",
        "state": "excluded",
        "archivedAt": None,
        "files": [],
    }


def test_locate_opens_no_transcript_or_db_and_writes_nothing_with_control(tmp_path, capsys):
    files = {agent: add(agent, "untouched") for agent in LOCATE_AGENTS}
    codex_db = Path(os.environ["CODEX_SESSIONS_DIR"]).parent / "state_5.sqlite"
    with closing(sqlite3.connect(codex_db)) as con:
        con.execute("CREATE TABLE threads (id TEXT)")

    before = world.snapshot(tmp_path)
    with world.opened_files() as opened:
        for agent in LOCATE_AGENTS:
            code, doc = _locate_json(capsys, agent, session_id(agent, "untouched"))
            assert code == 0
            assert doc["state"] == "live"
    after = world.snapshot(tmp_path)

    assert after == before
    assert not paths.default_registry().exists()
    assert not list(tmp_path.rglob("*.lock"))
    for path in (*files.values(), codex_db):
        assert str(path) not in opened

    # Control: prove the audit hook catches opening a transcript and connecting to the DB.
    with world.opened_files() as control_opened:
        files["codex"].read_text(encoding="utf-8")
        with closing(sqlite3.connect(codex_db)):
            pass
    assert str(files["codex"]) in control_opened
    assert str(codex_db) in control_opened


def test_locate_unreadable_registry_and_exclusion_list_exit_1_without_paths(tmp_path, capsys):
    live_path = add("codex", "safe")
    sid = session_id("codex", "safe")

    bad_reg = tmp_path / "corrupt-registry.json"
    bad_reg.write_text("{not json", encoding="utf-8")
    code, out, err = _locate_raw(capsys, "codex", sid, "--json", "--registry", str(bad_reg))
    assert code == 1
    assert str(live_path) not in out and str(live_path) not in err
    doc = json.loads(out)
    assert doc["version"] == 1
    assert doc["kind"] == "error"

    list_reg = tmp_path / "list-registry.json"
    list_reg.write_text("[]", encoding="utf-8")
    code, out, err = _locate_raw(capsys, "codex", sid, "--json", "--registry", str(list_reg))
    assert code == 1
    assert str(live_path) not in out and str(live_path) not in err
    assert json.loads(out)["kind"] == "error"

    dangling = tmp_path / "dangling-registry.json"
    dangling.symlink_to(tmp_path / "missing-target.json")
    code, out, err = _locate_raw(capsys, "codex", sid, "--json", "--registry", str(dangling))
    assert code == 1
    assert str(live_path) not in out and str(live_path) not in err
    assert json.loads(out)["kind"] == "error"

    bad_arch_reg = tmp_path / "bad-archive-path-registry.json"
    bad_arch_reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [],
                "archived": [{"source": "codex", "sessionId": sid, "archivePath": 123}],
                "deleted": [],
            }
        ),
        encoding="utf-8",
    )
    code, out, err = _locate_raw(capsys, "codex", sid, "--json", "--registry", str(bad_arch_reg))
    assert code == 1
    assert str(live_path) not in out and str(live_path) not in err
    assert json.loads(out)["kind"] == "error"

    bad_excl = tmp_path / "bad-exclusions.json"
    bad_excl.write_text("{broken", encoding="utf-8")
    world.set_config(exclude_file=str(bad_excl))
    code, out, err = _locate_raw(capsys, "codex", sid, "--json")
    assert code == 1
    assert str(live_path) not in out and str(live_path) not in err
    assert json.loads(out)["kind"] == "error"


def test_locate_usage_errors_exit_2_with_nothing_on_stdout(capsys):
    for argv in (
        ("session", "locate"),
        ("session", "locate", "--source", "droid", "abc"),
        ("session", "locate", "--source", "codex"),
        ("session", "locate", "--source", "codex", ""),
        ("session", "locate", "--source", "codex", "a/b"),
        ("session", "locate", "--source", "codex", "abc", "--unknown-flag"),
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(list(argv))
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err != ""


def test_locate_human_output_formats_live_and_archived(tmp_path, capsys):
    path = add("claude-code", "human")
    sid = session_id("claude-code", "human")
    code, out, err = _locate_raw(capsys, "claude-code", sid)
    assert code == 0
    assert err == ""
    assert f"session: claude-code:{sid}" in out
    assert "state: live" in out
    assert str(path) in out

    assert rl(capsys, "session", "refresh")[0] == 0
    assert rl(capsys, "session", "archive", f"claude-code:{sid}")[0] == 0
    reg = registry.load_registry(paths.default_registry())
    [arch_row] = [r for r in reg["archived"] if r["sessionId"] == sid]

    code_a, out_a, err_a = _locate_raw(capsys, "claude-code", sid)
    assert code_a == 0
    assert err_a == ""
    assert "state: archived" in out_a
    assert f"archived: {arch_row['archivedAt']}" in out_a
    assert arch_row["archivePath"] in out_a

    codex_dir = Path(os.environ["CODEX_SESSIONS_DIR"])
    tid = session_id("codex", "human-codex")
    rid = session_id("codex", "human-codex-r2")
    _write_codex_rollout(codex_dir, "2026/09/01", "2026-09-01T10-00-00", tid, rollout_id=rid)
    code_c, out_c, err_c = _locate_raw(capsys, "codex", rid)
    assert code_c == 0
    assert err_c == ""
    assert f"(thread={tid}, rollout={rid})" in out_c


def test_locate_pi_with_glob_metacharacters_in_id(tmp_path, capsys):
    sid = "abc[1]def"
    pi_file = (
        Path(os.environ["PI_SESSIONS_DIR"])
        / "--work-proj--"
        / f"2026-09-01T10-00-00-000Z_{sid}.jsonl"
    )
    pi_file.parent.mkdir(parents=True, exist_ok=True)
    pi_file.write_text('{"type":"session","id":"abc[1]def"}\n', encoding="utf-8")

    code, doc = _locate_json(capsys, "pi", sid)
    assert code == 0
    assert doc["state"] == "live"
    assert doc["files"] == [{"path": str(pi_file), "place": "live"}]


def test_locate_codex_archived_sessions_only_split_rollout_and_excluded(tmp_path, capsys):
    codex_dir = Path(os.environ["CODEX_SESSIONS_DIR"])
    codex_archived = codex_dir.parent / "archived_sessions"

    # 1. Thread only in CODEX_HOME/archived_sessions (flat, compressed .jsonl.zst).
    only_tid = session_id("codex", "codex-arch-only")
    only_file = _write_codex_rollout(
        codex_archived, ".", "2026-09-01T09-00-00", only_tid, compressed=True
    )
    code, doc_only = _locate_json(capsys, "codex", only_tid)
    assert code == 0
    assert doc_only == {
        "version": 1,
        "kind": "session_location",
        "session": f"codex:{only_tid}",
        "state": "live",
        "archivedAt": None,
        "files": [
            {
                "path": str(only_file),
                "place": "live",
                "threadId": only_tid,
                "rolloutId": only_tid,
            }
        ],
    }

    # 2. Thread split across sessions, archived_sessions, and Ringleader's archive.
    split_tid = session_id("codex", "codex-arch-split")
    r2 = session_id("codex", "codex-arch-split-r2")
    r3 = session_id("codex", "codex-arch-split-r3")
    p_sessions = _write_codex_rollout(codex_dir, "2026/09/01", "2026-09-01T10-00-00", split_tid)
    p_codex_arch = _write_codex_rollout(
        codex_archived, ".", "2026-09-02T11-00-00", split_tid, rollout_id=r2
    )
    p_for_rl = _write_codex_rollout(
        codex_dir, "2026/09/03", "2026-09-03T12-00-00", split_tid, rollout_id=r3
    )

    code, doc_two_live = _locate_json(capsys, "codex", split_tid)
    assert code == 0
    assert doc_two_live["state"] == "live"
    assert doc_two_live["archivedAt"] is None
    assert doc_two_live["files"] == [
        {"path": str(p_sessions), "place": "live", "threadId": split_tid, "rolloutId": split_tid},
        {"path": str(p_codex_arch), "place": "live", "threadId": split_tid, "rolloutId": r2},
        {"path": str(p_for_rl), "place": "live", "threadId": split_tid, "rolloutId": r3},
    ]

    # Lookup by rollout ID in archived_sessions.
    code, doc_rollout = _locate_json(capsys, "codex", r2)
    assert code == 0
    assert doc_rollout == {
        "version": 1,
        "kind": "session_location",
        "session": f"codex:{r2}",
        "state": "live",
        "archivedAt": None,
        "files": [
            {"path": str(p_codex_arch), "place": "live", "threadId": split_tid, "rolloutId": r2}
        ],
    }

    assert rl(capsys, "session", "refresh")[0] == 0
    code, _, err = rl(capsys, "session", "archive", f"codex:{split_tid}")
    assert code == 1 and "split" in err
    arch = paths.archive_root() / "app" / p_for_rl.name
    arch.parent.mkdir(parents=True)
    p_for_rl.rename(arch)
    reg = registry.load_registry(paths.default_registry())
    registry.archive_session(
        reg, f"codex:{split_tid}", str(arch), "2026-09-10T00:00:00Z", original_path=str(p_for_rl)
    )
    registry.commit_registry(paths.default_registry(), reg)
    [arch_row] = [r for r in reg["archived"] if r["sessionId"] == split_tid]
    code, doc_three = _locate_json(capsys, "codex", split_tid)
    assert code == 0
    assert doc_three["state"] == "live"
    assert doc_three["archivedAt"] == arch_row["archivedAt"]
    assert doc_three["files"] == [
        {"path": str(p_sessions), "place": "live", "threadId": split_tid, "rolloutId": split_tid},
        {"path": str(p_codex_arch), "place": "live", "threadId": split_tid, "rolloutId": r2},
        {
            "path": arch_row["archivePath"],
            "place": "archive",
            "threadId": split_tid,
            "rolloutId": r3,
        },
    ]

    # 3. Excluded thread in archived_sessions (by ID and by path): nothing revealed.
    world.exclude(tmp_path, sessions=[("codex", split_tid)], folders=[only_file])
    for qid, secret in ((r2, split_tid), (only_tid, str(only_file))):
        code, out, err = _locate_raw(capsys, "codex", qid, "--json")
        assert code == 0
        assert err == ""
        assert secret not in out and secret not in err
        assert str(codex_archived) not in out and str(codex_archived) not in err
        assert json.loads(out) == {
            "version": 1,
            "kind": "session_location",
            "session": f"codex:{qid}",
            "state": "excluded",
            "archivedAt": None,
            "files": [],
        }
