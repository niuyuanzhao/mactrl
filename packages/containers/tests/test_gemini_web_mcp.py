"""Gemini Web MCP proxy: media and long text leave the result as saved files; the key never leaks."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import os
from pathlib import Path

from mcp import types
import pytest

from mpcore.credentials import CredentialBroker, SecretRef
from mpcontainers import gemini_web_mcp as gw

_PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
_AUDIO = bytes(range(255, 0, -1))


def _store(tmp_path: Path) -> gw.OutputStore:
    return gw.OutputStore(tmp_path / "out", clock=lambda: datetime(2026, 12, 19, 7, 30, 5))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_media_blocks_are_saved_and_replaced_by_paths(tmp_path):
    store = _store(tmp_path)
    result = types.CallToolResult(content=[
        types.TextContent(type="text", text="Here is the image."),
        types.ImageContent(type="image", data=_b64(_PNG), mime_type="image/png"),
        types.AudioContent(type="audio", data=_b64(_AUDIO), mime_type="audio/mpeg"),
    ])
    out = gw.localize_result(result, "generate_image", store)
    assert out.content[0].text == "Here is the image."
    saved = [Path(block.text.rsplit(": ", 1)[1]) for block in out.content[1:]]
    assert [p.read_bytes() for p in saved] == [_PNG, _AUDIO]
    assert [p.suffix for p in saved] == [".png", ".mp3"]
    assert all(p.parent == tmp_path / "out" / "2026-12-19" for p in saved)
    assert all(isinstance(block, types.TextContent) for block in out.content)
    assert _b64(_PNG) not in str(out.model_dump())


def test_long_text_is_saved_with_a_head_and_short_text_passes_through(tmp_path):
    store = _store(tmp_path)
    report = "# Report\n" + "x" * (gw.INLINE_TEXT_LIMIT + 500)
    short = types.CallToolResult(content=[types.TextContent(type="text", text="status: running")])
    assert gw.localize_result(short, "get_deep_research", store) is short
    out = gw.localize_result(types.CallToolResult(content=[types.TextContent(type="text", text=report)]),
                             "get_deep_research", store)
    text = out.content[0].text
    path = Path(text.rsplit("saved to ", 1)[1].rstrip("]"))
    assert path.read_text(encoding="utf-8") == report and path.suffix == ".md"
    assert text.startswith(report[:gw.HEAD_CHARS]) and len(text) < gw.HEAD_CHARS + 400
    assert f"({len(report)} characters)" in text


def test_embedded_blob_resource_is_saved_and_names_never_overwrite(tmp_path):
    store = _store(tmp_path)
    blob = types.EmbeddedResource(type="resource", resource=types.BlobResourceContents(
        uri="file:///video.mp4", mime_type="video/mp4", blob=_b64(b"video-bytes")))
    first = gw.localize_result(types.CallToolResult(content=[blob]), "get_video_status", store)
    second = gw.localize_result(types.CallToolResult(content=[blob]), "get_video_status", store)
    paths = [Path(r.content[0].text.rsplit(": ", 1)[1]) for r in (first, second)]
    assert paths[0] != paths[1] and all(p.read_bytes() == b"video-bytes" for p in paths)
    assert {p.name for p in paths} == {"073005-get_video_status-1.mp4", "073005-get_video_status-2.mp4"}


def test_invalid_base64_is_dropped_not_written(tmp_path):
    store = _store(tmp_path)
    out = gw.localize_result(types.CallToolResult(content=[
        types.ImageContent(type="image", data="not base64!!", mime_type="image/png")]), "generate_image", store)
    assert "not valid base64" in out.content[0].text and not (tmp_path / "out").exists()


def test_large_structured_content_is_dropped_small_is_kept(tmp_path):
    store = _store(tmp_path)
    small = types.CallToolResult(content=[], structured_content={"id": "r1"})
    assert gw.localize_result(small, "start_deep_research", store) is small
    big = types.CallToolResult(content=[], structured_content={"blob": "y" * (gw.INLINE_TEXT_LIMIT + 1)})
    assert gw.localize_result(big, "get_deep_research", store).structured_content is None


def test_tool_descriptions_note_local_files_and_keep_names_and_schemas(tmp_path):
    tool = types.Tool(name="generate_image", description="Generate an image.",
                      input_schema={"type": "object", "properties": {"prompt": {"type": "string"}}})
    described, = gw.describe_tools([tool], tmp_path / "out")
    assert described.name == "generate_image" and described.input_schema == tool.input_schema
    assert described.description.startswith("Generate an image.") and str(tmp_path / "out") in described.description


class _FakeUpstream:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    async def list_tools(self):
        return [types.Tool(name="web_search", description="Search.", input_schema={"type": "object"})]

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.error:
            raise self.error
        return self.result


def test_proxy_forwards_calls_and_turns_bridge_errors_into_error_results(tmp_path):
    store = _store(tmp_path)
    ok = _FakeUpstream(types.CallToolResult(content=[types.TextContent(type="text", text="answer")]))
    proxy = gw.GeminiWebProxy(ok, store)
    result = asyncio.run(proxy.call_tool("web_search", {"query": "q"}))
    assert result.content[0].text == "answer" and ok.calls == [("web_search", {"query": "q"})]
    assert [t.name for t in asyncio.run(proxy.list_tools())] == ["web_search"]
    failing = gw.GeminiWebProxy(_FakeUpstream(error=gw.BridgeError("Gemini Web bridge is unreachable.")), store)
    error = asyncio.run(failing.call_tool("web_search", {}))
    assert error.is_error and "unreachable" in error.content[0].text


def _key_ref(path: Path) -> SecretRef:
    return SecretRef(name="t", source="dotenv_key", location=str(path), key="PROXY_API_KEY", require_mode_0600=True)


def test_missing_key_fails_closed_without_contacting_the_bridge(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ADMIN_PASSWORD=x\n")
    os.chmod(env, 0o600)
    upstream = gw.HttpUpstream("http://127.0.0.1:9/mcp", _key_ref(env), CredentialBroker())
    with pytest.raises(gw.BridgeError, match="key is missing"):
        asyncio.run(upstream.call_tool("web_search", {}))


def test_unreachable_bridge_error_never_contains_the_key(tmp_path):
    secret = "k-" + "s3cr3t" * 6
    env = tmp_path / ".env"
    env.write_text(f"PROXY_API_KEY={secret}\n")
    os.chmod(env, 0o600)
    upstream = gw.HttpUpstream("http://127.0.0.1:9/mcp", _key_ref(env), CredentialBroker(), timeout_s=3.0)
    with pytest.raises(gw.BridgeError) as caught:
        asyncio.run(upstream.call_tool("web_search", {"query": "q"}))
    assert "unreachable" in str(caught.value) and secret not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_defaults_follow_the_state_dir_and_env_overrides(tmp_path):
    env = {"MACTRL_STATE_DIR": str(tmp_path / "state")}
    assert gw.output_root(env) == tmp_path / "state" / "gemini-web" / "outputs"
    assert gw.bridge_key_ref(env).location == str(tmp_path / "state" / "containers" / "gemini-web2api" / ".env")
    assert gw.upstream_url(env) == gw.DEFAULT_URL
    assert gw.output_root({gw.OUTPUT_DIR_ENV: str(tmp_path / "reports")}) == tmp_path / "reports"
    assert gw.upstream_url({gw.URL_ENV: "http://127.0.0.1:1/mcp"}) == "http://127.0.0.1:1/mcp"


def test_local_reference_images_are_inlined_and_urls_pass_through(tmp_path, monkeypatch):
    image = tmp_path / "ref one.png"
    image.write_bytes(_PNG)
    monkeypatch.setenv("HOME", str(tmp_path))
    data_url = "data:image/png;base64," + _b64(_PNG)
    args = {"prompt": "/etc/hosts stays text", "image_urls": [str(image), image.as_uri(), "~/ref one.png",
                                                               "https://example.com/a.png", "data:image/png;base64,AA=="]}
    out = gw.inline_local_media(args)
    assert out["image_urls"] == [data_url, data_url, data_url, "https://example.com/a.png", "data:image/png;base64,AA=="]
    assert out["prompt"] == "/etc/hosts stays text" and args["image_urls"][0] == str(image)
    assert gw.inline_local_media({"prompt": "p", "image_url": str(image)})["image_url"] == data_url
    plain = {"query": "/tmp/x.png"}
    assert gw.inline_local_media(plain) is plain and gw.inline_local_media(None) is None


@pytest.mark.parametrize("case", ["missing", "not_image", "too_large"])
def test_bad_local_reference_images_are_refused(tmp_path, case):
    path = tmp_path / ("notes.txt" if case == "not_image" else "ref.png")
    if case != "missing":
        path.write_bytes(_PNG)
    with pytest.raises(gw.LocalMediaError, match={"missing": "not found", "not_image": "Not an image",
                                                   "too_large": "too large"}[case]):
        gw.inline_local_media({"image_url": str(path)}, limit=8 if case == "too_large" else gw.LOCAL_MEDIA_LIMIT)


def test_proxy_inlines_local_images_and_refuses_bad_paths_without_calling_the_bridge(tmp_path):
    store = _store(tmp_path)
    image = tmp_path / "ref.jpg"
    image.write_bytes(b"\xff\xd8jpeg")
    upstream = _FakeUpstream(types.CallToolResult(content=[types.TextContent(type="text", text="ok")]))
    proxy = gw.GeminiWebProxy(upstream, store)
    asyncio.run(proxy.call_tool("generate_image", {"prompt": "p", "image_urls": [str(image)]}))
    assert upstream.calls == [("generate_image", {"prompt": "p", "image_urls": ["data:image/jpeg;base64," + _b64(b"\xff\xd8jpeg")]})]
    refused = asyncio.run(proxy.call_tool("create_video_task", {"prompt": "p", "image_url": str(tmp_path / "gone.png")}))
    assert refused.is_error and "not found" in refused.content[0].text and len(upstream.calls) == 1


def test_reference_image_fields_note_local_paths(tmp_path):
    schema = {"type": "object", "properties": {"prompt": {"type": "string"},
                                               "image_urls": {"type": "array", "description": "Reference images."}}}
    tool = types.Tool(name="generate_image", description="Generate.", input_schema=schema)
    described, = gw.describe_tools([tool], tmp_path / "out")
    props = described.input_schema["properties"]
    assert props["image_urls"]["description"] == "Reference images." + gw.LOCAL_MEDIA_NOTE
    assert props["prompt"] == {"type": "string"} and schema["properties"]["image_urls"]["description"] == "Reference images."
