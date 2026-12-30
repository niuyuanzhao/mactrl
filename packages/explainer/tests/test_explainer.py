import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from mpcore.evidence import EvidenceStore
from mptranscripts import TranscriptStore, TranscriptTurn
from mpexplainer import ConceptHandoffCoordinator, ExplainerEngine, ModelAliasResolver


@pytest.fixture
def engine(tmp_path):
    value = ExplainerEngine(tmp_path / "jobs.db", bus_capacity=1)
    try:
        yield value
    finally:
        value.close()


def test_alias_resolver_shares_normalization_without_weakening_strict_lookup():
    resolver = ModelAliasResolver({"Quick": "model-v2"})
    assert resolver.resolve(" QUICK ", strict=True) == "model-v2"
    assert resolver.resolve(" QUICK ", strict=False) == "model-v2"
    assert resolver.resolve(" Other-v1 ", strict=False) == "other-v1"
    with pytest.raises(KeyError):
        resolver.resolve("Other-v1", strict=True)
    with pytest.raises(ValueError):
        ModelAliasResolver({"Quick": "one", "quick": "two"})


def test_job_commit_cannot_be_undone_by_a_late_cancel_or_completion(engine):
    job = engine.start_job("turn")
    assert engine.complete_job(job.attempt_id, job.generation + 1, "stale") is None
    committed = engine.complete_job(job.attempt_id, job.generation, "proof")
    assert committed.status == "completed" and committed.result == "proof"
    assert engine.cancel_job(job.attempt_id, job.generation) is None
    assert engine.complete_job(job.attempt_id, job.generation, "replace") is None
    assert engine.get_job(job.attempt_id) == committed
    canceled = engine.start_job("other")
    assert engine.cancel_job(canceled.attempt_id, canceled.generation).status == "canceled"
    assert engine.complete_job(canceled.attempt_id, canceled.generation, "late") is None


def test_retry_fences_running_generation_and_cas_only_changes_display(engine, tmp_path):
    transcript = tmp_path / "native.jsonl"
    original = b'{"role":"user","text":"native chain"}\n'
    transcript.write_bytes(original)
    turn_id = "turn"
    first = engine.start_job(turn_id)
    state = engine.get_turn_state(turn_id)
    second = engine.start_retry_job(turn_id)
    assert second.attempt_id != first.attempt_id and second.generation == first.generation + 1
    assert engine.get_job(first.attempt_id).status == "superseded"
    assert engine.complete_job(first.attempt_id, first.generation, "too late") is None
    assert engine.get_turn_state(turn_id) == state
    committed = engine.complete_job(second.attempt_id, second.generation, "retry")
    foreign = engine.start_job("foreign")
    assert engine.switch_attempt(turn_id, foreign.attempt_id, expected_rev=state.rev) is None
    switched = engine.switch_attempt(turn_id, second.attempt_id, expected_rev=state.rev)
    assert switched.attempt_id == second.attempt_id and switched.rev > state.rev
    assert engine.switch_attempt(turn_id, first.attempt_id, expected_rev=state.rev) is None
    assert transcript.read_bytes() == original
    reopened = ExplainerEngine(tmp_path / "jobs.db")
    try:
        assert reopened.get_job(second.attempt_id) == committed
        assert reopened.get_turn_state(turn_id) == switched
    finally:
        reopened.close()


def test_cancel_and_complete_race_has_exactly_one_winner(engine):
    job = engine.start_job("race")
    start = Barrier(2, timeout=5)

    def finish(mutation, *args):
        start.wait()
        return mutation(job.attempt_id, job.generation, *args)

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancel = pool.submit(finish, engine.cancel_job)
        complete = pool.submit(finish, engine.complete_job, "result")
        winners = [state for state in (cancel.result(), complete.result()) if state is not None]
    assert winners == [engine.get_job(job.attempt_id)]


