"""Regression tests for G1 (M2 gateway request path consolidation)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import yaml

from mpgateway.admission import AdmissionBarrier
from mpgateway.app import create_gateway_app
from mpgateway.bifrost_logs import BifrostLogRecord, bifrost_log_row
from mpgateway.codecs import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    OpenAIChatSseToAnthropic,
    anthropic_to_gemini,
    anthropic_to_openai_chat,
    anthropic_to_openai_responses,
)
from mpgateway.config import CandidateSpec, GatewayConfigLoader
from mpgateway.context import ContextProbe, overrides_document
from mpgateway.executor import AnthropicEvent, CandidateStream, GatewayExecutor, MessageAggregator, UpstreamResponse
from mpgateway.failures import from_http, local
from mpgateway.health import CooldownSettings, HealthStore
from mpgateway.providers import ProviderRequest, build_default_provider_registry
from mpgateway.responses import anthropic_sse
from mpgateway.routing import InboundRequest, RouteRunner, RouteSettings
from mpgateway.state import CoalescingJsonWriter
from mpgateway.streams import _Peek
from mpgateway.telemetry import BoundedTelemetrySink
from mpgateway.turnguard import LiveEventFilter, strip_fabricated_turn_openai
from mpgateway.websearch import system_text

from wave8_gateway_support import BASE, ROUTES, FakeTransport, build, chat_sse, client, error_body, message_events, prompt, sse


def _run(coro):
    return asyncio.run(coro)


def _make_runner(
    tmp_path: Path,
    transport: Any,
    routes_yaml: str = ROUTES,
    *,
    plugins: Any = None,
    settings: RouteSettings | None = None,
    overrides: dict[str, Any] | None = None,
    log_sink: Any = None,
    telemetry: Any = None,
    health: HealthStore | None = None,
    count_tokens: Any = None,
) -> tuple[RouteRunner, GatewayConfigLoader, BoundedTelemetrySink, list[dict[str, Any]]]:
    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text(routes_yaml, encoding="utf-8")
    loader = GatewayConfigLoader(routes_file, upstream_base_url=BASE, reload_policy="last_good")
    tel = telemetry if telemetry is not None else BoundedTelemetrySink()
    logged: list[dict[str, Any]] = []

    class _Sink:
        def submit(self, rec: dict[str, Any]) -> bool:
            logged.append(dict(rec))
            return True

    ov_doc = None
    if overrides is not None:
        ov_path = tmp_path / "overrides.json"
        ov_path.write_text(json.dumps(overrides), encoding="utf-8")
        ov_doc = overrides_document(ov_path)
    runner = RouteRunner(
        config_loader=loader,
        executor=GatewayExecutor(registry=build_default_provider_registry()),
        transport=transport,
        health=health or HealthStore(tmp_path / "health.json"),
        overrides=ov_doc,
        plugins=plugins,
        settings=settings,
        data_dir=tmp_path / "data",
        telemetry=tel,
        log_sink=log_sink if log_sink is not None else _Sink(),
        count_tokens=count_tokens,
    )
    return runner, loader, tel, logged


# ── P0 tests ──────────────────────────────────────────────────────────────────


def test_g01_generic_live_outcome_settles_pending_closes_stream_and_releases_gate(tmp_path: Path) -> None:
    """G-01: Exiting _generic_live_outcome with an unfinished peek.pending must not NameError."""
    runner, loader, _, _ = _make_runner(tmp_path, FakeTransport())
    table = loader.table()
    candidate = table.candidate_spec("main", "claude-api-alpha-1")
    assert candidate is not None

    closed = False
    released = False

    class _FakeStream:
        headers_at = 0.0
        upstream_stream = True

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    async def drive() -> None:
        nonlocal released
        pending = asyncio.get_running_loop().create_future()

        def release() -> None:
            nonlocal released
            released = True

        req = InboundRequest(
            path="/v1/chat/completions",
            payload={"model": "main", "messages": [{"role": "user", "content": "hi"}]},
            headers={},
            body_bytes=32,
            client_model="main",
            routing_model="main",
            stream=True,
            client_dialect="openai",
        )
        from mpgateway.routing import _RunState
        state = _RunState(request=req, table=table, started=0.0)
        start_ev = AnthropicEvent("message_start", {"type": "message_start", "message": {"id": "m1", "usage": {}}}, b"")
        peek = _Peek(prefix=[start_ev], pending=pending, complete=False)
        outcome = runner._generic_live_outcome(state, _FakeStream(), peek, candidate, {}, release=release)
        assert outcome.stream is not None
        ait = outcome.stream.__aiter__()
        # Prime the generator so it enters the try block and yields the prefix event, then close while pending is unfinished.
        first = await ait.__anext__()
        assert first
        await ait.aclose()
        assert pending.cancelled() or pending.done()
        assert closed is True
        assert released is True

    _run(drive())


def test_g02_responses_passthrough_preserves_tools_and_reasoning_for_routes_yaml(tmp_path: Path) -> None:
    """G-02: POST /v1/responses passes through directly to CPA /v1/responses for openai/gemini routes.yaml candidates."""
    responses_reply = {
        "id": "resp_1",
        "object": "response",
        "status": "completed",
        "model": "codex/gamma-3",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}],
        "usage": {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14},
    }
    transport = FakeTransport()
    transport.json_replies.append((200, json.dumps(responses_reply).encode()))
    runner, loader, _, _ = _make_runner(tmp_path, transport)
    app = create_gateway_app(loader, runner=runner, barrier=AdmissionBarrier(), telemetry=BoundedTelemetrySink())
    body = {
        "model": "plain-direct",
        "input": "search something",
        "tools": [{"type": "web_search"}, {"type": "apply_patch"}],
        "reasoning": {"effort": "high"},
        "max_output_tokens": 32000,
        "stream": False,
    }

    async def go():
        async with client(app) as c:
            return await c.post("/v1/responses", json=body)

    resp = _run(go())
    assert resp.status_code == 200
    assert len(transport.calls) == 1
    sent = transport.calls[0]
    assert sent.url == f"{BASE}/responses"
    assert sent.dialect == "responses"
    assert sent.body["tools"] == [{"type": "web_search"}, {"type": "apply_patch"}]
    assert sent.body["reasoning"] == {"effort": "high"}
    assert sent.body["max_output_tokens"] == 32000


def test_g03_native_claude_automode_reasoning_refusal_is_terminal(tmp_path: Path) -> None:
    """G-03: Native Claude reasoning_extraction refusal on automode_protocol must NOT fall back to candidate 2."""
    refusal = message_events(stop="refusal", stop_details={"type": "refusal", "category": "reasoning_extraction"})
    allow = message_events({"type": "text", "text": '{"allow": true}'})
    transport = FakeTransport((200, sse(refusal)), (200, sse(allow)))

    class _StubPlugins:
        def __init__(self) -> None:
            self.verdicts: list[str] = []

        def prepare_candidate_payload(self, cand, body):
            return body

        def rewrite_json_response_tools(self, msg, **kw):
            return msg

        def validate_classifier_reply(self, msg, protocol, cid):
            verdict = "refusal" if msg.get("stop_reason") == "refusal" else "valid"
            self.verdicts.append(verdict)
            return verdict

    plugins = _StubPlugins()
    runner, _, _, _ = _make_runner(tmp_path, transport, plugins=plugins)
    req = InboundRequest(
        path="/v1/messages",
        payload=prompt("main"),
        headers={},
        body_bytes=64,
        client_model="main",
        routing_model="main",
        stream=False,
        automode_protocol="block",
    )
    outcome = _run(runner.run(req))
    assert outcome.status == 200
    assert outcome.body["stop_reason"] == "refusal"
    assert len(transport.calls) == 1, "Candidate 2 must never be called after terminal automode refusal"
    assert plugins.verdicts == ["refusal"]


def test_g05_server_review_non_stream_safeguard_replay_cut_and_pin(tmp_path: Path) -> None:
    """G-05: Official Claude Server Review preserves stream=False, replays safeguard_results/container, cuts cleanly, and enforces pure-claude pin."""
    routes = """\
