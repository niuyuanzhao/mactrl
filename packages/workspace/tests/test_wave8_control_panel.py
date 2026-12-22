"""Wave 8 control-panel backends: gateway admin round-trips, in-place policy files, Claude settings/MCP."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest
from tornado import web
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
import yaml

from mpcore.process import ProcessResult
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel import (
    ControlPanelBundle,
    ControlPanelOverrides,
    build_control_panel_service,
)
from mpworkspace.control_panel.policies import PolicyValidators
from mpworkspace.control_panel.settings import ControlPanelSettings
from mpworkspace.control_panel.validators import (
    PolicyInvalid,
    PolicyUnavailable,
    gateway_policy_validator,
    gateway_routes_validator,
    searxng_rag_policy_validator,
)

_FETCH = {"Sec-Fetch-Site": "same-origin"}
_TIMEOUT = 10.0
_NOW = 1_000_000.0
_ROUTES_YAML = """\
routes:
  reasoning:
  - upstream: antigravity/model-a(high)
    provider: anthropic
    image: false
    efforts: {low: low, medium: medium, high: high, xhigh: xhigh, max: max}
  - upstream: aistudio/model-b
    provider: gemini
    image: true
    efforts: {low: 1024, medium: 4096, high: 8192, xhigh: 16384, max: 32768}
  fast:
  - upstream: openai/model-c
    provider: openai
    image: false
    efforts: {low: low, medium: low, high: medium, xhigh: high, max: high}
"""


def _routes_doc() -> dict[str, Any]:
    return {
        "routes": {
            "reasoning": [
                {"model": "cand-a", "order": 1, "provider": "anthropic", "channel": "chan-a", "secret": "x"},
                {"model": "cand-b", "order": 2, "provider": "gemini", "channel": "chan-b"},
            ],
            "fast": [{"model": "cand-c", "order": 1, "provider": "openai"}],
        },
        "cooldowns": {"cand-b": _NOW + 120.4},
        "cooldown_seconds": 300,
        "channel_breakers": {"chan-a": {"reason": "quota", "remaining_seconds": 41.2}, "chan-z": {"until": _NOW + 9}},
        "context": {"candidates": {"cand-a": {"upstream": "antigravity/model-a", "input_budget": 100000}},
                    "files": {"overrides": {"sha256": "abc"}}},
        "compaction": {"available": True, "file": {"sha256": "live"}, "ledger": {"sessions": 2},
                       "request_classes": {"main": 3}},
        "decision_policy": {"status": "current"},
        "subagent_policy": {"status": "current"},
    }


class FakeGateway:
    """Loopback stand-in for the gateway admin surface and the Bifrost dashboard API."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any, dict[str, str]]] = []
        self.routes_doc = _routes_doc()
        self.perf_mode = "ok"
        self.catalog_status = 200
        self.down_paths: set[str] = set()

    def app(self) -> web.Application:
        gw = self

        class Handler(web.RequestHandler):
            def _record(self) -> Any:
                body = json.loads(self.request.body) if self.request.body else None
                gw.requests.append((self.request.method, self.request.uri, body, dict(self.request.headers)))
                return body

            def get(self, path: str) -> None:
                self._record()
                if path in gw.down_paths:
                    self.set_status(500)
                    self.finish("down")
                    return
                if path == "__routes":
                    self.finish(gw.routes_doc)
                elif path == "__cpa/cooldowns":
                    self.finish({"available": True, "unknown_channels": ["CHAN-B"], "by_candidate": {
                        "cand-a": [{"scope": "model", "label": "L", "model_key": "mk", "reason": "r",
                                    "remaining_seconds": 9.5, "credential_index": 4},
                                   {"scope": "account", "label": "dropped"}]}})
                elif path == "__catalog":
                    self.set_status(gw.catalog_status)
                    self.finish({"models": ["m-1", "m-2"], "cpa": {"ok": True}})
                elif path == "__perf":
                    if gw.perf_mode == "busy":
                        self.set_status(503)
                        self.set_header("Retry-After", "7")
                        self.finish({"available": False, "error": "busy"})
                        return
                    self.finish({
                        "available": True, "window": "1h", "kind": "request", "since": 1, "until": 2,
                        "recording_since": 0, "internal": "hidden",
                        "summary": {"samples": 3, "success": 3, "metrics": {
                            "total_ms": {"n": 3, "p50": 10, "p90": 20, "p95": 30, "raw": [1, 2]}}, "x": {"y": 1}},
                        "groups": [{"channel": "c", "route": "r", "candidate": "k", "model": "m", "samples": 1,
                                    "metrics": {}, "prompt": "leak"}],
                        "rows": [{"id": 1, "request_id": "q", "status": "ok", "total_ms": 5, "prompt": "leak"}],
                        "queue": {"depth": 0, "secret": 1},
                    })
                elif path == "api/logs/dashboard":
                    if self.request.headers.get("X-Bifrost-Setup-Token") != "bf-setup-token-1":
                        self.set_status(403)
                        self.finish({"error": "setup token required"})
                        return
                    start = self.get_query_argument("start_time")
                    end = self.get_query_argument("end_time")
                    bucket = {"timestamp": start, "tokens_per_second": 1.5, "total_completion_tokens": 10,
                              "total_requests": 2}
                    lat = {"timestamp": start, "avg_latency": 1.0, "p90_latency": 2.0, "p95_latency": 2.5,
                           "p99_latency": 3.0, "total_requests": 2}
                    self.finish({"meta": {"start_time": start, "end_time": end, "bucket_size_seconds": 600},
                                 "overview": {"throughput": {"bucket_size_seconds": 600, "buckets": [bucket]},
                                              "latency": {"bucket_size_seconds": 600, "buckets": [lat]}}})
                else:
                    self.set_status(404)
                    self.finish({"error": "nope"})

            def post(self, path: str) -> None:
                body = self._record()
                if path == "__routes/clear":
                    cleared = body.get("models") or ([body["model"]] if "model" in body else ["*"])
                    self.finish({"ok": True, "cleared": cleared, "released_channels": [],
                                 "still_channel_blocked": [], "debug": "x"})
                else:
                    self.set_status(404)
                    self.finish({})

        return web.Application([(r"/(.*)", Handler)])


