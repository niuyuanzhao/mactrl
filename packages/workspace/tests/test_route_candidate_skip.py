"""Per-route candidate skip: `enabled: false` written in place, only that line changes, gateway honours it."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from mpgateway.config import GatewayConfigLoader
from mpworkspace.control_panel import policies as policies_module
from mpworkspace.control_panel import policy_io
from mpworkspace.control_panel.policies import PolicyPanel, PolicyValidators
from mpworkspace.control_panel.policy_io import RoutesFile, check_candidate
from mpworkspace.control_panel.settings import PolicySettings
from mpworkspace.control_panel.validators import gateway_candidate_key, gateway_routes_validator

pytestmark = pytest.mark.skipif(policy_io._RuamelYAML is None, reason="route rewrites need ruamel.yaml")

ROUTES = """\
# Architecture note that must survive.
search:
  route: fast
routes:
  # Lead-in comment for reasoning.
  reasoning:
  - upstream: claude-api/model-a
    provider: anthropic
    image: true
    efforts: {low: low, medium: medium, high: high, xhigh: xhigh, max: max}
  # Inter-candidate comment.
  - upstream: antigravity/model-b-high
    provider: gemini
    image: false
    efforts: {low: 1024, medium: 8192, high: 64000, xhigh: 64000, max: 64000}
  fast:
  - upstream: antigravity/model-b-high
    provider: gemini
    image: false
    efforts: {low: low, medium: low, high: low, xhigh: low, max: low}
  - upstream: openai/model-c(low)
    provider: openai
    image: false
    efforts: {low: minimal, medium: minimal, high: minimal, xhigh: minimal, max: minimal}
    input_budget: 90000
fallbacks:
  reasoning: [fast]
"""


def _routes(tmp_path: Path, text: str = ROUTES) -> tuple[Path, RoutesFile]:
    path = tmp_path / "routes.yaml"
    path.write_text(text, encoding="utf-8")
    return path, RoutesFile(path, gateway_routes_validator)


def _key(model: str):
    return lambda upstream: gateway_candidate_key(upstream) == model


def test_disable_adds_exactly_one_line_in_place_and_enable_restores_the_bytes(tmp_path: Path) -> None:
    path, routes = _routes(tmp_path)
    inode = os.stat(path).st_ino
    good, detail, matched = routes.set_enabled("reasoning", _key("antigravity-model-b-high"), False)
    assert (good, detail, matched) == (True, "", 1)
    after = path.read_text(encoding="utf-8")
    assert os.stat(path).st_ino == inode
    before_lines, after_lines = ROUTES.splitlines(), after.splitlines()
    assert len(after_lines) == len(before_lines) + 1
    added = [line for line in after_lines if line not in before_lines]
    assert added == ["    enabled: false"]
    doc = yaml.safe_load(after)
    assert doc["routes"]["reasoning"][1]["enabled"] is False
    # The same model in another route is untouched.
    assert "enabled" not in doc["routes"]["fast"][0]
    table = GatewayConfigLoader(path).table()
    assert table.route_candidate_ids("reasoning") == ["claude-api-model-a"]
    assert table.route_candidate_ids("fast") == ["antigravity-model-b-high", "openai-model-c"]
    # Re-enabling is byte-for-byte the original file.
    good, detail, matched = routes.set_enabled("reasoning", _key("antigravity-model-b-high"), True)
    assert good and matched == 1
    assert path.read_text(encoding="utf-8") == ROUTES
    assert os.stat(path).st_ino == inode


def test_the_effort_suffixed_upstream_and_its_input_budget_survive_a_skip(tmp_path: Path) -> None:
    path, routes = _routes(tmp_path)
    good, _detail, matched = routes.set_enabled("fast", _key("openai-model-c"), False)
    assert good and matched == 1
    item = yaml.safe_load(path.read_text())["routes"]["fast"][1]
    assert item == {"upstream": "openai/model-c(low)", "provider": "openai", "image": False,
                    "efforts": {"low": "minimal", "medium": "minimal", "high": "minimal", "xhigh": "minimal",
                                "max": "minimal"},
                    "input_budget": 90000, "enabled": False}


def test_refusals_never_touch_the_file(tmp_path: Path) -> None:
    path, routes = _routes(tmp_path)
    assert routes.set_enabled("ghost", _key("claude-api-model-a"), False)[:2] == (
        False, "route 'ghost' 不在 routes.yaml 中")
    assert routes.set_enabled("fast", _key("claude-api-model-a"), False) == (
        False, "candidate is not in this route", 0)
    assert path.read_text() == ROUTES
    # A gateway rejection never reaches the disk.

    def reject(_data: bytes) -> Any:
        raise policy_io.PolicyInvalid("rejected by consumer")

    good, detail, _ = RoutesFile(path, reject).set_enabled("fast", _key("openai-model-c"), False)
    assert not good and "rejected by consumer" in detail and path.read_text() == ROUTES


def test_keys_the_route_editor_does_not_know_and_an_existing_enabled_line_are_handled_in_place(tmp_path: Path) -> None:
    odd = ROUTES.replace("    input_budget: 90000\n", "    input_budget: 90000\n    note: keep me\n").replace(
        "    image: true\n", "    image: true\n    enabled: true\n")
    path, routes = _routes(tmp_path, odd)
    good, _detail, _ = routes.set_enabled("fast", _key("openai-model-c"), False)
    assert good
    assert path.read_text() == odd.replace("    note: keep me\n", "    note: keep me\n    enabled: false\n")
    good, _detail, _ = routes.set_enabled("reasoning", _key("claude-api-model-a"), False)
    assert good and "    image: true\n    enabled: false\n" in path.read_text()
    good, _detail, _ = routes.set_enabled("reasoning", _key("claude-api-model-a"), True)
    assert good and "    image: true\n    efforts:" in path.read_text()
    # Turning on a candidate that is already on is a no-op that writes nothing.
    before = path.read_text()
    assert routes.set_enabled("reasoning", _key("claude-api-model-a"), True) == (True, "", 1)
    assert path.read_text() == before


def test_route_editor_round_trips_enabled_false_and_validates_its_type() -> None:
    eff = "{low: a, medium: b, high: c, xhigh: d, max: e}"
    base = {"upstream": "openai/m", "provider": "openai", "efforts": eff}
    assert "enabled" not in check_candidate(0, base)[0]
    assert "enabled" not in check_candidate(0, {**base, "enabled": True})[0]
    assert check_candidate(0, {**base, "enabled": False})[0]["enabled"] is False
    assert check_candidate(0, {**base, "enabled": "no"}) == (None, "models[0].enabled must be true or false")


def test_route_editor_save_keeps_a_skip(tmp_path: Path) -> None:
    path, routes = _routes(tmp_path)
    eff = "{low: minimal, medium: minimal, high: minimal, xhigh: minimal, max: minimal}"
    good, detail = routes.set_candidates("fast", [
        {"upstream": "openai/model-c(low)", "provider": "openai", "image": False, "efforts": eff,
         "input_budget": 90000, "enabled": False}])
    assert good, detail
    assert yaml.safe_load(path.read_text())["routes"]["fast"] == [
        {"upstream": "openai/model-c(low)", "provider": "openai", "image": False,
         "efforts": {"low": "minimal", "medium": "minimal", "high": "minimal", "xhigh": "minimal", "max": "minimal"},
         "input_budget": 90000, "enabled": False}]


class _FakeAdmin:
    """`/__routes` answers from the routes file through the gateway's own table (what the real one shows)."""

    def __init__(self, path: Path, *, stale: bool = False) -> None:
        self.path = path
        self.stale = stale
        self.snapshot = path.read_text()
        self.calls = 0

    async def json_request(self, endpoint: str, payload: Any = None, timeout: float = 5.0) -> tuple[int, dict]:
        assert endpoint == "/__routes"
        self.calls += 1
        source = self.path if not self.stale else None
        table_path = self.path
        if source is None:
            table_path = self.path.with_name("stale.yaml")
            table_path.write_text(self.snapshot)
        table = GatewayConfigLoader(table_path).table()
        from mpgateway.config import member_enabled, safe_name, species_of
        routes = {name: [{"model": safe_name(species_of(str(m["upstream"]))), "enabled": member_enabled(m)}
                         for m in table.members[name]] for name in table.route_order}
        return 200, {"routes": routes}


