"""Opt-in workspace bundle: live ``/ws/voice`` copilot, loopback Claude hook, and staged action routes."""

from __future__ import annotations

from collections.abc import Sequence
import ipaddress
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tornado import web

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.evidence import EvidenceStore
from mpcore.http_guard import is_loopback_host_header
from mpvoice.backends import GatewayClient, SecretSource, SpeechBackend
from mpvoice.budget import RealtimeBudgetTracker, RealtimeQuota
from mpvoice.classify import classify_permission_request
from mpvoice.drafts import VoiceHub
from mpvoice.hub import CopilotHub, MessageDeliverer
from mpvoice.messages import VoiceMessages, load_voice_messages
from mpvoice.sessions import SessionSnapshotter, dispatch_session_message
from mpvoice.ws_server import (
    DEFAULT_STT_HOTWORDS,
    CaffeinateGuard,
    VoiceBackends,
    VoiceDispatcher,
    VoiceRuntimeController,
    build_voice_socket_handler,
    localized_sanitizer,
)
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig

DEFAULT_A2A_URL = "http://127.0.0.1:2048"
DEFAULT_REALTIME_URL = "ws://127.0.0.1:8317/v1/realtime"
DEFAULT_GATEWAY_URL = "http://127.0.0.1:9223/v1/messages"

_LOOPBACK_FORBIDDEN_HEADERS = frozenset({
    "origin",
    "referer",
    "forwarded",
    "via",
    "x-real-ip",
    "tailscale-user-login",
})
_LOOPBACK_FORBIDDEN_PREFIXES = ("x-forwarded-", "sec-fetch-")


def _is_loopback_ip(remote_ip: str | None) -> bool:
    """Return True only when remote_ip parses as an IPv4/IPv6 loopback address."""
    cleaned = (remote_ip or "").strip().strip("[]").split("%", 1)[0]
    if not cleaned:
        return False
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return ip_obj.ipv4_mapped.is_loopback if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped else ip_obj.is_loopback


def _has_forbidden_loopback_header(headers: Any) -> bool:
    """Detect any presence (even empty) of proxy, browser, or Fetch-Metadata headers."""
    for name in headers.keys():
        low = str(name).lower()
        if low in _LOOPBACK_FORBIDDEN_HEADERS or low.startswith(_LOOPBACK_FORBIDDEN_PREFIXES):
            return True
    return False


class _SpeechSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = DEFAULT_A2A_URL
    tts_model: str = "gemini-3.8-flash-lite-tts"
    tts_voice: str = "Puck"
    stt_model: str = "gemini-3.5-transcribe"
    api_key: SecretRef | None = None
    tts_timeout_s: float = Field(default=20.0, gt=0, le=120)
    stt_timeout_s: float = Field(default=25.0, gt=0, le=120)


class _RealtimeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = DEFAULT_REALTIME_URL
    model: str = "gpt-realtime-mini"
    api_key: SecretRef | None = None
    api_key_format: Literal["raw", "cpa_config"] = "raw"
    idle_sleep_s: float = Field(default=90.0, gt=0)
    hourly_budget_s: float = Field(default=1200.0, ge=0)
    daily_budget_s: float = Field(default=3600.0, ge=0)
    quota_cooldown_s: float = Field(default=900.0, gt=0)
    failure_threshold: int = Field(default=2, ge=1)
    failure_cooldown_s: float = Field(default=600.0, gt=0)


class _GatewaySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = DEFAULT_GATEWAY_URL
    client_label: str = "workspace"
    brain_model: str = "general-fast"
    fast_model: str = "im-model"
    recap_model: str = "general-fast"