@asynccontextmanager
async def _serve(app: web.Application) -> AsyncIterator[str]:
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    try:
        yield f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    finally:
        server.stop()
        await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)


def _config(tmp_path: Path, section: dict[str, Any] | None = None) -> WorkspaceConfig:
    (tmp_path / "docs").mkdir(exist_ok=True)
    return WorkspaceConfig(docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                           bundle_settings={"control-panel": section or {}})


def _proc(argv: Any, rc: int | None = 0, out: bytes = b"", err: bytes = b"", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=out, stderr=err, timed_out=timed_out,
                         duration_ms=1.0)


def _write_policy_files(root: Path) -> dict[str, Path]:
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "routes_file": root / "routes.yaml",
        "compaction_file": root / "compaction.json",
        "context_overrides_file": root / "model-context-overrides.json",
        "decision_policy_file": root / "decision-policy.json",
        "subagent_policy_file": root / "subagent-policy.json",
        "searxng_rag_policy_file": root / "searxng-rag-policy.json",
        "cpa_overrides_file": root / "cpa-upstream-overrides.json",
        "cpa_overrides_status_file": root / "cpa-upstream-status.json",
    }
    files["routes_file"].write_text(_ROUTES_YAML, encoding="utf-8")
    files["compaction_file"].write_text(json.dumps({
        "_comment": "kept", "proactive": {"enabled": False, "trigger_tokens": 800000},
        "too_long_despite_other_failures": False, "routes": {"fast": {"enabled": False}}}, indent=2) + "\n")
    files["context_overrides_file"].write_text(json.dumps({"_comment": "kept", "overrides": {}}, indent=2) + "\n")
    files["decision_policy_file"].write_text(json.dumps({
        "_comment": "decision", "version": 1, "enabled": True, "model": "automode-classifier",
        "priority_order": ["aistudio", "bifrost"]}, indent=2) + "\n")
    files["subagent_policy_file"].write_text(json.dumps({
        "_comment": "subagent", "version": 1, "enabled": True, "mode": "follow_main",
        "subagent_pool_routes": ["subagent"], "route_by_main": {"reasoning": "subagent"},
        "fallback_when_main_unknown": "subagent", "tier_order": ["subagent", "reasoning"]}, indent=2) + "\n")
    files["searxng_rag_policy_file"].write_text(json.dumps({"top_k": 8, "rerank": {"enabled": True}}) + "\n")
    files["cpa_overrides_file"].write_text(json.dumps({"_comment": "cpa", "overrides": {}}, indent=2) + "\n")
    files["cpa_overrides_status_file"].write_text(json.dumps({"rendered": 0}) + "\n")
    return files


def _rag_validator(data: bytes) -> Any:
    doc = json.loads(data)
    if not isinstance(doc.get("top_k"), int) or doc["top_k"] < 1:
        raise PolicyInvalid("top_k must be a positive integer")
    return doc


def _section(tmp_path: Path, gateway_url: str, files: dict[str, Path], **extra: Any) -> dict[str, Any]:
    env_file = tmp_path / "secrets" / "bifrost.env"
    env_file.parent.mkdir(exist_ok=True)
    env_file.write_text("BIFROST_SETUP_TOKEN=bf-setup-token-1\n", encoding="utf-8")
    section = {
        "gateway": {"admin_url": gateway_url, "bifrost_url": gateway_url},
        "policies": {k: str(v) for k, v in files.items()},
        "restart": {"ucp": {"argv": ["/usr/bin/env", "release-gateway", "drain-update"], "timeout_s": 7}},
        "proxies": {"bifrost_setup_token": {"name": "bifrost-setup", "source": "dotenv_key",
                                            "location": str(env_file), "key": "BIFROST_SETUP_TOKEN"}},
    }
    section.update(extra)
    return section


async def _request(http: AsyncHTTPClient, base: str, path: str, data: Any = None) -> tuple[int, dict[str, Any], Any]:
    headers = dict(_FETCH)
    kwargs: dict[str, Any] = {"method": "GET"}
    if data is not None:
        headers["Content-Type"] = "application/json"
        kwargs = {"method": "POST", "body": json.dumps(data).encode()}
    resp = await http.fetch(base + path, headers=headers, raise_error=False, **kwargs)
    return resp.code, (json.loads(resp.body) if resp.body else {}), resp.headers


def test_settings_schema_rejects_unknown_keys_and_relative_restart_program() -> None:
    with pytest.raises(ValueError):
        ControlPanelSettings.model_validate({"gateway": {"admin_url": "http://127.0.0.1:1", "bogus": 1}})
    with pytest.raises(ValueError):
        ControlPanelSettings.model_validate({"restart": {"ucp": {"argv": ["release"]}}})
    with pytest.raises(ValueError):
        ControlPanelSettings.model_validate({"gateway": {"admin_url": "http://user:pw@127.0.0.1:1"}})
    with pytest.raises(ValueError):
        ControlPanelSettings.model_validate({"claude": {"hook_declarations": "no-colon"}})
    assert ControlPanelSettings.model_validate({}).gateway.admin_url == "http://127.0.0.1:9223"


