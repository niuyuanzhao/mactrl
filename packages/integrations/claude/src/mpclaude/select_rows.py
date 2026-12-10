"""claude-select data producers and the ACTION<TAB>KEY<TAB>DISPLAY menu row renderers."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from mpcore.fs import stat_passive, write_file_locked
from mpcore.paths import plugin_cache_dir
from mpcore.process import run_argv

from .direct_agents import (
    CONTINUE_LAST, RESUME_PICKER, list_agy_sessions, list_codex_sessions, list_direct_sessions, load_launch_modes,
    order_client_modes, window_client_mode,
)
from .paths import state_dir
from .select_model import UNIT_SEP, DirEntryInfo, ProjectInfo, SessionInfo, ToolInfo
from .titles import TitleResolver, head_cwd, mangle_project_path, sanitize_title
from .tui_strings import ui

DIM, RESET, BELL, WARN = "\x1b[2m", "\x1b[0m", "\x1b[1;91m", "\x1b[33m"
PROJECT_CWD_CANDIDATES = 5
TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+\Z")
DATALESS_WAIT_S = 10

_CLIENT_LABEL_KEYS: Mapping[str, str] = {
    "claude-gw": "client.claude_gw",
    "claude-direct": "client.claude_direct",
    "codex": "client.codex",
    "agy": "client.agy",
    "tool": "client.tool",
}


def client_mode_label(mode: str) -> str:
    """Return the localized menu badge text for a canonical client/mode key, or ''."""
    key = _CLIENT_LABEL_KEYS.get(mode)
    return ui(key) if key else ""


def _format_age(seconds: float) -> str:
    """Render an age as whole minutes, hours, or days (12m, 3h, 5d)."""
    if seconds < 3600:
        return f"{int(seconds / 60)}m"
    if seconds < 86400:
        return f"{int(seconds / 3600)}h"
    return f"{int(seconds / 86400)}d"


def excluded_project_cwds(env: Mapping[str, str] | None = None) -> set[str]:
    """Return realpaths of internal working directories hidden from recent projects."""
    source = os.environ if env is None else env
    home = Path(source.get("HOME") or Path.home())
    legacy_support = home / "Library" / "Application Support" / "workspace"
    ws_cache = (
        Path(source["WORKSPACE_CACHE_DIR"]).expanduser()
        if (source.get("WORKSPACE_CACHE_DIR") or "").strip()
        else plugin_cache_dir("workspace", env=source, home=home)
    )
    candidates: list[Path] = [
        plugin_cache_dir("workspace", env=source, home=home) / "explain-cwd",
        ws_cache / "explain-cwd",
        legacy_support / "explain-cwd",
    ]
    explicit = (source.get("WORKSPACE_EXPLAIN_CWD") or "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    return {os.path.realpath(path) for path in candidates}


def _claude_store_modes(claude_dir: Path, sessions: Sequence[str], recorded: set[str]) -> set[str]:
    modes = set(recorded)
    jobs_dir = claude_dir / "jobs"
    has_job = False
    if jobs_dir.is_dir():
        for path in sessions[:PROJECT_CWD_CANDIDATES]:
            sid = os.path.basename(path)[:-6]
            if len(sid) >= 8 and (jobs_dir / sid[:8] / "state.json").is_file():
                has_job = True
                break
    if has_job or not modes:
        modes.add("claude-gw")
    return modes


def list_projects(
    claude_dir: Path,
    *,
    excluded: Iterable[str] = (),
    now: float | None = None,
    include_direct: bool = False,
    home: Path | None = None,
) -> list[ProjectInfo]:
    """Scan transcript stores (and optionally AGY/Codex stores) into recent projects, newest first."""
    base = claude_dir / "projects"
    excluded_set = set(excluded)
    current = time.time() if now is None else now
    project_modes: dict[str, set[str]] = load_launch_modes(home=home)[0] if (include_direct or home is not None) else {}

    claude_rows: list[tuple[float, str, int, str, set[str]]] = []
    try:
        stores = [entry.path for entry in os.scandir(base) if entry.is_dir()]
    except OSError:
        stores = []
    for store in stores:
        try:
            sessions = [os.path.join(store, n) for n in os.listdir(store)
                        if n.endswith(".jsonl") and not n.startswith(".")]
            sessions.sort(key=os.path.getmtime, reverse=True)
        except OSError:
            continue
        if not sessions:
            continue
        mtime = os.path.getmtime(sessions[0])
        cwd, newest = None, sessions[0]
        for candidate in sessions[:PROJECT_CWD_CANDIDATES]:
            cwd = head_cwd(candidate)
            if cwd:
                newest = candidate
                break
        if not cwd or not os.path.isdir(cwd):
            continue
        rp = os.path.realpath(cwd)
        if rp in excluded_set:
            continue
        modes = _claude_store_modes(claude_dir, sessions, project_modes.get(rp, set()))
        claude_rows.append((mtime, cwd, len(sessions), os.path.basename(newest)[:-6], modes))

    if not include_direct:
        claude_rows.sort(reverse=True)
        return [
            ProjectInfo(
                cwd=cwd,
                meta=ui("menu.project_meta", age=_format_age(current - mtime), count=count),
                newest_sid=sid,
                clients=order_client_modes(modes),
            )
            for mtime, cwd, count, sid, modes in claude_rows
        ]

    # Merge across Claude stores, AGY SQLite, Codex SQLite, and recorded Claude launch modes by realpath.
    merged: dict[str, dict[str, object]] = {}

    def _merge_entry(rp: str, cwd: str, mtime: float, count: int, sid: str, modes: Iterable[str]) -> None:
        slot = merged.get(rp)
        if slot is None:
            merged[rp] = {
                "cwd": cwd,
                "mtime": mtime,
                "count": count,
                "sid": sid,
                "modes": set(modes),
            }
            return
        slot["count"] = int(slot["count"]) + count  # type: ignore[arg-type]
        slot["modes"].update(modes)  # type: ignore[attr-defined]
        if mtime > float(slot["mtime"]):  # type: ignore[arg-type]
            slot["mtime"] = mtime
            slot["cwd"] = cwd
            if sid:
                slot["sid"] = sid
        elif not slot["sid"] and sid:
            slot["sid"] = sid

    for mtime, cwd, count, sid, modes in claude_rows:
        _merge_entry(os.path.realpath(cwd), cwd, mtime, count, sid, modes)

    for direct in (
        *list_agy_sessions("", home=home, limit=100, now=current),
        *list_codex_sessions("", home=home, limit=100, now=current),
    ):
        if not direct.cwd or not os.path.isdir(direct.cwd):
            continue
        rp = os.path.realpath(direct.cwd)
        if rp in excluded_set:
            continue
        _merge_entry(rp, direct.cwd, direct.updated_at, 1, "", (direct.agent,))

    ordered = sorted(merged.values(), key=lambda item: float(item["mtime"]), reverse=True)  # type: ignore[arg-type]
    return [
        ProjectInfo(
            cwd=str(item["cwd"]),
            meta=ui("menu.project_meta", age=_format_age(current - float(item["mtime"])), count=int(item["count"])),  # type: ignore[arg-type]
            newest_sid=str(item["sid"]),
            clients=order_client_modes(item["modes"]),  # type: ignore[arg-type]
        )
        for item in ordered
    ]


def _unpack_open_window(entry: str | tuple[str, str], default_mode: str) -> tuple[str, str]:
    if isinstance(entry, tuple):
        return entry[0], entry[1] or default_mode
    return entry, default_mode


def list_sessions(
    resolver: TitleResolver,
    directory: str,
    open_windows: Mapping[str, str | tuple[str, str]],
    *,
    now: float | None = None,
    include_direct: bool = False,
    home: Path | None = None,
) -> list[SessionInfo]:
    """List a directory's UUID transcripts newest first; open ones become WIN entries with mode."""
    mangled = mangle_project_path(directory)
    current = time.time() if now is None else now
    session_modes = load_launch_modes(home=home)[1] if (include_direct or home is not None) else {}
    entries: list[tuple[float, int, str]] = []
    for path in resolver.project_transcripts(directory):
        try:
            entries.append((os.path.getmtime(path), os.path.getsize(path), path))
        except OSError:
            continue
    entries.sort(reverse=True)
    items: list[SessionInfo] = []
    for mtime, size, path in entries:
        sid = os.path.basename(path)[:-6]
        cwd = head_cwd(path)
        if cwd and cwd != directory and mangle_project_path(cwd) == mangled:
            continue
        title, _ = resolver.session_title(path, sid)
        title = sanitize_title(title or "") or ui("menu.untitled")
        age = _format_age(current - mtime)
        if sid in open_windows:
            index, mode = _unpack_open_window(open_windows[sid], "claude-gw")
            items.append(SessionInfo(action="WIN", sid=sid, dir=directory, win_index=index, title=title,
                                     meta=ui("menu.session_open_meta", age=age, index=index), is_open=True,
                                     provider="claude", mode=mode))
        else:
            mode = session_modes.get(sid, "claude-gw")
            items.append(SessionInfo(action="RESUMEID", sid=sid, dir=directory, win_index="", title=title,
                                     meta=ui("menu.session_meta", age=age, kib=size >> 10),
                                     provider="claude", mode=mode))
    if include_direct:
        for direct in list_direct_sessions(directory, home=home, limit=12, now=current):
            if not direct.is_cwd_match:
                continue
            if direct.sid in open_windows:
                index, mode = _unpack_open_window(open_windows[direct.sid], direct.agent)
                items.append(SessionInfo(
                    action="WIN",
                    sid=direct.sid,
                    dir=directory,
                    win_index=index,
                    title=direct.title,
                    meta=ui("menu.session_open_meta", age=_format_age(current - direct.updated_at if direct.updated_at else 0.0), index=index),
                    is_open=True,
                    provider=direct.agent,
                    mode=mode,
                ))
            else:
                items.append(SessionInfo(
                    action="DIRECT",
                    sid=direct.sid,
                    dir=directory,
                    win_index="",
                    title=direct.title,
                    meta=direct.meta,
                    is_open=False,
                    provider=direct.agent,
                    mode=direct.agent,
                ))
    return items


