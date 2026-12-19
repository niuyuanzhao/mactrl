"""Bridge model lists as a /__catalog capability source between CPA and models.dev (fake upstreams only)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from mpcore.credentials import CredentialBroker
from mpcore.http_guard import EgressPolicy

from mpgateway.__main__ import build_runtime_app
from mpgateway.admin import UpstreamManagement
from mpgateway.catalog_sources import (BridgeCatalogs, bridge_catalogs_document, bridge_thinking_caps,
                                       validate_bridge_catalogs)
from wave8_gateway_support import ROUTES

WEB_SECRET = "web-proxy-fixture-0123456789abcdef"
STUDIO_SECRET = "studio-proxy-fixture-0123456789abcdef"
VOCABULARY = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "auto"]
WEB_URL = "http://127.0.0.1:8007/v1/models"
STUDIO_URL = "http://127.0.0.1:2048/v1/models"
OPENCODE_URL = "http://127.0.0.3/v1/models"
MODELS_DEV_URL = "http://127.0.0.2/api.json"


def run(coro):
    return asyncio.run(coro)


class FakeBridges:
    """Scripted bridge catalogs keyed by URL; records each request's URL and headers."""

    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            self.calls.append((url, dict(request.headers)))
            reply = self.replies.get(url)
            if reply is None:
                return httpx.Response(404, json={})
            status, body = reply if isinstance(reply, tuple) else (200, reply)
            return httpx.Response(status, json=body)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _cpa(monkeypatch: pytest.MonkeyPatch, models: list[str], definitions: dict[str, list[dict[str, Any]]],
         groups: list[dict[str, Any]] | None = None) -> None:
    async def fake_get(self: UpstreamManagement, url: str, secret: Any) -> httpx.Response:
        assert secret is not None
        if url.endswith("/v1/models"):
            return httpx.Response(200, json={"data": [{"id": m, "owned_by": "x"} for m in models]})
        if url.endswith("/claude-api-key") and groups is not None:
            return httpx.Response(200, json={"claude-api-key": groups})
        for channel, entries in definitions.items():
            if url.endswith(f"/model-definitions/{channel}"):
                return httpx.Response(200, json={"models": entries})
        return httpx.Response(404, json={})

    monkeypatch.setattr(UpstreamManagement, "_get", fake_get)


def _key_file(tmp_path: Path, secret: str) -> Path:
    path = tmp_path / "studio.key"
    path.write_text(secret + "\n")
    os.chmod(path, 0o600)
    return path


def _app(tmp_path: Path, bridges: FakeBridges, doc: dict[str, Any], **options: Any) -> Any:
    settings = tmp_path / "settings"
    settings.mkdir(exist_ok=True)
    (settings / "bridge-catalogs.json").write_text(json.dumps(doc))
    routes = tmp_path / "routes.yaml"
    routes.write_text(ROUTES)
    env = {"UPSTREAM_KEY": "upstream-fixture", "CPA_MGMT": "management-fixture", "WEB_KEY": WEB_SECRET}
    return build_runtime_app(
        routes, upstream_base_url="http://127.0.0.1:9/v1", upstream_key_env="UPSTREAM_KEY",
        cpa_management_key_env="CPA_MGMT", data_dir=tmp_path / "data", settings_dir=settings,
        credential_broker=CredentialBroker(env=env), admin_token_env=None, allow_private_upstreams=True,
        catalog_client_factory=bridges, **options)


