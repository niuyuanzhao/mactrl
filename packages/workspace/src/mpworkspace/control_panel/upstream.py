"""Bounded JSON client for the gateway admin surface and other loopback status endpoints."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any

import httpx

ClientFactory = Callable[[], httpx.AsyncClient]


def default_client_factory() -> httpx.AsyncClient:
    """Return a short-lived client that never follows redirects or reads proxy settings from the environment."""
    return httpx.AsyncClient(follow_redirects=False, trust_env=False)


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

    @property
    def base_url(self) -> str:
        """Return the normalized upstream base URL."""
        return self._base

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
            async with self._factory() as client:
                if payload is None:
                    resp = await client.get(self._base + path, headers=send_headers, timeout=limits)
                else:
                    send_headers["Content-Type"] = "application/json"
                    resp = await client.post(
                        self._base + path, content=json.dumps(payload).encode("utf-8"),
                        headers=send_headers, timeout=limits,
                    )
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
