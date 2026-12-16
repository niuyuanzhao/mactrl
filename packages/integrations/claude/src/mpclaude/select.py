"""claude-select data model, in-process Backend, picker state, and tmux context check."""

from __future__ import annotations

import errno
import os
import re
from collections.abc import Callable, Iterable, MutableMapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mpcore.tmux import RunnerFn, TmuxClient, TmuxTarget

from .direct_agents import DirectSessionInfo, list_direct_sessions, order_client_modes
from .select_model import (
    SOCKET_PATH_ENV, DirEntryInfo, OpenWindowTag, ProjectInfo, SelectContext, SelectTmux, SessionInfo, Snapshot,
    ToolInfo, WindowInfo, self_argv_from,
)
from .select_ops import compact_windows, kill_window, list_windows, open_session_window_modes, run_action
from .select_rows import (
    direct_tool_entries, excluded_project_cwds, list_projects, list_sessions, read_tool_registry, save_last_browse_dir,
    scan_directories, validate_dirname,
)
from .select_watch import package_syntax_ok
from .titles import TitleResolver
from .tui_strings import ui

__all__ = [
    "SOCKET_PATH_ENV", "Backend", "ClaudeSelectBackend", "DirEntryInfo", "NewSession", "OpenShell", "OpenWindowTag",
    "PanelRow", "PanelSpec", "PanelView", "ProjectInfo", "SessionInfo", "Snapshot", "TitleResolver", "ToolInfo",
    "WindowInfo", "attach_open_tool_windows", "attach_open_windows", "matches_query", "scan_directories", "short_path",
    "tmux_context_is_live", "validate_dirname",
]



@dataclass(frozen=True)
class PanelSpec:
    id: str
    collect: Callable[[], Sequence[Any]]
    key: Callable[[Any], str]
    label: Callable[[Any], str]


@dataclass(frozen=True)
class PanelRow:
    id: str
    label: str
    item: Any


@dataclass(frozen=True)
class PanelView:
    rows: tuple[PanelRow, ...] = ()
    selected: PanelRow | None = None


@dataclass(frozen=True)
class NewSession:
    cwd: Path
    name: str | None = None


@dataclass(frozen=True)
class OpenShell:
    cwd: Path


class ClaudeSelectBackend:
    """Use one renderer, filter and selection reducer for all configured panels."""

    def __init__(
        self, panels: Sequence[PanelSpec], *, start_session: Callable[[NewSession], Any],
        launch_shell: Callable[[OpenShell], Any],
    ) -> None:
        self._panels = {panel.id: panel for panel in panels}
        if len(self._panels) != len(panels) or "" in self._panels:
            raise ValueError("Panel IDs must be nonempty and unique.")
        self._views: dict[str, PanelView] = {}
        self._selected_ids: dict[str, str] = {}
        self._start = start_session
        self._shell = launch_shell

    def render(self, panel_id: str, query: str = "") -> PanelView:
        spec = self._panels[panel_id]
        terms = query.casefold().split()
        rows = tuple(PanelRow(spec.key(item), spec.label(item), item) for item in spec.collect())
        keys = {row.id for row in rows}
        if len(keys) != len(rows) or "" in keys:
            raise ValueError("Panel row IDs must be nonempty and unique.")
        visible = tuple(row for row in rows if all(term in row.label.casefold() for term in terms))
        selected_id = self._selected_ids.get(panel_id)
        selected = next((row for row in visible if row.id == selected_id), visible[0] if visible else None)
        if selected is not None and selected_id not in keys:
            self._selected_ids[panel_id] = selected.id
        view = PanelView(visible, selected)
        self._views[panel_id] = view
        return view

    def move(self, panel_id: str, delta: int) -> PanelView:
        view = self._views.get(panel_id)
        if view is None:
            view = self.render(panel_id)
        if view.selected is None:
            return view
        position = view.rows.index(view.selected)
        index = max(0, min(len(view.rows) - 1, position + delta))
        selected = view.rows[index]
        self._selected_ids[panel_id] = selected.id
        view = replace(view, selected=selected)
        self._views[panel_id] = view
        return view

    def new_session(self, command: NewSession) -> Any:
        if not isinstance(command, NewSession):
            raise TypeError("NewSession command required.")
        return self._start(command)

    def open_shell(self, command: OpenShell) -> Any:
        if not isinstance(command, OpenShell):
            raise TypeError("OpenShell command required.")
        return self._shell(command)


