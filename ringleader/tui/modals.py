from __future__ import annotations

import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Grid
from textual.screen import ModalScreen
from textual.widgets import Input, Label, ListItem, ListView, OptionList

from .. import fuzzytime
from ..agents import source_of
from ..launchers import Launcher
from ..resume import (
    SessionAction,
    agent_name,
    forks_sessions,
    launch_executable,
    launchable_agents,
)
from .keys import nav_bindings
from .types import Clock

_BOX_CSS = """
    grid-size: 1;
    grid-gutter: 1;
    padding: 1 2;
    width: 60;
    max-width: 100%;
    height: auto;
    max-height: 100%;
    overflow-y: auto;
    border: thick $accent;
    background: $surface;
"""


@dataclass(frozen=True)
class AgentChoice:
    target: str
    action: SessionAction = "resume"
    launcher: Launcher | None = None


def agent_row_text(choice: AgentChoice, *, original: bool) -> Text:
    suffix = "resume existing" if original else "hand off"
    if choice.action == "fork":
        suffix = "fork into new session"
    elif choice.action == "worktree":
        suffix = "fork into new worktree"
    if choice.launcher is None:
        return Text(f"{agent_name(choice.target):<9} ({suffix})")
    command = shlex.join((launch_executable(choice.launcher.agent), *choice.launcher.args))
    return Text.assemble(f"{choice.launcher.name:<9} ({suffix}) ", (command, "dim"))


class AgentModal(ModalScreen[AgentChoice | None]):
    """Choose a same-agent resume or fork, or a handoff to another agent."""

    BINDINGS: ClassVar[list[BindingType]] = [
        *nav_bindings(),
        Binding("escape", "cancel", "cancel", show=False),
    ]

    DEFAULT_CSS = f"""
    AgentModal {{
        align: center middle;
    }}
    #agent-box {{{_BOX_CSS}
        grid-rows: auto 1fr;
    }}
    #agents {{
        height: auto;
        max-height: 100%;
    }}
    #agents Label {{
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }}
    """

    def __init__(self, thread: dict[str, Any], launchers: Sequence[Launcher] = ()) -> None:
        super().__init__()
        self._source = source_of(thread)
        agents = launchable_agents()
        forks: list[AgentChoice] = (
            [AgentChoice(self._source, "fork"), AgentChoice(self._source, "worktree")]
            if forks_sessions(self._source)
            else []
        )
        own = [AgentChoice(self._source), *forks] if self._source in agents else []
        self._choices = [
            *own,
            *(AgentChoice(a) for a in agents if a != self._source),
            *(AgentChoice(item.agent, launcher=item) for item in launchers),
        ]

    def compose(self) -> ComposeResult:
        yield Grid(
            Label("resume with which agent?"),
            ListView(
                *(
                    ListItem(Label(agent_row_text(choice, original=choice.target == self._source)))
                    for choice in self._choices
                ),
                id="agents",
            ),
            id="agent-box",
        )

    def on_mount(self) -> None:
        agents = self.query_one("#agents", ListView)
        agents.index = 0
        agents.focus()

    def action_cursor_down(self) -> None:
        self.query_one("#agents", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#agents", ListView).action_cursor_up()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        index = event.list_view.index
        if index is None or not (0 <= index < len(self._choices)):
            return
        self.dismiss(self._choices[index])

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y", "confirm", "yes", show=False),
        Binding("n", "cancel", "no", show=False),
        Binding("escape", "cancel", "cancel", show=False),
    ]

    DEFAULT_CSS = f"""
    ConfirmModal {{
        align: center middle;
    }}
    #confirm-box {{{_BOX_CSS}}}
    """

    def __init__(self, message: Text) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        yield Grid(Label(self._message, id="confirm-message"), id="confirm-box")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


@dataclass(frozen=True)
class ChoiceOption[T]:
    label: str
    value: T
    detail: str | None = None


def _choice_text(option: ChoiceOption[Any]) -> Text:
    if option.detail is None:
        return Text(option.label)
    return Text(f"{option.label} — {option.detail}")


