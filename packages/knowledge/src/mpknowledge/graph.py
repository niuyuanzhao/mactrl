"""Assemble the vault graph with optional epistemic profile and Graphiti layers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import os
from typing import Any

from mpknowledge.graphiti import MemoryPort
from mpknowledge.vault import NoteRecord

GRAPHITI_ENTITY_CATEGORY = "Graphiti \u5b9e\u4f53"


@dataclass(frozen=True, slots=True)
class GraphLayers:
    """Optional epistemic profile and Graphiti inputs fed into ``assemble_graph``."""

    include_epistemic: bool = True
    profile: Mapping[str, Any] | None = None
    profile_error: str = ""
    graphiti_query: str = ""
    memory_port: MemoryPort | Any | None = None
    excluded_notes: frozenset[str] = frozenset()


def assemble_graph(
    note_snapshot: Sequence[NoteRecord],
    layers: GraphLayers,
) -> dict[str, Any]:
    """Assemble nodes, edges, degrees, and degradation metadata from one note snapshot and optional layers."""
    g_query = (layers.graphiti_query or "").strip()
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    deg: dict[str, int] = {}
    node_ids: set[str] = set()
    seen_e: set[tuple[str, str]] = set()
    excluded = layers.excluded_notes

    def _add_edge(src: str, dst: str, rel_type: str, *, fact: str | None = None) -> None:
        if (src, dst) in seen_e:
            return
        seen_e.add((src, dst))
        edge: dict[str, Any] = {"source": src, "target": dst, "rel_type": rel_type, "kind": rel_type}
        if fact is not None:
            edge["fact"] = fact
        edges.append(edge)
        deg[src] = deg.get(src, 0) + 1
        deg[dst] = deg.get(dst, 0) + 1

    def _ensure_concept(nid: str, title: str, ntype: str, category: str, domain: str, summary: str = "") -> None:
        if nid in node_ids:
            return
        node_ids.add(nid)
        nodes.append({"id": nid, "title": title, "label": title, "category": category, "domain": domain,
                      "node_type": ntype, "kind": ntype, "summary": summary, "degree": deg.get(nid, 0)})

    note_by_name: dict[str, str] = {}
    for rec in note_snapshot:
        for key in (rec.id, rec.id.removesuffix(".md"), os.path.basename(rec.id).removesuffix(".md"), rec.title):
            note_by_name[key.lower()] = rec.id
    for rec in note_snapshot:
        for raw, _alias in rec.wikilinks:
            low = raw.strip().lower()
            dst = note_by_name.get(low, note_by_name.get(low.removesuffix(".md"), ""))
            if dst and dst != rec.id:
                _add_edge(rec.id, dst, "wikilink")
    for rec in note_snapshot:
        node_ids.add(rec.id)
        nodes.append({"id": rec.id, "title": rec.title, "label": rec.title, "category": rec.category,
                      "domain": rec.domain, "node_type": "note", "kind": "note",
                      "degree": deg.get(rec.id, 0), "excluded": rec.id in excluded})
    resolve_ep = lambda name, pfx="concept:": note_by_name.get(name.strip().lower(), f"{pfx}{name.strip()}")
    resolve_graphiti = lambda name: resolve_ep(name, "graphiti:")
    if layers.include_epistemic and layers.profile:
        _apply_profile_layer(layers.profile, resolve_ep, _ensure_concept, _add_edge)

    graphiti_facts: list[dict[str, Any]] = []
    graphiti_queried = False
    graphiti_errors: list[str] = []
    port = layers.memory_port
    if port is not None and g_query and layers.include_epistemic:
        graphiti_queried = True
        n_res = port.query("nodes", g_query, limit=30)
        f_res = port.query("facts", g_query, limit=40)
        graphiti_facts = list(f_res.items)
        graphiti_errors.extend(str(r.error) for r in (n_res, f_res) if r.degraded and r.error)
        _apply_graphiti_layer(n_res.items, f_res.items, node_ids, resolve_graphiti, _ensure_concept, _add_edge)

    for node in nodes:
        node["degree"] = deg.get(node["id"], 0)
    out: dict[str, Any] = {
        "nodes": nodes, "edges": edges, "graphiti_active": port is not None,
        "graphiti_queried": graphiti_queried, "graphiti_query": g_query, "graphiti_facts": graphiti_facts,
    }
    if layers.profile_error:
        out["profile_error"] = layers.profile_error
    if graphiti_errors:
        out["graphiti_error"] = "; ".join(dict.fromkeys(graphiti_errors))
    return out


def _apply_profile_layer(prof: Mapping[str, Any], resolve_ep: Any, ensure_node: Any, add_edge: Any) -> None:
    for cname, m in (prof.get("mental_models") or {}).items():
        if not isinstance(m, dict):
            continue
        nid, dom = resolve_ep(cname), str(m.get("domain") or "")
        ensure_node(nid, cname, "concept", "Mental model", dom, str(m.get("summary") or ""))
        for lt in m.get("links_to") or []:
            if (dst_id := resolve_ep(str(lt))) != nid:
                ensure_node(dst_id, str(lt), "concept", "Mental model", dom)
                add_edge(nid, dst_id, "connects")
    for el in prof.get("epistemic_links") or []:
        if not isinstance(el, dict):
            continue
        s_name, d_name = str(el.get("src") or "").strip(), str(el.get("dst") or "").strip()
        if not s_name or not d_name or (s_id := resolve_ep(s_name)) == (d_id := resolve_ep(d_name)):
            continue
        ensure_node(s_id, s_name, "concept", "Mental model", "")
        ensure_node(d_id, d_name, "concept", "Mental model", "")
        add_edge(s_id, d_id, str(el.get("rel_type") or "connects"))
    for th in prof.get("open_threads") or []:
        if not isinstance(th, dict) or th.get("status") != "open":
            continue
        text, dom = str(th.get("thread") or ""), str(th.get("domain") or "")
        tid = f"thread:{th.get('id') or text[:20]}"
        ensure_node(tid, text[:36], "thread", "Open thread", dom, text)
        for rc in th.get("related_concepts") or []:
            rc_id = resolve_ep(str(rc))
            ensure_node(rc_id, str(rc), "concept", "Mental model", dom)
            add_edge(tid, rc_id, "explores")


def _apply_graphiti_layer(
    node_items: Iterable[Mapping[str, Any]], fact_items: Iterable[Mapping[str, Any]],
    node_ids: set[str], resolve_graphiti: Any, ensure_node: Any, add_edge: Any,
) -> None:
    uuid_to_gid: dict[str, str] = {}
    for gn in node_items:
        gname = str(gn.get("name") or "").strip()
        if not gname:
            continue
        gid = resolve_graphiti(gname)
        gu = str(gn.get("uuid") or "").strip()
        if gu:
            uuid_to_gid[gu] = gid
        dom = ",".join(str(x) for x in (gn.get("labels") or [])[:2])
        ensure_node(gid, gname, "concept", GRAPHITI_ENTITY_CATEGORY, dom, str(gn.get("summary") or ""))
    for gf in fact_items:
        su, tu = str(gf.get("source_node_uuid") or ""), str(gf.get("target_node_uuid") or "")
        sraw, traw = gf.get("source_node_name"), gf.get("target_node_name")
        sname = str(sraw or "").strip()
        tname = str(traw or "").strip()
        s_id = uuid_to_gid.get(su.strip()) or (resolve_graphiti(sname) if sname else "")
        d_id = uuid_to_gid.get(tu.strip()) or (resolve_graphiti(tname) if tname else "")
        if not s_id or not d_id or s_id == d_id:
            continue
        if sname:
            ensure_node(s_id, sname, "concept", GRAPHITI_ENTITY_CATEGORY, "")
        if tname:
            ensure_node(d_id, tname, "concept", GRAPHITI_ENTITY_CATEGORY, "")
        if s_id in node_ids and d_id in node_ids:
            add_edge(s_id, d_id, str(gf.get("name") or "RELATES_TO"), fact=str(gf.get("fact") or ""))
