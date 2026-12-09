"""Live ``/ws/voice`` sessions: on-demand CPA realtime bridge, free AIStudio2API fallback, and announcements.

Wire protocol (legacy, shared by the web client and the iOS shell): client JSON ``hello``,
``set_mode``, ``request_state``, ``ping``, ``barge_in``, ``mic_start``, ``mic_stop``, ``text``,
``commit_draft``, ``cancel_draft`` plus binary 24 kHz mono PCM16 LE microphone frames; server JSON
``status``, ``state``, ``event``, ``draft``, ``approval_dismissed``, ``transcript``,
``audio_start``, ``audio_end``, ``clear_audio``, ``action_result``, ``error``, ``pong``, ``ping``
plus binary PCM16 speech in 9600-byte (0.2 s) frames.

A connected client idles in standby: hub events are spoken with the free TTS backend. The CPA
realtime WebSocket opens only when the user speaks or types, closes after ``idle_sleep_s``,
and is skipped while the hourly/daily budget or a quota cooldown forbids it; every realtime
failure replays the turn through STT + gateway brain + TTS without a protocol change.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import json
import logging
import os
import re
import sys
import time
from typing import Any, Literal
from uuid import uuid4

from tornado import ioloop, web, websocket
import websockets
from websockets.asyncio.client import connect as ws_connect

from mpcore.credentials import SecretValue
from mpcore.http_guard import check_ws_origin
from mpcore.process import ManagedProcess
from mpvoice.budget import RealtimeQuota, extract_quota_cooldown
from mpvoice.classify import _TIER1_QUESTION_TOOLS, normalize_question_answers
from mpvoice.drafts import VoiceHub
from mpvoice.hub import PRIO_FAILURE, PRIO_INFO, CopilotHub
from mpvoice.messages import VoiceMessages, format_duration

_LOG = logging.getLogger(__name__)

PCM_SAMPLE_RATE_HZ = 24_000
PCM_BYTES_PER_SAMPLE = 2
AUDIO_CHUNK_BYTES = 9_600
MAX_FALLBACK_PCM_BYTES = PCM_SAMPLE_RATE_HZ * PCM_BYTES_PER_SAMPLE * 45
MAX_WS_MESSAGE_BYTES = 256 * 1024
MAX_WS_JSON_BYTES = 64 * 1024
MAX_WS_TEXT_CHARS = 16 * 1024
DEFAULT_TIER1_GRACE_S = 8.0
DEFAULT_APPROVAL_TIMEOUT_S = 110.0
QUIET_BEFORE_ANNOUNCE_S = 1.5
FOLLOWUP_WINDOW_S = 10.0
FALLBACK_HISTORY_MAX_MESSAGES = 16
KEEPALIVE_MS = 25_000
DEFAULT_STT_HOTWORDS = ("pytest", "tmux", "Claude", "git", "proceed", "recap")

VoiceMode = Literal["standby", "handsfree", "ptt"]
VoiceBackend = Literal["auto", "realtime", "fallback"]
VoiceDispatcher = Callable[[str, str, Any], Any]
_VALID_MODES = frozenset({"standby", "handsfree", "ptt"})
_VALID_BACKENDS = frozenset({"auto", "realtime", "fallback"})

_ANSI_CSI_OSC = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])"
)
_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_BIDI_AND_ZERO_WIDTH = re.compile(r"[​-‏‪-‮⁦-⁩﻿]")
_HTML_TAG = re.compile(r"<[^>]*>")
_SECRET_PATTERNS = (
    re.compile(r"(?i)(sk-[a-z0-9_-]{12,}|ek_[a-z0-9_-]{12,}|ghp_[a-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})"),
    re.compile(r"(?i)(bearer\s+[a-z0-9._-]{12,})"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[^\s'\",;]{6,})"),
)
_MD_CODE = re.compile(r"```[\s\S]*?```")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_INLINE = re.compile(r"`([^`]+)`")
_MD_DECOR = re.compile(r"[*~#>]+|(?<!\w)_+|_+(?!\w)")
_WS_RUN = re.compile(r"\s+")


def sanitize_spoken_text(
    text: str,
    *,
    max_chars: int = 420,
    redaction: str = "[redacted]",
    code_placeholder: str = " ",
    ellipsis: str = "...",
) -> str:
    """Redact credentials and strip ANSI, control, BiDi, tag, and Markdown noise before TTS synthesis."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    cleaned = _MD_CODE.sub(f" {code_placeholder} ", cleaned)
    cleaned = _ANSI_CSI_OSC.sub(" ", cleaned)
    cleaned = _CTRL_CHARS.sub(" ", cleaned)
    cleaned = _BIDI_AND_ZERO_WIDTH.sub("", cleaned)
    cleaned = _HTML_TAG.sub(" ", cleaned)
    cleaned = cleaned.replace("<", " ").replace(">", " ").strip()
    if not cleaned:
        return ""
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(redaction, cleaned)
    cleaned = _MD_LINK.sub(r"\1", cleaned)
    cleaned = _MD_INLINE.sub(r"\1", cleaned)
    cleaned = _MD_DECOR.sub(" ", cleaned)
    cleaned = _WS_RUN.sub(" ", cleaned).strip()
    if len(cleaned) > max_chars:
        return cleaned[:max_chars].rstrip() + ellipsis
    return cleaned


def localized_sanitizer(messages: VoiceMessages) -> Callable[..., str]:
    """Bind the sanitizer to the catalog's redaction and code placeholders and a Unicode ellipsis."""

    def sanitize(text: str, *, max_chars: int = 420) -> str:
        return sanitize_spoken_text(
            text, max_chars=max_chars, redaction=messages.secret_redacted,
            code_placeholder=messages.code_elided, ellipsis="…",
        )

    return sanitize


