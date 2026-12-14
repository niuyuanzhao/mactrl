"""Host facts the session supervisor reads: TCC anchors, the anchored tmux tree, process scans.

macOS TCC charges a process's protected-folder access to its responsible process,
fixed at spawn. The official supervisor daemon and every worker it spawns must be
charged to the LaunchAgent anchor that owns the tmux tree, so commands that may start
the daemon run inside that tree. Responsibility and executable facts come from
:mod:`mpcore.process`; launchd job PIDs from :class:`mpcore.launchd.LaunchdAdapter`.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mpcore.launchd import LaunchdAdapter
from mpcore.paths import stable_python
from mpcore.process import (
    ProcessResult,
    ProcessTable,
    ResponsibleFn,
    TreeOwner,
    escaped_dependents,
    executable_path as _proc_executable_path,
    process_table,
    responsible_pid as _proc_responsible_pid,
    run_argv,
    tmux_tree_owner,
    tree_descendants,
)

from .session_supervisor_state import SessionError

RunnerFn = Callable[..., ProcessResult]
DEFAULT_ANCHOR_LABELS: tuple[str, ...] = (
    "org.macos-platform.tmux",
    "org.macos-platform.workspace",
    "com.local.workspace-tmux",
    "com.local.workspace",
    "com.local.macosconfigs-tmux",
)
DEFAULT_TMUX_SOCKET = "claude"
_APP_MARKER = ".app/Contents/MacOS/"
_CLAUDE_ARGV0_RE = re.compile(r"(.*?(?:^|/)claude)(?=\s|$)(.*)", re.S)


def responsible_pid(pid: int) -> int | None:
    """Return the PID macOS TCC charges ``pid``'s file access to."""
    return _proc_responsible_pid(pid)


def executable_path(pid: int) -> str | None:
    """Real path of the executable a live process runs (``proc_pidpath``), or None."""
    return _proc_executable_path(pid)


def tmux_server_pid(tmux_bin: str, socket: str, runner: RunnerFn = run_argv) -> int | None:
    """PID of the tmux server on a named socket, or None when no server answers."""
    result = runner([tmux_bin, "-L", socket, "display-message", "-p", "#{pid}"])
    text = result.stdout.decode("utf-8", errors="replace").strip()
    if result.timed_out or result.returncode != 0 or not text.isdigit():
        return None
    return int(text)


def anchor_labels_from(env: Mapping[str, str]) -> tuple[str, ...]:
    """Anchor job labels from ``MPCLAUDE_ANCHOR_LABELS`` (comma list; empty means none)."""
    raw = env.get("MPCLAUDE_ANCHOR_LABELS")
    if raw is None:
        return DEFAULT_ANCHOR_LABELS
    return tuple(label.strip() for label in raw.split(",") if label.strip())


def tmux_socket_from(env: Mapping[str, str]) -> str:
    """The tmux socket name of the session menu from ``MPCLAUDE_TMUX_SOCKET``."""
    return (env.get("MPCLAUDE_TMUX_SOCKET") or "").strip() or DEFAULT_TMUX_SOCKET


def app_name(path: str | None) -> str | None:
    """``Example Host`` for ``.../Example Host.app/Contents/MacOS/example-host``."""
    if path and _APP_MARKER in path:
        return Path(path.split(_APP_MARKER)[0]).name
    return None


def split_command(command: str) -> list[str]:
    """Argv words of a ``ps`` command line, keeping a ``claude`` executable path whole.

    Pinned releases live under a state directory that may contain spaces; ``ps`` joins
    argv with spaces, so the words up to the first path component named ``claude`` form
    argv[0]. Callers confirm the process really runs a ``claude`` executable.
    """
    text = command.strip()
    match = _CLAUDE_ARGV0_RE.match(text)
    if match:
        return [match[1], *match[2].split()]
    return text.split()


def tmux_literal(command: str) -> str:
    """``run-shell`` expands formats in its command first; a ``#`` in a path must stay one."""
    return command.replace("#", "##")


