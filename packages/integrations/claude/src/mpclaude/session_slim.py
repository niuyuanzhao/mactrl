"""Keep Claude Code's session files from growing without bound.

Claude Code writes the whole task list into the session file with every task reminder, and the whole table of tracked
files with every file snapshot. In a long session those copies are half of the file. This job keeps, of each copy, only
what differs from the one before, so every state can still be put together again. It touches nothing from the point on
where Claude Code still loads the file, and no other kind of line anywhere. The task lists themselves are not touched.
Quiet subagent transcripts and tool outputs can separately be compressed by the filesystem without changing their bytes.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, BinaryIO

from mpcore.fs import file_lock, load_json_object
from mpcore.process import run_argv
from mpcore.scoped_fs import file_snapshot
from mptranscripts.tail import live_start

from .job_tmp_clean import JOB_TMP_RETENTION_SECONDS, clean_job_tmp
from .memory_mcp import open_transcripts
from .paths import state_dir
from .settings import config_dir

MIN_SAVING = 32 * 1024 * 1024
QUIET_SECONDS = 60
HANDOVER_SECONDS = 24 * 60 * 60
INDEX_SECONDS = 15 * 60
COMPRESS_MIN_AGE_SECONDS = 24 * 60 * 60
COMPRESS_MAX_SECONDS = 300
_APFS_SUFFIX = ".apfs-slim"
_APFS_WORK_PREFIX = ".apfs-slim-"
_COMPRESS_COMMAND_TIMEOUT = 300  # per native call, including during unlimited sweeps
_UF_COMPRESSED = getattr(stat, "UF_COMPRESSED", 0x20)
_COMPRESS_MIN_BYTES = 64 * 1024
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


def _handed_over(state: Path) -> set[str]:
    """Sessions whose watches are being moved to a new Claude Code version; that recovery knows its file by its inode."""
    recent = (file for file in (state / "supervisor").glob("sessions/*/*.json") if time.time() - file.stat().st_mtime < HANDOVER_SECONDS)
    found = (load_json_object(file, missing={}, on_invalid="default", default={}) or {} for file in recent)
    return {str(entry.get("session_id")) for entry in found if entry.get("monitor_recovery") and entry.get("phase") != "completed"}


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


def _compression_folders(projects: Path, on_error: Callable[[OSError], None],
                         deadline: float | None) -> Iterator[tuple[Path, int, list[str], list[str]]]:
    """Yield the two attachment trees, with live directory descriptors and no symlink descent."""
    for folder, dirs, names, fd in os.fwalk(projects, follow_symlinks=False, onerror=on_error):
        _compression_time_left(deadline)
        path = Path(folder)
        parts = path.relative_to(projects).parts
        if len(parts) == 2:
            dirs[:] = [name for name in dirs if name in ("subagents", "tool-results")]
        elif len(parts) >= 3:
            yield path, fd, dirs, names
            if parts[2] == "subagents":
                dirs.clear()  # only direct JSONL entries under subagents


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


def _compress_attachment(path: Path, fd: int, before: os.stat_result, state: Path, session: str,
                         deadline: float | None) -> tuple[str, int]:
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
        os.utime(draft, ns=(before.st_atime_ns, before.st_mtime_ns), follow_symlinks=False)
        os.link(draft, stage, dst_dir_fd=fd, follow_symlinks=False)  # never overwrite another staging entry
        try:
            draft.unlink()
            # On APFS, the allocation reported for compressed data can change when the extra link is removed.
            staged = os.stat(stage, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(staged.st_mode) or staged.st_size != before.st_size or staged.st_nlink != 1:
                return "failed", 0
            allocated = before.st_blocks * 512
            saved = allocated - staged.st_blocks * 512
            if not staged.st_flags & _UF_COMPRESSED or saved < max(16384, allocated // 10):
                return "skipped_incompressible", 0
            if session in _handed_over(state):
                raise Busy
            _compression_time_left(deadline)
            _verify_source(path, fd, before)
            os.replace(stage, path.name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(stage, dir_fd=fd)
    return "compressed", saved


def compress_projects(projects: Path, state: Path, *, dry_run: bool = False,
                      min_age_seconds: int = COMPRESS_MIN_AGE_SECONDS, max_seconds: int = COMPRESS_MAX_SECONDS) -> dict[str, Any]:
    """Compress quiet attachment files in place on macOS and return one summary for the entire sweep."""
    if max_seconds < 0:
        raise ValueError("compression time limit must be non-negative")
    counts = dict.fromkeys(("scanned", "compressed", "skipped_already", "skipped_incompressible", "busy", "failed", "saved_bytes"), 0)
    if sys.platform != "darwin" or min_age_seconds <= 0:
        return {**counts, "ended": "unsupported" if sys.platform != "darwin" else "disabled"}
    projects = projects.absolute()
    deadline = time.monotonic() + max_seconds if max_seconds else None
    cutoff = time.time_ns() - min_age_seconds * 1_000_000_000

    def scan_error(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            counts["failed"] += 1

    ended = "dry_run" if dry_run else "done"
    try:
        protected = _handed_over(state)
        for folder, fd, dirs, names in _compression_folders(projects, scan_error, deadline):
            _, session, kind, *_ = folder.relative_to(projects).parts
            try:
                for name in _compression_names(fd, dirs, names, dry_run=dry_run):
                    _compression_time_left(deadline)
                    if kind == "subagents" and not name.endswith(".jsonl"):
                        continue
                    counts["scanned"] += 1
                    try:
                        before = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size < _COMPRESS_MIN_BYTES:
                            continue
                        if before.st_flags & _UF_COMPRESSED:
                            counts["skipped_already"] += 1
                        elif before.st_mtime_ns >= cutoff or session in protected:
                            counts["busy"] += 1
                        elif not dry_run and shutil.disk_usage(folder).free >= max(2 * before.st_size, _COMPRESS_MIN_FREE):
                            outcome, saved = _compress_attachment(folder / name, fd, before, state, session, deadline)
                            counts[outcome] += 1
                            counts["saved_bytes"] += saved
                    except Busy:
                        counts["busy"] += 1
                    except (OSError, subprocess.SubprocessError):
                        counts["failed"] += 1
            except OSError as exc:
                scan_error(exc)
    except _CompressionBudgetExpired:
        ended = "budget"
    except OSError as exc:
        scan_error(exc)
    return {**counts, "ended": ended}


# -- command line --------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Shorten transcripts, compress attachments, and clear stale job scratch space."""
    parser = argparse.ArgumentParser(
        prog="mpclaude-session-slim", description="Shorten transcripts, compress quiet attachments, and clear stale job scratch space.",
    )
    parser.add_argument("--dry-run", action="store_true", help="inspect files without changing them or estimating APFS savings")
    parser.add_argument(
        "--compress-min-age-seconds", type=int, default=COMPRESS_MIN_AGE_SECONDS,
        help="minimum attachment age for APFS compression (default: %(default)s; nonpositive disables compression)",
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
            if not args.dry_run:
                for left in projects.glob(f"*/.*{_SUFFIX}"):
                    left.unlink(missing_ok=True)
            print(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}), flush=True)
            failed = replaced = 0
            for report in slim_sessions(projects, state, dry_run=args.dry_run):
                print(json.dumps(report), flush=True)
                failed += report["ended"] in ("failed", "disk full")
                replaced += report["ended"] == "done"
            for report in clean_job_tmp(config, handed_over=lambda: _handed_over(state), dry_run=args.dry_run,
                                        retention_seconds=args.job_tmp_retention_seconds):
                print(json.dumps(report), flush=True)
                failed += report["ended"] == "failed"
            compressed = compress_projects(projects, state, dry_run=args.dry_run,
                                           min_age_seconds=args.compress_min_age_seconds, max_seconds=args.compress_max_seconds)
            print(json.dumps({"apfs_compress": compressed}), flush=True)
            failed += compressed["failed"]
            if replaced and (index := open_transcripts()) is not None:  # the index starts over with a replaced file; not in a request
                print(json.dumps({"index": index.backfill_index(max_seconds=INDEX_SECONDS)}), flush=True)
    except BlockingIOError:
        print("another run is at work", file=sys.stderr)
        return 0
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
