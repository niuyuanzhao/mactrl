"""Project explain turns, attempts and draft cards into the legacy unified stream wire shape.

Each turn becomes a ``{turn}:user`` and a ``{turn}:assistant`` event sharing the turn's
common fields (snapshot, attempts metadata, active version, exclusion); remediation drafts
ride on the assistant event's ``proposals``; note drafts become ``note_proposal`` events
placed right after their turn (unattached ones by creation time).
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
import json
from pathlib import Path
from threading import Lock
from typing import Any

from mpexplainer.native_jsonl import project_native_jsonl, session_jsonl_path

FAILED_ATTEMPT_STATUSES = frozenset({"failed", "error", "canceled", "cancelled"})
STREAM_TITLE = "Explanation stream"
_COMPACT_CACHE_MAX = 256
_NativeCompacts = tuple[dict[str, int], tuple[tuple[str, int], ...]]
_COMPACT_BOUNDARY_CACHE: dict[tuple[str, int, int, int], _NativeCompacts] = {}
_COMPACT_CACHE_LOCK = Lock()


def _compacts_for_session(sess_root: Path | str, explain_cwd: Path | str, sid: str) -> _NativeCompacts:
    jp = session_jsonl_path(sess_root, explain_cwd, sid)
    if not jp:
        return {}, ()
    try:
        st = Path(jp).stat()
    except OSError:
        return {}, ()
    key = (str(jp), st.st_mtime_ns, st.st_size, st.st_ino)
    with _COMPACT_CACHE_LOCK:
        cached = _COMPACT_BOUNDARY_CACHE.get(key)
    if cached is not None:
        return cached
    projection = project_native_jsonl(jp)
    positions = tuple(projection["compact_positions"])
    anchors = {}
    if positions:
        anchors = {uid: idx for idx, t in enumerate(projection["turns"])
                   for uid in (t["user_uuid"], *t["assistant_uuids"]) if uid}
    result = anchors, positions
    with _COMPACT_CACHE_LOCK:
        if len(_COMPACT_BOUNDARY_CACHE) >= _COMPACT_CACHE_MAX:
            _COMPACT_BOUNDARY_CACHE.pop(next(iter(_COMPACT_BOUNDARY_CACHE)))
        _COMPACT_BOUNDARY_CACHE[key] = result
    return result


def _compact_event(uid: str, ts: float) -> dict[str, Any]:
    return {"id": f"compact:{uid}", "role": "compaction_boundary", "ts": ts}


def _active_attempt_of(record: dict[str, Any]) -> dict[str, Any]:
    attempts = attempts_of(record)
    active_id = str(record.get("active_attempt_id") or record.get("attempt_id") or "")
    return next((a for a in attempts if a.get("attempt_id") == active_id), attempts[-1])


def request_snapshot(record: dict[str, Any]) -> dict[str, Any]:
    """Return the normalized (legacy v1) request snapshot of a turn record."""
    stored = record.get("request_snapshot") if isinstance(record.get("request_snapshot"), dict) else {}
    preview = stored.get("preview") if isinstance(stored.get("preview"), dict) else {}

    def pick(key: str, default: str = "") -> str:
        value = stored.get(key, record.get(key, default))
        return value if isinstance(value, str) else default

    return {
        "v": 1,
        "mode": pick("mode", "chat") or "chat",
        "trigger_source": pick("trigger_source", "webui") or "webui",
        "question": pick("question"),
        "quoted_claim": pick("quoted_claim"),
        "selected_text": pick("selected_text"),
        "peer_quote": pick("peer_quote"),
        "source_label": pick("source_label"),
        "source_sid": pick("source_sid"),
        "source_agent_id": pick("source_agent_id"),
        "turn_uuid": pick("turn_uuid"),
        "asset_refs": [str(a.get("filename") if isinstance(a, dict) else a)
                       for a in stored.get("asset_refs", record.get("images") or []) if a],
        "context_refs": copy.deepcopy(stored.get("context_refs") or []),
        "preview": {
            "ref": str(preview.get("ref") or ""),
            "candidate_sid_specified": bool(preview.get("candidate_sid_specified")),
            "candidate_sid": str(preview.get("candidate_sid") or ""),
        },
        "model_alias": pick("model_alias"),
        "effort": pick("effort"),
        "origin_session_id": pick("origin_session_id"),
        "resume_anchor_uuid": pick("resume_anchor_uuid"),
        "user_entry_uuid": pick("user_entry_uuid"),
    }


def attempts_of(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a record's attempts, synthesizing one for records stored before attempts existed."""
    attempts = record.get("attempts")
    if isinstance(attempts, list) and attempts:
        return attempts
    status = str(record.get("status") or "")
    answer = str(record.get("answer") or "")
    return [{
        "attempt_id": str(record.get("attempt_id") or ""),
        "version_num": 1,
        "session_id": "",
        "resume_anchor_uuid": "",
        "user_entry_uuid": "",
        "assistant_entry_uuid": "",
        "model_alias": str(record.get("model_alias") or ""),
        "effort": str(record.get("effort") or ""),
        "status": {"completed": "done"}.get(status, status or "running"),
        "error_text": str(record.get("error") or ""),
        "blocks": [{"type": "text", "text": answer}] if answer else [],
        "usage": {},
        "created_at": float(record.get("created_at") or 0.0),
        "finished_at": float(record.get("created_at") or 0.0),
    }]


