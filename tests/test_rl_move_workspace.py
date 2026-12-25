import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pexpect
import pytest
from ringleader import registry as registry_mod
from ringleader.commands import move_workspace
from ringleader.slug import cursor_chat_key, cursor_slug, is_beneath, pi_slug, remap, slugify
from ringleader.sources.droid import DroidSource


def _world(tmp_path, monkeypatch, *, drifted=False, extra_session=False):
    """A workspace at <tmp>/ws with one session, plus optional wrinkles:
    `drifted` puts the transcript in a different slug dir than the cwd implies,
    `extra_session` adds a session in the same slug dir that we will NOT be moving.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(projects))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(tmp_path / "no-codex"))
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)

    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    launch = ws / "elsewhere" if drifted else ws
    if drifted:
        launch.mkdir()
    slug_dir = projects / slugify(str(launch))
    slug_dir.mkdir(parents=True)
    transcript = slug_dir / "s1.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "cwd": str(ws), "message": {"content": "hi"}}) + "\n"
    )

    threads = [
        {
            "sessionId": "s1",
            "file": str(transcript),
            "project": str(ws),
            "source": "claude-code",
            "mtime": "2026-08-29T00:00:00+00:00",
        }
    ]
    if extra_session:
        other = slug_dir / "other.jsonl"
        other.write_text(
            json.dumps({"type": "user", "cwd": "/somewhere/else", "message": {"content": "x"}})
            + "\n"
        )
        threads.append(
            {
                "sessionId": "other",
                "file": str(other),
                "project": "/somewhere/else",
                "source": "claude-code",
                "mtime": "2026-08-29T00:00:00+00:00",
            }
        )

    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"version": 2, "threads": threads, "archived": [], "deleted": []}))
    return ws, tmp_path / "moved", reg, projects, transcript


def test_is_beneath_respects_directory_boundaries():
    assert is_beneath("/a/b/c", "/a/b")
    assert is_beneath("/a/b", "/a/b")
    assert not is_beneath("/a/b-two", "/a/b")
    assert not is_beneath(None, "/a/b")


def test_remap_preserves_the_subpath():
    assert remap("/a/b/c/d", "/a/b", "/x/y") == "/x/y/c/d"
    assert remap("/a/b", "/a/b", "/x/y") == "/x/y"


def test_move_relocates_directory_storage_and_registry(tmp_path, monkeypatch):
    ws, new, reg, projects, transcript = _world(tmp_path, monkeypatch)

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    assert new.is_dir() and not ws.exists()
    moved = projects / slugify(str(new)) / "s1.jsonl"
    assert moved.exists() and not transcript.exists()
    thread = json.loads(reg.read_text())["threads"][0]
    assert thread["project"] == str(new)
    assert thread["file"] == str(moved)
    assert thread["locationPinned"] is True


def test_a_pinned_thread_survives_the_next_scan(tmp_path, monkeypatch):
    """Without the pin, reconcile would revert `project` from the transcript's
    stale baked-in cwd on the very next scan."""
    ws, new, reg, _projects, _ = _world(tmp_path, monkeypatch)
    move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"])

    loaded = json.loads(reg.read_text())
    scanned = [
        {
            "source": "claude-code",
            "session_id": "s1",
            "file": loaded["threads"][0]["file"],
            "project": str(ws),
            "mtime": "2026-08-29T01:00:00+00:00",
        }
    ]
    out = registry_mod.reconcile(loaded, scanned, "2026-08-29T01:00:00+00:00")
    assert out["threads"][0]["project"] == str(new)


def test_a_drifted_session_moves_on_its_own(tmp_path, monkeypatch):
    ws, new, reg, projects, transcript = _world(tmp_path, monkeypatch, drifted=True)

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    # it lands under the slug of its remapped cwd, not its old launch dir
    assert (projects / slugify(str(new)) / "s1.jsonl").exists()
    assert not transcript.exists()
    assert json.loads(reg.read_text())["threads"][0]["file"].endswith(
        f"{slugify(str(new))}/s1.jsonl"
    )


def test_a_shared_directory_is_not_renamed_wholesale(tmp_path, monkeypatch):
    """The unmatched session in the same slug dir must stay exactly where it is."""
    ws, new, reg, projects, _ = _world(tmp_path, monkeypatch, extra_session=True)
    stranger = projects / slugify(str(ws)) / "other.jsonl"

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    assert stranger.exists(), "a session we do not own was dragged along"
    assert (projects / slugify(str(new)) / "s1.jsonl").exists()


def test_move_refuses_when_storage_already_exists(tmp_path, monkeypatch):
    ws, new, reg, projects, transcript = _world(tmp_path, monkeypatch)
    (projects / slugify(str(new))).mkdir(parents=True)
    before = reg.read_text()

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 1

    assert ws.is_dir() and not new.exists(), "refusal must not move anything"
    assert transcript.exists()
    assert reg.read_text() == before


@pytest.mark.parametrize(
    ("bad", "expected"), [("inside", "is inside"), ("exists", "already exists")]
)
def test_move_refuses_bad_destinations(tmp_path, monkeypatch, capsys, bad, expected):
    """Asserts the specific preflight message, not just a nonzero exit: `shutil.move`
    refuses to move a directory into itself on its own, so a bare exit-code assertion
    passes even with the `is_beneath` guard deleted."""
    ws, new, reg, _projects, _t = _world(tmp_path, monkeypatch)
    target = ws / "inner" if bad == "inside" else new
    if bad == "exists":
        target.mkdir()

    assert move_workspace.cmd_move([str(ws), str(target), "--registry", str(reg), "--yes"]) == 1
    assert expected in capsys.readouterr().err
    assert ws.is_dir()


def test_dry_run_changes_nothing(tmp_path, monkeypatch):
    ws, new, reg, _projects, transcript = _world(tmp_path, monkeypatch)
    before = reg.read_text()

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--dry-run"]) == 0

    assert ws.is_dir() and not new.exists()
    assert transcript.exists()
    assert reg.read_text() == before


def test_retarget_repairs_an_already_moved_directory(tmp_path, monkeypatch):
    """The recovery path: the directory moved by other means, storage and registry
    still point at the old location."""
    ws, new, reg, projects, _ = _world(tmp_path, monkeypatch)
    ws.rename(new)

    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    assert (projects / slugify(str(new)) / "s1.jsonl").exists()
    assert json.loads(reg.read_text())["threads"][0]["project"] == str(new)


def test_retarget_is_idempotent(tmp_path, monkeypatch, capsys):
    """A second run is a no-op and must report success, or a retry script reading the
    exit status treats a completed retarget as a failure. Asserts the message too, so it
    cannot pass via the storage-collision guard instead of the nothing-to-do path."""
    ws, new, reg, _projects, _t = _world(tmp_path, monkeypatch)
    ws.rename(new)
    move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"])
    after_first = reg.read_text()
    capsys.readouterr()

    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0
    assert "already recorded beneath" in capsys.readouterr().out
    assert reg.read_text() == after_first


def test_retarget_reports_a_path_that_matches_nothing_anywhere(tmp_path, monkeypatch, capsys):
    ws, new, reg, _projects, _t = _world(tmp_path, monkeypatch)
    ws.rename(new)
    bogus = tmp_path / "never-existed"

    assert move_workspace.cmd_retarget([str(bogus), str(new), "--registry", str(reg), "--yes"]) == 1
    assert "no sessions recorded beneath" in capsys.readouterr().err


def test_move_refuses_when_nothing_matches(tmp_path, monkeypatch, capsys):
    """Matching is lexical and case-sensitive while the filesystem is neither, so a
    zero-match move is almost always a mistyped OLD — moving anyway would orphan every
    session under it and still exit 0."""
    _ws, _new, reg, _projects, _t = _world(tmp_path, monkeypatch)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()

    rc = move_workspace.cmd_move(
        [str(unrelated), str(tmp_path / "dest"), "--registry", str(reg), "--yes"]
    )

    assert rc == 1
    assert "no recorded sessions" in capsys.readouterr().err
    assert unrelated.is_dir(), "refusal must not move the directory"


def test_a_declined_confirmation_changes_nothing(tmp_path, monkeypatch):
    ws, new, reg, _projects, transcript = _world(tmp_path, monkeypatch)
    before = reg.read_text()
    monkeypatch.setattr("builtins.input", lambda *_: "n")

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg)]) == 0

    assert ws.is_dir() and not new.exists()
    assert transcript.exists()
    assert reg.read_text() == before


def test_a_failed_relocation_leaves_the_session_recoverable(tmp_path, monkeypatch, capsys):
    """The central claim of the module: a partial failure must stay repairable by
    `retarget`. Pinning a stranded session would rewrite its `project` and put it beyond
    the reach of the one command that could fix it."""
    ws, new, reg, _projects, transcript = _world(tmp_path, monkeypatch)

    def boom(self, old_cwd, new_cwd):
        raise OSError("disk full")

    monkeypatch.setattr("ringleader.sources.claude_code.ClaudeCodeSource.relocate_storage", boom)

    rc = move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"])

    assert rc == 1
    thread = json.loads(reg.read_text())["threads"][0]
    assert thread["project"] == str(ws), "a stranded session must not be pinned to the new path"
    assert transcript.exists(), "its transcript never moved"
    assert "retarget" in capsys.readouterr().err


def test_archived_records_are_retargeted(tmp_path, monkeypatch):
    ws, new, reg, _projects, _t = _world(tmp_path, monkeypatch)
    loaded = json.loads(reg.read_text())
    loaded["archived"] = [
        {
            "sessionId": "a1",
            "archivedAt": "2026-08-01T00:00:00+00:00",
            "project": "some-git-label",
            "thread": {"sessionId": "a1", "project": str(ws / "sub"), "source": "claude-code"},
        }
    ]
    reg.write_text(json.dumps(loaded))

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    record = json.loads(reg.read_text())["archived"][0]
    assert record["thread"]["project"] == str(new / "sub")
    assert record["project"] == "some-git-label", "a git label must not be rewritten as a path"


def _editable(tmp_path, target: str, name="_editable_impl_demo.pth"):
    site = tmp_path / "home/.local/share/uv/tools/demo/lib/python3.13/site-packages"
    site.mkdir(parents=True, exist_ok=True)
    pth = site / name
    pth.write_text(target + "\n")
    return pth


def test_editable_pointing_at_the_moved_tree_is_found(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    pth = _editable(tmp_path, "/ws/proj")
    assert move_workspace.editable_installs("/ws/proj") == [pth]


def test_an_editable_beneath_the_moved_tree_is_found(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    pth = _editable(tmp_path, "/ws/proj/src")
    assert move_workspace.editable_installs("/ws/proj") == [pth]


def test_an_unrelated_editable_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _editable(tmp_path, "/somewhere/else")
    assert move_workspace.editable_installs("/ws/proj") == []


def test_repointing_rewrites_only_the_matching_prefix(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    pth = _editable(tmp_path, "/ws/proj/src")
    assert move_workspace.repoint_editables([pth], "/ws/proj", "/ws/new/dev1") == []
    assert pth.read_text().strip() == "/ws/new/dev1/src"


def test_an_unwritable_pth_is_reported_rather_than_silently_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    pth = _editable(tmp_path, "/ws/proj")
    pth.chmod(0o444)
    pth.parent.chmod(0o555)
    try:
        assert move_workspace.repoint_editables([pth], "/ws/proj", "/ws/new") == [pth]
    finally:
        pth.parent.chmod(0o755)
        pth.chmod(0o644)


def test_a_cached_git_root_moves_with_the_tree():
    # the destination had no git identity, so pin_thread_location kept the cached
    # root; it must still name the new location rather than the vanished one.
    t = {"gitRoot": "/ws/proj/.claude/worktrees/gone"}
    registry_mod.remap_cached_git_root(t, "/ws/proj", "/ws/new/dev1")
    assert t["gitRoot"] == "/ws/new/dev1/.claude/worktrees/gone"


def test_a_git_root_equal_to_the_moved_dir_is_remapped():
    t = {"gitRoot": "/ws/proj"}
    registry_mod.remap_cached_git_root(t, "/ws/proj", "/ws/new/dev1")
    assert t["gitRoot"] == "/ws/new/dev1"


def test_a_git_root_outside_the_moved_tree_is_untouched():
    t = {"gitRoot": "/ws/other"}
    registry_mod.remap_cached_git_root(t, "/ws/proj", "/ws/new")
    assert t["gitRoot"] == "/ws/other"


def test_a_sibling_with_a_shared_prefix_is_not_remapped():
    t = {"gitRoot": "/ws/proj-two"}
    registry_mod.remap_cached_git_root(t, "/ws/proj", "/ws/new")
    assert t["gitRoot"] == "/ws/proj-two"


def test_a_thread_without_a_git_root_is_left_alone():
    t = {}
    registry_mod.remap_cached_git_root(t, "/ws/proj", "/ws/new")
    assert "gitRoot" not in t


def _tree(tmp_path, *paths: str):
    """Build a tree from `dir/` and `file` entries, returning its root."""
    root = tmp_path / "tree"
    for spec in paths:
        target = root / spec.rstrip("/")
        if spec.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("")
    return root


def _found(root):
    return {str(p.relative_to(root)): cmd for p, cmd in move_workspace.derived_state(str(root))}


def test_a_uv_project_venv_reports_the_sync_command(tmp_path):
    root = _tree(tmp_path, ".venv/", "uv.lock")
    assert _found(root) == {".venv": "uv sync --reinstall"}


def test_a_venv_without_a_recognised_toolchain_falls_back(tmp_path):
    root = _tree(tmp_path, ".venv/")
    assert _found(root) == {".venv": "recreate the virtualenv"}


def test_the_lockfile_selects_the_node_package_manager(tmp_path):
    root = _tree(tmp_path, "node_modules/", "pnpm-lock.yaml")
    assert _found(root) == {"node_modules": "pnpm install --force"}


def test_node_modules_without_a_lockfile_falls_back_to_npm(tmp_path):
    root = _tree(tmp_path, "node_modules/")
    assert _found(root) == {"node_modules": "npm ci"}


def test_a_target_directory_needs_a_cargo_manifest_to_count(tmp_path):
    root = _tree(tmp_path, "target/")
    assert _found(root) == {}


def test_a_cargo_target_directory_is_reported(tmp_path):
    root = _tree(tmp_path, "target/", "Cargo.toml")
    assert _found(root) == {"target": "cargo clean"}


def test_every_artifact_in_one_directory_is_reported(tmp_path):
    root = _tree(tmp_path, ".venv/", "uv.lock", "node_modules/", "package-lock.json")
    assert _found(root) == {".venv": "uv sync --reinstall", "node_modules": "npm ci"}


def test_a_monorepo_package_two_levels_down_is_found(tmp_path):
    root = _tree(tmp_path, "apps/web/node_modules/", "apps/web/yarn.lock")
    assert _found(root) == {"apps/web/node_modules": "yarn install --force"}


def test_the_search_stops_below_the_depth_limit(tmp_path):
    root = _tree(tmp_path, "a/b/c/node_modules/")
    assert _found(root) == {}


def test_artifact_directories_are_not_searched_from_within(tmp_path):
    root = _tree(tmp_path, "node_modules/nested/.venv/", "node_modules/nested/uv.lock")
    assert _found(root) == {"node_modules": "npm ci"}


def _codex_world(tmp_path, monkeypatch):
    """A workspace whose only session belongs to a source that rebinds in place:
    Codex files rollouts by date, so nothing moves — only the recorded cwd."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(tmp_path / "no-claude"))
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)

    home = tmp_path / "codex"
    rollouts = home / "sessions" / "2026" / "08" / "29"
    rollouts.mkdir(parents=True)
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home / "sessions"))

    ws = tmp_path / "ws"
    ws.mkdir()
    rollout = rollouts / "rollout-c1.jsonl"
    rollout.write_text(
        json.dumps(
            {"type": "session_meta", "payload": {"id": "c1", "cwd": str(ws), "source": "cli"}}
        )
        + "\n"
    )

    con = sqlite3.connect(home / "state_5.sqlite")
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, cwd TEXT)")
    con.execute(
        "INSERT INTO threads (id, rollout_path, cwd) VALUES (?, ?, ?)",
        ("c1", str(rollout), str(ws)),
    )
    con.commit()
    con.close()

    reg = tmp_path / "registry.json"
    reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [
                    {
                        "sessionId": "c1",
                        "file": str(rollout),
                        "project": str(ws),
                        "source": "codex",
                        "mtime": "2026-08-29T00:00:00+00:00",
                    }
                ],
                "archived": [],
                "deleted": [],
            }
        )
    )
    return ws, tmp_path / "moved", reg, home, rollout


