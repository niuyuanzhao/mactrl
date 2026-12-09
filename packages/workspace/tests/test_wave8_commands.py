"""`macctl workspace <verb>`: legacy sync-workspace verbs over the declared service (no live launchctl)."""

from __future__ import annotations

import io
import json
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
    assert commands._default_brew_prefix({
        "MACTRL_BREW_PREFIX": "/opt/mactrl-brew",
        "MACOS_PLATFORM_BREW_PREFIX": "/opt/legacy-brew",
        "HOMEBREW_PREFIX": "/opt/hb",
    }) == "/opt/mactrl-brew"


def test_status_reports_listeners_and_proxy_upstreams(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path, "--enable-proxies")
    (tmp_path / "pw").write_text("x")
    listening = {18850, 18853, 18851, 19000}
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
    for verb in ("reload", "test", "bogus"):
        out = io.StringIO()
        assert commands.macctl_command(profile, "workspace", [verb], runner=_Launchctl(), out=out) == 2
        assert out.getvalue().strip()
    empty = SimpleNamespace(services=[])
    assert commands.macctl_command(empty, "workspace", ["status"], out=io.StringIO()) == 1
    with pytest.raises(LookupError):
        commands.workspace_service(empty)


# --- lean: fake elan home, fake elan/lake/lean processes; never runs real tools or touches ~/.elan ----------

_FAKE_ELAN = "/fake/bin/elan"
_BENIGN_FAILURE = b"<stdin>:5:2: error: linarith failed to find a contradiction\n"


def _toolchain(home: Path, tag: str) -> Path:
    root = home / "toolchains" / f"leanprover--lean4---{tag}"
    (root / "bin").mkdir(parents=True)
    for tool in ("lake", "lean"):
        (root / "bin" / tool).write_text("#!/bin/sh\nexit 99\n")
        (root / "bin" / tool).chmod(0o755)
    return root


class _LeanTools:
    """Fake elan/lake/lean: elan installs a toolchain, cache get drops Mathlib.olean, lean reports `outcome`."""

    def __init__(self, home: Path, *, outcome: str = "verified", diagnostics: bytes = _BENIGN_FAILURE,
                 cache_ok: bool = True, elan_ok: bool = True) -> None:
        self.home, self.outcome, self.diagnostics = home, outcome, diagnostics
        self.cache_ok, self.elan_ok = cache_ok, elan_ok
        self.calls: list[tuple[list[str], dict]] = []

    def argvs(self, tool: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if Path(argv[0]).name == tool]

    def __call__(self, argv, **kwargs):
        cmd = list(argv)
        self.calls.append((cmd, kwargs))
        tool = Path(cmd[0]).name
        if tool == "elan" and cmd[1:3] == ["toolchain", "install"]:
            if not self.elan_ok:
                return _ok(cmd, returncode=1, stderr=b"error: no such toolchain")
            _toolchain(self.home, cmd[3].split(":", 1)[1])
            return _ok(cmd)
        if tool == "lake" and cmd[1:] == ["update"]:
            return _ok(cmd, b"mathlib: cloning")
        if tool == "lake" and cmd[1:] == ["exe", "cache", "get"]:
            if self.cache_ok:
                olean = Path(kwargs["cwd"]) / commands._MATHLIB_OLEAN
                olean.parent.mkdir(parents=True, exist_ok=True)
                olean.write_bytes(b"olean")
            return _ok(cmd, b"Decompressing 5000 files")
        if tool == "lean" and cmd[1:] == ["--version"]:
            return _ok(cmd, b"Lean (version 4.20.0, arm64-apple-darwin)\n")
        if tool == "lean" and cmd[1:] == ["--stdin"]:
            source = kwargs["input_bytes"].decode("utf-8")
            if self.outcome != "verified":
                return _ok(cmd, self.diagnostics, returncode=1)
            if not source.startswith("import Lean\n"):
                return _ok(cmd)
            nonce = re.search(r"AXCHK[0-9a-f]{24}", source).group(0)
            return _ok(cmd, f"{nonce}\tAX\t__axchk_example\tpropext\tQuot.sound\n{nonce}\tDONE\t1\n".encode())
        raise AssertionError(f"unexpected process {cmd}")


