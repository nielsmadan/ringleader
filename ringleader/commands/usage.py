from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .. import exclusions, gitinfo
from ..config import load_config
from ..paths import archive_root
from ..usage import aggregate, homes
from ..usage.base import UsageReader, UsageRecord, WindowSnapshot, record_day, window_is_current
from ..usage.codex import CodexUsageReader

if TYPE_CHECKING:
    from ..usage.remote_types import ReportKind

_KEYS = {
    "day": record_day,
    "home": lambda r: r.home or homes.DEFAULT_HOME,
    "project": lambda r: r.project or "(unknown)",
    "session": lambda r: f"{r.session_id[:8]}  {r.project or ''}".strip(),
    "model": lambda r: r.model or "(unknown)",
    "source": lambda r: r.source,
}
_BY_CHOICES = sorted([*_KEYS, "repo"])


def _repo_keys(
    records: Iterable[UsageRecord], resolver: gitinfo.GitResolver
) -> Callable[[UsageRecord], str]:
    resolved = gitinfo.resolve_many((r.project for r in records if r.project), resolver)

    def key(record: UsageRecord) -> str:
        project = resolved.get(record.project) if record.project else None
        return project.key if project else record.project or "(unknown)"

    return key


def _grouping(
    by: str,
    records: Sequence[UsageRecord],
    resolver: gitinfo.GitResolver = gitinfo.lookup_git_project,
) -> Callable[[UsageRecord], str]:
    return _repo_keys(records, resolver) if by == "repo" else _KEYS[by]


def _all_configured_homes() -> tuple[homes.UsageHome, ...]:
    try:
        cfg = load_config()
    except (OSError, ValueError, TypeError, RecursionError):
        return ()
    configured, _problems = homes.parse_config_homes(cfg.usage_homes, homes.CONFIG_SOURCES)
    return configured


def _configured_homes() -> tuple[homes.UsageHome, ...]:
    return tuple(h for h in _all_configured_homes() if h.source in aggregate.READERS)


def _configured_entries(sources: Sequence[str]) -> tuple[homes.HomeEntry, ...] | None:
    all_configured = _all_configured_homes()
    if not any(h.source in aggregate.READERS for h in all_configured):
        return None
    entries, _active = homes.resolve_homes(
        sources,
        all_configured,
        valid_sources=aggregate.READERS,
    )
    return entries if any(e.path is not None for e in entries) else None


def _records_from(
    readers: Sequence[UsageReader], since: date | None = None, session_prefix: str | None = None
) -> list[UsageRecord]:
    return [
        r for reader in readers for r in reader.records(since=since, session_prefix=session_prefix)
    ]


def _records_from_entries(
    tagged: Sequence[tuple[str, UsageReader]],
    since: date | None = None,
    session_prefix: str | None = None,
) -> list[UsageRecord]:
    return [
        replace(r, home=label)
        for label, reader in tagged
        for r in reader.records(since=since, session_prefix=session_prefix)
    ]


def collect(
    sources: Iterable[str],
    dirs: dict[str, dict[str, Any]] | None = None,
    since: date | None = None,
    session_prefix: str | None = None,
    *,
    home_entries: Sequence[homes.HomeEntry] | None = None,
) -> list[UsageRecord]:
    if home_entries is not None:
        tagged = aggregate.tagged_readers(home_entries, dirs)
        records = _records_from_entries(tagged, since, session_prefix)
        aggregate.flush_caches(reader for _label, reader in tagged)
        return records
    readers = aggregate.readers(sources, dirs)
    records = _records_from(readers, since, session_prefix)
    aggregate.flush_caches(readers)
    return records


def _window_start(latest: str | None, days: int) -> date | None:
    return date.fromisoformat(latest) - timedelta(days=days - 1) if latest else None


