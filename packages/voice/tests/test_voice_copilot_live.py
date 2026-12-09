"""End-to-end voice copilot over a live Tornado server with loopback upstream fakes and a private tmux socket."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.credentials import CredentialBroker
from mpvoice.bundle import VoiceBundle
from mptranscripts.inbox import deliver_inbox_message as deliver_to_inbox, verify_inbox_registration
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

from voice_fakes import (
    REALTIME_KEY,
    SPEECH_KEY,
    FakeInbox,
    FakeRealtime,
    FakeUpstream,
    capture,
    peak,
    private_tmux,
    tmux_set_sid,
    tone_pcm,
    wait_for,
    write_session,
)

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required")

_ORIGIN = "https://voice.example.invalid"
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_SID = "11111111-aaaa-4bbb-8ccc-00000000000a"
_STATUS_KEYS = {"type", "state", "detail", "mode", "backend", "realtime_active", "realtime_budget", "caffeinate"}
_BUDGET_KEYS = {"hour_s", "day_s", "within_budget", "in_cooldown", "cooldown_until", "cooldown_remaining_s", "cooldown_reason"}
_SESSION_KEYS = {"sid", "name", "cwd", "project", "pid", "kind", "status", "tempo", "state", "pending_tool",
                 "pending_approvals", "has_inbox", "pane_id", "window_name", "permission_mode"}


def _secret(tmp_path: Path, name: str, value: str) -> dict[str, Any]:
    path = tmp_path / "secrets" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)
    return {"name": name, "source": "plain_file", "location": str(path), "require_mode_0600": True}


def _config(tmp_path: Path, settings: dict[str, Any]) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN},
        tmux_socket="mp-test-unused",
        bundle_settings={"voice": settings},
    )


@asynccontextmanager
async def _serve(config: WorkspaceConfig, bundle: VoiceBundle):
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
            while await asyncio.wait_for(ws.read_message(), timeout=5) is not None:
                pass
        http.close()
        server.stop()
        await server.close_all_connections()
        close_workspace_app(app)
        # Let tornado.websocket client close frames and controller close tasks drain before the loop shuts down.
        await asyncio.sleep(0.05)
        for task in list(bundle.controller._closing):
            await task


class _Client:
    """WebSocket client collecting JSON and binary frames."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.frames: list[Any] = []

    async def pump_until(self, predicate, *, timeout: float = 8.0) -> Any:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            for frame in self.frames:
                if predicate(frame):
                    return frame
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise AssertionError(f"frame not seen; got {[f if isinstance(f, dict) else len(f) for f in self.frames]!r}")
            raw = await asyncio.wait_for(self.ws.read_message(), timeout=remaining)
            assert raw is not None, "socket closed"
            self.frames.append(bytes(raw) if isinstance(raw, (bytes, bytearray)) else json.loads(raw))

    def send(self, obj: dict[str, Any]) -> None:
        self.ws.write_message(json.dumps(obj))

    def typed(self, kind: str) -> list[dict[str, Any]]:
        return [f for f in self.frames if isinstance(f, dict) and f.get("type") == kind]

    def audio(self) -> bytes:
        return b"".join(f for f in self.frames if isinstance(f, bytes))


async def _connect(base: str, clients: list[Any]) -> _Client:
    ws = await websocket_connect(HTTPRequest(base.replace("http:", "ws:", 1) + "/ws/voice", headers={**_FETCH, "Origin": _ORIGIN}))
    clients.append(ws)
    client = _Client(ws)
    await client.pump_until(lambda f: isinstance(f, dict) and f.get("type") == "state")
    return client


def _is(kind: str, **fields: Any):
    return lambda f: isinstance(f, dict) and f.get("type") == kind and all(f.get(k) == v for k, v in fields.items())