def _wait_materialized(path: Path, wait_s: int) -> None:
    if stat_passive(path).status != "dataless":
        return
    run_argv(["brctl", "download", str(path)], timeout=wait_s)
    deadline = time.monotonic() + wait_s
    while stat_passive(path).status == "dataless" and time.monotonic() < deadline:
        time.sleep(1)


def read_tool_registry(path: Path, *, home: Path | None = None) -> list[ToolInfo]:
    """Parse `name | label | directory | command` lines; malformed lines become warnings."""
    home_dir = str(home or Path.home())
    try:
        _wait_materialized(path, DATALESS_WAIT_S)
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        error = " ".join(str(exc).split())[:120]
        return [ToolInfo(name="!", label=ui("registry.unreadable", path=path, error=error), is_warning=True)]
    tools: list[ToolInfo] = []
    seen: dict[str, int] = {}
    for number, raw in enumerate(content.splitlines(), start=1):
        line = raw.replace("\t", " ").strip()
        if not line or line.startswith("#"):
            continue
        fields = [part.strip() for part in line.split("|", 3)] + ["", "", ""]
        name, label, directory, command = fields[:4]
        if not TOOL_NAME_RE.fullmatch(name) or name == "menu":
            tools.append(ToolInfo(name="!", label=ui("registry.bad_name", line=number, name=name),
                                  is_warning=True))
            continue
        if not command:
            tools.append(ToolInfo(name="!", label=ui("registry.no_command", line=number, name=name),
                                  is_warning=True))
            continue
        if name in seen:
            tools.append(ToolInfo(name="!", label=ui("registry.duplicate",
                line=number, name=name, first=seen[name]), is_warning=True))
            continue
        seen[name] = number
        directory = directory or "~"
        if directory.startswith("~"):
            directory = home_dir + directory[1:]
        tools.append(ToolInfo(name=name, label=label or name, dir=directory, cmd=command))
    return tools


