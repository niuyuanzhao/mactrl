"""Restart declared services whose running executable was deleted or replaced on disk.

A process keeps executing an unlinked or replaced file after an upgrade; macOS
then cannot attribute it and protected-folder reads fail. The only criterion is
the executing image (lsof `txt` entry): its path is gone, or the path now names
a different inode. Restarts follow each service's safe method: anchored
services get SIGHUP (only the child is replaced, the anchor PID stays),
anchored one-shot jobs are skipped, a tmux server child is only reported
(restarting it ends every pane), system daemons yield an explicit privileged
command, and other agents get `kickstart -k`. A restart counts only when a
different PID running an intact file replaces the stale one.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
import os
import shlex
import time
from typing import Literal

from mpcore.launchd import LaunchdAdapter, ServiceSpec, is_anchored
from mpcore.process import ProcessResult, run_argv

RunnerFn = Callable[[Sequence[str]], ProcessResult]
Action = Literal["sighup", "kickstart", "manual", "privileged"]


def running_executable(pid: int, runner: RunnerFn = run_argv) -> tuple[str | None, int | None]:
    """(path, inode) of the file a process executes, from `lsof -a -p PID -d txt -F in`."""
    result = runner(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "txt", "-F", "in"])
    inode: int | None = None
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("i") and line[1:].isdigit():
            inode = int(line[1:])
        elif line.startswith("n"):
            return line[1:], inode
    return None, None


def stale_executable(pid: int, exe: Callable[[int], tuple[str | None, int | None]] = running_executable) -> str | None:
    """The executing path when it is gone or replaced on disk, else None."""
    path, inode = exe(pid)
    if not path:
        return None
    try:
        current = os.stat(path)
    except FileNotFoundError:
        return path
    except OSError:
        return None
    return path if inode is not None and current.st_ino != inode else None


def child_pids(pid: int, runner: RunnerFn = run_argv) -> list[int]:
    """Direct children of a PID (`pgrep -P`)."""
    result = runner(["/usr/bin/pgrep", "-P", str(pid)])
    return [int(item) for item in result.stdout.decode().split() if item.isdigit()]


def command_line(pid: int, runner: RunnerFn = run_argv) -> str:
    """Command line of a PID (`ps -o command=`)."""
    return runner(["/bin/ps", "-o", "command=", "-p", str(pid)]).stdout.decode("utf-8", errors="replace").strip()


@dataclass(frozen=True)
class StaleItem:
    """One service running a replaced executable and how it must be restarted."""

    label: str
    pid: int
    exe: str
    action: Action


def plan_stale(
    specs: Iterable[ServiceSpec],
    *,
    anchors: Collection[str],
    pid_of: Callable[[ServiceSpec], int | None],
    children: Callable[[int], list[int]],
    command: Callable[[int], str],
    stale: Callable[[int], str | None],
    manual_commands: Collection[str] = ("tmux",),
) -> list[StaleItem]:
    """Find services running stale executables and choose the restart method for each."""
    todo: list[StaleItem] = []
    for spec in specs:
        anchored_job = spec.program is None and spec.program_arguments[0] in anchors
        if anchored_job and not is_anchored(spec, anchors):
            continue  # anchored one-shot: the next trigger runs the new file
        top = pid_of(spec)
        if not top:
            continue
        if anchored_job:
            for child in children(top):
                path = stale(child)
                if not path:
                    continue
                words = command(child).split()
                base = os.path.basename(words[0]) if words else ""
                action: Action = "manual" if base in manual_commands else "sighup"
                todo.append(StaleItem(spec.label, child, path, action))
                break
        else:
            path = stale(top)
            if path:
                todo.append(StaleItem(spec.label, top, path, "privileged" if spec.domain == "system" else "kickstart"))
    return todo


def restart_item(
    item: StaleItem,
    *,
    adapter: LaunchdAdapter,
    children: Callable[[int], list[int]],
    stale: Callable[[int], str | None],
    wait: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int | None:
    """Restart one service and return the replacement PID once it runs an intact file, else None."""
    adapter.restart(item.label)
    deadline = clock() + wait
    while clock() < deadline:
        sleep(1.0)
        top = adapter.running_pid(item.label)
        if not top:
            continue
        current = children(top) if item.action == "sighup" else [top]
        fresh = [pid for pid in current if pid != item.pid and not stale(pid)]
        if fresh:
            return fresh[0]
    return None


@dataclass
class StaleReport:
    """Outcome of one stale-restart pass."""

    restarted: list[tuple[str, int, int]] = field(default_factory=list)
    failed: list[StaleItem] = field(default_factory=list)
    manual: list[StaleItem] = field(default_factory=list)
    pending: list[StaleItem] = field(default_factory=list)
    privileged: list[str] = field(default_factory=list)
    reported: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failed


def count_stale_matching(
    pattern: str,
    *,
    runner: RunnerFn = run_argv,
    stale: Callable[[int], str | None] = stale_executable,
) -> int:
    """Count processes matching a `pgrep -f` pattern that run stale files (read-only report)."""
    result = runner(["/usr/bin/pgrep", "-f", pattern])
    return sum(1 for item in result.stdout.decode().split() if item.isdigit() and stale(int(item)))


def run_stale_restart(
    specs: Sequence[ServiceSpec],
    *,
    adapter: LaunchdAdapter,
    anchors: Collection[str],
    check_only: bool,
    manual_commands: Collection[str] = ("tmux",),
    report_patterns: Sequence[str] = (),
    wait: float = 40.0,
    runner: RunnerFn = run_argv,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> StaleReport:
    """Plan and (unless check_only) perform restarts, verifying each replacement.

    `adapter` observes the launchd domain the specs belong to; system-domain
    specs are only observed and yield privileged commands.
    """

    def stale(pid: int) -> str | None:
        return stale_executable(pid, lambda p: running_executable(p, runner))

    def pid_of(spec: ServiceSpec) -> int | None:
        return adapter.running_pid(spec.label)

    def children(pid: int) -> list[int]:
        return child_pids(pid, runner)

    report = StaleReport()
    todo = plan_stale(specs, anchors=anchors, pid_of=pid_of, children=children,
                      command=lambda pid: command_line(pid, runner), stale=stale, manual_commands=manual_commands)
    for item in todo:
        if item.action == "manual":
            report.manual.append(item)
        elif item.action == "privileged":
            report.privileged.append(shlex.join(["/usr/bin/sudo", "/bin/launchctl", "kickstart", "-k",
                                                 f"system/{item.label}"]))
        elif check_only:
            report.pending.append(item)
        else:
            fresh = restart_item(item, adapter=adapter, children=children, stale=stale, wait=wait,
                                 sleep=sleep, clock=clock)
            if fresh is None:
                report.failed.append(item)
            else:
                report.restarted.append((item.label, item.pid, fresh))
    for pattern in report_patterns:
        count = count_stale_matching(pattern, runner=runner, stale=stale)
        if count:
            report.reported[pattern] = count
    return report