routes:
  pure-claude:
    - upstream: claude/sonnet-4
      provider: anthropic
  mixed:
    - upstream: claude/sonnet-4
      provider: anthropic
    - upstream: codex/gamma-3
      provider: openai
"""
    # 1) Non-stream review call keeps stream=False and captures safeguard_results + container.
    review_json = {
        "id": "msg_rev",
        "type": "message",
        "role": "assistant",
        "model": "claude/sonnet-4",
        "content": [{"type": "text", "text": "safe"}],
        "stop_reason": "end_turn",
        "container": {"id": "cnt_1"},
        "safeguard_results": {"decision": "allow"},
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }
    class _JsonStreamTransport(FakeTransport):
        async def send_stream(self, req, timeout):
            self.calls.append(req)
            return UpstreamResponse(200, {"content-type": "application/json"}, body=json.dumps(review_json).encode())

    transport = _JsonStreamTransport()
    runner, loader, _, _ = _make_runner(tmp_path, transport, routes)
    req = InboundRequest(
        path="/v1/messages",
        payload={**prompt("pure-claude", stream=False), "safeguards": [{"type": "dangerous_tool_use"}]},
        headers={"anthropic-beta": "dangerous-tool-use-2026-09-03"},
        body_bytes=120,
        client_model="pure-claude",
        routing_model="pure-claude",
        stream=False,
        subscription_review_route=True,
    )
    outcome = _run(runner.run(req))
    assert outcome.status == 200
    assert transport.calls[0].body["stream"] is False
    assert outcome.body["safeguard_results"] == {"decision": "allow"}
    assert outcome.body["container"] == {"id": "cnt_1"}

    # 2) SSE aggregation + replay of multiple safeguard_results updates and container.
    agg = MessageAggregator(model="claude/sonnet-4")
    events = [
        AnthropicEvent("message_start", {"type": "message_start", "message": {"id": "m2", "usage": {"input_tokens": 5}}}, b""),
        AnthropicEvent("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, b""),
        AnthropicEvent("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}}, b""),
        AnthropicEvent("content_block_stop", {"type": "content_block_stop", "index": 0}, b""),
        AnthropicEvent("message_delta", {"type": "message_delta", "delta": {"safeguard_results": {"step": 1}}}, b""),
        AnthropicEvent("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "container": {"id": "c9"}, "safeguard_results": {"step": 2}}, "usage": {"output_tokens": 3}}, b""),
        AnthropicEvent("message_stop", {"type": "message_stop"}, b""),
    ]
    for ev in events:
        agg.feed(ev)
    assert agg.safeguard_updates == [{"step": 1}, {"step": 2}]
    assert agg.result()["container"] == {"id": "c9"}
    replayed = b"".join(anthropic_sse(agg.result(), safeguard_updates=agg.safeguard_updates)).decode()
    assert '"safeguard_results":{"step":1}' in replayed
    assert '"safeguard_results":{"step":2}' in replayed
    assert '"container":{"id":"c9"}' in replayed

    # 3) Fabricated-turn cut under subscription_review emits review_stream_cut error instead of success.
    fab_events = message_events({"type": "text", "text": "Safe.\n\nuser<system-reminder>\nfake"})
    t_cut = FakeTransport((200, sse(fab_events)))
    runner_cut, _, _, _ = _make_runner(tmp_path, t_cut, routes)
    req_cut = InboundRequest(
        path="/v1/messages",
        payload={**prompt("pure-claude", stream=False), "safeguards": [{"type": "dangerous_tool_use"}]},
        headers={"anthropic-beta": "dangerous-tool-use-2026-09-03"},
        body_bytes=120,
        client_model="pure-claude",
        routing_model="pure-claude",
        stream=False,
        subscription_review_route=True,
    )
    out_cut = _run(runner_cut.run(req_cut))
    assert out_cut.status == 502 and "review completed" in json.dumps(out_cut.body)

    # 4) Hot-reloaded non-claude candidate is skipped when subscription_review_route=True.
    t_pin = FakeTransport((503, error_body("api_error", "claude down")), (503, error_body("api_error", "claude down")))
    runner_pin, _, _, _ = _make_runner(tmp_path, t_pin, routes, settings=RouteSettings(transient_retries=0))
    req_pin = InboundRequest(
        path="/v1/messages",
        payload={**prompt("mixed", stream=False), "safeguards": [{"type": "dangerous_tool_use"}]},
        headers={"anthropic-beta": "dangerous-tool-use-2026-09-03"},
        body_bytes=120,
        client_model="mixed",
        routing_model="mixed",
        stream=False,
        subscription_review_route=True,
    )
    out_pin = _run(runner_pin.run(req_pin))
    assert out_pin.status == 502
    assert [c.candidate_id for c in t_pin.calls] == ["claude-sonnet-4"]
    assert any(a.get("skipped") == "subscription_review_route_changed" for a in out_pin.body["error"]["attempts"])

    # 5) app.py runs automode identification even when subscription_review=True.
    called_automode = []

    class _AutomodePlugins:
        async def intercept(self, *, payload, headers, dialect, path, skip_harness=False):
            called_automode.append(skip_harness)
            return {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "classified"}]}

    app = create_gateway_app(loader, runner=runner, barrier=AdmissionBarrier(), telemetry=BoundedTelemetrySink(),
                             plugins=_AutomodePlugins())

    async def call_app():
        async with client(app) as c:
            return await c.post(
                "/v1/messages",
                json={**prompt("pure-claude"), "safeguards": [{"type": "dangerous_tool_use"}]},
                headers={"anthropic-beta": "dangerous-tool-use-2026-09-03"},
            )

    res = _run(call_app())
    assert res.status_code == 200 and called_automode == [True]


def test_g06_live_sse_tool_filter_ordering_commit_finish_and_cancel(tmp_path: Path) -> None:
    """G-06: Real HarnessWiring + HarnessTranslator + ContinuationEngine clears cont._pending on premature EOF and mid-stream error, and commits on clean completion."""
    from mpgateway.plugins import load_plugin_bundle

    routes = """\