def _codex_cwd(home, sid="c1"):
    con = sqlite3.connect(home / "state_5.sqlite")
    row = con.execute("SELECT cwd FROM threads WHERE id = ?", (sid,)).fetchone()
    con.close()
    return row[0]


def test_move_rebinds_a_session_whose_source_stores_transcripts_flat(tmp_path, monkeypatch):
    ws, new, reg, home, rollout = _codex_world(tmp_path, monkeypatch)

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    assert _codex_cwd(home) == str(new)
    assert rollout.exists()
    assert json.loads(reg.read_text())["threads"][0]["project"] == str(new)


def test_a_rebinding_session_is_not_reported_as_unsupported(tmp_path, monkeypatch, capsys):
    """It used to fall through to `registry only`, which updated the registry and left
    the session unreachable from the new path — the bug this seam exists to fix."""
    ws, new, reg, _home, _rollout = _codex_world(tmp_path, monkeypatch)

    move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--dry-run"])

    out = capsys.readouterr().out
    assert "rebound in place (codex)" in out
    assert "registry only" not in out


def test_a_failed_rebind_leaves_the_session_recoverable(tmp_path, monkeypatch, capsys):
    ws, new, reg, _home, _rollout = _codex_world(tmp_path, monkeypatch)

    def boom(self, session_id, file_path, new_cwd):
        raise RuntimeError("state db is locked")

    monkeypatch.setattr("ringleader.sources.codex.CodexSource.rebind_workspace", boom)

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 1
    assert "state db is locked" in capsys.readouterr().err
    # not pinned to the new path: `retarget` finds threads by the old one
    assert json.loads(reg.read_text())["threads"][0]["project"] == str(ws)


