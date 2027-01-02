from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from ..config import Config, load_config, usage_preference
from . import (
    accounts,
    antigravity_limits,
    antigravity_subscription,
    claude_limits,
    codex_limits,
    codex_subscription,
    factory,
    opencode_go,
    openrouter,
    remote_http,
    vercel_token_pass,
)
from .accounts import Account, AccountError, Context
from .key_http import KeyHttpError
from .openrouter import TokenReport
from .provider_environment import TokenScope
from .remote_cache import (
    MAX_ACTIVITY_DAYS,
    AccountQuery,
    BackoffKey,
    CacheError,
    CacheKey,
    RemoteCache,
)
from .remote_types import (
    AccountRef,
    Diagnostic,
    InvalidPayload,
    JsonGet,
    ProviderResult,
    ReportData,
    ReportKind,
    ReportMode,
    Scope,
    Status,
    SubscriptionData,
    fingerprint,
    result_to_dict,
)
from .secret_store import SecretStore, SecretStoreError, open_store

TOKEN_FIELDS: dict[TokenScope, str] = {
    "key": "api_key",
    "activity": "management_key",
    "credits": "management_key",
}
INVALID_PAYLOAD = Diagnostic("invalid_payload", "The provider returned invalid usage data.")
CACHE_MISS = Diagnostic("cache_miss", "No saved report for this account. Refresh to fetch usage.")
BUSY = Diagnostic("busy", "Another rl process is reading this Codex profile.")
INVALID_CONFIG = Diagnostic(
    "invalid_config", "Usage configuration is invalid. Check usage.cache_seconds and config.json."
)
REPORT_FAILED = Diagnostic("report_failed", "This account's saved usage could not be read.")
REFRESH_TIMEOUT = Diagnostic("refresh_timeout", "Usage refresh exceeded its deadline.")


@dataclass(frozen=True)
class RefreshBudget:
    deadline: float
    cancel: threading.Event
    save_lock: threading.Lock

    def expired(self) -> bool:
        return self.cancel.is_set() or self.deadline <= time.monotonic()


@dataclass(frozen=True)
class AccountDocument:
    kind: ReportKind
    account: Account | None
    results: tuple[ProviderResult, ...]
    diagnostic: Diagnostic | None = None

    def to_dict(self) -> dict[str, object]:
        diagnostic = self.diagnostic
        return {
            "version": 1,
            "kind": self.kind,
            "account": None if self.account is None else self.account.ref(),
            "diagnostic": None
            if diagnostic is None
            else {
                "code": diagnostic.code,
                "message": diagnostic.message,
                "retry_at": diagnostic.retry_at,
            },
            "results": [result_to_dict(result) for result in self.results],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, allow_nan=False)


@dataclass(frozen=True)
class Request:
    kind: ReportKind
    mode: ReportMode
    report: TokenReport = "all"
    days: int = MAX_ACTIVITY_DAYS


@dataclass(frozen=True)
class _Run:
    account: Account
    cache: RemoteCache
    mode: ReportMode
    config: Config
    clock: Callable[[], datetime]
    transport: JsonGet
    context: Context
    store: Callable[[], SecretStore]
    budget: RefreshBudget | None = None


def _result(
    run: _Run, scope: Scope, status: Status, *, diagnostic: Diagnostic | None = None
) -> ProviderResult:
    account = run.account
    return ProviderResult(
        account.provider,
        scope,
        None,
        status,
        None,
        False,
        False,
        None,
        diagnostic,
        AccountRef(account.id, account.label, account.provider, account.origin),
    )


def _ok(run: _Run, scope: Scope, data: ReportData, fetched_at: datetime | str) -> ProviderResult:
    when = fetched_at if isinstance(fetched_at, str) else fetched_at.astimezone(UTC).isoformat()
    return replace(_result(run, scope, "ok"), data=data, fetched_at=when)


def _with_account(run: _Run, result: ProviderResult) -> ProviderResult:
    account = run.account
    return replace(
        result, account=AccountRef(account.id, account.label, account.provider, account.origin)
    )


def _stale(result: ProviderResult, snapshot: ProviderResult | None) -> ProviderResult:
    if snapshot is None:
        return result
    return replace(
        result, data=snapshot.data, fetched_at=snapshot.fetched_at, cached=True, stale=True
    )


