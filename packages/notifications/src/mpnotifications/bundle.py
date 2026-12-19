"""Opt-in Tornado workspace bundle exposing full /api/push/* parity routes."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import asyncio
import ssl
import sys
import threading
import time
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tornado import httputil, web

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.fs import resolve_within_root
from mpcore.http_guard import EgressPolicy, ResolverFn, check_fetch_metadata, is_loopback_host_header
from mpcore.watch import WatchEvent, WatchHub
from mpnotifications.desktop import DEFAULT_NOTIFIER, DEFAULT_PS, DesktopNotifier, PresenceFn, Runner
from mpnotifications.messages import NotificationMessages, load_notification_messages
from mpnotifications.notice import BellNoticeComposer, gateway_summarizer
from mpnotifications.router import (
    DEFAULT_EGRESS_POLICY,
    DeliveryReceipt,
    NotificationRouter,
    PushSender,
    subscription_client_id,
)
from mpnotifications.webpush import DEFAULT_TTL_SECONDS, WebPushSender, generate_vapid_key_file, load_vapid_key
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig
from mpworkspace.origins import RunnerFn, TailnetIdentity, _cached_tailnet_identity, tailnet_identity

_LOG = logging.getLogger(__name__)

DEFAULT_PUSH_SCOPE = "workspace-bell"
BELL_DEBOUNCE_S = 20.0
ASK_YIELD_S = 15.0
PRECOMPACT_TTL_S = 900.0
_MAX_BUCKETS = 256
_MAX_PRECOMPACT = 64
_BELL_BUCKET = "bell"
_ASK_BUCKET = "ask"
_COMPACT_BUCKET = "compact"
_HOOK_NOTIFY_KINDS = frozenset({"permission_prompt"})
_FORBIDDEN_HOOK_HEADERS = frozenset({
    "origin",
    "referer",
    "forwarded",
    "via",
    "x-real-ip",
    "tailscale-user-login",
})
_FORBIDDEN_HOOK_HEADER_PREFIXES = ("x-forwarded-", "sec-fetch-")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_PUSH_KEY_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}")
_PUSH_KEY_MIN_LEN = 8
_PUSH_KEY_MAX_LEN = 256
_CWD_LINE_LIMIT = 65_536
_CWD_MAX_LINES = 64
_CWD_MAX_TOTAL_CHARS = _CWD_LINE_LIMIT * _CWD_MAX_LINES
DEFAULT_SUMMARY_URL = "http://127.0.0.1:9223/v1/messages"
DEFAULT_SUMMARY_MODEL = "im-model"
FALLBACK_PUSH_SUBJECT = "mailto:workspace@example.com"
RingListener = Callable[[dict[str, str]], None]


class _SummarySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    url: str = DEFAULT_SUMMARY_URL
    model: str = DEFAULT_SUMMARY_MODEL
    client_label: str = "workspace"
    timeout_s: float = Field(default=12.0, gt=0, le=60)


class _DesktopSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    notifier_command: list[str] = Field(default_factory=lambda: list(DEFAULT_NOTIFIER), min_length=1)
    ps_command: list[str] = Field(default_factory=lambda: list(DEFAULT_PS), min_length=1)
    tmux_bin: str = "tmux"
    tmux_socket: str | None = None
    tmux_session: str = "code"


class NotificationSettings(BaseModel):
    """``bundle_settings.notifications``: Web Push key reference, transport, storage, and notice copy."""

    model_config = ConfigDict(extra="forbid")

    vapid_key: SecretRef | None = None
    subject: str | None = None
    tailscale_bin: str | None = None
    subscriptions_path: Path | None = None
    scope: str = DEFAULT_PUSH_SCOPE
    sessions_root: Path | None = None
    locale: Literal["en", "zh-Hans"] = "en"
    messages: dict[str, Any] = Field(default_factory=dict)
    summary: _SummarySettings = Field(default_factory=_SummarySettings)
    ttl_seconds: int = Field(default=DEFAULT_TTL_SECONDS, ge=0)
    urgency: Literal["very-low", "low", "normal", "high"] = "high"
    send_timeout_s: float = Field(default=10.0, gt=0, le=60)
    max_parallel_sends: int = Field(default=8, ge=1, le=8)
    retire_on_404: bool = True
    allow_private_endpoints: bool = False
    ca_bundle: Path | None = None
    auto_generate_vapid: bool = True
    legacy_dir: Path | None = None
    desktop: _DesktopSettings = Field(default_factory=_DesktopSettings)


def resolve_push_subject(
    configured: str | None,
    tailscale_bin: str | None = None,
    *,
    clock: Callable[[], float] | None = None,
    probe: Callable[[], TailnetIdentity] | None = None,
    runner: RunnerFn | None = None,
) -> str:
    """Return the VAPID ``sub``: configured URI, else ``https://<tailnet DNS name>`` via cached backoff probe, else RFC 2606 mailto."""
    if configured:
        return configured
    effective_probe = probe
    if effective_probe is None and (tailscale_bin is not None or runner is not None):
        effective_probe = lambda: tailnet_identity(tailscale_bin=tailscale_bin, runner=runner)  # noqa: E731
    identity = _cached_tailnet_identity(clock=clock or time.monotonic, probe=effective_probe)
    if not identity.dns_name:
        _LOG.warning("tailnet DNS name unavailable; VAPID subject falls back to %s.", FALLBACK_PUSH_SUBJECT)
        return FALLBACK_PUSH_SUBJECT
    return f"https://{identity.dns_name}"


