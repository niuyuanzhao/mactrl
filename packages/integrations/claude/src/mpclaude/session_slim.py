"""Keep Claude Code's session files from growing without bound.

Claude Code writes the whole task list into the session file with every task reminder, and the whole table of tracked
files with every file snapshot. In a long session those copies are half of the file. This job keeps, of each copy, only
what differs from the one before, so every state can still be put together again. It touches nothing from the point on
where Claude Code still loads the file, and no other kind of line anywhere. The task lists themselves are not touched.
Quiet files can separately be compressed by the filesystem without changing their logical contents.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

from mpcore.fs import file_lock, load_json_object, write_json_private
from mpcore.process import run_argv
from mpcore.scoped_fs import file_snapshot, open_scoped_regular, open_scoped_root
from mptranscripts.tail import live_start

from .job_tmp_clean import (
    JOB_TMP_RETENTION_SECONDS, _ROSTER_MAX_AGE, _Uncertain, _invalid_constant, _live_identities, _unique_object, clean_job_tmp,
)
from .memory_mcp import open_transcripts
from .paths import state_dir
from .session_supervisor_state import SessionError
from .settings import config_dir

MIN_SAVING = 32 * 1024 * 1024
QUIET_SECONDS = 60
HANDOVER_SECONDS = 24 * 60 * 60
INDEX_SECONDS = 15 * 60
COMPRESS_MAX_SECONDS = 300
_FULL_INTERVAL_SECONDS = 6 * 60 * 60
_APFS_SUFFIX = ".apfs-slim"
_APFS_WORK_PREFIX = ".apfs-slim-"
_COMPRESS_COMMAND_TIMEOUT = 300  # per native call, including during unlimited sweeps
_UF_COMPRESSED = getattr(stat, "UF_COMPRESSED", 0x20)
_KIB = 1024
# Minimum quiet age, logical bytes and allocation savings.
_APFS_POLICY = {
    "tool-results": (1800, 64 * _KIB, 16 * _KIB),
    "subagents": (7200, 64 * _KIB, 16 * _KIB),
    "file-history": (1800, 32 * _KIB, 8 * _KIB),
    "transcript": (86400, 64 * _KIB, 16 * _KIB),
}
_APFS_POLICY_VERSION = 1  # bump when changing compression or acceptance policy
_APFS_CACHE_LIMIT = 65536
_APFS_TRANSCRIPT_LIMIT = 8  # bound top-level transcript replacements per sweep
_REGISTRATION_MAX_BYTES = 64 * _KIB
_TAR_MIN_BYTES = 4 * 1024 * 1024
_COMPRESS_MIN_FREE = 256 * 1024 * 1024
_TAR_PIPE = '/usr/bin/tar -cf - --no-recursion -C "$1" -- "./$2" | /usr/bin/tar --hfsCompression -xf - -C "$3"'
CHANGES_ONLY = "changesOnly"  # set on a shortened line: its list holds what changed since the line of that kind before
_SUFFIX = ".slim"
_BLOCK = 8 * 1024 * 1024
_HEAD = 512  # what a line is about stands at its beginning
_REMINDER, _SNAPSHOT = b'"attachment":{"type":"task_reminder"', b'{"type":"file-history-snapshot"'

Edit = tuple[int, int, bytes]


class Busy(Exception):
    """The session is being written to; a later run comes back to it."""


# -- shortening ----------------------------------------------------------------------------------------------


def _listed(record: dict[str, Any]) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Where a line keeps its list, and the list as one entry per task or file."""
    if record["type"] == "attachment":
        holder, field = record["attachment"], "content"
        return holder, field, {task["id"]: task for task in holder[field]}
    holder, field = record["snapshot"], "trackedFileBackups"
    return holder, field, dict(holder[field])


