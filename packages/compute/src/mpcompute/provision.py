"""Declarative provisioning and automatic version upgrades for managed compute toolchains.

Homebrew and the managed Python upgrade their own engines. This module covers the two that need more:
Julia with its solvers, and Lean with Mathlib. The newest version always takes over. The one in use
stays only when the new one does not install or start; anything less is reported as a warning to fix.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import hashlib
from importlib import resources
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from typing import Any

from mpcore.fs import write_file_locked
from mpcore.paths import brew_prefix
from mpcore.plugin_manifest import phase_result_dict
from mpcore.process import ProcessResult, run_argv

from .lean import LeanSnippetVerifier
from .toolchains import (
    ENVIRONMENT_RECORD,
    TOOLCHAIN_PREFIX,
    JuliaEnvironment,
    JuliaPaths,
    julia_paths,
    lean_sandbox_dir,
    lean_tag_key,
    pinned_lean_tag,
    read_julia_environment,
)

RunnerFn = Callable[..., ProcessResult]

DEFAULT_JULIA_PACKAGES: tuple[str, ...] = (
    "JuMP",
    "MathOptInterface",
    "JSON",
    "HiGHS",
    "Ipopt",
    "Clarabel",
    "SCS",
    "SCIP",
    "NLopt",
    "Juniper",
    "Pajarito",
    "Alpine",
)

_MATHLIB_RELEASES_URL = "https://api.github.com/repos/leanprover-community/mathlib4/releases?per_page=20"
_MATHLIB_OLEAN = Path(".lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean")
_LAKEFILE_TEMPLATE = (
    'name = "WorkspaceLeanSandbox"\n\n[[require]]\nname = "mathlib"\nscope = "leanprover-community"\nrev = "{tag}"\n'
)
# Only shows that Lean loads the prebuilt Mathlib; a harder proof would break on renamed lemmas.
_LEAN_PROBE = "import Mathlib\n\nexample : (2 : ℝ) + 2 = 4 := by norm_num\n"

_MIN_JULIA_FREE_BYTES = 4 * 1024**3
_MIN_LEAN_FREE_BYTES = 14 * 1024**3
_STABLE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def _offline(env: Mapping[str, str], explicit: bool) -> bool:
    return explicit or str(env.get("MACTRL_OFFLINE") or "").strip().lower() in ("1", "true", "yes")


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _atomic_symlink(link_path: Path, target: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    try:
        os.replace(tmp, link_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _find_binary(name: str, env: Mapping[str, str]) -> str | None:
    candidate = brew_prefix(env=env) / "bin" / name
    if os.access(candidate, os.X_OK):
        return str(candidate)
    found = shutil.which(name, path=env.get("PATH", os.defpath))
    return str(Path(found).absolute()) if found and os.access(found, os.X_OK) else None


def _juliaup_env(paths: JuliaPaths, base: Mapping[str, str]) -> dict[str, str]:
    env = {k: v for k, v in base.items() if not k.startswith("JULIA")}
    env["JULIAUP_DEPOT_PATH"] = str(paths.launcher_state)
    env["JULIA_DEPOT_PATH"] = f"{paths.depot}:"
    env["JULIA_LOAD_PATH"] = "@:@stdlib"
    return env


def _parse_manifest_versions(project_dir: Path, wanted: Sequence[str]) -> tuple[str, dict[str, str]]:
    """Return ``(manifest_sha256, {pkg: version})`` from a resolved Julia environment."""
    manifest_path = project_dir / "Manifest.toml"
    raw = manifest_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    doc = tomllib.loads(raw.decode("utf-8"))
    deps = doc.get("deps") if isinstance(doc.get("deps"), dict) else {}
    versions: dict[str, str] = {}
    for name in wanted:
        entries = deps.get(name)
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            ver = str(entries[0].get("version") or "").strip()
            if ver:
                versions[name] = ver
    return digest, versions


def _smoke_script() -> Path:
    return Path(str(resources.files("mpcompute").joinpath("assets/julia/smoke.jl")))


def run_julia_smoke(
    environment: JuliaEnvironment, *, env: Mapping[str, str] | None = None, runner: RunnerFn = run_argv,
    timeout_s: float = 600.0,
) -> tuple[bool, dict[str, str], str]:
    """Solve the check problems; return whether all passed, the reason per check, and the output tail."""
    proc = runner(
        [environment.binary, "--startup-file=no", f"--project={environment.project}", str(_smoke_script())],
        timeout=timeout_s, env=environment.process_env(os.environ if env is None else env),
        max_output_bytes=4 * 1024 * 1024,
    )
    combined = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    if proc.timed_out or proc.returncode != 0:
        return False, {}, combined[-2000:]
    for line in reversed(combined.splitlines()):
        if line.startswith("SMOKE "):
            try:
                results = json.loads(line[6:])
            except ValueError:
                return False, {}, combined[-2000:]
            if isinstance(results, dict) and results:
                cleaned = {str(k): str(v) for k, v in results.items()}
                return all(v == "" for v in cleaned.values()), cleaned, combined[-2000:]
    return False, {}, combined[-2000:]


def _write_julia_record(
    project_dir: Path,
    *,
    julia_bin: str,
    julia_version: str,
    manifest_sha256: str,
    packages: Mapping[str, str],
) -> None:
    record = {
        "julia_bin": julia_bin,
        "julia_version": julia_version,
        "manifest_sha256": manifest_sha256,
        "packages": dict(sorted(packages.items())),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    write_file_locked(project_dir / ENVIRONMENT_RECORD, (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"), file_mode=0o644)


def _prune_julia_environments(paths: JuliaPaths, keep: Path) -> list[str]:
    """Delete every environment directory except ``keep``."""
    removed = []
    for child in sorted(paths.environments.iterdir()) if paths.environments.is_dir() else ():
        if child.resolve() != keep.resolve():
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.name)
    return removed


def _tail(proc: ProcessResult, limit: int = 800) -> str:
    if proc.timed_out:
        return "timed out"
    text = (proc.stdout + proc.stderr).decode("utf-8", errors="replace").strip()
    return text[at:at + limit] if (at := text.rfind("ERROR:")) >= 0 else text[-limit:]


class _StepFailed(RuntimeError):
    """One provisioning step failed; the environment in use is untouched."""


def _build_julia_environment(
    paths: JuliaPaths, packages: Sequence[str], current: JuliaEnvironment | None, *,
    juliaup: str, launcher: str, env: Mapping[str, str], runner: RunnerFn,
) -> tuple[JuliaEnvironment, list[str]]:
    """Resolve the newest runtime and packages into a new directory; return it and what changed.

    Raises ``_StepFailed`` and leaves no directory behind when any step or solver check fails. The
    directory is never renamed: Julia keys precompiled code and its garbage collector by project path.
    """
    jenv = _juliaup_env(paths, env)

    def step(what: str, argv: list[str], timeout: float) -> ProcessResult:
        proc = runner(argv, env=jenv, timeout=timeout, max_output_bytes=8 * 1024 * 1024)
        if proc.timed_out or proc.returncode != 0:
            raise _StepFailed(f"{what} failed: {_tail(proc)}")
        return proc

    # A request must never download a runtime on its own.
    step("juliaup config", [juliaup, "config", "autoinstallchannels", "false"], 60.0)
    if current is not None:  # an exact channel keeps the runtime in use while `release` moves on
        step("juliaup add", [juliaup, "add", current.version], 1800.0)
    step("juliaup add release", [juliaup, "add", "release"], 1800.0)
    step("juliaup update release", [juliaup, "update", "release"], 1800.0)
    probe = step("Julia start", [launcher, "+release", "--startup-file=no", "-e",
                                 'println(VERSION); println(joinpath(Sys.BINDIR, "julia"))'], 120.0)
    lines = probe.stdout.decode("utf-8", errors="replace").split("\n")
    version, binary = lines[0].strip(), lines[1].strip() if len(lines) > 1 else ""
    if not os.access(binary, os.X_OK):
        raise _StepFailed("Julia start failed: it did not report its own path")

    project = Path(tempfile.mkdtemp(prefix=f"{version}-{time.strftime('%Y%m%d')}-", dir=paths.environments))
    try:
        if current is not None:
            for name in ("Project.toml", "Manifest.toml"):
                if (current.project / name).is_file():
                    shutil.copyfile(current.project / name, project / name)
        names = ", ".join(json.dumps(name) for name in packages)
        code = (f"using Pkg; want = [{names}]; "
                "have = keys(Pkg.project().dependencies); "
                "extra = setdiff(have, want); isempty(extra) || Pkg.rm(collect(extra)); "
                "new = setdiff(want, have); isempty(new) || Pkg.add(new); Pkg.update(); Pkg.precompile()")
        step("Julia package update", [binary, "--startup-file=no", f"--project={project}", "-e", code], 3000.0)
        digest, versions = _parse_manifest_versions(project, packages)
        if missing := [name for name in packages if name not in versions]:
            raise _StepFailed(f"Julia packages missing after the update: {', '.join(missing)}")
        built = JuliaEnvironment(binary, version, project, paths.depot, digest, versions)
        if current is None:
            return built, [f"installed Julia {version} with {len(versions)} packages"]
        changes = [f"Julia {current.version} -> {version}"] if version != current.version else []
        changes += [f"{name} {current.packages.get(name, '(new)')} -> {new}" for name, new in sorted(versions.items())
                    if current.packages.get(name) != new]
        changes += [f"removed {name}" for name in sorted(current.packages.keys() - versions.keys())]
        if not changes and digest != current.manifest_sha256:
            changes = ["updated indirect Julia dependencies"]
        return built, changes
    except BaseException:
        shutil.rmtree(project, ignore_errors=True)
        raise


def sync_julia(
    *,
    paths: JuliaPaths | None = None,
    packages: Sequence[str] = DEFAULT_JULIA_PACKAGES,
    dry_run: bool = False,
    offline: bool = False,
    env: Mapping[str, str] | None = None,
    runner: RunnerFn = run_argv,
    free_bytes: Callable[[Path], int] = _free_bytes,
) -> dict[str, Any]:
    """Bring the shared Julia runtime and the declared packages to their newest versions.

    The new environment is built beside the one in use and takes over when it starts. A solver that
    fails its check problem is named in the warnings.
    """
    source = os.environ if env is None else env
    where = paths if paths is not None else julia_paths(env=source)
    juliaup, launcher = _find_binary("juliaup", source), _find_binary("julia", source)
    current = read_julia_environment(where)
    ready = f"Julia {current.version} with {len(current.packages)} packages" if current else "not installed yet"
    if juliaup is None or launcher is None:
        return phase_result_dict("julia", "failed", message="juliaup is not installed (Homebrew formula `juliaup`).")
    if _offline(source, offline):
        return phase_result_dict("julia", "ok" if current else "skipped", message=f"{ready}; offline, no update check.")
    if dry_run:
        action = "would check for newer Julia packages" if current else "would install Julia and the declared solvers"
        return phase_result_dict("julia", "ok" if current else "changed", message=f"{ready}; {action}.",
                                 actions=[] if current else [action])
    where.environments.mkdir(parents=True, exist_ok=True)
    os.chmod(where.root, 0o700)
    if free_bytes(where.root) < _MIN_JULIA_FREE_BYTES:
        return phase_result_dict("julia", "failed", message=f"{ready}; less than 4 GiB free, not updating.")
    try:
        built, changes = _build_julia_environment(where, list(dict.fromkeys(packages)), current, juliaup=juliaup,
                                                  launcher=launcher, env=source, runner=runner)
    except _StepFailed as exc:
        return phase_result_dict("julia", "failed", message=f"{exc}. In use: {ready}.")
    if current is not None and not changes:
        _prune_julia_environments(where, current.project)
        return phase_result_dict("julia", "ok", message=f"{ready}, all current.")
    _, checks, tail = run_julia_smoke(built, env=source, runner=runner)
    if not checks:
        shutil.rmtree(built.project, ignore_errors=True)
        return phase_result_dict("julia", "failed", message=f"the new version does not start ({tail[-600:]}). In use: {ready}.")
    broken = [f"{name}: {why}" for name, why in sorted(checks.items()) if why]
    _write_julia_record(built.project, julia_bin=built.binary, julia_version=built.version,
                        manifest_sha256=built.manifest_sha256, packages=built.packages)
    _atomic_symlink(where.current, built.project)
    _atomic_symlink(where.current_bin, Path(built.binary))
    _prune_julia_environments(where, built.project)
    jenv = _juliaup_env(where, source)
    runner([juliaup, "default", "release"], env=jenv, timeout=60.0)
    if current is not None:  # drops the previous runtime unless `release` still is that version
        runner([juliaup, "remove", current.version], env=jenv, timeout=120.0)
    runner([built.binary, "--startup-file=no", f"--project={built.project}", "-e", "using Pkg; Pkg.gc()"],
           env=jenv, timeout=600.0)
    return phase_result_dict("julia", "changed", actions=changes, warnings=broken,
                             message=f"Julia {built.version}: {len(checks) - len(broken)} of {len(checks)} solver checks passed.")


def latest_stable_mathlib_tag(*, timeout_s: float = 15.0) -> str | None:
    """Fetch the newest non-prerelease ``vX.Y.Z`` Mathlib release tag from GitHub."""
    req = urllib.request.Request(
        _MATHLIB_RELEASES_URL,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "mactrl-compute"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            releases = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError):
        return None
    if not isinstance(releases, list):
        return None
    tags = [
        str(item.get("tag_name") or "").strip()
        for item in releases
        if isinstance(item, dict) and not item.get("prerelease") and not item.get("draft")
        and _STABLE_TAG_RE.fullmatch(str(item.get("tag_name") or "").strip())
    ]
    return max(tags, key=lean_tag_key) if tags else None


def _mathlib_intact(sandbox: Path) -> bool:
    """Whether Mathlib is built and still checked out at the revision this sandbox resolved."""
    try:
        head = (sandbox / ".lake/packages/mathlib/.git/HEAD").read_text(encoding="utf-8").strip()
        packages = json.loads((sandbox / "lake-manifest.json").read_text(encoding="utf-8"))["packages"]
    except (OSError, ValueError, KeyError):
        return False
    return (sandbox / _MATHLIB_OLEAN).is_file() and any(p["name"] == "mathlib" and p["rev"] == head for p in packages)


def sync_lean(
    *,
    sandbox: Path | None = None,
    dry_run: bool = False,
    offline: bool = False,
    env: Mapping[str, str] | None = None,
    runner: RunnerFn = run_argv,
    free_bytes: Callable[[Path], int] = _free_bytes,
    latest_tag_fn: Callable[[], str | None] = latest_stable_mathlib_tag,
) -> dict[str, Any]:
    """Bring the shared Lean + Mathlib to the newest stable release."""
    source = os.environ if env is None else env
    where = sandbox if sandbox is not None else lean_sandbox_dir(env=source)
    current = pinned_lean_tag(where) if _mathlib_intact(where) else ""
    ready = f"Lean + Mathlib {current}" if current else "not installed yet"
    elan_home = Path(source.get("ELAN_HOME") or Path(source.get("HOME") or Path.home()) / ".elan")
    elan = _find_binary("elan", source)
    if elan is None:
        return phase_result_dict("lean", "failed", message="elan is not installed (Homebrew formula `elan-init`).")
    if _offline(source, offline):
        return phase_result_dict("lean", "ok" if current else "skipped", message=f"{ready}; offline, no update check.")
    wanted = latest_tag_fn()
    if not wanted:
        return phase_result_dict("lean", "ok" if current else "failed", message=ready,
                                 warnings=["Could not read the Mathlib releases; no update check."])
    if wanted == current:
        return phase_result_dict("lean", "ok", message=f"{ready}, current.")
    change = f"Lean + Mathlib {current} -> {wanted}" if current else f"installed Lean + Mathlib {wanted}"
    if dry_run:
        return phase_result_dict("lean", "changed", message=ready, actions=[f"would change: {change}"])
    where.parent.mkdir(parents=True, exist_ok=True)
    if free_bytes(where.parent) < _MIN_LEAN_FREE_BYTES:
        return phase_result_dict("lean", "failed", message=f"{ready}; less than 14 GiB free for {wanted}.")

    toolchain = elan_home / "toolchains" / f"{TOOLCHAIN_PREFIX}{wanted}"
    lake, stage = toolchain / "bin" / "lake", Path(tempfile.mkdtemp(prefix=".lean-sandbox-", dir=where.parent))
    child_env = {k: v for k, v in source.items() if k != "LEAN_PATH"}
    child_env.update(ELAN_HOME=str(elan_home), MATHLIB_NO_CACHE_ON_UPDATE="1")
    steps = [["elan toolchain install", elan, "toolchain", "install", f"leanprover/lean4:{wanted}"]] if not lake.is_file() else []
    steps += [["lake update", str(lake), "update"], ["Mathlib cache download", str(lake), "exe", "cache", "get"]]
    try:
        write_file_locked(stage / "lean-toolchain", f"leanprover/lean4:{wanted}\n".encode())
        write_file_locked(stage / "lakefile.toml", _LAKEFILE_TEMPLATE.format(tag=wanted).encode())
        for what, *argv in steps:
            if what == "Mathlib cache download":
                with tempfile.TemporaryDirectory(prefix=".mathlib-cache-", dir=where.parent) as mathlib_cache:
                    proc = runner(
                        argv,
                        cwd=stage,
                        env={**child_env, "MATHLIB_CACHE_DIR": mathlib_cache},
                        timeout=3600.0,
                        max_output_bytes=8 * 1024 * 1024,
                    )
            else:
                proc = runner(argv, cwd=stage, env=child_env, timeout=3600.0, max_output_bytes=8 * 1024 * 1024)
            if proc.timed_out or proc.returncode != 0:
                return phase_result_dict("lean", "failed", message=f"{what} failed: {_tail(proc)}. In use: {ready}.")
        probe = LeanSnippetVerifier(stage, executable=str(toolchain / "bin" / "lean"), runner=runner, elan_home=elan_home)
        result = probe.verify(_LEAN_PROBE, timeout_s=300.0)
        if not result.get("verified"):
            why = str(result.get("diagnostics") or result.get("error") or result.get("status"))[:600]
            return phase_result_dict("lean", "failed", message=f"{wanted} does not load Mathlib ({why}). In use: {ready}.")
        retired = stage.with_name(stage.name + "-old")
        if where.exists():
            os.replace(where, retired)
        os.replace(stage, where)
        shutil.rmtree(retired, ignore_errors=True)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    runner([elan, "default", f"leanprover/lean4:{wanted}"], env=child_env, timeout=120.0)
    if current:
        runner([elan, "toolchain", "uninstall", f"leanprover/lean4:{current}"], env=child_env, timeout=300.0)
    return phase_result_dict("lean", "changed", message=f"Lean + Mathlib {wanted}", actions=[change])


def sync_all_toolchains(
    *,
    dry_run: bool = False,
    offline: bool = False,
    julia_only: bool = False,
    lean_only: bool = False,
    env: Mapping[str, str] | None = None,
    runner: RunnerFn = run_argv,
) -> dict[str, Any]:
    """Run declarative sync across managed compute toolchains and merge into one PhaseResult dict."""
    results: list[dict[str, Any]] = []
    if not lean_only:
        results.append(sync_julia(dry_run=dry_run, offline=offline, env=env, runner=runner))
    if not julia_only:
        results.append(sync_lean(dry_run=dry_run, offline=offline, env=env, runner=runner))
    actions = [a for r in results for a in r.get("actions") or ()]
    warnings = [w for r in results for w in r.get("warnings") or ()]
    messages = [f"{r.get('name', 'engine')}: {r.get('message')}" for r in results if r.get("message")]
    if any(r.get("status") == "failed" for r in results):
        status = "failed"
    elif any(r.get("status") == "changed" for r in results):
        status = "changed"
    elif all(r.get("status") == "skipped" for r in results):
        status = "skipped"
    else:
        status = "ok"
    return phase_result_dict(
        "compute-toolchains",
        status,
        message="; ".join(messages),
        actions=actions,
        warnings=warnings,
        details={"engines": results},
    )


__all__ = [
    "DEFAULT_JULIA_PACKAGES",
    "latest_stable_mathlib_tag",
    "run_julia_smoke",
    "sync_all_toolchains",
    "sync_julia",
    "sync_lean",
]
