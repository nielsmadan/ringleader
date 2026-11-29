import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import camlock
import httpx
import pytest
from ringleader.camlock_connection import camlock_client
from ringleader.compaction.camlock_port import camlock_port, default_timeout_for
from ringleader.compaction.engine import (
    FatalError,
    Prompt,
    SessionError,
    TransientError,
    Truncated,
)

_SETTINGS = camlock.Settings(camlock.Provider.OPENROUTER, camlock.CredentialSource.ENVIRONMENT)
_ENV = {"OPENROUTER_API_KEY": "sk-or-v1-synthetic0000"}
_PROMPTS = [Prompt("system", "Be brief."), Prompt("user", "Compact this.")]


def _body(text: str = "digest", finish: str = "stop") -> dict[str, Any]:
    return {
        "model": "example/serving-model",
        "choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": text}}],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 48,
            "completion_tokens_details": {"reasoning_tokens": 32},
            "cost": 0.00042,
        },
    }


def _call(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    model: str = "standard",
    schema: dict[str, Any] | None = None,
) -> Any:
    with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        client = camlock_client(http_client=transport, environ=_ENV, model=model)
        port = camlock_port(client, _SETTINGS, effort="medium", timeout_for=lambda _: 5.0)
        return port(_PROMPTS, max_output_tokens=777, schema=schema)


@pytest.mark.parametrize("model", ["standard", "vendor/some-model"])
def test_request_carries_model_effort_cap_and_messages(model: str) -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=_body())

    reply = _call(handler, model=model)

    assert len(sent) == 1
    body = sent[0]
    expected_model = "vendor/some-model" if "/" in model else "openai/gpt-5.6-terra"
    assert body["model"] == expected_model
    assert body["reasoning"] == {"effort": "medium"}
    assert body["max_tokens"] == 777
    assert body["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Compact this."},
    ]
    assert reply.text == "digest"


def test_usage_and_model_map_to_reply() -> None:
    reply = _call(lambda _: httpx.Response(200, json=_body()))

    assert (
        reply.model,
        reply.input_tokens,
        reply.output_tokens,
        reply.reasoning_tokens,
        reply.cost_usd,
        reply.parsed,
    ) == ("example/serving-model", 120, 48, 32, 0.00042, None)


def test_schema_call_returns_parsed() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
    reply = _call(lambda _: httpx.Response(200, json=_body('{"a": 3}')), schema=schema)

    assert reply.parsed == {"a": 3}


def test_rate_limit_is_transient_with_retry_after() -> None:
    response = httpx.Response(429, headers={"Retry-After": "7"}, json={})
    with pytest.raises(TransientError) as caught:
        _call(lambda _: response)

    assert caught.value.retry_after == 7.0


def test_unauthorized_is_fatal() -> None:
    with pytest.raises(FatalError):
        _call(lambda _: httpx.Response(401, json={}))


def test_invalid_request_is_fatal_naming_model_and_effort() -> None:
    with pytest.raises(FatalError, match=r"compact\.model.*compact\.effort=medium"):
        _call(lambda _: httpx.Response(400, json={}))


def test_length_finish_is_truncated() -> None:
    with pytest.raises(Truncated) as caught:
        _call(lambda _: httpx.Response(200, json=_body("part", finish="length")))

    assert caught.value.reply is None


def test_content_filter_skips_the_session() -> None:
    with pytest.raises(SessionError) as caught:
        _call(lambda _: httpx.Response(200, json=_body(finish="content_filter")))

    assert not isinstance(caught.value, Truncated)


def test_default_timeout_scales_and_caps() -> None:
    assert (default_timeout_for(0), default_timeout_for(20_000), default_timeout_for(10**9)) == (
        60.0,
        70.0,
        900.0,
    )


_FATAL = {
    "invalid_request",
    "missing_key",
    "malformed_key",
    "key_rejected",
    "store_unavailable",
    "credits_required",
    "forbidden",
    "management_key",
}
_TRANSIENT = {"rate_limited", "timeout", "network_error", "provider_error"}


def _expected_class(code: str) -> type[Exception]:
    if code in _FATAL:
        return FatalError
    if code in _TRANSIENT:
        return TransientError
    if code == "incomplete_response":
        return Truncated
    return SessionError


def _raising_client(error: camlock.CamlockError) -> Any:
    def complete(*args: Any, **kwargs: Any) -> Any:
        raise error

    return SimpleNamespace(complete=complete)


@pytest.mark.parametrize("code", list(camlock.ErrorCode), ids=lambda code: code.value)
def test_every_error_code_maps_to_its_class(code: camlock.ErrorCode) -> None:
    port = camlock_port(_raising_client(camlock.CamlockError(code)), _SETTINGS, effort="low")

    with pytest.raises(Exception) as caught:
        port(_PROMPTS, max_output_tokens=10)

    assert type(caught.value) is _expected_class(code.value)


def test_transient_without_retry_after_has_none() -> None:
    error = camlock.CamlockError(camlock.ErrorCode.TIMEOUT)
    port = camlock_port(_raising_client(error), _SETTINGS, effort="low")

    with pytest.raises(TransientError) as caught:
        port(_PROMPTS, max_output_tokens=10)

    assert caught.value.retry_after is None


def test_missing_usage_maps_to_none_fields() -> None:
    completion = SimpleNamespace(text="t", model="m", usage=None, parsed=None)
    client = SimpleNamespace(complete=lambda *args, **kwargs: completion)
    reply = camlock_port(client, _SETTINGS, effort="low")(_PROMPTS, max_output_tokens=10)

    assert (reply.input_tokens, reply.output_tokens, reply.reasoning_tokens, reply.cost_usd) == (
        None,
        None,
        None,
        None,
    )


def test_efforts_match_camlock():
    from ringleader.compaction.engine import EFFORTS

    assert tuple(e.value for e in camlock.ReasoningEffort) == EFFORTS
