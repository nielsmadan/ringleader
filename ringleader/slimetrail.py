"""Search session transcripts by running the bundled slimetrail binary.

Ringleader speaks slimetrail's CLI JSON protocol, version 1. The index slimetrail keeps
under `$XDG_DATA_HOME/slimetrail` holds transcript text: ringleader stats its files to
report their size and never opens them.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, NamedTuple

from . import bundled, exclusions, overview, paths, presence, stateio
from .agents import SESSION_AGENTS, canonical_agent, display_agent
from .presence import Runner, RunResult

PROTOCOL = 1
TIMEOUT_SECONDS = 300
FORGET_BASE_SECONDS = 600
FORGET_SECONDS_PER_GB = 300
FORGET_UNSIZED_SECONDS = 3600
FORGET_CHECK_TIMEOUT_SECONDS = 30
VERSION_TIMEOUT_SECONDS = 10
MIN_EXCLUSIONS_VERSION = (0, 5, 0)
MIN_FORGET_CHECK_VERSION = (0, 7, 0)
_MIN_EXCLUSIONS_LABEL = ".".join(map(str, MIN_EXCLUSIONS_VERSION))
SEARCH_INDEX_NOT_CHECKED_REASONS = frozenset(
    {"not_cleared", "other_index_versions", "index_busy", "index_unavailable"}
)
AGENTS = SESSION_AGENTS
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_INFORMATIONAL = frozenset(
    {
        "search_coverage",
        "coverage_excluded",
        "coverage_mismatch",
        "siblings_scope",
        "coverage_rebuild_pending",
        "sessions_excluded",
    }
)
# from forget, index_clearing would mean the text is not gone yet
_SEARCH_INFORMATIONAL = _INFORMATIONAL | {"index_clearing"}
_COMPACT = frozenset({"search_coverage", "coverage_excluded"})
_SESSIONS_EXCLUDED_MESSAGE = "sessions on the exclusion list were left out"
_EXCLUSIONS_BUSY = (
    "excluded sessions could not be removed from the index because another slimetrail "
    "process is using it"
)
_EXCLUSIONS_BUSY_MESSAGE = (
    "slimetrail is waiting for another slimetrail process to finish before clearing "
    "excluded sessions from its index — try again in a moment"
)
_INDEX_PENDING_GRACE_SECONDS = 30.0
_PENDING_MAX_BYTES = 4096
_EXCLUDE_FILE_MODE = 0o600
_VERSION_CACHE_LIMIT = 16
_VERSION_LOCK = threading.Lock()
_VERIFIED_VERSIONS: dict[tuple[str, int, int, int, int], str] = {}

type Archived = Literal["include", "only", "exclude"]
type CwdScope = Literal["current", "subtree"]
type BinarySource = Literal["bundled", "path"]
type PathLookup = Callable[[str, str | None], str | None]
type Spawner = Callable[[list[str]], subprocess.Popen[bytes]]
type IndexState = Literal["absent", "present", "unreadable"]
type SearchIndexStatus = Literal["clear", "holds", "not_checked"]


@dataclass(frozen=True)
class BinaryChoice:
    path: Path
    source: BinarySource

    @property
    def source_label(self) -> str:
        return "bundled" if self.source == "bundled" else "PATH"


class SlimetrailUnavailable(RuntimeError):
    """The bundled binary is missing, unverified or unsupported on this platform."""


class SlimetrailNotStaged(SlimetrailUnavailable):
    """No binary was staged for this platform, as opposed to a staged one failing checks."""


class SlimetrailError(RuntimeError):
    """Slimetrail ran but produced no usable answer."""


class SlimetrailTimeout(SlimetrailError):
    pass


@dataclass(frozen=True)
class Within:
    cwd: str
    scope: CwdScope = "subtree"


@dataclass(frozen=True)
class SearchRequest:
    query: str
    agents: tuple[str, ...]
    archived: Archived = "include"
    regex: bool = False
    days: int | None = None
    within: Within | None = None
    limit: int = 50
    max_snippets: int = 3


@dataclass(frozen=True)
class Diagnostic:
    agent: str | None
    code: str
    message: str


class Snippet(NamedTuple):
    text: str
    location: int | None


@dataclass(frozen=True)
class Hit:
    agent: str
    id: str
    ref: str
    title: str | None
    cwd: str | None
    last_ts: str | None
    parent: tuple[str, str] | None
    archived: bool
    matches: int
    snippets: tuple[Snippet, ...]
    first_match_ts: str | None


@dataclass(frozen=True)
class SearchOutcome:
    hits: tuple[Hit, ...]
    incomplete: bool
    diagnostics: tuple[Diagnostic, ...] = ()
    limited: bool = False

    @property
    def problems(self) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.code not in _SEARCH_INFORMATIONAL)

    @property
    def compact(self) -> bool:
        return any(d.code in _COMPACT for d in self.diagnostics)

    @property
    def excluded(self) -> bool:
        return any(d.code == "sessions_excluded" for d in self.diagnostics)


@dataclass(frozen=True)
class ForgetOutcome:
    removed: int
    indexes_removed: int
    unrecognized_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchIndexCheck:
    status: SearchIndexStatus
    sessions: int | None
    reason: str | None = None


@dataclass(frozen=True)
class _Prepared:
    binary: Path
    excluded: exclusions.Exclusions
    exclude_file: Path | None
    ephemeral: bool = False


def _detached(argv: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


class KillableRunner:
    """Runs one command at a time, like `presence.subprocess_runner`, but `kill` ends it
    early from another thread; a killed run returns whatever the process had written.
    A killed runner stays killed: every later command ends at once."""

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._killed = False

    def __call__(self, argv: list[str]) -> RunResult:
        with self._lock:
            if self._killed:
                return RunResult(-signal.SIGKILL, "", "")
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        ) as process:
            with self._lock:
                self._process = process
                if self._killed:
                    process.kill()
            try:
                out, err = process.communicate(timeout=self._timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            finally:
                with self._lock:
                    self._process = None
        return RunResult(process.returncode, out, err)

    @property
    def killed(self) -> bool:
        return self._killed

    def kill(self) -> None:
        with self._lock:
            self._killed = True
            if self._process is not None:
                self._process.kill()


def staged_binary(
    vendor_dir: Path | None = None, system: str | None = None, machine: str | None = None
) -> Path:
    root = vendor_dir if vendor_dir is not None else bundled.vendor_root()
    try:
        return bundled.verified_artifact(root, bundled.artifact_dir(system, machine), "slimetrail")
    except bundled.ArtifactNotStaged as e:
        raise SlimetrailNotStaged(str(e)) from e
    except bundled.ArtifactUnavailable as e:
        raise SlimetrailUnavailable(str(e)) from e


def _which(name: str, path: str | None) -> str | None:
    return shutil.which(name, path=path)


def _absolute_path_entries(raw: str | None) -> str:
    if not raw:
        return ""
    return os.pathsep.join(
        entry for entry in raw.split(os.pathsep) if entry and os.path.isabs(entry)
    )


def resolve_binary(
    vendor_dir: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    which: PathLookup = _which,
    system: str | None = None,
    machine: str | None = None,
) -> BinaryChoice:
    """The slimetrail binary to use: the verified bundled copy first, else an
    absolute `slimetrail` on `PATH` when no copy is staged for this platform.
    A staged copy that fails verification never falls back."""
    try:
        return BinaryChoice(
            Path(os.path.abspath(staged_binary(vendor_dir, system, machine))), "bundled"
        )
    except SlimetrailNotStaged as staged_err:
        environ = os.environ if env is None else env
        search_path = _absolute_path_entries(environ.get("PATH"))
        found = which("slimetrail", search_path) if search_path else None
        if found and Path(found).is_absolute():
            return BinaryChoice(Path(found), "path")
        raise SlimetrailNotStaged(f"{staged_err}; none on PATH") from staged_err


def _agent_list(agents: Iterable[str]) -> str:
    return ",".join(display_agent(a) for a in agents)


def _argv(
    binary: Path | str,
    subcommand: str,
    args: Sequence[str],
    *,
    exclude_file: Path | None = None,
) -> list[str]:
    argv = [str(binary), subcommand, "--format", "json"]
    if exclude_file is not None:
        argv += ["--exclude-file", os.path.abspath(exclude_file)]
    return [*argv, *args]


def search_argv(
    binary: Path | str,
    request: SearchRequest,
    *,
    exclude_file: Path | None = None,
) -> list[str]:
    args = [
        "--ignore-case",
        "--scope",
        request.within.scope if request.within else "all",
        "--sort",
        "recent",
        "--max-results",
        str(request.limit),
        "--max-snippets",
        str(request.max_snippets),
        "--with-locations",
        "--archived",
        request.archived,
        "--agent",
        _agent_list(request.agents),
    ]
    if request.regex:
        args.append("--regex")
    if request.days is not None:
        args += ["--days", str(request.days)]
    if request.within:
        args += ["--cwd", request.within.cwd]
    return _argv(binary, "search", [*args, "--", request.query], exclude_file=exclude_file)


def index_argv(
    binary: Path | str,
    agents: Iterable[str],
    *,
    exclude_file: Path | None = None,
) -> list[str]:
    return _argv(binary, "index", ["--agent", _agent_list(agents)], exclude_file=exclude_file)


def forget_argv(binary: Path | str, *, exclude_file: Path) -> list[str]:
    return _argv(binary, "forget", (), exclude_file=exclude_file)


def forget_check_argv(binary: Path | str, *, exclude_file: Path) -> list[str]:
    return _argv(binary, "forget", ("--check",), exclude_file=exclude_file)


def antigravity_index_command(excluded: exclusions.Exclusions | None = None) -> str | None:
    if exclusions.has_consulted_registries():
        return None
    active = exclusions.current() if excluded is None else excluded
    if not active:
        return None
    exclude_file = paths.slimetrail_exclusions_path()
    try:
        stored = json.loads(exclude_file.read_text(encoding="utf-8"))
        expected = exclusions.expand_for_tool(exclusions.full_list(excluded=active))
    except (OSError, ValueError, exclusions.ExclusionError):
        return None
    if stored != expected:
        return None
    try:
        binary = resolve_binary().path
    except SlimetrailUnavailable:
        return None
    return shlex.join(index_argv(binary, ("antigravity",), exclude_file=exclude_file))


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _instant(value: object) -> str | None:
    text = _text(value)
    if text is None:
        return None
    try:
        overview.parse_instant(text)
    except ValueError:
        return None
    return text


def _classify_error(text: str) -> str | None:
    if _EXCLUSIONS_BUSY in text or text == _EXCLUSIONS_BUSY_MESSAGE:
        return _EXCLUSIONS_BUSY_MESSAGE
    if "invalid exclude file " in text.casefold():
        return "slimetrail rejected the exclusion list file"
    return None


def _sanitize_text(text: str, excluded: exclusions.Exclusions | None) -> str:
    if (classified := _classify_error(text)) is not None:
        return classified
    return excluded.redact(text) if excluded else text


def _diagnostic(raw: object, excluded: exclusions.Exclusions | None = None) -> Diagnostic | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("code"), str):
        return None
    code = raw["code"]
    if code == "sessions_excluded":
        return Diagnostic(None, code, _SESSIONS_EXCLUDED_MESSAGE)
    agent = _text(raw.get("agent"))
    message = _sanitize_text(str(raw.get("message") or ""), excluded)
    return Diagnostic(canonical_agent(agent) if agent else None, code, message)


def _location(value: object) -> int | None:
    return value if type(value) is int else None


def _parent(value: object) -> tuple[str, str] | None:
    agent, _, session_id = (_text(value) or "").partition(":")
    return (canonical_agent(agent), session_id) if agent and session_id else None


def _hit(raw: object) -> Hit | None:
    if not isinstance(raw, dict):
        return None
    agent, session_id, ref = (_text(raw.get(k)) for k in ("agent", "id", "ref"))
    snippets, matches = raw.get("snippets", []), raw.get("matches")
    if agent is None or session_id is None or ref is None or not isinstance(snippets, list):
        return None
    if type(matches) is not int or canonical_agent(agent) not in AGENTS:
        return None
    raw_locations = raw.get("snippet_locations")
    locations = raw_locations if isinstance(raw_locations, list) else []
    return Hit(
        agent=canonical_agent(agent),
        id=session_id,
        ref=ref,
        title=_text(raw.get("title")),
        cwd=_text(raw.get("cwd")),
        last_ts=_instant(raw.get("last_ts")),
        parent=_parent(raw.get("parent_ref")),
        archived=raw.get("archived") is True,
        matches=matches,
        snippets=tuple(
            Snippet(text, _location(locations[i]) if i < len(locations) else None)
            for i, text in enumerate(snippets)
            if isinstance(text, str)
        ),
        first_match_ts=_instant(raw.get("first_match_ts")),
    )


def _first_line(text: str) -> str | None:
    return next((line.strip() for line in text.splitlines() if line.strip()), None)


def _command_error(
    command: str,
    raw_detail: str,
    *,
    binary: Path | str | None,
    excluded: exclusions.Exclusions | None,
) -> SlimetrailError:
    detail = _sanitize_text(raw_detail, excluded)
    if detail == _EXCLUSIONS_BUSY_MESSAGE:
        return SlimetrailError(detail)
    where = f" ({binary})" if binary is not None else ""
    return SlimetrailError(f"slimetrail {command} failed: {detail}{where}")


def _error_from_run(
    command: str,
    result: RunResult,
    diagnostics: Sequence[Diagnostic],
    *,
    binary: Path | str | None,
    excluded: exclusions.Exclusions | None,
) -> SlimetrailError:
    fatal = next((d.message for d in diagnostics if d.code == "fatal" and d.message), None)
    raw_detail = fatal or _first_line(result.stderr) or f"exit {result.returncode}"
    return _command_error(command, raw_detail, binary=binary, excluded=excluded)


def _parse_envelope(
    command: str,
    result: RunResult,
    *,
    binary: Path | str | None,
    excluded: exclusions.Exclusions | None,
) -> tuple[dict[str, Any], tuple[Diagnostic, ...]]:
    payload = presence.load_json_object(result.stdout)
    if payload is None:
        raw_detail = _first_line(result.stderr) or f"exit {result.returncode}, no output"
        raise _command_error(command, raw_detail, binary=binary, excluded=excluded)
    proto = payload.get("version")
    if type(proto) is not int or proto != PROTOCOL:
        target = f"slimetrail ({binary})" if binary is not None else "slimetrail"
        raise SlimetrailError(
            f"{target} speaks protocol {proto}, ringleader speaks protocol {PROTOCOL}"
        )
    raw_diagnostics = payload.get("diagnostics")
    diagnostics = tuple(
        d
        for raw in (raw_diagnostics if isinstance(raw_diagnostics, list) else [])
        if (d := _diagnostic(raw, excluded)) is not None
    )
    return payload, diagnostics


def parse_search(
    result: RunResult,
    *,
    limit: int,
    binary: Path | str | None = None,
    excluded: exclusions.Exclusions | None = None,
) -> SearchOutcome:
    payload, diagnostics = _parse_envelope("search", result, binary=binary, excluded=excluded)
    data = payload.get("data")
    results = data.get("results") if isinstance(data, dict) else None
    if result.returncode not in (0, 1) or not isinstance(results, list):
        raise _error_from_run("search", result, diagnostics, binary=binary, excluded=excluded)
    hits = tuple(h for h in map(_hit, results) if h is not None)
    skipped = len(results) - len(hits)
    if skipped:
        diagnostics += (
            Diagnostic(None, "malformed_hit", f"skipped {skipped} unreadable search hit(s)"),
        )
    incomplete = payload.get("incomplete") is True or result.returncode == 1 or bool(skipped)
    # slimetrail stopped at the limit, so older matches may exist
    outcome = SearchOutcome(hits, incomplete, diagnostics, limited=len(results) >= limit)
    return _filter_excluded_hits(outcome, excluded) if excluded else outcome


def parse_forget(
    result: RunResult,
    *,
    binary: Path | str | None = None,
    excluded: exclusions.Exclusions | None = None,
) -> ForgetOutcome:
    payload, diagnostics = _parse_envelope("forget", result, binary=binary, excluded=excluded)
    data = payload.get("data")
    problems = [d for d in diagnostics if d.code not in _INFORMATIONAL]
    if (
        result.returncode != 0
        or payload.get("incomplete") is True
        or problems
        or not isinstance(data, dict)
    ):
        if problems and not any(d.code == "fatal" for d in problems):
            raw = problems[0].message or problems[0].code
            raise _command_error("forget", raw, binary=binary, excluded=excluded)
        raise _error_from_run("forget", result, diagnostics, binary=binary, excluded=excluded)
    removed = data.get("removed")
    indexes_removed = data.get("indexes_removed")
    raw_unrecognized = data.get("unrecognized_files")
    if type(removed) is not int or type(indexes_removed) is not int:
        raise _error_from_run("forget", result, diagnostics, binary=binary, excluded=excluded)
    if raw_unrecognized is not None and (
        not isinstance(raw_unrecognized, list)
        or not all(isinstance(item, str) for item in raw_unrecognized)
    ):
        raise _command_error(
            "forget",
            "unreadable unrecognized_files in slimetrail output",
            binary=binary,
            excluded=excluded,
        )
    unrecognized = tuple(_sanitize_text(item, excluded) for item in (raw_unrecognized or []))
    return ForgetOutcome(
        removed=removed,
        indexes_removed=indexes_removed,
        unrecognized_files=unrecognized,
    )


def _is_unsupported_check_flag(stderr: str) -> bool:
    folded = stderr.casefold()
    return "--check" in folded and any(
        hint in folded for hint in ("unexpected argument", "unrecognized", "unknown")
    )


_EXIT_USAGE = 2


def _parse_forget_check_data(data: dict[str, Any]) -> SearchIndexCheck:
    status = data.get("status")
    sessions = data.get("sessions")
    reason = data.get("reason")
    if status == "clear" and type(sessions) is int and sessions == 0 and reason is None:
        return SearchIndexCheck("clear", 0)
    if status == "holds" and type(sessions) is int and sessions >= 1 and reason is None:
        return SearchIndexCheck("holds", sessions)
    if (
        status == "not_checked"
        and sessions is None
        and isinstance(reason, str)
        and reason in SEARCH_INDEX_NOT_CHECKED_REASONS
    ):
        return SearchIndexCheck("not_checked", None, reason)
    return SearchIndexCheck("not_checked", None, "unreadable_output")


def parse_forget_check(result: RunResult) -> SearchIndexCheck:
    if result.returncode == _EXIT_USAGE and _is_unsupported_check_flag(result.stderr):
        return SearchIndexCheck("not_checked", None, "unsupported_slimetrail")
    if result.returncode != 0:
        return SearchIndexCheck("not_checked", None, "unreadable_output")
    payload = presence.load_json_object(result.stdout)
    if payload is None:
        return SearchIndexCheck("not_checked", None, "unreadable_output")
    proto = payload.get("version")
    data = payload.get("data")
    if (
        type(proto) is not int
        or proto != PROTOCOL
        or payload.get("incomplete") is True
        or not isinstance(data, dict)
    ):
        return SearchIndexCheck("not_checked", None, "unreadable_output")
    return _parse_forget_check_data(data)


def _version_at_least(reported: str | None, minimum: tuple[int, int, int]) -> bool:
    if reported is None:
        return False
    match = _SEMVER.match(reported.strip())
    if match is None:
        return False
    parsed = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    prerelease = match.group(4)
    if parsed > minimum:
        return True
    return parsed == minimum and prerelease is None


def supports_exclusions(reported: str | None) -> bool:
    return _version_at_least(reported, MIN_EXCLUSIONS_VERSION)


def supports_forget_check(reported: str | None) -> bool:
    return _version_at_least(reported, MIN_FORGET_CHECK_VERSION)


def _binary_stamp(binary: Path) -> tuple[str, int, int, int, int] | None:
    try:
        resolved = os.path.realpath(binary)
        st = os.stat(resolved)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (resolved, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def require_exclusions_version(binary: Path, runner: Runner | None = None) -> None:
    stamp = _binary_stamp(binary)
    can_cache = stamp is not None and (runner is None or isinstance(runner, KillableRunner))
    if can_cache and stamp is not None:
        with _VERSION_LOCK:
            if stamp in _VERIFIED_VERSIONS:
                return
    reported = version(binary, runner)
    if supports_exclusions(reported):
        assert reported is not None
        if can_cache and stamp is not None:
            with _VERSION_LOCK:
                if len(_VERIFIED_VERSIONS) >= _VERSION_CACHE_LIMIT:
                    _VERIFIED_VERSIONS.clear()
                _VERIFIED_VERSIONS[stamp] = reported
        return
    if reported:
        raise SlimetrailUnavailable(
            f"slimetrail {reported} at {binary} does not support exclusion lists "
            f"(needs {_MIN_EXCLUSIONS_LABEL} or newer); upgrade slimetrail or reinstall ringleader"
        )
    raise SlimetrailUnavailable(
        f"cannot verify slimetrail version at {binary} "
        f"(needs {_MIN_EXCLUSIONS_LABEL} or newer to use the exclusion list); "
        "upgrade slimetrail or reinstall ringleader"
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_pending_entries() -> list[dict[str, Any]]:
    marker = paths.slimetrail_pending_index_path()
    try:
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        raw = os.read(fd, _PENDING_MAX_BYTES + 1)
    except OSError:
        return []
    finally:
        os.close(fd)
    if len(raw) > _PENDING_MAX_BYTES:
        return []
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        return []
    return [entry for entry in raw_entries if isinstance(entry, dict)]


def _entry_active(entry: Mapping[str, Any], current_time: float) -> bool:
    pid, started = entry.get("pid"), entry.get("started")
    if (
        type(pid) is not int
        or pid <= 0
        or isinstance(started, bool)
        or not isinstance(started, (int, float))
    ):
        return False
    age = current_time - float(started)
    return 0.0 <= age < _INDEX_PENDING_GRACE_SECONDS and _pid_alive(pid)


def _write_pending_entries(entries: Sequence[Mapping[str, Any]]) -> None:
    marker = paths.slimetrail_pending_index_path()
    if not entries:
        with contextlib.suppress(OSError):
            marker.unlink()
        return
    with contextlib.suppress(OSError):
        paths.ensure_state_dir()
        stateio.atomic_write_text(marker, json.dumps({"entries": list(entries)}), mode=0o600)


def _is_ephemeral_exclude_file(raw_path: str) -> bool:
    candidate = Path(raw_path)
    state = os.path.abspath(paths.state_dir())
    return (
        os.path.abspath(candidate.parent) == state
        and candidate.name.startswith("slimetrail-exclusions-")
        and candidate.name.endswith(".json")
    )


def _prune_pending_entries(
    entries: Sequence[dict[str, Any]],
    current_time: float,
    *,
    drop_pid: int | None = None,
) -> list[dict[str, Any]]:
    live: list[dict[str, Any]] = []
    expired_ephemeral: set[str] = set()
    for entry in entries:
        entry_path = entry.get("path")
        if entry.get("pid") != drop_pid and _entry_active(entry, current_time):
            live.append(entry)
        elif isinstance(entry_path, str) and _is_ephemeral_exclude_file(entry_path):
            expired_ephemeral.add(entry_path)
    live_paths = {e.get("path") for e in live if isinstance(e.get("path"), str)}
    for stale_path in expired_ephemeral - live_paths:
        with contextlib.suppress(OSError):
            Path(stale_path).unlink()
    return live


def _record_pending_index(
    pid: int | None,
    *,
    path: Path | None = None,
    now: float | None = None,
) -> None:
    if type(pid) is not int or pid <= 0:
        return
    current_time = time.time() if now is None else now
    target = str(os.path.abspath(path or paths.slimetrail_exclusions_path()))
    active = _prune_pending_entries(_read_pending_entries(), current_time)
    active.append({"pid": pid, "started": current_time, "path": target})
    _write_pending_entries(active)


def _clear_pending_index(pid: int | None, *, now: float | None = None) -> None:
    if type(pid) is not int or pid <= 0:
        return
    current_time = time.time() if now is None else now
    remaining = _prune_pending_entries(_read_pending_entries(), current_time, drop_pid=pid)
    _write_pending_entries(remaining)


def cleanup_exclude_file(
    *,
    now: float | None = None,
    excluded: exclusions.Exclusions | None = None,
) -> bool:
    """Remove the stale materialized exclusion file once no exclusion list is active,
    unless a recently started detached index build may not have read it yet."""
    current_time = time.time() if now is None else now
    live = _prune_pending_entries(_read_pending_entries(), current_time)
    _write_pending_entries(live)
    active_list = exclusions.current() if excluded is None else excluded
    if active_list:
        return False
    shared = os.path.abspath(paths.slimetrail_exclusions_path())
    live_paths = {e.get("path") for e in live if isinstance(e.get("path"), str)}
    if shared in live_paths:
        return False
    removed = False
    with contextlib.suppress(OSError):
        paths.slimetrail_exclusions_path().unlink()
        removed = True
    return removed


def _verify_exclude_file(path: Path) -> Path:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError as e:
        raise SlimetrailUnavailable(f"slimetrail exclusion list missing at {path}: {e}") from e
    if not stat.S_ISREG(st.st_mode):
        raise SlimetrailUnavailable(f"slimetrail exclusion list at {path} is not a regular file")
    if stat.S_IMODE(st.st_mode) != _EXCLUDE_FILE_MODE:
        raise SlimetrailUnavailable(f"slimetrail exclusion list at {path} does not have mode 0600")
    return path


def _ephemeral_exclude_path() -> Path:
    return paths.state_dir() / f"slimetrail-exclusions-{os.getpid()}-{secrets.token_hex(6)}.json"


def prepare_exclude_file(
    excluded: exclusions.Exclusions,
    *,
    target: Path | None = None,
) -> Path:
    if not excluded:
        raise SlimetrailUnavailable("cannot write an empty slimetrail exclusion list")
    destination = paths.slimetrail_exclusions_path() if target is None else target
    payload = exclusions.expand_for_tool(exclusions.full_list(excluded=excluded))
    try:
        paths.ensure_state_dir()
        stateio.atomic_write_text(destination, json.dumps(payload), mode=0o600)
    except OSError as e:
        raise SlimetrailUnavailable(
            f"could not write slimetrail exclusion list at {destination}: {e}"
        ) from e
    return destination


def _prepare_call(
    binary: Path | None,
    *,
    runner: Runner | None = None,
    cleanup_when_empty: bool = False,
    excluded: exclusions.Exclusions | None = None,
) -> _Prepared:
    active = exclusions.current() if excluded is None else excluded
    if not active and cleanup_when_empty:
        cleanup_exclude_file(excluded=active)
    executable = binary if binary is not None else resolve_binary().path
    if not active:
        return _Prepared(executable, active, None)
    require_exclusions_version(executable, runner=runner)
    ephemeral = exclusions.has_consulted_registries()
    target = _ephemeral_exclude_path() if ephemeral else None
    written = (
        prepare_exclude_file(active)
        if target is None
        else prepare_exclude_file(active, target=target)
    )
    exclude_file = _verify_exclude_file(written)
    return _Prepared(executable, active, exclude_file, ephemeral=ephemeral)


def _norm_session(agent: str, sid: str) -> tuple[str, str]:
    return canonical_agent(agent), unicodedata.normalize("NFC", sid).casefold()


def _filter_excluded_hits(outcome: SearchOutcome, excluded: exclusions.Exclusions) -> SearchOutcome:
    if not excluded:
        return outcome
    parents = {
        _norm_session(hit.agent, hit.id): (
            _norm_session(*hit.parent) if hit.parent is not None else None
        )
        for hit in outcome.hits
    }

    def covered(hit: Hit) -> bool:
        seen: set[tuple[str, str]] = set()
        current: tuple[str, str] | None = _norm_session(hit.agent, hit.id)
        while current is not None and current not in seen:
            seen.add(current)
            if excluded.covers_session(*current):
                return True
            current = parents.get(current)
        return False

    kept = tuple(hit for hit in outcome.hits if not covered(hit))
    if len(kept) == len(outcome.hits):
        return outcome
    diagnostics = (
        outcome.diagnostics
        if outcome.excluded
        else (
            *outcome.diagnostics,
            Diagnostic(None, "sessions_excluded", _SESSIONS_EXCLUDED_MESSAGE),
        )
    )
    return replace(outcome, hits=kept, diagnostics=diagnostics)


def _run_command(
    command: str,
    binary: Path,
    argv: list[str],
    *,
    timeout: int,
    runner: Runner | None,
) -> RunResult:
    run = runner if runner is not None else presence.subprocess_runner(timeout)
    try:
        return run(argv)
    except subprocess.TimeoutExpired as e:
        raise SlimetrailTimeout(f"slimetrail {command} timed out after {timeout}s") from e
    except OSError as e:
        raise SlimetrailUnavailable(f"could not run {binary}: {e}") from e


def index_dir() -> Path:
    return paths.data_home() / "slimetrail"


def search(
    request: SearchRequest,
    *,
    binary: Path | None = None,
    runner: Runner | None = None,
) -> SearchOutcome:
    prepared = _prepare_call(binary, runner=runner, cleanup_when_empty=True)
    argv = search_argv(prepared.binary, request, exclude_file=prepared.exclude_file)
    try:
        result = _run_command(
            "search", prepared.binary, argv, timeout=TIMEOUT_SECONDS, runner=runner
        )
    finally:
        if prepared.ephemeral and prepared.exclude_file is not None:
            with contextlib.suppress(OSError):
                prepared.exclude_file.unlink()
    return parse_search(
        result, limit=request.limit, binary=prepared.binary, excluded=prepared.excluded
    )


def start_index(
    agents: Sequence[str],
    *,
    binary: Path | None = None,
    spawn: Spawner | None = None,
    runner: Runner | None = None,
    settle: float = 0.5,
) -> None:
    """Build the index in a detached process: a search killed by its timeout never gets
    to schedule slimetrail's own background update, so the next one would be as slow.
    Waits `settle` seconds so a build that fails at once is reported, not promised."""
    prepared = _prepare_call(binary, runner=runner)
    argv = index_argv(prepared.binary, agents, exclude_file=prepared.exclude_file)
    try:
        process = (spawn or _detached)(argv)
    except OSError as e:
        if prepared.ephemeral and prepared.exclude_file is not None:
            with contextlib.suppress(OSError):
                prepared.exclude_file.unlink()
        raise SlimetrailUnavailable(f"could not run {prepared.binary}: {e}") from e
    pid = getattr(process, "pid", None)
    if prepared.exclude_file is not None:
        _record_pending_index(pid, path=prepared.exclude_file)
    deadline = time.monotonic() + settle
    while (code := process.poll()) is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if code is not None and prepared.exclude_file is not None:
        _clear_pending_index(pid)
        if prepared.ephemeral:
            with contextlib.suppress(OSError):
                prepared.exclude_file.unlink()
    if code:
        raise SlimetrailUnavailable(f"slimetrail index exited with status {code}")


def forget_timeout(size: int | None) -> int:
    """Seconds a scrub may take. It can rewrite a large index (and older slimetrail versions
    start over if killed), so the limit only ends a hung process."""
    if size is None:
        return FORGET_UNSIZED_SECONDS
    return FORGET_BASE_SECONDS + math.ceil(size / 1e9 * FORGET_SECONDS_PER_GB)


def forget(
    *,
    binary: Path | None = None,
    runner: Runner | None = None,
    excluded: exclusions.Exclusions | None = None,
) -> ForgetOutcome | None:
    """Remove excluded sessions from slimetrail's search index and queued refresh jobs."""
    active = exclusions.current() if excluded is None else excluded
    if not active:
        cleanup_exclude_file(excluded=active)
        return None
    prepared = _prepare_call(binary, runner=runner, excluded=active)
    assert prepared.exclude_file is not None
    argv = forget_argv(prepared.binary, exclude_file=prepared.exclude_file)
    try:
        result = _run_command(
            "forget",
            prepared.binary,
            argv,
            timeout=forget_timeout(index_bytes(index_dir())),
            runner=runner,
        )
    except SlimetrailTimeout as e:
        if prepared.ephemeral:
            raise
        raise SlimetrailTimeout(f"{e}; finish it without a time limit: {shlex.join(argv)}") from e
    finally:
        if prepared.ephemeral:
            with contextlib.suppress(OSError):
                prepared.exclude_file.unlink()
    return parse_forget(result, binary=prepared.binary, excluded=prepared.excluded)


