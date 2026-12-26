from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from functools import cache
from pathlib import Path
from typing import Any, Literal

from ..stateio import atomic_write_bytes, registry_lock
from .model import PreservationError

Tier = Literal["model-request-capture", "cli-acceptance", "user-override"]
USER_OVERRIDE: Tier = "user-override"
HARNESS_VERSION: dict[str, int] = {
    "claude-code": 6,
    "codex": 7,
    "pi": 3,
    "opencode": 3,
    "droid": 3,
}
TIERS: dict[str, Tier] = {
    "claude-code": "model-request-capture",
    "codex": "model-request-capture",
    "pi": "model-request-capture",
    "opencode": "cli-acceptance",
    "droid": "model-request-capture",
}
STATE_VERSION = 1


@dataclass(frozen=True)
class VerificationRecord:
    agent: str
    version: str
    harness_version: int
    tier: Tier
    verified_at: str
    schema_identity: str | None = None
    inputs: str | None = None
    installation: str | None = None
    warning: str | None = None
    multi_agent_version: str | None = None


_AGENT_FILES: dict[str, frozenset[str]] = {
    "claude-code": frozenset(
        {
            "checkpoint.py",
            "claude.py",
            "claude_attachments.py",
            "claude_chain.py",
            "claude_checkpoint.py",
            "pi.py",
            "private.py",
            "verify/claude.py",
            "verify/claude_fork.py",
        }
    ),
    "codex": frozenset(
        {
            "checkpoint.py",
            "codex.py",
            "codex_checkpoint.py",
            "codex_history.py",
            "codex_items.py",
            "codex_paginated.py",
            "codex_state.py",
            "private.py",
            "verify/codex.py",
            "verify/codex_client.py",
            "verify/codex_fork.py",
        }
    ),
    "pi": frozenset(
        {
            "checkpoint.py",
            "pi.py",
            "pi_checkpoint.py",
            "pi_history.py",
            "private.py",
            "verify/pi.py",
            "verify/pi_fork.py",
        }
    ),
    "droid": frozenset({"droid.py", "pi.py", "verify/droid.py"}),
    "opencode": frozenset({"opencode.py", "opencode_state.py", "verify/opencode.py"}),
}
_OWNED_FILES: frozenset[str] = frozenset().union(*_AGENT_FILES.values())


def _input_names(all_names: Iterable[str], agent: str | None) -> tuple[str, ...]:
    names = set(all_names)
    if agent is not None and agent in _AGENT_FILES:
        names = (names - _OWNED_FILES) | _AGENT_FILES[agent]
    return tuple(sorted(names))


@cache
def _package_files() -> dict[str, bytes]:
    root = Path(__file__).parent
    return {
        path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*.py"))
    }


@cache
def _inputs_digest(agent: str | None) -> str:
    files = _package_files()
    digest = hashlib.sha256()
    for name in _input_names(files, agent):
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(files[name])
        digest.update(b"\0")
    return digest.hexdigest()


def harness_inputs(agent: str | None = None) -> str:
    return _inputs_digest(agent if agent in _AGENT_FILES else None)


def _decode(item: Any) -> VerificationRecord:
    names = {field.name for field in fields(VerificationRecord)}
    required = names - {
        "schema_identity",
        "inputs",
        "installation",
        "warning",
        "multi_agent_version",
    }
    if (
        not isinstance(item, dict)
        or not required <= set(item)
        or not all(isinstance(item[key], str) for key in ("agent", "version", "verified_at"))
        or type(item["harness_version"]) is not int
        or item["tier"] not in TIERS.values()
        or not isinstance(item.get("schema_identity"), str | None)
        or not isinstance(item.get("inputs"), str | None)
        or not isinstance(item.get("installation"), str | None)
        or not isinstance(item.get("warning"), str | None)
        or not isinstance(item.get("multi_agent_version"), str | None)
    ):
        raise PreservationError("Invalid self-verification record")
    return VerificationRecord(**{key: item[key] for key in names if key in item})


def _stored(path: Path) -> tuple[VerificationRecord, ...]:
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return ()
    except (OSError, ValueError) as exc:
        raise PreservationError(f"Unreadable self-verification state {path}: {exc}") from exc
    if (
        not isinstance(data, dict)
        or data.get("version") != STATE_VERSION
        or not isinstance(data.get("records"), list)
    ):
        raise PreservationError(f"Unsupported self-verification state {path}")
    try:
        return tuple(_decode(item) for item in data["records"])
    except PreservationError as exc:
        raise PreservationError(f"{exc} in {path}") from exc


def load_verified(path: Path) -> tuple[VerificationRecord, ...]:
    return tuple(
        record
        for record in _stored(path)
        if HARNESS_VERSION.get(record.agent) == record.harness_version
        and record.inputs == harness_inputs(record.agent)
    )


def record_verified(path: Path, record: VerificationRecord) -> None:
    if record.tier == USER_OVERRIDE:
        raise PreservationError("a user override is never recorded as a verification")
    with registry_lock(path):
        kept = [
            item
            for item in _stored(path)
            if (item.agent, item.version) != (record.agent, record.version)
        ]
        records = sorted((*kept, record), key=lambda item: (item.agent, item.version))
        payload = {"version": STATE_VERSION, "records": [asdict(item) for item in records]}
        atomic_write_bytes(path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode())


def local_versions(records: tuple[VerificationRecord, ...], agent: str) -> tuple[str, ...]:
    return tuple(
        record.version
        for record in records
        if record.agent == agent and record.tier != USER_OVERRIDE
    )


def overridden_versions(records: tuple[VerificationRecord, ...], agent: str) -> tuple[str, ...]:
    return tuple(
        record.version
        for record in records
        if record.agent == agent and record.tier == USER_OVERRIDE
    )


def local_schemas(records: tuple[VerificationRecord, ...], agent: str) -> dict[str, str]:
    return {
        record.version: record.schema_identity
        for record in records
        if record.agent == agent and record.schema_identity
    }


def local_multi_agent_versions(
    records: tuple[VerificationRecord, ...], agent: str
) -> dict[str, str]:
    return {
        record.version: record.multi_agent_version
        for record in records
        if record.agent == agent and record.multi_agent_version
    }
