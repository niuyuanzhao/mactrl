"""State model of the Claude session supervisor: reason codes, private state files, handoff gates.

The supervisor never kills a pane, edits Claude's job state, replays a prompt or stops
the shared daemon. The official CLI's JSON supplies identity; a read-only projection
of the otherwise unexposed ``jobs/<id>/state.json`` supplies the task inventory, and is
trusted only for a writer version whose inventory shape an isolated probe attested.
Every unknown state defers.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from mpcore.fs import write_file_locked
from mptranscripts.tail import scan_tail_jsonl

from . import handoff_recovery as recovery

INVENTORY_FIELDS = {"tasks": "int", "queued": "int", "kinds": "list"}
ATTESTED_DIR = "inventory-attested"
# Only the running parent session's background shell is proven to survive a handoff.
SAFE_KINDS = frozenset({"local_bash"})
TERMINAL = frozenset({"done", "stopped", "failed"})
# Deferrals a session clears by itself by going idle: a rollout waits on them until
# its deadline without counting an attempt, then hands them off by official respawn.
WAITS = frozenset({"foreground_turn_or_prompt_active", "queued_input_pending",
                   "foreground_activity_not_explained_by_inventory",
                   "task_inventory_inconsistent", "session_changed_before_handoff",
                   "awaiting_user_answer"})
FORCEABLE = WAITS | frozenset({"nontransferable_or_unverified_tasks",
                               "scheduled_wakeup_not_verified",
                               "nested_work_not_verified",
                               "monitor_live_inventory_inconsistent",
                               "monitor_receipt_not_found",
                               "task_inventory_missing", "task_inventory_invalid",
                               "task_inventory_shape_unknown"})
# A respawn ran but did not land where it should: retried a bounded number of times.
RETRIES = frozenset({"worker_came_back_on_old_binary"})
RETRYABLE = WAITS | RETRIES
# The drainer stops trying a session after these: a respawn with an unknown outcome is
# never repeated (do-not-replay), and a disabled handoff is the person's decision.
DRAIN_FINAL = frozenset({"handoff_unverified_do_not_replay", "handoff_changed_session_identity",
                         "official_handoff_disabled"})
QUEUE_SETTLE_S = 15
TRANSCRIPT_TAIL_BYTES = 262144
UNKNOWN = "?"
_STATE_MAX_BYTES = 8 * 1024 * 1024
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_JOB_ID_RE = re.compile(r"[0-9a-f]{8}")
_TOOL_NAME_RE = re.compile(r"[\w.:-]{1,80}")


class SessionError(RuntimeError):
    """A refused or unverified supervisor step; ``detail`` relays the official CLI's own words."""

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason)
        self.detail = detail


def version_tuple(value: Any) -> tuple[int, int, int]:
    """``(major, minor, patch)`` of an exact ``X.Y.Z`` version; anything else is refused."""
    match = _VERSION_RE.fullmatch(str(value))
    if not match:
        raise SessionError("version_unrecognized")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def at_least(version: Any, floor: Any) -> bool:
    """``version >= floor``; an unparseable version is never treated as new enough."""
    try:
        return version_tuple(version) >= version_tuple(floor)
    except SessionError:
        return False


def session_id(value: Any) -> str:
    """Canonical UUID text of a conversation id."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise SessionError("session_id_invalid") from None


def job_id(value: Any) -> str:
    """An official eight-hex background job id."""
    if not isinstance(value, str) or not _JOB_ID_RE.fullmatch(value):
        raise SessionError("background_id_invalid")
    return value


@contextmanager
def bounded_flock(path: Path, wait: float, *, clock: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> Iterator[bool]:
    """Hold an exclusive flock on a private lock file; yield False when ``wait`` runs out first.

    ``mpcore.fs.file_lock`` blocks without a bound; controllers must give up instead.
    """
    # Closing the descriptor releases the lock.
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+b") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise SessionError("lock_path_invalid")
        os.fchmod(handle.fileno(), 0o600)
        deadline = clock() + wait
        while not _try_exclusive(handle.fileno()):
            if clock() >= deadline:
                yield False
                return
            sleep(.1)
        yield True


def _try_exclusive(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def pid_alive(pid: Any) -> bool:
    """Whether a process with this pid exists (signal 0)."""
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def emit(event: str, **fields: Any) -> None:
    """Print one JSON event line on stdout."""
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def private_write(path: Path, data: Mapping[str, Any]) -> None:
    """Write a JSON object 0600 inside a 0700 directory through the locked atomic writer."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    write_file_locked(path, json.dumps(data, sort_keys=True).encode(), file_mode=0o600)


