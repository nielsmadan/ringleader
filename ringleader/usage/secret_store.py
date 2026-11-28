from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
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
    def get(self, account_id: str, field: str) -> str | None: ...
    def delete(self, account_id: str, field: str) -> None: ...


@dataclass(frozen=True)
class SecurityReply:
    returncode: int
    stdout: bytes


SecurityRunner = Callable[[list[str], bytes], SecurityReply]


def run_security(argv: list[str], stdin: bytes) -> SecurityReply:
    environment = {name: os.environ[name] for name in _SECURITY_ENVIRONMENT if name in os.environ}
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

    def _run(self, argv: list[str], stdin: bytes) -> SecurityReply:
        return (self._runner or run_security)(argv, stdin)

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

    def get(self, account_id: str, field: str) -> str | None:
        item = item_name(account_id, field)
        reply = self._run(["find-generic-password", "-a", item, "-s", SERVICE, "-w"], b"")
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

    def get(self, account_id: str, field: str) -> str | None:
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
