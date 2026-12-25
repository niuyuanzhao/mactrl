"""Project read-only bridge and gateway admin observations into alert conditions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import hmac
import logging
import math
from pathlib import Path
import secrets
import time
from typing import Any

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.fs import _lock_path_for, file_lock, load_json_object, write_file_locked
from mpcore.resource import ResourceError
from mpworkspace.control_panel.alerts import AlertCenter, AlertCondition, AlertPoll, AlertSink, PanelAction, Severity
from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok
from mpworkspace.control_panel.gateway import _breakers
from mpworkspace.control_panel.policy_io import RoutesFile
from mpworkspace.control_panel.upstream import AdminClient
from mpworkspace.control_panel.validators import gateway_candidate_key
from mpworkspace.control_panel.web_bridges import WebBridges

_LOG = logging.getLogger(__name__)
_LOCK_PREFIX = "gateway:channel:"
_ROUTE_PREFIX = "gateway:route:"
_CHAIN_PREFIX = "gateway:chain:"
_GATEWAY_REACHABILITY = "gateway:unreachable"
_MEMORY_FAILING, _MEMORY_BLOCKED = _MEMORY_SCOPES = ("memory:copy-failing", "memory:copy-blocked")
_MEMORY_COPY_FAILURES = 3
# A single provider cooldown commonly lasts a few minutes; only a candidate out that long counts as leaving the chain.
_CHAIN_DWELL_S = 600.0
# A lapsed cooldown is not a recovery: a candidate with this many failures since its last success stays degraded.
_UNPROVEN_FAILURES = 2


def _condition(key: str, source: str, severity: Severity, tab: str, message: str, *, policy: dict | None = None,
               recovery: bool = False, **fields: str) -> AlertCondition:
    notice = {}
    if recovery:
        notice = {"recovery_title": MSG.message(f"alerts.{message}.recovery_title", **fields),
                  "recovery_detail": MSG.message(f"alerts.{message}.recovery_detail", **fields)}
    return AlertCondition(id=key, source=source, severity=severity,
                          title=MSG.message(f"alerts.{message}.title", **fields),
                          detail=MSG.message(f"alerts.{message}.detail", **fields),
                          action=PanelAction(tab=tab, label=MSG.message(f"alerts.{message}.action")),
                          **(policy or {}), **notice)


def _load_account_key(path: Path, broker: CredentialBroker) -> bytes:
    ref = SecretRef(name="service-alert-account-key", source="plain_file", location=str(path), require_mode_0600=True)
    with file_lock(_lock_path_for(path)):
        existing = broker.resolve(ref)
        if existing is None:
            text = secrets.token_hex(32)
            write_file_locked(path, text.encode("ascii"), file_mode=0o600, already_locked=True,
                              mode="create_exclusive")
        else:
            text = existing.reveal()
        key = bytes.fromhex(text)
        if len(key) != 32:
            raise ValueError("Invalid service alert account key.")
        return key


def _bridge_poll(rows: list[dict[str, Any]], account_key: bytes | None) -> AlertPoll:
    conditions, observed, unobserved = [], [], []
    for row in rows:
        name, label = row["id"], row["label"]
        scope = f"web-bridge:{name}:"
        observed.append(scope + "unreachable")
        if not row["reachable"]:
            conditions.append(_condition(scope + "unreachable", "web-bridge", "warning", name,
                                         "bridge_unreachable", bridge=label, error=row["error"]))
        if not row["reachable"] or account_key is None:
            unobserved.append(scope + "account:")
            continue
        observed.append(scope + "account:")
        for account in row["accounts"]:
            if account["needs_login"]:
                # Upstream account IDs can be derived from email; no raw ID or label enters an alert.
                digest = hmac.digest(account_key, f"{name}\0{account['id']}".encode(), "sha256").hex()[:32]
                conditions.append(_condition(f"{scope}account:{digest}:needs_login", "web-bridge", "critical",
                                             name, "needs_login", policy={"confirm_polls": 1}, bridge=label))
    return AlertPoll(tuple(conditions), tuple(unobserved), tuple(observed))


def _memory_poll(health: Path) -> AlertPoll:
    """Personal memory reports what needs a person; without the file it is not in use and nothing is wrong."""
    try:
        report = load_json_object(health)
    except FileNotFoundError:
        report = {"copy_failures": 0, "copy_blocked": False}
    except (OSError, ValueError):
        report = {}
    failures, blocked = report.get("copy_failures"), report.get("copy_blocked")
    if type(failures) is not int or type(blocked) is not bool:
        return AlertPoll(unobserved=_MEMORY_SCOPES)
    found = []
    if failures >= _MEMORY_COPY_FAILURES:
        found.append(_condition(_MEMORY_FAILING, "memory", "warning", "memory", "memory_failing",
                                policy={"confirm_polls": 1}, count=str(failures)))
    if blocked:
        found.append(_condition(_MEMORY_BLOCKED, "memory", "warning", "memory", "memory_blocked", policy={"confirm_polls": 1}))
    return AlertPoll(tuple(found), observed=_MEMORY_SCOPES)


def _chain_changes(routes: dict, fallbacks: dict, premium: tuple[str, ...], blocked: Callable[[dict], bool]) -> AlertPoll:
    """One condition per candidate out of a premium route chain (raised on moving out, noticed on moving back),
    plus a critical one per route left with no available candidate at all."""
    # Use the gateway's existing fallback expansion rather than a second route planner.
    try:
        from mpgateway.config import CandidateSpec, RouteTable
    except ImportError:
        _LOG.warning("Premium route alerts require the optional gateway package.")
        return AlertPoll(unobserved=(_ROUTE_PREFIX, _CHAIN_PREFIX))

    by_id = {}
    explicit = {}
    for route, rows in routes.items():
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("model"), str)
                                             or not row["model"] for row in rows):
            return AlertPoll(unobserved=(_ROUTE_PREFIX, _CHAIN_PREFIX))
        explicit[route] = [CandidateSpec.model_construct(id=row["model"], enabled=row.get("enabled") is not False)
                           for row in rows]
        by_id.update((row["model"], row) for row in rows)
    table = RouteTable(base_url="", secret_ref_name=None, explicit=explicit, fallbacks=fallbacks)
    conditions, observed, unobserved = [], [], []
    places: dict[str, list[str]] = {}
    serving: dict[str, str] = {}
    none = MSG.message("alerts.chain_out.no_candidate")
    for route in premium:
        key = f"{_ROUTE_PREFIX}{route}:exhausted"
        if route not in explicit:
            unobserved.append(key)
            continue
        observed.append(key)
        for position, model in enumerate(table.route_candidate_ids(route), start=1):
            places.setdefault(model, []).append(MSG.message("alerts.chain_out.place", route=route, position=str(position)))
        serving[route] = next((model for _, model in table.expand(route) if model in by_id and not blocked(by_id[model])),
                              none)
        if serving[route] == none:
            conditions.append(_condition(key, "gateway", "critical", "models", "route_exhausted", route=route))
    for model, where in places.items():
        scope = f"{_CHAIN_PREFIX}{model}:"
        observed.append(scope)
        if not blocked(by_id[model]):
            continue
        routes_of = [route for route in premium if model in table.route_candidate_ids(route)]
        takeover = MSG.message("alerts.chain_out.separator").join(
            MSG.message("alerts.chain_out.serving", route=route, current=serving[route]) for route in routes_of)
        conditions.append(_condition(f"{scope}out", "gateway", "warning", "models", "chain_out",
                                     policy={"dwell_s": _CHAIN_DWELL_S}, recovery=True, candidate=model,
                                     places=MSG.message("alerts.chain_out.separator").join(where), takeover=takeover))
    return AlertPoll(tuple(conditions), tuple(unobserved), tuple(observed), (_ROUTE_PREFIX, _CHAIN_PREFIX))


class AlertProbes:
    """Collect bridge metadata and gateway route health in parallel on the serving loop."""

    def __init__(self, admin: AdminClient, routes: RoutesFile, bridges: WebBridges, *, timeout_s: float,
                 account_key_path: Path, broker: CredentialBroker, memory_health: Path | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._admin, self._routes, self._bridges = admin, routes, bridges
        self._timeout, self._clock = timeout_s, clock
        self._account_key_path, self._broker = account_key_path, broker
        self._account_key: bytes | None = None
        self._memory_health = memory_health

    async def _poll_account_key(self) -> bytes | None:
        if self._account_key is None:
            try:
                self._account_key = await asyncio.to_thread(_load_account_key, self._account_key_path, self._broker)
            except (OSError, ValueError):
                _LOG.warning("Service alert account key is unavailable; skipping account observations.")
        return self._account_key

    async def poll(self) -> AlertPoll:
        """Read every source once; failed observations never masquerade as recovery."""
        bridge_reply, gateway, account_key = await asyncio.gather(
            self._bridges.status(), self._gateway_poll(), self._poll_account_key(),
        )
        bridges = _bridge_poll(bridge_reply.body["bridges"], account_key)
        memory = await asyncio.to_thread(_memory_poll, self._memory_health) if self._memory_health else AlertPoll()
        polls = (bridges, gateway, memory)
        return AlertPoll(tuple(c for poll in polls for c in poll.conditions),
                         tuple(scope for poll in polls for scope in poll.unobserved),
                         tuple(scope for poll in polls for scope in poll.observed), gateway.inventories)

    async def _gateway_poll(self) -> AlertPoll:
        try:
            async with asyncio.timeout(self._timeout):
                code, doc = await self._admin.json_request("/__routes", timeout=self._timeout)
        except TimeoutError:
            code, doc = 503, {}
        routes = doc.get("routes")
        if code != 200 or not isinstance(routes, dict):
            unreachable = _condition(_GATEWAY_REACHABILITY, "gateway", "critical", "models", "gateway_unreachable")
            return AlertPoll((unreachable,), (_LOCK_PREFIX, _ROUTE_PREFIX, _CHAIN_PREFIX), (_GATEWAY_REACHABILITY,))
        raw_breakers = doc.get("channel_breakers")
        if not isinstance(raw_breakers, dict) or any(not isinstance(row, dict) for row in raw_breakers.values()):
            return AlertPoll(unobserved=(_LOCK_PREFIX, _ROUTE_PREFIX, _CHAIN_PREFIX), observed=(_GATEWAY_REACHABILITY,))
        observed = (_GATEWAY_REACHABILITY, _LOCK_PREFIX)
        now = self._clock()
        breakers = _breakers(raw_breakers, now)
        locks = tuple(_condition(f"{_LOCK_PREFIX}{channel}:locked", "gateway", "critical", "models",
                                 "channel_locked", channel=channel)
                      for channel, breaker in breakers.items() if breaker["latched"])
        premium = await asyncio.to_thread(self._routes.premium_routes)
        cooldowns = doc.get("cooldowns")
        fallbacks = doc.get("fallbacks", {})
        # Older gateways do not report unproven candidates; they then fall back to cooldown deadlines alone.
        unproven = doc.get("unproven", {})
        if (premium is None or not isinstance(cooldowns, dict) or not isinstance(fallbacks, dict)
                or not isinstance(unproven, dict)
                or any(not isinstance(values, list) or any(not isinstance(v, str) for v in values)
                       for values in fallbacks.values())):
            return AlertPoll(locks, (_ROUTE_PREFIX, _CHAIN_PREFIX), observed)
        if not premium:
            return AlertPoll(locks, observed=observed, inventories=(_ROUTE_PREFIX, _CHAIN_PREFIX))

        def blocked(row: dict) -> bool:
            breaker = breakers.get(row.get("channel") or "", {})
            if breaker.get("latched") or breaker.get("remaining_seconds", 0) > 0:
                return True
            keys = [row["model"]]
            if isinstance(row.get("upstream"), str):
                keys.append(gateway_candidate_key(row["upstream"]))
            if any(type(fails) is int and fails >= _UNPROVEN_FAILURES for key in keys if (fails := unproven.get(key))):
                return True
            return any(type(deadline) in (int, float) and math.isfinite(deadline) and deadline > now
                       for key in keys if (deadline := cooldowns.get(key)) is not None)

        chain = _chain_changes(routes, fallbacks, premium, blocked)
        return AlertPoll((*locks, *chain.conditions), chain.unobserved,
                         (*observed, *chain.observed), chain.inventories)


class ServiceAlerts:
    """HTTP operations and periodic delivery for the persistent service alert center."""

    def __init__(self, center: AlertCenter, probes: AlertProbes, *, interval_s: float, timeout_s: float) -> None:
        self._center, self._probes = center, probes
        self.interval_s, self.timeout_s = interval_s, timeout_s
        self.sink: AlertSink | None = None

    async def poll(self) -> None:
        """Commit a bounded probe sample before dispatching its new alerts and reminders."""
        async with asyncio.timeout(self.timeout_s):
            sample = await self._probes.poll()
        for alert in await self._center.observe(sample):
            if self.sink is not None:
                try:
                    self.sink(key=alert.id, title=alert.title, body=alert.detail, severity=alert.severity)
                except Exception:
                    _LOG.exception("Service alert delivery sink failed.")

    async def status(self) -> PanelReply:
        """Return the alert center state (or a redacted persistence error)."""
        try:
            return ok(await self._center.snapshot())
        except (OSError, ResourceError):
            _LOG.warning("Service alert state could not be read.")
            return fail(503, "alert_state_unavailable", MSG.message("alerts.state_unavailable"))

    async def ack(self, payload: dict[str, Any]) -> PanelReply:
        """Validate and persist an acknowledgement without clearing the condition."""
        key = payload.get("id")
        if not isinstance(key, str) or not key.strip():
            return bad_request(MSG.message("alerts.id_required"))
        since = payload.get("since")
        # Bounds also avoid converting an arbitrarily large JSON integer to float.
        if type(since) not in (float, int) or not 0 <= since <= 253402300799:
            return bad_request(MSG.message("alerts.since_required"))
        try:
            matched = await self._center.ack(key, since)
        except (OSError, ResourceError):
            _LOG.warning("Service alert acknowledgement could not be written.")
            return fail(503, "alert_state_unavailable", MSG.message("alerts.state_unavailable"))
        return ok({"ok": True} if matched else {"ok": True, "stale": True})
