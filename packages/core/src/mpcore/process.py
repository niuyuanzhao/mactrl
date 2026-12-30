"""Argv-only subprocess execution and process-group management."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import suppress
import codecs
import ctypes
from dataclasses import dataclass, field
import errno
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import threading
import time
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict

_PROC_PIDPATHINFO_MAXSIZE = 4096
_MAX_TREE_DEPTH = 64

RunnerFn = Callable[[Sequence[str]], "ProcessResult"]
ResponsibleFn = Callable[[int], int | None]
ProcessTable = Mapping[int, tuple[int, str]]
T = TypeVar("T")


class ProcessResult(BaseModel):
    """Completed subprocess observation."""

    model_config = ConfigDict(frozen=True)

    argv: list[str]
    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    canceled: bool = False
    duration_ms: float


def _validate_argv(argv: Sequence[str]) -> list[str]:
    if isinstance(argv, (str, bytes, bytearray)) or not isinstance(argv, Sequence):
        raise TypeError("argv must be a non-empty sequence of strings")
    items = list(argv)
    if not items:
        raise ValueError("argv must not be empty")
    if not isinstance(items[0], str) or not items[0] or "\x00" in items[0]:
        raise ValueError("argv[0] must be a non-empty string without NUL bytes")
    for item in items[1:]:
        if not isinstance(item, str) or "\x00" in item:
            raise ValueError("argv entries must be strings without NUL bytes")
    return items


def _validate_positive_timeout(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive finite number")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return result


def _validate_non_negative_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _signal_pgid(pgid: int, sig: signal.Signals | int) -> str:
    """Send a signal to pgid and return 'sent', 'gone', or 'eperm'."""
    try:
        os.killpg(pgid, sig)
        return "sent"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "eperm"


def _close_stream(stream) -> None:
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _leader_is_running(proc: subprocess.Popen[bytes]) -> bool:
    """Observe whether the child leader is alive without reaping its exit status."""
    if proc.returncode is not None:
        return False
    if hasattr(os, "waitid") and hasattr(os, "P_PID") and hasattr(os, "WNOWAIT"):
        try:
            info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            return info is None
        except ChildProcessError:
            return False
        except OSError as exc:
            if exc.errno == errno.ECHILD:
                return False
            raise
    return proc.poll() is None


def _reap_bounded(proc: subprocess.Popen[bytes], timeout: float) -> int | None:
    if proc.returncode is not None:
        return proc.returncode
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return proc.poll()


def _terminate_process_group(
    proc: subprocess.Popen[bytes],
    pgid: int,
    *,
    grace_seconds: float,
    reap_timeout: float = 1.0,
) -> int | None:
    """Signal the entire dedicated process group (TERM -> grace -> KILL) before reaping leader."""
    grace = _validate_positive_timeout(grace_seconds, "grace_seconds")
    reap_limit = _validate_positive_timeout(reap_timeout, "reap_timeout")
    if proc.returncode is not None:
        return proc.returncode

    # Always signal the process group BEFORE reaping the leader so grandchildren holding pipes
    # or running after an exited leader still receive SIGTERM/SIGKILL while the PGID is anchored.
    term_state = _signal_pgid(pgid, signal.SIGTERM)
    if term_state == "sent":
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if _signal_pgid(pgid, 0) != "sent":
                break
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        if _signal_pgid(pgid, 0) == "sent" or _leader_is_running(proc):
            _signal_pgid(pgid, signal.SIGKILL)
    elif _leader_is_running(proc):
        _signal_pgid(pgid, signal.SIGKILL)

    return _reap_bounded(proc, reap_limit)


def _drain_pipes(
    proc: subprocess.Popen[bytes],
    *,
    input_bytes: bytes | None,
    max_output_bytes: int,
    deadline: float,
    cancel_event: threading.Event | None,
    on_output: Callable[[str], None] | None,
) -> tuple[bytes, bytes, bool]:
    sel = selectors.DefaultSelector()
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdin_view = memoryview(input_bytes) if input_bytes else None
    stdin_offset = 0
    exited_at: float | None = None
    stranded_pipes = False
    decoders = {tag: codecs.getincrementaldecoder("utf-8")("replace") for tag in ("stdout", "stderr")}

    try:
        if proc.stdin is not None:
            if stdin_view is None or len(stdin_view) == 0:
                _close_stream(proc.stdin)
            else:
                os.set_blocking(proc.stdin.fileno(), False)
                sel.register(proc.stdin, selectors.EVENT_WRITE, "stdin")

        for stream, tag in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
            if stream is not None:
                os.set_blocking(stream.fileno(), False)
                sel.register(stream, selectors.EVENT_READ, tag)

        while sel.get_map():
            now = time.monotonic()
            if not _leader_is_running(proc):
                if exited_at is None:
                    exited_at = now
                elif now - exited_at >= 0.15:
                    stranded_pipes = True
                    break
            remaining = deadline - now
            if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                break
            for key, _ in sel.select(timeout=min(remaining, 0.05)):
                tag = key.data
                stream = key.fileobj
                if tag == "stdin":
                    assert stdin_view is not None
                    try:
                        written = os.write(stream.fileno(), stdin_view[stdin_offset : stdin_offset + 65536])
                    except BlockingIOError:
                        continue
                    except (BrokenPipeError, OSError):
                        sel.unregister(stream)
                        _close_stream(stream)
                        continue
                    stdin_offset += written
                    if stdin_offset >= len(stdin_view):
                        sel.unregister(stream)
                        _close_stream(stream)
                else:
                    try:
                        chunk = os.read(stream.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        sel.unregister(stream)
                        _close_stream(stream)
                        continue
                    if on_output is not None and (text := decoders[tag].decode(chunk)):
                        on_output(text)
                    target = stdout_buf if tag == "stdout" else stderr_buf
                    room = max_output_bytes - len(target)
                    if room > 0:
                        target.extend(chunk[:room])
        if on_output is not None:
            for decoder in decoders.values():
                if text := decoder.decode(b"", final=True):
                    on_output(text)
        return bytes(stdout_buf), bytes(stderr_buf), stranded_pipes
    finally:
        for key in list(sel.get_map().values()):
            try:
                sel.unregister(key.fileobj)
            except (KeyError, ValueError):
                pass
        sel.close()


def run_argv(
    argv: Sequence[str],
    *,
    timeout: float | None = 30.0,
    max_output_bytes: int = 1_048_576,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    input_bytes: bytes | None = None,
    pass_fds: tuple[int, ...] = (),
    cancel_event: threading.Event | None = None,
    on_output: Callable[[str], None] | None = None,
    on_start: Callable[[int], None] | None = None,
) -> ProcessResult:
    """Execute argv in its own session, keeping only explicitly passed extra fds."""
    cmd = _validate_argv(argv)
    timeout_s = math.inf if timeout is None else _validate_positive_timeout(timeout, "timeout")
    limit = _validate_non_negative_int(max_output_bytes, "max_output_bytes")
    if input_bytes is not None and not isinstance(input_bytes, (bytes, bytearray)):
        raise TypeError("input_bytes must be bytes or None")

    start = time.monotonic()
    if cancel_event is not None and cancel_event.is_set():
        return ProcessResult(argv=cmd, returncode=None, stdout=b"", stderr=b"", canceled=True,
                             timed_out=False, duration_ms=0)
    deadline = start + timeout_s
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.fspath(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        shell=False,
        start_new_session=True,
        pass_fds=pass_fds,
    )
    pgid = proc.pid
    try:
        if on_start is not None:
            on_start(pgid)
        stdout, stderr, stranded_pipes = _drain_pipes(
            proc,
            input_bytes=bytes(input_bytes) if input_bytes is not None else None,
            max_output_bytes=limit,
            deadline=deadline,
            cancel_event=cancel_event,
            on_output=on_output,
        )
        while True:
            canceled = cancel_event is not None and cancel_event.is_set()
            remaining = deadline - time.monotonic()
            timed_out = remaining <= 0 and not canceled
            if canceled or timed_out or stranded_pipes:
                reaped = _terminate_process_group(proc, pgid, grace_seconds=min(0.5, timeout_s))
                returncode = None if canceled or timed_out else reaped
                break
            try:
                returncode = proc.wait(timeout=min(0.05, remaining) if cancel_event is not None else
                                       (remaining if math.isfinite(remaining) else None))
                break
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        _terminate_process_group(proc, pgid, grace_seconds=0.2)
        raise
    finally:
        _close_stream(proc.stdin)
        _close_stream(proc.stdout)
        _close_stream(proc.stderr)

    duration_ms = round((time.monotonic() - start) * 1000.0, 3)
    return ProcessResult(
        argv=cmd,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        canceled=canceled,
        duration_ms=duration_ms,
    )


class ManagedProcess:
    """Single-use supervised subprocess tracked by explicit PID and PGID."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._argv = _validate_argv(argv)
        self._cwd = os.fspath(cwd) if cwd is not None else None
        self._env = dict(env) if env is not None else None
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._pgid: int | None = None
        self._reaped = False

    @property
    def pid(self) -> int | None:
        with self._lock:
            return None if self._proc is None else self._proc.pid

    @property
    def pgid(self) -> int | None:
        with self._lock:
            return self._pgid

    def start(self) -> int:
        with self._lock:
            if self._proc is not None:
                raise RuntimeError("ManagedProcess instance cannot be started more than once")
            proc = subprocess.Popen(
                self._argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=self._cwd,
                env=self._env,
                shell=False,
                start_new_session=True,
            )
            self._proc = proc
            self._pgid = proc.pid
            return proc.pid

    def is_running(self) -> bool:
        with self._lock:
            if self._proc is None or self._reaped:
                return False
            return _leader_is_running(self._proc)

    def terminate_group(self, *, grace_seconds: float = 2.0) -> int | None:
        grace = _validate_positive_timeout(grace_seconds, "grace_seconds")
        with self._lock:
            if self._proc is None or self._pgid is None:
                return None
            if self._reaped:
                return self._proc.returncode
            code = _terminate_process_group(self._proc, self._pgid, grace_seconds=grace)
            if self._proc.returncode is not None:
                self._reaped = True
            return code

    def wait(self, *, timeout: float | None = None) -> int:
        wait_timeout = None if timeout is None else _validate_positive_timeout(timeout, "timeout")
        with self._lock:
            if self._proc is None:
                raise RuntimeError("ManagedProcess has not been started")
            code = self._proc.wait(timeout=wait_timeout)
            self._reaped = True
            return code


