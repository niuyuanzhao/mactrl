"""Resident rerank helper lifecycle: LaunchAgent install/uninstall, start/stop/restart/status, logs.

Legacy parity (``context-pinyinctl.sh`` plus ``run-helper.sh``): with the LaunchAgent plist
present, launchd owns the helper; ``stop`` unloads the job (``launchctl kill`` would only make
KeepAlive respawn it) and ``start`` loads it again, or kickstarts an already loaded job. Without
the plist, the commands manage a helper started in the background and recorded in
``helper.pid``. Every external command goes through the injected runner, every signal through
the injected ``signal_fn``, and the background start through the injected ``spawn``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import time
from typing import Protocol

from mpcore.fs import read_tail_lines, write_file_locked
from mpcore.launchd import LaunchdAdapter, PrivilegedStep, ServiceSpec, render_runbook
from mpcore.paths import state_dir as _core_state_dir
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction, ResourceItem

from .rime_assets import StepLog
from .rime_backends import DEFAULT_GATEWAY_URL
from .rime_config import HelperSettings, RimeSettings
from .rime_daemon import DEFAULT_REQUEST_PATH, DEFAULT_RESPONSE_PATH, rerank_service_spec
from .rime_deploy import Runner, SignalFn, _cause, _ok

LAUNCHCTL = "/bin/launchctl"
HELPER_ACTIONS = ("start", "stop", "restart", "status")
DAEMON_MODULE = "rime_rerank.rime_daemon"
# Written into the agent's environment: a helper code change alters the plist, so an update
# reloads the agent exactly when its definition or its code changed.
CODE_DIGEST_ENV = "MP_RIME_HELPER_CODE"
CODE_DIGEST_FILE = "helper-code.sha256"
DAEMON_ENV_PREFIX = "RIME_CONTEXT_RERANK_"
_HELPER_CODE = ("rime_daemon.py", "rime_backends.py", "rime_protocol.py", "rime_catalog/zh-Hans.json")
_LAUNCHCTL_TIMEOUT_S = 30.0
_PROBE_TIMEOUT_S = 10.0
_IMPORT_TIMEOUT_S = 60.0
# run-helper.sh stop_existing: SIGTERM, five 0.4 s checks, then SIGKILL; daemon start waits 1 s.
_TERM_CHECKS = 5
_TERM_CHECK_S = 0.4
_START_SETTLE_S = 1.0
_UNLOAD_CHECKS = 40
_UNLOAD_CHECK_S = 0.25
_TAIL_BYTES_PER_LINE = 4096


class HelperNotDeclared(RuntimeError):
    """The Rime settings have no ``helper`` section, so the resident helper is not managed."""


class Spawned(Protocol):
    """What a background start returns: the child PID and a non-blocking exit check."""

    pid: int

    def poll(self) -> int | None: ...


Spawn = Callable[[Sequence[str], Path, Mapping[str, str]], Spawned]


def spawn_detached(argv: Sequence[str], log_path: Path, env: Mapping[str, str]) -> subprocess.Popen[bytes]:
    """Start argv in a new session, stdin closed, stdout and stderr appended to ``log_path``."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        # Deliberately detached: the helper outlives the mactrl process that starts it.
        return subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT,
                                env=dict(env), close_fds=True, start_new_session=True)
    finally:
        os.close(fd)


def helper_code_digest(package_dir: Path = Path(__file__).parent) -> str:
    """Short SHA-256 over the helper's modules and catalog (names and bytes), stable across runs."""
    digest = sha256()
    for name in _HELPER_CODE:
        digest.update(name.encode("utf-8") + b"\0")
        try:
            digest.update((package_dir / name).read_bytes())
        except FileNotFoundError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def _status(result: ProcessResult) -> int:
    return result.returncode if not result.timed_out and result.returncode and result.returncode > 0 else 1


def _executable(path: str | None) -> bool:
    return path is not None and Path(path).is_file() and os.access(path, os.X_OK)


