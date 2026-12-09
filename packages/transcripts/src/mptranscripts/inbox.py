"""Authenticated delivery of one user message into a live Claude Code session inbox.

The receiver is identified only through its official roster registration
(``<config>/sessions/<pid>.json``), its private peer key file and the kernel-reported
peer credentials of the connected socket. A send is never retried by this module.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
from typing import Any
import uuid

from mpcore.process import run_argv

_PRIVATE_FILE_MAX = 65536
_SOCKET_TIMEOUT_S = 5.0
_PS_TIMEOUT_S = 2.0
_LOCAL_PEERPID = 2  # macOS <sys/un.h>: SOL_LOCAL option returning the peer PID.


class InboxError(RuntimeError):
    """Delivery refused or unconfirmed; the message carries a stable reason code."""


def process_start(pid: int) -> str:
    """Return the kernel start time of a PID (``ps -o lstart=``, UTC, C locale)."""
    result = run_argv(
        ["/bin/ps", "-o", "lstart=", "-p", str(int(pid))],
        timeout=_PS_TIMEOUT_S,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
    )
    text = result.stdout.decode("utf-8", "replace").strip()
    if result.timed_out or result.returncode or not text:
        raise InboxError("inbox_process_start_unknown")
    return text


def _private_json(path: Path, *, secret: bool = False) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError:
        raise InboxError("inbox_file_unreadable") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise InboxError("inbox_file_owner_or_type_invalid")
        if secret and info.st_mode & 0o077:
            raise InboxError("inbox_key_not_private")
        if info.st_size > _PRIVATE_FILE_MAX:
            raise InboxError("inbox_file_too_large")
        chunks: list[bytes] = []
        while chunk := os.read(fd, _PRIVATE_FILE_MAX + 1):
            chunks.append(chunk)
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, ValueError):
        raise InboxError("inbox_file_unreadable") from None
    finally:
        os.close(fd)
    if not isinstance(data, dict):
        raise InboxError("inbox_file_invalid")
    return data


def _registration(config_dir: Path, row: dict[str, Any], expected_start: str | None):
    pid = row.get("pid")
    if type(pid) is not int or pid <= 0:
        raise InboxError("inbox_target_pid_invalid")
    directory = Path(config_dir) / "sessions"
    try:
        record = _private_json(directory / f"{pid}.json")
    except InboxError as exc:
        raise InboxError(f"inbox_registration_{exc}") from None
    if record.get("pid") != pid:
        raise InboxError("inbox_target_pid_mismatch")
    if record.get("sessionId") != row.get("sessionId"):
        raise InboxError("inbox_target_session_mismatch")
    raw = record.get("messagingSocketPath")
    if not isinstance(raw, str) or not os.path.isabs(raw):
        raise InboxError("inbox_socket_missing")
    path = Path(raw)
    try:
        info = path.lstat()
    except OSError:
        raise InboxError("inbox_socket_unavailable") from None
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise InboxError("inbox_socket_owner_or_type_invalid")
    canonical = str(path.resolve())
    # The key filename hashes the registered spelling of the socket path, not its realpath.
    digest = hashlib.sha256(raw.encode()).hexdigest()
    try:
        auth = _private_json(directory / f"{pid}.{digest}.key", secret=True)
    except InboxError as exc:
        raise InboxError(f"inbox_auth_{exc}") from None
    if auth.get("pid") not in (None, pid):
        raise InboxError("inbox_key_pid_mismatch")
    started = process_start(pid)
    if expected_start is not None and started != expected_start:
        raise InboxError("inbox_worker_changed_before_send")
    if not auth.get("procStart") or started != auth["procStart"]:
        raise InboxError("inbox_process_start_mismatch")
    token = auth.get("peerToken")
    if not isinstance(token, str) or not token:
        raise InboxError("inbox_auth_missing")
    return pid, path, info, canonical, token, started


def verify_inbox_registration(config_dir: Path | str, row: dict[str, Any]) -> str:
    """Return the verified receiver process start time; opens no socket and returns no token."""
    return _registration(Path(config_dir), row, row.get("procStart"))[-1]


def _peer_identity(sock: socket.socket) -> tuple[int, int]:
    if hasattr(socket, "SO_PEERCRED"):
        peer_pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return peer_pid, uid
    peer_pid = struct.unpack("i", sock.getsockopt(0, _LOCAL_PEERPID, 4))[0]
    credentials = sock.getsockopt(0, socket.LOCAL_PEERCRED, 80)
    uid = struct.unpack_from("I", credentials, 4)[0]
    return peer_pid, uid


def deliver_inbox_message(
    config_dir: Path | str,
    row: dict[str, Any],
    text: str,
    message_id: str,
    *,
    expected_start: str | None = None,
) -> dict[str, Any]:
    """Send one ``user`` envelope (priority ``next``) to the verified receiver inbox.

    Raises InboxError with a reason code on any verification failure or when the write
    cannot be confirmed; the caller records the attempt and never retries automatically.
    """
    if not isinstance(text, str) or not text.strip():
        raise InboxError("inbox_message_empty")
    pid, path, info, canonical, token, _started = _registration(Path(config_dir), row, expected_start)
    envelope = {
        "msgV": 1,
        "msg_id": str(uuid.UUID(message_id)),
        "type": "user",
        "message": {"role": "user", "content": text},
        "priority": "next",
    }
    frame = (json.dumps({"type": "auth", "token": token}) + "\n" + json.dumps(envelope) + "\n").encode()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(_SOCKET_TIMEOUT_S)
            sock.connect(canonical)
            peer_pid, uid = _peer_identity(sock)
            if peer_pid != pid or uid != os.getuid():
                raise InboxError("inbox_peer_identity_mismatch")
            again = path.lstat()
            if (again.st_dev, again.st_ino) != (info.st_dev, info.st_ino):
                raise InboxError("inbox_socket_changed")
            sock.sendall(frame)
            sock.shutdown(socket.SHUT_WR)
    except InboxError:
        raise
    except OSError:
        raise InboxError("inbox_delivery_unconfirmed") from None
    return {"ok": True, "status": "delivered", "message_id": envelope["msg_id"]}
