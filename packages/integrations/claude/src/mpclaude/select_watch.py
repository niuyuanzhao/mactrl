"""Server-scoped single-instance title watcher, its interpreter follow-up, and package hot-reload fingerprint."""

from __future__ import annotations

import ast
import os
import re
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from mpcore.paths import stable_python
from mpcore.process import run_argv

from .job_names import default_state_path, run_job_name_follower
from .select_model import SelectContext
from .select_ops import sync_names
from .tui_strings import ui

PACKAGE_DIR = Path(__file__).resolve().parent
LOADED_INTERPRETER = os.path.realpath(sys.executable) if sys.executable else ""
WATCH_INTERVAL_S = 5.0
SYNC_TIMEOUT_S = 60.0
INTERPRETER_CHECK_S = 60.0
_PID_RE = re.compile(r"[1-9][0-9]*\Z")
# Lock directories a run_watch of this process image holds; an exec starts with an empty set.
_HELD_LOCKS: set[Path] = set()

TickFn = Callable[[], None]


def runtime_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return the short shared directory for watcher locks and picker sockets (default /tmp)."""
    source = os.environ if env is None else env
    return Path(source.get("CLAUDE_SELECT_RUNTIME_DIR") or "/tmp")


def package_fingerprint(package_dir: Path = PACKAGE_DIR) -> str:
    """Return the newest mtime_ns over the package's Python sources as a change token."""
    stamps = [path.stat().st_mtime_ns for path in package_dir.glob("*.py") if path.is_file()]
    return str(max(stamps, default=0))


def package_syntax_ok(package_dir: Path = PACKAGE_DIR, extra: Iterable[Path] = ()) -> bool:
    """Return True when every package source (and extra files) parses, so a re-exec is safe."""
    for path in [*package_dir.glob("*.py"), *extra]:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, ValueError):
            return False
    return True


def sync_once(ctx: SelectContext, *, state_path: Path | None = None) -> None:
    """Run one job-name follower round, then copy session titles onto code windows."""
    run_job_name_follower(ctx.claude_dir, state_path or default_state_path())
    sync_names(ctx)


def sync_tick(ctx: SelectContext) -> TickFn:
    """Return a tick that runs the on-disk code via `--sync`, or in-process when it does not parse."""
    def tick() -> None:
        try:
            if package_syntax_ok():
                run_argv(ctx.self_command("--sync"), timeout=SYNC_TIMEOUT_S)
            else:
                sync_once(ctx)
        except (OSError, ValueError) as exc:
            print(ui("cli.sync_failed", error=exc), file=sys.stderr)
    return tick


def _cksum(text: str) -> str:
    result = run_argv(["cksum"], input_bytes=text.encode(), timeout=5.0)
    fields = result.stdout.decode(errors="replace").split()
    if result.returncode != 0 or not fields:
        raise OSError("cksum failed")
    return fields[0]


def watch_lockdir(root: Path, server_pid: str, socket_name: str, socket_path: str | None) -> Path:
    """Return the watcher lock directory keyed by socket (path checksum or -L name) and server PID."""
    key = _cksum(socket_path) if socket_path else socket_name
    return root / f"cs-watch-{key}-{server_pid}.lock"


def _pid_alive(pid: str) -> bool:
    if not _PID_RE.fullmatch(pid):
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, OverflowError):
        return False
    return True


def _lock_owner(lockdir: Path) -> str:
    try:
        return (lockdir / "pid").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def server_watcher_alive(ctx: SelectContext, root: Path) -> bool:
    """Return True when a live watcher holds either lock name for the current tmux server."""
    server_pid = (ctx.tmux.out("display-message", "-p", "#{pid}") or "").strip()
    if not _PID_RE.fullmatch(server_pid):
        return False
    socket_path = (ctx.tmux.out("display-message", "-p", "#{socket_path}") or "").strip()
    candidates = [watch_lockdir(root, server_pid, ctx.tmux.socket_name, None)]
    if socket_path:
        candidates.insert(0, watch_lockdir(root, server_pid, ctx.tmux.socket_name, socket_path))
    return any(_pid_alive(_lock_owner(lockdir)) for lockdir in candidates)


def stable_interpreter() -> str:
    """Realpath the version-agnostic spelling of this interpreter resolves to now; empty when unknown."""
    python = stable_python()
    return os.path.realpath(python) if python else ""


