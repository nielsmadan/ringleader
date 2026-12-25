from __future__ import annotations

import argparse
import os
import shlex
import shutil
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from .. import (
    errorlog,
    exclusions,
    export,
    gitinfo,
    launchers,
    naming,
    paths,
    refresh,
    registry,
    relocation,
    resume,
    scanner,
    session_env,
    shell,
    worktrees,
)
from ..agents import source_of
from ..compaction import apply as compaction
from ..launch import Runner, exec_agent
from ..presence import PresenceClient
from ..resume import Placement, Scope, SessionAction
from ..sources.base import LaunchNamingSource, NormalizedSession, SessionLaunchingSource
from ..stateio import atomic_write_text
from . import default_registry

if TYPE_CHECKING:
    from ..picker.app import Choice
    from ..portability.capabilities import RunRequest
    from ..portability.model import Identity
    from ..portability.native_resume import ConfirmUnverified, NativeResume
    from ..portability.native_resume import native_fork as _published_fork
    from ..portability.selection import SelectedSession

Picker = Callable[[str, str, Scope, str, "str | None"], "Choice | None"]
Refresher = Callable[[str, str], tuple[dict[str, Any], str | None]]
ScopedRefresher = Callable[[str, str, str, Scope], tuple[dict[str, Any], bool]]
Which = Callable[[str], str | None]
Presence = Callable[[], frozenset[tuple[str, str]]]
NativeResumer = Callable[..., "NativeResume"]
Launch = Callable[["RunRequest"], None]


class NativeForker(Protocol):
    def __call__(  # noqa: PLR0913 -- mirrors native_resume.native_fork
        self,
        source: SelectedSession,
        *,
        workspace: Path,
        title: str | None,
        registry_path: Path,
        operations_path: Path,
        verified_path: Path,
        dry_run: bool,
        allow_verify: bool,
        report: Callable[[str], None],
        strict: bool = False,
        confirm_unverified: ConfirmUnverified | None = None,
    ) -> NativeResume: ...


if TYPE_CHECKING:
    _FORK_CONTRACT: NativeForker = _published_fork


_MIN_PREFIX = 4

_WIDEN = {
    Scope.CWD: " — --recursive for this tree, --all for every session",
    Scope.RECURSIVE: " — --all for every session",
    Scope.ALL: "",
}
_SCOPE_FLAG = {Scope.CWD: "", Scope.RECURSIVE: " --recursive", Scope.ALL: " --all"}


class _Abort(Exception):
    pass


@dataclass(frozen=True)
class _PickerOptions:
    persist: bool = True
    action: SessionAction | None = None
    shell_wrapped: bool = False
    launchers: tuple[launchers.Launcher, ...] = ()
    content: bool = False


@dataclass(frozen=True)
class _Pick:
    thread: dict[str, Any]
    threads: Sequence[dict[str, Any]]
    target: str | None
    confirmed: bool = False
    action: SessionAction = "resume"
    name: str | None = None
    placement: Placement = "there"
    digest: Path | None = None
    launcher: launchers.Launcher | None = None


@dataclass(frozen=True)
class _Plan:
    thread: dict[str, Any]
    argv: tuple[str, ...]
    cwd: str
    transcript: Path | None
    confirmed: bool
    target: str
    action: SessionAction = "resume"
    placement: Placement = "there"
    name: str | None = None
    launcher_args: tuple[str, ...] = ()


def _launchable(source_name: str) -> SessionLaunchingSource | None:
    src = scanner.source_by_name(source_name)
    return src if scanner.supports(src, "launches_sessions", SessionLaunchingSource) else None


def _agents() -> tuple[str, ...]:
    return tuple(resume.agent_name(name) for name in resume.launchable_agents())


def _fail(message: str) -> int:
    print(f"rl-resume: {message}", file=sys.stderr)
    return 1


def _live_session_ids() -> frozenset[tuple[str, str]]:
    return PresenceClient().require_running_session_ids()


def _complete_live_session_ids() -> frozenset[tuple[str, str]]:
    return PresenceClient().require_complete_running_session_ids()


def _native_resume(*args: Any, **kwargs: Any) -> NativeResume:
    from ..portability.native_resume import native_resume  # noqa: PLC0415 -- keeps startup fast

    return native_resume(*args, **kwargs)


def _native_fork(source: SelectedSession, **kwargs: Any) -> NativeResume:
    from ..portability.native_resume import native_fork  # noqa: PLC0415 -- keeps startup fast

    return native_fork(source, **kwargs)


def _exec_request(request: RunRequest) -> None:
    from ..portability.launch import ExecLauncher  # noqa: PLC0415 -- keeps startup fast

    ExecLauncher().launch(request)