def test_a_rebind_with_no_index_entry_warns_by_id_and_still_pins(tmp_path, monkeypatch, capsys):
    """No row is not something a re-run can fix, so the move completes and pins. The
    warning has to name the session, or the user has nothing to act on."""
    ws, new, reg, home, _rollout = _codex_world(tmp_path, monkeypatch)
    con = sqlite3.connect(home / "state_5.sqlite")
    con.execute("DELETE FROM threads WHERE id = 'c1'")
    con.commit()
    con.close()

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    err = capsys.readouterr().err
    assert "c1" in err
    assert "stays resumable by id" in err
    assert json.loads(reg.read_text())["threads"][0]["project"] == str(new)


def test_a_rebind_without_an_index_strands_instead_of_pinning(tmp_path, monkeypatch, capsys):
    """A missing state db is usually temporary, and pinning would put the session beyond
    the reach of `retarget` — the one command that could still repair it."""
    ws, new, reg, home, _rollout = _codex_world(tmp_path, monkeypatch)
    (home / "state_5.sqlite").unlink()

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 1

    assert "no session index" in capsys.readouterr().err
    assert json.loads(reg.read_text())["threads"][0]["project"] == str(ws)


def test_an_archived_session_is_rebound_at_its_original_path(tmp_path, monkeypatch):
    """Its index entry still exists and still names the pre-archive path, so it needs the
    same rebind — otherwise unarchiving after a move restores a session the picker keeps
    filtering to the old workspace."""
    ws, new, reg, home, _rollout = _codex_world(tmp_path, monkeypatch)
    archived_rollout = home / "sessions" / "2026" / "08" / "29" / "rollout-c2.jsonl"
    con = sqlite3.connect(home / "state_5.sqlite")
    con.execute(
        "INSERT INTO threads (id, rollout_path, cwd) VALUES (?, ?, ?)",
        ("c2", str(archived_rollout), str(ws)),
    )
    con.commit()
    con.close()
    data = json.loads(reg.read_text())
    data["archived"] = [
        {
            "sessionId": "c2",
            "archivePath": str(tmp_path / "archive" / "rollout-c2.jsonl"),
            "originalPath": str(archived_rollout),
            "thread": {"sessionId": "c2", "project": str(ws), "source": "codex"},
        }
    ]
    reg.write_text(json.dumps(data))

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    assert _codex_cwd(home, "c2") == str(new)


def test_move_includes_a_session_the_registry_has_not_scanned_yet(tmp_path, monkeypatch):
    """A session started (or forked) since the last scan is on disk but not in the
    registry. The plan is built from the registry, so without a scan first it is
    silently left behind at the old path."""
    ws, new, reg, projects, _transcript = _world(tmp_path, monkeypatch)
    unscanned = projects / slugify(str(ws)) / "fork.jsonl"
    unscanned.write_text(
        json.dumps({"type": "user", "cwd": str(ws), "message": {"content": "forked"}}) + "\n"
    )

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    threads = {t["sessionId"]: t for t in json.loads(reg.read_text())["threads"]}
    assert "fork" in threads, "the unscanned session never entered the plan"
    assert threads["fork"]["project"] == str(new)
    assert (projects / slugify(str(new)) / "fork.jsonl").exists()