def _default_sessions_root() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser() / "projects"


def push_result(receipt: DeliveryReceipt) -> dict[str, Any]:
    """Map a DeliveryReceipt to the legacy push response: ok means at least one push service accepted it."""
    if receipt.status == "no_targets":
        return {"ok": False, "sent": 0, "total": 0, "detail": "no subscriptions", "status": receipt.status}
    sent = sum(1 for target in receipt.targets if target.status == "accepted")
    out: dict[str, Any] = {
        "ok": sent > 0,
        "sent": sent,
        "total": len(receipt.targets),
        "status": receipt.status,
        "notification_id": receipt.notification_id,
        "targets": [asdict(target) for target in receipt.targets],
    }
    errors = [
        f"{target.http_status if target.http_status is not None else target.status}:{target.detail[:60]}"
        for target in receipt.targets
        if target.status != "accepted"
    ]
    if errors:
        out["errors"] = errors[:5]
    return out


def _has_forbidden_hook_header(headers: Any) -> bool:
    """Detect any presence (even empty) of proxy, browser, or Fetch-Metadata headers."""
    for name in headers.keys():
        low = str(name).lower()
        if low in _FORBIDDEN_HOOK_HEADERS or low.startswith(_FORBIDDEN_HOOK_HEADER_PREFIXES):
            return True
    return False


def _clean_hook_field(value: Any, limit: int) -> str:
    """Coerce a hook field to text, strip control characters, and bound its length."""
    if value is None:
        return ""
    return _CONTROL_CHARS.sub("", str(value)).strip()[:limit]


