from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

from ..paths import claude_config_dir, state_dir
from ..stateio import atomic_write_bytes, sigterm_deferred
from .remote_types import fingerprint
from .secret_store import SecretStore, SecretStoreError, valid_secret

Provider = Literal[
    "claude",
    "codex",
    "antigravity",
    "droid",
    "opencode-go",
    "vercel-token-pass",
    "openrouter",
]
Origin = Literal["added", "detected"]
CredentialKind = Literal[
    "claude_profile", "codex_home", "antigravity_capture", "token", "environment"
]
AccountScope = Literal["subscription", "token"]
PROVIDERS: tuple[Provider, ...] = (
    "claude",
    "codex",
    "antigravity",
    "droid",
    "opencode-go",
    "vercel-token-pass",
    "openrouter",
)
ACCOUNT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
MAX_LABEL = 64
MAX_INPUT = 8192
LOCK_SECONDS = 2.0
LIST_VERSION = 1
MAX_LIST_BYTES = 1024 * 1024


@dataclass(frozen=True)
class SecretField:
    name: str
    label: str
    optional: bool
    variable: str


@dataclass(frozen=True)
class ProviderSetup:
    provider: Provider
    scope: AccountScope
    display_name: str
    credential: Literal["codex_home", "token"]
    fields: tuple[SecretField, ...]
    url: str | None

    def to_json(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "scope": self.scope,
            "display_name": self.display_name,
            "credential": self.credential,
            "fields": [
                {"name": f.name, "label": f.label, "optional": f.optional} for f in self.fields
            ],
            "url": self.url,
        }


SETUPS: dict[Provider, ProviderSetup] = {
    "codex": ProviderSetup("codex", "subscription", "Codex", "codex_home", (), None),
    "droid": ProviderSetup(
        "droid",
        "subscription",
        "Droid (Factory)",
        "token",
        (SecretField("api_key", "Factory API key", False, "FACTORY_API_KEY"),),
        "https://app.factory.ai/settings/api-keys",
    ),
    "opencode-go": ProviderSetup(
        "opencode-go",
        "subscription",
        "OpenCode Go",
        "token",
        (SecretField("api_key", "OpenCode API key", False, "OPENCODE_API_KEY"),),
        "https://opencode.ai/auth",
    ),
    "vercel-token-pass": ProviderSetup(
        "vercel-token-pass",
        "subscription",
        "Vercel Token Pass",
        "token",
        (SecretField("api_key", "Vercel AI Gateway API key", False, "AI_GATEWAY_API_KEY"),),
        "https://vercel.com/d?to=%2F%5Bteam%5D%2F%7E%2Fai-gateway%2Fapi-keys",
    ),
    "openrouter": ProviderSetup(
        "openrouter",
        "token",
        "OpenRouter",
        "token",
        (
            SecretField("api_key", "API key", True, "OPENROUTER_API_KEY"),
            SecretField("management_key", "Management key", True, "OPENROUTER_MANAGEMENT_KEY"),
        ),
        "https://openrouter.ai/settings/keys",
    ),
}
_DISPLAY: dict[Provider, str] = {
    "claude": "Claude",
    "antigravity": "Antigravity",
    **{key: value.display_name for key, value in SETUPS.items()},
}
_SCOPES: dict[Provider, AccountScope] = {
    "claude": "subscription",
    "antigravity": "subscription",
    **{key: value.scope for key, value in SETUPS.items()},
}
ENVIRONMENT_VARIABLES: frozenset[str] = frozenset(
    secret.variable for setup in SETUPS.values() for secret in setup.fields
)


