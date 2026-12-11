from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from . import namefilter, overview
from .agents import display_agent
from .search import Match, clean

if TYPE_CHECKING:
    from .contentsearch import ContentMatch
    from .slimetrail import SearchOutcome, SearchRequest

_BOLD = "\033[1m"
_RESET = "\033[0m"
_SNIPPET_W = 60
_CONTENT_W = 100
# slimetrail prefixes each snippet with what it came from: [title] or [role/kind]
_LABEL = re.compile(r"^(\[[^\]]*\]) (.*)$")

_FIELD_LABELS = {
    "aiTitle": "ai title",
    "whatItIs": "what it is",
    "summary": "summary",
    "lastPrompt": "last prompt",
}


def _hl(value: str, span: tuple[int, int], color: bool) -> str:
    if not color:
        return value
    start, end = span
    return value[:start] + _BOLD + value[start:end] + _RESET + value[end:]


def _snippet(
    value: str, span: tuple[int, int], *, width: int = _SNIPPET_W
) -> tuple[str, tuple[int, int]]:
    start, end = span
    if len(value) <= width:
        return value, span
    pad = max(0, (width - (end - start)) // 2)
    left = min(max(0, start - pad), len(value) - width)
    right = left + width
    prefix = "…" if left > 0 else ""
    text = prefix + value[left:right] + ("…" if right < len(value) else "")
    shift = len(prefix) - left
    # an ellipsis is not part of the match, so the span must stop at the body
    body_end = len(prefix) + (right - left)
    return text, (min(start + shift, body_end), min(end + shift, body_end))


def _head(  # noqa: PLR0913
    name: str,
    badge: str | None,
    ts: str | None,
    state: str,
    project: str | None,
    *,
    flags: list[str],
    now_iso: str,
) -> str:
    age = f"{round(overview.age_days(ts, now_iso))}d" if ts else None
    parts = [name, badge, age, state, overview.tilde(project) or "(unknown)", *flags]
    return " · ".join(p for p in parts if p)


def _thread_state(thread: dict[str, Any], archived: bool, now_iso: str) -> str:
    return "[archived]" if archived else overview.effective_status(thread, now_iso)


def _row(m: Match, now_iso: str, color: bool) -> list[str]:
    thread = m.thread
    name = m.value if m.matched_on == "name" else namefilter.display_name(thread)
    shown = _hl(m.value, m.span, color) if m.matched_on == "name" else name or "(unnamed)"
    head = _head(
        shown,
        overview.source_badge(thread) if thread.get("source") else None,
        thread.get("mtime"),
        _thread_state(thread, m.archived, now_iso),
        thread.get("project"),
        flags=["[filtered]"] if m.filtered else [],
        now_iso=now_iso,
    )
    lines = [head]

    session_id = thread.get("sessionId") or ""
    if m.matched_on == "id":
        lines.append("    " + _hl(m.value, m.span, color))
    else:
        lines.append("    " + session_id)
    if m.matched_on not in ("name", "id"):
        text, span = _snippet(m.value, m.span)
        label = _FIELD_LABELS.get(m.matched_on, m.matched_on)
        lines.append(f"    ↳ {label}: {_hl(text, span, color)}")
    return lines


def render_search(
    matches: list[Match],
    now_iso: str,
    query: str,
    *,
    color: bool = False,
    limit: int | None = None,
) -> str:
    if not matches:
        return f'no sessions matching "{query}"'
    noun = "match" if len(matches) == 1 else "matches"
    lines = [f'=== search "{query}" — {len(matches)} {noun} ===']
    shown = matches if limit is None else matches[:limit]
    for m in shown:
        lines += _row(m, now_iso, color)
    hidden = len(matches) - len(shown)
    if hidden:
        lines.append(f"({hidden} more — raise --limit to see them)")
    return "\n".join(lines)


_COMPACT_NOTE = (
    "compact coverage: reasoning, and tool output before its last 2 KB, were not searched"
)


def _snippet_span(text: str, query: str, regex: bool) -> tuple[int, int] | None:
    if regex:
        return None
    found = re.search(re.escape(query), text, re.IGNORECASE)
    return None if found is None else found.span()


def _content_snippet(text: str, query: str, regex: bool, color: bool) -> str:
    labelled = _LABEL.match(text)
    label, body = (labelled.group(1) + " ", labelled.group(2)) if labelled else ("", text)
    span = _snippet_span(body, query, regex)
    shown, shifted = _snippet(body, span or (0, 0), width=_CONTENT_W)
    return label + (shown if span is None else _hl(shown, shifted, color))


def _content_head(m: ContentMatch, now_iso: str) -> str:
    thread = m.thread
    if thread is None:
        return _head(
            clean(m.hit.title) or "(unnamed)",
            display_agent(m.hit.agent),
            m.hit.last_ts,
            "[archived]" if m.archived else "",
            clean(m.hit.cwd),
            flags=["[not in registry]"],
            now_iso=now_iso,
        )
    return _head(
        clean(namefilter.display_name(thread)) or "(unnamed)",
        overview.source_badge(thread),
        thread.get("mtime"),
        _thread_state(thread, m.archived, now_iso),
        clean(thread.get("project")),
        flags=["[filtered]"] if m.filtered else [],
        now_iso=now_iso,
    )


def _content_row(m: ContentMatch, now_iso: str, query: str, regex: bool, color: bool) -> list[str]:
    session_id = m.thread.get("sessionId") if m.thread is not None else m.hit.ref
    lines = [_content_head(m, now_iso), f"    {clean(session_id) or ''}"]
    lines += [f"    ↳ {_content_snippet(s.text, query, regex, color)}" for s in m.snippets]
    if m.subagent_hits:
        noun = "subagent" if m.subagent_hits == 1 else "subagents"
        also = "also matched" if m.has_own_hit else "matched"
        lines.append(f"    ↳ {also} in {m.subagent_hits} {noun}")
    return lines


def render_content_search(
    matches: list[ContentMatch],
    outcome: SearchOutcome,
    request: SearchRequest,
    now_iso: str,
    *,
    color: bool = False,
) -> str:
    query, regex = request.query, request.regex
    if not matches:
        lines = [f'no transcript matches "{query}"']
    else:
        noun = "session" if len(matches) == 1 else "sessions"
        lines = [f'=== transcript search "{query}" — {len(matches)} {noun} ===']
        for m in matches:
            lines += _content_row(m, now_iso, query, regex, color)
    if outcome.limited:
        lines.append("(newest matches only — raise --limit to see more)")
    if outcome.incomplete:
        lines.append("search incomplete: some sessions could not be read")
    if outcome.compact:
        lines.append(f"({_COMPACT_NOTE})")
    return "\n".join(lines)
