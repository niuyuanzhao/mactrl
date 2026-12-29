"""Keep Claude Code's session files from growing without bound.

Claude Code writes the whole task list into the session file with every task reminder, and the whole table of tracked
files with every file snapshot. In a long session those copies are half of the file. This job keeps, of each copy, only
what differs from the one before, so every state can still be put together again. It touches nothing from the point on
where Claude Code still loads the file, and no other kind of line anywhere. The task lists themselves are not touched.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

from mpcore.fs import file_lock, load_json_object
from mptranscripts.tail import live_start

from .job_tmp_clean import JOB_TMP_RETENTION_SECONDS, clean_job_tmp
from .memory_mcp import open_transcripts
from .paths import state_dir
from .settings import config_dir

MIN_SAVING = 32 * 1024 * 1024
QUIET_SECONDS = 60
HANDOVER_SECONDS = 24 * 60 * 60
INDEX_SECONDS = 15 * 60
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


# -- command line --------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Run both Claude Code housekeeping jobs on the existing background schedule."""
    parser = argparse.ArgumentParser(
        prog="mpclaude-session-slim", description="Shorten session files and clear stale, stopped job scratch space.",
    )
    parser.add_argument("--dry-run", action="store_true", help="only say what would be saved")
    parser.add_argument(
        "--job-tmp-retention-seconds", type=int,
        default=os.environ.get("JOB_TMP_RETENTION_SECONDS", JOB_TMP_RETENTION_SECONDS),
        help="minimum job scratch age in seconds (default: 14 days, or JOB_TMP_RETENTION_SECONDS)",
    )
    args = parser.parse_args(argv)
    if args.job_tmp_retention_seconds <= 0:
        parser.error("job tmp retention must be a positive number of seconds")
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
            if replaced and (index := open_transcripts()) is not None:  # the index starts over with a replaced file; not in a request
                print(json.dumps({"index": index.backfill_index(max_seconds=INDEX_SECONDS)}), flush=True)
    except BlockingIOError:
        print("another run is at work", file=sys.stderr)
        return 0
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
