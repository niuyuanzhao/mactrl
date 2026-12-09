"""Bridge endpoints answer with the legacy shapes against fake SearXNG, embedding and rerank backends."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from mpsearchrag.documents import RagPipeline, RagSettings, lexical_vector, sweep_cache_dir
from mpsearchrag.grounding import GroundingService, is_safe_public_url
from mpsearchrag.keys import BridgeKeys
from mpsearchrag.policy import DEFAULT_POLICY, PolicyStore, validate_policy
from mpsearchrag.rerank import RerankService, parse_scores
from mpsearchrag.server import create_app, merge_candidates, normalize_url

POLICY = {
    "_comment": "comments are ignored",
    "grounding": {"order": ["aistudio", "gcp", "searxng"], "aistudio_models": ["ground-a", "ground-b"],
                  "gcp_models": ["vertex/ground"]},
    "embed": {"online_models": ["embed-1"], "fallback_lexical": True},
    "rerank": {"order": ["aistudio", "antigravity"], "aistudio_models": ["rank-a"],
               "antigravity_models": ["antigravity/rank"], "max_candidates": 25},
}


class Upstreams:
    """One MockTransport handler for SearXNG, AI Studio, Bifrost, CPA and the fetched documents."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.searxng_status = 200
        self.grounding_status = 200
        self.rerank_text = None
        self.embed_status = 200
        self.documents = {
            "https://docs.example.org/guide": ("text/markdown", "# Guide Title\n\nalpha beta gamma\n\ndelta epsilon"),
            "https://site.example.net/page?utm_source=x": ("text/plain", "# Site Heading\n\nzeta eta theta"),
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        host, path = request.url.host, request.url.path
        if host == "searxng":
            if path == "/search":
                if self.searxng_status != 200:
                    return httpx.Response(self.searxng_status)
                assert request.headers["X-Forwarded-For"] == "127.0.0.1"
                return httpx.Response(200, json={"results": [
                    {"url": "https://site.example.net/page?utm_source=x", "title": "site.example.net",
                     "content": "searx snippet", "engine": "duckduckgo"},
                    {"url": "https://docs.example.org/guide", "title": "Better Guide Title",
                     "content": "longer searx snippet"},
                ]})
            return httpx.Response(200, content=b"<xml/>", headers={"content-type": "application/xml"})
        if host == "aistudio.test" and path.endswith(":generateContent"):
            body = json.loads(request.content)
            assert request.headers["x-goog-api-key"] == "proxy-key"
            if "tools" in body:
                if self.grounding_status != 200:
                    return httpx.Response(self.grounding_status, text="Quota exceeded per day")
                return httpx.Response(200, json={"candidates": [{
                    "content": {"parts": [{"text": "Summary text."}]},
                    "groundingMetadata": {
                        "webSearchQueries": ["guide query"],
                        "groundingChunks": [
                            {"web": {"uri": "https://docs.example.org/guide", "title": "docs.example.org"}},
                            {"web": {"uri": "http://10.0.0.5/internal", "title": "private"}}],
                        "groundingSupports": [{"segment": {"text": "alpha beta"}, "groundingChunkIndices": [0, 9]}],
                    }}]})
            count = body["contents"][0]["parts"][0]["text"].count("\n[")
            text = self.rerank_text if self.rerank_text is not None else json.dumps(
                {"scores": [10 * (index + 1) for index in range(count)]})
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})
        if host == "bifrost.test" and path == "/v1/embeddings":
            if self.embed_status != 200:
                return httpx.Response(self.embed_status, text="down")
            inputs = json.loads(request.content)["input"]
            return httpx.Response(200, json={"data": [{"embedding": [float(len(text) % 7) + 1.0, 1.0, 0.5]}
                                                      for text in inputs]})
        if host == "cpa.test" and path == "/v1/messages":
            assert request.headers["x-api-key"] == "cpa-key"
            return httpx.Response(200, json={"content": [{"type": "text", "text": '{"scores": [10, 90]}'}]})
        if url in self.documents:
            content_type, text = self.documents[url]
            return httpx.Response(200, content=text.encode(), headers={"content-type": content_type})
        return httpx.Response(404)


