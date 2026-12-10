"""claude-select data model, validated tmux adapter, and runtime context."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from mpcore.process import ProcessResult, run_argv
from mpcore.tmux import RunnerFn, _escape_tmux_arg

from .direct_agents import window_client_mode
from .settings import config_dir
from .tmux_server import native_selection_config_path

UNIT_SEP = "\x1f"
SOCKET_PATH_ENV = "CLAUDE_SELECT_SOCKET_PATH"
DEFAULT_SOCKET = "claude"
CODE_SESSION = "code"
SHELL_SESSION = "shell"
TMUX_TIMEOUT_S = 8.0

_CLIENT_RE = re.compile(r"(?:/[A-Za-z0-9._/-]+|[A-Za-z0-9][A-Za-z0-9._/-]*)\Z")
_WINDOW_INDEX_RE = re.compile(r"(?:0|[1-9][0-9]*)\Z")
_WINDOW_ID_RE = re.compile(r"@[0-9]+\Z")
_PANE_ID_RE = re.compile(r"%[0-9]+\Z")
_SOCKET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


@dataclass(frozen=True)
class OpenWindowTag:
    """Reference to one open tmux window for a project, with its client/mode key."""

    index: str
    mode: str = ""


@dataclass(frozen=True)
class WindowInfo:
    index: str
    name: str
    proj: str
    sid: str
    bell: bool
    active: bool
    title: str
    tool: str = ""

    @property
    def client_mode(self) -> str:
        """Canonical client/mode key: claude-gw, claude-direct, codex, agy, tool, or ''."""
        return window_client_mode(self.tool, self.proj, self.sid)


@dataclass(frozen=True)
class ProjectInfo:
    cwd: str
    meta: str
    newest_sid: str
    open_win: str = ""
    clients: tuple[str, ...] = ()
    open_windows: tuple[OpenWindowTag, ...] = ()


@dataclass(frozen=True)
class ToolInfo:
    name: str
    label: str
    dir: str = ""
    cmd: str = ""
    is_warning: bool = False
    open_win: str = ""
    direct_agent: str = ""
    direct_sid: str = ""


@dataclass(frozen=True)
class SessionInfo:
    action: str
    sid: str
    dir: str
    win_index: str
    title: str
    meta: str
    is_open: bool = False
    provider: str = "claude"
    mode: str = ""


@dataclass(frozen=True)
class DirEntryInfo:
    path: str
    name: str
    is_parent: bool = False
    depth: int = 0
    expanded: bool = False
    has_children: bool = False


@dataclass(frozen=True)
class Snapshot:
    windows: list[WindowInfo]
    projects: list[ProjectInfo]
    tools: list[ToolInfo]
    sessions: list[SessionInfo] | None = None
    sessions_dir: str | None = None


def has_control_chars(value: str) -> bool:
    """Return True when value contains C0 control characters or DEL."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def valid_client(name: str) -> bool:
    """Return True for a tmux client name that cannot be parsed as a flag or separator."""
    return bool(name) and len(name) <= 128 and _CLIENT_RE.fullmatch(name) is not None


def valid_window_index(value: str) -> bool:
    """Return True for a canonical non-negative tmux window index."""
    return _WINDOW_INDEX_RE.fullmatch(value) is not None


def valid_window_id(value: str) -> bool:
    """Return True for a tmux window id such as @12."""
    return _WINDOW_ID_RE.fullmatch(value) is not None


def _valid_pane_id(value: str) -> bool:
    """Return True for a tmux pane id such as %7."""
    return _PANE_ID_RE.fullmatch(value) is not None


def _resolve_tmux_bin(env: Mapping[str, str]) -> str:
    configured = env.get("CLAUDE_SELECT_TMUX_BIN", "").strip()
    if configured:
        return configured
    found = shutil.which("tmux", path=env.get("PATH"))
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux"):
        if os.access(candidate, os.X_OK):
            return candidate
    return "tmux"


def _resolve_self_argv(env: Mapping[str, str]) -> tuple[str, ...]:
    configured = env.get("CLAUDE_SELECT_SELF", "").strip()
    if configured:
        return (configured,)
    launcher = native_selection_config_path().parent / "claude-select"
    if os.access(launcher, os.X_OK):
        return (str(launcher),)
    return (sys.executable, "-m", "mpclaude")


