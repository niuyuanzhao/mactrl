"""Move a tmux server onto its dedicated anchor job and reopen every noted window.

Order matters: the anchor job must be running before the old server stops (a
retired job would otherwise take the socket back); windows reopen before the
after-migration hooks run (the person is looking at an empty terminal). Windows
are matched by their `@sid` option, so a second run never duplicates them.
Killing the server ends its panes; the processes behind them are reattached by
reopening each window with the configured resume command.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
import os
from pathlib import Path
import shlex
import time

from mpcore.launchd import LaunchdAdapter, ServiceSpec, render_plist_bytes
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction

from mphost.settings import TmuxAnchorSettings, expand

RunnerFn = Callable[[Sequence[str]], ProcessResult]
_WINDOW_FORMAT = "#{window_index}\t#{window_name}\t#{@sid}\t#{@proj}\t#{@tool}\t#{@launcher}"
_WINDOW_LOCATION_FORMAT = "#{window_index}\t#{window_id}"
_JOB_START_TRIES = 10
_SERVER_DOWN_TICKS = 40
_NUDGE_TICKS = 120
_NUDGE_EVERY = 8
_TICK_SECONDS = 0.25
_HOOK_TIMEOUT_SECONDS = 120.0
DONE_MARKER = "migration: done"
FAILED_MARKER = "migration: FAILED"


@dataclass(frozen=True)
class NotedWindow:
    """A window recorded before the old server stops."""

    index: str
    name: str
    sid: str
    proj: str
    tool: str


@dataclass
class MigrationReport:
    """What the migration observed and changed."""

    ok: bool = False
    failure: str | None = None
    old_server: int | None = None
    new_server: int | None = None
    anchor_pid: int | None = None
    reopened: list[str] = field(default_factory=list)
    already_open: list[str] = field(default_factory=list)
    hooks: list[tuple[list[str], int | None]] = field(default_factory=list)
    retired: list[tuple[str, str]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)


class _Tmux:
    def __init__(self, settings: TmuxAnchorSettings, runner: RunnerFn) -> None:
        self._base = [settings.tmux_bin, "-L", settings.socket]
        self._runner = runner

    def run(self, *args: str) -> ProcessResult:
        return self._runner([*self._base, *args])

    def out(self, *args: str) -> str | None:
        result = self.run(*args)
        if result.timed_out or result.returncode != 0:
            return None
        # Only the final newline goes: trailing tabs are empty format fields.
        return result.stdout.decode("utf-8", errors="replace").rstrip("\n")

    def server_pid(self) -> int | None:
        text = (self.out("display-message", "-p", "#{pid}") or "").strip()
        return int(text) if text.isdigit() else None


def note_windows(tmux_output: str) -> list[NotedWindow]:
    """Parse the window listing, omitting marked or legacy unmarked launchers."""
    noted: list[NotedWindow] = []
    for line in tmux_output.splitlines():
        parts = line.split("\t")
        if len(parts) not in (5, 6) or not parts[0].isascii() or not parts[0].isdecimal():
            continue
        index, name, sid, proj, tool = parts[:5]
        if parts[5:] == ["1"] or (index == "0" and not any((sid, proj, tool))):
            continue
        noted.append(NotedWindow(index, name, sid, proj, tool))
    return noted


def resume_argv(template: Sequence[str], window: NotedWindow) -> list[str]:
    """Substitute `{proj}` and `{sid}` placeholders in the configured resume command."""
    return [window.proj if item == "{proj}" else window.sid if item == "{sid}" else item for item in template]


class TmuxMigration:
    """One migration run; collaborators are injected for isolated tests."""

    def __init__(
        self,
        settings: TmuxAnchorSettings,
        job: ServiceSpec,
        *,
        adapter: LaunchdAdapter,
        runner: RunnerFn = run_argv,
        hook_runner: RunnerFn = partial(run_argv, timeout=_HOOK_TIMEOUT_SECONDS),
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] = lambda line: None,
    ) -> None:
        if job.label != settings.label:
            raise ValueError("the job spec label must match the tmux anchor label")
        self._settings = settings
        self._job = job
        self._adapter = adapter
        self._hook_runner = hook_runner
        self._tmux = _Tmux(settings, runner)
        self._sleep = sleep
        self._emit = log
        self._plist = expand(settings.plist_dir) / f"{job.label}.plist"
        self.report = MigrationReport()

    def _say(self, line: str) -> None:
        self.report.log.append(line)
        self._emit(line)

    def _fail(self, reason: str) -> MigrationReport:
        self.report.failure = reason
        self._say(f"{FAILED_MARKER}: {reason}")
        return self.report

    def _load_job(self) -> None:
        effective = self._effective_job_spec()
        self._adapter.apply_action(
            PlanAction(op="add", id=effective.label, reason="tmux anchor job", payload=effective)
        )

    def _effective_job_spec(self) -> ServiceSpec:
        """Preserve existing MACTRL_* env vars from an on-disk plist when not set on `self._job`."""
        if not self._plist.is_file():
            return self._job
        from mpcore.fs import read_plist_dict

        on_disk_doc = read_plist_dict(self._plist)
        existing_env = on_disk_doc.get("EnvironmentVariables") if isinstance(on_disk_doc, dict) else None
        if not isinstance(existing_env, dict):
            return self._job
        preserved = {
            str(k): str(v)
            for k, v in existing_env.items()
            if isinstance(k, str) and k.startswith("MACTRL_") and k not in self._job.environment_variables
        }
        if not preserved:
            return self._job
        return self._job.model_copy(
            update={"environment_variables": {**preserved, **self._job.environment_variables}}
        )

    def _ensure_job_running(self) -> bool:
        label = self._job.label
        effective_job = self._effective_job_spec()
        on_disk = self._plist.read_bytes() if self._plist.is_file() else None
        if on_disk != render_plist_bytes(effective_job):
            loaded = self._adapter.is_loaded(label)
            op = "update" if loaded or on_disk is not None else "add"
            self._adapter.apply_action(
                PlanAction(op=op, id=label, reason="tmux anchor job definition", payload=effective_job)
            )
            self._say("anchor job definition installed")
        for _ in range(_JOB_START_TRIES):
            if self._adapter.running_pid(label) is not None:
                return True
            if not self._adapter.is_loaded(label):
                self._load_job()
            self._sleep(1.0)
        return self._adapter.running_pid(label) is not None

    def _nudge(self) -> None:
        if self._adapter.is_loaded(self._job.label):
            self._adapter.restart(self._job.label)
        else:
            self._load_job()

    def _ensure_launcher(self, session: str) -> bool:
        command = [shlex.join(self._settings.launcher_command)] if self._settings.launcher_command else []
        home = f"{session}:0"
        if self._tmux.run("has-session", "-t", session).returncode != 0:
            created = self._tmux.out("new-session", "-d", "-P", "-F", _WINDOW_LOCATION_FORMAT, "-s",
                                     self._settings.session, "-n", "menu", *command)
        else:
            listing = self._tmux.out(
                "list-windows", "-t", session, "-F",
                f"{_WINDOW_LOCATION_FORMAT}\t#{{@launcher}}\t#{{@sid}}\t#{{@proj}}\t#{{@tool}}",
            )
            if listing is None:
                return False
            windows = [(line.split("\t") + ["", "", "", "", "", ""])[:6] for line in listing.splitlines()]
            zero_row = next((row for row in windows if row[0] == "0"), None)
            if zero_row is not None:
                _, zero_wid, zero_marker, zero_sid, zero_proj, zero_tool = zero_row
                if zero_marker != "1" and (zero_sid or zero_proj or zero_tool):
                    self._say("window 0 is occupied by a non-launcher window")
                    return False
                created = f"0\t{zero_wid}"
            else:
                launcher = next((f"{idx}\t{wid}" for idx, wid, marker, _, _, _ in windows if marker == "1"), None)
                if launcher is None:
                    launcher = self._tmux.out("new-window", "-d", "-P", "-F", _WINDOW_LOCATION_FORMAT,
                                              "-t", home, "-n", "menu", *command)
                created = launcher
        index, _, wid = (created or "").partition("\t")
        if not wid or self._tmux.out("set-option", "-w", "-t", wid, "@launcher", "1") is None:
            return False
        self._tmux.out("set-option", "-w", "-t", wid, "remain-on-exit", "on")
        # Older configurations create the initial window at 1. Anchor it before allowing numbering from 0.
        if index != "0" and self._tmux.out("move-window", "-d", "-s", wid, "-t", home) is None:
            return False
        return self._tmux.out("set-option", "-t", f"{session}:", "base-index", "0") is not None

    def _reopen(self, noted: list[NotedWindow]) -> bool:
        session = f"={self._settings.session}"
        if not self._ensure_launcher(session):
            return False
        for window in noted:
            if not window.sid or not os.path.isdir(window.proj) or not self._settings.resume_command:
                continue
            open_sids = (self._tmux.out("list-windows", "-t", session, "-F", "#{@sid}") or "").split("\n")
            if window.sid in open_sids:
                self.report.already_open.append(window.name)
                self._say(f"window for {window.name} already open")
                continue
            command = shlex.join(resume_argv(self._settings.resume_command, window))
            common = ["-d", "-P", "-F", _WINDOW_LOCATION_FORMAT, "-n", window.name, "-c", window.proj]
            destination = f"{session}:"
            at = None
            if int(window.index) > 0:
                at = self._tmux.out("new-window", "-t", f"{destination}{window.index}", *common, command)
            if at is None:
                at = self._tmux.out("new-window", "-t", destination, *common, command)
            index, _, wid = (at or "").partition("\t")
            if not wid:
                self._say(f"could not reopen window {window.name}")
                continue
            self._tmux.run("set-option", "-w", "-t", wid, "@proj", window.proj)
            self._tmux.run("set-option", "-w", "-t", wid, "@sid", window.sid)
            self.report.reopened.append(window.name)
            self._say(f"reopened window {index}: {window.name}")
        return True

    def _run_hooks(self) -> None:
        for argv in self._settings.after_migration:
            result = self._hook_runner(argv)
            code = None if result.timed_out else result.returncode
            self.report.hooks.append((list(argv), code))
            self._say(f"hook {shlex.join(argv)} exited {code}")

    def _retire_definitions(self) -> None:
        plist_dir = self._plist.parent
        for label in self._settings.retired_labels:
            if label == self._job.label:
                continue
            path = plist_dir / f"{label}.plist"
            if not path.is_file():
                continue
            path.unlink()
            loaded = self._adapter.is_loaded(label)
            status = "keeper until nothing is charged to its anchor" if loaded else "definition removed"
            self.report.retired.append((label, status))
            self._say(f"retired job {label}: {status}")

    def run(self) -> MigrationReport:
        tmux, report = self._tmux, self.report
        self._say("migration: start")
        report.old_server = tmux.server_pid()
        listing = tmux.out("list-windows", "-t", f"={self._settings.session}", "-F", _WINDOW_FORMAT) or ""
        noted = note_windows(listing)
        self._say(f"windows noted: {sum(1 for w in noted if w.sid)} session, {sum(1 for w in noted if w.tool)} tool")
        if not self._ensure_job_running():
            return self._fail(f"anchor job {self._job.label} is not running; the old server was left alone")
        if report.old_server is not None:
            tmux.run("kill-server")
            self._say("old server stopped")
            for _ in range(_SERVER_DOWN_TICKS):
                if tmux.server_pid() is None:
                    break
                self._sleep(_TICK_SECONDS)
        server = None
        for tick in range(_NUDGE_TICKS):
            if tick % _NUDGE_EVERY == 0:
                self._nudge()
            server = tmux.server_pid()
            if server is not None:
                break
            self._sleep(_TICK_SECONDS)
        if server is None:
            return self._fail("the anchor job did not start a server")
        report.new_server = server
        report.anchor_pid = self._adapter.running_pid(self._job.label)
        self._say(f"new server {server} under anchor job pid {report.anchor_pid}")
        if not self._reopen(noted):
            return self._fail("failed to anchor permanent home window 0")
        self._run_hooks()
        self._retire_definitions()
        report.ok = True
        self._say(DONE_MARKER)
        return report


def migration_job_spec(
    settings: TmuxAnchorSettings,
    *,
    anchor_executable: str,
    python: str,
    settings_file: str,
    job_file: str,
    log_path: str,
    environment: dict[str, str],
) -> ServiceSpec:
    """One-shot job that runs the migration under the anchor (a caller inside a pane would die with the server)."""
    return ServiceSpec(
        label=f"{settings.label}.migrate",
        program_arguments=[anchor_executable, "--once", "--", python, "-m", "mphost", "tmux-migrate", "--run-here",
                           "--settings", settings_file, "--job", job_file],
        environment_variables=environment,
        run_at_load=True,
        stdout_path=log_path,
        stderr_path=log_path,
    )


def run_migration_job(
    spec: ServiceSpec,
    *,
    adapter: LaunchdAdapter,
    log_path: Path,
    timeout: float = 300.0,
) -> bool:
    """Launch the one-shot migration job and wait for its final log marker; True on success."""
    log_path.write_bytes(b"")

    def finished() -> bool:
        text = log_path.read_text(errors="replace")
        return DONE_MARKER in text or FAILED_MARKER in text

    adapter.run_transient(spec, until=finished, timeout=timeout)
    return DONE_MARKER in log_path.read_text(errors="replace")
