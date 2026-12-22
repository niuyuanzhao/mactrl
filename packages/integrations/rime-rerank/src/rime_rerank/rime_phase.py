"""mactrl ``rime`` phase and subcommands: the legacy context-pinyinctl.sh control plane."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shlex
import shutil
import time
from typing import Any

import httpx

from mpcore.fs import file_lock
from mpcore.http_guard import ResolverFn
from mpcore.process import run_argv
from mpcore.resource import ResourceError

from .rime_assets import RimeAssetError, RimeAssets, StepLog, check_invariants
from .rime_backends import DEFAULT_GATEWAY_URL, DeterministicBackend, GenerativeBackend, backend_by_name, load_catalog
from .rime_config import RimeSettings, load_rime_settings
from .rime_deploy import RimeDeployer, Runner, SignalFn, _ok, doctor, find_deployer, rollback_build
from .rime_helper import HELPER_ACTIONS, RimeHelper, Spawn, migrate_legacy_ax_probe, spawn_detached
from .rime_native import SQUIRREL_SOURCE_URL, ax_probe_source, build_ax_probe, check_squirrel_patch, squirrel_patch_path
from .rime_protocol import RerankRequest

COMMANDS = ("update", "bootstrap", "ensure-prereqs", "update-assets", "update-rime-ice", "update-dicts",
            "update-grammar", "sync", "smoke", "doctor", "rollback", "housekeep", "build-ax-probe",
            "install-agent", "uninstall-agent", *HELPER_ACTIONS, "logs", "check-squirrel-patch",
            "cutover-runbook")
# Commands that only read state: no asset lock (taking it would create asset_root).
READ_ONLY_COMMANDS = frozenset({"doctor", "status", "logs", "cutover-runbook"})
# Legacy check-squirrel-patch.sh honoured SQUIRREL_PATCH_WORKDIR; the default is owned scratch.
PATCH_WORKDIR_ENV = "SQUIRREL_PATCH_WORKDIR"
PATCH_SCRATCH = "squirrel-patch-check"
# `mactrl install <operands>`: brew install, then re-record the Homebrew declaration.
Installer = Callable[[Sequence[str]], int]
_BREW_TIMEOUT_S = 120.0


_BREW_CANDIDATES = ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")


def default_brew() -> str | None:
    """Locate the brew executable on PATH or Homebrew's standard macOS prefixes."""
    found = shutil.which("brew")
    if found:
        return found
    for candidate in _BREW_CANDIDATES:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _default_mactrl() -> str | None:
    """Locate the `mactrl` CLI on PATH when `MACTRL_PROFILE` is configured."""
    if not os.environ.get("MACTRL_PROFILE"):
        return None
    return shutil.which("mactrl")


def profile_installer(
    profile: Any = None,
    runner: Any = None,
    *,
    brew: str | None = None,
    install_command: Sequence[str] | None = None,
    mactrl: str | None = None,
) -> Installer | None:
    """Return an installer callable preferring `mactrl install` (when configured) over `brew install`."""
    injected = getattr(profile, "brew_installer", None)
    if callable(injected):
        return injected
    base_cmd: list[str]
    if install_command is not None:
        base_cmd = list(install_command)
    else:
        mactrl_bin = mactrl if mactrl is not None else _default_mactrl()
        if mactrl_bin:
            base_cmd = [mactrl_bin, "install"]
        else:
            brew_bin = brew if brew is not None else default_brew()
            if not brew_bin:
                return None
            base_cmd = [brew_bin, "install"]
    exec_runner = runner or run_argv

    def install(operands: Sequence[str]) -> int:
        result = exec_runner([*base_cmd, *operands], timeout=600.0)
        if getattr(result, "timed_out", False):
            return 124
        code = getattr(result, "returncode", None)
        return 1 if code is None else int(code)

    return install


def ensure_prereqs(
    settings: RimeSettings, log: StepLog, *, runner: Runner, brew: str | None, installer: Installer | None,
    dry_run: bool,
) -> bool:
    """Legacy ``ensure_prereqs``: each declared formula and cask is listed by brew or installed via mactrl."""
    wanted = [(name, False) for name in settings.brew_formulae] + [(name, True) for name in settings.brew_casks]
    for name, cask in wanted:
        kind, operands = ("cask", ["--cask", name]) if cask else ("formula", [name])
        install = "mactrl install " + " ".join(operands)
        if dry_run:
            log.act(f"check brew {kind} {name}; `{install}` when missing", changed=False)
            continue
        if brew is not None:
            listed = runner([brew, "list", *(["--cask"] if cask else []), "--versions", name], timeout=_BREW_TIMEOUT_S)
            if _ok(listed):
                log.act(f"ok brew {kind}: {name}", changed=False)
                continue
        if installer is None:
            log.failures.append(f"missing brew {kind}: {name}; run `{install}`")
            return False
        code = installer(operands)
        if code != 0:
            log.failures.append(f"`{install}` exited {code}")
            log.exit_code = code
            return False
        log.act(f"installed brew {kind}: {name}")
    return True


