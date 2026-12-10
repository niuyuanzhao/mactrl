"""Tests for offload_router, offload_decision_gate, offload_runtime, prep_pool, offload_journal and claude_code_requests."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from mpgateway_offload import claude_code_requests as CC
from mpgateway_offload import offload_decision_gate as DG
from mpgateway_offload import offload_eval as E
from mpgateway_offload import offload_policy as P
from mpgateway_offload import offload_router as R
from mpgateway_offload import offload_runtime as RT
from mpgateway_offload import prep_pool as pool_mod
from mpgateway_offload.offload_journal import Journal

RECAP_TEXT = ("FIXTURE: the user stepped away and is coming back. Recap in under 40 words, "
              "1-2 plain sentences, no markdown, and nothing else at all whatsoever.")
INSTR_HEADER = "Contents of CLAUDE.md and user memory index (fixture header long enough to pass threshold)."


def _features_doc(tmp_path: Path, *, verified: bool = True, failed: dict[str, str] | None = None,
                  fast_path: list[str] | None = None) -> dict[str, Any]:
    blob = tmp_path / "claude"
    blob.write_bytes(b"fixture-binary")
    st = blob.stat()
    return {
        "client": "claude-code",
        "fast_path": list(fast_path if fast_path is not None else ["recap"]),
        "extracted": {
            "at": "2026-01-01",
            "path": str(blob) if verified else str(tmp_path / "missing-binary"),
            "sha256": "a" * 64,
            "bytes": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "version": "2.1.334",
            "version_source": "install_path",
            "features": {
                "recap": {"match": "exact", "text": RECAP_TEXT, "requires": []},
                "monitor_event": {"match": "contains_all", "text": 'Monitor event: "',
                                  "requires": ["<event>", "</event>"]},
                "injected_context": {"match": "wraps_whole_text", "text": "<system-reminder>",
                                     "requires": ["<system-reminder>", "</system-reminder>"]},
                "instructions_header": {"match": "exact", "text": INSTR_HEADER, "requires": []},
            },
            "protocols": {},
            "failed": dict(failed or {}),
            "kept_from_previous": [],
        },
    }


def _decl(premium: list[str] | None = None) -> dict[str, Any]:
    member = {"upstream": "fakeprov/fake-candidate-a", "provider": "openai"}
    return {
        "routes": {
            "offload": [dict(member)],
            "offload-classifier": [dict(member)],
            "general-fast": [dict(member)],
            "reasoning": [dict(member)],
        },
        "premium_routes": list(premium) if premium is not None else ["reasoning"],
    }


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


def _reply(verdict_obj: dict[str, Any]) -> dict[str, Any]:
    return {"type": "message", "role": "assistant", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps(verdict_obj)}]}


class _FakeResp:
    def __init__(self, obj: Any, status_code: int = 200, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.body = E.encoded(obj)
        self.headers = dict(headers or {})


# -- claude_code_requests & router ------------------------------------------------------
def test_feature_recognition_trust_levels_and_fast_path(tmp_path: Path) -> None:
    rec = CC.recorded(_features_doc(tmp_path))
    req = _req(RECAP_TEXT)
    seen = CC.recognize(req, features=rec, headers={"x-claude-code-request-class": "auxiliary"})
    assert seen["shape"] == "recap" and seen["trust"] == CC.HINT
    assert CC.fast_path_allowed(seen) == (False, "text_shape_is_not_authentication")
    assert CC.fast_path_allowed(seen, accept_verified=True) == (True, "operator_accepts_verified_features")
    assert CC.fast_path_allowed(seen, accept_auxiliary=True) == (True, "auxiliary_header_and_verified_feature")

    # Main request class header does NOT qualify for accept_auxiliary.
    seen_main = CC.recognize(req, features=rec, headers={"x-claude-code-request-class": "main"})
    assert CC.fast_path_allowed(seen_main, accept_auxiliary=True) == (False, "auxiliary_request_class_required")

    # Stale install fails closed.
    stale = CC.recorded(_features_doc(tmp_path, verified=False))
    seen_stale = CC.recognize(req, features=stale)
    allowed, why = CC.fast_path_allowed(seen_stale, accept_verified=True)
    assert allowed is False and why == "extracted_build_is_gone"

    # Forged entry proof raises Invalid loudly.
    with pytest.raises(E.Invalid, match="invalid_entry_proof"):
        CC.fast_path_allowed(seen, entry_proof={"trust": CC.ENTRY, "shape": "monitor_event"})

    # Recap text inside history makes exact match ambiguous.
    req_dup = _req(RECAP_TEXT)
    req_dup["messages"][0]["content"] = RECAP_TEXT
    seen_dup = CC.recognize(req_dup, features=rec)
    assert CC.fast_path_allowed(seen_dup, accept_verified=True) == (False, "ambiguous_text_location")


def test_router_premium_gate_guards_fast_path_and_calibration(tmp_path: Path) -> None:
    rec = CC.recorded(_features_doc(tmp_path))
    cfg = R.Config(
        _decl(premium=["reasoning"]),
        classifier_route="offload-classifier",
        offload_route="offload",
        fast_path_route="general-fast",
        features=rec,
        accept_auxiliary_features=True,
        human_guard=True,
    )
    # An ordinary non-premium route short-circuits immediately.
    d_cheap = R.plan(_req(model="subagent"), config=cfg)["final"]
    assert d_cheap["action"] == "keep" and d_cheap["basis"] == "route_not_premium"

    # Auxiliary verified recap uses fast_path_route without classifier.
    d_fast = R.plan(_req(RECAP_TEXT), config=cfg, headers={"x-claude-code-request-class": "auxiliary"})["final"]
    assert d_fast["action"] == "offload" and d_fast["target_route"] == "general-fast"

    # Typed human input kept by deterministic guard before classifier.
    d_human = R.plan(_req("Please fix the bug."), config=cfg)["final"]
    assert d_human["action"] == "keep" and d_human["guard"] == P.GUARD_HUMAN and d_human["human_input"] is True

    # Delta calibration trims to limit - (reported - measured).
    big = "x" * 1600
    long_req = _req("Report status.")
    long_req["messages"] = [
        {"role": "user", "content": "Initial spec: " + big},
        {"role": "assistant", "content": "Step 1: " + big},
        {"role": "user", "content": "Note 1: " + big},
        {"role": "assistant", "content": "Step 2: " + big},
        {"role": "user", "content": "Note 2: " + big},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "Report status."},
    ]
    measure = lambda b: max(1, len(E.encoded(b)) // 4)
    cal_cfg = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload",
                       measure=measure, human_guard=False)
    sent_body, _, _ = P.execution_body(long_req, route="offload", budget_tokens=4000, measure=measure)
    measured_sent = measure(sent_body)
    # Upstream claims measured_sent + 600 tokens against limit = measured_sent + 200 -> delta = 600.
    cal = R.calibrate_handoff(long_req, cal_cfg, sent_body=sent_body,
                              limit=measured_sent + 200, reported_tokens=measured_sent + 600)
    assert cal is not None
    new_body, elided_count, cal_budget = cal
    assert cal_budget == measured_sent - 400
    assert elided_count > 0 and measure(new_body) <= cal_budget


def test_subagent_auxiliary_feature_bypasses_premium_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    decl = _decl()
    for route in ("subagent", "auxiliary-fast"):
        decl["routes"][route] = decl["routes"]["general-fast"]
    config = R.Config(decl, classifier_route="offload-classifier", fast_path_route="auxiliary-fast",
                      features=CC.recorded(_features_doc(tmp_path)), accept_auxiliary_features=True)

    def execute(_probe):
        pytest.fail("No non-premium request should reach the classifier")

    auxiliary = {"X-Claude-Code-Request-Class": "auxiliary"}
    def decide(text, route, headers):
        return R.decide(_req(text, model=route), config=config, execute=execute, headers=headers)

    handoff = decide(RECAP_TEXT, "subagent", auxiliary)
    assert (handoff["action"], handoff["basis"]) == ("offload", "feature_policy:auxiliary_header_and_verified_feature")
    assert handoff["target_route"] == handoff["body"]["model"] == "auxiliary-fast"
    unknown = decide("Fix the bug in app.py", "subagent", auxiliary)
    assert (unknown["action"], unknown["basis"]) == ("keep", "route_not_premium")

    def recognize(*_args, **_kwargs):
        pytest.fail("Ordinary or already addressed requests should not run feature recognition")

    monkeypatch.setattr(CC, "recognize", recognize)
    ordinary = decide("Fix the bug in app.py", "subagent", {"x-claude-code-request-class": "subagent"})
    assert (ordinary["action"], ordinary["basis"]) == ("keep", "route_not_premium")
    direct = decide(RECAP_TEXT, "auxiliary-fast", auxiliary)
    assert (direct["action"], direct["basis"]) == ("keep", "explicit_route_not_reclassified")


# -- decision gate ----------------------------------------------------------------------
def test_decision_gate_two_stage_and_compaction() -> None:
    def ans(cat: str, cat_c: float, nj: float, pf: float, amb: float, sr: str, sr_c: float) -> dict[str, Any]:
        return {
            "usage": {"total_input_tokens": 1000},
            "answers": {
                "category": {"choice": cat, "confidence": cat_c},
                "new_judgment": {"noul": nj},
                "parameters_fixed": {"noul": pf},
                "context_ambiguous": {"noul": amb},
                "safe_route": {"choice": sr, "confidence": sr_c},
            },
        }

    # Reasoning / high new_judgment -> short-circuit keep.
    assert DG.evaluate_gate_answers(ans("reasoning", 0.9, 0.8, 0.2, 0.1, "keep", 0.9))["verdict"] == "keep"
    assert DG.evaluate_gate_answers(ans("known_information", 0.9, 0.6, 0.9, 0.1, "offload", 0.9))["verdict"] == "keep"
    # Eligible known_information -> pass_to_stage2 by default, direct offload when enabled and confident.
    r_pass = DG.evaluate_gate_answers(ans("known_information", 0.9, 0.05, 0.95, 0.05, "offload", 0.9))
    assert r_pass["verdict"] == "pass_to_stage2"
    r_direct = DG.evaluate_gate_answers(
        ans("known_information", 0.9, 0.05, 0.95, 0.05, "offload", 0.9), direct_offload_enabled=True)
    assert r_direct["verdict"] == "offload"

    # Stage-2 fallback adopts offload only when enabled and thresholds satisfied.
    assert DG.evaluate_stage2_fallback(r_pass, enabled=False) is None
    fb = DG.evaluate_stage2_fallback(r_pass, enabled=True)
    assert fb is not None and fb["verdict"] == "offload"

    # Current-turn attached media skips Stage 1, historical media does not.
    req = _req()
    req["messages"][0]["content"] = [
        {"type": "text", "text": "old"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
    ]
    probe_hist = P.classifier_body(req, route="offload-classifier")
    assert DG.extract_decision_input(probe_hist) is not None

    req_cur = _req()
    req_cur["messages"][2]["content"] = [
        {"type": "text", "text": "describe this"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
    ]
    probe_cur = P.classifier_body(req_cur, route="offload-classifier")
    assert DG.extract_decision_input(probe_cur) is None


# -- prep_pool & journal ----------------------------------------------------------------
def test_prep_pool_bounds_backpressure_and_deadline() -> None:
    async def exercise() -> None:
        pool = pool_mod.PreparationPool(workers=1, queued=1)
        gate = threading.Event()
        entered = threading.Event()

        def slow() -> str:
            entered.set()
            gate.wait(2.0)
            pool_mod.remaining()
            return "ok"

        t1 = asyncio.create_task(pool.run(slow, deadline=time.monotonic() + 5.0))
        while not entered.is_set():
            await asyncio.sleep(0.005)
        t2 = asyncio.create_task(pool.run(lambda: "queued", deadline=time.monotonic() + 5.0))
        await asyncio.sleep(0.01)
        # Capacity = 2 (1 active + 1 queued); third request fails fast with WorkBusy.
        with pytest.raises(pool_mod.WorkBusy):
            await pool.run(lambda: "third", deadline=time.monotonic() + 5.0)
        assert pool.status()["rejected"] == 1
        gate.set()
        assert await t1 == "ok"
        assert await t2 == "queued"
        # Expired deadline raises WorkExpired immediately without queuing.
        with pytest.raises(pool_mod.WorkExpired):
            await pool.run(lambda: "late", deadline=time.monotonic() - 0.1)
        pool.close()

    asyncio.run(exercise())


def test_journal_persists_content_free_rows_and_counts_invalid(tmp_path: Path) -> None:
    path = tmp_path / "offload-decisions.jsonl"
    journal = Journal(path, capacity=16, max_row_bytes=8192)
    assert journal.append({"action": "offload", "basis": "classifier:known_information_only", "held_s": 0.12}) is True
    # Cycle / foreign object rejected and counted as invalid, never raises.
    bad: dict[str, Any] = {}
    bad["self"] = bad
    assert journal.append(bad) is False
    journal.flush(5.0)
    assert journal.close(3.0) is True
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["action"] == "offload" and "at" in lines[0]
    status = journal.persistence_status()
    assert status["written"] == 1 and status["invalid"] == 1 and status["dropped"] == 1


# -- offload_runtime --------------------------------------------------------------------
def test_runtime_handoff_route_error_fallback_and_observe_mode(tmp_path: Path) -> None:
    async def exercise() -> None:
        pool = pool_mod.PreparationPool(workers=2, queued=4)
        journal_path = tmp_path / "decisions.jsonl"
        journal = Journal(journal_path)
        cfg = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload", human_guard=False)

        # Case 1: Stage-2 approves offload, handoff returns 200 + x-ucp-route-error (streamed SSE error)
        # -> runtime falls back to original request unchanged and marks fell_back_to_original=True.
        calls: list[dict[str, Any]] = []

        async def run_route(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            calls.append({"route": route, "model": payload.get("model"), "kw": kw})
            if kw.get("internal_classifier"):
                return _FakeResp(_reply(_verdict()))
            if kw.get("offload_handoff"):
                return _FakeResp({"type": "error"}, status_code=200,
                                 headers={RT.ROUTE_ERROR_HEADER: "exhausted"})
            return _FakeResp({"type": "message", "content": [{"type": "text", "text": "original"}]})

        handler = RT.build_runner(cfg, pool=pool, record=journal, apply=True, hold_budget_s=5.0)
        req = _req()
        raw_len = len(E.encoded(req))
        resp = await handler(req, {"x-claude-code-request-class": "main"}, raw_len, run_route)
        assert resp.status_code == 200
        assert [c["route"] for c in calls] == ["offload-classifier", "offload", "reasoning"]
        assert calls[0]["kw"]["internal_classifier"] is True
        assert calls[1]["kw"]["offload_handoff"] is True
        assert calls[2]["kw"]["offload_handoff"] is False

        # Case 2: apply=False (observation mode) never calls offload route; journals applied=False.
        obs_calls: list[str] = []

        async def run_obs(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            obs_calls.append(route)
            if kw.get("internal_classifier"):
                return _FakeResp(_reply(_verdict()))
            return _FakeResp({"ok": True})

        obs_handler = RT.build_runner(cfg, pool=pool, record=journal, apply=False, hold_budget_s=5.0)
        kept = await obs_handler(req, {}, raw_len, run_obs, passthrough_when_kept=True)
        assert kept is None
        assert obs_calls == ["offload-classifier"]

        # Case 3: Stage-1 gate short-circuits to keep without touching Stage-2 classifier.
        gate_calls: list[str] = []

        async def gate_keep(probe_body: Any, *, remaining: float = 5.0) -> dict[str, Any]:
            return {"verdict": "keep", "reason": "category_reasoning", "summary": {"category": "reasoning"}}

        async def run_gate(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            gate_calls.append(route)
            return _FakeResp({"ok": True})

        g_handler = RT.build_runner(cfg, pool=pool, record=journal, decision_gate=gate_keep, apply=True)
        kept2 = await g_handler(req, {}, raw_len, run_gate, passthrough_when_kept=True)
        assert kept2 is None and gate_calls == []

        journal.flush(5.0)
        journal.close(3.0)
        pool.close()
        rows = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 3
        assert rows[0]["fell_back_to_original"] is True and rows[0]["applied"] is True
        assert rows[1]["action"] == "offload" and rows[1]["applied"] is False
        assert rows[2]["basis"] == "decision_gate:category_reasoning"
        # Content-free guarantee: user text and verdict prose never appear in the journal.
        raw_journal = journal_path.read_text(encoding="utf-8")
        assert "148 tests green" not in raw_journal
        assert "Restatement only" not in raw_journal

    asyncio.run(exercise())


def test_runtime_compaction_bypasses_offload_and_tool_provenance() -> None:
    async def exercise() -> None:
        pool = pool_mod.PreparationPool(workers=1, queued=2)
        cfg = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload", human_guard=False)
        calls: list[str] = []

        async def run_route(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            calls.append(route)
            return _FakeResp({"ok": True})

        handler = RT.build_runner(cfg, pool=pool, apply=True)
        out = await handler(_req(), {"x-claude-code-request-class": "compaction"}, 100, run_route,
                            passthrough_when_kept=True)
        assert out is None and calls == []
        pool.close()

    asyncio.run(exercise())
    prov = RT.tool_provenance(
        _req("Run pytest -q on tests/"),
        {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}},
            {"type": "tool_use", "name": "Bash", "input": {"command": "invented --flag"}},
        ]},
    )
    assert prov[0]["arg_in_history"] is True and prov[1]["arg_in_history"] is False


def test_decision_gate_compacts_repeated_mid_system_and_large_plan_into_window() -> None:
    # Reproduces real >1.5MB production probes with 15x identical 30KB role="system" task reminders,
    # a 90KB plan system message, bulky tool schemas, and long thinking blocks.
    repeated_sys = "Task reminder block: " + ("item line\n" * 3000)
    plan_sys = "Plan file contents:\n" + ("detailed architecture note\n" * 3500)
    big_schema = {"type": "object", "properties": {f"p{i}": {"type": "string", "description": "d" * 200} for i in range(40)}}
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "Initial task specification: " + ("spec " * 2000)},
        {"role": "system", "content": plan_sys},
    ]
    for step in range(15):
        msgs.append({"role": "system", "content": repeated_sys})
        msgs.append({"role": "assistant", "content": [
            {"type": "thinking", "thinking": "Internal chain " * 400},
            {"type": "text", "text": f"Completed step {step}: " + ("output " * 800)},
        ]})
        msgs.append({"role": "user", "content": f"Proceed after step {step}."})
    msgs.append({"role": "assistant", "content": "All steps recorded."})
    msgs.append({"role": "user", "content": "Summarize current progress."})
    req = _req()
    req["tools"] = [{"name": f"Tool{k}", "description": "Tool desc", "input_schema": big_schema} for k in range(10)]
    req["messages"] = msgs

    # Test with both a raw pre-slimmed probe (legacy shape) and a freshly built probe.
    raw_probe = {
        "model": "offload-classifier",
        "system": P.PROMPT,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": json.dumps({"request": req}, ensure_ascii=False)},
            {"type": "text", "text": json.dumps({"current_turn": P.locate_turn(req)}, ensure_ascii=False)},
            {"type": "text", "text": P.CLOSING},
        ]}],
    }
    assert len(raw_probe["messages"][0]["content"][0]["text"]) > 800_000
    extracted = DG.extract_decision_input(raw_probe, max_chars=200_000)
    assert extracted is not None and len(extracted) <= 200_000
    assert "Summarize current progress." in extracted

    built_probe = P.classifier_body(req, route="offload-classifier")
    extracted2 = DG.extract_decision_input(built_probe, max_chars=200_000)
    assert extracted2 is not None and len(extracted2) <= 200_000


def test_runtime_stage1_required_probe_size_guard_and_stage2_breaker(tmp_path: Path) -> None:
    now = [100.0]

    async def exercise() -> None:
        pool = pool_mod.PreparationPool(workers=2, queued=4)
        journal_path = tmp_path / "guards.jsonl"
        journal = Journal(journal_path)
        cfg = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload", human_guard=False)
        calls: list[str] = []

        async def run_keep_cls(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            calls.append(route)
            keep_v = _verdict(decision="keep", category="reasoning", recited=[])
            return _FakeResp(_reply(keep_v))

        # 1) require_stage1_for_stage2=True skips Stage-2 when Stage-1 is enabled and returns None.
        async def gate_none(_probe: Any, *, remaining: float = 5.0) -> None:
            return None

        h_req_s1 = RT.build_runner(
            cfg, pool=pool, record=journal, decision_gate=gate_none,
            policy_getter=lambda: {"enabled": True, "offload_gate": {"enabled": True}},
            require_stage1_for_stage2=True, apply=True,
        )
        req = _req()
        raw_len = len(E.encoded(req))
        assert await h_req_s1(req, {}, raw_len, run_keep_cls, passthrough_when_kept=True) is None
        assert calls == [], "Stage-2 must not run when Stage-1 returned None and require_stage1_for_stage2=True"

        # 2) When Stage-1 policy is explicitly disabled, Stage-2 runs normally even with require_stage1_for_stage2=True.
        h_s1_off = RT.build_runner(
            cfg, pool=pool, record=journal, decision_gate=gate_none,
            policy_getter=lambda: {"enabled": False, "offload_gate": {"enabled": True}},
            require_stage1_for_stage2=True, apply=True,
        )
        assert await h_s1_off(req, {}, raw_len, run_keep_cls, passthrough_when_kept=True) is None
        assert calls == ["offload-classifier"]
        calls.clear()

        # 3) max_stage2_probe_bytes skips oversized probes before calling upstream, and adopts Stage-1 fallback if eligible.
        async def gate_pass(_probe: Any, *, remaining: float = 5.0) -> dict[str, Any]:
            return {
                "verdict": "pass_to_stage2", "reason": "stage1_eligible_known_information",
                "summary": {"category": "known_information", "category_conf": 0.8, "safe_route": "offload",
                            "safe_route_conf": 0.70, "new_judgment": 0.10, "context_ambiguous": 0.10,
                            "parameters_fixed": 0.90},
            }

        h_size_guard = RT.build_runner(
            cfg, pool=pool, record=journal, decision_gate=gate_pass,
            policy_getter=lambda: {"enabled": True, "offload_gate": {"enabled": True, "stage2_fallback_enabled": False}},
            max_stage2_probe_bytes=10, apply=True,
        )
        assert await h_size_guard(req, {}, raw_len, run_keep_cls, passthrough_when_kept=True) is None
        assert calls == [], "Oversized probe must be skipped before upstream dispatch"

        # 4) Stage2Breaker opens after low ROI window and recovers after cool_off_s.
        breaker = RT.Stage2Breaker(window=3, min_hit_rate=0.2, max_consecutive_failures=5,
                                   cool_off_s=60.0, clock=lambda: now[0])
        h_roi = RT.build_runner(cfg, pool=pool, record=journal, stage2_breaker=breaker, apply=True)
        for _ in range(3):
            assert await h_roi(req, {}, raw_len, run_keep_cls, passthrough_when_kept=True) is None
        assert len(calls) == 3 and breaker.is_open() is True and breaker.view()["reason"] == "low_roi"
        # Fourth call skips Stage-2 while breaker is open.
        assert await h_roi(req, {}, raw_len, run_keep_cls, passthrough_when_kept=True) is None
        assert len(calls) == 3
        # Advancing clock past cool_off_s closes breaker again.
        now[0] += 61.0
        assert breaker.is_open() is False
        assert await h_roi(req, {}, raw_len, run_keep_cls, passthrough_when_kept=True) is None
        assert len(calls) == 4

        journal.flush(5.0)
        journal.close(3.0)
        pool.close()
        rows = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
        assert rows[0]["basis"] == "decision_gate:stage1_unavailable_skip_stage2"
        assert rows[2]["basis"] == "classifier_skipped:probe_too_large"
        assert rows[6]["basis"] == "classifier_skipped:stage2_breaker_open"

    asyncio.run(exercise())

