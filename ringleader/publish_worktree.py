from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import harvests, registry
from .gitinfo import normalize_remote, public_remote
from .memory_types import MemoryOrigin
from .publish_checks import CheckCode, added_text, find_failure, missing_check
from .publish_git import (
    COMMIT_SUBJECT,
    Landing,
    PublishGitError,
    common_dir,
    find_prepared_commit,
    git_ok,
    git_text,
    inspect_checkout,
    operation_in_progress,
    optional_git_text,
    read_blob,
    read_report_paths,
    read_status,
    require_clean_base,
    run_unattended,
    stage_paths,
    target_commit,
    validate_prepared_changes,
    validate_report,
)
from .publish_state import (
    MAX_BYTES,
    MAX_ITEMS,
    LiveSessions,
    PublicationOpen,
    PublishReceipt,
    PublishStateError,
    WorktreeClaim,
    begin_publish,
    consume_publish,
    list_receipts,
    load_worktree_receipt,
    prepare_publish,
    record_commit,
    release_worktree_receipt,
)

GIT_SECONDS = 600.0
_NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0"}

type RefusalCode = (
    CheckCode
    | Literal[
        "not-a-worktree",
        "main-checkout",
        "dirty-worktree",
        "operation-in-progress",
        "worktree-busy",
        "path-exists",
        "path-in-checkout",
        "bad-branch",
        "branch-exists",
        "unknown-base",
        "unknown-target",
        "base-not-in-target",
        "bundle-in-checkout",
        "recovery-required",
        "state-changed",
        "git-failed",
        "worktree-missing",
        "worktree-changed",
        "bad-report",
        "commit-failed",
        "commit-altered",
    ]
)
type RetainedCode = (
    CheckCode
    | Literal[
        "unknown-item",
        "memory-harvest",
        "unclear-destination",
        "other-repository",
        "claimed",
        "too-large",
        "over-limit",
    ]
)
type SettleStatus = Literal["published", "open", "unfinished", "blocked"]


