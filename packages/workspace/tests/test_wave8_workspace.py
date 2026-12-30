"""Wave 8 workspace parity: real server process, tmux/claude-select wiring, auth entrances, systerm panel,
streamed uploads, Range/ETag, serve map, background loops, PWA static and bundle settings."""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Sequence
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from tornado import web
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.cache import ArtifactCache, WorkPool
from mpcore.fs import PassiveStat
from mpcore.process import ProcessResult
from mpworkspace import __main__ as main_mod
from mpworkspace import tmux_ops as tmux_ops_mod
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.auth import (
    SessionAuth,
    encode_password_record,
    load_or_create_cookie_secret,
    read_password_file,
    verify_password_record,
)
from mpworkspace.background import (
    BackgroundJob,
    BackgroundLoops,
    assert_tmux_bell_url,
    core_background_jobs,
    verify_tmux_bell_hooks,
    sweep_derivative_caches,
)
from mpworkspace.config import WorkspaceConfig
from mpworkspace.files import parse_byte_range
from mpworkspace.handler_base import BaseHandler
from mpworkspace.pty_bridge import PersistentPtySession, PtyTerminalService
from mpworkspace.proxy import default_subport_specs
from mpworkspace.serve_map import apply_serve_map, compute_serve_map
from mpworkspace.site_routes import sanitize_exit_report
from mpworkspace.terminal import TerminalService
from mpworkspace.tmux_ops import (
    USER971_SEQ,
    NativeSelectionBridge,
    TmuxWorkspaceOps,
    mangle_project_dir,
    verify_panel_envelope,
)

_PLATFORM = Path(__file__).resolve().parents[3]
_TIMEOUT = 10.0
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_TMUX = "/opt/homebrew/bin/tmux" if Path("/opt/homebrew/bin/tmux").exists() else "tmux"
_UUID = "12345678-1234-1234-1234-123456789abc"


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    paths = [str(_PLATFORM / "packages" / "core" / "src"), str(_PLATFORM / "packages" / "workspace" / "src")]
    env["PYTHONPATH"] = os.pathsep.join(paths + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    env.pop("TMUX", None)
    env.update(extra or {})
    return env


def _proc_ok(argv, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b"") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=returncode, stdout=stdout, stderr=stderr,
                         timed_out=False, duration_ms=0.0)


def legacy_sign(key: bytes, action: str, pid: int, ts: str | None = None) -> tuple[bytes, dict[str, str]]:
    """Sign exactly as legacy claude-select's web_panel does (sorted compact JSON, ts + LF + body)."""
    body = json.dumps({"action": action, "client_pid": int(pid)}, sort_keys=True, separators=(",", ":")).encode()
    stamp = ts if ts is not None else str(int(time.time()))
    sig = hmac.new(key, stamp.encode("ascii") + b"\n" + body, hashlib.sha256).hexdigest()
    return body, {"Content-Type": "application/json", "X-Systerm-Panel-Ts": stamp, "X-Systerm-Panel-Sig": sig}


@contextmanager
def _server(args: list[str], *, env: dict[str, str] | None = None):
    proc = subprocess.Popen([sys.executable, "-m", "mpworkspace", *args], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=_env(env))
    urls: dict[str, str] = {}
    try:
        assert proc.stdout is not None
        while not {"listening", "serve-entrance"} <= urls.keys():
            line = proc.stdout.readline()
            if not line:
                err = proc.stderr.read() if proc.stderr else ""
                raise AssertionError(f"server exited early: {err}")
            label, _, url = line.strip().partition(" ")
            urls[label] = url
        yield proc, urls
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=_TIMEOUT)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def _base_args(tmp: Path, *extra: str) -> list[str]:
    return ["--docs-root", str(tmp / "docs"), "--state-dir", str(tmp / "state"), "--cache-dir", str(tmp / "cache"),
            "--port", "0", "--sessions-root", str(tmp / "projects"), *extra]


async def _fetch(url: str, *, method: str = "GET", body: bytes | None = None, headers: dict | None = None,
                 follow: bool = False):
    client = AsyncHTTPClient(force_instance=True)
    try:
        return await client.fetch(HTTPRequest(url, method=method, body=body, headers=headers or {},
                                              follow_redirects=follow, request_timeout=_TIMEOUT), raise_error=False)
    finally:
        client.close()


async def _read_frames(sock, predicate, *, timeout: float = _TIMEOUT) -> list:
    frames: list = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = await asyncio.wait_for(sock.read_message(), max(0.05, deadline - time.monotonic()))
        if msg is None:
            break
        frames.append(json.loads(msg))
        if predicate(frames):
            return frames
    raise AssertionError(f"predicate never satisfied; frames={frames!r}")


async def _close_ws(sock) -> None:
    """Close a client WebSocket and wait for the close handshake so no socket is left to the GC."""
    sock.close()
    deadline = time.monotonic() + _TIMEOUT
    while time.monotonic() < deadline:
        if await asyncio.wait_for(sock.read_message(), _TIMEOUT) is None:
            return


def _tmux(socket: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([_TMUX, "-L", socket, *args], capture_output=True, text=True, timeout=10)


def _write_fake_claude_select(path: Path) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        "# Test double for the claude-select launcher: record env, then attach like the real one.\n"
        'role="${1:-main}"\n'
        'env | grep -E "^(CLAUDE_SELECT_|TMUX_CLIENT_FEATURES=|COLORTERM=|TERM=)" | sort > "$FAKE_LOG_DIR/env-$role"\n'
        f'T="{_TMUX}"\n'
        'if [ "$role" = "--shell" ]; then\n'
        '  "$T" -L "$CLAUDE_SELECT_TMUX_SOCK" -f /dev/null has-session -t =shell 2>/dev/null || '
        '"$T" -L "$CLAUDE_SELECT_TMUX_SOCK" -f /dev/null new-session -d -s shell /bin/sh\n'
        '  exec "$T" -L "$CLAUDE_SELECT_TMUX_SOCK" attach-session -t =shell\n'
        "fi\n"
        'exec "$T" -L "$CLAUDE_SELECT_TMUX_SOCK" -f /dev/null new-session -A -D -s code /bin/sh\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _clients(socket: str) -> dict[str, int]:
    out = _tmux(socket, "list-clients", "-F", "#{session_name} #{client_pid}").stdout
    return {line.split()[0]: int(line.split()[1]) for line in out.splitlines() if len(line.split()) == 2}


def test_real_process_attaches_claude_select_and_shell_and_delivers_signed_panel(tmp_path: Path) -> None:
    """python -m mpworkspace --use-tmux: /ws runs claude-select (code), /ws/sys runs claude-select --shell."""
    real = tmp_path.resolve()
    socket = f"mp-test-{secrets.token_hex(4)}"
    logs = real / "logs"
    logs.mkdir()
    fake = _write_fake_claude_select(real / "claude-select")
    args = _base_args(real, "--use-tmux", "--tmux-socket", socket, "--claude-select", str(fake))
    try:
        with _server(args, env={"FAKE_LOG_DIR": str(logs)}) as (proc, urls):
            base = urls["listening"]
            port = int(base.rsplit(":", 1)[1])
            ws_base = base.replace("http://", "ws://")
            origin = {"Origin": base}

            async def run() -> None:
                main = await websocket_connect(HTTPRequest(ws_base + "/ws", headers=origin, connect_timeout=_TIMEOUT))
                frames = await _read_frames(main, lambda f: bool(f))
                assert frames[0] == ["setup", {}]
                deadline = time.monotonic() + _TIMEOUT
                while "code" not in _clients(socket) and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                code_pid = _clients(socket)["code"]
                await main.write_message(json.dumps(["stdin", "echo WS-MARKER-$((40+2))\r"]))
                await _read_frames(main, lambda f: any(x[0] == "stdout" and "WS-MARKER-42" in x[1] for x in f))

                sys_sock = await websocket_connect(HTTPRequest(ws_base + "/ws/sys", headers=origin,
                                                               connect_timeout=_TIMEOUT))
                assert (await _read_frames(sys_sock, lambda f: bool(f)))[0] == ["setup", {}]
                deadline = time.monotonic() + _TIMEOUT
                while "shell" not in _clients(socket) and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                shell_pid = _clients(socket)["shell"]
                assert shell_pid != code_pid

                main_env = (logs / "env-main").read_text().splitlines()
                key_path = real / "state" / "systerm-panel.key"
                assert "CLAUDE_SELECT_CLIENT_ROLE=web-main" in main_env
                assert f"CLAUDE_SELECT_WEB_URL=http://127.0.0.1:{port}" in main_env
                assert f"CLAUDE_SELECT_WEB_KEY={key_path}" in main_env
                assert f"CLAUDE_SELECT_TMUX_SOCK={socket}" in main_env
                assert "TERM=xterm" in main_env
                assert "TMUX_CLIENT_FEATURES=hyperlinks,sync,RGB" in main_env
                assert not any(line.startswith("CLAUDE_SELECT_NATIVE_SELECTION=") for line in main_env)
                sys_env = (logs / "env---shell").read_text().splitlines()
                assert "CLAUDE_SELECT_CLIENT_ROLE=web-split" in sys_env
                assert "CLAUDE_SELECT_NATIVE_SELECTION=1" in sys_env
                assert "TERM=xterm-256color" in sys_env
                assert "COLORTERM=truecolor" in sys_env

                # Systerm panel: signed exactly like legacy claude-select, key created 0600 by the server.
                assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
                key = key_path.read_text(encoding="ascii").strip().encode("ascii")
                assert len(key) == 64
                body, headers = legacy_sign(key, "toggle", code_pid)
                reply = await _fetch(base + "/api/systerm/panel", method="POST", body=body, headers=headers)
                assert (reply.code, json.loads(reply.body)) == (200, {"ok": True, "delivered": 1})
                panel = await _read_frames(main, lambda f: any(x[0] == "panel" for x in f))
                assert [x for x in panel if x[0] == "panel"][0][:2] == ["panel", "toggle"]
                replay = await _fetch(base + "/api/systerm/panel", method="POST", body=body, headers=headers)
                assert (replay.code, json.loads(replay.body)["error"]) == (403, "replayed")
                body, headers = legacy_sign(key, "open", shell_pid)
                split = await _fetch(base + "/api/systerm/panel", method="POST", body=body, headers=headers)
                assert (split.code, json.loads(split.body)["error"]) == (400, "split_can_only_close")
                body, headers = legacy_sign(key, "close", shell_pid)
                closed = await _fetch(base + "/api/systerm/panel", method="POST", body=body, headers=headers)
                assert json.loads(closed.body) == {"ok": True, "delivered": 1}
                body, headers = legacy_sign(key, "open", os.getpid())
                stranger = await _fetch(base + "/api/systerm/panel", method="POST", body=body, headers=headers)
                assert (stranger.code, json.loads(stranger.body)["error"]) == (404, "not_this_page")
                body, headers = legacy_sign(b"x" * 64, "open", code_pid)
                forged = await _fetch(base + "/api/systerm/panel", method="POST", body=body, headers=headers)
                assert (forged.code, json.loads(forged.body)["error"]) == (403, "signature_invalid")
                body, headers = legacy_sign(key, "open", code_pid, ts=str(int(time.time()) - 120))
                stale = await _fetch(base + "/api/systerm/panel", method="POST", body=body, headers=headers)
                assert json.loads(stale.body)["error"] == "signature_invalid"
                body, headers = legacy_sign(key, "open", code_pid)
                browser = await _fetch(base + "/api/systerm/panel", method="POST", body=body,
                                       headers={**headers, "X-Forwarded-For": "100.64.0.9"})
                assert (browser.code, json.loads(browser.body)["error"]) == (403, "host_gate_closed")
                body, headers = legacy_sign(key, "open", code_pid)
                via_serve_unauthed = await _fetch(urls["serve-entrance"] + "/api/systerm/panel", method="POST", body=body,
                                                  headers={**headers, "Tailscale-User-Login": "user@example.invalid"})
                assert via_serve_unauthed.code == 401
                serve_auth_cookie = SessionAuth(
                    WorkspaceConfig(
                        docs_root=real / "docs",
                        state_dir=real / "state",
                        cache_dir=real / "cache",
                        cookie_secret=(real / "state" / "cookie-secret").read_text(encoding="ascii").strip(),
                    )
                ).issue_cookie_value()
                body, headers = legacy_sign(key, "open", code_pid)
                via_serve = await _fetch(urls["serve-entrance"] + "/api/systerm/panel", method="POST", body=body,
                                         headers={**headers, "Tailscale-User-Login": "user@example.invalid",
                                                  "Cookie": f"workspace_user={serve_auth_cookie}"})
                assert (via_serve.code, json.loads(via_serve.body)["error"]) == (403, "host_gate_closed")

                windows = await _fetch(base + "/api/tmux/windows")
                assert json.loads(windows.body)["ok"] is True
                assert json.loads(windows.body)["ws"][0]["i"] == 0
                assert _tmux(socket, "set-option", "-w", "-t", "code:", "@sid", _UUID).returncode == 0
                for _ in range(2):  # A cold lookup and a cached client PID both use the pane's window option.
                    math = await _fetch(base + "/api/term/math", method="POST", body=b"{}",
                                        headers={**_FETCH, "Content-Type": "application/json"})
                    assert math.code == 200 and json.loads(math.body)["sid"] == _UUID
                deadline = time.monotonic() + _TIMEOUT
                bell = ""
                while time.monotonic() < deadline:
                    bell = _tmux(socket, "show-options", "-gqv", "@mp_bell_url").stdout.strip()
                    if bell:
                        break
                    await asyncio.sleep(0.1)
                assert bell == f"http://127.0.0.1:{port}/api/push/bell"
                await _close_ws(main)
                await _close_ws(sys_sock)

            asyncio.run(run())
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=_TIMEOUT) == 0
        # A restart closes only the PTY clients; tmux sessions survive for the next server.
        assert _tmux(socket, "has-session", "-t", "=code").returncode == 0
        assert _tmux(socket, "has-session", "-t", "=shell").returncode == 0
    finally:
        _tmux(socket, "kill-server")