def test_fallback_turn_stages_reads_back_and_delivers_into_a_private_tmux_pane(tmp_path: Path) -> None:
    pcm = tone_pcm(0.5)
    claude_dir = tmp_path / "claude"
    with FakeUpstream(pcm=pcm) as upstream, private_tmux() as (sock, pane):
        tmux_set_sid(sock, pane, _SID)
        write_session(claude_dir, _SID, name="alpha", cwd=str(tmp_path / "docs" / "alpha"))
        settings = {
            "speech": {"base_url": upstream.base, "api_key": _secret(tmp_path, "a2a", SPEECH_KEY)},
            "gateway": {"url": upstream.base + "/v1/messages"},
            "claude_dir": str(claude_dir), "tmux_socket": sock, "delivery": "tmux", "caffeinate": False,
        }
        config = _config(tmp_path, settings)
        bundle = VoiceBundle.from_workspace_config(config, credential_broker=CredentialBroker(env={}))
        upstream.brain_replies += [
            {"content": [{"type": "tool_use", "id": "tu1", "name": "stage_message", "input": {"session": "alpha", "text": "run pytest -q now"}}]},
            {"content": [{"type": "tool_use", "id": "tu2", "name": "commit_action", "input": {"draft_id": "PLACEHOLDER"}}]},
            {"content": [{"type": "text", "text": "Ready to send run pytest -q now to alpha. Confirm?"}]},
        ]

        async def run() -> None:
            async with _serve(config, bundle) as (_http, base, clients):
                client = await _connect(base, clients)
                status = client.typed("status")[0]
                assert set(status) == _STATUS_KEYS and set(status["realtime_budget"]) == _BUDGET_KEYS
                state = client.typed("state")[0]["state"]
                assert set(state) == {"active_clients", "focused_sid", "sessions", "pending_approvals", "active_draft", "recent_events"}
                assert set(state["sessions"][0]) == _SESSION_KEYS
                assert state["sessions"][0]["pane_id"] == pane and state["sessions"][0]["has_inbox"] is False

                client.send({"type": "hello", "client": "ios-voice-copilot", "mode": "handsfree", "backend": "fallback"})
                await client.pump_until(_is("status", mode="handsfree", backend="fallback"))
                # The brain's same-turn commit must be refused; patch the placeholder with the real draft ID.
                draft_ids: list[str] = []

                def patch_commit(frame: Any) -> bool:
                    if isinstance(frame, dict) and frame.get("type") == "draft" and frame.get("draft"):
                        draft_ids.append(frame["draft"]["draft_id"])
                        upstream.brain_replies[0]["content"][0]["input"]["draft_id"] = frame["draft"]["draft_id"]
                    return False

                client.send({"type": "text", "text": "tell alpha to run pytest"})
                draft = await client.pump_until(lambda f: patch_commit(f) or (isinstance(f, dict) and f.get("type") == "draft" and f.get("draft")))
                assert draft["draft"]["action_kind"] == "message" and draft["draft"]["session_name"] == "alpha"
                assert "run pytest -q now" in draft["draft"]["readback_text"]
                await client.pump_until(_is("audio_end"))
                assert capture(sock, pane).count("run pytest -q now") == 0, "same-turn commit must not deliver"
                start = client.typed("audio_start")[-1]
                assert start == {"type": "audio_start", "sample_rate": 24000, "channels": 1, "format": "pcm16le", "purpose": "reply"}
                assert client.audio() == pcm and peak(client.audio()) > 10_000
                assert all(len(f) <= 9600 for f in client.frames if isinstance(f, bytes))
                assert client.typed("audio_end")[-1] == {"type": "audio_end", "interrupted": False, "open_followup_s": 10.0}
                brain_calls = [r["json"] for r in upstream.requests if r["path"] == "/v1/messages"]
                assert brain_calls[0]["model"] == "general-fast" and brain_calls[0]["max_tokens"] == 1536
                assert {t["name"] for t in brain_calls[0]["tools"]} == {
                    "list_sessions", "recap_session", "stage_message", "stage_tier1_approval", "stage_answer",
                    "commit_action", "cancel_action"}
                refused = json.loads(brain_calls[2]["messages"][-1]["content"][0]["content"])
                assert refused["ok"] is False and "same turn" in refused["error"]
                tts = [r for r in upstream.requests if r["path"] == "/v1/audio/speech"][-1]
                assert tts["headers"]["authorization"] == f"Bearer {SPEECH_KEY}"
                assert json.loads(tts["body"]) == {"model": "gemini-3.8-flash-lite-tts", "voice": "Puck", "response_format": "pcm",
                                                   "input": "Ready to send run pytest -q now to alpha. Confirm?"}

                # The human confirms in a separate frame: delivered into the private tmux pane.
                client.send({"type": "commit_draft", "draft_id": draft_ids[-1]})
                result = await client.pump_until(_is("action_result"))
                assert result["result"]["ok"] is True and result["result"]["transport"] == "tmux"
                await wait_for(lambda: "run pytest -q now" in capture(sock, pane))
                # Replay is refused and nothing is typed twice.
                client.send({"type": "commit_draft", "draft_id": draft_ids[-1]})
                await client.pump_until(lambda f: isinstance(f, dict) and f.get("type") == "action_result" and f["result"]["ok"] is False)
                await asyncio.sleep(0.2)
                assert capture(sock, pane).count("run pytest -q now") <= 2  # tty echo + cat output of one delivery

        asyncio.run(run())


