"""Search session transcripts by running the bundled slimetrail binary.

Ringleader speaks slimetrail's CLI JSON protocol, version 1. The index slimetrail keeps
under `$XDG_DATA_HOME/slimetrail` holds transcript text: ringleader stats its files to
report their size and never opens them.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple

from . import bundled, exclusions, overview, paths, presence
from .agents import SESSION_AGENTS, canonical_agent, display_agent
from .presence import Runner, RunResult

PROTOCOL = 1
TIMEOUT_SECONDS = 300
VERSION_TIMEOUT_SECONDS = 10
AGENTS = SESSION_AGENTS
_INFORMATIONAL = frozenset(
    {
        "search_coverage",
        "coverage_excluded",
        "coverage_mismatch",
        "siblings_scope",
        "coverage_rebuild_pending",
    }
)
_COMPACT = frozenset({"search_coverage", "coverage_excluded"})

type Archived = Literal["include", "only", "exclude"]
type CwdScope = Literal["current", "subtree"]
type BinarySource = Literal["bundled", "path"]
type PathLookup = Callable[[str, str | None], str | None]
type Spawner = Callable[[list[str]], subprocess.Popen[bytes]]
type IndexState = Literal["absent", "present", "unreadable"]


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
        return tuple(d for d in self.diagnostics if d.code not in _INFORMATIONAL)

    @property
    def compact(self) -> bool:
        return any(d.code in _COMPACT for d in self.diagnostics)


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


def search_argv(binary: Path, request: SearchRequest) -> list[str]:
    argv = [
        str(binary),
        "search",
        "--format",
        "json",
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
        argv.append("--regex")
    if request.days is not None:
        argv += ["--days", str(request.days)]
    if request.within:
        argv += ["--cwd", request.within.cwd]
    return [*argv, "--", request.query]


def index_argv(binary: Path, agents: Iterable[str]) -> list[str]:
    return [str(binary), "index", "--format", "json", "--agent", _agent_list(agents)]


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


def _diagnostic(raw: object) -> Diagnostic | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("code"), str):
        return None
    agent = _text(raw.get("agent"))
    return Diagnostic(
        canonical_agent(agent) if agent else None, raw["code"], str(raw.get("message") or "")
    )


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


def parse_search(
    result: RunResult, *, limit: int, binary: Path | str | None = None
) -> SearchOutcome:
    payload = presence.load_json_object(result.stdout)
    where = f" ({binary})" if binary is not None else ""
    if payload is None:
        detail = _first_line(result.stderr) or f"exit {result.returncode}, no output"
        raise SlimetrailError(f"slimetrail search failed: {detail}{where}")
    version = payload.get("version")
    if type(version) is not int or version != PROTOCOL:
        target = f"slimetrail ({binary})" if binary is not None else "slimetrail"
        raise SlimetrailError(
            f"{target} speaks protocol {version}, ringleader speaks protocol {PROTOCOL}"
        )
    raw_diagnostics = payload.get("diagnostics")
    diagnostics = tuple(
        d
        for d in map(_diagnostic, raw_diagnostics if isinstance(raw_diagnostics, list) else [])
        if d is not None
    )
    data = payload.get("data")
    results = data.get("results") if isinstance(data, dict) else None
    if result.returncode not in (0, 1) or not isinstance(results, list):
        fatal = next((d.message for d in diagnostics if d.code == "fatal" and d.message), None)
        detail = fatal or _first_line(result.stderr) or f"exit {result.returncode}"
        raise SlimetrailError(f"slimetrail search failed: {detail}{where}")
    hits = tuple(h for h in map(_hit, results) if h is not None)
    skipped = len(results) - len(hits)
    if skipped:
        diagnostics += (
            Diagnostic(None, "malformed_hit", f"skipped {skipped} unreadable search hit(s)"),
        )
    incomplete = payload.get("incomplete") is True or result.returncode == 1 or bool(skipped)
    # slimetrail stopped at the limit, so older matches may exist
    return SearchOutcome(hits, incomplete, diagnostics, limited=len(results) >= limit)


def refuse_with_exclusions() -> None:
    if reason := exclusions.whole_store_refusal("transcript search", "slimetrail"):
        raise SlimetrailUnavailable(reason)


def index_dir() -> Path:
    return paths.data_home() / "slimetrail"


def search(
    request: SearchRequest,
    *,
    binary: Path | None = None,
    runner: Runner | None = None,
) -> SearchOutcome:
    refuse_with_exclusions()
    executable = binary if binary is not None else resolve_binary().path
    run = runner if runner is not None else presence.subprocess_runner(TIMEOUT_SECONDS)
    try:
        result = run(search_argv(executable, request))
    except subprocess.TimeoutExpired as e:
        raise SlimetrailTimeout(f"slimetrail search timed out after {TIMEOUT_SECONDS}s") from e
    except OSError as e:
        raise SlimetrailUnavailable(f"could not run {executable}: {e}") from e
    return parse_search(result, limit=request.limit, binary=executable)


def start_index(
    agents: Sequence[str],
    *,
    binary: Path | None = None,
    spawn: Spawner | None = None,
    settle: float = 0.5,
) -> None:
    """Build the index in a detached process: a search killed by its timeout never gets
    to schedule slimetrail's own background update, so the next one would be as slow.
    Waits `settle` seconds so a build that fails at once is reported, not promised."""
    refuse_with_exclusions()
    executable = binary if binary is not None else resolve_binary().path
    try:
        process = (spawn or _detached)(index_argv(executable, agents))
    except OSError as e:
        raise SlimetrailUnavailable(f"could not run {executable}: {e}") from e
    deadline = time.monotonic() + settle
    while (code := process.poll()) is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if code:
        raise SlimetrailUnavailable(f"slimetrail index exited with status {code}")


def after_timeout(
    error: SlimetrailTimeout, agents: Sequence[str], start: Callable[[Sequence[str]], None]
) -> str:
    """What to tell someone whose search timed out, once the index build is started."""
    try:
        start(agents)
    except SlimetrailUnavailable as unavailable:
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
    binary_row = (
        presence.doctor_row(
            "slimetrail", "ok", f"{reported} at {choice.path} ({choice.source_label})"
        )
        if reported
        else presence.doctor_row(
            "slimetrail", "error", f"{choice.path} ({choice.source_label}) did not report a version"
        )
    )
    return [binary_row, _index_row(index if index is not None else index_dir())]
