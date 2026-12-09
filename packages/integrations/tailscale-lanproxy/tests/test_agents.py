"""Isolated tests for tailscale_lanproxy socks_forward LaunchAgent helper."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import struct
import threading
import urllib.request

import pytest

from tailscale_lanproxy.socks_forward import (
    ForwardTarget,
    SocksWebForwardServer,
    main as socks_main,
    open_socks5_tunnel,
    parse_forward_host,
)


def test_parse_forward_host_strict_rules() -> None:
    aliases = {
        "router": ForwardTarget("192.168.10.1", 80),
        "panel": ForwardTarget("10.0.0.9", 8006, use_tls=True),
    }

    assert parse_forward_host("router.localhost:8899", aliases=aliases) == ForwardTarget("192.168.10.1", 80, False)
    assert parse_forward_host("PANEL.LOCALHOST", aliases=aliases) == ForwardTarget("10.0.0.9", 8006, True)
    assert parse_forward_host("d-2-5.localhost:8899") == ForwardTarget("192.168.2.5", 80, False)
    assert parse_forward_host("d-2-5-p9000.localhost:8899") == ForwardTarget("192.168.2.5", 9000, False)
    assert parse_forward_host("d-10-0-0-3-p8443-tls.localhost") == ForwardTarget("10.0.0.3", 8443, True, tls_verify=False)
    assert parse_forward_host("d-100-64-0-1.localhost") == ForwardTarget("100.64.0.1", 80, False)
    assert parse_forward_host("d-100-127-255-254-p8080-tls.localhost") == ForwardTarget(
        "100.127.255.254", 8080, True, tls_verify=False
    )
    assert parse_forward_host("d-172-16-0-1.localhost") == ForwardTarget("172.16.0.1", 80, False)
    assert parse_forward_host("d-172-31-255-254-p8080.localhost") == ForwardTarget("172.31.255.254", 8080, False)

    for bad in (
        "",
        "127.0.0.1:8899",
        "router.example.com",
        "a.b.localhost",
        "d-2-256.localhost",
        "d-2-05.localhost",
        "d-10-0-3.localhost",
        "d-2-5-p0.localhost",
        "d-2-5-p080.localhost",
        "d-2-5-p70000.localhost",
        "d-2-5.localhost:08899",
        "d-2-5.localhost:99999",
        "unknown.localhost:8899",
        "d-2-5.localhost\r\nX-Injected: 1",
        # Wildcard SSRF targets (loopback, metadata link-local, public IPs, non-RFC1918/non-CGNAT)
        "d-127-0-0-1.localhost",
        "d-127-0-0-1-p8080.localhost",
        "d-169-254-169-254.localhost",
        "d-8-8-8-8.localhost",
        "d-1-1-1-1-p443-tls.localhost",
        "d-172-15-0-1.localhost",
        "d-172-32-0-1.localhost",
        "d-100-63-255-255.localhost",
        "d-100-128-0-1.localhost",
        "d-0-0-0-0.localhost",
    ):
        assert parse_forward_host(bad, aliases=aliases) is None, f"Expected None for {bad!r}"


class _MockSocks5Server:
    """Minimal RFC 1928 loopback SOCKS5 server redirecting approved test targets to a local backend."""

    def __init__(self, redirect_map: dict[tuple[str, int], tuple[str, int]]) -> None:
        self._redirect_map = redirect_map
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self.requests: list[tuple[str, int]] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    @staticmethod
    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = conn.recv(n - len(out))
            if not chunk:
                raise OSError("EOF")
            out.extend(chunk)
        return bytes(out)

    def _handle_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            ver, nmethods = self._recv_exact(client, 2)
            assert ver == 5
            methods = self._recv_exact(client, nmethods)
            assert 0 in methods
            client.sendall(b"\x05\x00")

            ver, cmd, _rsv, atyp = self._recv_exact(client, 4)
            assert ver == 5 and cmd == 1
            if atyp == 1:
                host = socket.inet_ntoa(self._recv_exact(client, 4))
            elif atyp == 3:
                ln = self._recv_exact(client, 1)[0]
                host = self._recv_exact(client, ln).decode("ascii")
            else:
                client.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = struct.unpack("!H", self._recv_exact(client, 2))[0]
            self.requests.append((host, port))

            dest = self._redirect_map.get((host, port))
            if dest is None:
                client.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                return

            upstream = socket.create_connection(dest, timeout=5.0)
            client.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", dest[1]))

            def pump(src: socket.socket, dst: socket.socket) -> None:
                try:
                    while data := src.recv(65536):
                        dst.sendall(data)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t1 = threading.Thread(target=pump, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=pump, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        except OSError:
            pass
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


def _raw_http_exchange(port: int, payload: bytes, *, timeout: float = 3.0) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(65536)
            except TimeoutError:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


def test_socks_web_forward_end_to_end_http_and_websocket() -> None:
    class _EchoHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if (self.headers.get("Upgrade") or "").lower() == "websocket":
                if self.path == "/ws-reject":
                    # Keep-alive refusal: upstream does NOT close, so only a non-pumping forwarder closes promptly.
                    body = b"forbidden-upgrade"
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    self.close_connection = False
                    return
                self.connection.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\n"
                    b"Connection: Upgrade\r\n\r\n"
                )
                msg = self.connection.recv(64)
                self.connection.sendall(b"echo:" + msg)
                self.close_connection = True
                return
            payload = json.dumps({"path": self.path, "host": self.headers.get("Host")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True

        def do_POST(self) -> None:
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                chunks: list[bytes] = []
                while True:
                    line = self.rfile.readline()
                    size = int(line.split(b";", 1)[0].strip(), 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.read(2)
                body = b"".join(chunks)
            else:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

    backend = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
    backend_port = backend.server_address[1]
    backend_thread = threading.Thread(target=backend.serve_forever, daemon=True)
    backend_thread.start()

    socks = _MockSocks5Server({("192.168.2.5", 9000): ("127.0.0.1", backend_port)})
    forwarder = SocksWebForwardServer(
        listen_port=0,
        socks_host="127.0.0.1",
        socks_port=socks.port,
        aliases={"demo": ForwardTarget("192.168.2.5", 9000)},
        connect_timeout_s=5.0,
        idle_timeout_s=5.0,
    )
    fwd_port = forwarder.server_address[1]
    fwd_thread = threading.Thread(target=forwarder.serve_forever, daemon=True)
    fwd_thread.start()

    try:
        # Direct HTTP GET via alias subdomain.
        req = urllib.request.Request(
            f"http://127.0.0.1:{fwd_port}/api/ping?x=1",
            headers={"Host": f"demo.localhost:{fwd_port}"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
        assert data == {"path": "/api/ping?x=1", "host": "192.168.2.5:9000"}

        # HTTP POST via d-A-B-pPORT wildcard subdomain.
        post_req = urllib.request.Request(
            f"http://127.0.0.1:{fwd_port}/echo",
            data=b"hello-world",
            headers={"Host": f"d-2-5-p9000.localhost:{fwd_port}", "Content-Type": "text/plain"},
            method="POST",
        )
        with urllib.request.urlopen(post_req, timeout=5.0) as resp:
            assert resp.status == 200
            assert resp.read() == b"hello-world"

        # Invalid host header fails closed with HTTP 400.
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{fwd_port}/",
            headers={"Host": "evil.example.com"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=5.0)
        try:
            assert exc_info.value.code == 400
        finally:
            exc_info.value.close()

        # Wildcard SSRF target (169.254.169.254) fails closed with HTTP 400 before SOCKS.
        ssrf_resp = _raw_http_exchange(
            fwd_port,
            b"GET /latest/meta-data/ HTTP/1.1\r\nHost: d-169-254-169-254.localhost\r\n\r\n",
        )
        assert ssrf_resp.startswith(b"HTTP/1.1 400")

        # Request smuggling: Content-Length + Transfer-Encoding must be rejected with 400.
        smuggle_resp = _raw_http_exchange(
            fwd_port,
            (
                f"POST /echo HTTP/1.1\r\n"
                f"Host: demo.localhost:{fwd_port}\r\n"
                f"Content-Length: 5\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n"
                f"0\r\n\r\n"
            ).encode("ascii"),
        )
        assert smuggle_resp.startswith(b"HTTP/1.1 400")

        # Obs-fold continuation header must be rejected with 400.
        obsfold_resp = _raw_http_exchange(
            fwd_port,
            (
                f"GET /api HTTP/1.1\r\n"
                f"Host: demo.localhost:{fwd_port}\r\n"
                f"X-Folded: part1\r\n"
                f" part2\r\n\r\n"
            ).encode("ascii"),
        )
        assert obsfold_resp.startswith(b"HTTP/1.1 400")

        # Chunked body missing trailing CRLF must be rejected with 400.
        bad_chunk_resp = _raw_http_exchange(
            fwd_port,
            (
                f"POST /echo HTTP/1.1\r\n"
                f"Host: demo.localhost:{fwd_port}\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n"
                f"4\r\nabcdXX0\r\n\r\n"
            ).encode("ascii"),
        )
        assert bad_chunk_resp.startswith(b"HTTP/1.1 400")

        # WebSocket Upgrade with pipelined client bytes sent alongside the upgrade request.
        with socket.create_connection(("127.0.0.1", fwd_port), timeout=5.0) as ws:
            ws.sendall(
                f"GET /ws HTTP/1.1\r\n"
                f"Host: demo.localhost:{fwd_port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
                f"pipelined-frame".encode("ascii")
            )
            received = b""
            while b"echo:pipelined-frame" not in received:
                chunk = ws.recv(4096)
                if not chunk:
                    break
                received += chunk
            assert received.startswith(b"HTTP/1.1 101")
            assert b"echo:pipelined-frame" in received

        # WebSocket Upgrade rejected by upstream (non-101) relays the response and closes promptly
        # without entering the bidirectional pump (EOF well before the 5 s idle timeout).
        with socket.create_connection(("127.0.0.1", fwd_port), timeout=2.0) as rej:
            rej.settimeout(2.0)
            rej.sendall(
                (
                    f"GET /ws-reject HTTP/1.1\r\n"
                    f"Host: demo.localhost:{fwd_port}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
            )
            ws_rej = b""
            while True:
                chunk = rej.recv(4096)  # TimeoutError here means the forwarder kept pumping.
                if not chunk:
                    break
                ws_rej += chunk
        assert ws_rej.startswith(b"HTTP/1.1 403")
        assert ws_rej.endswith(b"forbidden-upgrade")

        # Reject non-loopback SOCKS5 proxy host fail-closed.
        with pytest.raises(ValueError, match="loopback"):
            open_socks5_tunnel("192.168.1.1", 1055, ForwardTarget("192.168.2.5", 80))
    finally:
        forwarder.shutdown()
        forwarder.server_close()
        fwd_thread.join(timeout=2.0)
        socks.close()
        backend.shutdown()
        backend.server_close()
        backend_thread.join(timeout=2.0)


def test_socks_web_forward_client_idle_timeout_and_chunked_cumulative_cap() -> None:
    from io import BytesIO
    from tailscale_lanproxy.socks_forward import _relay_chunked_request_body

    # Cumulative chunked cap: two 6-byte chunks exceed a 10-byte limit even though each chunk <= 10.
    class _SinkSock:
        def __init__(self) -> None:
            self.sent = bytearray()

        def sendall(self, data: bytes) -> None:
            self.sent.extend(data)

    stream = BytesIO(b"6\r\n123456\r\n6\r\nabcdef\r\n0\r\n\r\n")
    with pytest.raises(ValueError, match="exceeds limit"):
        _relay_chunked_request_body(stream, _SinkSock(), max_bytes=10)  # type: ignore[arg-type]

    # Idle client connection closes after server idle_timeout_s rather than hanging forever.
    forwarder = SocksWebForwardServer(
        listen_port=0,
        socks_host="127.0.0.1",
        socks_port=1055,
        connect_timeout_s=1.0,
        idle_timeout_s=0.15,
    )
    fwd_port = forwarder.server_address[1]
    fwd_thread = threading.Thread(target=forwarder.serve_forever, daemon=True)
    fwd_thread.start()
    try:
        with socket.create_connection(("127.0.0.1", fwd_port), timeout=2.0) as idle_sock:
            idle_sock.settimeout(2.0)
            # Send incomplete request line and go silent; server must time out and close.
            idle_sock.sendall(b"GET /slow HTTP/1.1\r\n")
            data = idle_sock.recv(1024)
            assert data == b""
    finally:
        forwarder.shutdown()
        forwarder.server_close()
        fwd_thread.join(timeout=2.0)


def test_socks_forward_cli_dry_run(tmp_path: Path, capsys) -> None:
    aliases_file = tmp_path / "aliases.json"
    aliases_file.write_text(
        json.dumps({"router": {"host": "192.168.2.1", "port": 80, "use_tls": False}}),
        encoding="utf-8",
    )
    rc = socks_main(["--port", "8899", "--aliases-file", str(aliases_file), "--dry-run"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "aliases": ["router"],
        "listen": "127.0.0.1:8899",
        "socks_proxy": "127.0.0.1:1055",
    }
