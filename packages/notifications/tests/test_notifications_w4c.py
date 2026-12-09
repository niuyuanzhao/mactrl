"""Regression tests for consolidation workstream W4c (D-21 second half, S-16, S-41 notifications)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import stat
import threading
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.paths import plugin_state_dir
from mpcore.process import ProcessResult
from mpnotifications.bundle import FALLBACK_PUSH_SUBJECT, NotificationsBundle, resolve_push_subject
from mpnotifications.cli import (
    default_legacy_workspace_dir,
    main as cli_main,
    migrate_legacy_notifications,
    migrate_legacy_vapid_key,
)
from mpnotifications.router import subscription_client_id
from mpnotifications.webpush import (
    WebPushSender,
    b64url_decode,
    b64url_encode,
    generate_vapid_key_file,
    load_vapid_key,
)
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.origins import TailnetIdentity, reset_tailnet_cache

_FETCH = {"Sec-Fetch-Site": "same-origin"}


def _config(tmp_path: Path, settings: dict[str, Any], *, state_dir: Path | None = None) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=state_dir if state_dir is not None else tmp_path / "state",
        cache_dir=tmp_path / "cache",
        tmux_socket=f"w4c-notify-{os.getpid()}",
        sessions_root=tmp_path / "sessions",
        bundle_settings={"notifications": settings},
    )


@asynccontextmanager
async def _serve(config: WorkspaceConfig, bundle: NotificationsBundle):
    app = create_workspace_app(config, bundles=(bundle,))
    server = HTTPServer(app)
    sockets = bind_sockets(0, "127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    http = AsyncHTTPClient(force_instance=True)
    try:
        yield http, base
    finally:
        http.close()
        server.stop()
        await server.close_all_connections()
        close_workspace_app(app)


def _self_signed(tmp_path: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "push.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("push.test")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_path, key_path


@contextmanager
def _push_service(tmp_path: Path):
    cert_path, key_path = _self_signed(tmp_path)
    captured: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            captured.append({"headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], cert_path, captured
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _jwt_claims(auth_header: str) -> dict[str, Any]:
    _, _, params = auth_header.partition(" ")
    fields = dict(part.strip().split("=", 1) for part in params.split(","))
    payload_seg = fields["t"].split(".")[1]
    return json.loads(b64url_decode(payload_seg))


# ---------------------------------------------------------------------------
# D-21 (second half): Lazy VAPID sub with capped-doubling negative backoff
# ---------------------------------------------------------------------------


def test_d21_resolve_push_subject_backoff_doubles_caps_at_300_and_resets_on_success() -> None:
    reset_tailnet_cache()
    now = [100.0]
    calls = [0]
    available: list[TailnetIdentity] = [TailnetIdentity()]

    def probe() -> TailnetIdentity:
        calls[0] += 1
        return available[0]

    try:
        expected_ttls = (5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0)
        for idx, ttl in enumerate(expected_ttls, start=1):
            assert resolve_push_subject(None, clock=lambda: now[0], probe=probe) == FALLBACK_PUSH_SUBJECT
            assert calls[0] == idx
            # Inside the backoff window, no extra probe occurs.
            now[0] += ttl - 0.5
            assert resolve_push_subject(None, clock=lambda: now[0], probe=probe) == FALLBACK_PUSH_SUBJECT
            assert calls[0] == idx
            now[0] += 0.6

        # Recovery resets immediately on success and returns https://<tailnet-dns>.
        available[0] = TailnetIdentity(dns_name="mac.example-tailnet.invalid")
        assert resolve_push_subject(None, clock=lambda: now[0], probe=probe) == "https://mac.example-tailnet.invalid"
        ok_calls = calls[0]
        # Cached for positive TTL (300s).
        now[0] += 299.0
        assert resolve_push_subject(None, clock=lambda: now[0], probe=probe) == "https://mac.example-tailnet.invalid"
        assert calls[0] == ok_calls

        # After positive TTL expires, a new failure starts fresh at 5s (not 300s).
        now[0] += 2.0
        available[0] = TailnetIdentity()
        assert resolve_push_subject(None, clock=lambda: now[0], probe=probe) == FALLBACK_PUSH_SUBJECT
        fail_after_reset = calls[0]
        now[0] += 5.1
        available[0] = TailnetIdentity(dns_name="mac.example-tailnet.invalid")
        assert resolve_push_subject(None, clock=lambda: now[0], probe=probe) == "https://mac.example-tailnet.invalid"
        assert calls[0] == fail_after_reset + 1
    finally:
        reset_tailnet_cache()


def test_d21_notifications_bundle_resolves_subject_lazily_and_recovers_without_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup must not run tailscale synchronously; send resolves sub dynamically off the event loop."""
    reset_tailnet_cache()
    pem = tmp_path / "vapid.pem"
    generate_vapid_key_file(pem)
    probe_calls: list[list[str]] = []
    now = [500.0]
    ready = [False]

    def fake_runner(argv):
        probe_calls.append(list(argv))
        if not ready[0]:
            return ProcessResult(argv=list(argv), returncode=1, stdout=b"", stderr=b"down", timed_out=False, duration_ms=1.0)
        payload = json.dumps({"Self": {"DNSName": "host.example-tailnet.invalid."}}).encode()
        return ProcessResult(argv=list(argv), returncode=0, stdout=payload, stderr=b"", timed_out=False, duration_ms=1.0)

    monkeypatch.setattr("mpnotifications.bundle.time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "mpnotifications.bundle.tailnet_identity",
        lambda *, tailscale_bin=None, runner=None: (
            __import__("mpworkspace.origins", fromlist=["tailnet_identity"]).tailnet_identity(
                tailscale_bin="/fake/tailscale",
                runner=fake_runner,
            )
        ),
    )

    ua_private = ec.generate_private_key(ec.SECP256R1())
    ua_pub = b64url_encode(
        ua_private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    ua_auth = b64url_encode(os.urandom(16))

    try:
        with _push_service(tmp_path) as (port, cert_path, captured):
            config = _config(tmp_path, {
                "vapid_key": {"name": "vapid", "source": "plain_file", "location": str(pem), "require_mode_0600": True},
                "tailscale_bin": "/fake/tailscale",
                "allow_private_endpoints": True,
                "ca_bundle": str(cert_path),
                "summary": {"enabled": False},
            })
            bundle = NotificationsBundle.from_workspace_config(config, resolver=lambda _host: ("127.0.0.1",))
            # Crucial D-21 invariant: construction did NOT probe tailscale.
            assert probe_calls == []

            bundle.router.subscribe(
                "ios-1",
                f"https://push.test:{port}/dev/1",
                scope="workspace-bell",
                p256dh=ua_pub,
                auth=ua_auth,
            )

            # First send while Tailscale is down falls back to RFC 2606 mailto.
            r1 = bundle.router.dispatch("workspace-bell", "ev-1", {"title": "t", "body": "b"})
            assert r1.targets[0].status == "accepted"
            assert _jwt_claims(captured[-1]["headers"]["authorization"])["sub"] == FALLBACK_PUSH_SUBJECT
            assert len(probe_calls) == 1

            # After negative backoff expires and Tailscale is ready, the same bundle signs with https://<tailnet>.
            now[0] += 6.0
            ready[0] = True
            r2 = bundle.router.dispatch("workspace-bell", "ev-2", {"title": "t", "body": "b"})
            assert r2.targets[0].status == "accepted"
            assert _jwt_claims(captured[-1]["headers"]["authorization"])["sub"] == "https://host.example-tailnet.invalid"
            assert len(probe_calls) == 2
    finally:
        reset_tailnet_cache()


def test_webpush_sender_rejects_invalid_callable_subject_result() -> None:
    sender = WebPushSender(subject=lambda: "http://not-https.example")
    with pytest.raises(ValueError, match="mailto: or https:"):
        _ = sender.subject


# ---------------------------------------------------------------------------
# S-16: Legacy vapid.pem + push-subs.json migration and greenfield auto-gen
# ---------------------------------------------------------------------------


def test_s16_bundle_migrates_legacy_workspace_vapid_and_subs_on_canonical_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When state_dir is the canonical workspace state dir, legacy ~/Library/Application Support/workspace/* migrates."""
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("MACTRL_STATE_DIR", raising=False)
    monkeypatch.delenv("WORKSPACE_CACHE_DIR", raising=False)

    legacy_dir = default_legacy_workspace_dir(home=fake_home)
    legacy_dir.mkdir(parents=True)
    legacy_pem = legacy_dir / "vapid.pem"
    expected_pub = generate_vapid_key_file(legacy_pem)
    legacy_pem_before = (legacy_pem.read_bytes(), legacy_pem.stat().st_mtime_ns)

    legacy_subs = legacy_dir / "push-subs.json"
    endpoint = "https://web.push.example/legacy-ios"
    legacy_subs.write_text(
        json.dumps([{"endpoint": endpoint, "keys": {"p256dh": "BKeyLegacy1234", "auth": "AuthLegacy1234"}}]),
        encoding="utf-8",
    )
    legacy_subs.chmod(0o600)
    legacy_subs_before = (legacy_subs.read_bytes(), legacy_subs.stat().st_mtime_ns)

    new_state = plugin_state_dir("workspace", home=fake_home)
    target_pem = new_state / "vapid.pem"
    config = _config(
        tmp_path,
        {
            "vapid_key": {"name": "workspace-vapid", "source": "plain_file", "location": str(target_pem)},
            "subject": "mailto:ops@example.com",
            "summary": {"enabled": False},
        },
        state_dir=new_state,
    )
    bundle = NotificationsBundle.from_workspace_config(config, resolver=lambda _host: ("93.184.216.34",))

    assert target_pem.is_file()
    assert stat.S_IMODE(target_pem.stat().st_mode) == 0o600
    assert bundle.public_key() == expected_pub
    assert bundle.router.count("workspace-bell") == 1
    # Legacy files were opened read-only and never modified.
    assert (legacy_pem.read_bytes(), legacy_pem.stat().st_mtime_ns) == legacy_pem_before
    assert (legacy_subs.read_bytes(), legacy_subs.stat().st_mtime_ns) == legacy_subs_before

    async def check_http() -> None:
        async with _serve(config, bundle) as (http, base):
            resp = await http.fetch(base + "/api/push/key", headers=_FETCH, raise_error=False)
            assert resp.code == 200
            assert json.loads(resp.body) == {"key": expected_pub}

    asyncio.run(check_http())


def test_s16_greenfield_auto_generates_0600_vapid_and_never_overwrites_existing(tmp_path: Path) -> None:
    target_pem = tmp_path / "state" / "vapid.pem"
    config = _config(tmp_path, {
        "vapid_key": {"name": "workspace-vapid", "source": "plain_file", "location": str(target_pem)},
        "subject": "mailto:ops@example.com",
        "summary": {"enabled": False},
    })
    bundle = NotificationsBundle.from_workspace_config(config)
    assert target_pem.is_file()
    assert stat.S_IMODE(target_pem.stat().st_mode) == 0o600
    pub_first = bundle.public_key()
    assert pub_first == load_vapid_key(target_pem.read_bytes()).public_key_b64

    # Re-instantiating keeps the exact same key (never rotates/overwrites).
    pem_bytes = target_pem.read_bytes()
    bundle2 = NotificationsBundle.from_workspace_config(config)
    assert bundle2.public_key() == pub_first
    assert target_pem.read_bytes() == pem_bytes

    async def check_http() -> None:
        async with _serve(config, bundle2) as (http, base):
            resp = await http.fetch(base + "/api/push/key", headers=_FETCH, raise_error=False)
            assert resp.code == 200
            assert json.loads(resp.body) == {"key": pub_first}

    asyncio.run(check_http())


def test_s16_cli_migrate_legacy_is_idempotent_non_destructive_and_rejects_symlinks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    legacy = tmp_path / "legacy-ws"
    target = tmp_path / "new-ws"
    legacy.mkdir()
    pub = generate_vapid_key_file(legacy / "vapid.pem")
    endpoint = "https://push.example.test/sub-cli"
    (legacy / "push-subs.json").write_text(
        json.dumps([{"endpoint": endpoint, "keys": {"p256dh": "BKeyCli00001", "auth": "AuthCli00001"}}]),
        encoding="utf-8",
    )

    # Dry-run writes nothing.
    dry = migrate_legacy_notifications(legacy, target, resolver=lambda _: ("93.184.216.34",), dry_run=True)
    assert dry["vapid"]["status"] == "would_copy" and dry["vapid"]["public_key"] == pub
    assert dry["subscriptions"]["status"] == "would_import" and dry["subscriptions"]["total"] == 1
    assert not target.exists()

    # Real migration copies vapid.pem (0600) and imports subscriptions.
    applied = migrate_legacy_notifications(legacy, target, resolver=lambda _: ("93.184.216.34",))
    assert applied["vapid"]["status"] == "copied"
    assert stat.S_IMODE((target / "vapid.pem").stat().st_mode) == 0o600
    assert applied["subscriptions"]["status"] == "imported" and applied["subscriptions"]["imported"] == 1
    store = json.loads((target / "push-subscriptions.json").read_text(encoding="utf-8"))
    assert subscription_client_id(endpoint) in store["workspace-bell"]

    # Second run is a no-op (never overwrites).
    again = migrate_legacy_notifications(legacy, target, resolver=lambda _: ("93.184.216.34",))
    assert again["vapid"]["status"] == "exists"
    assert again["subscriptions"]["status"] == "exists"

    # CLI subcommand works in greenfield mode with --generate-if-missing.
    green_legacy = tmp_path / "empty-legacy"
    green_legacy.mkdir()
    green_target = tmp_path / "green-target"
    assert cli_main([
        "migrate-legacy",
        "--legacy-dir", str(green_legacy),
        "--state-dir", str(green_target),
        "--generate-if-missing",
    ]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["vapid"]["status"] == "generated"
    assert (green_target / "vapid.pem").is_file()

    # Symlink legacy vapid.pem is rejected/ignored.
    sym_legacy = tmp_path / "sym-vapid.pem"
    sym_legacy.symlink_to(legacy / "vapid.pem")
    assert migrate_legacy_vapid_key(sym_legacy, tmp_path / "sym-out.pem")["status"] == "missing"
    assert not (tmp_path / "sym-out.pem").exists()


def test_s16_offline_startup_imports_legacy_subs_without_live_dns_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-16 (S-16): Startup legacy push-subs.json import must not call socket.getaddrinfo or drop subs offline."""
    import socket

    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("MACTRL_STATE_DIR", raising=False)
    monkeypatch.delenv("WORKSPACE_CACHE_DIR", raising=False)

    legacy_dir = default_legacy_workspace_dir(home=fake_home)
    legacy_dir.mkdir(parents=True)
    ep1 = "https://fcm.googleapis.com/fcm/send/offline-token-1"
    ep2 = "https://web.push.apple.com/offline-token-2"
    bad_priv = "https://127.0.0.1/private-rejected"
    bad_http = "http://insecure.example/rejected"
    (legacy_dir / "push-subs.json").write_text(
        json.dumps([
            {"endpoint": ep1, "keys": {"p256dh": "BKey1", "auth": "Auth1"}},
            {"endpoint": ep2, "keys": {"p256dh": "BKey2", "auth": "Auth2"}},
            {"endpoint": bad_priv, "keys": {"p256dh": "BKey3", "auth": "Auth3"}},
            {"endpoint": bad_http, "keys": {"p256dh": "BKey4", "auth": "Auth4"}},
        ]),
        encoding="utf-8",
    )

    # Simulate total offline / DNS outage during startup.
    def fail_dns(*_args: Any, **_kwargs: Any) -> Any:
        raise socket.gaierror("offline during boot")

    monkeypatch.setattr(socket, "getaddrinfo", fail_dns)

    new_state = plugin_state_dir("workspace", home=fake_home)
    cfg = _config(tmp_path / "offline-boot", {"summary": {"enabled": False}}, state_dir=new_state)
    bundle = NotificationsBundle.from_workspace_config(cfg)
    assert bundle.router.count("workspace-bell") == 2
    saved = json.loads((new_state / "push-subscriptions.json").read_text(encoding="utf-8"))
    assert set(saved["workspace-bell"]) == {subscription_client_id(ep1), subscription_client_id(ep2)}


# ---------------------------------------------------------------------------
# S-41: Optional trailing /? on all NotificationsBundle routes
# ---------------------------------------------------------------------------


def test_s41_notifications_routes_accept_optional_trailing_slash(tmp_path: Path) -> None:
    pem = tmp_path / "vapid.pem"
    pub = generate_vapid_key_file(pem)
    config = _config(tmp_path, {
        "vapid_key": {"name": "vapid", "source": "plain_file", "location": str(pem)},
        "subject": "mailto:ops@example.com",
        "summary": {"enabled": False},
    })
    bundle = NotificationsBundle.from_workspace_config(config, resolver=lambda _: ("93.184.216.34",))
    app = create_workspace_app(config, bundles=(bundle,))
    patterns = [rule.matcher.regex.pattern for rule in app.default_router.rules[0].target.rules]
    expected_routes = (
        "/api/push/subscribe",
        "/api/push/unsubscribe",
        "/api/push/ack",
        "/api/push/dispatch",
        "/api/push/key",
        "/api/push/sub",
        "/api/push/test",
        "/api/push/bell",
        "/api/push/notify",
    )
    for route in expected_routes:
        assert any(f"{route}/?" in pat for pat in patterns), f"Missing optional /? for {route}"
    close_workspace_app(app)

    async def check_http() -> None:
        async with _serve(config, bundle) as (http, base):
            # GET /api/push/key/
            r_key = await http.fetch(base + "/api/push/key/", headers=_FETCH, raise_error=False)
            assert r_key.code == 200 and json.loads(r_key.body) == {"key": pub}
            # POST endpoints with trailing slash must NOT 404.
            for path, body, headers in (
                ("/api/push/sub/", b"{}", {**_FETCH, "Content-Type": "application/json"}),
                ("/api/push/subscribe/", b"{}", {**_FETCH, "Content-Type": "application/json"}),
                ("/api/push/unsubscribe/", b"{}", {**_FETCH, "Content-Type": "application/json"}),
                ("/api/push/dispatch/", b"{}", {**_FETCH, "Content-Type": "application/json"}),
                ("/api/push/ack/", b"{}", {**_FETCH, "Content-Type": "application/json"}),
                ("/api/push/test/", b"{}", {**_FETCH, "Content-Type": "application/json"}),
                ("/api/push/bell/", b"", {"Content-Type": "application/x-www-form-urlencoded"}),
                ("/api/push/notify/", b"{}", {"Content-Type": "application/json"}),
            ):
                resp = await http.fetch(base + path, method="POST", body=body, headers=headers, raise_error=False)
                assert resp.code != 404, (path, resp.code, resp.body)

    asyncio.run(check_http())
