import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from mpcore.attempts import CooldownLedger
from mpcore.evidence import EvidenceStore
from mpvoice import RealtimeBudgetTracker, VoiceHub


@pytest.mark.parametrize("kind", ["message", "tier1_approval", "answer"])
def test_single_draft_reducer_freezes_all_intents_until_confirmed(kind):
    hub = VoiceHub(EvidenceStore())
    actions = []
    payload = {"body": ["original"]}
    draft, readback = hub.stage_draft(kind, "target:1", "Verify the action", payload)
    assert json.loads(json.dumps(readback)) == readback
    assert readback["type"] == "draft.staged" and readback["draft_id"] == draft
    assert hub.snapshot() == {"drafts": [readback]}
    assert actions == []
    payload["body"].append("late edit")
    readback["summary"] = "Changed"
    assert hub.snapshot()["drafts"][0]["summary"] == "Verify the action"

    def dispatch(*args):
        assert hub.snapshot() == {"drafts": []}
        actions.append(args)
        return "accepted"

    assert hub.confirm_draft(draft, fresh_target_ref="target:1", dispatcher=dispatch) == "accepted"
    with pytest.raises(PermissionError):
        hub.confirm_draft(draft, fresh_target_ref="target:1", dispatcher=dispatch)
    assert actions == [(kind, "target:1", {"body": ["original"]})]


def test_draft_rejects_ambiguous_or_oversized_payload_before_staging():
    hub = VoiceHub(EvidenceStore())
    for invalid in ({1: "one", "1": "other"}, {"text": "界" * 22_000}, {"cost": float("inf")}):
        with pytest.raises(ValueError):
            hub.stage_draft("answer", "t", "Review", invalid)
    assert hub.snapshot() == {"drafts": []}


@pytest.mark.parametrize("failure", ["expired", "canceled", "target_mismatch", "dispatch_failure"])
def test_failed_confirmation_never_replays(failure):
    now = [0.0]
    evidence = EvidenceStore(clock=lambda: now[0])
    hub = VoiceHub(evidence)
    draft, _ = hub.stage_draft("message", "t", "Review", {}, ttl_seconds=2)
    calls = []

    def dispatch(*args):
        calls.append(args)
        raise RuntimeError("Dispatch failed")

    if failure == "expired":
        now[0] = 2.0
        assert hub.snapshot() == {"drafts": []}
    if failure == "canceled":
        assert hub.cancel_draft(draft)
        assert not hub.cancel_draft(draft)
    target = "other" if failure == "target_mismatch" else "t"
    with pytest.raises(RuntimeError if failure == "dispatch_failure" else PermissionError):
        hub.confirm_draft(draft, fresh_target_ref=target, dispatcher=dispatch)
    with pytest.raises(PermissionError):
        hub.confirm_draft(draft, fresh_target_ref="t", dispatcher=dispatch)
    assert len(calls) == (1 if failure == "dispatch_failure" else 0)
    assert hub.snapshot() == {"drafts": []}


def test_observed_expiry_cannot_revive_a_draft_after_clock_rollback():
    now = [100.0]
    hub = VoiceHub(EvidenceStore(clock=lambda: now[0]))
    draft, readback = hub.stage_draft("answer", "t", "Review", {}, ttl_seconds=5)
    assert hub.snapshot() == {"drafts": [readback]}
    now[0] = 105.0
    assert hub.snapshot() == {"drafts": []}
    now[0] = 104.0
    assert hub.snapshot() == {"drafts": []}

    def dispatch(*_args):
        pytest.fail("An expired draft must not dispatch.")

    with pytest.raises(PermissionError):
        hub.confirm_draft(draft, fresh_target_ref="t", dispatcher=dispatch)
    assert not hub.cancel_draft(draft)