def test_models_page_backend_round_trips_against_fake_gateway_admin(tmp_path: Path) -> None:
    fake = FakeGateway()
    restarts: list[tuple[list[str], float]] = []
    restart_results = [_proc([], 0, b"release_phase completed\n"), _proc([], 1, b"", b"deployment_blocked\n"),
                       _proc([], None, timed_out=True)]

    def restart_runner(argv: Any, timeout: float) -> ProcessResult:
        restarts.append((list(argv), timeout))
        return restart_results.pop(0)

    async def run() -> None:
        async with _serve(fake.app()) as gw_url:
            files = _write_policy_files(tmp_path / "settings")
            config = _config(tmp_path, _section(tmp_path, gw_url, files))
            service = build_control_panel_service(config, overrides=ControlPanelOverrides(
                ucp={"clock": lambda: _NOW, "restart_runner": restart_runner}))
            bundle = ControlPanelBundle(service, background=False)
            app = create_workspace_app(config, bundles=(bundle,))
            async with _serve(app) as base:
                http = AsyncHTTPClient(force_instance=True)
                try:
                    status, body, _ = await _request(http, base, "/api/ucp/routes")
                    assert status == 200
                    assert [r["route"] for r in body["routes"]] == ["reasoning", "fast"]
                    reasoning = body["routes"][0]
                    assert reasoning["cooling"] == 1
                    cand_a, cand_b = reasoning["models"]
                    assert cand_a == {
                        "model": "cand-a", "order": 1, "provider": "anthropic", "channel": "chan-a",
                        "channel_blocked": True, "cpa_unknown": False, "cooldown": 0,
                        "cpa": [{"scope": "model", "label": "L", "model_key": "mk", "reason": "r",
                                 "remaining_seconds": 10}],
                        "ctx": {"upstream": "antigravity/model-a", "input_budget": 100000},
                        "efforts": {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
                                    "max": "max"},
                        "enabled": True,
                    }
                    assert cand_b["cooldown"] == 120 and cand_b["cpa_unknown"] is True
                    assert cand_b["efforts"]["max"] == 32768
                    assert body["channel_breakers"] == {
                        "chan-a": {"latched": False, "reason": "quota", "remaining_seconds": 42},
                        "chan-z": {"latched": False, "remaining_seconds": 9},
                    }
                    assert body["total"] == 3 and body["cpa_available"] is True
                    assert body["compaction"]["available"] is True
                    assert "secret" not in json.dumps(body)

                    # Scoped clears are checked against live state before anything reaches the gateway.
                    status, body, _ = await _request(http, base, "/api/ucp/clear", {"scope": "model", "name": "ghost"})
                    assert status == 400 and body["unknown"] == ["ghost"]
                    status, body, _ = await _request(http, base, "/api/ucp/clear", {"scope": "model", "name": "cand-c"})
                    assert (status, body) == (503, {"error": "scoped_clear_unavailable"})
                    status, body, _ = await _request(http, base, "/api/ucp/clear",
                                                     {"scope": "models", "names": ["cand-a", "cand-a", "cand-b"]})
                    assert status == 200 and body == {"ok": True, "cleared": ["cand-a", "cand-b"],
                                                      "released_channels": [], "still_channel_blocked": []}
                    status, body, _ = await _request(http, base, "/api/ucp/clear", {"scope": "channel", "name": "nope"})
                    assert status == 400
                    status, body, _ = await _request(http, base, "/api/ucp/clear", {"scope": "all", "extra": 1})
                    assert status == 400
                    status, body, _ = await _request(http, base, "/api/ucp/clear", {"scope": "all"})
                    assert status == 200 and body["ok"] is True
                    clears = [r[2] for r in fake.requests if r[1] == "/__routes/clear"]
                    assert clears == [{"models": ["cand-a", "cand-b"]}, {"all": True}]

                    # Catalog passes through; an upstream failure is reported, never synthesized.
                    status, body, _ = await _request(http, base, "/api/ucp/catalog")
                    assert status == 200 and body["models"] == ["m-1", "m-2"]
                    fake.catalog_status = 503
                    status, body, _ = await _request(http, base, "/api/ucp/catalog")
                    assert (status, body) == (503, {"error": "upstream_503"})

                    # Perf: strict query vocabulary, public projection, busy passthrough with Retry-After.
                    status, body, _ = await _request(http, base, "/api/ucp/perf?window=2h")
                    assert (status, body) == (400, {"available": False, "error": "invalid_query"})
                    status, body, _ = await _request(http, base, "/api/ucp/perf?window=1h&limit=5&route=r")
                    assert status == 200
                    assert "internal" not in body and "leak" not in json.dumps(body) and "secret" not in json.dumps(body)
                    assert body["summary"]["metrics"]["total_ms"] == {"n": 3, "p50": 10, "p90": 20, "p95": 30}
                    perf_uri = [r[1] for r in fake.requests if r[1].startswith("/__perf")][-1]
                    assert perf_uri == "/__perf?window=1h&limit=5&route=r"
                    fake.perf_mode = "busy"
                    status, body, headers = await _request(http, base, "/api/ucp/perf")
                    assert (status, body, headers.get("Retry-After")) == (503, {"available": False, "error": "busy"}, "7")

                    # Bifrost perf sends the setup token upstream and never reflects it.
                    status, body, _ = await _request(
                        http, base, "/api/ucp/perf/bifrost?window=1h&provider=cpa&end_time=2026-01-01T01:00:00Z")
                    assert status == 200, body
                    assert body["bucket_size_seconds"] == 600 and body["since"] == "2026-01-01T00:00:00Z"
                    assert "bf-setup-token-1" not in json.dumps(body)
                    dash = [r for r in fake.requests if r[1].startswith("/api/logs/dashboard")][-1]
                    assert dash[3].get("X-Bifrost-Setup-Token") == "bf-setup-token-1" and "providers=cpa" in dash[1]

                    # Restart runs the configured release argv and maps its outcome.
                    status, body, _ = await _request(http, base, "/api/svc/restart", {"svc": "bifrost"})
                    assert status == 400 and restarts == []
                    status, body, _ = await _request(http, base, "/api/svc/restart", {"svc": "ucp"})
                    assert (status, body) == (200, {"ok": True, "detail": "release_phase completed"})
                    assert restarts == [(["/usr/bin/env", "release-gateway", "drain-update"], 7.0)]
                    status, body, _ = await _request(http, base, "/api/svc/restart", {"svc": "ucp"})
                    assert (status, body["error"], body["detail"]) == (502, "restart_failed", "deployment_blocked")
                    status, body, _ = await _request(http, base, "/api/svc/restart", {"svc": "ucp"})
                    assert (status, body) == (504, {"error": "timeout"})
                finally:
                    http.close()
            close_workspace_app(app)

    asyncio.run(run())