class ChoiceModal[T](ModalScreen[T | None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        *nav_bindings(),
        *(Binding(str(digit), f"pick({digit - 1})", show=False) for digit in range(1, 10)),
        Binding("escape", "cancel", "cancel", show=False),
    ]

    DEFAULT_CSS = f"""
    ChoiceModal {{
        align: center middle;
    }}
    #choice-box {{{_BOX_CSS}
        width: 80;
    }}
    #choice-options {{
        height: auto;
        max-height: 12;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }}
    #choice-hint {{
        color: $text-muted;
    }}
    """

    def __init__(
        self, title: Text | str, options: Sequence[ChoiceOption[T]], *, initial: int = 0
    ) -> None:
        super().__init__()
        self._title = Text(title) if isinstance(title, str) else title
        self._options = tuple(options)
        self._initial = initial

    def compose(self) -> ComposeResult:
        yield Grid(
            Label(self._title, id="choice-title"),
            OptionList(*(_choice_text(option) for option in self._options), id="choice-options"),
            Label(Text("enter choose · 1-9 pick · escape cancel"), id="choice-hint"),
            id="choice-box",
        )

    def on_mount(self) -> None:
        options = self.query_one("#choice-options", OptionList)
        if self._options:
            options.highlighted = self._initial
        options.focus()

    def action_cursor_down(self) -> None:
        self.query_one("#choice-options", OptionList).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#choice-options", OptionList).action_cursor_up()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.action_pick(event.option_index)

    def action_pick(self, index: int) -> None:
        if 0 <= index < len(self._options):
            self.dismiss(self._options[index].value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class AgentPickModal(ChoiceModal[str]):
    def __init__(self, title: str, agents: Sequence[str]) -> None:
        super().__init__(title, [ChoiceOption(agent_name(agent), agent) for agent in agents])


class ForkNameModal(ModalScreen[str | None]):
    """Name a fork before it launches. Dismisses with the name, an empty string for an
    unnamed fork, or None to cancel the fork."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "cancel", show=False),
    ]

    DEFAULT_CSS = f"""
    ForkNameModal {{
        align: center middle;
    }}
    #fork-name-box {{{_BOX_CSS}}}
    #fork-name-hint {{
        color: $text-muted;
    }}
    """

    def __init__(self, suggested: str) -> None:
        super().__init__()
        self._suggested = suggested

    def compose(self) -> ComposeResult:
        yield Grid(
            Label(Text("name the fork"), id="fork-name-title"),
            Input(value=self._suggested, id="fork-name-input"),
            Label(Text("enter fork · clear for no name · escape cancel"), id="fork-name-hint"),
            id="fork-name-box",
        )

    def on_mount(self) -> None:
        self.query_one("#fork-name-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(" ".join(event.value.split()))

    def action_cancel(self) -> None:
        self.dismiss(None)


class SnoozeModal(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "cancel", show=False),
    ]

    DEFAULT_CSS = f"""
    SnoozeModal {{
        align: center middle;
    }}
    #snooze-box {{{_BOX_CSS}}}
    #snooze-hint {{
        color: $text-muted;
    }}
    #snooze-error {{
        color: $error;
        display: none;
    }}
    """

    def __init__(self, now: Clock) -> None:
        super().__init__()
        self._now = now

    def compose(self) -> ComposeResult:
        yield Grid(
            Label(Text("snooze until?"), id="snooze-title"),
            Input(placeholder="3d", id="snooze-input"),
            Label(Text("3d, 2w, tomorrow, next monday…"), id="snooze-hint"),
            Label(Text(""), id="snooze-error"),
            id="snooze-box",
        )

    def on_mount(self) -> None:
        self.query_one("#snooze-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        try:
            until = fuzzytime.parse_duration(event.value, self._now())
        except (ValueError, OverflowError):
            error = self.query_one("#snooze-error", Label)
            error.update(Text(f"can't read {event.value.strip()!r} — try 3d, 2w or tomorrow"))
            error.display = True
            return
        self.dismiss(until)

    def action_cancel(self) -> None:
        self.dismiss(None)


class CheckoutModal(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "cancel")]
    DEFAULT_CSS = f"""
    CheckoutModal {{ align: center middle; }}
    #checkout-box {{{_BOX_CSS} max-width: 100%; }}
    """

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name

    def compose(self) -> ComposeResult:
        yield Grid(
            Label(Text(f"Assign {self._name} to an existing Git checkout")),
            Input(placeholder="Absolute checkout path", id="checkout"),
            Label(Text("Enter assigns this harvest · Esc cancels")),
            id="checkout-box",
        )

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.value.strip():
            self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)