def test_fallback_audio_turn_transcribes_with_hotwords_and_speaks_reply(tmp_path: Path) -> None:
    pcm = tone_pcm(0.3, freq=660.0)
    with FakeUpstream(pcm=pcm, transcript="what is alpha doing") as upstream:
        settings = {
            "speech": {"base_url": upstream.base, "api_key": _secret(tmp_path, "a2a", SPEECH_KEY)},
            "gateway": {"url": upstream.base + "/v1/messages"},
            "claude_dir": str(tmp_path / "claude"), "tmux_socket": "mp-test-none", "caffeinate": False,
        }
        config = _config(tmp_path, settings)
        bundle = VoiceBundle.from_workspace_config(config, credential_broker=CredentialBroker(env={}))
        upstream.brain_replies.append({"content": [{"type": "text", "text": "No session is online right now."}]})

        async def run() -> None:
            async with _serve(config, bundle) as (_http, base, clients):
                client = await _connect(base, clients)
                client.send({"type": "set_mode", "mode": "ptt", "backend": "fallback"})
                client.send({"type": "mic_start"})
                await client.pump_until(_is("status", state="listening"))
                mic = tone_pcm(0.4, freq=300.0)
                for offset in range(0, len(mic), 4800):
                    client.ws.write_message(mic[offset:offset + 4800], binary=True)
                client.send({"type": "mic_stop"})
                user = await client.pump_until(_is("transcript", role="user"))
                assert user["text"] == "what is alpha doing" and user["final"] is True
                await client.pump_until(_is("audio_end"))
                assert client.audio() == pcm and peak(client.audio()) > 10_000
                stt = [r for r in upstream.requests if r["path"] == "/v1/audio/transcriptions"][0]
                assert stt["headers"]["authorization"] == f"Bearer {SPEECH_KEY}"
                assert stt["headers"]["content-type"].startswith("multipart/form-data")
                assert b'name="model"' in stt["body"] and b"gemini-3.5-transcribe" in stt["body"]
                assert b'name="prompt"' in stt["body"] and b"pytest, tmux, Claude, git, proceed, recap" in stt["body"]
                assert b'filename="speech.wav"' in stt["body"] and b"RIFF" in stt["body"] and mic in stt["body"]

        asyncio.run(run())


def test_realtime_turn_uses_cpa_websocket_and_streams_audio(tmp_path: Path) -> None:
    pcm = tone_pcm(0.2)

    async def run() -> None:
        realtime = FakeRealtime(pcm)
        port = await realtime.start()
        try:
            with FakeUpstream(pcm=b"") as upstream:
                settings = {
                    "speech": {"base_url": upstream.base, "api_key": _secret(tmp_path, "a2a", SPEECH_KEY)},
                    "realtime": {"url": f"ws://127.0.0.1:{port}/v1/realtime", "model": "gpt-realtime-mini",
                                 "api_key": _secret(tmp_path, "cpa", f"config-version: 9\naccess:\n  api-keys:\n    - {REALTIME_KEY}\n"),
                                 "api_key_format": "cpa_config"},
                    "gateway": {"url": upstream.base + "/v1/messages"},
                    "claude_dir": str(tmp_path / "claude"), "tmux_socket": "mp-test-none", "caffeinate": False,
                }
                config = _config(tmp_path, settings)
                bundle = VoiceBundle.from_workspace_config(config, credential_broker=CredentialBroker(env={}))
                async with _serve(config, bundle) as (_http, base, clients):
                    client = await _connect(base, clients)
                    client.send({"type": "hello", "client": "web", "mode": "handsfree", "backend": "auto"})
                    client.send({"type": "text", "text": "is alpha done?"})
                    final = await client.pump_until(lambda f: _is("transcript", role="assistant")(f) and f.get("text"))
                    assert final["text"] == "alpha is running tests."
                    await client.pump_until(_is("status", detail="Reply finished; ask a follow-up any time"))
                    assert client.audio() == pcm
                    assert client.typed("audio_end")[-1] == {"type": "audio_end", "interrupted": False, "open_followup_s": 10.0}
                    assert realtime.auth_headers == [f"Bearer {REALTIME_KEY}"]
                    assert parse_qs(urlsplit(realtime.urls[0]).query) == {"model": ["gpt-realtime-mini"]}
                    update = realtime.received[0]
                    assert update["type"] == "session.update"
                    assert update["session"]["audio"]["input"]["turn_detection"]["type"] == "server_vad"
                    assert len(update["session"]["tools"]) == 7 and "readback" in update["session"]["instructions"]
                    assert realtime.received[1]["item"]["content"][0] == {"type": "input_text", "text": "is alpha done?"}
                    assert any(f.get("realtime_active") for f in client.typed("status"))
                    assert not [r for r in upstream.requests if r["path"] == "/v1/messages"]
        finally:
            await realtime.stop()

    asyncio.run(run())


