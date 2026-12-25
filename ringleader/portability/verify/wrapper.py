from __future__ import annotations

import shutil
from pathlib import Path

_AGENT_INFO: dict[str, tuple[str, str]] = {
    "claude": ("Claude Code", "claude"),
    "claude-code": ("Claude Code", "claude"),
    "codex": ("Codex", "codex"),
    "pi": ("Pi", "pi"),
}
_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs"})
_NODE_INTERPRETERS = frozenset({"node", "nodejs"})


def _resolve_on_path(executable: str) -> str | None:
    path = Path(executable)
    if path.parent != Path(".") or path.is_absolute():
        return str(path) if path.is_file() else None
    return shutil.which(executable)


def _read_shebang(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            head = handle.read(256)
    except OSError:
        return None
    if not head.startswith(b"#!"):
        return None
    line = head.split(b"\n", 1)[0][2:].strip()
    return line.decode("utf-8", errors="ignore")


def _shebang_interpreter(shebang: str) -> str:
    tokens = shebang.split()
    if not tokens:
        return ""
    first = Path(tokens[0]).name
    if first != "env":
        return first
    for token in tokens[1:]:
        if token.startswith("-") or "=" in token:
            continue
        return Path(token).name
    return ""


def _has_pi_session_module(resolved: Path) -> bool:
    package_name = "@earendil-works/pi-coding-agent"
    candidates = (
        *(parent for parent in resolved.parents if parent.as_posix().endswith(f"/{package_name}")),
        resolved.parent.parent / "node_modules" / package_name,
        resolved.parent.parent / package_name,
    )
    return any((package / "dist/core/session-manager.js").is_file() for package in candidates)


def is_possible_wrapper(agent: str, executable: str | None) -> str | None:
    if agent not in _AGENT_INFO or not executable:
        return None
    found = _resolve_on_path(executable)
    if found is None:
        return None
    try:
        resolved = Path(found).resolve()
    except OSError:
        return None
    shebang = _read_shebang(resolved)
    if shebang is None:
        return None
    interpreter = _shebang_interpreter(shebang)
    if interpreter in _NODE_INTERPRETERS and (
        resolved.suffix in _JS_SUFFIXES
        or "node_modules" in resolved.parts
        or (agent == "pi" and _has_pi_session_module(resolved))
    ):
        return None
    return found


def wrapper_hint(agent: str, executable: str | None) -> str | None:
    found = is_possible_wrapper(agent, executable)
    if found is None:
        return None
    label, cli_name = _AGENT_INFO[agent]
    return (
        f"{found} may be a wrapper script rather than the real {label} program. "
        f"Run with the real {cli_name} first on PATH, e.g. "
        f"PATH=/path/to/real/dir:$PATH rl doctor --verify-conversion {cli_name}"
    )


def with_wrapper_hint(message: str, agent: str, executable: str | None) -> str:
    hint = wrapper_hint(agent, executable)
    if not hint:
        return message
    return f"{message}. {hint}"