@pytest.fixture
def bridge_env(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(POLICY))
    a2a = tmp_path / "a2a.env"
    a2a.write_text("PROXY_API_KEY=proxy-key\n")
    cpa = tmp_path / "cpa.env"
    cpa.write_text("CPA_API_KEY=cpa-key\n")
    return {
        "SEARXNG_UPSTREAM": "http://searxng:8080", "SEARXNG_RAG_POLICY_FILE": str(policy),
        "AISTUDIO_BASE": "http://aistudio.test", "AISTUDIO_ENV_FILE": str(a2a),
        "CPA_API_BASE": "http://cpa.test/v1", "CPA_API_KEY": "", "UCP_ENV_FILE": str(cpa),
        "BIFROST_BASE": "http://bifrost.test", "VERTEX_VK_FILE": str(tmp_path / "missing-vk.json"),
        "GCP_REQUIRE_VK": "1", "CACHE_DIR": str(tmp_path / "cache"), "TOP_K": "6", "FETCH_TOP_N": "10",
        "OCR_ENABLED": "0",
    }


def make_client(env, upstreams):
    app = create_app(env, client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstreams)),
                     pipeline_options={"fetch_transport": lambda deadline: httpx.MockTransport(upstreams),
                                       "splitter": lambda text, size, overlap: text.split("\n\n")},
                     run_sweeper=False)
    return TestClient(app)


def test_health_and_empty_query(bridge_env):
    with make_client(bridge_env, Upstreams()) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/search", params={"q": "  "}).json() == {"query": "", "results": []}


def test_search_grounds_fetches_embeds_reranks_and_reports_legacy_shape(bridge_env):
    upstreams = Upstreams()
    with make_client(bridge_env, upstreams) as client:
        response = client.get("/search", params={"q": "guide query", "language": "en"})
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"query", "number_of_results", "results", "grounding"}
    assert payload["grounding"] == {"tier": "aistudio", "model": "ground-a", "queries": ["guide query"],
                                    "urls_found": 1, "errors": [], "searxng_error": None}
    assert payload["results"] and payload["number_of_results"] == len(payload["results"])
    for item in payload["results"]:
        assert set(item) == {"url", "title", "content", "engine", "category"} and item["category"] == "general"
    engines = {item["url"]: item["engine"] for item in payload["results"]}
    assert engines["https://docs.example.org/guide"] == "google-grounding(aistudio)+rag"
    assert engines["https://site.example.net/page?utm_source=x"] == "searxng-rag"
    titles = {item["url"]: item["title"].split(" (#")[0] for item in payload["results"]}
    # A SearXNG title replaces a bare-domain grounding title; a remaining bare domain gets the page H1.
    assert titles["https://docs.example.org/guide"] == "Better Guide Title"
    assert titles["https://site.example.net/page?utm_source=x"] == "Site Heading (site.example.net)"
    # The private grounding chunk was never fetched.
    assert not [r for r in upstreams.calls if r.url.host == "10.0.0.5"]
    embedded = [r for r in upstreams.calls if r.url.path == "/v1/embeddings"]
    assert json.loads(embedded[0].content)["input"] == ["ping"]
    assert list((Path(bridge_env["CACHE_DIR"]) / "embed").glob("embed-1_*.npy"))
    assert list((Path(bridge_env["CACHE_DIR"]) / "html").glob("*.md"))


def test_search_failures_return_502_with_the_legacy_error_codes(bridge_env):
    upstreams = Upstreams()
    upstreams.searxng_status = 500
    with make_client(bridge_env, upstreams) as client:
        failed = client.get("/search", params={"q": "x", "source": "searxng"})
        assert failed.status_code == 502
        assert failed.json() == {"query": "x", "results": [], "error": "upstream-failed",
                                 "grounding": {"tier": "none", "errors": []}}
    env = dict(bridge_env, AISTUDIO_ENV_FILE=str(Path(bridge_env["CACHE_DIR"]).parent / "absent.env"))
    with make_client(env, Upstreams()) as client:
        grounding = client.get("/search", params={"q": "x", "source": "aistudio"})
    assert grounding.status_code == 502
    assert grounding.json()["error"] == "grounding-failed"
    assert grounding.json()["grounding"]["errors"] == ["aistudio_no_key"]


def test_page_two_uses_searxng_only(bridge_env):
    upstreams = Upstreams()
    with make_client(bridge_env, upstreams) as client:
        payload = client.get("/search", params={"q": "x", "pageno": "2"}).json()
    assert payload["grounding"]["tier"] == "skipped"
    assert not [r for r in upstreams.calls if r.url.host == "aistudio.test" and b"tools" in r.content]


