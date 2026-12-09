"""Plugins through the real gateway app: subagent tiers, metadata strip, classifier intercept, /__routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.responses import JSONResponse

import mpgateway.plugins as plugins_mod
from mpgateway.plugins import load_plugin_bundle
from mpgateway.routing import InboundRequest
from wave8_gateway_support import FakeTransport, build, client, message_events, sse

ROUTES = """\
routes:
  tier-one:
    - upstream: claude/one-1
      provider: anthropic
  tier-mid:
    - upstream: claude/mid-2
      provider: anthropic
  tier-top:
    - upstream: claude/top-3
      provider: anthropic
  pool-low:
    - upstream: claude/pool-low-4
      provider: anthropic
  pool-high:
    - upstream: claude/pool-high-5
      provider: anthropic
  automode-classifier:
    - upstream: claude/judge-6
      provider: anthropic
"""
POLICY = {
    "_comment": "synthetic", "version": 1, "enabled": True, "mode": "follow_main",
    "subagent_pool_routes": ["pool-low", "pool-high"],
    "route_by_main": {"tier-top": "pool-high", "tier-mid": "pool-low", "tier-one": "tier-one"},
    "fallback_when_main_unknown": "pool-low", "cap_explicit_model": True,
    "tier_order": ["tier-one", "tier-mid", "tier-top"],
}
PREFIX = "You are a synthetic security monitor"
FEATURES = {"client": "claude-code", "extracted": {"path": "/opt/example/client", "features": {}, "protocols": {
    "auto_mode": {"match": "system_prefix", "text": PREFIX}}}}


def _ok(text: str = "ok") -> tuple[int, bytes]:
    return 200, sse(message_events({"type": "text", "text": text}))


def _app(tmp_path: Path, transport: FakeTransport, **bundle_options: Any) -> Any:
    settings = tmp_path / "settings"
    settings.mkdir(parents=True, exist_ok=True)
    (settings / "subagent-policy.json").write_text(json.dumps(POLICY))
    (settings / "claude-code-features.json").write_text(json.dumps(FEATURES))
    holder: dict[str, Any] = {}
    bundle = load_plugin_bundle(
        subagent_policy_path=settings / "subagent-policy.json", data_dir=tmp_path / "data",
        claude_features_path=settings / "claude-code-features.json",
        route_names=lambda: holder["app"].state.config_loader.table().route_order, **bundle_options)
    app = build(tmp_path, transport, routes=ROUTES, plugins=bundle)
    holder["app"] = app

    async def run_route(route: str, payload: dict, headers: Any, dialect: str, *, automode_protocol=None):
        outcome = await app.state.runner.run(InboundRequest(
            path="/v1/messages", payload=payload, headers=headers, body_bytes=len(json.dumps(payload)),
            client_model=str(payload.get("model") or ""), routing_model=route, stream=False,
            automode_protocol=automode_protocol))
        return JSONResponse(outcome.body, status_code=outcome.status)

    bundle.bind_route_runner(run_route)
    return app


def _upstream_model(call: Any) -> str:
    return str(call.body.get("model"))


def test_subagent_follows_the_observed_main_tier_and_logs_metadata(tmp_path: Path) -> None:
    transport = FakeTransport(*[_ok()] * 5)
    app = _app(tmp_path, transport)
    session = {"x-claude-code-session-id": "sess-1"}

    async def go():
        async with client(app) as c:
            replies = [await c.post("/v1/messages", json={"model": "pool-low", "max_tokens": 8, "messages": [
                {"role": "user", "content": "hi"}]}, headers={**session, "x-claude-code-request-class": "subagent"})]
            replies.append(await c.post("/v1/messages", json={"model": "tier-top", "max_tokens": 8, "messages": [
                {"role": "user", "content": "hi"}]}, headers={**session, "x-claude-code-request-class": "main"}))
            for model in ("pool-low", "tier-top", "pool-high"):
                replies.append(await c.post("/v1/messages", json={"model": model, "max_tokens": 8, "messages": [
                    {"role": "user", "content": "hi"}]}, headers={
                    "x-claude-code-session-id": "sess-2" if model == "pool-high" else "sess-1",
                    "x-claude-code-request-class": "subagent"}))
            routes = (await c.get("/__routes")).json()
            return replies, routes

    replies, routes = asyncio.run(go())
    assert all(r.status_code == 200 for r in replies)
    models = [_upstream_model(call) for call in transport.calls]
    assert "pool-low-4" in models[0], "unknown parent: pool-low is already the fallback"
    assert "top-3" in models[1]
    assert "pool-high-5" in models[2], "parent observed on tier-top: pool request follows to pool-high"
    assert "top-3" in models[3], "explicit model at the parent tier stays"
    assert "pool-low-4" in models[4], "another session with unknown parent falls back"
    view = routes["subagent_policy"]
    assert view["available"] and view["tracker"]["by_main"] == {"tier-top": 1}
    assert view["tracker"]["counts"]["followed"] == 1 and view["tracker"]["counts"]["unknown_main_fallback"] == 1
    assert view["request_classes"] == {"main": 1, "subagent": 4}
    store = json.loads((tmp_path / "data" / "session-main-routes.json").read_text())
    assert [entry["route"] for entry in store["sessions"].values()] == ["tier-top"]


def test_internal_metadata_never_reaches_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"model": "tier-mid", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}],
            "metadata": {"user_id": "u-1", "main_tier": "tier-top", "offload": {"decision": "offload"},
                         "offload_decision": "offload", "offload_cited_snippets": ["x"],
                         "mp_automode_protocol": "block"}}

    def send(app: Any, transport: FakeTransport) -> dict[str, Any]:
        async def go():
            async with client(app) as c:
                return await c.post("/v1/messages", json=body)

        assert asyncio.run(go()).status_code == 200
        return transport.calls[-1].body

    transport = FakeTransport(_ok())
    sent = send(_app(tmp_path / "a", transport), transport)
    assert sent.get("metadata", {}).get("user_id") == "u-1"
    assert not {"main_tier", "offload", "offload_decision", "offload_cited_snippets",
                "mp_automode_protocol"} & set(sent.get("metadata", {}))

    # Negative control: with the strip disabled the same assertion would fail.
    monkeypatch.setattr(plugins_mod, "strip_internal_metadata", lambda payload: json.loads(json.dumps(payload)))
    transport = FakeTransport(_ok())
    leaked = send(_app(tmp_path / "b", transport), transport)
    assert "main_tier" in leaked.get("metadata", {})


def test_native_classifier_is_intercepted_and_validated(tmp_path: Path) -> None:
    classifier = {"model": "tier-top", "max_tokens": 64, "system": [{"type": "text", "text": PREFIX + " rules"}],
                  "messages": [{"role": "user", "content": "<transcript>rm x</transcript>\nAnswer <block>yes</block>"}]}
    transport = FakeTransport(_ok("<block>no</block>"))
    app = _app(tmp_path, transport)

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=classifier)

    reply = asyncio.run(go())
    assert reply.status_code == 200 and reply.json()["content"][0]["text"] == "<block>no</block>"
    assert "judge-6" in _upstream_model(transport.calls[0]), "classifier calls use the classifier route"
    assert "mp_automode_protocol" not in transport.calls[0].body.get("metadata", {})
    bundle = app.state.plugins
    counts = bundle.routes_views()["automode"]["counts"]
    assert counts["block:identified"] == 1 and counts["block:valid"] == 1, "the route loop validated the verdict"
    assert bundle.validate_classifier_reply({"content": [{"type": "text", "text": "maybe"}]}, "block", "judge") != "valid"


def test_unverified_classifier_definition_fails_closed(tmp_path: Path) -> None:
    transport = FakeTransport()
    app = _app(tmp_path, transport)
    (tmp_path / "settings" / "claude-code-features.json").write_text(json.dumps({
        "client": "claude-code", "extracted": {"features": {}, "protocols": {
            "auto_mode": {"match": "system_prefix", "text": PREFIX}}}}))
    classifier = {"model": "tier-top", "max_tokens": 64, "system": PREFIX,
                  "messages": [{"role": "user", "content": "<transcript>x</transcript> <block>"}]}

    async def go():
        async with client(app) as c:
            return await c.post("/v1/messages", json=classifier)

    reply = asyncio.run(go())
    assert reply.status_code == 503 and reply.json()["error"]["type"] == "classifier_unavailable"
    assert not transport.calls


def test_policy_loaders_are_the_live_hot_loaders(tmp_path: Path) -> None:
    path = tmp_path / "subagent-policy.json"
    path.write_text(json.dumps(POLICY))
    bundle = load_plugin_bundle(subagent_policy_path=path)
    assert bundle.subagent_policy_loader.load().value.fallback_when_main_unknown == "pool-low"
    path.write_text(json.dumps({**POLICY, "mode": "sometimes"}))
    fresh = load_plugin_bundle(subagent_policy_path=path)
    with pytest.raises(Exception):
        fresh.subagent_policy_loader.load()
    assert bundle.subagent_config()["mode"] == "follow_main", "the running bundle keeps its last-good policy"


def test_offload_wiring_runtime_classifies_and_hands_off_on_messages(tmp_path: Path) -> None:
    routes = """\
