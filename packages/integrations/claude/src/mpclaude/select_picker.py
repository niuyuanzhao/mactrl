"""claude-select menu loops: Textual TUI first, fzf picker fallback, confirm prompts, hot reload."""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from mpcore.fs import write_file_locked
from mpcore.paths import stable_python

from .select_model import SelectContext, valid_window_index
from .select_ops import kill_window, open_session_window_modes, run_action, sync_names, window_table
from .select_rows import (
    excluded_project_cwds, list_projects, list_sessions, load_last_browse_dir, read_tool_registry, render_dirs,
    render_running, render_sessions, render_static, save_last_browse_dir, validate_dirname,
)
from .select_watch import package_fingerprint, package_syntax_ok, runtime_dir
from .titles import TitleResolver
from .tui_strings import ui

HOT_RELOAD_EXIT_CODE = 75
FZF_SOCKET_OPTION = "@claude-select-fzf"
_MOD_ARG_RE = re.compile(r"[A-Za-z0-9._-]+\Z")
_NAV_SCRIPT = """case {1} in
  DIR)
    if [ -d {2} ] && printf "%s\\n" {2} > "$CS_PICK_STATE/next" && mv -f -- "$CS_PICK_STATE/next" "$CS_PICK_STATE/dir"; then
      printf "%s\\n" 'clear-query+reload-sync("$CS_PICK_SELF" $CS_PICK_MOD --picker-rows dir)'
    fi ;;
  HEAD|"") : ;;
  *) printf "%s\\n" accept ;; esac"""
_YES = frozenset({"y", "Y", "yes", "YES"})

ReadFn = Callable[[], str]
SleepFn = Callable[[float], None]
ExecFn = Callable[[str, Sequence[str]], object]


@dataclass(frozen=True)
class PickResult:
    """One picker outcome: row action, row key, and the folder being browsed."""

    action: str
    key: str
    bdir: str


def _stdin_is_live_tty() -> bool:
    """Check for a terminal hangup without blocking or consuming input."""
    try:
        fd = sys.stdin.fileno()
        if not os.isatty(fd):
            return False
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        return not any(events & (select.POLLHUP | select.POLLERR | select.POLLNVAL) for _, events in poller.poll(0))
    except (AttributeError, OSError, ValueError):
        return False


def _read_line() -> str:
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.rstrip("\n")


def picker_rows(ctx: SelectContext, reason: str, *, state_dir: Path | None, sessions_dir: str = "") -> str:
    """Build fzf rows; `dir` reloads reuse cached running/static sections from the private state dir."""
    resolver = TitleResolver(ctx.claude_dir)
    if sessions_dir:
        sessions = list_sessions(
            resolver, sessions_dir, open_session_window_modes(ctx), include_direct=True, home=ctx.home,
        )
        return "\n".join(render_sessions(sessions_dir, sessions)) + "\n"

    def running() -> str:
        rows = window_table(ctx, ("#{window_index}", "#{window_name}", "#{@proj}", "#{window_bell_flag}",
                                  "#{@launcher}", "#{@tool}"))
        return "\n".join(render_running(rows))

    def static() -> str:
        tools = read_tool_registry(ctx.tools_file, home=ctx.home)
        projects = list_projects(
            ctx.claude_dir, excluded=excluded_project_cwds(), include_direct=True, home=ctx.home,
        )
        return "\n".join(render_static(tools, projects, ctx.tools_file))

    if state_dir is None:
        bdir = str(ctx.home)
        sections = [running(), static()]
    else:
        for name, build in (("static", static), ("running", running)):
            target = state_dir / name
            if reason != "dir" or not target.is_file():
                write_file_locked(target, build().encode("utf-8"))
        bdir = ((state_dir / "dir").read_text(encoding="utf-8").splitlines() or [""])[0]
        sections = [(state_dir / "running").read_text(encoding="utf-8"),
                    (state_dir / "static").read_text(encoding="utf-8")]
    return "\n".join([*sections, *render_dirs(bdir, home=str(ctx.home))]) + "\n"