def test_auth_password_loopback_serve_identity_and_persistent_cookie_secret(tmp_path: Path) -> None:
    real = tmp_path.resolve()
    (real / "state").mkdir(parents=True)
    pw_file = real / "state" / "password"
    done = subprocess.run([sys.executable, "-m", "mpworkspace", "passwd", "--password-file", str(pw_file),
                           "--password-stdin"], input="hunter2-correct\n", capture_output=True, text=True,
                          env=_env(), timeout=_TIMEOUT)
    assert done.returncode == 0, done.stderr
    assert "hunter2" not in done.stdout + done.stderr
    assert stat.S_IMODE(pw_file.stat().st_mode) == 0o600
    assert read_password_file(pw_file).startswith("scrypt:")

    missing = subprocess.run([sys.executable, "-m", "mpworkspace", *_base_args(real, "--no-pty", "--password-file",
                              str(real / "absent"))], capture_output=True, text=True, env=_env(), timeout=_TIMEOUT)
    assert missing.returncode == 1 and "refusing to start" in missing.stderr

    strict = _base_args(real, "--no-pty", "--no-background", "--password-file", str(pw_file), "--require-password")
    with _server(strict) as (_, urls):
        base, serve = urls["listening"], urls["serve-entrance"]

        async def strict_checks() -> str:
            anon = await _fetch(base + "/api/version")
            assert anon.code == 401 and anon.headers["WWW-Authenticate"] == 'Basic realm="Workspace"'
            nav = await _fetch(base + "/", headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none"})
            assert nav.code == 302 and nav.headers["Location"] == "/login?next=%2F"
            form = {"Content-Type": "application/x-www-form-urlencoded", **_FETCH}
            started = time.monotonic()
            wrong = await _fetch(base + "/login", method="POST", headers=form,
                                 body=urlencode({"password": "nope", "next": "/x"}).encode())
            assert wrong.code == 401 and time.monotonic() - started >= 0.9
            good = await _fetch(base + "/login", method="POST", headers=form,
                                body=urlencode({"password": "hunter2-correct", "next": "/x"}).encode())
            assert good.code == 302 and good.headers["Location"] == "/x"
            cookie = good.headers["Set-Cookie"].split(";", 1)[0]
            assert cookie.startswith("workspace_user=")
            assert (await _fetch(base + "/api/version", headers={"Cookie": cookie})).code == 200
            basic = {"Authorization": "Basic " + __import__("base64").b64encode(b"workspace:hunter2-correct").decode()}
            via_basic = await _fetch(base + "/api/version", headers=basic)
            assert via_basic.code == 200 and "workspace_user=" in via_basic.headers.get("Set-Cookie", "")
            # Serve entrance: missing stamp is refused, AND Tailscale-User-Login alone never bypasses password!
            # Also serve entrance MUST NOT emit WWW-Authenticate: Basic (which traps browsers in a Basic dialog loop).
            serve_unstamped = await _fetch(serve + "/api/version")
            assert serve_unstamped.code == 401 and "WWW-Authenticate" not in serve_unstamped.headers
            stamped_anon = await _fetch(serve + "/api/version", headers={"Tailscale-User-Login": "user@example.invalid"})
            assert stamped_anon.code == 401 and "WWW-Authenticate" not in stamped_anon.headers
            stamped_nav = await _fetch(serve + "/", headers={
                "Tailscale-User-Login": "user@example.invalid",
                "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
            })
            assert stamped_nav.code == 302 and stamped_nav.headers["Location"] == "/login?next=%2F"
            # Signing in via /login on serve entrance issues a Secure remembered session cookie.
            serve_login = await _fetch(serve + "/login", method="POST",
                                       headers={**form, "Tailscale-User-Login": "user@example.invalid"},
                                       body=urlencode({"password": "hunter2-correct", "next": "/"}).encode())
            assert serve_login.code == 302 and serve_login.headers["Location"] == "/"
            serve_set_cookie = serve_login.headers["Set-Cookie"]
            assert "workspace_user=" in serve_set_cookie and "Secure" in serve_set_cookie and "HttpOnly" in serve_set_cookie
            serve_cookie = serve_set_cookie.split(";", 1)[0]
            stamped_authed = await _fetch(serve + "/api/version", headers={
                "Tailscale-User-Login": "user@example.invalid", "Cookie": serve_cookie,
            })
            assert stamped_authed.code == 200
            # Main HTML landing page carries baseline framing/object/base-uri CSP headers.
            shell = await _fetch(serve + "/", headers={
                "Tailscale-User-Login": "user@example.invalid", "Cookie": serve_cookie,
                "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin",
            })
            assert shell.code == 200 and shell.headers.get("X-Frame-Options") == "SAMEORIGIN"
            assert "base-uri 'none'" in shell.headers.get("Content-Security-Policy", "")
            # Cross-site GET /logout must be refused (403) so external pages cannot force sign-out.
            cross_logout = await _fetch(serve + "/logout", headers={
                "Tailscale-User-Login": "user@example.invalid", "Cookie": serve_cookie,
                "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
            })
            assert cross_logout.code == 403
            # Even with a valid cookie, an unstamped serve entrance request is still refused.
            assert (await _fetch(serve + "/api/version", headers={"Cookie": serve_cookie})).code == 401
            # Manual logout clears the remembered cookie; without it, serve entrance requires login again.
            serve_logout = await _fetch(serve + "/logout", headers={
                "Tailscale-User-Login": "user@example.invalid", "Cookie": serve_cookie, **_FETCH,
            })
            logout_cookies = serve_logout.headers.get_list("Set-Cookie")
            assert serve_logout.code == 302 and any(
                c.startswith("workspace_user=") and ("Max-Age=0" in c or "1970" in c or 'workspace_user="";' in c or "workspace_user=;" in c)
                for c in logout_cookies
            ), logout_cookies
            assert (await _fetch(serve + "/api/version", headers={"Tailscale-User-Login": "user@example.invalid"})).code == 401
            # The forged stamp on the main listener grants nothing.
            forged = await _fetch(base + "/api/version", headers={"Tailscale-User-Login": "user@example.invalid"})
            assert forged.code == 401
            return cookie

        cookie = asyncio.run(strict_checks())
    secret_file = real / "state" / "cookie-secret"
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    with _server(strict) as (_, urls):
        restarted = asyncio.run(_fetch(urls["listening"] + "/api/version", headers={"Cookie": cookie}))
        assert restarted.code == 200, "cookie secret must survive a restart"

    relaxed = _base_args(real, "--no-pty", "--no-background", "--password-file", str(pw_file))
    with _server(relaxed) as (_, urls):
        async def relaxed_checks() -> None:
            assert (await _fetch(urls["listening"] + "/api/version")).code == 200
            signed_out = await _fetch(urls["listening"] + "/api/version", headers={"Cookie": "workspace_signedout=1"})
            assert signed_out.code == 401 and "WWW-Authenticate" not in signed_out.headers
            serve_anon = await _fetch(urls["serve-entrance"] + "/api/version")
            assert serve_anon.code == 401 and "WWW-Authenticate" not in serve_anon.headers
            logout = await _fetch(urls["listening"] + "/logout", headers=_FETCH)
            assert logout.code == 302 and "workspace_signedout=1" in logout.headers.get_list("Set-Cookie")[-1]

        asyncio.run(relaxed_checks())


def test_password_records_and_cookie_secret_store(tmp_path: Path) -> None:
    record = encode_password_record("s3cret")
    assert verify_password_record(record, "s3cret") and not verify_password_record(record, "S3cret")
    assert not verify_password_record(record, "x" * 2048)
    argon2 = pytest.importorskip("argon2")
    legacy = "argon2:" + argon2.PasswordHasher(time_cost=1, memory_cost=1024).hash("legacy-pass")
    assert verify_password_record(legacy, "legacy-pass") and not verify_password_record(legacy, "other")
    # Pre-existing legacy non-world-writable password files load cleanly and tighten to 0600.
    legacy_mode = tmp_path / "legacy_mode"
    legacy_mode.write_text(record + "\n")
    legacy_mode.chmod(0o644)
    assert read_password_file(legacy_mode) == record
    assert (legacy_mode.stat().st_mode & 0o777) == 0o600
    # World-writable credential files still fail closed.
    world_writable = tmp_path / "world_writable"
    world_writable.write_text(record + "\n")
    world_writable.chmod(0o666)
    with pytest.raises(PermissionError):
        read_password_file(world_writable)
    first = load_or_create_cookie_secret(tmp_path / "secret")
    assert len(first) >= 32 and load_or_create_cookie_secret(tmp_path / "secret") == first
    config = WorkspaceConfig(docs_root=tmp_path, state_dir=tmp_path, cache_dir=tmp_path, cookie_secret=first)
    value = SessionAuth(config).issue_cookie_value()
    assert SessionAuth(config).verify_cookie_value(value)
    other = config.model_copy(update={"cookie_secret": "y" * 64})
    assert not SessionAuth(other).verify_cookie_value(value)


def _make_config(tmp_path: Path, **kwargs) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    return WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                           allowed_origins={"http://127.0.0.1:1"}, tmux_socket=f"mp-test-{tmp_path.name[:8]}",
                           **kwargs)


class _Serve:
    def __init__(self, app: web.Application) -> None:
        self.app = app

    async def __aenter__(self):
        self.sockets = bind_sockets(0, address="127.0.0.1")
        self.server = HTTPServer(self.app, max_body_size=2 * 1024**3 + 1024**2, max_buffer_size=64 * 1024**2)
        self.server.add_sockets(self.sockets)
        return f"http://127.0.0.1:{self.sockets[0].getsockname()[1]}"

    async def __aexit__(self, *exc) -> None:
        self.server.stop()
        await asyncio.wait_for(self.server.close_all_connections(), _TIMEOUT)
        close_workspace_app(self.app)


def test_handler_work_timeout_preserves_caller_deadline() -> None:
    class Pool:
        async def submit(self, operation, *args, timeout):
            assert timeout == 180.0
            return operation(*args)

    handler = SimpleNamespace(settings={"workspace_pool": Pool()})
    assert asyncio.run(BaseHandler._run(handler, str, 7, timeout=180)) == "7"
    for invalid in (True, 0, -1, float("inf"), float("nan")):
        with pytest.raises(web.HTTPError) as rejected:
            asyncio.run(BaseHandler._run(handler, str, 7, timeout=invalid))
        assert rejected.value.status_code == 400


class _BufferingUpload(BaseHandler):
    """Negative control: buffers the whole body in memory (the defect the streaming route avoids)."""

    _body_limit = 200 * 1024**2

    async def post(self) -> None:
        self.write({"bytes": len(bytes(self._body))})


