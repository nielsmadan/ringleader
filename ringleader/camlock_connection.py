from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from .config import Config

if TYPE_CHECKING:
    import camlock
    import httpx

APP_ID = "ringleader"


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
    task: str = "compact",
) -> camlock.Client:
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    tasks = [camlock.Task(task, _task_model(model))] if model else []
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


def inference_model_id(name: str, task: str) -> str:
    import camlock  # noqa: PLC0415

    if not isinstance(name, str) or (
        name not in camlock.ModelLevel and not re.fullmatch(r"[^/\s]+/[^/\s]+", name)
    ):
        raise ValueError("use a Camlock level or an OpenRouter model ID")
    return camlock.Task(task, _task_model(name)).resolve_model(camlock.Provider.OPENROUTER)