def collect_archived(sources: list[str] | None = None) -> list[UsageRecord]:
    return aggregate.collect_archived(
        sources if sources is not None else aggregate.READERS, archive_root()
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _pooled(
    args: argparse.Namespace,
    sources: list[str],
    records: list[UsageRecord],
    *,
    active_homes: Sequence[str] | None = None,
) -> list[UsageRecord]:
    allowed = set(active_homes) if active_homes is not None else None
    if args.archived and (allowed is None or homes.DEFAULT_HOME in allowed):
        from ..usage import transfer  # noqa: PLC0415

        records = transfer.dedupe(records + collect_archived(sources))
    if args.merge:
        from ..usage import transfer  # noqa: PLC0415

        excluded = exclusions.current()
        loaded = [
            r
            for r in transfer.load_exports(args.merge)
            if not excluded.covers_session(r.source, r.session_id)
        ]
        if allowed is not None:
            loaded = [r for r in loaded if (r.home or homes.DEFAULT_HOME) in allowed]
        records = transfer.dedupe(records + loaded)
    return records


def _gather(
    args: argparse.Namespace,
    sources: list[str],
    home_entries: Sequence[homes.HomeEntry] | None = None,
    *,
    active_homes: Sequence[str] | None = None,
) -> tuple[list[UsageRecord], date | None, date | None]:
    pooled = bool(args.archived or args.merge)
    if args.all:
        return (
            _pooled(
                args,
                sources,
                collect(sources, home_entries=home_entries),
                active_homes=active_homes,
            ),
            None,
            None,
        )
    if args.since or args.until:
        records = collect(sources, since=None if pooled else args.since, home_entries=home_entries)
        return _pooled(args, sources, records, active_homes=active_homes), args.since, args.until
    if pooled:
        records = _pooled(
            args,
            sources,
            collect(sources, home_entries=home_entries),
            active_homes=active_homes,
        )
        start = _window_start(max((record_day(r) for r in records), default=None), args.days)
    elif home_entries is not None:
        tagged = aggregate.tagged_readers(home_entries)
        just_readers = [reader for _label, reader in tagged]
        start = _window_start(aggregate.latest_day(just_readers), args.days)
        records = _records_from_entries(tagged, since=start) if start else []
        aggregate.flush_caches(just_readers)
    else:
        readers = aggregate.readers(sources)
        start = _window_start(aggregate.latest_day(readers), args.days)
        records = _records_from(readers, since=start) if start else []
        aggregate.flush_caches(readers)
    return (records, start, None) if start else ([], None, None)


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def _row(key: str, b: aggregate.Bucket, breakdown: bool) -> dict[str, Any]:
    row = {"key": key, "tokens": b.total, "records": b.records}
    if b.priced_records:
        row["cost"] = round(b.cost, 2)
    if b.cost_partial:
        row["cost_partial"] = True
    if breakdown:
        row.update(
            input=b.input,
            output=b.output,
            cache_read=b.cache_read,
            cache_write=b.cache_write,
            reasoning=b.reasoning,
        )
    return row


def _cmd_session(argv: list[str], prog: str) -> int:
    ap = argparse.ArgumentParser(prog=f"{prog} session")
    ap.add_argument("id")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    from ..usage.session import analyze  # noqa: PLC0415 -- keeps the hot path light

    sources = sorted(aggregate.READERS)
    use_entries = _configured_entries(sources)
    records = [
        r
        for r in collect(sources, session_prefix=args.id, home_entries=use_entries)
        if r.session_id.startswith(args.id)
    ]
    if not records:
        print(f"no usage data for session {args.id}")
        return 1
    if use_entries is not None:
        raw_matches = sorted(
            {(r.source, r.home or homes.DEFAULT_HOME, r.session_id) for r in records}
        )
        if len(raw_matches) > 1:
            labeled = [(f"{src} ({home})", sid) for src, home, sid in raw_matches]
            aggregate.print_ambiguous(args.id, labeled, max(len(lbl) for lbl, _ in labeled))
            return 1
    else:
        matches = sorted({(r.source, r.session_id) for r in records})
        if len(matches) > 1:
            aggregate.print_ambiguous(args.id, matches, 9)
            return 1
    rep = analyze(records)

    if args.json:
        print(
            json.dumps(
                {
                    "session_id": rep.session_id,
                    "source": rep.source,
                    "turns": rep.turns,
                    "main_turns": rep.main_turns,
                    "tokens": rep.totals.total,
                    "input": rep.totals.input,
                    "output": rep.totals.output,
                    "cache_read": rep.totals.cache_read,
                    "cache_write": rep.totals.cache_write,
                    "reasoning": rep.totals.reasoning,
                    "cache_hit_rate": rep.cache_hit_rate,
                    "cost": rep.cost,
                    "top_turns": rep.top_turns,
                    "context_growth": rep.context_growth,
                },
                indent=2,
            )
        )
        return 0

    nested = rep.turns - rep.main_turns
    turns = (
        f"{rep.turns} turns: {rep.main_turns} main, {nested} subagent"
        if nested
        else f"{rep.turns} turns"
    )
    scope = "main-thread turns" if nested else "turns"
    print(f"session {rep.session_id}  ({rep.source}, {turns})")
    print(f"  {rep.totals.total:,} tokens" + (f"   ~${rep.cost:,.2f}" if rep.cost else ""))
    print(
        f"  in={rep.totals.input:,}  out={rep.totals.output:,}  "
        f"cache_read={rep.totals.cache_read:,}  cache_write={rep.totals.cache_write:,}  "
        f"reasoning={rep.totals.reasoning:,}"
    )
    print(f"  cache hit rate: {rep.cache_hit_rate:.0%}")
    print()
    print(f"  top {scope} by tokens")
    for i, tot in rep.top_turns[:5]:
        print(f"    turn {i:>3}  {tot:>12,}")
    if rep.context_growth:
        print()
        print(
            f"  context: {rep.context_growth[0]:,} -> {rep.context_growth[-1]:,} tokens "
            f"over {len(rep.context_growth)} {scope}"
        )
    return 0


def collect_windows() -> list[WindowSnapshot]:
    reader = CodexUsageReader()
    return reader.latest_windows()


def collect_claude_windows() -> list[WindowSnapshot]:
    return collect_claude_windows_report()[0]


def collect_claude_windows_report() -> tuple[list[WindowSnapshot], str | None]:
    from ..usage import claude_limits  # noqa: PLC0415

    return claude_limits.read_windows_report(claude_limits.default_capture_path(), _now())


def _window_json(w: WindowSnapshot) -> dict[str, Any]:
    return {
        "used_percent": w.used_percent,
        "window_minutes": w.window_minutes,
        "resets_at": w.resets_at,
        "plan_type": w.plan_type,
        "as_of": w.timestamp,
    }


def _partition_windows(
    snapshots: Iterable[WindowSnapshot], now: datetime
) -> tuple[dict[str, WindowSnapshot], dict[str, WindowSnapshot], dict[str, WindowSnapshot]]:
    latest: dict[str, WindowSnapshot] = {}
    for snapshot in snapshots:
        previous = latest.get(snapshot.window)
        if previous is None or snapshot.timestamp > previous.timestamp:
            latest[snapshot.window] = snapshot
    current = {
        key: snapshot for key, snapshot in latest.items() if window_is_current(snapshot, now)
    }
    expired = {key: snapshot for key, snapshot in latest.items() if key not in current}
    return latest, current, expired


def _print_codex_windows(
    latest: dict[str, WindowSnapshot],
    current: dict[str, WindowSnapshot],
    expired: dict[str, WindowSnapshot],
    *,
    label: str | None = None,
) -> None:
    if not latest:
        print(
            f"no codex window data on disk ({label})" if label else "no codex window data on disk"
        )
        return
    plan = next(iter(latest.values())).plan_type or "?"
    prefix = f"{label}, " if label else ""
    print(f"codex subscription windows ({prefix}plan: {plan})")
    for kind in ("5h", "weekly"):
        snap = current.get(kind)
        if snap is not None:
            print(
                f"  {kind:<7} {snap.used_percent:>5.1f}% used   resets {snap.resets_at[:16]}"
                f"   (as of {snap.timestamp[:16]})"
            )
            continue
        old = expired.get(kind)
        if old is not None:
            print(f"  {kind:<7} no current snapshot (last one expired {old.resets_at[:16]})")


def _cmd_windows(argv: list[str], prog: str) -> int:
    ap = argparse.ArgumentParser(prog=f"{prog} windows")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    now = _now()
    latest, current, expired = _partition_windows(collect_windows(), now)
    claude_windows, claude_error = collect_claude_windows_report()
    claude_latest, claude_current, claude_expired = _partition_windows(claude_windows, now)
    configured_codex = tuple(h for h in _configured_homes() if h.source == "codex")
    extra_windows = [
        (
            h.label,
            _partition_windows(
                CodexUsageReader(
                    sessions_dir=homes.reader_kwargs("codex", h.path)["sessions_dir"]
                ).latest_windows(),
                now,
            ),
        )
        for h in configured_codex
    ]

    if args.json:
        payload: dict[str, Any] = {
            "codex": {k: _window_json(w) for k, w in current.items()},
            "codex_expired": {k: _window_json(w) for k, w in expired.items()},
            "claude": {k: _window_json(w) for k, w in claude_current.items()},
            "claude_expired": {k: _window_json(w) for k, w in claude_expired.items()},
        }
        if claude_error is not None:
            payload["claude_error"] = claude_error
        if extra_windows:
            payload["codex_homes"] = {
                label: {
                    "codex": {k: _window_json(w) for k, w in cur.items()},
                    "codex_expired": {k: _window_json(w) for k, w in exp.items()},
                }
                for label, (_lat, cur, exp) in extra_windows
            }
        print(json.dumps(payload, indent=2))
        return 0

    codex_entries, _active = homes.resolve_homes(
        ("codex",), configured_codex, valid_sources=("codex",)
    )
    has_default_codex = any(e.path is None for e in codex_entries)
    shown_labels = {e.label for e in codex_entries if e.path is not None}
    shown_extra = [item for item in extra_windows if item[0] in shown_labels]
    printed_codex = False
    if has_default_codex:
        _print_codex_windows(latest, current, expired, label="default" if shown_extra else None)
        printed_codex = True
    for label, (e_latest, e_current, e_expired) in shown_extra:
        if printed_codex:
            print()
        _print_codex_windows(e_latest, e_current, e_expired, label=label)
        printed_codex = True
    print()
    if not claude_latest:
        if claude_error is not None:
            print(f"claude: {claude_error}")
        else:
            print(
                "claude: no windows captured yet — run `rl install statusline` to start capturing"
            )
    else:
        print("claude subscription windows")
        for kind in ("5h", "weekly"):
            snap = claude_current.get(kind)
            if snap is not None:
                print(
                    f"  {kind:<7} {snap.used_percent:>5.1f}% used   resets {snap.resets_at[:16]}"
                    f"   (as of {snap.timestamp[:16]})"
                )
                continue
            old = claude_expired.get(kind)
            if old is not None:
                print(f"  {kind:<7} no current snapshot (last one expired {old.resets_at[:16]})")
        if claude_error is not None:
            print(f"  {claude_error}")
    return 0


def _cmd_export(argv: list[str], prog: str) -> int:
    from ..usage import transfer  # noqa: PLC0415

    ap = argparse.ArgumentParser(prog=f"{prog} export")
    ap.add_argument("--out", default=f"usage-{transfer.machine_id()}.json")
    args = ap.parse_args(argv)

    sources = sorted(aggregate.READERS)
    records = collect(sources, home_entries=_configured_entries(sources))
    p = transfer.write_export(records, args.out)
    print(f"exported {len(records)} records -> {p}")
    return 0


def _account_report(args: argparse.Namespace, kind: ReportKind) -> int:
    from ..usage.account_reports import Request, account_document  # noqa: PLC0415
    from ..usage.remote_cache import MAX_ACTIVITY_DAYS, utc_now  # noqa: PLC0415
    from ..usage.remote_render import remote_exit_code, render_results  # noqa: PLC0415

    days = getattr(args, "days", None)
    request = Request(
        kind,
        args.mode,
        getattr(args, "report", "all"),
        days if days is not None else MAX_ACTIVITY_DAYS,
    )
    document = account_document(args.account, request, clock=utc_now)
    if args.json:
        print(document.to_json())
        return 0
    if document.account is not None:
        account = document.account
        print(f"{account.label}  ({account.provider}, {account.id})")
    if document.diagnostic is not None:
        print(document.diagnostic.message, file=sys.stderr)
        return 1
    render_results(document.results, kind=request.kind, json_output=False, now=utc_now())
    return remote_exit_code(document.results, cached=False, explicit=True)


def _inbox_accounts(args: argparse.Namespace, kind: ReportKind) -> int:
    from ..usage.account_reports import Request, all_accounts  # noqa: PLC0415
    from ..usage.remote_cache import MAX_ACTIVITY_DAYS, utc_now  # noqa: PLC0415
    from ..usage.remote_render import inbox_reports_json  # noqa: PLC0415

    days = getattr(args, "days", None)
    request = Request(
        kind,
        args.mode,
        getattr(args, "report", "all"),
        days if days is not None else MAX_ACTIVITY_DAYS,
    )
    results = [
        result for document in all_accounts(request, clock=utc_now) for result in document.results
    ]
    print(inbox_reports_json(results))
    return 1 if any(result.status == "error" for result in results) else 0


def _remote_options(parser: argparse.ArgumentParser) -> None:
    from ..usage.remote_types import ReportMode  # noqa: PLC0415

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--cached",
        dest="mode",
        action="store_const",
        const=ReportMode.CACHED,
        default=ReportMode.DEFAULT,
        help="read saved snapshots offline",
    )
    mode.add_argument(
        "--refresh",
        dest="mode",
        action="store_const",
        const=ReportMode.REFRESH,
        help="fetch even with a fresh snapshot",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--_inbox", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_accounts", action="store_true", help=argparse.SUPPRESS)


