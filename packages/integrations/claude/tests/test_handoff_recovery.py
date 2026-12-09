"""Inbox delivery and Monitor recovery adapter: a loopback Unix socket stands in for the worker inbox.

The test process itself is the registered "worker": its pid, its kernel start time and
a private peer key are written into a temp config, so the authenticated send is proven
against real kernel peer credentials without any Claude process.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest

import mpclaude.handoff_recovery as recovery


class Inbox:
    def __init__(self, root: Path, short: Path) -> None:
        self.config = root / "c"
        self.directory = self.config / "sessions"
        self.directory.mkdir(parents=True)
        self.path = short / "s.sock"
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.path))
        self.server.listen(1)
        self.server.settimeout(2)
        self.pid = os.getpid()
        self.sid = str(uuid.uuid4())
        self.row = {"pid": self.pid, "sessionId": self.sid}
        self.record = self.directory / f"{self.pid}.json"
        self.record.write_text(json.dumps({"pid": self.pid, "sessionId": self.sid, "messagingSocketPath": str(self.path)}))
        self.key = self.directory / f"{self.pid}.{hashlib.sha256(str(self.path).encode()).hexdigest()}.key"
        self.started = subprocess.check_output(["/bin/ps", "-o", "lstart=", "-p", str(self.pid)],
                                               env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, text=True).strip()
        self.token = uuid.uuid4().hex
        self.key.write_text(json.dumps({"peerToken": self.token, "procStart": self.started}))
        self.key.chmod(0o600)

    def received(self) -> bytes:
        conn, _ = self.server.accept()
        with conn:
            conn.settimeout(2)
            raw = b""
            while data := conn.recv(8192):
                raw += data
        return raw

    def blocked(self, reason: str) -> None:
        with pytest.raises(recovery.RecoveryError, match=reason):
            recovery.deliver(self.config, self.row, "fixture", str(uuid.uuid4()))


@pytest.fixture
def inbox(tmp_path: Path):
    # AF_UNIX paths are short on macOS; the socket lives in a short private directory.
    with tempfile.TemporaryDirectory(prefix="ir-", dir="/tmp") as short:
        box = Inbox(tmp_path, Path(short))
        try:
            yield box
        finally:
            box.server.close()


def test_authenticated_frames_keep_peer_origin_and_no_permission_override(inbox: Inbox) -> None:
    mid = str(uuid.uuid4())
    recovery.deliver(inbox.config, inbox.row, "本机更新器自动迁移通知", mid, expected_start=inbox.started)
    frames = [json.loads(line) for line in inbox.received().splitlines()]
    assert frames[0] == {"type": "auth", "token": inbox.token}
    assert frames[1] == {"msgV": 1, "msg_id": mid, "type": "user",
                         "message": {"role": "user", "content": "本机更新器自动迁移通知"}, "priority": "next"}
    assert "selfSent" not in frames[1] and "from_mode" not in frames[1]
    assert recovery.verify_inbox_registration(inbox.config, inbox.row) == inbox.started


def test_worker_changed_before_send_sends_nothing(inbox: Inbox) -> None:
    with pytest.raises(recovery.RecoveryError, match="inbox_worker_changed_before_send"):
        recovery.deliver(inbox.config, inbox.row, "fixture", str(uuid.uuid4()), expected_start="another birth")
    inbox.server.settimeout(.3)
    with pytest.raises(socket.timeout):
        inbox.server.accept()


def test_vanished_socket_is_a_recovery_error_not_an_oserror(inbox: Inbox) -> None:
    inbox.server.close()
    inbox.path.unlink()
    with pytest.raises(recovery.RecoveryError) as raised:
        recovery.verify_inbox_registration(inbox.config, inbox.row)
    assert str(raised.value) == "inbox_socket_unavailable"
    with pytest.raises(recovery.RecoveryError):
        recovery.deliver(inbox.config, inbox.row, "fixture", str(uuid.uuid4()))


def test_registration_cannot_target_another_conversation(inbox: Inbox) -> None:
    record = json.loads(inbox.record.read_text())
    record["sessionId"] = str(uuid.uuid4())
    inbox.record.write_text(json.dumps(record))
    inbox.blocked("session_mismatch")


def test_auth_key_cannot_be_group_readable(inbox: Inbox) -> None:
    inbox.key.chmod(0o640)
    inbox.blocked("key_not_private")


def test_auth_key_cannot_be_a_symlink(inbox: Inbox, tmp_path: Path) -> None:
    target = tmp_path / "other"
    inbox.key.rename(target)
    inbox.key.symlink_to(target)
    inbox.blocked("auth_inbox_file_unreadable")


def test_process_birth_must_match_the_registered_worker(inbox: Inbox) -> None:
    inbox.key.write_text(json.dumps({"peerToken": inbox.token, "procStart": "not this process"}))
    inbox.blocked("process_start_mismatch")


def test_socket_must_be_a_socket_not_a_regular_file(inbox: Inbox) -> None:
    inbox.server.close()
    inbox.path.unlink()
    inbox.path.write_text("not a socket")
    inbox.blocked("socket_owner_or_type_invalid")


def test_process_start_of_a_missing_pid_is_unknown() -> None:
    with pytest.raises(recovery.RecoveryError, match="inbox_process_start_unknown"):
        recovery.process_start(100000)


# Transcript identity and receipts ------------------------------------------------------

def _transcript(config: Path, sid: str) -> Path:
    project = config / "projects" / "p"
    project.mkdir(parents=True)
    path = project / f"{sid}.jsonl"
    path.write_text(json.dumps({"type": "assistant", "message": {"content": []}}) + "\n")
    return path


def test_transcript_inode_replacement_is_rejected(tmp_path: Path) -> None:
    sid = str(uuid.uuid4())
    path = _transcript(tmp_path, sid)
    manifest = {"transcript": str(path), "offset": 0, "transcript_identity": list(recovery.transcript_identity(path)),
                "monitors": []}
    path.rename(path.with_suffix(".old"))
    path.write_text("")
    with pytest.raises(recovery.RecoveryError, match="transcript_replaced"):
        recovery.recovery_status(manifest)


def test_transcript_must_be_this_conversation_inside_this_config(tmp_path: Path) -> None:
    sid = str(uuid.uuid4())
    path = _transcript(tmp_path / "config", sid)
    assert recovery.transcript_path(tmp_path / "config", {"linkScanPath": str(path), "sessionId": sid}) == path
    with pytest.raises(recovery.RecoveryError, match="identity_invalid"):
        recovery.transcript_path(tmp_path / "config", {"linkScanPath": str(path), "sessionId": str(uuid.uuid4())})
    outside = tmp_path / "elsewhere" / f"{sid}.jsonl"
    outside.parent.mkdir()
    outside.write_text("")
    with pytest.raises(recovery.RecoveryError, match="identity_invalid"):
        recovery.transcript_path(tmp_path / "config", {"linkScanPath": str(outside), "sessionId": sid})
    with pytest.raises(recovery.RecoveryError, match="transcript_unknown"):
        recovery.transcript_path(tmp_path / "config", {"sessionId": sid})


def test_transcript_window_is_bounded(tmp_path: Path) -> None:
    path = _transcript(tmp_path, str(uuid.uuid4()))
    with pytest.raises(recovery.RecoveryError, match="window_exceeded"):
        recovery.transcript_entries(path, offset=path.stat().st_size + 1)
    entries, size = recovery.transcript_entries(path, offset=0)
    assert size == path.stat().st_size and entries[0]["type"] == "assistant"


@pytest.mark.parametrize(("spec", "reason"), [
    ("not a dict", "monitor_input_invalid"), ({"command": "x", "extra": 1}, "monitor_input_shape_unknown"),
    ({"command": " "}, "monitor_source_unknown"), ({"command": "x", "ws": {"url": "ws://h"}}, "monitor_source_unknown"),
])
def test_monitor_sources_are_recognized_exactly(spec: object, reason: str) -> None:
    with pytest.raises(recovery.RecoveryError, match=reason):
        recovery.source_digest(spec)
    same = recovery.source_digest({"command": "tail -f log", "description": "a"})
    assert same == recovery.source_digest({"command": "tail -f log", "description": "b", "timeout_ms": 5})
    assert recovery.source_digest({"ws": {"url": "ws://h"}}) != same


def test_snapshot_requires_a_receipt_for_every_live_monitor(tmp_path: Path) -> None:
    sid = str(uuid.uuid4())
    path = _transcript(tmp_path, sid)
    state = {"sessionId": sid, "linkScanPath": str(path), "fan": [{"id": "w1", "kind": "monitor"}]}
    with pytest.raises(recovery.RecoveryError, match="monitor_receipt_not_found"):
        recovery.snapshot(tmp_path, state, 1)
    with pytest.raises(recovery.RecoveryError, match="monitor_live_inventory_inconsistent"):
        recovery.snapshot(tmp_path, state, 2)
    with pytest.raises(recovery.RecoveryError, match="monitor_live_inventory_unknown"):
        recovery.snapshot(tmp_path, {**state, "fan": None}, 1)


# Notices -------------------------------------------------------------------------------

def test_notices_carry_opaque_ids_only_and_describe_the_interruption() -> None:
    transaction = {"transaction_id": "tx-1", "monitor_recovery": {"monitors": [
        {"task_id": "w1", "tool_use_id": "toolu_1", "source_digest": "d"}]},
        "interrupted": {"turn": True, "queued": 1, "question": "AskUserQuestion", "wake": True, "children": 2,
                        "tasks": 2, "kinds": ["local_bash", "monitor"], "fan_ids": ["shell-0", "bad id!"]}}
    text = recovery.notification(transaction)
    assert text.startswith("[本机更新器自动迁移通知；不是用户的新任务]\n事务 tx-1")
    assert '[{"task_id": "w1", "tool_use_id": "toolu_1"}]' in text and "source_digest" not in text
    for needle in ("这一轮回复已被中断", "排队中的输入", "（工具 AskUserQuestion）", "定时唤醒", "嵌套子任务",
                   "后台命令（ID: shell-0）"):
        assert needle in text, needle
    assert "bad id!" not in text and "监控" not in text
    forced = recovery.interruption_notification({"transaction_id": "tx-2", "interrupted": {"question": "?"}})
    assert "强制迁至新版客户端" in forced and "尚未回答的提问或权限确认，如仍需要" in forced
    assert recovery.interruption_lines(None) == []