def _pick_env(ctx: SelectContext, state: Path, sessions_dir: str) -> dict[str, str]:
    head, *mod = ctx.self_argv
    if not all(_MOD_ARG_RE.fullmatch(arg) for arg in mod):
        raise ValueError("claude-select self command arguments must be plain words for fzf bindings.")
    return dict(os.environ, CS_PICK_STATE=str(state), CS_PICK_SELF=head, CS_PICK_MOD=" ".join(mod),
                CS_PICK_SESSIONS=sessions_dir, MP_PYTHON=os.environ.get("MP_PYTHON") or stable_python())


def fzf_pick(ctx: SelectContext, bdir: str, sessions_dir: str, mode: str, *, fzf_bin: str = "fzf") -> PickResult:
    """Run one fzf selection on the controlling terminal; folder navigation stays inside fzf."""
    state = Path(tempfile.mkdtemp(prefix="cs.", dir=runtime_dir()))
    try:
        (state / "dir").write_text(bdir + "\n", encoding="utf-8")
        options: list[str] = []
        if mode == "loop":
            options = [f"--listen={state / 'f.sock'}"]
            ctx.tmux.ok("set-option", "-t", f"={ctx.session}:", "--", FZF_SOCKET_OPTION, str(state / "f.sock"))
        env = _pick_env(ctx, state, sessions_dir)
        call = '"$CS_PICK_SELF" $CS_PICK_MOD'
        argv = [fzf_bin, *options, "--sync", "--ansi", "--delimiter=\t", "--with-nth=3", "--with-shell=/bin/sh -c",
                "--height=100%", "--layout=reverse", "--border", "--cycle", "--no-multi", f"--prompt={ui('menu.fzf_prompt')}",
                f"--header={ui('menu.fzf_header')}", "--bind", f"enter,double-click:transform:{_NAV_SCRIPT}",
                "--bind", f"ctrl-r:reload-sync({call} --picker-rows full)",
                "--bind", f"f12:reload-sync({call} --picker-rows running)",
                "--bind", f"ctrl-x:execute({call} --xrm {{1}} {{2}})+reload-sync({call} --picker-rows running)"]
        rows = picker_rows(ctx, "full", state_dir=state, sessions_dir=sessions_dir)
        # fzf draws on the controlling terminal; run_argv's new session would detach it.
        selected = subprocess.run(argv, input=rows.encode("utf-8"), stdout=subprocess.PIPE, env=env,
                                  check=False).stdout.decode("utf-8", errors="replace").rstrip("\n")
        browsed = ((state / "dir").read_text(encoding="utf-8").splitlines() or [bdir])[0]
        action, _, rest = selected.partition("\t")
        return PickResult(action=action, key=rest.partition("\t")[0], bdir=browsed)
    finally:
        if mode == "loop":
            ctx.tmux.ok("set-option", "-ut", f"={ctx.session}:", FZF_SOCKET_OPTION)
        shutil.rmtree(state, ignore_errors=True)


def prompt_mkdir(bdir: str, *, read_line: ReadFn = _read_line, sleep: SleepFn = time.sleep) -> int:
    """Interactively create one folder level under bdir (basename only, never traversal)."""
    if not os.path.isdir(bdir):
        print(ui("prompt.dir_missing", path=bdir), flush=True)
        sleep(1.2)
        return 0
    print(ui("prompt.mkdir", path=bdir), end="", flush=True)
    try:
        name = os.path.basename(read_line().strip())
    except EOFError:
        return 0
    if name in ("", ".", "..") or validate_dirname(name):
        print(ui("prompt.cancelled"), flush=True)
        sleep(0.8)
        return 0
    try:
        os.mkdir(os.path.join(bdir, name))
        print(ui("prompt.created", path=os.path.join(bdir, name)), flush=True)
    except OSError:
        print(ui("prompt.create_failed"), flush=True)
    sleep(0.8)
    return 0