def test_collisions_reports_a_droid_sidecar_sitting_at_the_destination(tmp_path):
    """`relocate_session` refuses when a sidecar is already there, and the contract is
    that the caller learns that up front — otherwise a multi-session move raises
    half-way, after earlier threads have already moved."""
    sessions = tmp_path / "sessions"
    launched = sessions / slugify("/w/api")
    launched.mkdir(parents=True)
    (launched / "s1.jsonl").write_text("{}\n")
    (launched / "s1.settings.json.bak").write_text("{}")
    destination = sessions / slugify("/w/renamed")
    destination.mkdir(parents=True)
    (destination / "s1.settings.json.bak").write_text("{}")
    source = DroidSource(sessions_dir=sessions)
    plan = move_workspace._Plan(old="/w/api", new="/w/renamed")
    plan.per.append(({"file": str(launched / "s1.jsonl")}, "droid", "/w/renamed"))

    found = move_workspace.collisions(plan, move_workspace._Sources({"droid": source}, {}))

    assert found == [str(destination / "s1.settings.json.bak")]


def test_a_droid_session_under_its_own_underscore_dot_space_slug_has_not_drifted():
    thread = {
        "source": "droid",
        "project": "/w/my_api.v2 x",
        "file": "/f/sessions/-w-my_api.v2 x/s1.jsonl",
    }
    srcs = move_workspace._Sources({"droid": DroidSource(sessions_dir=Path("/f/sessions"))}, {})

    assert move_workspace._drifted(thread, srcs) is False


def _cursor_world(tmp_path, monkeypatch, sessions):
    """Cursor chats, each `(chat_id, launch_dir)`, in the store conftest points Cursor at:
    a chat dir under `chats/<md5(cwd)>/` and a transcript under
    `projects/<slug>/agent-transcripts/<id>/`."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)
    store = tmp_path / "_cursor"
    threads = []
    for chat_id, launch in sessions:
        launch.mkdir(parents=True, exist_ok=True)
        chat = store / "chats" / cursor_chat_key(str(launch)) / chat_id
        chat.mkdir(parents=True)
        (chat / "meta.json").write_text(json.dumps({"hasConversation": True, "cwd": str(launch)}))
        folder = store / "projects" / cursor_slug(str(launch)) / "agent-transcripts" / chat_id
        folder.mkdir(parents=True)
        (folder / f"{chat_id}.jsonl").write_text("{}\n")
        threads.append(
            {
                "sessionId": chat_id,
                "file": str(folder / f"{chat_id}.jsonl"),
                "project": str(launch),
                "source": "cursor",
                "mtime": "2026-11-11T00:00:00+00:00",
            }
        )
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"version": 2, "threads": threads, "archived": [], "deleted": []}))
    return store, reg


def test_a_cursor_workspace_moves_its_storage_once_for_all_its_chats(tmp_path, monkeypatch, capsys):
    ws, new = tmp_path / "ws", tmp_path / "moved"
    store, reg = _cursor_world(tmp_path, monkeypatch, [("c1", ws), ("c2", ws)])

    plan = move_workspace.build_plan(
        json.loads(reg.read_text()), str(ws), str(new), move_workspace._resolve_sources()
    )
    assert (len(plan.whole), plan.per) == (1, [])

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    moved = store / "projects" / cursor_slug(str(new)) / "agent-transcripts"
    assert sorted(p.name for p in moved.glob("*/*.jsonl")) == ["c1.jsonl", "c2.jsonl"]
    chats = store / "chats" / cursor_chat_key(str(new))
    assert sorted(p.name for p in chats.iterdir()) == ["c1", "c2"]
    assert [
        (t["file"], t["project"], t["locationPinned"])
        for t in json.loads(reg.read_text())["threads"]
    ] == [
        (str(moved / "c1" / "c1.jsonl"), str(new), True),
        (str(moved / "c2" / "c2.jsonl"), str(new), True),
    ]
    assert "retargeted 2 session(s), 0 archived" in capsys.readouterr().out


def test_a_cursor_slug_shared_with_another_directory_moves_chats_one_by_one(tmp_path, monkeypatch):
    """`my-app` and `my_app` share Cursor's slug, so the slug dir is not ours to rename."""
    ws, stranger, new = tmp_path / "my-app", tmp_path / "my_app", tmp_path / "moved"
    store, reg = _cursor_world(tmp_path, monkeypatch, [("c1", ws), ("c2", stranger)])

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    shared = store / "projects" / cursor_slug(str(ws)) / "agent-transcripts"
    assert sorted(p.name for p in shared.glob("*/*.jsonl")) == ["c2.jsonl"]
    moved = store / "projects" / cursor_slug(str(new)) / "agent-transcripts" / "c1" / "c1.jsonl"
    assert moved.is_file()
    assert (store / "chats" / cursor_chat_key(str(new)) / "c1" / "meta.json").is_file()


def _pi_world(tmp_path, monkeypatch, sessions):
    """Pi sessions, each `(session_id, launch_dir)`, in the store conftest points pi at."""
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)
    store = tmp_path / "_pi"
    threads = []
    for sid, launch in sessions:
        launch.mkdir(parents=True, exist_ok=True)
        transcript = store / pi_slug(str(launch)) / f"2026-12-01T00-00-00-000Z_{sid}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({"type": "session", "id": sid, "cwd": str(launch)}) + "\n")
        threads.append(
            {
                "sessionId": sid,
                "file": str(transcript),
                "project": str(launch),
                "source": "pi",
                "mtime": "2026-12-01T00:00:00+00:00",
            }
        )
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"version": 2, "threads": threads, "archived": [], "deleted": []}))
    return store, reg


def test_a_pi_workspace_moves_its_directory_and_rewrites_each_header(tmp_path, monkeypatch, capsys):
    ws, new = tmp_path / "ws", tmp_path / "moved"
    store, reg = _pi_world(tmp_path, monkeypatch, [("p1", ws), ("p2", ws)])

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    moved = sorted((store / pi_slug(str(new))).glob("*.jsonl"))
    assert [json.loads(p.read_text())["cwd"] for p in moved] == [str(new), str(new)]
    threads = json.loads(reg.read_text())["threads"]
    assert [(t["file"], t["project"], t["locationPinned"]) for t in threads] == [
        (str(p), str(new), True) for p in moved
    ]
    assert "retargeted 2 session(s), 0 archived" in capsys.readouterr().out


def test_a_pi_workspace_moved_through_a_symlink_pins_the_path_given(tmp_path, monkeypatch, capsys):
    """Pi records the resolved cwd, which the scan reads back before the registry commits."""
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    ws, new = tmp_path / "ws", tmp_path / "link" / "moved"
    store, reg = _pi_world(tmp_path, monkeypatch, [("p1", ws)])

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    (moved,) = (store / pi_slug(str(real / "moved"))).glob("*.jsonl")
    assert json.loads(moved.read_text())["cwd"] == str(real / "moved")
    (thread,) = json.loads(reg.read_text())["threads"]
    assert (thread["file"], thread["project"], thread["locationPinned"]) == (
        str(moved),
        str(new),
        True,
    )
    assert "retargeted 1 session(s), 0 archived" in capsys.readouterr().out