routes:
  main:
    - upstream: antigravity/gemini-3-flash
      provider: gemini
"""
    coding_payload = {
        "model": "main",
        "max_tokens": 256,
        "stream": True,
        "tools": [
            {"name": "Read", "description": "Read file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["file_path"]}},
            {"name": "Edit", "description": "Edit file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}}, "required": ["file_path", "old_string", "new_string"]}},
            {"name": "Write", "description": "Write file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}}, "required": ["file_path", "content"]}},
        ],
        "messages": [{"role": "user", "content": "Update /tmp/demo.py"}],
    }
    # OpenAI Chat SSE emitting replace_file_content with StartLine/EndLine -> Tier-3 ContinuationPlan (Read step1).
    tool_args = json.dumps({
        "TargetFile": "/tmp/demo.py",
        "TargetContent": "old_val = 1",
        "ReplacementContent": "new_val = 2",
        "StartLine": 1,
        "EndLine": 5,
        "AllowMultiple": False,
        "Instruction": "update value",
    })
    prefix_chunks = [
        {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Editing now."}}]},
        {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_opt_1", "type": "function", "function": {"name": "replace_file_content", "arguments": tool_args}}]}}]},
    ]
    terminal_chunks = [
        {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"id": "c1", "object": "chat.completion.chunk", "choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 6}},
    ]

    def _chat_bytes(chunks: list[dict[str, Any]], *, done: bool) -> bytes:
        body = b"".join(f"data: {json.dumps(c, separators=(',', ':'))}\n\n".encode() for c in chunks)
        return body + (b"data: [DONE]\n\n" if done else b"")

    def _make_real_harness_runner(subdir: str, transport: Any):
        sub = tmp_path / subdir
        sub.mkdir()
        bundle = load_plugin_bundle(enable_harness=True, data_dir=sub)
        assert bundle is not None and bundle.harness is not None
        runner, _, _, logged = _make_runner(
            sub, transport, routes, plugins=bundle,
            settings=RouteSettings(agy_fail_closed=False, live_peek_seconds=0.01),
        )
        return runner, bundle, logged

    # 1) Premature EOF (no finish_reason / no [DONE]): ContinuationEngine._pending MUST stay empty!
    async def premature_eof_stream(req):
        yield _chat_bytes(prefix_chunks, done=False)

    r_eof, b_eof, log_eof = _make_real_harness_runner("eof", FakeTransport(premature_eof_stream))

    async def drive(runner):
        outcome = await runner.run(InboundRequest(
            path="/v1/messages", payload=coding_payload, headers={}, body_bytes=200,
            client_model="main", routing_model="main", stream=True,
        ))
        assert outcome.stream is not None
        return b"".join([chunk async for chunk in outcome.stream])

    wire_eof = _run(drive(r_eof))
    assert b"event: error" in wire_eof
    assert b_eof.harness.translator is not None
    assert list(b_eof.harness.translator.continuations._pending) == []
    assert list(b_eof.harness.translator.continuations._id_to_pending) == []
    assert log_eof[-1]["status"] == "error"

    # 2) Mid-stream error after frame #1: ContinuationEngine._pending MUST stay empty!
    async def mid_error_stream(req):
        yield _chat_bytes(prefix_chunks, done=False)
        yield b'data: {"error":{"type":"api_error","message":"upstream reset"}}\n\n'

    r_err, b_err, log_err = _make_real_harness_runner("mid_err", FakeTransport(mid_error_stream))
    wire_err = _run(drive(r_err))
    assert b"event: error" in wire_err
    assert b_err.harness.translator is not None
    assert list(b_err.harness.translator.continuations._pending) == []
    assert list(b_err.harness.translator.continuations._id_to_pending) == []
    assert log_err[-1]["status"] == "error"

    # 3) Clean terminal completion: ContinuationEngine._pending MUST commit the step1 plan AND wire rewrites tool!
    r_ok, b_ok, log_ok = _make_real_harness_runner(
        "ok", FakeTransport((200, _chat_bytes(prefix_chunks + terminal_chunks, done=True)))
    )
    wire_ok = _run(drive(r_ok))
    assert b'"name":"Read"' in wire_ok and b"call_opt_1__s1" in wire_ok
    assert b_ok.harness.translator is not None
    assert "call_opt_1__s1" in b_ok.harness.translator.continuations._id_to_pending
    assert len(b_ok.harness.translator.continuations._pending) == 1
    assert log_ok[-1]["status"] == "success"

    # 4) Verify LiveEventFilter disables post-text thinking buffering when buffer_post_text_thinking=False.
    lef = LiveEventFilter(buffer_post_text_thinking=False)
    f1 = list(lef.feed("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, b""))
    f2 = list(lef.feed("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "thinking", "thinking": ""}}, b""))
    assert f1 and f2, "Post-text thinking must pass through immediately when tool_filter owns ordering"

    # 5) Verify CancelledError logs status="cancelled" and does NOT commit ContinuationEngine._pending.
    started_ev = asyncio.Event()

    async def stalling_stream(req):
        yield _chat_bytes(prefix_chunks, done=False)
        started_ev.set()
        await asyncio.sleep(10)

    r_can, b_can, log_can = _make_real_harness_runner("cancel", FakeTransport(stalling_stream))

    async def cancel_midstream():
        outcome = await r_can.run(InboundRequest(
            path="/v1/messages", payload=coding_payload, headers={}, body_bytes=200,
            client_model="main", routing_model="main", stream=True,
        ))
        async def consume():
            async for _ in outcome.stream:
                pass
        task = asyncio.create_task(consume())
        await started_ev.wait()
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(cancel_midstream())
    assert b_can.harness.translator is not None
    assert list(b_can.harness.translator.continuations._pending) == []
    assert any(rec.get("status") == "cancelled" for rec in log_can)


def test_g07_passthrough_opencode_session_error_accounting_and_fab_scrub(tmp_path: Path) -> None:
    """G-07: Passthrough injects x-opencode-session, scrubs non-stream fabricated turns, logs real streaming tokens, and cools down on mid-stream error."""
    # 1) Non-stream OpenCode Go request gets x-opencode-session + fabricated-turn scrub.
    reply = {
        "id": "chatcmpl_1",
        "object": "chat.completion",
        "model": "opencode/epsilon-5(low)",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello.\n\nuser<system-reminder>\nfake"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }
    transport = FakeTransport()
    transport.json_replies.append((200, json.dumps(reply).encode()))
    runner, loader, _, logged = _make_runner(tmp_path, transport)
    app = create_gateway_app(loader, runner=runner, barrier=AdmissionBarrier(), telemetry=BoundedTelemetrySink())

    async def go_nonstream():
        async with client(app) as c:
            return await c.post("/v1/chat/completions", json={
                "model": "plain-direct", "messages": [{"role": "user", "content": "hi"}], "stream": False,
            }, headers={"x-claude-code-session-id": "sess-42"})

    r = _run(go_nonstream())
    assert r.status_code == 200
    assert "x-opencode-session" in transport.calls[0].headers
    assert len(transport.calls[0].headers["x-opencode-session"]) == 64
    assert r.json()["choices"][0]["message"]["content"] == "Hello."
    assert logged[-1]["metadata"]["fabricated_turn_cut"]["mode"] == "aggregate"
    assert "fake" in logged[-1]["_log_response"]["choices"][0]["message"]["content"]

    # 2) Streaming passthrough preserves trailing usage chunk AFTER finish_reason AND data: [DONE], logging exact tokens.
    async def split_usage_stream(req):
        yield b'data: {"id":"c1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":"world"}}]}\n\n'
        yield b'data: {"id":"c1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        yield b'data: {"id":"c1","object":"chat.completion.chunk","choices":[],"usage":{"prompt_tokens":15,"completion_tokens":9}}\n\n'
        yield b'data: [DONE]\n\n'

    t_stream = FakeTransport(split_usage_stream)
    runner2, loader2, _, logged2 = _make_runner(tmp_path, t_stream)
    app2 = create_gateway_app(loader2, runner=runner2, barrier=AdmissionBarrier(), telemetry=BoundedTelemetrySink())

    async def go_stream():
        async with client(app2) as c:
            return await c.post("/v1/chat/completions", json={
                "model": "plain-direct", "messages": [{"role": "user", "content": "hi"}], "stream": True,
            })

    r2 = _run(go_stream())
    assert r2.status_code == 200 and b"world" in r2.content
    assert b'"prompt_tokens":15' in r2.content and b'"completion_tokens":9' in r2.content
    assert b"data: [DONE]" in r2.content
    assert logged2[-1]["prompt_tokens"] == 15 and logged2[-1]["completion_tokens"] == 9

    # 3) Mid-stream error in passthrough cools down candidate instead of marking success.
    async def err_stream(req):
        yield b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"part"}}]}\n\n'
        yield b'data: {"error":{"type":"api_error","message":"boom"}}\n\n'

    t_err = FakeTransport(err_stream)
    runner3, loader3, _, logged3 = _make_runner(tmp_path, t_err)
    app3 = create_gateway_app(loader3, runner=runner3, barrier=AdmissionBarrier(), telemetry=BoundedTelemetrySink())

    async def go_err():
        async with client(app3) as c:
            return await c.post("/v1/chat/completions", json={
                "model": "plain-direct", "messages": [{"role": "user", "content": "hi"}], "stream": True,
            })

    _run(go_err())
    assert "plain-direct" in runner3.health.cooldowns()
    assert logged3[-1]["status"] == "error"


def test_g09_compaction_recovery_shared_across_candidates(tmp_path: Path) -> None:
    """G-09: CompactionRecovery is created once per request so max_calls and prefix cache span candidate fallbacks."""
    routes = """\
