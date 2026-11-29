from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..progress import CancelCheck
from .base import ModelError

POLL_SECONDS = 0.1


@dataclass
class _Slot:
    value: dict[str, Any] | None = None
    error: Exception | None = None


def watched_completion(
    call: Callable[[], dict[str, Any]], cancelled: CancelCheck
) -> dict[str, Any]:
    if cancelled():
        raise ModelError("the model call was cancelled")
    slot = _Slot()
    done = threading.Event()

    def run() -> None:
        try:
            slot.value = call()
        except Exception as error:  # noqa: BLE001 -- re-raised on the calling thread below
            slot.error = error
        finally:
            done.set()

    threading.Thread(target=run, name="rl-llm-call", daemon=True).start()
    while not done.wait(POLL_SECONDS):
        if cancelled():
            raise ModelError("the model call was cancelled")
    if slot.error is not None:
        raise slot.error
    if slot.value is None:
        raise ModelError("the model returned nothing")
    return slot.value
