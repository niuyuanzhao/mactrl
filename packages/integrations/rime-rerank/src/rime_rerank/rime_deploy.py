"""Deploy the composed Rime tree, rebuild and roll back ``build/``, reload Squirrel, and diagnose."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from hashlib import file_digest
import os
from pathlib import Path, PurePosixPath
from secrets import token_hex
import shutil
import signal
import stat
import time

from mpcore.process import ProcessResult, run_argv

from .rime_assets import StepLog, check_invariants
from .rime_config import DeployRules, RimeSettings

Runner = Callable[..., ProcessResult]
SignalFn = Callable[[int, int], None]
_TOOL_TIMEOUT_S = 600.0
_PROBE_TIMEOUT_S = 10.0
_LSTART_FORMAT = "%a %b %d %H:%M:%S %Y"


def _ok(result: ProcessResult) -> bool:
    return not result.timed_out and result.returncode == 0


def _cause(result: ProcessResult) -> str:
    if result.timed_out:
        return "timed out"
    lines = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
    return f"exit {result.returncode}" + (f": {lines[-1][:200]}" if lines else "")


@dataclass(frozen=True)
class DeployPlan:
    """Relative paths to create, copy (new or changed by size/mtime), and delete in the Rime dir."""

    mkdirs: tuple[str, ...]
    copies: tuple[str, ...]
    deletes: tuple[str, ...]

    @property
    def empty(self) -> bool:
        return not (self.mkdirs or self.copies or self.deletes)


def is_managed(relative: str, rules: DeployRules) -> bool:
    """Whether a path relative to the Rime dir belongs to the deployed set.

    Mirrors the rsync filter ``/<dir>/** ... --exclude=/<preserved> --include=/<glob> --exclude='*'``:
    whole managed top-level directories, plus matching top-level files that are not preserved.
    """
    parts = PurePosixPath(relative).parts
    if not parts:
        return False
    if parts[0] in rules.managed_dirs:
        return True
    return len(parts) == 1 and parts[0] not in rules.preserve and any(
        fnmatchcase(parts[0], pattern) for pattern in rules.managed_files)


def _scan(root: Path, rules: DeployRules) -> tuple[dict[str, os.stat_result], set[str]]:
    files: dict[str, os.stat_result] = {}
    dirs: set[str] = set()
    try:
        entries = sorted(os.listdir(root))
    except FileNotFoundError:
        return files, dirs
    for name in entries:
        if not is_managed(name, rules):
            continue
        path = root / name
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode) and name in rules.managed_dirs:
            dirs.add(name)
            for directory, dirnames, filenames in os.walk(path, followlinks=False):
                base = Path(directory).relative_to(root).as_posix()
                for child in list(dirnames):
                    child_info = os.lstat(Path(directory, child))
                    if stat.S_ISDIR(child_info.st_mode):
                        dirs.add(f"{base}/{child}")
                    else:
                        files[f"{base}/{child}"] = child_info
                        dirnames.remove(child)
                for child in filenames:
                    files[f"{base}/{child}"] = os.lstat(Path(directory, child))
        else:
            files[name] = info
    return files, dirs


def plan_deploy(source: Path, rime_dir: Path, rules: DeployRules) -> DeployPlan:
    """Compute the mirror plan without side effects (rsync -a --delete quick-check semantics)."""
    src_files, src_dirs = _scan(source, rules)
    dst_files, dst_dirs = _scan(rime_dir, rules)
    src_files = {rel: info for rel, info in src_files.items() if stat.S_ISREG(info.st_mode)}
    copies = []
    for rel, info in sorted(src_files.items()):
        current = dst_files.get(rel)
        if (current is None or not stat.S_ISREG(current.st_mode) or current.st_size != info.st_size
                or int(current.st_mtime) != int(info.st_mtime)):
            copies.append(rel)
    deletes = {rel for rel, info in dst_files.items()
               if rel not in src_files or not stat.S_ISREG(info.st_mode)}
    deletes |= {rel for rel in dst_dirs if rel not in src_dirs}
    deletes |= {rel for rel in dst_files if rel in src_dirs}
    # A deleted directory takes its contents with it.
    pruned = sorted(rel for rel in deletes
                    if not any(rel.startswith(f"{parent}/") for parent in deletes if parent in dst_dirs))
    mkdirs = sorted(rel for rel in src_dirs if rel not in dst_dirs or rel in deletes)
    return DeployPlan(tuple(mkdirs), tuple(copies), tuple(sorted(pruned, key=lambda r: (-r.count("/"), r))))


def apply_deploy(plan: DeployPlan, source: Path, rime_dir: Path) -> None:
    """Execute a plan: delete first, then create directories, then replace files via same-dir temps."""
    rime_dir.mkdir(parents=True, exist_ok=True)
    for rel in plan.deletes:
        path = rime_dir / rel
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(path)
        else:
            path.unlink()
    for rel in plan.mkdirs:
        (rime_dir / rel).mkdir(parents=True, exist_ok=True)
    for rel in plan.copies:
        target = rime_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = target.with_name(f".{target.name}.{token_hex(6)}.tmp")
        try:
            shutil.copy2(source / rel, staged, follow_symlinks=False)
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            os.replace(staged, target)
        finally:
            if staged.exists():
                staged.unlink()


def _tree_digests(root: Path) -> dict[str, str] | None:
    """Relative path to streamed SHA-256 for every regular file under ``root``; None when not a directory."""
    if not root.is_dir() or root.is_symlink():
        return None
    tree: dict[str, str] = {}
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(directory, name)
            if stat.S_ISREG(os.lstat(path).st_mode):
                with path.open("rb") as handle:
                    tree[path.relative_to(root).as_posix()] = file_digest(handle, "sha256").hexdigest()
    return tree


def find_deployer(settings: RimeSettings) -> Path | None:
    """The optional Homebrew ``rime_deployer``: declared path, else PATH."""
    candidate = settings.rime_deployer or shutil.which("rime_deployer")
    if candidate and os.access(candidate, os.X_OK) and Path(candidate).is_file():
        return Path(candidate)
    return None


class RimeDeployer:
    """Side-effecting deploy steps; every external command goes through the injected runner."""

    def __init__(
        self, settings: RimeSettings, *, runner: Runner = run_argv, signal_fn: SignalFn = os.kill,
        sleep: Callable[[float], None] = time.sleep, uid: int | None = None,
    ) -> None:
        self.settings = settings
        self.rime_dir = Path(settings.rime_dir)
        self.source_dir = Path(settings.source_dir)
        self.squirrel = Path(settings.squirrel_app) / "Contents/MacOS/Squirrel"
        self._runner = runner
        self._signal = signal_fn
        self._sleep = sleep
        self._uid = os.getuid() if uid is None else uid

    def _run(self, argv: Sequence[str], timeout: float = _TOOL_TIMEOUT_S) -> ProcessResult:
        return self._runner([str(arg) for arg in argv], timeout=timeout)

    def _pids(self, name: str) -> list[int]:
        result = self._run(["pgrep", "-x", "-U", str(self._uid), name], _PROBE_TIMEOUT_S)
        if result.returncode not in (0, 1) or result.timed_out:
            raise RuntimeError(f"pgrep {name} failed: {_cause(result)}")
        return [int(token) for token in result.stdout.split() if token.isdigit()]

    @staticmethod
    def _remove_path_safe(path: Path) -> None:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    def build(self, staging: Path, log: StepLog) -> bool:
        """Run ``rime_deployer --build`` into ``staging``; failures warn and leave ``build/`` alone."""
        deployer = find_deployer(self.settings)
        if deployer is None:
            log.act("skip Rime prebuild: rime_deployer not found", changed=False)
            return False
        self._remove_path_safe(staging)
        staging.mkdir(parents=True)
        result = self._run([deployer, "--build", self.rime_dir, self.settings.shared_data, staging])
        if not _ok(result):
            self._remove_path_safe(staging)
            log.warnings.append(
                f"rime_deployer --build failed ({_cause(result)}); kept the existing build. Squirrel rebuilds "
                "with its bundled librime on reload; a Homebrew librime/opencc ABI mismatch self-heals once "
                "the librime bottle is rebuilt.")
            return False
        return True

    def sync(self, log: StepLog, *, dry_run: bool) -> None:
        """Verify, mirror source into the Rime dir, prebuild with one ``build.previous``, reload, heal."""
        failures = check_invariants(self.source_dir, self.settings.invariants)
        if failures:
            raise RuntimeError("source tree fails invariants: " + "; ".join(failures))
        if not Path(self.settings.squirrel_app).is_dir():
            raise RuntimeError(f"Squirrel.app not found at {self.settings.squirrel_app}")
        plan = plan_deploy(self.source_dir, self.rime_dir, self.settings.deploy)
        summary = f"{len(plan.copies)} copies, {len(plan.deletes)} deletions, {len(plan.mkdirs)} new directories"
        if dry_run:
            log.act(f"deploy {self.source_dir} -> {self.rime_dir}: {summary}", changed=False)
            log.act("prebuild with rime_deployer, reload Squirrel, ensure Squirrel is running", changed=False)
            return
        apply_deploy(plan, self.source_dir, self.rime_dir)
        log.act(f"deployed {summary}", changed=not plan.empty)
        build_dir = self.rime_dir / "build"
        # A run killed mid-build leaves build.staging.<pid>; only this deployer creates that name.
        for leftover in self.rime_dir.glob("build.staging.*"):
            if leftover.is_dir() and not leftover.is_symlink():
                shutil.rmtree(leftover)
        staging = self.rime_dir / f"build.staging.{os.getpid()}"
        try:
            if self.build(staging, log):
                # Legacy sync-rime-config.sh rotation on every successful build; it counts as a change
                # only when the new build differs from the one it replaces.
                changed = _tree_digests(staging) != _tree_digests(build_dir)
                previous = self.rime_dir / "build.previous"
                self._remove_path_safe(previous)
                if build_dir.exists() or build_dir.is_symlink():
                    os.rename(build_dir, previous)
                os.rename(staging, build_dir)
                log.act("Rime prebuild installed (build.previous kept)" if changed
                        else "Rime prebuild unchanged (rotated; build.previous kept)", changed=changed)
        finally:
            self._remove_path_safe(staging)
        # Reload only after build/ holds its final content.
        if self.squirrel.is_file():
            result = self._run([self.squirrel, "--reload"], 60.0)
            if _ok(result):
                log.act("Squirrel reloaded", changed=False)
            else:
                log.warnings.append(f"Squirrel --reload failed ({_cause(result)}); redeploy from the Squirrel menu")
        if self.settings.restart_input_method:
            for name in ("Squirrel", "TextInputMenuAgent", "TextInputSwitcher"):
                for pid in self._pids(name):
                    self._signal(pid, signal.SIGTERM)
                    log.act(f"restarted {name} (pid {pid})")
        if self.settings.ensure_squirrel_running:
            self.ensure_running(log)

    def _started_at(self, pid: int) -> float | None:
        result = self._run(["ps", "-o", "lstart=", "-p", str(pid)], _PROBE_TIMEOUT_S)
        text = " ".join(result.stdout.decode("utf-8", errors="replace").split())
        try:
            return time.mktime(time.strptime(text, _LSTART_FORMAT)) if _ok(result) and text else None
        except ValueError:
            return None

    def ensure_running(self, log: StepLog) -> None:
        """Re-register Squirrel with an IMK agent older than the app install, then start it if absent."""
        app = Path(self.settings.squirrel_app)
        agents = self._pids("imklaunchagent")
        if agents:
            started = self._started_at(agents[0])
            installed = app.stat().st_mtime if app.exists() else 0.0
            if started is not None and installed > started:
                log.act("Squirrel.app was installed after imklaunchagent started; restarting the agent")
                self._run([self.squirrel, "--quit"], 30.0)
                for _ in range(6):
                    if not self._pids("Squirrel"):
                        break
                    self._sleep(0.5)
                self._signal(agents[0], signal.SIGTERM)  # launchd restarts the agent on demand
        if not self._pids("Squirrel"):
            result = self._run(["open", "-g", "-a", app], 30.0)
            if _ok(result):
                log.act("started Squirrel to register its input method endpoint")
            else:
                log.warnings.append(f"could not start Squirrel ({_cause(result)})")


def rollback_build(rime_dir: Path, log: StepLog, *, dry_run: bool) -> None:
    """Swap ``build`` with ``build.previous`` (the only rollback the deployed Rime dir keeps)."""
    build, previous = rime_dir / "build", rime_dir / "build.previous"
    if not previous.is_dir():
        log.act(f"no previous Rime build: {previous}", changed=False)
        return
    if dry_run:
        log.act(f"swap {build} with {previous}", changed=False)
        return
    swap = rime_dir / "build.rollback-tmp"
    RimeDeployer._remove_path_safe(swap)
    if build.exists() or build.is_symlink():
        os.rename(build, swap)
    os.rename(previous, build)
    if swap.exists() or swap.is_symlink():
        os.rename(swap, previous)
    log.act(f"rolled back Rime build: {build}")


def doctor(settings: RimeSettings, *, runner: Runner = run_argv) -> StepLog:
    """Read-only checks; ``failures`` fail the doctor, ``warnings`` only inform."""
    log = StepLog()
    source, rime_dir = Path(settings.source_dir), Path(settings.rime_dir)
    log.act(f"rime source: {source}; rime target: {rime_dir}; assets: {settings.asset_root}", changed=False)
    if Path(settings.squirrel_app).is_dir():
        log.act(f"ok Squirrel.app: {settings.squirrel_app}", changed=False)
    else:
        log.failures.append(f"missing Squirrel.app: {settings.squirrel_app}")
    running = runner(["pgrep", "-x", "-U", str(os.getuid()), "Squirrel"], timeout=_PROBE_TIMEOUT_S)
    if _ok(running) and running.stdout.split():
        log.act("ok Squirrel server running", changed=False)
    else:
        log.warnings.append("Squirrel server not running (a sync starts it and registers its endpoint)")
    deployer = find_deployer(settings)
    if deployer is None:
        log.warnings.append("optional rime_deployer not found")
    else:
        log.act(f"ok rime_deployer: {deployer}", changed=False)
    if settings.grammar is not None:
        grammar = rime_dir / settings.grammar.install_name
        if grammar.is_file():
            log.act(f"ok grammar: {grammar}", changed=False)
        else:
            log.warnings.append(f"missing grammar: {grammar} (run the grammar update)")
    if shutil.which("xcrun"):
        log.act("ok command: xcrun", changed=False)
    else:
        log.failures.append("missing command: xcrun")
    if settings.ax_probe is not None and not os.access(settings.ax_probe, os.X_OK):
        log.warnings.append(f"AX context probe not built: {settings.ax_probe}")
    missing = [rel for rel in settings.protected_overlay if not (source / rel).is_file()]
    if missing:
        log.warnings.append("protected overlay files missing from source: " + ", ".join(missing))
    log.failures += check_invariants(source, settings.invariants)
    return log