def _lean_setup(tmp_path: Path, *tags: str, extra: tuple[str, ...] = ()) -> tuple[ServiceSpec, Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    _, spec = _profile(tmp_path, f"--cache-dir={tmp_path / 'cache'}", *extra)
    home = tmp_path / "elan"
    (home / "toolchains").mkdir(parents=True)
    for tag in tags:
        _toolchain(home, tag)
    return spec, home, (tmp_path / "cache").resolve() / "lean-sandbox"


def _run_lean(spec, home, argv, tools, *, free: int = 10**12, elan: str | None = _FAKE_ELAN) -> tuple[int, str]:
    out = io.StringIO()
    code = commands.install_lean_sandbox(spec, argv, runner=tools, out=out, elan_home=home,
                                         free_bytes=lambda _p: free,
                                         which=lambda name: elan if name == "elan" else None)
    return code, out.getvalue()


def test_lean_without_tag_picks_newest_toolchain_writes_sandbox_and_verifies(tmp_path: Path) -> None:
    spec, home, sandbox = _lean_setup(tmp_path, "v4.19.0", "v4.20.0")
    tools = _LeanTools(home)
    code, text = _run_lean(spec, home, [], tools)
    assert code == 0, text
    assert (sandbox / "lean-toolchain").read_text() == "leanprover/lean4:v4.20.0\n"
    lakefile = (sandbox / "lakefile.toml").read_text()
    assert 'rev = "v4.20.0"' in lakefile and 'git = "https://github.com/leanprover-community/mathlib4.git"' in lakefile
    assert stat.S_IMODE(sandbox.stat().st_mode) == 0o700
    lake = str(home / "toolchains" / "leanprover--lean4---v4.20.0" / "bin" / "lake")
    assert tools.argvs("lake") == [[lake, "update"], [lake, "exe", "cache", "get"]]
    assert all(kw["cwd"] == sandbox and kw["timeout"] >= 3600 for argv, kw in tools.calls if argv[0] == lake)
    assert tools.argvs("elan") == []
    # Verification runs the explainer's snippet verifier: the newest toolchain's lean, cwd = the sandbox.
    stdin_runs = [kw for argv, kw in tools.calls if argv[1:] == ["--stdin"]]
    assert stdin_runs and all(kw["cwd"] == sandbox for kw in stdin_runs)
    assert b"import Mathlib" in stdin_runs[0]["input_bytes"]
    assert "has_mathlib=True status=verified" in text and "ready" in text


def test_lean_missing_lake_installs_the_toolchain_with_elan(tmp_path: Path) -> None:
    spec, home, sandbox = _lean_setup(tmp_path, "v4.20.0")
    tools = _LeanTools(home)
    code, text = _run_lean(spec, home, ["v4.21.0"], tools)
    assert code == 0, text
    assert tools.calls[0][0] == [_FAKE_ELAN, "toolchain", "install", "leanprover/lean4:v4.21.0"]
    assert tools.argvs("lake")[0][0].endswith("leanprover--lean4---v4.21.0/bin/lake")
    assert (sandbox / "lean-toolchain").read_text() == "leanprover/lean4:v4.21.0\n"
    failing = _LeanTools(home, elan_ok=False)
    code, text = _run_lean(spec, home, ["v4.22.0"], failing)
    assert code == 1 and "elan toolchain install failed" in text
    assert failing.argvs("lake") == []


def test_lean_skips_download_when_mathlib_matches_the_pinned_toolchain(tmp_path: Path) -> None:
    spec, home, sandbox = _lean_setup(tmp_path, "v4.20.0")
    (sandbox / commands._MATHLIB_OLEAN).parent.mkdir(parents=True)
    (sandbox / commands._MATHLIB_OLEAN).write_bytes(b"olean")
    (sandbox / "lean-toolchain").write_text("leanprover/lean4:v4.20.0\n")
    tools = _LeanTools(home)
    code, text = _run_lean(spec, home, [], tools, free=0)
    assert code == 0, text
    assert "skipping the download" in text and tools.argvs("lake") == []
    assert not (sandbox / "lakefile.toml").exists()
    # Negative control: a sandbox pinned to another release is rebuilt, not skipped.
    (sandbox / "lean-toolchain").write_text("leanprover/lean4:v4.19.0\n")
    rebuild = _LeanTools(home)
    code, text = _run_lean(spec, home, [], rebuild)
    assert code == 0, text
    assert [argv[1:] for argv in rebuild.argvs("lake")] == [["update"], ["exe", "cache", "get"]]
    assert (sandbox / "lean-toolchain").read_text() == "leanprover/lean4:v4.20.0\n"


def test_lean_refuses_to_install_with_less_than_8_gb_free(tmp_path: Path) -> None:
    spec, home, sandbox = _lean_setup(tmp_path, "v4.20.0")
    tools = _LeanTools(home)
    seen: list[Path] = []
    out = io.StringIO()
    code = commands.install_lean_sandbox(
        spec, [], runner=tools, out=out, elan_home=home, which=lambda name: _FAKE_ELAN,
        free_bytes=lambda path: seen.append(path) or 8_000_000 * 1024 - 1)
    assert code == 1 and "8 GB" in out.getvalue()
    assert seen == [sandbox.parent]
    assert tools.calls == [] and not sandbox.exists()


def test_lean_verification_failures_return_nonzero(tmp_path: Path) -> None:
    spec, home, _ = _lean_setup(tmp_path, "v4.20.0")
    # A proof failure still proves Mathlib loads (legacy criterion) ...
    code, text = _run_lean(spec, home, [], _LeanTools(home, outcome="failed"))
    assert code == 0, text
    # ... but an unresolved Mathlib import does not.
    missing = _LeanTools(home, outcome="failed", diagnostics=b"<stdin>:1:0: error: unknown module prefix 'Mathlib'\n")
    code, text = _run_lean(spec, home, [], missing)
    assert code == 1 and "verification failed" in text
    # No Mathlib.olean after the cache download: the verifier reports has_mathlib=False.
    spec2, home2, _ = _lean_setup(tmp_path / "nomathlib", "v4.20.0")
    code, text = _run_lean(spec2, home2, [], _LeanTools(home2, cache_ok=False))
    assert code == 1 and "has_mathlib=False" in text
    # Mathlib built for an older release than the toolchain the explainer runs is a failure, not "failed proof".
    spec3, home3, _ = _lean_setup(tmp_path / "mismatch", "v4.19.0", "v4.20.0")
    code, text = _run_lean(spec3, home3, ["v4.19.0"], _LeanTools(home3, outcome="failed"))
    assert code == 1 and "bundle_settings.explainer.lean.executable" in text


def test_lean_sandbox_follows_the_explainer_bundle_settings(tmp_path: Path) -> None:
    custom = tmp_path / "custom-sandbox"
    settings = tmp_path / "bundles.json"
    settings.write_text(json.dumps({"explainer": {"lean": {"sandbox_dir": str(custom)}}}))
    spec, home, default = _lean_setup(tmp_path, "v4.20.0", extra=(f"--bundle-settings={settings}",))
    tools = _LeanTools(home)
    code, text = _run_lean(spec, home, [], tools)
    assert code == 0, text
    assert (custom / "lean-toolchain").is_file() and not default.exists()
    assert {kw["cwd"] for argv, kw in tools.calls if Path(argv[0]).name == "lake"} == {custom}


def test_lean_reports_missing_prerequisites(tmp_path: Path, monkeypatch) -> None:
    spec, home, _ = _lean_setup(tmp_path, "v4.20.0")
    code, text = _run_lean(spec, home, [], _LeanTools(home), elan=None)
    assert code == 1 and "mactrl install elan-init" in text
    for bad in (["4.20"], ["v4.20.0", "extra"], ['v4.20.0"\nrev = "evil']):
        assert _run_lean(spec, home, bad, _LeanTools(home))[0] == 2
    empty_home = tmp_path / "empty-elan"
    (empty_home / "toolchains").mkdir(parents=True)
    code, text = _run_lean(spec, empty_home, [], _LeanTools(empty_home))
    assert code == 1 and "pass a TAG" in text
    bare_dir = tmp_path / "bare-profile"
    bare_dir.mkdir()
    _, bare = _profile(bare_dir)
    code, text = _run_lean(bare, home, [], _LeanTools(home))
    assert code == 1 and "--cache-dir" in text
    monkeypatch.setitem(sys.modules, "mpexplainer.lean_snippet", None)
    code, text = _run_lean(spec, home, [], _LeanTools(home))
    assert code == 1 and "mpexplainer" in text


def test_lean_dispatches_through_macctl_command(tmp_path: Path, monkeypatch) -> None:
    spec, home, sandbox = _lean_setup(tmp_path, "v4.20.0")
    (home / "bin").mkdir()
    (home / "bin" / "elan").write_text("#!/bin/sh\nexit 99\n")
    (home / "bin" / "elan").chmod(0o755)
    (sandbox / commands._MATHLIB_OLEAN).parent.mkdir(parents=True)
    (sandbox / commands._MATHLIB_OLEAN).write_bytes(b"olean")
    (sandbox / "lean-toolchain").write_text("leanprover/lean4:v4.20.0\n")
    monkeypatch.setenv("ELAN_HOME", str(home))
    tools = _LeanTools(home)
    out = io.StringIO()
    profile = SimpleNamespace(services=[spec])
    assert commands.macctl_command(profile, "workspace", ["lean"], runner=tools, out=out) == 0, out.getvalue()
    assert "skipping the download" in out.getvalue() and tools.argvs("lake") == []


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


def test_migrate_reading_verb_passes_the_service_roots(tmp_path: Path, monkeypatch) -> None:
    profile, _ = _profile(tmp_path, f"--docs-root={tmp_path / 'docs'}", f"--state-dir={tmp_path / 'state'}",
                          f"--cache-dir={tmp_path / 'cache'}")
    seen: list[list[str]] = []
    import mpworkspace.reading_migrate as migrate

    monkeypatch.setattr(migrate, "main", lambda argv: (seen.append(list(argv)), 0)[1])
    code = commands.macctl_command(profile, "workspace", ["migrate-reading", "--legacy-db", "/x/tr.db", "--dry-run"],
                                   runner=_Launchctl(), out=io.StringIO())
    assert code == 0
    assert seen == [[f"--docs-root={tmp_path / 'docs'}", f"--state-dir={tmp_path / 'state'}",
                     f"--cache-dir={tmp_path / 'cache'}", "--legacy-db", "/x/tr.db", "--dry-run"]]
    bare, _ = _profile(tmp_path / "bare") if (tmp_path / "bare").mkdir() is None else (None, None)
    assert commands.macctl_command(bare, "workspace", ["migrate-reading"], runner=_Launchctl(),
                                   out=io.StringIO()) == 1


@pytest.mark.parametrize("argv", [
    ["workspace", "--help"],
    ["workspace", "-h"],
    ["workspace", "uninstall", "--help"],
    ["workspace", "uninstall", "-h"],
    ["workspace", "restart", "--help"],
    ["workspace", "status", "--help"],
    ["workspace", "serve", "--help"],
    ["workspace", "vendor", "--help"],
    ["workspace", "migrate-reading", "--help"],
    ["workspace", "passwd", "--help"],
    ["workspace", "lean", "--help"],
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
