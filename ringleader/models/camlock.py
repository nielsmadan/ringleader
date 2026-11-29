from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from ..compaction.redact import redact
from ..progress import CancelCheck
from .base import ModelError, ModelTask
from .schema import strict_object_schema
from .watched import watched_completion

if TYPE_CHECKING:
    import camlock


@dataclass
class CamlockModel:
    task: ModelTask
    model: str | None
    client: camlock.Client
    settings: camlock.Settings
    timeout: float
    cancelled: CancelCheck | None = None
    name: str = "camlock"
    tool_free_completion: ClassVar[bool] = True

    def available(self) -> bool:
        import camlock  # noqa: PLC0415

        try:
            return self.client.status(self.settings).key_available
        except camlock.CamlockError:
            return False

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        if self.cancelled is None:
            return self._complete(prompt, schema)
        return watched_completion(lambda: self._complete(prompt, schema), self.cancelled)

    def _complete(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        import camlock  # noqa: PLC0415

        messages = [camlock.Message("user", redact(prompt)[0])]
        try:
            reply = self.client.complete(
                self.settings,
                self.task,
                messages,
                schema=strict_object_schema(schema),
                timeout=self.timeout,
            )
        except camlock.CamlockError as error:
            raise ModelError(f"Camlock {self.task} failed ({error.code})") from error
        if not isinstance(reply.parsed, dict):
            raise ModelError("Camlock returned an invalid JSON object")
        return reply.parsed
