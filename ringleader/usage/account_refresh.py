from __future__ import annotations

import json
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from . import account_reports, accounts, remote_http
from .account_reports import (
    INVALID_CONFIG,
    INVALID_PAYLOAD,
    REFRESH_TIMEOUT,
    REPORT_FAILED,
    RefreshBudget,
    Request,
    _antigravity_cached,
    _antigravity_capture,
    _claude,
    _codex_cached,
    _codex_capture,
    _known_fingerprint,
    _newer_result,
    _open_store,
    _result,
    _results,
    _Run,
    _stale,
    _usage_config,
    _with_account,
)
from .accounts import Account, AccountError, Context
from .remote_cache import AccountQuery, BackoffKey, CacheError, CacheKey, RemoteCache
from .remote_types import (
    AccountRef,
    Diagnostic,
    JsonGet,
    ProviderResult,
    ReportMode,
    fingerprint,
    result_to_dict,
)
from .secret_store import SecretStore

CAPTURE_ONLY = Diagnostic("capture_only", "Claude usage comes from the status-line capture.")
DEFAULT_REFRESH_TIMEOUT = 60.0
_REAP_GRACE = 1.0
_POLL_SLICE = 0.05
_STRICT_NONFATAL_CODES = (CAPTURE_ONLY.code, "opt_in_required")
_MAX_WORKERS = 32
_AGE_UNITS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_AGE_PATTERN = re.compile(r"([0-9]+)(s|m|h|d|w)")
RefreshOutcome = Literal["refreshed", "fresh", "failed", "not_fetchable"]


def parse_age_duration(text: str, *, allow_zero: bool = True) -> float:
    match = _AGE_PATTERN.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"invalid duration {text!r}: use <n>s, <n>m, <n>h, <n>d or <n>w")
    seconds = int(match.group(1)) * _AGE_UNITS[match.group(2)]
    if not allow_zero and seconds <= 0:
        raise ValueError(f"invalid duration {text!r}: must be greater than zero")
    return float(seconds)


@dataclass(frozen=True)
class RefreshEntry:
    account: AccountRef
    outcome: RefreshOutcome
    code: str | None = None
    message: str | None = None
    retry_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "account": {
                "id": self.account.id,
                "label": self.account.label,
                "provider": self.account.provider,
                "origin": self.account.origin,
            },
            "outcome": self.outcome,
            "code": self.code,
            "message": self.message,
            "retry_at": self.retry_at,
        }


@dataclass(frozen=True)
class RefreshLimitsDocument:
    results: tuple[ProviderResult, ...]
    refresh: tuple[RefreshEntry, ...]
    diagnostic: Diagnostic | None = None

    @property
    def has_failures(self) -> bool:
        return self.diagnostic is not None or any(
            entry.outcome == "failed" for entry in self.refresh
        )

    @property
    def has_strict_failures(self) -> bool:
        return self.has_failures or any(
            entry.outcome == "not_fetchable" and entry.code not in _STRICT_NONFATAL_CODES
            for entry in self.refresh
        )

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
                "refresh": [entry.to_dict() for entry in self.refresh],
            },
            indent=2,
            allow_nan=False,
        )


def _account_ref(account: Account) -> AccountRef:
    return AccountRef(account.id, account.label, account.provider, account.origin)


def _is_fresh(result: ProviderResult | None, *, now: datetime, older_than: float | None) -> bool:
    if older_than is None or result is None or result.status != "ok" or result.fetched_at is None:
        return False
    return (now - datetime.fromisoformat(result.fetched_at)).total_seconds() <= older_than


def _failed_entry(ref: AccountRef, diagnostic: Diagnostic | None) -> RefreshEntry:
    if diagnostic is None:
        return RefreshEntry(ref, "failed", "error", "Usage refresh failed.")
    return RefreshEntry(ref, "failed", diagnostic.code, diagnostic.message, diagnostic.retry_at)