@dataclass(frozen=True)
class Account:
    id: str
    label: str
    provider: Provider
    origin: Origin
    credential: CredentialKind
    hidden: bool = False
    created_at: str | None = None
    fields: tuple[str, ...] = ()
    fingerprints: Mapping[str, str] = field(default_factory=dict)
    home: str | None = None
    signed_in: bool | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    capture: str | None = None

    @property
    def scope(self) -> AccountScope:
        return _SCOPES[self.provider]

    def ref(self) -> dict[str, object]:
        return {
            "id": self.id,
            "label": self.label,
            "provider": self.provider,
            "origin": self.origin,
        }

    def to_json(self) -> dict[str, object]:
        return {
            **self.ref(),
            "scope": self.scope,
            "credential": self.credential,
            "signed_in": self.signed_in,
            "hidden": self.hidden,
            "created_at": self.created_at,
        }


class AccountError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class Outcome:
    status: Literal["ok", "refused"]
    code: str
    message: str
    account: Account | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "version": 1,
            "kind": "usage_account",
            "status": self.status,
            "account": None if self.account is None else self.account.to_json(),
            "code": self.code,
            "message": self.message,
        }


def refused(error: AccountError) -> Outcome:
    return Outcome("refused", error.code, error.message)


@dataclass(frozen=True)
class Context:
    store_path: Path
    codex_homes: Path
    locks: Path
    environment: Mapping[str, str]
    claude_profile: Path
    capture_path: Path
    antigravity_capture_path: Path
    default_codex_home: Path
    default_antigravity_home: Path = field(default_factory=Path.home)
    antigravity_homes: tuple[tuple[str, Path], ...] = ()
    codex_capture_path: Path | None = None
    default_home: Path = field(default_factory=Path.home)


def default_context(environment: Mapping[str, str] | None = None) -> Context:
    from ..config import load_config  # noqa: PLC0415
    from . import antigravity_limits, claude_limits, codex_limits, homes  # noqa: PLC0415

    env = dict(os.environ if environment is None else environment)
    root = state_dir() / "usage"
    antigravity_homes: list[tuple[str, Path]] = []
    try:
        cfg = load_config()
        configured, _problems = homes.parse_config_homes(cfg.usage_homes, homes.CONFIG_SOURCES)
        antigravity_homes = [(h.label, h.path) for h in configured if h.source == "antigravity"]
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    default_home = Path(os.path.abspath(env.get("HOME") or Path.home()))
    antigravity_home = Path(os.path.abspath(env.get("RINGLEADER_ANTIGRAVITY_HOME") or default_home))
    return Context(
        store_path=root / "accounts.json",
        codex_homes=root / "codex-homes",
        locks=root / "locks",
        environment=env,
        claude_profile=claude_config_dir(),
        capture_path=claude_limits.default_capture_path(),
        antigravity_capture_path=antigravity_limits.default_capture_path(),
        default_codex_home=Path(os.path.abspath(env.get("CODEX_HOME") or default_home / ".codex")),
        default_antigravity_home=antigravity_home,
        antigravity_homes=tuple(antigravity_homes),
        codex_capture_path=codex_limits.default_capture_path(),
        default_home=default_home,
    )


def detected_id(provider: Provider, source: str) -> str:
    return f"{provider}-{fingerprint('detected', provider, source)[:12]}"


def valid_account_id(value: str) -> bool:
    return ACCOUNT_ID.fullmatch(value) is not None


def check_label(label: str) -> str:
    if (
        not 1 <= len(label) <= MAX_LABEL
        or label.startswith("-")
        or label != label.strip()
        or any(not char.isprintable() for char in label)
    ):
        raise AccountError(
            "invalid_label",
            "A label is 1 to 64 printable characters, with no leading dash or surrounding space.",
        )
    return label


def secret_fingerprint(account_id: str, name: str, secret: str) -> str:
    return fingerprint("account-secret", account_id, name, secret)


def environment_fingerprint(variable: str, secret: str) -> str:
    return fingerprint("account-environment", variable, secret)


# list file


def _empty() -> dict[str, object]:
    return {"version": LIST_VERSION, "accounts": [], "hidden": [], "intents": []}


