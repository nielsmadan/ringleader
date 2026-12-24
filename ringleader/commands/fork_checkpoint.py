from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Never

from ..portability import codex_checkpoint, pi_checkpoint
from ..portability.checkpoint import CheckpointRefusal, CheckpointRequest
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
    try:
        request = CheckpointRequest(**vars(parser.parse_args(argv)))
    except CheckpointRefusal as exc:
        return _refuse(exc.code, str(exc), exit_code=2)
    writers = {"codex": codex_checkpoint.fork_checkpoint, "pi": pi_checkpoint.fork_checkpoint}
    if request.source_agent not in writers:
        return _refuse("unsupported_harness", "Only Pi and Codex are supported")
    try:
        result = writers[request.source_agent](request)
    except CheckpointRefusal as exc:
        return _refuse(exc.code, str(exc))
    except (OSError, ValueError, sqlite3.Error, RegistryConflict) as exc:
        return _refuse("publication_failed", str(exc))
    print(json.dumps({"version": 1, **asdict(result)}))
    return 0
