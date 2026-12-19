"""S11 port: browser native drag and OSC 52 clipboard, real Edge + real /ws/sys + real private tmux.

Ported from the frozen legacy suite ``MacOSConfigs/workspace/test/systerm.py`` (S11
``test_native_drag`` with ``SELECTION_PROBE``/``selection_input_frames``, the S12k
``selection_release`` check) and the OSC 52 rules of ``MacOSConfigs/workspace/test/osc52.py``,
plus the legacy client contract in ``MacOSConfigs/workspace/static/app.js`` (OSC 52 handler and
shared ``pendingClip`` at lines 311-379; ``selection_release`` on target switch, collapse, window
blur and focusout at lines 8960-8968, 9219-9229 and 9357-9373).

Stack under test, end to end:
- ``python -m mpworkspace --use-tmux --static-dir packages/web`` on ``127.0.0.1:0`` with
  ``--serve-offset 0 --no-background`` and temporary docs/state/cache/home directories. Its
  terminals run the packaged claude-select launcher, which creates ``=shell``, registers
  ``@cs_web_split`` and sources the packaged native-selection fragment.
- A private tmux 3.8 server: ``TMUX_TMPDIR=<temp>`` so the rewrite's ``-L <name>`` and this test's
  ``-S <path>`` name the same socket; ``TMUX``/``TMUX_PANE`` removed everywhere. It loads only a
  sanitized copy of the packaged ``tmux.conf`` (``pane-set-clipboard -> pbcopy`` hook dropped,
  ``@mp_bell_url`` default pointed at ``127.0.0.1:9``); ``#{config_files}`` is asserted.
- Headless Microsoft Edge (Playwright persistent context inside the temp tree, ``--mute-audio
  --no-first-run --disable-default-apps``). ``page.add_init_script`` records every
  ``navigator.clipboard.writeText`` call, ``execCommand('copy')`` fallback and native ``copy``
  event, and every frame sent on ``/ws`` and ``/ws/sys``. The host pasteboard is never touched.

Mouse input is real pixel input (``page.mouse``) hit-tested against the xterm screen, so the path
proven is: mouse pixels -> xterm SGR report -> ``/ws/sys`` -> tmux copy-mode -> tmux OSC 52 ->
``["stdout", ...]`` frame -> xterm OSC handler -> ``navigator.clipboard.writeText``.

Honest failure rule: a case that fails because the rewrite diverges from legacy stays failing;
nothing here is xfailed or weakened.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any

import pytest

from _claude_select_bin import build_repo_claude_select, stage_assets_root

_PLATFORM_ROOT = Path(__file__).resolve().parents[2]
_WEB_DIR = _PLATFORM_ROOT / "packages" / "web"
_VENDOR_DIST = _WEB_DIR / "vendor" / "dist"
_ASSETS = _PLATFORM_ROOT / "packages" / "integrations" / "claude" / "src" / "mpclaude" / "assets"
_PACKAGED_CONF = _ASSETS / "tmux.conf"
_EDGE_BIN = Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
_TMUX_BIN = Path("/opt/homebrew/bin/tmux")

_FORBIDDEN_PORTS = frozenset(range(8850, 8861)) | {9223}
_PROD_BELL_URL = "http://127.0.0.1:8850/api/push/bell"
_DEAD_BELL_URL = "http://127.0.0.1:9/api/push/bell"
_LISTENING_RE = re.compile(r"^listening (http://127\.0\.0\.1:(\d+))$", re.MULTILINE)
_PANE_FMT = "#{pane_in_mode}|#{pane_mode}|#{selection_present}|#{@cs_web_retained}"
_CLEARED = "0|||"
# A blank row of the claude-select launcher list in the main (code) pane: clicking it only moves
# focus. Row 0 holds the ">_ Shell" button and row 2 the section tabs, so they are avoided.
_MAIN_FOCUS_CELL = (15, 30.5)


def _prerequisites() -> str:
    if not _EDGE_BIN.is_file():
        return f"Microsoft Edge not found at {_EDGE_BIN}"
    if not os.access(_TMUX_BIN, os.X_OK):
        return f"{_TMUX_BIN} is not installed"
    if not (_VENDOR_DIST / "xterm.js").is_file():
        return f"vendor/dist/xterm.js missing under {_VENDOR_DIST}"
    if not _PACKAGED_CONF.is_file():
        return f"packaged tmux.conf missing under {_ASSETS}"
    try:
        build_repo_claude_select()
    except RuntimeError as exc:
        return str(exc)
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return "playwright is not installed"
    return ""


_SKIP_REASON = _prerequisites()
pytestmark = pytest.mark.skipif(bool(_SKIP_REASON), reason=_SKIP_REASON or "ready")


# Runs before any page script. Records clipboard writes, execCommand('copy') fallbacks, native copy
# events and every frame sent on the two terminal sockets (the real send still runs), and captures
# the two xterm instances and sockets by where they mount. Application code is not modified.
_INIT_PROBE_SCRIPT = r"""(() => {
  const probe = window.__s11Probe = {
    writes: [], fallback: [], frames: [], nativeCopies: 0, fail: false,
    terms: { main: null, sys: null }, sockets: { main: null, sys: null }, sysSockets: 0,
  };
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: {
      writeText(text) {
        probe.writes.push(String(text));
        return probe.fail ? Promise.reject(new Error('clipboard denied by test')) : Promise.resolve();
      },
    },
  });
  const realExec = document.execCommand;
  document.execCommand = function (cmd, ...args) {
    if (String(cmd).toLowerCase() !== 'copy') return realExec ? realExec.call(this, cmd, ...args) : false;
    const el = document.activeElement;
    probe.fallback.push(typeof el?.value === 'string'
      ? el.value.slice(el.selectionStart, el.selectionEnd) : String(window.getSelection()));
    return false;  // never let a real execCommand copy silently succeed
  };
  document.addEventListener('copy', (e) => {
    probe.nativeCopies += 1;
    e.preventDefault();
    e.stopImmediatePropagation();
  }, true);
  const realSend = WebSocket.prototype.send;
  WebSocket.prototype.send = function (data) {
    try {
      const path = new URL(this.url).pathname;
      if (path === '/ws' || path === '/ws/sys') probe.frames.push([path, String(data)]);
    } catch {}
    return realSend.apply(this, arguments);
  };
  const RealWS = window.WebSocket;
  window.WebSocket = function (url, protocols) {
    const ws = protocols === undefined ? new RealWS(url) : new RealWS(url, protocols);
    try {
      const path = new URL(url, location.href).pathname;
      if (path === '/ws') probe.sockets.main = ws;
      else if (path === '/ws/sys') { probe.sockets.sys = ws; probe.sysSockets += 1; }
    } catch {}
    return ws;
  };
  window.WebSocket.prototype = RealWS.prototype;
  Object.assign(window.WebSocket, RealWS);
  let terminalCtor;
  Object.defineProperty(window, 'Terminal', {
    configurable: true,
    get() { return terminalCtor; },
    set(ctor) {
      if (typeof ctor !== 'function' || ctor.__s11Wrapped) { terminalCtor = ctor; return; }
      const Wrapped = function (...args) {
        const inst = new ctor(...args);
        const open = inst.open.bind(inst);
        inst.open = function (container) {
          const ret = open(container);
          if (document.querySelector('#terminal-main-viewport')?.contains(container)) probe.terms.main = inst;
          else if (document.querySelector('#terminal-sys-viewport')?.contains(container)) probe.terms.sys = inst;
          return ret;
        };
        return inst;
      };
      Wrapped.prototype = ctor.prototype;
      Wrapped.__s11Wrapped = true;
      terminalCtor = Wrapped;
    },
  });
})();"""


def _tmux_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
    env["TERM"] = "xterm-256color"
    return env


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _input_frames(frames: list[list[str]]) -> list[tuple[str, Any]]:
    """Frames that could reach a PTY: everything except well-formed ``set_size`` and the
    consumed-not-written ``["selection_release"]`` (legacy ``selection_input_frames``)."""
    out: list[tuple[str, Any]] = []
    for path, raw in frames:
        try:
            msg = json.loads(raw)
        except ValueError:
            out.append((path, raw))
            continue
        if path == "/ws/sys" and msg == ["selection_release"]:
            continue
        if (isinstance(msg, list) and len(msg) == 3 and msg[0] == "set_size"
                and all(type(n) is int and n > 0 for n in msg[1:])):
            continue
        out.append((path, msg))
    return out


def _releases(frames: list[list[str]], path: str) -> int:
    count = 0
    for p, raw in frames:
        try:
            if p == path and json.loads(raw) == ["selection_release"]:
                count += 1
        except ValueError:
            continue
    return count


class Harness:
    """Owns the temp tree, the workspace subprocess, the private tmux server and the Edge context."""

    def __init__(self) -> None:
        # Short /tmp root: TMUX_TMPDIR/tmux-<uid>/<socket> must fit the 104-byte sun_path.
        self.root = Path(tempfile.mkdtemp(prefix="mps11-", dir="/tmp"))
        self.real_root = Path(os.path.realpath(self.root))
        self.socket_name = f"mps11_{os.getpid()}"
        self.sock = str(self.real_root / f"tmux-{os.getuid()}" / self.socket_name)
        self.tm = [str(_TMUX_BIN), "-S", self.sock]
        self.edge_dir = self.root / "edge-profile"
        self.log_path = self.root / "workspace.log"
        self.conf: Path | None = None
        self._log = None
        self.proc: subprocess.Popen | None = None
        self.base = ""
        self.port = 0
        self.tmux_server_pid = 0
        self._pw = None
        self.ctx = None
        self.page = None
        self.page_errors: list[str] = []
        self.leaks: list[str] = []

    # ── lifecycle ─────────────────────────────────────────────────────────

    def _write_conf(self) -> Path:
        text = _PACKAGED_CONF.read_text(encoding="utf-8")
        kept = [line for line in text.splitlines(keepends=True)
                if not line.lstrip().startswith("set-hook -g pane-set-clipboard ")]
        sanitized = "".join(kept).replace(_PROD_BELL_URL, _DEAD_BELL_URL)
        assert "pbcopy" not in "".join(line for line in kept if not line.lstrip().startswith("#"))
        assert not any(str(port) in sanitized for port in _FORBIDDEN_PORTS), "test tmux.conf names a forbidden port"
        conf = self.root / "tmux.conf"
        conf.write_text(sanitized, encoding="utf-8")
        return conf

    def _server_env(self, conf: Path, home: Path) -> dict[str, str]:
        drop_prefixes = ("CLAUDE_SELECT_", "WORKSPACE_", "MP_", "MCFG_", "TMUX")
        env = {k: v for k, v in os.environ.items() if not k.startswith(drop_prefixes)}
        pythonpath = sorted(str(p) for p in [*_PLATFORM_ROOT.glob("packages/*/src"),
                                              *_PLATFORM_ROOT.glob("packages/integrations/*/src")])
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
            "CLAUDE_SELECT_TMUX_BIN": str(_TMUX_BIN),
            "CLAUDE_SELECT_TMUX_CONF": str(conf),
            "CLAUDE_SELECT_TEST_SHELL": "1",
            "MACTRL_ASSETS_DIR": str(stage_assets_root(self.root)),
        })
        return env

    def start(self) -> None:
        from playwright.sync_api import sync_playwright

        home = self.root / "home"
        for sub in ("docs", "state", "cache", "projects", "home", "home/.config", "home/.claude", "edge-profile"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.conf = self._write_conf()
        self._launcher = build_repo_claude_select()
        cmd = [sys.executable, "-m", "mpworkspace", "--docs-root", str(self.root / "docs"),
               "--state-dir", str(self.root / "state"), "--cache-dir", str(self.root / "cache"),
               "--static-dir", str(_WEB_DIR), "--host", "127.0.0.1", "--port", "0", "--serve-offset", "0",
               "--use-tmux", "--tmux-socket", self.socket_name, "--claude-select", str(self._launcher),
               "--no-background", "--sessions-root", str(self.root / "projects")]
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(cmd, env=self._server_env(self.conf, home), cwd=str(self.root),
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

        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(
            str(self.edge_dir), executable_path=str(_EDGE_BIN), headless=True,
            viewport={"width": 1400, "height": 900},
            args=["--mute-audio", "--no-first-run", "--disable-default-apps"],
        )
        self.page = self.ctx.new_page()
        self.page.on("pageerror", lambda e: self.page_errors.append(str(e)))
        self.page.add_init_script(_INIT_PROBE_SCRIPT)
        self.page.goto(self.base + "/", wait_until="networkidle", timeout=25000)
        self.page.wait_for_selector("#terminal-main-viewport .xterm-screen", timeout=15000)
        self.open_sys()

        self.wait_until(lambda: self.tmux("show-options", "-sqv", "@cs_web_selection_protocol") == "2"
                        and len(self.tmux("list-clients", "-t", "=shell", "-F", "#{client_pid}").splitlines()) == 1,
                        timeout=20, desc="one =shell client with native selection protocol 2")
        registration = self.tmux("show-options", "-sqv", "@cs_web_split")
        client = self.tmux("list-clients", "-t", "=shell", "-F", "#{client_tty} #{client_pid}")
        assert registration and client == registration, (client, registration)
        assert self.tmux("display-message", "-p", "#{config_files}") == str(self.conf)
        pid = self.tmux("display-message", "-p", "#{pid}")
        if pid.isdigit():
            self.tmux_server_pid = int(pid)

    def _scan_leaks(self) -> list[str]:
        markers = [str(self.root), str(self.real_root), self.socket_name, str(self.edge_dir)]
        if self.tmux_server_pid:
            markers.append(f"--watch {self.tmux_server_pid}")
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
        found = []
        for line in out.splitlines():
            pid_text, _, command = line.strip().partition(" ")
            if pid_text.isdigit() and int(pid_text) != os.getpid() and any(m in command for m in markers):
                found.append(line.strip())
        return found

    def stop(self) -> None:
        try:
            if self.ctx is not None:
                try:
                    self.ctx.close()
                except Exception:
                    pass
            if self._pw is not None:
                try:
                    self._pw.stop()
                except Exception:
                    pass
            if not self.tmux_server_pid and os.path.exists(self.sock):
                pid = self.tmux("display-message", "-p", "#{pid}")
                if pid.isdigit():
                    self.tmux_server_pid = int(pid)
            if self.proc is not None and self.proc.poll() is None:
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
                        self.leaks.append(f"tmux server {self.tmux_server_pid} survived kill-server")
                        os.kill(self.tmux_server_pid, signal.SIGKILL)
            if os.path.exists(self.sock):
                # tmux may leave the private socket inode briefly after kill-server even though
                # the private server is gone; this test owns the socket and can remove it safely.
                try:
                    os.unlink(self.sock)
                except FileNotFoundError:
                    pass
            if os.path.exists(self.sock):
                self.leaks.append(f"tmux socket left behind: {self.sock}")
            # Processes tied to this run's private tree, socket or Edge profile must all be gone.
            end = time.monotonic() + 8
            leftovers = self._scan_leaks()
            while leftovers and time.monotonic() < end:
                time.sleep(0.2)
                leftovers = self._scan_leaks()
            self.leaks.extend(f"process left behind: {line}" for line in leftovers)
        finally:
            if self._log is not None:
                self._log.close()
            for _ in range(5):
                shutil.rmtree(self.root, ignore_errors=True)
                if not self.root.exists():
                    break
                time.sleep(0.05)
            if self.root.exists():
                self.leaks.append(f"temp tree not removed: {self.root}")

    # ── tmux (always -S <private socket>) ─────────────────────────────────

    def tmux_raw(self, *args: str) -> str:
        return subprocess.run(self.tm + list(args), capture_output=True, text=True, env=_tmux_env(),
                              timeout=10).stdout

    def tmux(self, *args: str) -> str:
        return self.tmux_raw(*args).strip()

    def sys_pane(self) -> str:
        return self.tmux("display-message", "-t", "=shell:", "-p", "#{pane_id}")

    def pane_state(self) -> str:
        return self.tmux("display-message", "-t", "=shell:", "-p", _PANE_FMT)

    def capture(self) -> str:
        return self.tmux_raw("capture-pane", "-p", "-t", self.sys_pane())

    # ── page helpers ──────────────────────────────────────────────────────

    @staticmethod
    def wait_until(pred, *, timeout: float = 10.0, step: float = 0.05, desc: str = "condition") -> None:
        end = time.monotonic() + timeout
        while not pred():
            if time.monotonic() >= end:
                raise AssertionError(f"timed out waiting for {desc}")
            time.sleep(step)

    def js(self, expr: str, arg: Any = None) -> Any:
        return self.page.evaluate(expr, arg)

    def open_sys(self) -> None:
        if self.js("() => document.querySelector('#sys-shell-drawer').hidden"):
            self.page.click("#sys-shell-toggle")
        self.page.wait_for_selector("#sys-shell-drawer:not([hidden])", timeout=10000)
        self.page.wait_for_selector("#terminal-sys-viewport .xterm-screen", timeout=15000)
        self.wait_until(lambda: self.js("""() => {
            const p = window.__s11Probe;
            return Boolean(p.terms.main && p.terms.sys
              && p.sockets.main?.readyState === WebSocket.OPEN && p.sockets.sys?.readyState === WebSocket.OPEN
              && p.terms.sys.modes.mouseTrackingMode !== 'none');
          }"""), timeout=20, desc="both xterm views and both terminal sockets live")

    def ready(self) -> None:
        """Per-case precondition: split open and live, =shell pane not in a mode, probe reset."""
        self.open_sys()
        if self.pane_state().startswith("1|"):
            self.tmux("send-keys", "-t", self.sys_pane(), "-X", "cancel")
            self.wait_until(lambda: self.pane_state() == _CLEARED, timeout=3, desc="=shell pane left copy-mode")
        self.reset_probe()

    def reset_probe(self) -> None:
        self.js("() => Object.assign(window.__s11Probe, "
                "{ writes: [], fallback: [], frames: [], nativeCopies: 0, fail: false })")

    def point(self, channel: str, row: int, col: float) -> dict[str, float]:
        pt = self.js("""({ channel, row, col }) => {
            const t = window.__s11Probe.terms[channel];
            const r = t.element.querySelector('.xterm-screen').getBoundingClientRect();
            const x = r.left + col * r.width / t.cols, y = r.top + (row + 0.5) * r.height / t.rows;
            return { x, y, inside: t.element.contains(document.elementFromPoint(x, y)) };
          }""", {"channel": channel, "row": row, "col": col})
        assert pt["inside"], f"{channel} cell ({row}, {col}) is not hit-testable: {pt}"
        return pt

    def focused(self) -> str:
        return self.js("""() => {
            const p = window.__s11Probe;
            return document.activeElement === p.terms.main.textarea ? 'main'
              : (document.activeElement === p.terms.sys.textarea ? 'sys' : (document.activeElement?.id || ''));
          }""")

    def click_main(self) -> None:
        pt = self.point("main", *_MAIN_FOCUS_CELL)
        self.page.mouse.click(pt["x"], pt["y"])

    def click_sys(self) -> None:
        pt = self.point("sys", 9, 30.5)
        self.page.mouse.click(pt["x"], pt["y"])

    def gesture(self) -> None:
        """A real user gesture outside both terminals: click the static terminal pane title."""
        self.page.click("#terminal-pane > .ws-pane-header .ws-pane-title")

    def snapshot(self, channel: str, settle: float = 0.15) -> dict[str, Any]:
        time.sleep(settle)  # observation window for late forwards, renders and clipboard callbacks
        return self.js("""(channel) => {
            const p = window.__s11Probe;
            return {
              mainSel: p.terms.main.getSelection(), sysSel: p.terms.sys.getSelection(),
              bars: document.querySelectorAll('.ws-sel-bar, .sel-bar').length,
              handles: document.querySelectorAll('.ws-sel-handle, .sel-handle').length,
              hidden: document.querySelector('#sys-shell-drawer').hidden,
              live: p.sockets.main?.readyState === WebSocket.OPEN && p.sockets.sys?.readyState === WebSocket.OPEN,
              mouse: p.terms[channel].modes.mouseTrackingMode,
              writes: [...p.writes], fallback: [...p.fallback], nativeCopies: p.nativeCopies,
              frames: [...p.frames], sysSockets: p.sysSockets,
            };
          }""", channel)

    def feed_frames(self, channel: str, parts: list[str]) -> None:
        """Deliver ``["stdout", part]`` frames through the live socket's own message handler."""
        self.js("""async ({ channel, parts }) => {
            const ws = window.__s11Probe.sockets[channel];
            for (const part of parts) {
              ws.onmessage(new MessageEvent('message', { data: JSON.stringify(['stdout', part]) }));
              await new Promise((r) => setTimeout(r, 30));
            }
          }""", {"channel": channel, "parts": parts})

    def draw_word(self, word: str, row: int = 3, pad: int = 8) -> tuple[int, int]:
        """Draw ``[word]`` at 0-based (row, pad) in the real =shell pane; return its first/last cell."""
        pane = self.sys_pane()
        token = f"DRAWN_{abs(hash(word)) % 100000}"
        self.tmux("send-keys", "-t", pane,
                  f"printf '\\033[2J\\033[{row + 1};{pad + 1}H[%s]\\033[8;1H%s\\n' {word} {token}", "Enter")
        prefix = " " * pad + f"[{word}]"

        def drawn() -> bool:
            lines = self.capture().split("\n")
            return any(token in ln for ln in lines) and len(lines) > row and lines[row].startswith(prefix)

        self.wait_until(drawn, timeout=8, desc=f"[{word}] drawn in the =shell pane")
        self.wait_until(lambda: self.js("""({ row, prefix }) => {
            const b = window.__s11Probe.terms.sys.buffer.active;
            return (b.getLine(b.viewportY + row)?.translateToString(true) ?? '').startsWith(prefix);
          }""", {"row": row, "prefix": prefix}), timeout=6, desc=f"[{word}] painted in the sys xterm")
        time.sleep(0.3)  # pacing (legacy): let this screen and the status bar redraw settle
        return pad + 1, pad + len(word)

    def drag_sys(self, word: str, row: int = 3) -> tuple[dict[str, Any], list[tuple[str, Any]]]:
        """Real left-drag over ``word`` in the split shell, starting with focus on the main terminal."""
        first, last = self.draw_word(word, row=row)
        self.click_main()
        self.wait_until(lambda: self.focused() == "main", timeout=3, desc="focus on main before the sys drag")
        a = self.point("sys", row, first + 0.5)
        mid = self.point("sys", row, first + 1.5)
        b = self.point("sys", row, last + 0.5)
        self.reset_probe()
        # Paced like a hand drag: entering copy-mode marks PANE_REDRAW, and tmux 3.8 skips the
        # clipboard write of a copy made before that redraw (window-copy.c).
        self.page.mouse.move(a["x"], a["y"])
        self.page.mouse.down()
        time.sleep(0.08)
        self.page.mouse.move(mid["x"], mid["y"])
        time.sleep(0.08)
        self.page.mouse.move(b["x"], b["y"])
        time.sleep(0.08)
        self.page.mouse.up()
        try:
            self.wait_until(lambda: self.js("() => window.__s11Probe.writes.length > 0"), timeout=4,
                            desc="clipboard write from the tmux OSC 52 reply")
        except AssertionError:
            pass  # the assertions below report the empty write list with full context
        state = self.snapshot("sys", settle=0.3)  # a duplicate OSC 52 would land in this window
        x1, x2, y = first + 1, last + 1, row + 1
        expected = [("/ws/sys", ["stdin", f"\x1b[<0;{x1};{y}M"]),
                    ("/ws/sys", ["stdin", f"\x1b[<32;{x1 + 1};{y}M"]),
                    ("/ws/sys", ["stdin", f"\x1b[<32;{x2};{y}M"]),
                    ("/ws/sys", ["stdin", f"\x1b[<0;{x2};{y}m"])]
        return state, expected

    def assert_retained(self) -> None:
        state = self.pane_state()
        assert state.startswith("1|copy-mode|1|%"), f"tmux did not retain the web drag selection: {state!r}"

    def run_in_sys(self, token: str, n: int) -> str:
        """Type a whole command with real keys into the focused split shell; prove it executed."""
        self.page.keyboard.type(f"echo {token}_$(({n}+1))")
        self.page.keyboard.press("Enter")
        want = f"{token}_{n + 1}"
        try:
            self.wait_until(lambda: want in self.capture(), timeout=6, desc=f"{want} executed in =shell")
        except AssertionError:
            pass
        return self.capture()


