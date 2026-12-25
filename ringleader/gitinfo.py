from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import errorlog


@dataclass
class GitProject:
    root: str | None
    remote: str | None
    key: str  # stable grouping key
    label: str  # human-friendly group label
    clone_url: str | None = None


@dataclass(frozen=True)
class GitRun:
    returncode: int | None
    stdout: str = ""
    stderr: str = ""


type GitRunner = Callable[[list[str]], GitRun]
type GitResolver = Callable[[str], GitProject | None]


class GitLookupFailedError(Exception):
    """Git gave no definite answer for a cwd: it timed out, could not run, or failed
    for a reason other than the directory not being a repository."""


_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_REMOTE_HELPER = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*::")
_SCP = re.compile(r"(?:(?P<login>[^/:@]+)@)?(?P<host>\[[^]]+\]|[^/:@]+):(?P<path>.+)", re.DOTALL)


def public_remote(url: str | None) -> str | None:
    if not url:
        return None
    candidate = url.lstrip()
    if _REMOTE_HELPER.match(candidate):
        return None
    if not _URI.match(candidate):
        return url
    try:
        parts = urlsplit(candidate)
        if parts.scheme not in {"https", "http", "ssh", "git", "file"}:
            return None
        host = parts.hostname or ""
        if not host and parts.scheme != "file":
            return None
        if ":" in host:
            host = f"[{host}]"
        if parts.port is not None:
            host = f"{host}:{parts.port}"
        if parts.scheme == "ssh" and parts.username:
            host = f"{parts.username}@{host}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return None


def normalize_remote(url: str) -> str:
    value = (public_remote(url) or "").removesuffix(".git")
    if _URI.match(value):
        parts = urlsplit(value)
        if parts.scheme == "file":
            return value
        login = parts.username if parts.scheme == "ssh" else None
        host = parts.hostname or ""
        path = parts.path.lstrip("/")
    elif match := _SCP.fullmatch(value):
        host, login, path = match.group("host", "login", "path")
    else:
        return value
    authority = f"{login}@{host}" if login and login != "git" else host
    return f"{authority}/{path}" if path else authority


def public_routing(key: str | None, locator: str | None) -> tuple[str | None, str | None]:
    public = public_remote(locator)
    if locator and (_URI.match(locator.lstrip()) or _REMOTE_HELPER.match(locator.lstrip())):
        return normalize_remote(public) if key and public else None, public
    return public_remote(key), public


GIT_LOCATION_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_WORK_TREE",
)


def clean_git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_ENV}
    if extra:
        env.update(extra)
    return env