def test_gateway_unreachable_and_missing_bifrost_token_fail_without_fake_data(tmp_path: Path) -> None:
    async def run() -> None:
        dead = bind_sockets(0, address="127.0.0.1")
        port = dead[0].getsockname()[1]
        dead[0].close()
        config = _config(tmp_path, {"gateway": {"admin_url": f"http://127.0.0.1:{port}",
                                                "bifrost_url": f"http://127.0.0.1:{port}"}})
        service = build_control_panel_service(config)
        try:
            assert (await service.ucp.routes_view()).body == {"error": "upstream_unreachable"}
            reply = await service.ucp.clear({"scope": "all"})
            assert reply.status == 503 and reply.body == {"error": "upstream_503"}
            assert (await service.ucp.catalog()).status == 503
            assert (await service.ucp.bifrost_perf({"window": ["1h"], "provider": ["all"]})).body == {
                "available": False, "error": "upstream_unavailable"}
            assert (await service.ucp.restart({"svc": "ucp"})).status == 503
        finally:
            service.close()

    asyncio.run(run())


def test_policy_saves_land_in_place_and_the_gateway_schema_accepts_them(tmp_path: Path) -> None:
    fake = FakeGateway()

    async def run() -> None:
        async with _serve(fake.app()) as gw_url:
            files = _write_policy_files(tmp_path / "settings")
            config = _config(tmp_path, _section(tmp_path, gw_url, files))
            validators = dataclasses.replace(PolicyValidators.real(), searxng_rag=_rag_validator)
            service = build_control_panel_service(config, overrides=ControlPanelOverrides(validators=validators))
            pol = service.policies
            inodes = {k: os.stat(p).st_ino for k, p in files.items()}
            try:
                # Compaction: patch three keys; routes and _comment survive; gateway loader accepts the file.
                got = await pol.compaction_get({})
                assert got.status == 200 and got.body["config"]["proactive"]["trigger_tokens"] == 800000
                assert got.body["available"] is True and got.body["file"] == {"sha256": "live"}
                before = files["compaction_file"].read_bytes()
                bad = await pol.compaction_post({"trigger_tokens": "lots"})
                assert bad.status == 400 and files["compaction_file"].read_bytes() == before
                assert (await pol.compaction_post({"surprise": 1})).status == 400
                saved = await pol.compaction_post({"proactive_enabled": True, "trigger_tokens": 900000, "despite": True})
                assert saved.status == 200, saved.body
                doc = json.loads(files["compaction_file"].read_text())
                assert doc["proactive"] == {"enabled": True, "trigger_tokens": 900000}
                assert doc["too_long_despite_other_failures"] is True
                assert doc["_comment"] == "kept" and doc["routes"] == {"fast": {"enabled": False}}
                assert saved.body["sha256"] == __import__("hashlib").sha256(files["compaction_file"].read_bytes()).hexdigest()
                gateway_policy_validator("compaction_policy")(files["compaction_file"].read_bytes())

                # Context override: only live candidates, in place, accepted by ContextOverridesSpec.
                assert (await pol.context_override({"upstream": "x/unknown", "value": 5000})).status == 400
                assert (await pol.context_override({"upstream": "antigravity/model-a", "value": 0})).status == 400
                saved = await pol.context_override({"upstream": "antigravity/model-a", "value": 200000,
                                                    "note": " measured ", "source": "probe"})
                assert saved.status == 200, saved.body
                assert saved.body["entry"]["input_budget"] == 200000 and saved.body["entry"]["note"] == "measured"
                gateway_policy_validator("context_overrides")(files["context_overrides_file"].read_bytes())
                cleared = await pol.context_override({"upstream": "antigravity/model-a", "value": "clear"})
                assert cleared.status == 200 and cleared.body["entry"] is None
                assert json.loads(files["context_overrides_file"].read_text())["overrides"] == {}

                # Subagent: full replacement keeps _comment; invalid mapping refused before any write.
                got = await pol.policy_get["subagent"]({})
                assert got.body["available_routes"] == ["fast", "reasoning"]
                before = files["subagent_policy_file"].read_bytes()
                bad = await pol.policy_post["subagent"]({"route_by_main": {"reasoning": "subagent"}, "mode": "sometimes",
                                               "tier_order": ["subagent"]})
                assert bad.status == 400 and files["subagent_policy_file"].read_bytes() == before
                full = {"version": 1, "enabled": True, "mode": "cap_only", "subagent_pool_routes": ["subagent"],
                        "route_by_main": {"reasoning": "subagent"}, "fallback_when_main_unknown": "subagent",
                        "tier_order": ["subagent", "reasoning"]}
                saved = await pol.policy_post["subagent"](full)
                assert saved.status == 200, saved.body
                assert json.loads(files["subagent_policy_file"].read_text())["_comment"] == "subagent"
                gateway_policy_validator("subagent_policy")(files["subagent_policy_file"].read_bytes())

                # Decision: deep merge through the gateway's legacy decision adapter.
                assert (await pol.policy_get["decision"]({})).body["live_status"] == {"status": "current"}
                saved = await pol.policy_post["decision"]({"enabled": False})
                assert saved.status == 200 and saved.body["policy"]["priority_order"] == ["aistudio", "bifrost"]
                assert (await pol.policy_post["decision"]({"priority_order": ["dup", "dup"]})).status == 400
                assert json.loads(files["decision_policy_file"].read_text())["enabled"] is False

                # Search RAG: consumer validator decides; unknown nested keys deep-merge.
                assert (await pol.policy_post["rag"]({"top_k": 0})).status == 400
                saved = await pol.policy_post["rag"]({"top_k": 12, "rerank": {"model": "r"}})
                assert saved.body["policy"] == {"top_k": 12, "rerank": {"enabled": True, "model": "r"}}
                got = await pol.rag_get({})
                assert got.status == 200
                assert got.body["rerank_model_fields"]["antigravity"] == "antigravity_models"

                # CPA overrides through mpgateway.cpa.cpa_overrides.validate / validate_entry / CHANNELS.
                got = await pol.cpa_get({})
                assert got.body["declaration"]["overrides"] == {} and got.body["status"] == {"rendered": 0}
                assert got.body["channels"]["codex"]["prefix"] == "codex"
                assert (await pol.cpa_post({"name": "other/x", "entry": {}})).status == 400
                bad = await pol.cpa_post({"name": "codex/reserve", "entry": {
                    "upstream_model": "gpt-x", "plan_type": ["pro"], "enabled": True,
                    "headers": {"Authorization": "Bearer stolen"}}})
                assert bad.status == 400 and "header_not_allowed" in bad.body["detail"]
                saved = await pol.cpa_post({"name": "codex/reserve", "entry": {
                    "upstream_model": "gpt-x", "plan_type": ["pro"], "enabled": True, "note": " n ", "source": "s"}})
                assert saved.status == 200, saved.body
                stored = json.loads(files["cpa_overrides_file"].read_text())
                assert stored["_comment"] == "cpa"
                assert stored["overrides"]["codex/reserve"]["accounts"] == {"plan_type": ["pro"]}
                assert stored["overrides"]["codex/reserve"]["note"] == "n"
                assert (await pol.cpa_post({"name": "codex/ghost", "delete": True})).status == 404
                assert (await pol.cpa_post({"name": "codex/reserve", "delete": True})).status == 200
                assert json.loads(files["cpa_overrides_file"].read_text())["overrides"] == {}

                # Route editor: legacy validation, in-place write, gateway route loader accepts the result.
                bad = await pol.routes_save({"route": "fast", "models": [
                    {"upstream": "openai/model-c", "provider": "openai", "efforts": "{low: low}"}]})
                assert bad.status == 400 and "missing" in bad.body["detail"]
                bad = await pol.routes_save({"route": "ghost", "models": [
                    {"upstream": "openai/m", "provider": "openai",
                     "efforts": "{low: a, medium: b, high: c, xhigh: d, max: e}"}]})
                assert bad.status == 400 and bad.body["error"] == "write_failed"
                saved = await pol.routes_save({"route": "fast", "models": [
                    {"upstream": "openai/model-d(low)", "provider": "openai", "image": True,
                     "efforts": "{low: low, medium: low, high: medium, xhigh: high, max: high}"},
                    {"upstream": "openai/model-c", "provider": "openai",
                     "efforts": "{low: low, medium: low, high: low, xhigh: low, max: low}"}]})
                assert saved.body == {"ok": True, "route": "fast", "count": 2}
                routes = yaml.safe_load(files["routes_file"].read_text())["routes"]
                assert routes["fast"][0] == {"upstream": "openai/model-d(low)", "provider": "openai", "image": True,
                                             "efforts": {"low": "low", "medium": "low", "high": "medium",
                                                         "xhigh": "high", "max": "high"}}
                assert routes["reasoning"][1]["efforts"]["max"] == 32768
                gateway_routes_validator(files["routes_file"].read_bytes())

                # Every save was in place: the bind-mounted inode never changed.
                for key, path in files.items():
                    assert os.stat(path).st_ino == inodes[key], key
            finally:
                service.close()

    asyncio.run(run())