class VoiceSettings(BaseModel):
    """``bundle_settings.voice``: upstream endpoints, credential references, session sources, and copy."""

    model_config = ConfigDict(extra="forbid")

    speech: _SpeechSettings = Field(default_factory=_SpeechSettings)
    realtime: _RealtimeSettings = Field(default_factory=_RealtimeSettings)
    gateway: _GatewaySettings = Field(default_factory=_GatewaySettings)
    claude_dir: Path | None = None
    tmux_socket: str | None = None
    tmux_bin: str = "tmux"
    delivery: Literal["inbox", "tmux", "auto"] = "inbox"
    workspace_root: Path | None = None
    grace_s: float = Field(default=8.0, ge=0)
    approval_timeout_s: float = Field(default=110.0, gt=0)
    draft_ttl_s: float = Field(default=90.0, gt=0)
    caffeinate: bool = True
    stt_hotwords: list[str] = Field(default_factory=lambda: list(DEFAULT_STT_HOTWORDS))
    locale: Literal["en", "zh-Hans"] = "en"
    messages: dict[str, Any] = Field(default_factory=dict)
    expose_http_actions: bool = False


def _default_claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()


def build_copilot(
    drafts: VoiceHub,
    *,
    claude_dir: Path | None,
    workspace_root: Path | str,
    tmux_socket: str,
    messages: VoiceMessages | None = None,
    gateway: GatewayClient | None = None,
    fast_model: str = "im-model",
    recap_model: str = "general-fast",
    delivery: Literal["inbox", "tmux", "auto"] = "inbox",
    tmux_bin: str = "tmux",
    grace_s: float = 8.0,
    approval_timeout_s: float = 110.0,
    draft_ttl_s: float = 90.0,
) -> CopilotHub:
    """Assemble the copilot hub: snapshotter, classifier, deliverer, and localized sanitizer."""
    catalog = messages or VoiceMessages()
    sanitize = localized_sanitizer(catalog)
    call_summary = None
    if gateway is not None:
        def call_summary(prompt: str, model: str, max_tokens: int, timeout: float) -> str:
            return gateway.text(prompt, model=model, max_tokens=max_tokens, timeout=timeout)
    root = os.path.realpath(os.path.expanduser(str(workspace_root)))
    snapshotter = SessionSnapshotter(
        claude_dir=claude_dir, workspace_root=root, tmux_socket=tmux_socket, tmux_bin=tmux_bin,
        messages=catalog, call_summary=call_summary, fast_model=fast_model, recap_model=recap_model, sanitize=sanitize,
    )
    deliverer = MessageDeliverer(mode=delivery, claude_dir=claude_dir or "", tmux_socket=tmux_socket, tmux_bin=tmux_bin)

    def classify(tool_name: str, tool_input: dict[str, Any], cwd: str) -> dict[str, Any]:
        return classify_permission_request(tool_name, tool_input, cwd, workspace_root=root, messages=catalog)

    return CopilotHub(
        drafts, snapshotter, deliverer, classify, catalog, sanitize, workspace_root=root,
        grace_s=grace_s, approval_timeout_s=approval_timeout_s, draft_ttl_s=draft_ttl_s,
    )


def _message_dispatcher(snapshotter: SessionSnapshotter, delivery: Literal["inbox", "tmux", "auto"], tmux_bin: str) -> VoiceDispatcher:
    def dispatch(kind: str, target_ref: str, payload: Any) -> dict[str, Any]:
        if kind != "message":
            raise ValueError(f"{kind} drafts must be bound to a pending approval")
        return dispatch_session_message(snapshotter, target_ref, payload, delivery_mode=delivery, tmux_bin=tmux_bin)

    return dispatch


class _GenericStageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["message", "tier1_approval", "answer"]
    target_ref: str
    summary: str
    payload: Any
    ttl_seconds: float = 60.0
    approval_id: str = ""
    decision: str = ""
    deny_message: str = ""


class _GenericConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    draft_id: str
    fresh_target_ref: str


class _GenericCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    draft_id: str


