"""Regression tests closing UCP legacy-parity gaps G1-G6 and mpcore.batch_queue primitives."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import fastapi
import httpx
import pytest
from mpcore.batch_queue import disjoint_groups, snapshot_payload
from mpcore.credentials import CredentialBroker
from mpcore.http_guard import EgressPolicy
from mpgateway import __main__ as gw_main
from mpgateway.app import create_gateway_app
from mpgateway.bifrost_logs import BifrostLogSink
from mpgateway.config import GatewayConfigLoader
from mpgateway.context import CompactionLedger, validate_compaction
from mpgateway.offload_wiring import OffloadWiring
from mpgateway.plugins import GatewayPluginBundle
from mpgateway.provenance import ThinkingOrigin
from mpgateway.shaping import session_key
from mpgateway_harness.tool_algebra import ToolAlgebra
from mpgateway_offload import offload_eval as E
from mpgateway_offload.decisions import DEFAULT_DECISION_POLICY
from mpgateway_offload.subagent import SessionMainStore
from wave8_gateway_support import BASE, FakeTransport, build, client, message_events, prompt, sse


def _run(coro):
    return asyncio.run(coro)


def test_g1_sync_counter_routes_gemini_count_tokens_and_refuses_antigravity(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    class FakeResp:
        def __init__(self, body: dict[str, Any], status_code: int = 200) -> None:
            self._body = body
            self.status_code = status_code

        def json(self) -> dict[str, Any]:
            return self._body

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> FakeResp:
            seen.append((url, json))
            if ":countTokens" in url:
                return FakeResp({"totalTokens": 4321})
            return FakeResp({"input_tokens": 1234})

    monkeypatch.setattr(httpx, "Client", FakeClient)
    counter = gw_main._sync_counter(
        CredentialBroker(),
        "http://127.0.0.1:8317/v1",
        None,
        ThinkingOrigin(None),
        EgressPolicy(allow_private=True),
    )
    assert counter("antigravity/gemini-4-neon", {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}) is None
    assert seen == []

    gem = counter("gemini/gemini-3.8-flash", {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]})
    assert gem == 4321
    assert seen[-1][0] == "http://127.0.0.1:8317/v1beta/models/gemini/gemini-3.8-flash:countTokens"

    anth = counter("claude-api/claude-sonnet", {"model": "claude-api/claude-sonnet", "messages": [{"role": "user", "content": "hi"}]})
    assert anth == 1234
    assert seen[-1][0] == "http://127.0.0.1:8317/v1/messages/count_tokens"


def test_g1_offload_wiring_skips_antigravity_and_reaches_gemini_counter(tmp_path: Path) -> None:
    called: list[tuple[str, dict[str, Any]]] = []

    def count_model(species: str, body: dict[str, Any]) -> int | None:
        called.append((species, body))
        return 777 if "contents" in body else None

    decl = {
        "routes": {
            "offload": [
                {"upstream": "antigravity/a1"},
                {"upstream": "antigravity/a2"},
                {"upstream": "antigravity/a3"},
                {"upstream": "gemini/gemini-3.8-flash"},
            ],
            "offload-classifier": [{"upstream": "gemini/gemini-3.5-flash-lite"}],
        },
        "premium_routes": ["reasoning"],
    }
    wiring = OffloadWiring(
        policy=lambda: DEFAULT_DECISION_POLICY,
        claude_features=lambda: None,
        data_dir=tmp_path,
        classifier_route="offload-classifier",
        offload_route="offload",
        ledger=None,
        compaction=lambda: validate_compaction({}),
        declaration=lambda: decl,
        count_model=count_model,
    )
    measure = wiring._token_measure("offload")
    val = measure({"messages": [{"role": "user", "content": "hello"}]})
    assert int(val) == 777
    assert called[0][0] == "gemini/gemini-3.8-flash"
    assert "contents" in called[0][1]
    assert wiring.view()["token_count_paths"].get("cpa_gemini") == 1


def test_g2_and_g3_observe_main_before_offload_and_pure_claude_server_review_bypass(tmp_path: Path) -> None:
    routes_yaml = """
routes:
  high-reasoning:
    - upstream: claude/claude-opus-4-5
      provider: anthropic
  mixed:
    - upstream: claude/claude-opus-4-5
      provider: anthropic
    - upstream: openai-api/gpt-5
      provider: openai
  subagent-high:
    - upstream: claude/claude-sonnet-4-5
      provider: anthropic
  subagent:
    - upstream: claude/claude-haiku-4-5
      provider: anthropic