def test_a_pi_directory_shared_with_another_cwd_moves_sessions_one_by_one(tmp_path, monkeypatch):
    """`/x/a/b` and `/x/a-b` share pi's directory name, so it is not ours to rename."""
    ws, stranger, new = tmp_path / "a" / "b", tmp_path / "a-b", tmp_path / "moved"
    store, reg = _pi_world(tmp_path, monkeypatch, [("p1", ws), ("p2", stranger)])

    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    (left,) = (store / pi_slug(str(ws))).glob("*.jsonl")
    assert json.loads(left.read_text())["cwd"] == str(stranger)
    (moved,) = (store / pi_slug(str(new))).glob("*.jsonl")
    assert json.loads(moved.read_text())["cwd"] == str(new)
    threads = {t["sessionId"]: t for t in json.loads(reg.read_text())["threads"]}
    assert (threads["p1"]["file"], threads["p1"]["project"], threads["p1"]["locationPinned"]) == (
        str(moved),
        str(new),
        True,
    )
    assert (threads["p2"]["file"], threads["p2"]["project"]) == (str(left), str(stranger))


def test_retarget_handles_halfway_moved_folders(tmp_path, monkeypatch):
    ws, new, reg, projects, _ = _world(tmp_path, monkeypatch)
    sub_a = ws / "a"
    sub_b = ws / "b"
    sub_a.mkdir()
    sub_b.mkdir()
    dir_a = projects / slugify(str(sub_a))
    dir_b = projects / slugify(str(sub_b))
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    t_a = dir_a / "sa.jsonl"
    t_b = dir_b / "sb.jsonl"
    t_a.write_text(json.dumps({"type": "user", "cwd": str(sub_a), "sessionId": "sa"}) + "\n")
    t_b.write_text(json.dumps({"type": "user", "cwd": str(sub_b), "sessionId": "sb"}) + "\n")
    loaded = json.loads(reg.read_text())
    loaded["threads"] = [
        {
            "sessionId": "sa",
            "file": str(t_a),
            "project": str(sub_a),
            "source": "claude-code",
            "mtime": "2026-08-29T00:00:00+00:00",
        },
        {
            "sessionId": "sb",
            "file": str(t_b),
            "project": str(sub_b),
            "source": "claude-code",
            "mtime": "2026-08-29T00:00:00+00:00",
        },
    ]
    reg.write_text(json.dumps(loaded))

    shutil.move(str(ws), str(new))
    # Simulate a move cut halfway: folder `a` is already at the new place, `b` is still at old.
    shutil.move(str(dir_a), str(projects / slugify(str(new / "a"))))

    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    moved_a = projects / slugify(str(new / "a")) / "sa.jsonl"
    moved_b = projects / slugify(str(new / "b")) / "sb.jsonl"
    assert moved_a.exists() and not dir_a.exists()
    assert moved_b.exists() and not dir_b.exists()
    threads = {t["sessionId"]: t for t in json.loads(reg.read_text())["threads"]}
    assert threads["sa"]["project"] == str(new / "a")
    assert threads["sa"]["file"] == str(moved_a)
    assert threads["sa"]["locationPinned"] is True
    assert threads["sb"]["project"] == str(new / "b")
    assert threads["sb"]["file"] == str(moved_b)
    assert threads["sb"]["locationPinned"] is True


def test_retarget_allows_new_session_started_at_destination(tmp_path, monkeypatch):
    ws, new, reg, projects, transcript = _world(tmp_path, monkeypatch)
    shutil.move(str(ws), str(new))
    dst_dir = projects / slugify(str(new))
    shutil.move(str(transcript.parent), str(dst_dir))
    new_sess = dst_dir / "fresh.jsonl"
    new_sess.write_text(json.dumps({"type": "user", "cwd": str(new), "sessionId": "fresh"}) + "\n")

    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    threads = {t["sessionId"]: t for t in json.loads(reg.read_text())["threads"]}
    assert threads["s1"]["project"] == str(new)
    assert threads["s1"]["file"] == str(dst_dir / "s1.jsonl")
    assert threads["s1"]["locationPinned"] is True
    assert threads["fresh"]["project"] == str(new)


def test_retarget_skips_already_moved_session_with_companion(tmp_path, monkeypatch):
    ws, new, reg, projects, transcript = _world(tmp_path, monkeypatch, drifted=True)
    sidecar = transcript.with_suffix("")
    sidecar.mkdir()
    (sidecar / "subagent.jsonl").write_text("{}\n")

    shutil.move(str(ws), str(new))
    dst_dir = projects / slugify(str(new))
    dst_dir.mkdir(parents=True)
    shutil.move(str(sidecar), str(dst_dir / sidecar.name))
    shutil.move(str(transcript), str(dst_dir / transcript.name))

    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    assert (dst_dir / transcript.name).exists()
    assert (dst_dir / sidecar.name / "subagent.jsonl").exists()
    assert not sidecar.exists()
    thread = json.loads(reg.read_text())["threads"][0]
    assert thread["project"] == str(new)
    assert thread["file"] == str(dst_dir / transcript.name)


def test_retarget_refuses_different_session_with_same_filename_at_destination(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    factory = tmp_path / "factory"
    monkeypatch.setenv("FACTORY_HOME_OVERRIDE", str(factory))
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(tmp_path / "no-claude"))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(tmp_path / "no-codex"))
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)

    from ringleader.slug import droid_slug

    ws, new = tmp_path / "ws", tmp_path / "moved"
    ws.mkdir()
    sessions = factory / ".factory" / "sessions"
    old_file = sessions / droid_slug(str(ws)) / "s1.jsonl"
    reg = tmp_path / "registry.json"
    reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [
                    {
                        "sessionId": "s1",
                        "file": str(old_file),
                        "project": str(ws),
                        "source": "droid",
                        "mtime": "2026-08-29T00:00:00+00:00",
                    }
                ],
                "archived": [],
                "deleted": [],
            }
        )
    )
    shutil.move(str(ws), str(new))
    dst_dir = sessions / droid_slug(str(new))
    dst_dir.mkdir(parents=True)
    (dst_dir / "s1.jsonl").write_text(
        json.dumps({"type": "session_start", "id": "other-session", "cwd": str(new)}) + "\n"
    )
    before = reg.read_text()

    assert (
        move_workspace.cmd_retarget(
            [str(ws), str(new), "--registry", str(reg), "--yes", "--no-scan"]
        )
        == 1
    )
    assert reg.read_text() == before


def test_retarget_refuses_when_both_old_and_new_files_exist(tmp_path, monkeypatch):
    ws, new, reg, projects, _transcript = _world(tmp_path, monkeypatch)
    shutil.move(str(ws), str(new))
    dst_dir = projects / slugify(str(new))
    dst_dir.mkdir(parents=True)
    (dst_dir / "s1.jsonl").write_text(
        json.dumps({"type": "user", "cwd": str(new), "sessionId": "s1"}) + "\n"
    )
    before = reg.read_text()

    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 1
    assert reg.read_text() == before


