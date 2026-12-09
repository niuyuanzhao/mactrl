"""Loopback fakes for voice tests: AIStudio2API speech, gateway Messages API, realtime WS, tmux, and a Claude inbox."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
from typing import Any

from mptranscripts.inbox import process_start

SPEECH_KEY = "fake-a2a-key-for-tests"
REALTIME_KEY = "fake-cpa-key-for-tests"


def tone_pcm(seconds: float = 0.5, freq: float = 440.0, rate: int = 24_000) -> bytes:
    """Return a non-silent PCM16 LE sine tone."""
    count = int(seconds * rate)
    return b"".join(struct.pack("<h", int(12_000 * math.sin(2 * math.pi * freq * i / rate))) for i in range(count))


def peak(pcm: bytes) -> int:
    """Return the maximum absolute PCM16 sample."""
    return max((abs(v) for (v,) in struct.iter_unpack("<h", pcm[: len(pcm) - len(pcm) % 2])), default=0)


class FakeUpstream:
    """One ThreadingHTTPServer serving /v1/audio/speech, /v1/audio/transcriptions, and /v1/messages."""

    def __init__(self, *, pcm: bytes, transcript: str = "status of alpha") -> None:
        self.pcm = pcm
        self.transcript = transcript
        self.requests: list[dict[str, Any]] = []
        self.brain_replies: list[dict[str, Any]] = []
        self.summary_replies: list[str] = []
        self.fail_speech = False
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                record = {"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body}
                upstream.requests.append(record)
                if self.path == "/v1/audio/speech":
                    if upstream.fail_speech:
                        return self._reply(503, b'{"error":"down"}', "application/json")
                    return self._reply(200, upstream.pcm, "application/octet-stream")
                if self.path == "/v1/audio/transcriptions":
                    return self._reply(200, json.dumps({"text": upstream.transcript}).encode(), "application/json")
                if self.path == "/v1/messages":
                    data = json.loads(body)
                    record["json"] = data
                    if "tools" in data:
                        reply = upstream.brain_replies.pop(0) if upstream.brain_replies else {
                            "content": [{"type": "text", "text": "Nothing else to do."}]}
                    else:
                        text = upstream.summary_replies.pop(0) if upstream.summary_replies else "Summary unavailable."
                        reply = {"content": [{"type": "text", "text": text}]}
                    return self._reply(200, json.dumps(reply).encode(), "application/json")
                return self._reply(404, b"{}", "application/json")

            def _reply(self, status: int, payload: bytes, ctype: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        """Return ``http://127.0.0.1:<port>``."""
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def paths(self) -> list[str]:
        """Return the request paths seen so far."""
        return [r["path"] for r in self.requests]

    def __enter__(self) -> FakeUpstream:
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class FakeRealtime:
    """Realtime WebSocket upstream: handshake, then one scripted audio + transcript reply per response.create."""

    def __init__(self, pcm: bytes) -> None:
        self.pcm = pcm
        self.received: list[dict[str, Any]] = []
        self.auth_headers: list[str] = []
        self.urls: list[str] = []
        self._server: Any = None

    async def _handler(self, ws: Any) -> None:
        import base64

        self.auth_headers.append(ws.request.headers.get("Authorization", ""))
        self.urls.append(ws.request.path)
        await ws.send(json.dumps({"type": "session.created"}))
        async for raw in ws:
            event = json.loads(raw)
            self.received.append(event)
            if event.get("type") == "session.update":
                await ws.send(json.dumps({"type": "session.updated"}))
            elif event.get("type") == "response.create":
                await ws.send(json.dumps({"type": "response.created"}))
                await ws.send(json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(self.pcm).decode()}))
                await ws.send(json.dumps({"type": "response.output_audio_transcript.delta", "delta": "alpha is "}))
                await ws.send(json.dumps({"type": "response.output_audio_transcript.delta", "delta": "running tests."}))
                await ws.send(json.dumps({"type": "response.done", "response": {"status": "completed"}}))

    async def start(self) -> int:
        """Start serving on an ephemeral loopback port and return it."""
        from websockets.asyncio.server import serve

        self._server = await serve(self._handler, "127.0.0.1", 0)
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Close the server and its connections."""
        self._server.close()
        await self._server.wait_closed()


@contextmanager
def private_tmux(command: str = "cat"):
    """Yield (socket name, pane id) for a disposable tmux server; kill it in ``finally``."""
    tmux = shutil.which("tmux")
    if tmux is None:
        raise RuntimeError("tmux is required for this test")
    name = f"mp-test-{secrets.token_hex(4)}"
    socket_path = ""
    try:
        subprocess.run([tmux, "-L", name, "-f", "/dev/null", "new-session", "-d", "-s", "voice", "-x", "160", "-y", "40", command],
                       check=True, timeout=10)
        socket_path, pane = subprocess.run(
            [tmux, "-L", name, "display-message", "-p", "-t", "voice:", "#{socket_path}\t#{pane_id}"],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip().split("\t")
        yield name, pane
    finally:
        subprocess.run([tmux, "-L", name, "kill-server"], capture_output=True, timeout=10)
        if socket_path and os.path.exists(socket_path):
            os.unlink(socket_path)


def tmux_set_sid(socket_name: str, pane: str, sid: str) -> None:
    """Tag a pane with ``@sid`` the way claude-select does."""
    subprocess.run(["tmux", "-L", socket_name, "set-option", "-p", "-t", pane, "@sid", sid], check=True, timeout=10)


def capture(socket_name: str, pane: str) -> str:
    """Return the visible pane text."""
    return subprocess.run(["tmux", "-L", socket_name, "capture-pane", "-p", "-t", pane],
                          check=True, capture_output=True, text=True, timeout=10).stdout


def write_session(claude_dir: Path, sid: str, *, name: str, cwd: str, status: str = "idle",
                  socket_path: str | None = None, pid: int | None = None) -> int:
    """Register a live Claude session row (this test process stands in for the Claude worker)."""
    pid = pid or os.getpid()
    sessions = claude_dir / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    row: dict[str, Any] = {"pid": pid, "sessionId": sid, "cwd": cwd, "name": name, "status": status, "kind": "interactive",
                           "permissionMode": "default"}
    if socket_path:
        row["messagingSocketPath"] = socket_path
    path = sessions / f"{pid}.json"
    path.write_text(json.dumps(row), encoding="utf-8")
    path.chmod(0o600)
    return pid


class FakeInbox:
    """A Claude-style UDS inbox served by this process, with the registration key file."""

    def __init__(self, claude_dir: Path, sid: str, *, name: str, cwd: str) -> None:
        self.dir = tempfile.mkdtemp(prefix="mpv-", dir="/tmp")
        self.path = os.path.join(self.dir, "inbox.sock")
        self.token = secrets.token_hex(8)
        self.frames: list[bytes] = []
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.path)
        self._sock.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        pid = write_session(claude_dir, sid, name=name, cwd=cwd, socket_path=self.path)
        import hashlib

        key = claude_dir / "sessions" / f"{pid}.{hashlib.sha256(self.path.encode()).hexdigest()}.key"
        key.write_text(json.dumps({"pid": pid, "procStart": process_start(pid), "peerToken": self.token}), encoding="utf-8")
        key.chmod(0o600)

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                chunks = []
                while chunk := conn.recv(65536):
                    chunks.append(chunk)
                self.frames.append(b"".join(chunks))

    def close(self) -> None:
        """Stop accepting and remove the socket directory."""
        self._sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)


async def wait_for(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> None:
    """Poll ``predicate`` until true or fail."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(interval)
