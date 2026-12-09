"""Wave 8: profile edits and epistemic operations write the vault's learner-profile YAML and memory log."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpknowledge.bundle import KnowledgeBundle
from mpknowledge.memory import MemoryLog
from mpknowledge.profile import LearnerProfile, ProfileReadError
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

_JSON = {"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}


class _Config(WorkspaceConfig):
    bundle_settings: dict[str, Any] = {}


def _profile(tmp: Path) -> tuple[LearnerProfile, MemoryLog, Path]:
    vault = tmp / "vault"
    (vault / "Vault").mkdir(parents=True)
    memory = MemoryLog(vault)
    return LearnerProfile(vault, memory), memory, vault / ".kb-sync" / "profile" / "learner-profile.yaml"


def _yaml(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_epistemic_operations_update_the_yaml_and_log_history(tmp_path: Path) -> None:
    profile, memory, path = _profile(tmp_path)
    profile.apply_epistemic_ops([
        {"op": "UPSERT_MENTAL_MODEL", "concept": "Compactness", "summary": "Closed and bounded in R^n",
         "links_to": ["Continuity"], "domain": "topology", "evidence_quote": "closed and bounded"},
        {"op": "OPEN_THREAD", "thread": "Why does Heine-Borel fail in infinite dimensions?", "domain": "topology"},
        {"op": "LINK_CONCEPTS", "src": "Compactness", "dst": "Sequential compactness", "rel_type": "equivalent_in"},
        {"op": "UPSERT_PREF", "kind": "style_preference", "content": "Show every algebra step"},
    ], eid="main", event_id="turn-1")
    data = _yaml(path)
    assert data["mental_models"]["Compactness"]["summary"] == "Closed and bounded in R^n"
    assert {(e["src"], e["dst"]) for e in data["epistemic_links"]} == {
        ("Compactness", "Continuity"), ("Compactness", "Sequential compactness")}
    thread = data["open_threads"][0]
    assert thread["status"] == "open" and data["style_preferences"] == ["Show every algebra step"]
    assert data["profile_meta"]["evidence"] == {} or isinstance(data["profile_meta"]["evidence"], dict)

    profile.apply_epistemic_ops([
        {"op": "SUPERSEDE_MENTAL_MODEL", "concept": "Compactness", "summary": "Every open cover has a finite subcover"},
        {"op": "RESOLVE_THREAD", "thread": thread["id"], "resolution": "Closed balls are not compact"},
        {"op": "SUPERSEDE_PREF", "kind": "style_preference", "content": "Show key steps only",
         "replaces": ["Show every algebra step"]},
    ])
    data = _yaml(path)
    assert data["mental_models"]["Compactness"]["summary"] == "Every open cover has a finite subcover"
    assert data["open_threads"][0]["status"] == "resolved"
    assert data["style_preferences"] == ["Show key steps only"]
    timeline = memory.timeline(40)
    superseded = [t for t in timeline if t.get("superseded")]
    assert {t["content"] for t in superseded} == {"Closed and bounded in R^n", "Show every algebra step"}
    assert {t["op_type"] for t in timeline} >= {"ADD", "UPDATE", "RESOLVE", "LINK", "SUPERSEDE"}
    live_contents = {e["content"] for e in memory.events()}
    assert "Closed and bounded in R^n" not in live_contents, "superseded events leave RAG"
    assert not any(t.get("superseded") for t in memory.timeline(40, for_model=True))


def test_profile_entries_remove_resolve_add_and_record_mastery(tmp_path: Path) -> None:
    profile, memory, path = _profile(tmp_path)
    profile.record_event(kind="learning_gap", content="Uniform continuity", domain="analysis",
                         evidence_quote="I never get uniform continuity", source_event_id="turn-2")
    profile.record_event(kind="insight", content="Mastered epsilon-delta", mastery_concept="epsilon-delta",
                         mastery_level="solid")
    profile.record_event(kind="insight", content="Made-up claim", quarantined=True)
    data = _yaml(path)
    assert data["learning_gaps"] == ["Uniform continuity"]
    assert data["profile_meta"]["evidence"]["Uniform continuity"]["event_id"] == "turn-2"
    assert data["mastery"]["epsilon-delta"]["level"] == "solid"
    assert "Made-up claim" not in {e["content"] for e in memory.events()}
    assert any((tmp_path / "vault" / ".kb-sync" / "quarantine").glob("hallucinations-*.jsonl"))

    profile.update_entry(action="remove", kind="learning_gap", item="Uniform continuity")
    profile.update_entry(action="remove", mastery_key="epsilon-delta")
    profile.update_entry(action="add", kind="notation_preferences", item="Use \\mathbb{R}")
    profile.apply_epistemic_ops([{"op": "OPEN_THREAD", "thread": "Baire category"}])
    thread_id = _yaml(path)["open_threads"][0]["id"]
    profile.update_entry(action="resolve", thread_id=thread_id, resolution="Read Royden 7.8")
    data = _yaml(path)
    assert data["learning_gaps"] == [] and data["mastery"] == {}
    assert data["notation_preferences"] == ["Use \\mathbb{R}"]
    assert data["open_threads"][0]["resolution"] == "Read Royden 7.8"
    assert "Uniform continuity" not in {e["content"] for e in memory.events()}
    assert not any(t["content"] == "Uniform continuity" for t in memory.timeline(40)), "removed events leave history"
    with pytest.raises(ValueError):
        profile.update_entry(action="remove", kind="unknown_kind", item="x")


def test_unreadable_profile_is_never_overwritten(tmp_path: Path) -> None:
    profile, _memory, path = _profile(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ProfileReadError):
        profile.apply_epistemic_ops([{"op": "OPEN_THREAD", "thread": "x"}])
    with pytest.raises(ProfileReadError):
        profile.update_entry(action="add", kind="style_preference", item="y")
    assert path.read_text(encoding="utf-8") == "- just\n- a list\n"


def _config(tmp: Path) -> _Config:
    tmp = tmp.resolve()
    for name in ("docs", "state", "cache"):
        (tmp / name).mkdir(exist_ok=True)
    (tmp / "vault" / "Vault").mkdir(parents=True, exist_ok=True)
    return _Config(docs_root=tmp / "docs", state_dir=tmp / "state", cache_dir=tmp / "cache",
                   bundle_settings={"knowledge": {"vault_dir": str(tmp / "vault")}})


def test_memory_and_profile_routes_write_the_vault(tmp_path: Path) -> None:
    config = _config(tmp_path)
    bundle = KnowledgeBundle.from_workspace_config(config)
    path = tmp_path.resolve() / "vault" / ".kb-sync" / "profile" / "learner-profile.yaml"

    async def exercise() -> None:
        socks = bind_sockets(0, address="127.0.0.1")
        port = socks[0].getsockname()[1]
        config.allowed_origins.add(f"http://127.0.0.1:{port}")
        app = create_workspace_app(config, bundles=(bundle,))
        server = HTTPServer(app)
        server.add_sockets(socks)
        http = AsyncHTTPClient(force_instance=True)
        base = f"http://127.0.0.1:{port}"

        async def post(route: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            resp = await http.fetch(base + route, method="POST", headers=_JSON, body=json.dumps(body),
                                    raise_error=False)
            return resp.code, json.loads(resp.body)

        try:
            code, ops = await post("/api/kb/manual/memory", {"operations": [
                {"op": "UPSERT_MENTAL_MODEL", "concept": "Norm", "summary": "Length of a vector"}]})
            assert code == 200 and ops["profile"]["mental_models"]["Norm"]["summary"] == "Length of a vector"
            code, event = await post("/api/kb/manual/memory", {"kind": "style_preference", "content": "Prefer proofs"})
            assert code == 200 and event["event"]["content"] == "Prefer proofs"
            code, removed = await post("/api/kb/profile/remove", {"kind": "style_preference", "item": "Prefer proofs"})
            assert code == 200 and removed["profile"]["style_preferences"] == []
            data = _yaml(path)
            assert data["mental_models"]["Norm"]["summary"] == "Length of a vector" and data["style_preferences"] == []
            got = json.loads((await http.fetch(base + "/api/kb/manual/memory", headers=_JSON)).body)
            assert got["profile"]["mental_models"]["Norm"]["summary"] == "Length of a vector"
            assert got["timeline"][0]["kind"] == "mental_model"
            # Negative control: a damaged profile file answers 409/503 and stays untouched.
            path.write_text("[broken", encoding="utf-8")
            code, err = await post("/api/kb/manual/memory", {"operations": [{"op": "OPEN_THREAD", "thread": "t"}]})
            assert code == 409 and err["error"] == "profile_unreadable"
            read = await http.fetch(base + "/api/kb/manual/memory", headers=_JSON, raise_error=False)
            assert read.code == 503
            notes = json.loads((await http.fetch(base + "/api/kb/notes", headers=_JSON)).body)
            assert notes["profile"] is None and "profile_error" in notes
            assert path.read_text(encoding="utf-8") == "[broken"
        finally:
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), 5)
            http.close()
            close_workspace_app(app)

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()



def test_kb_browser_wire_update_delete_default_mcp_off_rich_notes_graph_and_exclusions(tmp_path: Path) -> None:
    from mpknowledge.graphiti import GraphitiAdapter
    from mpknowledge.graphiti_mcp import _decode

    config = _config(tmp_path)
    notes_dir = tmp_path.resolve() / "vault" / "Vault" / "Math"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "Spectral.md").write_text(
        "---\ntitle: Spectral Radius\ntags: [linear-algebra]\nlean_verified: true\n---\nSee [[Math/Norm]].\n",
        encoding="utf-8",
    )
    (notes_dir / "Norm.md").write_text("---\ntitle: Operator Norm\n---\nBounds spectral radius.\n", encoding="utf-8")

    # Plain-text non-JSON reply from Graphiti MCP decodes as {"text": ...}
    class _Block:
        text = "Episode queued for processing"

    class _PlainRes:
        isError = False
        structuredContent = None
        content = [_Block()]

    assert _decode(_PlainRes()) == {"text": "Episode queued for processing"}

    # Offline Graphiti add_episode returns False without raising
    def _offline(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("graphiti offline")

    from mpcore.http_guard import EgressPolicy

    offline_adapter = GraphitiAdapter(
        "http://127.0.0.1:8120/mcp", transport=_offline, timeout_s=2.0,
        policy=EgressPolicy(allow_private=True, allowed_hosts=frozenset({"127.0.0.1"})),
    )
    assert offline_adapter.add_episode("vault:Math/Spectral.md", "body") is False

    # Fake Graphiti returning nodes + facts for graph merge & recall suppression tests
    class _FakeGraphiti:
        def query(self, kind: str, query: str, *, limit: int = 10):
            from mpknowledge.graphiti import MemoryQueryResult
            if kind == "nodes":
                return MemoryQueryResult(
                    ({"uuid": "n1", "name": "Spectral Radius", "labels": ["Concept"]},
                     {"uuid": "n2", "name": "Matrix Norm", "labels": ["Concept"]}),
                    False, None,
                )
            return MemoryQueryResult(
                ({"uuid": "f1", "name": "BOUNDED_BY", "fact": "Spectral radius <= norm",
                  "source_node_uuid": "n1", "target_node_uuid": "n2"},),
                False, None,
            )

    bundle = KnowledgeBundle.from_workspace_config(config, memory_port=_FakeGraphiti())
    assert bundle.is_knowledge_mcp_enabled() is False, "knowledge_mcp must default to OFF"
    # Give services the fake graphiti too
    bundle.services._graphiti = _FakeGraphiti()  # type: ignore[assignment]

    async def exercise() -> None:
        socks = bind_sockets(0, address="127.0.0.1")
        port = socks[0].getsockname()[1]
        config.allowed_origins.add(f"http://127.0.0.1:{port}")
        app = create_workspace_app(config, bundles=(bundle,))
        server = HTTPServer(app)
        server.add_sockets(socks)
        http = AsyncHTTPClient(force_instance=True)
        base = f"http://127.0.0.1:{port}"

        async def post(route: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            resp = await http.fetch(base + route, method="POST", headers=_JSON, body=json.dumps(body), raise_error=False)
            return resp.code, json.loads(resp.body)

        try:
            # 1. Model routes blocked 403 while knowledge_mcp defaults to False
            blocked = await http.fetch(base + "/api/kb/memory", headers=_JSON, raise_error=False)
            assert blocked.code == 403

            # 2. Rich GET /api/kb/notes & GET /api/kb/manual/note (including lookup by title)
            listing = json.loads((await http.fetch(base + "/api/kb/notes", headers=_JSON)).body)
            spec_entry = next(n for n in listing["notes"] if n["rel_path"] == "Math/Spectral.md")
            assert spec_entry["title"] == "Spectral Radius" and spec_entry["lean_verified"] is True
            assert spec_entry["tags"] == ["linear-algebra"] and "rag_excluded" in spec_entry

            rich = json.loads((await http.fetch(base + "/api/kb/manual/note?target=Spectral%20Radius", headers=_JSON)).body)
            assert rich["rel_path"] == "Math/Spectral.md" and rich["outlinks"][0]["resolved"] == "Math/Norm.md"
            norm_rich = json.loads((await http.fetch(base + "/api/kb/manual/note?target=Math/Norm", headers=_JSON)).body)
            assert norm_rich["backlinks"][0]["src_rel"] == "Math/Spectral.md"

            # 3. Exact kb-browser.js payloads for /api/kb/note/update and /api/kb/note/delete (no approved_* needed)
            code, upd = await post("/api/kb/note/update", {
                "old_rel_path": "Math/Norm.md", "rel_path": "Math/Norm.md",
                "content": "---\ntitle: Operator Norm\n---\nUpdated body.\n",
            })
            assert code == 200 and upd["ok"] is True and upd["note"]["rel_path"] == "Math/Norm.md"
            assert "Updated body." in upd["note"]["content"]

            # 4. POST /api/kb/profile/remove supports action="add" + epistemic ops populate GET /api/kb/graph
            code, added = await post("/api/kb/profile/remove", {
                "action": "add", "kind": "style_preference", "item": "Use concise notation",
            })
            assert code == 200 and "Use concise notation" in added["profile"]["style_preferences"]
            await post("/api/kb/manual/memory", {
                "eid": "main", "event_id": "turn-excluded-1",
                "operations": [
                    {"op": "UPSERT_MENTAL_MODEL", "concept": "Compactness", "summary": "Finite subcover",
                     "links_to": ["Spectral Radius"]},
                    {"op": "OPEN_THREAD", "thread": "Check infinite dim", "related_concepts": ["Compactness"]},
                ],
            })
            graph = json.loads((await http.fetch(base + "/api/kb/graph?graphiti_query=Spectral", headers=_JSON)).body)
            node_types = {n["node_type"] for n in graph["nodes"]}
            assert {"note", "concept", "thread"} <= node_types
            assert any(n["category"] == "Graphiti \u5b9e\u4f53" for n in graph["nodes"])
            assert any(e.get("fact") == "Spectral radius <= norm" for e in graph["edges"])
            assert all("title" in n and "degree" in n for n in graph["nodes"])

            # 5. Context exclusion suppresses Graphiti recall and filters get_model_profile()
            bundle.set_knowledge_mcp_enabled(True)
            (config.state_dir / "explainer-state.json").write_text(
                json.dumps({"excluded_turns": {"main": ["turn-excluded-1"]}}), encoding="utf-8",
            )
            assert bundle.services.graphiti_recall_allowed() is False
            model_mem = json.loads((await http.fetch(base + "/api/kb/memory?q=Spectral", headers=_JSON)).body)
            assert model_mem["graphiti_queried"] is False and model_mem["graphiti_facts"] == []
            assert "Compactness" not in model_mem["profile"]["mental_models"]
            assert model_mem["profile"]["open_threads"] == []
            code, rag_res = await post("/api/kb/rag", {"query": "Spectral", "top_k": 5})
            assert code == 200 and not any(h["doc_type"] == "graphiti_fact" for h in rag_res["hits"])
            assert "Compactness" not in rag_res["profile"]["mental_models"]

            # 6. Delete note with exact kb-browser.js payload
            code, deleted = await post("/api/kb/note/delete", {"rel_path": "Math/Norm.md"})
            assert code == 200 and deleted["ok"] is True and deleted["rel_path"] == "Math/Norm.md"
        finally:
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), 5)
            http.close()
            close_workspace_app(app)

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
