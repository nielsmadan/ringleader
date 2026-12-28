from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..stateio import atomic_write_bytes

SECURITY = "/usr/bin/security"
SERVICE = "ringleader.usage"
FILE_VARIABLE = "RINGLEADER_USAGE_SECRET_FILE"
WORLD_MARKER = ".gui-world"
SECURITY_SECONDS = 10.0
MAX_SECRET = 4096
MAX_FILE = 256 * 1024
NOT_FOUND = 44
_SECRET = re.compile(rf"[\x21\x23-\x5b\x5d-\x7e]{{1,{MAX_SECRET}}}")
_ITEM = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\.[a-z_]{1,32}")
_SECURITY_ENVIRONMENT = ("HOME", "USER", "LOGNAME", "TMPDIR")


class SecretStoreError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(
            {
                "credential_store_unavailable": "The credential store is not available here.",
                "credential_store_failed": "The credential store refused the request.",
                "credential_unreadable": "The stored credential could not be read.",
            }.get(code, "The credential store failed.")
        )


def valid_secret(value: str) -> bool:
    return _SECRET.fullmatch(value) is not None


def item_name(account_id: str, field: str) -> str:
    name = f"{account_id}.{field}"
    if _ITEM.fullmatch(name) is None:
        raise SecretStoreError("credential_store_failed")
    return name


class SecretStore(Protocol):
    def put(self, account_id: str, field: str, secret: str) -> None: ...
    def get(
        self,
        account_id: str,
        field: str,
        *,
        deadline: float | None = None,
        cancel: threading.Event | None = None,
    ) -> str | None: ...
    def delete(self, account_id: str, field: str) -> None: ...


@dataclass(frozen=True)
class SecurityReply:
    returncode: int
    stdout: bytes


SecurityRunner = Callable[[list[str], bytes], SecurityReply]


def _read_security_child(
    child: subprocess.Popen[bytes],
    stdin: bytes,
    effective: float,
    cancel: threading.Event | None,
) -> SecurityReply:
    assert child.stdin is not None and child.stdout is not None and child.stderr is not None
    if stdin:
        child.stdin.write(stdin)
    child.stdin.close()
    stdout = bytearray()
    os.set_blocking(child.stdout.fileno(), False)
    os.set_blocking(child.stderr.fileno(), False)
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        selector.register(child.stderr, selectors.EVENT_READ)
        while selector.get_map():
            remaining = effective - time.monotonic()
            if (cancel is not None and cancel.is_set()) or remaining <= 0:
                raise SecretStoreError("credential_store_failed")
            for key, _ in selector.select(min(remaining, 0.05)):
                chunk = os.read(key.fd, 16384)
                if not chunk:
                    selector.unregister(key.fileobj)
                elif key.fileobj is child.stdout:
                    stdout.extend(chunk)
    while child.poll() is None:
        remaining = effective - time.monotonic()
        if (cancel is not None and cancel.is_set()) or remaining <= 0:
            raise SecretStoreError("credential_store_failed")
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=min(remaining, 0.05))
    return SecurityReply(child.returncode, bytes(stdout))


