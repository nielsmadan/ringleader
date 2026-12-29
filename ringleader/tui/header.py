from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from typing import Any, cast

from textual.css.query import NoMatches
from textual.dom import DOMNode
from textual.widgets import Header


class SafeHeader(Header):
    # Work around Textual Header._on_mount set_title raising NoMatches during rapid teardown.
    def watch(
        self,
        obj: DOMNode,
        attribute_name: str,
        callback: Callable[..., Any],
        init: bool = True,
    ) -> None:
        async def safe_callback() -> None:
            with contextlib.suppress(NoMatches):
                await cast(Awaitable[Any], callback())

        super().watch(obj, attribute_name, safe_callback, init=init)
