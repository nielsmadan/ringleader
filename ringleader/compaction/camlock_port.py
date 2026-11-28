from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from ..config import Config
from .engine import (
    CompletionPort,
    Effort,
    FatalError,
    Prompt,
    Reply,
    SessionError,
    TransientError,
    Truncated,
)

if TYPE_CHECKING:
    import camlock
    import httpx

APP_ID = "ringleader"
TASK_NAME = "compact"
_BASE_TIMEOUT: Final = 60.0
_CHARS_PER_SECOND: Final = 2_000
_MAX_TIMEOUT: Final = 900.0
_FATAL_CODES: Final = frozenset(
    {
        "missing_key",
        "malformed_key",
        "key_rejected",
        "store_unavailable",
        "credits_required",
        "forbidden",
        "management_key",
    }
)
_TRANSIENT_CODES: Final = frozenset({"rate_limited", "timeout", "network_error", "provider_error"})


def default_timeout_for(prompt_chars: int) -> float:
    return min(_MAX_TIMEOUT, _BASE_TIMEOUT + prompt_chars / _CHARS_PER_SECOND)


def camlock_port(
    client: camlock.Client,
    settings: camlock.Settings,
    *,
    effort: Effort,
    timeout_for: Callable[[int], float] = default_timeout_for,
) -> CompletionPort:
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    def port(
        prompts: Sequence[Prompt],
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
    ) -> Reply:
        messages = [camlock.Message(prompt.role, prompt.content) for prompt in prompts]
        chars = sum(len(prompt.content) for prompt in prompts)
        try:
            completion = client.complete(
                settings,
                TASK_NAME,
                messages,
                schema=schema,
                timeout=timeout_for(chars),
                reasoning_effort=effort,
                max_output_tokens=max_output_tokens,
            )
        except camlock.CamlockError as error:
            raise _map_error(error, effort) from error
        usage = completion.usage
        return Reply(
            text=completion.text,
            model=completion.model,
            input_tokens=usage.prompt_tokens if usage else None,
            output_tokens=usage.completion_tokens if usage else None,
            reasoning_tokens=usage.reasoning_tokens if usage else None,
            cost_usd=usage.cost if usage else None,
            parsed=completion.parsed,
        )

    return port


def _map_error(error: camlock.CamlockError, effort: Effort) -> Exception:
    code = str(error.code)
    if code == "invalid_request":
        return FatalError(
            f"the request was rejected as invalid; check compact.model, "
            f"compact.effort={effort} and the output cap with `rl config set` ({code})"
        )
    if code in _FATAL_CODES:
        return FatalError(code)
    if code in _TRANSIENT_CODES:
        return TransientError(code, retry_after=error.retry_after, code=code)
    if code == "incomplete_response":
        return Truncated(code, reply=None)
    return SessionError(code, code=code)


def connection_settings(cfg: Config) -> camlock.Settings | None:
    if cfg.ai_connection is None:
        return None
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    try:
        return camlock.Settings.from_mapping(cfg.ai_connection)
    except camlock.CamlockError as error:
        raise ValueError(f"ai_connection is invalid ({error.code})") from error


def camlock_client(
    *,
    environ: Mapping[str, str] | None = None,
    key_store: camlock.KeyStore | None = None,
    http_client: httpx.Client | None = None,
    model: str | None = None,
) -> camlock.Client:
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    tasks = [camlock.Task(TASK_NAME, _task_model(model))] if model else []
    return camlock.Client(
        tasks,
        key_store=key_store if key_store is not None else camlock.KeyringStore(APP_ID),
        environ=environ,
        http_client=http_client,
    )


def _task_model(model: str) -> camlock.ModelLevel | Mapping[camlock.Provider, str]:
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    levels = {level.value: level for level in camlock.ModelLevel}
    return levels.get(model) or {camlock.Provider.OPENROUTER: model}
