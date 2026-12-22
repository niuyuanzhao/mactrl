"""Targeted unit tests for Wave 3B Knowledge refactorings and efficiency invariants."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.fs import sha256_hex
from mpknowledge import GraphLayers, KnowledgeVault, assemble_graph, vault as vault_module
from mpknowledge.bundle import KnowledgeBundle
from mpknowledge.graphiti import MemoryQueryResult
from mpknowledge.rag import embed_tag
from mpknowledge.services import KnowledgeServices
from mpknowledge.settings import KnowledgeSettings
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

_FETCH = {"Sec-Fetch-Site": "same-origin"}
_JSON_HEADERS = {**_FETCH, "Content-Type": "application/json"}


class _RecordingPort:
    def __init__(
        self,
        *,
        nodes: tuple[dict[str, Any], ...] = (),
        facts: tuple[dict[str, Any], ...] = (),
        node_error: str | None = None,
        fact_error: str | None = None,
    ) -> None:
        self._nodes = nodes
        self._facts = facts
        self._node_error = node_error
        self._fact_error = fact_error
        self.calls: list[tuple[str, str, int]] = []

    def query(self, kind: str, query: str, *, limit: int = 10) -> MemoryQueryResult:
        self.calls.append((kind, query, limit))
        if kind == "nodes":
            return MemoryQueryResult(self._nodes[:limit], self._node_error is not None, self._node_error)
        return MemoryQueryResult(self._facts[:limit], self._fact_error is not None, self._fact_error)


@asynccontextmanager
async def _serve(app):
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    http = AsyncHTTPClient(force_instance=True)
    port = sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    try:
        yield http, base
    finally:
        server.stop()
        try:
            await asyncio.wait_for(server.close_all_connections(), 5.0)
        finally:
            http.close()
            close_workspace_app(app)


def test_assemble_graph_and_degradation(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    (root / "math").mkdir(parents=True)
    (root / "math" / "a.md").write_text(
        "---\ntitle: Alpha\n---\nLinks [[b]], [[b]], and [[missing-lemma]].\n",
        encoding="utf-8",
    )
    (root / "math" / "b.md").write_text("---\ntitle: Beta\n---\nBody.\n", encoding="utf-8")
    kv = KnowledgeVault(root, tmp_path / "kb.sqlite3")
    try:
        kv.sync_from_vault()
        snap = kv.note_snapshot()

        # Configured mode: omits unresolved nodes, dedups edges, enriches profile, uses 30/40 Graphiti limits.
        cfg_port = _RecordingPort(
            nodes=({"uuid": "u1", "name": "Alpha", "labels": ["Concept", "Math"]},),
            facts=({"source_node_uuid": "u1", "target_node_name": "Gamma", "name": "LINKS", "fact": "f"},),
            node_error="node_down",
            fact_error="fact_down",
        )
        profile = {
            "mental_models": {"Alpha": {"domain": "math", "summary": "s", "links_to": ["Delta"]}},
            "open_threads": [{"id": "t1", "status": "open", "thread": "Why?", "domain": "math",
                              "related_concepts": ["Delta"]}],
        }
        cfg = assemble_graph(
            snap,
            GraphLayers(include_epistemic=True, profile=profile, profile_error="partial",
                        graphiti_query="Alpha", memory_port=cfg_port, excluded_notes=frozenset({"math/b.md"})),
        )
        assert cfg_port.calls == [("nodes", "Alpha", 30), ("facts", "Alpha", 40)]
        assert cfg["profile_error"] == "partial"
        assert cfg["graphiti_error"] == "node_down; fact_down"
        cfg_ids = {n["id"] for n in cfg["nodes"]}
        assert "missing-lemma" not in cfg_ids
        assert next(n for n in cfg["nodes"] if n["id"] == "math/b.md")["excluded"] is True
        assert {"math/a.md", "math/b.md", "concept:Delta", "thread:t1", "graphiti:Gamma"} <= cfg_ids
        assert sum(1 for e in cfg["edges"] if e["source"] == "math/a.md" and e["target"] == "math/b.md") == 1

        # Configured mode with include_epistemic=False skips Graphiti work completely.
        quiet_port = _RecordingPort()
        notes_only = assemble_graph(
            snap,
            GraphLayers(include_epistemic=False, graphiti_query="Alpha", memory_port=quiet_port),
        )
        assert quiet_port.calls == []
        assert notes_only["graphiti_queried"] is False
    finally:
        kv.close()


def test_configured_rag_and_memory_timeline_skip_unused_memory_log_snapshot(tmp_path: Path, monkeypatch) -> None:
    real_tmp = tmp_path.resolve()
    for name in ("docs", "state", "cache"):
        (real_tmp / name).mkdir()
    vault_root = real_tmp / "kb-vault"
    (vault_root / "Vault" / "Math").mkdir(parents=True)
    (vault_root / "Vault" / "Math" / "Eigen.md").write_text("# Eigen\nSpectral theorem.\n", encoding="utf-8")
    mem_dir = vault_root / ".kb-sync" / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "events-2026-12.jsonl").write_text(
        json.dumps({"id": "m-1", "kind": "insight", "title": "T", "content": "Spectral insight"}) + "\n",
        encoding="utf-8",
    )

    services = KnowledgeServices.build(
        KnowledgeSettings(vault_dir=vault_root), state_dir=real_tmp / "state", cache_dir=real_tmp / "cache",
    )
    bundle = KnowledgeBundle(
        services, knowledge_mcp_enabled=True,
        state_file=real_tmp / "state" / "knowledge-bundle-state.json",
    )
    config = WorkspaceConfig(
        docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache", require_password=False,
    )

    # Track calls to services.memory.events() vs services.memory.timeline().
    event_calls: list[str] = []
    orig_events = services.memory.events

    def counted_events():
        event_calls.append("events")
        return orig_events()

    monkeypatch.setattr(services.memory, "events", counted_events)

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve(app) as (http, base):
            # Configured GET /api/kb/manual/memory uses services.memory.timeline() and must NOT call memory.events().
            event_calls.clear()
            mem_resp = await http.fetch(base + "/api/kb/manual/memory", headers=_FETCH)
            assert mem_resp.code == 200
            assert len(json.loads(mem_resp.body)["timeline"]) == 1
            assert event_calls == [], f"Configured memory GET should not call memory.events(): {event_calls}"

            # Configured POST /api/kb/rag only calls memory.events() inside services.refresh(), NOT on the loop.
            event_calls.clear()
            rag_resp = await http.fetch(
                base + "/api/kb/rag", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"query": "Spectral", "top_k": 5, "include_profile": False}),
            )
            assert rag_resp.code == 200
            assert len(event_calls) == 1, f"Expected only services.refresh() to read memory events, got {event_calls}"

    asyncio.run(exercise())


def test_list_and_graph_avoid_n_plus_1_note_reads_and_refresh_on_edit(tmp_path: Path, monkeypatch) -> None:
    real_tmp = tmp_path.resolve()
    vault_root = real_tmp / "kb-vault"
    notes_dir = vault_root / "Vault" / "Math"
    notes_dir.mkdir(parents=True)
    for i in range(5):
        (notes_dir / f"Note{i}.md").write_text(
            f"---\ntitle: Note {i}\ntags: [t{i}]\n---\nBody {i} links [[Math/Note{(i + 1) % 5}]].\n",
            encoding="utf-8",
        )
    services = KnowledgeServices.build(
        KnowledgeSettings(vault_dir=vault_root), state_dir=real_tmp / "state", cache_dir=real_tmp / "cache",
    )
    bundle = KnowledgeBundle(services)
    try:
        # Warm index once.
        services.vault.sync_from_vault()

        # Spy on file opens, vault.get_note, and note_meta parsing.
        opens: list[str] = []
        orig_open = vault_module._open_regular

        def spy_open(path, *, dir_fd):
            opens.append(str(path))
            return orig_open(path, dir_fd=dir_fd)

        get_note_calls: list[str] = []
        orig_get_note = services.vault.get_note

        def spy_get_note(note_id):
            get_note_calls.append(note_id)
            return orig_get_note(note_id)

        meta_calls: list[str] = []
        orig_meta = vault_module.note_meta

        def spy_meta(rel_path, md_text):
            meta_calls.append(rel_path)
            return orig_meta(rel_path, md_text)

        monkeypatch.setattr(vault_module, "_open_regular", spy_open)
        monkeypatch.setattr(services.vault, "get_note", spy_get_note)
        monkeypatch.setattr(vault_module, "note_meta", spy_meta)

        listed = bundle._list_indexed_notes()
        assert len(listed) == 5
        assert all(n["digest"] and n["preview"] for n in listed)
        assert opens == []
        assert get_note_calls == []
        assert meta_calls == []

        graph = services.get_graph(include_epistemic=False)
        assert len(graph["nodes"]) == 5 and len(graph["edges"]) == 5
        assert opens == []
        assert get_note_calls == []
        assert meta_calls == []

        # Editing one note invalidates only that file's cached record and updates digest/preview/title.
        target = notes_dir / "Note0.md"
        updated_text = "---\ntitle: Note Zero Updated\n---\nFresh preview body.\n"
        tmp_swap = notes_dir / "Note0.md.swap"
        tmp_swap.write_text(updated_text, encoding="utf-8")
        tmp_swap.replace(target)

        listed_after = bundle._list_indexed_notes()
        n0 = next(n for n in listed_after if n["rel_path"] == "Math/Note0.md")
        assert n0["title"] == "Note Zero Updated"
        assert n0["digest"] == sha256_hex(updated_text.encode("utf-8"))
        assert "Fresh preview body." in n0["preview"]
        assert opens == ["Note0.md"]
        assert meta_calls == ["Math/Note0.md"]
    finally:
        bundle.close()


def test_sync_from_vault_scans_and_decodes_outside_sqlite_write_transaction(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "a.md").write_text("# A\nhello", encoding="utf-8")
    (root / "b.md").write_text("# B\nworld", encoding="utf-8")
    kv = KnowledgeVault(root, tmp_path / "notes.db")
    try:
        in_tx = False
        orig_tx = kv._store.transaction
        events: list[tuple[str, bool]] = []

        def tracked_tx(fn):
            nonlocal in_tx
            in_tx = True
            try:
                return orig_tx(fn)
            finally:
                in_tx = False

        orig_walk = vault_module._markdown_files
        orig_open = vault_module._open_regular

        def tracked_walk(dir_fd, prefix=""):
            events.append(("walk", in_tx))
            yield from orig_walk(dir_fd, prefix)

        def tracked_open(path, *, dir_fd):
            events.append(("open:" + str(path), in_tx))
            return orig_open(path, dir_fd=dir_fd)

        monkeypatch.setattr(kv._store, "transaction", tracked_tx)
        monkeypatch.setattr(vault_module, "_markdown_files", tracked_walk)
        monkeypatch.setattr(vault_module, "_open_regular", tracked_open)

        res = kv.sync_from_vault()
        assert (res.indexed, res.removed) == (2, 0)
        assert ("walk", False) in events
        assert ("open:a.md", False) in events
        assert ("open:b.md", False) in events
        assert all(tx_flag is False for _, tx_flag in events)
    finally:
        kv.close()


def test_access_gate_parity_state_io_and_typed_post_validation(tmp_path: Path) -> None:
    real_tmp = tmp_path.resolve()
    for name in ("docs", "state", "cache", "vault"):
        (real_tmp / name).mkdir()
    vault_dir = real_tmp / "vault" / "Vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "note.md").write_text("# Note\nBody.", encoding="utf-8")
    (vault_dir / "Assets").mkdir()
    (vault_dir / "Assets" / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    # Corrupt boot state is tolerated without crashing.
    state_file = real_tmp / "state" / "kb-state.json"
    state_file.write_text("{not valid json", encoding="utf-8")
    services = KnowledgeServices.build(KnowledgeSettings(vault_dir=vault_dir.parent),
                                       state_dir=real_tmp / "state", cache_dir=real_tmp / "cache")
    kv = services.vault
    bundle = KnowledgeBundle(services, knowledge_mcp_enabled=False, state_file=state_file)
    config = WorkspaceConfig(
        docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache", require_password=False,
    )

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve(app) as (http, base):
            # Manual routes require exactly one Sec-Fetch-Site: same-origin; cross-site/missing/none rejected 403.
            for path in ("/api/kb/manual/note?id=note.md", "/api/kb/manual/memory"):
                for bad_headers in ({}, {"Sec-Fetch-Site": "none"}, {"Sec-Fetch-Site": "cross-site"}):
                    resp = await http.fetch(base + path, headers=bad_headers, raise_error=False)
                    assert resp.code == 403
                    if bad_headers.get("Sec-Fetch-Site") != "cross-site":
                        assert json.loads(resp.body) == {
                            "ok": False, "error": "manual_requires_same_origin_browser", "retry": False,
                        }
                ok = await http.fetch(base + path, headers=_FETCH)
                assert ok.code == 200

            # Model routes stay blocked when MCP disabled even with same-origin header or manual=1 query param.
            for path in ("/api/kb/note?id=note.md&manual=1", "/api/kb/memory?manual=1"):
                resp = await http.fetch(base + path, headers=_FETCH, raise_error=False)
                assert resp.code == 403
                assert json.loads(resp.body) == {"ok": False, "error": "knowledge_mcp_disabled", "retry": False}

            # Invalid POST payloads return plain 400 via _validated_json without mutating state.
            bundle.set_knowledge_mcp_enabled(True)
            for route, bad_body in (
                ("/api/kb/query", {"query": 123}),
                ("/api/kb/note", {"rel_path": "x.md", "content": "x", "approved_write": "yes"}),
                ("/api/kb/note/update", {"content": 42}),
                ("/api/kb/note/delete", {"rel_path": "note.md", "unknown": 1}),
                ("/api/kb/profile/remove", {"action": "nope"}),
                ("/api/kb/rag", {"query": "x", "top_k": "8"}),
                ("/api/kb/memory", {"extra": True}),
                ("/api/kb/manual/context", {"doc_type": "invalid", "source_id": "x", "excluded": True}),
            ):
                resp = await http.fetch(
                    base + route, method="POST", headers=_JSON_HEADERS,
                    body=json.dumps(bad_body), raise_error=False,
                )
                assert resp.code == 400, (route, resp.code)

            # Asset headers keep explicit private cache policy via mpcore.http_guard.asset_response_headers.
            asset = await http.fetch(base + "/api/kb/asset/pic.png", headers=_FETCH)
            assert asset.code == 200
            assert asset.headers["Cache-Control"] == "private, max-age=86400"
            assert asset.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
            assert asset.headers["X-Content-Type-Options"] == "nosniff"
            assert "Content-Disposition" not in asset.headers

            # State write uses write_json_private (0600, valid JSON).
            saved = await http.fetch(
                base + "/api/kb/manual/context", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"doc_type": "note", "source_id": "note.md", "excluded": True}),
            )
            assert saved.code == 200
            assert (os.stat(state_file).st_mode & 0o777) == 0o600
            assert json.loads(state_file.read_text(encoding="utf-8"))["excluded_notes"] == ["note.md"]

    asyncio.run(exercise())


def test_concurrent_sync_from_vault_preserves_indexed_notes(tmp_path: Path) -> None:
    """Concurrent sync_from_vault scans open independent dir FDs and never delete valid rows."""
    import threading

    root = tmp_path.resolve() / "vault"
    (root / "Notes").mkdir(parents=True)
    (root / "Notes" / "Approved model.md").write_text("# Approved\n\nBody.\n", encoding="utf-8")
    kv = KnowledgeVault(root, tmp_path.resolve() / "notes.db")
    try:
        kv.sync_from_vault()
        assert len(kv.list_notes()) == 1
        errors: list[tuple[int, int]] = []
        barrier = threading.Barrier(2)

        def worker() -> None:
            for _ in range(40):
                barrier.wait()
                res = kv.sync_from_vault()
                count = len(kv.list_notes())
                if res.removed != 0 or count != 1:
                    errors.append((res.removed, count))

        t1, t2 = threading.Thread(target=worker), threading.Thread(target=worker)
        t1.start(); t2.start(); t1.join(); t2.join()
        assert errors == []
        assert len(kv.list_notes()) == 1
    finally:
        kv.close()