@dataclass
class HostProbe:
    """Read-only host observations plus the one tmux ``run-shell`` entry into the anchored tree."""

    anchor_labels: tuple[str, ...] = DEFAULT_ANCHOR_LABELS
    tmux_socket: str = DEFAULT_TMUX_SOCKET
    tmux_bin: str = field(default_factory=lambda: shutil.which("tmux") or "/opt/homebrew/bin/tmux")
    ps_bin: str = field(default_factory=lambda: shutil.which("ps") or "/bin/ps")
    plist_dir: Path = field(default_factory=lambda: Path.home() / "Library" / "LaunchAgents")
    runner: RunnerFn = run_argv

    def executable_path(self, pid: Any) -> str | None:
        """Real executable of a live process (``proc_pidpath``), not its argv title."""
        if type(pid) is not int or pid <= 0:
            return None
        return executable_path(pid)

    def responsible_pid(self, pid: int) -> int | None:
        """The process TCC charges ``pid``'s file access to."""
        return responsible_pid(pid)

    def launchd_pid(self, label: str) -> int | None:
        """PID of a running launchd job in this user's GUI domain, or None."""
        try:
            return LaunchdAdapter(self.plist_dir, runner=self.runner).running_pid(label)
        except ValueError:
            raise SessionError("anchor_label_invalid") from None
        except RuntimeError:
            raise SessionError("anchor_lookup_failed") from None

    def anchor_pids(self) -> set[int]:
        """PIDs of the anchor jobs that run now."""
        return {pid for pid in (self.launchd_pid(label) for label in self.anchor_labels) if pid}

    def anchor_names(self) -> dict[int, str]:
        """``{pid: app name or label}`` of the running anchor jobs."""
        names = {}
        for label in self.anchor_labels:
            pid = self.launchd_pid(label)
            if pid:
                names[pid] = app_name(self.executable_path(pid)) or label
        return names

    def tmux_server_pid(self) -> int | None:
        """PID of the menu's tmux server, or None when none answers."""
        return tmux_server_pid(self.tmux_bin, self.tmux_socket, self.runner)

    def tree_anchor(self) -> int | None:
        """The anchor job the tmux server is charged to, if it is one."""
        server = self.tmux_server_pid()
        anchor = self.responsible_pid(server) if server is not None else None
        return anchor if anchor in self.anchor_pids() else None

    def escaped_dependents(self, anchor: int) -> list[tuple[int, str]]:
        """Processes charged to ``anchor`` that run outside its own process tree."""
        return escaped_dependents(anchor, process_table(self.runner), self.responsible_pid)

    def ancestor_pids(self, pid: int | None = None) -> set[int]:
        """PID of ``pid`` (default ``os.getpid()``) and all of its live ancestor PIDs."""
        current = os.getpid() if pid is None else int(pid)
        ancestors = {current}
        try:
            table = process_table(self.runner)
        except (OSError, RuntimeError):
            return ancestors
        for _ in range(64):
            entry = table.get(current)
            if entry is None:
                break
            ppid = entry[0]
            if ppid <= 1 or ppid in ancestors:
                break
            ancestors.add(ppid)
            current = ppid
        return ancestors

    def commands(self) -> dict[int, list[str]]:
        """``{pid: argv words}`` of this user's processes (``ps -xo pid=,command=``)."""
        result = self.runner([self.ps_bin, "-xo", "pid=,command="], timeout=15)
        if result.timed_out or result.returncode:
            raise SessionError("process_table_unavailable")
        table = {}
        for line in result.stdout.decode("utf-8", "replace").splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and command.strip():
                table[int(pid)] = split_command(command)
        return table

    def command_of(self, pid: int) -> list[str]:
        """Argv words of one process (empty when it is gone)."""
        result = self.runner([self.ps_bin, "-o", "command=", "-p", str(int(pid))], timeout=5)
        return split_command(result.stdout.decode("utf-8", "replace")) if not result.timed_out else []

    def window_sids(self) -> dict[str, list[str]]:
        """``{session id: [window index]}`` of the menu windows that name a session (``@sid``)."""
        result = self.runner([self.tmux_bin, "-L", self.tmux_socket, "list-windows", "-a", "-F",
                              "#{window_index}\t#{@sid}"], timeout=10)
        windows: dict[str, list[str]] = {}
        if result.timed_out or result.returncode:
            return windows
        for line in result.stdout.decode("utf-8", "replace").splitlines():
            index, _, sid = line.partition("\t")
            if sid:
                windows.setdefault(sid, []).append(index)
        return windows

    def run_shell(self, argv: Sequence[str], *, cwd: str, stderr_to_stdout: bool, timeout: float,
                  suffix: str = "") -> ProcessResult:
        """Run a shell command inside the menu's tmux server (``run-shell``), so it is spawned in its tree."""
        command = shlex.join(list(argv)) + suffix
        flags = ["-E"] if stderr_to_stdout else []
        return self.runner([self.tmux_bin, "-L", self.tmux_socket, "run-shell", *flags, "-c", cwd,
                            tmux_literal(command)], timeout=timeout)


ENTRY_COMMAND = "claude-session-supervisor"


def entry_argv(env: Mapping[str, str] | None = None) -> list[str]:
    """How to start this program again: the installed console script, else this interpreter (version-agnostic)."""
    source = os.environ if env is None else env
    shim = shutil.which(ENTRY_COMMAND, path=source.get("PATH"))
    return [shim] if shim else [stable_python(), "-m", "mpclaude.session_supervisor"]


def host_from_env(env: Mapping[str, str] | None = None, **overrides: Any) -> HostProbe:
    """A HostProbe configured from the environment, with explicit overrides applied."""
    source = os.environ if env is None else env
    values: dict[str, Any] = {"anchor_labels": anchor_labels_from(source), "tmux_socket": tmux_socket_from(source)}
    values.update({key: value for key, value in overrides.items() if value is not None})
    return HostProbe(**values)
