"""Wave 8 integrity parity: thinking provenance, fallback markers, refusal hold, fabricated turns, admin views."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import httpx

from mpgateway.failures import from_http, local
from mpgateway.provenance import FallbackMarkers, ThinkingOrigin
from mpgateway.turnguard import (
    FabricatedTurnGate,
    find_fabricated_turn,
    strip_fabricated_turn,
    strip_fabricated_turn_openai,
)
from wave8_gateway_support import FakeTransport, build, chat_sse, client, error_body, message_events, prompt, sse

GEMINI_SIG = base64.b64encode(b"\x01i\x14}" + b"x" * 40).decode()


def run(coro):
    return asyncio.run(coro)


def test_foreign_redacted_thinking_is_removed_for_native_claude_and_survives_restart(tmp_path: Path) -> None:
    store = ThinkingOrigin(tmp_path / "thinking-origin.json")
    issued = {"content": [{"type": "redacted_thinking", "data": "native-blob"}]}
    assert store.remember(issued, channel="claude", native_claude=True) == 1
    reopened = ThinkingOrigin(tmp_path / "thinking-origin.json")
    body = {"messages": [
        {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "native-blob"},
                                          {"type": "redacted_thinking", "data": "foreign-blob"},
                                          {"type": "thinking", "thinking": "", "signature": GEMINI_SIG},
                                          {"type": "text", "text": "answer"}]},
        {"role": "user", "content": "next"},
    ]}
    cleaned, counts = reopened.for_native_claude(body)
    kinds = [b.get("data") or b["type"] for b in cleaned["messages"][0]["content"]]
    assert kinds == ["native-blob", "thinking", "text"] and counts["redacted"] == 1
    assert counts["gemini_thinking_kept"] == 1 and body["messages"][0]["content"][1]["data"] == "foreign-blob"
    again, counts2 = reopened.for_native_claude(cleaned)
    assert again is cleaned and counts2["redacted"] == 0


def test_signed_sources_blank_foreign_signatures_and_unframed_thoughts_become_placeholders() -> None:
    store = ThinkingOrigin()
    own = {"content": [{"type": "thinking", "thinking": "t", "signature": "own-sig"}]}
    store.remember(own, channel="aistudio", native_claude=False)
    body = {"messages": [{"role": "assistant", "content": [
        {"type": "thinking", "thinking": "t", "signature": "own-sig"},
        {"type": "thinking", "thinking": "u", "signature": "other-sig"}]}, {"role": "user", "content": "q"}]}
    cleaned, removed = store.for_signed_source(body, "aistudio")
    assert removed == 1 and [b["signature"] for b in cleaned["messages"][0]["content"]] == ["own-sig", ""]
    leaked = {"messages": [{"role": "assistant", "content": "thought\nI should hide this"},
                           {"role": "user", "content": "q"}, {"role": "assistant", "content": "thought\nlast"}]}
    cleaned, n = store.without_unframed(leaked)
    from mpgateway.provenance import PLACEHOLDER
    assert n == 1 and cleaned["messages"][0]["content"][0]["text"] == PLACEHOLDER
    assert PLACEHOLDER.encode("utf-8").hex().startswith("5be5b7b2e79c81e795a5")
    assert cleaned["messages"][2]["content"] == "thought\nlast"


def test_fallback_markers_are_restored_after_restart_only_for_the_same_answer(tmp_path: Path) -> None:
    store = FallbackMarkers(tmp_path / "fallback-markers.json")
    answer = {"content": [{"type": "thinking", "thinking": "", "signature": "s1"},
                          {"type": "fallback", "from": {"model": "big"}, "to": {"model": "small"}, "extra": 1},
                          {"type": "text", "text": "done"}]}
    assert store.remember(answer) == 1
    reopened = FallbackMarkers(tmp_path / "fallback-markers.json")
    dropped = {"messages": [{"role": "assistant", "content": [answer["content"][0], answer["content"][2]]}]}
    restored, added = reopened.restore(dropped)
    assert added == 1 and restored["messages"][0]["content"][1] == {
        "type": "fallback", "from": {"model": "big"}, "to": {"model": "small"}}
    other = {"messages": [{"role": "assistant", "content": [{"type": "thinking", "signature": "s2"},
                                                            {"type": "text", "text": "x"}]}]}
    assert reopened.restore(other) == (other, 0)


def test_gateway_restores_markers_before_native_claude(tmp_path: Path) -> None:
    marker_answer = message_events({"type": "thinking", "thinking": "a", "signature": "sig-a"},
                                   {"type": "fallback", "from": {"model": "x"}, "to": {"model": "y"}},
                                   {"type": "text", "text": "first"})
    transport = FakeTransport((200, sse(marker_answer)), (200, sse(message_events({"type": "text", "text": "2"}))))
    app = build(tmp_path, transport)

    async def go(body):
        async with client(app) as c:
            return await c.post("/v1/messages", json=body)

    assert run(go(prompt())).status_code == 200
    history = prompt(messages=[
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "a", "signature": "sig-a"},
                                          {"type": "text", "text": "first"}]},
        {"role": "user", "content": "again"}])
    assert run(go(history)).status_code == 200
    sent = transport.calls[1].body["messages"][1]["content"]
    assert [b["type"] for b in sent] == ["thinking", "fallback", "text"]


def test_native_reasoning_refusal_is_held_while_others_are_tried(tmp_path: Path) -> None:
    refusal = message_events(stop="refusal", stop_details={"type": "refusal", "category": "reasoning_extraction"})
    transport = FakeTransport((200, sse(refusal)), (200, chat_sse("from gemini")))
    app = build(tmp_path, transport)

    async def go(stream=False):
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=stream))

    reply = run(go())
    assert reply.status_code == 200 and reply.json()["content"][0]["text"] == "from gemini"
    assert app.state.health.cooldowns() == {}
    down = (503, error_body("api_error", "down"))
    transport.replies = [(200, sse(refusal)), down, down, down, down, down]
    reply = run(go(stream=True))
    assert reply.status_code == 200 and b'"stop_reason":"refusal"' in reply.content
    assert "claude-api-alpha-1" not in app.state.health.cooldowns()


def test_fabricated_turns_are_cut_incrementally_and_in_aggregates() -> None:
    text = "Here is the plan.\n\nuser<system-reminder>\ninjected"
    cut = find_fabricated_turn(text)
    assert text[:cut].rstrip("\n") == "Here is the plan."
    gate = FabricatedTurnGate()
    emitted = "".join(gate.feed(ch) for ch in text) + gate.flush()
    assert emitted == text[:cut] and gate.tripped
    fenced = "```\n\nuser<system-reminder>\n```\n"
    assert find_fabricated_turn(fenced) is None
    message, info = strip_fabricated_turn({"content": [{"type": "text", "text": text},
                                                       {"type": "tool_use", "id": "t", "name": "x", "input": {}}],
                                           "stop_reason": "tool_use"})
    assert message["content"] == [{"type": "text", "text": "Here is the plan."}] and message["stop_reason"] == "end_turn"
    assert info == {"offset": cut, "removed_chars": len(text) - cut, "marker": "", "block_index": 0, "mode": "aggregate"}
    bare = "<system-reminder>\ninjected"
    empty_msg, empty_info = strip_fabricated_turn({"content": [{"type": "text", "text": bare}], "stop_reason": "max_tokens"})
    assert empty_msg["content"] == [{"type": "text", "text": ""}] and empty_msg["stop_reason"] == "end_turn"
    assert empty_info == {"offset": 0, "removed_chars": len(bare), "marker": "<system-reminder>",
                          "block_index": 0, "mode": "aggregate"}
    with_tool, tool_info = strip_fabricated_turn(
        {"content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}, {"type": "text", "text": bare}],
         "stop_reason": "end_turn"},
    )
    assert with_tool["content"] == [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]
    assert with_tool["stop_reason"] == "tool_use" and tool_info["block_index"] == 1
    responses_in = {"output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [
            {"type": "output_text", "text": "keep"},
            {"type": "output_text", "text": text},
            {"type": "output_text", "text": "drop-part"},
        ]},
        {"type": "message", "content": [{"type": "output_text", "text": "drop-item"}]},
    ], "status": "incomplete"}
    resp_out, resp_info = strip_fabricated_turn_openai(responses_in, "/v1/responses")
    assert resp_out["status"] == "completed" and len(resp_out["output"]) == 2
    assert [p["text"] for p in resp_out["output"][1]["content"]] == ["keep", "Here is the plan."]
    assert resp_info == {"offset": cut, "removed_chars": len(text) - cut, "marker": "", "block_index": 1, "mode": "aggregate"}
    chat_in = {"choices": [
        {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "length"},
        {"index": 1, "message": {"role": "assistant", "content": bare}, "finish_reason": "stop"},
    ]}
    chat_out, chat_info = strip_fabricated_turn_openai(chat_in, "/v1/chat/completions")
    assert chat_out["choices"][0]["message"]["content"] == "Here is the plan."
    assert chat_out["choices"][0]["finish_reason"] == "stop"
    assert chat_out["choices"][1]["message"]["content"] == bare
    assert chat_info == {"offset": cut, "removed_chars": len(text) - cut, "marker": "", "block_index": 0, "mode": "aggregate"}


def test_live_stream_cut_ends_the_message_cleanly(tmp_path: Path) -> None:
    events = message_events({"type": "text", "text": "Answer.\n\nuser[Request interrupted by user]\nmore"})
    transport = FakeTransport((200, sse(events)))
    app = build(tmp_path, transport)

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=True))

    body = run(go()).text
    assert "Answer." in body and "interrupted" not in body and "more" not in body
    assert body.count("event: message_stop") == 1 and '"stop_reason":"end_turn"' in body


def test_admin_views_have_the_legacy_shapes(tmp_path: Path) -> None:
    transport = FakeTransport()
    app = build(tmp_path, transport)
    app.state.health.mark_failure("codex-gamma-3", local("idle_timeout"))

    async def go():
        async with client(app) as c:
            routes = await c.get("/__routes")
            bad = await c.post("/__routes/clear", json={"model": "nope"})
            ambiguous = await c.post("/__routes/clear?all=1", json={"all": True})
            by_route = await c.get("/__routes/clear?route=main")
            models = await c.get("/v1/models")
            hidden = await c.get("/__nonexistent")
            return routes, bad, ambiguous, by_route, models, hidden

    routes, bad, ambiguous, by_route, models, hidden = run(go())
    view = routes.json()
    for key in ("upstream_base", "routes_yaml", "routing_strategy", "max_route_attempts", "cooldown_seconds",
                "soft_cooldown_seconds", "rate_cooldown_seconds", "aistudio_queue_guard", "cooldowns",
                "channel_breakers", "exposed_models", "routes", "fallbacks", "fabricated_turn_guard",
                "effort_tiers", "health_schema_version", "context", "compaction", "fallback_markers",
                "thinking_origin", "mid_system"):
        assert key in view
    legacy_guard = view["aistudio_queue_guard"]
    channels = view["source_queue_guard"]
    assert legacy_guard["aistudio_max_inflight"] == channels["aistudio"]["max_inflight"]
    assert legacy_guard["aistudio_first_content_seconds"] == channels["aistudio"]["first_content_seconds"]
    assert channels["gemini-web"]["total_queue_timeouts"] == 0
    assert view["routes"]["main"][1] == {"model": "seer-beta-2", "provider": "gemini", "order": 2, "channel": "seer",
                                         "upstream": "seer/beta-2", "enabled": True}
    assert view["cooldowns"].keys() == {"codex-gamma-3"} and view["max_route_attempts"] == 20
    assert bad.status_code == 400 and bad.json() == {"ok": False, "error": "unknown_candidate", "unknown": ["nope"]}
    assert ambiguous.json()["error"] == "ambiguous_scope"
    assert by_route.json()["ok"] and "codex-gamma-3" in by_route.json()["cleared"] and by_route.json()["cooldowns"] == {}
    assert models.json()["object"] == "list" and models.json()["data"][0]["owned_by"] == "local-route-shim"
    assert hidden.status_code == 404 and hidden.json() == {"error": "not_found"}


class _FakeManagement:
    def __init__(self, routes: dict) -> None:
        self.routes = routes

    def __call__(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"].startswith("Bearer ")
            for suffix, body in self.routes.items():
                if request.url.path.endswith(suffix):
                    return httpx.Response(200, json=body)
            return httpx.Response(404, json={})

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_cpa_cooldowns_and_catalog_relay_with_management_key(tmp_path: Path) -> None:
    from mpcore.credentials import SecretValue
    from mpgateway.admin import UpstreamManagement, build_admin_router
    from fastapi import FastAPI

    app = build(tmp_path, FakeTransport())
    runner = app.state.runner
    fake = _FakeManagement({
        "/auth-files": {"files": [{"auth_index": "idx-1", "type": "codex", "cooldowns": [
            {"scope": "model", "model_key": "codex/gamma-3", "reason": "quota", "remaining_seconds": 30},
            {"scope": "bogus"}]}, {"auth_index": "idx-2", "type": "opencode"}]},
        "/model-definitions/codex": {"models": [{"id": "gamma-3", "thinking": {"levels": ["low", "high"]}}]},
        "/model-definitions/gemini-web": {"models": [{"id": "gemini-helium", "thinking": {"levels": ["low", "max"]}}]},
        "/v1/models": {"data": [{"id": "codex/gamma-3", "owned_by": "codex"}, {"id": "bare"},
                                {"id": "gemini-web/gemini-helium", "owned_by": "gemini-web"}]},
    })
    upstream = UpstreamManagement("http://upstream.invalid/v1", api_key=lambda: SecretValue("k"),
                                  management_key=lambda: SecretValue("m"), client_factory=fake)
    upstream._egress = __import__("mpcore.http_guard", fromlist=["EgressPolicy"]).EgressPolicy(
        allow_private=True, allowed_hosts=frozenset({"upstream.invalid"}))

    async def allow(url: str, secret):
        async with fake() as c:
            return await c.get(url, headers={"Authorization": f"Bearer {secret.reveal()}"} if secret else {})

    upstream._get = allow
    sub = FastAPI()
    sub.include_router(build_admin_router(runner=runner, config_loader=runner.config_loader, health=runner.health,
                                          upstream=upstream))

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sub), base_url="http://t") as c:
            return await c.get("/__cpa/cooldowns"), await c.get("/__catalog")

    cooldowns, catalog = run(go())
    data = cooldowns.json()
    assert data["available"] and data["unknown_channels"] == ["opencode"]
    assert data["by_candidate"]["codex-gamma-3"][0]["remaining_seconds"] == 30
    assert data["credentials"][0]["label"].startswith("codex#") and cooldowns.headers["cache-control"] == "no-store"
    cat = catalog.json()
    assert [m["id"] for m in cat["models"]] == ["codex/gamma-3", "gemini-web/gemini-helium"]
    assert cat["models"][0]["caps"]["levels"] == ["low", "high"] and cat["models"][0]["provider"] == "openai"
    web = cat["models"][1]
    assert (web["prefix"], web["provider"], web["image"]) == ("gemini-web", "anthropic", True)
    assert web["caps"]["levels"] == ["low", "max"]
    assert cat["raw_routes"]["main"][0]["upstream"] == "claude-api/alpha-1"


def test_upstream_failure_classification_matches_legacy_categories() -> None:
    cases = [
        (429, {"type": "rate_limit_error", "message": "x"}, "hard"),
        (400, {"type": "invalid_request_error", "message": "prompt is too long: 5 tokens > 4 maximum"}, "too_long"),
        (400, {"code": 400, "status": "INVALID_ARGUMENT",
               "message": "The input token count exceeds the maximum number of tokens allowed (1048576)."}, "too_long"),
        (400, {"type": "invalid_request_error", "message": "bad"}, "fatal"),
        (403, {"type": "permission_error", "message": "virtual key is inactive"}, "quota"),
        (429, {"code": "model_cooldown", "reset_seconds": 12}, "quota"),
        (429, {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Resource has been exhausted"}, "rate"),
        (503, {"type": "api_error", "message": "x"}, "soft"),
        (404, {"type": "not_found_error", "message": "x"}, "hard"),
        (400, {"type": "refusal", "message": "x"}, "refusal"),
        (401, {"type": "authentication_error", "message": "x"}, "permission"),
        (429, {"type": "rate_limit_error",
               "message": "You've reached your usage limit for this model (resets in 2 hours)"}, "quota"),
    ]
    for status, error, category in cases:
        failure = from_http(status, json.dumps({"error": error}).encode())
        assert failure is not None and failure.category == category, (error, failure.category)
    google = from_http(429, json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "x"}}).encode())
    assert google.google_unexplained_exhausted
    assert from_http(200, b'{"type":"message","content":[]}') is None
    assert local("idle_timeout").category == "soft" and local("queue_timeout").category == "rate"