def _entry_starts(argv: Sequence[str]) -> bool:
    # Imported on demand so every short-lived claude-select invocation stays light.
    from .session_supervisor_attach import entry_starts
    return entry_starts(argv)


@dataclass
class InterpreterFollow:
    """Moves the long-lived watcher onto the stable interpreter after an interpreter switch.

    At most once per ``every`` seconds the interpreter the watcher was loaded with is compared
    with the one the version-agnostic link resolves to now. On a switch, and only once the new
    command answers ``--help``, the watcher replaces its image in place: same PID, so the new
    image reclaims the lock. A target a re-exec did not reach (the launcher chose another
    interpreter, such as an explicit MP_PYTHON) or could not exec is refused for this process.
    """

    loaded: str = LOADED_INTERPRETER
    target: Callable[[], str] = stable_interpreter
    starts: Callable[[Sequence[str]], bool] = _entry_starts
    execv: Callable[[str, list[str]], object] = os.execv
    clock: Callable[[], float] = time.monotonic
    every: float = INTERPRETER_CHECK_S
    refused: str = ""
    next_check: float | None = None

    def resumed(self) -> None:
        """Run by an image that reclaimed its own lock: refuse a switch the re-exec did not complete."""
        target = self.target()
        if target and target != self.loaded:
            self.refused = target
            print(ui("cli.watch_reexec_missed", python=target), file=sys.stderr)

    def poll(self, entry: Sequence[str], args: Sequence[str]) -> None:
        """Re-execute into ``[*entry, *args]`` when the stable interpreter moved and ``entry`` starts."""
        now = self.clock()
        if self.next_check is None:
            self.next_check = now + self.every
        if now < self.next_check:
            return
        self.next_check = now + self.every
        target = self.target()
        if not target or target in (self.loaded, self.refused) or not self.starts(entry):
            return
        try:
            self.execv(entry[0], [*entry, *args])
        except OSError as exc:
            self.refused = target
            print(ui("cli.watch_reexec_failed", python=target, error=exc), file=sys.stderr)


def run_watch(
    ctx: SelectContext, server_pid: str = "", *, root: Path, tick: TickFn,
    sleep: Callable[[float], None] = time.sleep, interval: float = WATCH_INTERVAL_S,
    follow: InterpreterFollow | None = None,
) -> int:
    """Hold the per-server lock and tick every interval until the tmux server PID exits.

    A lock owned by this PID but not held by this process image was left by the image this
    process re-executed from, and is kept. With ``follow`` the watcher re-executes itself onto
    the stable interpreter after a switch.
    """
    spid = server_pid or (ctx.tmux.out("display-message", "-p", "#{pid}") or "").strip()
    if not _PID_RE.fullmatch(spid):
        return 1
    lockdir = watch_lockdir(root, spid, ctx.tmux.socket_name, ctx.tmux.socket_path)
    me = str(os.getpid())
    resumed = False
    try:
        os.mkdir(lockdir, 0o700)
    except OSError:
        owner = _lock_owner(lockdir)
        if owner == me and lockdir not in _HELD_LOCKS:
            resumed = True
        elif _pid_alive(owner):
            return 0
        else:
            shutil.rmtree(lockdir, ignore_errors=True)
            try:
                os.mkdir(lockdir, 0o700)
            except OSError:
                return 0
    _HELD_LOCKS.add(lockdir)
    (lockdir / "pid").write_text(me + "\n", encoding="ascii")
    if follow is not None and resumed:
        follow.resumed()
    previous: dict[int, object] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous[sig] = signal.signal(sig, _exit_on_signal)
    try:
        while _pid_alive(spid):
            tick()
            if follow is not None:
                follow.poll(ctx.self_argv, ("--watch", spid))
            sleep(interval)
    finally:
        _HELD_LOCKS.discard(lockdir)
        for sig, handler in previous.items():
            signal.signal(sig, handler)  # type: ignore[arg-type]
        if _lock_owner(lockdir) == me:
            shutil.rmtree(lockdir, ignore_errors=True)
    return 0


def _exit_on_signal(signum: int, frame: object) -> None:
    raise SystemExit(0)


def start_local_watcher(tick: TickFn, *, interval: float = WATCH_INTERVAL_S) -> threading.Thread:
    """Start a daemon thread ticking every interval for the lifetime of this process."""
    def loop() -> None:
        while True:
            tick()
            time.sleep(interval)

    thread = threading.Thread(target=loop, name="claude-select-watch", daemon=True)
    thread.start()
    return thread
