"""One official respawn of a background session, recorded as a write-ahead transaction.

The transaction file ``<root>/<job id>.json`` is written before the respawn and moved
through ``respawning`` → ``worker_verified`` → (``recovering``) → ``completed``. A
respawn whose outcome cannot be verified stays ``respawning`` and is never repeated;
a later call only re-verifies it. Notices to the session are written ``sending``
before the socket write, so a crash can never replay one.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from . import handoff_recovery as recovery
from .session_supervisor_state import (
    FORCEABLE, SessionError, at_least, finished, job_id, pending_question, private_write, read_object,
    session_id, settled,
)

_RESPAWN_TIMEOUT_S = 45
_SEND_CONFIRM_WAIT_S = 20


class HandoffMixin:
    """``bump`` and its verification for :class:`SessionController`."""

    def bump(self, short: str, reanchor_to: int | None = None, *, force: bool = False) -> dict[str, Any]:
        """Official respawn of one background session onto this binary; returns the closed transaction.

        ``reanchor_to``: the anchor PID the new worker must be charged to; the same version
        is then fine, the point is a new process spawned inside the anchored tree.
        ``force``: after a rollout's grace window, move a still-busy session too and tell
        it what was interrupted, so nothing stays behind on an old binary.
        """
        short = job_id(short)
        with self.lock():
            if self.cli.env.get("CLAUDE_DISABLE_ADOPT") or self.cli.env.get("CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF"):
                raise SessionError("official_handoff_disabled")
            settings = read_object(self.config / "settings.json") or {}
            values = settings.get("env") or {}
            if values.get("CLAUDE_DISABLE_ADOPT") or values.get("CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF"):
                raise SessionError("official_handoff_disabled")
            row = self.find(short=short)
            if not row or row.get("kind") != "background" or finished(row):
                raise SessionError("running_background_session_required")
            sid = session_id(row.get("sessionId"))
            transaction = self.root / (short + ".json")
            old = read_object(transaction)
            if old and (old.get("phase") not in ("completed", "came_back_old")
                        or old.get("phase") == "came_back_old" and old.get("monitor_recovery")):
                if old.get("session_id") != sid:
                    raise SessionError("handoff_changed_session_identity")
                return self.verify(old, transaction)
            if type(row.get("pid")) is not int or row["pid"] <= 0:
                raise SessionError("running_worker_pid_unknown")
            executable, running = self.worker(row)
            if executable is None:
                raise SessionError("worker_executable_unknown")
            target = self.cli.version()
            if reanchor_to is not None:
                if self.host.responsible_pid(row["pid"]) == reanchor_to:
                    raise SessionError("worker_already_on_anchor")
            elif running == target:
                raise SessionError("worker_already_on_target_version")
            elif at_least(running, target):
                raise SessionError("worker_newer_than_target")
            info, reason = self.transfer_inventory(row, running)
            forced = False
            if reason:
                if not force or reason not in FORCEABLE:
                    raise SessionError(reason)
                info = self.forced_inventory(row, running, reason)
                forced = True
            if info is None:
                raise SessionError("task_inventory_missing")
            self.daemon_precheck(target)
            if not forced:
                # A second read rejects a known change; it is not an atomic freeze.
                latest = self.find(short=short)
                again, reason = self.transfer_inventory(latest, running) if latest else (None, "session_disappeared")
                if reason or latest is None or latest.get("pid") != row["pid"] or again != info:
                    raise SessionError("session_changed_before_handoff")
            state: dict[str, Any] = {
                "phase": "respawning", "job_id": short, "session_id": sid, "old_pid": row["pid"],
                "old_executable": executable, "old_version": running, "target_version": target,
                "target_binary": self.cli.binary, "task_count": info["tasks"], "requested_at": time.time(),
                "transaction_id": str(uuid.uuid4()),
            }
            if forced:
                state.update(forced=True, interrupted=info["interrupted"],
                             interruption_notice={"phase": "prepared", "message_id": str(uuid.uuid4())})
            if info.get("monitor_recovery"):
                state["monitor_recovery"] = {**info["monitor_recovery"], "phase": "prepared",
                                             "message_id": str(uuid.uuid4())}
            if reanchor_to is not None:
                state["reanchor_to"] = reanchor_to
            private_write(transaction, state)
            # A newer respawn client makes an older daemon exit, starts one from its own
            # binary, which adopts the detached worker. No external kill, no re-execution.
            self.run_supervisor_starting(["respawn", short], timeout=_RESPAWN_TIMEOUT_S)
            return self.verify(state, transaction)

    def forced_inventory(self, row: dict[str, Any], running: Any, reason: str) -> dict[str, Any]:
        """Project what a forced handoff interrupts, without refusing on live work."""
        state = self.job_state(row) or {}
        if state.get("sessionId") != row.get("sessionId"):
            raise SessionError("job_state_identity_unknown")
        detail = state.get("inFlight") if isinstance(state.get("inFlight"), dict) else {}
        tasks = detail.get("tasks") if type(detail.get("tasks")) is int and detail["tasks"] >= 0 else 0
        queued = detail.get("queued") if type(detail.get("queued")) is int and detail["queued"] >= 0 else 0
        kinds = ([k for k in (detail.get("kinds") or []) if isinstance(k, str)]
                 if isinstance(detail.get("kinds"), list) else [])
        fan = state.get("fan") if isinstance(state.get("fan"), list) else []
        live_fan = [f for f in fan if isinstance(f, dict) and f.get("kind") != "todo" and f.get("doneAt") is None]
        fan_ids = [f["id"] for f in live_fan if isinstance(f.get("id"), str)]
        monitors = [f for f in live_fan if f.get("kind") in recovery.MONITOR_KINDS]
        active = state.get("tempo") == "active"
        info: dict[str, Any] = {
            "tasks": tasks, "queued": queued, "kinds": sorted(set(kinds)), "updatedAt": state.get("updatedAt"),
            "writer_version": running,
            "interrupted": {
                "reason": reason, "turn": active or (row.get("status") == "busy" and not tasks),
                "queued": queued if active or not settled(state) else 0,
                "question": pending_question(state) if state.get("tempo") == "blocked" else None,
                "tasks": tasks, "kinds": sorted(set(kinds)), "fan_ids": fan_ids[:16],
                "wake": bool(state.get("selfWake") or detail.get("wake") or "session_cron" in kinds),
                "children": len(state["children"]) if isinstance(state.get("children"), list) else 0,
            },
        }
        if monitors:
            try:
                info["monitor_recovery"] = recovery.snapshot(self.config, state, len(monitors))
            except recovery.RecoveryError:
                # A forced handoff proceeds; the interruption notice still names the monitors.
                info["interrupted"]["monitor_recovery_unavailable"] = True
        return info

    def _confirm_worker(self, state: dict[str, Any], row: dict[str, Any]) -> str:
        """Re-read the roster right before a one-shot send; a pid alone does not bind the session."""
        current = self.find(short=state["job_id"])
        if not current or current.get("sessionId") != state["session_id"] or current.get("pid") != row.get("pid"):
            raise recovery.RecoveryError("inbox_worker_changed_before_send")
        return recovery.process_start(row["pid"])

    def notify_interruption(self, state: dict[str, Any], path: Path, row: dict[str, Any]) -> dict[str, Any]:
        """Send the forced-handoff notice once; an undeliverable notice is recorded, not retried."""
        notice = state.get("interruption_notice")
        if not notice or state.get("monitor_recovery") or notice.get("phase") != "prepared":
            return state
        try:
            expected_start = self._confirm_worker(state, row)
            notice = {**notice, "phase": "sending", "sent_at": time.time()}
            state = {**state, "interruption_notice": notice}
            private_write(path, state)
            recovery.deliver(self.config, row, recovery.interruption_notification(state),
                             notice["message_id"], expected_start=expected_start)
            state = {**state, "interruption_notice": {**notice, "phase": "sent"}}
        except recovery.RecoveryError as exc:
            # The worker already runs the target version; the advisory notice failing
            # must neither fail the version handoff nor replay the send.
            state = {**state, "interruption_notice": {**notice, "phase": "unconfirmed", "error": str(exc)}}
        private_write(path, state)
        return state

    def restore_monitors(self, state: dict[str, Any], path: Path, row: dict[str, Any]) -> dict[str, Any]:
        """Send the one Monitor recovery notice and wait (bounded) for its causal receipts."""
        state = self.notify_interruption(state, path, row)
        manifest = state.get("monitor_recovery")
        if not manifest:
            state = {**state, "phase": "completed"}
            private_write(path, state)
            return state
        observed: dict[str, Any] = {}
        try:
            observed = recovery.recovery_status(manifest)
            if observed["confirmed"]:
                state = {**state, "phase": "completed", "monitor_recovery":
                         {**manifest, "phase": "rebuilt", **observed, "verified_at": time.time()}}
                private_write(path, state)
                return state
            just_sent = manifest["phase"] == "prepared"
            if just_sent:
                expected_start = self._confirm_worker(state, row)
                # Write-ahead: a crash between send and receipt can never replay it.
                manifest = {**manifest, "phase": "sending", "sent_at": time.time()}
                state = {**state, "phase": "recovering", "monitor_recovery": manifest}
                private_write(path, state)
                recovery.deliver(self.config, row, recovery.notification(state), manifest["message_id"],
                                 expected_start=expected_start)
                manifest = {**manifest, "phase": "sent"}
                state = {**state, "monitor_recovery": manifest}
                private_write(path, state)
                # The inbox can enqueue before the worker appends the tool receipt.
                self.sleep(max(self.poll, .2))
            deadline = self.clock() + (min(self.timeout, _SEND_CONFIRM_WAIT_S) if just_sent else 0)
            while self.clock() < deadline:
                observed = recovery.recovery_status(manifest)
                if observed["confirmed"]:
                    state = {**state, "phase": "completed", "monitor_recovery":
                             {**manifest, "phase": "rebuilt", **observed, "verified_at": time.time()}}
                    private_write(path, state)
                    return state
                self.sleep(max(self.poll, .1))
        except recovery.RecoveryError as exc:
            private_write(path, {**state, "phase": "recovery_unconfirmed",
                                 "monitor_recovery": {**manifest, "error": str(exc)}})
            raise SessionError("monitor_recovery_unconfirmed", str(exc)) from None
        private_write(path, {**state, "phase": "recovery_unconfirmed", "monitor_recovery": {**manifest, **observed}})
        raise SessionError("monitor_recovery_unconfirmed")

    def verify(self, state: dict[str, Any], path: Path) -> dict[str, Any]:
        """Wait for the respawned worker and judge it by its live executable, then restore monitors.

        During a respawn the row passes through ``state=stopped, pid=None``; only a settled
        row decides, and an identity mismatch counts only if it is still there at the end.
        """
        deadline = self.clock() + self.timeout
        mismatch = False
        while self.clock() < deadline:
            row = self.find(short=state["job_id"])
            mismatch = bool(row) and row.get("sessionId") != state["session_id"]
            if (row and not mismatch and not finished(row)
                    and type(row.get("pid")) is int and row["pid"] != state["old_pid"]):
                # The process is the fact; the job file's cliVersion is never updated by a respawn.
                executable, running = self.worker(row)
                if (executable is not None and running is not None and running != state["target_version"]
                        and not at_least(running, state["target_version"])):
                    # An old attach client restarted an old daemon and the respawn claimed
                    # its spare: the worker is fine, only on the wrong binary. Retry.
                    private_write(path, {**state, "phase": "came_back_old", "new_pid": row["pid"],
                                         "new_version": running, "checked_at": time.time()})
                    raise SessionError("worker_came_back_on_old_binary")
                if (executable is not None and at_least(running, state["target_version"])
                        and state.get("reanchor_to")
                        and self.host.responsible_pid(row["pid"]) != state["reanchor_to"]):
                    private_write(path, {**state, "phase": "came_back_old", "new_pid": row["pid"],
                                         "checked_at": time.time()})
                    raise SessionError("worker_not_on_anchor")
                if executable is not None and at_least(running, state["target_version"]):
                    daemon = self.cli.daemon()
                    if daemon is not None and not at_least(daemon["version"], state["target_version"]):
                        raise SessionError("supervisor_not_on_target_version")
                    state = {**state, "phase": "worker_verified", "new_pid": row["pid"],
                             "new_executable": executable, "new_version": running,
                             "supervisor_version": daemon["version"] if daemon else None,
                             "verified_at": time.time()}
                    private_write(path, state)
                    return self.restore_monitors(state, path, row)
            self.sleep(self.poll)
        raise SessionError("handoff_changed_session_identity" if mismatch else "handoff_unverified_do_not_replay")