def _cached(run: _Run, query: AccountQuery) -> ProviderResult:
    try:
        snapshot = run.cache.latest_for(
            query, now=run.clock(), cache_seconds=run.config.usage_cache_seconds
        )
    except CacheError as exc:
        return _result(run, query.scope, "error", diagnostic=exc.diagnostic)
    if snapshot is None:
        return _result(run, query.scope, "uncached", diagnostic=CACHE_MISS)
    return _with_account(run, snapshot)


# Claude: the status-line capture is the report


def _claude(run: _Run) -> ProviderResult:
    now = run.clock()
    if run.account.capture is None:
        return _result(run, "subscription", "error", diagnostic=INVALID_PAYLOAD)
    try:
        capture = claude_limits.read_capture_report(Path(run.account.capture), now)
    except claude_limits.CaptureError as exc:
        return _result(
            run,
            "subscription",
            "error",
            diagnostic=Diagnostic(
                "capture_invalid", f"Claude status-line capture is invalid: {exc}"
            ),
        )
    if capture is None:
        return _result(
            run,
            "subscription",
            "not_configured",
            diagnostic=Diagnostic(
                "no_capture",
                "No Claude status-line capture yet; it appears after the next Claude Code reply.",
            ),
        )
    captured_at, windows, issues = capture
    age = (now - datetime.fromisoformat(captured_at)).total_seconds()
    return replace(
        _ok(run, "subscription", SubscriptionData(None, None, windows), captured_at),
        cached=True,
        stale=age > claude_limits.DEFAULT_TTL_SECONDS,
        diagnostic=Diagnostic("capture_partial", " ".join(issues)) if issues else None,
    )


# Antigravity: on-demand `agy usage --json` and status-line capture


def _antigravity_capture(
    run: _Run, now: datetime
) -> tuple[ProviderResult | None, ProviderResult | None]:
    if run.account.capture is None:
        return None, None
    try:
        capture = antigravity_limits.read_capture_report(Path(run.account.capture), now)
    except antigravity_limits.CaptureError as exc:
        return None, _result(
            run,
            "subscription",
            "error",
            diagnostic=Diagnostic(
                "capture_invalid", f"Antigravity status-line capture is invalid: {exc}"
            ),
        )
    if capture is None:
        return None, None
    captured_at, windows, issues = capture
    age = (now - datetime.fromisoformat(captured_at)).total_seconds()
    return (
        replace(
            _ok(run, "subscription", SubscriptionData(None, None, windows), captured_at),
            cached=True,
            stale=age > antigravity_limits.DEFAULT_TTL_SECONDS,
            diagnostic=Diagnostic("capture_partial", " ".join(issues)) if issues else None,
        ),
        None,
    )


def _newer_result(
    snapshot: ProviderResult | None, capture_result: ProviderResult | None
) -> ProviderResult | None:
    if (
        snapshot is not None
        and snapshot.status == "ok"
        and snapshot.fetched_at is not None
        and capture_result is not None
        and capture_result.fetched_at is not None
    ):
        if datetime.fromisoformat(capture_result.fetched_at) >= datetime.fromisoformat(
            snapshot.fetched_at
        ):
            return capture_result
        return snapshot
    return capture_result or snapshot


def _serialized_save(
    budget: RefreshBudget | None,
    save_fn: Callable[[], Diagnostic | None],
) -> Diagnostic | None:
    if budget is None:
        return save_fn()
    if budget.cancel.is_set():
        return CacheError("cache_busy").diagnostic
    remaining = budget.deadline - time.monotonic()
    if remaining <= 0 or not budget.save_lock.acquire(timeout=remaining):
        return CacheError("cache_busy").diagnostic
    try:
        return save_fn()
    finally:
        budget.save_lock.release()


