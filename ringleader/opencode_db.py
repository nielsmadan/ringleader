from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from .paths import data_home


def default_opencode_db() -> Path:
    return Path(os.environ.get("OPENCODE_DB") or data_home() / "opencode" / "opencode.db")


def connect_read_only(path: str | Path, *, timeout: float = 0.1) -> sqlite3.Connection:
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=timeout)
    connection.execute("PRAGMA query_only = ON")
    return connection
