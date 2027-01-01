import io
import json
import sys
from datetime import UTC, datetime, timedelta

import pytest
from ringleader.cli import main
from ringleader.usage import (
    factory,
    opencode_go,
    remote_cache,
    remote_http,
    secret_store,
    vercel_token_pass,
)
from ringleader.usage.accounts import detected_id
from ringleader.usage.remote_types import (
    HttpReply,
    InvalidPayload,
    QuotaWindow,
    SubscriptionData,
)

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
FACTORY_KEY = "fk-canary-factory-91"
OPENCODE_KEY = "oc-canary-go-73"
VERCEL_KEY = "vck-canary-pass-58"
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

VERCEL_BODY = {
    "balance": "3",
    "token_pass": {
        "granted": "80",
        "remaining": "64",
        "resets_at": "2027-02-01T00:00:00.000Z",
        "window": None,
    },
    "total_used": "7.5",
}

VERCEL_WINDOW = {
    "limit": "16",
    "used": "4",
    "started_at": "2026-11-28T10:00:00.000Z",
    "resets_at": "2026-11-28T15:00:00.000Z",
}


def _pass(**changes):
    return json.dumps({"token_pass": {**VERCEL_BODY["token_pass"], **changes}}).encode()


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


def test_vercel_token_pass_monthly_allowance():
    data = vercel_token_pass.parse(json.dumps(VERCEL_BODY).encode())
    assert data == SubscriptionData(
        "Token Pass",
        None,
        (QuotaWindow("monthly", "Monthly", 20.0, None, "2027-02-01T00:00:00+00:00"),),
    )


@pytest.mark.parametrize(
    ("changes", "percent"),
    [
        pytest.param({"remaining": "0"}, 100.0, id="used-up"),
        pytest.param({"remaining": "-3.5"}, 100.0, id="overdrawn"),
        pytest.param({"remaining": "81"}, 0.0, id="more-than-granted"),
        pytest.param({"granted": 80, "remaining": 20.0}, 75.0, id="json-numbers"),
        pytest.param({"granted": None}, None, id="granted-null"),
    ],
)
def test_vercel_token_pass_percent_used(changes, percent):
    [window] = vercel_token_pass.parse(_pass(**changes)).windows
    assert (window.key, window.used_percent) == ("monthly", percent)
    assert window.resets_at == "2027-02-01T00:00:00+00:00"


def test_vercel_token_pass_without_granted_has_an_unknown_percent():
    body = b'{"token_pass": {"remaining": "64", "resets_at": "2027-02-01T00:00:00.000Z"}}'
    assert vercel_token_pass.parse(body).windows == (
        QuotaWindow("monthly", "Monthly", None, None, "2027-02-01T00:00:00+00:00"),
    )


@pytest.mark.parametrize(
    ("changes", "percent", "resets_at"),
    [
        pytest.param({}, 25.0, "2026-11-28T15:00:00+00:00", id="active"),
        pytest.param({"used": "16.5"}, 100.0, "2026-11-28T15:00:00+00:00", id="over-the-limit"),
        pytest.param(
            {"used": "0", "started_at": None, "resets_at": None}, 0.0, None, id="not-started"
        ),
    ],
)
def test_vercel_token_pass_five_hour_window(changes, percent, resets_at):
    windows = vercel_token_pass.parse(_pass(window={**VERCEL_WINDOW, **changes})).windows
    assert windows[0] == QuotaWindow("rolling", "5-hour", percent, 300, resets_at)
    assert [window.key for window in windows] == ["rolling", "monthly"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b'{"balance": "0", "total_used": "1"}', id="absent"),
        pytest.param(b'{"token_pass": null}', id="null"),
    ],
)
def test_a_vercel_account_without_the_pass_has_no_windows(body):
    assert vercel_token_pass.parse(body) == SubscriptionData(None, None, ())


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"[]", id="not-an-object"),
        pytest.param(b"not json", id="not-json"),
        pytest.param(b'{"token_pass": false}', id="pass-not-an-object"),
        pytest.param(b'{"token_pass": {"granted": "150"}}', id="remaining-missing"),
        pytest.param(_pass(remaining="lots"), id="remaining-text"),
        pytest.param(_pass(remaining="1_0"), id="remaining-not-decimal"),
        pytest.param(_pass(remaining=True), id="remaining-boolean"),
        pytest.param(_pass(remaining="NaN"), id="remaining-nan"),
        pytest.param(_pass(remaining=float("nan")), id="remaining-json-nan"),
        pytest.param(_pass(granted="Infinity"), id="granted-infinity"),
        pytest.param(_pass(granted="9" * 400), id="granted-overflows"),
        pytest.param(_pass(granted="0"), id="granted-zero"),
        pytest.param(_pass(granted="-1"), id="granted-negative"),
        pytest.param(_pass(remaining=None), id="remaining-null"),
        pytest.param(_pass(granted=None, remaining=None), id="remaining-null-without-granted"),
        pytest.param(_pass(resets_at="soon"), id="reset-unreadable"),
        pytest.param(_pass(window="5h"), id="window-not-an-object"),
        pytest.param(_pass(window={}), id="window-empty"),
        pytest.param(_pass(window={**VERCEL_WINDOW, "used": None}), id="window-used-null"),
        pytest.param(_pass(window={**VERCEL_WINDOW, "limit": "0"}), id="window-limit-zero"),
    ],
)
def test_vercel_token_pass_rejects_malformed_credits(body):
    with pytest.raises(InvalidPayload):
        vercel_token_pass.parse(body)


def test_key_endpoints_are_allowlisted_exactly():
    assert remote_http.validate_endpoint(factory.LIMITS_URL) == (
        "api.factory.ai",
        "/api/billing/limits",
    )
    assert remote_http.validate_endpoint(opencode_go.USAGE_URL) == (
        "opencode.ai",
        "/inference/go/v1/usage",
    )
    assert remote_http.validate_endpoint(vercel_token_pass.CREDITS_URL) == (
        "ai-gateway.vercel.sh",
        "/v1/credits",
    )
    for url in (
        "https://ai-gateway.vercel.sh/v1/models",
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
        vercel_token_pass.CREDITS_URL: HttpReply(200, {}, json.dumps(VERCEL_BODY).encode()),
    }

    def fake(url, headers, *, deadline, cancel=None):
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
        ("vercel-token-pass", VERCEL_KEY, vercel_token_pass.CREDITS_URL, 1),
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


def test_limits_refresh_reads_the_environment_vercel_account(capsys, monkeypatch, env):
    calls, _ = env
    monkeypatch.setenv("AI_GATEWAY_API_KEY", VERCEL_KEY)
    [result] = _usage(capsys, monkeypatch, "limits", "--refresh", "--json")["results"]
    assert detected_id("vercel-token-pass", "environment") == "vercel-token-pass-e15c3a42775a"
    assert result["account"]["id"] == "vercel-token-pass-e15c3a42775a"
    assert (result["status"], result["data"]["windows"][0]["used_percent"]) == ("ok", 20.0)
    assert calls == [(vercel_token_pass.CREDITS_URL, f"Bearer {VERCEL_KEY}")]