def resolve_settings(profile: Any, settings: RimeSettings | Path | str | None = None) -> RimeSettings:
    """Use explicit settings, else the profile's ``machine.rime_settings`` declaration file."""
    if isinstance(settings, RimeSettings):
        return settings
    if settings is None:
        settings = getattr(getattr(profile, "machine", None), "rime_settings", None)
    if settings is None:
        raise ValueError("The profile declares no machine.rime_settings file.")
    return load_rime_settings(Path(settings).expanduser())


def smoke(settings: RimeSettings, log: StepLog, *, runner: Runner, dry_run: bool,
          helper: RimeHelper | None = None) -> None:
    """Check invariants, the helper runtime and backends, and (optionally) a scratch Rime build."""
    failures = check_invariants(Path(settings.source_dir), settings.invariants)
    if failures:
        log.failures.append("smoke: invariants failed: " + "; ".join(failures))
        return
    if helper is not None:
        # Legacy smoke ran `run-helper.sh doctor` against the resident helper's interpreter.
        if dry_run:
            log.act("smoke: helper doctor (Python imports, AX probe, IPC directories, running PID)", changed=False)
        else:
            helper.doctor(log)
    fixture = load_catalog()["smoke"]
    request = fixture["request"]
    probe = RerankRequest("smoke", request["input"], request["context_before"], request["context_after"],
                          tuple(request["candidates"]))
    scores = DeterministicBackend().score(probe)
    # Legacy: backend_by_name('gen:im-model') builds a GenerativeBackend named after its route.
    declared = settings.helper.backend if settings.helper is not None else ""
    route = declared if declared.startswith("gen:") else "gen:im-model"
    gateway = (settings.helper.gateway_url if settings.helper is not None else None) or DEFAULT_GATEWAY_URL
    try:
        generative = backend_by_name(route, gateway_url=gateway)
    except ValueError as exc:
        log.failures.append(f"smoke: generative backend {route!r} does not construct: {exc}")
        return
    if len(scores) != len(probe.candidates) or not all(math.isfinite(score) for score in scores):
        log.failures.append("smoke: deterministic backend returned malformed scores")
    elif not isinstance(generative, GenerativeBackend) or generative.name != route:
        log.failures.append(f"smoke: backend_by_name({route!r}) did not build the generative backend")
    elif GenerativeBackend.clean_text(fixture["clean_input"]) != fixture["clean_expected"]:
        log.failures.append("smoke: generative output cleanup changed behavior")
    else:
        log.act("smoke: helper backends construct, score, and clean", changed=False)
    deployer = find_deployer(settings)
    if deployer is None:
        log.act("smoke: skip Rime build (rime_deployer not found)", changed=False)
        return
    scratch = Path(settings.asset_root) / "staging" / "rime-build-smoke"
    argv = [str(deployer), "--build", settings.rime_dir, str(settings.shared_data), str(scratch)]
    if dry_run:
        log.act("smoke: " + " ".join(argv), changed=False)
        return
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True)
    result = runner(argv, timeout=600.0)
    if not result.timed_out and result.returncode == 0:
        log.act("smoke: rime_deployer --build of the deployed tree exited 0", changed=False)
    else:
        log.warnings.append("smoke: rime_deployer --build failed; ignored (likely a Homebrew librime/opencc "
                            "ABI mismatch; Squirrel uses its bundled librime)")


def build_probe(settings: RimeSettings, log: StepLog, *, runner: Runner, dry_run: bool) -> None:
    """Compile the AX context probe when declared and missing or stale, falling back to legacy migration."""
    if settings.ax_probe is None:
        return
    output, source = Path(settings.ax_probe), ax_probe_source()
    if output.is_file() and os.access(output, os.X_OK) and output.stat().st_mtime >= source.stat().st_mtime:
        log.act(f"AX probe current: {output}", changed=False)
        return
    if dry_run:
        log.act(f"build AX probe: {output}", changed=False)
        return
    try:
        build_ax_probe(output, runner=runner)
    except RuntimeError as exc:
        legacy_labels = settings.helper.retired_labels if settings.helper is not None else ()
        if migrate_legacy_ax_probe(output, legacy_labels=legacy_labels):
            log.warnings.append(f"{exc}; migrated existing legacy AX probe to {output}")
            log.act(f"migrated legacy AX probe: {output}")
            return
        log.failures.append(str(exc))
        return
    log.act(f"built AX probe: {output}")