def _cmd_subscription(argv: list[str], prog: str) -> int:
    from ..usage.remote_cache import utc_now  # noqa: PLC0415
    from ..usage.remote_render import inbox_reports_json, remote_exit_code, render_results  # noqa: PLC0415
    from ..usage.remote_types import ReportMode  # noqa: PLC0415
    from ..usage.subscription import SOURCES, subscription_results  # noqa: PLC0415

    parser = argparse.ArgumentParser(
        prog=f"{prog} subscription",
        description="Claude, Codex and Antigravity subscription quota windows.",
    )
    parser.add_argument("--source", action="append", choices=SOURCES)
    parser.add_argument(
        "--home",
        action="append",
        default=[],
        help="extra home (source[:label]=path) or filter by home label",
    )
    parser.add_argument("--account", metavar="ID", help="report one usage account")
    _remote_options(parser)
    args = parser.parse_args(argv)
    if args._accounts:
        if not args._inbox or args.source or args.account or args.home:
            parser.error("--_accounts needs --_inbox")
        return _inbox_accounts(args, "subscription")
    if args.account is not None:
        if args.source or args._inbox or args.home:
            parser.error("--account cannot be combined with --source, --home or --_inbox")
        return _account_report(args, "subscription")
    try:
        results = subscription_results(
            args.source or (),
            mode=args.mode,
            now=utc_now(),
            clock=utc_now,
            home_args=args.home,
        )
    except homes.HomeError as exc:
        parser.error(str(exc))
    if args._inbox:
        print(inbox_reports_json(results))
    else:
        render_results(results, kind="subscription", json_output=args.json, now=utc_now())
    return remote_exit_code(
        results, cached=args.mode is ReportMode.CACHED, explicit=args.source is not None
    )


