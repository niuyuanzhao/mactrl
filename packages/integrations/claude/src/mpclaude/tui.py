"""Responsive Textual workbench for claude-select over the shared Backend.

Thin presentation shell: every tmux, filesystem, and subprocess effect goes
through the injected ``Backend``; this module never names a registered tool.

- Wide layout (>= NARROW_BREAKPOINT columns): two-column card with running
  windows and tools on the left, recent projects and folders on the right.
- Narrow layout: four tabs (running, recent, folders, tools) with boxed panes.
- A sessions subview replaces the right column (wide) or the whole tab area
  (narrow) when a project or folder is opened.
- In ``loop`` mode a private refresh socket is published to the tmux session
  option ``@claude-select-fzf`` so tmux hooks trigger debounced refreshes.
- Exit code HOT_RELOAD_EXIT_CODE asks the launcher to restart with new code.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from collections.abc import Callable, Coroutine, Sequence
from typing import TYPE_CHECKING, Any, Final

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Input, Static

from mpcore.fs import write_file_locked

from .select import (
    SOCKET_PATH_ENV, Backend, Snapshot, attach_open_tool_windows, attach_open_windows, short_path,
)
from .select_picker import HOT_RELOAD_EXIT_CODE, _stdin_is_live_tty
from .tui_layout import WorkbenchScreen, compose_workbench
from .tui_refresh import RefreshSocketServer
from .tui_rows import SelectableRow, dir_rows, recent_rows, render_empty_row, running_rows, session_rows, tool_rows
from .tui_strings import ui
from .tui_styles import WORKBENCH_CSS
from .tui_widgets import ActionListView, ConfirmModal, DirectModal, MkdirModal

if TYPE_CHECKING:
    from .select import DirEntryInfo, ProjectInfo, SessionInfo, ToolInfo, WindowInfo

NARROW_BREAKPOINT: Final = 96
REFRESH_DEBOUNCE_S: Final = 0.08

_TAB_ORDER: Final = ("running", "recent", "dirs", "tools")
_SECTION_LIST_IDS: Final = {
    "running": "#running-list",
    "recent": "#recent-list",
    "dirs": "#dir-list",
    "tools": "#tools-list",
}
_LIST_SECTIONS: Final = {
    "running-list": "running",
    "tools-list": "tools",
    "recent-list": "recent",
    "dir-list": "dirs",
}


def _stat_mtime_int(path: str) -> int | None:
    if not path:
        return None
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return None


def _stat_mtime_ns(path: str) -> int | None:
    if not path:
        return None
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _loaded_package_sources() -> tuple[str, ...]:
    """Source files of every loaded mpclaude module (this process's code), tui.py first."""
    paths = [os.path.abspath(__file__)]
    for name, module in sorted(sys.modules.items()):
        source = getattr(module, "__file__", None)
        if (name == "mpclaude" or name.startswith("mpclaude.")) and source and source.endswith(".py"):
            path = os.path.abspath(source)
            if path not in paths:
                paths.append(path)
    return tuple(paths)


class ClaudeSelectApp(App[None]):
    """Responsive Textual workbench for claude-select."""

    ENABLE_COMMAND_PALETTE = False

    # Footer safety: ctrl+q is overridden with show=False so it never quits the
    # persistent menu; destructive, exit, and detach keys (x, ctrl+x, escape) stay
    # out of the Footer so no touchable footer key can close, delete, or detach.
    BINDINGS = [
        Binding("ctrl+q", "noop", "", show=False, priority=True),
        Binding("/", "focus_filter", ui("binding.filter"), key_display="/"),
        Binding("tab", "cycle_pane", ui("binding.cycle_pane"), key_display="Tab", priority=True),
        Binding("shift+tab", "cycle_pane_back", "", show=False, priority=True),
        Binding("n", "new_session", ui("binding.new_session"), key_display="n"),
        Binding("m", "mkdir", ui("binding.mkdir"), key_display="m"),
        Binding("d", "open_direct", ui("binding.direct"), key_display="d"),
        Binding("s", "open_shell", ui("binding.open_shell"), key_display="s"),
        Binding("c", "compact_windows", ui("binding.compact"), key_display="c"),
        Binding("r", "refresh_all", ui("binding.refresh"), key_display="r"),
        Binding("ctrl+r", "refresh_all", "", show=False),
        Binding("1", "jump_section('running')", "", show=False),
        Binding("2", "jump_section('recent')", "", show=False),
        Binding("3", "jump_section('dirs')", "", show=False),
        Binding("4", "jump_section('tools')", "", show=False),
        Binding("right", "expand_dir", "", show=False),
        Binding("l", "expand_dir", "", show=False),
        Binding("left", "collapse_or_parent", "", show=False),
        Binding("h", "collapse_or_parent", "", show=False),
        Binding("space", "toggle_expand_dir", "", show=False),
        Binding("backspace", "go_parent", "", show=False),
        Binding("~", "go_home", "", show=False),
        Binding("x", "close_or_remove", "", show=False),
        Binding("ctrl+x", "close_or_remove", "", show=False),
        Binding("escape", "unwind", "", show=False),
    ]

    CSS = WORKBENCH_CSS

    def __init__(
        self,
        *,
        mode: str = "loop",
        self_path: str = "",
        start_dir: str = "",
        tmux_bin: str = "tmux",
        tmux_sock: str = "claude",
        session: str = "code",
        script_mtime: int | None = None,
        dir_file: str | None = None,
        backend: Backend | None = None,
        enable_socket: bool | None = None,
        tui_path: str | None = None,
    ) -> None:
        super().__init__(ansi_color=True)
        self.mode = mode if mode in ("loop", "once") else "loop"
        self.self_path = self_path
        self.dir_file = dir_file
        self.persist_error: str | None = None
        home = os.path.expanduser("~")
        self.bdir = os.path.normpath(start_dir or home)
        if not os.path.isdir(self.bdir):
            self.bdir = home if os.path.isdir(home) else "/"

        self.backend = backend or Backend(
            self_path=self_path, tmux_bin=tmux_bin, tmux_sock=tmux_sock, session=session
        )
        # The refresh socket is published only in loop mode unless a caller overrides it.
        self._enable_socket = (self.mode == "loop") if enable_socket is None else bool(enable_socket)
        self._sock_server: RefreshSocketServer | None = None
        self._cleanup_done = False
        self._installed_signals: list[signal.Signals] = []

        # Hot reload: the launcher script mtime (seconds) and this process's source mtimes (ns).
        self._init_self_mtime = int(script_mtime) if script_mtime is not None else _stat_mtime_int(self_path)
        watch = (os.path.abspath(tui_path),) if tui_path else _loaded_package_sources()
        self.tui_path = watch[0]
        self._init_source_mtimes = {path: _stat_mtime_ns(path) for path in watch}

        # Cached backend state.
        self._windows: list[WindowInfo] = []
        self._projects: list[ProjectInfo] = []
        self._tools: list[ToolInfo] = []
        self._dir_entries: list[DirEntryInfo] = []
        self._dir_err = ""
        self._expanded_dirs: set[str] = set()
        self._sessions_dir: str | None = None
        self._sessions: list[SessionInfo] = []
        self._sessions_return_section = "recent"

        # UI state.
        self._ui_ready = False
        self._active_tab = "running"
        self._last_section = "running"
        self._is_narrow = False
        self._filter_query = ""
        self._refresh_gen = 0
        self._sessions_gen = 0
        self._debounce_timer: Any = None
        self._action_busy = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def get_default_screen(self) -> Screen:
        """Use the wheel-forwarding workbench screen as the base screen."""
        return WorkbenchScreen(id="_default")

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and not self._exit:
            self.notify(ui("notify.task_failed", error=exc), severity="error", markup=False)

    def _persist_dir_file(self) -> None:
        if not self.dir_file:
            return
        try:
            # The launcher creates this handoff file and reads it after exit; this process
            # is its only writer, so no companion lock file is left next to it.
            write_file_locked(self.dir_file, (self.bdir + "\n").encode("utf-8"), already_locked=True)
            self.persist_error = None
        except OSError as exc:
            self.persist_error = f"{self.dir_file}: {exc.strerror or exc}"

    def _persist_browse_dir(self) -> None:
        self._persist_dir_file()
        saver = getattr(self.backend, "save_browse_dir", None)
        if callable(saver):
            saver(self.bdir)

    def _is_dir_list_focused(self) -> bool:
        if self._is_modal_open() or self._is_filter_focused() or self._sessions_dir is not None:
            return False
        return isinstance(self.focused, ActionListView) and self.focused.id == "dir-list"

    def _base_screen(self) -> Screen:
        return self.screen_stack[0]

    def _list(self, selector: str) -> ActionListView:
        return self._base_screen().query_one(selector, ActionListView)

    def _filter_input(self) -> Input:
        return self._base_screen().query_one("#filter-input", Input)

    def _is_modal_open(self) -> bool:
        return isinstance(self.screen, ModalScreen)

    def _is_filter_focused(self) -> bool:
        try:
            return self.focused is self._filter_input()
        except NoMatches:
            return False

    # ── Compose & lifecycle ──────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        """Build the workbench widget tree (see compose_workbench)."""
        yield from compose_workbench(self.bdir)

    async def on_mount(self) -> None:
        """Lay out, render folders instantly, start the refresh socket (loop), then fetch everything."""
        self.title = "claude-select"
        if self.mode == "once":
            self._base_screen().query_one("#frame").add_class("popup")
        if not self.is_headless:
            # Exit through Textual to clean up the refresh socket, but preserve
            # the signal in the exit status so the launcher does not restart.
            try:
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGTERM, signal.SIGHUP):
                    loop.add_signal_handler(sig, lambda sig=sig: self.exit(return_code=128 + int(sig)))
                    self._installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError) as exc:
                self.notify(ui("notify.signal_setup_failed", error=exc), severity="warning", markup=False)

        self._ui_ready = True
        self._apply_responsive_layout(self.size.width)
        self._set_active_tab(self._active_tab, focus_list=False)

        # The local folder listing is fast; show it before the slower backend fetches return.
        self._load_dirs_sync()
        await self._render_dirs()

        if self._enable_socket and self.mode == "loop":
            await self._start_refresh_socket()

        await self._refresh_all_async(check_reload=False)
        self._focus_initial_list()

    async def on_unmount(self) -> None:
        """Release the refresh socket, tmux option, and directory handoff file."""
        await self.cleanup_resources()

    async def cleanup_resources(self) -> None:
        """Idempotent async cleanup of signal handlers, timers, tasks, refresh socket, and dir-file."""
        if self._cleanup_done:
            return
        self._cleanup_done = True
        for sig in self._installed_signals:
            asyncio.get_running_loop().remove_signal_handler(sig)
        self._installed_signals.clear()
        self._persist_dir_file()
        if self._debounce_timer is not None:
            self._debounce_timer.stop()
            self._debounce_timer = None
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        sock_srv, self._sock_server = self._sock_server, None
        if sock_srv is not None:
            try:
                await asyncio.to_thread(self.backend.unpublish_socket)
            finally:
                await sock_srv.stop()

    def cleanup_sync_fallback(self) -> None:
        """Synchronous safety net for run_tui when the app exits without unmounting."""
        if self._cleanup_done:
            return
        self._cleanup_done = True
        self._persist_dir_file()
        sock_srv, self._sock_server = self._sock_server, None
        if sock_srv is not None:
            try:
                self.backend.unpublish_socket()
            finally:
                sock_srv.cleanup_files()

    async def _start_refresh_socket(self) -> None:
        srv = RefreshSocketServer(on_trigger=self.schedule_debounced_refresh, on_error=self._on_trigger_error)
        try:
            sock_path = await srv.start()
        except OSError as exc:
            self.notify(ui("notify.refresh_listener_failed", error=exc), severity="warning", markup=False)
            return
        self._sock_server = srv
        published = await asyncio.to_thread(self.backend.publish_socket, sock_path)
        if not published:
            self.notify(ui("notify.refresh_publish_failed"), severity="warning", markup=False)

    def _on_trigger_error(self, exc: Exception) -> None:
        self.notify(ui("notify.refresh_trigger_failed", error=exc), severity="warning", markup=False)

    def schedule_debounced_refresh(self) -> None:
        """Coalesce a burst of tmux hook triggers into one async refresh after REFRESH_DEBOUNCE_S."""
        if self._debounce_timer is not None:
            self._debounce_timer.stop()
        self._debounce_timer = self.set_timer(REFRESH_DEBOUNCE_S, self._on_debounced_refresh)

    def _on_debounced_refresh(self) -> None:
        self._debounce_timer = None
        self._spawn(self._refresh_all_async(check_reload=True))

    # ── Responsive layout & focus management ────────────────────────────────

    def on_resize(self, event: events.Resize) -> None:
        """Switch between wide and narrow layouts as the terminal width crosses NARROW_BREAKPOINT."""
        if self._ui_ready:
            self._apply_responsive_layout(event.size.width)

    def _sync_tab_classes(self) -> None:
        base = self._base_screen()
        for tab in _TAB_ORDER:
            base.set_class(tab == self._active_tab, f"tab-{tab}")
            base.query_one(f"#tab-{tab}", Button).set_class(tab == self._active_tab, "active-tab")

    def _apply_responsive_layout(self, width: int) -> None:
        was_narrow = self._is_narrow
        narrow = width < NARROW_BREAKPOINT
        self._is_narrow = narrow
        base = self._base_screen()
        base.set_class(narrow, "narrow")
        entering_narrow = narrow and not was_narrow
        if entering_narrow and self._last_section in _TAB_ORDER:
            self._active_tab = self._last_section
        self._sync_tab_classes()
        if entering_narrow and not self._is_modal_open() and not self._is_filter_focused():
            # The focused list may just have been hidden (display:none drops focus),
            # so move focus to the list that is still on screen.
            target = "#sessions-list" if self._sessions_dir is not None else _SECTION_LIST_IDS[self._active_tab]
            self._list(target).focus()

    def _set_active_tab(self, tab: str, *, focus_list: bool = True) -> None:
        if tab not in _TAB_ORDER:
            return
        self._active_tab = tab
        self._last_section = tab
        self._sync_tab_classes()
        if focus_list and not self._is_modal_open() and self._sessions_dir is None:
            self._list(_SECTION_LIST_IDS[tab]).focus()

    def _focus_initial_list(self) -> None:
        if self._is_modal_open():
            return
        target = "running" if self._windows else ("recent" if self._projects else "dirs")
        if self._is_narrow:
            self._set_active_tab(target, focus_list=True)
        else:
            self._last_section = target
            self._list(_SECTION_LIST_IDS[target]).focus()

    def _visible_focus_lists(self) -> list[ActionListView]:
        if self._sessions_dir is not None:
            if self._is_narrow:
                return [self._list("#sessions-list")]
            return [self._list("#running-list"), self._list("#tools-list"), self._list("#sessions-list")]
        if self._is_narrow:
            return [self._list(_SECTION_LIST_IDS[self._active_tab])]
        return [self._list(sel) for sel in ("#running-list", "#tools-list", "#recent-list", "#dir-list")]

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        """Remember the last focused section list so filter submit and wheel routing return to it."""
        widget = event.widget
        if isinstance(widget, ActionListView):
            section = _LIST_SECTIONS.get(widget.id or "")
            if section:
                self._last_section = section

    # ── Data fetching & rendering ────────────────────────────────────────────

    def _fetch_snapshot_blocking(self, sessions_dir: str | None) -> Snapshot:
        windows = self.backend.list_windows()
        projects = attach_open_windows(self.backend.list_recent(), windows)
        tools = attach_open_tool_windows(self.backend.list_tools(), windows)
        sessions = self.backend.list_sessions(sessions_dir) if sessions_dir is not None else None
        return Snapshot(
            windows=windows, projects=projects, tools=tools, sessions=sessions, sessions_dir=sessions_dir
        )

    async def _refresh_all_async(self, *, check_reload: bool = True) -> None:
        self._refresh_gen += 1
        my_gen = self._refresh_gen
        req_sessions_dir = self._sessions_dir
        try:
            snap = await asyncio.to_thread(self._fetch_snapshot_blocking, req_sessions_dir)
        except Exception as exc:
            self.notify(ui("notify.refresh_failed", error=exc), severity="error", markup=False)
            return
        # Generation guard: a slower earlier fetch must not overwrite a newer result.
        if my_gen != self._refresh_gen:
            return

        self._windows = snap.windows
        self._projects = snap.projects
        self._tools = snap.tools
        if snap.sessions is not None and self._sessions_dir is not None and snap.sessions_dir == self._sessions_dir:
            self._sessions = snap.sessions

        self._load_dirs_sync()
        await self._render_all()

        if check_reload:
            await self._maybe_hot_reload()

    def _load_dirs_sync(self) -> None:
        try:
            resolved, entries, err = self.backend.list_dirs(self.bdir, expanded=self._expanded_dirs)
        except TypeError:
            resolved, entries, err = self.backend.list_dirs(self.bdir)
        self.bdir = resolved
        prefix = "/" if resolved == "/" else resolved + os.sep
        self._expanded_dirs = {
            p for p in self._expanded_dirs if p.startswith(prefix) and os.path.isdir(p)
        }
        self._dir_entries = entries
        self._dir_err = err

    async def _render_all(self) -> None:
        with self.batch_update():
            self._update_header_and_tabs()
            await self._list("#running-list").set_rows(running_rows(self._windows, self._filter_query))
            await self._list("#tools-list").set_rows(tool_rows(self._tools, self._filter_query))
            await self._list("#recent-list").set_rows(recent_rows(self._projects, self._filter_query))
            await self._render_dirs()
            if self._sessions_dir is not None:
                await self._render_sessions()

    def _update_header_and_tabs(self) -> None:
        base = self._base_screen()
        win_count = len(self._windows)
        bell_count = sum(1 for w in self._windows if w.bell)

        pill = base.query_one("#running-pill", Static)
        pill.update(ui("header.running_pill", count=win_count))
        pill.set_class(win_count == 0, "idle")

        bell_pill = base.query_one("#bell-pill", Static)
        bell_pill.update(ui("header.bell_pill", count=bell_count))
        bell_pill.set_class(bell_count == 0, "hidden")

        tab_run = base.query_one("#tab-running", Button)
        bell_tag = ui("tab.running_bell", count=bell_count) if bell_count > 0 else ""
        tab_run.label = ui("tab.running", count=win_count, bell=bell_tag)
        tab_run.set_class(bell_count > 0, "has-bell")

        base.query_one("#running-title", Static).update(ui("pane.running_title_count", count=win_count))
        compact_btn = base.query_one("#btn-compact", Button)
        compact_btn.set_class(not self._has_window_index_gap(), "hidden")
        base.query_one("#recent-title", Static).update(ui("pane.recent_title_count", count=len(self._projects)))
        base.query_one("#dirs-path", Static).update(Text(short_path(self.bdir)))

    async def _render_dirs(self, preserve_key: str | None = None) -> None:
        self._base_screen().query_one("#dirs-path", Static).update(Text(short_path(self.bdir)))
        rows = dir_rows(self._dir_entries, self._dir_err, self._filter_query)
        await self._list("#dir-list").set_rows(rows, preserve_key=preserve_key)

    def _sessions_dirname(self) -> str:
        sdir = self._sessions_dir or ""
        return os.path.basename(sdir.rstrip("/")) or sdir

    async def _render_sessions(self) -> None:
        self._base_screen().query_one("#sessions-title", Static).update(
            Text(ui("pane.sessions_title_dir", dirname=self._sessions_dirname()))
        )
        await self._list("#sessions-list").set_rows(session_rows(self._sessions, self._filter_query))

    # ── Sessions subview ─────────────────────────────────────────────────────

    async def _open_sessions_view(self, dir_path: str, return_section: str) -> None:
        if not dir_path or not os.path.isdir(dir_path):
            self.notify(ui("notify.dir_missing", path=dir_path), severity="warning", markup=False)
            return
        self._sessions_dir = os.path.normpath(dir_path)
        self._sessions_return_section = return_section
        self._sessions = []
        self._sessions_gen += 1
        my_gen = self._sessions_gen

        base = self._base_screen()
        base.add_class("sessions-open")
        base.query_one("#sessions-title", Static).update(
            Text(ui("pane.sessions_loading_dir", dirname=self._sessions_dirname()))
        )
        lv = self._list("#sessions-list")
        await lv.set_rows([render_empty_row(ui("empty.sessions_loading"), "loading:sess")])
        lv.focus()

        try:
            sessions = await asyncio.to_thread(self.backend.list_sessions, self._sessions_dir)
        except Exception as exc:
            self.notify(ui("notify.refresh_failed", error=exc), severity="error", markup=False)
            sessions = []

        if my_gen != self._sessions_gen or self._sessions_dir is None:
            return
        self._sessions = sessions
        await self._render_sessions()
        self._list("#sessions-list").focus()

    def _close_sessions_view(self) -> None:
        if self._sessions_dir is None:
            return
        self._sessions_dir = None
        self._sessions = []
        self._sessions_gen += 1
        self._base_screen().remove_class("sessions-open")
        target = self._sessions_return_section
        if target not in _SECTION_LIST_IDS:
            target = "recent"
        if self._is_narrow:
            self._set_active_tab(target, focus_list=True)
        else:
            self._list(_SECTION_LIST_IDS[target]).focus()

    # ── Hot reload ───────────────────────────────────────────────────────────

    async def _maybe_hot_reload(self) -> None:
        if self._is_modal_open():
            return
        self_changed = False
        if self._init_self_mtime is not None:
            cur_self = _stat_mtime_int(self.self_path)
            self_changed = cur_self is not None and cur_self != self._init_self_mtime
        changed_sources = [
            path
            for path, initial in self._init_source_mtimes.items()
            if initial is not None and (current := _stat_mtime_ns(path)) is not None and current != initial
        ]
        if not self_changed and not changed_sources:
            return
        for path in changed_sources or [self.tui_path]:
            if not await asyncio.to_thread(self.backend.check_reload_syntax, path):
                return
        self._persist_dir_file()
        self.exit(return_code=HOT_RELOAD_EXIT_CODE)

    # ── Backend action runner ────────────────────────────────────────────────

    async def _execute_action(
        self,
        fn: Callable[[], tuple[bool, str]],
        *,
        exit_in_once: bool = True,
        close_sessions: bool = True,
        err_prefix: str | None = None,
    ) -> None:
        if self._action_busy:
            return
        self._action_busy = True
        try:
            ok, err = await asyncio.to_thread(fn)
            if not ok and err:
                prefix = err_prefix if err_prefix is not None else ui("error.generic")
                self.notify(ui("notify.action_failed", prefix=prefix, error=err), severity="error", markup=False)
            if exit_in_once and self.mode == "once":
                self._persist_dir_file()
                self.exit(return_code=0)
                return
            if close_sessions and self._sessions_dir is not None:
                self._close_sessions_view()
            await self._maybe_hot_reload()
            if not self._exit:
                await self._refresh_all_async(check_reload=False)
        finally:
            self._action_busy = False

    def _run_action(
        self, fn: Callable[[], tuple[bool, str]], err_key: str, *, close_sessions: bool = True
    ) -> None:
        self._spawn(self._execute_action(fn, exit_in_once=True, close_sessions=close_sessions, err_prefix=ui(err_key)))

    # ── Event handlers: filter, wheel, tabs, buttons, list activation ───────

    @on(Input.Changed, "#filter-input")
    async def _on_filter_changed(self, event: Input.Changed) -> None:
        self._filter_query = event.value
        await self._render_all()

    @on(Input.Submitted, "#filter-input")
    def _on_filter_submitted(self) -> None:
        self._focus_active_list_from_filter()

    def _scroll_target_list(self) -> ActionListView | None:
        visible = self._visible_focus_lists()
        if not visible:
            return None
        if isinstance(self.focused, ActionListView) and self.focused in visible:
            return self.focused
        if self._sessions_dir is not None:
            for lv in visible:
                if lv.id == "sessions-list":
                    return lv
        if self._is_narrow:
            return visible[0]
        target_id = _SECTION_LIST_IDS.get(self._last_section, "#running-list").lstrip("#")
        return next((lv for lv in visible if lv.id == target_id), visible[0])

    def forward_wheel_to_active_list(self, event: events.MouseScrollDown | events.MouseScrollUp, delta: int) -> None:
        """Route an unhandled wheel tick to the focused (or last active) list and step its selection."""
        if self._is_modal_open() or event.ctrl or event.shift:
            return
        lv = self._scroll_target_list()
        if lv is None:
            return
        event.prevent_default()
        event.stop()
        lv.reset_click_state()
        if not lv.has_focus:
            lv.focus()
        lv.move_selection(delta)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self.forward_wheel_to_active_list(event, 1)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.forward_wheel_to_active_list(event, -1)

    def on_key(self, event: events.Key) -> None:
        """Let Down in the filter input jump straight into the active list."""
        if event.key == "down" and self._is_filter_focused():
            event.stop()
            event.prevent_default()
            self._focus_active_list_from_filter()

    def _focus_active_list_from_filter(self) -> None:
        if self._sessions_dir is not None:
            self._list("#sessions-list").focus()
            return
        if self._is_narrow:
            self._list(_SECTION_LIST_IDS[self._active_tab]).focus()
            return
        # Wide: prefer the last active list if it has a selectable match, else the first list that does.
        order = [self._last_section] + [s for s in ("running", "recent", "dirs", "tools") if s != self._last_section]
        for section in order:
            lv = self._list(_SECTION_LIST_IDS[section])
            row = lv.highlighted_row()
            if row is not None and row.selectable:
                lv.focus()
                return
        self._list(_SECTION_LIST_IDS[self._last_section]).focus()

    @on(Button.Pressed, "#tab-running")
    def _on_tab_running(self) -> None:
        self._set_active_tab("running", focus_list=True)

    @on(Button.Pressed, "#tab-recent")
    def _on_tab_recent(self) -> None:
        self._set_active_tab("recent", focus_list=True)

    @on(Button.Pressed, "#tab-dirs")
    def _on_tab_dirs(self) -> None:
        self._set_active_tab("dirs", focus_list=True)

    @on(Button.Pressed, "#tab-tools")
    def _on_tab_tools(self) -> None:
        self._set_active_tab("tools", focus_list=True)

    @on(Button.Pressed, "#btn-new")
    def _on_btn_new(self) -> None:
        target = self.bdir
        self._run_action(lambda: self.backend.new_session(target), "error.new_session")

    @on(Button.Pressed, "#btn-history")
    def _on_btn_history(self) -> None:
        self._spawn(self._open_sessions_view(self.bdir, return_section="dirs"))

    @on(Button.Pressed, "#btn-mkdir")
    def _on_btn_mkdir(self) -> None:
        self.action_mkdir()

    @on(Button.Pressed, "#btn-direct")
    def _on_btn_direct(self) -> None:
        self._open_direct_modal(self.bdir)

    @on(Button.Pressed, "#btn-home")
    def _on_btn_home(self) -> None:
        self._spawn(self._enter_directory(os.path.expanduser("~")))

    @on(Button.Pressed, "#btn-root")
    def _on_btn_root(self) -> None:
        self._spawn(self._enter_directory("/"))

    @on(Button.Pressed, "#btn-shell")
    def _on_btn_shell(self) -> None:
        self.action_open_shell()

    @on(Button.Pressed, "#btn-compact")
    def _on_btn_compact(self) -> None:
        self.action_compact_windows()

    @on(Button.Pressed, "#btn-back")
    def _on_btn_back(self) -> None:
        self._close_sessions_view()

    @on(Button.Pressed, "#btn-sess-direct")
    def _on_btn_sess_direct(self) -> None:
        target, sid = self._resolve_sessions_direct_target()
        self._open_direct_modal(target, resume_sid=sid)

    @on(Button.Pressed, "#btn-sess-new")
    def _on_btn_sess_new(self) -> None:
        target = self._sessions_dir or self.bdir
        self._run_action(lambda: self.backend.new_session(target), "error.new_session")

    @on(ActionListView.Activated)
    def _on_row_activated(self, event: ActionListView.Activated) -> None:
        row = event.item
        if not row.selectable:
            return
        payload = row.payload
        if row.row_kind == "WIN":
            idx = payload.index
            self._run_action(lambda: self.backend.switch_window(idx), "error.switch_window")
        elif row.row_kind == "TOOL":
            direct_agent = getattr(payload, "direct_agent", "")
            if direct_agent:
                direct_sid = getattr(payload, "direct_sid", "")
                target = self._sessions_dir or self.bdir
                self._run_action(
                    lambda: self.backend.open_direct(direct_agent, target, direct_sid),
                    "error.open_direct",
                    close_sessions=False,
                )
            else:
                name = payload.name
                self._run_action(lambda: self.backend.open_tool(name), "error.open_tool", close_sessions=False)
        elif row.row_kind == "PROJECT":
            self._spawn(self._open_sessions_view(payload.cwd, return_section="recent"))
        elif row.row_kind == "DIR":
            self._spawn(self._enter_directory(payload.path))
        elif row.row_kind == "SESSION":
            provider = getattr(payload, "provider", "claude")
            mode = getattr(payload, "mode", "")
            if payload.is_open and payload.win_index:
                idx = payload.win_index
                self._run_action(lambda: self.backend.switch_window(idx), "error.switch_window")
            elif provider in ("agy", "codex") and payload.sid:
                sid, sdir = payload.sid, payload.dir
                self._run_action(lambda: self.backend.open_direct(provider, sdir, sid), "error.open_direct")
            elif mode == "claude-direct" and payload.sid:
                sid, sdir = payload.sid, payload.dir
                self._run_action(lambda: self.backend.open_direct("claude", sdir, sid), "error.open_direct")
            elif payload.sid:
                sid, sdir = payload.sid, payload.dir
                self._run_action(lambda: self.backend.resume_session(sid, sdir), "error.resume_session")

    async def _enter_directory(self, path: str, *, preserve_key: str = "") -> None:
        if not path or not os.path.isdir(path):
            self.notify(ui("notify.dir_unreachable", path=path), severity="warning", markup=False)
            return
        self.bdir = os.path.normpath(path)
        self._expanded_dirs.clear()
        self._persist_browse_dir()
        self._load_dirs_sync()
        # Changing directory clears the filter so the new contents are visible at once.
        if self._filter_query:
            self._filter_query = ""
            self._filter_input().value = ""
            await self._render_all()
        else:
            await self._render_dirs(preserve_key=preserve_key)
        self._list("#dir-list").focus()

    # ── Key actions ──────────────────────────────────────────────────────────

    def action_noop(self) -> None:
        """Swallow ctrl+q so the persistent menu cannot be quit from the keyboard."""

    def action_focus_filter(self) -> None:
        """Focus the filter input (/)."""
        if self._is_modal_open():
            return
        self._filter_input().focus()

    def action_cycle_pane(self) -> None:
        """Tab: next narrow tab, next visible list (wide), or next modal control."""
        self._cycle_pane_step(1)

    def action_cycle_pane_back(self) -> None:
        """Shift+Tab: the reverse of action_cycle_pane."""
        self._cycle_pane_step(-1)

    def _cycle_pane_step(self, delta: int) -> None:
        if self._is_modal_open():
            if delta > 0:
                self.screen.focus_next()
            else:
                self.screen.focus_previous()
            return
        if self._is_narrow and self._sessions_dir is None:
            cur = _TAB_ORDER.index(self._active_tab)
            self._set_active_tab(_TAB_ORDER[(cur + delta) % len(_TAB_ORDER)], focus_list=True)
            return
        lists = self._visible_focus_lists()
        if not lists:
            return
        focused = self.focused
        if isinstance(focused, ActionListView) and focused in lists:
            lists[(lists.index(focused) + delta) % len(lists)].focus()
        else:
            lists[0].focus()

    def action_jump_section(self, section: str) -> None:
        """1-4: focus the running, recent, folders, or tools list, leaving the sessions subview if needed."""
        if self._is_modal_open() or self._is_filter_focused() or section not in _SECTION_LIST_IDS:
            return
        if self._sessions_dir is not None and section in ("recent", "dirs"):
            self._close_sessions_view()
        if self._is_narrow:
            if self._sessions_dir is not None:
                self._close_sessions_view()
            self._set_active_tab(section, focus_list=True)
        else:
            self._last_section = section
            self._list(_SECTION_LIST_IDS[section]).focus()

    def action_new_session(self) -> None:
        """n: start a new Claude session in the most specific directory in focus."""
        if self._is_modal_open() or self._is_filter_focused():
            return
        target = self._resolve_new_session_dir()
        self._run_action(lambda: self.backend.new_session(target), "error.new_session")

    def _resolve_new_session_dir(self) -> str:
        if self._sessions_dir is not None:
            return self._sessions_dir
        focused = self.focused
        if isinstance(focused, ActionListView):
            row = focused.highlighted_row()
            if row is not None and row.selectable:
                if row.row_kind == "PROJECT" and os.path.isdir(row.payload.cwd):
                    return row.payload.cwd
                if row.row_kind == "WIN" and row.payload.proj and os.path.isdir(row.payload.proj):
                    return row.payload.proj
                if row.row_kind == "DIR" and not row.payload.is_parent and os.path.isdir(row.payload.path):
                    return row.payload.path
        return self.bdir

    def _resolve_sessions_direct_target(self) -> tuple[str, str]:
        target = self._sessions_dir or self.bdir
        row = self._list("#sessions-list").highlighted_row()
        if row is not None and row.selectable and row.row_kind == "SESSION":
            if getattr(row.payload, "provider", "claude") == "claude":
                return target, row.payload.sid
        return target, ""

    def _resolve_direct_target(self) -> tuple[str, str]:
        if self._sessions_dir is not None:
            return self._resolve_sessions_direct_target()
        focused = self.focused
        if isinstance(focused, ActionListView):
            row = focused.highlighted_row()
            if row is not None and row.selectable:
                if row.row_kind == "WIN":
                    proj = row.payload.proj if row.payload.proj and os.path.isdir(row.payload.proj) else self.bdir
                    return proj, row.payload.sid or ""
                if row.row_kind == "PROJECT" and os.path.isdir(row.payload.cwd):
                    return row.payload.cwd, ""
                if row.row_kind == "DIR" and not row.payload.is_parent and os.path.isdir(row.payload.path):
                    return row.payload.path, ""
        return self.bdir, ""

    def _open_direct_modal(self, target_dir: str, *, resume_sid: str = "") -> None:
        if not target_dir or not os.path.isdir(target_dir):
            self.notify(ui("notify.dir_missing", path=target_dir), severity="warning", markup=False)
            return
        lister = getattr(self.backend, "list_direct_sessions", None)
        sessions = lister(target_dir) if callable(lister) else ()

        async def _launch(choice: tuple[str, str]) -> None:
            agent, sid = choice
            await self._execute_action(
                lambda: self.backend.open_direct(agent, target_dir, sid),
                exit_in_once=True,
                close_sessions=True,
                err_prefix=ui("error.open_direct"),
            )

        self._ask(DirectModal(target_dir, resume_sid=resume_sid, sessions=sessions), _launch)

    def action_open_direct(self) -> None:
        """d: choose a direct-subscription CLI (Claude Code / Codex / AGY) bypassing UCP."""
        if self._is_modal_open() or self._is_filter_focused():
            return
        target_dir, resume_sid = self._resolve_direct_target()
        self._open_direct_modal(target_dir, resume_sid=resume_sid)

    async def _set_dir_expanded(self, path: str, expand: bool) -> None:
        norm = os.path.normpath(path)
        if expand:
            self._expanded_dirs.add(norm)
        else:
            prefix = norm + os.sep
            self._expanded_dirs = {p for p in self._expanded_dirs if p != norm and not p.startswith(prefix)}
        self._load_dirs_sync()
        await self._render_dirs(preserve_key=f"dir:{norm}")

    def action_expand_dir(self) -> None:
        """Right / l: expand a folder inline in #dir-list (or step into its first child)."""
        if not self._is_dir_list_focused():
            return
        lv = self._list("#dir-list")
        row = lv.highlighted_row()
        if row is None or not row.selectable or row.row_kind != "DIR":
            return
        entry = row.payload
        if entry.is_parent or not entry.has_children:
            return
        if entry.expanded:
            lv.move_selection(1)
            return
        self._spawn(self._set_dir_expanded(entry.path, True))

    def action_toggle_expand_dir(self) -> None:
        """Space: toggle inline expansion of the highlighted folder in #dir-list."""
        if not self._is_dir_list_focused():
            return
        row = self._list("#dir-list").highlighted_row()
        if row is None or not row.selectable or row.row_kind != "DIR":
            return
        entry = row.payload
        if entry.is_parent or not entry.has_children:
            return
        self._spawn(self._set_dir_expanded(entry.path, not entry.expanded))

    def action_collapse_or_parent(self) -> None:
        """Left / h: collapse an expanded folder, jump to its parent node, or navigate to parent dir."""
        if not self._is_dir_list_focused():
            return
        lv = self._list("#dir-list")
        row = lv.highlighted_row()
        if row is not None and row.selectable and row.row_kind == "DIR":
            entry = row.payload
            if not entry.is_parent and entry.expanded:
                self._spawn(self._set_dir_expanded(entry.path, False))
                return
            if not entry.is_parent and entry.depth > 0:
                parent_key = f"dir:{os.path.dirname(entry.path)}"
                for idx, node in enumerate(lv._nodes):
                    if isinstance(node, SelectableRow) and node.row_key == parent_key:
                        lv.index = idx
                        return
        self.action_go_parent()

    def action_go_parent(self) -> None:
        """Backspace: navigate the folder browser up to the parent directory."""
        if not self._is_dir_list_focused() or self.bdir == "/":
            return
        previous = self.bdir
        parent = os.path.dirname(self.bdir)
        self._spawn(self._enter_directory(parent, preserve_key=f"dir:{previous}"))

    def action_go_home(self) -> None:
        """~: jump the folder browser back to the user's home directory."""
        if not self._is_dir_list_focused():
            return
        self._spawn(self._enter_directory(os.path.expanduser("~")))

    def action_mkdir(self) -> None:
        """m: open the directory creation modal for the current folder."""
        if self._is_modal_open() or self._is_filter_focused():
            return
        parent = self.bdir
        self._ask(MkdirModal(parent), lambda name: self._do_mkdir(parent, name))

    def _ask(self, modal: ModalScreen[Any], effect: Callable[[Any], Coroutine[Any, Any, Any]]) -> None:
        """Push modal and spawn effect(result) once it is dismissed with a truthy result."""

        def _on_done(result: Any) -> None:
            if result:
                self._spawn(effect(result))

        self.push_screen(modal, callback=_on_done)

    async def _do_mkdir(self, parent: str, name: str) -> None:
        ok, detail = await asyncio.to_thread(self.backend.mkdir, parent, name)
        if ok:
            self.notify(ui("notify.mkdir_done", name=name), severity="information", markup=False)
            self._load_dirs_sync()
            await self._render_dirs(preserve_key=f"dir:{detail}")
        else:
            self.notify(detail, severity="error", markup=False)

    def action_open_shell(self) -> None:
        """s: open the standalone shell."""
        if self._is_modal_open() or self._is_filter_focused():
            return
        self._run_action(self.backend.open_shell, "error.open_shell")

    def _has_window_index_gap(self) -> bool:
        nums = sorted(int(w.index) for w in self._windows if str(w.index).isdigit() and int(w.index) >= 1)
        return any(num != pos + 1 for pos, num in enumerate(nums))

    def action_compact_windows(self) -> None:
        """c: renumber open windows sequentially from 1 without closing the workbench."""
        if self._is_modal_open() or self._is_filter_focused():
            return
        if not self._has_window_index_gap():
            self.notify(ui("notify.compact_noop"), severity="information", markup=False)
            return
        self._spawn(self._do_compact_windows())

    async def _do_compact_windows(self) -> None:
        if self._action_busy:
            return
        self._action_busy = True
        try:
            ok, err = await asyncio.to_thread(self.backend.compact_windows)
            if ok:
                self.notify(ui("notify.compact_done"), severity="information", markup=False)
            elif err:
                self.notify(ui("notify.action_failed", prefix=ui("error.compact_windows"), error=err),
                            severity="error", markup=False)
        finally:
            self._action_busy = False
        await self._refresh_all_async(check_reload=False)

    def action_refresh_all(self) -> None:
        """r / ctrl+r: refresh everything now (with hot-reload check)."""
        if self._is_modal_open() or self._is_filter_focused():
            return
        self._spawn(self._refresh_all_async(check_reload=True))

    def action_close_or_remove(self) -> None:
        """x / ctrl+x: confirm closing the highlighted window, or removing the highlighted empty folder."""
        if self._is_modal_open() or self._is_filter_focused():
            return
        focused = self.focused
        if not isinstance(focused, ActionListView):
            return
        row = focused.highlighted_row()
        if row is None or not row.selectable:
            return
        payload = row.payload
        if row.row_kind == "WIN":
            self._confirm_kill_window(payload.index, payload.title, is_tool=bool(payload.tool))
        elif row.row_kind == "TOOL":
            if payload.open_win:
                self._confirm_kill_window(payload.open_win, payload.label, is_tool=True)
        elif row.row_kind == "SESSION":
            if payload.is_open and payload.win_index:
                self._confirm_kill_window(payload.win_index, payload.title)
        elif row.row_kind == "DIR":
            if not payload.is_parent:
                self._confirm_rmdir(payload)

    def _confirm_kill_window(self, idx: str, title: str, *, is_tool: bool = False) -> None:
        modal = ConfirmModal(
            title=ui("confirm.kill_tool_title" if is_tool else "confirm.kill_session_title"),
            target=ui("confirm.kill_target", index=idx, title=title),
            detail=ui("confirm.kill_tool_detail" if is_tool else "confirm.kill_session_detail"),
            confirm_label=ui("confirm.kill_label"),
        )
        self._ask(modal, lambda _confirmed: self._do_kill_window(idx, title))

    async def _do_kill_window(self, idx: str, title: str) -> None:
        ok, err = await asyncio.to_thread(self.backend.kill_window, idx)
        if ok:
            self.notify(ui("notify.kill_done", index=idx, title=title), severity="information", markup=False)
        else:
            self.notify(ui("notify.kill_failed", detail=err or idx), severity="error", markup=False)
        await self._refresh_all_async(check_reload=True)

    def _confirm_rmdir(self, entry: DirEntryInfo) -> None:
        modal = ConfirmModal(
            title=ui("confirm.rmdir_title"),
            target=short_path(entry.path),
            detail=ui("confirm.rmdir_detail"),
            confirm_label=ui("confirm.rmdir_label"),
        )
        self._ask(modal, lambda _confirmed: self._do_rmdir(entry))

    async def _do_rmdir(self, entry: DirEntryInfo) -> None:
        ok, detail = await asyncio.to_thread(self.backend.rmdir, entry.path)
        if ok:
            self.notify(ui("notify.rmdir_done", name=entry.name), severity="information", markup=False)
        else:
            self.notify(ui("notify.rmdir_failed", name=entry.name, detail=detail), severity="error", markup=False)
        self._load_dirs_sync()
        await self._render_dirs()

    def action_unwind(self) -> None:
        """Escape, layer by layer: modal, filter, sessions subview, then exit (once) or detach (loop)."""
        if self._is_modal_open():
            self.screen.dismiss(None)
            return

        inp = self._filter_input()
        if self._is_filter_focused() or inp.value:
            if inp.value:
                self._filter_query = ""
                inp.value = ""  # The Input.Changed handler re-renders the lists.
            if self._is_filter_focused():
                self._focus_active_list_from_filter()
            return

        if self._sessions_dir is not None:
            self._close_sessions_view()
            return

        if self.mode == "once":
            self._persist_dir_file()
            self.exit(return_code=0)
            return

        self._spawn(
            self._execute_action(
                self.backend.detach_client, exit_in_once=False, close_sessions=False, err_prefix=ui("error.detach")
            )
        )