def test_full_evidence_rejects_staging_without_evicting_or_publishing():
    async def run():
        now = [100.0]
        hub = VoiceHub(EvidenceStore(clock=lambda: now[0], max_entries_per_partition=1), bus_capacity=2)
        with hub.subscribe() as watcher:
            await watcher.get(timeout=1)  # Initial snapshot.
            draft, first = hub.stage_draft("answer", "t", "First", {"text": "approved"}, ttl_seconds=5)
            staged = await watcher.get(timeout=1)
            assert staged.event == "draft.staged" and staged.data == first
            with pytest.raises(RuntimeError, match=r"^Voice draft capacity exhausted\.$"):
                hub.stage_draft("answer", "t", "Full", {})
            assert hub.snapshot() == {"drafts": [first]}
            result = hub.confirm_draft(draft, fresh_target_ref="t", dispatcher=lambda *args: args)
            assert result == ("answer", "t", {"text": "approved"})
            consumed = await watcher.get(timeout=1)
            assert consumed.event == "draft.consumed" and consumed.seq == staged.seq + 1

            now[0] = 105.0
            _, latest = hub.stage_draft("answer", "t", "Latest", {})
            assert (await watcher.get(timeout=1)).data == latest

    asyncio.run(run())


def test_evidence_claim_precedes_dispatch_even_with_parallel_confirmations():
    class TrackingEvidence(EvidenceStore):
        def claim(self, *args, **kwargs):
            claimed = super().claim(*args, **kwargs)
            claims.append(claimed.status)
            return claimed

    claims = []
    hub = VoiceHub(TrackingEvidence())
    draft, _ = hub.stage_draft("answer", "question:1", "Answer", {"text": "yes"})
    entered, release = Event(), Event()

    def dispatch(*_args):
        assert claims == ["claimed"]
        entered.set()
        assert release.wait(3)
        return "sent"

    with ThreadPoolExecutor(max_workers=2) as pool:
        original = pool.submit(hub.confirm_draft, draft, fresh_target_ref="question:1", dispatcher=dispatch)
        try:
            assert entered.wait(2)
            replay = pool.submit(hub.confirm_draft, draft, fresh_target_ref="question:1", dispatcher=dispatch)
            with pytest.raises(PermissionError):
                replay.result(timeout=2)
            assert not hub.cancel_draft(draft)
        finally:
            release.set()
        assert original.result(timeout=2) == "sent"


def test_bounded_watch_fanout_overflow_replays_latest_snapshot():
    async def run():
        hub = VoiceHub(EvidenceStore(), bus_capacity=1)
        with hub.subscribe() as slow, hub.subscribe() as fast:
            assert (await fast.get(timeout=1)).event == "watch_sync"
            d1, _ = hub.stage_draft("message", "t", "First", {})
            assert (await fast.get(timeout=1)).event == "draft.staged"
            with pytest.raises(RuntimeError):
                hub.stage_draft("answer", "t", "Full", {})
            assert hub.cancel_draft(d1)
            assert (await fast.get(timeout=1)).event == "draft.canceled"
            _, latest = hub.stage_draft("answer", "t", "Latest", {})
            assert (await fast.get(timeout=1)).data == latest
            overflow = await slow.get(timeout=1)
            assert overflow.event == "resync"
            assert overflow.data == {"drafts": [latest]}
            with hub.subscribe(after_seq=0) as replay:
                frame = await replay.get(timeout=1)
                assert frame.event == "resync"
                assert frame.data == {"drafts": [latest]}

    asyncio.run(run())


def test_rolling_budget_outlives_short_retry_cooldown_without_read_side_effects():
    now = [0.0]
    clock = lambda: now[0]
    ledger = CooldownLedger(clock=clock)
    tracker = RealtimeBudgetTracker(ledger, "backend", window_s=20, cooldown_s=5, max_turns=2, max_seconds=6,
                                    max_cost=1.0, clock=clock)
    assert tracker.status().allowed
    assert tracker.record(turns=1, seconds=2, cost=0.5).allowed
    now[0] = 2
    breach = tracker.record(turns=1, seconds=4, cost=0.5)
    assert breach.breached == ("turns", "seconds", "cost")
    assert breach.cooldown.retry_at == 7
    before = ledger.snapshot()["voice-realtime"]["backend"]["failures"]
    now[0] = 8
    assert tracker.record(turns=0).cooldown.allowed
    assert tracker.status().cooldown.allowed
    assert not tracker.status().allowed
    assert ledger.snapshot()["voice-realtime"]["backend"]["failures"] == before
    now[0] = 20
    status = tracker.status()
    assert status.allowed
    assert (status.usage.turns, status.usage.seconds, status.usage.cost) == (1, 4.0, 0.5)