def validate_dirname(name: str) -> str | None:
    """Validate a single-level folder name; return an error message or None."""
    if not name or not name.strip():
        return ui("backend.dirname_empty")
    if name in (".", ".."):
        return ui("backend.dirname_dots")
    if "/" in name or "\\" in name or "\x00" in name:
        return ui("backend.dirname_separator")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return ui("backend.dirname_control")
    return None


def last_browse_dir_path(env: Mapping[str, str] | None = None, *, home: Path | str | None = None) -> Path:
    """Return the persistent path that remembers the menu's last browsed folder."""
    return state_dir(env, home=home) / "claude-select-last-dir"


def _nearest_existing_dir(candidate: str, home: str) -> str:
    target = os.path.normpath(candidate) if candidate else ""
    while target and not os.path.isdir(target):
        parent = os.path.dirname(target)
        if parent == target:
            target = ""
            break
        target = parent
    if target and os.path.isdir(target):
        return target
    return os.path.normpath(home) if home and os.path.isdir(home) else "/"


def load_last_browse_dir(home: str, *, env: Mapping[str, str] | None = None, path: Path | None = None) -> str:
    """Load the last browsed folder, walking up ancestors when deleted and falling back to home."""
    target_file = path or last_browse_dir_path(env, home=home)
    try:
        raw = target_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return _nearest_existing_dir(home, home)
    saved = raw[0].strip() if raw else ""
    if not saved or not os.path.isabs(saved):
        return _nearest_existing_dir(home, home)
    return _nearest_existing_dir(saved, home)