@pytest.fixture(scope="module")
def h():
    harness = Harness()
    try:
        harness.start()
        yield harness
    finally:
        harness.stop()
    assert harness.leaks == [], harness.leaks


# ── S11 drag: mouse pixels -> SGR -> /ws/sys -> tmux -> OSC 52 -> clipboard ─────────────────────

def test_s11_sys_drag_reports_sgr_and_tmux_osc52_writes_clipboard_once(h: Harness) -> None:
    h.ready()
    word = "SYS_NATIVE_DRAG_42"
    state, expected = h.drag_sys(word)
    # Exactly the SGR press / drag / drag / release, only on /ws/sys, nothing else to any PTY.
    assert state["live"] and state["mouse"] == "drag", state
    assert _input_frames(state["frames"]) == expected, state["frames"]
    # Native only: no xterm selection, no selection bar or handles, the drag moved focus to sys.
    assert (state["mainSel"], state["sysSel"], state["bars"], state["handles"]) == ("", "", 0, 0), state
    assert h.focused() == "sys"
    # tmux copied once; the browser wrote the exact text once with no duplicate copy path.
    assert state["writes"] == [word], state["writes"]
    assert state["fallback"] == [] and state["nativeCopies"] == 0, state
    h.assert_retained()
    # The next real keystrokes reach the shell, reclaim the selection and never copy again.
    screen = h.run_in_sys("AFTER_DRAG", 41)
    assert "AFTER_DRAG_42" in screen, screen
    after = h.snapshot("sys")
    assert after["writes"] == [word], after["writes"]
    assert h.pane_state() == _CLEARED, h.pane_state()
    assert h.page_errors == [], h.page_errors