def test_watch_sync_events_and_overflow_from_worker_threads(engine):
    async def observe():
        async with engine.subscribe() as subscription:
            sync = await subscription.get(timeout=1)
            assert sync.event == "watch_sync" and sync.data["refresh_required"] is True
            epoch = sync.data["bus_epoch"]
            first = await asyncio.to_thread(engine.start_job, "one")
            started = await subscription.get(timeout=1)
            assert started.event == "job_started" and started.data["attempt_id"] == first.attempt_id
            assert started.data["bus_epoch"] == epoch
            await asyncio.to_thread(engine.complete_job, first.attempt_id, first.generation, "done")
            await asyncio.to_thread(engine.start_job, "two")
            overflow = await subscription.get(timeout=1)
            assert overflow.event == "resync" and overflow.data == {"refresh_required": True, "bus_epoch": epoch}
            assert overflow.seq > started.seq
            jobs = await asyncio.to_thread(engine.list_jobs, limit=2)
            assert [(job.turn_id, job.status) for job in jobs] == [("one", "completed"), ("two", "running")]
            assert await asyncio.to_thread(engine.list_jobs, offset=1, limit=1) == jobs[1:]
        async with engine.subscribe(after_seq=0, after_epoch=epoch) as subscription:
            gap = await subscription.get(timeout=0)
            assert gap.event == "resync" and gap.data == overflow.data
        async with engine.subscribe(after_seq=overflow.seq - 1, after_epoch=epoch) as subscription:
            replay = await subscription.get(timeout=0)
            assert replay.event == "job_started" and replay.data["bus_epoch"] == epoch

    asyncio.run(observe())


def test_watch_cursor_from_reopened_engine_never_replays_overlapping_sequences(tmp_path):
    path = tmp_path / "jobs.db"

    async def watch_sync(engine):
        with engine.subscribe() as subscription:
            sync = await subscription.get(timeout=0)
            assert sync.event == "watch_sync" and sync.data["refresh_required"] is True
            return sync

    first_engine = ExplainerEngine(path)
    try:
        first_engine.start_job("old")
        old = asyncio.run(watch_sync(first_engine))
    finally:
        first_engine.close()

    new_engine = ExplainerEngine(path)
    try:
        new_engine.start_job("new")
        recent = new_engine.start_job("recent")

        async def observe():
            sync = await watch_sync(new_engine)
            epoch = sync.data["bus_epoch"]
            assert epoch and epoch != old.data["bus_epoch"] and 0 < old.seq < sync.seq
            for after_epoch in (old.data["bus_epoch"], None):
                with new_engine.subscribe(after_seq=old.seq, after_epoch=after_epoch) as subscription:
                    gap = await subscription.get(timeout=0)
                    assert (gap.event, gap.seq, gap.data) == ("resync", sync.seq, sync.data)
            with new_engine.subscribe(after_seq=old.seq, after_epoch=epoch) as subscription:
                replay = await subscription.get(timeout=0)
                assert replay.event == "job_started" and replay.seq == sync.seq
                assert replay.data["attempt_id"] == recent.attempt_id and replay.data["bus_epoch"] == epoch

        asyncio.run(observe())
    finally:
        new_engine.close()


def test_watch_stalled_loop_bounds_pending_and_replays_late_resync(tmp_path, monkeypatch):
    engine = ExplainerEngine(tmp_path / "jobs.db", bus_capacity=3)

    async def observe():
        loop = asyncio.get_running_loop()
        real_post = loop.call_soon_threadsafe
        posts = []

        def record_post(callback, *args, **kwargs):
            posts.append(callback)
            return real_post(callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_soon_threadsafe", record_post)
        start = Barrier(2, timeout=5)

        def burst(producer):
            start.wait()
            for i in range(4):
                engine.start_job(f"{producer}-{i}")

        with engine.subscribe() as live:
            sync = await live.get(timeout=0)
            cursor = {"after_seq": sync.seq, "after_epoch": sync.data.get("bus_epoch")}
            # No yield until both producers finish and the owning loop also publishes.
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(burst, n) for n in range(2)]
                for future in futures:
                    future.result(timeout=5)
            last = engine.start_job("loop")
            assert len(posts) == 1
            assert len(engine._pending) <= 3

            with engine.subscribe(**cursor) as before_drain:
                resync = await live.get(timeout=1)
                assert (resync.event, resync.seq, resync.data) == ("resync", sync.seq + 1, sync.data)
                assert await before_drain.get(timeout=0) == resync
                tail = [await live.get(timeout=0), await live.get(timeout=0)]
                assert [event.seq for event in tail] == [resync.seq + 1, resync.seq + 2]
                assert all(event.event == "job_started" and event.data["bus_epoch"] == sync.data["bus_epoch"] for event in tail)
                assert tail[-1].data["attempt_id"] == last.attempt_id
                assert [await before_drain.get(timeout=0) for _ in tail] == tail
            with engine.subscribe(**cursor) as after_drain:
                assert [await after_drain.get(timeout=0) for _ in range(3)] == [resync, *tail]
            jobs = await asyncio.to_thread(engine.list_jobs)
            assert len(jobs) == 9
            assert [event.data["attempt_id"] for event in tail] == [job.attempt_id for job in jobs[-2:]]

    try:
        asyncio.run(observe())
    finally:
        engine.close()