_GUARDED = (RimeAssetError, RuntimeError, OSError, ValueError)


class _Run:
    """One command invocation: settings, the side-effect seams, and the step log it fills."""

    def __init__(self, settings: RimeSettings, log: StepLog, *, dry_run: bool, runner: Runner,
                 transport: httpx.BaseTransport | None, resolver: ResolverFn | None, signal_fn: SignalFn,
                 sleep: Callable[[float], None], installer: Installer | None, brew: str | None, spawn: Spawn,
                 uid: int | None, environ: Mapping[str, str] | None, log_lines: int | None) -> None:
        self.settings, self.log, self.dry_run, self.runner = settings, log, dry_run, runner
        self.installer, self.brew, self.log_lines = installer, brew, log_lines
        self.environ = dict(os.environ if environ is None else environ)
        self.assets = RimeAssets(settings, transport=transport, resolver=resolver)
        self.deployer = RimeDeployer(settings, runner=runner, signal_fn=signal_fn, sleep=sleep, uid=uid)
        self.helper = None if settings.helper is None else RimeHelper(
            settings, runner=runner, signal_fn=signal_fn, sleep=sleep, spawn=spawn, uid=uid, environ=environ)

    def guarded(self, step: Callable[[], object]) -> bool:
        """Run a step; a raised error becomes a failure entry. True when no new failure was recorded."""
        before = len(self.log.failures)
        try:
            step()
        except _GUARDED as exc:
            self.log.failures.append(str(exc))
        return len(self.log.failures) == before

    def require_helper(self) -> RimeHelper | None:
        if self.helper is None:
            self.log.failures.append("The Rime settings declare no helper section; the resident helper is not "
                                     "managed. Add a helper block to the Rime settings file.")
        return self.helper

    def prereqs(self) -> bool:
        return ensure_prereqs(self.settings, self.log, runner=self.runner, brew=self.brew, installer=self.installer,
                              dry_run=self.dry_run)

    def helper_ready(self) -> bool:
        """Legacy sync_reranker_source + check_managed_python; True when no helper is declared."""
        if self.helper is None:
            return True
        return self.guarded(lambda: self.helper.prepare(self.log, dry_run=self.dry_run)) and \
            self.helper.check_python(self.log, dry_run=self.dry_run)

    def install_agent(self) -> bool:
        """update/bootstrap: (re)load the agent only when its plist, code or load state changed."""
        if self.helper is None:
            self.log.act("helper: not declared; LaunchAgent not managed", changed=False)
            return True
        return self.guarded(lambda: self.helper.install_agent(self.log, dry_run=self.dry_run, force=False))

    def check_squirrel_patch(self) -> None:
        """Legacy check-squirrel-patch.sh: clone upstream Squirrel into scratch and apply the patch."""
        declared = self.environ.get(PATCH_WORKDIR_ENV)
        workdir = Path(declared) if declared else Path(self.settings.asset_root) / "staging" / PATCH_SCRATCH
        if self.dry_run:
            self.log.act(f"clone {SQUIRREL_SOURCE_URL} into {workdir} and apply {squirrel_patch_path().name}",
                         changed=False)
            return
        if not declared and (workdir.exists() or workdir.is_symlink()):
            # The default is this command's own scratch; legacy also removed it before cloning.
            if workdir.is_symlink() or not workdir.is_dir():
                workdir.unlink()
            else:
                shutil.rmtree(workdir)
        workdir.parent.mkdir(parents=True, exist_ok=True)
        check_squirrel_patch(workdir, runner=self.runner)
        self.log.act(f"Patch applied cleanly at: {workdir}")
        self.log.act("Full build is intentionally not run: Squirrel needs submodules and must not replace the "
                     f"installed input method. To build: cd {shlex.quote(str(workdir))} && "
                     "git submodule update --init --recursive && make debug", changed=False)

    def doctor_report(self) -> None:
        """Legacy ``doctor || true``: report everything, fail nothing."""
        report = doctor(self.settings, runner=self.runner)
        self.log.actions += report.actions
        self.log.warnings += [f"doctor: {item}" for item in (*report.failures, *report.warnings)]


