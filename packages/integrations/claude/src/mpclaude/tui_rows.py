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
from .tui_strings import ui

if TYPE_CHECKING:
    from .direct_agents import DirectSessionInfo
    from .select import DirEntryInfo, ProjectInfo, SessionInfo, ToolInfo, WindowInfo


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
    """Render one running tmux window: bell, direct-subscription, tool, or Claude session styling."""
    title_style = "bold #f0f6fc" if w.active or w.bell else "#e6edf3"
    is_direct = w.tool.startswith("direct-")
    if w.bell:
        marker = [("🔔 ", "bold #f85149"), (f"#{w.index} ", "bold #f0883e")]
    elif is_direct:
        marker = [("⚡ ", "bold #f0b754"), (f"#{w.index} ", "bold #d29922")]
    elif w.tool:
        marker = [("◇ ", "bold #79c0ff"), (f"#{w.index} ", "bold #58a6ff")]
    else:
        marker = [("● ", "bold #3fb950" if w.active else "#3fb950"), (f"#{w.index} ", "bold #58a6ff")]
    if is_direct:
        base = _basename(w.proj) or w.name
        aux = [(base, "#8b949e"), (f" · {ui('row.direct_tool_aux')}", "#f0b754")]
    elif w.tool:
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
    """Render one recent project; duplicated basenames get their parent directory appended."""
    base = _basename(p.cwd) or p.cwd
    parts = [("★ ", "#e3b341"), (base, "bold #e6edf3")]
    parent = os.path.basename(os.path.dirname(p.cwd.rstrip("/"))) if base in dup_names else ""
    if parent:
        parts.append((f" ({parent})", "#6e7681"))
    if p.open_win:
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
    """Render one session of the sessions subview: open window, Claude transcript, or AGY/Codex direct session."""
    if s.is_open:
        content = Text.assemble(("● ", "bold #3fb950"), (f"#{s.win_index} ", "bold #3fb950"), (s.title, "bold #f0f6fc"))
        aux = [(ui("row.session_open"), "bold #3fb950")]
        if s.meta:
            aux.append((ui("row.session_meta_suffix", meta=s.meta), "#8b949e"))
        key, classes = f"sess:win:{s.win_index}", "sess-row open-sess"
    elif s.provider in ("agy", "codex"):
        tag = "AGY" if s.provider == "agy" else "Codex"
        content = Text.assemble(("⚡ ", "bold #f0b754"), (f"[{tag}] ", "bold #d29922"), (s.title, "#f0e6d2"))
        aux = [(s.meta or ui("row.direct_tool_aux"), "#c99a49")]
        key, classes = f"sess:{s.provider}:{s.sid}", "sess-row direct-sess"
    else:
        content = Text.assemble(("○ ", "#6e7681"), (s.title, "#e6edf3"))
        aux = [(s.meta or ui("row.session_history"), "#8b949e")]
        key, classes = f"sess:id:{s.sid}", "sess-row"
    return _row("SESSION", key, s, content, classes=classes, aux=Text.assemble(*aux))


def render_direct_session_row(item: DirectSessionInfo) -> SelectableRow:
    """Render one resumable AGY or Codex conversation row inside DirectModal."""
    tag = "AGY" if item.agent == "agy" else "Codex"
    title_style = "bold #f0f6fc" if item.is_cwd_match else "#e6edf3"
    content = Text.assemble(("⚡ ", "bold #f0b754"), (f"[{tag}] ", "bold #d29922"), (item.title, title_style))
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
    return _filtered_rows(windows, query, lambda w: (w.title, w.name, w.proj, w.index, w.sid),
                          render_window_row, "running")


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
        lambda p: (_basename(p.cwd), p.cwd, p.meta, f"#{p.open_win}" if p.open_win else ""),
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
    return _filtered_rows(sessions, query, lambda s: (s.title, s.meta, s.sid, s.win_index),
                          render_session_row, "sessions")