def _antigravity_fetch(run: _Run, home: str, best: ProviderResult | None) -> ProviderResult:
    attempt_at = run.clock()
    budget = run.budget
    try:
        payload = antigravity_subscription.read_usage(
            home,
            deadline=None if budget is None else budget.deadline,
            cancel=None if budget is None else budget.cancel,
        )
        data = antigravity_subscription.parse_usage(payload)
    except antigravity_subscription.AntigravityUsageError as exc:
        diagnostic = exc.diagnostic
        status: Status = (
            "not_configured" if diagnostic.code in ("not_configured", "not_signed_in") else "error"
        )
        return _stale(_result(run, "subscription", status, diagnostic=diagnostic), best)
    except InvalidPayload:
        return _stale(_result(run, "subscription", "error", diagnostic=INVALID_PAYLOAD), best)
    result = _ok(run, "subscription", data, attempt_at)
    scope = fingerprint("antigravity", os.path.abspath(home))
    key = CacheKey("antigravity", "subscription", scope, account=run.account.id)
    warning = _serialized_save(budget, lambda: run.cache.save(key, result, now=attempt_at))
    return replace(result, diagnostic=warning)


def _antigravity_cached(
    run: _Run,
    best: ProviderResult | None,
    capture_error: ProviderResult | None,
    cache_error: ProviderResult | None,
    opt_in: Diagnostic,
) -> ProviderResult:
    if best is not None:
        return best
    if capture_error is not None:
        return capture_error
    if cache_error is not None:
        return cache_error
    if run.config.usage_antigravity_auth != "agent":
        return _result(run, "subscription", "not_configured", diagnostic=opt_in)
    return _result(run, "subscription", "uncached", diagnostic=CACHE_MISS)


def _antigravity_unconfigured(
    run: _Run,
    capture_result: ProviderResult | None,
    capture_error: ProviderResult | None,
    snapshot: ProviderResult | None,
    opt_in: Diagnostic,
) -> ProviderResult:
    fallback = capture_result or capture_error
    if fallback is not None:
        return fallback
    if snapshot is not None and run.mode is ReportMode.DEFAULT:
        return snapshot
    return _result(run, "subscription", "not_configured", diagnostic=opt_in)


def _antigravity(run: _Run) -> ProviderResult:
    now = run.clock()
    home = run.account.home
    scope = fingerprint("antigravity", os.path.abspath(home)) if home is not None else None
    query = AccountQuery(run.account.id, "antigravity", "subscription", fingerprint=scope)
    snapshot: ProviderResult | None = None
    cache_error: ProviderResult | None = None
    try:
        found = run.cache.latest_for(query, now=now, cache_seconds=run.config.usage_cache_seconds)
        if found is not None:
            snapshot = _with_account(run, found)
    except CacheError as exc:
        cache_error = _result(run, "subscription", "error", diagnostic=exc.diagnostic)
    capture_result, capture_error = _antigravity_capture(run, now)
    best = _newer_result(snapshot, capture_result)
    opt_in = Diagnostic(
        "opt_in_required",
        "Reading the Antigravity login needs rl config set usage.antigravity_auth agent.",
    )
    if run.mode is ReportMode.CACHED:
        return _antigravity_cached(run, best, capture_error, cache_error, opt_in)
    if run.config.usage_antigravity_auth != "agent":
        return _antigravity_unconfigured(run, capture_result, capture_error, snapshot, opt_in)
    if (
        run.mode is ReportMode.DEFAULT
        and run.config.usage_cache_seconds
        and best is not None
        and not best.stale
    ):
        return best
    home = run.account.home
    if home is None:
        return _result(run, "subscription", "error", diagnostic=INVALID_PAYLOAD)
    if run.budget is not None and run.budget.expired():
        return _stale(_result(run, "subscription", "error", diagnostic=REFRESH_TIMEOUT), best)
    try:
        with accounts.home_lock(run.context, home):
            accounts.find_account(run.context, run.account.id)
            return _antigravity_fetch(run, home, best)
    except AccountError as exc:
        if exc.code != "busy":
            return _result(
                run, "subscription", "error", diagnostic=Diagnostic(exc.code, exc.message)
            )
        busy = Diagnostic("busy", "Another rl process is reading this Antigravity profile.")
        return _stale(_result(run, "subscription", "error", diagnostic=busy), best)


# Codex: one app-server per profile folder, under that folder's lock


