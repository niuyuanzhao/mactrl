"""Authenticated WebApp directory and cached, read-only upstream health observations."""

from __future__ import annotations

import asyncio
from functools import partial
import time
from typing import Any

import httpx

from mpcore.cache import ObservedSource
from mpworkspace.control_panel.common import MSG
from mpworkspace.handler_base import BaseHandler
from mpworkspace.origins import cached_tailnet_identity
from mpworkspace.proxy.settings import default_subport_specs
from mpworkspace.web_apps import WebAppsFile, validate_loopback_upstream

_PROBE_TIMEOUT = 2.0
_TTL_SECONDS = 3.0
_BUILTIN_NAMES = {"bifrost": "Bifrost", "code": "code-server"}


def _health(state: str, status_code: int | None = None, ms: int | None = None, detail: str = "") -> dict[str, Any]:
    return {"state": state, "status_code": status_code, "ms": ms, "detail": detail}


async def _probe(client: httpx.AsyncClient, upstream: str, path: str) -> dict[str, Any]:
    try:
        target = validate_loopback_upstream(upstream) + path
    except ValueError:
        return _health("unknown", detail="Invalid loopback upstream")
    start = time.monotonic()
    try:
        request = httpx.Request("GET", target)
        async with asyncio.timeout(_PROBE_TIMEOUT):
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                code = response.status_code
            finally:
                await response.aclose()
    except (httpx.HTTPError, TimeoutError) as exc:
        return _health("down", ms=round((time.monotonic() - start) * 1000), detail=type(exc).__name__)
    return _health("ok" if code < 400 else "down", code, round((time.monotonic() - start) * 1000))


def _entry(
    slug: str, name: str, description: str, mount: str, *, builtin: bool, dns: str | None, port: int | None,
    relative_url: str | None, pwa: bool, health: dict[str, Any],
) -> dict[str, Any]:
    path = relative_url or "/"
    return {
        "slug": slug, "name": name, "description": description, "mount": mount, "builtin": builtin,
        "relative_url": relative_url, "local_url": f"http://127.0.0.1:{port}{path}" if port else None,
        "tailscale_url": f"https://{dns}:{port}{path}" if dns and port else None, "pwa": pwa, "health": health,
    }


async def _directory(settings: dict[str, Any], snapshot: WebAppsFile, _key: str) -> dict[str, Any]:
    config = settings["workspace_config"]
    base = config.public_port
    builtins = tuple(spec for spec in default_subport_specs(settings.get("workspace_proxy_upstreams")) if not spec.embed_only)
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        identity, *health = await asyncio.gather(
            asyncio.to_thread(cached_tailnet_identity),
            *(_probe(client, app.upstream_url, app.health_path) for app in snapshot.apps),
            *(_probe(client, spec.upstream_url, "/") for spec in builtins),
        )
    dns = identity.dns_name
    entries = [
        _entry(app.slug, app.name, app.description, app.mount, builtin=False, dns=dns,
               port=base + app.port_offset if base is not None and app.port_offset is not None else base,
               relative_url=f"/apps/{app.slug}/" if app.mount == "path" else None, pwa=app.pwa, health=observed)
        for app, observed in zip(snapshot.apps, health)
    ]
    entries.append(_entry("workspace", "Workspace", MSG.message("apps.workspace.description"), "main", builtin=True,
                          dns=dns, port=base, relative_url="/", pwa=True, health=_health("ok", 200, 0)))
    entries.extend(
        _entry(spec.name, _BUILTIN_NAMES.get(spec.name, spec.name), "", "subport", builtin=True, dns=dns,
               port=base + spec.port_offset if base is not None else None, relative_url=None, pwa=False, health=observed)
        for spec, observed in zip(builtins, health[len(snapshot.apps):])
    )
    return {"tailnet_dns": dns, "public_port": base, "apps": entries}


class AppsHandler(BaseHandler):
    """Return the ordered app directory, refreshing on config edits or an explicit fresh request."""

    async def get(self) -> None:
        snapshot = await asyncio.to_thread(self.settings["workspace_web_apps"].reload_if_changed)
        cached = self.settings.get("workspace_app_observation")
        if cached is None or cached[0] is not snapshot:
            source = ObservedSource(partial(_directory, self.settings, snapshot), ttl_seconds=_TTL_SECONDS)
            self.settings["workspace_app_observation"] = snapshot, source
        else:
            _, source = cached
        self.finish((await source.get(force=self.get_query_argument("fresh", "") == "1")).value)