def _to_refresh_pair(
    run: _Run, fetched: ProviderResult, previous: ProviderResult | None
) -> tuple[ProviderResult, RefreshEntry]:
    ref = _account_ref(run.account)
    if fetched.status == "ok":
        if fetched.diagnostic is not None and fetched.diagnostic.code in (
            "cache_write",
            "cache_busy",
        ):
            return fetched, _failed_entry(ref, fetched.diagnostic)
        return fetched, RefreshEntry(ref, "refreshed")
    if fetched.status == "not_configured":
        diag = fetched.diagnostic
        shown = _with_account(run, previous) if previous is not None else fetched
        return shown, RefreshEntry(
            ref,
            "not_fetchable",
            diag.code if diag else "not_configured",
            diag.message if diag else None,
        )
    shown = _stale(fetched, previous) if fetched.data is None and previous is not None else fetched
    return shown, _failed_entry(ref, fetched.diagnostic)


@dataclass(frozen=True)
class _PlannedRefresh:
    done: tuple[ProviderResult, RefreshEntry] | None
    due: bool
    previous: ProviderResult | None


def _plan_antigravity(run: _Run, *, now: datetime, older_than: float | None) -> _PlannedRefresh:
    account = run.account
    ref = _account_ref(account)
    home = account.home
    scope = fingerprint("antigravity", os.path.abspath(home)) if home is not None else None
    query = AccountQuery(account.id, "antigravity", "subscription", fingerprint=scope)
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
    if _is_fresh(best, now=now, older_than=older_than):
        assert best is not None
        return _PlannedRefresh((best, RefreshEntry(ref, "fresh")), False, None)
    opt_in = Diagnostic(
        "opt_in_required",
        "Reading the Antigravity login needs rl config set usage.antigravity_auth agent.",
    )
    if run.config.usage_antigravity_auth != "agent":
        return _PlannedRefresh(
            (
                _antigravity_cached(run, best, capture_error, cache_error, opt_in),
                RefreshEntry(ref, "not_fetchable", opt_in.code, opt_in.message),
            ),
            False,
            None,
        )
    if home is None:
        return _PlannedRefresh(
            (
                _result(run, "subscription", "error", diagnostic=INVALID_PAYLOAD),
                _failed_entry(ref, INVALID_PAYLOAD),
            ),
            False,
            None,
        )
    return _PlannedRefresh(None, True, best)


def _plan_codex(run: _Run, *, now: datetime, older_than: float | None) -> _PlannedRefresh:
    account = run.account
    ref = _account_ref(account)
    home = account.home
    if home is None:
        return _PlannedRefresh(
            (
                _result(run, "subscription", "error", diagnostic=INVALID_PAYLOAD),
                _failed_entry(ref, INVALID_PAYLOAD),
            ),
            False,
            None,
        )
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
    if account.origin == "detected" and run.config.usage_codex_auth != "agent":
        opt_in = Diagnostic(
            "opt_in_required",
            "Reading the default Codex login needs rl config set usage.codex_auth agent.",
        )
        return _PlannedRefresh(
            (
                _codex_cached(run, best, capture_error, cache_error, opt_in),
                RefreshEntry(ref, "not_fetchable", opt_in.code, opt_in.message),
            ),
            False,
            None,
        )
    if _is_fresh(best, now=now, older_than=older_than):
        assert best is not None
        return _PlannedRefresh((best, RefreshEntry(ref, "fresh")), False, None)
    if not (Path(home) / "auth.json").is_file():
        diag = Diagnostic("not_signed_in", "This Codex profile is not signed in.")
        shown = (
            best
            if best is not None
            else _result(run, "subscription", "not_configured", diagnostic=diag)
        )
        return _PlannedRefresh(
            (shown, RefreshEntry(ref, "not_fetchable", diag.code, diag.message)), False, None
        )
    return _PlannedRefresh(None, True, best)