def test_s11_main_drag_reports_sgr_and_osc52_writes_once(h: Harness) -> None:
    """Legacy S11 main leg: a left drag moves focus sys -> main, reports SGR only on /ws, the app's
    OSC 52 echo writes the clipboard once without a web selection, and the next key stays on /ws."""
    h.ready()
    h.click_sys()
    h.wait_until(lambda: h.focused() == "sys", timeout=3, desc="focus on sys before the main drag")
    row, pad = 3, 10
    expected = "MAIN_NATIVE_MOUSE"
    line = " " * (pad - 1) + "[" + expected + "] OUTSIDE"
    # Legacy terminal_selection_fixture: alternate screen plus SGR drag reporting, played into xterm.
    ready = h.js("""async ({ row, line }) => {
        const t = window.__s11Probe.terms.main;
        const data = '\\x1b[?1049h\\x1b[2J\\x1b[?1002h\\x1b[?1006h\\x1b[' + (row + 1) + ';1H' + line;
        await new Promise((r) => t.write(data, r));
        const b = t.buffer.active;
        return t.modes.mouseTrackingMode === 'drag' && b.getLine(b.viewportY + row)?.translateToString(true) === line;
      }""", {"row": row, "line": line})
    assert ready, "main SGR drag fixture not visible"
    a = h.point("main", row, pad + 0.5)
    b = h.point("main", row, pad + len(expected) - 0.5)
    h.reset_probe()
    try:
        h.page.mouse.move(a["x"], a["y"])
        h.page.mouse.down()
        h.page.mouse.move(b["x"], b["y"])
        h.page.mouse.up()
        x1, x2, y = pad + 1, pad + len(expected), row + 1
        drag = [("/ws", ["stdin", f"\x1b[<0;{x1};{y}M"]), ("/ws", ["stdin", f"\x1b[<32;{x2};{y}M"]),
                ("/ws", ["stdin", f"\x1b[<0;{x2};{y}m"])]
        state = h.snapshot("main")
        assert state["live"] and state["mouse"] == "drag", state
        assert _input_frames(state["frames"]) == drag, state["frames"]
        assert state["writes"] == [] and state["fallback"] == [] and state["nativeCopies"] == 0, state
        assert (state["mainSel"], state["sysSel"], state["bars"], state["handles"]) == ("", "", 0, 0), state
        assert h.focused() == "main"

        h.js("(seq) => new Promise((r) => window.__s11Probe.terms.main.write(seq, r))",
             f"\x1b]52;c;{_b64(expected)}\x07")
        state = h.snapshot("main")
        assert state["writes"] == [expected], state["writes"]
        assert state["fallback"] == [] and state["nativeCopies"] == 0, state
        assert (state["mainSel"], state["sysSel"], state["bars"], state["handles"]) == ("", "", 0, 0), state
        assert _input_frames(state["frames"]) == drag, state["frames"]

        h.page.keyboard.type("q")  # unbound in the claude-select launcher: a raw byte, no action
        state = h.snapshot("main")
        assert state["writes"] == [expected], state["writes"]
        assert _input_frames(state["frames"]) == drag + [("/ws", ["stdin", "q"])], state["frames"]
        assert h.focused() == "main"
    finally:
        h.js("() => new Promise((r) => window.__s11Probe.terms.main.write('\\x1b[?1049l\\x1b[?1003h', r))")


