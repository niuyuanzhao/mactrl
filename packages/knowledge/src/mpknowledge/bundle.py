"""Opt-in Tornado workspace bundle exposing vault search, CAS writes, RAG, graph, memory, and assets."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import asdict
import json
import mimetypes
from pathlib import Path
import re
import time
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, ValidationError
from tornado import web

from mpcore.fs import DigestMismatchError, sha256_hex, write_file_locked
from mpcore.scoped_fs import relative_parts
from mpknowledge.graphiti import MemoryPort
from mpknowledge.profile import ProfileReadError
from mpknowledge.services import KnowledgeServices
from mpknowledge.settings import load_knowledge_settings
from mpknowledge.vault import KnowledgeVault
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")
_FACT_ID_KEYS = ("uuid", "id", "source_id", "episode_id", "source_episode", "fact_id")
_INLINE_SAFE_MEDIA_TYPES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
    "image/svg+xml",
    "application/pdf",
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/json",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "video/mp4",
    "video/webm",
})


class _QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    query: str
    exclude_ids: list[str] = []
    limit: StrictInt = 20


class _WriteNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    rel_path: str
    content: str
    approved_write: StrictBool
    expected_digest: str | None = None
    if_absent: StrictBool = False


class _NoteUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    old_rel_path: str | None = None
    rel_path: str | None = None
    new_rel_path: str | None = None
    content: str
    approved_write: StrictBool = True
    expected_digest: str | None = None


class _NoteDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rel_path: str
    approved_delete: StrictBool = True
    expected_digest: str | None = None


class _RagRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    top_k: StrictInt = 8
    domain: str = ""
    include_profile: StrictBool = True
    exclude_ids: list[str] = []


class _ManualContextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: Literal["note", "memory"]
    source_id: str
    excluded: StrictBool


class _MemoryPostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = ""
    kind: str = "insight"
    title: str = ""
    domain: str = ""
    tags: list[str] = []
    source_id: str = ""
    operations: list[dict[str, Any]] | None = None
    eid: str = ""
    event_id: str = ""
    quarantined: StrictBool = False
    mastery_concept: str = ""
    mastery_level: str = ""
    evidence_quote: str = ""


class _ProfileRemoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["remove", "resolve", "add"] = "remove"
    kind: str = ""
    item: str = ""
    mastery_key: str = ""
    mental_model_key: str = ""
    thread_id: str = ""
    resolution: str = ""


def _validate_note_rel_path(rel_path: str) -> str:
    parts = relative_parts(rel_path)
    joined = "/".join(parts)
    if joined.casefold() == "profile.md" or Path(parts[-1]).suffix.lower() != ".md":
        raise ValueError("Expected a relative Markdown note path outside profile.md.")
    return joined


def _memory_is_excluded(mem: dict[str, Any], excluded: frozenset[str]) -> bool:
    if not excluded:
        return False
    mem_id = str(mem.get("id") or "")
    src_id = str(mem.get("source_id") or "")
    return (bool(mem_id) and mem_id in excluded) or (bool(src_id) and src_id in excluded)


def _fact_is_excluded(fact: Any, excluded: frozenset[str]) -> bool:
    if not excluded or not isinstance(fact, dict):
        return False
    for key in _FACT_ID_KEYS:
        value = fact.get(key)
        if isinstance(value, str) and value and value in excluded:
            return True
        if isinstance(value, (list, tuple)) and any(isinstance(v, str) and v in excluded for v in value):
            return True
    episodes = fact.get("episodes")
    if isinstance(episodes, (list, tuple)) and any(isinstance(v, str) and v in excluded for v in episodes):
        return True
    return False


def _filter_facts(items: Any, excluded: frozenset[str]) -> list[dict[str, Any]]:
    return [dict(item) for item in items if isinstance(item, dict) and not _fact_is_excluded(item, excluded)]


def _apply_asset_headers(handler: web.RequestHandler, rel_path: str) -> None:
    media_type = mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
    handler.set_header("Content-Type", media_type)
    handler.set_header("Cache-Control", "private, max-age=86400")
    handler.set_header("Content-Security-Policy", "sandbox; default-src 'none'")
    handler.set_header("X-Content-Type-Options", "nosniff")
    if media_type not in _INLINE_SAFE_MEDIA_TYPES:
        handler.set_header("Content-Disposition", "attachment")


def _profile_unreadable(handler: web.RequestHandler, exc: Exception, status: int) -> None:
    """Legacy answer for an unreadable profile: 503 on reads, 409 on writes; never overwrite it."""
    handler.set_status(status)
    handler.set_header("Cache-Control", "no-store")
    handler.finish({"ok": False, "error": "profile_unreadable", "detail": str(exc), "retry": False})


def _is_same_origin_browser(handler: web.RequestHandler) -> bool:
    values = handler.request.headers.get_list("Sec-Fetch-Site")
    return len(values) == 1 and values[0].strip().lower() == "same-origin"


class KnowledgeBundle:
    """OptionalBundle mounting KnowledgeVault + Graphiti parity routes with model MCP gate and CAS."""

    name = "knowledge"

    def __init__(
        self,
        vault: KnowledgeVault,
        *,
        owns_vault: bool = True,
        memory_port: MemoryPort | None = None,
        knowledge_mcp_enabled: bool | Callable[[], bool] = True,
        state_file: Path | None = None,
        services: KnowledgeServices | None = None,
    ) -> None:
        self._services = services
        self._vault = vault
        self._owns_vault = owns_vault
        self._memory_port = memory_port
        self._knowledge_mcp_gate = knowledge_mcp_enabled
        self._state_file = state_file

        self._excluded_notes: set[str] = set()
        self._excluded_memories: set[str] = set()
        self._memories: list[dict[str, Any]] = []
        self._profile_entries: list[dict[str, Any]] = []
        self._load_state()
        if self._services is not None:
            self._sync_exclusions_with_services()

    @classmethod
    def from_workspace_config(
        cls,
        config: WorkspaceConfig,
        *,
        vault_root: Path | None = None,
        db_path: Path | None = None,
        memory_port: MemoryPort | None = None,
        knowledge_mcp_enabled: bool | Callable[[], bool] = False,
    ) -> KnowledgeBundle:
        """Build the vault, hybrid RAG, memory log and Graphiti adapter from ``bundle_settings.knowledge``.

        ``vault_root`` (tests) bypasses the settings and opens a bare notes directory without RAG services.
        """
        resolved_state = config.state_dir / "knowledge-bundle-state.json"
        if vault_root is not None:
            vault_root.mkdir(parents=True, exist_ok=True)
            resolved_db = db_path if db_path is not None else config.state_dir / "knowledge.sqlite3"
            return cls(KnowledgeVault(vault_root.resolve(), resolved_db), owns_vault=True, memory_port=memory_port,
                       knowledge_mcp_enabled=knowledge_mcp_enabled, state_file=resolved_state)
        services = KnowledgeServices.build(
            load_knowledge_settings(config), state_dir=config.state_dir, cache_dir=config.cache_dir,
        )
        return cls(
            services.vault,
            owns_vault=True,
            memory_port=memory_port if memory_port is not None else services.graphiti,
            knowledge_mcp_enabled=knowledge_mcp_enabled,
            state_file=resolved_state,
            services=services,
        )

    @property
    def services(self) -> KnowledgeServices | None:
        """Return the settings-built knowledge services, or None for a bare vault."""
        return self._services

    @property
    def vault(self) -> KnowledgeVault:
        """Return the underlying KnowledgeVault instance."""
        return self._vault

    def is_knowledge_mcp_enabled(self) -> bool:
        """Evaluate whether model-facing /api/kb/rag and /api/kb/memory routes are enabled."""
        gate = self._knowledge_mcp_gate
        return bool(gate()) if callable(gate) else bool(gate)

    def set_knowledge_mcp_enabled(self, enabled: bool) -> None:
        """Toggle the model-facing knowledge MCP gate dynamically."""
        if type(enabled) is not bool:
            raise TypeError("enabled must be a boolean.")
        self._knowledge_mcp_gate = enabled

    def _sync_exclusions_with_services(self) -> None:
        if self._services is None:
            return
        legacy_rows = [
            *(("note", sid) for sid in self._excluded_notes),
            *(("memory", sid) for sid in self._excluded_memories),
        ]
        if legacy_rows:
            self._services.import_rag_source_exclusions(legacy_rows)
        self._excluded_notes = set(self._services.rag_source_exclusions("note"))
        self._excluded_memories = set(self._services.rag_source_exclusions("memory"))

    def _current_excluded_notes(self) -> frozenset[str]:
        if self._services is not None:
            return self._services.rag_source_exclusions("note")
        return frozenset(self._excluded_notes)

    def _current_excluded_memories(self) -> frozenset[str]:
        if self._services is not None:
            return self._services.rag_source_exclusions("memory")
        return frozenset(self._excluded_memories)

    def _load_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        self._excluded_notes = {str(x) for x in raw.get("excluded_notes", []) if isinstance(x, str)}
        self._excluded_memories = {str(x) for x in raw.get("excluded_memories", []) if isinstance(x, str)}
        self._memories = [m for m in raw.get("memories", []) if isinstance(m, dict)]
        self._profile_entries = [e for e in raw.get("profile_entries", []) if isinstance(e, dict)]

    def _state_payload_bytes(self) -> bytes:
        # Serialize on the event loop so worker threads never iterate live containers.
        payload = {
            "excluded_notes": sorted(self._excluded_notes),
            "excluded_memories": sorted(self._excluded_memories),
            "memories": self._memories,
            "profile_entries": self._profile_entries,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    def _write_state_bytes(self, data: bytes) -> None:
        if self._state_file is None:
            return
        write_file_locked(self._state_file, data, mode="atomic", file_mode=0o600)

    def _save_state(self) -> None:
        if self._state_file is None:
            return
        self._write_state_bytes(self._state_payload_bytes())

    def _snapshot_memories(self) -> list[dict[str, Any]]:
        vault_events = self._services.memory.events() if self._services is not None else []
        return json.loads(json.dumps(vault_events + self._memories))

    def _list_indexed_notes(
        self, *, category: str = "", query: str = "", excluded_notes: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        if self._services is not None:
            notes = self._services.list_notes(category=category, query=query)
            out: list[dict[str, Any]] = []
            for entry in notes:
                rel = str(entry["rel_path"])
                raw_note = self._vault.get_note(rel)
                digest = sha256_hex(raw_note.content.encode("utf-8")) if raw_note is not None else ""
                excluded = rel in excluded_notes
                out.append({
                    **entry,
                    "id": rel,
                    "digest": digest,
                    "excluded": excluded,
                    "rag_excluded": excluded,
                    "preview": raw_note.content[:240] if raw_note is not None else "",
                })
            return out
        rows = self._vault._store.read(
            lambda conn: conn.execute("SELECT id, content FROM notes ORDER BY id").fetchall()
        )
        cat_norm = category.strip().lower()
        q_norm = query.strip().lower()
        out = []
        for row in rows:
            note_id = str(row["id"])
            content = str(row["content"])
            note_cat = note_id.split("/", 1)[0] if "/" in note_id else ""
            if cat_norm and note_cat.lower() != cat_norm:
                continue
            if q_norm and q_norm not in note_id.lower() and q_norm not in content.lower():
                continue
            excluded = note_id in excluded_notes
            out.append({
                "id": note_id,
                "rel_path": note_id,
                "title": Path(note_id).stem,
                "category": note_cat,
                "domain": note_cat,
                "tags": [],
                "digest": sha256_hex(content.encode("utf-8")),
                "excluded": excluded,
                "rag_excluded": excluded,
                "preview": content[:240],
            })
        return out

    def _build_graph(
        self, *, include_epistemic: bool = True, graphiti_query: str = "", excluded_notes: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        if self._services is not None:
            return self._services.get_graph(
                include_epistemic=include_epistemic,
                graphiti_query=graphiti_query,
                excluded_notes=excluded_notes,
                memory_port=self._memory_port,
            )
        rows = self._vault._store.read(
            lambda conn: conn.execute("SELECT id, content FROM notes ORDER BY id").fetchall()
        )
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        deg: dict[str, int] = {}
        known_ids: set[str] = set()
        stem_to_id: dict[str, str] = {}
        for row in rows:
            nid = str(row["id"])
            known_ids.add(nid)
            stem_to_id[Path(nid).stem.casefold()] = nid
            cat = nid.split("/", 1)[0] if "/" in nid else ""
            title = Path(nid).stem
            nodes.append({
                "id": nid, "kind": "note", "node_type": "note", "label": title, "title": title,
                "category": cat, "domain": cat, "degree": 0, "excluded": nid in excluded_notes,
            })
        for row in rows:
            src = str(row["id"])
            for target_raw in _WIKILINK_RE.findall(str(row["content"])):
                cleaned = target_raw.strip()
                if not cleaned:
                    continue
                target = cleaned if cleaned in known_ids else stem_to_id.get(Path(cleaned).stem.casefold(), cleaned)
                if target not in known_ids:
                    known_ids.add(target)
                    nodes.append({
                        "id": target, "kind": "unresolved", "node_type": "note", "label": cleaned, "title": cleaned,
                        "category": "", "domain": "", "degree": 0, "excluded": False,
                    })
                edges.append({"source": src, "target": target, "kind": "wikilink", "rel_type": "wikilink"})
                deg[src] = deg.get(src, 0) + 1
                deg[target] = deg.get(target, 0) + 1

        graphiti_facts: list[dict[str, Any]] = []
        graphiti_queried = False
        graphiti_error: str | None = None
        if graphiti_query and self._memory_port is not None:
            graphiti_queried = True
            n_res = self._memory_port.query("nodes", graphiti_query, limit=20)
            f_res = self._memory_port.query("facts", graphiti_query, limit=20)
            graphiti_facts = list(f_res.items)
            if f_res.degraded:
                graphiti_error = f_res.error
            elif n_res.degraded and n_res.error:
                graphiti_error = n_res.error
            g_cat = "Graphiti \u5b9e\u4f53"
            uuid_to_gid: dict[str, str] = {}
            for gn in n_res.items:
                gname = str(gn.get("name") or "").strip()
                if not gname:
                    continue
                gid = f"graphiti:{gname}"
                if gn.get("uuid"):
                    uuid_to_gid[str(gn["uuid"])] = gid
                if gid not in known_ids:
                    known_ids.add(gid)
                    nodes.append({
                        "id": gid, "kind": "concept", "node_type": "concept", "label": gname, "title": gname,
                        "category": g_cat, "domain": "", "degree": 0, "excluded": False,
                    })
            for gf in f_res.items:
                s_id = uuid_to_gid.get(str(gf.get("source_node_uuid") or "")) or (
                    f"graphiti:{gf['source_node_name']}" if gf.get("source_node_name") else ""
                )
                d_id = uuid_to_gid.get(str(gf.get("target_node_uuid") or "")) or (
                    f"graphiti:{gf['target_node_name']}" if gf.get("target_node_name") else ""
                )
                if s_id and d_id and s_id != d_id:
                    for eid_n, ename in ((s_id, gf.get("source_node_name")), (d_id, gf.get("target_node_name"))):
                        if eid_n not in known_ids and ename:
                            known_ids.add(eid_n)
                            nodes.append({
                                "id": eid_n, "kind": "concept", "node_type": "concept",
                                "label": str(ename), "title": str(ename), "category": g_cat,
                                "domain": "", "degree": 0, "excluded": False,
                            })
                    if s_id in known_ids and d_id in known_ids:
                        edges.append({
                            "source": s_id, "target": d_id, "kind": str(gf.get("name") or "RELATES_TO"),
                            "rel_type": str(gf.get("name") or "RELATES_TO"), "fact": str(gf.get("fact") or ""),
                        })
                        deg[s_id] = deg.get(s_id, 0) + 1
                        deg[d_id] = deg.get(d_id, 0) + 1
        for node in nodes:
            node["degree"] = deg.get(node["id"], 0)
        out: dict[str, Any] = {
            "nodes": nodes,
            "edges": edges,
            "graphiti_active": self._memory_port is not None,
            "graphiti_queried": graphiti_queried,
            "graphiti_query": graphiti_query,
            "graphiti_facts": graphiti_facts,
        }
        if graphiti_error is not None:
            out["graphiti_error"] = graphiti_error
        return out

    def _run_rag(
        self,
        req: _RagRequest,
        *,
        excluded_notes: frozenset[str],
        excluded_memories: frozenset[str],
        memories: list[dict[str, Any]],
    ) -> dict[str, Any]:
        top_k = max(1, min(int(req.top_k), 24))
        if self._services is not None:
            result = self._services.rag_search(
                req.query, top_k=top_k, include_profile=req.include_profile,
                exclude_ids=sorted(set(req.exclude_ids) | excluded_notes | excluded_memories),
            )
            hits = [{**h, "id": h["source_id"], "content": h["text"]} for h in result["hits"]]
            domain_norm = req.domain.strip().lower()
            if domain_norm:
                hits.sort(key=lambda h: (domain_norm in str(h.get("category") or "").lower(), h["score"]),
                          reverse=True)
            payload = {**result, "hits": hits, "excluded_notes": sorted(excluded_notes)}
            if not req.include_profile:
                payload = {"hits": hits}
            return payload
        request_excludes = frozenset(x for x in req.exclude_ids if isinstance(x, str) and x)
        effective_excludes = tuple(sorted(request_excludes | excluded_notes))
        memory_excludes = request_excludes | excluded_memories
        note_hits = self._vault.query_notes(req.query, exclude_ids=effective_excludes, limit=top_k)
        hits: list[dict[str, Any]] = []
        domain_norm = req.domain.strip().lower()
        for match in note_hits:
            if domain_norm and not match.note.id.lower().startswith(domain_norm):
                continue
            hits.append({
                "doc_type": "note",
                "id": match.note.id,
                "source_id": match.note.id,
                "content": match.note.content,
                "score": match.score,
            })

        needle = req.query.strip().lower()
        for mem in memories:
            mem_id = str(mem.get("id") or "")
            src_id = str(mem.get("source_id") or mem_id)
            if _memory_is_excluded(mem, memory_excludes):
                continue
            if domain_norm and str(mem.get("domain") or "").lower() != domain_norm:
                continue
            text = f"{mem.get('title', '')} {mem.get('content', '')}".lower()
            if needle and needle in text:
                hits.append({
                    "doc_type": "memory",
                    "id": mem_id,
                    "source_id": src_id,
                    "content": str(mem.get("content") or ""),
                    "title": str(mem.get("title") or ""),
                    "score": 0.0,
                })

        graphiti_facts: list[dict[str, Any]] = []
        graphiti_degraded = False
        if self._memory_port is not None and req.query.strip():
            gres = self._memory_port.query("facts", req.query.strip(), limit=min(top_k, 10))
            graphiti_facts = _filter_facts(gres.items, memory_excludes)
            graphiti_degraded = gres.degraded

        payload: dict[str, Any] = {
            "hits": hits[:top_k],
            "excluded_notes": sorted(excluded_notes),
            "graphiti_facts": graphiti_facts,
            "graphiti_degraded": graphiti_degraded,
        }
        if req.include_profile:
            payload["profile"] = self._vault.get_profile()
        return payload

    def _delete_note(self, rel_path: str, *, approved_delete: bool, expected_digest: str | None) -> dict[str, Any]:
        if approved_delete is not True:
            raise PermissionError("Note deletion requires explicit approval.")
        normalized = _validate_note_rel_path(rel_path)
        try:
            digest = self._vault.delete_note(
                normalized, approved_delete=True, expected_digest=expected_digest,
            )
        except DigestMismatchError as exc:
            raise FileExistsError(str(exc)) from exc
        sync_res = self._vault.sync_from_vault()
        if self._services is not None:
            self._services.refresh()
        return {"ok": True, "deleted": normalized, "rel_path": normalized, "digest": digest, "removed": sync_res.removed}

    def _update_note(self, req: _NoteUpdateRequest) -> dict[str, Any]:
        if req.approved_write is not True:
            raise PermissionError("Note update requires explicit approval.")
        if not req.content.strip():
            raise ValueError("Note content must be non-empty.")
        old_raw = (req.old_rel_path or req.rel_path or "").strip()
        new_raw = (req.new_rel_path or req.rel_path or old_raw).strip()
        if not old_raw or not new_raw:
            raise ValueError("rel_path is required.")
        old_rel = _validate_note_rel_path(old_raw)
        new_rel = _validate_note_rel_path(new_raw)
        expected = req.expected_digest
        if expected is None:
            current = self._vault.get_note(old_rel)
            if current is None:
                raise FileNotFoundError(f"Note not found: {old_rel}")
            expected = sha256_hex(current.content.encode("utf-8"))
        try:
            if new_rel == old_rel:
                receipt = self._vault.write_note(
                    new_rel, req.content, approved_write=True, expected_digest=expected,
                )
            else:
                receipt = self._vault.rename_note(
                    old_rel, new_rel, approved_write=True, expected_digest=expected, content=req.content,
                )
        except DigestMismatchError as exc:
            raise FileExistsError(str(exc)) from exc
        self._vault.sync_from_vault()
        note_obj: dict[str, Any]
        if self._services is not None:
            self._services.refresh()
            fetched = self._services.get_note(new_rel, include_related=True)
            note_obj = fetched if fetched is not None else {"rel_path": new_rel, "content": req.content}
        else:
            note_obj = {"id": new_rel, "rel_path": new_rel, "content": req.content,
                        "digest": receipt.digest}
        return {
            "ok": True,
            "rel_path": new_rel,
            "old_rel_path": old_rel,
            "note": note_obj,
            "receipt": receipt.model_dump(exclude={"path"}),
        }

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Return authenticated Tornado routes subclassing context.base_handler."""
        bundle = self
        vault = self._vault

        def _reject_if_mcp_disabled(handler: web.RequestHandler) -> bool:
            # Model-facing routes are gated by the knowledge MCP switch.
            if bundle.is_knowledge_mcp_enabled():
                return False
            handler.set_status(403)
            handler.write({"ok": False, "error": "knowledge_mcp_disabled", "retry": False})
            return True

        def _reject_if_not_manual_browser(handler: web.RequestHandler) -> bool:
            # Human-only /api/kb/manual/* routes require a same-origin browser fetch.
            if _is_same_origin_browser(handler):
                return False
            handler.set_status(403)
            handler.write({"ok": False, "error": "manual_requires_same_origin_browser", "retry": False})
            return True

        async def _persist(handler: web.RequestHandler) -> None:
            await handler._run(bundle._write_state_bytes, bundle._state_payload_bytes())

        class _QueryHandler(context.base_handler):
            async def post(self) -> None:
                if _reject_if_mcp_disabled(self):
                    return
                try:
                    req = _QueryRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                excluded_notes = await self._run(bundle._current_excluded_notes)
                combined_excludes = list(dict.fromkeys([*req.exclude_ids, *sorted(excluded_notes)]))
                matches = await self._run(
                    lambda: vault.query_notes(req.query, exclude_ids=combined_excludes, limit=req.limit)
                )
                self.write({
                    "matches": [
                        {"id": match.note.id, "content": match.note.content, "score": match.score}
                        for match in matches
                    ]
                })

        class _NotesListHandler(context.base_handler):
            async def get(self) -> None:
                category = self.get_query_argument("category", "")
                query = self.get_query_argument("q", "")
                excluded_snap = await self._run(bundle._current_excluded_notes)
                entries_snap = json.loads(json.dumps(bundle._profile_entries))
                notes = await self._run(
                    lambda: bundle._list_indexed_notes(category=category, query=query, excluded_notes=excluded_snap)
                )
                services = bundle._services
                if services is not None:
                    try:
                        profile = await self._run(services.profile.get)
                    except ProfileReadError as exc:
                        self.write({"notes": notes, "profile": None, "profile_error": str(exc)})
                        return
                else:
                    profile = await self._run(vault.get_profile)
                self.write({"notes": notes, "profile": profile, "profile_entries": entries_snap})

        class _NoteHandler(context.base_handler):
            _manual: bool = False

            def initialize(self, manual: bool = False) -> None:
                self._manual = manual

            def _reject_gate(self) -> bool:
                if self._manual:
                    return _reject_if_not_manual_browser(self)
                return _reject_if_mcp_disabled(self)

            async def get(self) -> None:
                if self._reject_gate():
                    return
                note_id = self.get_query_argument("id", None) or self.get_query_argument("target", None)
                if not note_id:
                    raise web.HTTPError(400)
                include_related = self.get_query_argument("include_related", "1").strip().lower() not in ("0", "false", "no")
                services = bundle._services
                if services is not None:
                    rich = await self._run(lambda: services.get_note(note_id, include_related=include_related))
                    if rich is None:
                        raise web.HTTPError(404)
                    rel = str(rich["rel_path"])
                    excluded = await self._run(services.is_rag_source_excluded, "note", rel)
                    payload = {
                        **rich,
                        "id": rel,
                        "digest": sha256_hex(str(rich.get("content") or "").encode("utf-8")),
                        "excluded": excluded,
                        "rag_excluded": excluded,
                    }
                    self.write(payload)
                    return
                note = await self._run(vault.get_note, note_id)
                if note is None:
                    raise web.HTTPError(404)
                payload = asdict(note)
                payload["rel_path"] = note.id
                payload["title"] = Path(note.id).stem
                payload["digest"] = sha256_hex(note.content.encode("utf-8"))
                payload["excluded"] = note.id in bundle._excluded_notes
                payload["rag_excluded"] = payload["excluded"]
                self.write(payload)

            async def post(self) -> None:
                if self._reject_gate():
                    return
                try:
                    req = _WriteNoteRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None

                def _write():
                    try:
                        return vault.write_note(
                            req.rel_path,
                            req.content,
                            approved_write=req.approved_write,
                            expected_digest=req.expected_digest,
                            if_absent=req.if_absent,
                        )
                    except DigestMismatchError as exc:
                        raise FileExistsError(str(exc)) from exc

                receipt = await self._run(_write)
                self.write(receipt.model_dump(exclude={"path"}))

        class _NoteUpdateHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _NoteUpdateRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                res = await self._run(bundle._update_note, req)
                old_rel, new_rel = res["old_rel_path"], res["rel_path"]
                if old_rel != new_rel:
                    if bundle._services is not None:
                        await self._run(bundle._services.rename_rag_source_exclusion, old_rel, new_rel)
                    if old_rel in bundle._excluded_notes:
                        bundle._excluded_notes.discard(old_rel)
                        bundle._excluded_notes.add(new_rel)
                        await _persist(self)
                self.write(res)

        class _NoteDeleteHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _NoteDeleteRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                res = await self._run(
                    lambda: bundle._delete_note(
                        req.rel_path,
                        approved_delete=req.approved_delete,
                        expected_digest=req.expected_digest,
                    )
                )
                if bundle._services is not None:
                    await self._run(bundle._services.set_rag_source_excluded, "note", res["deleted"], False)
                if res["deleted"] in bundle._excluded_notes:
                    bundle._excluded_notes.discard(res["deleted"])
                    await _persist(self)
                self.write(res)

        class _ProfileHandler(context.base_handler):
            async def get(self) -> None:
                profile = await self._run(vault.get_profile)
                self.write({"profile": profile})

        class _ProfileRemoveHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _ProfileRemoveRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                services = bundle._services
                if services is not None:
                    if req.action == "resolve" and not req.thread_id.strip():
                        self.set_status(400)
                        self.finish({"error": "bad_request", "detail": "thread_id required"})
                        return
                    if req.action == "add" and not req.item.strip():
                        self.set_status(400)
                        self.finish({"error": "bad_request", "detail": "item required"})
                        return
                    if req.action == "remove" and not any(
                        v.strip() for v in (req.mastery_key, req.mental_model_key, req.thread_id)
                    ) and (not req.kind.strip() or not req.item.strip()):
                        self.set_status(400)
                        self.finish({"error": "bad_request", "detail": "target key or kind and item required"})
                        return
                    try:
                        profile = await asyncio.to_thread(
                            services.profile.update_entry, action=req.action, kind=req.kind.strip(), item=req.item,
                            mastery_key=req.mastery_key.strip(), mental_model_key=req.mental_model_key.strip(),
                            thread_id=req.thread_id.strip(), resolution=req.resolution.strip(),
                        )
                    except ProfileReadError as exc:
                        _profile_unreadable(self, exc, 409)
                        return
                    except ValueError as exc:
                        self.set_status(400)
                        self.finish({"error": "bad_request", "detail": str(exc)})
                        return
                    self.set_header("Cache-Control", "no-store")
                    self.finish({"ok": True, "profile": profile})
                    return
                if req.action == "add":
                    if not req.item.strip():
                        raise web.HTTPError(400)
                    bundle._profile_entries.append({"kind": req.kind.strip() or "style_preference", "item": req.item.strip()})
                    entries_snap = json.loads(json.dumps(bundle._profile_entries))
                    await _persist(self)
                    self.write({"ok": True, "profile_entries": entries_snap})
                    return
                if req.action == "resolve":
                    if not req.thread_id.strip():
                        raise web.HTTPError(400)
                    for entry in bundle._profile_entries:
                        if entry.get("thread_id") == req.thread_id.strip():
                            entry["resolved"] = True
                            entry["resolution"] = req.resolution
                    entries_snap = json.loads(json.dumps(bundle._profile_entries))
                    await _persist(self)
                    self.write({"ok": True, "profile_entries": entries_snap})
                    return

                has_key = any(v.strip() for v in (req.mastery_key, req.mental_model_key, req.thread_id))
                if not has_key and (not req.kind.strip() or not req.item.strip()):
                    raise web.HTTPError(400)
                before = len(bundle._profile_entries)
                bundle._profile_entries = [
                    entry for entry in bundle._profile_entries
                    if not (
                        (req.mastery_key and entry.get("mastery_key") == req.mastery_key)
                        or (req.mental_model_key and entry.get("mental_model_key") == req.mental_model_key)
                        or (req.thread_id and entry.get("thread_id") == req.thread_id)
                        or (req.kind and req.item and entry.get("kind") == req.kind and entry.get("item") == req.item)
                    )
                ]
                removed = before - len(bundle._profile_entries)
                entries_snap = json.loads(json.dumps(bundle._profile_entries))
                await _persist(self)
                self.write({"ok": True, "removed": removed, "profile_entries": entries_snap})

        class _SyncHandler(context.base_handler):
            async def post(self) -> None:
                result = await self._run(vault.sync_from_vault)
                self.write(asdict(result))

        class _GraphHandler(context.base_handler):
            async def get(self) -> None:
                include_epistemic = self.get_query_argument("scope", "").strip() != "notes"
                graphiti_query = self.get_query_argument("graphiti_query", "").strip()[:500]
                excluded_snap = await self._run(bundle._current_excluded_notes)
                graph = await self._run(
                    lambda: bundle._build_graph(
                        include_epistemic=include_epistemic,
                        graphiti_query=graphiti_query,
                        excluded_notes=excluded_snap,
                    )
                )
                self.write(graph)

        class _RagHandler(context.base_handler):
            async def post(self) -> None:
                if _reject_if_mcp_disabled(self):
                    return
                try:
                    req = _RagRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                excluded_notes = await self._run(bundle._current_excluded_notes)
                excluded_memories = await self._run(bundle._current_excluded_memories)
                memories = bundle._snapshot_memories()
                res = await self._run(
                    lambda: bundle._run_rag(
                        req,
                        excluded_notes=excluded_notes,
                        excluded_memories=excluded_memories,
                        memories=memories,
                    )
                )
                self.write(res)

        class _MemoryHandler(context.base_handler):
            _manual: bool = False

            def initialize(self, manual: bool = False) -> None:
                self._manual = manual

            def _reject_gate(self) -> bool:
                if self._manual:
                    return _reject_if_not_manual_browser(self)
                return _reject_if_mcp_disabled(self)

            def _request_exclude_ids(self) -> frozenset[str]:
                out: set[str] = set()
                for raw in self.get_query_arguments("exclude_ids"):
                    for item in raw.split(","):
                        item = item.strip()
                        if item:
                            out.add(item)
                return frozenset(out)

            async def get(self) -> None:
                if self._reject_gate():
                    return
                g_query = self.get_query_argument("q", "").strip()[:500]
                manual = self._manual
                excluded_memories = await self._run(bundle._current_excluded_memories)
                effective_excludes = frozenset() if manual else (excluded_memories | self._request_exclude_ids())
                memories = bundle._snapshot_memories()
                entries_snap = json.loads(json.dumps(bundle._profile_entries))
                memory_port = bundle._memory_port

                services = bundle._services
                graphiti_allowed = True
                if services is not None:
                    try:
                        legacy_profile = await asyncio.to_thread(
                            services.profile.get if manual else services.get_model_profile
                        )
                    except ProfileReadError as exc:
                        _profile_unreadable(self, exc, 503)
                        return
                    excluded_turns = (
                        frozenset() if manual else await asyncio.to_thread(services.excluded_explain_turns)
                    )
                    if not manual:
                        graphiti_allowed = excluded_turns is not None and not excluded_turns
                    timeline = await asyncio.to_thread(
                        services.memory.timeline, 40, for_model=not manual,
                        excluded=effective_excludes, excluded_turns=excluded_turns,
                    )

                def _read_memory() -> dict[str, Any]:
                    profile = legacy_profile if services is not None else vault.get_profile()
                    entries = timeline if services is not None else [
                        m for m in memories if not _memory_is_excluded(m, effective_excludes)
                    ]
                    g_facts: list[dict[str, Any]] = []
                    g_queried = False
                    g_error: str | None = None
                    if g_query and memory_port is not None and (manual or graphiti_allowed):
                        g_queried = True
                        gres = memory_port.query("facts", g_query, limit=20)
                        g_facts = _filter_facts(gres.items, effective_excludes)
                        if gres.degraded:
                            g_error = gres.error
                    out: dict[str, Any] = {
                        "profile": profile,
                        "profile_entries": entries_snap,
                        "timeline": entries,
                        "excluded_memories": sorted(excluded_memories),
                        "graphiti_active": memory_port is not None,
                        "graphiti_queried": g_queried,
                        "graphiti_facts": g_facts,
                    }
                    if g_error is not None:
                        out["graphiti_error"] = g_error
                    return out

                self.write(await self._run(_read_memory))

            async def post(self) -> None:
                if self._reject_gate():
                    return
                try:
                    req = _MemoryPostRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                services = bundle._services
                if services is not None:
                    raw = self._json()
                    try:
                        if req.operations is not None:
                            profile = await asyncio.to_thread(
                                services.profile.apply_epistemic_ops, req.operations,
                                eid=str(raw.get("eid") or ""), event_id=str(raw.get("event_id") or ""),
                            )
                            self.set_header("Cache-Control", "no-store")
                            self.finish({"ok": True, "profile": profile})
                            return
                        if not req.content.strip():
                            self.set_status(400)
                            self.finish({"error": "bad_request", "detail": "content required"})
                            return
                        event = await asyncio.to_thread(
                            services.profile.record_event, kind=req.kind or "insight", title=req.title,
                            domain=req.domain, tags=list(req.tags), source_id=req.source_id, content=req.content,
                            quarantined=req.quarantined, mastery_concept=req.mastery_concept,
                            mastery_level=req.mastery_level, evidence_quote=req.evidence_quote,
                        )
                    except ProfileReadError as exc:
                        _profile_unreadable(self, exc, 409)
                        return
                    self.set_header("Cache-Control", "no-store")
                    self.finish({"ok": True, "event": event})
                    return
                if req.operations is not None:
                    for op in req.operations:
                        if isinstance(op, dict):
                            bundle._profile_entries.append(json.loads(json.dumps(op)))
                    entries_snap = json.loads(json.dumps(bundle._profile_entries))
                    await _persist(self)
                    self.write({"ok": True, "profile_entries": entries_snap})
                    return
                if not req.content.strip():
                    raise web.HTTPError(400)
                event = {
                    "id": f"mem-{uuid4().hex[:10]}",
                    "kind": req.kind,
                    "title": req.title,
                    "domain": req.domain,
                    "tags": list(req.tags),
                    "source_id": req.source_id,
                    "content": req.content.strip(),
                    "created_at": time.time(),
                }
                bundle._memories.append(event)
                await _persist(self)
                self.set_status(201)
                self.write({"ok": True, "event": dict(event)})

        class _ManualContextHandler(context.base_handler):
            async def post(self) -> None:
                if _reject_if_not_manual_browser(self):
                    return
                try:
                    req = _ManualContextRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                src_id = req.source_id.strip()
                if not src_id:
                    raise web.HTTPError(400)
                bucket = bundle._excluded_notes if req.doc_type == "note" else bundle._excluded_memories
                if bundle._services is not None:
                    res = await self._run(
                        bundle._services.set_rag_source_excluded, req.doc_type, src_id, req.excluded,
                    )
                    if req.excluded:
                        bucket.add(src_id)
                    else:
                        bucket.discard(src_id)
                    await _persist(self)
                    self.write({"ok": True, **res})
                    return
                was_excluded = src_id in bucket
                if req.excluded:
                    bucket.add(src_id)
                else:
                    bucket.discard(src_id)
                await _persist(self)
                self.write({
                    "ok": True,
                    "doc_type": req.doc_type,
                    "source_id": src_id,
                    "excluded": src_id in bucket,
                    "changed": (src_id in bucket) != was_excluded,
                })

        class _AssetHandler(context.base_handler):
            async def get(self, rel_path: str | None = None) -> None:
                target = rel_path if rel_path is not None else self.get_query_argument("rel", strip=False)
                data = await self._run(vault.read_vault_asset, target)
                _apply_asset_headers(self, target)
                self.write(data)

        return (
            # Existing Wave 5 routes (100% preserved, with legacy optional trailing slash)
            (r"/api/kb/query/?", _QueryHandler),
            (r"/api/kb/note/?", _NoteHandler),
            (r"/api/kb/profile/?", _ProfileHandler),
            (r"/api/kb/sync/?", _SyncHandler),
            (r"/api/kb/asset/?", _AssetHandler),
            # Wave 7b-1 full live-parity routes
            (r"/api/kb/notes/?", _NotesListHandler),
            (r"/api/kb/manual/note/?", _NoteHandler, {"manual": True}),
            (r"/api/kb/note/update/?", _NoteUpdateHandler),
            (r"/api/kb/note/delete/?", _NoteDeleteHandler),
            (r"/api/kb/graph/?", _GraphHandler),
            (r"/api/kb/rag/?", _RagHandler),
            (r"/api/kb/memory/?", _MemoryHandler),
            (r"/api/kb/manual/memory/?", _MemoryHandler, {"manual": True}),
            (r"/api/kb/manual/context/?", _ManualContextHandler),
            (r"/api/kb/profile/remove/?", _ProfileRemoveHandler),
            (r"/api/kb/asset/(.+)", _AssetHandler),
        )

    def close(self) -> None:
        """Close the owned KnowledgeVault (and the services built around it) during teardown."""
        if self._services is not None:
            self._services.close()
        elif self._owns_vault:
            self._vault.close()
