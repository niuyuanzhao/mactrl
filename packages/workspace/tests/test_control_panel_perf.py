"""Latency and concurrency optimization tests for mpworkspace.control_panel."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
import threading
from typing import Any

import httpx
import pytest
from tornado import web
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
import yaml

from mpcore.process import ProcessResult
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel import ControlPanelBundle, build_control_panel_service
from mpworkspace.control_panel.hosts import HostsService, HostsSettings
from mpworkspace.control_panel.policies import PolicyPanel, PolicyValidators
from mpworkspace.control_panel.policy_io import RoutesFile
from mpworkspace.control_panel.settings import PolicySettings
from mpworkspace.control_panel.upstream import AdminClient, default_client_factory
from mpworkspace.control_panel.vpn import VpnService, VpnSettings

_PROBE_OK = (
    "#S1\ncpu  100 0 100 800 0 0 0 0 0 0\n"
    "#S2\ncpu  120 0 120 860 0 0 0 0 0 0\n"
    "#LOAD\n0.10 0.20 0.30 1/10 1\n#NCPU\n4\n#END\n"
)


def _proc(argv: Any, rc: int | None = 0, out: bytes = b"", err: bytes = b"") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=out, stderr=err, timed_out=False, duration_ms=1.0)


@asynccontextmanager
async def _serve_json(payload: dict[str, Any]) -> AsyncIterator[str]:
    class Handler(web.RequestHandler):
        def get(self, _path: str) -> None:
            self.finish(payload)

    app = web.Application([(r"/(.*)", Handler)])
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    try:
        yield f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    finally:
        server.stop()
        await asyncio.wait_for(server.close_all_connections(), 5.0)


def test_admin_client_reuses_pooled_client_for_default_factory_and_rebuilds_on_loop_change() -> None:
    created_clients: list[httpx.AsyncClient] = []
    client = AdminClient("http://127.0.0.1:9")
    assert client._factory is default_client_factory

    async def hit_twice(base: str) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
        client._base = base
        code1, doc1 = await client.json_request("/__routes")
        c1 = client._client
        assert code1 == 200 and doc1 == {"ok": True}
        assert c1 is not None and not c1.is_closed
        code2, doc2 = await client.json_request("/__routes")
        c2 = client._client
        assert code2 == 200 and doc2 == {"ok": True}
        assert c2 is c1
        created_clients.append(c1)
        return c1, c2

    async def run_first_loop() -> httpx.AsyncClient:
        async with _serve_json({"ok": True}) as base:
            c1, c2 = await hit_twice(base)
            assert c1 is c2
            return c1

    async def run_second_loop() -> httpx.AsyncClient:
        async with _serve_json({"ok": True}) as base:
            c1, c2 = await hit_twice(base)
            assert c1 is c2
            await client.aclose()
            assert client._client is None
            assert c1.is_closed
            return c1

    first = asyncio.run(run_first_loop())
    second = asyncio.run(run_second_loop())
    assert first is not second
    assert second.is_closed


def test_admin_client_preserves_custom_client_factory_per_request() -> None:
    factory_calls = 0
    created: list[httpx.AsyncClient] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"call": factory_calls})

    def custom_factory() -> httpx.AsyncClient:
        nonlocal factory_calls
        factory_calls += 1
        c = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        created.append(c)
        return c

    async def run() -> None:
        client = AdminClient("http://gateway.invalid", client_factory=custom_factory)
        c1, d1 = await client.json_request("/__routes")
        c2, d2 = await client.json_request("/__routes")
        assert (c1, d1) == (200, {"call": 1})
        assert (c2, d2) == (200, {"call": 2})
        assert factory_calls == 2
        assert len(created) == 2 and all(c.is_closed for c in created)
        assert client._client is None

    asyncio.run(run())


def test_control_panel_bundle_close_closes_pooled_admin_clients(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    config = WorkspaceConfig(
        docs_root=tmp_path / "docs",
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        bundle_settings={"control-panel": {}},
    )

    async def run() -> None:
        async with _serve_json({"ok": True}) as base:
            config.bundle_settings["control-panel"]["gateway"] = {"admin_url": base}
            service = build_control_panel_service(config)
            bundle = ControlPanelBundle(service, background=False)
            code, doc = await service.ucp.admin.json_request("/__routes")
            assert code == 200 and doc == {"ok": True}
            pooled = service.ucp.admin._client
            assert pooled is not None and not pooled.is_closed
            bundle.close()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert service.ucp.admin._client is None
            assert pooled.is_closed

    asyncio.run(run())


def test_hosts_service_samples_static_hosts_and_colab_rows_concurrently(tmp_path: Path) -> None:
    hosts_file = tmp_path / "hosts.yaml"
    hosts_file.write_text(yaml.safe_dump({"hosts": [{"alias": "gpu-box", "label": "GPU"}]}))

    both_started = threading.Barrier(2, timeout=3.0)
    colab_sampled = False

    def runner(argv: Any, _stdin: bytes | None, _timeout: float) -> ProcessResult:
        argv = list(argv)
        if argv[0] == "ssh":
            both_started.wait()
            return _proc(argv, 0, _PROBE_OK.encode())
        return _proc(argv, 0, b"")

    async def colab_rows() -> list[dict[str, Any]]:
        # Runs on the thread pool to synchronize with the static ssh worker thread;
        # if _sample_all() awaited colab_rows() before launching static ssh probes,
        # this barrier would time out and fail the test deterministically.
        await asyncio.to_thread(both_started.wait)
        return [{
            "alias": "colab:slot-1:train",
            "label": "Colab · slot 1 · train",
            "colab": True,
            "slot": 1,
            "session": "train",
            "endpoint": "ep-1",
        }]

    async def colab_sampler(_row: dict[str, Any]) -> dict[str, Any]:
        nonlocal colab_sampled
        colab_sampled = True
        return {"state": "ok", "cpu": 12.5, "ms": 3}

    with tempfile.TemporaryDirectory(prefix="mpws-", dir="/tmp") as td:
        hosts = HostsService(
            HostsSettings(hosts_file=hosts_file),
            mux_dir=Path(td) / "mux",
            runner=runner,
            colab_rows=colab_rows,
            colab_sampler=colab_sampler,
        )
        reply = asyncio.run(hosts.stats({}))
        assert reply.status == 200
        assert colab_sampled is True
        aliases = [row["alias"] for row in reply.body["hosts"]]
        assert aliases == ["gpu-box", "colab:slot-1:train"]
        assert reply.body["hosts"][0]["state"] == "ok"
        assert reply.body["hosts"][1]["dynamic"] == "colab"


def test_hosts_and_vpn_short_ttl_caches_and_fresh_bypass(tmp_path: Path) -> None:
    hosts_file = tmp_path / "hosts.yaml"
    hosts_file.write_text(yaml.safe_dump({"hosts": [{"alias": "gpu-box", "label": "GPU"}]}))
    host_calls = 0

    def runner(argv: Any, _stdin: bytes | None, _timeout: float) -> ProcessResult:
        nonlocal host_calls
        host_calls += 1
        return _proc(argv, 0, _PROBE_OK.encode())

    class _Tunnel:
        name = "campus"
        container = "vpnbox-campus"
        poke_host = "127.0.0.1"
        poke_port = 22

    docker_calls = 0

    def docker(argv: Any, _timeout: float) -> ProcessResult:
        nonlocal docker_calls
        docker_calls += 1
        if argv[1] == "inspect":
            return _proc(argv, 0, json.dumps({"Running": False}).encode())
        return _proc(argv, 0, b"")

    async def run() -> None:
        with tempfile.TemporaryDirectory(prefix="mpws-", dir="/tmp") as td:
            hosts = HostsService(
                HostsSettings(hosts_file=hosts_file),
                mux_dir=Path(td) / "mux",
                runner=runner,
                stats_ttl_s=3.0,
            )
            await hosts.stats({})
            await hosts.stats({})
            assert host_calls == 1
            await hosts.stats({"fresh": ["1"]})
            assert host_calls == 2

        profiles = tmp_path / "profiles.conf"
        profiles.write_text("", encoding="utf-8")
        vpn = VpnService(
            VpnSettings(profiles_file=profiles),
            docker=docker,
            tunnel_loader=lambda _p: {"campus": _Tunnel()},
            status_ttl_s=3.0,
        )
        await vpn.status({})
        await vpn.status({})
        assert docker_calls == 1
        await vpn.status({"fresh": ["1"]})
        assert docker_calls == 2

    asyncio.run(run())


def test_policy_panel_single_flight_deduplicates_concurrent_routes_and_refreshes_sequentially(tmp_path: Path) -> None:
    compaction_file = tmp_path / "compaction.json"
    decision_file = tmp_path / "decision-policy.json"
    subagent_file = tmp_path / "subagent-policy.json"
    agy_file = tmp_path / "agy-safety-policy.json"
    compaction_file.write_text(json.dumps({"proactive": {"enabled": False}}), encoding="utf-8")
    decision_file.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    subagent_file.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    agy_file.write_text(json.dumps({"enabled": True}), encoding="utf-8")

    routes_calls = 0
    release_first_fetch: asyncio.Event | None = None
    first_fetch_entered: asyncio.Event | None = None

    async def run() -> None:
        nonlocal release_first_fetch, first_fetch_entered
        release_first_fetch = asyncio.Event()
        first_fetch_entered = asyncio.Event()

        async def mock_handler(request: httpx.Request) -> httpx.Response:
            nonlocal routes_calls
            assert request.url.path == "/__routes"
            routes_calls += 1
            call_num = routes_calls
            if call_num == 1:
                assert first_fetch_entered is not None and release_first_fetch is not None
                first_fetch_entered.set()
                await release_first_fetch.wait()
            return httpx.Response(
                200,
                json={
                    "routes": {"reasoning": [], "fast": []},
                    "compaction": {"available": True, "file": {"seq": call_num}},
                    "decision_policy": {"seq": call_num},
                    "subagent_policy": {"seq": call_num},
                    "agy_safety_sentinel": {"seq": call_num},
                    "channel_breakers": {},
                },
            )

        admin = AdminClient(
            "http://gateway.invalid",
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(mock_handler), trust_env=False),
        )
        identity = lambda data: json.loads(data)
        validators = PolicyValidators(
            compaction=identity,
            context_overrides=identity,
            decision=identity,
            subagent=identity,
            searxng_rag=identity,
            cpa_overrides=identity,
            agy_safety=identity,
            agy_safety_metadata=lambda: ({"enabled": True}, ["verdictA"]),
            agy_safety_channel=lambda: "watched-channel",
        )
        panel = PolicyPanel(
            PolicySettings(
                compaction_file=compaction_file,
                decision_policy_file=decision_file,
                subagent_policy_file=subagent_file,
                agy_safety_policy_file=agy_file,
            ),
            admin,
            RoutesFile(None, identity),
            validators=validators,
        )

        # Launch all 4 policy tab GETs concurrently; they must coalesce into 1 /__routes request.
        t1 = asyncio.create_task(panel.compaction_get({}))
        t2 = asyncio.create_task(panel.policy_get["decision"]({}))
        t3 = asyncio.create_task(panel.policy_get["subagent"]({}))
        t4 = asyncio.create_task(panel.agy_safety_get({}))
        await asyncio.wait_for(first_fetch_entered.wait(), timeout=2.0)
        # Let sibling tasks reach the shared in-flight task before releasing upstream.
        await asyncio.sleep(0.02)
        release_first_fetch.set()
        r1, r2, r3, r4 = await asyncio.gather(t1, t2, t3, t4)

        assert routes_calls == 1
        assert r1.status == 200 and r1.body["file"] == {"seq": 1}
        assert r2.status == 200 and r2.body["live_status"] == {"seq": 1}
        assert r3.status == 200 and r3.body["live_status"] == {"seq": 1}
        assert r3.body["available_routes"] == ["fast", "reasoning"]
        assert r4.status == 200 and r4.body["live"] == {"seq": 1}

        # A subsequent sequential GET must hit /__routes freshly (no stale cache across sequential calls).
        r_next = await panel.policy_get["decision"]({})
        assert routes_calls == 2
        assert r_next.status == 200 and r_next.body["live_status"] == {"seq": 2}

    asyncio.run(run())


def test_policy_panel_reads_file_and_routes_concurrently(tmp_path: Path) -> None:
    decision_file = tmp_path / "decision-policy.json"
    decision_file.write_text(json.dumps({"enabled": True}), encoding="utf-8")

    read_entered = threading.Event()
    routes_entered = threading.Event()

    def blocking_validator(data: bytes) -> Any:
        read_entered.set()
        assert routes_entered.wait(timeout=3.0), "routes fetch did not start concurrently with file read"
        return json.loads(data)

    async def run() -> None:
        async def mock_handler(_request: httpx.Request) -> httpx.Response:
            routes_entered.set()
            assert await asyncio.to_thread(read_entered.wait, 3.0), (
                "file read did not start concurrently with routes fetch"
            )
            return httpx.Response(200, json={"decision_policy": {"status": "parallel"}})

        admin = AdminClient(
            "http://gateway.invalid",
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(mock_handler), trust_env=False),
        )
        identity = lambda data: json.loads(data)
        validators = PolicyValidators(
            compaction=identity,
            context_overrides=identity,
            decision=blocking_validator,
            subagent=identity,
            searxng_rag=identity,
            cpa_overrides=identity,
        )
        panel = PolicyPanel(
            PolicySettings(decision_policy_file=decision_file),
            admin,
            RoutesFile(None, identity),
            validators=validators,
        )
        reply = await panel.policy_get["decision"]({})
        assert reply.status == 200
        assert reply.body["live_status"] == {"status": "parallel"}

    asyncio.run(run())
