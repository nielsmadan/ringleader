from __future__ import annotations

import argparse
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .. import contract_io
from ..contract import CONTRACT_VERSION
from ..harvests import HarvestProblem
from ..publish_checks import parse_check
from ..publish_git import COMMIT_SUBJECT, branch_exists
from ..publish_state import (
    PublishReceipt,
    ReceiptProblem,
    list_receipts,
    load_receipt,
)
from ..publish_worktree import (
    BeginRequest,
    Retained,
    Settlement,
    WorktreeRefused,
    begin,
    commit,
    release,
    settle,
)
from . import default_registry

_PROG = "rl harvests worktree"
# Set inside a Git hook; they would point every command at the hook's own repository.
_GIT_LOCATION = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_WORK_TREE",
)


def _document(kind: str, **fields: Any) -> dict[str, Any]:
    return {"version": CONTRACT_VERSION, "kind": f"harvest-worktree-{kind}", **fields}


def _publication(receipt: PublishReceipt) -> dict[str, Any]:
    claim = receipt.worktree
    assert claim is not None
    return {
        "receiptId": receipt.receipt_id,
        "state": receipt.state,
        "outcome": receipt.outcome,
        "createdAt": receipt.created_at,
        "repository": {
            "key": receipt.repo_key,
            "path": claim.repository,
            "gitDir": claim.git_dir,
        },
        "worktree": receipt.checkout,
        "worktreeExists": Path(receipt.checkout).is_dir(),
        "branch": receipt.branch.removeprefix("refs/heads/"),
        "branchExists": Path(claim.git_dir).is_dir() and branch_exists(receipt),
        "base": receipt.base_commit,
        "target": claim.target,
        "subject": claim.subject,
        "commit": receipt.commit,
        "changedPaths": list(receipt.changed_paths),
        "harvests": [
            {"harvestId": item.harvest_id, "sessionId": item.session_id, "token": item.token}
            for item in receipt.items
        ],
    }


def _retained(item: Retained) -> dict[str, Any]:
    return {
        "harvestId": item.harvest_id,
        "sessionId": item.session_id,
        "code": item.code,
        "message": item.message,
    }


def _refusal(
    kind: str, error: WorktreeRefused, publication: dict[str, Any] | None
) -> dict[str, Any]:
    return _document(
        kind,
        status="refused",
        code=error.code,
        message=str(error),
        paths=list(error.paths),
        publication=publication,
    )


def _problems(found: Iterable[ReceiptProblem | HarvestProblem]) -> list[dict[str, str]]:
    return [{"path": str(problem.path), "message": problem.message} for problem in found]


def _settlement(item: Settlement) -> dict[str, Any]:
    return {
        "status": item.status,
        "message": item.message,
        "targetCommit": item.target_commit,
        "landedAs": item.landing.how if item.landing else None,
        "liveSessions": list(item.live_sessions),
        "changedHarvests": list(item.changed),
        "publication": _publication(item.receipt),
    }


