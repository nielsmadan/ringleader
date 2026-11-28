import io
import json
import sys
from datetime import UTC, datetime, timedelta

import pytest
from ringleader.cli import main
from ringleader.usage import factory, opencode_go, remote_cache, remote_http, secret_store
from ringleader.usage.remote_types import HttpReply, InvalidPayload, QuotaWindow

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
FACTORY_KEY = "fk-canary-factory-91"
OPENCODE_KEY = "oc-canary-go-73"
FACTORY_BODY = {
    "usesTokenRateLimitsBilling": True,
    "limits": {
        "standard": {
            "fiveHour": {"usedPercent": 12, "secondsRemaining": 3600},
            "weekly": {"usedPercent": 134, "secondsRemaining": 86400},
            "monthly": {"usedPercent": 56, "windowEnd": "2026-11-01T00:00:00Z"},
        },
        "core": {
            "fiveHour": {"usedPercent": 0, "secondsRemaining": None},
            "weekly": {"usedPercent": 5, "windowEnd": "2026-12-01T00:00:00.000Z"},
            "monthly": {"usedPercent": 9, "secondsRemaining": 604800},
        },
    },
    "extraUsageBalanceCents": 0,
    "extraUsageAllowed": False,
}
OPENCODE_BODY = {
    "usage": {
        "rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-11-28T15:00:00.000Z"},
        "weekly": {
            "status": "rate-limited",
            "percent": 100,
            "resetsAt": "2026-11-30T00:00:00.000Z",
        },
        "monthly": {"status": "ok", "percent": 50, "resetsAt": "2026-12-01T00:00:00.000Z"},
    }
}


def test_factory_windows_cover_both_pools():
    data = factory.parse(json.dumps(FACTORY_BODY).encode(), now=NOW)
    assert data.windows == (
        QuotaWindow("standard:fiveHour", "5-hour", 12.0, 300, "2026-11-28T13:00:00+00:00"),
        QuotaWindow("standard:weekly", "Weekly", 100.0, 10080, "2026-11-29T12:00:00+00:00"),
        QuotaWindow("standard:monthly", "Monthly", 0.0, None, None),
        QuotaWindow("core:fiveHour", "Droid Core 5-hour", 0.0, 300, None),
        QuotaWindow("core:weekly", "Droid Core Weekly", 5.0, 10080, "2026-12-01T00:00:00+00:00"),
        QuotaWindow("core:monthly", "Droid Core Monthly", 9.0, None, "2026-12-05T12:00:00+00:00"),
    )


def test_factory_without_token_limits_has_no_windows():
    assert factory.parse(b'{"usesTokenRateLimitsBilling": false}', now=NOW).windows == ()


@pytest.mark.parametrize(
    "body",
    [
        b"[]",
        b'{"limits": {"standard": {"fiveHour": {"usedPercent": "12"}}}}',
        b'{"limits": {"standard": {"fiveHour": {"usedPercent": -1}}}}',
        b'{"limits": {"standard": {}}}',
        b"not json",
    ],
)
def test_factory_rejects_malformed_limits(body):
    with pytest.raises(InvalidPayload):
        factory.parse(body, now=NOW)


def test_opencode_go_meters():
    data = opencode_go.parse(json.dumps(OPENCODE_BODY).encode())
    assert data.plan == "Go"
    assert [(w.key, w.used_percent, w.duration_minutes, w.resets_at) for w in data.windows] == [
        ("rolling", 30.0, 300, "2026-11-28T15:00:00+00:00"),
        ("weekly", 100.0, 10080, "2026-11-30T00:00:00+00:00"),
        ("monthly", 50.0, None, "2026-12-01T00:00:00+00:00"),
    ]


@pytest.mark.parametrize(
    "body", [b'{"rolling": {}}', b'{"usage": {"rolling": {"percent": true}}}', b'{"usage": []}']
)
def test_opencode_go_rejects_malformed_usage(body):
    with pytest.raises(InvalidPayload):
        opencode_go.parse(body)


def test_both_endpoints_are_allowlisted_exactly():
    assert remote_http.validate_endpoint(factory.LIMITS_URL) == (
        "api.factory.ai",
        "/api/billing/limits",
    )
    assert remote_http.validate_endpoint(opencode_go.USAGE_URL) == (
        "opencode.ai",
        "/inference/go/v1/usage",
    )
    for url in (
        "https://opencode.ai/zen/go/v1/usage",
        "https://api.factory.ai/api/app/auth/me",
        "http://opencode.ai/inference/go/v1/usage",
    ):
        with pytest.raises(remote_http.RemoteHttpError):
            remote_http.validate_endpoint(url)


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "world"
    root.mkdir()
    (root / ".gui-world").write_text("")
    monkeypatch.setenv(secret_store.FILE_VARIABLE, str(root / "secrets.json"))
    monkeypatch.setattr(remote_cache, "utc_now", lambda: NOW)
    calls = []
    replies = {
        factory.LIMITS_URL: HttpReply(200, {}, json.dumps(FACTORY_BODY).encode()),
        opencode_go.USAGE_URL: HttpReply(200, {}, json.dumps(OPENCODE_BODY).encode()),
    }

    def fake(url, headers, *, deadline):
        calls.append((url, headers["Authorization"]))
        return replies[url]

    monkeypatch.setattr(remote_http, "get", fake)
    return calls, replies


