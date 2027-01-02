import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ringleader import contract, harvesting, presence, registry
from ringleader.devtools import gui_world
from ringleader.devtools.isolation import agent_store_env

NOW_DT = datetime(2026, 10, 15, 12, tzinfo=UTC)


def _run(script: Path, *args: str, stdin: str = "", env: dict[str, str] | None = None) -> str:
    done = subprocess.run(
        [str(script), *args], input=stdin, capture_output=True, text=True, check=True, env=env
    )
    return done.stdout


def test_world_registry_config_and_marker(tmp_path):
    root = tmp_path / "w"
    world = gui_world.build_world(root, now=NOW_DT, threads=40)
    reg = registry.load_registry(world.registry_path)
    config = json.loads((root / "xdg-data" / "ringleader" / "config.json").read_text())
    assert (root / ".gui-world").is_file()
    assert len(reg["threads"]) >= 1
    assert config["ai_command_prefix"] == [str(root / "bin" / "fake-harvest")]
    assert config["session_filters"] == ["zz-hidden*"]
    assert world.env["RINGLEADER_CLAUDE_SETTINGS"] == str(root / "claude-settings.json")
    stores = agent_store_env(world.root)
    assert {name: world.env.get(name) for name in stores} == stores


def test_fake_hooklinesinker_reports_one_running_visible_session(tmp_path):
    root = tmp_path / "w"
    world = gui_world.build_world(root, now=NOW_DT, threads=40)
    binary = root / "xdg-data" / "hooklinesinker" / "bin" / "hooklinesinker"
    doc = json.loads(_run(binary, "sessions", "--json"))
    running = doc["sessions"][0]
    reg = registry.load_registry(world.registry_path)
    thread = next(t for t in reg["threads"] if t["sessionId"] == running["session"]["id"])
    assert running["running"] is True
    assert thread.get("filteredBy") is None
    assert registry.qualified_id(thread) in {r["id"] for r in _list_rows(reg)}
    assert _run(binary, "doctor", "--json").strip() == "{}"
    live = presence.PresenceClient(executable=binary).require_running_session_ids()
    assert live == frozenset({("claude", running["session"]["id"])})


def _list_rows(reg):
    return _list(reg)["sessions"]


def _list(reg):
    return contract.list_payload(
        reg,
        NOW_DT.isoformat(),
        registry_path="x",
        scan=None,
        surroundings=contract.Surroundings(
            contract.PresenceView.unknown("not probed", "failed"), 24, 0, ()
        ),
    )


def test_the_default_world_keeps_sessions_in_two_projects(tmp_path):
    world = gui_world.build_world(tmp_path / "w", now=NOW_DT)
    kept = _list(registry.load_registry(world.registry_path))["kept"]
    assert len({row["project"] for row in kept}) == 2
    assert {row["decision"] for row in kept} == {"keep"}


def test_the_default_world_snoozes_sessions_waking_soon_and_later(tmp_path):
    world = gui_world.build_world(tmp_path / "w", now=NOW_DT)
    doc = _list(registry.load_registry(world.registry_path))
    soon = set(doc["home"]["waking_soon"])
    snoozed = {row["id"] for row in doc["snoozed"]}
    assert len(soon) >= 2
    assert soon < snoozed
    assert len(snoozed - soon) >= 2
    assert world.running_id in {row["id"] for row in doc["sessions"]}


def test_the_extra_snoozes_leave_the_fixture_roles_alone(tmp_path):
    world = gui_world.build_world(tmp_path / "w", now=NOW_DT)
    threads = registry.load_registry(world.registry_path)["threads"]
    expired = [
        t for t in threads if t.get("snoozedUntil", "") and t["snoozedUntil"] < NOW_DT.isoformat()
    ]
    finishing = [t for t in threads if t.get("finishOnExit")]
    assert [t["snoozedAt"] for t in expired] == [(NOW_DT - timedelta(days=9)).isoformat()]
    assert [t["snoozedAt"] for t in finishing] == [None]


def test_fake_harvest_is_empty_only_for_proj_00(tmp_path):
    root = tmp_path / "w"
    gui_world.build_world(root, now=NOW_DT, threads=40)
    script = root / "bin" / "fake-harvest"
    fast = {"GUI_WORLD_HARVEST_DELAY": "0", "PATH": "/usr/bin:/bin"}
    empty = json.loads(
        _run(script, stdin=harvesting.build_prompt({"project": "/x/proj-00"}, "t"), env=fast)
    )
    full = json.loads(
        _run(script, stdin=harvesting.build_prompt({"project": "/x/proj-01"}, "t"), env=fast)
    )
    assert empty["structured_output"]["summary"] == ""
    assert full["structured_output"]["summary"] != ""
    assert len(full["structured_output"]["gotchas"]) == 1


