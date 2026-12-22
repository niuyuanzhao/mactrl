"""Wave 8: hybrid RAG through embedding/rerank services with the legacy request shapes."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
from pathlib import Path
import re
import threading
from typing import Any

import numpy as np
import pytest

from mpknowledge.services import KnowledgeServices
from mpknowledge.settings import KnowledgeSettings

_DIM = 64


def _vector(text: str) -> list[float]:
    vec = np.zeros(_DIM, dtype=np.float32)
    for word in re.findall(r"\w+", text.lower()):
        vec[int(hashlib.sha256(word.encode()).hexdigest(), 16) % _DIM] += 1.0
    return vec.tolist()


class _Fake:
    """Loopback embedding + rerank service recording every request body."""

    def __init__(self, *, fail_embed: bool = False, model: str = "fake-embed") -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, body))
                if self.path == "/v1/embeddings":
                    if fail_embed:
                        self.send_response(503)
                        self.end_headers()
                        return
                    reply = {"model": body.get("model") or model,
                             "data": [{"index": i, "embedding": _vector(t)} for i, t in enumerate(body["input"])]}
                elif self.path == "/v1/rerank":
                    docs = body["documents"]
                    scored = sorted(((i, 0.9 if "compact" in d.lower() else 0.1) for i, d in enumerate(docs)),
                                    key=lambda x: -x[1])
                    reply = {"results": [{"index": i, "relevance_score": s} for i, s in scored[: body["top_n"]]]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


def _vault(root: Path) -> Path:
    notes = root / "Vault" / "Math"
    notes.mkdir(parents=True)
    (notes / "Compactness.md").write_text(
        "---\ntitle: Compactness\ntags: [topology]\n---\n# Heine-Borel\nA subset of R^n is compact iff closed and "
        "bounded. See [[Math/Continuity|continuity]].\n", encoding="utf-8")
    (notes / "Continuity.md").write_text(
        "---\ntitle: Continuity\n---\n# Definition\nContinuous images of compact sets are compact.\n", encoding="utf-8")
    (notes / "Groups.md").write_text("# Groups\nA group has an identity element.\n", encoding="utf-8")
    memory = root / ".kb-sync" / "memory"
    memory.mkdir(parents=True)
    (memory / "events-2026-11.jsonl").write_text(json.dumps({
        "id": "m-1", "kind": "style_preference", "title": "Proof style", "domain": "math",
        "content": "Prefers compact proofs with every step shown.", "quarantined": False}) + "\n" + json.dumps({
        "id": "m-2", "kind": "insight", "title": "Old", "content": "superseded compact note"}) + "\n" + json.dumps({
        "op_type": "DELETE", "deletes": ["m-2"]}) + "\n", encoding="utf-8")
    profile = root / ".kb-sync" / "profile"
    profile.mkdir(parents=True)
    (profile / "learner-profile.yaml").write_text("version: 2\nstyle_preferences: [stepwise]\nmastery: {}\n",
                                                   encoding="utf-8")
    return root


def _services(tmp: Path, fake: _Fake, **extra: Any) -> KnowledgeServices:
    settings = KnowledgeSettings(vault_dir=_vault(tmp / "vault"), embed_url=fake.url + "/v1/embeddings",
                                 rerank_url=fake.url + "/v1/rerank", **extra)
    return KnowledgeServices.build(settings, state_dir=tmp / "state", cache_dir=tmp / "cache")


def test_rag_ranks_chunks_through_embedding_and_rerank_services(tmp_path: Path) -> None:
    fake = _Fake()
    services = _services(tmp_path, fake)
    try:
        result = services.rag_search("Why is a closed bounded set compact?", top_k=3)
        hits = result["hits"]
        assert hits and all(h["score"] >= 0.2 for h in hits)
        assert hits[0]["source_id"] in ("Math/Compactness.md", "Math/Continuity.md", "m-1")
        assert {h["doc_type"] for h in hits} <= {"note", "memory"}
        assert "m-2" not in {h["source_id"] for h in hits}, "tombstoned memories never surface"
        scores = [h["score"] for h in hits]
        assert scores == sorted(scores, reverse=True) and scores[0] == 0.9, "rerank scores order the hits"
        assert "Math/Groups.md" not in {h["source_id"] for h in hits}, "low rerank scores are filtered"
        assert result["profile"]["style_preferences"] == ["stepwise"]
        embed_bodies = [b for p, b in fake.requests if p == "/v1/embeddings"]
        rerank_bodies = [b for p, b in fake.requests if p == "/v1/rerank"]
        assert embed_bodies[0] == {"input": ["Why is a closed bounded set compact?"]}
        assert all(set(b) == {"input"} for b in embed_bodies)
        assert set(rerank_bodies[0]) == {"query", "documents", "top_n"} and rerank_bodies[0]["top_n"] <= 3
        # Exclusions are honored end to end (negative control).
        excluded = services.rag_search("compact", top_k=5, exclude_ids=["Math/Compactness.md"])
        assert "Math/Compactness.md" not in {h["source_id"] for h in excluded["hits"]}
    finally:
        services.close()
        fake.close()


def test_embedding_falls_back_to_the_secondary_endpoint_with_its_model(tmp_path: Path) -> None:
    primary = _Fake(fail_embed=True)
    fallback = _Fake()
    services = _services(tmp_path, primary, fallback_embed_url=fallback.url + "/v1/embeddings",
                         fallback_embed_model="fallback-model")
    try:
        services.rag_search("compact sets", top_k=2, use_rerank=False)
        body = next(b for p, b in fallback.requests if p == "/v1/embeddings")
        assert body == {"model": "fallback-model", "input": ["compact sets"]}
    finally:
        services.close()
        primary.close()
        fallback.close()


def test_unreachable_services_degrade_visibly_to_lexical_hits(tmp_path: Path) -> None:
    settings = KnowledgeSettings(vault_dir=_vault(tmp_path / "vault"), embed_url="http://127.0.0.1:9/v1/embeddings",
                                 embed_timeout_s=1)
    services = KnowledgeServices.build(settings, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache")
    try:
        result = services.rag_search("Heine-Borel compact", top_k=3)
        assert result["hits"] and result["errors"]["embed"]
    finally:
        services.close()


def test_notes_links_cross_links_memory_and_graphiti_episodes(tmp_path: Path) -> None:
    fake = _Fake()
    calls: list[tuple[str, dict[str, Any]]] = []

    def transport(endpoint: str, tool: str, args: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        calls.append((tool, args))
        if tool == "search_memory_facts":
            return {"facts": [{"uuid": "f1", "name": "fact", "fact": "Compactness is preserved by continuity."}]}
        return {"message": "queued"}

    settings = KnowledgeSettings(vault_dir=_vault(tmp_path / "vault"), embed_url=fake.url + "/v1/embeddings",
                                 graphiti_url="http://127.0.0.1:8120/mcp")
    services = KnowledgeServices.build(settings, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                                       graphiti_transport=transport)
    try:
        listing = services.list_notes(category="Math")
        assert {n["rel_path"] for n in listing} == {"Math/Compactness.md", "Math/Continuity.md", "Math/Groups.md"}
        note = services.get_note("Compactness")
        assert note["outlinks"][0]["resolved"] == "Math/Continuity.md"
        assert services.get_note("Math/Continuity")["backlinks"][0]["src_rel"] == "Math/Compactness.md"
        links = services.suggest_cross_links("compact sets", exclude_rel="Math/Compactness.md")
        assert all(x["rel_path"] != "Math/Compactness.md" and x["wikilink"].startswith("[[") for x in links)
        result = services.rag_search("compactness and continuity", top_k=4, use_rerank=False)
        assert any(h["doc_type"] == "graphiti_fact" for h in result["hits"])
        assert calls[0][1]["group_ids"] == ["main"]
        services.record_note_approved("Math/Compactness.md", "# Compactness\nbody")
        assert any(tool == "add_memory" and args["name"] == "vault:Math/Compactness.md" for tool, args in calls)
        assert any(ev["kind"] == "note_approved" for ev in services.memory.events())
        assert services.record_turn_memory(eid="main", question="q?", answer="a" * 50, turn_id="t1") is True
        assert services.record_turn_memory(eid="main", question="q?", answer="short", turn_id="t2") is False
    finally:
        services.close()
        fake.close()


def test_graphiti_transport_speaks_mcp_streamable_http_to_a_real_server(tmp_path: Path) -> None:
    import asyncio
    import socket
    import time

    import uvicorn
    from mcp.server.mcpserver import MCPServer

    from mpknowledge.graphiti import GraphitiAdapter
    from mpknowledge.graphiti_mcp import call_graphiti_tool
    from mpcore.http_guard import EgressPolicy

    received: list[dict[str, Any]] = []
    server = MCPServer(name="graphiti-fake")

    @server.tool(name="search_memory_facts")
    def search_memory_facts(query: str, max_facts: int = 10, group_ids: list[str] | None = None) -> dict[str, Any]:
        received.append({"tool": "search", "query": query, "group_ids": group_ids})
        return {"message": "ok", "facts": [{"uuid": "f-1", "fact": f"fact about {query}"}]}

    @server.tool(name="add_memory")
    def add_memory(name: str, episode_body: str, source: str = "text", source_description: str = "",
                   group_id: str = "") -> dict[str, Any]:
        received.append({"tool": "add", "name": name, "group_id": group_id})
        return {"message": "queued"}

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    uv = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), host="127.0.0.1", port=port, log_level="error",
                                       lifespan="on"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if uv.started:
                break
            time.sleep(0.02)
        endpoint = f"http://127.0.0.1:{port}/mcp"
        adapter = GraphitiAdapter(endpoint, transport=call_graphiti_tool, timeout_s=10, group_id="main",
                                  policy=EgressPolicy(allow_private=True, allowed_hosts=frozenset({"127.0.0.1"})))
        result = adapter.query("facts", "compactness", limit=3)
        assert not result.degraded and result.items[0]["fact"] == "fact about compactness"
        assert adapter.add_episode("vault:Math/X.md", "body text") is True
        assert received == [{"tool": "search", "query": "compactness", "group_ids": ["main"]},
                            {"tool": "add", "name": "vault:Math/X.md", "group_id": "main"}]
        # Negative control: an unknown tool surfaces as an error, never as an empty success.
        with pytest.raises(Exception):
            call_graphiti_tool(endpoint, "no_such_tool", {}, timeout_s=5)
    finally:
        uv.should_exit = True
        thread.join(10)