def _strings(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError
    return list(value)


def _entry(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError
    entry = cast(dict[str, object], value)
    account_id, label, provider = entry.get("id"), entry.get("label"), entry.get("provider")
    credential, created = entry.get("credential"), entry.get("created_at")
    prints = entry.get("fingerprints")
    if (
        not isinstance(account_id, str)
        or not valid_account_id(account_id)
        or not isinstance(label, str)
        or provider not in SETUPS
        or credential not in ("codex_home", "token")
        or not isinstance(created, str)
        or not isinstance(prints, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in prints.items())
        or (entry.get("home") is not None and not isinstance(entry.get("home"), str))
    ):
        raise ValueError
    _strings(entry.get("fields"))
    return entry


def _intent(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError
    intent = cast(dict[str, object], value)
    account_id = intent.get("id")
    if not isinstance(account_id, str) or not valid_account_id(account_id):
        raise ValueError
    _strings(intent.get("fields"))
    if intent.get("home") is not None and not isinstance(intent.get("home"), str):
        raise ValueError
    return intent


def load_list(path: Path) -> dict[str, object]:
    try:
        encoded = path.read_bytes()
    except FileNotFoundError:
        return _empty()
    except OSError as exc:
        raise AccountError("list_unreadable", "The account list could not be read.") from exc
    try:
        if len(encoded) > MAX_LIST_BYTES:
            raise ValueError
        raw = json.loads(encoded)
        if not isinstance(raw, dict) or raw.get("version") != LIST_VERSION:
            raise ValueError
        return {
            "version": LIST_VERSION,
            "accounts": [_entry(item) for item in cast(list[object], raw.get("accounts"))],
            "hidden": _strings(raw.get("hidden")),
            "intents": [_intent(item) for item in cast(list[object], raw.get("intents"))],
        }
    except (ValueError, TypeError, RecursionError) as exc:
        raise AccountError("list_unreadable", "The account list is invalid.") from exc


def _write_list(path: Path, raw: Mapping[str, object]) -> None:
    try:
        atomic_write_bytes(path, json.dumps(raw, indent=2, sort_keys=True).encode())
    except OSError as exc:
        raise AccountError("list_failed", "The account list could not be saved.") from exc


def _acquire(path: Path, *, wait: float) -> int:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise AccountError("list_failed", "A usage lock file could not be created.") from exc
    end = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= end:
                os.close(fd)
                raise AccountError("busy", "Another usage command holds this lock.") from None
            time.sleep(0.02)


@contextmanager
def _flock(path: Path, *, wait: float) -> Iterator[int]:
    fd = _acquire(path, wait=wait)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def list_lock(context: Context) -> Iterator[None]:
    with _flock(context.store_path.with_suffix(".lock"), wait=LOCK_SECONDS):
        yield


def _home_lock_path(context: Context, home: str) -> Path:
    name = hashlib.sha256(os.path.abspath(home).encode()).hexdigest()[:32]
    return context.locks / f"codex-home-{name}.lock"


def acquire_home_lock(context: Context, home: str, *, wait: float = 0.0) -> int:
    """An open descriptor holding the profile's lock; it is released when it is closed."""
    return _acquire(_home_lock_path(context, home), wait=wait)


@contextmanager
def home_lock(context: Context, home: str, *, wait: float = 0.0) -> Iterator[int]:
    with _flock(_home_lock_path(context, home), wait=wait) as fd:
        yield fd


# reading accounts


def _added(entry: Mapping[str, object], context: Context) -> Account:
    home = cast(str | None, entry.get("home"))
    return Account(
        id=cast(str, entry["id"]),
        label=cast(str, entry["label"]),
        provider=cast(Provider, entry["provider"]),
        origin="added",
        credential=cast(CredentialKind, entry["credential"]),
        created_at=cast(str, entry["created_at"]),
        fields=tuple(_strings(entry["fields"])),
        fingerprints=dict(cast(dict[str, str], entry["fingerprints"])),
        home=home,
        signed_in=None if home is None else os.path.isfile(os.path.join(home, "auth.json")),
    )


def _saved_environment_subscription_providers(context: Context) -> frozenset[Provider]:
    from . import remote_cache  # noqa: PLC0415

    cache = remote_cache.RemoteCache(
        context.store_path.parent / "remote-v2.json",
        clock=remote_cache.utc_now,
        version=2,
    )
    try:
        saved = cache.saved_subscription_accounts()
    except (remote_cache.CacheError, OSError):
        return frozenset()
    return frozenset(
        provider
        for provider, setup in SETUPS.items()
        if setup.credential == "token"
        and setup.scope == "subscription"
        and (provider, detected_id(provider, "environment")) in saved
    )


def detect(context: Context) -> list[Account]:
    found: list[Account] = []
    if os.path.lexists(context.capture_path):
        found.append(
            Account(
                id=detected_id("claude", os.path.abspath(context.claude_profile)),
                label="Claude Code",
                provider="claude",
                origin="detected",
                credential="claude_profile",
                capture=str(context.capture_path),
            )
        )
    codex_home = str(context.default_codex_home)
    home_codex = Path(os.path.realpath(context.default_home / ".codex"))
    codex_capture = (
        context.codex_capture_path
        if context.codex_capture_path is not None
        and Path(os.path.realpath(context.default_codex_home)) == home_codex
        else None
    )
    has_codex_auth = os.path.isfile(context.default_codex_home / "auth.json")
    has_codex_capture = codex_capture is not None and os.path.lexists(codex_capture)
    if has_codex_auth or has_codex_capture:
        found.append(
            Account(
                id=detected_id("codex", codex_home),
                label="Codex",
                provider="codex",
                origin="detected",
                credential="codex_home",
                home=codex_home,
                signed_in=has_codex_auth,
                capture=None if codex_capture is None else str(codex_capture),
            )
        )
    if os.path.lexists(context.antigravity_capture_path) or os.path.isdir(
        context.default_antigravity_home / ".gemini" / "antigravity-cli"
    ):
        found.append(
            Account(
                id=detected_id("antigravity", "statusline"),
                label="Antigravity",
                provider="antigravity",
                origin="detected",
                credential="antigravity_capture",
                home=str(context.default_antigravity_home),
                capture=str(context.antigravity_capture_path),
            )
        )
    for label, path in context.antigravity_homes:
        resolved = os.path.abspath(path)
        found.append(
            Account(
                id=detected_id("antigravity", f"home:{label}:{resolved}"),
                label=f"Antigravity ({label})",
                provider="antigravity",
                origin="detected",
                credential="antigravity_capture",
                home=resolved,
                capture=None,
            )
        )
    saved_env: frozenset[Provider] | None = None
    for provider, setup in SETUPS.items():
        if setup.credential != "token":
            continue
        present = {
            secret.name: secret.variable
            for secret in setup.fields
            if context.environment.get(secret.variable, "").strip()
        }
        if present:
            found.append(
                Account(
                    id=detected_id(provider, "environment"),
                    label=f"{setup.display_name} (environment)",
                    provider=provider,
                    origin="detected",
                    credential="environment",
                    fields=tuple(present),
                    environment=present,
                )
            )
            continue
        if setup.scope == "subscription":
            if saved_env is None:
                saved_env = _saved_environment_subscription_providers(context)
            if provider in saved_env:
                found.append(
                    Account(
                        id=detected_id(provider, "environment"),
                        label=f"{setup.display_name} (environment)",
                        provider=provider,
                        origin="detected",
                        credential="environment",
                    )
                )
    return found


def _sort_key(account: Account) -> tuple[int, int, str, str]:
    return (
        PROVIDERS.index(account.provider),
        0 if account.origin == "detected" else 1,
        account.label.casefold(),
        account.id,
    )


def _merged(raw: Mapping[str, object], context: Context) -> list[Account]:
    hidden = set(_strings(raw["hidden"]))
    detected = [replace(account, hidden=account.id in hidden) for account in detect(context)]
    added = [_added(entry, context) for entry in cast(list[dict[str, object]], raw["accounts"])]
    return sorted([*detected, *added], key=_sort_key)


def list_accounts(
    context: Context, store: SecretStore | None, *, include_hidden: bool
) -> list[Account]:
    raw = load_list(context.store_path)
    if raw["intents"]:
        try:
            with list_lock(context), sigterm_deferred():
                raw = load_list(context.store_path)
                _reconcile(raw, context, store)
        except AccountError as exc:
            if exc.code != "busy":
                raise
    accounts = _merged(raw, context)
    return [account for account in accounts if include_hidden or not account.hidden]


def saved_accounts(context: Context) -> list[Account]:
    """The visible accounts, without finishing an interrupted add or remove."""
    merged = _merged(load_list(context.store_path), context)
    return [account for account in merged if not account.hidden]


def find_account(context: Context, account_id: str) -> Account:
    if not valid_account_id(account_id):
        raise AccountError("invalid_account_id", "That is not a valid account id.")
    match = next(
        (
            account
            for account in _merged(load_list(context.store_path), context)
            if account.id == account_id
        ),
        None,
    )
    if match is None:
        raise AccountError("unknown_account", "No usage account has that id.")
    return match


# mutations


def _managed_home(context: Context, home: str | None) -> Path | None:
    if home is None:
        return None
    path = Path(home)
    root = context.codex_homes.resolve()
    return path if path.resolve().parent == root else None


def _require(store: SecretStore | None) -> SecretStore:
    if store is None:
        raise SecretStoreError("credential_store_unavailable")
    return store


def _discard(context: Context, store: SecretStore | None, intent: Mapping[str, object]) -> None:
    account_id = cast(str, intent["id"])
    for name in _strings(intent["fields"]):
        _require(store).delete(account_id, name)
    managed = _managed_home(context, cast(str | None, intent.get("home")))
    if managed is not None and managed.exists():
        shutil.rmtree(managed)


def _orphaned(
    intent: Mapping[str, object], entry: Mapping[str, object] | None
) -> dict[str, object]:
    """What an interrupted add, update or remove left behind that no list entry covers."""
    if entry is None:
        return dict(intent)
    kept = set(_strings(entry["fields"]))
    return {
        "id": intent["id"],
        "fields": [name for name in _strings(intent["fields"]) if name not in kept],
        "home": None,
    }


def _reconcile(raw: dict[str, object], context: Context, store: SecretStore | None) -> None:
    listed = {
        cast(str, entry["id"]): entry for entry in cast(list[dict[str, object]], raw["accounts"])
    }
    remaining = []
    for intent in cast(list[dict[str, object]], raw["intents"]):
        try:
            _discard(context, store, _orphaned(intent, listed.get(cast(str, intent["id"]))))
        except (SecretStoreError, OSError):
            remaining.append(intent)
    raw["intents"] = remaining
    _write_list(context.store_path, raw)


def _labels_in_use(raw: Mapping[str, object], context: Context, provider: Provider) -> set[str]:
    return {
        account.label.casefold()
        for account in _merged(raw, context)
        if account.provider == provider
    }


def parse_secrets(encoded: bytes) -> dict[str, str]:
    if len(encoded) > MAX_INPUT:
        raise AccountError("input_too_large", "Secrets on stdin are limited to 8 KB.")
    try:
        raw = json.loads(encoded.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise AccountError("invalid_input", "Stdin must hold one JSON object.") from None
    if not isinstance(raw, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in raw.items()
    ):
        raise AccountError("invalid_input", "Stdin must hold one JSON object of strings.")
    return {key: value for key, value in raw.items() if value != ""}


def _checked_secrets(
    setup: ProviderSetup, given: Mapping[str, str], *, keep: Sequence[str] = ()
) -> dict[str, str]:
    names = {secret.name for secret in setup.fields}
    if any(name not in names for name in given):
        raise AccountError("invalid_input", "Stdin names a field this provider does not take.")
    if any(not valid_secret(value) for value in given.values()):
        raise AccountError(
            "invalid_secret",
            "A secret is 1 to 4096 printable ASCII characters without spaces, quotes or backslashes.",
        )
    present = set(given) | set(keep)
    required = [secret.name for secret in setup.fields if not secret.optional]
    if any(name not in present for name in required) or not present:
        raise AccountError("missing_secret", "A required secret is missing.")
    return dict(given)


def setup_for(provider: str) -> ProviderSetup | None:
    return next((setup for key, setup in SETUPS.items() if key == provider), None)


def _setup(provider: str) -> ProviderSetup:
    setup = setup_for(provider)
    if setup is None:
        raise AccountError(
            "unknown_provider",
            "Accounts can be added for codex, droid, opencode-go, vercel-token-pass and "
            "openrouter; "
            "Claude Code and Antigravity are detected, not added.",
        )
    return setup


def add_account(
    context: Context,
    store: SecretStore | None,
    *,
    provider: str,
    label: str,
    given: Mapping[str, str],
    now: datetime,
) -> Account:
    setup = _setup(provider)
    check_label(label)
    values = _checked_secrets(setup, given) if setup.credential == "token" else {}
    account_id = secrets.token_hex(8)
    home = str(context.codex_homes / account_id) if setup.credential == "codex_home" else None
    intent: dict[str, object] = {"id": account_id, "fields": sorted(values), "home": home}
    with list_lock(context), sigterm_deferred():
        raw = load_list(context.store_path)
        if label.casefold() in _labels_in_use(raw, context, setup.provider):
            raise AccountError(
                "duplicate_label", "Another account of this provider has that label."
            )
        intents = cast(list[object], raw["intents"])
        intents.append(intent)
        _write_list(context.store_path, raw)
        try:
            for name, value in values.items():
                _require(store).put(account_id, name, value)
            if home is not None:
                Path(home).mkdir(mode=0o700, parents=True, exist_ok=False)
        except (SecretStoreError, OSError) as exc:
            _rollback(context, store, raw, intent)
            if isinstance(exc, SecretStoreError):
                raise AccountError(exc.code, str(exc)) from None
            raise AccountError("list_failed", "The profile folder could not be created.") from None
        entry = {
            "id": account_id,
            "label": label,
            "provider": setup.provider,
            "credential": setup.credential,
            "fields": sorted(values),
            "fingerprints": {
                name: secret_fingerprint(account_id, name, value) for name, value in values.items()
            },
            "home": home,
            "created_at": now.isoformat(),
        }
        cast(list[object], raw["accounts"]).append(entry)
        intents.remove(intent)
        try:
            _write_list(context.store_path, raw)
        except AccountError:
            intents.append(intent)
            cast(list[object], raw["accounts"]).remove(entry)
            _rollback(context, store, raw, intent)
            raise
    return _added(entry, context)


def _rollback(
    context: Context, store: SecretStore | None, raw: dict[str, object], intent: dict[str, object]
) -> None:
    try:
        _discard(context, store, intent)
    except (SecretStoreError, OSError):
        return
    intents = cast(list[object], raw["intents"])
    if intent in intents:
        intents.remove(intent)
    try:
        _write_list(context.store_path, raw)
    except AccountError:
        return


def update_account(
    context: Context, store: SecretStore, account_id: str, given: Mapping[str, str]
) -> Account:
    account = find_account(context, account_id)
    if account.origin != "added" or account.credential != "token":
        raise AccountError("not_updatable", "Only added key accounts take replacement secrets.")
    setup = SETUPS[account.provider]
    values = _checked_secrets(setup, given, keep=account.fields)
    if not values:
        raise AccountError("missing_secret", "Stdin holds no replacement secret.")
    new_fields = sorted(set(values) - set(account.fields))
    intent: dict[str, object] = {"id": account_id, "fields": new_fields, "home": None}
    with list_lock(context), sigterm_deferred():
        raw = load_list(context.store_path)
        entry = next(
            (e for e in cast(list[dict[str, object]], raw["accounts"]) if e["id"] == account_id),
            None,
        )
        if entry is None:
            raise AccountError("unknown_account", "No usage account has that id.")
        intents = cast(list[object], raw["intents"])
        if new_fields:
            intents.append(intent)
            _write_list(context.store_path, raw)
        try:
            for name, value in values.items():
                store.put(account_id, name, value)
        except SecretStoreError as exc:
            if new_fields:
                _rollback(context, store, raw, intent)
            raise AccountError(exc.code, str(exc)) from None
        entry["fields"] = sorted(set(_strings(entry["fields"])) | set(values))
        entry["fingerprints"] = {
            **cast(dict[str, str], entry["fingerprints"]),
            **{name: secret_fingerprint(account_id, name, value) for name, value in values.items()},
        }
        if intent in intents:
            intents.remove(intent)
        try:
            _write_list(context.store_path, raw)
        except AccountError:
            if new_fields:
                for name in new_fields:
                    store.delete(account_id, name)
            raise
    return _added(entry, context)


def remove_account(context: Context, store: SecretStore | None, account_id: str) -> Account:
    account = find_account(context, account_id)
    if account.origin == "detected":
        with list_lock(context), sigterm_deferred():
            raw = load_list(context.store_path)
            hidden = _strings(raw["hidden"])
            if account_id not in hidden:
                raw["hidden"] = [*hidden, account_id]
                _write_list(context.store_path, raw)
        return replace(account, hidden=True)
    if account.home is not None:
        with home_lock(context, account.home):
            _remove_added(context, store, account)
    else:
        _remove_added(context, store, account)
    return account


def _remove_added(context: Context, store: SecretStore | None, account: Account) -> None:
    if account.fields:
        try:
            _require(store)
        except SecretStoreError as exc:
            raise AccountError(exc.code, str(exc)) from None
    intent: dict[str, object] = {
        "id": account.id,
        "fields": list(account.fields),
        "home": account.home,
    }
    with list_lock(context), sigterm_deferred():
        raw = load_list(context.store_path)
        raw["accounts"] = [
            e for e in cast(list[dict[str, object]], raw["accounts"]) if e["id"] != account.id
        ]
        intents = cast(list[object], raw["intents"])
        intents.append(intent)
        _write_list(context.store_path, raw)
        try:
            _discard(context, store, intent)
            intents.remove(intent)
            _write_list(context.store_path, raw)
        except (SecretStoreError, OSError):
            failed = True
        else:
            failed = False
    _purge_reports(context, account)
    if failed:
        raise AccountError(
            "credential_store_failed",
            "The account is removed; its key or folder could not be deleted yet, "
            "and the next account list retries.",
        )


def _purge_reports(context: Context, account: Account) -> None:
    from .remote_cache import CacheError, RemoteCache  # noqa: PLC0415

    cache = RemoteCache(context.store_path.parent / "remote-v2.json", version=2)
    try:
        cache.purge_account(account.id, tuple(account.fingerprints.values()))
    except (CacheError, OSError, ValueError):
        return


def unhide_account(context: Context, account_id: str) -> Account:
    account = find_account(context, account_id)
    if account.hidden:
        with list_lock(context), sigterm_deferred():
            raw = load_list(context.store_path)
            raw["hidden"] = [i for i in _strings(raw["hidden"]) if i != account_id]
            _write_list(context.store_path, raw)
    return replace(account, hidden=False)