async def _curl_upload(url: str, source: Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/curl", "-sS", "--noproxy", "*", "-X", "POST", "-H", "Sec-Fetch-Site: same-origin",
        "-H", "Content-Type: application/octet-stream", "--data-binary", f"@{source}", url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), 120)
    assert proc.returncode == 0, err
    return json.loads(out)


def test_100mb_upload_streams_to_disk_and_range_etag_autorename(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    source = tmp_path / "payload.bin"
    block = os.urandom(1024 * 1024)
    with open(source, "wb") as handle:
        for _ in range(100):
            handle.write(block)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    app = create_workspace_app(config)
    app.add_handlers(r".*", [(r"/test/buffered", _BufferingUpload)])

    async def run() -> None:
        async with _Serve(app) as base:
            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                receipt = await _curl_upload(base + "/api/upload?" + urlencode({"path": "", "name": "big.bin"}), source)
                streamed_peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.reset_peak()
                buffered = await _curl_upload(base + "/test/buffered", source)
                buffered_peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert receipt == {"ok": True, "name": "big.bin", "rel": "big.bin", "bytes": 100 * 1024**2,
                               "renamed": False}
            assert buffered["bytes"] == 100 * 1024**2
            assert streamed_peak < 32 * 1024**2, streamed_peak
            assert buffered_peak > 100 * 1024**2, "negative control: the instrument must see buffering"
            on_disk = config.docs_root / "big.bin"
            assert hashlib.sha256(on_disk.read_bytes()).hexdigest() == digest
            assert not [p for p in config.docs_root.iterdir() if ".part-" in p.name]

            small = tmp_path / "small.pdf"
            small.write_bytes(b"0123456789abcdefghij")
            second = await _curl_upload(base + "/api/upload?" + urlencode({"path": "", "name": "big.bin"}), small)
            assert second["name"] == "big (2).bin" and second["renamed"] is True
            third = await _curl_upload(base + "/api/upload?" + urlencode({"path": "", "name": "big.bin"}), small)
            assert third["name"] == "big (3).bin"
            assert hashlib.sha256(on_disk.read_bytes()).hexdigest() == digest, "never overwrite"

            await _curl_upload(base + "/api/upload?" + urlencode({"path": "", "name": "doc.pdf"}), small)
            url = base + "/api/file?path=doc.pdf"
            full = await _fetch(url)
            info = (config.docs_root / "doc.pdf").stat()
            etag = f'"{info.st_mtime_ns}-{info.st_size}"'
            assert full.code == 200 and full.headers["ETag"] == etag
            assert full.headers["Content-Type"] == "application/pdf"
            assert full.headers["Content-Disposition"] == "inline"
            assert full.headers["Accept-Ranges"] == "bytes"
            assert full.headers["X-Doc-Ver"] == f"{info.st_mtime_ns}-{info.st_size}"
            for header, expected, content_range in (("bytes=0-9", b"0123456789", "bytes 0-9/20"),
                                                    ("bytes=10-", b"abcdefghij", "bytes 10-19/20"),
                                                    ("bytes=-5", b"fghij", "bytes 15-19/20")):
                part = await _fetch(url, headers={"Range": header})
                assert (part.code, part.body, part.headers["Content-Range"]) == (206, expected, content_range)
            bad = await _fetch(url, headers={"Range": "bytes=50-60"})
            assert bad.code == 416 and bad.headers["Content-Range"] == "bytes */20"
            multi = await _fetch(url, headers={"Range": "bytes=0-1,4-5"})
            assert multi.code == 200 and multi.body == small.read_bytes()
            assert (await _fetch(url, headers={"If-None-Match": etag})).code == 304
            assert (await _fetch(url, headers={"If-None-Match": "W/" + etag})).code == 304
            (config.docs_root / "naïve résumé.bin").write_bytes(b"\x00\x01")
            dl = await _fetch(base + "/api/file?" + urlencode({"path": "naïve résumé.bin", "dl": "1"}))
            assert dl.headers["Content-Disposition"] == (
                "attachment; filename=\"na_ve r_sum_.bin\"; filename*=UTF-8''na%C3%AFve%20r%C3%A9sum%C3%A9.bin")
            (config.docs_root / "pic.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
            svg = await _fetch(base + "/api/file?path=pic.svg")
            assert svg.headers["Content-Security-Policy"].startswith("sandbox; default-src 'none'")
            stat_reply = json.loads((await _fetch(base + "/api/file?path=doc.pdf&stat=1")).body)
            assert stat_reply["ver"] == f"{info.st_mtime_ns}-{info.st_size}"

    asyncio.run(run())


def test_byte_range_parser_negative_controls() -> None:
    assert parse_byte_range("bytes=0-0", 1) == (0, 0)
    assert parse_byte_range("bytes=5-1", 10) == "invalid"
    assert parse_byte_range("bytes=10-", 10) == "invalid"
    assert parse_byte_range("bytes=-0", 10) == "invalid"
    assert parse_byte_range("bytes=0-999", 10) == (0, 9)
    assert parse_byte_range("items=0-1", 10) is None


def test_list_folders_and_unauthenticated_upload(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    docs = config.docs_root
    (docs / "b.txt").write_text("bb")
    (docs / ".hidden").write_text("x")
    (docs / "sub").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (docs / "escape").symlink_to(outside, target_is_directory=True)

    async def run() -> None:
        async with _Serve(create_workspace_app(config)) as base:
            listing = json.loads((await _fetch(base + "/api/list?sort=name")).body)
            assert listing["path"] == "" and [e["name"] for e in listing["entries"]] == ["escape", "sub", "b.txt"]
            assert (await _fetch(base + "/api/list?path=../")).code == 403
            assert json.loads((await _fetch(base + "/api/list?path=b.txt")).body) == {"error": "forbidden"}
            post = {"Content-Type": "application/json", **_FETCH}
            created = await _fetch(base + "/api/folders", method="POST", headers=post,
                                   body=json.dumps({"rel": "sub", "name": "new"}).encode())
            assert (created.code, json.loads(created.body)) == (201, {"ok": True, "rel": "sub/new"})
            for body, status, why in (({"rel": "sub", "name": "new"}, 409, "exists"),
                                      ({"rel": "", "name": "a$b"}, 400, "bad_name"),
                                      ({"rel": "../x", "name": "n"}, 400, "bad_parent"),
                                      ({"rel": "escape", "name": "n"}, 403, "outside_root"),
                                      ({"rel": "", "name": "n", "x": 1}, 400, "bad_params")):
                reply = await _fetch(base + "/api/folders", method="POST", headers=post, body=json.dumps(body).encode())
                assert (reply.code, json.loads(reply.body)) == (status, {"ok": False, "why": why}), body
            cross = await _fetch(base + "/api/folders", method="POST", body=b"{}",
                                 headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"})
            assert cross.code == 403
            assert not (outside / "n").exists()

        strict = config.model_copy(update={"require_password": True, "cookie_secret": "s" * 64})
        async with _Serve(create_workspace_app(strict)) as base:
            denied = await _fetch(base + "/api/upload?path=&name=evil.txt", method="POST", body=b"x" * 4096,
                                  headers=_FETCH)
            assert denied.code == 401
            assert not (docs / "evil.txt").exists()
            assert not [p for p in docs.iterdir() if ".part-" in p.name]

    asyncio.run(run())


def test_serve_map_compute_apply_and_cli(tmp_path: Path) -> None:
    mappings = compute_serve_map(8850, default_subport_specs())
    assert [(m.name, m.public_port, m.local_port) for m in mappings] == [
        ("workspace", 8850, 8853), ("bifrost", 8851, 8854), ("cpa", 8852, 8855), ("code", 8856, 8859),
        ("a2a", 8857, 8860), ("gw", 8858, 8861), ("gwlogin", 8862, 8863)]
    calls: list[list[str]] = []
    results = apply_serve_map(mappings, "/fake/tailscale", runner=lambda argv: (calls.append(list(argv)),
                                                                                _proc_ok(argv))[1])
    assert all(ok for _, ok, _ in results)
    assert calls[0] == ["/fake/tailscale", "serve", "--bg", "--https=8850", "http://127.0.0.1:8853"]
    fake = tmp_path / "tailscale"
    log = tmp_path / "ts.log"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
    fake.chmod(0o755)
    done = subprocess.run([sys.executable, "-m", "mpworkspace", "serve-map", "--port", "8850", "--apply",
                           "--tailscale-bin", str(fake)], capture_output=True, text=True, env=_env(), timeout=_TIMEOUT)
    assert done.returncode == 0, done.stderr
    assert log.read_text().splitlines()[-2:] == [
        "serve --bg --https=8858 http://127.0.0.1:8861", "serve --bg --https=8862 http://127.0.0.1:8863",
    ]
    with pytest.raises(ValueError):
        compute_serve_map(8850, default_subport_specs(), serve_offset=1)  # collides with the bifrost port


def test_background_jobs_caps_isolation_and_bell_url(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    conversions = ArtifactCache(cache, "conversions")
    for index in range(3):
        conversions.publish(f"k{index}", b"x" * 1024)
        time.sleep(0.01)
    evicted = sweep_derivative_caches(cache, artifact_caps=(("conversions", 2048), ("figures", 1)))
    assert evicted == {"conversions": 1}, "absent namespaces are skipped, never created"
    assert conversions.lookup("k0") is None and conversions.lookup("k2") is not None
    assert not (cache / "figures").exists()

    class _JobBundle:
        name = "documents"

        def __init__(self) -> None:
            self.seen = None

        def background_jobs(self, config):
            self.seen = config
            return [BackgroundJob("documents-maintenance", lambda: None, interval_s=60.0)]

    provider = _JobBundle()
    cfg = WorkspaceConfig(docs_root=tmp_path, state_dir=tmp_path, cache_dir=cache)
    jobs = core_background_jobs(config=cfg, bundles=[provider], tmux_socket="mp-test-x",
                                bell_url="http://127.0.0.1:1/api/push/bell")
    assert [job.name for job in jobs] == ["cache-sweeper", "tmux-bell-url", "documents-maintenance"]
    assert provider.seen is cfg

    async def run() -> dict:
        pool = WorkPool()
        logged: list[str] = []
        loops = BackgroundLoops(pool, log=logged.append)
        ran: list[str] = []
        loops.add(BackgroundJob("broken", lambda: 1 / 0))
        loops.add(BackgroundJob("healthy", lambda: ran.append("ok"), interval_s=0.05))
        with pytest.raises(ValueError):
            loops.add(BackgroundJob("healthy", lambda: None))
        loops.start()
        await asyncio.sleep(0.3)
        await loops.stop()
        pool.shutdown()
        assert any("broken failed: ZeroDivisionError" in line for line in logged)
        assert len(ran) >= 2
        return loops.status()

    status = asyncio.run(run())
    assert status["broken"]["failures"] == 1 and status["broken"]["last_error"].startswith("ZeroDivisionError")

    socket = f"mp-test-{secrets.token_hex(4)}"
    with pytest.raises(RuntimeError):
        assert_tmux_bell_url(socket, "http://127.0.0.1:9/api/push/bell", tmux_bin=_TMUX)  # no server yet
    subprocess.run([_TMUX, "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "code", "/bin/sh"],
                   check=True, timeout=10, env=_env())
    try:
        url = "http://127.0.0.1:18850/api/push/bell"
        assert assert_tmux_bell_url(socket, url, tmux_bin=_TMUX) is True
        assert assert_tmux_bell_url(socket, url, tmux_bin=_TMUX) is False
        assert _tmux(socket, "show-options", "-gqv", "@mp_bell_url").stdout.strip() == url
        with pytest.raises(ValueError):
            assert_tmux_bell_url(socket, "http://evil.example.invalid/x", tmux_bin=_TMUX)
    finally:
        _tmux(socket, "kill-server")


class _FakeBundle:
    """Captures the settings a bundle factory receives through WorkspaceConfig.bundle_settings."""

    name = "documents"
    seen: dict = {}

    @classmethod
    def from_workspace_config(cls, config):
        cls.seen = dict(getattr(config, "bundle_settings", {}).get("documents", {}))
        return cls()

    def routes(self, context):
        return []

    def close(self) -> None:
        return None


def test_bundle_settings_reach_factories_and_bad_files_refuse_start(tmp_path: Path, monkeypatch) -> None:
    yaml_file = tmp_path / "bundles.yaml"
    yaml_file.write_text("documents:\n  translate_model: translate\n  limits: {pages: 3}\n", encoding="utf-8")
    args = main_mod.build_arg_parser().parse_args(_base_args(tmp_path, "--no-pty", "--bundle-settings",
                                                             str(yaml_file)))
    config = main_mod.build_config(args)
    assert config.bundle_settings == {"documents": {"translate_model": "translate", "limits": {"pages": 3}}}
    monkeypatch.setitem(main_mod._BUNDLE_FACTORIES, "documents", (__name__, "_FakeBundle"))
    loaded = main_mod.load_optional_bundles(["documents"], config)
    assert _FakeBundle.seen == {"translate_model": "translate", "limits": {"pages": 3}}
    assert [bundle.name for bundle in loaded] == ["documents"]
    toml_file = tmp_path / "bundles.toml"
    toml_file.write_text('[voice]\nmodel = "x"\n', encoding="utf-8")
    assert main_mod.load_bundle_settings(toml_file) == {"voice": {"model": "x"}}


def test_open_menu_passes_popup_ctx_and_socket_to_claude_select(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cs_bin = bin_dir / "claude-select"
    cs_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cs_bin.chmod(0o755)
    calls: list[list[str]] = []

    def fake_runner(argv: Sequence[str]):
        calls.append(list(argv))
        if "list-clients" in argv:
            return _proc_ok(argv, b"/dev/ttys001\t1234\t/tmp/tmux-test/claude\tcode\t140\t40\t140\t38\t@1\t\n")
        return _proc_ok(argv)

    cfg = WorkspaceConfig(docs_root=tmp_path, state_dir=tmp_path, cache_dir=tmp_path / "c",
                          claude_select=str(cs_bin), use_tmux=True)
    ops = TmuxWorkspaceOps(cfg, None, runner=fake_runner, tmux_enabled=True)

    status, reply = ops.open_menu()
    assert (status, reply["ok"]) == (200, True)
    cmd = calls[-1][-1]
    assert "CLAUDE_SELECT_SOCKET_PATH=/tmp/tmux-test/claude" in cmd
    assert "CS_POPUP_CTX='code|140|40|140|38|@1|'" in cmd
    assert f"{cs_bin} --popup /dev/ttys001" in cmd


def test_open_menu_is_noop_if_web_client_already_shows_launcher(tmp_path: Path, monkeypatch) -> None:
    config = _make_config(tmp_path, use_tmux=True, claude_select=None)
    calls: list[list[str]] = []

    def runner(argv):
        cmd = list(argv)
        calls.append(cmd)
        if cmd[0] == "/bin/ps":
            return _proc_ok(cmd, b"100 1\n1234 1\n5678 100\n")
        assert cmd[3] == "list-clients"
        return _proc_ok(cmd, b"/dev/ttys001\t1234\t/tmp/tmux-test\tcode\t140\t40\t140\t38\t@1\t\n"
                             b"/dev/ttys002\t5678\t/tmp/tmux-test\tcode\t140\t40\t140\t38\t@0\t1\n")

    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=runner)
    monkeypatch.setattr(ops, "_session_pid", lambda channel: 100)
    assert ops.open_menu() == (200, {"ok": True})
    assert len(calls) == 2


def test_client_target_caches_kinship_and_invalidates_on_client_change(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    client_row = {"val": b"500\t%12\n"}

    def fake_runner(argv: Sequence[str]):
        cmd = list(argv)
        calls.append(cmd)
        if cmd and cmd[0] == "/bin/ps":
            return _proc_ok(cmd, b"100 1\n500 100\n600 100\n")
        if "list-clients" in cmd:
            return _proc_ok(cmd, client_row["val"])
        return _proc_ok(cmd)

    cfg = WorkspaceConfig(docs_root=tmp_path, state_dir=tmp_path, cache_dir=tmp_path / "c", use_tmux=True)
    ops = TmuxWorkspaceOps(cfg, None, runner=fake_runner, tmux_enabled=True)

    # First call queries /bin/ps + list-clients and caches (socket_args, client_pid=500).
    assert ops.client_target(100) == (("-L", "claude"), "%12")
    assert sum(1 for c in calls if c and c[0] == "/bin/ps") == 1

    # Second call reuses cached client_pid without invoking /bin/ps, even if pane changes.
    client_row["val"] = b"500\t%99\n"
    assert ops.client_target(100) == (("-L", "claude"), "%99")
    assert sum(1 for c in calls if c and c[0] == "/bin/ps") == 1

    # When client_pid 500 disappears and 600 replaces it, cache invalidates and re-runs /bin/ps.
    client_row["val"] = b"600\t%77\n"
    assert ops.client_target(100) == (("-L", "claude"), "%77")
    assert sum(1 for c in calls if c and c[0] == "/bin/ps") == 2

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"no-such-bundle": {}}), encoding="utf-8")
    refused = subprocess.run([sys.executable, "-m", "mpworkspace", *_base_args(tmp_path, "--no-pty",
                              "--bundle-settings", str(bad))], capture_output=True, text=True, env=_env(),
                             timeout=_TIMEOUT)
    assert refused.returncode == 1 and "unknown bundle" in refused.stderr


def _sessions_fixture(tmp_path: Path, docs: Path) -> Path:
    projects = tmp_path / "projects"
    project = docs / "My Project"
    project.mkdir(parents=True)
    store = projects / mangle_project_dir(str(project.resolve()))
    store.mkdir(parents=True)
    (store / f"{_UUID}.jsonl").write_text(
        json.dumps({"type": "user", "cwd": str(project.resolve())}) + "\n"
        + json.dumps({"type": "custom-title", "customTitle": "Fix the parser"}) + "\n",
        encoding="utf-8")
    return projects


def test_tmux_ops_legacy_shapes_sessions_and_reattach_without_duplicates(tmp_path: Path, monkeypatch) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable, use_tmux=True)
    projects = _sessions_fixture(tmp_path, config.docs_root)
    project = str((config.docs_root / "My Project").resolve())
    calls: list[list[str]] = []
    sync_calls: list[list[str]] = []
    monkeypatch.setattr(tmux_ops_mod, "run_argv", lambda argv, **kwargs: sync_calls.append(argv))
    windows = {"value": b""}

    def runner(argv):
        cmd = list(argv)
        calls.append(cmd)
        if "list-windows" in cmd:
            fmt = cmd[-1]
            if fmt.endswith("#{@proj}") and "#{window_active}" in fmt:
                return _proc_ok(cmd, b"0\t1\t0\tmenu\t\t1\n1\t0\t1\tclaude\t" + _UUID.encode() + b"\t\n")
            if fmt == "#{window_id}\t#{@launcher}":
                return _proc_ok(cmd, b"@0\t1\n@7\t\n")
            return _proc_ok(cmd, windows["value"])
        if "new-window" in cmd:
            assert cmd[cmd.index("-t") + 1] == "=code:"
            assert cmd[cmd.index("-P"):cmd.index("-P") + 3] == ["-P", "-F", "#{window_id}\t#{window_index}"]
            return _proc_ok(cmd, b"@7\t2\n")
        return _proc_ok(cmd)

    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=runner, sessions_root=projects)
    status, listing = ops.list_windows()
    assert status == 200 and listing == {"ok": True, "ws": [
        {"i": 0, "active": True, "bell": False, "name": "menu", "title": "menu", "launcher": True},
        {"i": 1, "active": False, "bell": True, "name": "Fix the parser", "title": "Fix the parser",
         "mode": "claude-gw"}]}
    assert ops.select_window(0) == (200, {"ok": True})
    assert calls[-1][-3:] == ["select-window", "-t", "=code:0"]
    assert ops.select_window(1) == (200, {"ok": True})
    with pytest.raises(ValueError):
        ops.select_window(-1)
    sessions = ops.list_sessions()["projects"]
    assert sessions == [{"rel": "My Project", "name": "My Project", "title": "Fix the parser",
                         "mtime": sessions[0]["mtime"], "sid": _UUID}]

    windows["value"] = f"3\t{_UUID}\t{project}\tclaude\n".encode()
    assert ops.open_session("My Project", _UUID, resume=True) == (200, {"ok": True, "mode": "switched", "i": 3})
    assert not any("new-window" in c for c in calls), "a live session must be switched to, never duplicated"
    windows["value"] = f"4\t\t{project}\tMy_Project\n".encode()
    assert ops.open_session("My Project", _UUID, resume=True)[1]["i"] == 4
    windows["value"] = b"0\t\t\tmenu\n"
    status, resumed = ops.open_session("My Project", _UUID, resume=True)
    assert (status, resumed) == (200, {"ok": True, "mode": "resumed", "i": 2})
    new_window = next(c for c in calls if "new-window" in c)
    assert new_window[-1].endswith(f"--enter '{project}' resume {_UUID}")
    assert [c[3:] for c in calls if c[3] == "set-option"] == [
        ["set-option", "-w", "-t", "@7", "@proj", project],
        ["set-option", "-w", "-t", "@7", "@sid", _UUID],
    ]
    assert sync_calls == [[sys.executable, "--sync"]]
    assert not any("kill-window" in c for c in calls)
    assert ops.open_session("../etc", _UUID, resume=True)[0] in (400, 403)
    assert ops.open_session("My Project", "--resume", resume=True)[1]["why"] == "bad_params"
    other = config.docs_root / "Other"
    other.mkdir()
    assert ops.open_session("Other", _UUID, resume=True) == (400, {"ok": False, "why": "session_project_mismatch"})
    calls.clear()
    status, started = ops.open_session("My Project")
    assert (status, started) == (200, {"ok": True, "mode": "started", "i": 2})
    assert [c[3:] for c in calls if c[3] == "set-option"] == [
        ["set-option", "-w", "-t", "@7", "@proj", project],
    ]
    assert not any("kill-window" in c for c in calls)
    (config.docs_root / 'bad"name').mkdir()
    assert ops.open_session('bad"name') == (400, {"ok": False, "why": "unsafe_project"})


def test_list_sessions_pins_open_windows_by_index_highlights_active_and_matches_older_open_sid(tmp_path: Path) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable, use_tmux=True)
    sessions_root = tmp_path / "projects"

    def _mk_proj(rel: str, entries: list[tuple[str, str, int]]) -> Path:
        p = config.docs_root / rel
        p.mkdir(parents=True, exist_ok=True)
        store = sessions_root / mangle_project_dir(str(p.resolve()))
        store.mkdir(parents=True, exist_ok=True)
        for sid, title, mtime in entries:
            f = store / f"{sid}.jsonl"
            f.write_text(
                json.dumps({"type": "user", "cwd": str(p.resolve())}) + "\n"
                + json.dumps({"type": "custom-title", "customTitle": title}) + "\n",
                encoding="utf-8",
            )
            os.utime(f, (mtime, mtime))
        return p.resolve()

    sid_a = "11111111-1111-4111-8111-111111111111"
    sid_b_open = "22222222-2222-4222-8222-222222222222"
    sid_b_newer_closed = "22222222-2222-4222-8222-222222222223"
    sid_c = "33333333-3333-4333-8333-333333333333"
    sid_d = "44444444-4444-4444-8444-444444444444"

    now = int(time.time())
    p_a = _mk_proj("ProjA", [(sid_a, "Win 4 older open", now - 9000)])
    p_b = _mk_proj("ProjB", [
        (sid_b_open, "Win 1 open older sid", now - 5000),
        (sid_b_newer_closed, "Closed newer sid in ProjB", now - 10),
    ])
    _mk_proj("ProjClosedNewest", [(sid_c, "Closed newest", now - 5)])
    _mk_proj("ProjClosedMid", [(sid_d, "Closed mid", now - 100)])
    p_fresh = config.docs_root / "ProjFreshNoJsonl"
    p_fresh.mkdir(parents=True)
    p_fresh_real = p_fresh.resolve()

    active_win = {"idx": 4}

    def runner(argv):
        cmd = list(argv)
        if "list-windows" in cmd:
            a1 = "1" if active_win["idx"] == 1 else "0"
            a2 = "1" if active_win["idx"] == 2 else "0"
            a4 = "1" if active_win["idx"] == 4 else "0"
            rows = "\n".join([
                "0\t\t\t0\tmenu\t1",
                f"4\t{sid_a}\t{p_a}\t{a4}\twin4\t",
                f"1\t{sid_b_open}\t{p_b}\t{a1}\twin1\t",
                f"2\t\t{p_fresh_real}\t{a2}\tfresh-shell\t",
            ]) + "\n"
            return _proc_ok(cmd, rows.encode("utf-8"))
        return _proc_ok(cmd)

    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=runner, sessions_root=sessions_root)
    rows = ops.list_sessions()["projects"]
    # Open windows pinned first in fixed ascending window-index order (#1, #2, #4), then closed by mtime desc!
    assert [r["rel"] for r in rows] == ["ProjB", "ProjFreshNoJsonl", "ProjA", "ProjClosedNewest", "ProjClosedMid"]
    assert [r.get("win") for r in rows] == [1, 2, 4, None, None]
    assert [r.get("active") for r in rows] == [None, None, True, None, None]
    # ProjB must reflect the live open session sid_b_open (not the newer closed sid_b_newer_closed).
    assert rows[0]["sid"] == sid_b_open and rows[0]["title"] == "Win 1 open older sid"
    # Fresh window without transcript still surfaces with its window index and empty sid.
    assert rows[1]["sid"] == "" and rows[1]["title"] == "fresh-shell"

    # Switching active window to #1 highlights ProjB WITHOUT reordering the fixed #1, #2, #4 slots.
    active_win["idx"] = 1
    rows2 = ops.list_sessions()["projects"]
    assert [r["rel"] for r in rows2] == ["ProjB", "ProjFreshNoJsonl", "ProjA", "ProjClosedNewest", "ProjClosedMid"]
    assert [r.get("active") for r in rows2] == [True, None, None, None, None]