def _codex_capture(run: _Run, now: datetime) -> tuple[ProviderResult | None, ProviderResult | None]:
    if run.account.capture is None:
        return None, None
    try:
        capture = codex_limits.read_capture_report(Path(run.account.capture), now)
    except codex_limits.CaptureError as exc:
        return None, _result(
            run,
            "subscription",
            "error",
            diagnostic=Diagnostic(
                "capture_invalid", f"Codex session-end capture is invalid: {exc}"
            ),
        )
    if capture is None:
        return None, None
    captured_at, plan_type, windows, issues = capture
    age = (now - datetime.fromisoformat(captured_at)).total_seconds()
    return (
        replace(
            _ok(run, "subscription", SubscriptionData(plan_type, None, windows), captured_at),
            cached=True,
            stale=age > codex_limits.DEFAULT_TTL_SECONDS,
            diagnostic=Diagnostic("capture_partial", " ".join(issues)) if issues else None,
        ),
        None,
    )


def _codex_cached(
    run: _Run,
    best: ProviderResult | None,
    capture_error: ProviderResult | None,
    cache_error: ProviderResult | None,
    opt_in: Diagnostic | None,
) -> ProviderResult:
    if best is not None:
        return best
    if capture_error is not None:
        return capture_error
    if cache_error is not None:
        return cache_error
    if opt_in is not None:
        return _result(run, "subscription", "not_configured", diagnostic=opt_in)
    return _result(run, "subscription", "uncached", diagnostic=CACHE_MISS)


def _codex(run: _Run) -> ProviderResult:
    account, home = run.account, run.account.home
    if home is None:
        return _result(run, "subscription", "error", diagnostic=INVALID_PAYLOAD)
    now = run.clock()
    query = AccountQuery(account.id, "codex", "subscription")
    snapshot: ProviderResult | None = None
    cache_error: ProviderResult | None = None
    try:
        found = run.cache.latest_for(query, now=now, cache_seconds=run.config.usage_cache_seconds)
        if found is not None:
            snapshot = _with_account(run, found)
    except CacheError as exc:
        cache_error = _result(run, "subscription", "error", diagnostic=exc.diagnostic)
    capture_result, capture_error = _codex_capture(run, now)
    best = _newer_result(snapshot, capture_result)
    opt_in = (
        Diagnostic(
            "opt_in_required",
            "Reading the default Codex login needs rl config set usage.codex_auth agent.",
        )
        if account.origin == "detected" and run.config.usage_codex_auth != "agent"
        else None
    )
    if run.mode is ReportMode.CACHED:
        return _codex_cached(run, best, capture_error, cache_error, opt_in)
    if opt_in is not None:
        return _codex_cached(run, best, capture_error, None, opt_in)
    if not (Path(home) / "auth.json").is_file():
        return _stale(
            _result(
                run,
                "subscription",
                "not_configured",
                diagnostic=Diagnostic("not_signed_in", "This Codex profile is not signed in."),
            ),
            best,
        )
    if (
        run.mode is ReportMode.DEFAULT
        and run.config.usage_cache_seconds
        and best is not None
        and best.status == "ok"
        and not best.stale
    ):
        return best
    return _codex_locked(run, home, best)


def _codex_locked(run: _Run, home: str, snapshot: ProviderResult | None) -> ProviderResult:
    if run.budget is not None and run.budget.expired():
        return _stale(_result(run, "subscription", "error", diagnostic=REFRESH_TIMEOUT), snapshot)
    try:
        with accounts.home_lock(run.context, home):
            accounts.find_account(run.context, run.account.id)
            return _codex_fetch(run, home, snapshot)
    except AccountError as exc:
        if exc.code != "busy":
            return _result(
                run, "subscription", "error", diagnostic=Diagnostic(exc.code, exc.message)
            )
        return _stale(_result(run, "subscription", "error", diagnostic=BUSY), snapshot)


