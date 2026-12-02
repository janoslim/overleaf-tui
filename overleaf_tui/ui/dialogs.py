"""Modal dialogs used by the editor screen: text prompt, confirmation, filtered picker, message box.

Each dialog is a Textual ModalScreen that dismisses with its result (None or False when cancelled),
so callers can ``await app.push_screen_wait(dialog)`` from a worker.
"""

from __future__ import annotations

from typing import TypeVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, OptionList, Static
from textual.widgets.option_list import Option

DialogResult = TypeVar("DialogResult")


class DialogScreen(ModalScreen[DialogResult]):
    """Centred box shared by the dialogs below (CSS type selectors also match subclasses)."""

    DEFAULT_CSS = """
    DialogScreen {
        align: center middle;
    }
    DialogScreen .dialog {
        width: 72;
        height: auto;
        max-height: 80%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    DialogScreen .dialog OptionList {
        height: auto;
        max-height: 20;
    }
    DialogScreen .hint {
        color: $text-muted;
    }
    """


class TextPromptScreen(DialogScreen[str | None]):
    """Ask for one line of text (a file name, a local path); Enter accepts, Escape cancels."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, initial_value: str = "") -> None:
        super().__init__()
        self.prompt_title = title
        self.initial_value = initial_value

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self.prompt_title))
            yield Input(value=self.initial_value, id="prompt-input")
            yield Static("Enter: OK   Escape: cancel", classes="hint")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Return the typed text; an empty answer counts as cancel."""
        value = event.value.strip()
        self.dismiss(value or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(DialogScreen[bool]):
    """Ask a yes/no question; y or Enter answers yes, n or Escape answers no."""

    BINDINGS = [
        Binding("y,enter", "answer(True)", "Yes"),
        Binding("n,escape", "answer(False)", "No"),
    ]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self.question))
            yield Static("y: yes   n: no", classes="hint")

    def action_answer(self, answer: bool) -> None:
        self.dismiss(answer)


class PickerScreen(DialogScreen[str | None]):
    """Pick one item from a list filtered by typed words (quick open, folder picker).

    Items are (label, value) pairs; the dismissed result is the chosen value.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        # The filter input keeps focus, so the arrow keys are forwarded to the list.
        Binding("down", "move_highlight(1)", "Next", show=False),
        Binding("up", "move_highlight(-1)", "Previous", show=False),
    ]

    def __init__(self, title: str, items: list[tuple[str, str]]) -> None:
        super().__init__()
        self.picker_title = title
        self.items = items
        self.shown_items: list[tuple[str, str]] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self.picker_title))
            yield Input(placeholder="type to filter", id="picker-filter")
            yield OptionList(id="picker-options")
            yield Static("Enter: choose   Escape: cancel", classes="hint")

    def on_mount(self) -> None:
        self.show_matches("")

    def on_input_changed(self, event: Input.Changed) -> None:
        self.show_matches(event.value)

    def show_matches(self, query: str) -> None:
        """List the items whose label contains every typed word (case-insensitive)."""
        words = query.lower().split()
        self.shown_items = []
        for label, value in self.items:
            lowered_label = label.lower()
            if all(word in lowered_label for word in words):
                self.shown_items.append((label, value))
        option_list = self.query_one("#picker-options", OptionList)
        option_list.set_options(Option(Text(label)) for label, _ in self.shown_items)
        if self.shown_items:
            option_list.highlighted = 0

    def action_move_highlight(self, step: int) -> None:
        option_list = self.query_one("#picker-options", OptionList)
        if not self.shown_items:
            return
        current = option_list.highlighted or 0
        option_list.highlighted = (current + step) % len(self.shown_items)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Choose the highlighted item."""
        option_list = self.query_one("#picker-options", OptionList)
        if option_list.highlighted is None:
            return
        self.dismiss(self.shown_items[option_list.highlighted][1])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Choose an item clicked with the mouse."""
        self.dismiss(self.shown_items[event.option_index][1])

    def action_cancel(self) -> None:
        self.dismiss(None)


class MessageScreen(DialogScreen[None]):
    """Show a message that needs acknowledging (out-of-sync, disconnection); Enter or Escape closes."""

    BINDINGS = [Binding("enter,escape", "close", "OK")]

    def __init__(self, title: str, message: str) -> None:
        super().__init__()
        self.message_title = title
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self.message_title, style="bold"))
            yield Static(Text(self.message))
            yield Static("Enter: OK", classes="hint")

    def action_close(self) -> None:
        self.dismiss(None)