def test_tmux_compact_windows_runs_move_window_r(tmp_path: Path) -> None:
    seen: list[list[str]] = []
    mode = {"base": "0", "windows": "0\t1\n1\t0\n3\t0\n"}

    def runner(argv):
        cmd = list(argv)
        seen.append(cmd)
        if "list-windows" in cmd:
            return _proc_ok(cmd, mode["windows"].encode("utf-8"))
        if "show-options" in cmd:
            return _proc_ok(cmd, f"{mode['base']}\n".encode("utf-8"))
        return _proc_ok(cmd)

    disabled = TmuxWorkspaceOps(_make_config(tmp_path, use_tmux=False), TerminalService(_make_config(tmp_path, use_tmux=False)), runner=runner)
    assert disabled.compact_windows() == (200, {"ok": False, "why": "tmux disabled"})

    config = _make_config(tmp_path, use_tmux=True)
    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=runner)
    assert ops.compact_windows() == (200, {"ok": True})
    assert seen[-1][-4:] == ["move-window", "-r", "-t", "=code"]

    # Refuse compacting when base-index=0 and launcher 0 is absent (would compress work into 0).
    mode["windows"] = "1\t0\n3\t0\n"
    code, body = ops.compact_windows()
    assert code == 200 and body["ok"] is False

    # Allow legacy base-index=1 without index 0.
    mode["base"] = "1"
    assert ops.compact_windows() == (200, {"ok": True})


