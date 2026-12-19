"""B5d port: native tmux drag selection through the real ``/ws/sys`` and a real tmux.

Ported from the frozen legacy suite ``MacOSConfigs/workspace/test/systerm.py``
(``test_tmux_native_drag`` and ``_native_interrupted_drags``). A mouse left-drag in the
standalone web shell enters tmux copy-mode, which belongs to the pane, not the client.
The rewrite must keep the legacy fix: the fragment records ownership on drag entry and
covers status/border releases, and the workspace reclaims a pending selection before the
next non-gesture input, on ``["selection_release"]``, on disconnect and (acknowledged with
``wait-for``) before a paste.

Isolation:
- ``python -m mpworkspace --use-tmux`` runs as a subprocess on ``127.0.0.1:0`` with
  temporary docs/state/cache/home directories, built by the rewrite's own config and app
  factory. Its terminals run the packaged claude-select launcher, which creates ``=shell``,
  registers ``@cs_web_split`` and sources the packaged native-selection fragment.
- The rewrite addresses tmux only by socket name (``-L``). ``TMUX_TMPDIR`` points at the
  private temporary directory, so its ``-L <name>`` and this test's ``-S <path>`` name the
  same socket file inside that directory. ``TMUX``/``TMUX_PANE`` are removed everywhere.
- The tmux server loads only a sanitized copy of the packaged ``tmux.conf`` (``-f``): the
  ``pane-set-clipboard -> pbcopy`` hook is dropped (as legacy did) and the bell URL no longer
  names port 8850. ``~/.tmux.conf`` is never read; the fixture asserts ``#{config_files}``.
- Cleanup: SIGTERM/SIGKILL by PID for processes this test started, then
  ``tmux -S <sock> kill-server`` and a by-PID check of the tmux server.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import itertools
import json
import os
from pathlib import Path
import pty
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time

import pytest

from _claude_select_bin import build_repo_claude_select, stage_assets_root

TMUX_BIN = "/opt/homebrew/bin/tmux"
_PLATFORM = Path(__file__).resolve().parents[2]
_ASSETS = _PLATFORM / "packages" / "integrations" / "claude" / "src" / "mpclaude" / "assets"
_PACKAGED_CONF = _ASSETS / "tmux.conf"
_PACKAGED_CLEAR = _ASSETS / "tmux-native-selection-clear.conf"
_FORBIDDEN_PORTS = frozenset(range(8850, 8861)) | {9223}
_PROD_BELL_URL = "http://127.0.0.1:8850/api/push/bell"
_DEAD_BELL_URL = "http://127.0.0.1:9/api/push/bell"

NATIVE_WORD = "NATIVE_DRAG_42"
_ENCODED = base64.b64encode(NATIVE_WORD.encode()).decode()
_OSC52_RE = re.compile(r"\x1b\]52;([^;]*);([A-Za-z0-9+/=]*)(?:\x07|\x1b\\)")
_PANE_FMT = "#{pane_in_mode}|#{pane_mode}|#{selection_present}|#{@cs_web_retained}"
_CLIENTS_FMT = "#{client_name}|#{client_tty}|#{client_pid}|#{client_height}|#{client_width}"
_LISTENING_RE = re.compile(r"^listening (http://127\.0\.0\.1:(\d+))$", re.MULTILINE)

pytestmark = pytest.mark.skipif(not os.access(TMUX_BIN, os.X_OK), reason=f"{TMUX_BIN} is not installed")


def _tmux_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
    env["TERM"] = "xterm-256color"
    return env


def _retained(state: str) -> bool:
    return state.startswith("1|copy-mode|1|%")


def _cleared(state: str) -> bool:
    return state == "0|||"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Conn:
    """One ``/ws/sys`` client; a reader task accumulates the stdout stream and other frames."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self.out = ""
        self.frames: list[list] = []
        self._changed = asyncio.Event()
        self.closed = asyncio.Event()
        self._task = asyncio.ensure_future(self._read())

    async def _read(self) -> None:
        try:
            while True:
                raw = await self.ws.read_message()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(msg, list) and msg and msg[0] == "stdout" and len(msg) > 1:
                    self.out += str(msg[1])
                elif isinstance(msg, list):
                    self.frames.append(msg)
                self._changed.set()
        finally:
            self.closed.set()
            self._changed.set()

    @property
    def close_code(self):
        return self.ws.close_code

    def mark(self) -> int:
        return len(self.out)

    def since(self, mark: int) -> str:
        return self.out[mark:]

    async def wait_for(self, pred, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if pred():
                return True
            if self.closed.is_set():
                return pred()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._changed.clear()
            if pred():
                return True
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=remaining)
            except TimeoutError:
                return pred()

    async def wait_text(self, want: str, mark: int, timeout: float) -> bool:
        return await self.wait_for(lambda: want in self.out[mark:], timeout)

    async def send(self, frame: list) -> None:
        await self.ws.write_message(json.dumps(frame))

    async def stdin(self, text: str) -> None:
        await self.send(["stdin", text])

    async def close(self, timeout: float = 3.0) -> bool:
        """Close like a page going away; True once the socket really closed within timeout."""
        self.ws.close()
        try:
            await asyncio.wait_for(self.closed.wait(), timeout=timeout)
        except TimeoutError:
            return False
        return True

    async def dispose(self) -> None:
        # Always call close(): after a server-side close (4409, 1001) tornado still holds the protocol.
        was_open = not self.closed.is_set()
        self.ws.close()
        if was_open:
            try:
                await asyncio.wait_for(self.closed.wait(), timeout=3)
            except TimeoutError:
                pass
        if not self._task.done():
            self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass


class Viewer:
    """A second plain tmux client on ``=shell`` in its own PTY, drained by the event loop."""

    def __init__(self, harness: Harness) -> None:
        self._loop = asyncio.get_running_loop()
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        try:
            self.proc = subprocess.Popen(harness.tm + ["attach-session", "-t", "=shell"], stdin=slave, stdout=slave,
                                         stderr=slave, env=_tmux_env(), start_new_session=True)
        except BaseException:
            os.close(master)
            os.close(slave)
            raise
        os.close(slave)
        harness.viewers.append(self)
        self.master = master
        self.received = 0
        self._open = True
        self._loop.add_reader(master, self._drain)

    def _drain(self) -> None:
        try:
            data = os.read(self.master, 65536)
        except OSError:
            data = b""
        if data:
            self.received += len(data)
        else:
            self._loop.remove_reader(self.master)

    def write(self, data: bytes) -> None:
        os.write(self.master, data)

    async def close(self) -> None:
        if not self._open:
            return
        self._open = False
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
            end = time.monotonic() + 3
            while self.proc.poll() is None and time.monotonic() < end:
                await asyncio.sleep(0.05)
            if self.proc.poll() is None:
                self.proc.kill()  # only this fixture's client, never its tmux server
            self.proc.wait(timeout=3)
        finally:
            self._loop.remove_reader(self.master)
            os.close(self.master)

    def kill_sync(self) -> None:
        if not self._open:
            return
        self._open = False
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=3)
        try:
            self._loop.remove_reader(self.master)
        except Exception:
            pass
        os.close(self.master)


