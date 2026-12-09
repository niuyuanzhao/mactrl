"""Wave 9 parity tests for the hosts, VPN and Colab control-panel cards."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import pkgutil
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml

from mpcolab.slots import Account, Registry, SlotRegistry, save_registry
from mpcore.process import ProcessResult
from vpnbox import manage as vpnbox_manage
from mpworkspace.control_panel.colab import CcuStore, ColabService, ColabSettings
from mpworkspace.control_panel.hosts import (
    MUX_DIR_MAX_BYTES,
    MUX_SOCKET_NAME_MAX,
    MUX_TEMP_SUFFIX,
    SUN_PATH_MAX,
    HostsService,
    HostsSettings,
    mux_dir_fits,
    parse_remote_probe,
    short_mux_dir,
)
from mpworkspace.control_panel.vpn import VpnService, VpnSettings

_PROBE_OK = (
    "#S1\ncpu  100 0 100 800 0 0 0 0 0 0\n"
    "#S2\ncpu  120 0 120 860 0 0 0 0 0 0\n"
    "#LOAD\n0.10 0.20 0.30 1/10 1\n#NCPU\n4\n#END\n"
)


def _proc(argv: Any, rc: int | None = 0, out: bytes = b"", err: bytes = b"", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=out, stderr=err, timed_out=timed_out,
                         duration_ms=1.0)


def _short_tmp_mux() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="mpws-", dir="/tmp")


# ── Hosts parity ─────────────────────────────────────────────────────────


def test_hosts_defaults_and_short_mux_dir_bounds(tmp_path: Path) -> None:
    defaults = HostsSettings()
    assert (defaults.connect_timeout_s, defaults.mux_persist_s, defaults.sample_timeout_s, defaults.max_hosts) == (
        6, 60, 12.0, 32)
    assert MUX_DIR_MAX_BYTES == SUN_PATH_MAX - 1 - MUX_SOCKET_NAME_MAX - MUX_TEMP_SUFFIX == 45

    short_cache = Path("/tmp/c")
    short_home = Path("/tmp/h")
    assert short_mux_dir(short_cache, short_home) == short_cache / "host-mux"
    assert not (short_cache / "host-mux").exists()

    long_cache = Path("/var/tmp/long-app-dir/Library/Caches/macos-platform/workspace")
    home_ok = Path("/var/tmp/u0")
    picked = short_mux_dir(long_cache, home_ok)
    assert picked == home_ok / "Library" / "Caches" / "mpws-mux"
    assert mux_dir_fits(picked)
    assert not picked.exists()

    mid_home = Path("/var/tmp/longer-user-name")
    picked_mid = short_mux_dir(long_cache, mid_home)
    assert picked_mid == mid_home / ".cache" / "mpws-mux"
    assert mux_dir_fits(picked_mid)

    too_long_home = Path("/var/tmp/" + "x" * 60)
    with pytest.raises(ValueError, match="control-panel.hosts.mux_dir"):
        short_mux_dir(long_cache, too_long_home)

    with pytest.raises(ValueError, match="mux_dir"):
        HostsSettings(mux_dir=Path("/tmp/" + "a" * 50))
    with pytest.raises(ValueError, match="mux_dir"):
        HostsSettings(mux_dir=Path("relative/mux"))


def test_hosts_save_roundtrip_guards_and_executor_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hosts_file = tmp_path / "hosts.yaml"
    with _short_tmp_mux() as td:
        hosts = HostsService(HostsSettings(hosts_file=hosts_file), mux_dir=Path(td) / "mux")

        real_load = yaml.safe_load
        monkeypatch.setattr(yaml, "safe_load", lambda _text: (_ for _ in ()).throw(yaml.YAMLError("bad yaml")))
        ok_flag, detail = hosts.save_hosts([{"alias": "box", "label": ""}])
        assert (ok_flag, detail) == (False, "生成的 YAML 解析失败，已放弃写入：bad yaml")
        assert not hosts_file.exists()

        monkeypatch.setattr(yaml, "safe_load", lambda _text: {"hosts": "not-a-list"})
        assert hosts.save_hosts([{"alias": "box", "label": ""}]) == (False, "生成的 YAML 里 hosts 不是列表，已放弃写入")

        monkeypatch.setattr(yaml, "safe_load", lambda _text: {"hosts": []})
        assert hosts.save_hosts([{"alias": "box", "label": ""}]) == (False, "生成的 YAML 条目数不一致，已放弃写入")
        monkeypatch.setattr(yaml, "safe_load", real_load)

        # Unexpected exception inside save_hosts becomes 500 write_failed with truncated detail.
        boom = "disk-" + "z" * 250
        monkeypatch.setattr(hosts, "save_hosts", lambda _clean: (_ for _ in ()).throw(RuntimeError(boom)))
        reply = asyncio.run(hosts.hosts_save({"hosts": [{"alias": "box"}]}))
        assert reply.status == 500
        assert reply.body == {"error": "write_failed", "detail": boom[:200]}

        # Unconfigured hosts_file must not 500.
        unconfigured = HostsService(HostsSettings(), mux_dir=Path(td) / "mux")
        no_file = asyncio.run(unconfigured.hosts_save({"hosts": [{"alias": "box"}]}))
        assert no_file.status != 500 and no_file.body["error"] == "not_configured"


def test_hosts_probe_legacy_messages_and_per_row_bad_alias_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert parse_remote_probe("garbage\n#END\n") == {
        "state": "probe_failed",
        "detail": "无法识别输出格式：未解析出任何指标",
    }

    def runner(argv: Any, _stdin: bytes | None, _timeout: float) -> ProcessResult:
        argv = list(argv)
        if argv[0] == "missing-ssh":
            raise FileNotFoundError("no such file")
        if argv[0] in ("sysctl", "df", "/usr/bin/memory_pressure", "ioreg"):
            return _proc(argv, None, timed_out=True)
        alias = argv[argv.index("--") + 1]
        if alias == "cut":
            return _proc(argv, 0, b"#S1\ncpu 1 2 3 4 5\n")
        return _proc(argv, 0, _PROBE_OK.encode())

    with _short_tmp_mux() as td:
        mux = Path(td) / "mux"
        missing = HostsService(HostsSettings(ssh_bin="missing-ssh"), mux_dir=mux, runner=runner)
        res = asyncio.run(missing.sample_argv(missing.ssh_argv("box")))
        assert res["state"] == "probe_failed" and res["detail"] == "命令不存在：missing-ssh"

        hosts = HostsService(HostsSettings(), mux_dir=mux, runner=runner, cpu_ticks=lambda: [1, 1, 1, 1])
        cut = asyncio.run(hosts.sample_argv(hosts.ssh_argv("cut")))
        assert cut["state"] == "truncated" and cut["detail"] == "输出缺少 #END，可能是复用连接中途断开"

        local = asyncio.run(hosts.sample_local())
        assert local["state"] == "probe_failed" and local["detail"] == "sysctl 和 df 均未能运行"

        # A bad alias injected past load_hosts fails only its own row; healthy siblings still sample.
        monkeypatch.setattr(hosts, "load_hosts", lambda: [{"alias": "-bad", "label": "Broken"},
                                                          {"alias": "good", "label": "Good"}])
        stats = asyncio.run(hosts.stats({})).body
        by_alias = {row["alias"]: row for row in stats["hosts"]}
        assert by_alias["-bad"]["state"] == "failed" and "invalid host alias" in by_alias["-bad"]["detail"]
        assert by_alias["good"]["state"] == "ok" and by_alias["good"]["ncpu"] == 4


# ── VPN parity ───────────────────────────────────────────────────────────


def test_vpn_profiles_loaded_from_vpnbox_manage_and_unreadable_hides_card(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    defaults = VpnSettings()
    assert (defaults.timezone, defaults.dial_grace_s, defaults.stop_timeout_s) == ("America/New_York", 30.0, 40.0)
    assert defaults.control_port is None and defaults.profiles_file is None

    # Unreadable/absent profiles file logs once and produces an empty tunnel list without failing startup.
    with caplog.at_level("WARNING"):
        empty_vpn = VpnService(VpnSettings(profiles_file=tmp_path / "missing.conf"))
    assert empty_vpn.tunnel_names == []
    assert asyncio.run(empty_vpn.status({})).body["tunnels"] == []
    assert any("missing.conf" in rec.message for rec in caplog.records)

    # Real vpnbox.manage.tunnel_profiles parser loads the authoritative profiles.conf.
    profiles_file = tmp_path / "profiles.conf"
    profiles_file.write_text(
        "# name | server | group | prefix | targets | description\n"
        "campus | https://vpn.example.invalid | GENERAL | 192.0.2 | host.example.invalid:22 | Campus\n",
        encoding="utf-8",
    )
    docker_calls: list[list[str]] = []

    def docker(argv: Any, _timeout: float) -> ProcessResult:
        argv = list(argv)
        docker_calls.append(argv)
        if argv[1] == "inspect":
            return _proc(argv, 0, json.dumps({"Running": True, "StartedAt": "2026-12-01T15:00:00Z",
                                              "Health": {"Status": "healthy"}}).encode())
        if argv[1] == "logs":
            # 12:00 EST (America/New_York in Dec) == 17:00 UTC.
            return _proc(argv, 0, b"", b"Session authentication will expire at Tue Dec  1 12:00:00 2026\n")
        return _proc(argv, 1, b"unexpected")

    now = datetime(2026, 12, 1, 16, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    vpn = VpnService(VpnSettings(profiles_file=profiles_file), docker=docker, clock=lambda: now)
    assert vpn.tunnel_names == ["campus"]
    status = asyncio.run(vpn.status({})).body
    row = status["tunnels"][0]
    expected_expire = datetime(2026, 12, 1, 12, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
    assert row["name"] == "campus" and row["state"] == "up"
    assert row["expire_at"] == expected_expire and row["remaining_s"] == 3600
    assert ["docker", "inspect", "--format", "{{json .State}}", "vpnbox-campus"] in docker_calls


def test_vpn_status_legacy_errors_and_ctrl_dial_protocol(tmp_path: Path) -> None:
    profiles_file = tmp_path / "profiles.conf"
    profiles_file.write_text(
        "campus | https://vpn.example.invalid | | 192.0.2 | host.example.invalid:22 | Campus\n",
        encoding="utf-8",
    )

    def missing_docker(_argv: Any, _timeout: float) -> ProcessResult:
        raise FileNotFoundError("docker")

    vpn_missing = VpnService(VpnSettings(profiles_file=profiles_file), docker=missing_docker)
    row = asyncio.run(vpn_missing.status({})).body["tunnels"][0]
    assert (row["state"], row["detail"]) == ("docker_unavailable", "docker CLI 不存在")

    vpn_timeout = VpnService(VpnSettings(profiles_file=profiles_file),
                             docker=lambda argv, _t: _proc(argv, None, timed_out=True))
    row = asyncio.run(vpn_timeout.status({})).body["tunnels"][0]
    assert (row["state"], row["detail"]) == ("docker_unavailable", "docker 超时")

    vpn_bad_json = VpnService(VpnSettings(profiles_file=profiles_file),
                              docker=lambda argv, _t: _proc(argv, 0, b"not-json"))
    row = asyncio.run(vpn_bad_json.status({})).body["tunnels"][0]
    assert (row["state"], row["detail"]) == ("docker_unavailable", "inspect 输出不是 JSON")

    # Control port replies through vpnbox.manage.ctrl_dial.
    async def run_ctrl() -> None:
        replies = ["dialing", "busy", "err bad profile"]
        seen: list[str] = []

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            seen.append((await reader.readline()).decode().strip())
            writer.write((replies.pop(0) + "\n").encode())
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        vpn = VpnService(VpnSettings(profiles_file=profiles_file, control_port=port),
                         docker=lambda argv, _t: _proc(argv, 1, b"", b"No such container"))
        try:
            r1 = await vpn.relogin({"name": "campus"})
            assert (r1.status, r1.body) == (200, {"ok": True, "state": "dialing", "via": "ctrl"})
            r2 = await vpn.relogin({"name": "campus"})
            assert (r2.status, r2.body) == (409, {"error": "busy", "detail": "刚刚已请求拨号，请等待十几秒后再试"})
            r3 = await vpn.relogin({"name": "campus"})
            assert (r3.status, r3.body) == (502, {"error": "ctrl_error", "detail": "err bad profile"})
            assert seen == ["dial campus", "dial campus", "dial campus"]

            # Control port down during dial grace -> 409 dialing; poke error with empty message -> "" detail.
            server.close()
            await server.wait_closed()
            r4 = await vpn.relogin({"name": "campus"})
            assert (r4.status, r4.body) == (409, {"error": "dialing"})
        finally:
            server.close()

    asyncio.run(run_ctrl())

    # Empty TimeoutError on poke yields detail == "" (legacy str(e)[:200]), not "TimeoutError".
    async def run_empty_poke_error() -> None:
        tunnels = vpnbox_manage.tunnel_profiles(profiles_file)
        assert tunnels["campus"].poke_host == "192.0.2.1" and tunnels["campus"].poke_port == 22

        class _TimeoutOpen:
            def __call__(self, *_a: Any, **_kw: Any) -> Any:
                raise TimeoutError()

        vpn = VpnService(VpnSettings(profiles_file=profiles_file),
                         docker=lambda argv, _t: _proc(argv, 1, b"", b"No such container"),
                         ctrl_dial=lambda *_a, **_kw: None)
        orig = asyncio.open_connection
        asyncio.open_connection = _TimeoutOpen()  # type: ignore[assignment]
        try:
            reply = await vpn.relogin({"name": "campus"})
        finally:
            asyncio.open_connection = orig
        assert (reply.status, reply.body) == (502, {"error": "poke_failed", "detail": ""})

    asyncio.run(run_empty_poke_error())


# ── Colab parity ─────────────────────────────────────────────────────────


def _make_real_registry(tmp_path: Path) -> Path:
    cli = tmp_path / "fake-colab"
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o700)
    accounts = []
    for slot, name in ((1, "alpha"), (2, "beta")):
        home = tmp_path / name
        home.mkdir(mode=0o700)
        adc = home / "adc.json"
        adc.write_text("{}")
        adc.chmod(0o600)
        accounts.append(Account(
            account_id=name, auth="adc", home=home, sessions=home / "sessions.json",
            keepalive_dir=home / "keepalive", cli=cli, adc=adc, slot=slot,
        ))
    reg_path = tmp_path / "registry.json"
    save_registry(reg_path, Registry(tuple(accounts), default_account="alpha"))
    return reg_path


class _ParityDispatcher:
    def __init__(self) -> None:
        self.usage_out: dict[int, dict[str, Any]] = {
            1: {"returncode": 0, "stdout": "Current balance: 10.0\nUsage rate: 1.0/hr\nActive assignments: 2\n",
                "stderr": ""},
            2: {"returncode": 0, "stdout": "Current balance: 5.0\nUsage rate: 0.0/hr\nActive assignments: 0\n",
                "stderr": ""},
        }
        self.sessions_out: dict[int, dict[str, Any]] = {
            1: {"returncode": 0,
                "stdout": ("[train] ep-1 | Hardware: A100 | Shape: High-RAM | Variant: GPU\n"
                           "[?] ep-orphan | Hardware: T4 | Shape: Standard | Variant: GPU\n"),
                "stderr": ""},
            2: {"returncode": 0, "stdout": "No active sessions\n", "stderr": ""},
        }
        self.unassign: dict[str, Any] = {"returncode": 0, "stdout": "", "stderr": ""}
        self.release = True

    def dispatch_with_slot(self, slot: int | None, operation_id: str, payload: Any) -> tuple[int, Any]:
        assert slot is not None
        if operation_id == "cli_plan":
            return slot, {"argv": ["/bin/echo"], "env": {"HOME": "/tmp"}, "ssh_identity": None}
        args = payload["args"]
        if args == ["usage"]:
            return slot, dict(self.usage_out[slot])
        if args == ["sessions"]:
            return slot, dict(self.sessions_out[slot])
        if args[:2] == ["unassign", "--endpoint"]:
            if self.release and self.unassign["returncode"] == 0:
                lines = [ln for ln in self.sessions_out[slot]["stdout"].splitlines() if args[2] not in ln]
                self.sessions_out[slot]["stdout"] = "\n".join(lines) or "No active sessions\n"
            return slot, dict(self.unassign)
        raise ValueError(args)


def test_colab_default_worker_factory_status_messages_and_host_rows(tmp_path: Path) -> None:
    defaults = ColabSettings()
    assert defaults.worker_factory == "mpcolab.dispatch:CliWorker"
    assert pkgutil.resolve_name(defaults.worker_factory).__name__ == "CliWorker"

    reg_path = _make_real_registry(tmp_path)
    disp = _ParityDispatcher()
    colab = ColabService(ColabSettings(slots_file=reg_path), registry=SlotRegistry(reg_path), dispatcher=disp,
                         ccu=CcuStore(tmp_path / "ccu.sqlite3"), clock=lambda: 1000.0)
    try:
        rows = asyncio.run(colab.host_rows())
        assert [(r["alias"], r["label"], r["session"]) for r in rows] == [
            ("colab:slot-1:train", "Colab · slot 1 · train · A100 · High-RAM", "train"),
            ("colab:slot-1:ep-orphan", "Colab · slot 1 · 未命名 · T4", None),
        ]

        # Over-long mux_dir is refused by colab.ssh_argv before ssh fails obscurely.
        with pytest.raises(ValueError, match="unix socket"):
            colab.ssh_argv(rows[0], ssh_bin="ssh", connect_timeout=6, mux_dir=Path("/tmp/" + "x" * 60), persist=60)

        # Incomplete usage, unrecognized sessions, and CLI timeout details match legacy strings.
        disp.usage_out[1] = {"returncode": 0, "stdout": "Current balance: 10.0\n", "stderr": ""}
        disp.sessions_out[1] = {"returncode": 0, "stdout": "unexpected banner\n", "stderr": ""}
        disp.usage_out[2] = {"returncode": None, "stdout": "", "stderr": ""}
        status = asyncio.run(colab.status({"force": ["1"]})).body
        a1, a2 = status["accounts"]
        assert [e["detail"] for e in a1["errors"]] == ["colab usage 输出不完整", "colab sessions 输出格式未识别"]
        assert a2["errors"] == [{"operation": "usage", "state": "timeout", "detail": "timeout"}]
        assert "alpha" not in json.dumps(status) and "beta" not in json.dumps(status)
    finally:
        colab.close()


def test_colab_stop_legacy_validation_account_compat_and_races(tmp_path: Path) -> None:
    reg_path = _make_real_registry(tmp_path)
    disp = _ParityDispatcher()
    colab = ColabService(ColabSettings(slots_file=reg_path), registry=SlotRegistry(reg_path), dispatcher=disp,
                         ccu=CcuStore(tmp_path / "ccu.sqlite3"), clock=lambda: 1000.0)

    async def run() -> None:
        # Validation messages match legacy literals byte-for-byte.
        for body, status, err, detail in (
            ({}, 400, "bad_request", "需要显式 slot"),
            ({"slot": 0, "endpoint": "ep-1"}, 400, "bad_request", "slot 必须是正整数"),
            ({"slot": True, "endpoint": "ep-1"}, 400, "bad_request", "slot 必须是正整数"),
            ({"account": "", "endpoint": "ep-1"}, 400, "bad_request", "account 必须是非空字符串"),
            ({"slot": 1}, 400, "bad_request", "需要且仅需要 session 或 endpoint 之一"),
            ({"slot": 1, "session": "bad name!"}, 400, "bad_request", "session/endpoint 格式不合法"),
            ({"slot": 99, "endpoint": "ep-1"}, 400, "bad_account", "unknown account slot"),
            ({"slot": 1, "account": "beta", "endpoint": "ep-1"}, 400, "bad_account", "slot 与 account 指向不同身份"),
        ):
            reply = await colab.stop(body)
            assert (reply.status, reply.body) == (status, {"error": err, "detail": detail}), body

        # Busy lock returns 409 with legacy message.
        lock = colab._stop_locks.setdefault((1, "ep-1"), asyncio.Lock())
        async with lock:
            busy = await colab.stop({"slot": 1, "session": "train"})
        assert (busy.status, busy.body) == (409, {"error": "busy", "detail": "正在释放该实例"})

        # Still active with empty stdout/stderr uses legacy colab.still_active detail.
        disp.release = False
        still = await colab.stop({"slot": 1, "endpoint": "ep-1"})
        assert (still.status, still.body["error"], still.body["detail"]) == (502, "stop_failed", "实例仍在活跃列表中")
        assert "alpha" not in json.dumps(still.body)

        # Account-only legacy compat works and hides account IDs in the reply.
        disp.release = True
        compat = await colab.stop({"account": "alpha", "endpoint": "ep-orphan"})
        assert compat.status == 200 and compat.body["ok"] is True
        assert "alpha" not in json.dumps(compat.body)

        # Matching slot + account works.
        both = await colab.stop({"slot": 1, "account": "alpha", "session": "train"})
        assert both.status == 200 and both.body["ok"] is True
        assert both.body["colab"]["sessions"] == []

        # Unconfigured service returns 400 bad_account (matches legacy missing-registry AccountError).
        unconf = ColabService(ColabSettings(), registry=None, dispatcher=None, ccu=None)
        unconf_reply = await unconf.stop({"slot": 1, "endpoint": "ep-1"})
        assert unconf_reply.status == 400 and unconf_reply.body["error"] == "bad_account"

    try:
        asyncio.run(run())
    finally:
        colab.close()


def test_colab_stop_stale_target_message(tmp_path: Path) -> None:
    reg_path = _make_real_registry(tmp_path)
    disp = _ParityDispatcher()
    colab = ColabService(ColabSettings(slots_file=reg_path), registry=SlotRegistry(reg_path), dispatcher=disp,
                         ccu=CcuStore(tmp_path / "ccu.sqlite3"), clock=lambda: 1000.0)
    original_snapshot = colab.slot_snapshot
    calls = [0]

    async def drifting_snapshot(slot: int, *, force: bool = False) -> dict[str, Any]:
        calls[0] += 1
        snap = await original_snapshot(slot, force=force)
        if calls[0] == 2:
            snap["sessions"] = [{**snap["sessions"][0], "endpoint": "ep-new"}]
        return snap

    colab.slot_snapshot = drifting_snapshot  # type: ignore[method-assign]
    try:
        reply = asyncio.run(colab.stop({"slot": 1, "session": "train"}))
        assert (reply.status, reply.body) == (409, {"error": "stale_target", "detail": "实例已变化，请刷新后重试"})
    finally:
        colab.close()
