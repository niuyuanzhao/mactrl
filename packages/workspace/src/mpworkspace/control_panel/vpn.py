"""VPN card: per-tunnel container status, session expiry, and dial/relogin through the vpnbox control port."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
import importlib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.fs import read_tail_lines
from mpcore.process import ProcessResult, run_argv
from mpcore.cache import ObservedSource
from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok

DockerRunner = Callable[[Sequence[str], float], ProcessResult]
EXPIRE_RE = re.compile(r"Session authentication will expire at (.+)")
_LOG = logging.getLogger(__name__)
_MANAGE_MODULES = ("vpnbox.manage",)
_CTRL_CONNECT_TIMEOUT_S = 1.5
_CTRL_REPLY_TIMEOUT_S = 6.0
_POKE_TIMEOUT_S = 5.0
_LOG_TAIL_BYTES = 16384


class Tunnel(Protocol):
    """One vpnbox profile as published by `vpnbox.manage.TunnelProfile`."""

    name: str
    container: str
    poke_host: str
    poke_port: int


TunnelLoader = Callable[[Path], Mapping[str, Tunnel]]
CtrlDialer = Callable[..., "str | None"]


class VpnSettings(BaseModel):
    """vpnbox profile file, control port, container runtime CLI, daemon log and the container timezone."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    profiles_file: Path | None = None
    control_port: int | None = Field(default=None, ge=1, le=65535)
    docker_bin: str = "docker"
    log_path: Path | None = None
    dial_grace_s: float = Field(default=30.0, ge=0, le=600)
    stop_timeout_s: float = Field(default=40.0, gt=0, le=300)
    timezone: str = "America/New_York"

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone must be an IANA zone name") from None
        return value


def _default_docker(argv: Sequence[str], timeout: float) -> ProcessResult:
    return run_argv(argv, timeout=timeout, max_output_bytes=4_194_304)


def _import_manage_module() -> Any | None:
    """Import the optional standalone ``vpnbox.manage`` module; return ``None`` when absent."""
    for module_name in _MANAGE_MODULES:
        try:
            return importlib.import_module(module_name)
        except ImportError:
            continue
    return None


def _default_tunnel_loader(path: Path) -> Mapping[str, Tunnel]:
    manage = _import_manage_module()
    if manage is None:
        raise ImportError("vpnbox plugin is not installed (tried vpnbox.manage)")
    return manage.tunnel_profiles(path)


def _default_ctrl_dial(name: str, *, port: int | None, connect_timeout: float, timeout: float) -> str | None:
    manage = _import_manage_module()
    if manage is None:
        return None
    if port is None:
        return manage.ctrl_dial(name, connect_timeout=connect_timeout, timeout=timeout)
    return manage.ctrl_dial(name, port=port, connect_timeout=connect_timeout, timeout=timeout)


def _load_tunnels(settings: VpnSettings, loader: TunnelLoader) -> dict[str, Tunnel]:
    if settings.profiles_file is None:
        return {}
    try:
        return dict(loader(settings.profiles_file))
    except (ImportError, OSError, ValueError, LookupError) as exc:
        _LOG.warning("vpnbox profiles %s are unreadable (%s); the VPN card is hidden", settings.profiles_file, exc)
        return {}