routes:
  main:
    - upstream: claude-api/alpha-1
      provider: anthropic
    - upstream: claude/delta-4
      provider: anthropic
"""
    call_count = 0

    async def responder(req: ProviderRequest):
        nonlocal call_count
        call_count += 1
        # Candidate 1 fails too_long on full body, succeeds on split prefix (call 2), fails 503 on reattach (call 3).
        if "alpha-1" in req.body["model"]:
            if call_count == 1:
                return UpstreamResponse(400, {}, error_body("invalid_request_error", "prompt is too long: 300000 tokens > 200000"))
            if call_count == 2:
                return UpstreamResponse(200, {"content-type": "text/event-stream"},
                                        stream=_bytes_stream(sse(message_events({"type": "text", "text": "prefix summary"}))))
            return UpstreamResponse(503, {}, error_body("api_error", "down"))
        # Candidate 2 fails too_long on full body (call 4), then succeeds on reattach using cached prefix summary (call 5).
        if call_count == 4:
            return UpstreamResponse(400, {}, error_body("invalid_request_error", "prompt is too long: 300000 tokens > 200000"))
        return UpstreamResponse(200, {"content-type": "text/event-stream"},
                                stream=_bytes_stream(sse(message_events({"type": "text", "text": "final compact"}))))

    async def _bytes_stream(data: bytes):
        yield data

    class _DynamicTransport:
        def __init__(self) -> None:
            self.calls: list[ProviderRequest] = []

        async def send_stream(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse:
            self.calls.append(req)
            return await responder(req)

        async def send_json(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse:
            return await self.send_stream(req, timeout)

    transport = _DynamicTransport()
    runner, _, _, _ = _make_runner(tmp_path, transport, routes)
    messages = [
        {"role": "user", "content": "turn 1 " + "x" * 200},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "turn 2 " + "y" * 200},
        {"role": "assistant", "content": "reply 2"},
        {"role": "user", "content": "compact everything now"},
    ]
    req = InboundRequest(
        path="/v1/messages",
        payload={"model": "main", "max_tokens": 128, "messages": messages},
        headers={"x-claude-code-request-class": "compaction"},
        body_bytes=1000,
        client_model="main",
        routing_model="main",
        stream=False,
        request_class="compaction",
        raw_request_class="compaction",
    )
    outcome = _run(runner.run(req))
    assert outcome.status == 200
    assert outcome.body["content"][0]["text"] == "final compact"
    # Candidate 2 reused cached summary instead of calling prefix summary again (5 calls, not 6).
    assert call_count == 5


# ── P1 tests ──────────────────────────────────────────────────────────────────


def test_g10_bifrost_log_row_uses_upstream_id_not_safe_name(tmp_path: Path) -> None:
    """G-10: Bifrost logs.model and metadata.upstream_model store the upstream ID."""
    transport = FakeTransport((200, sse(message_events({"type": "text", "text": "ok"}))))
    runner, _, _, logged = _make_runner(tmp_path, transport)
    _run(runner.run(InboundRequest(
        path="/v1/messages", payload=prompt("main"), headers={}, body_bytes=40,
        client_model="main", routing_model="main", stream=False,
    )))
    row = bifrost_log_row(BifrostLogRecord.from_legacy(logged[-1]))
    assert row[5] == "claude-api/alpha-1"
    meta = json.loads(row[17])
    assert meta["upstream_model"] == "claude-api/alpha-1"
    assert row[27] is not None and row[27] >= 0.0  # G-40 upstream_latency populated


def test_g11_perf_event_role_uses_legacy_taxonomy(tmp_path: Path) -> None:
    """G-11: PerfEvent.role maps request classes to main|auxiliary|subagent|compaction|classifier|transfer."""
    transport = FakeTransport(*[(200, sse(message_events({"type": "text", "text": "ok"}))) for _ in range(5)])
    runner, _, tel, _ = _make_runner(tmp_path, transport)
    cases = [
        ("main", None, "main"),
        ("subagent", None, "subagent"),
        ("compaction", None, "compaction"),
        ("offload_handoff", None, "transfer"),
        ("main", "block", "classifier"),
    ]
    for rcls, proto, expected in cases:
        _run(runner.run(InboundRequest(
            path="/v1/messages", payload=prompt("main"), headers={}, body_bytes=40,
            client_model="main", routing_model="main", stream=False,
            request_class=rcls, raw_request_class=rcls, automode_protocol=proto,
        )))
    req_roles = [e.role for e in reversed(tel.recent(100)) if e.kind == "request"]
    assert req_roles == [expected for _, _, expected in cases]


def test_g14_and_g29_fallback_proxy_and_count_tokens_barrier(tmp_path: Path) -> None:
    """G-14 & G-29: Non-__ fallback paths and /v1/messages/count_tokens strip client credentials, inject CPA_API_KEY, and honor AdmissionBarrier."""
    from mpcore.credentials import CredentialBroker, SecretRef
    from mpcore.http_guard import EgressPolicy
    from mpgateway.transport import HttpxUpstreamTransport

    seen_headers: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.url.path, {k.lower(): v for k, v in request.headers.items()}))
        if request.url.path.endswith("/messages/count_tokens"):
            return httpx.Response(200, headers={"content-type": "application/json"}, content=b'{"input_tokens":777}')
        return httpx.Response(200, headers={"content-type": "application/json"}, content=b'{"data":[{"embedding":[0.1]}]}')

    broker = CredentialBroker(env={"CPA_API_KEY": "real-cpa-secret"})
    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text(ROUTES, encoding="utf-8")
    loader = GatewayConfigLoader(routes_file, upstream_base_url="http://127.0.0.1:8317/v1",
                                 upstream_secret_ref_name="CPA_API_KEY", reload_policy="last_good")
    real_transport = HttpxUpstreamTransport(
        broker,
        egress_policy=EgressPolicy(allow_private=True),
        secret_refs={"CPA_API_KEY": SecretRef(name="CPA_API_KEY", source="env", location="CPA_API_KEY")},
    )
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def _fake_client_for(_decision):
        return mock_client

    real_transport._client_for = _fake_client_for  # type: ignore[method-assign]
    tel = BoundedTelemetrySink()
    runner = RouteRunner(
        config_loader=loader,
        executor=GatewayExecutor(registry=build_default_provider_registry()),
        transport=real_transport,
        health=HealthStore(tmp_path / "health.json"),
        data_dir=tmp_path / "data",
        telemetry=tel,
    )
    barrier = AdmissionBarrier()
    app = create_gateway_app(loader, runner=runner, barrier=barrier, telemetry=tel)
    dummy_headers = {"Authorization": "Bearer fake-client-tok", "x-api-key": "fake-client-key", "api-key": "fake-ak"}

    async def go():
        try:
            async with client(app) as c:
                emb = await c.post("/v1/embeddings", json={"model": "m", "input": "x"}, headers=dummy_headers)
                unk = await c.get("/__unknown")
                cnt = await c.post("/v1/messages/count_tokens", json={"model": "claude-x", "messages": []},
                                   headers=dummy_headers)
                barrier.begin_drain("op")
                drained_cnt = await c.post("/v1/messages/count_tokens", json={"model": "claude-x", "messages": []},
                                           headers=dummy_headers)
                return emb, unk, cnt, drained_cnt
        finally:
            await mock_client.aclose()

    emb, unk, cnt, drained_cnt = _run(go())
    assert emb.status_code == 200 and emb.json()["data"][0]["embedding"] == [0.1]
    assert unk.status_code == 404
    assert cnt.status_code == 200 and cnt.json() == {"input_tokens": 777}
    assert drained_cnt.status_code == 503 and drained_cnt.json()["type"] == "error"
    assert len(seen_headers) == 2
    emb_path, emb_hdrs = seen_headers[0]
    cnt_path, cnt_hdrs = seen_headers[1]
    assert emb_path.endswith("/embeddings")
    assert emb_hdrs.get("authorization") == "Bearer real-cpa-secret"
    assert "x-api-key" not in emb_hdrs and "api-key" not in emb_hdrs
    assert cnt_path.endswith("/messages/count_tokens")
    assert cnt_hdrs.get("authorization") == "Bearer real-cpa-secret"
    assert cnt_hdrs.get("x-api-key") == "real-cpa-secret"
    assert "api-key" not in cnt_hdrs


def test_g16_settings_from_env_honors_legacy_and_mpgateway_precedence() -> None:
    """G-16: RouteSettings.from_env and CooldownSettings.from_env read UNICLAUDE_* with MPGATEWAY_* precedence."""
    env = {
        "UNICLAUDE_ROUTE_COOLDOWN_SECONDS": "123",
        "UNICLAUDE_ROUTE_MAX_ATTEMPTS": "7",
        "UNICLAUDE_FABRICATED_TURN_GUARD": "0",
        "UNICLAUDE_AISTUDIO_FIRST_CONTENT_SECONDS": "12.5",
        "MPGATEWAY_ROUTE_SOFT_COOLDOWN_SECONDS": "42",
        "UNICLAUDE_ROUTE_SOFT_COOLDOWN_SECONDS": "99",
    }
    cs = CooldownSettings.from_env(env)
    rs = RouteSettings.from_env(env)
    assert cs.base_cooldown == 123 and cs.soft_cooldown == 42
    assert rs.max_attempts == 7 and rs.fabricated_turn_guard is False and rs.aistudio_first_content_seconds == 12.5


def test_g17_aistudio_first_content_deadline_enforced_during_open_and_generic(tmp_path: Path) -> None:
    """G-17: aistudio_first_content_seconds aborts slow header wait with queue_timeout on both /v1/messages and _run_generic."""
    routes = """\