def test_claude_stub_exits_97(tmp_path):
    root = tmp_path / "w"
    gui_world.build_world(root, now=NOW_DT, threads=40)
    done = subprocess.run(
        [str(root / "bin" / "claude")], capture_output=True, text=True, check=False
    )
    assert (done.returncode, "must not run here" in done.stderr) == (97, True)


def test_exports_are_rooted_and_end_with_path(tmp_path, capsys):
    root = tmp_path / "w"
    assert gui_world.main(["--root", str(root), "--threads", "40", "--exports"]) == 0
    lines = capsys.readouterr().out.splitlines()
    data_home = next(line for line in lines if line.startswith("export XDG_DATA_HOME="))
    assert str(root.resolve()) in data_home
    assert lines[-1].startswith("export PATH=")
    assert lines[-1].endswith(':"$PATH"')


def test_refuses_to_build_in_agent_state_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    target = tmp_path / "home" / ".claude" / "x"
    assert gui_world.main(["--root", str(target)]) == 1
    assert not target.exists()


def test_refuses_an_unmarked_directory_and_keeps_its_files(tmp_path):
    root = tmp_path / "precious"
    root.mkdir()
    (root / "keep.txt").write_text("mine")
    assert gui_world.main(["--root", str(root)]) == 1
    assert (root / "keep.txt").read_text() == "mine"


def test_rebuilds_a_root_left_by_a_crashed_build(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    (root / ".gui-world").write_text("")
    assert gui_world.main(["--root", str(root), "--threads", "40"]) == 0
    assert (root / "xdg-data" / "ringleader" / "registry.json").is_file()


def test_refuses_an_empty_unmarked_directory(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    assert gui_world.main(["--root", str(root)]) == 1
    assert root.is_dir()
    assert not (root / ".gui-world").exists()


def test_refuses_a_root_that_is_a_file(tmp_path):
    root = tmp_path / "file"
    root.write_text("x")
    assert gui_world.main(["--root", str(root)]) == 1
    assert root.read_text() == "x"


def test_too_few_threads_fails_before_touching_the_root(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    (root / ".gui-world").write_text("")
    (root / "old.txt").write_text("old")
    assert gui_world.main(["--root", str(root), "--threads", "1"]) == 1
    assert (root / "old.txt").read_text() == "old"


def test_the_world_builds_as_a_module_of_the_installed_package(tmp_path):
    root = tmp_path / "w"
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "ringleader.devtools.gui_world",
            "--root",
            str(root),
            "--threads",
            "4",
            "--exports",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    exports = done.stdout.splitlines()
    assert exports[-1] == f'export PATH={root.resolve() / "bin"}:"$PATH"'
    assert any(line.startswith("export XDG_DATA_HOME=") for line in exports)
    assert (root / ".gui-world").exists()


def test_the_world_seeds_usage_accounts_and_cached_reports(tmp_path, monkeypatch, capsys):
    from ringleader.cli import main

    root = tmp_path / "w"
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-real-looking")
    world = gui_world.build_world(root, now=datetime.now(UTC), threads=40)
    for name, value in world.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert main(["usage", "account", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["accounts"]
    assert [(a["provider"], a["origin"]) for a in listed] == [
        ("claude", "detected"),
        ("openrouter", "added"),
    ]
    claude, team = (a["id"] for a in listed)
    assert main(["usage", "token", "--json", "--cached", f"--account={team}"]) == 0
    token = json.loads(capsys.readouterr().out)["results"]
    assert [(r["scope"], r["status"], r["cached"]) for r in token] == [
        ("key", "ok", True),
        ("activity", "uncached", False),
        ("credits", "ok", True),
    ]
    assert main(["usage", "subscription", "--json", f"--account={claude}"]) == 0
    [capture] = json.loads(capsys.readouterr().out)["results"]
    assert (capture["status"], capture["stale"]) == ("ok", False)
    assert world.env["RINGLEADER_USAGE_SECRET_FILE"] == str(root.resolve() / "usage-secrets.json")


def test_the_world_hides_the_host_antigravity_account(tmp_path, monkeypatch, capsys):
    from ringleader.cli import main

    host = tmp_path / "host"
    (host / ".gemini" / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(host))
    world = gui_world.build_world(tmp_path / "w", now=datetime.now(UTC), threads=40)
    for name, value in world.env.items():
        monkeypatch.setenv(name, value)
    assert main(["usage", "account", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["accounts"]
    assert [(a["provider"], a["origin"]) for a in listed] == [
        ("claude", "detected"),
        ("openrouter", "added"),
    ]
    ag_home = Path(world.env["RINGLEADER_ANTIGRAVITY_HOME"])
    assert ag_home == (tmp_path / "w").resolve() / "antigravity-home"
    assert ag_home.is_dir()


def test_exports_unset_provider_credentials_first(tmp_path, capsys):
    assert gui_world.main(["--root", str(tmp_path / "w"), "--threads", "40", "--exports"]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first.split() == ["unset", *gui_world.PROVIDER_CREDENTIALS]
