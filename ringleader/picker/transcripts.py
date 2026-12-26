"""Transcript search in the resume picker, through the bundled slimetrail."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from rich.text import Text

from .. import contentsearch, errorlog, exclusions, resume, search, slimetrail
from ..contentsearch import ContentMatch, query_pattern, split_label, subagent_line
from ..presence import Runner, RunResult
from ..resume import Scope
from ..slimetrail import SearchOutcome, SearchRequest

MAX_SNIPPETS = 3
HIGHLIGHT = "bold reverse"
CLI_HINT = "rl session search --content"
PROMPT = "type what was said, then press enter"
FAILED = "transcript search failed"

type Searcher = Callable[[SearchRequest, Runner], SearchOutcome]
type EnterAction = Literal["search", "wait", "resume"]


class Killable(Protocol):
    @property
    def killed(self) -> bool: ...

    def __call__(self, argv: list[str]) -> RunResult: ...

    def kill(self) -> None: ...


class IndexStarter(Protocol):
    def __call__(self, agents: Sequence[str], *, settle: float = ...) -> None: ...


def _search(request: SearchRequest, runner: Runner) -> SearchOutcome:
    return slimetrail.search(request, runner=runner)


@dataclass(frozen=True)
class TranscriptSearch:
    search: Searcher = _search
    agents: Callable[[], Sequence[str]] = contentsearch.available_agents
    start_index: IndexStarter = slimetrail.start_index
    index_absent: Callable[[], bool] = slimetrail.index_absent
    runner: Callable[[float], Killable] = slimetrail.KillableRunner
    clock: Callable[[], float] = time.monotonic

    def new_runner(self) -> Killable:
        return self.runner(slimetrail.TIMEOUT_SECONDS)


def default_transcript_search() -> TranscriptSearch:
    """Resolve the slimetrail binary once per picker session so search and index
    builds use the same absolute path."""
    resolved: Path | None = None
    lock = threading.Lock()

    def binary() -> Path:
        nonlocal resolved
        with lock:
            if resolved is None:
                resolved = slimetrail.resolve_binary().path
            return resolved

    def search_with_binary(request: SearchRequest, runner: Runner) -> SearchOutcome:
        return slimetrail.search(request, binary=binary(), runner=runner)

    def start_index_with_binary(agents: Sequence[str], *, settle: float = 0.5) -> None:
        slimetrail.start_index(agents, binary=binary(), settle=settle)

    return TranscriptSearch(search=search_with_binary, start_index=start_index_with_binary)


@dataclass(frozen=True)
class KeyHints:
    """The picker's key names, as the transcript messages quote them."""

    names: str
    everywhere: str
    widen: tuple[str, ...]


@dataclass(frozen=True)
class Searched:
    """The last search the picker ran: running while `result` is None, then the outcome
    or why it failed."""

    query: str
    result: SearchOutcome | str | None = None

    @property
    def outcome(self) -> SearchOutcome | None:
        return self.result if isinstance(self.result, SearchOutcome) else None

    @property
    def error(self) -> str | None:
        return self.result if isinstance(self.result, str) else None


@dataclass(frozen=True)
class Progress:
    elapsed: int
    no_index: bool


@dataclass(frozen=True)
class Found:
    """The matched sessions the picker can resume, in slimetrail's order, and how many
    it cannot: `unlisted` archived or untracked ones, `elsewhere` tracked ones filed
    outside the scope."""

    rows: tuple[tuple[dict[str, Any], ContentMatch], ...] = ()
    unlisted: int = 0
    elsewhere: int = 0

    def threads(self) -> list[dict[str, Any]]:
        return [thread for thread, _ in self.rows]


def request(query: str, scope: Scope, cwd: str, agents: Sequence[str]) -> SearchRequest:
    return SearchRequest(
        query=query,
        agents=tuple(agents),
        archived="exclude",
        within=None
        if scope is Scope.ALL
        else slimetrail.Within(cwd, "subtree" if scope is Scope.RECURSIVE else "current"),
        max_snippets=MAX_SNIPPETS,
    )


def begin(seam: TranscriptSearch, query: str) -> tuple[str, ...] | Searched:
    """The agents a search reads, or the failed search when there is none to read."""
    agents = slimetrail.searchable(seam.agents())
    return agents or Searched(query, contentsearch.NO_STORES)


def run(seam: TranscriptSearch, request: SearchRequest, runner: Killable) -> SearchOutcome | str:
    """One search, or the message to show when it fails. A timeout starts the index
    build, unless the picker already abandoned the search."""
    try:
        return seam.search(request, runner)
    except slimetrail.SlimetrailTimeout as e:
        message = (
            str(e)
            if runner.killed
            else slimetrail.after_timeout(e, request.agents, seam.start_index)
        )
    except (
        slimetrail.SlimetrailUnavailable,
        slimetrail.SlimetrailError,
        exclusions.ExclusionError,
    ) as e:
        message = str(e)
    except Exception as e:  # noqa: BLE001 -- report in the UI, do not leave it searching
        errorlog.record("picker: transcript search", e)
        message = f"{FAILED}: {e}"
    return search.clean(message) or FAILED