routes:
  ai:
    - upstream: aistudio/gemini-2.5-pro
      provider: openai
"""

    class _SlowHeaderTransport:
        async def send_stream(self, req, timeout):
            await asyncio.sleep(0.5)
            return UpstreamResponse(200, {}, b"")

        async def send_json(self, req, timeout):
            await asyncio.sleep(0.5)
            return UpstreamResponse(200, {}, b"{}")

    settings = RouteSettings(aistudio_first_content_seconds=0.05)
    runner, _, _, _ = _make_runner(tmp_path, _SlowHeaderTransport(), routes, settings=settings)

    out_msg = _run(runner.run(InboundRequest(
        path="/v1/messages", payload=prompt("ai", stream=True), headers={}, body_bytes=30,
        client_model="ai", routing_model="ai", stream=True,
    )))
    assert out_msg.kind == "exhausted"
    assert "queue_timeout" in json.dumps(out_msg.body)

    g17_gen = tmp_path / "g17_gen"
    g17_gen.mkdir(parents=True, exist_ok=True)
    runner2, _, _, _ = _make_runner(g17_gen, _SlowHeaderTransport(), routes, settings=settings)
    out_gen = _run(runner2.run(InboundRequest(
        path="/v1/chat/completions", payload={"model": "ai", "messages": [{"role": "user", "content": "hi"}]},
        headers={}, body_bytes=30, client_model="ai", routing_model="ai", stream=True,
        client_dialect="openai", client_payload={"model": "ai", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )))
    assert out_gen.kind == "exhausted"
    assert "queue_timeout" in json.dumps(out_gen.body)


def test_g18_direct_alias_honors_species_cooldown(tmp_path: Path) -> None:
    """G-18: Cooling down a species key also skips its direct alias."""
    routes = """\
