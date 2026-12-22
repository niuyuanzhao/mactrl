"""Legacy Rime command parity: argv grammar, --root, prerequisites, bootstrap, helper lifecycle, logs.

Every test injects the runner, signal function, sleep, spawn, brew and installer; nothing here may
reach launchctl, Homebrew, the Rime directory or a live process.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from mpcore.process import ProcessResult
from rime_rerank.rime_assets import RimeAssets, StepLog
from rime_rerank.rime_commands import USAGE, UsageError, main, parse_argv
from rime_rerank.rime_config import HelperSettings, RimeSettings, load_rime_settings, reroot_settings
from rime_rerank.rime_daemon import rerank_service_spec
from rime_rerank.rime_helper import CODE_DIGEST_ENV, RimeHelper, helper_code_digest, spawn_detached
from rime_rerank.rime_phase import COMMANDS, ensure_prereqs, phase_result, run_rime_command

UID = 501
LABEL = "org.example.rime-rerank"
RETIRED = "org.example.old-rerank"
BREW = "/fake/brew"
RULES = {"managed_dirs": ["lua", "dicts"], "managed_files": ["*.yaml", "*.lua"], "preserve": ["user.yaml"]}


@pytest.fixture(autouse=True)
def _no_real_processes(monkeypatch):
    """A default runner or spawn would start a real process; fail loudly instead."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"real subprocess attempted: {args!r}")
    monkeypatch.setattr(subprocess, "Popen", refuse)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _executable(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _source(path: Path) -> None:
    _write(path, {"context_pinyin.schema.yaml": "dictionary: rime_ice\nlua_translator@generative_translator\n",
                  "default.custom.yaml": "patch:\n  menu/page_size: 20\n",
                  "context_pinyin.custom.yaml": "Shift_L: noop\nShift_R: noop\n", "lua/x.lua": "x"})


def _settings(tmp_path: Path, *, helper: bool = True, anchor: bool = False, **overrides) -> RimeSettings:
    app = tmp_path / "Squirrel.app"
    _executable(app / "Contents" / "MacOS" / "Squirrel")
    _source(tmp_path / "state" / "source")
    data = {
        "rime_dir": str(tmp_path / "Rime"), "asset_root": str(tmp_path / "assets"),
        "source_dir": str(tmp_path / "state" / "source"), "squirrel_app": str(app),
        "rime_deployer": _executable(tmp_path / "bin" / "rime_deployer"), "ensure_squirrel_running": False,
        "ax_probe": _executable(tmp_path / "helper-bin" / "context-probe"), "deploy": RULES,
        "framework": {"url": "https://example.invalid/a.zip", "cache_name": "a.zip", "vendor": "a",
                      "allowlist": ["*"]},
        "invariants": [{"path": "default.custom.yaml", "min_int": {"key": "menu/page_size", "minimum": 20}}],
    }
    if helper:
        data["helper"] = {
            "label": LABEL, "retired_labels": [RETIRED], "plist_dir": str(tmp_path / "LaunchAgents"),
            "state_dir": str(tmp_path / "helper"), "python": _executable(tmp_path / "py" / "python"),
            "anchor": _executable(tmp_path / "anchor" / "tcc-anchor") if anchor else None,
            "environment": {"PYTHONPATH": "/opt/example/libexec"},
        }
    data.update(overrides)
    return RimeSettings.model_validate(data)


def _result(argv, code=0, stdout=b"", stderr=b""):
    return ProcessResult(argv=[str(a) for a in argv], returncode=code, stdout=stdout, stderr=stderr,
                         timed_out=False, duration_ms=0)


class FakeHost:
    """Fake launchctl (per-label load state), ps, pgrep, brew, the helper interpreter, and signals."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.loaded: dict[str, dict] = {}
        self.commands: dict[int, str] = {}
        self.alive: set[int] = set()
        self.stubborn: set[int] = set()
        self.signals: list[tuple[int, int]] = []
        self.brew_installed = {"librime", "squirrel-app"}
        self.python_ok = True
        self.bootstrap_rc = 0
        self.bootout_rc = 0
        self.next_pid = 9000
        self.spawned: list[tuple[list[str], Path, dict]] = []
        self.child_dies = False
        self.envs: list[dict | None] = []

    def _pid(self) -> int:
        self.next_pid += 1
        self.alive.add(self.next_pid)
        return self.next_pid

    def _label(self, target: str) -> str:
        return target.rsplit("/", 1)[-1]

    def __call__(self, argv, timeout=None, env=None, **_):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        self.envs.append(env)
        name = Path(argv[0]).name
        if name == "launchctl":
            return self._launchctl(argv)
        if name == "ps" and "command=" in argv:
            pid = int(argv[-1])
            return _result(argv, 0, f"{self.commands[pid]}\n".encode()) if pid in self.commands else _result(argv, 1)
        if name == "pgrep":
            return _result(argv, 1)
        if argv[0] == BREW and argv[1] == "list":
            return _result(argv, 0 if argv[-1] in self.brew_installed else 1)
        if argv[1:2] == ["-c"]:
            return _result(argv, 0 if self.python_ok else 1, stderr=b"ModuleNotFoundError: rime_rerank")
        if name == "rime_deployer":
            Path(argv[-1], "default.prism.bin").write_text("build")
        if name == "git" and argv[1] == "clone":
            Path(argv[-1]).mkdir(parents=True, exist_ok=True)
            Path(argv[-1], "README.md").write_text("squirrel")
        return _result(argv)

    def _launchctl(self, argv):
        verb = argv[1]
        if verb == "print":
            entry = self.loaded.get(self._label(argv[2]))
            if entry is None:
                return _result(argv, 113, stderr=f'Could not find service "{self._label(argv[2])}"'.encode())
            args = "".join(f"\t\t{arg}\n" for arg in entry["args"])
            state = f"state = running\n\tpid = {entry['pid']}\n" if entry["pid"] else "state = not running\n"
            return _result(argv, 0, f"{argv[2]} = {{\n\t{state}\targuments = {{\n{args}\t}}\n}}\n".encode())
        if verb == "bootout":
            if self.bootout_rc:
                return _result(argv, self.bootout_rc, stderr=b"Boot-out failed: 5: Input/output error")
            label = plistlib.loads(Path(argv[3]).read_bytes())["Label"] if len(argv) > 3 else self._label(argv[2])
            if self.loaded.pop(label, None) is None:
                return _result(argv, 3, stderr=b"Boot-out failed: 3: No such process")
            return _result(argv)
        if verb == "bootstrap":
            if self.bootstrap_rc:
                return _result(argv, self.bootstrap_rc, stderr=b"Bootstrap failed: 125: Unknown error")
            data = plistlib.loads(Path(argv[3]).read_bytes())
            self.loaded[data["Label"]] = {"pid": self._pid(), "args": data["ProgramArguments"]}
            return _result(argv)
        if verb == "kickstart":
            entry = self.loaded[self._label(argv[-1])]
            if "-k" in argv or not entry["pid"]:
                entry["pid"] = self._pid()
            return _result(argv)
        return _result(argv)  # enable, kill SIGHUP

    def kill(self, pid, sig):
        self.signals.append((pid, sig))
        if pid not in self.alive:
            raise ProcessLookupError(pid)
        if sig in (signal.SIGTERM, signal.SIGKILL) and (pid not in self.stubborn or sig == signal.SIGKILL):
            self.alive.discard(pid)

    def spawn(self, argv, log_path, env):
        self.spawned.append((list(argv), log_path, dict(env)))
        pid = self._pid()
        self.commands[pid] = " ".join(argv)
        if self.child_dies:
            self.alive.discard(pid)
        return SimpleNamespace(pid=pid, poll=lambda: 1 if self.child_dies else None)

    def launchctl_calls(self):
        return [call[1:] for call in self.calls if Path(call[0]).name == "launchctl" and call[1] != "print"]


def _helper(settings: RimeSettings, host: FakeHost) -> RimeHelper:
    return RimeHelper(settings, runner=host, signal_fn=host.kill, sleep=lambda _: None, spawn=host.spawn, uid=UID,
                      environ={"HOME": "/home/example"})


def _run(command: str, settings: RimeSettings, host: FakeHost, **kwargs) -> StepLog:
    defaults = {"runner": host, "signal_fn": host.kill, "sleep": lambda _: None, "spawn": host.spawn, "uid": UID,
                "brew": BREW, "installer": lambda operands: pytest.fail(f"unexpected install {operands}"),
                "environ": {"HOME": "/home/example"}}
    return run_rime_command(command, settings, **{**defaults, **kwargs})


def _profile(tmp_path: Path, settings: RimeSettings) -> SimpleNamespace:
    config = tmp_path / "rime.json"
    config.write_text(settings.model_dump_json(), encoding="utf-8")
    return SimpleNamespace(enabled_modules=["rime"], machine=SimpleNamespace(rime_settings=str(config)))


def _macctl(profile, argv, host: FakeHost, *, name="rime", environ=None, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, profile=profile, name=name, runner=host, signal_fn=host.kill, sleep=lambda _: None,
                spawn=host.spawn, uid=UID, brew=lambda: BREW,
                installer=kwargs.pop("installer", lambda operands: pytest.fail("unexpected install")),
                environ=environ if environ is not None else {"HOME": "/home/example"}, out=out, err=err,
                **kwargs)
    return code, out.getvalue(), err.getvalue()


# -- argv grammar --------------------------------------------------------------------------


def test_parse_argv_follows_the_legacy_grammar():
    assert parse_argv([]).command == "update"
    parsed = parse_argv(["sync", "--dry-run", "--root", "/r", "--json"])
    assert (parsed.command, parsed.dry_run, parsed.root, parsed.json_output) == ("sync", True, "/r", True)
    assert parse_argv(["update-rime-ice", "--root=/x"]).root == "/x"
    for word in ("help", "-h", "--help"):
        assert parse_argv([word]).command == "help"
    for argv, code, message in ((["bogus"], 2, "unknown command: bogus"), (["sync", "--force"], 2, "unknown option"),
                                (["sync", "extra"], 2, "unknown option: extra"),
                                (["sync", "--root"], 1, "missing path after --root")):
        with pytest.raises(UsageError, match=message) as caught:
            parse_argv(argv)
        assert caught.value.code == code
    legacy = {"doctor", "bootstrap", "update", "ensure-prereqs", "update-rime-ice", "update-dicts", "update-grammar",
              "sync", "smoke", "housekeep", "start", "stop", "restart", "status", "logs", "install-agent",
              "uninstall-agent", "rollback"}
    assert legacy <= set(COMMANDS)


def test_main_help_errors_and_command_group_names(tmp_path):
    host = FakeHost()
    profile = _profile(tmp_path, _settings(tmp_path))
    for name in ("rime", "input-method", "context-pinyin", "squirrel"):
        code, out, _ = _macctl(profile, ["help"], host, name=name)
        assert code == 0 and out == USAGE.format(name=name)
    code, _, err = _macctl(profile, ["bogus"], host)
    assert code == 2 and err == "unknown command: bogus\nRun: mactrl rime help\n"
    code, _, err = _macctl(profile, ["sync", "--root"], host)
    assert code == 1 and err == "missing path after --root\n"
    assert _macctl(profile, [], host, name="not-rime")[0] == 2
    missing = SimpleNamespace(enabled_modules=["rime"], machine=SimpleNamespace(rime_settings=None))
    code, _, err = _macctl(missing, ["doctor"], host)
    assert code == 1 and "declares no machine.rime_settings" in err
    assert host.calls == []


@pytest.mark.parametrize("script", ["rime-rerank", "rime-ctl"])
def test_console_script_keeps_help_and_exit_codes(script, monkeypatch, capsys):
    from importlib.metadata import EntryPoint
    import tomllib

    package = Path(__file__).resolve().parents[1]
    scripts = tomllib.loads((package / "pyproject.toml").read_text())["project"]["scripts"]
    invoke = EntryPoint(name=script, value=scripts[script], group="console_scripts").load()
    for args, code in [(["--help"], 0), (["sync", "--root"], 1), (["--unknown"], 2)]:
        monkeypatch.setattr(sys, "argv", [script, *args])
        assert invoke() == code
        captured = capsys.readouterr()
        if code == 0:
            assert captured.out == USAGE.format(name="rime")
        else:
            assert captured.err


# -- --root ----------------------------------------------------------------------------------


def test_reroot_reproduces_the_legacy_layout(tmp_path):
    settings = _settings(tmp_path)
    root = tmp_path / "sandbox"
    rooted = reroot_settings(settings, root)
    assert rooted.rime_dir == str(root / "Rime") and rooted.asset_root == str(root)
    assets = RimeAssets(rooted)
    assert (assets.cache_dir, assets.staging_dir, assets.vendor_dir) == (root / "cache", root / "staging",
                                                                         root / "vendor")
    assert rooted.helper.state_dir == str(root / "rime-context-rerank")
    assert rooted.ax_probe == str(root / "rime-context-rerank" / "bin" / "context-probe")
    assert (rooted.source_dir, rooted.helper.plist_dir, rooted.helper.label) == (
        settings.source_dir, settings.helper.plist_dir, settings.helper.label)
    helper = _helper(rooted, FakeHost())
    assert helper.log_path == root / "rime-context-rerank" / "helper.log"
    assert helper.plist_path == Path(settings.helper.plist_dir) / f"{LABEL}.plist"
    with pytest.raises(ValueError, match="iCloud"):
        reroot_settings(settings, tmp_path / "home" / "Documents" / "r", home=tmp_path / "home")
    with pytest.raises(ValueError, match="overlap"):
        reroot_settings(settings, Path(settings.source_dir).parent)
    os.chdir(tmp_path)
    assert reroot_settings(settings, "rel").asset_root == str(tmp_path / "rel")


def test_root_option_redirects_rollback_and_housekeep(tmp_path):
    settings = _settings(tmp_path)
    profile, host, root = _profile(tmp_path, settings), FakeHost(), tmp_path / "sandbox"
    _write(root / "Rime", {"build/a": "current", "build.previous/a": "previous"})
    _write(root / "staging", {"a.extract/x": "scratch", "rime-build-smoke/y": "scratch", "a.entries": "audit"})
    assert _macctl(profile, ["rollback", "--root", str(root)], host)[0] == 0
    assert (root / "Rime" / "build" / "a").read_text() == "previous"
    code, out, _ = _macctl(profile, ["housekeep", "--root", str(root)], host)
    assert code == 0 and "removed staging scratch a.extract, rime-build-smoke" in out
    assert sorted(p.name for p in (root / "staging").iterdir()) == ["a.entries"]
    assert not Path(settings.rime_dir).exists() and not Path(settings.asset_root).exists()


# -- prerequisites ---------------------------------------------------------------------------


def test_ensure_prereqs_lists_then_installs_through_macctl(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    host.brew_installed = {"librime"}
    installed = []
    log = StepLog()
    assert ensure_prereqs(settings, log, runner=host, brew=BREW, installer=lambda ops: installed.append(ops) or 0,
                          dry_run=False)
    assert installed == [["--cask", "squirrel-app"]]
    assert log.actions == ["ok brew formula: librime", "installed brew cask: squirrel-app"]
    assert [call[1:] for call in host.calls] == [["list", "--versions", "librime"],
                                                 ["list", "--cask", "--versions", "squirrel-app"]]
    failed = StepLog()
    assert not ensure_prereqs(settings, failed, runner=host, brew=BREW, installer=lambda ops: 7, dry_run=False)
    assert failed.exit_code == 7 and failed.failures == ["`mactrl install --cask squirrel-app` exited 7"]
    unrecorded = StepLog()
    assert not ensure_prereqs(settings, unrecorded, runner=host, brew=None, installer=None, dry_run=False)
    assert unrecorded.failures == ["missing brew formula: librime; run `mactrl install librime`"]
    calls = len(host.calls)
    assert ensure_prereqs(settings, StepLog(), runner=host, brew=BREW, installer=None, dry_run=True)
    assert len(host.calls) == calls
    profile = _profile(tmp_path, settings)
    code, out, err = _macctl(profile, ["ensure-prereqs"], host, installer=lambda ops: 0)
    assert code == 0 and "installed brew cask: squirrel-app" in out


# -- LaunchAgent -----------------------------------------------------------------------------


def test_install_agent_retires_old_label_stops_pidfile_helper_and_loads(tmp_path):
    settings, host = _settings(tmp_path, anchor=True), FakeHost()
    agents = Path(settings.helper.plist_dir)
    _write(agents, {f"{RETIRED}.plist": plistlib.dumps({"Label": RETIRED, "ProgramArguments": ["/old"]}).decode()})
    host.loaded[RETIRED] = {"pid": 77, "args": ["/old"]}
    _write(Path(settings.helper.state_dir), {"helper.pid": "4242\n"})
    host.alive.add(4242)
    host.commands[4242] = "/py -m rime_rerank.rime_daemon --watch"
    log = _run("install-agent", settings, host)
    assert not log.failures, log.failures
    plist = plistlib.loads((agents / f"{LABEL}.plist").read_bytes())
    assert plist["ProgramArguments"][:6] == [settings.helper.anchor, "--", settings.helper.python, "-m",
                                             "rime_rerank.rime_daemon", "--watch"]
    assert plist["ProgramArguments"][-3:] == ["--ax-binary", settings.ax_probe, "--verbose"]
    assert (plist["RunAtLoad"], plist["KeepAlive"], plist["ProcessType"], plist["ThrottleInterval"]) == (
        True, True, "Interactive", 10)
    assert plist["StandardOutPath"] == plist["StandardErrorPath"] == str(tmp_path / "helper" / "helper.log")
    assert plist["EnvironmentVariables"]["PYTHONPATH"] == "/opt/example/libexec"
    assert CODE_DIGEST_ENV not in plist["EnvironmentVariables"]
    assert (tmp_path / "helper" / "helper-code.sha256").read_text(encoding="utf-8").strip() == helper_code_digest()
    assert plist["EnvironmentVariables"]["HOME"] == "/home/example"
    assert plist["EnvironmentVariables"]["LANG"] == "en_US.UTF-8"
    assert "/home/example/.local/bin" in plist["EnvironmentVariables"]["PATH"]
    assert not (agents / f"{RETIRED}.plist").exists() and RETIRED not in host.loaded
    assert (4242, signal.SIGTERM) in host.signals and not (tmp_path / "helper" / "helper.pid").exists()
    mutations = host.launchctl_calls()
    assert mutations.index(["enable", f"gui/{UID}/{LABEL}"]) < mutations.index(
        ["bootstrap", f"gui/{UID}", str(agents / f"{LABEL}.plist")])
    assert LABEL in host.loaded and log.actions[-1] == f"Installed and loaded LaunchAgent: {agents / f'{LABEL}.plist'}"
    first_pid = host.loaded[LABEL]["pid"]
    assert not _run("install-agent", settings, host).failures  # the explicit command always reloads
    assert ["bootout", f"gui/{UID}/{LABEL}"] in host.launchctl_calls() and host.loaded[LABEL]["pid"] != first_pid


def test_install_agent_reports_a_failed_bootstrap(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    host.bootstrap_rc = 125
    code, _, err = _macctl(_profile(tmp_path, settings), ["install-agent"], host)
    assert code == 1 and "launchctl bootstrap failed" in err


def test_uninstall_agent_unloads_and_removes_the_plist_even_if_bootout_fails(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    assert not _run("install-agent", settings, host).failures
    plist = Path(settings.helper.plist_dir) / f"{LABEL}.plist"
    log = _run("uninstall-agent", settings, host)
    assert not log.failures and not plist.exists() and LABEL not in host.loaded
    assert log.actions[-1] == f"Uninstalled LaunchAgent: {plist}"
    assert not _run("install-agent", settings, host).failures
    host.bootout_rc = 5
    log = _run("uninstall-agent", settings, host)
    assert not log.failures and not plist.exists() and any("plist removed anyway" in w for w in log.warnings)


def test_agent_mode_start_stop_restart_status(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    profile = _profile(tmp_path, settings)
    assert not _run("install-agent", settings, host).failures
    plist, target = str(Path(settings.helper.plist_dir) / f"{LABEL}.plist"), f"gui/{UID}/{LABEL}"

    def mutations_of(argv):
        before = len(host.launchctl_calls())
        result = _macctl(profile, argv, host)
        return result, host.launchctl_calls()[before:]

    (code, out, _), calls = mutations_of(["status"])
    assert code == 0 and f"pid = {host.loaded[LABEL]['pid']}" in out and calls == []
    (code, out, _), calls = mutations_of(["start"])
    assert code == 0 and calls == [["kickstart", target]]
    (code, _, _), calls = mutations_of(["restart"])
    assert code == 0 and calls == [["kickstart", "-k", target]]
    (code, _, _), calls = mutations_of(["stop"])
    assert code == 0 and calls == [["bootout", f"gui/{UID}", plist]] and LABEL not in host.loaded
    assert Path(plist).exists()
    (code, out, _), calls = mutations_of(["stop"])
    assert code == 0 and f"LaunchAgent is not loaded: {LABEL}" in out and calls == []
    (code, out, err), calls = mutations_of(["status"])
    assert code == 113 and "Could not find service" in err
    (code, _, _), calls = mutations_of(["start"])
    assert code == 0 and calls == [["enable", target], ["bootstrap", f"gui/{UID}", plist]] and LABEL in host.loaded
    _macctl(profile, ["stop"], host)
    (code, _, _), calls = mutations_of(["restart"])
    assert code == 0 and calls == [["enable", target], ["bootstrap", f"gui/{UID}", plist]]
    host.bootstrap_rc = 125
    _macctl(profile, ["stop"], host)
    code, _, err = _macctl(profile, ["start"], host)
    assert code == 125 and "bootstrap" in err


def test_anchored_restart_signals_the_anchor_child(tmp_path):
    settings, host = _settings(tmp_path, anchor=True), FakeHost()
    assert not _run("install-agent", settings, host).failures
    log = _run("restart", settings, host)
    assert not log.failures and host.launchctl_calls()[-1] == ["kill", "SIGHUP", f"gui/{UID}/{LABEL}"]
    assert log.actions == [f"restarted gui/{UID}/{LABEL} via sighup"]


def test_unmanaged_start_status_stop_restart(tmp_path):
    settings, host = _settings(tmp_path, anchor=True), FakeHost()
    profile = _profile(tmp_path, settings)
    pidfile = tmp_path / "helper" / "helper.pid"
    code, out, _ = _macctl(profile, ["start"], host)
    argv, log_path, env = host.spawned[-1]
    assert argv[:4] == [settings.helper.python, "-m", "rime_rerank.rime_daemon", "--watch"]  # no anchor
    assert log_path == tmp_path / "helper" / "helper.log"
    assert env == {"HOME": "/home/example", "PYTHONPATH": "/opt/example/libexec"}
    pid = int(pidfile.read_text())
    assert code == 0 and "Helper starting (background)." in out and f"Helper running pid={pid}" in out
    code, out, _ = _macctl(profile, ["status"], host)
    assert (code, out) == (0, f"Helper running pid={pid}\n")
    code, out, _ = _macctl(profile, ["restart"], host)
    new_pid = int(pidfile.read_text())
    assert code == 0 and (pid, signal.SIGTERM) in host.signals and new_pid != pid
    assert out.index(f"Stopping helper pid={pid}") < out.index("Stopped.") < out.index(f"Helper running pid={new_pid}")
    code, out, _ = _macctl(profile, ["stop"], host)
    assert code == 0 and out.endswith("Stopped.\n") and not pidfile.exists()
    code, out, _ = _macctl(profile, ["status"], host)
    assert (code, out) == (1, "Helper not running\n")
    assert host.launchctl_calls() == []


def test_unmanaged_failures_stale_pidfile_and_stubborn_helper(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    profile = _profile(tmp_path, settings)
    pidfile = tmp_path / "helper" / "helper.pid"
    host.child_dies = True
    code, _, err = _macctl(profile, ["start"], host)
    assert code == 1 and f"Helper failed to start; check {tmp_path / 'helper' / 'helper.log'}" in err
    assert not pidfile.exists()
    host.child_dies = False
    _write(tmp_path / "helper", {"helper.pid": "555\n"})
    host.alive.add(555)
    host.commands[555] = "/usr/bin/vim notes.txt"  # a reused PID: never signalled
    assert _macctl(profile, ["status"], host)[0] == 1
    assert _macctl(profile, ["stop"], host)[0] == 0
    assert not any(pid == 555 and sig != 0 for pid, sig in host.signals)  # only liveness probes
    _write(tmp_path / "helper", {"helper.pid": "556\n"})
    host.alive.add(556)
    host.stubborn.add(556)
    host.commands[556] = "python -m rime_rerank.rime_daemon --watch"
    code, _, err = _macctl(profile, ["stop"], host)
    assert code == 0 and (556, signal.SIGKILL) in host.signals and "sent SIGKILL" in err
    no_python = _settings(tmp_path / "np", helper=True)
    os.unlink(no_python.helper.python)
    code, _, err = _macctl(_profile(tmp_path / "np", no_python), ["start"], host)
    assert code == 1 and f"Managed Python missing: {no_python.helper.python}" in err


def test_unmanaged_status_falls_back_to_the_launchd_pid(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    host.loaded[LABEL] = {"pid": 4321, "args": ["/x"]}  # loaded, but its plist was deleted
    host.alive.add(4321)
    log = _run("status", settings, host)
    assert log.actions == ["Helper running pid=4321"] and log.exit_code is None


def test_logs_tail_lines_and_missing_file(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    profile = _profile(tmp_path, settings)
    log_file = tmp_path / "helper" / "helper.log"
    code, out, _ = _macctl(profile, ["logs"], host)
    assert (code, out) == (0, f"Helper log: {log_file}\nLog file does not exist yet.\n")
    _write(tmp_path / "helper", {"helper.log": "".join(f"line {i}\n" for i in range(100))})
    code, out, _ = _macctl(profile, ["logs"], host)
    assert code == 0 and out.splitlines()[1:] == [f"line {i}" for i in range(20, 100)]
    code, out, _ = _macctl(profile, ["logs"], host, environ={"RIME_CONTEXT_RERANK_LOG_LINES": "3"})
    assert out.splitlines()[1:] == ["line 97", "line 98", "line 99"]
    assert _macctl(profile, ["logs"], host, environ={"RIME_CONTEXT_RERANK_LOG_LINES": "x"})[0] == 2
    assert host.calls == []


def test_helper_commands_need_a_helper_section(tmp_path):
    settings, host = _settings(tmp_path, helper=False), FakeHost()
    for command in ("start", "stop", "restart", "status", "logs", "install-agent", "uninstall-agent"):
        code, _, err = _macctl(_profile(tmp_path, settings), [command], host)
        assert code == 1 and "declare no helper section" in err
    assert host.calls == []


# -- bootstrap and update --------------------------------------------------------------------


def _steps(host: FakeHost) -> list[str]:
    names = []
    for call in host.calls:
        name = Path(call[0]).name
        label = {"brew": "brew", "pgrep": "pgrep", "python": "python-check", "rime_deployer": "deploy",
                 "Squirrel": "reload"}.get(name)
        if name == "launchctl" and call[1] == "bootstrap":
            label = "agent"
        if label and (not names or names[-1] != label):
            names.append(label)
    return names


def test_bootstrap_runs_legacy_steps_in_order_and_stops_at_first_failure(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    log = _run("bootstrap", settings, host)
    assert not log.failures, log.failures
    assert _steps(host) == ["brew", "pgrep", "python-check", "deploy", "reload", "agent"]
    assert (Path(settings.rime_dir) / "lua" / "x.lua").read_text() == "x"
    assert any(w.startswith("doctor: ") for w in log.warnings)  # doctor reports but never fails bootstrap
    host = FakeHost()
    host.python_ok = False
    log = _run("bootstrap", settings, host)
    assert _steps(host) == ["brew", "pgrep", "python-check"]
    assert "cannot import rime_rerank.rime_daemon" in log.failures[0]


def test_bootstrap_composes_a_missing_source_tree_first(tmp_path, monkeypatch):
    settings, host = _settings(tmp_path), FakeHost()
    source = Path(settings.source_dir)
    for path in sorted(source.rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    source.rmdir()
    composed = []

    def fake_update_sources(self, log, *, dry_run, fetch_framework=True, fetch_dictionaries=True):
        composed.append(dry_run)
        _source(source)

    monkeypatch.setattr(RimeAssets, "update_sources", fake_update_sources)
    log = _run("bootstrap", settings, host)
    assert not log.failures and composed == [False] and "deploy" in _steps(host)
    composed.clear()
    _run("bootstrap", settings, FakeHost())
    assert composed == []  # an existing tree is deployed as is (legacy bootstrap fetched no sources)


def test_update_adds_prereqs_helper_check_and_agent_reload(tmp_path, monkeypatch):
    settings, host = _settings(tmp_path), FakeHost()
    fetched = []
    monkeypatch.setattr(RimeAssets, "update_sources", lambda self, log, **kw: fetched.append(kw))
    log = _run("update", settings, host)
    assert not log.failures, log.failures
    assert fetched == [{"dry_run": False}]
    assert _steps(host) == ["brew", "python-check", "deploy", "reload", "agent"]
    assert any(a.startswith("ok helper running") or a == "helper not running" for a in log.actions)  # smoke doctor
    host = FakeHost()
    host.python_ok = False
    log = _run("update", settings, host)
    assert "agent" not in _steps(host) and "deploy" in _steps(host)
    assert any("interpreter check failed" in a for a in log.actions)


def test_update_rime_ice_and_update_dicts_select_the_archives(tmp_path, monkeypatch):
    settings, host = _settings(tmp_path), FakeHost()
    seen = []
    monkeypatch.setattr(RimeAssets, "update_sources", lambda self, log, **kw: seen.append(kw))
    for command in ("update-rime-ice", "update-assets", "update-dicts"):
        assert not _run(command, settings, host).failures
    assert [kw["fetch_framework"] for kw in seen] == [True, True, False]
    assert host.calls == []


def test_dry_runs_change_nothing(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    before = _tree(tmp_path)
    for command in ("bootstrap", "update", "install-agent", "uninstall-agent", "ensure-prereqs"):
        log = _run(command, settings, host, dry_run=True)
        assert not log.failures, (command, log.failures)
    for command in ("start", "stop", "restart"):
        assert not _run(command, settings, host, dry_run=True).failures
    assert _tree(tmp_path) == before and host.launchctl_calls() == [] and host.spawned == [] and host.signals == []
    assert not any(Path(call[0]).name in ("rime_deployer", "Squirrel") or call[0] == BREW for call in host.calls)


def test_json_output_carries_the_phase_result(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    code, out, _ = _macctl(_profile(tmp_path, settings), ["status", "--json"], host)
    assert code == 1 and json.loads(out) == {"status": "failed", "message": "", "actions": ["Helper not running"],
                                             "warnings": [], "exit_code": 1}


def test_rime_standalone_cli_wrapper_manifest_config_and_brew_installer(tmp_path):
    import yaml
    from rime_rerank import rime_commands, rime_phase

    out, err = io.StringIO(), io.StringIO()
    assert rime_commands.main(["--wrapper-manifest"], out=out, err=err) == 0
    manifest = json.loads(out.getvalue())
    assert manifest == rime_commands.wrapper_manifest()
    assert manifest["schema_version"] == 1
    assert manifest["name"] == "rime"

    # Standalone --config <rime.yaml> works without any profile object
    settings = _settings(tmp_path)
    cfg = tmp_path / "rime.yaml"
    cfg.write_text(yaml.safe_dump(settings.model_dump(mode="json")), encoding="utf-8")
    host = FakeHost()
    out, err = io.StringIO(), io.StringIO()
    code = rime_commands.main(
        ["--config", str(cfg), "doctor", "--json"],
        runner=host,
        brew=lambda: BREW,
        out=out,
        err=err,
    )
    assert code == 0
    payload = json.loads(out.getvalue())
    assert payload["exit_code"] == 0 and payload["status"] == "ok"

    # profile_installer invokes brew install directly without mpcli
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        return _result(argv, code=0)

    inst = rime_phase.profile_installer(None, fake_run, brew="/opt/homebrew/bin/brew", mactrl="")
    assert inst is not None and inst(["--cask", "squirrel-app"]) == 0
    assert calls == [["/opt/homebrew/bin/brew", "install", "--cask", "squirrel-app"]]

    # profile_installer prefers mactrl install when mactrl is on PATH and MACTRL_PROFILE is set
    calls.clear()
    inst_mactrl = rime_phase.profile_installer(None, fake_run, brew="/opt/homebrew/bin/brew", mactrl="/opt/homebrew/bin/mactrl")
    assert inst_mactrl is not None and inst_mactrl(["--cask", "squirrel-app"]) == 0
    assert calls == [["/opt/homebrew/bin/mactrl", "install", "--cask", "squirrel-app"]]


def test_rime_profile_installer_prefers_mactrl_on_path_with_profile_env(tmp_path, monkeypatch):
    from rime_rerank import rime_phase

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_mactrl = bin_dir / "mactrl"
    fake_mactrl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_mactrl.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        return _result(argv, code=0)

    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    inst_no_env = rime_phase.profile_installer(None, fake_run, brew="/opt/homebrew/bin/brew")
    assert inst_no_env is not None and inst_no_env(["librime"]) == 0
    assert calls == [["/opt/homebrew/bin/brew", "install", "librime"]]

    calls.clear()
    monkeypatch.setenv("MACTRL_PROFILE", str(tmp_path / "workstation.yaml"))
    inst_with_env = rime_phase.profile_installer(None, fake_run, brew="/opt/homebrew/bin/brew")
    assert inst_with_env is not None and inst_with_env(["librime"]) == 0
    assert calls == [[str(fake_mactrl), "install", "librime"]]


# -- declarations ----------------------------------------------------------------------------


def test_service_spec_without_anchor_and_with_environment():
    spec = rerank_service_spec(label=LABEL, anchor=None, python="/py", input_path="/i", output_path="/o",
                               backend="deterministic", gateway_url="http://127.0.0.1:1", log_path="/l",
                               throttle_interval=10, environment={"PYTHONPATH": "/lib"})
    assert spec.program_arguments[:4] == ["/py", "-m", "rime_rerank.rime_daemon", "--watch"]
    assert spec.process_type == "Interactive"
    assert spec.throttle_interval == 10
    assert spec.environment_variables["PYTHONPATH"] == "/lib"
    assert {"HOME", "LANG", "PATH"} <= set(spec.environment_variables)


def test_build_probe_and_install_agent_migrate_legacy_ax_probe_when_missing(tmp_path, monkeypatch):
    home = tmp_path / "home"
    legacy_probe = home / "Library" / "Application Support" / "com.example.rime-context-rerank" / "bin" / "context-probe"
    legacy_probe.parent.mkdir(parents=True)
    legacy_probe.write_text("#!/bin/sh\necho legacy\n", encoding="utf-8")
    legacy_probe.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MACTRL_STATE_DIR", raising=False)

    target_probe = tmp_path / "mactrl-rime" / "bin" / "context-probe"
    settings = _settings(tmp_path, ax_probe=str(target_probe))
    host = FakeHost()

    # build-ax-probe falls back to migrating legacy context-probe when swiftc fails.
    def failing_swiftc(argv, timeout=None, env=None, **_):
        if argv[0] == "xcrun":
            return _result(argv, code=1, stderr=b"swiftc unavailable")
        return host(argv, timeout=timeout, env=env)

    log = _run("build-ax-probe", settings, host, runner=failing_swiftc)
    assert not log.failures
    assert target_probe.is_file() and os.access(target_probe, os.X_OK)
    assert target_probe.read_text(encoding="utf-8") == "#!/bin/sh\necho legacy\n"

    # install-agent also migrates legacy context-probe if missing before loading the agent.
    target_probe.unlink()
    log2 = _run("install-agent", settings, host, environ={"HOME": str(home)})
    assert not log2.failures
    assert target_probe.is_file() and os.access(target_probe, os.X_OK)


def test_settings_loader_resolves_helper_paths(tmp_path):
    home = tmp_path / "home"
    config = tmp_path / "cfg" / "rime.yaml"
    config.parent.mkdir()
    base = ("asset_root: /var/empty/a\nsource_dir: /var/empty/s\n"
            "framework: {url: 'https://x.example/a.zip', cache_name: a.zip, vendor: a, allowlist: ['*']}\n"
            "deploy: {managed_dirs: [lua], managed_files: ['*.yaml']}\n")
    config.write_text(base + "helper: {python: ~/py/bin/python, state_dir: state, anchor: /opt/anchor}\n",
                      encoding="utf-8")
    loaded = load_rime_settings(config, home=home)
    assert loaded.helper.python == os.path.expanduser("~/py/bin/python")
    assert loaded.helper.state_dir == str(tmp_path / "cfg" / "state")
    assert loaded.helper.plist_dir == os.path.expanduser("~/Library/LaunchAgents")
    assert (loaded.brew_formulae, loaded.brew_casks) == (["librime"], ["squirrel-app"])
    # The snapshot loader redacts validator messages down to the failing field.
    for bad, message in (("helper: {python: bin/python}", "absolute"),
                         (f"helper: {{python: /p, label: {LABEL}, retired_labels: [{LABEL}]}}", "helper"),
                         ("helper: {python: /p, label: 'bad label'}", "helper")):
        config.write_text(base + bad + "\n", encoding="utf-8")
        with pytest.raises(Exception, match=message):
            load_rime_settings(config, home=home)
    with pytest.raises(ValueError, match="retired"):
        HelperSettings(python="/p", label=LABEL, retired_labels=[LABEL])
    with pytest.raises(ValueError, match="label"):
        HelperSettings(python="/p", label="bad label")
    assert HelperSettings(python="/p").state_dir == "~/Library/Application Support/mactrl/rime/helper"


def test_rime_dir_may_sit_inside_asset_root_outside_its_subdirectories(tmp_path):
    settings = _settings(tmp_path)
    data = settings.model_dump()
    ok = RimeSettings.model_validate({**data, "asset_root": "/x", "rime_dir": "/x/Rime", "source_dir": "/s"})
    assert ok.rime_dir == "/x/Rime"
    for rime_dir in ("/x/cache/Rime", "/x/vendor", "/x/.lock", "/x"):
        with pytest.raises(Exception, match="overlap"):
            RimeSettings.model_validate({**data, "asset_root": "/x", "rime_dir": rime_dir, "source_dir": "/s"})
    with pytest.raises(Exception, match="overlap"):
        RimeSettings.model_validate({**data, "asset_root": "/x/Rime/a", "rime_dir": "/x/Rime", "source_dir": "/s"})


def test_spawn_detached_appends_child_output_to_the_log(tmp_path, monkeypatch):
    monkeypatch.undo()  # this one test starts a real, harmless child in the temp directory
    log_path = tmp_path / "state" / "helper.log"
    log_path.parent.mkdir()
    log_path.write_text("earlier\n")
    child = spawn_detached(["/bin/sh", "-c", "echo started; echo oops >&2"], log_path, {"PATH": "/bin:/usr/bin"})
    assert child.wait(timeout=10) == 0
    assert log_path.read_text() == "earlier\nstarted\noops\n"


def test_config_private_declares_the_helper_and_retires_the_legacy_agent():
    legacy_root, declared = os.environ.get("MP_PARITY_LEGACY_ROOT"), os.environ.get("MP_RIME_SETTINGS")
    if not (legacy_root and declared):
        pytest.skip("MP_PARITY_LEGACY_ROOT and MP_RIME_SETTINGS are not both set.")
    script = (Path(legacy_root) / "input-method" / "squirrel" / "context-pinyinctl.sh").read_text(encoding="utf-8")
    settings = load_rime_settings(Path(declared))
    legacy_label = re.search(r'LAUNCH_LABEL="([^"]+)"', script).group(1)
    assert settings.helper is not None and legacy_label in settings.helper.retired_labels
    assert re.search(r"^\s*doctor\)$", script, re.MULTILINE)
    legacy_commands = set(re.findall(r"^  ([a-z-]+(?:\|[a-z-]+)*)\)$", script, re.MULTILINE))
    names = {name for group in legacy_commands for name in group.split("|")}
    help_words = {"help", "-h", "--help"}
    assert help_words <= names and all(parse_argv([word]).command == "help" for word in help_words)
    assert names - help_words <= set(COMMANDS), names - help_words - set(COMMANDS)
    spec = RimeHelper(settings).service_spec()
    assert spec.throttle_interval == int(re.search(r"<key>ThrottleInterval</key>\s*<integer>(\d+)", script).group(1))


# -- coordinator G7/G8 items -----------------------------------------------------------------


def test_a_no_change_update_reports_ok_and_reloads_nothing(tmp_path, monkeypatch):
    settings, host = _settings(tmp_path), FakeHost()
    monkeypatch.setattr(RimeAssets, "update_sources", lambda self, log, **kw: None)
    first = _run("update", settings, host)
    assert phase_result(first, dry_run=False)["status"] == "changed"
    pid = host.loaded[LABEL]["pid"]
    before = len(host.launchctl_calls())
    second = _run("update", settings, host)
    assert phase_result(second, dry_run=False)["status"] == "ok", [a for a in second.actions]
    assert host.launchctl_calls()[before:] == [] and host.loaded[LABEL]["pid"] == pid
    assert f"LaunchAgent current: {Path(settings.helper.plist_dir) / f'{LABEL}.plist'}" in second.actions
    assert "Rime prebuild unchanged (rotated; build.previous kept)" in second.actions
    assert (Path(settings.rime_dir) / "build.previous" / "default.prism.bin").is_file()  # legacy rotation kept


def test_update_reloads_the_agent_when_helper_code_or_load_state_changes(tmp_path, monkeypatch):
    settings, host = _settings(tmp_path), FakeHost()
    monkeypatch.setattr(RimeAssets, "update_sources", lambda self, log, **kw: None)
    _run("update", settings, host)
    monkeypatch.setattr("rime_rerank.rime_helper.helper_code_digest", lambda: "0" * 16)  # a package upgrade
    pid = host.loaded[LABEL]["pid"]
    log = _run("update", settings, host)
    assert host.loaded[LABEL]["pid"] != pid and phase_result(log, dry_run=False)["status"] == "changed"
    host.loaded.pop(LABEL)  # someone booted it out
    _run("update", settings, host)
    assert LABEL in host.loaded


def test_changed_build_is_reported_and_rotated_like_legacy(tmp_path):
    from rime_rerank.rime_deploy import RimeDeployer

    settings, host = _settings(tmp_path), FakeHost()
    deployer = RimeDeployer(settings, runner=host, signal_fn=host.kill, uid=UID)
    _write(Path(settings.rime_dir) / "build", {"default.prism.bin": "older build"})
    log = StepLog()
    deployer.sync(log, dry_run=False)
    assert "Rime prebuild installed (build.previous kept)" in log.actions and log.changed
    assert (Path(settings.rime_dir) / "build.previous" / "default.prism.bin").read_text() == "older build"


def test_smoke_constructs_the_declared_generative_backend(tmp_path):
    host = FakeHost()
    for backend in ("gen:custom-route", "deterministic"):
        settings = _settings(tmp_path / backend.replace(":", "_"), helper=True)
        settings = settings.model_copy(update={"helper": settings.helper.model_copy(update={"backend": backend})})
        log = _run("smoke", settings, host)
        assert not log.failures and "smoke: helper backends construct, score, and clean" in log.actions
        assert any(a.startswith("ok helper Python") for a in log.actions)  # the helper doctor ran
    bad = _settings(tmp_path / "bad")
    bad = bad.model_copy(update={"helper": bad.helper.model_copy(update={"gateway_url": "http://10.0.0.1:9"})})
    assert any("does not construct" in f for f in _run("smoke", bad, host).failures)
    missing_probe = _settings(tmp_path / "np")
    os.unlink(missing_probe.ax_probe)
    assert any(f.startswith("missing ax probe") for f in _run("smoke", missing_probe, host).failures)


def test_check_squirrel_patch_clones_into_scratch_and_patches(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    scratch = Path(settings.asset_root) / "staging" / "squirrel-patch-check"
    _write(scratch, {"stale": "previous run"})
    log = _run("check-squirrel-patch", settings, host)
    assert not log.failures, log.failures
    clone, patch = [call for call in host.calls if Path(call[0]).name in ("git", "patch")]
    assert clone[:4] == ["git", "clone", "--depth", "1"] and clone[-1] == str(scratch)
    assert patch[:4] == ["patch", "-d", str(scratch), "-p1"] and patch[-1].endswith(".swift.patch")
    assert not (scratch / "stale").exists() and log.actions[0] == f"Patch applied cleanly at: {scratch}"
    busy = tmp_path / "busy"
    _write(busy, {"keep": "user data"})
    log = _run("check-squirrel-patch", settings, FakeHost(), environ={"SQUIRREL_PATCH_WORKDIR": str(busy)})
    assert any("absent or an empty directory" in f for f in log.failures) and (busy / "keep").exists()
    dry = FakeHost()
    assert not _run("check-squirrel-patch", settings, dry, dry_run=True).failures and dry.calls == []


def test_d34_rime_helper_plist_matches_plugin_manifest_byte_for_byte(tmp_path, monkeypatch):
    """D-34: #44 rime (RimeHelper.service_spec) and #46 services (mactrl-plugin.yaml) render byte-identical plists."""
    import yaml
    from mpcore.launchd import render_plist_bytes
    from mpcore.plugin_manifest import load_service_profile_yaml

    fake_home = tmp_path / "home"
    state_dir = fake_home / "state"
    cache_dir = fake_home / "cache"
    profiles_dir = tmp_path / "cfg" / "profiles"
    host_dir = tmp_path / "cfg" / "host"
    profiles_dir.mkdir(parents=True)
    host_dir.mkdir(parents=True)
    anchor_exe = fake_home / "Applications" / "Workspace Host.app" / "Contents" / "MacOS" / "workspace-host"
    _executable(anchor_exe)
    python_exe = fake_home / ".local" / "bin" / "python3"
    _executable(python_exe)

    (host_dir / "host.yaml").write_text(
        yaml.safe_dump({
            "anchor": {"app_path": "{home}/Applications/Workspace Host.app", "executable_name": "workspace-host"},
        }),
        encoding="utf-8",
    )
    pkg_dir = Path(__file__).resolve().parents[1]
    profile_path = profiles_dir / "workstation.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(cache_dir),
            "machine": {"host_dir": "../host"},
            "enabled_modules": ["rime"],
            "plugins": [{"source": f"path:{pkg_dir}"}],
            "services": [],
        }),
        encoding="utf-8",
    )
    env = {
        "HOME": str(fake_home),
        "MACTRL_STATE_DIR": str(state_dir),
        "MACTRL_CACHE_DIR": str(cache_dir),
        "MACTRL_CONFIG_DIR": str(profiles_dir),
        "MACTRL_BREW_PREFIX": "/opt/homebrew",
    }
    merged = load_service_profile_yaml(profile_path, env=env)
    assert merged is not None
    manifest_spec = next(s for s in merged.services if s.label == "org.macos-platform.rime-rerank")
    # Strip MACTRL_SOURCE_DIR if injected by dev-checkout auto-discovery so comparison mirrors
    # mpcli build_adapters() (which injects profile_env = STATE/CACHE/CONFIG).
    manifest_env = {k: v for k, v in manifest_spec.environment_variables.items() if k != "MACTRL_SOURCE_DIR"}
    manifest_spec = manifest_spec.model_copy(update={"environment_variables": manifest_env})

    rime_settings = _settings(
        tmp_path,
        helper=False,
        ax_probe=str(state_dir / "rime" / "bin" / "context-probe"),
    ).model_copy(update={
        "helper": HelperSettings(
            label="org.macos-platform.rime-rerank",
            retired_labels=[RETIRED],
            plist_dir=str(fake_home / "Library" / "LaunchAgents"),
            state_dir=str(state_dir / "rime" / "helper"),
            python=str(python_exe),
            anchor=str(anchor_exe),
            backend="gen:im-model",
            verbose=True,
            throttle_interval=10,
            environment={},
        ),
    })
    helper_spec = RimeHelper(rime_settings, uid=UID, environ=env).service_spec()
    assert render_plist_bytes(helper_spec) == render_plist_bytes(manifest_spec)


