import json
import os
from pathlib import Path

from ringleader.generated import GeneratedFiles, loadout_outputs


def _record(folder: Path, name: str, text: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


def test_malformed_records_are_skipped_and_valid_ones_kept(tmp_path):
    written = tmp_path / ".config" / "loadout" / "written"
    target = tmp_path / "settings.json"
    _record(written, "good.json", json.dumps({"written": {str(target): {"kind": "text"}}}))
    _record(written, "broken.json", "{broken")
    _record(written, "list.json", "[]")
    _record(written, "names.json", json.dumps({"written": ["a"]}))

    expected = GeneratedFiles(frozenset({Path(os.path.realpath(target))}))
    assert loadout_outputs({}, tmp_path) == expected


def test_records_are_read_from_xdg_config_home(tmp_path):
    config = tmp_path / "xdg"
    target = tmp_path / "hooks.json"
    _record(config / "loadout" / "written", "r.json", json.dumps({"written": {str(target): {}}}))

    assert loadout_outputs({"XDG_CONFIG_HOME": str(config)}, tmp_path / "home").owns(target)