class ProcessCanceledError(RuntimeError):
    """The caller explicitly canceled an active process exchange."""


@dataclass
class ResidentChild:
    """The child and per-generation state lent to the codec during a serialized exchange."""

    process: subprocess.Popen[bytes]
    state: dict[str, Any] = field(default_factory=dict)
    _tail: bytes = field(default=b"", repr=False)
    _stop_stderr: threading.Event = field(default_factory=threading.Event, repr=False)
    _stderr_thread: threading.Thread | None = field(default=None, repr=False)
    cancel_event: threading.Event | None = field(default=None, repr=False)
    on_output: Callable[[str], None] | None = field(default=None, repr=False)

    def check_canceled(self) -> None:
        """Let a codec abort its pipe polling promptly when explicitly canceled."""
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise ProcessCanceledError("Resident process exchange canceled")

    def emit_output(self, text: str) -> None:
        """Stream decoded stdout from a codec without forwarding its protocol frames."""
        if (callback := self.on_output) is not None and text:
            callback(text)

    @property
    def stderr_tail(self) -> bytes:
        """Return a bounded copy of stderr from this generation."""
        return self._tail

    def _drain_stderr(self, limit: int) -> None:
        stream = self.process.stderr
        assert stream is not None
        fd = stream.fileno()
        os.set_blocking(fd, False)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while True:
                stopped = self._stop_stderr.is_set()
                if not selector.select(0 if stopped else 0.1):
                    if stopped:
                        return
                    continue
                try:
                    chunk = os.read(fd, 8192)
                except BlockingIOError:
                    continue
                if not chunk:
                    return
                if limit:
                    self._tail = (self._tail + chunk)[-limit:]
                self.emit_output(decoder.decode(chunk))


