"""Opt-in Tornado workspace bundle exposing vault search, CAS writes, RAG, graph, memory, and assets."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt
from tornado import web

from mpcore.fs import DigestMismatchError, load_json_object, sha256_hex, write_json_private
from mpcore.http_guard import asset_response_headers
from mpcore.scoped_fs import relative_parts
from mpknowledge.graphiti import MemoryPort
from mpknowledge.profile import ProfileReadError
from mpknowledge.services import KnowledgeServices
from mpknowledge.settings import load_knowledge_settings
from mpknowledge.vault import KnowledgeVault
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig

_FACT_ID_KEYS = ("uuid", "id", "source_id", "episode_id", "source_episode", "fact_id")
_ASSET_CACHE_POLICY = "private, max-age=86400"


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


def _profile_unreadable(handler: web.RequestHandler, exc: Exception, status: int) -> None:
    """Legacy answer for an unreadable profile: 503 on reads, 409 on writes; never overwrite it."""
    handler.set_status(status)
    handler.set_header("Cache-Control", "no-store")
    handler.finish({"ok": False, "error": "profile_unreadable", "detail": str(exc), "retry": False})


class KnowledgeBundle:
    """OptionalBundle mounting KnowledgeVault + Graphiti parity routes with model MCP gate and CAS."""

    name = "knowledge"

    def __init__(
        self,
        services: KnowledgeServices,
        *,
        memory_port: MemoryPort | None = None,
        knowledge_mcp_enabled: bool | Callable[[], bool] = True,
        state_file: Path | None = None,
    ) -> None:
        self._services = services
        self._vault = services.vault
        self._memory_port = memory_port if memory_port is not None else services.graphiti
        self._knowledge_mcp_gate = knowledge_mcp_enabled
        self._state_file = state_file
        try:
            raw = load_json_object(state_file, missing=None, on_invalid="default", default=None) if state_file else None
        except OSError:
            raw = None
        raw = raw or {}
        self._excluded_notes = {x for x in raw.get("excluded_notes", []) if isinstance(x, str)}
        self._excluded_memories = {x for x in raw.get("excluded_memories", []) if isinstance(x, str)}
        self._profile_entries = [e for e in raw.get("profile_entries", []) if isinstance(e, dict)]
        legacy = [(kind, source) for kind, sources in (("note", self._excluded_notes),
                  ("memory", self._excluded_memories)) for source in sources]
        if legacy:
            services.import_rag_source_exclusions(legacy)
        self._excluded_notes = set(services.rag_source_exclusions("note"))
        self._excluded_memories = set(services.rag_source_exclusions("memory"))

    @classmethod
    def from_workspace_config(
        cls,
        config: WorkspaceConfig,
        *,
        memory_port: MemoryPort | None = None,
        knowledge_mcp_enabled: bool | Callable[[], bool] = False,
    ) -> KnowledgeBundle:
        """Build the bundle's vault, hybrid RAG, memory log and Graphiti adapter."""
        services = KnowledgeServices.build(
            load_knowledge_settings(config), state_dir=config.state_dir, cache_dir=config.cache_dir,
        )
        return cls(services, memory_port=memory_port, knowledge_mcp_enabled=knowledge_mcp_enabled,
                   state_file=config.state_dir / "knowledge-bundle-state.json")

    @property
    def services(self) -> KnowledgeServices:
        """Return the configured knowledge services."""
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

    def _list_indexed_notes(
        self, *, category: str = "", query: str = "", excluded_notes: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        notes = self._services.list_notes(category=category, query=query, include_preview=True)
        out: list[dict[str, Any]] = []
        for entry in notes:
            rel = str(entry["rel_path"])
            excluded = rel in excluded_notes
            out.append({
                **entry,
                "id": rel,
                "excluded": excluded,
                "rag_excluded": excluded,
            })
        return out

    def _run_rag(
        self,
        req: _RagRequest,
        *,
        excluded_notes: frozenset[str],
        excluded_memories: frozenset[str],
    ) -> dict[str, Any]:
        top_k = max(1, min(int(req.top_k), 24))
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
        self._services.refresh()
        note_obj = self._services.get_note(new_rel, include_related=True)
        return {
            "ok": True,
            "rel_path": new_rel,
            "old_rel_path": old_rel,
            "note": note_obj if note_obj is not None else {"rel_path": new_rel, "content": req.content},
            "receipt": receipt.model_dump(exclude={"path"}),
        }

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Bind model and manual routes to the same operations with distinct admission policies."""
        bundle, vault, services = self, self._vault, self._services
        route, base = context.route_factory, context.base_handler

        def _gate(handler: web.RequestHandler, *, manual: bool = False) -> bool:
            if manual:
                values = handler.request.headers.get_list("Sec-Fetch-Site")
                if len(values) == 1 and values[0].strip().lower() == "same-origin":
                    return True
                error = "manual_requires_same_origin_browser"
            elif bundle.is_knowledge_mcp_enabled():
                return True
            else:
                error = "knowledge_mcp_disabled"
            handler.set_status(403)
            handler.write({"ok": False, "error": error, "retry": False})
            return False

        async def _persist(handler: web.RequestHandler) -> None:
            if bundle._state_file is not None:
                await handler._run(write_json_private, bundle._state_file, {
                    "excluded_notes": sorted(bundle._excluded_notes),
                    "excluded_memories": sorted(bundle._excluded_memories),
                    "profile_entries": bundle._profile_entries,
                })

        async def _query(self) -> None:
            if not _gate(self):
                return
            req = self._validated_json(_QueryRequest)
            excluded_notes = await self._run(services.rag_source_exclusions, "note")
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

        async def _notes(self):
            category = self.get_query_argument("category", "")
            query = self.get_query_argument("q", "")
            excluded_snap = await self._run(services.rag_source_exclusions, "note")
            notes = await self._run(
                lambda: bundle._list_indexed_notes(category=category, query=query, excluded_notes=excluded_snap)
            )
            try:
                profile = await self._run(services.profile.get)
            except ProfileReadError as exc:
                return {"notes": notes, "profile": None, "profile_error": str(exc)}
            return {"notes": notes, "profile": profile, "profile_entries": bundle._profile_entries}

        async def _get_note(self, *, manual: bool = False):
            if not _gate(self, manual=manual):
                return
            note_id = self.get_query_argument("id", None) or self.get_query_argument("target", None)
            if not note_id:
                raise web.HTTPError(400)
            include_related = self.get_query_argument("include_related", "1").strip().lower() not in ("0", "false", "no")
            rich = await self._run(lambda: services.get_note(note_id, include_related=include_related))
            if rich is None:
                raise web.HTTPError(404)
            rel = str(rich["rel_path"])
            excluded = await self._run(services.is_rag_source_excluded, "note", rel)
            return {**rich, "id": rel, "digest": sha256_hex(str(rich.get("content") or "").encode("utf-8")),
                    "excluded": excluded, "rag_excluded": excluded}

        async def _write_note(self, *, manual: bool = False) -> None:
            if not _gate(self, manual=manual):
                return
            req = self._validated_json(_WriteNoteRequest)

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

        async def _update(self) -> None:
            req = self._validated_json(_NoteUpdateRequest)
            res = await self._run(bundle._update_note, req)
            old_rel, new_rel = res["old_rel_path"], res["rel_path"]
            if old_rel != new_rel:
                await self._run(services.rename_rag_source_exclusion, old_rel, new_rel)
                if old_rel in bundle._excluded_notes:
                    bundle._excluded_notes.discard(old_rel)
                    bundle._excluded_notes.add(new_rel)
                    await _persist(self)
            self.write(res)

        async def _delete(self) -> None:
            req = self._validated_json(_NoteDeleteRequest)
            res = await self._run(
                lambda: bundle._delete_note(
                    req.rel_path,
                    approved_delete=req.approved_delete,
                    expected_digest=req.expected_digest,
                )
            )
            await self._run(services.set_rag_source_excluded, "note", res["deleted"], False)
            if res["deleted"] in bundle._excluded_notes:
                bundle._excluded_notes.discard(res["deleted"])
                await _persist(self)
            self.write(res)

        async def _profile(self) -> None:
            profile = await self._run(vault.get_profile)
            self.write({"profile": profile})

        async def _profile_remove(self) -> None:
            req = self._validated_json(_ProfileRemoveRequest)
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

        async def _sync(self) -> None:
            result = await self._run(vault.sync_from_vault)
            self.write(asdict(result))

        async def _graph(self) -> None:
            include_epistemic = self.get_query_argument("scope", "").strip() != "notes"
            graphiti_query = self.get_query_argument("graphiti_query", "").strip()[:500]
            excluded_snap = await self._run(services.rag_source_exclusions, "note")
            graph = await self._run(
                lambda: services.get_graph(
                    include_epistemic=include_epistemic,
                    graphiti_query=graphiti_query,
                    excluded_notes=excluded_snap, memory_port=bundle._memory_port,
                )
            )
            self.write(graph)

        async def _rag(self):
            if not _gate(self):
                return
            req = self._validated_json(_RagRequest)
            excluded_notes = await self._run(services.rag_source_exclusions, "note")
            excluded_memories = await self._run(services.rag_source_exclusions, "memory")
            return await self._run(lambda: bundle._run_rag(
                req, excluded_notes=excluded_notes, excluded_memories=excluded_memories,
            ))

        async def _get_memory(self, *, manual: bool = False):
            if not _gate(self, manual=manual):
                return
            g_query = self.get_query_argument("q", "").strip()[:500]
            excluded_memories = await self._run(services.rag_source_exclusions, "memory")
            request_ids = {item.strip() for raw in self.get_query_arguments("exclude_ids")
                           for item in raw.split(",") if item.strip()}
            effective_excludes = frozenset() if manual else excluded_memories.union(request_ids)
            memory_port = bundle._memory_port
            try:
                profile = await asyncio.to_thread(services.profile.get if manual else services.get_model_profile)
            except ProfileReadError as exc:
                _profile_unreadable(self, exc, 503)
                return
            excluded_turns = frozenset() if manual else await asyncio.to_thread(services.excluded_explain_turns)
            timeline = await asyncio.to_thread(
                services.memory.timeline, 40, for_model=not manual,
                excluded=effective_excludes, excluded_turns=excluded_turns,
            )

            def _read_memory() -> dict[str, Any]:
                g_facts: list[dict[str, Any]] = []
                g_queried = False
                g_error: str | None = None
                if g_query and memory_port is not None and (manual or (excluded_turns is not None and not excluded_turns)):
                    g_queried = True
                    gres = memory_port.query("facts", g_query, limit=20)
                    g_facts = _filter_facts(gres.items, effective_excludes)
                    if gres.degraded:
                        g_error = gres.error
                out: dict[str, Any] = {
                    "profile": profile,
                    "profile_entries": bundle._profile_entries,
                    "timeline": timeline,
                    "excluded_memories": sorted(excluded_memories),
                    "graphiti_active": memory_port is not None,
                    "graphiti_queried": g_queried,
                    "graphiti_facts": g_facts,
                }
                if g_error is not None:
                    out["graphiti_error"] = g_error
                return out

            return await self._run(_read_memory)

        async def _post_memory(self, *, manual: bool = False) -> None:
            if not _gate(self, manual=manual):
                return
            req = self._validated_json(_MemoryPostRequest)
            try:
                if req.operations is not None:
                    profile = await asyncio.to_thread(
                        services.profile.apply_epistemic_ops, req.operations,
                        eid=req.eid, event_id=req.event_id,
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

        async def _manual_context(self):
            if not _gate(self, manual=True):
                return
            req = self._validated_json(_ManualContextRequest)
            src_id = req.source_id.strip()
            if not src_id:
                raise web.HTTPError(400)
            bucket = bundle._excluded_notes if req.doc_type == "note" else bundle._excluded_memories
            res = await self._run(services.set_rag_source_excluded, req.doc_type, src_id, req.excluded)
            if req.excluded:
                bucket.add(src_id)
            else:
                bucket.discard(src_id)
            await _persist(self)
            return {"ok": True, **res}

        async def _asset(self, rel_path: str | None = None):
            target = rel_path if rel_path is not None else self.get_query_argument("rel", strip=False)
            data = await self._run(vault.read_vault_asset, target)
            return 200, data, asset_response_headers(target, cache_policy=_ASSET_CACHE_POLICY)

        asset = route(base, get=_asset)
        return (
            (r"/api/kb/query/?", route(base, post=_query)),
            (r"/api/kb/note/?", route(base, get=_get_note, post=_write_note)),
            (r"/api/kb/profile/?", route(base, get=_profile)),
            (r"/api/kb/sync/?", route(base, post=_sync)),
            (r"/api/kb/asset/?", asset),
            (r"/api/kb/notes/?", route(base, get=_notes)),
            (r"/api/kb/manual/note/?", route(base, get=partial(_get_note, manual=True),
                                           post=partial(_write_note, manual=True))),
            (r"/api/kb/note/update/?", route(base, post=_update)),
            (r"/api/kb/note/delete/?", route(base, post=_delete)),
            (r"/api/kb/graph/?", route(base, get=_graph)),
            (r"/api/kb/rag/?", route(base, post=_rag)),
            (r"/api/kb/memory/?", route(base, get=_get_memory, post=_post_memory)),
            (r"/api/kb/manual/memory/?", route(base, get=partial(_get_memory, manual=True),
                                             post=partial(_post_memory, manual=True))),
            (r"/api/kb/manual/context/?", route(base, post=_manual_context)),
            (r"/api/kb/profile/remove/?", route(base, post=_profile_remove)),
            (r"/api/kb/asset/(.+)", asset),
        )

    def close(self) -> None:
        """Close the owned knowledge services at bundle teardown."""
        self._services.close()
