"""Forwarded legacy host verbs (tmux) and the tmux configuration phase."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from mpcore.launchd import ServiceSpec
from mpcore.process import run_argv

from mphost.commands import macctl_command
from mphost.phase import enabled_services, run_tmux_phase
from mphost.settings import AnchorAppSettings, HostSettings, ServiceLabels, TmuxAnchorSettings

TMUX = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
ANCHOR_APP = "/Applications/Example Host.app"
ENV = {key: value for key, value in os.environ.items() if not key.startswith("TMUX")}


def _run(argv):
    return run_argv(argv, env=ENV, timeout=10)


def _host(tmp_path: Path, **extra) -> HostSettings:
    return HostSettings(
        anchor=AnchorAppSettings(app_path=ANCHOR_APP, executable_name="example-host"),
        tmux=TmuxAnchorSettings(tmux_bin=TMUX, retired_rc_markers=["Legacy tmux"]),
        labels=ServiceLabels(tailscaled="org.example.tailscaled", lanproxy="org.example.lanproxy"),
        staging_dir=str(tmp_path / "staging"),
        **extra,
    )


@pytest.mark.skipif(not os.access(TMUX, os.X_OK), reason="tmux is not installed")
def test_tmux_phase_validates_the_config_and_strips_retired_stubs(tmp_path: Path) -> None:
    good = tmp_path / "good.conf"
    good.write_text("set -g history-limit 5000\n")
    rc = tmp_path / ".tmux.conf"
    rc.write_text("set -g mouse on\n# >>> Legacy tmux >>>\nsource-file /old/repo/tmux.conf\n# <<< Legacy tmux <<<\n")
    host = _host(tmp_path)
    planned = run_tmux_phase(None, dry_run=True, runner=_run, settings=host, config_path=good, home=tmp_path)
    assert planned.ok and planned.changed and "/old/repo" in rc.read_text()
    applied = run_tmux_phase(None, dry_run=False, runner=_run, settings=host, config_path=good, home=tmp_path)
    assert applied.ok and rc.read_text() == "set -g mouse on\n"
    rc.write_text("# >>> Legacy tmux >>>\nsource-file /old/repo/tmux.conf\n# <<< Legacy tmux <<<\n\n")
    run_tmux_phase(None, dry_run=False, runner=_run, settings=host, config_path=good, home=tmp_path)
    assert not rc.exists(), "a file holding only the stub is deleted"
    # Negative control: tmux exits 0 on -f errors, so only source-file output reveals a broken config.
    bad = tmp_path / "bad.conf"
    bad.write_text("not-a-tmux-command\n")
    broken = run_tmux_phase(None, dry_run=False, runner=_run, settings=host, config_path=bad, home=tmp_path)
    assert not broken.ok and "does not load" in broken.failures[0]
    leftovers = run_argv(["/usr/bin/pgrep", "-f", f"mp{os.getpid()}_mpcfgcheck"]).stdout
    assert leftovers == b""


@pytest.mark.skipif(not os.access(TMUX, os.X_OK), reason="tmux is not installed")
def test_tmux_phase_uses_settings_config_path_and_skips_when_unconfigured(tmp_path: Path) -> None:
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    conf = host_dir / "tmux.conf"
    conf.write_text("set -g history-limit 5000\n")
    profile = SimpleNamespace(
        services=[], host=None, state_dir=str(tmp_path / "state"),
        machine=SimpleNamespace(host_dir=str(host_dir)), enabled_modules=[], service_modules={},
    )
    host_with_rel = _host(tmp_path).model_copy(update={"tmux": TmuxAnchorSettings(tmux_bin=TMUX, config_path="tmux.conf")})
    loaded = run_tmux_phase(profile, dry_run=True, runner=_run, settings=host_with_rel, home=tmp_path)
    assert loaded.ok and str(conf) in loaded.notes[0]

    unconfigured = run_tmux_phase(None, dry_run=True, runner=_run, settings=_host(tmp_path), home=tmp_path)
    assert unconfigured.ok and not unconfigured.changed and "no tmux config_path configured" in unconfigured.notes[0]


def test_tmux_phase_requires_tmux_and_existing_configured_file(tmp_path: Path) -> None:
    host = _host(tmp_path).model_copy(update={"tmux": TmuxAnchorSettings(tmux_bin=str(tmp_path / "missing"))})
    assert not run_tmux_phase(None, dry_run=True, settings=host, config_path=tmp_path / "x").ok
    if os.access(TMUX, os.X_OK):
        missing = run_tmux_phase(None, dry_run=True, settings=_host(tmp_path), config_path=tmp_path / "nope.conf")
        assert not missing.ok and "does not exist" in missing.failures[0]


def _profile(tmp_path: Path, host: HostSettings, *specs: ServiceSpec, gates=None, enabled=()) -> SimpleNamespace:
    return SimpleNamespace(services=list(specs), host=host, state_dir=str(tmp_path / "state"), machine=None,
                           enabled_modules=list(enabled), service_modules=gates or {})


def test_only_services_of_enabled_modules_are_considered(tmp_path: Path) -> None:
    a = ServiceSpec(label="org.example.a", program_arguments=["/usr/bin/true"])
    b = ServiceSpec(label="org.example.b", program_arguments=["/usr/bin/true"])
    c = ServiceSpec(label="org.example.c", program_arguments=["/usr/bin/true"])
    profile = _profile(tmp_path, HostSettings(), a, b, c, gates={"org.example.b": "on", "org.example.c": "off"},
                       enabled=["on"])
    assert [s.label for s in enabled_services(profile)] == ["org.example.a", "org.example.b"]


def test_usage_errors_and_unknown_verbs(tmp_path: Path) -> None:
    profile = _profile(tmp_path, _host(tmp_path))
    lines: list[str] = []
    assert macctl_command(profile, "tmux", ["--bogus"], out=lines.append) == 2
    assert macctl_command(profile, "vpnbox", [], out=lines.append) == 2
    assert macctl_command(profile, "tailscale", [], out=lines.append) == 2
    assert macctl_command(profile, "lanproxy", [], out=lines.append) == 2


@pytest.mark.skipif(not os.access(TMUX, os.X_OK), reason="tmux is not installed")
def test_tmux_phase_resolves_pkg_asset_config_path_and_validates(tmp_path: Path) -> None:
    """S-47: pkg:<module>:<relpath> resolves the packaged tmux.conf and runs source-file syntax checks."""
    # Point at a synthetic temp package on sys.path to stay 100% isolated from product packages.
    import sys

    pkg_dir = tmp_path / "_tmp_tmux_pkg"
    (pkg_dir / "assets").mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("")
    conf = pkg_dir / "assets" / "tmux.conf"
    conf.write_text("set -g history-limit 5000\n")
    sys.path.insert(0, str(tmp_path))
    try:
        host = _host(tmp_path).model_copy(
            update={"tmux": TmuxAnchorSettings(tmux_bin=TMUX, config_path="pkg:_tmp_tmux_pkg:assets/tmux.conf")}
        )
        ok = run_tmux_phase(None, dry_run=True, runner=_run, settings=host, home=tmp_path)
        assert ok.ok and str(conf) in ok.notes[0] and "loads cleanly" in ok.notes[0]
        conf.write_text("not-a-valid-tmux-command\n")
        bad = run_tmux_phase(None, dry_run=True, runner=_run, settings=host, home=tmp_path)
        assert not bad.ok and "does not load" in bad.failures[0]
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("_tmp_tmux_pkg", None)

