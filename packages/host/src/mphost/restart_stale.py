"""Restart declared services whose running executable is no longer the current file.

A process keeps executing an unlinked or replaced file after an upgrade; macOS
then cannot attribute it and protected-folder reads fail. A process is stale
when its executing image (lsof `txt` entry) is gone, its path now names a
different inode, or the service's configured program now resolves to a
different file while the process still runs as that program (argv[0]): a
version-agnostic link such as the managed interpreter link was re-pointed and
the old versioned file it ran is still on disk. Restarts follow each service's
safe method: anchored services get SIGHUP (only the child is replaced, the
anchor PID stays), anchored one-shot jobs are skipped, a process executing a
manual command (a tmux server) is only reported because restarting it ends
every pane, system daemons yield an explicit privileged command, and other
agents get `kickstart -k`. A restart counts only when a different PID that is
not stale replaces the stale one.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from functools import partial
import os
import shlex
import time
from typing import Literal

from mpcore.launchd import LaunchdAdapter, ServiceSpec, anchor_options, is_anchored
from mpcore.process import ProcessResult, ProcessTable, parse_text_files, process_table, run_argv, text_files_argv

RunnerFn = Callable[[Sequence[str]], ProcessResult]
Action = Literal["sighup", "kickstart", "manual", "privileged", "deferred"]


def running_executable(pid: int, runner: RunnerFn = run_argv) -> tuple[str | None, int | None]:
    """(path, inode) of the file a process executes: its first `lsof -d txt` entry, else (None, None)."""
    entries = parse_text_files(runner(text_files_argv(pid=pid)).stdout).get(int(pid)) or []
    return entries[0] if entries else (None, None)


def command_line(pid: int, runner: RunnerFn = run_argv) -> str:
    """Command line of a PID (`ps -o command=`)."""
    return runner(["/bin/ps", "-o", "command=", "-p", str(pid)]).stdout.decode("utf-8", errors="replace").strip()


def configured_program(spec: ServiceSpec, anchors: Collection[str]) -> str | None:
    """Absolute path a service's process is launched from and named by in argv[0], else None.

    Anchored services: the first payload word after the anchor's `--`. Other services:
    `ProgramArguments[0]`, unless a different `Program` is set (argv[0] then cannot identify it).
    Relative names (PATH lookups) yield None.
    """
    args = spec.program_arguments
    if spec.program is None and args[0] in anchors:
        options = anchor_options(spec)
        payload = args[len(options) + 2:] if options is not None else []
        program = payload[0] if payload else None
    else:
        program = args[0] if spec.program in (None, args[0]) else None
    return program if program and os.path.isabs(program) else None


def stale_executable(
    pid: int,
    exe: Callable[[int], tuple[str | None, int | None]] = running_executable,
    *,
    program: str | None = None,
    command: Callable[[int], str] = command_line,
) -> str | None:
    """The executing image path when the process must restart to run current files, else None.

    Stale when the image path is gone or now names a different inode; with the service's
    configured `program`, also when the process still runs as `program` (argv[0]) while
    `program` now resolves to a different existing file (device and inode differ).
    """
    path, inode = exe(pid)
    if not path:
        return None
    try:
        current = os.stat(path)
    except FileNotFoundError:
        return path
    except OSError:
        return None
    if inode is None:
        return None
    if current.st_ino != inode:
        return path
    if program is None:
        return None
    try:
        if os.path.samestat(os.stat(program), current):
            return None
    except OSError:
        return None
    cmdline = command(pid)
    return path if cmdline == program or cmdline.startswith(program + " ") else None


def child_pids(pid: int, runner: RunnerFn = run_argv) -> list[int]:
    """Direct children of a PID (`pgrep -P`)."""
    result = runner(["/usr/bin/pgrep", "-P", str(pid)])
    return [int(item) for item in result.stdout.decode().split() if item.isdigit()]


def caller_ancestors(
    pid: int | None = None,
    *,
    table: ProcessTable | None = None,
    runner: RunnerFn = run_argv,
) -> set[int]:
    """PID of ``pid`` (default ``os.getpid()``) plus every live ancestor PID up to PID 1."""
    current = os.getpid() if pid is None else int(pid)
    ancestors = {current}
    proc_table = table
    if proc_table is None:
        try:
            proc_table = process_table(runner)
        except (OSError, RuntimeError):
            return ancestors
    for _ in range(64):
        entry = proc_table.get(current)
        if entry is None:
            break
        ppid = entry[0]
        if ppid <= 1 or ppid in ancestors:
            break
        ancestors.add(ppid)
        current = ppid
    return ancestors


@dataclass(frozen=True)
class StaleItem:
    """One service running a replaced executable and how it must be restarted."""

    label: str
    pid: int
    exe: str
    action: Action


def _is_manual_target(
    spec: ServiceSpec,
    image: str,
    cmdline: str,
    manual_commands: Collection[str],
    manual_labels: Collection[str],
) -> bool:
    """An explicitly manual label, or a process executing a manual command (image or argv[0] name).

    A launcher that has not exec'd the manual command yet (an interpreter waiting to become
    the tmux server) is not manual: its image and argv[0] name the interpreter.
    """
    if spec.label in manual_labels:
        return True
    words = cmdline.split()
    names = {os.path.basename(image), os.path.basename(words[0]) if words else ""}
    return any(name and name in manual_commands for name in names)


def plan_stale(
    specs: Iterable[ServiceSpec],
    *,
    anchors: Collection[str],
    pid_of: Callable[[ServiceSpec], int | None],
    children: Callable[[int], list[int]],
    command: Callable[[int], str],
    stale: Callable[[int, str | None], str | None],
    manual_commands: Collection[str] = ("tmux",),
    manual_labels: Collection[str] = (),
    caller_pids: Collection[int] = (),
) -> list[StaleItem]:
    """Find services running stale executables and choose the restart method for each.

    `stale(pid, program)` receives each service's `configured_program` (or None).
    """
    protected = set(caller_pids)
    todo: list[StaleItem] = []
    for spec in specs:
        anchored_job = spec.program is None and spec.program_arguments[0] in anchors
        if anchored_job and not is_anchored(spec, anchors):
            continue  # anchored one-shot: the next trigger runs the new file
        top = pid_of(spec)
        if not top:
            continue
        program = configured_program(spec, anchors)
        if anchored_job:
            for child in children(top):
                path = stale(child, program)
                if not path:
                    continue
                if top in protected or child in protected:
                    todo.append(StaleItem(spec.label, child, path, "deferred"))
                    break
                manual = _is_manual_target(spec, path, command(child), manual_commands, manual_labels)
                todo.append(StaleItem(spec.label, child, path, "manual" if manual else "sighup"))
                break
        else:
            path = stale(top, program)
            if path:
                if top in protected:
                    todo.append(StaleItem(spec.label, top, path, "deferred"))
                elif _is_manual_target(spec, path, command(top), manual_commands, manual_labels):
                    todo.append(StaleItem(spec.label, top, path, "manual"))
                else:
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
    """Restart one service and return the replacement PID once it is not stale, else None."""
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
    deferred: list[StaleItem] = field(default_factory=list)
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
    manual_labels: Collection[str] = (),
    caller_pids: Collection[int] | None = None,
    report_patterns: Sequence[str] = (),
    wait: float = 40.0,
    runner: RunnerFn = run_argv,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> StaleReport:
    """Plan and (unless check_only) perform restarts, verifying each replacement.

    `adapter` observes the launchd domain the specs belong to; system-domain
    specs are only observed and yield privileged commands. Services hosting the
    calling process tree are deferred rather than signaled.
    """

    def command(pid: int) -> str:
        return command_line(pid, runner)

    def stale(pid: int, program: str | None = None) -> str | None:
        return stale_executable(pid, lambda p: running_executable(p, runner), program=program, command=command)

    def pid_of(spec: ServiceSpec) -> int | None:
        return adapter.running_pid(spec.label)

    def children(pid: int) -> list[int]:
        return child_pids(pid, runner)

    # Only probe the process table when at least one service in specs is currently running.
    running_pids = {spec.label: pid_of(spec) for spec in specs}
    if caller_pids is not None:
        protected = set(caller_pids)
    elif any(pid is not None for pid in running_pids.values()):
        protected = caller_ancestors(runner=runner)
    else:
        protected = {os.getpid()}
    report = StaleReport()
    todo = plan_stale(
        specs,
        anchors=anchors,
        pid_of=lambda spec: running_pids.get(spec.label),
        children=children,
        command=command,
        stale=stale,
        manual_commands=manual_commands,
        manual_labels=manual_labels,
        caller_pids=protected,
    )
    programs = {spec.label: configured_program(spec, anchors) for spec in specs}
    for item in todo:
        if item.action == "deferred":
            report.deferred.append(item)
        elif item.action == "manual":
            report.manual.append(item)
        elif item.action == "privileged":
            report.privileged.append(shlex.join(["/usr/bin/sudo", "/bin/launchctl", "kickstart", "-k",
                                                 f"system/{item.label}"]))
        elif check_only:
            report.pending.append(item)
        else:
            fresh = restart_item(item, adapter=adapter, children=children,
                                 stale=partial(stale, program=programs.get(item.label)), wait=wait,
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
