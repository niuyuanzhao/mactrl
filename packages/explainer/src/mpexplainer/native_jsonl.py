"""Native Claude Code JSONL projection and lossless context-session materialization.

Projects main-chain turns (including ``compact_boundary`` markers) from Claude Code
native ``<projects>/<encoded-cwd>/<sid>.jsonl`` files and materializes derived JSONL
sessions when turns are excluded, retried, or switched without mutating original logs.
"""

from __future__ import annotations

import collections
from collections.abc import Mapping
import copy
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any
import uuid

from mptranscripts.sessions import encode_project_dir

_MAX_TOOL_TEXT_CHARS = 12000
_PROJECT_CACHE_MAX = 64
_PROJECT_CACHE: collections.OrderedDict[tuple[str, int, int], dict[str, Any]] = collections.OrderedDict()
_PROJECT_CACHE_LOCK = threading.Lock()
_SUBAGENT_PATH_RE = re.compile(r"agent-([A-Za-z0-9_-]{3,48})\.jsonl")
_SUCCESS_ATTEMPT_STATUSES = frozenset({"done", "completed"})


def _clean_str(val: Any) -> str:
    return val if isinstance(val, str) else ""


def _is_compact_boundary(node: dict[str, Any]) -> bool:
    if not isinstance(node, dict):
        return False
    return node.get("type") == "compact_boundary" or (
        node.get("type") == "system" and node.get("subtype") == "compact_boundary"
    )


def _is_compact_question(q: str) -> bool:
    return bool(re.match(r"^/compact(?:\s|$)", _clean_str(q).strip(), re.I))


def session_jsonl_path(sess_root: Path | str, explain_cwd: Path | str, session_id: str) -> str:
    """Return the native Claude Code JSONL path for ``(explain_cwd, session_id)``."""
    sid = _clean_str(session_id).strip()
    if not sess_root or not explain_cwd or not sid or "/" in sid or "\\" in sid or ".." in sid:
        return ""
    encoded = encode_project_dir(os.path.realpath(os.fspath(explain_cwd)))
    return os.path.join(os.path.realpath(os.fspath(sess_root)), encoded, f"{sid}.jsonl")


def _decode_jsonl_line(raw: bytes) -> Any:
    try:
        return json.loads(raw.strip().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _parse_jsonl_nodes(jsonl_path: str) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], str, int, str]:
    """First pass: build a lightweight UUID/offset index skipping sidechain lines."""
    by_uuid: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    last_leaf_uuid = ""
    last_leaf_idx = -1
    session_id = ""
    if not jsonl_path or not os.path.isfile(jsonl_path):
        return by_uuid, rows, last_leaf_uuid, last_leaf_idx, session_id

    offset = 0
    with open(jsonl_path, "rb") as handle:
        for raw in handle:
            start = offset
            offset += len(raw)
            if not raw.strip():
                continue
            obj = _decode_jsonl_line(raw)
            if not isinstance(obj, dict) or obj.get("isSidechain") is True:
                continue
            if not session_id and isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
                session_id = obj["sessionId"]
            rtype = obj.get("type")
            leaf_seen = False
            if rtype == "last-prompt":
                lu = obj.get("leafUuid")
                if isinstance(lu, str) and lu.strip():
                    last_leaf_uuid = lu.strip()
                    leaf_seen = True
            elif isinstance(obj.get("last_leaf_uuid"), str) and obj["last_leaf_uuid"].strip():
                last_leaf_uuid = obj["last_leaf_uuid"].strip()
                leaf_seen = True
            raw_uid = obj.get("uuid")
            uid = raw_uid.strip() if isinstance(raw_uid, str) else ""
            if uid:
                slim: dict[str, Any] = {
                    "type": rtype,
                    "subtype": obj.get("subtype"),
                    "uuid": uid,
                    "parentUuid": obj.get("parentUuid"),
                    "logicalParentUuid": obj.get("logicalParentUuid"),
                    "_off": start,
                    "_len": len(raw),
                }
                rows.append(slim)
                by_uuid[uid] = slim
            if leaf_seen:
                last_leaf_idx = len(rows)
    return by_uuid, rows, last_leaf_uuid, last_leaf_idx, session_id