def _panel(path: Path, admin: _FakeAdmin) -> PolicyPanel:
    return PolicyPanel(PolicySettings(routes_file=path), admin, RoutesFile(path, gateway_routes_validator),
                       validators=PolicyValidators.real())


def test_endpoint_writes_then_reports_live_only_after_the_gateway_shows_it(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    path, _ = _routes(tmp_path)
    admin = _FakeAdmin(path)
    panel = _panel(path, admin)

    async def run() -> None:
        reply = await panel.routes_enabled({"route": "reasoning", "model": "antigravity-model-b-high",
                                            "enabled": False})
        assert reply.status == 200, reply.body
        assert reply.body == {"ok": True, "route": "reasoning", "model": "antigravity-model-b-high",
                              "enabled": False, "matched": 1, "live": True}
        for bad in ({"route": "reasoning", "model": "x"}, {"route": "reasoning", "model": "x", "enabled": "no"},
                    {"route": "", "model": "x", "enabled": False},
                    {"route": "reasoning", "model": "x", "enabled": False, "extra": 1}):
            assert (await panel.routes_enabled(bad)).status == 400
        missing = await panel.routes_enabled({"route": "fast", "model": "claude-api-model-a", "enabled": False})
        assert missing.status == 400 and missing.body["detail"] == "candidate is not in this route"

    asyncio.run(run())
    assert yaml.safe_load(path.read_text())["routes"]["reasoning"][1]["enabled"] is False

    # A gateway that never picks the change up is reported as not live (bounded follow, no claim).
    monkeypatch.setattr(policies_module, "_ROUTE_ENABLE_FOLLOW_S", 0.3)
    monkeypatch.setattr(policies_module, "_ROUTE_ENABLE_POLL_S", 0.05)
    stale = _FakeAdmin(path, stale=True)
    panel = _panel(path, stale)

    async def run_stale() -> None:
        reply = await panel.routes_enabled({"route": "reasoning", "model": "antigravity-model-b-high",
                                            "enabled": True})
        assert reply.status == 200 and reply.body["live"] is False
        assert stale.calls >= 2

    asyncio.run(run_stale())
    assert "enabled" not in yaml.safe_load(path.read_text())["routes"]["reasoning"][1]
