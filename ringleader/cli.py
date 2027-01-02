from __future__ import annotations

import os
import sys
import threading

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any, TextIO

    from . import exclusions

_FLAT = (
    "overview",
    "triage",
    "prune",
    "roundup",
    "retention",
    "usage",
    "analyze",
    "doctor",
    "harvests",
    "config",
    "resume",
    "start",
    "inbox",
    "install",
    "update",
    "uninstall",
)
_GROUPS = ("cleanup", "session", "mem", "data", "workspace", "shell", "handoff")
_RESERVED: set[str] = set()
# these repair or report the setup, so an unreadable exclusion list must not stop them
_WITHOUT_EXCLUSIONS = {
    ("data", "exclusions"),
    ("doctor",),
    ("config",),
    ("install",),
    ("update",),
    ("uninstall",),
}


def _table() -> dict[str, Any]:
    from . import commands  # noqa: PLC0415 -- keeps importing cli light

    return commands.TABLE


def __getattr__(name: str) -> object:
    if name == "TABLE":
        return _table()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _leaf_names(node: object, group: str = "") -> str:
    if not isinstance(node, dict):
        return ""
    return "  ".join(f"{k} (coming soon)" if f"{group} {k}" in _RESERVED else k for k in node)


def _is_tty(stream: TextIO) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _opens_inbox() -> bool:
    from . import session_env  # noqa: PLC0415

    return (
        _is_tty(sys.stdin)
        and _is_tty(sys.stdout)
        and os.environ.get("TERM") != "dumb"
        and session_env.current_session() is None
    )


def _usage(stream: TextIO | None = None) -> None:
    stream = sys.stdout if stream is None else stream
    print("ringleader — usage: rl <command> [args]\n", file=stream)
    print("bare `rl` in a terminal opens the inbox\n", file=stream)
    print("commands: " + "  ".join(_FLAT), file=stream)
    for g in _GROUPS:
        node = _table().get(g)
        subs = _leaf_names(node, g) if isinstance(node, dict) else "(coming soon)"
        print(f"  {g}: {subs}", file=stream)


def _group_usage(crumbs: list[str], node: dict[str, Any], stream: TextIO) -> None:
    group = " ".join(crumbs)
    print(f"rl {group} — subcommands: " + _leaf_names(node, group), file=stream)


def _quiet_stdout() -> None:
    try:
        fd = sys.stdout.fileno()
    except (OSError, ValueError):
        return
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, fd)
    finally:
        os.close(devnull)


def _refuse_exclusions(error: exclusions.ExclusionError, argv: list[str]) -> int:
    if "--json" in argv:
        from . import contract, contract_io  # noqa: PLC0415 -- keeps importing cli light

        contract_io.emit(contract.error_payload(str(error)))
    else:
        print(f"rl: {error}", file=sys.stderr)
    return 1


def _walk(node: dict[str, Any], crumbs: list[str], rest: list[str]) -> int:
    from . import exclusions, registry  # noqa: PLC0415
    from .config import ConfigError  # noqa: PLC0415

    while rest:
        tok, rest = rest[0], rest[1:]
        if crumbs and crumbs[0] == "mem" and tok in ("-h", "--help") and not rest:
            _group_usage(crumbs, node, sys.stdout)
            return 0
        entry = node.get(tok)
        if entry is None:
            if crumbs and crumbs[0] == "mem":
                from .commands.mem_output import MemoryParser, wants_json  # noqa: PLC0415

                argv = [tok, *rest]
                if wants_json(argv):
                    parser = MemoryParser(" ".join(crumbs[1:]), argv, "Memory commands")
                    message = (
                        "A subcommand is required"
                        if tok.startswith("-")
                        else f"Unknown subcommand {tok!r}"
                    )
                    return parser.fail(message, code=2)
            where = f" in 'rl {' '.join(crumbs)}'" if crumbs else ""
            print(f"rl: unknown command '{tok}'{where}", file=sys.stderr)
            _usage(sys.stderr)
            return 2
        crumbs.append(tok)
        if isinstance(entry, dict):
            node = entry
            continue
        if not callable(entry):
            raise TypeError("invalid command table")
        try:
            with (
                exclusions.consulting(_named_registry(rest)),
                exclusions.rollout_snapshot(
                    enabled=crumbs in (["session", "refresh"], ["prune"], ["cleanup", "list"])
                ),
            ):
                if tuple(crumbs[:2]) not in _WITHOUT_EXCLUSIONS and not {"-h", "--help"} & set(
                    rest
                ):
                    exclusions.current()
                return entry(rest) or 0
        except exclusions.ExclusionError as error:
            return _refuse_exclusions(error, rest)
        except (
            registry.RegistryConflict,
            registry.AmbiguousSession,
            ConfigError,
            exclusions.SessionExcluded,
        ) as error:
            print(f"rl: {error}", file=sys.stderr)
            return 1
        except BrokenPipeError:
            _quiet_stdout()
            return 1
    _group_usage(crumbs, node, sys.stdout)
    return 0


def _named_registry(argv: list[str]) -> Path | None:
    import argparse  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--registry", type=Path)
    try:
        named: Path | None = parser.parse_known_args(argv)[0].registry
    except argparse.ArgumentError:
        return None
    return named


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:3] in (["usage", "capture", "antigravity"], ["usage", "capture", "codex"]):
        # hook paths skip the imports below so they stay fast inside tight timeouts
        if argv[2] == "antigravity":
            from .usage.antigravity_capture import main as capture  # noqa: PLC0415
        else:
            from .usage.codex_capture import main as capture  # noqa: PLC0415

        return capture(argv[3:])
    from . import errorlog  # noqa: PLC0415

    previous = threading.excepthook
    threading.excepthook = errorlog.ThreadCrashLog(previous)
    try:
        return _main(argv)
    except Exception as error:
        errorlog.record(f"rl {argv[0]}" if argv else "rl", error)
        raise
    finally:
        threading.excepthook = previous


def _main(argv: list[str]) -> int:
    if not argv and _opens_inbox():
        argv = ["inbox"]
    if not argv or argv[0] in ("-h", "--help", "help"):
        _usage()
        return 0
    if argv == ["--version"]:
        from importlib.metadata import version  # noqa: PLC0415 -- only --version needs it

        print(f"rl {version('ringleader')}")
        return 0
    return _walk(_table(), [], argv)