def save_last_browse_dir(
    directory: str, *, home: Path | str | None = None, env: Mapping[str, str] | None = None, path: Path | None = None,
) -> None:
    """Persist the last browsed folder atomically (best-effort when the directory exists)."""
    if not directory or not os.path.isdir(directory):
        return
    target_file = path or last_browse_dir_path(env, home=home)
    try:
        target_file.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(target_file, (os.path.normpath(directory) + "\n").encode("utf-8"))
    except OSError:
        pass


def direct_tool_entries() -> list[ToolInfo]:
    """Return built-in direct-subscription launchers (Claude Code, Codex, AGY) for the Tools pane."""
    return [
        ToolInfo(name="direct-claude", label=ui("direct.claude_tool"), direct_agent="claude"),
        ToolInfo(name="direct-codex", label=ui("direct.codex_tool"), direct_agent="codex"),
        ToolInfo(name="direct-codex-resume", label=ui("direct.codex_resume_tool"), direct_agent="codex",
                 direct_sid=RESUME_PICKER),
        ToolInfo(name="direct-agy", label=ui("direct.agy_tool"), direct_agent="agy"),
        ToolInfo(name="direct-agy-continue", label=ui("direct.agy_continue_tool"), direct_agent="agy",
                 direct_sid=CONTINUE_LAST),
    ]


def _list_visible_subdirs(path: str) -> tuple[list[tuple[str, str]], str]:
    subdirs: list[tuple[str, str]] = []
    try:
        with os.scandir(path) as scan:
            for entry in scan:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=True):
                        subdirs.append((entry.path, entry.name))
                except OSError:
                    continue
    except OSError as exc:
        return [], exc.strerror or str(exc)
    subdirs.sort(key=lambda item: (item[1].lower(), item[1]))
    return subdirs, ""