def test_list_windows_derives_client_modes(tmp_path: Path) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable, use_tmux=True)
    lines = "\n".join([
        "0\t0\t0\tmenu\t\t1\tdirect-claude\t/tmp/ignored",
        "1\t1\t0\tgw-proj\t\t\t\t/tmp/proj-a",
        f"2\t0\t0\tgw-sid\t{_UUID}\t\t\t",
        "3\t0\t0\tdirect\t\t\tdirect-claude\t/tmp/proj-b",
        "4\t0\t1\tcodex-w\t\t\tdirect-codex\t/tmp/proj-c",
        "5\t0\t0\tagy-w\t\t\tdirect-agy\t/tmp/proj-d",
        "6\t0\t0\thtop\t\t\thtop\t",
        "7\t0\t0\tplain\t\t\t\t",
    ]).encode("utf-8")

    seen_fmt: list[str] = []

    def runner(argv):
        cmd = list(argv)
        if "list-windows" in cmd:
            seen_fmt.append(cmd[-1])
            return _proc_ok(cmd, lines)
        return _proc_ok(cmd)

    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=runner)
    status, listing = ops.list_windows()
    assert status == 200
    assert seen_fmt == [
        "#{window_index}\t#{window_active}\t#{window_bell_flag}\t#{window_name}\t#{@sid}\t#{@launcher}\t#{@tool}\t#{@proj}"
    ]
    assert listing == {"ok": True, "ws": [
        {"i": 0, "active": False, "bell": False, "name": "menu", "title": "menu", "launcher": True},
        {"i": 1, "active": True, "bell": False, "name": "gw-proj", "title": "gw-proj", "mode": "claude-gw"},
        {"i": 2, "active": False, "bell": False, "name": "gw-sid", "title": "gw-sid", "mode": "claude-gw"},
        {"i": 3, "active": False, "bell": False, "name": "direct", "title": "direct", "mode": "claude-direct"},
        {"i": 4, "active": False, "bell": True, "name": "codex-w", "title": "codex-w", "mode": "codex"},
        {"i": 5, "active": False, "bell": False, "name": "agy-w", "title": "agy-w", "mode": "agy"},
        {"i": 6, "active": False, "bell": False, "name": "htop", "title": "htop", "mode": "tool"},
        {"i": 7, "active": False, "bell": False, "name": "plain", "title": "plain"},
    ]}


def test_native_selection_bridge_legacy_protocol() -> None:
    calls: list[list[str]] = []
    rows = {"value": b""}

    def runner(argv):
        calls.append(list(argv))
        if "list-clients" in argv:
            return _proc_ok(argv, rows["value"])
        return _proc_ok(argv)

    bridge = NativeSelectionBridge(socket_name="mp-test-x", runner=runner)
    drag = "\x1b[<32;5;5M"
    assert bridge.observe_input(drag + "a") == drag + "a", "inactive until the tmux client registers"
    rows["value"] = b"/dev/ttys009 4242\t/dev/ttys009 4242\t2\n"
    assert bridge.find_client(4242) is True
    assert bridge.observe_input(drag) == drag and bridge.phase == "drag"
    # Multi-screen selection scrolls via SGR wheel while Button 1 stays held; keep drag phase alive.
    wheel_up = "\x1b[<64;5;1M"
    wheel_dn = "\x1b[<65;5;10M"
    release = "\x1b[<0;5;1m"
    assert bridge.observe_input(wheel_up + wheel_dn + drag) == wheel_up + wheel_dn + drag and bridge.phase == "drag"
    assert bridge.observe_input(release) == release and bridge.phase == "released"
    # Wheel after release still reclaims the retained selection.
    assert bridge.observe_input(wheel_up) == USER971_SEQ + wheel_up and bridge.phase is None
    assert bridge.observe_input(drag) == drag and bridge.phase == "drag"
    assert bridge.observe_input("x") == USER971_SEQ + "x" and bridge.phase is None
    bridge.observe_input(drag)
    assert bridge.needs_ack()
    written: list[str] = []
    assert bridge.ack_release(written.append) is True
    assert written == ["\x1b[777;972~"]
    assert calls[-1][-2:] == ["wait-for", "cs-web-selection-4242"]
    rows["value"] = b"/dev/ttys009 4242\t/dev/ttys001 1\t2\n"
    assert bridge.find_client(4242) is False, "another client's registration must not activate the bridge"


def test_replay_restores_evicted_modes_in_last_change_order(tmp_path: Path) -> None:
    script = ("import sys,time\n"
              "sys.stdout.write('\\x1b[?1000h\\x1b[?1002h\\x1b[?2026h\\x1b[?1003l' + 'x' * 400 + 'TAIL');"
              "sys.stdout.flush(); time.sleep(5)\n")
    session = PersistentPtySession([sys.executable, "-c", script], cwd=tmp_path, replay_chars=64)
    try:
        deadline = time.monotonic() + _TIMEOUT
        while "TAIL" not in session.replay_snapshot() and time.monotonic() < deadline:
            time.sleep(0.02)
        snapshot = session.replay_snapshot()
        assert snapshot.startswith("\x1b[?1000h\x1b[?1002h\x1b[?1003l")
        assert "2026" not in snapshot.split("x", 1)[0]
    finally:
        session.close()


def test_pwa_static_version_and_exit_reports(tmp_path: Path, monkeypatch) -> None:
    from mpworkspace import site_routes

    now = 10.0
    monkeypatch.setattr(site_routes, "time", SimpleNamespace(monotonic=lambda: now, strftime=time.strftime))
    static = tmp_path / "static"
    (static / "entries").mkdir(parents=True)
    (static / "index.html").write_text('<html><head><script src="/static/entries/main-entry.js"></script></head></html>')
    (static / "entries" / "main-entry.js").write_text("export {};")
    (static / "icon-192.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (static / "manifest.webmanifest").write_text('{"name":"Workspace"}')
    (static / "sw.js").write_text("self.addEventListener('push', () => {});")
    config = _make_config(tmp_path, static_dir=static, require_password=True, cookie_secret="c" * 64)
    cookie = "workspace_user=" + SessionAuth(config).issue_cookie_value()

    async def run() -> None:
        nonlocal now
        async with _Serve(create_workspace_app(config)) as base:
            icon = await _fetch(base + "/static/icon-192.png")
            assert icon.code == 200 and icon.headers["Content-Type"] == "image/png"
            manifest = await _fetch(base + "/static/manifest.webmanifest")
            assert manifest.headers["Content-Type"].startswith("application/manifest+json")
            worker = await _fetch(base + "/static/sw.js")
            assert worker.headers["Service-Worker-Allowed"] == "/" and worker.headers["Cache-Control"] == "no-cache"
            assert (await _fetch(base + "/static/entries/main-entry.js")).code == 401
            landing = await _fetch(base + "/", headers={"Cookie": cookie})
            assert b"window.__ASSET_V=" in landing.body and b"/static/entries/main-entry.js?v=" in landing.body
            first = json.loads((await _fetch(base + "/api/version", headers={"Cookie": cookie})).body)["v"]
            assert landing.body.decode().count(first) == 1
            (static / "entries" / "main-entry.js").write_text("export const changed = 1;")
            now = 14.99
            assert json.loads((await _fetch(base + "/api/version", headers={"Cookie": cookie})).body)["v"] == first
            now = 15.0
            second = json.loads((await _fetch(base + "/api/version", headers={"Cookie": cookie})).body)["v"]
            assert second != first
            post = {"Cookie": cookie, "Content-Type": "application/json", **_FETCH}
            for index in range(605):
                reply = await _fetch(base + "/api/diag/exit", method="POST", headers=post,
                                     body=json.dumps({"kind": "crash", "beats": index, "secret": "drop"}).encode())
                assert json.loads(reply.body) == {"ok": True}
            lines = (config.state_dir / "exits.jsonl").read_text().splitlines()
            # Legacy trimming: past keep+100 (600) lines the log is cut to the newest 500.
            assert len(lines) == 504 and json.loads(lines[-1])["beats"] == 604
            assert "secret" not in lines[-1]

    asyncio.run(run())
    record = sanitize_exit_report({"file": "x" * 400, "heap_mb": 12.345, "w": True})
    assert len(record["file"]) == 300 and record["heap_mb"] == 12.3 and "w" not in record


def test_panel_envelope_matches_legacy_signer() -> None:
    key = b"k" * 64
    body, headers = legacy_sign(key, "open", 4242, ts="1700000000")
    assert verify_panel_envelope(key, headers["X-Systerm-Panel-Ts"], headers["X-Systerm-Panel-Sig"], body,
                                 now=1700000030)
    assert not verify_panel_envelope(key, headers["X-Systerm-Panel-Ts"], headers["X-Systerm-Panel-Sig"], body,
                                     now=1700000061)
    dotted = hmac.new(key, b"1700000000." + body, hashlib.sha256).hexdigest()
    assert not verify_panel_envelope(key, "1700000000", dotted, body, now=1700000000), "'.' separator is not legacy"


def test_term_file_route_resolves_pane_relative_links_in_legacy_shape(tmp_path: Path) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable)
    project = config.docs_root / "proj"
    (project / "src").mkdir(parents=True)
    (project / "src" / "a.py").write_text("x = 1\n")
    secret_dir = tmp_path / "outside" / ".ssh"
    secret_dir.mkdir(parents=True)
    (secret_dir / "id_rsa").write_text("k")
    terminal = TerminalService(config)
    ops = TmuxWorkspaceOps(config, terminal, runner=lambda argv: _proc_ok(argv))
    ops.term_link_bases = lambda: [str(project.resolve())]  # pane bases come from tmux in production
    status, found = ops.resolve_term_link({"path": "src/a.py:12"})
    assert (status, found) == (200, {"rel": "proj/src/a.py", "name": "a.py", "line": 12})
    # Out-of-root file:// targets are allowed by the terminal link resolver contract.
    status, found = ops.resolve_term_link({"uri": f"file://{(secret_dir / 'id_rsa').resolve()}"})
    assert status == 200 and found == {"abs": str((secret_dir / "id_rsa").resolve()), "name": "id_rsa"}
    status, found = ops.resolve_term_link({"path": "nope.py"})
    assert status == 403 and found["detail"]
    status, found = ops.resolve_term_link({"url": "ftp://example.invalid/a.pdf"})
    assert status == 403 and found["detail"]