def _interactive() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _run_picker(
    registry_path: str,
    cwd: str,
    scope: Scope,
    query: str,
    target: str | None,
    *,
    options: _PickerOptions | None = None,
) -> Choice | None:
    options = options or _PickerOptions()
    try:
        import textual  # noqa: F401, PLC0415 -- core dep; imported lazily to keep startup fast
    except ImportError as error:
        raise _Abort(
            "needs Textual — reinstall ringleader (`uv tool install --force ringleader`)"
        ) from error

    from ..picker.app import PickerApp  # noqa: PLC0415 -- only importable once textual is present

    return PickerApp(
        registry_path,
        cwd,
        scope=scope,
        query=query,
        target=target,
        persist=options.persist,
        action=options.action,
        shell_wrapped=options.shell_wrapped,
        launchers=options.launchers,
        content=options.content,
    ).run()


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rl resume",
        description="Re-enter a dormant session with its own agent, or hand it off to "
        "another one. An exact session id, or an unambiguous id prefix of at least four "
        "characters, resumes straight away; any other query opens the picker with that "
        "filter already typed. --last takes the most recent session in scope without "
        "asking, across every agent.",
    )
    ap.add_argument("query", nargs="?", default="", help="session id, id prefix, or picker filter")
    action = ap.add_mutually_exclusive_group()
    action.add_argument(
        "--fork",
        action="store_true",
        help="fork the conversation into a new session in its own agent, in the same directory",
    )
    action.add_argument(
        "--worktree",
        action="store_true",
        help="fork the conversation into a worktree managed by its agent (persistent Git checkout for Pi)",
    )
    ap.add_argument(
        "--last", action="store_true", help="take the most recent session in scope, no picker"
    )
    ap.add_argument(
        "--content",
        action="store_true",
        help="open the picker searching transcript text for the query (ctrl+f in the picker)",
    )
    ap.add_argument(
        "--to",
        metavar="AGENT|LAUNCHER",
        help="continue in this agent or configured launcher instead of its own: converts the "
        "session natively, and asks before falling back to a Markdown handoff",
    )
    ap.add_argument(
        "--markdown",
        action="store_true",
        help="with --to, hand off a Markdown transcript without trying native conversion",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print the directory and argv, launch nothing"
    )
    ap.add_argument(
        "--strict",
        action="store_true",
        help="refuse unfamiliar transcript records, attachments, and metadata during native conversion",
    )
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--all", action="store_true", help="start the picker over every session")
    scope.add_argument(
        "--recursive", action="store_true", help="start the picker over this directory tree"
    )
    ap.add_argument("--registry", default=str(default_registry()))
    ap.add_argument(
        "--operations",
        default=str(paths.conversion_operations_dir()),
        help="conversion journal directory",
    )
    ap.add_argument(
        "--verified",
        default=str(paths.verified_targets_path()),
        help="self-verification state file",
    )
    return ap


def _scope(args: argparse.Namespace) -> Scope:
    if args.all:
        return Scope.ALL
    return Scope.RECURSIVE if args.recursive else Scope.CWD


def _requested_target(
    value: str | None, configured: Sequence[launchers.Launcher]
) -> tuple[str | None, launchers.Launcher | None]:
    if value is None:
        return None, None
    chosen = launchers.named(configured, value)
    if chosen is not None:
        return chosen.agent, chosen
    agents = _agents()
    if value not in agents:
        names = ", ".join(agents)
        if configured:
            names += f"; launchers: {', '.join(item.name for item in configured)}"
        raise _Abort(f"unknown agent or launcher '{value}' — pick one of {names}")
    return resume.source_name(value), None


def _launched_with(plan: _Plan, launcher: launchers.Launcher | None, *, prompted: bool) -> _Plan:
    if launcher is None:
        return plan
    if launcher.agent != plan.target:
        raise _Abort(
            f"launcher {launcher.name} starts {resume.agent_name(launcher.agent)}, "
            f"not {resume.agent_name(plan.target)}"
        )
    argv = launchers.with_args(plan.argv, launcher.args, prompted=prompted)
    return replace(plan, argv=argv, launcher_args=launcher.args)


