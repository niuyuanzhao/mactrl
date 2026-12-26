"""Shared isolated sandbox-exec loopback probe lifecycle for signed CLI runtime sampling."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
import gzip
from http.server import BaseHTTPRequestHandler
import io
import json
import os
from pathlib import Path
import shutil
import socket
from socketserver import TCPServer
import tempfile
from threading import Event, Thread
from time import monotonic
from typing import Any
import zlib

from mpcore.fs import sha256_hex

SAMPLE_LIMIT = 4 * 1024 * 1024
TMP_ROOT = "/private/tmp"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
ISOLATED_ENV: dict[str, str] = {
    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    "SHELL": "/bin/zsh",
    "LANG": "en_US.UTF-8",
    "TERM": "dumb",
}
INVALID_SAMPLE_ERRORS = (LookupError, TypeError, ValueError, AttributeError, RecursionError)

AuthCheck = Callable[[str, Mapping[str, Any]], bool]
ReplyHandler = Callable[[str, str, bytes], tuple[int, str, bytes]]


def decode_json_payload(payload: bytes, *, limit: int = SAMPLE_LIMIT, oversized_message: str) -> Any:
    """Decompress optional gzip with a hard size cap and decode JSON."""
    if payload.startswith(b"\x1f\x8b"):
        with gzip.open(io.BytesIO(payload)) as stream:
            payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError(oversized_message)
    return json.loads(payload)


def require_binary_unchanged(binary: Path, stamp: os.stat_result, error_type: type[Exception], message: str) -> None:
    """Raise ``error_type(message)`` if ``binary`` was replaced or touched since ``stamp``."""
    current = binary.stat()
    if not os.path.samestat(stamp, current) or stamp.st_ctime_ns != current.st_ctime_ns:
        raise error_type(message)


@contextmanager
def pin_signed_binary(
    binary: Path, digest: str, *, name: str, prefix: str, signer: str, tmp_root: str,
    runner: Callable[..., Any], error_type: type[Exception], changed_message: str, signature_message: str,
) -> Iterator[Path]:
    """Copy ``binary`` into a private temp dir, verify SHA-256 and strict offline Apple codesign."""
    with tempfile.TemporaryDirectory(dir=tmp_root, prefix=prefix) as stage:
        pinned = Path(stage) / name
        shutil.copyfile(binary, pinned)
        pinned.chmod(0o500)
        if sha256_hex(pinned.read_bytes()) != digest:
            raise error_type(changed_message)
        result = runner(
            [SANDBOX_EXEC, "-p", "(version 1)(allow default)(deny network*)",
             "/usr/bin/codesign", "--verify", "--strict", f"-R={signer}", str(pinned)],
            env=dict(ISOLATED_ENV, HOME=stage, TMPDIR=stage), cwd=stage, timeout=20,
        )
        if result.returncode != 0:
            raise error_type(signature_message)
        yield pinned


def run_isolated_probe(
    binary: Path, *, prefix: str, tmp_root: str, deadline: float, budget: float, limit: int,
    authorize: AuthCheck, reply: ReplyHandler, build_env: Callable[[str, int], dict[str, str]],
    build_argv: Callable[[Path], list[str]], runner: Callable[..., Any],
    error_type: type[Exception], timeout_message: str,
) -> tuple[Any, str, bool]:
    """Run one sandboxed child whose only network peer is an authenticated loopback HTTP receiver."""
    failures: list[None] = []
    active: socket.socket | None = None
    done = Event()

    class Receiver(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *args: Any) -> None:
            return  # Never log ephemeral credentials.

        def handle(self) -> None:
            nonlocal active
            active = self.connection
            try:
                if not done.is_set():
                    super().handle()
            except OSError:
                failures.append(None)
            finally:
                active = None

        def do_POST(self) -> None:
            if done.is_set():
                return
            if not authorize(self.path, self.headers):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= limit:
                    raise ValueError
                payload = self.rfile.read(size)
                if len(payload) != size:
                    raise ValueError
                status, kind, data = reply(home, self.path, payload)
            except (*INVALID_SAMPLE_ERRORS, OSError, EOFError, zlib.error):
                failures.append(None)
                self.send_error(400)
                return
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with tempfile.TemporaryDirectory(dir=tmp_root, prefix=prefix) as home, TCPServer(("127.0.0.1", 0), Receiver) as server:
        work = Path(home) / "work"
        work.mkdir()
        port = server.server_address[1]
        env = dict(ISOLATED_ENV, HOME=home, TMPDIR=home, **build_env(home, port))
        policy = (
            '(version 1)(deny default)(import "system.sb")(deny network*)'
            f'(allow process-exec file-map-executable (literal "{binary}"))'
            f'(allow file-read* (literal "{binary}") (literal "/bin/zsh") (literal "/private/etc/hosts"))'
            f'(allow file-read* file-write* (subpath "{home}"))'
            '(allow file-write* (literal "/dev/null"))(allow sysctl-read)'
            '(allow network-bind network-inbound (local ip "localhost:*"))'
            f'(allow network-outbound (remote ip "localhost:{port}"))'
        )
        server.timeout = 0.05

        def receive() -> None:
            while not done.is_set():
                server.handle_request()

        timeout = min(budget, deadline - monotonic())
        if timeout <= 0.0:
            raise error_type(timeout_message)
        worker = Thread(target=receive, daemon=True)
        worker.start()
        try:
            proc = runner(
                [SANDBOX_EXEC, "-p", policy, str(binary), *build_argv(binary)],
                env=env, cwd=work, timeout=timeout, max_output_bytes=65536,
            )
        finally:
            done.set()
            if (connection := active) is not None:
                with suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)
            worker.join(timeout=2.5)
        if proc.timed_out or worker.is_alive():
            raise error_type(timeout_message)
        return proc, home, bool(failures)
