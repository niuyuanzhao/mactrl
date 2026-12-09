"""Isolated unit and negative-control tests for mpcore watch, cache, and lease."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

import pytest

from mpcore.cache import ArtifactCache, CoalescedWriter, KeyedQueue, ObservedSource, WorkPool
from mpcore.lease import ExclusiveLease, LeaseGrant, LeaseRejectedError
from mpcore.watch import SseEvent, SseFramer, SseParser, WatchHub


def _feed_slices(parser: SseParser, payload: bytes, sizes: list[int]) -> list[SseEvent]:
    out: list[SseEvent] = []
    idx = 0
    step = 0
    while idx < len(payload):
        n = sizes[step % len(sizes)]
        out.extend(parser.feed(payload[idx : idx + n]))
        idx += n
        step += 1
    return out


# --- SseFramer & SseParser ---


def test_sse_roundtrip_and_chunked_line_endings():
    events = [
        SseEvent(id="1", event="update", data="line one\nline two", retry=1500),
        SseEvent(id="2", event="note", data="emoji ☃ café"),
    ]
    wire = (
        SseFramer.encode_comment("keepalive\nsecond")
        + SseFramer.encode(events[0])
        + SseFramer.encode(events[1])
    )
    # Split across single bytes so multi-byte UTF-8 and line endings break mid-sequence.
    parsed = _feed_slices(SseParser(), wire, [1])
    assert parsed == events

    crlf_and_cr = (
        b"\xef\xbb\xbf: comment\r\n"
        b"id: 7\r\n"
        b"event: sync\r"
        b"retry: 250\r\n"
        b"data: alpha\r"
        b"data:beta\r\n\r\n"
        b"data: next\r\r"
    )
    # Feed byte-by-byte to test split \r + \n across chunk boundaries.
    parsed_mixed = _feed_slices(SseParser(), crlf_and_cr, [1])
    assert parsed_mixed == [
        SseEvent(id="7", event="sync", data="alpha\nbeta", retry=250),
        SseEvent(id="7", event=None, data="next", retry=None),
    ]


def test_sse_negative_controls():
    with pytest.raises(ValueError):
        SseFramer.encode(SseEvent(id="bad\nid", data="x"))
    with pytest.raises(ValueError):
        SseFramer.encode(SseEvent(id="bad\0id", data="x"))
    with pytest.raises(ValueError):
        SseFramer.encode(SseEvent(event="bad\revent", data="x"))
    with pytest.raises(ValueError):
        SseFramer.encode(SseEvent(data="x", retry=-1))

    # Comment-only frame and invalid id/retry must not emit bogus events or corrupt state.
    parser = SseParser()
    assert parser.feed(b": ping\n\n") == []
    parsed = parser.feed(b"id: ok\nid: has\0nul\nretry: abc\ndata: payload\n\n")
    assert parsed == [SseEvent(id="ok", event=None, data="payload", retry=None)]

    # Oversized line or multi-line frame accumulation must raise ValueError.
    with pytest.raises(ValueError):
        SseParser(max_frame_bytes=0)
    bounded = SseParser(max_frame_bytes=16)
    with pytest.raises(ValueError, match="max_frame_bytes"):
        bounded.feed(b"data: " + b"x" * 20)
    bounded_multi = SseParser(max_frame_bytes=20)
    assert bounded_multi.feed(b"data: 123456\n") == []
    with pytest.raises(ValueError, match="max_frame_bytes"):
        bounded_multi.feed(b"data: 123456\n")
    # Subsequent valid frame within limit succeeds after reset.
    assert bounded_multi.feed(b"data: ok\n\n") == [SseEvent(id=None, event=None, data="ok", retry=None)]

    # feed_raw returns exact wire bytes per completed frame, including comments and split CRLF.
    raw_parser = SseParser()
    assert raw_parser.feed_raw(b": ping\n\ndata: a\r\n\r") == [
        (None, b": ping\n\n"),
        (SseEvent(data="a"), b"data: a\r\n\r"),
    ]
    assert raw_parser.feed_raw(b"\ndata: b\n\n") == [
        (None, b"\n"),
        (SseEvent(data="b"), b"data: b\n\n"),
    ]


# --- WatchHub ---


def test_watch_hub_gapless_replay_and_cursors():
    async def run() -> None:
        state = {"count": 0}
        hub = WatchHub(replay_capacity=3, queue_capacity=4, snapshot_fn=lambda: dict(state))

        initial_sub = hub.subscribe()
        sync = await initial_sub.get(timeout=0.5)
        assert sync.event == "watch_sync"
        assert sync.seq == 0
        assert sync.data == {"count": 0}

        for i in range(1, 6):
            state["count"] = i
            hub.publish("tick", {"n": i})

        # Retained replay window holds sequences 3, 4, 5 (oldest=3).
        # after_seq=2 == oldest - 1 is exact and gapless.
        replay_sub = hub.subscribe(after_seq=2)
        state["count"] = 6
        hub.publish("tick", {"n": 6})
        got = [await replay_sub.get(timeout=0.5) for _ in range(4)]
        assert [(e.seq, e.event, e.data["n"]) for e in got] == [
            (3, "tick", 3),
            (4, "tick", 4),
            (5, "tick", 5),
            (6, "tick", 6),
        ]

        # Stale cursor (< oldest - 1) emits resync with snapshot.
        stale_sub = hub.subscribe(after_seq=1)
        ev = await stale_sub.get(timeout=0.5)
        assert ev.event == "resync"
        assert ev.seq == 6
        assert ev.data == {"count": 6}

        # Future cursor (> current_seq) emits resync with snapshot.
        future_sub = hub.subscribe(after_seq=99)
        ev_future = await future_sub.get(timeout=0.5)
        assert ev_future.event == "resync"
        assert ev_future.seq == 6
        assert ev_future.data == {"count": 6}

        # Timeout on idle subscription does not close or consume frames.
        with pytest.raises(TimeoutError):
            await replay_sub.get(timeout=0.02)
        hub.publish("after_timeout", {"n": 7})
        ev7 = await replay_sub.get(timeout=0.5)
        assert ev7.seq == 7

        replay_sub.close()
        with pytest.raises(StopAsyncIteration):
            await replay_sub.get(timeout=0.1)
        initial_sub.close()
        stale_sub.close()
        future_sub.close()

    asyncio.run(run())


def test_watch_hub_overflow_resync_and_drop_oldest():
    async def run() -> None:
        snap = {"v": 0}
        resync_hub = WatchHub(
            replay_capacity=4,
            queue_capacity=2,
            on_overflow="resync",
            snapshot_fn=lambda: dict(snap),
        )
        sub = resync_hub.subscribe()
        assert (await sub.get(timeout=0.5)).event == "watch_sync"
        for i in range(1, 5):
            snap["v"] = i
            resync_hub.publish("delta", i)
        # Queue capacity 2 overflowed on publish 3 and collapsed to resync; publish 4 follows.
        first = await sub.get(timeout=0.5)
        second = await sub.get(timeout=0.5)
        assert first.event == "resync"
        assert first.seq == 3
        assert first.data == {"v": 3}
        assert second.event == "delta"
        assert second.seq == 4
        sub.close()

        drop_hub = WatchHub(replay_capacity=4, queue_capacity=2, on_overflow="drop_oldest")
        dsub = drop_hub.subscribe()
        for i in range(1, 5):
            drop_hub.publish("delta", i)
        got = [await dsub.get(timeout=0.5), await dsub.get(timeout=0.5)]
        assert [(e.seq, e.data) for e in got] == [(3, 3), (4, 4)]
        dsub.close()

    asyncio.run(run())


def test_watch_hub_hardening_context_managers_caps_immutability_and_snapshot_isolation():
    async def run() -> None:
        # Context managers auto-close subscriptions and free subscriber slots.
        hub = WatchHub(replay_capacity=8, queue_capacity=2, max_subscribers=2)
        with hub.subscribe() as s1:
            async with hub.subscribe() as s2:
                with pytest.raises(RuntimeError, match="subscriber limit"):
                    hub.subscribe()
            # s2 closed on async context exit; slot is reusable.
            s3 = hub.subscribe()
            s3.close()
        with pytest.raises(StopAsyncIteration):
            await s1.get(timeout=0.05)

        # Published payload mutation by producer or consumer cannot corrupt replay history.
        payload = {"nested": [1, 2]}
        with hub.subscribe() as sub_a:
            published = hub.publish("update", payload)
            payload["nested"].append(999)
            got_a = await sub_a.get(timeout=0.5)
            assert got_a.data == {"nested": [1, 2]}
            got_a.data["nested"].append(888)
        with hub.subscribe(after_seq=published.seq - 1) as sub_b:
            replayed = await sub_b.get(timeout=0.5)
            assert replayed.data == {"nested": [1, 2]}

        # Failing snapshot_fn on overflowing subscriber must NOT abort healthy sibling delivery.
        snap_calls = 0

        def flaky_snapshot() -> dict[str, int]:
            nonlocal snap_calls
            snap_calls += 1
            if snap_calls >= 2:
                raise RuntimeError("snapshot unavailable")
            return {"ok": snap_calls}

        iso_hub = WatchHub(
            replay_capacity=4,
            queue_capacity=1,
            on_overflow="resync",
            snapshot_fn=flaky_snapshot,
        )
        with iso_hub.subscribe() as slow, iso_hub.subscribe() as healthy:
            # Drain initial sync frames.
            assert (await slow.get(timeout=0.5)).event == "watch_sync"
            # Second subscribe's snapshot raised and degraded cleanly to snapshot_error.
            h_init = await healthy.get(timeout=0.5)
            assert h_init.event == "watch_sync"
            assert h_init.data == {"snapshot_error": True}

            iso_hub.publish("ev", {"n": 1})
            assert (await healthy.get(timeout=0.5)).data == {"n": 1}
            # slow now has queue full (1/1); next publish triggers overflowing resync for slow
            # while healthy must still receive the live frame normally.
            iso_hub.publish("ev", {"n": 2})
            slow_ev = await slow.get(timeout=0.5)
            healthy_ev = await healthy.get(timeout=0.5)
            assert slow_ev.event == "resync"
            assert slow_ev.seq == 2
            assert slow_ev.data == {"snapshot_error": True}
            assert healthy_ev.event == "ev"
            assert healthy_ev.seq == 2
            assert healthy_ev.data == {"n": 2}

    asyncio.run(run())


# --- ArtifactCache ---


def test_artifact_cache_hit_preserves_mtime_and_sweeps(tmp_path: Path):
    cache = ArtifactCache(tmp_path, "renders", max_bytes=10)
    calls = 0

    def builder() -> bytes:
        nonlocal calls
        calls += 1
        return b"123456"

    entry_a = cache.publish("item-a", builder, meta={"kind": "a"})
    assert calls == 1
    assert entry_a.size == 6
    assert entry_a.meta == {"kind": "a"}

    # Publish with existing key reuses committed artifact without re-running builder.
    entry_a_again = cache.publish("item-a", builder)
    assert calls == 1
    assert entry_a_again.path == entry_a.path

    # Explicit negative control: lookup hit MUST NOT touch file mtime_ns.
    blob_path = Path(entry_a.path)
    fixed_ns = 1_700_000_000_123_456_789
    os.utime(blob_path, ns=(fixed_ns, fixed_ns))
    before_mtime = os.stat(blob_path).st_mtime_ns
    hit = cache.lookup("item-a")
    after_mtime = os.stat(blob_path).st_mtime_ns
    assert hit is not None
    assert hit.key == "item-a"
    assert after_mtime == before_mtime

    # Publish newer items exceeding max_bytes=10 and verify sweep evicts oldest first.
    time.sleep(0.01)
    entry_b = cache.publish("item-b", b"7890")
    time.sleep(0.01)
    entry_c = cache.publish("item-c", b"abcde")
    orphan = tmp_path / "renders" / "blobs" / "orphan.bin"
    orphan.write_bytes(b"stale")

    evicted = cache.sweep()
    assert evicted == 1
    assert cache.lookup("item-a") is None
    assert not blob_path.exists()
    assert not orphan.exists()
    assert cache.lookup("item-b") is not None
    assert cache.lookup("item-c") is not None
    assert Path(entry_b.path).read_bytes() == b"7890"
    assert Path(entry_c.path).read_bytes() == b"abcde"

    removed = cache.invalidate(["item-b", "missing-key"])
    assert removed == 1
    assert cache.lookup("item-b") is None
    assert not Path(entry_b.path).exists()


def test_artifact_cache_single_flight_and_validation(tmp_path: Path):
    cache = ArtifactCache(tmp_path, "sf")
    started = threading.Event()
    release = threading.Event()
    builds = 0

    def slow_builder() -> bytes:
        nonlocal builds
        builds += 1
        started.set()
        release.wait(timeout=2.0)
        return b"shared-bytes"

    results: list[str] = []

    def worker() -> None:
        results.append(cache.publish("same-key", slow_builder).path)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    assert started.wait(timeout=1.0)
    t2.start()
    time.sleep(0.03)
    release.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert builds == 1
    assert len(results) == 2
    assert results[0] == results[1]

    with pytest.raises(ValueError):
        ArtifactCache(tmp_path, "../escape")
    with pytest.raises(ValueError):
        cache.lookup("")


def test_artifact_cache_path_containment_zero_orphan_locks_and_invalidate_race(tmp_path: Path):
    import json

    ns_a = ArtifactCache(tmp_path, "ns-a", max_bytes=4)
    ns_b = ArtifactCache(tmp_path, "ns-b")

    victim = ns_b.publish("secret", b"precious")
    victim_path = Path(victim.path)
    assert victim_path.exists()

    # Tamper ns-a's index so an entry points to ns-b's blob file.
    ns_a.publish("k1", b"aaaa")
    index_path = tmp_path / "ns-a" / "index.json"
    raw = json.loads(index_path.read_text(encoding="utf-8"))
    raw["forged"] = {
        "key": "forged",
        "path": str(victim_path),
        "size": victim.size,
        "created_at": 1.0,
        "meta": {},
    }
    index_path.write_text(json.dumps(raw), encoding="utf-8")

    # Lookup must reject forged entry; invalidate and sweep MUST NOT delete victim_path.
    assert ns_a.lookup("forged") is None
    assert ns_a.invalidate(["forged"]) == 1
    assert victim_path.exists()
    assert victim_path.read_bytes() == b"precious"

    # Re-inject forged entry and run sweep() as well.
    raw2 = json.loads(index_path.read_text(encoding="utf-8"))
    raw2["forged"] = {
        "key": "forged",
        "path": str(victim_path),
        "size": victim.size,
        "created_at": 1.0,
        "meta": {},
    }
    index_path.write_text(json.dumps(raw2), encoding="utf-8")
    ns_a.sweep()
    assert victim_path.exists()
    assert victim_path.read_bytes() == b"precious"

    # Zero per-key .lock files accumulate in blobs/ or namespace dir (only single .cache.lock).
    for i in range(5):
        ns_a.publish(f"item-{i}", f"val-{i}".encode("utf-8"))
    ns_a.sweep()
    blob_locks = list((tmp_path / "ns-a" / "blobs").glob("*.lock"))
    assert blob_locks == []
    ns_locks = sorted(p.name for p in (tmp_path / "ns-a").glob("*.lock"))
    assert ns_locks == [".cache.lock"]

    # Race: invalidate() during in-flight publish must NOT let joiner/owner return a deleted path.
    race_cache = ArtifactCache(tmp_path, "race")
    build_started = threading.Event()
    allow_finish = threading.Event()
    build_count = 0

    def racing_builder() -> bytes:
        nonlocal build_count
        build_count += 1
        n = build_count
        if n == 1:
            build_started.set()
            allow_finish.wait(timeout=2.0)
            return b"stale-v1"
        return b"fresh-v2"

    owner_out: list[str] = []
    joiner_out: list[str] = []

    def run_owner() -> None:
        owner_out.append(race_cache.publish("hot", racing_builder).path)

    def run_joiner() -> None:
        joiner_out.append(race_cache.publish("hot", racing_builder).path)

    t_owner = threading.Thread(target=run_owner)
    t_joiner = threading.Thread(target=run_joiner)
    t_owner.start()
    assert build_started.wait(timeout=1.0)
    t_joiner.start()
    time.sleep(0.03)
    race_cache.invalidate(["hot"])
    allow_finish.set()
    t_owner.join(timeout=2.0)
    t_joiner.join(timeout=2.0)

    assert build_count >= 2
    assert len(owner_out) == 1 and len(joiner_out) == 1
    assert Path(owner_out[0]).exists()
    assert Path(joiner_out[0]).exists()
    assert Path(owner_out[0]).read_bytes() == b"fresh-v2"
    assert Path(joiner_out[0]).read_bytes() == b"fresh-v2"


# --- ObservedSource ---


def test_observed_source_single_flight_cancel_shield_and_generation():
    async def run() -> None:
        now = 100.0
        started = asyncio.Event()
        release = asyncio.Event()
        probe_calls = 0

        async def probe(key: str) -> str:
            nonlocal probe_calls
            probe_calls += 1
            call_num = probe_calls
            if call_num == 1:
                started.set()
                await release.wait()
            return f"{key}:{call_num}"

        src = ObservedSource(probe, ttl_seconds=10.0, clock=lambda: now)

        # Concurrent callers coalesce; cancelling caller 1 must NOT abort caller 2.
        t1 = asyncio.create_task(src.get("k"))
        t2 = asyncio.create_task(src.get("k"))
        await started.wait()
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        release.set()
        v2 = await t2
        assert probe_calls == 1
        assert v2.value == "k:1"
        assert v2.cached is False

        # Within TTL returns cached value.
        now = 105.0
        v_cached = await src.get("k")
        assert probe_calls == 1
        assert v_cached.value == "k:1"
        assert v_cached.cached is True

        # force=True bypasses TTL and updates cache.
        v_forced = await src.get("k", force=True)
        assert probe_calls == 2
        assert v_forced.value == "k:2"
        assert v_forced.cached is False

        # Invalidation while an older probe is in-flight prevents stale cache write.
        stale_started = asyncio.Event()
        stale_release = asyncio.Event()
        gen_calls = 0

        async def gated_probe(key: str) -> str:
            nonlocal gen_calls
            gen_calls += 1
            idx = gen_calls
            if idx == 1:
                stale_started.set()
                await stale_release.wait()
                return "stale"
            return "fresh"

        src2 = ObservedSource(gated_probe, ttl_seconds=60.0, clock=lambda: now)
        old_task = asyncio.create_task(src2.get("x"))
        await stale_started.wait()
        assert src2.invalidate("x") == 1
        fresh = await src2.get("x")
        assert fresh.value == "fresh"
        assert fresh.generation == 1
        stale_release.set()
        old = await old_task
        assert old.value == "stale"
        assert old.generation == 0
        # Cache must still serve generation 1 ("fresh"), never overwritten by generation 0.
        after = await src2.get("x")
        assert after.value == "fresh"
        assert after.generation == 1
        assert after.cached is True

        # ttl_seconds == 0 coalesces concurrent calls but does not cache sequential calls.
        seq_calls = 0

        async def live_probe(key: str) -> int:
            nonlocal seq_calls
            seq_calls += 1
            await asyncio.sleep(0.01)
            return seq_calls

        live = ObservedSource(live_probe, ttl_seconds=0.0)
        a, b = await asyncio.gather(live.get("p"), live.get("p"))
        assert a.value == b.value == 1
        c = await live.get("p")
        assert c.value == 2
        assert c.cached is False

    asyncio.run(run())


def test_observed_source_eager_task_factory_and_orphaned_probe_exceptions():
    async def run() -> None:
        loop = asyncio.get_running_loop()
        loop.set_task_factory(asyncio.eager_task_factory)
        unhandled: list[dict[str, object]] = []
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        try:
            # Synchronous-completion eager probe with TTL=0 must run twice, not stick in _inflight.
            sync_calls = 0

            async def immediate_probe(key: str) -> int:
                nonlocal sync_calls
                sync_calls += 1
                return sync_calls

            src = ObservedSource(immediate_probe, ttl_seconds=0.0)
            v1 = await src.get("k")
            v2 = await src.get("k")
            assert (v1.value, v2.value) == (1, 2)

            # Failed eager probe must clear _inflight and allow retry.
            fail_calls = 0

            async def flaky_probe(key: str) -> str:
                nonlocal fail_calls
                fail_calls += 1
                if fail_calls == 1:
                    raise RuntimeError("transient probe failure")
                return "recovered"

            flaky = ObservedSource(flaky_probe, ttl_seconds=10.0)
            with pytest.raises(RuntimeError, match="transient probe failure"):
                await flaky.get("f")
            rec = await flaky.get("f")
            assert rec.value == "recovered"
            assert fail_calls == 2

            # Cancelled waiters before failing probe must NOT emit "Task exception was never retrieved".
            started = asyncio.Event()
            release = asyncio.Event()

            async def failing_later(key: str) -> str:
                started.set()
                await release.wait()
                raise RuntimeError("orphaned failure")

            orphan_src = ObservedSource(failing_later, ttl_seconds=0.0)
            waiter = asyncio.create_task(orphan_src.get("orphan"))
            await started.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            release.set()
            await asyncio.sleep(0.02)
            assert unhandled == []
        finally:
            loop.set_exception_handler(prev_handler)

    asyncio.run(run())


# --- WorkPool ---


def test_work_pool_admission_cap_and_timeout():
    async def run() -> None:
        pool = WorkPool(max_workers=1, queue_capacity=1)
        started = threading.Event()
        release = threading.Event()

        def blocker(tag: str) -> str:
            if tag == "first":
                started.set()
                release.wait(timeout=2.0)
            return tag

        try:
            t1 = asyncio.create_task(pool.submit(blocker, "first", timeout=2.0))
            await asyncio.to_thread(started.wait, 1.0)
            # Second task occupies the single queue slot.
            t2 = asyncio.create_task(pool.submit(blocker, "second", timeout=2.0))
            await asyncio.sleep(0.02)
            # Third task cannot be admitted before timeout because capacity is 1+1=2.
            with pytest.raises(TimeoutError):
                await pool.submit(blocker, "third", timeout=0.04)

            # A running job exceeding its timeout also surfaces TimeoutError.
            release.set()
            assert await t1 == "first"
            assert await t2 == "second"

            slow_release = threading.Event()
            try:
                with pytest.raises(TimeoutError):
                    await pool.submit(slow_release.wait, 2.0, timeout=0.03)
            finally:
                slow_release.set()
        finally:
            await asyncio.to_thread(pool.shutdown)

        with pytest.raises(RuntimeError):
            await pool.submit(lambda: 1)

    asyncio.run(run())


# --- CoalescedWriter ---


def test_coalesced_writer_batches_and_preserves_latest():
    flushed: list[tuple[int, dict[str, int]]] = []
    gate = threading.Event()

    def flush(version: int, snapshot: dict[str, int]) -> None:
        if version == 1:
            gate.wait(timeout=2.0)
        flushed.append((version, snapshot))

    writer = CoalescedWriter(flush, debounce_seconds=0.02)
    try:
        writer.mark_dirty(1, {"v": 1})
        for v in range(2, 51):
            writer.mark_dirty(v, {"v": v})
        # Out-of-order older version must be ignored.
        writer.mark_dirty(10, {"v": 10})
        gate.set()
        writer.drain(timeout=2.0)
        st = writer.stats()
        assert st["latest_version"] == 50
        assert st["flushed_version"] == 50
        assert st["flushes"] < 10
        assert flushed[-1] == (50, {"v": 50})
    finally:
        writer.close(timeout=2.0)

    with pytest.raises(RuntimeError):
        writer.mark_dirty(51, {"v": 51})


def test_coalesced_writer_surfaces_flush_error():
    def bad_flush(version: int, snapshot: object) -> None:
        raise OSError(f"disk full at {version}")

    writer = CoalescedWriter(bad_flush)
    try:
        writer.mark_dirty(1, {"a": 1})
        with pytest.raises(OSError, match="disk full"):
            writer.drain(timeout=1.0)
        assert writer.stats()["failures"] == 1
    finally:
        with pytest.raises(OSError, match="disk full"):
            writer.close(timeout=1.0)


def test_coalesced_writer_max_wait_and_retry_after_failure():
    # Continuous updates faster than debounce must still flush within max_wait_seconds.
    flushed: list[int] = []
    writer = CoalescedWriter(
        lambda ver, _snap: flushed.append(ver),
        debounce_seconds=0.25,
        max_wait_seconds=0.06,
    )
    try:
        t0 = time.monotonic()
        version = 0
        while time.monotonic() - t0 < 0.18:
            version += 1
            writer.mark_dirty(version, {"v": version})
            time.sleep(0.015)
        assert len(flushed) >= 1, "max_wait_seconds should force periodic flushes under continuous writes"
        writer.drain(timeout=2.0)
        assert flushed[-1] == version
    finally:
        writer.close(timeout=2.0)

    # Failed flush keeps snapshot retryable on a subsequent drain().
    attempts = 0
    saved: list[tuple[int, object]] = []

    def flaky_flush(version: int, snapshot: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary I/O glitch")
        saved.append((version, snapshot))

    retry_writer = CoalescedWriter(flaky_flush)
    try:
        retry_writer.mark_dirty(1, {"ok": True})
        with pytest.raises(OSError, match="temporary I/O glitch"):
            retry_writer.drain(timeout=1.0)
        assert retry_writer.stats()["failures"] == 1
        assert retry_writer.stats()["flushed_version"] == -1
        # Retry via drain() without re-calling mark_dirty(): failed snapshot must still be persisted.
        retry_writer.drain(timeout=1.0)
        assert attempts == 2
        assert saved == [(1, {"ok": True})]
        assert retry_writer.stats()["flushed_version"] == 1
        assert retry_writer.stats()["last_error"] is None
    finally:
        retry_writer.close(timeout=1.0)


# --- KeyedQueue ---


def test_keyed_queue_serializes_same_key_parallelizes_others_and_isolates_errors():
    async def run() -> None:
        q = KeyedQueue()
        events: list[str] = []
        a_started = asyncio.Event()
        b_started = asyncio.Event()

        async def a1() -> str:
            events.append("a1:start")
            a_started.set()
            await asyncio.sleep(0.05)
            events.append("a1:end")
            return "a1"

        async def a2() -> str:
            events.append("a2:start")
            events.append("a2:end")
            return "a2"

        async def b1() -> str:
            await a_started.wait()
            events.append("b1:start")
            b_started.set()
            events.append("b1:end")
            return "b1"

        f_a1 = q.enqueue("doc-a", a1)
        f_a2 = q.enqueue("doc-a", a2)
        f_b1 = q.enqueue("doc-b", b1)

        await b_started.wait()
        # b1 ran while a1 was still sleeping; a2 did not start before a1 ended.
        assert await f_b1 == "b1"
        assert await f_a1 == "a1"
        assert await f_a2 == "a2"
        assert events.index("a1:end") < events.index("a2:start")
        assert events.index("b1:start") < events.index("a1:end")

        # Error in item 1 must propagate without poisoning item 2 on the same key.
        async def fail() -> None:
            raise ValueError("boom")

        async def recover() -> str:
            return "ok"

        f_err = q.enqueue("doc-c", fail)
        f_ok = q.enqueue("doc-c", recover)
        with pytest.raises(ValueError, match="boom"):
            await f_err
        assert await f_ok == "ok"

        await q.drain()
        # Drain waits even when another key has pending work.
        done = False

        async def tail() -> None:
            nonlocal done
            await asyncio.sleep(0.02)
            done = True

        q.enqueue("doc-d", tail)
        await q.drain()
        assert done is True

    asyncio.run(run())


def test_keyed_queue_eager_reentrancy_self_drain_guard_and_close():
    async def run() -> None:
        loop = asyncio.get_running_loop()
        loop.set_task_factory(asyncio.eager_task_factory)

        q = KeyedQueue()
        order: list[str] = []
        inner_future: list[asyncio.Future[str]] = []

        async def first() -> str:
            order.append("first:start")
            # Re-entrant enqueue on the same key under eager_task_factory must queue strictly after first.
            inner_future.append(q.enqueue("k", second))
            await asyncio.sleep(0.01)
            order.append("first:end")
            return "first"

        async def second() -> str:
            order.append("second:start")
            order.append("second:end")
            return "second"

        f1 = q.enqueue("k", first)
        assert await f1 == "first"
        assert len(inner_future) == 1
        assert await inner_future[0] == "second"
        assert order == ["first:start", "first:end", "second:start", "second:end"]

        # Calling drain() from inside a running task on the same lane must raise RuntimeError instead of deadlocking.
        async def bad_drain_same() -> None:
            await q.drain("self-key")

        async def bad_drain_all() -> None:
            await q.drain()

        with pytest.raises(RuntimeError, match="cannot drain KeyedQueue from inside its own lane"):
            await q.enqueue("self-key", bad_drain_same)
        with pytest.raises(RuntimeError, match="cannot drain KeyedQueue from inside its own lane"):
            await q.enqueue("any-key", bad_drain_all)

        # close() cancels running and queued items cleanly and rejects further enqueues.
        started = asyncio.Event()
        never_finish = asyncio.Event()

        async def blocked() -> str:
            started.set()
            await never_finish.wait()
            return "never"

        async def queued_item() -> str:
            return "queued"

        f_run = q.enqueue("close-key", blocked)
        f_queued = q.enqueue("close-key", queued_item)
        await started.wait()
        await q.close()
        assert f_run.cancelled()
        assert f_queued.cancelled()
        with pytest.raises(RuntimeError, match="closed"):
            q.enqueue("close-key", queued_item)

    asyncio.run(run())


# --- ExclusiveLease ---


def test_exclusive_lease_passive_takeover_and_stale_release():
    now = 10.0
    lease = ExclusiveLease(clock=lambda: now)
    assert lease.snapshot().holder is None
    assert lease.snapshot().generation == 0

    # Passive acquire succeeds when vacant.
    g1, prev1 = lease.acquire("client-1", passive=True, metadata={"tab": 1})
    assert prev1 is None
    assert g1.holder_id == "client-1"
    assert g1.generation == 1
    assert g1.acquired_at == 10.0
    assert lease.verify("client-1", 1) is True

    # Passive acquire refuses when held (negative control).
    with pytest.raises(LeaseRejectedError) as exc_info:
        lease.acquire("client-2", passive=True)
    assert exc_info.value.code == 409
    assert lease.verify("client-1", 1) is True

    # Active takeover evicts prior holder and bumps generation.
    evicted_seen: list[LeaseGrant] = []
    now = 20.0
    g2, prev2 = lease.acquire("client-2", passive=False, on_evict=evicted_seen.append)
    assert prev2 == g1
    assert evicted_seen == [g1]
    assert g2.holder_id == "client-2"
    assert g2.generation == 2

    # Stale holder verify and release fail cleanly without affecting current holder.
    assert lease.verify("client-1", 1) is False
    assert lease.release("client-1", 1) is False
    assert lease.verify("client-2", 2) is True

    # Current holder release succeeds; generation remains monotonic on reacquire.
    assert lease.release("client-2", 2) is True
    assert lease.release("client-2", 2) is False
    assert lease.snapshot().holder is None
    assert lease.snapshot().generation == 2

    g3, prev3 = lease.acquire("client-3", passive=True)
    assert prev3 is None
    assert g3.generation == 3


def test_exclusive_lease_strict_generation_type_and_evict_error_isolation():
    lease = ExclusiveLease()
    g1, prev1 = lease.acquire("owner-1")
    assert prev1 is None
    assert g1.generation == 1

    # Reject bool and float even though True == 1 and 1.0 == 1 in Python.
    assert lease.verify("owner-1", True) is False  # type: ignore[arg-type]
    assert lease.verify("owner-1", 1.0) is False  # type: ignore[arg-type]
    assert lease.release("owner-1", True) is False  # type: ignore[arg-type]
    assert lease.release("owner-1", 1.0) is False  # type: ignore[arg-type]
    assert lease.verify("owner-1", 1) is True

    # Eviction callback raising MUST NOT hide the newly committed grant; record in last_evict_error.
    def failing_evict(prev: LeaseGrant) -> None:
        raise RuntimeError(f"socket closed for {prev.holder_id}")

    g2, evicted = lease.acquire("owner-2", on_evict=failing_evict)
    assert g2.holder_id == "owner-2"
    assert g2.generation == 2
    assert evicted == g1
    assert isinstance(lease.last_evict_error, RuntimeError)
    assert "owner-1" in str(lease.last_evict_error)
    assert lease.verify("owner-2", 2) is True
    assert lease.verify("owner-1", 1) is False

    # A subsequent clean acquire clears last_evict_error.
    g3, evicted2 = lease.acquire("owner-3")
    assert g3.generation == 3
    assert evicted2 == g2
    assert lease.last_evict_error is None