def test_watch_enqueue_during_drain_is_delivered_in_order(tmp_path, monkeypatch):
    engine = ExplainerEngine(tmp_path / "jobs.db")
    try:
        async def observe():
            with engine.subscribe() as subscription, ThreadPoolExecutor(max_workers=1) as pool:
                original_publish = engine._bus.publish

                def interleave(event, data):
                    if data["turn_id"] == "first":
                        pool.submit(engine.start_job, "during-drain").result(timeout=5)
                    return original_publish(event, data)

                monkeypatch.setattr(engine._bus, "publish", interleave)
                pool.submit(engine.start_job, "first").result(timeout=5)
                pool.submit(engine.start_job, "second").result(timeout=5)
                assert (await subscription.get(timeout=0)).event == "watch_sync"
                turns = [(await subscription.get(timeout=1)).data["turn_id"] for _ in range(3)]
                assert turns == ["first", "second", "during-drain"]

        asyncio.run(observe())
    finally:
        engine.close()


class _Port:
    def __init__(self, *turns):
        self.turns = turns

    def get_turns(self, session_id, *, turn_id, limit):
        return self.turns


@pytest.fixture
def handoff():
    now = [0.0]
    coordinator = ConceptHandoffCoordinator(EvidenceStore(clock=lambda: now[0]))
    witness = TranscriptTurn("session", "turn", "user", "Explain compactness", True)
    return coordinator, now, witness


def test_handoff_rejects_absent_mismatched_ambiguous_or_unverified_turns(handoff):
    coordinator, _, turn = handoff
    for turns in (
        (), (turn, turn), (replace(turn, role="assistant"),), (replace(turn, verified=False),),
        (replace(turn, session_id="foreign"),), (replace(turn, turn_id="other"),),
        (replace(turn, text="Explain continuity"),),
    ):
        assert coordinator.authorize_from_transcript(_Port(*turns), "session", "turn", "compactness") is None


def test_handoff_integration_checks_transcript_witness_and_consumes_one_ticket_once(handoff, tmp_path):
    coordinator, _, _ = handoff
    source = tmp_path / "session.jsonl"
    source.write_text(json.dumps({
        "uuid": "turn", "sessionId": "session", "type": "user",
        "message": {"role": "user", "content": "Explain compactness"},
    }) + "\n", encoding="utf-8")
    store = TranscriptStore(tmp_path / "turns.db", tmp_path)
    try:
        store.index_session("session", source)
        ticket = coordinator.authorize_from_transcript(store, "session", "turn", "compactness")
        assert ticket is not None
        bad = replace(ticket.witness, concept_hash="different")
        assert coordinator.consume_for_dispatch(ticket.ticket_id, bad, "turn").reason == "mismatch"
        assert coordinator.consume_for_dispatch(ticket.ticket_id, ticket.witness, "turn").allowed
        assert coordinator.consume_for_dispatch(ticket.ticket_id, ticket.witness, "new").reason == "used"
    finally:
        store.close()


def test_handoff_consumes_before_dedup_and_obeys_both_expiries(handoff):
    coordinator, now, turn = handoff
    port = _Port(turn)

    def mint():
        return coordinator.authorize_from_transcript(port, "session", "turn", "compactness")

    def dispatch(ticket, key="turn"):
        return coordinator.consume_for_dispatch(ticket.ticket_id, ticket.witness, key)

    assert dispatch(mint()).allowed
    duplicate = mint()
    assert dispatch(duplicate).reason == "duplicate"
    assert dispatch(duplicate, "different").reason == "used"
    expired = mint()
    now[0] = 60
    assert dispatch(expired, "fresh").reason == "expired"
    now[0] = 299.9
    assert not dispatch(mint()).allowed
    now[0] = 300
    assert dispatch(mint()).allowed