class Harness:
    """Owns the temp tree, the workspace subprocess, the private tmux socket and the WS clients."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="mpnd-", dir="/tmp"))
        real = Path(os.path.realpath(self.root))
        self.socket_name = f"mpnd{os.getpid()}"
        self.sock = str(real / f"tmux-{os.getuid()}" / self.socket_name)
        self.tm = [TMUX_BIN, "-S", self.sock]
        self.loop = asyncio.new_event_loop()
        self.proc: subprocess.Popen | None = None
        self.log_path = self.root / "workspace.log"
        self._log = None
        self.base = ""
        self.port = 0
        self.conn: Conn | None = None
        self.conns: list[Conn] = []
        self.viewers: list[Viewer] = []
        self.tmux_server_pid = 0
        self._drags = itertools.count(1)

    # ── lifecycle ─────────────────────────────────────────────────────────

    def run(self, coro, timeout: float = 90.0):
        return self.loop.run_until_complete(asyncio.wait_for(coro, timeout=timeout))

    def _write_conf(self) -> Path:
        text = _PACKAGED_CONF.read_text(encoding="utf-8")
        kept = [line for line in text.splitlines(keepends=True)
                if not line.lstrip().startswith("set-hook -g pane-set-clipboard ")]
        sanitized = "".join(kept).replace(_PROD_BELL_URL, _DEAD_BELL_URL)
        assert "pbcopy" not in "".join(line for line in kept if not line.lstrip().startswith("#"))
        assert not any(str(port) in sanitized for port in _FORBIDDEN_PORTS), "test tmux.conf still names a forbidden port"
        conf = self.root / "tmux.conf"
        conf.write_text(sanitized, encoding="utf-8")
        return conf

    def _server_env(self, conf: Path, home: Path) -> dict[str, str]:
        drop_prefixes = ("CLAUDE_SELECT_", "WORKSPACE_", "MP_", "MCFG_", "TMUX")
        env = {k: v for k, v in os.environ.items() if not k.startswith(drop_prefixes)}
        pythonpath = sorted(str(p) for p in [*_PLATFORM.glob("packages/*/src"),
                                              *_PLATFORM.glob("packages/integrations/*/src")])
        env.update({
            "TMUX_TMPDIR": str(self.root),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "PATH": "/opt/homebrew/bin:" + env.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": os.pathsep.join(pythonpath),
            "PYTHONDONTWRITEBYTECODE": "1",
            "MP_PYTHON": sys.executable,
            "SHELL": "/bin/zsh",
            "CLAUDE_SELECT_BIN": str(self._launcher),
            "CLAUDE_SELECT_TMUX_BIN": TMUX_BIN,
            "CLAUDE_SELECT_TMUX_CONF": str(conf),
            "CLAUDE_SELECT_TEST_SHELL": "1",
            "MACTRL_ASSETS_DIR": str(stage_assets_root(self.root)),
        })
        return env

    def start(self) -> None:
        home = self.root / "home"
        for sub in ("docs", "state", "cache", "projects", "home", "home/.config", "home/.claude"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        conf = self._write_conf()
        self._launcher = build_repo_claude_select()
        cmd = [sys.executable, "-m", "mpworkspace", "--docs-root", str(self.root / "docs"),
               "--state-dir", str(self.root / "state"), "--cache-dir", str(self.root / "cache"),
               "--host", "127.0.0.1", "--port", "0", "--serve-offset", "0", "--use-tmux",
               "--tmux-socket", self.socket_name, "--claude-select", str(self._launcher), "--no-background",
               "--sessions-root", str(self.root / "projects")]
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(cmd, env=self._server_env(conf, home), cwd=str(self.root),
                                     stdin=subprocess.DEVNULL, stdout=self._log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while True:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
            match = _LISTENING_RE.search(text)
            if match:
                self.base, self.port = match.group(1), int(match.group(2))
                break
            if self.proc.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"mpworkspace failed to start (rc={self.proc.poll()}): {text[-2000:]!r}")
            time.sleep(0.05)
        assert self.port not in _FORBIDDEN_PORTS, self.port

    def server_log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
        except OSError:
            return ""

    def stop(self) -> None:
        try:
            for viewer in list(self.viewers):
                try:
                    viewer.kill_sync()
                except Exception:
                    pass
            for conn in list(self.conns):
                try:
                    self.run(conn.dispose(), timeout=10)
                except Exception:
                    pass
            pid = self.tmux("display-message", "-p", "#{pid}")
            if pid.isdigit():
                self.tmux_server_pid = int(pid)
            if self.proc is not None:
                if self.proc.poll() is None:
                    self.proc.send_signal(signal.SIGTERM)
                    try:
                        self.proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=5)
            if os.path.exists(self.sock):
                subprocess.run(self.tm + ["kill-server"], capture_output=True, env=_tmux_env(), timeout=10)
            if self.tmux_server_pid:
                end = time.monotonic() + 5
                while _pid_alive(self.tmux_server_pid) and time.monotonic() < end:
                    time.sleep(0.05)
                if _pid_alive(self.tmux_server_pid):
                    comm = subprocess.run(["ps", "-p", str(self.tmux_server_pid), "-o", "comm="],
                                          capture_output=True, text=True).stdout
                    if "tmux" in comm:
                        os.kill(self.tmux_server_pid, signal.SIGKILL)
        finally:
            if self._log is not None:
                self._log.close()
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
                self.loop.run_until_complete(self.loop.shutdown_default_executor())
            finally:
                self.loop.close()
            shutil.rmtree(self.root, ignore_errors=True)

    # ── tmux (always -S <private socket>) ─────────────────────────────────

    def tmux_raw(self, *args: str) -> str:
        res = subprocess.run(self.tm + list(args), capture_output=True, text=True, env=_tmux_env(), timeout=10)
        return res.stdout

    def tmux(self, *args: str) -> str:
        return self.tmux_raw(*args).strip()

    def pane(self, target: str = "=shell:") -> str:
        return self.tmux("display-message", "-t", target, "-p", _PANE_FMT)

    def pane_id(self) -> str:
        return self.tmux("display-message", "-t", "=shell:", "-p", "#{pane_id}")

    def clients(self) -> str:
        return self.tmux("list-clients", "-t", "=shell", "-F", _CLIENTS_FMT)

    def identity(self) -> list[str]:
        return self.clients().split("|")[:3]

    def scroll_pos(self, pane: str) -> str:
        return self.tmux("display-message", "-t", pane, "-p", "#{scroll_position}")

    async def wait_pane(self, pred, timeout: float = 3.0, *, target: str = "=shell:") -> tuple[bool, str]:
        end = time.monotonic() + timeout
        while True:
            state = self.pane(target)
            if pred(state):
                return True, state
            if time.monotonic() >= end:
                return False, state
            await asyncio.sleep(0.05)

    async def wait_tmux(self, probe, pred, timeout: float = 3.0):
        end = time.monotonic() + timeout
        while True:
            value = probe()
            if pred(value):
                return True, value
            if time.monotonic() >= end:
                return False, value
            await asyncio.sleep(0.05)

    async def observe_unchanged(self, probe, expected, window: float):
        """Absence check: poll for the whole window; return the first divergent value or None."""
        end = time.monotonic() + window
        while time.monotonic() < end:
            value = probe()
            if value != expected:
                return value
            await asyncio.sleep(0.03)
        value = probe()
        return None if value == expected else value

    # ── /ws/sys ──────────────────────────────────────────────────────────

    async def connect(self) -> Conn:
        from tornado.httpclient import HTTPRequest
        from tornado.websocket import websocket_connect

        ws = await websocket_connect(HTTPRequest(f"ws://127.0.0.1:{self.port}/ws/sys",
                                                 headers={"Origin": self.base}))
        conn = Conn(ws)
        self.conns.append(conn)
        return conn

    async def ensure_ready(self, *, size: tuple[int, int] = (24, 80)) -> Conn:
        """Per-case precondition: a live /ws/sys, one 24x80 =shell client and a clean pane."""
        if self.conn is None or self.conn.closed.is_set():
            self.conn = await self.connect()
        ok, _ = await self.wait_tmux(self.clients, lambda c: len(c.splitlines()) == 1 and c.count("|") == 4,
                                     timeout=20)
        assert ok, f"no single =shell client: {self.clients()!r} log={self.server_log()!r}"
        rows, cols = size
        if self.clients().split("|")[3:] != [str(rows), str(cols)]:
            await self.conn.send(["set_size", rows, cols])
            ok, client = await self.wait_tmux(self.clients, lambda c: c.split("|")[3:] == [str(rows), str(cols)])
            assert ok, f"client did not take {rows}x{cols}: {client!r}"
        if self.pane().startswith("1|"):
            self.tmux("send-keys", "-t", self.pane_id(), "-X", "cancel")
            await self.wait_pane(_cleared)
        return self.conn

    async def start_drag(self, conn: Conn) -> tuple[bool, int, int]:
        """Drag over the word through the real WS without releasing the mouse."""
        token = 1000 + next(self._drags)
        mark = conn.mark()
        # Do not send set_size here: a resize makes tmux mark the client for a full redraw,
        # and tty_client_ready drops an OSC 52 written to a redrawing client (tmux 3.8 tty.c).
        await conn.stdin(f"printf '\\033[2J\\033[4;9H[%s]\\033[8;1H%s\\n' {NATIVE_WORD} DRAWN_$(({token}+1))\n")
        drawn = await conn.wait_text(f"DRAWN_{token + 1}", mark, timeout=6)
        drawn = drawn and f"[{NATIVE_WORD}]" in conn.since(mark)
        lines = self.tmux_raw("capture-pane", "-p", "-t", self.pane_id()).split("\n")
        drawn = drawn and len(lines) > 3 and lines[3].startswith(" " * 8 + f"[{NATIVE_WORD}]")
        await asyncio.sleep(0.3)  # pacing (legacy): let this screen and the status bar redraw settle
        x, y = 10, 4
        end_x = x + len(NATIVE_WORD) - 1
        # Pace events like a hand drag: entering copy-mode marks PANE_REDRAW, and tmux 3.8
        # skips the clipboard write of a copy made before that redraw (window-copy.c).
        for sgr in (f"\x1b[<0;{x};{y}M", f"\x1b[<32;{x + 1};{y}M", f"\x1b[<32;{end_x};{y}M"):
            await conn.stdin(sgr)
            await asyncio.sleep(0.06)
        return drawn, end_x, y

    async def drag(self, conn: Conn) -> tuple[str, str]:
        """Normal in-pane release; return (stdout after the release, pane state)."""
        _, end_x, y = await self.start_drag(conn)
        mark = conn.mark()
        await conn.stdin(f"\x1b[<0;{end_x};{y}m")
        # The copy may end with ST; collect the whole window so a duplicate copy is counted too.
        await conn.wait_text(f";{_ENCODED}", mark, timeout=2)
        await asyncio.sleep(0.2)  # absence window (legacy): a second OSC 52 would land here
        return conn.since(mark), self.pane()

    async def command(self, conn: Conn, token: str, n: int, *, lead: str = "", timeout: float = 6.0):
        """The whole command really ran: the echo shows $((...)), only execution prints the sum."""
        mark = conn.mark()
        await conn.stdin(f"{lead}printf '%s\\n' {token}_$(({n}+1))\n")
        ok = await conn.wait_text(f"{token}_{n + 1}", mark, timeout=timeout)
        return ok, conn.since(mark)

    def recover(self, ok: bool) -> None:
        # Only after a red check: restore the test pane so later cases keep their precondition.
        if not ok and self.pane().startswith("1|copy-mode|"):
            self.tmux("send-keys", "-t", self.pane_id(), "-X", "cancel")


@pytest.fixture(scope="module")
def h():
    harness = Harness()
    try:
        harness.start()
        harness.conn = harness.run(harness.connect())
        ok, clients = harness.run(harness.wait_tmux(
            harness.clients, lambda c: len(c.splitlines()) == 1 and c.count("|") == 4, timeout=20))
        assert ok, f"=shell client never attached: {clients!r} log={harness.server_log()!r}"
        conf = harness.tmux("display-message", "-p", "#{config_files}")
        assert conf == str(harness.root / "tmux.conf") or os.path.realpath(conf) == os.path.realpath(
            harness.root / "tmux.conf"), f"test tmux server loaded unexpected config: {conf!r}"
        yield harness
    finally:
        harness.stop()


def _tail(text: str, n: int = 160) -> str:
    return repr(text[-n:])


# ── B5d: retained selection on the exclusive web client ─────────────────────


def test_b5d_prerequisite_registration_and_fragment(h: Harness) -> None:
    clients = h.tmux("list-clients", "-t", "=shell", "-F", "#{client_name}\t#{client_tty} #{client_pid}")
    registration = h.tmux("show-options", "-sqv", "@cs_web_split")
    parts = clients.split("\t")
    assert len(parts) == 2 and registration and parts[1] == registration, (
        "B5d prerequisite: exactly one =shell client whose tty/PID matches the split registration",
        clients, registration)
    loaded = h.tmux("show-options", "-sqv", "@cs_web_selection_clear")
    protocol = h.tmux("show-options", "-sqv", "@cs_web_selection_protocol")
    assert loaded.endswith("tmux-native-selection-clear.conf") and os.path.exists(loaded) and (
        os.path.realpath(loaded) == os.path.realpath(_PACKAGED_CLEAR)) and protocol == "2", (
        "B5d: claude-select loads the packaged fragment for the declared split (never sourced by the test)",
        loaded, protocol)


def test_b5d_in_pane_release_copies_once_and_retains(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        buf, state = await h.drag(conn)
        copies = _OSC52_RE.findall(buf)
        h.recover(_retained(state))
        return copies, state, buf

    copies, state, buf = h.run(case())
    assert copies in ([("", _ENCODED)], [("c", _ENCODED)]), (
        "B5d: an in-pane release returns exactly one accurate OSC 52", copies, _tail(buf, 200))
    assert _retained(state), ("B5d: on the exclusive web client tmux keeps the selection and the marker", state)


def test_b5d_next_command_reclaims_first(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        ok, out = await h.command(conn, "NATIVE_NEXT", 72)
        after = h.pane()
        h.recover(ok and _cleared(after))
        return state, ok, after, out

    state, ok, after, out = h.run(case())
    assert _retained(state), ("B5d next-command precondition: selection retained", state)
    assert ok and _cleared(after), ("B5d: the next command runs completely and the selection is reclaimed",
                                    after, _tail(out))


def test_b5d_prefix_key_after_retained_selection(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        await conn.stdin("\x02")
        await conn.stdin("r")
        _, after_prefix = await h.wait_pane(_cleared)
        ok, out = await h.command(conn, "NATIVE_PREFIX", 4)
        h.recover(_cleared(after_prefix) and ok)
        return state, after_prefix, ok, out

    state, after_prefix, ok, out = h.run(case())
    assert _retained(state) and _cleared(after_prefix) and ok, (
        "B5d: Ctrl-B r on a retained selection is still the prefix command, the selection is reclaimed "
        "and the next command runs", state, after_prefix, _tail(out))


def test_b5d_first_wheel_is_native_scroll(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        await conn.stdin("\x1b[<64;10;4M")
        ok_wheel, wheel = await h.wait_pane(lambda s: s == "1|copy-mode|0|")
        await conn.stdin("q")
        ok_q, after_q = await h.wait_pane(_cleared)
        h.recover(ok_wheel and ok_q)
        return state, ok_wheel, wheel, ok_q, after_q

    state, ok_wheel, wheel, ok_q, after_q = h.run(case())
    assert _retained(state) and ok_wheel and ok_q, (
        "B5d: the first wheel on a retained selection enters native scrolling (no old selection, no marker) "
        "and q leaves it", state, wheel, after_q)


def test_b5d_paste_after_pending_selection(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        pane = h.pane_id()
        frames_before = len(conn.frames)
        await conn.send(["paste", "echo NATIVE_PASTE_$((6+1))"])
        # Legacy slept 0.5 s here so the paste lands before Enter; poll the pane instead.
        landed, _ = await h.wait_tmux(lambda: h.tmux("capture-pane", "-p", "-t", pane),
                                      lambda text: "echo NATIVE_PASTE_$((6+1))" in text)
        after_paste = h.pane()
        mark = conn.mark()
        await conn.stdin("\r")
        ok = await conn.wait_text("NATIVE_PASTE_7", mark, timeout=6)
        after = h.pane()
        h.recover(ok and _cleared(after))
        return state, landed, after_paste, ok, after, conn.since(mark), conn.frames[frames_before:]

    state, landed, after_paste, ok, after, out, frames = h.run(case())
    assert _retained(state) and ok and _cleared(after), (
        "B5d: paste on a retained selection reclaims it first and the pasted text runs in the shell",
        state, after, _tail(out), frames)
    # Not in legacy: the Enter above reclaims on its own (User971), which hides a paste that skipped the
    # User972 + wait-for acknowledgement. The ack orders the reclaim before tmux writes the paste.
    assert landed and _cleared(after_paste), (
        "paste ack: the selection is already reclaimed when the pasted text reaches the shell",
        landed, after_paste, frames)


def test_b5d_selection_release_message_reclaims(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        await conn.send(["selection_release"])
        ok_rel, after_rel = await h.wait_pane(_cleared)
        ok, out = await h.command(conn, "NATIVE_RELEASE", 8)
        h.recover(ok_rel and ok)
        return state, ok_rel, after_rel, ok, out

    state, ok_rel, after_rel, ok, out = h.run(case())
    assert _retained(state) and ok_rel and ok, (
        "B5d: the split-collapse message reclaims the selection, later commands run normally",
        state, after_rel, _tail(out))


def test_b5d_shared_viewers_copy_and_cancel(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        viewer = Viewer(h)
        try:
            attached, clients = await h.wait_tmux(h.clients, lambda c: len(c.splitlines()) == 2, timeout=5)
            buf, state = await h.drag(conn)
        finally:
            await viewer.close()
        await h.wait_tmux(h.clients, lambda c: len(c.splitlines()) == 1, timeout=5)
        h.recover(_cleared(state))
        return attached, clients, buf, state

    attached, clients, buf, state = h.run(case())
    assert attached, ("B5d shared-viewer precondition: a second client attached to =shell", clients)
    assert _cleared(state) and len(re.findall(r"\x1b\]52;", buf)) == 1, (
        "B5d: with two clients viewing, a release behaves like stock tmux: one copy, no retain, no marker",
        state, _tail(buf, 120))


def test_b5d_late_attached_client_reclaims(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        late = Viewer(h)
        try:
            attached, clients = await h.wait_tmux(h.clients, lambda c: len(c.splitlines()) == 2, timeout=5)
            end = time.monotonic() + 2
            while late.received == 0 and time.monotonic() < end:
                await asyncio.sleep(0.02)
            mark = conn.mark()
            late.write(b"echo NATIVE_LATE_$((2+1))\r")
            ok = await conn.wait_text("NATIVE_LATE_3", mark, timeout=6)
            after = h.pane()
            out = conn.since(mark)
        finally:
            await late.close()
        await h.wait_tmux(h.clients, lambda c: len(c.splitlines()) == 1, timeout=5)
        h.recover(ok and _cleared(after))
        return state, attached, clients, ok, after, out

    state, attached, clients, ok, after, out = h.run(case())
    assert attached, ("B5d late-client precondition: a second client attached to =shell", clients)
    assert _retained(state) and ok and _cleared(after), (
        "B5d: a client attaching during a retained selection gets its first line into the shell "
        "(tmux hook reclaims)", state, after, _tail(out))


def test_b5d_takeover_reclaims(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        w_new = await h.connect()
        h.conn = w_new
        mark = w_new.mark()
        await w_new.stdin("echo NATIVE_TAKE_$((4+1))\n")
        ok = await w_new.wait_text("NATIVE_TAKE_5", mark, timeout=6)
        try:
            await asyncio.wait_for(conn.closed.wait(), timeout=1.5)
        except TimeoutError:
            pass
        after = h.pane()
        h.recover(ok and _cleared(after))
        return state, ok, conn.close_code, after, w_new.since(mark)

    state, ok, code, after, out = h.run(case())
    assert _retained(state) and ok and code == 4409 and _cleared(after), (
        "B5d: another page taking over during a retained selection: old page 4409, the new page's "
        "first key runs, selection reclaimed", state, code, after, _tail(out))


def test_b5d_page_disconnect_reclaims(h: Harness) -> None:
    async def case():
        conn = await h.ensure_ready()
        _, state = await h.drag(conn)
        conn.ws.close()
        ok_close, after_close = await h.wait_pane(_cleared)
        w_back = await h.connect()
        h.conn = w_back
        ok, out = await h.command(w_back, "NATIVE_REOPEN", 9)
        h.recover(ok_close and ok)
        return state, ok_close, after_close, ok, out

    state, ok_close, after_close, ok, out = h.run(case())
    assert _retained(state) and ok_close and ok, (
        "B5d: the page disconnecting during a retained selection reclaims it; after reconnecting the "
        "first command runs", state, after_close, _tail(out))


# ── B5d: interrupted gestures (release lost or on the status bar) ───────────


async def _interrupt_ready(h: Harness, label: str):
    conn = await h.ensure_ready()
    pane = h.pane_id()
    client = h.clients()
    size = client.split("|")
    status = h.tmux("display-message", "-t", "=shell:", "-p", "#{status}|#{status-position}")
    ready = (pane.startswith("%") and len(size) == 5 and size[3:] == ["24", "80"]
             and status == "2|bottom" and _cleared(h.pane(pane)))
    assert ready, (f"B5d {label} precondition: real pane, single 24x80 client, status bar on the last two rows",
                   pane, client, status, h.pane(pane))
    return conn, pane, int(size[3]), size[:3]


async def _start_interrupted(h: Harness, conn: Conn, pane: str, label: str):
    drawn, end_x, y = await h.start_drag(conn)
    selected, before = await h.wait_pane(lambda s: s.startswith("1|copy-mode|1|"), target=pane)
    assert drawn and selected and before == f"1|copy-mode|1|{pane}", (
        f"B5d {label} precondition: a real left drag selected text and registered the pane before release",
        drawn, before)
    return end_x, y


async def _first_key(h: Harness, label: str, number: int, *, release_y=None, same_frame: bool = False):
    conn, pane, height, _ = await _interrupt_ready(h, label)
    end_x, drag_y = await _start_interrupted(h, conn, pane, label)
    before = h.pane(pane)
    lead = ""
    if release_y is not None:
        row = drag_y if release_y == "pane" else (height - 1 if release_y == "status1" else height)
        release = f"\x1b[<0;{end_x};{row}m"
        if same_frame:
            lead = release  # one stdin payload; two WS frames would not test the same thing
        else:
            await conn.stdin(release)
            await asyncio.sleep(0.08)  # pacing (legacy): a status release may reclaim now or at the first key
    ok, out = await h.command(conn, "NATIVE_INTERRUPT", number, lead=lead, timeout=3)
    after = h.pane(pane)
    h.recover(ok and _cleared(after))
    return ok, before, after, out


def test_b5d_release_on_status_row1_then_first_key(h: Harness) -> None:
    ok, before, after, out = h.run(_first_key(h, "status row 1 release", 100, release_y="status1"))
    assert ok and _cleared(after), ("B5d release on status row 1: the first command runs completely and "
                                    "copy-mode is left", before, after, _tail(out, 140))


def test_b5d_release_on_status_row2_then_first_key(h: Harness) -> None:
    ok, before, after, out = h.run(_first_key(h, "status row 2 release", 101, release_y="status2"))
    assert ok and _cleared(after), ("B5d release on status row 2: the first command runs completely and "
                                    "copy-mode is left", before, after, _tail(out, 140))


def test_b5d_status_row2_release_and_key_in_same_frame(h: Harness) -> None:
    ok, before, after, out = h.run(_first_key(h, "status row 2 release + key, one frame", 102,
                                              release_y="status2", same_frame=True))
    assert ok and _cleared(after), ("B5d status row 2 release and first key in one frame: the command runs "
                                    "completely and copy-mode is left", before, after, _tail(out, 140))


def test_b5d_in_pane_release_and_key_in_same_frame(h: Harness) -> None:
    ok, before, after, out = h.run(_first_key(h, "in-pane release + key, one frame", 106,
                                              release_y="pane", same_frame=True))
    assert ok and _cleared(after), ("B5d in-pane release and first key in one frame: the command runs "
                                    "completely and copy-mode is left", before, after, _tail(out, 140))


def test_b5d_missing_release_then_first_key(h: Harness) -> None:
    ok, before, after, out = h.run(_first_key(h, "no release, direct typing", 103))
    assert ok and _cleared(after), ("B5d missing release then first key: the command runs completely and "
                                    "copy-mode is left", before, after, _tail(out, 140))


def test_b5d_missing_release_then_blur(h: Harness) -> None:
    async def case():
        conn, pane, _, _ = await _interrupt_ready(h, "no release, blur")
        await _start_interrupted(h, conn, pane, "no release, blur")
        before = h.pane(pane)
        await conn.send(["selection_release"])
        released, after = await h.wait_pane(_cleared, target=pane)
        # Must leave before any key: the keyboard path must not clean up for the blur path.
        h.recover(released)
        ok, out = await h.command(conn, "NATIVE_INTERRUPT", 104, timeout=3)
        return released, ok, before, after, out

    released, ok, before, after, out = h.run(case())
    assert released and ok, ("B5d missing release then blur: selection_release alone reclaims, the first "
                             "command runs", before, after, _tail(out, 140))


def test_b5d_missing_release_then_disconnect_and_reconnect(h: Harness) -> None:
    async def case():
        conn, pane, _, identity = await _interrupt_ready(h, "no release, disconnect")
        await _start_interrupted(h, conn, pane, "no release, disconnect")
        before = h.pane(pane)
        socket_closed = await conn.close()
        closed, after = await h.wait_pane(_cleared, target=pane)
        # Checked before reconnecting so the open-time cleanup cannot hide a missing close-time one.
        still_attached = h.identity() == identity
        w = await h.connect()
        h.conn = w
        ok, out = await h.command(w, "NATIVE_INTERRUPT", 105, timeout=3)
        reconnected = h.identity() == identity and _cleared(h.pane(pane))
        h.recover(ok and reconnected)
        return socket_closed, closed, still_attached, ok, reconnected, before, after, h.clients(), out

    socket_closed, closed, still_attached, ok, reconnected, before, after, clients, out = h.run(case())
    assert socket_closed and closed and still_attached and ok and reconnected, (
        "B5d missing release then disconnect: copy-mode left with no WS, reconnecting the same client runs "
        "the first command", before, socket_closed, after, still_attached, clients, _tail(out, 140))


def _scrollback(h: Harness):
    async def setup(conn: Conn, pane: str):
        mark = conn.mark()
        await conn.stdin("for i in {1..80}; do echo SCROLL_$i; done\n")
        history = await conn.wait_text("SCROLL_80", mark, timeout=3)
        await conn.stdin("\x1b[<64;10;4M")
        scrolled, before = await h.wait_pane(lambda s: s == "1|copy-mode|0|", target=pane)
        # tmux 3.8 uses the first wheel report to open copy-mode at offset zero;
        # only a second report scrolls the already-open mode.
        await conn.stdin("\x1b[<64;10;4M")
        _, pos = await h.wait_tmux(lambda: h.scroll_pos(pane), lambda p: p not in ("", "0"), timeout=2)
        return history, scrolled, before, pos
    return setup


def test_b5d_native_scrollback_survives_blur_and_reconnect(h: Harness) -> None:
    async def case():
        conn, pane, _, identity = await _interrupt_ready(h, "native scrollback")
        history, scrolled, before, pos = await _scrollback(h)(conn, pane)
        await conn.send(["selection_release"])
        # Absence check (legacy waited 0.25 s): poll the whole window, send nothing that re-enters copy-mode.
        probe = lambda: (h.pane(pane), h.scroll_pos(pane))  # noqa: E731
        focus_diverged = await h.observe_unchanged(probe, (before, pos), 0.25)
        after_focus = probe()
        socket_closed = await conn.close()
        w = await h.connect()
        h.conn = w
        await w.wait_for(lambda: any(f and f[0] == "setup" for f in w.frames), timeout=3)
        # The open-time reclaim runs after the handshake; observe long enough for it to land.
        reopen_diverged = await h.observe_unchanged(probe, (before, pos), 0.5)
        after_reopen = probe()
        same_client = h.identity() == identity
        return (history, scrolled, before, pos, focus_diverged, after_focus, socket_closed, reopen_diverged,
                after_reopen, same_client, h.clients())

    (history, scrolled, before, pos, focus_diverged, after_focus, socket_closed, reopen_diverged, after_reopen,
     same_client, clients) = h.run(case())
    assert (history and scrolled and pos.isdigit() and int(pos) > 0 and socket_closed and focus_diverged is None
            and reopen_diverged is None and after_focus == after_reopen == (before, pos) and same_client), (
        "B5d native scrollback (not a drag): blur and disconnect/reconnect keep the mode and scroll position",
        (before, pos), focus_diverged, after_focus, socket_closed, reopen_diverged, after_reopen, clients)


def test_b5d_native_scrollback_still_exits_with_q(h: Harness) -> None:
    async def case():
        if h.conn is None or h.conn.closed.is_set():
            h.conn = await h.connect()
        conn = h.conn
        pane = h.pane_id()
        state = h.pane(pane)
        if not state.startswith("1|copy-mode|0|"):
            # The previous case failed and left no scrollback mode; recreate it on this connection.
            if state.startswith("1|"):
                h.tmux("send-keys", "-t", pane, "-X", "cancel")
                await h.wait_pane(_cleared, target=pane)
            await _scrollback(h)(conn, pane)
        before = h.pane(pane)
        await conn.stdin("q")
        exited, after = await h.wait_pane(_cleared, target=pane)
        h.recover(exited)
        return before, exited, after

    before, exited, after = h.run(case())
    assert before.startswith("1|copy-mode|0|"), ("B5d scrollback q precondition: native scrollback active", before)
    assert exited, ("B5d native scrollback still exits with q", before, after)
