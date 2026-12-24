from __future__ import annotations

import os
import shlex
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .compaction.redact import redact
from .publish_git import run_unattended

CHECK_SECONDS = 120.0

type CheckCode = Literal["secret-found", "check-refused", "check-failed"]


@dataclass(frozen=True)
class CheckFailure:
    code: CheckCode
    message: str


def parse_check(value: str) -> tuple[str, ...]:
    """The command as an argument list. The program is made absolute, so a later run from
    another directory or with another PATH starts the same one."""
    argv = shlex.split(value)
    if not argv:
        raise ValueError("a check needs a command")
    program = shutil.which(argv[0])
    return (os.path.abspath(program) if program else argv[0], *argv[1:])


def missing_check(checks: Iterable[Sequence[str]]) -> CheckFailure | None:
    for check in checks:
        if shutil.which(check[0]) is None:
            return CheckFailure("check-failed", f"check {Path(check[0]).name} cannot be started")
    return None


def find_failure(
    text: str, checks: Iterable[Sequence[str]], *, timeout: float = CHECK_SECONDS
) -> CheckFailure | None:
    if redact(text)[1]:
        return CheckFailure("secret-found", "the text looks like it holds a secret")
    for check in checks:
        name = Path(check[0]).name
        status = run_unattended(check, timeout=timeout, stdin=text.encode("utf-8", "replace"))
        if status is None or status < 0:
            return CheckFailure("check-failed", f"check {name} did not finish")
        if status:
            return CheckFailure("check-refused", f"check {name} refused the text")
    return None


def added_text(before: str, after: str) -> str:
    known = set(before.splitlines())
    return "\n".join(line for line in after.splitlines() if line not in known)