def _run_security_bounded(
    argv: list[str],
    stdin: bytes,
    environment: Mapping[str, str],
    deadline: float | None,
    cancel: threading.Event | None,
) -> SecurityReply:
    effective = time.monotonic() + SECURITY_SECONDS
    if deadline is not None:
        effective = min(effective, deadline)
    if (cancel is not None and cancel.is_set()) or effective <= time.monotonic():
        raise SecretStoreError("credential_store_failed")
    try:
        child = subprocess.Popen(
            [SECURITY, *argv],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
    except OSError:
        raise SecretStoreError("credential_store_failed") from None
    try:
        return _read_security_child(child, stdin, effective, cancel)
    except OSError:
        raise SecretStoreError("credential_store_failed") from None
    finally:
        if child.poll() is None:
            with suppress(ProcessLookupError):
                child.kill()
            child.wait()
        for pipe in (child.stdin, child.stdout, child.stderr):
            if pipe is not None:
                pipe.close()


def run_security(
    argv: list[str],
    stdin: bytes,
    *,
    deadline: float | None = None,
    cancel: threading.Event | None = None,
) -> SecurityReply:
    environment = {name: os.environ[name] for name in _SECURITY_ENVIRONMENT if name in os.environ}
    if deadline is not None or cancel is not None:
        return _run_security_bounded(argv, stdin, environment, deadline, cancel)
    try:
        done = subprocess.run(
            [SECURITY, *argv],
            input=stdin,
            capture_output=True,
            timeout=SECURITY_SECONDS,
            env=environment,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise SecretStoreError("credential_store_failed") from None
    return SecurityReply(done.returncode, done.stdout)


class KeychainStore:
    def __init__(self, runner: SecurityRunner | None = None) -> None:
        self._runner = runner

    def _run(
        self,
        argv: list[str],
        stdin: bytes,
        *,
        deadline: float | None = None,
        cancel: threading.Event | None = None,
    ) -> SecurityReply:
        if self._runner is not None:
            return self._runner(argv, stdin)
        return run_security(argv, stdin, deadline=deadline, cancel=cancel)

    def put(self, account_id: str, field: str, secret: str) -> None:
        if not valid_secret(secret):
            raise SecretStoreError("credential_store_failed")
        item = item_name(account_id, field)
        command = (
            f'add-generic-password -U -a "{item}" -s "{SERVICE}" '
            f'-l "{SERVICE} {item}" -w "{secret}"\n'
        )
        self._run(["-i"], command.encode("ascii"))
        if self.get(account_id, field) != secret:
            raise SecretStoreError("credential_store_failed")

    def get(
        self,
        account_id: str,
        field: str,
        *,
        deadline: float | None = None,
        cancel: threading.Event | None = None,
    ) -> str | None:
        item = item_name(account_id, field)
        reply = self._run(
            ["find-generic-password", "-a", item, "-s", SERVICE, "-w"],
            b"",
            deadline=deadline,
            cancel=cancel,
        )
        if reply.returncode == NOT_FOUND:
            return None
        if reply.returncode != 0:
            raise SecretStoreError("credential_unreadable")
        try:
            secret = reply.stdout.decode("ascii").removesuffix("\n")
        except UnicodeDecodeError:
            raise SecretStoreError("credential_unreadable") from None
        if not valid_secret(secret):
            raise SecretStoreError("credential_unreadable")
        return secret

    def delete(self, account_id: str, field: str) -> None:
        item = item_name(account_id, field)
        reply = self._run(["delete-generic-password", "-a", item, "-s", SERVICE], b"")
        if reply.returncode not in (0, NOT_FOUND):
            raise SecretStoreError("credential_store_failed")


class FileStore:
    """A world-only stand-in for the Keychain, so tests and gui_world never reach it."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, str]:
        try:
            encoded = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError:
            raise SecretStoreError("credential_unreadable") from None
        try:
            if len(encoded) > MAX_FILE:
                raise ValueError
            raw = json.loads(encoded)
            if not isinstance(raw, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in raw.items()
            ):
                raise ValueError
        except ValueError:
            raise SecretStoreError("credential_unreadable") from None
        return raw

    def _save(self, values: Mapping[str, str]) -> None:
        try:
            atomic_write_bytes(self.path, json.dumps(dict(values), sort_keys=True).encode())
        except OSError:
            raise SecretStoreError("credential_store_failed") from None

    def put(self, account_id: str, field: str, secret: str) -> None:
        if not valid_secret(secret):
            raise SecretStoreError("credential_store_failed")
        self._save({**self._load(), item_name(account_id, field): secret})

    def get(
        self,
        account_id: str,
        field: str,
        *,
        deadline: float | None = None,
        cancel: threading.Event | None = None,
    ) -> str | None:
        secret = self._load().get(item_name(account_id, field))
        if secret is not None and not valid_secret(secret):
            raise SecretStoreError("credential_unreadable")
        return secret

    def delete(self, account_id: str, field: str) -> None:
        values = self._load()
        if values.pop(item_name(account_id, field), None) is not None:
            self._save(values)


def _in_world(path: Path) -> bool:
    resolved = path.resolve()
    return any((parent / WORLD_MARKER).is_file() for parent in resolved.parents)


def open_store(
    environment: Mapping[str, str] | None = None, *, platform: str | None = None
) -> SecretStore:
    env = os.environ if environment is None else environment
    platform = sys.platform if platform is None else platform
    configured = env.get(FILE_VARIABLE)
    if configured is not None:
        path = Path(configured)
        if not path.is_absolute() or not _in_world(path):
            raise SecretStoreError("credential_store_unavailable")
        return FileStore(path)
    if platform != "darwin":
        raise SecretStoreError("credential_store_unavailable")
    return KeychainStore()
