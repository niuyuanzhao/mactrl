"""Real Web Push delivery: RFC 8291 encryption, RFC 8292 VAPID, legacy routes, pruning, and migration."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import threading
import time
from typing import Any
from urllib.parse import urlencode

import pytest
from cryptography import x509
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.oid import NameOID
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.credentials import CredentialBroker
from mpnotifications.bundle import NotificationsBundle
from mpnotifications.cli import import_legacy_subscriptions, main as cli_main
from mpnotifications.messages import NotificationMessages, load_notification_messages
from mpnotifications.notice import BellNoticeComposer, compact_command, format_action, parse_summary
from mpnotifications.router import NotificationRouter, subscription_client_id
from mpnotifications.webpush import (
    b64url_decode,
    b64url_encode,
    encrypt_payload,
    generate_vapid_key_file,
    load_vapid_key,
    vapid_authorization,
)
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

_FETCH = {"Sec-Fetch-Site": "same-origin"}
_SUBJECT = "mailto:ops@example.com"

# RFC 8291 section 5 (all values copied from the RFC text).
_RFC_PLAINTEXT = b"When I grow up, I want to be a watermelon"
_RFC_UA_PUB = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
_RFC_UA_PRIV = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"
_RFC_AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
_RFC_AS_PRIV = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
_RFC_SALT = "DGv6ra1nlYgDCS1FRnbzlw"
_RFC_CIPHERTEXT = (
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
    "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
    "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
)


def _point(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _decrypt(body: bytes, ua_private: ec.EllipticCurvePrivateKey, auth_secret: bytes) -> bytes:
    """Receiver side of RFC 8291 / RFC 8188 for one record (independent of the sender code)."""
    salt, record_size, id_len = body[:16], int.from_bytes(body[16:20], "big"), body[20]
    as_public, ciphertext = body[21:21 + id_len], body[21 + id_len:]
    assert record_size == 4096 and id_len == 65
    shared = ua_private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = HKDF(hashes.SHA256(), 32, auth_secret, b"WebPush: info\x00" + _point(ua_private) + as_public).derive(shared)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\x00").derive(ikm)
    plaintext = AESGCM(cek).decrypt(nonce, ciphertext, None)
    assert plaintext.endswith(b"\x02")
    return plaintext[:-1]


def _verify_vapid(header: str, public_point: bytes) -> dict[str, Any]:
    scheme, _, params = header.partition(" ")
    assert scheme == "vapid"
    fields = dict(part.strip().split("=", 1) for part in params.split(","))
    token = fields["t"]
    signing_input, _, signature = token.rpartition(".")
    raw = b64url_decode(signature)
    assert len(raw) == 64 and raw[:1] != b"\x30"
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public_point)
    key.verify(der, signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    assert json.loads(b64url_decode(signing_input.split(".")[0])) == {"typ": "JWT", "alg": "ES256"}
    return {"k": fields["k"], "claims": json.loads(b64url_decode(signing_input.split(".")[1]))}


def test_rfc8291_section5_vector_is_byte_identical() -> None:
    as_private = ec.derive_private_key(int.from_bytes(b64url_decode(_RFC_AS_PRIV), "big"), ec.SECP256R1())
    body = encrypt_payload(_RFC_PLAINTEXT, _RFC_UA_PUB, _RFC_AUTH, as_private_key=as_private, salt=b64url_decode(_RFC_SALT))
    assert b64url_encode(body) == _RFC_CIPHERTEXT
    ua_private = ec.derive_private_key(int.from_bytes(b64url_decode(_RFC_UA_PRIV), "big"), ec.SECP256R1())
    assert _decrypt(b64url_decode(_RFC_CIPHERTEXT), ua_private, b64url_decode(_RFC_AUTH)) == _RFC_PLAINTEXT
    # Negative control: the same record does not open under the wrong auth secret.
    with pytest.raises(InvalidTag):
        _decrypt(b64url_decode(_RFC_CIPHERTEXT), ua_private, b"\x00" * 16)


def test_salt_and_ephemeral_key_are_fresh_and_vapid_token_is_p1363(tmp_path: Path) -> None:
    first = encrypt_payload(b"x", _RFC_UA_PUB, _RFC_AUTH)
    second = encrypt_payload(b"x", _RFC_UA_PUB, _RFC_AUTH)
    assert first != second and first[:16] != second[:16] and first[21:86] != second[21:86]
    public = generate_vapid_key_file(tmp_path / "vapid.pem")
    assert oct((tmp_path / "vapid.pem").stat().st_mode & 0o777) == "0o600"
    with pytest.raises(FileExistsError):
        generate_vapid_key_file(tmp_path / "vapid.pem")
    key = load_vapid_key((tmp_path / "vapid.pem").read_bytes())
    assert key.public_key_b64 == public and len(b64url_decode(public)) == 65
    now = time.time()
    header = vapid_authorization("https://web.push.example/abc/def?x=1", key, _SUBJECT, now=now)
    parsed = _verify_vapid(header, b64url_decode(public))
    assert parsed["k"] == public
    assert parsed["claims"]["aud"] == "https://web.push.example"
    assert parsed["claims"]["sub"] == _SUBJECT
    assert 0 < parsed["claims"]["exp"] - int(now) <= 86_400
    other = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(InvalidSignature):
        _verify_vapid(header, _point(other))


# ---------------------------------------------------------------------------
# Fake push service: HTTPS on loopback with a self-signed certificate for push.test
# ---------------------------------------------------------------------------


def _self_signed(tmp_path: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "push.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("push.test")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "push-cert.pem", tmp_path / "push-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return cert_path, key_path


@contextmanager
def _push_service(tmp_path: Path):
    cert_path, key_path = _self_signed(tmp_path)
    captured: list[dict[str, Any]] = []
    statuses: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            body = self.rfile.read(int(self.headers["Content-Length"]))
            captured.append({"path": self.path, "headers": dict(self.headers.items()), "body": body})
            status = statuses.pop(0) if statuses else 201
            payload = b'{"reason":"Unregistered"}' if status >= 400 else b""
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], cert_path, captured, statuses
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _config(tmp_path: Path, settings: dict[str, Any]) -> WorkspaceConfig:
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    return WorkspaceConfig(
        docs_root=tmp_path / "docs",
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        tmux_socket=f"mp-test-push-{os.getpid()}",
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


async def _post(http: AsyncHTTPClient, url: str, data: Any) -> tuple[int, dict[str, Any]]:
    resp = await http.fetch(
        url, method="POST", body=json.dumps(data).encode(),
        headers={**_FETCH, "Content-Type": "application/json"}, raise_error=False,
    )
    return resp.code, json.loads(resp.body or b"{}")


def test_real_sender_delivers_decryptable_signed_push_and_prunes_gone_subscriptions(tmp_path: Path) -> None:
    pem = tmp_path / "keys" / "vapid.pem"
    pem.parent.mkdir()
    public = generate_vapid_key_file(pem)
    ua_private = ec.generate_private_key(ec.SECP256R1())
    auth_secret = os.urandom(16)
    keys = {"p256dh": b64url_encode(_point(ua_private)), "auth": b64url_encode(auth_secret)}

    with _push_service(tmp_path) as (port, cert_path, captured, statuses):
        endpoint = f"https://push.test:{port}/device/alpha"
        config = _config(tmp_path, {
            "vapid_key": {"name": "vapid", "source": "plain_file", "location": str(pem), "require_mode_0600": True},
            "subject": _SUBJECT,
            "allow_private_endpoints": True,
            "ca_bundle": str(cert_path),
            "summary": {"enabled": False},
        })
        bundle = NotificationsBundle.from_workspace_config(config, resolver=lambda _host: ("127.0.0.1",))

        async def run() -> None:
            async with _serve(config, bundle) as (http, base):
                key = await http.fetch(base + "/api/push/key", headers=_FETCH, raise_error=False)
                assert key.code == 200 and json.loads(key.body) == {"key": public}
                assert key.headers["Cache-Control"] == "no-store"

                code, sub = await _post(http, base + "/api/push/sub",
                                        {"sub": {"endpoint": endpoint, "expirationTime": None, "keys": keys}})
                assert code == 200 and sub["ok"] is True and sub["count"] == 1
                assert sub["client_id"] == subscription_client_id(endpoint)

                code, result = await _post(http, base + "/api/push/test", {})
                assert code == 200 and result["ok"] is True and result["sent"] == 1 and result["total"] == 1
                request = captured[-1]
                assert request["path"] == "/device/alpha"
                headers = {k.lower(): v for k, v in request["headers"].items()}
                assert headers["content-encoding"] == "aes128gcm"
                assert headers["content-type"] == "application/octet-stream"
                assert headers["ttl"] == "86400" and headers["urgency"] == "high"
                vapid = _verify_vapid(headers["authorization"], b64url_decode(public))
                assert vapid["k"] == public
                assert vapid["claims"]["aud"] == f"https://push.test:{port}"
                assert vapid["claims"]["sub"] == _SUBJECT
                message = json.loads(_decrypt(request["body"], ua_private, auth_secret))
                assert message["title"] == "Workspace" and message["body"] == "This is a test notification."
                assert message["id"] == result["notification_id"]
                # Negative control: another subscriber key cannot open the captured record.
                with pytest.raises(InvalidTag):
                    _decrypt(request["body"], ec.generate_private_key(ec.SECP256R1()), auth_secret)

                # A legacy service-worker receipt is accepted as-is.
                assert await _post(http, base + "/api/push/ack", {"id": message["id"], "shown": True}) == (200, {"ok": True})

                # 500 keeps the subscription; 410 and 404 retire it (legacy pruning).
                statuses.append(500)
                code, result = await _post(http, base + "/api/push/test", {})
                assert result["ok"] is False and result["errors"] == ['500:{"reason":"Unregistered"}']
                assert bundle.router.count("workspace-bell") == 1
                for gone in (410, 404):
                    statuses.append(gone)
                    code, result = await _post(http, base + "/api/push/test", {})
                    assert code == 200 and result["ok"] is False and result["targets"][0]["status"] == "retired"
                    assert bundle.router.count("workspace-bell") == 0
                    await _post(http, base + "/api/push/sub", {"sub": {"endpoint": endpoint, "keys": keys}})
                code, result = await _post(http, base + "/api/push/sub", {"sub": {"endpoint": endpoint}, "remove": True})
                assert result == {"ok": True, "count": 0, "removed": True, "client_id": subscription_client_id(endpoint),
                                  "scope": "workspace-bell"}
                code, result = await _post(http, base + "/api/push/test", {})
                assert result["ok"] is False and result["detail"] == "no subscriptions"

        asyncio.run(run())


def test_empty_settings_disable_delivery_explicitly_without_generating_a_key(tmp_path: Path) -> None:
    config = _config(tmp_path, {})
    bundle = NotificationsBundle.from_workspace_config(config, resolver=lambda _host: ("93.184.216.34",))

    async def run() -> None:
        async with _serve(config, bundle) as (http, base):
            key = await http.fetch(base + "/api/push/key", headers=_FETCH, raise_error=False)
            assert key.code == 503 and json.loads(key.body) == {"error": "VAPID key is not configured."}
            endpoint = "https://push.example.test/device/beta"
            keys = {"p256dh": b64url_encode(_point(ec.generate_private_key(ec.SECP256R1()))), "auth": "dGVzdC1hdXRoLXNlY3JldA"}
            assert (await _post(http, base + "/api/push/sub", {"sub": {"endpoint": endpoint, "keys": keys}}))[0] == 200
            code, result = await _post(http, base + "/api/push/test", {})
            assert code == 200 and result["ok"] is False and result["sent"] == 0
            assert result["targets"][0]["status"] == "sender_unavailable"

    asyncio.run(run())
    assert not any(path.suffix == ".pem" for path in tmp_path.rglob("*"))


def test_unreadable_or_non_pem_key_reference_fails_clearly(tmp_path: Path) -> None:
    weak = tmp_path / "weak.pem"
    generate_vapid_key_file(weak)
    weak.chmod(0o644)
    junk = tmp_path / "junk.pem"
    junk.write_text("not a key", encoding="utf-8")
    junk.chmod(0o600)
    for location, extra, expected in (
        (weak, {}, "insecure mode"),
        (junk, {}, "not a PEM-encoded"),
        (tmp_path / "missing.pem", {"auto_generate_vapid": False}, "not configured"),
    ):
        config = _config(tmp_path / ("cfg-" + location.stem), {
            "vapid_key": {"name": "vapid", "source": "plain_file", "location": str(location)},
            "subject": _SUBJECT,
            "summary": {"enabled": False},
            **extra,
        })
        bundle = NotificationsBundle.from_workspace_config(config)
        with pytest.raises(LookupError, match=expected):
            bundle.public_key()


def test_legacy_subscription_file_migrates_read_only_and_atomically(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy" / "push-subs.json"
    legacy.parent.mkdir()
    rows = [
        {"endpoint": "https://web.push.example/a1", "expirationTime": None, "keys": {"p256dh": "BKey1", "auth": "Auth1"}},
        {"endpoint": "https://fcm.example/send/b2", "keys": {"p256dh": "BKey2", "auth": "Auth2"}},
        {"endpoint": "http://insecure.example/c3", "keys": {"p256dh": "BKey3", "auth": "Auth3"}},
        {"endpoint": "https://web.push.example/d4"},
        "not-an-object",
    ]
    legacy.write_text(json.dumps(rows), encoding="utf-8")
    os.chmod(legacy, 0o600)
    before = (legacy.read_bytes(), legacy.stat().st_mtime_ns)
    store = tmp_path / "state" / "push-subscriptions.json"
    router = NotificationRouter(store, CredentialBroker(env={}), resolver=lambda _host: ("93.184.216.34",))

    assert import_legacy_subscriptions(legacy, router) == {"total": 5, "imported": 2, "skipped": 3}
    assert (legacy.read_bytes(), legacy.stat().st_mtime_ns) == before
    assert oct(store.stat().st_mode & 0o777) == "0o600"
    registry = json.loads(store.read_text(encoding="utf-8"))
    assert set(registry) == {"workspace-bell"}
    assert set(registry["workspace-bell"]) == {
        subscription_client_id("https://web.push.example/a1"), subscription_client_id("https://fcm.example/send/b2"),
    }
    assert registry["workspace-bell"][subscription_client_id("https://web.push.example/a1")]["p256dh"] == "BKey1"
    # Re-running is idempotent and a later browser re-subscribe updates the imported row.
    assert import_legacy_subscriptions(legacy, router)["imported"] == 2
    router.subscribe(subscription_client_id("https://web.push.example/a1"), "https://web.push.example/a1",
                     scope="workspace-bell", p256dh="BKeyNew", auth="AuthNew")
    assert router.count("workspace-bell") == 2
    # A malformed source is rejected without touching the store.
    legacy.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON list"):
        import_legacy_subscriptions(legacy, router)
    assert router.count("workspace-bell") == 2


def test_notifications_bundle_auto_imports_legacy_push_subs_json(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    state = tmp_path / "state"
    cache = tmp_path / "cache"
    docs.mkdir()
    state.mkdir()
    cache.mkdir()
    legacy = state / "push-subs.json"
    legacy.write_text(
        json.dumps([{"endpoint": "https://web.push.example/auto1", "keys": {"p256dh": "BKeyA", "auth": "AuthA"}}]),
        encoding="utf-8",
    )
    os.chmod(legacy, 0o600)
    before = legacy.read_bytes()

    cfg = WorkspaceConfig(docs_root=docs, state_dir=state, cache_dir=cache)
    bundle = NotificationsBundle.from_workspace_config(
        cfg, resolver=lambda _host: ("93.184.216.34",),
    )
    assert (state / "push-subscriptions.json").is_file()
    assert bundle._router.count("workspace-bell") == 1
    assert legacy.read_bytes() == before


def test_cli_generates_a_key_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "new-vapid.pem"
    assert cli_main(["generate-vapid-key", "--out", str(out)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["public_key"] == load_vapid_key(out.read_bytes()).public_key_b64
    with pytest.raises(FileExistsError):
        cli_main(["generate-vapid-key", "--out", str(out)])


# ---------------------------------------------------------------------------
# Bell notice composition (legacy bell_notice port)
# ---------------------------------------------------------------------------


def _transcript(root: Path, proj: str, sid: str, entries: list[dict[str, Any]]) -> Path:
    directory = root / "".join(ch if ch.isalnum() else "-" for ch in proj)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{sid}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in [{"cwd": proj + "/sub"}, *entries]), encoding="utf-8")
    return path


def test_bell_notice_uses_pending_tool_summary_and_fallbacks(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    proj = "/work/alpha-proj"
    _transcript(root, proj, "11111111-2222-3333-4444-555555555555", [
        {"message": {"role": "user", "content": "deploy the model"}},
        {"message": {"role": "assistant", "content": [
            {"type": "text", "text": "Starting the run"},
            {"type": "tool_use", "id": "toolu_1", "name": "Bash",
             "input": {"command": "cd ~/code && ls -la && nohup bash train.sh lowrank >/dev/null 2>&1"}},
        ]}},
    ])
    prompts: list[str] = []
    messages = NotificationMessages()

    def fake_summary(prompt: str) -> str:
        prompts.append(prompt)
        return "Line 1: Done\nLine 2: Start train.sh lowrank on the GPU box"

    composer = BellNoticeComposer(root, messages, fake_summary)
    title, body, tag = composer.compose(proj, "win")
    # The model said "Done" but a tool_use has no result: the transcript fact wins.
    assert title == "alpha-proj · Waiting for approval"
    assert body.splitlines() == ["Start train.sh lowrank on the GPU box", "Bash cd ~/code ; bash train.sh lowrank"]
    assert tag == "bell:" + proj
    assert "Tool: Bash" in prompts[0] and "deploy the model" in prompts[0]

    def dismissive(_prompt: str) -> str:
        return "Waiting for answer\nNo action needed here"

    assert BellNoticeComposer(root, messages, dismissive).compose(proj, "")[1] == "Bash cd ~/code ; bash train.sh lowrank"

    def broken(_prompt: str) -> str:
        raise ValueError("gateway returned garbage")

    title, body, _ = BellNoticeComposer(root, messages, broken).compose(proj, "")
    assert title == "alpha-proj · Waiting for approval"
    assert BellNoticeComposer(root, messages).compose("/work/unknown", "win-x") == (
        "unknown · Waiting for reply", "A task needs your attention.", "bell:/work/unknown",
    )


def test_notice_helpers_keep_side_effect_segments_and_parse_localized_rows() -> None:
    assert compact_command("echo hi > /etc/hosts && ls -la") == "echo hi > /etc/hosts"
    assert compact_command("ls -la | tail -2") == "ls -la | tail -2"
    action = format_action("Bash", "ssh host \"bash -c 'cd x && " + "y" * 80 + " && setsid nohup bash run.sh final'\"")
    assert len(action) == 56 and action.endswith("run.sh final'\"") and "…" in action
    zh = load_notification_messages("zh-Hans")
    assert parse_summary("第1行:等待批准\n第2行:在 gpu-box 上启动 train.py 训练", zh) == ("等待批准", "在 gpu-box 上启动 train.py 训练")
    assert parse_summary("已完成 写完 README", zh) == ("已完成", "写完 README")
    assert load_notification_messages("en", {"test_title": "Desk"}).test_title == "Desk"
    with pytest.raises(ValueError):
        load_notification_messages("fr")


def test_bell_route_composes_from_transcript_and_notifies_listeners(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    proj = "/work/beta"
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _transcript(root, proj, sid, [{"message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_9", "name": "Edit", "input": {"file_path": "/work/beta/app.py"}},
    ]}}])
    sent: list[dict[str, Any]] = []

    def sender(sub: Any, body: bytes, _secret: Any, _ips: Any) -> int:
        sent.append(json.loads(body))
        return 201

    pem = tmp_path / "vapid.pem"
    generate_vapid_key_file(pem)
    config = _config(tmp_path, {
        "vapid_key": {"name": "vapid", "source": "plain_file", "location": str(pem)},
        "subject": _SUBJECT, "summary": {"enabled": False}, "locale": "zh-Hans",
    })
    desktop_calls: list[list[str]] = []

    def no_tmux_client(argv: list[str], *, timeout: float) -> Any:
        from mpcore.process import ProcessResult

        desktop_calls.append(list(argv))
        return ProcessResult(argv=argv, returncode=1, stdout=b"", stderr=b"no server", timed_out=False, duration_ms=1.0)

    bundle = NotificationsBundle.from_workspace_config(config, sender=sender, resolver=lambda _h: ("93.184.216.34",),
                                                      desktop_runner=no_tmux_client)
    heard: list[dict[str, str]] = []
    bundle.add_ring_listener(heard.append)
    bundle.router.subscribe("phone", "https://push.example.test/p", scope="workspace-bell", p256dh="BKeyX", auth="AuthX")

    async def run() -> None:
        async with _serve(config, bundle) as (http, base):
            resp = await http.fetch(
                base + "/api/push/bell", method="POST",
                body=urlencode({"w": "beta-win", "p": proj, "s": sid}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"}, raise_error=False,
            )
            assert resp.code == 200 and json.loads(resp.body)["ok"] is True

    asyncio.run(run())
    assert all(call[0] != "osascript" for call in desktop_calls)
    assert sent[-1]["title"] == "beta · 等待批准"
    assert sent[-1]["body"] == "Edit /work/beta/app.py"
    assert heard == [{"source": "bell", "title": "beta · 等待批准", "body": "Edit /work/beta/app.py",
                      "proj": proj, "win": "beta-win", "sid": sid}]