def test_grounding_quota_cools_the_model_and_falls_back_to_searxng(bridge_env):
    upstreams = Upstreams()
    upstreams.grounding_status = 429
    with make_client(bridge_env, upstreams) as client:
        first = client.get("/search", params={"q": "x"}).json()
        second = client.get("/search", params={"q": "x"}).json()
        status = client.get("/search/status").json()
    assert first["grounding"]["errors"][:2] == ["ground-a:429", "ground-b:429"]
    assert "gcp_no_virtual_key" in first["grounding"]["errors"]
    assert second["grounding"]["errors"][0] == "ground-a:cooldown(quota_429)"
    assert first["results"] and first["grounding"]["tier"] == "none"
    assert status["grounding"]["aistudio"]["model_cooldowns_s"]["ground-a"] > 1700
    assert status["grounding"]["aistudio"]["has_key"] is True and status["grounding"]["gcp"]["has_vk"] is False
    assert status["policy_status"]["error"] is None and status["policy"]["embed"]["online_models"] == ["embed-1"]
    assert status["rag"] == {"top_k": 6, "fetch_top_n": 10}


def test_embeddings_endpoint_shapes_cache_and_fallbacks(bridge_env, tmp_path):
    upstreams = Upstreams()
    with make_client(bridge_env, upstreams) as client:
        body = client.post("/v1/embeddings", json={"input": ["one", "three"], "model": "requested"}).json()
        assert body["object"] == "list" and body["model"] == "embed-1" and body["dim"] == 3
        assert [item["index"] for item in body["data"]] == [0, 1] and body["data"][0]["object"] == "embedding"
        assert body["usage"] == {"prompt_tokens": 0, "total_tokens": 0}
        before = len(upstreams.calls)
        assert client.post("/v1/embeddings", json={"input": "one"}).json()["model"] == "embed-1"
        assert len(upstreams.calls) == before  # Served from the per-model vector cache.
        assert client.post("/v1/embeddings", json={}).status_code == 400
        assert client.post("/v1/embeddings", json={"input": [1]}).json()["error"]["message"].startswith("'input'")
        assert client.post("/v1/embeddings", json={"input": "x", "backend": "local"}).status_code == 400
        assert client.post("/v1/embeddings", content=b"{", headers={"content-type": "application/json"}).status_code == 400
        empty = client.post("/v1/embeddings", json={"input": [], "model": "m"}).json()
        assert empty == {"object": "list", "data": [], "model": "m", "usage": {"prompt_tokens": 0, "total_tokens": 0}}
    lexical_policy = tmp_path / "lexical.json"
    lexical_policy.write_text(json.dumps({"embed": {"online_models": []}}))
    with make_client(dict(bridge_env, SEARXNG_RAG_POLICY_FILE=str(lexical_policy)), Upstreams()) as client:
        fallback = client.post("/v1/embeddings", json={"input": "words here"})
    assert fallback.headers["X-Embedding-Fallback"] == "lexical"
    assert fallback.json()["model"] == "lexical-md5-64" and fallback.json()["dim"] == 64
    strict_policy = tmp_path / "strict.json"
    strict_policy.write_text(json.dumps({"embed": {"online_models": ["embed-1"], "fallback_lexical": False}}))
    down = Upstreams()
    down.embed_status = 500
    with make_client(dict(bridge_env, SEARXNG_RAG_POLICY_FILE=str(strict_policy),
                          CACHE_DIR=str(tmp_path / "fresh-cache")), down) as client:
        unavailable = client.post("/v1/embeddings", json={"input": "x"})
    assert unavailable.status_code == 503 and unavailable.json()["error"]["type"] == "embedding_unavailable"


def test_rerank_endpoint_orders_falls_back_and_validates(bridge_env):
    upstreams = Upstreams()
    with make_client(bridge_env, upstreams) as client:
        ranked = client.post("/v1/rerank", json={"query": "q", "documents": ["a", "b", "c"], "top_n": 2}).json()
        assert ranked["model"] == "google:aistudio:rank-a" and ranked["tier"] == "aistudio"
        assert [item["index"] for item in ranked["results"]] == [2, 1]
        assert ranked["results"][0]["relevance_score"] == pytest.approx(0.3)
        upstreams.rerank_text = "not json"
        fallback = client.post("/v1/rerank", json={"query": "q", "documents": ["a", "b"], "tier": "aistudio"}).json()
        assert fallback["fallback"] is True and fallback["results"] == [{"index": 0, "relevance_score": 2.0},
                                                                        {"index": 1, "relevance_score": 1.0}]
        assert fallback["errors"] == ["rank-a:bad_scores_json"]
        cpa = client.post("/v1/rerank", json={"query": "q", "documents": ["a", "b"], "tier": "antigravity"}).json()
        assert cpa["model"] == "google:antigravity:antigravity/rank" and cpa["results"][0]["index"] == 1
        assert client.post("/v1/rerank", json={"documents": ["a"]}).status_code == 400
        assert client.post("/v1/rerank", json={"query": "q", "documents": [1]}).status_code == 400
        assert client.post("/v1/rerank", json={"query": "q", "documents": []}).json() == {
            "model": "google-listwise-reranker", "results": []}


