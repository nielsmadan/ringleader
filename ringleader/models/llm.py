from __future__ import annotations

import importlib
import json
from dataclasses import dataclass
from types import ModuleType
from typing import Any, ClassVar, cast

from .. import errorlog
from ..progress import CancelCheck
from .base import ModelError
from .watched import watched_completion


@dataclass
class LlmModel:
    tool_free_completion: ClassVar[bool] = True
    name: str = "llm"
    provider: str = "anthropic"
    model: str | None = None
    cancelled: CancelCheck | None = None

    def _llm(self) -> ModuleType:
        try:
            return importlib.import_module("llm")
        except ImportError as e:
            raise ModelError("the llm engine needs `pip install llm`") from e

    def available(self) -> bool:
        try:
            llm = self._llm()
        except ModelError:
            return False
        try:
            llm.get_model(self.model or self.provider)  # resolves the model id
            return True
        except Exception as error:  # noqa: BLE001 -- any engine failure means unavailable
            errorlog.record("llm: availability check", error)
            return False

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        if self.cancelled is None:
            return self._complete(prompt, schema)
        return watched_completion(lambda: self._complete(prompt, schema), self.cancelled)

    def _complete(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        llm = self._llm()
        try:
            model = llm.get_model(self.model or self.provider)
            resp = model.prompt(prompt, schema=schema)
            return cast(dict[str, Any], json.loads(resp.text()))
        except Exception as e:
            raise ModelError(f"the llm engine failed: {e}") from e
