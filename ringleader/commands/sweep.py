"""Archive sessions marked `finishOnExit`, once their transcript stops changing.

A transcript cannot be moved while its agent is still running: agents open, append
and close per turn, so a move is silently undone by the next write recreating the
file. The sweep therefore waits for quiet before archiving.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from datetime import UTC, datetime
from typing import Any

from .. import codex_history, errorlog, lifecycle, registry, scanner, stateio
from ..paths import archive_root
from ..session_env import current_session
from ..usage import codex_capture
from . import default_registry

QUIET_TIMEOUT = 3.0
QUIET_INTERVAL = 0.25

# Per an agent survey of 2026-08-28,
# Claude Code and Codex both put the id in a top-level "session_id" field, with a
# near-identical flat schema. "sessionId" is accepted defensively alongside it but
# is unverified against any real agent's payload. A nested "payload.session_id" is
# deliberately NOT accepted: ringleader/sources/codex.py notes that field names the
# *root* thread for a subagent rollout, not the exiting session — trusting it here
# could silently archive the wrong session.
_SESSION_ID_KEYS = ("session_id", "sessionId")


def _session_id_from_hook_payload(raw: str) -> str | None:
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    for key in _SESSION_ID_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def wait_until_quiet(path: str, *, timeout: float = QUIET_TIMEOUT) -> None:
    """Block until two consecutive mtime samples match, or `timeout` elapses."""
    deadline = time.monotonic() + timeout
    last = lifecycle.mtime(path)
    while time.monotonic() < deadline:
        time.sleep(QUIET_INTERVAL)
        now = lifecycle.mtime(path)
        if now == last:
            return
        last = now


@codex_history.reuse_headers()
def _archive(reg: dict[str, Any], threads: list[dict[str, Any]], registry_path: str) -> int:
    failed = 0
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    saved = False
    try:
        with stateio.sigterm_deferred():
            for t in codex_history.archive_order(reg, threads):
                try:
                    result = lifecycle.archive_thread(
                        reg,
                        t,
                        archive_root_path=str(archive_root()),
                        now_iso=datetime.now(UTC).isoformat(),
                    )
                # OSError too: the sweep runs unattended inside roundup, where a failed move
                # must not abort the prune and enrich phases that follow it
                except (RuntimeError, OSError) as e:
                    stderr_lines.append(f"rl-sweep: {t['sessionId']}: {e}")
                    failed += 1
                    continue
                for warning in result.warnings:
                    stderr_lines.append(f"rl-sweep: {warning}")
                stdout_lines.append(f"archived {t['sessionId']} -> {result.path}")
            if threads:
                registry.commit_registry(registry_path, reg)
        saved = True
    finally:
        ctx = contextlib.nullcontext() if saved else contextlib.suppress(OSError)
        with ctx:
            for line in stderr_lines:
                print(line, file=sys.stderr)
            for line in stdout_lines:
                print(line)
    return 1 if failed else 0


def cmd_sweep(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl session sweep")
    ap.add_argument("--session", help="archive this session now (the session-end hook form)")
    ap.add_argument(
        "--from-hook",
        action="store_true",
        help="read a session-end hook payload as JSON on stdin and archive the session it names",
    )
    ap.add_argument("--current", action="store_true")
    ap.add_argument("--registry", default=str(default_registry()))
    ap.add_argument("--grace", type=int, default=lifecycle.GRACE_SECONDS)
    args = ap.parse_args(argv)
    if args.from_hook:
        return _sweep_from_hook(args)
    return _sweep(args, args.session)


def _sweep_from_hook(args: argparse.Namespace) -> int:
    """The agent's session-end hook runs this directly. Once `rl` starts, it prints
    nothing and exits 0 whatever the sweep does, so it never surfaces as a hook failure."""
    with (
        open(os.devnull, "w", encoding="utf-8") as sink,
        contextlib.redirect_stdout(sink),
        contextlib.redirect_stderr(sink),
    ):
        try:
            raw = sys.stdin.read()
        except Exception as error:  # noqa: BLE001 -- the hook exits 0 whatever the sweep does
            errorlog.record("sweep: session-end hook", error)
            return 0
        try:
            codex_capture.capture_from_hook_payload(raw)
        except Exception as error:  # noqa: BLE001 -- capture failure must never skip the sweep
            errorlog.record("sweep: codex limits capture", error)
        try:
            session_id = _session_id_from_hook_payload(raw)
            if session_id is not None:
                _sweep(args, session_id)
        except Exception as error:  # noqa: BLE001 -- the hook exits 0 whatever the sweep does
            errorlog.record("sweep: session-end hook", error)
    return 0


def _sweep(args: argparse.Namespace, session_id: str | None) -> int:
    if args.current:
        found = current_session()
        if found is None:
            print("rl-sweep: not inside a recognised agent session", file=sys.stderr)
            return 1
        session_id = f"{found[0]}:{found[1]}"

    reg = registry.load_registry(args.registry)

    if session_id:
        t = registry.find_session(reg, session_id)
        # not an error: the hook fires for every session, most of which aren't finished
        if t is None or not t.get("finishOnExit"):
            return 0
        try:
            path = scanner.filesystem_path(t, "sweep")
        except RuntimeError:
            return _archive(reg, [t], args.registry)
        wait_until_quiet(str(path))
        return _archive(reg, [t], args.registry)

    return _archive(reg, lifecycle.due(reg, time.time(), grace_seconds=args.grace), args.registry)