def _plan_keyed(run: _Run, *, now: datetime, older_than: float | None) -> _PlannedRefresh:
    account = run.account
    ref = _account_ref(account)
    known_fp = _known_fingerprint(account, "api_key", run.context.environment)
    if known_fp is None:
        snapshot: ProviderResult | None = None
        if account.credential == "environment":
            try:
                snapshot = run.cache.latest_for(
                    AccountQuery(account.id, account.provider, "subscription"),
                    now=now,
                    cache_seconds=run.config.usage_cache_seconds,
                )
            except CacheError:
                snapshot = None
            if _is_fresh(snapshot, now=now, older_than=older_than):
                assert snapshot is not None
                return _PlannedRefresh(
                    (_with_account(run, snapshot), RefreshEntry(ref, "fresh")), False, None
                )
        diag = Diagnostic("missing_key", "This account has no key for this report.")
        shown = (
            _with_account(run, snapshot)
            if snapshot is not None
            else _result(run, "subscription", "not_configured", diagnostic=diag)
        )
        return _PlannedRefresh(
            (shown, RefreshEntry(ref, "not_fetchable", diag.code, diag.message)), False, None
        )
    key = CacheKey(account.provider, "subscription", known_fp, None, None, None, account=account.id)
    backoff = BackoffKey(account.provider, "subscription", known_fp)
    snapshot, warning, blocked_until = None, None, None
    try:
        snapshot, blocked_until = run.cache.lookup_with_backoff(
            key, backoff, now=now, cache_seconds=run.config.usage_cache_seconds
        )
    except CacheError as exc:
        warning = exc.diagnostic
    if _is_fresh(snapshot, now=now, older_than=older_than) and warning is None:
        assert snapshot is not None
        return _PlannedRefresh(
            (_with_account(run, snapshot), RefreshEntry(ref, "fresh")), False, None
        )
    if blocked_until is not None:
        diag = Diagnostic(
            "backoff",
            "Requests for this report are paused until the retry time.",
            blocked_until,
        )
        return _PlannedRefresh(
            (
                _stale(_result(run, "subscription", "error", diagnostic=diag), snapshot),
                _failed_entry(ref, diag),
            ),
            False,
            None,
        )
    return _PlannedRefresh(None, True, snapshot)


def _plan_account(run: _Run, *, now: datetime, older_than: float | None) -> _PlannedRefresh:
    credential = run.account.credential
    if credential == "claude_profile":
        ref = _account_ref(run.account)
        return _PlannedRefresh(
            (
                _claude(run),
                RefreshEntry(ref, "not_fetchable", CAPTURE_ONLY.code, CAPTURE_ONLY.message),
            ),
            False,
            None,
        )
    if credential == "antigravity_capture":
        return _plan_antigravity(run, now=now, older_than=older_than)
    if credential == "codex_home":
        return _plan_codex(run, now=now, older_than=older_than)
    return _plan_keyed(run, now=now, older_than=older_than)


def _report_failed_pair(
    run: _Run, previous: ProviderResult | None
) -> tuple[ProviderResult, RefreshEntry]:
    unlabelled_account = replace(run.account, label=run.account.id)
    unlabelled = replace(run, account=unlabelled_account)
    ref = _account_ref(unlabelled_account)
    return (
        _stale(_result(unlabelled, "subscription", "error", diagnostic=REPORT_FAILED), previous),
        _failed_entry(ref, REPORT_FAILED),
    )


def _safe_plan(run: _Run, *, now: datetime, older_than: float | None) -> _PlannedRefresh:
    try:
        plan = _plan_account(run, now=now, older_than=older_than)
        if plan.done is not None:
            result_to_dict(plan.done[0])
        return plan
    except (
        AttributeError,
        KeyError,
        OSError,
        OverflowError,
        RecursionError,
        TypeError,
        ValueError,
    ):
        return _PlannedRefresh(_report_failed_pair(run, None), False, None)


def _safe_fetch(run: _Run, previous: ProviderResult | None) -> tuple[ProviderResult, RefreshEntry]:
    try:
        (fetched,) = _results(run, Request("subscription", ReportMode.REFRESH))
        result, entry = _to_refresh_pair(run, fetched, previous)
        result_to_dict(result)
        return result, entry
    except (
        AttributeError,
        KeyError,
        OSError,
        OverflowError,
        RecursionError,
        TypeError,
        ValueError,
    ):
        return _report_failed_pair(run, previous)


