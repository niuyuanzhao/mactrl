"""Gemini Web feature tools as a local MCP stdio server (``gemini-web``), run as ``gemini-web-mcp``.

Proxies the built-in MCP endpoint of the local Gemini-Web2API bridge: web search, Deep
Research, and image, music and video generation. The bridge key is read per call from the
bridge's 0600 ``.env`` and never echoed. Generated media and long text never enter the
client's context: images, audio, video and any text longer than ``INLINE_TEXT_LIMIT`` are
written under a standalone output directory and the result carries their paths (long text
keeps a short head). Reference images may be given as local file paths, which the server
inlines, so their bytes never pass through the client either. Filing results into a knowledge
base is left to whoever reads them.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
from typing import Any, Final, Protocol
from urllib.parse import unquote, urlsplit

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.paths import plugin_state_dir

SERVER_NAME: Final = "gemini-web"
URL_ENV: Final = "GEMINI_WEB_MCP_URL"
OUTPUT_DIR_ENV: Final = "GEMINI_WEB_MCP_OUTPUT_DIR"
DEFAULT_URL: Final = "http://127.0.0.1:8007/mcp"
INLINE_TEXT_LIMIT: Final = 8000
HEAD_CHARS: Final = 2000
CALL_TIMEOUT_S: Final = 900.0
INSTRUCTIONS: Final = (
    "Gemini Web feature tools through the local Gemini Web bridge: web search, Deep Research, and image, "
    "music and video generation. Generated media and long reports are saved as files in a standalone output "
    "folder; results give their paths, and long text keeps a short head. Read a saved file when its full "
    "content is needed. Filing results anywhere else (for example a knowledge base) is up to the caller."
)
TOOL_NOTE: Final = (
    " In this server, attached media and text longer than {limit} characters are saved to local files "
    "under {root} and the result gives their paths instead of the content."
)
LOCAL_MEDIA_FIELDS: Final = ("image_url", "image_urls")
LOCAL_MEDIA_LIMIT: Final = 20 * 1024 * 1024
LOCAL_MEDIA_NOTE: Final = (
    " An absolute local file path (or file:// URL) is also accepted, for example a file saved by this server;"
    " the server inlines it."
)
_SLUG = re.compile(r"[^A-Za-z0-9_-]+")


def output_root(env: Mapping[str, str] | None = None) -> Path:
    """Return ``$GEMINI_WEB_MCP_OUTPUT_DIR`` or ``<state_dir>/gemini-web/outputs``."""
    source = os.environ if env is None else env
    override = (source.get(OUTPUT_DIR_ENV) or "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return plugin_state_dir("gemini-web/outputs", env=source)


def upstream_url(env: Mapping[str, str] | None = None) -> str:
    """Return ``$GEMINI_WEB_MCP_URL`` or the bridge's loopback MCP endpoint."""
    source = os.environ if env is None else env
    return (source.get(URL_ENV) or "").strip() or DEFAULT_URL


def bridge_key_ref(env: Mapping[str, str] | None = None) -> SecretRef:
    """Reference to the bridge's ``PROXY_API_KEY`` in its 0600 ``.env`` under the containers state dir."""
    location = plugin_state_dir("containers/gemini-web2api", env=os.environ if env is None else env) / ".env"
    return SecretRef(name="gemini-web-proxy-key", source="dotenv_key", location=str(location),
                     key="PROXY_API_KEY", require_mode_0600=True)


class OutputStore:
    """Write tool outputs under ``root/<date>/`` with unique, never-overwritten file names."""

    def __init__(self, root: Path, *, clock: Callable[[], datetime] = datetime.now) -> None:
        self.root = root
        self._clock = clock

    def save_bytes(self, data: bytes, mime_type: str | None, tool: str) -> Path:
        """Store binary output; the extension follows the MIME type (``.bin`` when unknown)."""
        ext = (mimetypes.guess_extension((mime_type or "").split(";")[0].strip()) or ".bin") if mime_type else ".bin"
        return self._write(data, tool, ext)

    def save_text(self, text: str, tool: str) -> Path:
        """Store long text as Markdown."""
        return self._write(text.encode("utf-8"), tool, ".md")

    def _write(self, data: bytes, tool: str, ext: str) -> Path:
        now = self._clock()
        directory = self.root / now.strftime("%Y-%m-%d")
        directory.mkdir(parents=True, exist_ok=True)
        stem = f"{now.strftime('%H%M%S')}-{_SLUG.sub('-', tool).strip('-') or 'output'}"
        for index in range(1, 10_000):
            path = directory / f"{stem}-{index}{ext}"
            try:
                with path.open("xb") as handle:
                    handle.write(data)
            except FileExistsError:
                continue
            return path
        raise OSError(f"no free output name for {stem} in {directory}")


