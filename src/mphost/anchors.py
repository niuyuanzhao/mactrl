"""Which processes macOS TCC charges to which anchor, and safe removal of retired anchor apps.

TCC charges file access to a process's *responsible process*, fixed when the
process is spawned. An anchor job may be replaced only while nothing outside its
own process tree is charged to it (a tmux server it started, workers spawned from
panes, background shells): those escaped dependents lose protected-folder access
the moment the anchor exits.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil

from mpcore.fs import read_plist_dict
from mpcore.process import (
    ProcessResult,
    ProcessTable,
    ResponsibleFn,
    RunnerFn,
    TreeOwner,
    escaped_dependents,
    executable_path,
    process_table,
    responsible_pid,
    run_argv,
    tmux_tree_owner,
    tree_descendants,
)

__all__ = [
    "DependentsSummary",
    "ProcessTable",
    "ResponsibleFn",
    "RunnerFn",
    "TreeOwner",
    "count_dependents_probe",
    "escaped_dependents",
    "executable_path",
    "process_table",
    "remove_retired_app",
    "reset_full_disk_access",
    "responsible_pid",
    "summarize_dependents",
    "tmux_server_pid",
    "tmux_tree_owner",
    "tree_descendants",
]


@dataclass(frozen=True)
class DependentsSummary:
    """Escaped dependents of one anchor PID, grouped by command name."""

    anchor: int | None
    count: int
    by_name: dict[str, int] = field(default_factory=dict)


def summarize_dependents(
    anchor: int | None,
    table: ProcessTable,
    responsible: ResponsibleFn = responsible_pid,
) -> DependentsSummary:
    """Count escaped dependents of an anchor PID; a missing anchor has none."""
    if anchor is None:
        return DependentsSummary(anchor=None, count=0)
    escaped = escaped_dependents(anchor, table, responsible)
    by_name: dict[str, int] = {}
    for _, name in escaped:
        by_name[name] = by_name.get(name, 0) + 1
    return DependentsSummary(anchor=anchor, count=len(escaped), by_name=dict(sorted(by_name.items())))


def count_dependents_probe(
    runner: RunnerFn = run_argv,
    responsible: ResponsibleFn = responsible_pid,
) -> Callable[[str, int], int]:
    """Build a `LaunchdAdapter.dependents_probe` that counts escaped dependents from a fresh process table."""

    def probe(_label: str, anchor_pid: int) -> int:
        return summarize_dependents(anchor_pid, process_table(runner), responsible).count

    return probe


def tmux_server_pid(tmux_bin: str, socket: str, runner: RunnerFn = run_argv) -> int | None:
    """PID of the tmux server on a named socket, or None when no server answers."""
    result = runner([tmux_bin, "-L", socket, "display-message", "-p", "#{pid}"])
    text = result.stdout.decode("utf-8", errors="replace").strip()
    if result.timed_out or result.returncode != 0 or not text.isdigit():
        return None
    return int(text)


def reset_full_disk_access(bundle_id: str, runner: RunnerFn = run_argv) -> bool:
    """Withdraw an app's Full Disk Access entry; call while the app still exists."""
    result = runner(["/usr/bin/tccutil", "reset", "SystemPolicyAllFiles", bundle_id])
    return not result.timed_out and result.returncode == 0


def remove_retired_app(
    app: Path | str,
    *,
    keep: int | None,
    applications_dir: Path,
    table: ProcessTable,
    exe: Callable[[int], str | None] = executable_path,
    reset: Callable[[str], bool] = reset_full_disk_access,
) -> str:
    """Delete a retired anchor app once nothing but `keep` runs from it.

    Only an `.app` directly inside `applications_dir` is eligible. The Full Disk
    Access entry is withdrawn first (only then: earlier would take access from
    what still runs). Returns 'removed', 'removed; access entry left',
    'in use by N' or 'refused'.
    """
    target = os.path.realpath(app)
    if (
        not target.endswith(".app")
        or os.path.dirname(target) != os.path.realpath(applications_dir)
        or not os.path.isdir(target)
    ):
        return "refused"
    users = [pid for pid in table if pid != keep and (exe(pid) or "").startswith(target + "/")]
    if users:
        return f"in use by {len(users)}"
    info = read_plist_dict(os.path.join(target, "Contents", "Info.plist"))
    bundle_id = info.get("CFBundleIdentifier") if info is not None else None
    withdrawn = isinstance(bundle_id, str) and bool(bundle_id) and reset(bundle_id)
    shutil.rmtree(target)
    return "removed" if withdrawn else "removed; access entry left"
