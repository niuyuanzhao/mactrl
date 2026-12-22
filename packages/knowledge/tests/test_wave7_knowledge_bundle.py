"""Wave 7b-1 tests for full /api/kb/* parity routes, MCP gate, RAG exclusions, graph, memory, and assets."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any

from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpknowledge.bundle import KnowledgeBundle
from mpknowledge.graphiti import MemoryQueryResult
from mpknowledge.services import KnowledgeServices
from mpknowledge.settings import KnowledgeSettings
from mpknowledge.vault import KnowledgeVault
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

_FETCH = {"Sec-Fetch-Site": "same-origin"}
_JSON_HEADERS = {**_FETCH, "Content-Type": "application/json"}
_TIMEOUT = 5.0


class _StubMemoryPort:
    def __init__(self, facts: tuple[dict[str, Any], ...]) -> None:
        self._facts = facts
        self.calls: list[tuple[str, str, int]] = []

    def query(self, kind: str, query: str, *, limit: int = 10) -> MemoryQueryResult:
        self.calls.append((kind, query, limit))
        return MemoryQueryResult(items=self._facts[:limit], degraded=False, error=None)


@asynccontextmanager
async def _serve_app(app):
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
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
        finally:
            http.close()
            close_workspace_app(app)


def test_knowledge_bundle_full_parity_mcp_gate_exclusions_update_delete_graph_memory_and_assets(tmp_path: Path) -> None:
    real_tmp = tmp_path.resolve()
    docs = real_tmp / "docs"
    docs.mkdir()
    state = real_tmp / "state"
    state.mkdir()
    cache = real_tmp / "cache"
    cache.mkdir()
    vault_dir = real_tmp / "vault" / "Vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "profile.md").write_text("Prefers formal proofs.", encoding="utf-8")
    (vault_dir / "math").mkdir()
    (vault_dir / "math" / "spectral.md").write_text(
        "# Spectral Theorem\nLinks to [[perron]] and [[missing-lemma]].\nEigenvalues are real.",
        encoding="utf-8",
    )
    (vault_dir / "math" / "perron.md").write_text(
        "# Perron-Frobenius\nEigenvalues of positive matrices are strictly positive.",
        encoding="utf-8",
    )
    (vault_dir / "Assets").mkdir()
    (vault_dir / "Assets" / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\nok")

    services = KnowledgeServices.build(KnowledgeSettings(vault_dir=vault_dir.parent),
                                       state_dir=real_tmp / "state", cache_dir=real_tmp / "cache")
    vault = services.vault

    memory_stub = _StubMemoryPort(facts=({"fact": "User studied Perron-Frobenius", "uuid": "f-1"},))
    mcp_flag = {"enabled": False}
    entries = [{"kind": "style_preference", "item": "Show full proofs"}]
    state_file = state / "kb-bundle-state.json"
    state_file.write_text(json.dumps({"profile_entries": entries}), encoding="utf-8")
    bundle = KnowledgeBundle(
        services,
        memory_port=memory_stub,
        knowledge_mcp_enabled=lambda: mcp_flag["enabled"],
        state_file=state_file,
    )
    config = WorkspaceConfig(docs_root=docs, state_dir=state, cache_dir=cache, require_password=False)

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base):
            # 1. Model-facing /api/kb/rag and /api/kb/memory blocked 403 when knowledge_mcp_enabled=False
            rag_blocked = await http.fetch(
                base + "/api/kb/rag",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"query": "Eigenvalues"}),
                raise_error=False,
            )
            assert rag_blocked.code == 403
            assert json.loads(rag_blocked.body) == {"ok": False, "error": "knowledge_mcp_disabled", "retry": False}

            mem_blocked = await http.fetch(base + "/api/kb/memory", raise_error=False)
            assert mem_blocked.code == 403
            assert json.loads(mem_blocked.body)["error"] == "knowledge_mcp_disabled"

            # 2. Manual routes bypass the model MCP gate (200)
            manual_note = await http.fetch(base + "/api/kb/manual/note?id=math/perron.md", headers=_FETCH)
            assert manual_note.code == 200
            assert "Perron-Frobenius" in json.loads(manual_note.body)["content"]

            manual_mem_post = await http.fetch(
                base + "/api/kb/manual/memory",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({
                    "kind": "insight",
                    "title": "Matrix intuition",
                    "content": "Eigenvalues govern asymptotic growth.",
                    "source_id": "turn-mem-1",
                }),
            )
            assert manual_mem_post.code == 200
            mem_event = json.loads(manual_mem_post.body)["event"]

            manual_mem_get = await http.fetch(base + "/api/kb/manual/memory?q=Perron", headers=_FETCH)
            assert manual_mem_get.code == 200
            m_body = json.loads(manual_mem_get.body)
            assert len(m_body["timeline"]) == 1 and m_body["profile_entries"] == entries
            assert m_body["graphiti_queried"] is True and len(m_body["graphiti_facts"]) == 1

            # 3. Enable model MCP gate -> /api/kb/rag returns both notes and memory
            mcp_flag["enabled"] = True
            rag_all = json.loads((await http.fetch(
                base + "/api/kb/rag",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"query": "Eigenvalues", "top_k": 10}),
            )).body)
            hit_ids = {h["id"] for h in rag_all["hits"]}
            assert "math/perron.md" in hit_ids
            assert "math/spectral.md" in hit_ids
            assert mem_event["id"] in hit_ids

            # 4. Exclude math/perron.md and turn-mem-1 via /api/kb/manual/context -> really hidden from /api/kb/rag!
            excl_note = await http.fetch(
                base + "/api/kb/manual/context",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"doc_type": "note", "source_id": "math/perron.md", "excluded": True}),
            )
            assert excl_note.code == 200 and json.loads(excl_note.body)["excluded"] is True

            excl_mem = await http.fetch(
                base + "/api/kb/manual/context",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"doc_type": "memory", "source_id": mem_event["id"], "excluded": True}),
            )
            assert excl_mem.code == 200

            rag_filtered = json.loads((await http.fetch(
                base + "/api/kb/rag",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"query": "Eigenvalues", "top_k": 10}),
            )).body)
            filtered_ids = {h["id"] for h in rag_filtered["hits"]}
            assert "math/perron.md" not in filtered_ids
            assert mem_event["id"] not in filtered_ids
            assert "math/spectral.md" in filtered_ids

            # Model /api/kb/memory hides excluded memory while /api/kb/manual/memory still shows full timeline
            model_mem = json.loads((await http.fetch(base + "/api/kb/memory")).body)
            assert model_mem["timeline"] == []
            manual_mem_still = json.loads((await http.fetch(base + "/api/kb/manual/memory", headers=_FETCH)).body)
            assert len(manual_mem_still["timeline"]) == 1

            # 5. GET /api/kb/notes lists indexed notes + profile + category/query filter
            notes_resp = json.loads((await http.fetch(base + "/api/kb/notes?category=math&q=Spectral")).body)
            assert [n["id"] for n in notes_resp["notes"]] == ["math/spectral.md"]
            assert isinstance(notes_resp["profile"], dict) and notes_resp["profile_entries"] == entries

            # 6. GET /api/kb/graph builds wikilink edges + optional Graphiti facts
            graph_resp = json.loads((await http.fetch(base + "/api/kb/graph?graphiti_query=Perron")).body)
            assert any(e["source"] == "math/spectral.md" and e["target"] == "math/perron.md" for e in graph_resp["edges"])
            assert graph_resp["graphiti_queried"] is True and len(graph_resp["graphiti_facts"]) == 1

            # 7. POST /api/kb/note/update (in-place + CAS conflict check) & POST /api/kb/note/delete
            spec_note = json.loads((await http.fetch(base + "/api/kb/manual/note?id=math/spectral.md", headers=_FETCH)).body)
            bad_cas = await http.fetch(
                base + "/api/kb/note/update",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({
                    "old_rel_path": "math/spectral.md",
                    "content": "# Stale update",
                    "approved_write": True,
                    "expected_digest": "0" * 64,
                }),
                raise_error=False,
            )
            assert bad_cas.code == 409

            good_upd = await http.fetch(
                base + "/api/kb/note/update",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({
                    "old_rel_path": "math/spectral.md",
                    "new_rel_path": "math/spectral-v2.md",
                    "content": "# Spectral Theorem v2\nUpdated body.",
                    "approved_write": True,
                    "expected_digest": spec_note["digest"],
                }),
            )
            assert good_upd.code == 200
            assert vault.get_note("math/spectral.md") is None
            assert vault.get_note("math/spectral-v2.md") is not None

            del_resp = await http.fetch(
                base + "/api/kb/note/delete",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"rel_path": "math/spectral-v2.md", "approved_delete": True}),
            )
            assert del_resp.code == 200 and json.loads(del_resp.body)["deleted"] == "math/spectral-v2.md"
            assert vault.get_note("math/spectral-v2.md") is None

            # Reject deleting profile.md or escaping path
            for bad_del in ("profile.md", "../outside.md"):
                resp = await http.fetch(
                    base + "/api/kb/note/delete",
                    method="POST",
                    headers=_JSON_HEADERS,
                    body=json.dumps({"rel_path": bad_del, "approved_delete": True}),
                    raise_error=False,
                )
                assert resp.code == 400

            # 8. POST /api/kb/manual/memory operations + POST /api/kb/profile/remove
            created = await http.fetch(
                base + "/api/kb/manual/memory", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"operations": [{"op": "OPEN_THREAD", "thread": "compact operators"}]}),
            )
            thread_id = json.loads(created.body)["profile"]["open_threads"][0]["id"]
            resolved = await http.fetch(
                base + "/api/kb/profile/remove",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"action": "resolve", "thread_id": thread_id, "resolution": "proved"}),
            )
            assert resolved.code == 200 and json.loads(resolved.body)["profile"]["open_threads"][0]["status"] == "resolved"

            removed = await http.fetch(
                base + "/api/kb/profile/remove",
                method="POST",
                headers=_JSON_HEADERS,
                body=json.dumps({"action": "remove", "thread_id": thread_id}),
            )
            assert removed.code == 200 and json.loads(removed.body)["profile"]["open_threads"] == []

            # 9. GET /api/kb/asset/<name> resolves Vault/Assets/<name> images only; notes/profile blocked
            asset_ok = await http.fetch(base + "/api/kb/asset/diagram.png")
            assert asset_ok.code == 200 and asset_ok.body == b"\x89PNG\r\n\x1a\nok"
            assert asset_ok.headers["Content-Type"] == "image/png"
            assert asset_ok.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"

            asset_prof = await http.fetch(base + "/api/kb/asset/profile.md", raise_error=False)
            assert asset_prof.code == 400
            asset_note = await http.fetch(base + "/api/kb/asset/math/perron.md", raise_error=False)
            assert asset_note.code == 400
            asset_q = await http.fetch(base + "/api/kb/asset?rel=diagram.png")
            assert asset_q.code == 200 and asset_q.body == b"\x89PNG\r\n\x1a\nok"

    asyncio.run(exercise())


def test_vault_locked_delete_and_rename_enforce_approval_cas_symlinks_and_races(tmp_path: Path, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    import pytest

    from mpcore.fs import DigestMismatchError, sha256_hex
    from mpknowledge import vault as vault_module

    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    store = KnowledgeVault(root, tmp_path / "kb.sqlite3")
    try:
        note = root / "note.md"
        note.write_bytes(b"base")
        base = sha256_hex(b"base")
        (root / "profile.md").write_text("profile", encoding="utf-8")
        (root / "escape.md").symlink_to(outside)

        # Explicit approval is required (no truthy coercion).
        for approval in (False, 1, "yes", None):
            with pytest.raises(PermissionError):
                store.delete_note("note.md", approved_delete=approval)
            with pytest.raises(PermissionError):
                store.rename_note("note.md", "moved.md", expected_digest=base, approved_write=approval)
        # Profile, traversal, non-Markdown, symlinks are rejected without touching the target.
        for bad in ("profile.md", "PROFILE.MD", "../outside.md", "note.txt", "escape.md"):
            with pytest.raises(ValueError):
                store.delete_note(bad, approved_delete=True)
        with pytest.raises(ValueError):
            store.rename_note("escape.md", "moved.md", expected_digest=sha256_hex(b"outside"), approved_write=True)
        with pytest.raises(ValueError):
            store.rename_note("note.md", "profile.md", expected_digest=base, approved_write=True)
        assert outside.read_text(encoding="utf-8") == "outside" and (root / "escape.md").is_symlink()

        # Stale digest is a CAS conflict.
        with pytest.raises(DigestMismatchError):
            store.delete_note("note.md", approved_delete=True, expected_digest="0" * 64)
        with pytest.raises(DigestMismatchError):
            store.rename_note("note.md", "moved.md", expected_digest="0" * 64, approved_write=True)
        assert note.read_bytes() == b"base" and not (root / "moved.md").exists()

        # An entry replaced after the locked digest read is never unlinked.
        original_read = vault_module._read_unchanged

        def replace_after_read(fd, fingerprint):
            data = original_read(fd, fingerprint)
            replacement = root / "swap.tmp"
            replacement.write_bytes(b"concurrent replacement")
            replacement.replace(note)
            return data

        monkeypatch.setattr(vault_module, "_read_unchanged", replace_after_read)
        with pytest.raises(DigestMismatchError):
            store.delete_note("note.md", approved_delete=True, expected_digest=base)
        monkeypatch.setattr(vault_module, "_read_unchanged", original_read)
        assert note.read_bytes() == b"concurrent replacement"

        # Rename rolls back the new publication if the source changes before unlink.
        note.write_bytes(b"base")
        original_publish = vault_module._publish_note

        def publish_then_replace_source(parent_fd, name, data, current):
            ino = original_publish(parent_fd, name, data, current)
            swap = root / "swap2.tmp"
            swap.write_bytes(b"source edited")
            swap.replace(note)
            return ino

        monkeypatch.setattr(vault_module, "_publish_note", publish_then_replace_source)
        with pytest.raises(DigestMismatchError):
            store.rename_note("note.md", "moved.md", expected_digest=base, approved_write=True, content="new")
        monkeypatch.setattr(vault_module, "_publish_note", original_publish)
        assert note.read_bytes() == b"source edited" and not (root / "moved.md").exists()

        # Rename onto an existing note is refused; successful rename moves content atomically.
        note.write_bytes(b"base")
        (root / "taken.md").write_bytes(b"taken")
        with pytest.raises(DigestMismatchError):
            store.rename_note("note.md", "taken.md", expected_digest=base, approved_write=True)
        assert (root / "taken.md").read_bytes() == b"taken" and note.read_bytes() == b"base"
        receipt = store.rename_note("note.md", "sub/renamed.md", expected_digest=base, approved_write=True, content="v2")
        assert receipt.digest == sha256_hex(b"v2") and receipt.mode == "create_exclusive"
        assert not note.exists() and (root / "sub" / "renamed.md").read_bytes() == b"v2"

        # Concurrent delete vs CAS write on the same base digest: exactly one commits.
        race = root / "race.md"
        for _ in range(5):
            race.write_bytes(b"base")
            ready = Barrier(2, timeout=5)

            def do_delete():
                ready.wait()
                try:
                    store.delete_note("race.md", approved_delete=True, expected_digest=base)
                except (DigestMismatchError, FileNotFoundError):
                    return None
                return "delete"

            def do_write():
                ready.wait()
                try:
                    store.write_note("race.md", "written", approved_write=True, expected_digest=base)
                except DigestMismatchError:
                    return None
                return "write"

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = [f.result() for f in (pool.submit(do_delete), pool.submit(do_write))]
            winners = [o for o in outcomes if o]
            assert len(winners) == 1, outcomes
            if winners == ["delete"]:
                assert not race.exists()
            else:
                assert race.read_bytes() == b"written"

        # Concurrent renames of one source to two targets: exactly one wins, no duplicates.
        src = root / "src.md"
        src.write_bytes(b"base")
        ready2 = Barrier(2, timeout=5)

        def do_rename(target):
            ready2.wait()
            try:
                store.rename_note("src.md", target, expected_digest=base, approved_write=True)
            except (DigestMismatchError, FileNotFoundError):
                return None
            return target

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(do_rename, ("dst-a.md", "dst-b.md")))
        assert len([r for r in results if r]) == 1
        assert not src.exists()
        assert [p.name for p in (root / "dst-a.md", root / "dst-b.md") if p.exists()] == [next(r for r in results if r)]
        assert not list(root.glob(".note-*.tmp"))
    finally:
        store.close()


def test_knowledge_model_gate_manual_same_origin_per_id_exclusions_and_asset_disposition(tmp_path: Path) -> None:
    real_tmp = tmp_path.resolve()
    for name in ("docs", "state", "cache", "vault"):
        (real_tmp / name).mkdir()
    vault_dir = real_tmp / "vault" / "Vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "perron.md").write_text("# Perron\nEigenvalues positive.", encoding="utf-8")
    (vault_dir / "Assets").mkdir()
    (vault_dir / "Assets" / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (vault_dir / "Assets" / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\nok")
    facts = [
        {"fact": "Studied Perron", "uuid": "f-1"},
        {"fact": "Studied spectra", "uuid": "f-2"},
    ]

    def graphiti_transport(_endpoint, tool, _arguments, *, timeout_s):
        assert tool == "search_memory_facts" and timeout_s > 0
        return {"facts": facts}

    services = KnowledgeServices.build(
        KnowledgeSettings(vault_dir=vault_dir.parent, graphiti_url="http://127.0.0.1:8080/mcp"),
        state_dir=real_tmp / "state", cache_dir=real_tmp / "cache", graphiti_transport=graphiti_transport,
    )
    gate = {"enabled": False}
    bundle = KnowledgeBundle(
        services,
        knowledge_mcp_enabled=lambda: gate["enabled"],
        state_file=real_tmp / "state" / "kb-state.json",
    )
    config = WorkspaceConfig(
        docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache", require_password=False,
    )

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base):
            # Model-facing note read/write and query are gated regardless of id vs target.
            for path in ("/api/kb/note?id=perron.md", "/api/kb/note?target=perron.md"):
                resp = await http.fetch(base + path, headers=_FETCH, raise_error=False)
                assert resp.code == 403 and json.loads(resp.body)["error"] == "knowledge_mcp_disabled", path
            q_resp = await http.fetch(
                base + "/api/kb/query", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"query": "Perron"}), raise_error=False,
            )
            assert q_resp.code == 403 and json.loads(q_resp.body)["error"] == "knowledge_mcp_disabled"
            w_resp = await http.fetch(
                base + "/api/kb/note", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"rel_path": "x.md", "content": "x", "approved_write": True, "if_absent": True}),
                raise_error=False,
            )
            assert w_resp.code == 403 and not (vault_dir / "x.md").exists()

            # Manual routes require a same-origin browser fetch (missing or "none" rejected).
            for headers in ({}, {"Sec-Fetch-Site": "none"}):
                for path in ("/api/kb/manual/note?id=perron.md", "/api/kb/manual/memory"):
                    resp = await http.fetch(base + path, headers=headers, raise_error=False)
                    assert resp.code == 403, (path, headers)
            ctx_none = await http.fetch(
                base + "/api/kb/manual/context", method="POST",
                headers={"Sec-Fetch-Site": "none", "Content-Type": "application/json"},
                body=json.dumps({"doc_type": "memory", "source_id": "f-1", "excluded": True}),
                raise_error=False,
            )
            assert ctx_none.code == 403 and "f-1" not in services.rag_source_exclusions("memory")
            manual_ok = await http.fetch(base + "/api/kb/manual/note?id=perron.md", headers=_FETCH)
            assert manual_ok.code == 200

            # Explicit approved_write=False / approved_delete=False are still rejected with 403,
            # while omitted approval flags default to True for user-originated UI routes (legacy kb-browser.js).
            spec_digest = json.loads(manual_ok.body)["digest"]
            denied_upd = await http.fetch(
                base + "/api/kb/note/update", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"old_rel_path": "perron.md", "content": "y", "approved_write": False,
                                 "expected_digest": spec_digest}),
                raise_error=False,
            )
            assert denied_upd.code == 403
            denied = await http.fetch(
                base + "/api/kb/note/delete", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"rel_path": "perron.md", "approved_delete": False}), raise_error=False,
            )
            assert denied.code == 403 and (vault_dir / "perron.md").exists()
            stale_delete = await http.fetch(
                base + "/api/kb/note/delete", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"rel_path": "perron.md", "approved_delete": True, "expected_digest": "0" * 64}),
                raise_error=False,
            )
            assert stale_delete.code == 409 and (vault_dir / "perron.md").exists()

            # Per-ID memory/Graphiti exclusion: excluding f-1 must NOT disable all Graphiti facts.
            gate["enabled"] = True
            mem_post = await http.fetch(
                base + "/api/kb/manual/memory", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"content": "Perron insight", "source_id": "turn-9"}),
            )
            mem_id = json.loads(mem_post.body)["event"]["id"]
            excl = await http.fetch(
                base + "/api/kb/manual/context", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"doc_type": "memory", "source_id": "f-1", "excluded": True}),
            )
            assert excl.code == 200
            model_mem = json.loads((await http.fetch(base + "/api/kb/memory?q=Perron", headers=_FETCH)).body)
            assert model_mem["graphiti_queried"] is True
            assert [f["uuid"] for f in model_mem["graphiti_facts"]] == ["f-2"]
            assert [m["id"] for m in model_mem["timeline"]] == [mem_id]
            narrowed = json.loads((await http.fetch(
                base + f"/api/kb/memory?q=Perron&exclude_ids=f-2,{mem_id}", headers=_FETCH,
            )).body)
            assert narrowed["graphiti_facts"] == [] and narrowed["timeline"] == []
            manual_mem = json.loads((await http.fetch(base + "/api/kb/manual/memory?q=Perron", headers=_FETCH)).body)
            assert {f["uuid"] for f in manual_mem["graphiti_facts"]} == {"f-1", "f-2"}

            rag = json.loads((await http.fetch(
                base + "/api/kb/rag", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"query": "Perron", "top_k": 10}),
            )).body)
            assert [h["id"] for h in rag["hits"] if h["doc_type"] == "graphiti_fact"] == ["f-2"]
            assert mem_id in {h["id"] for h in rag["hits"]}
            rag_req_excl = json.loads((await http.fetch(
                base + "/api/kb/rag", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"query": "Perron", "top_k": 10, "exclude_ids": ["f-2", mem_id, "perron.md"]}),
            )).body)
            assert not {h["id"] for h in rag_req_excl["hits"]} & {"f-2", mem_id, "perron.md"}

            # Gate enabled: model note read works again.
            note_ok = await http.fetch(base + "/api/kb/note?id=perron.md", headers=_FETCH)
            assert note_ok.code == 200

            # Non-image assets and notes are rejected; allowlisted images serve inline with sandbox CSP + nosniff.
            html = await http.fetch(base + "/api/kb/asset/page.html", headers=_FETCH, raise_error=False)
            assert html.code == 400
            note_leak = await http.fetch(base + "/api/kb/asset/perron.md", headers=_FETCH, raise_error=False)
            assert note_leak.code == 400
            png = await http.fetch(base + "/api/kb/asset/diagram.png", headers=_FETCH)
            assert png.code == 200 and png.body == b"\x89PNG\r\n\x1a\nok"
            assert png.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
            assert png.headers["X-Content-Type-Options"] == "nosniff"
            assert "Content-Disposition" not in png.headers

    asyncio.run(exercise())


def test_s02_saved_vault_asset_serves_and_notes_never_leak_when_mcp_disabled(tmp_path: Path) -> None:
    """S-02: save_vault_asset() images serve 200 via /api/kb/asset/<name> while notes are blocked even when MCP is off."""

    real_tmp = tmp_path.resolve()
    for name in ("docs", "state", "cache"):
        (real_tmp / name).mkdir()
    vault_root = real_tmp / "kb-vault"
    (vault_root / "Vault" / "Cat").mkdir(parents=True)
    (vault_root / "Vault" / "Cat" / "Secret.md").write_text("# Secret\nPrivate note body.", encoding="utf-8")

    services = KnowledgeServices.build(
        KnowledgeSettings(vault_dir=vault_root), state_dir=real_tmp / "state", cache_dir=real_tmp / "cache",
    )
    img_bytes = b"\x89PNG\r\n\x1a\nfake-image"
    saved = services.save_vault_asset("fig-1.png", img_bytes)
    assert saved == vault_root / "Vault" / "Assets" / "fig-1.png"

    bundle = KnowledgeBundle(
        services,
        knowledge_mcp_enabled=False,
        state_file=real_tmp / "state" / "knowledge-bundle-state.json",
    )
    config = WorkspaceConfig(
        docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache", require_password=False,
    )

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base):
            # Saved Vault/Assets image serves 200.
            ok = await http.fetch(base + "/api/kb/asset/fig-1.png", headers=_FETCH)
            assert ok.code == 200 and ok.body == img_bytes and ok.headers["Content-Type"] == "image/png"
            # Missing image returns 404.
            missing = await http.fetch(base + "/api/kb/asset/missing.png", headers=_FETCH, raise_error=False)
            assert missing.code == 404
            # Arbitrary vault notes, traversal, and non-image extensions are blocked even with MCP disabled.
            for bad in ("Cat/Secret.md", "Assets/fig-1.png", "../Vault/Cat/Secret.md", "Secret.md", "script.svg"):
                resp = await http.fetch(base + f"/api/kb/asset/{bad}", headers=_FETCH, raise_error=False)
                assert resp.code == 400, (bad, resp.code)

    asyncio.run(exercise())


def test_s31_case_only_rename_does_not_deadlock_or_unlink_on_apfs(tmp_path: Path) -> None:
    """S-31: renaming Cat/note.md -> Cat/Note.md completes without flock self-deadlock and preserves content."""
    from concurrent.futures import ThreadPoolExecutor
    import os

    from mpcore.fs import sha256_hex

    root = tmp_path.resolve() / "vault"
    cat = root / "Cat"
    cat.mkdir(parents=True)
    note = cat / "note.md"
    note.write_text("# Old title\nbody", encoding="utf-8")
    digest = sha256_hex(b"# Old title\nbody")

    vault = KnowledgeVault(root, tmp_path / "kb.sqlite3")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                vault.rename_note,
                "Cat/note.md",
                "Cat/Note.md",
                expected_digest=digest,
                approved_write=True,
                content="# New title\nupdated",
            )
            receipt = fut.result(timeout=5.0)
        assert receipt.digest == sha256_hex(b"# New title\nupdated")
        entries = os.listdir(cat)
        assert "Note.md" in entries
        assert (cat / "Note.md").read_text(encoding="utf-8") == "# New title\nupdated"
    finally:
        vault.close()


def test_s32_manual_exclusions_persisted_in_sqlite_visible_to_fresh_knowledge_services(tmp_path: Path) -> None:
    """S-32: exclusions written via /api/kb/manual/context persist in knowledge-rag.sqlite3 and hide hits in fresh KnowledgeServices."""

    real_tmp = tmp_path.resolve()
    for name in ("docs", "state", "cache"):
        (real_tmp / name).mkdir()
    vault_root = real_tmp / "kb-vault"
    (vault_root / "Vault" / "Math").mkdir(parents=True)
    (vault_root / "Vault" / "Math" / "Eigen.md").write_text("# Eigen\nSpectral radius theorem.", encoding="utf-8")
    (vault_root / "Vault" / "Math" / "Keep.md").write_text("# Keep\nSpectral decomposition theorem.", encoding="utf-8")
    mem_dir = vault_root / ".kb-sync" / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "events-2026-12.jsonl").write_text(
        json.dumps({"id": "mem-1", "kind": "insight", "title": "Spectral memory",
                    "content": "Spectral insight stored in memory.", "quarantined": False}) + "\n",
        encoding="utf-8",
    )

    settings = KnowledgeSettings(vault_dir=vault_root)
    services = KnowledgeServices.build(settings, state_dir=real_tmp / "state", cache_dir=real_tmp / "cache")
    bundle = KnowledgeBundle(
        services, knowledge_mcp_enabled=True,
        state_file=real_tmp / "state" / "knowledge-bundle-state.json",
    )
    config = WorkspaceConfig(
        docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache", require_password=False,
    )

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base):
            r1 = await http.fetch(
                base + "/api/kb/manual/context", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"doc_type": "note", "source_id": "Math/Eigen.md", "excluded": True}),
            )
            r2 = await http.fetch(
                base + "/api/kb/manual/context", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"doc_type": "memory", "source_id": "mem-1", "excluded": True}),
            )
            assert r1.code == 200 and r2.code == 200

            # A fresh KnowledgeServices instance (as opened by ExplainTools.from_config) must honor both exclusions.
            fresh = KnowledgeServices.build(settings, state_dir=real_tmp / "state", cache_dir=real_tmp / "cache")
            try:
                hits = fresh.rag_search("Spectral", top_k=10, include_profile=False)["hits"]
                ids = {h["source_id"] for h in hits}
                assert "Math/Eigen.md" not in ids
                assert "mem-1" not in ids
                assert "Math/Keep.md" in ids
            finally:
                fresh.close()

    asyncio.run(exercise())


def test_s41_knowledge_routes_accept_optional_trailing_slash(tmp_path: Path) -> None:
    """S-41: every non-wildcard /api/kb/* route accepts an optional trailing slash."""
    real_tmp = tmp_path.resolve()
    for name in ("docs", "state", "cache", "vault"):
        (real_tmp / name).mkdir()
    vault_dir = real_tmp / "vault" / "Vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "note.md").write_text("# Note\nBody.", encoding="utf-8")
    (vault_dir / "Assets").mkdir()
    (vault_dir / "Assets" / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    services = KnowledgeServices.build(KnowledgeSettings(vault_dir=vault_dir.parent),
                                       state_dir=real_tmp / "state", cache_dir=real_tmp / "cache")
    vault = services.vault
    bundle = KnowledgeBundle(services, knowledge_mcp_enabled=True, state_file=real_tmp / "state" / "kb-state.json")
    config = WorkspaceConfig(
        docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache", require_password=False,
    )

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base):
            for method, path, body in (
                ("GET", "/api/kb/notes/", None),
                ("GET", "/api/kb/note/?id=note.md", None),
                ("GET", "/api/kb/manual/note/?id=note.md", None),
                ("GET", "/api/kb/profile/", None),
                ("GET", "/api/kb/graph/", None),
                ("GET", "/api/kb/memory/", None),
                ("GET", "/api/kb/manual/memory/", None),
                ("GET", "/api/kb/asset/?rel=pic.png", None),
                ("POST", "/api/kb/sync/", {}),
                ("POST", "/api/kb/query/", {"query": "Body"}),
                ("POST", "/api/kb/rag/", {"query": "Body"}),
                ("POST", "/api/kb/manual/context/", {"doc_type": "note", "source_id": "note.md", "excluded": False}),
                ("POST", "/api/kb/profile/remove/", {"action": "add", "kind": "style_preference", "item": "concise"}),
            ):
                if method == "GET":
                    resp = await http.fetch(base + path, headers=_FETCH, raise_error=False)
                else:
                    resp = await http.fetch(
                        base + path, method="POST", headers=_JSON_HEADERS,
                        body=json.dumps(body), raise_error=False,
                    )
                assert resp.code != 404, (method, path, resp.code)

    asyncio.run(exercise())