def localize_result(result: Any, tool: str, store: OutputStore) -> Any:
    """Replace media blocks and long text in a CallToolResult with saved-file references."""
    from mcp import types

    if not isinstance(result, types.CallToolResult):
        return result
    changed = False
    content: list[Any] = []
    for block in result.content:
        replacement = _localize_block(block, tool, store, types)
        changed |= replacement is not block
        content.append(replacement)
    structured = result.structured_content
    if structured is not None and len(json.dumps(structured, ensure_ascii=False, default=str)) > INLINE_TEXT_LIMIT:
        structured, changed = None, True
    if not changed:
        return result
    return result.model_copy(update={"content": content, "structured_content": structured})


def _localize_block(block: Any, tool: str, store: OutputStore, types: Any) -> Any:
    if isinstance(block, (types.ImageContent, types.AudioContent)):
        return _saved_media(block.data, block.mime_type, tool, store, types)
    if isinstance(block, types.EmbeddedResource):
        inner = block.resource
        if isinstance(inner, types.BlobResourceContents):
            return _saved_media(inner.blob, inner.mime_type, tool, store, types)
        if isinstance(inner, types.TextResourceContents) and len(inner.text) > INLINE_TEXT_LIMIT:
            return _saved_text(inner.text, tool, store, types)
        return block
    if isinstance(block, types.TextContent) and len(block.text) > INLINE_TEXT_LIMIT:
        return _saved_text(block.text, tool, store, types)
    return block


def _saved_media(data: str, mime_type: str | None, tool: str, store: OutputStore, types: Any) -> Any:
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return types.TextContent(type="text", text="Dropped an attachment that was not valid base64.")
    path = store.save_bytes(raw, mime_type, tool)
    return types.TextContent(type="text", text=f"Saved {mime_type or 'binary'} ({len(raw)} bytes): {path}")


def _saved_text(text: str, tool: str, store: OutputStore, types: Any) -> Any:
    path = store.save_text(text, tool)
    head = text[:HEAD_CHARS].rstrip()
    return types.TextContent(type="text", text=f"{head}\n\n[Full text ({len(text)} characters) saved to {path}]")


def describe_tools(tools: list[Any], root: Path) -> list[Any]:
    """Keep upstream names and schemas; append how this server returns media and long text, and note
    that the reference-image fields also take local paths."""
    note = TOOL_NOTE.format(limit=INLINE_TEXT_LIMIT, root=root)
    return [tool.model_copy(update={"description": (tool.description or "").rstrip() + note,
                                    "input_schema": _note_local_media(tool.input_schema)}) for tool in tools]


def _note_local_media(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or not any(field in properties for field in LOCAL_MEDIA_FIELDS):
        return schema
    updated = dict(properties)
    for field in LOCAL_MEDIA_FIELDS:
        if isinstance(updated.get(field), dict):
            prop = dict(updated[field])
            prop["description"] = (prop.get("description") or "").rstrip() + LOCAL_MEDIA_NOTE
            updated[field] = prop
    return {**schema, "properties": updated}


class LocalMediaError(ValueError):
    """A local path in a reference-image field cannot be inlined."""


def inline_local_media(arguments: dict[str, Any] | None, *, limit: int = LOCAL_MEDIA_LIMIT) -> dict[str, Any] | None:
    """Return the arguments with local paths in the reference-image fields replaced by ``data:`` URLs.

    Only ``LOCAL_MEDIA_FIELDS`` are read; ``http(s)``/``data:`` URLs and every other argument pass
    through unchanged. A path that is missing, not an image or larger than ``limit`` raises
    ``LocalMediaError`` instead of being sent upstream.
    """
    if not arguments or not any(field in arguments for field in LOCAL_MEDIA_FIELDS):
        return arguments
    updated = dict(arguments)
    for field in LOCAL_MEDIA_FIELDS:
        value = updated.get(field)
        if isinstance(value, str):
            updated[field] = _inline_image(value, limit)
        elif isinstance(value, list):
            updated[field] = [_inline_image(item, limit) if isinstance(item, str) else item for item in value]
    return updated


def _inline_image(value: str, limit: int) -> str:
    if value.startswith("file://"):
        path = Path(unquote(urlsplit(value).path))
    elif value.startswith(("/", "~")):
        path = Path(os.path.expanduser(value))
    else:
        return value
    if not path.is_file():
        raise LocalMediaError(f"Local image not found: {path}")
    size = path.stat().st_size
    if size > limit:
        raise LocalMediaError(f"Local image is too large ({size} bytes, limit {limit}): {path}")
    mime_type = mimetypes.guess_type(path.name)[0] or ""
    if not mime_type.startswith("image/"):
        raise LocalMediaError(f"Not an image file: {path}")
    return f"data:{mime_type};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


class Upstream(Protocol):
    """Source of the bridge's tools; ``HttpUpstream`` in production, fakes in tests."""

    async def list_tools(self) -> list[Any]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any] | None) -> Any: ...


