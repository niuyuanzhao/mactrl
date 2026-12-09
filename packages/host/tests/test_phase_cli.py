"""Host phase entry point and the launchd-facing CLI guards."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from mpcore.launchd import LaunchdAdapter

from mphost.__main__ import app
from mphost.phase import run_phase
from mphost.settings import AnchorAppSettings, HostSettings, TmuxAnchorSettings, load_host_settings
from mphost_fakes import FakeLaunchctl, result


def _settings(tmp_path: Path) -> HostSettings:
    payload = tmp_path / "payload"
    payload.write_bytes(b"#!/bin/sh\n")
    payload.chmod(0o755)
    return HostSettings(
        anchor=AnchorAppSettings(app_path=str(tmp_path / "Applications" / "Example Host.app"),
                                 executable_name="example-host", payload=str(payload)),
        tmux=TmuxAnchorSettings(label="org.example.tmux", socket="mp-test-phase", plist_dir=str(tmp_path / "agents"),
                                retired_labels=["org.example.old-tmux"]),
    )


def test_dry_run_reports_without_installing_or_probing(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.tmux"] = 70
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[1:3] == ["-L", "mp-test-phase"]:
            return result(argv, rc=1, stderr=b"no server running")
        return result(argv)

    outcome = run_phase(None, dry_run=True, settings=settings, runner=runner,
                        adapter_factory=lambda d: LaunchdAdapter(d, runner=fake, uid=501))
    assert outcome.ok and not outcome.changed
    assert outcome.notes[0].startswith("would install")
    assert not settings.anchor.app.exists()
    assert not any(call[0].endswith("codesign") for call in calls)
    assert not any(call[1] == "bootstrap" for call in fake.calls)


def test_profile_attribute_supplies_settings(tmp_path: Path) -> None:
    class Profile:
        host = _settings(tmp_path).model_dump()

    outcome = run_phase(Profile(), dry_run=True, runner=lambda argv: result(argv, rc=1),
                        adapter_factory=lambda d: LaunchdAdapter(d, runner=FakeLaunchctl(), uid=501))
    assert outcome.ok and "would install" in outcome.notes[0]


def test_settings_file_round_trip_and_cli_guards(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "host.json"
    path.write_text(json.dumps(_settings(tmp_path).model_dump()))
    assert load_host_settings(path).tmux.label == "org.example.tmux"
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"label": "org.example.tmux", "program_arguments": ["/usr/bin/true"]}))
    runner = CliRunner()
    refused = runner.invoke(app, ["tmux-migrate", "--settings", str(path), "--job", str(job)])
    assert refused.exit_code != 0 and "--run-here" in refused.output
    monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,1,0")
    inside = runner.invoke(app, ["tmux-migrate", "--settings", str(path), "--job", str(job), "--run-here"])
    assert inside.exit_code != 0 and "inside one of its panes" in inside.output


def test_stale_pid_cli_flag_and_subcommand(monkeypatch) -> None:
    import mphost.__main__ as cli_mod

    monkeypatch.setattr(cli_mod, "stale_executable", lambda pid: "/gone/py" if pid == 42 else None)
    runner = CliRunner()
    assert runner.invoke(app, ["--stale-pid", "42"]).exit_code == 0
    assert runner.invoke(app, ["--stale-pid", "99"]).exit_code == 1
    assert runner.invoke(app, ["stale-pid", "42"]).exit_code == 0
    assert runner.invoke(app, ["stale-pid", "99"]).exit_code == 1


def test_run_phase_prints_unanchored_process_name_and_removes_leftover_retired_app(tmp_path: Path, monkeypatch) -> None:
    import plistlib
    import mphost.phase as phase_mod

    apps = tmp_path / "Applications"
    retired_app = apps / "Old Host.app"
    (retired_app / "Contents" / "MacOS").mkdir(parents=True)
    with (retired_app / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleIdentifier": "org.example.old-host"}, handle)
    active_app = apps / "Example Host.app"
    (active_app / "Contents" / "MacOS").mkdir(parents=True)
    (active_app / "Contents" / "MacOS" / "example-host").write_bytes(b"#!/bin/sh\n")
    (active_app / "Contents" / "MacOS" / "example-host").chmod(0o755)
    payload = tmp_path / "payload"
    payload.write_bytes(b"#!/bin/sh\n")
    payload.chmod(0o755)

    settings = HostSettings(
        anchor=AnchorAppSettings(app_path=str(active_app), executable_name="example-host", payload=str(payload)),
        tmux=TmuxAnchorSettings(
            label="org.example.tmux", socket="mp-test-phase", plist_dir=str(tmp_path / "agents"),
            retired_labels=["org.example.old-tmux"], retired_apps=[str(retired_app)],
        ),
    )
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.tmux"] = 70

    def runner(argv):
        if argv[0] == "/usr/bin/codesign":
            return result(argv, stderr=b"Identifier=org.example.host\nCDHash=abc\n")
        if argv[1:3] == ["-L", "mp-test-phase"]:
            return result(argv, stdout=b"555\n")
        if argv[0] == "/bin/ps":
            return result(argv, stdout=b"333 1 /usr/sbin/sshd\n555 333 /opt/homebrew/bin/tmux\n")
        return result(argv)

    monkeypatch.setattr(phase_mod, "probe_full_disk_access",
                        lambda *a, **kw: type("P", (), {"verdict": "granted", "detail": "ok"})())
    import mphost.anchors as anchors_mod
    real_owner = anchors_mod.tmux_tree_owner
    monkeypatch.setattr(phase_mod, "tmux_tree_owner",
                        lambda server, anchors, table=None: real_owner(server, anchors, responsible=lambda _: 333, table=table))
    real_remove = anchors_mod.remove_retired_app
    monkeypatch.setattr(
        phase_mod,
        "remove_retired_app",
        lambda app, *, keep, applications_dir, table, reset: real_remove(
            app, keep=keep, applications_dir=applications_dir, table=table, exe=lambda _: "/bin/zsh", reset=reset
        ),
    )

    outcome = run_phase(None, dry_run=False, settings=settings, runner=runner,
                        adapter_factory=lambda d: LaunchdAdapter(d, runner=fake, uid=501))
    assert outcome.ok and outcome.changed
    assert any("(sshd)" in note for note in outcome.notes), outcome.notes
    assert not retired_app.exists()
    assert any("retired app" in note and "removed" in note for note in outcome.notes)


def test_resolve_tmux_config_pkg_asset_without_sys_path(tmp_path: Path, monkeypatch) -> None:
    """S-47: pkg:mpclaude:assets/tmux.conf resolves via MACTRL_SOURCE_DIR, plugin cache, or Layer-2 Python even when mpclaude is absent from sys.path."""
    import importlib.util
    from types import SimpleNamespace
    import mphost.phase as phase_mod

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)

    # 1. Resolve via MACTRL_SOURCE_DIR checkout.
    fake_repo = tmp_path / "mactrl-src"
    conf_a = fake_repo / "packages" / "integrations" / "claude" / "src" / "mpclaude" / "assets" / "tmux.conf"
    conf_a.parent.mkdir(parents=True)
    conf_a.write_text("set -g status on\n", encoding="utf-8")
    tmux_cfg = TmuxAnchorSettings(
        label="org.example.tmux",
        socket="mp-test",
        plist_dir=str(tmp_path / "agents"),
        config_path="pkg:mpclaude:assets/tmux.conf",
    )
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(fake_repo))
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    assert phase_mod._resolve_tmux_config(None, tmux_cfg, None) == conf_a.resolve()

    # 2. Resolve via Layer-2 managed Python when source_dir is absent and no dev checkout fallback matches.
    monkeypatch.delenv("MACTRL_SOURCE_DIR", raising=False)
    monkeypatch.setattr(phase_mod, "_candidate_source_roots", lambda profile, env=None, home=None: [])
    l2_home = tmp_path / "l2-home"
    l2_py = l2_home / ".local" / "bin" / "python3"
    l2_py.parent.mkdir(parents=True)
    conf_b = tmp_path / "layer2-site" / "mpclaude" / "assets" / "tmux.conf"
    conf_b.parent.mkdir(parents=True)
    conf_b.write_text("set -g status on\n", encoding="utf-8")
    l2_py.write_text(f"#!/bin/sh\necho '{conf_b}'\n", encoding="utf-8")
    l2_py.chmod(0o755)
    monkeypatch.setenv("HOME", str(l2_home))
    assert phase_mod._resolve_tmux_config(None, tmux_cfg, None) == conf_b.resolve()

    # 3. Omitted config_path also falls back to _discover_tmux_config_from_profile when tmux service runs mpclaude.tmux_server.
    tmux_no_cfg = TmuxAnchorSettings(
        label="org.example.tmux",
        socket="mp-test",
        plist_dir=str(tmp_path / "agents"),
    )
    tmux_profile = SimpleNamespace(
        services=[SimpleNamespace(label="org.example.tmux", program_arguments=["/py", "-m", "mpclaude.tmux_server"])]
    )
    assert phase_mod._resolve_tmux_config(tmux_profile, tmux_no_cfg, None) == conf_b.resolve()


def test_p1_07_explicit_pkg_fail_closed_standalone_dir_and_home_runner_forwarding(tmp_path: Path, monkeypatch) -> None:
    """P1-07 (S-47): explicit pkg: fails closed when unresolved, standalone plugin checkouts resolve, and home/runner are forwarded."""
    import importlib.util
    from types import SimpleNamespace
    from mpcore.process import ProcessResult
    import mphost.phase as phase_mod

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    monkeypatch.delenv("MACTRL_SOURCE_DIR", raising=False)
    monkeypatch.delenv("MACTRL_CACHE_DIR", raising=False)
    fake_tmux = tmp_path / "fake-tmux"
    fake_tmux.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_tmux.chmod(0o755)

    # 1. Explicit pkg: that cannot be resolved MUST fail closed (ok=False), while unset config_path still skips ok=True.
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    bad_settings = HostSettings(
        tmux=TmuxAnchorSettings(
            tmux_bin=str(fake_tmux),
            label="org.example.tmux",
            socket="mp-test",
            plist_dir=str(tmp_path / "agents"),
            config_path="pkg:nonexistent_demo_pkg:assets/tmux.conf",
        )
    )
    res_fail = phase_mod.run_tmux_phase(None, dry_run=True, settings=bad_settings, home=empty_home)
    assert res_fail.ok is False
    assert any("could not be resolved" in err for err in res_fail.failures)

    unset_settings = HostSettings(
        tmux=TmuxAnchorSettings(
            tmux_bin=str(fake_tmux),
            label="org.example.tmux",
            socket="mp-test",
            plist_dir=str(tmp_path / "agents"),
        )
    )
    res_skip = phase_mod.run_tmux_phase(None, dry_run=True, settings=unset_settings, home=empty_home)
    assert res_skip.ok is True

    # 2. Standalone (non-monorepo) plugin checkout under <cache>/plugins/<plug>/src/<mod>/<relpath> resolves via explicit home.
    standalone_home = tmp_path / "standalone-home"
    standalone_conf = (
        standalone_home / "Library" / "Caches" / "mactrl" / "plugins" / "standalone-tmux"
        / "src" / "custommod" / "assets" / "tmux.conf"
    )
    standalone_conf.parent.mkdir(parents=True)
    standalone_conf.write_text("set -g status on\n", encoding="utf-8")
    standalone_settings = HostSettings(
        tmux=TmuxAnchorSettings(
            tmux_bin=str(fake_tmux),
            label="org.example.tmux",
            socket="mp-test",
            plist_dir=str(tmp_path / "agents"),
            config_path="pkg:custommod:assets/tmux.conf",
        )
    )
    seen_tmux: list[list[str]] = []

    def fake_tmux_runner(argv):
        seen_tmux.append(list(argv))
        return ProcessResult(argv=tuple(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1)

    res_standalone = phase_mod.run_tmux_phase(
        None, dry_run=True, settings=standalone_settings, home=standalone_home, runner=fake_tmux_runner
    )
    assert res_standalone.ok is True, res_standalone.failures
    assert any(str(standalone_conf.resolve()) in arg for cmd in seen_tmux for arg in cmd)

    # 3. run_tmux_phase forwards explicit home and runner to the Layer-2 python probe (never probing real $HOME).
    probe_home = tmp_path / "probe-home"
    probe_py = probe_home / ".local" / "bin" / "python3"
    probe_py.parent.mkdir(parents=True)
    probe_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    probe_py.chmod(0o755)
    probed_conf = tmp_path / "layer2-asset" / "tmux.conf"
    probed_conf.parent.mkdir(parents=True)
    probed_conf.write_text("set -g status on\n", encoding="utf-8")
    probe_calls: list[list[str]] = []

    def probe_runner(argv):
        probe_calls.append(list(argv))
        if argv[0] == str(probe_py):
            return ProcessResult(
                argv=tuple(argv),
                returncode=0,
                stdout=f"{probed_conf}\n".encode("utf-8"),
                stderr=b"",
                timed_out=False,
                duration_ms=1,
            )
        return ProcessResult(argv=tuple(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1)

    res_l2 = phase_mod.run_tmux_phase(
        SimpleNamespace(cache_dir=str(tmp_path / "empty-cache")),
        dry_run=True,
        settings=HostSettings(
            tmux=TmuxAnchorSettings(
                tmux_bin=str(fake_tmux),
                label="org.example.tmux",
                socket="mp-test",
                plist_dir=str(tmp_path / "agents"),
                config_path="pkg:layer2only:assets/tmux.conf",
            )
        ),
        home=probe_home,
        runner=probe_runner,
    )
    assert res_l2.ok is True, res_l2.failures
    assert any(cmd[0] == str(probe_py) for cmd in probe_calls)