def _attempt_meta(attempt: dict[str, Any]) -> dict[str, Any]:
    return {key: attempt.get(key, default) for key, default in (
        ("attempt_id", ""), ("version_num", 1), ("session_id", ""), ("resume_anchor_uuid", ""),
        ("user_entry_uuid", ""), ("assistant_entry_uuid", ""), ("model_alias", ""), ("effort", ""),
        ("status", ""), ("error_text", ""), ("created_at", 0.0), ("finished_at", 0.0),
    )}


def blocks_plain_text(blocks: list[dict[str, Any]], *, include_thinking: bool = False) -> str:
    """Join text (and optionally thinking) blocks."""
    kinds = ("text", "thinking") if include_thinking else ("text",)
    return "\n".join(
        str(b.get("text") or b.get("thinking") or "") for b in blocks
        if isinstance(b, dict) and b.get("type") in kinds and str(b.get("text") or b.get("thinking") or "").strip()
    )


def _search_text(blocks: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in ("text", "thinking", "tool_result"):
            text = block.get("text") or block.get("thinking")
            if isinstance(text, str) and text.strip():
                parts.append(text)
        elif kind == "tool_use":
            parts.append(str(block.get("name") or ""))
            parts.append(json.dumps(block.get("input"), ensure_ascii=False, default=str)[:1000])
    return "\n".join(p for p in parts if p)


def note_event(draft: dict[str, Any], *, excluded_turns: set[str]) -> dict[str, Any]:
    """Return the legacy ``note_proposal`` event of a note draft card."""
    versions = [
        {"v": int(v.get("version") or i + 1), "ts": float(v.get("ts") or draft.get("created_at") or 0.0),
         "rel_path": str(v.get("rel_path") or ""), "title": str(v.get("title") or ""),
         "content": str(v.get("content") or ""), "cross_links": list(v.get("cross_links") or draft.get("cross_links") or []),
         "lean_verified": bool(v.get("lean_verified")), "source": str(v.get("source") or "mcp")}
        for i, v in enumerate(draft.get("versions") or [])
    ]
    active = max(1, min(int(draft.get("active_version") or len(versions) or 1), len(versions) or 1))
    current = versions[active - 1] if versions else {}
    event: dict[str, Any] = {
        "id": str(draft.get("event_id") or ""),
        "role": "note_proposal",
        "turn_id": str(draft.get("turn_id") or ""),
        "ts": float(draft.get("created_at") or 0.0),
        "updated_at": float(draft.get("updated_at") or draft.get("created_at") or 0.0),
        "text": "",
        "draft": {
            "eid": str(draft.get("eid") or "main"), "rel_path": current.get("rel_path", ""),
            "title": current.get("title", ""), "content": current.get("content", ""),
            "tags": list(draft.get("tags") or []), "summary": str(draft.get("summary") or ""),
            "cross_links": current.get("cross_links", []), "versions": versions, "active_v": active,
            "status": "approved" if draft.get("approved_rel") else "pending",
        },
    }
    if draft.get("dismissed"):
        event["dismissed"] = True
    if draft.get("approved_rel"):
        event["approved_rel"] = str(draft["approved_rel"])
    if event["turn_id"] and event["turn_id"] in excluded_turns:
        event["excluded"] = event["context_excluded"] = True
    return event


def remediation_proposal(draft: dict[str, Any]) -> dict[str, Any]:
    """Return the legacy proposal record of a remediation draft card."""
    payload = {key: draft[key] for key in ("target_sid", "summary", "command", "evidence", "expected_pid",
                                           "expected_proc_start") if key in draft}
    return {
        "proposal_id": str(draft.get("event_id") or ""),
        "eid": str(draft.get("eid") or "main"),
        "turn_id": str(draft.get("turn_id") or ""),
        "kind": "remediation_draft",
        "payload": payload,
        "version": int(draft.get("version") or 1),
        "status": str(draft.get("status") or ("sent" if draft.get("sent") else "pending")),
        "skipped": bool(draft.get("skipped")),
        "created_at": float(draft.get("created_at") or 0.0),
        "updated_at": float(draft.get("updated_at") or draft.get("created_at") or 0.0),
    }


def turn_events(
    record: dict[str, Any],
    *,
    excluded: bool,
    proposals: list[dict[str, Any]],
    compact_before_override: bool | None = None,
    later: Mapping[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Return the ``[user, assistant]`` event pair of one turn record."""
    tid = str(record.get("turn_id") or record.get("event_id") or "")
    attempts = attempts_of(record)
    active_id = str(record.get("active_attempt_id") or record.get("attempt_id") or "")
    active = next((a for a in attempts if a.get("attempt_id") == active_id), attempts[-1])
    snap = request_snapshot(record)
    blocks = copy.deepcopy(active.get("blocks") or [])
    for block in blocks:
        # Legacy thinking blocks carry their text under "text".
        if isinstance(block, dict) and block.get("type") == "thinking" and "text" not in block:
            block["text"] = str(block.get("thinking") or "")
    all_failed = all(str(a.get("status") or "").lower() in FAILED_ATTEMPT_STATUSES for a in attempts)
    common: dict[str, Any] = {
        "turn_id": tid,
        "seq": int(record.get("seq") or 0),
        "attempt_id": active.get("attempt_id", ""),
        "session_id": active.get("session_id", ""),
        "resume_anchor_uuid": active.get("resume_anchor_uuid", ""),
        "user_entry_uuid": active.get("user_entry_uuid", ""),
        "assistant_entry_uuid": active.get("assistant_entry_uuid", ""),
        "excluded": excluded,
        "context_excludable": not all_failed,
        "context_excluded": excluded,
        "context_turn_id": tid,
        "request_snapshot": snap,
        "attempts_count": len(attempts),
        "active_version": int(active.get("version_num") or 1),
        "attempts_meta": [
            {**_attempt_meta(a), "later_turns": (later or {}).get(str(a.get("attempt_id") or ""), 0)} for a in attempts
        ],
        "model_alias": active.get("model_alias", ""),
        "effort": active.get("effort", ""),
        "status": active.get("status", ""),
        "compact_before": bool(
            compact_before_override
            if compact_before_override is not None
            else (active.get("compact_before") or record.get("compact_before"))
        ),
        "source_label": snap["source_label"],
        "source_sid": snap["source_sid"],
        "source_agent_id": snap["source_agent_id"],
        "turn_uuid": snap["turn_uuid"],
        "context_refs": copy.deepcopy(snap["context_refs"]),
    }
    if all_failed:
        common["failed_turn_id"] = tid
    created = float(record.get("created_at") or 0.0)
    user_blocks = ([{"type": "text", "text": snap["question"]}] if snap["question"] else []) + [
        {"type": "image", "asset": ref, "url": f"/api/explain/asset/{ref}"} for ref in snap["asset_refs"]
    ]
    user = {
        **common, "id": f"{tid}:user", "role": "user", "trigger": snap["trigger_source"],
        "text": snap["question"], "quoted": snap["quoted_claim"] or snap["selected_text"],
        "assets": list(snap["asset_refs"]), "blocks": user_blocks, "usage": {}, "error_text": "",
        "proposals": [], "ts": created,
    }
    assistant = {
        **common, "id": f"{tid}:assistant", "role": "assistant", "text": blocks_plain_text(blocks),
        "thinking": "\n".join(str(b.get("text") or "") for b in blocks
                              if isinstance(b, dict) and b.get("type") == "thinking"),
        "blocks": blocks, "usage": dict(active.get("usage") or {}), "error_text": active.get("error_text", ""),
        "proposals": proposals, "ts": float(active.get("finished_at") or active.get("created_at") or created),
    }
    return [user, assistant]


def _slot_search_fields(kind: str, tid: str, item: dict[str, Any], excluded: set[str]) -> tuple[str, str, str, Any, str] | None:
    if kind == "note":
        note = note_event(item, excluded_turns=excluded)
        if note.get("excluded"):
            return None
        draft = note.get("draft") or {}
        text = "\n".join(str(draft.get(k) or "") for k in ("title", "rel_path", "summary", "content"))
        return note["id"], "note_proposal", text, note.get("ts"), ""
    snap = request_snapshot(item)
    if kind == "user":
        parts = [snap[k] for k in ("question", "quoted_claim", "selected_text", "source_label") if snap[k]]
        return f"{tid}:user", "user", "\n".join(parts), float(item.get("created_at") or 0.0), snap["source_label"]
    active = _active_attempt_of(item)
    text = "\n".join(p for p in (_search_text(active.get("blocks") or []), str(active.get("error_text") or "")) if p)
    ts = float(active.get("finished_at") or active.get("created_at") or float(item.get("created_at") or 0.0))
    return f"{tid}:assistant", "assistant", text, ts, snap["source_label"]


def project_stream(
    eid: str,
    records: list[dict[str, Any]],
    *,
    excluded: set[str],
    deleted: set[str],
    left: set[str] = frozenset(),
    later: Mapping[str, int] | None = None,
    note_drafts: list[dict[str, Any]],
    remediation_drafts: list[dict[str, Any]],
    offset: int | None,
    limit: int,
    query: str = "",
    around: str = "",
    sess_root: Path | str | None = None,
    explain_cwd: Path | str | None = None,
    live_compacts: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """Return a stream page with decorative compactions outside the paging and search counts.

    ``left`` names turns of versions that are not shown (``rewind.py``); ``later`` counts them per attempt.
    """
    hidden = deleted | left
    live_turns = [
        (tid, float(r.get("created_at") or 0.0), r)
        for r in records if (tid := str(r.get("turn_id") or r.get("event_id") or "")) and tid not in hidden
    ]
    turn_ids = {tid for tid, _, _ in live_turns}
    by_turn_notes: dict[str, list[dict[str, Any]]] = {}
    unattached: list[dict[str, Any]] = []
    for d in note_drafts:
        (by_turn_notes.setdefault(str(d.get("turn_id") or ""), []) if str(d.get("turn_id") or "") in turn_ids else unattached).append(d)
    unattached.sort(key=lambda d: float(d.get("created_at") or 0.0))

    slots: list[tuple[str, str, dict[str, Any]]] = []
    pending = 0
    for tid, created, rec in live_turns:
        while pending < len(unattached) and float(unattached[pending].get("created_at") or 0.0) < created:
            slots.append(("note", str(unattached[pending].get("turn_id") or ""), unattached[pending]))
            pending += 1
        slots.extend((("user", tid, rec), ("assistant", tid, rec)))
        slots.extend(("note", tid, d) for d in by_turn_notes.get(tid, ()))
    slots.extend(("note", str(d.get("turn_id") or ""), d) for d in unattached[pending:])

    total, limit = len(slots), max(1, min(int(limit or 30), 200))
    hits: list[dict[str, Any]] | None = None
    if needle := query.strip().lower():
        hits = []
        for idx in range(total - 1, -1, -1):
            kind, tid, item = slots[idx]
            if tid and tid in excluded:
                continue
            fields = _slot_search_fields(kind, tid, item, excluded)
            if fields is None or (pos := fields[2].lower().find(needle)) < 0:
                continue
            ev_id, role, text, ts, src_label = fields
            s0, s1 = max(0, pos - 40), min(len(text), pos + len(needle) + 80)
            hits.append({
                "event_id": ev_id, "turn_id": tid, "index": idx, "ts": ts, "role": role,
                "snippet": ("…" if s0 else "") + text[s0:s1] + ("…" if s1 < len(text) else ""),
                "source_label": src_label,
            })
            if len(hits) >= limit:
                break

    target = None
    if around:
        target = next((i for i, (k, t, it) in enumerate(slots)
                       if (str(it.get("event_id") or "") if k == "note" else f"{t}:{k}") == around), None)
        if target is None:
            target = next((i for i, (_, t, _) in enumerate(slots) if t == around), None)
    if target is not None:
        start = max(0, min(target - limit // 2, max(0, total - limit)))
    elif offset is not None:
        start = max(0, min(int(offset), total))
    else:
        start = max(0, total - limit)

    page_slots = slots[start : start + limit]
    page_tids = {tid for k, tid, _ in page_slots if k != "note"}
    remediations: dict[str, list[dict[str, Any]]] = {}
    for d in remediation_drafts:
        if (dtid := str(d.get("turn_id") or "")) in page_tids:
            remediations.setdefault(dtid, []).append(remediation_proposal(d))

    # Give each boundary a single owner (the next visible question, or the previous
    # answer for a terminal boundary). Decorative rows do not move existing offsets.
    before: dict[str, list[dict[str, Any]]] = {}
    after: dict[str, list[dict[str, Any]]] = {}
    seen: set[str] = set()
    turns_by_sid: dict[str, list[tuple[str, float, dict[str, Any]]]] = {}
    if sess_root and explain_cwd:
        for tid, ts, rec in live_turns:
            active = _active_attempt_of(rec)
            if sid := str(active.get("session_id") or "").strip():
                turns_by_sid.setdefault(sid, []).append((tid, ts, active))
        for sid, turns in turns_by_sid.items():
            if not any(tid in page_tids for tid, _, _ in turns):
                continue
            anchors, compacts = _compacts_for_session(sess_root, explain_cwd, sid)
            if not compacts:
                continue
            ordered = []
            for tid, ts, active in turns:
                pos = anchors.get(str(active.get("user_entry_uuid") or "").strip())
                if pos is None:
                    pos = anchors.get(str(active.get("assistant_entry_uuid") or "").strip())
                if pos is not None:
                    ordered.append((pos, tid, ts))
            if not ordered:
                continue
            ordered.sort()
            j = 0
            for uid, pos in compacts:
                if uid in seen:
                    continue
                seen.add(uid)
                while j < len(ordered) and ordered[j][0] < pos:
                    j += 1
                trailing = j == len(ordered)
                _, tid, ts = ordered[-1 if trailing else j]
                (after if trailing else before).setdefault(tid, []).append(_compact_event(uid, ts))

    created_by_turn = {tid: ts for tid, ts, _ in live_turns}
    unanchored = []
    for compact in live_compacts:
        uid, ts = compact["uuid"], compact["ts"]
        if uid in seen:
            continue
        tid = compact.get("anchor_turn_id")
        if tid in created_by_turn:
            placement = after if compact.get("after_turn") else before
            placement.setdefault(tid, []).append(_compact_event(uid, created_by_turn[tid]))
        elif not tid and live_turns:
            following = next(((t, created) for t, created, _ in live_turns if created > ts), None)
            last_tid, last_ts, _ = live_turns[-1]
            anchor, anchor_ts = following or (last_tid, last_ts)
            (before if following else after).setdefault(anchor, []).append(_compact_event(uid, anchor_ts))
        elif not total:
            unanchored.append(_compact_event(uid, ts))

    pairs: dict[str, list[dict[str, Any]]] = {}
    page: list[dict[str, Any]] = unanchored
    for kind, tid, item in page_slots:
        if kind == "note":
            page.append(note_event(item, excluded_turns=excluded))
            continue
        if tid not in pairs:
            pairs[tid] = turn_events(item, excluded=tid in excluded, proposals=remediations.get(tid, []),
                                     compact_before_override=True if tid in before else None, later=later)
        if kind == "user":
            page.extend(before.get(tid, ()))
            page.append(pairs[tid][0])
        else:
            page.append(pairs[tid][1])
            page.extend(after.get(tid, ()))
    return {
        "meta": {"eid": eid, "title": STREAM_TITLE if eid == "main" else eid, "message_count": total,
                 "native_turns_count": len(live_turns)},
        "events": page, "total": total, "native_turns_count": len(live_turns), "offset": start,
        "has_more_before": start > 0, "has_more_after": start + len(page_slots) < total, "hits": hits,
    }
