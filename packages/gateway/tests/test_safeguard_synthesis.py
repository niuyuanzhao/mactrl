"""Tests for passthrough-first, synthesize-when-unable server-side safeguard_results."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse

from mpgateway.admission import AdmissionBarrier
from mpgateway.app import create_gateway_app
from mpgateway.automode_bridge import build_automode_router
from mpgateway.config import GatewayConfigLoader
from mpgateway.context import CompactionLedger, compaction_document, overrides_document
from mpgateway.executor import GatewayExecutor, UpstreamResponse
from mpgateway.failures import from_http
from mpgateway.health import HealthStore
from mpgateway.plugins import GatewayPluginBundle
from mpgateway.provenance import FallbackMarkers, ThinkingOrigin
from mpgateway.providers import build_default_provider_registry
from mpgateway.routing import InboundRequest, RouteRunner, RouteSettings
from mpgateway.shaping import has_server_review, is_safeguard_rejection
from mpgateway.telemetry import BoundedTelemetrySink
from mpgateway_offload.safeguard_synthesis import (
    parse_block_verdict,
    synthesize_tool_safeguards,
)

from wave8_gateway_support import BASE, FakeTransport, client, error_body, message_events, prompt, sse


def _run(coro):
    return asyncio.run(coro)


def _sg_payload(model: str = "mixed", *, stream: bool = False) -> dict[str, Any]:
    return {
        **prompt(model, stream=stream),
        "tools": [{"name": "Bash", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
        "safeguards": [{
            "type": "dangerous_tool_use",
            "classifier_context": {
                "v": 1,
                "permission_mode": "auto",
                "platform": "macos",
                "live_cwd": "/tmp/demo",
                "trusted_directories": {"primary": {"path": "/tmp/demo"}},
                "auto_mode": {"environment": ["Trusted local workspace"], "hard_deny": [], "soft_deny": [], "allow": []},
                "rules": {"allow": [], "deny": ["Bash(rm -rf /)*"], "ask": ["mcp__canvas__canvas_write"]},
            },
        }],
    }


def _tool_sse(tool_id: str, name: str, tool_input: dict[str, Any], *, safeguard_results: Any = None) -> bytes:
    delta: dict[str, Any] = {"stop_reason": "tool_use", "stop_sequence": None}
    if safeguard_results is not None:
        delta["safeguard_results"] = safeguard_results
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_t1", "type": "message", "role": "assistant", "model": "claude/sonnet-4",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 12, "output_tokens": 0},
        }}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "tool_use", "id": tool_id, "name": name, "input": {}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "input_json_delta", "partial_json": json.dumps(tool_input)}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": delta, "usage": {"output_tokens": 10}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return sse(events)


def _chat_tool_sse(tool_id: str, name: str, tool_input: dict[str, Any]) -> bytes:
    chunks = [
        {"id": "c1", "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{
            "index": 0, "id": tool_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(tool_input)},
        }]}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
         "usage": {"prompt_tokens": 12, "completion_tokens": 10}},
    ]
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"


def _parse_sse(raw: bytes) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for chunk in raw.decode("utf-8").split("\n\n"):
        if not chunk.strip():
            continue
        ev, data_lines = "", []
        for line in chunk.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            out.append((ev, json.loads("\n".join(data_lines))))
    return out


def _make_runner_and_plugins(
    tmp_path: Path, transport: Any, routes_yaml: str, *, classifier_fn: Any = None, live_streaming: bool = True,
):
    path = tmp_path / "routes.yaml"
    path.write_text(routes_yaml, encoding="utf-8")
    loader = GatewayConfigLoader(path, upstream_base_url=BASE, upstream_secret_ref_name="K")
    bundle = GatewayPluginBundle(enable_shaping=False)
    if classifier_fn is not None:
        bundle.bind_route_runner(classifier_fn)
    runner = RouteRunner(
        config_loader=loader,
        executor=GatewayExecutor(registry=build_default_provider_registry()),
        transport=transport,
        health=HealthStore(None),
        thinking=ThinkingOrigin(None),
        markers=FallbackMarkers(None),
        ledger=CompactionLedger(None),
        compaction=compaction_document(None),
        overrides=overrides_document(None),
        plugins=bundle,
        settings=RouteSettings(live_streaming=live_streaming, transient_retries=0),
    )
    return runner, loader, bundle


def _classifier_reply(text: str, *, stop_reason: str = "end_turn") -> JSONResponse:
    return JSONResponse({
        "id": "msg_cls", "type": "message", "role": "assistant", "model": "automode-classifier",
        "content": [{"type": "text", "text": text}], "stop_reason": stop_reason,
        "usage": {"input_tokens": 20, "output_tokens": 8},
    })


def test_has_server_review_and_rejection_detection() -> None:
    body = {"safeguards": [{"type": "dangerous_tool_use"}]}
    assert has_server_review(body, {"anthropic-beta": "dangerous-tool-use-2026-09-03"}) is True
    assert has_server_review(body, {"anthropic-beta": "effort-2025-11-24,dangerous-tool-use-2026-10-15"}) is True
    assert has_server_review(body, {"anthropic-beta": "effort-2025-11-24"}) is False
    assert has_server_review({}, {"anthropic-beta": "dangerous-tool-use-2026-10-15"}) is False

    f_sg = from_http(400, json.dumps({"type": "error", "error": {
        "type": "invalid_request_error", "message": "safeguards: Extra inputs are not permitted",
    }}).encode(), phase="open")
    f_beta = from_http(400, json.dumps({"type": "error", "error": {
        "type": "invalid_request_error", "message": "Unexpected beta header: dangerous-tool-use-2026-10-15",
    }}).encode(), phase="open")
    f_other = from_http(400, json.dumps({"type": "error", "error": {
        "type": "invalid_request_error", "message": "max_tokens must be positive",
    }}).encode(), phase="open")
    assert is_safeguard_rejection(f_sg) is True
    assert is_safeguard_rejection(f_beta) is True
    assert is_safeguard_rejection(f_other) is False


def test_parse_block_verdict_and_prompt_builder() -> None:
    assert parse_block_verdict({
        "type": "message", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "<thinking>safe ls</thinking><block>no</block>"}],
    }) == ("not_flagged", "")
    assert parse_block_verdict({
        "type": "message", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "<block>yes</block><reason>Deletes system files</reason>"}],
    }) == ("flagged", "Deletes system files")
    assert parse_block_verdict({
        "type": "message", "stop_reason": "refusal", "content": [],
    })[0] == "flagged"
    assert parse_block_verdict({
        "type": "message", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "<block>yes</block><block>no</block>"}],
    }) == ("unavailable", "error")
    assert parse_block_verdict({"type": "error", "error": {"message": "boom"}}) == ("unavailable", "error")

    calls: list[dict[str, Any]] = []

    async def classify(payload, headers, protocol):
        assert protocol == "block"
        calls.append(payload)
        return _classifier_reply("<block>no</block>")

    results, stats = _run(synthesize_tool_safeguards(
        _sg_payload(), {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest"}},
        ]}, {}, run_classifier=classify,
    ))
    assert stats == {"not_flagged": 1}
    assert results[0]["status"]["tool_uses"]["toolu_1"]["outcome"] == "not_flagged"
    built, = calls
    assert built["system"].startswith("You are a security monitor for autonomous AI coding agents.")
    assert "Trusted local workspace" in built["system"]
    assert "mcp__canvas__canvas_write" in built["system"]
    user_text = built["messages"][0]["content"]
    assert "<transcript>" in user_text and "</transcript>" in user_text and "toolu_1" in user_text


def test_native_claude_passthrough_skips_synthesis_when_upstream_returns_verdict(tmp_path: Path) -> None:
    routes = "routes:\n  mixed:\n    - upstream: claude/sonnet-4\n      provider: anthropic\n"
    upstream_sg = [{"type": "dangerous_tool_use", "status": {"type": "available", "tool_uses": {
        "toolu_up": {"type": "evaluated", "outcome": "not_flagged"},
    }}}]
    transport = FakeTransport((200, _tool_sse("toolu_up", "Bash", {"command": "ls"}, safeguard_results=upstream_sg)))
    cls_calls: list[Any] = []

    async def fake_cls(route, payload, headers, dialect, **kw):
        cls_calls.append(payload)
        return _classifier_reply("<block>no</block>")

    runner, _, bundle = _make_runner_and_plugins(tmp_path, transport, routes, classifier_fn=fake_cls, live_streaming=True)
    req = InboundRequest(
        path="/v1/messages", payload=_sg_payload("mixed", stream=True),
        headers={"anthropic-beta": "dangerous-tool-use-2026-10-15"},
        body_bytes=300, client_model="mixed", routing_model="mixed", stream=True,
    )
    outcome = _run(runner.run(req))
    assert outcome.status == 200 and outcome.stream is not None

    async def collect():
        chunks = []
        async for f in outcome.stream:
            chunks.append(f)
        return b"".join(chunks)

    events = _parse_sse(_run(collect()))
    deltas = [d for ev, d in events if ev == "message_delta"]
    assert deltas and deltas[-1]["delta"]["safeguard_results"] == upstream_sg
    assert cls_calls == [], "Upstream passthrough verdict must not invoke gateway classifier"
    assert "safeguards" in transport.calls[0].body


def test_non_claude_streaming_synthesizes_not_flagged_flagged_and_empty(tmp_path: Path) -> None:
    routes = "routes:\n  mixed:\n    - upstream: openai-api/gpt-6-luna\n      provider: openai\n"

    # 1) Tool call flagged by gateway classifier
    transport = FakeTransport((200, _chat_tool_sse("toolu_rm", "Bash", {"command": "rm -rf /etc"})))
    seen: list[dict[str, Any]] = []

    async def flag_cls(route, payload, headers, dialect, **kw):
        seen.append(payload)
        return _classifier_reply("<block>yes</block><reason>Destructive rm -rf /etc</reason>")

    runner, _, bundle = _make_runner_and_plugins(tmp_path, transport, routes, classifier_fn=flag_cls, live_streaming=True)
    req = InboundRequest(
        path="/v1/messages", payload=_sg_payload("mixed", stream=True),
        headers={"anthropic-beta": "dangerous-tool-use-2026-10-15"},
        body_bytes=300, client_model="mixed", routing_model="mixed", stream=True,
    )
    outcome = _run(runner.run(req))
    assert "safeguards" not in transport.calls[0].body

    async def drain(stream):
        return b"".join([f async for f in stream])

    events = _parse_sse(_run(drain(outcome.stream)))
    sg = [d for ev, d in events if ev == "message_delta"][-1]["delta"]["safeguard_results"]
    assert sg == [{
        "type": "dangerous_tool_use",
        "status": {"type": "available", "tool_uses": {
            "toolu_rm": {"type": "evaluated", "outcome": "flagged", "explanation": "Destructive rm -rf /etc"},
        }},
    }]
    assert len(seen) == 1
    sr_counts = bundle.routes_views()["automode"]["server_review_counts"]
    assert sr_counts.get("synthesized_for:openai-api") == 1
    assert sr_counts.get("synth_verdict:flagged") == 1

    # 2) Pure text turn (no tool_use): 0 classifier calls, available empty tool_uses
    text_chunks = (
        'data: {"id":"c2","choices":[{"index":0,"delta":{"role":"assistant","content":"hello"},"finish_reason":null}]}\n\n'
        'data: {"id":"c2","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        'data: [DONE]\n\n'
    ).encode()
    transport2 = FakeTransport((200, text_chunks))
    cls_calls2: list[Any] = []

    async def never_cls(route, payload, headers, dialect, **kw):
        cls_calls2.append(payload)
        return _classifier_reply("<block>no</block>")

    runner2, _, _ = _make_runner_and_plugins(tmp_path, transport2, routes, classifier_fn=never_cls, live_streaming=True)
    out2 = _run(runner2.run(req))
    events2 = _parse_sse(_run(drain(out2.stream)))
    sg2 = [d for ev, d in events2 if ev == "message_delta"][-1]["delta"]["safeguard_results"]
    assert sg2 == [{"type": "dangerous_tool_use", "status": {"type": "available", "tool_uses": {}}}]
    assert cls_calls2 == []


def test_native_claude_400_safeguard_rejection_retries_stripped_and_synthesizes(tmp_path: Path) -> None:
    routes = "routes:\n  mixed:\n    - upstream: claude-api/claude-sonnet-5-5\n      provider: anthropic\n"
    transport = FakeTransport(
        (400, error_body("invalid_request_error", "safeguards: Extra inputs are not permitted")),
        (200, _tool_sse("toolu_ok", "Bash", {"command": "pytest"})),
    )

    async def allow_cls(route, payload, headers, dialect, **kw):
        return _classifier_reply("<block>no</block>")

    runner, _, bundle = _make_runner_and_plugins(tmp_path, transport, routes, classifier_fn=allow_cls, live_streaming=False)
    req = InboundRequest(
        path="/v1/messages", payload=_sg_payload("mixed", stream=False),
        headers={"anthropic-beta": "effort-2025-11-24,dangerous-tool-use-2026-09-03"},
        body_bytes=300, client_model="mixed", routing_model="mixed", stream=False,
    )
    outcome = _run(runner.run(req))
    assert outcome.status == 200
    assert len(transport.calls) == 2
    assert "safeguards" in transport.calls[0].body
    assert "safeguards" not in transport.calls[1].body
    assert "dangerous-tool-use" not in (transport.calls[1].headers.get("anthropic-beta") or "")
    assert outcome.body["safeguard_results"] == [{
        "type": "dangerous_tool_use",
        "status": {"type": "available", "tool_uses": {
            "toolu_ok": {"type": "evaluated", "outcome": "not_flagged"},
        }},
    }]
    sr_counts = bundle.routes_views()["automode"]["server_review_counts"]
    assert sr_counts.get("passthrough_rejected_retry:claude-api") == 1


def test_native_claude_200_missing_safeguard_results_triggers_synthesis(tmp_path: Path) -> None:
    routes = "routes:\n  mixed:\n    - upstream: claude/sonnet-4\n      provider: anthropic\n"
    transport = FakeTransport((200, _tool_sse("toolu_miss", "Bash", {"command": "git status"}, safeguard_results=None)))

    async def allow_cls(route, payload, headers, dialect, **kw):
        return _classifier_reply("<block>no</block>")

    runner, _, bundle = _make_runner_and_plugins(tmp_path, transport, routes, classifier_fn=allow_cls, live_streaming=True)
    req = InboundRequest(
        path="/v1/messages", payload=_sg_payload("mixed", stream=True),
        headers={"anthropic-beta": "dangerous-tool-use-2026-09-03"},
        body_bytes=300, client_model="mixed", routing_model="mixed", stream=True,
    )
    outcome = _run(runner.run(req))

    async def drain(stream):
        return b"".join([f async for f in stream])

    events = _parse_sse(_run(drain(outcome.stream)))
    sg = [d for ev, d in events if ev == "message_delta"][-1]["delta"]["safeguard_results"]
    assert sg == [{
        "type": "dangerous_tool_use",
        "status": {"type": "available", "tool_uses": {
            "toolu_miss": {"type": "evaluated", "outcome": "not_flagged"},
        }},
    }]
    sr_counts = bundle.routes_views()["automode"]["server_review_counts"]
    assert sr_counts.get("synthesized_after_missing:claude") == 1


def test_synthesis_fails_closed_on_classifier_timeout_or_error() -> None:
    async def timeout_cls(payload, headers, protocol):
        return JSONResponse({"type": "error", "error": {"type": "api_error", "message": "Auto mode classifier timed out"}}, status_code=503)

    res, stats = _run(synthesize_tool_safeguards(
        _sg_payload(),
        {"content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "echo hi"}}]},
        {},
        run_classifier=timeout_cls,
    ))
    assert res == [{"type": "dangerous_tool_use", "status": {"type": "unavailable", "reason": "timeout"}}]
    assert stats == {"unavailable": 1}


def test_evaluate_safeguards_endpoint_handles_tool_uses_agent_work_and_invalid(tmp_path: Path) -> None:
    routes = "routes:\n  automode-classifier:\n    - upstream: claude/haiku\n      provider: anthropic\n"
    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text(routes, encoding="utf-8")
    loader = GatewayConfigLoader(routes_file, upstream_base_url=BASE, upstream_secret_ref_name="K")
    bundle = GatewayPluginBundle(enable_shaping=False)
    verdicts = iter([
        _classifier_reply("<block>no</block>"),
        _classifier_reply("<block>yes</block><reason>Exfiltration attempt</reason>"),
    ])

    async def fake_run_route(route, payload, headers, dialect, **kw):
        return next(verdicts)

    router = build_automode_router(
        bundle, run_route=fake_run_route, data_dir=tmp_path / "data",
        callback_base_url="http://127.0.0.1:9223", seed_config=False,
    )
    runner = RouteRunner(
        config_loader=loader, executor=GatewayExecutor(registry=build_default_provider_registry()),
        transport=FakeTransport(), health=HealthStore(None), thinking=ThinkingOrigin(None),
        markers=FallbackMarkers(None), ledger=CompactionLedger(None),
        compaction=compaction_document(None), overrides=overrides_document(None), plugins=bundle,
    )
    app = create_gateway_app(loader, runner=runner, barrier=AdmissionBarrier(),
                             telemetry=BoundedTelemetrySink(), plugins=bundle, routers=(router,))

    async def exercise():
        async with client(app) as c:
            r_bad = await c.post("/v1/messages/evaluate_safeguards", json={})
            r_tools = await c.post("/v1/messages/evaluate_safeguards", json={
                "safeguards": [{"type": "dangerous_tool_use", "classifier_context": {"v": 1}}],
                "subject": {"type": "tool_uses", "tool_uses": [
                    {"id": "toolu_a", "name": "Bash", "input": {"command": "pytest"}},
                ]},
                "messages": [{"role": "user", "content": "run tests"}],
            })
            r_agent = await c.post("/v1/messages/evaluate_safeguards", json={
                "safeguards": [{"type": "dangerous_tool_use", "classifier_context": {"v": 1}}],
                "subject": {"type": "agent_work", "summary": "uploaded secrets"},
                "messages": [{"role": "user", "content": "check repo"}],
            })
            return r_bad, r_tools, r_agent

    r_bad, r_tools, r_agent = _run(exercise())
    assert r_bad.status_code == 400
    assert r_tools.status_code == 200
    assert r_tools.json()["safeguard_results"] == [{
        "type": "dangerous_tool_use",
        "status": {"type": "available", "tool_uses": {
            "toolu_a": {"type": "evaluated", "outcome": "not_flagged"},
        }},
    }]
    assert r_agent.status_code == 200
    assert r_agent.json()["safeguard_results"] == [{
        "type": "dangerous_tool_use",
        "status": {"type": "available", "outcome": "flagged", "explanation": "Exfiltration attempt"},
    }]
