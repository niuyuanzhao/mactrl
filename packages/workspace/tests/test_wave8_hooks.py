"""Non-browser hook clients (curl/urllib: no Origin, no Sec-Fetch-*) reach their handlers as in legacy."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.evidence import EvidenceStore
from mpdocuments.bundle import DocumentsBundle
from mpdocuments.translation import TranslationCacheStore
from mpexplainer.bundle import ExplainerBundle
from mpexplainer.engine import ExplainerEngine
from mpexplainer.handoff import ConceptHandoffCoordinator
from mpnotifications.bundle import NotificationsBundle
from mpnotifications.router import NotificationRouter
from mpvoice.bundle import VoiceBundle
from mpvoice.drafts import VoiceHub
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.pty_bridge import PtyTerminalService
from mpworkspace.tmux_ops import ensure_systerm_key

_GATE_BODIES = {b"401\n", b"403\n", b"Authentication required\n"}


def _bundles(tmp: Path, config: WorkspaceConfig) -> tuple:
    vapid = tmp / "vapid.key"
    vapid.write_text("test-vapid-private-key", encoding="utf-8")
    os.chmod(vapid, 0o600)
    router = NotificationRouter(tmp / "state" / "push-subs.json", CredentialBroker(), sender=lambda *a: 201,
                                resolver=lambda host: ("93.184.216.34",),
                                vapid_ref=SecretRef(name="vapid", source="plain_file", location=str(vapid)))
    explainer = ExplainerBundle(ExplainerEngine(tmp / "state" / "explainer.sqlite3"),
                                handoff=ConceptHandoffCoordinator(EvidenceStore()), lean_root=config.docs_root)
    return (NotificationsBundle(router), VoiceBundle(VoiceHub(EvidenceStore()), workspace_root=config.docs_root, dispatcher=lambda *a: {"delivered": True}),
            DocumentsBundle(TranslationCacheStore(tmp / "cache" / "translation.sqlite3")), explainer)


def _post(url: str, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> tuple[int, bytes]:
    """Send exactly what a CLI hook sends: no Origin, no Sec-Fetch-*, no cookies."""
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": content_type, **(extra or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as reply:
            return reply.status, reply.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read()


@pytest.fixture
def served(tmp_path):
    (tmp_path / "docs").mkdir()
    sockets = bind_sockets(0, address="127.0.0.1")
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    config = WorkspaceConfig(docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                             allowed_origins={base})
    sleeper = ["/bin/sh", "-c", "sleep 30"]
    terminal = PtyTerminalService(config, main_argv=sleeper, sys_argv=sleeper)
    app = create_workspace_app(config, terminal_service=terminal, bundles=_bundles(tmp_path, config))
    loop = asyncio.new_event_loop()
    server_holder: dict = {}

    async def start() -> None:
        server = HTTPServer(app)
        server.add_sockets(sockets)
        server_holder["server"] = server

    loop.run_until_complete(start())
    import threading

    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield base, config
    finally:
        async def stop() -> None:
            server_holder["server"].stop()
            await asyncio.wait_for(server_holder["server"].close_all_connections(), 5)

        asyncio.run_coroutine_threadsafe(stop(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        close_workspace_app(app)
        loop.close()


def _assert_reached_handler(status: int, body: bytes) -> None:
    assert body not in _GATE_BODIES, (status, body)


def _assert_gate_refuses_foreign_origin(base: str, path: str, body: bytes, ctype: str) -> None:
    status, reply = _post(base + path, body, ctype, {"Origin": "https://evil.example.invalid"})
    assert (status, reply) == (403, b"403\n"), "negative control: a foreign browser origin is refused by the gate"


def test_tmux_bell_hook_curl_client(served):
    base, _ = served
    form = urllib.parse.urlencode({"w": "claude", "p": "/tmp/proj", "s": ""}).encode()
    _assert_reached_handler(*_post(base + "/api/push/bell", form, "application/x-www-form-urlencoded"))
    _assert_gate_refuses_foreign_origin(base, "/api/push/bell", form, "application/x-www-form-urlencoded")


def test_push_notify_hook_client(served):
    base, _ = served
    body = json.dumps({"hook_event_name": "Notification", "message": "done", "cwd": "/tmp/proj"}).encode()
    _assert_reached_handler(*_post(base + "/api/push/notify", body, "application/json"))
    _assert_gate_refuses_foreign_origin(base, "/api/push/notify", body, "application/json")


def test_voice_hook_client(served):
    base, _ = served
    body = json.dumps({"hook_event_name": "Stop", "session_id": "s", "cwd": "/tmp/proj"}).encode()
    _assert_reached_handler(*_post(base + "/api/voice/hook", body, "application/json"))


def test_icloud_pretooluse_hook_client(served):
    base, config = served
    body = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Read",
                       "tool_input": {"file_path": str(config.docs_root / "x.txt")}, "cwd": str(config.docs_root)}).encode()
    status, reply = _post(base + "/api/icloud/hook", body, "application/json")
    _assert_reached_handler(status, reply)
    assert status == 200


def test_systerm_panel_claude_select_client(served):
    base, config = served
    key = ensure_systerm_key(config.resolved_systerm_key_path()).read_text(encoding="ascii").strip().encode("ascii")
    body = json.dumps({"action": "open", "client_pid": 999999}, sort_keys=True, separators=(",", ":")).encode()
    stamp = str(int(time.time()))
    sig = hmac.new(key, stamp.encode() + b"\n" + body, hashlib.sha256).hexdigest()
    status, reply = _post(base + "/api/systerm/panel", body, "application/json",
                          {"X-Systerm-Panel-Ts": stamp, "X-Systerm-Panel-Sig": sig})
    assert (status, json.loads(reply)) == (404, {"ok": False, "delivered": 0, "error": "not_this_page"})


def test_explain_handoff_attest_hook_client(served):
    base, _ = served
    body = json.dumps({"session_id": "s", "transcript_path": "/tmp/x.jsonl"}).encode()
    _assert_reached_handler(*_post(base + "/api/explain/handoff/attest", body, "application/json"))
