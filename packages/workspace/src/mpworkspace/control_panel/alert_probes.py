"""Project read-only service observations into alert conditions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import hmac
import logging
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator, model_validator

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.fs import SF_DATALESS, _lock_path_for, file_lock, load_json_object, write_file_locked
from mpcore.resource import ResourceError
from mpcore.scoped_fs import open_scoped_regular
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
_DAEMON_PREFIX = "daemon:"
_DAEMON_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DAEMON_REPORT_MAX_BYTES = 64 * 1024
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


class _DaemonHealth(BaseModel):
    """Producer report. Only plain text and timestamps cross the daemon boundary."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)
    status: Literal["ok", "warning", "critical"]
    title: str = Field(default="", max_length=256)
    detail: str = ""
    service: str = Field(default="", max_length=256)
    recovery_title: str = ""
    recovery_detail: str | None = None
    action: str = ""
    updated_at: FiniteFloat
    stale_after_seconds: FiniteFloat | None = Field(default=None, gt=0)

    @field_validator("updated_at", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: Any) -> Any:
        if isinstance(value, str):
            timestamp = datetime.fromisoformat(value)
            if timestamp.utcoffset() != timedelta(0):
                raise ValueError("updated_at must be a UTC timestamp")
            return timestamp.timestamp()
        return value

    @field_validator("recovery_detail", "stale_after_seconds", mode="before")
    @classmethod
    def _reject_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Omit optional fields rather than using null")
        return value

    @model_validator(mode="after")
    def _require_title(self) -> Self:
        if self.status != "ok" and not self.title:
            raise ValueError("Unhealthy reports require a title")
        return self


def _read_daemon_report(dir_fd: int, name: str) -> _DaemonHealth:
    # Inspect the directory entry before opening, then bound the read on the pinned descriptor
    # even if the producer replaces the file or writes more bytes in place.
    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_size > _DAEMON_REPORT_MAX_BYTES
            or getattr(info, "st_flags", 0) & SF_DATALESS):
        raise ValueError("Expected a small, local regular report file")
    with os.fdopen(open_scoped_regular(name, dir_fd=dir_fd), "rb") as handle:
        data = handle.read(_DAEMON_REPORT_MAX_BYTES + 1)
    if len(data) > _DAEMON_REPORT_MAX_BYTES:
        raise ValueError("Daemon health report exceeds the size limit")
    return _DaemonHealth.model_validate_json(data)


def _daemon_conditions(scope: str, daemon_id: str, report: _DaemonHealth, now: float) -> list[AlertCondition]:
    service = report.service or daemon_id
    conditions = []
    if report.status != "ok":
        # The producer supplies a text hint, never a Workspace panel target or executable action.
        recovery_detail = report.recovery_detail
        if recovery_detail is None:
            recovery_detail = MSG.message("alerts.daemon_status.recovery_detail", service=service)
        conditions.append(AlertCondition(
            id=scope + "status", source=service, severity=report.status, title=report.title,
            detail="\n\n".join(filter(None, (report.detail, report.action))),
            recovery_title=report.recovery_title or MSG.message("alerts.daemon_status.recovery_title", service=service),
            recovery_detail=recovery_detail,
        ))
    if report.stale_after_seconds is not None and now - report.updated_at > report.stale_after_seconds:
        detail = MSG.message("alerts.daemon_stale.detail", service=service, seconds=f"{report.stale_after_seconds:g}")
        conditions.append(AlertCondition(
            id=scope + "stale", source=service, severity="warning",
            title=MSG.message("alerts.daemon_stale.title", service=service),
            detail="\n\n".join(filter(None, (detail, report.action))),
            recovery_title=MSG.message("alerts.daemon_stale.recovery_title", service=service),
            recovery_detail=MSG.message("alerts.daemon_stale.recovery_detail", service=service),
        ))
    return conditions


def _daemon_health_poll(directory: Path, now: float) -> AlertPoll:
    """An inventoried deletion retires a scope; a present but unreadable report never clears it."""
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return AlertPoll(inventories=(_DAEMON_PREFIX,))
    except (OSError, ValueError):
        return AlertPoll(unobserved=(_DAEMON_PREFIX,))
    conditions, observed, unobserved = [], [], []
    try:
        for name in sorted(os.listdir(dir_fd)):
            daemon_id, suffix = os.path.splitext(name)
            if suffix != ".json" or not _DAEMON_ID.fullmatch(daemon_id):
                continue
            scope = f"{_DAEMON_PREFIX}{daemon_id}:"
            try:
                report = _read_daemon_report(dir_fd, name)
            except (OSError, ValueError, OverflowError):
                unobserved.append(scope)
                continue
            observed.append(scope)
            conditions.extend(_daemon_conditions(scope, daemon_id, report, now))
    except OSError:
        return AlertPoll(unobserved=(_DAEMON_PREFIX,))
    finally:
        os.close(dir_fd)
    return AlertPoll(tuple(conditions), tuple(unobserved), tuple(observed), (_DAEMON_PREFIX,))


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
    """Collect independent service observations in parallel on the serving loop."""

    def __init__(self, admin: AdminClient, routes: RoutesFile, bridges: WebBridges, *, timeout_s: float,
                 account_key_path: Path, broker: CredentialBroker, memory_health: Path | None = None,
                 daemon_health_dir: Path | None = None, clock: Callable[[], float] = time.time) -> None:
        self._admin, self._routes, self._bridges = admin, routes, bridges
        self._timeout, self._clock = timeout_s, clock
        self._account_key_path, self._broker = account_key_path, broker
        self._account_key: bytes | None = None
        self._memory_health = memory_health
        self._daemon_health_dir = daemon_health_dir

    async def _poll_account_key(self) -> bytes | None:
        if self._account_key is None:
            try:
                self._account_key = await asyncio.to_thread(_load_account_key, self._account_key_path, self._broker)
            except (OSError, ValueError):
                _LOG.warning("Service alert account key is unavailable; skipping account observations.")
        return self._account_key

    async def poll(self) -> AlertPoll:
        """Read every source once; failed observations never masquerade as recovery."""
        file_probes = []
        if self._memory_health is not None:
            file_probes.append(asyncio.to_thread(_memory_poll, self._memory_health))
        if self._daemon_health_dir is not None:
            file_probes.append(asyncio.to_thread(_daemon_health_poll, self._daemon_health_dir, self._clock()))
        bridge_reply, gateway, account_key, *file_polls = await asyncio.gather(
            self._bridges.status(), self._gateway_poll(), self._poll_account_key(), *file_probes,
        )
        polls = (_bridge_poll(bridge_reply.body["bridges"], account_key), gateway, *file_polls)
        return AlertPoll(tuple(c for poll in polls for c in poll.conditions),
                         tuple(scope for poll in polls for scope in poll.unobserved),
                         tuple(scope for poll in polls for scope in poll.observed),
                         tuple(scope for poll in polls for scope in poll.inventories))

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
