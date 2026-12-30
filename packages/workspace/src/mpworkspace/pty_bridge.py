"""Persistent PTY sessions and exclusive-lease terminal service backed by ptyprocess."""

from __future__ import annotations

import codecs
from collections import deque
from collections.abc import Callable, Mapping, Sequence
import errno
import logging
import os
from pathlib import Path
import re
import select
import signal
import threading
import time
from typing import Any
import warnings

from ptyprocess import PtyProcess

from mpcore.process import _validate_argv
from mpcore.tmux import RunnerFn, TmuxClient
from mpworkspace.config import WorkspaceConfig
from mpworkspace.terminal import TerminalChannel, TerminalService

_DEFAULT_REPLAY_CHARS = 262_144
_MIN_DIM = 1
_MAX_DIM = 4096
_READ_CHUNK_BYTES = 65_536
_MAX_DRAIN_BYTES = 262_144
_READ_POLL_SECONDS = 0.05
_WRITE_POLL_SECONDS = 0.05
_MAX_QUEUED_INPUT_BYTES = 32 * 1024 * 1024
_PTY_CLOSED_ERRNOS = (errno.EIO, errno.EBADF, errno.EPIPE)
_LOG = logging.getLogger(__name__)
_TERM_GRACE_SECONDS = 0.5
_TERM_REAP_SECONDS = 1.0
_DEC_PRIVATE_MODE_RE = re.compile(r"\x1b\[\?([0-9;]*)([hl])")
# Synchronized output (2026) brackets a frame; replaying it could leave a new page mid-frame.
_UNTRACKED_DEC_MODES = frozenset({"2026"})


def iter_dec_private_modes(
    chunk: str, tail: str = "", *, max_tail: int = 32,
) -> tuple[list[tuple[list[str], str]], str]:
    """Incrementally scan DEC private mode sequences (``CSI ? ... h/l``) across chunk boundaries."""
    window = tail + chunk
    events: list[tuple[list[str], str]] = []
    last_end = 0
    if "\x1b[?" in window:
        for match in _DEC_PRIVATE_MODE_RE.finditer(window):
            last_end = match.end()
            events.append((match.group(1).split(";"), match.group(2)))
    remainder = window[last_end:]
    esc_idx = remainder.rfind("\x1b")
    next_tail = remainder[esc_idx:] if esc_idx >= 0 and len(remainder) - esc_idx <= max_tail else ""
    return events, next_tail