def _codex_fetch(run: _Run, home: str, snapshot: ProviderResult | None) -> ProviderResult:
    attempt_at = run.clock()
    budget = run.budget
    try:
        payload = codex_subscription.read_rate_limits(
            home,
            deadline=None if budget is None else budget.deadline,
            cancel=None if budget is None else budget.cancel,
        )
        scope, data = codex_subscription.parse_usage(payload, profile=os.path.abspath(home))
    except codex_subscription.CodexUsageError as exc:
        diagnostic = exc.diagnostic
        if diagnostic.code == "auth_denied":
            diagnostic = Diagnostic("not_signed_in", diagnostic.message)
        status: Status = (
            "not_configured" if diagnostic.code in ("not_configured", "not_signed_in") else "error"
        )
        return _stale(_result(run, "subscription", status, diagnostic=diagnostic), snapshot)
    except InvalidPayload:
        return _stale(_result(run, "subscription", "error", diagnostic=INVALID_PAYLOAD), snapshot)
    result = _ok(run, "subscription", data, attempt_at)
    key = CacheKey("codex", "subscription", scope or "unknown", account=run.account.id)
    warning = _serialized_save(budget, lambda: run.cache.save(key, result, now=attempt_at))
    return replace(result, diagnostic=warning)


# key accounts: a stored key or one from rl's environment


@dataclass(frozen=True)
class _Credential:
    secret: str
    fingerprint: str


def _known_fingerprint(account: Account, name: str, environment: Mapping[str, str]) -> str | None:
    if account.credential == "environment":
        variable = account.environment.get(name)
        value = environment.get(variable, "").strip() if variable else ""
        return accounts.environment_fingerprint(variable, value) if variable and value else None
    return account.fingerprints.get(name)


def _credential(run: _Run, name: str) -> _Credential | None:
    account = run.account
    if account.credential == "environment":
        variable = account.environment.get(name)
        value = run.context.environment.get(variable, "").strip() if variable else ""
        if not variable or not value:
            return None
        return _Credential(value, accounts.environment_fingerprint(variable, value))
    if name not in account.fields:
        return None
    budget = run.budget
    secret = run.store().get(
        account.id,
        name,
        deadline=None if budget is None else budget.deadline,
        cancel=None if budget is None else budget.cancel,
    )
    if secret is None:
        raise SecretStoreError("credential_unreadable")
    return _Credential(secret, accounts.secret_fingerprint(account.id, name, secret))


@dataclass(frozen=True)
class _Fetch:
    scope: Scope
    field: str
    endpoint: str
    days: int | None
    period: Callable[[datetime], tuple[str | None, str | None]]
    fetch: Callable[[str, datetime, tuple[str | None, str | None]], ReportData]


def _missing(run: _Run, item: _Fetch) -> ProviderResult:
    return _result(
        run,
        item.scope,
        "not_configured",
        diagnostic=Diagnostic("missing_key", "This account has no key for this report."),
    )


def _keyed_credential(run: _Run, item: _Fetch) -> _Credential | ProviderResult:
    if run.budget is not None and run.budget.expired():
        return _result(run, item.scope, "error", diagnostic=REFRESH_TIMEOUT)
    try:
        credential = _credential(run, item.field)
    except SecretStoreError as exc:
        if run.budget is not None and run.budget.expired():
            return _result(run, item.scope, "error", diagnostic=REFRESH_TIMEOUT)
        return _result(run, item.scope, "error", diagnostic=Diagnostic(exc.code, str(exc)))
    if credential is None:
        return _missing(run, item)
    return credential


