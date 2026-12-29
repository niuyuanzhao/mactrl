"""Prune scratch space, not the state or history of a finished Claude job."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from .session_supervisor_claude import ClaudeCLI
from .session_supervisor_state import TERMINAL, SessionError, finished

JOB_TMP_RETENTION_SECONDS = 14 * 24 * 60 * 60
_MAX_STATE_BYTES = 8 * 1024 * 1024
_MAX_ENTRIES = 500_000
_MAX_DEPTH = 64
_ROSTER_MAX_AGE = 15
_NOFOLLOW = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_STATE, _LOCK, _TIMELINE, _TMP = "state.json", ".state.json.lock", "timeline.jsonl", "tmp"

type _Tree = dict[str, tuple[os.stat_result, _Tree | None]]


class _Uncertain(Exception):
    """A job cannot be confirmed inactive, unchanged or safe to traverse."""


@contextmanager
def _opened(path: Path | str, *, parent: int | None = None, directory: bool = False) -> Iterator[int]:
    fd = os.open(path, _NOFOLLOW | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _info(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _same_inode(a: os.stat_result, b: os.stat_result | None) -> bool:
    return b is not None and os.path.samestat(a, b)


def _unchanged(a: os.stat_result | None, b: os.stat_result | None) -> bool:
    if a is None or b is None:
        return a is b
    return _same_inode(a, b) and (a.st_ctime_ns, a.st_mtime_ns) == (b.st_ctime_ns, b.st_mtime_ns)


def _old(info: os.stat_result, cutoff: int) -> bool:
    return info.st_mtime_ns < cutoff


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _Uncertain
    return result


def _invalid_constant(_token: str) -> Any:
    raise _Uncertain


def _no_live_pid(pid: Any) -> bool:
    if pid is None:
        return True
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass  # permission denied or an invalid PID is not proof of exit
    return False


def _job_identity(job: int, name: str, cutoff: int) -> tuple[set[str], os.stat_result]:
    with _opened(_STATE, parent=job) as fd:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not _old(info, cutoff) or info.st_size > _MAX_STATE_BYTES:
            raise _Uncertain
        with open(fd, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_STATE_BYTES + 1)
        if len(raw) != info.st_size or not _unchanged(info, _info(job, _STATE)):
            raise _Uncertain
    state = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    phase = state.get("state") if isinstance(state, dict) else None
    if not isinstance(phase, str) or phase not in TERMINAL:
        raise _Uncertain
    # Native state.json uses `state`; `tempo` is separately reported and must not indicate work.
    if state.get("status", phase) != phase or state.get("tempo", "idle") != "idle":
        raise _Uncertain
    if not all(_no_live_pid(state.get(key)) for key in ("pid", "workerPid", "worker_pid")):
        raise _Uncertain
    identities = {name}
    for key in ("sessionId", "resumeSessionId"):
        value = state.get(key)
        if value is not None:
            if not isinstance(value, str) or not value:
                raise _Uncertain
            identities.add(value)
    return identities, info


def _live_identities(config: Path) -> set[str]:
    # A resumed worker can exist while its on-disk state still says `done` and carries no PID.
    # The read-only roster is the supervisor's authority for live session identities.
    binary = shutil.which("claude")
    if binary is None:
        raise _Uncertain
    live: set[str] = set()
    for row in ClaudeCLI(binary, env={**os.environ, "CLAUDE_CONFIG_DIR": str(config.absolute())}).sessions():
        phase, pid = row.get("state"), row.get("pid")
        if isinstance(phase, str) and pid is None and row.get("status") != "busy" and finished(row):
            continue
        names = {value for key in ("id", "sessionId") if isinstance(value := row.get(key), str) and value}
        if not names:
            raise _Uncertain
        live.update(names)
    return live


def _recent_transcript(config: int, identities: set[str], cutoff: int) -> bool:
    prefixes = tuple(identities)

    def recent(entry: os.DirEntry[str]) -> bool:
        if not entry.name.endswith(".jsonl") or not entry.name.startswith(prefixes):
            return False
        info = entry.stat(follow_symlinks=False)
        return not stat.S_ISREG(info.st_mode) or not _old(info, cutoff)

    initial = _info(config, "projects")
    if initial is None:
        return False
    with _opened("projects", parent=config, directory=True) as projects, os.scandir(projects) as paths:
        if not _unchanged(initial, os.fstat(projects)):
            raise _Uncertain
        for entry in paths:
            if recent(entry):
                return True
            if entry.is_symlink():
                raise _Uncertain  # an uninspected project could contain the active transcript
            if entry.is_dir(follow_symlinks=False):
                with _opened(entry.name, parent=projects, directory=True) as project, os.scandir(project) as files:
                    before = os.fstat(project)
                    if any(recent(file) for file in files):
                        return True
                    if not _unchanged(before, _info(projects, entry.name)):
                        raise _Uncertain
        if not _unchanged(initial, _info(config, "projects")):
            raise _Uncertain
    return False


def _scan_tmp(fd: int, root: os.stat_result, cutoff: int, remaining: list[int], depth: int = 0) -> tuple[_Tree, int]:
    if depth > _MAX_DEPTH or not _old(root, cutoff):
        raise _Uncertain
    tree: _Tree = {}
    size = 0
    with os.scandir(fd) as entries:
        for entry in entries:
            remaining[0] -= 1
            if remaining[0] < 0:
                raise _Uncertain
            info = entry.stat(follow_symlinks=False)
            if info.st_dev != root.st_dev or not _old(info, cutoff):
                raise _Uncertain
            children = None
            if stat.S_ISDIR(info.st_mode):
                with _opened(entry.name, parent=fd, directory=True) as child:
                    if not _unchanged(info, os.fstat(child)):
                        raise _Uncertain
                    children, child_size = _scan_tmp(child, info, cutoff, remaining, depth + 1)
                    size += child_size
            elif (
                stat.S_ISREG(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or stat.S_ISSOCK(info.st_mode)
                or stat.S_ISFIFO(info.st_mode)
            ) and info.st_nlink == 1:
                size += info.st_size
            else:
                # Unlinking a hard link would also change a possibly external inode's metadata.
                raise _Uncertain
            tree[entry.name] = (info, children)
    if not _unchanged(root, os.fstat(fd)):
        raise _Uncertain
    return tree, size


def _visit_children(fd: int, tree: _Tree, *, remove: bool) -> None:
    # Recheck the whole tree before the first unlink; then remove only the scanned entries.
    for name, (info, children) in tree.items():
        if not _unchanged(info, _info(fd, name)):
            raise _Uncertain
        if children is None:
            if remove:
                os.unlink(name, dir_fd=fd)  # this unlinks a symlink, never its target
        else:
            with _opened(name, parent=fd, directory=True) as child:
                if not _unchanged(info, os.fstat(child)):
                    raise _Uncertain
                _visit_children(child, children, remove=remove)
                if remove:
                    if not _same_inode(info, _info(fd, name)):
                        raise _Uncertain
                    os.rmdir(name, dir_fd=fd)


def _clean_job(config: int, jobs: int, name: str, cutoff: int, *, dry_run: bool,
               protected: Callable[[], set[str]]) -> dict[str, Any] | None:
    with ExitStack() as stack:
        job = stack.enter_context(_opened(name, parent=jobs, directory=True))
        lock = _info(job, _LOCK)
        if lock is not None:
            lock_fd = stack.enter_context(_opened(_LOCK, parent=job))
            if not stat.S_ISREG(lock.st_mode) or not _same_inode(lock, os.fstat(lock_fd)):
                raise _Uncertain
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identities, state = _job_identity(job, name, cutoff)
        timeline = _info(job, _TIMELINE)
        if timeline is not None and (not stat.S_ISREG(timeline.st_mode) or not _old(timeline, cutoff)):
            return None
        tmp = stack.enter_context(_opened(_TMP, parent=job, directory=True))
        root = os.fstat(tmp)
        if root.st_dev != os.fstat(job).st_dev or root.st_dev != os.fstat(jobs).st_dev:
            return None
        tree, size = _scan_tmp(tmp, root, cutoff, [_MAX_ENTRIES])
        if not tree or identities & protected() or _recent_transcript(config, identities, cutoff):
            return None
        _visit_children(tmp, tree, remove=False)
        if (not _same_inode(os.fstat(jobs), _info(config, "jobs"))
                or not _same_inode(os.fstat(job), _info(jobs, name))
                or not _unchanged(lock, _info(job, _LOCK))
                or not _unchanged(state, _info(job, _STATE))
                or not _unchanged(timeline, _info(job, _TIMELINE))
                or not _unchanged(root, _info(job, _TMP))):
            return None
        if not dry_run:
            try:
                _visit_children(tmp, tree, remove=True)
                os.fchmod(tmp, 0o700)
            except (OSError, _Uncertain):
                return {"job_tmp": name, "ended": "failed", "error": "tmp_cleanup_interrupted"}
        return {"job_tmp": name, "bytes": size, "ended": "dry_run" if dry_run else "done"}


def clean_job_tmp(claude_config_dir: Path, *, handed_over: Callable[[], set[str]],
                  retention_seconds: int = JOB_TMP_RETENTION_SECONDS, dry_run: bool = False) -> Iterator[dict[str, Any]]:
    """Report and optionally empty each stale, inactive job's scratch directory."""
    if type(retention_seconds) is not int or retention_seconds <= 0:
        raise ValueError("job tmp retention must be a positive number of seconds")
    cutoff = time.time_ns() - retention_seconds * 1_000_000_000
    live: set[str] | None = None
    refreshed = 0.0

    def protected() -> set[str]:
        nonlocal live, refreshed
        if live is None or time.monotonic() - refreshed >= _ROSTER_MAX_AGE:
            refreshed = time.monotonic()
            try:
                live = _live_identities(claude_config_dir)
            except (OSError, SessionError, _Uncertain, TypeError, ValueError, RecursionError) as exc:
                raise SessionError("live_roster_unverified") from exc
        return live | handed_over()

    try:
        with _opened(claude_config_dir, directory=True) as config:
            with _opened("jobs", parent=config, directory=True) as jobs, os.scandir(jobs) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        report = _clean_job(config, jobs, entry.name, cutoff, dry_run=dry_run, protected=protected)
                        if report is not None:
                            yield report
                    except SessionError:
                        return  # without the live roster no job can be safely cleaned
                    except (OSError, ValueError, RecursionError, _Uncertain):
                        continue  # missing, busy or unclear: a later run can recheck it
    except OSError:
        return  # no accessible, real jobs directory
