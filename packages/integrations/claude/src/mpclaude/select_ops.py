"""claude-select tmux window operations: name sync, open/resume/tool windows, launcher, popup."""

from __future__ import annotations

import importlib
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from .direct_agents import (
    CONTINUE_LAST, DIRECT_AGENTS, RESUME_PICKER, direct_session_title, is_direct_agent, is_valid_direct_sid,
    record_launch_mode, run_direct_agent, window_client_mode,
)
from .select_model import (
    SOCKET_PATH_ENV, SelectContext, WindowInfo, has_control_chars, valid_client, valid_window_id, valid_window_index,
)
from .select_rows import read_tool_registry
from .settings import load_settings
from .titles import TitleResolver, split_halves, window_label
from .tui_strings import ui
from .web_shell import open_shell, switch_client_to_code_if_shell

ExecFn = Callable[[str, Sequence[str]], object]

WINDOW_FIELDS = ("#{window_index}", "#{window_name}", "#{@proj}", "#{@sid}", "#{window_bell_flag}",
                 "#{window_active}", "#{@launcher}", "#{@tool}")
SYNC_FIELDS = ("#{window_index}", "#{@sid}", "#{window_name}", "#{@proj}", "#{@a0}", "#{@a1}", "#{@i0}",
               "#{@i1}", "#{@tmt}", "#{@tool}")
POPUP_ENV_KEYS = (SOCKET_PATH_ENV, "CLAUDE_SELECT_TMUX_SOCK", "CLAUDE_SELECT_UI", "CLAUDE_SELECT_SELF",
                  "CLAUDE_SELECT_TOOLS_FILE", "CLAUDE_SELECT_REPO", "CLAUDE_SELECT_TMUX_CONF", "CLAUDE_CONFIG_DIR",
                  "CLAUDE_SELECT_PYTHON", "CLAUDE_SELECT_TEST_SHELL", "MPCLAUDE_STATE_DIR", "MACTRL_STATE_DIR",
                  "MP_PYTHON", "HOME")
CLAIM_CANDIDATES = 3
_SAFE_SID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}\Z")
_TOOL_SCRIPT = (
    'REPO=$1 _cs_name=$2 _cs_dir=$3 _cs_cmd=$4 _cs_fmt=$5; shift 5; '
    'cd "$_cs_dir" && { unset COLUMNS LINES; eval "$_cs_cmd"; } || '
    '{ printf "$_cs_fmt" "$_cs_name" "$?"; read -r _cs_junk; }'
)


def window_table(ctx: SelectContext, fields: Sequence[str]) -> list[list[str]]:
    """Return list-windows rows for the code session split into len(fields) columns."""
    text = ctx.tmux.out("list-windows", "-t", f"={ctx.session}:", "-F", "\t".join(fields)) or ""
    width = len(fields)
    return [(line.split("\t") + [""] * width)[:width] for line in text.splitlines() if line]


def list_windows(ctx: SelectContext, resolver: TitleResolver) -> list[WindowInfo]:
    """Return work windows (no launcher or legacy menu window) with resolved titles."""
    windows: list[WindowInfo] = []
    for idx, name, proj, sid, bell, active, launcher, tool in window_table(ctx, WINDOW_FIELDS):
        idx, proj, sid, tool = idx.strip(), proj.strip(), sid.strip(), tool.strip()
        if launcher.strip() == "1" or (name == "menu" and not proj and not tool):
            continue
        title = resolver.resolve(sid, name) if sid else name
        windows.append(WindowInfo(index=idx, name=name, proj=proj, sid=sid, bell=bell.strip() == "1",
                                  active=active.strip() == "1", title=title or name, tool=tool))
    return windows


def open_session_windows(ctx: SelectContext) -> dict[str, str]:
    """Map session ids that are open in code windows to their window index."""
    return {sid: idx for idx, sid in window_table(ctx, ("#{window_index}", "#{@sid}")) if sid}


