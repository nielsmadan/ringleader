from __future__ import annotations

import json
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from .. import exclusions
from ..sources.claude_code import default_projects_dir
from .base import (
    TokenCounts,
    UsageRecord,
    as_dict,
    as_int,
    files_since,
    latest_day_of,
    project_dir,
)
from .checkpoint import Checkpoint, decode_record


def decode_project(raw: str) -> str:
    return "/" + raw.strip("-").replace("-", "/")


def _subagents_dir(path: Path, root: Path) -> Path | None:
    try:
        ancestors = path.relative_to(root).parents
    except ValueError:
        return None
    return next((a for a in ancestors if a.name == "subagents"), None)


def session_of(path: Path, root: Path) -> str:
    sub = _subagents_dir(path, root)
    return sub.parent.name if sub else path.stem


def _credit_scope(files: list[Path], session_prefix: str, root: Path) -> list[Path]:
    hits = [i for i, f in enumerate(files) if session_of(f, root).startswith(session_prefix)]
    if not hits:
        return []
    dirs = {project_dir(files[i], root) for i in hits}
    return [f for f in files[: hits[-1] + 1] if project_dir(f, root) in dirs]


def is_claude_model(model: str | None) -> bool:
    return "claude" in (model or "")


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def norm_id(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def _valid_origin_id(value: object) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip() or "\0" in value:
        return None
    return value


def is_copied_row(record: Mapping[str, Any], fallback_session_id: str) -> bool:
    row_sid = _valid_origin_id(record.get("sessionId")) or fallback_session_id
    row_sid_norm = norm_id(row_sid)
    req_sid = _valid_origin_id(record.get("requestSessionId"))
    if req_sid is not None and norm_id(req_sid) != row_sid_norm:
        return True
    forked = record.get("forkedFrom")
    if isinstance(forked, Mapping):
        forked_sid = _valid_origin_id(forked.get("sessionId"))
        if forked_sid is not None and norm_id(forked_sid) != row_sid_norm:
            return True
    return False


def prefer_original(
    existing_copied: bool,
    existing_path: str,
    candidate_copied: bool,
    candidate_path: str,
) -> bool:
    return (candidate_copied, candidate_path) < (existing_copied, existing_path)


def request_ids(record: Mapping[str, Any]) -> tuple[str | None, str | None]:
    return _text(as_dict(record.get("message")).get("id")), _text(record.get("requestId"))


def claude_tokens(usage: Mapping[str, Any]) -> TokenCounts:
    fresh = as_int(usage.get("input_tokens"))
    cache_read = as_int(usage.get("cache_read_input_tokens"))
    cache_write = as_int(usage.get("cache_creation_input_tokens"))
    split = as_dict(usage.get("cache_creation"))
    return TokenCounts(
        input=fresh,
        output=as_int(usage.get("output_tokens")),
        cache_read=cache_read,
        cache_write=cache_write,
        context=fresh + cache_read + cache_write,
        cache_write_5m=as_int(split.get("ephemeral_5m_input_tokens")),
        cache_write_1h=min(as_int(split.get("ephemeral_1h_input_tokens")), cache_write),
    )


@dataclass(frozen=True)
class _Credit:
    record: UsageRecord
    request_ids: tuple[str | None, str | None]


def _decode_credit(row: dict[str, Any]) -> _Credit:
    first, second = row["request_ids"]
    if not isinstance(first, str | None) or not isinstance(second, str | None):
        raise TypeError("invalid request identity")
    return _Credit(decode_record(row["record"]), (first, second))


@dataclass
class ClaudeUsageReader:
    name: str = "claude"
    projects_dir: Path = field(default_factory=default_projects_dir)

    def __post_init__(self) -> None:
        self.projects_dir = Path(self.projects_dir)

    def available(self) -> bool:
        return self.projects_dir.exists()

    def _stored(self) -> Iterator[Path]:
        patterns = (
            "*/*.jsonl",
            "*/*/subagents/agent-*.jsonl",
            "*/*/subagents/workflows/*/agent-*.jsonl",
        )
        return (p for pattern in patterns for p in self.projects_dir.glob(pattern))

    def _files(self) -> list[Path]:
        return list(exclusions.current().visible(self._stored()))

    def excluded_sessions(self) -> set[str]:
        hidden = exclusions.current().hidden(self._stored())
        return {session_of(f, self.projects_dir) for f in hidden}

    def records(
        self, since: date | None = None, session_prefix: str | None = None
    ) -> Iterator[UsageRecord]:
        if not self.available():
            return
        all_files = self._files()
        files = sorted(files_since(all_files, since), key=str)
        scope = _credit_scope(files, session_prefix, self.projects_dir) if session_prefix else files
        if not scope:
            return
        chosen: dict[tuple[str | None, str | None], tuple[bool, str, _Credit]] = {}
        prefix = session_prefix or ""
        with Checkpoint(self.name, self.projects_dir, all_files) as checkpoint:
            for f in scope:
                path_str = str(f)
                for credit in self._cached_credits(f, checkpoint):
                    existing = chosen.get(credit.request_ids)
                    if existing is None or prefer_original(
                        existing[0], existing[1], credit.record.copied, path_str
                    ):
                        chosen[credit.request_ids] = (credit.record.copied, path_str, credit)
            if session_prefix and any(
                copied and credit.record.session_id.startswith(prefix)
                for copied, _path, credit in chosen.values()
            ):
                scanned = set(scope)
                for f in files:
                    if f in scanned:
                        continue
                    path_str = str(f)
                    for credit in self._cached_credits(f, checkpoint):
                        existing = chosen.get(credit.request_ids)
                        if existing is not None and prefer_original(
                            existing[0], existing[1], credit.record.copied, path_str
                        ):
                            chosen[credit.request_ids] = (credit.record.copied, path_str, credit)
        yield from (
            credit.record
            for _copied, _path, credit in chosen.values()
            if credit.record.session_id.startswith(prefix)
        )

    def latest_day(self) -> str | None:
        if not self.available():
            return None
        files = self._files()
        with Checkpoint(self.name, self.projects_dir, files) as checkpoint:
            return latest_day_of(
                files, lambda f: (c.record for c in self._cached_credits(f, checkpoint))
            )

    def _cached_credits(self, f: Path, checkpoint: Checkpoint) -> Iterator[_Credit]:
        try:
            yield from checkpoint.load(
                f,
                lambda: self._file_rows(f),
                encode=asdict,
                decode=lambda rows: (_decode_credit(row) for row in rows),
            )
        except OSError:
            return

    def _file_rows(self, f: Path) -> Iterator[_Credit]:
        answers: dict[tuple[str | None, str | None], _Credit] = {}
        with f.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"assistant"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rec = self._record(o, f)
                if rec is not None:
                    key = request_ids(o)
                    rec.record_id = f"{key[0]}|{key[1]}"
                    answers[key] = _Credit(rec, key)
        yield from answers.values()

    def _record(self, o: dict[str, Any], f: Path) -> UsageRecord | None:
        if o.get("type") != "assistant":
            return None
        msg = as_dict(o.get("message"))
        usage = as_dict(msg.get("usage"))
        model = msg.get("model") or ""
        if not is_claude_model(model):
            return None
        fields = (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
        counts = {
            key: value
            for key, value in usage.items()
            if key in fields and type(value) is int and value >= 0
        }
        if not counts:
            return None
        ts = o.get("timestamp")
        if not ts:
            return None
        tokens = claude_tokens({**counts, "cache_creation": usage.get("cache_creation")})
        sid = session_of(f, self.projects_dir)
        return UsageRecord(
            source="claude",
            session_id=sid,
            project=o.get("cwd") or decode_project(project_dir(f, self.projects_dir)),
            timestamp=ts,
            provider="anthropic",
            model=model,
            input=tokens.input,
            output=tokens.output,
            cache_read=tokens.cache_read,
            cache_write=tokens.cache_write,
            cache_write_1h=tokens.cache_write_1h,
            nested=_subagents_dir(f, self.projects_dir) is not None,
            reasoning=0,
            total=tokens.total,
            copied=is_copied_row(o, sid),
        )
