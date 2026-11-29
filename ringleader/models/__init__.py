from __future__ import annotations

import dataclasses
import shlex
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..camlock_connection import camlock_client, connection_settings, inference_model_id
from ..progress import CancelCheck
from .base import CallStats, Model, ModelError, ModelTask
from .camlock import CamlockModel
from .claude_cli import ClaudeCliModel
from .codex_cli import CodexCliModel
from .llm import LlmModel

if TYPE_CHECKING:
    from ..config import Config

ModelFactory = Callable[..., Model]

# agent-CLI auto-pick order
MODELS: list[ModelFactory] = [ClaudeCliModel, CodexCliModel]

ENRICH_DEFAULT_MODELS: dict[str, str | None] = {"claude": "haiku", "codex": None, "llm": None}
ANALYZE_DEFAULT_MODELS: dict[str, str | None] = {"claude": "haiku", "codex": None, "llm": None}
CALL_TIMEOUT_SECONDS: dict[ModelTask, float] = {"enrich": 120.0, "harvest": 300.0, "analyze": 180.0}

__all__ = [
    "ANALYZE_DEFAULT_MODELS",
    "CALL_TIMEOUT_SECONDS",
    "ENRICH_DEFAULT_MODELS",
    "MODELS",
    "CallStats",
    "CamlockModel",
    "ClaudeCliModel",
    "CodexCliModel",
    "LlmModel",
    "Model",
    "ModelError",
    "ModelTask",
    "active_model",
    "describe",
    "model_name_for",
    "with_cancel",
]


def model_name_for(cfg: Config, engine: str, task: ModelTask) -> str | None:
    if engine == "camlock":
        override = {"enrich": cfg.enrich_model, "analyze": cfg.analyze_model, "harvest": None}[task]
        return override or cfg.model or ("standard" if task == "harvest" else "small")
    if task == "harvest":
        return cfg.model or None
    if task == "analyze":
        return cfg.analyze_model or ANALYZE_DEFAULT_MODELS.get(engine) or cfg.model or None
    return cfg.enrich_model or ENRICH_DEFAULT_MODELS.get(engine) or cfg.model or None


def active_model(cfg: Config, task: ModelTask = "harvest") -> Model | None:
    engine = getattr(cfg, "ai", None)
    if engine == "camlock":
        name = model_name_for(cfg, engine, task) or "standard"
        try:
            settings = connection_settings(cfg)
            model_id = inference_model_id(name, task)
        except ValueError:
            return None
        if settings is None:
            return None
        camlock_model = CamlockModel(
            task,
            model_id,
            camlock_client(task=task, model=model_id),
            settings,
            CALL_TIMEOUT_SECONDS[task],
        )
        return camlock_model if camlock_model.available() else None
    if engine == "llm":
        llm_model = LlmModel(
            provider=getattr(cfg, "llm_provider", "anthropic"),
            model=model_name_for(cfg, engine, task),
        )
        return llm_model if llm_model.available() else None
    timeout = CALL_TIMEOUT_SECONDS[task]
    prefix = tuple(getattr(cfg, "ai_command_prefix", ()))
    if engine in ("claude", "codex"):
        factories: dict[str, ModelFactory] = {
            "claude": ClaudeCliModel,
            "codex": CodexCliModel,
        }
        cli_model = factories[engine](
            model=model_name_for(cfg, engine, task), timeout=timeout, command_prefix=prefix
        )
        return cli_model if cli_model.available() else None
    # unset -> auto-pick first available agent CLI
    for cls in MODELS:
        candidate = cls(
            model=model_name_for(cfg, cls().name, task), timeout=timeout, command_prefix=prefix
        )
        if candidate.available():
            return candidate
    return None


def describe(model: Model) -> str:
    label = f"{model.name} ({getattr(model, 'model', None) or 'default model'})"
    prefix = getattr(model, "command_prefix", ())
    return f"{label} via {shlex.join(prefix)}" if prefix else label


def with_cancel(model: Model, cancelled: CancelCheck) -> Model:
    if isinstance(model, ClaudeCliModel | CodexCliModel | LlmModel | CamlockModel):
        return dataclasses.replace(model, cancelled=cancelled)
    return model