def test_retarget_reports_missing_when_neither_old_nor_new_exists(tmp_path, monkeypatch, capsys):
    ws, new, reg, _projects, transcript = _world(tmp_path, monkeypatch)
    shutil.move(str(ws), str(new))
    transcript.unlink()
    transcript.parent.rmdir()
    before = reg.read_text()

    assert (
        move_workspace.cmd_retarget(
            [str(ws), str(new), "--registry", str(reg), "--yes", "--no-scan"]
        )
        == 1
    )
    assert "No such file or directory" in capsys.readouterr().err
    assert reg.read_text() == before


def test_retarget_rebind_and_repeat_run_both_succeed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(tmp_path / "no-claude"))
    codex_home = tmp_path / "codex"
    sessions = codex_home / "sessions" / "2026" / "08" / "29"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(codex_home / "sessions"))
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)

    ws, new = tmp_path / "ws", tmp_path / "moved"
    ws.mkdir()
    rollout = sessions / "rollout-c1.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "c1", "cwd": str(ws)}}) + "\n"
    )
    db = sqlite3.connect(codex_home / "state_5.sqlite")
    db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT)")
    db.execute("INSERT INTO threads VALUES ('c1', ?, ?)", (str(ws), str(rollout)))
    db.commit()
    db.close()

    reg = tmp_path / "registry.json"
    reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [
                    {
                        "sessionId": "c1",
                        "file": str(rollout),
                        "project": str(ws),
                        "source": "codex",
                        "mtime": "2026-08-29T00:00:00+00:00",
                    }
                ],
                "archived": [],
                "deleted": [],
            }
        )
    )
    shutil.move(str(ws), str(new))

    # Simulate cut after rebind_workspace already rewrote the db, before registry committed.
    db = sqlite3.connect(codex_home / "state_5.sqlite")
    db.execute("UPDATE threads SET cwd = ? WHERE id = 'c1'", (str(new),))
    db.commit()
    db.close()

    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0
    thread = json.loads(reg.read_text())["threads"][0]
    assert thread["project"] == str(new)
    assert thread["locationPinned"] is True

    # Second retarget with nothing left to do must also exit 0.
    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0


_WS_HOOK_SITECUSTOMIZE = """
import os
import signal
import time
from pathlib import Path

from ringleader.commands import move_workspace as mw

if os.environ.get("RL_WS_CUT_BETWEEN"):
    _real_relocate = mw._relocate_storage

    def _hooked_relocate(*args, **kwargs):
        result = _real_relocate(*args, **kwargs)
        Path(os.environ["RL_WS_CUT_BETWEEN"]).write_text("relocated", encoding="utf-8")
        time.sleep(float(os.environ.get("RL_WS_SLEEP", "0.5")))
        return result

    mw._relocate_storage = _hooked_relocate

if os.environ.get("RL_WS_CUT_DURING_MOVE"):
    _real_move = mw.shutil.move

    def _hooked_move(src, dst, *args, **kwargs):
        res = _real_move(src, dst, *args, **kwargs)
        Path(os.environ["RL_WS_CUT_DURING_MOVE"]).write_text("moved", encoding="utf-8")
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.5)
        return res

    mw.shutil.move = _hooked_move
"""


def _subprocess_world(tmp_path):
    home = tmp_path / "home"
    data = tmp_path / "data"
    projects = tmp_path / "projects"
    bin_dir = tmp_path / "bin"
    hook_dir = tmp_path / "hook"
    for d in (home, data, projects, bin_dir, hook_dir):
        d.mkdir(parents=True)
    hl = bin_dir / "hooklinesinker"
    hl.write_text('#!/bin/sh\necho \'{"protocol": 1, "sessions": [], "problems": []}\'\n')
    hl.chmod(0o755)
    (hook_dir / "sitecustomize.py").write_text(_WS_HOOK_SITECUSTOMIZE, encoding="utf-8")

    ws = tmp_path / "ws"
    ws.mkdir()
    slug_dir = projects / slugify(str(ws))
    slug_dir.mkdir(parents=True)
    transcript = slug_dir / "s1.jsonl"
    transcript.write_text(json.dumps({"type": "user", "cwd": str(ws), "sessionId": "s1"}) + "\n")
    reg = data / "ringleader" / "registry.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [
                    {
                        "sessionId": "s1",
                        "file": str(transcript),
                        "project": str(ws),
                        "source": "claude-code",
                        "mtime": "2026-08-29T00:00:00+00:00",
                        "decision": "keep-going",
                        "note": "important note",
                    }
                ],
                "archived": [
                    {
                        "sessionId": "a1",
                        "source": "claude-code",
                        "project": str(ws),
                        "originalPath": str(slug_dir / "a1.jsonl"),
                        "archivedPath": str(data / "ringleader" / "archive" / "a1.jsonl"),
                        "thread": {
                            "sessionId": "a1",
                            "source": "claude-code",
                            "project": str(ws),
                            "file": str(slug_dir / "a1.jsonl"),
                        },
                    }
                ],
                "deleted": [],
            }
        )
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_DATA_HOME": str(data),
        "SESSION_TRACKER_PROJECTS_DIR": str(projects),
        "CODEX_SESSIONS_DIR": str(tmp_path / "no-codex"),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "PYTHONPATH": f"{hook_dir}:{os.environ.get('PYTHONPATH', '')}".rstrip(":"),
    }
    return ws, tmp_path / "moved", reg, projects, env


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_real_rl_move_defers_signal_between_storage_and_registry(tmp_path, sig):
    ws, new, reg, projects, env = _subprocess_world(tmp_path)
    marker = tmp_path / "marker"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-m",
            "ringleader",
            "workspace",
            "move",
            str(ws),
            str(new),
            "--yes",
            "--registry",
            str(reg),
        ],
        env={**env, "RL_WS_CUT_BETWEEN": str(marker)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 15.0
    while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), "hook did not fire"
    proc.send_signal(sig)
    proc.communicate(timeout=15)

    assert new.is_dir() and not ws.exists()
    moved_file = projects / slugify(str(new)) / "s1.jsonl"
    assert moved_file.exists()
    saved = json.loads(reg.read_text())
    thread = saved["threads"][0]
    assert thread["project"] == str(new)
    assert thread["file"] == str(moved_file)
    assert thread["locationPinned"] is True

    assert thread["decision"] == "keep-going"
    assert thread["note"] == "important note"
    assert saved["archived"][0]["project"] == str(new)
    assert saved["archived"][0]["thread"]["project"] == str(new)