def run_rime_command(
    command: str, settings: RimeSettings, *, dry_run: bool = False, runner: Runner = run_argv,
    transport: httpx.BaseTransport | None = None, resolver: ResolverFn | None = None,
    signal_fn: SignalFn = os.kill, sleep: Callable[[float], None] = time.sleep,
    installer: Installer | None = None, brew: str | None = None, spawn: Spawn = spawn_detached,
    uid: int | None = None, environ: Mapping[str, str] | None = None, log_lines: int | None = None,
) -> StepLog:
    """Execute one legacy control-plane command.

    ``update`` keeps going after a failed step (each later step still reports); ``bootstrap``
    stops at the first failure, as the legacy ``set -e`` script did.
    """
    if command not in COMMANDS:
        raise ValueError(f"Unknown rime command {command!r}; expected one of {', '.join(COMMANDS)}.")
    if command == "doctor":
        return doctor(settings, runner=runner)
    log = StepLog()
    run = _Run(settings, log, dry_run=dry_run, runner=runner, transport=transport, resolver=resolver,
               signal_fn=signal_fn, sleep=sleep, installer=installer, brew=brew, spawn=spawn, uid=uid,
               environ=environ, log_lines=log_lines)
    # One mutating rime run at a time; dry runs and read-only commands take no lock and create nothing.
    locked = not dry_run and command not in READ_ONLY_COMMANDS
    with file_lock(Path(settings.asset_root) / ".rime.lock") if locked else nullcontext():
        _dispatch(command, run)
    return log


def _dispatch(command: str, run: _Run) -> None:
    settings, log, dry_run, runner = run.settings, run.log, run.dry_run, run.runner
    assets, deployer = run.assets, run.deployer
    if command == "rollback":
        run.guarded(lambda: rollback_build(Path(settings.rime_dir), log, dry_run=dry_run))
    elif command == "housekeep":
        run.guarded(lambda: assets.housekeep(log, dry_run=dry_run))
    elif command == "build-ax-probe":
        build_probe(settings, log, runner=runner, dry_run=dry_run)
    elif command == "smoke":
        smoke(settings, log, runner=runner, dry_run=dry_run, helper=run.helper)
    elif command == "sync":
        run.guarded(lambda: deployer.sync(log, dry_run=dry_run))
    elif command == "update-grammar":
        run.guarded(lambda: assets.update_grammar(log, dry_run=dry_run))
    elif command in ("update-assets", "update-rime-ice", "update-dicts"):
        # update-rime-ice: framework archive, then the dictionary overlay; update-dicts: overlay only.
        run.guarded(lambda: assets.update_sources(log, dry_run=dry_run, fetch_framework=command != "update-dicts"))
    elif command == "ensure-prereqs":
        run.prereqs()
    elif command == "bootstrap":
        _bootstrap(run)
    elif command == "check-squirrel-patch":
        run.guarded(run.check_squirrel_patch)
    elif command in ("install-agent", "uninstall-agent", "logs", "cutover-runbook", *HELPER_ACTIONS):
        _helper_command(command, run)
    else:
        _update(run)


def _helper_command(command: str, run: _Run) -> None:
    helper = run.require_helper()
    if helper is None:
        return
    log, dry_run = run.log, run.dry_run
    if command == "install-agent":
        # The explicit command repairs: it always unloads and reloads, as legacy install_agent did.
        run.guarded(lambda: helper.install_agent(log, dry_run=dry_run, force=True))
    elif command == "uninstall-agent":
        run.guarded(lambda: helper.uninstall_agent(log, dry_run=dry_run))
    elif command == "logs":
        run.guarded(lambda: helper.logs(log, lines=run.log_lines))
    elif command == "cutover-runbook":
        helper.cutover_runbook(log)
    else:
        run.guarded(lambda: helper.control(command, log, dry_run=dry_run))


def _run_plan(run: _Run, steps: Sequence[tuple[Any, ...]], *, stop_on_failure: bool) -> None:
    """Execute ordered ``(fn, guarded, nonfatal, record_key, requires_key, skip_note)`` steps."""
    outcomes: dict[str, bool] = {}
    for action, guarded, nonfatal, record_key, requires_key, skip_note in steps:
        if requires_key is not None and not outcomes.get(requires_key, False):
            if skip_note:
                run.log.act(skip_note, changed=False)
            continue
        ok = run.guarded(lambda fn=action: fn(run)) if guarded else bool(action(run))
        if record_key is not None:
            outcomes[record_key] = ok
        if not ok and not nonfatal and stop_on_failure and not run.dry_run:
            return


