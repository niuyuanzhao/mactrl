"""Relocated tests for mpworkspace.codeserver (codeserver_agent, CodeServerOwner, and lifecycle actions)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mpcore.launchd import ServiceSpec
from mpcore.lease import ExclusiveLease, LeaseRejectedError
from mpcore.process import ProcessResult
from mpworkspace import codeserver as ws_codeserver
from mpworkspace.codeserver import (
    CheckReport,
    InstallResult,
    codeserver_settings_from_profile,
    run_codeserver_action,
    run_codeserver_phase,
)
from mpworkspace.codeserver.codeserver import CodeServerOwner
from mpworkspace.codeserver.codeserver_agent import (
    build_codeserver_argv,
    enable_dataless_materialization,
    main as codeserver_main,
)


def _create_fake_codeserver_root(tmp_path: Path) -> Path:
    root = tmp_path / "code-server"
    node_path = root / "lib" / "node"
    node_path.parent.mkdir(parents=True)
    node_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node_path.chmod(0o755)
    return root


def _proc(argv, code=0, stdout=b"", stderr=b"") -> ProcessResult:
    return ProcessResult(
        argv=list(argv),
        returncode=code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        duration_ms=0,
    )


def _codeserver_profile(tmp_path: Path, agents: Path) -> Any:
    settings_dir = tmp_path / "host" / "codeserver"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "settings.json").write_text('{"editor.fontSize": 14}\n', encoding="utf-8")
    (settings_dir / "codeserver.yaml").write_text(
        "version: 4.99.0\nsha256: " + "a" * 64 + "\n"
        "settings_source: settings.json\nbind_addr: 127.0.0.1:19100\n",
        encoding="utf-8",
    )
    anchor = SimpleNamespace(executable="/Applications/Host.app/Contents/MacOS/host")
    host = SimpleNamespace(
        codeserver_settings="codeserver/codeserver.yaml",
        anchor=anchor,
        labels=SimpleNamespace(codeserver="org.macos-platform.codeserver"),
    )
    service = ServiceSpec(
        label="org.macos-platform.codeserver",
        program_arguments=["/Applications/Host.app/Contents/MacOS/host", "--", "/bin/true"],
        plist_dir=str(agents),
        run_at_load=True,
        keep_alive=True,
    )
    return SimpleNamespace(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        machine=SimpleNamespace(host_dir=str(tmp_path / "host")),
        host=host,
        services=[service],
    )


def test_enable_dataless_materialization_darwin_and_non_darwin() -> None:
    assert enable_dataless_materialization(platform="linux") is False

    calls: list[tuple[int, int, int]] = []

    class _FakeLibc:
        def __init__(self) -> None:
            self.policy = 0

        def setiopolicy_np(self, iotype: int, scope: int, policy: int) -> int:
            calls.append((iotype, scope, policy))
            self.policy = policy
            return 0

        def getiopolicy_np(self, iotype: int, scope: int) -> int:
            assert (iotype, scope) == (3, 0)
            return self.policy

    assert enable_dataless_materialization(platform="darwin", libc_loader=_FakeLibc) is True
    assert calls == [(3, 0, 2)]

    class _FailingLibc:
        def setiopolicy_np(self, *_args: Any) -> int:
            return -1

    assert enable_dataless_materialization(platform="darwin", libc_loader=_FailingLibc) is False


def test_build_codeserver_argv_and_cli_dry_run_and_execv(tmp_path: Path, capsys) -> None:
    root = _create_fake_codeserver_root(tmp_path)
    cfg = tmp_path / "config.yaml"
    ws = tmp_path / "workspace"
    ws.mkdir()

    argv = build_codeserver_argv(root, cfg, ws, extra_args=("--disable-telemetry",))
    assert argv == [
        str(root / "lib" / "node"),
        str(root),
        "--config",
        str(cfg),
        "--disable-telemetry",
        "--",
        str(ws),
    ]

    # Relative non-dash paths are canonicalized to absolute paths.
    rel_argv = build_codeserver_argv(root, Path("config.yaml"), Path("workspace"))
    assert Path(rel_argv[3]).is_absolute()
    assert rel_argv[-2] == "--"
    assert Path(rel_argv[-1]).is_absolute()

    with pytest.raises(FileNotFoundError):
        build_codeserver_argv(tmp_path / "missing", cfg, ws)
    with pytest.raises(ValueError):
        build_codeserver_argv(root, cfg, ws, extra_args=("--bad\x00arg",))
    with pytest.raises(ValueError, match="begin with '-'"):
        build_codeserver_argv(root, Path("-config.yaml"), ws)
    with pytest.raises(ValueError, match="begin with '-'"):
        build_codeserver_argv(root, cfg, Path("--bind-addr=0.0.0.0:8080"))
    with pytest.raises(ValueError, match="begin with '-'"):
        build_codeserver_argv(Path("-bad-root"), cfg, ws)

    rc = codeserver_main(
        ["--root", str(root), "--config", str(cfg), "--workspace", str(ws), "--dry-run"],
        materialize_fn=lambda: True,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["argv"] == [str(root / "lib" / "node"), str(root), "--config", str(cfg), "--", str(ws)]
    assert payload["dataless_materialization"] is True

    exec_calls: list[tuple[str, list[str]]] = []
    rc_exec = codeserver_main(
        ["--root", str(root), "--config", str(cfg), "--workspace", str(ws), "--skip-materialize"],
        exec_fn=lambda exe, args: exec_calls.append((exe, args)),
    )
    assert rc_exec == 0
    assert exec_calls == [
        (str(root / "lib" / "node"), [str(root / "lib" / "node"), str(root), "--config", str(cfg), "--", str(ws)])
    ]


def test_codeserver_fences_old_generations_and_waits_for_release_before_closing():
    async def exercise():
        lease = ExclusiveLease()
        owner = CodeServerOwner(lease, settle=0.02)
        old = await owner.claim("first")
        closed = []
        unregister = owner.register_socket("first", old.generation, lambda code, _: closed.append(code))
        takeover = asyncio.create_task(owner.claim("second"))
        await asyncio.sleep(0)
        assert lease.snapshot().holder.holder_id == "second"
        with pytest.raises(LeaseRejectedError) as stale:
            owner.verify_reconnect("first", old.generation)
        assert stale.value.code == 4409 and not closed
        assert not owner.released("first", True)
        assert owner.released("first", old.generation)
        await asyncio.sleep(0)
        assert not closed
        new = await takeover
        assert closed == [4409]
        unregister()
        owner.verify_reconnect("second", new.generation)
        with pytest.raises(LeaseRejectedError):
            owner.register_socket("second", old.generation, lambda *_: None)

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_codeserver_duplicate_claim_reuses_pending_grant_and_waits_for_incumbent():
    async def exercise():
        lease = ExclusiveLease()
        owner = CodeServerOwner(lease, release_wait=1, settle=0)
        incumbent = await owner.claim("first")
        closed = []
        owner.register_socket("first", incumbent.generation, lambda code, _: closed.append(code))
        first = asyncio.create_task(owner.claim("second"))
        await asyncio.sleep(0)
        generation = lease.snapshot().generation
        duplicate = asyncio.create_task(owner.claim("second"))
        try:
            await asyncio.sleep(0)
            assert lease.snapshot().generation == generation
            assert not first.done() and not duplicate.done() and not closed
            assert owner.released("first", incumbent.generation)
            assert (await first) == (await duplicate)
            assert closed == [4409]
        finally:
            first.cancel()
            duplicate.cancel()
            await asyncio.gather(first, duplicate, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), 3))


def test_codeserver_restart_persists_generation_fence(tmp_path):
    async def exercise():
        state = tmp_path / "generation"
        owner = CodeServerOwner(state_path=state, release_wait=0, settle=0)
        old = await owner.claim("client")
        assert state.is_file()
        restarted = CodeServerOwner(state_path=state, release_wait=0, settle=0)
        with pytest.raises(LeaseRejectedError) as stale:
            restarted.verify_reconnect("client", old.generation)
        assert stale.value.code == 4409
        new = await restarted.claim("client")
        assert new.generation > old.generation
        with pytest.raises(LeaseRejectedError) as stale:
            restarted.register_socket("client", old.generation, lambda *_: None)
        assert stale.value.code == 4409
        restarted.verify_reconnect("client", new.generation)

    asyncio.run(asyncio.wait_for(exercise(), 3))


def test_codeserver_rejects_corrupt_generation_without_resetting_it(tmp_path):
    state = tmp_path / "generation"
    state.write_bytes(b"not a generation\n")

    async def exercise():
        owner = CodeServerOwner(state_path=state)
        with pytest.raises(ValueError, match="generation state"):
            await owner.claim("client")
        with pytest.raises(LeaseRejectedError) as stale:
            owner.verify_reconnect("client", 1)
        assert stale.value.code == 4409

    asyncio.run(asyncio.wait_for(exercise(), 3))
    assert state.read_bytes() == b"not a generation\n"


def test_codeserver_recent_release_skips_wait_but_expired_release_does_not():
    async def exercise():
        now = [100.0]
        owner = CodeServerOwner(clock=lambda: now[0], release_wait=10, settle=0)
        a = await owner.claim("first")
        assert owner.released("first", a.generation)
        now[0] += 29.9
        b = await asyncio.wait_for(owner.claim("second"), 1)
        assert owner.released("second", b.generation)
        now[0] += 30
        c = asyncio.create_task(owner.claim("third"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not c.done()
        assert owner.released("second", b.generation)
        assert (await c).holder_id == "third"

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_codeserver_superseded_handoff_cannot_drop_current_sockets():
    async def exercise():
        lease = ExclusiveLease()
        owner = CodeServerOwner(lease, release_wait=0.02, settle=0)
        first = await owner.claim("first")
        closed = []
        owner.register_socket("first", first.generation, lambda code, _: closed.append(("first", code)))
        middle = asyncio.create_task(owner.claim("middle"))
        await asyncio.sleep(0)
        newest = asyncio.create_task(owner.claim("newest"))
        await asyncio.sleep(0)
        generation = lease.snapshot().generation
        owner.register_socket("newest", generation, lambda code, _: closed.append(("newest", code)))
        assert owner.released("first", first.generation)
        with pytest.raises(LeaseRejectedError) as stale:
            await middle
        assert stale.value.code == 4409 and not closed
        assert (await newest).generation == generation
        assert closed == [("first", 4409)]

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_codeserver_cancelled_handoff_does_not_leave_fenced_sockets():
    async def exercise():
        owner = CodeServerOwner()
        old = await owner.claim("first")
        closed = []
        owner.register_socket("first", old.generation, lambda code, _: closed.append(code))
        takeover = asyncio.create_task(owner.claim("second"))
        await asyncio.sleep(0)
        assert not closed
        takeover.cancel()
        with pytest.raises(asyncio.CancelledError):
            await takeover
        assert closed == [4409]

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_codeserver_relative_paths_resolve_against_their_yaml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MPWORKSPACE_CODESERVER_SETTINGS", raising=False)
    settings_dir = tmp_path / "host" / "codeserver"
    settings_dir.mkdir(parents=True)
    (settings_dir / "codeserver.yaml").write_text(
        "version: latest\nsettings_source: settings.json\n"
        "extensions_dir: ~/.vscode/extensions\ncache_dir: /var/tmp/cs\n",
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    profile = SimpleNamespace(
        machine=SimpleNamespace(host_dir=str(tmp_path / "host")),
        host=SimpleNamespace(codeserver_settings="codeserver/codeserver.yaml"),
    )
    settings = codeserver_settings_from_profile(profile)
    assert settings.settings_source == str(settings_dir / "settings.json")
    assert settings.extensions_dir == "~/.vscode/extensions" and settings.cache_dir == "/var/tmp/cs"


def test_codeserver_phase_skips_without_declaration(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MPWORKSPACE_CODESERVER_SETTINGS", raising=False)
    profile = SimpleNamespace(host=SimpleNamespace(codeserver_settings=None))
    result = run_codeserver_phase(profile, dry_run=True)
    assert result["status"] == "skipped" and result["exit_code"] == 0


def test_codeserver_install_bootstraps_agent_and_verifies_port(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MPWORKSPACE_CODESERVER_SETTINGS", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    agents = tmp_path / "agents"
    agents.mkdir()
    profile = _codeserver_profile(tmp_path, agents)
    monkeypatch.setattr(
        ws_codeserver,
        "install",
        lambda *a, **k: InstallResult(version="4.99.0", downloaded=True, flipped=True, config_written=True),
    )
    loaded = {"on": False}
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[:2] == ["/bin/launchctl", "print"]:
            if loaded["on"]:
                return _proc(argv, code=0, stdout=b"state = running\npid = 4242\n")
            return _proc(argv, code=113, stderr=b"Could not find service")
        if argv[:2] == ["/bin/launchctl", "bootstrap"]:
            loaded["on"] = True
        return _proc(argv)

    # dry_run plans the agent add without writing a plist or probing the port.
    dry = run_codeserver_action(
        profile,
        "install",
        home=home,
        runner=runner,
        dry_run=True,
        port_probe=lambda port: pytest.fail("dry_run must not probe port"),
    )
    assert dry["status"] == "changed"
    assert any("add LaunchAgent org.macos-platform.codeserver" in a for a in dry["actions"])
    assert not (agents / "org.macos-platform.codeserver.plist").exists()

    # Real install writes the plist, bootstraps via LaunchdAdapter, and verifies port 19100.
    probes: list[int] = []
    result = run_codeserver_action(
        profile,
        "install",
        home=home,
        runner=runner,
        port_probe=lambda port: probes.append(port) or len(probes) >= 2,
        sleep=lambda _: None,
    )
    assert result["status"] == "changed" and (agents / "org.macos-platform.codeserver.plist").is_file()
    assert any(argv[:2] == ["/bin/launchctl", "bootstrap"] for argv in calls) and probes == [19100, 19100]

    # Failing port probe after bootstrap fails the action visibly.
    dead = run_codeserver_action(
        profile,
        "install",
        home=home,
        runner=runner,
        port_probe=lambda port: False,
        sleep=lambda _: None,
    )
    assert dead["status"] == "failed" and "127.0.0.1:19100" in dead["message"]


def test_codeserver_check_exits_ok_with_diff_and_warnings(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MPWORKSPACE_CODESERVER_SETTINGS", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    agents = tmp_path / "agents"
    agents.mkdir()
    profile = _codeserver_profile(tmp_path, agents)
    monkeypatch.setattr(
        ws_codeserver,
        "check",
        lambda *a, **k: CheckReport(
            installed="4.98.0",
            wanted="4.99.0",
            listening=False,
            config_current=False,
            settings_diff="--- declared\n+++ user\n-14\n+16\n",
            notes=["installed 4.98.0, wanted 4.99.0"],
        ),
    )
    result = run_codeserver_action(profile, "check", home=home)
    assert result["status"] == "ok" and result["exit_code"] == 0
    assert any("not listening" in warning for warning in result["warnings"])
    assert any("config.yaml differs" in warning for warning in result["warnings"])
    assert any("+16" in action for action in result["actions"])
    assert result["details"]["settings_diff"]


def test_codeserver_respects_disabled_module_gate_and_uses_real_probe_and_deferral_guard(
    tmp_path: Path, monkeypatch,
) -> None:
    """D-16, D-35, D-36: disabled codeserver is skipped; anchored zero-dependent retires; deferred legacy blocks bootstrap."""
    from mpcore import launchd as core_launchd
    from mpcore.launchd import render_plist_bytes
    from mpworkspace.commands import _load_profile_lite

    monkeypatch.delenv("MPWORKSPACE_CODESERVER_SETTINGS", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    agents = tmp_path / "agents"
    agents.mkdir()

    # D-16: _load_profile_lite preserves enabled_modules and service_modules, and disabled codeserver skips LaunchAgent load.
    settings_path = tmp_path / "codeserver.yaml"
    settings_path.write_text(
        f"dist_root: {tmp_path / 'dist'}\n"
        f"cache_dir: {tmp_path / 'cache'}\n"
        f"config_path: {tmp_path / 'config.yaml'}\n"
        f"user_data_dir: {tmp_path / 'ud'}\n"
        f"extensions_dir: {tmp_path / 'ext'}\n"
        "bind_addr: 127.0.0.1:19100\n",
        encoding="utf-8",
    )
    anchor_exe = "/Applications/Workspace Host.app/Contents/MacOS/workspace-host"
    profile_yaml = tmp_path / "profile.yaml"
    profile_yaml.write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"cache_dir: {tmp_path / 'cache'}\n"
        "enabled_modules: [core]\n"
        "service_modules:\n"
        "  org.macos-platform.codeserver: codeserver\n"
        "service_retired_labels:\n"
        "  org.macos-platform.codeserver: [com.local.codeserver]\n"
        "host:\n"
        f"  codeserver_settings: {settings_path}\n"
        "  anchor:\n"
        f"    executable: {anchor_exe}\n"
        "services:\n"
        "  - label: org.macos-platform.codeserver\n"
        f"    program_arguments: [{anchor_exe!r}, '--', '/usr/bin/true']\n"
        f"    plist_dir: {agents}\n",
        encoding="utf-8",
    )
    loaded = _load_profile_lite(profile_yaml)
    assert loaded is not None
    assert loaded.enabled_modules == ["core"]
    assert loaded.service_modules == {"org.macos-platform.codeserver": "codeserver"}

    monkeypatch.setattr(
        ws_codeserver,
        "install",
        lambda *a, **k: InstallResult(version="4.99.0", downloaded=False, flipped=False, config_written=False),
    )
    res_disabled = run_codeserver_action(
        loaded,
        "install",
        home=home,
        runner=lambda argv: pytest.fail(f"disabled codeserver must not run launchctl: {argv}"),
    )
    assert res_disabled["status"] == "ok" and res_disabled["exit_code"] == 0
    assert not (agents / "org.macos-platform.codeserver.plist").exists()

    # Enable codeserver -> D-36: when legacy com.local.codeserver is deferred (has escaped dependent),
    # org.macos-platform.codeserver must NOT be bootstrapped.
    loaded.enabled_modules = ["core", "codeserver"]
    legacy_spec = ServiceSpec(
        label="com.local.codeserver",
        program_arguments=[anchor_exe, "--", "/usr/bin/true"],
        plist_dir=str(agents),
    )
    (agents / "com.local.codeserver.plist").write_bytes(render_plist_bytes(legacy_spec))
    calls: list[list[str]] = []
    monkeypatch.setattr(core_launchd, "responsible_pid", lambda pid: 700 if pid == 999 else 1)

    def runner_with_dependent(argv):
        calls.append(list(argv))
        if argv[0] == "/bin/ps":
            return _proc(argv, stdout=b" 700 1 workspace-host\n 999 1 escaped-tmux\n")
        if argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith("/com.local.codeserver"):
            return _proc(argv, stdout=b"state = running\npid = 700\n")
        return _proc(argv, code=113, stderr=b"Could not find service")

    blocked = run_codeserver_action(loaded, "install", home=home, runner=runner_with_dependent, sleep=lambda _: None)
    assert blocked["status"] == "failed" and blocked["exit_code"] == 1
    assert "com.local.codeserver" in blocked["message"]
    assert not any(argv[:2] == ["/bin/launchctl", "bootstrap"] for argv in calls)
    assert not (agents / "org.macos-platform.codeserver.plist").exists()

    # D-35: with 0 escaped dependents, _codeserver_adapter's default probe allows retirement and bootstrap.
    calls.clear()
    monkeypatch.setattr(core_launchd, "responsible_pid", lambda pid: 700 if pid == 700 else 1)
    live = {"com.local.codeserver": True, "org.macos-platform.codeserver": False}

    def runner_zero_dependents(argv):
        calls.append(list(argv))
        if argv[0] == "/bin/ps":
            return _proc(argv, stdout=b" 700 1 workspace-host\n")
        if argv[:2] == ["/bin/launchctl", "print"]:
            lbl = argv[2].rsplit("/", 1)[-1]
            if live.get(lbl):
                return _proc(argv, stdout=b"state = running\npid = 700\n")
            return _proc(argv, code=113, stderr=b"Could not find service")
        if argv[:2] == ["/bin/launchctl", "bootout"]:
            live[argv[2].rsplit("/", 1)[-1]] = False
            return _proc(argv)
        if argv[:2] == ["/bin/launchctl", "bootstrap"]:
            live[Path(argv[3]).stem] = True
            return _proc(argv)
        return _proc(argv)

    ok_res = run_codeserver_action(
        loaded, "install", home=home, runner=runner_zero_dependents,
        port_probe=lambda _p: True, sleep=lambda _: None,
    )
    assert ok_res["status"] == "changed" and ok_res["exit_code"] == 0
    assert not (agents / "com.local.codeserver.plist").exists()
    assert (agents / "org.macos-platform.codeserver.plist").is_file()

