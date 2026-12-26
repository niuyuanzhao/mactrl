"""Isolated tests for the packaged main tmux.conf and battery status script.

Every tmux server here runs on a private `-L mp-test-<random>` socket inside a private
TMUX_TMPDIR with a throwaway HOME. The claude-select binary (CLAUDE_SELECT_BIN) and pbcopy
are recorders, bell pushes go to an ephemeral loopback stub, and nothing touches a live tmux
server, the macOS clipboard, or workspace ports.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import fcntl
import http.server
import os
from pathlib import Path
import pty
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import tempfile
import termios
import threading
import time
from typing import Any
import unicodedata
import urllib.parse

import pytest

from mpclaude.paths import PACKAGED_ASSETS
from mpclaude.tmux_server import DEFAULT_TMUX_BIN

ASSETS = PACKAGED_ASSETS
CONF = ASSETS / "tmux.conf"
BATTERY = ASSETS / "tmux-status-battery.sh"
PACKAGE_ROOT = ASSETS.parent.parent
TMUX = shutil.which("tmux") or DEFAULT_TMUX_BIN
CFGCHECK_SUFFIX = "_mpcfgcheck"
SHELLS = [shell for shell in ("/bin/sh", "/bin/zsh", "/bin/bash") if os.access(shell, os.X_OK)]
US = "\x1f"
BATTERY_JOB = '#[range=user|redraw]#("$MP_TMUX_DIR/tmux-status-battery.sh")#[norange,default]'
# An invalid override disables bell delivery unless the test supplies its loopback stub.
DISABLED_BELL_URL = "disabled"
BELL_HOOK = "set-hook -g alert-bell[1] "
BELL_ERROR = "workspace-bell-hook.err"

needs_tmux = pytest.mark.skipif(not os.access(TMUX, os.X_OK), reason="tmux executable not available")

_RECORDER = """#!/bin/sh
f="$MP_TEST_RECORDS/$$.rec"
{
  printf 'argv'
  for a in "$@"; do printf '\\037%s' "$a"; done
  printf '\\n'
  printf 'socket\\037%s\\n' "${CLAUDE_SELECT_SOCKET_PATH-<unset>}"
  printf 'pythonpath\\037%s\\n' "${PYTHONPATH-<unset>}"
} > "$f.tmp" && mv "$f.tmp" "$f"
exit "${MP_TEST_EXIT:-0}"
"""

_PBCOPY = """#!/bin/sh
cat > "$MP_TEST_CLIP.tmp" && mv "$MP_TEST_CLIP.tmp" "$MP_TEST_CLIP"
"""


def _wait_for(predicate: Callable[[], Any], *, what: str, timeout: float = 10.0) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.02)


def _write_exec(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


@dataclass
class Server:
    box: Sandbox
    name: str
    env: dict[str, str]
    pid: int | None = None

    def tmux(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [TMUX, "-L", self.name, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if check and result.returncode != 0:
            raise AssertionError(f"tmux {args!r} failed ({result.returncode}): {result.stderr}")
        return result

    def out(self, *args: str) -> str:
        return self.tmux(*args).stdout.rstrip("\n")

    def note_pid(self) -> None:
        self.pid = int(self.out("display-message", "-p", "#{pid}"))

    @property
    def socket_path(self) -> str:
        return self.out("display-message", "-p", "#{socket_path}")

    def kill(self) -> None:
        self.tmux("kill-server", check=False)
        if self.pid is None:
            return

        def gone() -> bool:
            try:
                os.kill(self.pid, 0)
            except ProcessLookupError:
                return True
            return False

        _wait_for(gone, what=f"tmux server {self.pid} to exit", timeout=5.0)


@dataclass
class PtyClient:
    proc: subprocess.Popen[bytes]
    master: int
    name: str = ""
    _buf: bytearray = field(default_factory=bytearray)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _reader: threading.Thread | None = None
    _last_click: float = float("-inf")

    def start_reader(self) -> None:
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        while True:
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                return
            if not chunk:
                return
            with self._lock:
                self._buf.extend(chunk)

    def output(self) -> bytes:
        with self._lock:
            return bytes(self._buf)

    def write(self, data: bytes) -> None:
        os.write(self.master, data)

    def click(self, x: int, y: int) -> None:
        # SGR mouse press + release of button 1 at 1-based column x, row y. tmux reports a
        # press within its fixed 300 ms double-click window as SecondClick1 rather than
        # MouseDown1, so consecutive clicks are spaced beyond it.
        pause = self._last_click + 0.5 - time.monotonic()
        if pause > 0:
            time.sleep(pause)
        self.write(f"\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m".encode("ascii"))
        self._last_click = time.monotonic()

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._reader is not None:
            self._reader.join(timeout=5)
        os.close(self.master)


class Sandbox:
    """Short private root under /tmp: tmux socket paths must stay below the 104-byte sun_path limit."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="mpt-", dir="/tmp")).resolve()
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.records_dir = self.root / "records"
        for directory in (self.home, self.bin, self.records_dir):
            directory.mkdir()
        self.select_bin = _write_exec(self.bin / "claude-select", _RECORDER)
        _write_exec(self.bin / "pbcopy", _PBCOPY)
        self.clip = self.root / "clip.txt"
        self.servers: list[Server] = []
        self.clients: list[PtyClient] = []
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{Path(TMUX).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
            "LC_CTYPE": "en_US.UTF-8",
            "SHELL": "/bin/sh",
            "TERM": "xterm-256color",
            "TMPDIR": str(self.root),
            "TMUX_TMPDIR": str(self.root),
            "CLAUDE_SELECT_BIN": str(self.select_bin),
            "MP_TEST_RECORDS": str(self.records_dir),
            "MP_TEST_CLIP": str(self.clip),
        }

    def server(self, *, cfgcheck: bool, shell: str = "/bin/sh") -> Server:
        name = f"mp-test-{secrets.token_hex(4)}{CFGCHECK_SUFFIX if cfgcheck else ''}"
        server = Server(self, name, dict(self.env, SHELL=shell))
        self.servers.append(server)
        return server

    def start(self, config: Path, *, cfgcheck: bool, shell: str = "/bin/sh") -> Server:
        server = self.server(cfgcheck=cfgcheck, shell=shell)
        started = server.tmux(
            "-f", str(config),
            "new-session", "-d", "-s", "code", "-n", "menu", "-x", "120", "-y", "30", "sleep 600",
            check=False,
        )
        assert (started.returncode, started.stdout, started.stderr) == (0, "", "")
        server.note_pid()
        server.tmux("set-option", "-g", "@mp_bell_url", DISABLED_BELL_URL)
        return server

    def attach(self, server: Server, session: str, *, rows: int = 30, cols: int = 120) -> PtyClient:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        try:
            proc = subprocess.Popen(
                [TMUX, "-L", server.name, "attach-session", "-t", f"={session}"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=server.env,
                start_new_session=True,
            )
        finally:
            os.close(slave)
        client = PtyClient(proc, master)
        self.clients.append(client)
        client.start_reader()
        client.name = _wait_for(
            lambda: server.out("list-clients", "-F", "#{client_name}"),
            what="the pty client to attach",
        )
        return client

    def records(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for path in self.records_dir.glob("*.rec"):
            fields: dict[str, Any] = {}
            for line in path.read_text(encoding="utf-8").splitlines():
                key, *rest = line.split(US)
                fields[key] = rest if key == "argv" else US.join(rest)
            found.append(fields)
        return found

    def take_records(self) -> list[dict[str, Any]]:
        found = self.records()
        for path in self.records_dir.glob("*.rec"):
            path.unlink()
        return found

    def wait_record(self, predicate: Callable[[dict[str, Any]], bool], *, count: int = 1, what: str) -> list[dict[str, Any]]:
        return _wait_for(
            lambda: (hits := [r for r in self.records() if predicate(r)]) and len(hits) >= count and hits,
            what=what,
        )

    def close(self) -> None:
        try:
            for client in self.clients:
                client.close()
            for server in self.servers:
                server.kill()
        finally:
            shutil.rmtree(self.root, ignore_errors=True)


@pytest.fixture
def sandbox() -> Iterator[Sandbox]:
    box = Sandbox()
    try:
        yield box
    finally:
        box.close()


@dataclass
class BellEndpoint:
    port: int = 0
    status: int = 204
    requests: list[tuple[str, str, str, str]] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/push/bell"


@pytest.fixture
def bell_endpoint() -> Iterator[BellEndpoint]:
    endpoint = BellEndpoint()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8")
            endpoint.requests.append((self.command, self.path, self.headers.get("Content-Type", ""), body))
            self.send_response(endpoint.status)
            self.end_headers()
            if endpoint.status == 500:
                self.wfile.write(b"private response body")

        def do_GET(self) -> None:
            endpoint.requests.append((self.command, self.path, "", ""))
            self.send_response(405)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    endpoint.port = httpd.server_address[1]
    assert not 8850 <= endpoint.port <= 8860
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield endpoint
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _hooks(text: str) -> dict[str, str]:
    hooks: dict[str, str] = {}
    for line in text.splitlines():
        name, sep, value = line.partition(" ")
        if sep:
            hooks[name] = value
    return hooks


def _versioned_install(root: Path) -> tuple[Path, Path]:
    """A uv-style versioned site-packages copy of the assets plus the version-agnostic link to it."""
    site = root / "uv" / "python" / "cpython-3.99.0-test" / "lib" / "python3.99" / "site-packages"
    package = site / "mpclaude"
    shutil.copytree(ASSETS, package / "assets", symlinks=True)
    (package / "__init__.py").write_text("")
    link = root / "mactrl-assets" / "mpclaude"
    link.parent.mkdir()
    link.symlink_to(package / "assets", target_is_directory=True)
    return site, link


def _display_width(text: str) -> int:
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _take_cols(text: str, limit: int) -> tuple[str, str]:
    out: list[str] = []
    width = 0
    for idx, ch in enumerate(text):
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if width + w > limit:
            return "".join(out), text[idx:]
        out.append(ch)
        width += w
    return "".join(out), ""


def _split_halves(label: str) -> tuple[str, str, str, str]:
    w = _display_width(label)
    k = max(4, min(13, (w + 1) // 2))
    a0, rest = _take_cols(label, k)
    a1, _ = _take_cols(rest, k)
    i0, irest = _take_cols(label, 4)
    i1, _ = _take_cols(irest, 4)
    pad = lambda s, cols: s + " " * max(0, cols - _display_width(s))  # noqa: E731
    return pad(a0, k), pad(a1, k), pad(i0, 4), pad(i1, 4)


def test_assets_are_executable_ascii_commented_and_free_of_personal_paths() -> None:
    # claude-select is a compiled Go binary installed by the formula; no launcher script ships here.
    assert not (ASSETS / "claude-select").exists()
    assert BATTERY.stat().st_mode & 0o777 == 0o755
    battery = BATTERY.read_text(encoding="utf-8")
    assert battery.startswith("#!/bin/sh\n")
    assert battery.isascii()
    for path in (CONF, BATTERY):
        text = path.read_text(encoding="utf-8")
        assert "/Users/" not in text
        assert "macosconfigs" not in text.lower()
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                assert line.isascii(), line


# --- battery status script ---

_AC = "Now drawing from 'AC Power'\n"
_BATT = "Now drawing from 'Battery Power'\n"


def _cell(bg: str, sym: str, pct: int) -> str:
    return f"#[bg={bg}]#[fg=colour231]#[bold] {sym} {pct:3d}% "


def _line(rest: str) -> str:
    return f" -InternalBattery-0 (id=4242)\t{rest} present: true\n"


@pytest.mark.parametrize(
    ("pmset", "expected"),
    [
        pytest.param(_AC + _line("57%; charging; 1:23 remaining"), _cell("colour28", "+", 57), id="charging"),
        pytest.param(_AC + _line("99%; finishing charge; 0:05 remaining"), _cell("colour28", "+", 99), id="finishing-charge"),
        pytest.param(_AC + _line("100%; charged; 0:00 remaining"), _cell("colour28", "=", 100), id="charged"),
        pytest.param(_AC + _line("80%; Not Charging; (no estimate)"), _cell("colour28", "=", 80), id="not-charging"),
        pytest.param(_AC + _line("78%; AC attached; not charging"), _cell("colour28", "=", 78), id="ac-attached-not-charging"),
        pytest.param(_AC + _line("5%; charging; 3:00 remaining"), _cell("colour28", "+", 5), id="low-on-ac-stays-green"),
        pytest.param(_BATT + _line("15%; discharging; 1:00 remaining"), _cell("colour130", "-", 15), id="discharging-15"),
        pytest.param(_BATT + _line("5%; discharging; 0:10 remaining"), _cell("colour196", "-", 5), id="discharging-5"),
        pytest.param(_BATT + _line("21%; discharging; 2:00 remaining"), _cell("colour28", "-", 21), id="discharging-21"),
        pytest.param(_BATT + _line("20%; discharging; 1:50 remaining"), _cell("colour130", "-", 20), id="discharging-20"),
        pytest.param(_BATT + _line("11%; discharging; 1:00 remaining"), _cell("colour130", "-", 11), id="discharging-11"),
        pytest.param(_BATT + _line("10%; discharging; 0:50 remaining"), _cell("colour196", "-", 10), id="discharging-10"),
        pytest.param(_AC, " " * 8, id="desktop-without-battery"),
        pytest.param("", " " * 8, id="empty-pmset-output"),
    ],
)
def test_battery_script_renders_exact_eight_column_cells(tmp_path: Path, pmset: str, expected: str) -> None:
    fixture = tmp_path / "pmset.txt"
    fixture.write_text(pmset, encoding="utf-8")
    result = subprocess.run(
        [str(BATTERY), str(fixture)],
        env={"PATH": "/usr/bin:/bin", "LANG": "C"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == expected
    assert len(re.sub(r"#\[[^\]]*\]", "", result.stdout)) == 8


# --- tmux.conf on throwaway servers ---


@needs_tmux
def test_conf_sources_with_zero_output_and_is_idempotent(sandbox: Sandbox, tmp_path: Path) -> None:
    server = sandbox.server(cfgcheck=True)
    first = server.tmux(
        "-f", "/dev/null", "new-session", "-d", "-s", "code", "sleep 600", ";", "source-file", str(CONF),
        check=False,
    )
    assert (first.returncode, first.stdout, first.stderr) == (0, "", "")
    server.note_pid()

    def state() -> list[str]:
        return [
            server.out("show-options", "-g"),
            server.out("show-options", "-gw"),
            server.out("show-options", "-s"),
            server.out("show-hooks", "-g"),
            server.out("show-hooks", "-gw"),
            server.out("list-keys"),
        ]

    snapshot = state()
    all_hooks = snapshot[3] + "\n" + snapshot[4]
    assert "wait-for -S mp_ws_tmux" in all_hooks
    for slot in ("window-linked[80]", "window-unlinked[80]", "alert-bell[80]",
                 "session-window-changed[80]", "window-renamed[80]"):
        assert slot in all_hooks, slot
    again = server.tmux("source-file", str(CONF), check=False)
    assert (again.returncode, again.stdout, again.stderr) == (0, "", "")
    assert state() == snapshot

    # Source only the push hook twice, without resetting [0] or [80].
    fragment = tmp_path / "bell.conf"
    fragment.write_text(next(line for line in CONF.read_text().splitlines() if line.startswith(BELL_HOOK)) + "\n")
    server.tmux("source-file", str(fragment), str(fragment))
    assert state() == snapshot

    # Negative control: the same check reports a broken file.
    broken = tmp_path / "broken.conf"
    broken.write_text("set -g no-such-option on\n", encoding="utf-8")
    bad = server.tmux("source-file", str(broken), check=False)
    assert bad.returncode != 0 or bad.stdout or bad.stderr


@needs_tmux
def test_conf_options_hooks_and_bindings(sandbox: Sandbox) -> None:
    server = sandbox.start(CONF, cfgcheck=True)
    flags = {"g": "-gv", "s": "-sv", "w": "-gwv"}
    expected = {
        ("g", "mouse"): "on",
        ("g", "history-limit"): "100000",
        ("g", "window-size"): "latest",
        ("s", "escape-time"): "10",
        ("w", "mode-keys"): "vi",
        ("s", "set-clipboard"): "on",
        ("w", "monitor-bell"): "on",
        ("g", "bell-action"): "any",
        ("g", "visual-bell"): "both",
        ("g", "status"): "2",
        ("g", "status-position"): "bottom",
        ("g", "status-justify"): "left",
        ("w", "automatic-rename"): "off",
        ("w", "window-status-style"): "bg=colour236,fg=colour250",
        ("w", "window-status-current-style"): "bg=colour24,fg=colour231,bold",
        ("w", "window-status-bell-style"): "bg=colour196,fg=colour231,bold",
        ("w", "window-status-separator"): "",
        ("g", "base-index"): "0",
        ("g", "renumber-windows"): "off",
        ("g", "@mcfg_select"): str(sandbox.select_bin),
    }
    for (scope, name), value in expected.items():
        assert server.out("show-options", flags[scope], name) == value, name
    assert server.out("show-options", "-sv", "default-terminal") == "tmux-256color"
    assert "*:RGB" in server.out("show-options", "-s", "terminal-features")
    assert server.out("show-environment", "-g", "COLORTERM") == "COLORTERM=truecolor"
    assert server.out("show-environment", "-g", "CLAUDE_CODE_TMUX_TRUECOLOR") == "CLAUDE_CODE_TMUX_TRUECOLOR=1"
    assert server.out("show-environment", "-g", "MP_TMUX_DIR") == f"MP_TMUX_DIR={ASSETS}"
    assert server.out("show-environment", "-g", "MENU_REFRESH").startswith("MENU_REFRESH=run -b -t =code: ")

    inactive = server.out("show-options", "-gwv", "window-status-format")
    active = server.out("show-options", "-gwv", "window-status-current-format")
    assert "#{p2:window_index}:#{?#{@i0},#{@i0},#{p4:#{=4:window_name}}} " in inactive
    assert "#{p2:window_index}:#{?#{@a0},#{@a0},#{p4:#{=4:window_name}}} " in active

    row0 = server.out("show-options", "-gv", "status-format[0]")
    assert row0.startswith("#[range=user|menu,#{?#{==:#{@launcher},1},bg=colour23 fg=colour231 bold,bg=colour208 fg=colour16 bold}] ⌂ 菜单 #[norange,default]")
    assert "#{?#{==:#{@launcher},1},," in row0
    assert row0.endswith("#[range=user|redraw,bg=colour28,fg=colour231,bold] ↻ 重绘 #[norange,default]")
    assert "#{T:window-status-format}" in row0 and "#{T:window-status-current-format}" in row0
    row1 = server.out("show-options", "-gv", "status-format[1]")
    assert "#{?#{==:#{@launcher},1},," in row1
    assert "#{?#{@i1},#{@i1},#{p4:}}" in row1 and "#{?#{@a1},#{@a1},#{p4:}}" in row1
    assert "#{E:@cs_tab_badge_i}" in row1 and "#{E:@cs_tab_badge_a}" in row1
    badge_i = server.out("show-options", "-gv", "@cs_tab_badge_i")
    badge_a = server.out("show-options", "-gv", "@cs_tab_badge_a")
    assert badge_i.startswith("#{?window_bell_flag,🔔  ,")
    assert "direct-claude" in badge_i and "direct-codex" in badge_i and "direct-agy" in badge_i
    assert "direct-claude" in badge_a and "direct-codex" in badge_a and "direct-agy" in badge_a
    shell_row0 = server.out("show-options", "-gv", "@cs_shell_row0")
    assert shell_row0.startswith("#[fill=colour235]#[range=user|back,bg=colour24,fg=colour231,bold] ▾ 收起 Shell ")
    shell_row1 = server.out("show-options", "-gv", "@cs_shell_row1")
    assert shell_row1.startswith("#[fill=colour235]#[range=user|back,bg=colour24,fg=colour153]   Ctrl-B s   ")
    for value in (row1, shell_row1):
        # Rules 1-4 of the battery cell: unstyled range, no % in #(), no #{pN:} padding,
        # and a literal $MP_TMUX_DIR left for the job shell.
        assert value.endswith(BATTERY_JOB)
        assert "%" not in value
        assert "#{p8:" not in value

    hooks = _hooks(server.out("show-hooks", "-g")) | _hooks(server.out("show-hooks", "-gw"))
    assert hooks["pane-set-clipboard[0]"] == 'run-shell -b "tmux -S #{q:socket_path} save-buffer - | pbcopy"'
    for name in ("window-linked[0]", "window-unlinked[0]", "alert-bell[0]", "session-window-changed[0]"):
        assert hooks[name].startswith('if-shell -F "#{==:#{hook_session_name},code}" "run -b -t =code: '), name
        assert "trigger(f12)" in hooks[name] and "--max-time 1" in hooks[name]
    assert "#{m/r:(^|;)#{hook_window};," in hooks["window-renamed[0]"] and "trigger(f12)" in hooks["window-renamed[0]"]
    assert "#{q:@mcfg_select} --close-popup" in hooks["session-window-changed[1]"]
    bell = hooks["alert-bell[1]"]
    for fragment in (
        "#{==:#{hook_session_name},code}",
        "#{E:@mp_bell_url_ok}",
        "curl -q -fsS --noproxy ",
        "-m 12 -X POST",
        "--data-urlencode w=#{q:window_name}",
        "--data-urlencode p=#{q:@proj}",
        "--data-urlencode s=#{q:@sid}",
        "--data-urlencode wid=#{q:window_id}",
        "--data-urlencode pid=#{q:pane_id}",
        "http://127.0.0.1:8850/api/push/bell",
        "#{q:@mp_bell_url}",
    ):
        assert fragment in bell
    assert " -G " not in bell
    assert sorted(name for name in hooks if name.startswith(("alert-bell[", "session-window-changed["))) == [
        "alert-bell[0]",
        "alert-bell[1]",
        "alert-bell[80]",
        "session-window-changed[0]",
        "session-window-changed[1]",
        "session-window-changed[80]",
    ]
    for name in ("window-linked[80]", "window-unlinked[80]", "alert-bell[80]", "session-window-changed[80]"):
        assert hooks[name] == 'if-shell -F "#{==:#{hook_session_name},code}" "wait-for -S mp_ws_tmux"', name
    assert hooks["window-renamed[80]"] == (
        'if-shell -F "#{m/r:(^|;)#{hook_window};,#{S:#{?#{==:#{session_name},code},#{W:#{window_id};},}}}" '
        '"wait-for -S mp_ws_tmux"'
    )

    def key(table: str, name: str) -> str:
        return server.out("list-keys", "-T", table, name)

    launcher = "CLAUDE_SELECT_SOCKET_PATH=#{q:socket_path} #{q:@mcfg_select}"
    for event in ("MouseDown1Status", "SecondClick1Status", "TripleClick1Status"):
        status_click = key("root", event)
        for fragment in (
            "#{==:#{mouse_status_range},menu}",
            "#{==:#{@menu_pane},1}",
            "kill-pane",
            "CS_POPUP_CTX=",
            "CS_POPUP_NO_MENU=",
            f"{launcher} --popup #{{q:client_name}}",
            "#{==:#{mouse_status_range},back}",
            f"{launcher} --shell-back #{{q:client_name}}",
            "#{==:#{mouse_status_range},redraw}",
            "refresh-client",
            "select-window -t =",
        ):
            assert fragment in status_click, (event, fragment)
    # DoubleClick1Status must remain unbound so rapid second clicks only trigger
    # once on SecondClick1Status (mousedown) rather than twice on release.
    assert "DoubleClick1Status" not in server.out("list-keys", "-T", "root")
    assert "refresh-client" in key("prefix", "r") and "↻ print" in key("prefix", "r")
    assert "#{==:#{@menu_pane},1}" in key("prefix", "p") and "kill-pane" in key("prefix", "p")
    assert f"{launcher} --popup #{{q:client_name}}" in key("prefix", "p")
    assert "select-window -t =code:0" in key("prefix", "0")
    assert f"{launcher} --compact" in key("prefix", "C")
    assert f"{launcher} --toggle-shell #{{q:client_name}}" in key("prefix", "s")
    assert "pane-died[70]" in hooks and "respawn-pane" in hooks["pane-died[70]"]


@needs_tmux
def test_bell_url_override_accepts_only_loopback_http_targets(sandbox: Sandbox) -> None:
    server = sandbox.start(CONF, cfgcheck=True)
    server.tmux("set-option", "-gu", "@mp_bell_url")
    assert server.out("display-message", "-p", "#{E:@mp_bell_url_ok}") == "1"
    cases = {
        "http://127.0.0.1:9123/api/push/bell": "1",
        "http://127.0.0.1:9123": "1",
        "http://127.0.0.1:1@localhost:9123/api/push/bell": "0",
        "http://localhost:9123/api/push/bell": "0",
        "http://127.0.0.10:9123/api/push/bell": "0",
        "http://192.168.1.2:9123/api/push/bell": "0",
        "https://127.0.0.1:9123/api/push/bell": "0",
        "http://127.0.0.1:/api/push/bell": "0",
        "http://127.0.0.1:9123/a b": "0",
        "http://127.0.0.1:9123/$(id)": "0",
        "http://127.0.0.1:9123/x?y=1": "0",
    }
    for url, ok in cases.items():
        server.tmux("set-option", "-g", "@mp_bell_url", url)
        assert server.out("display-message", "-p", "#{E:@mp_bell_url_ok}") == ok, url


def _ring(server: Server, session: str, name: str, **options: str) -> tuple[str, str]:
    wid, pid = server.out(
        "new-window", "-d", "-P", "-F", "#{window_id} #{pane_id}",
        "-t", f"{session}:", "-n", name, "read line; printf '\\a'; sleep 600",
    ).split()
    for option, value in options.items():
        server.tmux("set-option", "-w", "-t", wid, f"@{option}", value)
    server.tmux("send-keys", "-t", pid, "Enter")
    _wait_for(
        lambda: server.out("display-message", "-p", "-t", pid, "#{window_bell_flag}") == "1",
        what=f"bell on {wid}",
    )
    return wid, pid


@needs_tmux
@pytest.mark.parametrize("shell", SHELLS)
def test_bell_push_posts_escaped_window_data_only_from_code_to_loopback(
    sandbox: Sandbox, bell_endpoint: BellEndpoint, shell: str
) -> None:
    # If curl reads its rc or respects proxies, it will not reach the stub.
    (sandbox.home / ".curlrc").write_text('request-target = "/curlrc-was-read"\n')
    sandbox.env.update(http_proxy="http://127.0.0.1:1", no_proxy="")
    server = sandbox.start(CONF, cfgcheck=True, shell=shell)
    server.tmux("new-session", "-d", "-s", "shell", "-x", "120", "-y", "30", "sleep 600")

    # A userinfo trick that a loose check would deliver to the stub is refused.
    server.tmux("set-option", "-g", "@mp_bell_url", f"http://127.0.0.1:1@localhost:{bell_endpoint.port}/api/push/bell")
    _ring(server, "code", "refused")
    # A valid target, but the standalone shell session never pushes.
    server.tmux("set-option", "-g", "@mp_bell_url", bell_endpoint.url)
    _ring(server, "shell", "shell-bell")

    root = sandbox.root
    name = f"win \"q\" 's'; $(touch {root}/m1) 中文"
    proj = f"{root}/proj \"a\" 'b'; $(touch {root}/m2) 项目"
    sid = f"sid \"c\" 'd'; $(touch {root}/m3) `touch {root}/m4` 会话"
    wid, pid = _ring(server, "code", name, proj=proj, sid=sid)

    _wait_for(lambda: bell_endpoint.requests, what="the bell push")
    _wait_for(lambda: BELL_ERROR not in server.out("show-messages", "-J"), what="bell jobs to exit")
    assert len(bell_endpoint.requests) == 1

    # tmux uses /bin/sh for run-shell regardless of default-shell. Execute the
    # actual format-expanded command explicitly for each shell in the matrix.
    hook = _hooks(server.out("show-hooks", "-g"))["alert-bell[1]"]
    command = shlex.split(hook)[-2]
    expanded = server.out("display-message", "-p", "-t", pid, command)
    result = subprocess.run([shell, "-c", expanded], env=server.env, capture_output=True, text=True, timeout=15)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert len(bell_endpoint.requests) == 2
    assert re.fullmatch(r"@\d+", wid) and re.fullmatch(r"%\d+", pid)
    for method, path, content_type, body in bell_endpoint.requests:
        assert (method, path) == ("POST", "/api/push/bell")
        assert content_type == "application/x-www-form-urlencoded"
        assert urllib.parse.parse_qs(body, keep_blank_values=True, strict_parsing=True) == {
            "w": [name], "p": [proj], "s": [sid], "wid": [wid], "pid": [pid],
        }
    assert not (root / BELL_ERROR).exists()
    assert not any((root / marker).exists() for marker in ("m1", "m2", "m3", "m4"))


@needs_tmux
def test_bell_push_logs_http_failure_without_entering_view_mode(sandbox: Sandbox, bell_endpoint: BellEndpoint) -> None:
    bell_endpoint.status = 500
    server = sandbox.start(CONF, cfgcheck=True)
    server.tmux("set-option", "-g", "@mp_bell_url", bell_endpoint.url)
    client = sandbox.attach(server, "code")
    active = server.out("display-message", "-p", "-t", "code:", "#{pane_id}")
    wid, pid = _ring(server, "code", "private window", proj="private project", sid="private session")
    log = sandbox.root / BELL_ERROR
    diagnostic = _wait_for(lambda: log.exists() and log.read_text(), what="the HTTP 500 diagnostic")
    _wait_for(lambda: BELL_ERROR not in server.out("show-messages", "-J"), what="the failed job to exit")
    assert len(bell_endpoint.requests) == 1
    assert log.stat().st_mode & 0o777 == 0o600
    assert len(diagnostic) < 300 and "private" not in diagnostic
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z curl exit=22: curl: \(22\) [^\n]*500\n", diagnostic)
    for pane in (active, pid):
        assert server.out("display-message", "-p", "-t", pane, "#{pane_in_mode}") == "0"
    assert b"curl:" not in client.output() and b"private response body" not in client.output()
    assert client.proc.poll() is None
    server.tmux("select-window", "-t", wid)
    assert server.out("display-message", "-p", "-t", "code:", "#{window_id}") == wid


@needs_tmux
def test_pane_set_clipboard_hook_copies_through_the_running_socket(sandbox: Sandbox) -> None:
    server = sandbox.start(CONF, cfgcheck=True)
    payload = "line one\nline two 你好 $(x)"
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    server.tmux("new-window", "-d", "-t", "code:", "-n", "clip", f"printf '\\033]52;c;{encoded}\\007'; sleep 600")
    _wait_for(sandbox.clip.exists, what="pbcopy to receive the OSC 52 buffer")
    assert sandbox.clip.read_text(encoding="utf-8") == payload


@needs_tmux
@pytest.mark.parametrize("shell", SHELLS)
def test_server_starts_one_watcher_and_cfgcheck_sockets_skip_it(sandbox: Sandbox, shell: str) -> None:
    server = sandbox.start(CONF, cfgcheck=False, shell=shell)
    socket_path = server.socket_path

    def is_watch(record: dict[str, Any]) -> bool:
        return record["argv"][:1] == ["--watch"]

    (watch,) = sandbox.wait_record(is_watch, what="the title watcher")
    assert watch["argv"] == ["--watch", str(server.pid)]
    assert watch["socket"] == socket_path

    check = sandbox.start(CONF, cfgcheck=True, shell=shell)
    check_path = check.socket_path
    # Positive control through the same binary: a window switch in code closes the popup.
    check.tmux("new-window", "-t", "code:", "sleep 600")
    sandbox.wait_record(
        lambda r: r["argv"] == ["--close-popup"] and r["socket"] == check_path,
        what="--close-popup from the cfgcheck server",
    )
    watchers = [r for r in sandbox.records() if is_watch(r)]
    assert [r["socket"] for r in watchers] == [socket_path]


@needs_tmux
def test_resourcing_upgrades_an_existing_shell_session_in_place(sandbox: Sandbox) -> None:
    server = sandbox.start(CONF, cfgcheck=True)
    server.tmux("new-session", "-d", "-s", "shell", "sleep 600")
    assert server.out("show-options", "-qv", "-t", "=shell:", "status") == ""
    again = server.tmux("source-file", str(CONF), check=False)
    assert (again.returncode, again.stdout, again.stderr) == (0, "", "")
    assert server.out("show-options", "-qv", "-t", "=shell:", "status") == "2"
    assert server.out("show-options", "-qv", "-t", "=shell:", "status-format[0]") == "#{E:@cs_shell_row0}"
    assert server.out("show-options", "-qv", "-t", "=shell:", "status-format[1]") == "#{E:@cs_shell_row1}"
    assert server.out("show-options", "-qv", "-t", "=code:", "status-format[0]") == ""


@needs_tmux
def test_attached_client_status_clicks_prefix_keys_and_battery_job(sandbox: Sandbox) -> None:
    # A byte-identical copy of the conf next to a colocated claude-select recorder and sentinel
    # battery script proves the conf locates its siblings from its own path and keeps a literal
    # $MP_TMUX_DIR; job output with % is shown verbatim.
    assets = sandbox.root / "pkg" / "mpclaude" / "assets"
    assets.mkdir(parents=True)
    conf = assets / "tmux.conf"
    shutil.copy2(CONF, conf)
    shutil.copy2(sandbox.select_bin, assets / "claude-select")
    _write_exec(assets / "tmux-status-battery.sh", "#!/bin/sh\nprintf '%s' '#[bg=colour28] mp%H7z '\n")

    server = sandbox.start(conf, cfgcheck=True)
    server.tmux("set-option", "-w", "-t", "code:0", "@launcher", "1")
    server.tmux("set-option", "-w", "-t", "code:0", "remain-on-exit", "on")
    server.tmux("new-window", "-t", "code:", "-n", "one", "sleep 600")
    server.tmux("new-window", "-d", "-t", "code:", "-n", "two", "sleep 600")
    server.tmux("new-session", "-d", "-s", "shell", "-x", "120", "-y", "30", "sleep 600")
    assert server.tmux("source-file", str(conf)).stdout == ""
    socket_path = server.socket_path
    client = sandbox.attach(server, "code")
    _wait_for(lambda: b"mp%H7z" in client.output(), what="the battery job on the status bar")
    assert "⌂ 菜单".encode() in client.output()

    def launched(*argv: str, count: int = 1) -> None:
        sandbox.wait_record(
            lambda r: r["argv"] == list(argv) and r["socket"] == socket_path,
            count=count,
            what=" ".join(argv),
        )

    client.write(b"\x02p")
    launched("--popup", client.name)
    # Prefix+0 jumps directly to permanent home window 0, then return to work window 1.
    client.write(b"\x020")
    _wait_for(lambda: server.out("display-message", "-p", "-t", "code:", "#{window_index}") == "0", what="prefix+0 home jump")
    server.tmux("select-window", "-t", "code:1")
    client.write(b"\x02s")
    launched("--toggle-shell", client.name)
    mark = len(client.output())
    client.write(b"\x02r")
    _wait_for(lambda: "↻ print".encode() in client.output()[mark:], what="the redraw message")

    # Row 0 column 3 is the Menu button; row 1 column 12 is work window 1's bottom half (window 0 is omitted from tabs).
    client.click(3, 29)
    launched("--popup", client.name, count=2)
    # Rapid 2nd and 3rd clicks within tmux's multi-click window fire SecondClick1Status and
    # TripleClick1Status (DoubleClick1Status stays unbound, so 2 rapid clicks = 2 launches).
    client.click(3, 29)
    client.click(3, 29)
    launched("--popup", client.name, count=4)

    # When a floating menu pane (@menu_pane=1) is active, clicking the Menu button closes it
    # directly via kill-pane without launching any subprocess.
    assert len([r for r in sandbox.take_records() if "--popup" in r["argv"]]) == 4
    menu_pane = server.out(
        "new-pane", "-t", "code:1", "-O", "-C", "-A", "-B", "none",
        "-x", "60", "-y", "16", "-X", "4", "-Y", "2", "-P", "-F", "#{pane_id}", "--", "sleep", "60",
    )
    server.tmux("set-option", "-p", "-t", menu_pane, "@menu_pane", "1")
    client.click(3, 29)
    _wait_for(
        lambda: menu_pane not in server.out("list-panes", "-s", "-t", "code", "-F", "#{pane_id}").splitlines(),
        what="instant kill-pane on active @menu_pane=1",
    )
    assert [r for r in sandbox.take_records() if "--popup" in r["argv"]] == []

    server.tmux("select-window", "-t", "code:2")
    launched("--close-popup")
    client.click(12, 30)
    _wait_for(lambda: server.out("display-message", "-p", "-t", "code:", "#{window_index}") == "1", what="tab click")
    launched("--close-popup", count=2)

    # The shell session bar: its bottom-left hint cell is the Hide Shell button.
    server.tmux("switch-client", "-c", client.name, "-t", "=shell")
    _wait_for(lambda: b"Ctrl-B s" in client.output(), what="the shell session bar")
    client.click(3, 30)
    launched("--shell-back", client.name)


@needs_tmux
def test_conf_hot_reload_updates_paths_from_current_file(sandbox: Sandbox) -> None:
    old_dir = sandbox.root / "legacy dir"
    new_dir = sandbox.root / "new assets"
    old_dir.mkdir()
    new_dir.mkdir()
    old_conf = old_dir / "tmux.conf"
    old_conf.write_text("set -g @mcfg_select /old/claude-select\nset-environment -g MP_TMUX_DIR /old\n")
    new_conf = new_dir / "tmux.conf"
    shutil.copy2(CONF, new_conf)
    shutil.copy2(sandbox.select_bin, new_dir / "claude-select")

    server = sandbox.start(old_conf, cfgcheck=True)
    assert server.out("show-options", "-gv", "@mcfg_select") == "/old/claude-select"
    assert server.tmux("source-file", str(new_conf)).stdout == ""
    assert server.out("show-options", "-gv", "@mcfg_select") == str(new_dir / "claude-select")
    assert server.out("show-environment", "-g", "MP_TMUX_DIR") == f"MP_TMUX_DIR={new_dir}"


@needs_tmux
def test_conf_and_native_fragment_loaded_through_asset_link_record_link_paths(sandbox: Sandbox) -> None:
    site, link = _versioned_install(sandbox.root)
    server = sandbox.start(link / "tmux.conf", cfgcheck=True)
    assert server.tmux("source-file", str(link / "tmux-native-selection.conf")).stdout == ""
    recorded = {
        "@mcfg_select": server.out("show-options", "-gv", "@mcfg_select"),
        "MP_TMUX_DIR": server.out("show-environment", "-g", "MP_TMUX_DIR").partition("=")[2],
        "@cs_web_selection_clear": server.out("show-options", "-sv", "@cs_web_selection_clear"),
        "@cs_web_selection_forget": server.out("show-options", "-sv", "@cs_web_selection_forget"),
    }
    assert recorded == {
        "@mcfg_select": str(sandbox.select_bin),
        "MP_TMUX_DIR": str(link),
        "@cs_web_selection_clear": str(link / "tmux-native-selection-clear.conf"),
        "@cs_web_selection_forget": str(link / "tmux-native-selection-forget.conf"),
    }
    assert not any("cpython-" in value for value in recorded.values())

    # Negative control: loading the same files through the versioned path records the versioned path.
    versioned = site / "mpclaude" / "assets"
    assert server.tmux("source-file", str(versioned / "tmux.conf")).stdout == ""
    assert server.tmux("source-file", str(versioned / "tmux-native-selection.conf")).stdout == ""
    assert "cpython-3.99.0-test" in server.out("show-environment", "-g", "MP_TMUX_DIR")
    assert "cpython-3.99.0-test" in server.out("show-options", "-sv", "@cs_web_selection_clear")


@needs_tmux
def test_status_bar_reflects_dual_claude_modes_and_clients_with_aligned_widths(sandbox: Sandbox) -> None:
    server = sandbox.start(CONF, cfgcheck=True)
    # Seed windows for every mode: gateway Claude, direct Claude, Codex, AGY, registered tool, plain.
    specs = [
        ("gw-work", "/tmp/p", "sid-gw", "", "UCP "),
        ("dc-work", "/tmp/p", "sid-dc", "direct-claude", "DIR "),
        ("cdx-work", "/tmp/p", "", "direct-codex", "CDX "),
        ("agy-work", "/tmp/p", "", "direct-agy", "AGY "),
        ("gem-tool", "", "", "gemini", "APP "),
        ("plain", "", "", "", "    "),
    ]
    targets: list[tuple[str, str, str]] = []
    for name, proj, sid, tool, want_badge in specs:
        target = server.out(
            "new-window", "-d", "-P", "-F", "#{session_name}:#{window_index}",
            "-t", "code:", "-n", name, "sleep 600",
        )
        if proj:
            server.tmux("set-option", "-w", "-t", target, "@proj", proj)
        if sid:
            server.tmux("set-option", "-w", "-t", target, "@sid", sid)
        if tool:
            server.tmux("set-option", "-w", "-t", target, "@tool", tool)
        a0, a1, i0, i1 = _split_halves(name)
        for opt, val in (("@a0", a0), ("@a1", a1), ("@i0", i0), ("@i1", i1)):
            server.tmux("set-option", "-w", "-t", target, opt, val)
        targets.append((target, tool, want_badge))

    strip_style = lambda s: re.sub(r"#\[[^\]]*\]", "", s)
    for target, tool, want_badge in targets:
        # Inactive and active 4-col badges must match expected text and exact 4-column width.
        bi = server.out("display-message", "-p", "-t", target, "#{E:@cs_tab_badge_i}")
        ba = server.out("display-message", "-p", "-t", target, "#{E:@cs_tab_badge_a}")
        assert strip_style(bi) == want_badge, (target, bi)
        assert strip_style(ba) == want_badge, (target, ba)
        assert _display_width(strip_style(bi)) == 4
        assert _display_width(strip_style(ba)) == 4
        # Row 0 cell width and Row 1 cell width must be strictly equal for both active and inactive tabs.
        r0_i = strip_style(server.out("display-message", "-p", "-t", target, "#{T:window-status-format}"))
        r1_i = strip_style(server.out("display-message", "-p", "-t", target, "#{E:@cs_tab_badge_i}#{?#{@i1},#{@i1},#{p4:}} "))
        r0_a = strip_style(server.out("display-message", "-p", "-t", target, "#{T:window-status-current-format}"))
        r1_a = strip_style(server.out("display-message", "-p", "-t", target, "#{E:@cs_tab_badge_a}#{?#{@a1},#{@a1},#{p4:}} "))
        assert _display_width(r0_i) == _display_width(r1_i), (target, r0_i, r1_i)
        assert _display_width(r0_a) == _display_width(r1_a), (target, r0_a, r1_a)
        # Distinct tab styles between gateway Claude and direct Claude/Codex/AGY.
        sa = server.out("display-message", "-p", "-t", target, "#{E:@cs_tab_style_a}")
        si = server.out("display-message", "-p", "-t", target, "#{E:@cs_tab_style_i}")
        if tool == "direct-claude":
            assert "bg=colour130" in sa and "bg=colour58" in si
        elif tool == "direct-codex":
            assert "bg=colour61" in sa and "bg=colour53" in si
        elif tool == "direct-agy":
            assert "bg=colour30" in sa and "bg=colour23" in si
        else:
            assert "bg=colour24" in sa and "bg=colour236" in si

    # Bell priority: a ringing direct-claude window switches to red bell style and bell glyph (4 cols).
    ring_target = server.out(
        "new-window", "-d", "-P", "-F", "#{session_name}:#{window_index}",
        "-t", "code:", "-n", "ring-dc", "read line; printf '\\a'; sleep 600",
    )
    server.tmux("set-option", "-w", "-t", ring_target, "@tool", "direct-claude")
    server.tmux("send-keys", "-t", ring_target, "Enter")
    _wait_for(
        lambda: server.out("display-message", "-p", "-t", ring_target, "#{window_bell_flag}") == "1",
        what="bell on direct-claude window",
    )
    assert "bg=colour196" in server.out("display-message", "-p", "-t", ring_target, "#{E:@cs_tab_style_i}")
    bell_badge = strip_style(server.out("display-message", "-p", "-t", ring_target, "#{E:@cs_tab_badge_i}"))
    assert bell_badge == "🔔  " and _display_width(bell_badge) == 4

    # Live attached client renders every mode badge on the bottom bar.
    client = sandbox.attach(server, "code", cols=160)
    _wait_for(
        lambda: all(token.encode() in client.output() for token in ("UCP", "DIR", "CDX", "AGY", "APP")),
        what="all client/mode badges on the live status bar",
    )
