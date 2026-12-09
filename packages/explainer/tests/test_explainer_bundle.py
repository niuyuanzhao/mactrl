"""HTTP route tests for ExplainerBundle."""

from __future__ import annotations

import asyncio
import json

from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpexplainer.bundle import ExplainerBundle
from mpexplainer.engine import ExplainerEngine
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig


def test_explainer_bundle_jobs_endpoint_returns_turns_bus_epoch_and_seq(tmp_path):
    docs_root = tmp_path / "docs"
    docs_root.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    config = WorkspaceConfig(docs_root=docs_root, state_dir=state_dir, cache_dir=cache_dir, require_password=False)
    engine = ExplainerEngine(state_dir / "explainer.sqlite3")
    bundle = ExplainerBundle(engine, owns_engine=True)

    async def exercise():
        app = create_workspace_app(config, bundles=(bundle,))
        sockets = bind_sockets(0, address="127.0.0.1")
        port = sockets[0].getsockname()[1]
        server = HTTPServer(app)
        server.add_sockets(sockets)
        http = AsyncHTTPClient()
        base = f"http://127.0.0.1:{port}"
        try:
            headers = {"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
            create_resp = await http.fetch(
                base + "/api/explain/jobs",
                method="POST",
                headers=headers,
                body=json.dumps({"turn_id": "turn-1"}),
            )
            assert create_resp.code == 201
            job1 = json.loads(create_resp.body)

            retry_resp = await http.fetch(
                base + "/api/explain/jobs/retry",
                method="POST",
                headers=headers,
                body=json.dumps({"turn_id": "turn-1"}),
            )
            assert retry_resp.code == 201
            job2 = json.loads(retry_resp.body)

            switch_resp = await http.fetch(
                base + "/api/explain/attempts/switch",
                method="POST",
                headers=headers,
                body=json.dumps({
                    "turn_id": "turn-1",
                    "attempt_id": job2["attempt_id"],
                    "expected_rev": 1,
                }),
            )
            assert switch_resp.code == 200

            list_resp = await http.fetch(base + "/api/explain/jobs")
            assert list_resp.code == 200
            payload = json.loads(list_resp.body)
            assert isinstance(payload["bus_epoch"], str) and payload["bus_epoch"]
            assert isinstance(payload["seq"], int) and payload["seq"] >= 3
            assert [j["attempt_id"] for j in payload["jobs"]] == [job1["attempt_id"], job2["attempt_id"]]
            assert payload["turns"] == [{
                "turn_id": "turn-1",
                "attempt_id": job2["attempt_id"],
                "rev": 2,
            }]
        finally:
            http.close()
            server.stop()
            await server.close_all_connections()
            close_workspace_app(app)

    asyncio.run(exercise())


def test_explainer_bundle_lean_sandbox_prefers_state_dir_with_cache_fallback(tmp_path):
    docs_root = tmp_path / "docs"
    state_dir = tmp_path / "state"
    cache_dir = tmp_path / "cache"
    docs_root.mkdir()
    state_dir.mkdir()
    cache_dir.mkdir()

    cfg = WorkspaceConfig(docs_root=docs_root, state_dir=state_dir, cache_dir=cache_dir, require_password=False)
    # Greenfield defaults to state_dir / lean-sandbox
    b1 = ExplainerBundle.from_workspace_config(cfg, attest_secret="a" * 64)
    try:
        assert b1._snippet._sandbox == state_dir / "lean-sandbox"
    finally:
        b1.close()

    # If only cache_dir/lean-sandbox exists, fall back so existing sandboxes are not orphaned
    (cache_dir / "lean-sandbox").mkdir()
    b2 = ExplainerBundle.from_workspace_config(cfg, attest_secret="a" * 64)
    try:
        assert b2._snippet._sandbox == cache_dir / "lean-sandbox"
    finally:
        b2.close()

    # Once state_dir/lean-sandbox exists, state_dir wins
    (state_dir / "lean-sandbox").mkdir()
    b3 = ExplainerBundle.from_workspace_config(cfg, attest_secret="a" * 64)
    try:
        assert b3._snippet._sandbox == state_dir / "lean-sandbox"
    finally:
        b3.close()

