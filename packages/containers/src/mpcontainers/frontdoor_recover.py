"""Frontdoor cold-holding autorecovery monitor and its LaunchAgent CLI."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.fs import ensure_local, read_tail_lines
from mpcore.process import ProcessResult, run_argv
from mpcore.resource import ResourceError

from .compose import OrbStackAdapter
from .runtime import orbstack_vm_owner
from .specs import _PROJECT_NAME, _SELECTOR, positive_finite

_ArgvRunner = Callable[[Sequence[str]], ProcessResult]
_RecoverCallback = Callable[[dict[str, Any]], Any]
_STOP_EVIDENCE = re.compile(r"Received signal|stop requested|\[VM\] stopped")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# A running Homebrew command may be upgrading OrbStack, which stops the VM on purpose.
DEFAULT_BUSY_MARKERS = ("Library/Homebrew/brew.rb",)


class FrontdoorRecoverConfig(BaseModel):
    """Configuration for cold-holding frontdoor and OrbStack autorecovery."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_name: str = Field(default="mactrl-gateway")
    service: str = Field(default="frontdoor")
    docker_context: str = Field(default="orbstack")
    autostart_orbstack: bool = True
    stopped_threshold: int = Field(default=2, ge=1)
    poll_interval_seconds: float = 20.0
    retry_after_failure_seconds: float = 120.0
    update_lock_path: Path | None = None
    deploy_state_dir: Path | None = None
    allow_cli_fallback: bool = True
    start_timeout_seconds: float = 90.0
    gui_start_wait_seconds: float = 25.0
    orbstack_log_dir: Path | None = None
    orbstack_app: str = "/Applications/OrbStack.app"
    busy_process_markers: tuple[str, ...] = DEFAULT_BUSY_MARKERS

    @field_validator("busy_process_markers")
    @classmethod
    def _validate_markers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not marker.strip() or "\0" in marker for marker in value):
            raise ValueError("Busy process markers must be nonempty and contain no NUL.")
        return value

    @field_validator("service", "docker_context")
    @classmethod
    def _validate_identifiers(cls, value: str) -> str:
        if not isinstance(value, str) or not _SELECTOR.fullmatch(value):
            raise ValueError("Invalid Compose service or Docker context identifier.")
        return value

    @field_validator("project_name")
    @classmethod
    def _validate_project(cls, value: str) -> str:
        if not isinstance(value, str) or not _PROJECT_NAME.fullmatch(value):
            raise ValueError("Invalid Compose project name.")
        return value

    @field_validator("poll_interval_seconds", "retry_after_failure_seconds", "start_timeout_seconds",
                     "gui_start_wait_seconds")
    @classmethod
    def _validate_intervals(cls, value: float, info) -> float:
        return positive_finite(value, info.field_name)

    @field_validator("update_lock_path", "deploy_state_dir", "orbstack_log_dir", mode="before")
    @classmethod
    def _validate_paths(cls, value: object) -> object:
        if isinstance(value, (str, Path)) and "\0" in str(value):
            raise ValueError("Paths must not contain NUL bytes.")
        return value


def _blank(value: object) -> bool:
    return value in (None, "", "-")


_PRE_REPLACE_PHASES = frozenset({"prepared", "holding", "draining", "sealed", "drain_failed"})


def _is_cold_holding(payload: dict[str, Any]) -> bool:
    """Holding with no release owner and no bound worker generation: the restart shape, never a deployment."""
    generation = payload.get("worker_generation", payload.get("worker_boot"))
    return payload.get("state") == "holding" and _blank(payload.get("owner")) and _blank(generation)


