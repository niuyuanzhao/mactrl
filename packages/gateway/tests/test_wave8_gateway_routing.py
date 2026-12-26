"""Wave 8 routing parity: candidates, cooldowns, too-long, compaction, headers, effort, streaming, search, vision."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from mpgateway.config import GatewayConfigLoader, resolve_effort
from mpgateway.failures import UpstreamFailure, from_http, local
from mpgateway.health import HealthStore
from wave8_gateway_support import (
    BASE, ROUTES, FakeTransport, build, chat_sse, client, error_body, message_events, prompt, sse,
)

TOO_LONG = error_body("invalid_request_error", "prompt is too long: 300000 tokens > 200000 maximum")


def run(coro):
    return asyncio.run(coro)


def test_route_document_expands_routes_fallbacks_aliases_and_direct(tmp_path: Path) -> None:
    path = tmp_path / "routes.yaml"
    path.write_text(ROUTES)
    table = GatewayConfigLoader(path, upstream_base_url=BASE, upstream_secret_ref_name="K").table()
    assert [c for _, c in table.expand("main")] == [
        "claude-api-alpha-1", "seer-beta-2", "codex-gamma-3", "claude-delta-4"]
    assert [c for _, c in table.expand("old-main")] == ["claude-api-alpha-1", "seer-beta-2", "codex-gamma-3"]
    assert table.expand("plain-direct") == [("plain-direct", "plain-direct")]
    direct = table.candidate_spec("plain-direct", "plain-direct")
    assert direct is not None and direct.direct and direct.channel == "opencode" and direct.wire_dialect == "openai_chat"
    beta = table.candidate_spec("main", "seer-beta-2")
    assert beta.provider == "gemini" and beta.efforts["low"] == 1024 and beta.supports_image
    gamma = table.candidate_spec("main", "codex-gamma-3")
    assert gamma.supports_image is False and table.candidate_spec("lookup", "codex-gamma-3").supports_image is False
    assert table.search_route() == "lookup" and table.vision["preprocess_model"] == "seer/vision-lite(low)"
    assert table.visible_models()[:4] == ["claude-api-alpha-1", "seer-beta-2", "codex-gamma-3", "claude-delta-4"]
    assert "plain-direct" in table.visible_models() and "old-main" in table.visible_models()
    raw = table.candidate_spec("claude-api/zeta", "claude-api/zeta")
    assert raw.native_claude and raw.model == "claude-api/zeta"
    assert table.candidate_spec("unknown-name", "unknown-name") is None


def test_effort_cells_are_looked_up_not_inferred() -> None:
    member = {"upstream": "seer/beta-2", "efforts": {"low": 1024, "high": "xhigh", "max": "bogus"}}
    assert resolve_effort("low", member) == ("1024", "table")
    assert resolve_effort(None, member) == ("xhigh", "table")
    assert resolve_effort("medium", member) == (None, "missing")
    assert resolve_effort("max", member) == (None, "invalid")
    assert resolve_effort("high", {"upstream": "seer/beta-2(low)"}) == ("low", "legacy_suffix")


def test_streaming_too_long_is_http_400_json_so_the_client_compacts(tmp_path: Path) -> None:
    transport = FakeTransport(*[(400, TOO_LONG)] * 4)
    app = build(tmp_path, transport)

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=True))

    reply = run(go())
    assert reply.status_code == 400 and reply.headers["content-type"].startswith("application/json")
    assert reply.headers["x-ucp-route-error"] == "too_long"
    assert reply.headers["x-ucp-too-long-tokens"] == "300000" and reply.headers["x-ucp-too-long-limit"] == "200000"
    assert reply.json()["error"]["message"] == "prompt is too long: 300000 tokens > 200000 maximum"
    assert len(transport.calls) == 4 and app.state.health.cooldowns() == {}


def test_main_request_too_long_returns_immediately_and_mixed_failures_need_client_window(tmp_path: Path) -> None:
    transport = FakeTransport((400, TOO_LONG))
    app = build(tmp_path, transport)

    async def go(headers=None, n=0):
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=True), headers=headers or {})

    reply = run(go({"x-claude-code-request-class": "main", "x-claude-code-session-id": "s1"}))
    assert reply.status_code == 400 and len(transport.calls) == 1
    small = error_body("invalid_request_error", "prompt is too long: 150000 tokens > 120000 maximum")
    transport.replies = [(400, small), (503, error_body("api_error", "down")), (503, error_body("api_error", "down")),
                         (503, error_body("api_error", "down"))]
    reply = run(go())
    assert reply.status_code == 200 and reply.headers["x-ucp-route-error"] == "exhausted"
    assert b"event: error" in reply.content


def test_proactive_compaction_answers_before_any_upstream_call(tmp_path: Path) -> None:
    (tmp_path / "compaction.json").write_text(json.dumps({"proactive": {"enabled": True, "trigger_tokens": 60000}}))
    big = message_events({"type": "text", "text": "ok"}, usage={"input_tokens": 70000})
    transport = FakeTransport((200, sse(big)))
    app = build(tmp_path, transport, compaction_policy_path=tmp_path / "compaction.json")
    headers = {"x-claude-code-request-class": "main", "x-claude-code-session-id": "session-a"}

    async def go():
        async with client(app) as c:
            first = await c.post("/v1/messages", json=prompt(), headers=headers)
            second = await c.post("/v1/messages", json=prompt(stream=True), headers=headers)
            return first, second

    first, second = run(go())
    assert first.status_code == 200 and second.status_code == 400
    assert second.json()["error"]["message"] == "prompt is too long: 70000 tokens > 60000 maximum"
    assert len(transport.calls) == 1
    ledger = json.loads((tmp_path / "data" / "compaction-ledger.json").read_text())
    assert ledger["counts"]["asked"] == 1 and "session-a" not in json.dumps(ledger)


def test_context_override_skips_candidates_that_provably_cannot_fit(tmp_path: Path) -> None:
    overrides = {"overrides": {"claude-api/alpha-1": {"input_budget": 10}, "seer/beta-2": {"input_budget": 10},
                               "codex/gamma-3": {"input_budget": 10}, "claude/delta-4": {"input_budget": 10}}}
    (tmp_path / "ctx.json").write_text(json.dumps(overrides))
    transport = FakeTransport((200, sse(message_events({"type": "text", "text": "fits"}))))
    app = build(tmp_path, transport, context_overrides_path=tmp_path / "ctx.json")
    counted_species: list[str] = []

    async def too_many(species, payload):
        counted_species.append(species)
        return 999

    async def few(species, payload):
        return 5

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=True))

    app.state.runner.count_tokens = too_many
    reply = run(go())
    assert transport.calls == [] and reply.status_code == 400 and reply.headers["x-ucp-route-error"] == "too_long"
    assert "claude-api/alpha-1" in counted_species
    app.state.runner.count_tokens = few
    reply = run(go())
    assert reply.status_code == 200 and len(transport.calls) == 1
    app.state.runner.count_tokens = None
    transport.replies = [(200, sse(message_events({"type": "text", "text": "unknown passes"})))]
    assert run(go()).status_code == 200 and len(transport.calls) == 2


def test_beta_headers_forwarded_with_per_channel_scrub_and_effort_cell(tmp_path: Path) -> None:
    ok = (200, sse(message_events({"type": "text", "text": "hi"})))
    transport = FakeTransport(ok, ok)
    app = build(tmp_path, transport)
    headers = {"anthropic-beta": "context-1m-2025-08-07,interleaved-thinking-2025-05-14,claude-code-20250219",
               "user-agent": "claude-cli/9.9.9 (external, cli)", "x-api-key": "client-secret",
               "x-stainless-package-version": "0.200.0"}

    async def go(model):
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(model, output_config={"effort": "xhigh"}), headers=headers)

    assert run(go("main")).status_code == 200
    req = transport.calls[-1]
    assert req.url == f"{BASE}/messages" and req.body["model"] == "claude-api/alpha-1(xhigh)"
    assert req.body["output_config"] == {"effort": "xhigh"}
    assert req.headers["anthropic-beta"] == "context-1m-2025-08-07,interleaved-thinking-2025-05-14"
    assert req.headers["user-agent"] == "Anthropic/JS 0.200.0" and "x-api-key" not in req.headers
    app.state.health.mark_failure("claude-api-alpha-1", local("idle_timeout"))
    app.state.health.mark_failure("seer-beta-2", local("idle_timeout"))
    app.state.health.mark_failure("codex-gamma-3", local("idle_timeout"))
    assert run(go("main")).status_code == 200
    req = transport.calls[-1]
    assert req.body["model"] == "claude/delta-4(max)" and "claude-code-20250219" in req.headers["anthropic-beta"]
    assert req.headers["user-agent"].startswith("claude-cli/")


def test_non_native_candidates_get_effort_in_model_name_and_cache_key_only(tmp_path: Path) -> None:
    transport = FakeTransport((200, chat_sse("hi")))
    app = build(tmp_path, transport)
    app.state.health.mark_failure("claude-api-alpha-1", local("idle_timeout"))

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(output_config={"effort": "low"}),
                                headers={"anthropic-beta": "context-1m-2025-08-07", "x-claude-code-session-id": "s9"})

    reply = run(go())
    assert reply.status_code == 200 and reply.json()["content"][0]["text"] == "hi"
    req = transport.calls[-1]
    assert req.url == f"{BASE}/chat/completions" and req.body["model"] == "seer/beta-2(1024)"
    assert "reasoning_effort" not in req.body and "tool_choice" not in req.body
    assert req.body["prompt_cache_key"].startswith("tst_") and "anthropic-beta" not in req.headers
    assert req.headers["X-Session-ID"] == req.body["prompt_cache_key"]


def test_no_total_deadline_and_long_streams_are_relayed(tmp_path: Path) -> None:
    async def slow(req):
        for name, data in message_events({"type": "text", "text": "late"}):
            await asyncio.sleep(0.01)
            yield f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()

    transport = FakeTransport(slow)
    app = build(tmp_path, transport)

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=True))

    reply = run(go())
    assert reply.status_code == 200 and b"message_stop" in reply.content and transport.timeouts == [None]
    from mpgateway.__main__ import _build_parser
    args = _build_parser().parse_args(["--routes", "r.yaml"])
    assert args.read_timeout == 660.0


def test_thinking_commits_the_stream_so_later_failure_never_fails_over(tmp_path: Path) -> None:
    events = message_events({"type": "thinking", "thinking": "deliberating"})[:3]

    async def truncated(req):
        yield sse(events)

    transport = FakeTransport(truncated, (200, sse(message_events({"type": "text", "text": "never"}))))
    app = build(tmp_path, transport)

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=True))

    reply = run(go())
    assert reply.status_code == 200 and b"deliberating" in reply.content and b"event: error" in reply.content
    assert len(transport.calls) == 1 and b"never" not in reply.content


def test_precommit_error_event_fails_over_and_cools_the_candidate(tmp_path: Path) -> None:
    error_event = sse([("message_start", message_events()[0][1]),
                       ("error", {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})])
    transport = FakeTransport((200, error_event), (200, sse(message_events({"type": "text", "text": "second"}))))
    app = build(tmp_path, transport)
    for cand in ("seer-beta-2", "codex-gamma-3"):
        app.state.health.mark_failure(cand, local("idle_timeout"))

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(stream=True))

    reply = run(go())
    assert reply.status_code == 200 and b"second" in reply.content and len(transport.calls) == 2
    assert "claude-api-alpha-1" in app.state.health.cooldowns()


def test_unknown_model_is_a_fatal_400_and_fatal_upstream_errors_stop_routing(tmp_path: Path) -> None:
    transport = FakeTransport((400, error_body("invalid_request_error", "bad field")))
    app = build(tmp_path, transport)

    async def go(model):
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(model))

    reply = run(go("unknown-model"))
    assert reply.status_code == 400 and "not found in config models mapping" in reply.json()["error"]["message"]
    assert reply.headers["x-ucp-route-error"] == "fatal" and transport.calls == []
    reply = run(go("main"))
    assert reply.status_code == 400 and reply.json()["error"]["message"] == "bad field"
    assert len(transport.calls) == 1 and app.state.health.cooldowns() == {}


def test_direct_model_passes_client_effort_within_vocabulary(tmp_path: Path) -> None:
    ok = (200, chat_sse("d"))
    transport = FakeTransport(ok, ok)
    app = build(tmp_path, transport)

    async def go(effort):
        async with client(app) as c:
            body = prompt("plain-direct", **({"output_config": {"effort": effort}} if effort else {}))
            return await c.post("/v1/messages", json=body)

    assert run(go("minimal")).status_code == 200
    assert transport.calls[-1].body["model"] == "opencode/epsilon-5(minimal)"
    assert run(go(None)).status_code == 200
    assert transport.calls[-1].body["model"] == "opencode/epsilon-5(low)"
    assert "x-opencode-session" in transport.calls[-1].headers


def test_cooling_candidates_are_ordered_last_and_skipped_when_reached(tmp_path: Path) -> None:
    transport = FakeTransport((200, sse(message_events({"type": "text", "text": "fourth"}))))
    app = build(tmp_path, transport)
    health = app.state.health
    for cand in ("claude-api-alpha-1", "seer-beta-2", "codex-gamma-3"):
        health.mark_failure(cand, from_http(429, b'{"error":{"type":"rate_limit_error","message":"slow"}}'))

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt())

    reply = run(go())
    assert reply.status_code == 200 and reply.json()["_route"]["selected_model"] == "claude-delta-4"
    health.mark_failure("claude-delta-4", local("idle_timeout"))
    reply = run(go())
    assert reply.status_code == 502 and reply.headers["x-ucp-route-error"] == "exhausted"
    attempts = reply.json()["error"]["attempts"]
    assert [a["model"] for a in attempts] == ["claude-api-alpha-1", "seer-beta-2", "codex-gamma-3", "claude-delta-4"]
    assert all(a["skipped"].startswith("candidate_cooldown_until=") for a in attempts)
    reopened = HealthStore(tmp_path / "data" / "route_health.json")
    assert set(reopened.cooldowns()) == {"claude-api-alpha-1", "seer-beta-2", "codex-gamma-3", "claude-delta-4"}


def test_soft_failure_is_retried_once_after_the_other_healthy_candidates(tmp_path: Path) -> None:
    down = (503, error_body("api_error", "down"))
    transport = FakeTransport(down, down, down, down, (200, sse(message_events({"type": "text", "text": "retry"}))))
    app = build(tmp_path, transport)
    app.state.runner.settings = type(app.state.runner.settings)(retry_backoff_s=0.0)

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt())

    reply = run(go())
    urls = [c.body["model"] for c in transport.calls]
    assert urls[:4] == ["claude-api/alpha-1(high)", "seer/beta-2(64000)", "codex/gamma-3", "claude/delta-4(max)"]
    assert urls[4] == "claude-api/alpha-1(high)" and reply.status_code == 200
    cooled = app.state.health.cooldowns()
    assert "claude-api-alpha-1" not in cooled and {"seer-beta-2", "codex-gamma-3", "claude-delta-4"} <= set(cooled)


def test_web_search_subdialog_uses_search_route_and_responses_takeover(tmp_path: Path) -> None:
    transport = FakeTransport()
    transport.json_replies = [(200, json.dumps({"id": "r1", "output": [
        {"type": "web_search_call", "action": {"query": "weather", "sources": [{"url": "https://a.example", "title": "A"}]}},
        {"type": "message", "content": [{"type": "output_text", "text": '[{"title":"A","url":"https://a.example","content":"sunny"}]'}]},
    ], "usage": {"input_tokens": 5, "output_tokens": 3}}).encode())]
    app = build(tmp_path, transport)
    body = prompt(tools=[{"type": "web_search_20250305", "name": "web_search"}])

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=body)

    reply = run(go())
    assert reply.status_code == 200
    req = transport.calls[0]
    assert req.url == f"{BASE}/responses" and req.body["tools"] == [{"type": "web_search"}]
    assert req.body["tool_choice"] == "required" and req.body["model"] == "codex/gamma-3"
    content = reply.json()["content"]
    assert [b["type"] for b in content] == ["server_tool_use", "web_search_tool_result", "text"]
    assert content[0]["input"] == {"query": "weather"} and reply.json()["_route"]["search_takeover"] is True


def test_native_search_candidate_passes_the_server_tool_through(tmp_path: Path) -> None:
    transport = FakeTransport((200, sse(message_events({"type": "text", "text": "found"}))))
    app = build(tmp_path, transport)
    app.state.health.mark_failure("codex-gamma-3", local("idle_timeout"))
    body = prompt(tools=[{"type": "web_search_20250305", "name": "web_search"}])

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=body)

    reply = run(go())
    assert reply.status_code == 200 and transport.calls[0].url == f"{BASE}/messages"
    assert transport.calls[0].body["tools"][0]["type"] == "web_search_20250305"


def test_images_reach_text_only_candidates_as_cached_vision_text(tmp_path: Path) -> None:
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="}}
    body = {"model": "main", "max_tokens": 32, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this"}, image]}]}
    vision = (200, chat_sse("a red square"))
    answer = (200, chat_sse("it is red"))
    transport = FakeTransport(vision, answer, answer)
    app = build(tmp_path, transport)
    for cand in ("claude-api-alpha-1", "seer-beta-2"):
        app.state.health.mark_failure(cand, local("idle_timeout"))

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=body)

    reply = run(go())
    assert reply.status_code == 200 and len(transport.calls) == 2
    assert transport.calls[0].body["model"] == "seer/vision-lite(low)"
    forwarded = json.dumps(transport.calls[1].body)
    assert "a red square" in forwarded and "image_url" not in forwarded
    assert list((tmp_path / "data" / "cache" / "vision_text").glob("*.json"))
    run(go())
    assert len(transport.calls) == 3 and "vision_cache: hit" in json.dumps(transport.calls[2].body)


def test_tool_result_images_and_documents_survive_chat_translation() -> None:
    from mpgateway.codecs import anthropic_to_openai_chat

    payload = {"messages": [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": [
            {"type": "text", "text": "first:"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBE"},
             "title": "spec"},
        ]}]},
    ]}
    out = anthropic_to_openai_chat(payload, model="m")
    tool = [m for m in out["messages"] if m["role"] == "tool"][0]
    assert [p["type"] for p in tool["content"]] == ["text", "image_url", "file"]
    assert tool["content"][0]["text"] == "[tool error] first:"
    assert tool["content"][2]["file"] == {"filename": "spec.pdf", "file_data": "data:application/pdf;base64,JVBE"}


def test_chat_and_responses_clients_reach_anthropic_candidates(tmp_path: Path) -> None:
    ok = (200, sse(message_events({"type": "text", "text": "pong"})))
    transport = FakeTransport(ok, ok, ok)
    app = build(tmp_path, transport)

    async def go():
        async with client(app) as c:
            chat = await c.post("/v1/chat/completions", json={"model": "main", "messages": [
                {"role": "system", "content": "be brief"}, {"role": "user", "content": "ping"}]})
            resp = await c.post("/v1/responses", json={"model": "main", "input": "ping", "instructions": "x"})
            streamed = await c.post("/v1/chat/completions", json={"model": "main", "stream": True,
                                                                  "messages": [{"role": "user", "content": "ping"}]})
            return chat, resp, streamed

    chat, resp, streamed = run(go())
    assert chat.json()["choices"][0]["message"]["content"] == "pong"
    assert transport.calls[0].url == f"{BASE}/messages" and transport.calls[0].body["system"] == "be brief"
    assert resp.json()["output_text"] == "pong" and resp.json()["status"] == "completed"
    assert streamed.text.rstrip().endswith("data: [DONE]") and "pong" in streamed.text


def test_client_gate_refuses_old_clients_only_on_native_claude_routes(tmp_path: Path) -> None:
    (tmp_path / "baseline.json").write_text(json.dumps({"user_agent": "claude-cli/2.1.300 (external, cli)"}))
    transport = FakeTransport((200, sse(message_events({"type": "text", "text": "ok"}))))
    app = build(tmp_path, transport, client_baseline_path=tmp_path / "baseline.json")

    async def go(ua, model="main"):
        async with client(app) as c:
            return await c.post("/v1/messages", json=prompt(model), headers={"user-agent": ua})

    refused = run(go("claude-cli/2.1.299 (external, cli)"))
    assert refused.status_code == 400 and "older than the gateway fingerprint baseline 2.1.300" in refused.text
    assert transport.calls == []
    assert run(go("claude-cli/2.1.300 (external, cli)")).status_code == 200


def test_quota_and_tos_ladders_and_manual_clear(tmp_path: Path) -> None:
    store = HealthStore(tmp_path / "rh.json", clock=lambda: 1000.0)
    quota = from_http(429, b'{"error":{"type":"rate_limit_error","code":"usage_limit_reached","resets_in_seconds":99999}}',
                      now=1000.0)
    assert store.mark_failure("codex-gamma-3", quota) == 21600
    assert store.record("codex-gamma-3").get("fail_count") is None
    # Exact CPA model cooldown honours its 5s floor and leaves fail_count untouched.
    cpa_short = from_http(429, b'{"error":{"code":"model_cooldown","reset_seconds":2}}', now=1000.0)
    assert store.mark_failure("codex-cpa", cpa_short) == 5
    assert store.record("codex-cpa").get("fail_count") is None
    # Antigravity Google quota probes at quota_min, 2*quota_min, then trusts reset time or exponential tail.
    agy_told = from_http(429, json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "q",
        "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "QUOTA_EXHAUSTED"},
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "900s"}]}}).encode(), now=1000.0)
    assert [store.mark_failure("antigravity-q1", agy_told) for _ in range(3)] == [60, 120, 900]
    assert store.record("antigravity-q1")["fail_count"] == 3
    agy_notold = UpstreamFailure(http_status=429, google_resource="quota")
    assert [store.mark_failure("antigravity-q2", agy_notold) for _ in range(7)] == [60, 120, 1200, 2400, 4800, 9600, 9600]
    assert store.record("antigravity-q2")["fail_count"] == 6
    # Non-guarded quota without reset time shares the capped exponential tail (fail_count capped at 6).
    plain_quota = from_http(429, b'{"error":{"type":"rate_limit_error","code":"usage_limit_reached"}}', now=1000.0)
    assert [store.mark_failure("codex-q-notold", plain_quota) for _ in range(7)] == [300, 600, 1200, 2400, 4800, 9600, 9600]
    assert store.record("codex-q-notold")["fail_count"] == 6
    tos = from_http(403, json.dumps({"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "x", "details": [
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "TOS_VIOLATION"}]}}).encode())
    store.mark_failure("antigravity-a", tos, channel="antigravity", channel_members=lambda: ["antigravity-b", "codex-x"])
    assert store.channel_breaker("antigravity")["latched"] is True
    assert {"antigravity-a", "antigravity-b"} <= set(store.cooldowns()) and "codex-x" not in store.cooldowns()
    store.mark_success("antigravity-a")
    assert store.channel_breaker("antigravity")["latched"] is True
    assert store.skip_reason("antigravity-c", channel="antigravity").startswith("channel_breaker_open:antigravity")
    result = store.clear(["codex-gamma-3"])
    assert result == {"cleared": ["codex-gamma-3"], "released_channels": []} and store.channel_breaker("antigravity")
    store.clear(None)
    assert store.channel_breaker("antigravity") is None and store.cooldowns() == {}
    schema = json.loads((tmp_path / "rh.json").read_text())["__schema__"]
    assert isinstance(schema, dict) and schema["version"] == 2


def test_compose_worker_command_parses_and_settings_dir_discovers_legacy_files(tmp_path: Path) -> None:
    import yaml

    from mpgateway.__main__ import SETTINGS_FILES, _build_parser, resolve_settings_paths

    compose = Path(__file__).resolve().parents[2] / "containers" / "compose" / "gateway.compose.yaml"
    service = next(s for s in yaml.safe_load(compose.read_text())["services"].values()
                   if "mpgateway" in str(s.get("command")))
    argv = [part.replace("${CPA_API_BASE:-http://host.docker.internal:8317/v1}", "http://host.docker.internal:8317/v1")
            .replace("${GATEWAY_WORKER_GENERATION:-auto}", "auto") for part in service["command"][3:]]
    args = _build_parser().parse_args(argv)
    assert args.port == 9223 and args.allow_private_upstreams and args.upstream_key_env == "CPA_API_KEY"
    assert args.worker_generation == "auto" and str(args.data_dir) == "/data"
    mounted = {Path(v["target"]).name for v in service["volumes"] if isinstance(v, dict)}
    assert set(SETTINGS_FILES.values()) | {"routes.yaml"} <= mounted
    (tmp_path / "compaction.json").write_text("{}")
    paths = resolve_settings_paths(tmp_path, {"subagent_policy_path": tmp_path / "explicit.json"})
    assert paths["compaction_policy_path"] == tmp_path / "compaction.json"
    assert paths["subagent_policy_path"] == tmp_path / "explicit.json" and paths["decision_policy_path"] is None


def test_runtime_creates_data_tmp_and_random_worker_generation(tmp_path: Path) -> None:
    first = build(tmp_path / "a", FakeTransport(), worker_generation="auto") if (tmp_path / "a").mkdir() is None else None
    second = build(tmp_path / "b", FakeTransport(), worker_generation="auto") if (tmp_path / "b").mkdir() is None else None
    gen_a = first.state.barrier.snapshot().worker_generation
    gen_b = second.state.barrier.snapshot().worker_generation
    assert gen_a.startswith("worker-") and gen_a != gen_b and gen_a != "auto"
    assert (tmp_path / "a" / "data" / "tmp").is_dir()


def test_log_records_feed_the_bifrost_row_mapping(tmp_path: Path) -> None:
    from mpgateway.bifrost_logs import BifrostLogRecord, bifrost_log_row

    class Sink:
        def __init__(self) -> None:
            self.records: list[dict] = []

        def submit(self, record: dict) -> bool:
            self.records.append(dict(record))
            return True

    sink = Sink()
    usage = {"input_tokens": 7, "cache_read_input_tokens": 3}
    transport = FakeTransport((200, sse(message_events({"type": "text", "text": "logged"}, usage=usage))))
    app = build(tmp_path, transport, log_sink=sink)

    async def go():
        async with client(app) as c:
            ok = await c.post("/v1/messages", json=prompt(output_config={"effort": "low"}))
            bad = await c.post("/v1/messages", json=prompt("unknown-model"))
            return ok, bad

    ok, bad = run(go())
    assert ok.status_code == 200 and bad.status_code == 400 and len(sink.records) == 2
    success = sink.records[0]
    assert success["status"] == "success" and success["upstream_model_id"] == "claude-api/alpha-1"
    assert success["prompt_tokens"] == 7 and success["cache_read_tokens"] == 3 and "cost" not in success
    assert success["metadata_effort"]["upstream_effort"] == "low"
    row = bifrost_log_row(BifrostLogRecord.from_legacy(success))
    assert "logged" in json.dumps(row, default=str)
    assert sink.records[1]["status"] == "error"
    assert sink.records[1]["metadata"]["route_failure_classification"] == "fatal"


def test_runtime_mounts_plugin_perf_release_and_bridge_routes(tmp_path: Path) -> None:
    policy = {"version": 1, "enabled": True, "mode": "follow_main", "subagent_pool_routes": ["backup"],
              "route_by_main": {"main": "backup"}, "fallback_when_main_unknown": "backup", "cap_explicit_model": True,
              "tier_order": ["backup", "main"]}
    (tmp_path / "subagent-policy.json").write_text(json.dumps(policy))
    app = build(tmp_path, FakeTransport(), settings_dir=tmp_path)
    assert app.state.plugins is not None and app.state.plugins.subagent_policy.loader is not None

    async def go():
        async with client(app) as c:
            replies = {path: await c.get(path) for path in ("/__perf", "/__lifecycle/status", "/v1/models")}
            replies["bridge"] = await c.post("/api/auto-mode-bridge", content=b"{}")
            return (await c.get("/__routes")).json(), replies

    view, replies = run(go())
    assert "subagent_policy" in view and "automode" in view
    assert all(reply.status_code != 404 for reply in replies.values()), {k: v.status_code for k, v in replies.items()}


@pytest.mark.parametrize("trailing_system", [[], [
    {"role": "system", "content": "System notice"}, {"role": "developer", "content": "Developer notice"},
]])
def test_compaction_request_too_long_is_split_and_reattached(tmp_path: Path, trailing_system) -> None:
    from mpgateway.recovery import locate, safe_cuts

    history = [
        {"role": "user", "content": "start " + "x" * 400},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "y" * 400}]},
        {"role": "assistant", "content": "noted"},
        {"role": "user", "content": "more " + "z" * 400},
        {"role": "assistant", "content": "ok"},
    ]
    assert safe_cuts(history) == [4], "never cut inside the t1 exchange"
    directive = {"role": "user", "content": "Summarize the conversation."}
    too_long = error_body("invalid_request_error", "prompt is too long: 2000 tokens > 1000 maximum")
    transport = FakeTransport((400, too_long),
                              (200, sse(message_events({"type": "text", "text": "SUMMARY"}))),
                              (200, sse(message_events({"type": "text", "text": "FINAL"}))))
    app = build(tmp_path, transport)
    body = {"model": "main", "max_tokens": 64, "stream": True, "messages": [*history, directive, *trailing_system]}
    headers = {"x-claude-code-request-class": "compaction", "x-claude-code-session-id": "s-compact"}

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=body, headers=headers)

    reply = run(go())
    assert reply.status_code == 200 and b"FINAL" in reply.content and len(transport.calls) == 3
    second, third = transport.calls[1].body["messages"], transport.calls[2].body["messages"]
    assert second == [*history[:4], directive, *trailing_system]
    summary = {"role": "user", "content": [{"type": "text", "text": "SUMMARY"}]}
    assert third == [summary, *history[4:], directive, *trailing_system]
    from mpgateway.failures import from_http as parse
    assert locate(history, [2, 4], parse(400, too_long))[1] == "located"
    assert app.state.health.cooldowns() == {}


def test_compaction_recovers_on_gemini_web_context_window_and_server_review(tmp_path: Path) -> None:
    from mpgateway.failures import from_http as parse

    gw_msg = ("\u8d26\u53f7\u4e0a\u4e0b\u6587\u7a97\u53e3\u4e3a 1048576 tokens\uff0c"
              "\u5f53\u524d\u8bf7\u6c42\u9700\u8981 1499822 tokens")
    gw_body = error_body("invalid_request_error", gw_msg)
    parsed = parse(400, gw_body)
    assert parsed is not None
    assert parsed.category == "too_long"
    assert parsed.context_limit == 1048576 and parsed.context_tokens == 1499822

    # Unrelated invalid_request_error must stay fatal, never misclassified as too_long.
    bad_req = parse(400, error_body("invalid_request_error", "bad parameter"))
    assert bad_req is not None and bad_req.category == "fatal"

    history = [
        {"role": "user", "content": "turn 1 " + "x" * 400},
        {"role": "assistant", "content": "ack 1"},
        {"role": "user", "content": "turn 2 " + "y" * 400},
        {"role": "assistant", "content": "ack 2"},
    ]
    directive = {"role": "user", "content": "Summarize the conversation."}

    # 1) Gemini Web Chinese context-window 400 triggers split-and-reattach instead of fatal abort.
    gw_dir = tmp_path / "gw"
    gw_dir.mkdir()
    transport = FakeTransport(
        (400, gw_body),
        (200, sse(message_events({"type": "text", "text": "PREFIX"}))),
        (200, sse(message_events({"type": "text", "text": "MERGED"}))),
    )
    app = build(gw_dir, transport)

    async def call_gw():
        async with client(app) as c:
            return await c.post(
                "/v1/messages",
                json={"model": "main", "max_tokens": 64, "stream": True, "messages": [*history, directive]},
                headers={"x-claude-code-request-class": "compaction", "x-claude-code-session-id": "s-gw"},
            )

    reply = run(call_gw())
    assert reply.status_code == 200 and b"MERGED" in reply.content and len(transport.calls) == 3

    # 2) Non-compaction main request hitting Gemini Web context-window 400 normalizes to Anthropic too_long.
    main_dir = tmp_path / "main"
    main_dir.mkdir()
    t_main = FakeTransport((400, gw_body))
    app_main = build(main_dir, t_main)

    async def call_main():
        async with client(app_main) as c:
            return await c.post(
                "/v1/messages",
                json={"model": "main", "max_tokens": 64, "stream": True, "messages": history},
                headers={"x-claude-code-request-class": "main", "x-claude-code-session-id": "s-main"},
            )

    reply_main = run(call_main())
    assert reply_main.status_code == 400
    assert reply_main.headers["x-ucp-route-error"] == "too_long"
    assert reply_main.json()["error"]["message"] == "prompt is too long: 1499822 tokens > 1048576 maximum"

    # 3) Native Claude compaction with Auto-Mode server-review headers still splits and reattaches.
    rev_dir = tmp_path / "rev"
    rev_dir.mkdir()
    routes = """\
