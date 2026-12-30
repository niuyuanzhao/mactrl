"""Isolated tests of condition alerts, bridge admin reads, and login job admission."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import stat
import sys

import httpx
import pytest
from tornado.httpclient import AsyncHTTPClient

from mpcore.credentials import CredentialBroker
from mpworkspace.__main__ import wire_bundle_peers
from mpworkspace.app import create_workspace_app, close_workspace_app
from mpworkspace.config import hash_password
from mpworkspace.control_panel import ControlPanelBundle, ControlPanelOverrides, alert_probes, build_control_panel_service
from mpworkspace.control_panel.alert_probes import _daemon_health_poll, _memory_poll
from mpworkspace.control_panel.alerts import AlertCenter, AlertCondition, AlertPoll, PanelAction
from mpworkspace.control_panel.web_bridges import BridgeLogin, BridgeSpec, WebBridge, WebBridges
from mpworkspace.proxy.admin_session import AISTUDIO_ADMIN, GEMINI_WEB_ADMIN
from test_wave8_control_panel import _config, _serve


def _condition(key="gateway:unreachable", severity="critical", **policy):
    return AlertCondition(id=key, source="gateway", severity=severity, title="title", detail="detail",
                          action=PanelAction(tab="models", label="action"), **policy)


def _sample(*conditions, scopes=("gateway:", "web-bridge:gw:account:")):
    return AlertPoll(conditions, observed=scopes)


async def _establish_clear(center):
    assert await center.observe(_sample()) == []
    assert await center.observe(_sample()) == []


def test_startup_baseline_stays_silent_across_restart_until_clear(tmp_path):
    async def check():
        now = [100.0]
        path = tmp_path / "alerts.json"
        account_scope = "web-bridge:gw:account:"
        locked_scope = "gateway:channel:"
        account = _condition(account_scope + "opaque:needs_login", confirm_polls=1)
        locked = _condition(locked_scope + "provider:locked")
        gw = _sample(locked, scopes=(locked_scope,))
        both = _sample(locked, account, scopes=(locked_scope, account_scope))
        center = AlertCenter(path, clock=lambda: now[0])
        # Only the lock scope is known at startup. An unknown account scope must not initialize.
        first = AlertPoll(gw.conditions, (account_scope,), gw.observed)
        assert await center.observe(first) == []
        assert await center.observe(first) == []
        center = AlertCenter(path, clock=lambda: now[0])
        for _ in range(3):
            now[0] += 60
            assert await center.observe(both) == []
        view = await center.snapshot()
        assert view["active"] == view["history"] == []

        # One verified clear and any number of unknowns cannot confirm recovery.
        clear = _sample(scopes=(account_scope,))
        assert await center.observe(clear) == []
        for _ in range(2):
            assert await center.observe(first) == []
        assert await center.observe(clear) == []
        assert await center.observe(both) == []

        # Two known clears remove only the account baseline, even across restart.
        assert await center.observe(clear) == []
        center = AlertCenter(path, clock=lambda: now[0])
        assert await center.observe(clear) == []
        assert (await center.snapshot())["history"] == []
        now[0] += 60
        raised, = await center.observe(both)
        assert raised.id == account.id
        center = AlertCenter(path, clock=lambda: now[0])
        assert await center.observe(both) == []
        assert [alert["id"] for alert in (await center.snapshot())["active"]] == [account.id]

    asyncio.run(check())


def test_unseen_scope_requires_two_clear_polls_before_it_can_raise(tmp_path):
    async def check():
        center = AlertCenter(tmp_path / "alerts.json")
        condition = _condition(confirm_polls=1)
        assert await center.observe(_sample()) == []
        assert await center.observe(AlertPoll(unobserved=("gateway:",))) == []
        assert await center.observe(_sample()) == []
        assert await center.observe(_sample(condition)) == []
        assert await center.observe(_sample(condition)) == []
        assert (await center.snapshot())["active"] == []

    asyncio.run(check())


def test_condition_hysteresis_refresh_resolution_and_reraise(tmp_path):
    async def check():
        now = [100.0]
        center = AlertCenter(tmp_path / "alerts.json", clock=lambda: now[0])
        condition = _condition()
        bad, good = _sample(condition), _sample()
        await _establish_clear(center)
        assert not await center.observe(bad)
        assert (await center.snapshot())["active"] == []
        await center.observe(good)
        assert not await center.observe(bad)
        now[0] += 60
        assert [a.id for a in await center.observe(bad)] == [condition.id]
        assert await center.ack(condition.id, 160.0) is True
        now[0] += 60
        assert not await center.observe(bad)
        raised = (await center.snapshot())["active"][0]
        assert (raised["since"], raised["last_seen"], raised["acked_at"]) == (160.0, 220.0, 160.0)
        assert not await center.observe(good)
        assert len((await center.snapshot())["active"]) == 1
        await center.observe(AlertPoll(unobserved=("gateway:",)))
        assert not await center.observe(good)
        assert len((await center.snapshot())["active"]) == 1
        now[0] += 60
        assert not await center.observe(good)
        view = await center.snapshot()
        assert view["counts"] == {"critical": 0, "warning": 0}
        assert view["history"][0]["resolved_at"] == 280.0
        assert not await center.observe(bad)
        now[0] += 60
        again, = await center.observe(bad)
        assert again.acked_at is None and again.since == 340.0

    asyncio.run(check())


def test_reminders_ack_and_restart(tmp_path):
    async def check():
        now = [1000.0]
        path = tmp_path / "alerts.json"
        center = AlertCenter(path, clock=lambda: now[0])
        critical = _condition("web-bridge:gw:account:one:needs_login", confirm_polls=1)
        warning = _condition("gateway:route:premium:degraded", "warning")
        poll = _sample(critical, warning)
        await _establish_clear(center)
        assert [a.id for a in await center.observe(poll)] == [critical.id]
        assert [a.id for a in await center.observe(poll)] == [warning.id]
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        for hours in (1, 2, 4, 8, 12, 12):
            center = AlertCenter(path, clock=lambda: now[0])
            assert not await center.observe(poll)
            now[0] += hours * 3600 - 1
            assert not await center.observe(poll)
            now[0] += 1
            assert [a.id for a in await center.observe(poll)] == [critical.id]
        assert await center.ack(critical.id, 1000.0) is True
        assert await center.ack("gone", 1000.0) is False
        acked = now[0]
        now[0] += 86400
        center = AlertCenter(path, clock=lambda: now[0])
        assert await center.ack(critical.id, 1000.0) is True
        assert not await center.observe(poll)
        assert (await center.snapshot())["active"][0]["acked_at"] == acked

    asyncio.run(check())


def test_ack_only_matches_the_current_occurrence(tmp_path):
    async def check():
        now = [100.0]
        center = AlertCenter(tmp_path / "alerts.json", clock=lambda: now[0])
        condition = _condition(confirm_polls=1)
        await _establish_clear(center)
        first, = await center.observe(_sample(condition))
        assert await center.ack(condition.id, first.since + 1) is False
        now[0] += 60
        await center.observe(_sample())
        await center.observe(_sample())
        now[0] = 50.0  # A wall-clock rollback must not let the old card match the new round.
        second, = await center.observe(_sample(condition))
        assert second.since > first.since
        assert await center.ack(condition.id, first.since) is False
        assert (await center.snapshot())["active"][0]["acked_at"] is None
        assert await center.ack(condition.id, second.since) is True
        assert (await center.snapshot())["active"][0]["acked_at"] == 50.0

    asyncio.run(check())


def test_reminders_skip_observed_clear_but_continue_when_unobserved(tmp_path):
    async def check():
        now = [1000.0]
        center = AlertCenter(tmp_path / "alerts.json", clock=lambda: now[0])
        poll = _sample(_condition())
        await _establish_clear(center)
        await center.observe(poll)
        await center.observe(poll)
        now[0] += 3600
        reminder, = await center.observe(AlertPoll(unobserved=("gateway:",)))
        assert reminder.last_seen == 1000.0
        now[0] += 7200
        assert await center.observe(_sample()) == []
        assert await center.observe(_sample()) == []
        assert (await center.snapshot())["counts"]["critical"] == 0

    asyncio.run(check())


def test_dwell_policy_keeps_brief_degradation_quiet(tmp_path):
    async def check():
        now = [0.0]
        center = AlertCenter(tmp_path / "alerts.json", clock=lambda: now[0])
        degraded = _sample(_condition("gateway:route:premium:degraded", "warning", dwell_s=600))
        await _establish_clear(center)
        for _ in range(10):
            assert await center.observe(degraded) == []
            now[0] += 60
        assert await center.observe(_sample()) == []
        for _ in range(10):
            assert await center.observe(degraded) == []
            now[0] += 60
        raised, = await center.observe(degraded)
        assert raised.since == 1200.0 and raised.severity == "warning"

    asyncio.run(check())


def test_chain_points_announce_moving_out_and_back(tmp_path):
    """Chain points are noticed both ways: out after the dwell, back once observed clear, baseline included,
    and a point removed from the routes (scope no longer observed) is not announced as back."""
    async def check():
        now = [0.0]
        center = AlertCenter(tmp_path / "alerts.json", clock=lambda: now[0])
        scope = "gateway:chain:"

        def point(name):
            return _condition(f"{scope}{name}:out", "warning", confirm_polls=1,
                              recovery_title=f"{name} back", recovery_detail=f"{name} rejoined")

        def chain(*names, listed=None):
            listed = names if listed is None else listed
            return AlertPoll(tuple(point(n) for n in names), observed=tuple(f"{scope}{n}:" for n in listed),
                             inventories=(scope,))

        # "old" was already out at startup: silent baseline.
        assert await center.observe(chain("old", listed=("old", "new", "gone"))) == []
        assert await center.observe(chain("old", listed=("old", "new", "gone"))) == []
        raised, = await center.observe(chain("old", "new", listed=("old", "new", "gone")))
        assert raised.id == f"{scope}new:out" and raised.title == "title"
        # "new" comes back: first clear poll waits, the second announces it.
        assert await center.observe(chain("old", listed=("old", "new", "gone"))) == []
        back, = await center.observe(chain("old", listed=("old", "new", "gone")))
        assert (back.id, back.title, back.detail) == (f"{scope}new:out", "new back", "new rejoined")
        history = (await center.snapshot())["history"]
        assert [(a["id"], a["title"]) for a in history] == [(f"{scope}new:out", "title")]
        # The baseline point coming back is a change too, and it gets its own history entry.
        assert await center.observe(chain(listed=("old", "gone"))) == []
        back, = await center.observe(chain(listed=("old", "gone")))
        assert back.title == "old back"
        assert (await center.snapshot())["history"][0]["title"] == "old back"
        # A point dropped from the routes while out retires silently.
        raised, = await center.observe(chain("gone", listed=("gone",)))
        assert raised.id == f"{scope}gone:out"
        assert await center.observe(chain(listed=())) == []
        assert await center.observe(chain(listed=())) == []
        assert (await center.snapshot())["active"] == []

    asyncio.run(check())


def test_history_retains_newest_200_for_14_days(tmp_path):
    async def check():
        now = [1000.0]
        path = tmp_path / "alerts.json"
        center = AlertCenter(path, clock=lambda: now[0])
        bulk = _sample(*(_condition(f"web-bridge:gw:account:{i}:needs_login", confirm_polls=1) for i in range(200)))
        await _establish_clear(center)
        await center.observe(bulk)
        await center.observe(_sample())
        await center.observe(_sample())
        now[0] += 3600
        newest = _condition("web-bridge:gw:account:new:needs_login", confirm_polls=1)
        await center.observe(_sample(newest))
        await center.observe(_sample())
        await center.observe(_sample())
        center = AlertCenter(path, clock=lambda: now[0])
        history = (await center.snapshot())["history"]
        assert len(history) == 200 and history[0]["id"] == newest.id
        now[0] = 1000 + 14 * 86400
        assert [a["id"] for a in (await center.snapshot())["history"]] == [newest.id]
        now[0] += 3600
        assert (await center.snapshot())["history"] == []

    asyncio.run(check())


class _Upstreams:
    def __init__(self):
        self.gw_state = "auth_required"
        self.a2a_state = "busy"
        self.online = True
        self.gw_logins = 0
        self.now = 1000.0
        self.routes = {
            "routes": {"premium": [
                {"model": "skipped", "enabled": False},
                {"model": "top", "channel": "channel-one", "upstream": "channel-one/top(high)"},
                {"model": "mid", "channel": "channel-two"},
            ], "fast": [{"model": "other", "channel": "channel-three"}]},
            "channel_breakers": {"channel-one": {"latched": True}, "channel-two": {"remaining_seconds": 20}},
            "cooldowns": {}, "fallbacks": {"premium": ["fast"]},
        }

    def transport(self, request):
        port, path = request.url.port, request.url.path
        if not self.online:
            return httpx.Response(503)
        if path == "/__routes":
            assert port == 9223
            return httpx.Response(200, json=self.routes)
        if path == "/api/auth/login":
            assert request.method == "POST" and json.loads(request.content)["password"] == "fake-password"
            assert request.headers.get("Origin") == f"http://127.0.0.1:{port}"
            assert port == 8007
            self.gw_logins += 1
            return httpx.Response(200, headers={"Set-Cookie": f"gw_admin=fake-{self.gw_logins}; Path=/"})
        assert path == "/api/accounts" and request.method == "GET"
        if port == 8007:
            if request.headers.get("Cookie") != "gw_admin=fake-2":
                return httpx.Response(401, json={"error": "admin_login_required"})
            return httpx.Response(200, json={"accounts": [{"account_id": "gw-id", "email": "test@example.invalid",
                "enabled": True, "state": self.gw_state, "last_error": "raw-error-not-for-display"}]})
        assert port == 2048
        return httpx.Response(200, json={"accounts": [{"id": "a2a-id", "label": "Test account",
            "enabled": True, "state": self.a2a_state},
            {"id": "a2a-disabled", "enabled": False, "state": "auth_required"}]})

    def bundle(self, tmp_path, program=None):
        routes = tmp_path / "routes.yaml"
        routes.write_text("routes: {}\npremium_routes: [premium]\n")
        section = {"policies": {"routes_file": str(routes)}, "proxies": {"admin_sessions": {"gw": {"password": {
            "name": "fake-ref", "source": "env", "location": "TEST_ADMIN"}}}}}
        if program is not None:
            section["gateway"] = {"docker_bin": str(program), "docker_config": str(tmp_path / "stack.yaml")}
        config = _config(tmp_path, section)
        service = build_control_panel_service(config, overrides=ControlPanelOverrides(
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.transport)),
            broker=CredentialBroker(env={"TEST_ADMIN": "fake-password"}),
        ))
        service.alerts._probes._clock = lambda: self.now
        return config, ControlPanelBundle(service)


_TOKEN_ID = re.compile(r"web-bridge:(gw|a2a):account:[0-9a-f]{32}:needs_login")
_IDENTIFIERS = ("gw-id", "a2a-id", "example.invalid", "Test account")


def test_account_alerts_use_keyed_tokens_without_identifiers(tmp_path):
    def fresh_bundle():
        upstream = _Upstreams()  # The fake gw only accepts its own second admin login.
        upstream.a2a_state = "auth_required"
        return upstream, upstream.bundle(tmp_path)[1]

    async def check():
        upstream, bundle = fresh_bundle()
        emitted = []
        bundle.set_alert_sink(lambda **notice: emitted.append(notice))
        try:
            upstream.gw_state = upstream.a2a_state = "ready"
            await bundle.service.alerts.poll()
            await bundle.service.alerts.poll()
            upstream.gw_state = upstream.a2a_state = "auth_required"
            await bundle.service.alerts.poll()
            pushed = [e for e in emitted if e["key"].startswith("web-bridge:")]
            assert len(pushed) == 2 and all(_TOKEN_ID.fullmatch(e["key"]) for e in pushed)
            stored = (tmp_path / "state" / "service-alerts.json").read_text()
            assert not any(value in stored or value in json.dumps(emitted, ensure_ascii=False)
                           for value in _IDENTIFIERS)
            key_file = tmp_path / "state" / "service-alert-account.key"
            assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
            first = {e["key"] for e in pushed}
        finally:
            bundle.close()
        _, again = fresh_bundle()
        try:
            assert {c.id for c in (await again.service.alerts._probes.poll()).conditions} >= first
        finally:
            again.close()
        key_file.chmod(0o644)
        _, unsafe = fresh_bundle()
        try:
            sample = await unsafe.service.alerts._probes.poll()
            assert not any(c.id.startswith("web-bridge:") for c in sample.conditions)
            assert {"web-bridge:gw:account:", "web-bridge:a2a:account:"} <= set(sample.unobserved)
        finally:
            unsafe.close()
        key_file.unlink()
        _, rotated = fresh_bundle()
        try:
            ids = {c.id for c in (await rotated.service.alerts._probes.poll()).conditions}
            assert not ids & first and len({i for i in ids if _TOKEN_ID.fullmatch(i)}) == 2
        finally:
            rotated.close()

    asyncio.run(check())


def test_probe_baseline_is_independent_for_a_new_premium_route(tmp_path):
    async def check():
        upstream = _Upstreams()
        _, bundle = upstream.bundle(tmp_path)
        alerts = bundle.service.alerts
        alerts._center._clock = lambda: upstream.now
        pushed = []
        bundle.set_alert_sink(lambda **notice: pushed.append(notice))
        try:
            await alerts.poll()
            await alerts.poll()
            # Change the premium inventory without ever observing the new route clear.
            paths = tmp_path / "routes.yaml"
            paths.write_text("routes: {}\npremium_routes: [premium, newly_premium]\n")
            upstream.routes["routes"]["newly_premium"] = list(upstream.routes["routes"]["premium"])
            await alerts.poll()
            upstream.now += 600
            await alerts.poll()
            upstream.now += 600
            await alerts.poll()
            view = (await alerts.status()).body
            assert pushed == view["active"] == view["history"] == []
        finally:
            bundle.close()

    asyncio.run(check())


def test_route_alerts_stay_unobserved_without_the_gateway_package(tmp_path, monkeypatch):
    """Without the optional gateway package, route and chain scopes are unobserved, never cleared; locks still report."""
    async def sample():
        upstream = _Upstreams()
        _, bundle = upstream.bundle(tmp_path)
        try:
            return await bundle.service.alerts._probes._gateway_poll()
        finally:
            bundle.close()

    scopes = ("gateway:route:", "gateway:chain:")
    with_gateway = asyncio.run(sample())
    assert not set(scopes) & set(with_gateway.unobserved)
    assert any(c.id.startswith(scopes) for c in with_gateway.conditions)
    monkeypatch.setitem(sys.modules, "mpgateway.config", None)
    without = asyncio.run(sample())
    assert set(scopes) <= set(without.unobserved) and without.inventories == ()
    assert not any(c.id.startswith(scopes) for c in without.conditions)
    assert [c.id for c in without.conditions] == ["gateway:channel:channel-one:locked"]


def test_bridge_reads_are_concurrent_and_capped():
    async def check():
        hanging = {2048}

        async def transport(request):
            if request.url.port in hanging:
                await asyncio.sleep(30)
            return httpx.Response(200, json={"accounts": []})

        def bridge(name, port, profile, id_key, label_key):
            spec = BridgeSpec(name, name, f"http://127.0.0.1:{port}", profile, id_key, label_key)
            return WebBridge(spec, CredentialBroker(env={}), refs=(None, None), timeout_s=0.5,
                             client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))

        bridges = WebBridges([bridge("gw", 8007, GEMINI_WEB_ADMIN, "account_id", "email"),
                              bridge("a2a", 2048, AISTUDIO_ADMIN, "id", "label")], BridgeLogin(None, timeout_s=30))
        loop = asyncio.get_running_loop()
        try:
            started = loop.time()
            gw, a2a = (await asyncio.wait_for(bridges.status(), 3.0)).body["bridges"]
            assert loop.time() - started < 1.5
            assert gw["reachable"] and not a2a["reachable"] and a2a["error"] == "读取服务账号状态超时"
            hanging.add(8007)
            started = loop.time()
            rows = (await asyncio.wait_for(bridges.status(), 3.0)).body["bridges"]
            assert loop.time() - started < 0.95 and not any(row["reachable"] for row in rows)
        finally:
            bridges.close()

    asyncio.run(check())


def test_bridge_session_retry_and_probe_conditions(tmp_path):
    async def check():
        upstream = _Upstreams()
        _, bundle = upstream.bundle(tmp_path)
        service = bundle.service
        try:
            status = (await service.web_bridges.status()).body["bridges"]
            assert [row["id"] for row in status] == ["gw", "a2a"]
            assert status[0]["accounts"][0]["needs_login"] is True
            assert status[0]["accounts"][0]["label"] == "test@example.invalid"
            assert "raw-error" not in str(status)
            assert status[1]["accounts"][0]["state"] == "ready"
            assert status[1]["accounts"][1]["state"] == "disabled"
            assert all(row["reachable"] and row["error"] is None for row in status)
            assert upstream.gw_logins == 2
            probes = service.alerts._probes
            upstream.a2a_state = "auth_required"
            by_id = {c.id: c for c in (await probes.poll()).conditions}
            accounts = sorted(key for key in by_id if key.startswith("web-bridge:"))
            assert [key.split(":")[1] for key in accounts] == ["a2a", "gw"]
            assert all(_TOKEN_ID.fullmatch(key) for key in accounts)
            # Every point of a premium chain that is out is its own condition; the disabled row is not in the chain.
            assert set(by_id) - set(accounts) == {"gateway:channel:channel-one:locked", "gateway:chain:top:out",
                                                  "gateway:chain:mid:out"}
            top = by_id["gateway:chain:top:out"]
            assert "premium 第 1 位" in top.detail and "premium → other" in top.detail
            assert top.recovery_title == "top 已在路由链中恢复可用" and "premium 第 1 位" in top.recovery_detail
            assert "premium 第 2 位" in by_id["gateway:chain:mid:out"].detail
            assert by_id["gateway:channel:channel-one:locked"].action.tab == "models"
            upstream.routes["channel_breakers"].clear()
            upstream.routes["cooldowns"]["channel-one-top"] = upstream.now + 1
            chain = {c.id: c for c in (await probes.poll()).conditions if c.id.startswith("gateway:")}
            assert set(chain) == {"gateway:chain:top:out"} and "premium → mid" in chain["gateway:chain:top:out"].detail
            upstream.now += 1
            assert not any(c.id.startswith("gateway:") for c in (await probes.poll()).conditions)
            # A lapsed cooldown without a success since the last failures is not a recovery.
            upstream.routes["unproven"] = {"channel-one-top": 6}
            assert {c.id for c in (await probes.poll()).conditions if c.id.startswith("gateway:")} == {
                "gateway:chain:top:out"}
            upstream.routes["unproven"] = {"channel-one-top": 1}
            assert not any(c.id.startswith("gateway:") for c in (await probes.poll()).conditions)
            # With every candidate of the chain and its fallback out, the route itself is exhausted.
            upstream.routes["unproven"] = {"top": 2, "mid": 2, "other": 2}
            sample = {c.id: c for c in (await probes.poll()).conditions}
            assert sample["gateway:route:premium:exhausted"].severity == "critical"
            assert "无可用候选" in sample["gateway:chain:top:out"].detail
            upstream.routes["unproven"] = {}
            upstream.online = False
            sample = await probes.poll()
            assert {c.id for c in sample.conditions} == {"gateway:unreachable", "web-bridge:gw:unreachable",
                                                         "web-bridge:a2a:unreachable"}
            assert set(sample.unobserved) == {"gateway:route:", "gateway:chain:", "gateway:channel:",
                                              "web-bridge:gw:account:", "web-bridge:a2a:account:"}
        finally:
            bundle.close()

    asyncio.run(check())


def _program(tmp_path, mode):
    script = tmp_path / f"fake-{mode}"
    script.write_text(f"#!{sys.executable}\n" + r'''
import json, signal, sys, time
from pathlib import Path
mode = Path(sys.argv[0]).name.removeprefix('fake-')
assert sys.argv[1:3] == ['--config', str(Path(sys.argv[0]).parent / 'stack.yaml')]
assert sys.argv[3:5] == ['gemini-web', 'login']
def emit(**event):
    print(json.dumps(event), flush=True)
if sys.argv[5:] == ['--cancel']:
    assert not Path(sys.argv[0] + '.pid').exists()
    sweep = Path(sys.argv[0] + '.sweep')
    if mode == 'retry-cancel' and not sweep.exists():
        sweep.touch()
        emit(event='result', ok=False, error='already_running', message='Still running')
        sys.exit(3)
    sweep.write_text('done')
    emit(event='result', ok=True)
    sys.exit(0)
assert sys.argv[5] == '--timeout-s'
if mode == 'leftover' and not Path(sys.argv[0] + '.sweep').exists():
    emit(event='result', ok=False, error='leftover_helper', message='Leftover helper')
    sys.exit(3)
if mode == 'wait':
    marker = Path(sys.argv[0] + '.pid')
    def stop(_sig, _frame):
        marker.unlink()
        emit(event='result', ok=False, error='cancelled')
        sys.exit(1)
    signal.signal(signal.SIGTERM, stop)
    marker.write_text(str(__import__('os').getpid()))
print('not a JSON event', flush=True)
emit(event='phase', phase='waiting_login', message='Waiting for sign-in', url_hint='gwlogin', cookie='not for relay')
if mode == 'wait':
    time.sleep(30)
elif mode == 'failure':
    emit(event='result', ok=False, error='verification_failed', message='Verification failed')
    sys.exit(2)
elif mode == 'invalid-success':
    emit(event='result', ok=True, state='auth_required')
elif mode == 'cleanup-failure':
    emit(event='result', ok=False, error='cleanup_failed', message='Cleanup incomplete')
    sys.exit(1)
elif mode == 'silent-exit':
    sys.exit(1)
else:
    emit(event='result', ok=True, account='gw-id', state='ready')
''')
    script.chmod(0o700)
    return script


def test_login_unavailable_without_container_cli():
    async def check():
        job = BridgeLogin(None, timeout_s=30)
        assert not job.available
        assert (await job.start({})).body["error"] == "login_unavailable"
        assert (await job.cancel({})).status == 503
        assert job.snapshot()["state"] == "idle"

    asyncio.run(check())


@pytest.mark.parametrize(("mode", "expected", "pending"), [
    ("success", "done", False), ("failure", "failed", False), ("invalid-success", "failed", False),
    ("cleanup-failure", "failed", True), ("silent-exit", "failed", True)])
def test_login_subprocess_requires_exit_and_ready(tmp_path, mode, expected, pending):
    async def check():
        argv = [str(_program(tmp_path, mode)), "--config", str(tmp_path / "stack.yaml"), "gemini-web", "login"]
        job = BridgeLogin(argv, timeout_s=30)
        try:
            assert (await job.start({})).status == 202
            assert (await job.start({})).status == 409
            await asyncio.wait_for(asyncio.shield(job._job), 5.0)
            status = job.snapshot()
            assert status["state"] == expected and status["finished_at"] >= status["started_at"]
            assert status["cleanup_pending"] is pending
            assert "url_hint" not in status
            if mode == "failure":
                assert status["message"] == "Verification failed"
        finally:
            if job.snapshot()["state"] == "running":
                await job.cancel({})

    asyncio.run(check())


def test_leftover_helper_requires_sweep_before_next_start(tmp_path):
    async def check():
        argv = [str(_program(tmp_path, "leftover")), "--config", str(tmp_path / "stack.yaml"), "gemini-web", "login"]
        job = BridgeLogin(argv, timeout_s=30)
        assert (await job.start({})).status == 202
        await asyncio.wait_for(asyncio.shield(job._job), 5.0)
        status = job.snapshot()
        assert (status["state"], status["cleanup_pending"], status["message"]) == ("failed", True, "Leftover helper")
        blocked = await job.start({})
        assert blocked.status == 409 and blocked.body["error"] == "cleanup_pending"
        swept = await job.cancel({})
        assert swept.status == 200 and swept.body["login"]["cleanup_pending"] is False
        assert (await job.start({})).status == 202
        await asyncio.wait_for(asyncio.shield(job._job), 5.0)
        assert job.snapshot()["state"] == "done"

    asyncio.run(check())


def test_login_cancel_retry_replaces_stale_teardown_failure(tmp_path):
    async def check():
        now = [10.0]
        program = _program(tmp_path, "retry-cancel")
        argv = [str(program), "--config", str(tmp_path / "stack.yaml"), "gemini-web", "login"]
        job = BridgeLogin(argv, timeout_s=30, clock=lambda: now[0])
        failed = await job.cancel({})
        assert failed.status == 503 and failed.body["login"]["message"] == "Still running"
        assert failed.body["login"]["cleanup_pending"] is True
        blocked = await job.start({})
        assert blocked.status == 409 and blocked.body["error"] == "cleanup_pending"
        now[0] += 1
        cleaned = await job.cancel({})
        assert cleaned.status == 200 and cleaned.body["login"]["cleanup_pending"] is False
        assert cleaned.body["login"]["message"] != failed.body["login"]["message"]
        assert job.snapshot()["finished_at"] == 11.0

    asyncio.run(check())


def test_authenticated_routes_login_cancel_and_alert_sink(tmp_path):
    async def check():
        program = _program(tmp_path, "wait")
        upstream = _Upstreams()
        config, bundle = upstream.bundle(tmp_path, program)
        salt, digest = hash_password("test-password")
        config = config.model_copy(update={"require_password": True, "password_salt": salt,
            "password_hash": digest, "cookie_secret": "test-cookie-secret" * 2})
        alerts, login = bundle.service.alerts, bundle.service.web_bridges.login
        emitted = []

        class Peer:
            def service_alert(self, **kwargs):
                emitted.append(kwargs)

        assert wire_bundle_peers({"control-panel": bundle}) == []
        breakers = upstream.routes["channel_breakers"]
        upstream.routes["channel_breakers"] = {}
        upstream.gw_state = "ready"
        await alerts.poll()
        await alerts.poll()
        upstream.gw_state = "auth_required"
        upstream.routes["channel_breakers"] = breakers
        await alerts.poll()
        assert wire_bundle_peers({"control-panel": bundle, "notifications": Peer()}) == ["control-panel->notifications"]
        await alerts.poll()
        # A degraded premium route needs its dwell time; the latched channel needs two polls.
        assert [e["key"] for e in emitted] == ["gateway:channel:channel-one:locked"]
        assert emitted[0]["severity"] == "critical" and emitted[0]["title"] == "网关渠道已锁定"
        job, = bundle.background_jobs(config)
        assert (job.name, job.interval_s, job.initial_delay_s) == ("service-alerts", 60.0, 30.0)
        app = create_workspace_app(config, bundles=(bundle,))
        http = AsyncHTTPClient(force_instance=True)
        try:
            async with _serve(app) as base:
                fetch = {"Sec-Fetch-Site": "same-origin"}
                assert (await http.fetch(base + "/api/alerts", headers=fetch, raise_error=False)).code == 401
                assert (await http.fetch(base + "/api/web-bridges/gw/login", method="POST", body="{}",
                                         headers=fetch, raise_error=False)).code == 401
                response = await http.fetch(base + "/login", method="POST", follow_redirects=False, raise_error=False,
                    headers={"Sec-Fetch-Site": "same-origin", "Content-Type": "application/x-www-form-urlencoded"},
                    body="username=workspace&password=test-password&next=/")
                assert response.code == 302
                headers = {"Sec-Fetch-Site": "same-origin", "Cookie": response.headers["Set-Cookie"].split(";")[0],
                           "Content-Type": "application/json"}

                async def request(path, payload=None):
                    args = {} if payload is None else {"method": "POST", "body": json.dumps(payload)}
                    res = await http.fetch(base + path, headers=headers, raise_error=False, **args)
                    return res.code, json.loads(res.body)

                assert (await request("/api/alerts/ack", {"id": 123, "since": 1}))[0] == 400
                code, view = await request("/api/alerts")
                login_alert = next(a for a in view["active"] if a["action"]["tab"] == "gw")
                key, since = login_alert["id"], login_alert["since"]
                assert _TOKEN_ID.fullmatch(key)
                assert (await request("/api/alerts/ack", {"id": key}))[0] == 400
                assert (await request("/api/alerts/ack", {"id": key, "since": True}))[0] == 400
                assert await request("/api/alerts/ack", {"id": key, "since": since + 1}) == (
                    200, {"ok": True, "stale": True})
                assert await request("/api/alerts/ack", {"id": key, "since": since}) == (200, {"ok": True})
                code, view = await request("/api/alerts")
                assert code == 200 and view["counts"] == {"critical": 2, "warning": 0}
                assert next(a for a in view["active"] if a["id"] == key)["acked_at"] is not None
                code, status = await request("/api/web-bridges/gw/login", {})
                assert code == 202 and status["login"]["phase"] == "starting"
                assert (await request("/api/web-bridges/gw/login", {}))[0] == 409
                async with asyncio.timeout(5.0):
                    while login.snapshot()["phase"] != "waiting_login":
                        await asyncio.sleep(0.01)
                code, status = await request("/api/web-bridges")
                running = status["bridges"][0]["login"]
                assert code == 200 and running["phase"] == "waiting_login"
                assert running["url_hint"] == "gwlogin" and "cookie" not in running
                code, status = await request("/api/web-bridges/gw/login/cancel", {})
                assert code == 200 and status["login"]["state"] == "failed"
                assert Path(str(program) + ".sweep").read_text() == "done"
                assert not Path(str(program) + ".pid").exists()
                assert (await request("/api/web-bridges/gw/login/cancel", {}))[0] == 200
        finally:
            if login.snapshot()["state"] == "running":
                await login.cancel({})
            http.close()
            close_workspace_app(app)

    asyncio.run(check())


def test_memory_health_file_raises_clears_and_never_guesses(tmp_path):
    health = tmp_path / "memory" / "health.json"
    scopes = ("memory:copy-failing", "memory:copy-blocked")
    assert _memory_poll(health) == AlertPoll(observed=scopes)
    health.parent.mkdir()
    for failures, blocked, raised in ((3, False, scopes[:1]), (2, True, scopes[1:]), (0, False, ()), (4, True, scopes)):
        health.write_text(json.dumps({"copy_failures": failures, "copy_blocked": blocked}))
        poll = _memory_poll(health)
        assert tuple(condition.id for condition in poll.conditions) == raised and poll.observed == scopes
    assert "已连续失败 4 次" in poll.conditions[0].detail and {condition.action.tab for condition in poll.conditions} == {"memory"}
    for text in ('{"copy_failures": true, "copy_blocked": false}', '{"copy_failures": 1}', "[]", "{"):
        health.write_text(text)
        assert _memory_poll(health) == AlertPoll(unobserved=scopes)


def test_memory_alert_reaches_the_center(tmp_path):
    async def check():
        upstream = _Upstreams()
        _, bundle = upstream.bundle(tmp_path)
        alerts = bundle.service.alerts
        health = alerts._probes._memory_health
        try:
            await alerts.poll()
            await alerts.poll()
            health.parent.mkdir(parents=True, exist_ok=True)
            health.write_text('{"copy_failures": 3, "copy_blocked": false}')
            await alerts.poll()
            assert "memory:copy-failing" in {row["alert"]["id"] if "alert" in row else row["id"]
                                         for row in (await alerts.status()).body["active"]}
        finally:
            health.unlink(missing_ok=True)
            bundle.close()

    asyncio.run(check())


def _write_daemon_report(path, status="ok", updated_at=1000, **fields):
    path.write_text(json.dumps({"status": status, "updated_at": updated_at, **fields}))


def test_daemon_health_missing_empty_and_unreadable_directory(tmp_path):
    root = tmp_path / "daemon-health"
    empty = AlertPoll(inventories=("daemon:",))
    assert _daemon_health_poll(root, 1000) == empty
    root.mkdir()
    assert _daemon_health_poll(root, 1000) == empty
    root.rmdir()
    target = tmp_path / "other"
    target.mkdir()
    _write_daemon_report(target / "worker.json", "warning", title="Do not read through a symlink")
    root.symlink_to(target, target_is_directory=True)
    assert _daemon_health_poll(root, 1000) == AlertPoll(unobserved=("daemon:",))


@pytest.mark.parametrize("text", [
    "{", "[]", '{"status":"ok"}', '{"status":"fail","updated_at":1000}',
    '{"status":"ok","updated_at":1000,"unknown_field":1}',
    '{"status":"warning","updated_at":1000}', '{"status":"critical","title":"  ","updated_at":1000}',
    '{"status":"ok","updated_at":true}', '{"status":"ok","updated_at":"1000"}',
    '{"status":"ok","updated_at":"2026-01-02T03:04:05"}',
    '{"status":"ok","updated_at":"2026-01-02T03:04:05-01:00"}',
    '{"status":"ok","updated_at":1e999}', '{"status":"ok","updated_at":1000,"stale_after_seconds":true}',
    '{"status":"ok","updated_at":1000,"stale_after_seconds":0}',
    '{"status":"ok","updated_at":1000,"stale_after_seconds":null}',
    '{"status":"ok","updated_at":1000,"action":{"kind":"panel","tab":"models"}}',
    '{"status":"ok","updated_at":1000,"detail":9}',
])
def test_invalid_daemon_reports_are_unknown(tmp_path, text):
    (tmp_path / "worker.json").write_text(text)
    assert _daemon_health_poll(tmp_path, 1000) == AlertPoll(unobserved=("daemon:worker:",), inventories=("daemon:",))


def test_daemon_health_refuses_unsafe_entries_and_reads_size_boundary(tmp_path):
    target = tmp_path / "worker.json"
    report = '{"status":"warning","title":"Check worker","updated_at":1000}'
    target.write_text(report.ljust(64 * 1024))
    (tmp_path / "link.json").symlink_to(target)
    (tmp_path / "dir.json").mkdir()
    os.mkfifo(tmp_path / "pipe.json")
    (tmp_path / "oversize.json").write_text(report.ljust(64 * 1024 + 1))
    for name in (".hidden.json", "worker:unsafe.json", "has spaces.json", "A" * 65 + ".json", "notes.txt"):
        (tmp_path / name).write_text(report)
    sample = _daemon_health_poll(tmp_path, 1000)
    condition, = sample.conditions
    assert (condition.id, condition.source, condition.title) == ("daemon:worker:status", "worker", "Check worker")
    assert sample.observed == ("daemon:worker:",)
    assert set(sample.unobserved) == {"daemon:dir:", "daemon:link:", "daemon:oversize:", "daemon:pipe:"}


def test_daemon_health_lifecycle_reaches_workspace_center(tmp_path):
    async def check():
        upstream = _Upstreams()
        config, bundle = upstream.bundle(tmp_path)
        root = config.state_dir.parent / "daemon-health"
        root.mkdir()
        path = root / "worker.v2.json"
        scopes = ("daemon:worker.v2:",)
        key = "daemon:worker.v2:status"
        alerts = bundle.service.alerts
        alerts._center._clock = lambda: upstream.now
        pushed = []
        bundle.set_alert_sink(lambda **notice: pushed.append(notice))

        async def active():
            return [row for row in (await alerts.status()).body["active"] if row["id"].startswith("daemon:")]

        try:
            assert alerts._probes._memory_health.parent.parent == root.parent
            _write_daemon_report(path, recovery_title="Worker recovered", recovery_detail="Queue is draining.")
            sample = await alerts._probes.poll()
            assert set(scopes) <= set(sample.observed)
            assert "daemon:" in sample.inventories and not any(c.id.startswith("daemon:") for c in sample.conditions)
            await alerts.poll()
            await alerts.poll()
            _write_daemon_report(path, "warning", title="Queue backing up", service="Worker V2",
                                 detail="Jobs are delayed.", action="Inspect the worker logs.")
            await alerts.poll()
            assert await active() == []
            await alerts.poll()
            warning, = await active()
            assert (warning["id"], warning["source"], warning["severity"], warning["title"]) == (
                key, "Worker V2", "warning", "Queue backing up")
            assert warning["detail"] == "Jobs are delayed.\n\nInspect the worker logs." and warning["action"] is None

            upstream.now += 60
            _write_daemon_report(path, "critical", title="Worker stalled", recovery_title="Worker recovered",
                                 recovery_detail="Queue is draining.")
            await alerts.poll()
            critical, = await active()
            assert (critical["id"], critical["severity"], critical["since"]) == (key, "critical", warning["since"])
            upstream.now += 3600
            await alerts.poll()
            assert [notice["severity"] for notice in pushed if notice["key"] == key] == ["warning", "critical"]

            _write_daemon_report(path, recovery_title="Worker recovered", recovery_detail="Queue is draining.")
            await alerts.poll()
            assert len(await active()) == 1
            await alerts.poll()
            assert await active() == []
            assert pushed[-1] == {"key": key, "title": "Worker recovered", "body": "Queue is draining.",
                                  "severity": "critical"}
            resolved, = [row for row in (await alerts.status()).body["history"] if row["id"] == key]
            assert resolved["resolved_at"] == upstream.now
        finally:
            bundle.close()

    asyncio.run(check())


def test_daemon_health_stale_boundary_and_recovery(tmp_path):
    async def check():
        now = [0.5]
        center = AlertCenter(tmp_path / "alerts.state", clock=lambda: now[0])
        path = tmp_path / "worker.json"
        key = "daemon:worker:stale"

        async def poll():
            return await center.observe(_daemon_health_poll(tmp_path, now[0]))

        _write_daemon_report(path, updated_at="1970-01-01T00:00:00.5Z", stale_after_seconds=10)
        assert await poll() == []
        now[0] = 10.5
        assert _daemon_health_poll(tmp_path, now[0]).conditions == ()
        assert await poll() == []
        now[0] += 0.01
        assert await poll() == []
        stale, = await poll()
        assert (stale.id, stale.severity, stale.title) == (key, "warning", "worker 长时间未上报状态")

        _write_daemon_report(path, "critical", updated_at=0.5, stale_after_seconds=10, title="Worker stalled")
        assert [(c.id, c.severity) for c in _daemon_health_poll(tmp_path, now[0]).conditions] == [
            ("daemon:worker:status", "critical"), (key, "warning"),
        ]
        _write_daemon_report(path, updated_at=now[0], stale_after_seconds=10)
        assert await poll() == []
        back, = await poll()
        assert (back.id, back.title) == (key, "worker 状态上报已恢复")
        assert (await center.snapshot())["active"] == []

    asyncio.run(check())


def test_unknown_daemon_report_does_not_recover_and_removal_retires(tmp_path, monkeypatch):
    async def check():
        root = tmp_path / "daemon-health"
        root.mkdir()
        center = AlertCenter(tmp_path / "alerts.state")
        bad, good = root / "worker.json", root / "other.json"
        _write_daemon_report(bad)
        _write_daemon_report(good)

        async def poll():
            return await center.observe(_daemon_health_poll(root, 1000))

        await poll()
        await poll()
        _write_daemon_report(bad, "warning", title="Worker is unhealthy")
        _write_daemon_report(good, "warning", title="Other is unhealthy")
        await poll()
        assert {a.id for a in await poll()} == {"daemon:worker:status", "daemon:other:status"}
        _write_daemon_report(bad)
        assert await poll() == []  # First clear sample alone cannot recover.
        bad.write_text("{")
        _write_daemon_report(good)
        assert await poll() == []
        recovered, = await poll()
        assert (recovered.id, recovered.title) == ("daemon:other:status", "other 已恢复正常")
        assert [row["id"] for row in (await center.snapshot())["active"]] == ["daemon:worker:status"]

        _write_daemon_report(bad)
        original = alert_probes.open_scoped_regular

        def deny_worker(name, *, dir_fd):
            if name == bad.name:
                raise PermissionError("fake unreadable report")
            return original(name, dir_fd=dir_fd)

        with monkeypatch.context() as patch:
            patch.setattr(alert_probes, "open_scoped_regular", deny_worker)
            assert await poll() == []
            assert await poll() == []
        assert await poll() == []  # Must still confirm two known samples.
        assert len((await center.snapshot())["active"]) == 1
        bad.unlink()
        assert await poll() == []
        assert await poll() == []  # Removal retires silently, never sends a recovered notification.
        view = await center.snapshot()
        assert view["active"] == [] and {row["id"] for row in view["history"]} == {
            "daemon:worker:status", "daemon:other:status"}

    asyncio.run(check())
