"""The detached drainer: move sessions left behind onto the installed binary as each goes idle.

Once the gateway's client-version baseline moves, every request of a session still on
an older binary is refused: a busy one ends its turn, one waiting for an answer clears
when the person answers. The drainer catches that moment and never forces a handoff or
replays anything. One drainer runs at a time; it gives way to the next update (the
installed binary path resolves elsewhere) and ends when nothing is left or at its
deadline. Only ``drain --start`` starts it.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from . import handoff_recovery as recovery
from .session_supervisor_claude import ClaudeCLI
from .session_supervisor_host import entry_argv
from .session_supervisor_state import (
    DRAIN_FINAL, RETRIES, SessionError, bounded_flock, emit, finished, pid_alive, private_write, read_object,
    version_tuple,
)

_LOG_ROTATE_BYTES = 1 << 20
_RECOVERY_POLL_S = 2.0
_RECOVERY_GIVE_UP_S = 120
_MAX_ATTEMPTS = 5
_SETTLED = frozenset({"running_background_session_required", "worker_already_on_target_version",
                      "worker_newer_than_target", "worker_already_on_anchor"})
_RECOVERY_UNCONFIRMED = "monitor_recovery_unconfirmed"


class DrainMixin:
    """``drain``, ``drain_pass`` and ``start_drain`` for :class:`SessionController`."""

    def drain(self, until: float, source: str | None = None) -> dict[str, Any]:
        """Keep moving left-behind sessions until none is left or ``until`` seconds pass."""
        with bounded_flock(self.root / "drain.lock", self.drain_lock_wait, clock=self.clock,
                           sleep=self.sleep) as held:
            if not held:
                return {"result": "already_running", "pending": {}, "failed": {}}
            return self._drain(until, source)

    def _drain(self, until: float, source: str | None) -> dict[str, Any]:
        installed: ClaudeCLI = self.cli
        floor = installed.version()          # what the update installed = the gate's baseline
        status = {"pid": os.getpid(), "target_version": floor, "started_at": time.time()}
        pending: dict[str, str] = {}
        failed: dict[str, str] = {}
        attempts: dict[str, int] = {}
        reasons: dict[str, str] = {}
        origin = os.path.realpath(source) if source else None
        end = self.clock() + max(0, until)
        result, seen, next_pass, marked = "deadline", None, 0.0, False
        try:
            while True:
                if origin is not None and os.path.realpath(source or "") != origin:
                    result = "superseded"
                    break
                if not self.config.is_dir():
                    result = "config_gone"
                    break
                signature = sorted((p.parent.name, p.stat().st_mtime_ns)
                                   for p in (self.config / "jobs").glob("*/state.json"))
                if signature != seen or self.clock() >= next_pass:
                    waiting_receipt = _RECOVERY_UNCONFIRMED in pending.values()
                    seen = signature
                    next_pass = self.clock() + (_RECOVERY_POLL_S if waiting_receipt else self.drain_poll)
                    if not marked:
                        marked = self.mark_drain_target(installed)
                        stale = self.await_attach_clients(self.cli.version())
                        if stale:
                            emit("old_attach_clients_remaining", pids=stale, at=time.time(),
                                 effect="handoffs_may_retry; reopen those panes from the menu")
                    else:
                        self.mark_drain_target(installed)
                    pending = self.drain_pass(installed, floor, failed, attempts, reasons)
                    if _RECOVERY_UNCONFIRMED in pending.values():
                        next_pass = min(next_pass, self.clock() + _RECOVERY_POLL_S)
                    private_write(self.root / "drain.json", {**status, "pending": pending, "failed": failed,
                                                             "checked_at": time.time()})
                    if not pending:
                        result = "failed" if failed else "done"
                        break
                if self.clock() >= end:
                    break
                self.sleep(self.drain_tick)
        finally:
            marker = read_object(self.root / "rollout.json") or {}
            if marker.get("pid") == os.getpid():
                (self.root / "rollout.json").unlink(missing_ok=True)
            private_write(self.root / "drain.json", {**status, "result": result, "pending": pending,
                                                     "failed": failed, "finished_at": time.time()})
        return {"result": result, "pending": pending, "failed": failed}

    def mark_drain_target(self, installed: ClaudeCLI) -> bool:
        """Publish the rollout marker while draining so panes swap an older attach client.

        Hands sessions to the running daemon's binary when it is newer (never to an older
        one). A live rollout's own marker is left alone; returns whether this one wrote it.
        """
        self.cli = installed
        newer = self.newer_supervisor_binary(self.cli.daemon())
        if newer is not None:
            self.cli = newer
        path = self.root / "rollout.json"
        current = read_object(path) or {}
        if current.get("pid") not in (None, os.getpid()) and pid_alive(current["pid"]) and self.rollout_target():
            return False
        private_write(path, {"target_version": self.cli.version(), "target_binary": self.cli.binary,
                             "requested_at": time.time(), "pid": os.getpid(), "by": "drain"})
        return True

    def _confirm_late_receipt(self, row: dict[str, Any], short: str, failed: dict[str, str]) -> None:
        transaction = self.recovery_transaction(row)
        if not transaction:
            return
        try:
            observed = recovery.recovery_status(transaction["monitor_recovery"])
        except recovery.RecoveryError:
            return
        if observed["confirmed"]:
            private_write(self.root / (short + ".json"), {
                **transaction, "phase": "completed",
                "monitor_recovery": {**transaction["monitor_recovery"], **observed, "phase": "rebuilt"}})
            del failed[short]

    def drain_pass(self, installed: ClaudeCLI, floor: str, failed: dict[str, str], attempts: dict[str, int],
                   reasons: dict[str, str]) -> dict[str, str]:
        """One look at every live background session: hand off whatever can move now.

        Returns ``{job id: reason}`` of the sessions still left behind; final failures
        accumulate in ``failed`` and are never retried, except that a late Monitor
        receipt closes a ``monitor_recovery_unconfirmed`` failure without a resend.
        """
        tree = self.host.tree_anchor() if self.host.anchor_pids() else None
        pending: dict[str, str] = {}
        for row in self.cli.sessions():
            short = row.get("id")
            if row.get("kind") != "background" or finished(row):
                continue
            if short in failed:
                if failed[short] == _RECOVERY_UNCONFIRMED:
                    self._confirm_late_receipt(row, short, failed)
                continue
            pid = row.get("pid")
            if type(pid) is not int or pid <= 0:
                continue        # no worker: its next one comes from the daemon
            _, running = self.worker(row)
            try:
                behind = running is None or version_tuple(running) < version_tuple(floor)
            except SessionError:
                behind = True
            misplaced = tree is not None and self.host.responsible_pid(pid) != tree
            transaction = self.recovery_transaction(row)
            recovering = transaction is not None and transaction.get("phase") != "completed"
            if not (behind or misplaced or recovering):
                continue
            try:
                result = self.bump(short, reanchor_to=None if behind else tree)
                emit("session_worker_replaced" if behind else "session_worker_reanchored", job_id=short,
                     same_session=True, version=result.get("new_version"), at=time.time())
                continue
            except SessionError as exc:
                reason = str(exc)
            if reason in _SETTLED:
                continue        # it ended, or something else moved it meanwhile
            if reason in RETRIES | {"worker_not_on_anchor", "supervisor_not_on_target_version"}:
                attempts[short] = attempts.get(short, 0) + 1
                if attempts[short] >= _MAX_ATTEMPTS:
                    reason = "gave_up_after_retries:" + reason
            if reason == _RECOVERY_UNCONFIRMED:
                sent_at = (self.recovery_transaction(row) or {}).get("monitor_recovery", {}).get("sent_at", 0)
                if sent_at and time.time() - sent_at > _RECOVERY_GIVE_UP_S:
                    failed[short] = reason
                    emit("session_handoff_failed", job_id=short, reason=reason, at=time.time())
                    continue
            if reason in DRAIN_FINAL or reason.startswith("gave_up_after_retries:"):
                failed[short] = reason
                emit("session_handoff_failed", job_id=short, reason=reason, at=time.time())
                continue
            if reasons.get(short) != reason:
                emit("session_handoff_deferred", job_id=short, reason=reason, at=time.time())
            reasons[short] = pending[short] = reason
        return pending

    def start_drain(self, source: str, until: float) -> str:
        """Start ``drain`` detached where the tmux tree is anchored; output goes to drain.log.

        Returns the route used (``tmux``, ``direct`` or ``unanchored``).
        """
        log = self.root / "drain.log"
        if log.exists() and log.stat().st_size > _LOG_ROTATE_BYTES:
            os.replace(log, self.root / "drain.log.1")
        log.touch(mode=0o600)
        os.chmod(log, 0o600)
        argv = [*entry_argv(self.cli.env), "--binary", source, "--state-dir", str(self.base),
                "--tmux-socket", self.host.tmux_socket, "--anchor-labels", ",".join(self.host.anchor_labels),
                "drain", "--until", str(until)]
        route = self.anchor_route()
        if route == "tmux":
            # run-shell's environment is the tmux server's: pass what names this namespace.
            prefix = ["env"] + [key + "=" + self.cli.env[key] for key in ("CLAUDE_CONFIG_DIR", "PYTHONPATH")
                                if self.cli.env.get(key)]
            result = self.host.run_shell(prefix + argv, cwd=str(Path.home()), stderr_to_stdout=False, timeout=15,
                                         suffix=" >>" + shlex.quote(str(log)) + " 2>&1 </dev/null & exit 0")
            if result.timed_out or result.returncode:
                raise SessionError("drain_start_failed")
            return route
        if route == "unanchored":
            self.warnings.add("supervisor_not_anchored")
        with log.open("a") as out:
            # Deliberately detached: the drainer outlives the update that starts it and
            # records its own pid in drain.json.
            subprocess.Popen(argv, env=self.cli.env, cwd=str(Path.home()), stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        return route