routes:
  main:
    - upstream: codex/gpt-5.6-luna(high)
      provider: openai
direct:
  gpt-5.6-luna:
    upstream: codex/gpt-5.6-luna
    provider: openai
"""
    transport = FakeTransport((200, chat_sse("should not run")))
    runner, _, _, _ = _make_runner(tmp_path, transport, routes)
    runner.health.mark_failure("codex-gpt-5.6-luna", local("idle_timeout"))
    out = _run(runner.run(InboundRequest(
        path="/v1/messages", payload=prompt("gpt-5.6-luna"), headers={}, body_bytes=30,
        client_model="gpt-5.6-luna", routing_model="gpt-5.6-luna", stream=False,
    )))
    assert out.kind == "exhausted" and transport.calls == []
    assert any("candidate_cooldown_until=" in str(a.get("skipped")) for a in out.body["error"]["attempts"])


def test_g19_health_schema_is_dict_and_reads_legacy_int(tmp_path: Path) -> None:
    """G-19: route_health.json writes __schema__ as dict {'version': 2} and reads old int cleanly."""
    path = tmp_path / "route_health.json"
    store = HealthStore(path, clock=lambda: 1000.0)
    store.mark_success("codex-a")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw["__schema__"], dict) and raw["__schema__"]["version"] == 2
    assert all(isinstance(v, dict) for v in raw.values())

    # Legacy-bug file with int __schema__ still loads without _read_error.
    path.write_text(json.dumps({"__schema__": 2, "codex-a": {"success_count": 3}}), encoding="utf-8")
    reopened = HealthStore(path, clock=lambda: 1000.0)
    assert reopened.persistence_status()["read_error"] is False
    assert reopened.record("codex-a")["success_count"] == 3


def test_g20_codecs_clamp_max_output_tokens_to_65536() -> None:
    """G-20: Translated OpenAI Chat and Responses requests clamp max_tokens/max_output_tokens to 65536."""
    body = {"model": "x", "max_tokens": 128000, "messages": [{"role": "user", "content": "hi"}]}
    chat_out = anthropic_to_openai_chat(body, model="codex/m")
    resp_out = anthropic_to_openai_responses(body, model="codex/m")
    assert chat_out["max_tokens"] == DEFAULT_MAX_OUTPUT_TOKENS == 65536
    assert resp_out["max_output_tokens"] == DEFAULT_MAX_OUTPUT_TOKENS == 65536


def test_g21_tos_blast_radius_cools_unprefixed_agy_direct_and_base_vision_species(tmp_path: Path) -> None:
    """G-21: Antigravity TOS cools unprefixed antigravity direct aliases and base vision species, never foreign channels."""
    routes = """\
vision:
  preprocess_provider: gemini
  preprocess_model: antigravity/gemini-vision(low)
routes:
  main:
    - upstream: antigravity/gemini-pro
      provider: gemini
    - upstream: codex/gamma-3
      provider: openai
direct:
  agy-direct:
    upstream: antigravity/gemini-flash
    provider: gemini
"""
    runner, _, _, _ = _make_runner(tmp_path, FakeTransport(), routes)
    tos = from_http(403, json.dumps({"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "x", "details": [
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "TOS_VIOLATION"}]}}).encode())
    spec = runner.config_loader.table().candidate_spec("main", "antigravity-gemini-pro")
    assert spec is not None
    runner._mark_failure(spec, tos)
    cooled = set(runner.health.cooldowns())
    assert {"antigravity-gemini-pro", "agy-direct", "antigravity-gemini-vision-low", "antigravity-gemini-vision"} <= cooled
    assert "codex-gamma-3" not in cooled


def test_g22_automode_deadline_slicing_400_fallback_retry_and_exhausted_counter(tmp_path: Path) -> None:
    """G-22: Automode classifier slices per-candidate deadline, falls back on 400, retries retryable failures, and notes exhausted."""
    routes = """\
routes:
  cls:
    - upstream: claude-api/c1
      provider: anthropic
    - upstream: claude/c2
      provider: anthropic
    - upstream: codex/c3
      provider: openai
