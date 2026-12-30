"""Bind the sub-port proxy listeners for the workspace server process."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import socket
import sys
from typing import Any

from tornado import web
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpworkspace.proxy.app import close_subport_proxy_app, create_subport_proxy_app
from mpworkspace.proxy.code_owner import CodeOwnerService
from mpworkspace.proxy.settings import SubPortProxySpec, all_subport_specs

PROXY_MAX_BUFFER_BYTES = 16 * 1024 * 1024
_SERVE_ENTRANCE_HOST = "127.0.0.1"


def _stderr(message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


@dataclass
class SubPortStartup:
    """Started proxy apps, their servers with bound sockets, and (label, address, port) announcements."""

    apps: list[web.Application] = field(default_factory=list)
    servers: list[tuple[HTTPServer, web.Application, list[socket.socket]]] = field(default_factory=list)
    announcements: list[tuple[str, str, int]] = field(default_factory=list)

    async def close(self) -> None:
        """Stop every server, close its sockets, and release every app's outbound client."""
        for server, _, socks in reversed(self.servers):
            server.stop()
            for sock in socks:
                sock.close()
        for app in reversed(self.apps):
            await close_subport_proxy_app(app)
        self.servers.clear()
        self.apps.clear()


def _listen(
    startup: SubPortStartup,
    app: web.Application,
    label: str,
    port: int,
    addresses: Sequence[str],
    *,
    bind: Callable[..., list[socket.socket]],
    warn: Callable[[str], None],
) -> None:
    socks: list[socket.socket] = []
    for address in addresses:
        try:
            bound = bind(port, address=address)
        except OSError as exc:
            # A proxy port that cannot bind costs one panel, never the workspace.
            warn(f"[workspace] binding {address}:{port} ({label}) failed: {exc}")
            continue
        socks.extend(bound)
        startup.announcements.append((label, address, int(bound[0].getsockname()[1])))
    if not socks:
        return
    server = HTTPServer(app, max_buffer_size=PROXY_MAX_BUFFER_BYTES)
    server.add_sockets(socks)
    startup.servers.append((server, app, socks))


async def start_subport_proxies(
    config: Any,
    *,
    bound_port: int,
    ephemeral: bool,
    hosts: Sequence[str],
    serve_offset: int | None,
    code_owner: CodeOwnerService | None,
    auth: Any,
    main_origin: str,
    upstreams: Mapping[str, str] | None = None,
    extra_specs: Sequence[SubPortProxySpec] = (),
    trusted_origins: Iterable[str] | None = None,
    bind: Callable[..., list[socket.socket]] = bind_sockets,
    warn: Callable[[str], None] = _stderr,
) -> SubPortStartup:
    """Bind built-in and declared proxies at their offsets, plus their loopback serve entrances.

    ``hosts`` is the main listen address followed by every ``--extra-host``. A port that fails
    to bind is reported through ``warn`` and skipped; the other listeners still start.
    ``ephemeral`` (main port 0) binds each listener to its own ephemeral port. Settings or
    credential configuration errors propagate after everything started so far is closed.
    """
    startup = SubPortStartup()
    origins = frozenset(trusted_origins) if trusted_origins is not None else None
    try:
        for spec in all_subport_specs(extra_specs, upstreams):
            owner = code_owner if spec.name == "code" else None
            app = create_subport_proxy_app(
                config, spec, code_owner=owner, main_origin=main_origin, auth=auth,
                workspace_port=bound_port, trusted_origins=origins,
            )
            startup.apps.append(app)
            port = 0 if ephemeral else bound_port + spec.port_offset
            _listen(startup, app, f"proxy-{spec.name}", port, hosts, bind=bind, warn=warn)
            if not serve_offset:
                continue
            entrance = create_subport_proxy_app(
                config, spec, code_owner=owner, main_origin=main_origin, auth=auth,
                workspace_port=bound_port, serve_entrance=True, trusted_origins=origins,
                admin_session=app.settings["subport"].admin_session,
            )
            startup.apps.append(entrance)
            entrance_port = 0 if ephemeral else bound_port + spec.serve_offset
            _listen(startup, entrance, f"proxy-{spec.name}-serve", entrance_port, (_SERVE_ENTRANCE_HOST,),
                    bind=bind, warn=warn)
    except BaseException:
        await startup.close()
        raise
    return startup