def _cmd_limits(argv: list[str], prog: str) -> int:
    from ..usage.account_refresh import (  # noqa: PLC0415
        DEFAULT_REFRESH_TIMEOUT,
        parse_age_duration,
        refresh_limits,
    )
    from ..usage.account_reports import saved_limits  # noqa: PLC0415
    from ..usage.remote_cache import utc_now  # noqa: PLC0415
    from ..usage.remote_render import limits_text  # noqa: PLC0415

    parser = argparse.ArgumentParser(
        prog=f"{prog} limits",
        description=(
            "Saved subscription usage of every account. Offline by default; "
            "pass --refresh to fetch due accounts."
        ),
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="fetch visible subscription accounts and save updated figures",
    )
    parser.add_argument(
        "--older-than",
        metavar="DURATION",
        help="with --refresh, fetch only accounts whose saved figure is older than DURATION (e.g. 9m, 1h)",
    )
    parser.add_argument(
        "--timeout",
        metavar="DURATION",
        help=f"with --refresh, overall deadline for all fetches (default {int(DEFAULT_REFRESH_TIMEOUT)}s)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "with --refresh, also exit 1 when an account cannot be fetched for want of a "
            "program, login or key (capture-only and opted-out accounts still exit 0)"
        ),
    )
    args = parser.parse_args(argv)
    if args.strict and not args.refresh:
        parser.error("--strict requires --refresh")
    if args.older_than is not None and not args.refresh:
        parser.error("--older-than requires --refresh")
    if args.timeout is not None and not args.refresh:
        parser.error("--timeout requires --refresh")
    older_than: float | None = None
    if args.older_than is not None:
        try:
            older_than = parse_age_duration(args.older_than, allow_zero=True)
        except ValueError as exc:
            parser.error(str(exc))
    timeout = DEFAULT_REFRESH_TIMEOUT
    if args.timeout is not None:
        try:
            timeout = parse_age_duration(args.timeout, allow_zero=False)
        except ValueError as exc:
            parser.error(str(exc))
    if args.refresh:
        refreshed = refresh_limits(clock=utc_now, older_than=older_than, timeout=timeout)
        failed = refreshed.has_strict_failures if args.strict else refreshed.has_failures
        exit_code = 1 if failed else 0
        if args.json:
            print(refreshed.to_json())
            return exit_code
        if refreshed.diagnostic is not None:
            print(refreshed.diagnostic.message, file=sys.stderr)
            return exit_code
        print(limits_text(refreshed.results, utc_now()))
        return exit_code
    document = saved_limits(clock=utc_now)
    if args.json:
        print(document.to_json())
        return 0
    if document.diagnostic is not None:
        print(document.diagnostic.message, file=sys.stderr)
        return 1
    print(limits_text(document.results, utc_now()))
    return 0