def open_session_window_modes(ctx: SelectContext) -> dict[str, tuple[str, str]]:
    """Map open @sid and @direct_sid values to (window_index, client_mode)."""
    found: dict[str, tuple[str, str]] = {}
    rows = window_table(ctx, ("#{window_index}", "#{@sid}", "#{@direct_sid}", "#{@tool}", "#{@proj}"))
    for idx, sid, direct_sid, tool, proj in rows:
        idx, sid, direct_sid, tool, proj = idx.strip(), sid.strip(), direct_sid.strip(), tool.strip(), proj.strip()
        mode = window_client_mode(tool, proj, sid)
        if sid:
            found.setdefault(sid, (idx, mode))
        if direct_sid:
            found.setdefault(direct_sid, (idx, mode))
    return found


def _claim_title(
    resolver: TitleResolver, proj: str, *, taken_sids: set[str] | None = None,
) -> tuple[str | None, str | None, str | None]:
    skip = taken_sids or set()
    for transcript in resolver.project_transcripts(proj)[:CLAIM_CANDIDATES]:
        sid = os.path.basename(transcript)[:-6]
        if sid in skip:
            continue
        title, _ = resolver.session_title(transcript, sid)
        if title:
            observed = resolver.gate(sid)
            return title, sid, observed[1] if observed else None
    return None, None, None


def plan_name_updates(rows: Sequence[Sequence[str]], resolver: TitleResolver) -> list[tuple[str, ...]]:
    """Plan window renames and @a0/@a1/@i0/@i1/@sid/@tmt option writes from SYNC_FIELDS rows.

    Windows with @sid are skipped unless the transcript or job-state mtime token changed;
    Claude windows without @sid claim the newest unclaimed titled session of their @proj
    when the window name still carries the project slug. Non-Claude tool/direct windows
    (codex, agy, registered tools) never claim Claude transcripts, but still get missing
    two-row tab halves populated from their window name.
    """
    taken_sids = {row[1] for row in rows if len(row) > 1 and row[1]}
    updates: list[tuple[str, ...]] = []
    for row in rows:
        idx, sid, name, proj, a0_old, a1_old, i0_old, i1_old, tmt, tool = (list(row) + [""] * 10)[:10]
        if tool and tool != "direct-claude":
            if name and not all((a0_old, a1_old, i0_old, i1_old)):
                want = window_label(name)
                if want:
                    for key, value, old in zip(
                        ("@a0", "@a1", "@i0", "@i1"), split_halves(want)[:4], (a0_old, a1_old, i0_old, i1_old)
                    ):
                        if value != old:
                            updates.append(("setopt", idx, key, value))
            continue
        title: str | None = None
        set_sid: str | None = None
        new_tmt: str | None = None
        if sid:
            observed = resolver.gate(sid)
            if observed is None:
                continue
            transcript, new_tmt = observed
            if new_tmt == tmt:
                continue
            title, _ = resolver.session_title(transcript, sid)
        elif proj and os.path.isdir(proj):
            if _slug_of(proj) and _slug_of(proj) in name:
                title, set_sid, new_tmt = _claim_title(resolver, proj, taken_sids=taken_sids)
        if not title:
            continue
        want = window_label(title)
        if not want:
            continue
        halves = split_halves(want)[:4]
        if want != name:
            updates.append(("rename", idx, want))
        for key, value, old in zip(("@a0", "@a1", "@i0", "@i1"), halves, (a0_old, a1_old, i0_old, i1_old)):
            if value != old:
                updates.append(("setopt", idx, key, value))
        if set_sid and set_sid != sid:
            taken_sids.add(set_sid)
            updates.append(("setsid", idx, set_sid))
        if new_tmt and new_tmt != tmt:
            updates.append(("setopt", idx, "@tmt", new_tmt))
    return updates


def sync_names(ctx: SelectContext, resolver: TitleResolver | None = None) -> int:
    """Copy session titles onto code window names and tab halves; return updates applied."""
    rows = window_table(ctx, SYNC_FIELDS)
    if not rows:
        return 0
    row_meta = {row[0]: (row[3], row[9] if len(row) > 9 else "") for row in rows if len(row) > 3}
    applied = 0
    for update in plan_name_updates(rows, resolver or TitleResolver(ctx.claude_dir)):
        target = f"={ctx.session}:{update[1]}"
        if not valid_window_index(update[1]):
            continue
        if update[0] == "rename":
            ok = ctx.tmux.ok("rename-window", "-t", target, "--", update[2])
        elif update[0] == "setsid":
            ok = ctx.tmux.ok("set-option", "-w", "-t", target, "--", "@sid", update[2])
            if ok and update[1] in row_meta:
                proj, tool = row_meta[update[1]]
                mode = "claude-direct" if tool == "direct-claude" else "claude-gw"
                record_launch_mode(mode, proj, update[2], home=ctx.home)
        else:
            ok = ctx.tmux.ok("set-option", "-w", "-t", target, "--", update[2], update[3])
        applied += int(ok)
    return applied