def _dir_has_subdirs(path: str) -> bool:
    try:
        with os.scandir(path) as scan:
            for entry in scan:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=True):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def scan_directories(
    bdir: str, *, home: str | None = None, expanded: Iterable[str] = (), max_depth: int = 4,
) -> tuple[str, list[DirEntryInfo], str]:
    """List visible subdirectories of bdir (with optional inline expanded subtrees) as (dir, entries, error)."""
    home_dir = home or os.path.expanduser("~")
    target = _nearest_existing_dir(bdir or home_dir, home_dir)
    entries: list[DirEntryInfo] = []
    if target != "/":
        entries.append(DirEntryInfo(path=os.path.dirname(target) or "/", name="..", is_parent=True))
    expanded_set = {os.path.normpath(p) for p in expanded if p}
    root_children, error = _list_visible_subdirs(target)

    def _append(children: Sequence[tuple[str, str]], depth: int, seen_real: frozenset[str]) -> None:
        for child_path, child_name in children:
            norm = os.path.normpath(child_path)
            can_expand = depth < max_depth and _dir_has_subdirs(child_path)
            is_expanded = can_expand and norm in expanded_set
            entries.append(DirEntryInfo(
                path=child_path, name=child_name, depth=depth, expanded=is_expanded, has_children=can_expand,
            ))
            if is_expanded:
                try:
                    rp = os.path.realpath(child_path)
                except OSError:
                    continue
                if rp not in seen_real:
                    nested, _ = _list_visible_subdirs(child_path)
                    _append(nested, depth + 1, seen_real | {rp})

    try:
        root_real = frozenset({os.path.realpath(target)})
    except OSError:
        root_real = frozenset()
    _append(root_children, 0, root_real)
    return target, entries, error


def _row(action: str, key: str, display: str) -> str:
    return f"{action}\t{key}\t{display}"


def render_running(windows: Sequence[Sequence[str]]) -> list[str]:
    """Render running rows from (index, name, proj, bell, launcher[, tool]) tuples."""
    rows = [_row("HEAD", "", f"{DIM}{ui('menu.running_head')}{RESET}")]
    for entry in windows:
        index, name, proj, bell, launcher, tool = (list(entry) + [""] * 6)[:6]
        if launcher == "1" or (name == "menu" and not proj and not tool):
            continue
        mode = window_client_mode(tool, proj)
        tag = client_mode_label(mode)
        if bell == "1":
            mark = f"{BELL}🔔{RESET}"
        elif tool.startswith("direct-"):
            mark = "⚡"
        elif tool:
            mark = "◇"
        else:
            mark = "●"
        base = os.path.basename(proj)
        if base and tag:
            detail = f"{base} · [{tag}]"
        elif tag:
            detail = f"[{tag}]"
        else:
            detail = base
        rows.append(_row("WIN", index, f"{mark} {index}  {name}  {DIM}{detail}{RESET}"))
    if len(rows) == 1:
        rows.append(_row("HEAD", "", f"{DIM}{ui('menu.running_empty')}{RESET}"))
    return rows


def render_static(tools: Sequence[ToolInfo], projects: Sequence[ProjectInfo], tools_file: Path) -> list[str]:
    """Render the tools section (shell row, registered tools, direct launchers) and recent projects."""
    rows = [_row("HEAD", "", " "), _row("HEAD", "", f"{DIM}{ui('menu.tools_head')}{RESET}"),
            _row("SHELL", "", f"{ui('menu.shell_row')}  {DIM}{ui('menu.shell_hint')}{RESET}")]
    for tool in tools:
        if tool.is_warning:
            rows.append(_row("HEAD", "", f"{WARN}{ui('menu.tools_warning', reason=tool.label)}{RESET}"))
        elif tool.direct_agent:
            dkey = f"{tool.direct_agent}{UNIT_SEP}{tool.direct_sid}" if tool.direct_sid else tool.direct_agent
            rows.append(_row("DIRECT", dkey, f"⚡ {tool.label}"))
        else:
            rows.append(_row("TOOL", tool.name, f"◇ {tool.label}"))
    if not tools:
        rows.append(_row("HEAD", "", f"{DIM}{ui('menu.tools_empty', path=tools_file)}{RESET}"))
    existing_direct = {(t.direct_agent, t.direct_sid) for t in tools if t.direct_agent}
    for entry in direct_tool_entries():
        if (entry.direct_agent, entry.direct_sid) not in existing_direct:
            dkey = f"{entry.direct_agent}{UNIT_SEP}{entry.direct_sid}" if entry.direct_sid else entry.direct_agent
            rows.append(_row("DIRECT", dkey, f"⚡ {entry.label}"))
    rows += [_row("HEAD", "", " "), _row("HEAD", "", f"{DIM}{ui('menu.recent_head')}{RESET}")]
    for project in projects:
        badges = " ".join(f"[{client_mode_label(m)}]" for m in project.clients if client_mode_label(m))
        tag_str = f"  {badges}" if badges else ""
        rows.append(_row("RHERE", project.cwd, f"★ {os.path.basename(project.cwd)}{tag_str}  {DIM}{project.meta}{RESET}"))
    if not projects:
        rows.append(_row("HEAD", "", f"{DIM}{ui('menu.recent_empty')}{RESET}"))
    return rows


