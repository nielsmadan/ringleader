from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Any

import pytest
from ringleader.tui.snapshot import footers_drawn, screen_text
from textual.app import App
from textual.events import Key
from textual.keys import key_to_character
from textual.message import Message
from textual.message_pump import MessagePump
from textual.pilot import Pilot
from textual.widgets import Input

SETTLED_ROUNDS = 2


async def _yield_to_app(*_: float) -> None:
    await asyncio.sleep(0)


def _handled_everything(app: App[Any], handling: Counter[MessagePump]) -> bool:
    screen = app.screen
    nodes = (app, *screen.walk_children(with_self=True))
    busy = any(node.message_queue_size or handling[node] for node in nodes)
    return screen.is_mounted and not screen._callbacks and not busy


async def _settle(
    pilot: Pilot[Any], handling: Counter[MessagePump], *, timeout: float = 15.0
) -> None:
    deadline = monotonic() + timeout
    quiet = 0
    while quiet < SETTLED_ROUNDS:
        if monotonic() >= deadline:
            raise AssertionError(f"the app still had messages to handle after {timeout}s")
        if not await pilot._wait_for_screen() or not pilot.app.screen_stack:
            return
        await pilot.app.animator.wait_until_complete()
        quiet = quiet + 1 if _handled_everything(pilot.app, handling) else 0


# Textual follows each key with two 20 ms waits for an idle CPU. This waits until the app has
# handled the key, not for threads, workers or painting: for those use `until` or `drawn_text`.
def press_keys_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    handling: Counter[MessagePump] = Counter()
    dispatch = MessagePump._dispatch_message

    async def tracked(node: MessagePump, message: Message) -> None:
        handling[node] += 1
        try:
            await dispatch(node, message)
        finally:
            handling[node] -= 1

    async def press(pilot: Pilot[Any], *keys: str) -> None:
        for key in keys:
            await pilot.app._press_keys([key])
            await _settle(pilot, handling)

    monkeypatch.setattr(MessagePump, "_dispatch_message", tracked)
    monkeypatch.setattr("textual.app.wait_for_idle", _yield_to_app)
    monkeypatch.setattr(Pilot, "press", press)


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
