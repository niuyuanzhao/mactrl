"""Stateless MCP over HTTP: serve one in-process ``MCPServer`` from a workspace route."""

from __future__ import annotations

import json
import logging
from typing import Any

from mcp import types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.streamable_http import check_accept_headers
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError
from pydantic_core import from_json
from tornado import web

_LOG = logging.getLogger(__name__)
_PROTOCOL_VERSIONS = frozenset({"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"})
_DEFAULT_PROTOCOL_VERSION = "2025-03-26"
_JSON_VALUE = TypeAdapter(JsonValue, config=ConfigDict(allow_inf_nan=False))


def load_json(body: bytes | bytearray) -> JsonValue:
    """Parse one request body as strict JSON."""
    # The parser rejects malformed Unicode and non-JSON literals; the adapter rejects exponent overflow.
    return _JSON_VALUE.validate_python(from_json(body, allow_inf_nan=False))


def _dump_mcp(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def mcp_http_handler(base_handler: type[web.RequestHandler], server: MCPServer) -> type[web.RequestHandler]:
    """Build the POST handler answering ``server``'s tools behind ``base_handler``'s access checks.

    ``base_handler`` buffers the request in ``_body``, as the workspace's own base handler does.
    """

    class _Mcp(base_handler):
        def get(self) -> None:
            self.set_header("Allow", "POST, DELETE")
            self.set_status(405)
            self.finish()

        def delete(self) -> None:
            self.set_status(204)
            self.finish()

        def _reply(self, value: dict[str, Any], status: int = 200) -> None:
            self.set_status(status)
            self.set_header("Content-Type", "application/json; charset=utf-8")
            self.finish(json.dumps({"jsonrpc": "2.0", **value}, allow_nan=False))

        def _error(self, code: int, message: str, request_id: str | int | None = None, status: int = 200) -> None:
            self._reply({"id": request_id, "error": {"code": code, "message": message}}, status)

        async def _call(self, params: dict[str, Any]) -> dict[str, Any]:
            try:
                call = types.CallToolRequestParams.model_validate(params, strict=True)
            except ValidationError:
                raise MCPError(code=types.INVALID_PARAMS, message="Invalid tool call parameters") from None
            try:
                result = await server.call_tool(call.name, call.arguments or {})
            except ToolError as exc:
                if isinstance(exc.__cause__, ValidationError):
                    message = "Invalid tool arguments"
                elif isinstance(exc, UnexpectedToolError):
                    _LOG.exception("MCP tool %s failed", call.name)
                    message = "Tool execution failed"
                else:
                    message = str(exc)
                result = types.CallToolResult(content=[types.TextContent(type="text", text=message)], is_error=True)
            return _dump_mcp(result)

        async def post(self) -> None:
            content_type = self.request.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if content_type != "application/json":
                self._error(types.INVALID_REQUEST, "Content-Type must be application/json", status=400)
                return
            try:
                raw = load_json(self._body)
            except (ValueError, RecursionError):
                self._error(types.PARSE_ERROR, "Parse error", status=400)
                return
            try:
                schema = types.JSONRPCNotification if isinstance(raw, dict) and "id" not in raw else types.JSONRPCRequest
                request = schema.model_validate(raw, strict=True)
            except ValidationError:
                self._error(types.INVALID_REQUEST, "Invalid request", status=400)
                return
            request_id = request.id if isinstance(request, types.JSONRPCRequest) else None
            if request.method != "initialize":
                version = self.request.headers.get("MCP-Protocol-Version", _DEFAULT_PROTOCOL_VERSION)
                if version not in _PROTOCOL_VERSIONS:
                    self._error(types.INVALID_REQUEST, "Unsupported MCP-Protocol-Version", request_id, 400)
                    return
            if self.request.headers.get("Accept") and not check_accept_headers(self.request)[0]:
                self._error(types.INVALID_REQUEST, "Client must accept application/json", request_id, 406)
                return
            if isinstance(request, types.JSONRPCNotification):
                self.set_status(202)
                self.finish()
                return
            params = request.params or {}
            match request.method:
                case "initialize":
                    version = params.get("protocolVersion", _DEFAULT_PROTOCOL_VERSION)
                    if not isinstance(version, str):
                        self._error(types.INVALID_PARAMS, "protocolVersion must be a string", request.id, 400)
                        return
                    result = {
                        "protocolVersion": version if version in _PROTOCOL_VERSIONS else _DEFAULT_PROTOCOL_VERSION,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": server.name, "version": "0.2.0"},
                        "instructions": server.instructions or "",
                    }
                case "ping":
                    result = {}
                case "tools/list":
                    result = {"tools": [_dump_mcp(tool) for tool in await server.list_tools()]}
                case "tools/call":
                    try:
                        result = await self._call(params)
                    except MCPError as exc:
                        self._error(exc.error.code, exc.error.message, request.id)
                        return
                case _:
                    self._error(types.METHOD_NOT_FOUND, "Method not found", request.id)
                    return
            self._reply({"id": request.id, "result": result})

    return _Mcp
