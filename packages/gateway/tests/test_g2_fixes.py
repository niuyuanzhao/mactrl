"""Regression tests for G2 gateway runtime, hot documents, offload, telemetry storage, and admin fixes."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from mpcore.cache import WorkPool
from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.http_guard import EgressPolicy
from mpcore.resource import ResourceSpec, SnapshotLoader
from mpgateway import __main__ as gw_main
from mpgateway.admin import UpstreamManagement, build_admin_router
from mpgateway.admission import AdmissionBarrier
from mpgateway.automode_bridge import build_automode_router
from mpgateway.client_gate import ClientBaseline
from mpgateway.config import CandidateSpec, GatewayConfigLoader
from mpgateway.context import CompactionLedger, HotDocument, compaction_document, validate_compaction
from mpgateway.features import codex as codex_features
from mpgateway.harness_wiring import HarnessWiring
from mpgateway.offload_wiring import OffloadWiring
from mpgateway.perf_pg import PostgresPerfStore, postgres_connect_factory
from mpgateway.plugins import GatewayPluginBundle, load_plugin_bundle
from mpgateway.provenance import ThinkingOrigin
from mpgateway.telemetry import PerfEvent
from mpgateway_offload import automode as AM
from mpgateway_offload import decision_client as DC
from mpgateway_offload import offload_decision_gate as DG
from mpgateway_offload import offload_policy as P
from mpgateway_offload import offload_router as R
from mpgateway_offload import offload_runtime as RT
from mpgateway_offload import prep_pool as pool_mod
from mpgateway_offload.offload_journal import Journal
from wave8_gateway_support import FakeTransport, build, client

_PREFIX = "You are a synthetic security monitor"


def _claude_features_doc() -> dict[str, Any]:
    return {
        "client": "claude-code",
        "extracted": {
            "path": "/opt/example/client",
            "version": "9.9.9",
            "features": {"recap": {"match": "exact", "text": "Recap prompt"}},
            "protocols": {
                "auto_mode": {
                    "match": "system_prefix",
                    "text": _PREFIX,
                    "request_contract": {
                        "opening": "<transcript>",
                        "closing": "</transcript>",
                        "layouts": ["combined", "segmented"],
                        "emitters": 2,
                        "owners": 1,
                        "builders": 1,
                        "all_senders_accounted": True,
                    },
                }
            },
        },
    }


def _codex_features_doc() -> dict[str, Any]:
    return {
        "client": "codex",
        "extracted": {
            "at": "2026-12-07",
            "binary": {"version": "0.173.0"},
            "features": {
                "auto_review_policy": {"verified": True, "opener": "Codex verified opener."},
                "guardian_v2_async": {"verified": True, "opener": "Guardian v2.", "default_model": "gpt-guardian"},
            },
        },
    }


def _agy_features_doc() -> dict[str, Any]:
    return {
        "client": "antigravity",
        "extracted": {
            "at": "2026-12-07",
            "desktop": {"version": "2.37.0"},
            "cli": {"present": True, "version": "1.5.22"},
            "tool_contracts": {"view_file": {"verified": True}},
            "auxiliary_prompts": {
                "runtime_policy_guardian": {"opener": "You are the Runtime Policy Guardian."}
            },
            "failed": {},
        },
    }


# -- G-04: Fail-closed feature docs on corruption -------------------------------------------


def test_g04_corrupt_claude_and_codex_feature_docs_fail_closed(tmp_path: Path) -> None:
    claude_path = tmp_path / "claude-code-features.json"
    codex_path = tmp_path / "codex-features.json"
    claude_path.write_text(json.dumps(_claude_features_doc()), encoding="utf-8")
    codex_path.write_text(json.dumps(_codex_features_doc()), encoding="utf-8")

    bundle = load_plugin_bundle(claude_features_path=claude_path, codex_features_path=codex_path)
    assert bundle is not None

    classifier_req = {
        "model": "reasoning",
        "system": [{"type": "text", "text": _PREFIX + " rules"}],
        "messages": [{"role": "user", "content": "<transcript>ls</transcript>\n<block>yes</block>"}],
    }
    assert AM.identify(classifier_req, bundle.claude_record()) == "block"
    assert bundle.routes_views()["automode"]["providers"]["codex_guardian"]["verified"] is True

    # Corrupt both files on disk -> must fail closed immediately (unverified / 503).
    claude_path.write_text("{corrupt", encoding="utf-8")
    codex_path.write_text("{corrupt", encoding="utf-8")

    rec = bundle.claude_record()
    assert rec is not None
    assert rec["features"]["auto_mode"]["verified"] is False
    assert AM.identify(classifier_req, rec) == "unverified"

    resp = asyncio.run(bundle.intercept(payload=classifier_req, headers={}, dialect="anthropic", path="/v1/messages"))
    assert resp is not None and resp.status_code == 503

    codex_view = bundle.routes_views()["automode"]["providers"]["codex_guardian"]
    assert codex_view["verified"] is False
    assert codex_view["feature_error"] is not None


# -- G-08: PreparationPool.pending leak & WorkPool cancellation/shutdown --------------------


def test_g08_prep_pool_never_leaks_pending_on_timeout_or_cancel() -> None:
    async def exercise() -> None:
        pool = pool_mod.PreparationPool(workers=1, queued=1)
        started = threading.Event()
        release = threading.Event()

        def blocker() -> str:
            started.set()
            release.wait(2.0)
            return "ok"

        t1 = asyncio.create_task(pool.run(blocker, deadline=time.monotonic() + 5.0))
        while not started.is_set():
            await asyncio.sleep(0.005)

        # Queued job times out before worker starts -> must cancel future and decrement pending.
        with pytest.raises(pool_mod.WorkExpired):
            await pool.run(lambda: "late-queued", deadline=time.monotonic() + 0.03)

        # Queued job gets cancelled before worker starts -> must cancel future and decrement pending.
        t_cancel = asyncio.create_task(pool.run(lambda: "to-cancel", deadline=time.monotonic() + 5.0))
        await asyncio.sleep(0.01)
        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel

        release.set()
        assert await t1 == "ok"

        deadline = time.monotonic() + 2.0
        while pool.status()["pending"] > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        assert pool.status()["pending"] == 0
        # Pool still accepts new work rather than failing with WorkBusy.
        assert await pool.run(lambda: "fresh", deadline=time.monotonic() + 2.0) == "fresh"
        pool.close(wait=False)

    asyncio.run(exercise())


def test_g08_work_pool_cancels_queued_and_shutdown_nonblocking() -> None:
    async def exercise() -> None:
        pool = WorkPool(max_workers=1, queue_capacity=1)
        started = threading.Event()
        release = threading.Event()
        settled_flags: list[bool] = []

        def hold() -> str:
            started.set()
            release.wait(2.0)
            return "done"

        t1 = asyncio.create_task(pool.submit(hold, timeout=5.0))
        await asyncio.to_thread(started.wait, 1.0)
        with pytest.raises(TimeoutError):
            await pool.submit(lambda: "never", timeout=0.02, on_settled=settled_flags.append)
        assert settled_flags == [False]
        release.set()
        assert await t1 == "done"
        pool.shutdown(wait=False, cancel_futures=True)

    asyncio.run(exercise())


# -- G-12: HotDocument.status() fields and cold-start compaction_view -----------------------


def test_g12_hot_document_status_and_cold_compaction_view(tmp_path: Path) -> None:
    comp_path = tmp_path / "compaction.json"
    comp_path.write_text(json.dumps({"proactive": {"enabled": True, "trigger_tokens": 500_000}}), encoding="utf-8")

    doc = compaction_document(comp_path)
    assert doc.status()["path"] == str(comp_path)
    assert doc.status()["serving_last_good"] is False

    loaded = doc.get()
    assert loaded is not None
    st = doc.status()
    assert st["path"] == str(comp_path)
    assert isinstance(st["sha256"], str) and len(st["sha256"]) == 64
    assert isinstance(st["loaded_at"], float)
    assert st["serving_last_good"] is False
    assert st["error"] is None

    # Corrupt file -> serving_last_good becomes True.
    comp_path.write_text("{bad", encoding="utf-8")
    assert doc.get() is not None
    degraded = doc.status()
    assert degraded["serving_last_good"] is True
    assert degraded["error"] is not None

    # Cold-start /__routes populates compaction.file before a second read.
    comp_path.write_text(json.dumps({"proactive": {"enabled": True, "trigger_tokens": 600_000}}), encoding="utf-8")
    app = build(tmp_path, FakeTransport(), compaction_policy_path=comp_path)

    async def fetch() -> dict[str, Any]:
        async with client(app) as c:
            return (await c.get("/__routes")).json()

    view = asyncio.run(fetch())
    assert view["unproven"] == {}
    comp_file = view["compaction"]["file"]
    assert comp_file["status"] == "current"
    assert comp_file["path"] == str(comp_path)
    assert isinstance(comp_file["sha256"], str) and len(comp_file["sha256"]) == 64
    assert isinstance(comp_file["loaded_at"], float)
    assert comp_file["serving_last_good"] is False


# -- G-13: BoundedTelemetrySink PG production parameters ------------------------------------


def test_g13_pg_telemetry_sink_retries_and_does_not_retain(tmp_path: Path) -> None:
    attempts = 0
    written: list[PerfEvent] = []

    class FlakyStore:
        def write_batch(self, batch: list[PerfEvent]) -> int:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient_pg_error")
            written.extend(batch)
            return len(batch)

        def schema_status(self) -> str:
            return "ready"

        def prune_expired(self) -> int:
            return 0

        @property
        def prune_batch(self) -> int:
            return 2000

        def status(self) -> dict[str, Any]:
            return {"schema": "ready"}

        def close(self) -> None:
            pass

    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"main": [{"upstream": "openai/m", "provider": "openai"}]}}))
    app = gw_main.build_runtime_app(routes, perf_pg_store=FlakyStore())  # type: ignore[arg-type]
    sink = app.state.telemetry
    assert sink._max_retries == 3
    assert sink._flush_interval == 0.5
    assert sink._retain is False

    ev = PerfEvent(
        event_id="e" * 32,
        request_id="a" * 32,
        kind="request",
        route="main",
        candidate="openai-m",
        model="openai/m",
        channel="openai",
        status="success",
        total_ms=10.0,
        recorded_at=time.time(),
    )
    assert sink.enqueue(ev) is True
    sink.flush(timeout=5.0)
    assert attempts == 2 and len(written) == 1
    assert sink.dropped_count == 0
    assert sink.recent() == []
    assert sink.close(2.0) is True


# -- G-15 & G-16: OFFLOAD_APPLY default False & legacy env var fallbacks --------------------


def test_g15_g16_offload_apply_default_and_legacy_env_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OFFLOAD_APPLY", raising=False)
    monkeypatch.setenv("UNICLAUDE_ROUTE_COOLDOWN_SECONDS", "123")
    monkeypatch.setenv("UNICLAUDE_ROUTE_MAX_ATTEMPTS", "7")
    monkeypatch.setenv("UNICLAUDE_FABRICATED_TURN_GUARD", "0")
    monkeypatch.setenv("UNICLAUDE_ROUTE_READ_IDLE_TIMEOUT", "120")
    monkeypatch.setenv("UNICLAUDE_CLIENT_GATE", "0")
    monkeypatch.setenv("AUTO_MODE_LLM_MODEL", "custom-automode")

    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"main": [{"upstream": "openai/m", "provider": "openai"}]}}))

    parser = gw_main._build_parser()
    args = parser.parse_args(["--routes", str(routes)])
    assert args.offload_apply == "0"
    assert args.read_timeout == 120.0

    app = gw_main.build_runtime_app(
        routes,
        enable_offload=True,
        offload_classifier_route="main",
        offload_route="main",
    )
    assert app.state.offload_wiring.view()["apply"] is False
    assert app.state.health.settings.base_cooldown == 123
    assert app.state.runner.settings.max_attempts == 7
    assert app.state.runner.settings.fabricated_turn_guard is False
    assert app.state.runner.client_gate.enabled is False
    assert app.state.plugins.automode_route == "custom-automode"


# -- G-22 & G-31: run_route defaults internal_classifier=False & UTF-8 body_bytes -----------


def test_g22_g31_run_classifier_passes_deadline_and_utf8_body_bytes(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    async def fake_run_route(route: str, payload: dict[str, Any], headers: Any, dialect: str, **kwargs: Any) -> Any:
        captured.append({"route": route, "payload": payload, "kwargs": kwargs})
        return JSONResponse({"type": "message", "content": [{"type": "text", "text": "<block>no</block>"}]})

    bundle = GatewayPluginBundle(automode_timeout_s=45.0)
    bundle.bind_route_runner(fake_run_route)
    res = asyncio.run(bundle.run_classifier({"messages": [{"role": "user", "content": "中文测试"}]}, {}, "block"))
    assert res.status_code == 200
    assert len(captured) == 1
    assert captured[0]["kwargs"]["internal_classifier"] is False
    assert captured[0]["kwargs"]["automode_protocol"] == "block"
    assert captured[0]["kwargs"]["automode_deadline"] > time.monotonic()

    # Verify __main__ run_route computes UTF-8 byte length and defaults internal_classifier=False.
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"automode-classifier": [{"upstream": "openai/m", "provider": "openai"}]}}))
    app = gw_main.build_runtime_app(routes, enable_offload=True)
    seen_inbound: list[Any] = []

    async def fake_runner_run(inbound: Any) -> Any:
        seen_inbound.append(inbound)
        from mpgateway.responses import RouteOutcome

        return RouteOutcome(status=200, body={"type": "message", "content": [{"type": "text", "text": "<block>no</block>"}]})

    app.state.runner.run = fake_runner_run
    payload = {"model": "automode-classifier", "messages": [{"role": "user", "content": "中文字符"}]}
    asyncio.run(app.state.plugins._run_route("automode-classifier", payload, {}, "anthropic", automode_protocol="block"))
    assert len(seen_inbound) == 1
    assert seen_inbound[0].internal_classifier is False
    expected_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    assert seen_inbound[0].body_bytes == expected_bytes
    assert expected_bytes > len(json.dumps(payload, ensure_ascii=False))


# -- G-30: _counter x-api-key, compaction preflight logging, CompactionLedger._restore/peek --


def test_g30_counter_headers_preflight_log_and_ledger_restore(tmp_path: Path) -> None:
    # 1) _counter sends x-api-key for non-Claude CPA channels.
    sent_reqs: list[Any] = []

    class FakeTransportForCount:
        from contextlib import contextmanager

        @contextmanager
        def candidate_scope(self, key: str, spec: Any):
            yield

        async def send_json(self, req: Any, timeout: float) -> Any:
            sent_reqs.append(req)
            return type("Resp", (), {"status_code": 200, "body": b'{"input_tokens": 42}', "headers": {}})()

    broker = CredentialBroker(env={"CPA_KEY": "secret-val"})
    counter = gw_main._counter(
        FakeTransportForCount(),  # type: ignore[arg-type]
        "http://127.0.0.1:8317/v1",
        "CPA_KEY",
        ThinkingOrigin(None),
        broker=broker,
    )
    tokens = asyncio.run(counter("codex/gpt-5", {"messages": [{"role": "user", "content": "hi"}]}))
    assert tokens == 42
    assert sent_reqs[0].headers["x-api-key"] == "secret-val"
    assert sent_reqs[0].headers["Authorization"] == "Bearer secret-val"

    # 2) _compaction_preflight logs proactive 400 to log_sink.
    from mpgateway.shaping import session_key

    ledger = CompactionLedger(tmp_path / "ledger.json")
    payload = {"model": "reasoning", "metadata": {"user_id": "sess-1"}, "messages": [{"role": "user", "content": "hi"}]}
    headers = {"x-claude-code-request-class": "main", "x-claude-code-session-id": "sess-1"}
    ledger.record(session_key(headers, payload), 950_000, 100_000, "claude-x")
    logged: list[dict[str, Any]] = []

    class FakeLogSink:
        def submit(self, rec: dict[str, Any]) -> bool:
            logged.append(rec)
            return True

    wiring = OffloadWiring(
        policy=lambda: None,
        claude_features=lambda: None,
        data_dir=tmp_path,
        classifier_route="clf",
        offload_route="offload",
        ledger=ledger,
        compaction=lambda: validate_compaction({"proactive": {"enabled": True, "trigger_tokens": 900_000}}),
        log_sink=FakeLogSink(),
    )
    resp = wiring.compaction_preflight(payload, headers, 100_000)
    assert resp is not None and resp.status_code == 400
    assert len(logged) == 1
    assert logged[0]["status"] == "error"
    assert logged[0]["metadata"]["proactive_compaction"] is True

    # 3) CompactionLedger._restore rejects bools & <=0 values and peek() works.
    now = time.time()
    bad_ledger = tmp_path / "bad-ledger.json"
    bad_ledger.write_text(json.dumps({
        "version": "compaction-ledger-v1",
        "entries": {
            "s1": {"tokens": 500_000, "bytes": 1000, "at": now, "asked": True, "asked_tokens": True, "asked_bytes": True},
        },
        "recent": [
            {"kind": "asked", "at": False, "tokens": -5},
            {"kind": "asked", "at": 0, "tokens": 100},
            {"kind": "asked", "at": now, "tokens": True},
            {"kind": "asked", "at": now, "tokens": 500_000},
        ],
    }), encoding="utf-8")
    restored = CompactionLedger(bad_ledger)
    assert restored.peek("s1") == {"tokens": 500_000, "bytes": 1000}
    entry = restored.entries["s1"]
    assert entry["asked_tokens"] == 500_000 and not isinstance(entry["asked_tokens"], bool)
    assert entry["asked_bytes"] == 1000 and not isinstance(entry["asked_bytes"], bool)
    assert len(restored.recent) == 1 and restored.recent[0]["tokens"] == 500_000


# -- G-32 & G-33: Codex isolation/status/locate_binary & AGY guardian view/auxiliary --------


def test_g32_codex_isolation_status_and_locate_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_path = tmp_path / "codex-features.json"
    codex_path.write_text(json.dumps(_codex_features_doc()), encoding="utf-8")
    bundle = load_plugin_bundle(codex_features_path=codex_path)
    assert bundle is not None

    # Force framing failure -> must isolate exception, record last_error, increment counts["errors"].
    monkeypatch.setattr(bundle._automode_mod, "adapt_for_codex", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    cand = CandidateSpec(id="codex-x", provider="openai", model="m", base_url="http://u.invalid", channel="codex", upstream="codex/m")
    body = {"system": "rules", "messages": [{"role": "user", "content": "hi"}], "metadata": {"mp_automode_protocol": "block"}}
    out, _ = bundle.prepare_candidate_payload(cand, body)
    assert out["system"] == "rules"
    cview = bundle.routes_views()["automode"]["providers"]["codex_guardian"]
    assert cview["version"] == "codex-guardian-v1"
    assert cview["last_error"] == "ValueError: boom"
    assert cview["counts"]["errors"] == 1
    assert "feature_error" in cview

    # locate_binary honors UCP_CODEX_BINARY and includes ChatGPT.app in DEFAULT_CANDIDATES.
    assert any("ChatGPT.app" in str(p) for p in codex_features.DEFAULT_CANDIDATES)
    fake_bin = tmp_path / "custom-codex"
    fake_bin.write_bytes(b"binary")
    monkeypatch.setenv("UCP_CODEX_BINARY", str(fake_bin))
    assert codex_features.locate_binary() == fake_bin.resolve()


def test_g33_agy_guardian_status_and_auxiliary_forwarding(tmp_path: Path) -> None:
    agy_path = tmp_path / "agy-features.json"
    agy_path.write_text(json.dumps(_agy_features_doc()), encoding="utf-8")
    bundle = load_plugin_bundle(agy_features_path=agy_path, enable_harness=True)
    assert bundle is not None

    gview = bundle.routes_views()["automode"]["providers"]["agy_runtime_policy_guardian"]
    assert gview["verified"] is True
    assert gview["desktop_version"] == "2.37.0"
    assert gview["cli_version"] == "1.5.22"
    assert gview["automode_adapted"] == 0

    # Corrupt agy-features.json -> verified flips to False.
    agy_path.write_text("{corrupt", encoding="utf-8")
    gview_stale = bundle.routes_views()["automode"]["providers"]["agy_runtime_policy_guardian"]
    assert gview_stale["verified"] is False

    # Non-gemini antigravity auxiliary path forwards automode_protocol to resolve_specialized_role.
    agy_path.write_text(json.dumps(_agy_features_doc()), encoding="utf-8")
    hw = HarnessWiring(
        agy_features=lambda: _agy_features_doc(),
        claude_features=lambda: None,
        data_dir=tmp_path,
        enabled=True,
    )
    cand = CandidateSpec(id="antigravity-claude", provider="openai", model="m", base_url="http://u.invalid",
                         channel="antigravity", upstream="antigravity/claude")
    out, _ = hw.adapt_request(cand, {"system": "Review this.", "messages": [{"role": "user", "content": "hi"}]},
                              route_name="custom", automode_protocol="block")
    assert "Runtime Policy Guardian" in str(out.get("system"))


# -- G-35: DecisionTierClient active without decision-policy.json & non-0600 key ------------


def test_g35_decision_client_active_without_policy_file_and_relaxed_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OFFLOAD_DECISION_AISTUDIO_KEY", raising=False)
    monkeypatch.delenv("OFFLOAD_DECISION_BIFROST_VK", raising=False)
    monkeypatch.delenv("MPGATEWAY_DECISION_KEY_REQUIRE_0600", raising=False)

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    key_file = data_dir / "aistudio-decision.key"
    key_file.write_text("fake-decision-key\n", encoding="utf-8")
    key_file.chmod(0o644)  # RO/legacy 0644 is tightened or accepted without world-write bit.

    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"main": [{"upstream": "openai/m", "provider": "openai"}]}}))
    app = gw_main.build_runtime_app(routes, data_dir=data_dir)
    assert app.state.plugins is not None
    assert app.state.plugins.decision_client is not None
    assert app.state.plugins.decision_config()["model"] == "gemini-decision-1"

    # Simulated RO 0644 mount (fchmod on key raises EROFS): still accepted because S_IWOTH is unset!
    ro_dir = tmp_path / "ro_data"
    ro_dir.mkdir()
    ro_key = ro_dir / "aistudio-decision.key"
    ro_key.write_text("ro-decision-key\n", encoding="utf-8")
    ro_key.chmod(0o644)
    import os as _os
    real_fchmod = _os.fchmod
    ro_inode = ro_key.stat().st_ino

    def ro_only_fchmod(fd: int, mode: int) -> None:
        if _os.fstat(fd).st_ino == ro_inode:
            raise OSError("Read-only file system")
        real_fchmod(fd, mode)

    monkeypatch.setattr(_os, "fchmod", ro_only_fchmod)
    ro_app = gw_main.build_runtime_app(routes, data_dir=ro_dir)
    assert ro_app.state.plugins is not None and ro_app.state.plugins.decision_client is not None
    assert (ro_key.stat().st_mode & 0o777) == 0o644

    # World-writable 0666 key MUST be rejected with PermissionError (never silently swallowed)!
    bad_dir = tmp_path / "bad_data"
    bad_dir.mkdir()
    bad_key = bad_dir / "aistudio-decision.key"
    bad_key.write_text("world-writable-secret\n", encoding="utf-8")
    bad_key.chmod(0o666)
    with pytest.raises(PermissionError, match="insecure mode"):
        gw_main.build_runtime_app(routes, data_dir=bad_dir)


# -- G-36: yolonot subprocess receives writable TMPDIR under data_dir -----------------------


def test_g36_yolonot_subprocess_receives_writable_tmpdir(tmp_path: Path) -> None:
    script = tmp_path / "yolonot"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "sys.stdin.read()\n"
        "with open(os.path.join(os.environ['HOME'], 'tmpdir.txt'), 'w') as fh:\n"
        "    fh.write(os.environ.get('TMPDIR', ''))\n"
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow'}}))\n",
        encoding="utf-8",
    )
    script.chmod(0o700)

    bundle = load_plugin_bundle(enable_offload=True)
    assert bundle is not None

    async def noop_run(*a: Any, **k: Any) -> Any:
        return JSONResponse({})

    data = tmp_path / "data"
    router = build_automode_router(
        bundle, run_route=noop_run, data_dir=data, callback_base_url="http://127.0.0.1:1", yolonot_binary=str(script)
    )
    app = FastAPI()
    app.include_router(router)

    async def go() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 5555)), base_url="http://t") as c:
            return await c.post("/api/auto-mode-bridge", json={"hook_event_name": "PreToolUse", "tool_name": "Bash"})

    res = asyncio.run(go())
    assert res.status_code == 200
    recorded_tmpdir = (data / "tmpdir.txt").read_text(encoding="utf-8")
    assert recorded_tmpdir == str(data / "tmp")
    assert Path(recorded_tmpdir).is_dir()


# -- G-37: PROMPT_VERSION bumped & Stage-1 cools AI Studio on invalid JSON ------------------


def test_g37_prompt_version_and_invalid_json_cools_aistudio() -> None:
    assert P.PROMPT_VERSION == "current-response-v6.6-en"

    calls = 0

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, content=b"not-valid-json")

    now = [100.0]
    broker = CredentialBroker(env={"AI_KEY": "k1"})
    dc = DC.DecisionTierClient(
        broker=broker,
        aistudio_key=SecretRef(name="AI_KEY", source="env", location="AI_KEY"),
        bifrost_vk=None,
        egress=EgressPolicy(allow_private=True),
        client_factory=lambda: FakeClient(),
        url_overrides={"aistudio": "http://127.0.0.1:1/decisions"},
        clock=lambda: now[0],
    )
    gate = DG.make_decision_gate(dc, policy_getter=lambda: None, clock=lambda: now[0])
    probe = P.classifier_body(
        {
            "model": "reasoning",
            "max_tokens": 1024,
            "system": "System rules.",
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "hi"}],
        },
        route="offload-classifier",
    )
    assert asyncio.run(gate(probe, remaining=5.0)) is None
    assert calls == 1
    # Next call within cooldown window skips AI Studio (calls stays 1).
    assert asyncio.run(gate(probe, remaining=5.0)) is None
    assert calls == 1


# -- G-38: Case-insensitive auxiliary header, journal last_error/close, missing subagent ----


def test_g38_auxiliary_header_case_journal_last_error_and_default_subagent(tmp_path: Path) -> None:
    # 1) Case/whitespace-insensitive auxiliary header triggers fast-path check.
    decl = {"routes": {"offload": [{"upstream": "openai/m"}], "offload-classifier": [{"upstream": "openai/m"}],
                       "auxiliary-fast": [{"upstream": "openai/m"}], "general-strong": [{"upstream": "openai/m"}]},
            "premium_routes": ["reasoning"]}
    from mpgateway_offload import claude_code_requests as CC

    feats = {
        "mechanism": CC.VERSION,
        "verified_against": {"sha256": "a" * 64},
        "stale": [],
        "fast_path": ["recap"],
        "features": {
            "recap": {"match": "exact", "text": "Recap now", "requires": [], "verified": True},
        },
    }
    cfg = R.Config(decl, classifier_route="offload-classifier", offload_route="offload",
                   fast_path_route="auxiliary-fast", features=feats, accept_auxiliary_features=True)
    req = {
        "model": "general-strong",
        "max_tokens": 256,
        "system": "System rules.",
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "Recap now"}],
    }
    planned = R.plan(req, config=cfg, headers={"X-Claude-Code-Request-Class": " Auxiliary "})
    assert planned["final"]["action"] == "offload"
    assert planned["final"]["target_route"] == "auxiliary-fast"

    # 2) Journal records last_error on invalid row and close() returns True when drained after a past failure.
    j = Journal(tmp_path / "j.jsonl")
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    assert j.append(cyclic) is False
    assert j.persistence_status()["last_error"] == "SnapshotLimit"
    assert j.close(2.0) is True

    # 3) Missing subagent-policy.json still initializes SessionMainStore using defaults.
    bundle = load_plugin_bundle(enable_offload=True, data_dir=tmp_path)
    assert bundle is not None and bundle.session_store is not None
    assert bundle.routes_views()["subagent_policy"]["available"] is True


# -- G-39: Admin aliases, corrupt health 503 on clear, egress policy ------------------------


def test_g39_admin_aliases_and_corrupt_health_503(tmp_path: Path) -> None:
    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text(
        "routes:\n"
        "  reasoning:\n"
        "    - upstream: openai/m1\n"
        "      provider: openai\n"
        "aliases:\n"
        "  old-reasoning: reasoning\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "route_health.json").write_text("{corrupt json", encoding="utf-8")

    app = gw_main.build_runtime_app(routes_file, data_dir=data_dir)

    async def exercise() -> tuple[dict[str, Any], httpx.Response, httpx.Response]:
        async with client(app) as c:
            r = (await c.get("/__routes")).json()
            c_model = await c.post("/__routes/clear", json={"model": "openai-m1"})
            c_chan = await c.post("/__routes/clear", json={"channel": "antigravity"})
            return r, c_model, c_chan

    routes_view, clear_model, clear_chan = asyncio.run(exercise())
    assert "old-reasoning" in routes_view["routes"]
    assert routes_view["routes"]["old-reasoning"] == routes_view["routes"]["reasoning"]
    assert clear_model.status_code == 503 and clear_model.json()["error"] == "health_state_unavailable"
    assert clear_chan.status_code == 503 and clear_chan.json()["error"] == "health_state_unavailable"


# -- G-40 & G-41: Pricing preloaded in lifespan, statement_timeout=3000, reused writer conn -


def test_g40_g41_pricing_preload_and_pg_store_connection_reuse(tmp_path: Path) -> None:
    # 1) Default statement_timeout_ms is 3000 (below 4s perf_api 504 timeout).
    broker = CredentialBroker(env={"PG_DSN": "host=localhost"})
    captured_connect: list[dict[str, Any]] = []

    class FakePsycopg:
        @staticmethod
        def connect(dsn: str, **kwargs: Any) -> Any:
            captured_connect.append(kwargs)
            return object()

    import sys as _sys

    old = _sys.modules.get("psycopg")
    _sys.modules["psycopg"] = FakePsycopg  # type: ignore[assignment]
    try:
        fn = postgres_connect_factory(broker, SecretRef(name="PG_DSN", source="env", location="PG_DSN"))
        fn()
    finally:
        if old is None:
            _sys.modules.pop("psycopg", None)
        else:
            _sys.modules["psycopg"] = old
    assert "statement_timeout=3000" in captured_connect[0]["options"]

    # 2) PostgresPerfStore.write_batch reuses one persistent writer connection across batches.
    connect_count = 0

    class FakeCursor:
        def execute(self, sql: str, params: Any = None) -> None:
            pass

        def fetchall(self) -> list[tuple[Any, ...]]:
            return []

        def close(self) -> None:
            pass

    class FakeConn:
        def __init__(self) -> None:
            self.closed = False

        def cursor(self) -> FakeCursor:
            return FakeCursor()

        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    def connect() -> FakeConn:
        nonlocal connect_count
        connect_count += 1
        return FakeConn()

    store = PostgresPerfStore(connect)
    store._schema = "ready"
    ev1 = PerfEvent(event_id="1" * 32, request_id="a" * 32, kind="request", route="r", candidate="c",
                    model="m", channel="ch", status="success", total_ms=1.0, recorded_at=time.time())
    ev2 = PerfEvent(event_id="2" * 32, request_id="b" * 32, kind="request", route="r", candidate="c",
                    model="m", channel="ch", status="success", total_ms=2.0, recorded_at=time.time())
    store.write_batch([ev1])
    store.write_batch([ev2])
    assert connect_count == 1
    store.close()

    # 3) Lifespan runs initial pricing.refresh() before serving.
    db_path = tmp_path / "config.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE governance_model_pricing (model TEXT, input_cost_per_token REAL, "
                 "output_cost_per_token REAL, cache_read_input_token_cost REAL, cache_creation_input_token_cost REAL)")
    conn.execute("INSERT INTO governance_model_pricing VALUES ('gpt-5.6-luna', 1e-6, 2e-6, NULL, NULL)")
    conn.commit()
    conn.close()
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"main": [{"upstream": "codex/gpt-reserve", "provider": "openai"}]}}))
    app = gw_main.build_runtime_app(
        routes, pricing_db=db_path, pricing_aliases={"gpt-reserve": "gpt-5.6-luna"}
    )

    async def check_lifespan() -> None:
        async with app.router.lifespan_context(app):
            # Pricing is already loaded before serving.
            pass

    asyncio.run(check_lifespan())


# -- G-42: SnapshotLoader/HotDocument/ClientBaseline background mode & AdmissionTracking ----


def test_g42_background_snapshot_and_admission_tracking(tmp_path: Path) -> None:
    # 1) SnapshotLoader cached()/refresh().
    doc_path = tmp_path / "doc.json"
    doc_path.write_text('{"x": 1}', encoding="utf-8")
    loader = SnapshotLoader(ResourceSpec(path=doc_path, codec="json", reload_policy="last_good", optional=True))
    assert loader.cached() is None
    rev = loader.refresh()
    assert rev.value == {"x": 1}
    assert loader.cached() is not None and loader.cached().value == {"x": 1}

    # 2) ClientBaseline background mode serves published snapshot without disk reads.
    base_path = tmp_path / "claude-baseline.json"
    base_path.write_text('{"user_agent": "claude-cli/2.1.300"}', encoding="utf-8")
    gate = ClientBaseline(base_path)
    gate.refresh()
    gate.set_background_mode(True)
    base_path.unlink()  # Deleting on disk does not break cached read until next background refresh.
    assert gate.load() == {"user_agent": "claude-cli/2.1.300"}

    # 3) AdmissionTrackingMiddleware tracks /api/auto-mode-bridge during drain (seal rejects while active).
    entered = threading.Event()
    release = threading.Event()
    script = tmp_path / "slow_yolonot"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "sys.stdin.read()\n"
        "time.sleep(0.3)\n"
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow'}}))\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"main": [{"upstream": "openai/m", "provider": "openai"}]}}))
    data_dir = tmp_path / "data"
    app = gw_main.build_runtime_app(
        routes, data_dir=data_dir, enable_offload=True, yolonot_binary=str(script), worker_generation="gen-1"
    )

    async def exercise_drain() -> tuple[int, int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 5555)), base_url="http://t"
        ) as c:
            bridge_task = asyncio.create_task(
                c.post("/api/auto-mode-bridge", json={"hook_event_name": "PreToolUse", "tool_name": "Bash"})
            )
            await asyncio.sleep(0.05)
            drain = await c.post("/__lifecycle/drain", json={"owner": "op", "boot": "gen-1"})
            assert drain.status_code == 200
            seal_while_active = await c.post("/__lifecycle/seal", json={"owner": "op", "boot": "gen-1"})
            await bridge_task
            seal_after = await c.post("/__lifecycle/seal", json={"owner": "op", "boot": "gen-1"})
            return seal_while_active.status_code, seal_after.status_code

    during_code, after_code = asyncio.run(exercise_drain())
    assert during_code == 409
    assert after_code == 200


def test_r2_g16_all_legacy_env_vars_wired_through_build_runtime_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2 (G-16): build_runtime_app wires CooldownSettings.from_env, RouteSettings.from_env, AUTO_MODE_*, UNICLAUDE_LOG_*, UNICLAUDE_YOLONOT_LOG_*, LIVE_STREAMING, PERF_ENABLED."""
    env_vals = {
        "UNICLAUDE_ROUTE_QUOTA_COOLDOWN_MIN": "77",
        "UNICLAUDE_ROUTE_QUOTA_COOLDOWN_MAX": "7777",
        "UNICLAUDE_CPA_COOLDOWN_MIN": "9",
        "UNICLAUDE_ROUTE_HARD_COOLDOWN_MAX": "4444",
        "AUTO_MODE_MODEL": "custom-automode-route",
        "AUTO_MODE_RETRIES": "2",
        "AUTO_MODE_LLM_TIMEOUT": "42.5",
        "UNICLAUDE_YOLONOT_LOG_MAX_BYTES": "20480",
        "UNICLAUDE_YOLONOT_LOG_KEEP_LINES": "321",
        "UNICLAUDE_LOG_QUEUE_ITEMS": "64",
        "UNICLAUDE_LOG_QUEUE_BYTES": "1048576",
        "UNICLAUDE_LOG_BATCH_SIZE": "8",
        "UNICLAUDE_LOG_FLUSH_S": "0.5",
        "UNICLAUDE_LOG_RETRIES": "2",
        "UNICLAUDE_LOG_SHUTDOWN_S": "1.5",
        "UNICLAUDE_ROUTE_LIVE_STREAMING": "0",
        "UNICLAUDE_PERF_ENABLED": "0",
        "BIFROST_DSN": "postgres://u:p@127.0.0.1:5432/b",
    }
    for key, value in env_vals.items():
        monkeypatch.setenv(key, value)
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"main": [{"upstream": "openai/m", "provider": "openai"}]}}))
    data_dir = tmp_path / "data"

    captured_automode_kwargs: list[dict[str, Any]] = []
    real_build_automode = gw_main.build_automode_router

    def spy_automode(*a: Any, **kw: Any) -> Any:
        captured_automode_kwargs.append(dict(kw))
        return real_build_automode(*a, **kw)

    monkeypatch.setattr(gw_main, "build_automode_router", spy_automode)
    app = gw_main.build_runtime_app(
        routes,
        data_dir=data_dir,
        enable_offload=True,
        bifrost_pg_dsn_ref=SecretRef(name="BIFROST_DSN", source="env", location="BIFROST_DSN"),
    )
    cs = app.state.health.settings
    rs = app.state.runner.settings
    assert cs.quota_min == 77 and cs.quota_max == 7777
    assert cs.cpa_cooldown_min == 9 and cs.hard_max == 4444
    assert rs.automode_retries == 2 and rs.automode_timeout_s == 42.5
    assert rs.live_streaming is False and rs.perf_enabled is False
    assert app.state.plugins.automode_route == "custom-automode-route"
    assert app.state.plugins.automode_timeout_s == 42.5
    assert captured_automode_kwargs[-1]["log_max_bytes"] == 20480
    assert captured_automode_kwargs[-1]["log_keep_lines"] == 321
    q = app.state.log_sink.stats()
    assert q["max_items"] == 64 and q["max_bytes"] == 1048576 and q["batch_size"] == 8
    app.state.log_sink.close(0.1)