def tmux_context_is_live(
    env: MutableMapping[str, str], current_tty: str | None, *, tmux_client: TmuxClient,
) -> bool:
    """Require exact socket, server PID, pane and TTY evidence in one observation."""
    parts = env.get("TMUX", "").rsplit(",", 2)
    pane = env.get("TMUX_PANE", "")
    target: TmuxTarget = tmux_client.target
    if (len(parts) == 3 and (socket_path := parts[0]) and re.fullmatch(r"[1-9][0-9]*", parts[1])
            and re.fullmatch(r"[0-9]+", parts[2])
            and os.path.isabs(socket_path) and current_tty and os.path.isabs(current_tty)
            and re.fullmatch(r"%[0-9]+", pane) and target.pane == pane and target.client is None):
        try:
            result = tmux_client.display_message("#{socket_path}\t#{pane_id}\t#{pid}\t#{pane_tty}")
            fields = result.stdout.decode().rstrip("\n").split("\t")
            if (not result.timed_out and result.returncode == 0
                    and fields == [socket_path, pane, parts[1], current_tty]):
                return True
        except (OSError, ValueError):
            # An unreachable server or malformed observation is not a live context.
            pass
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    return False


def short_path(path: str) -> str:
    """Abbreviate the home directory prefix of path as `~`."""
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def matches_query(query: str, *fields: str) -> bool:
    """Return True when every whitespace token of query occurs case-insensitively in fields."""
    terms = query.strip().lower().split()
    haystack = " ".join(field for field in fields if field).lower()
    return all(term in haystack for term in terms)