def test_models_and_passthrough(bridge_env):
    upstreams = Upstreams()
    with make_client(bridge_env, upstreams) as client:
        models = client.get("/v1/models").json()
        proxied = client.get("/config", params={"a": "1"})
        posted = client.post("/preferences", content=b"k=v",
                             headers={"content-type": "application/x-www-form-urlencoded"})
    assert models == {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "searxng-rag"}
                                                 for m in ["antigravity/rank", "embed-1", "rank-a"]]}
    assert proxied.status_code == 200 and proxied.content == b"<xml/>"
    assert proxied.headers["content-type"] == "application/xml"
    sent = [r for r in upstreams.calls if r.url.path == "/preferences"][0]
    assert sent.content == b"k=v" and sent.headers["content-type"] == "application/x-www-form-urlencoded"
    assert posted.status_code == 200


def test_policy_store_hot_reload_last_good_and_defaults(tmp_path):
    path = tmp_path / "policy.json"
    now = [0.0]
    store = PolicyStore(path, check_interval=1.0, clock=lambda: now[0], wall=lambda: 42.0)
    doc, error = store.load()
    assert error == "policy_file_missing_using_defaults" and doc == DEFAULT_POLICY
    path.write_text(json.dumps(POLICY))
    now[0] = 2
    doc, error = store.load()
    assert error is None and doc["grounding"]["aistudio_models"] == ["ground-a", "ground-b"]
    assert doc["rerank"]["timeout_s"] == 15.0 and "_comment" not in doc
    with path.open("r+") as handle:  # In-place rewrite keeps the inode, as the bind mount requires.
        handle.truncate(0)
        handle.write("{broken")
    now[0] = 2.5
    assert store.load()[1] is None  # Within the check interval the cached document is served.
    now[0] = 4
    doc, error = store.load()
    assert error.startswith("policy_parse_error") and doc["grounding"]["aistudio_models"] == ["ground-a", "ground-b"]
    assert store.status()["serving_last_good"] is True
    assert validate_policy({"rerank": {"gcp_models": [1]}}) == (False, "rerank_gcp_models_must_be_list_of_str")
    assert validate_policy([]) == (False, "policy_not_object")


def test_keys_follow_rotation_and_fail_closed_on_truncated_projection(tmp_path):
    projection = tmp_path / "cpa.env"
    projection.write_text("CPA_API_KEY=first\n")
    keys = BridgeKeys({"UCP_ENV_FILE": str(projection), "CPA_API_KEY": ""})
    assert keys.cpa_key() == "first"
    projection.write_text("CPA_API_KEY=second\n")
    assert keys.cpa_key() == "second"
    projection.write_text("CPA_API_KEY=trunc")
    assert keys.cpa_key() == ""
    vk = tmp_path / "vk.json"
    vk.write_text('{"value": "virtual"}')
    assert BridgeKeys({"VERTEX_VK_FILE": str(vk)}).vertex_vk() == "virtual"
    vk.write_text("raw-key\n")
    os.utime(vk, (time.time() + 5, time.time() + 5))
    assert BridgeKeys({"VERTEX_VK_FILE": str(vk)}).vertex_vk() == "raw-key"
    assert BridgeKeys({"AISTUDIO_ENV_FILE": str(tmp_path / "none")}).aistudio_key() == ""


def test_document_fetch_rejects_private_targets_and_cools_failing_domains(tmp_path):
    policy = PolicyStore(tmp_path / "missing.json")
    settings = RagSettings(cache_dir=tmp_path / "cache", ocr_enabled=False)
    reranker = RerankService(policy, BridgeKeys({}), environ={})
    pipeline = RagPipeline(settings, policy, reranker, env={}, resolver=lambda host: ["10.1.2.3"])
    status, body, _, _ = pipeline.download("https://internal.example/doc", time.monotonic() + 5)
    assert (status, body) == (403, b"")

    calls = []

    def flaky(request):
        calls.append(request)
        return httpx.Response(503)

    failing = RagPipeline(settings, policy, reranker, env={},
                          fetch_transport=lambda deadline: httpx.MockTransport(flaky))
    try:
        assert asyncio.run(failing.fetch_and_parse("https://down.example/a")) == ("", "error")
        assert asyncio.run(failing.fetch_and_parse("https://down.example/b")) == ("", "error")
    finally:
        failing.shutdown()
    assert len(calls) == 1  # The second URL on the same domain is skipped while cooling.

    def oversized(request):
        return httpx.Response(200, content=b"x" * 64, headers={"content-type": "text/plain"})

    small = RagPipeline(RagSettings(cache_dir=tmp_path / "c2", fetch_max_bytes=16, ocr_enabled=False), policy,
                        reranker, env={}, fetch_transport=lambda deadline: httpx.MockTransport(oversized))
    assert small.download("https://big.example/x", time.monotonic() + 5)[1] == b""