routes:
  main:
    - upstream: claude/sonnet-4
      provider: anthropic
"""
    t_rev = FakeTransport(
        (400, error_body("invalid_request_error", "prompt is too long: 2000 tokens > 1000 maximum")),
        (200, sse(message_events({"type": "text", "text": "REV_PREFIX"}))),
        (200, sse(message_events({"type": "text", "text": "REV_FINAL"}))),
    )
    app_rev = build(rev_dir, t_rev, routes=routes)

    async def call_rev():
        async with client(app_rev) as c:
            return await c.post(
                "/v1/messages",
                json={
                    "model": "main", "max_tokens": 64, "stream": True,
                    "messages": [*history, directive],
                    "safeguards": [{"type": "dangerous_tool_use"}],
                },
                headers={
                    "x-claude-code-request-class": "compaction",
                    "x-claude-code-session-id": "s-rev",
                    "anthropic-beta": "dangerous-tool-use-2026-09-03",
                },
            )

    reply_rev = run(call_rev())
    assert reply_rev.status_code == 200 and b"REV_FINAL" in reply_rev.content and len(t_rev.calls) == 3


def test_cross_dialect_streams_are_translated_event_by_event(tmp_path: Path) -> None:
    from mpgateway.routing import InboundRequest

    events = message_events({"type": "text", "text": "Hel"}, {"type": "tool_use", "id": "toolu_1", "name": "run",
                                                             "input": {"cmd": "ls"}}, stop="tool_use",
                            usage={"input_tokens": 5, "cache_read_input_tokens": 2})
    first_text = next(i for i, (name, _) in enumerate(events) if name == "content_block_delta")

    async def go():
        gate = asyncio.Event()

        def staged(_req):
            async def gen():
                yield sse(events[:first_text + 1])
                await asyncio.wait_for(gate.wait(), 5)
                yield sse(events[first_text + 1:])
            return gen()

        transport = FakeTransport(staged, (200, sse(events)))
        app = build(tmp_path, transport)
        runner = app.state.runner

        def inbound(dialect: str, path: str, payload: dict) -> InboundRequest:
            from mpgateway.dialects import chat_request_to_anthropic, responses_request_to_anthropic
            body = chat_request_to_anthropic(payload) if dialect == "openai" else responses_request_to_anthropic(payload)
            return InboundRequest(path=path, payload=body, headers={}, body_bytes=10, client_model="main",
                                  routing_model="main", stream=True, client_dialect=dialect, client_payload=payload)

        outcome = await runner.run(inbound("openai", "/v1/chat/completions",
                                           {"model": "main", "stream": True, "messages": [{"role": "user", "content": "hi"}]}))
        seen = b""
        async for chunk in outcome.stream:
            seen += chunk
            if b'"content":"Hel"' in seen and not gate.is_set():
                assert b"[DONE]" not in seen, "the first token arrives before the upstream finishes"
                gate.set()
        responses = await runner.run(inbound("responses", "/v1/responses", {"model": "main", "stream": True, "input": "hi"}))
        text = b"".join([chunk async for chunk in responses.stream]).decode()
        return gate.is_set(), seen, text

    released, chat, responses = run(go())
    assert released and chat.rstrip().endswith(b"data: [DONE]")
    assert b'"tool_calls":[{"index":0,"id":"toolu_1"' in chat and b'"finish_reason":"tool_calls"' in chat
    assert b'"prompt_tokens":7' in chat and b'"cached_tokens":2' in chat
    assert "response.output_text.delta" in responses and "response.function_call_arguments.done" in responses
    assert "response.completed" in responses.rstrip().split("\n")[-1]


def test_in_flight_cancellation_logs_cancelled_row_emits_perf_and_releases_gate(tmp_path: Path) -> None:
    from mpgateway.bifrost_logs import BifrostLogRecord, bifrost_log_row
    from mpgateway.routing import InboundRequest

    class LogSink:
        def __init__(self) -> None:
            self.records: list[dict] = []

        def submit(self, record: dict) -> bool:
            self.records.append(dict(record))
            return True

    class PerfSink:
        def __init__(self) -> None:
            self.events: list = []

        def enqueue(self, event) -> None:
            self.events.append(event)

    aistudio_routes = """\