def _first_composition(run: _Run) -> None:
    if not Path(run.settings.source_dir).is_dir():
        run.log.act(f"no composed source tree at {run.settings.source_dir}; composing it first", changed=False)
        run.assets.update_sources(run.log, dry_run=run.dry_run)


def _deploy_step(run: _Run, *, with_smoke: bool) -> None:
    if run.dry_run and not Path(run.settings.source_dir).is_dir():
        run.log.act("smoke and deploy run after the first composition" if with_smoke else "deploy runs after the first composition", changed=False)
        return
    if with_smoke:
        smoke(run.settings, run.log, runner=run.runner, dry_run=run.dry_run, helper=run.helper)
    run.deployer.sync(run.log, dry_run=run.dry_run)


def _update(run: _Run) -> None:
    _run_plan(run, (
        (lambda r: r.prereqs(), False, False, None, None, None),
        (lambda r: r.assets.update_sources(r.log, dry_run=r.dry_run), True, False, None, None, None),
        (lambda r: r.helper_ready(), False, False, "helper_ok", None, None),
        (lambda r: r.assets.update_grammar(r.log, dry_run=r.dry_run), True, False, None, None, None),
        (lambda r: build_probe(r.settings, r.log, runner=r.runner, dry_run=r.dry_run), True, False, None, None, None),
        (lambda r: _deploy_step(r, with_smoke=True), True, False, None, None, None),
        (lambda r: r.assets.housekeep(r.log, dry_run=r.dry_run), True, False, None, None, None),
        (lambda r: r.install_agent(), False, False, None, "helper_ok",
         "helper: LaunchAgent left as it was (its interpreter check failed)"),
    ), stop_on_failure=False)


def _bootstrap(run: _Run) -> None:
    _run_plan(run, (
        (lambda r: r.prereqs(), False, False, None, None, None),
        (lambda r: r.doctor_report(), True, True, None, None, None),
        (lambda r: r.helper_ready(), False, False, None, None, None),
        (_first_composition, True, False, None, None, None),
        (lambda r: r.assets.update_grammar(r.log, dry_run=r.dry_run), True, False, None, None, None),
        (lambda r: build_probe(r.settings, r.log, runner=r.runner, dry_run=r.dry_run), True, False, None, None, None),
        (lambda r: _deploy_step(r, with_smoke=False), True, False, None, None, None),
        (lambda r: r.install_agent(), False, False, None, None, None),
    ), stop_on_failure=True)


def phase_result(log: StepLog, *, dry_run: bool) -> dict[str, Any]:
    """Map a step log onto the mactrl phase result fields (``log.exit_code`` wins when set)."""
    if log.failures or log.exit_code:
        return {"status": "failed", "message": "; ".join(log.failures), "actions": log.actions,
                "warnings": log.warnings, "exit_code": log.exit_code or 1}
    status = "changed" if log.changed and not dry_run else "ok"
    return {"status": status, "message": "", "actions": log.actions, "warnings": log.warnings, "exit_code": 0}


def run_rime_phase(
    profile: Any, *, dry_run: bool = False, runner: Runner | None = None, command: str = "update",
    settings: RimeSettings | Path | str | None = None, transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None, signal_fn: SignalFn = os.kill,
    sleep: Callable[[float], None] = time.sleep, installer: Installer | None = None, brew: str | None = None,
) -> Mapping[str, Any]:
    """Phase entry: skipped unless the ``rime`` module is enabled; otherwise run ``command``."""
    if "rime" not in (getattr(profile, "enabled_modules", None) or ()):
        return {"status": "skipped", "message": "The rime module is not enabled."}
    try:
        resolved = resolve_settings(profile, settings)
    except (ValueError, ResourceError) as exc:
        return {"status": "failed", "message": str(exc), "exit_code": 1}
    resolved_brew = brew if brew is not None else default_brew()
    log = run_rime_command(command, resolved, dry_run=dry_run, runner=runner or run_argv, transport=transport,
                           resolver=resolver, signal_fn=signal_fn, sleep=sleep,
                           installer=installer or profile_installer(profile, runner, brew=resolved_brew),
                           brew=resolved_brew)
    return phase_result(log, dry_run=dry_run)
