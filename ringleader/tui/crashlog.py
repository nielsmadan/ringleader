from __future__ import annotations

from typing import ClassVar

from textual.app import App
from textual.worker import WorkerFailed

from .. import errorlog


class CrashLoggingApp[R](App[R]):
    CRASH_CONTEXT: ClassVar[str]

    def _handle_exception(self, error: Exception) -> None:
        cause = error.error if isinstance(error, WorkerFailed) else error
        errorlog.record(f"{self.CRASH_CONTEXT}: crashed", cause)
        super()._handle_exception(error)
