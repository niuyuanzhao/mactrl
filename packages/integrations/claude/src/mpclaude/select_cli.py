"""claude-select command-line dispatch with the legacy flag grammar and exit codes."""

from __future__ import annotations

import importlib
import os
import shutil
import sys
import time
from collections.abc import Callable, MutableMapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mpcore.paths import stable_python
from mpcore.process import ProcessResult, run_argv
from mpcore.tmux import TmuxTarget

from .select import tmux_context_is_live
from .select_model import DEFAULT_SOCKET, SelectContext, SelectTmux
from .select_ops import (
    ExecFn, compact_windows, enter_direct, enter_session, open_popup, open_session_window_modes, run_action, window_table,
)
from .select_picker import picker_rows, prompt_mkdir, prompt_remove, run_menu_entry
from .select_rows import (
    excluded_project_cwds, list_projects, list_sessions, read_tool_registry, render_dirs, render_project_data,
    render_running, render_sessions, render_static, render_tool_data,
)
from .select_watch import (
    InterpreterFollow, run_watch, runtime_dir, server_watcher_alive, start_local_watcher, sync_once, sync_tick,
)
from .titles import TitleResolver
from .tui_strings import ui
from .web_shell import (
    WebClientEnv, ensure_shell_session, note_web_client, shell_back, shell_exited, source_native_selection,
    toggle_shell,
)

USAGE = """usage: claude-select [--tmux]
       claude-select --menu | --switch [--dir <dir>] | --launcher
       claude-select --enter <dir> <new|resume> [<session-id>]
       claude-select --enter-direct <claude|codex|agy> <dir> [<session-id>]
       claude-select --list [<dir>] | --sessions <dir> | --picker-rows [full|running|dir]
       claude-select --data <recent|tools|running>
       claude-select --action <win|new|resume|tool|direct|shell|killwin|compact|detach> [args...]
       claude-select --popup [<client>] | --close-popup | --toggle-shell [<client>] | --shell-back [<client>]
       claude-select --shell | --shell-exited | --compact | --sync | --watch [<server-pid>]
       claude-select --mkdir <dir> | --xrm <ACTION> <KEY>
"""
ANCHOR_WAIT_TICKS = 40
ANCHOR_WAIT_S = 0.25


@dataclass(frozen=True)
class Invocation:
    """One parsed claude-select call: context, remaining args, environment, and exec hook."""

    ctx: SelectContext
    args: tuple[str, ...]
    env: MutableMapping[str, str]
    web: WebClientEnv
    exec_fn: ExecFn

    def arg(self, index: int, default: str = "") -> str:
        """Return the positional argument at index, or default when absent."""
        return self.args[index] if len(self.args) > index else default


def _emit(lines: Sequence[str] | str) -> None:
    text = lines if isinstance(lines, str) else "".join(line + "\n" for line in lines)
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.flush()


def _running_rows(ctx: SelectContext) -> list[str]:
    return render_running(window_table(ctx, ("#{window_index}", "#{window_name}", "#{@proj}", "#{window_bell_flag}",
                                             "#{@launcher}", "#{@tool}")))


def _cmd_list(inv: Invocation) -> int:
    ctx = inv.ctx
    tools = read_tool_registry(ctx.tools_file, home=ctx.home)
    projects = list_projects(ctx.claude_dir, excluded=excluded_project_cwds(inv.env), include_direct=True, home=ctx.home)
    _emit(_running_rows(ctx) + render_static(tools, projects, ctx.tools_file)
          + render_dirs(inv.arg(0) or str(ctx.home), home=str(ctx.home)))
    return 0


def _cmd_picker_rows(inv: Invocation) -> int:
    state = inv.env.get("CS_PICK_STATE", "")
    _emit(picker_rows(inv.ctx, inv.arg(0, "full"), state_dir=Path(state) if state else None,
                      sessions_dir=inv.env.get("CS_PICK_SESSIONS", "")))
    return 0


def _cmd_sessions(inv: Invocation) -> int:
    directory = inv.arg(0)
    sessions = list_sessions(
        TitleResolver(inv.ctx.claude_dir), directory, open_session_window_modes(inv.ctx),
        include_direct=True, home=inv.ctx.home,
    )
    _emit(render_sessions(directory, sessions))
    return 0