def test_real_rl_move_survives_closed_terminal_between_storage_and_registry(tmp_path):
    ws, new, reg, projects, env = _subprocess_world(tmp_path)
    marker = tmp_path / "marker"
    child = pexpect.spawn(
        sys.executable,
        [
            "-P",
            "-m",
            "ringleader",
            "workspace",
            "move",
            str(ws),
            str(new),
            "--yes",
            "--registry",
            str(reg),
        ],
        env={**env, "RL_WS_CUT_BETWEEN": str(marker)},
        dimensions=(24, 80),
        encoding=None,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not marker.exists() and child.isalive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists(), "hook did not fire"
        devnull = os.open("/dev/null", os.O_RDWR)
        os.dup2(devnull, child.child_fd)
        os.close(devnull)
        end = time.monotonic() + 10.0
        status = None
        while time.monotonic() < end:
            pid, st = os.waitpid(child.pid, os.WNOHANG)
            if pid:
                status = os.waitstatus_to_exitcode(st)
                child.ptyproc.terminated = True
                break
            time.sleep(0.02)
        assert status is not None
    finally:
        if child.isalive():
            child.terminate(force=True)

    assert new.is_dir() and not ws.exists()
    moved_file = projects / slugify(str(new)) / "s1.jsonl"
    assert moved_file.exists()
    saved = json.loads(reg.read_text())
    thread = saved["threads"][0]
    assert thread["project"] == str(new)
    assert thread["file"] == str(moved_file)
    assert thread["locationPinned"] is True

    assert thread["decision"] == "keep-going"
    assert thread["note"] == "important note"


def test_real_rl_move_cut_during_workspace_move_finishes_with_retarget(tmp_path):
    ws, new, reg, projects, env = _subprocess_world(tmp_path)
    marker = tmp_path / "marker"
    proc = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            "ringleader",
            "workspace",
            "move",
            str(ws),
            str(new),
            "--yes",
            "--registry",
            str(reg),
        ],
        env={**env, "RL_WS_CUT_DURING_MOVE": str(marker)},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )
    assert marker.exists()
    assert proc.returncode == -signal.SIGTERM
    assert new.is_dir() and not ws.exists()
    # Storage and registry were not updated yet because the signal hit during shutil.move.
    assert (projects / slugify(str(ws)) / "s1.jsonl").exists()
    assert json.loads(reg.read_text())["threads"][0]["project"] == str(ws)

    retarget = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            "ringleader",
            "workspace",
            "retarget",
            str(ws),
            str(new),
            "--yes",
            "--registry",
            str(reg),
        ],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )
    assert retarget.returncode == 0, retarget.stdout + retarget.stderr
    moved_file = projects / slugify(str(new)) / "s1.jsonl"
    assert moved_file.exists()
    thread = json.loads(reg.read_text())["threads"][0]
    assert thread["project"] == str(new)
    assert thread["file"] == str(moved_file)
    assert thread["locationPinned"] is True


def test_pi_append_during_move_stops_unfinished_and_retarget_completes(tmp_path, monkeypatch):
    from ringleader.sources import pi as pi_mod

    ws, stranger, new = tmp_path / "a" / "b", tmp_path / "a-b", tmp_path / "moved"
    store, reg = _pi_world(tmp_path, monkeypatch, [("p1", ws), ("p2", stranger)])
    dst = store / pi_slug(str(new)) / "2026-12-01T00-00-00-000Z_p1.jsonl"
    appended = json.dumps({"type": "message", "id": "m2", "message": {"content": "late"}}) + "\n"
    real_copy = pi_mod.shutil.copyfileobj

    def copy_then_append(src, out):
        real_copy(src, out)
        with dst.open("a", encoding="utf-8") as fh:
            fh.write(appended)

    monkeypatch.setattr(pi_mod.shutil, "copyfileobj", copy_then_append)
    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 1
    assert dst.read_text(encoding="utf-8").count(appended) == 1
    assert json.loads(dst.read_text(encoding="utf-8").splitlines()[0])["cwd"] == str(ws)

    monkeypatch.setattr(pi_mod.shutil, "copyfileobj", real_copy)
    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0
    lines = dst.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["cwd"] == str(new)
    assert len(lines) == 2
    assert json.loads(lines[1])["id"] == "m2"
    threads = {t["sessionId"]: t for t in json.loads(reg.read_text())["threads"]}
    assert (threads["p1"]["file"], threads["p1"]["project"], threads["p1"]["locationPinned"]) == (
        str(dst),
        str(new),
        True,
    )


def test_pi_fork_cut_between_transcript_and_header_repoints_parent_on_retarget(
    tmp_path, monkeypatch
):
    from ringleader.devtools.isolation import agent_store_env
    from ringleader.sources import pi as pi_mod

    for k, v in agent_store_env(tmp_path).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)
    store = tmp_path / "_pi"

    ws, new = tmp_path / "ws", tmp_path / "moved"
    ws.mkdir()
    old_dir = store / pi_slug(str(ws))
    old_dir.mkdir(parents=True)
    parent = old_dir / "2026-08-29T00-00-00-000Z_parent.jsonl"
    fork = old_dir / "2026-08-29T00-00-01-000Z_fork.jsonl"
    msg = json.dumps({"type": "message", "id": "m1", "message": {"role": "user", "content": "hi"}})
    parent.write_text(
        json.dumps({"type": "session", "id": "parent", "cwd": str(ws)}) + "\n" + msg + "\n"
    )
    fork.write_text(
        json.dumps({"type": "session", "id": "fork", "cwd": str(ws), "parentSession": str(parent)})
        + "\n"
        + msg
        + "\n"
    )
    reg = tmp_path / "registry.json"
    reg.write_text(
        json.dumps(
            {
                "version": 2,
                "threads": [
                    {
                        "sessionId": "parent",
                        "file": str(parent),
                        "project": str(ws),
                        "source": "pi",
                        "mtime": "2026-08-29T00:00:00+00:00",
                    },
                    {
                        "sessionId": "fork",
                        "file": str(fork),
                        "project": str(ws),
                        "source": "pi",
                        "mtime": "2026-08-29T00:00:01+00:00",
                    },
                ],
                "archived": [],
                "deleted": [],
            }
        )
    )

    real_rewrite = pi_mod._rewrite_header

    def fail_rewrite(*_args, **_kwargs):
        raise OSError("simulated cut before header rewrite")

    monkeypatch.setattr(pi_mod, "_rewrite_header", fail_rewrite)
    assert move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]) == 1

    new_dir = store / pi_slug(str(new))
    moved_parent = new_dir / parent.name
    moved_fork = new_dir / fork.name
    assert moved_parent.exists() and moved_fork.exists()

    monkeypatch.setattr(pi_mod, "_rewrite_header", real_rewrite)
    assert move_workspace.cmd_retarget([str(ws), str(new), "--registry", str(reg), "--yes"]) == 0

    fork_header = json.loads(moved_fork.read_text().splitlines()[0])
    assert fork_header["cwd"] == str(new)
    assert fork_header["parentSession"] == str(moved_parent)


_AUDIT_EVENTS = {"os.rename", "os.mkdir", "os.remove", "sqlite3.connect"}