def test_rolling_budget_and_cooldown_have_independent_retention():
    now = [0.0]
    clock = lambda: now[0]
    ledger = CooldownLedger(clock=clock)
    tracker = RealtimeBudgetTracker(ledger, "backend", window_s=5, cooldown_s=20, max_turns=1, clock=clock)
    assert not tracker.record().allowed
    now[0] = 6
    assert tracker.status().usage.turns == 0
    assert not tracker.status().allowed
    now[0] = 20
    assert tracker.status().allowed


@pytest.mark.parametrize("observe", ["status", "zero_record"])
def test_budget_observations_cannot_revive_expired_samples_on_clock_rollback(observe):
    now = [0.0]
    clock = lambda: now[0]
    ledger = CooldownLedger(clock=clock)
    budget = RealtimeBudgetTracker(ledger, "backend", window_s=10, cooldown_s=5, max_turns=1, clock=clock)
    assert budget.record().cooldown.retry_at == 5
    failures = ledger.snapshot()["voice-realtime"]["backend"]["failures"]
    stored_samples = tuple(budget._samples)

    now[0] = 10.0
    status = budget.status() if observe == "status" else budget.record(turns=0)
    assert status.usage.turns == 0
    assert status.allowed
    assert tuple(budget._samples) == stored_samples  # Observation is not pruning.

    now[0] = 1.0
    status = budget.status()
    assert status.usage.turns == 0
    assert status.allowed
    assert ledger.snapshot()["voice-realtime"]["backend"]["failures"] == failures
    assert budget.record().usage.turns == 1
    now[0] = 19.0
    assert budget.status().usage.turns == 1
    now[0] = 20.0
    assert budget.status().usage.turns == 0


def test_budget_and_cooldown_status_use_the_same_clock_read():
    readings = iter((0.0, 0.0))
    clock = lambda: next(readings)
    ledger = CooldownLedger(clock=clock)
    budget = RealtimeBudgetTracker(ledger, "backend", window_s=5, cooldown_s=5, max_turns=1, clock=clock)
    assert budget.record().cooldown.retry_at == 5
    # Both sides reach their boundary at t=5; the combined view cannot straddle it.
    readings = iter((4.0, 10.0))
    before = budget.status()
    assert before.usage.turns == 1
    assert before.cooldown.retry_at == 5
    assert next(readings) == 10.0


def test_budget_status_uses_a_newer_cooldown_high_water_timestamp():
    now = [0.0]
    clock = lambda: now[0]
    ledger = CooldownLedger(clock=clock)
    budget = RealtimeBudgetTracker(ledger, "backend", window_s=10, cooldown_s=5, max_turns=1, clock=clock)
    assert not budget.record().allowed

    now[0] = 10.0
    assert ledger.check("voice-realtime", "backend").allowed
    now[0] = 1.0
    status = budget.status()
    assert status.usage.turns == 0
    assert status.allowed


def test_capacity_loss_is_reported_and_never_silently_grants_budget():
    now = [0.0]
    clock = lambda: now[0]
    budget = RealtimeBudgetTracker(CooldownLedger(clock=clock), "backend", window_s=10, cooldown_s=0,
                                   max_samples=1, clock=clock)
    budget.record()
    now[0] = 1
    overflow = budget.record()
    assert not overflow.complete and not overflow.allowed
    assert overflow.usage.turns == 1
    now[0] = 10
    assert budget.status().complete and budget.status().allowed
    for invalid in ({"turns": True}, {"seconds": float("nan")}, {"cost": -1}):
        with pytest.raises(ValueError):
            budget.record(**invalid)