def check_forget(
    *,
    binary: Path | None = None,
    runner: Runner | None = None,
    excluded: exclusions.Exclusions | None = None,
) -> SearchIndexCheck:
    active = exclusions.current() if excluded is None else excluded
    if not active:
        return SearchIndexCheck("not_checked", None, "no_exclusions")
    try:
        executable = binary if binary is not None else resolve_binary().path
    except SlimetrailUnavailable:
        return SearchIndexCheck("not_checked", None, "slimetrail_unavailable")
    reported = version(executable, runner)
    if reported is None:
        return SearchIndexCheck("not_checked", None, "slimetrail_unavailable")
    if not supports_forget_check(reported):
        return SearchIndexCheck("not_checked", None, "unsupported_slimetrail")
    payload = exclusions.expand_for_tool(exclusions.full_list(excluded=active))
    try:
        with tempfile.TemporaryDirectory(prefix="ringleader-exclusions-") as tmpdir:
            exclude_file = Path(tmpdir) / "exclusions.json"
            stateio.atomic_write_text(exclude_file, json.dumps(payload), mode=_EXCLUDE_FILE_MODE)
            argv = forget_check_argv(executable, exclude_file=exclude_file)
            result = _run_command(
                "forget",
                executable,
                argv,
                timeout=FORGET_CHECK_TIMEOUT_SECONDS,
                runner=runner,
            )
    except SlimetrailTimeout:
        return SearchIndexCheck("not_checked", None, "timeout")
    except (SlimetrailUnavailable, OSError):
        return SearchIndexCheck("not_checked", None, "slimetrail_unavailable")
    return parse_forget_check(result)


