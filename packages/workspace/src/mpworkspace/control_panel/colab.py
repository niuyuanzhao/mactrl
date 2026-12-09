"""Colab card: numbered-slot usage and sessions via the mpcolab dispatcher, verified release, CCU trend history."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
import hashlib
import os
from pathlib import Path
import re
import shlex
import time
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok
from mpworkspace.control_panel.hosts import MUX_TEMP_SUFFIX, SUN_PATH_MAX

try:
    from mpcolab.ccu_history import CCU_RANGES as CCU_RANGES
    from mpcolab.ccu_history import CcuStore as CcuStore
except ImportError:
    CCU_RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
    CcuStore = None  # type: ignore[assignment,misc]

SESSION_OK = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
ENDPOINT_OK = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SESSION_LINE = re.compile(
    r"^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s+\|\s+"
    r"Hardware:\s+(?P<hardware>[^|]+?)\s+\|\s+"
    r"Shape:\s+(?P<shape>[^|]+?)\s+\|\s+"
    r"Variant:\s+(?P<variant>[^|]+?)(?:\s+\|\s+Status:\s+(?P<status>.+))?$"
)
_PRIVATE_KEYS = frozenset({"account", "account_id"})


class ColabSettings(BaseModel):
    """Slot registry, Colab CLI worker entrypoint, CCU history database and sampling cadence."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    slots_file: Path | None = None
    worker_factory: str | None = "mpcolab.dispatch:CliWorker"
    ccu_db: Path | None = None
    ttl_s: float = Field(default=10.0, gt=0, le=600)
    cli_timeout_s: float = Field(default=15.0, gt=0, le=120)
    unassign_timeout_s: float = Field(default=30.0, gt=0, le=300)
    ccu_sample_interval_s: float = Field(default=30.0, gt=0, le=3600)


class SlotRegistryPort(Protocol):
    """Subset of `mpcolab.slots.SlotRegistry` used here."""

    def list_slots(self) -> tuple[tuple[int, ...], int | None]: ...

    def resolve(self, slot: int | None = None) -> tuple[int, str]: ...


class DispatcherPort(Protocol):
    """Subset of `mpcolab.dispatch.ColabDispatcher` used here."""

    def dispatch_with_slot(self, slot: int | None, operation_id: str, payload: Any) -> tuple[int, Any]: ...


class CcuStorePort(Protocol):
    """Subset of `mpcolab.ccu_history.CcuStore` used here."""

    def close(self) -> None: ...

    def record(self, account: str, t_s: float, bal: Any, rate: Any, cnt: Any) -> bool: ...

    def trend(self, account: str, range_key: str = "24h", now_s: float | None = None) -> dict[str, Any]: ...

    def sweep(self, now_s: float | None = None) -> int: ...


def open_ccu_store(path: Path) -> CcuStorePort | None:
    """Open the optional `mpcolab.ccu_history.CcuStore`, returning None when the colab plugin is not installed."""
    if CcuStore is None:
        return None
    return CcuStore(path)


def parse_usage(text: str) -> dict[str, Any]:
    """Parse `colab usage` output into balance, hourly rate and active assignment count (None when absent)."""
    out: dict[str, Any] = {"balance": None, "rate_hr": None, "assignments_count": None}
    for key, pattern, cast in (("balance", r"Current balance:\s*([-\d.]+)", float),
                               ("rate_hr", r"Usage rate:\s*([-\d.]+)/hr", float),
                               ("assignments_count", r"Active assignments:\s*(\d+)", int)):
        match = re.search(pattern, text or "")
        if match:
            try:
                out[key] = cast(match.group(1))
            except ValueError:
                pass
    return out


def parse_sessions(text: str) -> list[dict[str, Any]]:
    """Parse `colab sessions` lines into name, endpoint, hardware, shape, variant and orphan flag."""
    out = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("[colab]"):
            continue
        match = _SESSION_LINE.match(line)
        if not match:
            continue
        name = match.group("name").strip()
        out.append({"name": name, "endpoint": match.group("endpoint").strip(),
                    "hardware": match.group("hardware").strip(), "shape": match.group("shape").strip(),
                    "variant": match.group("variant").strip(), "orphan": name == "?"})
    return out