routes:
  classifier:
    - upstream: aistudio/flash-lite
      provider: gemini
"""
    entered = asyncio.Event()

    async def stall(_req):
        entered.set()
        await asyncio.sleep(10)
        yield b""

    log_sink = LogSink()
    perf_sink = PerfSink()
    transport = FakeTransport(stall)
    app = build(tmp_path, transport, routes=aistudio_routes, log_sink=log_sink)
    runner = app.state.runner
    runner.telemetry = perf_sink

    async def go() -> None:
        req = InboundRequest(
            path="/v1/messages",
            payload=prompt("classifier"),
            headers={},
            body_bytes=64,
            client_model="classifier",
            routing_model="classifier",
            stream=False,
            internal_classifier=True,
        )
        with pytest.raises((TimeoutError, asyncio.TimeoutError)):
            await asyncio.wait_for(runner.run(req), timeout=0.05)

    run(go())
    assert entered.is_set()
    assert runner.source_gate.status(0.0)["inflight"] == {}, "source_gate slot must be released on cancellation"

    assert len(log_sink.records) == 1
    rec = log_sink.records[0]
    assert rec["status"] == "cancelled"
    assert rec["error_details"] == "request_cancelled_in_flight"
    assert rec["stream"] is False
    assert rec["upstream_model"] == "aistudio-flash-lite"
    assert rec["upstream_model_id"] == "aistudio/flash-lite"
    assert rec["_log_upstream"] == "aistudio/flash-lite"
    assert rec["_log_path"] == "/v1/messages"
    assert rec.get("cost") is None
    assert rec["metadata"]["cancelled_in_flight"] is True
    assert isinstance(rec["metadata"]["estimated_input_tokens"], int) and rec["metadata"]["estimated_input_tokens"] > 0
    assert isinstance(rec["metadata"]["elapsed_ms"], float) and rec["metadata"]["elapsed_ms"] >= 0.0
    # Log row must serialize cleanly with cost left None (not fabricated).
    parsed = BifrostLogRecord.from_legacy(rec)
    assert parsed.cost is None and "cost" in parsed.model_fields_set
    assert bifrost_log_row(parsed)[9] == "cancelled"

    by_kind = {ev.kind: ev for ev in perf_sink.events}
    assert set(by_kind) == {"attempt", "request"}
    assert by_kind["attempt"].status == "cancelled" and by_kind["attempt"].http_status == 499
    assert by_kind["request"].status == "cancelled" and by_kind["request"].http_status == 499


def test_last_primary_served_tracks_main_sessions_without_ledger_and_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mpgateway.shaping import session_key

    ok = (200, sse(message_events({"type": "text", "text": "hi"})))
    transport = FakeTransport(ok, ok)
    app = build(tmp_path, transport)
    runner = app.state.runner
    runner.ledger = None

    headers_main = {"x-claude-code-request-class": "main", "x-claude-code-session-id": "sess-main"}
    headers_aux = {"x-claude-code-request-class": "auxiliary", "x-claude-code-session-id": "sess-aux"}
    sid_main = session_key(headers_main, prompt())
    sid_aux = session_key(headers_aux, prompt())
    assert sid_main and sid_aux

    async def go():
        async with client(app) as c:
            r1 = await c.post("/v1/messages", json=prompt(stream=True), headers=headers_main)
            r2 = await c.post("/v1/messages", json=prompt(stream=False), headers=headers_aux)
            return r1, r2

    r1, r2 = run(go())
    assert r1.status_code == 200 and r2.status_code == 200

    hit = runner.last_primary_served(sid_main)
    assert hit is not None
    ts, species, channel = hit
    assert isinstance(ts, float) and species == "claude-api/alpha-1" and channel == "claude-api"
    assert runner.last_primary_served(sid_aux) is None, "non-main requests must not populate primary hit cache"
    assert runner.last_primary_served("") is None

    # Expiry check via monotonic clock advancement.
    monkeypatch.setattr("mpgateway.routing.time.monotonic", lambda: ts + 301.0)
    assert runner.last_primary_served(sid_main, ttl_s=300.0) is None
    assert runner.last_primary_served(sid_main, ttl_s=400.0) == hit


def test_internal_classifier_enforces_low_price_tier_ceiling_without_capping_normal_requests(
    tmp_path: Path,
) -> None:
    from mpgateway.routing import InboundRequest

    class _TierPricing:
        def low_tier_threshold(self, model: str) -> int | None:
            return 100_000 if "haiku" in model else None

    routes_yaml = """
