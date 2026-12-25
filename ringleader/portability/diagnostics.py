from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Any

from .operations import OperationStore
from .service import ConversionService


def compatibility_rows(worker: ConversionService, cwd: Path) -> list[dict[str, Any]]:
    rows = []
    for agent in worker.adapters.agents():
        try:
            roots = worker.adapters.roots(agent, cwd)
            result = worker.adapters.writer(agent).inspect_target(roots, worker.runner)
            rows.append(
                {
                    "agent": agent,
                    "supported": result.supported,
                    "profile": result.profile.name if result.profile else None,
                    "diagnostics": [*result.diagnostics, *result.warnings],
                    "needs_verification": result.needs_verification,
                }
            )
        except (
            OSError,
            ValueError,
            RuntimeError,
            TypeError,
            LookupError,
            subprocess.SubprocessError,
        ) as exc:
            rows.append(
                {
                    "agent": agent,
                    "supported": False,
                    "profile": None,
                    "diagnostics": [str(exc)],
                    "needs_verification": False,
                }
            )
    return rows


def _private_problem(store: OperationStore, identifier: str, state: str, error: str | None) -> str:
    discarded = store.is_discarded(identifier)
    if discarded:
        problem: str | None = "discarded, but private files are left"
    else:
        problem = "a finished fork's private copy is still stored" if state == "complete" else error
    advice = (
        "end it with" if discarded or state == "unreadable" else "repeat the fork, or end it with"
    )
    command = (
        f"rl session fork-checkpoint-discard --operations {shlex.quote(str(store.root))} "
        f"--operation-id {identifier}"
    )
    return "; ".join(filter(None, (problem, f"{advice}: {command}")))


def unfinished_rows(worker: ConversionService) -> list[dict[str, Any]]:
    rows = []
    store = worker.store
    for identifier in store.ids():
        state: str = "unreadable"
        private = kept_copy = False
        try:
            private = store.is_private(identifier)
            kept_copy = private and store.has_copy(identifier)
            operation = store.load(identifier)
            state, error = operation.state, operation.last_error
        except (OSError, ValueError, RuntimeError, TypeError, LookupError) as exc:
            error = str(exc)
        if state not in ("complete", "rolled_back") or kept_copy:
            problem = _private_problem(store, identifier, state, error) if private else error
            rows.append({"id": identifier, "state": state, "error": problem})
    return rows