def _cmd_data(inv: Invocation) -> int:
    ctx, kind = inv.ctx, inv.arg(0)
    if kind == "recent":
        _emit(render_project_data(list_projects(
            ctx.claude_dir, excluded=excluded_project_cwds(inv.env), include_direct=True, home=ctx.home,
        )))
        return 0
    if kind == "tools":
        _emit(render_tool_data(read_tool_registry(ctx.tools_file, home=ctx.home)))
        return 0
    if kind == "running":
        fields = "\t".join(("#{window_index}", "#{window_name}", "#{@proj}", "#{@sid}", "#{window_bell_flag}",
                            "#{window_active}", "#{@launcher}", "#{@tool}"))
        text = ctx.tmux.out("list-windows", "-t", f"={ctx.session}:", "-F", fields)
        if text is None:
            return 1
        _emit(text)
        return 0
    return 2


def _cmd_action(inv: Invocation) -> int:
    return run_action(inv.ctx, inv.args, env=inv.env)


def _cmd_watch(inv: Invocation) -> int:
    return run_watch(inv.ctx, inv.arg(0), root=runtime_dir(inv.env), tick=sync_tick(inv.ctx),
                     follow=InterpreterFollow())


def _cmd_popup(inv: Invocation) -> int:
    return open_popup(inv.ctx, inv.arg(0), env=inv.env, exec_fn=inv.exec_fn)


def _cmd_close_popup(inv: Invocation) -> int:
    inv.ctx.close_menu_panes()
    return 0


def _cmd_toggle_shell(inv: Invocation) -> int:
    return toggle_shell(inv.ctx, inv.arg(0), pane=inv.env.get("TMUX_PANE", ""), env=inv.env)


def _cmd_shell_back(inv: Invocation) -> int:
    return shell_back(inv.ctx, inv.arg(0), pane=inv.env.get("TMUX_PANE", ""))


def _cmd_shell_exited(inv: Invocation) -> int:
    ctx = inv.ctx
    socket_path = inv.env.get("TMUX", "").split(",", 1)[0]
    if socket_path:
        try:
            ctx = replace(ctx, tmux=SelectTmux(ctx.tmux.tmux_bin, socket_path=socket_path))
        except ValueError:
            return 0
    shell_exited(ctx)
    return 0


def _server_up(ctx: SelectContext) -> bool:
    return ctx.tmux.ok("display-message", "-p", "#{pid}")


def _anchor_modules() -> tuple[Any, Any] | None:
    """Lazily load the supervisor's host probe module (uses mpcore.process directly)."""
    try:
        host = importlib.import_module("mpclaude.session_supervisor_host")
        return host, host
    except ImportError:
        return None


def _launchd_pid(probe: Any, label: str) -> int | None:
    try:
        return probe.launchd_pid(label)
    except Exception:  # SessionError: launchctl could not answer; treat the job as not running.
        return None


def _ensure_anchor(ctx: SelectContext, env: MutableMapping[str, str]) -> str:
    """Start or verify the tmux server under its LaunchAgent anchor; return a warning or ''.

    Only the default `claude` socket is managed unless MPCLAUDE_ANCHOR_LABELS names the
    jobs explicitly: a private socket is never ours to signal or to judge.
    """
    explicit = "MPCLAUDE_ANCHOR_LABELS" in env
    if not explicit and (ctx.tmux.socket_path or ctx.tmux.socket_name != DEFAULT_SOCKET):
        return ""
    modules = _anchor_modules()
    if modules is None:
        return ""
    anchors, host = modules
    probe = host.host_from_env(env, tmux_bin=ctx.tmux.tmux_bin, tmux_socket=ctx.tmux.socket_name)
    labels = list(probe.anchor_labels)
    if not labels:
        return ""
    if not _server_up(ctx):
        label = labels[0]
        domain = f"gui/{os.getuid()}/{label}"
        verb = ["kill", "SIGHUP", domain] if _launchd_pid(probe, label) else ["kickstart", domain]
        run_argv(["launchctl", *verb], timeout=5.0)
        for _ in range(ANCHOR_WAIT_TICKS):
            if _server_up(ctx):
                return ""
            time.sleep(ANCHOR_WAIT_S)
        return ui("cli.anchor_not_started", label=label)
    text = (ctx.tmux.out("display-message", "-p", "#{pid}") or "").strip()
    try:
        table = anchors.process_table()
    except RuntimeError:
        table = None
    owner = anchors.tmux_tree_owner(int(text) if text.isdigit() and int(text) > 0 else None,
                                    [_launchd_pid(probe, label) for label in labels],
                                    responsible=anchors.responsible_pid, table=table)
    if owner.state != "unanchored":
        return ""
    return ui("cli.anchor_unanchored", name=owner.charged_name or "?", pid=owner.charged_pid or "?", label=labels[0])