def render_dirs(bdir: str, *, home: str) -> list[str]:
    """Render the folder browser rows for bdir (falling back to home), with MKDIR first."""
    target = _nearest_existing_dir(bdir or home, home)
    rows = [_row("HEAD", "", " "), _row("HEAD", "", f"{DIM}{ui('menu.dirs_head', dir=target)}{RESET}"),
            _row("MKDIR", target, ui("menu.mkdir_row")),
            _row("NEW", target, ui("menu.new_here")),
            _row("RHERE", target, ui("menu.resume_here"))]
    _, entries, _ = scan_directories(target, home=home)
    for entry in entries:
        if entry.is_parent:
            rows.append(_row("DIR", entry.path, ui("row.parent_dir")))
        else:
            rows.append(_row("DIR", entry.path, f"📁 {entry.name}/"))
    return rows


def render_sessions(directory: str, sessions: Sequence[SessionInfo]) -> list[str]:
    """Render the session picker page for one directory."""
    rows = [_row("HEAD", "", f"{DIM}{ui('menu.sessions_head', name=os.path.basename(directory))}{RESET}"),
            _row("NEW", directory, ui("menu.new_here")), _row("BACK", "", ui("menu.sessions_back"))]
    for item in sessions:
        tag = client_mode_label(item.mode)
        if item.action == "WIN":
            mark = "⚡" if item.mode in ("claude-direct", "codex", "agy") else "●"
            detail = f"[{tag}] · {item.meta}" if tag else item.meta
            rows.append(_row("WIN", item.win_index, f"{mark} {item.title}  {DIM}{detail}{RESET}"))
        elif item.action == "DIRECT":
            label = tag or item.provider.upper()
            rows.append(_row(
                "DIRECT", f"{item.provider}{UNIT_SEP}{item.sid}",
                f"⚡ [{label}] {item.title}  {DIM}{item.meta}{RESET}",
            ))
        else:
            prefix = f"⚡ [{tag}] " if item.mode == "claude-direct" and tag else (f"[{tag}] " if tag else "")
            rows.append(_row("RESUMEID", f"{item.sid}{UNIT_SEP}{item.dir}", f"{prefix}{item.title}  {DIM}{item.meta}{RESET}"))
    if not sessions:
        rows.append(_row("HEAD", "", f"{DIM}{ui('menu.sessions_empty')}{RESET}"))
    return rows


def render_tool_data(tools: Sequence[ToolInfo]) -> list[str]:
    """Render `--data tools` lines: name, label, directory, command or `!` plus a reason."""
    return [f"!\t{t.label}" if t.is_warning else f"{t.name}\t{t.label}\t{t.dir}\t{t.cmd}" for t in tools]


def render_project_data(projects: Sequence[ProjectInfo]) -> list[str]:
    """Render `--data recent` lines: cwd, age metadata, newest session id."""
    return [f"{p.cwd}\t{p.meta}\t{p.newest_sid}" for p in projects]