def public_dto(value: Any) -> Any:
    """Strip account identifiers from a Colab response subtree."""
    if isinstance(value, dict):
        return {k: public_dto(v) for k, v in value.items() if k not in _PRIVATE_KEYS}
    if isinstance(value, list):
        return [public_dto(v) for v in value]
    return value


def _cli_error(operation: str, result: tuple[int | None, str, str]) -> dict[str, Any] | None:
    rc, out, err = result
    if rc == 0:
        return None
    return {"operation": operation, "state": "timeout" if rc is None else ("missing" if rc == 127 else "error"),
            "detail": (err or out or f"rc={rc}").strip()[-300:]}


def _sum(accounts: Sequence[Mapping[str, Any]], key: str) -> Any:
    values = [a.get(key) for a in accounts]
    return sum(values) if values and all(v is not None for v in values) else None


class ColabService:
    """Slot snapshots through the dispatcher's `cli` operation; stops are verified against a fresh session list."""

    def __init__(
        self,
        settings: ColabSettings,
        *,
        registry: SlotRegistryPort | None,
        dispatcher: DispatcherPort | None,
        ccu: CcuStorePort | None,
        clock: Callable[[], float] = time.time,
        unavailable_reason: str = "",
    ) -> None:
        self._s = settings
        self._registry = registry
        self._dispatcher = dispatcher
        self._ccu = ccu
        self._clock = clock
        self._reason = unavailable_reason
        self._cache: dict[int, dict[str, Any]] = {}
        self._fetch_locks: dict[int, asyncio.Lock] = {}
        self._stop_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._due: dict[int, float] = {}
        self._last_sweep = 0.0

    def close(self) -> None:
        """Close the CCU history database."""
        if self._ccu is not None:
            self._ccu.close()

    @property
    def configured(self) -> bool:
        """Report whether a slot registry and a dispatcher are both available."""
        return self._registry is not None and self._dispatcher is not None

    def _cli(self, slot: int, args: Sequence[str], timeout: float) -> tuple[int | None, str, str]:
        assert self._dispatcher is not None
        try:
            _number, result = self._dispatcher.dispatch_with_slot(slot, "cli", {"args": list(args), "timeout": timeout})
        except (ValueError, PermissionError, RuntimeError, OSError, TypeError) as exc:
            return 127, "", str(exc)[:300]
        if not isinstance(result, Mapping):
            return 127, "", "colab worker returned no CLI result"
        rc = result.get("returncode")
        if type(rc) is not int:
            return None, "", "timeout"
        return rc, str(result.get("stdout") or ""), str(result.get("stderr") or "")

    def _reference(self, slot: int) -> str:
        assert self._registry is not None
        return self._registry.resolve(slot)[1]

    async def slot_snapshot(self, slot: int, *, force: bool = False) -> dict[str, Any]:
        """Return one slot's usage and sessions; usage failures keep sessions and vice versa."""
        lock = self._fetch_locks.setdefault(slot, asyncio.Lock())
        async with lock:
            cached = self._cache.get(slot)
            if not force and cached is not None:
                ttl = self._s.ttl_s if not cached["errors"] else min(self._s.ttl_s, 5.0)
                if self._clock() - cached["t"] < ttl:
                    return {**cached, "sessions": [dict(s) for s in cached["sessions"]]}
            reference = await asyncio.to_thread(self._reference, slot)
            timeout = self._s.cli_timeout_s
            results = await asyncio.gather(asyncio.to_thread(self._cli, slot, ["usage"], timeout),
                                           asyncio.to_thread(self._cli, slot, ["sessions"], timeout))
            errors = [e for op, r in zip(("usage", "sessions"), results, strict=True) if (e := _cli_error(op, r))]
            usage: dict[str, Any] = {"balance": None, "rate_hr": None, "assignments_count": None}
            if results[0][0] == 0:
                usage = parse_usage(results[0][1])
                if any(v is None for v in usage.values()):
                    errors.append({"operation": "usage", "state": "error",
                                   "detail": MSG.message("colab.usage_incomplete")})
            sessions: list[dict[str, Any]] = []
            if results[1][0] == 0:
                sessions = parse_sessions(results[1][1])
                if not sessions and "No active sessions" not in results[1][1]:
                    errors.append({"operation": "sessions", "state": "error",
                                   "detail": MSG.message("colab.sessions_unrecognized")})
            sessions = [{**s, "account": reference, "slot": slot} for s in sessions]
            running = bool(sessions) or (usage["assignments_count"] is not None and usage["assignments_count"] > 0)
            failed = {e["operation"] for e in errors}
            state = ("partial" if len(failed) == 1 else errors[0]["state"]) if errors else ("running" if running else "idle")
            snap = {"account": reference, "account_id": reference, "slot": slot, "t": self._clock(), "state": state,
                    **usage, "sessions": sessions, "errors": errors, "sessions_ok": "sessions" not in failed,
                    "usage_ok": "usage" not in failed, "detail": "; ".join(e["detail"] for e in errors) or None}
            self._cache[slot] = snap
            return {**snap, "sessions": [dict(s) for s in sessions]}

    def _slots(self) -> tuple[int, ...]:
        assert self._registry is not None
        return self._registry.list_slots()[0]

    async def snapshot(self, *, force: bool = False) -> dict[str, Any]:
        """Aggregate every configured slot; failed slots never contribute zero balances or rates."""
        empty = {"t": self._clock(), "accounts": [], "partial_errors": [], "sessions": [], "balance": None,
                 "rate_hr": None, "assignments_count": None}
        if not self.configured:
            return {**empty, "state": "unconfigured", "detail": self._reason or "Colab slots are not configured"}
        try:
            slots = await asyncio.to_thread(self._slots)
        except (ValueError, OSError) as exc:
            return {**empty, "state": "unconfigured", "detail": str(exc)[:300]}
        accounts = list(await asyncio.gather(*(self.slot_snapshot(s, force=force) for s in slots)))
        errors = [{"account": a["account"], "slot": a["slot"], **e} for a in accounts for e in a["errors"]]
        sessions = [s for a in accounts for s in a["sessions"]]
        running = any(a["state"] == "running" or a["sessions"] for a in accounts)
        return {"t": self._clock(), "state": "partial" if errors else ("running" if running else "idle"),
                "accounts": accounts, "partial_errors": errors, "sessions": sessions,
                **{k: _sum(accounts, k) for k in ("balance", "rate_hr", "assignments_count")}, "detail": None}

    async def status(self, query: Mapping[str, Sequence[str]]) -> PanelReply:
        """Return balances, rates, sessions and the CCU trend per slot, without account identifiers."""
        force = (query.get("force") or [""])[0] == "1"
        range_key = (query.get("range") or ["24h"])[0]
        snap = await self.snapshot(force=force)
        for account in snap["accounts"]:
            if self._ccu is not None:
                trend = await asyncio.to_thread(self._ccu.trend, account["account"], range_key, self._clock())
            else:
                trend = {"range": range_key, "spent": {}, "points": []}
            trend["slot"] = account["slot"]
            account["trend"] = trend
        trends = [a["trend"] for a in snap["accounts"]]
        snap["trend"] = {"range": range_key, "points": [], "accounts": trends,
                         "spent": {k: (sum(v) if v and all(x is not None for x in v) else None)
                                   for k in ("1h", "24h", "7d", "30d")
                                   for v in [[t.get("spent", {}).get(k) for t in trends]]}}
        return ok(public_dto(snap))

    def _target_slot(self, slot: int | None, account: str | None) -> int:
        """Resolve the stop target to one slot; slot and account must name the same registry identity."""
        assert self._registry is not None
        load = getattr(self._registry, "load", None)
        if callable(load):
            registry = load()
            by_slot = registry.resolve_slot(slot).slot if slot is not None else None
            by_account = registry.resolve(account).slot if account is not None else None
        else:
            by_slot = self._registry.resolve(slot)[0] if slot is not None else None
            by_account = None
            if account is not None:
                matches = [s for s in self._slots() if self._registry.resolve(s)[1] == account]
                if len(matches) != 1:
                    raise ValueError("unknown account")
                by_account = matches[0]
        if by_slot is not None and by_account is not None and by_slot != by_account:
            raise ValueError(MSG.message("colab.slot_account_mismatch"))
        target = by_slot if by_slot is not None else by_account
        assert target is not None
        return target

    async def stop(self, body: dict[str, Any]) -> PanelReply:
        """Release one runtime by slot (or account) plus session or endpoint; success only when it is gone."""
        has_slot, has_account = "slot" in body, "account" in body
        slot, account = body.get("slot"), body.get("account")
        if has_slot and (type(slot) is not int or slot < 1):
            return bad_request(MSG.message("colab.bad_slot"))
        if has_account and (not isinstance(account, str) or not account):
            return bad_request(MSG.message("colab.bad_account"))
        if not has_slot and not has_account:
            return bad_request(MSG.message("colab.slot_required"))
        has_session, has_endpoint = "session" in body, "endpoint" in body
        if has_session == has_endpoint:
            return bad_request(MSG.message("colab.session_or_endpoint"))
        value = body["session"] if has_session else body["endpoint"]
        if not isinstance(value, str) or not (SESSION_OK if has_session else ENDPOINT_OK).fullmatch(value):
            return bad_request(MSG.message("colab.bad_target_format"))
        if not self.configured:
            return fail(400, "bad_account", (self._reason or "Colab slots are not configured")[:200])
        try:
            slot = await asyncio.to_thread(self._target_slot, slot if has_slot else None,
                                           account if has_account else None)
        except (ValueError, OSError) as exc:
            return fail(400, "bad_account", str(exc)[:200])

        def match(snap: Mapping[str, Any]) -> dict[str, Any] | None:
            return next((s for s in snap["sessions"]
                         if (has_session and not s.get("orphan") and s.get("name") == value)
                         or (has_endpoint and s.get("endpoint") == value)), None)

        current = await self.slot_snapshot(slot, force=True)
        if not current["sessions_ok"]:
            return fail(502, "snapshot_failed", current["detail"])
        matched = match(current)
        if matched is None:
            return fail(404, "not_found", MSG.message("colab.not_active"))
        endpoint = matched["endpoint"]
        lock = self._stop_locks.setdefault((slot, endpoint), asyncio.Lock())
        if lock.locked():
            return fail(409, "busy", MSG.message("colab.busy"))
        async with lock:
            latest_snap = await self.slot_snapshot(slot, force=True)
            if not latest_snap["sessions_ok"]:
                return fail(502, "snapshot_failed", latest_snap["detail"])
            latest = match(latest_snap)
            if latest is None or latest.get("endpoint") != endpoint:
                return fail(409, "stale_target", MSG.message("colab.stale_target"))
            rc, out, err = await asyncio.to_thread(
                self._cli, slot, ["unassign", "--endpoint", endpoint], self._s.unassign_timeout_s)
            self._cache.pop(slot, None)
            verified = await self.slot_snapshot(slot, force=True)
            after = public_dto(await self.snapshot())
            if rc is None:
                return fail(504, "stop_timeout", MSG.message("colab.stop_timeout"), colab=after)
            still_alive = any(s.get("endpoint") == endpoint for s in verified["sessions"])
            if rc != 0 or not verified["sessions_ok"] or still_alive:
                detail = (err or out or verified["detail"] or "").strip()[-240:] or MSG.message("colab.still_active")
                return fail(502, "stop_failed", detail, colab=after)
            return ok({"ok": True, "colab": after})

    async def host_rows(self) -> list[dict[str, Any]]:
        """Return host-card rows for active runtimes (failed slots keep no rows)."""
        snap = await self.snapshot()
        if snap.get("state") not in ("running", "idle", "partial"):
            return []
        rows = []
        for account in snap.get("accounts") or []:
            slot = account["slot"]
            for session in account.get("sessions") or []:
                hardware = session.get("hardware") or "?"
                shape = MSG.message("colab.row_high_ram") if session.get("shape") == "High-RAM" else ""
                named = not session.get("orphan") and SESSION_OK.fullmatch(session.get("name") or "")
                key = session["name"] if named else (session.get("endpoint") or "")
                label_name = session["name"] if named else MSG.message("colab.row_unnamed")
                rows.append({"alias": f"colab:slot-{slot}:{key}",
                             "label": MSG.message("colab.row_label", slot=slot, name=label_name, hardware=hardware,
                                                  shape=shape),
                             "colab": True, "account": account["account"], "slot": slot,
                             "session": session["name"] if named else None, "endpoint": session.get("endpoint")})
        return rows

    def ssh_argv(self, row: Mapping[str, Any], *, ssh_bin: str, connect_timeout: int, mux_dir: Path,
                 persist: int) -> list[str]:
        """Build the ProxyCommand ssh argv for a named runtime from the worker's `cli_plan` operation."""
        name, slot = row.get("session"), row.get("slot")
        if not isinstance(name, str) or not SESSION_OK.fullmatch(name) or type(slot) is not int:
            raise ValueError("bad colab session name")
        assert self._dispatcher is not None
        _number, plan = self._dispatcher.dispatch_with_slot(slot, "cli_plan",
                                                             {"args": ["ssh", "--proxy-mode", "-s", name]})
        argv, env = plan.get("argv"), plan.get("env")
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv) or not isinstance(env, dict):
            raise ValueError("colab worker returned an invalid cli plan")
        unset = [arg for key in sorted(set(os.environ) - set(env)) for arg in ("-u", key)]
        changed = [f"{k}={v}" for k, v in sorted(env.items()) if os.environ.get(k) != v]
        proxy = shlex.join(["env", *unset, *changed, *argv]).replace("%", "%%")
        host = "colab-" + hashlib.sha256((self._reference(slot) + "\0" + name).encode()).hexdigest()[:32]
        identity = plan.get("ssh_identity")
        if len(os.fsencode(mux_dir / host)) + MUX_TEMP_SUFFIX > SUN_PATH_MAX:
            raise ValueError("colab ssh control socket path exceeds unix socket limit")
        try:
            mux_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            pass
        return [
            ssh_bin, "-T", *(["-i", identity] if isinstance(identity, str) and identity else []),
            "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", f"ProxyCommand={proxy}", "-o", f"HostName={host}", "-o", f"HostKeyAlias={host}",
            "-o", "ControlMaster=auto", "-o", 'ControlPath="%s"' % os.path.join(mux_dir, host),
            "-o", f"ControlPersist={persist}", "--", f"root@{host}", "/bin/sh", "-s",
        ]

    async def sample_ccu(self) -> int:
        """CCU trend writer: force-sample due slots and record usage; return the number of rows written."""
        if not self.configured or self._ccu is None:
            return 0
        try:
            slots = await asyncio.to_thread(self._slots)
        except (ValueError, OSError):
            return 0
        now = self._clock()
        written = 0
        for slot in [s for s in slots if self._due.get(s, 0.0) <= now]:
            try:
                snap = await self.slot_snapshot(slot, force=True)
            except (ValueError, OSError, RuntimeError):
                self._due[slot] = now + 60
                continue
            if snap["usage_ok"] and await asyncio.to_thread(
                    self._ccu.record, snap["account"], snap["t"], snap["balance"], snap["rate_hr"],
                    snap["assignments_count"]):
                written += 1
            busy = snap["state"] == "running" or (snap["rate_hr"] is not None and snap["rate_hr"] > 0)
            self._due[slot] = now + (60 if snap["errors"] else (300 if busy else 1800))
        if now - self._last_sweep >= 3600:
            await asyncio.to_thread(self._ccu.sweep, now)
            self._last_sweep = now
        return written