routes:
  offload-classifier:
    - {upstream: claude/fake-haiku, provider: anthropic}
    - {upstream: aistudio/fake-flash, provider: anthropic}
  general-fast:
    - {upstream: claude/fake-haiku, provider: anthropic}
"""
    ok_flash = (200, sse(message_events({"type": "text", "text": "flash-ok"})))
    ok_haiku = (200, sse(message_events({"type": "text", "text": "haiku-ok"})))
    transport = FakeTransport(ok_flash, ok_haiku, ok_haiku)
    app = build(tmp_path, transport, routes=routes_yaml)
    runner = app.state.runner
    runner.pricing = _TierPricing()

    # Exact counter returning 95,000 tokens (above 90k low-tier safety cap, below 1M full window).
    async def fake_count(upstream: str, payload: dict[str, Any]) -> int:
        return 95_000

    runner.count_tokens = fake_count
    body = prompt("classify this", stream=False)

    # 1) internal_classifier at 95k tokens skips claude/fake-haiku (90k cap) and falls to aistudio/fake-flash.
    out_hi = run(runner.run(InboundRequest(
        path="/v1/messages", payload=body, headers={}, body_bytes=350_000,
        client_model="offload-classifier", routing_model="offload-classifier",
        stream=False, request_class="internal_classifier", internal_classifier=True,
    )))
    assert out_hi.status == 200 and transport.calls[0].body["model"] == "aistudio/fake-flash"

    # 2) internal_classifier at 60k tokens fits within 90k low-price cap -> uses claude/fake-haiku!
    async def fake_count_small(upstream: str, payload: dict[str, Any]) -> int:
        return 60_000

    runner.count_tokens = fake_count_small
    out_lo = run(runner.run(InboundRequest(
        path="/v1/messages", payload=body, headers={}, body_bytes=200_000,
        client_model="offload-classifier", routing_model="offload-classifier",
        stream=False, request_class="internal_classifier", internal_classifier=True,
    )))
    assert out_lo.status == 200 and transport.calls[1].body["model"] == "claude/fake-haiku"

    # 3) Normal (non-classifier) request at 95k tokens is NOT capped by the 90k classifier low-tier limit.
    runner.count_tokens = fake_count
    out_norm = run(runner.run(InboundRequest(
        path="/v1/messages", payload=body, headers={}, body_bytes=350_000,
        client_model="general-fast", routing_model="general-fast",
        stream=False, request_class="main", internal_classifier=False,
    )))
    assert out_norm.status == 200 and transport.calls[2].body["model"] == "claude/fake-haiku"


def test_per_route_member_input_budget_and_per_candidate_classifier_probe_retrim(
    tmp_path: Path,
) -> None:
    """Each candidate in offload-classifier trims the probe to its OWN window (e.g. 500k Gemini vs 90k Haiku)."""
    from mpgateway.offload_wiring import OffloadWiring
    from mpgateway.context import validate_compaction
    from mpgateway.routing import InboundRequest
    from mpgateway_offload import offload_eval as E
    from mpgateway_offload import offload_policy as P
    from mpgateway_offload.decisions import DEFAULT_DECISION_POLICY

    routes_yaml = """