def _keyed(run: _Run, item: _Fetch) -> ProviderResult:
    account = run.account
    query = AccountQuery(
        account.id,
        account.provider,
        item.scope,
        item.days,
        _known_fingerprint(account, item.field, run.context.environment),
    )
    if run.mode is ReportMode.CACHED:
        if query.fingerprint is None and not (
            account.credential == "environment" and account.scope == "subscription"
        ):
            return _missing(run, item)
        return _cached(run, query)
    resolved = _keyed_credential(run, item)
    if isinstance(resolved, ProviderResult):
        return resolved
    credential = resolved
    observed = run.clock()
    since, until = item.period(observed)
    key = CacheKey(
        account.provider,
        item.scope,
        credential.fingerprint,
        since,
        until,
        item.days,
        account=account.id,
    )
    backoff = BackoffKey(account.provider, item.endpoint, credential.fingerprint)
    secrets = (credential.secret,)
    snapshot, warning, blocked_until = None, None, None
    try:
        snapshot, blocked_until = run.cache.lookup_with_backoff(
            key, backoff, now=observed, cache_seconds=run.config.usage_cache_seconds
        )
        if snapshot is not None:
            result_to_dict(snapshot, secrets=secrets)
    except CacheError as exc:
        warning = exc.diagnostic
    except InvalidPayload:
        snapshot, warning = None, CacheError("cache_invalid").diagnostic
    if blocked_until is not None:
        return _stale(
            _result(
                run,
                item.scope,
                "error",
                diagnostic=Diagnostic(
                    "backoff",
                    "Requests for this report are paused until the retry time.",
                    blocked_until,
                ),
            ),
            snapshot,
        )
    if (
        run.mode is ReportMode.DEFAULT
        and run.config.usage_cache_seconds
        and snapshot is not None
        and snapshot.status == "ok"
        and not snapshot.stale
        and warning is None
    ):
        return _with_account(run, snapshot)
    attempt_at = run.clock()
    period = item.period(attempt_at)
    if period != (since, until):
        key, snapshot = replace(key, since=period[0], until=period[1]), None
    try:
        data = item.fetch(credential.secret, attempt_at, period)
        result = _ok(run, item.scope, data, attempt_at)
        result_to_dict(result, secrets=secrets)
    except _ProviderError as exc:
        result = _result(run, item.scope, "error", diagnostic=exc.diagnostic)
    except InvalidPayload:
        result = _result(run, item.scope, "error", diagnostic=INVALID_PAYLOAD)
    saved = _serialized_save(
        run.budget,
        lambda: run.cache.save(
            key,
            result,
            now=attempt_at,
            backoff_key=backoff,
            retry_at=result.diagnostic.retry_at if result.diagnostic else None,
            secrets=secrets,
        ),
    )
    if result.status == "error":
        return _stale(result, snapshot)
    return replace(result, diagnostic=saved or warning)