def build_index(seam: TranscriptSearch, agents: Sequence[str]) -> None:
    """Start the index an abandoned first search would have left behind, without
    waiting on it; a failure shows in the next search, which runs without one."""
    try:
        seam.start_index(agents, settle=0)
    except (slimetrail.SlimetrailUnavailable, exclusions.ExclusionError):
        return


type _Placement = Literal["row", "unlisted", "elsewhere", "skip"]


def _placement(match: ContentMatch, scope: Scope, cwd: str) -> _Placement:
    thread = match.thread
    if thread is None or match.archived:
        return "unlisted"
    # the name list leaves out a session with no id to resume by, so this does too
    if not resume.eligible(thread):
        return "skip"
    return "row" if resume.in_scope(thread, scope, cwd) else "elsewhere"


def join(
    reg: dict[str, Any],
    outcome: SearchOutcome,
    *,
    scope: Scope,
    cwd: str,
    excluded: exclusions.Exclusions | None = None,
) -> Found:
    joined = contentsearch.join(reg, outcome.hits, max_snippets=MAX_SNIPPETS, excluded=excluded)
    placed = [(m, _placement(m, scope, cwd)) for m in joined]
    return Found(
        rows=tuple((m.thread, m) for m, where in placed if where == "row" and m.thread),
        unlisted=sum(1 for _, where in placed if where == "unlisted"),
        elsewhere=sum(1 for _, where in placed if where == "elsewhere"),
    )


def enter_action(typed: str, last: Searched | None, *, running: bool) -> EnterAction:
    if typed and (last is None or typed != last.query):
        return "search"
    if running:
        return "wait"
    if last is not None and last.outcome is None:
        return "search"
    return "resume"


def _plural(count: int, noun: str, suffix: str = "s") -> str:
    return f"{count} {noun}{'' if count == 1 else suffix}"


def row_detail(match: ContentMatch) -> str:
    detail = _plural(match.matches, "match", "es")
    if match.subagent_hits:
        detail += f" · {_plural(match.subagent_hits, 'subagent')}"
    return detail


def _quoted(text: str) -> str:
    return f'"{search.clean(text) or ""}"'


def summary(found: Found, outcome: SearchOutcome, query: str, keys: KeyHints) -> str:
    parts = [f"{_plural(len(found.rows), 'session')} match {_quoted(query)}"]
    if found.elsewhere:
        parts.append(f"+{found.elsewhere} filed elsewhere ({keys.everywhere})")
    if found.unlisted:
        parts.append(f"+{found.unlisted} archived or untracked ({CLI_HINT})")
    if outcome.limited:
        parts.append("newest matches only")
    if outcome.incomplete:
        parts.append("partial: some sessions could not be read")
    if outcome.compact:
        parts.append("compact index: reasoning and older tool output not searched")
    if outcome.excluded:
        parts.append("excluded sessions left out")
    return " · ".join(parts)


def status(
    last: Searched | None,
    typed: str,
    found: Found,
    progress: Progress | None,
    keys: KeyHints,
) -> str:
    if last is not None and progress is not None:
        first = (
            " — slimetrail has no index yet, so this reads every transcript and can take minutes"
            if progress.no_index
            else ""
        )
        return f"Searching transcripts for {_quoted(last.query)}… {progress.elapsed}s{first}"
    if last is not None and last.error is not None:
        return f"Search failed — enter tries again · {keys.names}"
    if last is None or last.outcome is None:
        return f"Transcript search — {PROMPT} · {keys.names}"
    line = summary(found, last.outcome, last.query, keys)
    if typed and typed != last.query:
        return f"enter searches {_quoted(typed)} · showing {line}"
    return line


def empty_hint(last: Searched | None, *, running: bool, keys: KeyHints) -> str:
    if running:
        return "searching…"
    if last is None:
        return f"{PROMPT} to search transcripts · {keys.names}"
    if last.error is not None:
        return last.error
    more = f" — {', '.join(keys.widen)}" if keys.widen else ""
    return f"no session you can resume here mentions {_quoted(last.query)}{more}"


def preview(match: ContentMatch, query: str) -> Text:
    """The session's snippets, one per line, with every occurrence of the query
    highlighted; a snippet's `[role/kind]` label is dimmed."""
    pattern = query_pattern(query)
    text = Text()
    for snippet in match.snippets:
        if text:
            text.append("\n")
        label, body_text = split_label(snippet.text)
        text.append(label, style="dim")
        body = Text(body_text)
        if pattern is not None:
            body.highlight_regex(pattern, style=HIGHLIGHT)
        text.append_text(body)
    if (subagents := subagent_line(match)) is not None:
        text.append(("\n" if text else "") + subagents, style="dim italic")
    return text or Text("no snippet to show", style="dim")