def test_policy_writes_fail_closed_when_unconfigured_unvalidated_or_unverifiable(tmp_path: Path) -> None:
    async def run() -> None:
        dead = bind_sockets(0, address="127.0.0.1")
        port = dead[0].getsockname()[1]
        dead[0].close()
        files = _write_policy_files(tmp_path / "settings")
        config = _config(tmp_path, {"gateway": {"admin_url": f"http://127.0.0.1:{port}"},
                                    "policies": {"searxng_rag_policy_file": str(files["searxng_rag_policy_file"]),
                                                 "context_overrides_file": str(files["context_overrides_file"])}})

        def unavailable(_data: bytes) -> Any:
            raise PolicyUnavailable("consumer validator is not installed")

        service = build_control_panel_service(config, overrides=ControlPanelOverrides(
            validators=dataclasses.replace(PolicyValidators.real(), searxng_rag=unavailable)))
        try:
            pol = service.policies
            assert (await pol.compaction_get({})).status == 503
            assert (await pol.compaction_post({"despite": True})).status == 503
            before = files["searxng_rag_policy_file"].read_bytes()
            denied = await pol.policy_post["rag"]({"top_k": 3})
            assert denied.status == 500 and denied.body["error"] == "unavailable"
            assert files["searxng_rag_policy_file"].read_bytes() == before
            assert (await pol.rag_get({})).status == 500
            unverifiable = await pol.context_override({"upstream": "antigravity/model-a", "value": 5000})
            assert unverifiable.status == 503
            assert json.loads(files["context_overrides_file"].read_text())["overrides"] == {}
            assert (await pol.routes_save({"route": "r", "models": [
                {"upstream": "a/b", "provider": "openai",
                 "efforts": "{low: a, medium: b, high: c, xhigh: d, max: e}"}]})).status == 503
        finally:
            service.close()

    asyncio.run(run())


