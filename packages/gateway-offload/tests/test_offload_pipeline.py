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

    edge = DG.evaluate_gate_answers(
        ans("known_information", 0.9, 0.05, 0.95, 0.05, "offload", 0.77996),
        direct_offload_enabled=True, price_per_input_token_usd=0,
    )
    assert edge["verdict"] == "pass_to_stage2" and edge["cost_usd"] == 0
    assert edge["summary"]["safe_route_conf"] == 0.78
    assert DG.evaluate_stage2_fallback(edge, enabled=True, min_route_conf=0.78)["verdict"] == "offload"
    assert DG.evaluate_stage2_fallback(edge, enabled=True, min_route_conf=0.78001) is None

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


@pytest.mark.parametrize(("model", "expected"), [(None, DG.MODEL_ID), (" ", DG.MODEL_ID), (" custom ", "custom")])
def test_decision_gate_pooled_payload_matches_unpooled(model: str | None, expected: str) -> None:
    class DecisionClient:
        async def exchange(self, policy, payload, *, interpret, **kwargs):
            payloads.append(payload)
            output = interpret({"usage": {"total_input_tokens": 50}, "answers": {
                "category": {"choice": "reasoning"}, "safe_route": {"choice": "keep"},
            }}, "bifrost")[1]
            return "accepted", output, "bifrost", [], "request", 0, 0

        def record_count(self, _key):
            pass

    payloads: list[dict[str, Any]] = []
    policy = {"model": model, "limits": {"price_per_input_token_usd": 0}}
    probe = P.classifier_body(_req(), route="offload-classifier")

    async def exercise() -> None:
        pool = pool_mod.PreparationPool()
        gate = DG.make_decision_gate(DecisionClient(), policy_getter=lambda: policy, record_usage=lambda *_a, **_kw: None)
        try:
            plain = await gate(probe)
            assert plain == await gate(probe, prep_pool=pool)
            assert plain is not None and plain["summary"]["model"] == expected and plain["cost_usd"] == 0
            assert payloads[0] == payloads[1] and payloads[0]["model"] == expected
            policy["limits"]["max_decision_chars"] = 0
            assert await gate(probe) is None and await gate(probe, prep_pool=pool) is None
            assert len(payloads) == 2
        finally:
            pool.close(wait=True)

    asyncio.run(exercise())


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
    assert status["rotations"] == 0 and status["max_file_bytes"] > 0


def test_journal_rotates_bounded_tail_and_shrinks_preexisting_oversized_file(tmp_path: Path, monkeypatch) -> None:
    import stat

    with pytest.raises(ValueError, match="invalid_journal_limits"):
        Journal(tmp_path / "bad.jsonl", max_file_bytes=0)
    with pytest.raises(ValueError, match="invalid_journal_limits"):
        Journal(tmp_path / "bad.jsonl", max_file_bytes=100, keep_bytes=101)

    # 1) Multi-batch writes crossing max_file_bytes rotate atomically with 0600 mode and keep newest complete UTF-8 lines.
    path = tmp_path / "bounded.jsonl"
    journal = Journal(path, capacity=64, max_row_bytes=16384, max_file_bytes=700, keep_bytes=360)
    for idx in range(25):
        assert journal.append({"seq": idx, "tag": f"中文-{idx:02d}", "pad": "x" * 24}) is True
        journal.flush(5.0)
    assert journal.close(3.0) is True
    assert path.stat().st_size <= 700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows and rows[-1]["seq"] == 24
    assert [r["seq"] for r in rows] == list(range(rows[0]["seq"], 25))
    assert journal.persistence_status()["rotations"] >= 1

    # 2) Preexisting oversized file with corrupt trailing partial line & bad UTF-8 line converges on first write.
    pre = tmp_path / "legacy.jsonl"
    with pre.open("wb") as fh:
        for idx in range(80):
            fh.write((json.dumps({"old": idx, "note": "日本語" + str(idx)}) + "\n").encode("utf-8"))
        fh.write(b"\xff\xfeinvalid-utf8\n")
        fh.write(b'{"truncated": "no-newline')
    assert pre.stat().st_size > 2000
    j2 = Journal(pre, capacity=16, max_row_bytes=16384, max_file_bytes=600, keep_bytes=350)
    assert j2.append({"fresh": True}) is True
    j2.flush(5.0)
    assert j2.close(3.0) is True
    assert pre.stat().st_size <= 600
    assert stat.S_IMODE(pre.stat().st_mode) == 0o600
    rows2 = [json.loads(line) for line in pre.read_text(encoding="utf-8").splitlines()]
    assert rows2[-1]["fresh"] is True
    assert all("old" in r or r.get("fresh") is True for r in rows2)
    assert rows2[-2]["old"] == 79
    assert j2.persistence_status()["rotations"] == 1

    # 3) Atomic replace failure preserves old file intact, does not raise on append(), and reports via flush()/status.
    fail_path = tmp_path / "fail.jsonl"
    original = (json.dumps({"keep": 1}) + "\n") * 20
    fail_path.write_text(original, encoding="utf-8")
    j3 = Journal(fail_path, capacity=8, max_row_bytes=16384, max_file_bytes=100, keep_bytes=60)
    import mpgateway_offload.offload_journal as oj
    real_replace = oj._atomic_replace
    monkeypatch.setattr(oj, "_atomic_replace", lambda p, d: (_ for _ in ()).throw(OSError("disk full")))
    assert j3.append({"new": 2}) is True
    with pytest.raises(RuntimeError):
        j3.flush(5.0)
    assert j3.close(3.0) is True
    assert fail_path.read_text(encoding="utf-8") == original
    st3 = j3.persistence_status()
    assert st3["failures"] == 1 and st3["last_error"] == "OSError" and st3["rotations"] == 0

    # 4) Single batch larger than max_file_bytes keeps newest complete rows fitting within keep_bytes.
    monkeypatch.setattr(oj, "_atomic_replace", real_replace)
    big_path = tmp_path / "bigbatch.jsonl"
    j4 = Journal(big_path, capacity=32, max_row_bytes=16384, max_file_bytes=220, keep_bytes=180)
    j4._write([{"seq": idx, "msg": "row-" + str(idx)} for idx in range(10)])
    assert big_path.stat().st_size <= 180
    rows4 = [json.loads(line) for line in big_path.read_text(encoding="utf-8").splitlines()]
    assert rows4 and rows4[-1]["seq"] == 9
    assert [r["seq"] for r in rows4] == list(range(rows4[0]["seq"], 10))
    assert j4.close(3.0) is True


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


