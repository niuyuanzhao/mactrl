"""Workspace routes for one shared compute service and its stateless MCP transport."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
import os
from pathlib import Path
import re
from typing import Annotated, Any

from mcp import types
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.streamable_http import check_accept_headers
from mcp.shared.exceptions import MCPError
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError
from pydantic_core import from_json
from tornado import web

from mpcore.scoped_fs import open_scoped_root, read_scoped_asset
from mpcompute.mcp_server import INSTRUCTIONS, SERVER_NAME, create_compute_mcp_server
from mpcompute.models import Assumption, ComputeArtifactSpec, ComputeResult
from mpcompute.service import ComputeService

_LOG = logging.getLogger(__name__)
_TIMEOUT = Annotated[float, Field(gt=0, allow_inf_nan=False)]
_FILENAME = re.compile(r"[A-Za-z0-9._-]+\.png")
_OUTPUT_URL = "/api/compute/output/"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PROTOCOL_VERSIONS = frozenset({"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"})
_DEFAULT_PROTOCOL_VERSION = "2025-03-26"
_REGISTER_OPTIONS = {"require_verified", "overwrite", "timeout_s"}
_JSON_VALUE = TypeAdapter(JsonValue, config=ConfigDict(allow_inf_nan=False))


class ComputeSettings(BaseModel):
    """Settings for the bundle-owned compute service and its lazy engine workers."""

    model_config = ConfigDict(extra="forbid")

    root: Path | None = None
    lean_executable: str = "lean"
    lean_sandbox: Path | None = None
    lean_project_roots: tuple[Path, ...] = ()
    sage_bin: str | None = None
    fricas_bin: str | None = None
    python_idle_timeout_s: _TIMEOUT = 300.0
    sage_idle_timeout_s: _TIMEOUT = 600.0


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Inspect(_Body):
    expr: str
    rhs: str = ""
    relation: str = "=="
    assumptions: list[Assumption] = Field(default_factory=list)


class _Quick(_Body):
    latex: str = ""
    ascii: str = ""
    expr: str = ""
    mode: str = "auto"
    assumptions: list[Assumption] = Field(default_factory=list)
    variable: str = ""
    timeout_s: _TIMEOUT = 20.0


class _Eval(_Body):
    code: str
    inputs: dict[str, Any] | None = None
    timeout_s: _TIMEOUT = 20.0
    save_plots: bool = True


class _Verify(_Body):
    lhs: str
    rhs: str
    relation: str = "=="
    assumptions: list[Assumption] = Field(default_factory=list)
    kind: str = "identity"
    variable: str = ""
    cross_check_sage: bool = False
    sage_algorithm: str = "fricas"
    timeout_s: _TIMEOUT = 25.0


class _Matrix(_Body):
    matrix_data: list[list[str | int | float]] = Field(validation_alias="matrix")
    timeout_s: _TIMEOUT = 20.0


class _Sage(_Body):
    code: str
    preparse: bool = True
    inputs: dict[str, Any] | None = None
    timeout_s: _TIMEOUT = 30.0


class _LeanVerify(_Body):
    code: str
    goal: str = ""
    timeout_s: _TIMEOUT = 150.0


class _LeanGoal(_Body):
    code: str
    line: int = Field(ge=0)
    character: int = Field(ge=0)
    timeout_s: _TIMEOUT = 30.0


class _Register(ComputeArtifactSpec, _Body):
    id: str = Field(validation_alias=AliasChoices("artifact_id", "id"))
    require_verified: bool = True
    overwrite: bool = True
    timeout_s: _TIMEOUT = 30.0


class _LibraryCall(_Body):
    artifact_id: str
    inputs: dict[str, Any] | None = None
    timeout_s: _TIMEOUT = 30.0


class _LibraryVerify(_Body):
    artifact_id: str = ""
    timeout_s: _TIMEOUT = 30.0


def _load_json(body: bytes | bytearray) -> JsonValue:
    # The parser rejects malformed Unicode and non-JSON literals; the adapter rejects exponent overflow.
    return _JSON_VALUE.validate_python(from_json(body, allow_inf_nan=False))


def _read_output(root: Path, filename: str) -> bytes:
    if not _FILENAME.fullmatch(filename):
        raise ValueError("Invalid PNG filename")
    root_fd = open_scoped_root(root)
    try:
        data = read_scoped_asset(root_fd, filename)
    finally:
        os.close(root_fd)
    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("Output is not a PNG file")
    return data


def _with_artifact_urls(service: ComputeService, result: ComputeResult, *, always: bool = False) -> dict[str, Any]:
    payload = result.model_dump(mode="json")
    urls = [
        _OUTPUT_URL + path.name
        for item in payload["artifacts"]
        if (path := Path(item)).parent == service.outputs_dir and _FILENAME.fullmatch(path.name)
    ]
    if always or urls:
        payload["artifact_urls"] = urls
    return payload


def _eval_result(service: ComputeService, **kwargs: Any) -> dict[str, Any]:
    return _with_artifact_urls(service, service.evaluate(**kwargs), always=True)


def _library_call_result(service: ComputeService, **kwargs: Any) -> dict[str, Any]:
    return _with_artifact_urls(service, service.library_call(**kwargs), always=False)


def _register(service: ComputeService, **kwargs: Any) -> dict[str, Any]:
    options = {name: kwargs.pop(name) for name in _REGISTER_OPTIONS}
    return service.library_register(kwargs, **options)


def _dump_mcp(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


class ComputeBundle:
    """Own a single service and mount its JSON and MCP routes behind workspace auth."""

    name = "compute"

    def __init__(self, service: ComputeService) -> None:
        self._service = service
        self._mcp_server = create_compute_mcp_server(service)

    @property
    def service(self) -> ComputeService:
        """Return the service shared by both HTTP surfaces."""
        return self._service

    @classmethod
    def from_workspace_config(cls, config: Any) -> ComputeBundle:
        """Build a bundle from the compute settings in the host configuration."""
        bundle_settings = getattr(config, "bundle_settings", None) or {}
        raw = bundle_settings.get(cls.name, {})
        settings = ComputeSettings.model_validate(raw)
        kwargs = settings.model_dump()
        explainer_lean = (bundle_settings.get("explainer") or {}).get("lean") or {}
        if kwargs["lean_sandbox"] is None:
            explainer_sandbox = explainer_lean.get("sandbox_dir")
            if explainer_sandbox:
                kwargs["lean_sandbox"] = Path(str(explainer_sandbox)).expanduser()
            else:
                state_dir = getattr(config, "state_dir", None)
                cache_dir = getattr(config, "cache_dir", None)
                if state_dir is not None:
                    state_sb = Path(state_dir) / "lean-sandbox"
                    cache_sb = Path(cache_dir) / "lean-sandbox" if cache_dir is not None else None
                    kwargs["lean_sandbox"] = (
                        cache_sb
                        if (cache_sb is not None and not state_sb.exists() and cache_sb.exists())
                        else state_sb
                    )
        if "lean_executable" not in settings.model_fields_set and explainer_lean.get("executable"):
            kwargs["lean_executable"] = str(explainer_lean["executable"])
        if "lean_project_roots" not in settings.model_fields_set and explainer_lean.get("project_roots"):
            kwargs["lean_project_roots"] = tuple(Path(str(p)).expanduser() for p in explainer_lean["project_roots"])
        return cls(ComputeService(**kwargs))

    def routes(self, context: Any) -> list[tuple]:
        """Return protected Tornado routes using the host's request handler base."""
        service = self._service
        mcp_server = self._mcp_server
        base = context.base_handler

        class _Api(base):
            def write_error(self, status_code: int, **kwargs: Any) -> None:
                if status_code in (400, 404, 409, 413):
                    self.finish({"ok": False, "error": self._reason})
                else:
                    super().write_error(status_code, **kwargs)

            def _limit(self, default: int) -> int:
                try:
                    limit = int(self.get_query_argument("limit", str(default)))
                except ValueError:
                    limit = -1
                if not 0 <= limit <= (2**63 - 1):
                    raise web.HTTPError(400, reason="limit must be a nonnegative integer")
                return limit

            async def _run_body(self, schema: type[BaseModel], operation: Callable[..., Any]) -> None:
                try:
                    body = schema.model_validate(_load_json(self._body))
                except ValidationError as exc:
                    error = exc.errors(include_input=False, include_context=False, include_url=False)[0]
                    field = ".".join(map(str, error["loc"]))
                    message = f"{field}: {error['msg']}" if field else error["msg"]
                    self.set_status(400)
                    self.finish({"ok": False, "error": message})
                    return
                except (ValueError, RecursionError):
                    raise web.HTTPError(400, reason="Invalid JSON body") from None
                try:
                    result = await asyncio.to_thread(operation, **body.model_dump())
                except FileExistsError:
                    raise web.HTTPError(409, reason="Artifact already exists") from None
                except ValueError:
                    raise web.HTTPError(400, reason="Invalid compute input") from None
                self.finish(result.model_dump(mode="json") if isinstance(result, ComputeResult) else result)

        class _Status(_Api):
            async def get(self) -> None:
                self.finish(await asyncio.to_thread(service.status))

        class _Post(_Api):
            def initialize(self, schema: type[BaseModel], operation: Callable[..., Any]) -> None:
                self._schema = schema
                self._operation = operation

            async def post(self) -> None:
                await self._run_body(self._schema, self._operation)

        class _Library(_Api):
            async def get(self) -> None:
                self.finish(await asyncio.to_thread(
                    service.library_search, self.get_query_argument("q", ""),
                    category=self.get_query_argument("category", ""),
                    engine=self.get_query_argument("engine", ""), tag=self.get_query_argument("tag", ""),
                    limit=self._limit(20),
                ))

        class _LibraryItem(_Api):
            async def get(self, artifact_id: str) -> None:
                try:
                    result = await asyncio.to_thread(service.library_get, artifact_id)
                except ValueError:
                    raise web.HTTPError(400, reason="Invalid artifact ID") from None
                if result is None:
                    raise web.HTTPError(404, reason="Artifact not found")
                self.finish(result)

            async def post(self, action: str) -> None:
                route = library_actions.get(action)
                if route is None:
                    self.set_header("Allow", "GET")
                    self.set_status(405)
                    self.finish({"ok": False, "error": "Method not allowed"})
                    return
                await self._run_body(*route)

        class _Receipts(_Api):
            async def get(self) -> None:
                records = await asyncio.to_thread(
                    service.list_receipts, kind=self.get_query_argument("kind", ""),
                    artifact_id=self.get_query_argument("artifact_id", ""), limit=self._limit(50),
                )
                self.finish({"ok": True, "receipts": [r.model_dump(mode="json") for r in records]})

        class _Receipt(_Api):
            async def get(self, receipt_id: str) -> None:
                record = await asyncio.to_thread(service.get_receipt, receipt_id)
                if record is None:
                    raise web.HTTPError(404, reason="Receipt not found")
                self.finish({"ok": True, "receipt": record.model_dump(mode="json")})

        class _Output(_Api):
            async def get(self, filename: str) -> None:
                try:
                    data = await asyncio.to_thread(_read_output, service.outputs_dir, filename)
                except ValueError:
                    raise web.HTTPError(400, reason="Invalid PNG output") from None
                except (FileNotFoundError, NotADirectoryError):
                    raise web.HTTPError(404, reason="PNG output not found") from None
                self.set_header("Content-Type", "image/png")
                self.finish(data)

        class _Mcp(base):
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
                    result = await mcp_server.call_tool(call.name, call.arguments or {})
                except ToolError as exc:
                    if isinstance(exc.__cause__, ValidationError):
                        message = "Invalid tool arguments"
                    elif isinstance(exc, UnexpectedToolError):
                        _LOG.exception("Compute tool failed")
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
                    raw = _load_json(self._body)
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
                            "serverInfo": {"name": SERVER_NAME, "version": "0.2.0"},
                            "instructions": INSTRUCTIONS,
                        }
                    case "ping":
                        result = {}
                    case "tools/list":
                        result = {"tools": [_dump_mcp(tool) for tool in await mcp_server.list_tools()]}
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

        library_actions = {
            "register": (_Register, lambda **kwargs: _register(service, **kwargs)),
            "call": (_LibraryCall, lambda **kwargs: _library_call_result(service, **kwargs)),
            "verify": (_LibraryVerify, service.library_verify),
        }
        posts = (
            ("inspect", _Inspect, service.inspect),
            ("quick", _Quick, service.quick_compute),
            ("eval", _Eval, lambda **kwargs: _eval_result(service, **kwargs)),
            ("verify", _Verify, service.verify_claim),
            ("matrix", _Matrix, service.analyze_matrix),
            ("sage", _Sage, service.run_sage),
            ("lean/verify", _LeanVerify, service.lean_verify),
            ("lean/goal", _LeanGoal, service.lean_goal),
        )
        return [
            (r"/api/compute/status", _Status),
            *((f"/api/compute/{path}", _Post, {"schema": schema, "operation": op}) for path, schema, op in posts),
            (r"/api/compute/library", _Library),
            (r"/api/compute/library/([A-Za-z0-9._-]+)", _LibraryItem),
            (r"/api/compute/receipts", _Receipts),
            (r"/api/compute/receipts/([A-Za-z0-9_-]+)", _Receipt),
            (rf"{_OUTPUT_URL}([^/]+)", _Output),
            (r"/mcp/compute/?", _Mcp),
        ]

    def close(self) -> None:
        """Close the library and terminate the shared engine workers."""
        self._service.close()


__all__ = ["ComputeBundle", "ComputeSettings"]
