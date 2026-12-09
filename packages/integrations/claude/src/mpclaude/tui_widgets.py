"""Interactive list and modal widgets of the claude-select workbench."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any, Final

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Input, ListItem, ListView, Static

from .select import short_path, validate_dirname
from .tui_rows import SelectableRow
from .tui_strings import ui
from .tui_styles import CONFIRM_MODAL_CSS, MKDIR_MODAL_CSS

DOUBLE_CLICK_WINDOW_S: Final = 0.5


class ActionListView(ListView):
    """ListView with j/k motion, wheel-steps-selection, and highlight-first activation.

    - Keyboard Enter activates the highlighted row immediately.
    - A first mouse/touch click focuses and highlights the row without activating it
      (so x/n can act on it); clicking the already-highlighted row of a focused list,
      or a second click on the same row within DOUBLE_CLICK_WINDOW_S, activates it.
    - Every wheel tick moves the highlight one selectable row and scrolls it into view.
    """

    # The click handler reads the pre-click focus state before focusing itself, so a
    # click on index 0 of an unfocused list only selects instead of activating.
    FOCUS_ON_CLICK = False

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
    ]

    class Activated(Message):
        """Posted when a selectable row is activated by Enter, second tap, or double click."""

        def __init__(self, list_view: ActionListView, item: SelectableRow) -> None:
            super().__init__()
            self.list_view = list_view
            self.item = item

        @property
        def control(self) -> ActionListView:
            """The list that posted the activation."""
            return self.list_view

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_click_index: int | None = None
        self._last_click_time: float = 0.0
        # clear() + extend() must not interleave between concurrent renders
        # (filter keystrokes, refresh completions, mkdir/rmdir re-renders).
        self._rows_lock = asyncio.Lock()

    def action_select_cursor(self) -> None:
        """Activate the highlighted row when it is selectable."""
        child = self.highlighted_child
        if isinstance(child, SelectableRow) and child.selectable:
            self.post_message(self.Activated(self, child))

    def reset_click_state(self) -> None:
        """Forget the pending first click so the next click cannot count as a double click."""
        self._last_click_index = None

    def move_selection(self, delta: int) -> bool:
        """Move the highlight by delta selectable rows (clamped, no wrap) and keep it visible."""
        selectable = [
            i
            for i, node in enumerate(self._nodes)
            if isinstance(node, SelectableRow) and node.selectable and not node.disabled
        ]
        if not selectable:
            return False
        if self.index is None or self.index not in selectable:
            target = selectable[0] if delta >= 0 else selectable[-1]
        else:
            pos = selectable.index(self.index)
            target = selectable[max(0, min(len(selectable) - 1, pos + delta))]
        if self.index != target:
            self.index = target
            return True
        node = self._nodes[target]
        if node.region:
            self.scroll_to_widget(node, animate=False)
        return False

    def _handle_wheel_scroll(self, event: events.MouseScrollDown | events.MouseScrollUp, delta: int) -> None:
        # Each wheel tick steps the highlight with the viewport, including lists that do
        # not overflow, instead of scrolling while the highlight stays off-screen.
        if event.ctrl or event.shift:
            return
        event.prevent_default()
        event.stop()
        self.reset_click_state()
        if not self.has_focus:
            self.focus()
        self.move_selection(delta)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._handle_wheel_scroll(event, 1)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._handle_wheel_scroll(event, -1)

    def _on_list_item__child_clicked(self, event: ListItem._ChildClicked) -> None:
        event.stop()
        if event.item not in self._nodes:
            return
        idx = self._nodes.index(event.item)
        now = time.monotonic()
        was_focused = self.has_focus
        was_highlighted = self.index == idx
        is_double_click = self._last_click_index == idx and (now - self._last_click_time) <= DOUBLE_CLICK_WINDOW_S

        self.focus()
        self.index = idx
        self._last_click_index = idx
        self._last_click_time = now

        if (was_focused and was_highlighted) or is_double_click:
            if isinstance(event.item, SelectableRow) and event.item.selectable:
                self._last_click_index = None
                self.post_message(self.Activated(self, event.item))

    def highlighted_row(self) -> SelectableRow | None:
        """Return the highlighted row, if any."""
        child = self.highlighted_child
        return child if isinstance(child, SelectableRow) else None

    def selected_key(self) -> str | None:
        """Return the stable key of the highlighted row when it is selectable."""
        row = self.highlighted_row()
        return row.row_key if row and row.selectable else None

    async def set_rows(self, rows: Sequence[SelectableRow], preserve_key: str | None = None) -> None:
        """Replace all rows, re-highlighting preserve_key (default: current key) or the first selectable row."""
        async with self._rows_lock:
            target_key = preserve_key if preserve_key is not None else self.selected_key()
            self._last_click_index = None
            await self.clear()
            if not rows:
                return
            await self.extend(rows)
            new_idx: int | None = None
            if target_key is not None:
                new_idx = next(
                    (i for i, row in enumerate(rows) if row.selectable and row.row_key == target_key), None
                )
            if new_idx is None:
                new_idx = next((i for i, row in enumerate(rows) if row.selectable), None)
            # With only a placeholder row, leave the list unhighlighted so it does not look selected.
            self.index = new_idx


class ConfirmModal(ModalScreen[bool]):
    """In-app confirmation modal whose default focus is always Cancel."""

    BINDINGS = [
        Binding("escape", "cancel", "", show=False),
        Binding("n", "cancel", "", show=False),
        Binding("y", "confirm", "", show=False),
    ]

    DEFAULT_CSS = CONFIRM_MODAL_CSS

    def __init__(self, title: str, target: str, detail: str, confirm_label: str | None = None) -> None:
        super().__init__()
        self._title = title
        self._target = target
        self._detail = detail
        self._confirm_label = confirm_label if confirm_label is not None else ui("button.confirm")

    @property
    def title_text(self) -> str:
        """The modal headline."""
        return self._title

    def compose(self) -> ComposeResult:
        """Build the title, target, detail, and Cancel/Confirm buttons."""
        with Vertical(id="confirm-dialog"):
            yield Static(Text(self._title), id="confirm-title")
            yield Static(Text(self._target), id="confirm-target")
            yield Static(Text(self._detail), id="confirm-detail")
            with Horizontal(id="confirm-actions"):
                yield Button(ui("button.cancel"), id="btn-cancel", variant="default")
                yield Button(self._confirm_label, id="btn-confirm", variant="error")

    def on_mount(self) -> None:
        """Focus Cancel so Enter never confirms by accident."""
        self.query_one("#btn-cancel", Button).focus()

    def action_cancel(self) -> None:
        """Dismiss with False (Escape or n)."""
        self.dismiss(False)

    def action_confirm(self) -> None:
        """Dismiss with True (y)."""
        self.dismiss(True)

    @on(Button.Pressed, "#btn-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#btn-confirm")
    def _on_confirm(self) -> None:
        self.dismiss(True)


class MkdirModal(ModalScreen[str | None]):
    """In-app directory creation modal with strict single-segment name validation."""

    BINDINGS = [
        Binding("escape", "cancel", "", show=False),
    ]

    DEFAULT_CSS = MKDIR_MODAL_CSS

    def __init__(self, parent_dir: str) -> None:
        super().__init__()
        self._parent_dir = parent_dir

    def compose(self) -> ComposeResult:
        """Build the location line, name input, inline error, and Cancel/Create buttons."""
        with Vertical(id="mkdir-dialog"):
            yield Static(Text(ui("mkdir.title")), id="mkdir-title")
            yield Static(Text(ui("mkdir.location", path=short_path(self._parent_dir))), id="mkdir-parent")
            yield Input(placeholder=ui("mkdir.placeholder"), id="mkdir-input")
            yield Static("", id="mkdir-error", classes="empty")
            with Horizontal(id="mkdir-actions"):
                yield Button(ui("button.cancel"), id="btn-mkdir-cancel", variant="default")
                yield Button(ui("button.create"), id="btn-mkdir-ok", variant="primary")

    def on_mount(self) -> None:
        """Focus the name input."""
        self.query_one("#mkdir-input", Input).focus()

    def _try_submit(self) -> None:
        inp = self.query_one("#mkdir-input", Input)
        name = inp.value
        err = validate_dirname(name)
        err_widget = self.query_one("#mkdir-error", Static)
        if err:
            err_widget.update(Text(err))
            err_widget.remove_class("empty")
            inp.focus()
            return
        self.dismiss(name)

    def action_cancel(self) -> None:
        """Dismiss with None (Escape)."""
        self.dismiss(None)

    @on(Input.Changed, "#mkdir-input")
    def _on_changed(self) -> None:
        err_widget = self.query_one("#mkdir-error", Static)
        if not err_widget.has_class("empty"):
            err_widget.update("")
            err_widget.add_class("empty")

    @on(Input.Submitted, "#mkdir-input")
    def _on_submitted(self) -> None:
        self._try_submit()

    @on(Button.Pressed, "#btn-mkdir-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-mkdir-ok")
    def _on_ok(self) -> None:
        self._try_submit()