def _cmd_token(argv: list[str], prog: str) -> int:
    from ..usage.openrouter import SCOPES  # noqa: PLC0415
    from ..usage.remote_cache import MAX_ACTIVITY_DAYS, utc_now  # noqa: PLC0415
    from ..usage.remote_render import inbox_reports_json, remote_exit_code, render_results  # noqa: PLC0415
    from ..usage.remote_types import ReportMode  # noqa: PLC0415
    from ..usage.token import token_results  # noqa: PLC0415

    parser = argparse.ArgumentParser(
        prog=f"{prog} token",
        description="OpenRouter API key spend, activity and credits.",
    )
    parser.add_argument("--source", choices=("openrouter",))
    parser.add_argument("--account", metavar="ID", help="report one usage account")
    parser.add_argument("--report", choices=("all", *SCOPES), default="all")
    parser.add_argument(
        "--days",
        metavar=f"1..{MAX_ACTIVITY_DAYS}",
        type=int,
        choices=range(1, MAX_ACTIVITY_DAYS + 1),
        help=f"completed UTC days (activity only, default {MAX_ACTIVITY_DAYS})",
    )
    _remote_options(parser)
    args = parser.parse_args(argv)
    if args.days is not None and args.report in ("key", "credits"):
        parser.error("--days applies only to the activity report")
    if args._accounts:
        if not args._inbox or args.source or args.account:
            parser.error("--_accounts needs --_inbox")
        return _inbox_accounts(args, "token")
    if args.account is not None:
        if args.source or args._inbox:
            parser.error("--account cannot be combined with --source or --_inbox")
        return _account_report(args, "token")
    results = token_results(
        args.report,
        days=args.days if args.days is not None else MAX_ACTIVITY_DAYS,
        mode=args.mode,
        now=utc_now(),
        clock=utc_now,
    )
    if args._inbox:
        print(inbox_reports_json(results))
    else:
        render_results(results, kind="token", json_output=args.json, now=utc_now())
    return remote_exit_code(
        results, cached=args.mode is ReportMode.CACHED, explicit=args.report != "all"
    )