def _client_features(env: MutableMapping[str, str]) -> list[str]:
    features = env.get("TMUX_CLIENT_FEATURES", "")
    return ["-T", features] if features else []


def _cmd_shell(inv: Invocation) -> int:
    ctx = inv.ctx
    if not ctx.tmux.socket_path and ctx.tmux.socket_name == DEFAULT_SOCKET and not _server_up(ctx):
        _ensure_anchor(ctx, inv.env)
    if not ensure_shell_session(ctx, inv.env):
        return 1
    note_web_client(ctx, inv.web)
    source_native_selection(ctx, inv.web)
    argv = ctx.tmux.argv(*_client_features(inv.env), "attach-session", "-t", f"={ctx.shell_session}")
    inv.exec_fn(argv[0], argv)
    return 1


def _cmd_compact(inv: Invocation) -> int:
    return 0 if compact_windows(inv.ctx) else 1


def _cmd_sync(inv: Invocation) -> int:
    sync_once(inv.ctx)
    return 0


def _cmd_mkdir(inv: Invocation) -> int:
    return prompt_mkdir(inv.arg(0) or str(inv.ctx.home))


def _cmd_xrm(inv: Invocation) -> int:
    return prompt_remove(inv.ctx, inv.arg(0), inv.arg(1))


def _cmd_help(inv: Invocation) -> int:
    _emit(USAGE)
    return 0


EARLY_COMMANDS: dict[str, Callable[[Invocation], int]] = {
    "--list": _cmd_list, "--picker-rows": _cmd_picker_rows, "--sessions": _cmd_sessions, "--data": _cmd_data,
    "--action": _cmd_action, "--watch": _cmd_watch, "--popup": _cmd_popup, "--close-popup": _cmd_close_popup,
    "--toggle-shell": _cmd_toggle_shell, "--shell-back": _cmd_shell_back, "--shell-exited": _cmd_shell_exited,
    "--shell": _cmd_shell, "--compact": _cmd_compact, "--sync": _cmd_sync, "--mkdir": _cmd_mkdir, "--xrm": _cmd_xrm, "--help": _cmd_help,
    "-h": _cmd_help,
}


class _PaneProbe:
    """Pane-bound display-message adapter over a tmux socket path for tmux_context_is_live."""

    def __init__(self, tmux: SelectTmux, pane: str) -> None:
        self.target = TmuxTarget(socket=tmux.socket_path or tmux.socket_name, pane=pane)
        self._tmux = tmux

    def display_message(self, fmt: str) -> ProcessResult:
        """Run display-message -p for the bound pane, matching TmuxClient.display_message."""
        return self._tmux.run("display-message", "-p", "-t", self.target.pane or "", "--", fmt)


def _drop_stale_tmux_env(ctx: SelectContext, env: MutableMapping[str, str]) -> None:
    if not env.get("TMUX") or not (os.isatty(0) or os.isatty(1)):
        return
    socket_path = env.get("TMUX", "").split(",", 1)[0]
    try:
        probe = _PaneProbe(SelectTmux(ctx.tmux.tmux_bin, socket_path=socket_path), env.get("TMUX_PANE", ""))
        tty: str | None = os.ttyname(0)
    except (ValueError, OSError):
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        return
    tmux_context_is_live(env, tty, tmux_client=probe)  # type: ignore[arg-type]