def test_handoff_dedup_is_atomic_and_capacity_fails_closed(handoff):
    _, _, turn = handoff
    coordinator = ConceptHandoffCoordinator(EvidenceStore(max_entries_per_partition=2))
    port = _Port(turn)
    tickets = [coordinator.authorize_from_transcript(port, "session", "turn", "compactness") for _ in range(2)]
    start = Barrier(2, timeout=5)

    def dispatch(ticket):
        start.wait()
        return coordinator.consume_for_dispatch(ticket.ticket_id, ticket.witness, "turn")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(dispatch, tickets))
    assert {outcome.reason for outcome in outcomes} == {"authorized", "duplicate"}

    coordinator = ConceptHandoffCoordinator(EvidenceStore(max_entries_per_partition=1, clock=lambda: 0.0), ticket_ttl_seconds=0.1)
    ticket = coordinator.authorize_from_transcript(port, "session", "turn", "compactness")
    assert coordinator.consume_for_dispatch(ticket.ticket_id, ticket.witness, "turn").allowed
    assert coordinator.authorize_from_transcript(port, "session", "turn", "compactness") is None


def test_read_managed_settings_env_forwards_ucp_egress_keys(tmp_path):
    from mpexplainer.settings import read_managed_settings_env

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:9223",
            "HTTP_PROXY": "http://127.0.0.1:9223",
            "HTTPS_PROXY": "http://127.0.0.1:9223",
            "ALL_PROXY": "http://127.0.0.1:9223",
            "MCP_TOOL_TIMEOUT": "240000",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "MACTRL_UCP_EGRESS_PROXY": "http://127.0.0.1:9223",
            "NODE_EXTRA_CA_CERTS": "/var/lib/mactrl/containers/frontdoor-ca/ca.pem",
            "UNRELATED_SECRET_TOKEN": "should-not-forward",
        }
    }), encoding="utf-8")
    loaded = read_managed_settings_env(settings_file)
    assert loaded == {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9223",
        "HTTP_PROXY": "http://127.0.0.1:9223",
        "HTTPS_PROXY": "http://127.0.0.1:9223",
        "ALL_PROXY": "http://127.0.0.1:9223",
        "MCP_TOOL_TIMEOUT": "240000",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "MACTRL_UCP_EGRESS_PROXY": "http://127.0.0.1:9223",
        "NODE_EXTRA_CA_CERTS": "/var/lib/mactrl/containers/frontdoor-ca/ca.pem",
    }



def test_handoff_dedup_uses_claimed_session_and_turn_only(handoff):
    coordinator, _, turn = handoff
    turn = replace(turn, text="Explain compactness and continuity")

    def mint(source_turn, concept):
        ticket = coordinator.authorize_from_transcript(
            _Port(source_turn), source_turn.session_id, source_turn.turn_id, concept,
        )
        assert ticket is not None
        return ticket

    first = mint(turn, "compactness")
    assert coordinator.consume_for_dispatch(first.ticket_id, first.witness, "shared").allowed
    second = mint(turn, "continuity")
    assert coordinator.consume_for_dispatch(second.ticket_id, second.witness, "changed").reason == "duplicate"
    assert coordinator.consume_for_dispatch(second.ticket_id, second.witness).reason == "used"
    third = mint(turn, "compactness")
    assert coordinator.consume_for_dispatch(third.ticket_id, third.witness, "").reason == "duplicate"

    for other in (
        replace(turn, turn_id="other"),
        replace(turn, session_id="other"),
        replace(turn, session_id="sessiont", turn_id="urn"),
    ):
        ticket = mint(other, "compactness")
        assert coordinator.consume_for_dispatch(ticket.ticket_id, ticket.witness, "shared").allowed
    without_key = mint(replace(turn, turn_id="no-legacy-key"), "compactness")
    assert coordinator.consume_for_dispatch(without_key.ticket_id, without_key.witness).allowed


def test_handoff_dedup_capacity_after_ticket_expiry_fails_closed(handoff):
    _, now, turn = handoff
    evidence = EvidenceStore(clock=lambda: now[0], max_entries_per_partition=1)
    coordinator = ConceptHandoffCoordinator(evidence, ticket_ttl_seconds=1)
    first = coordinator.authorize_from_transcript(_Port(turn), "session", "turn", "compactness")
    assert first is not None
    assert coordinator.consume_for_dispatch(first.ticket_id, first.witness).allowed

    now[0] = 1
    other = replace(turn, turn_id="other")
    second = coordinator.authorize_from_transcript(_Port(other), "session", "other", "compactness")
    assert second is not None
    assert coordinator.consume_for_dispatch(second.ticket_id, second.witness).reason == "dedup_unavailable"
    assert coordinator.consume_for_dispatch(second.ticket_id, second.witness).reason == "used"

