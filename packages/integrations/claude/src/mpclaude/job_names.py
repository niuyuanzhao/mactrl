"""Keep background job names in step with the newest name a session gave itself.

Claude Code writes `agent-name` records when a session renames itself, but its job
state sync copies the older `jobs/<id>/state.json` name back onto the session. This
follower writes the newest first-seen agent name into `state.json` so the official
sync propagates it instead of reverting it. Only `nameSource == "auto"` jobs are
touched, each new name is attempted at most MAX_WRITES times, and the state file is
replaced only when its canonical JSON form is byte-identical to what was read.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mpcore.fs import DigestMismatchError, file_lock, sha256_hex, write_file_locked

from .paths import state_dir
from .titles import TitleResolver

AGENT_NAME_HEAD = b'{"type":"agent-name"'
CHUNK_SIZE = 4 << 20
MAX_WRITES = 3
KEEP_NAMES = 64
SCHEMA_VERSION = 2

LogFn = Callable[..., None]


def default_state_path(env: dict[str, str] | None = None) -> Path:
    """Return the follower memory file under the per-user application support directory."""
    return state_dir(env) / "job-names.json"


def _names_in(data: bytes, session: str) -> list[str]:
    found: list[str] = []
    for line in data.split(b"\n"):
        if not line.startswith(AGENT_NAME_HEAD):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        name = record.get("agentName") if isinstance(record, dict) else None
        if (record.get("type") == "agent-name" and record.get("sessionId") == session
                and isinstance(name, str) and name.strip()):
            found.append(name)
    return found


def _scan_names(path: Path, start: int, size: int, session: str) -> tuple[list[str], int]:
    found: list[str] = []
    offset = pos = start
    carry = b""
    with open(path, "rb") as transcript:
        transcript.seek(start)
        while pos < size:
            buf = transcript.read(min(CHUNK_SIZE, size - pos))
            if not buf:
                break
            pos += len(buf)
            data = carry + buf
            cut = data.rfind(b"\n") + 1
            if cut == 0:
                carry = data
                continue
            chunk, carry = data[:cut], data[cut:]
            offset += cut
            if AGENT_NAME_HEAD in chunk:
                found.extend(_names_in(chunk, session))
    return found, offset


def _catch_up(resolver: TitleResolver, session: str, record: dict[str, Any], *, rebuild: bool) -> None:
    cached = record.get("transcript")
    transcript = Path(cached) if cached and Path(cached).is_file() else None
    if transcript is None:
        found = resolver.find_transcript(session)
        if not found:
            return
        transcript = Path(found)
        record["transcript"] = found
    size = transcript.stat().st_size
    start = record.get("offset")
    if rebuild or start is None or size < start or not record.get("from_zero"):
        start = 0
        record["names"] = []
        record["from_zero"] = True
    if size <= start:
        record["offset"] = start
        return
    found_names, record["offset"] = _scan_names(transcript, start, size, session)
    names = record["names"]
    for name in found_names:
        if name not in names:
            names.append(name)
    del names[:-KEEP_NAMES]


def _rename_job(path: Path, raw: bytes, state: dict[str, Any], name: str) -> bool:
    if json.dumps(state, indent=2, ensure_ascii=False).encode() != raw:
        raise ValueError("state_format_unrecognized")
    text = json.dumps(dict(state, name=name), indent=2, ensure_ascii=False).encode()
    try:
        write_file_locked(path, text, file_mode=path.stat().st_mode & 0o777, expected_digest=sha256_hex(raw))
    except DigestMismatchError:
        return False
    return True


def follow_job_names(
    config_dir: Path, memory: dict[str, Any], *, dry_run: bool = False, log: LogFn | None = None,
) -> dict[str, Any]:
    """Apply one follower round over `config_dir/jobs/*/state.json` and return updated memory."""
    emit: LogFn = log or (lambda **event: None)
    resolver = TitleResolver(config_dir)
    jobs = memory.setdefault("jobs", {})
    rebuild = memory.get("schema_v") != SCHEMA_VERSION
    present: set[str] = set()
    for path in sorted((config_dir / "jobs").glob("*/state.json")):
        job = path.parent.name
        try:
            if path.is_symlink():
                continue
            raw = path.read_bytes()
            state = json.loads(raw)
            session = str(uuid.UUID(str(state.get("sessionId"))))
        except (OSError, ValueError, AttributeError):
            continue
        present.add(job)
        record = jobs.get(job)
        if not record or record.get("session") != session:
            record = jobs[job] = {"session": session}
        try:
            _catch_up(resolver, session, record, rebuild=rebuild)
        except OSError:
            continue
        current, names = state.get("name"), record.get("names") or []
        if state.get("nameSource") != "auto" or not isinstance(current, str) or not current:
            continue
        if not names or names[-1] == current:
            continue
        newest = names[-1]
        tried, count = record.get("tried") or (None, 0)
        count = count if tried == newest else 0
        if count >= MAX_WRITES:
            if count == MAX_WRITES:
                emit(event="gave_up", job=job, name=newest, was=current, writes=count)
                record["tried"] = [newest, count + 1]
            continue
        if dry_run:
            emit(event="would_rename", job=job, name=newest, was=current)
            continue
        try:
            written = _rename_job(path, raw, state, newest)
        except (OSError, ValueError) as exc:
            record["tried"] = [newest, count + 1]
            emit(event="rename_failed", job=job, error=str(exc))
            continue
        if written:
            record["tried"] = [newest, count + 1]
            emit(event="renamed", job=job, name=newest, was=current)
    for job in set(jobs) - present:
        del jobs[job]
    if not dry_run:
        memory["schema_v"] = SCHEMA_VERSION
    return memory


def _load_memory(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def run_job_name_follower(config_dir: Path, state_path: Path, *, dry_run: bool = False) -> int:
    """Run one locked follower round, persisting memory and appending events to job-names.log."""
    log_path = state_path.with_name("job-names.log")

    def log(**event: Any) -> None:
        line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), **event}, ensure_ascii=False)
        if dry_run:
            print(line, flush=True)
            return
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    if dry_run:
        follow_job_names(config_dir, _load_memory(state_path), dry_run=True, log=log)
        return 0
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(state_path.with_name(state_path.name + ".lock")):
        memory = follow_job_names(config_dir, _load_memory(state_path), log=log)
        write_file_locked(state_path, json.dumps(memory, ensure_ascii=False).encode(),
                          file_mode=0o600, already_locked=True)
    return 0
