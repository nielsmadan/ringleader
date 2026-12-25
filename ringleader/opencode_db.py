from __future__ import annotations

import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path

from . import exclusions
from .paths import data_home


def default_opencode_db() -> Path:
    return Path(os.environ.get("OPENCODE_DB") or data_home() / "opencode" / "opencode.db")


def stored_ids(path: Path, table: str, ids: Sequence[str]) -> set[str]:
    """Which of `ids` the store holds; reads no other column."""
    connection = connect_read_only(path)
    try:
        wanted = ", ".join("?" * len(ids))
        return {
            i for (i,) in connection.execute(f"SELECT id FROM {table} WHERE id IN ({wanted})", ids)
        }
    finally:
        connection.close()


def connect_read_only(path: str | Path, *, timeout: float = 0.1) -> sqlite3.Connection:
    exclusions.check(path)
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=timeout)
    connection.execute("PRAGMA query_only = ON")
    return connection