def test_cache_ttls_and_sweeps(tmp_path):
    policy = PolicyStore(tmp_path / "missing.json")
    now = [1_000_000.0]
    settings = RagSettings(cache_dir=tmp_path / "cache", ocr_enabled=False)
    pipeline = RagPipeline(settings, policy, RerankService(policy, BridgeKeys({}), environ={}), env={},
                           wall=lambda: now[0],
                           fetch_transport=lambda deadline: httpx.MockTransport(lambda request: httpx.Response(404)))
    pipeline.ensure_cache_dirs()
    key = hashlib.sha1(b"https://cached.example/").hexdigest()
    html = pipeline.html_cache / f"{key}.md"
    html.write_text("cached html")
    os.utime(html, (now[0] - 3600, now[0] - 3600))
    assert asyncio.run(pipeline.fetch_and_parse("https://cached.example/")) == ("cached html", "html")
    os.utime(html, (now[0] - 7 * 3600, now[0] - 7 * 3600))
    try:
        assert asyncio.run(pipeline.fetch_and_parse("https://cached.example/")) == ("", "error")
    finally:
        pipeline.shutdown()
    pdf = pipeline.pdf_cache / f"{key}.md"
    pdf.write_text("cached pdf")
    os.utime(pdf, (now[0] - 20 * 86400, now[0] - 20 * 86400))
    assert asyncio.run(pipeline.fetch_and_parse("https://cached.example/")) == ("cached pdf", "pdf")
    os.utime(html, (now[0] - 3 * 86400, now[0] - 3 * 86400))
    assert pipeline.sweep_caches() == (1, len("cached html"))  # HTML older than two days; PDF kept for 30.
    assert sweep_cache_dir(pipeline.pdf_cache, 10 * 86400, now[0]) == (1, len("cached pdf"))


def test_pure_helpers_match_legacy_rules():
    assert normalize_url("HTTPS://Example.COM/?utm_source=a&b=1#frag") == "https://example.com?b=1"
    assert is_safe_public_url("https://example.com/x", allow_private=False)
    assert not is_safe_public_url("http://127.0.0.1/", allow_private=False)
    assert not is_safe_public_url("http://intranet/", allow_private=False)
    assert parse_scores('noise {"scores": [150, -5, "50"]} tail', 3) == [1.0, 0.0, 0.5]
    assert parse_scores('{"scores": [1]}', 2) is None
    vector = lexical_vector("alpha beta alpha")
    assert vector.shape == (64,) and np.isclose(np.linalg.norm(vector), 1.0, atol=1e-5)
    assert merge_candidates(None, {"results": [{"url": "https://a.example/"}, {"url": "https://a.example"}]}, 10) == [
        ("https://a.example/", "https://a.example/", "", "searxng")]


def test_grounding_redirect_wrappers_resolve_only_to_public_urls():
    policy = PolicyStore(Path("/nonexistent/policy.json"))

    def handler(request):
        if request.url.path.endswith("/good"):
            return httpx.Response(302, headers={"location": "https://public.example.org/page"})
        return httpx.Response(302, headers={"location": "http://192.168.1.1/admin"})

    service = GroundingService(policy, BridgeKeys({}), environ={},
                               client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await service.resolve_chunk_urls(
                client, [("https://vertexaisearch.cloud.google.com/redirect/good", "Good"),
                         ("https://vertexaisearch.cloud.google.com/redirect/bad", "Bad")],
                {0: ["support"]}, engine="google-grounding:aistudio:m", summary="s", timeout=1.0)

    found = asyncio.run(run())
    assert [(c.url, c.snippet) for c in found] == [("https://public.example.org/page", "support")]
    assert service.status()["redirect_cache_entries"] == 1


def test_wrapper_manifest_pure_data_and_cli(capsys):
    from mpsearchrag import __main__ as sr_main
    from mpsearchrag import manifest as sr_manifest

    wm = sr_manifest.wrapper_manifest()
    assert wm["schema_version"] == 1 and wm["name"] == "searchrag" and wm["package"] == "mpsearchrag"
    assert "/search" in wm["endpoints"]
    assert sr_main.main(["--wrapper-manifest"]) == 0
    assert json.loads(capsys.readouterr().out) == wm

