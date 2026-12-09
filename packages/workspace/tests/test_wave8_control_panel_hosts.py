"""Wave 8 host, VPN and Colab cards: legacy SSH sampling shape, vpnbox control port, verified Colab release."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
import yaml

from mpcore.process import ProcessResult
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel import ControlPanelBundle, ControlPanelOverrides, build_control_panel_service
from mpworkspace.control_panel.colab import CcuStore, ColabService, ColabSettings, parse_sessions, parse_usage
from mpworkspace.control_panel.hosts import (
    REMOTE_PROBE,
    HostsService,
    HostsSettings,
    classify_ssh_failure,
    parse_remote_probe,
)
from mpworkspace.control_panel.vpn import VpnService, VpnSettings

_FETCH = {"Sec-Fetch-Site": "same-origin"}
_TIMEOUT = 10.0
_LEGACY_PROBE = (
    'echo "#S1"; grep -E "^cpu " /proc/stat\n'
    "sleep 0.25\n"
    'echo "#S2"; grep -E "^cpu " /proc/stat\n'
    'echo "#LOAD"; cat /proc/loadavg\n'
    'echo "#UP"; cut -d" " -f1 /proc/uptime\n'
    'echo "#NCPU"; nproc\n'
    'echo "#MEM"; grep -E "^(MemTotal|MemAvailable|SwapTotal|SwapFree):" /proc/meminfo\n'
    'echo "#DF"; df -P -k / | tail -1\n'
    'echo "#GPU"; nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu '
    "--format=csv,noheader,nounits 2>/dev/null\n"
    'echo "#END"\n'
)
_PROBE_OUTPUT = """#S1
cpu  100 0 100 800 0 0 0 0 0 0
#S2
cpu  150 0 150 850 0 0 0 0 0 0
#LOAD
0.50 0.40 0.30 1/100 1234
#UP
12345.67
#NCPU
8
#MEM
MemTotal:       16000000 kB
MemAvailable:    6000000 kB
SwapTotal:       2000000 kB
SwapFree:        1500000 kB
#DF
/dev/sda1 100000000 40000000 60000000 40% /
#GPU
NVIDIA A100, 37, 1024, 40960, 55
#END
"""


def _proc(argv: Any, rc: int | None = 0, out: bytes = b"", err: bytes = b"", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=out, stderr=err, timed_out=timed_out,
                         duration_ms=1.0)


class FakeHostRunner:
    """Answers ssh, sysctl, df, memory_pressure and ioreg like the real tools; records argv and stdin."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], bytes | None, float]] = []

    def __call__(self, argv: Any, stdin: bytes | None, timeout: float) -> ProcessResult:
        argv = list(argv)
        self.calls.append((argv, stdin, timeout))
        if argv[:2] == ["ssh", "-G"]:
            alias = argv[-1]
            host = alias if alias == "no-block" else "10.0.0.5"
            return _proc(argv, 0, f"user me\nhostname {host}\nport 2222\n".encode())
        if argv[0] == "ssh":
            alias = argv[argv.index("--") + 1]
            if alias == "dead-box":
                return _proc(argv, 255, b"", b"ssh: connect to host 10.0.0.9 port 22: Connection refused\n")
            if alias == "slow-box":
                return _proc(argv, None, timed_out=True)
            if alias == "cut-box":
                return _proc(argv, 0, _PROBE_OUTPUT.replace("#END\n", "").encode())
            return _proc(argv, 0, _PROBE_OUTPUT.encode())
        if argv[:2] == ["sysctl", "-n"] and argv[2] == "kern.boottime":
            return _proc(argv, 0, b"{ sec = 1000, usec = 0 } Thu Jan  1 00:16:40 1970\n")
        if argv[:2] == ["sysctl", "-n"]:
            return _proc(argv, 0, b"8\n17179869184\n{ 1.50 1.20 1.00 }\n")
        if argv[0] == "df":
            return _proc(argv, 0, b"Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                                  b"/dev/disk3s1 1000000 400000 600000 40% /\n")
        if argv[0] == "/usr/bin/memory_pressure":
            return _proc(argv, 0, b"The system has 17179869184 bytes\nSystem-wide memory free percentage: 25%\n")
        if argv[0] == "ioreg":
            return _proc(argv, 0, b'"Device Utilization %"=12, "In use system memory"=123456\n')
        return _proc(argv, 127, b"", b"command not found")


def _ticks() -> Any:
    samples = iter([[100, 50, 800, 0], [150, 70, 820, 0]])
    return lambda: next(samples)


def test_remote_probe_and_ssh_argv_match_the_legacy_shape(tmp_path: Path) -> None:
    assert REMOTE_PROBE == _LEGACY_PROBE
    runner = FakeHostRunner()
    with tempfile.TemporaryDirectory(prefix="mpws-", dir="/tmp") as td:
        mux_dir = Path(td) / "mux"
        hosts = HostsService(HostsSettings(), mux_dir=mux_dir, runner=runner, cpu_ticks=_ticks())
        argv = hosts.ssh_argv("gpu-box")
        assert argv == ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ControlMaster=auto",
                        "-o", f'ControlPath="{mux_dir}/%C"', "-o", "ControlPersist=60",
                        "--", "gpu-box", "/bin/sh", "-s"]
        assert oct(mux_dir.stat().st_mode & 0o777) == "0o700"
        for bad in ("-oProxyCommand=x", "a b", ""):
            try:
                hosts.ssh_argv(bad)
            except ValueError:
                continue
            raise AssertionError(f"alias {bad!r} was accepted")

    parsed = parse_remote_probe(_PROBE_OUTPUT)
    assert parsed == {"state": "ok", "cpu": 66.7, "load": [0.5, 0.4, 0.3], "uptime": 12345, "ncpu": 8,
                      "mem": {"used_kb": 10000000, "total_kb": 16000000},
                      "swap": {"used_kb": 500000, "total_kb": 2000000},
                      "disk": {"used_kb": 40000000, "total_kb": 100000000},
                      "gpus": [{"name": "NVIDIA A100", "util": 37, "mem_used_mib": 1024, "mem_total_mib": 40960,
                                "temp": 55}]}
    assert parse_remote_probe(_PROBE_OUTPUT.replace("#END\n", "")) == {"state": "truncated"}
    assert parse_remote_probe("garbage\n#END\n")["state"] == "probe_failed"
    assert classify_ssh_failure(255, "ssh: Could not resolve hostname x")[0] == "unresolved"
    assert classify_ssh_failure(255, "Permission denied (publickey)")[0] == "denied"
    assert classify_ssh_failure(255, "connect: No route to host")[0] == "unreachable"
    assert classify_ssh_failure(127, "")[0] == "probe_failed"


