"""Project explain turns, attempts and draft cards into the legacy unified stream wire shape.

Each turn becomes a ``{turn}:user`` and a ``{turn}:assistant`` event sharing the turn's
common fields (snapshot, attempts metadata, active version, exclusion); remediation drafts
ride on the assistant event's ``proposals``; note drafts become ``note_proposal`` events
placed right after their turn (unattached ones by creation time).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from mpexplainer.native_jsonl import project_native_jsonl, session_jsonl_path

FAILED_ATTEMPT_STATUSES = frozenset({"failed", "error", "canceled", "cancelled"})
STREAM_TITLE = "Explanation stream"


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
        "attempts_meta": [_attempt_meta(a) for a in attempts],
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


def project_stream(
    eid: str,
    records: list[dict[str, Any]],
    *,
    excluded: set[str],
    deleted: set[str],
    note_drafts: list[dict[str, Any]],
    remediation_drafts: list[dict[str, Any]],
    offset: int | None,
    limit: int,
    query: str = "",
    around: str = "",
    sess_root: Path | str | None = None,
    explain_cwd: Path | str | None = None,
) -> dict[str, Any]:
    """Return the legacy ``load_unified_stream`` payload (without ``runtime``/``runtime_state``)."""
    remediations: dict[str, list[dict[str, Any]]] = {}
    for draft in remediation_drafts:
        remediations.setdefault(str(draft.get("turn_id") or ""), []).append(remediation_proposal(draft))
    projected_compact_by_sid: dict[str, set[str]] = {}
    if sess_root and explain_cwd:
        seen_sids: set[str] = set()
        for rec in records:
            for att in attempts_of(rec):
                sid = str(att.get("session_id") or "").strip()
                if sid and sid not in seen_sids:
                    seen_sids.add(sid)
                    jp = session_jsonl_path(sess_root, explain_cwd, sid)
                    if jp:
                        proj = project_native_jsonl(jp)
                        compact_uuids = {
                            str(t.get("user_uuid") or "").strip()
                            for t in proj.get("turns") or []
                            if t.get("compact_before") and str(t.get("user_uuid") or "").strip()
                        }
                        compact_uuids.update(
                            str(t.get("assistant_uuid") or "").strip()
                            for t in proj.get("turns") or []
                            if t.get("compact_before") and str(t.get("assistant_uuid") or "").strip()
                        )
                        if compact_uuids:
                            projected_compact_by_sid[sid] = compact_uuids
    groups: list[tuple[str, float, list[dict[str, Any]]]] = []
    native_turns = 0
    for record in records:
        tid = str(record.get("turn_id") or record.get("event_id") or "")
        if not tid or tid in deleted:
            continue
        native_turns += 1
        attempts = attempts_of(record)
        active_id = str(record.get("active_attempt_id") or record.get("attempt_id") or "")
        active = next((a for a in attempts if a.get("attempt_id") == active_id), attempts[-1])
        compact_override: bool | None = None
        sid = str(active.get("session_id") or "").strip()
        if sid and sid in projected_compact_by_sid:
            u_uid = str(active.get("user_entry_uuid") or "").strip()
            a_uid = str(active.get("assistant_entry_uuid") or "").strip()
            if (u_uid and u_uid in projected_compact_by_sid[sid]) or (a_uid and a_uid in projected_compact_by_sid[sid]):
                compact_override = True
        groups.append((tid, float(record.get("created_at") or 0.0),
                       turn_events(record, excluded=tid in excluded, proposals=remediations.get(tid, []),
                                   compact_before_override=compact_override)))
    notes = [note_event(d, excluded_turns=excluded) for d in note_drafts]
    turn_ids = {tid for tid, _, _ in groups}
    by_turn: dict[str, list[dict[str, Any]]] = {}
    unattached = sorted((n for n in notes if n["turn_id"] not in turn_ids), key=lambda n: n["ts"])
    for note in notes:
        if note["turn_id"] in turn_ids:
            by_turn.setdefault(note["turn_id"], []).append(note)
    events: list[dict[str, Any]] = []
    pending = 0
    for tid, created, pair in groups:
        while pending < len(unattached) and unattached[pending]["ts"] < created:
            events.append(unattached[pending])
            pending += 1
        events.extend(pair)
        events.extend(by_turn.get(tid, []))
    events.extend(unattached[pending:])
    total = len(events)
    limit = max(1, min(int(limit or 30), 200))
    hits: list[dict[str, Any]] | None = None
    needle = query.strip().lower()
    if needle:
        hits = []
        for index in range(total - 1, -1, -1):
            event = events[index]
            if event.get("excluded"):
                continue
            if event["role"] == "note_proposal":
                draft = event.get("draft") or {}
                text = "\n".join(str(draft.get(k) or "") for k in ("title", "rel_path", "summary", "content"))
            else:
                parts = [_search_text(event.get("blocks") or [])]
                if event["role"] == "user":
                    snap = event["request_snapshot"]
                    parts += [snap[k] for k in ("question", "quoted_claim", "selected_text", "source_label") if snap[k]]
                parts.append(str(event.get("error_text") or ""))
                text = "\n".join(p for p in parts if p)
            position = text.lower().find(needle)
            if position < 0:
                continue
            start, end = max(0, position - 40), min(len(text), position + len(needle) + 80)
            hits.append({
                "event_id": event["id"], "turn_id": event.get("turn_id", ""), "index": index, "ts": event.get("ts"),
                "role": event["role"],
                "snippet": ("…" if start else "") + text[start:end] + ("…" if end < len(text) else ""),
                "source_label": str(event.get("source_label") or ""),
            })
            if len(hits) >= limit:
                break
    target = None
    if around:
        target = next((i for i, e in enumerate(events) if e["id"] == around), None)
        if target is None:
            target = next((i for i, e in enumerate(events) if e.get("turn_id") == around), None)
    if target is not None:
        start = max(0, min(target - limit // 2, max(0, total - limit)))
    elif offset is not None:
        start = max(0, min(int(offset), total))
    else:
        start = max(0, total - limit)
    page = events[start : start + limit]
    return {
        "meta": {"eid": eid, "title": STREAM_TITLE if eid == "main" else eid, "message_count": total,
                 "native_turns_count": native_turns},
        "events": page,
        "total": total,
        "native_turns_count": native_turns,
        "offset": start,
        "has_more_before": start > 0,
        "has_more_after": start + len(page) < total,
        "hits": hits,
    }