def _cmd_account(argv: list[str], prog: str) -> int:
    from ..usage.account_cli import cmd_account  # noqa: PLC0415

    return cmd_account(argv, prog)


def _cmd_daily(argv: list[str], prog: str) -> int:
    from ..usage.daily_cli import cmd_daily  # noqa: PLC0415

    return cmd_daily(argv, f"{prog} daily")


def _cmd_capture(argv: list[str], prog: str) -> int:
    if argv[:1] == ["antigravity"]:
        from ..usage.antigravity_capture import main  # noqa: PLC0415

        return main(argv[1:])
    if argv[:1] == ["codex"]:
        from ..usage.codex_capture import main  # noqa: PLC0415

        return main(argv[1:])
    help_asked = argv[:1] in (["-h"], ["--help"])
    stream = sys.stdout if help_asked else sys.stderr
    print(
        f"usage: {prog} capture antigravity [--state-dir DIR]\n"
        f"       {prog} capture codex [--state-dir DIR]",
        file=stream,
    )
    return 0 if help_asked else 2


# dispatched from, and enumerated by `commands.command_paths()`
_LOCAL_ACTIONS: dict[str, Callable[[list[str], str], int]] = {
    "session": _cmd_session,
    "windows": _cmd_windows,
    "export": _cmd_export,
}


