"""Per-route candidate skip: a member declared ``enabled: false`` is never attempted until it is enabled again."""

from __future__ import annotations

import asyncio
from pathlib import Path

from mpgateway.config import GatewayConfigLoader, member_enabled
from wave8_gateway_support import BASE, ROUTES, FakeTransport, build, client, prompt

# `seer/beta-2` is skipped in `main` only; it is not in any other route, and `codex/gamma-3` stays
# enabled in `backup` and `lookup` while it is skipped in `main`.
SKIPPED = ROUTES.replace(
    "    - upstream: seer/beta-2\n      provider: gemini\n",
    "    - upstream: seer/beta-2\n      provider: gemini\n      enabled: false\n",
).replace(
    "    - upstream: codex/gamma-3\n      provider: openai\n      image: false\n",
    "    - upstream: codex/gamma-3\n      provider: openai\n      image: false\n      enabled: false\n",
)


def _table(tmp_path: Path, text: str):
    path = tmp_path / "routes.yaml"
    path.write_text(text)
    return GatewayConfigLoader(path, upstream_base_url=BASE, upstream_secret_ref_name="K").table()


def test_member_enabled_only_an_explicit_false_turns_a_member_off() -> None:
    assert member_enabled({"upstream": "a/b"}) is True
    assert member_enabled({"upstream": "a/b", "enabled": True}) is True
    assert member_enabled({"upstream": "a/b", "enabled": False}) is False
    assert member_enabled({"upstream": "a/b", "enabled": "no"}) is False
    # Anything unrecognised keeps the member on: a typo must not silently empty a route.
    assert member_enabled({"upstream": "a/b", "enabled": "maybe"}) is True


def test_skipped_members_leave_routing_but_stay_declared_for_views(tmp_path: Path) -> None:
    assert SKIPPED.count("enabled: false") == 2
    plain = _table(tmp_path, ROUTES)
    table = _table(tmp_path, SKIPPED)
    assert [c for _, c in plain.expand("main")] == [
        "claude-api-alpha-1", "seer-beta-2", "codex-gamma-3", "claude-delta-4"]
    # Skipped in `main`; `codex-gamma-3` is reached again through the `backup` fallback where it is on.
    assert [pair for pair in table.expand("main")] == [
        ("main", "claude-api-alpha-1"), ("backup", "claude-delta-4"), ("backup", "codex-gamma-3")]
    assert table.route_candidate_ids("main") == ["claude-api-alpha-1"]
    assert table.route_candidate_ids("main", include_disabled=True) == [
        "claude-api-alpha-1", "seer-beta-2", "codex-gamma-3"]
    assert table.route_candidate_ids("lookup") == ["codex-gamma-3", "claude-delta-4"]
    assert table.ordered("old-main", lambda _: False) == [("old-main", "claude-api-alpha-1")]
    # Health views and clears still know a skipped candidate.
    assert "seer-beta-2" in table.all_route_candidates()
    assert table.candidate_spec("main", "seer-beta-2") is not None


def test_a_route_with_every_member_skipped_falls_through_to_its_fallbacks(tmp_path: Path) -> None:
    text = SKIPPED.replace(
        "    - upstream: claude-api/alpha-1\n      provider: anthropic\n",
        "    - upstream: claude-api/alpha-1\n      provider: anthropic\n      enabled: false\n")
    table = _table(tmp_path, text)
    assert table.is_route("main")
    assert [c for _, c in table.expand("main")] == ["claude-delta-4", "codex-gamma-3"]


def test_live_request_never_attempts_a_skipped_candidate_and_admin_views_report_it(tmp_path: Path) -> None:
    # Every attempt fails, so the runner walks the whole chain; the skipped candidate never appears
    # in it (the plain document would try `seer-beta-2` second).
    busy = (529, b'{"type":"error","error":{"type":"overloaded_error","message":"busy"}}')
    transport = FakeTransport(*[busy] * 40)
    app = build(tmp_path, transport, routes=SKIPPED)

    async def go():
        async with client(app) as c:
            reply = await c.post("/v1/messages", json=prompt())
            routes = await c.get("/__routes")
            catalog_ok = await c.get("/__routes/clear", params={"model": "seer-beta-2"})
            return reply, routes.json(), catalog_ok

    reply, routes, cleared = asyncio.run(go())
    assert reply.status_code == 502
    tried = [a["model"] for a in reply.json()["error"]["attempts"] if "model" in a]
    assert "seer-beta-2" not in tried
    assert list(dict.fromkeys(tried)) == ["claude-api-alpha-1", "claude-delta-4", "codex-gamma-3"]
    main = {row["model"]: row["enabled"] for row in routes["routes"]["main"]}
    assert main == {"claude-api-alpha-1": True, "seer-beta-2": False, "codex-gamma-3": False}
    assert all(row["enabled"] for row in routes["routes"]["backup"])
    assert cleared.status_code == 200 and cleared.json()["cleared"] == ["seer-beta-2"]
