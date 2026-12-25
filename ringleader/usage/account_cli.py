from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import signal
import subprocess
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


def _is_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _use_device_auth(flag: bool | None) -> bool:
    if flag is not None:
        return flag
    return any(os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))


def _stop_child(proc: subprocess.Popen[bytes]) -> None:
    previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
    previous_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        if proc.poll() is not None:
            return
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        proc.kill()
        proc.wait()
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)


class _SigtermError(BaseException):
    pass


def _run_login_child(command: list[str], environment: dict[str, str], *, lock_fd: int) -> int:
    os.set_inheritable(lock_fd, True)

    def _on_sigterm(_signum: int, _frame: object) -> None:
        raise _SigtermError

    previous_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        try:
            proc = subprocess.Popen(command, env=environment, pass_fds=(lock_fd,))
        except OSError as exc:
            raise AccountError("codex_missing", f"Codex CLI could not be started: {exc}") from None
        try:
            return proc.wait()
        except KeyboardInterrupt:
            _stop_child(proc)
            return -signal.SIGINT
        except _SigtermError:
            _stop_child(proc)
            return -signal.SIGTERM
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)


def _run_codex_login(
    context: accounts.Context,
    account: Account,
    executable: str,
    *,
    device_auth: bool,
) -> int:
    if account.home is None:
        raise AccountError("sign_in_unsupported", "Only Codex profile accounts sign in through rl.")
    fd = accounts.acquire_home_lock(context, account.home)
    try:
        accounts.find_account(context, account.id)
        os.makedirs(account.home, mode=0o700, exist_ok=True)
        environment = {
            name: value for name, value in os.environ.items() if name not in REPORT_CREDENTIALS
        }
        environment["CODEX_HOME"] = account.home
        command = [executable, "login"]
        if device_auth:
            command.append("--device-auth")
        sys.stdout.flush()
        sys.stderr.flush()
        return _run_login_child(command, environment, lock_fd=fd)
    finally:
        os.close(fd)


def _print_codex_allowance(account_id: str, prog: str, action: str) -> int:
    from .account_reports import Request, account_document  # noqa: PLC0415
    from .remote_cache import utc_now  # noqa: PLC0415
    from .remote_render import remote_exit_code, render_results  # noqa: PLC0415
    from .remote_types import ReportMode  # noqa: PLC0415

    try:
        document = account_document(
            account_id, Request("subscription", ReportMode.REFRESH), clock=utc_now
        )
        if document.account is not None:
            account = document.account
            print(f"{account.label}  ({account.provider}, {account.id})")
        if document.diagnostic is not None:
            print(
                f"{prog} {action}: signed in, but allowance fetch failed "
                f"(the account and login stand): {document.diagnostic.message}",
                file=sys.stderr,
            )
            return 0
        render_results(document.results, kind="subscription", json_output=False, now=utc_now())
        if remote_exit_code(document.results, cached=False, explicit=True) != 0:
            print(
                f"{prog} {action}: signed in, but allowance fetch failed "
                "(the account and login stand).",
                file=sys.stderr,
            )
    except KeyboardInterrupt:
        print(
            f"\n{prog} {action}: signed in, but allowance fetch cancelled "
            "(the account and login stand).",
            file=sys.stderr,
        )
    return 0


def _auth_stat(home: str | None) -> tuple[int, int] | None:
    if home is None:
        return None
    try:
        st = os.stat(os.path.join(home, "auth.json"))
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _is_signed_in(context: accounts.Context, account: Account) -> bool:
    try:
        return accounts.find_account(context, account.id).signed_in is True
    except AccountError:
        return False


def _add(argv: list[str], prog: str) -> int:
    ap = argparse.ArgumentParser(
        prog=f"{prog} add",
        description="Add a usage account. Key accounts read their secrets as one JSON object "
        "on stdin, or prompt on a terminal. Codex accounts sign in when run on a terminal.",
    )
    ap.add_argument("--provider", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument(
        "--device-auth",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="use codex login --device-auth (default over SSH; --no-device-auth forces browser login)",
    )
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.device_auth is not None and args.provider != "codex":
        ap.error("--device-auth applies only to --provider codex")

    interactive_codex = args.provider == "codex" and not args.json and _is_terminal()
    executable: str | None = None
    if interactive_codex:
        executable = shutil.which("codex")
        if executable is None:
            print(f"{prog} add: Codex CLI is not installed.", file=sys.stderr)
            return 1

    context = accounts.default_context()

    def run() -> Account:
        accounts.check_label(args.label)
        setup = accounts.setup_for(args.provider)
        store = _store() if setup is not None and setup.credential == "token" else None
        given = _read_secrets(args.provider)
        return accounts.add_account(
            context,
            store,
            provider=args.provider,
            label=args.label,
            given=given,
            now=_now(),
        )

    outcome = _outcome(run, lambda account: f"added {account.label} ({account.id})")
    if args.json or outcome.status != "ok" or outcome.account is None:
        return _emit(outcome, json_output=args.json, prog=prog)
    account = outcome.account
    if args.provider != "codex":
        return _emit(outcome, json_output=False, prog=prog)
    if not interactive_codex:
        print(f"added {account.label} ({account.id})")
        print(f"next: rl usage account sign-in {account.id}")
        return 0
    assert executable is not None
    print(f"added {account.label} ({account.id})")
    try:
        returncode = _run_codex_login(
            context,
            account,
            executable,
            device_auth=_use_device_auth(args.device_auth),
        )
    except AccountError as exc:
        print(
            f"{prog} add: {exc.message}; {account.label} ({account.id}) was added but is not "
            f"signed in. Sign in with: rl usage account sign-in {account.id}",
            file=sys.stderr,
        )
        return 1
    if returncode != 0:
        status_word = "cancelled" if returncode in (-signal.SIGINT, -signal.SIGTERM) else "failed"
        if _is_signed_in(context, account):
            print(
                f"{prog} add: codex login {status_word}, but {account.label} ({account.id}) "
                "is signed in.",
                file=sys.stderr,
            )
            return 1
        print(
            f"{prog} add: codex login {status_word}; {account.label} ({account.id}) was added "
            f"but is not signed in. Sign in with: rl usage account sign-in {account.id}",
            file=sys.stderr,
        )
        return 1
    return _print_codex_allowance(account.id, prog, "add")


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
    ap.add_argument(
        "--device-auth",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="use codex login --device-auth (default over SSH; --no-device-auth forces browser login)",
    )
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
        before_auth = _auth_stat(account.home)
        returncode = _run_codex_login(
            context,
            account,
            executable,
            device_auth=_use_device_auth(args.device_auth),
        )
    except AccountError as exc:
        print(f"{prog} sign-in: {exc.message}", file=sys.stderr)
        return 1
    if returncode != 0:
        status_word = "cancelled" if returncode in (-signal.SIGINT, -signal.SIGTERM) else "failed"
        after_auth = _auth_stat(account.home)
        if after_auth is not None and after_auth != before_auth:
            print(
                f"{prog} sign-in: codex login {status_word}, but a new login was written for "
                f"{account.label} ({account.id}).",
                file=sys.stderr,
            )
            return 1
        print(f"{prog} sign-in: codex login {status_word}.", file=sys.stderr)
        return 1
    return _print_codex_allowance(account.id, prog, "sign-in")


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