def test_host_sampling_runs_the_legacy_command_through_the_runner(tmp_path: Path) -> None:
    hosts_file = tmp_path / "hosts.yaml"
    hosts_file.write_text(yaml.safe_dump({"hosts": [
        {"alias": "local", "label": "This Mac"}, {"alias": "gpu-box", "label": "GPU"},
        {"alias": "dead-box"}, {"alias": "slow-box"}, {"alias": "cut-box"}, {"alias": "-bad"},
        {"alias": "gpu-box", "label": "duplicate"}]}))
    runner = FakeHostRunner()
    clock = [5000.0]
    mux_root = tempfile.TemporaryDirectory(prefix="mpws-", dir="/tmp")
    hosts = HostsService(HostsSettings(hosts_file=hosts_file), mux_dir=Path(mux_root.name) / "mux", runner=runner,
                         cpu_ticks=_ticks(), clock=lambda: clock[0])

    async def run() -> None:
        stats = (await hosts.stats({})).body
        rows = {r["alias"]: r for r in stats["hosts"]}
        assert list(rows) == ["local", "gpu-box", "dead-box", "slow-box", "cut-box"]
        assert rows["gpu-box"]["state"] == "ok" and rows["gpu-box"]["cpu"] == 66.7 and rows["gpu-box"]["label"] == "GPU"
        assert rows["dead-box"]["state"] == "refused" and "Connection refused" in rows["dead-box"]["detail"]
        assert rows["slow-box"]["state"] == "timeout"
        assert rows["cut-box"]["state"] == "truncated" and "#END" in rows["cut-box"]["detail"]
        local = rows["local"]
        assert local["cpu"] == 77.8 and local["ncpu"] == 8 and local["load"] == [1.5, 1.2, 1.0]
        assert local["mem"] == {"used_kb": 12582912, "total_kb": 16777216}
        assert local["disk"] == {"used_kb": 400000, "total_kb": 1000000}
        assert local["gpus"] == [{"name": "Apple GPU", "util": 12, "mem_used_bytes": 123456}]
        assert local["uptime"] == 4000
        ssh_calls = [(argv, stdin, timeout) for argv, stdin, timeout in runner.calls if argv[0] == "ssh"]
        assert {c[0][c[0].index("--") + 1] for c in ssh_calls} == {"gpu-box", "dead-box", "slow-box", "cut-box"}
        assert all(stdin == _LEGACY_PROBE.encode() and timeout == 12.0 for _, stdin, timeout in ssh_calls)

        listing = (await hosts.hosts_get({})).body["hosts"]
        assert listing[0] == {"alias": "local", "label": "This Mac", "local": True, "resolved": True,
                              "hostname": "", "port": 0}
        assert listing[1]["resolved"] is True and listing[1]["hostname"] == "10.0.0.5" and listing[1]["port"] == 2222
        assert ["ssh", "-G", "--", "gpu-box"] in [c[0] for c in runner.calls]

    try:
        asyncio.run(run())
    finally:
        mux_root.cleanup()