def realtime_tools(messages: VoiceMessages) -> list[dict[str, Any]]:
    """Return the seven front desk tools in realtime ``function`` form."""
    m = messages
    obj = lambda props, required=(): {"type": "object", "properties": props, "required": list(required)}  # noqa: E731
    string = lambda desc: {"type": "string", "description": desc}  # noqa: E731
    return [
        {"type": "function", "name": "list_sessions", "description": m.tool_list_sessions, "parameters": obj({})},
        {"type": "function", "name": "recap_session", "description": m.tool_recap_session, "parameters": obj({
            "session": string(m.tool_recap_session_arg),
            "question": string(m.tool_recap_question_arg),
            "depth": {"type": "string", "enum": ["brief", "detail"], "description": m.tool_recap_depth_arg},
        })},
        {"type": "function", "name": "stage_message", "description": m.tool_stage_message, "parameters": obj({
            "session": string(m.tool_stage_message_session_arg), "text": string(m.tool_stage_message_text_arg),
        }, ("session", "text"))},
        {"type": "function", "name": "stage_tier1_approval", "description": m.tool_stage_tier1, "parameters": obj({
            "approval_id": string(m.tool_stage_tier1_approval_arg),
            "decision": {"type": "string", "enum": ["allow", "deny"]},
            "deny_message": string(m.tool_stage_tier1_deny_arg),
        }, ("approval_id", "decision"))},
        {"type": "function", "name": "stage_answer", "description": m.tool_stage_answer, "parameters": obj({
            "approval_id": string(m.tool_stage_answer_approval_arg),
            "answers": {"type": "object", "description": m.tool_stage_answer_answers_arg},
        }, ("approval_id", "answers"))},
        {"type": "function", "name": "commit_action", "description": m.tool_commit,
         "parameters": obj({"draft_id": string(m.tool_commit_draft_arg)}, ("draft_id",))},
        {"type": "function", "name": "cancel_action", "description": m.tool_cancel,
         "parameters": obj({"draft_id": string(m.tool_cancel_draft_arg)})},
    ]


def session_update_payload(mode: str, messages: VoiceMessages) -> dict[str, Any]:
    """Return the realtime ``session.update``: server VAD only in hands-free mode."""
    turn_detection = {"type": "server_vad", "threshold": 0.55, "silence_duration_ms": 650} if mode == "handsfree" else None
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "output_modalities": ["audio"],
            "audio": {"input": {"turn_detection": turn_detection}},
            "instructions": messages.system_instructions,
            "tools": realtime_tools(messages),
        },
    }


def trim_fallback_history(history: list[dict[str, Any]], max_messages: int = FALLBACK_HISTORY_MAX_MESSAGES) -> list[dict[str, Any]]:
    """Trim brain history to ``max_messages``, cutting only before a plain-text user turn."""
    fresh = lambda item: item.get("role") == "user" and isinstance(item.get("content"), str)  # noqa: E731
    if len(history) <= max_messages:
        return history
    for index in range(len(history) - max_messages, len(history)):
        if fresh(history[index]):
            return history[index:]
    for index in range(len(history) - 1, -1, -1):
        if fresh(history[index]):
            return history[index:]
    return []