def _assistant_line(text: str, *, sidechain: bool = False) -> str:
    return json.dumps({"type": "assistant", "isSidechain": sidechain,
                       "message": {"content": [{"type": "text", "text": text}]}}) + "\n"


def _math_reply(stamp: str, messages: list[str], *, session: bool = True, sid: str = _UUID,
                unchanged: bool = False) -> dict:
    return {"session": session, "sid": sid, "stamp": stamp, "unchanged": unchanged, "messages": messages}


def _file_stamp(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}-{st.st_mtime_ns}"


def _refuse_read(*_args, **_kwargs):
    raise AssertionError("an unchanged transcript must not be read")


def test_term_math_stamp_answers_unchanged_without_reading(tmp_path: Path, monkeypatch) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable)
    projects = _sessions_fixture(tmp_path, config.docs_root)
    transcript = next(projects.glob(f"*/{_UUID}.jsonl"))
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_assistant_line("first $x$") + _assistant_line("aside", sidechain=True))
    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=lambda argv: _proc_ok(argv), sessions_root=projects)
    pane_sid = {"value": _UUID}
    ops.pane_fields = lambda pid, *formats: [pane_sid["value"]]  # the pane's @sid comes from tmux in production

    # No `since`: today's reply plus the stamp; the stamp is stable while the file is unchanged.
    first = ops.term_math_source()
    assert first == _math_reply(_file_stamp(transcript), ["first $x$"])
    assert ops.term_math_source() == first
    assert ops.term_math_source(transcript) == first

    real_read = tmux_ops_mod.read_tail_lines
    monkeypatch.setattr(tmux_ops_mod, "read_tail_lines", _refuse_read)
    with pytest.raises(AssertionError):
        ops.term_math_source(since="0-0")  # control: a stale stamp really reaches the refused read
    unchanged = _math_reply(first["stamp"], [], unchanged=True)
    assert ops.term_math_source(since=first["stamp"]) == unchanged
    assert ops.term_math_source(transcript, since=first["stamp"]) == unchanged
    monkeypatch.setattr(tmux_ops_mod, "read_tail_lines", real_read)

    # An append changes the stamp; the old stamp gets the full messages and the new stamp.
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_assistant_line("second $$y$$"))
    fresh = _math_reply(_file_stamp(transcript), ["first $x$", "second $$y$$"])
    assert fresh["stamp"] != first["stamp"]
    assert ops.term_math_source(since=first["stamp"]) == fresh
    assert ops.term_math_source(transcript, since=first["stamp"]) == fresh

    # No session, a missing file or an iCloud-dataless file: stamp "" and never "unchanged".
    pane_sid["value"] = ""
    assert ops.term_math_source() == _math_reply("", [], session=False, sid="")
    assert ops.term_math_source(since="") == _math_reply("", [], session=False, sid="")
    assert ops.term_math_source(since=fresh["stamp"]) == _math_reply("", [], session=False, sid="")
    missing = transcript.with_name("00000000-0000-0000-0000-000000000000.jsonl")
    assert ops.term_math_source(missing, since="") == _math_reply("", [], sid=missing.stem)
    st = transcript.stat()
    dataless = PassiveStat(status="dataless", size=st.st_size, mtime_ns=st.st_mtime_ns, ino=st.st_ino,
                           is_dir=False, flags=0)
    monkeypatch.setattr(tmux_ops_mod, "stat_passive", lambda _path: dataless)
    monkeypatch.setattr(tmux_ops_mod, "read_tail_lines", _refuse_read)
    assert ops.term_math_source(transcript, since=fresh["stamp"]) == _math_reply("", [])


def test_term_math_route_validates_since_and_returns_stamp(tmp_path: Path, monkeypatch) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable)
    projects = _sessions_fixture(tmp_path, config.docs_root)
    transcript = next(projects.glob(f"*/{_UUID}.jsonl"))
    transcript.write_text(_assistant_line("$a$"), encoding="utf-8")
    rel = str(transcript.relative_to(projects))
    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=lambda argv: _proc_ok(argv), sessions_root=projects)
    ops.pane_fields = lambda pid, *formats: [_UUID]
    stamp = _file_stamp(transcript)

    async def run() -> None:
        async with _Serve(create_workspace_app(config, tmux_ops=ops)) as base:
            post = {"Content-Type": "application/json", **_FETCH}

            async def math(body: bytes) -> tuple[int, object]:
                reply = await _fetch(base + "/api/term/math", method="POST", headers=post, body=body)
                return reply.code, json.loads(reply.body) if reply.code == 200 else None

            full = _math_reply(stamp, ["$a$"])
            assert await math(b"") == (200, full)  # the existing preview sends no body
            assert await math(json.dumps({"since": None}).encode()) == (200, full)
            assert await math(json.dumps({"since": "0-0"}).encode()) == (200, full)
            assert await math(json.dumps({"since": "x" * 128}).encode()) == (200, full)
            assert await math(json.dumps({"transcript_path": rel}).encode()) == (200, full)
            for bad in (5, True, ["x"], {"s": 1}, "x" * 129):
                assert (await math(json.dumps({"since": bad}).encode()))[0] == 400, bad

            monkeypatch.setattr(tmux_ops_mod, "read_tail_lines", _refuse_read)
            assert await math(json.dumps({"since": "0-0"}).encode()) == (500, None)  # control: the guard bites
            unchanged = _math_reply(stamp, [], unchanged=True)
            assert await math(json.dumps({"since": stamp}).encode()) == (200, unchanged)
            assert await math(json.dumps({"since": stamp, "transcript_path": rel}).encode()) == (200, unchanged)

            ops.pane_fields = lambda pid, *formats: [""]
            assert await math(json.dumps({"since": stamp}).encode()) == (200, _math_reply("", [], session=False,
                                                                                           sid=""))

    asyncio.run(run())


def test_term_math_reaches_past_snapshot_bloat_via_store_and_chunked_fallback(tmp_path: Path, monkeypatch) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable)
    projects = _sessions_fixture(tmp_path, config.docs_root)
    transcript = next(projects.glob(f"*/{_UUID}.jsonl"))
    # Shrink the small-file fast-path threshold so we exercise the >_MATH_WINDOW_BYTES fallback with KB data.
    monkeypatch.setattr(tmux_ops_mod, "_MATH_WINDOW_BYTES", 2048)
    monkeypatch.setattr(tmux_ops_mod, "_MATH_SCAN_MAX_BYTES", 128_000)
    bloat = json.dumps({"type": "file-history-snapshot", "blob": "S" * 1024}) + "\n"
    transcript.write_text(
        _assistant_line("older $$\\Delta z = z_2 - z_3$$")
        + _assistant_line("hidden sidechain", sidechain=True)
        + bloat * 8
        + _assistant_line("newest prose only"),
        encoding="utf-8",
    )
    assert transcript.stat().st_size > 2048

    # Without a transcript store, the chunked reverse reader skips past >4MB-equivalent snapshot bloat.
    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=lambda argv: _proc_ok(argv), sessions_root=projects)
    ops.pane_fields = lambda pid, *formats: [_UUID]
    reply = ops.term_math_source()
    assert reply["messages"] == ["older $$\\Delta z = z_2 - z_3$$", "newest prose only"]

    # With a transcript store wired (as create_workspace_app does when transcripts bundle is active),
    # recent_assistant_texts answers directly without scanning the JSONL file.
    calls: list[tuple[str, Path | None, int, int]] = []

    class _FakeStore:
        def recent_assistant_texts(self, session_id: str, *, path: Path | None = None,
                                   limit: int = 200, max_chars: int = 600_000) -> list[str] | None:
            calls.append((session_id, path, limit, max_chars))
            return ["from index $$E=mc^2$$"]

    class _FakeTranscriptsBundle:
        name = "transcripts"
        store = _FakeStore()

        def routes(self, _ctx):
            return ()

        def close(self) -> None:
            return None

    app = create_workspace_app(config, bundles=(_FakeTranscriptsBundle(),))
    try:
        wired_ops = app.settings["workspace_tmux_ops"]
        assert wired_ops.session_texts(transcript, session_id=_UUID) == ["from index $$E=mc^2$$"]
        assert calls == [(_UUID, transcript, tmux_ops_mod._MATH_MAX_BLOCKS, tmux_ops_mod._MATH_MAX_CHARS)]
    finally:
        close_workspace_app(app)


def test_term_math_sources_all_preloads_open_windows_and_respects_known_stamps(tmp_path: Path, monkeypatch) -> None:
    config = _make_config(tmp_path, claude_select=sys.executable)
    projects = _sessions_fixture(tmp_path, config.docs_root)
    t1 = next(projects.glob(f"*/{_UUID}.jsonl"))
    uuid2 = "11111111-2222-3333-4444-555555555555"
    t2 = t1.with_name(f"{uuid2}.jsonl")
    t1.write_text(_assistant_line("win1 $\\alpha_1$"), encoding="utf-8")
    t2.write_text(_assistant_line("win2 $\\beta_2$"), encoding="utf-8")
    s1, s2 = _file_stamp(t1), _file_stamp(t2)

    tmux_out = "\n".join([
        "0\t0\tmenu\t\t1",
        f"1\t1\tcode-a\t{_UUID}\t0",
        f"2\t0\tcode-b\t{uuid2}\t0",
    ]) + "\n"
    ops = TmuxWorkspaceOps(
        config, TerminalService(config),
        runner=lambda argv: _proc_ok(argv, stdout=tmux_out.encode() if "list-windows" in argv else b""),
        sessions_root=projects,
        tmux_enabled=True,
    )

    async def run() -> None:
        async with _Serve(create_workspace_app(config, tmux_ops=ops)) as base:
            post = {"Content-Type": "application/json", **_FETCH}

            async def math(body: dict[str, object]) -> tuple[int, object]:
                reply = await _fetch(base + "/api/term/math", method="POST", headers=post,
                                     body=json.dumps(body).encode())
                return reply.code, json.loads(reply.body) if reply.code == 200 else None

            code, data = await math({"all": True})
            assert code == 200 and data == {
                "ok": True,
                "windows": [
                    {"i": 1, "active": True, "sid": _UUID, "stamp": s1, "unchanged": False, "partial": False,
                     "messages": ["win1 $\\alpha_1$"]},
                    {"i": 2, "active": False, "sid": uuid2, "stamp": s2, "unchanged": False, "partial": True,
                     "messages": ["win2 $\\beta_2$"]},
                ],
            }

            # Matching `known` stamps skip reading both JSONL files completely.
            real_read = tmux_ops_mod.read_tail_lines
            monkeypatch.setattr(tmux_ops_mod, "read_tail_lines", _refuse_read)
            code, unchanged = await math({"all": True, "known": {_UUID: s1, uuid2: s2}})
            assert code == 200 and unchanged == {
                "ok": True,
                "windows": [
                    {"i": 1, "active": True, "sid": _UUID, "stamp": s1, "unchanged": True, "messages": []},
                    {"i": 2, "active": False, "sid": uuid2, "stamp": s2, "unchanged": True, "messages": []},
                ],
            }
            monkeypatch.setattr(tmux_ops_mod, "read_tail_lines", real_read)

            # Updating window 2 returns only window 2's messages while window 1 stays unchanged.
            with t2.open("a", encoding="utf-8") as handle:
                handle.write(_assistant_line("win2 follow-up $$\\gamma_2$$"))
            s2_new = _file_stamp(t2)
            assert s2_new != s2
            code, delta = await math({"all": True, "known": {_UUID: s1, uuid2: s2}})
            assert code == 200 and delta == {
                "ok": True,
                "windows": [
                    {"i": 1, "active": True, "sid": _UUID, "stamp": s1, "unchanged": True, "messages": []},
                    {"i": 2, "active": False, "sid": uuid2, "stamp": s2_new, "unchanged": False, "partial": True,
                     "messages": ["win2 $\\beta_2$", "win2 follow-up $$\\gamma_2$$"]},
                ],
            }

            # Malformed `known` payloads are rejected with 400.
            for bad_known in ("nope", [1], {"a": 123}, {"k" * 129: "v"}, {f"k{i}": "v" for i in range(65)}):
                assert (await math({"all": True, "known": bad_known}))[0] == 400, bad_known

    asyncio.run(run())


