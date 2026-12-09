"""Loopback subdomain HTTP and WebSocket forwarder through a local SOCKS5 proxy."""

from __future__ import annotations

import argparse
import hashlib
import html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
import select
import socket
import ssl
import sys
from typing import Any

_WILD_SUBDOMAIN = re.compile(
    r"^d-(\d{1,3})-(\d{1,3})(?:-(\d{1,3})-(\d{1,3}))?(?:-p(\d{1,5}))?(-tls)?$"
)
_ALIAS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HOST_HEADER = re.compile(r"^([a-z0-9-]+)\.localhost(?::(\d{1,5}))?$", re.ASCII)
_INDEX_HOST = re.compile(r"^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?$", re.ASCII)
_CERT_PIN = re.compile(r"[0-9a-f]{64}", re.ASCII)
_RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)
_MAX_HEADER_BYTES = 65536
_BODY_IDLE_TIMEOUT_S = 300.0
_MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ForwardTarget:
    """Validated upstream destination reachable via the loopback SOCKS5 proxy."""

    host: str
    port: int
    use_tls: bool = False
    tls_verify: bool = True
    tls_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not self.host or any(ord(c) <= 0x20 or ord(c) >= 0x7F for c in self.host):
            raise ValueError("ForwardTarget.host must be a non-empty ASCII host.")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("ForwardTarget.port must be an integer in 1..65535.")
        if type(self.use_tls) is not bool or type(self.tls_verify) is not bool:
            raise ValueError("ForwardTarget.use_tls and tls_verify must be booleans.")
        if self.tls_sha256 is not None and not _CERT_PIN.fullmatch(self.tls_sha256):
            raise ValueError("ForwardTarget.tls_sha256 must be 64 lowercase hex digits.")
        if not self.use_tls and (self.tls_sha256 is not None or not self.tls_verify):
            raise ValueError("TLS options require use_tls.")


def _is_rfc1918_ipv4(ip_addr: ipaddress.IPv4Address) -> bool:
    return any(ip_addr in net for net in _RFC1918_NETWORKS)


def parse_forward_host(
    host_header: str,
    *,
    aliases: Mapping[str, ForwardTarget] = (),
) -> ForwardTarget | None:
    """Parse `<alias>.localhost[:port]` or private/CGNAT `d-A-B[-C-D][-pPORT][-tls].localhost[:port]` strictly."""
    if not isinstance(host_header, str):
        return None
    raw = host_header.strip().lower()
    if not raw or any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in raw):
        return None
    match = _HOST_HEADER.fullmatch(raw)
    if match is None:
        return None
    label, listen_port_text = match.group(1), match.group(2)
    if listen_port_text is not None:
        if listen_port_text.startswith("0"):
            return None
        listen_port = int(listen_port_text)
        if not 1 <= listen_port <= 65535:
            return None

    alias_map: Mapping[str, ForwardTarget] = aliases if isinstance(aliases, Mapping) else {}
    if label in alias_map:
        target = alias_map[label]
        return target if isinstance(target, ForwardTarget) else None

    wild = _WILD_SUBDOMAIN.fullmatch(label)
    if wild is None:
        return None
    a_s, b_s, c_s, d_s, port_s, tls_flag = wild.groups()
    if c_s is None:
        octet_strs = ("192", "168", a_s, b_s)
    else:
        octet_strs = (a_s, b_s, c_s, d_s)
    octets: list[int] = []
    for part in octet_strs:
        if len(part) > 1 and part.startswith("0"):
            return None
        val = int(part)
        if not 0 <= val <= 255:
            return None
        octets.append(val)
    host_ip = ".".join(str(v) for v in octets)
    ip_addr = ipaddress.IPv4Address(host_ip)
    if not _is_rfc1918_ipv4(ip_addr):
        return None
    if port_s is not None:
        if port_s.startswith("0"):
            return None
        port = int(port_s)
    else:
        port = 80
    if not 1 <= port <= 65535:
        return None
    use_tls = bool(tls_flag)
    # Wildcard -tls targets ad-hoc LAN/tailnet devices whose certificates are self-signed.
    return ForwardTarget(host=host_ip, port=port, use_tls=use_tls, tls_verify=not use_tls)


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise OSError("Unexpected EOF during SOCKS5 handshake.")
        buf.extend(chunk)
    return bytes(buf)


