"""Voice copilot protocol, approval gate, guardrail, and hook-security regressions (legacy wire protocol)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
import json
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlencode

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.evidence import EvidenceStore
from mpvoice.budget import RealtimeQuota, extract_quota_cooldown
from mpvoice.bundle import VoiceBundle, build_copilot
from mpvoice.classify import _classify_permission_tier, classify_permission_request
from mpvoice.drafts import VoiceHub
from mpvoice.messages import VoiceMessages, format_duration, load_voice_messages
from mpvoice.ws_server import (
    AUDIO_CHUNK_BYTES,
    MAX_FALLBACK_PCM_BYTES,
    VoiceBackends,
    VoiceRuntimeController,
    localized_sanitizer,
    sanitize_spoken_text,
    trim_fallback_history,
)
from mpworkspace.app import BaseHandler, close_workspace_app, create_workspace_app
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig, hash_password

_ORIGIN = "https://voice.example.invalid"
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_PASSWORD = "voice-test-passphrase"
_TIMEOUT = 5.0
_PCM = b"\x10\x27" * 4800  # 0.2 s, one 9600-byte frame, non-silent.


def _hook(tool: str, tool_input: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"hook_event_name": "PermissionRequest", "session_id": "s1", "tool_name": tool, "tool_input": tool_input, **extra}


def _make_config(tmp_path: Path, *, require_password: bool = False) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    extra: dict[str, Any] = {}
    if require_password:
        salt, digest = hash_password(_PASSWORD)
        extra = {"require_password": True, "password_salt": salt, "password_hash": digest, "cookie_secret": "v" * 32}
    return WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                           allowed_origins={_ORIGIN}, tmux_socket="mp-test-unused", **extra)


def _controller(tmp_path: Path, *, synth=lambda _t: _PCM, complete=None, grace: float = 0.0, timeout: float = 5.0,
                messages: VoiceMessages | None = None) -> VoiceRuntimeController:
    drafts = VoiceHub(EvidenceStore())
    copilot = build_copilot(drafts, claude_dir=None, workspace_root=tmp_path, tmux_socket="mp-test-none",
                            messages=messages, grace_s=grace, approval_timeout_s=timeout)
    backends = VoiceBackends(
        synthesize=synth,
        transcribe=lambda _pcm, _hot=None: "transcribed words",
        complete=complete or (lambda _body, _timeout: {"content": [{"type": "text", "text": "Done."}]}),
        realtime_key=lambda: None,
    )
    return VoiceRuntimeController(drafts, copilot, backends=backends)


class _Recorder:
    def __init__(self) -> None:
        self.frames: list[Any] = []

    async def send_json(self, obj: dict[str, Any]) -> None:
        self.frames.append(json.loads(json.dumps(obj)))

    async def send_binary(self, data: bytes) -> None:
        self.frames.append(bytes(data))

    def typed(self, kind: str) -> list[dict[str, Any]]:
        return [f for f in self.frames if isinstance(f, dict) and f.get("type") == kind]


async def _until(predicate, timeout: float = _TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


@asynccontextmanager
async def _serve(tmp_path: Path, bundle: VoiceBundle, *, require_password: bool = False):
    config = _make_config(tmp_path, require_password=require_password)
    app = create_workspace_app(config, bundles=(bundle,))
    server = HTTPServer(app)
    sockets = bind_sockets(0, "127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    http = AsyncHTTPClient(force_instance=True)
    clients: list[Any] = []
    try:
        yield http, base, clients
    finally:
        for ws in clients:
            ws.close()
            while await asyncio.wait_for(ws.read_message(), timeout=_TIMEOUT) is not None:
                pass
        http.close()
        server.stop()
        await server.close_all_connections()
        close_workspace_app(app)
        await asyncio.sleep(0.05)
        for task in list(bundle.controller._closing):
            await task


async def _read(ws: Any, predicate, *, max_frames: int = 60) -> list[Any]:
    frames: list[Any] = []
    for _ in range(max_frames):
        raw = await asyncio.wait_for(ws.read_message(), timeout=_TIMEOUT)
        assert raw is not None, f"closed after {frames!r}"
        frames.append(bytes(raw) if isinstance(raw, (bytes, bytearray)) else json.loads(raw))
        if predicate(frames[-1]):
            return frames
    raise AssertionError(f"not seen in {frames!r}")


def _is(kind: str, **fields: Any):
    return lambda f: isinstance(f, dict) and f.get("type") == kind and all(f.get(k) == v for k, v in fields.items())


def _session_cookie(response: Any) -> str:
    for raw in response.headers.get_list("Set-Cookie"):
        for name, morsel in SimpleCookie(raw).items():
            if morsel.value:
                return f"{name}={morsel.value}"
    raise AssertionError("no session cookie")


def test_ws_voice_origin_gate_auth_and_legacy_handshake_frames(tmp_path: Path) -> None:
    bundle = VoiceBundle(VoiceHub(EvidenceStore()), workspace_root=tmp_path)

    async def run() -> None:
        async with _serve(tmp_path, bundle, require_password=True) as (http, base, clients):
            url = base.replace("http:", "ws:", 1) + "/ws/voice"
            # Legacy contract: the handshake completes, then 4403 (bad origin) or 4401 (unauthorized) closes
            # it, which is what makes the iOS client stop reconnecting.
            cross = await websocket_connect(HTTPRequest(url, headers={**_FETCH, "Origin": "https://evil.example.invalid"}))
            assert await cross.read_message() is None and cross.close_code == 4403
            cross.close()
            unauth = await websocket_connect(HTTPRequest(url, headers={**_FETCH, "Origin": _ORIGIN}))
            assert await unauth.read_message() is None and unauth.close_code == 4401
            unauth.close()
            login = await http.fetch(base + "/login", method="POST", follow_redirects=False, raise_error=False,
                                     body=urlencode({"username": "workspace", "password": _PASSWORD, "next": "/"}),
                                     headers={**_FETCH, "Content-Type": "application/x-www-form-urlencoded"})
            ws = await websocket_connect(HTTPRequest(url, headers={**_FETCH, "Origin": _ORIGIN, "Cookie": _session_cookie(login)}))
            clients.append(ws)
            frames = await _read(ws, _is("state"))
            assert frames[0]["type"] == "status" and frames[0]["state"] == "standby"
            assert frames[0]["detail"] == "Connected; standing by (updates are announced automatically)"
            assert frames[0]["realtime_active"] is False and frames[0]["caffeinate"] is False
            assert frames[-1]["state"]["active_clients"] == 1 and frames[-1]["state"]["sessions"] == []
            ws.write_message(json.dumps({"type": "set_mode", "mode": "hands_free"}))
            ignored = await _read(ws, _is("status"))
            assert ignored[-1]["mode"] == "standby"
            ws.write_message(json.dumps({"type": "ping"}))
            assert (await _read(ws, _is("pong")))[-1]["ts"] > 0

    asyncio.run(run())


def test_hook_gate_fast_paths_voice_approval_ask_user_question_and_terminal_dismissal(tmp_path: Path) -> None:
    root = (tmp_path / "ws").resolve()
    (root / "proj").mkdir(parents=True)
    (root / "proj" / "main.py").write_text("x = 1\n", encoding="utf-8")
    controller = _controller(root, grace=0.05, timeout=10.0)
    bundle = VoiceBundle(controller.hub, controller=controller)
    read_hook = _hook("Read", {"file_path": str(root / "proj" / "main.py")})
    question = _hook("AskUserQuestion", {"questions": [{"question": "Ship it?", "header": "ship",
                                                         "options": [{"label": "Yes"}, {"label": "No"}]}]})

    async def run() -> None:
        async with _serve(tmp_path, bundle) as (http, base, clients):
            async def post(path: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                resp = await http.fetch(base + path, method="POST", body=json.dumps(data),
                                        headers={"Content-Type": "application/json"}, raise_error=False,
                                        request_timeout=_TIMEOUT * 3)
                return resp.code, json.loads(resp.body or b"{}")

            started = time.monotonic()
            assert await post("/api/voice/hook", read_hook) == (200, {})
            assert time.monotonic() - started < 1.0, "no client online must answer immediately"

            ws = await websocket_connect(HTTPRequest(base.replace("http:", "ws:", 1) + "/ws/voice",
                                                     headers={**_FETCH, "Origin": _ORIGIN}))
            clients.append(ws)
            await _read(ws, _is("state"))

            assert await post("/api/voice/hook", _hook("Bash", {"command": "git push --force"}, cwd=str(root))) == (200, {})
            tier2 = await _read(ws, _is("event"))
            assert tier2[-1]["event"]["kind"] == "permission_tier2" and tier2[-1]["event"]["tier"] == 2
            assert "Voice cannot approve" in tier2[-1]["event"]["headline"]

            pending = asyncio.ensure_future(post("/api/voice/hook", read_hook))
            event = (await _read(ws, lambda f: _is("event")(f) and f["event"]["kind"] == "permission_tier1"))[-1]["event"]
            assert event["approval_id"].startswith("ap_")
            code, staged = await post("/api/voice/action/stage", {"kind": "tier1_approval", "approval_id": event["approval_id"],
                                                                   "decision": "allow"})
            assert code == 200 and staged["draft"]["action_kind"] == "tier1_allow"
            assert staged["readback_text"].startswith("About to approve the routine permission")
            code, committed = await post("/api/voice/action/commit", {"draft_id": staged["draft"]["draft_id"]})
            assert code == 200 and committed["spoken_result"].startswith("Approved")
            assert (await pending) == (200, {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}})
            assert (await post("/api/voice/action/commit", {"draft_id": staged["draft"]["draft_id"]}))[0] == 400

            asked = asyncio.ensure_future(post("/api/voice/hook", question))
            event = (await _read(ws, lambda f: _is("event")(f) and f["event"]["kind"] == "ask_user_question"))[-1]["event"]
            assert event["headline"] == "s1 has a question: Ship it?. Options: Yes, No."
            code, refused = await post("/api/voice/action/stage", {"kind": "tier1_approval", "approval_id": event["approval_id"],
                                                                    "decision": "allow"})
            assert code == 400 and "AskUserQuestion" in refused["error"]
            code, staged = await post("/api/voice/action/stage", {"kind": "ask_user_answer", "approval_id": event["approval_id"],
                                                                   "answers": {"ship": "Yes"}})
            assert code == 200
            await post("/api/voice/action/commit", {"draft_id": staged["draft"]["draft_id"]})
            decision = (await asked)[1]["hookSpecificOutput"]["decision"]
            assert decision["behavior"] == "allow" and decision["updatedInput"]["answers"] == {"Ship it?": "Yes"}

            dismissed = asyncio.ensure_future(post("/api/voice/hook", read_hook))
            await _read(ws, lambda f: _is("event")(f) and f["event"]["kind"] == "permission_tier1")
            assert await post("/api/voice/hook", {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_name": "Read"}) == (200, {})
            assert (await dismissed) == (200, {})
            await _read(ws, _is("approval_dismissed", reason="answered_in_terminal"))

    asyncio.run(run())


def test_voice_hook_rejects_dns_rebinding_host_and_extended_proxy_headers(tmp_path: Path) -> None:
    bundle = VoiceBundle(VoiceHub(EvidenceStore()), workspace_root=tmp_path)

    async def run() -> None:
        async with _serve(tmp_path, bundle) as (http, base, _clients):
            port = base.rsplit(":", 1)[1]
            body = json.dumps({"hook_event_name": "Stop", "session_id": "s", "reason": "done"}).encode()

            async def hook(headers: dict[str, str]):
                return await http.fetch(base + "/api/voice/hook", method="POST", body=body,
                                        headers={"Content-Type": "application/json", **headers}, raise_error=False)

            for host in ("evil.example.invalid", f"evil.example.invalid:{port}", f"127.0.0.1.evil.example.invalid:{port}",
                         "127.0.0.1:0", "127.0.0.1:65536", "localhost:http", "[::1", "::1", "127.0.0.1:80:80"):
                assert (await hook({"Host": host})).code == 403, host
            for name, value in (("Forwarded", "for=203.0.113.9"), ("Via", "1.1 proxy"), ("Referer", "https://evil.example.invalid/"),
                                ("X-Forwarded-Host", "evil.example.invalid"), ("Sec-Fetch-Mode", "cors"), ("Origin", ""),
                                ("Tailscale-User-Login", "user@example.invalid"), ("X-Real-IP", "")):
                assert (await hook({name: value})).code == 403, (name, value)
            for host in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", "localhost"):
                ok = await hook({"Host": host})
                assert ok.code == 200 and json.loads(ok.body) == {}, host

    asyncio.run(run())


def test_same_turn_commit_guardrail_requires_a_new_user_turn(tmp_path: Path) -> None:
    controller = _controller(tmp_path, grace=0.0, timeout=10.0)
    rec = _Recorder()

    async def run() -> None:
        session = controller.open_session(rec.send_json, rec.send_binary)
        await session.start()
        pending = asyncio.ensure_future(controller.copilot.handle_hook(_hook("Read", {"file_path": str(tmp_path / "a.py")})))
        await _until(lambda: controller.copilot.approvals)
        approval_id = next(iter(controller.copilot.approvals))
        staged = await session.execute_tool("stage_tier1_approval", {"approval_id": approval_id, "decision": "deny",
                                                                      "deny_message": "not now"})
        assert staged["ok"] is True
        draft_id = staged["draft"]["draft_id"]
        same_turn = await session.execute_tool("commit_action", {"draft_id": draft_id})
        assert same_turn["ok"] is False and "same turn" in same_turn["error"]
        assert not pending.done()
        await session.handle_client_json({"type": "mic_start"})  # a new user turn clears the guard
        later = await session.execute_tool("commit_action", {"draft_id": draft_id})
        assert later["ok"] is True and later["action_kind"] == "tier1_deny"
        result = await asyncio.wait_for(pending, _TIMEOUT)
        assert result["hookSpecificOutput"]["decision"] == {"behavior": "deny", "message": "not now", "interrupt": False}
        assert (await session.execute_tool("commit_action", {"draft_id": draft_id}))["ok"] is False
        assert (await session.execute_tool("bogus", {}))["error"] == "Unknown tool: bogus"
        await controller.close_session(session.client_id)

    asyncio.run(run())


def test_mid_stream_barge_in_stops_a_long_tts_stream(tmp_path: Path) -> None:
    long_pcm = b"\x02\x01" * (AUDIO_CHUNK_BYTES // 2) * 50
    controller = _controller(tmp_path, synth=lambda _t: long_pcm)
    rec = _Recorder()

    async def run() -> None:
        session = controller.open_session(rec.send_json, rec.send_binary)
        await session.start()
        speaking = asyncio.ensure_future(session.speak("a long story", purpose="reply", open_followup_s=10.0))
        await _until(lambda: any(isinstance(f, bytes) for f in rec.frames))
        await session.handle_client_json({"type": "barge_in"})
        await asyncio.wait_for(speaking, _TIMEOUT)
        chunks = [f for f in rec.frames if isinstance(f, bytes)]
        assert 1 <= len(chunks) < 50
        assert rec.typed("audio_end")[-1] == {"type": "audio_end", "interrupted": True, "open_followup_s": 0.0}
        assert rec.typed("clear_audio")
        assert rec.typed("status")[-1]["detail"] == "Standing by"
        await controller.close_session(session.client_id)

    asyncio.run(run())


def test_subagent_fast_path_and_last_disconnect_release_pending_approvals(tmp_path: Path) -> None:
    controller = _controller(tmp_path, grace=0.05, timeout=60.0)
    rec = _Recorder()
    read = _hook("Read", {"file_path": str(tmp_path / "a.py")})

    async def run() -> None:
        session = controller.open_session(rec.send_json, rec.send_binary)
        await session.start()
        for index, marker in enumerate(({"parent_session_id": "p"}, {"agent_id": "a7"}, {"is_subagent": True})):
            started = time.monotonic()
            assert await controller.ingest_hook({**read, "session_id": f"sub-{index}", **marker}) == {}
            assert time.monotonic() - started < 1.0
        await _until(lambda: len(rec.typed("event")) >= 3)
        assert {e["event"]["kind"] for e in rec.typed("event")} == {"subagent_permission_terminal_only"}
        pending = asyncio.ensure_future(controller.ingest_hook(read))
        await _until(lambda: any(e["event"]["kind"] == "permission_tier1" for e in rec.typed("event")))
        await controller.close_session(session.client_id)
        assert await asyncio.wait_for(pending, _TIMEOUT) == {}
        assert controller.copilot.approvals == {}

    asyncio.run(run())


def test_routes_are_literal_and_mutating_http_actions_are_opt_in(tmp_path: Path) -> None:
    context = BundleContext(config=_make_config(tmp_path), base_handler=BaseHandler)
    direct = VoiceBundle(VoiceHub(EvidenceStore()), workspace_root=tmp_path)
    configured = VoiceBundle.from_workspace_config(WorkspaceConfig(
        docs_root=tmp_path / "docs", state_dir=tmp_path / "s", cache_dir=tmp_path / "c", tmux_socket="mp-test-none",
        bundle_settings={"voice": {"claude_dir": str(tmp_path / "claude"), "caffeinate": False}},
    ))
    try:
        paths = [route[0] for route in direct.routes(context)]
        assert paths[0] == "/ws/voice/?" and all("(?:" not in p for p in paths)
        assert "/api/voice/action/commit/?" in paths and "/api/voice/confirm/?" in paths
        assert [route[0] for route in configured.routes(context)] == ["/ws/voice/?", "/api/voice/hook/?", "/api/voice/status/?"]
    finally:
        direct.close()
        configured.close()


def test_mic_gating_buffer_cap_and_text_caps(tmp_path: Path) -> None:
    heard: list[bytes] = []
    controller = _controller(tmp_path)
    controller.backends.transcribe = lambda pcm, _hot=None: (heard.append(pcm), "")[1]
    rec = _Recorder()

    async def run() -> None:
        session = controller.open_session(rec.send_json, rec.send_binary)
        await session.start()
        # Empty mic_stop with no audio returns to standby.
        await session.handle_client_json({"type": "mic_stop"})
        assert heard == [] and rec.typed("status")[-1]["detail"] == "Standing by"
        # S-13: Binary PCM arriving after reconnect without a fresh mic_start is buffered, not dropped.
        chunk = b"\x01\x00" * 100
        await session.handle_client_audio(chunk)
        await session.handle_client_json({"type": "mic_stop"})
        assert heard == [chunk]
        heard.clear()
        await session.handle_client_json({"type": "mic_start"})
        await session.handle_client_audio(b"\x01\x02\x03")
        assert rec.typed("error")[-1] == {"type": "error", "message": "invalid_pcm16"}
        await session.handle_client_audio(b"\x01\x00" * (MAX_FALLBACK_PCM_BYTES // 2 + 500))
        await session.handle_client_json({"type": "mic_stop"})
        assert len(heard) == 1 and len(heard[0]) == MAX_FALLBACK_PCM_BYTES == 24_000 * 2 * 45
        assert rec.typed("status")[-1]["detail"] == "Could not hear that; please try again"
        await session.handle_client_json({"type": "text", "text": "x" * (17 * 1024)})
        assert rec.typed("error")[-1] == {"type": "error", "message": "text_too_large"}
        await controller.close_session(session.client_id)

    asyncio.run(run())


def test_push_bridge_and_stop_hook_are_announced_with_dedupe(tmp_path: Path) -> None:
    summaries: list[str] = []
    controller = _controller(tmp_path)
    controller.copilot.snapshotter._call_summary = lambda prompt, model, max_tokens, timeout: (
        summaries.append(f"{model}:{max_tokens}:{prompt}"), "Alpha finished the refactor.")[1]
    rec = _Recorder()

    async def run() -> None:
        session = controller.open_session(rec.send_json, rec.send_binary)
        await session.start()
        controller.copilot.ingest_push_bridge({"source": "notify", "title": "beta · Waiting for approval",
                                               "body": "Edit app.py", "proj": "/work/beta", "win": "", "sid": "sid-b"})
        await _until(lambda: rec.typed("audio_end"))
        event = rec.typed("event")[0]["event"]
        assert event["kind"] == "push_notify" and event["priority"] == 2 and event["session_name"] == "beta"
        spoken = rec.typed("transcript")[-1]
        assert spoken["purpose"] == "announce" and spoken["text"] == "beta · Waiting for approval: Edit app.py"
        assert b"".join(f for f in rec.frames if isinstance(f, bytes)) == _PCM
        stop = {"hook_event_name": "Stop", "session_id": "sid-a", "cwd": "/work/alpha", "last_assistant_message": "Refactor done."}
        assert await controller.ingest_hook(stop) == {}
        assert await controller.ingest_hook(stop) == {}
        await _until(lambda: len(rec.typed("audio_end")) >= 2)
        stops = [e["event"] for e in rec.typed("event") if e["event"]["kind"] == "stop"]
        assert len(stops) == 1 and stops[0]["headline"] == "Alpha finished the refactor."
        assert summaries[0].startswith("im-model:200:") and "Refactor done." in summaries[0]
        await controller.close_session(session.client_id)

    asyncio.run(run())


def test_generic_drafts_require_bound_approvals_and_a_real_dispatcher(tmp_path: Path) -> None:
    dispatched: list[tuple[str, str, Any]] = []
    controller = _controller(tmp_path, grace=0.0)
    with_dispatch = VoiceRuntimeController(controller.hub, controller.copilot, backends=controller.backends,
                                           dispatcher=lambda k, t, p: (dispatched.append((k, t, p)), {"delivered": True})[1])
    bare = _controller(tmp_path)
    rec = _Recorder()

    async def run() -> None:
        draft_id, readback = with_dispatch.stage_action("message", "pane:%1", "Run tests", {"text": "pytest"})
        assert readback["type"] == "draft.staged"
        assert (await with_dispatch.commit_action(draft_id))["result"] == {"delivered": True}
        assert (await with_dispatch.commit_action(draft_id))["error"] == "draft_unavailable_or_target_mismatch"
        with pytest.raises(PermissionError):
            with_dispatch.stage_action("tier1_approval", "x", "allow", {}, approval_id="ap_missing", approval_decision="allow")
        with pytest.raises(ValueError):
            with_dispatch.stage_action("tier1_approval", "x", "allow", {}, approval_id="ap_missing")
        undispatched, _ = bare.stage_action("message", "pane:%2", "Nope", {"text": "x"})
        assert (await bare.commit_action(undispatched))["error"] == "dispatcher_unavailable"
        session = with_dispatch.open_session(rec.send_json, rec.send_binary)
        await session.start()
        pending = asyncio.ensure_future(with_dispatch.ingest_hook(_hook("Read", {"file_path": str(tmp_path / "b.py")})))
        await _until(lambda: with_dispatch.copilot.approvals)
        approval_id = next(iter(with_dispatch.copilot.approvals))
        bound, _ = with_dispatch.stage_action("tier1_approval", approval_id, "approve read", {}, approval_id=approval_id,
                                              approval_decision="allow")
        assert (await with_dispatch.commit_action(bound))["result"] == {"resolved": approval_id}
        assert (await asyncio.wait_for(pending, _TIMEOUT))["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
        assert len(dispatched) == 1
        await with_dispatch.close_session(session.client_id)

    asyncio.run(run())


def test_classify_permission_tier_fails_closed_on_sensitive_out_of_root_and_missing_paths(tmp_path: Path) -> None:
    root = (tmp_path / "ws").resolve()
    (root / "proj").mkdir(parents=True)
    (root / ".git").mkdir()
    safe = root / "proj" / "main.py"
    safe.write_text("print('ok')\n", encoding="utf-8")
    outside = (tmp_path / "outside.txt").resolve()
    outside.write_text("outside\n", encoding="utf-8")
    (root / "proj" / "link.txt").symlink_to(outside)
    r = str(root)

    def tier(tool: str, tool_input: dict[str, Any] | None = None, *, cwd: str = "", workspace_root: str = r) -> int:
        return _classify_permission_tier({"tool_name": tool, "tool_input": tool_input or {}, "cwd": cwd}, workspace_root=workspace_root)[0]

    for tool, tool_input, cwd in (("Read", {"file_path": str(safe)}, ""), ("Read", {"file_path": "proj/main.py"}, r),
                                  ("Edit", {"file_path": str(safe)}, ""), ("Grep", {"pattern": "TODO"}, r),
                                  ("Glob", {"pattern": "**/*.py"}, r), ("Bash", {"command": "ls"}, r),
                                  ("Bash", {"command": "git status -sb"}, r), ("Bash", {"command": "git log -n 5 --oneline"}, r),
                                  ("Bash", {"command": "grep -rn TODO proj"}, r), ("Bash", {"command": "head -20 proj/main.py"}, r),
                                  ("AskUserQuestion", {"questions": [{"question": "Pick?", "options": []}]}, "")):
        assert tier(tool, tool_input, cwd=cwd) == 1, (tool, tool_input)
    for tool, tool_input, cwd in (
        ("Read", {"file_path": "/etc/passwd"}, ""), ("Read", {"file_path": str(root / ".env")}, ""), ("Read", {}, ""),
        ("Read", {"file_path": f"{r}/proj/../proj/main.py"}, ""), ("Read", {"file_path": "../outside.txt"}, r),
        ("Read", {"file_path": str(root / "proj" / "link.txt")}, ""), ("Read", {"file_path": str(root / ".git" / "config")}, ""),
        ("Write", {"file_path": str(root / "proj" / "server.pem")}, ""), ("Edit", {"file_path": str(root / "proj" / "api_token.txt")}, ""),
        ("Read", {"file_path": "~/.ssh/id_ed25519"}, ""), ("Grep", {"pattern": "x"}, "relative/dir"),
        ("Glob", {"pattern": "../**/*.py"}, r), ("WebFetch", {"url": "https://x.invalid"}, r),
        ("Bash", {"command": "git push"}, r), ("Bash", {"command": "ls; rm -rf proj"}, r), ("Bash", {"command": "cat ~/.ssh/id_rsa"}, r),
        ("Bash", {"command": "cat ../outside.txt"}, r), ("Bash", {"command": "rg --pre cat x"}, r),
        ("Bash", {"command": "find . -exec rm {} +"}, r), ("Bash", {"command": "git -c core.pager=sh log"}, r),
        ("Bash", {"command": "git branch newname"}, r), ("Bash", {"command": "echo $(whoami)"}, r),
        ("Bash", {"command": "cat .env"}, r), ("Bash", {"command": "env"}, r), ("Bash", {"command": "ls"}, "/etc"),
        ("Bash", {"command": "ls /etc"}, r), ("Bash", {"command": "cat proj/link.txt"}, r),
        ("mcp__server__tool", {}, r), ("UnknownTool", {}, r), ("", {}, r), ("AskUserQuestion", {"questions": []}, r),
    ):
        assert tier(tool, tool_input, cwd=cwd) == 2, (tool, tool_input, cwd)
    messages = VoiceMessages()
    edit = classify_permission_request("Edit", {"file_path": str(safe)}, "", workspace_root=r, messages=messages)
    assert edit == {"tier": 1, "kind": "workspace_edit", "reason": "tier1:Edit", "summary": "Edit main.py"}
    bash = classify_permission_request("Bash", {"command": "git push"}, r, workspace_root=r, messages=messages)
    assert bash["tier"] == 2 and bash["summary"] == "Command: git push" and bash["kind"] == "high_risk_bash"
    status = classify_permission_request("Bash", {"command": "git status"}, r, workspace_root=r, messages=messages)
    assert status["tier"] == 1 and status["summary"] == "Read-only command: git status" and status["kind"] == "readonly_bash"
    assert tier("Bash", {"command": "git status"}, cwd=r, workspace_root="") == 2


def test_sanitizer_strips_terminal_noise_and_localizes_redactions() -> None:
    raw = ("\x1b[31mAlert\x1b[0m \x1b]0;evil title\x07done‮evil‬ ​zero﻿ "
           "⁦iso⁩ <script>alert(1)</script> a < b > c \x00\x07\x85\x9b bell")
    out = sanitize_spoken_text(raw)
    for bad in ("\x1b", "[31m", "evil title", "‮", "​", "<", ">", "script", "\x00", "\x85"):
        assert bad not in out, bad
    assert "Alert" in out and "done" in out and "bell" in out
    assert sanitize_spoken_text("\x1b[1mBuild\x1b[0m <b>ok</b>") == "Build ok"
    redacted = sanitize_spoken_text("Use `Bearer supersecrettoken12345` and **ok**")
    assert "supersecrettoken12345" not in redacted and "[redacted]" in redacted
    zh = localized_sanitizer(load_voice_messages("zh-Hans"))
    assert zh("token=abcdef123456 看 ```rm -rf x``` 了") == "[已脱敏凭据] 看 （代码片段略） 了"
    assert zh("长" * 500, max_chars=10) == "长" * 10 + "…"


def test_realtime_quota_cooldowns_and_quota_error_classification() -> None:
    now = [1_000_000.0]
    quota = RealtimeQuota(hourly_limit_s=100.0, daily_limit_s=150.0, failure_threshold=2, failure_cooldown_s=600.0,
                          clock=lambda: now[0])
    assert quota.status_dict() == {"hour_s": 0.0, "day_s": 0.0, "within_budget": True, "in_cooldown": False,
                                   "cooldown_until": 0.0, "cooldown_remaining_s": 0.0, "cooldown_reason": ""}
    quota.record(99.0)
    assert quota.within_budget()
    quota.record(2.0)
    assert not quota.within_budget() and not quota.in_cooldown()
    now[0] += 3601
    assert quota.within_budget() and quota.usage() == (0.0, 101.0)
    assert quota.record_failure(reason="server_error") is False
    assert quota.record_failure(reason="server_error") is True
    status = quota.status_dict()
    assert status["in_cooldown"] and status["cooldown_reason"] == "consecutive_server_error" and status["cooldown_remaining_s"] == 600.0
    assert quota.enter_cooldown(duration_s=5.0) == now[0] + 600.0  # never shortens; min clamp 60 s
    now[0] += 601
    assert not quota.in_cooldown()
    assert quota.enter_cooldown(duration_s=10 * 86_400) == now[0] + 7 * 86_400
    assert extract_quota_cooldown({"type": "usage_limit_reached", "resets_in_seconds": 120}) == (True, None, 120.0, "usage_limit_reached")
    assert extract_quota_cooldown({}, "boom", http_status=429, retry_after="30") == (True, None, 30.0, "http_429")
    assert extract_quota_cooldown({"type": "server_error", "message": "internal"})[0] is False
    assert format_duration(600, VoiceMessages()) == "10 min" and format_duration(90, VoiceMessages()) == "1.5 min"
    assert format_duration(42, load_voice_messages("zh-Hans")) == "42 秒"


def test_history_trim_keeps_tool_pairs_and_zh_catalog_matches_legacy_copy() -> None:
    history = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": [{"type": "tool_use"}]},
               {"role": "user", "content": [{"type": "tool_result"}]}, {"role": "assistant", "content": []},
               {"role": "user", "content": "q2"}, {"role": "assistant", "content": []}]
    assert trim_fallback_history(history, 4) == history[4:]
    assert trim_fallback_history(history, 6) == history
    zh = load_voice_messages("zh-Hans")
    assert zh.status_connected == "已连接，静默待命中（有动向自动播报）"
    assert zh.readback_message.format(session="beta", text="跑一下 pytest", warning="") == "准备给会话 beta 发送：跑一下 pytest。确认发送吗？"
    assert zh.system_instructions.startswith("你是用户的专属中文车载/免手语音副驾")
    assert set(load_voice_messages("en", {"status_idle": "Idle"}).model_dump()) == set(zh.model_dump())
    with pytest.raises(ValueError):
        load_voice_messages("de")


def test_every_voice_bundle_route_accepts_trailing_slash(tmp_path: Path) -> None:
    """S-41: Every mounted VoiceBundle route (HTTP and WS) must match with a trailing slash (never 404)."""
    async def run() -> None:
        controller = _controller(tmp_path)
        bundle = VoiceBundle(controller.copilot.drafts, controller=controller, expose_http_actions=True)
        routes = bundle.routes(BundleContext(config=_make_config(tmp_path), base_handler=BaseHandler))
        assert len(routes) == 11

        async with _serve(tmp_path, bundle) as (http, base, clients):
            for pattern, _handler in routes:
                assert pattern.endswith("/?"), f"route pattern missing trailing /?: {pattern}"
                path = pattern[:-2] + "/"
                if path.startswith("/ws/"):
                    ws_url = base.replace("http://", "ws://") + path
                    ws = await websocket_connect(HTTPRequest(ws_url, headers={"Origin": _ORIGIN}))
                    clients.append(ws)
                    msg = json.loads(await asyncio.wait_for(ws.read_message(), timeout=_TIMEOUT))
                    assert msg["type"] in ("status", "state")
                    continue
                if path in ("/api/voice/status/", "/api/voice/state/", "/api/voice/drafts/"):
                    resp = await http.fetch(
                        HTTPRequest(f"{base}{path}", method="GET", headers={"Origin": _ORIGIN, **_FETCH}),
                        raise_error=False,
                    )
                else:
                    body = b"{}"
                    headers = {"Content-Type": "application/json"}
                    if path != "/api/voice/hook/":
                        headers.update({"Origin": _ORIGIN, **_FETCH})
                    resp = await http.fetch(
                        HTTPRequest(f"{base}{path}", method="POST", body=body, headers=headers),
                        raise_error=False,
                    )
                if path == "/api/voice/recap/":
                    # _RecapHandler returns JSON {"ok": False, ...} with 404 when no session matches;
                    # a Tornado routing miss returns HTML "404: Not Found" with no JSON body.
                    payload = json.loads(resp.body.decode("utf-8"))
                    assert isinstance(payload, dict) and "ok" in payload, f"recap missed handler: {resp.body!r}"
                else:
                    assert resp.code != 404, f"trailing slash route returned 404 for {path} (got {resp.code})"
                assert resp.code < 500, f"trailing slash route errored for {path} (got {resp.code})"

    asyncio.run(run())


def test_sm05_voice_bundle_requires_explicit_workspace_root() -> None:
    with pytest.raises(ValueError, match="workspace_root"):
        VoiceBundle(VoiceHub(EvidenceStore()))
    with pytest.raises(ValueError, match="workspace_root"):
        VoiceBundle(VoiceHub(EvidenceStore()), workspace_root="   ")