def test_hosts_inventory_save_validates_and_writes_atomically(tmp_path: Path) -> None:
    hosts_file = tmp_path / "hosts.yaml"
    hosts = HostsService(HostsSettings(hosts_file=hosts_file), mux_dir=tmp_path / "mux", runner=FakeHostRunner())

    async def run() -> None:
        for body, detail in (
                ({"hosts": "x"}, "hosts 必须是数组"),
                ({"hosts": [1]}, "hosts[0] 必须是对象"),
                ({"hosts": [{"alias": "-o"}]}, "hosts[0].alias 不是合法别名（只允许字母数字和 . _ -，不能以 - 开头）"),
                ({"hosts": [{"alias": "a"}, {"alias": "a"}]}, "hosts[1].alias「a」重复"),
                ({"hosts": [{"alias": f"h{i}"} for i in range(33)]}, "最多 32 台")):
            reply = await hosts.hosts_save(body)
            assert (reply.status, reply.body) == (400, {"error": "bad_request", "detail": detail}), body
        assert not hosts_file.exists()
        saved = await hosts.hosts_save({"hosts": [{"alias": "local", "label": "Mac"},
                                                  {"alias": "no-block", "label": "x" * 80}]})
        assert saved.body == {"ok": True, "count": 2}
        text = hosts_file.read_text()
        assert text.startswith("# Monitored hosts") and "~/.ssh/config" in text
        assert hosts.load_hosts() == [{"alias": "local", "label": "Mac"}, {"alias": "no-block", "label": "x" * 64}]
        listing = (await hosts.hosts_get({})).body["hosts"]
        assert listing[1]["resolved"] is False

    asyncio.run(run())


# ── VPN ──────────────────────────────────────────────────────────────────


class FakeDocker:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], float]] = []
        self.state: dict[str, Any] | None = {"Running": True, "StartedAt": "2026-12-01T10:00:00.123Z",
                                             "Health": {"Status": "healthy"}}
        self.stop_result = (0, b"vpnbox-campus\n")

    def __call__(self, argv: Any, timeout: float) -> ProcessResult:
        argv = list(argv)
        self.calls.append((argv, timeout))
        if argv[1] == "inspect":
            if self.state is None:
                return _proc(argv, 1, b"", b"Error: No such object: vpnbox-campus\n")
            return _proc(argv, 0, json.dumps(self.state).encode())
        if argv[1] == "logs":
            return _proc(argv, 0, b"", b"old Session authentication will expire at Mon Nov 30 08:00:00 2026\n"
                                       b"Session authentication will expire at Tue Dec  1 22:00:00 2026\n")
        if argv[1] == "stop":
            rc, out = self.stop_result
            return _proc(argv, rc, out)
        return _proc(argv, 1, b"unknown")


async def _start_line_server(replies: list[str], seen: list[str]) -> asyncio.Server:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        seen.append(line.decode().strip())
        if replies:
            writer.write((replies.pop(0) + "\n").encode())
            await writer.drain()
        writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", 0)