def _validate_loopback_proxy(socks_host: str, socks_port: int) -> tuple[str, int]:
    if not isinstance(socks_host, str) or not socks_host.strip():
        raise ValueError("socks_host must be a loopback address.")
    if type(socks_port) is not int or not 1 <= socks_port <= 65535:
        raise ValueError("socks_port must be an integer in 1..65535.")
    normalized = socks_host.strip().lower()
    if normalized != "localhost":
        try:
            addr = ipaddress.ip_address(normalized)
        except ValueError as exc:
            raise ValueError("socks_host must be a loopback address.") from exc
        if not addr.is_loopback:
            raise ValueError("socks_host must be a loopback address.")
    return socks_host.strip(), socks_port


def open_socks5_tunnel(
    socks_host: str,
    socks_port: int,
    target: ForwardTarget,
    *,
    timeout_s: float = 10.0,
    ssl_context: ssl.SSLContext | None = None,
) -> socket.socket:
    """Open an RFC 1928 no-auth SOCKS5 TCP tunnel to target, optionally wrapping it in TLS."""
    proxy_host, proxy_port = _validate_loopback_proxy(socks_host, socks_port)
    if not isinstance(target, ForwardTarget):
        raise TypeError("target must be a ForwardTarget.")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        raise ValueError("timeout_s must be positive.")

    sock = socket.create_connection((proxy_host, proxy_port), timeout=float(timeout_s))
    try:
        sock.settimeout(float(timeout_s))
        sock.sendall(b"\x05\x01\x00")
        greeting = _recv_exact(sock, 2)
        if greeting != b"\x05\x00":
            raise OSError(f"SOCKS5 auth negotiation failed: {greeting!r}")

        try:
            ip = ipaddress.ip_address(target.host)
        except ValueError:
            encoded_host = target.host.encode("ascii")
            if not encoded_host or len(encoded_host) > 255:
                raise ValueError("SOCKS5 domain name must be 1..255 ASCII bytes.")
            addr_payload = b"\x03" + bytes([len(encoded_host)]) + encoded_host
        else:
            atyp = b"\x01" if ip.version == 4 else b"\x04"
            addr_payload = atyp + ip.packed

        request = b"\x05\x01\x00" + addr_payload + target.port.to_bytes(2, "big")
        sock.sendall(request)

        reply_head = _recv_exact(sock, 4)
        if reply_head[0] != 5 or reply_head[1] != 0:
            raise OSError(f"SOCKS5 CONNECT failed with reply code {reply_head[1]}")
        reply_atyp = reply_head[3]
        if reply_atyp == 1:
            _recv_exact(sock, 4 + 2)
        elif reply_atyp == 4:
            _recv_exact(sock, 16 + 2)
        elif reply_atyp == 3:
            domain_len = _recv_exact(sock, 1)[0]
            _recv_exact(sock, domain_len + 2)
        else:
            raise OSError(f"SOCKS5 unsupported bind address type: {reply_atyp}")

        if target.use_tls:
            sock = _wrap_tls(sock, target, ssl_context)
        return sock
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise


def _wrap_tls(sock: socket.socket, target: ForwardTarget, ssl_context: ssl.SSLContext | None) -> ssl.SSLSocket:
    """Wrap an upstream tunnel in TLS: CA verification by default, an exact certificate pin, or an explicit opt-out.

    Internal panels often serve self-signed certificates that cannot chain; a pin
    authenticates them, and `tls_verify=False` must be declared per alias.
    """
    if target.tls_sha256 is None and target.tls_verify:
        ctx = ssl_context if ssl_context is not None else ssl.create_default_context()
        return ctx.wrap_socket(sock, server_hostname=target.host)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    wrapped = ctx.wrap_socket(sock, server_hostname=target.host)
    if target.tls_sha256 is not None:
        presented = hashlib.sha256(wrapped.getpeercert(binary_form=True) or b"").hexdigest()
        if presented != target.tls_sha256:
            wrapped.close()
            raise OSError("Upstream TLS certificate does not match the configured pin.")
    return wrapped


