from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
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


@dataclass(frozen=True)
class SourceParents:
    ids: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    incomplete: bool = False


def _unreadable_parent(agent: str, native_id: str) -> exclusions.SessionExcluded:
    return exclusions.SessionExcluded(
        f"{agent}:{native_id} could not be checked against the exclusion list"
    )


def _valid_id(value: object) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip() or "\0" in value:
        return None
    return value


def _valid_path(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        return None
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


def _collect_id(
    value: object,
    target: set[str],
    agent: str,
    native_id: str,
    *,
    strict: bool,
    ignore_self: bool = False,
) -> bool:
    parsed = _valid_id(value)
    if parsed is None:
        if strict:
            raise _unreadable_parent(agent, native_id)
        return True
    if not ignore_self or parsed.casefold() != native_id.casefold():
        target.add(parsed)
    return False


def _codex_subagent_parent(
    source_meta: object,
    parent_ids: set[str],
    agent: str,
    native_id: str,
    *,
    strict: bool,
) -> bool:
    if not isinstance(source_meta, dict):
        return False
    subagent = source_meta.get("subagent")
    if subagent is None or isinstance(subagent, str):
        return False
    if not isinstance(subagent, dict):
        if strict:
            raise _unreadable_parent(agent, native_id)
        return True
    spawn = subagent.get("thread_spawn")
    if spawn is None:
        return False
    if not isinstance(spawn, dict):
        if strict:
            raise _unreadable_parent(agent, native_id)
        return True
    val = spawn.get("parent_thread_id")
    if val is None:
        return False
    return _collect_id(val, parent_ids, agent, native_id, strict=strict)


def _codex_meta_parents(
    payload: object,
    parent_ids: set[str],
    agent: str,
    native_id: str,
    *,
    strict: bool,
) -> bool:
    if not isinstance(payload, dict):
        if strict:
            raise _unreadable_parent(agent, native_id)
        return True
    incomplete = False
    for key in ("id", "session_id"):
        if (val := payload.get(key)) is not None:
            incomplete |= _collect_id(
                val, parent_ids, agent, native_id, strict=strict, ignore_self=True
            )
    for key in ("forked_from_id", "parent_thread_id"):
        if (val := payload.get(key)) is not None:
            incomplete |= _collect_id(val, parent_ids, agent, native_id, strict=strict)
    if (history_base := payload.get("history_base")) is not None:
        if not isinstance(history_base, dict):
            if strict:
                raise _unreadable_parent(agent, native_id)
            incomplete = True
        else:
            incomplete |= _collect_id(
                history_base.get("thread_id"),
                parent_ids,
                agent,
                native_id,
                strict=strict,
                ignore_self=True,
            )
    return incomplete | _codex_subagent_parent(
        payload.get("source"), parent_ids, agent, native_id, strict=strict
    )


def codex_parents_from_rows(
    rows: Iterable[dict[str, Any]], native_id: str, *, strict: bool = True
) -> SourceParents:
    parent_ids: set[str] = set()
    incomplete = False
    for row in rows:
        if row.get("type") == "session_meta":
            incomplete |= _codex_meta_parents(
                row.get("payload"), parent_ids, "codex", native_id, strict=strict
            )
        else:
            payload = row.get("payload")
            if isinstance(payload, dict) and (tid := payload.get("thread_id")) is not None:
                incomplete |= _collect_id(
                    tid, parent_ids, "codex", native_id, strict=strict, ignore_self=True
                )
    return SourceParents(tuple(sorted(parent_ids)), (), incomplete)


def claude_parents_from_rows(
    rows: Iterable[dict[str, Any]], native_id: str, *, strict: bool = True
) -> SourceParents:
    parent_ids: set[str] = set()
    incomplete = False
    for row in rows:
        forked = row.get("forkedFrom")
        if forked is not None:
            if not isinstance(forked, dict):
                if strict:
                    raise _unreadable_parent("claude-code", native_id)
                incomplete = True
            else:
                incomplete |= _collect_id(
                    forked.get("sessionId"), parent_ids, "claude-code", native_id, strict=strict
                )
        row_id = row.get("sessionId")
        if row_id is not None:
            incomplete |= _collect_id(
                row_id, parent_ids, "claude-code", native_id, strict=strict, ignore_self=True
            )
    return SourceParents(tuple(sorted(parent_ids)), (), incomplete)


def pi_parents_from_rows(
    rows: Iterable[dict[str, Any]], native_id: str, *, strict: bool = True
) -> SourceParents:
    parent_ids: set[str] = set()
    parent_paths: set[str] = set()
    incomplete = False
    for row in rows:
        if row.get("type") != "session":
            continue
        if (session_id := row.get("id")) is not None:
            incomplete |= _collect_id(
                session_id, parent_ids, "pi", native_id, strict=strict, ignore_self=True
            )
        if (parent := row.get("parentSession")) is not None:
            parsed = _valid_path(parent)
            if parsed is None:
                if strict:
                    raise _unreadable_parent("pi", native_id)
                incomplete = True
            else:
                parent_paths.add(parsed)
    return SourceParents(tuple(sorted(parent_ids)), tuple(sorted(parent_paths)), incomplete)


def _opencode_parents(data: bytes, agent: str, native_id: str, *, strict: bool) -> SourceParents:
    try:
        graph = json.loads(data, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError):
        if strict:
            raise _unreadable_parent(agent, native_id) from None
        return SourceParents(incomplete=True)
    if not isinstance(graph, dict) or not isinstance(graph.get("session"), dict):
        if strict:
            raise _unreadable_parent(agent, native_id)
        return SourceParents(incomplete=True)
    parent = graph["session"].get("parent_id")
    if parent is None:
        return SourceParents()
    parent_ids: set[str] = set()
    incomplete = _collect_id(parent, parent_ids, agent, native_id, strict=strict)
    return SourceParents(tuple(sorted(parent_ids)), (), incomplete)


def _droid_parents(
    rows: Iterable[dict[str, Any]], native_id: str, *, strict: bool
) -> SourceParents:
    parent_ids: set[str] = set()
    incomplete = False
    for row in rows:
        if (
            row.get("type") == "session_start"
            and (calling := row.get("callingSessionId")) is not None
        ):
            incomplete |= _collect_id(calling, parent_ids, "droid", native_id, strict=strict)
    return SourceParents(tuple(sorted(parent_ids)), (), incomplete)


def read_source_parents(
    agent: str, native_id: str, data: bytes, *, strict: bool = True
) -> SourceParents:
    canonical = canonical_agent(agent)
    try:
        if canonical == "claude-code":
            return claude_parents_from_rows(
                _iter_jsonl(data, canonical, native_id), native_id, strict=strict
            )
        if canonical == "pi":
            return pi_parents_from_rows(
                _iter_jsonl(data, canonical, native_id), native_id, strict=strict
            )
        if canonical == "codex":
            return codex_parents_from_rows(
                _iter_jsonl(data, canonical, native_id, allow_zstd=True), native_id, strict=strict
            )
        if canonical == "opencode":
            return _opencode_parents(data, canonical, native_id, strict=strict)
        if canonical == "droid":
            return _droid_parents(_iter_jsonl(data, canonical, native_id), native_id, strict=strict)
        if strict:
            raise _unreadable_parent(canonical, native_id)
        return SourceParents(incomplete=True)
    except exclusions.SessionExcluded:
        if strict:
            raise
        return SourceParents(incomplete=True)


def check_source_parents(
    agent: str, native_id: str, data: bytes, *, registry: Path | None = None
) -> SourceParents:
    if not exclusions.current(registry):
        return SourceParents()
    canonical = canonical_agent(agent)
    parents = read_source_parents(canonical, native_id, data, strict=True)
    if parents.ids or parents.paths:
        exclusions.check_parent(
            canonical,
            native_id,
            parent_ids=parents.ids,
            parent_paths=parents.paths,
            registry=registry,
        )
    return parents
