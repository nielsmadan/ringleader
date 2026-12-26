from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard

from .. import exclusions
from ..agents import canonical_agent
from .model import Conversation, PreservationError, unique_object
from .serialization import dumps

MAX_DB_BYTES = 512 * 1024 * 1024
_MAX_PARENT_SCAN_BYTES = 512 * 1024 * 1024
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


@dataclass(frozen=True)
class SnapshotFile:
    name: str
    data: bytes

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


@dataclass(frozen=True)
class TransformOptions:
    compact: bool = False
    version: int = 1
    portable_version: int = 0


@dataclass(frozen=True)
class SourceSnapshot:
    conversation: Conversation
    files: tuple[SnapshotFile, ...]
    format_profile: str
    metadata: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()

    def identity(self, options: TransformOptions | None = None) -> str:
        options = options or TransformOptions()
        if options.version != 1:
            raise PreservationError("Unsupported transform version")
        names = [item.name for item in self.files]
        keys = [key for key, _ in self.metadata]
        if len(set(names)) != len(names) or len(set(keys)) != len(keys):
            raise PreservationError("Duplicate source snapshot file or metadata identity")
        payload = {
            "version": 1,
            "canonical": hashlib.sha256(dumps(self.conversation)).hexdigest(),
            "files": sorted((item.name, item.digest) for item in self.files),
            "profile": self.format_profile,
            "metadata": sorted(self.metadata),
            "transform": {
                "compact": options.compact,
                "version": options.version,
                **({"portable": options.portable_version} if options.portable_version else {}),
            },
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


def _identity(stat: os.stat_result) -> tuple[int, ...]:
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def snapshot_files(
    paths: tuple[tuple[str, Path], ...], *, max_bytes: int, attempts: int = 3
) -> tuple[SnapshotFile, ...]:
    if attempts < 1 or max_bytes < 1:
        raise ValueError("Snapshot requires positive byte and retry bounds")
    if len({name for name, _ in paths}) != len(paths):
        raise PreservationError("Duplicate snapshot path label")
    for _, path in paths:
        exclusions.check(path)
    failure: Exception | None = None
    for _ in range(attempts):
        try:
            before = {name: _identity(path.stat()) for name, path in paths}
            result = []
            remaining = max_bytes
            for name, path in paths:
                with path.open("rb") as stream:
                    if _identity(os.fstat(stream.fileno())) != before[name]:
                        raise PreservationError("Source changed before reading")
                    data = stream.read(remaining + 1)
                    if len(data) > remaining:
                        raise PreservationError("Source exceeds snapshot byte limit")
                    remaining -= len(data)
                    if _identity(os.fstat(stream.fileno())) != before[name]:
                        raise PreservationError("Source changed while reading")
                result.append(SnapshotFile(name, data))
            if any(_identity(path.stat()) != before[name] for name, path in paths):
                raise PreservationError("Source bundle changed while reading")
            return tuple(result)
        except (OSError, PreservationError) as exc:
            failure = exc
    raise PreservationError(
        f"Cannot obtain a complete stable source snapshot after {attempts} attempts: {failure}"
    ) from failure


@contextmanager
def database_snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    exclusions.check(path)
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        connection.execute("SELECT name FROM sqlite_schema").fetchall()
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _unreadable_parent(agent: str, native_id: str) -> exclusions.SessionExcluded:
    return exclusions.SessionExcluded(
        f"{agent}:{native_id} could not be checked against the exclusion list"
    )


def _require_id(value: object, agent: str, native_id: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or "\0" in value:
        raise _unreadable_parent(agent, native_id)
    return value


def _require_path(value: object, agent: str, native_id: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise _unreadable_parent(agent, native_id)
    return value


def _iter_jsonl(
    data: bytes, agent: str, native_id: str, *, allow_zstd: bool = False
) -> Iterator[dict[str, Any]]:
    raw_stream: io.BufferedIOBase
    if allow_zstd and data.startswith(_ZSTD_MAGIC):
        reader = zstandard.ZstdDecompressor().stream_reader(
            io.BytesIO(data), read_across_frames=True
        )
        raw_stream = io.BufferedReader(reader)
    else:
        raw_stream = io.BytesIO(data)
    seen = 0
    with raw_stream:
        while True:
            try:
                line = raw_stream.readline(_MAX_PARENT_SCAN_BYTES - seen + 1)
            except (zstandard.ZstdError, OSError):
                raise _unreadable_parent(agent, native_id) from None
            if not line:
                break
            seen += len(line)
            if seen > _MAX_PARENT_SCAN_BYTES:
                raise _unreadable_parent(agent, native_id)
            stripped = line.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped, object_pairs_hook=unique_object)
            except (ValueError, UnicodeError):
                raise _unreadable_parent(agent, native_id) from None
            if not isinstance(row, dict):
                raise _unreadable_parent(agent, native_id)
            yield row


def _codex_parents(payload: object, agent: str, native_id: str) -> Iterator[str]:
    if not isinstance(payload, dict):
        raise _unreadable_parent(agent, native_id)
    for key in ("id", "session_id"):
        val = payload.get(key)
        if val is not None:
            sid = _require_id(val, agent, native_id)
            if sid.casefold() != native_id.casefold():
                yield sid
    for key in ("forked_from_id", "parent_thread_id"):
        val = payload.get(key)
        if val is not None:
            yield _require_id(val, agent, native_id)
    history_base = payload.get("history_base")
    if history_base is not None:
        if not isinstance(history_base, dict):
            raise _unreadable_parent(agent, native_id)
        yield _require_id(history_base.get("thread_id"), agent, native_id)
    source_meta = payload.get("source")
    if isinstance(source_meta, dict):
        subagent = source_meta.get("subagent")
        if subagent is not None and not isinstance(subagent, str):
            if not isinstance(subagent, dict):
                raise _unreadable_parent(agent, native_id)
            spawn = subagent.get("thread_spawn")
            if spawn is not None:
                if not isinstance(spawn, dict):
                    raise _unreadable_parent(agent, native_id)
                val = spawn.get("parent_thread_id")
                if val is not None:
                    yield _require_id(val, agent, native_id)


def _claude_parents(data: bytes, agent: str, native_id: str) -> set[str]:
    parent_ids: set[str] = set()
    for row in _iter_jsonl(data, agent, native_id):
        forked = row.get("forkedFrom")
        if forked is not None:
            if not isinstance(forked, dict):
                raise _unreadable_parent(agent, native_id)
            parent_ids.add(_require_id(forked.get("sessionId"), agent, native_id))
        row_id = row.get("sessionId")
        if row_id is not None:
            sid = _require_id(row_id, agent, native_id)
            if sid.casefold() != native_id.casefold():
                parent_ids.add(sid)
    return parent_ids


def _pi_parents(data: bytes, agent: str, native_id: str) -> set[str]:
    return {
        _require_path(parent, agent, native_id)
        for row in _iter_jsonl(data, agent, native_id)
        if row.get("type") == "session" and (parent := row.get("parentSession")) is not None
    }


def _opencode_parents(data: bytes, agent: str, native_id: str) -> set[str]:
    try:
        graph = json.loads(data, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError):
        raise _unreadable_parent(agent, native_id) from None
    if not isinstance(graph, dict) or not isinstance(graph.get("session"), dict):
        raise _unreadable_parent(agent, native_id)
    parent = graph["session"].get("parent_id")
    return {_require_id(parent, agent, native_id)} if parent is not None else set()


def _droid_parents(data: bytes, agent: str, native_id: str) -> set[str]:
    return {
        _require_id(calling, agent, native_id)
        for row in _iter_jsonl(data, agent, native_id)
        if row.get("type") == "session_start"
        and (calling := row.get("callingSessionId")) is not None
    }


def check_source_parents(
    agent: str, native_id: str, data: bytes, *, registry: Path | None = None
) -> None:
    if not exclusions.current(registry):
        return
    canonical = canonical_agent(agent)
    parent_ids: set[str] = set()
    parent_paths: set[str] = set()
    if canonical == "claude-code":
        parent_ids = _claude_parents(data, canonical, native_id)
    elif canonical == "pi":
        parent_paths = _pi_parents(data, canonical, native_id)
    elif canonical == "codex":
        for row in _iter_jsonl(data, canonical, native_id, allow_zstd=True):
            if row.get("type") == "session_meta":
                parent_ids.update(_codex_parents(row.get("payload"), canonical, native_id))
    elif canonical == "opencode":
        parent_ids = _opencode_parents(data, canonical, native_id)
    elif canonical == "droid":
        parent_ids = _droid_parents(data, canonical, native_id)
    else:
        raise _unreadable_parent(canonical, native_id)
    if parent_ids or parent_paths:
        exclusions.check_parent(
            canonical,
            native_id,
            parent_ids=parent_ids,
            parent_paths=parent_paths,
            registry=registry,
        )