@pytest.mark.parametrize(("exit_code", "timed_out", "report", "expected", "reason"), [
    (0, False, "'demo' depends on axioms: [propext, Classical.choice, Quot.sound]", True, None),
    (0, False, "'demo' does not depend on any axioms", True, None),
    (0, False, "'demo' depends on axioms: [sorryAx]", False, "disallowed_axioms"),
    (0, False, "'demo' depends on axioms: [Local.custom, propext]", False, "disallowed_axioms"),
    (0, False, "'demo' depends on axioms: [propext, ??]", False, "invalid_axiom_report"),
    (0, False, "'other' does not depend on any axioms", False, "invalid_axiom_report"),
    (0, False, None, False, "missing_axiom_report"),
    (1, False, "'demo' does not depend on any axioms", False, "lean_failed"),
    (None, True, "'demo' does not depend on any axioms", False, "lean_timeout"),
])
def test_lean_checks_exit_and_exact_axiom_report(tmp_path, exit_code, timed_out, report, expected, reason):
    from mpcore.process import ProcessResult
    from mpexplainer import LeanChecker

    source = tmp_path / "proof.lean"
    original = b"theorem demo : True := True.intro\n"
    source.write_bytes(original)

    def runner(argv, *, input_bytes, cwd, timeout, max_output_bytes):
        assert argv == ["lean", "--stdin", "--json"] and cwd == tmp_path.resolve()
        assert timeout == 2 and max_output_bytes > 0
        assert input_bytes.startswith(original) and input_bytes.endswith(b"#print axioms _root_.demo\n")
        diagnostics = {
            "fileName": "<stdin>", "severity": "information", "data": report,
            "pos": {"line": input_bytes.count(b"\n"), "column": 0},
        }
        stdout = (json.dumps(diagnostics) + "\n").encode() if report is not None else b""
        return ProcessResult(argv=argv, returncode=exit_code, stdout=stdout, stderr=b"", timed_out=timed_out, duration_ms=1)

    result = LeanChecker(runner=runner).verify(source, "demo", timeout=2)
    assert result.verified is expected and result.reason == reason
    assert source.read_bytes() == original


@pytest.mark.parametrize("prefix", [
    "prelude\n",
    " \r\n-- prelude inside line comment\r\n/- nested /- block -/ comment -/prelude\n",
    "module /- comment -/ prelude\n",
    "module-- continue the header\n/- blocker /- nested -/ -/\nprelude-- trailing comment\n",
    "﻿prelude\n",
])
def test_lean_denies_prelude_header_before_running(tmp_path, prefix):
    from mpexplainer import LeanChecker

    source = tmp_path / "proof.lean"
    source.write_text(prefix + "axiom proof : Prop\n", encoding="utf-8")

    def runner(*args, **kwargs):
        pytest.fail("A prelude header must not be passed to Lean")

    result = LeanChecker(runner=runner).verify(source, "proof")
    assert (result.verified, result.axioms, result.reason) == (False, (), "unsupported_prelude")


_LEAN_SAFE_REPORT = "'demo' does not depend on any axioms"
_LEAN_OTHER_REPORT = "'other' depends on axioms: [Local.extra]"