class CaffeinateGuard:
    """Hold ``caffeinate -i -w <pid>`` while at least one voice client is connected (macOS only)."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and sys.platform == "darwin"
        self._count = 0
        self._proc: ManagedProcess | None = None

    def acquire(self) -> None:
        """Count one client and start caffeinate on the first."""
        self._count += 1
        if self.enabled and self._proc is None:
            proc = ManagedProcess(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            try:
                proc.start()
            except OSError as exc:
                _LOG.warning("caffeinate could not start: %s", exc)
                return
            self._proc = proc

    def release(self) -> None:
        """Count one disconnect and stop caffeinate after the last."""
        self._count = max(0, self._count - 1)
        if self._count == 0 and self._proc is not None:
            self._proc.terminate_group(grace_seconds=2.0)
            self._proc = None

    @property
    def active(self) -> bool:
        """Report whether the caffeinate child is running."""
        return self._proc is not None and self._proc.is_running()


def _not_configured(what: str) -> Callable[..., Any]:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(f"{what} is not configured")

    return fail


@dataclass
class VoiceBackends:
    """Upstream callables and realtime endpoint used by every voice session."""

    synthesize: Callable[[str], bytes]
    transcribe: Callable[..., str]
    complete: Callable[[dict[str, Any], float], dict[str, Any]]
    realtime_key: Callable[[], SecretValue | None]
    realtime_url: str = "ws://127.0.0.1:8317/v1/realtime"
    realtime_model: str = "gpt-realtime-mini"
    brain_model: str = "general-fast"

    @classmethod
    def unconfigured(cls) -> VoiceBackends:
        """Backends that fail clearly on use; realtime stays disabled."""
        return cls(
            synthesize=_not_configured("speech synthesis"),
            transcribe=_not_configured("speech transcription"),
            complete=_not_configured("the gateway brain"),
            realtime_key=lambda: None,
        )


class CopilotSession:
    """Full lifecycle of one ``/ws/voice`` client: standby announcements, on-demand realtime, fallback, tools."""

    def __init__(
        self,
        controller: VoiceRuntimeController,
        client_id: str,
        send_json: Callable[[dict[str, Any]], Awaitable[None] | None],
        send_binary: Callable[[bytes], Awaitable[None] | None],
    ) -> None:
        self.controller = controller
        self.hub = controller.copilot
        self.client_id = client_id
        self.send_json = send_json
        self.send_binary = send_binary
        self.budget = controller.quota
        self.backends = controller.backends
        self.msg = controller.messages
        self.sanitize = controller.sanitize
        self.mode: str = "standby"
        self.backend: str = "auto"
        self.client_kind = "web"
        self._closed = False
        self._mic_open = False
        self._last_user_speech_at = 0.0
        self._last_rt_activity_at = 0.0
        self._rt_connected_at = 0.0
        self._rt_ws: Any = None
        self._rt_reader_task: asyncio.Task[Any] | None = None
        self._rt_idle_task: asyncio.Task[Any] | None = None
        self._rt_lock = asyncio.Lock()
        self._speak_lock = asyncio.Lock()
        self._announce_queue: asyncio.PriorityQueue[tuple[int, float, int, dict[str, Any]]] = asyncio.PriorityQueue()
        self._announce_seq = 0
        self._announce_task: asyncio.Task[Any] | None = None
        self._cancel_playback = asyncio.Event()
        self._fallback_pcm = bytearray()
        self._fallback_history: list[dict[str, Any]] = []
        self._staged_in_current_turn: set[str] = set()
        self._rt_response_active = False
        self._rt_pending_text = ""
        self._rt_pending_audio = b""
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._cpa_key_missing_reported = False

    @property
    def closed(self) -> bool:
        """Report whether the session has been closed."""
        return self._closed

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def start(self) -> None:
        """Hold caffeinate, subscribe to hub frames, start the announcer, and send status + state."""
        self.controller.caffeinate.acquire()
        self.hub.register_listener(self.client_id, self._on_hub_broadcast)
        self._announce_task = asyncio.create_task(self._announce_worker())
        await self._send_status("standby", self.msg.status_connected)
        await self.push_state()

    async def close(self) -> None:
        """Stop playback, unsubscribe, close realtime, and release caffeinate."""
        if self._closed:
            return
        self._closed = True
        self._cancel_playback.set()
        self.hub.unregister_listener(self.client_id)
        if self._announce_task is not None:
            self._announce_task.cancel()
        for task in list(self._bg_tasks):
            task.cancel()
        await self._close_realtime()
        self.controller.caffeinate.release()

    async def _safe_send_json(self, obj: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            result = self.send_json(obj)
            if asyncio.iscoroutine(result):
                await result
        except (websocket.WebSocketClosedError, ConnectionError):
            return

    async def _safe_send_binary(self, data: bytes) -> None:
        if self._closed or not data:
            return
        try:
            result = self.send_binary(data)
            if asyncio.iscoroutine(result):
                await result
        except (websocket.WebSocketClosedError, ConnectionError):
            return

    async def _send_status(self, state: str, detail: str = "") -> None:
        await self._safe_send_json({
            "type": "status",
            "state": state,
            "detail": detail,
            "mode": self.mode,
            "backend": self.backend,
            "realtime_active": self._rt_ws is not None,
            "realtime_budget": self.budget.status_dict(),
            "caffeinate": self.controller.caffeinate.active,
        })

    async def push_state(self) -> None:
        """Send this client's hub snapshot (computed off-loop)."""
        loop = asyncio.get_running_loop()
        snap = await loop.run_in_executor(None, lambda: self.hub.get_state_snapshot(client_key=self.client_id))
        await self._safe_send_json({"type": "state", "state": snap})

    async def _on_hub_broadcast(self, frame: dict[str, Any]) -> None:
        if self._closed:
            return
        await self._safe_send_json(frame)
        if frame.get("type") == "event":
            event = frame.get("event") or {}
            self._announce_seq += 1
            await self._announce_queue.put((int(event.get("priority") or PRIO_INFO), time.time(), self._announce_seq, event))

    async def _announce_worker(self) -> None:
        try:
            while not self._closed:
                priority, _ts, _seq, event = await self._announce_queue.get()
                headline = str(event.get("headline") or "").strip()
                if not headline:
                    continue
                waited = 0.0
                while not self._closed and (time.time() - self._last_user_speech_at) < QUIET_BEFORE_ANNOUNCE_S and waited < 6.0:
                    await asyncio.sleep(0.25)
                    waited += 0.25
                if self._closed:
                    break
                await self.speak(
                    headline, purpose="announce",
                    open_followup_s=FOLLOWUP_WINDOW_S if priority <= PRIO_FAILURE else 8.0, event_meta=event,
                )
        except asyncio.CancelledError:
            return

    async def speak(
        self, text: str, *, purpose: str = "reply", open_followup_s: float = 0.0, event_meta: dict[str, Any] | None = None,
    ) -> None:
        """Caption, synthesize, and stream speech in 0.2 s frames; barge-in stops the stream."""
        clean = self.sanitize(text, max_chars=420)
        if not clean or self._closed:
            return
        async with self._speak_lock:
            self._cancel_playback.clear()
            await self._send_status("speaking", clean[:60])
            await self._safe_send_json({
                "type": "transcript", "role": "assistant", "text": clean, "final": True,
                "purpose": purpose, "event": event_meta,
            })
            loop = asyncio.get_running_loop()
            try:
                pcm = await loop.run_in_executor(None, self.backends.synthesize, clean)
            except Exception as exc:
                await self._safe_send_json({"type": "error", "message": self.msg.error_tts.format(error=exc)})
                await self._send_status("standby", self.msg.status_tts_degraded)
                return
            if not pcm or self._cancel_playback.is_set() or self._closed:
                await self._send_status("standby", self.msg.status_interrupted)
                return
            if len(pcm) % PCM_BYTES_PER_SAMPLE:
                pcm = pcm[:-1]
            await self._safe_send_json({
                "type": "audio_start", "sample_rate": PCM_SAMPLE_RATE_HZ, "channels": 1,
                "format": "pcm16le", "purpose": purpose,
            })
            for offset in range(0, len(pcm), AUDIO_CHUNK_BYTES):
                if self._cancel_playback.is_set() or self._closed:
                    await self._safe_send_json({"type": "clear_audio"})
                    break
                await self._safe_send_binary(pcm[offset:offset + AUDIO_CHUNK_BYTES])
                await asyncio.sleep(0.01)
            interrupted = self._cancel_playback.is_set()
            await self._safe_send_json({
                "type": "audio_end", "interrupted": interrupted, "open_followup_s": 0.0 if interrupted else open_followup_s,
            })
            await self._send_status(
                "standby", self.msg.status_awaiting_followup if open_followup_s and not interrupted else self.msg.status_idle,
            )

    # -- client frames ------------------------------------------------------------

    async def handle_client_json(self, msg: dict[str, Any]) -> None:
        """Process one client JSON control frame."""
        kind = str(msg.get("type") or "").strip()
        m = self.msg
        if kind == "ping":
            await self._safe_send_json({"type": "pong", "ts": time.time()})
        elif kind == "hello":
            self.client_kind = str(msg.get("client") or "web")[:24]
            if msg.get("mode") in _VALID_MODES:
                await self._apply_mode(str(msg["mode"]))
            if msg.get("backend") in _VALID_BACKENDS:
                self.backend = str(msg["backend"])
            await self._send_status("standby", m.status_handshake.format(client=self.client_kind))
            await self.push_state()
        elif kind == "set_mode":
            if msg.get("mode") in _VALID_MODES:
                await self._apply_mode(str(msg["mode"]))
            if msg.get("backend") in _VALID_BACKENDS:
                self.backend = str(msg["backend"])
                if self.backend == "fallback":
                    await self._close_realtime()
            await self._send_status("standby", m.status_mode.format(mode=self.mode, backend=self.backend))
        elif kind == "request_state":
            await self.push_state()
        elif kind == "barge_in":
            await self._handle_barge_in()
        elif kind == "mic_start":
            await self._mic_start()
        elif kind == "mic_stop":
            await self._mic_stop()
        elif kind == "text":
            await self._text_turn(msg.get("text"))
        elif kind == "commit_draft":
            result = await self.hub.commit_action(str(msg.get("draft_id") or "").strip(), client_key=self.client_id)
            await self.push_state()
            spoken = result.get("spoken_result") if result.get("ok") else m.spoken_action_failed.format(error=result.get("error"))
            await self._safe_send_json({"type": "action_result", "result": result})
            await self.speak(str(spoken), purpose="action_result")
        elif kind == "cancel_draft":
            result = self.hub.cancel_action(str(msg.get("draft_id") or "").strip(), client_key=self.client_id)
            await self.push_state()
            await self._safe_send_json({"type": "action_result", "result": result})
            if result.get("cancelled"):
                await self.speak(m.spoken_draft_cancelled, purpose="action_result")

    async def _mic_start(self) -> None:
        m = self.msg
        self._staged_in_current_turn.clear()
        await self._handle_barge_in()
        self._mic_open = True
        self._last_user_speech_at = time.time()
        self._fallback_pcm.clear()
        self._rt_pending_audio = b""
        if self._should_use_realtime():
            if not await self._ensure_realtime():
                await self._send_status("listening", m.status_listening_fallback)
                return
        elif self.budget.in_cooldown():
            await self._send_status("listening", m.status_listening_cooldown)
            return
        elif await self._report_missing_cpa_key():
            await self._send_status("listening", m.status_listening_no_key)
            return
        await self._send_status("listening", m.status_listening)

    async def _mic_stop(self) -> None:
        self._mic_open = False
        if self._rt_ws is not None:
            self._last_rt_activity_at = time.time()
            self._rt_pending_audio = bytes(self._fallback_pcm)
            try:
                await self._rt_ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                await self._rt_ws.send(json.dumps({"type": "response.create"}))
                await self._send_status("thinking", self.msg.status_processing_voice)
            except (websockets.ConnectionClosed, OSError) as exc:
                pcm = self._rt_pending_audio or bytes(self._fallback_pcm)
                self._rt_pending_audio = b""
                self._fallback_pcm.clear()
                await self._close_realtime()
                await self._safe_send_json({"type": "error", "message": self.msg.error_rt_interrupted.format(error=exc)})
                if pcm:
                    await self._run_fallback_audio_turn(pcm)
        elif self._fallback_pcm:
            pcm = bytes(self._fallback_pcm)
            self._fallback_pcm.clear()
            await self._run_fallback_audio_turn(pcm)
        else:
            await self._send_status("standby", self.msg.status_idle)

    async def _text_turn(self, raw: Any) -> None:
        if not isinstance(raw, str):
            await self._safe_send_json({"type": "error", "message": "invalid_text"})
            return
        if len(raw) > MAX_WS_TEXT_CHARS:
            await self._safe_send_json({"type": "error", "message": "text_too_large"})
            return
        text = raw.strip()
        if not text:
            return
        self._staged_in_current_turn.clear()
        await self._handle_barge_in()
        await self._safe_send_json({"type": "transcript", "role": "user", "text": text, "final": True})
        if self._should_use_realtime() and await self._ensure_realtime():
            self._last_rt_activity_at = time.time()
            self._rt_pending_text = text
            try:
                await self._rt_ws.send(json.dumps({
                    "type": "conversation.item.create",
                    "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
                }))
                await self._rt_ws.send(json.dumps({"type": "response.create"}))
                await self._send_status("thinking", self.msg.status_thinking)
                return
            except (websockets.ConnectionClosed, OSError):
                self._rt_pending_text = ""
                await self._close_realtime()
        else:
            await self._report_missing_cpa_key()
        await self.run_fallback_text_turn(text)

    async def handle_client_audio(self, pcm: bytes) -> None:
        """Buffer microphone PCM (45 s cap) and forward it to an open realtime session.

        Accepts PCM frames even if a reconnect arrived before a fresh ``mic_start`` frame,
        implicitly marking the mic open so audio is never silently dropped.
        """
        if self._closed or not pcm:
            return
        if len(pcm) % PCM_BYTES_PER_SAMPLE:
            await self._safe_send_json({"type": "error", "message": "invalid_pcm16"})
            return
        if not self._mic_open:
            self._mic_open = True
        self._last_user_speech_at = time.time()
        room = MAX_FALLBACK_PCM_BYTES - len(self._fallback_pcm)
        if room > 0:
            self._fallback_pcm.extend(pcm[:room])
        if self._rt_ws is not None:
            self._last_rt_activity_at = time.time()
            try:
                await self._rt_ws.send(json.dumps({
                    "type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode("ascii"),
                }))
            except (websockets.ConnectionClosed, OSError):
                await self._close_realtime()

    async def _handle_barge_in(self) -> None:
        self._cancel_playback.set()
        await self._safe_send_json({"type": "clear_audio"})
        if self._rt_ws is not None and self._rt_response_active:
            try:
                await self._rt_ws.send(json.dumps({"type": "response.cancel"}))
            except (websockets.ConnectionClosed, OSError):
                await self._close_realtime()

    # -- tools ------------------------------------------------------------------

    async def execute_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run one front desk tool behind the same staging and same-turn guardrails for both brains."""
        loop = asyncio.get_running_loop()
        hub = self.hub
        if name == "list_sessions":
            snap = await loop.run_in_executor(None, lambda: hub.get_state_snapshot(client_key=self.client_id))
            keys = ("sid", "name", "project", "state", "pending_tool", "pending_approvals")
            return {"ok": True, "sessions": [{k: s[k] for k in keys} for s in snap["sessions"]], "active_draft": snap["active_draft"]}
        if name == "recap_session":
            target = str(args.get("session") or hub.focused_sid or "").strip()
            depth = "detail" if str(args.get("depth") or "") == "detail" else "brief"
            res = await loop.run_in_executor(None, lambda: hub.snapshotter.build_recap(
                target, question=str(args.get("question") or "").strip(), depth=depth, use_llm=True,
                pending_approvals=hub.approvals,
            ))
            return {"ok": res.get("ok"), "spoken_recap": res.get("spoken_recap"), "error": res.get("error"),
                    "session": (res.get("session") or {}).get("name"), "state": (res.get("session") or {}).get("state")}
        if name in ("stage_message", "stage_tier1_approval", "stage_answer"):
            if name == "stage_message":
                res = await loop.run_in_executor(None, lambda: hub.stage_message(
                    str(args.get("session") or ""), str(args.get("text") or ""), client_key=self.client_id))
            elif name == "stage_tier1_approval":
                res = hub.stage_tier1_approval(str(args.get("approval_id") or ""), str(args.get("decision") or ""),
                                               deny_message=str(args.get("deny_message") or ""), client_key=self.client_id)
            else:
                answers = args.get("answers") if isinstance(args.get("answers"), dict) else {}
                res = hub.stage_answer(str(args.get("approval_id") or ""), answers, client_key=self.client_id)
            if res.get("ok"):
                self._staged_in_current_turn.add(res["draft"]["draft_id"])
            await self.push_state()
            return res
        if name == "commit_action":
            draft_id = str(args.get("draft_id") or "").strip()
            if draft_id in self._staged_in_current_turn:
                return {"ok": False, "error": self.msg.tool_same_turn_commit}
            res = await hub.commit_action(draft_id, client_key=self.client_id)
            await self.push_state()
            return res
        if name == "cancel_action":
            res = hub.cancel_action(str(args.get("draft_id") or ""), client_key=self.client_id)
            await self.push_state()
            return res
        return {"ok": False, "error": self.msg.tool_unknown.format(name=name)}

    # -- realtime ---------------------------------------------------------------

    def _should_use_realtime(self) -> bool:
        return self.backend != "fallback" and self.budget.within_budget() and self.backends.realtime_key() is not None

    async def _report_missing_cpa_key(self) -> bool:
        if self.backend == "fallback" or self.backends.realtime_key() is not None:
            return False
        if not self._cpa_key_missing_reported:
            self._cpa_key_missing_reported = True
            await self._safe_send_json({"type": "error", "message": self.msg.error_cpa_key_missing})
        return True

    async def _apply_mode(self, mode: str) -> None:
        if mode == self.mode:
            return
        self.mode = mode
        ws = self._rt_ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps(session_update_payload(mode, self.msg)))
        except (websockets.ConnectionClosed, OSError) as exc:
            await self._close_realtime()
            await self._safe_send_json({"type": "error", "message": self.msg.error_rt_mode_sync.format(error=exc)})

    def _quota_from(self, err: dict[str, Any], text: str, **kwargs: Any) -> None:
        is_quota, until_ts, duration, reason = extract_quota_cooldown(err, text, **kwargs)
        if is_quota:
            self.budget.enter_cooldown(until_ts=until_ts, duration_s=duration, reason=reason)

    async def _await_event(self, ws: Any, wanted: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return False
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            event = json.loads(raw) if isinstance(raw, str) else {}
            if event.get("type") == wanted:
                return True
            if event.get("type") == "error":
                err = event.get("error") if isinstance(event.get("error"), dict) else {}
                self._quota_from(err, str(event.get("error") or ""))
                return False

    async def _ensure_realtime(self) -> bool:
        async with self._rt_lock:
            if self._rt_ws is not None:
                self._last_rt_activity_at = time.time()
                return True
            key = self.backends.realtime_key()
            if key is None:
                return False
            url = f"{self.backends.realtime_url}?model={self.backends.realtime_model}"
            ws = None
            try:
                ws = await ws_connect(url, additional_headers={"Authorization": f"Bearer {key.reveal()}"},
                                      open_timeout=10, max_size=2**24)
                if not await self._await_event(ws, "session.created", 10.0):
                    await ws.close()
                    return False
                await ws.send(json.dumps(session_update_payload(self.mode, self.msg)))
                if not await self._await_event(ws, "session.updated", 8.0):
                    await ws.close()
                    return False
            except (OSError, TimeoutError, websockets.WebSocketException, ValueError) as exc:
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                headers = getattr(response, "headers", None)
                retry_after = headers.get("Retry-After") if headers is not None else None
                self._quota_from({}, str(exc), http_status=status, retry_after=retry_after)
                if ws is not None:
                    await ws.close()
                await self._safe_send_json({"type": "error", "message": self.msg.error_rt_connect.format(error=exc)})
                return False
            self._rt_ws = ws
            self._rt_connected_at = time.time()
            self._last_rt_activity_at = self._rt_connected_at
            self._rt_reader_task = asyncio.create_task(self.realtime_reader_loop(ws))
            self._rt_idle_task = asyncio.create_task(self._realtime_idle_watchdog())
            return True

    async def _close_realtime(self) -> None:
        ws = self._rt_ws
        self._rt_ws = None
        self._rt_response_active = False
        if self._rt_connected_at > 0:
            self.budget.record(time.time() - self._rt_connected_at)
            self._rt_connected_at = 0.0
        for task in (self._rt_idle_task, self._rt_reader_task):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self._rt_idle_task = None
        self._rt_reader_task = None
        if ws is not None:
            await ws.close()

    async def _realtime_idle_watchdog(self) -> None:
        try:
            while not self._closed and self._rt_ws is not None:
                await asyncio.sleep(min(5.0, self.controller.idle_sleep_s))
                idle = time.time() - self._last_rt_activity_at
                if idle >= self.controller.idle_sleep_s or not self.budget.within_budget():
                    await self._close_realtime()
                    await self._send_status("standby", self.msg.status_idle_sleep)
                    return
        except asyncio.CancelledError:
            return

    async def realtime_reader_loop(self, ws: Any) -> None:
        """Translate realtime upstream events into client frames and run tool calls."""
        audio_started = False
        turn_error_recorded = False
        pending_calls: list[tuple[str, str, str]] = []
        reply_buf: list[str] = []
        try:
            async for raw in ws:
                if self._closed or self._rt_ws is not ws:
                    break
                if not isinstance(raw, str):
                    continue
                event = json.loads(raw)
                kind = event.get("type", "")
                self._last_rt_activity_at = time.time()
                if kind == "input_audio_buffer.speech_started":
                    self._staged_in_current_turn.clear()
                    self._last_user_speech_at = time.time()
                    self._rt_pending_audio = b""
                    await self._safe_send_json({"type": "clear_audio"})
                    await self._send_status("listening", self.msg.status_heard_speech)
                elif kind in ("input_audio_buffer.speech_stopped", "input_audio_buffer.committed"):
                    if self._fallback_pcm and not self._rt_pending_audio:
                        self._rt_pending_audio = bytes(self._fallback_pcm)
                elif kind == "conversation.item.input_audio_transcription.completed":
                    text = str(event.get("transcript") or "").strip()
                    if text:
                        await self._safe_send_json({"type": "transcript", "role": "user", "text": text, "final": True})
                elif kind in ("response.output_audio.delta", "response.audio.delta"):
                    if not audio_started:
                        audio_started = True
                        self.budget.record_success()
                        self._rt_pending_audio = b""
                        self._rt_pending_text = ""
                        self._fallback_pcm.clear()
                        await self._send_status("speaking", self.msg.status_replying)
                        await self._safe_send_json({"type": "audio_start", "sample_rate": PCM_SAMPLE_RATE_HZ,
                                                    "channels": 1, "format": "pcm16le", "purpose": "reply"})
                    chunk = base64.b64decode(event.get("delta", ""))
                    if chunk:
                        await self._safe_send_binary(chunk)
                elif kind in ("response.output_audio_transcript.delta", "response.audio_transcript.delta", "response.output_text.delta"):
                    delta = str(event.get("delta") or "")
                    if delta:
                        reply_buf.append(delta)
                        await self._safe_send_json({"type": "transcript", "role": "assistant", "delta": delta, "final": False})
                elif kind == "response.function_call_arguments.done":
                    pending_calls.append((str(event.get("name") or ""), str(event.get("arguments") or "{}"), str(event.get("call_id") or "")))
                elif kind == "response.created":
                    self._rt_response_active = True
                    turn_error_recorded = False
                elif kind == "response.done":
                    self._rt_response_active = False
                    response = event.get("response") if isinstance(event.get("response"), dict) else {}
                    if str(response.get("status") or "") == "failed" and not audio_started:
                        if turn_error_recorded:
                            turn_error_recorded = False
                            continue
                        turn_error_recorded = True
                        details = response.get("status_details") if isinstance(response.get("status_details"), dict) else {}
                        err = details.get("error") if isinstance(details.get("error"), dict) else {}
                        if await self._handle_realtime_turn_error(err, str(err.get("message") or details or "response failed"), audio_started=False):
                            break
                        continue
                    turn_error_recorded = False
                    self.budget.record_success()
                    self._rt_pending_text, self._rt_pending_audio = "", b""
                    self._fallback_pcm.clear()
                    if audio_started:
                        audio_started = False
                        await self._safe_send_json({"type": "audio_end", "interrupted": False, "open_followup_s": FOLLOWUP_WINDOW_S})
                    if reply_buf:
                        await self._safe_send_json({"type": "transcript", "role": "assistant", "text": "".join(reply_buf), "final": True})
                        reply_buf.clear()
                    if pending_calls:
                        calls, pending_calls = list(pending_calls), []
                        for fn_name, fn_args, call_id in calls:
                            try:
                                parsed = json.loads(fn_args or "{}")
                            except ValueError:
                                parsed = {}
                            result = await self.execute_tool(fn_name, parsed if isinstance(parsed, dict) else {})
                            await ws.send(json.dumps({"type": "conversation.item.create", "item": {
                                "type": "function_call_output", "call_id": call_id,
                                "output": json.dumps(result, ensure_ascii=False)}}))
                        await ws.send(json.dumps({"type": "response.create"}))
                    else:
                        await self._send_status("standby", self.msg.status_reply_done)
                elif kind == "error":
                    err = event.get("error") if isinstance(event.get("error"), dict) else {}
                    text = str(err.get("message") or event.get("error") or "realtime error")
                    if "no active response" in text.lower() or turn_error_recorded:
                        continue
                    turn_error_recorded = True
                    if await self._handle_realtime_turn_error(err, text, audio_started=audio_started):
                        break
        except asyncio.CancelledError:
            pass
        except (websockets.WebSocketException, OSError, ValueError) as exc:
            if not self._closed:
                await self._safe_send_json({"type": "error", "message": self.msg.error_rt_closed.format(error=exc)})
        finally:
            if self._rt_ws is ws:
                await self._close_realtime()

    async def _handle_realtime_turn_error(self, err: dict[str, Any], text: str, *, audio_started: bool) -> bool:
        m = self.msg
        self._rt_response_active = False
        is_quota, until_ts, duration, reason = extract_quota_cooldown(err, text)
        tripped = False
        if is_quota:
            self.budget.enter_cooldown(until_ts=until_ts, duration_s=duration, reason=reason)
            tripped = True
        elif not audio_started:
            tripped = self.budget.record_failure(reason=str(err.get("type") or err.get("code") or "server_error"))
        pending_text = self._rt_pending_text
        pending_pcm = self._rt_pending_audio or bytes(self._fallback_pcm)
        self._rt_pending_text, self._rt_pending_audio = "", b""
        self._fallback_pcm.clear()
        duration_text = format_duration(self.budget.cooldown_remaining_s(), m)
        if not audio_started and pending_text:
            notice = (m.error_rt_quota_text if is_quota else
                      m.error_rt_cooldown_text.format(duration=duration_text) if tripped else m.error_rt_transient_text)
            await self._safe_send_json({"type": "error", "message": notice})
            self._spawn(self.run_fallback_text_turn(pending_text))
        elif not audio_started and pending_pcm:
            notice = (m.error_rt_quota_audio if is_quota else
                      m.error_rt_cooldown_audio.format(duration=duration_text) if tripped else m.error_rt_transient_audio)
            await self._safe_send_json({"type": "error", "message": notice})
            self._spawn(self._run_fallback_audio_turn(pending_pcm))
        else:
            await self._safe_send_json({"type": "error", "message": m.error_rt_upstream.format(error=text[:160])})
            await self._send_status("standby", m.status_rt_cooled if tripped else m.status_rt_error)
        return tripped

    # -- free fallback ------------------------------------------------------------

    async def _run_fallback_audio_turn(self, pcm: bytes) -> None:
        await self._send_status("thinking", self.msg.status_fallback_transcribing)
        loop = asyncio.get_running_loop()
        sessions = await loop.run_in_executor(None, self.hub.snapshotter.list_sessions)
        hotwords = list(self.controller.stt_hotwords) + [s["name"] for s in sessions[:12]]
        try:
            text = await loop.run_in_executor(None, lambda: self.backends.transcribe(pcm, hotwords))
        except Exception as exc:
            await self._safe_send_json({"type": "error", "message": self.msg.error_stt.format(error=exc)})
            await self._send_status("standby", self.msg.status_stt_failed)
            return
        if not text:
            await self._send_status("standby", self.msg.status_stt_empty)
            return
        await self._safe_send_json({"type": "transcript", "role": "user", "text": text, "final": True})
        await self.run_fallback_text_turn(text)

    def _brain_request(self) -> dict[str, Any]:
        return {
            "model": self.backends.brain_model,
            "max_tokens": 1536,
            "system": self.msg.system_instructions,
            "tools": [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in realtime_tools(self.msg)],
            "messages": list(self._fallback_history),
        }

    async def run_fallback_text_turn(self, text: str, *, speak: bool = True) -> str:
        """Gateway brain tool loop (at most four steps) followed by spoken reply with a follow-up window."""
        await self._send_status("thinking", self.msg.status_frontdesk)
        self._fallback_history.append({"role": "user", "content": text})
        self._fallback_history = trim_fallback_history(self._fallback_history)
        loop = asyncio.get_running_loop()
        reply = ""
        for _step in range(4):
            try:
                response = await loop.run_in_executor(None, self.backends.complete, self._brain_request(), 25.0)
            except Exception as exc:
                reply = self.msg.reply_frontdesk_unavailable.format(error=exc)
                break
            content = response.get("content") or []
            self._fallback_history.append({"role": "assistant", "content": content})
            uses = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
            texts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
            if not uses:
                reply = " ".join(t.strip() for t in texts if t.strip())
                break
            blocks = []
            for use in uses:
                result = await self.execute_tool(str(use.get("name") or ""), use.get("input") if isinstance(use.get("input"), dict) else {})
                blocks.append({"type": "tool_result", "tool_use_id": str(use.get("id") or ""), "content": json.dumps(result, ensure_ascii=False)})
            self._fallback_history.append({"role": "user", "content": blocks})
        else:
            reply = self.msg.reply_too_many_steps
        clean = self.sanitize(reply, max_chars=400) or self.msg.reply_ok
        if speak:
            await self.speak(clean, purpose="reply", open_followup_s=FOLLOWUP_WINDOW_S)
        else:
            await self._safe_send_json({"type": "transcript", "role": "assistant", "text": clean, "final": True})
            await self._send_status("standby", self.msg.status_idle)
        return clean


@dataclass(frozen=True)
class _ApprovalBinding:
    approval_id: str
    kind: Literal["tier1_approval", "answer"]
    decision: str
    deny_message: str = ""
    updated_input: dict[str, Any] | None = None


class VoiceRuntimeController:
    """Owns the copilot hub, live sessions, and the generic staged-draft API used by ``/api/voice/drafts``."""

    def __init__(
        self,
        hub: VoiceHub,
        copilot: CopilotHub,
        *,
        quota: RealtimeQuota | None = None,
        backends: VoiceBackends | None = None,
        dispatcher: VoiceDispatcher | None = None,
        caffeinate: CaffeinateGuard | None = None,
        idle_sleep_s: float = 90.0,
        stt_hotwords: Sequence[str] = DEFAULT_STT_HOTWORDS,
    ) -> None:
        self._hub = hub
        self.copilot = copilot
        self.quota = quota or RealtimeQuota()
        self.backends = backends or VoiceBackends.unconfigured()
        self._dispatcher = dispatcher
        self.caffeinate = caffeinate or CaffeinateGuard(enabled=False)
        self.idle_sleep_s = float(idle_sleep_s)
        self.stt_hotwords = tuple(stt_hotwords)
        self.messages = copilot.messages
        self.sanitize = localized_sanitizer(self.messages)
        self._sessions: dict[str, CopilotSession] = {}
        self._approval_bindings: dict[str, _ApprovalBinding] = {}
        self._draft_targets: dict[str, str] = {}
        self._closing: set[asyncio.Task[Any]] = set()

    @property
    def hub(self) -> VoiceHub:
        """Return the single-use draft authority."""
        return self._hub

    @property
    def client_count(self) -> int:
        """Return the number of connected ``/ws/voice`` sessions."""
        return len(self._sessions)

    def open_session(
        self, send_json: Callable[[dict[str, Any]], Awaitable[None] | None], send_binary: Callable[[bytes], Awaitable[None] | None],
        *, client_id: str | None = None,
    ) -> CopilotSession:
        """Create (but do not start) a session for one WebSocket client."""
        session = CopilotSession(self, client_id or f"vc_{uuid4().hex[:8]}", send_json, send_binary)
        self._sessions[session.client_id] = session
        return session

    async def close_session(self, client_id: str) -> None:
        """Close and forget one session."""
        session = self._sessions.pop(client_id, None)
        if session is not None:
            await session.close()

    def schedule_close(self, client_id: str) -> None:
        """Close one session from a synchronous callback, keeping the task referenced until done."""
        task = asyncio.ensure_future(self.close_session(client_id))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def state_snapshot(self) -> dict[str, Any]:
        """Return the legacy ``/api/voice/state`` body (blocking; run off-loop)."""
        return {**self.copilot.get_state_snapshot(), "realtime_budget": self.quota.status_dict(),
                "caffeinate": self.caffeinate.active}

    def build_recap(self, session: str = "", *, question: str = "", depth: str = "brief", use_llm: bool = True) -> dict[str, Any]:
        """Run the read-only recap for one session (blocking; run off-loop)."""
        return self.copilot.snapshotter.build_recap(
            session.strip(), question=question.strip(), depth="detail" if depth == "detail" else "brief",
            use_llm=use_llm, pending_approvals=self.copilot.approvals,
        )

    async def ingest_hook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Forward a loopback Claude Code hook to the copilot hub."""
        return await self.copilot.handle_hook(payload)

    def stage_action(
        self,
        kind: Literal["message", "tier1_approval", "answer"],
        target_ref: str,
        summary: str,
        payload: Any,
        *,
        ttl_seconds: float = 60.0,
        approval_id: str = "",
        approval_decision: str = "",
        deny_message: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """Stage a generic draft; approval drafts must reference a pending Tier 1 approval (else PermissionError)."""
        ap_id = str(approval_id or "").strip()
        binding: _ApprovalBinding | None = None
        approvals = self.copilot.approvals
        if kind == "tier1_approval":
            decision = str(approval_decision or "").strip().lower()
            if decision not in ("allow", "deny"):
                raise ValueError("tier1_approval requires explicit approval_decision ('allow' or 'deny').")
            pending = approvals.get(ap_id) if ap_id else None
            if pending is None or pending.resolved or pending.tier != 1:
                raise PermissionError("Tier-2 or unknown approvals cannot be staged by voice.")
            if pending.tool_name in _TIER1_QUESTION_TOOLS and decision == "allow":
                raise ValueError("AskUserQuestion cannot be allowed via tier1_approval; use kind='answer' with answers.")
            binding = _ApprovalBinding(ap_id, "tier1_approval", decision, str(deny_message or "").strip()[:200])
        elif ap_id:
            if kind != "answer":
                raise ValueError("approval_id is only valid for tier1_approval or answer drafts.")
            pending = approvals.get(ap_id)
            if pending is None or pending.resolved or pending.tier != 1 or pending.tool_name not in _TIER1_QUESTION_TOOLS:
                raise PermissionError("Target approval is not an active Tier-1 AskUserQuestion.")
            raw = payload.get("answers") if isinstance(payload, dict) else None
            answers = normalize_question_answers(pending.tool_input, raw)
            binding = _ApprovalBinding(ap_id, "answer", "allow", updated_input={**pending.tool_input, "answers": answers})
        draft_id, readback = self._hub.stage_draft(kind, target_ref, summary, payload, ttl_seconds=ttl_seconds)
        self._draft_targets[draft_id] = target_ref
        if binding is not None:
            self._approval_bindings[draft_id] = binding
        return draft_id, readback

    def _resolve_binding(self, binding: _ApprovalBinding) -> bool:
        pending = self.copilot.approvals.get(binding.approval_id)
        if pending is None or pending.resolved or pending.tier != 1 or pending.future.done():
            return False
        if binding.kind == "answer":
            decision: dict[str, Any] = {"behavior": "allow", "updatedInput": binding.updated_input}
        elif binding.decision == "allow":
            decision = {"behavior": "allow"}
        else:
            decision = {"behavior": "deny", "message": binding.deny_message or self.messages.default_deny_message}
        pending.resolved = True
        pending.resolution = binding.decision
        pending.future.set_result({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}})
        self.copilot.broadcast({"type": "approval_dismissed", "approval_ids": [pending.approval_id], "reason": binding.kind})
        return True

    async def commit_action(
        self, draft_id: str, *, fresh_target_ref: str | None = None, run_offloop: Callable[..., Awaitable[Any]] | None = None,
    ) -> dict[str, Any]:
        """Consume a generic draft once; resolve its approval binding or dispatch the message off-loop."""
        did = str(draft_id or "").strip()
        if not did:
            return {"ok": False, "error": "missing_draft_id"}
        expected = fresh_target_ref if fresh_target_ref is not None else self._draft_targets.get(did)
        if expected is None:
            return {"ok": False, "error": "draft_unavailable_or_target_mismatch", "draft_id": did}
        try:
            kind, target_ref, payload = self._hub.claim_draft(did, fresh_target_ref=expected)
        except PermissionError:
            self._draft_targets.pop(did, None)
            self._approval_bindings.pop(did, None)
            return {"ok": False, "error": "draft_unavailable_or_target_mismatch", "draft_id": did}
        self._draft_targets.pop(did, None)
        binding = self._approval_bindings.pop(did, None)
        if binding is not None:
            if not self._resolve_binding(binding):
                return {"ok": False, "error": "approval_unavailable", "draft_id": did}
            return {"ok": True, "confirmed": True, "draft_id": did, "kind": kind, "target_ref": target_ref,
                    "result": {"resolved": binding.approval_id}}
        if self._dispatcher is None:
            return {"ok": False, "error": "dispatcher_unavailable", "draft_id": did}
        runner = run_offloop if run_offloop is not None else asyncio.to_thread
        try:
            result = await runner(self._dispatcher, kind, target_ref, payload)
        except Exception as exc:
            return {"ok": False, "error": "dispatch_failed", "detail": str(exc)[:200], "draft_id": did}
        return {"ok": True, "confirmed": True, "draft_id": did, "kind": kind, "target_ref": target_ref, "result": result}

    def cancel_action(self, draft_id: str) -> dict[str, Any]:
        """Cancel a generic draft without executing it."""
        did = str(draft_id or "").strip()
        canceled = self._hub.cancel_draft(did)
        self._draft_targets.pop(did, None)
        self._approval_bindings.pop(did, None)
        return {"ok": canceled, "canceled": canceled, "draft_id": did}

    def close(self) -> None:
        """Release waiting approvals fail-closed and close every live session (realtime sockets included)."""
        self.copilot.release_all("controller_closed")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            for session in list(self._sessions.values()):
                session._closed = True
                self.copilot.unregister_listener(session.client_id)
                self.caffeinate.release()
            self._sessions.clear()
            return
        for client_id in list(self._sessions):
            self.schedule_close(client_id)