def test_sync_output_scanner_and_ws_frame_coalescing(tmp_path: Path) -> None:
    from mpworkspace.terminal_ws import (
        COALESCE_SECONDS,
        SYNC_MAX_WAIT_SECONDS,
        TerminalSocketHandler,
        scan_sync_output_state,
    )

    assert COALESCE_SECONDS <= 0.006 and SYNC_MAX_WAIT_SECONDS >= 0.02

    # 1. Single complete sync frame closes immediately with saw_end=True.
    in_sync, saw_end, tail = scan_sync_output_state("\x1b[?2026hhello\x1b[?2026l")
    assert (in_sync, saw_end, tail) == (False, True, "")

    # 2. Split BSU across chunks keeps frame open until ESU arrives.
    in_sync, saw_end, tail = scan_sync_output_state("pre\x1b[?2026")
    assert (in_sync, saw_end, tail) == (False, False, "\x1b[?2026")
    in_sync, saw_end, tail = scan_sync_output_state("hbody", in_sync=in_sync, tail=tail)
    assert (in_sync, saw_end, tail) == (True, False, "")
    in_sync, saw_end, tail = scan_sync_output_state("tail\x1b[?2026l", in_sync=in_sync, tail=tail)
    assert (in_sync, saw_end, tail) == (False, True, "")

    # 3. Back-to-back sync frames where the second stays open must keep in_sync=True.
    in_sync, saw_end, tail = scan_sync_output_state("\x1b[?2026hA\x1b[?2026l\x1b[?2026hB")
    assert in_sync is True and saw_end is True and tail == ""

    # 4. Multi-param DEC private mode (e.g. ?25;2026h ... ?2026;25l).
    in_sync, saw_end, _ = scan_sync_output_state("\x1b[?25;2026hX")
    assert in_sync is True and saw_end is False
    in_sync, saw_end, _ = scan_sync_output_state("Y\x1b[?2026;25l", in_sync=in_sync)
    assert in_sync is False and saw_end is True

    # 5. Live TerminalSocketHandler: sync frame split by 10ms (> 4ms coalesce) ships as ONE atomic
    #    frame immediately upon ESU, uses raw UTF-8 (no \uXXXX bloat), and enables level-1 deflate.
    cjk_head = "中文-head-"
    cjk_tail = "中文-tail"

    async def run() -> None:
        raw_frames: list[str] = []
        handler = TerminalSocketHandler.__new__(TerminalSocketHandler)
        handler._channel = "main"
        handler._client_id = "c1"
        handler._pending = []
        handler._pending_chars = 0
        handler._in_sync_frame = False
        handler._sync_tail = ""
        handler._flush_handle = None
        handler._flush_is_sync_wait = False
        handler._restarting = False
        handler._loop = asyncio.get_running_loop()
        handler._grant = type("G", (), {"generation": 1})()
        handler._terminal = type("T", (), {"verify_owner": lambda self, ch, cid, gen: True})()
        handler.ws_connection = type("W", (), {"is_closing": lambda self: False})()
        handler.write_message = lambda msg, binary=False: raw_frames.append(msg)

        opts = handler.get_compression_options()
        assert opts.get("compression_level") == 1

        # Chunk 1 opens DEC 2026 frame; waiting 12ms (> 4ms COALESCE_SECONDS) must NOT split it.
        handler._queue_output(f"\x1b[?2026h{cjk_head}")
        await asyncio.sleep(0.012)
        assert raw_frames == [], "must hold open DEC 2026 frame instead of slicing at 4ms"

        # Chunk 2 closes DEC 2026 frame -> flushes immediately (0ms) as one atomic UTF-8 JSON message.
        handler._queue_output(f"{cjk_tail}\x1b[?2026l")
        assert len(raw_frames) == 1
        assert (cjk_head + cjk_tail) in raw_frames[0], "UTF-8 CJK must not be ASCII-escaped"
        assert "\\u4e2d" not in raw_frames[0]
        assert json.loads(raw_frames[0]) == ["stdout", f"\x1b[?2026h{cjk_head}{cjk_tail}\x1b[?2026l"]

        # Unclosed DEC 2026 frame must still flush at SYNC_MAX_WAIT_SECONDS safety ceiling.
        raw_frames.clear()
        handler._queue_output("\x1b[?2026hnever-closes")
        assert raw_frames == []
        await asyncio.sleep(SYNC_MAX_WAIT_SECONDS + 0.015)
        assert len(raw_frames) == 1
        assert json.loads(raw_frames[0]) == ["stdout", "\x1b[?2026hnever-closes"]
        handler._cancel_flush()

    asyncio.run(run())


def test_ws_paste_does_not_delay_input_and_cancels_pending_tasks(tmp_path: Path, monkeypatch) -> None:
    from mpworkspace.terminal_ws import TerminalSocketHandler

    async def run() -> None:
        config = _make_config(tmp_path)
        # Real socket framing and lease; a controlled paste worker, no tmux server.
        terminal = PtyTerminalService(config, main_argv=(
            "/bin/sh", "-c", "stty -echo; read value; printf 'GOT:%s' \"$value\"; exec sleep 5",
        ))
        entered: asyncio.Queue[str] = asyncio.Queue()
        release = asyncio.Event()
        paste = object()

        class Pool:
            async def submit(self, operation, _, text, **kwargs):
                assert operation is paste
                entered.put_nowait(text)
                await release.wait()
                release.clear()
                return True

        app = create_workspace_app(config, terminal_service=terminal)
        real_pool = app.settings["workspace_pool"]
        ops = app.settings["workspace_tmux_ops"]
        monkeypatch.setattr(ops, "tmux_paste", paste)
        async with _Serve(app) as base:
            ws = await websocket_connect(HTTPRequest(base.replace("http", "ws") + "/ws",
                                                      headers={"Origin": "http://127.0.0.1:1"}))
            app.settings["workspace_pool"] = Pool()
            try:
                await _read_frames(ws, lambda frames: ["setup", {}] in frames)
                handler: TerminalSocketHandler = next(iter(app.settings["workspace_sockets"].values()))
                for text in ("one", "two", "three"):
                    await ws.write_message(json.dumps(["paste", text]))
                await ws.write_message(json.dumps(["stdin", "keystroke\n"]))
                assert await asyncio.wait_for(entered.get(), 2) == "one"
                await _read_frames(ws, lambda frames: any("GOT:keystroke" in f[1] for f in frames if f[0] == "stdout"),
                                   timeout=2)
                assert entered.empty()
                release.set()
                assert await asyncio.wait_for(entered.get(), 2) == "two"
                release.set()
                assert await asyncio.wait_for(entered.get(), 2) == "three"
                pending = tuple(handler._paste_tasks)
                await _close_ws(ws)
                assert any(isinstance(result, asyncio.CancelledError) for result in await asyncio.gather(
                    *pending, return_exceptions=True,
                ))
                assert not handler._paste_tasks
            finally:
                ws.close()
                app.settings["workspace_pool"] = real_pool

    asyncio.run(run())


@pytest.mark.parametrize("drain", [True, False])
def test_pty_input_defers_partial_and_blocked_writes_in_fifo_order(tmp_path: Path, monkeypatch, drain: bool) -> None:
    from mpworkspace import pty_bridge

    session = PersistentPtySession(["/bin/sh", "-c", "sleep 10"], cwd=tmp_path)
    try:
        fd = session._proc.fd
        assert not os.get_blocking(fd)
        accepted = bytearray()
        allow_write = threading.Event()
        wrote_all = threading.Event()
        write_blocked = threading.Event()
        writer_waiting = threading.Event()
        real_select = pty_bridge.select.select

        def write(target, data):
            assert target == fd
            if not accepted:
                accepted.extend(data[:1])
                return 1
            if not allow_write.is_set():
                write_blocked.set()
                raise BlockingIOError(errno.EAGAIN, "PTY full")
            accepted.extend(data)
            if accepted == b"abcDEF":
                wrote_all.set()
            return len(data)

        def select_read_or_write(readers, writers, errors, timeout):
            if writers == [fd]:
                writer_waiting.set()
                return ([], writers, []) if not write_blocked.is_set() or allow_write.wait(timeout) else ([], [], [])
            return real_select(readers, writers, errors, timeout)

        with monkeypatch.context() as patch:
            patch.setattr(pty_bridge, "os", SimpleNamespace(**(vars(os) | {"write": write})))
            patch.setattr(pty_bridge, "select", SimpleNamespace(select=select_read_or_write))
            assert session.write_input(b"abc") == 3
            assert writer_waiting.wait(2) and write_blocked.wait(2)
            assert session.write_input("DEF") == 3
            assert accepted == b"a", "second write must not bypass the queued suffix"
            writer = session._writer
            if drain:
                allow_write.set()
                assert wrote_all.wait(2)
                assert accepted == b"abcDEF"
            session.close()
        assert writer is not None and not writer.is_alive()
        with pytest.raises(OSError) as died:
            os.fstat(fd)
        assert died.value.errno == errno.EBADF
    finally:
        session.close()


def test_pty_session_drains_large_burst_cleanly(tmp_path: Path) -> None:
    payload = "中" * 20_000 + "END-BURST\n"
    script = (
        "import sys, time\n"
        "sys.stdout.write('\\u4e2d' * 20000 + 'END-BURST\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.2)\n"
    )
    session = PersistentPtySession([sys.executable, "-c", script], cwd=tmp_path, replay_chars=128_000)
    try:
        chunks: list[str] = []
        snap = session.attach_output_and_snapshot(chunks.append)
        deadline = time.monotonic() + _TIMEOUT
        while "END-BURST" not in (snap + "".join(chunks)) and time.monotonic() < deadline:
            time.sleep(0.01)
        combined = (snap + "".join(chunks)).replace("\r\n", "\n")
        assert payload in combined
    finally:
        session.close()


def test_legacy_read_protocol_is_wired_on_api_read(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    (config.docs_root / "paper.md").write_text("# Paper\n", encoding="utf-8")
    (config.docs_root / "copy.md").write_text("# Paper\n", encoding="utf-8")

    async def run() -> None:
        async with _Serve(create_workspace_app(config)) as base:
            post = {"Content-Type": "application/json", **_FETCH}

            async def read(body: dict) -> tuple[int, dict]:
                reply = await _fetch(base + "/api/read", method="POST", headers=post, body=json.dumps(body).encode())
                return reply.code, json.loads(reply.body)

            status, opened = await read({"open": {"rel": "paper.md", "name": "Paper"}})
            assert status == 200 and opened["t"] == 0 and opened["doc"]
            status, saved = await read({"save": {"rel": "paper.md", "pos": {"y": 40}, "base": 0}})
            assert status == 200 and saved["ok"] is True
            status, stale = await read({"save": {"rel": "copy.md", "pos": {"y": 1}, "base": 0}})
            assert stale["stale"] is True and stale["pos"] == {"y": 40}, "byte-identical copies share one position"
            assert (await read({"last": True}))[1]["rel"] == "paper.md"
            assert (await read({"close": True}))[1] == {"ok": True}
            assert (await read({"last": True}))[1] == {"rel": None}
            assert (await read({"save": {"rel": "paper.md"}}))[0] == 400

    asyncio.run(run())


def test_static_assets_reopens_root_fd_after_in_place_directory_replacement(tmp_path: Path) -> None:
    """Reinstalling claude-workspace replaces site-packages/mpworkspace/web in place; live server must not 404."""
    import shutil
    from mpworkspace.site_routes import StaticAssets

    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>v1</h1>", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")

    assets = StaticAssets(web)
    try:
        body, ct = assets.read("index.html")
        assert body == b"<h1>v1</h1>" and "text/html" in ct

        # Simulate `uv pip sync` uninstalling and reinstalling the package directory (new inode).
        shutil.rmtree(web)
        web.mkdir()
        (web / "index.html").write_text("<h1>v2</h1>", encoding="utf-8")
        (web / "escape.txt").symlink_to(outside)

        body2, _ = assets.read("index.html")
        assert body2 == b"<h1>v2</h1>"
        with pytest.raises(FileNotFoundError):
            assets.read("missing.js")
        with pytest.raises((PermissionError, ValueError, OSError)):
            assets.read("escape.txt")
    finally:
        assets.close()


