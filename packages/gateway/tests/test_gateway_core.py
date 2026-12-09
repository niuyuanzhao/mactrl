from __future__ import annotations

import asyncio
import json
from collections import deque
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from mpcore.evidence import EvidenceStore
from mpcore.fs import sha256_hex
from mpcore.resource import ManifestError
from mpgateway.config import CandidateSpec, GatewayConfigLoader

from mpgateway.integrity import LoneSurrogateMiddleware, sanitize_lone_surrogates
from mpgateway.providers import (
    PassthroughAdapter,
    PromptClauseSpec,
    ProviderRegistry,
    contains_casefold,
    extract_text_blocks,
    first_nonblank_startswith,
    load_prompt_clause,
)


@pytest.mark.parametrize("suffix", ["yaml", "json"])
def test_gateway_config_snapshot(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"routes.{suffix}"
    if suffix == "yaml":
        raw = b"routes: {main: {name: main, candidates: [{id: alpha, provider: generic, model: model-a, base_url: 'https://example.invalid'}]}}\n"
    else:
        raw = b'{"routes":{"main":{"name":"main","candidates":[{"id":"alpha","provider":"generic","model":"model-a","base_url":"https://example.invalid"}]}}}'
    path.write_bytes(raw)
    loader = GatewayConfigLoader(path)
    current = loader.load()
    assert current.status == "current"
    assert current.rev == current.digest == sha256_hex(raw)
    route = loader.get_route("main")
    assert route is not None
    assert route.candidates[0].id == "alpha"
    assert route.candidates[0].channel == "default"
    assert route.default_timeout_seconds is None
    assert loader.get_route("missing") is None
    # Mutating one returned object does not mutate the loader's last published value.
    route.candidates[0].id = "replacement"
    assert loader.load().value.explicit.routes["main"].candidates[0].id == "alpha"
    assert path.read_bytes() == raw
    assert list(tmp_path.iterdir()) == [path]


@pytest.fixture
def candidate() -> CandidateSpec:
    return CandidateSpec(id="alpha", provider="generic", model="model-a", base_url="https://example.invalid")


@pytest.fixture
def route_document(candidate: CandidateSpec) -> dict:
    return {"routes": {"main": {"name": "main", "candidates": [candidate.model_dump()]}}}


def test_config_fails_closed_and_last_good_is_explicit(tmp_path: Path, route_document: dict) -> None:
    path = tmp_path / "routes.json"
    strict = GatewayConfigLoader(path)
    eventual = GatewayConfigLoader(path, reload_policy="last_good")
    for raw in (None, b"", b'{"routes":'):
        if raw is not None:
            path.write_bytes(raw)
        for loader in (strict, eventual):
            with pytest.raises(ManifestError):
                loader.load()
    path.write_text(json.dumps(route_document))
    revision = eventual.load()
    path.write_bytes(b"")
    with pytest.raises(ManifestError):
        strict.get_route("main")
    degraded = eventual.load()
    assert degraded.status == "last_good_degraded"
    assert degraded.error and "zero-byte" in degraded.error
    assert degraded.rev == revision.rev
    assert degraded.value == revision.value
    route_document["routes"]["main"]["candidates"][0]["model"] = "new-model"
    path.write_text(json.dumps(route_document))
    recovered = eventual.load()
    assert recovered.status == "current" and recovered.rev != revision.rev and recovered.error is None


@pytest.mark.parametrize("invalid", ["duplicate", "no_candidates", "name_mismatch", "no_routes", "extra", "negative_retry"])
def test_config_schema_rejects_invalid_route_shape(tmp_path: Path, route_document: dict, invalid: str) -> None:
    route = route_document["routes"]["main"]
    if invalid == "duplicate":
        route["candidates"].append({**route["candidates"][0], "model": "different"})
    elif invalid == "no_candidates":
        route["candidates"].clear()
    elif invalid == "name_mismatch":
        route["name"] = "other"
    elif invalid == "no_routes":
        route_document["routes"].clear()
    elif invalid == "extra":
        route["candidates"][0]["unknown"] = "private fixture input"
    else:
        route["candidates"][0]["max_retries"] = -1
    path = tmp_path / "routes.json"
    path.write_text(json.dumps(route_document))
    with pytest.raises(ManifestError) as caught:
        GatewayConfigLoader(path).load()
    assert "Schema validation failed" in str(caught.value)
    assert "private fixture input" not in str(caught.value)
















@pytest.mark.parametrize(("original", "decoded"), [
    (br'"\ud835"', "�"),
    (br'"\uDC65"', "�"),
    (br'"\ud835' + br'\ud835' + br'\udc65' + br'\udc65"', "�𝑥�"),
    (br'"\ud835...\udc65"', "�...�"),
    (br'"\\\ud835"', "\\�"),
    (br'"\ud835\\udc65"', "�\\udc65"),
])
def test_surrogates_are_repaired_without_changing_offsets(original: bytes, decoded: str) -> None:
    repaired = sanitize_lone_surrogates(original)
    assert repaired != original and len(repaired) == len(original)
    assert json.loads(repaired) == decoded


@pytest.mark.parametrize(("original", "decoded"), [
    (br' { "x": "\ud835' + br'\udc65" } ', {"x": "𝑥"}),
    (br'"\\ud835"', "\\ud835"),
    (br'"simple"', "simple"),
    ('"𝑥"'.encode(), "𝑥"),
])
def test_surrogate_transform_returns_identical_untouched_bytes(original: bytes, decoded: str) -> None:
    assert sanitize_lone_surrogates(original) is original
    assert json.loads(original) == decoded


def _drive_asgi(events: list[dict], *, method: str = "POST", limit: int = 100, content_type: bytes | None = None) -> tuple[list[dict], list[dict]]:
    incoming = deque(events)
    consumed: list[dict] = []
    sent: list[dict] = []

    async def receive() -> dict:
        return incoming.popleft()

    async def app(scope, receive, send) -> None:
        while True:
            message = await receive()
            consumed.append(message)
            if message["type"] != "http.request" or not message.get("more_body", False):
                return

    asyncio.run(LoneSurrogateMiddleware(app, max_body_bytes=limit)(
        {"type": "http", "method": method, "headers": [] if content_type is None else [(b"content-type", content_type)]},
        receive, AsyncMock(side_effect=sent.append),
    ))
    return consumed, sent


def test_asgi_surrogate_middleware_repairs_across_chunks_only_when_complete() -> None:
    start = {"type": "http.request", "body": br'"\ud', "more_body": True}
    tail = {"type": "http.request", "body": b'835"'}
    raw = start["body"] + tail["body"]
    consumed, sent = _drive_asgi([start, tail], limit=len(raw))
    assert not sent and len(consumed) == 1
    assert json.loads(consumed[0]["body"]) == "�" and not consumed[0].get("more_body", False)
    assert len(consumed[0]["body"]) == len(raw)
    ignored, _ = _drive_asgi([start, tail], method="PUT", limit=0)
    assert ignored == [start, tail]


def test_asgi_disconnect_replays_raw_partial_body_and_original_disconnect() -> None:
    start = {"type": "http.request", "body": br'{"x":"\ud835', "more_body": True}
    disconnect = {"type": "http.disconnect"}
    consumed, sent = _drive_asgi([start, disconnect])
    assert not sent and consumed == [start, disconnect] and consumed[-1] is disconnect
    consumed, sent = _drive_asgi([disconnect])
    assert not sent and consumed == [disconnect] and consumed[0] is disconnect


def test_asgi_surrogate_middleware_binds_total_not_each_chunk() -> None:
    consumed, sent = _drive_asgi([
        {"type": "http.request", "body": b"123", "more_body": True},
        {"type": "http.request", "body": b"456"},
    ], limit=5)
    assert consumed == [] and sent[0]["status"] == 413








def test_text_dialect_and_first_nonblank_control() -> None:
    blocks = [
        {"type": "tool_result", "text": "OnlyTool"}, {"type": "text", "text": "   \n"},
        {"type": "input_text", "text": "  first permissive"}, {"text": "untyped"},
        {"type": "text", "text": "  Straße"}, {"type": "text", "text": "  Prefix"},
        {"type": "text", "text": 42},
    ]
    assert extract_text_blocks(blocks) == ["   \n", "  Straße", "  Prefix"]
    assert extract_text_blocks(blocks, dialect="permissive_text") == ["   \n", "  first permissive", "untyped", "  Straße", "  Prefix"]
    assert contains_casefold(blocks, "STRASSE") and contains_casefold(None, "")
    assert not contains_casefold(blocks, "OnlyTool", dialect="permissive_text")
    assert not contains_casefold(blocks, "untyped")
    assert not first_nonblank_startswith(blocks, "Prefix")
    assert first_nonblank_startswith(blocks, "Straße")
    assert not first_nonblank_startswith(blocks, "Straße", dialect="permissive_text")
    assert first_nonblank_startswith(blocks, "first", dialect="permissive_text")
    assert first_nonblank_startswith("  Prefix", "Prefix")
    assert not first_nonblank_startswith([{"type": "text", "text": "    "}], "")


def test_prompt_clause_uses_ordered_aliases_same_section_priority_and_explicit_fallback() -> None:
    spec = PromptClauseSpec(
        section="identity", section_aliases=["legacy"], field="body", field_aliases=["opener"],
        priority_field="priority", priority_field_aliases=["request_priority"], fallback="fallback clause",
    )
    current = {"identity": {"body": "current", "opener": "not selected", "priority": "preferred"}}
    legacy = {"legacy": {"opener": "  original spacing", "request_priority": "priority line"}}
    assert load_prompt_clause(spec, current | legacy) == "current\npreferred"
    assert load_prompt_clause(spec, {"identity": {"priority": "not cross-joined"}} | legacy) == "  original spacing\npriority line"
    assert load_prompt_clause(spec, {"identity": {"body": "current"}} | legacy) == "current"
    assert load_prompt_clause(spec, {"identity": {"body": "   "}, "legacy": []}) == "fallback clause"


def test_registry_passthrough_preserves_nested_payload_and_delegates(candidate: CandidateSpec) -> None:
    registry = ProviderRegistry()
    payload = {"model": "public", "extra_protocol_field": {"flags": [None, True]}, "reasoning_effort": "existing"}
    original = deepcopy(payload)
    secret = "synthetic-credential"
    request = registry.prepare(candidate, "openai", payload, secret=secret)
    assert request.url == "https://example.invalid/v1/chat/completions"
    assert request.body == original | {"model": candidate.model}
    assert request.headers == {"content-type": "application/json", "authorization": f"Bearer {secret}"}
    assert request.candidate_id == "alpha" and request.dialect == "openai"
    assert secret not in repr(request) and secret not in request.model_dump_json()
    assert "headers" not in request.model_dump()
    request.body["extra_protocol_field"]["flags"].append(False)
    assert payload == original

    class Override(PassthroughAdapter):
        name = "generic"

        def prepare_request(self, candidate, dialect, payload, *, secret=None):
            result = super().prepare_request(candidate, dialect, payload, secret=secret)
            result.headers["x-fixture-adapter"] = "selected"
            return result

    adapter = Override()
    registry.register(adapter)
    assert registry.get("generic") is adapter
    assert registry.prepare(candidate, "openai", payload).headers["x-fixture-adapter"] == "selected"
    assert isinstance(registry.get("openai"), PassthroughAdapter) and registry.get("openai") is not adapter


def test_passthrough_adapter_projects_effort_and_auth_by_dialect(candidate: CandidateSpec) -> None:
    native = candidate.model_copy(update={"provider": "claude_native", "effort": "high", "base_url": "https://example.invalid/v1"})
    prepared = ProviderRegistry().prepare(native, "anthropic", {"output_config": {"format": {"x": 1}}}, secret="test-key")
    assert prepared.body == {"model": "model-a", "output_config": {"format": {"x": 1}, "effort": "high"}}
    assert prepared.headers["x-api-key"] == "test-key" and "authorization" not in prepared.headers
    assert "test-key" not in prepared.model_dump_json() and "headers" not in prepared.model_dump()
    assert prepared.url == "https://example.invalid/v1/messages"
    exact_url = "https://example.invalid/v1/responses?x=1"
    responses = candidate.model_copy(update={"base_url": exact_url, "effort": "low"})
    prepared = ProviderRegistry().prepare(responses, "responses", {"reasoning": {"summary": "brief"}})
    assert prepared.body["reasoning"] == {"summary": "brief", "effort": "low"}
    assert prepared.url == exact_url and "authorization" not in prepared.headers


@pytest.mark.parametrize("base_url", ["https://user:fixture-password@example.invalid", "https://user@example.invalid", "https://@example.invalid"])
def test_candidate_rejects_url_userinfo(candidate, base_url):
    with pytest.raises(ValidationError, match="must not contain credentials") as error:
        CandidateSpec.model_validate(candidate.model_dump() | {"base_url": base_url})
    assert "fixture-password" not in str(error.value)


def test_non_json_asgi_body_is_passed_through_without_coalescing():
    events = [
        {"type": "http.request", "body": br'"\ud835', "more_body": True},
        {"type": "http.request", "body": b'"\xff', "more_body": False},
    ]
    consumed, sent = _drive_asgi(events, content_type=b"application/octet-stream")
    assert not sent and all(a is b for a, b in zip(consumed, events, strict=True))


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-32"])
def test_asgi_middleware_rejects_non_utf8_json(encoding):
    body = br'{"x":"\ud835"}'.decode().encode(encoding)
    consumed, sent = _drive_asgi([{"type": "http.request", "body": body}], content_type=b"application/problem+json")
    assert not consumed and sent[0]["status"] == 400