def _close_socket_quietly(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _recv_upstream_chunk(upstream: socket.socket) -> bytes:
    try:
        return upstream.recv(65536)
    except ssl.SSLError:
        return b""


def _has_crlf(text: str) -> bool:
    return "\r" in text or "\n" in text


def _relay_chunked_request_body(
    src: Any,
    upstream: socket.socket,
    *,
    max_bytes: int = _MAX_REQUEST_BODY_BYTES,
) -> None:
    total = 0
    while True:
        line = src.readline(65537)
        if not line.endswith(b"\r\n"):
            raise ValueError("Malformed chunk size line.")
        size_text = line.split(b";", 1)[0].strip()
        if not size_text or any(b not in b"0123456789abcdefABCDEF" for b in size_text):
            raise ValueError("Invalid chunk size.")
        size = int(size_text, 16)
        if size < 0 or size > max_bytes or total + size > max_bytes:
            raise ValueError("Chunked request body exceeds limit.")
        upstream.sendall(line)
        if size == 0:
            trailer_bytes = 0
            while True:
                trailer = src.readline(65537)
                if not trailer.endswith(b"\r\n"):
                    raise ValueError("Malformed chunked trailer.")
                trailer_bytes += len(trailer)
                if trailer_bytes > _MAX_HEADER_BYTES:
                    raise ValueError("Chunked trailer exceeds limit.")
                upstream.sendall(trailer)
                if trailer == b"\r\n":
                    return
        payload = src.read(size + 2)
        if len(payload) != size + 2:
            raise ValueError("Truncated chunk payload.")
        if not payload.endswith(b"\r\n"):
            raise ValueError("Chunk payload missing trailing CRLF.")
        total += size
        upstream.sendall(payload)


def _drain_rfile_buffered(rfile: Any, conn: socket.socket) -> bytes:
    """Drain any bytes already buffered in rfile (or ready in the client socket) without blocking."""
    chunks: list[bytes] = []
    old_timeout = conn.gettimeout()
    conn.setblocking(False)
    try:
        while True:
            try:
                chunk = rfile.read1(65536) if hasattr(rfile, "read1") else rfile.read(65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        conn.settimeout(old_timeout)
    return b"".join(chunks)


def _is_101_switching_protocols(handshake_head: bytes) -> bool:
    status_line = handshake_head.split(b"\r\n", 1)[0]
    parts = status_line.split(b" ", 2)
    return len(parts) >= 2 and parts[0].startswith(b"HTTP/1.") and parts[1] == b"101"


def _response_content_length(handshake_head: bytes) -> int | None:
    values: list[bytes] = []
    for line in handshake_head.split(b"\r\n")[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"content-length":
            values.append(value.strip())
    if len(values) != 1 or not values[0].isdigit():
        return None
    return int(values[0])


def _relay_non_upgrade_response(
    handshake: bytes,
    sep: int,
    upstream: socket.socket,
    client_sock: socket.socket,
) -> None:
    """Relay a refused (non-101) upgrade response to the client, bounded by Content-Length when present."""
    head = handshake[:sep]
    remainder = handshake[sep + 4 :]
    content_length = _response_content_length(head)
    if content_length is None:
        client_sock.sendall(handshake)
        while True:
            chunk = _recv_upstream_chunk(upstream)
            if not chunk:
                return
            client_sock.sendall(chunk)
    client_sock.sendall(head + b"\r\n\r\n" + remainder[:content_length])
    remaining = content_length - len(remainder)
    while remaining > 0:
        chunk = _recv_upstream_chunk(upstream)
        if not chunk:
            return
        client_sock.sendall(chunk[:remaining])
        remaining -= len(chunk)


def _bidirectional_pump(
    client_sock: socket.socket,
    upstream_sock: socket.socket,
    *,
    use_tls: bool,
    idle_timeout_s: float,
) -> None:
    sockets = [client_sock, upstream_sock]
    while True:
        if use_tls and hasattr(upstream_sock, "pending"):
            while upstream_sock.pending():
                data = upstream_sock.recv(65536)
                if not data:
                    return
                client_sock.sendall(data)
        readable, _, _ = select.select(sockets, [], [], idle_timeout_s)
        if not readable:
            return
        for ready in readable:
            try:
                data = ready.recv(65536)
            except ssl.SSLWantReadError:
                continue
            if not data:
                return
            peer = upstream_sock if ready is client_sock else client_sock
            peer.sendall(data)


class _SocksForwardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "tailscale-lanproxy-socks-forward"

    def setup(self) -> None:
        srv: SocksWebForwardServer = self.server  # type: ignore[assignment]
        self.timeout = srv.idle_timeout_s
        super().setup()
        self.connection.settimeout(srv.idle_timeout_s)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        safe_message = (
            message.encode("ascii", "replace").decode("ascii") if message is not None else None
        )
        try:
            super().send_error(code, safe_message, explain)
        except OSError:
            self.close_connection = True

    def _validate_request_framing(self) -> str | None:
        if _has_crlf(self.command) or _has_crlf(self.path):
            return "Invalid control characters in request line"
        if getattr(self.headers, "defects", None):
            return "Malformed request headers"
        has_cl = False
        has_te = False
        for key, value in self.headers.items():
            if not key or _has_crlf(key) or _has_crlf(value):
                return "Invalid control characters or obs-fold in headers"
            lower = key.lower()
            if lower == "content-length":
                has_cl = True
            elif lower == "transfer-encoding":
                has_te = True
        if has_cl and has_te:
            return "Conflicting Content-Length and Transfer-Encoding headers"
        return None

    def _is_websocket_upgrade(self) -> bool:
        upgrade = (self.headers.get("Upgrade") or "").strip().lower()
        connection = (self.headers.get("Connection") or "").lower()
        return upgrade == "websocket" and "upgrade" in connection

    def _forward_websocket(self, target: ForwardTarget, host_header: str) -> None:
        srv: SocksWebForwardServer = self.server  # type: ignore[assignment]
        try:
            upstream = open_socks5_tunnel(
                srv.socks_host,
                srv.socks_port,
                target,
                timeout_s=srv.connect_timeout_s,
                ssl_context=srv.ssl_context,
            )
        except OSError as exc:
            self.send_error(502, f"SOCKS5 upstream error: {exc}")
            self.close_connection = True
            return

        try:
            upstream.settimeout(srv.connect_timeout_s)
            lines = [f"{self.command} {self.path} HTTP/1.1"]
            for key, value in self.headers.items():
                if key.lower() == "host":
                    continue
                lines.append(f"{key}: {value}")
            lines.append(f"Host: {host_header}")
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin1"))

            handshake = bytearray()
            while b"\r\n\r\n" not in handshake:
                if len(handshake) >= _MAX_HEADER_BYTES:
                    self.send_error(502, "Upstream WebSocket handshake header too large")
                    return
                chunk = upstream.recv(65536)
                if not chunk:
                    self.send_error(502, "Upstream closed during WebSocket handshake")
                    return
                handshake.extend(chunk)

            sep = handshake.find(b"\r\n\r\n")
            head_bytes = bytes(handshake[:sep])

            if not _is_101_switching_protocols(head_bytes):
                # Upstream refused the upgrade: relay its response and close without entering the pump.
                upstream.settimeout(srv.idle_timeout_s)
                _relay_non_upgrade_response(bytes(handshake), sep, upstream, self.connection)
                return

            self.connection.sendall(bytes(handshake))
            buffered = _drain_rfile_buffered(self.rfile, self.connection)
            if buffered:
                upstream.sendall(buffered)

            upstream.settimeout(srv.idle_timeout_s)
            _bidirectional_pump(
                self.connection,
                upstream,
                use_tls=target.use_tls,
                idle_timeout_s=srv.idle_timeout_s,
            )
        except OSError:
            pass
        finally:
            _close_socket_quietly(upstream)
            self.close_connection = True

    def _send_index(self) -> None:
        """List the configured aliases and the wildcard syntax for direct loopback visits."""
        srv: SocksWebForwardServer = self.server  # type: ignore[assignment]
        port = srv.server_address[1]
        rows = "".join(
            f"<li><a href='http://{html.escape(label)}.localhost:{port}/'>{html.escape(label)}</a> -&gt; "
            f"{html.escape(target.host)}:{target.port}{' (tls)' if target.use_tls else ''}</li>"
            for label, target in sorted(srv.aliases.items())
        )
        body = (
            f"<h3>socks-webforward</h3><p>Reach private web consoles by subdomain on port {port}:</p><ul>{rows}</ul>"
            f"<p>Wildcard: <code>http://d-2-5.localhost:{port}/</code> = 192.168.2.5, "
            f"<code>d-2-5-p9000</code> = 192.168.2.5:9000, <code>-tls</code> = HTTPS upstream.</p>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _forward_http(self) -> None:
        srv: SocksWebForwardServer = self.server  # type: ignore[assignment]
        framing_error = self._validate_request_framing()
        if framing_error is not None:
            self.send_error(400, framing_error)
            self.close_connection = True
            return

        host_header = (self.headers.get("Host") or "").strip().lower()
        if _INDEX_HOST.fullmatch(host_header):
            self._send_index()
            return
        target = parse_forward_host(host_header, aliases=srv.aliases)
        if target is None:
            host_match = _HOST_HEADER.fullmatch(host_header)
            if host_match is not None and _WILD_SUBDOMAIN.fullmatch(host_match.group(1)) is None:
                # Unknown alias under *.localhost serves the index page, matching legacy socks-webforward.
                self._send_index()
                return
            self.send_error(400, "Invalid or unmapped forward host")
            self.close_connection = True
            return

        host_ref = target.host if target.port == 80 else f"{target.host}:{target.port}"
        if self._is_websocket_upgrade():
            self._forward_websocket(target, host_ref)
            return

        chunked = "chunked" in (self.headers.get("Transfer-Encoding") or "").lower()
        body = b""
        if not chunked:
            cl_values = self.headers.get_all("Content-Length") or []
            if len(cl_values) > 1:
                self.send_error(400, "Duplicate Content-Length headers")
                self.close_connection = True
                return
            clen_raw = (cl_values[0] if cl_values else "0").strip()
            if not clen_raw.isdigit():
                self.send_error(400, "Invalid Content-Length")
                self.close_connection = True
                return
            clen = int(clen_raw)
            if clen < 0 or clen > _MAX_REQUEST_BODY_BYTES:
                self.send_error(413, "Request body exceeds limit")
                self.close_connection = True
                return
            if clen:
                body = self.rfile.read(clen)
                if len(body) != clen:
                    self.send_error(400, "Truncated request body")
                    self.close_connection = True
                    return

        try:
            upstream = open_socks5_tunnel(
                srv.socks_host,
                srv.socks_port,
                target,
                timeout_s=srv.connect_timeout_s,
                ssl_context=srv.ssl_context,
            )
        except OSError as exc:
            self.send_error(502, f"SOCKS5 upstream error: {exc}")
            self.close_connection = True
            return

        try:
            upstream.settimeout(srv.idle_timeout_s)
            lines = [f"{self.command} {self.path} HTTP/1.1"]
            for key, value in self.headers.items():
                if key.lower() in ("host", "connection", "proxy-connection"):
                    continue
                lines.append(f"{key}: {value}")
            lines.append(f"Host: {host_ref}")
            lines.append("Connection: close")
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin1") + body)
            if chunked:
                _relay_chunked_request_body(self.rfile, upstream)

            raw_head = bytearray()
            while b"\r\n\r\n" not in raw_head:
                if len(raw_head) >= _MAX_HEADER_BYTES:
                    self.send_error(502, "Upstream response headers too large")
                    return
                chunk = _recv_upstream_chunk(upstream)
                if not chunk:
                    break
                raw_head.extend(chunk)

            if not raw_head:
                self.send_error(502, "Empty upstream response")
                return

            sep = raw_head.find(b"\r\n\r\n")
            if sep < 0:
                self.wfile.write(bytes(raw_head))
                self.wfile.flush()
                return

            header_lines = bytes(raw_head[:sep]).decode("latin1").split("\r\n")
            rebuilt = [header_lines[0]] + [
                line for line in header_lines[1:] if not line.lower().startswith("connection:")
            ]
            rebuilt.append("Connection: close")
            self.wfile.write(("\r\n".join(rebuilt) + "\r\n\r\n").encode("latin1"))
            remainder = bytes(raw_head[sep + 4 :])
            if remainder:
                self.wfile.write(remainder)
            self.wfile.flush()

            while True:
                chunk = _recv_upstream_chunk(upstream)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except ValueError as exc:
            self.send_error(400, f"Malformed request body: {exc}")
        except OSError:
            pass
        finally:
            _close_socket_quietly(upstream)
            self.close_connection = True

    do_GET = _forward_http
    do_POST = _forward_http
    do_PUT = _forward_http
    do_DELETE = _forward_http
    do_HEAD = _forward_http
    do_OPTIONS = _forward_http
    do_PATCH = _forward_http


class SocksWebForwardServer(ThreadingHTTPServer):
    """Loopback-only HTTP/WebSocket forwarding server tunneling through a local SOCKS5 proxy."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        listen_port: int = 8899,
        *,
        socks_host: str = "127.0.0.1",
        socks_port: int = 1055,
        aliases: Mapping[str, ForwardTarget] | None = None,
        connect_timeout_s: float = 10.0,
        idle_timeout_s: float = _BODY_IDLE_TIMEOUT_S,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if type(listen_port) is not int or not 0 <= listen_port <= 65535:
            raise ValueError("listen_port must be an integer in 0..65535.")
        proxy_host, proxy_port = _validate_loopback_proxy(socks_host, socks_port)
        normalized_aliases: dict[str, ForwardTarget] = {}
        if aliases is not None:
            for key, value in aliases.items():
                label = key.strip().lower()
                if not _ALIAS_LABEL.fullmatch(label):
                    raise ValueError(f"Invalid alias label: {key!r}")
                if not isinstance(value, ForwardTarget):
                    raise TypeError("Alias values must be ForwardTarget instances.")
                normalized_aliases[label] = value
        self.socks_host = proxy_host
        self.socks_port = proxy_port
        self.aliases: Mapping[str, ForwardTarget] = normalized_aliases
        self.connect_timeout_s = float(connect_timeout_s)
        self.idle_timeout_s = float(idle_timeout_s)
        self.ssl_context = ssl_context
        super().__init__(("127.0.0.1", listen_port), _SocksForwardHandler)


def _load_aliases_file(path: str | None) -> dict[str, ForwardTarget]:
    if not path:
        return {}
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict):
        raise ValueError("Aliases file must contain a JSON object mapping labels to target specs.")
    aliases: dict[str, ForwardTarget] = {}
    for label, entry in raw.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid alias entry for {label!r}.")
        unknown = set(entry) - {"host", "port", "use_tls", "tls_verify", "tls_sha256"}
        if unknown or "host" not in entry:
            raise ValueError(f"Alias {label!r} needs 'host' and accepts only port, use_tls, tls_verify, tls_sha256.")
        aliases[str(label)] = ForwardTarget(
            host=str(entry["host"]),
            port=int(entry.get("port", 80)),
            use_tls=entry.get("use_tls", False),
            tls_verify=entry.get("tls_verify", True),
            tls_sha256=entry.get("tls_sha256"),
        )
    return aliases


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tailscale_lanproxy.socks_forward",
        description="Serve loopback *.localhost HTTP/WebSocket forwarding through a local SOCKS5 proxy.",
    )
    parser.add_argument("--port", type=int, default=8899, help="Loopback TCP port to listen on (127.0.0.1 only).")
    parser.add_argument("--socks-host", default="127.0.0.1", help="Loopback SOCKS5 proxy host.")
    parser.add_argument("--socks-port", type=int, default=1055, help="Loopback SOCKS5 proxy port.")
    parser.add_argument("--aliases-file", default=None, help="Optional JSON file mapping alias labels to targets.")
    parser.add_argument("--dry-run", action="store_true", help="Validate configuration and exit without binding.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `python -m tailscale_lanproxy.socks_forward`."""
    args = _build_parser().parse_args(list(argv) if argv is not None else sys.argv[1:])
    aliases = _load_aliases_file(args.aliases_file)
    _validate_loopback_proxy(args.socks_host, args.socks_port)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "listen": f"127.0.0.1:{args.port}",
                    "socks_proxy": f"{args.socks_host}:{args.socks_port}",
                    "aliases": sorted(aliases),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        return 0
    server = SocksWebForwardServer(
        listen_port=args.port,
        socks_host=args.socks_host,
        socks_port=args.socks_port,
        aliases=aliases,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