def _slug_of(path: str) -> str:
    """Return the default window name for a directory: basename with unsafe chars as `_`, 30 max."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", os.path.basename(path))[:30]


def _unique_window_name(ctx: SelectContext, base: str) -> str:
    """Return base, or base-2, base-3... so no code window shares the name."""
    root = base or "session"
    existing = {row[0] for row in window_table(ctx, ("#{window_name}",))}
    candidate, n = root, 2
    while candidate in existing:
        candidate, n = f"{root}-{n}", n + 1
    return candidate


def _close_launcher_if_present(ctx: SelectContext) -> None:
    """Kill temporary @launcher=1 windows once a real work window exists."""
    for wid, launcher in window_table(ctx, ("#{window_id}", "#{@launcher}")):
        if launcher == "1" and valid_window_id(wid):
            ctx.tmux.ok("kill-window", "-t", wid)


def _ensure_launcher_before_empty(ctx: SelectContext, leaving: str) -> None:
    """Open a @launcher=1 menu window first when `leaving` is the session's last window."""
    for idx, wid in window_table(ctx, ("#{window_index}", "#{window_id}")):
        if idx != leaving and wid != leaving:
            return
    created = (ctx.tmux.out("new-window", "-t", f"={ctx.session}:", "-n", "menu", *ctx.spawn_env_args(), "-P",
                            "-F", "#{window_id}", "--", *ctx.self_command("--launcher")) or "").strip()
    if valid_window_id(created):
        ctx.tmux.ok("set-option", "-w", "-t", created, "@launcher", "1")


def _new_work_window(ctx: SelectContext, name: str, argv: Sequence[str], *, cwd: str | None = None) -> str:
    location = ["-c", cwd] if cwd else []
    created = ctx.tmux.out("new-window", "-t", f"={ctx.session}:", "-n", name, *location, *ctx.spawn_env_args(),
                           "-P", "-F", "#{window_index}", "--", *argv)
    idx = (created or "").strip()
    return idx if valid_window_index(idx) else ""


def open_new(ctx: SelectContext, directory: str) -> bool:
    """Open a window running `--enter <dir> new`; its real @sid is filled in by the supervisor."""
    if not os.path.isdir(directory) or has_control_chars(directory):
        return False
    idx = _new_work_window(ctx, _unique_window_name(ctx, _slug_of(directory)),
                           ctx.self_command("--enter", directory, "new"), cwd=directory)
    if not idx:
        return False
    ctx.tmux.ok("set-option", "-w", "-t", f"={ctx.session}:{idx}", "--", "@proj", directory)
    record_launch_mode("claude-gw", directory, home=ctx.home)
    _close_launcher_if_present(ctx)
    return True


def open_resume(ctx: SelectContext, sid: str, directory: str) -> bool:
    """Open a window resuming one session id with `--enter <dir> resume <id>`."""
    if not sid or not _SAFE_SID_RE.fullmatch(sid) or not os.path.isdir(directory) or has_control_chars(directory):
        return False
    idx = _new_work_window(ctx, _unique_window_name(ctx, _slug_of(directory)),
                           ctx.self_command("--enter", directory, "resume", sid), cwd=directory)
    if not idx:
        return False
    ctx.tmux.ok("set-option", "-w", "-t", f"={ctx.session}:{idx}", "--", "@proj", directory)
    ctx.tmux.ok("set-option", "-w", "-t", f"={ctx.session}:{idx}", "--", "@sid", sid)
    record_launch_mode("claude-gw", directory, sid, home=ctx.home)
    _close_launcher_if_present(ctx)
    return True