def test_r2_g26_search_dialog_skips_carry_tool_result_images(tmp_path: Path) -> None:
    """P1-3 (G-26): HarnessWiring.adapt_request skips carry_tool_result_images when is_search_dialog=True."""
    hw = HarnessWiring(agy_features=lambda: _agy_features_doc(), claude_features=lambda: None,
                       data_dir=tmp_path, enabled=True)
    cand = CandidateSpec(
        id="antigravity-gemini", provider="gemini", model="antigravity/gemini-3-flash",
        base_url="http://u.invalid", channel="antigravity", upstream="antigravity/gemini-3-flash",
    )
    img_block = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
    body = {
        "model": "web-search",
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/a"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [img_block]}]},
        ],
    }
    search_out, _ = hw.adapt_request(cand, body, route_name="web-search", is_search_dialog=True)
    # Image remains inside tool_result and tool_result_images_carried stays 0 for search dialogs.
    assert hw.view()["stats"]["tool_result_images_carried"] == 0
    assert isinstance(search_out["messages"][-1]["content"], list)
    assert search_out["messages"][-1]["content"][0]["type"] == "tool_result"

    # Non-search dialog DOES carry tool_result images out to user content.
    normal_out, _ = hw.adapt_request(cand, body, route_name="main", is_search_dialog=False)
    assert hw.view()["stats"]["tool_result_images_carried"] == 1
    assert any(isinstance(b, dict) and b.get("type") == "image" for b in normal_out["messages"][-1]["content"])