def read_object(path: Path) -> dict[str, Any] | None:
    """A JSON object from a regular file, None when absent; symlinks and junk are refused."""
    if path.is_symlink():
        raise SessionError("state_symlink_refused")
    try:
        if path.stat().st_size > _STATE_MAX_BYTES:
            raise SessionError("state_too_large")
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        raise SessionError("state_unreadable") from None
    if not isinstance(value, dict):
        raise SessionError("state_invalid")
    return value


def attested_versions(base: Path) -> frozenset[tuple[int, int, int]]:
    """Writer versions whose inventory shape the probe observed; the filename must agree."""
    versions = set()
    for path in sorted(Path(base, ATTESTED_DIR).glob("*.json")):
        record = read_object(path)
        if not record or record.get("version") != path.stem or record.get("inventory_fields") != INVENTORY_FIELDS:
            continue
        try:
            versions.add(version_tuple(record["version"]))
        except SessionError:
            continue
    return frozenset(versions)


def write_attestation(base: Path, version: str, schema: Mapping[str, str], fields: Mapping[str, str]) -> Path:
    """Record an attested inventory writer; called only after a handoff preserved a live shell."""
    if dict(fields) != INVENTORY_FIELDS:
        raise SessionError("inventory_shape_changed")
    version_tuple(version)
    directory = Path(base, ATTESTED_DIR)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (version + ".json")
    private_write(path, {"version": version, "inventory_fields": dict(fields),
                         "state_schema": dict(schema), "attested_at": time.time()})
    return path


def finished(row: Mapping[str, Any]) -> bool:
    """A background row that owns no process.

    A row with a worker pid is live whatever its state (a resumed session can report
    ``state=done`` with a live worker); one without is finished only when its state is
    terminal (blocked or working rows without a pid are idle records).
    """
    pid = row.get("pid")
    if type(pid) is int and pid > 0:
        return False
    return row.get("state") in TERMINAL


