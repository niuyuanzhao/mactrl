"""Keyed list rows for the claude-select workbench and the per-pane row builders.

Row keys are stable identities (``win:<index>``, ``tool:<name>``,
``proj:<cwd>``, ``dir:<path>``, ``sess:win:<index>``, ``sess:id:<sid>``) so a
list can keep its selection across refreshes. All row text is a Rich ``Text``,
never markup, so names containing brackets render literally.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual.containers import Horizontal
from textual.widgets import ListItem, Static

from .select import matches_query
from .select_rows import client_mode_label
from .tui_strings import ui

if TYPE_CHECKING:
    from .direct_agents import DirectSessionInfo
    from .select import DirEntryInfo, ProjectInfo, SessionInfo, ToolInfo, WindowInfo


# (icon, idle_badge_style, active_or_running_badge_style) per canonical client/mode key.
_CLIENT_STYLES: dict[str, tuple[str, str, str]] = {
    "claude-gw": ("●", "#58a6ff", "bold #58a6ff"),
    "claude-direct": ("⚡", "#d29922", "bold #f0b754"),
    "codex": ("⚡", "#a371f7", "bold #bc8cff"),
    "agy": ("⚡", "#39c5cf", "bold #56d4dd"),
    "tool": ("◇", "#79c0ff", "bold #79c0ff"),
}


_MODE_SEARCH_KEYS: dict[str, str] = {
    "claude-gw": "client.search_claude_gw",
    "claude-direct": "client.search_claude_direct",
    "codex": "client.search_codex",
    "agy": "client.search_agy",
    "tool": "client.search_tool",
}


def _mode_search_terms(mode: str) -> str:
    label = client_mode_label(mode)
    alias_key = _MODE_SEARCH_KEYS.get(mode)
    aliases = ui(alias_key) if alias_key else ""
    return f"{mode} {label} {aliases}".strip()


class SelectableRow(ListItem):
    """ListItem carrying a typed payload and a stable identity key across refreshes."""

    def __init__(
        self,
        content: Text,
        *,
        row_kind: str,
        row_key: str,
        payload: Any = None,
        selectable: bool = True,
        classes: str = "",
        aux: Text | None = None,
    ) -> None:
        self.row_kind = row_kind
        self.row_key = row_key
        self.payload = payload
        self.selectable = selectable
        if aux is None:
            child: Static | Horizontal = Static(content, classes="row-text")
        else:
            # Wide CSS puts the dim aux text right of the main text on one line;
            # narrow CSS stacks it underneath as a second line.
            child = Horizontal(
                Static(content, classes="row-main"),
                Static(aux, classes="row-aux"),
                classes="row-line",
            )
        super().__init__(child, classes=classes)


def _basename(path: str) -> str:
    return os.path.basename(path.rstrip("/"))


def _row(kind: str, key: str, payload: Any, content: Text, *, classes: str, aux: Text | None = None,
         selectable: bool = True) -> SelectableRow:
    return SelectableRow(
        content, row_kind=kind, row_key=key, payload=payload, selectable=selectable, classes=classes, aux=aux
    )


def render_window_row(w: WindowInfo) -> SelectableRow:
    """Render one running tmux window with client/mode badge (gateway Claude, direct Claude, Codex, AGY, tool)."""
    title_style = "bold #f0f6fc" if w.active or w.bell else "#e6edf3"
    mode = w.client_mode
    tag = client_mode_label(mode)
    icon, idle_style, strong_style = _CLIENT_STYLES.get(mode, ("●", "#3fb950", "bold #3fb950"))
    if w.bell:
        marker: list[tuple[str, str]] = [("🔔 ", "bold #f85149"), (f"#{w.index} ", "bold #f0883e")]
    elif mode == "claude-gw":
        marker = [("● ", "bold #3fb950" if w.active else "#3fb950"), (f"#{w.index} ", "bold #58a6ff")]
    elif mode in ("claude-direct", "codex", "agy"):
        marker = [(f"{icon} ", strong_style), (f"#{w.index} ", strong_style)]
    elif mode == "tool":
        marker = [("◇ ", "bold #79c0ff"), (f"#{w.index} ", "bold #58a6ff")]
    else:
        marker = [("● ", "bold #3fb950" if w.active else "#3fb950"), (f"#{w.index} ", "bold #58a6ff")]
    if tag and mode != "tool":
        marker.append((f"[{tag}] ", strong_style if (w.active or mode != "claude-gw") else idle_style))
    if mode == "tool":
        aux = [(ui("row.tool_window_aux"), "#79c0ff")]
    else:
        aux = [(_basename(w.proj) or w.name, "#8b949e")]
    if w.bell:
        aux.append((ui("row.bell_suffix"), "bold #f0883e"))
    elif w.active:
        aux.append((ui("row.active_suffix"), "#3fb950"))
    classes = "win-row bell" if w.bell else ("win-row active-win" if w.active else "win-row")
    content = Text.assemble(*marker, (w.title, title_style))
    return _row("WIN", f"win:{w.index}", w, content, classes=classes, aux=Text.assemble(*aux))


def render_tool_row(t: ToolInfo) -> SelectableRow:
    """Render one registered tool, built-in direct launcher, or non-selectable warning."""
    if t.is_warning:
        content = Text.assemble(("⚠ ", "bold #d29922"), (t.label, "#e3b341"))
        return _row("WARN", f"warn:{t.label}", t, content, classes="tool-row warning-row", selectable=False)
    if t.direct_agent:
        content = Text.assemble(("⚡ ", "bold #f0b754"), (t.label, "bold #ffd88a" if t.open_win else "#f0e6d2"))
        aux = (
            Text(f"● #{t.open_win}", style="bold #3fb950")
            if t.open_win
            else Text(ui("row.direct_tool_aux"), style="#c99a49")
        )
        return _row("TOOL", f"tool:{t.name}", t, content, classes="tool-row direct-tool-row", aux=aux)
    content = Text.assemble(("◇ ", "bold #79c0ff"), (t.label, "bold #f0f6fc" if t.open_win else "#e6edf3"))
    aux = Text(f"● #{t.open_win}", style="bold #3fb950") if t.open_win else None
    return _row("TOOL", f"tool:{t.name}", t, content, classes="tool-row", aux=aux)


def render_project_row(p: ProjectInfo, dup_names: set[str]) -> SelectableRow:
    """Render one recent project with client badges and open window indicators per mode."""
    base = _basename(p.cwd) or p.cwd
    parts: list[tuple[str, str]] = [("★ ", "#e3b341"), (base, "bold #e6edf3")]
    parent = os.path.basename(os.path.dirname(p.cwd.rstrip("/"))) if base in dup_names else ""
    if parent:
        parts.append((f" ({parent})", "#6e7681"))
    open_by_mode: dict[str, list[str]] = {}
    unmode_open: list[str] = []
    for tag in p.open_windows:
        if tag.mode:
            open_by_mode.setdefault(tag.mode, []).append(f"#{tag.index}")
        elif tag.index:
            unmode_open.append(f"#{tag.index}")
    if p.clients:
        parts.append((" ", ""))
        for mode in p.clients:
            label = client_mode_label(mode)
            if not label:
                continue
            icon, idle_style, strong_style = _CLIENT_STYLES.get(mode, ("●", "#8b949e", "bold #e6edf3"))
            wins = open_by_mode.pop(mode, None)
            if wins:
                win_str = ",".join(wins)
                run_icon = "●" if mode == "claude-gw" else icon
                parts.append((f" [{run_icon}{label} {win_str}]", strong_style if mode != "claude-gw" else "bold #3fb950"))
            else:
                parts.append((f" [{label}]", idle_style))
    for mode, wins in open_by_mode.items():
        label = client_mode_label(mode) or mode
        icon, _, strong_style = _CLIENT_STYLES.get(mode, ("●", "#8b949e", "bold #3fb950"))
        run_icon = "●" if mode == "claude-gw" else icon
        parts.append((f" [{run_icon}{label} {','.join(wins)}]", strong_style))
    if unmode_open:
        parts.append((f"  ● {','.join(unmode_open)}", "bold #3fb950"))
    elif not p.open_windows and p.open_win:
        parts.append((f"  ● #{p.open_win}", "bold #3fb950"))
    aux = Text(p.meta, style="#7d8590") if p.meta else None
    return _row("PROJECT", f"proj:{p.cwd}", p, Text.assemble(*parts), classes="proj-row", aux=aux)


def render_dir_row(entry: DirEntryInfo) -> SelectableRow:
    """Render one directory row (with inline tree disclosure/indentation) or the parent entry."""
    if entry.is_parent:
        content = Text.assemble(("↰ ", "#8b949e"), (ui("row.parent_dir"), "bold #c9d1d9"))
        return _row("DIR", "dir:..", entry, content, classes="dir-row parent-row")
    parts: list[tuple[str, str]] = []
    if entry.depth > 0:
        parts.append(("  " * entry.depth, ""))
    if entry.has_children:
        chevron = "▾ " if entry.expanded else "▸ "
        parts.append((chevron, "bold #79c0ff" if entry.expanded else "#8b949e"))
    elif entry.depth > 0:
        parts.append(("  ", ""))
    parts.append(("📁 ", "#79c0ff"))
    parts.append((f"{entry.name}/", "bold #f0f6fc" if entry.expanded else "#e6edf3"))
    classes = "dir-row"
    if entry.has_children:
        classes += " expandable-dir"
    if entry.expanded:
        classes += " expanded-dir"
    return _row("DIR", f"dir:{entry.path}", entry, Text.assemble(*parts), classes=classes)


def render_session_row(s: SessionInfo) -> SelectableRow:
    """Render one session of the sessions subview with explicit client and gateway/direct mode badge."""
    mode = s.mode or (s.provider if s.provider in ("agy", "codex") else "claude-gw")
    tag = client_mode_label(mode)
    icon, idle_style, strong_style = _CLIENT_STYLES.get(mode, ("●", "#58a6ff", "bold #58a6ff"))
    if s.is_open:
        is_direct_mode = mode in ("claude-direct", "codex", "agy")
        lead_icon = ("⚡ ", strong_style) if is_direct_mode else ("● ", "bold #3fb950")
        idx_style = strong_style if is_direct_mode else "bold #3fb950"
        parts: list[tuple[str, str]] = [lead_icon, (f"#{s.win_index} ", idx_style)]
        if tag:
            parts.append((f"[{tag}] ", strong_style))
        parts.append((s.title, "bold #f0f6fc"))
        content = Text.assemble(*parts)
        aux = [(ui("row.session_open"), "bold #3fb950")]
        if s.meta:
            aux.append((ui("row.session_meta_suffix", meta=s.meta), "#8b949e"))
        key, classes = f"sess:win:{s.win_index}", "sess-row open-sess"
    elif mode in ("agy", "codex", "claude-direct"):
        content = Text.assemble((f"{icon} ", strong_style), (f"[{tag}] ", strong_style), (s.title, "#f0e6d2"))
        aux = [(s.meta or ui("row.direct_tool_aux"), idle_style)]
        key = f"sess:{s.provider}:{s.sid}" if s.provider in ("agy", "codex") else f"sess:id:{s.sid}"
        classes = "sess-row direct-sess"
    else:
        parts = [("○ ", "#6e7681")]
        if tag:
            parts.append((f"[{tag}] ", idle_style))
        parts.append((s.title, "#e6edf3"))
        content = Text.assemble(*parts)
        aux = [(s.meta or ui("row.session_history"), "#8b949e")]
        key, classes = f"sess:id:{s.sid}", "sess-row"
    return _row("SESSION", key, s, content, classes=classes, aux=Text.assemble(*aux))


def render_direct_session_row(item: DirectSessionInfo) -> SelectableRow:
    """Render one resumable AGY or Codex conversation row inside DirectModal."""
    mode = item.agent if item.agent in _CLIENT_STYLES else "agy"
    tag = client_mode_label(mode) or ("AGY" if item.agent == "agy" else "Codex")
    _, _, strong_style = _CLIENT_STYLES.get(mode, ("⚡", "#d29922", "bold #f0b754"))
    title_style = "bold #f0f6fc" if item.is_cwd_match else "#e6edf3"
    content = Text.assemble(("⚡ ", strong_style), (f"[{tag}] ", strong_style), (item.title, title_style))
    aux_parts = [(item.meta, "#8b949e")]
    if item.is_cwd_match:
        aux_parts.append((f" · {ui('direct.cwd_badge')}", "bold #3fb950"))
    return _row(
        "DIRECT_SESS",
        f"direct:{item.agent}:{item.sid}",
        item,
        content,
        classes="sess-row direct-sess",
        aux=Text.assemble(*aux_parts),
    )


def render_empty_row(message: str, key: str) -> SelectableRow:
    """Render a non-selectable placeholder row (empty state, filter miss, error, loading)."""
    return _row("EMPTY", key, None, Text(f"  {message}", style="italic #6e7681"), classes="empty-row",
                selectable=False)


def _filtered_rows(
    items: Sequence[Any],
    query: str,
    fields: Callable[[Any], Sequence[str]],
    render: Callable[[Any], SelectableRow],
    section: str,
    *,
    always: Callable[[Any], bool] = lambda _item: False,
) -> list[SelectableRow]:
    """Render items whose fields match query, else the section's filter-miss or empty placeholder."""
    matched = [item for item in items if always(item) or matches_query(query, *fields(item))]
    if matched:
        return [render(item) for item in matched]
    if items and query.strip():
        return [render_empty_row(ui(f"empty.{section}_filter"), f"empty:{_EMPTY_KEYS[section]}:filter")]
    return [render_empty_row(ui(f"empty.{section}"), f"empty:{_EMPTY_KEYS[section]}")]


