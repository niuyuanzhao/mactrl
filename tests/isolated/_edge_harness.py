"""Real Edge, real Workspace; the only test doubles are upstream HTTP and clipboard.

A harness owns one server and its temp tree; tabs share the primary profile, while
mobile and second-device pages get new persistent profiles. Close in reverse order
and verify the owned processes and files even if browser assertions failed.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import ExitStack, suppress
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from _claude_select_bin import build_repo_claude_select, stage_assets_root

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page, Response, Route

_PLATFORM = Path(__file__).resolve().parents[2]
_WEB = _PLATFORM / "packages" / "web"
_ASSETS = _PLATFORM / "packages" / "integrations" / "claude" / "src" / "mpclaude" / "assets"
_EDGE = Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_PORTS_NOT_FOR_TESTS = frozenset(range(8850, 8861)) | {9223}
_LISTENER = re.compile(r"^(\S+) (http://127\.0\.0\.1:(\d+))$", re.MULTILINE)
_UPSTREAM_BUNDLES = {"control-panel", "documents", "explainer", "notifications", "voice"}

# Record every page WebSocket, its text frames and close codes without intercepting traffic.
# Part of every harness context; tests that launch Edge themselves can add it directly.
SOCKET_PROBE = r"""(() => {
    const frames = window.__edgeFrames = [];
    const sockets = window.__edgeSockets = [];
    const closes = window.__edgeCloses = [];
    const Native = window.WebSocket;
    const send = Native.prototype.send;
    Native.prototype.send = function (data) {
        const result = Reflect.apply(send, this, arguments);
        frames.push({direction: 'sent', url: this.url, data: String(data)});
        return result;
    };
    window.WebSocket = new Proxy(Native, {
        construct(target, args, newTarget) {
            const ws = Reflect.construct(target, args, newTarget);
            sockets.push(ws);
            ws.addEventListener('message', event => {
                frames.push({direction: 'received', url: ws.url, data: String(event.data)});
            });
            ws.addEventListener('close', event => {
                closes.push({url: ws.url, code: event.code, reason: event.reason});
            });
            return ws;
        },
    });
})();
"""

_INIT = SOCKET_PROBE + r"""(() => {
    if (!window.__edgeClipboard) {
        const clipboard = window.__edgeClipboard = {text: '', writes: []};
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: {
                readText: async () => clipboard.text,
                writeText: async text => {
                    clipboard.text = String(text);
                    clipboard.writes.push(clipboard.text);
                },
            },
        });
    }
    const exec = document.execCommand;
    document.execCommand = function (command, ...args) {
        if (/^(copy|cut|paste)$/i.test(command)) return false;
        return exec.call(this, command, ...args);
    };
    for (const event of ['copy', 'cut']) {
        window.addEventListener(event, e => e.preventDefault(), {capture: true});
    }
    // A trusted paste shortcut must not read the OS pasteboard. For the paste
    // event path, tests dispatch a ClipboardEvent with an in-memory DataTransfer.
    window.addEventListener('keydown', e => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'v') e.preventDefault();
    });
})();"""


def edge_unavailable(*, use_tmux: bool = False) -> str | None:
    """Return a concrete missing test prerequisite, not an application verdict."""
    if not _EDGE.is_file():
        return "Microsoft Edge is not installed"
    if not (_WEB / "vendor" / "dist" / "xterm.js").is_file():
        return "vendored xterm.js has not been synced"
    if use_tmux and not shutil.which("tmux", path=_PATH):
        return "tmux is not installed"
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return "Playwright is not installed"
    return None


# The main terminal's live state, read from the browser socket and its output frames.
_TERMINAL_LIVE = r"""() => {
    const main = url => new URL(url).pathname === '/ws';
    const output = f => { try { return JSON.parse(f.data)[0] === 'stdout'; } catch { return false; } };
    return window.__edgeSockets.some(s => main(s.url) && s.readyState === WebSocket.OPEN)
        && window.__edgeFrames.some(f => f.direction === 'received' && main(f.url) && output(f));
}"""


def expect_terminal_connected(page: Page, *, timeout: float = 12_000) -> None:
    """Wait for the state the removed ``#ws-status`` badge showed as "Connected".

    The 1:1 UI restore dropped the badge. "Connected" meant: the main ``/ws`` socket is open and
    the session is neither evicted nor PTY-dead. Require the rendered xterm, an open ``/ws``
    socket that has delivered terminal output, and a hidden ``#term-reclaim`` (the shell shows
    it only after an eviction or a PTY exit). The page must carry ``SOCKET_PROBE``.
    """
    from playwright.sync_api import expect

    page.locator("#terminal-main-viewport .xterm-screen").wait_for(state="visible", timeout=timeout)
    page.wait_for_function(_TERMINAL_LIVE, timeout=timeout)
    expect(page.locator("#term-reclaim")).to_be_hidden()


def _processes() -> dict[int, tuple[int, int, str, str, str]]:
    snapshot = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,pgid=,state=,lstart=,command="],
                              capture_output=True, text=True, check=True, timeout=5)
    processes = {}
    for line in snapshot.stdout.splitlines():
        fields = line.split(maxsplit=9)
        if len(fields) == 10:
            pid, parent, group, state, *start, command = fields
            processes[int(pid)] = (int(parent), int(group), state, " ".join(start), command)
    return processes


def _pdf(text: str) -> bytes:
    literal = re.sub(r"([\\()])", r"\\\1", text.replace("\n", " ").replace("\r", " "))
    stream = f"BT /F1 16 Tf 50 700 Td ({literal}) Tj ET\n".encode("latin-1")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream",
    )
    pdf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


class EdgeWorkspaceHarness:
    """Single-use fixture for ephemeral loopback Workspace and isolated Edge profiles.

    ``stub`` handles local HTTP requests (including status and body). When a bundle
    needs an upstream and no callback is provided, the same local server returns 404.
    ``proxies`` opts into subport listeners; ``proxy_urls`` contains actual ephemeral URLs.
    """

    def __init__(self, tmp_path: Path, *, enable: Sequence[str] | str = (), use_tmux: bool = False,
                 stub: Callable[[BaseHTTPRequestHandler], None] | None = None,
                 proxies: bool = False, password: str | None = None) -> None:
        self._tmp_path = tmp_path
        self.enable = tuple(x.strip() for x in (enable.split(",") if isinstance(enable, str) else enable))
        self.use_tmux = use_tmux
        self._stub = stub
        self._proxies = proxies
        self._password = password
        self._resources = ExitStack()
        self._trees: list[tempfile.TemporaryDirectory] = []
        self._cleanup_errors: list[str] = []
        self._started = False
        self._closed = False
        self._proc: subprocess.Popen | None = None
        self._socket: Path | None = None
        self._pw = None
        self._primary: BrowserContext | None = None
        self._profiles = 0
        self._owned: dict[int, str] = {}
        self._markers: set[str] = set()
        self._origins: set[tuple[str, int]] = set()
        self._allowed_http: set[tuple[str, str, int]] = set()
        self.page_errors: list[str] = []
        self.http_errors: list[tuple[str, str, int]] = []
        self.blocked_urls: list[str] = []
        self.url = ""
        self.stub_url: str | None = None
        self.proxy_urls: dict[str, str] = {}

    def __enter__(self) -> EdgeWorkspaceHarness:
        if self._started:
            raise RuntimeError("EdgeWorkspaceHarness is single-use")
        self._started = True
        try:
            self._start()
        except BaseException as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            raise
        return self

    def __exit__(self, _type, error, _traceback) -> None:
        if self._closed:
            return
        self._closed = True
        self._cleanup(self._remember_tmux)
        self._cleanup(self._find_owned)
        self._resources.close()
        self._cleanup(self._verify_processes)
        for tree in self._trees:
            self._cleanup(tree.cleanup)
            if Path(tree.name).exists():
                self._cleanup_errors.append(f"temporary tree remained: {Path(tree.name).name}")
        problems = []
        if self.page_errors or self.http_errors:
            problems.append(f"Unhandled browser errors: pageerror={self.page_errors!r}, HTTP 5xx={self.http_errors!r}")
        if self._cleanup_errors:
            problems.append(f"Edge harness teardown: {'; '.join(self._cleanup_errors)}")
        for message in problems:
            if error is not None:
                error.add_note(message)
        if problems and error is None:
            raise AssertionError("\n".join(problems))

    def _cleanup(self, action: Callable[[], object]) -> None:
        try:
            action()
        except Exception as exc:
            self._cleanup_errors.append(f"{action.__name__}: {exc}")

    def _start(self) -> None:
        tree = tempfile.TemporaryDirectory(prefix="edge-", dir=self._tmp_path)
        self._trees.append(tree)
        self.root = Path(tree.name).resolve()
        self._markers.add(str(self.root) + "/")
        self.docs, self.state, self.cache, self.home = (self.root / p for p in ("docs", "state", "cache", "home"))
        for path in (self.docs, self.state, self.cache, self.home, self.root / "tmp", self.home / ".claude"):
            path.mkdir()

        self._env = {
            "PATH": _PATH, "HOME": str(self.home), "TMPDIR": str(self.root / "tmp"),
            "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_CACHE_HOME": str(self.cache),
            "XDG_STATE_HOME": str(self.state), "XDG_DATA_HOME": str(self.home / ".local/share"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "TERM": "xterm-256color", "LANG": "en_US.UTF-8",
            "SHELL": "/bin/sh", "MP_PYTHON": sys.executable, "CLAUDE_SELECT_TEST_SHELL": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join(map(str, sorted([*_PLATFORM.glob("packages/*/src"),
                                                         *_PLATFORM.glob("packages/integrations/*/src")]))),
        }
        # Even non-tmux runs must never resolve the live socket, including from optional routes.
        self._socket_name = "mp-edge"
        self._env["TMUX_TMPDIR"] = str(self.root)
        if self.use_tmux or "control-panel" in self.enable:
            # Both tmux and the SSH control-mux directory have Unix socket path limits.
            sockets = tempfile.TemporaryDirectory(prefix="mp-edge-", dir="/tmp")
            self._trees.append(sockets)
            self._socket_root = Path(sockets.name).resolve()
            self._markers.add(str(self._socket_root) + "/")
        if self.use_tmux:
            self._setup_tmux()
        if self._stub is not None or self._proxies or _UPSTREAM_BUNDLES.intersection(self.enable):
            self._start_stub()
        self._start_workspace()

    def _setup_tmux(self) -> None:
        self._socket = self._socket_root / f"tmux-{os.getuid()}" / self._socket_name
        self._tmux_bin = shutil.which("tmux", path=_PATH)
        assert self._tmux_bin, "tmux is required for use_tmux=True"
        source = (_ASSETS / "tmux.conf").read_text(encoding="utf-8")
        lines = [line for line in source.splitlines() if not line.lstrip().startswith((
            "#", "set-hook -g pane-set-clipboard ", "set-hook -ga alert-bell ", "set-hook -g alert-bell[1] "))]
        sanitized = "\n".join(lines) + "\n"
        assert not re.search(r"\b(?:pbcopy|pbpaste|8850)\b", sanitized), "unsafe tmux fixture configuration"
        self._tmux_conf = self.root / "tmux.conf"
        self._tmux_conf.write_text(sanitized, encoding="utf-8")
        self._claude_select_bin = build_repo_claude_select()
        assets_root = stage_assets_root(self.root)
        self._env.update(
            TMUX_TMPDIR=str(self._socket_root),
            CLAUDE_SELECT_BIN=str(self._claude_select_bin),
            CLAUDE_SELECT_TMUX_BIN=self._tmux_bin,
            CLAUDE_SELECT_TMUX_CONF=str(self._tmux_conf),
            MACTRL_ASSETS_DIR=str(assets_root),
        )
        self._resources.callback(self._cleanup, self._stop_tmux)

    def tmux(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Execute tmux on this run's explicit private socket, never the ambient server."""
        if self._socket is None:
            raise RuntimeError("tmux requires use_tmux=True")
        if not args or args[0].startswith("-"):
            raise ValueError("pass a tmux command, not global tmux options")
        return subprocess.run([self._tmux_bin, "-S", str(self._socket), "-f", str(self._tmux_conf), *args],
                              env=self._env, cwd=self.root, capture_output=True, text=True, timeout=8, check=check)

    def _remember_tmux(self) -> bool:
        if self._socket is None or not self._socket.exists():
            return False
        status = self.tmux("display-message", "-p", "#{pid}", check=False)
        if status.returncode == 0:
            pid = int(status.stdout.strip())
            if (process := _processes().get(pid)) is not None:
                self._owned[pid] = process[3]
            return True
        return False

    def _stop_tmux(self) -> None:
        if self._socket is None:
            return
        if self._remember_tmux():
            self.tmux("kill-server", check=False)
        # A daemon exit may leave an unbound socket inode. Prove no listener
        # remains before removing only our socket; process verification follows.
        deadline = time.monotonic() + 3
        while self._socket.exists():
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.2)
                try:
                    probe.connect(str(self._socket))
                except (ConnectionRefusedError, FileNotFoundError):
                    self._socket.unlink(missing_ok=True)
                    return
            assert time.monotonic() < deadline, "private tmux still accepts connections after teardown"
            time.sleep(0.05)

    def _start_stub(self) -> None:
        stub = self._stub

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                if stub is None:
                    self.send_error(404)
                else:
                    stub(self)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

            def log_message(self, _format, *args) -> None:
                return  # Request output must not interleave with pytest reporting.

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_port
        self._resources.callback(self._cleanup, server.server_close)
        self._add_origin(port, "127.0.0.1", "localhost")
        self.stub_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()

        def stop_stub() -> None:
            server.shutdown()
            thread.join(5)
            assert not thread.is_alive(), "private HTTP stub did not stop"

        self._resources.callback(self._cleanup, stop_stub)

    def _add_origin(self, port: int, *hosts: str) -> None:
        assert port not in _PORTS_NOT_FOR_TESTS and port > 0, f"refusing non-isolated test port {port}"
        self._origins.update((host, port) for host in hosts)

    def _start_workspace(self) -> None:
        cmd = [sys.executable, "-m", "mpworkspace", "--host", "127.0.0.1", "--port", "0",
               "--serve-offset", "0", "--no-background", "--static-dir", str(_WEB),
               "--docs-root", str(self.docs), "--state-dir", str(self.state), "--cache-dir", str(self.cache),
               "--sessions-root", str(self.home / ".claude" / "projects"), "--tmux-socket", self._socket_name]
        if self.use_tmux:
            cmd += ["--use-tmux", "--claude-select", str(self._claude_select_bin)]
        if self._password is not None:
            from mpworkspace.auth import encode_password_record, write_password_file

            path = self.state / "test-password"
            write_password_file(path, encode_password_record(self._password))
            cmd += ["--require-password", "--password-file", str(path)]
        for bundle in self.enable:
            cmd += ["--enable", bundle]
        if self.stub_url is not None:
            cmd += self._upstream_args(self.stub_url)

        log = self.root / "workspace.log"
        with log.open("wb") as output:
            self._proc = subprocess.Popen(cmd, cwd=self.root, env=self._env, stdin=subprocess.DEVNULL,
                                          stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        self._resources.callback(self._cleanup, self._stop_workspace)
        deadline = time.monotonic() + 25
        while True:
            text = log.read_text(encoding="utf-8", errors="replace")
            listeners = {name: (url, int(port)) for name, url, port in _LISTENER.findall(text)}
            if "listening" in listeners and (not self._proxies or self._proxy_labels <= listeners.keys()):
                for name, (url, port) in listeners.items():
                    self._add_origin(port, "127.0.0.1")
                    if name == "listening":
                        self.url = url
                    else:
                        self.proxy_urls[name] = url
                return
            if self._proc.poll() is not None or time.monotonic() >= deadline:
                raise AssertionError(f"isolated mpworkspace did not start (exit={self._proc.poll()}):\n{text[-4000:]}")
            time.sleep(0.05)

    def _upstream_args(self, upstream: str) -> list[str]:
        messages = upstream + "/v1/messages"
        # Real optional surfaces stay enabled; never send their traffic to host services.
        settings = {
            "control-panel": {"gateway": {"admin_url": upstream, "bifrost_url": upstream,
                                          "docker_bin": "/usr/bin/false"},
                              "web_bridges": {"gw_url": upstream, "a2a_url": upstream, "login_timeout_s": 30},
                              "alerts": {"interval_s": 5, "probe_timeout_s": 2},
                              "claude": {"claude_bin": "/usr/bin/false", "health_argv": ["/usr/bin/false"]}},
            "documents": {"translate_url": messages, "icloud_hook_roots": [],
                          "paste_helper": "/usr/bin/false"},
            "explainer": {"concept_classifier_url": messages, "claude_bin": "/usr/bin/false"},
            "notifications": {"subject": "mailto:workspace@example.invalid", "summary": {"url": messages},
                              "desktop": {"enabled": False}},
            "voice": {"speech": {"base_url": upstream}, "gateway": {"url": messages},
                      "realtime": {"url": upstream.replace("http://", "ws://", 1)}},
        }
        args = []
        sections = {bundle: settings[bundle] for bundle in self.enable if bundle in settings}
        if "control-panel" in sections:
            sections["control-panel"]["hosts"] = {"mux_dir": str(self._socket_root / "ssh")}
        if sections:
            path = self.root / "bundle-settings.json"
            path.write_text(json.dumps(sections), encoding="utf-8")
            args += ["--bundle-settings", str(path)]
        if self._proxies:
            from mpworkspace.proxy import default_subport_specs

            args.append("--enable-proxies")
            self._proxy_labels = {f"proxy-{spec.name}" for spec in default_subport_specs()}
            for spec in default_subport_specs():
                args += ["--subport-upstream", f"{spec.name}={upstream}"]
        return args

    def _stop_workspace(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
                raise AssertionError("mpworkspace did not shut down after SIGTERM") from None

    def _find_owned(self) -> dict[int, str]:
        snapshot = _processes()
        owned = {pid for pid, (_, _, _, start, cmd) in snapshot.items()
                 if pid != os.getpid() and (self._owned.get(pid) == start
                                           or any(marker in cmd for marker in self._markers))}
        group = self._proc.pid if self._proc is not None and self._proc.returncode is None else None
        while True:
            descendants = {pid for pid, (parent, pgid, _, _, _) in snapshot.items()
                           if parent in owned or pgid == group}
            if descendants <= owned:
                break
            owned.update(descendants)
        self._owned = {pid: snapshot[pid][3] for pid in owned}
        return {pid: snapshot[pid][4] for pid in owned if not snapshot[pid][2].startswith("Z")}

    def _verify_processes(self) -> None:
        deadline = time.monotonic() + 5
        while leftovers := self._find_owned():
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if leftovers:
            # Only PIDs recognized by this run's isolated paths or owned ancestry.
            for pid in self._find_owned().keys() & leftovers.keys():
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            deadline = time.monotonic() + 3
            while (remaining := self._find_owned()) and time.monotonic() < deadline:
                time.sleep(0.05)
            raise AssertionError(f"owned PIDs survived normal teardown: {sorted(leftovers)}; "
                                 f"still present after SIGKILL: {sorted(remaining)}")

    def _edge_context(self, viewport: tuple[int, int], *, mobile: bool = False,
                      has_touch: bool = False, profile: Path | None = None,
                      device_scale_factor: float | None = None) -> BrowserContext:
        if self._pw is None:
            from playwright.sync_api import sync_playwright

            before = _processes()
            self._pw = sync_playwright().start()
            self._resources.callback(self._cleanup, self._pw.stop)
            # Playwright owns its local Node driver's lifecycle, but verify it also exited.
            self._owned.update({pid: start for pid, (parent, _, _, start, command) in _processes().items()
                                if pid not in before and parent == os.getpid() and command.endswith(" run-driver")})
        if profile is None:
            self._profiles += 1
            profile = self.root / f"profile-{self._profiles}"
        temp = profile / ".tmp"
        temp.mkdir(parents=True, exist_ok=True)
        # Chromium reads only the last --disable-features flag. Preserve the installed
        # Playwright version's defaults while disabling macOS's temporary signed app clone.
        launcher = profile / "launch-edge"
        launcher.write_text(
            r'''#!/bin/bash
features=MacAppCodeSignClone
args=()
for arg in "$@"; do
  case "$arg" in
    --disable-features=*) features="$features,${arg#*=}" ;;
    *) args+=("$arg") ;;
  esac
done
''' + f'exec {shlex.quote(str(_EDGE))} "--disable-features=$features" "${{args[@]}}"\n', encoding="utf-8")
        launcher.chmod(0o700)
        extra_ctx: dict[str, object] = {}
        if device_scale_factor is not None:
            extra_ctx["device_scale_factor"] = device_scale_factor
        ctx = self._pw.chromium.launch_persistent_context(
            str(profile), executable_path=str(launcher), headless=True, timeout=15000,
            viewport={"width": viewport[0], "height": viewport[1]}, is_mobile=mobile, has_touch=has_touch,
            env={**self._env, "TMPDIR": str(temp), "MAC_CHROMIUM_TMPDIR": str(temp)},
            args=["--mute-audio", "--no-first-run", "--disable-default-apps", "--disable-sync",
                  "--disable-crash-reporter", "--no-proxy-server",
                  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1"],
            service_workers="block",
            **extra_ctx,
        )
        self._resources.callback(self._cleanup, ctx.close)
        ctx.set_default_timeout(6000)
        ctx.add_init_script(_INIT)
        ctx.route("**/*", self._route)
        ctx.route_web_socket(lambda url: not self._allowed_url(url, schemes=("ws", "wss")),
                             lambda ws: ws.close(code=1008, reason="outside the isolated test origins"))
        ctx.on("response", self._response)

        def collect_errors(page: Page) -> None:
            page.on("pageerror", lambda error: self.page_errors.append(str(error)))

        ctx.on("page", collect_errors)
        for page in ctx.pages:
            collect_errors(page)
        return ctx

    def _allowed_url(self, url: str, *, schemes: tuple[str, ...]) -> bool:
        parts = urlsplit(url)
        return parts.scheme in schemes and (parts.hostname, parts.port) in self._origins

    def _route(self, route: Route) -> None:
        url = route.request.url
        if self._allowed_url(url, schemes=("http", "https")):
            route.continue_()
        else:
            self.blocked_urls.append(url)
            route.abort("blockedbyclient")

    def _response(self, response: Response) -> None:
        event = (response.request.method, urlsplit(response.url).path, response.status)
        if response.status >= 500 and event not in self._allowed_http:
            self.http_errors.append(event)

    def allow_http(self, method: str, path: str, status: int) -> None:
        """Declare an intentionally induced failure before the browser requests it."""
        self._allowed_http.add((method.upper(), path, status))

    def _page(self, page: Page, path: str | None) -> Page:
        if path is not None:
            if not path.startswith("/") or path.startswith("//"):
                raise ValueError("page path must be relative to the workspace origin")
            page.goto(self.url + path, wait_until="domcontentloaded", timeout=15000)
        return page

    def open_page(self, viewport: tuple[int, int] = (1440, 900), *, path: str | None = "/") -> Page:
        """Open a desktop tab in the shared primary profile; None starts at about:blank."""
        if self._primary is None:
            self._primary = self._edge_context(viewport, profile=self.root / "desktop-profile")
            page = self._primary.pages[0]
        else:
            page = self._primary.new_page()
            page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
        return self._page(page, path)

    def restart_page(self, viewport: tuple[int, int] = (1440, 900), *, path: str | None = "/") -> Page:
        """Restart the primary Edge process, preserving only its isolated profile on disk."""
        if self._primary is None:
            raise RuntimeError("restart_page requires an open primary profile")
        self._primary.close()
        self._primary = None
        return self.open_page(viewport, path=path)

    def open_mobile_page(self, viewport: tuple[int, int] = (393, 852), *, has_touch: bool = True,
                         path: str | None = "/") -> Page:
        """Open a distinct persistent mobile device profile."""
        return self._page(self._edge_context(viewport, mobile=True, has_touch=has_touch).pages[0], path)

    def open_second_device(self, viewport: tuple[int, int] = (1440, 900), *, path: str | None = "/",
                           device_scale_factor: float | None = None) -> Page:
        """Open a desktop profile with independent cookies and local storage."""
        return self._page(self._edge_context(viewport, device_scale_factor=device_scale_factor).pages[0], path)

    @staticmethod
    def frames(page: Page) -> list[dict[str, str]]:
        """Snapshot the current document's WebSocket text frames without intercepting traffic."""
        return page.evaluate("() => window.__edgeFrames || []")

    def write_document(self, name: str, text: str = "Workspace fixture") -> Path:
        """Create a small PDF, Markdown, HTML, notebook, or TeX document in the isolated docs root."""
        path = self.docs / name
        if path.name != name or path.is_symlink():
            raise ValueError("fixture name must name a plain file in the docs root")
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            path.write_bytes(_pdf(text))
            return path
        if suffix == ".md":
            body = f"# {text}\n\nInline math: $E = mc^2$.\n"
        elif suffix in {".html", ".htm"}:
            body = f"<!doctype html><meta charset=utf-8><title>Fixture</title><p>{escape(text)}</p>\n"
        elif suffix == ".ipynb":
            body = json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {},
                               "cells": [{"id": "fixture", "metadata": {}, "cell_type": "markdown",
                                          "source": [text]}]})
        elif suffix == ".tex":
            body = "\\documentclass{article}\n\\begin{document}\n" + text + "\n\\end{document}\n"
        else:
            raise ValueError(f"unsupported fixture document format: {suffix}")
        path.write_text(body, encoding="utf-8")
        return path