def _check(value: str) -> tuple[str, ...]:
    try:
        return parse_check(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not a command: {error}") from error


def _subject(value: str) -> str:
    if value != value.strip() or not value.isprintable() or not value or value.startswith("#"):
        raise argparse.ArgumentTypeError("needs one plain line that does not start with #")
    return value


def _parser(name: str, description: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=f"{_PROG} {name}", description=description)
    ap.add_argument("--json", action="store_true", help="accepted; the output is always JSON")
    return ap


def _cmd_begin(argv: list[str]) -> int:
    ap = _parser(
        "begin",
        "Claim one repository's pending session harvests and open a new branch in a worktree.",
    )
    place = ap.add_mutually_exclusive_group(required=True)
    place.add_argument("--worktree", type=Path, help="an existing clean linked worktree")
    place.add_argument("--create", type=Path, metavar="PATH", help="make a worktree at PATH")
    ap.add_argument("--repo", type=Path, help="with --create: any checkout of the repository")
    ap.add_argument("--base", help="with --create: the branch or commit to start from")
    ap.add_argument("--branch", help="name of the new branch (default: harvest-docs-<id>)")
    ap.add_argument(
        "--target",
        help="branch the commit has to reach to count as published "
        "(default: --base when it is a branch, else origin's default branch)",
    )
    ap.add_argument("--subject", type=_subject, default=COMMIT_SUBJECT, help="commit subject")
    ap.add_argument("--bundle", type=Path, required=True, help="file to write the harvests to")
    ap.add_argument("--item", action="append", default=[], metavar="TOKEN", help="only this one")
    ap.add_argument(
        "--check",
        action="append",
        default=[],
        type=_check,
        metavar="COMMAND",
        help="extra check: gets the text on stdin and accepts it with exit 0",
    )
    ap.add_argument("--registry", type=Path, default=default_registry())
    args = ap.parse_args(argv)
    if args.create and not (args.repo and args.base):
        ap.error("--create needs --repo and --base")
    if args.worktree and (args.repo or args.base):
        ap.error("--repo and --base go with --create")
    request = BeginRequest(
        registry_path=str(args.registry),
        bundle=args.bundle,
        worktree=args.worktree,
        create=args.create,
        repo=args.repo,
        base=args.base,
        branch=args.branch,
        target=args.target,
        subject=args.subject,
        tokens=tuple(args.item),
        checks=tuple(args.check),
    )

    def work() -> dict[str, Any]:
        try:
            result = begin(request)
        except WorktreeRefused as error:
            return _refusal("begin", error, None)
        return _document(
            "begin",
            status="begun" if result.receipt else "empty",
            publication=_publication(result.receipt) if result.receipt else None,
            bundle=str(args.bundle.resolve()) if result.receipt else None,
            retained=[_retained(item) for item in result.retained],
            problems=_problems(result.problems),
        )

    return contract_io.run_json(work)


def _cmd_commit(argv: list[str]) -> int:
    ap = _parser("commit", "Check the reported documentation changes and commit them.")
    ap.add_argument("receipt_id")
    ap.add_argument("--report", type=Path, required=True, help="changed paths, one per line")
    args = ap.parse_args(argv)

    def work() -> dict[str, Any]:
        try:
            receipt = commit(args.receipt_id, args.report)
        except WorktreeRefused as error:
            return _refusal("commit", error, _publication(load_receipt(args.receipt_id)))
        return _document("commit", status="committed", publication=_publication(receipt))

    return contract_io.run_json(work)


def _cmd_settle(argv: list[str]) -> int:
    ap = _parser(
        "settle",
        "Finish interrupted publications and consume the harvests of those that have landed.",
    )
    ap.add_argument("receipt_id", nargs="?")
    ap.add_argument(
        "--merged-as",
        metavar="COMMIT",
        help="with a receipt: the commit on the target that carries the reviewed text",
    )
    ap.add_argument(
        "--target", help="with a receipt: the branch to compare with from now on, after a rename"
    )
    ap.add_argument("--registry", type=Path, default=default_registry())
    args = ap.parse_args(argv)
    if (args.merged_as or args.target) and not args.receipt_id:
        ap.error("--merged-as and --target need a receipt")

    def work() -> dict[str, Any]:
        try:
            settled = settle(
                str(args.registry),
                receipt_id=args.receipt_id,
                merged_as=args.merged_as,
                target=args.target,
            )
        except WorktreeRefused as error:
            return _refusal("settle", error, _publication(load_receipt(args.receipt_id)))
        return _document(
            "settle",
            results=[_settlement(item) for item in settled],
            problems=_problems(list_receipts()[1]),
        )

    return contract_io.run_json(work)


def _cmd_release(argv: list[str]) -> int:
    ap = _parser(
        "release",
        "Give the harvests of a rejected, abandoned or dead publication back to the queue.",
    )
    ap.add_argument("receipt_id")
    ap.add_argument(
        "--not-landed",
        action="store_true",
        help="you state that the text is not on the target; needed only when Git cannot tell",
    )
    args = ap.parse_args(argv)

    def work() -> dict[str, Any]:
        try:
            receipt = release(args.receipt_id, not_landed=args.not_landed)
        except WorktreeRefused as error:
            return _refusal("release", error, _publication(load_receipt(args.receipt_id)))
        return _document("release", status="released", publication=_publication(receipt))

    return contract_io.run_json(work)


_ACTIONS = {
    "begin": _cmd_begin,
    "commit": _cmd_commit,
    "settle": _cmd_settle,
    "release": _cmd_release,
}
SUBCOMMANDS: tuple[str, ...] = tuple(_ACTIONS)


def cmd_worktree(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog=_PROG,
        description="Publish session harvests on a branch in a Git worktree, without questions.",
    )
    ap.add_argument("action", choices=SUBCOMMANDS)
    args = ap.parse_args(argv[:1])
    for name in _GIT_LOCATION:
        os.environ.pop(name, None)
    return _ACTIONS[args.action](argv[1:])
