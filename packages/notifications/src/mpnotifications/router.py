"""Scoped Web Push routing, cooldowns, explicit acknowledgements, and retirement."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Literal, TypedDict
from urllib.parse import urlsplit
from uuid import uuid4

from mpcore.attempts import CooldownLedger, _check_finite_nonneg, _check_nonempty_str
from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpcore.evidence import EvidenceStore
from mpcore.fs import _lock_path_for, file_lock, sha256_hex
from mpcore.http_guard import EgressDecision, EgressPolicy, ResolverFn, resolve_egress_url

from ._subscriptions import _read_registry, _Subscription, _write_registry


class _PushKeys(TypedDict):
    p256dh: str
    auth: str


class _BrowserSubscription(TypedDict):
    endpoint: str
    keys: _PushKeys


# The trusted adapter must pin the connection to supplied addresses, preserving
# TLS authority and certificate checks, disable redirects and proxies, enforce
# bounded timeouts, and never log secrets. Return the actual HTTP status, or a
# (status, detail) pair. Unknown rejection details are not exposed.
PushSender = Callable[[_BrowserSubscription, bytes, SecretValue, tuple[str, ...]], "int | tuple[int, str]"]

DEFAULT_EGRESS_POLICY = EgressPolicy(allowed_schemes=frozenset({"https"}))
_MAX_PARALLEL_SENDS = 8
_ACK_PARTITION = "push_ack"
_ACK_TTL_S = 86_400.0
_ACK_CAPACITY = 4096
# Only known reason codes may cross the transport boundary. Response bodies
# can echo credentials or endpoint tokens even when truncated.
_SAFE_PUSH_REASONS = frozenset({
    "BadJwtToken", "BadTtl", "BadVapidPublicKey", "BadWebPushRequest", "InvalidPushSubscription",
    "PayloadTooLarge", "TooManyRequests", "Unregistered", "VapidPkHashMismatch",
})


@dataclass(frozen=True)
class TargetDelivery:
    """A redacted result for one client; HTTP status is not an acknowledgement."""

    client_id: str
    status: Literal[
        "accepted", "ack_unavailable", "cooldown", "blocked_endpoint", "sender_unavailable",
        "credential_unavailable", "credential_error", "transport_error", "http_error",
        "retired", "stale_subscription",
    ]
    http_status: int | None = None
    detail: str = ""
    host: str = ""


@dataclass(frozen=True)
class DeliveryReceipt:
    """Dispatch outcome and, for accepted events, the ID carried in the push payload."""

    status: Literal["dispatched", "deduplicated", "no_targets", "pending", "error"]
    notification_id: str | None = None
    targets: tuple[TargetDelivery, ...] = ()
    scope: str = ""


def subscription_client_id(endpoint: str) -> str:
    """Derive the stable client ID used for browser subscriptions registered by endpoint alone."""
    return "sub-" + sha256_hex(endpoint.encode("utf-8"))[:16]


def endpoint_host(endpoint: str) -> str:
    """Return only the normalized host of an endpoint, never credentials or URL suffixes."""
    try:
        host = (urlsplit(endpoint).hostname or "").lower()
    except ValueError:
        return ""
    return host if host.isascii() and all(c.isalnum() or c in ".-:" for c in host) else ""


def _safe_rejection_detail(detail: str) -> str:
    if detail in _SAFE_PUSH_REASONS:
        return detail
    try:
        message = json.loads(detail[:200])
    except (ValueError, RecursionError):
        return ""
    reason = message.get("reason") if isinstance(message, dict) else None
    if isinstance(reason, str) and reason in _SAFE_PUSH_REASONS:
        return json.dumps({"reason": reason}, separators=(",", ":"))
    return ""


def _validate_endpoint_syntax(endpoint: str, policy: EgressPolicy = DEFAULT_EGRESS_POLICY) -> bool:
    """Validate Web Push endpoint URL structure and static policy constraints without live DNS lookup."""
    import ipaddress

    if not endpoint.isascii() or any(ch.isspace() for ch in endpoint) or "\\" in endpoint or "#" in endpoint:
        return False
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        return False
    if "%" in parsed.netloc:
        return False
    if parsed.scheme.lower() not in policy.allowed_schemes:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname or (port is not None and not 1 <= port <= 65535):
        return False
    if policy.allowed_hosts and hostname not in {h.lower() for h in policy.allowed_hosts}:
        return False
    if not policy.allow_private:
        if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
            return False
        try:
            addr = ipaddress.ip_address(hostname)
        except ValueError:
            addr = None
        if addr is not None:
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            if (
                addr.is_private
                or addr.is_loopback
                or addr.is_link_local
                or addr.is_multicast
                or addr.is_reserved
                or addr.is_unspecified
            ):
                return False
    return True


def _resolve_endpoint(
    endpoint: str, resolver: ResolverFn | None, policy: EgressPolicy = DEFAULT_EGRESS_POLICY,
) -> EgressDecision | None:
    # Web Push requires an unambiguous URL that can be sent as registered.
    if not _validate_endpoint_syntax(endpoint, policy):
        return None
    decision = resolve_egress_url(endpoint, policy=policy, resolver=resolver)
    return decision if decision.allowed and decision.resolved_ips else None


class NotificationRouter:
    """Synchronous singleton per server; callers run disk, DNS, and send work off-loop.

    Only subscriptions are durable and shared across instances. Dedup, cooldowns,
    and acknowledgement retention belong to the live router. The trusted caller
    authenticates client identity and authorizes scope membership before routing.
    Delivery requires a sender and a VAPID reference; there is no fallback transport.
    """

    def __init__(
        self,
        subs_path: Path | str,
        credential_broker: CredentialBroker,
        *,
        dedup_window_s: float = 30.0,
        target_cooldown_s: float = 5.0,
        sender: PushSender | None = None,
        resolver: ResolverFn | None = None,
        vapid_ref: SecretRef | None = None,
        retire_on_404: bool = False,
        egress_policy: EgressPolicy = DEFAULT_EGRESS_POLICY,
        max_parallel_sends: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = Path(subs_path).absolute()
        self._lock_path = _lock_path_for(self._path)
        self._broker = credential_broker
        self._dedup_window_s = _check_finite_nonneg(dedup_window_s, "dedup_window_s")
        self._target_cooldown_s = _check_finite_nonneg(target_cooldown_s, "target_cooldown_s")
        self._sender = sender
        self._resolver = resolver
        self._vapid_ref = (
            vapid_ref.model_copy(update={"require_mode_0600": True})
            if vapid_ref is not None and vapid_ref.source != "env"
            else vapid_ref
        )
        if type(retire_on_404) is not bool:
            raise ValueError("retire_on_404 must be a boolean.")
        self._retirement_codes = {410, 404} if retire_on_404 else {410}
        if not isinstance(egress_policy, EgressPolicy) or "https" not in egress_policy.allowed_schemes:
            raise ValueError("egress_policy must be an EgressPolicy allowing https.")
        self._egress_policy = egress_policy
        if type(max_parallel_sends) is not int or not 1 <= max_parallel_sends <= _MAX_PARALLEL_SENDS:
            raise ValueError(f"max_parallel_sends must be an integer in 1..{_MAX_PARALLEL_SENDS}.")
        self._max_parallel = max_parallel_sends
        self._ledger = CooldownLedger(clock=clock)
        self._admission_lock = Lock()
        self._ack_lock = Lock()
        # A reserved ACK slot holds one provisional bit until the send settles.
        self._inflight_acks: dict[str, bool] = {}
        self._acks = EvidenceStore(clock=clock, max_entries_per_partition=_ACK_CAPACITY)

    def subscribe(self, client_id: str, endpoint: str, *, scope: str, p256dh: str, auth: str) -> None:
        """Validate HTTPS egress and atomically replace this client's scoped registration."""
        self.replace_subscription(client_id, endpoint, scope=scope, p256dh=p256dh, auth=auth)

    def replace_subscription(
        self, client_id: str, endpoint: str, *, scope: str, p256dh: str, auth: str,
        previous_client_id: str | None = None,
    ) -> bool:
        """Register the new endpoint and remove a different previous client in the same transaction."""
        _check_nonempty_str(client_id, "client_id")
        _check_nonempty_str(scope, "scope")
        if not isinstance(endpoint, str) or _resolve_endpoint(endpoint, self._resolver, self._egress_policy) is None:
            raise ValueError("Push endpoint is not permitted.")
        sub = _Subscription(
            generation=uuid4().hex,
            endpoint=endpoint,
            p256dh=_check_nonempty_str(p256dh, "p256dh"),
            auth=_check_nonempty_str(auth, "auth"),
        )
        with file_lock(self._lock_path):
            registry = _read_registry(self._path)
            scoped = registry.setdefault(scope, {})
            replaced = False
            if previous_client_id and previous_client_id != client_id:
                replaced = scoped.pop(previous_client_id, None) is not None
            scoped[client_id] = sub
            _write_registry(self._path, registry)
            return replaced

    def count(self, scope: str) -> int:
        """Return the number of registered clients in one scope."""
        _check_nonempty_str(scope, "scope")
        return len(_read_registry(self._path).get(scope, {}))

    @property
    def vapid_ref(self) -> SecretRef | None:
        """Return the configured VAPID private key reference (never the key material)."""
        return self._vapid_ref

    def vapid_secret(self) -> SecretValue | None:
        """Resolve the VAPID private key through the credential broker; None when unconfigured."""
        return None if self._vapid_ref is None else self._broker.resolve(self._vapid_ref)

    def import_subscriptions(
        self,
        entries: Collection[tuple[str, str, str, str]],
        *,
        scope: str,
        resolve_dns: bool = False,
    ) -> tuple[int, int]:
        """Validate (client_id, endpoint, p256dh, auth) rows and register the valid ones in one locked write.

        Returns ``(imported, skipped)``; invalid endpoints and empty keys are skipped, never echoed.
        By default performs structural/static egress validation without live DNS so offline or
        partial-DNS startups never hang or drop subscriptions; delivery still resolves and pins DNS.
        """
        _check_nonempty_str(scope, "scope")
        accepted: dict[str, _Subscription] = {}
        skipped = 0
        for client_id, endpoint, p256dh, auth in entries:
            if not all(isinstance(v, str) and v for v in (client_id, endpoint, p256dh, auth)):
                skipped += 1
                continue
            if resolve_dns:
                ok = _resolve_endpoint(endpoint, self._resolver, self._egress_policy) is not None
            else:
                ok = _validate_endpoint_syntax(endpoint, self._egress_policy)
            if not ok:
                skipped += 1
                continue
            accepted[client_id] = _Subscription(generation=uuid4().hex, endpoint=endpoint, p256dh=p256dh, auth=auth)
        if accepted:
            with file_lock(self._lock_path):
                registry = _read_registry(self._path)
                registry.setdefault(scope, {}).update(accepted)
                _write_registry(self._path, registry)
        return len(accepted), skipped

    def unsubscribe(self, client_id: str, *, scope: str) -> bool:
        """Explicitly remove this client's scoped registration, if present."""
        _check_nonempty_str(client_id, "client_id")
        _check_nonempty_str(scope, "scope")
        return self._remove(scope, client_id)

    def dispatch(
        self,
        scope: str,
        event_key: str,
        payload: Mapping[str, object],
        *,
        client_ids: Collection[str] | None = None,
        notification_id: str | None = None,
    ) -> DeliveryReceipt:
        """Send JSON to registered clients in scope; reserve dedup before attempting delivery."""
        _check_nonempty_str(scope, "scope")
        _check_nonempty_str(event_key, "event_key")
        if isinstance(client_ids, str):
            raise ValueError("client_ids must be a collection of client IDs, not a string.")
        scoped = _read_registry(self._path).get(scope, {})
        selected = tuple((client, sub) for client, sub in scoped.items() if client_ids is None or client in client_ids)
        if not selected:
            return DeliveryReceipt("no_targets", notification_id, scope=scope)

        if not isinstance(payload, Mapping):
            raise ValueError("Push payload must be a JSON object.")
        notification_id = (
            uuid4().hex if notification_id is None else _check_nonempty_str(notification_id, "notification_id")
        )
        try:
            body = json.dumps(
                {**payload, "id": notification_id, "notification_id": notification_id, "scope": scope,
                 "event_id": event_key},
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Push payload must be a JSON object.") from None
        if not self._reserve("events", json.dumps([scope, event_key]), self._dedup_window_s):
            return DeliveryReceipt("deduplicated", scope=scope)

        if self._max_parallel > 1 and len(selected) > 1:
            with ThreadPoolExecutor(max_workers=min(len(selected), self._max_parallel)) as pool:
                futures = [pool.submit(self._deliver, scope, client, sub, notification_id, body) for client, sub in selected]
                results = tuple(future.result() for future in futures)
        else:
            results = tuple(self._deliver(scope, client, sub, notification_id, body) for client, sub in selected)
        return DeliveryReceipt("dispatched", notification_id, results, scope)

    def dispatch_all(
        self, event_key: str, payload: Mapping[str, object], *, notification_id: str | None = None,
    ) -> tuple[DeliveryReceipt, ...]:
        """Dispatch an operator service notice to every registered scope using the regular delivery pipeline."""
        return tuple(
            self.dispatch(scope, event_key, payload, notification_id=notification_id)
            for scope in _read_registry(self._path)
        )

    def ack(self, notification_id: str, client_id: str) -> bool:
        """Accept one ACK per notification and authenticated client.

        True during send is provisional: only an HTTP 2xx commits the ACK.
        """
        _check_nonempty_str(notification_id, "notification_id")
        _check_nonempty_str(client_id, "client_id")
        key = json.dumps([notification_id, client_id])
        with self._ack_lock:
            if key in self._inflight_acks:
                if self._inflight_acks[key]:
                    return False
                self._inflight_acks[key] = True
                return True
            return self._acks.claim(_ACK_PARTITION, key, True).status == "claimed"

    def _reserve(self, partition: str, key: str, ttl_s: float) -> bool:
        if not ttl_s:
            return True
        with self._admission_lock:
            status, generation = self._ledger.admit(partition, key)
            if not status.allowed:
                return False
            self._ledger.record_failure(partition, key, reason="push spacing", ttl_seconds=ttl_s, generation=generation)
            return True

    def _remove(self, scope: str, client_id: str, *, generation: str | None = None) -> bool:
        with file_lock(self._lock_path):
            registry = _read_registry(self._path)
            scoped = registry.get(scope, {})
            sub = scoped.get(client_id)
            if sub is None or (generation is not None and sub.generation != generation):
                return False
            del scoped[client_id]
            if not scoped:
                del registry[scope]
            _write_registry(self._path, registry)
            return True

    def _deliver(
        self, scope: str, client_id: str, sub: _Subscription, notification_id: str, body: bytes
    ) -> TargetDelivery:
        delivery = partial(TargetDelivery, client_id, host=endpoint_host(sub.endpoint))
        if self._sender is None:
            return delivery("sender_unavailable")
        endpoint = _resolve_endpoint(sub.endpoint, self._resolver, self._egress_policy)
        if endpoint is None:
            return delivery("blocked_endpoint")
        if self._vapid_ref is None:
            return delivery("credential_unavailable")
        try:
            private_key = self._broker.resolve(self._vapid_ref)
        except (OSError, ValueError):
            return delivery("credential_error")
        if private_key is None:
            return delivery("credential_unavailable")
        # Use the canonical authority plus the untouched path/query suffix for spacing only.
        authority_end = sub.endpoint.index("://") + 3 + len(urlsplit(sub.endpoint).netloc)
        target = json.dumps([endpoint.scheme, endpoint.hostname, endpoint.port, sub.endpoint[authority_end:]])
        if not self._reserve("targets", sha256_hex(target.encode("utf-8")), self._target_cooldown_s):
            return delivery("cooldown")

        browser_sub: _BrowserSubscription = {
            "endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}
        }
        ack_key = json.dumps([notification_id, client_id])
        with self._ack_lock:
            occupied = len(self._inflight_acks) + self._acks.snapshot_counts().get(_ACK_PARTITION, 0)
            if occupied >= _ACK_CAPACITY:
                occupied -= self._acks.prune_partition(_ACK_PARTITION)
            if occupied >= _ACK_CAPACITY:
                return delivery("ack_unavailable")
            self._inflight_acks[ack_key] = False
        accepted = recorded = False
        detail = ""
        try:
            outcome = self._sender(browser_sub, body, private_key, endpoint.resolved_ips)
            status = outcome
            if type(outcome) is tuple and len(outcome) == 2 and isinstance(outcome[1], str):
                status, detail = outcome[0], _safe_rejection_detail(outcome[1])
            accepted = type(status) is int and 200 <= status < 300
        except Exception:
            return delivery("transport_error")
        finally:
            with self._ack_lock:
                early_ack = self._inflight_acks.pop(ack_key)
                if accepted:
                    recorded = self._acks.record(
                        _ACK_PARTITION, ack_key, True, ttl_seconds=_ACK_TTL_S, evict_active=False
                    )
                    if recorded and early_ack:
                        recorded = self._acks.claim(_ACK_PARTITION, ack_key, True).status == "claimed"
        if accepted:
            return delivery("accepted" if recorded else "ack_unavailable", status)
        if type(status) is not int or not 100 <= status <= 599:
            return delivery("transport_error")
        if status in self._retirement_codes:
            retired = self._remove(scope, client_id, generation=sub.generation)
            return delivery("retired" if retired else "stale_subscription", status, detail)
        return delivery("http_error", status, detail)