def _wait_futures(
    pending: set[Future[tuple[ProviderResult, RefreshEntry]]],
    *,
    deadline: float,
    cancel: threading.Event,
) -> None:
    while pending and not cancel.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _done, pending = wait(pending, timeout=min(remaining, _POLL_SLICE))
    if pending:
        cancel.set()
        grace_end = time.monotonic() + _REAP_GRACE
        while pending:
            remaining = grace_end - time.monotonic()
            if remaining <= 0:
                break
            _done, pending = wait(pending, timeout=min(remaining, _POLL_SLICE))


def refresh_limits(
    *,
    clock: Callable[[], datetime],
    older_than: float | None = None,
    timeout: float = DEFAULT_REFRESH_TIMEOUT,
    transport: JsonGet | None = None,
    context: Context | None = None,
    store: Callable[[], SecretStore] = _open_store,
) -> RefreshLimitsDocument:
    """Refresh every visible subscription account that is due, under one shared deadline."""
    context = accounts.default_context() if context is None else context
    try:
        found = accounts.saved_accounts(context)
    except AccountError as exc:
        return RefreshLimitsDocument((), (), Diagnostic(exc.code, exc.message))
    config = _usage_config()
    if config is None:
        return RefreshLimitsDocument((), (), INVALID_CONFIG)

    subscription_accounts = [account for account in found if account.scope == "subscription"]
    now = clock()
    deadline = time.monotonic() + max(0.0, timeout)
    cancel = threading.Event()
    budget = RefreshBudget(deadline, cancel, threading.Lock())
    cache = RemoteCache(clock=clock, version=2, lock_deadline=deadline, cancel=cancel)
    effective_transport: JsonGet = (
        (
            lambda url, headers, *, deadline: remote_http.get(
                url, headers, deadline=deadline, cancel=cancel
            )
        )
        if transport is None
        else transport
    )

    runs: list[_Run] = []
    plans: list[_PlannedRefresh] = []
    for account in subscription_accounts:
        run = _Run(
            account,
            cache,
            ReportMode.REFRESH,
            config,
            clock,
            effective_transport,
            context,
            store,
            budget,
        )
        runs.append(run)
        plans.append(_safe_plan(run, now=now, older_than=older_than))

    due_indices = [index for index, plan in enumerate(plans) if plan.due]
    completed: dict[int, tuple[ProviderResult, RefreshEntry]] = {
        index: plan.done for index, plan in enumerate(plans) if plan.done is not None
    }

    received: int | None = None

    def handle_signal(signum: int, _frame: object) -> None:
        nonlocal received
        if received is None:
            received = signum
            cancel.set()

    if due_indices:
        with ExitStack() as handlers:
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    previous = signal.getsignal(signum)
                    if previous != signal.SIG_IGN:
                        handlers.callback(signal.signal, signum, previous)
                        signal.signal(signum, handle_signal)
            executor = ThreadPoolExecutor(max_workers=max(1, min(len(due_indices), _MAX_WORKERS)))
            futures: dict[Future[tuple[ProviderResult, RefreshEntry]], int] = {}
            try:
                for index in due_indices:
                    future = executor.submit(_safe_fetch, runs[index], plans[index].previous)
                    futures[future] = index
                _wait_futures(set(futures), deadline=deadline, cancel=cancel)
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
            for future, index in futures.items():
                if future.done() and not future.cancelled():
                    completed[index] = future.result()
                else:
                    run = runs[index]
                    completed[index] = (
                        _stale(
                            _result(run, "subscription", "error", diagnostic=REFRESH_TIMEOUT),
                            plans[index].previous,
                        ),
                        _failed_entry(_account_ref(run.account), REFRESH_TIMEOUT),
                    )
        if received is not None:
            signal.raise_signal(received)
            raise SystemExit(128 + received)

    results = tuple(completed[index][0] for index in range(len(subscription_accounts)))
    entries = tuple(completed[index][1] for index in range(len(subscription_accounts)))
    return RefreshLimitsDocument(results, entries)


__all__ = [
    "DEFAULT_REFRESH_TIMEOUT",
    "RefreshEntry",
    "RefreshLimitsDocument",
    "RefreshOutcome",
    "account_reports",
    "parse_age_duration",
    "refresh_limits",
]
