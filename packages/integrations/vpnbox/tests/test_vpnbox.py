"""vpnbox parity: profiles, DNS hijack, relay, control port, cooldown ladder, redial gate, secrets, runbook."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

import pytest

from mpcore.launchd import ServiceSpec, render_plist_bytes
from mpcore.process import ProcessResult

from mpcontainers.lifecycle import inputs_digest
from vpnbox import daemon, forward, manage

PROFILES = """# name | server | group | prefix | targets | description
alpha | https://vpn.example.invalid | GENERAL | 192.0.2 | login.example.invalid:22,login.example.invalid:80,data.example.invalid:22 | Alpha
beta | https://vpn2.example.invalid | | 10.0.2 | other.example.invalid:22 | Beta
dupname | https://x.example.invalid | | 198.51.100 | z.example.invalid:22 | first
dupname | https://x.example.invalid | | 203.0.113 | y.example.invalid:22 | duplicate name
prefix | https://x.example.invalid | | 192.0.2 | w.example.invalid:22 | duplicate prefix
host | https://x.example.invalid | | 203.0.114 | login.example.invalid:443 | duplicate host
"""


@pytest.fixture
def profiles_file(tmp_path: Path) -> Path:
    path = tmp_path / "profiles.conf"
    path.write_text(PROFILES, encoding="utf-8")
    return path


def test_profiles_assign_aliases_ports_and_reject_collisions(profiles_file: Path) -> None:
    profiles = daemon.load_profiles(str(profiles_file))
    assert [p.name for p in profiles] == ["alpha", "beta", "dupname"]
    alpha, beta, first = profiles
    assert alpha.aliases == {"login.example.invalid": "192.0.2.1", "data.example.invalid": "192.0.2.2"}
    assert alpha.container == "vpnbox-alpha"
    assert alpha.container_fwds == ("20001:login.example.invalid:22,20002:login.example.invalid:80,"
                                    "20003:data.example.invalid:22")
    ports = [f[2] for p in profiles for f in p.fwds]
    assert ports == [20001, 20002, 20003, 20004, 20005] and len(set(ports)) == len(ports)
    assert set(alpha.aliases.values()).isdisjoint(beta.aliases.values())
    assert first.desc == "first"


def _query(name: str, qtype: int) -> bytes:
    body = b"".join(bytes([len(x)]) + x.encode() for x in name.split(".")) + b"\x00"
    return b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + body + qtype.to_bytes(2, "big") + b"\x00\x01"


def test_dns_reply_answers_hijacked_a_records_only() -> None:
    table = {"login.example.invalid": "192.0.2.1"}
    a = daemon.dns_reply(_query("Login.Example.Invalid", 1), table)
    assert a[:2] == b"\x12\x34" and a[-4:] == bytes([192, 0, 2, 1]) and a[7] == 1
    aaaa = daemon.dns_reply(_query("login.example.invalid", 28), table)
    assert aaaa[3] & 0x0F == 0 and aaaa[7] == 0
    nx = daemon.dns_reply(_query("public.example.invalid", 1), table)
    assert nx[3] & 0x0F == 3
    assert daemon.dns_reply(b"short", table) is None


def _free_port(kind: int = socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_dns_alive_requires_a_real_answer(monkeypatch) -> None:
    port = _free_port(socket.SOCK_DGRAM)
    monkeypatch.setattr(daemon, "DNS_PORT", port)
    hijack = daemon.Hijack({"login.example.invalid": "192.0.2.1"})
    assert hijack.dns_alive() is False
    responder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    responder.bind(("127.0.0.1", port))

    def serve() -> None:
        data, addr = responder.recvfrom(512)
        responder.sendto(daemon.dns_reply(data, hijack.table), addr)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert hijack.dns_alive() is True
    finally:
        thread.join(timeout=2)
        responder.close()


def test_scutil_resolver_uses_numeric_port_and_supplemental_match() -> None:
    script = daemon.scutil_resolver_script("login.example.invalid", "State:/Network/Service/vpnbox-0/DNS", 15353)
    assert "d.add ServerPort # 15353" in script
    assert "d.add SupplementalMatchDomains * login.example.invalid" in script
    assert script[-1] == "set State:/Network/Service/vpnbox-0/DNS"


def test_hosts_fallback_block_is_added_and_removed_without_touching_other_lines(tmp_path: Path, monkeypatch) -> None:
    hosts = tmp_path / "hosts"
    original = "127.0.0.1 localhost\n# keep me\n"
    hosts.write_text(original)
    monkeypatch.setattr(daemon, "HOSTS", str(hosts))
    monkeypatch.setattr(daemon, "HOSTS_BAK_DIR", str(tmp_path))
    monkeypatch.setattr(daemon, "TESTMODE", True)
    calls: list[list[str]] = []
    hijack = daemon.Hijack({"login.example.invalid": "192.0.2.1"},
                           run=lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    hijack.up()
    text = hosts.read_text()
    assert hijack.mode == "hosts"
    assert text.startswith(original) and f"{daemon.MARK_BEGIN}\n192.0.2.1 login.example.invalid\n{daemon.MARK_END}\n" in text
    assert ["ifconfig", "lo0", "alias", "192.0.2.1", "255.255.255.255"] in calls
    assert any(p.name.startswith("vpnbox-hosts-") for p in tmp_path.iterdir())
    hijack.down()
    assert hosts.read_text() == original
    assert ["ifconfig", "lo0", "-alias", "192.0.2.1"] in calls
    assert not any(cmd[0] == "killall" for cmd in calls), "process cleanup never uses killall patterns"


class _Server:
    """Target that speaks first (like an SSH banner) and optionally echoes."""

    def __init__(self, echo: bool = False) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.echo = echo
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        conn, _ = self.sock.accept()
        self.sock.close()
        conn.sendall(b"SSH-2.0-TESTD\r\n")
        if self.echo:
            while data := conn.recv(65536):
                conn.sendall(data)
            conn.shutdown(socket.SHUT_WR)
        else:
            time.sleep(0.2)
        conn.close()


def _relay(server: _Server, *, half_close: bool, payload: bytes = b"") -> bytes:
    with socket.socket() as front:
        front.bind(("127.0.0.1", 0))
        front.listen(1)
        with socket.create_connection(front.getsockname(), timeout=5) as client:
            relay, _ = front.accept()
            with relay, socket.create_connection(("127.0.0.1", server.port), timeout=5) as target:
                thread = threading.Thread(target=forward.splice, args=(relay, target), daemon=True)
                thread.start()
                try:
                    if payload:
                        client.sendall(payload)
                    if half_close:
                        client.shutdown(socket.SHUT_WR)
                    received = bytearray()
                    while data := client.recv(65536):
                        received.extend(data)
                finally:
                    client.close()
                    thread.join(timeout=2)
                assert not thread.is_alive()
                return bytes(received)


def test_relay_keeps_server_first_stream_with_half_close_and_large_payloads() -> None:
    assert _relay(_Server(), half_close=False).startswith(b"SSH-2.0-TESTD")
    assert _relay(_Server(), half_close=True).startswith(b"SSH-2.0-TESTD")
    big = os.urandom(1 << 20)
    got = _relay(_Server(echo=True), half_close=True, payload=big)
    assert got.startswith(b"SSH-2.0-TESTD") and got.endswith(big)


def test_splice_clears_connect_timeouts_so_idle_sessions_survive() -> None:
    a1, a2 = socket.socketpair()
    b1, b2 = socket.socketpair()
    a2.settimeout(0.2)
    b1.settimeout(0.2)
    thread = threading.Thread(target=forward.splice, args=(a2, b1), daemon=True)
    thread.start()
    time.sleep(0.6)
    a1.sendall(b"late")
    assert b2.recv(16) == b"late"
    a1.close()
    b2.close()
    thread.join(timeout=2)
    assert not thread.is_alive()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _tunnel(profiles_file: Path, clock: Clock, **kwargs) -> daemon.Tunnel:
    profile = daemon.load_profiles(str(profiles_file))[0]
    return daemon.Tunnel(profile, clock=clock, sleep=lambda s: None, **kwargs)


def ladder(tunnel_factory) -> list[int]:
    """Cooldowns after 1..4 consecutive failures."""
    tunnel = tunnel_factory()
    values = []
    for _ in range(4):
        tunnel.record_failure()
        values.append(tunnel.cooldown())
    return values


def test_cooldown_ladder_climbs_caps_and_resets(profiles_file: Path, monkeypatch) -> None:
    clock = Clock()
    assert ladder(lambda: _tunnel(profiles_file, clock)) == [60, 300, 900, 900]
    # Negative control: a flat ladder (the pre-fix behavior) is detected by the same probe.
    monkeypatch.setattr(daemon, "DIAL_COOLDOWN_LADDER", (60, 60, 60))
    assert ladder(lambda: _tunnel(profiles_file, clock)) != [60, 300, 900, 900]
    monkeypatch.setattr(daemon, "DIAL_COOLDOWN_LADDER", (60, 300, 900))
    tunnel = _tunnel(profiles_file, clock)
    dials: list[str] = []
    monkeypatch.setattr(tunnel, "alive", lambda: False)
    monkeypatch.setattr(tunnel, "dial", lambda why="": dials.append(why) or False)
    tunnel.record_failure()
    tunnel.record_failure()
    clock.now += 299
    assert tunnel.ensure(why="poller") is False and dials == []
    clock.now += 2
    tunnel.ensure(why="poller")
    assert dials == ["poller"]
    healthy = _tunnel(profiles_file, clock)
    healthy.fail_streak = 3
    healthy._healthy = lambda: True
    healthy._arm_watch = lambda generation=None: None
    assert healthy.alive() is True and healthy.fail_streak == 0 and healthy.cooldown() == 60


def test_force_bypasses_cooldown_and_is_bounded_by_min_gap(profiles_file: Path, monkeypatch) -> None:
    clock = Clock()
    tunnel = _tunnel(profiles_file, clock)
    seen: list[float] = []
    tunnel.alive = lambda: False
    tunnel.dial = lambda why="": seen.append(tunnel.last_fail) or True
    tunnel.record_failure()
    assert tunnel.ensure() is False
    started: list[threading.Thread] = []
    real_thread = threading.Thread

    def capture(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        started.append(thread)
        return thread

    monkeypatch.setattr(daemon.threading, "Thread", capture)
    assert tunnel.force() == "dialing"
    started[-1].join(timeout=2)
    assert seen == [0.0], "the cooldown is cleared before the forced dial"
    clock.now += daemon.CTRL_MIN_GAP - 1
    assert tunnel.force() == "busy"
    clock.now += 2
    assert tunnel.force() == "dialing"
    started[-1].join(timeout=2)


def test_force_cancels_an_in_flight_dial(profiles_file: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    tunnel = _tunnel(profiles_file, Clock(), run=lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(daemon, "docker_env", lambda run=None: ({"X": "1"}, "someone"))
    dialed: list[str] = []
    tunnel.alive = lambda: False
    tunnel.dial = lambda why="": dialed.append(why) or True
    tunnel.lock.acquire()
    releaser = threading.Timer(0.2, tunnel.lock.release)
    releaser.start()
    tunnel._force("control panel")
    assert [daemon.DOCKER, "rm", "-f", "vpnbox-alpha"] in calls and dialed == ["control panel"]


def _service(profiles_file: Path) -> daemon.Service:
    return daemon.Service(str(profiles_file))


def test_control_protocol_replies_and_only_valid_lines_dial(profiles_file: Path) -> None:
    service = _service(profiles_file)
    forced: list[str] = []
    for name, tunnel in service.tunnels.items():
        tunnel.force = lambda why="control port", name=name: forced.append(name) or "dialing"
    assert service.control_reply("dial alpha\n") == "dialing"
    assert service.control_reply("dial nope").startswith("err no profile 'nope' (known: alpha,beta,dupname)")
    assert service.control_reply("rm -rf /") == "err only `dial <profile>` is accepted"
    assert service.control_reply("dial").startswith("err no profile ''")
    assert forced == ["alpha"]


def test_control_port_round_trip_with_the_client(profiles_file: Path) -> None:
    service = _service(profiles_file)
    service.tunnels["alpha"].force = lambda why="control port": "busy"
    port = service.start_control(port=0)
    try:
        assert manage.ctrl_dial("alpha", port=port) == "busy"
        assert manage.ctrl_dial("zeta", port=port).startswith("err no profile 'zeta'")
    finally:
        service.ctrlsock.close()
    assert manage.ctrl_dial("alpha", port=_free_port()) is None


class FakeProc:
    def __init__(self, argv, stdin=None, stdout=None, stderr=None, text=None, env=None):
        self.argv, self.env = argv, env
        self.fed = ""
        outer = self

        class Pipe:
            def write(self, data):
                outer.fed += data

            def flush(self):
                pass

            def close(self):
                pass

        self.stdin = Pipe()
        self.exit_after: int | None = None
        self.waited = False

    def poll(self):
        return None

    def wait(self, timeout=None):
        self.waited = True
        return 0

    def kill(self):
        pass


def _dial_harness(profiles_file: Path, tmp_path: Path, monkeypatch, *, healthy_after: int | None):
    clock = Clock()
    calls: list[list[str]] = []
    procs: list[FakeProc] = []
    monkeypatch.setattr(daemon, "DIAL_LOG", str(tmp_path / "{name}.dial.log"))
    monkeypatch.setattr(daemon, "docker_env", lambda run=None: ({"DOCKER_HOST": "unix:///x"}, "someone"))
    checks = {"n": 0}

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["security", "find-generic-password"]:
            if "-w" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "s3cret-pass\n", "")
            return subprocess.CompletedProcess(cmd, 0, '    "acct"<blob>="alice"\n', "")
        if cmd[1:3] == ["exec", "vpnbox-alpha"]:
            checks["n"] += 1
            ok = healthy_after is not None and checks["n"] >= healthy_after
            return subprocess.CompletedProcess(cmd, 0 if ok else 1, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def popen(argv, **kwargs):
        proc = FakeProc(argv, **kwargs)
        procs.append(proc)
        return proc

    def sleep(seconds: float) -> None:
        clock.now += seconds

    profile = daemon.load_profiles(str(profiles_file))[0]
    tunnel = daemon.Tunnel(profile, run=run, popen=popen, clock=clock, sleep=sleep)
    tunnel._arm_watch = lambda generation=None: None
    return tunnel, calls, procs


def test_dial_feeds_secrets_only_through_stdin(profiles_file: Path, tmp_path: Path, monkeypatch) -> None:
    tunnel, calls, procs = _dial_harness(profiles_file, tmp_path, monkeypatch, healthy_after=2)
    assert tunnel.dial("ssh(42)") is True
    proc = procs[0]
    assert proc.fed == "alice\ns3cret-pass\n"
    assert not any("s3cret-pass" in arg for arg in proc.argv)
    assert "s3cret-pass" not in repr(proc.env)
    assert not any("s3cret-pass" in arg for call in calls for arg in call)
    assert "-p" in proc.argv and "127.0.0.1:20001:20001" in proc.argv and proc.argv[-1] == daemon.IMAGE
    assert tunnel.fail_streak == 0
    entry = (Path(manage.IMAGE_DIR) / "entrypoint.sh").read_text()
    heredoc = entry.split("<<EOS\n", 1)[1].split("\nEOS", 1)[0]
    assert heredoc == "$VPN_PASS", "openconnect stdin carries only the password line"


def test_dial_timeout_really_stops_the_attempt_and_records_failure(profiles_file: Path, tmp_path: Path,
                                                                    monkeypatch) -> None:
    tunnel, calls, procs = _dial_harness(profiles_file, tmp_path, monkeypatch, healthy_after=None)
    (tmp_path / "alpha.dial.log").write_text("POST https://vpn.example.invalid/\nGot HTTP response\n")
    assert tunnel.dial() is False
    assert calls[-1] == [daemon.DOCKER, "rm", "-f", "vpnbox-alpha"] and procs[0].waited
    assert tunnel.fail_streak == 1 and tunnel.last_reason


def test_healthy_at_the_deadline_counts_as_up(profiles_file: Path, tmp_path: Path, monkeypatch) -> None:
    attempts = daemon.DIAL_TIMEOUT // 2
    tunnel, calls, _ = _dial_harness(profiles_file, tmp_path, monkeypatch, healthy_after=attempts)
    assert tunnel.dial() is True
    assert calls.count([daemon.DOCKER, "rm", "-f", "vpnbox-alpha"]) == 1, "only the pre-dial cleanup removes it"


def test_failure_reason_is_the_first_error_line() -> None:
    log = ("POST https://fail.example.invalid/\nConnected to 192.0.2.10:443\n"
           "Failed to connect to host: Operation timed out\nLogin failed.\n")
    assert daemon.first_failure_line(log, "fallback") == "Failed to connect to host: Operation timed out"
    assert daemon.first_failure_line("", "fallback") == "fallback"
    assert daemon.first_failure_line("just one line\n", "fallback") == "just one line"


def test_peer_name_reports_the_connecting_process() -> None:
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, f"p{os.getpid()}\ncvpnbox\np26846\ncssh\n", "")

    assert daemon.peer_name(("127.0.0.1", 50000), run=run) == "ssh(26846)"
    assert daemon.peer_name(None) == ""


@pytest.mark.parametrize("lived,redials", [(daemon.REDIAL_MIN_UP - 1, False), (daemon.REDIAL_MIN_UP + 1, True)])
def test_redial_only_after_a_session_that_lived_long_enough(profiles_file: Path, lived: int, redials: bool) -> None:
    clock = Clock()
    slept: list[float] = []
    tunnel = daemon.Tunnel(daemon.load_profiles(str(profiles_file))[0], clock=clock, sleep=slept.append)
    tunnel._docker = lambda *args, **kw: subprocess.CompletedProcess(args, 0, "", "")
    ensured: list[str] = []
    tunnel.ensure = lambda why="", peer=None: ensured.append(why) or True
    started = clock.now
    clock.now += lived
    tunnel.watching = True
    tunnel.ok_until = clock.now + 100
    tunnel._watch(started)
    assert tunnel.watching is False and tunnel.ok_until == 0.0
    assert ensured == (["automatic redial"] if redials else [])
    assert slept == ([daemon.REDIAL_GRACE] if redials else [])


@pytest.mark.skipif(not os.access("/usr/bin/python3", os.X_OK), reason="system python is absent")
def test_daemon_imports_under_the_system_python(tmp_path: Path) -> None:
    for name in manage.DAEMON_FILES:
        shutil.copy(manage.PACKAGE_DIR / name, tmp_path / name)
    out = subprocess.run(["/usr/bin/python3", "-I", "-c",
                          "import sys; sys.path.insert(0, sys.argv[1]); import daemon; print(daemon.DIAL_COOLDOWN_LADDER)",
                          str(tmp_path)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "(60, 300, 900)"


def _spec() -> ServiceSpec:
    return ServiceSpec(label="org.example.vpnbox", domain="system", keep_alive=True,
                       program_arguments=["/usr/bin/python3", "/usr/local/libexec/example/vpnbox/daemon.py",
                                          "/usr/local/libexec/example/vpnbox/profiles.conf"],
                       stdout_path="/tmp/vpnbox.log", stderr_path="/tmp/vpnbox.err")


def _result(argv, stdout: bytes = b"", rc: int = 0) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=stdout, stderr=b"", timed_out=False, duration_ms=0.0)


def test_install_and_credential_steps_are_explicit_and_secret_free(profiles_file: Path, tmp_path: Path) -> None:
    def runner(argv):
        if argv[0] == "/usr/bin/pgrep":
            return _result(argv, b"901\n902\n")
        if argv[0] == "/bin/launchctl":
            return _result(argv, b"state = running\npid = 901\n")
        return _result(argv)

    steps = manage.install_steps(_spec(), profiles_file=profiles_file, staging_dir=tmp_path / "staging", runner=runner)
    argvs = [step.argv for step in steps]
    assert argvs[0] == ("/usr/bin/sudo", "/bin/mkdir", "-p", "/usr/local/libexec/example/vpnbox")
    assert ("/usr/bin/sudo", "/usr/bin/install", "-m", "755", "-o", "root", "-g", "wheel",
            str(manage.PACKAGE_DIR / "daemon.py"), "/usr/local/libexec/example/vpnbox/daemon.py") in argvs
    assert any(argv[:3] == ("/usr/bin/sudo", "/bin/sh", "-c") and "/tmp/vpnbox.log" in argv[3] for argv in argvs)
    bootout_idx = next(i for i, a in enumerate(argvs) if a[:3] == ("/usr/bin/sudo", "/bin/launchctl", "bootout"))
    kill_idx = next(i for i, a in enumerate(argvs) if a == ("/usr/bin/sudo", "/bin/kill", "-9", "902"))
    boot_idx = len(argvs) - 1
    assert bootout_idx < kill_idx < boot_idx
    assert not any(a == ("/usr/bin/sudo", "/bin/kill", "-9", "901") for a in argvs)
    assert argvs[-1] == ("/usr/bin/sudo", "/bin/launchctl", "bootstrap", "system",
                         "/Library/LaunchDaemons/org.example.vpnbox.plist")
    creds = manage.credential_steps(["alpha"], account="alice")
    assert "vpnbox.manage" in creds[0].argv and "set-credential" in creds[0].argv
    assert "alpha" in creds[0].argv and "alice" in creds[0].argv
    assert "-w" not in creds[0].argv, "password is never passed on argv"
    assert creds[1].argv[-1] == daemon.KEYCHAIN


def test_set_credential_targets_system_keychain_via_security_stdin_only() -> None:
    seen: list[tuple[list[str], bytes | None]] = []

    def runner(argv, *, input_bytes=None, max_output_bytes=0):
        seen.append((list(argv), input_bytes))
        return _result(argv)

    rc = manage.main(
        ["set-credential", "alpha", "--account", "alice"],
        prompt_password=lambda prompt: 'p@ss"word\\1',
        runner=runner,
    )
    assert rc == 0
    assert len(seen) == 1
    argv, stdin_bytes = seen[0]
    assert argv == ["/usr/bin/security", "-i"]
    assert not any("p@ss" in arg for arg in argv)
    assert stdin_bytes is not None
    script = stdin_bytes.decode("utf-8")
    assert script.startswith('add-generic-password -U -s "vpnbox-alpha" -a "alice" ')
    assert '-w "p@ss\\"word\\\\1"' in script
    assert f'-T /usr/bin/security "{daemon.KEYCHAIN}"\n' in script


def test_listening_addresses_handles_macos27_nettop_colons_and_empty_netstat() -> None:
    nettop_out = (
        b"05:33:06.818842,tcp6 *.22<->*.*,,Listen,,,,,,,,,,-,cubic,-,-,-,-,so,\n"
        b"05:33:06.818937,tcp4 *:22<->*:*,,Listen,,,,,,,,,,-,cubic,-,-,-,-,so,\n"
        b"05:33:12.287771,tcp6 ::1.8021<->*.*,lo0,Listen,,,,,,,,,,-,cubic,-,-,-,-,so,\n"
        b"05:33:12.287914,tcp4 192.0.2.1:22<->*:*,lo0,Listen,,,,,,,,,,-,cubic,-,-,-,-,so,\n"
        b"05:33:12.287915,tcp4 127.0.0.1:15354<->*:*,lo0,Listen,,,,,,,,,,-,cubic,-,-,-,-,so,\n"
        b"05:33:12.287916,tcp4 192.0.2.1:50000<->192.0.2.1:22,lo0,Established,,,,,,,,,,-,cubic,-,-,-,-,so,\n"
    )

    def runner(argv):
        if argv[0] == "/usr/sbin/netstat":
            return _result(argv, b"")
        if argv[0] == "/usr/bin/nettop":
            return _result(argv, nettop_out)
        raise AssertionError(argv)

    addrs = manage.listening_addresses(runner)
    assert "192.0.2.1:22" in addrs
    assert "127.0.0.1:15354" in addrs
    assert "::1:8021" in addrs
    assert "*:22" in addrs
    assert "192.0.2:1:22" not in addrs
    assert "192.0.2.1:50000" not in addrs


def test_check_is_read_only_and_checks_keychain_and_dict_plist(profiles_file: Path, tmp_path: Path, monkeypatch) -> None:
    spec = _spec()
    staged = tmp_path / "staged"
    staged.mkdir()
    spec = spec.model_copy(update={"program_arguments": ["/usr/bin/python3", str(staged / "daemon.py"),
                                                         str(staged / "profiles.conf")]})
    for name in manage.DAEMON_FILES:
        shutil.copy(manage.PACKAGE_DIR / name, staged / name)
    shutil.copy(profiles_file, staged / "profiles.conf")
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    (daemons / f"{spec.label}.plist").write_bytes(render_plist_bytes(spec).replace(b"\t", b"  ") + b"\n")
    digest = inputs_digest(manage.IMAGE_DIR, manage.IMAGE_INPUTS).encode()
    calls: list[list[str]] = []
    cred_rc = {"rc": 0}

    def runner(argv):
        calls.append(list(argv))
        if argv[0] == "/usr/bin/security":
            return _result(argv, rc=cred_rc["rc"])
        if argv[0] == "/usr/sbin/netstat":
            return _result(argv, b"")
        if argv[0] == "/usr/bin/nettop":
            return _result(
                argv,
                b"05:00:00,tcp4 192.0.2.1:22<->*:*,lo0,Listen\n"
                b"05:00:00,tcp4 127.0.0.1:15354<->*:*,lo0,Listen\n",
            )
        if argv[-1] == "macos-platform-vpnbox" and "inspect" in argv:
            return _result(argv, digest + b"\n")
        return _result(argv)

    state = manage.check(spec, profiles_file=profiles_file, daemon_dir=daemons, runner=runner)
    assert state.current and state.control_listening and state.credentials_present and state.plist_current
    assert not any(arg in ("bootstrap", "bootout", "kill", "build") for call in calls for arg in call)
    cred_rc["rc"] = 44
    missing_cred = manage.check(spec, profiles_file=profiles_file, daemon_dir=daemons, runner=runner)
    assert missing_cred.credentials_present is False and missing_cred.current is False
    assert any("keychain credentials" in n for n in missing_cred.notes)
    cred_rc["rc"] = 0
    (staged / "profiles.conf").write_text("changed")
    assert manage.check(spec, profiles_file=profiles_file, daemon_dir=daemons, runner=runner).current is False


@pytest.mark.parametrize("info_rc,inspect_rc,label,expected", [
    (1, 0, b"", "unknown"), (0, 1, b"", "missing"), (0, 0, b"old\n", "stale"), (0, 0, None, "current"),
])
def test_image_state(info_rc: int, inspect_rc: int, label, expected: str) -> None:
    def runner(argv):
        if argv[1] == "info":
            return _result(argv, rc=info_rc)
        return _result(argv, (label if label is not None else inputs_digest(manage.IMAGE_DIR, manage.IMAGE_INPUTS).encode()), rc=inspect_rc)

    assert manage.image_state("img", docker=["docker"], runner=runner) == expected


def test_residue_and_uninstall_cover_legacy_blocks_mktemp_containers_and_dns_check(
    profiles_file: Path, tmp_path: Path
) -> None:
    hosts = tmp_path / "hosts"
    hosts.write_text(
        "127.0.0.1 localhost\n# >>> vpnbox:legacy >>>\n198.51.100.1 old.example.invalid\n# <<< vpnbox:legacy <<<\n"
    )

    def runner(argv):
        if argv[0] == "/bin/sh":
            return _result(argv, b"  subKey [0] = State:/Network/Service/vpnbox-0/DNS\n")
        if argv[0] == "/sbin/ifconfig":
            return _result(
                argv,
                b"lo0: flags\n\tinet 127.0.0.1 netmask 0xff000000\n"
                b"\tinet 198.51.100.1 netmask 0xffffffff\n\tinet 192.0.2.1 netmask 0xffffffff\n",
            )
        if argv[0] == "docker":
            return _result(argv, b"abc123def\n")
        if argv[0] == "/usr/bin/dscacheutil":
            return _result(argv, b"name: login.example.invalid\nip_address: 192.0.2.1\n")
        raise AssertionError(argv)

    steps = manage.residue_steps(profiles_file=profiles_file, hosts_file=hosts, runner=runner)
    purposes = [step.purpose for step in steps]
    assert purposes == [
        "remove resolver key State:/Network/Service/vpnbox-0/DNS",
        f"back up {hosts} via mktemp and remove vpnbox marker blocks",
        "remove lo0 alias 198.51.100.1",
        "remove lo0 alias 192.0.2.1",
        "stop running vpnbox tunnel container abc123def",
        "flush the resolver cache",
        "reload mDNSResponder",
    ]
    sed_step = next(s for s in steps if "mktemp" in s.purpose)
    assert "/usr/bin/mktemp /tmp/vpnbox-hosts.XXXXXX" in sed_step.argv[3]
    assert ".vpnbox.bak" not in sed_step.argv[3]
    assert hosts.read_text().count("# >>> vpnbox:legacy") == 1, "residue planning never edits the hosts file itself"

    uninstall = manage.uninstall_steps(_spec(), profiles_file=profiles_file, runner=runner)
    assert any("dscacheutil -q host -a name" in " ".join(s.argv) for s in uninstall)


def test_tunnel_profiles_loader_matches_the_daemon_parser(profiles_file: Path) -> None:
    tunnels = manage.tunnel_profiles(profiles_file)
    assert list(tunnels) == ["alpha", "beta", "dupname"]
    assert tunnels["alpha"] == manage.TunnelProfile("alpha", "vpnbox-alpha", "192.0.2.1", 22)
    assert tunnels["beta"].poke_host == "10.0.2.1" and tunnels["beta"].container == "vpnbox-beta"


def test_inputs_digest_matches_mpcontainers_byte_for_byte() -> None:
    assert manage._inputs_digest() == inputs_digest(manage.IMAGE_DIR, manage.IMAGE_INPUTS)


def test_build_image_falls_back_to_credential_free_docker_config(tmp_path: Path, monkeypatch) -> None:
    user_docker = tmp_path / ".docker"
    (user_docker / "contexts").mkdir(parents=True)
    (user_docker / "contexts" / "meta.json").write_text("{}")
    (user_docker / "cli-plugins").mkdir()
    (user_docker / "config.json").write_text('{"credsStore":"osxkeychain"}')
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))

    seen_env: dict[str, str] = {}
    calls: list[list[str]] = []

    def runner(argv, **kwargs):
        calls.append(list(argv))
        if "build" in argv:
            seen_env.update(kwargs["env"])
            cfg_dir = Path(seen_env["DOCKER_CONFIG"])
            assert cfg_dir != user_docker
            assert (cfg_dir / "config.json").read_text() == '{"credsStore":"nostore"}\n'
            assert (cfg_dir / "bin" / "docker-credential-nostore").is_file()
            assert (cfg_dir / "contexts" / "meta.json").is_file()
            assert (cfg_dir / "cli-plugins").is_symlink()
        return _result(argv)

    assert manage.build_image("macos-platform-vpnbox", home=tmp_path, runner=runner) == []
    assert any("build" in call for call in calls)
    assert not Path(seen_env["DOCKER_CONFIG"]).exists(), "temporary DOCKER_CONFIG is cleaned up after build"


def test_vpnbox_wrapper_manifest_and_check_cli(profiles_file: Path, tmp_path: Path, capsys) -> None:
    import json

    assert manage.main(["--wrapper-manifest"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest == manage.wrapper_manifest()
    assert manifest["schema_version"] == 1
    assert manifest["name"] == "vpnbox"

    # check --dry-run --json never invokes subprocesses
    rc = manage.main(
        ["check", "--profiles", str(profiles_file), "--dry-run", "--json"],
        runner=lambda argv, **kw: pytest.fail(f"dry-run must not invoke {argv}"),
    )
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True and dry["profiles"] == str(profiles_file)

    # live check --json with injected runner reports drift cleanly
    staged = tmp_path / "staged"
    daemons = tmp_path / "daemons"
    rc = manage.main(
        [
            "check", "--profiles", str(profiles_file),
            "--staged-dir", str(staged), "--daemon-dir", str(daemons), "--json",
        ],
        runner=lambda argv, **kw: _result(argv, rc=1),
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed" and out["current"] is False and out["image"] == "unknown"


def test_vpnbox_cli_profiles_before_subcommand_and_manifest(profiles_file: Path, tmp_path: Path, capsys) -> None:
    import json

    manifest = manage.wrapper_manifest()
    assert manifest["commands"]["vpnbox"]["argv"] == ["vpnbox", "--profiles", "{vpnbox_profiles}"]
    assert manifest["phases"][0]["argv"] == ["vpnbox", "--profiles", "{vpnbox_profiles}", "check"]
    assert manifest["phases"][0]["dry_run_args"] == ["--dry-run"]
    assert manifest["phases"][0]["json_args"] == ["--json"]

    # Default subcommand is check when --profiles is passed with no subcommand
    rc = manage.main(
        ["--profiles", str(profiles_file), "--dry-run", "--json"],
        runner=lambda argv, **kw: pytest.fail(f"dry-run must not invoke {argv}"),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True

    # --profiles before subcommands: check, status, install, uninstall, set-credential
    for subcmd in ("check", "status", "install", "uninstall"):
        rc = manage.main(
            ["--profiles", str(profiles_file), subcmd, "--dry-run", "--json"],
            runner=lambda argv, **kw: pytest.fail(f"dry-run must not invoke {argv}"),
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["dry_run"] is True and payload["profiles"] == str(profiles_file)

    staging = tmp_path / "staging"
    rc = manage.main(
        ["--profiles", str(profiles_file), "install", "--staging-dir", str(staging), "--account", "alice", "--json"],
        runner=lambda argv, **kw: _result(argv),
    )
    assert rc == 0
    inst = json.loads(capsys.readouterr().out)
    assert "/usr/bin/sudo /bin/launchctl bootstrap system" in inst["privileged_runbook"]

    seen_sec: list[list[str]] = []

    def sec_runner(argv, *, input_bytes=None, max_output_bytes=0):
        seen_sec.append(list(argv))
        return _result(argv)

    rc = manage.main(
        ["--profiles", str(profiles_file), "set-credential", "alpha", "--account", "alice"],
        prompt_password=lambda _: "secret-pw",
        runner=sec_runner,
    )
    assert rc == 0 and seen_sec == [["/usr/bin/security", "-i"]]
    capsys.readouterr()


def test_vpnbox_default_spec_credential_steps_and_retired_label_bootout(
    profiles_file: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    import json

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    # _default_spec matches workstation.yaml stdout/stderr log paths.
    spec = manage._default_spec()
    assert spec.stdout_path == "/tmp/vpnbox.log"
    assert spec.stderr_path == "/tmp/vpnbox.err"

    # credential_steps never hardcodes legacy Homebrew macos-platform paths.
    creds = manage.credential_steps(["alpha"], account="alice")
    assert creds[0].argv == (
        "/usr/bin/sudo",
        str(fake_home / ".local" / "bin" / "python3"),
        "-m",
        "vpnbox.manage",
        "set-credential",
        "alpha",
        "--account",
        "alice",
    )
    assert all("macos-platform" not in arg for arg in creds[0].argv)

    # install retires legacy system LaunchDaemons declared via profile service_retired_labels.
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    (daemons / "com.local.vpnbox.plist").write_text("<plist/>", encoding="utf-8")
    profile_yaml = tmp_path / "workstation.yaml"
    profile_yaml.write_text(
        "services: []\n"
        "service_retired_labels:\n"
        "  org.macos-platform.vpnbox:\n"
        "    - com.local.vpnbox\n",
        encoding="utf-8",
    )
    staging = tmp_path / "staging"

    def _runner_missing_creds(argv, **kw):
        if argv[0] == "/usr/bin/security":
            return _result(argv, rc=44)
        if argv[0] == "/usr/bin/pgrep":
            return _result(argv, rc=1)
        if argv[0] == "docker" and len(argv) > 1 and argv[1] == "image":
            return _result(argv, stdout=inputs_digest(manage.IMAGE_DIR, manage.IMAGE_INPUTS).encode())
        return _result(argv, rc=0)

    rc = manage.main(
        [
            "--profiles", str(profiles_file),
            "install",
            "--profile", str(profile_yaml),
            "--daemon-dir", str(daemons),
            "--staging-dir", str(staging),
            "--account", "alice",
            "--json",
        ],
        runner=_runner_missing_creds,
    )
    assert rc == 0
    runbook = json.loads(capsys.readouterr().out)["privileged_runbook"]
    cred_pos = runbook.index("set-credential")
    retire_pos = runbook.index("/usr/bin/sudo /bin/launchctl bootout system/com.local.vpnbox")
    rm_pos = runbook.index(f"/usr/bin/sudo /bin/rm -f {daemons / 'com.local.vpnbox.plist'}")
    bootstrap_pos = runbook.index(f"/usr/bin/sudo /bin/launchctl bootstrap system {daemons / 'org.macos-platform.vpnbox.plist'}")
    assert cred_pos < retire_pos < rm_pos < bootstrap_pos
    assert str(fake_home / ".local" / "bin" / "python3") in runbook

    # When credentials already exist in System.keychain, install omits credential_steps.
    def _runner_present_creds(argv, **kw):
        if argv[0] == "/usr/bin/pgrep":
            return _result(argv, rc=1)
        if argv[0] == "docker" and len(argv) > 1 and argv[1] == "image":
            return _result(argv, stdout=inputs_digest(manage.IMAGE_DIR, manage.IMAGE_INPUTS).encode())
        return _result(argv, rc=0)

    rc_present = manage.main(
        [
            "--profiles", str(profiles_file),
            "install",
            "--profile", str(profile_yaml),
            "--daemon-dir", str(daemons),
            "--staging-dir", str(staging),
            "--account", "alice",
            "--json",
        ],
        runner=_runner_present_creds,
    )
    assert rc_present == 0
    runbook_present = json.loads(capsys.readouterr().out)["privileged_runbook"]
    assert "set-credential" not in runbook_present


def test_vpnbox_install_builds_missing_image_cleans_residue_and_kills_legacy_vpnboxd(
    profiles_file: Path, tmp_path: Path, monkeypatch, capsys,
) -> None:
    import json

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    hosts = tmp_path / "hosts"
    hosts.write_text("127.0.0.1 localhost\n# >>> vpnbox:old >>>\n192.0.2.1 old.invalid\n# <<< vpnbox:old <<<\n")

    seen: list[list[str]] = []

    def runner(argv, **kw):
        seen.append(list(argv))
        if argv[0] == "docker":
            if argv[1] == "info":
                return _result(argv, rc=0)
            if argv[1] == "image":
                return _result(argv, rc=1)  # image missing -> triggers build_image()
            return _result(argv, rc=0)
        if argv[0] == "/usr/bin/pgrep":
            if "vpnboxd" in argv[2]:
                return _result(argv, stdout=b"5555\n")
            return _result(argv, rc=1)
        if argv[0] == "/bin/sh":
            return _result(argv, stdout=b"  subKey [0] = State:/Network/Service/vpnbox-0/DNS\n")
        if argv[0] == "/sbin/ifconfig":
            return _result(argv, stdout=b"\tinet 192.0.2.1 netmask 0xffffffff\n")
        return _result(argv, rc=0)

    steps = manage.install_steps(
        _spec(),
        profiles_file=profiles_file,
        staging_dir=tmp_path / "staging",
        hosts_file=hosts,
        runner=runner,
    )
    argvs = [s.argv for s in steps]
    residue_idx = next(i for i, s in enumerate(steps) if "resolver key" in s.purpose)
    mkdir_idx = next(i for i, a in enumerate(argvs) if a[:3] == ("/usr/bin/sudo", "/bin/mkdir", "-p"))
    legacy_kill_idx = next(i for i, a in enumerate(argvs) if a == ("/usr/bin/sudo", "/bin/kill", "-9", "5555"))
    boot_idx = len(argvs) - 1
    assert residue_idx < mkdir_idx < legacy_kill_idx < boot_idx
    assert steps[legacy_kill_idx].allow_failure is True

    # CLI `install` invokes docker build automatically when image_state is missing, and `build` subcommand works.
    seen.clear()
    capsys.readouterr()
    rc = manage.main(
        ["install", "--profiles", str(profiles_file), "--staging-dir", str(tmp_path / "staging2"), "--json"],
        runner=runner,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["image_built"] is True
    assert any(cmd[:2] == ["docker", "build"] and "macos-platform-vpnbox" in cmd for cmd in seen)

    seen.clear()
    rc_build = manage.main(["build", "--json"], runner=runner)
    assert rc_build == 0
    assert json.loads(capsys.readouterr().out)["image"] == "macos-platform-vpnbox"
    assert any(cmd[:2] == ["docker", "build"] for cmd in seen)


def test_vpnbox_check_reports_profiles_conf_drift_and_daemon_starts_orbstack_gui(
    profiles_file: Path, tmp_path: Path, monkeypatch,
) -> None:
    spec = _spec()
    staged = tmp_path / "staged"
    staged.mkdir()
    spec = spec.model_copy(update={"program_arguments": ["/usr/bin/python3", str(staged / "daemon.py"),
                                                         str(staged / "profiles.conf")]})
    for name in manage.DAEMON_FILES:
        shutil.copy(manage.PACKAGE_DIR / name, staged / name)
    (staged / "profiles.conf").write_text("alpha | https://other.invalid | | 192.0.2 | a.invalid:22 | Diff\n")
    state = manage.check(spec, profiles_file=profiles_file, daemon_dir=tmp_path / "daemons", runner=lambda argv: _result(argv))
    assert state.staged_current is False
    assert any("profiles.conf" in note and "install" in note for note in state.notes)

    # D-38: _start_engine must launch OrbStack via /usr/bin/open -g -a /Applications/OrbStack.app, never orbctl start.
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(daemon.pwd, "getpwnam", lambda user: type("Pw", (), {"pw_uid": 501})())
    tunnel = _tunnel(profiles_file, Clock(), run=fake_run)
    tunnel._start_engine("alice")
    assert calls[0] == [
        "launchctl", "asuser", "501", "sudo", "-u", "alice",
        "/usr/bin/open", "-g", "-a", "/Applications/OrbStack.app",
    ]
    assert not any("orbctl" in arg for cmd in calls for arg in cmd)


def test_docker_build_env_preserves_orbstack_context_when_keychain_unusable(
    tmp_path: Path, monkeypatch,
) -> None:
    """S-55: temporary anonymous DOCKER_CONFIG preserves currentContext / DOCKER_CONTEXT for OrbStack."""
    import json

    fake_home = tmp_path / "home"
    user_docker = fake_home / ".docker"
    (user_docker / "contexts" / "meta" / "orb").mkdir(parents=True)
    (user_docker / "cli-plugins").mkdir(parents=True)
    (user_docker / "config.json").write_text(
        json.dumps({"credsStore": "osxkeychain", "currentContext": "orbstack"}),
        encoding="utf-8",
    )
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    with manage._docker_build_env(
        fake_home,
        probe_runner=lambda argv, **kw: _result(argv, rc=1),
    ) as env:
        assert env["DOCKER_CONTEXT"] == "orbstack"
        tmp_cfg = json.loads((Path(env["DOCKER_CONFIG"]) / "config.json").read_text(encoding="utf-8"))
        assert tmp_cfg == {"credsStore": "nostore", "currentContext": "orbstack"}
        assert (Path(env["DOCKER_CONFIG"]) / "contexts" / "meta" / "orb").is_dir()
        assert (Path(env["DOCKER_CONFIG"]) / "cli-plugins").is_symlink()


def test_vpnbox_install_fails_explicitly_when_docker_engine_unavailable(
    profiles_file: Path, tmp_path: Path, capsys,
) -> None:
    """S-55: vpnbox install does not silently skip build_image and succeed when image_state == 'unknown'."""
    import json

    seen: list[list[str]] = []

    def stopped_engine_runner(argv, **kw):
        seen.append(list(argv))
        if argv[:2] == ["docker", "info"]:
            return _result(argv, rc=1)
        return _result(argv, rc=0)

    capsys.readouterr()
    rc = manage.main(
        ["install", "--profiles", str(profiles_file), "--staging-dir", str(tmp_path / "staging"), "--json"],
        runner=stopped_engine_runner,
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["error"] == "engine_unavailable"
    assert payload["image_built"] is False
    assert not any(cmd[:2] == ["docker", "build"] for cmd in seen)
    assert not (tmp_path / "staging").exists()


def test_stale_watcher_cannot_clobber_newer_generation(profiles_file: Path) -> None:
    """SM #4: a delayed `docker wait` from generation 1 must not invalidate generation 2 or trigger redial."""
    clock = Clock()
    wait_started = threading.Event()
    release_wait = threading.Event()
    ensured: list[str] = []

    def fake_docker(*args, **kw):
        if args and args[0] == "wait":
            wait_started.set()
            release_wait.wait(timeout=5)
        return subprocess.CompletedProcess(args, 0, "", "")

    tunnel = _tunnel(profiles_file, clock)
    tunnel._docker = fake_docker
    tunnel.ensure = lambda why="", peer=None: ensured.append(why) or True
    tunnel._healthy = lambda: True

    # Generation 1 becomes healthy and starts watching.
    gen1 = tunnel._mark_healthy(bump_generation=True)
    assert gen1 == 1
    assert wait_started.wait(timeout=2)

    # Generation 2 replaces generation 1 before gen 1's `docker wait` returns.
    clock.now += daemon.REDIAL_MIN_UP + 60
    with tunnel._state_lock:
        tunnel.generation += 1
        gen2 = tunnel.generation
        tunnel.watching = True
        tunnel.ok_until = clock.now + daemon.PROBE_TTL

    # Now gen 1's `docker wait` completes; it must leave gen 2 intact and skip redial.
    release_wait.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if tunnel.generation == gen2:
            time.sleep(0.02)
            break
    time.sleep(0.05)
    assert tunnel.generation == gen2
    assert tunnel.watching is True
    assert tunnel.ok_until == clock.now + daemon.PROBE_TTL
    assert ensured == []


def test_stale_dns_probe_worker_cannot_publish_into_newer_attempt(monkeypatch) -> None:
    """SM #4: a timed-out DNS worker from attempt 1 must not satisfy attempt 2's result."""
    gate1 = threading.Event()
    calls = {"n": 0}

    def fake_getaddrinfo(host, port, family=0):
        calls["n"] += 1
        attempt = calls["n"]
        if attempt == 1:
            gate1.wait(timeout=5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0))]
        if attempt == 2:
            gate1.set()
            time.sleep(0.03)
            raise OSError("attempt 2 still unresolved")
        raise OSError("attempt 3 still unresolved")

    monkeypatch.setattr(daemon.socket, "getaddrinfo", fake_getaddrinfo)
    hijack = daemon.Hijack({"login.example.invalid": "192.0.2.1"})
    assert hijack._resolves(timeout=0.12) is False
