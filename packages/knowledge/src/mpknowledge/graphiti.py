"""Bounded queries and episode writes against a remote Graphiti MCP service."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from threading import TIMEOUT_MAX, BoundedSemaphore, Thread
from typing import Any, Literal, Protocol

from mpcore.http_guard import EgressPolicy, ResolverFn, validate_egress_url

__all__ = ["GraphitiAdapter", "MemoryPort", "MemoryQueryResult"]

_Kind = Literal["facts", "nodes"]
_Error = Literal[
    "invalid_query", "egress_denied", "deadline_exceeded", "transport_error", "remote_error", "invalid_response",
]


class _Transport(Protocol):
    def __call__(
        self, endpoint: str, tool: str, args: dict[str, Any], /, *, timeout_s: float,
    ) -> Mapping[str, Any]: ...

# The kind also names the expected collection in the decoded tool payload.
_OPERATIONS = {
    "facts": ("search_memory_facts", "max_facts"),
    "nodes": ("search_nodes", "max_nodes"),
}
_MAX_QUERY_CHARS = 500
_MAX_ITEMS = 100
_REQUEST_SLOTS = BoundedSemaphore(4)


def _bounded_request(run: Callable[[], MemoryQueryResult], deadline: float) -> MemoryQueryResult:
    slots = _REQUEST_SLOTS
    if time.monotonic() >= deadline or not slots.acquire(blocking=False):
        raise TimeoutError
    future: Future[MemoryQueryResult] = Future()

    def worker() -> None:
        try:
            result = run()
        except BaseException as exc:
            slots.release()
            future.set_exception(exc)
        else:
            slots.release()
            future.set_result(result)

    # Blocking DNS and synchronous transports cannot be forcibly canceled.
    # Keep the permit until work ends, without queueing or joining at shutdown.
    try:
        Thread(target=worker, name="graphiti-request", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    return future.result(timeout=max(0.0, deadline - time.monotonic()))


@dataclass(frozen=True)
class MemoryQueryResult:
    """A bounded result; a successful empty result is not degraded."""

    items: tuple[dict[str, Any], ...]
    degraded: bool
    error: _Error | None


class MemoryPort(Protocol):
    """Read-only memory retrieval; no graph mutation operations are exposed."""

    def query(self, kind: _Kind, query: str, *, limit: int = 10) -> MemoryQueryResult: ...


def _decode_result(payload: object, key: _Kind, limit: int) -> MemoryQueryResult:
    if not isinstance(payload, Mapping):
        return MemoryQueryResult((), True, "invalid_response")
    is_error = payload.get("isError", False)
    success = payload.get("success", True)
    if payload.get("error") is not None or is_error is True or success is False:
        return MemoryQueryResult((), True, "remote_error")
    if is_error is not False or success is not True:
        return MemoryQueryResult((), True, "invalid_response")
    rows = payload.get(key)
    if not isinstance(rows, list) or any(
        not isinstance(row, Mapping) or any(not isinstance(field, str) for field in row)
        for row in rows
    ):
        return MemoryQueryResult((), True, "invalid_response")
    return MemoryQueryResult(tuple(dict(row) for row in rows[:limit]), False, None)


class GraphitiAdapter:
    """Adapt bounded, synchronous Graphiti queries to the memory port.

    The injected transport is trusted to call only the supplied endpoint and
    tool, respect its configured graph scope, enforce the provided remaining
    wall-clock budget and its own response size cap, and reject redirects.
    It must enforce destination policy
    at connection time: preflight URL validation does not pin DNS or constrain
    proxies. The transport owns HTTP/MCP framing and returns the decoded tool
    payload (not a JSON-RPC, SSE, or MCP content envelope). On success the
    payload has a list at `facts` or `nodes` as requested, possibly empty.
    Preserve failures with `isError: true`, `success: false`, a non-null
    `error`, or an exception; never normalize a failure to an empty list.
    The adapter bounds caller wait; timed-out calls may retain a worker until
    the resolver or transport returns. Run queries off an async event loop.
    """

    def __init__(
        self,
        endpoint: str,
        *,
        transport: _Transport,
        policy: EgressPolicy | None = None,
        resolver: ResolverFn | None = None,
        timeout_s: float = 5.0,
        group_id: str | None = None,
    ) -> None:
        if type(timeout_s) not in (int, float) or not (0 < timeout_s <= TIMEOUT_MAX):
            raise ValueError("Graphiti timeout must be a positive finite number within thread wait limits")
        self._endpoint = endpoint
        self._transport = transport
        self._policy = policy
        self._resolver = resolver
        self._timeout_s = timeout_s
        self._group_id = group_id

    def query(self, kind: _Kind, query: str, *, limit: int = 10) -> MemoryQueryResult:
        """Fetch facts or nodes under one DNS and exchange deadline."""
        deadline = time.monotonic() + self._timeout_s
        if not isinstance(kind, str) or kind not in _OPERATIONS or type(limit) is not int or limit < 1:
            return MemoryQueryResult((), True, "invalid_query")
        text = query[:_MAX_QUERY_CHARS] if isinstance(query, str) else ""
        if not text.strip():
            return MemoryQueryResult((), True, "invalid_query")
        bound = min(limit, _MAX_ITEMS)
        expired = MemoryQueryResult((), True, "deadline_exceeded")

        def request() -> MemoryQueryResult:
            if time.monotonic() >= deadline:
                return expired
            try:
                allowed, _ = validate_egress_url(self._endpoint, policy=self._policy, resolver=self._resolver)
            except Exception:
                allowed = False
            tool, limit_arg = _OPERATIONS[kind]
            arguments: dict[str, Any] = {"query": text, limit_arg: bound}
            if self._group_id:
                arguments["group_ids"] = [self._group_id]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return expired
            if not allowed:
                return MemoryQueryResult((), True, "egress_denied")
            try:
                payload = self._transport(self._endpoint, tool, arguments, timeout_s=remaining)
            except Exception:
                return MemoryQueryResult((), True, "transport_error")
            if time.monotonic() >= deadline:
                return expired
            try:
                return _decode_result(payload, kind, bound)
            except Exception:
                return MemoryQueryResult((), True, "invalid_response")

        try:
            result = _bounded_request(request, deadline)
        except TimeoutError:
            return expired
        except Exception:
            return MemoryQueryResult((), True, "transport_error")
        return expired if time.monotonic() >= deadline else result

    def add_episode(self, name: str, body: str, *, source: str = "text", source_description: str = "") -> bool:
        """Send one episode (``add_memory``) under bounded timeout; offline/errors return False safely."""
        if not isinstance(body, str) or not body.strip():
            return False
        deadline = time.monotonic() + self._timeout_s
        arguments: dict[str, Any] = {
            "name": name[:160], "episode_body": body[:16000], "source": source,
            "source_description": source_description[:300],
        }
        if self._group_id:
            arguments["group_id"] = self._group_id

        def send() -> MemoryQueryResult:
            if time.monotonic() >= deadline:
                return MemoryQueryResult((), True, "deadline_exceeded")
            try:
                allowed, _ = validate_egress_url(self._endpoint, policy=self._policy, resolver=self._resolver)
            except Exception:
                allowed = False
            if not allowed:
                return MemoryQueryResult((), True, "egress_denied")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return MemoryQueryResult((), True, "deadline_exceeded")
            try:
                payload = self._transport(self._endpoint, "add_memory", arguments, timeout_s=remaining)
            except Exception:
                return MemoryQueryResult((), True, "transport_error")
            if not isinstance(payload, Mapping):
                return MemoryQueryResult((), True, "invalid_response")
            if payload.get("isError") is True or payload.get("success") is False or payload.get("error") is not None:
                return MemoryQueryResult((), True, "remote_error")
            return MemoryQueryResult((), False, None)

        try:
            res = _bounded_request(send, deadline)
        except Exception:
            return False
        return not res.degraded