def cmd_usage(argv: list[str], prog: str = "rl usage") -> int:
    if argv and argv[0] in _ACTIONS:
        return _ACTIONS[argv[0]](argv[1:], prog)
    return local_summary(argv, prog=prog, epilog=f"Commands: {', '.join(SUBCOMMANDS)}.")


def cmd_local(argv: list[str], prog: str) -> int:
    prog = f"{prog} local"
    if argv and argv[0] in _LOCAL_ACTIONS:
        return _LOCAL_ACTIONS[argv[0]](argv[1:], prog)
    return local_summary(argv, prog=prog, epilog=f"Commands: {', '.join(_LOCAL_ACTIONS)}.")


_ACTIONS = {
    **_LOCAL_ACTIONS,
    "local": cmd_local,
    "daily": _cmd_daily,
    "subscription": _cmd_subscription,
    "token": _cmd_token,
    "limits": _cmd_limits,
    "capture": _cmd_capture,
    "account": _cmd_account,
}
ACCOUNT_ACTIONS = ("list", "add", "update", "remove", "unhide", "sign-in")
SUBCOMMANDS = (
    *_ACTIONS,
    *(f"local {key}" for key in _LOCAL_ACTIONS),
    *(f"account {key}" for key in ACCOUNT_ACTIONS),
)


@dataclass(frozen=True, slots=True)
class _LocalTotals:
    per_day: dict[str, int]
    rows: list[dict[str, Any]]
    total_tokens: int = 0
    total_cost: float | None = None
    cost_partial: bool = False
    left_out: int | None = None


def _left_out(
    args: argparse.Namespace,
    sources: list[str],
    home_entries: Sequence[homes.HomeEntry] | None,
    *,
    include_archived: bool | None = None,
) -> int | None:
    """How many sessions the exclusion list kept out of these stores, whatever their dates."""
    if not exclusions.current():
        return None
    live = (
        aggregate.readers(sources)
        if home_entries is None
        else [reader for _label, reader in aggregate.tagged_readers(home_entries)]
    )
    want_archived = args.archived if include_archived is None else include_archived
    archived = aggregate.archive_readers(sources, archive_root()) if want_archived else []
    return aggregate.excluded_sessions([*live, *archived])


def _local_json_doc(
    by: str,
    sources: list[str],
    window: tuple[date | None, date | None],
    homes_list: Sequence[str] | None,
    totals: _LocalTotals,
) -> dict[str, Any]:
    since, until = window
    doc: dict[str, Any] = {
        "version": 1,
        "kind": "usage_local",
        "since": _iso(since),
        "until": _iso(until),
        "sources": sources,
        "total_tokens": totals.total_tokens,
        "total_cost": totals.total_cost,
        "cost_partial": totals.cost_partial,
        "by": by,
        "per_day": totals.per_day,
        "rows": totals.rows,
    }
    if homes_list is not None:
        doc["homes"] = list(homes_list)
    if totals.left_out is not None:
        doc["excluded_sessions"] = totals.left_out
    return doc