def prompt_remove(
    ctx: SelectContext, action: str, key: str, *, read_line: ReadFn = _read_line, sleep: SleepFn = time.sleep,
) -> int:
    """Ctrl-X router: confirm closing a WIN row's window or removing a DIR row's empty folder."""
    try:
        if action == "WIN":
            name = ""
            if valid_window_index(key):
                name = (ctx.tmux.out("display-message", "-t", f"={ctx.session}:{key}", "-p", "#{window_name}")
                        or "").strip()
            if not name:
                print(ui("prompt.window_gone"), flush=True)
                sleep(0.7)
                return 0
            print(ui("prompt.close", index=key, name=name), end="", flush=True)
            if read_line().strip() in _YES:
                print(ui("prompt.closed", name=name) if kill_window(ctx, key) else ui("prompt.close_failed"))
            else:
                print(ui("prompt.cancelled"))
            sleep(0.7)
        elif action == "DIR":
            if not key or not os.path.isdir(key):
                print(ui("prompt.dir_missing", path=key), flush=True)
                sleep(1.0)
                return 0
            print(ui("prompt.rmdir", path=key), end="", flush=True)
            if read_line().strip() in _YES:
                try:
                    os.rmdir(key)
                    print(ui("prompt.removed", path=key))
                except OSError:
                    print(ui("prompt.remove_failed"))
            else:
                print(ui("prompt.cancelled"))
            sleep(0.9)
    except EOFError:
        return 0
    return 0


def _mode_flag(mode: str) -> str:
    return "--switch" if mode == "once" else "--menu"


def reload_if_changed(
    ctx: SelectContext, mode: str, started: str, pick: PickResult, *, exec_fn: ExecFn = os.execv,
    fingerprint: Callable[[], str] = package_fingerprint, syntax_ok: Callable[[], bool] = package_syntax_ok,
) -> None:
    """Re-exec the updated code with the pending selection when the package changed and parses."""
    now = fingerprint()
    if not now or now == started or not syntax_ok():
        return
    argv = ctx.self_command(_mode_flag(mode), "--pending", pick.action, pick.key, pick.bdir)
    exec_fn(argv[0], argv)


PickFn = Callable[[SelectContext, str, str, str], PickResult]
SyncFn = Callable[[SelectContext], object]


def _default_pick(ctx: SelectContext, bdir: str, sdir: str, mode: str) -> PickResult:
    return fzf_pick(ctx, bdir, sdir, mode, fzf_bin=shutil.which("fzf") or "fzf")


