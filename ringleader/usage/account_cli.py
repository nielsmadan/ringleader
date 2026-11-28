from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sys
from collections.abc import Callable
from datetime import UTC, datetime

from . import accounts
from .accounts import Account, AccountError, Outcome
from .provider_environment import REPORT_CREDENTIALS
from .secret_store import SecretStore, SecretStoreError, open_store


def _now() -> datetime:
    return datetime.now(UTC)


def _print_json(document: dict[str, object]) -> None:
    print(json.dumps(document, indent=2, ensure_ascii=False))


def _emit(outcome: Outcome, *, json_output: bool, prog: str) -> int:
    if json_output:
        _print_json(outcome.to_json())
        return 0
    if outcome.status == "ok":
        print(outcome.message)
        return 0
    print(f"{prog}: {outcome.message}", file=sys.stderr)
    return 1


def _store() -> SecretStore:
    try:
        return open_store()
    except SecretStoreError as exc:
        raise AccountError(exc.code, str(exc)) from None


def _read_secrets(provider: str) -> dict[str, str]:
    setup = accounts.setup_for(provider)
    if setup is None or setup.credential != "token":
        return {}
    if sys.stdin.isatty():
        prompted = {f.name: getpass.getpass(f"{f.label}: ") for f in setup.fields}
        return {name: value for name, value in prompted.items() if value}
    return accounts.parse_secrets(sys.stdin.buffer.read(accounts.MAX_INPUT + 1))


def _list(argv: list[str], prog: str) -> int:
    ap = argparse.ArgumentParser(prog=f"{prog} list", description="List usage accounts.")
    ap.add_argument("--all", action="store_true", help="include hidden detected accounts")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    context = accounts.default_context()
    try:
        try:
            store: SecretStore | None = open_store()
        except SecretStoreError:
            store = None
        found = accounts.list_accounts(context, store, include_hidden=args.all)
    except AccountError as exc:
        if args.json:
            _print_json({"version": 1, "kind": "error", "message": exc.message})
            return 0
        print(f"{prog}: {exc.message}", file=sys.stderr)
        return 1
    if args.json:
        _print_json(
            {
                "version": 1,
                "kind": "usage_accounts",
                "accounts": [account.to_json() for account in found],
                "providers": [setup.to_json() for setup in accounts.SETUPS.values()],
            }
        )
        return 0
    if not found:
        print("no usage accounts")
    for account in found:
        flags: list[str] = [account.origin]
        if account.hidden:
            flags.append("hidden")
        if account.signed_in is False:
            flags.append("not signed in")
        print(f"{account.id}  {account.provider:<11} {account.label}  ({', '.join(flags)})")
    return 0


def _outcome(action: Callable[[], Account], message: Callable[[Account], str]) -> Outcome:
    try:
        account = action()
    except AccountError as exc:
        return accounts.refused(exc)
    return Outcome("ok", "ok", message(account), account)


def _add(argv: list[str], prog: str) -> int:
    ap = argparse.ArgumentParser(
        prog=f"{prog} add",
        description="Add a usage account. Key accounts read their secrets as one JSON object "
        "on stdin, or prompt on a terminal.",
    )
    ap.add_argument("--provider", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    def run() -> Account:
        accounts.check_label(args.label)
        setup = accounts.setup_for(args.provider)
        store = _store() if setup is not None and setup.credential == "token" else None
        given = _read_secrets(args.provider)
        return accounts.add_account(
            accounts.default_context(),
            store,
            provider=args.provider,
            label=args.label,
            given=given,
            now=_now(),
        )

    outcome = _outcome(run, lambda account: f"added {account.label} ({account.id})")
    return _emit(outcome, json_output=args.json, prog=prog)


def _with_id(name: str, description: str) -> Callable[[list[str], str], argparse.Namespace]:
    def parse(argv: list[str], prog: str) -> argparse.Namespace:
        ap = argparse.ArgumentParser(prog=f"{prog} {name}", description=description)
        ap.add_argument("id")
        ap.add_argument("--json", action="store_true")
        return ap.parse_args(argv)

    return parse


def _update(argv: list[str], prog: str) -> int:
    args = _with_id("update", "Replace the stored secrets of an added key account.")(argv, prog)

    def run() -> Account:
        account = accounts.find_account(accounts.default_context(), args.id)
        given = _read_secrets(account.provider)
        return accounts.update_account(accounts.default_context(), _store(), args.id, given)

    outcome = _outcome(run, lambda account: f"updated {account.label}")
    return _emit(outcome, json_output=args.json, prog=prog)


def _remove(argv: list[str], prog: str) -> int:
    args = _with_id(
        "remove", "Remove an added account, or hide a detected one (unhide brings it back)."
    )(argv, prog)

    def run() -> Account:
        context = accounts.default_context()
        account = accounts.find_account(context, args.id)
        store = _store() if account.fields and account.origin == "added" else None
        return accounts.remove_account(context, store, args.id)

    outcome = _outcome(
        run,
        lambda account: (
            f"hid {account.label}" if account.origin == "detected" else f"removed {account.label}"
        ),
    )
    return _emit(outcome, json_output=args.json, prog=prog)


def _unhide(argv: list[str], prog: str) -> int:
    args = _with_id("unhide", "Show a hidden detected account again.")(argv, prog)
    outcome = _outcome(
        lambda: accounts.unhide_account(accounts.default_context(), args.id),
        lambda account: f"showing {account.label}",
    )
    return _emit(outcome, json_output=args.json, prog=prog)


def _sign_in(argv: list[str], prog: str) -> int:
    ap = argparse.ArgumentParser(
        prog=f"{prog} sign-in",
        description="Sign a Codex profile account in: runs codex login with its CODEX_HOME.",
    )
    ap.add_argument("id")
    args = ap.parse_args(argv)
    context = accounts.default_context()
    try:
        account = accounts.find_account(context, args.id)
        if account.credential != "codex_home" or account.home is None:
            raise AccountError(
                "sign_in_unsupported", "Only Codex profile accounts sign in through rl."
            )
        executable = shutil.which("codex")
        if executable is None:
            raise AccountError("codex_missing", "Codex CLI is not installed.")
        fd = accounts.acquire_home_lock(context, account.home)
        try:
            accounts.find_account(context, args.id)
        except AccountError:
            os.close(fd)
            raise
    except AccountError as exc:
        print(f"{prog} sign-in: {exc.message}", file=sys.stderr)
        return 1
    os.makedirs(account.home, mode=0o700, exist_ok=True)
    os.set_inheritable(fd, True)
    environment = {
        name: value for name, value in os.environ.items() if name not in REPORT_CREDENTIALS
    }
    environment["CODEX_HOME"] = account.home
    sys.stdout.flush()
    os.execve(executable, [executable, "login"], environment)
    return 1  # pragma: no cover


_ACTIONS: dict[str, Callable[[list[str], str], int]] = {
    "list": _list,
    "add": _add,
    "update": _update,
    "remove": _remove,
    "unhide": _unhide,
    "sign-in": _sign_in,
}


def cmd_account(argv: list[str], prog: str) -> int:
    prog = f"{prog} account"
    if not argv or argv[0] not in _ACTIONS:
        print(f"usage: {prog} <{'|'.join(_ACTIONS)}> [args]", file=sys.stderr)
        return 2
    return _ACTIONS[argv[0]](argv[1:], prog)
