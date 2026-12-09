"""Bounded JSON client for the gateway admin surface and other loopback status endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any

import httpx

ClientFactory = Callable[[], httpx.AsyncClient]

_POOL_LIMITS = httpx.Limits(max_connections=16, max_keepalive_connections=8)


def default_client_factory() -> httpx.AsyncClient:
    """Return a pooled client that never follows redirects or reads proxy settings from the environment."""
    return httpx.AsyncClient(follow_redirects=False, trust_env=False, limits=_POOL_LIMITS)


@dataclass(frozen=True)
class RawResponse:
    """Status, headers and body of one upstream response, or a transport failure kind."""

    status: int | None
    body: bytes = b""
    headers: Mapping[str, str] | None = None
    failure: str | None = None


class AdminClient:
    """Issue bounded requests against one base URL without forwarding client headers or addresses."""

    def __init__(self, base_url: str, *, client_factory: ClientFactory = default_client_factory) -> None:
        self._base = base_url.rstrip("/")
        self._factory = client_factory
        self._pooled = client_factory is default_client_factory
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    @property
    def base_url(self) -> str:
        """Return the normalized upstream base URL."""
        return self._base

    def _get_pooled_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        client = self._client
        if client is None or client.is_closed or self._client_loop is not loop:
            self._close_client_best_effort(client, self._client_loop)
            client = self._factory()
            self._client = client
            self._client_loop = loop
        return client

    @staticmethod
    def _close_client_best_effort(
        client: httpx.AsyncClient | None,
        client_loop: asyncio.AbstractEventLoop | None,
    ) -> None:
        if client is None or client.is_closed:
            return
        if client_loop is not None and not client_loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is client_loop:
                task = client_loop.create_task(client.aclose())
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
                return
            try:
                client_loop.call_soon_threadsafe(
                    lambda c=client, lp=client_loop: (
                        lp.create_task(c.aclose()).add_done_callback(
                            lambda t: None if t.cancelled() else t.exception()
                        )
                        if not c.is_closed and not lp.is_closed()
                        else None
                    )
                )
                return
            except RuntimeError:
                pass
        # Loop is already closed or unreachable; detach so transport resources are not held by us.

    async def aclose(self) -> None:
        """Close the shared pooled client if one was created on the current event loop."""
        client, client_loop = self._client, self._client_loop
        self._client = None
        self._client_loop = None
        if client is None or client.is_closed:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if client_loop is None or client_loop is running:
            await client.aclose()
        else:
            self._close_client_best_effort(client, client_loop)

    def close(self) -> None:
        """Best-effort synchronous cleanup for shutdown paths."""
        client, client_loop = self._client, self._client_loop
        self._client = None
        self._client_loop = None
        self._close_client_best_effort(client, client_loop)

    async def _send(
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        payload: Any,
        headers: dict[str, str],
        timeout: httpx.Timeout,
    ) -> httpx.Response:
        if payload is None:
            return await client.get(self._base + path, headers=headers, timeout=timeout)
        headers["Content-Type"] = "application/json"
        return await client.post(
            self._base + path,
            content=json.dumps(payload).encode("utf-8"),
            headers=headers,
            timeout=timeout,
        )

    async def request(
        self,
        path: str,
        *,
        payload: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
        connect_timeout: float | None = None,
    ) -> RawResponse:
        """Send GET (or POST JSON when payload is given) and report `timeout`/`unreachable` transport failures."""
        connect = min(5.0, timeout) if connect_timeout is None else connect_timeout
        limits = httpx.Timeout(timeout, connect=connect)
        send_headers = dict(headers or {})
        try:
            if self._pooled:
                client = self._get_pooled_client()
                resp = await self._send(client, path, payload=payload, headers=send_headers, timeout=limits)
            else:
                async with self._factory() as client:
                    resp = await self._send(client, path, payload=payload, headers=send_headers, timeout=limits)
        except httpx.TimeoutException:
            return RawResponse(None, failure="timeout")
        except httpx.HTTPError:
            return RawResponse(None, failure="unreachable")
        return RawResponse(resp.status_code, resp.content, dict(resp.headers))

    async def json_request(
        self, path: str, *, payload: Any = None, timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        """Return `(status, object)`; transport failure is `(503, upstream_unreachable)` and a non-object 200 is `bad_response`."""
        raw = await self.request(path, payload=payload, timeout=timeout)
        if raw.status is None:
            return 503, {"error": "upstream_unreachable"}
        try:
            doc = json.loads(raw.body)
        except (ValueError, RecursionError):
            doc = None
        if isinstance(doc, dict):
            return raw.status, doc
        if raw.status == 200:
            return 503, {"error": "bad_response"}
        return raw.status, {}