def after_timeout(
    error: SlimetrailTimeout, agents: Sequence[str], start: Callable[[Sequence[str]], None]
) -> str:
    """What to tell someone whose search timed out, once the index build is started."""
    try:
        start(agents)
    except (SlimetrailUnavailable, exclusions.ExclusionError) as unavailable:
        return f"{error}; {unavailable}"
    return (
        f"{error}; slimetrail is now updating its index in the background — search again "
        "once it has finished (`rl doctor` shows its size)"
    )


def version(binary: Path, runner: Runner | None = None) -> str | None:
    run = runner if runner is not None else presence.subprocess_runner(VERSION_TIMEOUT_SECONDS)
    try:
        result = run([str(binary), "--version"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = _first_line(result.stdout) if result.returncode == 0 else None
    return line.removeprefix("slimetrail ").strip() if line else None


def searchable(agents: Iterable[str]) -> tuple[str, ...]:
    """The given agents slimetrail can read, in its order and ringleader's names."""
    wanted = set(agents)
    return tuple(a for a in AGENTS if a in wanted)


def index_state(directory: Path) -> IndexState:
    try:
        mode = os.stat(directory).st_mode
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unreadable"
    return "present" if stat.S_ISDIR(mode) else "unreadable"


def index_absent() -> bool:
    return index_state(index_dir()) == "absent"


def index_bytes(directory: Path) -> int | None:
    """What slimetrail's index takes on disk, from file sizes alone: the files hold
    transcript text, so they are never opened. None when a directory cannot be listed."""
    total = 0
    unlisted: list[OSError] = []
    for parent, _, files in os.walk(directory, onerror=unlisted.append):
        for name in files:
            try:
                total += os.stat(os.path.join(parent, name), follow_symlinks=False).st_size
            except FileNotFoundError:
                continue
            except OSError:
                return None
    return None if unlisted else total


def _index_row(directory: Path) -> dict[str, Any]:
    state = index_state(directory)
    if state == "absent":
        return presence.doctor_row(
            "search index", "ok", f"not built yet ({directory}); the first content search starts it"
        )
    size = index_bytes(directory) if state == "present" else None
    if size is None:
        return presence.doctor_row("search index", "warn", f"cannot read {directory}")
    return presence.doctor_row("search index", "ok", f"{overview.human_size(size)} at {directory}")


def search_rows(
    vendor_dir: Path | None = None,
    runner: Runner | None = None,
    *,
    index: Path | None = None,
    system: str | None = None,
    machine: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """`rl doctor`'s search section. A missing binary is a warning, since only
    `rl session search --content` needs it; a staged one that fails its checks is an error."""
    try:
        choice = resolve_binary(vendor_dir, env=env, system=system, machine=machine)
    except SlimetrailNotStaged as e:
        return [presence.doctor_row("slimetrail", "warn", str(e))]
    except SlimetrailUnavailable as e:
        return [presence.doctor_row("slimetrail", "error", str(e))]
    reported = version(choice.path, runner)
    if not reported:
        binary_row = presence.doctor_row(
            "slimetrail", "error", f"{choice.path} ({choice.source_label}) did not report a version"
        )
    elif not supports_exclusions(reported):
        try:
            has_exclusions = bool(exclusions.current())
        except exclusions.ExclusionError:
            has_exclusions = True
        if has_exclusions:
            binary_row = presence.doctor_row(
                "slimetrail",
                "warn",
                f"{reported} at {choice.path} ({choice.source_label}) — needs {_MIN_EXCLUSIONS_LABEL} or newer for the exclusion list",
            )
        else:
            binary_row = presence.doctor_row(
                "slimetrail", "ok", f"{reported} at {choice.path} ({choice.source_label})"
            )
    else:
        binary_row = presence.doctor_row(
            "slimetrail", "ok", f"{reported} at {choice.path} ({choice.source_label})"
        )
    return [binary_row, _index_row(index if index is not None else index_dir())]