def legacy_ax_probe_path(
    home: Path | None = None,
    *,
    legacy_labels: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Locate a legacy pre-consolidation context-probe binary beside the platform state root.

    Searches explicit ``legacy_labels``, ``RIME_LEGACY_AGENT_LABEL`` from ``env``, and any sibling
    ``*rime-context-rerank/bin/context-probe`` directory under the state root's parent without
    hardcoding any personal bundle identifier.
    """
    source = os.environ if env is None else env
    state_root = _core_state_dir(env=source, home=home)
    app_support = state_root.parent
    candidates: list[str] = []
    env_label = (source.get("RIME_LEGACY_AGENT_LABEL") or "").strip()
    if env_label:
        candidates.append(env_label)
    for label in legacy_labels:
        clean = str(label).strip()
        if clean and clean not in candidates:
            candidates.append(clean)
    for label in candidates:
        probe = app_support / label / "bin" / "context-probe"
        if _executable(str(probe)):
            return probe
    if app_support.is_dir():
        for entry in sorted(app_support.iterdir()):
            if entry.resolve() == state_root.resolve() or not entry.is_dir():
                continue
            if not entry.name.endswith("rime-context-rerank"):
                continue
            probe = entry / "bin" / "context-probe"
            if _executable(str(probe)):
                return probe
    return None


def migrate_legacy_ax_probe(
    target: Path,
    *,
    home: Path | None = None,
    legacy_labels: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> bool:
    """Copy an executable legacy context-probe binary into ``target`` when ``target`` is missing."""
    if _executable(str(target)):
        return False
    legacy = legacy_ax_probe_path(home=home, legacy_labels=legacy_labels, env=env)
    if legacy is None or not _executable(str(legacy)):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.migrate.tmp")
    shutil.copy2(legacy, tmp)
    tmp.chmod(0o755)
    os.replace(tmp, target)
    return True


class RimeHelper:
    """Side-effecting helper control for one declared ``helper`` section."""

    def __init__(
        self, settings: RimeSettings, *, runner: Runner = run_argv, signal_fn: SignalFn = os.kill,
        sleep: Callable[[float], None] = time.sleep, spawn: Spawn = spawn_detached, uid: int | None = None,
        environ: Mapping[str, str] | None = None, launchctl: str = LAUNCHCTL,
    ) -> None:
        if settings.helper is None:
            raise HelperNotDeclared("The Rime settings declare no helper section; the resident helper is not managed.")
        self.settings = settings
        self.helper: HelperSettings = settings.helper
        self._runner = runner
        self._signal = signal_fn
        self._sleep = sleep
        self._spawn = spawn
        self._uid = os.getuid() if uid is None else uid
        self._environ = dict(os.environ if environ is None else environ)
        self._launchctl = launchctl
        state = Path(self.helper.state_dir)
        self.log_path, self.pid_path = state / "helper.log", state / "helper.pid"
        self.code_digest_path = state / CODE_DIGEST_FILE
        self.plist_path = Path(self.helper.plist_dir) / f"{self.helper.label}.plist"
        self.domain = f"gui/{self._uid}"
        self.target = f"{self.domain}/{self.helper.label}"

    # -- declaration ---------------------------------------------------------------------

    def service_spec(self) -> ServiceSpec:
        """The LaunchAgent: RunAtLoad, KeepAlive, Interactive, ThrottleInterval, log to ``helper.log``."""
        from mpcore.paths import brew_prefix as _core_brew_prefix, profile_env_vars

        helper = self.helper
        home_dir = self._environ.get("HOME") or str(Path.home())
        local_bin = str(Path(home_dir) / ".local" / "bin")
        brew = _core_brew_prefix(env=self._environ, home=home_dir)
        profile_vars = profile_env_vars(env=self._environ, home=home_dir)
        default_env = {
            **profile_vars,
            "HOME": home_dir,
            "LANG": "en_US.UTF-8",
            "PATH": f"{local_bin}:{brew / 'bin'}:{brew / 'sbin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        }
        return rerank_service_spec(
            label=helper.label, anchor=helper.anchor, python=helper.python,
            input_path=helper.request_path or DEFAULT_REQUEST_PATH,
            output_path=helper.response_path or DEFAULT_RESPONSE_PATH, backend=helper.backend,
            gateway_url=helper.gateway_url or DEFAULT_GATEWAY_URL, log_path=str(self.log_path),
            ax_binary=self.settings.ax_probe, verbose=helper.verbose, throttle_interval=helper.throttle_interval,
            environment={**default_env, **helper.environment},
        )

    def daemon_argv(self) -> list[str]:
        """The helper command without the TCC anchor (what a background start runs)."""
        arguments = self.service_spec().program_arguments
        return arguments[arguments.index("--") + 1:] if self.helper.anchor is not None else list(arguments)

    def environment(self) -> dict[str, str]:
        """The caller's environment plus the declared helper environment (for example PYTHONPATH).

        The daemon reads ``RIME_CONTEXT_RERANK_*`` as defaults; inherited ones are dropped so the
        settings alone decide the helper (a launchd agent likewise sees only its plist environment).
        """
        inherited = {key: value for key, value in self._environ.items() if not key.startswith(DAEMON_ENV_PREFIX)}
        return {**inherited, **self.helper.environment}

    def adapter(self) -> LaunchdAdapter:
        """launchd adapter owning this label and its retired labels; the helper always reloads."""
        helper = self.helper
        return LaunchdAdapter(
            helper.plist_dir, runner=self._runner, uid=self._uid, managed_labels=[helper.label, *helper.retired_labels],
            anchor_executables=[helper.anchor] if helper.anchor else [], force_reload=[helper.label],
            launchctl_bin=self._launchctl, sleep=self._sleep,
        )

    def agent_installed(self) -> bool:
        """Legacy ``agent_installed``: the plist file exists."""
        return self.plist_path.is_file()

    # -- checks ---------------------------------------------------------------------------

    def prepare(self, log: StepLog, *, dry_run: bool) -> None:
        """Create the helper state directory (the legacy runtime sync; the code is the installed package)."""
        state = Path(self.helper.state_dir)
        if state.is_dir():
            log.act(f"helper state directory: {state}", changed=False)
        elif dry_run:
            log.act(f"create helper state directory {state}", changed=False)
        else:
            state.mkdir(parents=True)
            log.act(f"created helper state directory {state}")

    def check_python(self, log: StepLog, *, dry_run: bool) -> bool:
        """Legacy ``check_managed_python``: the helper interpreter exists and imports the helper."""
        python = self.helper.python
        if dry_run:
            log.act(f"check that {python} imports {DAEMON_MODULE}", changed=False)
            return True
        if not _executable(python):
            log.failures.append(f"helper Python missing: {python}")
            return False
        result = self._runner([python, "-c", f"import json, urllib.request, {DAEMON_MODULE}"],
                              timeout=_IMPORT_TIMEOUT_S, env=self.environment())
        if not _ok(result):
            log.failures.append(f"helper Python {python} cannot import {DAEMON_MODULE} ({_cause(result)}); install "
                                "the integrations package or declare helper.environment PYTHONPATH")
            return False
        log.act(f"ok helper Python: {python}", changed=False)
        return True

    def doctor(self, log: StepLog) -> None:
        """Legacy ``run-helper.sh doctor``: Python and imports, AX probe, IPC directories, running PID."""
        if self.check_python(log, dry_run=False):
            log.act(f"ok python imports: {DAEMON_MODULE}", changed=False)
        probe = self.settings.ax_probe
        if probe is not None:
            if _executable(probe):
                log.act(f"ok ax probe: {probe}", changed=False)
            else:
                log.failures.append(f"missing ax probe: {probe}")
        helper = self.helper
        directories = {str(Path(path).parent) for path in (helper.request_path or DEFAULT_REQUEST_PATH,
                                                            helper.response_path or DEFAULT_RESPONSE_PATH)}
        unwritable = sorted(path for path in directories if not os.access(path, os.W_OK))
        if unwritable:
            log.failures.append("ipc directory is not writable: " + ", ".join(unwritable))
        else:
            log.act("ok ipc directory writable: " + ", ".join(sorted(directories)), changed=False)
        pid = self.helper_pid()
        log.act(f"ok helper running: pid={pid}" if pid is not None else "helper not running", changed=False)

    # -- process table --------------------------------------------------------------------

    def _alive(self, pid: int) -> bool:
        try:
            self._signal(pid, 0)
        except OSError:
            return False
        return True

    def _runs_helper(self, pid: int) -> bool:
        # A stale pidfile may name a reused PID; only a process running the helper module counts.
        result = self._runner(["ps", "-o", "command=", "-p", str(pid)], timeout=_PROBE_TIMEOUT_S)
        return _ok(result) and DAEMON_MODULE in result.stdout.decode("utf-8", errors="replace")

    def _pidfile_pid(self) -> int | None:
        try:
            text = self.pid_path.read_text(encoding="ascii").strip()
        except (FileNotFoundError, UnicodeDecodeError, IsADirectoryError):
            return None
        if not text.isdigit() or int(text) <= 0 or int(text) == os.getpid():
            return None
        pid = int(text)
        return pid if self._alive(pid) and self._runs_helper(pid) else None

    def helper_pid(self, *, launchd_fallback: bool = True) -> int | None:
        """Legacy ``helper_pid``: the live pidfile helper, else the PID launchd reports for the label."""
        pid = self._pidfile_pid()
        if pid is not None or not launchd_fallback:
            return pid
        try:
            pid = self.adapter().running_pid(self.helper.label)
        except RuntimeError:
            return None
        return pid if pid is not None and pid != os.getpid() and self._alive(pid) else None

    def _terminate(self, pid: int, log: StepLog) -> None:
        try:
            self._signal(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        for _ in range(_TERM_CHECKS):
            if not self._alive(pid):
                return
            self._sleep(_TERM_CHECK_S)
        if self._alive(pid):
            log.warnings.append(f"Helper pid={pid} did not exit after SIGTERM; sent SIGKILL.")
            try:
                self._signal(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def stop_unmanaged(self, log: StepLog, *, dry_run: bool, launchd_fallback: bool = True) -> None:
        """Legacy ``stop_existing``: stop the helper PID (SIGTERM, SIGKILL after 2 s) and drop the pidfile."""
        pid = self.helper_pid(launchd_fallback=launchd_fallback)
        if dry_run:
            if pid is not None:
                log.act(f"stop helper pid={pid} (SIGTERM, SIGKILL after 2 s)", changed=False)
            return
        if pid is not None:
            log.act(f"Stopping helper pid={pid}")
            self._terminate(pid, log)
        self.pid_path.unlink(missing_ok=True)

    def start_unmanaged(self, log: StepLog, *, dry_run: bool) -> None:
        """Legacy ``run-helper.sh daemon``: stop any helper, start one in the background, check after 1 s."""
        self.stop_unmanaged(log, dry_run=dry_run)
        argv = self.daemon_argv()
        log.act("Helper starting (background).", changed=False)
        helper = self.helper
        for line in (f"  backend : {helper.backend}",
                     f"  request : {helper.request_path or DEFAULT_REQUEST_PATH}",
                     f"  response: {helper.response_path or DEFAULT_RESPONSE_PATH}",
                     f"  ax bin  : {self.settings.ax_probe or '-'}",
                     f"  log     : {self.log_path}", f"  pidfile : {self.pid_path}", f"  python  : {helper.python}"):
            log.act(line, changed=False)
        if not _executable(self.settings.ax_probe):
            log.warnings.append("AX probe binary missing; AX will be skipped.")
        if not _executable(helper.python):
            log.failures.append(f"Managed Python missing: {helper.python}")
            return
        if dry_run:
            log.act(f"{shlex.join(argv)} >> {shlex.quote(str(self.log_path))} 2>&1 &", changed=False)
            return
        Path(helper.state_dir).mkdir(parents=True, exist_ok=True)
        child = self._spawn(argv, self.log_path, self.environment())
        write_file_locked(self.pid_path, f"{child.pid}\n".encode("ascii"), file_mode=0o644)
        self._sleep(_START_SETTLE_S)
        if child.poll() is None and self._alive(child.pid):
            log.act(f"Helper running pid={child.pid}")
            return
        self.pid_path.unlink(missing_ok=True)
        log.failures.append(f"Helper failed to start; check {self.log_path}")

    # -- launchd --------------------------------------------------------------------------

    def _loaded(self) -> bool:
        # Legacy: `launchctl print ... >/dev/null 2>&1 && loaded=1`; any failure reads as not loaded.
        try:
            return self.adapter().is_loaded(self.helper.label)
        except RuntimeError:
            return False

    def _launchctl_step(self, log: StepLog, args: Sequence[str], *, dry_run: bool, echo: bool = False) -> bool:
        """Run one launchctl command; a failure records its message and exit status (legacy ``set -e``)."""
        argv = [self._launchctl, *args]
        if dry_run:
            log.act(shlex.join(argv), changed=False)
            return True
        result = self._runner(argv, timeout=_LAUNCHCTL_TIMEOUT_S)
        output = result.stdout.decode("utf-8", errors="replace").rstrip("\n")
        if echo and output:
            log.act(output, changed=False)
        if _ok(result):
            if not echo:
                log.act(shlex.join(argv))
            return True
        log.failures.append(f"{shlex.join(argv)} failed ({_cause(result)})")
        log.exit_code = _status(result)
        return False

    def _load(self, log: StepLog, *, dry_run: bool) -> None:
        # enable first: launchd refuses to bootstrap a service that was `launchctl disable`d.
        if self._launchctl_step(log, ["enable", self.target], dry_run=dry_run):
            self._launchctl_step(log, ["bootstrap", self.domain, str(self.plist_path)], dry_run=dry_run)

    def _wait_unloaded(self, log: StepLog) -> None:
        for _ in range(_UNLOAD_CHECKS):
            if not self._loaded():
                return
            self._sleep(_UNLOAD_CHECK_S)
        log.warnings.append(f"{self.target} is still loaded after bootout")

    def install_agent(self, log: StepLog, *, dry_run: bool, force: bool = True) -> None:
        """Legacy ``install_agent``: retire old labels, stop a pidfile helper, write and (re)load the agent.

        ``force`` (the explicit ``install-agent`` command) always unloads and reloads, as legacy did.
        Without it (``update`` and ``bootstrap``) an agent whose plist, code digest, loaded
        arguments and running state already match is left alone and reported unchanged.
        """
        helper = self.helper
        if dry_run:
            for label in helper.retired_labels:
                log.act(f"retire LaunchAgent {label} if it is installed or loaded", changed=False)
            log.act(f"write {self.plist_path} and {'reload' if force else 'reload when changed'} {self.target}",
                    changed=False)
            return
        self.prepare(log, dry_run=False)
        if self.settings.ax_probe and not _executable(self.settings.ax_probe):
            home_dir = Path(self._environ["HOME"]) if self._environ.get("HOME") else None
            if migrate_legacy_ax_probe(
                Path(self.settings.ax_probe),
                home=home_dir,
                legacy_labels=helper.retired_labels,
                env=self._environ,
            ):
                log.act(f"migrated legacy AX probe to {self.settings.ax_probe}")
        adapter = self.adapter()
        for label in helper.retired_labels:
            if (Path(helper.plist_dir) / f"{label}.plist").exists() or adapter.is_loaded(label):
                adapter.apply_action(PlanAction(op="remove", id=label, reason="retired rerank helper label"))
                log.act(f"retired LaunchAgent {label}")
        # Two helpers must never answer the same request files: stop one started without launchd.
        self.stop_unmanaged(log, dry_run=False, launchd_fallback=False)
        spec = self.service_spec()
        current_digest = helper_code_digest()
        try:
            recorded_digest = self.code_digest_path.read_text(encoding="utf-8").strip()
        except OSError:
            recorded_digest = ""
        if (
            not force
            and recorded_digest == current_digest
            and adapter.verify([ResourceItem(id=helper.label, desired_state=spec, managed=True)])
        ):
            log.act(f"LaunchAgent current: {self.plist_path}", changed=False)
            return
        Path(helper.plist_dir).mkdir(parents=True, exist_ok=True)
        self._runner([self._launchctl, "enable", self.target], timeout=_LAUNCHCTL_TIMEOUT_S)
        adapter.apply_action(PlanAction(op="update", id=helper.label, reason="install-agent", payload=spec))
        if not adapter.is_loaded(helper.label):
            raise RuntimeError(f"LaunchAgent is not loaded after bootstrap: {self.target}")
        write_file_locked(self.code_digest_path, (current_digest + "\n").encode("utf-8"), file_mode=0o644)
        log.act(f"Installed and loaded LaunchAgent: {self.plist_path}")

    def cutover_steps(self) -> list[PrivilegedStep]:
        """Operator steps that retire each older agent before this one loads (rendered, never run)."""
        steps: list[PrivilegedStep] = []
        for label in self.helper.retired_labels:
            target = f"{self.domain}/{label}"
            plist = Path(self.helper.plist_dir) / f"{label}.plist"
            steps += [
                PrivilegedStep((self._launchctl, "bootout", target),
                               f"unload the retired helper {label}; not loaded is fine", allow_failure=True),
                PrivilegedStep((self._launchctl, "print", target),
                               f"wait until {label} has left {self.domain}", repeat_until_failure=True),
                PrivilegedStep(("/bin/rm", "-f", str(plist)), f"delete {plist} so login does not reload it"),
            ]
        steps += [
            PrivilegedStep(("/usr/bin/pgrep", "-fl", "rerank.cli --watch"),
                           "list a legacy helper started outside launchd; stop any listed PID with its "
                           "run-helper.sh stop before continuing (nothing listed is the expected result)",
                           allow_failure=True),
            PrivilegedStep(("mactrl", "rime", "install-agent"),
                           f"load {self.helper.label}, the only helper answering the request files"),
        ]
        return steps

    def cutover_runbook(self, log: StepLog) -> None:
        """Print the cutover steps as reviewable shell lines; nothing is executed."""
        log.act(render_runbook(self.cutover_steps()), changed=False)

    def uninstall_agent(self, log: StepLog, *, dry_run: bool) -> None:
        """Legacy ``uninstall_agent``: unload the job (failures tolerated) and delete the plist."""
        if dry_run:
            log.act(f"{shlex.join([self._launchctl, 'bootout', self.target])}; remove {self.plist_path}",
                    changed=False)
            return
        try:
            self.adapter().apply_action(PlanAction(op="remove", id=self.helper.label, reason="uninstall-agent"))
        except RuntimeError as exc:
            log.warnings.append(f"{exc}; plist removed anyway")
            self.plist_path.unlink(missing_ok=True)
        log.act(f"Uninstalled LaunchAgent: {self.plist_path}")

    def control(self, action: str, log: StepLog, *, dry_run: bool) -> None:
        """``start``, ``stop``, ``restart`` or ``status`` with legacy semantics for both helper modes."""
        if action not in HELPER_ACTIONS:
            raise ValueError(f"Unknown helper action {action!r}; expected one of {', '.join(HELPER_ACTIONS)}.")
        if self.agent_installed():
            self._control_agent(action, log, dry_run=dry_run)
        else:
            self._control_unmanaged(action, log, dry_run=dry_run)

    def _control_agent(self, action: str, log: StepLog, *, dry_run: bool) -> None:
        if action == "status":
            self._launchctl_step(log, ["print", self.target], dry_run=dry_run, echo=True)
            return
        loaded = self._loaded()
        if action == "start":
            if loaded:
                self._launchctl_step(log, ["kickstart", self.target], dry_run=dry_run)
            else:
                self._load(log, dry_run=dry_run)
        elif action == "stop":
            if not loaded:
                log.act(f"LaunchAgent is not loaded: {self.helper.label}", changed=False)
            elif self._launchctl_step(log, ["bootout", self.domain, str(self.plist_path)], dry_run=dry_run) \
                    and not dry_run:
                self._wait_unloaded(log)
            # bootout never reaches a helper started outside launchd; stop that one too.
            self.stop_unmanaged(log, dry_run=dry_run, launchd_fallback=False)
        elif loaded:  # restart
            if dry_run:
                log.act(f"restart {self.target} (SIGHUP to a running anchor, else kickstart)", changed=False)
            else:
                log.act(f"restarted {self.target} via {self.adapter().restart(self.helper.label)}")
        else:
            self._load(log, dry_run=dry_run)

    def _control_unmanaged(self, action: str, log: StepLog, *, dry_run: bool) -> None:
        if action == "status":
            if dry_run:
                log.act(f"check {self.pid_path} and {self.target} for a running helper", changed=False)
                return
            pid = self.helper_pid()
            if pid is not None:
                log.act(f"Helper running pid={pid}", changed=False)
            else:
                log.act("Helper not running", changed=False)
                log.exit_code = 1
            return
        if action in ("stop", "restart"):
            self.stop_unmanaged(log, dry_run=dry_run)
            log.act("Stopped.", changed=False)
        if action in ("start", "restart"):
            self.start_unmanaged(log, dry_run=dry_run)

    def logs(self, log: StepLog, *, lines: int | None = None) -> None:
        """Legacy ``logs``: name the log file and print its last lines (80 by default)."""
        count = lines or self.helper.log_lines
        log.act(f"Helper log: {self.log_path}", changed=False)
        try:
            tail = read_tail_lines(self.log_path, max_bytes=count * _TAIL_BYTES_PER_LINE, max_lines=count)
        except FileNotFoundError:
            log.act("Log file does not exist yet.", changed=False)
            return
        if tail:
            log.act("\n".join(tail), changed=False)
