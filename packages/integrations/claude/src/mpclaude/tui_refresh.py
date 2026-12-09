"""Private Unix-socket refresh trigger for the claude-select workbench.

tmux hooks find the socket through the ``@claude-select-fzf`` session option
and send ``curl --unix-socket <path> --data-binary 'trigger(f12)' http://localhost/``.
Any request other than ``GET`` schedules a refresh; ``GET`` only reports which
UI owns the socket. The socket lives in a fresh ``0700`` directory, is itself
``0600``, and the directory is removed on stop.
"""

from __future__ import annotations

import asyncio
import http.client
import io
import os
import shutil
import tempfile
from collections.abc import Callable
from typing import Final

SOCK_DIR_ENV: Final = "CS_TUI_SOCK_DIR"
DEFAULT_SOCK_BASE_DIR: Final = "/tmp"
SOCK_NAME: Final = "f.sock"
STATUS_BODY: Final = b'{"ok":true,"ui":"textual"}\n'
TRIGGER_BODY: Final = b"ok\n"
ERROR_BODY: Final = b"error\n"

_MAX_HEAD_BYTES: Final = 8192
_MAX_BODY_BYTES: Final = 8192
_HEAD_TIMEOUT_S: Final = 1.0
_BODY_TIMEOUT_S: Final = 0.5
_IO_TIMEOUT_S: Final = 1.0


def _parse_head(raw_head: bytes) -> tuple[str, int]:
    """Return (method, bounded content length); unparseable heads count as a trigger."""
    method = "POST"
    content_len = 0
    if not raw_head:
        return method, content_len
    request_line, _, header_block = raw_head.partition(b"\r\n")
    parts = request_line.decode("latin-1").split()
    if parts:
        method = parts[0].upper()
    try:
        headers = http.client.parse_headers(io.BytesIO(header_block))
    except http.client.HTTPException:
        return method, content_len
    value = headers.get("Content-Length")
    if value is not None:
        try:
            content_len = max(0, min(_MAX_BODY_BYTES, int(value.strip())))
        except ValueError:
            content_len = 0
    return method, content_len


class RefreshSocketServer:
    """Owner-only HTTP-over-Unix-socket listener that turns hook requests into refresh triggers."""

    def __init__(
        self,
        on_trigger: Callable[[], None],
        sock_base_dir: str | None = None,
        *,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._on_trigger = on_trigger
        self._on_error = on_error
        self._sock_base_dir = sock_base_dir or os.environ.get(SOCK_DIR_ENV, DEFAULT_SOCK_BASE_DIR)
        self.sock_dir: str | None = None
        self.sock_path: str | None = None
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> str:
        """Create the private socket directory, bind the listener, and return the socket path."""
        os.makedirs(self._sock_base_dir, exist_ok=True)
        self.sock_dir = tempfile.mkdtemp(prefix="cs.", dir=self._sock_base_dir)
        os.chmod(self.sock_dir, 0o700)
        self.sock_path = os.path.join(self.sock_dir, SOCK_NAME)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_client, path=self.sock_path, limit=_MAX_HEAD_BYTES
            )
            os.chmod(self.sock_path, 0o600)
        except BaseException:
            await self.stop()
            raise
        return self.sock_path

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes:
        try:
            return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=_HEAD_TIMEOUT_S)
        except asyncio.IncompleteReadError as exc:
            return exc.partial
        except (asyncio.LimitOverrunError, TimeoutError, ConnectionError):
            # Oversized, stalled, or reset heads are still a request on a private socket.
            return b""

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        method, content_len = _parse_head(await self._read_head(reader))
        status = "200 OK"
        try:
            if content_len > 0:
                try:
                    await asyncio.wait_for(reader.readexactly(content_len), timeout=_BODY_TIMEOUT_S)
                except (asyncio.IncompleteReadError, TimeoutError, ConnectionError):
                    # A short or late body does not change what the request asks for.
                    pass
            if method == "GET":
                body, ctype = STATUS_BODY, "application/json"
            else:
                body, ctype = TRIGGER_BODY, "text/plain"
                try:
                    self._on_trigger()
                except Exception as exc:
                    status, body = "500 Internal Server Error", ERROR_BODY
                    if self._on_error is None:
                        raise
                    self._on_error(exc)
            head = (
                f"HTTP/1.1 {status}\r\n"
                f"Content-Type: {ctype}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(head + body)
            try:
                await asyncio.wait_for(writer.drain(), timeout=_IO_TIMEOUT_S)
            except (TimeoutError, ConnectionError):
                # The sender (curl --max-time 1) may already have hung up.
                pass
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=_IO_TIMEOUT_S)
            except (TimeoutError, ConnectionError):
                pass

    async def stop(self) -> None:
        """Close the listener (bounded wait) and remove the private socket directory."""
        server, self._server = self._server, None
        if server is not None:
            server.close()
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=_IO_TIMEOUT_S)
            except TimeoutError:
                # Lingering client handlers finish on their own; the files go regardless.
                pass
        self.cleanup_files()

    def cleanup_files(self) -> None:
        """Synchronously remove the socket directory created by start(); idempotent."""
        sock_dir, self.sock_dir, self.sock_path = self.sock_dir, None, None
        if sock_dir:
            try:
                shutil.rmtree(sock_dir)
            except FileNotFoundError:
                pass
