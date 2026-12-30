"""Toolchain upgrades: the newest version always takes over; only one that does not start is dropped."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re

import pytest

from mpcompute import cli, provision
from mpcompute.lean import find_lean_executable
from mpcompute.provision import sync_all_toolchains, sync_julia, sync_lean
from mpcompute.toolchains import (
    JuliaPaths,
    homebrew_version,
    lean_tag_key,
    pinned_lean_tag,
    read_julia_environment,
)
from mpcore.process import ProcessResult

GIB = 1024**3


def _done(argv, stdout: str = "", returncode: int = 0, stderr: str = "") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=returncode, stdout=stdout.encode(), stderr=stderr.encode(),
                         timed_out=False, duration_ms=0.0)


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 99\n")
    path.chmod(0o755)
    return path


# --- Julia --------------------------------------------------------------------------------------------------


class _Julia:
    """Fake juliaup and julia: `release` and `versions` are what upstream offers right now."""

    def __init__(self, tmp_path: Path) -> None:
        self.prefix = tmp_path / "brew"
        for name in ("julia", "juliaup"):
            _executable(self.prefix / "bin" / name)
        self.paths = JuliaPaths(tmp_path / "state" / "julia")
        self.env = {"PATH": "/usr/bin:/bin", "MACTRL_BREW_PREFIX": str(self.prefix), "JULIA_PROJECT": "/leak"}
        self.release = "1.13.6"
        self.versions = {"JuMP": "1.33.0", "HiGHS": "1.29.1"}
        self.broken_solver = ""
        self.package_error = ""
        self.starts = True
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []

    def __call__(self, argv, **kwargs):
        cmd = [str(part) for part in argv]
        self.calls.append(cmd)
        self.envs.append(dict(kwargs.get("env") or {}))
        tool = Path(cmd[0]).name
        if tool == "juliaup":
            return _done(cmd)
        if "+release" in cmd:
            binary = _executable(self.paths.root / "juliaup" / self.release / "bin" / "julia")
            return _done(cmd, f"{self.release}\n{binary}\n")
        project = Path(next(arg for arg in cmd if arg.startswith("--project="))[10:])
        if cmd[-1].endswith("smoke.jl"):
            if not self.starts:
                return _done(cmd, returncode=1, stderr="ERROR: cannot load JuMP")
            return _done(cmd, "noise\nSMOKE " + json.dumps({"HiGHS": self.broken_solver, "Ipopt": ""}) + "\n")
        if "Pkg.update()" in cmd[-1]:
            if self.package_error:
                return _done(cmd, returncode=1, stderr=f"ERROR: {self.package_error}\nStacktrace: ...")
            (project / "Project.toml").write_text("[deps]\n")
            (project / "Manifest.toml").write_text("".join(
                f'[[deps.{name}]]\nversion = "{version}"\n' for name, version in self.versions.items()))
        return _done(cmd)

    def sync(self, **kwargs):
        self.calls.clear()
        return sync_julia(paths=self.paths, packages=("JuMP", "HiGHS"), env=self.env, runner=self,
                          **{"free_bytes": lambda _p: 100 * GIB, **kwargs})

    @property
    def directories(self) -> list[str]:
        return [path.name for path in self.paths.environments.iterdir()]


def test_julia_first_install_then_no_change_then_upgrade(tmp_path: Path) -> None:
    julia = _Julia(tmp_path)
    assert read_julia_environment(julia.paths) is None
    first = julia.sync()
    assert first["status"] == "changed", first
    installed = read_julia_environment(julia.paths)
    assert installed is not None and installed.version == "1.13.6" and installed.packages == julia.versions
    assert os.path.realpath(julia.paths.current_bin) == os.path.realpath(installed.binary)
    assert ["config", "autoinstallchannels", "false"] in [call[1:] for call in julia.calls]
    # Nothing of the caller's Julia setup leaks in, and the managed launcher and depot are always named.
    assert all("JULIA_PROJECT" not in env and env["JULIA_DEPOT_PATH"] == f"{julia.paths.depot}:" for env in julia.envs)

    again = julia.sync()
    assert again["status"] == "ok" and "all current" in again["message"]
    assert read_julia_environment(julia.paths) == installed and julia.directories == [installed.project.name]
    assert not any(call[-1].endswith("smoke.jl") for call in julia.calls)

    julia.release, julia.versions = "1.14.0", {"JuMP": "1.34.0", "HiGHS": "1.29.1"}
    upgraded = julia.sync()
    assert upgraded["actions"] == ["Julia 1.13.6 -> 1.14.0", "JuMP 1.33.0 -> 1.34.0"]
    now = read_julia_environment(julia.paths)
    assert now is not None and (now.version, now.packages["JuMP"]) == ("1.14.0", "1.34.0")
    assert julia.directories == [now.project.name], "only the environment in use stays on disk"
    tail = [call[1:] for call in julia.calls if Path(call[0]).name == "juliaup"]
    # The runtime in use is held by its exact version before `release` moves, and let go at the very end.
    assert tail.index(["add", "1.13.6"]) < tail.index(["update", "release"]) < tail.index(["default", "release"]) < tail.index(["remove", "1.13.6"])


@pytest.mark.parametrize(("change", "reason"), [
    ({"package_error": "Unsatisfiable requirements"}, "ERROR: Unsatisfiable requirements"),
    ({"versions": {"JuMP": "1.34.0"}}, "missing after the update: HiGHS"),
    ({"starts": False}, "does not start (ERROR: cannot load JuMP"),
])
def test_julia_keeps_the_current_version_when_the_new_one_does_not_install(tmp_path: Path, change: dict, reason: str) -> None:
    julia = _Julia(tmp_path)
    julia.sync()
    before = read_julia_environment(julia.paths)
    julia.release, julia.versions = "1.14.0", {"JuMP": "1.34.0", "HiGHS": "1.30.0"}
    for name, value in change.items():
        setattr(julia, name, value)
    outcome = julia.sync()
    assert outcome["status"] == "failed" and outcome["exit_code"] == 1
    assert reason in outcome["message"] and "In use: Julia 1.13.6" in outcome["message"]
    assert read_julia_environment(julia.paths) == before
    assert before is not None and julia.directories == [before.project.name]
    assert not any(call[1:2] == ["remove"] for call in julia.calls)


def test_julia_upgrades_even_when_a_solver_breaks_or_a_package_goes_down(tmp_path: Path) -> None:
    julia = _Julia(tmp_path)
    julia.sync()
    julia.versions = {"JuMP": "1.34.0", "HiGHS": "1.9.0"}
    julia.broken_solver = "objective 3, expected 7"
    outcome = julia.sync()
    assert outcome["status"] == "changed" and outcome["warnings"] == ["HiGHS: objective 3, expected 7"]
    assert outcome["actions"] == ["HiGHS 1.29.1 -> 1.9.0", "JuMP 1.33.0 -> 1.34.0"]
    now = read_julia_environment(julia.paths)
    assert now is not None and now.packages == julia.versions


def test_julia_checks_that_must_not_touch_anything(tmp_path: Path) -> None:
    julia = _Julia(tmp_path)
    assert julia.sync(dry_run=True)["status"] == "changed" and julia.calls == []
    assert julia.sync(offline=True)["status"] == "skipped" and julia.calls == []
    assert not julia.paths.root.exists()
    full = julia.sync(free_bytes=lambda _p: GIB)
    assert full["status"] == "failed" and "4 GiB" in full["message"] and julia.calls == []
    julia.sync()
    assert julia.sync(dry_run=True)["status"] == "ok" and julia.calls == []
    julia.env["MACTRL_OFFLINE"] = "1"
    assert julia.sync()["status"] == "ok" and julia.calls == []
    (julia.prefix / "bin" / "juliaup").unlink()
    assert "juliaup is not installed" in julia.sync()["message"]


def test_julia_record_without_its_runtime_is_not_ready(tmp_path: Path) -> None:
    julia = _Julia(tmp_path)
    julia.sync()
    environment = read_julia_environment(julia.paths)
    assert environment is not None
    Path(environment.binary).unlink()
    assert read_julia_environment(julia.paths) is None


# --- Lean ---------------------------------------------------------------------------------------------------


class _Lean:
    """Fake elan, lake and lean. `outcome` is what the staged Mathlib check reports."""

    def __init__(self, tmp_path: Path, *installed: str) -> None:
        self.home = tmp_path / "home"
        self.elan_home = tmp_path / "elan"
        self.sandbox = tmp_path / "state" / "lean-sandbox"
        self.prefix = tmp_path / "brew"
        _executable(self.prefix / "bin" / "elan")
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "ELAN_HOME": str(self.elan_home),
                    "MACTRL_BREW_PREFIX": str(self.prefix), "LEAN_PATH": "/stale/mathlib"}
        self.latest: str | None = "v4.37.1"
        self.verifies = True
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        for tag in installed:
            self._toolchain(tag)

    def _toolchain(self, tag: str) -> None:
        for tool in ("lake", "lean"):
            _executable(self.elan_home / "toolchains" / f"leanprover--lean4---{tag}" / "bin" / tool)

    def _mathlib(self, sandbox: Path, tag: str) -> None:
        for path, text in ((provision._MATHLIB_OLEAN, tag), (".lake/packages/mathlib/.git/HEAD", f"rev-{tag}\n"),
                           ("lake-manifest.json", json.dumps({"packages": [{"name": "mathlib", "rev": f"rev-{tag}"}]}))):
            (sandbox / path).parent.mkdir(parents=True, exist_ok=True)
            (sandbox / path).write_text(text)

    def ready(self, tag: str) -> None:
        self._toolchain(tag)
        self._mathlib(self.sandbox, tag)
        (self.sandbox / "lean-toolchain").write_text(f"leanprover/lean4:{tag}\n")

    def __call__(self, argv, **kwargs):
        cmd = [str(part) for part in argv]
        self.calls.append(cmd)
        self.envs.append(dict(kwargs.get("env") or {}))
        tool = Path(cmd[0]).name
        if tool == "elan":
            if cmd[1:3] == ["toolchain", "install"]:
                self._toolchain(cmd[3].split(":", 1)[1])
        elif cmd[1:] == ["exe", "cache", "get"]:
            cache_dir = Path((kwargs.get("env") or {})["MATHLIB_CACHE_DIR"])
            (cache_dir / "sample.ltar").write_bytes(b"archive")
            self._mathlib(Path(kwargs["cwd"]), pinned_lean_tag(kwargs["cwd"]))
        elif cmd[1:] == ["--version"]:
            return _done(cmd, "Lean (version 4.37.1)\n")
        elif cmd[1:] == ["--stdin"]:
            source = kwargs["input_bytes"].decode()
            if not self.verifies:
                return _done(cmd, "<stdin>:1:0: error: unknown module prefix 'Mathlib'\n", returncode=1)
            if source.startswith("import Lean\n"):
                nonce = re.search(r"AXCHK[0-9a-f]{24}", source).group(0)
                return _done(cmd, f"{nonce}\tAX\t__axchk_example\tpropext\n{nonce}\tDONE\t1\n")
        return _done(cmd)

    def sync(self, **kwargs):
        self.calls.clear()
        self.envs.clear()
        return sync_lean(sandbox=self.sandbox, env=self.env, runner=self, latest_tag_fn=lambda: self.latest,
                         **{"free_bytes": lambda _p: 100 * GIB, **kwargs})

    @property
    def leftovers(self) -> list[str]:
        return [path.name for path in self.sandbox.parent.iterdir() if path != self.sandbox]


def test_lean_always_moves_to_the_newest_release(tmp_path: Path) -> None:
    lean = _Lean(tmp_path)
    assert lean.sync()["status"] == "changed"
    assert pinned_lean_tag(lean.sandbox) == "v4.37.1" and lean.leftovers == []
    assert lean.sync()["status"] == "ok" and lean.calls == []
    lean.latest = "v4.38.0"
    assert lean.sync(dry_run=True)["actions"] == ["would change: Lean + Mathlib v4.37.1 -> v4.38.0"]
    assert lean.calls == [] and pinned_lean_tag(lean.sandbox) == "v4.37.1"
    assert lean.sync()["actions"] == ["Lean + Mathlib v4.37.1 -> v4.38.0"]
    assert pinned_lean_tag(lean.sandbox) == "v4.38.0" and lean.leftovers == []
    assert (lean.sandbox / "lakefile.toml").read_text().count('rev = "v4.38.0"') == 1
    assert lean.calls[-2][1:] == ["default", "leanprover/lean4:v4.38.0"]
    assert lean.calls[-1][1:] == ["toolchain", "uninstall", "leanprover/lean4:v4.37.1"], "one toolchain stays"
    assert all("LEAN_PATH" not in env for env in lean.envs if env.get("MATHLIB_NO_CACHE_ON_UPDATE") == "1")
    cache_envs = [env["MATHLIB_CACHE_DIR"] for cmd, env in zip(lean.calls, lean.envs) if cmd[1:] == ["exe", "cache", "get"]]
    assert len(cache_envs) == 1
    assert Path(cache_envs[0]).parent == lean.sandbox.parent and not Path(cache_envs[0]).exists()
    assert all("MATHLIB_CACHE_DIR" not in env for cmd, env in zip(lean.calls, lean.envs) if cmd[1:] != ["exe", "cache", "get"])


def test_lean_is_set_right_again_when_something_moved_its_mathlib(tmp_path: Path) -> None:
    lean = _Lean(tmp_path)
    lean.sync()
    (lean.sandbox / ".lake/packages/mathlib/.git/HEAD").write_text("rev-v4.33.1\n")
    assert lean.sync()["status"] == "changed" and lean.sync()["status"] == "ok"


def test_lean_keeps_the_current_version_when_the_new_one_does_not_load(tmp_path: Path) -> None:
    lean = _Lean(tmp_path)
    lean.ready("v4.33.1")
    lean.verifies = False
    failed = lean.sync()
    assert failed["status"] == "failed" and "does not load Mathlib" in failed["message"]
    assert "In use: Lean + Mathlib v4.33.1" in failed["message"]
    assert pinned_lean_tag(lean.sandbox) == "v4.33.1" and lean.leftovers == []


def test_lean_without_network_space_or_elan(tmp_path: Path) -> None:
    lean = _Lean(tmp_path)
    lean.ready("v4.33.1")
    lean.latest = None
    unknown = lean.sync()
    assert unknown["status"] == "ok" and "no update check" in unknown["warnings"][0]
    lean.latest = "v4.37.1"
    assert "14 GiB" in lean.sync(free_bytes=lambda _p: GIB)["message"] and lean.calls == []
    assert lean.sync(offline=True)["status"] == "ok"
    (lean.prefix / "bin" / "elan").unlink()
    assert "elan is not installed" in lean.sync()["message"]


def test_lean_binary_follows_the_mathlib_pin_and_sorts_numerically(tmp_path: Path) -> None:
    lean = _Lean(tmp_path, "v4.9.0", "v4.10.0", "v4.10.0-rc1")
    assert sorted(["v4.10.0", "v4.9.0", "v4.10.0-rc1"], key=lean_tag_key) == ["v4.9.0", "v4.10.0-rc1", "v4.10.0"]
    newest = find_lean_executable("lean", elan_home=lean.elan_home)
    assert newest is not None and "v4.10.0/" in newest
    lean.ready("v4.9.0")
    pinned = find_lean_executable("lean", elan_home=lean.elan_home, sandbox=lean.sandbox)
    assert pinned is not None and "v4.9.0/" in pinned


# --- shared -------------------------------------------------------------------------------------------------


def test_combined_result_keeps_the_worst_status_and_all_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    results = {"julia": {"name": "julia", "status": "changed", "message": "m", "actions": ["a"], "warnings": []},
               "lean": {"name": "lean", "status": "ok", "message": "held", "actions": [], "warnings": ["w"]}}
    monkeypatch.setattr(provision, "sync_julia", lambda **_kw: results["julia"])
    monkeypatch.setattr(provision, "sync_lean", lambda **_kw: results["lean"])
    merged = sync_all_toolchains(env={})
    assert (merged["status"], merged["actions"], merged["warnings"], merged["exit_code"]) == ("changed", ["a"], ["w"], 0)
    results["lean"]["status"] = "failed"
    assert sync_all_toolchains(env={})["exit_code"] == 1


def test_cli_reports_and_returns_the_exit_code(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(cli, "sync_all_toolchains", lambda **kw: seen.append(kw) or {
        "status": "failed", "message": "solver check failed", "exit_code": 1})
    assert cli.main(["sync", "--dry-run", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed" and seen[0]["dry_run"] is True
    assert cli.main(["status", "--json"]) == 0
    assert {"python", "sage", "julia", "octave", "minizinc", "lean"} <= json.loads(capsys.readouterr().out).keys()


def test_lean_verifier_env_never_inherits_stale_shell_lean_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mpcompute.lean import LeanSnippetVerifier

    monkeypatch.setenv("LEAN_PATH", "/stale/from/shell")
    empty = LeanSnippetVerifier._lean_env(str(tmp_path / "bin" / "lean"), {"lean_paths": []})
    assert "LEAN_PATH" not in empty
    populated = LeanSnippetVerifier._lean_env(str(tmp_path / "bin" / "lean"), {"lean_paths": ["/staged/mathlib"]})
    assert populated["LEAN_PATH"] == "/staged/mathlib"


def test_homebrew_version_comes_from_the_cellar_path(tmp_path: Path) -> None:
    binary = _executable(tmp_path / "Cellar" / "octave" / "11.3.0_1" / "bin" / "octave-cli")
    link = tmp_path / "bin" / "octave-cli"
    link.parent.mkdir()
    link.symlink_to(binary)
    assert homebrew_version(str(link)) == "11.3.0" and homebrew_version("/usr/bin/true") == ""
