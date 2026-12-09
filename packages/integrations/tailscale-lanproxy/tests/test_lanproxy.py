"""lanproxy parity: aliases file schema, loopback index page, and pinned or opted-out upstream TLS."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import threading
import urllib.request

import pytest

from tailscale_lanproxy.socks_forward import ForwardTarget, SocksWebForwardServer, _load_aliases_file, _wrap_tls


def test_aliases_file_accepts_legacy_entries_and_rejects_unknown_keys(tmp_path: Path) -> None:
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps({
        "router": {"host": "192.168.77.1", "port": 80},
        "panel": {"host": "192.168.77.9", "port": 8006, "use_tls": True, "tls_verify": False},
        "pinned": {"host": "192.168.77.8", "port": 443, "use_tls": True, "tls_sha256": "a" * 64},
    }))
    aliases = _load_aliases_file(str(path))
    assert aliases["router"] == ForwardTarget("192.168.77.1", 80)
    assert aliases["panel"].use_tls and not aliases["panel"].tls_verify
    assert aliases["pinned"].tls_sha256 == "a" * 64
    for bad in ({"x": {"host": "192.168.77.1", "pin": "y"}}, {"x": {"port": 80}},
                {"x": {"host": "192.168.77.1", "tls_verify": False}}, {"x": {"host": "h", "use_tls": "yes"}}):
        path.write_text(json.dumps(bad))
        with pytest.raises((ValueError, KeyError)):
            _load_aliases_file(str(path))


@pytest.mark.skipif("MP_PARITY_LEGACY_ROOT" not in os.environ, reason="legacy parity probe")
def test_private_aliases_match_the_legacy_name_table() -> None:
    private = Path(__file__).resolve().parents[5] / "config-private" / "host" / "lanproxy-aliases.json"
    aliases = _load_aliases_file(str(private))
    legacy = (Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "lanproxy" / "socks-webforward.py").read_text()
    for label, target in aliases.items():
        assert f'"{label}":' in legacy and f'"{target.host}", {target.port}' in legacy


def test_loopback_and_unknown_localhost_subdomain_serve_the_alias_index() -> None:
    server = SocksWebForwardServer(0, aliases={"router": ForwardTarget("192.168.77.1", 80),
                                               "panel": ForwardTarget("192.168.77.9", 8006, use_tls=True)})
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for host in (f"127.0.0.1:{port}", f"localhost:{port}", f"unknown.localhost:{port}"):
            request = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": host})
            with urllib.request.urlopen(request, timeout=5) as response:
                body = response.read().decode()
            assert response.status == 200
            assert f"http://router.localhost:{port}/" in body and "192.168.77.9:8006 (tls)" in body
        # SSRF wildcard still fails closed with 400 (never returns 200).
        ssrf = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": f"d-169-254-169-254.localhost:{port}"})
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(ssrf, timeout=5)
        try:
            assert exc.value.code == 400
        finally:
            exc.value.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture(scope="module")
def tls_cert(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("openssl is required to mint a disposable certificate")
    root = tmp_path_factory.mktemp("tls")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=panel.invalid",
                    "-days", "1", "-keyout", str(root / "key.pem"), "-out", str(root / "cert.pem")],
                   check=True, capture_output=True, timeout=60)
    der = ssl.PEM_cert_to_DER_cert((root / "cert.pem").read_text())
    return root, hashlib.sha256(der).hexdigest()


def _tls_pair(cert_root: Path):
    client, server = socket.socketpair()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_root / "cert.pem", cert_root / "key.pem")

    def serve() -> None:
        try:
            with context.wrap_socket(server, server_side=True) as tls:
                tls.sendall(b"hello")
        except (ssl.SSLError, OSError):
            server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return client, thread


def test_pinned_self_signed_upstream_is_accepted_and_a_wrong_pin_rejected(tls_cert) -> None:
    root, digest = tls_cert
    client, thread = _tls_pair(root)
    wrapped = _wrap_tls(client, ForwardTarget("192.168.77.9", 8006, use_tls=True, tls_sha256=digest), None)
    assert wrapped.recv(5) == b"hello"
    wrapped.close()
    thread.join(timeout=5)
    client, thread = _tls_pair(root)
    with pytest.raises(OSError, match="does not match the configured pin"):
        _wrap_tls(client, ForwardTarget("192.168.77.9", 8006, use_tls=True, tls_sha256="0" * 64), None)
    thread.join(timeout=5)


def test_default_verification_rejects_self_signed_unless_opted_out(tls_cert) -> None:
    root, _ = tls_cert
    client, thread = _tls_pair(root)
    with pytest.raises(ssl.SSLCertVerificationError):
        _wrap_tls(client, ForwardTarget("192.168.77.9", 8006, use_tls=True), None)
    client.close()
    thread.join(timeout=5)
    client, thread = _tls_pair(root)
    wrapped = _wrap_tls(client, ForwardTarget("192.168.77.9", 8006, use_tls=True, tls_verify=False), None)
    assert wrapped.recv(5) == b"hello"
    wrapped.close()
    thread.join(timeout=5)
