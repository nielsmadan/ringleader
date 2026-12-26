"""Attach slimetrail's transcript hits to the sessions ringleader tracks."""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import exclusions, overview, registry, search
from .agents import canonical_agent
from .slimetrail import Hit, Snippet

NO_STORES = "no agent session stores found to search"
# slimetrail prefixes each snippet with what it came from: [title] or [role/kind]
_LABEL = re.compile(r"^(\[[^\]]*\] )(.*)$")


@dataclass(frozen=True)
class ContentMatch:
    hit: Hit
    thread: dict[str, Any] | None
    archived: bool
    filtered: bool
    has_own_hit: bool
    matches: int
    subagent_hits: int
    snippets: tuple[Snippet, ...]
    first_match_ts: str | None

    @property
    def registered(self) -> bool:
        return self.thread is not None


type _Key = tuple[str, str]
type _Known = dict[_Key, tuple[dict[str, Any], bool]]


def _norm_key(agent: str, sid: str) -> _Key:
    return canonical_agent(agent), unicodedata.normalize("NFC", sid).casefold()


def _known(reg: dict[str, Any], excluded: exclusions.Exclusions) -> tuple[_Known, frozenset[_Key]]:
    archived_rows = reg.get("archived") or []
    live_rows = reg.get("threads") or []
    deleted_rows = reg.get("deleted") or []
    blocked = frozenset(
        _norm_key(*registry.identity(rec))
        for rec in (*archived_rows, *live_rows, *deleted_rows)
        if excluded.covers_record(rec)
    )
    archived = {
        registry.identity(rec): (search.archived_thread(rec), True)
        for rec in archived_rows
        if _norm_key(*registry.identity(rec)) not in blocked
    }
    # a session in both buckets is an unarchive in progress; the live thread is current
    live = {
        registry.identity(t): (t, False)
        for t in live_rows
        if _norm_key(*registry.identity(t)) not in blocked
    }
    return {**archived, **live}, blocked


def _cleaned(hit: Hit, *, child: bool) -> tuple[Snippet, ...]:
    return tuple(
        Snippet(
            "[subagent " + text[1:] if child and text.startswith("[") else text,
            # an entry index points into the subagent's transcript, not the session it folds into
            None if child else snippet.location,
        )
        for snippet in hit.snippets
        if (text := search.clean(snippet.text))
    )


def _match(hit: Hit, found: tuple[dict[str, Any], bool] | None, *, child: bool) -> ContentMatch:
    thread, archived = found if found is not None else (None, hit.archived)
    return ContentMatch(
        hit=hit,
        thread=thread,
        archived=archived,
        filtered=bool(thread and thread.get("filteredBy")),
        has_own_hit=not child,
        matches=hit.matches,
        subagent_hits=1 if child else 0,
        snippets=_cleaned(hit, child=child),
        first_match_ts=hit.first_match_ts,
    )


def _earliest(*stamps: str | None) -> str | None:
    present = [s for s in stamps if s]
    return min(present, key=overview.parse_instant) if present else None


def _merged(a: ContentMatch, b: ContentMatch, *, max_snippets: int) -> ContentMatch:
    # the session's own hit describes the row, whichever order slimetrail returned them in
    base, other = (b, a) if b.has_own_hit and not a.has_own_hit else (a, b)
    return ContentMatch(
        hit=base.hit,
        thread=base.thread,
        archived=base.archived,
        filtered=base.filtered,
        has_own_hit=base.has_own_hit,
        matches=a.matches + b.matches,
        subagent_hits=a.subagent_hits + b.subagent_hits,
        snippets=(base.snippets + other.snippets)[:max_snippets],
        first_match_ts=_earliest(a.first_match_ts, b.first_match_ts),
    )


def _is_excluded_chain(
    key: _Key,
    all_parents: dict[_Key, _Key | None],
    excluded: exclusions.Exclusions,
    blocked: frozenset[_Key],
) -> bool:
    seen: set[_Key] = set()
    current: _Key | None = key
    while current is not None and current not in seen:
        seen.add(current)
        if current in blocked or excluded.covers_session(*current):
            return True
        current = all_parents.get(current)
    return False


def join(
    reg: dict[str, Any],
    hits: Sequence[Hit],
    *,
    max_snippets: int,
    excluded: exclusions.Exclusions | None = None,
) -> list[ContentMatch]:
    """One row per session, in slimetrail's order. A subagent's hit folds into the session
    that spawned it when ringleader tracks that session or it matched too; any other hit
    ringleader does not track keeps a row of its own."""
    active = exclusions.current() if excluded is None else excluded
    known, blocked = _known(reg, active)
    all_parents: dict[_Key, _Key | None] = {
        _norm_key(hit.agent, hit.id): _norm_key(*hit.parent) if hit.parent is not None else None
        for hit in hits
    }
    visible = [
        hit
        for hit in hits
        if not _is_excluded_chain(_norm_key(hit.agent, hit.id), all_parents, active, blocked)
    ]
    parents = {(hit.agent, hit.id): hit.parent for hit in visible}
    rows: dict[_Key, ContentMatch] = {}
    for hit in visible:
        own_key = (hit.agent, hit.id)
        key = _session_for(own_key, known, parents)
        row = _match(hit, known.get(key), child=key != own_key)
        rows[key] = _merged(rows[key], row, max_snippets=max_snippets) if key in rows else row
    return list(rows.values())


def _session_for(key: _Key, known: _Known, parents: dict[_Key, _Key | None]) -> _Key:
    """The row a hit belongs to: up through subagents that matched, to the first session
    ringleader tracks or the topmost one that matched."""
    seen = {key}
    while key not in known:
        parent = parents.get(key)
        if parent is None or parent in seen or (parent not in known and parent not in parents):
            return key
        seen.add(parent)
        key = parent
    return key


def untracked_since_scan(matches: Sequence[ContentMatch], last_scan: str | None) -> bool:
    """Whether a hit ringleader does not track was active after the registry's last scan,
    so a scan could still bring it in."""
    untracked = [m.hit.last_ts for m in matches if not m.registered and m.hit.last_ts]
    if not untracked:
        return False
    if not last_scan:
        return True
    scanned = overview.parse_instant(last_scan)
    return any(overview.parse_instant(ts) > scanned for ts in untracked)


def _has_store(root: Path) -> bool:
    try:
        os.stat(root)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True  # unreadable: slimetrail reports it, so the result says it is partial
    return True


def available_agents() -> list[str]:
    """The agents with a session store on this machine, readable or not."""
    from . import scanner  # noqa: PLC0415 -- keeps name search off the source stack

    return [s.name for s in (t() for t in scanner.SOURCE_TYPES) if _has_store(s.root)]


def split_label(text: str) -> tuple[str, str]:
    """A snippet's `[role/kind]` label with the space after it, or "" when it has none,
    and the text after it."""
    labelled = _LABEL.match(text)
    return (labelled.group(1), labelled.group(2)) if labelled else ("", text)


def query_pattern(query: str) -> re.Pattern[str] | None:
    # snippets arrive with their whitespace collapsed, so the query is matched the same way
    words = query.split()
    return re.compile(r"\s+".join(map(re.escape, words)), re.IGNORECASE) if words else None


def subagent_line(match: ContentMatch) -> str | None:
    if not match.subagent_hits:
        return None
    noun = "subagent" if match.subagent_hits == 1 else "subagents"
    also = "also matched" if match.has_own_hit else "matched"
    return f"{also} in {match.subagent_hits} {noun}"