class _ProviderError(Exception):
    def __init__(self, diagnostic: Diagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(diagnostic.message)


def _no_period(_: datetime) -> tuple[str | None, str | None]:
    return None, None


def _openrouter(run: _Run, request: Request) -> tuple[ProviderResult, ...]:
    scopes = openrouter.SCOPES if request.report == "all" else (request.report,)

    def item(scope: TokenScope) -> _Fetch:
        days = request.days if scope == "activity" else None

        def period(now: datetime) -> tuple[str | None, str | None]:
            return openrouter.activity_bounds(now, days) if days is not None else (None, None)

        def fetch(
            secret: str, attempt_at: datetime, bounds: tuple[str | None, str | None]
        ) -> ReportData:
            try:
                body = openrouter.fetch_report(
                    scope, secret, attempt_at=attempt_at, clock=run.clock, transport=run.transport
                )
            except openrouter.OpenRouterUsageError as exc:
                raise _ProviderError(exc.diagnostic) from None
            since, until = bounds
            window = (since, until) if since is not None and until is not None else None
            return openrouter.parse_report(scope, body, period=window, secrets=(secret,))

        return _Fetch(scope, TOKEN_FIELDS[scope], scope, days, period, fetch)

    return tuple(_keyed(run, item(scope)) for scope in scopes)


def _subscription_key(run: _Run) -> ProviderResult:
    provider = run.account.provider
    deadline = None if run.budget is None else run.budget.deadline

    def fetch(secret: str, attempt_at: datetime, _: tuple[str | None, str | None]) -> ReportData:
        try:
            if provider == "droid":
                body = factory.fetch(
                    secret, transport=run.transport, clock=run.clock, deadline=deadline
                )
                return factory.parse(body, now=attempt_at, secrets=(secret,))
            if provider == "opencode-go":
                body = opencode_go.fetch(
                    secret, transport=run.transport, clock=run.clock, deadline=deadline
                )
                return opencode_go.parse(body, secrets=(secret,))
            if provider == "vercel-token-pass":
                body = vercel_token_pass.fetch(
                    secret, transport=run.transport, clock=run.clock, deadline=deadline
                )
                return vercel_token_pass.parse(body, secrets=(secret,))
            raise InvalidPayload
        except KeyHttpError as exc:
            raise _ProviderError(exc.diagnostic) from None

    return _keyed(run, _Fetch("subscription", "api_key", "subscription", None, _no_period, fetch))


def _results(run: _Run, request: Request) -> tuple[ProviderResult, ...]:
    account = run.account
    if account.credential == "claude_profile":
        return (_claude(run),)
    if account.credential == "codex_home":
        return (_codex(run),)
    if account.credential == "antigravity_capture":
        return (_antigravity(run),)
    if account.provider == "openrouter":
        return _openrouter(run, request)
    return (_subscription_key(run),)


def _open_store() -> SecretStore:
    return open_store()


def _usage_config() -> Config | None:
    try:
        config = load_config()
        usage_preference("usage.cache_seconds", config.usage_cache_seconds)
        usage_preference("usage.codex_auth", config.usage_codex_auth)
        usage_preference("usage.antigravity_auth", config.usage_antigravity_auth)
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return None
    return config


def account_document(
    account_id: str,
    request: Request,
    *,
    clock: Callable[[], datetime],
    transport: JsonGet | None = None,
    context: Context | None = None,
    store: Callable[[], SecretStore] = _open_store,
) -> AccountDocument:
    context = accounts.default_context() if context is None else context
    try:
        account = accounts.find_account(context, account_id)
    except AccountError as exc:
        return AccountDocument(request.kind, None, (), Diagnostic(exc.code, exc.message))
    if account.scope != request.kind:
        return AccountDocument(
            request.kind,
            account,
            (),
            Diagnostic("wrong_scope", f"This account has {account.scope} reports."),
        )
    config = _usage_config()
    if config is None:
        return AccountDocument(request.kind, account, (), INVALID_CONFIG)
    run = _Run(
        account,
        RemoteCache(clock=clock, version=2),
        ReportMode(request.mode),
        config,
        clock,
        remote_http.get if transport is None else transport,
        context,
        store,
    )
    return AccountDocument(request.kind, account, _results(run, request))


def all_accounts(request: Request, *, clock: Callable[[], datetime]) -> Sequence[AccountDocument]:
    context = accounts.default_context()
    try:
        found = accounts.list_accounts(context, None, include_hidden=False)
    except AccountError:
        return ()
    return tuple(
        account_document(account.id, request, clock=clock, context=context)
        for account in found
        if account.scope == request.kind
    )


@dataclass(frozen=True)
class LimitsDocument:
    results: tuple[ProviderResult, ...]
    diagnostic: Diagnostic | None = None

    def to_json(self) -> str:
        diagnostic = self.diagnostic
        return json.dumps(
            {
                "version": 1,
                "kind": "usage_limits",
                "diagnostic": None
                if diagnostic is None
                else {
                    "code": diagnostic.code,
                    "message": diagnostic.message,
                    "retry_at": diagnostic.retry_at,
                },
                "results": [result_to_dict(result) for result in self.results],
            },
            indent=2,
            allow_nan=False,
        )


def _saved_results(run: _Run) -> tuple[ProviderResult, ...]:
    try:
        results = _results(run, Request("subscription", ReportMode.CACHED))
        for result in results:
            result_to_dict(result)
    except (
        AttributeError,
        KeyError,
        OSError,
        OverflowError,
        RecursionError,
        TypeError,
        ValueError,
    ):
        account = run.account
        unlabelled = replace(run, account=replace(account, label=account.id))
        return (_result(unlabelled, "subscription", "error", diagnostic=REPORT_FAILED),)
    return results


def saved_limits(
    *, clock: Callable[[], datetime], context: Context | None = None
) -> LimitsDocument:
    """Every subscription account's saved report, read offline and without writing."""
    context = accounts.default_context() if context is None else context
    try:
        found = accounts.saved_accounts(context)
    except AccountError as exc:
        return LimitsDocument((), Diagnostic(exc.code, exc.message))
    config = _usage_config()
    if config is None:
        return LimitsDocument((), INVALID_CONFIG)
    cache = RemoteCache(clock=clock, version=2)
    return LimitsDocument(
        tuple(
            result
            for account in found
            if account.scope == "subscription"
            for result in _saved_results(
                _Run(
                    account,
                    cache,
                    ReportMode.CACHED,
                    config,
                    clock,
                    remote_http.get,
                    context,
                    _open_store,
                )
            )
        )
    )