"""
    sub_policy = {
        "tiers": {"high-reasoning": "subagent-high"},
        "default_subagent": "subagent",
    }
    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text(routes_yaml, encoding="utf-8")
    sub_file = tmp_path / "subagent.json"
    sub_file.write_text(json.dumps(sub_policy), encoding="utf-8")

    transport = FakeTransport(
        (200, sse(message_events({"type": "text", "text": "subagent-ok"}))),
        (200, sse(message_events({"type": "text", "text": "pure-claude-ok"}))),
    )

    events: list[str] = []

    class RecordingOffload:
        def __init__(self) -> None:
            self.preflights = 0
            self.handles = 0

        def compaction_preflight(self, payload: dict[str, Any], headers: Any, body_bytes: int) -> fastapi.Response | None:
            self.preflights += 1
            events.append("preflight")
            return None

        async def handle(self, *, payload: dict[str, Any], headers: Any, body_bytes: int,
                         run_route: Any, is_disconnected: Any = None) -> fastapi.Response | None:
            self.handles += 1
            events.append("offload_handle")
            if payload.get("model") == "mixed":
                return fastapi.responses.JSONResponse({"type": "message", "role": "assistant", "content": [{"type": "text", "text": "offloaded"}]})
            return None

    class SpyPlugins(GatewayPluginBundle):
        async def intercept(self, *, payload: Any, headers: Any, dialect: str, path: str) -> Any:
            events.append("intercept")
            return None

    from mpgateway.admission import AdmissionBarrier
    from mpgateway.context import CompactionLedger, overrides_document, compaction_document
    from mpgateway.executor import GatewayExecutor
    from mpgateway.health import HealthStore
    from mpgateway.provenance import FallbackMarkers
    from mpgateway.providers import build_default_provider_registry
    from mpgateway.routing import RouteRunner
    from mpgateway.telemetry import BoundedTelemetrySink

    loader = GatewayConfigLoader(routes_file, upstream_base_url=BASE, upstream_secret_ref_name="K")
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
    )
    store = SessionMainStore(None)
    plugins = SpyPlugins(
        session_store=store,
        route_names=lambda: loader.table().route_order,
    )
    offload = RecordingOffload()
    app = create_gateway_app(
        loader, runner=runner, barrier=AdmissionBarrier(), telemetry=BoundedTelemetrySink(),
        plugins=plugins, offload_wiring=offload,
    )

    async def exercise() -> None:
        async with client(app) as c:
            # G2: main turn offloaded early on "mixed" still records parent_main? Let's test on "high-reasoning"
            # first with a force-offload wrapper, then a subagent call on same session.
            orig_handle = offload.handle

            async def force_offload(*, payload: dict[str, Any], headers: Any, body_bytes: int,
                                    run_route: Any, is_disconnected: Any = None) -> fastapi.Response | None:
                events.append("offload_handle")
                if payload.get("model") == "high-reasoning":
                    return fastapi.responses.JSONResponse({"type": "message", "content": [{"type": "text", "text": "offloaded-main"}]})
                return None

            offload.handle = force_offload  # type: ignore[method-assign]
            hdr_g2 = {"x-claude-code-request-class": "main", "x-claude-code-session-id": "sess-g2"}
            r_main = await c.post(
                "/v1/messages",
                json=prompt("high-reasoning"),
                headers=hdr_g2,
            )
            assert r_main.status_code == 200 and r_main.json()["content"][0]["text"] == "offloaded-main"
            assert store.get_main(session_key(hdr_g2, prompt("high-reasoning"))) == "high-reasoning"

            r_sub = await c.post(
                "/v1/messages",
                json=prompt("subagent"),
                headers={"x-claude-code-request-class": "subagent", "x-claude-code-session-id": "sess-g2"},
            )
            assert r_sub.status_code == 200, r_sub.text
            assert transport.calls[0].body["model"] == "claude/claude-sonnet-4-5"

            # G3: pure-claude route with official server review skips intercept and offload_handle,
            # but runs compaction_preflight and reaches upstream directly.
            events.clear()
            offload.handle = orig_handle  # type: ignore[method-assign]
            review_body = {
                **prompt("high-reasoning"),
                "safeguards": [{"type": "dangerous_tool_use"}],
            }
            hdr_g3 = {
                "anthropic-beta": "dangerous-tool-use-2026-09-03",
                "x-claude-code-request-class": "main",
                "x-claude-code-session-id": "sess-g3",
            }
            r_rev = await c.post(
                "/v1/messages",
                json=review_body,
                headers=hdr_g3,
            )
            assert r_rev.status_code == 200
            assert "intercept" not in events
            assert "offload_handle" not in events
            assert "preflight" in events
            assert store.get_main(session_key(hdr_g3, review_body)) == "high-reasoning"

            # Mixed route with server review still goes through intercept and offload_handle.
            events.clear()
            r_mix = await c.post(
                "/v1/messages",
                json={**prompt("mixed"), "safeguards": [{"type": "dangerous_tool_use"}]},
                headers={"anthropic-beta": "dangerous-tool-use-2026-09-03"},
            )
            assert r_mix.status_code == 200
            assert events == ["intercept", "offload_handle"]

    _run(exercise())


def test_g4_bifrost_record_decision_usage_aistudio_and_bifrost_backfill() -> None:
    executed: list[tuple[str, tuple[Any, ...]]] = []

    class FakeCursor:
        def execute(self, sql: str, params: tuple[Any, ...]) -> None:
            executed.append((" ".join(sql.split()), params))

        def close(self) -> None:
            pass

    class FakeConn:
        closed = False

        def cursor(self) -> FakeCursor:
            return FakeCursor()

        def commit(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    sink = BifrostLogSink(lambda: FakeConn(), skip_upstream_prefixes=("aistudio/",), flush_interval=0.01)
    try:
        # aistudio decision rows bypass skip_upstream_prefixes and insert object_type='decisions'.
        sink.record_decision_usage(
            "", 321, 0.0000321, upstream="aistudio", latency_s=0.25,
            gate_result={"verdict": "keep", "reason": "category_reasoning", "summary": {"model": "gemini-decision-1"}},
        )
        # bifrost decision rows backfill UPDATE logs with object_type='decisions'.
        sink.record_decision_usage(
            "bf-req-42", 654, 0.0000654, upstream="bifrost", latency_s=0.4,
            gate_result={"verdict": "offload", "reason": "direct_offload", "summary": {"model": "gemini-decision-1"}},
            backfill_delays=(0.0,),
            background=False,
        )
    finally:
        assert sink.close(2.0)

    inserts = [p for sql, p in executed if sql.startswith("INSERT INTO logs")]
    updates = [p for sql, p in executed if sql.startswith("UPDATE logs SET object_type = 'decisions'")]
    assert len(inserts) == 1
    assert "decisions" in inserts[0]
    assert len(updates) == 1
    assert updates[0][0] == 654 and updates[0][-1] == "bf-req-42"


def test_g5_write_to_file_description_strips_append_when_edit_absent() -> None:
    write_only = [
        {"name": "Write", "description": "Write file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}}, "required": ["file_path", "content"]}},
        {"name": "Read", "description": "Read file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]}},
    ]
    write_and_edit = [
        *write_only,
        {"name": "Edit", "description": "Edit file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}}, "required": ["file_path", "old_string", "new_string"]}},
    ]
    alg = ToolAlgebra(enable_continuations=True)
    proj_no_edit, _ = alg.project_declarations(write_only)
    proj_with_edit, _ = alg.project_declarations(write_and_edit)

    desc_no_edit = next(t["description"] for t in proj_no_edit if t["name"] == "write_to_file")
    desc_with_edit = next(t["description"] for t in proj_with_edit if t["name"] == "write_to_file")
    assert "Append" not in desc_no_edit
    assert "Append" in desc_with_edit


def test_g6_and_batch_queue_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OFFLOAD_ACCEPT_AUXILIARY_FEATURES", "0")
    args = gw_main._build_parser().parse_args(["--routes", str(tmp_path / "routes.yaml")])
    assert args.offload_accept_auxiliary_features == "0"

    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text("routes:\n  main:\n    - openai-api/gpt-5\n")
    app = gw_main.build_runtime_app(
        routes_file,
        allow_private_upstreams=True,
        upstream_base_url=BASE,
        offload_classifier_route="main",
        offload_accept_auxiliary_features=False,
    )
    assert app.state.offload_wiring is not None
    assert app.state.offload_wiring._accept_auxiliary_features is False

    # mpcore.batch_queue primitives sanity check.
    groups = disjoint_groups(4, [(0, 2), (2, 3)])
    assert groups == {0: 0, 1: 1, 2: 0, 3: 0}
    copied, charge = snapshot_payload({"a": [1, 2]}, 10000)
    assert copied == {"a": [1, 2]} and charge > 0
