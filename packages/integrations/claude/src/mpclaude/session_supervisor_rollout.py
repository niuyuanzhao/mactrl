"""Bounded rollout and re-anchoring of every live background session.

A rollout runs before the gateway's client-version baseline moves: a busy session
gets ``wait`` seconds to finish its turn against the old baseline and is then
force-handed off with an inbox notice, so no live session stays behind on an older
binary. Re-anchoring moves workers charged to another TCC anchor into the anchored
tmux tree with a same-version official respawn; running shells keep their anchor.
"""

from __future__ import annotations

import os
import time
from typing import Any

from .session_supervisor_state import (
    FORCEABLE, RETRIES, RETRYABLE, WAITS, SessionError, finished, private_write, version_tuple,
)

_MAX_ATTEMPTS = 5
# A forced bump that finds one of these has nothing left to do for the session.
_SETTLED = frozenset({"running_background_session_required", "worker_already_on_target_version",
                      "worker_newer_than_target"})


def _replaced(result: dict[str, Any], short: str, *, forced: bool = False) -> dict[str, Any]:
    return {"result": "replaced", "job_id": short, "version": result["target_version"],
            "old_version": result.get("old_version"), **({"forced": True} if forced else {}),
            **({"interrupted": result["interrupted"]} if result.get("interrupted") else {})}


