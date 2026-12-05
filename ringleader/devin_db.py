from __future__ import annotations

import os
from pathlib import Path


def default_devin_db(home: Path | None = None) -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str((home or Path.home()) / ".local" / "share")
    return Path(base) / "devin" / "cli" / "sessions.db"
