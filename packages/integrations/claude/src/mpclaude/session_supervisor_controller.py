"""Managed launcher over Claude Code's official background supervisor, not a task engine.

``SessionController`` enters and attaches menu windows to official background
sessions, judges whether a session may be handed to a new binary, and records each
handoff as a private write-ahead transaction. Handoffs, rollouts, drains and status
live in mixins next to this module; this module holds identity, entry and inventory.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import handoff_recovery as recovery
from .session_supervisor_claude import ClaudeCLI, binary_version, pin_cli, workspace_untrusted
from .session_supervisor_drain import DrainMixin
from .session_supervisor_handoff import HandoffMixin
from .session_supervisor_host import HostProbe
from .session_supervisor_rollout import RolloutMixin
from .session_supervisor_state import (
    SessionError, at_least, attested_versions, bounded_flock, finished, inventory, job_id, live_work,
    private_write, read_object, session_id, version_tuple,
)
from .session_supervisor_status import StatusMixin
from .settings import config_dir as claude_config_dir
from .supervisor import prune_releases

_RECEIPT_RE = re.compile(r"^backgrounded\s+·\s+([0-9a-f]{8})(?:\s|$)", re.M)
HANDOFF_IN_FLIGHT_S = 120
ROLLOUT_MARKER_S = 600


class ControllerCore:
    """Identity, entry, attach verdicts and inventory projection for one Claude config namespace."""

    def __init__(self, cli: ClaudeCLI, *, state_dir: Path, config_dir: Path | None = None,
                 host: HostProbe | None = None, poll: float = .2, timeout: float = 20,
                 version_probe: Callable[[str, Any, Any], str] = binary_version,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 read_only: bool = False) -> None:
        self.cli = cli
        self.config = Path(config_dir or claude_config_dir(cli.env)).resolve()
        self.base = Path(state_dir)
        # Never mix the state of different official supervisors or config namespaces.
        self.root = self.base / "sessions" / hashlib.sha256(str(self.config).encode()).hexdigest()[:16]
        if not read_only:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
        self.host = host or HostProbe()
        self.poll, self.timeout = poll, timeout
        self.lock_wait = 120.0
        self.settle = 3.0
        self.close_settle = 3.0
        self.attach_wait = 30.0
        self.trust_poll = 1.5
        # drain(): a cheap stat of the job states every tick, a full pass when one
        # changed (a turn ended) or at the latest every drain_poll seconds.
        self.drain_tick, self.drain_poll, self.drain_lock_wait = 1.0, 120.0, 15.0
        self.warnings: set[str] = set()
        self._versions: dict[str, str | None] = {}
        self._version_probe = version_probe
        self.clock, self.sleep = clock, sleep
        self.known = attested_versions(self.base)

    # Identity -------------------------------------------------------------------------

    def version_of(self, executable: str) -> str | None:
        """Version of an executable (cached per path); None when it cannot be asked."""
        if executable == self.cli.binary:
            return self.cli.version()
        if executable not in self._versions:
            try:
                self._versions[executable] = self._version_probe(executable, self.cli.env, self.cli.cwd)
            except SessionError:
                self._versions[executable] = None
        return self._versions[executable]

    def worker(self, row: dict[str, Any]) -> tuple[str | None, str | None]:
        """``(executable, version)`` of the row's live worker process, or ``(None, None)``."""
        pid = row.get("pid")
        if type(pid) is not int or pid <= 0:
            return None, None
        executable = self.host.executable_path(pid)
        if executable is None:
            return None, None
        return executable, self.version_of(executable)

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize controllers; two windows opened within a second must both come up."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        with bounded_flock(self.root / "controller.lock", self.lock_wait, clock=self.clock,
                           sleep=self.sleep) as held:
            if not held:
                raise SessionError("another_session_controller_running")
            yield

    def find(self, sid: str | None = None, short: str | None = None) -> dict[str, Any] | None:
        """The one roster row with this session id or background job id."""
        rows = self.cli.sessions()
        matches = [r for r in rows if (sid is not None and r.get("sessionId") == sid)
                   or (short is not None and r.get("kind") == "background" and r.get("id") == short)]
        if len(matches) > 1:
            raise SessionError("session_identity_ambiguous")
        return matches[0] if matches else None

    def job_state(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """The official job state file of a background row (read-only)."""
        return read_object(self.config / "jobs" / job_id(row.get("id")) / "state.json")

    def caller_session_job_ids(self, rows: list[dict[str, Any]] | None = None) -> set[str]:
        """Background job IDs whose live worker owns the current process tree (or matches caller env)."""
        ancestor_fn = getattr(self.host, "ancestor_pids", None)
        ancestors = set(ancestor_fn()) if callable(ancestor_fn) else {os.getpid()}
        env_sid = (self.cli.env.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
        env_job = (self.cli.env.get("CLAUDE_JOB_ID") or os.environ.get("CLAUDE_JOB_ID") or "").strip()
        candidates = self.cli.sessions() if rows is None else rows
        owned: set[str] = set()
        for row in candidates:
            if row.get("kind") != "background" or finished(row):
                continue
            short = row.get("id")
            if not isinstance(short, str) or not short:
                continue
            pid = row.get("pid")
            if (type(pid) is int and pid > 0 and pid in ancestors) or (
                env_job and short == env_job
            ) or (env_sid and row.get("sessionId") == env_sid):
                owned.add(short)
        return owned

    # Entry and attach -----------------------------------------------------------------

    def enter(self, mode: str, sid: str | None = None) -> dict[str, Any]:
        """Return the official background row to attach to: the live owner, or a new ``--bg`` one."""
        if mode not in ("new", "resume"):
            raise SessionError("invalid_entry_mode")
        if sid is not None:
            sid = session_id(sid)
        with self.lock():
            if mode == "resume" and sid:
                # Finished jobs are history rows of the same conversation; only a live
                # owner decides, and it is attached to, never started twice.
                live = [r for r in self.cli.sessions() if r.get("sessionId") == sid and not finished(r)]
                if any(r.get("kind") != "background" for r in live):
                    raise SessionError("interactive_session_requires_its_own_bg_handoff")
                if len(live) > 1:
                    raise SessionError("session_identity_ambiguous")
                if live:
                    return live[0]
            # Diagnostic record only: an unconfirmed earlier launch never blocks this one.
            pending_path = self.root / "launch.json"
            before = {r.get("id") for r in self.cli.sessions() if r.get("kind") == "background"}
            record = {"phase": "launching", "mode": mode, "session_id": sid, "created_at": time.time()}
            private_write(pending_path, record)
            flags = ["--bg"]
            if mode == "resume" and sid:
                flags += ["--resume", sid]
            # Official --bg owns its new UUID; a requested id is never passed.
            output = self.cli.run(flags)
            match = _RECEIPT_RE.search(output)
            if not match:
                raise SessionError("background_launch_receipt_unrecognized")
            short = job_id(match[1])
            if mode == "new" and short in before:
                raise SessionError("new_session_reused_existing_job")
            deadline = self.clock() + self.timeout
            while self.clock() < deadline:
                row = self.find(short=short)
                if row and row.get("sessionId"):
                    actual = session_id(row["sessionId"])
                    if mode == "resume" and sid != actual:
                        private_write(pending_path, {**record, "phase": "forked_instead_of_resumed",
                                                     "job_id": short, "actual_session_id": actual})
                        raise SessionError("resume_created_copy_original_untouched")
                    private_write(pending_path, {**record, "phase": "completed", "job_id": short,
                                                 "actual_session_id": actual})
                    return row
                self.sleep(self.poll)
            raise SessionError("background_launch_not_verified")

    def enter_after_trust_prompt(self, mode: str, sid: str | None,
                                 interactive: Callable[[], subprocess.Popen[Any]]) -> dict[str, Any]:
        """Run the official interactive trust prompt in this pane, then the background session.

        ``--bg`` is retried while the prompt runs (the official command judges trust; no
        config file is read). Once a background session exists the prompt process is
        stopped; declined or closed first, one last ``--bg`` reports the refusal.
        """
        proc = interactive()
        try:
            while True:
                try:
                    proc.wait(timeout=self.trust_poll)
                    return self.enter(mode, sid)
                except subprocess.TimeoutExpired:
                    pass
                try:
                    return self.enter(mode, sid)
                except SessionError as exc:
                    if not workspace_untrusted(exc):
                        raise
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    def handoff_in_flight(self, short: str) -> bool:
        """A recent unfinished respawn transaction; a failed one stops counting after a while."""
        state = read_object(self.root / (short + ".json")) or {}
        return (state.get("phase") == "respawning"
                and time.time() - float(state.get("requested_at") or 0) < HANDOFF_IN_FLIGHT_S)

    def after_attach_exit(self, short: str, sid: str, pid_at_attach: Any, daemon_at_attach: Any = None) -> str:
        """Decide whether an exited attach client must come back.

        The client exits 0 both when the person detaches and when a respawn replaced the
        worker, so the worker pid decides: changed means reattach, unchanged and alive
        means the person left. A session idle without a worker has no pid; there the
        daemon the client was connected to decides. Returns ``reattach``, ``detached``,
        ``ended``, ``gone`` or ``unverified``.
        """
        deadline = self.clock() + self.timeout
        stable: tuple[str, float] | None = None

        def steady(verdict: str) -> bool:
            # A respawn passes through state=stopped, pid=None, and the row can be
            # briefly missing while the daemon itself is replaced.
            nonlocal stable
            if stable and stable[0] == verdict:
                return self.clock() - stable[1] >= self.settle
            stable = (verdict, self.clock())
            return False

        while self.clock() < deadline:
            row = self.find(short=short)
            pid = row.get("pid") if row else None
            live = row is not None and row.get("sessionId") == sid and not finished(row)
            if live and type(pid) is int and pid > 0 and pid != pid_at_attach:
                return "reattach"
            if self.handoff_in_flight(short):
                # Reattaching before the new worker is claimed would put an old client in
                # front of the new daemon; wait for the worker instead.
                stable = None
                self.sleep(self.poll)
                continue
            if live and daemon_at_attach is not None:
                daemon = self.cli.daemon()
                if daemon is not None and daemon.get("pid") != daemon_at_attach:
                    return "reattach"
            if row is None or row.get("sessionId") != sid:
                if steady("gone"):
                    return "gone"
            elif finished(row):
                if steady("ended"):
                    return "ended"
            elif pid == pid_at_attach:
                if steady("detached"):
                    return "detached"
            else:
                stable = None
            self.sleep(self.poll)
        # Out of time: a session still alive gets its pane back; only an unknown state is reported.
        row = self.find(short=short)
        if row is not None and row.get("sessionId") == sid and not finished(row):
            return "reattach"
        return "unverified"

    def close(self, short: str, sid: str) -> tuple[str, dict[str, Any]]:
        """The person closed the session: idle means official stop, still working means keep it.

        Live work is re-judged until ``close_settle`` runs out (the first Ctrl+C takes a
        moment to show in the status). Returns ``('stopped'|'kept'|'gone', detail)``.
        """
        deadline = self.clock() + self.close_settle
        while True:
            row = self.find(short=short)
            if row is None or row.get("sessionId") != sid or finished(row):
                return "gone", {}
            work = live_work(row, self.job_state(row) or {})
            if work is None:
                break
            if self.clock() >= deadline:
                return "kept", work
            self.sleep(self.poll or .2)
        self.cli.run(["stop", short], timeout=30)
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            row = self.find(short=short)
            if row is None or finished(row):
                return "stopped", {}
            self.sleep(self.poll or .2)
        raise SessionError("stop_not_confirmed")

    def rollout_target(self) -> dict[str, Any] | None:
        """The fresh rollout marker, if any; a crashed rollout's marker expires."""
        marker = read_object(self.root / "rollout.json") or {}
        try:
            if time.time() - float(marker.get("requested_at") or 0) < ROLLOUT_MARKER_S:
                version_tuple(marker.get("target_version"))
                return marker
        except SessionError:
            pass
        return None

    def attach_client(self, fallback: str) -> str:
        """Binary for an attach client: the newest known, never older than the daemon or a rollout target.

        An old client connected while the daemon is switched restarts an old daemon.
        Candidates: the rollout marker's target, the running daemon's executable and the
        newest installed Claude (pinned).
        """
        candidates = [fallback]
        marker = self.rollout_target()
        if marker and marker.get("target_binary"):
            candidates.append(marker["target_binary"])
        daemon = self.cli.daemon()
        if daemon is not None and daemon.get("pid"):
            try:
                executable = self.host.executable_path(int(daemon["pid"]))
            except ValueError:
                executable = None
            if executable:
                candidates.append(executable)
        installed = shutil.which("claude", path=self.cli.env.get("PATH", ""))
        if installed:
            try:
                candidates.append(pin_cli(self.cli.at(installed), self.base)[0].binary)
            except (SessionError, OSError):
                pass
        best, best_version = fallback, None
        for path in candidates:
            if not path or Path(path).name != "claude" or not os.access(path, os.X_OK):
                continue
            version = self.version_of(path)
            try:
                if version and (best_version is None or version_tuple(version) > version_tuple(best_version)):
                    best, best_version = path, version
            except SessionError:
                continue
        return best

    def attach_clients(self) -> list[tuple[int, str | None]]:
        """``(pid, version)`` of every running ``claude attach`` client of this user."""
        clients = []
        for pid, argv in self.host.commands().items():
            if len(argv) < 2 or Path(argv[0]).name != "claude" or argv[1] != "attach":
                continue
            executable = self.host.executable_path(pid)
            if executable is not None and Path(executable).name == "claude":
                clients.append((pid, self.version_of(executable)))
        return clients

    # Inventory ------------------------------------------------------------------------

    def transfer_inventory(self, row: dict[str, Any], running: Any) -> tuple[dict[str, Any] | None, str | None]:
        """Transferable inventory of a row, with a Monitor recovery manifest when monitors run."""
        state = self.job_state(row)
        info, reason = inventory(state, row, running, self.known, recover_monitors=True)
        if reason or info is None or not info.get("recover_monitors"):
            return info, reason
        try:
            info["monitor_recovery"] = recovery.snapshot(self.config, state or {}, info["recover_monitors"])
        except recovery.RecoveryError as exc:
            return None, str(exc)
        return info, None

    def recovery_transaction(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """This session's handoff transaction when it carries a Monitor recovery manifest."""
        state = read_object(self.root / (job_id(row.get("id")) + ".json"))
        if state and state.get("session_id") == row.get("sessionId") and state.get("monitor_recovery"):
            return state
        return None

    def inspect(
        self,
        *,
        write_pending: bool = True,
        rows_snapshot: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Read-only decision per live session against the installed version; optionally writes pending.json."""
        target = self.cli.version()
        rows = []
        source_rows = self.cli.sessions() if rows_snapshot is None else rows_snapshot
        for row in source_rows:
            if row.get("kind") != "background":
                if row.get("kind") == "interactive":
                    rows.append({"session_id": row.get("sessionId"), "decision": "defer",
                                 "reason": "interactive_requires_official_bg"})
                continue
            if finished(row):
                continue
            # The live process decides, not the creating CLI's recorded version.
            executable, running = self.worker(row)
            info, reason = (None, None)
            if not at_least(running, target):
                info, reason = self.transfer_inventory(row, running)
            if type(row.get("pid")) is not int:
                decision, reason = "not_running", "no_live_worker"
            elif executable is None:
                decision, reason = "defer", "worker_executable_unknown"
            elif (self.recovery_transaction(row) or {}).get("phase") not in (None, "completed"):
                decision, reason = "eligible_for_explicit_handoff", None
            elif at_least(running, target):
                # Newer than the installed binary is current too; a handoff would downgrade.
                decision, reason = "current", None
            else:
                decision = "eligible_for_explicit_handoff" if info is not None else "defer"
            rows.append({"session_id": row.get("sessionId"), "job_id": row.get("id"),
                         "running_version": running, "executable": executable,
                         "target_version": target, "decision": decision, "reason": reason})
        if write_pending:
            pending_path = self.root / "pending.json"
            existing = read_object(pending_path)
            if (
                existing is None
                or existing.get("target_version") != target
                or existing.get("sessions") != rows
            ):
                private_write(pending_path, {"target_version": target, "checked_at": time.time(),
                                             "sessions": rows})
        return rows

    # Anchoring ------------------------------------------------------------------------

    def anchor_route(self) -> str:
        """Where a command that may start the official daemon must run: ``direct``, ``tmux`` or ``unanchored``.

        The daemon and its workers are charged to whoever starts it; from a login outside
        tmux that session ends at disconnect and every worker loses protected folders.
        """
        anchors = self.host.anchor_pids()
        if not anchors:
            return "direct"
        target = self.host.tree_anchor()
        mine = self.host.responsible_pid(os.getpid())
        if target is not None and mine == target:
            return "direct"
        if target is not None:
            return "tmux"
        return "direct" if mine in anchors else "unanchored"

    def run_supervisor_starting(self, args: list[str], timeout: float = 45) -> str:
        """Run an official command that may start the daemon where the tmux tree is anchored."""
        route = self.anchor_route()
        if route != "tmux":
            if route == "unanchored":
                self.warnings.add("supervisor_not_anchored")
            return self.cli.run(args, timeout=timeout)
        prefix = (["env", "CLAUDE_CONFIG_DIR=" + self.cli.env["CLAUDE_CONFIG_DIR"]]
                  if self.cli.env.get("CLAUDE_CONFIG_DIR") else [])
        result = self.host.run_shell([*prefix, self.cli.binary, *args], cwd=self.cli.cwd or str(Path.home()),
                                     stderr_to_stdout=True, timeout=timeout)
        if result.timed_out:
            raise SessionError("cli_observation_timeout")
        if result.returncode:
            raise SessionError("cli_failed:" + args[0])
        return result.stdout.decode("utf-8", "replace")

    def newer_supervisor_binary(self, daemon: dict[str, str] | None) -> ClaudeCLI | None:
        """A pinned CLI of the running daemon's binary when it is newer than ours."""
        if daemon is None or not daemon.get("pid"):
            return None
        try:
            if version_tuple(daemon["version"]) <= version_tuple(self.cli.version()):
                return None
            executable = self.host.executable_path(int(daemon["pid"]))
        except (SessionError, ValueError):
            return None
        if not executable or Path(executable).name != "claude" or not os.access(executable, os.X_OK):
            return None
        return pin_cli(self.cli.at(executable), self.base)[0]

    def charged_elsewhere(self, target: int) -> list[tuple[int, str]]:
        """Processes that escaped another anchor's tree and still depend on it."""
        found: list[tuple[int, str]] = []
        for anchor in self.host.anchor_pids() - {target}:
            found.extend(self.host.escaped_dependents(anchor))
        return found

    def daemon_precheck(self, target: str) -> None:
        """Never hand a session to an older daemon; a newer client replaces an older one."""
        status = self.cli.daemon()
        if status is not None and version_tuple(status["version"]) > version_tuple(target):
            raise SessionError("daemon_newer_than_target")

    # Pinned binaries ------------------------------------------------------------------

    def executables_in_use(self) -> set[str]:
        """Real executable of every process of this user."""
        used = set()
        for pid in self.host.commands():
            executable = self.host.executable_path(pid)
            if executable:
                used.add(executable)
        return used

    def prune_pinned(self) -> list[str]:
        """Delete pinned copies nothing runs or leases any more (one per update, hundreds of MB)."""
        return prune_releases(self.base / "versions", {self.cli.binary} | self.executables_in_use())


class SessionController(HandoffMixin, RolloutMixin, DrainMixin, StatusMixin, ControllerCore):
    """The supervisor for one Claude config namespace: entry, handoff, rollout, drain and status."""
