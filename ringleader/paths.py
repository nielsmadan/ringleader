from __future__ import annotations

import os
import sys
from pathlib import Path

AGENT_INSTRUCTION_BASENAMES = frozenset(
    {"agents.md", "agents.override.md", "claude.md", "claude.local.md", "gemini.md", "skill.md"}
)
AGENT_INSTRUCTION_DIRS = frozenset({"rules", "skills", "agents", "commands"})
AGENT_CONFIG_DIRS = frozenset({".claude", ".agents", ".codex"})


def claude_config_dir(home: Path | None = None) -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home or Path.home()) / ".claude")


def managed_claude_root(boundary: Path | None) -> Path | None:
    if boundary is not None:
        return boundary / "managed-claude"
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    if sys.platform.startswith("linux"):
        return Path("/etc/claude-code")
    return None


def exists_or_report(p: Path) -> bool:
    """Whether `p` exists, reporting a stat failure instead of raising or hiding it.

    Stats directly because `Path.exists()` is not stable across the supported
    Pythons — 3.13 re-raises EACCES, 3.14 answers False — so it would either crash
    a probe or erase the difference between "absent" and "unreadable". `os.stat`
    raises on both."""
    try:
        os.stat(p)
    except FileNotFoundError:
        return False
    except OSError as e:
        print(f"{p}: unreadable ({e.strerror or e})", file=sys.stderr)
        return False
    return True


def factory_home() -> Path:
    """The HOME Droid resolves its `.factory` dir against — `FACTORY_HOME_OVERRIDE`
    replaces HOME itself, not the `.factory` name."""
    override = os.environ.get("FACTORY_HOME_OVERRIDE")
    return Path(override) if override else Path.home()


def factory_dir() -> Path:
    return factory_home() / ".factory"


def factory_label() -> str:
    """How to name droid's config dir in a message: `~/.factory` normally, the real
    path once `FACTORY_HOME_OVERRIDE` moves it somewhere the reader can't guess."""
    return "~/.factory" if factory_home() == Path.home() else str(factory_dir())


def cursor_dir(home: Path | None = None) -> Path:
    """Cursor's CLI config dir, in the agent's own precedence."""
    if explicit := os.environ.get("CURSOR_CONFIG_DIR", "").strip():
        return Path(explicit)
    if xdg := os.environ.get("XDG_CONFIG_HOME", "").strip():
        return Path(xdg) / "cursor"
    return (home or Path.home()) / ".cursor"


def cursor_cli_installed(home: Path | None = None) -> bool:
    """The Cursor IDE creates ~/.cursor too; only the CLI writes cli-config.json."""
    return exists_or_report(cursor_dir(home) / "cli-config.json")


def data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def state_dir() -> Path:
    return data_home() / "ringleader"


def ensure_state_dir() -> Path:
    """The state dir, created if absent. Call this before writing anything beneath it:
    several writers live here (registry, archive, harvests, capture files) and each one
    remembering to mkdir independently is the same bug waiting to recur.

    Deliberately not folded into `state_dir()` — that is called on read paths too, and a
    plain accessor should not materialise directories as a side effect."""
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_registry() -> Path:
    return state_dir() / "registry.json"


def checkpoint_registry(home: Path) -> Path:
    return home / ".ringleader-checkpoints" / "registry.json"


def local_usage_path(version: int) -> Path:
    return state_dir() / "usage" / f"local-v{version}.sqlite"


def config_path() -> Path:
    return state_dir() / "config.json"


def slimetrail_exclusions_path() -> Path:
    return state_dir() / "slimetrail-exclusions.json"


def slimetrail_pending_index_path() -> Path:
    return state_dir() / "slimetrail-exclusions.pending"


def error_log_path() -> Path:
    return state_dir() / "errors.log"


def inbox_error_log_path() -> Path:
    return state_dir() / "inbox-errors.log"


def publish_receipts_dir() -> Path:
    return state_dir() / "publish" / "receipts"


def handoffs_dir() -> Path:
    return state_dir() / "handoffs"


def ensure_handoffs_dir() -> Path:
    """The handoffs dir, created owner-only: its listing names which sessions were handed
    off and when, which is as private as the transcripts it holds."""
    ensure_state_dir()
    d = handoffs_dir()
    d.mkdir(mode=0o700, exist_ok=True)
    d.chmod(0o700)
    return d


def conversion_operations_dir() -> Path:
    return state_dir() / "conversion"


def verified_targets_path() -> Path:
    return state_dir() / "verified-targets.json"


def archive_root() -> Path:
    return state_dir() / "archive"


def bundled_skills_dir() -> Path:
    """Where the ringleader-* skill folders live: the wheel-bundled copy when
    installed, else the repo's skills/ for source runs."""
    packaged = Path(__file__).resolve().parent / "_skills"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parent.parent / "skills"


def analysis_dir() -> Path:
    return state_dir() / "analysis"


def ensure_analysis_dir(root: Path | None = None) -> Path:
    d = root or analysis_dir()
    existed = d.exists()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root is None or not existed:
        d.chmod(0o700)
    return d


def analysis_index_path(facts_version: int, root: Path | None = None, *, key: str = "") -> Path:
    suffix = f"-{key}" if key else ""
    return (root or analysis_dir()) / f"index-v{facts_version}{suffix}.sqlite"


def analysis_lock_path(root: Path | None = None) -> Path:
    return (root or analysis_dir()) / "index.lock"


def codex_starts_path() -> Path:
    return analysis_dir() / "codex-own-starts.json"


def analysis_labels_path(root: Path | None = None) -> Path:
    return (root or analysis_dir()) / "labels.sqlite"


def analysis_reports_dir(kind: str) -> Path:
    return analysis_dir() / kind