class VpnService:
    """Read-only container probes plus explicit dial requests (control port first, address poke as fallback)."""

    def __init__(
        self,
        settings: VpnSettings,
        *,
        docker: DockerRunner = _default_docker,
        clock: Callable[[], float] = time.time,
        tunnel_loader: TunnelLoader = _default_tunnel_loader,
        ctrl_dial: CtrlDialer = _default_ctrl_dial,
        status_ttl_s: float = 0.0,
    ) -> None:
        self._s = settings
        self._docker_runner = docker
        self._clock = clock
        self._ctrl_dial = ctrl_dial
        self._tunnels = _load_tunnels(settings, tunnel_loader)
        self._status = ObservedSource(lambda _key: self._probe_all(), ttl_seconds=status_ttl_s)
        self._expiry_cache: dict[str, dict[str, Any]] = {}
        self._poked: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def tunnel_names(self) -> list[str]:
        """Return the sorted profile names loaded from the vpnbox profile file."""
        return sorted(self._tunnels)

    async def _docker(self, *args: str, timeout: float = 10.0) -> tuple[int | None, str]:
        try:
            result = await asyncio.to_thread(self._docker_runner, [self._s.docker_bin, *args], timeout)
        except FileNotFoundError:
            return None, MSG.message("vpn.docker_missing")
        if result.timed_out:
            return None, MSG.message("vpn.docker_timeout")
        return result.returncode, (result.stdout + result.stderr).decode("utf-8", "replace")

    async def probe(self, tunnel: Tunnel) -> tuple[str, str | None, float | None, str]:
        """Return `(state, StartedAt text, started epoch, detail)`; an unreachable engine is never `down`."""
        rc, out = await self._docker("inspect", "--format", "{{json .State}}", tunnel.container, timeout=12.0)
        if rc is None:
            return "docker_unavailable", None, None, out
        if rc != 0:
            if "No such object" in out or "No such container" in out:
                return "down", None, None, ""
            return "docker_unavailable", None, None, out.splitlines()[0] if out else ""
        try:
            state = json.loads(out)
        except ValueError:
            state = None
        if not isinstance(state, dict):
            return "docker_unavailable", None, None, MSG.message("vpn.inspect_not_json")
        if not state.get("Running"):
            return "down", None, None, ""
        raw = str(state.get("StartedAt") or "")
        try:
            started = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC).timestamp()
        except ValueError:
            started = None
        health = (state.get("Health") or {}).get("Status") or "healthy"
        return {"starting": "dialing", "unhealthy": "unhealthy"}.get(health, "up"), raw, started, ""

    async def expiry(self, name: str, tunnel: Tunnel, started_raw: str) -> float | None:
        """Session expiry epoch from the last matching container log line; cached per container start."""
        cached = self._expiry_cache.get(name)
        now = self._clock()
        if cached and cached["started"] == started_raw and (cached["expire"] is not None or now - cached["checked"] < 30):
            return cached["expire"]
        rc, out = await self._docker("logs", tunnel.container, timeout=10.0)
        expire = None
        if rc == 0:
            match = None
            for match in EXPIRE_RE.finditer(out):
                pass
            if match is not None:
                try:
                    expire = datetime.strptime(match.group(1).strip(), "%a %b %d %H:%M:%S %Y").replace(
                        tzinfo=ZoneInfo(self._s.timezone)).timestamp()
                except ValueError as exc:
                    _LOG.warning("vpnbox expiry line %r is unparsable: %s", match.group(1), exc)
                    expire = None
        self._expiry_cache[name] = {"started": started_raw, "expire": expire, "checked": now}
        return expire

    def log_tail(self, name: str) -> str | None:
        """Return the newest daemon log line tagged with this tunnel, reading only the last 16 KiB."""
        if self._s.log_path is None:
            return None
        try:
            lines = read_tail_lines(self._s.log_path, max_bytes=_LOG_TAIL_BYTES, max_lines=_LOG_TAIL_BYTES)
        except OSError:
            return None
        tag = f"[{name}]"
        return next((line.strip() for line in reversed(lines) if tag in line), None)

    def effective_state(self, name: str, state: str) -> str:
        """Report `dialing` during the grace window after a dial request instead of a transient down."""
        if state in ("down", "docker_unavailable") and self._clock() - self._poked.get(name, 0.0) < self._s.dial_grace_s:
            return "dialing"
        return state

    async def dial(self, name: str, *, connect_timeout: float = _CTRL_CONNECT_TIMEOUT_S,
                   timeout: float = _CTRL_REPLY_TIMEOUT_S) -> str | None:
        """Send `dial <name>` to the vpnbox control port off the event loop; None when unreachable."""
        return await asyncio.to_thread(self._ctrl_dial, name, port=self._s.control_port,
                                       connect_timeout=connect_timeout, timeout=timeout)

    async def _probe_all(self) -> dict[str, Any]:
        now = self._clock()

        async def one(name: str, tunnel: Tunnel) -> dict[str, Any]:
            state, raw, started, err = await self.probe(tunnel)
            state = self.effective_state(name, state)
            expire = await self.expiry(name, tunnel, raw) if state in ("up", "dialing", "unhealthy") and raw else None
            detail = err or None
            if state in ("down", "dialing"):
                detail = await asyncio.to_thread(self.log_tail, name) or detail
            elif state == "docker_unavailable" and not detail:
                detail = await asyncio.to_thread(self.log_tail, name)
            return {"name": name, "state": state, "started_at": started, "expire_at": expire,
                    "remaining_s": int(expire - now) if expire is not None else None, "detail": detail}

        items = list(self._tunnels.items())
        tunnels = list(await asyncio.gather(*(one(n, t) for n, t in items))) if items else []
        return {"tunnels": tunnels, "t": now}

    async def status(self, query: Mapping[str, Any]) -> PanelReply:
        """Probe every profile tunnel; concurrent callers share one in-flight probe."""
        raw = query.get("fresh") or query.get("force")
        if isinstance(raw, (list, tuple)):
            raw = raw[0] if raw else ""
        fresh = str(raw or "").strip().lower() in ("1", "true", "yes")
        return ok((await self._status.get(force=fresh)).value)

    async def relogin(self, payload: dict[str, Any]) -> PanelReply:
        """Request a dial: `dial <name>` on the control port, else stop a live container and poke its address."""
        name = payload.get("name")
        tunnel = self._tunnels.get(name) if isinstance(name, str) else None
        if tunnel is None:
            return bad_request(f"name must be one of {sorted(self._tunnels)}")
        lock = self._locks.setdefault(name, asyncio.Lock())
        if lock.locked():
            return fail(409, "busy")
        async with lock:
            reply = await self.dial(name)
            if reply == "dialing":
                self._mark_dialing(name)
                return ok({"ok": True, "state": "dialing", "via": "ctrl"})
            if reply == "busy":
                return fail(409, "busy", MSG.message("vpn.busy"))
            if reply is not None:
                return fail(502, "ctrl_error", reply[:200])
            state, _raw, _started, _err = await self.probe(tunnel)
            if self.effective_state(name, state) == "dialing":
                return fail(409, "dialing")
            if state in ("up", "unhealthy"):
                rc, out = await self._docker("stop", tunnel.container, timeout=self._s.stop_timeout_s)
                if rc is None:
                    return fail(504, "stop_timeout", out[:200])
                if rc != 0 and "No such container" not in out:
                    return fail(502, "stop_failed", out[:200])
                await asyncio.sleep(1.0)
            try:
                _reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(tunnel.poke_host, tunnel.poke_port), _POKE_TIMEOUT_S)
                writer.close()
            except (OSError, TimeoutError) as exc:
                return fail(502, "poke_failed", str(exc)[:200])
            self._mark_dialing(name)
            return ok({"ok": True, "state": "dialing"})

    def _mark_dialing(self, name: str) -> None:
        self._poked[name] = self._clock()
        self._status.invalidate()
