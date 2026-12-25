from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path, PurePath, PurePosixPath
from typing import TYPE_CHECKING, Literal

from .gitinfo import clean_git_env, normalize_remote, public_remote
from .instruction_targets import InstructionTargets, instruction_targets
from .memory_types import MemoryOrigin
from .paths import (
    AGENT_CONFIG_DIRS,
    AGENT_INSTRUCTION_BASENAMES,
    AGENT_INSTRUCTION_DIRS,
    claude_config_dir,
    managed_claude_root,
)

if TYPE_CHECKING:
    from .publish_state import PublishReceipt


@dataclass(frozen=True)
class CheckoutState:
    root: str
    branch: str
    head: str
    status: bytes
    upstream: str | None
    push_remote: str | None


class PublishGitError(RuntimeError):
    pass


@dataclass(frozen=True)
class Landing:
    how: Literal["commit", "equivalent", "content", "stated"]
    target_commit: str


_OID = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\Z")
_OPERATIONS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD")
_DISALLOWED_BASENAMES = {"agents.md", "claude.md"}
_DOCUMENTATION_DIRS = {"docs", "doc", "documentation"}
_DOCUMENTATION_NAMES = ("readme", "changelog", "contributing", "security", "support")
_DOCUMENT_SUFFIXES = {".md", ".markdown", ".rst", ".adoc", ".asciidoc"}
_REGULAR_FILE_MODES = {"100644", "100755"}
COMMIT_SUBJECT = "chore: update docs"
_STATUS_PREFIX_LENGTH = 3
_RAW_DIFF_FIELD_COUNT = 5


def _run(checkout: str | Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(checkout), *args],
        check=False,
        capture_output=True,
        env=clean_git_env({"GIT_NO_REPLACE_OBJECTS": "1"}),
    )


def run_unattended(
    argv: Sequence[str],
    *,
    timeout: float,
    stdin: bytes = b"",
    env: Mapping[str, str] | None = None,
) -> int | None:
    """The exit status, or None when the command did not start or did not end in time."""
    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=clean_git_env(env),
        )
    except (OSError, ValueError):
        return None
    try:
        process.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    finally:
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    return process.returncode


def _git_bytes(checkout: str | Path, *args: str) -> bytes:
    result = _run(checkout, *args)
    if result.returncode != 0:
        raise PublishGitError("Git command failed")
    return result.stdout


def git_text(checkout: str | Path, *args: str) -> str:
    try:
        return _git_bytes(checkout, *args).decode("utf-8").rstrip("\n")
    except UnicodeDecodeError as error:
        raise PublishGitError("Git returned invalid text") from error


def git_ok(checkout: str | Path, *args: str) -> bool:
    return _run(checkout, *args).returncode == 0


def optional_git_text(checkout: str | Path, *args: str) -> str | None:
    result = _run(checkout, *args)
    if result.returncode != 0:
        return None
    try:
        return result.stdout.decode("utf-8").rstrip("\n") or None
    except UnicodeDecodeError as error:
        raise PublishGitError("Git returned invalid text") from error


def operation_in_progress(checkout: str | Path) -> bool:
    queries = [argument for name in _OPERATIONS for argument in ("--git-path", name)]
    root = Path(checkout).resolve()
    return any(
        (root / path).exists() for path in git_text(checkout, "rev-parse", *queries).splitlines()
    )


def _push_remote(checkout: str | Path, branch: str) -> str | None:
    short_branch = branch.removeprefix("refs/heads/")
    for key in (
        f"branch.{short_branch}.pushRemote",
        "remote.pushDefault",
        f"branch.{short_branch}.remote",
    ):
        remote = optional_git_text(checkout, "config", "--get", key)
        if remote:
            return remote
    return None


def read_status(checkout: str | Path) -> bytes:
    try:
        return _git_bytes(
            checkout,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )
    except PublishGitError as error:
        raise PublishGitError("could not inspect checkout status") from error


