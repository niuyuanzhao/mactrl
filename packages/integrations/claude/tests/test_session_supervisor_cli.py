"""``claude-session-supervisor`` end to end: a fake official ``claude`` executable, private tmux sockets.

The fake CLI keeps its roster in a JSON file and logs every argv. Row pids are above
macOS PID_MAX, so executable and responsibility lookups never reach a real process. A
stub ``ps`` reports an empty process table, so no real ``claude attach`` client or
worker is ever asked for its version. Anchor labels are empty (no ``launchctl``), and
the explainer recycle goes to a loopback recorder or a dead port.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

PLATFORM = Path(__file__).resolve().parents[4]

from mpclaude.session_supervisor import main, respawn_sessions  # noqa: E402
from mpclaude.session_supervisor_host import HostProbe, anchor_labels_from, app_name, host_from_env, tmux_literal  # noqa: E402
from mpclaude.session_supervisor_state import INVENTORY_FIELDS  # noqa: E402
from mpcore.process import ProcessResult  # noqa: E402

TMUX = shutil.which("tmux")
NO_SUCH_PID = 100000          # above macOS PID_MAX: no live process can own it
VERSION = "2.1.288"
PYTHONPATH = os.pathsep.join(
    [str(PLATFORM / "packages" / name / "src") for name in ("core", "transcripts")]
    + [str(PLATFORM / "packages" / "integrations" / "claude" / "src")])

FAKE_CLAUDE = r'''
import json, os, sys, time, uuid
from pathlib import Path
args = sys.argv[1:]
state_path = os.environ.get("FAKE_CLAUDE_STATE")
log = os.environ.get("FAKE_CLAUDE_LOG")
if log:
    with open(log, "a") as out:
        out.write(json.dumps(args) + "\n")
state = json.loads(Path(state_path).read_text()) if state_path else {"rows": []}
def save():
    if state_path:
        Path(state_path).write_text(json.dumps(state))
if args == ["--version"]:
    print(state.get("version", "2.1.288") + " (Claude Code)")
elif args == ["agents", "--json", "--all"]:
    print(json.dumps(state["rows"]))
elif args == ["daemon", "status"]:
    if not state.get("daemon"):
        print("no daemon running", file=sys.stderr); sys.exit(1)
    print("version: %s\npid: %s" % (state["daemon"]["version"], state["daemon"]["pid"]))
elif args[:1] == ["--bg"]:
    if state.get("untrusted") or not state_path or "--model" in args:
        print("Workspace not trusted. Run `claude` in the folder once and accept the trust prompt, then retry.",
              file=sys.stderr); sys.exit(1)
    sid = args[args.index("--resume") + 1] if "--resume" in args else str(uuid.uuid4())
    short = uuid.uuid4().hex[:8]
    state["rows"].append({"kind": "background", "id": short, "sessionId": sid, "status": "idle",
                          "state": "working", "pid": 100001 + len(state["rows"]), "cwd": os.getcwd()})
    save()
    print("backgrounded · %s (idle — send a prompt to start)" % short)
elif args[:1] == ["attach"]:
    time.sleep(float(os.environ.get("FAKE_ATTACH_SECONDS", "0")))
elif args[:1] == ["stop"]:
    for row in state["rows"]:
        if row["id"] == args[1]:
            row["state"], row["pid"] = "stopped", None
    save()
elif args == ["--resume"]:
    print("interactive picker")
else:
    sys.exit(91)
'''


def _write(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o700)
    return path


class Fixture:
    """Fake ``claude``, stub ``ps``, isolated HOME/config/state, and helpers to run the entry point."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        self.config = root / "home" / ".claude"
        self.config.mkdir(parents=True)
        self.state_dir = root / "state"
        self.project = root / "project dir"
        self.project.mkdir()
        self.roster = root / "roster.json"
        self.log = root / "claude.jsonl"
        self.ps_log = root / "ps.jsonl"
        self.claude = _write(self.bin / "claude", "#!" + sys.executable + "\n" + FAKE_CLAUDE)
        _write(self.bin / "ps", "#!" + sys.executable + "\nimport json,os,sys\n"
               "open(os.environ['FAKE_PS_LOG'],'a').write(json.dumps(sys.argv[1:])+'\\n')\n")
        self.save({"rows": []})
        if TMUX:
            # Only tmux from the host: the directory that holds it also holds the real claude.
            (self.bin / "tmux").symlink_to(TMUX)
        self.env = {
            "HOME": str(root / "home"), "CLAUDE_CONFIG_DIR": str(self.config), "PYTHONPATH": PYTHONPATH,
            "PATH": os.pathsep.join([str(self.bin), "/usr/bin", "/bin"]),
            "FAKE_CLAUDE_STATE": str(self.roster), "FAKE_CLAUDE_LOG": str(self.log), "FAKE_PS_LOG": str(self.ps_log),
            "MPCLAUDE_ANCHOR_LABELS": "", "MPCLAUDE_TMUX_SOCKET": "mp-test-unused-" + uuid.uuid4().hex[:8],
            "LANG": "en_US.UTF-8",
        }

    def save(self, state: dict[str, Any]) -> None:
        self.roster.write_text(json.dumps(state))

    def attest(self, version: str = VERSION) -> None:
        directory = self.state_dir / "inventory-attested"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{version}.json").write_text(json.dumps({"version": version, "inventory_fields": INVENTORY_FIELDS}))

    def commands(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def run(self, *args: str, extra_env: dict[str, str] | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
        argv = [sys.executable, "-m", "mpclaude.session_supervisor", "--binary", str(self.claude),
                "--state-dir", str(self.state_dir), *args]
        return subprocess.run(argv, env={**self.env, **(extra_env or {})}, cwd=self.root, capture_output=True,
                              text=True, timeout=timeout, check=False)

    @staticmethod
    def events(result: subprocess.CompletedProcess) -> list[dict[str, Any]]:
        found = []
        for line in result.stdout.splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and "event" in value:
                found.append(value)
        return found


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


@pytest.fixture
def private_tmux():
    if not TMUX:
        pytest.skip("tmux is not installed")
    socket_name = "mp-test-" + uuid.uuid4().hex[:10]
    clean = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp"), "TERM": "xterm-256color"}

    def tmux(*args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run([TMUX, "-L", socket_name, "-f", "/dev/null", *args], env=clean, capture_output=True,
                              text=True, timeout=15, check=check)

    try:
        yield socket_name, tmux
    finally:
        tmux("kill-server", check=False)


# Entry ---------------------------------------------------------------------------------

def test_enter_new_attaches_the_pane_and_names_its_window(fx: Fixture, private_tmux) -> None:
    socket_name, tmux = private_tmux
    done = fx.root / "done"
    inner = " ".join(["env"] + [f"{k}={json.dumps(v)}" for k, v in fx.env.items()] + [
        json.dumps(sys.executable), "-m", "mpclaude.session_supervisor", "--binary", json.dumps(str(fx.claude)),
        "--state-dir", json.dumps(str(fx.state_dir)), "enter", "--cwd", json.dumps(str(fx.project)), "--mode", "new",
        f"; echo $? > {json.dumps(str(done))}"])
    tmux("new-session", "-d", "-s", "t", "-x", "120", "-y", "30", inner)
    deadline = time.monotonic() + 45
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(.2)
    assert done.exists(), tmux("capture-pane", "-p", "-t", "t", check=False).stdout
    assert done.read_text().strip() == "0"
    rows = json.loads(fx.roster.read_text())["rows"]
    assert len(rows) == 1 and rows[0]["cwd"] == str(fx.project.resolve())
    commands = fx.commands()
    assert ["--bg"] in commands and ["attach", rows[0]["id"]] in commands
    assert ["--bg", "--session-id"] not in [c[:2] for c in commands]
    # The pinned copy, not the installed path, ran the launch.
    assert list((fx.state_dir / "versions").glob(f"{VERSION}-*/claude"))


def test_enter_records_the_session_id_on_the_pane_window(fx: Fixture, private_tmux) -> None:
    socket_name, tmux = private_tmux
    done = fx.root / "done"
    env = {**fx.env, "FAKE_ATTACH_SECONDS": "3"}
    inner = " ".join(["env"] + [f"{k}={json.dumps(v)}" for k, v in env.items()] + [
        json.dumps(sys.executable), "-m", "mpclaude.session_supervisor", "--binary", json.dumps(str(fx.claude)),
        "--state-dir", json.dumps(str(fx.state_dir)), "enter", "--cwd", json.dumps(str(fx.project)), "--mode", "new",
        f"; echo $? > {json.dumps(str(done))}; sleep 30"])
    tmux("new-session", "-d", "-s", "t", inner)
    deadline = time.monotonic() + 45
    sid = ""
    while time.monotonic() < deadline and not sid:
        sid = tmux("show-options", "-w", "-v", "-t", "t:0", "@sid", check=False).stdout.strip()
        time.sleep(.2)
    rows = json.loads(fx.roster.read_text())["rows"]
    assert rows and sid == rows[0]["sessionId"]


def test_enter_resume_without_id_runs_the_official_picker(fx: Fixture) -> None:
    result = fx.run("enter", "--cwd", str(fx.project), "--mode", "resume")
    assert result.returncode == 0, result.stderr
    assert "interactive picker" in result.stdout
    assert fx.commands() == [["--resume"]]


def test_enter_resume_attaches_to_the_live_owner_without_launching(fx: Fixture) -> None:
    sid = str(uuid.uuid4())
    fx.save({"rows": [{"kind": "background", "id": "abcdef12", "sessionId": sid, "status": "idle",
                       "state": "working", "pid": NO_SUCH_PID}]})
    result = fx.run("enter", "--cwd", str(fx.project), "--mode", "resume", "--session-id", sid)
    assert result.returncode == 0, result.stdout + result.stderr
    commands = fx.commands()
    assert ["attach", "abcdef12"] in commands and not any(c[:1] == ["--bg"] for c in commands)


def test_enter_refusals_are_reported_with_the_cli_words(fx: Fixture) -> None:
    result = fx.run("enter", "--cwd", str(fx.root / "missing"), "--mode", "new")
    assert result.returncode == 1
    assert fx.events(result) == [{"event": "session_handoff_blocked", "reason": "working_directory_missing"}]
    sid = str(uuid.uuid4())
    fx.save({"rows": [{"kind": "interactive", "id": None, "sessionId": sid, "status": "idle", "pid": NO_SUCH_PID}]})
    result = fx.run("enter", "--cwd", str(fx.project), "--mode", "resume", "--session-id", sid)
    assert result.returncode == 1
    assert fx.events(result)[-1]["reason"] == "interactive_session_requires_its_own_bg_handoff"
    assert main(["enter", "--cwd", "/", "--mode", "sideways"]) == 2


# Read-only commands --------------------------------------------------------------------

def test_check_is_read_only_and_exit_3_means_unattested(fx: Fixture) -> None:
    fx.save({"rows": [{"kind": "interactive", "sessionId": str(uuid.uuid4()), "status": "idle", "pid": NO_SUCH_PID}]})
    result = fx.run("check")
    assert result.returncode == 3
    events = [e["event"] for e in fx.events(result)]
    assert events == ["inventory_attestation_missing", "session_upgrade_pending"]
    fx.attest()
    result = fx.run("check")
    assert result.returncode == 0 and [e["event"] for e in fx.events(result)] == ["session_upgrade_pending"]
    assert not any(c[:1] in (["respawn"], ["--bg"], ["stop"]) for c in fx.commands())
    assert not (fx.state_dir / "versions").exists()


def test_check_reports_a_stopped_drainer_with_its_restart_command(fx: Fixture) -> None:
    import hashlib

    fx.attest()
    assert not (fx.state_dir / "sessions").exists()
    # Read-only check must not create sessions/ or pending.json on disk.
    assert fx.run("check").returncode == 0
    assert not (fx.state_dir / "sessions").exists()
    root = fx.state_dir / "sessions" / hashlib.sha256(str(fx.config.resolve()).encode()).hexdigest()[:16]
    root.mkdir(parents=True, exist_ok=True)
    (root / "drain.json").write_text(json.dumps({"result": "deadline", "pending": {"abcdef12": "queued_input_pending"},
                                                 "failed": {}}))
    result = fx.run("check")
    stopped = [e for e in fx.events(result) if e["event"] == "drain_stopped"]
    assert stopped and stopped[0]["restart"] == "claude-session-supervisor drain --start"
    assert not (root / "pending.json").exists()


def test_status_renders_windows_from_the_menu_tmux(fx: Fixture, private_tmux) -> None:
    socket_name, tmux = private_tmux
    sid = str(uuid.uuid4())
    fx.save({"rows": [{"kind": "background", "id": "abcdef12", "sessionId": sid, "status": "busy", "state": "working",
                       "pid": NO_SUCH_PID, "cwd": "/work/demo"},
                      {"kind": "background", "id": "12345678", "sessionId": str(uuid.uuid4()), "status": "idle",
                       "state": "blocked", "pid": None}]})
    tmux("new-session", "-d", "-s", "code", "sleep 60")
    tmux("new-window", "-t", "code", "sleep 60")
    tmux("set-option", "-w", "-t", "code:1", "@sid", sid)
    result = fx.run("--tmux-socket", socket_name, "status")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == "Claude 会话:1 个在跑(另有 1 个空会话,没开始,不占进程)"
    assert "窗口 1" in lines[1] and "demo abcdef12" in lines[1] and "忙" in lines[1]
    assert "待搬:没有" in result.stdout
    assert ["-xo", "pid=,command="] in [json.loads(x) for x in fx.ps_log.read_text().splitlines()]
    assert not any(c[:1] in (["respawn"], ["--bg"]) for c in fx.commands())


def test_unattested_names_the_installed_writer(fx: Fixture) -> None:
    result = fx.run("unattested")
    assert result.returncode == 0
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        {"version": VERSION, "binary": str(fx.claude.resolve())}]
    fx.attest()
    assert fx.run("unattested").stdout == ""


def test_bump_requires_a_running_background_session(fx: Fixture) -> None:
    fx.attest()
    result = fx.run("bump", "12345678")
    assert result.returncode == 1
    assert fx.events(result)[-1] == {"event": "session_handoff_blocked", "reason": "running_background_session_required"}
    assert not any(c[:1] == ["respawn"] for c in fx.commands())


def test_drain_start_detaches_and_the_drainer_finishes(fx: Fixture) -> None:
    fx.attest()
    result = fx.run("drain", "--start", "--until", "20")
    assert result.returncode == 0, result.stdout + result.stderr
    started = fx.events(result)[0]
    assert started["event"] == "drain_started" and started["route"] == "direct"
    record = Path(started["log"]).with_name("drain.json")
    deadline = time.monotonic() + 30
    pid = None
    try:
        while time.monotonic() < deadline:
            if record.exists():
                data = json.loads(record.read_text())
                pid = data.get("pid")
                if data.get("result"):
                    break
            time.sleep(.2)
        assert json.loads(record.read_text())["result"] == "done"
    finally:
        if pid:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            else:
                try:
                    os.killpg(pid, signal.SIGTERM)       # the drainer leads its own session
                except ProcessLookupError:
                    pass
    assert (Path(started["log"]).stat().st_mode & 0o777) == 0o600


def test_drain_refuses_an_unattested_target(fx: Fixture) -> None:
    result = fx.run("drain", "--until", "1")
    assert result.returncode == 3
    record = next((fx.state_dir / "sessions").glob("*/drain.json"))
    assert json.loads(record.read_text())["result"] == "target_unattested"


# Respawn flow --------------------------------------------------------------------------

class _Recorder(BaseHTTPRequestHandler):
    calls: list[tuple[str, Any]] = []

    def log_message(self, *args: Any) -> None:
        return None

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        _Recorder.calls.append((self.path, body))
        data = json.dumps({"ok": True, "recycled": True, "waited_for_turn": False}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def recorder():
    _Recorder.calls = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", _Recorder.calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def _dead_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


INTERACTIVE = {"rows": [{"kind": "interactive", "pid": NO_SUCH_PID, "status": "idle",
                         "sessionId": "12345678-1234-1234-1234-123456789abc", "cwd": "/synthetic"}]}


def test_default_respawn_never_touches_an_idle_interactive_session(fx: Fixture, recorder) -> None:
    url, calls = recorder
    fx.attest()
    fx.save(INTERACTIVE)
    result = fx.run("respawn", "--wait", "0", "--workspace-url", url)
    assert result.returncode == 0, result.stdout + result.stderr
    events = [e["event"] for e in fx.events(result)]
    assert "interactive_sessions_not_transferable" in events and "explainer_recycled" in events
    assert "session_worker_replaced" not in events and "drain_started" not in events
    assert not any(c[:1] == ["respawn"] for c in fx.commands())
    assert calls == [("/api/explain/runtime/recycle", {"wait_seconds": 0.0})]
    assert not list(fx.state_dir.glob("attest-*.log"))
    # Process scans went to the stub: the real process table was never read.
    assert ["-xo", "pid=,command="] in [json.loads(x) for x in fx.ps_log.read_text().splitlines()]


def test_respawn_survives_an_unreachable_workspace_and_says_so(fx: Fixture) -> None:
    fx.attest()
    fx.save(INTERACTIVE)
    result = fx.run("respawn", "--wait", "0", "--workspace-url", f"http://127.0.0.1:{_dead_port()}")
    assert result.returncode == 0
    assert "explainer_recycle_unavailable" in [e["event"] for e in fx.events(result)]
    result = fx.run("respawn", "--wait", "0", "--workspace-url", "http://192.0.2.1:8850")
    assert [e for e in fx.events(result) if e["event"] == "explainer_recycle_refused"]


def test_check_and_dry_run_never_respawn_or_contact_the_workspace(fx: Fixture, recorder) -> None:
    url, calls = recorder
    fx.attest()
    fx.save(INTERACTIVE)
    result = fx.run("respawn", "--check", "--workspace-url", url)
    assert result.returncode == 0 and "session_upgrade_pending" in [e["event"] for e in fx.events(result)]
    result = fx.run("respawn", "--session", "12345678", "--workspace-url", url, extra_env={"CLAUDE_RESPAWN_DRY_RUN": "1"})
    assert result.returncode == 0
    assert calls == []
    assert not any(c[:1] == ["respawn"] for c in fx.commands())
    assert not (fx.state_dir / "versions").exists()


def test_unattested_version_runs_the_isolated_probe_and_stays_read_only(fx: Fixture) -> None:
    fx.save(INTERACTIVE)
    result = fx.run("respawn", "--wait", "0", "--workspace-url", f"http://127.0.0.1:{_dead_port()}", timeout=180)
    assert result.returncode == 3, result.stdout + result.stderr
    events = [e["event"] for e in fx.events(result)]
    assert "inventory_attestation_missing" in events and "inventory_attestation_failed" in events
    assert not any(c[:1] == ["respawn"] for c in fx.commands())
    logs = sorted(fx.state_dir.glob("attest-*.log"))
    assert [p.name for p in logs] == [f"attest-{VERSION}.log"]
    assert logs[0].stat().st_mode & 0o777 == 0o600
    assert "probe_failed" in logs[0].read_text()
    assert not (fx.state_dir / "inventory-attested").exists()


def test_respawn_check_reports_unattested_readonly_without_running_probe_or_writing_logs(fx: Fixture) -> None:
    fx.save(INTERACTIVE)
    result = fx.run("respawn", "--check", "--workspace-url", f"http://127.0.0.1:{_dead_port()}")
    assert result.returncode == 3, result.stdout + result.stderr
    events = [e["event"] for e in fx.events(result)]
    assert "inventory_attestation_needed" in events
    assert "inventory_attestation_missing" in events
    assert "inventory_attestation_failed" not in events
    assert not list(fx.state_dir.glob("attest-*.log"))
    assert not (fx.state_dir / "inventory-attested").exists()
    assert not (fx.state_dir / "versions").exists()
    assert not (fx.state_dir / "sessions").exists()


def test_pf05_respawn_check_writes_zero_pending_or_lock_files(fx: Fixture) -> None:
    """PF-05: respawn --check and check must perform zero disk writes (no sessions dir, pending.json, or lock)."""
    import hashlib

    fx.attest()
    fx.save(INTERACTIVE)
    assert not (fx.state_dir / "sessions").exists()

    res_fresh = fx.run("respawn", "--check", "--workspace-url", f"http://127.0.0.1:{_dead_port()}")
    assert res_fresh.returncode == 0, res_fresh.stdout + res_fresh.stderr
    assert not (fx.state_dir / "sessions").exists()

    # Even when the hashed session directory already exists, --check never writes pending.json or .pending.json.lock.
    session_root = fx.state_dir / "sessions" / hashlib.sha256(str(fx.config.resolve()).encode()).hexdigest()[:16]
    session_root.mkdir(parents=True, exist_ok=True)
    res_existing = fx.run("respawn", "--check", "--workspace-url", f"http://127.0.0.1:{_dead_port()}")
    assert res_existing.returncode == 0, res_existing.stdout + res_existing.stderr
    assert list(session_root.iterdir()) == []



def test_explicit_session_cannot_fall_back_to_a_pane_kill(fx: Fixture) -> None:
    fx.attest()
    fx.save(INTERACTIVE)
    result = fx.run("respawn", "--session", "12345678")
    assert result.returncode == 1
    assert "running_background_session_required" in result.stdout
    assert not any(c[:1] == ["respawn"] for c in fx.commands())


def test_invalid_respawn_argument_is_not_silently_ignored(fx: Fixture) -> None:
    result = fx.run("respawn", "--all")
    assert result.returncode == 2 and fx.commands() == []
    assert respawn_sessions(["--all"]) == 2


# Host probe ----------------------------------------------------------------------------

def test_host_probe_reads_the_menu_tmux_and_runs_inside_it(private_tmux, tmp_path: Path) -> None:
    socket_name, tmux = private_tmux
    sid = str(uuid.uuid4())
    tmux("new-session", "-d", "-s", "code", "sleep 60")
    tmux("set-option", "-w", "-t", "code:0", "@sid", sid)
    host = HostProbe(anchor_labels=(), tmux_socket=socket_name, tmux_bin=TMUX)
    assert host.window_sids() == {sid: ["0"]}
    assert isinstance(host.tmux_server_pid(), int)
    marker = tmp_path / "ran #here"
    result = host.run_shell(["/bin/sh", "-c", 'printf ok > "$1"', "sh", str(marker)], cwd=str(tmp_path),
                            stderr_to_stdout=True, timeout=15)
    assert result.returncode == 0 and marker.read_text() == "ok"
    assert HostProbe(anchor_labels=(), tmux_socket="mp-test-none-" + uuid.uuid4().hex[:6], tmux_bin=TMUX).window_sids() == {}


def test_host_probe_parses_launchd_and_ps_without_touching_them() -> None:
    outputs = {
        "launchctl": b"gui/501/org.example.tmux = {\n\tstate = running\n\tpid = 4321\n}\n",
        "ps": b"  10 /opt/example/claude attach abcdef12\n  11 /bin/zsh\n bad line\n",
    }
    seen = []

    def runner(argv, **kwargs):
        seen.append(argv)
        key = "launchctl" if argv[0].endswith("launchctl") else "ps"
        return ProcessResult(argv=list(argv), returncode=0, stdout=outputs[key], stderr=b"", timed_out=False,
                             duration_ms=0)

    host = HostProbe(anchor_labels=("org.example.tmux",), tmux_socket="unused", ps_bin="/fake/ps",
                     plist_dir=Path("/nonexistent"), runner=runner)
    assert host.anchor_pids() == {4321}
    assert host.commands() == {10: ["/opt/example/claude", "attach", "abcdef12"], 11: ["/bin/zsh"]}
    assert seen[0][-1].endswith("/org.example.tmux") and seen[-1] == ["/fake/ps", "-xo", "pid=,command="]
    assert host.executable_path(os.getpid()) == os.path.realpath(sys.executable)
    assert host.executable_path(NO_SUCH_PID) is None and host.executable_path("1") is None


def test_host_settings_come_from_the_environment() -> None:
    assert anchor_labels_from({}) == (
        "org.macos-platform.tmux",
        "org.macos-platform.workspace",
        "com.local.workspace-tmux",
        "com.local.workspace",
        "com.local.macosconfigs-tmux",
    )
    assert anchor_labels_from({"MPCLAUDE_ANCHOR_LABELS": ""}) == ()
    assert anchor_labels_from({"MPCLAUDE_ANCHOR_LABELS": "a.b, c.d ,"}) == ("a.b", "c.d")
    host = host_from_env({"MPCLAUDE_TMUX_SOCKET": "menu", "MPCLAUDE_ANCHOR_LABELS": "x.y"})
    assert (host.tmux_socket, host.anchor_labels) == ("menu", ("x.y",))
    assert app_name("/Applications/Example Host.app/Contents/MacOS/example-host") == "Example Host"
    assert app_name("/usr/bin/tmux") is None
    assert tmux_literal("/a#b") == "/a##b"


def test_host_probe_fails_closed_on_bad_labels_and_launchctl_errors() -> None:
    from mpclaude.session_supervisor_state import SessionError

    def failing(argv, **kwargs):
        return ProcessResult(argv=list(argv), returncode=5, stdout=b"", stderr=b"Input/output error", timed_out=False,
                             duration_ms=0)

    def missing(argv, **kwargs):
        return ProcessResult(argv=list(argv), returncode=113, stdout=b"",
                             stderr=b"Could not find service \"x\" in domain for user gui: 501", timed_out=False,
                             duration_ms=0)

    with pytest.raises(SessionError, match="anchor_label_invalid"):
        HostProbe(anchor_labels=("bad label",), runner=missing, plist_dir=Path("/nonexistent")).anchor_pids()
    with pytest.raises(SessionError, match="anchor_lookup_failed"):
        HostProbe(anchor_labels=("org.example.tmux",), runner=failing, plist_dir=Path("/nonexistent")).anchor_pids()
    assert HostProbe(anchor_labels=("org.example.tmux",), runner=missing, plist_dir=Path("/nonexistent")).anchor_pids() == set()


def test_process_titles_keep_a_claude_path_with_spaces_whole() -> None:
    from mpclaude.session_supervisor_host import split_command
    pinned = "/state/Application Support/mpclaude/supervisor/versions/2.1.288-ab/claude"
    assert split_command(f"{pinned} attach abcdef12") == [pinned, "attach", "abcdef12"]
    assert split_command("claude bg-spare") == ["claude", "bg-spare"]
    assert split_command("/opt/mpclaude/bin/tool --flag") == ["/opt/mpclaude/bin/tool", "--flag"]
    assert split_command("/usr/bin/zsh -l") == ["/usr/bin/zsh", "-l"]

    def runner(argv, **kwargs):
        out = f"  10 {pinned} attach abcdef12\n  11 {pinned} daemon run\n".encode()
        return ProcessResult(argv=list(argv), returncode=0, stdout=out, stderr=b"", timed_out=False, duration_ms=0)

    host = HostProbe(anchor_labels=(), ps_bin="/fake/ps", runner=runner)
    assert host.commands() == {10: [pinned, "attach", "abcdef12"], 11: [pinned, "daemon", "run"]}
