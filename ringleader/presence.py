"""Read which agent sessions are live right now, by asking hooklinesinker.

Everything here goes through the `hooklinesinker` CLI. Its state lives under
`$XDG_STATE_HOME/hooklinesinker` and stays private to it: ringleader never opens
those files, so the protocol below is the whole contract.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import bundled
from .devin_db import default_devin_db
from .generated import TOOL, GeneratedFiles
from .paths import cursor_dir

PROTOCOL = 1
TIMEOUT_SECONDS = 2
CONSUMER = "ringleader"
SETUP_COMMAND = "rl data presence install"
BINARY_ENV = "RINGLEADER_HOOKLINESINKER"
AGENTS = ("claude", "codex", "opencode", "pi", "droid", "qwen", "kimi", "cursor", "devin")


class PresenceUnavailable(RuntimeError):
    """Hooklinesinker cannot answer. Never degrade this to "nothing is running"."""


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[[list[str]], RunResult]


def subprocess_runner(timeout: float) -> Runner:
    def run(cmd: list[str]) -> RunResult:
        out = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
        )
        return RunResult(out.returncode, out.stdout, out.stderr)

    return run


@dataclass(frozen=True)
class PresenceSession:
    agent: str
    session_id: str
    running: bool
    cwd: str | None = None
    binding_id: str | None = None


@dataclass(frozen=True)
class PresenceResult:
    sessions: tuple[PresenceSession, ...] = ()
    problems: tuple[str, ...] = ()
    available: bool = True


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    checks: tuple[DoctorCheck, ...] = ()
    exit_code: int = 0
    problems: tuple[str, ...] = ()
    available: bool = True
    installed: bool = True
    version: str | None = None


@dataclass(frozen=True)
class ConsumerList:
    names: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    available: bool = True


@dataclass(frozen=True)
class BinaryInfo:
    version: str
    protocol: int


@dataclass(frozen=True)
class HookOutcome:
    agent: str
    ok: bool
    detail: str
    changed: bool = False


@dataclass(frozen=True)
class HookStatus:
    state: str
    detail: str
    path: Path | None = None


@dataclass(frozen=True)
class BinaryChoice:
    path: Path
    external: bool
    reason: str


@dataclass(frozen=True)
class HookPlan:
    agent: str
    state: str
    path: Path | None
    install: bool
    ok: bool
    detail: str


@dataclass(frozen=True)
class InstallPlan:
    binary: Path
    reused_active: bool
    external: bool
    reason: str
    hooks: tuple[HookPlan, ...]


@dataclass(frozen=True)
class InstallOutcome:
    binary: str
    reused_active: bool
    detail: str
    hooks: tuple[HookOutcome, ...]
    ok: bool


@dataclass(frozen=True)
class UninstallOutcome:
    ok: bool
    detail: str
    ran: bool


def active_binary_path(env: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    home = Path(environ["HOME"]) if environ.get("HOME") else Path.home()
    base = environ.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    return Path(base) / "hooklinesinker" / "bin" / "hooklinesinker"


PathLookup = Callable[[str, str | None], str | None]


def _which(name: str, path: str | None) -> str | None:
    return shutil.which(name, path=path)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a == b or os.path.samefile(a, b)
    except OSError:
        return False


def resolve_binary(env: Mapping[str, str], which: PathLookup = _which) -> BinaryChoice:
    """The hooklinesinker to use: the one `RINGLEADER_HOOKLINESINKER` names, else one on
    PATH, else the shared installation under `$XDG_DATA_HOME`. Any but the shared one is
    external: someone else installed it, so its agents' hooks are theirs. Only absolute
    paths count, so an empty or `.` PATH entry never runs a binary from the cwd."""
    shared = active_binary_path(env)
    configured = Path(env.get(BINARY_ENV) or "")
    if configured.is_absolute():
        return BinaryChoice(configured, not _same_file(configured, shared), f"set by {BINARY_ENV}")
    found = Path(which("hooklinesinker", env.get("PATH")) or "")
    if found.is_absolute() and not _same_file(found, shared):
        return BinaryChoice(found, True, "found on PATH")
    return BinaryChoice(shared, False, "the shared installation ringleader manages")


def _agent_home_override(root: Path, env_var: str, default_relative: str) -> Path:
    override = os.environ.get(env_var)
    return Path(override) if override else root / default_relative


def detected_agents(home: Path | None = None) -> tuple[str, ...]:
    root = home or Path.home()
    config_root = _agent_home_override(root, "XDG_CONFIG_HOME", ".config")
    homes = {
        "claude": root / ".claude",
        "codex": root / ".codex",
        "opencode": _agent_home_override(config_root, "OPENCODE_CONFIG_DIR", "opencode"),
        "pi": _agent_home_override(root, "PI_CODING_AGENT_DIR", ".pi/agent"),
        # FACTORY_HOME_OVERRIDE replaces HOME, not the .factory dir
        "droid": _agent_home_override(root, "FACTORY_HOME_OVERRIDE", ".") / ".factory",
        "qwen": _agent_home_override(root, "QWEN_HOME", ".qwen"),
        "kimi": _agent_home_override(root, "KIMI_CODE_HOME", ".kimi-code"),
        "cursor": cursor_dir(root) / "cli-config.json",
        "devin": default_devin_db(root),
    }
    return tuple(agent for agent in AGENTS if homes[agent].exists())


def _not_installed() -> str:
    return f"hooklinesinker is not installed — run `{SETUP_COMMAND}`"


def _semver(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in value.split("."))
    except ValueError:
        return ()


def load_json_object(text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _record(raw: object) -> PresenceSession | None:
    if not isinstance(raw, dict):
        return None
    protocol = raw.get("protocol", PROTOCOL)
    if type(protocol) is not int or protocol != PROTOCOL or type(raw.get("running")) is not bool:
        return None
    agent = raw.get("agent")
    identity = raw.get("session")
    if not isinstance(agent, str) or not agent or not isinstance(identity, dict):
        return None
    session_id = identity.get("id")
    if not isinstance(session_id, str) or not session_id:
        return None
    return PresenceSession(
        agent=agent,
        session_id=session_id,
        running=raw["running"],
        cwd=identity.get("cwd"),
        binding_id=raw.get("bindingId"),
    )


_DECLARED_MARKER = " (declared with install --executable"


def _declared_active_from_report(payload: Mapping[str, Any]) -> Path | None:
    """The path of hooklinesinker's `active_executable` doctor check when it reports a
    usable declared executable, the path the helper's own commands and hooks use."""
    if payload.get("protocol") != PROTOCOL:
        return None
    for check in payload.get("checks", []):
        if (
            not isinstance(check, dict)
            or check.get("name") != "active_executable"
            or not check.get("ok")
        ):
            continue
        detail = str(check.get("detail", ""))
        cut = detail.rfind(_DECLARED_MARKER)
        if cut <= 0 or not detail.endswith(")"):
            continue
        raw = detail[:cut]
        path = Path(raw)
        if path.is_absolute() and "\x00" not in raw and ".." not in path.parts:
            return path
    return None