def _enter_tmux(inv: Invocation) -> int:
    ctx = inv.ctx
    if not (os.path.isabs(ctx.tmux.tmux_bin) and os.access(ctx.tmux.tmux_bin, os.X_OK)):
        print(ui("cli.no_tmux"), file=sys.stderr)
        return 1
    warning = _ensure_anchor(ctx, inv.env)
    if warning:
        print(f"\x1b[1;93m⚠ {warning}\x1b[0m", file=sys.stderr)
        time.sleep(3)
    note_web_client(ctx, inv.web)
    conf = ["-f", str(ctx.tmux_conf)] if ctx.tmux_conf else []
    argv = ctx.tmux.argv(*_client_features(inv.env), *conf, "new-session", "-A", "-D", "-s", ctx.session, "-n",
                         "menu", "--", *ctx.self_command("--launcher"))
    inv.exec_fn(argv[0], argv)
    return 1


def _dependency_hints(command: str, env: MutableMapping[str, str]) -> None:
    if not shutil.which("claude", path=env.get("PATH")):
        print(ui("cli.no_claude"), file=sys.stderr)
    if command != "--enter" and not shutil.which("fzf", path=env.get("PATH")):
        print(ui("cli.no_fzf"), file=sys.stderr)


def _cmd_launcher(inv: Invocation) -> int:
    window = (inv.ctx.tmux.out("display-message", "-p", "#{window_id}") or "").strip()
    if window.startswith("@"):
        inv.ctx.tmux.ok("set-option", "-w", "-t", window, "@launcher", "1")
    return run_menu_entry(inv.ctx, "loop", inv.args, env=inv.env, exec_fn=inv.exec_fn)


def _cmd_menu(inv: Invocation) -> int:
    if not server_watcher_alive(inv.ctx, runtime_dir(inv.env)):
        start_local_watcher(sync_tick(inv.ctx))
    return run_menu_entry(inv.ctx, "loop", inv.args, env=inv.env, exec_fn=inv.exec_fn)


def _cmd_switch(inv: Invocation) -> int:
    return run_menu_entry(inv.ctx, "once", inv.args, env=inv.env, exec_fn=inv.exec_fn)


def _cmd_enter(inv: Invocation) -> int:
    return enter_session(inv.ctx, inv.arg(0), inv.arg(1), inv.arg(2), env=inv.env)


def _cmd_enter_direct(inv: Invocation) -> int:
    return enter_direct(inv.ctx, inv.arg(0), inv.arg(1), inv.arg(2), env=inv.env)


TMUX_COMMANDS: dict[str, Callable[[Invocation], int]] = {
    "--launcher": _cmd_launcher, "--menu": _cmd_menu, "--switch": _cmd_switch, "--enter": _cmd_enter,
    "--enter-direct": _cmd_enter_direct,
}


def _cmd_default(inv: Invocation) -> int:
    if open_popup(inv.ctx, "", env=inv.env, exec_fn=inv.exec_fn) == 0:
        return 0
    if inv.ctx.tmux.ok("select-window", "-t", f"={inv.ctx.session}:menu"):
        return 0
    print(ui("cli.default_hint"))
    return 0


def main(
    argv: Sequence[str] | None = None, *, env: MutableMapping[str, str] | None = None,
    runner: Callable[..., object] | None = None, exec_fn: ExecFn = os.execv,
) -> int:
    """Dispatch one claude-select invocation and return its exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if env is None else env
    web = WebClientEnv.take_from(environ)
    environ.setdefault("MP_PYTHON", stable_python())
    try:
        ctx = SelectContext.from_env(environ, runner=runner)  # type: ignore[arg-type]
    except ValueError as exc:
        print(ui("cli.bad_context", error=exc), file=sys.stderr)
        return 2
    command = args[0] if args else ""
    inv = Invocation(ctx=ctx, args=tuple(args[1:]), env=environ, web=web, exec_fn=exec_fn)
    early = EARLY_COMMANDS.get(command)
    if early is not None:
        return early(inv)
    _drop_stale_tmux_env(ctx, environ)
    if command in ("", "--tmux") and not environ.get("TMUX"):
        return _enter_tmux(inv)
    _dependency_hints(command, environ)
    return TMUX_COMMANDS.get(command, _cmd_default)(inv)