def _clamp_dimension(value: int, *, name: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer.")
    if value < _MIN_DIM:
        return _MIN_DIM
    if value > _MAX_DIM:
        return _MAX_DIM
    return value


def _validate_replay_chars(value: int) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("replay_chars must be a positive integer.")
    return value


def _default_shell_argv() -> tuple[str, ...]:
    shell = os.environ.get("SHELL", "").strip()
    if shell and "\x00" not in shell and os.path.isabs(shell) and os.path.isfile(shell):
        return (shell,)
    return ("/bin/sh",)


def build_tmux_attach_argv(
    socket_name: str,
    session_name: str,
    *,
    tmux_bin: str = "tmux",
    create_if_missing: bool = True,
) -> tuple[str, ...]:
    """Build a validated argv-only tmux attach command for a workspace terminal channel."""
    for field_name, val in (("socket_name", socket_name), ("session_name", session_name), ("tmux_bin", tmux_bin)):
        if not isinstance(val, str) or not val.strip() or "\x00" in val:
            raise ValueError(f"{field_name} must be a nonempty string without NUL bytes.")
    if create_if_missing:
        return (tmux_bin, "-L", socket_name, "new-session", "-A", "-s", session_name)
    return (tmux_bin, "-L", socket_name, "attach-session", "-t", f"={session_name}")


def build_web_terminal_commands(
    config: WorkspaceConfig,
    *,
    server_url: str,
    claude_select: str,
    native_selection: bool = True,
    home: Path | None = None,
) -> dict[TerminalChannel, dict[str, Any]]:
    """Return the claude-select commands for /ws (code session) and /ws/sys (shell session).

    The environment tells claude-select which WebUI terminal it serves, where the loopback
    workspace listens, and where the systerm panel HMAC key lives, mirroring the legacy
    shell entrypoints. TMUX_CLIENT_FEATURES advertises OSC 8 hyperlinks and DEC 2026
    synchronized output for this client only.
    """
    for field_name, value in (("server_url", server_url), ("claude_select", claude_select)):
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError(f"{field_name} must be a nonempty string without NUL bytes.")
    key_path = str(config.resolved_systerm_key_path())
    shared: dict[str, str | None] = {
        "CLAUDE_SELECT_WEB_URL": server_url,
        "CLAUDE_SELECT_WEB_KEY": key_path,
        "CLAUDE_SELECT_TMUX_SOCK": config.tmux_socket,
        "TMUX_CLIENT_FEATURES": "hyperlinks,sync,RGB",
        "TMUX": None,
        "TMUX_PANE": None,
    }
    # Legacy parity: the main PTY inherits terminado's default TERM ("xterm"); the split shell
    # explicitly requests xterm-256color + COLORTERM=truecolor.
    main_env = {**shared, "TERM": "xterm", "CLAUDE_SELECT_CLIENT_ROLE": "web-main"}
    sys_env = {
        **shared,
        "TERM": "xterm-256color",
        "CLAUDE_SELECT_CLIENT_ROLE": "web-split",
        "COLORTERM": "truecolor",
        "CLAUDE_SELECT_NATIVE_SELECTION": "1" if native_selection else None,
    }
    return {
        "main": {"argv": (claude_select,), "env": main_env, "cwd": config.docs_root},
        "sys": {"argv": (claude_select, "--shell"), "env": sys_env, "cwd": home if home is not None else Path.home()},
    }


def _overlay_env(overlay: Mapping[str, str | None] | None) -> dict[str, str] | None:
    if overlay is None:
        return None
    merged = dict(os.environ)
    for key, value in overlay.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pty_child(proc: PtyProcess) -> None:
    """Terminate the PTY child's dedicated process group and reap without leaving zombies or orphans."""
    pid = proc.pid
    if pid is None:
        return
    leader_alive = _child_is_alive(proc)
    if leader_alive or _pgid_alive(pid):
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        deadline = time.monotonic() + _TERM_GRACE_SECONDS
        while time.monotonic() < deadline:
            if not _child_is_alive(proc) and not _pgid_alive(pid):
                break
            time.sleep(0.02)
        if _child_is_alive(proc) or _pgid_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            reap_deadline = time.monotonic() + _TERM_REAP_SECONDS
            while time.monotonic() < reap_deadline:
                if not _child_is_alive(proc) and not _pgid_alive(pid):
                    break
                time.sleep(0.02)


def _child_is_alive(proc: PtyProcess) -> bool:
    if proc.terminated:
        return False
    try:
        waited, status = os.waitpid(proc.pid, os.WNOHANG)
    except ChildProcessError:
        proc.terminated = True
        return False
    except OSError as exc:
        if exc.errno == errno.ECHILD:
            proc.terminated = True
            return False
        return False
    if waited == 0:
        return True
    proc.status = status
    if os.WIFEXITED(status):
        proc.exitstatus = os.WEXITSTATUS(status)
        proc.signalstatus = None
        proc.terminated = True
    elif os.WIFSIGNALED(status):
        proc.exitstatus = None
        proc.signalstatus = os.WTERMSIG(status)
        proc.terminated = True
    return False


class PersistentPtySession:
    """Persistent argv-only PTY with continuous UTF-8 replay and mode tracking."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        rows: int = 24,
        cols: int = 80,
        replay_chars: int = _DEFAULT_REPLAY_CHARS,
    ) -> None:
        cmd = _validate_argv(argv)
        self._rows = _clamp_dimension(rows, name="rows")
        self._cols = _clamp_dimension(cols, name="cols")
        self._replay_limit = _validate_replay_chars(replay_chars)
        spawn_cwd: str | None = None
        if cwd is not None:
            spawn_cwd = os.fspath(cwd)
            if not spawn_cwd or "\x00" in spawn_cwd or not os.path.isdir(spawn_cwd):
                raise ValueError("PTY cwd must be an existing directory.")
        spawn_env = dict(env) if env is not None else None
        if spawn_env is not None:
            spawn_env.setdefault("TERM", "xterm")
        else:
            spawn_env = dict(os.environ)
            spawn_env.setdefault("TERM", "xterm")

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*multi-threaded.*forkpty.*", category=DeprecationWarning)
            self._proc = PtyProcess.spawn(
                cmd,
                cwd=spawn_cwd,
                env=spawn_env,
                dimensions=(self._rows, self._cols),
            )
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._input_queue: deque[memoryview] = deque()
        self._queued_input_bytes = 0
        self._writer: threading.Thread | None = None
        self._replay_chunks: deque[str] = deque()
        self._replay_len = 0
        self._replay_trimmed = False
        self._trimmed_modes: dict[str, str] = {}
        self._trimmed_mode_tail = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._output_callback: Callable[[str], None] | None = None
        self._eof_callback: Callable[[], None] | None = None
        self._eof = False
        self._closed = False
        self._stop_event = threading.Event()
        self._reader = threading.Thread(
            target=self._drain_loop,
            name=f"mpworkspace-pty-{self._proc.pid}",
            daemon=True,
        )
        try:
            os.set_blocking(self._proc.fd, False)
            self._reader.start()
        except BaseException:
            self._closed = True
            self._stop_event.set()
            _terminate_pty_child(self._proc)
            self._close_pty_fd()
            raise

    @property
    def pid(self) -> int:
        """Return the child process PID."""
        return self._proc.pid

    def set_output_callback(
        self,
        callback: Callable[[str], None] | None,
        *,
        on_eof: Callable[[], None] | None = None,
    ) -> None:
        """Attach or detach live output and EOF callbacks without stopping the PTY."""
        notify_eof = False
        with self._lock:
            self._output_callback = callback
            self._eof_callback = on_eof
            notify_eof = on_eof is not None and (self._eof or self._closed)
        if notify_eof and on_eof is not None:
            try:
                on_eof()
            except Exception:
                pass

    def attach_output_and_snapshot(
        self,
        callback: Callable[[str], None] | None,
        *,
        on_eof: Callable[[], None] | None = None,
    ) -> str:
        """Atomically capture the replay snapshot and install live output/EOF callbacks."""
        notify_eof = False
        with self._lock:
            snapshot = self._format_replay_locked()
            self._output_callback = callback
            self._eof_callback = on_eof
            notify_eof = on_eof is not None and (self._eof or self._closed)
        if notify_eof and on_eof is not None:
            try:
                on_eof()
            except Exception:
                pass
        return snapshot

    def write_input(self, data: str | bytes) -> int:
        """Write UTF-8 text or raw bytes; return the number written or accepted into the FIFO."""
        if isinstance(data, str):
            raw = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raise TypeError("PTY input must be str or bytes.")
        if not raw:
            return 0
        with self._write_lock:
            if self._stop_event.is_set():
                return 0
            fd = self._proc.fd
            written = 0
            if not self._input_queue:
                try:
                    written = os.write(fd, raw)
                except BlockingIOError:
                    pass  # Queue the input below; only the writer thread waits for readiness.
                except OSError as exc:
                    if exc.errno in _PTY_CLOSED_ERRNOS:
                        return 0
                    raise
                if written == len(raw):
                    return written
            queued = min(len(raw) - written, _MAX_QUEUED_INPUT_BYTES - self._queued_input_bytes)
            if queued:
                self._input_queue.append(memoryview(raw[written:written + queued]))
                self._queued_input_bytes += queued
                if self._writer is None:
                    writer = threading.Thread(target=self._write_loop, args=(fd,), daemon=True,
                                              name=f"mpworkspace-pty-writer-{self.pid}")
                    writer.start()
                    self._writer = writer
        if written + queued < len(raw):
            _LOG.warning("PTY input queue full; discarded %d bytes.", len(raw) - written - queued)
        return written + queued

    def _write_loop(self, fd: int) -> None:
        while not self._stop_event.is_set():
            try:
                _, ready, _ = select.select([], [fd], [], _WRITE_POLL_SECONDS)
                if not ready:
                    continue
                with self._write_lock:
                    if self._stop_event.is_set():
                        break
                    pending = self._input_queue[0]
                    written = os.write(fd, pending)
                    self._queued_input_bytes -= written
                    if written == len(pending):
                        self._input_queue.popleft()
                    else:
                        self._input_queue[0] = pending[written:]
                    if not self._input_queue:
                        self._writer = None
                        return
            except BlockingIOError:
                continue
            except (OSError, ValueError) as exc:
                if not isinstance(exc, OSError) or exc.errno not in _PTY_CLOSED_ERRNOS:
                    _LOG.warning("PTY input write failed (%s).", type(exc).__name__)
                break
        with self._write_lock:
            self._input_queue.clear()
            self._queued_input_bytes = 0
            self._writer = None

    def _stop_writer(self) -> None:
        self._stop_event.set()
        with self._write_lock:
            writer = self._writer
        if writer is not None:
            writer.join()

    def resize(self, rows: int, cols: int) -> tuple[int, int]:
        """Clamp and apply terminal dimensions to the active PTY."""
        clamped_rows = _clamp_dimension(rows, name="rows")
        clamped_cols = _clamp_dimension(cols, name="cols")
        with self._lock:
            self._rows = clamped_rows
            self._cols = clamped_cols
            if self._closed or self._eof or self._proc.fd < 0:
                return clamped_rows, clamped_cols
            try:
                self._proc.setwinsize(clamped_rows, clamped_cols)
            except OSError:
                pass
        return clamped_rows, clamped_cols

    def _format_replay_locked(self) -> str:
        body = "".join(self._replay_chunks)
        if not self._replay_trimmed or not self._trimmed_modes:
            return body
        # Replay evicted mode changes in last-change order: disabling any mouse mode in
        # xterm disables mouse reporting, so numeric order would replay the wrong state.
        prefix = "".join(f"\x1b[?{mode}{flag}" for mode, flag in self._trimmed_modes.items())
        return prefix + body

    def replay_snapshot(self) -> str:
        """Return the bounded UTF-8 replay buffer, prepending mode restore when trimmed."""
        with self._lock:
            return self._format_replay_locked()

    def is_alive(self) -> bool:
        """Report whether the PTY child process is still running."""
        with self._lock:
            if self._closed:
                return False
            return _child_is_alive(self._proc)

    def exit_code(self) -> int | None:
        """Return the child exit status, or the negated terminating signal, once it has exited."""
        with self._lock:
            if not self._proc.terminated:
                _child_is_alive(self._proc)
            if self._proc.exitstatus is not None:
                return int(self._proc.exitstatus)
            if self._proc.signalstatus is not None:
                return -int(self._proc.signalstatus)
            return None

    def eof_reached(self) -> bool:
        """Report whether the PTY reader observed EOF or closed."""
        with self._lock:
            return self._eof or self._closed

    def close(self) -> None:
        """Stop input, terminate the child group, join the workers, and close the PTY descriptor."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._output_callback = None
            self._eof_callback = None
            self._stop_event.set()
        self._stop_writer()
        _terminate_pty_child(self._proc)
        if self._reader.is_alive() and threading.current_thread() is not self._reader:
            self._reader.join(timeout=1.5)
        with self._write_lock:
            with self._lock:
                self._close_pty_fd()

    def _close_pty_fd(self) -> None:
        if not self._proc.closed:
            try:
                self._proc.fileobj.close()
            except OSError:
                pass
            self._proc.fd = -1
            self._proc.closed = True

    def _track_evicted_modes_locked(self, evicted: str) -> None:
        if not evicted:
            return
        events, self._trimmed_mode_tail = iter_dec_private_modes(evicted, self._trimmed_mode_tail)
        for params, flag in events:
            for item in params:
                if item.isdigit() and item not in _UNTRACKED_DEC_MODES:
                    self._trimmed_modes.pop(item, None)
                    self._trimmed_modes[item] = flag

    def _append_replay_locked(self, text: str) -> None:
        if not text:
            return
        if len(text) >= self._replay_limit:
            for chunk in self._replay_chunks:
                self._track_evicted_modes_locked(chunk)
            self._replay_chunks.clear()
            cut = len(text) - self._replay_limit
            if cut > 0:
                self._track_evicted_modes_locked(text[:cut])
                self._replay_trimmed = True
            self._replay_chunks.append(text[cut:])
            self._replay_len = self._replay_limit
            return
        self._replay_chunks.append(text)
        self._replay_len += len(text)
        while self._replay_len > self._replay_limit and self._replay_chunks:
            excess = self._replay_len - self._replay_limit
            oldest = self._replay_chunks[0]
            if len(oldest) <= excess:
                self._replay_chunks.popleft()
                self._replay_len -= len(oldest)
                self._track_evicted_modes_locked(oldest)
            else:
                self._track_evicted_modes_locked(oldest[:excess])
                self._replay_chunks[0] = oldest[excess:]
                self._replay_len -= excess
            self._replay_trimmed = True

    def _emit_text(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            self._append_replay_locked(text)
            callback = self._output_callback
        if callback is not None:
            try:
                callback(text)
            except Exception:
                pass

    def _drain_loop(self) -> None:
        fd = self._proc.fd
        eof_callback: Callable[[], None] | None = None
        try:
            while not self._stop_event.is_set():
                try:
                    ready, _, _ = select.select([fd], [], [], _READ_POLL_SECONDS)
                except (OSError, ValueError):
                    break
                if not ready:
                    if not _child_is_alive(self._proc):
                        # Drain any final buffered bytes once the child exits.
                        try:
                            tail = os.read(fd, _READ_CHUNK_BYTES)
                        except OSError:
                            tail = b""
                        if tail:
                            self._emit_text(self._decoder.decode(tail, final=False))
                            continue
                        break
                    continue
                try:
                    chunk = os.read(fd, _READ_CHUNK_BYTES)
                except OSError as exc:
                    if exc.errno in (errno.EINTR, errno.EAGAIN, errno.EWOULDBLOCK):
                        continue
                    if exc.errno in (errno.EIO, errno.EBADF):
                        break
                    break
                if not chunk:
                    break
                buf = bytearray(chunk)
                eof_hit = False
                while len(buf) < _MAX_DRAIN_BYTES and not self._stop_event.is_set():
                    try:
                        more_ready, _, _ = select.select([fd], [], [], 0)
                    except (OSError, ValueError):
                        break
                    if not more_ready:
                        break
                    try:
                        more = os.read(fd, min(_READ_CHUNK_BYTES, _MAX_DRAIN_BYTES - len(buf)))
                    except OSError as exc:
                        if exc.errno == errno.EINTR:
                            continue
                        if exc.errno == errno.EAGAIN:
                            break
                        eof_hit = True
                        break
                    if not more:
                        eof_hit = True
                        break
                    buf.extend(more)
                self._emit_text(self._decoder.decode(bytes(buf), final=False))
                if eof_hit:
                    break
            flushed = self._decoder.decode(b"", final=True)
            if flushed:
                self._emit_text(flushed)
        finally:
            self._stop_writer()
            with self._write_lock:
                with self._lock:
                    self._eof = True
                    eof_callback = self._eof_callback if not self._closed else None
                    self._close_pty_fd()
            _child_is_alive(self._proc)
            if eof_callback is not None:
                try:
                    eof_callback()
                except Exception:
                    pass


class PtyTerminalService(TerminalService):
    """Persistent main/sys PTYs gated by ExclusiveLease generation checks."""

    def __init__(
        self,
        config: WorkspaceConfig,
        *,
        main_argv: Sequence[str] | None = None,
        sys_argv: Sequence[str] | None = None,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        replay_chars: int = _DEFAULT_REPLAY_CHARS,
        tmux_client: TmuxClient | None = None,
        tmux_runner: RunnerFn | None = None,
        use_tmux: bool = False,
        sys_selection_bridge: Any | None = None,
        commands: Mapping[TerminalChannel, Mapping[str, Any]] | None = None,
    ) -> None:
        super().__init__(config, tmux_client=tmux_client, tmux_runner=tmux_runner)
        default_argv = _default_shell_argv()
        # Only the managed launcher may bootstrap code and reserve its launcher window.
        resolved_main = (
            main_argv
            if main_argv is not None
            else (build_tmux_attach_argv(config.tmux_socket, "code", create_if_missing=False)
                  if use_tmux else default_argv)
        )
        resolved_sys = (
            sys_argv
            if sys_argv is not None
            else (build_tmux_attach_argv(config.tmux_socket, "shell") if use_tmux else default_argv)
        )
        base_cwd = Path(cwd) if cwd is not None else config.docs_root
        self._argv: dict[TerminalChannel, tuple[str, ...]] = {
            "main": tuple(_validate_argv(resolved_main)),
            "sys": tuple(_validate_argv(resolved_sys)),
        }
        self._cwds: dict[TerminalChannel, Path] = {"main": base_cwd, "sys": base_cwd}
        self._envs: dict[TerminalChannel, dict[str, str] | None] = {
            "main": dict(env) if env is not None else None,
            "sys": dict(env) if env is not None else None,
        }
        for channel, spec in (commands or {}).items():
            if channel not in ("main", "sys"):
                raise ValueError(f"Unsupported terminal channel: {channel!r}")
            self._argv[channel] = tuple(_validate_argv(spec["argv"]))
            if spec.get("cwd") is not None:
                self._cwds[channel] = Path(spec["cwd"])
            if spec.get("env") is not None:
                self._envs[channel] = _overlay_env(spec["env"])
        self._replay_chars = _validate_replay_chars(replay_chars)
        self._pty_lock = threading.Lock()
        self._sessions: dict[TerminalChannel, PersistentPtySession] = {}
        self._closed = False
        self._sys_selection_bridge = sys_selection_bridge

    def argv_for(self, channel: TerminalChannel) -> tuple[str, ...]:
        """Return the argv this service spawns for a channel."""
        return self._argv[channel]

    @property
    def sys_selection_bridge(self) -> Any | None:
        """Return the optional NativeSelectionBridge bound to the independent /ws/sys channel."""
        return self._sys_selection_bridge

    def _ensure_session(self, channel: TerminalChannel) -> PersistentPtySession:
        with self._pty_lock:
            if self._closed:
                raise RuntimeError("PtyTerminalService is closed.")
            session = self._sessions.get(channel)
            if session is None or session.eof_reached():
                if session is not None:
                    session.close()
                session = PersistentPtySession(
                    self._argv[channel],
                    cwd=self._cwds[channel],
                    env=self._envs[channel],
                    replay_chars=self._replay_chars,
                )
                self._sessions[channel] = session
            return session

    def attach(self, channel: TerminalChannel, client_id: str, generation: int) -> None:
        """Lazily spawn or reuse the persistent PTY for this channel when ownership holds."""
        if not self.verify_owner(channel, client_id, generation):
            return
        self._ensure_session(channel)

    def bind_output(
        self,
        channel: TerminalChannel,
        client_id: str,
        generation: int,
        callback: Callable[[str], None] | None,
        *,
        on_eof: Callable[[], None] | None = None,
    ) -> str:
        """Atomically capture the replay snapshot and bind live output/EOF sinks for the owner."""
        if not self.verify_owner(channel, client_id, generation):
            return ""
        session = self._ensure_session(channel)
        return session.attach_output_and_snapshot(callback, on_eof=on_eof)

    def detach_output(self, channel: TerminalChannel, client_id: str, generation: int) -> None:
        """Detach the output sink without terminating the persistent PTY.

        A socket that closes mid-drag leaves a tmux copy-mode selection nobody reclaims,
        so the sys channel releases it here.
        """
        if not self.verify_owner(channel, client_id, generation):
            return
        with self._pty_lock:
            session = self._sessions.get(channel)
        if session is not None:
            if channel == "sys" and self._sys_selection_bridge is not None:
                seq = self._sys_selection_bridge.release_sequence()
                if seq is not None:
                    session.write_input(seq)
            session.set_output_callback(None, on_eof=None)

    def _owned_session(
        self, channel: TerminalChannel, client_id: str, generation: int,
    ) -> PersistentPtySession | None:
        if not self.verify_owner(channel, client_id, generation):
            return None
        with self._pty_lock:
            session = self._sessions.get(channel)
        if session is None or session.eof_reached():
            return None
        return session

    def send_input(self, channel: TerminalChannel, client_id: str, generation: int, data: str | bytes) -> bool:
        """Write input to the channel PTY strictly when (client_id, generation) owns the lease."""
        session = self._owned_session(channel, client_id, generation)
        if session is None:
            return False
        payload: str | bytes = data
        if channel == "sys" and self._sys_selection_bridge is not None and isinstance(data, str):
            payload = self._sys_selection_bridge.observe_input(data)
        session.write_input(payload)
        return True

    def release_sys_selection(self, client_id: str, generation: int) -> bool:
        """Emit User971 to the sys PTY when a native selection is pending and the client owns sys."""
        session = self._owned_session("sys", client_id, generation)
        if session is None or self._sys_selection_bridge is None:
            return False
        seq = self._sys_selection_bridge.release_sequence()
        if seq is None:
            return False
        session.write_input(seq)
        return True

    def init_sys_selection(self, client_id: str, generation: int, *, wait_s: float = 2.0) -> bool:
        """Bind the selection bridge to the sys PTY's tmux client, then clear any stale selection."""
        bridge = self._sys_selection_bridge
        if bridge is None:
            return False
        deadline = time.monotonic() + wait_s
        while True:
            session = self._owned_session("sys", client_id, generation)
            if session is None:
                return False
            if bridge.find_client(session.pid):
                seq = bridge.release_sequence(force=True)
                if seq is not None:
                    session.write_input(seq)
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def ack_sys_selection(self, client_id: str, generation: int) -> bool:
        """Before a paste, reclaim a pending selection with User972 and the tmux acknowledgement."""
        session = self._owned_session("sys", client_id, generation)
        if session is None:
            return False
        bridge = self._sys_selection_bridge
        if bridge is None or not bridge.needs_ack():
            return True
        return bridge.ack_release(session.write_input)

    def resize(self, channel: TerminalChannel, client_id: str, generation: int, rows: int, cols: int) -> bool:
        """Resize the channel PTY strictly when (client_id, generation) owns the lease."""
        session = self._owned_session(channel, client_id, generation)
        if session is None:
            return False
        session.resize(rows, cols)
        return True

    def session_for(self, channel: TerminalChannel) -> PersistentPtySession | None:
        """Return the active PersistentPtySession for channel, or None if not yet spawned."""
        with self._pty_lock:
            return self._sessions.get(channel)

    def reset(self, channel: TerminalChannel) -> None:
        """Close and clear one channel's persistent PTY so the next attach starts fresh."""
        with self._pty_lock:
            session = self._sessions.pop(channel, None)
        if session is not None:
            session.close()

    def close(self) -> None:
        """Terminate and close all managed persistent PTY sessions."""
        with self._pty_lock:
            self._closed = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()
