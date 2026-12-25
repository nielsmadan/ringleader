from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Any

from ringleader.tui.snapshot import footers_drawn, screen_text
from textual.app import App
from textual.events import Key
from textual.keys import key_to_character
from textual.pilot import Pilot
from textual.widgets import Input


async def until(pilot: Pilot[Any], predicate: Callable[[], bool], *, timeout: float = 15.0) -> None:
    deadline = monotonic() + timeout
    while not predicate():
        if monotonic() >= deadline:
            raise AssertionError(f"condition not met within {timeout}s")
        await pilot.pause(0.02)


async def send_key_burst(
    app: App[Any],
    field: Input,
    *keys: str,
    before_release: Callable[[], Awaitable[None]] | None = None,
) -> None:
    paused = asyncio.Event()
    release = asyncio.Event()
    dispatched = asyncio.Event()

    async def hold_input() -> None:
        paused.set()
        await release.wait()

    field.call_later(hold_input)
    try:
        await asyncio.wait_for(paused.wait(), timeout=2)
        for key in keys:
            app.post_message(Key(key, key_to_character(key)))
        app.call_later(dispatched.set)
        await asyncio.wait_for(dispatched.wait(), timeout=2)
        if before_release is not None:
            await before_release()
    finally:
        release.set()


# A Footer composes empty and fills in its keys on a later refresh.
async def drawn_text(pilot: Pilot[Any], app: App[Any]) -> str:
    await until(pilot, lambda: footers_drawn(app))
    await pilot.pause()
    return screen_text(app)