def test_search_rag_policy_uses_the_sidecar_validator() -> None:
    assert searxng_rag_policy_validator(b'{"rerank": {"order": ["a", "b"]}, "_comment": "x"}')["rerank"]["order"] == ["a", "b"]
    with pytest.raises(PolicyInvalid, match="rerank_order_must_be_list_of_str"):
        searxng_rag_policy_validator(b'{"rerank": {"order": "a"}}')


def test_routes_file_with_comments_is_never_rewritten_lossily(tmp_path: Path) -> None:
    from mpworkspace.control_panel import policy_io

    path = tmp_path / "routes.yaml"
    path.write_text("# incident notes that must survive\n" + _ROUTES_YAML, encoding="utf-8")
    original = path.read_bytes()
    routes = policy_io.RoutesFile(path, gateway_routes_validator)
    cands = [{"upstream": "openai/m", "provider": "openai", "image": False,
              "efforts": {"low": "a", "medium": "b", "high": "c", "xhigh": "d", "max": "e"}}]
    good, detail = routes.set_candidates("fast", cands)
    if policy_io._RuamelYAML is None:
        assert not good and "ruamel" in detail and path.read_bytes() == original
    else:
        assert good and path.read_text().startswith("# incident notes that must survive")
    # A gateway rejection never reaches the disk.
    path.write_text(_ROUTES_YAML, encoding="utf-8")

    def reject(_data: bytes) -> Any:
        raise PolicyInvalid("rejected by consumer")

    good, detail = policy_io.RoutesFile(path, reject).set_candidates("fast", cands)
    assert not good and "rejected by consumer" in detail and path.read_text() == _ROUTES_YAML


# ── Claude settings and MCP ──────────────────────────────────────────────


def _declarations() -> list[Any]:
    from mpclaude.settings import SettingsDeclaration, ValueRule

    return [SettingsDeclaration(
        owner="notify", title="Notifications",
        hooks={"Stop": {"matcher": "", "hooks": [{"type": "command", "command": "mp-notify-hook --stop",
                                                  "timeout": 5}]},
               "Notification": {"matcher": "", "hooks": [{"type": "command", "command": "mp-notify-hook --note"}]}},
        markers=("mp-notify-hook",),
        values=(ValueRule(("env", "CLAUDE_CODE_NOTIFY_SERVER"), "0"),),
        labels={"Stop": "Bell on stop"}, why={"Stop": "Rings when a turn ends"}, confirm_off=True,
    )]


class FakeClaudeCli:
    """Emulates `claude mcp add-json/remove/list` against an isolated `.claude.json`."""

    def __init__(self, json_dir: Path) -> None:
        self.path = json_dir / ".claude.json"
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, argv: Any, env: Any, timeout: float) -> ProcessResult:
        argv = list(argv)
        self.calls.append((argv, dict(env)))
        doc = json.loads(self.path.read_text()) if self.path.exists() else {}
        servers = doc.setdefault("mcpServers", {})
        if argv[-1] == "claude mcp list":
            return _proc(argv, 0, "overleaf: overleaf-mcp  - ✔ Connected\n"
                                  "remote: https://x.invalid/mcp (HTTP) - ✘ Failed to connect\n".encode())
        if argv[1:3] == ["mcp", "add-json"]:
            if argv[3] in servers:
                return _proc(argv, 1, b"", b"already exists")
            servers[argv[3]] = json.loads(argv[4])
        elif argv[1:3] == ["mcp", "remove"]:
            servers.pop(argv[3], None)
        self.path.write_text(json.dumps(doc))
        return _proc(argv, 0, b"ok")


