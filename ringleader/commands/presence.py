from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from ..generated import loadout_outputs
from ..presence import (
    AGENTS,
    CONSUMER,
    SETUP_COMMAND,
    InstallPlan,
    PresenceClient,
    PresenceUnavailable,
    detected_agents,
)

CODEX_TRUST_HINT = "  codex: approve new or changed hooks in Codex's /hooks before they run"


def _make_client() -> PresenceClient:
    return PresenceClient()


def _confirm(yes: bool) -> bool:
    return True if yes else input("Proceed? [y/N] ").strip().lower() in ("y", "yes")


def _unattended(args: argparse.Namespace) -> bool:
    if args.json and not args.yes and not getattr(args, "dry_run", False):
        print(
            json.dumps(
                {"ok": False, "error": "--json needs --yes: this command edits agent configuration"}
            )
        )
        return True
    return False


def _plan_json(plan: InstallPlan) -> dict[str, Any]:
    return {
        "ok": True,
        "dry_run": True,
        "consumer": CONSUMER,
        "binary": str(plan.binary),
        "reused_active": plan.reused_active,
        "external": plan.external,
        "reason": plan.reason,
        "hooks": [
            {"agent": h.agent, "state": h.state, "install": h.install, "detail": h.detail}
            for h in plan.hooks
        ],
    }


def _print_plan(plan: InstallPlan) -> None:
    print(f"Will register the `{CONSUMER}` consumer with hooklinesinker using {plan.binary}")
    print(f"  ({plan.reason})")
    if not plan.hooks:
        print("  no agents detected")
    for hook in plan.hooks:
        print(f"  {hook.agent}: {hook.state} -> {hook.detail}")


def _fail(message: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}))
    else:
        print(message, file=sys.stderr)
    return 1


def cmd_install(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl data presence install")
    ap.add_argument(
        "--agent",
        action="append",
        dest="agents",
        choices=list(AGENTS),
        help="install hooks for this agent (repeatable); default: every detected agent",
    )
    ap.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    ap.add_argument(
        "--dry-run", action="store_true", help="show what would change and change nothing"
    )
    ap.add_argument("--json", action="store_true", help="print the outcome as JSON")
    args = ap.parse_args(argv)
    if _unattended(args):
        return 2

    client = _make_client()
    agents = args.agents or list(detected_agents())
    try:
        plan = client.plan_install(agents, loadout_outputs(os.environ, Path.home()))
    except PresenceUnavailable as e:
        return _fail(str(e), as_json=args.json)
    if args.dry_run and args.json:
        print(json.dumps(_plan_json(plan)))
        return 0
    if not args.json:
        _print_plan(plan)
    if args.dry_run:
        print("dry run — nothing changed")
        return 0
    if not _confirm(args.yes):
        print("aborted")
        return 0

    try:
        outcome = client.apply_install(plan)
    except PresenceUnavailable as e:
        return _fail(str(e), as_json=args.json)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": outcome.ok,
                    "consumer": CONSUMER,
                    "binary": outcome.binary,
                    "reused_active": outcome.reused_active,
                    "external": plan.external,
                    "reason": plan.reason,
                    "agents": [h.agent for h in outcome.hooks],
                    "hooks": [
                        {"agent": h.agent, "ok": h.ok, "detail": h.detail} for h in outcome.hooks
                    ],
                }
            )
        )
        return 0 if outcome.ok else 1

    print(outcome.detail or f"registered consumer {CONSUMER}")
    for hook in outcome.hooks:
        print(f"  {hook.agent}: {'ok' if hook.ok else 'failed'} {hook.detail}")
    if any(hook.agent == "codex" and hook.changed for hook in outcome.hooks):
        print(CODEX_TRUST_HINT)
    return 0 if outcome.ok else 1


def _status(client: PresenceClient) -> dict[str, Any]:
    artifact: str | None = None
    artifact_error: str | None = None
    candidate: str | None = None
    candidate_error: str | None = None
    try:
        artifact = client.artifact
    except PresenceUnavailable as e:
        artifact_error = str(e)
    if artifact is not None:
        try:
            candidate = str(client.candidate_path())
        except PresenceUnavailable as e:
            candidate_error = str(e)

    report = client.doctor()
    consumers = client.consumers()
    sessions = client.sessions()
    return {
        "platform": f"{client.system}/{client.machine}",
        "artifact": artifact,
        "artifact_error": artifact_error,
        "candidate": candidate,
        "candidate_error": candidate_error,
        "executable": str(client.executable),
        "executable_reason": client.binary.reason,
        "external": client.binary.external,
        "installed": client.is_installed() and report.installed,
        "version": report.version,
        "registered": CONSUMER in consumers.names,
        "consumers": list(consumers.names),
        "hooks": {agent: client.hook_state(agent) for agent in detected_agents()},
        "running_sessions": sum(1 for s in sessions.sessions if s.running),
        "problems": list(
            dict.fromkeys([*report.problems, *consumers.problems, *sessions.problems])
        ),
        "setup_command": SETUP_COMMAND,
    }


def _print_status(state: dict[str, Any]) -> None:
    print(f"platform: {state['platform']} -> {state['artifact'] or state['artifact_error']}")
    print(f"bundled artifact: {state['candidate'] or state['candidate_error'] or 'none'}")
    if state["installed"]:
        version = state["version"] or "unknown version"
        print(f"active binary: {state['executable']} ({version})")
    else:
        print(
            f"active binary: {state['executable']} not installed — run `{state['setup_command']}`"
        )
    print(f"  chosen because: {state['executable_reason']}")
    if state["registered"]:
        print(f"consumer {CONSUMER}: registered (all consumers: {', '.join(state['consumers'])})")
    else:
        print(f"consumer {CONSUMER}: not registered — run `{state['setup_command']}`")
    for agent, hook_state in state["hooks"].items():
        print(f"  hooks {agent}: {hook_state}")
    if "drifted" in state["hooks"].values():
        print(
            "  drifted hooks name another hooklinesinker or predate this one; ringleader leaves them"
            if state["external"]
            else f"  drifted hooks predate the active hooklinesinker — run `{state['setup_command']}`"
        )
    print(f"running sessions: {state['running_sessions']}")
    for problem in state["problems"]:
        print(f"  problem: {problem}")


def cmd_status(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl data presence status")
    ap.add_argument("--json", action="store_true", help="print the status as JSON")
    args = ap.parse_args(argv)
    state = _status(_make_client())
    if args.json:
        print(json.dumps(state, indent=2))
    else:
        _print_status(state)
    return 0 if state["registered"] else 1


def cmd_uninstall(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rl data presence uninstall")
    ap.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    ap.add_argument("--json", action="store_true", help="print the outcome as JSON")
    args = ap.parse_args(argv)
    if _unattended(args):
        return 2

    client = _make_client()
    if not args.json:
        print(f"Will remove only the `{CONSUMER}` consumer from hooklinesinker.")
        print("Hooks and the shared binary go only if ringleader was the last consumer.")
        generated = loadout_outputs(os.environ, Path.home())
        for line in client.uninstall_warnings(detected_agents(), generated):
            print(line)
    if not _confirm(args.yes):
        print("aborted")
        return 0

    outcome = client.uninstall_consumer()
    if args.json:
        print(json.dumps({"ok": outcome.ok, "ran": outcome.ran, "detail": outcome.detail}))
    else:
        print(outcome.detail)
    return 0 if outcome.ok else 1
