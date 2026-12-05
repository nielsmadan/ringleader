import json
import sqlite3
from pathlib import Path

# Devin's own DDL, copied from a real sessions.db (schema migration 21, 2026-11-26)
SCHEMA = """
CREATE TABLE sessions (
  id TEXT PRIMARY KEY,
  working_directory TEXT NOT NULL,
  backend_type TEXT NOT NULL,
  model TEXT NOT NULL,
  agent_mode TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  last_activity_at INTEGER NOT NULL, title TEXT, main_chain_id INTEGER,
  shell_last_seen_index INTEGER DEFAULT 0, cogs_json TEXT, workspace_dirs TEXT,
  hidden INTEGER NOT NULL DEFAULT 0, metadata TEXT);
CREATE TABLE message_nodes (
  row_id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  node_id INTEGER NOT NULL,
  parent_node_id INTEGER,
  chat_message TEXT NOT NULL,
  created_at INTEGER NOT NULL, metadata TEXT,
  FOREIGN KEY (session_id) REFERENCES sessions(id),
  UNIQUE(session_id, node_id)
);
CREATE TABLE subagent_heads (
    session_id    TEXT    NOT NULL,
    agent_id      TEXT    NOT NULL,
    chain_node_id INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL,
    PRIMARY KEY (session_id, agent_id),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
"""

T0 = 1_796_000_000


def create(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA)
    connection.close()
    return path


def add_session(path: Path, session_id: str, **row: object) -> None:
    """A `sessions` row; `cwd`, `title`, `head`, `created` and `last` override the defaults."""
    created = row.get("created", T0)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO sessions (id, working_directory, backend_type, model, agent_mode,"
            " created_at, last_activity_at, title, main_chain_id, metadata)"
            " VALUES (?, ?, 'windsurf', 'swe-2-medium', 'normal', ?, ?, ?, ?, ?)",
            (
                session_id,
                row.get("cwd", "/work/app"),
                created,
                row.get("last", created),
                row.get("title", "A title"),
                row.get("head"),
                json.dumps({"total_credit_cost": 0, "total_acu_cost": 0.0, "client_meta": {}}),
            ),
        )
    connection.close()


def message(role: str, content: object, **meta: object) -> dict[str, object]:
    """A `chat_message`; `source` is the telemetry source, the rest is message metadata."""
    source = meta.pop("source", role)
    request_id = meta.get("request_id")
    return {
        "message_id": request_id or f"{role}-{content!s:.20}",
        "role": role,
        "content": content,
        "tool_calls": [],
        "metadata": {
            "is_user_input": None,
            "metrics": None,
            "created_at": "2026-12-01T10:00:00Z",
            **meta,
            "telemetry": {"source": source, "operation": "unknown"},
        },
    }


def prompt(text: str) -> dict[str, object]:
    return message("user", text, source="user", is_user_input=True)


def reply(text: str, **meta: object) -> dict[str, object]:
    return message("assistant", text, **meta)


def add_node(
    path: Path,
    session_id: str,
    node_id: int,
    parent: int | None,
    chat: dict[str, object] | str,
    **compaction: object,
) -> None:
    """A `message_nodes` row; `summarized_from` and `prior_ids` mark compaction."""
    prior_ids = compaction.get("prior_ids")
    metadata = {
        "summarized_from": compaction.get("summarized_from"),
        "num_tokens_preceding": None,
        "is_system_prefix": None,
        **({"extensions": {"compact/prior_node_ids": prior_ids}} if prior_ids else {}),
    }
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO message_nodes (session_id, node_id, parent_node_id, chat_message,"
            " created_at, metadata) VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id,
                node_id,
                parent,
                chat if isinstance(chat, str) else json.dumps(chat),
                T0,
                json.dumps(metadata),
            ),
        )
    connection.close()


def add_chain(
    path: Path, session_id: str, messages: list[dict[str, object]], *, start: int = 0
) -> int:
    """Append `messages` as one linear chain and return the id of its last node."""
    for offset, chat in enumerate(messages):
        node_id = start + offset
        add_node(path, session_id, node_id, node_id - 1 if node_id > start else None, chat)
    return start + len(messages) - 1
