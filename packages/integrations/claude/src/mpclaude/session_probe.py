"""Isolated inventory-shape attestation probe for one Claude binary (``... attest``).

Runs the real binary inside a private HOME and config against a synthetic loopback
provider; never uses the person's daemon, credentials, transcripts, tmux or provider.
It starts a background session whose only tool call is one fixed background shell,
checks the job inventory the binary writes for that shell, hands the session off by
official respawn and proves the shell ran once, survived and delivered its result to
the replacement worker. Only then (``record``) is the version written as an attested
inventory writer. The provider is a stdlib ``http.server`` fixture: it serves one
fixed tool call to one private client process and needs no framework.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mpcore.process import ProcessResult, run_argv

from .session_supervisor_claude import ClaudeCLI
from .session_supervisor_controller import SessionController
from .session_supervisor_host import HostProbe
from .session_supervisor_state import INVENTORY_FIELDS, SessionError, read_object, write_attestation

_FIXTURE_TOOL_ID = "toolu_fixture_job"
_SHELL_SECONDS = 80
_ENV_KEYS = ("PATH", "LANG", "TERM", "USER", "LOGNAME", "SHELL")
_SHELL_SCRIPT = (
    "import os,time\nfrom pathlib import Path\np=Path(__file__).parent\n"
    "with (p/'executions').open('a') as f:f.write(str(os.getpid())+'\\n')\n"
    f"end=time.monotonic()+{_SHELL_SECONDS}\n"
    "while not (p/'release').exists() and time.monotonic()<end:time.sleep(.1)\n"
    "print('HANDOFF_COMPLETED_ONCE',flush=True)\n(p/'finished').write_text('1')\n"
)
EXPECTED_SHAPE = {"fields": INVENTORY_FIELDS, "tasks": 1, "kinds": ["local_bash"], "fan_kinds": ["shell"],
                  "children": None, "tempo": "idle"}


class ProbeError(RuntimeError):
    """The probe could not establish the attested facts; the message is a reason code."""


class _Provider:
    """Synthetic Messages API: one fixed background Bash call, then plain text."""

    def __init__(self, shell_command: str) -> None:
        self.shell_command = shell_command
        self.requests: list[dict[str, Any]] = []
        self.issued = threading.Event()
        self.returned = threading.Event()
        self.completion = threading.Event()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return None

            def do_POST(self) -> None:  # noqa: N802 - http.server dispatch name
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                encoded, kind = provider.reply(json.loads(body or b"{}"), self.path)
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def reply(self, data: dict[str, Any], path: str) -> tuple[bytes, str]:
        self.requests.append({"path": path, "model": data.get("model"), "messages": len(data.get("messages", []))})
        content: list[dict[str, Any]] = [{"type": "text", "text": "SYNTHETIC_OK"}]
        reason = "end_turn"
        tools = {x.get("name") for x in data.get("tools", []) if isinstance(x, dict)}
        messages = json.dumps(data.get("messages", []))
        if "Bash" in tools and not self.issued.is_set():
            self.issued.set()
            content = [{"type": "tool_use", "id": _FIXTURE_TOOL_ID, "name": "Bash",
                        "input": {"command": self.shell_command, "description": "Synthetic handoff fixture",
                                  "run_in_background": True, "timeout": _SHELL_SECONDS * 1000}}]
            reason = "tool_use"
        elif "tool_result" in messages:
            self.returned.set()
        if "<task-notification>" in messages and _FIXTURE_TOOL_ID in messages:
            self.completion.set()
        result = {"id": "msg_fixture", "type": "message", "role": "assistant", "model": "fixture",
                  "content": content, "stop_reason": reason, "stop_sequence": None,
                  "usage": {"input_tokens": 1, "output_tokens": 1}}
        if not data.get("stream"):
            return json.dumps(result).encode(), "application/json"
        events: list[tuple[str, dict[str, Any]]] = [
            ("message_start", {"type": "message_start", "message": {**result, "content": [], "stop_reason": None}})]
        for index, block in enumerate(content):
            tool = block["type"] == "tool_use"
            start = {**block, "input": {}} if tool else {"type": "text", "text": ""}
            delta = ({"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if tool
                     else {"type": "text_delta", "text": block["text"]})
            events += [("content_block_start", {"type": "content_block_start", "index": index, "content_block": start}),
                       ("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta}),
                       ("content_block_stop", {"type": "content_block_stop", "index": index})]
        events += [("message_delta", {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None},
                                      "usage": {"output_tokens": 1}}),
                   ("message_stop", {"type": "message_stop"})]
        return "".join(f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events).encode(), \
            "text/event-stream"


def _schema(state: dict[str, Any]) -> dict[str, str]:
    return {key: type(value).__name__ for key, value in state.items()}


def observed_shape(state: dict[str, Any]) -> dict[str, Any]:
    """The inventory facts the probe compares with :data:`EXPECTED_SHAPE`."""
    detail = state.get("inFlight") or {}
    return {"fields": {key: type(detail.get(key)).__name__ for key in INVENTORY_FIELDS},
            "tasks": detail.get("tasks"), "kinds": detail.get("kinds"),
            "fan_kinds": [f.get("kind") for f in state.get("fan") or [] if isinstance(f, dict)],
            "children": state.get("children"), "tempo": state.get("tempo")}


class _Fixture:
    """Private HOME, config, project and provider for one probe run."""

    def __init__(self, binary: str) -> None:
        self.binary = binary
        self.temporary = tempfile.TemporaryDirectory(prefix="claude-handoff-probe-", dir="/tmp")
        self.root = Path(self.temporary.name).resolve()
        self.config, self.cwd = self.root / "config", self.root / "project"
        self.config.mkdir(mode=0o700)
        self.cwd.mkdir(mode=0o700)
        (self.root / "tmp").mkdir(mode=0o700)
        # Trust only the empty test-owned project; no real settings are copied, no bypass mode.
        (self.config / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "projects": {
            str(self.cwd): {"hasTrustDialogAccepted": True, "allowedTools": []}}}))
        (self.config / "settings.json").write_text(json.dumps({
            "env": {}, "apiKeyHelper": "printf synthetic-probe-key", "disableDeepLinkRegistration": "disable"}))
        script = self.cwd / "synthetic_job.py"
        script.write_text(_SHELL_SCRIPT)
        self.shell_command = shlex.join([sys.executable, str(script)])
        self.provider = _Provider(self.shell_command)
        self.env = {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}
        self.env.update(HOME=str(self.root), CLAUDE_CONFIG_DIR=str(self.config), TMPDIR=str(self.root / "tmp"),
                        ANTHROPIC_BASE_URL=f"http://127.0.0.1:{self.provider.server.server_port}",
                        ANTHROPIC_API_KEY="synthetic-probe-key", DISABLE_AUTOUPDATER="1",
                        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY="1",
                        CLAUDE_CODE_FORCE_SESSION_PERSISTENCE="1")
        self.started = False

    def command(self, arguments: list[str], timeout: float = 35, executable: str | None = None) -> ProcessResult:
        return run_argv([executable or self.binary, *arguments], cwd=self.cwd, env=self.env, timeout=timeout)

    def agents(self) -> list[dict[str, Any]]:
        result = self.command(["agents", "--json", "--all"], timeout=12)
        if result.timed_out or result.returncode:
            raise ProbeError("isolated_agents_failed")
        return json.loads(result.stdout)

    def close(self, keep: bool) -> None:
        # Every management command runs in the private config; never --all or a daemon
        # action in the person's namespace.
        (self.cwd / "release").write_text("1")
        if self.started:
            for row in self.agents():
                if row.get("kind") == "background" and row.get("id"):
                    self.command(["stop", row["id"]], timeout=20)
            stopped = self.command(["daemon", "stop", "--any"], timeout=25)
            print("isolated_daemon_stop_exit", stopped.returncode, flush=True)
        self.provider.server.shutdown()
        self.provider.server.server_close()
        self.provider.thread.join(2)
        if not keep:
            self.temporary.cleanup()


def _wait(condition: Any, timeout: float, step: float = .1) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(step)
    return bool(condition())


def _probe(fx: _Fixture, new_binary: str, state_dir: Path, record: bool) -> None:
    host = HostProbe(anchor_labels=(), tmux_socket="mp-probe-" + fx.root.name[-8:])
    version = fx.command(["--version"], timeout=15)
    print("fixture_version", version.stdout.decode().strip(), flush=True)
    # No prompt: an empty background session must be attachable without a seed message.
    result = fx.command(["--bg", "--model", "fixture", "--permission-mode", "default"])
    print("empty_background_exit", result.returncode, flush=True)
    fx.started = True
    rows = fx.agents()
    print("isolated_rows", json.dumps([{k: r.get(k) for k in ("id", "kind", "state", "status", "pid", "sessionId")}
                                       for r in rows]), flush=True)
    if result.timed_out or result.returncode:
        raise ProbeError("empty_background_start_failed")
    for row in rows:
        fx.command(["stop", row["id"]], timeout=20)
    result = fx.command(["--bg", "--model", "fixture", "--permission-mode", "default", "--tools", "Bash",
                         "--allowedTools", f"Bash({fx.shell_command})", "--", "Run the synthetic handoff fixture."])
    print("work_session_start_exit", result.returncode, flush=True)
    if not _wait(lambda: (fx.cwd / "executions").exists(), 20):
        print("request_shapes", json.dumps(fx.provider.requests), flush=True)
        raise ProbeError("fixture_shell_not_started")
    shell_pid = int((fx.cwd / "executions").read_text().strip())
    jobs = [r for r in fx.agents() if r.get("kind") == "background" and r.get("state") not in ("stopped", "failed")]
    if len(jobs) != 1:
        raise ProbeError("fixture_job_ambiguous")
    job = jobs[0]
    if not fx.provider.returned.wait(10):
        raise ProbeError("fixture_tool_result_not_received")
    before = job.get("pid")
    state_path = fx.config / "jobs" / job["id"] / "state.json"
    before_state = json.loads(state_path.read_text())
    print("before_task_inventory", before_state.get("inFlight"), flush=True)
    print("before_worker_executable", host.executable_path(before) == fx.binary,
          "cliVersion", before_state.get("cliVersion"), flush=True)
    fixture_version = version.stdout.decode().strip().split()[0]
    # Observation, not trust: it becomes an attestation only if the handoff below passes.
    shape = observed_shape(before_state)
    print("inventory_shape_matches", shape == EXPECTED_SHAPE, json.dumps(shape), flush=True)
    if shape != EXPECTED_SHAPE:
        raise ProbeError("inventory_shape_unexpected")
    managed = fx.root / "managed"
    write_attestation(managed, fixture_version, _schema(before_state), shape["fields"])
    controller = SessionController(ClaudeCLI(new_binary, env=fx.env, cwd=fx.cwd), state_dir=managed,
                                   timeout=20, host=host)
    target_version = controller.cli.version()
    cross = new_binary != fx.binary
    print("handoff_binary_version", target_version, "cross_version", cross, flush=True)
    decisions = [r for r in controller.inspect() if r.get("job_id") == job["id"]]
    decision = decisions[0].get("decision") if decisions else None
    print("managed_decision", decision, decisions[0].get("reason") if decisions else None, flush=True)
    if not cross:
        # Same version: the controller rightly refuses a no-op move, so the official
        # respawn is exercised directly and judged by the same facts below.
        if decision != "current":
            raise ProbeError("same_version_worker_not_current")
        try:
            controller.bump(job["id"])
        except SessionError as exc:
            if str(exc) != "worker_already_on_target_version":
                raise
        else:
            raise ProbeError("controller_moved_a_current_worker")
        controller.cli.run(["respawn", job["id"]], timeout=45)
        verified: dict[str, Any] = {"phase": "official_respawn_same_version",
                                    "old_executable": host.executable_path(before)}
    else:
        if decision != "eligible_for_explicit_handoff":
            raise ProbeError("cross_version_worker_not_eligible")
        deadline = time.monotonic() + 15
        while True:
            try:
                verified = controller.bump(job["id"])
                break
            except SessionError as exc:
                if (str(exc) not in ("foreground_turn_or_prompt_active", "session_changed_before_handoff")
                        or time.monotonic() >= deadline):
                    print("diag_transaction", json.dumps(read_object(controller.root / (job["id"] + ".json"))),
                          flush=True)
                    raise
                time.sleep(.2)
        print("managed_respawn_phase", verified["phase"], flush=True)
    os.kill(shell_pid, 0)
    current: list[dict[str, Any]] = []

    def replaced() -> bool:
        nonlocal current
        current = [r for r in fx.agents() if r.get("id") == job["id"]]
        return bool(current and current[0].get("pid") and current[0].get("pid") != before)

    if not _wait(replaced, 15):
        raise ProbeError("new_worker_not_verified")
    if len(current) != 1 or current[0].get("sessionId") != job["sessionId"]:
        raise ProbeError("session_identity_changed")
    if (fx.cwd / "executions").read_text().splitlines() != [str(shell_pid)]:
        raise ProbeError("background_command_replayed")
    (fx.cwd / "release").write_text("1")
    if not fx.provider.completion.wait(20):
        raise ProbeError("completion_not_delivered_to_replacement")
    if not _wait(lambda: (fx.cwd / "finished").exists(), 3):
        raise ProbeError("background_command_did_not_finish")
    # The task notification points at the output file; verify the output independently.
    project_key = "".join(c if c.isalnum() else "-" for c in str(fx.cwd))
    task_dir = Path("/private/tmp") / f"claude-{os.getuid()}" / project_key / job["sessionId"] / "tasks"
    outputs = task_dir.glob("*.output")
    if not any("HANDOFF_COMPLETED_ONCE" in p.read_text(errors="replace") for p in outputs):
        raise ProbeError("handed_off_output_missing")
    after_state = json.loads(state_path.read_text())
    after_exe = host.executable_path(current[0]["pid"])
    print(json.dumps({"same_session": True, "same_background_pid": True, "executions": 1,
                      "completion_delivered": True, "cross_version": cross,
                      "worker_pid_before": before, "worker_pid_after": current[0].get("pid"),
                      "target_version": target_version, "transaction_phase": verified["phase"],
                      "worker_runs_new_binary": after_exe == new_binary,
                      "state_schema_unchanged": _schema(after_state) == _schema(before_state),
                      "inventory_keys_unchanged": sorted(after_state.get("inFlight") or {})
                      == sorted(before_state.get("inFlight") or {})}), flush=True)
    if record:
        # Only the fixture binary's writing was observed with a live shell and preserved.
        path = write_attestation(state_dir, fixture_version, _schema(before_state), shape["fields"])
        print("attested_inventory_writer", fixture_version, str(path), flush=True)


def run_probe(binary: str, new_binary: str | None, state_dir: Path, *, keep_fixture: bool = False,
              record: bool = False) -> int:
    """Run the probe; exit 0 when every fact held (and the attestation was recorded if asked)."""
    resolved = str(Path(binary).resolve())
    target = str(Path(new_binary).resolve()) if new_binary else resolved
    if not shutil.which(resolved):
        print("probe_failed binary_not_executable", flush=True)
        return 1
    os.umask(0o077)
    fx = _Fixture(resolved)
    fx.provider.thread.start()
    try:
        _probe(fx, target, Path(state_dir), record)
        return 0
    except (ProbeError, SessionError, OSError, ValueError) as exc:
        print("probe_failed", str(exc) or type(exc).__name__, flush=True)
        return 1
    finally:
        try:
            fx.close(keep_fixture)
        except (ProbeError, OSError, ValueError) as exc:
            print("probe_cleanup_failed", str(exc) or type(exc).__name__, flush=True)