def _usage(capsys, monkeypatch, *argv, stdin=b""):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    assert main(["usage", *argv]) == 0
    return json.loads(capsys.readouterr().out)


def _add(capsys, monkeypatch, provider, key):
    return _usage(
        capsys,
        monkeypatch,
        "account",
        "add",
        "--json",
        f"--provider={provider}",
        "--label=Mine",
        stdin=json.dumps({"api_key": key}).encode(),
    )["account"]["id"]


@pytest.mark.parametrize(
    "case",
    [
        ("droid", FACTORY_KEY, factory.LIMITS_URL, 6),
        ("opencode-go", OPENCODE_KEY, opencode_go.USAGE_URL, 3),
    ],
)
def test_key_accounts_fetch_with_their_bearer_key(capsys, monkeypatch, env, case):
    provider, key, url, windows = case
    calls, _ = env
    account = _add(capsys, monkeypatch, provider, key)
    doc = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account}")
    [result] = doc["results"]
    assert (result["provider"], result["status"]) == (provider, "ok")
    assert len(result["data"]["windows"]) == windows
    assert calls == [(url, f"Bearer {key}")]
    [cached] = _usage(
        capsys, monkeypatch, "subscription", "--json", f"--account={account}", "--cached"
    )["results"]
    assert (cached["status"], cached["cached"]) == ("ok", True)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "case",
    [
        (401, {}, "auth_denied", None),
        (403, {}, "scope_denied", None),
        (429, {"Retry-After": "60"}, "rate_limited", "2026-11-28T12:01:00+00:00"),
        (503, {}, "service_unavailable", None),
        (500, {}, "http_error", None),
    ],
)
def test_key_account_http_failures(capsys, monkeypatch, env, case):
    status, headers, code, retry = case
    _, replies = env
    replies[factory.LIMITS_URL] = HttpReply(status, headers, b"")
    account = _add(capsys, monkeypatch, "droid", FACTORY_KEY)
    out = json.dumps(_usage(capsys, monkeypatch, "subscription", "--json", f"--account={account}"))
    [result] = json.loads(out)["results"]
    assert (result["status"], result["diagnostic"]["code"]) == ("error", code)
    assert result["diagnostic"]["retry_at"] == retry
    assert FACTORY_KEY not in out


def test_a_key_echoed_by_the_provider_is_refused(capsys, monkeypatch, env):
    _, replies = env
    replies[opencode_go.USAGE_URL] = HttpReply(
        200, {}, json.dumps({"usage": {}, "note": OPENCODE_KEY}).encode()
    )
    account = _add(capsys, monkeypatch, "opencode-go", OPENCODE_KEY)
    [result] = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account}")[
        "results"
    ]
    assert result["diagnostic"]["code"] == "invalid_payload"


def test_environment_droid_account(capsys, monkeypatch, env):
    calls, _ = env
    monkeypatch.setenv("FACTORY_API_KEY", FACTORY_KEY)
    account = _usage(capsys, monkeypatch, "account", "list", "--json")["accounts"][0]
    assert (account["provider"], account["credential"]) == ("droid", "environment")
    [result] = _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account['id']}")[
        "results"
    ]
    assert result["status"] == "ok" and calls == [(factory.LIMITS_URL, f"Bearer {FACTORY_KEY}")]


def test_rate_limit_backoff_spans_refreshes(capsys, monkeypatch, env):
    calls, replies = env
    replies[opencode_go.USAGE_URL] = HttpReply(429, {"Retry-After": "300"}, b"")
    account = _add(capsys, monkeypatch, "opencode-go", OPENCODE_KEY)
    _usage(capsys, monkeypatch, "subscription", "--json", f"--account={account}", "--refresh")
    [paused] = _usage(
        capsys, monkeypatch, "subscription", "--json", f"--account={account}", "--refresh"
    )["results"]
    assert paused["diagnostic"]["code"] == "backoff"
    assert paused["diagnostic"]["retry_at"] == (NOW + timedelta(minutes=5)).isoformat()
    assert len(calls) == 1