def _shared_world(root, monkeypatch, kind):
    from ringleader.devtools.isolation import agent_store_env
    from ringleader.slug import droid_slug

    root.mkdir()
    for k, v in agent_store_env(root).items():
        monkeypatch.setenv(k, v)
    for k, d in (("XDG_DATA_HOME", "_data"), ("XDG_STATE_HOME", "_state"), ("HOME", "_home")):
        monkeypatch.setenv(k, str(root / d))
    monkeypatch.setattr(move_workspace, "_git_for", lambda p: None)
    projects = root / "_claude"
    monkeypatch.setenv("SESSION_TRACKER_PROJECTS_DIR", str(projects))

    ws, stranger = (
        (root / "my-app", root / "my_app") if kind == "cursor" else (root / "a" / "b", root / "a-b")
    )
    new = root / "moved"
    ws.mkdir(parents=True)
    stranger.mkdir(parents=True)
    ts = "2026-12-01T00:00:00+00:00"
    rows = []

    def put(p, *lines):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("".join(json.dumps(x) + "\n" for x in lines))

    def add(sid, source, file, project):
        rows.append(
            {
                "sessionId": sid,
                "file": str(file),
                "project": str(project),
                "source": source,
                "mtime": ts,
                "decision": f"d-{sid}",
                "note": f"n-{sid}",
            }
        )

    for n, cwd in (("1", ws), ("9", stranger)):
        if kind == "claude":
            f = projects / slugify(str(cwd)) / f"c{n}.jsonl"
            put(f, {"type": "user", "cwd": str(cwd), "sessionId": f"c{n}", "timestamp": ts})
            put(f.with_suffix("") / "sub.jsonl", {"x": 1})
            add(f"c{n}", "claude-code", f, cwd)
        elif kind == "droid":
            f = (
                Path(os.environ["FACTORY_HOME_OVERRIDE"])
                / ".factory"
                / "sessions"
                / droid_slug(str(cwd))
                / f"q{n}.jsonl"
            )
            put(f, {"type": "session_start", "id": f"q{n}", "cwd": str(cwd)})
            f.with_suffix(".settings.json").write_text("{}")
            add(f"q{n}", "droid", f, cwd)
        elif kind == "pi":
            f = root / "_pi" / pi_slug(str(cwd)) / f"2026-12-01T00-00-00-000Z_p{n}.jsonl"
            put(f, {"type": "session", "id": f"p{n}", "cwd": str(cwd)})
            put(f.with_suffix("") / "run.jsonl", {"x": 1})
            add(f"p{n}", "pi", f, cwd)
        elif kind == "cursor":
            chat = root / "_cursor" / "chats" / cursor_chat_key(str(cwd)) / f"u{n}"
            put(chat / "meta.json", {"hasConversation": True, "cwd": str(cwd)})
            f = (
                root
                / "_cursor"
                / "projects"
                / cursor_slug(str(cwd))
                / "agent-transcripts"
                / f"u{n}"
                / f"u{n}.jsonl"
            )
            put(f, {"role": "user", "message": {"content": [{"type": "text", "text": "hi"}]}})
            add(f"u{n}", "cursor", f, cwd)
        elif kind == "codex":
            home = root / "codexh"
            home.mkdir(exist_ok=True)
            monkeypatch.setenv("CODEX_HOME", str(home))
            monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home / "sessions"))
            monkeypatch.setenv("CODEX_SQLITE_HOME", str(home))
            con = sqlite3.connect(home / "state_5.sqlite")
            con.execute(
                "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, cwd TEXT)"
            )
            f = home / "sessions/2026/08/29" / f"rollout-x{n}.jsonl"
            put(f, {"type": "session_meta", "payload": {"id": f"x{n}", "cwd": str(cwd)}})
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (f"x{n}", str(f), str(cwd)))
            con.commit()
            con.close()
            add(f"x{n}", "codex", f, cwd)

    reg = root / "registry.json"
    reg.write_text(json.dumps({"version": 2, "threads": rows, "archived": [], "deleted": []}))
    return ws, new, reg


def _fork_run(fn, count_path=None, cut=None):
    pid = os.fork()
    if pid == 0:
        code = 70
        try:
            devnull = os.open("/dev/null", os.O_RDWR)
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
            os.close(devnull)
            count = [0]

            def hook(ev, _args):
                if ev in _AUDIT_EVENTS:
                    count[0] += 1
                    if cut is not None and count[0] == cut:
                        os._exit(99)

            sys.addaudithook(hook)
            code = fn()
            code = 0 if code is None else code
            if count_path is not None:
                count_path.write_text(str(count[0]))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        finally:
            os._exit(code)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def _snapshot(root, reg):
    from ringleader.slug import droid_slug

    raw = reg.read_text()
    for pat, rep in (
        (str(root), "ROOT"),
        (cursor_slug(str(root)), "CSLUG"),
        (slugify(str(root)), "SLUG"),
        (droid_slug(str(root)), "DSLUG"),
    ):
        raw = raw.replace(pat, rep)
    r = json.loads(raw)
    threads = {
        t["sessionId"]: {
            k: v
            for k, v in t.items()
            if v is not None
            and k
            not in (
                "deletedAt",
                "mtime",
                "fileFingerprint",
                "gitCheckedAt",
                "updatedAt",
                "gitRoot",
                "sizeBytes",
            )
            and not (k == "locationPinned" and t.get("source") in ("pi", "cursor"))
        }
        for t in r["threads"]
    }
    files = []
    for base in ("_claude", "_pi", "_cursor", "_factory", "codexh"):
        if (root / base).exists():
            for p in (root / base).rglob("*"):
                if p.is_file() and p.suffix in (".jsonl", ".json"):
                    rel = str(p).replace(str(root), "ROOT")
                    for pat, rep in (
                        (cursor_slug(str(root)), "CSLUG"),
                        (slugify(str(root)), "SLUG"),
                        (droid_slug(str(root)), "DSLUG"),
                    ):
                        rel = rel.replace(pat, rep)
                    for d in ("moved", "my-app", "my_app"):
                        rel = rel.replace(cursor_chat_key(str(root / d)), f"K<{d}>")
                    files.append((rel, p.read_text().replace(str(root), "ROOT")))
    idx = []
    if (root / "codexh/state_5.sqlite").exists():
        con = sqlite3.connect(root / "codexh/state_5.sqlite")
        idx = [
            (a, b.replace(str(root), "ROOT"))
            for a, b in con.execute("SELECT id, cwd FROM threads ORDER BY id")
        ]
        con.close()
    return {"threads": threads, "files": sorted(files), "index": idx}


@pytest.mark.parametrize("kind", ["claude", "droid", "pi", "cursor", "codex"])
def test_shared_folder_cut_at_every_step_recovers_without_no_scan(tmp_path, monkeypatch, kind):
    base = tmp_path.resolve()
    gold_root = base / "gold"
    ws, new, reg = _shared_world(gold_root, monkeypatch, kind)
    count_file = base / "count"
    assert (
        _fork_run(
            lambda: move_workspace.cmd_move([str(ws), str(new), "--registry", str(reg), "--yes"]),
            count_path=count_file,
        )
        == 0
    )
    total = int(count_file.read_text())
    gold = _snapshot(gold_root, reg)

    for step in range(1, total + 1):
        root = base / f"cut-{step:03d}"
        ws, new, reg = _shared_world(root, monkeypatch, kind)
        args = [str(ws), str(new), "--registry", str(reg), "--yes"]
        assert _fork_run(lambda a=args: move_workspace.cmd_move(a), cut=step) == 99
        fn = (
            move_workspace.cmd_retarget
            if new.exists() and not ws.exists()
            else move_workspace.cmd_move
        )
        assert _fork_run(lambda f=fn, a=args: f(a)) == 0
        assert _snapshot(root, reg) == gold, f"{kind} diverged at step {step}/{total}"