def _envelope_problems(raw: object) -> tuple[str, ...]:
    out = []
    for problem in raw if isinstance(raw, list) else []:
        if isinstance(problem, dict):
            out.append(str(problem.get("message", problem)))
        else:
            out.append(str(problem))
    return tuple(out)


def _parse_sessions(text: str) -> PresenceResult:
    payload = load_json_object(text)
    if payload is None:
        return PresenceResult(
            problems=(f"could not parse hooklinesinker sessions --json: {text[:200]}",),
            available=False,
        )
    if type(payload.get("protocol")) is not int or payload.get("protocol") != PROTOCOL:
        return PresenceResult(
            problems=(
                (
                    f"hooklinesinker speaks protocol {payload.get('protocol')}, "
                    f"ringleader speaks protocol {PROTOCOL}"
                ),
            ),
            available=False,
        )
    raw_sessions = payload.get("sessions")
    if not isinstance(raw_sessions, list):
        return PresenceResult(
            problems=("hooklinesinker sessions envelope requires a sessions list",), available=False
        )
    if "problems" in payload and not isinstance(payload["problems"], list):
        return PresenceResult(
            problems=("hooklinesinker sessions envelope requires a problems list",), available=False
        )
    sessions = []
    problems = list(_envelope_problems(payload.get("problems")))
    for raw in raw_sessions:
        parsed = _record(raw)
        if parsed is None:
            problems.append(f"skipped an unrecognized status record: {json.dumps(raw)[:120]}")
        else:
            sessions.append(parsed)
    return PresenceResult(tuple(sessions), tuple(problems))


