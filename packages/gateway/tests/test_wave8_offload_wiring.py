"""Tests for OffloadWiring (compaction preflight, two-stage gate, handoff/fallback, token counting, circuit breaker)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import fastapi
import pytest
from starlette.requests import ClientDisconnect

from mpgateway.context import CompactionLedger, validate_compaction
from mpgateway.offload_wiring import OffloadWiring, _ExactCount
from mpgateway.provenance import ThinkingOrigin
from mpgateway_offload import offload_eval as E
from mpgateway_offload import offload_policy as P
from mpgateway_offload import offload_runtime as RT
from mpgateway_offload.decisions import DEFAULT_DECISION_POLICY


def _req(text: str = "Report recorded status.", *, model: str = "reasoning", **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": 32000,
        "system": [{"type": "text", "text": "Never mutate production."}],
        "messages": [
            {"role": "user", "content": "Baseline recorded: 148 tests green, 56 mutants killed."},
            {"role": "assistant", "content": "Recorded."},
            {"role": "user", "content": text},
        ],
        "tools": [{"name": "Bash", "description": "Run command",
                   "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
    }
    body.update(over)
    return body


def _verdict(**over: Any) -> dict[str, Any]:
    v: dict[str, Any] = {
        "decision": "offload",
        "category": "known_information",
        "needs": {k: False for k in P.NEEDS},
        "current_task": {
            "kind": "user_message",
            "input_refs": ["/messages/2/content"],
            "objective": "Report recorded facts",
            "anchor": {"ref": "/messages/2/content", "quote": "Report recorded status."},
            "must_do": ["Report recorded status"],
            "not_required": [],
            "known_state": [],
        },
        "evidence": ["/messages/2/content"],
        "constraints": ["/system"],
        "recited": [{"claim": "148 tests green", "ref": "/messages/0/content",
                     "quote": "148 tests green, 56 mutants killed"}],
        "new_decision_required": False,
        "unresolved": [],
        "reason": "Restatement only",
    }
    v.update(over)
    return v


def _decl(offload_upstream: str = "openai/fake-offload",
          classifier_upstream: str = "gemini/fake-classifier") -> dict[str, Any]:
    return {
        "routes": {
            "offload": [{"upstream": offload_upstream}],
            "offload-classifier": [{"upstream": classifier_upstream}],
            "reasoning": [{"upstream": "claude/fake-main"}],
        },
        "premium_routes": ["reasoning"],
    }


def _json_response(obj: Any, status_code: int = 200, headers: dict[str, str] | None = None) -> fastapi.Response:
    return fastapi.responses.JSONResponse(obj, status_code=status_code, headers=headers)


def test_offload_wiring_handoff_fallback_ledger_and_views(tmp_path: Path) -> None:
    async def exercise() -> None:
        ledger = CompactionLedger(tmp_path / "ledger.json")
        compaction = validate_compaction({"proactive": {"enabled": True, "trigger_tokens": 50000}})
        counts_called: list[tuple[str, dict[str, Any]]] = []

        def count_model(species: str, body: dict[str, Any]) -> int:
            counts_called.append((species, body))
            return 12000

        wiring = OffloadWiring(
            policy=lambda: DEFAULT_DECISION_POLICY,
            claude_features=lambda: None,
            data_dir=tmp_path,
            classifier_route="offload-classifier",
            offload_route="offload",
            ledger=ledger,
            compaction=lambda: compaction,
            apply=True,
            prep_workers=2,
            prep_queue=4,
            hold_budget_s=10.0,
            declaration=lambda: _decl(),
            budget_for=lambda upstream: 40000,
            count_model=count_model,
            human_guard=False,
        )
        assert wiring.pool_view()["state"] == "not_started"
        await wiring.start()
        assert wiring.view()["state"] == "on"

        # 1) Exact token count from prepare feeds CompactionLedger.observe (without changing carrier),
        #    and exact memo cache reuses the count across probe + execution body.
        calls: list[dict[str, Any]] = []

        async def run_route(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> fastapi.Response:
            calls.append({"route": route, "kw": kw, "model": payload.get("model")})
            if kw.get("internal_classifier"):
                return _json_response({"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                       "content": [{"type": "text", "text": json.dumps(_verdict())}]})
            return _json_response({"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                   "content": [{"type": "text", "text": "done"}]})

        req = _req()
        raw_len = len(E.encoded(req))
        hdrs = {"x-claude-code-request-class": "main", "x-claude-code-session-id": "sess-1"}
        resp = await wiring.handle(payload=req, headers=hdrs, body_bytes=raw_len, run_route=run_route)
        assert resp is not None and resp.status_code == 200
        assert [c["route"] for c in calls] == ["offload-classifier", "offload"]
        assert calls[0]["kw"]["internal_classifier"] is True
        assert calls[1]["kw"]["offload_handoff"] is True
        # Exact count observed in ledger (12000) and memoized for the second identical measure.
        assert ledger.stats()["largest_tokens"] == 12000
        assert wiring.view()["token_count_paths"].get("cpa_openai") == 1
        assert wiring.view()["token_count_paths"].get("memo", 0) >= 1

        # 2) Handoff route error (x-ucp-route-error) falls back cleanly to returning None so normal route runs.
        async def run_route_err(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> fastapi.Response:
            if kw.get("internal_classifier"):
                return _json_response({"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                       "content": [{"type": "text", "text": json.dumps(_verdict())}]})
            return _json_response({"type": "error"}, status_code=200,
                                  headers={RT.ROUTE_ERROR_HEADER: "exhausted"})

        fallback_res = await wiring.handle(payload=req, headers=hdrs, body_bytes=raw_len, run_route=run_route_err)
        assert fallback_res is None, "failed handoff must fall through to the normal route loop"

        # 3) Compaction preflight fires BEFORE offload when ledger reaches trigger_tokens.
        ledger.record(
            next(iter(ledger.entries)), 60000, raw_len, "claude/fake-main")
        preflight_calls: list[str] = []

        async def never_called(route: str, *args: Any, **kw: Any) -> fastapi.Response:
            preflight_calls.append(route)
            return _json_response({})

        compact_resp = await wiring.handle(payload=req, headers=hdrs, body_bytes=raw_len, run_route=never_called)
        assert compact_resp is not None and compact_resp.status_code == 400
        assert compact_resp.headers.get(RT.ROUTE_ERROR_HEADER) == "too_long"
        assert preflight_calls == []

        await wiring.stop(3.0)
        journal_file = tmp_path / "offload-decisions.jsonl"
        assert journal_file.is_file()
        rows = [json.loads(line) for line in journal_file.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 2 and rows[1]["fell_back_to_original"] is True

    asyncio.run(exercise())


def test_offload_wiring_disconnect_vs_failure_streak_and_cool_off(tmp_path: Path) -> None:
    now = [100.0]

    async def exercise() -> None:
        wiring = OffloadWiring(
            policy=lambda: DEFAULT_DECISION_POLICY,
            claude_features=lambda: None,
            data_dir=tmp_path,
            classifier_route="offload-classifier",
            offload_route="offload",
            ledger=None,
            compaction=lambda: validate_compaction({}),
            declaration=lambda: _decl(),
            fail_streak=2,
            cool_off_s=60.0,
            clock=lambda: now[0],
            human_guard=False,
        )
        await wiring.start()

        # ClientDisconnect returns 499 and NEVER increments failure streak.
        async def disconnect_runner(*args: Any, **kw: Any) -> fastapi.Response:
            raise ClientDisconnect()

        res_499 = await wiring.handle(payload=_req(), headers={}, body_bytes=100, run_route=disconnect_runner)
        assert res_499 is not None and res_499.status_code == 499
        assert wiring.view()["consecutive_failures"] == 0 and wiring.view()["state"] == "on"

        # Wrapper exception streak trips cooling_off; advancing clock recovers it.
        async def boom(*args: Any, **kw: Any) -> Any:
            raise RuntimeError("injected wrapper bug")

        wiring._handler = boom
        assert await wiring.handle(payload=_req(), headers={}, body_bytes=100, run_route=disconnect_runner) is None
        assert wiring.view()["consecutive_failures"] == 1 and wiring.view()["state"] == "on"
        assert await wiring.handle(payload=_req(), headers={}, body_bytes=100, run_route=disconnect_runner) is None
        assert wiring.view()["state"] == "cooling_off" and wiring.view()["off_for_s"] == 60

        now[0] += 61.0
        assert wiring.view()["state"] == "on"
        await wiring.stop(3.0)

    asyncio.run(exercise())


def test_token_measure_cleans_foreign_thinking_and_falls_back(tmp_path: Path) -> None:
    thinking = ThinkingOrigin()
    seen_bodies: list[tuple[str, dict[str, Any]]] = []

    def count_model(species: str, body: dict[str, Any]) -> int | None:
        seen_bodies.append((species, body))
        return 777 if species.startswith("claude/") else None

    wiring = OffloadWiring(
        policy=lambda: DEFAULT_DECISION_POLICY,
        claude_features=lambda: None,
        data_dir=tmp_path,
        classifier_route="offload-classifier",
        offload_route="offload",
        ledger=None,
        compaction=lambda: validate_compaction({}),
        declaration=lambda: _decl(offload_upstream="claude/fake-sonnet"),
        thinking=thinking,
        count_model=count_model,
    )
    payload = _req()
    payload["messages"][1]["content"] = [
        {"type": "redacted_thinking", "data": "foreign-sig-not-recorded"},
        {"type": "text", "text": "Recorded."},
    ]
    measure = wiring._token_measure("offload")
    val = measure(payload)
    assert val == 777 and isinstance(val, _ExactCount) and getattr(val, "exact", False) is True
    # Foreign redacted_thinking was dropped before sending to Anthropic count_tokens.
    sent_blocks = seen_bodies[0][1]["messages"][1]["content"]
    assert all(b.get("type") != "redacted_thinking" for b in sent_blocks)

    # When count_model fails (returns None), falls back to tiktoken or byte estimate (never _ExactCount).
    wiring_fail = OffloadWiring(
        policy=lambda: DEFAULT_DECISION_POLICY,
        claude_features=lambda: None,
        data_dir=tmp_path,
        classifier_route="offload-classifier",
        offload_route="offload",
        ledger=None,
        compaction=lambda: validate_compaction({}),
        declaration=lambda: _decl(offload_upstream="openai/fake-offload"),
        count_model=lambda s, b: None,
    )
    est = wiring_fail._token_measure("offload")(payload)
    assert est > 0 and not getattr(est, "exact", False)


def test_disabled_when_classifier_route_empty(tmp_path: Path) -> None:
    async def exercise() -> None:
        wiring = OffloadWiring(
            policy=lambda: DEFAULT_DECISION_POLICY,
            claude_features=lambda: None,
            data_dir=tmp_path,
            classifier_route="",
            offload_route="offload",
            ledger=None,
            compaction=lambda: validate_compaction({}),
        )
        await wiring.start()
        assert wiring.view()["state"] == "not_configured"
        res = await wiring.handle(payload=_req(), headers={}, body_bytes=50, run_route=lambda *a, **k: asyncio.sleep(0))
        assert res is None
        await wiring.stop()

    asyncio.run(exercise())


def test_cost_gate_skips_free_primary_exhausted_offload_and_inverted_same_channel(tmp_path: Path) -> None:
    from mpgateway.health import HealthStore
    from mpgateway.pricing import PricingRate, PricingTier

    class _FakePricing:
        def __init__(self) -> None:
            self._rates = {
                "claude/claude-opus-5-5": PricingRate(4e-6, 20e-6, 0.2e-6, 5e-6),
                "claude/claude-haiku-5-5": PricingRate(
                    0.1e-6, 0.5e-6, 0.01e-6, 0.125e-6,
                    tiers=(PricingTier(100_000, 0.5e-6, 2.5e-6, 0.05e-6, 0.625e-6),),
                ),
            }

        def effective_rate(self, model: str, context_tokens: int = 0) -> tuple[PricingRate | None, str | None]:
            rate = self._rates.get(model)
            if rate is None:
                return None, None
            for tier in sorted(rate.tiers, key=lambda t: t.threshold, reverse=True):
                if context_tokens > tier.threshold:
                    return PricingRate(
                        tier.input if tier.input is not None else rate.input,
                        tier.output if tier.output is not None else rate.output,
                        tier.cache_read if tier.cache_read is not None else rate.cache_read,
                        tier.cache_creation if tier.cache_creation is not None else rate.cache_creation,
                        rate.tiers,
                    ), model
            return rate, model

    async def exercise() -> None:
        health = HealthStore()
        decl = {
            "routes": {
                "reasoning": [
                    {"upstream": "antigravity/gemini-4-neon-xhigh"},
                    {"upstream": "claude/claude-opus-5-5"},
                ],
                "offload": [{"upstream": "codex/gpt-5.6-luna"}],
                "offload-classifier": [{"upstream": "aistudio/gemini-3.5-flash-lite"}],
            },
            "premium_routes": ["reasoning"],
        }
        calls: list[str] = []

        async def run_route(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> fastapi.Response:
            calls.append(route)
            if kw.get("internal_classifier"):
                return _json_response({"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                       "content": [{"type": "text", "text": json.dumps(_verdict())}]})
            return _json_response({"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                   "content": [{"type": "text", "text": "ok"}]})

        w1_dir = tmp_path / "w1"
        w2_dir = tmp_path / "w2"
        w1_dir.mkdir()
        w2_dir.mkdir()
        wiring = OffloadWiring(
            policy=lambda: DEFAULT_DECISION_POLICY,
            claude_features=lambda: None,
            data_dir=w1_dir,
            classifier_route="offload-classifier",
            offload_route="offload",
            ledger=None,
            compaction=lambda: validate_compaction({}),
            apply=True,
            declaration=lambda: decl,
            health=health,
            pricing=_FakePricing(),
            human_guard=False,
        )
        req = _req()
        raw_len = len(E.encoded(req))

        # 1) Primary currently resolves to free antigravity channel -> skip classification immediately.
        assert await wiring.handle(payload=req, headers={}, body_bytes=raw_len, run_route=run_route) is None
        assert calls == []

        # 2) Once antigravity cools down and claude/claude-opus-5-5 rises to top, classification engages.
        from mpgateway.failures import UpstreamFailure
        health.mark_failure("antigravity-gemini-4-neon-xhigh",
                            UpstreamFailure(http_status=429, error_type="rate_limit_error", message="429"),
                            channel="antigravity")
        resp = await wiring.handle(payload=req, headers={}, body_bytes=raw_len, run_route=run_route)
        assert resp is not None and calls == ["offload-classifier", "offload"]
        calls.clear()

        # 3) When offload pool is completely cooling down, skip classification immediately.
        health.mark_failure("codex-gpt-5.6-luna",
                            UpstreamFailure(http_status=429, error_type="rate_limit_error", message="429"),
                            channel="codex")
        assert await wiring.handle(payload=req, headers={}, body_bytes=raw_len, run_route=run_route) is None
        assert calls == []

        # 4) Same-channel economic inversion: >100k claude-haiku cold write ($0.625/M) >= claude-opus hot read ($0.20/M) -> skip.
        decl_inv = {
            "routes": {
                "reasoning": [{"upstream": "claude/claude-opus-5-5"}],
                "offload": [{"upstream": "claude/claude-haiku-5-5"}],
                "offload-classifier": [{"upstream": "aistudio/gemini-3.5-flash-lite"}],
            },
            "premium_routes": ["reasoning"],
        }
        wiring_inv = OffloadWiring(
            policy=lambda: DEFAULT_DECISION_POLICY,
            claude_features=lambda: None,
            data_dir=w2_dir,
            classifier_route="offload-classifier",
            offload_route="offload",
            ledger=None,
            compaction=lambda: validate_compaction({}),
            apply=True,
            declaration=lambda: decl_inv,
            pricing=_FakePricing(),
            human_guard=False,
        )
        # >100k token request (approx 450k chars of varied words) triggers 5x Haiku tier -> skipped.
        big_req = _req()
        big_req["messages"][0]["content"] = ("alpha beta gamma delta epsilon " * 20000)
        assert await wiring_inv.handle(payload=big_req, headers={}, body_bytes=len(E.encoded(big_req)),
                                       run_route=run_route) is None
        assert calls == []
        await wiring.stop()
        await wiring_inv.stop()

        rows1 = [json.loads(line) for line in (tmp_path / "w1" / "offload-decisions.jsonl").read_text().splitlines()]
        assert rows1[0]["basis"] == "cost_gate:active_primary_free_channel"
        assert rows1[2]["basis"] == "cost_gate:offload_pool_unavailable"
        rows2 = [json.loads(line) for line in (tmp_path / "w2" / "offload-decisions.jsonl").read_text().splitlines()]
        assert rows2[0]["basis"] == "cost_gate:offload_not_cheaper_than_primary"

    asyncio.run(exercise())