def build_voice_socket_handler(
    base_handler: type[web.RequestHandler],
    controller: VoiceRuntimeController,
) -> type[websocket.WebSocketHandler]:
    """Create the authenticated, Origin-gated ``/ws/voice`` handler with a 25 s application keepalive."""

    class _VoiceSocketHandler(websocket.WebSocketHandler, base_handler):
        _session: CopilotSession | None = None
        _ping: ioloop.PeriodicCallback | None = None

        @property
        def max_message_size(self) -> int:
            return MAX_WS_MESSAGE_BYTES

        async def _admit(self) -> bool:
            # Origin and identity are checked in open() so clients get the legacy close codes
            # (4403 bad origin, 4401 unauthorized) instead of an HTTP error at the upgrade.
            return True

        def check_origin(self, origin: str) -> bool:
            return True

        def _origin_allowed(self) -> bool:
            try:
                return check_ws_origin(self.request.headers, self.settings["workspace_ingress"].allowed_origins).allowed
            except ValueError:
                return False

        async def open(self) -> None:
            if not self._origin_allowed():
                self.close(4403, "bad origin")
                return
            if not self.settings["workspace_auth"].identify(self):
                self.close(4401, "unauthorized")
                return

            async def send_json(obj: dict[str, Any]) -> None:
                if self.ws_connection is None or self.ws_connection.is_closing():
                    return
                await self.write_message(json.dumps(obj, ensure_ascii=False), binary=False)

            async def send_binary(data: bytes) -> None:
                if self.ws_connection is None or self.ws_connection.is_closing():
                    return
                await self.write_message(data, binary=True)

            self._session = controller.open_session(send_json, send_binary)
            await self._session.start()
            self._ping = ioloop.PeriodicCallback(self._keepalive, KEEPALIVE_MS)
            self._ping.start()

        def _keepalive(self) -> None:
            if self.ws_connection is not None and not self.ws_connection.is_closing():
                self.write_message(json.dumps({"type": "ping", "ts": time.time()}))

        async def on_message(self, message: str | bytes) -> None:
            session = self._session
            if session is None:
                return
            if isinstance(message, (bytes, bytearray)):
                await session.handle_client_audio(bytes(message))
                return
            if len(message.encode("utf-8")) > MAX_WS_JSON_BYTES:
                await session._safe_send_json({"type": "error", "message": "json_frame_too_large"})
                return
            try:
                parsed = json.loads(message or "{}")
            except ValueError:
                return
            if isinstance(parsed, dict):
                await session.handle_client_json(parsed)

        def on_close(self) -> None:
            if self._ping is not None:
                self._ping.stop()
                self._ping = None
            session, self._session = self._session, None
            if session is not None:
                controller.schedule_close(session.client_id)

    return _VoiceSocketHandler