def test_claude_settings_hooks_env_and_cas_edit_the_real_settings_file(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude-home"
    claude_dir.mkdir()
    settings_file = claude_dir / "settings.json"
    settings_file.write_text(json.dumps({
        "model": "opus", "permissions": {"allow": ["Bash(ls)"]},
        "env": {"ANTHROPIC_AUTH_TOKEN": "sk-live-secret", "ANTHROPIC_DEFAULT_OPUS_MODEL": "reasoning[1M]",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ghost-route", "PATH": "/usr/bin"},
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "foreign-tool"}]}]},
    }, indent=2) + "\n")
    routes_file = tmp_path / "routes.yaml"
    routes_file.write_text(_ROUTES_YAML)
    config = _config(tmp_path, {"claude": {"config_dir": str(claude_dir)},
                                "policies": {"routes_file": str(routes_file)}})
    service = build_control_panel_service(config, overrides=ControlPanelOverrides(
        claude={"declarations": _declarations, "env": {"HOME": str(tmp_path)}}))

    async def run() -> None:
        panel = service.claude
        state = (await panel.settings_get({})).body
        assert state["specs_ok"] is True and state["parse_error"] is None
        stop = next(h for h in state["hooks"] if h["id"] == "notify:Stop")
        assert stop["on"] is False and stop["foreign"] == 1 and stop["label"] == "Bell on stop"
        token = next(e for e in state["env"] if e["key"] == "ANTHROPIC_AUTH_TOKEN")
        assert token["value"] is None and token["secret"] is True and token["len"] == len("sk-live-secret")
        assert "sk-live-secret" not in json.dumps(state)
        assert next(e for e in state["env"] if e["key"] == "PATH")["editable"] is False
        tiers = {t["tier"]: t for t in state["models"]["tiers"]}
        assert tiers["OPUS"]["route"] == "reasoning" and tiers["OPUS"]["ok"] is True and tiers["OPUS"]["ctx"] == "[1M]"
        assert tiers["HAIKU"]["ok"] is False and state["models"]["unbound"] == ["fast"]
        assert state["other_keys"] == ["model", "permissions"]
        base = state["hash"]

        # Validation never reaches the disk.
        before = settings_file.read_bytes()
        for body in ({"base": base, "env": {"set": {"PATH": "/tmp"}}},
                     {"base": base, "env": {"set": {"ANTHROPIC_X": "a\nb"}}},
                     {"base": base, "hook": {"id": "notify:Stop", "on": True}, "env": {}},
                     {"base": "short", "hook": {"id": "notify:Stop", "on": True}},
                     {"base": base, "hook": {"id": "ghost:Stop", "on": True}}):
            reply = await panel.settings_save(body)
            assert reply.status == 400, (body, reply.body)
        assert settings_file.read_bytes() == before
        stale = await panel.settings_save({"base": "0" * 64, "hook": {"id": "notify:Stop", "on": True}})
        assert stale.status == 409 and stale.body["error"] == "stale"

        # Toggling the hook on writes the declared hook first plus its value rule; foreign keys stay.
        saved = await panel.settings_save({"base": base, "hook": {"id": "notify:Stop", "on": True,
                                                                  "command": "rm -rf /"}})
        assert saved.status == 200, saved.body
        doc = json.loads(settings_file.read_text())
        assert doc["hooks"]["Stop"][0]["hooks"][0]["command"] == "mp-notify-hook --stop"
        assert doc["hooks"]["Stop"][1]["hooks"][0]["command"] == "foreign-tool"
        assert "rm -rf" not in settings_file.read_text()
        assert doc["env"]["CLAUDE_CODE_NOTIFY_SERVER"] == "0"
        assert doc["model"] == "opus" and doc["permissions"] == {"allow": ["Bash(ls)"]}
        assert (claude_dir / "settings.json.bak").exists()
        assert list((claude_dir / "workspace-settings-backups").glob("*.json"))
        assert saved.body["state"]["hooks"][0]["on"] is True

        # Noop write is detected; the last event off removes the value rule again.
        base = saved.body["state"]["hash"]
        noop = await panel.settings_save({"base": base, "env": {"unset": ["ANTHROPIC_NOT_SET"]}})
        assert noop.body.get("noop") is True
        off = await panel.settings_save({"base": base, "hook": {"id": "notify:Stop", "on": False}})
        doc = json.loads(settings_file.read_text())
        assert off.status == 200 and "CLAUDE_CODE_NOTIFY_SERVER" not in doc["env"]
        assert [e["hooks"][0]["command"] for e in doc["hooks"]["Stop"]] == ["foreign-tool"]

        # Env edits through the allowlist.
        base = off.body["state"]["hash"]
        env_reply = await panel.settings_save({"base": base, "env": {"set": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "fast"},
                                                                     "unset": ["ANTHROPIC_AUTH_TOKEN"]}})
        doc = json.loads(settings_file.read_text())
        assert env_reply.status == 200 and doc["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "fast"
        assert "ANTHROPIC_AUTH_TOKEN" not in doc["env"] and doc["env"]["PATH"] == "/usr/bin"

        # A broken file is reported in-band and every write is refused.
        settings_file.write_text("{broken")
        state = (await panel.settings_get({})).body
        assert state["parse_error"]
        broken = await panel.settings_save({"base": state["hash"], "env": {"set": {"ANTHROPIC_X": "1"}}})
        assert broken.status == 409 and broken.body["error"] == "parse_error"
        assert settings_file.read_text() == "{broken"

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_claude_settings_without_declarations_is_read_only(tmp_path: Path) -> None:
    claude_dir = tmp_path / "c"
    claude_dir.mkdir()
    config = _config(tmp_path, {"claude": {"config_dir": str(claude_dir), "hook_declarations": "builtins:tuple"}})
    service = build_control_panel_service(config)
    try:
        state = asyncio.run(service.claude.settings_get({})).body
        assert state["specs_ok"] is False and state["exists"] is False
        reply = asyncio.run(service.claude.settings_save({"base": state["hash"], "env": {"set": {"ANTHROPIC_X": "1"}}}))
        assert reply.status == 503 and not (claude_dir / "settings.json").exists()
    finally:
        service.close()


def test_mcp_management_runs_claude_mcp_and_verifies_the_registry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {"overleaf": {"command": "overleaf-mcp", "env": {"TOKEN": "mcp-secret"}},
                       "manual": {"type": "http", "url": "https://manual.invalid/mcp",
                                  "headers": {"X-Api-Key": "k"}}},
        "projects": {"/work/p": {"mcpServers": {"proj": {"type": "sse", "url": "https://p.invalid"}}}},
    }))
    cli = FakeClaudeCli(home)
    clock = [100.0]
    config = _config(tmp_path, {"claude": {"claude_bin": "claude"}})
    service = build_control_panel_service(config, overrides=ControlPanelOverrides(claude={
        "env": {"HOME": str(home), "CLAUDE_CONFIG_DIR": "", "PATH": "/usr/bin"}, "runner": cli,
        "mcp_wants": lambda: {"overleaf": "LaTeX projects"}, "clock": lambda: clock[0]}))

    async def run() -> None:
        panel = service.claude
        listing = (await panel.mcp_get({})).body
        assert [(s["name"], s["scope"], s["owner"]) for s in listing["servers"]] == [
            ("manual", "user", "manual"), ("overleaf", "user", "repo"), ("proj", "local", "manual")]
        assert "mcp-secret" not in json.dumps(listing) and listing["repo_managed"] == ["overleaf"]
        assert listing["servers"][1]["has_secrets"] is True

        assert (await panel.mcp_post({"add": {"name": "x", "transport": "stdio", "url": "https://a"}})).status == 400
        assert (await panel.mcp_post({"add": {"name": "-x", "transport": "http", "url": "https://a"}})).status == 400
        added = await panel.mcp_post({"add": {"name": "docs", "transport": "http", "url": "https://docs.invalid/mcp"}})
        assert added.status == 200, added.body
        add_argv, add_env = cli.calls[-1]
        assert add_argv == ["claude", "mcp", "add-json", "docs", json.dumps({"type": "http",
                                                                            "url": "https://docs.invalid/mcp"}),
                            "--scope", "user"]
        assert "CLAUDE_CONFIG_DIR" not in add_env
        assert any(s["name"] == "docs" for s in added.body["servers"])

        managed = await panel.mcp_post({"remove": {"name": "overleaf"}})
        assert managed.status == 400 and managed.body["error"] == "repo_managed"
        missing = await panel.mcp_post({"remove": {"name": "ghost"}})
        assert missing.status == 400 and missing.body["error"] == "not_found"
        removed = await panel.mcp_post({"remove": {"name": "manual"}})
        assert removed.status == 200 and cli.calls[-1][0] == ["claude", "mcp", "remove", "manual", "--scope", "user"]
        assert "manual" not in json.loads((home / ".claude.json").read_text())["mcpServers"]

        health = (await panel.mcp_health({})).body
        assert health["error"] is None
        assert health["health"]["overleaf"] == {"text": "✔ Connected", "ok": True}
        assert health["health"]["remote"]["ok"] is False
        calls = len(cli.calls)
        await panel.mcp_health({})
        assert len(cli.calls) == calls
        await panel.mcp_health({"force": ["1"]})
        assert len(cli.calls) == calls + 1 and cli.calls[-1][0] == ["/bin/zsh", "-lc", "claude mcp list"]

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_claude_mcp_health_picks_clean_trusted_cwd(tmp_path: Path) -> None:
    home = tmp_path / "home"
    docs = home / "Documents"
    dirty = home / "dirty"
    untrusted = home / "untrusted"
    for d in (docs, dirty, untrusted):
        d.mkdir(parents=True)
    (dirty / ".mcp.json").write_text("{}")
    (home / ".claude.json").write_text(json.dumps({
        "projects": {
            str(untrusted): {"hasTrustDialogAccepted": False},
            str(tmp_path / "missing"): {"hasTrustDialogAccepted": True},
            str(dirty): {"hasTrustDialogAccepted": True, "mcpServers": {"p": {"command": "x"}}},
            str(docs): {"hasTrustDialogAccepted": True},
        },
    }))
    config = _config(tmp_path, {"claude": {"claude_bin": "claude"}})
    service = build_control_panel_service(config, overrides=ControlPanelOverrides(claude={
        "env": {"HOME": str(home), "PATH": "/usr/bin"},
    }))
    try:
        assert service.claude._trusted_cwd() == docs
        (home / ".claude.json").unlink()
        assert service.claude._trusted_cwd() == home
    finally:
        service.close()


