"""code-server install plan, config invariant, settings drift and purge, all in a temporary home."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import socket
import stat
import tarfile

from pydantic import ValidationError
import pytest
import yaml

from mpworkspace.codeserver.codeserver_install import (
    CodeServerSettings,
    check,
    config_exposure_problem,
    install,
    installed_version,
    purge,
    render_config,
    resolve_release,
    settings_drift,
)


def _archive(version: str, *, extra: list[tuple[tarfile.TarInfo, bytes | None]] = ()) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        top = f"code-server-{version}-macos-arm64"
        for name, data, mode in ((f"{top}/lib/node", b"#!/bin/sh\nexit 0\n", 0o755),
                                 (f"{top}/package.json", b"{}", 0o644)):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
        for info, data in extra:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


class Upstream:
    """Fake release API and asset host."""

    def __init__(self) -> None:
        self.assets: dict[str, bytes] = {}
        self.latest: str | None = None
        self.digest_override: str | None = None
        self.down = False
        self.downloads: list[str] = []

    def publish(self, version: str, data: bytes | None = None) -> str:
        data = data if data is not None else _archive(version)
        self.assets[version] = data
        self.latest = version
        return hashlib.sha256(data).hexdigest()

    def fetch_json(self, url: str) -> dict:
        if self.down:
            raise OSError("offline")
        digest = self.digest_override or hashlib.sha256(self.assets[self.latest]).hexdigest()
        return {"tag_name": f"v{self.latest}", "assets": [
            {"name": f"code-server-{self.latest}-macos-arm64.tar.gz", "digest": f"sha256:{digest}"}]}

    def download(self, url: str, dest: Path) -> None:
        self.downloads.append(url)
        version = url.split("/download/v", 1)[1].split("/", 1)[0]
        dest.write_bytes(self.assets[version])


def _settings(**overrides) -> CodeServerSettings:
    return CodeServerSettings(**overrides)


def _install(home: Path, upstream: Upstream, settings: CodeServerSettings | None = None, **kwargs):
    return install(settings or _settings(), home=home, fetch_json=upstream.fetch_json, download=upstream.download,
                   machine="arm64", **kwargs)


def test_auth_none_requires_loopback_and_pins_need_checksums() -> None:
    with pytest.raises(ValidationError, match="loopback"):
        CodeServerSettings(bind_addr="0.0.0.0:19100")
    with pytest.raises(ValidationError, match="sha256"):
        CodeServerSettings(version="4.100.0")
    assert CodeServerSettings(auth="password", bind_addr="0.0.0.0:19100").port == 19100


def test_rendered_config_matches_legacy_semantics(tmp_path: Path) -> None:
    text = render_config(_settings(), tmp_path)
    assert yaml.safe_load(text) == {
        "auth": "none", "bind-addr": "127.0.0.1:19100", "cert": False,
        "extensions-dir": str(tmp_path / ".vscode" / "extensions"),
        "disable-telemetry": True, "disable-update-check": True,
    }
    assert config_exposure_problem(text) is None
    # Negative control: the same document with a public bind address is flagged.
    assert config_exposure_problem(text.replace("127.0.0.1:19100", "0.0.0.0:19100")) is not None


@pytest.mark.skipif("MP_PARITY_LEGACY_ROOT" not in os.environ, reason="legacy parity probe")
def test_rendered_config_equals_the_legacy_template(tmp_path: Path) -> None:
    legacy = Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "codeserver" / "config.yaml"
    expected = yaml.safe_load(legacy.read_text().replace("__HOME__", str(tmp_path)))
    assert yaml.safe_load(render_config(_settings(), tmp_path)) == expected


def test_install_unpacks_flips_current_writes_config_and_seeds_settings_once(tmp_path: Path) -> None:
    upstream = Upstream()
    upstream.publish("4.100.0")
    declared = tmp_path / "declared-settings.json"
    declared.write_text('{"telemetry.telemetryLevel": "off"}\n')
    settings = _settings(settings_source=str(declared))
    first = _install(tmp_path, upstream, settings)
    dist = tmp_path / "Library/Application Support/mactrl/code-server"
    assert first.restart_needed and first.downloaded and first.flipped and first.config_written and first.settings_seeded
    assert os.readlink(dist / "current") == str(dist / "4.100.0")
    assert os.access(dist / "current" / "lib" / "node", os.X_OK)
    config = tmp_path / ".config/code-server/config.yaml"
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert upstream.downloads == ["https://github.com/coder/code-server/releases/download/v4.100.0/"
                                  "code-server-4.100.0-macos-arm64.tar.gz"]
    assert not any((tmp_path / "Library/Caches/mactrl/code-server").iterdir())
    second = _install(tmp_path, upstream, settings)
    assert not second.restart_needed and not second.settings_seeded and len(upstream.downloads) == 1


def test_upgrades_keep_one_rollback_version_and_never_delete_current(tmp_path: Path) -> None:
    upstream = Upstream()
    dist = tmp_path / "Library/Application Support/mactrl/code-server"
    for index, version in enumerate(("4.100.0", "4.101.0", "4.102.0")):
        upstream.publish(version)
        _install(tmp_path, upstream)
        os.utime(dist / version, (1_000_000 + index, 1_000_000 + index))
    assert sorted(p.name for p in dist.iterdir() if not p.name.startswith(".")) == ["4.101.0", "4.102.0", "current"]
    pinned = _settings(version="4.101.0", sha256=hashlib.sha256(upstream.assets["4.101.0"]).hexdigest())
    result = _install(tmp_path, upstream, pinned)
    assert result.flipped and not result.downloaded and installed_version(pinned, tmp_path) == "4.101.0"
    assert (dist / "4.101.0").is_dir() and (dist / "4.102.0").is_dir()


def test_checksum_mismatch_aborts_without_flipping(tmp_path: Path) -> None:
    upstream = Upstream()
    upstream.publish("4.100.0")
    _install(tmp_path, upstream)
    upstream.publish("4.101.0")
    upstream.digest_override = "0" * 64
    with pytest.raises(ValueError, match="checksum mismatch"):
        _install(tmp_path, upstream)
    assert installed_version(_settings(), tmp_path) == "4.100.0"
    dist = tmp_path / "Library/Application Support/mactrl/code-server"
    assert not (dist / "4.101.0").exists()
    assert not any((tmp_path / "Library/Caches/mactrl/code-server").iterdir())


@pytest.mark.parametrize("kind", ["dotdot", "absolute", "symlink"])
def test_archive_path_escapes_are_rejected(tmp_path: Path, kind: str) -> None:
    if kind == "symlink":
        info = tarfile.TarInfo("code-server-4.100.0-macos-arm64/escape")
        info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
        extra = [(info, None)]
    else:
        info = tarfile.TarInfo("../evil" if kind == "dotdot" else "/tmp/evil")
        info.size = 4
        extra = [(info, b"evil")]
    upstream = Upstream()
    upstream.publish("4.100.0", _archive("4.100.0", extra=extra))
    # The stdlib data filter refuses '..' and outside links and strips a leading '/', which then
    # fails the single-top-directory layout check; either way nothing lands or escapes.
    with pytest.raises((tarfile.TarError, ValueError)):
        _install(tmp_path, upstream)
    assert installed_version(_settings(), tmp_path) is None
    assert not (tmp_path / "Library/Application Support/evil").exists()


def test_latest_falls_back_to_installed_when_upstream_is_unusable(tmp_path: Path) -> None:
    upstream = Upstream()
    upstream.publish("4.100.0")
    with pytest.raises(RuntimeError, match="nothing is installed"):
        upstream.down = True
        resolve_release(_settings(), home=tmp_path, fetch_json=upstream.fetch_json, machine="arm64")
    upstream.down = False
    _install(tmp_path, upstream)
    upstream.down = True
    offline = resolve_release(_settings(), home=tmp_path, fetch_json=upstream.fetch_json, machine="arm64")
    assert (offline.version, offline.sha256) == ("4.100.0", None) and "unreachable" in offline.note
    upstream.down = False
    upstream.publish("4.101.0")
    upstream.digest_override = "not-a-digest"
    changed = resolve_release(_settings(), home=tmp_path, fetch_json=upstream.fetch_json, machine="arm64")
    assert changed.version == "4.100.0" and "format may have changed" in changed.note


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_settings_drift_is_reported_and_never_written(tmp_path: Path) -> None:
    declared = tmp_path / "declared.json"
    declared.write_text('{"a": 1}\n')
    settings = _settings(settings_source=str(declared), bind_addr=f"127.0.0.1:{_unused_port()}")
    actual = tmp_path / ".local/share/code-server/User/settings.json"
    actual.parent.mkdir(parents=True)
    actual.write_text('{"a": 2}\n')
    before = actual.stat().st_mtime_ns
    diff = settings_drift(settings, tmp_path)
    assert diff and '-{"a": 1}' in diff and '+{"a": 2}' in diff
    report = check(settings, home=tmp_path)
    assert report.settings_diff == diff and not report.listening and not report.config_current
    assert actual.read_text() == '{"a": 2}\n' and actual.stat().st_mtime_ns == before
    assert not (tmp_path / ".config").exists(), "check never renders the config"


def test_purge_removes_payload_and_cache_but_not_user_data(tmp_path: Path) -> None:
    upstream = Upstream()
    upstream.publish("4.100.0")
    _install(tmp_path, upstream)
    user = tmp_path / ".local/share/code-server/User"
    user.mkdir(parents=True)
    removed = purge(_settings(), home=tmp_path)
    assert str(tmp_path / "Library/Application Support/mactrl/code-server") in removed
    assert user.is_dir() and installed_version(_settings(), tmp_path) is None


def test_codeserver_agent_argv_and_dataless_materialization(tmp_path: Path, capsys) -> None:
    import json
    from mpworkspace.codeserver.codeserver_agent import (
        build_codeserver_argv,
        enable_dataless_materialization,
        main as codeserver_main,
    )

    assert enable_dataless_materialization(platform="linux") is False
    root = tmp_path / "code-server"
    node_path = root / "lib" / "node"
    node_path.parent.mkdir(parents=True)
    node_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node_path.chmod(0o755)
    cfg = tmp_path / "config.yaml"
    ws = tmp_path / "workspace"
    ws.mkdir()

    argv = build_codeserver_argv(root, cfg, ws, extra_args=("--disable-telemetry",))
    assert argv == [str(node_path), str(root), "--config", str(cfg), "--disable-telemetry", "--", str(ws)]
    with pytest.raises(ValueError, match="begin with '-'"):
        build_codeserver_argv(root, Path("-config.yaml"), ws)

    assert codeserver_main(["--root", str(root), "--config", str(cfg), "--workspace", str(ws), "--dry-run"],
                           materialize_fn=lambda: True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dataless_materialization"] is True and payload["argv"][0] == str(node_path)


def test_codeserver_owner_fences_and_persists_generation(tmp_path: Path) -> None:
    import asyncio
    from mpcore.lease import ExclusiveLease, LeaseRejectedError
    from mpworkspace.codeserver import CodeServerOwner

    async def exercise() -> None:
        state = tmp_path / "generation"
        lease = ExclusiveLease()
        owner = CodeServerOwner(lease, state_path=state, release_wait=0.5, settle=0.01)
        old = await owner.claim("first")
        closed: list[int] = []
        owner.register_socket("first", old.generation, lambda code, _: closed.append(code))
        takeover = asyncio.create_task(owner.claim("second"))
        while lease.snapshot().holder is None or lease.snapshot().holder.holder_id != "second":
            await asyncio.sleep(0.005)
        with pytest.raises(LeaseRejectedError) as stale:
            owner.verify_reconnect("first", old.generation)
        assert stale.value.code == 4409
        assert owner.released("first", old.generation)
        new = await takeover
        assert closed == [4409] and new.generation > old.generation
        restarted = CodeServerOwner(state_path=state, release_wait=0, settle=0)
        reclaimed = await restarted.claim("second")
        assert reclaimed.generation > new.generation

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_workspace_codeserver_command_and_wrapper_manifest(tmp_path: Path, monkeypatch) -> None:
    import io
    import json
    from types import SimpleNamespace
    from mpworkspace import commands, manifest
    from mpworkspace.codeserver import run_codeserver_action

    # Wrapper manifest contract
    wm = manifest.wrapper_manifest()
    assert wm["schema_version"] == 1 and wm["name"] == "workspace" and wm["package"] == "mpworkspace"
    assert any(c["name"] == "codeserver" for c in wm["cli"]["commands"])
    out = io.StringIO()
    assert commands.main(["--wrapper-manifest"], out=out) == 0
    assert json.loads(out.getvalue()) == wm
    out2 = io.StringIO()
    assert commands.macctl_command(None, "workspace", ["--wrapper-manifest"], out=out2) == 0
    assert json.loads(out2.getvalue()) == wm

    # Standalone codeserver check via commands + settings file
    settings_file = tmp_path / "codeserver.yaml"
    settings_file.write_text(f"version: 4.100.0\nsha256: {'a' * 64}\nbind_addr: 127.0.0.1:{_unused_port()}\n")
    res = run_codeserver_action(
        SimpleNamespace(services=[], host=None),
        "check",
        settings=CodeServerSettings(version="4.100.0", sha256="a" * 64, bind_addr=f"127.0.0.1:{_unused_port()}"),
        home=tmp_path,
        fetch_json=lambda _u: {},
    )
    assert res["status"] == "ok" and res["details"]["installed"] is None
    monkeypatch.setenv("HOME", str(tmp_path))
    cmd_out = io.StringIO()
    assert commands.macctl_command(
        SimpleNamespace(services=[], host=None),
        "codeserver",
        ["check", "--settings", str(settings_file)],
        out=cmd_out,
    ) == 0
    assert "installed=none" in cmd_out.getvalue()


def test_codeserver_retires_legacy_agent_before_bootstrap_and_port_probe(tmp_path: Path, monkeypatch) -> None:
    import plistlib
    from types import SimpleNamespace
    from mpcore.launchd import ServiceSpec
    from mpcore.process import ProcessResult
    from mpworkspace import codeserver as cs_mod
    from mpworkspace.codeserver.codeserver_install import InstallResult

    agents = tmp_path / "agents"
    agents.mkdir()
    legacy_label = "com.local.codeserver"
    legacy_plist = agents / f"{legacy_label}.plist"
    legacy_plist.write_bytes(plistlib.dumps({
        "Label": legacy_label,
        "ProgramArguments": ["/usr/bin/true"],
        "RunAtLoad": True,
    }))

    events: list[tuple[str, str]] = []
    jobs: dict[str, list[str]] = {f"gui/{os.getuid()}/{legacy_label}": ["/usr/bin/true"]}

    def fake_runner(argv):
        cmd = list(argv)

        def res(stdout: bytes = b"", rc: int = 0, stderr: bytes = b"") -> ProcessResult:
            return ProcessResult(argv=cmd, returncode=rc, stdout=stdout, stderr=stderr, timed_out=False, duration_ms=0.0)

        if cmd[1] == "print":
            if cmd[2] not in jobs:
                return res(rc=113, stderr=b"Could not find service")
            args_text = "".join(f"\t\t{a}\n" for a in jobs[cmd[2]])
            return res(stdout=f"state = running\n\tpid = 4242\n\targuments = {{\n{args_text}\t}}\n".encode())
        if cmd[1] == "bootout":
            events.append(("bootout", cmd[2]))
            jobs.pop(cmd[2], None)
            return res()
        if cmd[1] == "bootstrap":
            data = plistlib.loads(Path(cmd[3]).read_bytes())
            events.append(("bootstrap", data["Label"]))
            jobs[f"{cmd[2]}/{data['Label']}"] = data["ProgramArguments"]
            return res()
        return res()

    def fake_probe(port: int) -> bool:
        events.append(("probe", str(port)))
        return True

    monkeypatch.setattr(
        cs_mod,
        "install",
        lambda *a, **kw: InstallResult(
            version="4.100.0",
            downloaded=False,
            flipped=False,
            config_written=False,
            settings_seeded=False,
            pruned=[],
            notes=[],
        ),
    )
    spec = ServiceSpec(
        label="org.macos-platform.codeserver",
        program_arguments=["/usr/bin/python3", "-m", "mpworkspace.codeserver.codeserver_agent"],
        keep_alive=True,
        plist_dir=str(agents),
    )
    profile = SimpleNamespace(
        services=[spec],
        service_retired_labels={"org.macos-platform.codeserver": [legacy_label]},
        host=None,
    )
    res = cs_mod.run_codeserver_action(
        profile,
        "install",
        settings=CodeServerSettings(version="4.100.0", sha256="a" * 64, bind_addr="127.0.0.1:19100"),
        home=tmp_path,
        runner=fake_runner,
        port_probe=fake_probe,
        sleep=lambda _: None,
    )
    assert res["status"] == "changed"
    assert not legacy_plist.exists()
    assert (agents / "org.macos-platform.codeserver.plist").is_file()
    bootout_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootout" and tgt.endswith(legacy_label))
    boot_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootstrap" and tgt == "org.macos-platform.codeserver")
    probe_idx = next(i for i, (op, tgt) in enumerate(events) if op == "probe" and tgt == "19100")
    assert bootout_idx < boot_idx < probe_idx


def test_purge_unlinks_symlink_without_deleting_target(tmp_path: Path) -> None:
    real_dir = tmp_path / "external-target"
    real_dir.mkdir()
    sentinel = real_dir / "keep.txt"
    sentinel.write_text("safe", encoding="utf-8")

    dist_link = tmp_path / "Library/Application Support/mactrl/code-server"
    dist_link.parent.mkdir(parents=True)
    dist_link.symlink_to(real_dir)

    removed = purge(_settings(), home=tmp_path)
    assert str(dist_link) in removed
    assert not dist_link.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "safe"


def test_download_interruption_cleans_partial_and_sweeps_crash_leftovers(tmp_path: Path) -> None:
    upstream = Upstream()
    upstream.publish("4.100.0")
    dist = tmp_path / "Library/Application Support/mactrl/code-server"
    cache = tmp_path / "Library/Caches/mactrl/code-server"

    # Seed crashed leftovers plus an external symlink target that must never be followed.
    dist.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-keep"
    outside.mkdir()
    (outside / "safe.txt").write_text("keep", encoding="utf-8")
    stale_stage = dist / ".stage-deadbeef"
    stale_stage.mkdir()
    (stale_stage / "junk").write_text("x", encoding="utf-8")
    stage_link = dist / ".stage-link"
    stage_link.symlink_to(outside)
    stale_current = dist / ".current-99999"
    stale_current.symlink_to(outside)
    stale_part = cache / "code-server-4.99.0.part"
    stale_part.write_bytes(b"old-partial")
    stale_tar = cache / "code-server-4.99.0.tar.gz"
    stale_tar.write_bytes(b"old-archive")
    unrelated = cache / "keep-me.txt"
    unrelated.write_text("preserve", encoding="utf-8")

    # dry_run reports crashed leftovers without mutating disk or creating the lock file.
    dry = _install(tmp_path, upstream, dry_run=True)
    assert set(dry.pruned) == {".current-99999", ".stage-deadbeef", ".stage-link",
                               "code-server-4.99.0.part", "code-server-4.99.0.tar.gz"}
    assert stale_stage.is_dir() and stale_part.is_file() and not (dist / ".install.lock").exists()

    # A mid-download crash must remove its partial archive in finally without touching unrelated files.
    def failing_download(_url: str, dest: Path) -> None:
        dest.write_bytes(b"halfway")
        raise OSError("network dropped")

    with pytest.raises(OSError, match="network dropped"):
        install(_settings(), home=tmp_path, fetch_json=upstream.fetch_json, download=failing_download, machine="arm64")
    assert not (cache / "code-server-4.100.0.part").exists()
    assert not stale_stage.exists() and not stage_link.is_symlink() and not stale_current.is_symlink()
    assert not stale_part.exists() and not stale_tar.exists()
    assert unrelated.read_text(encoding="utf-8") == "preserve"
    assert (outside / "safe.txt").read_text(encoding="utf-8") == "keep"

    # Re-seed one leftover and verify a full install sweeps it and reports it in pruned.
    stale_stage.mkdir()
    real = _install(tmp_path, upstream)
    assert installed_version(_settings(), tmp_path) == "4.100.0"
    assert ".stage-deadbeef" in real.pruned
    assert not stale_stage.exists()
    assert unrelated.read_text(encoding="utf-8") == "preserve"