def open_tool(ctx: SelectContext, name: str) -> bool:
    """Switch to a registered tool's window (by @tool) or open it; failures keep the window open."""
    tool = next((t for t in read_tool_registry(ctx.tools_file, home=ctx.home)
                 if not t.is_warning and t.name == name), None)
    if tool is None:
        return False
    for idx, tag, proj, wname in window_table(ctx, ("#{window_index}", "#{@tool}", "#{@proj}", "#{window_name}")):
        if tag == tool.name or (not tag and not proj and wname == tool.name):
            return ctx.tmux.ok("select-window", "-t", f"={ctx.session}:{idx}")
    argv = ["/bin/sh", "-c", _TOOL_SCRIPT, "sh", str(ctx.tools_repo), tool.name, tool.dir, tool.cmd,
            ui("banner.tool_failed")]
    idx = _new_work_window(ctx, tool.name, argv)
    if not idx:
        return False
    ctx.tmux.ok("set-option", "-w", "-t", f"={ctx.session}:{idx}", "@tool", tool.name)
    _close_launcher_if_present(ctx)
    return True


def open_direct(ctx: SelectContext, agent: str, directory: str, sid: str = "") -> bool:
    """Open a work window running a direct-subscription CLI (claude, codex, agy) bypassing UCP."""
    if not is_direct_agent(agent) or not os.path.isdir(directory) or has_control_chars(directory):
        return False
    spec = DIRECT_AGENTS[agent]
    if not is_valid_direct_sid(sid):
        return False
    concrete_sid = sid if (sid and sid not in (CONTINUE_LAST, RESUME_PICKER)) else ""
    base_name = f"{spec.window_prefix}-{_slug_of(directory)}"
    if not spec.supports_claude_resume and concrete_sid:
        resolved = direct_session_title(agent, concrete_sid, home=ctx.home)
        if resolved:
            base_name = window_label(resolved) or base_name
    wname = _unique_window_name(ctx, base_name)
    argv = ctx.self_command("--enter-direct", agent, directory, *([sid] if sid else []))
    idx = _new_work_window(ctx, wname, argv, cwd=directory)
    if not idx:
        return False
    target = f"={ctx.session}:{idx}"
    ctx.tmux.ok("set-option", "-w", "-t", target, "--", "@proj", directory)
    ctx.tmux.ok("set-option", "-w", "-t", target, "--", "@tool", f"direct-{agent}")
    if spec.supports_claude_resume:
        record_launch_mode("claude-direct", directory, concrete_sid, home=ctx.home)
        if concrete_sid:
            ctx.tmux.ok("set-option", "-w", "-t", target, "--", "@sid", concrete_sid)
    else:
        if concrete_sid:
            ctx.tmux.ok("set-option", "-w", "-t", target, "--", "@direct_sid", concrete_sid)
        want = window_label(wname)
        if want:
            for key, value in zip(("@a0", "@a1", "@i0", "@i1"), split_halves(want)[:4]):
                ctx.tmux.ok("set-option", "-w", "-t", target, "--", key, value)
    _close_launcher_if_present(ctx)
    return True


def compact_windows(ctx: SelectContext) -> bool:
    """Renumber all windows in the code session sequentially from base-index (tmux move-window -r)."""
    return ctx.tmux.ok("move-window", "-r", "-t", f"={ctx.session}")


def kill_window(ctx: SelectContext, target: str) -> bool:
    """Close one work window by index, refusing launcher and legacy menu windows."""
    if not valid_window_index(target):
        return False
    info = ctx.tmux.out("display-message", "-t", f"={ctx.session}:{target}", "-p",
                        "#{window_id}\t#{window_name}\t#{@proj}\t#{@launcher}")
    if not info or not info.strip():
        return False
    wid, name, proj, launcher = (info.rstrip("\n").split("\t") + [""] * 4)[:4]
    if launcher == "1" or (name == "menu" and not proj) or not valid_window_id(wid):
        return False
    _ensure_launcher_before_empty(ctx, wid)
    return ctx.tmux.ok("kill-window", "-t", wid)