def test_cutover_runbook_retires_the_legacy_agent_without_running_anything(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    code, out, _ = _macctl(_profile(tmp_path, settings), ["cutover-runbook"], host)
    agents = Path(settings.helper.plist_dir)
    assert code == 0 and host.calls == []
    assert f"/bin/launchctl bootout gui/{UID}/{RETIRED} ||" in out
    assert f"while /bin/launchctl print gui/{UID}/{RETIRED} >/dev/null 2>&1; do sleep 0.5; done" in out
    assert f"/bin/rm -f {agents / f'{RETIRED}.plist'}" in out
    assert out.index("pgrep -fl") < out.index("mactrl rime install-agent")


def test_dry_run_rendering_marks_plans_but_not_reads(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    profile = _profile(tmp_path, settings)
    code, out, _ = _macctl(profile, ["status", "--dry-run"], host)
    assert code == 0 and out.startswith("would check ") and host.calls == []
    code, out, _ = _macctl(profile, ["logs", "--dry-run"], host)
    assert code == 0 and out.startswith("Helper log: ")
    code, out, _ = _macctl(profile, ["install-agent", "--dry-run"], host)
    assert code == 0 and all(line.startswith("would ") for line in out.splitlines())
    assert host.launchctl_calls() == []


def test_background_start_ignores_inherited_daemon_env(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    helper = RimeHelper(settings, runner=host, signal_fn=host.kill, sleep=lambda _: None, spawn=host.spawn, uid=UID,
                        environ={"HOME": "/home/example", "RIME_CONTEXT_RERANK_AX_TIMEOUT_MS": "abc"})
    assert helper.environment() == {"HOME": "/home/example", "PYTHONPATH": "/opt/example/libexec"}