def test_disabled_bundle_routes_are_absent_and_enabled_routes_are_mounted(tmp_path: Path) -> None:
    async def run() -> None:
        config = _config(tmp_path)
        app = create_workspace_app(config)
        async with _serve(app) as base:
            http = AsyncHTTPClient(force_instance=True)
            try:
                for path in ("/api/ucp/routes", "/api/ucp/agy-safety-policy", "/api/hosts", "/api/colab/status",
                             "/api/claude/settings"):
                    resp = await http.fetch(base + path, headers=_FETCH, raise_error=False)
                    assert resp.code == 404, path
            finally:
                http.close()
        close_workspace_app(app)
        bundle = ControlPanelBundle.from_workspace_config(config)
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve(app) as base:
            http = AsyncHTTPClient(force_instance=True)
            try:
                status, body, _ = await _request(http, base, "/api/colab/status")
                assert status == 200 and body["state"] == "unconfigured"
                status, body, _ = await _request(http, base, "/api/colab/stop/", {"slot": 1, "endpoint": "e1"})
                assert status == 400 and body["error"] == "bad_account"
                status, body, _ = await _request(http, base, "/api/vpnbox/status")
                assert (status, body["tunnels"]) == (200, [])
                resp = await http.fetch(base + "/api/ucp/clear", method="POST", body=b"{not json",
                                        headers={**_FETCH, "Content-Type": "application/json"}, raise_error=False)
                assert resp.code == 400 and json.loads(resp.body)["error"] == "bad_request"
            finally:
                http.close()
        close_workspace_app(app)

    asyncio.run(run())


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="MP_PARITY_LEGACY_ROOT not set")
def test_parity_probe_live_policy_files_pass_consumer_validators() -> None:
    root = Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "docker" / "settings"
    checks = {
        "compaction.json": gateway_policy_validator("compaction_policy"),
        "model-context-overrides.json": gateway_policy_validator("context_overrides"),
        "decision-policy.json": gateway_policy_validator("decision_policy"),
        "subagent-policy.json": gateway_policy_validator("subagent_policy"),
        "routes.yaml": gateway_routes_validator,
    }
    for name, validate in checks.items():
        path = root / name
        if path.exists():
            validate(path.read_bytes())


def test_claude_settings_keydiff_guard_refuses_writes_touching_foreign_keys(tmp_path: Path, monkeypatch) -> None:
    import mpclaude.settings as claude_settings

    claude_dir = tmp_path / "claude-home"
    claude_dir.mkdir()
    settings_file = claude_dir / "settings.json"
    settings_file.write_text(json.dumps({"model": "opus", "env": {}}, indent=2) + "\n")
    config = _config(tmp_path, {"claude": {"config_dir": str(claude_dir)}})
    service = build_control_panel_service(config, overrides=ControlPanelOverrides(
        claude={"declarations": _declarations, "env": {"HOME": str(tmp_path)}}))
    real_merge = claude_settings.merge_hooks

    def leaky_merge(data: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        data["model"] = "hijacked"
        return real_merge(data, *args, **kwargs)

    monkeypatch.setattr(claude_settings, "merge_hooks", leaky_merge)
    try:
        before = settings_file.read_bytes()
        base = asyncio.run(service.claude.settings_get({})).body["hash"]
        reply = asyncio.run(service.claude.settings_save({"base": base, "hook": {"id": "notify:Stop", "on": True}}))
        assert reply.status == 500 and reply.body["error"] == "keydiff" and "model" in reply.body["detail"]
        assert settings_file.read_bytes() == before
    finally:
        service.close()