routes:
  reasoning:
    - {upstream: claude/fake-opus, provider: anthropic}
  offload:
    - {upstream: codex/fake-luna, provider: openai}
  offload-classifier:
    - {upstream: aistudio/fake-flash, provider: anthropic, input_budget: 20000}
    - {upstream: claude/fake-haiku, provider: anthropic, input_budget: 4500}
  general-fast:
    - {upstream: claude/fake-haiku, provider: anthropic}
premium_routes:
  - reasoning
"""
    # Build a multi-turn conversation (~7000 tokens slimmed) where:
    # - aistudio/fake-flash (20k window) gets the FULL unelided probe (0 messages elided) -> returns 429
    # - claude/fake-haiku (4.5k route-member window) dynamically re-trims the probe to <=4.5k (eliding middle history)
    #   and answers with a valid offload verdict citing only unelided message 0!
    big_mid = "historical diagnostic line " * 180
    req = {
        "model": "reasoning",
        "max_tokens": 1024,
        "system": [{"type": "text", "text": "Never touch production."}],
        "tools": [{"name": "Bash", "description": "Run cmd",
                   "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
        "messages": [
            {"role": "user", "content": "Baseline recorded: 148 tests green, 56 mutants killed."},
            {"role": "assistant", "content": "Middle note 1: " + big_mid},
            {"role": "user", "content": "Middle note 2: " + big_mid},
            {"role": "assistant", "content": "Middle note 3: " + big_mid},
            {"role": "user", "content": "Middle note 4: " + big_mid},
            {"role": "assistant", "content": "Recorded."},
            {"role": "user", "content": "Report recorded status."},
        ],
    }
    verdict = {
        "decision": "offload",
        "category": "known_information",
        "needs": {k: False for k in P.NEEDS},
        "current_task": {
            "kind": "user_message",
            "input_refs": ["/messages/6/content"],
            "objective": "Report recorded facts",
            "anchor": {"ref": "/messages/6/content", "quote": "Report recorded status."},
            "must_do": ["Report recorded status"],
            "not_required": [],
            "known_state": [],
        },
        "evidence": ["/messages/6/content"],
        "constraints": ["/system"],
        "recited": [{"claim": "148 tests green", "ref": "/messages/0/content",
                     "quote": "148 tests green, 56 mutants killed"}],
        "new_decision_required": False,
        "unresolved": [],
        "reason": "Restatement only",
    }
    from wave8_gateway_support import chat_sse
    transport = FakeTransport(
        # 1) aistudio/fake-flash (20k window) gets full probe -> 429 rate limit
        (429, {"type": "error", "error": {"type": "rate_limit_error", "message": "quota"}}),
        # 2) claude/fake-haiku (4.5k window) gets dynamically re-trimmed probe -> returns valid verdict
        (200, sse(message_events({"type": "text", "text": json.dumps(verdict)}))),
        # 3) offload handoff to codex/fake-luna -> returns final answer
        (200, chat_sse("All 148 tests green.")),
    )
    app = build(tmp_path, transport, routes=routes_yaml)
    runner = app.state.runner
    table = app.state.config_loader.table()
    # Verify per-route-member input_budget only applies to offload-classifier, NOT general-fast!
    assert table.candidate_spec("offload-classifier", "claude-fake-haiku").input_budget == 4500
    assert table.candidate_spec("general-fast", "claude-fake-haiku").input_budget is None

    def byte_tok(species: str, payload: dict[str, Any]) -> int:
        return max(1, len(E.encoded(payload)) // 4)

    wiring = OffloadWiring(
        policy=lambda: {**DEFAULT_DECISION_POLICY, "enabled": False},
        claude_features=lambda: None,
        data_dir=tmp_path / "ow",
        classifier_route="offload-classifier",
        offload_route="offload",
        ledger=None,
        compaction=lambda: validate_compaction({}),
        apply=True,
        declaration=app.state.config_loader.table,
        budget_for=runner.budget_for,
        health=runner.health,
        count_model=byte_tok,
        human_guard=False,
    )
    (tmp_path / "ow").mkdir()

    async def dispatch(route_name: str, sub_payload: dict[str, Any], sub_headers: Any, sub_dialect: str, **kw: Any) -> Any:
        from mpgateway.app import outcome_response
        sub_inbound = InboundRequest(
            path="/v1/messages", payload=sub_payload, headers=sub_headers,
            body_bytes=len(E.encoded(sub_payload)), client_model=str(sub_payload.get("model") or route_name),
            routing_model=route_name, stream=bool(sub_payload.get("stream")),
            request_class=kw.get("request_class") or "none",
            internal_classifier=bool(kw.get("internal_classifier")),
            offload_retrim=kw.get("retrim"),
        )
        outcome = await runner.run(sub_inbound)
        resp, _ = outcome_response(outcome, sub_dialect, bool(sub_payload.get("stream")))
        return resp

    resp = run(wiring.handle(payload=req, headers={}, body_bytes=len(E.encoded(req)), run_route=dispatch))
    assert resp is not None and resp.status_code == 200
    assert [c.body["model"] for c in transport.calls] == [
        "aistudio/fake-flash", "claude/fake-haiku", "codex/fake-luna"
    ]
    # Candidate 1 (20k flash) received UNELIDED full slimmed probe;
    # Candidate 2 (4.5k haiku) received RE-TRIMMED probe with middle messages elided!
    flash_outer = json.loads(transport.calls[0].body["messages"][0]["content"][0]["text"])
    haiku_outer = json.loads(transport.calls[1].body["messages"][0]["content"][0]["text"])
    assert "elided_message_indices" not in flash_outer
    assert haiku_outer.get("elided_message_indices"), "Haiku 4.5k window must elide middle messages"
    assert len(E.encoded(transport.calls[1].body)) < len(E.encoded(transport.calls[0].body))
    run(wiring.stop())
    rows = [json.loads(line) for line in (tmp_path / "ow" / "offload-decisions.jsonl").read_text().splitlines()]
    assert rows[0]["action"] == "offload" and rows[0]["elided_messages"] == len(haiku_outer["elided_message_indices"])

    # Verify /__routes exposes per-route effective_budget & effective_source for WebUI display.
    async def check_routes_view():
        async with client(app) as c:
            return (await c.get("/__routes")).json()

    rv = run(check_routes_view())
    cls_entries = rv["context"]["by_route"]["offload-classifier"]
    gf_entries = rv["context"]["by_route"]["general-fast"]
    assert cls_entries["claude-fake-haiku"]["route_input_budget"] == 4500
    assert cls_entries["claude-fake-haiku"]["effective_budget"] == 4500
    assert cls_entries["claude-fake-haiku"]["effective_source"] == "route"
    assert gf_entries["claude-fake-haiku"]["route_input_budget"] is None
    assert gf_entries["claude-fake-haiku"]["effective_budget"] is None
    assert gf_entries["claude-fake-haiku"]["effective_source"] == "passthrough"


def test_compaction_empty_or_thinking_only_response_falls_through_and_preserves_ledger(tmp_path: Path) -> None:
    """Compaction summarization must never accept thinking-only/empty text as 200 or clear the ledger."""
    from mpgateway.context import CompactionLedger
    from mpgateway.routing import InboundRequest
    from mpgateway.shaping import session_key

    routes_yaml = """