def shorten(record: dict[str, Any], before: dict[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return the shortened line, or None to leave it, and the full list as it stood at this line.

    A list that lost entries is left whole, because a list of changes could not say so.
    """
    holder, field, listed = _listed(record)
    if record.get(CHANGES_ONLY):
        return None, {**(before or {}), **listed}
    if before is None or not before.keys() <= listed.keys():
        return None, listed
    changed = {name: entry for name, entry in listed.items() if before.get(name) != entry}
    holder[field] = list(changed.values()) if isinstance(holder[field], list) else changed
    record.pop("rendered", None)  # the same list once more, as text
    return {**record, CHANGES_ONLY: True}, listed


def edits(path: Path) -> Iterator[Edit]:
    """Yield ``(start, end, replacement)`` for each line worth shortening, in file order."""
    at = 0
    before: dict[bytes, dict[str, Any]] = {}
    with open(path, "rb") as handle:
        live = live_start(handle)
        for line in handle:
            start, at = at, at + len(line)
            if at > live:
                return
            kind = _SNAPSHOT if line.startswith(_SNAPSHOT) else _REMINDER if _REMINDER in line[:_HEAD] else b""
            if not kind:
                continue
            try:
                short, before[kind] = shorten(json.loads(line), before.get(kind))
            except (ValueError, KeyError, TypeError, AttributeError):
                before.pop(kind, None)  # not the shape this job knows: keep it, and start over with the next one
                continue
            if short is not None and len(text := json.dumps(short, separators=(",", ":")).encode() + b"\n") < len(line):
                yield start, at, text


# -- replacing -----------------------------------------------------------------------------------------------


def _copy(source: BinaryIO, target: BinaryIO, start: int, end: int | None = None) -> None:
    """Append a range of ``source`` to ``target``, up to the present end of the file without ``end``."""
    source.seek(start)
    while block := source.read(_BLOCK if end is None else min(_BLOCK, end - source.tell())):
        target.write(block)


def rewrite(path: Path, changes: list[Edit]) -> None:
    """Replace a session file by its shortened copy without losing a line that is written meanwhile.

    Claude Code opens the file by name for every line it adds. What reaches the old file after the last look at it is
    read from there once the new file is in place. Raises ``Busy`` when the session is at work.
    """
    draft = path.with_name(f".{path.name}{_SUFFIX}")
    saved = sum(end - start - len(text) for start, end, text in changes)
    try:
        with open(path, "rb") as source:
            subprocess.run(["/bin/cp", "-c", str(path), str(draft)], check=True)  # shares the unchanged beginning on APFS
            with open(draft, "r+b") as target:
                target.truncate(changes[0][0])
                target.seek(0, os.SEEK_END)
                for (_, end, text), following in zip(changes, [*(start for start, _, _ in changes[1:]), None], strict=True):
                    target.write(text)
                    _copy(source, target, end, following)
                target.flush()
                os.fsync(target.fileno())
                known = os.fstat(source.fileno())
                if source.tell() != known.st_size or target.tell() != known.st_size - saved or time.time() - known.st_mtime < QUIET_SECONDS:
                    raise Busy
            os.utime(draft, ns=(known.st_atime_ns, known.st_mtime_ns))
            os.replace(draft, path)
            for _ in range(5):
                time.sleep(0.1)
                if late := source.read():
                    with open(path, "ab") as target:
                        target.write(late)
    finally:
        draft.unlink(missing_ok=True)


def _handed_over(state: Path, *, strict: bool = False) -> set[str]:
    """Sessions whose watches are being moved to a new Claude Code version; recovery is tied to the inode."""
    root = state / "supervisor" / "sessions"
    cutoff = time.time() - HANDOVER_SECONDS
    protected: set[str] = set()
    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise OSError("handover state is not a directory")
    except FileNotFoundError:
        return protected

    def on_error(exc: OSError) -> None:
        if strict:
            raise exc

    for folder, dirs, names, fd in os.fwalk(root, follow_symlinks=False, onerror=on_error):
        if Path(folder) == root:
            if strict and any(stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode) for name in dirs):
                raise _Uncertain
            continue
        dirs.clear()
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                if os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime <= cutoff:
                    continue
                row = (_read_status_json(fd, name, 8 * 1024 * 1024) if strict else
                       load_json_object(Path(folder) / name, missing={}, on_invalid="default", default={}))
            except FileNotFoundError:
                if strict:
                    raise
                continue
            if row.get("monitor_recovery") and row.get("phase") != "completed":
                sid = row.get("session_id")
                if strict and (not isinstance(sid, str) or not sid):
                    raise _Uncertain
                protected.add(str(sid))
    return protected


def slim_sessions(projects: Path, state: Path, *, dry_run: bool = False) -> Iterator[dict[str, Any]]:
    """Shorten every session file with enough to gain and report each one."""
    for path in sorted(projects.glob("*/*.jsonl")):
        try:
            size = path.stat().st_size
            if path.is_symlink() or size < MIN_SAVING:
                continue
            changes = list(edits(path))
            saved = sum(end - start - len(text) for start, end, text in changes)
            if saved < MIN_SAVING:
                continue
            report = {"session": path.stem, "bytes": size, "saved": saved, "lines": len(changes)}
            if dry_run:
                yield {**report, "ended": "dry run"}
            elif path.stem in _handed_over(state) or time.time() - path.stat().st_mtime < QUIET_SECONDS:
                yield {**report, "ended": "busy"}
            elif shutil.disk_usage(path).free < 2 * size:
                yield {**report, "ended": "disk full"}
            else:
                rewrite(path, changes)
                yield {**report, "ended": "done"}
        except Busy:
            yield {**report, "ended": "busy"}
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            yield {"session": path.stem, "ended": "failed", "error": str(exc)}


# -- transparent APFS compression ----------------------------------------------------------------------------


class _CompressionBudgetExpired(Exception):
    """The sweep has no time left for another native copy."""


def _read_status_json(fd: int, name: str, max_bytes: int) -> dict[str, Any]:
    with os.fdopen(open_scoped_regular(name, dir_fd=fd), "rb") as stream:
        before = os.fstat(stream.fileno())
        raw = stream.read(max_bytes + 1)
        if (len(raw) != before.st_size or len(raw) > max_bytes
                or file_snapshot(before) != file_snapshot(os.stat(name, dir_fd=fd, follow_symlinks=False))):
            raise _Uncertain
    row = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if not isinstance(row, dict):
        raise _Uncertain
    return row


def _registered_sessions(config: Path) -> set[str]:
    """Read native PID registrations without following links or opening special files."""
    root = config.resolve(strict=True) / "sessions"
    try:
        fd = open_scoped_root(root)
    except FileNotFoundError:
        return set()
    live: set[str] = set()
    try:
        before = os.fstat(fd)
        for name in os.listdir(fd):
            if not name.endswith(".json"):
                continue
            row = _read_status_json(fd, name, _REGISTRATION_MAX_BYTES)
            pid, sid = row.get("pid"), row.get("sessionId")
            if type(pid) is not int or pid <= 0 or not isinstance(sid, str) or not sid.strip():
                raise _Uncertain
            if name != f"{pid}.json":
                raise _Uncertain
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass  # Permission denial still means the session may be alive.
            live.add(sid.casefold())
        if file_snapshot(before) != file_snapshot(root.lstat()):
            raise _Uncertain
    finally:
        os.close(fd)
    return live


def _compression_folders(projects: Path, on_error: Callable[[OSError], None],
                         deadline: float | None) -> Iterator[tuple[Path, int, list[str], list[str], str, str]]:
    """Yield candidate folders with pinned descriptors, without descending into symlinks."""
    for root in (projects, projects.parent / "file-history"):
        try:
            if not stat.S_ISDIR(root.lstat().st_mode):
                continue
        except FileNotFoundError:
            continue
        for folder, dirs, names, fd in os.fwalk(root, follow_symlinks=False, onerror=on_error):
            _compression_time_left(deadline)
            path = Path(folder)
            parts = path.relative_to(root).parts
            if not parts:
                continue
            if root != projects:
                yield path, fd, dirs, names, "file-history", parts[0]
                dirs.clear()
            elif len(parts) == 1:
                yield path, fd, dirs, names, "transcript", ""
            elif len(parts) == 2:
                dirs[:] = [name for name in dirs if name in ("subagents", "tool-results")]
            else:
                yield path, fd, dirs, names, parts[2], parts[1]
                if parts[2] == "subagents":
                    dirs.clear()


def _uuid_transcript(name: str) -> bool:
    if not name.endswith(".jsonl"):
        return False
    sid = name[:-6]
    try:
        return str(UUID(sid)) == sid.lower()
    except ValueError:
        return False


def _compression_protection(config: Path, state: Path, deadline: float | None) -> Callable[..., bool]:
    """Check the live roster lazily, then recheck all sources before publishing a sensitive copy."""
    roster: set[str] | None = None
    handover: set[str] | None = None
    refreshed = -float("inf")

    def blocked(kind: str, sid: str, *, publish: bool = False) -> bool:
        nonlocal roster, handover, refreshed
        sid = sid.casefold()
        try:
            if kind != "tool-results":
                now = time.monotonic()
                if publish or now - refreshed >= _ROSTER_MAX_AGE:
                    _compression_time_left(deadline)
                    refreshed = now
                    roster = None
                    roster = {name.casefold() for name in _live_identities(config)}
                    _compression_time_left(deadline)
                if roster is None or sid in roster or sid in _registered_sessions(config):
                    return True
            if publish or handover is None:
                handover = None
                handover = {name.casefold() for name in _handed_over(state, strict=True)}
            return sid in handover
        except (OSError, SessionError, _Uncertain, TypeError, ValueError, RecursionError, OverflowError):
            return True

    return blocked


def _compression_names(fd: int, dirs: list[str], names: list[str], *, dry_run: bool) -> Iterator[str]:
    """Exclude the private staging namespace and remove leftovers before processing this folder."""
    work = [name for name in dirs if name.startswith(_APFS_WORK_PREFIX)]
    stages = {name for name in names if name.startswith(".") and name.endswith(_APFS_SUFFIX)}
    if not dry_run:
        for name in work:
            with suppress(FileNotFoundError):
                if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    shutil.rmtree(name, dir_fd=fd)
        for name in stages:
            with suppress(FileNotFoundError):
                if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=fd)
    dirs[:] = [name for name in dirs if name not in work]
    yield from (name for name in names if name not in stages)


def _compression_time_left(deadline: float | None) -> float:
    remaining = float("inf") if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        raise _CompressionBudgetExpired
    return remaining


def _run_compressor(argv: list[str], deadline: float | None) -> None:
    remaining = _compression_time_left(deadline)
    timeout = min(_COMPRESS_COMMAND_TIMEOUT, remaining)
    # The fixed tar pipeline uses positional arguments only. In particular, do not inherit BASH_ENV or tar options.
    result = run_argv(argv, timeout=timeout, max_output_bytes=4096, env={"LC_ALL": "en_US.UTF-8"})
    if result.timed_out:
        if timeout == remaining:
            raise _CompressionBudgetExpired
        raise subprocess.TimeoutExpired(argv, timeout)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, argv, stderr=result.stderr)


def _verify_source(path: Path, fd: int, before: os.stat_result) -> None:
    try:
        # Check that the subprocess pathname and the pinned parent still designate this file.
        if not os.path.samestat(path.parent.stat(follow_symlinks=False), os.fstat(fd)):
            raise Busy
        current = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if file_snapshot(current) != file_snapshot(before):
            raise Busy
    except (FileNotFoundError, NotADirectoryError):
        raise Busy from None


def _copy_creation_time(source: int, target: int) -> None:
    # Darwin's ATTR_CMN_CRTIME returns a 4-byte length followed by a 64-bit timespec.
    attrs = struct.pack("=HHIIIII", 5, 0, 0x200, 0, 0, 0, 0)
    libc = ctypes.CDLL(None, use_errno=True)
    get, set_ = libc.fgetattrlist, libc.fsetattrlist
    get.argtypes = set_.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong)
    stamp = ctypes.create_string_buffer(20)
    if get(source, attrs, stamp, len(stamp), 0) or set_(target, attrs, stamp.raw[4:], 16, 0):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _verify_contents(path: Path, fd: int, stage: str, before: os.stat_result, staged: os.stat_result,
                     deadline: float | None) -> os.stat_result | None:
    with (os.fdopen(open_scoped_regular(path.name, dir_fd=fd), "rb") as original,
          os.fdopen(open_scoped_regular(stage, dir_fd=fd), "rb") as compressed):
        if file_snapshot(os.fstat(original.fileno())) != file_snapshot(before):
            raise Busy
        if file_snapshot(os.fstat(compressed.fileno())) != file_snapshot(staged):
            return None
        while True:
            _compression_time_left(deadline)
            first = original.read(_BLOCK)
            if first != compressed.read(_BLOCK):
                _verify_source(path, fd, before)
                return None
            if not first:
                _copy_creation_time(original.fileno(), compressed.fileno())
                os.utime(compressed.fileno(), ns=(before.st_atime_ns, before.st_mtime_ns))
                return os.fstat(compressed.fileno())


def _compress_attachment(path: Path, fd: int, before: os.stat_result, min_saving: int,
                         can_publish: Callable[[], bool], deadline: float | None,
                         on_replaced: Callable[[Path, os.stat_result, os.stat_result], None] | None) -> tuple[str, int]:
    """Stage a compressed copy privately, then publish through a sibling only if the source still matches."""
    stage = f".{path.name}{_APFS_SUFFIX}"
    _verify_source(path, fd, before)
    with tempfile.TemporaryDirectory(prefix=_APFS_WORK_PREFIX, dir=path.parent) as work:
        draft = Path(work) / "ditto"
        _verify_source(path, fd, before)
        try:
            _run_compressor(["/usr/bin/ditto", "--noclone", "--hfsCompression", str(path), str(draft)], deadline)
            _verify_source(path, fd, before)
            result = draft.stat(follow_symlinks=False)
            if not result.st_flags & _UF_COMPRESSED and path.suffix == ".jsonl" and before.st_size >= _TAR_MIN_BYTES:
                draft.unlink()
                _run_compressor(["/bin/bash", "-o", "pipefail", "-c", _TAR_PIPE, "apfs-slim",
                                 str(path.parent), path.name, work], deadline)
                draft = Path(work) / path.name
                _verify_source(path, fd, before)
                result = draft.stat(follow_symlinks=False)
        except (OSError, subprocess.SubprocessError):
            _verify_source(path, fd, before)
            raise
        if not stat.S_ISREG(result.st_mode) or result.st_size != before.st_size:
            return "failed", 0
        if not result.st_flags & _UF_COMPRESSED:
            return "skipped_incompressible", 0
        os.chmod(draft, stat.S_IMODE(before.st_mode), follow_symlinks=False)
        os.link(draft, stage, dst_dir_fd=fd, follow_symlinks=False)  # never overwrite another staging entry
        try:
            draft.unlink()
            # On APFS, the allocation reported for compressed data can change when the extra link is removed.
            staged = os.stat(stage, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(staged.st_mode) or staged.st_size != before.st_size or staged.st_nlink != 1:
                return "failed", 0
            allocated = before.st_blocks * 512
            saved = allocated - staged.st_blocks * 512
            if not staged.st_flags & _UF_COMPRESSED or saved < min_saving or 10 * saved < allocated:
                return "skipped_incompressible", 0
            final = _verify_contents(path, fd, stage, before, staged, deadline)
            if final is None or (final.st_mode, final.st_uid, final.st_gid, final.st_flags, final.st_nlink,
                                 final.st_size, final.st_atime_ns, final.st_mtime_ns, final.st_birthtime) != (
                before.st_mode, before.st_uid, before.st_gid, before.st_flags | _UF_COMPRESSED, 1,
                before.st_size, before.st_atime_ns, before.st_mtime_ns, before.st_birthtime,
            ):
                return "failed", 0
            if not can_publish():
                raise Busy
            _compression_time_left(deadline)
            if file_snapshot(final) != file_snapshot(os.stat(stage, dir_fd=fd, follow_symlinks=False)):
                return "failed", 0
            _verify_source(path, fd, before)
            os.replace(stage, path.name, src_dir_fd=fd, dst_dir_fd=fd)
            if on_replaced is not None:
                published = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                if file_snapshot(final)[:4] == file_snapshot(published)[:4]:
                    on_replaced(path, before, published)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(stage, dir_fd=fd)
    return "compressed", saved


def compress_projects(projects: Path, state: Path, *, dry_run: bool = False,
                      min_age_seconds: int | None = None, max_seconds: int = COMPRESS_MAX_SECONDS,
                      on_transcript_replaced: Callable[[Path, os.stat_result, os.stat_result], None] | None = None,
                      ) -> dict[str, Any]:
    """Compress quiet files; notify the caller with verified before/after stats for replaced transcripts."""
    if max_seconds < 0:
        raise ValueError("compression time limit must be non-negative")
    counts = dict.fromkeys(("scanned", "compressed", "compressed_transcripts", "skipped_already", "skipped_cached",
                            "skipped_incompressible", "busy", "failed", "saved_bytes"), 0)
    if sys.platform != "darwin" or (min_age_seconds is not None and min_age_seconds <= 0):
        return {**counts, "ended": "unsupported" if sys.platform != "darwin" else "disabled"}
    projects = projects.absolute()
    deadline = time.monotonic() + max_seconds if max_seconds else None
    started = time.time_ns()
    blocked = _compression_protection(projects.parent, state, deadline)
    cache_path = state / "apfs-skip.json"
    try:
        previous = load_json_object(cache_path, missing={}, on_invalid="default", default={})
    except (OSError, RecursionError):
        previous = {}
        counts["failed"] += 1
    cache = dict(islice(previous.items(), _APFS_CACHE_LIMIT))
    observed: set[str] = set()

    ended = "dry_run" if dry_run else "done"

    def scan_error(exc: OSError) -> None:
        nonlocal ended
        if not isinstance(exc, FileNotFoundError):
            counts["failed"] += 1
            ended = "failed"
    try:
        for folder, fd, dirs, names, kind, parent_sid in _compression_folders(projects, scan_error, deadline):
            min_age, min_bytes, min_saving = _APFS_POLICY[kind]
            cutoff = started - max(min_age, min_age_seconds or 0) * 1_000_000_000
            try:
                for name in _compression_names(fd, dirs, names, dry_run=dry_run):
                    _compression_time_left(deadline)
                    if ((kind == "subagents" and not name.endswith(".jsonl"))
                            or (kind == "transcript" and not _uuid_transcript(name))):
                        continue
                    counts["scanned"] += 1
                    path = folder / name
                    key = str(path.relative_to(projects.parent))
                    try:
                        try:
                            before = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        identity = [*file_snapshot(before), _APFS_POLICY_VERSION]
                        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size < min_bytes:
                            continue
                        if cache.get(key) == identity:
                            observed.add(key)
                            counts["skipped_cached"] += 1
                            continue
                        cache.pop(key, None)
                        sid = parent_sid or path.stem
                        if before.st_flags & _UF_COMPRESSED:
                            counts["skipped_already"] += 1
                        elif before.st_mtime_ns > cutoff or blocked(kind, sid):
                            counts["busy"] += 1
                        elif (not dry_run and (kind != "transcript" or counts["compressed_transcripts"] < _APFS_TRANSCRIPT_LIMIT)
                              and shutil.disk_usage(folder).free >= max(2 * before.st_size, _COMPRESS_MIN_FREE)):
                            saving = 16 * _KIB if kind == "file-history" and before.st_size >= 64 * _KIB else min_saving
                            outcome, saved = _compress_attachment(
                                path, fd, before, saving, lambda: not blocked(kind, sid, publish=True), deadline,
                                on_transcript_replaced if kind == "transcript" else None,
                            )
                            counts[outcome] += 1
                            counts["saved_bytes"] += saved
                            counts["compressed_transcripts"] += kind == "transcript" and outcome == "compressed"
                            if outcome == "skipped_incompressible" and len(cache) < _APFS_CACHE_LIMIT:
                                _verify_source(path, fd, before)
                                cache[key] = identity
                                observed.add(key)
                    except Busy:
                        counts["busy"] += 1
                    except (OSError, subprocess.SubprocessError, ValueError):
                        counts["failed"] += 1
            except OSError as exc:
                scan_error(exc)
    except _CompressionBudgetExpired:
        ended = "budget"
    except OSError as exc:
        scan_error(exc)
    if ended == "done":
        cache = {key: identity for key, identity in cache.items() if key in observed}
    if not dry_run and cache != previous:
        try:
            write_json_private(cache_path, cache)
        except OSError:
            counts["failed"] += 1
    return {**counts, "ended": ended}


# -- command line --------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Compress quiet files every run; scheduled runs limit full maintenance to every six hours."""
    parser = argparse.ArgumentParser(
        prog="mpclaude-session-slim", description="Shorten transcripts, compress quiet files, and clear stale job scratch space.",
    )
    parser.add_argument("--dry-run", action="store_true", help="inspect files without changing them or estimating APFS savings")
    parser.add_argument("--scheduled", action="store_true", help="run full maintenance only if due; always sweep APFS")
    parser.add_argument(
        "--compress-min-age-seconds", type=int,
        help="raise the per-kind minimum age for compression; a nonpositive value disables compression",
    )
    parser.add_argument(
        "--compress-max-seconds", type=int, default=COMPRESS_MAX_SECONDS,
        help="time limit for the APFS compression sweep (default: %(default)s; 0 removes the sweep limit)",
    )
    parser.add_argument(
        "--job-tmp-retention-seconds", type=int,
        default=os.environ.get("JOB_TMP_RETENTION_SECONDS", JOB_TMP_RETENTION_SECONDS),
        help="minimum job scratch age in seconds (default: 14 days, or JOB_TMP_RETENTION_SECONDS)",
    )
    args = parser.parse_args(argv)
    if args.job_tmp_retention_seconds <= 0:
        parser.error("job tmp retention must be a positive number of seconds")
    if args.compress_max_seconds < 0:
        parser.error("compression time limit must be non-negative")
    config, state = config_dir(), state_dir()
    projects = config / "projects"
    try:
        with file_lock(state / "session-slim.lock", blocking=False):
            started = time.time()
            marker = state / "session-slim-cadence.json"
            last_full = None
            if args.scheduled:
                record = load_json_object(marker, missing={}, on_invalid="default", default={})
                last_full = record.get("last_full_run_at")
            full = (not args.scheduled or type(last_full) not in (int, float) or not 0 <= last_full <= started
                    or started - last_full >= _FULL_INTERVAL_SECONDS)
            print(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "full": full}), flush=True)
            failed = replaced = 0
            if full:
                if not args.dry_run:
                    write_json_private(marker, {"last_full_run_at": started})
                    for left in projects.glob(f"*/.*{_SUFFIX}"):
                        left.unlink(missing_ok=True)
                for report in slim_sessions(projects, state, dry_run=args.dry_run):
                    print(json.dumps(report), flush=True)
                    failed += report["ended"] in ("failed", "disk full")
                    replaced += report["ended"] == "done"
                for report in clean_job_tmp(config, handed_over=lambda: _handed_over(state), dry_run=args.dry_run,
                                            retention_seconds=args.job_tmp_retention_seconds):
                    print(json.dumps(report), flush=True)
                    failed += report["ended"] == "failed"
            replacements: list[tuple[Path, os.stat_result, os.stat_result]] = []
            compressed = compress_projects(
                projects, state, dry_run=args.dry_run, min_age_seconds=args.compress_min_age_seconds,
                max_seconds=args.compress_max_seconds,
                on_transcript_replaced=lambda *replacement: replacements.append(replacement),
            )
            print(json.dumps({"apfs_compress": compressed}), flush=True)
            failed += compressed["failed"]
            if not args.dry_run and (replaced or compressed["compressed_transcripts"]):
                try:
                    index = open_transcripts()
                    if index is not None:
                        try:
                            for path, before, after in replacements:
                                index.sync_replaced_session(path, before, after)
                            print(json.dumps({"index": index.backfill_index(max_seconds=INDEX_SECONDS)}), flush=True)
                        finally:
                            index.close()
                except (OSError, sqlite3.Error, ValueError) as exc:
                    print(json.dumps({"index_error": str(exc)}), flush=True)
                    failed += 1
    except BlockingIOError:
        print("another run is at work", file=sys.stderr)
        return 0
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