# ── OSC 52 frames: BEL / ST, split across WebSocket frames, UTF-8, queries, real tmux ────────────

def test_s11_osc52_split_across_ws_frames_bel_and_st_write_exact_text_once(h: Harness) -> None:
    h.ready()
    bel_text = "Shell 中文\n  缩进 BEL"
    bel = f"\x1b]52;c;{_b64(bel_text)}\x07"
    # Split inside the base64 payload: the first frame alone must not write anything.
    h.feed_frames("sys", [f"before{bel[:9]}"])
    mid = h.snapshot("sys")
    assert mid["writes"] == [], mid["writes"]
    h.feed_frames("sys", [bel[9:21], f"{bel[21:]}after"])
    state = h.snapshot("sys")
    assert state["writes"] == [bel_text], state["writes"]
    assert state["fallback"] == [] and state["nativeCopies"] == 0, state

    h.reset_probe()
    st_text = "主终端 ST 第一行\n第二行"
    st = f"\x1b]52;c;{_b64(st_text)}\x1b\\"
    # Split between ESC and backslash of the ST terminator.
    h.feed_frames("main", [st[:7], st[7:-1], st[-1:] + "tail"])
    state = h.snapshot("main")
    assert state["writes"] == [st_text], state["writes"]
    assert state["fallback"] == [] and state["nativeCopies"] == 0, state
    assert _input_frames(state["frames"]) == [], state["frames"]


