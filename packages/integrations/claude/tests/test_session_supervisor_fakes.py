"""Shared in-process fakes for the session-supervisor tests (no real Claude, tmux, daemon or launchd).

``FakeCLI`` is a protocol fake of the official background-session CLI: a daemon spawns
workers from its own binary, ``respawn`` claims one, ``stop`` ends a worker and keeps
the conversation. ``FakeHost`` replaces every host observation (executables, TCC
responsibility, anchors, process scans, tmux) so no test reads the real machine.
"""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

import pytest

import mpclaude.handoff_recovery as recovery
from mpclaude.session_supervisor_controller import SessionController
from mpclaude.session_supervisor_state import INVENTORY_FIELDS, SessionError, private_write, version_tuple, write_attestation
from mpcore.process import ProcessResult

OLD, NEW, UNKNOWN, UNATTESTED = "2.1.287", "2.1.288", "2.1.999", "2.1.286"


def make_binaries(root: Path) -> dict[str, str]:
    """Executable stand-ins named ``claude`` per version; only their paths matter."""
    paths = {}
    for version in (OLD, NEW, UNKNOWN, UNATTESTED):
        path = root / "versions" / version / "claude"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
        paths[version] = str(path.resolve())
    return paths


class FakeCLI:
    """Protocol fake of the official CLI; rows and job state files live in a temp config."""

    def __init__(self, config: Path, binaries: dict[str, str]) -> None:
        self.config = config
        self.bins = binaries
        self.env = {"CLAUDE_CONFIG_DIR": str(config)}
        self.cwd = None
        self.binary = binaries[NEW]
        self.target = NEW
        self.calls: list[list[str]] = []
        self.rows: list[dict[str, Any]] = []
        self.fork_resume = self.fail = self.lose_ack = self.lose_launch_ack = self.race_old_once = False
        self.lose_workers_on_handoff = False
        self.untrusted: Path | None = None
        self.mutations = self.observations = self.daemon_replacements = self.daemon_stops = 0
        self.change_on: int | None = None
        self.daemon_state: dict[str, Any] | None = {"version": OLD, "pid": "50", "binary": binaries[OLD]}
        self.executables: dict[int, str] = {50: binaries[OLD]}
        self.next_pid = 200
        self.version_lookups: list[str] = []
        self.charged: dict[int, int] = {}
        self.spawn_anchor: int | None = None
        self.stops: list[str] = []

    def version(self) -> str:
        return self.target

    def at(self, binary: Any) -> FakeCLI:
        self.binary = str(binary)
        return self

    def daemon(self) -> dict[str, str] | None:
        if self.daemon_state is None:
            return None
        return {"version": self.daemon_state["version"], "pid": self.daemon_state["pid"]}

    def binary_version(self, path: str, env: Any, cwd: Any) -> str:
        """Read-only lookup of a worker's binary version, recorded apart from mutations."""
        self.version_lookups.append(path)
        by_path = {path_: version for version, path_ in self.bins.items()}
        if path not in by_path:
            raise SessionError("worker_executable_not_claude")
        return self.target if by_path[path] == NEW else by_path[path]

    def state_path(self, row: dict[str, Any]) -> Path:
        return self.config / "jobs" / row["id"] / "state.json"

    def sessions(self) -> list[dict[str, Any]]:
        # agents --json reads the roster and starts no daemon.
        self.observations += 1
        if self.change_on == self.observations:
            self.rows[0]["status"] = "busy"
            state = json.loads(self.state_path(self.rows[0]).read_text())
            state["tempo"] = "active"
            private_write(self.state_path(self.rows[0]), state)
        return copy.deepcopy(self.rows)

    def add(self, *, kind: str = "background", status: str = "idle", kinds: list[str] | None = None,
            tasks: int = 1, version: str = OLD) -> dict[str, Any]:
        sid = str(uuid.uuid4())
        short = sid[:8]
        pid = self.next_pid
        self.next_pid += 1
        self.executables[pid] = self.bins[version]
        row = {"kind": kind, "status": status, "state": "working", "id": short, "sessionId": sid, "pid": pid}
        self.rows.append(row)
        if kind == "background":
            private_write(self.state_path(row), {
                "sessionId": sid, "cliVersion": OLD, "tempo": "idle",
                "fan": [{"id": f"shell-{i}", "kind": "shell", "label": "DO_NOT_COPY_PROMPT"} for i in range(tasks)],
                "children": None,
                "inFlight": {"tasks": tasks, "queued": 0, "kinds": ["local_bash"] if kinds is None else kinds},
                "intent": "DO_NOT_COPY_PROMPT", "providerEnv": {"API_KEY": "DO_NOT_COPY_CREDENTIAL"},
                "updatedAt": "fixture"})
        return row

    def new_pid(self, binary: str) -> int:
        pid = self.next_pid
        self.next_pid += 1
        self.executables[pid] = binary
        return pid

    def run(self, args: list[str], timeout: float = 25) -> str:
        self.calls.append(list(args))
        if self.fail:
            raise SessionError("cli_failed:" + args[0])
        if args[0] == "--bg":
            if self.untrusted is not None and not self.untrusted.exists():
                raise SessionError("cli_failed:--bg", "Workspace not trusted. Run `claude` in /x once "
                                                      "and accept the trust prompt, then retry.")
            sid = args[args.index("--resume") + 1] if "--resume" in args else None
            row = self.add(tasks=0, kinds=[])
            if sid and not self.fork_resume:
                row["sessionId"] = sid
            if self.lose_launch_ack:
                self.lose_launch_ack = False
                raise SessionError("cli_observation_timeout")
            return "backgrounded · " + row["id"] + " (idle — send a prompt to start)\n"
        if args[0] == "respawn":
            row = next(r for r in self.rows if r["id"] == args[1])
            self.mutations += 1
            # A client newer than the daemon makes it exit and starts one from its own binary.
            if self.daemon_state is None or version_tuple(self.daemon_state["version"]) < version_tuple(self.target):
                self.daemon_replacements += 1
                pid = self.new_pid(self.binary)
                self.daemon_state = {"version": self.target, "pid": str(pid), "binary": self.binary}
                if self.lose_workers_on_handoff:
                    row["pid"] = None
                    return "respawned " + row["id"] + "\n"
            # The new worker comes from a spare the daemon spawned from ITS binary.
            row["pid"] = self.new_pid(self.daemon_state["binary"])
            if self.spawn_anchor is not None:
                self.charged[row["pid"]] = self.spawn_anchor
            if self.race_old_once:
                # An old attach client restarted an OLD daemon and the respawn claimed its spare.
                self.race_old_once = False
                self.executables[row["pid"]] = self.bins[OLD]
                self.daemon_state = {"version": OLD, "pid": "70", "binary": self.bins[OLD]}
                self.executables[70] = self.bins[OLD]
            if self.lose_ack:
                self.lose_ack = False
                raise SessionError("cli_observation_timeout")
            return "respawned " + row["id"] + "\n"
        if args[0] == "stop":
            row = next(r for r in self.rows if r["id"] == args[1])
            row["state"], row["pid"] = "stopped", None
            self.stops.append(args[1])
            return "stopped\n"
        if args == ["daemon", "stop", "--any", "--keep-workers"]:
            self.daemon_stops += 1
            self.daemon_state = None
            return "stopped\n"
        raise AssertionError(args)