def _local_parser(prog: str, epilog: str | None) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Token usage across coding-agent harnesses, read from local agent state.",
        epilog=epilog,
    )
    ap.add_argument("--source", action="append", choices=sorted(aggregate.READERS))
    ap.add_argument(
        "--home",
        action="append",
        default=[],
        help="extra home (source[:label]=path) or filter by home label",
    )
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--since", type=aggregate.parse_day)
    ap.add_argument("--until", type=aggregate.parse_day)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--archived", action="store_true")
    ap.add_argument("--by", choices=_BY_CHOICES, default="project")
    ap.add_argument("--breakdown", action="store_true")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--merge")
    return ap


def local_summary(argv: list[str], *, prog: str, epilog: str | None = None) -> int:
    ap = _local_parser(prog, epilog)
    args = ap.parse_args(argv)

    sources = args.source or sorted(aggregate.READERS)
    all_configured = _all_configured_homes()
    try:
        home_entries, active_homes = homes.resolve_homes(
            sources,
            all_configured,
            args.home,
            valid_sources=aggregate.READERS,
        )
    except homes.HomeError as exc:
        ap.error(str(exc))
    multi_home = bool(args.home) or any(e.path is not None for e in home_entries)
    homes_opt = active_homes if multi_home else None
    requested_filters = tuple(raw.strip() for raw in args.home if "=" not in raw)
    include_archived = args.archived and (
        not requested_filters or homes.DEFAULT_HOME in requested_filters
    )
    left_out = _left_out(
        args,
        sources,
        home_entries if multi_home else None,
        include_archived=include_archived,
    )
    records, since, until = _gather(
        args,
        sources,
        home_entries if multi_home else None,
        active_homes=requested_filters or None,
    )
    scoped = (
        [r for r in records if aggregate.in_window(r, since, until)] if since or until else records
    )

    if not scoped:
        if args.json:
            doc = _local_json_doc(
                args.by,
                sources,
                (since, until),
                homes_opt,
                _LocalTotals(per_day={}, rows=[], left_out=left_out),
            )
            print(json.dumps(doc, indent=2))
        else:
            print("no usage data")
        return 0

    per_day = aggregate.rollup(scoped, key=record_day)
    rows = aggregate.rollup(scoped, key=_grouping(args.by, scoped))
    total_tokens = sum(b.total for b in rows.values())
    total_cost = sum(b.cost for b in rows.values())
    priced = sum(b.priced_records for b in rows.values())
    unpriced = sum(b.unpriced_records for b in rows.values())
    ranked = sorted(rows.items(), key=lambda kv: -kv[1].total)

    if args.json:
        totals = _LocalTotals(
            per_day={d: b.total for d, b in sorted(per_day.items())},
            rows=[_row(k, b, args.breakdown) for k, b in ranked],
            total_tokens=total_tokens,
            total_cost=round(total_cost, 2) if priced else None,
            cost_partial=bool(priced and unpriced),
            left_out=left_out,
        )
        doc = _local_json_doc(args.by, sources, (since, until), homes_opt, totals)
        print(json.dumps(doc, indent=2))
        return 0

    label = "all time" if args.all else f"{since} .. {until or 'latest'}"
    cost_note = ""
    if priced:
        cost_note = f"   ~${total_cost:,.2f}"
        if unpriced:
            cost_note += f" (partial: {unpriced:,} of {priced + unpriced:,} records unpriced)"
    homes_note = f" — homes: {', '.join(active_homes)}" if multi_home else ""
    print(f"usage — {', '.join(sources)}{homes_note} — {label}")
    print(f"  {total_tokens:,} tokens{cost_note}")
    if left_out:
        print(f"  without {left_out} excluded sessions")
    print()
    print("  by day")
    for d, b in sorted(per_day.items()):
        print(f"    {d}  {b.total:>12,}")
    print()
    print(f"  by {args.by}")
    for k, b in ranked[: args.limit]:
        line = f"    {b.total:>12,}  {k}"
        if args.breakdown:
            line += (
                f"   in={b.input:,} out={b.output:,} "
                f"cr={b.cache_read:,} cw={b.cache_write:,} reas={b.reasoning:,}"
            )
        print(line)
    if len(ranked) > args.limit:
        print(f"    … {len(ranked) - args.limit} more")
    return 0