def test_s11_osc52_query_neither_writes_clipboard_nor_answers_pty(h: Harness) -> None:
    h.ready()
    h.feed_frames("main", ["\x1b]52;c;?\x07"])
    h.feed_frames("sys", ["\x1b]52;c;?\x1b\\"])
    state = h.snapshot("sys")
    assert state["writes"] == [], state["writes"]
    assert _input_frames(state["frames"]) == [], state["frames"]


def test_s11_real_tmux_application_osc52_reaches_clipboard_once(h: Harness) -> None:
    """An application inside =shell emits OSC 52; tmux (set-clipboard on) forwards it over /ws/sys."""
    h.ready()
    text = "TMUX_APP_COPY 中文"
    h.tmux("send-keys", "-t", h.sys_pane(), f"printf '\\033]52;c;%s\\007' {_b64(text)}", "Enter")
    try:
        h.wait_until(lambda: h.js("() => window.__s11Probe.writes.length > 0"), timeout=5,
                     desc="clipboard write from application OSC 52")
    except AssertionError:
        pass
    state = h.snapshot("sys", settle=0.3)
    assert state["writes"] == [text], state["writes"]
    assert state["fallback"] == [] and state["nativeCopies"] == 0, state


# ── Clipboard retry on the next user gesture ─────────────────────────────────────────────────────