def _realpath(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def attach_open_windows(projects: Sequence[ProjectInfo], windows: Sequence[WindowInfo]) -> list[ProjectInfo]:
    """Mark projects open in windows (matching newest sid and realpath @proj) and merge live client modes."""
    by_sid: dict[str, list[WindowInfo]] = {}
    by_proj: dict[str, list[WindowInfo]] = {}
    for window in windows:
        if window.sid:
            by_sid.setdefault(window.sid, []).append(window)
        if window.proj:
            by_proj.setdefault(_realpath(window.proj), []).append(window)
    updated: list[ProjectInfo] = []
    for project in projects:
        matched: list[WindowInfo] = []
        seen_idx: set[str] = set()
        if project.newest_sid and project.newest_sid in by_sid:
            for w in by_sid[project.newest_sid]:
                if w.index not in seen_idx:
                    seen_idx.add(w.index)
                    matched.append(w)
        for w in by_proj.get(_realpath(project.cwd), ()):
            if w.index not in seen_idx:
                seen_idx.add(w.index)
                matched.append(w)
        open_tags = tuple(OpenWindowTag(index=w.index, mode=w.client_mode) for w in matched)
        clients = order_client_modes((*project.clients, *(w.client_mode for w in matched)))
        updated.append(replace(
            project,
            open_win=open_tags[0].index if open_tags else "",
            clients=clients,
            open_windows=open_tags,
        ))
    return updated


def attach_open_tool_windows(tools: Sequence[ToolInfo], windows: Sequence[WindowInfo]) -> list[ToolInfo]:
    """Mark tools open in a window by @tool, or by name for untagged non-project windows."""
    by_tool: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for window in windows:
        if window.tool:
            by_tool.setdefault(window.tool, window.index)
        elif not window.proj and window.name:
            by_name.setdefault(window.name, window.index)
    return [tool if tool.is_warning else replace(tool, open_win=by_tool.get(tool.name) or by_name.get(tool.name, ""))
            for tool in tools]


class Backend:
    """In-process claude-select operations for the Textual menu (no self subprocess round trips)."""

    def __init__(
        self, self_path: str | Sequence[str], tmux_bin: str = "tmux", tmux_sock: str = "claude",
        session: str = "code", claude_dir: str | None = None, *, runner: RunnerFn | None = None,
    ) -> None:
        base = SelectContext.from_env(runner=runner)
        socket_path = os.environ.get(SOCKET_PATH_ENV, "").strip() or None
        tmux = SelectTmux(tmux_bin, socket_name=tmux_sock, socket_path=socket_path, runner=runner)
        self.ctx = replace(base, tmux=tmux, session=session, self_argv=self_argv_from(self_path),
                           claude_dir=Path(claude_dir) if claude_dir else base.claude_dir)
        self.self_path = self_path
        self.tmux_bin = tmux_bin
        self.tmux_sock = tmux_sock
        self.session = session
        self.title_resolver = TitleResolver(claude_dir=self.ctx.claude_dir)

    def _action(self, *args: str) -> tuple[bool, str]:
        rc = run_action(self.ctx, args)
        return rc == 0, "" if rc == 0 else ui("backend.action_failed", verb=args[0], rc=rc)

    def list_windows(self) -> list[WindowInfo]:
        """Return running work windows with resolved session titles."""
        return list_windows(self.ctx, self.title_resolver)

    def list_recent(self) -> list[ProjectInfo]:
        """Return recent projects across Claude, AGY, and Codex stores, newest first."""
        return list_projects(
            self.ctx.claude_dir, excluded=excluded_project_cwds(), include_direct=True, home=self.ctx.home,
        )

    def list_tools(self) -> list[ToolInfo]:
        """Return registered tools plus built-in direct-subscription launchers."""
        return [*read_tool_registry(self.ctx.tools_file, home=self.ctx.home), *direct_tool_entries()]

    def list_sessions(self, dir_path: str) -> list[SessionInfo]:
        """Return a directory's sessions (Claude plus matching AGY/Codex history with live modes)."""
        return list_sessions(
            self.title_resolver, dir_path, open_session_window_modes(self.ctx),
            include_direct=True, home=self.ctx.home,
        )

    def list_direct_sessions(self, dir_path: str) -> list[DirectSessionInfo]:
        """Return recent AGY and Codex conversations (matching dir_path first) for DirectModal."""
        return list_direct_sessions(dir_path, home=self.ctx.home)

    def list_dirs(self, bdir: str, *, expanded: Iterable[str] = ()) -> tuple[str, list[DirEntryInfo], str]:
        """Return (resolved dir, entries, error) for the folder browser (with optional expanded tree)."""
        return scan_directories(bdir, home=str(self.ctx.home), expanded=expanded)

    def save_browse_dir(self, dir_path: str) -> None:
        """Persist the user's current folder browser path for future menu launches."""
        save_last_browse_dir(dir_path, home=self.ctx.home)

    def switch_window(self, idx: str) -> tuple[bool, str]:
        """Select a code window and return a client parked on shell to code."""
        return self._action("win", str(idx))

    def new_session(self, dir_path: str) -> tuple[bool, str]:
        """Open a new Claude session window in dir_path."""
        return self._action("new", dir_path)

    def resume_session(self, sid: str, dir_path: str) -> tuple[bool, str]:
        """Open a window resuming session sid in dir_path."""
        return self._action("resume", sid, dir_path)

    def open_tool(self, tool_name: str) -> tuple[bool, str]:
        """Open or switch to a registered tool window."""
        return self._action("tool", tool_name)

    def open_direct(self, agent: str, dir_path: str, sid: str = "") -> tuple[bool, str]:
        """Open a direct-subscription CLI window (claude, codex, agy) bypassing gateway routing."""
        return self._action("direct", agent, dir_path, *([sid] if sid else []))

    def open_shell(self) -> tuple[bool, str]:
        """Open the standalone shell (or ask the WebUI page to open its split)."""
        return self._action("shell")

    def kill_window(self, idx: str) -> tuple[bool, str]:
        """Close a work window, keeping the code session alive via a launcher window."""
        ok = kill_window(self.ctx, str(idx))
        return ok, "" if ok else ui("backend.action_failed", verb="killwin", rc=1)

    def compact_windows(self) -> tuple[bool, str]:
        """Renumber open code windows sequentially starting from base-index (move-window -r)."""
        ok = compact_windows(self.ctx)
        return ok, "" if ok else ui("backend.action_failed", verb="compact", rc=1)

    def detach_client(self) -> tuple[bool, str]:
        """Detach the current tmux client."""
        return self._action("detach")

    def publish_socket(self, sock_path: str) -> bool:
        """Publish the menu refresh socket in the code session's @claude-select-fzf option."""
        return self.ctx.tmux.ok("set-option", "-t", f"={self.session}:", "--", "@claude-select-fzf", sock_path)

    def unpublish_socket(self) -> bool:
        """Remove the code session's @claude-select-fzf option."""
        return self.ctx.tmux.ok("set-option", "-ut", f"={self.session}:", "@claude-select-fzf")

    def mkdir(self, parent_dir: str, name: str) -> tuple[bool, str]:
        """Create one validated folder level under parent_dir; (ok, path or error message)."""
        error = validate_dirname(name)
        if error:
            return False, error
        target = os.path.join(parent_dir, name)
        try:
            os.mkdir(target)
        except FileExistsError:
            return False, ui("backend.dir_exists", name=name)
        except PermissionError:
            return False, ui("backend.mkdir_denied", name=name)
        except OSError as exc:
            return False, ui("backend.mkdir_failed", error=exc.strerror or exc)
        return True, target

    def rmdir(self, target_dir: str) -> tuple[bool, str]:
        """Remove an empty folder only; never recurses."""
        if not target_dir or not os.path.isdir(target_dir):
            return False, ui("backend.rmdir_missing")
        try:
            os.rmdir(target_dir)
        except PermissionError:
            return False, ui("backend.rmdir_denied")
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return False, ui("backend.rmdir_not_empty")
            return False, ui("backend.rmdir_failed", error=exc.strerror or exc)
        return True, target_dir

    def check_reload_syntax(self, tui_path: str) -> bool:
        """Return True when the package and tui_path both parse, so a hot re-exec is safe."""
        extra = [Path(tui_path)] if tui_path else []
        return package_syntax_ok(extra=extra)