@dataclass(frozen=True)
class FakeTunnel:
    """Same fields as vpnbox.manage.TunnelProfile, pointing the poke at a local test listener."""

    name: str
    container: str
    poke_host: str
    poke_port: int


def test_vpn_status_and_dial_use_the_vpnbox_control_port_contract(tmp_path: Path) -> None:
    log = tmp_path / "vpnbox.log"
    log.write_text("[other] noise\n[campus] dial failed: auth push timed out\n")
    profiles = tmp_path / "profiles.conf"

    async def run() -> None:
        seen: list[str] = []
        replies = ["dialing", "busy", "kaput"]
        ctrl = await _start_line_server(replies, seen)
        pokes: list[str] = []
        poke = await _start_line_server([], pokes)
        ctrl_port = ctrl.sockets[0].getsockname()[1]
        poke_port = poke.sockets[0].getsockname()[1]
        docker = FakeDocker()
        clock = [datetime(2026, 12, 1, 20, 0, tzinfo=ZoneInfo("UTC")).timestamp()]
        settings = VpnSettings(profiles_file=profiles, control_port=ctrl_port, log_path=log, timezone="UTC")
        loaded: list[Path] = []

        def loader(path: Path) -> dict[str, FakeTunnel]:
            loaded.append(path)
            return {"campus": FakeTunnel("campus", "vpnbox-campus", "127.0.0.1", poke_port)}

        vpn = VpnService(settings, docker=docker, clock=lambda: clock[0], tunnel_loader=loader)
        assert loaded == [profiles] and vpn.tunnel_names == ["campus"]
        try:
            status = (await vpn.status({})).body
            tunnel = status["tunnels"][0]
            expire = datetime(2026, 12, 1, 22, 0, tzinfo=ZoneInfo("UTC")).timestamp()
            assert tunnel["state"] == "up" and tunnel["expire_at"] == expire and tunnel["remaining_s"] == 7200
            assert ["docker", "inspect", "--format", "{{json .State}}", "vpnbox-campus"] in [c[0] for c in docker.calls]

            ghost = await vpn.relogin({"name": "ghost"})
            assert (ghost.status, ghost.body) == (400, {"error": "bad_request",
                                                        "detail": "name must be one of ['campus']"})
            dial = await vpn.relogin({"name": "campus"})
            assert dial.body == {"ok": True, "state": "dialing", "via": "ctrl"} and seen == ["dial campus"]
            docker.state = None
            status = (await vpn.status({})).body["tunnels"][0]
            assert status["state"] == "dialing" and status["detail"] == "[campus] dial failed: auth push timed out"
            clock[0] += 60
            assert (await vpn.status({})).body["tunnels"][0]["state"] == "down"
            busy = await vpn.relogin({"name": "campus"})
            assert (busy.status, busy.body) == (409, {"error": "busy", "detail": "刚刚已请求拨号，请等待十几秒后再试"})
            broken = await vpn.relogin({"name": "campus"})
            assert (broken.status, broken.body["error"], broken.body["detail"]) == (502, "ctrl_error", "kaput")

            # Control port gone: the legacy path stops a live container and pokes the hijacked address.
            ctrl.close()
            await ctrl.wait_closed()
            docker.state = {"Running": True, "StartedAt": "2026-12-01T19:00:00Z", "Health": {"Status": "healthy"}}
            legacy = await vpn.relogin({"name": "campus"})
            assert legacy.body == {"ok": True, "state": "dialing"}
            assert (["docker", "stop", "vpnbox-campus"], 40.0) in docker.calls
            await asyncio.sleep(0.05)
            assert len(pokes) == 1
            clock[0] += 120
            docker.stop_result = (1, b"Error: permission denied\n")
            failed = await vpn.relogin({"name": "campus"})
            assert failed.status == 502 and failed.body["error"] == "stop_failed"
            docker.state = None
            poke.close()
            await poke.wait_closed()
            refused = await vpn.relogin({"name": "campus"})
            assert refused.status == 502 and refused.body["error"] == "poke_failed"
        finally:
            for server in (ctrl, poke):
                server.close()

    asyncio.run(run())


# ── Colab ────────────────────────────────────────────────────────────────


