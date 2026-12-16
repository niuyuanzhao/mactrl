"""Widget tree and base screen of the claude-select workbench.

The tree keeps every widget mounted in both layouts; the ``narrow``,
``tab-<name>``, and ``sessions-open`` screen classes in the stylesheet decide
what is visible, so focus and selection survive resizes.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, Footer, Input, Static

from .select import short_path
from .tui_strings import ui
from .tui_widgets import ActionListView


@runtime_checkable
class WheelRouter(Protocol):
    """An app that can route a wheel tick to its active list."""

    def forward_wheel_to_active_list(
        self, event: events.MouseScrollDown | events.MouseScrollUp, delta: int
    ) -> None:
        """Step the active list's selection by delta for an unhandled wheel tick."""


class WorkbenchScreen(Screen):
    """Base screen that routes wheel events to the active list even when the terminal
    reports a pointer outside the viewport (mobile web terminals send fixed SGR wheel
    coordinates such as column 40 on narrower screens)."""

    def _forward_event(self, event: events.Event) -> None:
        if (
            not event.is_forwarded
            and isinstance(event, (events.MouseScrollDown, events.MouseScrollUp))
            and not event.ctrl
            and not event.shift
            and (event.x < 0 or event.y < 0 or event.x >= self.size.width or event.y >= self.size.height)
        ):
            event._set_forwarded()
            self.post_message(event)
            return
        super()._forward_event(event)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if isinstance(self.app, WheelRouter):
            self.app.forward_wheel_to_active_list(event, 1)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if isinstance(self.app, WheelRouter):
            self.app.forward_wheel_to_active_list(event, -1)


def compose_workbench(browse_dir: str) -> ComposeResult:
    """Yield the header, narrow tab bar, two-column workspace, sessions subview, and footer."""
    with Vertical(id="frame"):
        with Horizontal(id="header"):
            with Horizontal(id="header-left"):
                yield Static(ui("header.brand"), id="brand")
                yield Static(ui("header.running_pill", count=0), id="running-pill", classes="idle")
                yield Static(ui("header.bell_pill", count=0), id="bell-pill", classes="hidden")
                yield Button(ui("header.shell_button"), id="btn-shell")
            yield Input(placeholder=ui("header.filter_placeholder"), id="filter-input")

        with Horizontal(id="tab-bar"):
            yield Button(ui("tab.running_initial"), id="tab-running", classes="active-tab")
            yield Button(ui("tab.recent"), id="tab-recent")
            yield Button(ui("tab.dirs"), id="tab-dirs")
            yield Button(ui("tab.tools"), id="tab-tools")

        with Horizontal(id="workspace"):
            with Vertical(id="left-col"):
                with Vertical(id="running-pane", classes="pane"):
                    with Horizontal(classes="pane-header"):
                        yield Static(ui("pane.running_title"), id="running-title", classes="pane-title")
                        yield Static(ui("pane.running_hint"), id="running-hint", classes="pane-meta")
                        yield Button(ui("button.compact_windows"), id="btn-compact", classes="hidden")
                    yield ActionListView(id="running-list")
                with Vertical(id="tools-pane", classes="pane"):
                    with Horizontal(classes="pane-header"):
                        yield Static(ui("pane.tools_title"), id="tools-title", classes="pane-title")
                        yield Static(ui("pane.tools_hint"), id="tools-hint", classes="pane-meta")
                    yield ActionListView(id="tools-list")

            with Vertical(id="right-col"):
                with Vertical(id="browse-view"):
                    with Vertical(id="recent-pane", classes="pane"):
                        with Horizontal(classes="pane-header"):
                            yield Static(ui("pane.recent_title"), id="recent-title", classes="pane-title")
                            yield Static(ui("pane.recent_hint"), id="recent-hint", classes="pane-meta")
                        yield ActionListView(id="recent-list")
                    with Vertical(id="dirs-pane", classes="pane"):
                        with Horizontal(classes="pane-header"):
                            yield Static(ui("pane.dirs_title"), id="dirs-title", classes="pane-title")
                            yield Static(Text(short_path(browse_dir)), id="dirs-path")
                        with Horizontal(id="dir-actions"):
                            yield Button(ui("button.dir_mkdir"), id="btn-mkdir")
                            yield Button(ui("button.dir_new"), id="btn-new")
                            yield Button(ui("button.dir_history"), id="btn-history")
                            yield Button(ui("button.dir_direct"), id="btn-direct")
                            yield Button(ui("button.dir_home"), id="btn-home")
                            yield Button(ui("button.dir_root"), id="btn-root")
                        yield ActionListView(id="dir-list")

                with Vertical(id="sessions-view"):
                    with Vertical(id="sessions-pane", classes="pane"):
                        with Horizontal(id="sessions-header"):
                            yield Button(ui("button.back"), id="btn-back")
                            yield Static(ui("pane.sessions_title"), id="sessions-title")
                            yield Button(ui("button.sessions_direct"), id="btn-sess-direct")
                            yield Button(ui("button.sessions_new"), id="btn-sess-new")
                        yield ActionListView(id="sessions-list")

        yield Footer(show_command_palette=False)
