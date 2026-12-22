"""User-scope Canvas LMS MCP stdio server (``canvas``), run as ``python -m mpcanvas.mcp_server``.

The token is read inside this process from the private store and never echoed. Read
tools are auto-allowed and write tools are asked for every call through native Claude
Code permission rules (``READ_TOOL_RULES`` / ``WRITE_TOOL_RULES``, applied by the
Claude settings installer). Deliberately not exposed: arbitrary local write paths
(downloads stay under the downloads folder and never overwrite), ``save_to`` on reads,
and sessionless launch URLs (one-time credentials).
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
import inspect
import json
import os
from pathlib import Path
from typing import Any, Final

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mpcore.paths import plugin_state_dir

from .client import CanvasClient, CanvasError
from .manifest import MCP_SERVER_NAME, READ_TOOL_RULES, READ_TOOLS, WRITE_TOOL_RULES, WRITE_TOOLS

SERVER_NAME: Final = MCP_SERVER_NAME
DOWNLOAD_DIR_ENV: Final = "CANVAS_API_DOWNLOAD_DIR"
INSTRUCTIONS: Final = (
    "Managed Canvas LMS API. The API token is held privately outside chat and iCloud. "
    "Never ask the user to paste a Canvas token into chat, never read the token directory, "
    "and never use CANVAS_TOKEN. Read tools (canvas_status, canvas_get, canvas_download_file) "
    "are read-only; downloads land only under the canvas-api downloads folder and never overwrite. "
    "Write tools (canvas_write, canvas_upload_file, canvas_graphql) change Canvas state and need the "
    "user's explicit approval for that exact action. "
    "If a call fails with token-not-configured or 401, ask the user to run "
    "`canvas-api set-token` in their own terminal from any directory (not through chat)."
)

_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
_LOCAL_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
_REMOTE_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


def default_download_root() -> Path:
    """Return ``$CANVAS_API_DOWNLOAD_DIR`` or ``<state_dir>/canvas-api/downloads``."""
    override = (os.environ.get(DOWNLOAD_DIR_ENV) or "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return plugin_state_dir("canvas-api/downloads")


def error_payload(exc: Exception) -> dict[str, Any]:
    """Project an exception into Canvas's structured ``{"ok": False, "code", "error"}`` payload."""
    if isinstance(exc, CanvasError):
        out: dict[str, Any] = {"ok": False, "code": exc.code, "error": str(exc)}
        if exc.status is not None:
            out["status"] = exc.status
        return out
    return {"ok": False, "code": "unexpected_error", "error": f"{type(exc).__name__}: {exc}"}


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _json_tool(server: MCPServer, annotations: ToolAnnotations) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., str]]:
    def decorate(fn: Callable[..., dict[str, Any]]) -> Callable[..., str]:
        @wraps(fn)
        def wrapped(*args: Any, **kwargs: Any) -> str:
            try:
                return _dump(fn(*args, **kwargs))
            except Exception as exc:
                return _dump(error_payload(exc))

        wrapped.__annotations__ = {**getattr(fn, "__annotations__", {}), "return": str}
        wrapped.__signature__ = inspect.signature(fn).replace(return_annotation=str)
        return server.tool(annotations=annotations)(wrapped)

    return decorate


def create_canvas_mcp_server(
    client: CanvasClient | None = None, *, download_root: Path | None = None, name: str = SERVER_NAME,
) -> MCPServer:
    """Build the six-tool Canvas MCP server; tool results are JSON text, failures are ``{"ok": false}`` JSON."""
    canvas = client or CanvasClient()
    root_override = download_root
    server = MCPServer(name=name, instructions=INSTRUCTIONS)

    @_json_tool(server, _READ_ONLY)
    def canvas_status(verify: bool = False) -> dict[str, Any]:
        """Show Canvas API configuration and token fingerprint. Never reveals the token.

        verify=True additionally calls GET /api/v1/users/self to confirm the token still works.
        """
        return canvas.status(verify=bool(verify))

    @_json_tool(server, _READ_ONLY)
    def canvas_get(
        path: str, params: dict[str, Any] | None = None, paginate: bool = False, max_pages: int = 20,
    ) -> dict[str, Any]:
        """Read-only GET to the Canvas REST API. path must start with /api/v1/.

        params: query parameters (lists become repeated params, e.g. {"include[]": ["submission"]}).
        paginate: follow Canvas Link rel="next" pages, up to max_pages.
        """
        return canvas.request("GET", path, params=params, paginate=bool(paginate), max_pages=int(max_pages))

    @_json_tool(server, _LOCAL_WRITE)
    def canvas_download_file(
        dest_name: str, file_id: int | None = None, course_id: int | None = None, url: str | None = None,
    ) -> dict[str, Any]:
        """Download a Canvas file or submission attachment into the canvas-api downloads folder.

        dest_name: a plain file name or a relative sub-path (no leading slash, no "..").
        Provide either file_id (optionally with course_id) or a Canvas download url.
        Refuses to overwrite an existing file. Returns the saved path and sha256 only.
        """
        root = root_override if root_override is not None else default_download_root()
        return canvas.download_file(
            dest_name, file_id=file_id, course_id=course_id, url=url, overwrite=False, within=root,
        )

    @_json_tool(server, _REMOTE_WRITE)
    def canvas_write(
        method: str, path: str, body: dict[str, Any] | None = None, body_format: str = "json",
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """POST, PUT, PATCH or DELETE to the Canvas REST API (path starts with /api/v1/). Needs user approval.

        body_format: "json" (default) or "form" (for bracketed fields such as submission[posted_grade]).
        """
        verb = (method or "").strip().upper()
        if verb not in ("POST", "PUT", "PATCH", "DELETE"):
            raise CanvasError("canvas_write accepts only POST, PUT, PATCH or DELETE", code="bad_method")
        fmt = (body_format or "json").strip().lower()
        if fmt not in ("json", "form"):
            raise CanvasError("body_format must be 'json' or 'form'", code="bad_request")
        return canvas.request(
            verb, path, params=params,
            json_body=body if fmt == "json" and body is not None else None,
            form_body=body if fmt == "form" and body is not None else None,
        )

    @_json_tool(server, _REMOTE_WRITE)
    def canvas_upload_file(
        endpoint: str, local_path: str, name: str | None = None, content_type: str | None = None,
        on_duplicate: str | None = None, parent_folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Canvas three-step file upload (initiate, S3 multipart, confirm). Needs user approval.

        endpoint: an upload initiation path ending in /files, e.g. /api/v1/courses/{id}/files,
        /api/v1/folders/{id}/files, or .../assignments/{id}/submissions/self/files.
        on_duplicate: optional "overwrite" or "rename".
        """
        return canvas.upload_file(
            endpoint, local_path, name=name, content_type=content_type,
            on_duplicate=on_duplicate, parent_folder_id=parent_folder_id,
        )

    @_json_tool(server, _REMOTE_WRITE)
    def canvas_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST a GraphQL query or mutation to /api/graphql (e.g. postAssignmentGrades). Needs user approval."""
        return canvas.graphql(query, variables=variables)

    return server


def main() -> int:
    """Serve the Canvas MCP server over stdio until the client disconnects."""
    create_canvas_mcp_server().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
