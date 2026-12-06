"""Retired-anchor handover: keep a replaced anchor job until nothing is charged to it.

After a migration the previous anchor job stays loaded as a keeper: processes
that escaped its tree (workers started from panes, their background shells) are
still charged to it and would lose protected-folder access if it exited. One
`keeper_step` per retired label boots the job out only when its successor is
loaded and its escaped-dependent count is zero, and removes its app bundle only
when that bundle is not the successor's anchor and nothing else runs from it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import os
from pathlib import Path

from mpcore.launchd import LaunchdAdapter
from mpcore.reconcile import PlanAction

from mphost.anchors import DependentsSummary

_APP_MARKER = ".app/Contents/MacOS/"


@dataclass(frozen=True)
class KeeperOutcome:
    """Decision for one retired label in one keeper pass."""

    label: str
    state: str  # gone | waiting-successor | keeping | retired
    detail: str = ""


def _app_of(executable: str | None) -> str | None:
    if not executable or _APP_MARKER not in executable:
        return None
    return executable.split(_APP_MARKER, 1)[0] + ".app"


def keeper_step(
    retired: Sequence[str],
    successor: str,
    *,
    adapter: LaunchdAdapter,
    dependents: Callable[[int], DependentsSummary],
    executable_of: Callable[[int], str | None],
    successor_app: Path,
    remove_app: Callable[[str, int], str],
    descendants: Callable[[int], Sequence[tuple[int, str]]] | None = None,
    tmux_owner_pid: Callable[[], int | None] | None = None,
) -> list[KeeperOutcome]:
    """Run one handover pass over the retired labels.

    A retired anchor is booted out only once its successor is loaded AND nothing
    still depends on it — neither escaped dependents outside its tree, nor live
    descendants inside its own tree (e.g. a live `tmux` server before migration
    stops it), nor a live tmux server charged to it.
    """
    outcomes: list[KeeperOutcome] = []
    successor_loaded = adapter.is_loaded(successor)
    keep_app = os.path.realpath(successor_app)
    live_tmux_owner = tmux_owner_pid() if tmux_owner_pid is not None else None
    for label in retired:
        if label == successor or not adapter.is_loaded(label):
            outcomes.append(KeeperOutcome(label, "gone"))
            continue
        if not successor_loaded:
            outcomes.append(KeeperOutcome(label, "waiting-successor", f"{successor} is not loaded"))
            continue
        anchor = adapter.running_pid(label)
        if anchor is not None and live_tmux_owner == anchor:
            outcomes.append(KeeperOutcome(label, "keeping", f"live tmux server is still charged to pid {anchor}"))
            continue
        if anchor is not None and descendants is not None:
            inside = list(descendants(anchor))
            if inside:
                by_name: dict[str, int] = {}
                for _, name in inside:
                    by_name[name] = by_name.get(name, 0) + 1
                names = ", ".join(f"{name} x{count}" for name, count in sorted(by_name.items()))
                outcomes.append(KeeperOutcome(label, "keeping", f"{len(inside)} live in tree of pid {anchor}: {names}"))
                continue
        summary = dependents(anchor) if anchor is not None else DependentsSummary(anchor=None, count=0)
        if summary.count:
            names = ", ".join(f"{name} x{count}" for name, count in summary.by_name.items())
            outcomes.append(KeeperOutcome(label, "keeping", f"{summary.count} charged to pid {anchor}: {names}"))
            continue
        detail = ""
        app = _app_of(executable_of(anchor)) if anchor is not None else None
        if app is not None and os.path.realpath(app) != keep_app:
            detail = f"{app}: {remove_app(app, anchor)}; "
        adapter.apply_action(PlanAction(op="remove", id=label, reason="retired anchor has no dependents"))
        outcomes.append(KeeperOutcome(label, "retired", f"{detail}booted out"))
    return outcomes
