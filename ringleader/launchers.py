from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from .agents import canonical_agent, display_agent

NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
END_OF_OPTIONS = "--"
# session, store and provider selectors beyond those in each source's own resume and fork argv
EXTRA_MANAGED_FLAGS: dict[str, tuple[str, ...]] = {
    "claude-code": (
        "-r",
        "--continue",
        "-c",
        "--session-id",
        "--from-pr",
        "--teleport",
        "--worktree",
        "-w",
    ),
    "codex": ("--profile", "-p", "--oss", "--local-provider"),
    "droid": ("-r", "--resume", "--last"),
    "opencode": ("--continue", "-c", "-s"),
    "pi": ("--session-id", "--continue", "-c", "--resume", "-r", "--no-session", "--session-dir"),
}
CODEX_PROVIDER_KEYS = ("model_provider", "model_providers", "profile")

type Agents = Mapping[str, Collection[str]]


class LauncherError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Launcher:
    name: str
    agent: str
    args: tuple[str, ...]


def launcher(name: str, agent: str, args: tuple[str, ...], agents: Agents) -> Launcher:
    known = {canonical_agent(item): flags for item, flags in agents.items()}
    target = canonical_agent(agent)
    if not NAME.fullmatch(name):
        raise LauncherError(
            f"launcher name '{name}' must be lowercase letters, digits, '-' or '_'"
            ", starting with a letter or digit"
        )
    if canonical_agent(name) in known or name in {display_agent(item) for item in known}:
        raise LauncherError(f"launcher name '{name}' is already an agent")
    if target not in known:
        shown = ", ".join(sorted(display_agent(item) for item in known))
        raise LauncherError(f"launcher '{name}': unknown agent '{agent}' — pick one of {shown}")
    if any("\0" in arg for arg in args):
        raise LauncherError(f"launcher '{name}' args must not contain NUL bytes")
    managed = _managed(target, args, known[target])
    if managed is not None:
        raise LauncherError(
            f"launcher '{name}': '{managed}' picks the session, its store or the model "
            "provider, which rl sets itself"
        )
    return Launcher(name, target, args)


def _managed(agent: str, args: tuple[str, ...], flags: Collection[str]) -> str | None:
    for index, arg in enumerate(args):
        if arg.partition("=")[0] in flags or any(_attached(arg, flag) for flag in flags):
            return arg
        value = _codex_config(args, index) if agent == "codex" else None
        if value is not None and value.partition("=")[0].strip().split(".")[0] in (
            CODEX_PROVIDER_KEYS
        ):
            return value
    return None


def _attached(arg: str, flag: str) -> bool:
    short = len(flag) == 2 and flag[0] == "-" and flag[1] != "-"  # noqa: PLR2004 -- "-x"
    return short and arg.startswith(flag) and not arg.startswith("--")


def _codex_config(args: tuple[str, ...], index: int) -> str | None:
    arg = args[index]
    if arg in ("-c", "--config"):
        return next(iter(args[index + 1 :]), "")
    if arg.startswith("--config="):
        return arg.removeprefix("--config=")
    if arg.startswith("-c") and not arg.startswith("--"):
        return arg.removeprefix("-c")
    return None


def parse(raw: object, agents: Agents) -> tuple[tuple[Launcher, ...], tuple[str, ...]]:
    if not isinstance(raw, dict):
        return (), ('all launchers: "launchers" must be an object mapping a name to {agent, args}',)
    parsed: list[Launcher] = []
    problems: list[str] = []
    for name, entry in raw.items():
        try:
            parsed.append(entry_launcher(str(name), entry, agents))
        except LauncherError as error:
            problems.append(str(error))
    return tuple(parsed), tuple(problems)


def entry_launcher(name: str, entry: object, agents: Agents) -> Launcher:
    if not isinstance(entry, dict) or not isinstance(entry.get("agent"), str):
        raise LauncherError(f"launcher '{name}' needs an \"agent\" string")
    args = entry.get("args", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise LauncherError(f"launcher '{name}' args must be a list of strings")
    return launcher(name, entry["agent"], tuple(args), agents)


def named(configured: Sequence[Launcher], name: str) -> Launcher | None:
    return next((item for item in configured if item.name == name), None)


def document(item: Launcher) -> dict[str, object]:
    return {"agent": display_agent(item.agent), "args": list(item.args)}


def with_args(
    argv: Sequence[str], extra: Sequence[str], *, prompted: bool = False
) -> tuple[str, ...]:
    # a prompt may be a bare positional, `--prompt TEXT` or `-- TEXT`: options go before all
    if prompted:
        return (*argv[:1], *extra, *argv[1:])
    cut = argv.index(END_OF_OPTIONS) if END_OF_OPTIONS in argv else len(argv)
    return (*argv[:cut], *extra, *argv[cut:])
