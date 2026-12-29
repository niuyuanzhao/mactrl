"""`macctl workspace <verb>`: legacy sync-workspace verbs over the declared service (no live launchctl)."""

from __future__ import annotations

import io
import os
from pathlib import Path
import re
import stat
import sys
from types import SimpleNamespace

import pytest

from mpcore.launchd import ServiceSpec, render_plist_bytes
from mpcore.process import ProcessResult
from mpworkspace import commands
from mpworkspace.auth import read_password_file

_ANCHOR = "/Applications/Test Host.app/Contents/MacOS/test-host"


def _ok(argv, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b"") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=returncode, stdout=stdout, stderr=stderr, timed_out=False,
                         duration_ms=0.0)


class _Launchctl:
    """Records launchctl argv; `print` reports a running job unless loaded=False."""

    def __init__(self, *, loaded: bool = True, running: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.loaded, self.running = loaded, running

    def __call__(self, argv):
        cmd = list(argv)
        self.calls.append(cmd)
        if cmd[1:2] == ["print"]:
            if not self.loaded:
                return _ok(cmd, returncode=113, stderr=b"Could not find service in domain for port")
            body = b"state = running\n\tpid = 4242\n" if self.running else b"state = not running\n"
            return _ok(cmd, body)
        if cmd[1:2] == ["bootout"]:
            self.loaded = False
        return _ok(cmd)


def _profile(tmp_path: Path, *extra: str) -> tuple[SimpleNamespace, ServiceSpec]:
    plist_dir = tmp_path / "LaunchAgents"
    plist_dir.mkdir()
    spec = ServiceSpec(
        label="org.example.workspace-test",
        program_arguments=[_ANCHOR, "--pre", "true", "--", "/usr/bin/python3", "-m", "mpworkspace",
                           "--port=18850", f"--password-file={tmp_path / 'pw'}", *extra],
        keep_alive=True, plist_dir=str(plist_dir),
    )
    (plist_dir / f"{spec.label}.plist").write_bytes(render_plist_bytes(spec))
    return SimpleNamespace(services=[spec], state_dir=str(tmp_path), cache_dir=str(tmp_path)), spec


def test_restart_uses_sighup_for_the_anchored_job_never_kickstart_kill(tmp_path: Path) -> None:
    profile, spec = _profile(tmp_path)
    launchctl = _Launchctl()
    out = io.StringIO()
    assert commands.macctl_command(profile, "workspace", ["restart"], runner=launchctl, out=out) == 0
    target = f"gui/{os.getuid()}/{spec.label}"
    assert ["/bin/launchctl", "kill", "SIGHUP", target] in launchctl.calls
    assert not any("-k" in call for call in launchctl.calls)
    stopped = _Launchctl(running=False)
    assert commands.macctl_command(profile, "workspace", ["restart"], runner=stopped, out=io.StringIO()) == 0
    assert ["/bin/launchctl", "kickstart", target] in stopped.calls
    assert not any("-k" in call for call in stopped.calls)
    unloaded = _Launchctl(loaded=False)
    assert commands.macctl_command(profile, "workspace", ["restart"], runner=unloaded, out=io.StringIO()) == 1


def test_passwd_writes_0600_record_then_restarts(tmp_path: Path, monkeypatch) -> None:
    profile, spec = _profile(tmp_path)
    answers = iter(["s3cret-pass", "s3cret-pass"])
    monkeypatch.setattr(commands, "run_passwd", lambda argv: __import__("mpworkspace.admin_cli", fromlist=["x"])
                        .run_passwd(argv, prompt=lambda _p: next(answers)))
    launchctl = _Launchctl()
    assert commands.macctl_command(profile, "workspace", ["passwd"], runner=launchctl, out=io.StringIO()) == 0
    record = tmp_path / "pw"
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert read_password_file(record).startswith("scrypt:")
    assert any(call[1:3] == ["kill", "SIGHUP"] for call in launchctl.calls)


def test_passwd_help_flag_matches_admin_cli_password_stdin(tmp_path: Path, monkeypatch) -> None:
    profile, _ = _profile(tmp_path)
    help_out = io.StringIO()
    assert commands.macctl_command(profile, "workspace", ["passwd", "--help"], out=help_out) == 0
    match = re.search(r"\[(--[a-z-]+)\]", help_out.getvalue())
    assert match is not None and match.group(1) == "--password-stdin"
    monkeypatch.setattr(sys, "stdin", io.StringIO("stdin-s3cret\n"))
    launchctl = _Launchctl()
    assert commands.macctl_command(profile, "workspace", ["passwd", match.group(1)],
                                   runner=launchctl, out=io.StringIO()) == 0
    record = tmp_path / "pw"
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert read_password_file(record).startswith("scrypt:")


def test_default_brew_prefix_honors_mactrl_brew_prefix() -> None:
    from mpcore.paths import brew_prefix

    assert str(brew_prefix(env={
        "MACTRL_BREW_PREFIX": "/opt/mactrl-brew",
        "MACOS_PLATFORM_BREW_PREFIX": "/opt/legacy-brew",
        "HOMEBREW_PREFIX": "/opt/hb",
    })) == "/opt/mactrl-brew"


def test_status_reports_listeners_and_proxy_upstreams(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path, "--enable-proxies")
    (tmp_path / "pw").write_text("x")
    listening = {18850, 18853, 18851, 19000, 18858, 8007, 18862}
    out = io.StringIO()
    code = commands.macctl_command(profile, "workspace", ["status"], runner=_Launchctl(), out=out,
                                   probe=lambda port: port in listening)
    text = out.getvalue()
    assert code == 0
    assert "running pid 4242" in text and "password     : set" in text
    assert "local        : yes  http://127.0.0.1:18850/" in text
    assert "serve entry  : yes  127.0.0.1:18853" in text
    assert "bifrost      : yes  :18851 -> :19000" in text
    assert "cpa          : no (proxy port :18852 not listening)" in text
    assert "gw           : yes  :18858 -> :8007" in text
    assert "gwlogin      : proxy up, login helper idle" in text


def test_refresh_requires_password_and_uninstall_keeps_it(tmp_path: Path) -> None:
    profile, spec = _profile(tmp_path)
    out = io.StringIO()
    assert commands.macctl_command(profile, "workspace", [], runner=_Launchctl(), out=out) == 1
    assert "passwd" in out.getvalue()
    (tmp_path / "pw").write_text("record")
    launchctl = _Launchctl()
    assert commands.macctl_command(profile, "workspace", ["uninstall"], runner=launchctl, out=io.StringIO()) == 0
    assert not (Path(spec.plist_dir) / f"{spec.label}.plist").exists()
    assert (tmp_path / "pw").exists(), "uninstall must keep the password file"
    assert any(call[1:2] == ["bootout"] for call in launchctl.calls)


def test_moved_and_unknown_verbs_fail_with_guidance(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    for verb in ("reload", "lean", "test", "bogus"):
        out = io.StringIO()
        assert commands.macctl_command(profile, "workspace", [verb], runner=_Launchctl(), out=out) == 2
        assert out.getvalue().strip()
    empty = SimpleNamespace(services=[])
    assert commands.macctl_command(empty, "workspace", ["status"], out=io.StringIO()) == 1
    with pytest.raises(LookupError):
        commands.workspace_service(empty)


# --- test: fake platform checkout and fake pytest/node processes ------------------------------------------


class _Suites:
    def __init__(self, *, pytest_rc: int = 0, node_rc: int = 0, has_pytest: bool = True) -> None:
        self.pytest_rc, self.node_rc, self.has_pytest = pytest_rc, node_rc, has_pytest
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        cmd = list(argv)
        self.calls.append((cmd, kwargs))
        if cmd[1:] == ["-c", "import pytest"]:
            return _ok(cmd, returncode=0 if self.has_pytest else 1, stderr=b"No module named pytest")
        if cmd[1:3] == ["-m", "pytest"]:
            return _ok(cmd, b"1 failed, 9 passed" if self.pytest_rc else b"10 passed", returncode=self.pytest_rc)
        if cmd[1:2] == ["--test"]:
            return _ok(cmd, b"# fail 1" if self.node_rc else b"# pass 2", returncode=self.node_rc)
        raise AssertionError(f"unexpected process {cmd}")


def _checkout(tmp_path: Path) -> Path:
    source = tmp_path / "platform"
    (source / "packages" / "workspace" / "tests").mkdir(parents=True)
    (source / "packages" / "web" / "tests").mkdir(parents=True)
    for name in ("views.test.mjs", "core-features.test.mjs"):
        (source / "packages" / "web" / "tests" / name).write_text("")
    (source / "packages" / "web" / "tests" / "helpers.mjs").write_text("")
    return source


def _which(name: str) -> str | None:
    return {"node": "/fake/node", "/fake/python": "/fake/python"}.get(name)


def test_test_runs_every_suite_after_a_failure_and_reports_one(tmp_path: Path) -> None:
    source = _checkout(tmp_path)
    suites = _Suites(pytest_rc=1)
    out = io.StringIO()
    code = commands.run_regression_suites(["--source", str(source), "--python", "/fake/python"], runner=suites,
                                          out=out, which=_which)
    text = out.getvalue()
    assert code == 1
    argvs = [argv for argv, _ in suites.calls]
    pytest_argv = ["/fake/python", "-m", "pytest", "-W", "error", "packages/workspace/tests", "-p", "no:cacheprovider"]
    assert pytest_argv in argvs
    assert argvs[-1] == ["/fake/node", "--test", "packages/web/tests/core-features.test.mjs",
                         "packages/web/tests/views.test.mjs"], "the web suite must still run after pytest failed"
    assert all(kw["cwd"] == source.resolve() for _, kw in suites.calls)
    assert "FAIL  workspace (pytest) (exit 1)" in text and "PASS  web (node --test)" in text
    assert "1 failed, 9 passed" in text and "1/2 suites passed." in text
    passing = _Suites()
    out = io.StringIO()
    assert commands.run_regression_suites([f"--source={source}", "--python=/fake/python"], runner=passing, out=out,
                                          which=_which) == 0
    assert "2/2 suites passed." in out.getvalue()
    assert commands.run_regression_suites([f"--source={source}", "--python=/fake/python"],
                                          runner=_Suites(node_rc=1), out=io.StringIO(), which=_which) == 1


def test_test_requires_a_source_checkout_and_tools(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    out = io.StringIO()
    assert commands.macctl_command(profile, "workspace", ["test"], runner=_Suites(), out=out) == 2
    assert "--source" in out.getvalue()
    source = _checkout(tmp_path)
    args = ["--source", str(source), "--python", "/fake/python"]
    for argv in (["--source", str(tmp_path / "LaunchAgents")], [*args, "--bogus"], ["--sou", str(source)],
                 ["--source"]):
        assert commands.run_regression_suites(argv, runner=_Suites(), out=io.StringIO(), which=_which) == 2
    no_pytest = _Suites(has_pytest=False)
    out = io.StringIO()
    assert commands.run_regression_suites(args, runner=no_pytest, out=out, which=_which) == 2
    assert "--python" in out.getvalue() and len(no_pytest.calls) == 1
    no_node = _Suites()
    out = io.StringIO()
    assert commands.run_regression_suites(args, runner=no_node, out=out,
                                          which=lambda n: "/fake/python" if n == "/fake/python" else None) == 2
    assert "sync-node" in out.getvalue() and not any(a[1:3] == ["-m", "pytest"] for a, _ in no_node.calls)
    assert commands.run_regression_suites(["--source", str(source), "--python", "/missing/python"], runner=_Suites(),
                                          out=io.StringIO(), which=_which) == 2


@pytest.mark.parametrize("argv", [
    ["workspace", "--help"],
    ["workspace", "-h"],
    ["workspace", "uninstall", "--help"],
    ["workspace", "uninstall", "-h"],
    ["workspace", "restart", "--help"],
    ["workspace", "status", "--help"],
    ["workspace", "serve", "--help"],
    ["workspace", "vendor", "--help"],
    ["workspace", "passwd", "--help"],
    ["workspace", "test", "--help"],
    ["codeserver", "--help"],
    ["codeserver", "uninstall", "--help"],
    ["ios-voice", "--help"],
])
def test_workspace_ctl_help_flags_return_zero_with_zero_side_effects(argv: list[str], monkeypatch) -> None:
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    out = io.StringIO()
    code = commands.main(
        argv,
        runner=lambda cmd, **kw: pytest.fail(f"--help must never run {cmd}"),
        out=out,
        probe=lambda port: pytest.fail(f"--help must never probe port {port}"),
    )
    assert code == 0
    assert "Usage:" in out.getvalue() or "usage:" in out.getvalue()


@pytest.mark.parametrize("argv", [
    ["uninstall", "--unknown-flag"],
    ["uninstall", "extra"],
    ["restart", "--unknown-flag"],
    ["status", "--unknown-flag"],
    ["serve", "--unknown-flag"],
    ["serve", "/bin/a", "/bin/b"],
])
def test_workspace_subcommands_reject_unknown_flags_with_exit_2_and_no_side_effects(
    tmp_path: Path, argv: list[str]
) -> None:
    profile, spec = _profile(tmp_path)
    out = io.StringIO()
    code = commands.macctl_command(
        profile,
        "workspace",
        argv,
        runner=lambda cmd, **kw: pytest.fail(f"invalid args must never run {cmd}"),
        out=out,
        probe=lambda port: pytest.fail(f"invalid args must never probe port {port}"),
    )
    assert code == 2
    assert (Path(spec.plist_dir) / f"{spec.label}.plist").exists()
    assert "Usage:" in out.getvalue()