_EMPTY_KEYS = {"running": "running", "tools": "tools", "recent": "recent", "sessions": "sess"}


def running_rows(windows: Sequence[WindowInfo], query: str) -> list[SelectableRow]:
    """Build the running-pane rows for windows matching the filter query."""
    return _filtered_rows(
        windows,
        query,
        lambda w: (w.title, w.name, w.proj, w.index, w.sid, _mode_search_terms(w.client_mode)),
        render_window_row,
        "running",
    )


def tool_rows(tools: Sequence[ToolInfo], query: str) -> list[SelectableRow]:
    """Build the tools-pane rows; registry warnings show only while the filter is empty."""
    unfiltered = not query.strip()
    return _filtered_rows(tools, query, lambda t: (t.label, t.name), render_tool_row, "tools",
                          always=lambda t: t.is_warning and unfiltered)


def recent_rows(projects: Sequence[ProjectInfo], query: str) -> list[SelectableRow]:
    """Build the recent-projects rows, disambiguating projects that share a basename."""
    counts = Counter(_basename(p.cwd) or p.cwd for p in projects)
    dup_names = {name for name, count in counts.items() if count > 1}
    return _filtered_rows(
        projects,
        query,
        lambda p: (
            _basename(p.cwd),
            p.cwd,
            p.meta,
            f"#{p.open_win}" if p.open_win else "",
            " ".join(f"#{w.index} {_mode_search_terms(w.mode)}" for w in p.open_windows),
            " ".join(_mode_search_terms(m) for m in p.clients),
        ),
        lambda p: render_project_row(p, dup_names),
        "recent",
    )


def dir_rows(entries: Sequence[DirEntryInfo], error: str, query: str) -> list[SelectableRow]:
    """Build the folder-pane rows; a non-empty filter hides the parent entry; errors outrank filter misses."""
    filtering = bool(query.strip())
    matched = [e for e in entries if not filtering or (not e.is_parent and matches_query(query, e.name, e.path))]
    if matched:
        return [render_dir_row(e) for e in matched]
    if error:
        return [render_empty_row(ui("empty.dirs_error", error=error), "empty:dirs:err")]
    if filtering:
        return [render_empty_row(ui("empty.dirs_filter"), "empty:dirs:filter")]
    return [render_empty_row(ui("empty.dirs"), "empty:dirs")]


def session_rows(sessions: Sequence[SessionInfo], query: str) -> list[SelectableRow]:
    """Build the sessions-subview rows for sessions matching the filter query."""
    return _filtered_rows(
        sessions,
        query,
        lambda s: (s.title, s.meta, s.sid, s.win_index, _mode_search_terms(s.mode or s.provider)),
        render_session_row,
        "sessions",
    )
