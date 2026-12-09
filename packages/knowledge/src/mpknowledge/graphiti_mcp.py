"""Graphiti MCP transport over streamable HTTP using the official MCP client."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class GraphitiToolError(RuntimeError):
    """The Graphiti tool returned an error result or an undecodable payload."""


def _decode(result: Any) -> Mapping[str, Any]:
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        raise GraphitiToolError("Graphiti tool reported an error")
    structured = getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)
    if isinstance(structured, Mapping):
        inner = structured.get("result")
        return inner if isinstance(inner, Mapping) else structured
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            try:
                payload = json.loads(text)
            except ValueError:
                return {"text": text.strip()}
            if isinstance(payload, Mapping):
                return payload
            return {"result": payload}
    raise GraphitiToolError("Graphiti tool returned no payload")


async def _call(endpoint: str, tool: str, args: dict[str, Any], timeout_s: float) -> Mapping[str, Any]:
    async with streamable_http_client(endpoint) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, args, read_timeout_seconds=timeout_s)
    return _decode(result)


def call_graphiti_tool(endpoint: str, tool: str, args: dict[str, Any], /, *, timeout_s: float) -> Mapping[str, Any]:
    """Call one Graphiti MCP tool synchronously (run off the event loop) and return its decoded payload."""
    return asyncio.run(asyncio.wait_for(_call(endpoint, tool, dict(args), timeout_s), timeout_s))
