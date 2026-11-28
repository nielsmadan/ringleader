from ringleader.migrate import migrate, repair_registry_archive_paths


def test_migrate_moves_legacy_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home"))
    old = tmp_path / "repo"
    old.mkdir()
    (old / "registry.json").write_text('{"threads": []}')
    (old / "archive").mkdir()
    moved = migrate(old)
    assert (tmp_path / "home" / "ringleader" / "registry.json").exists()
    assert moved  # non-empty
    # idempotent second run is a no-op
    assert migrate(old) == []


def test_migrate_moves_leftover_archive_when_registry_already_moved(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home"))
    old = tmp_path / "repo"
    old.mkdir()
    # registry already lives in state_dir; only a stale archive/ remains behind
    (tmp_path / "home" / "ringleader").mkdir(parents=True)
    (tmp_path / "home" / "ringleader" / "registry.json").write_text('{"threads": []}')
    (old / "archive").mkdir()
    moved = migrate(old)
    assert (tmp_path / "home" / "ringleader" / "archive").exists()
    assert not (old / "archive").exists()
    assert moved


def test_repair_registry_archive_paths_rewrites_legacy_rows_once(monkeypatch, tmp_path):
    import json

    from ringleader.commands.migrate import cmd_migrate

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home"))
    state = tmp_path / "home" / "ringleader"
    (state / "archive" / "repo").mkdir(parents=True)
    transcript = state / "archive" / "repo" / "a.jsonl"
    transcript.write_text("{}")
    legacy = "/gone/session-tracker/archive/repo/a.jsonl"
    (state / "registry.json").write_text(
        json.dumps(
            {"version": 1, "threads": [], "archived": [{"sessionId": "a", "archivePath": legacy}]}
        )
    )

    assert cmd_migrate([str(tmp_path / "none")]) == 0

    saved = json.loads((state / "registry.json").read_text())
    assert saved["archived"][0]["archivePath"] == str(transcript)
    assert repair_registry_archive_paths() == 0


def test_repair_registry_archive_paths_without_a_registry_is_zero(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home"))

    assert repair_registry_archive_paths() == 0
