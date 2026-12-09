"""Read-only views: what Claude runs for this config, and which inventory writers lack attestation.

``status`` never writes state: a late Monitor receipt it observes is shown as rebuilt,
and a later drain or bump persists the completed transaction without resending.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import handoff_recovery as recovery
from .session_supervisor_state import SessionError, at_least, finished, pid_alive, read_object, version_tuple
from .session_supervisor_strings import (
    DRAIN_START, ROLE_WORDS, STATUS_WORDS, SUPERVISOR_TEXT as T, TASK_WORDS, WAIT_WORDS,
)

_ROLE_OF_TITLE = {"daemon": "supervisor", "attach": "attach", "bg-pty-host": "pty"}
_RECOVERY_UNCONFIRMED = "monitor_recovery_unconfirmed"


class StatusMixin:
    """``status`` and ``unattested`` for :class:`SessionController`."""

    def status(self) -> dict[str, Any]:
        """Each live session (windows, project, busy/idle, version, anchor), processes, pending moves."""
        target = self.cli.version()
        rows = self.cli.sessions()
        windows = self.host.window_sids()
        anchors = self.host.anchor_names()
        tree = self.host.tree_anchor() if anchors else None

        def anchor_of(pid: int) -> dict[str, Any]:
            if not anchors:
                return {"pid": None, "name": None, "current": True}
            charged = self.host.responsible_pid(pid)
            return {"pid": charged, "name": anchors.get(charged), "current": charged == tree}

        sessions: list[dict[str, Any]] = []
        empty: list[dict[str, Any]] = []
        for row in rows:
            if finished(row):
                continue
            pid = row.get("pid")
            entry = {"kind": row.get("kind"), "id": row.get("id"), "session_id": row.get("sessionId"),
                     "project": Path(row.get("cwd") or "").name, "status": row.get("status"),
                     "windows": windows.get(row.get("sessionId"), [])}
            if type(pid) is not int or pid <= 0:
                empty.append(entry)
                continue
            _, running = self.worker(row)
            entry.update(pid=pid, version=running, anchor=anchor_of(pid),
                         behind=running is not None and not at_least(running, target))
            sessions.append(entry)
        workers = {s["pid"] for s in sessions}
        roles: dict[str, int] = {}
        for pid, argv in self.host.commands().items():
            executable = self.host.executable_path(pid)
            if not executable or Path(executable).name != "claude":
                continue
            title = argv[1] if len(argv) > 1 else ""
            if title == "bg-spare":
                role = "worker" if pid in workers else "spare"
            else:
                role = _ROLE_OF_TITLE.get(title, "other")
            roles[role] = roles.get(role, 0) + 1
        recorded = read_object(self.root / "drain.json") or {}
        drain = {"running": not recorded.get("result") and pid_alive(recorded.get("pid")),
                 "pending": dict(recorded.get("pending") or {}), "failed": dict(recorded.get("failed") or {}),
                 "result": recorded.get("result")}
        recoveries = {}
        for row in rows:
            if row.get("kind") != "background":
                continue
            transaction = self.recovery_transaction(row)
            if not transaction:
                continue
            try:
                observed = recovery.recovery_status(transaction["monitor_recovery"])
            except recovery.RecoveryError:
                observed = {"confirmed": False, "events_confirmed": False}
            recoveries[row["id"]] = {"phase": transaction["phase"], **observed}
            # drain.json is a historical outcome, weaker evidence than a late causal receipt.
            for bucket in ("failed", "pending"):
                if observed["confirmed"] and drain[bucket].get(row["id"]) == _RECOVERY_UNCONFIRMED:
                    del drain[bucket][row["id"]]
        retired = []
        for pid, name in anchors.items():
            escaped = [] if pid == tree else self.host.escaped_dependents(pid)
            if escaped:
                retired.append({"pid": pid, "name": name, "processes": len(escaped),
                                "sessions": [s["project"] or s["id"] for s in sessions if s["anchor"]["pid"] == pid]})
        return {"target_version": target, "sessions": sessions, "empty": empty, "processes": roles,
                "drain": drain, "recoveries": recoveries, "retired": retired}

    def unattested(self) -> list[tuple[str, str]]:
        """``(version, binary)`` of every inventory writer a handoff may read without an attestation.

        The installed binary, the running daemon's and each live worker's.
        """
        found: dict[str, str] = {}

        def consider(executable: str | None) -> None:
            if not executable or Path(executable).name != "claude" or not os.access(executable, os.X_OK):
                return
            version = self.version_of(executable)
            try:
                if version and version_tuple(version) not in self.known:
                    found.setdefault(version, executable)
            except SessionError:
                pass

        consider(self.cli.binary)
        daemon = self.cli.daemon()
        if daemon is not None and daemon.get("pid"):
            try:
                consider(self.host.executable_path(int(daemon["pid"])))
            except ValueError:
                pass
        for row in self.cli.sessions():
            if row.get("kind") == "background" and not finished(row):
                consider(self.worker(row)[0])
        return sorted(found.items())


def render_status(st: dict[str, Any]) -> list[str]:
    """The ``status`` dict as lines a person reads."""
    sep = T["list.separator"]
    out = []
    sessions = sorted(st["sessions"], key=lambda s: (s["windows"] or ["~"])[0])
    out.append(T["status.sessions"].format(count=len(sessions))
               + (T["status.sessions_empty"].format(count=len(st["empty"])) if st["empty"] else ""))
    for s in sessions:
        if s["windows"]:
            where = T["status.where_windows"].format(windows=",".join(s["windows"]))
        else:
            where = T["status.where_interactive"] if s["kind"] != "background" else T["status.where_none"]
        anchor = s["anchor"]
        place = "" if anchor["current"] else T["status.old_anchor"].format(anchor=anchor["name"] or anchor["pid"])
        version = (s["version"] or "?") + (T["status.behind"] if s["behind"] else "")
        out.append("  %-10s %-30s %-4s %s%s" % (where, (s["project"] or "?") + " " + (s["id"] or ""),
                                              STATUS_WORDS.get(s["status"], s["status"] or "?"), version, place))
    procs = st["processes"]
    parts = " · ".join("%s %d" % (name, procs[key]) for key, name in ROLE_WORDS if procs.get(key))
    out.append(T["status.processes"].format(parts=parts, total=sum(procs.values())))
    drain = st["drain"]
    if drain["pending"]:
        by_id = {s["id"]: s["project"] for s in st["sessions"]}
        state = T["status.drain_running"] if drain["running"] else T["status.drain_stopped"].format(command=DRAIN_START)
        out.append(T["status.pending_header"].format(state=state))
        for job, reason in drain["pending"].items():
            out.append(T["status.pending_row"].format(project=by_id.get(job, "?"), job=job,
                                                      reason=WAIT_WORDS.get(reason, reason)))
    else:
        out.append(T["status.no_pending"])
    if drain.get("failed"):
        out.append(T["status.failed_header"])
        for job, reason in drain["failed"].items():
            out.append(T["status.failed_row"].format(job=job, reason=WAIT_WORDS.get(reason, reason)))
    if st.get("recoveries"):
        out.append(T["status.recovery_header"])
        for job, item in st["recoveries"].items():
            label = T["status.recovery_rebuilt"] if item.get("confirmed") else T["status.recovery_waiting"]
            event = T["status.recovery_events"] if item.get("events_confirmed") else ""
            out.append(T["status.recovery_row"].format(job=job, label=label, event=event))
    for r in st["retired"]:
        who = sep.join(r["sessions"]) if r["sessions"] else T["status.retired_background"]
        out.append(T["status.retired"].format(name=r["name"], pid=r["pid"], count=r["processes"], who=who))
    return out


def close_message(outcome: str, detail: dict[str, Any], short: str) -> str:
    """What the window says after the person closed a session."""
    if outcome == "stopped":
        return T["close.stopped"]
    if outcome == "gone":
        return T["close.gone"]
    sep = T["list.separator"]
    work = []
    if detail.get("turn"):
        work.append(T["close.turn"])
    if detail.get("tasks"):
        kinds = sep.join(sorted({TASK_WORDS.get(k, k) for k in detail.get("kinds") or []}))
        work.append(T["close.tasks"].format(count=detail["tasks"],
                                            kinds=T["close.task_kinds"].format(kinds=kinds) if kinds else ""))
    if detail.get("wake"):
        work.append(T["close.wake"])
    return T["close.kept"].format(work=sep.join(work) or T["close.busy"], job=short)
