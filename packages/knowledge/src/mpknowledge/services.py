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
from mpknowledge.graph import GraphLayers, assemble_graph
from mpknowledge.graphiti import GraphitiAdapter
from mpknowledge.memory import MemoryLog
from mpknowledge.notes import note_meta
from mpknowledge.profile import LearnerProfile, ProfileReadError
from mpknowledge.rag import KnowledgeIndex, PostJson, RetrievalEndpoints, http_post_json, snapshot_files
from mpknowledge.settings import KnowledgeSettings, resolve_vault_dir
from mpknowledge.vault import KnowledgeVault, NoteRecord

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

    def list_notes(
        self, category: str = "", query: str = "", *, include_preview: bool = False,
    ) -> list[dict[str, Any]]:
        """List notes with cached metadata, mastery, Lean status, and optional digest/preview."""
        self._vault.sync_from_vault()
        ql, cl = query.strip().lower(), category.strip().lower()
        out = []
        for rec in self._vault.note_snapshot():
            if cl and cl not in rec.category.lower():
                continue
            if ql and ql not in rec.title.lower() and ql not in rec.id.lower() \
                    and not any(ql in t.lower() for t in rec.tags):
                continue
            item: dict[str, Any] = {
                "rel_path": rec.id, "title": rec.title, "category": rec.category,
                "domain": rec.domain, "tags": list(rec.tags),
                "mastery": rec.mastery,
                "lean_verified": rec.lean_verified, "updated_at": rec.updated_at,
            }
            if include_preview:
                item["digest"] = rec.digest
                item["preview"] = rec.preview
            out.append(item)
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
        records = self._vault.note_snapshot()
        by_id: dict[str, NoteRecord] = {rec.id: rec for rec in records}
        rel = next((n for n in (wanted, wanted + ".md") if n in by_id), None)
        if rel is None:
            rel = next((rec.id for rec in records if rec.title.lower() == wanted.lower()), None)
        if rel is None:
            base = os.path.basename(wanted).lower().removesuffix(".md")
            rel = next((nid for nid in by_id if os.path.basename(nid).lower().removesuffix(".md") == base), None)
        if rel is None:
            return None

        def resolve(raw: str) -> str:
            for candidate in (raw, raw + ".md"):
                if candidate in by_id:
                    return candidate
            return next((rec.id for rec in records if rec.title.lower() == raw.lower()
                         or os.path.basename(rec.id).lower().removesuffix(".md") == raw.lower()), "")

        current = by_id[rel]
        outlinks = [{"raw": raw, "resolved": resolve(raw), "alias": alias} for raw, alias in current.wikilinks]
        backlinks = []
        for rec in records:
            if rec.id == rel:
                continue
            for raw, alias in rec.wikilinks:
                if resolve(raw) == rel:
                    backlinks.append({"src_rel": rec.id, "title": rec.title, "category": rec.category,
                                      "alias": alias})
                    break
        linked = {x["resolved"] for x in outlinks if x["resolved"]}
        related = ([x for x in self.suggest_cross_links(current.content, exclude_rel=rel, limit=6)
                    if x["rel_path"] not in linked] if include_related else [])
        return {"rel_path": rel, "title": current.title, "category": current.category, "domain": current.domain,
                "tags": list(current.tags), "frontmatter": dict(current.frontmatter), "content": current.content,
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
        self._vault.sync_from_vault()
        snapshot = self._vault.note_snapshot()
        prof: dict[str, Any] = {}
        profile_error = ""
        if include_epistemic:
            try:
                prof = self._profile.get()
            except ProfileReadError as exc:
                profile_error = str(exc)
        port = memory_port if memory_port is not None else self._graphiti
        layers = GraphLayers(
            include_epistemic=include_epistemic,
            profile=prof,
            profile_error=profile_error,
            graphiti_query=graphiti_query,
            memory_port=port,
            excluded_notes=excluded_notes,
        )
        return assemble_graph(snapshot, layers)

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