"""
    notes: list[tuple[str, str, str | None]] = []

    class _Counters:
        def note(self, proto: str, event: str, cand: str | None = None, msg: Any = None) -> None:
            notes.append((proto, event, cand))

    class _Plugins:
        counters = _Counters()

        def prepare_candidate_payload(self, cand, body):
            return body

        def rewrite_json_response_tools(self, msg, **kw):
            return msg

        def validate_classifier_reply(self, msg, protocol, cid):
            return "valid"

    class _Transport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def send_stream(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse:
            self.calls.append(req.body["model"])
            if "c1" in req.body["model"]:
                await asyncio.sleep(1.0)  # stalls past share
                return UpstreamResponse(200, {}, b"")
            if "c2" in req.body["model"]:
                return UpstreamResponse(400, {}, error_body("invalid_request_error", "unsupported param"))
            return UpstreamResponse(503, {}, error_body("api_error", "down"))

        async def send_json(self, req, timeout):
            return await self.send_stream(req, timeout)

    settings = RouteSettings(automode_retries=1, automode_share_divisor_cap=3)
    transport = _Transport()
    runner, _, _, _ = _make_runner(tmp_path, transport, routes, plugins=_Plugins(), settings=settings)
    deadline = asyncio.get_event_loop().time() if False else (__import__("time").monotonic() + 0.18)
    out = _run(runner.run(InboundRequest(
        path="/v1/messages", payload=prompt("cls"), headers={}, body_bytes=40,
        client_model="cls", routing_model="cls", stream=False,
        automode_protocol="block", automode_deadline=deadline,
    )))
    assert out.kind == "exhausted"
    assert any("c2" in m for m in transport.calls)
    assert any("c3" in m for m in transport.calls)
    events = [ev for _, ev, _ in notes]
    assert "candidate_timeout" in events
    assert "candidate_request_rejected" in events
    assert "exhausted" in events


def test_g23_sse_comments_and_empty_choices_emit_anthropic_ping() -> None:
    """G-23: SSE comment frames (: keepalive) and empty choices/delta emit Anthropic ping events."""
    translator = OpenAIChatSseToAnthropic(model="codex/m")
    ev_empty_choices = translator.feed_event({"id": "c1", "model": "m", "choices": []})
    assert any(e.get("type") == "ping" for e in ev_empty_choices)
    ev_empty_delta = translator.feed_event({"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": None}]})
    assert any(e.get("type") == "ping" for e in ev_empty_delta)

    async def raw_sse():
        yield b": keepalive\n\n"
        yield sse(message_events({"type": "text", "text": "ok"}))

    resp = UpstreamResponse(200, {"content-type": "text/event-stream"}, stream=raw_sse())
    req = ProviderRequest(url="http://u.invalid/v1/messages", headers={}, body={"stream": True}, dialect="anthropic", candidate_id="c")
    stream = CandidateStream(resp, req, None)

    async def collect():
        return [e async for e in stream]

    events = _run(collect())
    assert events[0].name == "ping" and events[0].data == {"type": "ping"}


def test_g24_mid_system_lift_retry_keeps_live_stream(tmp_path: Path) -> None:
    """G-24: Mid-system lift retry on a streaming native Claude request returns a live stream (not buffered)."""
    transport = FakeTransport(
        (400, error_body("invalid_request_error", "unexpected role system")),
        (200, sse(message_events({"type": "text", "text": "lifted ok"}))),
    )
    runner, _, _, _ = _make_runner(tmp_path, transport)
    payload = {
        "model": "main",
        "max_tokens": 64,
        "stream": True,
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "mid instruction"},
            {"role": "user", "content": "continue"},
        ],
    }

    async def go():
        outcome = await runner.run(InboundRequest(
            path="/v1/messages", payload=payload, headers={}, body_bytes=120,
            client_model="main", routing_model="main", stream=True,
        ))
        assert outcome.stream is not None and outcome.sse is None
        return b"".join([c async for c in outcome.stream])

    wire = _run(go())
    assert b"lifted ok" in wire and len(transport.calls) == 2


def test_g25_native_cpa_search_preserves_output_config_and_anthropic_headers(tmp_path: Path) -> None:
    """G-25: Antigravity Gemini native web_search preserves output_config and sends anthropic-version/anthropic-beta."""
    routes = """\
search:
  route: lookup
routes:
  main:
    - upstream: claude/sonnet-4
      provider: anthropic
  lookup:
    - upstream: antigravity/gemini-2.5-pro
      provider: gemini
      efforts: {low: low, medium: medium, high: high, xhigh: high, max: high}
"""
    transport = FakeTransport((200, sse(message_events({"type": "text", "text": "search answer"}))))
    settings = RouteSettings(agy_fail_closed=False)
    runner, _, _, _ = _make_runner(tmp_path, transport, routes, settings=settings)
    req = InboundRequest(
        path="/v1/messages",
        payload={
            "model": "main",
            "max_tokens": 128,
            "output_config": {"effort": "high"},
            "tools": [{"type": "web_search_20250305", "name": "web_search"}],
            "messages": [{"role": "user", "content": "latest news"}],
        },
        headers={"anthropic-version": "2023-06-01", "anthropic-beta": "context-1m-2025-08-07,claude-code-2025"},
        body_bytes=120,
        client_model="main",
        routing_model="main",
        stream=False,
    )
    out = _run(runner.run(req))
    assert out.status == 200
    sent = transport.calls[0]
    assert sent.url == f"{BASE}/messages"
    assert sent.body.get("output_config") == {"effort": "high"}
    assert sent.headers.get("anthropic-version") == "2023-06-01"
    assert sent.headers.get("anthropic-beta") == "context-1m-2025-08-07"


def test_g26_search_takeover_system_text_parse_fallback_and_perf_route(tmp_path: Path) -> None:
    """G-26: system_text strips/accepts bare strings, malformed takeover JSON falls back cleanly, and perf route == search_route."""
    assert system_text(["  hello  ", {"type": "text", "text": "  world  "}]) == "hello\n\nworld"
    assert system_text("  solo  ") == "solo"

    transport = FakeTransport(
        (200, sse(message_events({"type": "text", "text": "claude search ok"}))),
    )
    transport.json_replies.append((200, b"not-valid-json"))
    runner, _, tel, _ = _make_runner(tmp_path, transport)
    req = InboundRequest(
        path="/v1/messages",
        payload={
            "model": "main",
            "max_tokens": 128,
            "system": ["  be concise  "],
            "tools": [{"type": "web_search_20250305", "name": "web_search"}],
            "messages": [{"role": "user", "content": "find x"}],
        },
        headers={},
        body_bytes=120,
        client_model="main",
        routing_model="main",
        stream=False,
    )
    out = _run(runner.run(req))
    assert out.status == 200 and out.body["content"][0]["text"] == "claude search ok"
    assert len(transport.calls) == 2
    req_perf = [e for e in tel.recent(20) if e.kind == "request"]
    assert req_perf[0].route == "lookup"


def test_g27_vision_preprocess_emits_vision_perf_role(tmp_path: Path) -> None:
    """G-27: _images_to_text records vision perf telemetry and succeeds without plugins."""
    routes = """\
vision:
  preprocess_provider: gemini
  preprocess_model: seer/vision-lite(low)
routes:
  main:
    - upstream: codex/gamma-3
      provider: openai
      image: false
"""
    transport = FakeTransport(
        (200, chat_sse("image shows a cat")),
        (200, chat_sse("answered about cat")),
    )
    runner, _, tel, _ = _make_runner(tmp_path, transport, routes)
    req = InboundRequest(
        path="/v1/messages",
        payload={
            "model": "main",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
                {"type": "text", "text": "what is this?"},
            ]}],
        },
        headers={},
        body_bytes=200,
        client_model="main",
        routing_model="main",
        stream=False,
    )
    out = _run(runner.run(req))
    assert out.status == 200
    vision_events = [e for e in tel.recent(20) if e.role == "vision"]
    assert len(vision_events) == 1 and vision_events[0].status == "success"


def test_g28_context_stats_accumulate_agy_and_rejected(tmp_path: Path) -> None:
    """G-28: context_stats accumulates across requests (+=), tracks AGY probes, and records upstream rejected."""
    routes = """\