def _load_full_nodes(jsonl_path: str, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not nodes:
        return out
    try:
        handle = open(jsonl_path, "rb")
    except OSError:
        return [{} for _ in nodes]
    with handle:
        for node in nodes:
            full: dict[str, Any] = {}
            off, length = node.get("_off"), node.get("_len")
            if isinstance(off, int) and isinstance(length, int) and length > 0:
                handle.seek(off)
                obj = _decode_jsonl_line(handle.read(length))
                obj_uid = obj.get("uuid") if isinstance(obj, dict) else None
                if isinstance(obj_uid, str) and obj_uid.strip() == node.get("uuid"):
                    full = obj
            out.append(full)
    return out


def _parent_step(node: dict[str, Any]) -> str:
    parent = node.get("parentUuid")
    if isinstance(parent, str) and parent.strip():
        return parent.strip()
    if _is_compact_boundary(node):
        logical = node.get("logicalParentUuid")
        if isinstance(logical, str) and logical.strip():
            return logical.strip()
    return ""


def _has_ancestor(by_uuid: dict[str, dict[str, Any]], start_uuid: str, target_uuid: str) -> bool:
    seen: set[str] = set()
    cur = start_uuid
    while cur and cur not in seen:
        if cur == target_uuid:
            return True
        node = by_uuid.get(cur)
        if node is None:
            return False
        seen.add(cur)
        cur = _parent_step(node)
    return False


def _walk_ancestor_chain(by_uuid: dict[str, dict[str, Any]], leaf_uuid: str) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur_uid = leaf_uuid
    while cur_uid and cur_uid not in seen:
        node = by_uuid.get(cur_uid)
        if node is None:
            break
        seen.add(cur_uid)
        chain.append(node)
        cur_uid = _parent_step(node)
    chain.reverse()
    return chain


def _extract_entry_blocks(row: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    msg = row.get("message") if isinstance(row.get("message"), dict) else {}
    content = msg.get("content")
    blocks: list[dict[str, Any]] = []
    has_tool_result = False
    has_non_tool = False

    if isinstance(content, str):
        if content.strip():
            blocks.append({"type": "text", "text": content})
            has_non_tool = True
    elif isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            bt = item.get("type")
            if bt == "text":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    blocks.append({"type": "text", "text": txt})
                    has_non_tool = True
            elif bt == "thinking":
                th = item.get("thinking")
                if not isinstance(th, str):
                    th = item.get("text")
                if isinstance(th, str) and th.strip():
                    blocks.append({"type": "thinking", "text": th, "chars": len(th)})
                    has_non_tool = True
            elif bt == "tool_use":
                blocks.append({
                    "type": "tool_use",
                    "id": _clean_str(item.get("id")),
                    "name": _clean_str(item.get("name")),
                    "input": item.get("input") if isinstance(item.get("input"), dict) else {},
                })
                has_non_tool = True
            elif bt == "tool_result":
                has_tool_result = True
                rc = item.get("content")
                texts: list[str] = []
                if isinstance(rc, str):
                    texts.append(rc)
                elif isinstance(rc, list):
                    for sub in rc:
                        if isinstance(sub, dict) and sub.get("type") == "text" and isinstance(sub.get("text"), str):
                            texts.append(sub["text"])
                joined = "\n".join(texts)
                if len(joined) > _MAX_TOOL_TEXT_CHARS:
                    joined = joined[:_MAX_TOOL_TEXT_CHARS] + "\n…[truncated]"
                blocks.append({
                    "type": "tool_result",
                    "tool_use_id": _clean_str(item.get("tool_use_id")),
                    "is_error": bool(item.get("is_error")),
                    "text": joined,
                })
    return blocks, (has_tool_result and not has_non_tool)


def _merge_usage(dst: dict[str, int], raw_usage: Any) -> None:
    if not isinstance(raw_usage, dict):
        return
    for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        val = raw_usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            dst[key] = int(dst.get(key, 0)) + val


def _main_leaf_uuid(
    by_uuid: dict[str, dict[str, Any]], rows: list[dict[str, Any]], last_leaf_uuid: str, last_leaf_idx: int,
) -> str:
    leaf = last_leaf_uuid if last_leaf_uuid in by_uuid else ""
    candidates = rows[last_leaf_idx:] if leaf and last_leaf_idx >= 0 else rows
    for row in reversed(candidates):
        if row["type"] in ("user", "assistant") or _is_compact_boundary(row):
            uid = row["uuid"]
            if not leaf or _has_ancestor(by_uuid, uid, leaf):
                return uid
    # A last-prompt hint can still point at the answer preceding a terminal cut.
    for idx in range(last_leaf_idx - 1, -1, -1):
        row = rows[idx]
        if row["uuid"] == leaf:
            break
        if _is_compact_boundary(row) and _has_ancestor(by_uuid, row["uuid"], leaf):
            return row["uuid"]
    return leaf


def _context_input_usage(raw_usage: Any) -> dict[str, int]:
    if not isinstance(raw_usage, Mapping):
        return {}
    return {
        key: value for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        if type(value := raw_usage.get(key)) is int and value >= 0
    }


@lru_cache(maxsize=_PROJECT_CACHE_MAX)
def _latest_context_tokens_cached(jsonl_path: str, stamp: tuple[int, int], up_to_uuid: str) -> int:
    by_uuid, rows, last_leaf_uuid, last_leaf_idx, _ = _parse_jsonl_nodes(jsonl_path)
    leaf = up_to_uuid or _main_leaf_uuid(by_uuid, rows, last_leaf_uuid, last_leaf_idx)
    for row in reversed(_walk_ancestor_chain(by_uuid, leaf)):
        if _is_compact_boundary(row):
            break
        if row["type"] == "assistant":
            node, = _load_full_nodes(jsonl_path, [row])
            msg = node.get("message")
            usage = msg.get("usage") if isinstance(msg, dict) else None
            return sum(_context_input_usage(usage if isinstance(usage, dict) else node.get("usage")).values())
    return 0


def latest_context_tokens(jsonl_path: Path, *, up_to_uuid: str = "") -> int:
    """Return the last main-chain assistant call's input usage after compaction, optionally at an anchor."""
    try:
        st = jsonl_path.stat()
        return _latest_context_tokens_cached(os.path.realpath(jsonl_path), (st.st_mtime_ns, st.st_size), up_to_uuid)
    except OSError:
        return 0


def _project_native_uncached(jsonl_path: str) -> dict[str, Any]:
    by_uuid, rows, last_leaf_uuid, last_leaf_idx, session_id = _parse_jsonl_nodes(jsonl_path)
    if not session_id and jsonl_path:
        session_id = os.path.splitext(os.path.basename(jsonl_path))[0]

    leaf_uuid = _main_leaf_uuid(by_uuid, rows, last_leaf_uuid, last_leaf_idx)
    chain = _walk_ancestor_chain(by_uuid, leaf_uuid)
    turns: list[dict[str, Any]] = []
    compact_boundaries: list[str] = []
    cur_turn: dict[str, Any] | None = None
    cur_seen_msg_ids: set[str] = set()
    compact_positions: list[tuple[str, int]] = []
    before_answer: list[int] = []
    pending_compact_before = False

    for node in _load_full_nodes(jsonl_path, chain):
        if _is_compact_boundary(node):
            cb_uid = _clean_str(node.get("uuid")).strip()
            if cb_uid:
                compact_boundaries.append(cb_uid)
                if cur_turn is not None and not cur_turn["assistant_blocks"]:
                    before_answer.append(len(compact_positions))
                compact_positions.append((cb_uid, len(turns)))
            pending_compact_before = True
            continue
        rtype = node.get("type")
        if rtype not in ("user", "assistant"):
            continue
        if node.get("isCompactSummary") is True or node.get("isMeta") is True:
            continue
        blocks, is_tool_result_only = _extract_entry_blocks(node)
        if not blocks:
            continue
        uid = _clean_str(node.get("uuid")).strip()
        puid = _clean_str(node.get("parentUuid")).strip()
        ts = _clean_str(node.get("timestamp"))
        msg = node.get("message") if isinstance(node.get("message"), dict) else {}

        if rtype == "user":
            if is_tool_result_only:
                if cur_turn is not None:
                    cur_turn["assistant_blocks"].extend(blocks)
                    if ts:
                        cur_turn["ts"] = ts
                continue
            tr_blocks = [b for b in blocks if b.get("type") == "tool_result"]
            user_blocks = [b for b in blocks if b.get("type") != "tool_result"]
            if tr_blocks and cur_turn is not None:
                cur_turn["assistant_blocks"].extend(tr_blocks)
            if not user_blocks:
                continue
            cur_turn = {
                "user_uuid": uid,
                "parent_uuid": puid,
                "assistant_uuid": "",
                "assistant_uuids": [],
                "ts": ts,
                "model": "",
                "usage": {},
                "user_blocks": user_blocks,
                "assistant_blocks": [],
                "compact_before": pending_compact_before,
            }
            pending_compact_before = False
            before_answer.clear()
            cur_seen_msg_ids = set()
            turns.append(cur_turn)
        else:
            if cur_turn is None:
                cur_turn = {
                    "user_uuid": "",
                    "parent_uuid": puid,
                    "assistant_uuid": "",
                    "assistant_uuids": [],
                    "ts": ts,
                    "model": "",
                    "usage": {},
                    "user_blocks": [],
                    "assistant_blocks": [],
                    "compact_before": pending_compact_before,
                }
                pending_compact_before = False
                cur_seen_msg_ids = set()
                turns.append(cur_turn)
            if before_answer:
                # Automatic compaction can happen after the native user row, before its answer.
                for index in before_answer:
                    cut, position = compact_positions[index]
                    compact_positions[index] = (cut, position - 1)
                cur_turn["compact_before"] = True
                pending_compact_before = False
                before_answer.clear()
            if uid:
                cur_turn["assistant_uuid"] = uid
                if uid not in cur_turn["assistant_uuids"]:
                    cur_turn["assistant_uuids"].append(uid)
            if ts:
                cur_turn["ts"] = ts
            model = _clean_str(msg.get("model") or node.get("model"))
            if model:
                cur_turn["model"] = model
            cur_turn["assistant_blocks"].extend(blocks)
            raw_usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else node.get("usage")
            mid = _clean_str(msg.get("id")).strip()
            if isinstance(raw_usage, dict):
                if not mid or mid not in cur_seen_msg_ids:
                    _merge_usage(cur_turn["usage"], raw_usage)
                    if mid:
                        cur_seen_msg_ids.add(mid)

    return {
        "path": jsonl_path,
        "session_id": session_id,
        "leaf_uuid": leaf_uuid,
        "compact_boundaries": compact_boundaries,
        "compact_positions": compact_positions,
        "turns": turns,
    }


def project_native_jsonl(jsonl_path: Path | str) -> dict[str, Any]:
    """Project the native main chain, with cuts indexed before a turn or at ``len(turns)``."""
    path_str = os.fspath(jsonl_path)
    try:
        st = os.stat(path_str)
    except OSError:
        return _project_native_uncached(path_str)
    key = (os.path.realpath(path_str), st.st_mtime_ns, st.st_size)
    with _PROJECT_CACHE_LOCK:
        hit = _PROJECT_CACHE.get(key)
        if hit is not None:
            _PROJECT_CACHE.move_to_end(key)
    if hit is None:
        hit = _project_native_uncached(path_str)
        with _PROJECT_CACHE_LOCK:
            _PROJECT_CACHE[key] = hit
            _PROJECT_CACHE.move_to_end(key)
            while len(_PROJECT_CACHE) > _PROJECT_CACHE_MAX:
                _PROJECT_CACHE.popitem(last=False)
    return copy.deepcopy(hit)


def _collect_agent_ids(obj: Any, out: list[str], seen: set[str], depth: int = 0) -> None:
    if depth > 10:
        return
    if isinstance(obj, str):
        for match in _SUBAGENT_PATH_RE.finditer(obj):
            aid = match.group(1).strip()
            if aid and aid not in seen:
                seen.add(aid)
                out.append(aid)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("agentId", "agent_id") and isinstance(v, str) and v.strip():
                aid = v.strip()
                if aid not in seen:
                    seen.add(aid)
                    out.append(aid)
            else:
                _collect_agent_ids(v, out, seen, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_agent_ids(item, out, seen, depth + 1)


def _strip_compact_blocks(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    in_compact = False
    bridge_parent: str | None = None
    need_rebridge = False
    for node in nodes:
        if _is_compact_boundary(node):
            if not in_compact:
                bridge_parent = out[-1]["uuid"] if out else None
            in_compact = True
            need_rebridge = True
            continue
        if in_compact:
            rtype = node.get("type")
            if rtype == "attachment" or (
                rtype == "user" and (node.get("isCompactSummary") is True or node.get("isMeta") is True)
            ):
                continue
            in_compact = False
        nc = copy.deepcopy(node)
        if need_rebridge:
            nc["parentUuid"] = bridge_parent
            need_rebridge = False
        out.append(nc)
    return out


def extract_turn_jsonl_slice(
    jsonl_path: str,
    user_entry_uuid: str,
    assistant_entry_uuid: str,
    *,
    stop_uuids: set[str] | None = None,
    include_compact_prefix: bool = True,
    is_compact_turn: bool = False,
    parsed_cache: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Extract one completed turn's node slice (root-to-leaf) from a native JSONL file."""
    if not jsonl_path or not os.path.isfile(jsonl_path):
        return [], False
    u_uid = _clean_str(user_entry_uuid).strip()
    a_uid = _clean_str(assistant_entry_uuid).strip()
    if not u_uid and not a_uid:
        return [], False
    if parsed_cache is not None and jsonl_path in parsed_cache:
        by_uuid = parsed_cache[jsonl_path]
    else:
        by_uuid, _, _, _, _ = _parse_jsonl_nodes(jsonl_path)
        if parsed_cache is not None:
            parsed_cache[jsonl_path] = by_uuid
    if not by_uuid:
        return [], False

    stops = stop_uuids or set()
    slim_chain: list[dict[str, Any]] = []
    if a_uid and a_uid in by_uuid:
        if u_uid and u_uid in by_uuid and _has_ancestor(by_uuid, a_uid, u_uid):
            cur = a_uid
            seen: set[str] = set()
            reached_u = False
            while cur and cur not in seen:
                node = by_uuid.get(cur)
                if node is None:
                    break
                seen.add(cur)
                slim_chain.append(node)
                if cur == u_uid:
                    reached_u = True
                    break
                cur = _parent_step(node)
            start_node = by_uuid.get(u_uid) if reached_u else None
            if include_compact_prefix and start_node is not None:
                prefix: list[dict[str, Any]] = []
                p_raw = start_node.get("parentUuid")
                p_cur = p_raw.strip() if isinstance(p_raw, str) and p_raw.strip() else ""
                p_seen = set(seen)
                found_cb = False
                for _ in range(16):
                    if not p_cur or p_cur in p_seen or p_cur in stops:
                        break
                    pnode = by_uuid.get(p_cur)
                    if pnode is None:
                        break
                    p_seen.add(p_cur)
                    if _is_compact_boundary(pnode):
                        prefix.append(pnode)
                        found_cb = True
                        break
                    if pnode.get("type") == "attachment":
                        prefix.append(pnode)
                    elif pnode.get("type") == "user":
                        full_p = _load_full_nodes(jsonl_path, [pnode])[0]
                        if full_p.get("isCompactSummary") is True or full_p.get("isMeta") is True:
                            prefix.append(pnode)
                        else:
                            break
                    else:
                        break
                    np_raw = pnode.get("parentUuid")
                    p_cur = np_raw.strip() if isinstance(np_raw, str) and np_raw.strip() else ""
                if found_cb and prefix:
                    slim_chain.extend(prefix)
        else:
            cur = a_uid
            seen = set()
            while cur and cur not in seen:
                if cur != a_uid and cur in stops:
                    break
                node = by_uuid.get(cur)
                if node is None:
                    break
                seen.add(cur)
                slim_chain.append(node)
                if node.get("type") == "user":
                    full_n = _load_full_nodes(jsonl_path, [node])[0]
                    if full_n.get("isCompactSummary") is not True and full_n.get("isMeta") is not True:
                        _, is_tr = _extract_entry_blocks(full_n)
                        if not is_tr:
                            break
                cur = _parent_step(node)
    elif u_uid and u_uid in by_uuid:
        start_uid = u_uid
        u_full = _load_full_nodes(jsonl_path, [by_uuid[u_uid]])[0]
        u_msg = u_full.get("message") if isinstance(u_full.get("message"), dict) else {}
        u_content = u_msg.get("content")
        u_is_compact_cmd = is_compact_turn or (isinstance(u_content, str) and "<command-name>/compact" in u_content)
        if u_is_compact_cmd:
            for cand_uid, cand_node in by_uuid.items():
                if cand_uid in stops or cand_uid == u_uid:
                    continue
                if cand_node.get("parentUuid") == u_uid and cand_node.get("type") == "user":
                    full_child = _load_full_nodes(jsonl_path, [cand_node])[0]
                    msg_c = full_child.get("message") if isinstance(full_child.get("message"), dict) else {}
                    c_val = msg_c.get("content")
                    if isinstance(c_val, str) and c_val.lstrip().startswith("<local-command-stdout>"):
                        start_uid = cand_uid
                        break
        cand: list[dict[str, Any]] = []
        cur = start_uid
        seen = set()
        hit_cb = False
        for _ in range(24):
            if not cur or cur in seen or (cur != start_uid and cur in stops):
                break
            node = by_uuid.get(cur)
            if node is None:
                break
            seen.add(cur)
            cand.append(node)
            if _is_compact_boundary(node):
                hit_cb = True
                break
            p = node.get("parentUuid")
            cur = p.strip() if isinstance(p, str) and p.strip() else ""
        if not hit_cb:
            return [], False
        if not include_compact_prefix:
            return [], True
        slim_chain = cand
    else:
        return [], False

    slim_chain.reverse()
    full_nodes = [n for n in _load_full_nodes(jsonl_path, slim_chain) if isinstance(n, dict) and n.get("uuid")]
    if not include_compact_prefix and any(_is_compact_boundary(n) for n in full_nodes):
        full_nodes = _strip_compact_blocks(full_nodes)
    return full_nodes, False


def materialize_session_from_slices(
    proj_dir: str,
    slices: list[tuple[str, list[dict[str, Any]]]],
) -> tuple[str, str]:
    """Splice extracted turn slices into a new derived JSONL file without mutating source logs."""
    new_sid = str(uuid.uuid4())
    os.makedirs(proj_dir, mode=0o700, exist_ok=True)
    dst_jsonl = os.path.join(proj_dir, f"{new_sid}.jsonl")

    out_rows: list[dict[str, Any]] = []
    prev_new_uuid: str | None = None
    subagent_refs: list[tuple[str, list[str]]] = []

    for src_jsonl, raw_nodes in slices:
        nodes = [n for n in raw_nodes if isinstance(n, dict) and _clean_str(n.get("uuid")).strip()]
        if not nodes:
            continue
        remap: dict[str, str] = {}
        for n in nodes:
            old_u = _clean_str(n.get("uuid")).strip()
            if old_u and old_u not in remap:
                remap[old_u] = str(uuid.uuid4())
        aids: list[str] = []
        seen_aids: set[str] = set()
        for n in nodes:
            _collect_agent_ids(n, aids, seen_aids)
        if aids and src_jsonl:
            subagent_refs.append((src_jsonl, aids))

        for idx, node in enumerate(nodes):
            nc = copy.deepcopy(node)
            nc["sessionId"] = new_sid
            old_u = _clean_str(nc.get("uuid")).strip()
            if old_u in remap:
                nc["uuid"] = remap[old_u]
            if idx == 0:
                if _is_compact_boundary(nc):
                    nc["parentUuid"] = None
                    if prev_new_uuid is not None:
                        nc["logicalParentUuid"] = prev_new_uuid
                    else:
                        nc.pop("logicalParentUuid", None)
                else:
                    nc["parentUuid"] = prev_new_uuid
                    lpu = _clean_str(nc.get("logicalParentUuid")).strip()
                    if lpu and lpu in remap:
                        nc["logicalParentUuid"] = remap[lpu]
                    else:
                        nc.pop("logicalParentUuid", None)
            else:
                if _is_compact_boundary(nc):
                    nc["parentUuid"] = None
                    lpu = _clean_str(nc.get("logicalParentUuid")).strip()
                    if lpu and lpu in remap:
                        nc["logicalParentUuid"] = remap[lpu]
                    elif out_rows:
                        nc["logicalParentUuid"] = out_rows[-1]["uuid"]
                    else:
                        nc.pop("logicalParentUuid", None)
                else:
                    pu = _clean_str(nc.get("parentUuid")).strip()
                    if pu and pu in remap:
                        nc["parentUuid"] = remap[pu]
                    else:
                        nc["parentUuid"] = out_rows[-1]["uuid"] if out_rows else prev_new_uuid
                    lpu = _clean_str(nc.get("logicalParentUuid")).strip()
                    if lpu and lpu in remap:
                        nc["logicalParentUuid"] = remap[lpu]
                    else:
                        nc.pop("logicalParentUuid", None)
            stau = _clean_str(nc.get("sourceToolAssistantUUID")).strip()
            if stau and stau in remap:
                nc["sourceToolAssistantUUID"] = remap[stau]
            else:
                nc.pop("sourceToolAssistantUUID", None)
            out_rows.append(nc)
        if out_rows:
            prev_new_uuid = out_rows[-1]["uuid"]

    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-ctx-", dir=proj_dir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for row in out_rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp_path, dst_jsonl)
        os.chmod(dst_jsonl, 0o600)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    dst_sub_dir = os.path.join(proj_dir, new_sid, "subagents")
    for src_jsonl, aids in subagent_refs:
        src_dir = os.path.dirname(os.path.abspath(src_jsonl))
        src_sid = os.path.splitext(os.path.basename(src_jsonl))[0]
        src_sub_dir = os.path.join(src_dir, src_sid, "subagents")
        if not os.path.isdir(src_sub_dir):
            continue
        for aid in aids:
            src_a = os.path.join(src_sub_dir, f"agent-{aid}.jsonl")
            if not os.path.isfile(src_a):
                continue
            dst_a = os.path.join(dst_sub_dir, f"agent-{aid}.jsonl")
            if os.path.exists(dst_a):
                continue
            os.makedirs(dst_sub_dir, mode=0o755, exist_ok=True)
            shutil.copy2(src_a, dst_a)
            src_m = os.path.join(src_sub_dir, f"agent-{aid}.meta.json")
            dst_m = os.path.join(dst_sub_dir, f"agent-{aid}.meta.json")
            if os.path.isfile(src_m) and not os.path.exists(dst_m):
                shutil.copy2(src_m, dst_m)

    return new_sid, (prev_new_uuid or "")


def _active_attempt(record: dict[str, Any]) -> dict[str, Any] | None:
    attempts = record.get("attempts")
    if isinstance(attempts, list) and attempts:
        active_id = _clean_str(record.get("active_attempt_id") or record.get("attempt_id")).strip()
        for att in attempts:
            if isinstance(att, dict) and att.get("attempt_id") == active_id:
                return att
        return attempts[-1] if isinstance(attempts[-1], dict) else None
    if record.get("status") in _SUCCESS_ATTEMPT_STATUSES:
        return {
            "attempt_id": _clean_str(record.get("attempt_id")),
            "status": _clean_str(record.get("status")),
            "session_id": _clean_str(record.get("session_id")),
            "user_entry_uuid": _clean_str(record.get("user_entry_uuid")),
            "assistant_entry_uuid": _clean_str(record.get("assistant_entry_uuid")),
        }
    return None


def prepare_context_session(
    records: list[dict[str, Any]],
    *,
    excluded_turns: set[str],
    deleted_turns: set[str],
    runtime_state: dict[str, Any] | None,
    sess_root: Path | str | None,
    explain_cwd: Path | str | None,
    current_session_id: str = "",
    before_turn_id: str | None = None,
) -> dict[str, Any]:
    """Plan native Claude Code session reuse, fork, materialization, or fresh start.

    Mirrors legacy ``ExplainTurnStore.prepare_context_session``:
    - Fast path when ``current_session_id`` already matches the desired turn/attempt chain on disk;
    - Native ``--fork-session --resume-session-at`` path for retry when prior turns are contiguous on ``cur_sid``;
    - Materialized derived JSONL path when turns were excluded, switched, or span sessions;
    - Fresh session path when no prior turns remain or no JSONL exists on disk.
    """
    rt_state = runtime_state if isinstance(runtime_state, dict) else {}
    all_turns: list[dict[str, Any]] = []
    all_eid_uuids: set[str] = set()
    for rec in records:
        tid = _clean_str(rec.get("turn_id") or rec.get("event_id")).strip()
        if not tid or tid in deleted_turns:
            continue
        for att in rec.get("attempts") or []:
            if isinstance(att, dict):
                for col in ("user_entry_uuid", "assistant_entry_uuid"):
                    u = _clean_str(att.get(col)).strip()
                    if u:
                        all_eid_uuids.add(u)
        if before_turn_id is not None and tid == before_turn_id:
            break
        all_turns.append({
            "turn_id": tid,
            "seq": int(rec.get("seq") or 0),
            "excluded": tid in excluded_turns,
            "active_attempt": _active_attempt(rec),
            "request_snapshot": rec.get("request_snapshot") if isinstance(rec.get("request_snapshot"), dict) else {},
        })

    desired_turns: list[dict[str, Any]] = []
    has_any_excluded = False
    has_any_failed = False
    for t in all_turns:
        if t["excluded"]:
            has_any_excluded = True
            continue
        att = t["active_attempt"]
        if att is None or _clean_str(att.get("status")).strip().lower() not in _SUCCESS_ATTEMPT_STATUSES:
            has_any_failed = True
            continue
        desired_turns.append(t)

    desired_pairs = [[t["turn_id"], _clean_str(t["active_attempt"].get("attempt_id")).strip()] for t in desired_turns]
    cur_sid = _clean_str(current_session_id).strip() or _clean_str(rt_state.get("active_session_id")).strip()
    cur_jsonl = session_jsonl_path(sess_root or "", explain_cwd or "", cur_sid) if (cur_sid and sess_root and explain_cwd) else ""
    cur_exists = bool(cur_jsonl and os.path.isfile(cur_jsonl))

    if not desired_turns:
        need_fresh = bool(cur_sid)
        return {
            "session_id": str(uuid.uuid4()) if need_fresh else "",
            "resume": False,
            "anchor_uuid": "",
            "context_turns": [],
            "materialized": False,
            "fresh_session": need_fresh,
            "can_native_fork": False,
        }

    # Fast path: live/persisted session already matches the desired turn/attempt chain on disk.
    if before_turn_id is None and cur_sid and cur_exists:
        recorded = rt_state.get("context_turns")
        dirty = bool(rt_state.get("context_dirty"))
        fast_ok = False
        if recorded is not None and not dirty and rt_state.get("active_session_id") == cur_sid and recorded == desired_pairs:
            fast_ok = True
        elif (
            recorded is None
            and not dirty
            and not has_any_excluded
            and not has_any_failed
            and all(_clean_str(t["active_attempt"].get("session_id")).strip() == cur_sid for t in desired_turns)
        ):
            fast_ok = True
        if fast_ok:
            last_att = desired_turns[-1]["active_attempt"]
            anchor = _clean_str(last_att.get("assistant_entry_uuid") or last_att.get("user_entry_uuid")).strip()
            return {
                "session_id": cur_sid,
                "resume": True,
                "anchor_uuid": anchor,
                "context_turns": desired_pairs,
                "materialized": False,
                "fresh_session": False,
                "can_native_fork": True,
            }

    parsed_cache: dict[str, dict[str, dict[str, Any]]] = {}

    # Retry fast path: contiguous prior turns on cur_sid with anchor UUID present on disk -> --fork-session.
    if (
        before_turn_id is not None
        and cur_sid
        and cur_exists
        and not has_any_excluded
        and not has_any_failed
        and all(_clean_str(t["active_attempt"].get("session_id")).strip() == cur_sid for t in desired_turns)
        and all(t["active_attempt"].get("context_before") in (None, desired_pairs[:i]) for i, t in enumerate(desired_turns))
    ):
        last_att = desired_turns[-1]["active_attempt"]
        anchor = _clean_str(last_att.get("assistant_entry_uuid")).strip()
        if anchor:
            by_u, _, _, _, _ = _parse_jsonl_nodes(cur_jsonl)
            parsed_cache[cur_jsonl] = by_u
            if anchor in by_u:
                return {
                    "session_id": cur_sid,
                    "resume": True,
                    "anchor_uuid": anchor,
                    "context_turns": desired_pairs,
                    "materialized": False,
                    "fresh_session": False,
                    "can_native_fork": True,
                }

    # Materialize derived session from per-turn native JSONL slices.
    extracted: list[tuple[str, list[dict[str, Any]]]] = []
    accounted_pairs: list[list[str]] = []
    skipped_stale_compact = False
    if sess_root and explain_cwd:
        for idx, t in enumerate(desired_turns):
            att = t["active_attempt"]
            pair = [t["turn_id"], _clean_str(att.get("attempt_id")).strip()]
            src_sid = _clean_str(att.get("session_id")).strip()
            if not src_sid:
                continue
            src_jp = session_jsonl_path(sess_root, explain_cwd, src_sid)
            if not src_jp or not os.path.isfile(src_jp):
                continue
            u_uid = _clean_str(att.get("user_entry_uuid")).strip()
            a_uid = _clean_str(att.get("assistant_entry_uuid")).strip()
            desired_prefix = desired_pairs[:idx]
            recorded_before = att.get("context_before")
            if recorded_before is not None:
                prefix_valid = recorded_before == desired_prefix
            else:
                prefix_valid = not any(
                    (
                        pt["excluded"]
                        or pt["active_attempt"] is None
                        or _clean_str(pt["active_attempt"].get("status")).strip().lower() not in _SUCCESS_ATTEMPT_STATUSES
                        or _clean_str(pt["active_attempt"].get("session_id")).strip() != src_sid
                    )
                    for pt in all_turns
                    if pt["seq"] < t["seq"]
                )
            stops = all_eid_uuids - {x for x in (u_uid, a_uid) if x}
            is_cmp_turn = _is_compact_question((t.get("request_snapshot") or {}).get("question", ""))
            sl, was_stale_compact = extract_turn_jsonl_slice(
                src_jp,
                u_uid,
                a_uid,
                stop_uuids=stops,
                include_compact_prefix=prefix_valid,
                is_compact_turn=is_cmp_turn,
                parsed_cache=parsed_cache,
            )
            if sl:
                extracted.append((src_jp, sl))
                accounted_pairs.append(pair)
            elif was_stale_compact:
                accounted_pairs.append(pair)
                skipped_stale_compact = True

    if extracted:
        proj_dir = os.path.dirname(os.path.abspath(extracted[-1][0]))
        new_sid, tip_uuid = materialize_session_from_slices(proj_dir, extracted)
        return {
            "session_id": new_sid,
            "resume": True,
            "anchor_uuid": tip_uuid,
            "context_turns": accounted_pairs,
            "materialized": True,
            "fresh_session": False,
            "can_native_fork": False,
        }

    if skipped_stale_compact:
        need_fresh = bool(cur_sid)
        return {
            "session_id": str(uuid.uuid4()) if need_fresh else "",
            "resume": False,
            "anchor_uuid": "",
            "context_turns": accounted_pairs,
            "materialized": False,
            "fresh_session": need_fresh,
            "can_native_fork": False,
        }

    if has_any_excluded or has_any_failed:
        need_fresh = bool(cur_sid)
        return {
            "session_id": str(uuid.uuid4()) if need_fresh else "",
            "resume": False,
            "anchor_uuid": "",
            "context_turns": [],
            "materialized": False,
            "fresh_session": need_fresh,
            "can_native_fork": False,
        }
    return {
        "session_id": cur_sid,
        "resume": False,
        "anchor_uuid": "",
        "context_turns": [],
        "materialized": False,
        "fresh_session": False,
        "can_native_fork": False,
    }
