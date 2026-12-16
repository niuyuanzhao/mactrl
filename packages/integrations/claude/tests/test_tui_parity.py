"""Parity tests for the claude-select Textual workbench (the legacy TUI behavior contract).

Every app test drives ClaudeSelectApp through Textual's run_test() pilot against an
in-process FakeBackend: no tmux server, no ~/.claude, no network. Refresh-socket
tests bind private Unix sockets under a fresh /tmp directory and remove it.
"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
import os
import pty
import re
import shutil
import json
import signal
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from textual.events import MouseScrollDown, MouseScrollUp
from textual.widgets import Button, Input, Static
from textual.widgets._footer import FooterKey

from mpclaude import tui, tui_refresh
from mpclaude.direct_agents import CONTINUE_LAST, RESUME_PICKER, DirectSessionInfo
from mpclaude.select import DirEntryInfo, ProjectInfo, SessionInfo, ToolInfo, WindowInfo, short_path
from mpclaude.select_rows import scan_directories
from mpclaude.tui import HOT_RELOAD_EXIT_CODE, ClaudeSelectApp, run_tui
from mpclaude.tui_refresh import RefreshSocketServer
from mpclaude.tui_rows import SelectableRow
from mpclaude.tui_widgets import ActionListView, ConfirmModal, DirectModal, MkdirModal
from mpcore.process import ManagedProcess

PKG_DIR = Path(tui.__file__).resolve().parent
TOOLS_ASSET = PKG_DIR / "assets" / "claude-select-tools.txt"


# ── Fixtures and fakes ───────────────────────────────────────────────────────


def _win(index, title, *, bell=False, active=False, proj="", sid="", tool=""):
    return WindowInfo(index=index, name=title, proj=proj, sid=sid, bell=bell, active=active, title=title, tool=tool)


def _project(cwd, newest_sid="", meta="1m ago · 1 sess"):
    return ProjectInfo(cwd=cwd, meta=meta, newest_sid=newest_sid)


class FakeBackend:
    """In-process Backend stand-in: records actions, touches no tmux, lists real temp directories."""

    def __init__(self, self_path, windows=(), projects=(), tools=(), sessions=None):
        self.self_path = self_path
        self.windows = list(windows)
        self.projects = list(projects)
        self.tools = list(tools)
        self.sessions = dict(sessions or {})
        self.direct_sessions: list[DirectSessionInfo] = []
        self.calls: list[tuple] = []
        self.saved_dirs: list[str] = []
        self.fail: dict[str, str] = {}
        self.list_windows_calls = 0
        self.stall: threading.Event | None = None  # while set, list_windows blocks
        self.entered = threading.Event()

    def list_windows(self):
        self.list_windows_calls += 1
        snapshot = list(self.windows)  # captured at call time, like a tmux query
        gate = self.stall
        if gate is not None:
            self.entered.set()
            gate.wait(10)
        return snapshot

    def list_recent(self):
        return list(self.projects)

    def list_tools(self):
        return list(self.tools)

    def list_sessions(self, dir_path):
        return list(self.sessions.get(dir_path, []))

    def list_direct_sessions(self, dir_path):
        return list(self.direct_sessions)

    def list_dirs(self, bdir, *, expanded=()):
        return scan_directories(bdir, home=os.path.normpath(bdir), expanded=expanded)

    def save_browse_dir(self, dir_path):
        self.saved_dirs.append(dir_path)

    def _act(self, *call):
        self.calls.append(call)
        err = self.fail.get(call[0])
        return err is None, err or ""

    def switch_window(self, idx):
        return self._act("win", idx)

    def new_session(self, dir_path):
        return self._act("new", dir_path)

    def resume_session(self, sid, dir_path):
        return self._act("resume", sid, dir_path)

    def open_tool(self, tool_name):
        return self._act("tool", tool_name)

    def open_direct(self, agent, dir_path, sid=""):
        return self._act("direct", agent, dir_path, sid)

    def open_shell(self):
        return self._act("shell")

    def detach_client(self):
        return self._act("detach")

    def kill_window(self, idx):
        self.windows = [w for w in self.windows if w.index != idx]
        return self._act("killwin", idx)

    def compact_windows(self):
        ordered = sorted(self.windows, key=lambda w: int(w.index) if str(w.index).isdigit() else 9999)
        self.windows = [replace(w, index=str(pos + 1)) for pos, w in enumerate(ordered)]
        return self._act("compact")

    def publish_socket(self, sock_path):
        self.calls.append(("publish", sock_path))
        return True

    def unpublish_socket(self):
        self.calls.append(("unpublish",))
        return True

    def mkdir(self, parent_dir, name):
        target = os.path.join(parent_dir, name)
        try:
            os.mkdir(target)
        except OSError as exc:
            return False, str(exc)
        return True, target

    def rmdir(self, target_dir):
        try:
            os.rmdir(target_dir)
        except OSError:
            return False, "目录非空，已拒绝删除"
        return True, target_dir

    def check_reload_syntax(self, tui_path):
        try:
            for path in (self.self_path, tui_path):
                ast.parse(Path(path).read_text(encoding="utf-8"), filename=path)
        except (OSError, SyntaxError):
            return False
        return True


class Bench:
    def __init__(self, root: Path):
        self.root = os.path.realpath(root)
        self.sub_a = os.path.join(self.root, "alpha")
        self.sub_b = os.path.join(self.root, "beta")
        self.sub_empty = os.path.join(self.root, "empty-dir")
        self.sub_full = os.path.join(self.root, "full-dir")
        self.sub_bracket = os.path.join(self.root, "[red]bracket-dir")
        for d in (self.sub_a, self.sub_b, self.sub_empty, self.sub_full, self.sub_bracket):
            os.mkdir(d)
        os.mkdir(os.path.join(self.sub_a, "nested"))
        Path(self.sub_full, "keep.txt").write_text("", encoding="utf-8")
        self.state = os.path.join(self.root, ".state")
        os.mkdir(self.state)
        self.self_path = os.path.join(self.state, "launcher.py")
        Path(self.self_path).write_text("print('ok')\n", encoding="utf-8")
        # A stable watched source keeps unrelated package edits from triggering hot reload.
        self.tui_copy = os.path.join(self.state, "tui-copy.py")
        Path(self.tui_copy).write_text("x = 1\n", encoding="utf-8")
        self.backend = FakeBackend(
            self.self_path,
            windows=[
                _win("1", "Alpha Task", bell=True, proj=self.sub_a, sid="sid-1"),
                _win("2", "Beta Work", active=True, proj=self.sub_b, sid="sid-2"),
            ],
            projects=[
                _project(self.sub_a, newest_sid="sid-1", meta="2m ago · 3 sess"),
                _project(self.sub_b, newest_sid="sid-9", meta="1h ago · 2 sess"),
            ],
            tools=[
                ToolInfo(name="tool-one", label="First Tool"),
                ToolInfo(name="!", label="第 9 行:坏行示例", is_warning=True),
            ],
            sessions={
                self.sub_a: [
                    SessionInfo(action="WIN", sid="", dir=self.sub_a, win_index="1", title="Alpha Task",
                                meta="2m ago · 已打开 #1", is_open=True),
                    SessionInfo(action="RESUMEID", sid="sid-old", dir=self.sub_a, win_index="",
                                title="Old Session", meta="3h ago · 40K", is_open=False),
                ],
                self.sub_b: [],
            },
        )

    def make_app(self, mode="loop", **extra):
        extra.setdefault("tui_path", self.tui_copy)
        extra.setdefault("enable_socket", False)
        return ClaudeSelectApp(mode=mode, self_path=self.self_path, start_dir=self.root, backend=self.backend, **extra)


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


def _row_keys(app, list_id):
    lv = app.screen_stack[0].query_one(list_id, ActionListView)
    return [c.row_key for c in lv.children if isinstance(c, SelectableRow)]


def _row_texts(app, list_id):
    lv = app.screen_stack[0].query_one(list_id, ActionListView)
    return [" | ".join(str(s.content) for s in row.query(Static))
            for row in lv.children if isinstance(row, SelectableRow)]


def _text(app, selector):
    return str(app.screen_stack[0].query_one(selector, Static).content)


def _capture_notes(app):
    notes: list[tuple[str, str]] = []
    app.notify = lambda message, *, severity="information", **_: notes.append((str(message), severity))
    return notes


def _run(coro):
    return asyncio.run(coro)


async def _settle(app, pilot):
    """Wait until background actions and refreshes spawned by the last input have finished."""
    for _ in range(200):
        await pilot.pause()
        if not app._action_busy and not app._bg_tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("background work did not settle")


async def _http(sock_path, request: bytes) -> bytes:
    reader, writer = await asyncio.open_unix_connection(sock_path)
    try:
        writer.write(request)
        await writer.drain()
        return await asyncio.wait_for(reader.read(), 3)
    finally:
        writer.close()
        await writer.wait_closed()


# ── Contract: bindings and visible copy ──────────────────────────────────────


LEGACY_APP_BINDINGS = [
    ("ctrl+q", "noop", "", False, True),
    ("/", "focus_filter", "过滤", True, False),
    ("tab", "cycle_pane", "切栏", True, True),
    ("shift+tab", "cycle_pane_back", "", False, True),
    ("n", "new_session", "新开", True, False),
    ("m", "mkdir", "建目录", True, False),
    ("d", "open_direct", "直连", True, False),
    ("s", "open_shell", "独立 Shell", True, False),
    ("c", "compact_windows", "压紧序号", True, False),
    ("r", "refresh_all", "刷新", True, False),
    ("ctrl+r", "refresh_all", "", False, False),
    ("1", "jump_section('running')", "", False, False),
    ("2", "jump_section('recent')", "", False, False),
    ("3", "jump_section('dirs')", "", False, False),
    ("4", "jump_section('tools')", "", False, False),
    ("right", "expand_dir", "", False, False),
    ("l", "expand_dir", "", False, False),
    ("left", "collapse_or_parent", "", False, False),
    ("h", "collapse_or_parent", "", False, False),
    ("space", "toggle_expand_dir", "", False, False),
    ("backspace", "go_parent", "", False, False),
    ("~", "go_home", "", False, False),
    ("x", "close_or_remove", "", False, False),
    ("ctrl+x", "close_or_remove", "", False, False),
    ("escape", "unwind", "", False, False),
]


def test_bindings_match_legacy_keymap():
    got = [(b.key, b.action, b.description, b.show, b.priority) for b in ClaudeSelectApp.BINDINGS]
    assert got == LEGACY_APP_BINDINGS
    displays = {b.key: b.key_display for b in ClaudeSelectApp.BINDINGS if b.show}
    assert displays == {"/": "/", "tab": "Tab", "n": "n", "m": "m", "d": "d", "s": "s", "c": "c", "r": "r"}
    assert [(b.key, b.action) for b in ActionListView.BINDINGS] == [("j", "cursor_down"), ("k", "cursor_up")]
    assert [(b.key, b.action) for b in ConfirmModal.BINDINGS] == [("escape", "cancel"), ("n", "cancel"),
                                                                   ("y", "confirm")]
    assert [(b.key, b.action) for b in MkdirModal.BINDINGS] == [("escape", "cancel")]
    assert ("escape", "cancel") in [(b.key, b.action) for b in DirectModal.BINDINGS]
    assert ClaudeSelectApp.ENABLE_COMMAND_PALETTE is False
    assert (tui.NARROW_BREAKPOINT, HOT_RELOAD_EXIT_CODE, tui.REFRESH_DEBOUNCE_S) == (96, 75, 0.08)


def test_compose_labels_and_header_counts_match_legacy_copy(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            base = app.screen_stack[0]
            assert _text(app, "#brand") == "◆ claude-select"
            assert str(base.query_one("#btn-shell", Button).label) == ">_ Shell"
            assert base.query_one("#filter-input", Input).placeholder == "/ 搜索会话、项目、目录、工具…"
            assert [str(base.query_one(f"#tab-{t}", Button).label) for t in ("recent", "dirs", "tools")] == [
                "2 最近", "3 文件夹", "4 工具"]
            assert [_text(app, f"#{p}-hint") for p in ("running", "tools", "recent")] == [
                "Enter 切换 · x 关窗", "Enter 打开/切换 · x 关窗", "Enter 选会话 · n 新开 · d 直连"]
            dir_btns = [child.id for child in base.query_one("#dir-actions").children if isinstance(child, Button)]
            assert dir_btns == ["btn-mkdir", "btn-new", "btn-history", "btn-direct", "btn-home", "btn-root"]
            assert [str(base.query_one(f"#{b}", Button).label) for b in (
                "btn-mkdir", "btn-new", "btn-history", "btn-direct", "btn-home", "btn-root",
                "btn-back", "btn-sess-direct", "btn-sess-new")] == [
                "+ 目录", "+ 新开", "↻ 历史", "⚡ 直连", "~", "/", "← 返回", "⚡ 直连", "+ 在此新开"]
            assert "max-height: 44" not in tui.WORKBENCH_CSS
            assert _text(app, "#tools-title") == "工具"
            assert _text(app, "#dirs-title") == "文件夹"
            # Header and titles follow the snapshot: two windows, one ringing.
            assert _text(app, "#running-pill") == "● 2 运行中"
            assert "idle" not in base.query_one("#running-pill").classes
            assert _text(app, "#bell-pill") == "🔔 1 待处理"
            assert base.query_one("#bell-pill").styles.display == "block"
            tab_run = base.query_one("#tab-running", Button)
            assert str(tab_run.label) == "1 运行(2) 🔔1"
            assert "has-bell" in tab_run.classes
            assert _text(app, "#running-title") == "运行中会话 (2)"
            assert _text(app, "#recent-title") == "最近项目 (2)"
            assert _text(app, "#dirs-path") == short_path(bench.root)

            # No windows: idle pill, hidden bell pill, plain tab label.
            bench.backend.windows = []
            await app._refresh_all_async(check_reload=False)
            await pilot.pause()
            assert _text(app, "#running-pill") == "● 0 运行中"
            assert "idle" in base.query_one("#running-pill").classes
            assert base.query_one("#bell-pill").styles.display == "none"
            assert str(tab_run.label) == "1 运行(0)"
            assert "has-bell" not in tab_run.classes
            assert _row_keys(app, "#running-list") == ["empty:running"]

    _run(exercise())


def test_rows_render_legacy_text_keys_and_classes(bench):
    bench.backend.windows.append(_win("5", "tool-one", tool="tool-one"))
    twin = os.path.join(bench.root, "other", "alpha")
    os.makedirs(twin)
    bench.backend.projects.append(_project(twin, meta=""))
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            base = app.screen_stack[0]
            running = base.query_one("#running-list", ActionListView)
            rows = [c for c in running.children if isinstance(c, SelectableRow)]
            assert [set(r.classes) - {"-highlight", "-hovered"} for r in rows] == [
                {"win-row", "bell"}, {"win-row", "active-win"}, {"win-row"}]
            assert _row_texts(app, "#running-list") == [
                "🔔 #1 [UCP] Alpha Task | alpha · 待处理",
                "● #2 [UCP] Beta Work | beta · 当前",
                "◇ #5 tool-one | 工具",
            ]
            assert _row_texts(app, "#tools-list") == ["◇ First Tool | ● #5", "⚠ 第 9 行:坏行示例"]
            tools = [c for c in base.query_one("#tools-list").children if isinstance(c, SelectableRow)]
            assert [(r.row_kind, r.selectable) for r in tools] == [("TOOL", True), ("WARN", False)]
            # Duplicate basenames get the parent directory appended; open windows show client/mode + index.
            assert _row_texts(app, "#recent-list") == [
                f"★ alpha ({os.path.basename(bench.root)})  [●UCP #1] | 2m ago · 3 sess",
                "★ beta  [●UCP #2] | 1h ago · 2 sess",
                "★ alpha (other)",
            ]
            dir_texts = _row_texts(app, "#dir-list")
            assert dir_texts[0] == "↰ .. (上级)"
            assert "📁 [red]bracket-dir/" in dir_texts
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert _row_texts(app, "#sessions-list") == [
                "● #1 [UCP] Alpha Task | 已打开 · 2m ago · 已打开 #1",
                "○ [UCP] Old Session | 3h ago · 40K",
            ]
            assert _text(app, "#sessions-title") == "alpha · 选会话"

    _run(exercise())


# ── Layout, filter, navigation (legacy pilot cases) ──────────────────────────


def test_wide_narrow_and_live_resize(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            assert not app._is_narrow
            assert _row_keys(app, "#running-list") == ["win:1", "win:2"]
            assert _row_keys(app, "#tools-list") == ["tool:tool-one", "warn:第 9 行:坏行示例"]
            assert _row_keys(app, "#recent-list") == [f"proj:{bench.sub_a}", f"proj:{bench.sub_b}"]
            assert f"dir:{bench.sub_a}" in _row_keys(app, "#dir-list")
            assert app.query_one("#bell-pill").styles.display == "block"

            # Wide -> focus dirs -> shrink: the active tab follows dirs and keeps focus.
            await pilot.press("3")
            await pilot.pause()
            assert app.focused.id == "dir-list"
            await pilot.resize_terminal(63, 40)
            await pilot.pause()
            assert app._is_narrow
            assert app._active_tab == "dirs"
            assert app.focused.id == "dir-list"
            assert app.query_one("#tab-bar").styles.display == "block"
            assert app.query_one("#left-col").styles.display == "none"

            await pilot.press("1")
            await pilot.pause()
            assert app._active_tab == "running"
            assert app.query_one("#running-pane").styles.display == "block"
            assert app.query_one("#tools-pane").styles.display == "none"
            await pilot.click("#tab-tools")
            await pilot.pause()
            assert app._active_tab == "tools"
            assert app.query_one("#tools-pane").styles.display == "block"
            await pilot.press("tab")
            await pilot.pause()
            assert app._active_tab == "running"
            await pilot.press("shift+tab")
            await pilot.pause()
            assert app._active_tab == "tools"

            await pilot.resize_terminal(140, 40)
            await pilot.pause()
            assert not app._is_narrow
            assert app.query_one("#tab-bar").styles.display == "none"
            assert app.query_one("#left-col").styles.display == "block"
            assert app.query_one("#right-col").styles.display == "block"

            # Wide Tab cycles focus through the four visible lists.
            await pilot.press("1")
            order = []
            for _ in range(4):
                await pilot.press("tab")
                await pilot.pause()
                order.append(app.focused.id)
            assert order == ["tools-list", "recent-list", "dir-list", "running-list"]

    _run(exercise())


def test_filter_narrows_and_esc_clears_first(bench):
    app = bench.make_app(mode="once")

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("/")
            await pilot.press("B", "e", "t", "a")
            await pilot.pause()
            assert _row_keys(app, "#running-list") == ["win:2"]
            assert _row_keys(app, "#dir-list") == [f"dir:{bench.sub_b}"]
            assert _row_keys(app, "#tools-list") == ["empty:tools:filter"]
            await pilot.press("enter")  # jump to a list while keeping the filter
            await pilot.pause()
            assert app.focused.id != "filter-input"
            await pilot.press("escape")  # layer 2: clears the filter, does not exit
            await pilot.pause()
            assert not app._exit
            assert app.query_one("#filter-input").value == ""
            assert _row_keys(app, "#running-list") == ["win:1", "win:2"]
            # Down arrow in the filter input moves into the active list.
            await pilot.press("/")
            await pilot.press("down")
            await pilot.pause()
            assert isinstance(app.focused, ActionListView)
            await pilot.press("escape")  # layer 4 (once): exits 0
            await pilot.pause()
            assert app._exit
            assert app.return_code == 0

    _run(exercise())


def test_directory_nav_mkdir_and_rmdir_modals(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            lv = app.query_one("#dir-list", ActionListView)
            await pilot.press("3")
            await pilot.pause()
            keys = _row_keys(app, "#dir-list")
            lv.index = keys.index(f"dir:{bench.sub_a}")
            await pilot.press("enter")
            await pilot.pause()
            assert app.bdir == bench.sub_a
            assert f"dir:{os.path.join(bench.sub_a, 'nested')}" in _row_keys(app, "#dir-list")
            lv.index = 0  # ..
            await pilot.press("enter")
            await pilot.pause()
            assert app.bdir == bench.root

            # A bracketed directory name renders literally and can be entered.
            keys = _row_keys(app, "#dir-list")
            lv.index = keys.index(f"dir:{bench.sub_bracket}")
            await pilot.press("enter")
            await pilot.pause()
            assert app.bdir == bench.sub_bracket
            lv.index = 0
            await pilot.press("enter")
            await pilot.pause()
            assert app.bdir == bench.root

            # MkdirModal rejects empty, ., .., a/b; then accepts a valid name and highlights it.
            await pilot.press("m")
            await pilot.pause()
            assert isinstance(app.screen, MkdirModal)
            assert str(app.screen.query_one("#mkdir-parent", Static).content) == (
                f"位置：{short_path(bench.root)}")
            inp = app.screen.query_one("#mkdir-input")
            for bad in ("", ".", "..", "bad/name"):
                inp.value = bad
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, MkdirModal), f"accepted {bad!r}"
                assert "empty" not in app.screen.query_one("#mkdir-error").classes
            inp.value = "created-dir"
            await pilot.press("enter")
            await pilot.pause()
            assert not isinstance(app.screen, MkdirModal)
            created = os.path.join(bench.root, "created-dir")
            assert os.path.isdir(created)
            assert lv.selected_key() == f"dir:{created}"

            # Escape cancels the mkdir modal without creating anything.
            await pilot.press("m")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, MkdirModal)

            # Delete empty dir: default focus is Cancel, so Enter cancels; confirm removes it.
            lv.focus()
            keys = _row_keys(app, "#dir-list")
            lv.index = keys.index(f"dir:{bench.sub_empty}")
            await pilot.press("x")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert app.focused.id == "btn-cancel"
            await pilot.press("enter")
            await pilot.pause()
            assert os.path.isdir(bench.sub_empty)
            await pilot.press("x")
            await pilot.pause()
            await pilot.click("#btn-confirm")
            await pilot.pause()
            assert not os.path.exists(bench.sub_empty)

            # A non-empty dir is refused and its contents stay intact.
            lv.focus()
            keys = _row_keys(app, "#dir-list")
            lv.index = keys.index(f"dir:{bench.sub_full}")
            await pilot.press("x")
            await pilot.pause()
            await pilot.click("#btn-confirm")
            await pilot.pause()
            assert os.path.exists(os.path.join(bench.sub_full, "keep.txt"))

            # The parent entry cannot be removed.
            lv.index = 0
            await pilot.press("x")
            await pilot.pause()
            assert not isinstance(app.screen, ConfirmModal)

    _run(exercise())


def test_sessions_subview_and_esc_unwind(bench):
    app = bench.make_app(mode="loop")

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert app._sessions_dir == bench.sub_a
            assert app.query_one("#left-col").styles.display == "block"
            assert app.query_one("#sessions-view").styles.display == "block"
            assert app.query_one("#browse-view").styles.display == "none"
            assert _row_keys(app, "#sessions-list") == ["sess:win:1", "sess:id:sid-old"]

            # Modal from sessions -> Esc closes modal -> Esc leaves sessions -> Esc detaches.
            await pilot.press("x")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert app.screen.title_text == "关闭会话窗口？"
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, ConfirmModal)
            assert app._sessions_dir == bench.sub_a
            await pilot.press("escape")
            await pilot.pause()
            assert app._sessions_dir is None
            assert app.query_one("#browse-view").styles.display == "block"
            assert app.focused.id == "recent-list"
            assert bench.backend.calls == []
            await pilot.press("escape")  # top level in loop mode: detach, do not exit
            await pilot.pause()
            assert not app._exit
            assert bench.backend.calls == [("detach",)]

            # Resume a closed session from the sessions picker.
            await pilot.press("2")
            await pilot.press("enter")
            await pilot.pause()
            slv = app.query_one("#sessions-list", ActionListView)
            slv.index = 1
            await pilot.press("enter")
            await pilot.pause()
            assert ("resume", "sid-old", bench.sub_a) in bench.backend.calls
            assert app._sessions_dir is None  # actions close the sessions subview

            # A project without sessions shows the empty state; Back returns to the folder list.
            await pilot.press("3")
            await pilot.pause()
            await pilot.click("#btn-history")
            await pilot.pause()
            assert app._sessions_dir == bench.root
            assert _row_keys(app, "#sessions-list") == ["empty:sess"]
            await pilot.click("#btn-back")
            await pilot.pause()
            assert app._sessions_dir is None
            assert app.focused.id == "dir-list"

    _run(exercise())


def test_jump_section_and_session_new_button(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            # Wide: running/tools stay beside the subview, so 1 keeps it open; 3 closes it.
            await pilot.press("1")
            await pilot.pause()
            assert app._sessions_dir == bench.sub_a
            assert app.focused.id == "running-list"
            await pilot.press("3")
            await pilot.pause()
            assert app._sessions_dir is None
            assert app.focused.id == "dir-list"
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.click("#btn-sess-new")
            await pilot.pause()
            assert bench.backend.calls[-1] == ("new", bench.sub_a)
            assert app._sessions_dir is None

    _run(exercise())


def test_footer_has_no_destructive_or_quit_slots(bench):
    forbidden_actions = {"quit", "app.quit", "close_or_remove", "unwind", "suspend", "help_quit"}
    forbidden_keys = {"ctrl+q", "ctrl+c", "ctrl+x", "x", "escape", "delete"}
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            for state, step in (
                ("running", lambda: pilot.press("1")),
                ("filter", lambda: pilot.press("/")),
                ("dirs", lambda: pilot.press("escape", "3")),
                ("narrow", lambda: pilot.resize_terminal(63, 40)),
            ):
                await step()
                await pilot.pause()
                keys = list(app.query(FooterKey))
                assert keys, f"{state}: footer rendered no keys"
                for fk in keys:
                    assert fk.action not in forbidden_actions, f"{state}: bad footer action {fk.action}"
                    assert fk.key not in forbidden_keys, f"{state}: bad footer key {fk.key}"
            await pilot.press("ctrl+q")  # must not quit the persistent menu
            await pilot.pause()
            assert not app._exit

    _run(exercise())


def test_stale_refresh_generation_guard(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            gate = threading.Event()
            bench.backend.windows = [_win("1", "Stale Window")]
            bench.backend.stall = gate
            bench.backend.entered.clear()
            slow = asyncio.create_task(app._refresh_all_async(check_reload=False))
            await asyncio.to_thread(bench.backend.entered.wait, 5)
            assert bench.backend.entered.is_set()

            bench.backend.stall = None
            bench.backend.windows = [_win("9", "Fresh Window")]
            await app._refresh_all_async(check_reload=False)
            assert _row_keys(app, "#running-list") == ["win:9"]

            gate.set()
            await slow
            await pilot.pause()
            assert _row_keys(app, "#running-list") == ["win:9"]
            assert app._windows[0].title == "Fresh Window"

    _run(exercise())


def test_hot_reload_checks_syntax_and_writes_dir_file(bench):
    dir_file = os.path.join(bench.state, "saved-dir")
    app = bench.make_app(dir_file=dir_file)

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.bdir = bench.sub_a
            st = os.stat(bench.self_path)
            # Launcher changed but broken -> refuse reload.
            Path(bench.self_path).write_text("if (:\n", encoding="utf-8")
            os.utime(bench.self_path, (st.st_mtime + 10, st.st_mtime + 10))
            await app._maybe_hot_reload()
            assert not app._exit

            # Launcher fixed, watched TUI source broken -> still refuse.
            Path(bench.self_path).write_text("print('ok')\n", encoding="utf-8")
            os.utime(bench.self_path, (st.st_mtime + 20, st.st_mtime + 20))
            Path(bench.tui_copy).write_text("def broken(:\n", encoding="utf-8")
            await app._maybe_hot_reload()
            assert not app._exit

            # Everything parses -> exit with the hot-reload code and persist the browse dir.
            Path(bench.tui_copy).write_text("x = 2\n", encoding="utf-8")
            await app._maybe_hot_reload()
            assert app._exit
            assert app.return_code == HOT_RELOAD_EXIT_CODE
            assert Path(dir_file).read_text(encoding="utf-8").strip() == bench.sub_a
            assert stat.S_IMODE(os.stat(dir_file).st_mode) == 0o600
            assert sorted(os.listdir(bench.state)) == ["launcher.py", "saved-dir", "tui-copy.py"]

    _run(exercise())


def test_hot_reload_is_deferred_while_a_modal_is_open(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            st = os.stat(bench.tui_copy)
            os.utime(bench.tui_copy, (st.st_mtime + 30, st.st_mtime + 30))
            await app._maybe_hot_reload()
            assert not app._exit
            await pilot.press("escape")
            await pilot.pause()
            await app._maybe_hot_reload()
            assert app.return_code == HOT_RELOAD_EXIT_CODE

    _run(exercise())


def test_wheel_scroll_moves_selection_highlight_and_handles_offscreen_x(bench):
    for i in range(20):
        os.makedirs(os.path.join(bench.root, f"dir-{i:02d}"), exist_ok=True)
    # Narrow mobile-like viewport: web terminals send SGR wheel events at x=40 even below 40 columns.
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(36, 18)) as pilot:
            await pilot.pause()
            await pilot.press("3")
            await pilot.pause()
            lv = app.query_one("#dir-list", ActionListView)
            assert len(lv._nodes) > 15
            assert lv.index == 0

            for _ in range(4):
                app.screen._forward_event(MouseScrollDown(None, 5, 10, 0, 0, 0, False, False, False))
            await pilot.pause()
            assert lv.index == 4

            # Off-screen x (40 on 36 columns) and the header row still route to the active list.
            app.screen._forward_event(MouseScrollDown(None, 40, 12, 0, 0, 0, False, False, False))
            app.screen._forward_event(MouseScrollDown(None, 5, 0, 0, 0, 0, False, False, False))
            await pilot.pause()
            assert lv.index == 6

            for _ in range(10):
                app.screen._forward_event(MouseScrollDown(None, 5, 10, 0, 0, 0, False, False, False))
            await pilot.pause()
            assert lv.index == 16
            assert lv.scroll_y > 0, "viewport must scroll along with the moving highlight"

            for _ in range(30):
                app.screen._forward_event(MouseScrollUp(None, 40, 12, 0, 0, 0, False, False, False))
            await pilot.pause()
            assert lv.index == 0
            assert lv.scroll_y == 0

            # A short list that does not overflow still steps its selection.
            await pilot.press("1")
            await pilot.pause()
            rlv = app.query_one("#running-list", ActionListView)
            assert rlv.index == 0
            app.screen._forward_event(MouseScrollDown(None, 40, 12, 0, 0, 0, False, False, False))
            await pilot.pause()
            assert rlv.index == 1

            # Ctrl+wheel is left alone.
            app.screen._forward_event(MouseScrollUp(None, 5, 10, 0, 0, 0, False, False, True))
            await pilot.pause()
            assert rlv.index == 1

            # While a modal is open, wheel events must not move the list behind it.
            await pilot.press("x")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            app.screen._forward_event(MouseScrollUp(None, 5, 10, 0, 0, 0, False, False, False))
            await pilot.pause()
            assert rlv.index == 1
            await pilot.press("escape")
            await pilot.pause()

    _run(exercise())


def test_tool_windows_managed_in_both_running_and_tools_panes(bench):
    bench.backend.windows.append(_win("5", "tool-one", tool="tool-one"))
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            tlv = app.query_one("#tools-list", ActionListView)
            tool_row = next(r for r in tlv._nodes if isinstance(r, SelectableRow) and r.row_key == "tool:tool-one")
            assert tool_row.payload.open_win == "5"

            await pilot.press("4")
            await pilot.pause()
            assert app.focused.id == "tools-list"
            await pilot.press("x")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert "关闭工具窗口" in app.screen.title_text
            await pilot.press("y")
            await pilot.pause()
            assert ("killwin", "5") in bench.backend.calls
            assert "win:5" not in _row_keys(app, "#running-list")

            # x on a stopped tool is a no-op; Enter opens it.
            await pilot.press("x")
            await pilot.pause()
            assert not isinstance(app.screen, ConfirmModal)
            await pilot.press("enter")
            await pilot.pause()
            assert ("tool", "tool-one") in bench.backend.calls

    _run(exercise())


def test_shell_button_and_shortcut_open_shell(bench):
    app = bench.make_app(mode="once")

    async def first():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.click("#btn-shell")
            await pilot.pause()

    _run(first())
    assert app.return_code == 0
    assert ("shell",) in bench.backend.calls

    bench.backend.calls.clear()
    app2 = bench.make_app(mode="loop")

    async def second():
        async with app2.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("/")
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            assert app2.query_one("#filter-input", Input).value == "s"
            assert ("shell",) not in bench.backend.calls
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            assert ("shell",) in bench.backend.calls

    _run(second())


def test_compact_windows_button_and_hotkey_only_appear_on_gaps_and_stay_open(bench):
    # Sequential indices (1, 2): #btn-compact stays hidden and pressing `c` notifies noop.
    app_seq = bench.make_app(mode="once")
    notes_seq = _capture_notes(app_seq)

    async def run_seq():
        async with app_seq.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            assert app_seq.query_one("#btn-compact", Button).has_class("hidden")
            await pilot.press("c")
            await pilot.pause()
            assert ("compact",) not in bench.backend.calls
            assert any("连续" in msg for msg, _ in notes_seq)

    _run(run_seq())

    # Gap in indices (1, 4): #btn-compact is visible; clicking compacts to (1, 2) without closing popup.
    bench.backend.windows = [replace(bench.backend.windows[0], index="1"), replace(bench.backend.windows[1], index="4")]
    app_gap = bench.make_app(mode="once")
    notes_gap = _capture_notes(app_gap)

    async def run_gap():
        async with app_gap.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            btn = app_gap.query_one("#btn-compact", Button)
            assert not btn.has_class("hidden")
            await pilot.click("#btn-compact")
            await pilot.pause()
            assert ("compact",) in bench.backend.calls
            assert [w.index for w in bench.backend.windows] == ["1", "2"]
            assert btn.has_class("hidden")
            assert any("已压紧" in msg for msg, _ in notes_gap)
            assert not app_gap._exit

    _run(run_gap())


# ── Activation, actions, and focus resolution ───────────────────────────────


def test_keyboard_motion_enter_activation_and_failure_notice(bench):
    app = bench.make_app()
    notes = _capture_notes(app)
    bench.backend.fail["win"] = "no such window"

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            lv = app.query_one("#running-list", ActionListView)
            assert app.focused is lv
            await pilot.press("j")
            await pilot.pause()
            assert lv.index == 1
            await pilot.press("k")
            await pilot.pause()
            assert lv.index == 0
            await pilot.press("enter")
            await pilot.pause()
            assert bench.backend.calls == [("win", "1")]
            assert ("切换窗口失败：no such window", "error") in notes
            assert not app._exit

    _run(exercise())


def test_mouse_first_click_highlights_second_click_activates(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            rlv = app.query_one("#recent-list", ActionListView)
            rows = [c for c in rlv.children if isinstance(c, SelectableRow)]
            assert app.focused.id == "running-list"
            await pilot.click(rows[1])
            await pilot.pause()
            assert app.focused is rlv
            assert rlv.index == 1
            assert app._sessions_dir is None, "a first click must not activate"
            await asyncio.sleep(0.6)  # outside the double-click window: focused + highlighted activates
            await pilot.click(rows[1])
            await pilot.pause()
            assert app._sessions_dir == bench.sub_b

            # Double click on an unhighlighted row of another list activates it.
            dlv = app.query_one("#running-list", ActionListView)
            win_rows = [c for c in dlv.children if isinstance(c, SelectableRow)]
            await pilot.click(win_rows[1])
            await pilot.click(win_rows[1])
            await pilot.pause()
            assert ("win", "2") in bench.backend.calls

    _run(exercise())


def test_new_session_targets_the_most_specific_directory(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            calls = bench.backend.calls
            await pilot.press("2")  # recent project row
            await pilot.pause()
            await pilot.press("j")
            await pilot.pause()
            await pilot.press("n")
            await _settle(app, pilot)
            assert calls[-1] == ("new", bench.sub_b)
            await pilot.press("1")  # running window with a project
            await pilot.pause()
            await pilot.press("n")
            await _settle(app, pilot)
            assert calls[-1] == ("new", bench.sub_a)
            await pilot.press("3")  # folder list -> current browse dir
            await pilot.pause()
            await pilot.press("n")
            await _settle(app, pilot)
            assert calls[-1] == ("new", bench.root)
            await pilot.press("2")  # sessions subview of the highlighted project -> its directory
            await pilot.pause()
            await pilot.press("enter")
            await _settle(app, pilot)
            assert app._sessions_dir == bench.sub_b
            await pilot.press("n")
            await _settle(app, pilot)
            assert calls[-1] == ("new", bench.sub_b)
            assert app._sessions_dir is None
            await pilot.click("#btn-new")
            await _settle(app, pilot)
            assert calls[-1] == ("new", bench.root)
            # Action keys typed into the filter only filter.
            await pilot.press("/", "n")
            await pilot.pause()
            assert calls[-1] == ("new", bench.root)
            assert app.query_one("#filter-input", Input).value == "n"

    _run(exercise())


def test_once_mode_action_exits_zero_and_persists_browse_dir(bench):
    dir_file = os.path.join(bench.state, "picked-dir")
    app = bench.make_app(mode="once", dir_file=dir_file)

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("3")
            lv = app.query_one("#dir-list", ActionListView)
            lv.index = _row_keys(app, "#dir-list").index(f"dir:{bench.sub_a}")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("1")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()

    _run(exercise())
    assert app.return_code == 0
    assert bench.backend.calls == [("win", "1")]
    assert Path(dir_file).read_text(encoding="utf-8") == bench.sub_a + "\n"
    assert bench.sub_a in bench.backend.saved_dirs


def test_inline_folder_tree_expand_collapse_and_top_level_nav(bench):
    nested = os.path.join(bench.sub_a, "nested")
    deep = os.path.join(nested, "deep")
    os.mkdir(deep)
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(160, 60)) as pilot:
            await pilot.pause()
            # Tall viewport: #frame expands vertically beyond the old 44-row cap.
            frame = app.screen_stack[0].query_one("#frame")
            assert frame.size.height > 44

            await pilot.press("3")
            await pilot.pause()
            lv = app.query_one("#dir-list", ActionListView)
            keys = _row_keys(app, "#dir-list")
            assert f"dir:{nested}" not in keys
            lv.index = keys.index(f"dir:{bench.sub_a}")
            assert "▸ 📁 alpha/" in _row_texts(app, "#dir-list")

            # Right expands alpha inline without leaving bench.root.
            await pilot.press("right")
            await _settle(app, pilot)
            assert app.bdir == bench.root
            assert "▾ 📁 alpha/" in _row_texts(app, "#dir-list")
            keys = _row_keys(app, "#dir-list")
            assert f"dir:{nested}" in keys
            assert lv.selected_key() == f"dir:{bench.sub_a}"

            # Pressing right again steps into the first child (nested), and space expands nested too.
            await pilot.press("right")
            await pilot.pause()
            assert lv.selected_key() == f"dir:{nested}"
            await pilot.press("space")
            await _settle(app, pilot)
            keys = _row_keys(app, "#dir-list")
            assert f"dir:{deep}" in keys

            # Pressing n on a highlighted nested folder targets that nested folder directly.
            await pilot.press("n")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("new", nested)

            # Left collapses nested, then second Left jumps focus to parent alpha, then third Left collapses alpha.
            await pilot.press("left")
            await _settle(app, pilot)
            assert f"dir:{deep}" not in _row_keys(app, "#dir-list")
            assert lv.selected_key() == f"dir:{nested}"
            await pilot.press("left")
            await pilot.pause()
            assert lv.selected_key() == f"dir:{bench.sub_a}"
            await pilot.press("left")
            await _settle(app, pilot)
            assert f"dir:{nested}" not in _row_keys(app, "#dir-list")

            # Enter enters alpha and persists browse dir; Backspace returns to bench.root; / jumps to root.
            await pilot.press("enter")
            await _settle(app, pilot)
            assert app.bdir == bench.sub_a
            assert bench.backend.saved_dirs[-1] == bench.sub_a
            await pilot.press("backspace")
            await _settle(app, pilot)
            assert app.bdir == bench.root
            await pilot.click("#btn-root")
            await _settle(app, pilot)
            assert app.bdir == "/"

    _run(exercise())


def test_direct_subscription_modal_sessions_resume_and_tools_entries(bench):
    bench.backend.tools.extend([
        ToolInfo(name="direct-claude", label="Claude Code（直连订阅）", direct_agent="claude"),
        ToolInfo(name="direct-codex", label="Codex（直连新对话）", direct_agent="codex"),
        ToolInfo(name="direct-codex-resume", label="Codex（直连选历史 --all）", direct_agent="codex", direct_sid=RESUME_PICKER),
        ToolInfo(name="direct-agy", label="AGY（直连新对话）", direct_agent="agy"),
        ToolInfo(name="direct-agy-continue", label="AGY（直连续上次 -c）", direct_agent="agy", direct_sid=CONTINUE_LAST),
    ])
    bench.backend.direct_sessions = [
        DirectSessionInfo(
            agent="agy", sid="agy-conv-1", title="AGY Existing Work", cwd=bench.root,
            updated_at=200.0, meta="1h ago · 42 步", is_cwd_match=True,
        ),
        DirectSessionInfo(
            agent="codex", sid="codex-old-1", title="Old Folder Codex", cwd="/old/repo",
            updated_at=100.0, meta="2d ago · repo", is_cwd_match=False,
        ),
    ]
    bench.backend.sessions[bench.sub_a].append(
        SessionInfo(
            action="DIRECT", sid="agy-in-suba", dir=bench.sub_a, win_index="",
            title="AGY In SubA", meta="30m ago · 10 步", is_open=False, provider="agy",
        )
    )
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            # Pressing d on Running window #1 passes its proj + sid so Claude direct can resume it.
            await pilot.press("1")
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, DirectModal)
            assert "恢复此会话" in str(app.screen.query_one("#btn-direct-claude", Button).label)
            await pilot.press("enter")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "claude", bench.sub_a, "sid-1")

            # In sessions subview, highlighting historical sid-old and clicking #btn-sess-direct resumes directly.
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await _settle(app, pilot)
            slv = app.query_one("#sessions-list", ActionListView)
            slv.index = 1
            await pilot.click("#btn-sess-direct")
            await pilot.pause()
            assert isinstance(app.screen, DirectModal)
            await pilot.press("1")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "claude", bench.sub_a, "sid-old")

            # Activating an AGY direct session row inside Sessions subview resumes it via open_direct.
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await _settle(app, pilot)
            slv = app.query_one("#sessions-list", ActionListView)
            slv.index = 2
            await pilot.press("enter")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "agy", bench.sub_a, "agy-in-suba")

            # Clicking #btn-direct in dirs pane: 4 continues AGY, 5 opens Codex --all, and history list picks exact sid.
            await pilot.click("#btn-direct")
            await pilot.pause()
            assert isinstance(app.screen, DirectModal)
            await pilot.press("4")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "agy", bench.root, CONTINUE_LAST)

            await pilot.click("#btn-direct")
            await pilot.pause()
            await pilot.press("5")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "codex", bench.root, RESUME_PICKER)

            await pilot.click("#btn-direct")
            await pilot.pause()
            dlv = app.screen.query_one("#direct-sessions-list", ActionListView)
            dlv.focus()
            dlv.index = 1
            await pilot.press("enter")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "codex", bench.root, "codex-old-1")

            # Activating direct-agy-continue from the left Tools pane launches AGY --continue in current bdir.
            await pilot.press("4")
            await pilot.pause()
            tlv = app.query_one("#tools-list", ActionListView)
            tlv.index = _row_keys(app, "#tools-list").index("tool:direct-agy-continue")
            await pilot.press("enter")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "agy", bench.root, CONTINUE_LAST)

    _run(exercise())


def test_client_and_dual_claude_modes_in_running_recent_and_sessions(bench):
    codex_only = os.path.join(bench.root, "codex-only")
    os.makedirs(codex_only)
    bench.backend.windows = [
        _win("1", "Gateway Work", proj=bench.sub_a, sid="sid-gw", active=True),
        _win("3", "Direct Claude Work", proj=bench.sub_a, sid="sid-dc", tool="direct-claude"),
        _win("4", "AGY Work", proj=bench.sub_a, tool="direct-agy"),
        _win("5", "Codex Work", proj=bench.sub_b, tool="direct-codex"),
        _win("6", "gemini", tool="gemini"),
    ]
    bench.backend.projects = [
        ProjectInfo(cwd=bench.sub_a, meta="2m ago · 5 sess", newest_sid="sid-gw",
                    clients=("claude-gw", "claude-direct", "agy")),
        ProjectInfo(cwd=bench.sub_b, meta="1h ago · 3 sess", newest_sid="sid-2",
                    clients=("claude-gw", "codex")),
        ProjectInfo(cwd=codex_only, meta="2d ago · 1 sess", newest_sid="", clients=("codex",)),
    ]
    bench.backend.sessions[bench.sub_a] = [
        SessionInfo(action="WIN", sid="sid-gw", dir=bench.sub_a, win_index="1", title="Gateway Work",
                    meta="1m ago · 已打开 #1", is_open=True, provider="claude", mode="claude-gw"),
        SessionInfo(action="WIN", sid="sid-dc", dir=bench.sub_a, win_index="3", title="Direct Claude Work",
                    meta="2m ago · 已打开 #3", is_open=True, provider="claude", mode="claude-direct"),
        SessionInfo(action="RESUMEID", sid="sid-dc-hist", dir=bench.sub_a, win_index="", title="Past Direct Claude",
                    meta="1h ago · 20K", is_open=False, provider="claude", mode="claude-direct"),
        SessionInfo(action="RESUMEID", sid="sid-gw-hist", dir=bench.sub_a, win_index="", title="Past Gateway Claude",
                    meta="2h ago · 30K", is_open=False, provider="claude", mode="claude-gw"),
        SessionInfo(action="DIRECT", sid="agy-1", dir=bench.sub_a, win_index="", title="AGY Hist",
                    meta="3h ago · 10 步", is_open=False, provider="agy", mode="agy"),
    ]
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(160, 50)) as pilot:
            await pilot.pause()
            # Running pane clearly distinguishes gateway Claude, direct Claude, AGY, Codex, and tools.
            assert _row_texts(app, "#running-list") == [
                "● #1 [UCP] Gateway Work | alpha · 当前",
                "⚡ #3 [直连] Direct Claude Work | alpha",
                "⚡ #4 [AGY] AGY Work | alpha",
                "⚡ #5 [Codex] Codex Work | beta",
                "◇ #6 gemini | 工具",
            ]
            # Recent projects show every client badge and per-mode open window index.
            assert _row_texts(app, "#recent-list") == [
                "★ alpha  [●UCP #1] [⚡直连 #3] [⚡AGY #4] | 2m ago · 5 sess",
                "★ beta  [UCP] [⚡Codex #5] | 1h ago · 3 sess",
                "★ codex-only  [Codex] | 2d ago · 1 sess",
            ]
            # Filtering by client/mode narrows both running windows and recent projects.
            await pilot.press("/")
            await pilot.press("直", "连")
            await pilot.pause()
            assert _row_keys(app, "#running-list") == ["win:3"]
            assert _row_keys(app, "#recent-list") == [f"proj:{bench.sub_a}"]
            await pilot.press("escape")
            await pilot.pause()

            # Sessions subview shows live/historical modes and resumes claude-direct via open_direct.
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await _settle(app, pilot)
            assert _row_texts(app, "#sessions-list") == [
                "● #1 [UCP] Gateway Work | 已打开 · 1m ago · 已打开 #1",
                "⚡ #3 [直连] Direct Claude Work | 已打开 · 2m ago · 已打开 #3",
                "⚡ [直连] Past Direct Claude | 1h ago · 20K",
                "○ [UCP] Past Gateway Claude | 2h ago · 30K",
                "⚡ [AGY] AGY Hist | 3h ago · 10 步",
            ]
            slv = app.query_one("#sessions-list", ActionListView)
            slv.index = 2  # Past Direct Claude -> resumes in direct mode
            await pilot.press("enter")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("direct", "claude", bench.sub_a, "sid-dc-hist")

            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await _settle(app, pilot)
            slv = app.query_one("#sessions-list", ActionListView)
            slv.index = 3  # Past Gateway Claude -> resumes in gateway mode
            await pilot.press("enter")
            await _settle(app, pilot)
            assert bench.backend.calls[-1] == ("resume", "sid-gw-hist", bench.sub_a)

    _run(exercise())


# ── Refresh socket and debounce ──────────────────────────────────────────────


@pytest.fixture
def sock_base():
    base = tempfile.mkdtemp(prefix="cst-", dir="/tmp")  # short path: AF_UNIX paths are capped at 104 bytes
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_refresh_socket_post_triggers_get_reports_ui_and_cleans_up(sock_base):
    hits: list[int] = []
    errors: list[Exception] = []

    async def exercise():
        srv = RefreshSocketServer(on_trigger=lambda: hits.append(1), sock_base_dir=sock_base)
        path = await srv.start()
        try:
            assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
            body = b"trigger(f12)"
            reply = await _http(path, b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n%s"
                                % (len(body), body))
            assert reply.startswith(b"HTTP/1.1 200 OK\r\n") and reply.endswith(b"\r\n\r\nok\n")
            assert hits == [1]
            reply = await _http(path, b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert b'"ui":"textual"' in reply and b"application/json" in reply
            assert hits == [1], "GET must not trigger a refresh"
            # Unframed bytes from a half-written client still count as a trigger.
            await _http(path, b"trigger(f12)")
            assert hits == [1, 1]
        finally:
            await srv.stop()
        assert not os.path.exists(os.path.dirname(path)), "socket dir not removed"
        assert srv.sock_path is None

        def boom():
            raise RuntimeError("app is gone")

        failing = RefreshSocketServer(on_trigger=boom, sock_base_dir=sock_base, on_error=errors.append)
        path = await failing.start()
        try:
            reply = await _http(path, b"POST / HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
            assert reply.startswith(b"HTTP/1.1 500")
        finally:
            await failing.stop()
        failing.cleanup_files()  # idempotent

    _run(exercise())
    assert [str(e) for e in errors] == ["app is gone"]
    assert os.listdir(sock_base) == []


def test_loop_mode_publishes_socket_hook_refreshes_and_unmount_unpublishes(bench, sock_base, monkeypatch):
    monkeypatch.setenv(tui_refresh.SOCK_DIR_ENV, sock_base)
    app = bench.make_app(mode="loop", enable_socket=True)

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            published = [c for c in bench.backend.calls if c[0] == "publish"]
            assert len(published) == 1
            sock = published[0][1]
            assert os.path.dirname(os.path.dirname(sock)) == sock_base
            assert stat.S_ISSOCK(os.stat(sock).st_mode)
            bench.backend.windows.append(_win("7", "Hooked Window"))
            before = bench.backend.list_windows_calls
            reply = await _http(sock, b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 12\r\n\r\ntrigger(f12)")
            assert b"200 OK" in reply
            await pilot.pause(0.4)
            assert "win:7" in _row_keys(app, "#running-list")
            assert bench.backend.list_windows_calls == before + 1
            return sock

    sock = _run(exercise())
    assert bench.backend.calls[-1] == ("unpublish",)
    assert not os.path.exists(os.path.dirname(sock))


def test_once_mode_never_publishes_a_refresh_socket(bench, sock_base, monkeypatch):
    monkeypatch.setenv(tui_refresh.SOCK_DIR_ENV, sock_base)
    app = bench.make_app(mode="once", enable_socket=None)

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()

    _run(exercise())
    assert not [c for c in bench.backend.calls if c[0] in ("publish", "unpublish")]
    assert os.listdir(sock_base) == []


def test_trigger_burst_is_debounced_into_one_refresh(bench):
    app = bench.make_app()

    async def exercise():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            before = bench.backend.list_windows_calls
            for _ in range(5):
                app.schedule_debounced_refresh()
            await pilot.pause(0.4)
            assert bench.backend.list_windows_calls == before + 1
            await pilot.press("r")
            await pilot.pause(0.2)
            assert bench.backend.list_windows_calls == before + 2

    _run(exercise())


_REAL_TERMINAL_DRIVER = """
import fcntl, json, os, pty, struct, sys, termios, threading
from pathlib import Path