routes:
  main:
    - upstream: antigravity/gemini-pro
      provider: gemini
"""
    transport = FakeTransport(
        (200, chat_sse("ok1")),
        (200, chat_sse("ok2")),
        (400, error_body("invalid_request_error", "prompt is too long: 300000 tokens > 200000")),
    )
    settings = RouteSettings(agy_fail_closed=False)
    runner, _, _, _ = _make_runner(
        tmp_path, transport, routes, settings=settings,
        overrides={"overrides": {"antigravity/gemini-pro": {"input_budget": 100000}}},
        count_tokens=lambda *a, **kw: 100,
    )
    for _ in range(3):
        _run(runner.run(InboundRequest(
            path="/v1/messages", payload=prompt("main"), headers={}, body_bytes=40,
            client_model="main", routing_model="main", stream=False,
        )))
    stats = runner.context_stats["antigravity/gemini-pro"]
    assert stats.get("fits", 0) == 3
    assert stats.get("rejected", 0) == 1


def test_g38_tool_result_images_preserved_in_responses_and_gemini_codecs() -> None:
    """G-38: tool_result image blocks are preserved as input_image / inlineData instead of stringified."""
    payload = {
        "model": "m",
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "snap", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": "screenshot"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw=="}},
            ]}]},
        ],
    }
    resp_req = anthropic_to_openai_responses(payload, model="codex/m")
    img_items = [
        p for item in resp_req["input"] if item.get("type") == "message"
        for p in item.get("content", []) if p.get("type") == "input_image"
    ]
    assert len(img_items) == 1 and img_items[0]["image_url"].startswith("data:image/png;base64,iVBORw==")

    gem_req = anthropic_to_gemini(payload, model="gemini/m")
    inline_parts = [p for c in gem_req["contents"] for p in c.get("parts", []) if "inlineData" in p]
    assert len(inline_parts) == 1 and inline_parts[0]["inlineData"]["data"] == "iVBORw=="


def test_g39_and_g42_config_raw_members_background_refresh_and_app_envelopes(tmp_path: Path) -> None:
    """G-39 & G-42: RouteTable keeps raw_members, GatewayConfigLoader supports background cached mode, /v1/messages emits Anthropic errors, resolve_route_name skipped on generic."""
    routes = """\
routes:
  main:
    - upstream: claude-api/alpha-1
      provider: anthropic
    - upstream: experimental/no-provider
"""
    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text(routes, encoding="utf-8")
    loader = GatewayConfigLoader(routes_file, upstream_base_url=BASE, reload_policy="last_good")
    loader.refresh()
    loader.set_background_mode(True)
    table = loader.table()
    assert len(table.raw_members["main"]) == 2
    assert len(table.members["main"]) == 1
    # Modifying disk while in background mode does not touch disk on table() until refresh().
    routes_file.write_text("routes:\n  main:\n    - upstream: codex/new-1\n      provider: openai\n", encoding="utf-8")
    assert loader.table().members["main"][0]["upstream"] == "claude-api/alpha-1"
    loader.refresh()
    assert loader.table().members["main"][0]["upstream"] == "codex/new-1"

    resolve_calls: list[str] = []

    class _Plugins:
        def resolve_route_name(self, model, *, payload, headers, dialect):
            resolve_calls.append(dialect)
            return model, None

        def prepare_candidate_payload(self, cand, body):
            return body

        def rewrite_json_response_tools(self, msg, **kw):
            return msg

    t_chat = FakeTransport()
    t_chat.json_replies.append((200, b'{"id":"c1","choices":[{"index":0,"message":{"role":"assistant","content":"hi"}}]}'))
    runner, _, tel, _ = _make_runner(tmp_path, t_chat, ROUTES, plugins=_Plugins())
    app = create_gateway_app(runner.config_loader, runner=runner, barrier=AdmissionBarrier(), telemetry=tel, plugins=_Plugins())

    async def go():
        async with client(app) as c:
            bad_msg = await c.post("/v1/messages", content=b"{bad", headers={"content-type": "application/json"})
            ok_chat = await c.post("/v1/chat/completions", json={"model": "plain-direct", "messages": [{"role": "user", "content": "hi"}]})
            return bad_msg, ok_chat

    bad_msg, ok_chat = _run(go())
    assert bad_msg.status_code == 400 and bad_msg.json()["type"] == "error"
    assert ok_chat.status_code == 200
    assert resolve_calls == [], "resolve_route_name must not run on /v1/chat/completions"


def test_g40_and_g41_generic_fatal_logged_and_attempt_perf_deferred(tmp_path: Path) -> None:
    """G-40 & G-41: _run_generic logs fatal errors and live stream emits attempt perf at completion with output_tokens."""
    transport = FakeTransport()
    transport.json_replies.append((400, error_body("invalid_request_error", "bad param")))
    runner, _, tel, logged = _make_runner(tmp_path, transport)
    out = _run(runner.run(InboundRequest(
        path="/v1/chat/completions", payload=prompt("plain-direct"), headers={}, body_bytes=40,
        client_model="plain-direct", routing_model="plain-direct", stream=False,
        client_dialect="openai", client_payload={"model": "plain-direct", "messages": [{"role": "user", "content": "hi"}]},
    )))
    assert out.status == 400
    assert len(logged) == 1 and logged[0]["status"] == "error"

    # Live stream emits attempt perf only after stream finishes (with output_tokens).
    t2 = FakeTransport((200, sse(message_events({"type": "text", "text": "hello"}))))
    runner2, _, tel2, _ = _make_runner(tmp_path, t2)

    async def stream_and_check():
        outcome = await runner2.run(InboundRequest(
            path="/v1/messages", payload=prompt("main", stream=True), headers={}, body_bytes=40,
            client_model="main", routing_model="main", stream=True,
        ))
        assert [e for e in tel2.recent(20) if e.kind == "attempt"] == [], "attempt perf must not fire at peek"
        _ = [c async for c in outcome.stream]
        attempts = [e for e in tel2.recent(20) if e.kind == "attempt"]
        assert len(attempts) == 1 and attempts[0].output_tokens == 4 and attempts[0].attempt_no == 1 and attempts[0].mode == "live"

    _run(stream_and_check())


def test_g42_coalescing_json_writer_stop_returns_false_on_failed_final_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """G-42: CoalescingJsonWriter.stop() returns False when final write fails and _written < _version."""
    path = tmp_path / "state.json"
    writer = CoalescingJsonWriter(path, lambda: {"k": 1}, name="test-fail", retry_seconds=0.05)

    def boom(_value: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(writer, "_write", boom)
    writer.start()
    writer.changed()
    assert writer.stop(timeout=2.0) is False
    assert writer.status()["pending"] is True