class ResidentProcess:
    """Lazily keep one keyed child with serialized, deadline-aware codec exchanges."""

    def __init__(self, *, idle_seconds: float = 60.0, stderr_limit: int = 8192, grace: float = 0.2) -> None:
        self._idle_seconds = _validate_positive_timeout(idle_seconds, "idle_seconds")
        self._stderr_limit = _validate_non_negative_int(stderr_limit, "stderr_limit")
        self._grace = _validate_positive_timeout(grace, "grace")
        self._use_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        # Compatibility for existing internal users of the ownership lock.
        self._lock = self._use_lock
        self._child: ResidentChild | None = None
        self._key: Any = None
        self._generation = 0
        self._timer: threading.Timer | None = None
        self._meta: dict[str, Any] = dict(state="cold", pid=None, started_at=None, busy_since=None,
                                          active_job_id=None, phase=None, queue_depth=0, initialized=False,
                                          progress=None)

    def use(
        self,
        key: Any,
        argv: Sequence[str],
        env: Mapping[str, str] | None,
        deadline: float,
        exchange: Callable[[ResidentChild, float], T],
        *,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
        job_id: str | None = None,
        phase: str | None = None,
        on_state: Callable[[], None] | None = None,
    ) -> T:
        """Serialize a codec exchange with an execution deadline, not a caller wait window.

        Codecs poll ``child.check_canceled()`` alongside their pipe deadline and
        forward decoded output through ``child.emit_output()``. They must not reap the child.
        """
        if math.isnan(deadline):
            raise ValueError("deadline must not be NaN")
        self._acquire(deadline, cancel_event)
        try:
            # An expired/canceled waiter has not touched the existing worker.
            self._check_interrupt(deadline, cancel_event)
            self._cancel_idle_locked()
            try:
                if self._child is not None and (self._key != key or not _leader_is_running(self._child.process)):
                    self._retire_locked()
                self._check_interrupt(deadline, cancel_event)
                self.update_metadata(state="starting" if self._child is None else "busy",
                                     busy_since=time.monotonic(), active_job_id=job_id, phase=phase, progress=None)
                if on_state is not None:
                    on_state()
                if self._child is None:
                    self._spawn(key, argv, env, cancel_event, on_output)
                child = self._child
                assert child is not None
                child.cancel_event, child.on_output = cancel_event, on_output
                self.update_metadata(state="busy")
                if on_state is not None:
                    on_state()
                self._check_interrupt(deadline, cancel_event)
                result = self._exchange(child, deadline, exchange)
                self._check_interrupt(deadline, cancel_event)
            except BaseException:
                self._retire_locked()
                raise
            finally:
                if self._child is not None:
                    self._child.cancel_event = self._child.on_output = None
                self.update_metadata(busy_since=None, active_job_id=None, phase=None)
            self.update_metadata(state="idle")
            self._timer = threading.Timer(self._idle_seconds, self._expire_idle, args=(self._generation,))
            self._timer.daemon = True
            self._timer.start()
            return result
        finally:
            self._use_lock.release()
            if on_state is not None:
                on_state()

    def _exchange(self, child: ResidentChild, deadline: float, exchange: Callable[[ResidentChild, float], T]) -> T:
        # Also wake codecs blocked in a pipe syscall, not just deadline-aware polling codecs.
        if child.cancel_event is None and not math.isfinite(deadline):
            return exchange(child, deadline)
        finished = threading.Event()

        def interrupt() -> None:
            while not finished.wait(0.05):
                if ((child.cancel_event is not None and child.cancel_event.is_set())
                        or time.monotonic() >= deadline):
                    self.update_metadata(state="stopping")
                    _signal_pgid(child.process.pid, signal.SIGTERM)
                    if not finished.wait(self._grace):
                        _signal_pgid(child.process.pid, signal.SIGKILL)
                    return

        guard = threading.Thread(target=interrupt, name="resident-interrupt", daemon=True)
        guard.start()
        try:
            return exchange(child, deadline)
        except BaseException:
            self._check_interrupt(deadline, child.cancel_event)
            raise
        finally:
            finished.set()
            guard.join()

    def _spawn(self, key, argv, env, cancel_event, on_output) -> None:
        proc = subprocess.Popen(
            _validate_argv(argv), env=None if env is None else dict(env), start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        child = ResidentChild(proc, cancel_event=cancel_event, on_output=on_output)
        with self._meta_lock:
            self._child = child
            self._meta.update(pid=proc.pid, started_at=time.time())
        self._key = key
        child._stderr_thread = threading.Thread(target=child._drain_stderr, args=(self._stderr_limit,), daemon=True)
        child._stderr_thread.start()

    def _acquire(self, deadline: float, cancel_event: threading.Event | None) -> None:
        with self._meta_lock:
            self._meta["queue_depth"] += 1
        try:
            while True:
                self._check_interrupt(deadline, cancel_event)
                remaining = max(0, deadline - time.monotonic())
                lock_timeout = min(0.05, remaining) if cancel_event is not None else remaining
                if self._use_lock.acquire(timeout=lock_timeout if math.isfinite(lock_timeout) else -1):
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for resident process ownership")
        finally:
            with self._meta_lock:
                self._meta["queue_depth"] -= 1

    def close(self) -> None:
        """Retire the owned child; the next call to use may spawn again."""
        with self._use_lock:
            self._cancel_idle_locked()
            self._retire_locked()

    def update_metadata(self, **fields: Any) -> None:
        """Update runtime telemetry without holding the exchange lock."""
        with self._meta_lock:
            self._meta.update(fields)

    def status(self) -> dict[str, Any]:
        """Observe runtime metadata without acquiring the process ownership lock."""
        with self._meta_lock:
            meta = dict(self._meta)
            child = self._child
            stderr = child.stderr_tail if child is not None else b""
            alive = child is not None and _leader_is_running(child.process)
        busy = meta["busy_since"]
        return {**meta, "running": alive, "alive": alive, "stderr_tail": stderr,
                "elapsed_ms": int((time.monotonic() - busy) * 1000) if busy is not None else 0}

    @staticmethod
    def _check_interrupt(deadline: float, cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ProcessCanceledError("Resident process exchange canceled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Resident process deadline exceeded")

    def _expire_idle(self, generation: int) -> None:
        with self._use_lock:
            if generation == self._generation:
                self._cancel_idle_locked()
                self._retire_locked()

    def _cancel_idle_locked(self) -> None:
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _retire_locked(self) -> None:
        child = self._child
        if child is None:
            self.update_metadata(state="cold")
            return
        self.update_metadata(state="stopping")
        proc = child.process
        if _terminate_process_group(proc, proc.pid, grace_seconds=self._grace) is None:
            raise TimeoutError("Resident process did not exit after SIGKILL")
        child._stop_stderr.set()
        if child._stderr_thread is not None and child._stderr_thread.ident is not None:
            child._stderr_thread.join()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            _close_stream(stream)
        with self._meta_lock:
            self._child = None
            self._meta.update(state="cold", pid=None, started_at=None, initialized=False, progress=None)
        self._key = None


async def terminate_async_child(
    proc: asyncio.subprocess.Process, *, pgid: int | None = None, grace: float = 2.0,
) -> int:
    """TERM then KILL a tracked asyncio child/group, letting asyncio reap the leader."""
    grace = _validate_positive_timeout(grace, "grace")
    if pgid is not None and (pgid != proc.pid or pgid <= 1 or pgid == os.getpgrp()):
        raise ValueError("pgid must name the child's dedicated process group")
    if proc.returncode is None:
        try:
            _signal_async_child(proc, pgid, signal.SIGTERM)
            return await asyncio.wait_for(proc.wait(), grace)
        except TimeoutError:
            _signal_async_child(proc, pgid, signal.SIGKILL)
    return await asyncio.wait_for(proc.wait(), grace)


def _signal_async_child(proc: asyncio.subprocess.Process, pgid: int | None, sig: signal.Signals) -> None:
    if pgid is not None and _signal_pgid(pgid, sig) == "sent":
        return
    with suppress(ProcessLookupError):
        proc.send_signal(sig)


async def stream_async_process_lines(
    proc: asyncio.subprocess.Process,
    *,
    deadline: float | None = None,
    max_line_bytes: int = 65536,
) -> AsyncIterator[bytes]:
    """Yield bounded stdout lines without terminators, using one optional monotonic deadline."""
    _validate_non_negative_int(max_line_bytes, "max_line_bytes")
    if proc.stdout is None:
        raise ValueError("Child stdout must be piped")
    while True:
        if deadline is None:
            raw = await proc.stdout.readline()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Process line stream deadline exceeded")
            raw = await asyncio.wait_for(proc.stdout.readline(), remaining)
        if not raw:
            return
        line = raw.removesuffix(b"\n").removesuffix(b"\r")
        if len(line) > max_line_bytes:
            raise ValueError("Process line exceeds byte limit")
        yield line


def responsible_pid(pid: int) -> int | None:
    """Return the PID macOS TCC charges `pid`'s file access to (libSystem responsibility API)."""
    try:
        func = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid
    except (OSError, AttributeError):
        return None
    func.restype, func.argtypes = ctypes.c_int, [ctypes.c_int]
    found = func(int(pid))
    return found if found > 0 else None


def executable_path(pid: int) -> str | None:
    """Real path of the executable a live process runs (proc_pidpath), or None."""
    buffer = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
    try:
        length = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(int(pid), buffer, _PROC_PIDPATHINFO_MAXSIZE)
    except (OSError, ValueError):
        return None
    return os.path.realpath(os.fsdecode(buffer.raw[:length])) if length > 0 else None


LSOF = "/usr/sbin/lsof"


def text_files_argv(*, pid: int | None = None, uid: int | None = None) -> list[str]:
    """`lsof` argv listing the executable text (image, then mapped libraries) of one PID or of every process of a user."""
    if (pid is None) == (uid is None):
        raise ValueError("Select exactly one of pid or uid.")
    selector = ["-p", str(int(pid))] if pid is not None else ["-u", str(int(uid))]  # type: ignore[arg-type]
    return [LSOF, "-a", *selector, "-n", "-P", "-d", "txt", "-F", "pin"]


def parse_text_files(output: bytes | str) -> dict[int, list[tuple[str, int | None]]]:
    """Parse `lsof -F` records into PID -> [(path, inode or None)] in listing order (first: the executable image).

    Records before any ``p`` field are ignored; an ``f`` field starts a new file record.
    """
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output
    files: dict[int, list[tuple[str, int | None]]] = {}
    current: list[tuple[str, int | None]] | None = None
    inode: int | None = None
    for line in text.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p" and value.isdigit():
            current = files.setdefault(int(value), [])
            inode = None
        elif tag == "f":
            inode = None
        elif tag == "i" and value.isdigit():
            inode = int(value)
        elif tag == "n" and current is not None:
            current.append((value, inode))
            inode = None
    return files


def process_table(runner: RunnerFn = run_argv, *, all_users: bool = False) -> dict[int, tuple[int, str]]:
    """Observe one process table for the current user or all users, raising on failed ps."""
    result = runner(["/bin/ps", "-Ao" if all_users else "-xo", "pid=,ppid=,comm="])
    if result.timed_out or result.returncode != 0:
        raise RuntimeError("ps failed while reading the process table")
    table: dict[int, tuple[int, str]] = {}
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2])
    return table


