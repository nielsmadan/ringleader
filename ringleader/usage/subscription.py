from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from ..config import Config, load_config, usage_preference
from . import (
    accounts,
    antigravity_limits,
    antigravity_subscription,
    claude_credentials,
    claude_subscription,
    codex_subscription,
    homes,
    remote_http,
)
from .provider_environment import CLAUDE_PROFILE_OVERRIDES, CLAUDE_TOKEN_VAR
from .remote_cache import BackoffKey, CacheError, CacheKey, RemoteCache
from .remote_types import (
    Diagnostic,
    InvalidPayload,
    ProviderResult,
    ReportMode,
    Status,
    SubscriptionData,
    fingerprint,
    opaque_identity,
    result_to_dict,
)

SubscriptionProvider = Literal["claude", "codex", "antigravity"]
SOURCES: tuple[SubscriptionProvider, ...] = ("claude", "codex", "antigravity")
DEFAULT_SOURCES: tuple[SubscriptionProvider, ...] = ("claude", "codex")
INVALID_PAYLOAD = Diagnostic(
    "invalid_payload", "Provider returned invalid subscription usage data."
)


@dataclass(frozen=True, slots=True)
class _Target:
    provider: SubscriptionProvider
    home_path: Path | None = None
    home_label: str | None = None


def _result(
    provider: SubscriptionProvider,
    status: Status,
    *,
    identity: str | None = None,
    diagnostic: Diagnostic | None = None,
    data: SubscriptionData | None = None,
    fetched_at: str | None = None,
) -> ProviderResult:
    return ProviderResult(
        provider,
        "subscription",
        identity,
        status,
        fetched_at,
        False,
        False,
        data,
        diagnostic,
    )


def _with_home(result: ProviderResult, home_label: str | None) -> ProviderResult:
    return replace(result, home=home_label) if result.home != home_label else result


def _cached(
    targets: Sequence[_Target],
    cache: RemoteCache,
    *,
    now: datetime,
    cache_seconds: int,
    multi: bool,
) -> tuple[ProviderResult, ...]:
    try:
        if multi:
            snapshots = cache.latest_for_homes(
                [(t.provider, "subscription", None, t.home_label) for t in targets],
                now=now,
                cache_seconds=cache_seconds,
            )
        else:
            snapshots = cache.latest_many(
                [(t.provider, "subscription", None) for t in targets],
                now=now,
                cache_seconds=cache_seconds,
            )
    except CacheError as exc:
        return tuple(
            _with_home(_result(t.provider, "error", diagnostic=exc.diagnostic), t.home_label)
            for t in targets
        )
    return tuple(
        _with_home(snapshot, t.home_label)
        if snapshot is not None
        else _with_home(
            _result(
                t.provider,
                "uncached",
                diagnostic=Diagnostic(
                    "cache_miss", "No saved subscription snapshot. Refresh to fetch usage."
                ),
            ),
            t.home_label,
        )
        for t, snapshot in zip(targets, snapshots, strict=True)
    )


def _with_stale_data(result: ProviderResult, snapshot: ProviderResult | None) -> ProviderResult:
    if snapshot is None:
        return result
    return replace(
        result,
        data=snapshot.data,
        fetched_at=snapshot.fetched_at,
        cached=True,
        stale=True,
    )


def _claude_env(
    home_path: Path | None, environ: Mapping[str, str] = os.environ
) -> Mapping[str, str]:
    if home_path is None:
        return environ
    excluded = frozenset((*CLAUDE_PROFILE_OVERRIDES, CLAUDE_TOKEN_VAR))
    env = {k: v for k, v in environ.items() if k not in excluded}
    env["CLAUDE_CONFIG_DIR"] = str(home_path)
    return env


