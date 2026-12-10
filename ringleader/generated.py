"""Agent config files loadout renders (its `$XDG_CONFIG_HOME/loadout/written/*.json`
records), which ringleader reports on instead of editing."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

TOOL = "loadout"


def _canonical(path: Path) -> Path:
    return Path(os.path.realpath(path))


@dataclass(frozen=True)
class GeneratedFiles:
    outputs: frozenset[Path] = frozenset()

    def owns(self, path: Path) -> bool:
        return _canonical(path) in self.outputs


def _recorded_names(record: Path) -> list[str]:
    try:
        document = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    written = document.get("written") if isinstance(document, dict) else None
    return [name for name in written if isinstance(name, str)] if isinstance(written, dict) else []


def loadout_outputs(env: Mapping[str, str], home: Path) -> GeneratedFiles:
    config = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else home / ".config"
    try:
        records = sorted((config / "loadout" / "written").glob("*.json"))
    except OSError:
        return GeneratedFiles()
    return GeneratedFiles(
        frozenset(_canonical(Path(name)) for record in records for name in _recorded_names(record))
    )
