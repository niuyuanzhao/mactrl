"""Narrow adapter for work an official respawn cannot carry: observe receipts, send one notice.

A live Monitor's process does not survive a respawn onto a new binary. Before the
respawn the adapter records, from the session's own transcript, which Monitor tool
call started each live watch (``snapshot``); afterwards it sends one labeled inbox
notice and recognizes a rebuilt watch only by a new receipt that descends from that
exact notice and has the same source (``recovery_status``). It never executes saved
tool inputs, edits official state, or repeats an uncertain send. The inbox transport
is the canonical authenticated delivery of :mod:`mptranscripts.inbox`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mpcore.scoped_fs import open_scoped_regular
from mptranscripts import inbox

from .session_supervisor_strings import SUPERVISOR_TEXT as T, TASK_WORDS

MONITOR_KINDS = frozenset({"monitor", "monitor_ws"})
MAX_TAIL = 4 * 1024 * 1024
_MONITOR_STARTED_RE = re.compile(r"^Monitor started \(task ([A-Za-z0-9_-]+),")
_TASK_ID_RE = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")
_FAN_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


class RecoveryError(RuntimeError):
    """Recovery refused or unconfirmed; the message is a stable reason code."""


def process_start(pid: int) -> str:
    """Kernel start time of a worker, the identity a later send must still match."""
    try:
        return inbox.process_start(pid)
    except inbox.InboxError as exc:
        raise RecoveryError(str(exc)) from None


def verify_inbox_registration(config: Path | str, row: Mapping[str, Any]) -> str:
    """Verify a worker's official inbox registration without connecting; return its start time."""
    try:
        return inbox.verify_inbox_registration(config, dict(row))
    except inbox.InboxError as exc:
        raise RecoveryError(str(exc)) from None


def deliver(config: Path | str, row: Mapping[str, Any], text: str, message_id: str, *,
            expected_start: str | None = None) -> None:
    """Send one authenticated ``user`` envelope to the worker's inbox; never retried here.

    The caller durably records the send before calling and must not repeat an
    uncertain result.
    """
    try:
        inbox.deliver_inbox_message(config, dict(row), text, message_id, expected_start=expected_start)
    except inbox.InboxError as exc:
        raise RecoveryError(str(exc)) from None


def transcript_path(config: Path | str, state: Mapping[str, Any]) -> Path:
    """Accept only the official transcript of this exact conversation inside this config."""
    raw, sid = state.get("linkScanPath"), state.get("sessionId")
    if not isinstance(raw, str) or not isinstance(sid, str):
        raise RecoveryError("monitor_transcript_unknown")
    path = Path(raw)
    parent = (Path(config) / "projects").resolve()
    if path.name != sid + ".jsonl" or path.is_symlink() or parent not in path.resolve().parents:
        raise RecoveryError("monitor_transcript_identity_invalid")
    return path


def transcript_identity(path: Path) -> tuple[int, int]:
    """(device, inode) of a regular transcript owned by this user."""
    try:
        info = path.lstat()
    except OSError:
        raise RecoveryError("monitor_transcript_unreadable") from None
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise RecoveryError("monitor_transcript_identity_invalid")
    return info.st_dev, info.st_ino


def transcript_entries(path: Path, offset: int | None = None,
                       identity: tuple[int, int] | list[int] | None = None) -> tuple[list[dict[str, Any]], int]:
    """Assistant and user rows from ``offset`` (or the last 4 MiB) to the end, and the size read.

    Request-blob copies are not receipts and are dropped. A replaced transcript inode
    or a window beyond 4 MiB is refused.
    """
    if identity is not None and transcript_identity(path) != tuple(identity):
        raise RecoveryError("monitor_transcript_replaced")
    try:
        fd = open_scoped_regular(path)
    except (OSError, ValueError):
        raise RecoveryError("monitor_transcript_unreadable") from None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            raise RecoveryError("monitor_transcript_identity_invalid")
        if identity is not None and (info.st_dev, info.st_ino) != tuple(identity):
            raise RecoveryError("monitor_transcript_replaced")
        size = info.st_size
        start = max(0, size - MAX_TAIL) if offset is None else offset
        if start > size or size - start > MAX_TAIL:
            raise RecoveryError("monitor_transcript_window_exceeded")
        raw = os.pread(fd, MAX_TAIL + 1, start)
    except OSError:
        raise RecoveryError("monitor_transcript_unreadable") from None
    finally:
        os.close(fd)
    # A tail that begins inside a line fails JSON parsing and is dropped; caller
    # offsets are captured at an actual end of file before the respawn.
    entries = []
    for line in raw.split(b"\n"):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("type") in ("assistant", "user"):
            entries.append(value)
    return entries, size