class WorktreeRefused(Exception):
    def __init__(self, code: RefusalCode, message: str, paths: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.paths = tuple(paths)


@dataclass(frozen=True)
class Retained:
    harvest_id: str
    session_id: str | None
    code: RetainedCode
    message: str


@dataclass(frozen=True)
class BeginRequest:
    registry_path: str
    bundle: Path
    worktree: Path | None = None
    create: Path | None = None
    repo: Path | None = None
    base: str | None = None
    branch: str | None = None
    target: str | None = None
    subject: str = COMMIT_SUBJECT
    tokens: tuple[str, ...] = ()
    checks: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class BeginResult:
    receipt: PublishReceipt | None
    retained: tuple[Retained, ...]
    problems: tuple[harvests.HarvestProblem, ...]


@dataclass(frozen=True)
class Settlement:
    receipt: PublishReceipt
    status: SettleStatus
    message: str | None = None
    landing: Landing | None = None
    target_commit: str | None = None
    live_sessions: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Repository:
    git_dir: Path
    checkouts: tuple[Path, ...]
    remote: str | None

    @property
    def root(self) -> str:
        return str(self.checkouts[0])

    @property
    def key(self) -> str:
        return self.remote or self.root


@dataclass(frozen=True)
class _Place:
    repository: _Repository
    checkout: Path
    base: str
    branch: str
    target: str
    action: Literal["create", "switch", "keep"]


def _remote(directory: str | Path) -> str | None:
    url = public_remote(optional_git_text(directory, "config", "--get", "remote.origin.url"))
    return normalize_remote(url) if url else None


def _repository(directory: Path) -> _Repository:
    git_dir = common_dir(directory)
    if git_dir is None:
        raise WorktreeRefused("not-a-worktree", f"not a Git repository: {directory}")
    listing = git_text(git_dir, "worktree", "list", "--porcelain").splitlines()
    prefix = "worktree "
    checkouts = tuple(
        Path(line.removeprefix(prefix)) for line in listing if line.startswith(prefix)
    )
    return _Repository(git_dir, checkouts, _remote(git_dir))


def _tracked_branch(git_dir: Path, name: str) -> str | None:
    if name.startswith("-"):
        return None
    ref = optional_git_text(git_dir, "rev-parse", "--symbolic-full-name", name)
    return ref if ref and ref.startswith(("refs/heads/", "refs/remotes/")) else None


def _target(git_dir: Path, requested: str | None, base: str | None) -> str:
    if requested is not None:
        found = _tracked_branch(git_dir, requested)
    else:
        found = (_tracked_branch(git_dir, base) if base else None) or _tracked_branch(
            git_dir, "refs/remotes/origin/HEAD"
        )
    if found is None:
        raise WorktreeRefused(
            "unknown-target", "name the branch the commit has to reach with --target"
        )
    return found


def _new_branch(git_dir: Path, requested: str | None) -> str:
    name = requested or f"harvest-docs-{uuid.uuid4().hex[:8]}"
    ref = f"refs/heads/{name}"
    if name.startswith("-") or name == "HEAD" or not git_ok(git_dir, "check-ref-format", ref):
        raise WorktreeRefused("bad-branch", "not a valid branch name")
    if git_ok(git_dir, "show-ref", "--verify", "--quiet", ref):
        raise WorktreeRefused("branch-exists", f"branch already exists: {name}")
    return ref


def _is_root(checkout: Path) -> bool:
    if not checkout.is_dir():
        return False
    root = optional_git_text(checkout, "rev-parse", "--show-toplevel")
    return root is not None and Path(root).resolve() == checkout


def _named_worktree(path: Path, request: BeginRequest) -> _Place:
    checkout = path.resolve()
    if not _is_root(checkout):
        raise WorktreeRefused("not-a-worktree", f"not the root of a Git worktree: {path}")
    repository = _repository(checkout)
    if (checkout / git_text(checkout, "rev-parse", "--git-dir")).resolve() == repository.git_dir:
        raise WorktreeRefused("main-checkout", "this is the main checkout, not a linked worktree")
    if operation_in_progress(checkout):
        raise WorktreeRefused("operation-in-progress", "the worktree has an operation in progress")
    if read_status(checkout):
        raise WorktreeRefused("dirty-worktree", "the worktree has uncommitted changes")
    base = optional_git_text(checkout, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    if base is None:
        raise WorktreeRefused("unknown-base", "the worktree has no commit")
    target = _target(repository.git_dir, request.target, None)
    current = optional_git_text(checkout, "symbolic-ref", "-q", "HEAD")
    keep = request.branch is not None and current == f"refs/heads/{request.branch}" != target
    branch = str(current) if keep else _new_branch(repository.git_dir, request.branch)
    return _Place(repository, checkout, base, branch, target, "keep" if keep else "switch")


def _new_worktree(path: Path, request: BeginRequest) -> _Place:
    assert request.repo is not None
    assert request.base is not None
    checkout = path.resolve()
    repository = _repository(request.repo)
    if path.is_symlink() or path.exists():
        raise WorktreeRefused("path-exists", f"path already exists: {path}")
    inside = checkout.is_relative_to(repository.git_dir) or any(
        checkout.is_relative_to(root) and not git_ok(root, "check-ignore", "-q", str(checkout))
        for root in repository.checkouts
        if root != repository.git_dir
    )
    if inside:
        raise WorktreeRefused(
            "path-in-checkout", "the new worktree would show up as untracked files in a checkout"
        )
    base = (
        None
        if request.base.startswith("-")
        else optional_git_text(
            repository.git_dir, "rev-parse", "--verify", "-q", f"{request.base}^{{commit}}"
        )
    )
    if base is None:
        raise WorktreeRefused("unknown-base", f"base does not name a commit: {request.base}")
    target = _target(repository.git_dir, request.target, request.base)
    branch = _new_branch(repository.git_dir, request.branch)
    return _Place(repository, checkout, base, branch, target, "create")


def _place(request: BeginRequest) -> _Place:
    if request.worktree is not None:
        place = _named_worktree(request.worktree, request)
    else:
        assert request.create is not None
        place = _new_worktree(request.create, request)
    if not git_ok(
        place.repository.git_dir, "merge-base", "--is-ancestor", place.base, place.target
    ):
        raise WorktreeRefused(
            "base-not-in-target",
            f"the base holds commits that are not in {place.target}; the branch would carry them",
        )
    bundle = request.bundle.resolve()
    if any(bundle.is_relative_to(root) for root in (place.checkout, *place.repository.checkouts)):
        raise WorktreeRefused("bundle-in-checkout", "write the bundle outside every checkout")
    return place


def _destination(
    item: harvests.Harvest, repository: _Repository
) -> Literal["here", "elsewhere", "unclear"]:
    folder = common_dir(item.folder_path) if item.folder_path else None
    in_repository = folder == repository.git_dir
    if item.repo_url:
        if item.repo_key != repository.remote:
            return "unclear" if in_repository else "elsewhere"
        agrees = folder is None or in_repository or _remote(folder) == repository.remote
        return "here" if agrees else "unclear"
    if folder is None:
        return "unclear"
    return "here" if in_repository else "elsewhere"


def _refuse_item(
    item: harvests.Harvest, destination: str, claimed: set[str]
) -> tuple[RetainedCode, str] | None:
    if destination == "elsewhere":
        return "other-repository", "belongs to another repository"
    if isinstance(item.origin, MemoryOrigin):
        return "memory-harvest", "memory harvests are published from their assigned checkout"
    if destination == "unclear":
        return "unclear-destination", "the recorded remote and folder do not name one repository"
    if item.token in claimed:
        return "claimed", "already part of another publication"
    if item.content_bytes > MAX_BYTES:
        return "too-large", f"exceeds {MAX_BYTES} UTF-8 bytes"
    return None


def select_harvests(
    request: BeginRequest, repository: _Repository, items: Sequence[harvests.Harvest]
) -> tuple[list[harvests.Harvest], list[Retained]]:
    receipts, _ = list_receipts()
    claimed = {item.token for receipt in receipts for item in receipt.items}
    pending = sorted(items, key=lambda item: (item.harvested_at or "", item.harvest_id))
    named = set(request.tokens)
    known = {item.token for item in pending}
    retained = [
        Retained(token.rpartition(":")[0] or token, None, "unknown-item", "not in the queue")
        for token in request.tokens
        if token not in known
    ]
    selected: list[harvests.Harvest] = []
    size = 0

    def keep(item: harvests.Harvest, code: RetainedCode, message: str) -> None:
        retained.append(Retained(item.harvest_id, item.session_id, code, message))

    for item in pending:
        if named and item.token not in named:
            continue
        destination = _destination(item, repository)
        if destination == "elsewhere" and not named:
            continue
        refusal = _refuse_item(item, destination, claimed)
        if refusal is not None:
            keep(item, *refusal)
        elif len(selected) == MAX_ITEMS or size + item.content_bytes > MAX_BYTES:
            keep(item, "over-limit", "left for a later publication")
        elif failure := find_failure(f"{item.name}\n{item.content}", request.checks):
            keep(item, failure.code, failure.message)
        else:
            selected.append(item)
            size += item.content_bytes
    return selected, retained


def _open_branch(place: _Place) -> None:
    name = place.branch.removeprefix("refs/heads/")
    if place.action == "create":
        command = ("worktree", "add", "--no-track", "-b", name, str(place.checkout), place.base)
        run_unattended(
            ["git", "-C", str(place.repository.git_dir), *command],
            timeout=GIT_SECONDS,
            env=_NO_PROMPT,
        )
    elif place.action == "switch":
        run_unattended(
            ["git", "-C", str(place.checkout), "switch", "-q", "--no-track", "-c", name],
            timeout=GIT_SECONDS,
            env=_NO_PROMPT,
        )
    try:
        require_clean_base(place.checkout, branch=place.branch, head=place.base)
    except PublishGitError as error:
        if place.action == "create":
            _remove_new_worktree(place)
        left = f"; left in place: {place.checkout}" if place.checkout.exists() else ""
        raise WorktreeRefused("git-failed", f"could not open the branch: {error}{left}") from error


def _remove_new_worktree(place: _Place) -> None:
    git_dir = place.repository.git_dir
    git_ok(git_dir, "worktree", "remove", str(place.checkout))
    if not place.checkout.exists():
        git_ok(git_dir, "update-ref", "-d", place.branch, place.base)


def begin(request: BeginRequest) -> BeginResult:
    if failure := missing_check(request.checks):
        raise WorktreeRefused(failure.code, failure.message)
    place = _place(request)
    receipts, problems = list_receipts()
    if problems:
        raise WorktreeRefused(
            "recovery-required", "a publish receipt is unreadable; run rl harvests recover --json"
        )
    if any(
        receipt.checkout == str(place.checkout) and receipt.state != "committed"
        for receipt in receipts
    ):
        raise WorktreeRefused("worktree-busy", "the worktree already has an open publication")
    pending = harvests.pending_snapshot(request.registry_path)
    selected, retained = select_harvests(request, place.repository, pending.items)
    if not selected:
        return BeginResult(None, tuple(retained), pending.problems)
    try:
        receipt = begin_publish(
            repo_key=place.repository.key,
            checkout=str(place.checkout),
            branch=place.branch,
            base_commit=place.base,
            registry_path=request.registry_path,
            tokens=[item.token for item in selected],
            bundle_path=request.bundle,
            worktree=WorktreeClaim(
                repository=place.repository.root,
                git_dir=str(place.repository.git_dir),
                target=place.target,
                subject=request.subject,
                checks=request.checks,
            ),
        )
    except PublishStateError as error:
        raise WorktreeRefused("state-changed", str(error)) from error
    try:
        _open_branch(place)
    except WorktreeRefused:
        release_worktree_receipt(receipt.receipt_id)
        request.bundle.unlink(missing_ok=True)
        raise
    return BeginResult(receipt, tuple(retained), pending.problems)


def _require_worktree(receipt: PublishReceipt, claim: WorktreeClaim) -> bytes:
    checkout = Path(receipt.checkout)
    if not _is_root(checkout) or common_dir(checkout) != Path(claim.git_dir):
        raise WorktreeRefused("worktree-missing", "the worktree is gone; release the receipt")
    try:
        state = inspect_checkout(receipt.checkout)
    except PublishGitError as error:
        raise WorktreeRefused("worktree-changed", str(error)) from error
    if (state.branch, state.head) != (receipt.branch, receipt.base_commit):
        raise WorktreeRefused("worktree-changed", "the worktree left the recorded branch or base")
    return state.status


def _check_tree(
    receipt: PublishReceipt, claim: WorktreeClaim, tree: str, paths: Sequence[str]
) -> None:
    before = {path: read_blob(receipt.checkout, receipt.base_commit, path) for path in paths}
    after = {path: read_blob(receipt.checkout, tree, path) for path in paths}
    new_names = [path for path in paths if before[path] is None]
    if failure := find_failure("\n".join((claim.subject, *new_names)), claim.checks):
        raise WorktreeRefused(failure.code, f"commit subject or new file names: {failure.message}")
    for path in paths:
        text = added_text(before[path] or "", after[path] or "")
        if text and (failure := find_failure(text, claim.checks)):
            raise WorktreeRefused(failure.code, failure.message, (path,))


def commit(receipt_id: str, report: Path) -> PublishReceipt:
    receipt, claim = load_worktree_receipt(receipt_id)
    if receipt.state == "committed":
        return receipt
    if receipt.state == "finishing":
        raise PublishStateError("receipt is already being consumed; settle it")
    if found := find_prepared_commit(receipt):
        return record_commit(receipt_id, found)
    status = _require_worktree(receipt, claim)
    try:
        paths = read_report_paths(report)
        validate_report(receipt, paths, status)
        tree = stage_paths(receipt.checkout, paths)
        validate_prepared_changes(receipt, paths, tree)
    except PublishGitError as error:
        raise WorktreeRefused("bad-report", str(error)) from error
    _check_tree(receipt, claim, tree, paths)
    prepared = prepare_publish(
        receipt_id, outcome="changed", expected_tree=tree, changed_paths=paths
    )
    run_unattended(
        ["git", "-C", receipt.checkout, "commit", "-q", "-m", claim.subject],
        timeout=GIT_SECONDS,
        env=_NO_PROMPT,
    )
    found = find_prepared_commit(prepared)
    if found is not None:
        return record_commit(receipt_id, found)
    if optional_git_text(receipt.checkout, "rev-parse", receipt.branch) == receipt.base_commit:
        raise WorktreeRefused(
            "commit-failed", "Git made no commit; a hook, the identity or signing refused it"
        )
    raise WorktreeRefused(
        "commit-altered", "the commit differs from the checked text; a hook changed it"
    )


def _consume(receipt: PublishReceipt, merged_as: str | None) -> Settlement:
    compared = target_commit(receipt)
    try:
        result = consume_publish(receipt.receipt_id, commit=receipt.commit, merged_as=merged_as)
    except PublicationOpen as error:
        return Settlement(receipt, "open", str(error), target_commit=compared)
    except LiveSessions as error:
        message = "a session these harvests came from is not archived yet"
        return Settlement(
            receipt, "blocked", message, target_commit=compared, live_sessions=error.session_ids
        )
    landing = result.landing
    return Settlement(
        receipt,
        "published",
        landing=landing,
        target_commit=landing.target_commit if landing else None,
    )


def _settle(receipt: PublishReceipt, merged_as: str | None = None) -> Settlement:
    try:
        if receipt.state == "prepared" and receipt.outcome == "changed":
            found = find_prepared_commit(receipt)
            if found is None:
                return Settlement(receipt, "unfinished", "no verified commit was made")
            receipt = record_commit(receipt.receipt_id, found)
        if receipt.state == "begun":
            return Settlement(receipt, "unfinished", "no commit was made")
        return _consume(receipt, merged_as)
    except (OSError, ValueError, PublishStateError, PublishGitError) as error:
        return Settlement(receipt, "blocked", str(error))


def settle(
    registry_path: str, *, receipt_id: str | None = None, merged_as: str | None = None
) -> list[Settlement]:
    if receipt_id is not None:
        return [_settle(load_worktree_receipt(receipt_id)[0], merged_as)]
    receipts, _ = list_receipts()
    return [
        _settle(receipt)
        for receipt in receipts
        if receipt.worktree and registry.owner_matches(receipt.registry_path, registry_path)
    ]