def descendants(anchor: int, table: ProcessTable, *, include_root: bool = False) -> list[tuple[int, str]]:
    """Return observed descendants as (PID, command basename), optionally including the root."""
    found: list[tuple[int, str]] = []
    for pid, (ppid, command) in table.items():
        if pid == anchor:
            if include_root:
                found.append((pid, os.path.basename(command)))
            continue
        current = ppid
        for _ in range(_MAX_TREE_DEPTH):
            if current == anchor:
                found.append((pid, os.path.basename(command)))
                break
            if current in (0, 1) or current not in table:
                break
            current = table[current][0]
    return found


tree_descendants = descendants


def escaped_dependents(
    anchor: int,
    table: ProcessTable,
    responsible: ResponsibleFn = responsible_pid,
) -> list[tuple[int, str]]:
    """Processes charged to `anchor` that are not descendants of it."""
    inside = {pid for pid, _ in tree_descendants(anchor, table)}
    return [
        (pid, os.path.basename(command))
        for pid, (_, command) in table.items()
        if pid != anchor and pid not in inside and responsible(pid) == anchor
    ]


@dataclass(frozen=True)
class TreeOwner:
    """Who the tmux server on a socket is charged to."""

    state: str  # "anchored" | "unanchored" | "none"
    charged_pid: int | None = None
    charged_name: str | None = None


def tmux_tree_owner(
    server_pid: int | None,
    anchor_pids: Sequence[int | None],
    *,
    responsible: ResponsibleFn = responsible_pid,
    table: ProcessTable | None = None,
) -> TreeOwner:
    """Classify a tmux server as charged to one of the anchor jobs, to something else, or absent."""
    if server_pid is None:
        return TreeOwner("none")
    charged = responsible(server_pid)
    if charged is not None and charged in {pid for pid in anchor_pids if pid}:
        return TreeOwner("anchored", charged)
    name = table.get(charged, (0, ""))[1] if (table is not None and charged is not None) else ""
    return TreeOwner("unanchored", charged, os.path.basename(name) or None)