def run_picker(
    ctx: SelectContext, mode: str, args: Sequence[str] = (), *, pick: PickFn = _default_pick,
    sync: SyncFn = sync_names, exec_fn: ExecFn = os.execv, fingerprint: Callable[[], str] = package_fingerprint,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run fzf once, or stay resident and detach on Esc while the terminal is available."""
    bdir, sdir = load_last_browse_dir(str(ctx.home), env=env), ""
    started = fingerprint()
    pending = bool(args) and args[0] == "--pending"
    current = PickResult("", "", bdir)
    if pending:
        padded = [*args[1:4], "", "", ""][:3]
        current = PickResult(padded[0], padded[1], padded[2])
        if os.path.isdir(padded[2]):
            bdir = padded[2]
    while True:
        if not pending:
            if mode == "loop" and pick is _default_pick and not _stdin_is_live_tty():
                return 0
            sync(ctx)
            current = pick(ctx, bdir, sdir, mode)
            if current.bdir:
                bdir = current.bdir
                save_last_browse_dir(bdir, home=ctx.home, env=env)
            reload_if_changed(ctx, mode, started, PickResult(current.action, current.key, bdir), exec_fn=exec_fn,
                              fingerprint=fingerprint)
        action, key = current.action, current.key
        pending = False
        if action == "DIR":
            if os.path.isdir(key):
                bdir = key
                save_last_browse_dir(bdir, home=ctx.home, env=env)
        elif action == "RHERE":
            sdir = key if os.path.isdir(key) else sdir
        elif action == "BACK":
            sdir = ""
        elif action == "MKDIR":
            prompt_mkdir(key)
        elif action == "HEAD":
            continue
        elif action in ("WIN", "NEW", "RESUMEID", "TOOL", "DIRECT", "SHELL"):
            if action in ("WIN", "NEW", "RESUMEID"):
                sdir = ""
            _dispatch_pick(ctx, action, key, env, bdir=bdir)
            if mode == "once":
                return 0
        elif action in ("", "__QUIT__"):
            if sdir:
                sdir = ""
            elif mode == "once" or not ctx.tmux.ok("detach-client"):
                return 0


def _dispatch_pick(
    ctx: SelectContext, action: str, key: str, env: Mapping[str, str] | None, *, bdir: str = "",
) -> None:
    first, _, second = key.partition("\x1f")
    direct_args = ["direct", first, bdir or str(ctx.home), *([second] if second else [])]
    verbs = {"WIN": ["win", key], "NEW": ["new", key], "RESUMEID": ["resume", first, second], "TOOL": ["tool", key],
             "DIRECT": direct_args, "SHELL": ["shell"]}
    run_action(ctx, verbs[action], env=env)


TuiFn = Callable[[SelectContext, str, str], tuple[int, str]]


def _load_run_tui() -> Callable[..., int]:
    return getattr(importlib.import_module("mpclaude.tui"), "run_tui")


def try_run_tui(
    ctx: SelectContext, mode: str, bdir: str, *, env: Mapping[str, str] | None = None,
    load: Callable[[], Callable[..., int]] = _load_run_tui,
) -> tuple[int, str]:
    """Run mpclaude.tui.run_tui in-process; (rc, last browsed dir); rc 1 means use the fzf fallback."""
    source = os.environ if env is None else env
    if source.get("CLAUDE_SELECT_UI", "tui") == "fzf" or importlib.util.find_spec("textual") is None:
        return 1, ""
    try:
        run_tui = load()
    except (ImportError, AttributeError) as exc:
        print(ui("cli.tui_unavailable", error=exc), file=sys.stderr)
        return 1, ""
    fd, dir_file = tempfile.mkstemp(prefix="cs-dir.", dir=runtime_dir(source))
    os.close(fd)
    try:
        sync_names(ctx)
        self_value = ctx.self_argv[0] if len(ctx.self_argv) == 1 else shlex.join(ctx.self_argv)
        argv = ["--mode", mode, "--self", self_value, "--dir", bdir, "--tmux-bin", ctx.tmux.tmux_bin,
                "--tmux-sock", ctx.tmux.socket_name, "--session", ctx.session, "--dir-file", dir_file]
        if os.path.isfile(self_value):
            argv += ["--script-mtime", str(int(os.stat(self_value).st_mtime))]
        for name in ("COLUMNS", "LINES"):
            os.environ.pop(name, None)
        try:
            rc = int(run_tui(argv, socket_path=ctx.tmux.socket_path))
        except SystemExit as stop:
            rc = stop.code if isinstance(stop.code, int) else 1
        except Exception as exc:  # The fzf fallback must stay reachable whatever the TUI raises.
            print(ui("cli.tui_failed", error=f"{type(exc).__name__}: {exc}"), file=sys.stderr)
            rc = 1
        last = (Path(dir_file).read_text(encoding="utf-8").splitlines() or [""])[0]
        return rc, last
    finally:
        os.unlink(dir_file)


def run_menu_entry(
    ctx: SelectContext, mode: str, args: Sequence[str] = (), *, env: Mapping[str, str] | None = None,
    tui: TuiFn | None = None, picker: Callable[..., int] = run_picker, exec_fn: ExecFn = os.execv,
    syntax_ok: Callable[[], bool] = package_syntax_ok,
) -> int:
    """Run the TUI with hot reload and fzf fallback while the launcher can continue."""
    source = os.environ if env is None else env
    use_real_stdio = tui is None and picker is run_picker

    def loop_is_live() -> bool:
        return ((not use_real_stdio or _stdin_is_live_tty())
                and ctx.tmux.ok("has-session", "-t", f"={ctx.session}"))

    if mode == "loop" and use_real_stdio and not loop_is_live():
        return 0
    if (args and args[0] == "--pending") or source.get("CLAUDE_SELECT_UI", "tui") == "fzf":
        return picker(ctx, mode, args, env=source)
    bdir = load_last_browse_dir(str(ctx.home), env=source)
    if len(args) > 1 and args[0] == "--dir" and os.path.isdir(args[1]):
        bdir = args[1]
    run_tui = tui or (lambda c, m, d: try_run_tui(c, m, d, env=source))
    while True:
        rc, last = run_tui(ctx, mode, bdir)
        if last and os.path.isdir(last):
            bdir = last
            save_last_browse_dir(bdir, home=ctx.home, env=source)
        if rc >= 128 or (mode == "loop" and not loop_is_live()):
            return rc
        if rc == 0:
            if mode == "once":
                return 0
            continue
        if rc == HOT_RELOAD_EXIT_CODE:
            if syntax_ok():
                argv = ctx.self_command(_mode_flag(mode), "--dir", bdir)
                exec_fn(argv[0], argv)
            continue
        return picker(ctx, mode, ["--pending", "DIR", bdir, bdir], env=source)
