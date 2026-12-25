from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import contentsearch, exclusions, jsonout, registry, search, searchview, slimetrail, tty
from ..agents import canonical_agent
from . import default_registry

_CONTENT_ONLY = ("regex", "source", "days", "cwd")


def _limit(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be 1 or greater")
    return parsed


def cmd_search(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="rl session search",
        description="Find sessions by name. The query is a case-insensitive substring, "
        "or an anchored glob when it contains * or ?. Matches are ranked: the session's "
        "name first, then a session-id prefix, then the cached blurbs (ai title, "
        "what-it-is, summary, last prompt). Archived and name-filtered sessions are "
        "included and labelled. Reads the registry as it stands and never scans. "
        "--content searches transcript text instead, and rescans once when a hit is a "
        "session newer than the registry's last scan (--no-scan skips that).",
    )
    ap.add_argument("query")
    ap.add_argument("--registry", default=str(default_registry()))
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--live", action="store_true", help="live sessions only")
    scope.add_argument("--archived", action="store_true", help="archived sessions only")
    ap.add_argument(
        "--limit",
        type=_limit,
        default=50,
        help="rows to show (default 50); with --content, the newest transcript hits to fetch",
    )
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    content = ap.add_argument_group(
        "transcript search",
        "--content searches what was said in each session instead, through the bundled "
        "slimetrail. The first search starts slimetrail building its index in the "
        "background, which can take a while and a lot of disk on a long history.",
    )
    content.add_argument("--content", action="store_true", help="search transcript text, not names")
    content.add_argument("--regex", action="store_true", help="the query is a Rust regex")
    content.add_argument(
        "--source",
        action="append",
        type=canonical_agent,
        choices=slimetrail.AGENTS,
        help="search only this agent's sessions (repeatable; default: every agent with a "
        "session store)",
    )
    content.add_argument("--days", type=_limit, help="only sessions changed in the last N days")
    content.add_argument(
        "--cwd",
        action="store_true",
        help="only sessions started in the current directory or below it",
    )
    content.add_argument(
        "--no-scan",
        action="store_true",
        help="never scan, even when a hit is a session newer than the registry's last scan",
    )
    args = ap.parse_args(argv)
    if not args.content:
        stray = [f"--{name}" for name in _CONTENT_ONLY if getattr(args, name)]
        if stray:
            ap.error(f"{', '.join(stray)} needs --content")

    if args.live:
        scope_choice = search.Scope.LIVE
    elif args.archived:
        scope_choice = search.Scope.ARCHIVED
    else:
        scope_choice = search.Scope.ALL

    now = datetime.now(UTC).isoformat()
    reg = registry.load_registry(args.registry)
    if args.content:
        return _content(args, reg, scope_choice, now)
    matches = search.search(exclusions.shown(reg), args.query, scope=scope_choice)

    if args.json:
        print(json.dumps(jsonout.search_json(matches, now, limit=args.limit), indent=2))
        return 0

    color = tty.want_color(args.color, sys.stdout, os.environ)
    print(searchview.render_search(matches, now, args.query, color=color, limit=args.limit))
    return 0


_ARCHIVED: dict[search.Scope, slimetrail.Archived] = {
    search.Scope.ALL: "include",
    search.Scope.LIVE: "exclude",
    search.Scope.ARCHIVED: "only",
}


_FIRST_RUN = (
    "slimetrail has no search index yet: this search reads transcripts directly, and "
    "afterwards slimetrail builds its index in the background. On a long history that can "
    "take a while and use several GB; `rl doctor` shows its size."
)


def _err(message: str) -> None:
    print(f"rl session search: {message}", file=sys.stderr)


def _rescanned(registry_path: str, reg: dict[str, Any], now: str) -> tuple[dict[str, Any], str]:
    from .. import refresh  # noqa: PLC0415 -- keeps name search off the source stack

    rescan_now = datetime.now(UTC).isoformat()
    try:
        return refresh.auto_refresh(registry_path, rescan_now)[0], rescan_now
    except (OSError, registry.RegistryConflict) as e:
        _err(f"could not rescan for new sessions: {search.clean(str(e))}")
        return reg, now


def _timed_out(e: slimetrail.SlimetrailTimeout, agents: tuple[str, ...], binary: Path) -> int:
    def start(selected: Sequence[str]) -> None:
        slimetrail.start_index(selected, binary=binary)

    _err(search.clean(slimetrail.after_timeout(e, agents, start)) or str(e))
    return 2


def _joined(
    args: argparse.Namespace,
    reg: dict[str, Any],
    outcome: slimetrail.SearchOutcome,
    now: str,
    *,
    max_snippets: int,
) -> tuple[list[contentsearch.ContentMatch], str]:
    """The hits joined to the registry, after one full scan when a hit is a session newer
    than the last one; the scan moves `lastScan`, so the same hit never asks again."""
    matches = contentsearch.join(reg, outcome.hits, max_snippets=max_snippets)
    if args.no_scan or not contentsearch.untracked_since_scan(matches, reg.get("lastScan")):
        return matches, now
    reg, now = _rescanned(args.registry, reg, now)
    return contentsearch.join(reg, outcome.hits, max_snippets=max_snippets), now


def _report_problems(outcome: slimetrail.SearchOutcome) -> None:
    for d in outcome.problems:
        where = f"[{search.clean(d.agent) or '?'}] " if d.agent else ""
        _err(f"{search.clean(d.code) or '?'}: {where}{search.clean(d.message) or ''}")


def _content(args: argparse.Namespace, reg: dict[str, Any], scope: search.Scope, now: str) -> int:
    if not args.query.strip():
        _err("the query is empty")
        return 2
    agents = slimetrail.searchable(args.source or contentsearch.available_agents())
    if not agents:
        _err(contentsearch.NO_STORES)
        return 2
    if slimetrail.index_absent():
        print(_FIRST_RUN, file=sys.stderr)
    request = slimetrail.SearchRequest(
        query=args.query,
        agents=agents,
        archived=_ARCHIVED[scope],
        regex=args.regex,
        days=args.days,
        within=slimetrail.Within(os.getcwd()) if args.cwd else None,
        limit=args.limit,
    )
    if sys.stderr.isatty():
        print("searching transcripts…", file=sys.stderr)
    try:
        slimetrail.refuse_with_exclusions()
        executable = slimetrail.resolve_binary().path
        outcome = slimetrail.search(request, binary=executable)
    except slimetrail.SlimetrailTimeout as e:
        return _timed_out(e, agents, executable)
    except (slimetrail.SlimetrailUnavailable, slimetrail.SlimetrailError) as e:
        _err(search.clean(str(e)) or "slimetrail failed")
        return 2
    matches, now = _joined(args, reg, outcome, now, max_snippets=request.max_snippets)
    _report_problems(outcome)
    if args.json:
        payload = jsonout.content_search_json(matches, outcome, now)
        print(json.dumps(payload, indent=2))
    else:
        color = tty.want_color(args.color, sys.stdout, os.environ)
        print(searchview.render_content_search(matches, outcome, request, now, color=color))
    return 1 if outcome.incomplete else 0