class SelectTmux:
    """Argv-only tmux invocations on one server addressed by socket name or socket path."""

    def __init__(
        self, tmux_bin: str, *, socket_name: str = DEFAULT_SOCKET, socket_path: str | None = None,
        runner: RunnerFn | None = None, timeout: float = TMUX_TIMEOUT_S,
    ) -> None:
        if not tmux_bin or tmux_bin.startswith("-") or has_control_chars(tmux_bin):
            raise ValueError("tmux binary must be a nonempty path without control characters.")
        if socket_path is not None:
            if not os.path.isabs(socket_path) or has_control_chars(socket_path):
                raise ValueError("tmux socket path must be absolute without control characters.")
        elif not _SOCKET_NAME_RE.fullmatch(socket_name):
            raise ValueError("tmux socket name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}.")
        self.tmux_bin = tmux_bin
        self.socket_name = socket_name
        self.socket_path = socket_path
        self._runner: RunnerFn = runner if runner is not None else (lambda argv: run_argv(argv, timeout=timeout))

    def _base_argv(self) -> list[str]:
        """Return the tmux binary plus its -S or -L server selection."""
        if self.socket_path:
            return [self.tmux_bin, "-S", self.socket_path]
        return [self.tmux_bin, "-L", self.socket_name]

    def argv(self, *args: str) -> list[str]:
        """Build a full tmux argv, escaping trailing separators in every argument."""
        return self._base_argv() + [_escape_tmux_arg(arg, "tmux argument") for arg in args]

    def run(self, *args: str) -> ProcessResult:
        """Run one tmux command; a missing or unexecutable binary is reported as exit 127."""
        argv = self.argv(*args)
        try:
            return self._runner(argv)
        except OSError as exc:
            return ProcessResult(argv=argv, returncode=127, stdout=b"", stderr=str(exc).encode(), timed_out=False,
                                 duration_ms=0.0)

    def out(self, *args: str) -> str | None:
        """Return decoded stdout when the command succeeds, otherwise None."""
        result = self.run(*args)
        if result.timed_out or result.returncode != 0:
            return None
        return result.stdout.decode("utf-8", errors="replace")

    def ok(self, *args: str) -> bool:
        """Return True when the tmux command exits 0 within its deadline."""
        result = self.run(*args)
        return not result.timed_out and result.returncode == 0


@dataclass(frozen=True)
class SelectContext:
    """Resolved claude-select runtime: tmux server, sessions, self command, and data paths."""

    tmux: SelectTmux
    self_argv: tuple[str, ...]
    claude_dir: Path
    tools_file: Path
    tools_repo: Path
    tmux_conf: Path | None
    home: Path
    session: str = CODE_SESSION
    shell_session: str = SHELL_SESSION

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, runner: RunnerFn | None = None) -> SelectContext:
        """Build a context from CLAUDE_SELECT_* variables with generic per-user defaults."""
        source = os.environ if env is None else env
        socket_path = source.get(SOCKET_PATH_ENV, "").strip() or None
        socket_name = source.get("CLAUDE_SELECT_TMUX_SOCK", "").strip() or DEFAULT_SOCKET
        home = Path(source.get("HOME") or Path.home())
        config_home = Path(source.get("XDG_CONFIG_HOME") or home / ".config")
        tools_file = Path(source.get("CLAUDE_SELECT_TOOLS_FILE") or _default_tools_file(config_home))
        tools_repo = Path(source.get("CLAUDE_SELECT_REPO") or tools_file.parent)
        conf_env = source.get("CLAUDE_SELECT_TMUX_CONF", "").strip()
        tmux_conf = (Path(conf_env) if Path(conf_env).is_file() else None) if conf_env else _packaged_tmux_conf()
        tmux = SelectTmux(_resolve_tmux_bin(source), socket_name=socket_name, socket_path=socket_path, runner=runner)
        return cls(tmux=tmux, self_argv=_resolve_self_argv(source), claude_dir=config_dir(source),
                   tools_file=tools_file, tools_repo=tools_repo, tmux_conf=tmux_conf, home=home)

    def self_command(self, *args: str) -> list[str]:
        """Return argv that re-invokes claude-select with args."""
        return [*self.self_argv, *args]

    def spawn_env_args(self) -> list[str]:
        """Return tmux -e arguments pinning MP_PYTHON for self commands run in new windows and panes."""
        python = os.environ.get("MP_PYTHON") or sys.executable
        return ["-e", f"MP_PYTHON={python}"] if python and not has_control_chars(python) else []

    def client_session(self, client: str = "", pane: str = "") -> str:
        """Return the session a client (or pane, or the current context) is attached to."""
        if client:
            if not valid_client(client):
                return ""
            text = self.tmux.out("display-message", "-t", client, "-p", "#{session_name}")
        elif pane:
            if not _valid_pane_id(pane):
                return ""
            text = self.tmux.out("display-message", "-t", pane, "-p", "#{session_name}")
        else:
            text = self.tmux.out("display-message", "-p", "#{session_name}")
        return (text or "").strip()

    def close_menu_panes(self, session: str | None = None) -> bool:
        """Kill every @menu_pane=1 pane in one session; True when at least one closed."""
        target = session or self.session
        listing = self.tmux.out("list-panes", "-s", "-t", f"={target}", "-F", "#{pane_id}\t#{@menu_pane}") or ""
        closed = False
        for line in listing.splitlines():
            pane_id, _, flag = line.partition("\t")
            if flag == "1" and _valid_pane_id(pane_id) and self.tmux.ok("kill-pane", "-t", pane_id):
                closed = True
        return closed


def _default_tools_file(config_home: Path) -> Path:
    user_file = config_home / "mpclaude" / "claude-select-tools.txt"
    if os.path.lexists(user_file):
        return user_file
    return native_selection_config_path().parent / "claude-select-tools.txt"


def _packaged_tmux_conf() -> Path | None:
    candidate = native_selection_config_path().parent / "tmux.conf"
    return candidate if candidate.is_file() else None


def self_argv_from(self_path: str | Sequence[str]) -> tuple[str, ...]:
    """Normalize a legacy self_path string or argv sequence into a self command tuple."""
    if isinstance(self_path, str):
        if os.path.isfile(self_path) or " " not in self_path:
            return (self_path,)
        return tuple(shlex.split(self_path))
    return tuple(self_path)
