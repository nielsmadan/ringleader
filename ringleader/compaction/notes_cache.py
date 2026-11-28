from __future__ import annotations

import re
from pathlib import Path
from typing import Final

from ..stateio import atomic_write_text

_KEY: Final = re.compile(r"[0-9a-f]{64}")


class FileNotesCache:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, key: str) -> Path:
        if not _KEY.fullmatch(key):
            raise ValueError(f"notes cache key must be a sha256 hex digest, got {key!r}")
        return self.directory / f"{key}.md"

    def get(self, key: str) -> str | None:
        try:
            return self._path(key).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def put(self, key: str, notes: str) -> None:
        atomic_write_text(self._path(key), notes)

    def prune(self, cutoff: float) -> int:
        removed = 0
        for path in self.directory.glob("*.md") if self.directory.is_dir() else ():
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        return removed