def test_empty_settings_fail_clearly_without_fake_speech(tmp_path: Path) -> None:
    config = _config(tmp_path, {"claude_dir": str(tmp_path / "claude"), "tmux_socket": "mp-test-none", "caffeinate": False,
                                "gateway": {"url": "http://127.0.0.1:9/v1/messages"},
                                "speech": {"base_url": "http://127.0.0.1:9"}})
    bundle = VoiceBundle.from_workspace_config(config, credential_broker=CredentialBroker(env={}))

    async def run() -> None:
        async with _serve(config, bundle) as (_http, base, clients):
            client = await _connect(base, clients)
            client.send({"type": "text", "text": "hello"})
            missing = await client.pump_until(_is("error"))
            assert "no CPA client key" in missing["message"]
            reply = await client.pump_until(lambda f: _is("transcript", role="assistant")(f) and f.get("final"))
            assert reply["text"].startswith("The front desk model is unavailable")
            tts = await client.pump_until(lambda f: _is("error")(f) and "Speech synthesis failed" in f["message"])
            assert "AIStudio2API key" in tts["message"]
            assert client.audio() == b""

    asyncio.run(run())


def test_recap_reads_transcript_and_pane_and_asks_the_recap_model(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    project = claude_dir / "projects" / "-docs-alpha"
    project.mkdir(parents=True)
    (project / f"{_SID}.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"type": "user", "message": {"role": "user", "content": "fix the flaky test"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest tests/test_io.py"}}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "AssertionError: timeout"}]}},
    ]) + "\n", encoding="utf-8")
    with FakeUpstream(pcm=b"") as upstream, private_tmux("sh -c 'echo building wheel; exec cat'") as (sock, pane):
        tmux_set_sid(sock, pane, _SID)
        write_session(claude_dir, _SID, name="alpha", cwd=str(tmp_path / "docs"))
        upstream.summary_replies.append("Alpha hit a timeout in test_io and is waiting.")
        config = _config(tmp_path, {"claude_dir": str(claude_dir), "tmux_socket": sock, "caffeinate": False,
                                    "gateway": {"url": upstream.base + "/v1/messages"}, "expose_http_actions": True})
        bundle = VoiceBundle.from_workspace_config(config, credential_broker=CredentialBroker(env={}))

        async def run() -> None:
            async with _serve(config, bundle) as (http, base, _clients):
                resp = await http.fetch(base + "/api/voice/recap", method="POST", headers={**_FETCH, "Content-Type": "application/json"},
                                        body=json.dumps({"session": "alpha", "depth": "detail"}), raise_error=False)
                assert resp.code == 200
                body = json.loads(resp.body)
                assert body["spoken_recap"] == "Alpha hit a timeout in test_io and is waiting."
                assert body["facts"]["pane_tail"].startswith("building wheel")
                prompt = [r["json"] for r in upstream.requests if r["path"] == "/v1/messages"][0]
                assert prompt["model"] == "general-fast" and prompt["max_tokens"] == 1536
                text = prompt["messages"][0]["content"]
                assert "fix the flaky test" in text and "[tool error: AssertionError: timeout]" in text and "building wheel" in text
                missing = await http.fetch(base + "/api/voice/recap", method="POST", headers={**_FETCH, "Content-Type": "application/json"},
                                           body=json.dumps({"session": "nope"}), raise_error=False)
                assert missing.code == 404

        asyncio.run(run())


def test_inbox_delivery_verifies_peer_and_sends_one_user_envelope(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    inbox = FakeInbox(claude_dir, _SID, name="alpha", cwd=str(tmp_path))
    try:
        row = {"pid": os.getpid(), "sessionId": _SID}
        started = verify_inbox_registration(claude_dir, row)
        deliver_to_inbox(claude_dir, row, "line one\nline two", "0b8d2c62-7d5c-4d0a-9a51-6a8d1f0e7a11", expected_start=started)
        asyncio.run(_poll(lambda: inbox.frames))
        auth, envelope = (json.loads(line) for line in inbox.frames[0].decode().splitlines())
        assert auth == {"type": "auth", "token": inbox.token}
        assert envelope == {"msgV": 1, "msg_id": "0b8d2c62-7d5c-4d0a-9a51-6a8d1f0e7a11", "type": "user",
                            "message": {"role": "user", "content": "line one\nline two"}, "priority": "next"}
        # Negative controls: a changed worker identity or a loosened key file aborts before sending.
        from mpvoice.sessions import DeliveryError

        with pytest.raises(DeliveryError, match="worker_changed"):
            deliver_to_inbox(claude_dir, row, "x", "0b8d2c62-7d5c-4d0a-9a51-6a8d1f0e7a12", expected_start="Thu Jan  1 00:00:00 1970")
        key = next((claude_dir / "sessions").glob("*.key"))
        key.chmod(0o644)
        with pytest.raises(DeliveryError, match="not_private"):
            verify_inbox_registration(claude_dir, row)
        assert len(inbox.frames) == 1
    finally:
        inbox.close()


async def _poll(predicate) -> None:
    await wait_for(predicate)
