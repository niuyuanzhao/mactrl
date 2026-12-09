"""Conformance and negative-control tests for mpcore.attempts and mpcore.evidence."""

from __future__ import annotations

import asyncio
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import pytest

from mpcore.attempts import (
    AttemptCandidate,
    AttemptContext,
    AttemptDecision,
    AttemptExecutor,
    BreakerStatus,
    CooldownLedger,
    CooldownPolicy,
)
from mpcore.evidence import EvidenceResult, EvidenceStore


class FakeClock:
    """Deterministic monotonic clock for cooldown, deadline, and expiry tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@dataclass
class AdapterError(Exception):
    code: str
    retry_after: float | None = None
    cooldown_ttl: float | None = None
    record_cooldown: bool = False
    policy: CooldownPolicy | None = None


def _default_classifier(
    exc: Exception,
    _cand: AttemptCandidate,
    _ctx: AttemptContext,
) -> AttemptDecision:
    assert isinstance(exc, AdapterError)
    mapping = {
        "transient_retry": "retry_same",
        "rate_limited": "next_candidate",
        "upstream_down": "next_candidate",
        "degrade_fallback": "fallback",
        "bad_request": "terminal_error",
        "policy_refusal": "policy_refusal",
        "stream_cut": "next_candidate",
    }
    return AttemptDecision(
        disposition=mapping[exc.code],  # type: ignore[arg-type]
        reason=exc.code,
        retry_after=exc.retry_after,
        cooldown_ttl=exc.cooldown_ttl,
        record_cooldown=exc.record_cooldown,
        cooldown_policy=exc.policy,
    )


# ---------------------------------------------------------------------------
# Adapter 1 (Streaming LLM route) & Adapter 2 (Grounding / Readiness probe)
# Conformance suite proving identical SM17/SM18 invariants across both shapes
# ---------------------------------------------------------------------------


def _build_streaming_route_candidates(
    events: list[str],
    *,
    a_behavior: str,
    b_behavior: str = "ok",
    fallback_behavior: str | None = None,
    a_retries: int = 0,
    policy_a: CooldownPolicy | None = None,
) -> list[AttemptCandidate]:
    """Streaming LLM route adapter emitting chunks and calling ctx.commit() on first visible token."""

    async def run_stream(cand_id: str, behavior: str, ctx: AttemptContext) -> dict[str, Any]:
        events.append(f"stream:{cand_id}:try{ctx.attempt_no}")
        if behavior == "pre_commit_fail":
            raise AdapterError("rate_limited", cooldown_ttl=30.0, record_cooldown=True, policy=policy_a)
        if behavior == "post_commit_fail":
            events.append(f"stream:{cand_id}:chunk1")
            ctx.commit()
            raise AdapterError("stream_cut", cooldown_ttl=15.0, record_cooldown=True)
        if behavior == "policy_refusal":
            raise AdapterError("policy_refusal", cooldown_ttl=60.0, record_cooldown=True)
        if behavior == "retry_then_ok":
            if ctx.attempt_no == 1:
                raise AdapterError("transient_retry", retry_after=2.0)
            ctx.commit()
            return {"route": cand_id, "chunks": ["hello", "world"]}
        if behavior == "always_retry":
            raise AdapterError("transient_retry", retry_after=3.0)
        if behavior == "jump_fallback":
            raise AdapterError("degrade_fallback", cooldown_ttl=20.0, record_cooldown=True)
        ctx.commit()
        return {"route": cand_id, "chunks": ["ok"]}

    cands = [
        AttemptCandidate(
            id="route-a",
            scope="llm-channel",
            execute=lambda ctx: run_stream("route-a", a_behavior, ctx),
            max_retries=a_retries,
        ),
        AttemptCandidate(
            id="route-b",
            scope="llm-channel",
            execute=lambda ctx: run_stream("route-b", b_behavior, ctx),
        ),
    ]
    if fallback_behavior is not None:
        cands.append(
            AttemptCandidate(
                id="route-fallback",
                scope="llm-fallback",
                execute=lambda ctx: run_stream("route-fallback", fallback_behavior, ctx),
                is_fallback=True,
            )
        )
    return cands


def _build_grounding_probe_candidates(
    events: list[str],
    *,
    a_behavior: str,
    b_behavior: str = "ok",
    fallback_behavior: str | None = None,
    a_retries: int = 0,
    policy_a: CooldownPolicy | None = None,
) -> list[AttemptCandidate]:
    """Grounding/readiness probe adapter returning structured search/probe results."""

    async def run_probe(cand_id: str, behavior: str, ctx: AttemptContext) -> list[str]:
        events.append(f"probe:{cand_id}:try{ctx.attempt_no}")
        if behavior == "pre_commit_fail":
            raise AdapterError("upstream_down", cooldown_ttl=30.0, record_cooldown=True, policy=policy_a)
        if behavior == "post_commit_fail":
            events.append(f"probe:{cand_id}:emitted")
            ctx.commit()
            raise AdapterError("stream_cut", cooldown_ttl=15.0, record_cooldown=True)
        if behavior == "policy_refusal":
            raise AdapterError("policy_refusal", cooldown_ttl=60.0, record_cooldown=True)
        if behavior == "retry_then_ok":
            if ctx.attempt_no == 1:
                raise AdapterError("transient_retry", retry_after=2.0)
            return [f"{cand_id}:grounded"]
        if behavior == "always_retry":
            raise AdapterError("transient_retry", retry_after=3.0)
        if behavior == "jump_fallback":
            raise AdapterError("degrade_fallback", cooldown_ttl=20.0, record_cooldown=True)
        return [f"{cand_id}:grounded"]

    cands = [
        AttemptCandidate(
            id="probe-a",
            scope="grounding",
            execute=lambda ctx: run_probe("probe-a", a_behavior, ctx),
            max_retries=a_retries,
        ),
        AttemptCandidate(
            id="probe-b",
            scope="grounding",
            execute=lambda ctx: run_probe("probe-b", b_behavior, ctx),
        ),
    ]
    if fallback_behavior is not None:
        cands.append(
            AttemptCandidate(
                id="probe-lexical-fallback",
                scope="grounding-fallback",
                execute=lambda ctx: run_probe("probe-lexical-fallback", fallback_behavior, ctx),
                is_fallback=True,
            )
        )
    return cands


@pytest.mark.parametrize(
    ("adapter_name", "builder", "first_id", "second_id", "scope"),
    [
        ("streaming_route", _build_streaming_route_candidates, "route-a", "route-b", "llm-channel"),
        ("grounding_probe", _build_grounding_probe_candidates, "probe-a", "probe-b", "grounding"),
    ],
)
def test_conformance_cooldown_skip_and_pre_commit_failover(
    adapter_name: str,
    builder: Any,
    first_id: str,
    second_id: str,
    scope: str,
) -> None:
    async def run() -> None:
        clock = FakeClock(1000.0)
        ledger = CooldownLedger(clock=clock)
        executor = AttemptExecutor()

        # 1. Pre-commit failure on A poisons A's cooldown and advances cleanly to B.
        events1: list[str] = []
        cands1 = builder(events1, a_behavior="pre_commit_fail", b_behavior="ok")
        out1 = await executor.execute(
            cands1,
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out1.ok is True
        assert out1.winning_candidate == second_id
        assert [r.status for r in out1.records] == ["failed", "succeeded"]
        assert ledger.check(scope, first_id).allowed is False
        assert ledger.check(scope, second_id).allowed is True

        # 2. Subsequent call skips cooling A immediately without invoking A.
        events2: list[str] = []
        cands2 = builder(events2, a_behavior="ok", b_behavior="ok")
        out2 = await executor.execute(
            cands2,
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out2.ok is True
        assert out2.winning_candidate == second_id
        assert len(events2) == 1 and second_id in events2[0]
        assert [r.status for r in out2.records] == ["skipped_cooldown", "succeeded"]

        # 3. After cooldown expires, A becomes eligible again.
        clock.advance(30.0)
        assert ledger.check(scope, first_id).allowed is True
        events3: list[str] = []
        cands3 = builder(events3, a_behavior="ok", b_behavior="ok")
        out3 = await executor.execute(
            cands3,
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out3.ok is True
        assert out3.winning_candidate == first_id

    asyncio.run(run())


def test_cooldown_clear_absent_key_does_not_fence_unrelated_scope() -> None:
    clock = FakeClock()
    ledger = CooldownLedger(clock=clock)
    _, chan_gen = ledger.admit("channel", "chan-a")
    # Clearing an unrelated missing candidate key must NOT invalidate chan-a's in-flight generation.
    assert ledger.clear("candidate", "nonexistent") is False
    status = ledger.record_failure(
        "channel",
        "chan-a",
        reason="account_disabled",
        policy=CooldownPolicy(failure_ttl_seconds=60.0, latch_after_failures=1),
        generation=chan_gen,
    )
    assert status.allowed is False and status.latched is True
    assert ledger.check("channel", "chan-a").latched is True


@pytest.mark.parametrize(
    ("builder", "first_id", "second_id"),
    [
        (_build_streaming_route_candidates, "route-a", "route-b"),
        (_build_grounding_probe_candidates, "probe-a", "probe-b"),
    ],
)
def test_conformance_post_commit_error_never_retries_or_advances(
    builder: Any,
    first_id: str,
    second_id: str,
) -> None:
    async def run() -> None:
        clock = FakeClock(200.0)
        ledger = CooldownLedger(clock=clock)
        events: list[str] = []
        # Even with max_retries=3 and healthy candidate B + fallback, commit fences all further attempts.
        cands = builder(
            events,
            a_behavior="post_commit_fail",
            b_behavior="ok",
            fallback_behavior="ok",
            a_retries=3,
        )
        out = await AttemptExecutor().execute(
            cands,
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out.ok is False
        assert out.committed is True
        assert out.winning_candidate is None
        assert out.terminal_reason == "stream_cut"
        assert len(out.records) == 1
        assert out.records[0].candidate_id == first_id
        assert out.records[0].status == "aborted_after_commit"
        assert out.records[0].committed is True
        assert all(second_id not in ev for ev in events)
        assert all("fallback" not in ev for ev in events)
        assert all("try2" not in ev for ev in events)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("builder", "first_id", "second_id", "scope"),
    [
        (_build_streaming_route_candidates, "route-a", "route-b", "llm-channel"),
        (_build_grounding_probe_candidates, "probe-a", "probe-b", "grounding"),
    ],
)
def test_conformance_policy_refusal_stops_without_failover_or_cooldown_poisoning(
    builder: Any,
    first_id: str,
    second_id: str,
    scope: str,
) -> None:
    async def run() -> None:
        clock = FakeClock(300.0)
        ledger = CooldownLedger(clock=clock)
        events: list[str] = []
        cands = builder(
            events,
            a_behavior="policy_refusal",
            b_behavior="ok",
            fallback_behavior="ok",
            a_retries=2,
        )
        out = await AttemptExecutor().execute(
            cands,
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out.ok is False
        assert out.committed is False
        assert out.terminal_reason == "policy_refusal"
        assert len(out.records) == 1
        assert out.records[0].candidate_id == first_id
        assert out.records[0].status == "failed"
        assert all(second_id not in ev for ev in events)
        assert all("fallback" not in ev for ev in events)
        # Critical SM18 invariant: policy_refusal MUST NOT poison provider cooldown even if decision set record_cooldown=True.
        assert ledger.check(scope, first_id) == BreakerStatus(
            allowed=True,
            retry_at=None,
            reason=None,
            latched=False,
        )

    asyncio.run(run())


def test_executor_fallback_jump_and_non_sliding_deadline() -> None:
    async def run() -> None:
        clock = FakeClock(500.0)
        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)
            clock.advance(seconds)

        # Fallback jump skips remaining primary candidate B and goes straight to fallback.
        events: list[str] = []
        cands = _build_grounding_probe_candidates(
            events,
            a_behavior="jump_fallback",
            b_behavior="ok",
            fallback_behavior="ok",
        )
        out_fb = await AttemptExecutor().execute(
            cands,
            classify_error=_default_classifier,
            sleep_fn=fake_sleep,
            clock=clock,
        )
        assert out_fb.ok is True
        assert out_fb.winning_candidate == "probe-lexical-fallback"
        assert all("probe-b" not in ev for ev in events)

        # Retry succeeds within non-sliding deadline.
        events_ok: list[str] = []
        cands_ok = _build_streaming_route_candidates(
            events_ok,
            a_behavior="retry_then_ok",
            a_retries=2,
        )
        out_ok = await AttemptExecutor().execute(
            cands_ok,
            classify_error=_default_classifier,
            deadline_seconds=5.0,
            sleep_fn=fake_sleep,
            clock=clock,
        )
        assert out_ok.ok is True
        assert out_ok.winning_candidate == "route-a"
        assert slept == [2.0]

        # Non-sliding deadline refuses sleep that would cross the absolute deadline.
        slept.clear()
        events_dl: list[str] = []
        cands_dl = [
            AttemptCandidate(
                id="slow-probe",
                scope="readiness",
                execute=_make_always_retry(events_dl, clock, work_seconds=1.0, retry_after=3.0),
                max_retries=5,
            )
        ]
        out_dl = await AttemptExecutor().execute(
            cands_dl,
            classify_error=_default_classifier,
            deadline_seconds=5.5,
            sleep_fn=fake_sleep,
            clock=clock,
        )
        assert out_dl.ok is False
        assert out_dl.terminal_reason == "deadline_exceeded"
        # First attempt costs 1.0s (rem 4.5s) -> sleeps 3.0s (rem 1.5s) -> second attempt costs 1.0s (rem 0.5s)
        # Next retry_after 3.0s >= remaining 0.5s -> stops immediately without sleeping past deadline!
        assert slept == [3.0]
        assert len(events_dl) == 2

    asyncio.run(run())


def _make_always_retry(
    events: list[str],
    clock: FakeClock,
    *,
    work_seconds: float,
    retry_after: float,
) -> Any:
    async def run(ctx: AttemptContext) -> str:
        events.append(f"try{ctx.attempt_no}:rem={ctx.remaining_seconds():.1f}")
        clock.advance(work_seconds)
        raise AdapterError("transient_retry", retry_after=retry_after)

    return run


# ---------------------------------------------------------------------------
# CooldownLedger (SM18) invariants: latching, clear, stale generation, scoping
# ---------------------------------------------------------------------------


def test_cooldown_ledger_latched_breaker_and_stale_generation_fence() -> None:
    clock = FakeClock(100.0)
    ledger = CooldownLedger(clock=clock)
    policy = CooldownPolicy(failure_ttl_seconds=10.0, latch_after_failures=2, max_ttl_seconds=60.0)

    gen0 = ledger.generation_of("channel", "chan-alpha")
    assert gen0 == 0

    s1 = ledger.record_failure("channel", "chan-alpha", reason="quota_429", policy=policy, generation=gen0)
    assert s1.allowed is False
    assert s1.latched is False
    assert s1.retry_at == 110.0

    # Unrelated scope/key stays completely unaffected.
    assert ledger.check("channel", "chan-beta").allowed is True
    assert ledger.check("other-scope", "chan-alpha").allowed is True

    # Second failure latches the breaker.
    s2 = ledger.record_failure("channel", "chan-alpha", reason="quota_429", policy=policy, generation=gen0)
    assert s2.allowed is False
    assert s2.latched is True

    # Advancing time past retry_at does NOT release a latched breaker.
    clock.advance(500.0)
    assert ledger.check("channel", "chan-alpha").allowed is False
    assert ledger.check("channel", "chan-alpha").latched is True

    # Critical SM18 invariant: record_success NEVER silently clears an operator-latched breaker!
    ledger.record_success("channel", "chan-alpha", generation=gen0)
    still_latched = ledger.check("channel", "chan-alpha")
    assert still_latched.allowed is False
    assert still_latched.latched is True

    # Explicit operator clear releases the latch and bumps generation.
    assert ledger.clear("channel", "chan-alpha") is True
    assert ledger.clear("channel", "chan-alpha") is False  # already clear, still bumps generation
    gen_after_clear = ledger.generation_of("channel", "chan-alpha")
    assert gen_after_clear > gen0
    assert ledger.check("channel", "chan-alpha").allowed is True

    # Stale in-flight failure from gen0 after clear MUST NOT re-poison the ledger.
    stale_status = ledger.record_failure(
        "channel",
        "chan-alpha",
        reason="late_error",
        ttl_seconds=30.0,
        policy=policy,
        generation=gen0,
    )
    assert stale_status.allowed is True
    assert ledger.check("channel", "chan-alpha").allowed is True

    # Current-generation failure takes effect normally.
    fresh_status = ledger.record_failure(
        "channel",
        "chan-alpha",
        reason="new_error",
        retry_at=clock.now + 25.0,
        policy=policy,
        generation=gen_after_clear,
    )
    assert fresh_status.allowed is False
    assert fresh_status.retry_at == clock.now + 25.0
    # Monotonic max deadline: shorter subsequent TTL does not shorten existing retry_at.
    kept = ledger.record_failure(
        "channel",
        "chan-alpha",
        reason="shorter_err",
        ttl_seconds=5.0,
        generation=gen_after_clear,
    )
    assert kept.retry_at == clock.now + 25.0

    snap_channel = ledger.snapshot("channel")
    assert "chan-alpha" in snap_channel
    assert snap_channel["chan-alpha"]["generation"] == gen_after_clear
    assert "channel" in ledger.snapshot()


def test_cooldown_ledger_non_latched_success_resets_failures_and_validation() -> None:
    clock = FakeClock(50.0)
    ledger = CooldownLedger(clock=clock)
    policy = CooldownPolicy(failure_ttl_seconds=10.0, latch_after_failures=3, max_ttl_seconds=20.0)

    ledger.record_failure("route", "a", reason="err1", policy=policy)
    ledger.record_failure("route", "a", reason="err2", policy=policy)
    assert ledger.snapshot("route")["a"]["failures"] == 2

    # Non-latched entry IS reset by record_success so the next failure starts back at count 1.
    ledger.record_success("route", "a")
    assert ledger.check("route", "a").allowed is True
    assert ledger.snapshot("route")["a"]["failures"] == 0

    s_cap = ledger.record_failure("route", "a", reason="huge", ttl_seconds=999.0, policy=policy)
    assert s_cap.retry_at == 70.0  # capped to max_ttl_seconds=20.0

    # Pure observe() clamps against ledger HWM without advancing ledger HWM on its own.
    obs_before, t_before = ledger.observe("route", "a", now=40.0)
    assert obs_before.allowed is False and t_before == 50.0
    obs_future, t_future = ledger.observe("route", "a", now=100.0)
    assert obs_future.allowed is True and t_future == 100.0
    # Ledger HWM stayed at 50.0 because observe() is strictly read-only.
    obs_still_50, t_still_50 = ledger.observe("route", "a", now=60.0)
    assert obs_still_50.allowed is False and t_still_50 == 60.0

    with pytest.raises(ValueError):
        ledger.record_failure("route", "a", reason="missing_ttl")
    with pytest.raises(ValueError):
        ledger.record_failure("route", "a", reason="future_gen", ttl_seconds=5.0, generation=99)
    with pytest.raises(ValueError):
        CooldownPolicy(failure_ttl_seconds=-1.0)
    with pytest.raises(ValueError):
        CooldownPolicy(failure_ttl_seconds=1.0, latch_after_failures=0)
    with pytest.raises(ValueError):
        CooldownPolicy(failure_ttl_seconds=1.0, latch_after_failures=True)  # type: ignore[arg-type]


def test_executor_validation_and_all_cooling() -> None:
    async def run() -> None:
        clock = FakeClock(10.0)
        ledger = CooldownLedger(clock=clock)
        ledger.record_failure("s", "only", reason="cooling", ttl_seconds=30.0)

        async def never_called(_ctx: AttemptContext) -> str:
            raise AssertionError("cooling candidate must not execute")

        out = await AttemptExecutor().execute(
            [AttemptCandidate(id="only", scope="s", execute=never_called)],
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out.ok is False
        assert out.terminal_reason == "all_candidates_cooling"
        assert len(out.records) == 1 and out.records[0].status == "skipped_cooldown"

        empty = await AttemptExecutor().execute([], classify_error=_default_classifier)
        assert empty.ok is False and empty.terminal_reason == "no_candidates"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# EvidenceStore (SM16): strict partitions, match vs atomic claim, expiry, cap
# ---------------------------------------------------------------------------


def test_evidence_store_strict_provider_partitions_and_immutability() -> None:
    clock = FakeClock(1000.0)
    store = EvidenceStore(clock=clock)

    sig_payload = {"signature": "sig-1", "blocks": ["thought-a"]}
    assert store.record("claude-native", "turn-42", sig_payload, ttl_seconds=60.0) is True
    # Duplicate active record in same partition fails closed (returns False, preserves original).
    assert store.record("claude-native", "turn-42", {"signature": "tampered"}, ttl_seconds=60.0) is False

    # Mutating caller input after record MUST NOT mutate stored witness.
    sig_payload["blocks"].append("mutated-after-record")

    # Separate partitions NEVER pool or cross-match even for identical keys!
    assert store.match("aistudio", "turn-42", sig_payload).status == "missing"
    assert store.match("vertex", "turn-42", sig_payload).status == "missing"
    assert store.claim("aistudio", "turn-42", sig_payload).status == "missing"

    # Different partition can record the same key independently with its own witness.
    assert store.record("vertex", "turn-42", {"signature": "vertex-sig"}, ttl_seconds=60.0) is True

    # Non-consuming match verifies repeatedly without consuming, and returns isolated copies.
    m1 = store.match("claude-native", "turn-42", expected={"signature": "sig-1", "blocks": ["thought-a"]})
    assert m1 == EvidenceResult(
        status="verified",
        partition="claude-native",
        key="turn-42",
        witness={"signature": "sig-1", "blocks": ["thought-a"]},
    )
    m1.witness["blocks"].append("mutated-returned-copy")

    m2 = store.match("claude-native", "turn-42", {"signature": "sig-1", "blocks": ["thought-a"]})
    assert m2.status == "verified"
    assert m2.witness == {"signature": "sig-1", "blocks": ["thought-a"]}

    # Mismatch returns status="mismatch" without leaking stored witness or consuming it.
    bad = store.match("claude-native", "turn-42", expected={"signature": "wrong"})
    assert bad.status == "mismatch"
    assert bad.witness is None
    assert store.match("claude-native", "turn-42", {"signature": "sig-1", "blocks": ["thought-a"]}).status == "verified"


def test_evidence_store_clamps_clock_rollback_and_honors_evict_active_false() -> None:
    now_box = [100.0]
    store = EvidenceStore(clock=lambda: now_box[0], max_entries_per_partition=1)
    assert store.record("drafts", "d1", "w1", ttl_seconds=5.0, evict_active=False) is True
    # Full of active entries with evict_active=False must reject without silently evicting d1.
    assert store.record("drafts", "d2", "w2", ttl_seconds=5.0, evict_active=False) is False
    assert store.match("drafts", "d1", "w1").status == "verified"

    # Once expiry is observed at t=105, rolling the clock back to 104 must NOT revive d1.
    now_box[0] = 105.0
    assert store.match("drafts", "d1", "w1").status == "expired"
    now_box[0] = 104.0
    assert store.claim("drafts", "d1", "w1").status == "expired"
    # Expired d1 can now be evicted to admit d2.
    assert store.record("drafts", "d2", "w2", ttl_seconds=5.0, evict_active=False) is True


def test_evidence_store_single_use_claim_and_concurrency_race() -> None:
    clock = FakeClock(500.0)
    store = EvidenceStore(clock=clock)

    assert store.record("handoff-ticket", "tk-1", {"turn": 7, "concept": "CAS"}, ttl_seconds=30.0) is True

    # Wrong expected witness on claim returns mismatch and MUST NOT consume the ticket.
    wrong = store.claim("handoff-ticket", "tk-1", expected={"turn": 7, "concept": "WRONG"})
    assert wrong.status == "mismatch"
    assert wrong.witness is None

    # Concurrent threads racing claim() MUST produce EXACTLY 1 "claimed" and N-1 "used".
    workers = 16
    barrier = threading.Barrier(workers)

    def match_at_barrier(stored: dict[str, Any], expected: str) -> bool:
        barrier.wait(timeout=3)
        return stored["concept"] == expected

    def racer() -> str:
        res = store.claim(
            "handoff-ticket",
            "tk-1",
            expected="CAS",
            matcher=match_at_barrier,
        )
        return res.status

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(lambda _: racer(), range(workers)))

    assert outcomes.count("claimed") == 1
    assert outcomes.count("used") == workers - 1

    # Subsequent match() or claim() observes "used", and re-recording an active consumed key is refused.
    assert store.match("handoff-ticket", "tk-1", None).status == "used"
    assert store.claim("handoff-ticket", "tk-1", None).status == "used"
    assert store.record("handoff-ticket", "tk-1", {"turn": 8}) is False


def test_evidence_store_expiry_pruning_and_bounded_retention() -> None:
    clock = FakeClock(10.0)
    store = EvidenceStore(clock=clock, max_entries_per_partition=2)

    assert store.record("voice-commit", "k1", "w1", ttl_seconds=100.0) is True
    assert store.record("voice-commit", "k2", "w2", ttl_seconds=1.0) is True
    assert store.snapshot_counts() == {"voice-commit": 2}

    # The newer key expires first, so evicting by insertion order alone would lose k1.
    clock.advance(2.0)
    assert store.match("voice-commit", "k2", "w2").status == "expired"
    assert store.claim("voice-commit", "k2", "w2").status == "expired"
    assert store.record("voice-commit", "k3", "w3", ttl_seconds=50.0) is True
    assert store.match("voice-commit", "k2", "w2").status == "missing"
    assert store.match("voice-commit", "k1", "w1").status == "verified"
    assert store.match("voice-commit", "k3", "w3").status == "verified"

    # With nothing expired, evict the oldest active entry.
    assert store.record("voice-commit", "k4", "w4", ttl_seconds=50.0) is True
    assert store.match("voice-commit", "k1", "w1").status == "missing"
    assert store.match("voice-commit", "k3", "w3").status == "verified"
    assert store.match("voice-commit", "k4", "w4").status == "verified"

    # Pruning removes expired entries and drops empty partitions cleanly.
    clock.advance(60.0)
    assert store.prune_partition("voice-commit") == 2
    assert store.prune_partition("voice-commit") == 0
    assert store.snapshot_counts() == {}

    # Input validation negative controls.
    with pytest.raises(ValueError):
        EvidenceStore(max_entries_per_partition=0)
    with pytest.raises(ValueError):
        EvidenceStore(max_entries_per_partition=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.record("", "k", "w")
    with pytest.raises(ValueError):
        store.record("p", "k", "w", ttl_seconds=-1.0)


def test_evidence_store_rerecord_after_expiry_and_matcher_isolation() -> None:
    clock = FakeClock(10.0)
    store = EvidenceStore(clock=clock)

    assert store.record("fallback-marker", "m1", {"text": "v1"}, ttl_seconds=5.0) is True
    clock.advance(5.0)
    assert store.match("fallback-marker", "m1", {"text": "v1"}).status == "expired"
    # Once expired, the same key may be recorded cleanly again.
    assert store.record("fallback-marker", "m1", {"text": "v2"}, ttl_seconds=10.0) is True

    def mutating_matcher(stored: dict[str, str], exp: str) -> bool:
        ok = stored["text"] == exp
        stored["text"] = "corrupted-by-matcher"
        return ok

    res = store.match("fallback-marker", "m1", expected="v2", matcher=mutating_matcher)
    assert res.status == "verified"
    assert res.witness == {"text": "v2"}
    assert store.match("fallback-marker", "m1", {"text": "v2"}).witness == {"text": "v2"}


def test_executor_terminal_error_and_retry_stops_if_cooldown_tripped() -> None:
    async def run() -> None:
        clock = FakeClock(100.0)
        ledger = CooldownLedger(clock=clock)
        seen: list[str] = []

        async def bad_req(ctx: AttemptContext) -> str:
            seen.append(f"a:{ctx.attempt_no}")
            raise AdapterError("bad_request")

        async def backup(ctx: AttemptContext) -> str:
            seen.append(f"b:{ctx.attempt_no}")
            return "ok"

        out = await AttemptExecutor().execute(
            [
                AttemptCandidate(id="a", scope="s", execute=bad_req, max_retries=2),
                AttemptCandidate(id="b", scope="s", execute=backup),
            ],
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out.ok is False
        assert out.terminal_reason == "bad_request"
        assert seen == ["a:1"]

        # If retry_same decision also cools the candidate, executor stops retrying that candidate and advances to b.
        seen.clear()

        async def cooling_retry(ctx: AttemptContext) -> str:
            seen.append(f"a:{ctx.attempt_no}")
            raise AdapterError("transient_retry", retry_after=1.0, cooldown_ttl=10.0, record_cooldown=True)

        out2 = await AttemptExecutor().execute(
            [
                AttemptCandidate(id="a", scope="s", execute=cooling_retry, max_retries=3),
                AttemptCandidate(id="b", scope="s", execute=backup),
            ],
            classify_error=_default_classifier,
            ledger=ledger,
            clock=clock,
        )
        assert out2.ok is True
        assert out2.winning_candidate == "b"
        assert seen == ["a:1", "b:1"]

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["match", "claim"])
def test_evidence_store_requires_explicit_witness_and_strict_matcher(operation: str) -> None:
    store = EvidenceStore()
    verify = getattr(store, operation)

    async def async_matcher(_stored: Any, _expected: Any) -> bool:
        return True

    returned = async_matcher(None, None)
    try:
        assert store.record("p", "k", None)
        with pytest.raises(TypeError):
            verify("p", "k")
        for invalid in (lambda *_: "false", async_matcher, lambda *_: returned):
            with pytest.raises(TypeError):
                verify("p", "k", None, matcher=invalid)
            assert store.match("p", "k", None).status == "verified"
        assert inspect.getcoroutinestate(returned) == inspect.CORO_CLOSED
        assert verify("p", "k", None).status == ("claimed" if operation == "claim" else "verified")
    finally:
        returned.close()


def test_evidence_store_matcher_reenters_without_blocking_other_partitions() -> None:
    store = EvidenceStore()
    assert store.record("p", "k", "w")
    entered = threading.Event()
    release = threading.Event()
    results: list[EvidenceResult] = []
    other_result: list[bool] = []

    def matcher(stored: str, expected: str) -> bool:
        assert store.snapshot_counts() == {"p": 1}
        entered.set()
        assert release.wait(timeout=3)
        return stored == expected

    claim = threading.Thread(target=lambda: results.append(store.claim("p", "k", "w", matcher=matcher)), daemon=True)
    other = threading.Thread(target=lambda: other_result.append(store.record("q", "k", "w")), daemon=True)
    claim.start()
    try:
        assert entered.wait(timeout=3), "matcher could not re-enter snapshot_counts"
        other.start()
        other.join(timeout=3)
        assert other_result == [True], "matcher blocked another partition"
    finally:
        release.set()
        claim.join(timeout=3)
    assert [result.status for result in results] == ["claimed"]


def test_evidence_store_claim_rechecks_expiry_after_matcher() -> None:
    clock = FakeClock()
    store = EvidenceStore(clock=clock)
    assert store.record("p", "k", "old", ttl_seconds=1.0)

    def expire(stored: str, expected: str) -> bool:
        clock.advance(1.0)
        return stored == expected

    assert store.claim("p", "k", "old", matcher=expire).status == "expired"
    assert store.match("p", "k", "old").status == "expired"  # not used


def test_evidence_store_claim_cannot_consume_a_replacement() -> None:
    clock = FakeClock()
    store = EvidenceStore(clock=clock)
    assert store.record("p", "k", "old", ttl_seconds=1.0)
    entered = threading.Event()
    release = threading.Event()

    def matcher(stored: str, expected: str) -> bool:
        entered.set()
        assert release.wait(timeout=3)
        return stored == expected

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(store.claim, "p", "k", "old", matcher=matcher)
        try:
            assert entered.wait(timeout=3)
            clock.advance(1.0)
            assert store.record("p", "k", "new")
        finally:
            release.set()
        assert pending.result(timeout=3).status == "missing"
    assert store.claim("p", "k", "new").status == "claimed"


def test_evidence_store_keeps_unexpired_tombstones_under_pressure() -> None:
    clock = FakeClock()
    store = EvidenceStore(clock=clock, max_entries_per_partition=2, max_partitions=1)
    assert store.record("p", "used", "w", ttl_seconds=5.0)
    assert store.claim("p", "used", "w").status == "claimed"
    assert store.record("p", "old-active", "w")
    assert store.record("p", "new-active", "w", ttl_seconds=6.0)
    assert store.match("p", "old-active", "w").status == "missing"
    assert store.match("p", "used", "w").status == "used"
    assert not store.record("p", "used", "replacement")
    assert store.claim("p", "new-active", "w").status == "claimed"
    assert not store.record("p", "overflow", "w")
    with pytest.raises(RuntimeError, match="partition capacity"):
        store.record("q", "k", "w")

    clock.advance(5.0)
    assert store.claim("p", "used", "w").status == "used"  # precedence while retained
    assert store.record("p", "used", "replacement", ttl_seconds=1.0)
    assert store.claim("p", "used", "replacement").status == "claimed"
    clock.advance(1.0)
    assert store.prune_partition("p") == 2
    assert store.record("q", "k", "w")


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -float("inf"), True])
def test_stores_reject_invalid_clock_readings_without_writes(invalid: float) -> None:
    clock = FakeClock()
    ledger = CooldownLedger(clock=clock)
    store = EvidenceStore(clock=clock)
    assert store.record("p", "k", None)
    ledger.record_failure("s", "a", reason="error", ttl_seconds=10.0)
    clock.now = invalid
    for operation in (
        lambda: store.record("p", "new", None),
        lambda: store.claim("p", "k", None),
        lambda: ledger.record_failure("s", "b", reason="error", ttl_seconds=10.0),
        lambda: ledger.record_success("s", "a"),
    ):
        with pytest.raises(ValueError, match=r"clock\(\)"):
            operation()
    clock.now = 100.0
    assert store.snapshot_counts() == {"p": 1}
    assert store.claim("p", "k", None).status == "claimed"
    assert list(ledger.snapshot("s")) == ["a"]
    assert not ledger.check("s", "a").allowed


def test_ledger_absolute_retry_cap_is_stable_and_clock_rollback_does_not_reopen() -> None:
    clock = FakeClock()
    ledger = CooldownLedger(clock=clock)
    policy = CooldownPolicy(failure_ttl_seconds=5.0, max_ttl_seconds=10.0)

    def report(raw: float) -> BreakerStatus:
        return ledger.record_failure("s", "a", reason="error", retry_at=raw, policy=policy)

    assert report(200.0).retry_at == 110.0
    clock.advance(3.0)
    assert report(200.0).retry_at == 110.0
    assert report(201.0).retry_at == 113.0
    clock.advance(11.0)
    assert report(200.0).allowed  # still cannot slide after an intervening distinct retry_at
    clock.now = 100.0
    assert ledger.check("s", "a").allowed  # already expired at the observed high-water reading
    for invalid in (-1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="retry_at"):
            report(invalid)


def test_ledger_capacity_prunes_expired_state_without_reusing_generation() -> None:
    clock = FakeClock()
    ledger = CooldownLedger(clock=clock, max_entries=2)
    latch = CooldownPolicy(failure_ttl_seconds=1.0, latch_after_failures=1)
    allowed, old_gen = ledger.admit("s", "old")
    assert allowed.allowed
    ledger.record_failure("s", "old", reason="error", ttl_seconds=1.0, generation=old_gen)
    ledger.record_failure("s", "latched", reason="stop", policy=latch)
    with pytest.raises(RuntimeError, match="capacity"):
        ledger.record_failure("s", "new", reason="error", ttl_seconds=1.0)
    clock.advance(2.0)
    ledger.record_failure("s", "new", reason="error", ttl_seconds=1.0)
    assert set(ledger.snapshot("s")) == {"latched", "new"}
    assert ledger.check("s", "latched").latched
    assert ledger.admit("s", "old")[1] > old_gen
    assert ledger.record_failure("s", "old", reason="late", ttl_seconds=30.0, generation=old_gen).allowed
    assert set(ledger.snapshot("s")) == {"latched", "new"}


@pytest.mark.parametrize("stage", ["candidate", "sleep", "committed_candidate"])
def test_executor_deadline_cancels_in_flight_work(stage: str) -> None:
    async def run() -> None:
        interrupted: list[str] = []
        classifications: list[str] = []

        async def block(label: str) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                interrupted.append(label)
                raise

        async def candidate(ctx: AttemptContext) -> None:
            if stage == "sleep":
                raise AdapterError("transient_retry", retry_after=0.001)
            if stage == "committed_candidate":
                ctx.commit()
            await block(stage)

        def classify(exc: Exception, cand: AttemptCandidate, ctx: AttemptContext) -> AttemptDecision:
            classifications.append(type(exc).__name__)
            return _default_classifier(exc, cand, ctx)

        async def slow_sleep(_delay: float) -> None:
            await block("sleep")

        out = await asyncio.wait_for(
            AttemptExecutor().execute(
                [AttemptCandidate("a", "s", candidate, max_retries=1)],
                classify_error=classify,
                deadline_seconds=0.05,
                sleep_fn=slow_sleep,
            ),
            timeout=2.0,
        )
        assert interrupted == [stage]
        assert classifications == (["AdapterError"] if stage == "sleep" else [])
        assert not out.ok and out.terminal_reason == "deadline_exceeded"
        assert out.committed is (stage == "committed_candidate")
        assert out.records[-1].status == ("aborted_after_commit" if out.committed else "failed")

    asyncio.run(run())


@pytest.mark.parametrize("commit", [False, True])
def test_executor_rechecks_deadline_on_return(commit: bool) -> None:
    async def run() -> None:
        clock = FakeClock()

        async def late(ctx: AttemptContext) -> str:
            if commit:
                ctx.commit()
            clock.advance(2.0)
            return "late"

        out = await AttemptExecutor().execute(
            [AttemptCandidate("a", "s", late)], classify_error=_default_classifier, deadline_seconds=1.0, clock=clock
        )
        assert out.ok is commit
        assert out.committed is commit
        assert out.terminal_reason == (None if commit else "deadline_exceeded")

    asyncio.run(run())


def test_executor_readmits_after_backoff_and_uses_new_generation() -> None:
    async def run() -> None:
        ledger = CooldownLedger()
        attempts: list[tuple[str, int]] = []
        writes: list[tuple[str, int | None]] = []
        original_success = ledger.record_success

        def track_success(scope: str, key: str, *, generation: int | None = None) -> None:
            writes.append((key, generation))
            original_success(scope, key, generation=generation)

        ledger.record_success = track_success  # type: ignore[method-assign]

        async def primary(ctx: AttemptContext) -> str:
            attempts.append(("a", ctx.attempt_no))
            raise AdapterError("transient_retry", retry_after=0.5)

        async def backup(ctx: AttemptContext) -> str:
            attempts.append(("b", ctx.attempt_no))
            return "backup"

        gate = asyncio.Event()
        latched = asyncio.Event()

        async def backoff(_delay: float) -> None:
            gate.set()
            await latched.wait()

        async def latch_during_backoff() -> None:
            await gate.wait()
            ledger.record_failure("s", "a", reason="latched-during-backoff", policy=CooldownPolicy(
                failure_ttl_seconds=1.0, latch_after_failures=1
            ))
            ledger.clear("s", "b")
            latched.set()

        executor = AttemptExecutor()
        out, _ = await asyncio.wait_for(asyncio.gather(
            executor.execute(
                [AttemptCandidate("a", "s", primary, max_retries=1), AttemptCandidate("b", "s", backup)],
                classify_error=_default_classifier, ledger=ledger, sleep_fn=backoff,
            ),
            latch_during_backoff(),
        ), timeout=3.0)
        assert out.winning_candidate == "b"
        assert attempts == [("a", 1), ("b", 1)]
        assert [r.status for r in out.records] == ["failed", "skipped_cooldown", "succeeded"]
        assert writes == [("b", ledger.generation_of("s", "b"))]
        assert writes[0][1] != 0

    asyncio.run(run())


@pytest.mark.parametrize("broken", ["classifier", "cooldown"])
def test_executor_preserves_post_commit_failure_when_bookkeeping_raises(broken: str) -> None:
    async def run() -> None:
        async def committed_error(ctx: AttemptContext) -> None:
            ctx.commit()
            raise RuntimeError("candidate failure")

        async def must_not_run(_ctx: AttemptContext) -> None:
            pytest.fail("committed failure must not dispatch another candidate")

        def classify(_exc: Exception, _cand: AttemptCandidate, _ctx: AttemptContext) -> AttemptDecision:
            if broken == "classifier":
                raise RuntimeError("classifier failure")
            return AttemptDecision(disposition="retry_same", reason="cut", record_cooldown=True)

        ledger = CooldownLedger()
        out = await AttemptExecutor().execute(
            [AttemptCandidate("a", "s", committed_error, max_retries=1), AttemptCandidate("b", "s", must_not_run)],
            classify_error=classify, ledger=ledger,
        )
        assert not out.ok and out.committed
        assert out.terminal_reason == ("aborted_after_commit" if broken == "classifier" else "cut")
        assert [r.status for r in out.records] == ["aborted_after_commit"]
        assert ledger.snapshot() == {}

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["candidate", "sleep"])
def test_executor_external_cancel_propagates_without_classifying_cancel_or_writing_ledger(stage: str) -> None:
    async def run() -> None:
        entered = asyncio.Event()
        classified: list[Exception] = []

        async def block() -> None:
            entered.set()
            await asyncio.Event().wait()

        async def primary(ctx: AttemptContext) -> None:
            if stage == "sleep":
                raise AdapterError("transient_retry", retry_after=0.1)
            ctx.commit()
            await block()

        async def sleep(_seconds: float) -> None:
            await block()

        async def backup(_ctx: AttemptContext) -> None:
            pytest.fail("cancelled execution must not fail over")

        def classify(exc: Exception, cand: AttemptCandidate, ctx: AttemptContext) -> AttemptDecision:
            classified.append(exc)
            return _default_classifier(exc, cand, ctx)

        ledger = CooldownLedger()
        task = asyncio.create_task(AttemptExecutor().execute(
            [AttemptCandidate("a", "s", primary, max_retries=1), AttemptCandidate("b", "s", backup)],
            classify_error=classify, ledger=ledger, deadline_seconds=10.0, sleep_fn=sleep,
        ))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3.0)
        finally:
            task.cancel("external cancel")
            with pytest.raises(asyncio.CancelledError, match="external cancel"):
                await task
        assert classified == ([AdapterError("transient_retry", retry_after=0.1)] if stage == "sleep" else [])
        assert ledger.snapshot() == {}

    asyncio.run(run())


def test_executor_classifies_upstream_timeout_before_budget_expires() -> None:
    async def run() -> None:
        async def upstream_timeout(_ctx: AttemptContext) -> None:
            raise TimeoutError("upstream timed out")

        def classify(exc: Exception, _cand: AttemptCandidate, _ctx: AttemptContext) -> AttemptDecision:
            assert type(exc) is TimeoutError
            return AttemptDecision(disposition="terminal_error", reason="upstream_timeout")

        out = await AttemptExecutor().execute(
            [AttemptCandidate("a", "s", upstream_timeout)], classify_error=classify, deadline_seconds=1.0
        )
        assert not out.ok and out.terminal_reason == "upstream_timeout"

    asyncio.run(run())


def test_executor_fences_a_failure_dispatched_before_operator_clear() -> None:
    async def run() -> None:
        ledger = CooldownLedger()

        async def candidate(_ctx: AttemptContext) -> None:
            assert not ledger.clear("s", "a")
            raise AdapterError("rate_limited", cooldown_ttl=10.0, record_cooldown=True)

        out = await AttemptExecutor().execute(
            [AttemptCandidate("a", "s", candidate)], classify_error=_default_classifier, ledger=ledger
        )
        assert not out.ok and out.terminal_reason == "rate_limited"
        assert ledger.admit("s", "a")[1] > 0
        assert ledger.snapshot() == {}

    asyncio.run(run())