def inspect_checkout(checkout: str | Path) -> CheckoutState:
    try:
        root = git_text(checkout, "rev-parse", "--show-toplevel")
    except PublishGitError as error:
        raise PublishGitError("checkout is not a Git repository") from error
    branch = optional_git_text(checkout, "symbolic-ref", "-q", "HEAD")
    head = optional_git_text(checkout, "rev-parse", "--verify", "HEAD")
    if not branch or not branch.startswith("refs/heads/") or not head:
        raise PublishGitError("checkout is not on an attached branch with a commit")
    if operation_in_progress(checkout):
        raise PublishGitError("checkout has an operation in progress")
    status = read_status(checkout)
    return CheckoutState(
        root=str(Path(root).resolve()),
        branch=branch,
        head=head,
        status=status,
        upstream=optional_git_text(
            checkout,
            "rev-parse",
            "--abbrev-ref",
            "--symbolic-full-name",
            "@{upstream}",
        ),
        push_remote=_push_remote(checkout, branch),
    )


def require_clean_base(
    checkout: str | Path,
    *,
    branch: str | None = None,
    head: str | None = None,
) -> CheckoutState:
    state = inspect_checkout(checkout)
    if state.root != str(Path(checkout).resolve()):
        raise PublishGitError("checkout root does not match the recorded checkout")
    if branch is not None and state.branch != branch:
        raise PublishGitError("checkout branch does not match the recorded branch")
    if head is not None and state.head != head:
        raise PublishGitError("checkout HEAD does not match the recorded base")
    if state.status:
        raise PublishGitError("checkout is not clean")
    return state


def _decode_status_path(path: bytes) -> str:
    try:
        return path.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PublishGitError("Git status contains a non-UTF-8 path") from error


def status_paths(status: bytes) -> set[str]:
    paths: set[str] = set()
    records = status.split(b"\0")
    index = 0
    while index < len(records) - 1:
        record = records[index]
        if len(record) <= _STATUS_PREFIX_LENGTH or record[2:3] != b" ":
            raise PublishGitError("Git returned malformed porcelain status")
        paths.add(_decode_status_path(record[_STATUS_PREFIX_LENGTH:]))
        if record[:2].find(b"R") >= 0 or record[:2].find(b"C") >= 0:
            index += 1
            if index >= len(records) - 1 or not records[index]:
                raise PublishGitError("Git returned malformed rename status")
            paths.add(_decode_status_path(records[index]))
        index += 1
    if records[-1] != b"":
        raise PublishGitError("Git returned malformed porcelain status")
    return paths


def _validated_report_path(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\x00" in value or "\n" in value or "\r" in value:
        raise PublishGitError("integrator report has an unsafe path")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or value == "."
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or path.as_posix() != value
    ):
        raise PublishGitError("integrator report has an unsafe path")
    return path