routes:
  reasoning:
    - {upstream: aistudio/fake-gemini, provider: anthropic}
    - {upstream: claude/fake-opus, provider: anthropic}
"""
    thinking_only = (200, sse(message_events({"type": "thinking", "thinking": "pondering summary..."})))
    blank_text = (200, sse(message_events({"type": "text", "text": "   \n  "})))
    good_summary = (200, sse(message_events(
        {"type": "thinking", "thinking": "drafting"},
        {"type": "text", "text": "Summary: all state preserved."},
    )))

    # Case 1: Candidate 1 returns thinking-only on compaction -> rejected as empty_text_response,
    # falls through to Candidate 2 which returns summary text and clears the ledger.
    (tmp_path / "case1").mkdir()
    transport = FakeTransport(thinking_only, good_summary)
    app = build(tmp_path / "case1", transport, routes=routes_yaml)
    runner = app.state.runner
    ledger = CompactionLedger(tmp_path / "case1" / "ledger.json")
    runner.ledger = ledger
    headers = {"x-claude-code-request-class": "compaction", "x-claude-code-session-id": "sess-compact-1"}
    body = {
        "model": "reasoning",
        "max_tokens": 4096,
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "messages": [
            {"role": "user", "content": "Long conversation history"},
            {"role": "assistant", "content": "Ack"},
            {"role": "user", "content": "Summarize the conversation so far."},
        ],
    }
    sid = session_key(headers, body)
    assert sid
    ledger.record(sid, 860_000, 100_000, "aistudio-fake-gemini")
    assert sid in ledger.entries

    out = run(runner.run(InboundRequest(
        path="/v1/messages", payload=body, headers=headers, body_bytes=100_000,
        client_model="reasoning", routing_model="reasoning",
        stream=True, request_class="compaction",
    )))
    assert out.status == 200
    assert [c.body["model"] for c in transport.calls] == ["aistudio/fake-gemini", "claude/fake-opus"]
    assert "Summary: all state preserved." in json.dumps(out.body or "")
    assert sid not in ledger.entries, "successful non-empty compaction clears ledger"
    assert ledger.stats()["counts"].get("compaction_seen") == 1

    # Case 2: All candidates return empty/thinking-only -> gateway returns error AND preserves ledger!
    (tmp_path / "case2").mkdir()
    transport2 = FakeTransport(thinking_only, blank_text)
    app2 = build(tmp_path / "case2", transport2, routes=routes_yaml)
    runner2 = app2.state.runner
    ledger2 = CompactionLedger(tmp_path / "case2" / "ledger.json")
    runner2.ledger = ledger2
    ledger2.record(sid, 860_000, 100_000, "aistudio-fake-gemini")

    out2 = run(runner2.run(InboundRequest(
        path="/v1/messages", payload=body, headers=headers, body_bytes=100_000,
        client_model="reasoning", routing_model="reasoning",
        stream=True, request_class="compaction",
    )))
    assert out2.kind == "exhausted" and isinstance(out2.body, dict) and out2.body.get("type") == "error"
    assert [c.body["model"] for c in transport2.calls] == ["aistudio/fake-gemini", "claude/fake-opus"]
    assert sid in ledger2.entries, "failed empty compaction must NOT clear the compaction ledger"
    assert ledger2.stats()["counts"].get("compaction_seen", 0) == 0


def test_forward_upstream_blocks_prefix_escape_and_traversal(tmp_path: Path) -> None:
    """Fallback forwarding must never let .. or encoded dot-segments escape the base URL prefix."""
    from mpgateway.executor import UpstreamResponse
    from mpgateway.routing import _resolve_forward_url

    base = "http://cli-proxy-api:8317/v1"
    assert _resolve_forward_url(base, "v1/embeddings?x=1") == "http://cli-proxy-api:8317/v1/embeddings?x=1"
    assert _resolve_forward_url(base, "models") == "http://cli-proxy-api:8317/v1/models"
    for bad in (
        "../v0/management/config",
        "v1/../v0/management/config",
        "%2e%2e/v0/management/config",
        "v1/%2e%2e/v0/management/config",
        "v1/%2e%2e%2fv0/management/config",
        "v1/%252e%252e/v0/management/config",
        "v1/foo\\bar",
        "v1/foo#frag",
        "v1/foo\r\nX-Inject: 1",
    ):
        assert _resolve_forward_url(base, bad) is None, bad

    forwarded: list[str] = []

    class _ForwardTransport(FakeTransport):
        async def forward_request(self, method: str, url: str, headers: Any, body: bytes, *, secret_ref_name: str | None = None) -> Any:
            forwarded.append(url)
            return UpstreamResponse(200, {"content-type": "application/json"}, b'{"ok":true}')

    app = build(tmp_path, _ForwardTransport())
    runner = app.state.runner
    assert run(runner.forward_upstream("GET", "v1/../v0/management/config", {}, b"")) is None
    assert run(runner.forward_upstream("GET", "%2e%2e/v0/management/config", {}, b"")) is None
    assert forwarded == []
    ok_resp = run(runner.forward_upstream("GET", "v1/models?limit=1", {}, b""))
    assert ok_resp is not None and ok_resp.status_code == 200
    assert forwarded == ["http://upstream.invalid/v1/models?limit=1"]