class BridgeError(RuntimeError):
    """Bridge unavailable or misconfigured; the message never contains the key."""


@dataclass
class HttpUpstream:
    """The bridge's Streamable HTTP MCP endpoint; one short-lived session per request."""

    url: str
    key_ref: SecretRef
    broker: CredentialBroker
    timeout_s: float = CALL_TIMEOUT_S

    async def list_tools(self) -> list[Any]:
        """List the bridge's tools."""
        return (await self._request(lambda session: session.list_tools())).tools

    async def call_tool(self, name: str, arguments: dict[str, Any] | None) -> Any:
        """Call one bridge tool and return its raw result."""
        return await self._request(lambda session: session.call_tool(name, arguments,
                                                                       read_timeout_seconds=self.timeout_s))

    async def _request(self, action: Callable[[Any], Any]) -> Any:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        secret = await asyncio.to_thread(self.broker.resolve, self.key_ref)
        if secret is None:
            raise BridgeError(f"Gemini Web bridge key is missing ({self.key_ref.key} in {self.key_ref.location}).")
        headers = {"Authorization": f"Bearer {secret.reveal()}"}
        timeout = httpx2.Timeout(self.timeout_s, connect=10.0)
        try:
            async with httpx2.AsyncClient(headers=headers, timeout=timeout) as client:
                async with streamable_http_client(self.url, http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        return await action(session)
        except BridgeError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failures surface as one bridge error
            raise BridgeError(f"Gemini Web bridge is unreachable at {self.url} ({type(exc).__name__}).") from None


class GeminiWebProxy:
    """Bridge tools with local output handling; transport-independent so tests can drive it."""

    def __init__(self, upstream: Upstream, store: OutputStore) -> None:
        self.upstream = upstream
        self.store = store
        self._tools: list[Any] | None = None

    async def list_tools(self) -> list[Any]:
        """Bridge tools with the output note; cached after the first successful listing."""
        if self._tools is None:
            self._tools = describe_tools(await self.upstream.list_tools(), self.store.root)
        return self._tools

    async def call_tool(self, name: str, arguments: dict[str, Any] | None) -> Any:
        """Forward one call with local reference images inlined; media and long text come back as
        saved-file references."""
        from mcp import types

        try:
            forwarded = await asyncio.to_thread(inline_local_media, arguments)
            result = await self.upstream.call_tool(name, forwarded)
        except (BridgeError, LocalMediaError) as exc:
            return types.CallToolResult(content=[types.TextContent(type="text", text=str(exc))], is_error=True)
        return await asyncio.to_thread(localize_result, result, name, self.store)


async def serve(proxy: GeminiWebProxy | None = None) -> None:
    """Run the stdio MCP server until the client disconnects."""
    from mcp import types
    from mcp.server.lowlevel.server import Server
    from mcp.server.stdio import stdio_server

    active = proxy or GeminiWebProxy(HttpUpstream(upstream_url(), bridge_key_ref(), CredentialBroker()),
                                     OutputStore(output_root()))

    async def list_tools(ctx: Any, params: Any) -> Any:
        try:
            return types.ListToolsResult(tools=await active.list_tools())
        except BridgeError as exc:
            print(f"{SERVER_NAME}: {exc}", file=sys.stderr)
            return types.ListToolsResult(tools=[])

    async def call_tool(ctx: Any, params: Any) -> Any:
        return await active.call_tool(params.name, params.arguments)

    server = Server(SERVER_NAME, instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main() -> int:
    """Console entry point ``gemini-web-mcp``."""
    asyncio.run(serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