def _parse_bell_body(body: bytes, headers: Any) -> dict[str, Any]:
    """Parse a bell hook body as form-urlencoded (tmux curl --data-urlencode) or JSON; never raise."""
    content_type = str(headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
    if content_type == "application/x-www-form-urlencoded":
        fields: dict[str, list[bytes]] = {}
        try:
            httputil.parse_body_arguments(content_type, body, fields, {}, headers)
        except httputil.HTTPInputError:
            return {}
        return {
            key: values[-1].decode("utf-8", errors="replace")
            for key in ("w", "p", "s")
            if (values := fields.get(key))
        }
    try:
        parsed = json.loads(body)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _valid_push_key(value: Any) -> bool:
    """Return True for bounded, non-whitespace base64url Web Push key material."""
    return (
        isinstance(value, str)
        and _PUSH_KEY_MIN_LEN <= len(value) <= _PUSH_KEY_MAX_LEN
        and _PUSH_KEY_RE.fullmatch(value) is not None
    )


def _validate_loopback_headers(handler: Any) -> None:
    if handler.settings.get("serve_entrance"):
        raise web.HTTPError(403)
    peer = (handler.request.remote_ip or "").strip().strip("[]").split("%", 1)[0]
    try:
        parsed_ip = ipaddress.ip_address(peer)
    except ValueError:
        raise web.HTTPError(403) from None
    loopback_ok = (
        parsed_ip.ipv4_mapped.is_loopback
        if isinstance(parsed_ip, ipaddress.IPv6Address) and parsed_ip.ipv4_mapped is not None
        else parsed_ip.is_loopback
    )
    if not loopback_ok:
        raise web.HTTPError(403)
    if not is_loopback_host_header(handler.request.headers.get("Host")):
        raise web.HTTPError(403)
    if _has_forbidden_hook_header(handler.request.headers):
        raise web.HTTPError(403)


def _prepare_loopback_hook(handler: Any) -> None:
    _validate_loopback_headers(handler)
    verdict = check_fetch_metadata(
        handler.request.method,
        handler.request.headers,
        is_navigation=False,
        allow_missing_non_browser=True,
        policy=handler.settings["workspace_ingress"],
    )
    if not verdict.allowed:
        raise web.HTTPError(verdict.status_code)
    handler._body = bytearray()
    if handler.request.connection is not None:
        handler.request.connection.set_max_body_size(handler._body_limit + 1024 * 1024)
    clen = handler.request.headers.get("Content-Length")
    if clen is not None and (not clen.strip().isdigit() or int(clen) > handler._body_limit):
        raise web.HTTPError(400 if not clen.strip().isdigit() else 413)


def validate_hook_transcript_path(raw_path: Any, sessions_root: Path | None) -> Path | None:
    """Validate an optional hook transcript_path strictly inside sessions_root ending with .jsonl."""
    if sessions_root is None or not isinstance(raw_path, str) or not raw_path.strip():
        return None
    if "\x00" in raw_path:
        return None
    try:
        root_real = Path(os.path.realpath(sessions_root))
        candidate_input = Path(raw_path)
        if candidate_input.is_absolute():
            candidate_real = Path(os.path.realpath(candidate_input))
            rel = candidate_real.relative_to(root_real)
            resolved = resolve_within_root(root_real, rel.as_posix())
        else:
            resolved = resolve_within_root(root_real, raw_path)
    except ValueError:
        return None
    if not resolved.name.endswith(".jsonl") or not resolved.is_file():
        return None
    return resolved


def _read_first_cwd(transcript: Path | None, fallback: str) -> str:
    if transcript is None:
        return fallback
    consumed = 0
    try:
        with transcript.open("r", encoding="utf-8", errors="replace") as handle:
            for _ in range(_CWD_MAX_LINES):
                line = handle.readline(_CWD_LINE_LIMIT)
                if not line:
                    break
                consumed += len(line)
                if not line.endswith("\n") and len(line) >= _CWD_LINE_LIMIT:
                    # Oversized line: discard the rest in bounded chunks without parsing partial JSON.
                    while consumed < _CWD_MAX_TOTAL_CHARS:
                        rest = handle.readline(_CWD_LINE_LIMIT)
                        consumed += len(rest)
                        if not rest or rest.endswith("\n"):
                            break
                    if consumed >= _CWD_MAX_TOTAL_CHARS:
                        break
                    continue
                if consumed > _CWD_MAX_TOTAL_CHARS:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and isinstance(entry.get("cwd"), str):
                    cleaned = _clean_hook_field(entry["cwd"], 300)
                    if cleaned:
                        return cleaned
    except OSError:
        return fallback
    return fallback


class _SubscribeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    client_id: str
    endpoint: str
    scope: str
    p256dh: str
    auth: str


class _UnsubscribeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    client_id: str
    scope: str


class _SubKeys(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    p256dh: str = ""
    auth: str = ""


class _SubPayload(BaseModel):
    """Browser ``PushSubscription.toJSON()`` shape."""

    model_config = ConfigDict(extra="ignore", strict=True, populate_by_name=True)

    endpoint: str
    expiration_time: float | None = Field(default=None, alias="expirationTime")
    keys: _SubKeys | None = None


class _ParitySubRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sub: _SubPayload
    remove: bool = False
    scope: str = DEFAULT_PUSH_SCOPE
    client_id: str | None = None


class _AckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    notification_id: str
    client_id: str


class _LegacyAckRequest(BaseModel):
    """Service worker receipt: the payload ``id`` plus whether showNotification succeeded."""

    model_config = ConfigDict(extra="forbid")

    id: str | int | None = None
    shown: bool = True
    err: str | None = None


class _DispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope: str
    event_key: str
    payload: dict[str, Any]
    client_ids: list[str] | None = None


class _TestPushRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope: str | None = None
    title: str | None = None
    body: str | None = None
    mode: Literal["push", "live", "all"] = "push"


class _PushHookState:
    """In-memory debounce, permission-prompt yield, and PreCompact trigger correlation."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last_bell: dict[tuple[str, str], float] = {}
        self._precompact: dict[str, tuple[float, str]] = {}
        self._seq = 0

    def next_event_key(self, prefix: str, bucket_key: str) -> str:
        with self._lock:
            self._seq += 1
            return f"{prefix}:{bucket_key}:{self._seq}"

    def should_yield_bell_to_ask(self, base_key: str) -> bool:
        now = self._clock()
        with self._lock:
            last_ask = self._last_bell.get((base_key, _ASK_BUCKET))
            return last_ask is not None and (now - last_ask) < ASK_YIELD_S

    def check_and_mark_debounce(self, base_key: str, bucket: str = _BELL_BUCKET) -> bool:
        """Return True when (base_key, bucket) fired within BELL_DEBOUNCE_S; otherwise record now."""
        bucket_key = (base_key, bucket or _BELL_BUCKET)
        now = self._clock()
        with self._lock:
            prev = self._last_bell.get(bucket_key)
            if prev is not None and (now - prev) < BELL_DEBOUNCE_S:
                return True
            if len(self._last_bell) >= _MAX_BUCKETS:
                cutoff = now - BELL_DEBOUNCE_S
                for key in [k for k, ts in self._last_bell.items() if ts <= cutoff]:
                    del self._last_bell[key]
                if len(self._last_bell) >= _MAX_BUCKETS:
                    oldest = min(self._last_bell, key=lambda k: self._last_bell[k])
                    del self._last_bell[oldest]
            self._last_bell[bucket_key] = now
            return False

    def note_precompact(self, transcript_key: str, trigger: str) -> None:
        now = self._clock()
        with self._lock:
            for key in [k for k, (ts, _) in self._precompact.items() if (now - ts) > PRECOMPACT_TTL_S]:
                del self._precompact[key]
            if len(self._precompact) >= _MAX_PRECOMPACT:
                oldest = min(self._precompact, key=lambda k: self._precompact[k][0])
                del self._precompact[oldest]
            self._precompact[transcript_key] = (now, trigger)

    def is_auto_precompact(self, transcript_key: str) -> bool:
        now = self._clock()
        with self._lock:
            rec = self._precompact.get(transcript_key)
            if rec is None or (now - rec[0]) > PRECOMPACT_TTL_S:
                return False
            return rec[1] == "auto"


class NotificationsBundle:
    """OptionalBundle mounting NotificationRouter and full /api/push/{key,sub,test,ack,bell,notify} parity."""

    name = "notifications"

    def __init__(
        self,
        router: NotificationRouter,
        *,
        vapid_public_key: str | None = None,
        sessions_root: Path | None = None,
        default_scope: str = DEFAULT_PUSH_SCOPE,
        composer: BellNoticeComposer | None = None,
        desktop: DesktopNotifier | None = None,
        auto_generate_vapid: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._router = router
        self._desktop = desktop
        self._desktop_tasks: set[asyncio.Future[Any]] = set()
        self._service_tasks: set[asyncio.Task[None]] = set()
        self._vapid_public_key = vapid_public_key.strip() if isinstance(vapid_public_key, str) and vapid_public_key.strip() else None
        self._auto_generate_vapid = auto_generate_vapid
        self._sessions_root = sessions_root
        self._default_scope = default_scope
        self._composer = composer or BellNoticeComposer(sessions_root, NotificationMessages(), clock=clock)
        self._hook_state = _PushHookState(clock=clock)
        self._ring_listeners: list[RingListener] = []
        self._watch_hub = WatchHub(
            replay_capacity=32,
            queue_capacity=32,
            on_overflow="drop_oldest",
            snapshot_fn=lambda: {"kind": "watch_sync"},
        )
        self._live_lock = threading.Lock()
        self._live_subs: dict[int, tuple[str, Any]] = {}

    @classmethod
    def from_workspace_config(
        cls,
        config: WorkspaceConfig,
        *,
        subs_path: Path | None = None,
        credential_broker: CredentialBroker | None = None,
        sender: PushSender | None = None,
        resolver: ResolverFn | None = None,
        vapid_ref: SecretRef | None = None,
        vapid_public_key: str | None = None,
        sessions_root: Path | None = None,
        legacy_dir: Path | None = None,
        desktop_runner: Runner | None = None,
        terminal_presence: PresenceFn | None = None,
        clock: Callable[[], float] = time.time,
    ) -> NotificationsBundle:
        """Build the real router, Web Push sender, and notice composer from ``bundle_settings.notifications``.

        Without a VAPID key reference delivery is disabled explicitly (``credential_unavailable``)
        and ``/api/push/key`` answers 503. When a ``plain_file`` VAPID key reference is configured
        and absent on disk, migrates a legacy ``vapid.pem`` if present or generates a new 0600 P-256
        key on greenfield installs (unless ``auto_generate_vapid`` is False).
        """
        settings = NotificationSettings.model_validate(dict(getattr(config, "bundle_settings", {}).get("notifications", {})))
        broker = credential_broker if credential_broker is not None else CredentialBroker()
        key_ref = vapid_ref if vapid_ref is not None else settings.vapid_key

        if key_ref is not None and key_ref.source == "plain_file":
            vapid_target = Path(key_ref.location).expanduser()
            if settings.auto_generate_vapid and not vapid_target.exists() and not vapid_target.is_symlink():
                try:
                    generate_vapid_key_file(vapid_target)
                except (OSError, FileExistsError) as exc:
                    _LOG.warning("Could not auto-generate VAPID key at %s: %s", vapid_target, exc)

        if sender is None and key_ref is not None:
            verify: Any = ssl.create_default_context(cafile=str(settings.ca_bundle)) if settings.ca_bundle else True
            subject_source: str | Callable[[], str] = (
                settings.subject
                if settings.subject
                else (lambda ts_bin=settings.tailscale_bin: resolve_push_subject(None, ts_bin))
            )
            sender = WebPushSender(
                subject=subject_source,
                ttl_seconds=settings.ttl_seconds,
                urgency=settings.urgency,
                timeout_s=settings.send_timeout_s,
                verify=verify,
            )
        policy = (
            EgressPolicy(allow_private=True, allowed_schemes=frozenset({"https"}))
            if settings.allow_private_endpoints else DEFAULT_EGRESS_POLICY
        )
        resolved_subs = subs_path or settings.subscriptions_path or config.state_dir / "push-subscriptions.json"
        router = NotificationRouter(
            resolved_subs,
            broker,
            dedup_window_s=0.0,
            target_cooldown_s=0.0,
            sender=sender,
            resolver=resolver,
            vapid_ref=key_ref,
            retire_on_404=settings.retire_on_404,
            egress_policy=policy,
            max_parallel_sends=settings.max_parallel_sends,
        )
        roots = sessions_root or settings.sessions_root or getattr(config, "sessions_root", None) or _default_sessions_root()
        messages = load_notification_messages(settings.locale, settings.messages)
        summarize = (
            gateway_summarizer(
                settings.summary.url, settings.summary.model,
                client_label=settings.summary.client_label, timeout_s=settings.summary.timeout_s,
            )
            if settings.summary.enabled else None
        )
        desktop = DesktopNotifier(
            enabled=settings.desktop.enabled and sys.platform == "darwin",
            tmux_socket=settings.desktop.tmux_socket or getattr(config, "tmux_socket", None) or "claude",
            tmux_session=settings.desktop.tmux_session,
            tmux_bin=settings.desktop.tmux_bin,
            ps_command=settings.desktop.ps_command,
            notifier_command=settings.desktop.notifier_command,
            terminal_presence=terminal_presence,
            runner=desktop_runner,
        )
        return cls(
            router,
            vapid_public_key=vapid_public_key,
            sessions_root=roots,
            default_scope=settings.scope,
            composer=BellNoticeComposer(roots, messages, summarize, clock=clock),
            desktop=desktop,
            auto_generate_vapid=settings.auto_generate_vapid,
            clock=clock,
        )

    @property
    def router(self) -> NotificationRouter:
        """Return the underlying NotificationRouter instance."""
        return self._router

    @property
    def vapid_public_key(self) -> str | None:
        """Return the explicitly injected public VAPID key, if any (never the private key)."""
        return self._vapid_public_key

    @property
    def desktop(self) -> DesktopNotifier | None:
        """Return the desktop banner notifier, or None when the leg is not configured."""
        return self._desktop

    def set_terminal_presence(self, presence: PresenceFn) -> None:
        """Wire the live terminal WebSocket entrances ('local'/'serve') used to place web-terminal banners."""
        if self._desktop is None:
            raise RuntimeError("The desktop banner leg is not configured for this bundle.")
        self._desktop.set_terminal_presence(presence)

    def _spawn_desktop(self, title: str, body: str) -> None:
        if self._desktop is None or not self._desktop.enabled:
            return
        future = asyncio.get_running_loop().run_in_executor(None, self._desktop.dispatch, title, body)
        self._desktop_tasks.add(future)
        future.add_done_callback(self._desktop_tasks.discard)

    def service_alert(self, *, key: str, title: str, body: str, severity: str) -> None:
        """Publish a service notice on the workspace loop, independently of session rings."""
        loop = asyncio.get_running_loop()
        event_key = f"svc:{uuid4().hex}"
        payload = {"title": title, "body": body, "tag": f"svc:{key}", "source": "service",
                   "key": key, "severity": severity}
        self._publish_notice({**payload, "id": event_key})
        task = loop.create_task(self._dispatch_service_alert(event_key, payload))
        self._service_tasks.add(task)
        task.add_done_callback(self._service_tasks.discard)

    async def _dispatch_service_alert(self, event_key: str, payload: Mapping[str, str]) -> None:
        try:
            await asyncio.to_thread(self._router.dispatch_all, event_key, payload)
        except Exception:
            _LOG.exception("Service alert Web Push failed.")

    def _publish_notice(self, payload: Mapping[str, str]) -> None:
        self.publish_live_event(payload)
        # Skip the local desktop leg when an attached local web client can already show the banner.
        if self.live_subscriber_count("local") == 0:
            self._spawn_desktop(payload["title"], payload["body"])

    def add_ring_listener(self, listener: RingListener) -> None:
        """Register a callback receiving {source, title, body, proj, win, sid} after each delivered bell."""
        self._ring_listeners.append(listener)

    def live_subscriber_count(self, entrance: str | None = None) -> int:
        """Return the count of active SSE live-notification clients, optionally filtered by entrance."""
        with self._live_lock:
            if entrance is None:
                return len(self._live_subs)
            return sum(1 for item_entrance, _ in self._live_subs.values() if item_entrance == entrance)

    def publish_live_event(self, payload: Mapping[str, Any]) -> WatchEvent:
        """Broadcast one notification payload to connected ``/api/push/events`` SSE clients."""
        return self._watch_hub.publish("message", {"type": "notification", **dict(payload)})

    def _register_live_sub(self, entrance: str, sub: Any) -> int:
        token = id(sub)
        with self._live_lock:
            self._live_subs[token] = (entrance, sub)
        return token

    def _unregister_live_sub(self, token: int) -> None:
        with self._live_lock:
            self._live_subs.pop(token, None)

    def public_key(self) -> str:
        """Return the application server key, deriving it from the VAPID private key reference when not injected."""
        if self._vapid_public_key is not None:
            return self._vapid_public_key
        try:
            secret = self._router.vapid_secret()
        except (OSError, ValueError) as exc:
            raise LookupError(f"VAPID key reference is unusable: {exc}") from None
        if secret is None:
            ref = self._router.vapid_ref
            if self._auto_generate_vapid and ref is not None and ref.source == "plain_file":
                target = Path(ref.location).expanduser()
                if not target.exists() and not target.is_symlink():
                    try:
                        return generate_vapid_key_file(target)
                    except FileExistsError:
                        secret = self._router.vapid_secret()
                    except OSError as exc:
                        raise LookupError(f"VAPID key could not be created: {exc}") from None
        if secret is None:
            raise LookupError("VAPID key is not configured.")
        try:
            return load_vapid_key(secret).public_key_b64
        except ValueError as exc:
            raise LookupError(str(exc)) from None

    def _notify_listeners(self, event: dict[str, str]) -> None:
        for listener in list(self._ring_listeners):
            try:
                listener(event)
            except Exception:
                _LOG.exception("Push ring listener failed.")

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Return authenticated Tornado routes subclassing context.base_handler."""
        bundle = self
        router = self._router
        sessions_root = self._sessions_root if self._sessions_root is not None else context.config.state_dir / "sessions"
        default_scope = self._default_scope
        hook_state = self._hook_state
        composer = self._composer

        async def _dispatch_ring(
            handler: Any,
            *,
            proj: str,
            win: str,
            sid: str,
            bucket: str,
            source: str,
            transcript: Path | None = None,
            state: str | None = None,
        ) -> dict[str, Any]:
            base_key = _clean_hook_field(proj or win or "-", 300) or "-"
            if bucket == _BELL_BUCKET and hook_state.should_yield_bell_to_ask(base_key):
                _LOG.info("Bell yields to the permission prompt pushed for %r.", base_key)
                return {"ok": True, "skipped": "same-event", "key": base_key}
            if hook_state.check_and_mark_debounce(base_key, bucket):
                _LOG.info("Bell debounced for %r bucket %s.", base_key, bucket)
                return {"ok": True, "skipped": "debounced", "key": base_key, "bucket": bucket}
            title, body, tag = await handler._run(composer.compose, proj, win, transcript, state, sid)
            payload = {"title": title, "body": body, "tag": tag, "source": source, "proj": proj, "win": win, "sid": sid}
            event_key = hook_state.next_event_key(bucket, base_key)
            receipt = await handler._run(lambda: router.dispatch(default_scope, event_key, payload))
            result = push_result(receipt)
            _LOG.info(
                "Push tag=%s -> %s", tag,
                " ".join(f"{t.http_status or t.status}@{t.client_id}" for t in receipt.targets) or "no subscriptions",
            )
            bundle._publish_notice({**payload, "id": receipt.notification_id or event_key})
            bundle._notify_listeners({"source": source, "title": title, "body": body, "proj": proj, "win": win, "sid": sid})
            return result

        class _SubscribeHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _SubscribeRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if not _valid_push_key(req.p256dh) or not _valid_push_key(req.auth):
                    raise web.HTTPError(400)
                await self._run(
                    lambda: router.subscribe(
                        req.client_id,
                        req.endpoint,
                        scope=req.scope,
                        p256dh=req.p256dh,
                        auth=req.auth,
                    )
                )
                self.set_status(201)
                self.write({"subscribed": True, "client_id": req.client_id, "scope": req.scope})

        class _UnsubscribeHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _UnsubscribeRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                removed = await self._run(lambda: router.unsubscribe(req.client_id, scope=req.scope))
                self.write({"removed": removed, "client_id": req.client_id, "scope": req.scope})

        class _AckHandler(context.base_handler):
            async def post(self) -> None:
                raw = self._json() if self._body else {}
                if isinstance(raw, dict) and "notification_id" in raw:
                    try:
                        req = _AckRequest.model_validate(raw)
                    except ValidationError:
                        raise web.HTTPError(400) from None
                    accepted = await self._run(lambda: router.ack(req.notification_id, req.client_id))
                    self.write({"acked": accepted, "notification_id": req.notification_id, "client_id": req.client_id})
                    return
                try:
                    legacy = _LegacyAckRequest.model_validate(raw if isinstance(raw, dict) else {})
                except ValidationError:
                    legacy = _LegacyAckRequest()
                _LOG.info(
                    "Push receipt id=%s %s%s", str(legacy.id or "-")[:40], "shown" if legacy.shown else "NOT shown",
                    f" {legacy.err[:80]}" if legacy.err else "",
                )
                self.set_header("Cache-Control", "no-store")
                self.write({"ok": True})

        class _DispatchHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _DispatchRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                receipt = await self._run(
                    lambda: router.dispatch(
                        req.scope,
                        req.event_key,
                        req.payload,
                        client_ids=req.client_ids,
                    )
                )
                self.write({
                    "status": receipt.status,
                    "notification_id": receipt.notification_id,
                    "targets": [asdict(target) for target in receipt.targets],
                })

        class _KeyHandler(context.base_handler):
            async def get(self) -> None:
                self.set_header("Cache-Control", "no-store")
                try:
                    key = await self._run(bundle.public_key)
                except LookupError as exc:
                    self.set_status(503)
                    self.write({"error": str(exc)})
                    return
                self.write({"key": key})

        class _ParitySubHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _ParitySubRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                endpoint = req.sub.endpoint.strip()
                if not endpoint:
                    raise web.HTTPError(400)
                client_id = req.client_id.strip() if isinstance(req.client_id, str) and req.client_id.strip() else subscription_client_id(endpoint)
                self.set_header("Cache-Control", "no-store")
                if req.remove:
                    removed = await self._run(lambda: router.unsubscribe(client_id, scope=req.scope))
                    count = await self._run(router.count, req.scope)
                    _LOG.info("Push subscription removed %s; %d remain.", client_id, count)
                    self.write({"ok": True, "count": count, "removed": removed, "client_id": client_id, "scope": req.scope})
                    return
                if (
                    req.sub.keys is None
                    or not _valid_push_key(req.sub.keys.p256dh)
                    or not _valid_push_key(req.sub.keys.auth)
                ):
                    raise web.HTTPError(400)
                await self._run(
                    lambda: router.subscribe(
                        client_id,
                        endpoint,
                        scope=req.scope,
                        p256dh=req.sub.keys.p256dh,
                        auth=req.sub.keys.auth,
                    )
                )
                count = await self._run(router.count, req.scope)
                _LOG.info("Push subscription registered %s; %d total.", client_id, count)
                self.write({"ok": True, "count": count, "subscribed": True, "client_id": client_id, "scope": req.scope})

        class _TestHandler(context.base_handler):
            async def post(self) -> None:
                raw_payload = self._json() if self._body else {}
                try:
                    req = _TestPushRequest.model_validate(raw_payload)
                except ValidationError:
                    raise web.HTTPError(400) from None
                scope = req.scope or default_scope
                messages = composer.messages
                title = req.title or messages.test_title
                body = req.body or messages.test_body
                self.set_header("Cache-Control", "no-store")
                if req.mode == "live":
                    notification_id = uuid4().hex
                    live_sent = bundle.live_subscriber_count()
                    if live_sent > 0:
                        bundle.publish_live_event({
                            "id": notification_id,
                            "title": title,
                            "body": body,
                            "tag": "workspace-test",
                            "source": "test",
                        })
                        self.write({
                            "ok": True,
                            "sent": live_sent,
                            "total": live_sent,
                            "status": "dispatched",
                            "mode": "live",
                            "notification_id": notification_id,
                        })
                    else:
                        self.write({
                            "ok": False,
                            "sent": 0,
                            "total": 0,
                            "status": "no_targets",
                            "mode": "live",
                            "detail": "no live listeners",
                        })
                    return
                event_key = hook_state.next_event_key("test", scope)
                payload = {"title": title, "body": body}
                receipt = await self._run(lambda: router.dispatch(scope, event_key, payload))
                out = push_result(receipt)
                if req.mode == "all":
                    live_sent = bundle.live_subscriber_count()
                    notification_id = receipt.notification_id or uuid4().hex
                    if live_sent > 0:
                        bundle.publish_live_event({
                            "id": notification_id,
                            "title": title,
                            "body": body,
                            "tag": "workspace-test",
                            "source": "test",
                        })
                    out = {
                        **out,
                        "mode": "all",
                        "live_sent": live_sent,
                        "sent": int(out.get("sent", 0)) + live_sent,
                        "total": int(out.get("total", 0)) + live_sent,
                        "ok": bool(out.get("ok")) or live_sent > 0,
                    }
                    if live_sent > 0 and out.get("status") == "no_targets":
                        out["status"] = "dispatched"
                        out["notification_id"] = notification_id
                        out.pop("detail", None)
                self.write(out)

        class _EventsHandler(context.base_handler):
            _subscription = None

            async def get(self) -> None:
                raw_id = self.request.headers.get("Last-Event-ID")
                cursor = raw_id if raw_id is not None else self.get_query_argument("after", None)
                try:
                    after = int(cursor) if cursor is not None else None
                except ValueError:
                    raise web.HTTPError(400) from None
                if after is not None and after < 0:
                    raise web.HTTPError(400)
                try:
                    sub = bundle._watch_hub.subscribe(after_seq=after)
                except RuntimeError:
                    raise web.HTTPError(503) from None
                entrance = "serve" if self.settings.get("serve_entrance") else "local"
                token = bundle._register_live_sub(entrance, sub)
                self.set_header("Cache-Control", "no-cache")
                try:
                    await self._stream_watch(sub)
                finally:
                    bundle._unregister_live_sub(token)

            def on_connection_close(self) -> None:
                if self._subscription is not None:
                    self._subscription.close()
                super().on_connection_close()

        class _BellHandler(context.base_handler):
            def prepare(self) -> None:
                _prepare_loopback_hook(self)

            async def post(self) -> None:
                # The loopback gate already ran in prepare(); accept the tmux alert-bell curl form body or JSON.
                raw = _parse_bell_body(bytes(self._body), self.request.headers) if self._body else {}
                win = _clean_hook_field(self.get_query_argument("w", None) or raw.get("w"), 40)
                proj = _clean_hook_field(self.get_query_argument("p", None) or raw.get("p"), 300)
                sid = _clean_hook_field(self.get_query_argument("s", None) or raw.get("s"), 64)
                _LOG.info("Bell (tmux): proj=%s win=%s sid=%s", proj or "-", win or "-", sid or "-")
                self.set_header("Cache-Control", "no-store")
                self.write(await _dispatch_ring(self, proj=proj, win=win, sid=sid, bucket=_BELL_BUCKET, source="bell"))

        class _NotifyHandler(context.base_handler):
            def prepare(self) -> None:
                _prepare_loopback_hook(self)

            async def post(self) -> None:
                try:
                    hook = self._json() if self._body else {}
                except web.HTTPError:
                    raise web.HTTPError(400) from None
                if not isinstance(hook, dict):
                    raise web.HTTPError(400)

                event = str(hook.get("hook_event_name") or "")[:40]
                raw_transcript = hook.get("transcript_path")
                if raw_transcript is not None and raw_transcript != "":
                    validated_transcript = await self._run(validate_hook_transcript_path, raw_transcript, sessions_root)
                    if validated_transcript is None:
                        raise web.HTTPError(403)
                else:
                    validated_transcript = None

                if event == "SessionStart":
                    source = str(hook.get("source") or "")[:20]
                    if source != "compact":
                        self.write({"ok": True, "skipped": "source", "source": source})
                        return
                elif event != "PreCompact":
                    kind = str(hook.get("notification_type") or "")[:40]
                    if kind not in _HOOK_NOTIFY_KINDS:
                        _LOG.info("Hook notification not pushed: type=%s is not in %s.", kind or "(empty)", sorted(_HOOK_NOTIFY_KINDS))
                        self.write({"ok": True, "skipped": "kind", "kind": kind})
                        return

                fallback_proj = _clean_hook_field(hook.get("cwd"), 300)
                proj = _clean_hook_field(await self._run(_read_first_cwd, validated_transcript, fallback_proj), 300)
                transcript_key = str(validated_transcript) if validated_transcript is not None else ""

                if event == "PreCompact":
                    trigger = str(hook.get("trigger") or "")[:16]
                    if transcript_key:
                        hook_state.note_precompact(transcript_key, trigger)
                    self.write({"ok": True, "noted": trigger})
                    return

                if event == "SessionStart":
                    if transcript_key and hook_state.is_auto_precompact(transcript_key):
                        self.write({"ok": True, "skipped": "auto-compact"})
                        return
                    session_title = _clean_hook_field(hook.get("session_title"), 40)
                    self.write(await _dispatch_ring(
                        self, proj=proj, win=session_title, sid="", bucket=_COMPACT_BUCKET, source="compact",
                        transcript=validated_transcript, state=composer.messages.state_compacted,
                    ))
                    return

                self.write(await _dispatch_ring(
                    self, proj=proj, win="", sid="", bucket=_ASK_BUCKET, source="permission_prompt",
                    transcript=validated_transcript,
                ))

        return (
            (r"/api/push/subscribe/?", _SubscribeHandler),
            (r"/api/push/unsubscribe/?", _UnsubscribeHandler),
            (r"/api/push/ack/?", _AckHandler),
            (r"/api/push/dispatch/?", _DispatchHandler),
            (r"/api/push/key/?", _KeyHandler),
            (r"/api/push/sub/?", _ParitySubHandler),
            (r"/api/push/test/?", _TestHandler),
            (r"/api/push/events/?", _EventsHandler),
            (r"/api/push/bell/?", _BellHandler),
            (r"/api/push/notify/?", _NotifyHandler),
        )

    def close(self) -> None:
        """Release NotificationsBundle resources cleanly on shutdown."""
        with self._live_lock:
            subs = [sub for _, sub in self._live_subs.values()]
            self._live_subs.clear()
        for sub in subs:
            try:
                sub.close()
            except Exception:
                continue
        return None