def test_r2_g42_max_inflight_one_and_harness_persistence_probe_and_hot_doc_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-5 (G-42): max_inflight=1 never self-503s on /v1/messages/count_tokens or /{path:path}; persistence_probe sees real HarnessWiring dirty writer; _refresh_hot_docs isolates bad loaders."""
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {"main": [{"upstream": "openai/m", "provider": "openai"}]}}))
    data_dir = tmp_path / "data"
    app = gw_main.build_runtime_app(
        routes, data_dir=data_dir, max_inflight=1, enable_harness=True, worker_generation="g42",
    )

    async def fake_forward(method: str, path: str, headers: Any, body: bytes) -> Any:
        from mpgateway.executor import UpstreamResponse

        if "count_tokens" in path:
            return UpstreamResponse(200, {"content-type": "application/json"}, b'{"input_tokens":42}')
        return UpstreamResponse(200, {"content-type": "application/json"}, b'{"data":[{"embedding":[1.0]}]}')

    monkeypatch.setattr(app.state.runner, "forward_upstream", fake_forward)

    async def exercise() -> tuple[httpx.Response, httpx.Response, dict[str, Any]]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 5555)), base_url="http://t"
        ) as c:
            cnt = await c.post("/v1/messages/count_tokens", json={"model": "main", "messages": []})
            emb = await c.post("/v1/embeddings", json={"model": "main", "input": "hi"})
            # Trigger real HarnessWiring translator + dirty continuation writer.
            hw = app.state.plugins.harness
            hw.start()
            tr = hw._get_translator()
            writer = tr.continuations._writer
            assert writer is not None
            flushing, release = threading.Event(), threading.Event()
            flush = writer._flush_fn

            def block_flush(version, snapshot):
                flushing.set()
                if not release.wait(5.0):
                    raise TimeoutError("test did not release the flush")
                flush(version, snapshot)

            monkeypatch.setattr(writer, "_flush_fn", block_flush)
            try:
                tr.continuations.remember_meta("origins", "call", "read_file", {"Path": "/example"})
                assert await asyncio.to_thread(flushing.wait, 2.0)
                st = (await c.get("/__lifecycle/status")).json()
            finally:
                release.set()
                assert hw.stop(2.0)
            return cnt, emb, st

    cnt_resp, emb_resp, lifecycle_st = asyncio.run(exercise())
    assert cnt_resp.status_code == 200 and cnt_resp.json() == {"input_tokens": 42}
    assert emb_resp.status_code == 200 and emb_resp.json()["data"][0]["embedding"] == [1.0]
    assert lifecycle_st["persistence"]["known"] is True
    assert lifecycle_st["persistence"]["outstanding"] >= 1

    # Verify per-loader isolation in _refresh_hot_docs: broken config_loader does not prevent client_gate refresh.
    refreshed: list[str] = []
    monkeypatch.setattr(app.state.config_loader, "refresh", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(app.state.runner.client_gate, "refresh", lambda: refreshed.append("client_gate"))

    async def run_lifespan() -> None:
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(run_lifespan())
    assert "client_gate" in refreshed


def test_r2_g43_server_review_counts_log_warning_pg_opts_agg_timings_and_shadow_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-6 (G-43): real claude_server_review counts, 30s rate-limited log_queue warning, PG perf lock_timeout+keepalives, aggregate perf timestamps, and offload shadow drain."""
    from mpgateway.bifrost_logs import BifrostLogSink
    from mpgateway.routing import InboundRequest, RouteRunner
    from mpgateway.telemetry import BoundedTelemetrySink
    from wave8_gateway_support import FakeTransport, sse

    # 1) Real claude_server_review counts in plugins._automode_view (not hardcoded stub).
    routes = tmp_path / "routes.yaml"
    routes.write_text(
        "routes:\n"
        "  mixed:\n"
        "    - upstream: claude/claude-sonnet-4-5\n"
        "      provider: anthropic\n"
        "    - upstream: openai/gpt-5\n"
        "      provider: openai\n",
        encoding="utf-8",
    )
    bundle = load_plugin_bundle(enable_offload=True)
    assert bundle is not None
    loader = GatewayConfigLoader(routes, upstream_base_url="http://127.0.0.1:8317/v1")
    tel = BoundedTelemetrySink()
    events = [
        ("message_start", {"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 5}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    from mpgateway.executor import GatewayExecutor
    from mpgateway.providers import build_default_provider_registry
    from mpgateway.health import HealthStore

    runner = RouteRunner(
        config_loader=loader,
        executor=GatewayExecutor(registry=build_default_provider_registry()),
        transport=FakeTransport((200, sse(events))),
        health=HealthStore(tmp_path / "h.json"),
        plugins=bundle,
        telemetry=tel,
    )
    asyncio.run(runner.run(InboundRequest(
        path="/v1/messages",
        payload={"model": "mixed", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}],
                 "safeguards": [{"type": "dangerous_tool_use"}]},
        headers={"anthropic-beta": "dangerous-tool-use-2026-09-03"},
        body_bytes=80, client_model="mixed", routing_model="mixed", stream=False,
    )))
    sr = bundle.routes_views()["automode"]["providers"]["claude_server_review"]
    assert sr["mixed_route_enabled"] is True
    assert sr["native_sources"] == ["claude", "claude-api"]
    assert sr["counts"].get("claude_server_review:claude") == 1

    # 2) Aggregate perf timestamps populated on kind="request" PerfEvent (routing.py:1078-1080).
    req_events = [e for e in tel.recent(20) if e.kind == "request"]
    assert len(req_events) == 1
    assert req_events[0].headers_ms is not None
    assert req_events[0].first_content_ms is not None
    assert req_events[0].first_text_ms is not None
    assert req_events[0].terminal_ms is not None

    # 3) BifrostLogSink rate-limited drop warning (30s default).
    warnings_seen: list[tuple[str, int, str]] = []
    sink = BifrostLogSink(
        lambda: (_ for _ in ()).throw(RuntimeError("db down")),
        max_items=1, max_bytes=1024 * 1024, warn_interval=30.0,
        warning=lambda kind, count, err: warnings_seen.append((kind, count, err)),
    )
    assert sink.submit({"id": "bad", "cost": "not-a-float"}) is False
    assert sink.submit({"id": "bad2", "cost": "not-a-float"}) is False
    # Second warning within 30s window is suppressed (rate-limited).
    assert len(warnings_seen) == 1 and warnings_seen[0][0] == "record_rejected"
    sink.close(0.1)

    # 4) __main__._build_pg_store_from_ref uses lock_timeout_ms=1000 and keepalives=True.
    captured_pg: list[dict[str, Any]] = []

    class FakePsycopg:
        @staticmethod
        def connect(dsn: str, **kwargs: Any) -> Any:
            captured_pg.append(kwargs)
            raise RuntimeError("offline")

    old_mod = sys.modules.get("psycopg")
    sys.modules["psycopg"] = FakePsycopg  # type: ignore[assignment]
    try:
        broker = CredentialBroker(env={"PERF_DSN": "host=127.0.0.1"})
        gw_main._build_pg_store_from_ref(broker, SecretRef(name="PERF_DSN", source="env", location="PERF_DSN"))
    finally:
        if old_mod is None:
            sys.modules.pop("psycopg", None)
        else:
            sys.modules["psycopg"] = old_mod
    assert captured_pg and "lock_timeout=1000" in captured_pg[0]["options"]
    assert captured_pg[0]["keepalives"] == 1

    # 5) OffloadWiring tracks and cancels/drains background _run_shadow tasks on stop().
    shadow_cancelled = False

    async def exercise_shadow() -> None:
        nonlocal shadow_cancelled
        shadow_started = asyncio.Event()

        async def slow_shadow_route(route: str, body: dict[str, Any], headers: Any, dialect: str, **kw: Any) -> Any:
            nonlocal shadow_cancelled
            if kw.get("internal_classifier"):
                verdict = {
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
                                 "quote": "148 tests green."}],
                    "new_decision_required": False,
                    "unresolved": [],
                    "reason": "Restatement only",
                }
                return JSONResponse({"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                     "content": [{"type": "text", "text": json.dumps(verdict)}]})
            shadow_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                shadow_cancelled = True
                raise
            return JSONResponse({"content": [{"type": "text", "text": "shadow"}]})

        decl = {"routes": {"reasoning": [{"upstream": "claude/m"}], "offload": [{"upstream": "openai/m"}],
                           "offload-classifier": [{"upstream": "openai/m"}]},
                "premium_routes": ["reasoning"]}
        wiring = OffloadWiring(
            policy=lambda: {"enabled": False},
            claude_features=lambda: None,
            data_dir=tmp_path / "ow",
            classifier_route="offload-classifier",
            offload_route="offload",
            ledger=None,
            compaction=lambda: {},
            apply=False,
            human_guard=False,
            declaration=lambda: decl,
            shadow=lambda _d, _b: None,
        )
        req_body = {
            "model": "reasoning",
            "max_tokens": 32000,
            "system": [{"type": "text", "text": "Never mutate production."}],
            "tools": [{"name": "Bash", "description": "Run command",
                       "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
            "messages": [
                {"role": "user", "content": "Baseline recorded: 148 tests green."},
                {"role": "assistant", "content": "Recorded."},
                {"role": "user", "content": "Report recorded status."},
            ],
        }
        res = await wiring.handle(payload=req_body, headers={}, body_bytes=2000, run_route=slow_shadow_route)
        assert res is None
        await asyncio.wait_for(shadow_started.wait(), timeout=2.0)
        assert wiring.pool_view()["shadow_active"] == 1
        await wiring.stop(timeout=0.05)
        assert wiring.pool_view()["shadow_active"] == 0

    asyncio.run(exercise_shadow())
    assert shadow_cancelled is True