# ── Entry point ──────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the TUI entry point (the launcher's TUI argv)."""
    parser = argparse.ArgumentParser(prog="claude-select-tui", description="Textual frontend for claude-select.")
    parser.add_argument("--mode", choices=("loop", "once"), default="loop")
    parser.add_argument("--self", dest="self_path", required=True)
    parser.add_argument("--dir", dest="start_dir", default=os.path.expanduser("~"))
    parser.add_argument("--tmux-bin", default="tmux")
    parser.add_argument("--tmux-sock", default="claude")
    parser.add_argument("--session", default="code")
    parser.add_argument("--script-mtime", type=int, default=None)
    parser.add_argument("--dir-file", default=None)
    return parser


def run_tui(argv: Sequence[str], *, socket_path: str | None = None) -> int:
    """Run the workbench until it exits and return its exit code (HOT_RELOAD_EXIT_CODE requests a restart).

    Loop mode requires a live terminal on stdin. socket_path, when given, is the absolute
    tmux server socket path exported to the Backend as SOCKET_PATH_ENV for the duration of the run.
    """
    # Stale COLUMNS/LINES inherited from the tmux server would pin the terminal size.
    os.environ.pop("COLUMNS", None)
    os.environ.pop("LINES", None)
    try:
        args = build_parser().parse_args(list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    if args.mode == "loop" and not _stdin_is_live_tty():
        print("claude-select-tui: interactive loop requires an open terminal on stdin.", file=sys.stderr)
        return 1

    previous_socket = os.environ.get(SOCKET_PATH_ENV)
    if socket_path is not None:
        os.environ[SOCKET_PATH_ENV] = socket_path
    try:
        app = ClaudeSelectApp(
            mode=args.mode,
            self_path=args.self_path,
            start_dir=args.start_dir,
            tmux_bin=args.tmux_bin,
            tmux_sock=args.tmux_sock,
            session=args.session,
            script_mtime=args.script_mtime,
            dir_file=args.dir_file,
        )
        try:
            app.run()
        finally:
            app.cleanup_sync_fallback()
        if app.persist_error:
            print(f"claude-select-tui: could not save the browse directory: {app.persist_error}", file=sys.stderr)
        return app.return_code if app.return_code is not None else 0
    finally:
        if socket_path is not None:
            if previous_socket is None:
                os.environ.pop(SOCKET_PATH_ENV, None)
            else:
                os.environ[SOCKET_PATH_ENV] = previous_socket