paths, tests_dir, work, result = sys.argv[1].split(os.pathsep), sys.argv[2], sys.argv[3], sys.argv[4]
master, slave = pty.openpty()
fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
for fd in (0, 1, 2):
    os.dup2(slave, fd)


def drain():
    while True:
        try:
            if not os.read(master, 65536):
                return
        except OSError:
            return


threading.Thread(target=drain, daemon=True).start()
sys.path[:0] = [*paths, tests_dir]
os.environ["CS_TUI_SOCK_DIR"] = work
os.environ["TERM"] = "xterm-256color"
import test_tui_parity as T

tree = Path(work) / "tree"
tree.mkdir()
bench = T.Bench(tree)
app = bench.make_app(mode="loop", enable_socket=True, dir_file=os.path.join(work, "dir-out"))
app.run()
app.cleanup_sync_fallback()
Path(result).write_text(json.dumps({"rc": app.return_code, "calls": bench.backend.calls, "bdir": app.bdir}))
sys.exit(app.return_code)
"""


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_signal_in_a_real_terminal_exits_with_signal_code_and_cleans_up(tmp_path, sock_base, sig):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    driver = scripts / "drive_real_terminal.py"
    driver.write_text(_REAL_TERMINAL_DRIVER, encoding="utf-8")
    result = tmp_path / "result.json"
    paths = os.pathsep.join(str(Path(m.__file__).resolve().parents[1]) for m in (tui, sys.modules["mpcore"]))
    proc = ManagedProcess([sys.executable, "-I", str(driver), paths, str(Path(__file__).parent), sock_base, str(result)])
    proc.start()
    try:
        deadline = time.monotonic() + 20
        while not any(Path(sock_base).glob("cs.*/f.sock")):
            assert proc.is_running() and time.monotonic() < deadline, "workbench never published its socket"
            time.sleep(0.05)
        time.sleep(0.3)
        os.kill(proc.pid, sig)
        code = proc.wait(timeout=15)
    finally:
        if proc.is_running():
            proc.terminate_group(grace_seconds=1)
    assert code == 128 + int(sig)
    outcome = json.loads(result.read_text(encoding="utf-8"))
    assert outcome["rc"] == code
    assert [c[0] for c in outcome["calls"]] == ["publish", "unpublish"]
    assert not list(Path(sock_base).glob("cs.*")), "signal exit must remove the refresh socket directory"
    assert Path(sock_base, "dir-out").read_text(encoding="utf-8") == outcome["bdir"] + "\n"


# ── Entry point ──────────────────────────────────────────────────────────────


def test_run_tui_parses_launcher_argv_and_scopes_socket_env(bench, monkeypatch):
    seen: dict[str, object] = {}

    class StubBackend:
        def __init__(self, **kwargs):
            seen["backend"] = kwargs

    def fake_run(self):
        seen.update(mode=self.mode, bdir=self.bdir, columns=os.environ.get("COLUMNS"),
                    sock=os.environ.get(tui.SOCKET_PATH_ENV), watched=self.tui_path)

    monkeypatch.setattr(tui, "Backend", StubBackend)
    monkeypatch.setattr(ClaudeSelectApp, "run", fake_run)
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.delenv(tui.SOCKET_PATH_ENV, raising=False)
    dir_file = os.path.join(bench.state, "dir-out")
    rc = run_tui(
        ["--mode", "once", "--self", bench.self_path, "--dir", bench.sub_a, "--tmux-bin", "/opt/tmux",
         "--tmux-sock", "isolated", "--session", "work", "--script-mtime", "0", "--dir-file", dir_file],
        socket_path="/tmp/isolated-tmux.sock",
    )
    assert rc == 0
    assert seen["backend"] == {"self_path": bench.self_path, "tmux_bin": "/opt/tmux", "tmux_sock": "isolated",
                               "session": "work"}
    assert seen["mode"] == "once" and seen["bdir"] == bench.sub_a
    assert seen["columns"] is None
    assert seen["sock"] == "/tmp/isolated-tmux.sock"
    assert seen["watched"] == os.path.abspath(tui.__file__)
    assert tui.SOCKET_PATH_ENV not in os.environ
    assert Path(dir_file).read_text(encoding="utf-8") == bench.sub_a + "\n"  # sync cleanup fallback


@pytest.mark.parametrize("stdin_state", ["pipe-eof", "closed", "pty-hangup"])
def test_run_tui_rejects_missing_interactive_input(monkeypatch, capsys, stdin_state):
    if stdin_state == "pty-hangup":
        writer, reader = pty.openpty()
    else:
        reader, writer = os.pipe()
    os.close(writer)
    with os.fdopen(reader) as stream:
        if stdin_state == "closed":
            stream.close()
        monkeypatch.setattr(sys, "stdin", stream)
        monkeypatch.setattr(tui, "ClaudeSelectApp", lambda **kw: pytest.fail("must not start Textual"))

        assert run_tui(["--mode", "loop", "--self", "/bin/true"]) == 1
    assert "interactive loop requires an open terminal" in capsys.readouterr().err


def test_run_tui_rejects_bad_argv_with_usage_code(capsys):
    assert run_tui(["--mode", "bogus", "--self", "/bin/true"]) == 2
    assert run_tui(["--dir", "/tmp"]) == 2
    assert "usage: claude-select-tui" in capsys.readouterr().err


# ── Static audits ────────────────────────────────────────────────────────────


def _registry_names(text: str) -> list[str]:
    names = []
    for raw in text.splitlines():
        line = raw.strip()
        candidate = line[1:].strip() if line.startswith("#") else line
        name = candidate.split("|", 1)[0].strip()
        if candidate.count("|") >= 3 and (not line.startswith("#") or re.fullmatch(r"[A-Za-z0-9_.-]+", name)):
            names.append(name)
    return names


def test_tools_asset_is_generic_and_well_formed():
    text = TOOLS_ASSET.read_text(encoding="utf-8")
    assert not re.search(r"/Users/|~/Documents|\$REPO", text)
    assert all(not ln.strip() or ln.lstrip().startswith("#") or ln.count("|") >= 3 for ln in text.splitlines())
    names = _registry_names(text)
    assert names and all(re.fullmatch(r"[A-Za-z0-9_.-]+", n) and n != "menu" for n in names)


def test_no_registered_tool_name_in_tui_sources():
    names = _registry_names(TOOLS_ASSET.read_text(encoding="utf-8")) + ["tool-one"]
    sources = {p.name: p.read_text(encoding="utf-8").lower() for p in PKG_DIR.glob("tui*.py")}
    assert set(sources) >= {"tui.py", "tui_refresh.py", "tui_rows.py", "tui_strings.py", "tui_styles.py",
                            "tui_widgets.py"}
    hits = [(n, f) for n in names for f, src in sources.items() if re.search(r"\b%s\b" % re.escape(n.lower()), src)]
    assert hits == [], f"hardcoded tool names in the TUI: {hits}"


def test_visible_copy_lives_only_in_the_catalog():
    cjk = re.compile(r"[一-鿿]")
    offenders = [p.name for p in PKG_DIR.glob("tui*.py") if p.name != "tui_strings.py"
                 and cjk.search(p.read_text(encoding="utf-8"))]
    assert offenders == []

