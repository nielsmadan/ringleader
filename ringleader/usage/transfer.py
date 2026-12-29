from __future__ import annotations

import json
import socket
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .base import UsageRecord
from .homes import DEFAULT_HOME

EXPORT_VERSION = 1


def machine_id() -> str:
    return socket.gethostname() or "unknown"


def _export_record(record: UsageRecord) -> dict[str, Any]:
    raw = asdict(record)
    raw.pop("copied", None)
    return raw


def dump(records: Iterable[UsageRecord], machine: str) -> dict[str, Any]:
    return {
        "version": EXPORT_VERSION,
        "machine": machine,
        "records": [_export_record(r) for r in records],
    }


def write_export(
    records: Iterable[UsageRecord], path: str | Path, machine: str | None = None
) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dump(records, machine or machine_id())), encoding="utf-8")
    return p


def load_exports(dir_: str | Path) -> list[UsageRecord]:
    out: list[UsageRecord] = []
    for f in sorted(Path(dir_).glob("*.json")):
        try:
            body = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(body, dict) or "records" not in body:
            continue
        machine = body.get("machine")
        for raw in body["records"]:
            try:
                rec = UsageRecord(**raw)
            except TypeError:
                continue
            rec.machine = rec.machine or machine
            out.append(rec)
    return out


def dedupe(records: Iterable[UsageRecord]) -> list[UsageRecord]:
    me = machine_id()
    seen: dict[tuple[Any, ...], tuple[bool, int]] = {}
    out: list[UsageRecord] = []
    for r in records:
        home = r.home or DEFAULT_HOME
        # record_id is unique per read; the composite is the fallback for older exports
        key = (
            (r.machine or me, r.source, home, r.record_id)
            if r.record_id
            else (r.machine or me, r.source, home, r.session_id, r.timestamp)
        )
        existing = seen.get(key)
        if existing is None:
            seen[key] = (r.copied, len(out))
            out.append(r)
        elif existing[0] and not r.copied:
            seen[key] = (False, existing[1])
            out[existing[1]] = r
    return out