async def _get(app: Any, path: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as c:
        return await c.get(path)


def test_catalog_takes_bridge_levels_after_cpa_and_before_models_dev(tmp_path: Path, monkeypatch) -> None:
    key_path = _key_file(tmp_path, STUDIO_SECRET)
    doc = {"_comment": "bridges", "catalogs": {
        "gemini-web": {"url": WEB_URL, "key": "env:WEB_KEY"},
        "aistudio": {"url": STUDIO_URL, "key": f"file:{key_path}", "key_header": "X-API-Key",
                     "level_map": {"EXTRA_HIGH": "xhigh"}},
        "opencode": {"url": OPENCODE_URL},
    }}
    bridges = FakeBridges({
        WEB_URL: {"object": "list", "data": [
            {"id": "gemini-neon", "thinking_levels": ["low", "medium", "high"]},
            {"id": "gemini-neon-task", "thinking_levels": ["high", "low", "medium"]},
            {"id": "gemini-auto", "thinking_levels": []},
            {"id": "gemini-odd", "thinking_levels": ["ultra"]},
            {"id": "gemini-legacy"},
        ]},
        STUDIO_URL: {"data": [
            {"id": "gemini-helium", "thinking_levels": ["MINIMAL", "LOW", "MEDIUM", "HIGH", "EXTRA_HIGH"]},
            {"id": "gemini-4-carbon", "thinking_levels": ["low"]},
        ]},
        OPENCODE_URL: {"data": [{"id": "omen-alpha", "thinking_levels": ["low", "high"]}]},
        MODELS_DEV_URL: {"opencode": {"models": {
            "omen-alpha": {"reasoning": False},
            "kimi-k3": {"reasoning": True, "reasoning_options": [{"type": "effort", "values": ["low", "max"]}]},
        }}},
    })
    _cpa(monkeypatch, models=["aistudio/gemini-4-carbon", "aistudio/gemini-helium", "gemini-web/gemini-neon",
                              "gemini-web/gemini-neon-task", "gemini-web/gemini-auto", "gemini-web/gemini-odd",
                              "gemini-web/gemini-legacy", "opencode/omen-alpha", "opencode/kimi-k3"],
         definitions={"aistudio": [{"id": "gemini-4-carbon",
                                    "thinking": {"levels": ["low", "medium", "high"], "min": 128, "max": 65535}}]})
    app = _app(tmp_path, bridges, doc, models_dev_url=MODELS_DEV_URL)

    first = run(_get(app, "/__catalog"))
    assert first.status_code == 200, first.text
    caps = {m["id"]: m["caps"] for m in first.json()["models"]}
    assert caps["aistudio/gemini-4-carbon"]["src"] == "cpa"
    assert caps["aistudio/gemini-4-carbon"]["levels"] == ["low", "medium", "high"]
    assert caps["aistudio/gemini-helium"] == {"thinking": True, "levels": ["minimal", "low", "medium", "high", "xhigh"],
                                              "min": None, "max": None, "src": "bridge"}
    assert caps["gemini-web/gemini-neon"]["levels"] == ["low", "medium", "high"]
    assert caps["gemini-web/gemini-neon-task"]["levels"] == ["low", "medium", "high"]
    assert caps["gemini-web/gemini-auto"] == {"thinking": False, "src": "bridge"}
    assert caps["gemini-web/gemini-odd"] is None and caps["gemini-web/gemini-legacy"] is None
    assert caps["opencode/omen-alpha"]["src"] == "bridge" and caps["opencode/omen-alpha"]["levels"] == ["low", "high"]
    assert caps["opencode/kimi-k3"] == {"thinking": True, "levels": ["low", "max"], "min": None, "max": None,
                                        "src": "models.dev"}
    rows = {row["channel"]: row for row in first.json()["bridge_catalogs"]["channels"]}
    assert first.json()["bridge_catalogs"]["status"] == "current"
    assert rows["gemini-web"] == {"channel": "gemini-web", "ok": True, "error": None, "stale": False, "models": 3,
                                  "unmapped": ["ultra"]}
    assert rows["aistudio"]["ok"] and rows["aistudio"]["unmapped"] == []
    sent = {url: headers for url, headers in bridges.calls}
    assert sent[WEB_URL]["authorization"] == f"Bearer {WEB_SECRET}"
    assert sent[STUDIO_URL]["x-api-key"] == STUDIO_SECRET and "authorization" not in sent[STUDIO_URL]
    assert "authorization" not in sent[OPENCODE_URL] and "x-api-key" not in sent[OPENCODE_URL]
    assert WEB_SECRET not in first.text and STUDIO_SECRET not in first.text
    assert (tmp_path / "data" / "models_dev.json").is_file()
    assert not any(WEB_SECRET in p.read_text(errors="replace") or STUDIO_SECRET in p.read_text(errors="replace")
                   for p in (tmp_path / "data").rglob("*") if p.is_file())

    bridge_calls = sum(1 for url, _ in bridges.calls if url != MODELS_DEV_URL)
    second = run(_get(app, "/__catalog"))
    assert second.json()["models"] == first.json()["models"]
    assert sum(1 for url, _ in bridges.calls if url != MODELS_DEV_URL) == bridge_calls


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _catalogs(tmp_path: Path, doc: dict[str, Any], bridges: FakeBridges, *, env: dict[str, str] | None = None,
              egress: EgressPolicy | None = None, clock: _Clock | None = None) -> BridgeCatalogs:
    path = tmp_path / "bridge-catalogs.json"
    path.write_text(json.dumps(doc))
    return BridgeCatalogs(bridge_catalogs_document(path), broker=CredentialBroker(env=env or {}),
                          egress=egress or EgressPolicy(allow_private=True), reserved_names=frozenset({"CPA_MGMT"}),
                          client_factory=bridges, ttl_s=60.0, clock=clock or _Clock())


def test_failed_refresh_serves_last_good_marked_stale(tmp_path: Path) -> None:
    clock = _Clock()
    bridges = FakeBridges({WEB_URL: {"data": [{"id": "gemini-neon", "thinking_levels": ["low", "high"]}]}})
    catalogs = _catalogs(tmp_path, {"catalogs": {"gemini-web": {"url": WEB_URL, "key": "env:WEB_KEY"}}}, bridges,
                         env={"WEB_KEY": WEB_SECRET}, clock=clock)
    caps, view = run(catalogs.caps(VOCABULARY))
    assert caps[("gemini-web", "gemini-neon")]["levels"] == ["low", "high"] and not view["channels"][0]["stale"]
    bridges.replies[WEB_URL] = (500, {"error": "down"})
    clock.now += 61
    caps, view = run(catalogs.caps(VOCABULARY))
    assert caps[("gemini-web", "gemini-neon")]["levels"] == ["low", "high"]
    assert view["channels"][0] == {"channel": "gemini-web", "ok": False, "error": "http_500", "stale": True,
                                   "models": 1, "unmapped": []}
    bridges.replies[WEB_URL] = {"items": []}
    clock.now += 61
    caps, view = run(catalogs.caps(VOCABULARY))
    assert view["channels"][0]["error"] == "bad_response" and view["channels"][0]["stale"]
    assert len(bridges.calls) == 3


@pytest.mark.parametrize(("spec", "env", "egress", "error"), [
    ({"url": WEB_URL, "key": "env:CPA_MGMT"}, {"CPA_MGMT": "management-fixture"}, None, "key_reserved"),
    ({"url": WEB_URL, "key": "env:WEB_KEY"}, {}, None, "key_missing"),
    ({"url": WEB_URL, "key": "env:WEB_KEY"}, {"WEB_KEY": WEB_SECRET}, EgressPolicy(allow_private=False),
     "egress_denied"),
])
def test_unusable_key_or_denied_egress_never_contacts_the_bridge(tmp_path, spec, env, egress, error) -> None:
    bridges = FakeBridges({WEB_URL: {"data": [{"id": "gemini-neon", "thinking_levels": ["low"]}]}})
    caps, view = run(_catalogs(tmp_path, {"catalogs": {"gemini-web": spec}}, bridges, env=env, egress=egress)
                     .caps(VOCABULARY))
    assert caps == {} and bridges.calls == []
    assert view["channels"][0]["error"] == error and view["channels"][0]["stale"] is False


def test_key_file_with_loose_mode_is_refused(tmp_path: Path) -> None:
    key_path = _key_file(tmp_path, STUDIO_SECRET)
    os.chmod(key_path, 0o644)
    bridges = FakeBridges({STUDIO_URL: {"data": []}})
    _, view = run(_catalogs(tmp_path, {"catalogs": {"aistudio": {"url": STUDIO_URL, "key": f"file:{key_path}"}}},
                            bridges).caps(VOCABULARY))
    assert view["channels"][0]["error"] == "key_unreadable" and bridges.calls == []


@pytest.mark.parametrize("doc", [
    {"catalogs": {"gemini-web": {"url": WEB_URL, "key": "sk-plaintext-0123456789"}}},
    {"catalogs": {"gemini-web": {"url": WEB_URL + "?key=sk-plaintext-0123456789"}}},
    {"catalogs": {"gemini-web": {"url": "http://user:sk-plaintext-0123456789@127.0.0.1/v1/models"}}},
    {"catalogs": {"gemini-web": {"url": WEB_URL, "token": "sk-plaintext-0123456789"}}},
    {"catalogs": {"Gemini Web": {"url": WEB_URL}}},
    {"catalogs": {"gemini-web": {"url": "ftp://127.0.0.1/models"}}},
    {"catalogs": {"gemini-web": {"url": WEB_URL, "level_map": {"extra_high": "X HIGH"}}}},
    {"catalogs": [], "extra": 1},
])
def test_invalid_documents_are_rejected_without_echoing_values(tmp_path: Path, doc: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        validate_bridge_catalogs(doc)
    path = tmp_path / "bridge-catalogs.json"
    path.write_text(json.dumps(doc))
    document = bridge_catalogs_document(path)
    assert document.get() is None
    assert "sk-plaintext" not in json.dumps(document.status())


def test_document_defaults_and_seed() -> None:
    assert validate_bridge_catalogs({}) == {"catalogs": {}}
    spec = validate_bridge_catalogs({"catalogs": {"gemini-web": {"url": WEB_URL}}})["catalogs"]["gemini-web"]
    assert spec == {"url": WEB_URL, "key_header": "Authorization", "items": "data", "id": "id",
                    "levels": "thinking_levels", "level_map": {}}
    custom = {**spec, "items": "models", "id": "name", "levels": "thinkingLevels"}
    caps, unmapped = bridge_thinking_caps({"models": [{"name": "m", "thinkingLevels": ["HIGH", "low", 3]}]},
                                          custom, VOCABULARY)
    assert caps == {"m": {"thinking": True, "levels": ["low", "high"], "min": None, "max": None, "src": "bridge"}}
    assert unmapped == []


def test_catalog_levels_are_narrowed_to_what_the_cpa_group_accepts(tmp_path: Path, monkeypatch) -> None:
    """A level the model has but its CPA group does not declare is a 400 (fatal) and must not be offered;
    models with no other source take the group's declared levels; vertex-api keeps its CPA definitions."""
    key_path = _key_file(tmp_path, STUDIO_SECRET)
    doc = {"catalogs": {
        "gemini-web": {"url": WEB_URL, "key": "env:WEB_KEY"},
        "aistudio": {"url": STUDIO_URL, "key": f"file:{key_path}", "level_map": {"extra_high": "xhigh"}},
    }}
    bridges = FakeBridges({
        WEB_URL: {"data": [{"id": "gemini-neon-task", "thinking_levels": ["low", "medium", "high"]}]},
        STUDIO_URL: {"data": [{"id": "gemini-helium", "thinking_levels": ["minimal", "low", "medium", "high",
                                                                          "extra_high"]}]},
    })
    five = ["max", "xhigh", "high", "medium", "low"]
    _cpa(monkeypatch,
         models=["aistudio/gemini-helium", "aistudio/gemini-3.5-flash-lite", "gemini-web/gemini-neon-task",
                 "vertex-api/gemini-helium", "vertex-api/gemini-4-neon", "claude-api/claude-opus-5-5"],
         definitions={
             "aistudio": [{"id": "gemini-3.5-flash-lite",
                           "thinking": {"levels": ["minimal", "low", "medium", "high"], "min": 128, "max": 32768}}],
             "vertex": [{"id": "gemini-4-neon",
                         "thinking": {"levels": ["low", "medium", "high", "xhigh"], "min": None, "max": None}}],
         },
         groups=[
             {"prefix": "claude-api", "models": []},
             {"prefix": "aistudio", "models": [{"name": "gemini-helium", "alias": "", "thinking": {"levels": five}},
                                               {"name": "gemini-3.5-flash-lite", "alias": "",
                                                "thinking": {"levels": five}}]},
             {"prefix": "gemini-web", "models": [{"name": "gemini-neon-task", "alias": "",
                                                  "thinking": {"levels": five}}]},
             {"prefix": "vertex-api", "models": [
                 {"name": "vertex/gemini-helium", "alias": "gemini-helium",
                  "thinking": {"levels": ["low", "medium", "high", "xhigh", "max"]}},
                 {"name": "vertex/gemini-4-neon", "alias": "gemini-4-neon",
                  "thinking": {"levels": ["low", "medium", "high", "xhigh", "max"]}}]},
         ])
    response = run(_get(_app(tmp_path, bridges, doc), "/__catalog"))
    assert response.status_code == 200, response.text
    caps = {m["id"]: m["caps"] for m in response.json()["models"]}
    # Bridge says minimal..xhigh, the group lets through low..max: minimal (a 400) is not offered.
    assert caps["aistudio/gemini-helium"]["levels"] == ["low", "medium", "high", "xhigh"]
    assert caps["aistudio/gemini-helium"]["src"] == "bridge"
    assert caps["aistudio/gemini-helium"]["accepted_by"] == "cpa-group"
    # Same narrowing applies to CPA's own definitions.
    assert caps["aistudio/gemini-3.5-flash-lite"]["levels"] == ["low", "medium", "high"]
    assert caps["aistudio/gemini-3.5-flash-lite"]["min"] == 128
    # Already within the group's accepted set: unchanged.
    assert caps["gemini-web/gemini-neon-task"] == {"thinking": True, "levels": ["low", "medium", "high"],
                                                   "min": None, "max": None, "src": "bridge"}
    # No other source: the group's declaration (ordered by the effort vocabulary).
    assert caps["vertex-api/gemini-helium"] == {"thinking": True, "levels": ["low", "medium", "high", "xhigh", "max"],
                                                "min": None, "max": None, "src": "cpa-group"}
    # vertex-api resolves to CPA's 'vertex' definitions through the alias and keeps them.
    assert caps["vertex-api/gemini-4-neon"]["levels"] == ["low", "medium", "high", "xhigh"]
    assert caps["vertex-api/gemini-4-neon"]["src"] == "cpa"
    assert caps["claude-api/claude-opus-5-5"] is None