def test_s11_refused_osc52_write_retries_once_on_next_gesture(h: Harness) -> None:
    h.ready()
    text = "DEFERRED_RETRY_TEXT"
    h.js("() => { window.__s11Probe.fail = true; }")
    h.feed_frames("sys", [f"\x1b]52;c;{_b64(text)}\x07"])
    refused = h.snapshot("sys")
    assert refused["writes"] == [text], refused["writes"]  # attempted once, refused
    h.js("() => { window.__s11Probe.fail = false; window.__s11Probe.writes = []; }")
    h.gesture()
    retried = h.snapshot("sys")
    assert retried["writes"] == [text], retried["writes"]
    h.gesture()
    again = h.snapshot("sys")
    assert again["writes"] == [text], f"a second gesture replayed the retry: {again['writes']!r}"
    assert again["fallback"] == [] and again["nativeCopies"] == 0, again


def test_s11_newer_copy_in_other_terminal_cancels_stale_retry(h: Harness) -> None:
    """Both terminals share one clipboard (legacy app.js:368-376: one oscCopyId/pendingClip): a newer
    OSC 52 in the main terminal must drop the split shell's refused copy, so the next gesture does not
    overwrite the clipboard with stale text."""
    h.ready()
    stale, fresh = "STALE_SYS_COPY", "FRESH_MAIN_COPY"
    h.js("() => { window.__s11Probe.fail = true; }")
    h.feed_frames("sys", [f"\x1b]52;c;{_b64(stale)}\x07"])
    h.snapshot("sys")
    h.js("() => { window.__s11Probe.fail = false; window.__s11Probe.writes = []; }")
    h.feed_frames("main", [f"\x1b]52;c;{_b64(fresh)}\x07"])
    h.snapshot("main")
    h.gesture()
    state = h.snapshot("main")
    assert state["writes"] == [fresh], f"stale split-shell copy replayed after a newer copy: {state['writes']!r}"