def test_runtime_handoff_retrim_uses_candidate_limit_and_model_and_calibrates() -> None:
    async def exercise() -> None:
        def measure(payload: dict[str, Any]) -> int:
            return len(E.encoded(payload)) // 4

        heavier, lighter = "fakeprov/heavier", "fakeprov/lighter"
        counters = {heavier: lambda payload: measure(payload) * 2, lighter: measure}
        initial_limit = 2100
        cfg = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload", human_guard=False,
                       budget_tokens=initial_limit, measure=measure, measure_for_model=counters.get)
        req = _req()
        req["messages"][1:1] = [
            {"role": role, "content": "mid " + "x" * 1600}
            for role in ("assistant", "user", "assistant", "user")
        ]
        original = copy.deepcopy(req)
        rows: list[dict[str, Any]] = []
        callbacks = []

        async def gate(_probe, **_kwargs):
            return {"verdict": "offload", "reason": "direct_offload", "summary": {"category": "known_information"}}

        async def route(_name, payload, _headers, _dialect, **kwargs):
            assert kwargs["offload_handoff"], "must not fall back to the original route"
            retrim = kwargs["retrim"]
            callbacks.append(retrim)
            if len(callbacks) == 1:
                heavy, err, counted = await retrim(initial_limit, payload, heavier)
                assert heavy is not None and err is None and counted and heavy["messages"] != original["messages"]
                light, err, counted = await retrim(initial_limit, heavy, lighter)
                assert light is not None and err is None and counted and light["messages"] == original["messages"]
                assert (await retrim(initial_limit, light, heavier))[0] is heavy
                return _FakeResp({}, status_code=400, headers={
                    RT.ROUTE_ERROR_HEADER: "too_long", RT.TOO_LONG_LIMIT_HEADER: str(initial_limit),
                    RT.TOO_LONG_TOKENS_HEADER: str(measure(light) + 900), RT.TOO_LONG_MODEL_HEADER: lighter,
                })
            assert retrim is callbacks[0], "the calibrated retry must reset and reuse the callback"
            assert payload["messages"] != original["messages"]
            trimmed, err, counted = await retrim(None, payload, lighter)
            assert trimmed is payload and err is None and counted, "candidate without a limit must retain the calibrated cap"
            assert await retrim(None, payload) == (payload, None, True)
            return _FakeResp({"done": True})

        pool = pool_mod.PreparationPool()
        try:
            runner = RT.build_runner(cfg, pool=pool, record=rows, decision_gate=gate, apply=True)
            result = await runner(req, {}, len(E.encoded(req)), route)
            assert len(callbacks) == 2 and result.status_code == 200 and req == original
            assert rows[0]["handoff_elided"] > 0 and rows[0]["decision_gate"] == {"category": "known_information"}
        finally:
            pool.close(wait=True)

    asyncio.run(exercise())