def popup_geometry(window_width: int, window_height: int) -> tuple[str, str, str, str]:
    """Return (width, height, x, y): full screen below 96 columns, else centered full-height <=200 cols."""
    if window_width < 96:
        return "100%", "100%", "0", "0"
    maxw, maxh = window_width - 4, window_height - 4
    if maxw < 96:
        maxw = window_width
    maxw = min(maxw, 200)
    if maxh < 20:
        maxh = window_height
    return str(maxw), str(maxh), str(max(0, (window_width - maxw) // 2)), str(max(0, (window_height - maxh) // 2))


def _int_or(value: str, default: int) -> int:
    return int(value) if value.isdigit() else default


def open_popup(
    ctx: SelectContext, client: str = "", *, env: Mapping[str, str] | None = None, exec_fn: ExecFn = os.execv,
) -> int:
    """Toggle the floating menu pane for a client's session (new-pane -O, display-popup fallback)."""
    source = os.environ if env is None else env
    if client and not valid_client(client):
        return 1
    session = (ctx.client_session(client) if client else "") or ctx.session
    if ctx.close_menu_panes(session):
        return 0
    if client:
        info = ctx.tmux.out("display-message", "-t", client, "-p",
                            "#{client_width}\t#{client_height}\t#{window_width}\t#{window_height}\t#{window_id}"
                            "\t#{@launcher}") or ""
        cw, ch, ww, wh, wid, launcher = (info.rstrip("\n").split("\t") + [""] * 6)[:6]
    else:
        listing = ctx.tmux.out("list-clients", "-t", f"={ctx.session}", "-F",
                               "#{client_name}\t#{client_width}\t#{client_height}\t#{window_width}"
                               "\t#{window_height}\t#{window_id}\t#{@launcher}") or ""
        first = listing.splitlines()[0] if listing.splitlines() else ""
        client, cw, ch, ww, wh, wid, launcher = (first.split("\t") + [""] * 7)[:7]
    if not client or not valid_client(client):
        return 1
    if launcher == "1":
        return 0
    cwi = _int_or(cw, 140)
    chi = _int_or(ch, 40)
    width, height, x, y = popup_geometry(_int_or(ww, cwi), _int_or(wh, chi - 2 if chi > 2 else chi))
    env_args: list[str] = []
    for key in POPUP_ENV_KEYS:
        value = source.get(key, "")
        if value and not has_control_chars(value):
            env_args += ["-e", f"{key}={value}"]
    env_args += ["-e", f"CLAUDE_SELECT_CLIENT={client}"]
    command = ctx.self_command("--switch")
    target = wid if valid_window_id(wid) else f"={ctx.session}:"
    pane = (ctx.tmux.out("new-pane", "-t", target, "-O", "-C", "-A", "-B", "none", *env_args, "-x", width,
                         "-y", height, "-X", x, "-Y", y, "-P", "-F", "#{pane_id}", "--", *command) or "").strip()
    if pane:
        ctx.tmux.ok("set-option", "-p", "-t", pane, "@menu_pane", "1")
        return 0
    ctx.tmux.ok("display-popup", "-C", "-c", client)
    argv = ctx.tmux.argv("display-popup", "-c", client, "-E", "-B", *env_args, "-w", width, "-h", height,
                         "--", *command)
    exec_fn(argv[0], argv)
    return 1


def run_action(ctx: SelectContext, args: Sequence[str], *, env: Mapping[str, str] | None = None) -> int:
    """Execute `--action <win|new|resume|tool|direct|shell|killwin|compact|detach> ...` with legacy exit codes."""
    source = os.environ if env is None else env
    client = source.get("CLAUDE_SELECT_CLIENT", "")
    pane = source.get("TMUX_PANE", "")
    verb = args[0] if args else ""
    first = args[1] if len(args) > 1 else ""
    if verb == "win":
        if not valid_window_index(first) or not ctx.tmux.ok("select-window", "-t", f"={ctx.session}:{first}"):
            return 1
        return switch_client_to_code_if_shell(ctx, client, pane=pane)
    if verb == "new":
        return switch_client_to_code_if_shell(ctx, client, pane=pane) if open_new(ctx, first) else 1
    if verb == "resume":
        second = args[2] if len(args) > 2 else ""
        return switch_client_to_code_if_shell(ctx, client, pane=pane) if open_resume(ctx, first, second) else 1
    if verb == "tool":
        return switch_client_to_code_if_shell(ctx, client, pane=pane) if first and open_tool(ctx, first) else 1
    if verb == "direct":
        second = args[2] if len(args) > 2 else str(ctx.home)
        third = args[3] if len(args) > 3 else ""
        return switch_client_to_code_if_shell(ctx, client, pane=pane) if open_direct(ctx, first, second, third) else 1
    if verb == "shell":
        return open_shell(ctx, client, env=source)
    if verb == "killwin":
        return 0 if kill_window(ctx, first) else 1
    if verb == "compact":
        return 0 if compact_windows(ctx) else 1
    if verb == "detach":
        return 0 if ctx.tmux.ok("detach-client") else 1
    return 2


def _proxy_env(claude_dir: Path, env: Mapping[str, str]) -> dict[str, str]:
    try:
        settings = load_settings(claude_dir / "settings.json")
    except (OSError, ValueError):
        return {}
    block = settings.get("env")
    if not isinstance(block, dict):
        return {}
    keys = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
    return {k: block[k] for k in keys if isinstance(block.get(k), str) and block[k] and not env.get(k)}


def _supervisor_argv(env: Mapping[str, str]) -> list[str]:
    """Supervisor command prefix: CLAUDE_SELECT_SUPERVISOR, else the session supervisor's own entry argv."""
    configured = env.get("CLAUDE_SELECT_SUPERVISOR", "").strip()
    if configured:
        return shlex.split(configured)
    host = importlib.import_module("mpclaude.session_supervisor_host")
    return host.entry_argv(env)


def _finish_window_exit(ctx: SelectContext, source: Mapping[str, str], rc: int, read_line: Callable[[], str]) -> int:
    if rc:
        print(ui("banner.enter_failed", rc=rc), flush=True)
        read_line()
    pane = source.get("TMUX_PANE", "")
    my_window = (ctx.tmux.out("display-message", "-p", "-t", pane, "#{window_id}") or "").strip() if pane else ""
    if valid_window_id(my_window):
        _ensure_launcher_before_empty(ctx, my_window)
    ctx.tmux.ok("select-window", "-t", f"={ctx.session}:menu")
    return 0


def enter_session(
    ctx: SelectContext, path: str, mode: str, sid: str = "", *, env: Mapping[str, str] | None = None,
    run: Callable[[Sequence[str], Mapping[str, str], str], int] | None = None,
    read_line: Callable[[], str] = sys.stdin.readline,
) -> int:
    """Window command: run the supervisor `enter`, hold the window on failure, keep the session alive."""
    source = dict(os.environ if env is None else env)
    cwd = path if os.path.isdir(path) else str(ctx.home)
    child_env = dict(source, **_proxy_env(ctx.claude_dir, source))
    if "TMUX" in child_env:
        child_env.setdefault("COLORTERM", "truecolor")
        child_env.setdefault("CLAUDE_CODE_TMUX_TRUECOLOR", "1")
    prefix = _supervisor_argv(source)
    if mode not in ("new", "resume") or (sid and not _SAFE_SID_RE.fullmatch(sid)):
        rc = 2
        print(ui("cli.bad_enter", mode=mode), file=sys.stderr)
    else:
        argv = [*prefix, "enter", "--cwd", cwd, "--mode", mode, *(["--session-id", sid] if sid else [])]
        rc = (run or _run_foreground)(argv, child_env, cwd)
    return _finish_window_exit(ctx, source, rc, read_line)


def enter_direct(
    ctx: SelectContext, agent: str, path: str, sid: str = "", *, env: Mapping[str, str] | None = None,
    run: Callable[[Sequence[str], Mapping[str, str], str], int] | None = None,
    read_line: Callable[[], str] = sys.stdin.readline,
) -> int:
    """Window command: launch a direct-subscription CLI (claude/codex/agy) without gateway routing."""
    source = dict(os.environ if env is None else env)
    cwd = path if os.path.isdir(path) else str(ctx.home)
    rc = run_direct_agent(agent, cwd, claude_dir=ctx.claude_dir, env=source, sid=sid, run=run)
    return _finish_window_exit(ctx, source, rc, read_line)


def _run_foreground(argv: Sequence[str], env: Mapping[str, str], cwd: str) -> int:
    # The supervisor attaches to the pane TTY, so it needs inherited stdio and the
    # controlling terminal; run_argv's piped, new-session execution cannot host it.
    return subprocess.run(list(argv), env=dict(env), cwd=cwd, check=False).returncode
