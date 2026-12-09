"""Deploy plan parity with the legacy rsync, build rotation and rollback, Squirrel healing, doctor, phase."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import time
from types import SimpleNamespace

import httpx
import pytest

from mpcore.process import ProcessResult, run_argv
from rime_rerank import rime
from rime_rerank.rime_assets import StepLog
from rime_rerank.rime_config import DeployRules, RimeSettings
from rime_rerank.rime_deploy import RimeDeployer, apply_deploy, doctor, is_managed, plan_deploy, rollback_build
from rime_rerank.rime_phase import phase_result, run_rime_command

RULES = DeployRules(managed_dirs=["cn_dicts", "en_dicts", "opencc", "dicts", "lua"],
                    managed_files=["*.yaml", "*.lua", "LICENSE"], preserve=["installation.yaml", "user.yaml"])
LEGACY_RSYNC_FILTER = [
    "--include=/cn_dicts/", "--include=/cn_dicts/**", "--include=/en_dicts/", "--include=/en_dicts/**",
    "--include=/opencc/", "--include=/opencc/**", "--include=/dicts/", "--include=/dicts/**",
    "--include=/lua/", "--include=/lua/**", "--exclude=/installation.yaml", "--exclude=/user.yaml",
    "--include=/*.yaml", "--include=/*.lua", "--include=/LICENSE", "--exclude=*",
]


def _write(root: Path, files: dict[str, str], mtime: float | None = None) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if mtime is not None:
            os.utime(path, (mtime, mtime))


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _dirs(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_dir()}


def _fixture(tmp_path: Path) -> tuple[Path, Path]:
    source, dest = tmp_path / "source", tmp_path / "Rime"
    _write(source, {
        "context_pinyin.schema.yaml": "schema v2", "default.custom.yaml": "same", "rime.lua": "lua",
        "LICENSE": "gpl", "LICENSE.rime-frost": "not deployed", "user.yaml": "repo copy must not win",
        "notes.txt": "not deployed", "cn_dicts/base.dict.yaml": "frost", "cn_dicts/new.dict.yaml": "new",
        "lua/generative_processor.lua": "gen", "dicts/context_terms.dict.yaml": "terms",
        "opencc/emoji.json": "{}", "en_dicts/en.dict.yaml": "en",
    }, mtime=1_780_000_000)
    _write(dest, {
        "default.custom.yaml": "same", "context_pinyin.schema.yaml": "schema v1 (older)",
        "rime.lua": "LUA",  # same size and mtime as the source copy: the rsync quick check skips it
        "stale.custom.yaml": "managed and absent from source", "installation.yaml": "rime state",
        "user.yaml": "rime state", "demo.gram": "grammar", "build/context_pinyin.prism.bin": "build",
        "cn_dicts/base.dict.yaml": "ice", "cn_dicts/old.dict.yaml": "removed upstream",
        "lua/old/nested.lua": "stale dir", "rime_ice.userdb/LOCK": "", "sync/x": "user sync",
    }, mtime=1_780_000_000)
    os.utime(dest / "default.custom.yaml", (1_780_000_000, 1_780_000_000))
    (dest / "opencc").write_text("a file where source has a directory", encoding="utf-8")
    return source, dest


def test_managed_predicate_mirrors_the_rsync_filter():
    assert is_managed("lua/x/y.lua", RULES) and is_managed("custom.yaml", RULES) and is_managed("LICENSE", RULES)
    for path in ("user.yaml", "installation.yaml", "LICENSE.rime-frost", "build/x", "demo.gram", "a/b.yaml"):
        assert not is_managed(path, RULES)


def test_plan_lists_exact_legacy_changes(tmp_path):
    source, dest = _fixture(tmp_path)
    plan = plan_deploy(source, dest, RULES)
    assert plan.copies == ("LICENSE", "cn_dicts/base.dict.yaml", "cn_dicts/new.dict.yaml",
                           "context_pinyin.schema.yaml", "dicts/context_terms.dict.yaml", "en_dicts/en.dict.yaml",
                           "lua/generative_processor.lua", "opencc/emoji.json")
    assert set(plan.deletes) == {"cn_dicts/old.dict.yaml", "lua/old", "stale.custom.yaml", "opencc"}
    assert plan.mkdirs == ("dicts", "en_dicts", "opencc")
    before = _tree(dest)
    apply_deploy(plan, source, dest)
    after = _tree(dest)
    for kept in ("installation.yaml", "user.yaml", "demo.gram", "build/context_pinyin.prism.bin",
                 "rime_ice.userdb/LOCK", "sync/x"):
        assert after[kept] == before[kept]
    assert "LICENSE.rime-frost" not in after and "notes.txt" not in after
    assert plan_deploy(source, dest, RULES).empty


def test_deploy_matches_the_legacy_rsync_result(tmp_path):
    rsync = shutil.which("rsync")
    if rsync is None:
        pytest.skip("rsync is not installed.")
    source, dest = _fixture(tmp_path)
    oracle = tmp_path / "oracle"
    shutil.copytree(dest, oracle, symlinks=True)
    result = run_argv([rsync, "-a", "--delete", *LEGACY_RSYNC_FILTER, f"{source}/", f"{oracle}/"], timeout=60)
    assert result.returncode == 0, result.stderr
    apply_deploy(plan_deploy(source, dest, RULES), source, dest)
    assert _tree(dest) == _tree(oracle)
    assert _dirs(dest) == _dirs(oracle)
    for rel in _tree(dest):
        assert int((dest / rel).stat().st_mtime) == int((oracle / rel).stat().st_mtime)


def _result(argv, code=0, stdout=b"", timed_out=False):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=b"", timed_out=timed_out,
                         duration_ms=0)


class FakeHost:
    """Records argv; answers pgrep/ps/open/deployer/Squirrel calls from a mutable process table."""

    def __init__(self, deploy_ok: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.processes: dict[str, list[int]] = {"Squirrel": [], "imklaunchagent": []}
        self.imk_started = "Sat Dec  5 01:00:00 2026"
        self.deploy_ok = deploy_ok
        self.signals: list[tuple[int, int]] = []
        self.on_reload = None

    def __call__(self, argv, timeout=None, **_):
        self.calls.append(list(argv))
        name = Path(argv[0]).name
        if name == "pgrep":
            pids = self.processes.get(argv[-1], [])
            return _result(argv, 0 if pids else 1, "".join(f"{pid}\n" for pid in pids).encode())
        if name == "ps":
            return _result(argv, 0, f"{self.imk_started}\n".encode())
        if name == "rime_deployer":
            if self.deploy_ok:
                Path(argv[-1], "default.prism.bin").write_text("fresh build")
            return _result(argv, 0 if self.deploy_ok else 134)
        if name == "Squirrel" and argv[1] == "--reload" and self.on_reload:
            self.on_reload()
        if name == "Squirrel" and argv[1] == "--quit":
            self.processes["Squirrel"] = []
        if name == "open":
            self.processes["Squirrel"] = [4242]
        return _result(argv)

    def kill(self, pid, sig):
        self.signals.append((pid, sig))


def _settings(tmp_path: Path, **overrides) -> RimeSettings:
    app = tmp_path / "Squirrel.app"
    (app / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
    (app / "Contents" / "MacOS" / "Squirrel").write_text("#!/bin/sh\n")
    (app / "Contents" / "MacOS" / "Squirrel").chmod(0o755)
    deployer = tmp_path / "bin" / "rime_deployer"
    deployer.parent.mkdir(exist_ok=True)
    deployer.write_text("#!/bin/sh\n")
    deployer.chmod(0o755)
    source = tmp_path / "state" / "source"
    _write(source, {"context_pinyin.schema.yaml": "dictionary: rime_ice\nlua_translator@generative_translator\n",
                    "default.custom.yaml": "patch:\n  menu/page_size: 20\n",
                    "context_pinyin.custom.yaml": "Shift_L: noop\nShift_R: noop\n", "lua/x.lua": "x"})
    data = {
        "rime_dir": str(tmp_path / "Rime"), "asset_root": str(tmp_path / "assets"), "source_dir": str(source),
        "squirrel_app": str(app), "rime_deployer": str(deployer), "deploy": RULES.model_dump(),
        "framework": {"url": "https://example.invalid/a.zip", "cache_name": "a.zip", "vendor": "a",
                      "allowlist": ["*"]},
        "invariants": [{"path": "default.custom.yaml", "min_int": {"key": "menu/page_size", "minimum": 20}},
                       {"path": "context_pinyin.custom.yaml", "contains": ["Shift_L: noop", "Shift_R: noop"]}],
        **overrides,
    }
    return RimeSettings.model_validate(data)


def test_sync_installs_prebuild_before_reload_and_keeps_previous(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    host.processes["Squirrel"] = [100]
    build = Path(settings.rime_dir) / "build"
    _write(build, {"default.prism.bin": "old build"})
    seen_at_reload = []
    host.on_reload = lambda: seen_at_reload.append((build / "default.prism.bin").read_text())
    _write(Path(settings.rime_dir) / "build.staging.99999", {"partial": "killed run"})
    log = StepLog()
    RimeDeployer(settings, runner=host, signal_fn=host.kill, uid=501).sync(log, dry_run=False)
    assert not log.failures and not log.warnings
    assert seen_at_reload == ["fresh build"]
    assert (Path(settings.rime_dir) / "build.previous" / "default.prism.bin").read_text() == "old build"
    assert (Path(settings.rime_dir) / "lua" / "x.lua").read_text() == "x"
    assert not list(Path(settings.rime_dir).glob("build.staging.*"))
    deployer_call = next(call for call in host.calls if call[0].endswith("rime_deployer"))
    assert deployer_call[1:3] == ["--build", settings.rime_dir]
    assert deployer_call[3].endswith("Squirrel.app/Contents/SharedSupport")
    assert host.signals == []  # agent started after install; nothing restarted


def test_failed_prebuild_warns_and_keeps_existing_build(tmp_path):
    settings, host = _settings(tmp_path), FakeHost(deploy_ok=False)
    host.processes["Squirrel"] = [100]
    _write(Path(settings.rime_dir) / "build", {"default.prism.bin": "old build"})
    log = StepLog()
    RimeDeployer(settings, runner=host, signal_fn=host.kill, uid=501).sync(log, dry_run=False)
    assert not log.failures and any("rime_deployer --build failed (exit 134" in w for w in log.warnings)
    assert (Path(settings.rime_dir) / "build" / "default.prism.bin").read_text() == "old build"
    assert not (Path(settings.rime_dir) / "build.previous").exists()
    assert not list(Path(settings.rime_dir).glob("build.staging.*"))
    assert any(call[-1] == "--reload" for call in host.calls)


def test_sync_refuses_invariant_failures_and_missing_squirrel(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    (Path(settings.source_dir) / "default.custom.yaml").write_text("patch:\n  menu/page_size: 9\n")
    with pytest.raises(RuntimeError, match="page_size"):
        RimeDeployer(settings, runner=host).sync(StepLog(), dry_run=False)
    assert host.calls == [] and not Path(settings.rime_dir).exists()
    settings = _settings(tmp_path, squirrel_app=str(tmp_path / "Missing.app"))
    (Path(settings.source_dir) / "default.custom.yaml").write_text("patch:\n  menu/page_size: 20\n")
    with pytest.raises(RuntimeError, match="Squirrel.app not found"):
        RimeDeployer(settings, runner=host).sync(StepLog(), dry_run=False)


def test_old_imk_agent_is_restarted_and_squirrel_started(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    host.processes = {"Squirrel": [100], "imklaunchagent": [77]}
    installed = time.mktime(time.strptime("Sat Dec  5 02:00:00 2026", "%a %b %d %H:%M:%S %Y"))
    os.utime(settings.squirrel_app, (installed, installed))
    log = StepLog()
    RimeDeployer(settings, runner=host, signal_fn=host.kill, sleep=lambda _: None, uid=501).ensure_running(log)
    assert host.signals == [(77, signal.SIGTERM)]
    assert [call[1] for call in host.calls if call[0].endswith("/Squirrel")] == ["--quit"]
    assert ["open", "-g", "-a", settings.squirrel_app] in host.calls
    assert all(call[:4] == ["pgrep", "-x", "-U", "501"] for call in host.calls if call[0] == "pgrep")


def test_newer_imk_agent_is_left_alone(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    host.processes = {"Squirrel": [100], "imklaunchagent": [77]}
    installed = time.mktime(time.strptime("Sat Dec  5 00:00:00 2026", "%a %b %d %H:%M:%S %Y"))
    os.utime(settings.squirrel_app, (installed, installed))
    RimeDeployer(settings, runner=host, signal_fn=host.kill, uid=501).ensure_running(StepLog())
    assert host.signals == [] and not any(call[0] == "open" for call in host.calls)


def test_restart_input_method_signals_only_listed_pids(tmp_path):
    settings, host = _settings(tmp_path, restart_input_method=True, ensure_squirrel_running=False), FakeHost()
    host.processes = {"Squirrel": [100], "TextInputMenuAgent": [200], "TextInputSwitcher": []}
    RimeDeployer(settings, runner=host, signal_fn=host.kill, uid=501).sync(StepLog(), dry_run=False)
    assert host.signals == [(100, signal.SIGTERM), (200, signal.SIGTERM)]


def test_rollback_swaps_build_and_previous(tmp_path):
    rime_dir = tmp_path / "Rime"
    log = StepLog()
    rollback_build(rime_dir, log, dry_run=False)
    assert log.actions == [f"no previous Rime build: {rime_dir / 'build.previous'}"]
    _write(rime_dir, {"build/a": "current", "build.previous/a": "previous"})
    rollback_build(rime_dir, StepLog(), dry_run=True)
    assert (rime_dir / "build" / "a").read_text() == "current"
    rollback_build(rime_dir, StepLog(), dry_run=False)
    assert (rime_dir / "build" / "a").read_text() == "previous"
    assert (rime_dir / "build.previous" / "a").read_text() == "current"
    assert not (rime_dir / "build.rollback-tmp").exists()


def test_doctor_is_read_only_and_separates_failures_from_warnings(tmp_path):
    settings, host = _settings(tmp_path, ax_probe=str(tmp_path / "probe")), FakeHost()
    before = _tree(tmp_path)
    log = doctor(settings, runner=host)
    assert _tree(tmp_path) == before
    assert all(call[0] == "pgrep" for call in host.calls)
    assert any("Squirrel server not running" in w for w in log.warnings)
    assert any("AX context probe not built" in w for w in log.warnings)
    assert (not log.failures) == bool(shutil.which("xcrun"))
    (Path(settings.source_dir) / "context_pinyin.custom.yaml").unlink()
    assert "missing or unreadable: context_pinyin.custom.yaml" in doctor(settings, runner=host).failures
    missing_app = _settings(tmp_path, squirrel_app=str(tmp_path / "None.app"))
    assert any("missing Squirrel.app" in f for f in doctor(missing_app, runner=host).failures)


def test_command_dispatch_and_phase_mapping(tmp_path):
    settings, host = _settings(tmp_path), FakeHost()
    host.processes["Squirrel"] = [100]
    log = run_rime_command("sync", settings, dry_run=True, runner=host)
    assert host.calls == [] and not Path(settings.rime_dir).exists()
    assert any(action.startswith("deploy ") for action in log.actions)
    assert phase_result(log, dry_run=True)["status"] == "ok"
    log = run_rime_command("sync", settings, runner=host, signal_fn=host.kill)
    assert phase_result(log, dry_run=False)["status"] == "changed"
    with pytest.raises(ValueError, match="Unknown rime command"):
        # Never a real command here: the default runner and signal function act on the live host.
        run_rime_command("no-such-command", settings, runner=host, signal_fn=host.kill)
    failed = phase_result(StepLog(failures=["boom"]), dry_run=False)
    assert (failed["status"], failed["exit_code"], failed["message"]) == ("failed", 1, "boom")


def test_run_phase_entry_point_resolves_profile_settings(tmp_path):
    disabled = SimpleNamespace(enabled_modules=["core"], machine=SimpleNamespace(rime_settings=None))
    assert rime.run_phase(disabled, dry_run=True)["status"] == "skipped"
    missing = SimpleNamespace(enabled_modules=["rime"], machine=SimpleNamespace(rime_settings=None))
    assert rime.run_phase(missing, dry_run=True) == {
        "status": "failed", "message": "The profile declares no machine.rime_settings file.", "exit_code": 1}
    settings = _settings(tmp_path)
    config = tmp_path / "rime.json"
    config.write_text(settings.model_dump_json(), encoding="utf-8")
    profile = SimpleNamespace(enabled_modules=["rime"], machine=SimpleNamespace(rime_settings=str(config)))
    host = FakeHost()
    transport = httpx.MockTransport(lambda request: pytest.fail("dry run must not touch the network"))
    result = rime.run_phase(profile, dry_run=True, runner=host, transport=transport)
    assert result["status"] == "ok" and host.calls == []
    assert any(action.startswith("framework: fetch https://example.invalid/a.zip") for action in result["actions"])
    phases = pytest.importorskip("mpcli.phases")
    coerced = phases.coerce_result("rime", result)
    assert coerced.status == "ok" and coerced.actions == tuple(result["actions"])