def _eligible_threads(threads: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [t for t in threads if resume.eligible(t)]


def _eligible(reg: dict[str, Any]) -> list[dict[str, Any]]:
    return _eligible_threads(reg.get("threads") or [])


def _by_id(records: Sequence[dict[str, Any]], query: str) -> dict[str, Any] | None:
    exact = [r for r in records if r.get("sessionId") == query]
    if exact:
        return exact[0] if len(exact) == 1 else None
    if len(query.removeprefix("ses_")) < _MIN_PREFIX:
        return None
    prefixed = [r for r in records if str(r.get("sessionId") or "").startswith(query)]
    return prefixed[0] if len(prefixed) == 1 else None


def _where(scope: Scope, cwd: str) -> str:
    if scope is Scope.ALL:
        return "anywhere on this machine"
    return f"under {cwd}" if scope is Scope.RECURSIVE else f"in {cwd}"


def _matches(reg: dict[str, Any], query: str, scope: Scope, cwd: str) -> bool:
    return bool(resume.rank(resume.candidates(reg, scope=scope, cwd=cwd), query))


def _archived_record(reg: dict[str, Any], query: str) -> dict[str, Any] | None:
    if ":" not in query:
        return _by_id(reg.get("archived") or [], query)
    try:
        return registry.find_session(reg, query, bucket="archived")
    except ValueError:
        return None


def _check_archived(reg: dict[str, Any], query: str) -> None:
    record = _archived_record(reg, query)
    if record is None:
        return
    sid = record["sessionId"]
    raise _Abort(f"{sid} is archived — `rl session unarchive {sid}` to bring it back")


def _digest_pick(args: argparse.Namespace, reg: dict[str, Any]) -> _Pick | None:
    record = _archived_record(reg, args.query)
    if record is None or not (record.get("compactedAt") and record.get("originalsRemovedAt")):
        return None
    exclusions.check_record(record)
    digest = compaction.archived_digest(record, paths.archive_root())
    if digest is None:
        raise _Abort(f"{record['sessionId']} was compacted but its digest cannot be found")
    if args.fork or args.worktree:
        raise _Abort(
            "a compacted session has no conversation to fork; it starts fresh from its digest"
        )
    if args.markdown:
        raise _Abort(
            "a compacted session has no transcript to render; it starts fresh from its digest"
        )
    thread = {
        **(record.get("thread") or {}),
        "sessionId": record["sessionId"],
        "source": source_of(record),
    }
    return _Pick(thread, (), None, confirmed=True, digest=digest)


def _qualified(reg: dict[str, Any], query: str) -> dict[str, Any] | None:
    if ":" not in query:
        return None
    try:
        thread = registry.find_session(reg, query)
    except ValueError:
        return None
    return thread if thread is not None and resume.eligible(thread) else None


def _names_a_source(query: str) -> bool:
    source, _, session_id = query.partition(":")
    names = {source_type.name for source_type in scanner.SOURCE_TYPES}
    return bool(session_id) and resume.source_name(source) in names


def _live_hit(reg: dict[str, Any], query: str) -> dict[str, Any] | None:
    qualified = _qualified(reg, query)
    if qualified is not None:
        return qualified
    return _by_id(_eligible(reg), query)


def _hit(reg: dict[str, Any], query: str) -> dict[str, Any] | None:
    direct = _live_hit(reg, query)
    if direct is None:
        _check_archived(reg, query)
    return direct


def _for_query(
    args: argparse.Namespace,
    reg: dict[str, Any],
    scope: Scope,
    cwd: str,
    refresher: Refresher,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The thread a query names outright, and the registry that answer came from. A query
    nothing in the registry answers at all earns one scan before it is refused."""
    direct = _hit(reg, args.query)
    if direct is not None or _matches(reg, args.query, scope, cwd):
        return direct, reg
    reg, _ = refresher(args.registry, datetime.now(UTC).isoformat())
    direct = _hit(reg, args.query)
    if direct is not None or _matches(reg, args.query, scope, cwd):
        return direct, reg
    if _names_a_source(args.query):
        raise _Abort(f"no session matches '{args.query}' on this machine, even after a fresh scan")
    raise _Abort(
        f"no session matches '{args.query}' {_where(scope, cwd)}, "
        f"even after a fresh scan{_WIDEN[scope]}{_content_hint(args.query, scope)}"
    )


def _content_hint(query: str, scope: Scope) -> str:
    # a glob is a name pattern; transcript search would look for the literal * or ?
    if any(c in query for c in "*?"):
        return ""
    flag = _SCOPE_FLAG[scope]
    return f" — `rl resume --content{flag} {shlex.quote(query)}` searches what was said"


def _for_last(
    args: argparse.Namespace,
    scope: Scope,
    cwd: str,
    scoper: ScopedRefresher,
    refresher: Refresher,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The most recent session in scope, and the registry it came from. The session just
    left is both the likeliest answer and the one a registry scanned earlier lacks, so the
    scope is always rescanned; one still empty earns a full scan, unless the rescan was
    one, before it is refused — never a picker, since --last asked not to be asked."""
    now_iso = datetime.now(UTC).isoformat()
    started = monotonic()
    _progress(f"Refreshing sessions {_where(scope, cwd)}…")
    current, complete = scoper(args.registry, now_iso, cwd, scope)
    rows = resume.candidates(current, scope=scope, cwd=cwd)
    if not rows and not complete:
        _progress("No session found in scope; scanning all session stores…")
        current = refresher(args.registry, now_iso)[0]
        rows = resume.candidates(current, scope=scope, cwd=cwd)
    if not rows:
        raise _Abort(f"no sessions {_where(scope, cwd)}, even after a fresh scan{_WIDEN[scope]}")
    _progress(f"Refresh finished in {monotonic() - started:.1f}s.")
    return rows[0], current


def _choose(
    args: argparse.Namespace,
    reg: dict[str, Any],
    cwd: str,
    picker: Picker,
    refreshers: tuple[ScopedRefresher, Refresher],
    target: str | None,
) -> _Pick | None:
    scope = _scope(args)
    scoper, refresher = refreshers
    if args.last:
        thread, reg = _for_last(args, scope, cwd, scoper, refresher)
        return _direct(args, thread, reg)
    if args.query and not args.content:
        from_digest = None if _live_hit(reg, args.query) else _digest_pick(args, reg)
        if from_digest is not None:
            return from_digest
        direct, reg = _for_query(args, reg, scope, cwd, refresher)
        if direct is not None:
            return _direct(args, direct, reg)
    choice = picker(args.registry, cwd, scope, args.query, target)
    if choice is None:
        return None
    threads = list(choice.threads) or (registry.load_registry(args.registry).get("threads") or [])
    return _Pick(
        choice.thread,
        _eligible_threads(threads),
        choice.target,
        confirmed=choice.confirmed,
        action=choice.action,
        name=choice.name,
        placement=choice.placement,
        launcher=choice.launcher,
    )


def _direct(args: argparse.Namespace, thread: dict[str, Any], reg: dict[str, Any]) -> _Pick:
    named = args.fork and resume.names_forks(source_of(thread))
    name = resume.suggested_fork_name(thread, reg.get("threads") or []) if named else None
    return _Pick(thread, _eligible(reg), None, name=name)


def _launch_dir(thread: dict[str, Any], threads: Sequence[dict[str, Any]]) -> str:
    cwd = resume.launch_cwd(thread, threads)
    if not cwd:
        raise _Abort(f"{thread['sessionId']} has no recorded directory to start in")
    if not Path(cwd).is_dir():
        raise _Abort(f"{cwd} no longer exists — `rl workspace retarget` if it moved")
    return cwd


def _render(thread: dict[str, Any]) -> str:
    try:
        text = export.render_conversation(thread)
    except (OSError, RuntimeError) as error:
        raise _Abort(f"cannot read the conversation of {thread['sessionId']}: {error}") from error
    if not text.strip():
        raise _Abort(f"{thread['sessionId']} renders an empty transcript — nothing to hand off")
    return text


def _handoff_path(session_id: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return paths.handoffs_dir() / f"{Path(session_id).name}-{stamp}.md"


def _prompt(thread: dict[str, Any], path: Path) -> str:
    origin = resume.agent_name(source_of(thread))
    return (
        f"Read {path} — a Markdown transcript of a {origin} session "
        f"({resume.label(thread)}) handed over to you — then carry on from where it stops."
    )


def _digest_prompt(thread: dict[str, Any], path: Path) -> str:
    origin = resume.agent_name(source_of(thread))
    return (
        f"Read {path}: a digest of an earlier {origin} session ({resume.label(thread)}) "
        "handed over to you. Carry on from where it stops."
    )


def _handoff_argv(
    src: SessionLaunchingSource,
    thread: dict[str, Any],
    prompt: str,
) -> tuple[str, ...]:
    name = naming.cross_agent_name(
        naming.session_name(thread), source=source_of(thread), target=src.name
    )
    if (
        name
        and isinstance(src, LaunchNamingSource)
        and scanner.supports(src, "names_launches", LaunchNamingSource)
    ):
        return src.named_launch_argv(name, prompt=prompt)
    return src.launch_argv(prompt)


def _digest_plan(pick: _Pick, digest: Path, target_source: str, here: str) -> _Plan:
    thread = pick.thread
    src = _launchable(target_source)
    if src is None:
        raise _Abort(
            f"{resume.agent_name(target_source)} sessions cannot be launched by rl"
            " — try --to <agent> to start the digest in another agent"
        )
    project = thread.get("project")
    cwd = str(project) if project and Path(project).is_dir() else here
    if cwd != project:
        print(
            f"rl-resume: the session's directory {project or '(unrecorded)'} is not available"
            f" — starting in {here}",
            file=sys.stderr,
        )
    argv = _handoff_argv(src, thread, _digest_prompt(thread, digest))
    return _Plan(thread, argv, cwd=cwd, transcript=None, confirmed=True, target=target_source)


def _own_agent_argv(src: SessionLaunchingSource, pick: _Pick, session_id: str) -> tuple[str, ...]:
    if pick.action == "resume":
        return src.resume_argv(session_id)
    namer = resume.fork_namer(source_of(pick.thread))
    if pick.action == "fork" and pick.name and namer is not None:
        return namer.named_fork_argv(session_id, pick.name)
    return src.fork_argv(session_id)


def _plan_here(pick: _Pick, src: SessionLaunchingSource, here: str) -> _Plan:
    thread = pick.thread
    source = source_of(thread)
    agent = resume.agent_name(source)
    if pick.action == "resume":
        if not relocation.storage_follows(source):
            raise _Abort(f"{agent} sessions cannot move to another directory")
        argv = src.resume_argv(str(thread["sessionId"]))
    elif pick.action == "fork":
        if not resume.forks_across_directories(source):
            raise _Abort(f"{agent} sessions cannot be forked into another directory")
        argv = src.launch_argv()  # only for the PATH check; the published fork is what launches
    else:
        raise _Abort(f"a {pick.action} cannot be placed in the current directory")
    return _Plan(
        thread,
        argv,
        cwd=here,
        transcript=None,
        confirmed=pick.confirmed,
        target=source,
        action=pick.action,
        placement="here",
        name=pick.name,
    )


def _plan(pick: _Pick, target_source: str, here: str) -> _Plan:
    thread = pick.thread
    session_id = str(thread["sessionId"])
    if pick.digest is not None:
        return _digest_plan(pick, pick.digest, target_source, here)
    source = source_of(thread)
    src = _launchable(target_source)
    if src is None:
        raise _Abort(
            f"{resume.agent_name(source)} sessions cannot be relaunched by rl"
            " — try --to <agent> to hand it off"
        )
    if pick.placement == "here":
        if target_source != source:
            raise _Abort("a session moved or forked here stays in its own agent")
        return _plan_here(pick, src, here)
    cwd = _launch_dir(thread, pick.threads)
    if target_source == source:
        if pick.action != "resume" and not resume.forks_sessions(source):
            raise _Abort(f"{resume.agent_name(source)} cannot fork a session; resume it instead")
        argv = _own_agent_argv(src, pick, session_id)
        return _Plan(
            thread,
            argv,
            cwd=cwd,
            transcript=None,
            confirmed=pick.confirmed,
            target=target_source,
            action=pick.action,
            placement=pick.placement,
            name=pick.name,
        )
    if pick.action != "resume":
        raise _Abort("native fork requires the session's original agent")
    path = _handoff_path(session_id)
    argv = _handoff_argv(src, thread, _prompt(thread, path))
    return _Plan(
        thread,
        argv,
        cwd=cwd,
        transcript=path,
        confirmed=pick.confirmed,
        target=target_source,
        placement=pick.placement,
    )


def _live(source: str, session_id: str | None, probe: Presence) -> bool:
    if not session_id:
        return False
    from .. import revalidate  # noqa: PLC0415 -- only a moved session needs it

    try:
        live = revalidate.probe(probe)()
    except Exception as error:  # noqa: BLE001 -- a probe that fails any way means "not running"
        errorlog.record("resume: presence check", error)
        return False
    return live is not None and (resume.agent_name(source), session_id) in live


def _running(thread: dict[str, Any], probe: Presence) -> bool:
    return _live(source_of(thread), thread.get("sessionId"), probe)


def _move_refusal(thread: dict[str, Any], probe: Presence) -> str | None:
    from .. import contract, revalidate  # noqa: PLC0415 -- only a move needs them

    live = revalidate.probe(probe)()
    if live is None:
        return revalidate.running_reason(thread, None, "refuse")
    if contract.is_running(thread, live):
        return f"{resume.label(thread)} is running right now — quit it before moving it here"
    return None


def _ask(question: str) -> bool:
    try:
        answer = input(f"{question} [y/N] ")
    except (EOFError, OSError):
        return False
    return answer.strip().lower() in ("y", "yes")


def _confirm_unverified(agent: str, version: str) -> bool:
    return _ask(
        f"Self-verification of {resume.agent_name(agent)} {version} failed. Convert to it anyway?"
    )


def _unverified_confirmer() -> ConfirmUnverified | None:
    # an agent driving rl through a pty must never answer a failed safety check
    if _interactive() and session_env.current_session() is None:
        return _confirm_unverified
    return None


def _permitted(plan: _Plan, probe: Presence) -> bool:
    """Concurrent writers to the same transcript require confirmation."""
    if (
        plan.action == "fork"
        or plan.transcript is not None
        or plan.confirmed
        or not _running(plan.thread, probe)
    ):
        return True
    if _ask(f"{resume.label(plan.thread)} is running right now — resume it anyway?"):
        return True
    print("not resumed", file=sys.stderr)
    return False


def _report(
    plan: _Plan,
    *,
    absent: str | None,
    header: str = "dry run — nothing launched",
    lines: Sequence[str] = (),
) -> None:
    print(header)
    for line in lines:
        print(f"  {line}")
    print(f"  directory: {plan.cwd}")
    print(f"  argv: {shlex.join(plan.argv)}")
    if plan.transcript is not None:
        print(f"  would write: {plan.transcript}")
    if plan.placement == "follow":
        print(f"  shell: would cd to {plan.cwd} once the agent exits")
    if absent is not None:
        print(f"  note: {absent} is not installed — put it on PATH before resuming")


def _native_line(outcome: NativeResume, agent: str) -> str:
    if outcome.outcome == "would-verify":
        return f"native: would self-verify {agent} {outcome.version}, then convert"
    if outcome.outcome == "forked":
        return f"native: would fork {agent} (previous conversion {outcome.previous})"
    if outcome.outcome == "reused" and outcome.target is not None:
        return f"native: would reopen {agent}:{outcome.target.native_id} (reused)"
    if outcome.outcome == "refused":
        return f"native: refused — {outcome.reason}; fallback would ask"
    return f"native: would convert to {agent} (new)"


def _report_native(plan: _Plan, outcome: NativeResume, *, absent: str | None) -> None:
    print("dry run — nothing launched")
    directory = outcome.launch.cwd if outcome.launch is not None else plan.cwd
    print(f"  directory: {directory}")
    print(f"  {_native_line(outcome, resume.agent_name(plan.target))}")
    for warning in outcome.warnings:
        print(f"  warning: {warning}")
    if outcome.launch is not None:
        argv = launchers.with_args(outcome.launch.argv, plan.launcher_args)
        print(f"  argv: {shlex.join(argv)}")
    elif plan.launcher_args:
        print(f"  launcher args: {shlex.join(plan.launcher_args)}")
    if outcome.outcome == "refused":
        print(f"  fallback argv: {shlex.join(plan.argv)}")
        print(f"  fallback would write: {plan.transcript}")
    if absent is not None:
        print(f"  note: {absent} is not installed — put it on PATH before resuming")


def _carry_out(plan: _Plan, text: str | None, runner: Runner) -> int:
    if plan.transcript is not None and text is not None:
        try:
            paths.ensure_handoffs_dir()
            atomic_write_text(plan.transcript, text)
        except OSError as error:
            return _fail(f"cannot write {plan.transcript}: {error}")
    return runner(plan.argv, plan.cwd)


def _fallback(plan: _Plan, runner: Runner) -> int:
    if not (_interactive() and _ask("Hand off a Markdown transcript instead?")):
        print("not resumed", file=sys.stderr)
        return 1
    try:
        text = _render(plan.thread)
    except _Abort as error:
        return _fail(str(error))
    return _carry_out(plan, text, runner)


@dataclass(frozen=True)
class _Seams:
    runner: Runner
    presence: Presence
    native: NativeResumer
    launch: Launch
    native_fork: NativeForker
    move_presence: Presence


def _leave_for_shell(cwd_file: Path, directory: str) -> None:
    try:
        shell.record_launch_dir(cwd_file, directory)
    except OSError as error:
        print(f"rl-resume: your shell will stay where it is: {error}", file=sys.stderr)


def _following(seams: _Seams, cwd_file: Path) -> _Seams:
    def runner(argv: Sequence[str], cwd: str) -> int:
        _leave_for_shell(cwd_file, cwd)
        return seams.runner(argv, cwd)

    def launch(request: RunRequest) -> None:
        _leave_for_shell(cwd_file, str(request.cwd))
        seams.launch(request)

    return replace(seams, runner=runner, launch=launch)


def _selected(thread: dict[str, Any]) -> SelectedSession:
    from ..portability.model import Identity  # noqa: PLC0415
    from ..portability.selection import SelectedSession  # noqa: PLC0415

    return SelectedSession(Identity(*registry.identity(thread)), "active", thread)


def _launch_published(
    args: argparse.Namespace,
    outcome: NativeResume,
    launch: Launch,
    *,
    what: str,
    kept: str,
    launcher_args: Sequence[str] = (),
) -> int:
    from ..portability.model import PreservationError  # noqa: PLC0415

    target, request = outcome.target, outcome.launch
    if target is None or request is None:
        return _fail(f"{what} produced nothing to launch")
    request = replace(request, argv=launchers.with_args(request.argv, launcher_args))
    for warning in outcome.warnings:
        print(f"rl-resume: {warning}", file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        launch(request)
    except (OSError, PreservationError) as error:
        return _fail(
            f"{error}; {kept} retained: {resume.agent_name(target.agent)}:{target.native_id}. "
            f"Resume with: {_resume_command(args, target)}"
        )
    return 0


def _progress(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _resume_command(args: argparse.Namespace, target: Identity) -> str:
    return shlex.join(
        (
            "rl",
            "resume",
            f"{target.agent}:{target.native_id}",
            "--registry",
            args.registry,
            "--operations",
            args.operations,
            "--verified",
            args.verified,
        )
    )


def _native(args: argparse.Namespace, plan: _Plan, absent: str | None, seams: _Seams) -> int:
    from ..portability.native_resume import ConversionFailure  # noqa: PLC0415

    agent = resume.agent_name(plan.target)
    if (
        not args.dry_run
        and _running(plan.thread, seams.presence)
        and not _ask(
            f"{resume.label(plan.thread)} is running right now — convert its current state anyway?"
        )
    ):
        print("not resumed", file=sys.stderr)
        return 0
    try:
        outcome = seams.native(
            _selected(plan.thread),
            plan.target,
            registry_path=Path(args.registry),
            operations_path=Path(args.operations),
            verified_path=Path(args.verified),
            dry_run=args.dry_run,
            allow_verify=_interactive(),
            confirm_unverified=_unverified_confirmer(),
            report=_progress,
            strict=args.strict,
        )
    except ConversionFailure as error:
        return _fail(str(error))
    if args.dry_run:
        _report_native(plan, outcome, absent=absent)
        return 0
    if outcome.outcome == "refused":
        print(f"native conversion to {agent} refused: {outcome.reason}", file=sys.stderr)
        return _fallback(plan, seams.runner)
    target = outcome.target
    if (
        outcome.outcome == "reused"
        and target is not None
        and _live(target.agent, target.native_id, seams.presence)
        and not _ask(f"{agent}:{target.native_id} is running right now — resume it anyway?")
    ):
        print("not resumed", file=sys.stderr)
        return 0
    return _launch_published(
        args,
        outcome,
        seams.launch,
        what=f"native conversion to {agent}",
        kept="target",
        launcher_args=plan.launcher_args,
    )


def _move_here(args: argparse.Namespace, plan: _Plan, absent: str | None, seams: _Seams) -> int:
    thread = plan.thread
    if args.dry_run:
        move = f"move: {relocation.planned_storage(thread, plan.cwd)}"
        _report(plan, absent=absent, header="dry run — nothing moved or launched", lines=[move])
        return 0
    refusal = _move_refusal(thread, seams.move_presence)
    if refusal is not None:
        return _fail(refusal)
    done = relocation.relocate(args.registry, registry.qualified_id(thread), plan.cwd)
    for note in done.notes:
        _progress(note)
    for message in (*done.warnings, *done.errors):
        print(f"rl-resume: {message}", file=sys.stderr)
    if not done.ok:
        return 1
    _progress(f"Moved {resume.label(thread)} to {done.where}")
    return _carry_out(plan, None, seams.runner)


def _fork_here_line(outcome: NativeResume, agent: str) -> str:
    if outcome.outcome == "would-verify":
        return f"fork: would self-verify {agent} {outcome.version}, then fork here"
    if outcome.outcome == "refused":
        return f"fork: refused — {outcome.reason}"
    return f"fork: would fork into a new {agent} session here"


def _report_fork_here(plan: _Plan, outcome: NativeResume, *, absent: str | None) -> None:
    print("dry run — nothing launched")
    print(f"  directory: {plan.cwd}")
    print(f"  {_fork_here_line(outcome, resume.agent_name(plan.target))}")
    if plan.name:
        print(f"  name: {plan.name}")
    for warning in outcome.warnings:
        print(f"  warning: {warning}")
    if absent is not None:
        print(f"  note: {absent} is not installed — put it on PATH before forking")


def _fork_here(args: argparse.Namespace, plan: _Plan, absent: str | None, seams: _Seams) -> int:
    from ..portability.native_resume import ConversionFailure  # noqa: PLC0415

    label = resume.label(plan.thread)
    if (
        not args.dry_run
        and not plan.confirmed
        and _running(plan.thread, seams.presence)
        and not _ask(f"{label} is running right now — fork its current state here anyway?")
    ):
        print("not forked", file=sys.stderr)
        return 0
    try:
        outcome = seams.native_fork(
            _selected(plan.thread),
            workspace=Path(plan.cwd),
            title=plan.name,
            registry_path=Path(args.registry),
            operations_path=Path(args.operations),
            verified_path=Path(args.verified),
            dry_run=args.dry_run,
            allow_verify=_interactive(),
            confirm_unverified=_unverified_confirmer(),
            report=_progress,
            strict=args.strict,
        )
    except ConversionFailure as error:
        return _fail(str(error))
    if args.dry_run:
        _report_fork_here(plan, outcome, absent=absent)
        return 0
    if outcome.outcome == "refused":
        return _fail(
            f"cannot fork {label} into {plan.cwd}: {outcome.reason} "
            "— open it where it is to fork it there"
        )
    return _launch_published(args, outcome, seams.launch, what=f"the fork of {label}", kept="fork")


def _place_here(args: argparse.Namespace, plan: _Plan, absent: str | None, seams: _Seams) -> int:
    if plan.action == "fork":
        return _fork_here(args, plan, absent, seams)
    return _move_here(args, plan, absent, seams)


def _resolve(
    args: argparse.Namespace,
    picker: Picker,
    refreshers: tuple[ScopedRefresher, Refresher],
    configured: Sequence[launchers.Launcher] = (),
) -> _Plan | None:
    forking = "--worktree" if args.worktree else "--fork" if args.fork else None
    if forking and (args.to or args.markdown):
        raise _Abort(
            f"{forking} forks in the original agent; it cannot be combined with --to or --markdown"
        )
    requested, launcher = _requested_target(args.to, configured)
    if args.last:
        _progress("Loading session registry…")
    reg = registry.load_registry(args.registry)
    if args.last and not reg.get("sourcesScannedAt"):
        _progress("No scan baseline yet; refresh will scan all session stores.")
    cwd = os.getcwd()
    pick = _choose(args, reg, cwd, picker, refreshers, requested)
    if pick is None:
        return None
    exclusions.check_record(pick.thread)
    if args.worktree or args.fork:
        action: SessionAction = "worktree" if args.worktree else "fork"
        pick = replace(pick, action=action, target=source_of(pick.thread))
    plan = _plan(pick, requested or pick.target or source_of(pick.thread), cwd)
    prompted = plan.transcript is not None or pick.digest is not None
    return _launched_with(plan, pick.launcher or launcher, prompted=prompted)


def _remember_worktree_fork(path: str, plan: _Plan, session_id: str, cwd: Path) -> None:
    now = datetime.now(UTC).isoformat()
    git = gitinfo.resolve_git_project(str(cwd))
    metadata = NormalizedSession(
        source=plan.target,
        session_id=session_id,
        source_ref=session_id,
        cwd=str(cwd),
        mtime=now,
        started_at=now,
        size_bytes=plan.thread.get("sizeBytes") or 0,
        message_count=plan.thread.get("messageCount") or 0,
        custom_title=f"{resume.label(plan.thread)} (worktree fork)",
        summary=None,
        last_prompt=plan.thread.get("lastPrompt"),
        file=None,
        git_project_key=git.key if git else None,
        git_project_label=git.label if git else None,
        git_root=git.root if git else None,
        git_remote=git.remote if git else None,
        git_clone_url=git.clone_url if git else None,
    )
    registry.mutate_registry(
        path, lambda reg: reg.update(registry.reconcile(reg, [metadata], now, partial=True))
    )


def _worktree(plan: _Plan, *, args: argparse.Namespace, runner: Runner, absent: bool) -> int:
    try:
        source = _launchable(plan.target)
        if source is None:
            raise worktrees.WorktreeError(f"{plan.target} cannot launch sessions")
        value = worktrees.plan(
            source,
            str(plan.thread["sessionId"]),
            Path(plan.cwd),
            plan.thread.get("file"),
            name=f"rl-{uuid4().hex[:12]}",
        )
        if args.dry_run:
            print("dry run — no worktree or session created")
            print(f"  owner: {value.owner}")
            print(f"  launch directory: {value.destination or value.cwd}")
            if value.source.name == "opencode":
                print("  API: worktree.create → session.fork → session.move → launch fork")
            else:
                print(f"  argv: {shlex.join(value.argv)}")
            if value.destination:
                print(
                    f"  Git: create {value.branch} at {value.commit}; local changes are not copied"
                )
            else:
                print("  naming, starting revision, setup and cleanup follow the harness settings")
            if absent:
                print(f"  note: {value.argv[0]} is not installed")
            return 0
        print(f"Preparing worktree with {value.owner}…", file=sys.stderr, flush=True)
        prepared = worktrees.prepare(value)
        argv, cwd = prepared.argv, prepared.cwd
        if prepared.session_id is not None:
            try:
                _remember_worktree_fork(args.registry, plan, prepared.session_id, cwd)
            except (OSError, ValueError) as exc:
                raise worktrees.WorktreeError(
                    f"Cannot register fork {prepared.session_id} in {cwd}: {exc}; worktree and fork are retained"
                ) from exc
        print(f"Worktree owner: {value.owner}", file=sys.stderr, flush=True)
        if value.destination:
            print(
                f"Persistent checkout: {cwd}; local changes were not copied",
                file=sys.stderr,
                flush=True,
            )
        try:
            return runner(argv, str(cwd))
        except OSError as exc:
            raise worktrees.WorktreeError(
                f"Launch failed in {cwd}: {exc}; any created worktree is retained"
            ) from exc
    except worktrees.WorktreeError as exc:
        return _fail(str(exc))
    except KeyboardInterrupt as exc:
        print(
            f"rl-resume: {str(exc) or 'cancelled; any created worktree is retained'}",
            file=sys.stderr,
        )
        return 130


def _dispatch(
    args: argparse.Namespace,
    plan: _Plan,
    seams: _Seams,
    *,
    absent: str | None,
    text: str | None,
    started: float,
) -> int:
    converting = plan.transcript is not None and not args.markdown
    if plan.placement == "here":
        return _place_here(args, plan, absent, seams)
    if plan.action == "worktree":
        return _worktree(plan, args=args, runner=seams.runner, absent=absent is not None)
    if converting:
        return _native(args, plan, absent, seams)
    if args.dry_run:
        _report(plan, absent=absent)
        return 0

    def _probe() -> frozenset[tuple[str, str]]:
        if args.last:
            _progress("Checking whether the session is already running…")
        return seams.presence()

    if not _permitted(plan, _probe):
        return 0
    if args.last:
        _progress(
            f"Launching {shlex.join(plan.argv)} (ringleader took {monotonic() - started:.1f}s)…"
        )
    return _carry_out(plan, text, seams.runner)


def cmd_resume(  # noqa: PLR0913 -- injection points the suite drives
    argv: list[str],
    *,
    runner: Runner | None = None,
    picker: Picker | None = None,
    which: Which | None = None,
    refresher: Refresher | None = None,
    scoper: ScopedRefresher | None = None,
    presence: Presence | None = None,
    native: NativeResumer | None = None,
    launch: Launch | None = None,
    native_fork: NativeForker | None = None,
    cwd_file: Path | None = None,
) -> int:
    args = _parser().parse_args(argv)
    cwd_file = cwd_file if cwd_file is not None else shell.take_cwd_file(os.environ)
    if args.last and args.query:
        return _fail(f"--last takes the most recent session, so it cannot also take '{args.query}'")
    if args.content and (args.last or not args.query.strip()):
        return _fail("--content searches transcripts for a query, so it needs one and no --last")
    started = monotonic()

    def _scan(registry_path: str, now_iso: str) -> tuple[dict[str, Any], str | None]:
        return refresh.auto_refresh(registry_path, now_iso, persist=not args.dry_run)

    def _scan_scope(
        registry_path: str, now_iso: str, cwd: str, scope: Scope
    ) -> tuple[dict[str, Any], bool]:
        root, recursive = resume.bounds(scope, cwd)
        return refresh.scoped_refresh(
            registry_path, now_iso, cwd=root, recursive=recursive, persist=not args.dry_run
        )

    configured, problems = resume.saved_launchers()
    for problem in problems:
        print(f"rl-resume: {problem}", file=sys.stderr)
    try:
        plan = _resolve(
            args,
            picker
            or partial(
                _run_picker,
                options=_PickerOptions(
                    persist=not args.dry_run,
                    action="worktree" if args.worktree else "fork" if args.fork else None,
                    shell_wrapped=cwd_file is not None,
                    launchers=configured,
                    content=args.content,
                ),
            ),
            (scoper or _scan_scope, refresher or _scan),
            configured,
        )
        if plan is None:
            return 0
        binary = plan.argv[0]
        absent = (which or shutil.which)(binary) is None
        if absent and not args.dry_run:
            raise _Abort(f"{binary} is not installed — put it on PATH first")
        converting = plan.transcript is not None and not args.markdown
        text = _render(plan.thread) if plan.transcript is not None and not converting else None
    except _Abort as error:
        return _fail(str(error))
    seams = _Seams(
        runner or exec_agent,
        presence or _live_session_ids,
        native or _native_resume,
        launch or _exec_request,
        native_fork or _native_fork,
        presence or _complete_live_session_ids,
    )
    if plan.placement == "follow" and not args.dry_run and cwd_file is not None:
        seams = _following(seams, cwd_file)
    missing = binary if absent else None
    return _dispatch(args, plan, seams, absent=missing, text=text, started=started)