def test_tmux_watch_sse_auth_initial_sync_mutation_push_and_disconnect_cleanup(tmp_path: Path) -> None:
    """/api/tmux/watch requires auth, streams watch_sync, pushes message on window mutations, cleans up subs."""
    from mpcore.watch import SseParser

    state = {"active": 1, "indices": [1, 3]}

    def runner(argv):
        cmd = list(argv)
        if "list-windows" in cmd:
            rows = []
            for idx in state["indices"]:
                act = "1" if idx == state["active"] else "0"
                rows.append(f"{idx}\t{act}\t0\twin-{idx}\t\t\t\t/tmp/p{idx}")
            return _proc_ok(cmd, ("\n".join(rows) + "\n").encode("utf-8"))
        if "show-options" in cmd:
            return _proc_ok(cmd, b"1\n")
        if "select-window" in cmd:
            target = cmd[-1]
            state["active"] = int(target.rsplit(":", 1)[1])
            return _proc_ok(cmd)
        if "move-window" in cmd:
            state["indices"] = list(range(1, len(state["indices"]) + 1))
            if state["active"] not in state["indices"]:
                state["active"] = state["indices"][0]
            return _proc_ok(cmd)
        return _proc_ok(cmd)

    # 1. Auth required when require_password=True.
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    pw_record = encode_password_record("watch-pass")
    auth_cfg = _make_config(
        auth_dir,
        use_tmux=True,
        require_password=True,
        password_record=pw_record,
        cookie_secret="k" * 64,
    )
    auth_ops = TmuxWorkspaceOps(auth_cfg, TerminalService(auth_cfg), runner=runner)

    async def check_auth() -> None:
        async with _Serve(create_workspace_app(auth_cfg, tmux_ops=auth_ops)) as base:
            unauth = await _fetch(base + "/api/tmux/watch", headers=_FETCH)
            assert unauth.code == 401

    asyncio.run(check_auth())

    # 2. Authenticated SSE stream: watch_sync -> select_window -> compact_windows -> disconnect cleanup.
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    cfg = _make_config(live_dir, use_tmux=True)
    ops = TmuxWorkspaceOps(cfg, TerminalService(cfg), runner=runner)

    async def run() -> None:
        app = create_workspace_app(cfg, tmux_ops=ops)
        async with _Serve(app) as base:
            port = int(base.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            parser = SseParser()
            events: list[Any] = []

            async def _read_next_event() -> Any:
                while not events:
                    chunk = await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                    assert chunk, "SSE stream closed prematurely"
                    events.extend(parser.feed(chunk))
                return events.pop(0)

            try:
                writer.write(
                    b"GET /api/tmux/watch HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Sec-Fetch-Site: same-origin\r\n"
                    b"Connection: keep-alive\r\n\r\n"
                )
                await writer.drain()
                header_buf = b""
                while b"\r\n\r\n" not in header_buf:
                    piece = await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                    assert piece
                    header_buf += piece
                head, rest = header_buf.split(b"\r\n\r\n", 1)
                head_text = head.decode("latin1")
                assert "200 OK" in head_text
                assert "text/event-stream" in head_text.lower()
                assert "cache-control: no-cache" in head_text.lower()

                # Unchunk HTTP/1.1 chunked body if Transfer-Encoding: chunked is used.
                is_chunked = "transfer-encoding: chunked" in head_text.lower()
                raw_buf = bytearray(rest)

                async def _read_sse_event() -> Any:
                    while not events:
                        if is_chunked:
                            while b"\r\n" not in raw_buf:
                                more = await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                                assert more
                                raw_buf.extend(more)
                            crlf = raw_buf.index(b"\r\n")
                            size = int(raw_buf[:crlf].split(b";", 1)[0], 16)
                            del raw_buf[:crlf + 2]
                            while len(raw_buf) < size + 2:
                                more = await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                                assert more
                                raw_buf.extend(more)
                            payload_bytes = bytes(raw_buf[:size])
                            del raw_buf[:size + 2]
                            events.extend(parser.feed(payload_bytes))
                        else:
                            if raw_buf:
                                payload_bytes = bytes(raw_buf)
                                raw_buf.clear()
                            else:
                                payload_bytes = await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                                assert payload_bytes
                            events.extend(parser.feed(payload_bytes))
                    return events.pop(0)

                ev0 = await _read_sse_event()
                assert ev0.event == "watch_sync"
                d0 = json.loads(ev0.data)
                assert d0["type"] == "windows" and d0["ok"] is True
                assert [(w["i"], w["active"]) for w in d0["ws"]] == [(1, True), (3, False)]
                assert ops._watch_subs == 1

                # Select window 3 -> immediate `message` push.
                r_sel = await _fetch(
                    base + "/api/tmux/select",
                    method="POST",
                    headers={"Content-Type": "application/json", **_FETCH},
                    body=json.dumps({"i": 3}).encode(),
                )
                assert r_sel.code == 200 and json.loads(r_sel.body) == {"ok": True}
                ev1 = await _read_sse_event()
                assert ev1.event == "message"
                d1 = json.loads(ev1.data)
                assert d1["type"] == "windows" and d1["ok"] is True
                assert [(w["i"], w["active"]) for w in d1["ws"]] == [(1, False), (3, True)]

                # Compact windows -> immediate `message` push with renumbered [1, 2].
                r_cmp = await _fetch(base + "/api/tmux/compact", method="POST", headers=_FETCH, body=b"{}")
                assert r_cmp.code == 200 and json.loads(r_cmp.body) == {"ok": True}
                ev2 = await _read_sse_event()
                assert ev2.event == "message"
                d2 = json.loads(ev2.data)
                assert d2["type"] == "windows" and d2["ok"] is True
                assert [w["i"] for w in d2["ws"]] == [1, 2]
            finally:
                writer.close()
                await writer.wait_closed()

            # Server detects closed connection and decrements subscriber count to 0.
            deadline = time.monotonic() + _TIMEOUT
            while ops._watch_subs != 0 and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert ops._watch_subs == 0

    asyncio.run(run())


def test_isolated_tmux_wait_for_realtime_watch_latency_and_zero_orphans(tmp_path: Path) -> None:
    """Real isolated tmux wait-for -S mp_ws_tmux wakes /api/tmux/watch in < 500ms and leaves zero orphans."""
    import shutil
    import tempfile
    from mpcore.watch import SseParser

    socket = f"mp-w-{secrets.token_hex(3)}"
    # Keep TMUX_TMPDIR short so the Unix domain socket path stays under macOS's 104-byte sun_path limit.
    tmux_tmpdir = Path(tempfile.mkdtemp(prefix="mpw-", dir="/tmp"))
    tmux_env = {**os.environ, "TMUX_TMPDIR": str(tmux_tmpdir)}
    tmux_env.pop("TMUX", None)

    def _iso_tmux(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([_TMUX, "-L", socket, *args], capture_output=True, text=True, timeout=10, env=tmux_env)

    def _wait_for_pids() -> list[int]:
        ps = subprocess.run(["/bin/ps", "-Ao", "pid=,command="], capture_output=True, text=True, timeout=5)
        pids = []
        for line in ps.stdout.splitlines():
            if socket in line and "wait-for" in line and "mp_ws_tmux" in line:
                tok = line.strip().split(None, 1)[0]
                if tok.isdigit():
                    pids.append(int(tok))
        return pids

    start = _iso_tmux("-f", "/dev/null", "new-session", "-d", "-s", "code", "-n", "win-a", "/bin/sh")
    assert start.returncode == 0, start.stderr
    try:
        cfg = _make_config(tmp_path, use_tmux=True)
        cfg = cfg.model_copy(update={"tmux_socket": socket})
        ops = TmuxWorkspaceOps(cfg, TerminalService(cfg), tmux_bin=_TMUX, tmux_tmpdir=tmux_tmpdir)

        async def run() -> None:
            app = create_workspace_app(cfg, tmux_ops=ops)
            async with _Serve(app) as base:
                port = int(base.rsplit(":", 1)[1])
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                parser = SseParser()
                events: list[Any] = []
                try:
                    writer.write(
                        b"GET /api/tmux/watch HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Sec-Fetch-Site: same-origin\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                    )
                    await writer.drain()
                    header_buf = b""
                    while b"\r\n\r\n" not in header_buf:
                        header_buf += await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                    head, rest = header_buf.split(b"\r\n\r\n", 1)
                    is_chunked = "transfer-encoding: chunked" in head.decode("latin1").lower()
                    raw_buf = bytearray(rest)

                    async def _next_event() -> Any:
                        while not events:
                            if is_chunked:
                                while b"\r\n" not in raw_buf:
                                    more = await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                                    assert more
                                    raw_buf.extend(more)
                                crlf = raw_buf.index(b"\r\n")
                                size = int(raw_buf[:crlf].split(b";", 1)[0], 16)
                                del raw_buf[:crlf + 2]
                                while len(raw_buf) < size + 2:
                                    more = await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                                    assert more
                                    raw_buf.extend(more)
                                chunk = bytes(raw_buf[:size])
                                del raw_buf[:size + 2]
                                events.extend(parser.feed(chunk))
                            else:
                                chunk = bytes(raw_buf) if raw_buf else await asyncio.wait_for(reader.read(4096), _TIMEOUT)
                                raw_buf.clear()
                                assert chunk
                                events.extend(parser.feed(chunk))
                        return events.pop(0)

                    ev0 = await _next_event()
                    assert ev0.event == "watch_sync"
                    assert [w["name"] for w in json.loads(ev0.data)["ws"]] == ["win-a"]

                    # Wait until the watcher's tmux wait-for subprocess is live.
                    deadline = time.monotonic() + 3.0
                    while not _wait_for_pids() and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)
                    assert _wait_for_pids(), "watcher must spawn tmux wait-for mp_ws_tmux"

                    # Mutate tmux directly and signal mp_ws_tmux (simulating tmux hook) -> measure end-to-end latency.
                    assert _iso_tmux("new-window", "-t", "=code:", "-n", "win-b", "/bin/sh").returncode == 0
                    t0 = time.monotonic()
                    assert _iso_tmux("wait-for", "-S", "mp_ws_tmux").returncode == 0
                    ev1 = await _next_event()
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    assert ev1.event == "message"
                    d1 = json.loads(ev1.data)
                    assert d1["type"] == "windows" and d1["ok"] is True
                    assert [w["name"] for w in d1["ws"]] == ["win-a", "win-b"]
                    assert elapsed_ms < 500.0, f"wait-for wakeup took {elapsed_ms:.1f}ms (>= 500ms)"
                finally:
                    writer.close()
                    await writer.wait_closed()

        asyncio.run(run())

        # After close_workspace_app -> ops.close(), zero orphan tmux wait-for processes may remain.
        deadline = time.monotonic() + 2.0
        while _wait_for_pids() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _wait_for_pids() == [], f"orphan wait-for processes remain: {_wait_for_pids()}"
    finally:
        _iso_tmux("kill-server")
        shutil.rmtree(tmux_tmpdir, ignore_errors=True)


def test_tmux_bell_health_reports_missing_hooks_when_url_is_already_set(capsys):
    url = "http://127.0.0.1:12345/api/push/bell"
    calls = []
    table = ["alert-bell[0] refresh-menubar\nalert-bell[80] wait-for -S mp_ws_tmux\n"]

    def run(argv):
        calls.append(argv)
        text = url if argv[3] == "show-options" else table[0]
        return ProcessResult(argv=argv, returncode=0, stdout=text.encode(), stderr=b"", timed_out=False, duration_ms=0.0)

    assert verify_tmux_bell_hooks("isolated-test", runner=run) == (False, ["alert-bell[1]"])
    assert assert_tmux_bell_url("isolated-test", url, runner=run, check_hooks=True) is False
    assert "[workspace] WARNING: missing tmux bell hooks on isolated-test: alert-bell[1]" in capsys.readouterr().err
    table[0] += "alert-bell[1] run-shell -b curl\n"
    assert verify_tmux_bell_hooks("isolated-test", runner=run) == (True, [])
    assert assert_tmux_bell_url("isolated-test", url, runner=run) is False
    assert [argv[3] for argv in calls] == ["show-hooks", "show-options", "show-hooks", "show-hooks", "show-options"]