# ── selection_release: collapse, target switch, window blur, focusout ───────────────────────────

def test_s11_collapse_sends_selection_release_only_on_sys_and_clears_tmux(h: Harness) -> None:
    h.ready()
    h.drag_sys("COLLAPSE_RELEASE_7")
    h.assert_retained()
    h.reset_probe()
    h.page.click("#sys-shell-close")
    h.page.wait_for_selector("#sys-shell-drawer[hidden]", state="attached", timeout=5000)
    assert h.js("() => document.querySelector('#sys-shell-drawer').hidden")
    state = h.snapshot("main", settle=0.25)
    assert _releases(state["frames"], "/ws/sys") >= 1, state["frames"]
    assert _releases(state["frames"], "/ws") == 0, state["frames"]
    assert _input_frames(state["frames"]) == [], state["frames"]
    h.wait_until(lambda: h.pane_state() == _CLEARED, timeout=3, desc="tmux selection reclaimed after collapse")
    assert state["writes"] == [], state["writes"]


def test_s11_reopen_after_collapse_keeps_typing_clean(h: Harness) -> None:
    """Legacy collapse keeps /ws/sys open (app.js:9219-9229 sends selection_release, never closes the
    socket); reopening must give the same shell with typing intact: no terminal replies leak into it."""
    h.ready()
    h.click_sys()
    screen = h.run_in_sys("BEFORE_COLLAPSE", 10)
    assert "BEFORE_COLLAPSE_11" in screen, screen
    sockets_before = h.snapshot("sys")["sysSockets"]
    h.page.click("#sys-shell-close")
    h.page.wait_for_selector("#sys-shell-drawer[hidden]", state="attached", timeout=5000)
    assert h.js("() => document.querySelector('#sys-shell-drawer').hidden")
    closed = h.snapshot("main", settle=0.3)
    h.reset_probe()
    h.page.click("#sys-shell-toggle")
    h.open_sys()
    time.sleep(0.6)
    reopened = h.snapshot("sys")
    h.click_sys()
    screen = h.run_in_sys("AFTER_REOPEN", 20)
    leaked = [f for f in _input_frames(reopened["frames"]) if f[0] == "/ws/sys"]
    detail = (f"sys sockets before={sockets_before} after reopen={reopened['sysSockets']}, "
              f"sys socket live while collapsed={closed['live']}, frames sent on reopen={leaked!r}\n{screen}")
    assert "AFTER_REOPEN_21" in screen, detail
    assert "command not found" not in screen, detail
    assert leaked == [], detail


