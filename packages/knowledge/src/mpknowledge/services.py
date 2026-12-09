"""Knowledge services built from settings: vault, hybrid RAG, memory log, profile and Graphiti."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import json
import os
from pathlib import Path
import threading
from typing import Any
from urllib.parse import urlsplit

from mpcore.credentials import CredentialBroker
from mpcore.http_guard import EgressPolicy
from mpknowledge.graphiti import GraphitiAdapter
from mpknowledge.memory import MemoryLog
from mpknowledge.notes import extract_wikilinks, note_meta
from mpknowledge.profile import LearnerProfile, ProfileReadError
from mpknowledge.rag import KnowledgeIndex, PostJson, RetrievalEndpoints, http_post_json, snapshot_files
from mpknowledge.settings import KnowledgeSettings, resolve_vault_dir
from mpknowledge.vault import KnowledgeVault

_MEMORY_MIN_ANSWER = 40


class KnowledgeServices:
    """Facade over one vault root: notes live in ``Vault/``, memory and profile in ``.kb-sync/``."""

    def __init__(self, settings: KnowledgeSettings, *, vault_dir: Path, vault: KnowledgeVault, index: KnowledgeIndex,
                 memory: MemoryLog, graphiti: GraphitiAdapter | None,
                 explainer_state_file: Path | None = None) -> None:
        self._settings = settings
        self._vault_dir = vault_dir
        self._vault = vault
        self._index = index
        self._memory = memory
        self._profile = LearnerProfile(vault_dir, memory)
        self._graphiti = graphiti
        self._explainer_state_file = explainer_state_file
        self._sync_lock = threading.Lock()

    @classmethod
    def build(cls, settings: KnowledgeSettings, *, state_dir: Path, cache_dir: Path,
              broker: CredentialBroker | None = None, post_json: PostJson = http_post_json,
              graphiti_transport: Callable[..., Any] | None = None) -> KnowledgeServices:
        """Open the configured vault (creating the default layout under state) and its derived indexes."""
        del cache_dir, broker  # Endpoints carry no credentials; derived state lives under state_dir.
        vault_dir = resolve_vault_dir(settings, state_dir)
        notes_root = vault_dir / "Vault"
        notes_root.mkdir(parents=True, exist_ok=True)
        vault = KnowledgeVault(notes_root.resolve(), state_dir / "knowledge.sqlite3")
        endpoints = RetrievalEndpoints(
            embed_url=settings.embed_url, embed_backend=settings.embed_backend,
            fallback_embed_url=settings.fallback_embed_url, fallback_embed_model=settings.fallback_embed_model,
            rerank_url=settings.rerank_url, embed_timeout_s=settings.embed_timeout_s,
            rerank_timeout_s=settings.rerank_timeout_s,
        )
        try:
            index = KnowledgeIndex(state_dir / "knowledge-rag.sqlite3", endpoints, post_json=post_json)
        except BaseException:
            vault.close()
            raise
        graphiti = None
        if settings.graphiti_url:
            if graphiti_transport is None:
                from mpknowledge.graphiti_mcp import call_graphiti_tool

                graphiti_transport = call_graphiti_tool
            host = urlsplit(settings.graphiti_url).hostname or ""
            graphiti = GraphitiAdapter(
                settings.graphiti_url, transport=graphiti_transport,
                policy=EgressPolicy(allow_private=True, allowed_hosts=frozenset({host})),
                timeout_s=settings.graphiti_timeout_s, group_id=settings.graphiti_group_id,
            )
        return cls(settings, vault_dir=vault_dir, vault=vault, index=index, memory=MemoryLog(vault_dir),
                   graphiti=graphiti, explainer_state_file=state_dir / "explainer-state.json")

    @property
    def vault(self) -> KnowledgeVault:
        """Return the notes vault (root ``<vault_dir>/Vault``)."""
        return self._vault

    @property
    def memory(self) -> MemoryLog:
        """Return the memory event log."""
        return self._memory

    @property
    def profile(self) -> LearnerProfile:
        """Return the learner profile document of this vault."""
        return self._profile

    @property
    def graphiti(self) -> GraphitiAdapter | None:
        """Return the Graphiti adapter, or None when no endpoint is configured."""
        return self._graphiti

    def config_snapshot(self) -> dict[str, Any]:
        """Return the effective vault location and service endpoints (no secrets)."""
        return {
            "vault_dir": str(self._vault_dir),
            "embed_url": self._settings.embed_url,
            "rerank_url": self._settings.rerank_url,
            "embed_backend": self._settings.embed_backend,
            "graphiti_url": self._settings.graphiti_url,
        }

    def refresh(self) -> dict[str, int]:
        """Re-index vault notes and memory events into the hybrid index."""
        with self._sync_lock:
            self._vault.sync_from_vault()
            notes = [(note.id, note.content) for note in self._vault.list_notes()]
            return self._index.sync(notes, self._memory.events())

    def import_vector_snapshots(self) -> int:
        """Load the vault's legacy vector snapshots so existing chunks need no re-embedding."""
        return sum(self._index.import_vector_snapshot(path) for path in snapshot_files(self._vault_dir))

    def import_embeddings(self, rows: Any) -> int:
        """Insert legacy ``(chunk_hash, embed_tag, dim, vector bytes)`` rows into the vector index."""
        return self._index.import_embeddings(rows)

    def set_rag_source_excluded(self, doc_type: str, source_id: str, excluded: bool) -> dict[str, Any]:
        """Persist or clear one manual note/memory RAG exclusion in SQLite."""
        return self._index.set_source_excluded(doc_type, source_id, excluded)

    def rag_source_exclusions(self, doc_type: str | None = None) -> frozenset[str]:
        """Return persisted excluded source_ids, optionally filtered by ``doc_type``."""
        return frozenset(sid for _dt, sid in self._index.list_source_exclusions(doc_type))

    def is_rag_source_excluded(self, doc_type: str, source_id: str) -> bool:
        """Return True when ``(doc_type, source_id)`` is manually excluded from RAG."""
        return (doc_type, source_id) in self._index.list_source_exclusions(doc_type)

    def rename_rag_source_exclusion(self, old_rel: str, new_rel: str) -> bool:
        """Move a persisted note exclusion when a note is renamed."""
        return self._index.rename_source_exclusion("note", old_rel, new_rel)

    def import_rag_source_exclusions(self, rows: Any) -> int:
        """Insert legacy ``(doc_type, source_id)`` exclusions into SQLite."""
        return self._index.import_source_exclusions(rows)

    def excluded_explain_turns(self) -> frozenset[str] | None:
        """Return all explain turn IDs currently excluded from model context, or None if state is unreadable."""
        path = self._explainer_state_file
        if path is None or not path.exists():
            return frozenset()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        by_eid = raw.get("excluded_turns")
        if by_eid is None:
            return frozenset()
        if not isinstance(by_eid, dict):
            return None
        turns: set[str] = set()
        for items in by_eid.values():
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.strip():
                        turns.add(item.strip().removesuffix(":user").removesuffix(":assistant"))
        return frozenset(turns)

    def graphiti_recall_allowed(self) -> bool:
        """Allow automatic Graphiti recall only when the exclusion state is readable and empty."""
        turns = self.excluded_explain_turns()
        return turns is not None and not turns

    def get_model_profile(self) -> dict[str, Any]:
        """Return the learner profile filtered for model-facing consumers (omitting excluded-turn entries)."""
        return self._profile.get_model_profile(excluded_turns=self.excluded_explain_turns())

    def _excluded_memory_ids(self, turns: frozenset[str] | None) -> set[str]:
        if turns is not None and not turns:
            return set()
        hidden: set[str] = set()
        for ev in self._memory.events():
            origin = str(ev.get("source_event_id") or "").strip()
            if not origin:
                continue
            if turns is None or origin.removesuffix(":user").removesuffix(":assistant") in turns:
                ev_id = str(ev.get("id") or "")
                if ev_id:
                    hidden.add(ev_id)
        return hidden

    def rag_search(self, query: str, *, top_k: int = 8, exclude_ids: Iterable[str] = (),
                   include_profile: bool = True, doc_types: tuple[str, ...] = ("note", "memory"),
                   use_rerank: bool = True) -> dict[str, Any]:
        """Hybrid search plus optional Graphiti facts and the compact profile (legacy result shape)."""
        self.refresh()
        turns = self.excluded_explain_turns()
        hidden_memories = self._excluded_memory_ids(turns)
        persisted = self._index.list_source_exclusions()
        excluded = {(t, sid) for sid in exclude_ids for t in doc_types}
        excluded.update(pair for pair in persisted if pair[0] in doc_types)
        excluded.update(("memory", mid) for mid in hidden_memories)
        excluded_memory_ids = {sid for dt, sid in excluded if dt == "memory"}
        hits = self._index.search(query, top_k=top_k, doc_types=doc_types, exclude=frozenset(excluded),
                                  use_rerank=use_rerank)
        out: dict[str, Any] = {"hits": hits}
        errors = dict(self._index.last_error)
        if self._graphiti is not None and "memory" in doc_types and query.strip() and (turns is not None and not turns):
            result = self._graphiti.query("facts", query.strip(), limit=min(top_k, 4))
            seen = {str(h.get("text") or "").strip() for h in hits}
            for fact in result.items:
                fact_uuid = str(fact.get("uuid") or "")
                if fact_uuid and fact_uuid in excluded_memory_ids:
                    continue
                text = str(fact.get("fact") or fact.get("summary") or "").strip()
                if text and text not in seen:
                    seen.add(text)
                    hits.append({"chunk_id": f"graphiti:{fact_uuid}", "doc_type": "graphiti_fact",
                                 "source_id": fact_uuid, "title": str(fact.get("name") or "Graphiti fact"),
                                 "category": "Graphiti", "text": text, "score": 0.85})
            if result.degraded:
                errors["graphiti"] = str(result.error or "degraded")
        if errors:
            out["errors"] = errors
        if include_profile:
            try:
                out["profile"] = self._profile.compact(excluded_turns=turns)
            except ProfileReadError as exc:
                out["profile"] = None
                out["profile_error"] = str(exc)
        return out

    def list_notes(self, category: str = "", query: str = "") -> list[dict[str, Any]]:
        """List notes with title, category, domain, tags, mastery and Lean status (legacy shape)."""
        self._vault.sync_from_vault()
        ql, cl = query.strip().lower(), category.strip().lower()
        out = []
        for note in self._vault.list_notes():
            meta = note_meta(note.id, note.content)
            if cl and cl not in meta["category"].lower():
                continue
            if ql and ql not in meta["title"].lower() and ql not in note.id.lower() \
                    and not any(ql in t.lower() for t in meta["tags"]):
                continue
            path = self._vault_dir / "Vault" / note.id
            try:
                updated = path.stat().st_mtime
            except OSError:
                updated = 0.0
            out.append({"rel_path": note.id, "title": meta["title"], "category": meta["category"],
                        "domain": meta["domain"], "tags": meta["tags"],
                        "mastery": meta["frontmatter"].get("mastery", ""),
                        "lean_verified": bool(meta["frontmatter"].get("lean_verified")), "updated_at": updated})
        out.sort(key=lambda n: n["updated_at"], reverse=True)
        return out

    def suggest_cross_links(self, text: str, exclude_rel: str = "", limit: int = 8) -> list[dict[str, Any]]:
        """Suggest existing notes related to a text that it does not already link to."""
        result = self.rag_search(text[:2000], top_k=24, doc_types=("note",), include_profile=False)
        seen = {exclude_rel} if exclude_rel else set()
        out = []
        for hit in result["hits"]:
            rel = hit["source_id"]
            if rel in seen or hit["doc_type"] != "note":
                continue
            seen.add(rel)
            stem = rel[:-3] if rel.lower().endswith(".md") else rel
            out.append({"rel_path": rel, "title": hit["title"], "category": hit["category"], "score": hit["score"],
                        "wikilink": f"[[{stem}|{hit['title']}]]", "snippet": hit["text"][:180]})
            if len(out) >= limit:
                break
        return out

    def get_note(self, target: str, include_related: bool = True) -> dict[str, Any] | None:
        """Resolve a note by path, path without ``.md``, title or file name and return it with links."""
        self._vault.sync_from_vault()
        wanted = (target or "").strip().lstrip("/")
        if not wanted:
            return None
        notes = self._vault.list_notes()
        metas = {note.id: note_meta(note.id, note.content) for note in notes}
        by_id = {note.id: note for note in notes}
        rel = next((n for n in (wanted, wanted + ".md") if n in by_id), None)
        if rel is None:
            rel = next((nid for nid, m in metas.items() if m["title"].lower() == wanted.lower()), None)
        if rel is None:
            base = os.path.basename(wanted).lower().removesuffix(".md")
            rel = next((nid for nid in by_id if os.path.basename(nid).lower().removesuffix(".md") == base), None)
        if rel is None:
            return None

        def resolve(raw: str) -> str:
            for candidate in (raw, raw + ".md"):
                if candidate in by_id:
                    return candidate
            return next((nid for nid, m in metas.items() if m["title"].lower() == raw.lower()
                         or os.path.basename(nid).lower().removesuffix(".md") == raw.lower()), "")

        links, _embeds = extract_wikilinks(by_id[rel].content)
        outlinks = [{"raw": raw, "resolved": resolve(raw), "alias": alias} for raw, alias in links]
        backlinks = []
        for nid, note in by_id.items():
            if nid == rel:
                continue
            for raw, alias in extract_wikilinks(note.content)[0]:
                if resolve(raw) == rel:
                    backlinks.append({"src_rel": nid, "title": metas[nid]["title"], "category": metas[nid]["category"],
                                      "alias": alias})
                    break
        linked = {x["resolved"] for x in outlinks if x["resolved"]}
        related = ([x for x in self.suggest_cross_links(by_id[rel].content, exclude_rel=rel, limit=6)
                    if x["rel_path"] not in linked] if include_related else [])
        meta = metas[rel]
        return {"rel_path": rel, "title": meta["title"], "category": meta["category"], "domain": meta["domain"],
                "tags": meta["tags"], "frontmatter": meta["frontmatter"], "content": by_id[rel].content,
                "outlinks": outlinks, "backlinks": backlinks, "related_suggestions": related}

    def record_note_approved(self, rel_path: str, content: str, *, mastery_concept: str = "",
                             mastery_level: str = "", domain: str = "") -> None:
        """Record the approval memory event and send the note as a Graphiti episode (legacy approve tail)."""
        meta = note_meta(rel_path, content)
        concept = mastery_concept or meta["title"]
        stem = rel_path[:-3] if rel_path.lower().endswith(".md") else rel_path
        self._profile.record_event(
            kind="note_approved", title=concept, domain=domain or meta["domain"],
            content=f"Approved vault note [[{stem}|{concept}]]", source_id=rel_path,
            mastery_concept=mastery_concept if mastery_level else "", mastery_level=mastery_level if mastery_concept else "",
        )
        if self._graphiti is not None:
            self._graphiti.add_episode(f"vault:{rel_path}", content,
                                       source_description=f"Vault note {rel_path} ({domain or meta['domain']})")
        self.refresh()

    def get_graph(
        self, *, include_epistemic: bool = True, graphiti_query: str = "",
        excluded_notes: frozenset[str] = frozenset(),
        memory_port: Any | None = None,
    ) -> dict[str, Any]:
        """Legacy knowledge graph: note wikilinks + epistemic concepts/threads + Graphiti entities & edges."""
        g_query = (graphiti_query or "").strip()
        profile_error = ""
        graphiti_errors: list[str] = []
        self._vault.sync_from_vault()
        notes_list = self._vault.list_notes()
        metas = {n.id: note_meta(n.id, n.content) for n in notes_list}
        note_by_name: dict[str, str] = {}
        for n in notes_list:
            m = metas[n.id]
            note_by_name[n.id.lower()] = n.id
            note_by_name[n.id.removesuffix(".md").lower()] = n.id
            note_by_name[os.path.basename(n.id).removesuffix(".md").lower()] = n.id
            note_by_name[m["title"].lower()] = n.id

        def _resolve_note(raw: str) -> str:
            low = raw.strip().lower()
            return note_by_name.get(low, note_by_name.get(low.removesuffix(".md"), ""))

        deg: dict[str, int] = {}
        edges: list[dict[str, Any]] = []
        seen_e: set[tuple[str, str]] = set()
        for n in notes_list:
            links, _embeds = extract_wikilinks(n.content)
            for raw, _alias in links:
                dst = _resolve_note(raw)
                if not dst or dst == n.id or (n.id, dst) in seen_e:
                    continue
                seen_e.add((n.id, dst))
                edges.append({"source": n.id, "target": dst, "rel_type": "wikilink", "kind": "wikilink"})
                deg[n.id] = deg.get(n.id, 0) + 1
                deg[dst] = deg.get(dst, 0) + 1

        nodes: list[dict[str, Any]] = [
            {
                "id": n.id,
                "title": metas[n.id]["title"],
                "label": metas[n.id]["title"],
                "category": metas[n.id]["category"],
                "domain": metas[n.id]["domain"],
                "node_type": "note",
                "kind": "note",
                "degree": deg.get(n.id, 0),
                "excluded": n.id in excluded_notes,
            }
            for n in notes_list
        ]
        node_ids = {n["id"] for n in nodes}

        def _resolve_ep(name: str, default_prefix: str = "concept:") -> str:
            low = name.strip().lower()
            if low in note_by_name:
                return note_by_name[low]
            return f"{default_prefix}{name.strip()}"

        def _ensure_node(nid: str, title: str, node_type: str, category: str, domain: str, summary: str = "") -> None:
            if nid not in node_ids:
                node_ids.add(nid)
                nodes.append({
                    "id": nid, "title": title, "label": title, "category": category, "domain": domain,
                    "node_type": node_type, "kind": node_type, "summary": summary, "degree": deg.get(nid, 0),
                })

        port = memory_port if memory_port is not None else self._graphiti
        graphiti_facts: list[dict[str, Any]] = []
        if include_epistemic:
            try:
                prof = self._profile.get()
            except ProfileReadError as exc:
                profile_error = str(exc)
                prof = {}
            for cname, m in (prof.get("mental_models") or {}).items():
                if not isinstance(m, dict):
                    continue
                nid = _resolve_ep(cname)
                _ensure_node(nid, cname, "concept", "Mental model", str(m.get("domain") or ""), str(m.get("summary") or ""))
                for lt in m.get("links_to") or []:
                    dst_id = _resolve_ep(str(lt))
                    if dst_id == nid:
                        continue
                    _ensure_node(dst_id, str(lt), "concept", "Mental model", str(m.get("domain") or ""))
                    if (nid, dst_id) not in seen_e:
                        seen_e.add((nid, dst_id))
                        edges.append({"source": nid, "target": dst_id, "rel_type": "connects", "kind": "connects"})
                        deg[nid] = deg.get(nid, 0) + 1
                        deg[dst_id] = deg.get(dst_id, 0) + 1
            for el in prof.get("epistemic_links") or []:
                if not isinstance(el, dict):
                    continue
                s_name, d_name = str(el.get("src") or "").strip(), str(el.get("dst") or "").strip()
                if not s_name or not d_name:
                    continue
                s_id, d_id = _resolve_ep(s_name), _resolve_ep(d_name)
                if s_id == d_id:
                    continue
                _ensure_node(s_id, s_name, "concept", "Mental model", "")
                _ensure_node(d_id, d_name, "concept", "Mental model", "")
                if (s_id, d_id) not in seen_e:
                    seen_e.add((s_id, d_id))
                    rel_t = str(el.get("rel_type") or "connects")
                    edges.append({"source": s_id, "target": d_id, "rel_type": rel_t, "kind": rel_t})
                    deg[s_id] = deg.get(s_id, 0) + 1
                    deg[d_id] = deg.get(d_id, 0) + 1
            for th in prof.get("open_threads") or []:
                if not isinstance(th, dict) or th.get("status") != "open":
                    continue
                tid = f"thread:{th.get('id') or str(th.get('thread') or '')[:20]}"
                _ensure_node(tid, str(th.get("thread") or "")[:36], "thread", "Open thread",
                             str(th.get("domain") or ""), str(th.get("thread") or ""))
                for rc in th.get("related_concepts") or []:
                    rc_id = _resolve_ep(str(rc))
                    _ensure_node(rc_id, str(rc), "concept", "Mental model", str(th.get("domain") or ""))
                    if (tid, rc_id) not in seen_e:
                        seen_e.add((tid, rc_id))
                        edges.append({"source": tid, "target": rc_id, "rel_type": "explores", "kind": "explores"})
                        deg[tid] = deg.get(tid, 0) + 1
                        deg[rc_id] = deg.get(rc_id, 0) + 1

            if port is not None and g_query:
                # Wire category string matching kb-graph.js GRAPHITI_ENTITY_CATEGORY
                g_cat = "Graphiti \u5b9e\u4f53"
                n_res = port.query("nodes", g_query, limit=30)
                f_res = port.query("facts", g_query, limit=40)
                if n_res.degraded and n_res.error:
                    graphiti_errors.append(str(n_res.error))
                if f_res.degraded and f_res.error:
                    graphiti_errors.append(str(f_res.error))
                graphiti_facts = list(f_res.items)
                uuid_to_gid: dict[str, str] = {}
                for gn in n_res.items:
                    gu = str(gn.get("uuid") or "").strip()
                    gname = str(gn.get("name") or "").strip()
                    if not gname:
                        continue
                    nid = _resolve_ep(gname, default_prefix="graphiti:")
                    if gu:
                        uuid_to_gid[gu] = nid
                    _ensure_node(nid, gname, "concept", g_cat,
                                 ",".join(str(x) for x in (gn.get("labels") or [])[:2]),
                                 str(gn.get("summary") or ""))
                for gf in f_res.items:
                    su = str(gf.get("source_node_uuid") or "").strip()
                    tu = str(gf.get("target_node_uuid") or "").strip()
                    sname = str(gf.get("source_node_name") or "").strip()
                    tname = str(gf.get("target_node_name") or "").strip()
                    s_id = uuid_to_gid.get(su) or (_resolve_ep(sname, default_prefix="graphiti:") if sname else "")
                    d_id = uuid_to_gid.get(tu) or (_resolve_ep(tname, default_prefix="graphiti:") if tname else "")
                    if not s_id or not d_id or s_id == d_id:
                        continue
                    if sname:
                        _ensure_node(s_id, sname, "concept", g_cat, "")
                    if tname:
                        _ensure_node(d_id, tname, "concept", g_cat, "")
                    if s_id in node_ids and d_id in node_ids and (s_id, d_id) not in seen_e:
                        seen_e.add((s_id, d_id))
                        edges.append({
                            "source": s_id, "target": d_id,
                            "rel_type": str(gf.get("name") or "RELATES_TO"),
                            "kind": str(gf.get("name") or "RELATES_TO"),
                            "fact": str(gf.get("fact") or ""),
                        })
                        deg[s_id] = deg.get(s_id, 0) + 1
                        deg[d_id] = deg.get(d_id, 0) + 1
        for node in nodes:
            node["degree"] = deg.get(node["id"], 0)
        out: dict[str, Any] = {
            "nodes": nodes,
            "edges": edges,
            "graphiti_active": port is not None,
            "graphiti_queried": bool(port is not None and include_epistemic and g_query),
            "graphiti_query": g_query,
            "graphiti_facts": graphiti_facts,
        }
        if profile_error:
            out["profile_error"] = profile_error
        if graphiti_errors:
            out["graphiti_error"] = "; ".join(dict.fromkeys(graphiti_errors))
        return out

    def save_vault_asset(self, filename: str, raw: bytes) -> Path:
        """Atomically write an image asset under ``<vault_dir>/Vault/Assets/``."""
        from mpcore.fs import write_file_locked
        import re as _re

        base = os.path.basename(filename)
        if not _re.fullmatch(r"[A-Za-z0-9._-]+\.(png|jpg|jpeg|webp|gif|svg|pdf)", base, _re.I):
            raise ValueError(f"Invalid vault asset filename: {filename!r}")
        assets_dir = self._vault_dir / "Vault" / "Assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        target = assets_dir / base
        write_file_locked(target, raw, mode="atomic", already_locked=True)
        return target

    def record_turn_memory(self, *, eid: str, question: str, answer: str, turn_id: str = "") -> bool:
        """Send a completed explain turn as a Graphiti episode; skipped for short answers or no Graphiti."""
        q, a = question.strip(), answer.strip()
        if self._graphiti is None or not q or len(a) < _MEMORY_MIN_ANSWER:
            return False
        if turn_id:
            turns = self.excluded_explain_turns()
            if turns is None or turn_id.removesuffix(":user").removesuffix(":assistant") in turns:
                return False
        return self._graphiti.add_episode(
            f"explain-{eid}-{turn_id}", f"Question: {q[:1200]}\nExplanation summary: {a[:2000]}",
            source="message", source_description="workspace-native-explainer",
        )

    def close(self) -> None:
        """Close the vault and index databases."""
        try:
            self._index.close()
        finally:
            self._vault.close()