def launch_git_env(
    target_cwd: str | Path,
    *,
    caller_cwd: str | Path | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    try:
        current = Path(os.getcwd() if caller_cwd is None else caller_cwd).resolve()
        same_dir = current == Path(target_cwd).resolve()
    except OSError:
        same_dir = False
    if same_dir:
        env = dict(os.environ)
        if extra:
            env.update(extra)
        return env
    return clean_git_env(extra)


def _default_runner(cmd: list[str]) -> GitRun:
    try:
        out = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            env=clean_git_env({"LC_ALL": "C"}),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return GitRun(None)
    except Exception as error:  # noqa: BLE001 -- undecodable or otherwise broken: no answer
        errorlog.record(f"git: {shlex.join(cmd)}", error)
        return GitRun(None)
    return GitRun(out.returncode, out.stdout, out.stderr)


_NOT_A_REPO = "not a git repository"
_CONFIG_KEY_MISSING = 1


def lookup_git_project(cwd: str, runner: GitRunner = _default_runner) -> GitProject | None:
    """The cwd's git project, or None when git says it is not in a repository (or
    the cwd does not exist). Raises `GitLookupFailedError` when git gave no definite
    answer, so a caller holding an earlier identity can keep it."""
    try:
        if not Path(cwd).exists():
            return None
    except OSError as error:
        raise GitLookupFailedError(f"{cwd}: {error}") from error
    top = runner(["git", "-C", cwd, "rev-parse", "--show-toplevel"])
    if top.returncode not in (0, None) and _NOT_A_REPO in top.stderr:
        return None
    root = top.stdout.strip()
    if top.returncode != 0 or not root:
        raise GitLookupFailedError(f"{cwd}: git rev-parse failed ({top.returncode})")
    origin = runner(["git", "-C", cwd, "config", "--get", "remote.origin.url"])
    if origin.returncode not in (0, _CONFIG_KEY_MISSING):
        raise GitLookupFailedError(f"{cwd}: git config failed ({origin.returncode})")
    remote_raw = public_remote(origin.stdout.removesuffix("\n")) if origin.returncode == 0 else None
    remote = normalize_remote(remote_raw) if remote_raw else None
    if remote:
        return GitProject(
            root=root,
            remote=remote,
            key=remote,
            label=remote.rsplit("/", 1)[-1],
            clone_url=remote_raw,
        )
    return GitProject(root=root, remote=None, key=root, label=Path(root).name)


def resolve_git_project(cwd: str | None, runner: GitRunner | None = None) -> GitProject | None:
    if not cwd:
        return None
    try:
        return lookup_git_project(cwd, runner or _default_runner)
    except GitLookupFailedError:
        return None


def project_record(cwd: str) -> dict[str, str | None] | None:
    gp = resolve_git_project(cwd)
    if gp is None:
        return None
    return {
        "key": gp.key,
        "label": gp.label,
        "root": gp.root,
        "remote": gp.remote,
        "clone_url": gp.clone_url,
    }


RESOLVE_WORKERS = 8


def resolve_many(cwds: Iterable[str], resolver: GitResolver) -> dict[str, GitProject | None]:
    """`resolver` once per distinct cwd, concurrently. A cwd whose lookup raised
    `GitLookupFailedError` is left out of the result."""
    unique = list(dict.fromkeys(cwds))

    def attempt(cwd: str) -> tuple[bool, GitProject | None]:
        try:
            return True, resolver(cwd)
        except GitLookupFailedError:
            return False, None

    if len(unique) <= 1:
        outcomes = [attempt(cwd) for cwd in unique]
    else:
        with ThreadPoolExecutor(max_workers=min(RESOLVE_WORKERS, len(unique))) as pool:
            outcomes = list(pool.map(attempt, unique))
    return {
        cwd: project for cwd, (answered, project) in zip(unique, outcomes, strict=True) if answered
    }


GIT_RECHECK_AFTER = timedelta(hours=24)


@dataclass(frozen=True)
class GitIdentity:
    project: GitProject | None
    replaces_recorded: bool
    checked_at: str | None


_UNKNOWN = GitIdentity(None, replaces_recorded=False, checked_at=None)


def _checked_at(thread: dict[str, Any], now: datetime) -> datetime | None:
    raw = thread.get("gitCheckedAt")
    if not isinstance(raw, str):
        return None
    try:
        checked = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if checked.tzinfo is None or not now - GIT_RECHECK_AFTER < checked <= now:
        return None
    return checked


def _recent_checks(
    threads: Iterable[dict[str, Any]], now: datetime
) -> dict[str, tuple[datetime, dict[str, Any]]]:
    """Per cwd, the recorded thread whose git identity was checked most recently,
    within `GIT_RECHECK_AFTER`. A pinned thread's git fields can describe the
    directory it was moved from, so it never vouches for its cwd."""
    stamped = sorted(
        (
            (checked, thread)
            for thread in threads
            if isinstance(thread.get("project"), str)
            and not thread.get("locationPinned")
            and (checked := _checked_at(thread, now)) is not None
        ),
        key=lambda pair: pair[0],
    )
    return {thread["project"]: (checked, thread) for checked, thread in stamped}


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _unchanged_since(git_dir: Path, checked: datetime) -> bool:
    try:
        return git_dir.stat().st_ctime <= checked.timestamp()
    except OSError:
        return False


def _recorded_identity(thread: dict[str, Any]) -> GitIdentity:
    key = thread.get("gitProjectKey")
    project = (
        GitProject(
            root=thread.get("gitRoot"),
            remote=thread.get("gitRemote"),
            key=key,
            label=thread.get("gitProjectLabel") or key,
            clone_url=thread.get("gitCloneUrl"),
        )
        if isinstance(key, str) and key
        else None
    )
    return GitIdentity(project, replaces_recorded=False, checked_at=thread.get("gitCheckedAt"))


def _still_current(identity: GitIdentity, cwd: str, checked: datetime) -> bool:
    """A recorded check still describes the cwd: the repository it found has not
    been touched since, or, if it found none, no repository has appeared."""
    if not _is_dir(Path(cwd)):
        return False
    if identity.project is None:
        return not any((d / ".git").exists() for d in (Path(cwd), *Path(cwd).parents))
    root = identity.project.root
    return root is not None and _unchanged_since(Path(root) / ".git", checked)


def _looked_up(cwd: str, project: GitProject | None, stamp: str) -> GitIdentity:
    if project is None and not _is_dir(Path(cwd)):
        return _UNKNOWN
    return GitIdentity(project, replaces_recorded=True, checked_at=stamp)


def git_identities(
    cwds: Iterable[str],
    recorded_threads: Iterable[dict[str, Any]],
    resolver: GitResolver,
    now: datetime,
) -> dict[str, GitIdentity]:
    """Each cwd's git identity: a recorded check that is recent and still current is
    reused, everything else is looked up. A lookup that fails, or a cwd that no
    longer exists, yields an identity that changes nothing recorded."""
    unique = list(dict.fromkeys(cwds))
    recent = _recent_checks(recorded_threads, now)
    reused = {
        cwd: identity
        for cwd in unique
        if cwd in recent
        and _still_current(identity := _recorded_identity(recent[cwd][1]), cwd, recent[cwd][0])
    }
    looked_up = resolve_many([cwd for cwd in unique if cwd not in reused], resolver)
    stamp = now.isoformat()
    fresh = {cwd: _looked_up(cwd, project, stamp) for cwd, project in looked_up.items()}
    return {cwd: reused.get(cwd) or fresh.get(cwd, _UNKNOWN) for cwd in unique}