@pytest.mark.parametrize(("name", "diagnostics", "trailing", "stderr", "reason", "axioms"), [
    ("demo", [(-1, 0, "<stdin>", "information", _LEAN_OTHER_REPORT),
              (0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT)], b"", b"", None, ()),
    ("demo", [(-1, 0, "<stdin>", "warning", "'other' depends on axioms: [??]"),
              (0, 1, "<stdin>", "information", _LEAN_OTHER_REPORT),
              (0, 0, "External.lean", "warning", _LEAN_OTHER_REPORT),
              (0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT)], b"", b"", None, ()),
    ("demo", [(-1, 0, "<stdin>", "information", _LEAN_SAFE_REPORT),
              (0, 1, "<stdin>", "information", _LEAN_SAFE_REPORT),
              (0, 0, "External.lean", "information", _LEAN_SAFE_REPORT)], b"", b"", "missing_axiom_report", ()),
    ("demo", [(0, 0, "<stdin>", "warning", _LEAN_SAFE_REPORT)], b"", b"", "invalid_axiom_report", ()),
    ("demo", [(0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT)] * 2, b"", b"", "invalid_axiom_report", ()),
    ("demo", [(0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT),
              (1, 0, "External.lean", "error", "failure")], b"", b"", "lean_failed", ()),
    ("demo", [(0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT)], b"not JSON\n", b"", "incomplete_output", ()),
    ("demo", [(0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT)], b"{}", b"", "incomplete_output", ()),
    ("demo", [(0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT)], b"\xff\n", b"", "incomplete_output", ()),
    ("demo", [(0, 0, "<stdin>", "information", _LEAN_SAFE_REPORT)], b"", b"warning", "incomplete_output", ()),
    ("_root_.«demo»", [(0, 0, "<stdin>", "information",
                       "'demo' depends on axioms: [_root_.«propext», «Classical».«choice», Quot.«sound»]")],
     b"", b"", None, ("propext", "Classical.choice", "Quot.sound")),
    ("«Demo».«with.dot»", [(0, 0, "<stdin>", "information",
                             "'Demo.«with.dot»' depends on axioms: [«Classical.choice», «extra,axiom»]")],
     b"", b"", "disallowed_axioms", ("«Classical.choice»", "«extra,axiom»")),
    ("Demo.«with.dot»", [(0, 0, "<stdin>", "information", "'Demo.with.dot' does not depend on any axioms")],
     b"", b"", "invalid_axiom_report", ()),
    ("demo", [(0, 0, "<stdin>", "information", "'demo' depends on axioms: [propext, «propext»]")],
     b"", b"", "invalid_axiom_report", ()),
    ("demo", [(0, 0, "<stdin>", "information", "'demo' depends on axioms: []")],
     b"", b"", "invalid_axiom_report", ()),
])
def test_lean_only_consumes_complete_diagnostics_at_the_query(tmp_path, name, diagnostics, trailing, stderr, reason, axioms):
    from mpcore.process import ProcessResult
    from mpexplainer import LeanChecker

    source = tmp_path / "proof.lean"
    source.write_text('/- prelude -/\ndef note := "prelude"\ntheorem demo : True := True.intro\n', encoding="utf-8")

    def runner(argv, *, input_bytes, **kwargs):
        line = input_bytes.count(b"\n")
        stdout = "".join(json.dumps({
            "fileName": file_name, "severity": severity, "data": data,
            "pos": {"line": line + offset, "column": column},
        }) + "\n" for offset, column, file_name, severity, data in diagnostics).encode()
        return ProcessResult(argv=argv, returncode=0, stdout=stdout + trailing, stderr=stderr, timed_out=False, duration_ms=1)

    result = LeanChecker(runner=runner).verify(source, name)
    assert (result.verified, result.reason, result.axioms) == (reason is None, reason, axioms)


def test_lean_native_report_positions_and_quoted_declarations(tmp_path):
    import os
    import shutil

    from mpcore.process import run_argv
    from mpexplainer import LeanChecker

    executable = shutil.which(os.environ.get("MP_TEST_LEAN_EXECUTABLE", "lean"))
    if executable is None:
        pytest.skip("Lean executable is unavailable")
    # Do not read or mutate user toolchain configuration when probing a shim.
    environment = {key: str(tmp_path) for key in (
        "HOME", "TMPDIR", "ELAN_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    )}
    environment["PATH"] = os.defpath
    version = run_argv([executable, "--version"], timeout=5, cwd=tmp_path, env=environment)
    if version.returncode != 0:
        pytest.skip("No isolated Lean toolchain; set MP_TEST_LEAN_EXECUTABLE to the actual compiler")

    reports = []

    def runner(argv, *, input_bytes, **kwargs):
        result = run_argv(argv, env=environment, input_bytes=input_bytes, **kwargs)
        reports.append((input_bytes, result))
        return result

    source = tmp_path / "proof.lean"
    original = (
        "-- prelude is not active\n"
        "axiom unrelated : True\n"
        "#print axioms unrelated\n"
        "theorem named : True := True.intro\n"
        "theorem «with, dot.name» : True := True.intro"
    )
    source.write_text(original, encoding="utf-8")
    for name, printed in (("«named»", "named"), ("«with, dot.name»", "«with, dot.name»")):
        result = LeanChecker(runner=runner, executable=executable).verify(source, name, timeout=10)
        assert result.verified, (version.stdout, result)
        payload, run = reports[-1]
        unrelated, query = list(map(json.loads, run.stdout.splitlines()))
        assert unrelated["fileName"] == "<stdin>" and unrelated["pos"] == {"line": 3, "column": 0}
        assert unrelated["data"] == "'unrelated' depends on axioms: [unrelated]"
        assert query["fileName"] == "<stdin>" and query["pos"] == {"line": payload.count(b"\n"), "column": 0}
        assert query["data"] == f"'{printed}' does not depend on any axioms"
    assert source.read_text(encoding="utf-8") == original
    assert list(tmp_path.iterdir()) == [source]
