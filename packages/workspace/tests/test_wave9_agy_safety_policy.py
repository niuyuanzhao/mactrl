"""Exercise authenticated sentinel policy routes with disposable files and mock gateway transport."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from tornado.httpclient import AsyncHTTPClient

from mpcore import fs
from mpgateway import agy_safety_sentinel
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel import ControlPanelBundle, ControlPanelOverrides, build_control_panel_service
from mpworkspace.control_panel.policies import PolicyValidators
from mpworkspace.control_panel.validators import PolicyInvalid
from test_wave8_control_panel import _serve

_PATH = "/api/ucp/agy-safety-policy"
_NOW = 1_000_000.0


class _Admin:
    def __init__(self) -> None:
        self.routes: dict[str, Any] | None = {}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.url.host == "gateway.invalid"
        self.calls.append((request.method, path))
        if path == "/__cpa/cooldowns":
            return httpx.Response(200, json={"available": True, "by_candidate": {}})
        assert path == "/__routes"
        if self.routes is None:
            raise httpx.ConnectError("fixture gateway unavailable", request=request)
        return httpx.Response(200, json=self.routes)


@asynccontextmanager
async def _panel(tmp_path: Path, admin: _Admin, path: Path | None) -> AsyncIterator[Any]:
    config = WorkspaceConfig(
        docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
        require_password=True,
        bundle_settings={"control-panel": {
            "gateway": {"admin_url": "http://gateway.invalid"},
            "policies": {"agy_safety_policy_file": path},
        }},
    )
    service = build_control_panel_service(config, overrides=ControlPanelOverrides(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(admin), trust_env=False),
        ucp={"clock": lambda: _NOW},
    ))
    bundle = ControlPanelBundle(service, background=False)
    app = create_workspace_app(config, bundles=(bundle,))
    auth = app.settings["workspace_auth"]
    http = AsyncHTTPClient(force_instance=True)
    try:
        async with _serve(app) as base:
            async def call(path: str = _PATH, data: bytes | None = None, *, authenticated: bool = True) -> Any:
                headers = {"Sec-Fetch-Site": "same-origin", "Accept": "application/json"}
                if authenticated:
                    headers["Cookie"] = f"{auth.cookie_name}={auth.issue_cookie_value()}"
                options = {"method": "GET"}
                if data is not None:
                    options = {"method": "POST", "body": data}
                    headers["Content-Type"] = "application/json"
                response = await http.fetch(base + path, headers=headers, raise_error=False, **options)
                body = json.loads(response.body) if response.headers["Content-Type"].startswith("application/json") else None
                return response.code, body, response.headers

            yield call
    finally:
        http.close()
        close_workspace_app(app)


@pytest.fixture
def policy_file(tmp_path: Path) -> Path:
    path = tmp_path / "agy-safety-policy.json"
    path.write_bytes(b'{"_comment":"keep this", "latch_breaker":true, "trip_threshold":3}\n')
    return path


def test_real_policy_validator_and_metadata_delegate_to_gateway() -> None:
    validators = PolicyValidators.real()
    defaults, verdicts = validators.agy_safety_metadata()
    assert defaults == agy_safety_sentinel.DEFAULT_POLICY
    assert defaults["latch_breaker"] is True and defaults["trip_threshold"] == 30
    assert validators.agy_safety_channel() == agy_safety_sentinel.GUARDED_CHANNEL
    assert verdicts == list(agy_safety_sentinel.ALLOWED_VERDICTS)
    assert validators.agy_safety(b'{"_comment":"ignored","enabled":false}') == {**defaults, "enabled": False}
    expected_default_verdicts = defaults["verdicts"].copy()
    expected_allowed_verdicts = verdicts.copy()
    defaults["verdicts"].clear()
    verdicts.clear()
    fresh_defaults, fresh_verdicts = validators.agy_safety_metadata()
    assert fresh_defaults["verdicts"] == expected_default_verdicts
    assert fresh_verdicts == expected_allowed_verdicts
    assert "introspectionVerdicts" not in fresh_defaults["verdicts"]
    assert "introspectionVerdicts" in fresh_verdicts
    with pytest.raises(PolicyInvalid, match="verdicts_unknown_verdict"):
        validators.agy_safety(b'{"verdicts":["unknown"]}')


def test_routes_mount_with_and_without_live_shared_breakers(tmp_path: Path, policy_file: Path, monkeypatch) -> None:
    # Only the normalization clock is controlled; auth and HTTP keep their ordinary clocks.
    from mpworkspace.control_panel import gateway

    monkeypatch.setattr(gateway, "time", type("TestTime", (), {"time": staticmethod(lambda: _NOW)}))
    admin = _Admin()
    live = {"channel": "watched-channel", "available": True, "runtime": {"window_hits": 2}}
    admin.routes = {
        "agy_safety_sentinel": live,
        "channel_breakers": {
            "watched-channel": {"reason": "locked", "latched": True, "until": _NOW + 80, "remaining_seconds": 80},
            "other-channel": {"reason": "timed", "latched": False, "until": _NOW + 8.1, "candidate": "private"},
            "explicit": {"remaining_seconds": 1.1, "until": _NOW + 900},
            "elapsed": {"until": _NOW - 1},
            "unknown-time": {"remaining_seconds": True, "until": None},
            "malformed": None,
        },
    }
    expected = {
        "watched-channel": {"reason": "locked", "latched": True},
        "other-channel": {"reason": "timed", "latched": False, "remaining_seconds": 9},
        "explicit": {"latched": False, "remaining_seconds": 2},
        "elapsed": {"latched": False, "remaining_seconds": 0},
        "unknown-time": {"latched": False},
    }

    async def run() -> None:
        async with _panel(tmp_path, admin, policy_file) as call:
            raw = policy_file.read_bytes()
            assert (await call(authenticated=False))[0] == 401
            assert (await call(data=b'{"enabled":false}', authenticated=False))[0] == 401
            assert admin.calls == [] and policy_file.read_bytes() == raw
            status, body, headers = await call(_PATH + "/")
            assert status == 200 and headers["Cache-Control"] == "no-store"
            assert body == {
                "ok": True, "sha256": sha256(raw).hexdigest(), "live": live, "channel_breakers": expected,
                "channel": agy_safety_sentinel.GUARDED_CHANNEL,
                "defaults": agy_safety_sentinel.DEFAULT_POLICY, "allowed_verdicts": list(agy_safety_sentinel.ALLOWED_VERDICTS),
                "policy": agy_safety_sentinel.validate(json.loads(raw)),
            }
            assert (await call("/api/ucp/routes"))[1]["channel_breakers"] == expected
            admin.routes = None
            status, down, headers = await call()
            assert status == 200 and headers["Cache-Control"] == "no-store"
            assert down == {**body, "live": None, "channel_breakers": {}}

    asyncio.run(run())


def test_policy_post_merges_preserves_inode_and_reports_live_match(tmp_path: Path, policy_file: Path) -> None:
    admin = _Admin()
    before = json.loads(policy_file.read_bytes())
    inode = policy_file.stat().st_ino
    patch = {"enabled": False, "trip_threshold": 5, "verdicts": ["embeddingVerdicts"]}
    new_doc = before | patch
    normalized = agy_safety_sentinel.validate(new_doc)
    digest = sha256((json.dumps(new_doc, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()

    async def run() -> None:
        async with _panel(tmp_path, admin, policy_file) as call:
            live = {"channel": "watched-channel", "file": {"sha256": digest, "serving_last_good": True}}
            admin.routes = {"agy_safety_sentinel": live}
            status, body, headers = await call(_PATH + "/", json.dumps(patch).encode())
            assert status == 200 and headers["Cache-Control"] == "no-store"
            assert body == {"ok": True, "sha256": digest, "policy": normalized, "live": live, "live_matched": False}
            assert policy_file.stat().st_ino == inode and json.loads(policy_file.read_bytes()) == new_doc
            assert sha256(policy_file.read_bytes()).hexdigest() == digest
            live["file"].clear()
            live["file"]["sha256"] = digest
            assert (await call(data=json.dumps(patch).encode()))[1]["live_matched"] is True
            admin.routes = None
            assert (await call(data=json.dumps(patch).encode()))[1] == {"ok": True, "sha256": digest, "policy": normalized}

    asyncio.run(run())


@pytest.mark.parametrize(("payload", "detail"), [
    (b"{broken", "invalid json object"), (b"[]", "invalid json object"), (b"{}", "invalid json object"),
    (b'{"trip_threshold":0}', "参数不合法：trip_threshold_out_of_range"),
    (b'{"log_path":"relative"}', "参数不合法：log_path_invalid"),
    (b'{"unexpected":true}', "参数不合法：agy_safety_policy_unknown_field"),
])
def test_bad_post_never_writes_or_touches_gateway(tmp_path: Path, policy_file: Path, payload: bytes, detail: str) -> None:
    admin = _Admin()
    old = policy_file.read_bytes()
    stat = policy_file.stat()

    async def run() -> None:
        async with _panel(tmp_path, admin, policy_file) as call:
            status, body, headers = await call(data=payload)
            assert status == 400 and headers["Cache-Control"] == "no-store"
            assert body == {"error": "bad_request", "detail": detail}
            assert not admin.calls

    asyncio.run(run())
    assert policy_file.read_bytes() == old
    after = policy_file.stat()
    assert (after.st_ino, after.st_mtime_ns) == (stat.st_ino, stat.st_mtime_ns)


def test_readback_mismatch_restores_exact_prior_bytes(tmp_path: Path, policy_file: Path, monkeypatch) -> None:
    admin = _Admin()
    before = policy_file.read_bytes()
    inode = policy_file.stat().st_ino
    read = fs._read_all_fd
    saw_new_bytes = False

    def fail_readback(fd: int) -> bytes:
        nonlocal saw_new_bytes
        data = read(fd)
        if os.fstat(fd).st_ino == inode and data != before:
            assert json.loads(data)["trip_threshold"] == 6
            saw_new_bytes = True
            return b"mismatched readback"
        return data

    monkeypatch.setattr(fs, "_read_all_fd", fail_readback)

    async def run() -> None:
        async with _panel(tmp_path, admin, policy_file) as call:
            status, body, _ = await call(data=b'{"trip_threshold":6}')
            assert status == 500
            assert body == {"error": "write_failed", "detail": "读回内容或 inode 不一致，已恢复原文"}
            assert not admin.calls

    asyncio.run(run())
    assert saw_new_bytes
    assert policy_file.read_bytes() == before and policy_file.stat().st_ino == inode


def test_unconfigured_does_not_contact_gateway(tmp_path: Path) -> None:
    admin = _Admin()

    async def run() -> None:
        async with _panel(tmp_path, admin, None) as call:
            for data in (None, b'{"enabled":false}'):
                status, body, headers = await call(data=data)
                assert (status, body) == (503, {"error": "unavailable", "detail": "无法读取 agy-safety-policy.json"})
                assert headers["Cache-Control"] == "no-store"
            assert not admin.calls

    asyncio.run(run())
