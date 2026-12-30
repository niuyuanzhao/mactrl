"""Live Tornado HTTP parity tests for NotificationsBundle /api/push/{key,sub,test,bell,notify}."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from functools import partial
import json
import os
from pathlib import Path
import re
import stat
import threading
from typing import Any
from urllib.parse import quote, urlencode

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.credentials import CredentialBroker, SecretRef
from mpnotifications.bundle import NotificationsBundle, _PushHookState, _read_first_cwd
from mpnotifications.router import NotificationRouter, subscription_client_id
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig, hash_password

_ORIGIN = "https://notify.example.invalid"
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_PASSWORD = "notify-test-passphrase"
_VAPID_PUB = "BElFakePublicVapidKeyForTestingOnly0123456789ABCDEF"
_VAPID_PRIV = "super-secret-vapid-private-key-never-expose"
_SUB_ENDPOINT = "https://push.example.invalid/device/alpha"


def _make_config(tmp_path: Path, *, require_password: bool = True) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    extra: dict[str, Any] = {}
    if require_password:
        salt, digest = hash_password(_PASSWORD)
        extra = {
            "require_password": True,
            "password_salt": salt,
            "password_hash": digest,
            "cookie_secret": "n" * 32,
        }
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN},
        tmux_socket=f"notify-test-{tmp_path.name}",
        **extra,
    )


@asynccontextmanager
async def _serve_notifications(tmp_path: Path, bundle: NotificationsBundle, *, require_password: bool = True, tmux_ops=None):
    config = _make_config(tmp_path, require_password=require_password)
    app = create_workspace_app(config, bundles=(bundle,), tmux_ops=tmux_ops)
    server = HTTPServer(app)
    sockets = bind_sockets(0, "127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    http = AsyncHTTPClient(force_instance=True)
    try:
        yield http, base, app
    finally:
        http.close()
        server.stop()
        await server.close_all_connections()
        close_workspace_app(app)


def _make_router(tmp_path: Path, sent: list[tuple[str, dict[str, Any]]], *, clock, sender=None) -> NotificationRouter:
    key_file = tmp_path / "vapid-private.key"
    key_file.write_text(_VAPID_PRIV, encoding="utf-8")
    os.chmod(key_file, 0o600)

    def _sender(sub, body, _secret, _ips) -> int:
        sent.append((sub["endpoint"], json.loads(body.decode("utf-8"))))
        return 201

    return NotificationRouter(
        tmp_path / "state" / "push-subscriptions.json",
        CredentialBroker(env={}),
        dedup_window_s=0.0,
        target_cooldown_s=0.0,
        sender=sender or _sender,
        max_parallel_sends=8,
        resolver=lambda _host: ("93.184.216.34",),
        vapid_ref=SecretRef(name="vapid", source="plain_file", location=str(key_file)),
        clock=clock,
    )


async def _login_headers(http: AsyncHTTPClient, base: str) -> dict[str, str]:
    login = await http.fetch(
        base + "/login",
        method="POST",
        body=urlencode({"username": "workspace", "password": _PASSWORD, "next": "/"}).encode(),
        headers={**_FETCH, "Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
        raise_error=False,
    )
    assert login.code == 302
    return {**_FETCH, "Cookie": session_cookie(login), "Content-Type": "application/json"}


def session_cookie(response: Any) -> str:
    """Return ``name=value`` for the session cookie the login response set, whatever its name."""
    for raw in response.headers.get_list("Set-Cookie"):
        for name, morsel in SimpleCookie(raw).items():
            if morsel.value:
                return f"{name}={morsel.value}"
    raise AssertionError("login response did not set a session cookie")


def test_push_key_sub_and_test_parity_never_exposes_private_key(tmp_path: Path) -> None:
    """Verify /api/push/key (503 unconfigured vs public key only), /api/push/sub upsert/remove, and /api/push/test."""
    now = [1_000.0]
    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: now[0])

    # 1. Unconfigured VAPID public key returns 503.
    unconfigured = NotificationsBundle(router, vapid_public_key=None)

    async def check_unconfigured() -> None:
        async with _serve_notifications(tmp_path / "unconf", unconfigured) as (http, base, _):
            auth = await _login_headers(http, base)
            resp = await http.fetch(base + "/api/push/key", headers=auth, raise_error=False)
            assert resp.code == 503
            assert _VAPID_PRIV not in resp.body.decode("utf-8", errors="replace")

    asyncio.run(check_unconfigured())

    # 2. Configured VAPID public key + /api/push/sub + /api/push/test.
    bundle = NotificationsBundle(router, vapid_public_key=_VAPID_PUB, clock=lambda: now[0])

    async def check_configured() -> None:
        async with _serve_notifications(tmp_path / "conf", bundle) as (http, base, _):
            # Unauthenticated fails 401.
            unauth = await http.fetch(base + "/api/push/key", headers=_FETCH, raise_error=False)
            assert unauth.code == 401

            auth = await _login_headers(http, base)
            key_resp = await http.fetch(base + "/api/push/key", headers=auth, raise_error=False)
            assert key_resp.code == 200
            assert json.loads(key_resp.body) == {"key": _VAPID_PUB}
            assert _VAPID_PRIV not in key_resp.body.decode("utf-8")

            # Upsert browser subscription via /api/push/sub.
            sub_resp = await http.fetch(
                base + "/api/push/sub",
                method="POST",
                body=json.dumps({
                    "sub": {
                        "endpoint": _SUB_ENDPOINT,
                        "keys": {"p256dh": "pub-p256dh-key", "auth": "auth-token"},
                    }
                }).encode(),
                headers=auth,
                raise_error=False,
            )
            assert sub_resp.code == 200
            assert json.loads(sub_resp.body)["ok"] is True

            # Dispatch test push via /api/push/test.
            test_resp = await http.fetch(
                base + "/api/push/test",
                method="POST",
                body=b"{}",
                headers=auth,
                raise_error=False,
            )
            assert test_resp.code == 200
            test_body = json.loads(test_resp.body)
            assert test_body["ok"] is True
            assert test_body["sent"] == 1
            assert test_body["total"] == 1
            assert test_body["status"] == "dispatched"
            assert len(sent) == 1 and sent[0][0] == _SUB_ENDPOINT

            # Remove subscription via /api/push/sub with remove=True.
            rem_resp = await http.fetch(
                base + "/api/push/sub",
                method="POST",
                body=json.dumps({"sub": {"endpoint": _SUB_ENDPOINT}, "remove": True}).encode(),
                headers=auth,
                raise_error=False,
            )
            assert rem_resp.code == 200 and json.loads(rem_resp.body)["removed"] is True

            # Subsequent test push sees no targets.
            after_rem = await http.fetch(base + "/api/push/test", method="POST", body=b"{}", headers=auth, raise_error=False)
            assert after_rem.code == 200
            assert json.loads(after_rem.body)["status"] == "no_targets"

    asyncio.run(check_configured())


def test_push_bell_debounce_yield_and_notify_precompact_and_security_gates(tmp_path: Path) -> None:
    """Verify bell 20s per-project debounce, 15s ask yield, PreCompact auto-skip vs manual, proxy 403, and transcript containment."""
    now = [2_000.0]
    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: now[0])
    router.subscribe("device-1", _SUB_ENDPOINT, scope="workspace-bell", p256dh="k1", auth="a1")

    sessions_root = (tmp_path / "sessions").resolve()
    sessions_root.mkdir()
    tr_auto = sessions_root / "auto-session.jsonl"
    tr_auto.write_text(json.dumps({"cwd": "/work/proj-auto"}) + "\n", encoding="utf-8")
    tr_manual = sessions_root / "manual-session.jsonl"
    tr_manual.write_text(json.dumps({"cwd": "/work/proj-manual"}) + "\n", encoding="utf-8")
    outside_file = tmp_path / "outside.jsonl"
    outside_file.write_text(json.dumps({"cwd": "/secret"}) + "\n", encoding="utf-8")
    non_jsonl = sessions_root / "notes.txt"
    non_jsonl.write_text("not jsonl\n", encoding="utf-8")

    bundle = NotificationsBundle(
        router,
        vapid_public_key=_VAPID_PUB,
        sessions_root=sessions_root,
        clock=lambda: now[0],
    )

    async def run() -> None:
        async with _serve_notifications(tmp_path, bundle, require_password=True) as (http, base, _):
            # 1. Proxy / browser headers rejected with 403 on BOTH /api/push/bell and /api/push/notify.
            for route in ("/api/push/bell?p=/work/a", "/api/push/notify"):
                for hdr_name, hdr_val in (
                    ("Origin", _ORIGIN),
                    ("Sec-Fetch-Site", "same-origin"),
                    ("X-Forwarded-For", "198.51.100.5"),
                    ("X-Real-IP", "198.51.100.5"),
                    ("Tailscale-User-Login", "user@example.invalid"),
                ):
                    blocked = await http.fetch(
                        base + route,
                        method="POST",
                        body=b"{}",
                        headers={"Content-Type": "application/json", hdr_name: hdr_val},
                        raise_error=False,
                    )
                    assert blocked.code == 403, (route, hdr_name)

            # 2. Per-project 20s debounce: proj A fires, immediate repeat A debounces, proj B passes!
            b1 = await http.fetch(base + "/api/push/bell?p=/work/proj-a&w=win-a&s=sid-a", method="POST", body=b"", raise_error=False)
            assert b1.code == 200 and json.loads(b1.body)["sent"] == 1
            b2 = await http.fetch(base + "/api/push/bell?p=/work/proj-a&w=win-a", method="POST", body=b"", raise_error=False)
            assert b2.code == 200 and json.loads(b2.body)["skipped"] == "debounced"
            b3 = await http.fetch(base + "/api/push/bell?p=/work/proj-b&w=win-b", method="POST", body=b"", raise_error=False)
            assert b3.code == 200 and json.loads(b3.body)["sent"] == 1

            # After 20s, proj A can fire again.
            now[0] += 20.1
            b4 = await http.fetch(base + "/api/push/bell?p=/work/proj-a", method="POST", body=b"", raise_error=False)
            assert b4.code == 200 and json.loads(b4.body)["sent"] == 1

            # 3. Notification(permission_prompt) fires immediately in ask bucket, then bell yields for 15s!
            now[0] += 30.0
            ask = await http.fetch(
                base + "/api/push/notify",
                method="POST",
                body=json.dumps({
                    "hook_event_name": "Notification",
                    "notification_type": "permission_prompt",
                    "cwd": "/work/proj-ask",
                }).encode(),
                headers={"Content-Type": "application/json"},
                raise_error=False,
            )
            assert ask.code == 200 and json.loads(ask.body)["sent"] == 1

            now[0] += 5.0
            yielded = await http.fetch(base + "/api/push/bell?p=/work/proj-ask", method="POST", body=b"", raise_error=False)
            assert yielded.code == 200 and json.loads(yielded.body)["skipped"] == "same-event"

            now[0] += 11.0  # Total 16s > 15s yield window -> bell now dispatches.
            after_yield = await http.fetch(base + "/api/push/bell?p=/work/proj-ask", method="POST", body=b"", raise_error=False)
            assert after_yield.code == 200 and json.loads(after_yield.body)["sent"] == 1

            # 4. PreCompact auto -> SessionStart(source=compact) skipped; manual -> dispatched!
            pre_auto = await http.fetch(
                base + "/api/push/notify",
                method="POST",
                body=json.dumps({
                    "hook_event_name": "PreCompact",
                    "trigger": "auto",
                    "transcript_path": str(tr_auto),
                }).encode(),
                headers={"Content-Type": "application/json"},
                raise_error=False,
            )
            assert pre_auto.code == 200 and json.loads(pre_auto.body) == {"ok": True, "noted": "auto"}

            start_auto = await http.fetch(
                base + "/api/push/notify",
                method="POST",
                body=json.dumps({
                    "hook_event_name": "SessionStart",
                    "source": "compact",
                    "transcript_path": str(tr_auto),
                }).encode(),
                headers={"Content-Type": "application/json"},
                raise_error=False,
            )
            assert start_auto.code == 200 and json.loads(start_auto.body) == {"ok": True, "skipped": "auto-compact"}

            pre_manual = await http.fetch(
                base + "/api/push/notify",
                method="POST",
                body=json.dumps({
                    "hook_event_name": "PreCompact",
                    "trigger": "manual",
                    "transcript_path": str(tr_manual),
                }).encode(),
                headers={"Content-Type": "application/json"},
                raise_error=False,
            )
            assert pre_manual.code == 200 and json.loads(pre_manual.body) == {"ok": True, "noted": "manual"}

            start_manual = await http.fetch(
                base + "/api/push/notify",
                method="POST",
                body=json.dumps({
                    "hook_event_name": "SessionStart",
                    "source": "compact",
                    "transcript_path": str(tr_manual),
                }).encode(),
                headers={"Content-Type": "application/json"},
                raise_error=False,
            )
            assert start_manual.code == 200
            manual_body = json.loads(start_manual.body)
            assert manual_body["sent"] == 1
            assert sent[-1][1]["source"] == "compact"
            assert sent[-1][1]["proj"] == "/work/proj-manual"

            # 5. Out-of-root or non-.jsonl transcript_path MUST be rejected fail-closed with 403!
            for bad_path in (str(outside_file), str(non_jsonl), "../outside.jsonl"):
                bad_resp = await http.fetch(
                    base + "/api/push/notify",
                    method="POST",
                    body=json.dumps({
                        "hook_event_name": "PreCompact",
                        "trigger": "manual",
                        "transcript_path": bad_path,
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                    raise_error=False,
                )
                assert bad_resp.code == 403, bad_path

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Stream 7b-3 adversarial-review hardening regressions (findings 4 and 10)
# ---------------------------------------------------------------------------

_VALID_P256DH = "B" + "Qk9HVVMtcDI1NmRoLWtleS1mb3ItdGVzdHMtb25seQ" * 2 + "A"
_VALID_AUTH = "dGVzdC1hdXRoLXNlY3JldA"


def test_finding4_push_hooks_reject_dns_rebinding_host_and_extended_proxy_headers(tmp_path: Path) -> None:
    """POST /api/push/{bell,notify} require a loopback Host and reject any proxy/browser header, even empty."""
    now = [3_000.0]
    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: now[0])
    router.subscribe("device-1", _SUB_ENDPOINT, scope="workspace-bell", p256dh="k1", auth="a1")
    bundle = NotificationsBundle(router, sessions_root=tmp_path / "sessions", clock=lambda: now[0])

    async def run() -> None:
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            port = base.rsplit(":", 1)[1]

            async def post(route: str, headers: dict[str, str], body: bytes = b"{}"):
                return await http.fetch(
                    base + route,
                    method="POST",
                    body=body,
                    headers={"Content-Type": "application/json", **headers},
                    raise_error=False,
                )

            for route in ("/api/push/bell?p=/work/a", "/api/push/notify"):
                for host in (
                    "evil.example.invalid",
                    f"evil.example.invalid:{port}",
                    f"127.0.0.1.evil.example.invalid:{port}",
                    "127.0.0.1:0",
                    "127.0.0.1:65536",
                    "localhost:http",
                    "[::1",
                    "::1",
                ):
                    assert (await post(route, {"Host": host})).code == 403, (route, host)
                for name, value in (
                    ("Forwarded", "for=203.0.113.9"),
                    ("Via", "1.1 proxy"),
                    ("Referer", "https://evil.example.invalid/"),
                    ("X-Forwarded-Host", "evil.example.invalid"),
                    ("X-Forwarded-Proto", "https"),
                    ("Sec-Fetch-Mode", "cors"),
                    ("Sec-Fetch-Dest", "empty"),
                    ("Sec-Fetch-User", "?1"),
                    ("Origin", ""),
                    ("Forwarded", ""),
                    ("Sec-Fetch-Mode", ""),
                ):
                    assert (await post(route, {name: value})).code == 403, (route, name, value)
            assert sent == []

            notify_ok = await post(
                "/api/push/notify",
                {"Host": f"localhost:{port}"},
                json.dumps({"hook_event_name": "Notification", "notification_type": "idle_prompt"}).encode(),
            )
            assert notify_ok.code == 200 and json.loads(notify_ok.body)["skipped"] == "kind"
            bell_ok = await post("/api/push/bell?p=/work/ok", {"Host": f"[::1]:{port}"}, b"")
            assert bell_ok.code == 200 and json.loads(bell_ok.body)["sent"] == 1

    asyncio.run(run())


def test_finding10_bell_tuple_keys_make_ask_collision_impossible_and_strip_controls(tmp_path: Path) -> None:
    """A crafted '\\x00ask' project can neither collide with nor debounce the permission-prompt bucket."""
    now = [4_000.0]
    state = _PushHookState(clock=lambda: now[0])
    unrelated_bell = ("/work/z\x00ask", "bell", "", "")
    ask = ("/work/z", "ask", "", "")
    assert state.reserve(unrelated_bell) is None
    state.finish(unrelated_bell, True)
    assert state.reserve(ask) is None
    state.finish(ask, True)
    assert state.reserve(("/work/z", "bell", "", "")) == "same-event"
    assert state.reserve(unrelated_bell) == "debounced"

    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: now[0])
    router.subscribe("device-1", _SUB_ENDPOINT, scope="workspace-bell", p256dh="k1", auth="a1")
    bundle = NotificationsBundle(router, sessions_root=tmp_path / "sessions", clock=lambda: now[0])

    async def run() -> None:
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            crafted = await http.fetch(
                base + "/api/push/bell",
                method="POST",
                body=json.dumps({"p": "/work/y\u0000ask", "w": "win\u0007x", "s": "sid\u001b1"}).encode(),
                headers={"Content-Type": "application/json"},
                raise_error=False,
            )
            assert crafted.code == 200 and json.loads(crafted.body)["sent"] == 1
            assert sent[-1][1]["proj"] == "/work/yask"
            assert sent[-1][1]["win"] == "winx"
            assert sent[-1][1]["sid"] == "sid1"

            ask = await http.fetch(
                base + "/api/push/notify",
                method="POST",
                body=json.dumps({
                    "hook_event_name": "Notification",
                    "notification_type": "permission_prompt",
                    "cwd": "/work/y",
                }).encode(),
                headers={"Content-Type": "application/json"},
                raise_error=False,
            )
            assert ask.code == 200 and json.loads(ask.body)["sent"] == 1
            assert sent[-1][1]["source"] == "permission_prompt"

            yielded = await http.fetch(base + "/api/push/bell?p=/work/y", method="POST", body=b"", raise_error=False)
            assert yielded.code == 200 and json.loads(yielded.body)["skipped"] == "same-event"
            assert len(sent) == 2

    asyncio.run(run())


def test_live_events_sse_delivers_test_and_bell_without_webpush_subscriptions(tmp_path: Path) -> None:
    """/api/push/events requires auth, emits watch_sync, and streams live test/bell notifications even with 0 Web Push subs."""
    from mpcore.watch import SseParser

    now = [5_000.0]
    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: now[0])
    bundle = NotificationsBundle(router, vapid_public_key=_VAPID_PUB, sessions_root=tmp_path / "sessions", clock=lambda: now[0])

    async def run() -> None:
        async with _serve_notifications(tmp_path, bundle, require_password=True) as (http, base, _):
            # Unauthenticated SSE fails closed with 401.
            unauth = await http.fetch(base + "/api/push/events", headers=_FETCH, raise_error=False)
            assert unauth.code == 401

            auth = await _login_headers(http, base)
            bad = await http.fetch(base + "/api/push/events?after=nope", headers=auth, raise_error=False)
            assert bad.code == 400

            # With zero live listeners, live test reports no_targets.
            empty_test = await http.fetch(
                base + "/api/push/test",
                method="POST",
                body=json.dumps({"mode": "live"}).encode(),
                headers=auth,
                raise_error=False,
            )
            assert empty_test.code == 200
            assert json.loads(empty_test.body)["status"] == "no_targets"

            parser = SseParser()
            received: list[tuple[str | None, dict[str, Any]]] = []
            got_sync = asyncio.Event()
            got_bell = asyncio.Event()

            def on_chunk(chunk: bytes) -> None:
                for ev in parser.feed(chunk):
                    data = json.loads(ev.data)
                    received.append((ev.event, data))
                    if ev.event == "watch_sync":
                        got_sync.set()
                    if data.get("source") == "bell":
                        got_bell.set()

            stream_task = http.fetch(
                base + "/api/push/events",
                headers={k: v for k, v in auth.items() if k != "Content-Type"},
                streaming_callback=on_chunk,
                request_timeout=10.0,
                raise_error=False,
            )
            try:
                await asyncio.wait_for(got_sync.wait(), timeout=3.0)
                assert bundle.live_subscriber_count() == 1
                assert bundle.live_subscriber_count("local") == 1

                # Live test dispatches over SSE without touching Web Push.
                live_test = await http.fetch(
                    base + "/api/push/test",
                    method="POST",
                    body=json.dumps({"mode": "live", "title": "Desktop Test", "body": "Hello desktop"}).encode(),
                    headers=auth,
                    raise_error=False,
                )
                assert live_test.code == 200
                live_body = json.loads(live_test.body)
                assert live_body["ok"] is True and live_body["sent"] == 1 and live_body["mode"] == "live"
                assert sent == []

                # All-mode test also succeeds via live listeners even with 0 Web Push subs.
                all_test = await http.fetch(
                    base + "/api/push/test",
                    method="POST",
                    body=json.dumps({"mode": "all", "title": "All Test", "body": "Hello all"}).encode(),
                    headers=auth,
                    raise_error=False,
                )
                assert all_test.code == 200
                all_body = json.loads(all_test.body)
                assert all_body["ok"] is True and all_body["live_sent"] == 1 and all_body["status"] == "dispatched"

                # Loopback bell delivers to SSE even when router has 0 Web Push subscriptions.
                bell = await http.fetch(base + "/api/push/bell?p=/work/desktop-proj&w=win-d&s=sid-d", method="POST", body=b"", raise_error=False)
                assert bell.code == 200
                await asyncio.wait_for(got_bell.wait(), timeout=3.0)
                msgs = [data for ev, data in received if ev == "message"]
                assert any(m["type"] == "notification" and m["title"] == "Desktop Test" and m["source"] == "test" for m in msgs)
                assert any(m["type"] == "notification" and m["source"] == "bell" and m["proj"] == "/work/desktop-proj" for m in msgs)
            finally:
                bundle.close()
                await asyncio.wait_for(stream_task, timeout=3.0)
            assert bundle.live_subscriber_count() == 0

    asyncio.run(run())


def test_bell_accepts_tmux_alert_bell_curl_form_body(tmp_path: Path) -> None:
    """Contract: tmux alert-bell posts `curl --data-urlencode w=.. p=.. s=..` as a form body with no Origin."""
    now = [5_000.0]
    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: now[0])
    router.subscribe("device-1", _SUB_ENDPOINT, scope="workspace-bell", p256dh="k1", auth="a1")
    bundle = NotificationsBundle(router, sessions_root=tmp_path / "sessions", clock=lambda: now[0])
    window = "构建 窗口"
    project = "/work/my proj $HOME;rm"
    session = "sid 1;$x"

    def _curl_form(fields: list[tuple[str, str]]) -> bytes:
        # Mirrors curl --data-urlencode: every reserved byte percent-encoded, spaces as %20.
        return "&".join(f"{name}={quote(value, safe='')}" for name, value in fields).encode("ascii")

    async def run() -> None:
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            port = base.rsplit(":", 1)[1]
            curl_headers = {
                "Host": f"127.0.0.1:{port}",
                "User-Agent": "curl/8.7.1",
                "Accept": "*/*",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            body = _curl_form([("w", window), ("p", project), ("s", session)])
            assert b"%20" in body and b"%24" in body and b"%3B" in body

            first = await http.fetch(base + "/api/push/bell", method="POST", body=body, headers=curl_headers, raise_error=False)
            assert first.code == 200, first.body
            assert json.loads(first.body)["sent"] == 1
            payload = sent[-1][1]
            assert payload["source"] == "bell"
            assert payload["proj"] == project
            assert payload["win"] == window
            assert payload["sid"] == session
            # Legacy compose_notice: "<project basename> · <state>"; no transcript means "waiting for reply".
            assert payload["title"] == "my proj $HOME;rm · Waiting for reply"
            assert payload["body"] == "A task needs your attention."
            assert payload["tag"] == "bell:" + project

            # The bell is recorded under the (project, bell) bucket: an immediate repeat debounces.
            repeat = await http.fetch(base + "/api/push/bell", method="POST", body=body, headers=curl_headers, raise_error=False)
            assert repeat.code == 200 and json.loads(repeat.body)["skipped"] == "debounced"

            # Form values receive the same control stripping and length bounds as JSON.
            noisy = _curl_form([("w", "w\u0000" + "x" * 80), ("p", "/work/other\u0000ask"), ("s", "s\u001b" * 100)])
            third = await http.fetch(base + "/api/push/bell", method="POST", body=noisy, headers=curl_headers, raise_error=False)
            assert third.code == 200 and json.loads(third.body)["sent"] == 1
            assert sent[-1][1]["proj"] == "/work/otherask"
            assert sent[-1][1]["win"] == "w" + "x" * 39
            assert sent[-1][1]["sid"] == "s" * 64
            assert len(sent) == 2

    asyncio.run(run())


def test_finding10_push_sub_and_subscribe_reject_invalid_p256dh_and_auth(tmp_path: Path) -> None:
    """p256dh/auth must be bounded non-whitespace base64url strings on /api/push/sub and /api/push/subscribe."""
    now = [6_000.0]
    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: now[0])
    bundle = NotificationsBundle(router, vapid_public_key=_VAPID_PUB, clock=lambda: now[0])

    async def run() -> None:
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            auth = await _login_headers(http, base)

            async def post(path: str, data: dict[str, Any]):
                return await http.fetch(base + path, method="POST", body=json.dumps(data).encode(), headers=auth, raise_error=False)

            invalid = ("", "   ", "short", "has space in key", "a" * 300, "abc+/defghijk==", "validkeyvalue\n", "abcdefgh===", "abcdefgh=x")
            for bad in invalid:
                for field in ("p256dh", "auth"):
                    keys = {"p256dh": _VALID_P256DH, "auth": _VALID_AUTH, field: bad}
                    parity = await post("/api/push/sub", {"sub": {"endpoint": _SUB_ENDPOINT, "keys": keys}})
                    assert parity.code == 400, (field, bad)
                    direct = await post(
                        "/api/push/subscribe",
                        {"client_id": "c1", "endpoint": _SUB_ENDPOINT, "scope": "workspace-bell", **keys},
                    )
                    assert direct.code == 400, (field, bad)
            assert (await post("/api/push/sub", {"sub": {"endpoint": _SUB_ENDPOINT}})).code == 400
            assert (await post("/api/push/sub", {"sub": {"endpoint": _SUB_ENDPOINT, "keys": {}}})).code == 400
            assert not (tmp_path / "state" / "push-subscriptions.json").exists()

            ok = await post("/api/push/sub", {"sub": {"endpoint": _SUB_ENDPOINT, "keys": {"p256dh": _VALID_P256DH, "auth": _VALID_AUTH}}})
            assert ok.code == 200 and json.loads(ok.body)["subscribed"] is True
            ok2 = await post(
                "/api/push/subscribe",
                {"client_id": "c2", "endpoint": _SUB_ENDPOINT, "scope": "workspace-bell", "p256dh": _VALID_P256DH, "auth": _VALID_AUTH + "=="},
            )
            assert ok2.code == 201
            assert sent == []

    asyncio.run(run())


def test_finding10_read_first_cwd_bounds_line_reads_for_huge_jsonl_lines(tmp_path: Path, monkeypatch) -> None:
    """_read_first_cwd never allocates an unbounded line and skips oversized lines without parsing fragments."""
    huge_then_cwd = tmp_path / "huge.jsonl"
    huge_then_cwd.write_text(
        '{"cwd": "/evil/' + "x" * (2 * 1024 * 1024) + '"}\n' + json.dumps({"cwd": "/work/after-huge"}) + "\n",
        encoding="utf-8",
    )
    giant = tmp_path / "giant.jsonl"
    giant.write_text('{"pad": "' + "y" * (8 * 1024 * 1024) + '"}\n' + json.dumps({"cwd": "/work/too-late"}) + "\n", encoding="utf-8")
    normal = tmp_path / "normal.jsonl"
    normal.write_text(json.dumps({"type": "meta"}) + "\n" + json.dumps({"cwd": "/work/normal\u0007"}) + "\n", encoding="utf-8")

    sizes: list[int] = []
    real_open = Path.open

    class _SpyHandle:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def readline(self, size: int = -1) -> str:
            sizes.append(size)
            return self._inner.readline(size)

        def __iter__(self):
            raise AssertionError("unbounded line iteration is forbidden")

        def __enter__(self) -> "_SpyHandle":
            self._inner.__enter__()
            return self

        def __exit__(self, *exc: Any) -> Any:
            return self._inner.__exit__(*exc)

    def _spy_open(self: Path, *args: Any, **kwargs: Any) -> _SpyHandle:
        return _SpyHandle(real_open(self, *args, **kwargs))

    monkeypatch.setattr(Path, "open", _spy_open)
    assert _read_first_cwd(huge_then_cwd, "fallback") == "/work/after-huge"
    assert _read_first_cwd(giant, "fallback") == "fallback"
    assert _read_first_cwd(normal, "fallback") == "/work/normal"
    assert sizes and all(0 < size <= 65_536 for size in sizes)



def test_push_sub_accepts_extra_browser_subscription_fields(tmp_path: Path) -> None:
    sent: list[tuple[str, dict[str, Any]]] = []
    router = _make_router(tmp_path, sent, clock=lambda: 1000.0)
    bundle = NotificationsBundle(router, vapid_public_key=_VAPID_PUB)

    async def run() -> None:
        async with _serve_notifications(tmp_path, bundle, require_password=False) as (http, base, _):
            resp = await http.fetch(
                base + "/api/push/sub",
                method="POST",
                headers={**_FETCH, "Content-Type": "application/json"},
                body=json.dumps({
                    "sub": {
                        "endpoint": _SUB_ENDPOINT,
                        "expirationTime": None,
                        "keys": {"p256dh": _VALID_P256DH, "auth": _VALID_AUTH},
                        "options": {"userVisibleOnly": True},
                        "extraBrowserProp": "ignored",
                    }
                }).encode(),
                raise_error=False,
            )
            assert resp.code == 200, (resp.code, resp.body)

    asyncio.run(run())


async def _post_json(http, base, route, raw, *, headers=None):
    result = await http.fetch(base + route, method="POST", body=json.dumps(raw).encode(),
                              headers={"Content-Type": "application/json", **(headers or {})}, raise_error=False)
    assert result.code == 200, (result.code, result.body)
    return json.loads(result.body)


def test_inflight_hook_reservation_excludes_only_the_same_identity():
    state = _PushHookState(clock=lambda: 1000.0)
    first = ("/work/project", "ask", "", "@1")
    second = ("/work/project", "ask", "", "@2")
    assert state.reserve(first) is None
    assert state.reserve(first) == "debounced"
    assert state.reserve(second) is None
    bell1, bell2 = ((first[0], "bell", "", wid) for wid in ("@1", "@2"))
    assert state.reserve(bell1) is None
    state.finish(bell1, False)
    state.finish(first, True)
    state.finish(second, False)
    assert state.reserve(bell1) == "same-event"
    assert state.reserve(bell2) is None
    state.finish(bell2, False)
    assert state.reserve(second) is None


def test_session_and_window_identity_controls_debounce_and_yield(tmp_path):
    sent = []
    router = _make_router(tmp_path, sent, clock=lambda: 1000.0)
    router.subscribe("phone", _SUB_ENDPOINT, scope="workspace-bell", p256dh="stub", auth="stub")
    bundle = NotificationsBundle(router)

    async def check():
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            post = partial(_post_json, http, base)
            ask = {"hook_event_name": "Notification", "notification_type": "permission_prompt",
                   "cwd": "/same/path", "session_id": "first-session"}
            assert (await post("/api/push/notify", ask))["sent"] == 1
            assert sent[-1][1]["sid"] == "first-session"
            assert sent[-1][1]["title"].endswith(bundle._composer.messages.state_waiting_approval)
            assert (await post("/api/push/bell", {"p": "/same/path", "s": "first-session"}))["skipped"] == "same-event"
            assert (await post("/api/push/bell", {"p": "/same/path", "s": "second-session"}))["sent"] == 1
            assert (await post("/api/push/bell", {"p": "/same/path", "s": "third-session"}))["sent"] == 1
            for wid in ("@1", "@2"):
                assert (await post("/api/push/bell?wid=" + quote(wid), {"p": "/other/path", "pid": "%1"}))["sent"] == 1
                assert sent[-1][1]["wid"] == wid and sent[-1][1]["pid"] == "%1"
            assert sent[-2][1]["tag"] != sent[-1][1]["tag"]
            for sid in ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeef"):
                assert (await post("/api/push/bell", {"p": "/" + "x" * 149, "s": sid}))["sent"] == 1
            assert sent[-2][1]["tag"][:120] != sent[-1][1]["tag"][:120]
            assert (await post("/api/push/bell", {"p": "/other/path"}))["skipped"] == "debounced"

    asyncio.run(check())


def test_undelivered_permission_prompt_cannot_suppress_next_bell(tmp_path):
    router = _make_router(tmp_path, [], clock=lambda: 1000.0)

    class Desktop:
        enabled = True

        def dispatch(self, _title, _body):
            return {"delivered": False}

    bundle = NotificationsBundle(router, desktop=Desktop())
    watch_refresh = threading.Event()

    class TmuxOps:
        def _notify_windows_changed(self):
            watch_refresh.set()

    async def check():
        async with _serve_notifications(tmp_path, bundle, tmux_ops=TmuxOps()) as (http, base, _):
            ask = await _post_json(http, base, "/api/push/notify", {
                "notification_type": "permission_prompt", "cwd": "/work/project", "session_id": "session-A",
            })
            assert ask["total"] == ask["live_sent"] == 0
            assert await asyncio.to_thread(watch_refresh.wait, 2)
            await asyncio.gather(*bundle._desktop_tasks)
            live = bundle._watch_hub.subscribe()
            token = bundle._register_live_sub("local", live)
            try:
                bell = await _post_json(http, base, "/api/push/bell", {"p": "/work/project", "s": "session-A"})
                assert bell["live_sent"] == 1 and "skipped" not in bell
                assert (await live.get(timeout=2)).event == "watch_sync"
                assert (await live.get(timeout=2)).data["source"] == "bell"
            finally:
                bundle._unregister_live_sub(token)
                live.close()

    asyncio.run(check())


def test_post_compact_and_consumed_legacy_trigger_and_transcript_sid(tmp_path):
    sent = []
    router = _make_router(tmp_path, sent, clock=lambda: 1000.0)
    router.subscribe("phone", _SUB_ENDPOINT, scope="workspace-bell", p256dh="stub", auth="stub")
    root = tmp_path / "sessions"
    root.mkdir()
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    transcript = root / f"{sid}.jsonl"
    transcript.write_text(json.dumps({"cwd": "/work/repo"}) + "\n", encoding="utf-8")
    bundle = NotificationsBundle(router, sessions_root=root)

    async def check():
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            post = partial(_post_json, http, base, "/api/push/notify")
            legacy = {"hook_event_name": "SessionStart", "source": "compact", "transcript_path": str(transcript)}
            assert (await post({**legacy, "hook_event_name": "PreCompact", "trigger": "auto"}))["noted"] == "auto"
            assert (await post(legacy))["skipped"] == "auto-compact"
            assert (await post(legacy))["sent"] == 1
            assert sent[-1][1]["source"] == "compact" and sent[-1][1]["sid"] == sid
            assert (await post({"hook_event_name": "PostCompact", "trigger": "auto"}))["skipped"] == "auto-compact"
            assert (await post({"hook_event_name": "PostCompact", "trigger": "manual", "cwd": "/manual"}))["sent"] == 1
            assert sent[-1][1]["source"] == "compact"
            assert sent[-1][1]["title"].endswith(bundle._composer.messages.state_compacted)
            assert (await post({"hook_event_name": "Notification", "notification_type": "permission_prompt",
                                "transcript_path": str(transcript)}))["sent"] == 1
            assert sent[-1][1]["sid"] == sid
            assert sent[-1][1]["title"].endswith(bundle._composer.messages.state_waiting_approval)
            invalid = await http.fetch(base + "/api/push/notify", method="POST",
                                       body=b'{"hook_event_name":"Stop","notification_type":"permission_prompt"}',
                                       raise_error=False)
            assert invalid.code == 400

    asyncio.run(check())


def test_targeted_device_test_rotation_and_masked_ack_ledger(tmp_path, caplog):
    caplog.set_level("INFO", logger="mpnotifications.bundle")
    sent = []
    windows = "https://wns2-ch1p.notify.windows.com/windows-endpoint-token"
    old = "https://web.push.apple.com/expired-endpoint-token"
    renewed = "https://web.push.apple.com/renewed-endpoint-token"
    gone = "https://web.push.apple.com/gone-endpoint-token"

    def send(sub, data, *_):
        sent.append((sub["endpoint"], json.loads(data)))
        return 410 if sub["endpoint"] in {old, gone} else 201

    router = _make_router(tmp_path, sent, clock=lambda: 1000.0, sender=send)
    bundle = NotificationsBundle(router)

    async def check():
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            auth = await _login_headers(http, base)
            post = partial(_post_json, http, base, headers=auth)

            async def register(endpoint, **extra):
                return await post("/api/push/sub", {"sub": {"endpoint": endpoint,
                                   "keys": {"p256dh": _VALID_P256DH, "auth": _VALID_AUTH}}, **extra})

            await register(windows)
            await register(old)
            await register(gone)
            targeted = await post("/api/push/test", {"endpoint": old})
            assert targeted["ok"] is targeted["all_ok"] is targeted["partial"] is False
            assert targeted["sent"] == 0 and targeted["failed"] == targeted["total"] == 1
            assert targeted["targets"][0]["http_status"] == 410
            assert targeted["targets"][0]["host"] == "web.push.apple.com"
            assert [endpoint for endpoint, _ in sent] == [old]
            rotation = await register(renewed, previous_endpoint=gone)
            assert rotation["replaced"] is True and rotation["count"] == 2
            assert (await post("/api/push/test", {"endpoint": gone}))["status"] == "no_targets"
            await register(gone)
            aggregate = await post("/api/push/test", {"endpoint": gone, "client_id": subscription_client_id(windows)})
            assert aggregate["ok"] and aggregate["partial"] and not aggregate["all_ok"]
            assert aggregate["failed"] == aggregate["sent"] == 1
            assert {item["host"] for item in aggregate["targets"]} == {"web.push.apple.com", "wns2-ch1p.notify.windows.com"}

            stream = bundle._watch_hub.subscribe()
            token = bundle._register_live_sub("local", stream)
            try:
                assert (await stream.get(timeout=2)).event == "watch_sync"
                bell = await _post_json(http, base, "/api/push/bell", {"p": "/" + "x" * 149, "s": "session-long"})
                live = (await stream.get(timeout=2)).data
            finally:
                bundle._unregister_live_sub(token)
                stream.close()
            notification_id = bell["notification_id"]
            assert re.fullmatch("[0-9a-f]{32}", notification_id)
            assert live["id"] == live["event_id"] == notification_id
            assert sent[-1][1]["id"] == sent[-1][1]["notification_id"] == sent[-1][1]["event_id"] == notification_id
            ack = {"id": notification_id, "shown": True, "endpoint": renewed, "err": old}
            assert (await post("/api/push/ack", ack))["acked"] is True
            assert (await post("/api/push/ack", ack))["acked"] is False
            ledger = bundle._ledger_path.read_text(encoding="utf-8")
            assert stat.S_IMODE(bundle._ledger_path.stat().st_mode) == 0o600
            records = [json.loads(line) for line in ledger.splitlines()]
            assert records[-2]["ack"] == {"acked": True, "shown": True}
            assert records[-2]["notification_id"] == records[-2]["event_id"] == notification_id
            assert records[-2]["targets"][0]["client_id"] == subscription_client_id(renewed)
            for secret in (windows, old, renewed, gone, _VALID_P256DH, _VALID_AUTH, _VAPID_PRIV,
                           "windows-endpoint-token", "expired-endpoint-token", "renewed-endpoint-token", "gone-endpoint-token"):
                assert secret not in ledger and secret not in caplog.text

    asyncio.run(check())


@pytest.mark.parametrize("unexpected_error", [False, True])
def test_slow_or_failing_push_does_not_block_live_desktop_voice(tmp_path, monkeypatch, unexpected_error):
    from mpnotifications import bundle as implementation

    started, failed, desktop, apple = (threading.Event() for _ in range(4))
    blocked_url = "https://wns2-ch1p.notify.windows.com/stub"
    apple_url = "https://web.push.apple.com/stub"
    monkeypatch.setattr(implementation, "_PUSH_RESPONSE_WAIT_S", 0.15)

    def send(sub, *_):
        if sub["endpoint"] == blocked_url:
            started.set()
            assert failed.wait(3)
            raise OSError("unavailable endpoint")
        apple.set()
        return 201

    class Desktop:
        enabled = True

        def dispatch(self, _title, _body):
            desktop.set()
            return {"delivered": True}

    router = _make_router(tmp_path, [], clock=lambda: 1000.0, sender=send)
    for client_id, endpoint in (("slow", blocked_url), ("apple", apple_url)):
        router.subscribe(client_id, endpoint, scope="workspace-bell", p256dh="stub", auth="stub")
    if unexpected_error:
        def crash(*_args, **_kwargs):
            raise RuntimeError("unexpected dispatch error")
        monkeypatch.setattr(router, "dispatch", crash)
    bundle = NotificationsBundle(router, desktop=Desktop())
    heard = []
    bundle.add_ring_listener(heard.append)

    async def check():
        async with _serve_notifications(tmp_path, bundle) as (http, base, _):
            live = bundle._watch_hub.subscribe()
            token = bundle._register_live_sub("serve", live)
            try:
                assert (await live.get(timeout=2)).event == "watch_sync"
                request = asyncio.create_task(_post_json(http, base, "/api/push/bell", {"p": "/work/project"}))
                assert (await live.get(timeout=2)).data["source"] == "bell"
                assert await asyncio.to_thread(desktop.wait, 2)
                assert len(heard) == 1 and heard[0]["source"] == "bell"
                result = await asyncio.wait_for(request, 2)
                assert result["live_sent"] == 1
                if unexpected_error:
                    assert result["status"] == "error"
                else:
                    assert started.is_set() and apple.is_set()
                    assert result["status"] == "pending" and len(bundle._push_tasks) == 1
                    failed.set()
                    receipt, = await asyncio.wait_for(asyncio.gather(*bundle._push_tasks), 2)
                    assert [target.status for target in receipt.targets] == ["transport_error", "accepted"]
            finally:
                failed.set()
                bundle._unregister_live_sub(token)
                live.close()

    asyncio.run(check())


def test_composer_deadline_falls_back_without_504(tmp_path):
    from mpnotifications.messages import NotificationMessages

    release = threading.Event()
    started = threading.Event()

    class BlockingComposer:
        messages = NotificationMessages()

        def compose(self, *_args):
            started.set()
            release.wait(3)
            return "late title", "late body", "late tag"

    sent = []
    router = _make_router(tmp_path, sent, clock=lambda: 1000.0)
    router.subscribe("device", _SUB_ENDPOINT, scope="workspace-bell", p256dh="stub", auth="stub")
    bundle = NotificationsBundle(router, composer=BlockingComposer(), composition_timeout_s=0.05)

    async def check():
        async with _serve_notifications(tmp_path, bundle) as (http, base, app):
            try:
                result = await asyncio.wait_for(_post_json(http, base, "/api/push/notify", {
                    "notification_type": "permission_prompt", "cwd": "/work/project",
                }), 2)
                assert started.is_set()
                assert app.settings["workspace_pool"].active_count == 0, "late composer must not occupy a foreground worker"
                assert result["sent"] == 1
                assert sent[0][1]["title"] == "project · " + BlockingComposer.messages.state_waiting_approval
                assert sent[0][1]["body"] == BlockingComposer.messages.fallback_body
            finally:
                release.set()

    asyncio.run(check())