class RolloutMixin:
    """``rollout`` and ``reanchor`` for :class:`SessionController`."""

    def rollout(self, wait: float, *, force: bool = True) -> dict[str, Any]:
        """Hand off every eligible background session; wait (bounded) for busy ones, then force them.

        Writes the rollout marker so open panes swap an older attach client first, and
        prunes pinned copies nothing uses afterwards.
        """
        deadline = self.clock() + max(0, wait)
        outcome: dict[str, Any] = {}
        attempts: dict[str, int] = {}
        target = self.cli.version()
        marker = self.root / "rollout.json"
        private_write(marker, {"target_version": target, "target_binary": self.cli.binary,
                               "requested_at": time.time(), "pid": os.getpid()})
        try:
            stale = self.await_attach_clients(target)
            if stale:
                outcome["attach_clients"] = {"result": "old_attach_clients", "pids": stale}
            result = self._rollout(deadline, outcome, attempts, force=force)
        finally:
            marker.unlink(missing_ok=True)
        try:
            removed = self.prune_pinned()
        except (OSError, RuntimeError, ValueError, SessionError) as exc:
            # The handoffs above already happened; their outcome is still reported.
            result["pinned_binaries"] = {"result": "prune_failed", "error": str(exc) or type(exc).__name__}
            return result
        if removed:
            result["pinned_binaries"] = {"result": "pruned", "versions": removed}
        return result

    def await_attach_clients(self, target: str, wait: float | None = None) -> list[int]:
        """Wait until no attach client older than ``target`` is connected; return the stale pids.

        When the daemon goes away every old attach client still connected restarts one
        from its own binary and a respawn then claims an old spare; panes swap their
        client on the rollout marker, what remains is reported.
        """
        wait = self.attach_wait if wait is None else wait
        deadline = self.clock() + wait
        while True:
            stale = [pid for pid, version in self.attach_clients()
                     if version is None or version_tuple(version) < version_tuple(target)]
            if not stale or self.clock() >= deadline:
                return stale
            self.sleep(max(self.poll, .5))

    def _rollout(self, deadline: float, outcome: dict[str, Any], attempts: dict[str, int], *,
                 force: bool) -> dict[str, Any]:
        while True:
            pending: dict[str, Any] = {}
            caller_jobs = self.caller_session_job_ids()
            for row in self.inspect():
                short = row.get("job_id")
                key = short or row.get("session_id")
                if key in outcome:
                    continue
                if short and short in caller_jobs:
                    if row["decision"] in ("eligible_for_explicit_handoff", "defer"):
                        outcome[key] = {
                            "result": "deferred",
                            "job_id": short,
                            "reason": "deferred: would kill caller",
                            "kind": "background",
                        }
                    continue
                if row["decision"] == "eligible_for_explicit_handoff":
                    try:
                        outcome[key] = _replaced(self.bump(short), short)
                    except SessionError as exc:
                        reason = str(exc)
                        attempts[key] = attempts.get(key, 0) + (reason not in WAITS)
                        item = {"result": "deferred", "job_id": short, "reason": reason, "kind": "background"}
                        if (reason in RETRYABLE and attempts[key] < _MAX_ATTEMPTS) or (force and reason in FORCEABLE):
                            pending[key] = item
                        else:
                            outcome[key] = {"result": "failed", "job_id": short, "reason": reason}
                elif row["decision"] == "defer":
                    item = {"result": "deferred", "job_id": short, "reason": row.get("reason"),
                            "kind": "background" if short else "interactive"}
                    if row.get("reason") in RETRYABLE or (force and short and row.get("reason") in FORCEABLE):
                        pending[key] = item
                    else:
                        outcome[key] = item
            if not pending:
                return outcome
            if self.clock() >= deadline:
                if not force:
                    outcome.update(pending)
                    return outcome
                # The wait ended: force-hand off every remaining session whose deferral is
                # work or state inside the session; an older binary would be gated.
                caller_jobs = self.caller_session_job_ids()
                for key, item in pending.items():
                    short = item.get("job_id")
                    if short and short in caller_jobs:
                        outcome[key] = {
                            "result": "deferred",
                            "job_id": short,
                            "reason": "deferred: would kill caller",
                            "kind": "background",
                        }
                        continue
                    forced = self._force(item, key, attempts)
                    if forced is not None:
                        outcome[key] = forced
                return outcome
            self.sleep(max(self.poll, 1.0))

    def _force(self, item: dict[str, Any], key: str, attempts: dict[str, int]) -> dict[str, Any] | None:
        """Outcome of a forced handoff; None when the session ended or was moved meanwhile."""
        short = item.get("job_id")
        if not short or item.get("reason") not in FORCEABLE:
            return item
        while True:
            try:
                return _replaced(self.bump(short, force=True), short, forced=True)
            except SessionError as exc:
                reason = str(exc)
                if reason in _SETTLED:
                    return None
                attempts[key] = attempts.get(key, 0) + 1
                if reason in RETRIES and attempts[key] < _MAX_ATTEMPTS:
                    self.sleep(max(self.poll, .2))
                    continue
                return {"result": "failed", "job_id": short, "reason": reason}

    def reanchor(self, wait: float) -> dict[str, Any]:
        """Move the official daemon and every worker charged elsewhere onto the tmux tree's anchor.

        A process's TCC responsibility is fixed at spawn, so the only way to re-charge a
        worker is a new process: the official same-version respawn, started in the tree.
        Busy sessions wait until the deadline and are reported deferred, not failed.
        """
        if not self.host.anchor_pids():
            return {}
        target = self.host.tree_anchor()
        if target is None:
            raise SessionError("tmux_tree_not_anchored")
        daemon = self.cli.daemon()
        newer = self.newer_supervisor_binary(daemon)
        if newer is not None:
            # Re-anchoring is not a version move: with the installed binary older than the
            # running daemon every respawn would be refused as a downgrade.
            self.cli = newer
        if daemon is not None and daemon.get("pid") and self.host.responsible_pid(int(daemon["pid"])) != target:
            # A daemon charged elsewhere would spawn new workers there; workers are kept.
            self.cli.run(["daemon", "stop", "--any", "--keep-workers"], timeout=45)
        deadline = self.clock() + max(0, wait)
        outcome: dict[str, Any] = {}
        attempts: dict[str, int] = {}
        while True:
            pending: dict[str, Any] = {}
            rows = self.cli.sessions()
            caller_jobs = self.caller_session_job_ids(rows)
            for row in rows:
                short = row.get("id")
                if row.get("kind") != "background" or finished(row) or short in outcome:
                    continue
                pid = row.get("pid")
                if type(pid) is not int or pid <= 0 or self.host.responsible_pid(pid) == target:
                    continue
                if short in caller_jobs:
                    outcome[short] = {
                        "result": "deferred",
                        "job_id": short,
                        "reason": "deferred: would kill caller",
                    }
                    continue
                try:
                    self.bump(short, reanchor_to=target)
                    outcome[short] = {"result": "reanchored", "job_id": short}
                except SessionError as exc:
                    reason = str(exc)
                    attempts[short] = attempts.get(short, 0) + (reason not in WAITS)
                    if reason in RETRYABLE | {"worker_not_on_anchor"} and attempts[short] < _MAX_ATTEMPTS:
                        pending[short] = {"result": "deferred", "job_id": short, "reason": reason}
                    else:
                        outcome[short] = {"result": "failed", "job_id": short, "reason": reason}
            if not pending or self.clock() >= deadline:
                outcome.update(pending)
                stragglers = self.charged_elsewhere(target)
                if stragglers:
                    outcome["_stragglers"] = {"result": "still_charged_elsewhere", "count": len(stragglers)}
                return outcome
            self.sleep(max(self.poll, 1.0))