def test_runtime_compaction_bypasses_offload() -> None:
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


@pytest.mark.parametrize(("quote", "target"), [
    ("148 tests green, 56 mutants killed", "offload"),
    ("180 tests green, 40 mutants killed", "reasoning"),
])
def test_runtime_requires_verified_recitation_for_handoff(quote: str, target: str) -> None:
    async def exercise() -> None:
        pool = pool_mod.PreparationPool(workers=1, queued=2)
        cfg = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload", human_guard=False)
        request = _req()
        verdict = _verdict(recited=[{"claim": quote, "ref": "/messages/0/content", "quote": quote}])
        routes: list[str] = []

        async def run_route(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            routes.append(route)
            if kw.get("internal_classifier"):
                return _FakeResp(_reply(verdict))
            assert payload == {**request, "model": target}
            return _FakeResp({"ok": True})

        handler = RT.build_runner(cfg, pool=pool, apply=True)
        try:
            await handler(request, {}, len(E.encoded(request)), run_route)
            assert routes == ["offload-classifier", target]
        finally:
            pool.close(wait=True)

    asyncio.run(exercise())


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


def test_wave2d_negative_controls_retrim_byte_fallback_and_offloop_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Row W latent bug fix: retrim_probe_for_budget with no measure/classifier_measure uses encoded() byte fallback.
    big = "x" * 2000
    req = _req("Report status.")
    req["messages"] = [
        {"role": "user", "content": "Lead spec: " + big},
        {"role": "assistant", "content": "Mid 1: " + big},
        {"role": "user", "content": "Mid 2: " + big},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "Report status."},
    ]
    cfg_no_measure = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload", human_guard=False)
    step = R.plan(req, config=cfg_no_measure)
    assert "probe" in step
    # Candidate limit generous enough after middle elision -> succeeds via encoded() fallback without NameError.
    probe_bytes = len(E.encoded(step["probe"]))
    fitted = R.retrim_probe_for_budget(req, cfg_no_measure, step, limit=probe_bytes // 3 + 50,
                                       base_probe=step["probe"], base_meta={"elided": []})
    assert fitted is not None
    # Insufficient candidate limit -> returns None (refused).
    assert R.retrim_probe_for_budget(req, cfg_no_measure, step, limit=10,
                                     base_probe=step["probe"], base_meta={"elided": []}) is None

    # 2) Row V: retrim_handoff rejects when eliding removes a cited message (without re-hashing).
    measure = lambda b: max(1, len(E.encoded(b)) // 4)
    cfg_m = R.Config(_decl(), classifier_route="offload-classifier", offload_route="offload",
                     measure=measure, human_guard=False)
    verdict_citing_mid = _verdict(
        evidence=["/messages/4/content", "/messages/1/content"],
        recited=[{"claim": "mid fact", "ref": "/messages/1/content", "quote": "Mid 1: " + "x" * 20}],
    )
    with pytest.raises(E.Invalid, match="offload_elided_cited_message"):
        R.retrim_handoff(req, cfg_m, budget_tokens=max(1, measure(req) - 300), verdict=verdict_citing_mid)

    # 3) Row J/S + Event-loop unblocking: Stage-1 extract runs on PreparationPool and respects busy / expiry.
    async def exercise_offloop() -> None:
        from mpcore.credentials import CredentialBroker, SecretRef
        from mpcore.http_guard import EgressPolicy
        from mpgateway_offload import decision_client as DC
        from mpgateway_offload.decisions import validate_decision_policy
        from starlette.requests import ClientDisconnect

        # 3a) Stage-1 gate preparation runs off the event loop in PreparationPool.
        pool = pool_mod.PreparationPool(workers=1, queued=0)
        extract_threads: list[int] = []
        main_tid = threading.get_ident()
        real_extract = DG.extract_decision_input

        def spy_extract(probe_body: Any, *, max_chars: int | None = None) -> str | None:
            extract_threads.append(threading.get_ident())
            return real_extract(probe_body, max_chars=max_chars)

        monkeypatch.setattr(DG, "extract_decision_input", spy_extract)

        class _GateClient:
            async def __aenter__(self) -> _GateClient:
                return self

            async def __aexit__(self, *exc: Any) -> bool:
                return False

            async def post(self, url: str, *, headers: Any, json: Any, timeout: Any) -> Any:
                import httpx
                return httpx.Response(200, json={
                    "usage": {"total_input_tokens": 50},
                    "answers": {
                        "category": {"choice": "reasoning", "confidence": 0.95},
                        "new_judgment": {"noul": 0.9},
                        "parameters_fixed": {"noul": 0.1},
                        "context_ambiguous": {"noul": 0.1},
                        "safe_route": {"choice": "keep", "confidence": 0.95},
                    },
                })

        broker = CredentialBroker(env={"AI_KEY": "k-ai"})
        dc = DC.DecisionTierClient(
            broker=broker, aistudio_key=SecretRef(name="AI_KEY", source="env", location="AI_KEY"),
            bifrost_vk=None, egress=EgressPolicy(allow_private=True),
            client_factory=lambda: _GateClient(), resolver=lambda _h: ["10.0.0.5"],
        )
        pol = validate_decision_policy({"aistudio": {"url": "http://ai.invalid/v1beta/decisions"},
                                        "bifrost": {"enabled": False}})
        usage_calls: list[Any] = []
        gate = DG.make_decision_gate(dc, policy_getter=lambda: pol,
                                     record_usage=lambda *a, **kw: usage_calls.append((a, kw)), pool=pool)
        probe = P.classifier_body(_req(), route="offload-classifier")
        res = await gate(probe, remaining=5.0)
        assert res is not None and res["verdict"] == "keep"
        assert extract_threads and extract_threads[-1] != main_tid, "Stage-1 extract must run off-loop"
        assert len(usage_calls) == 1, "Usage must be recorded exactly once"

        # 3b) Stage-1 gate returns None cleanly when pool is busy (zero effects / no crash).
        hold = threading.Event()
        entered = threading.Event()

        def blocker() -> None:
            entered.set()
            hold.wait(2.0)

        busy_task = asyncio.create_task(pool.run(blocker, deadline=time.monotonic() + 5.0))
        while not entered.is_set():
            await asyncio.sleep(0.005)
        try:
            assert await gate(probe, remaining=5.0) is None
            assert len(usage_calls) == 1
        finally:
            hold.set()
            await busy_task

        # 3c) Stage-2 probe byte-cap encoding runs on PreparationPool (pool busy -> preparation_pool_full, no upstream call).
        entered.clear()
        hold.clear()
        cls_called = False

        async def run_route(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            nonlocal cls_called
            if kw.get("internal_classifier"):
                cls_called = True
            return _FakeResp({"ok": True})

        # First prepare succeeds, then fill pool during decision_gate so Stage-2 size check hits WorkBusy.
        busy_holder: list[asyncio.Task[Any]] = []

        async def gate_that_fills_pool(_probe: Any, *, remaining: float = 5.0) -> dict[str, Any]:
            t = asyncio.create_task(pool.run(blocker, deadline=time.monotonic() + 5.0))
            busy_holder.append(t)
            while not entered.is_set():
                await asyncio.sleep(0.005)
            return {"verdict": "pass_to_stage2", "reason": "stage1_eligible_known_information", "summary": {}}

        rows: list[dict[str, Any]] = []
        handler = RT.build_runner(
            cfg_no_measure, pool=pool, record=rows, decision_gate=gate_that_fills_pool,
            max_stage2_probe_bytes=999_999, apply=True, hold_budget_s=5.0,
        )
        try:
            kept = await handler(_req(), {}, 100, run_route, passthrough_when_kept=True)
            assert kept is None and cls_called is False
            assert rows[-1]["basis"] == "classifier_unavailable" and rows[-1]["error"] == "preparation_pool_full"
        finally:
            hold.set()
            if busy_holder:
                await busy_holder[0]

        # 3d) Disconnect under load propagates ClientDisconnect immediately.
        async def slow_route(route: str, payload: dict[str, Any], headers: dict[str, str], dialect: str, **kw: Any) -> Any:
            await asyncio.sleep(5.0)
            return _FakeResp({"ok": True})

        disc_flag = [False]

        async def is_disc() -> bool:
            return disc_flag[0]

        h_disc = RT.build_runner(cfg_no_measure, pool=pool, apply=True, hold_budget_s=5.0)

        async def trigger_disc() -> None:
            await asyncio.sleep(0.05)
            disc_flag[0] = True

        trig = asyncio.create_task(trigger_disc())
        with pytest.raises(ClientDisconnect):
            await h_disc(_req(), {}, 100, slow_route, is_disconnected=is_disc)
        await trig
        pool.close(wait=True)

    asyncio.run(exercise_offloop())