def source_digest(spec: Any) -> str:
    """Digest of the watched source of a Monitor call (its command or WebSocket target)."""
    if not isinstance(spec, dict):
        raise RecoveryError("monitor_input_invalid")
    if set(spec) - {"command", "ws", "description", "timeout_ms"}:
        raise RecoveryError("monitor_input_shape_unknown")
    command, ws = spec.get("command"), spec.get("ws")
    if isinstance(command, str) and command.strip() and ws is None:
        source: dict[str, Any] = {"command": command}
    elif command is None and isinstance(ws, dict) and isinstance(ws.get("url"), str):
        source = {"ws": ws}
    else:
        raise RecoveryError("monitor_source_unknown")
    return hashlib.sha256(json.dumps(source, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def receipts(entries: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """``{task id: receipt}`` for each Monitor call whose successful result names its task."""
    calls: dict[Any, Any] = {}
    results: dict[Any, str] = {}
    for entry in entries:
        content = (entry.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if (entry["type"] == "assistant" and block.get("type") == "tool_use"
                    and str(block.get("name", "")).split(".")[-1] == "Monitor"):
                calls[block.get("id")] = block.get("input")
            elif entry["type"] == "user" and block.get("type") == "tool_result" and not block.get("is_error"):
                text = block.get("content")
                if isinstance(text, str) and (match := _MONITOR_STARTED_RE.match(text)):
                    results[block.get("tool_use_id")] = match[1]
    found = {}
    for call, task in results.items():
        if call in calls:
            found[task] = {"task_id": task, "tool_use_id": call, "source_digest": source_digest(calls[call])}
    return found


def snapshot(config: Path | str, state: Mapping[str, Any], expected_count: int) -> dict[str, Any]:
    """Manifest of the live Monitors before a respawn: transcript identity, end offset, receipts."""
    fan = state.get("fan")
    if not isinstance(fan, list):
        raise RecoveryError("monitor_live_inventory_unknown")
    live = [item for item in fan if isinstance(item, dict) and item.get("kind") in MONITOR_KINDS
            and item.get("doneAt") is None]
    if not live or len(live) != expected_count or len({item.get("id") for item in live}) != len(live):
        raise RecoveryError("monitor_live_inventory_inconsistent")
    path = transcript_path(config, state)
    identity = transcript_identity(path)
    entries, offset = transcript_entries(path)
    found = receipts(entries)
    if any(item.get("id") not in found for item in live):
        raise RecoveryError("monitor_receipt_not_found")
    return {"transcript": str(path), "offset": offset, "transcript_identity": list(identity),
            "monitors": [found[item["id"]] for item in live]}


def notification_turn(entries: list[dict[str, Any]], message_id: str | None) -> tuple[list[dict[str, Any]], bool]:
    """Rows descending from the exact inbox notice ``message_id``, and whether the notice exists.

    The official transcript records the inbox ``msg_id`` on the notice, ``parentUuid``
    links on assistant and tool-result rows and ``promptId`` on results; the same
    command run from another prompt is not a recovery receipt.
    """
    notice = next((entry for entry in entries if entry.get("type") == "user"
                   and isinstance(entry.get("origin"), dict)
                   and entry["origin"].get("kind") == "peer"
                   and entry["origin"].get("msg_id") == message_id), None)
    if not notice or not notice.get("uuid") or not notice.get("promptId"):
        return [], False
    selected = {notice["uuid"]}
    turn = []
    for entry in entries:
        if entry.get("parentUuid") not in selected or not entry.get("uuid"):
            continue
        if entry["type"] == "user":
            blocks = (entry.get("message") or {}).get("content")
            if (entry.get("promptId") != notice["promptId"] or not isinstance(blocks, list)
                    or not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks)):
                continue
        selected.add(entry["uuid"])
        turn.append(entry)
    return turn, True


def recovery_status(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Whether every old watch has exactly one new same-source receipt from the notice's turn."""
    try:
        identity = tuple(manifest["transcript_identity"])
        if len(identity) != 2 or any(type(v) is not int for v in identity):
            raise ValueError
        offset = manifest["offset"]
        if type(offset) is not int or offset < 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise RecoveryError("monitor_transcript_identity_unknown") from None
    entries, _ = transcript_entries(Path(manifest["transcript"]), offset, identity)
    scoped, causal = notification_turn(entries, manifest.get("message_id"))
    # No notice yet means no recovery receipt, not a transport failure.
    new = receipts(scoped) if causal else {}
    old_ids = {item["task_id"] for item in manifest["monitors"]}
    available = [item for task, item in new.items() if task not in old_ids]
    matched = []
    for old in manifest["monitors"]:
        candidates = [item for item in available if item["source_digest"] == old["source_digest"]]
        # One source can carry several watches; ambiguity is never matched automatically.
        if len(candidates) != 1:
            continue
        candidate = candidates[0]
        matched.append({"old_task_id": old["task_id"], "new_task_id": candidate["task_id"]})
        available.remove(candidate)
    event_ids = set()
    # Events are later system turns; the exact rebuilt task IDs bind them to the receipt.
    for entry in entries:
        origin = entry.get("origin")
        if entry.get("type") != "user" or not isinstance(origin, dict) or origin.get("kind") != "task-notification":
            continue
        content = (entry.get("message") or {}).get("content")
        if not isinstance(content, str) or "<event>" not in content:
            continue
        if task := _TASK_ID_RE.search(content):
            event_ids.add(task[1])
    return {"confirmed": len(matched) == len(manifest["monitors"]), "rebuilt": matched,
            "events_confirmed": bool(matched) and all(item["new_task_id"] in event_ids for item in matched)}


def interruption_lines(interrupted: Any) -> list[str]:
    """Notice lines describing what a forced respawn interrupted; opaque IDs only."""
    if not isinstance(interrupted, dict):
        return []
    lines = []
    if interrupted.get("turn"):
        lines.append(T["notice.turn"])
    if interrupted.get("queued"):
        lines.append(T["notice.queued"])
    question = interrupted.get("question")
    if question:
        tool = T["notice.question_tool"].format(name=question) if question != "?" else ""
        lines.append(T["notice.question"].format(tool=tool))
    if interrupted.get("wake"):
        lines.append(T["notice.wake"])
    if interrupted.get("children"):
        lines.append(T["notice.children"])
    tasks = interrupted.get("tasks") or 0
    kinds = [k for k in (interrupted.get("kinds") or []) if k not in MONITOR_KINDS]
    ids = [i for i in (interrupted.get("fan_ids") or []) if isinstance(i, str) and _FAN_ID_RE.fullmatch(i)]
    if tasks or kinds or ids:
        label = T["list.separator"].join(TASK_WORDS.get(k, k) for k in kinds) or T["notice.tasks_default"]
        suffix = T["notice.task_ids"].format(ids=", ".join(ids)) if ids else ""
        lines.append(T["notice.tasks"].format(label=label, ids=suffix))
    return lines


def notification(transaction: Mapping[str, Any]) -> str:
    """The one Monitor recovery notice; data is a list of opaque IDs, never a command."""
    tasks = [{"task_id": item["task_id"], "tool_use_id": item["tool_use_id"]}
             for item in transaction["monitor_recovery"]["monitors"]]
    extra = interruption_lines(transaction.get("interrupted"))
    return (T["notice.label"] + "\n"
            + T["notice.monitor"].format(transaction=transaction["transaction_id"], tasks=json.dumps(tasks)) + "\n"
            + ("\n".join(extra) + "\n" if extra else "")
            + T["notice.monitor_rules"])


def interruption_notification(transaction: Mapping[str, Any]) -> str:
    """The one notice after a forced respawn that interrupted a turn, a question or tasks."""
    lines = interruption_lines(transaction.get("interrupted"))
    return (T["notice.label"] + "\n"
            + T["notice.forced"].format(transaction=transaction["transaction_id"]) + "\n"
            + ("\n".join(lines) + "\n" if lines else "")
            + T["notice.forced_rules"])