def read_report_paths(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        raise PublishGitError("integrator report is missing")
    try:
        rows = tuple(path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError) as error:
        raise PublishGitError("integrator report cannot be read") from error
    if not rows or any(not row for row in rows) or len(rows) != len(set(rows)):
        raise PublishGitError("integrator report has empty or duplicate paths")
    return tuple(_validated_report_path(row).as_posix() for row in rows)


def is_documentation_path(path: str) -> bool:
    candidate = _validated_report_path(path)
    parts = candidate.parts
    basename = parts[-1].casefold()
    if ".git" in {part.casefold() for part in parts} or basename in _DISALLOWED_BASENAMES:
        return False
    if len(parts) > 1 and parts[0].casefold() in _DOCUMENTATION_DIRS:
        return True
    return basename.startswith(_DOCUMENTATION_NAMES)


def is_document(path: str) -> bool:
    """The narrower rule for a branch that nobody has seen: prose files only, so neither a
    workflow, a build script nor an agent's instructions can be among them."""
    parts = [part.casefold() for part in _validated_report_path(path).parts]
    basename, suffix = parts[-1], PurePosixPath(parts[-1]).suffix
    if any(part.startswith(".") for part in parts) or basename in AGENT_INSTRUCTION_BASENAMES:
        return False
    if len(parts) > 1:
        return parts[0] in _DOCUMENTATION_DIRS and suffix in _DOCUMENT_SUFFIXES
    if not suffix:
        return basename in _DOCUMENTATION_NAMES
    return basename.startswith(_DOCUMENTATION_NAMES) and suffix in _DOCUMENT_SUFFIXES | {".txt"}


def _require_documentation(receipt: PublishReceipt, paths: Sequence[str]) -> None:
    allowed = is_document if receipt.worktree else is_documentation_path
    if not all(allowed(path) for path in paths):
        raise PublishGitError("integrator changed a non-documentation path")


def _memory_instruction_path(path: Path, claude_config: PurePath) -> bool:
    target = PurePath(str(path).casefold())
    if target.is_relative_to(claude_config):
        area = next(iter(target.relative_to(claude_config).parts), None)
        if area in AGENT_INSTRUCTION_DIRS:
            return True
    parts = target.parts
    return parts[-1] in AGENT_INSTRUCTION_BASENAMES or any(
        parent in AGENT_CONFIG_DIRS and child in AGENT_INSTRUCTION_DIRS
        for parent, child in pairwise(parts)
    )


def memory_instruction_targets(checkout: Path) -> InstructionTargets:
    fixture = os.environ.get("RINGLEADER_MEMORY_FIXTURE_ROOT")
    boundary = Path(fixture) if fixture else None
    home = boundary / "home" if boundary else Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    configs = (claude_config_dir(home), codex_home, home / ".agents", managed_claude_root(boundary))
    try:
        return instruction_targets(checkout, (p for p in configs if p is not None))
    except (OSError, RuntimeError, ValueError) as exc:
        raise PublishGitError(f"Cannot verify agent instruction targets: {exc}") from exc


def _linked_instructions(checkout: Path) -> InstructionTargets:
    try:
        return instruction_targets(checkout, ())
    except (OSError, RuntimeError, ValueError) as exc:
        raise PublishGitError(f"Cannot verify agent instruction targets: {exc}") from exc


def _validate_report_targets(receipt: PublishReceipt, paths: Sequence[str]) -> None:
    root = Path(receipt.checkout).resolve()
    includes_memory = any(isinstance(item.origin, MemoryOrigin) for item in receipt.items)
    claude_config = (
        PurePath(str(claude_config_dir().resolve()).casefold()) if includes_memory else None
    )
    protected = memory_instruction_targets(root) if includes_memory else None
    linked = _linked_instructions(root) if receipt.worktree else None
    for value in paths:
        path = root / _validated_report_path(value)
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise PublishGitError("integrator report has an unsafe checkout path")
        if linked and linked.protects(resolved):
            raise PublishGitError("integrator changed an agent instruction path")
        if (
            protected
            and claude_config is not None
            and (
                protected.protects(resolved)
                or any(
                    _memory_instruction_path(target, claude_config) for target in (path, resolved)
                )
            )
        ):
            raise PublishGitError("integrator changed an agent instruction path")


def _diff_is_empty(checkout: str | Path, *args: str) -> bool:
    result = _run(checkout, "diff", *args, "--quiet")
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise PublishGitError("could not inspect Git diff")


def _has_staged_gitlink(checkout: str | Path) -> bool:
    raw_diff = _git_bytes(
        checkout,
        "diff",
        "--cached",
        "--raw",
        "-z",
        "--no-abbrev",
        "--no-renames",
        "--ignore-submodules=none",
    )
    records = raw_diff.split(b"\0")
    if records[-1] != b"" or (len(records) - 1) % 2:
        raise PublishGitError("Git returned malformed raw diff")
    for index in range(0, len(records) - 1, 2):
        header = records[index]
        fields = header[1:].split(b" ") if header.startswith(b":") else ()
        if len(fields) != _RAW_DIFF_FIELD_COUNT:
            raise PublishGitError("Git returned malformed raw diff")
        if b"160000" in fields[:2]:
            return True
    return False


def _raw_commit_details(checkout: str | Path, commit: str) -> tuple[str, tuple[str, ...]]:
    payload = _git_bytes(checkout, "cat-file", "commit", commit)
    header, separator, _ = payload.partition(b"\n\n")
    if not separator:
        raise PublishGitError("published commit is invalid")
    tree: str | None = None
    parents: list[str] = []
    for line in header.splitlines():
        if line.startswith(b"tree "):
            tree = _decode_status_path(line.removeprefix(b"tree "))
        elif line.startswith(b"parent "):
            parents.append(_decode_status_path(line.removeprefix(b"parent ")))
    if tree is None:
        raise PublishGitError("published commit is invalid")
    return tree, tuple(parents)


def validate_prepared_changes(
    receipt: PublishReceipt,
    report_paths: Sequence[str],
    expected_tree: str,
) -> None:
    state = inspect_checkout(receipt.checkout)
    if state.root != str(Path(receipt.checkout).resolve()):
        raise PublishGitError("checkout root does not match the recorded checkout")
    if state.branch != receipt.branch or state.head != receipt.base_commit:
        raise PublishGitError("integrator changed branch or HEAD")
    _validate_report_targets(receipt, report_paths)
    if _has_staged_gitlink(receipt.checkout):
        raise PublishGitError("integrator changed a submodule")
    actual_paths = status_paths(state.status)
    if actual_paths != set(report_paths):
        raise PublishGitError("integrator report does not match Git status")
    _require_documentation(receipt, report_paths)
    if _diff_is_empty(receipt.checkout, "--cached"):
        raise PublishGitError("staged documentation diff is empty")
    if not _diff_is_empty(receipt.checkout):
        raise PublishGitError("unstaged changes remain")
    if _git_bytes(receipt.checkout, "ls-files", "--others", "--exclude-standard", "-z"):
        raise PublishGitError("untracked changes remain")
    if git_text(receipt.checkout, "write-tree") != expected_tree:
        raise PublishGitError("staged tree does not match the prepared tree")


def common_dir(directory: str | Path) -> Path | None:
    if not Path(directory).is_dir():
        return None
    found = optional_git_text(directory, "rev-parse", "--git-common-dir")
    return (Path(directory) / found).resolve() if found else None


def remote_key(directory: str | Path) -> str | None:
    url = public_remote(optional_git_text(directory, "config", "--get", "remote.origin.url"))
    return normalize_remote(url) if url else None


def destination_is_clear(folder_path: str | None, repo_url: str | None) -> bool:
    folder = common_dir(folder_path) if folder_path else None
    if repo_url:
        key = normalize_remote(repo_url)
        return folder is None or remote_key(folder) == key
    return folder is not None


def destination_matches(
    folder_path: str | None,
    repo_url: str | None,
    target_root: str | Path,
    target_remote: str | None,
) -> bool:
    if not destination_is_clear(folder_path, repo_url):
        return False
    target_key = normalize_remote(target_remote) if target_remote else None
    if repo_url:
        return normalize_remote(repo_url) == target_key
    folder = common_dir(folder_path) if folder_path else None
    return folder is not None and not target_key and folder == common_dir(target_root)


def validate_report(receipt: PublishReceipt, report_paths: Sequence[str], status: bytes) -> None:
    _validate_report_targets(receipt, report_paths)
    _require_documentation(receipt, report_paths)
    if status_paths(status) != set(report_paths):
        raise PublishGitError("integrator report does not match Git status")


def stage_paths(checkout: str | Path, paths: Sequence[str]) -> str:
    staged = subprocess.run(
        [
            *("git", "-C", str(checkout), "update-index"),
            *("--add", "--remove", "--replace", "-z", "--stdin"),
        ],
        input=b"".join(path.encode() + b"\0" for path in paths),
        check=False,
        capture_output=True,
        env=clean_git_env({"GIT_NO_REPLACE_OBJECTS": "1"}),
    )
    if staged.returncode != 0:
        raise PublishGitError("could not stage the reported paths")
    return git_text(checkout, "write-tree")


def filtered_paths(checkout: str | Path, paths: Sequence[str]) -> tuple[str, ...]:
    """Paths whose committed bytes differ from the file, as with Git LFS or encryption."""
    fields = _git_bytes(checkout, "check-attr", "-z", "filter", "--", *paths).split(b"\0")
    rows = zip(fields[::3], fields[2::3], strict=False)
    return tuple(
        os.fsdecode(path) for path, value in rows if value not in {b"unspecified", b"unset"}
    )


def irregular_paths(checkout: str | Path, tree: str, paths: Sequence[str]) -> tuple[str, ...]:
    rows = _git_bytes(checkout, "ls-tree", "-z", "--full-tree", tree, "--", *paths).split(b"\0")
    entries = [os.fsdecode(row).split("\t", 1) for row in rows if row]
    return tuple(path for head, path in entries if head.split()[0] not in _REGULAR_FILE_MODES)


def read_blob(checkout: str | Path, tree: str, path: str) -> bytes | None:
    blob = _run(checkout, "cat-file", "blob", f"{tree}:{path}")
    return blob.stdout if blob.returncode == 0 else None


def _require_oid(value: str, message: str) -> None:
    if not _OID.fullmatch(value):
        raise PublishGitError(message)


def _history(receipt: PublishReceipt) -> str:
    return receipt.worktree.git_dir if receipt.worktree else receipt.checkout


def verify_published_commit(receipt: PublishReceipt, commit: str) -> str:
    history = _history(receipt)
    _require_oid(commit, "published commit is invalid")
    _require_oid(receipt.base_commit, "published commit is not a direct child of the base")
    if receipt.expected_tree is None:
        raise PublishGitError("published commit has the wrong tree")
    _require_oid(receipt.expected_tree, "published commit has the wrong tree")
    if not receipt.branch.startswith("refs/heads/"):
        raise PublishGitError("published commit is not reachable from the recorded branch")
    try:
        tree, parents = _raw_commit_details(history, commit)
    except PublishGitError as error:
        raise PublishGitError("published commit is invalid") from error
    if len(parents) != 1:
        raise PublishGitError("published commit must have exactly one parent")
    if parents[0] != receipt.base_commit:
        raise PublishGitError("published commit is not a direct child of the base")
    if tree != receipt.expected_tree:
        raise PublishGitError("published commit has the wrong tree")
    if receipt.worktree:
        if git_text(history, "show", "-s", "--format=%B", commit) != receipt.worktree.subject:
            raise PublishGitError("published commit has the wrong message")
    elif git_text(history, "show", "-s", "--format=%s", commit) != COMMIT_SUBJECT:
        raise PublishGitError("published commit has the wrong subject")
    refs = (receipt.branch, receipt.worktree.target) if receipt.worktree else (receipt.branch,)
    if not any(
        git_ok(history, "rev-parse", "--verify", f"{ref}^{{commit}}")
        and git_ok(history, "merge-base", "--is-ancestor", commit, ref)
        for ref in refs
    ):
        raise PublishGitError("published commit is not reachable from the recorded branch")
    return commit


def branch_exists(receipt: PublishReceipt) -> bool:
    return git_ok(_history(receipt), "rev-parse", "--verify", "-q", f"{receipt.branch}^{{commit}}")


def branch_tip(receipt: PublishReceipt) -> str | None:
    return _ref_commit(_history(receipt), receipt.branch)


def _ref_commit(history: str, ref: str) -> str | None:
    found = _run(history, "rev-parse", "--verify", "-q", ref)
    if found.returncode not in {0, 1}:
        raise PublishGitError("Git could not read the repository")
    return found.stdout.decode("ascii", "replace").strip() or None


def _is_ancestor(history: str, older: str, newer: str) -> bool:
    status = _run(history, "merge-base", "--is-ancestor", older, newer).returncode
    if status not in {0, 1}:
        raise PublishGitError("Git could not compare the commit with the target")
    return status == 0


def find_prepared_commit(receipt: PublishReceipt) -> str | None:
    """The checked commit, as the branch's tip or already on the target. A commit that is only
    below the tip has something unchecked on top of it."""
    if receipt.worktree is None or receipt.expected_tree is None:
        return None
    history, base = _history(receipt), receipt.base_commit
    tip = branch_tip(receipt)
    candidates = [tip] if tip else []
    if target := target_commit(receipt):
        rows = git_text(history, "rev-list", "--parents", f"{base}..{target}").splitlines()
        candidates += [row.split()[0] for row in rows if row.split()[1:] == [base]]
    for commit in candidates:
        with contextlib.suppress(PublishGitError):
            return verify_published_commit(receipt, commit)
    return None


def _changes_a_published_path(history: str, commit: str, paths: Sequence[str]) -> bool:
    changed = _run(history, "diff", "--name-only", "--no-renames", "-z", f"{commit}^1", commit)
    names = {os.fsdecode(name) for name in changed.stdout.split(b"\0")}
    return changed.returncode == 0 and not names.isdisjoint(paths)


def _same_content(history: str, target: str, commit: str, paths: Sequence[str]) -> bool:
    published, landed = (
        _git_bytes(history, "ls-tree", "-z", "--full-tree", tree, "--", *paths)
        for tree in (commit, target)
    )
    return published == landed


def _same_patches(history: str, target: str, commit: str, base: str) -> bool:
    rows = git_text(history, "cherry", target, commit, base).splitlines()
    return bool(rows) and all(row.startswith("- ") for row in rows)


def target_commit(receipt: PublishReceipt) -> str | None:
    if receipt.worktree is None:
        return None
    return _ref_commit(_history(receipt), receipt.worktree.target)


def _stated_landing(receipt: PublishReceipt, merged_as: str, target: str) -> Landing:
    assert receipt.worktree is not None
    history = _history(receipt)
    _require_oid(merged_as, "merged commit must be a full object ID")
    if not _is_ancestor(history, merged_as, target):
        raise PublishGitError(f"merged commit is not reachable from {receipt.worktree.target}")
    if _is_ancestor(history, merged_as, receipt.base_commit):
        raise PublishGitError("merged commit is older than the publication")
    if not _changes_a_published_path(history, merged_as, receipt.changed_paths):
        raise PublishGitError("merged commit changes none of the published paths")
    return Landing("stated", target)


def find_landing(
    receipt: PublishReceipt, commit: str, *, merged_as: str | None = None
) -> Landing | None:
    """None means that Git showed the commit is not there; not being able to tell raises."""
    if receipt.worktree is None:
        raise PublishGitError("only a worktree publication lands on a target")
    history, target = _history(receipt), target_commit(receipt)
    if target is None:
        raise PublishGitError(
            f"target ref is missing: {receipt.worktree.target}; name the new one with --target"
        )
    if merged_as is not None:
        return _stated_landing(receipt, merged_as, target)
    if _is_ancestor(history, commit, target):
        return Landing("commit", target)
    if _same_patches(history, target, commit, receipt.base_commit):
        return Landing("equivalent", target)
    if _same_content(history, target, commit, receipt.changed_paths):
        return Landing("content", target)
    if git_text(history, "rev-parse", "--is-shallow-repository") == "true":
        raise PublishGitError("the clone is shallow, so its history may hide the commit")
    return None


def has_landed(receipt: PublishReceipt) -> bool:
    """Whether any commit made for the receipt is on the target; raises when Git cannot tell."""
    if receipt.outcome != "changed":
        return False
    commit = receipt.commit or find_prepared_commit(receipt)
    if commit is None:
        commit = branch_tip(receipt)
        if commit == receipt.base_commit:
            return False
        if commit is None:
            raise PublishGitError("the branch is gone, so a commit on it may have landed")
    if find_landing(receipt, commit) is not None:
        return True
    history, target = _history(receipt), target_commit(receipt)
    assert target is not None
    if not _same_content(history, target, receipt.base_commit, receipt.changed_paths):
        raise PublishGitError(
            "the target changed a published file since, which can hide a squash or rebase"
        )
    return False


def can_abandon(receipt: PublishReceipt) -> bool:
    try:
        require_clean_base(
            receipt.checkout,
            branch=receipt.branch,
            head=receipt.base_commit,
        )
    except PublishGitError:
        return False
    return receipt.state == "begun"