class FakeRegistry:
    def __init__(self) -> None:
        self.slots = {1: "private-user@example.invalid", 2: "second-account@example.invalid"}

    def list_slots(self) -> tuple[tuple[int, ...], int | None]:
        return tuple(sorted(self.slots)), 1

    def resolve(self, slot: int | None = None) -> tuple[int, str]:
        if slot not in self.slots:
            raise ValueError("unknown account slot")
        return slot, self.slots[slot]


class FakeDispatcher:
    """Plays the Colab CLI worker: `cli` runs usage/sessions/unassign, `cli_plan` returns an ssh plan."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, str, Any]] = []
        self.sessions = {1: [("train-1", "ep-abc")], 2: []}
        self.unassign: dict[str, Any] = {"returncode": 0, "stdout": "released", "stderr": ""}
        self.release_really = True

    def dispatch_with_slot(self, slot: int | None, operation_id: str, payload: Any) -> tuple[int, Any]:
        assert slot is not None
        self.calls.append((slot, operation_id, payload))
        if operation_id == "cli_plan":
            return slot, {"argv": ["/opt/colab/bin/colab-account", "--", *payload["args"]],
                          "env": {"COLAB_ACCOUNT": "acct", "HOME": "/managed/home"}, "ssh_identity": "/managed/id"}
        args = payload["args"]
        if args == ["usage"]:
            rate = 2.5 if self.sessions[slot] else 0.0
            return slot, {"returncode": 0, "stdout": f"Current balance: {100.5 - slot}\nUsage rate: {rate}/hr\n"
                                                     f"Active assignments: {len(self.sessions[slot])}\n", "stderr": ""}
        if args == ["sessions"]:
            lines = [f"[{name}] {ep} | Hardware: A100 | Shape: High-RAM | Variant: GPU | Status: running"
                     for name, ep in self.sessions[slot]]
            return slot, {"returncode": 0, "stdout": "\n".join(lines) or "No active sessions", "stderr": ""}
        if args[:2] == ["unassign", "--endpoint"]:
            if self.unassign["returncode"] == 0 and self.release_really:
                self.sessions[slot] = [s for s in self.sessions[slot] if s[1] != args[2]]
            return slot, dict(self.unassign)
        raise ValueError(f"unsupported {args}")


def _colab(tmp_path: Path, dispatcher: FakeDispatcher, clock: list[float]) -> ColabService:
    return ColabService(ColabSettings(), registry=FakeRegistry(), dispatcher=dispatcher,
                        ccu=CcuStore(tmp_path / "ccu.sqlite3"), clock=lambda: clock[0])


def test_colab_parsers_match_legacy_cli_output() -> None:
    assert parse_usage("Current balance: 12.25\nUsage rate: 1.5/hr\nActive assignments: 2\n") == {
        "balance": 12.25, "rate_hr": 1.5, "assignments_count": 2}
    assert parse_usage("nothing") == {"balance": None, "rate_hr": None, "assignments_count": None}
    assert parse_sessions("[colab] header\n[? ] ep-1 | Hardware: T4 | Shape: Standard | Variant: GPU\n") == [
        {"name": "?", "endpoint": "ep-1", "hardware": "T4", "shape": "Standard", "variant": "GPU", "orphan": True}]


def test_colab_status_hides_accounts_and_stop_calls_the_dispatcher(tmp_path: Path) -> None:
    dispatcher = FakeDispatcher()
    clock = [1_000_000.0]
    colab = _colab(tmp_path, dispatcher, clock)

    async def run() -> None:
        status = (await colab.status({"range": ["24h"]})).body
        text = json.dumps(status)
        assert "example.invalid" not in text and "account" not in status["accounts"][0]
        assert status["state"] == "running" and status["balance"] == 99.5 + 98.5
        assert [a["slot"] for a in status["accounts"]] == [1, 2]
        assert status["sessions"][0]["name"] == "train-1" and status["sessions"][0]["slot"] == 1
        assert status["trend"]["accounts"][0]["slot"] == 1

        for body, status, error, detail in (
                ({"account": "ghost@example.invalid", "endpoint": "ep-abc"}, 400, "bad_account", "unknown account"),
                ({"slot": 1, "account": "second-account@example.invalid", "endpoint": "ep-abc"}, 400, "bad_account",
                 "slot 与 account 指向不同身份"),
                ({"slot": "1", "endpoint": "ep-abc"}, 400, "bad_request", "slot 必须是正整数"),
                ({"slot": 1})
                if False else ({"slot": 1}, 400, "bad_request", "需要且仅需要 session 或 endpoint 之一"),
                ({"slot": 1, "session": "a", "endpoint": "b"}, 400, "bad_request", "需要且仅需要 session 或 endpoint 之一"),
                ({"slot": 9, "endpoint": "ep-abc"}, 400, "bad_account", "unknown account slot"),
                ({"slot": 1, "endpoint": "ep-missing"}, 404, "not_found", "该账号实例已不在活跃列表中")):
            reply = await colab.stop(body)
            assert (reply.status, reply.body) == (status, {"error": error, "detail": detail}), body

        dispatcher.unassign = {"returncode": 1, "stdout": "", "stderr": "unassign refused by backend"}
        failed = await colab.stop({"slot": 1, "session": "train-1"})
        assert failed.status == 502 and failed.body["error"] == "stop_failed"
        assert "refused" in failed.body["detail"] and "example.invalid" not in json.dumps(failed.body)

        dispatcher.unassign = {"returncode": 0, "stdout": "ok", "stderr": ""}
        dispatcher.release_really = False
        lying = await colab.stop({"slot": 1, "endpoint": "ep-abc"})
        assert lying.status == 502 and lying.body["detail"] == "ok"

        dispatcher.unassign = {"returncode": None, "stdout": "", "stderr": ""}
        timed = await colab.stop({"slot": 1, "endpoint": "ep-abc"})
        assert (timed.status, timed.body["error"], timed.body["detail"]) == (504, "stop_timeout", "释放超时")

        dispatcher.unassign = {"returncode": 0, "stdout": "released", "stderr": ""}
        dispatcher.release_really = True
        stopped = await colab.stop({"slot": 1, "session": "train-1"})
        assert stopped.status == 200 and stopped.body["ok"] is True
        assert stopped.body["colab"]["sessions"] == []
        unassigns = [c for c in dispatcher.calls if c[1] == "cli" and c[2]["args"][0] == "unassign"]
        assert unassigns[-1] == (1, "cli", {"args": ["unassign", "--endpoint", "ep-abc"], "timeout": 30.0})

    try:
        asyncio.run(run())
    finally:
        colab.close()


def test_ccu_trend_writer_records_samples_outside_status_requests(tmp_path: Path) -> None:
    dispatcher = FakeDispatcher()
    clock = [1_000_000.0]
    colab = _colab(tmp_path, dispatcher, clock)

    async def run() -> None:
        await colab.status({})
        assert colab._ccu is not None
        assert colab._ccu.trend("private-user@example.invalid", now_s=clock[0])["points"] == []
        assert await colab.sample_ccu() == 2
        assert await colab.sample_ccu() == 0
        clock[0] += 301
        dispatcher.sessions[1] = []
        assert await colab.sample_ccu() == 1
        status = (await colab.status({"range": ["1h"]})).body
        trend = status["accounts"][0]["trend"]
        assert trend["range"] == "1h" and len(trend["points"]) == 2
        assert trend["points"][0][1:] == [99.5, 2.5] and trend["points"][1][1:] == [99.5, 0.0]

    try:
        asyncio.run(run())
    finally:
        colab.close()

    store = CcuStore(tmp_path / "direct.sqlite3")
    try:
        assert store.record("a", 1000, 100.0, 2.0, 1)
        assert not store.record("a", 1100, 100.0, 2.0, 1)
        assert not store.record("a", 1100, None, 2.0, 1)
        assert store.record("a", 1200, 97.0, 2.0, 1)
        assert store.record("a", 5000, 99.0, 0.0, 0)
        trend = store.trend("a", "24h", now_s=5000)
        assert trend["spent"]["24h"] == 3.0 and trend["spent"]["1h"] == 0.0
        assert store.sweep(now_s=5000 + 91 * 86400) == 3
    finally:
        store.close()


def test_colab_rows_join_host_sampling_with_the_legacy_proxy_ssh_shape(tmp_path: Path) -> None:
    dispatcher = FakeDispatcher()
    colab = _colab(tmp_path, dispatcher, [1_000_000.0])
    mux_root = tempfile.TemporaryDirectory(prefix="mpws-", dir="/tmp")
    mux_dir = Path(mux_root.name) / "mux"
    try:
        rows = asyncio.run(colab.host_rows())
        assert rows == [{"alias": "colab:slot-1:train-1", "label": "Colab · slot 1 · train-1 · A100 · High-RAM",
                         "colab": True, "account": "private-user@example.invalid", "slot": 1,
                         "session": "train-1", "endpoint": "ep-abc"}]
        argv = colab.ssh_argv(rows[0], ssh_bin="ssh", connect_timeout=6, mux_dir=mux_dir, persist=60)
        host = "colab-" + hashlib.sha256(b"private-user@example.invalid\0train-1").hexdigest()[:32]
        assert argv[:4] == ["ssh", "-T", "-i", "/managed/id"]
        proxy = next(a for a in argv if a.startswith("ProxyCommand="))
        assert "COLAB_ACCOUNT=acct" in proxy and "/opt/colab/bin/colab-account -- ssh --proxy-mode -s train-1" in proxy
        assert argv[-4:] == ["--", f"root@{host}", "/bin/sh", "-s"]
        assert f"HostKeyAlias={host}" in argv and f'ControlPath="{mux_dir}/{host}"' in argv
    finally:
        mux_root.cleanup()
        colab.close()


def test_cards_served_end_to_end_through_the_bundle(tmp_path: Path) -> None:
    hosts_file = tmp_path / "hosts.yaml"
    hosts_file.write_text(yaml.safe_dump({"hosts": [{"alias": "gpu-box", "label": "GPU"}]}))
    dispatcher = FakeDispatcher()
    colab = _colab(tmp_path, dispatcher, [1_000_000.0])
    runner = FakeHostRunner()
    (tmp_path / "docs").mkdir()
    mux_root = tempfile.TemporaryDirectory(prefix="mpws-", dir="/tmp")
    mux_dir = Path(mux_root.name) / "mux"
    config = WorkspaceConfig(docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                             bundle_settings={"control-panel": {"hosts": {"hosts_file": str(hosts_file),
                                                                          "mux_dir": str(mux_dir)}}})
    service = build_control_panel_service(config, overrides=ControlPanelOverrides(
        colab=colab, hosts={"runner": runner, "cpu_ticks": _ticks()}))
    bundle = ControlPanelBundle(service, background=False)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        sockets = bind_sockets(0, address="127.0.0.1")
        server = HTTPServer(app)
        server.add_sockets(sockets)
        base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        http = AsyncHTTPClient(force_instance=True)
        try:
            resp = await http.fetch(base + "/api/hosts/stats", headers=_FETCH)
            stats = json.loads(resp.body)
            aliases = [h["alias"] for h in stats["hosts"]]
            assert aliases == ["gpu-box", "colab:slot-1:train-1"]
            colab_row = stats["hosts"][1]
            assert colab_row["dynamic"] == "colab" and colab_row["state"] == "ok" and "account" not in colab_row
            ssh_calls = [c[0] for c in runner.calls if c[0][0] == "ssh" and c[0][1] == "-T"]
            assert any("root@colab-" in " ".join(a) for a in ssh_calls)
            resp = await http.fetch(base + "/api/colab/stop", method="POST", raise_error=False,
                                    headers={**_FETCH, "Content-Type": "application/json"},
                                    body=json.dumps({"slot": 1, "endpoint": "ep-abc"}).encode())
            assert resp.code == 200 and json.loads(resp.body)["ok"] is True
            resp = await http.fetch(base + "/api/hosts/save", method="POST", raise_error=False,
                                    headers={**_FETCH, "Content-Type": "application/json"},
                                    body=json.dumps({"hosts": [{"alias": "local"}]}).encode())
            assert resp.code == 200 and yaml.safe_load(hosts_file.read_text())["hosts"] == [{"alias": "local",
                                                                                             "label": ""}]
        finally:
            http.close()
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
            close_workspace_app(app)

    try:
        asyncio.run(run())
        assert any(f'ControlPath="{mux_dir}/%C"' in c[0] for c in runner.calls if c[0][0] == "ssh")
    finally:
        mux_root.cleanup()
    assert not os.path.exists(tmp_path / "state" / "colab-ccu.sqlite3")