def _claude(
    config: Config,
    cache: RemoteCache,
    *,
    refresh: bool,
    clock: Callable[[], datetime],
    target: _Target,
) -> ProviderResult:
    now = clock()
    if target.home_path is not None and config.usage_claude_auth == "env":
        return _with_home(
            _result(
                "claude",
                "not_configured",
                diagnostic=Diagnostic(
                    "not_configured",
                    "Extra Claude homes require rl config set usage.claude_auth agent.",
                ),
            ),
            target.home_label,
        )
    try:
        credential, plan = claude_credentials.resolve_credential(
            config.usage_claude_auth,
            _claude_env(target.home_path),
            platform=sys.platform,
            home=Path.home(),
            now=now,
        )
    except claude_credentials.CredentialError as exc:
        return _with_home(
            _result("claude", exc.status, diagnostic=exc.diagnostic), target.home_label
        )
    identity = opaque_identity(credential.scope_key)
    cache_fp = (
        fingerprint("claude", "home", target.home_label, credential.scope_key)
        if target.home_path is not None and target.home_label is not None
        else credential.scope_key
    )
    key = CacheKey("claude", "subscription", cache_fp)
    backoff = BackoffKey("claude", "usage", credential.scope_key)
    secrets = (credential.access_token,)
    snapshot, warning, blocked_until = None, None, None
    try:
        observed = clock()
        snapshot, blocked_until = cache.lookup_with_backoff(
            key, backoff, now=observed, cache_seconds=config.usage_cache_seconds
        )
        if snapshot is not None:
            result_to_dict(snapshot, secrets=secrets)
    except CacheError as exc:
        warning = exc.diagnostic
    except InvalidPayload:
        snapshot = None
        warning = CacheError("cache_invalid").diagnostic
    if blocked_until is not None:
        return _with_stale_data(
            _with_home(
                _result(
                    "claude",
                    "error",
                    identity=identity,
                    diagnostic=Diagnostic(
                        "backoff",
                        "Claude usage requests are paused until the retry time.",
                        blocked_until,
                    ),
                ),
                target.home_label,
            ),
            snapshot,
        )
    if (
        not refresh
        and config.usage_cache_seconds
        and snapshot is not None
        and snapshot.status == "ok"
        and not snapshot.stale
        and warning is None
    ):
        return _with_home(snapshot, target.home_label)

    attempt_at = clock()
    try:
        data = claude_subscription.fetch_usage(
            credential,
            plan,
            clock=clock,
            deadline=time.monotonic() + remote_http.HTTP_SECONDS,
            transport=remote_http.get,
        )
        result = _with_home(
            _result(
                "claude",
                "ok",
                identity=identity,
                data=data,
                fetched_at=attempt_at.astimezone(UTC).isoformat(),
            ),
            target.home_label,
        )
        result_to_dict(result, secrets=secrets)
    except claude_subscription.ClaudeUsageError as exc:
        result = _with_home(
            _result("claude", "error", identity=identity, diagnostic=exc.diagnostic),
            target.home_label,
        )
    except InvalidPayload:
        result = _with_home(
            _result("claude", "error", identity=identity, diagnostic=INVALID_PAYLOAD),
            target.home_label,
        )
    saved = cache.save(
        key,
        result,
        now=attempt_at,
        backoff_key=backoff,
        secrets=secrets,
        retry_at=result.diagnostic.retry_at if result.diagnostic else None,
    )
    if result.status == "error":
        return _with_stale_data(result, snapshot)
    return replace(result, diagnostic=saved or warning)


def _codex_not_configured_message() -> str:
    try:
        added = [
            account
            for account in accounts.saved_accounts(accounts.default_context())
            if account.provider == "codex" and account.origin == "added"
        ]
    except accounts.AccountError:
        added = []
    if not added:
        return "Enable Codex usage with rl config set usage.codex_auth agent."
    commands = ", ".join(f"rl usage subscription --account={account.id}" for account in added)
    return (
        "Reading the default Codex login needs rl config set usage.codex_auth agent. "
        f"For added Codex accounts, run {commands}."
    )