class FakeHost:
    """Host observations backed by the fake CLI's process table; nothing real is read."""

    def __init__(self, cli: FakeCLI) -> None:
        self.cli = cli
        self.anchor_labels: tuple[str, ...] = ()
        self.tmux_socket = "mp-test-unused"
        self.anchors: set[int] = set()
        self.names: dict[int, str] = {}
        self.tree: int | None = None
        self.titles: dict[int, list[str]] = {}
        self.windows: dict[str, list[str]] = {}
        self.escaped: dict[int, list[tuple[int, str]]] = {}
        self.shell_runs: list[dict[str, Any]] = []
        self.shell_result: ProcessResult | None = None

    def executable_path(self, pid: Any) -> str | None:
        return self.cli.executables.get(pid) if type(pid) is int else None

    def responsible_pid(self, pid: int) -> int | None:
        return self.cli.charged.get(int(pid), 999)

    def anchor_pids(self) -> set[int]:
        return set(self.anchors)

    def anchor_names(self) -> dict[int, str]:
        return dict(self.names)

    def tree_anchor(self) -> int | None:
        return self.tree

    def escaped_dependents(self, anchor: int) -> list[tuple[int, str]]:
        return list(self.escaped.get(anchor, []))

    def commands(self) -> dict[int, list[str]]:
        return {pid: list(argv) for pid, argv in self.titles.items()}

    def command_of(self, pid: int) -> list[str]:
        return list(self.titles.get(pid, []))

    def window_sids(self) -> dict[str, list[str]]:
        return dict(self.windows)

    def run_shell(self, argv: list[str], *, cwd: str, stderr_to_stdout: bool, timeout: float,
                  suffix: str = "") -> ProcessResult:
        self.shell_runs.append({"argv": list(argv), "cwd": cwd, "stderr_to_stdout": stderr_to_stdout,
                                "suffix": suffix})
        if self.shell_result is not None:
            return self.shell_result
        # What tmux run-shell would execute: the same official command in the same namespace.
        assert argv[:2] == ["env", "CLAUDE_CONFIG_DIR=" + str(self.cli.config)]
        out = self.cli.run(argv[3:])
        return ProcessResult(argv=list(argv), returncode=0, stdout=out.encode(), stderr=b"", timed_out=False,
                             duration_ms=0)