premium_routes: [tier-top]
routes:
  tier-top:
    - {upstream: claude-api/top-1, provider: anthropic}
  judge:
    - {upstream: codex/judge-1, provider: openai}
  offload:
    - {upstream: codex/cheap-1, provider: openai}
"""
    import json as _json
    from mpgateway_offload import offload_policy as P
    from wave8_gateway_support import chat_sse

    decision_json = _json.dumps({
        "decision": "offload",
        "category": "known_information",
        "needs": {k: False for k in P.NEEDS},
        "current_task": {
            "kind": "tool_continuation",
            "input_refs": ["/messages/2/content/0"],
            "objective": "Summarize the build result",
            "anchor": {"ref": "/messages/2/content/0", "quote": "call_1"},
            "must_do": ["Summarize the build result"],
            "not_required": [],
            "known_state": [],
        },
        "evidence": ["/messages/2/content/0"],
        "constraints": ["/system"],
        "recited": [{"claim": "Build complete", "ref": "/messages/2/content/0",
                     "quote": "Build complete with 0 errors."}],
        "new_decision_required": False,
        "unresolved": [],
        "reason": "Restatement only",
    })
    transport = FakeTransport(
        (200, chat_sse(decision_json)),
        (200, chat_sse("Summary: build passed.")),
    )
    app = build(
        tmp_path, transport, routes=routes,
        offload_classifier_route="judge", offload_route="offload", offload_apply=True,
    )
    body = {
        "model": "tier-top",
        "max_tokens": 64,
        "system": "You are a coding assistant.",
        "tools": [{"name": "Bash", "description": "Run shell", "input_schema": {"type": "object", "properties": {"cmd": {"type": "string"}}}}],
        "messages": [
            {"role": "user", "content": "Run the test suite and summarize the output."},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"cmd": "pytest"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1",
                                          "content": "Build complete with 0 errors."}]},
        ],
    }

    async def go():
        async with client(app) as c:
            resp = await c.post("/v1/messages", json=body, headers={"x-claude-code-request-class": "main"})
            routes_view = (await c.get("/__routes")).json()
            return resp, routes_view

    resp, routes_view = asyncio.run(go())
    assert resp.status_code == 200
    assert resp.json()["content"][0]["text"] == "Summary: build passed."
    assert [c.body["model"] for c in transport.calls] == ["codex/judge-1", "codex/cheap-1"]
    assert routes_view["offload"]["state"] == "on"
    assert routes_view["offload"]["offload_route"] == "offload"
    assert "preparation_pool" in routes_view