def _codex(
    config: Config,
    cache: RemoteCache,
    *,
    now: datetime,
    target: _Target,
) -> ProviderResult:
    if config.usage_codex_auth != "agent":
        return _with_home(
            _result(
                "codex",
                "not_configured",
                diagnostic=Diagnostic("not_configured", _codex_not_configured_message()),
            ),
            target.home_label,
        )
    if target.home_path is not None and not (target.home_path / "auth.json").is_file():
        return _with_home(
            _result(
                "codex",
                "not_configured",
                diagnostic=Diagnostic(
                    "not_signed_in",
                    f"Codex home {target.home_label or target.home_path} is not signed in.",
                ),
            ),
            target.home_label,
        )
    try:
        if target.home_path is None:
            payload = codex_subscription.read_rate_limits()
            profile = os.path.abspath(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        else:
            payload = codex_subscription.read_rate_limits(str(target.home_path))
            profile = os.path.abspath(str(target.home_path))
        scope, data = codex_subscription.parse_usage(payload, profile=profile)
    except codex_subscription.CodexUsageError as exc:
        status: Status = "not_configured" if exc.diagnostic.code == "not_configured" else "error"
        return _with_home(_result("codex", status, diagnostic=exc.diagnostic), target.home_label)
    except InvalidPayload:
        return _with_home(_result("codex", "error", diagnostic=INVALID_PAYLOAD), target.home_label)
    result = _with_home(
        _result(
            "codex",
            "ok",
            identity=data.account_label,
            data=data,
            fetched_at=now.astimezone(UTC).isoformat(),
        ),
        target.home_label,
    )
    cache_fp = (
        fingerprint("codex", "home", target.home_label, scope or profile)
        if target.home_path is not None and target.home_label is not None
        else (scope or "unknown")
    )
    warning = cache.save(CacheKey("codex", "subscription", cache_fp), result, now=now)
    return replace(result, diagnostic=warning)


def _antigravity(
    config: Config,
    cache: RemoteCache,
    *,
    refresh: bool,
    clock: Callable[[], datetime],
    target: _Target,
) -> ProviderResult:
    now = clock()
    if config.usage_antigravity_auth != "agent":
        return _with_home(
            _result(
                "antigravity",
                "not_configured",
                diagnostic=Diagnostic(
                    "not_configured",
                    "Enable Antigravity usage with rl config set usage.antigravity_auth agent.",
                ),
            ),
            target.home_label,
        )
    home = str(target.home_path) if target.home_path is not None else None
    resolved_home = os.path.abspath(home) if home is not None else os.path.abspath(Path.home())
    cache_fp = (
        fingerprint("antigravity", "home", target.home_label, resolved_home)
        if target.home_path is not None and target.home_label is not None
        else fingerprint("antigravity", resolved_home)
    )
    key = CacheKey("antigravity", "subscription", cache_fp)
    backoff = BackoffKey("antigravity", "subscription", cache_fp)
    snapshot: ProviderResult | None = None
    warning: Diagnostic | None = None
    try:
        snapshot, _blocked = cache.lookup_with_backoff(
            key, backoff, now=now, cache_seconds=config.usage_cache_seconds
        )
    except CacheError as exc:
        warning = exc.diagnostic
    if (
        not refresh
        and config.usage_cache_seconds
        and snapshot is not None
        and snapshot.status == "ok"
        and not snapshot.stale
        and warning is None
    ):
        return _with_home(snapshot, target.home_label)
    attempt_at = clock()
    try:
        payload = antigravity_subscription.read_usage(home)
        data = antigravity_subscription.parse_usage(payload)
    except antigravity_subscription.AntigravityUsageError as exc:
        status: Status = "not_configured" if exc.diagnostic.code == "not_configured" else "error"
        return _with_stale_data(
            _with_home(
                _result("antigravity", status, diagnostic=exc.diagnostic), target.home_label
            ),
            snapshot,
        )
    except InvalidPayload:
        return _with_stale_data(
            _with_home(
                _result("antigravity", "error", diagnostic=INVALID_PAYLOAD), target.home_label
            ),
            snapshot,
        )
    result = _with_home(
        _result(
            "antigravity",
            "ok",
            data=data,
            fetched_at=attempt_at.astimezone(UTC).isoformat(),
        ),
        target.home_label,
    )
    saved = cache.save(key, result, now=attempt_at)
    account_id = (
        accounts.detected_id("antigravity", "statusline")
        if target.home_path is None
        else (
            accounts.detected_id("antigravity", f"home:{target.home_label}:{resolved_home}")
            if target.home_label is not None
            else None
        )
    )
    if account_id is not None:
        v2 = RemoteCache(clock=clock, version=2)
        v2_key = CacheKey(
            "antigravity",
            "subscription",
            fingerprint("antigravity", resolved_home),
            account=account_id,
        )
        v2_result = replace(result, home=None)
        v2_warning = v2.save(v2_key, v2_result, now=attempt_at)
        saved = saved or v2_warning
    return replace(result, diagnostic=saved or warning)


def _online(
    target: _Target,
    config: Config,
    cache: RemoteCache,
    *,
    refresh: bool,
    clock: Callable[[], datetime],
) -> ProviderResult:
    key = f"usage.{target.provider}_auth"
    try:
        usage_preference(key, getattr(config, key.replace(".", "_")))
    except ValueError as exc:
        return _with_home(
            _result(target.provider, "error", diagnostic=Diagnostic("invalid_config", str(exc))),
            target.home_label,
        )
    if target.provider == "claude":
        return _claude(config, cache, refresh=refresh, clock=clock, target=target)
    if target.provider == "antigravity":
        return _antigravity(config, cache, refresh=refresh, clock=clock, target=target)
    return _codex(config, cache, now=clock(), target=target)


def _subscription_targets(
    requested: Sequence[SubscriptionProvider],
    config: Config,
    home_args: Sequence[str],
) -> tuple[tuple[_Target, ...], bool]:
    configured, _problems = homes.parse_config_homes(config.usage_homes, homes.CONFIG_SOURCES)
    sub_configured = tuple(h for h in configured if h.source in SOURCES)
    entries, _labels = homes.resolve_homes(
        requested,
        sub_configured,
        home_args,
        valid_sources=SOURCES,
        known_extra_labels={h.label for h in configured},
        require_filter_match=True,
    )
    has_configured_antigravity = any(h.source == "antigravity" for h in sub_configured)
    has_default_antigravity = (
        Path.home() / ".gemini" / "antigravity-cli"
    ).is_dir() or os.path.lexists(antigravity_limits.default_capture_path())
    if not home_args and has_configured_antigravity and not has_default_antigravity:
        entries = tuple(e for e in entries if not (e.source == "antigravity" and e.path is None))
    multi = bool(home_args) or any(entry.path is not None for entry in entries)
    targets = tuple(
        _Target(
            cast(SubscriptionProvider, entry.source), entry.path, entry.label if multi else None
        )
        for entry in entries
    )
    return targets, multi


def subscription_results(
    sources: Sequence[SubscriptionProvider],
    *,
    mode: ReportMode,
    now: datetime,
    clock: Callable[[], datetime] | None = None,
    home_args: Sequence[str] = (),
) -> tuple[ProviderResult, ...]:
    mode = ReportMode(mode)

    def fixed_clock() -> datetime:
        return now

    current_time = clock if clock is not None else fixed_clock
    requested = tuple(dict.fromkeys(sources)) or DEFAULT_SOURCES
    try:
        config = load_config()
        usage_preference("usage.cache_seconds", config.usage_cache_seconds)
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return tuple(
            _result(
                provider,
                "error",
                diagnostic=Diagnostic(
                    "invalid_config",
                    "Usage configuration is invalid. Check usage.cache_seconds and config.json.",
                ),
            )
            for provider in requested
        )
    targets, multi = _subscription_targets(requested, config, home_args)
    cache = RemoteCache(clock=current_time)
    if mode is ReportMode.CACHED:
        return _cached(
            targets,
            cache,
            now=current_time(),
            cache_seconds=config.usage_cache_seconds,
            multi=multi,
        )
    return tuple(
        _online(target, config, cache, refresh=mode is ReportMode.REFRESH, clock=current_time)
        for target in targets
    )