def _pid_alive(pid: object) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_orphaned_holding(payload: dict[str, Any], deploy_state_dir: Path | None) -> bool:
    """True when frontdoor is held with a non-blank owner whose release observer is provably dead."""
    if deploy_state_dir is None:
        return False
    owner = payload.get("owner")
    if payload.get("state") != "holding" or _blank(owner):
        return False
    # If an active observer holds observer.lock, never touch its hold.
    if lock_held(deploy_state_dir / "observer.lock"):
        return False
    tx_path = deploy_state_dir / "transaction.json"
    if not tx_path.is_file():
        return False
    try:
        record = json.loads(tx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    if record.get("owner") != owner:
        return False
    if record.get("phase") not in _PRE_REPLACE_PHASES:
        return False
    observer_pid = record.get("observer_pid")
    if observer_pid is not None and _pid_alive(observer_pid):
        return False
    return True


def lock_held(path: Path) -> bool:
    """True when another process holds an exclusive flock on path; a stale or absent file is not held."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        return exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def busy_process(markers: Sequence[str], runner: _ArgvRunner, *, own_pid: int | None = None) -> str | None:
    """Command line of the first other process containing a marker; a failed listing counts as busy."""
    if not markers:
        return None
    try:
        listing = runner(["/bin/ps", "-axww", "-o", "pid=,command="])
    except OSError as exc:
        return f"process list unavailable (errno {exc.errno})"
    if listing.timed_out or listing.returncode != 0:
        return "process list unavailable"
    me = os.getpid() if own_pid is None else own_pid
    for line in listing.stdout.decode("utf-8", errors="replace").splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and int(pid) != me and any(marker in command for marker in markers):
            return command.strip()[:200]
    return None


def last_stop_evidence(log_dir: Path | None, *, lines: int = 3) -> str:
    """Most recent VM stop records from the OrbStack vmgr logs (metadata for the recovery log)."""
    if log_dir is None or not log_dir.is_dir():
        return ""
    found: list[str] = []
    for path in sorted(log_dir.glob("vmgr*.log")):
        try:
            tail = read_tail_lines(path, max_lines=200)
        except (OSError, ValueError):
            continue
        found += [_ANSI.sub("", line).strip() for line in tail if _STOP_EVIDENCE.search(_ANSI.sub("", line))]
    return " | ".join(found[-lines:])


class FrontdoorRecoveryMonitor:
    """Poll OrbStack and frontdoor control status and recover cold-holding states safely."""

    def __init__(
        self,
        config: FrontdoorRecoverConfig | None = None,
        *,
        runner: _ArgvRunner = partial(run_argv, timeout=15.0),
        recover_callback: _RecoverCallback | None = None,
        orbstack_adapter: OrbStackAdapter | None = None,
        update_in_progress: Callable[[], bool] | None = None,
    ) -> None:
        self._config = config if config is not None else FrontdoorRecoverConfig()
        self._runner = runner
        self._recover_callback = recover_callback
        self._orbstack = (
            orbstack_adapter
            if orbstack_adapter is not None
            else OrbStackAdapter(
                runner=runner,
                docker_context=self._config.docker_context,
                allow_cli_fallback=self._config.allow_cli_fallback,
                deadline_seconds=self._config.start_timeout_seconds,
                gui_wait_seconds=self._config.gui_start_wait_seconds,
                owner_probe=partial(orbstack_vm_owner, self._config.orbstack_app, runner=runner),
                app_path=self._config.orbstack_app,
            )
        )
        self._update_in_progress = update_in_progress
        self._consecutive_stopped = 0

    @property
    def consecutive_stopped(self) -> int:
        return self._consecutive_stopped

    def _update_active(self) -> bool:
        if self._config.update_lock_path is not None and lock_held(self._config.update_lock_path):
            return True
        if self._update_in_progress is not None:
            return bool(self._update_in_progress())
        return False

    def _query_orbctl_status(self) -> str:
        try:
            res = self._runner(["orbctl", "status"])
        except OSError:
            return "unknown"
        if res.timed_out or res.returncode != 0:
            return "unknown"
        state = res.stdout.decode("utf-8", errors="replace").strip()
        return state if state in ("Running", "Stopped") else "unknown"

    def _frontdoor_container(self, *, include_stopped: bool = False) -> str | None:
        argv = ["docker", "--context", self._config.docker_context, "ps"]
        if include_stopped:
            argv.extend(["--all", "--filter", "status=exited", "--filter", "status=created", "--filter", "status=dead"])
        argv.extend([
            "--quiet",
            "--filter", f"label=com.docker.compose.project={self._config.project_name}",
            "--filter", f"label=com.docker.compose.service={self._config.service}",
        ])
        try:
            res = self._runner(argv)
        except OSError:
            return None
        if res.timed_out or res.returncode != 0:
            return None
        ids = res.stdout.decode("utf-8", errors="replace").split()
        return ids[0] if len(ids) == 1 and re.fullmatch(r"[0-9a-f]{12,64}", ids[0]) else None

    def _query_frontdoor_status(self) -> dict[str, Any] | None:
        container = self._frontdoor_container()
        if container is None:
            return None
        argv = ["docker", "--context", self._config.docker_context, "exec", container, "/frontdoor", "ctl", "status"]
        try:
            res = self._runner(argv)
        except OSError:
            return None
        if res.timed_out or res.returncode != 0:
            return None
        try:
            data = json.loads(res.stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _outcome(self, orb_state: str, action: str, *, started: bool = False, front: dict[str, Any] | None = None,
                 recovered: bool = False, error: str | None = None, update_active: bool = False,
                 evidence: str = "", busy: str | None = None, owner: str | None = None) -> dict[str, Any]:
        outcome = {
            "orbstack_status": orb_state, "consecutive_stopped": self._consecutive_stopped,
            "update_active": update_active, "orbstack_started": started, "frontdoor_status": front,
            "recovered": recovered, "action": action, "error": error,
        }
        if evidence:
            outcome["last_stop_evidence"] = evidence
        if busy:
            outcome["busy_process"] = busy
        if owner:
            outcome["orbstack_owner"] = owner
        return outcome

    def poll_once(self) -> dict[str, Any]:
        """Execute one observation pass and trigger recovery only for verified cold-holding or sustained stop."""
        if self._update_active():
            self._consecutive_stopped = 0
            return self._outcome("skipped", "skipped_update_active", update_active=True)

        orb_state = self._query_orbctl_status()
        orb_started = False
        evidence = ""
        owner = None
        if orb_state == "Stopped":
            if not self._config.autostart_orbstack:
                self._consecutive_stopped = 0
                return self._outcome(orb_state, "orbstack_autostart_disabled")
            busy = busy_process(self._config.busy_process_markers, self._runner)
            if busy is not None:
                self._consecutive_stopped = 0
                return self._outcome(orb_state, "orbstack_stopped_update_running", busy=busy)
            self._consecutive_stopped += 1
            if self._consecutive_stopped < self._config.stopped_threshold:
                return self._outcome(orb_state, "orbstack_stopped_waiting")
            self._consecutive_stopped = 0
            evidence = last_stop_evidence(self._config.orbstack_log_dir)
            started = self._orbstack.ensure_started()
            orb_started = bool(started.app_running and started.docker_ready)
            owner = started.vm_owner
            if not orb_started:
                return self._outcome(orb_state, "orbstack_start_failed", evidence=evidence, owner=owner,
                                     error=started.detail or "OrbStack did not reach ready state.")
            orb_state = "Running"
        else:
            self._consecutive_stopped = 0

        report = partial(self._outcome, orb_state, started=orb_started, evidence=evidence, owner=owner)
        if orb_state != "Running":
            return report("orbstack_unknown")
        frontdoor_status = self._query_frontdoor_status()
        if frontdoor_status is None:
            stopped_id = self._frontdoor_container(include_stopped=True)
            if stopped_id is None:
                return report("frontdoor_unreachable")
            busy = busy_process(self._config.busy_process_markers, self._runner)
            if busy is not None:
                return report("frontdoor_stopped_update_running", busy=busy)
            stopped_status: dict[str, Any] = {
                "state": "exited", "container_id": stopped_id, "owner": "", "worker_boot": "",
            }
            if self._recover_callback is None:
                return report("frontdoor_stopped_no_callback", front=stopped_status)
            try:
                self._recover_callback(dict(stopped_status))
            except Exception as exc:
                return report("recover_failed", front=stopped_status, error=str(exc) or exc.__class__.__name__)
            return report("recovered", front=stopped_status, recovered=True)
        orphaned = _is_orphaned_holding(frontdoor_status, self._config.deploy_state_dir)
        if not _is_cold_holding(frontdoor_status) and not orphaned:
            return report("orbstack_started" if orb_started else "noop", front=frontdoor_status)
        if self._recover_callback is None:
            return report("orphaned_holding_no_callback" if orphaned else "cold_holding_no_callback",
                          front=frontdoor_status)
        payload = dict(frontdoor_status)
        if orphaned:
            payload["orphaned_owner"] = True
        try:
            self._recover_callback(payload)
        except Exception as exc:
            return report("recover_failed", front=frontdoor_status, error=str(exc) or exc.__class__.__name__)
        return report("recovered", front=frontdoor_status, recovered=True)


def notify(message: str, runner: _ArgvRunner) -> None:
    """Post a macOS user notification; quoting characters are removed from the message."""
    text = re.sub(r"[\"\\]", "", message)[:200]
    runner(["osascript", "-e", f'display notification "{text}" with title "Gateway frontdoor"'])


def _hydrate_profile(
    profile_path: Path,
    *,
    attempts: int = 3,
    retry_delay: float = 1.0,
    ensure_local_fn: Callable[..., bool] = ensure_local,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Hydrate a dataless iCloud config file in place via `ensure_local` (`brctl download`) with short retry."""
    last_exc: OSError | None = None
    for attempt in range(max(1, attempts)):
        try:
            ensure_local_fn(profile_path)
            return
        except OSError as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                sleep_fn(retry_delay)
    if last_exc is not None:
        raise last_exc


def _profile_recover(
    profile_path: Path,
    *,
    ensure_local_fn: Callable[..., bool] = ensure_local,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> _RecoverCallback:
    def recover(status: dict[str, Any]) -> None:
        from .cli import load_config_view
        from .lifecycle import ContainerManager
        from .settings import module_enabled, resolve_profile

        _hydrate_profile(profile_path, ensure_local_fn=ensure_local_fn, sleep_fn=sleep_fn)
        view = load_config_view(profile_path)
        if not module_enabled(view):
            raise RuntimeError("The container module is not enabled in the profile.")
        with ContainerManager(resolve_profile(view)) as manager:
            if status.get("orphaned_owner"):
                manager.frontdoor_recover(release_orphan=True)
            else:
                manager.frontdoor_recover()

    return recover


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mpcontainers.frontdoor_recover",
        description="Monitor OrbStack and recover cold-holding frontdoor ingress.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single poll iteration and print JSON status.")
    mode.add_argument("--loop", action="store_true", help="Poll continuously until interrupted or max iterations reached.")
    parser.add_argument("--profile", default=None, help="Machine profile used to run the frontdoor recovery.")
    parser.add_argument("--project", default="mactrl-gateway", help="Compose project of the frontdoor.")
    parser.add_argument("--service", default="frontdoor", help="Compose service name of the frontdoor.")
    parser.add_argument("--docker-context", default="orbstack", help="Docker CLI context name.")
    parser.add_argument("--interval", type=float, default=20.0, help="Loop poll interval in seconds.")
    parser.add_argument("--retry-delay", type=float, default=120.0, help="Delay after failed start or recovery.")
    parser.add_argument("--stopped-threshold", type=int, default=2, help="Consecutive Stopped polls before starting OrbStack.")
    parser.add_argument("--no-autostart", action="store_true", help="Disable OrbStack autostart.")
    parser.add_argument("--no-cli-fallback", action="store_true", help="Never fall back to orbctl start.")
    parser.add_argument("--update-lock", default=None, help="Lock file held by the machine update while it runs.")
    parser.add_argument("--deploy-state-dir", default=None,
                        help="Release coordinator state directory for orphaned-owner detection.")
    parser.add_argument("--orbstack-log-dir", default=None, help="OrbStack log directory for stop evidence.")
    parser.add_argument("--orbstack-app", default=None, help="OrbStack application bundle (default: profile or "
                        "/Applications/OrbStack.app).")
    parser.add_argument("--busy-process", action="append", default=[], metavar="MARKER",
                        help="Do not start OrbStack while a process command line contains MARKER; repeatable. "
                        "Homebrew is always included; with --profile, containers.legacy.update_processes too.")
    parser.add_argument("--max-iterations", type=int, default=0, help="Stop loop after N iterations (0 = unbounded).")
    return parser


def _default_runner(orbstack_app: str) -> _ArgvRunner:
    from .runtime import base_path

    env = dict(os.environ)
    env["PATH"] = base_path(Path.home(), orbstack_app, env.get("PATH", "/usr/bin:/bin"))
    return partial(run_argv, timeout=15.0, env=env)


def _profile_markers(
    profile_path: Path,
    home: Path,
    *,
    ensure_local_fn: Callable[..., bool] = ensure_local,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[str], str | None, Path | None]:
    """Legacy update commands, OrbStack app, and gateway deploy state dir declared in the profile."""
    from .cli import load_config_view
    from .settings import resolve_profile

    last_exc: Exception | None = None
    view = None
    for attempt in range(3):
        try:
            _hydrate_profile(profile_path, attempts=1, ensure_local_fn=ensure_local_fn, sleep_fn=sleep_fn)
            view = load_config_view(profile_path)
            break
        except OSError as exc:
            last_exc = exc
            if attempt < 2:
                sleep_fn(1.0)
        except ResourceError as exc:
            # Retry transient iCloud/I/O resource read errors, fail immediately on invalid syntax.
            cause = exc.__cause__
            if isinstance(cause, OSError) and attempt < 2:
                last_exc = exc
                sleep_fn(1.0)
                continue
            raise
    if view is None:
        assert last_exc is not None
        raise last_exc
    if view.containers is None:
        return [], None, None
    resolved = resolve_profile(view, home=home)
    markers = [
        str(home / item[2:]) if item.startswith("~/") else item
        for item in resolved.settings.legacy.update_processes
    ]
    deploy_dir: Path | None = None
    for stack in resolved.enabled_stacks:
        if resolved.frontdoor_service(stack.name) and stack.deploy_hook:
            deploy_dir = resolved.deploy_state_root / stack.name
            break
    return markers, resolved.settings.orbstack_app, deploy_dir


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: _ArgvRunner | None = None,
    recover_callback: _RecoverCallback | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    notifier: Callable[[str], None] | None = None,
    ensure_local_fn: Callable[..., bool] = ensure_local,
) -> int:
    """CLI entrypoint for `python -m mpcontainers.frontdoor_recover --once | --loop`."""
    args = _build_parser().parse_args(list(argv) if argv is not None else sys.argv[1:])
    markers, profile_app, profile_deploy_dir = list(DEFAULT_BUSY_MARKERS), None, None
    if args.profile:
        try:
            declared, profile_app, profile_deploy_dir = _profile_markers(
                Path(args.profile),
                Path.home(),
                ensure_local_fn=ensure_local_fn,
                sleep_fn=sleep_fn,
            )
        except (OSError, ValueError, ResourceError) as exc:
            print(json.dumps({"action": "profile_invalid", "error": str(exc)[:500]}), flush=True)
            return 2
        markers += declared
    markers += args.busy_process
    orbstack_app = args.orbstack_app or profile_app or "/Applications/OrbStack.app"
    deploy_state_dir = Path(args.deploy_state_dir) if args.deploy_state_dir else profile_deploy_dir
    config = FrontdoorRecoverConfig(
        project_name=args.project,
        service=args.service,
        docker_context=args.docker_context,
        autostart_orbstack=not args.no_autostart,
        allow_cli_fallback=not args.no_cli_fallback,
        stopped_threshold=args.stopped_threshold,
        poll_interval_seconds=args.interval,
        retry_after_failure_seconds=args.retry_delay,
        update_lock_path=Path(args.update_lock) if args.update_lock else None,
        deploy_state_dir=deploy_state_dir,
        orbstack_log_dir=Path(args.orbstack_log_dir) if args.orbstack_log_dir else None,
        orbstack_app=orbstack_app,
        busy_process_markers=tuple(dict.fromkeys(markers)),
    )
    port = runner if runner is not None else _default_runner(orbstack_app)
    if recover_callback is None and args.profile:
        recover_callback = _profile_recover(Path(args.profile), ensure_local_fn=ensure_local_fn, sleep_fn=sleep_fn)
    say = notifier if notifier is not None else (lambda message: notify(message, port))
    monitor = FrontdoorRecoveryMonitor(config, runner=port, recover_callback=recover_callback)

    iteration = 0
    failing = False
    while True:
        iteration += 1
        outcome = monitor.poll_once()
        print(json.dumps(outcome, sort_keys=True), flush=True)
        if outcome.get("error") and not failing:
            say("Automatic recovery failed; see the frontdoor autorecover log.")
        elif outcome.get("recovered") and failing:
            say("Recovered; the gateway port is serving again.")
        failing = bool(outcome.get("error"))
        if not args.loop or (args.max_iterations > 0 and iteration >= args.max_iterations):
            return 1 if outcome.get("error") else 0
        sleep_fn(config.retry_after_failure_seconds if outcome.get("error") else config.poll_interval_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