class Harness:
    """A controller over the fakes, plus helpers to edit job state files and transcripts."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.config = root / "config"
        self.config.mkdir()
        self.bins = make_binaries(root)
        self.cli = FakeCLI(self.config, self.bins)
        self.host = FakeHost(self.cli)
        self.base = root / "managed"
        # What the probe records after observing a 2.1.287 writer with a live shell.
        write_attestation(self.base, OLD, {"inFlight": "dict"}, dict(INVENTORY_FIELDS))
        self.manager = self.controller()
        self.clients: list[tuple[int, str | None]] = []
        self.manager.attach_clients = lambda: list(self.clients)
        self.route = "direct"
        self.manager.anchor_route = lambda: self.route
        self.manager.close_settle = .05
        monkeypatch.setattr(recovery, "process_start", lambda pid: f"synthetic-start-{pid}")

    def controller(self, **kwargs: Any) -> SessionController:
        options = {"poll": 0, "timeout": .03, **kwargs}
        return SessionController(self.cli, state_dir=self.base, host=self.host,
                                 version_probe=self.cli.binary_version, **options)

    def state(self, row: dict[str, Any]) -> dict[str, Any]:
        return json.loads(self.cli.state_path(row).read_text())

    def save(self, row: dict[str, Any], state: dict[str, Any]) -> None:
        private_write(self.cli.state_path(row), state)

    def busy(self, **kwargs: Any) -> dict[str, Any]:
        row = self.cli.add(status="busy", **kwargs)
        state = self.state(row)
        state["tempo"] = "active"
        self.save(row, state)
        return row

    def transcript(self, row: dict[str, Any], name: str = "fixture") -> tuple[dict[str, Any], Path]:
        state = self.state(row)
        path = self.config / "projects" / name / (state["sessionId"] + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        state["linkScanPath"] = str(path)
        return state, path

    def monitor(self) -> tuple[dict[str, Any], Path]:
        row = self.cli.add(tasks=1, kinds=["monitor"], status="busy")
        state, path = self.transcript(row)
        state["fan"] = [{"id": "old-watch", "kind": "monitor", "startedAt": 1}]
        self.save(row, state)
        self.monitor_receipt(path, "old-call", "old-watch", "observe-only")
        return row, path

    @staticmethod
    def monitor_receipt(path: Path, call: str, task: str, source: str,
                        notice: tuple[str, str] | None = None) -> str:
        assistant, result = str(uuid.uuid4()), str(uuid.uuid4())
        with path.open("a") as out:
            for entry in (
                {"type": "assistant", "uuid": assistant, "parentUuid": notice[0] if notice else None,
                 "message": {"content": [{"type": "tool_use", "id": call, "name": "Monitor",
                                          "input": {"command": source, "description": "same label",
                                                    "timeout_ms": 10000}}]}},
                {"type": "user", "uuid": result, "parentUuid": assistant, "promptId": notice[1] if notice else None,
                 "message": {"content": [{"type": "tool_result", "tool_use_id": call,
                                          "content": f"Monitor started (task {task}, expires in 10s)"}]}}):
                out.write(json.dumps(entry) + "\n")
        return result

    @staticmethod
    def monitor_notice(path: Path, message_id: str) -> tuple[str, str]:
        uid, prompt = str(uuid.uuid4()), str(uuid.uuid4())
        with path.open("a") as out:
            out.write(json.dumps({"type": "user", "uuid": uid, "promptId": prompt,
                                  "origin": {"kind": "peer", "msg_id": message_id},
                                  "message": {"content": "migration"}}) + "\n")
        return uid, prompt


class Ticking:
    """Fake monotonic clock: every sleep advances it; ``on_sleep(n)`` runs at the n-th sleep."""

    def __init__(self, on_sleep: Any = None) -> None:
        self.now = 0.0
        self.slept = 0
        self.on_sleep = on_sleep

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, .01)
        self.slept += 1
        if self.on_sleep:
            self.on_sleep(self.slept)

    def install(self, controller: SessionController) -> Ticking:
        controller.clock, controller.sleep = self.clock, self.sleep
        return self


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(tmp_path, monkeypatch)
