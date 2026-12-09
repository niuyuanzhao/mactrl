import threading

import pytest
from mpcore.lease import LeaseRejectedError
from mpgateway.admission import AdmissionBarrier, ReleaseStateMachine
from mpgateway.telemetry import BoundedTelemetrySink, PerfEvent


def test_admission_and_release_fences():
    barrier = AdmissionBarrier(max_inflight=1, worker_generation="worker-a")
    active = barrier.try_enter("default")
    assert active is not None and barrier.try_enter("default") is None
    release = ReleaseStateMachine(barrier)
    grant = release.hold("operator", "worker-b")
    assert release.state == "holding" and barrier.snapshot().state == "serving"
    with pytest.raises(LeaseRejectedError):
        barrier.begin_drain("other")
    with pytest.raises(LeaseRejectedError):
        release.drain("operator", grant.generation + 1)
    release.drain("operator", grant.generation)
    assert barrier.try_enter("default") is None
    with pytest.raises(RuntimeError):
        release.switch("operator", grant.generation)
    assert barrier.release(active.lease_id, cleanup_pending=True)
    assert not barrier.release(active.lease_id)
    assert barrier.try_enter("default") is None
    with pytest.raises(RuntimeError):
        release.switch("operator", grant.generation)
    assert barrier.finish_cleanup(active.lease_id)
    assert not barrier.finish_cleanup(active.lease_id)
    release.switch("operator", grant.generation)
    with pytest.raises(RuntimeError, match="generation"):
        release.verify("operator", grant.generation, "worker-a")
    assert release.state == "switching" and barrier.snapshot().state == "sealed"
    with pytest.raises(LeaseRejectedError):
        release.verify("other", grant.generation, "worker-b")
    release.verify("operator", grant.generation, "worker-b")
    assert release.state == "verified"


def test_rolled_back_release_reopens_the_incumbent():
    barrier = AdmissionBarrier(worker_generation="old")
    release = ReleaseStateMachine(barrier)
    grant = release.hold("operator", "new")
    release.drain("operator", grant.generation)
    release.switch("operator", grant.generation)
    snapshot = release.rollback("operator", grant.generation)
    assert release.state == "rolled_back" and snapshot.state == "serving" and snapshot.owner is None
    replacement, _ = barrier.begin_drain("operator")
    assert replacement.generation > grant.generation
    with pytest.raises(LeaseRejectedError):
        barrier.resume("operator", grant.generation)




def _event(event_id: str = "event") -> PerfEvent:
    return PerfEvent(
        event_id=event_id, request_id="request", kind="attempt", route="default", candidate="a",
        model="model-a", channel="channel-a", status="partial", total_ms=10.0, recorded_at=1.0,
    )


def test_telemetry_caps_observations_without_blocking_request_path():
    sink = BoundedTelemetrySink(max_items=1)
    event = _event()
    assert sink.enqueue(event) and event.observed_by == "proxy"
    assert not sink.enqueue(_event("overflow")) and sink.dropped_count == 1
    assert sink.recent() == [event]
    assert sink.summarize()[0]["mean_first_content_ms"] is None
    sink.flush()
    assert sink.enqueue(_event("accepted-after-flush")) and sink.dropped_count == 1
    small = BoundedTelemetrySink(max_bytes=1)
    assert not small.enqueue(event) and small.stats()["dropped_count"] == 1
    with pytest.raises(ValueError):
        PerfEvent.model_validate({**event.model_dump(), "prompt": "must not be recorded"})


def test_telemetry_callback_is_off_loop_and_inflight_counts_toward_cap():
    started, resume = threading.Event(), threading.Event()
    caller = threading.get_ident()
    batches = []

    def callback(batch):
        batches.append((threading.get_ident(), batch))
        started.set()
        assert resume.wait(2)

    sink = BoundedTelemetrySink(max_items=1, batch_callback=callback)
    try:
        assert sink.enqueue(_event()) and started.wait(2)
        assert not sink.enqueue(_event("dropped"))
        assert sink.stats()["pending"] == 1 and sink.dropped_count == 1
        with pytest.raises(TimeoutError):
            sink.flush(timeout=0)
    finally:
        resume.set()
        sink.flush()
    assert batches[0][0] != caller and batches[0][1] == [_event()]
    assert sink.stats()["pending"] == 0 and sink.recent() == [_event()]
    assert sink.enqueue(_event("after-delivery"))
    sink.flush()
    assert sink.recent() == [_event("after-delivery")]