def live_work(row: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a session is doing right now, judged by the live public status, not the job file.

    ``status=busy`` covers a turn and background work; the job file goes stale once a
    worker is idle, so it only explains a busy session and supplies scheduled wakeups.
    None means nothing is live.
    """
    detail = state.get("inFlight") if isinstance(state.get("inFlight"), dict) else {}
    wake = bool(state.get("selfWake") or detail.get("wake"))
    busy = row.get("status") == "busy"
    if not busy and not wake:
        return None
    tasks = detail.get("tasks") if busy and type(detail.get("tasks")) is int else 0
    return {"turn": busy and (state.get("tempo") == "active" or not tasks), "tasks": tasks,
            "kinds": (detail.get("kinds") or []) if tasks else [], "wake": wake}


def settled(state: Mapping[str, Any]) -> bool:
    """The worker last wrote its state long enough ago that a queued input would have run."""
    try:
        written = datetime.fromisoformat(str(state.get("updatedAt"))).timestamp()
    except ValueError:
        return False
    return time.time() - written > QUEUE_SETTLE_S


def _content(entry: Mapping[str, Any]) -> tuple[dict[str, Any], Any]:
    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    return message, message.get("content")


def pending_question(state: Mapping[str, Any]) -> str | None:
    """The tool a ``tempo=blocked`` session holds open for the person, None, or ``UNKNOWN``.

    Only an assistant ``tool_use`` without a later ``tool_result`` (a permission prompt,
    a question, a plan approval) is something a respawn would close under the person.
    A finished turn, an API-error stub, task notifications or meta rows, an answered
    tool call and a person's later input all mean nothing is open. An unreadable tail,
    or one without an assistant row inside a longer file, is ``UNKNOWN``.
    """
    path = state.get("linkScanPath")
    sid = state.get("sessionId")
    if not (isinstance(path, str) and isinstance(sid, str) and sid and os.path.basename(path) == sid + ".jsonl"):
        return UNKNOWN
    scan = None
    for _ in range(2):
        # A transcript appended while it is read is read again once.
        try:
            scan = scan_tail_jsonl(path, max_bytes=TRANSCRIPT_TAIL_BYTES, max_records=TRANSCRIPT_TAIL_BYTES)
            break
        except (OSError, ValueError):
            continue
    if scan is None:
        return UNKNOWN
    answered: set[Any] = set()
    for entry in reversed(scan.records):
        kind = entry.get("type")
        message, content = _content(entry)
        if kind == "user":
            if isinstance(content, list):
                results = [b.get("tool_use_id") for b in content
                           if isinstance(b, dict) and b.get("type") == "tool_result"]
                answered.update(results)
                if results:
                    continue
            origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
            if entry.get("isMeta") or origin.get("kind") == "task-notification":
                continue
            return None
        if kind != "assistant":
            continue
        if entry.get("isApiErrorMessage") or message.get("model") == "<synthetic>":
            continue
        if not isinstance(content, list):
            return None
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") not in answered:
                name = block.get("name")
                return name if isinstance(name, str) and _TOOL_NAME_RE.fullmatch(name) else UNKNOWN
        return None
    return UNKNOWN if scan.truncated else None


def inventory(state: Mapping[str, Any] | None, row: Mapping[str, Any], writer_version: Any,
              known: frozenset[tuple[int, int, int]], *,
              recover_monitors: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    """Project a transferable task inventory or return the reason it is not transferable.

    Never retains intent, provider environment, permission or prompt fields.
    """
    if not state or state.get("sessionId") != row.get("sessionId"):
        return None, "job_state_identity_unknown"
    try:
        if version_tuple(writer_version) not in known:
            return None, "task_inventory_version_unattested"
    except SessionError:
        return None, "task_inventory_version_unattested"
    detail = state.get("inFlight")
    if detail is None:
        # Missing is not zero once a turn has run; the measured exception is a session
        # that never ran a turn: tempo=blocked, no inventory, fan or children.
        if (state.get("tempo") == "blocked" and state.get("fan") is None and not state.get("children")
                and not state.get("selfWake") and row.get("status") == "idle"):
            return {"tasks": 0, "queued": 0, "kinds": [], "updatedAt": state.get("updatedAt"),
                    "writer_version": writer_version, "never_prompted": True}, None
        return None, "task_inventory_missing"
    if not isinstance(detail, dict):
        return None, "task_inventory_invalid"
    if any(type(detail.get(k)) is not int or detail[k] < 0 for k in ("tasks", "queued")):
        return None, "task_inventory_invalid"
    kinds = detail.get("kinds")
    if not isinstance(kinds, list) or any(not isinstance(k, str) for k in kinds):
        return None, "task_inventory_invalid"
    # The rest of the declared inFlight schema: wake (a scheduled wakeup) and
    # drainableMonitors (monitors counted in tasks). Any other key is unaccounted work.
    if set(detail) - INVENTORY_FIELDS.keys() - {"drainableMonitors", "wake"}:
        return None, "task_inventory_shape_unknown"
    monitors = detail.get("drainableMonitors", 0)
    if type(monitors) is not int or monitors < 0:
        return None, "task_inventory_invalid"
    # A queued input only exists while a turn runs; idle + queued is a stale count, and
    # on a shell-busy session the count is live only until the worker settles.
    if detail["queued"] and (state.get("tempo") == "active"
                             or (row.get("status") == "busy" and not settled(state))):
        return None, "queued_input_pending"
    if state.get("tempo") == "blocked" and pending_question(state) is not None:
        return None, "awaiting_user_answer"
    if state.get("tempo") not in ("idle", "blocked") or row.get("status") not in ("idle", "busy"):
        return None, "foreground_turn_or_prompt_active"
    # Public busy includes background work; an idle turn with a shell-only inventory
    # can be busy, a real foreground turn has tempo=active and is rejected above.
    if row.get("status") == "busy" and (detail["tasks"] == 0 or not kinds):
        return None, "foreground_activity_not_explained_by_inventory"
    if state.get("selfWake") or detail.get("wake") is not None or "session_cron" in kinds:
        return None, "scheduled_wakeup_not_verified"
    monitor_kinds = recovery.MONITOR_KINDS if recover_monitors else frozenset()
    if (monitors and not recover_monitors) or set(kinds) - SAFE_KINDS - monitor_kinds:
        return None, "nontransferable_or_unverified_tasks"
    fan = state.get("fan")
    if fan is None and detail["tasks"] == 0:
        fan = []
    if fan is None or not isinstance(fan, list) or any(not isinstance(item, dict) for item in fan):
        return None, "task_inventory_invalid"
    # inFlight says what runs; fan is history as well, so it only has to account for
    # the live shells and live monitors.
    live_monitors = [item for item in fan if item.get("kind") in monitor_kinds
                     and item.get("doneAt") is None] if set(kinds) & monitor_kinds else []
    monitor_count = len(live_monitors)
    if monitor_count > detail["tasks"] or monitors not in (0, monitor_count):
        return None, "task_inventory_inconsistent"
    if set(kinds) & monitor_kinds and (not monitor_count or
                                       ("local_bash" not in kinds and monitor_count != detail["tasks"])):
        return None, "monitor_live_inventory_inconsistent"
    if sum(1 for item in fan if item.get("kind") == "shell") < detail["tasks"] - monitor_count:
        return None, "task_inventory_inconsistent"
    if state.get("children"):
        return None, "nested_work_not_verified"
    return {"tasks": detail["tasks"], "queued": 0, "kinds": sorted(set(kinds)),
            "updatedAt": state.get("updatedAt"), "writer_version": writer_version,
            **({"recover_monitors": monitor_count} if monitor_count else {})}, None
