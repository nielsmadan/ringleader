from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Never

from ..portability import claude_checkpoint, codex_checkpoint, pi_checkpoint
from ..portability.checkpoint import CheckpointRefusal, CheckpointRequest, discard_checkpoint
from ..registry import RegistryConflict


def _refuse(code: str, message: str, *, exit_code: int = 1) -> int:
    print(
        json.dumps({"version": 1, "status": "refused", "error": {"code": code, "message": message}})
    )
    return exit_code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise CheckpointRefusal("invalid_request", message)


def cmd_fork_checkpoint(argv: list[str]) -> int:
    parser = _Parser(prog="rl session fork-checkpoint", allow_abbrev=False)
    for flag in ("source-home", "destination-home", "destination-cwd", "verified", "operations"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    for flag in (
        "source-file",
        "source-agent",
        "source-id",
        "source-sha256",
        "operation-id",
        "destination-provider",
        "destination-model",
    ):
        parser.add_argument(f"--{flag}", required=True)
    parser.add_argument("--title", default=None)
    try:
        request = CheckpointRequest(**vars(parser.parse_args(argv)))
    except CheckpointRefusal as exc:
        return _refuse(exc.code, str(exc), exit_code=2)
    writers = {
        "claude": claude_checkpoint.fork_checkpoint,
        "claude-code": claude_checkpoint.fork_checkpoint,
        "codex": codex_checkpoint.fork_checkpoint,
        "pi": pi_checkpoint.fork_checkpoint,
    }
    if request.source_agent not in writers:
        return _refuse("unsupported_harness", "Only Claude Code, Pi and Codex are supported")
    try:
        result = writers[request.source_agent](request)
    except CheckpointRefusal as exc:
        return _refuse(exc.code, str(exc))
    except (OSError, ValueError, sqlite3.Error, RegistryConflict) as exc:
        return _refuse("publication_failed", str(exc))
    print(json.dumps({"version": 1, **asdict(result)}))
    return 0


def cmd_fork_checkpoint_discard(argv: list[str]) -> int:
    parser = _Parser(prog="rl session fork-checkpoint-discard", allow_abbrev=False)
    parser.add_argument("--operations", type=Path, required=True)
    parser.add_argument("--operation-id", required=True)
    try:
        args = parser.parse_args(argv)
        result = discard_checkpoint(args.operations, args.operation_id)
    except CheckpointRefusal as exc:
        return _refuse(exc.code, str(exc), exit_code=2 if exc.code == "invalid_request" else 1)
    print(json.dumps({"version": 1, **asdict(result)}))
    return 0