def test_s11_switching_to_main_sends_selection_release(h: Harness) -> None:
    """Legacy app.js:8960-8965: focus leaving the split shell for the main terminal asks the server to
    reclaim tmux's retained selection."""
    h.ready()
    h.drag_sys("SWITCH_RELEASE_11")
    h.assert_retained()
    h.reset_probe()
    h.click_main()
    state = h.snapshot("main", settle=0.3)
    assert _releases(state["frames"], "/ws/sys") >= 1, (state["frames"], h.pane_state())
    h.wait_until(lambda: h.pane_state() == _CLEARED, timeout=3, desc="tmux selection reclaimed after switch")


def test_s11_window_blur_sends_selection_release(h: Harness) -> None:
    """Legacy app.js:9358-9362: a desktop window blur while the split shell is the target releases."""
    h.ready()
    h.drag_sys("BLUR_RELEASE_22")
    h.assert_retained()
    assert h.js("() => matchMedia('(hover: hover) and (pointer: fine)').matches") is True
    h.reset_probe()
    h.js("() => { window.dispatchEvent(new Event('blur')); }")
    state = h.snapshot("sys", settle=0.3)
    assert _releases(state["frames"], "/ws/sys") >= 1, (state["frames"], h.pane_state())
    h.wait_until(lambda: h.pane_state() == _CLEARED, timeout=3, desc="tmux selection reclaimed after blur")
    h.click_sys()
    screen = h.run_in_sys("AFTER_BLUR", 44)
    assert "AFTER_BLUR_45" in screen, screen


def test_s11_focusout_to_outside_control_sends_selection_release(h: Harness) -> None:
    """Legacy app.js:9366-9373: focus moving from the split shell to a control outside both terminals
    releases (after the same-tick check)."""
    h.ready()
    h.drag_sys("FOCUSOUT_RELEASE_33")
    h.assert_retained()
    h.reset_probe()
    h.page.focus("#pvstrip-trigger")
    state = h.snapshot("sys", settle=0.3)
    assert h.focused() == "pvstrip-trigger"
    assert _releases(state["frames"], "/ws/sys") >= 1, (state["frames"], h.pane_state())
    h.wait_until(lambda: h.pane_state() == _CLEARED, timeout=3, desc="tmux selection reclaimed after focusout")
