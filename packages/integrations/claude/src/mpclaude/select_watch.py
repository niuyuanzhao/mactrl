"""Server-scoped single-instance title watcher and package hot-reload fingerprint."""

from __future__ import annotations

import ast
import os
import re
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from mpcore.process import run_argv

from .job_names import default_state_path, run_job_name_follower
from .select_model import SelectContext
from .select_ops import sync_names
from .tui_strings import ui

PACKAGE_DIR = Path(__file__).resolve().parent
WATCH_INTERVAL_S = 5.0
SYNC_TIMEOUT_S = 60.0
_PID_RE = re.compile(r"[1-9][0-9]*\Z")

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


def run_watch(
    ctx: SelectContext, server_pid: str = "", *, root: Path, tick: TickFn,
    sleep: Callable[[float], None] = time.sleep, interval: float = WATCH_INTERVAL_S,
) -> int:
    """Hold the per-server lock and tick every interval until the tmux server PID exits."""
    spid = server_pid or (ctx.tmux.out("display-message", "-p", "#{pid}") or "").strip()
    if not _PID_RE.fullmatch(spid):
        return 1
    lockdir = watch_lockdir(root, spid, ctx.tmux.socket_name, ctx.tmux.socket_path)
    try:
        os.mkdir(lockdir, 0o700)
    except OSError:
        if _pid_alive(_lock_owner(lockdir)):
            return 0
        shutil.rmtree(lockdir, ignore_errors=True)
        try:
            os.mkdir(lockdir, 0o700)
        except OSError:
            return 0
    me = str(os.getpid())
    (lockdir / "pid").write_text(me + "\n", encoding="ascii")
    previous: dict[int, object] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous[sig] = signal.signal(sig, _exit_on_signal)
    try:
        while _pid_alive(spid):
            tick()
            sleep(interval)
    finally:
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