class PresenceClient:
    def __init__(
        self,
        executable: Path | str | None = None,
        runner: Runner | None = None,
        system: str | None = None,
        machine: str | None = None,
        vendor_dir: Path | str | None = None,
    ) -> None:
        self.binary = (
            BinaryChoice(Path(executable), False, "given")
            if executable is not None
            else resolve_binary(os.environ)
        )
        self._run: Runner = runner if runner is not None else subprocess_runner(TIMEOUT_SECONDS)
        self._system = system
        self._machine = machine
        self._vendor_dir = Path(vendor_dir) if vendor_dir is not None else None
        self._declared: dict[Path, Path | None] = {}

    @property
    def executable(self) -> Path:
        return self.binary.path

    @property
    def vendor_dir(self) -> Path:
        return self._vendor_dir if self._vendor_dir is not None else bundled.vendor_root()

    @property
    def system(self) -> str:
        return self._system or platform.system()

    @property
    def machine(self) -> str:
        return self._machine or platform.machine()

    @property
    def artifact(self) -> str:
        try:
            return bundled.artifact_dir(self.system, self.machine)
        except bundled.ArtifactUnavailable as e:
            raise PresenceUnavailable(str(e)) from e

    def is_installed(self) -> bool:
        return self.executable.is_file()

    def _invoke(self, binary: Path, args: Sequence[str]) -> RunResult | str:
        """The run result, or a failure message when the process never produced one."""
        try:
            return self._run([str(binary), *args])
        except FileNotFoundError:
            return self._missing()
        except subprocess.TimeoutExpired:
            return f"`hooklinesinker {args[0]}` timed out after {TIMEOUT_SECONDS}s"
        except OSError as e:
            return f"could not run {binary}: {e}"

    def _missing(self) -> str:
        if self.binary.external:
            return f"no hooklinesinker at {self.executable} ({self.binary.reason})"
        return _not_installed()

    def candidate_path(self) -> Path:
        try:
            return bundled.verified_artifact(self.vendor_dir, self.artifact, "hooklinesinker")
        except bundled.ArtifactUnavailable as e:
            raise PresenceUnavailable(str(e)) from e

    def sessions(self) -> PresenceResult:
        result = self._invoke(self.executable, ["sessions", "--json"])
        if isinstance(result, str):
            return PresenceResult(problems=(result,), available=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip() or "no output"
            return PresenceResult(
                problems=(
                    f"`hooklinesinker sessions --json` exited {result.returncode}: {detail}",
                ),
                available=False,
            )
        return _parse_sessions(result.stdout)

    def running_session_ids(self) -> frozenset[tuple[str, str]]:
        return _running_ids(self.sessions())

    def require_running_session_ids(self) -> frozenset[tuple[str, str]]:
        result = self.sessions()
        if not result.available:
            raise PresenceUnavailable(_unavailable(result))
        return _running_ids(result)

    def require_complete_running_session_ids(self) -> frozenset[tuple[str, str]]:
        result = self.sessions()
        if not result.available or result.problems:
            raise PresenceUnavailable(_unavailable(result))
        return _running_ids(result)

    def doctor(self) -> DoctorReport:
        result = self._invoke(self.executable, ["doctor", "--json"])
        if isinstance(result, str):
            return DoctorReport(
                exit_code=1,
                problems=(result,),
                available=False,
                installed=result != self._missing(),
            )
        payload = load_json_object(result.stdout)
        if payload is None:
            detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
            return DoctorReport(
                exit_code=result.returncode or 1,
                problems=(f"`hooklinesinker doctor --json` produced no readable report: {detail}",),
                available=False,
            )
        if payload.get("protocol") != PROTOCOL:
            return DoctorReport(
                exit_code=result.returncode or 1,
                problems=(
                    (
                        f"hooklinesinker speaks protocol {payload.get('protocol')}, "
                        f"ringleader speaks protocol {PROTOCOL}"
                    ),
                ),
                available=False,
            )
        checks = tuple(
            DoctorCheck(str(c.get("name")), bool(c.get("ok")), str(c.get("detail", "")))
            for c in payload.get("checks", [])
            if isinstance(c, dict)
        )
        return DoctorReport(
            checks=checks,
            exit_code=int(payload.get("exitCode", result.returncode)),
            problems=tuple(f"{c.name}: {c.detail}" for c in checks if not c.ok),
            version=payload.get("version"),
        )

    def consumers(self) -> ConsumerList:
        result = self._invoke(self.executable, ["consumers", "--json"])
        if isinstance(result, str):
            return ConsumerList(problems=(result,), available=False)
        payload = load_json_object(result.stdout)
        if payload is None or payload.get("protocol") != PROTOCOL:
            detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
            return ConsumerList(
                problems=(f"could not read the hooklinesinker consumer list: {detail}",),
                available=False,
            )
        names = tuple(
            str(c.get("name"))
            for c in payload.get("consumers", [])
            if isinstance(c, dict) and c.get("name")
        )
        return ConsumerList(names, _envelope_problems(payload.get("problems")))

    def hook_state(self, agent: str) -> str:
        return self.hook_status(agent).state

    def hook_status(self, agent: str) -> HookStatus:
        return self._hook_status(self.executable, agent)

    def _hook_status(self, binary: Path, agent: str) -> HookStatus:
        args = ["hooks", "status", "--agent", agent, "--json"]
        command = f"`hooklinesinker {' '.join(args)}`"
        result = self._invoke(binary, args)
        if isinstance(result, str):
            return HookStatus("unknown", result)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip() or "no output"
            return HookStatus("unknown", f"{command} exited {result.returncode}: {detail}")
        payload = load_json_object(result.stdout)
        if payload is None:
            return HookStatus("unknown", f"could not parse {command}: {result.stdout[:200]}")
        protocol = payload.get("protocol")
        if type(protocol) is not int or protocol != PROTOCOL:
            return HookStatus(
                "unknown",
                f"hooklinesinker speaks protocol {payload.get('protocol')}, "
                f"ringleader speaks protocol {PROTOCOL}",
            )
        if payload.get("agent") != agent:
            return HookStatus(
                "unknown",
                f"{command} reported agent {payload.get('agent')!r}, expected {agent!r}",
            )
        state = payload.get("state")
        if state not in ("installed", "missing", "drifted", "unsupported"):
            return HookStatus("unknown", f"{command} reported unrecognized state {state!r}")
        raw_path = payload.get("path")
        path = Path(raw_path) if isinstance(raw_path, str) and "\x00" not in raw_path else None
        if path is not None and (not path.is_absolute() or ".." in path.parts):
            path = None
        return HookStatus(state, f"{state} at {raw_path}" if raw_path else state, path)

    def _declared_active_executable(self, binary: Path) -> Path | None:
        """The executable this hooklinesinker declares as its active one per its doctor
        report; None when it declares none or the report cannot be read."""
        if binary not in self._declared:
            result = self._invoke(binary, ["doctor", "--json"])
            payload = None if isinstance(result, str) else load_json_object(result.stdout)
            self._declared[binary] = _declared_active_from_report(payload) if payload else None
        return self._declared[binary]

    def _probe(self, binary: Path) -> BinaryInfo | None:
        result = self._invoke(binary, ["version", "--json"])
        if isinstance(result, str) or result.returncode != 0:
            return None
        payload = load_json_object(result.stdout)
        if payload is None:
            return None
        try:
            return BinaryInfo(str(payload["version"]), int(payload["protocol"]))
        except (KeyError, TypeError, ValueError):
            return None

    def _choose_external(self) -> tuple[Path, bool, str]:
        info = self._probe(self.executable)
        where = f"the hooklinesinker at {self.executable} ({self.binary.reason})"
        if info is None:
            raise PresenceUnavailable(f"{where} did not answer `version --json`")
        if info.protocol != PROTOCOL:
            raise PresenceUnavailable(
                f"{where} speaks protocol {info.protocol}; ringleader speaks protocol "
                f"{PROTOCOL} — refusing to use it"
            )
        declared = self._declared_active_executable(self.executable)
        if declared is not None:
            return (
                self.executable,
                True,
                (
                    f"{self.binary.reason}; registering keeps the declared {declared}"
                    " as the active executable"
                ),
            )
        shared = active_binary_path()
        current = self._probe(shared) if shared.is_file() else None
        if current is None or _semver(info.version) > _semver(current.version):
            return (
                self.executable,
                True,
                f"{self.binary.reason}; registering copies it in as the shared {shared}",
            )
        return self.executable, True, self.binary.reason

    def _choose_binary(self) -> tuple[Path, bool, str]:
        """The binary to install from, whether it is the already-active one, and why."""
        if self.binary.external:
            return self._choose_external()
        bundled_reason = f"ringleader's bundled copy, to activate as the shared {self.executable}"
        active = self._probe(self.executable) if self.is_installed() else None
        if active is not None and active.protocol != PROTOCOL:
            raise PresenceUnavailable(
                f"the active hooklinesinker at {self.executable} speaks protocol "
                f"{active.protocol}; ringleader speaks protocol {PROTOCOL} — refusing to change it"
            )
        try:
            candidate = self.candidate_path()
        except PresenceUnavailable:
            if active is None:
                raise
            return self.executable, True, self.binary.reason
        bundled = self._probe(candidate)
        if bundled is None or bundled.protocol != PROTOCOL:
            if active is None:
                raise PresenceUnavailable(
                    f"the staged artifact at {candidate} is not a protocol-{PROTOCOL} hooklinesinker"
                )
            return self.executable, True, self.binary.reason
        if active is None or _semver(bundled.version) > _semver(active.version):
            return candidate, False, bundled_reason
        return self.executable, True, self.binary.reason

    def _plan_hook(self, binary: Path, agent: str, generated: GeneratedFiles) -> HookPlan:
        status = self._hook_status(binary, agent)
        where = str(status.path) if status.path is not None else agent
        if status.state == "installed":
            return HookPlan(agent, status.state, status.path, False, True, "already installed")
        if status.path is not None and generated.owns(status.path):
            return HookPlan(
                agent,
                status.state,
                status.path,
                False,
                True,
                f"left alone: {where} is generated by {TOOL}; add hooklinesinker's hooks"
                " in its source",
            )
        if self.binary.external and status.state != "missing":
            detail = (
                "its hooks name another hooklinesinker or predate this one; "
                f"`hooklinesinker hooks install --agent {agent}` would rewrite them"
                if status.state == "drifted"
                else status.detail
            )
            return HookPlan(
                agent,
                status.state,
                status.path,
                False,
                status.state == "drifted",
                f"left alone: {detail}",
            )
        change = "adds" if status.state == "missing" else "rewrites"
        declared = self._declared_active_executable(binary) if self.binary.external else None
        runs = declared if declared is not None else active_binary_path()
        return HookPlan(
            agent,
            status.state,
            status.path,
            True,
            False,
            f"`hooks install` {change} hooklinesinker's commands in {where} to run {runs}",
        )

    def plan_install(self, agents: Sequence[str], generated: GeneratedFiles) -> InstallPlan:
        binary, reused, reason = self._choose_binary()
        hooks = tuple(self._plan_hook(binary, agent, generated) for agent in agents)
        return InstallPlan(binary, reused, self.binary.external, reason, hooks)

    def apply_install(self, plan: InstallPlan) -> InstallOutcome:
        result = self._invoke(plan.binary, ["install", "--consumer", CONSUMER])
        if isinstance(result, str):
            raise PresenceUnavailable(result)
        detail = (result.stdout or result.stderr).strip()
        if result.returncode != 0:
            return InstallOutcome(str(plan.binary), plan.reused_active, detail, (), False)
        hooks = tuple(
            self._install_hook(plan.binary, hook.agent)
            if hook.install
            else HookOutcome(hook.agent, hook.ok, hook.detail)
            for hook in plan.hooks
        )
        return InstallOutcome(
            str(plan.binary), plan.reused_active, detail, hooks, all(h.ok for h in hooks)
        )

    def uninstall_warnings(self, agents: Sequence[str], generated: GeneratedFiles) -> list[str]:
        """What hooklinesinker's own cleanup will touch when ringleader is its last
        consumer: it then removes its hooks from every agent, wherever they live."""
        listed = self.consumers()
        if not listed.available or listed.names != (CONSUMER,):
            return []
        paths = [self.hook_status(agent).path for agent in agents]
        return [
            f"{CONSUMER} is the last consumer, so hooklinesinker also removes its hooks from"
            + " every agent",
            *(
                f"  {path} is generated by {TOOL}; remove hooklinesinker's hooks from its"
                " source too"
                for path in paths
                if path is not None and generated.owns(path)
            ),
        ]

    def _install_hook(self, binary: Path, agent: str) -> HookOutcome:
        result = self._invoke(binary, ["hooks", "install", "--agent", agent])
        if isinstance(result, str):
            return HookOutcome(agent, False, result)
        detail = (result.stdout or result.stderr).strip()
        if result.returncode != 0:
            return HookOutcome(agent, False, detail)
        status = self._hook_status(binary, agent)
        installed = status.state == "installed"
        return HookOutcome(agent, installed, status.detail, changed=installed)

    def uninstall_consumer(self) -> UninstallOutcome:
        if not self.is_installed():
            return UninstallOutcome(
                True, f"hooklinesinker is not installed at {self.executable}", False
            )
        listed = self.consumers()
        if listed.available and CONSUMER not in listed.names:
            return UninstallOutcome(
                True, f"{CONSUMER} is not registered with hooklinesinker", False
            )
        result = self._invoke(self.executable, ["uninstall", "--consumer", CONSUMER])
        if isinstance(result, str):
            return UninstallOutcome(False, result, True)
        detail = "\n".join(text.strip() for text in (result.stdout, result.stderr) if text.strip())
        return UninstallOutcome(result.returncode == 0, detail, True)


def _unavailable(result: PresenceResult) -> str:
    message = "; ".join(result.problems) or "hooklinesinker gave no answer"
    return message if SETUP_COMMAND in message else f"{message} — run `{SETUP_COMMAND}`"


def _running_ids(result: PresenceResult) -> frozenset[tuple[str, str]]:
    return frozenset((s.agent, s.session_id) for s in result.sessions if s.running)


def doctor_row(label: str, state: str, detail: str) -> dict[str, Any]:
    return {"label": label, "state": state, "detail": detail}


def presence_rows(client: PresenceClient) -> list[dict[str, Any]]:
    """`rl doctor`'s presence section: binary, consumer, hooks, status ledger.

    A missing hooklinesinker is a warning — nothing in ringleader needs it until a
    caller asks for live sessions. An installed but unreadable one is an error."""
    report = client.doctor()
    if not report.installed:
        return [doctor_row("hooklinesinker", "warn", _not_installed())]
    if not report.available:
        return [doctor_row("hooklinesinker", "error", "; ".join(report.problems))]

    version = report.version or "unknown version"
    rows = [
        doctor_row(
            "hooklinesinker", "ok", f"{version} at {client.executable} ({client.binary.reason})"
        )
    ]
    consumers = client.consumers()
    if not consumers.available:
        rows.append(doctor_row("consumer", "error", "; ".join(consumers.problems)))
    elif CONSUMER in consumers.names:
        others = [name for name in consumers.names if name != CONSUMER]
        detail = f"registered (sharing with {', '.join(others)})" if others else "registered"
        rows.append(doctor_row("consumer", "ok", detail))
    else:
        rows.append(
            doctor_row("consumer", "warn", f"{CONSUMER} is not registered — run `{SETUP_COMMAND}`")
        )
    for check in report.checks:
        if check.name == "version":
            continue
        rows.append(doctor_row(check.name, "ok" if check.ok else "error", check.detail))
    return rows