def _body(handler: Any) -> dict[str, Any]:
    """Legacy lenient JSON body: anything that is not an object becomes ``{}``."""
    if not handler._body:
        return {}
    try:
        parsed = handler._json()
    except web.HTTPError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class VoiceBundle:
    """OptionalBundle mounting ``/ws/voice``, the loopback voice hook, and staged voice action routes."""

    name = "voice"

    def __init__(
        self,
        hub: VoiceHub,
        *,
        dispatcher: VoiceDispatcher | None = None,
        budget: RealtimeBudgetTracker | None = None,
        controller: VoiceRuntimeController | None = None,
        copilot: CopilotHub | None = None,
        backends: VoiceBackends | None = None,
        quota: RealtimeQuota | None = None,
        caffeinate: CaffeinateGuard | None = None,
        workspace_root: Path | str | None = None,
        expose_http_actions: bool = True,
    ) -> None:
        self._hub = hub
        self._budget = budget
        self._expose_http_actions = expose_http_actions
        if controller is None:
            if copilot is None:
                if workspace_root is None or not str(workspace_root).strip():
                    raise ValueError(
                        "VoiceBundle requires an explicit workspace_root when copilot/controller is not provided."
                    )
                copilot = build_copilot(
                    hub, claude_dir=None, workspace_root=workspace_root, tmux_socket="unconfigured",
                )
            controller = VoiceRuntimeController(
                hub, copilot, quota=quota, backends=backends, dispatcher=dispatcher, caffeinate=caffeinate,
            )
        self._controller = controller

    @classmethod
    def from_workspace_config(cls, config: WorkspaceConfig, *, credential_broker: CredentialBroker | None = None) -> VoiceBundle:
        """Build the real speech, gateway, realtime, session, and delivery stack from ``bundle_settings.voice``.

        Missing credential references disable the matching backend explicitly: realtime falls back
        to the free path with a one-time client error, and speech calls fail with a clear message.
        """
        settings = VoiceSettings.model_validate(dict(getattr(config, "bundle_settings", {}).get("voice", {})))
        broker = credential_broker or CredentialBroker()
        messages = load_voice_messages(settings.locale, settings.messages)
        gateway = GatewayClient(settings.gateway.url, client_label=settings.gateway.client_label)
        speech_key = SecretSource(broker, settings.speech.api_key)
        realtime_key = SecretSource(broker, settings.realtime.api_key, fmt=settings.realtime.api_key_format)
        speech = SpeechBackend(
            base_url=settings.speech.base_url, tts_model=settings.speech.tts_model, tts_voice=settings.speech.tts_voice,
            stt_model=settings.speech.stt_model, api_key=speech_key.get, hotword_hint=messages.stt_hotword_hint,
            missing_key_message=messages.error_speech_key_missing,
            tts_timeout_s=settings.speech.tts_timeout_s, stt_timeout_s=settings.speech.stt_timeout_s,
        )
        hub = VoiceHub(EvidenceStore())
        tmux_socket = settings.tmux_socket or getattr(config, "tmux_socket", None) or "claude"
        copilot = build_copilot(
            hub,
            claude_dir=settings.claude_dir or _default_claude_dir(),
            workspace_root=settings.workspace_root or config.docs_root,
            tmux_socket=tmux_socket,
            messages=messages,
            gateway=gateway,
            fast_model=settings.gateway.fast_model,
            recap_model=settings.gateway.recap_model,
            delivery=settings.delivery,
            tmux_bin=settings.tmux_bin,
            grace_s=settings.grace_s,
            approval_timeout_s=settings.approval_timeout_s,
            draft_ttl_s=settings.draft_ttl_s,
        )
        backends = VoiceBackends(
            synthesize=speech.synthesize,
            transcribe=speech.transcribe,
            complete=lambda body, timeout: gateway.complete(body, timeout=timeout),
            realtime_key=realtime_key.get,
            realtime_url=settings.realtime.url,
            realtime_model=settings.realtime.model,
            brain_model=settings.gateway.brain_model,
        )
        quota = RealtimeQuota(
            hourly_limit_s=settings.realtime.hourly_budget_s, daily_limit_s=settings.realtime.daily_budget_s,
            default_cooldown_s=settings.realtime.quota_cooldown_s, failure_threshold=settings.realtime.failure_threshold,
            failure_cooldown_s=settings.realtime.failure_cooldown_s,
        )
        controller = VoiceRuntimeController(
            hub, copilot, quota=quota, backends=backends,
            dispatcher=_message_dispatcher(copilot.snapshotter, settings.delivery, settings.tmux_bin),
            caffeinate=CaffeinateGuard(enabled=settings.caffeinate),
            idle_sleep_s=settings.realtime.idle_sleep_s, stt_hotwords=settings.stt_hotwords,
        )
        return cls(hub, controller=controller, expose_http_actions=settings.expose_http_actions)

    @property
    def hub(self) -> VoiceHub:
        """Return the single-use draft authority."""
        return self._hub

    @property
    def controller(self) -> VoiceRuntimeController:
        """Return the live VoiceRuntimeController coordinating ``/ws/voice`` and hooks."""
        return self._controller

    def ingest_push_bridge(self, event: dict[str, str]) -> None:
        """Ring listener for the notifications bundle: announce delivered bells to voice clients."""
        self._controller.copilot.ingest_push_bridge(event)

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Return Tornado routes subclassing context.base_handler."""
        hub = self._hub
        controller = self._controller
        copilot = controller.copilot

        def _commit_error_status(result: dict[str, Any]) -> int:
            error = result.get("error")
            if error == "draft_unavailable_or_target_mismatch":
                return 403
            if error in ("approval_unavailable", "dispatcher_unavailable", "dispatch_failed"):
                return 409
            return 400

        class _StatusHandler(context.base_handler):
            def get(self) -> None:
                quota = controller.quota.status_dict()
                self.write({
                    "allowed": quota["within_budget"],
                    "realtime_budget": quota,
                    "pending_drafts": len(hub.snapshot()["drafts"]),
                    "connected_clients": controller.client_count,
                })

        class _StateHandler(context.base_handler):
            async def get(self) -> None:
                self.set_header("Cache-Control", "no-store")
                self.write({"ok": True, **await self._run(controller.state_snapshot)})

        class _RecapHandler(context.base_handler):
            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                body = _body(self)
                target = str(body.get("session") or body.get("sid") or "").strip()
                result = await self._run(lambda: controller.build_recap(
                    target, question=str(body.get("question") or ""),
                    depth="detail" if str(body.get("depth") or "") == "detail" else "brief",
                    use_llm=body.get("use_llm", True) is not False,
                ))
                if not result.get("ok"):
                    self.set_status(404)
                self.write(result)

        class _ActionStageHandler(context.base_handler):
            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                body = _body(self)
                kind = str(body.get("kind") or "message").strip()
                client_key = str(body.get("client_key") or "default").strip() or "default"
                if kind == "message":
                    result = await self._run(lambda: copilot.stage_message(
                        str(body.get("session") or ""), str(body.get("text") or ""), client_key=client_key))
                elif kind == "tier1_approval":
                    result = copilot.stage_tier1_approval(
                        str(body.get("approval_id") or ""), str(body.get("decision") or ""),
                        deny_message=str(body.get("deny_message") or ""), client_key=client_key)
                elif kind == "ask_user_answer":
                    answers = body.get("answers") if isinstance(body.get("answers"), dict) else {}
                    result = copilot.stage_answer(str(body.get("approval_id") or ""), answers, client_key=client_key)
                else:
                    result = {"ok": False, "error": f"unsupported kind: {kind}"}
                if not result.get("ok"):
                    self.set_status(400)
                self.write(result)

        class _ActionCommitHandler(context.base_handler):
            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                body = _body(self)
                client_key = str(body.get("client_key") or "default").strip() or "default"
                result = await copilot.commit_action(str(body.get("draft_id") or "").strip(), client_key=client_key)
                if not result.get("ok"):
                    self.set_status(400)
                self.write(result)

        class _ActionCancelHandler(context.base_handler):
            def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                body = _body(self)
                client_key = str(body.get("client_key") or "default").strip() or "default"
                result = copilot.cancel_action(str(body.get("draft_id") or "").strip(), client_key=client_key)
                if not result.get("ok"):
                    self.set_status(400)
                self.write(result)

        class _DraftsHandler(context.base_handler):
            def get(self) -> None:
                self.write(hub.snapshot())

            def post(self) -> None:
                try:
                    req = _GenericStageRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if isinstance(req.ttl_seconds, bool):
                    raise web.HTTPError(400)
                try:
                    draft_id, readback = controller.stage_action(
                        req.kind, req.target_ref, req.summary, req.payload, ttl_seconds=req.ttl_seconds,
                        approval_id=req.approval_id, approval_decision=req.decision, deny_message=req.deny_message,
                    )
                except ValueError:
                    raise web.HTTPError(400) from None
                except PermissionError:
                    raise web.HTTPError(403) from None
                except RuntimeError:
                    raise web.HTTPError(409) from None
                self.set_status(201)
                self.write({"draft_id": draft_id, "readback": readback})

        class _ConfirmHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _GenericConfirmRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if not req.draft_id.strip() or not req.fresh_target_ref.strip():
                    raise web.HTTPError(400)
                result = await controller.commit_action(req.draft_id, fresh_target_ref=req.fresh_target_ref, run_offloop=self._run)
                if not result.get("ok"):
                    raise web.HTTPError(_commit_error_status(result))
                self.write({"confirmed": True, "draft_id": result["draft_id"], "kind": result["kind"], "result": result["result"]})

        class _CancelHandler(context.base_handler):
            def post(self) -> None:
                try:
                    req = _GenericCancelRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                canceled = controller.cancel_action(req.draft_id)["canceled"]
                if not canceled:
                    self.set_status(409)
                self.write({"canceled": canceled, "draft_id": req.draft_id})

        class _VoiceHookHandler(context.base_handler):
            def prepare(self) -> None:
                # Loopback-only hook gate: refuse proxied, browser, or DNS-rebinding requests before reading the body.
                if self.settings.get("serve_entrance") or not _is_loopback_ip(self.request.remote_ip):
                    raise web.HTTPError(403)
                if not is_loopback_host_header(self.request.headers.get("Host")):
                    raise web.HTTPError(403)
                if _has_forbidden_loopback_header(self.request.headers):
                    raise web.HTTPError(403)
                self._body = bytearray()
                if self.request.connection is not None:
                    self.request.connection.set_max_body_size(self._body_limit + 1024 * 1024)
                length_hdr = self.request.headers.get("Content-Length")
                if length_hdr is not None:
                    try:
                        parsed_len = int(length_hdr)
                    except ValueError:
                        raise web.HTTPError(400) from None
                    if parsed_len > self._body_limit:
                        raise web.HTTPError(413)

            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                payload = _body(self)
                result = await controller.ingest_hook(payload) if payload else {}
                self.write(result if isinstance(result, dict) else {})

        routes: list[tuple] = [
            (r"/ws/voice/?", build_voice_socket_handler(context.base_handler, controller)),
            (r"/api/voice/hook/?", _VoiceHookHandler),
            (r"/api/voice/status/?", _StatusHandler),
        ]
        if self._expose_http_actions:
            routes += [
                (r"/api/voice/state/?", _StateHandler),
                (r"/api/voice/recap/?", _RecapHandler),
                (r"/api/voice/action/stage/?", _ActionStageHandler),
                (r"/api/voice/action/commit/?", _ActionCommitHandler),
                (r"/api/voice/action/cancel/?", _ActionCancelHandler),
                (r"/api/voice/drafts/?", _DraftsHandler),
                (r"/api/voice/confirm/?", _ConfirmHandler),
                (r"/api/voice/cancel/?", _CancelHandler),
            ]
        return tuple(routes)

    def close(self) -> None:
        """Release waiting approvals fail-closed and detach live sessions on shutdown."""
        self._controller.close()
