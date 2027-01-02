"""Clear a protected-folder refusal that macOS keeps although the grant is intact.

macOS charges every process of the tmux tree to the anchor app. When it cannot attribute one of them (its
executable was deleted by an upgrade, or it exited while being asked about), the kernel remembers a refusal
for the whole tree: `ls ~/Documents` then fails in every window, System Settings still shows the grant, and
new sessions fail too. Writing to the privacy database drops the remembered answer, so resetting the anchor's
entry for that one folder restores access without restarting anything.

The keeper job runs under its own instance of the same anchor app. Folders it can read while tmux cannot are
stuck; folders neither can read lack the grant, and then nothing is reset.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import time
from typing import Any, Final, Literal

from mpcore.catalog import MessageCatalog
from mpcore.fs import load_json_object, write_json_private
from mpcore.process import ProcessTable, executable_path, responsible_pid, run_argv
from mpcore.tmux import TmuxTarget

from mphost.restart_stale import RunnerFn

MSG = MessageCatalog("mphost")
# Full Disk Access covers all three, so the per-folder entries hold nothing that a reset could lose.
FOLDER_SERVICES: Final[Mapping[str, str]] = {
    "Documents": "SystemPolicyDocumentsFolder",
    "Desktop": "SystemPolicyDesktopFolder",
    "Downloads": "SystemPolicyDownloadsFolder",
}
REPORT_NAME: Final = "tmux-folder-access.json"
STALE_AFTER_SECONDS: Final = 900.0
_DONE: Final = "folder-access-probed"
# stat() is allowed on a refused folder, so a missing folder is told apart from a refused one.
_PROBE: Final = (
    "for d in " + " ".join(FOLDER_SERVICES) + '; do [ -d "$HOME/$d" ] || continue; '
    '/bin/ls "$HOME/$d" >/dev/null 2>&1 || echo "refused:$d"; done; echo ' + _DONE
)
State = Literal["ok", "unknown", "recovered", "stuck", "missing"]


@dataclass(frozen=True)
class FolderAccess:
    """Outcome of one pass: the folders concerned and, when refused, what ran without a file on disk."""

    state: State
    folders: tuple[str, ...] = ()
    suspects: tuple[str, ...] = ()


def refused_in_tmux(target: TmuxTarget, *, tmux_bin: str, runner: RunnerFn = run_argv) -> tuple[str, ...] | None:
    """Folders a process started by the tmux server may not list; None when the server gave no full answer."""
    address = ["-S", target.socket_path] if target.socket_path is not None else ["-L", str(target.socket)]
    result = runner([tmux_bin, *address, "run-shell", _PROBE])
    lines = result.stdout.decode("utf-8", errors="replace").split()
    if result.timed_out or result.returncode != 0 or _DONE not in lines:
        return None
    return tuple(name for name in FOLDER_SERVICES if f"refused:{name}" in lines)


def _readable(folder: Path) -> bool:
    try:
        with os.scandir(folder) as entries:
            next(entries, None)
    except OSError:
        return False
    return True


def programs_without_file(
    anchor: int | None, table: ProcessTable, *, responsible: Callable[[int], int | None] = responsible_pid,
    exe: Callable[[int], str | None] = executable_path,
) -> tuple[str, ...]:
    """Names of the processes charged to `anchor` whose executable is no longer on disk, the usual trigger."""
    if anchor is None:
        return ()
    gone = {
        os.path.basename(command) for pid, (_parent, command) in table.items()
        if responsible(pid) == anchor and not ((path := exe(pid)) and os.path.exists(path))
    }
    return tuple(sorted(gone))


def check_folder_access(
    bundle_id: str, *, probe: Callable[[], tuple[str, ...] | None], home: Path, retry: bool,
    suspects: Callable[[], Sequence[str]] = tuple, runner: RunnerFn = run_argv,
    readable: Callable[[Path], bool] = _readable, sleep: Callable[[float], None] = time.sleep,
) -> FolderAccess:
    """Probe the tmux tree and clear a stuck refusal once; `retry` is False after a reset that did not help."""
    refused = probe()
    if refused is None:
        return FolderAccess("unknown")
    if not refused:
        return FolderAccess("ok")
    missing = tuple(name for name in refused if not readable(home / name))
    if missing:
        return FolderAccess("missing", missing)
    found = tuple(suspects())
    if not retry:
        return FolderAccess("stuck", refused, found)
    for name in refused:
        runner(["/usr/bin/tccutil", "reset", FOLDER_SERVICES[name], bundle_id])
    sleep(1.0)
    left = probe()
    return FolderAccess("stuck", left or refused, found) if left != () else FolderAccess("recovered", refused, found)


def _report(access: FolderAccess, app: str, now: float) -> dict[str, Any]:
    base = {
        "service": MSG.message("folder_access.service"), "updated_at": now, "stale_after_seconds": STALE_AFTER_SECONDS,
        "recovery_title": MSG.message("folder_access.recovery.title"),
        "recovery_detail": MSG.message("folder_access.recovery.detail"),
    }
    if access.state not in ("stuck", "missing"):
        return {"status": "ok", **base}
    fields = {"folders": "、".join(f"~/{name}" for name in access.folders), "app": app}
    return {"status": "critical", **base,
            **{key: MSG.message(f"folder_access.{access.state}.{key}", **fields) for key in ("title", "detail", "action")}}


def guard_folder_access(
    app: str, health_dir: Path, *, check: Callable[[bool], FolderAccess],
    clock: Callable[[], float] = time.time,
) -> FolderAccess:
    """Run one pass and publish it for the service alert center. An unanswered probe changes no report."""
    path = health_dir / REPORT_NAME
    try:
        failing = load_json_object(path).get("status") == "critical"
    except (OSError, ValueError):
        failing = False
    access = check(not failing)
    if access.state != "unknown":
        health_dir.mkdir(parents=True, exist_ok=True)
        write_json_private(path, _report(access, app, clock()))
    return access
