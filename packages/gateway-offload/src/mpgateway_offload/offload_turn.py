"""Observable turn structure for next-response routing, and token-budget elision of the history.

HTTP messages do not expose trusted human-vs-synthetic identity or internal completion state. This
module labels wire structure only and never assigns task difficulty.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Sequence
from typing import Any

from mpcore.batch_queue import disjoint_groups

from .offload_eval import Invalid, blocks, encoded, validate_request
from .prep_pool import remaining

VERSION = "wire-turn-v4"
ELISION = "[elided %d chars — not visible to you; do not cite this message]"
_WRAPPED: dict[tuple[str, str], re.Pattern[str]] = {}


def _outer_text(message: dict[str, Any], index: int) -> list[dict[str, str]]:
    content = message.get("content")
    if isinstance(content, str):
        return [{"ref": f"/messages/{index}/content", "text": content}] if content.strip() else []
    return [{"ref": f"/messages/{index}/content/{j}/text", "text": block["text"]}
            for j, block in enumerate(blocks(content))
            if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip()]


def _is_wrapped_only(text: str, wrappers: Sequence[tuple[str, str]]) -> bool:
    """True when the text is nothing but client-injected wrapper blocks (an annotation, not a verdict)."""
    body = text.strip()
    for opening, closing in wrappers or ():
        pattern = _WRAPPED.get((opening, closing))
        if pattern is None:
            pattern = re.compile(r"\A(?:" + re.escape(opening) + r"[\s\S]*?" + re.escape(closing) + r"\s*)+\Z")
            _WRAPPED[(opening, closing)] = pattern
        if pattern.match(body):
            return True
    return False


def locate_turn(request: dict[str, Any], *, injected_wrappers: Sequence[tuple[str, str]] = ()) -> dict[str, Any]:
    """Mark the latest outer user-text group or the linked tool-result suffix as the current turn.

    Nested tool-result text is never promoted to a user instruction; trailing system/developer
    messages remain constraints. Wrapped text is annotated as injected context and still kept as
    current text.
    """
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise Invalid("missing_messages")
    last_assistant = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
    user_text: list[dict[str, Any]] = []
    constraints: list[str] = []
    calls: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    injected: list[dict[str, Any]] = []
    ambiguous: list[str] = []
    for index, message in enumerate(messages):
        role = message.get("role")
        ref = f"/messages/{index}"
        if role in {"system", "developer"}:
            constraints.append(ref + "/content")
        if role == "user":
            entries = _outer_text(message, index)
            if entries:
                wrapped = [e["ref"] for e in entries if _is_wrapped_only(e["text"], injected_wrappers)]
                if wrapped:
                    injected.append({"message_index": index, "refs": wrapped})
                user_text.append({"message_index": index, "entries": entries})
        for j, block in enumerate(blocks(message.get("content"))):
            bpath = ref + f"/content/{j}"
            kind = block.get("type")
            if role == "assistant" and kind == "tool_use":
                tid = block.get("id")
                if not isinstance(tid, str) or not tid or tid in calls:
                    ambiguous.append("invalid_or_duplicate_tool_id")
                    continue
                calls[tid] = {"id": tid, "name": block.get("name"), "call_ref": bpath,
                              "message_index": index, "result_ref": None}
            elif role == "user" and kind == "tool_result":
                tid = block.get("tool_use_id")
                call = calls.get(tid) if isinstance(tid, str) else None
                if call is None or call["result_ref"] is not None:
                    ambiguous.append("orphan_or_duplicate_tool_result")
                else:
                    call["result_ref"] = bpath
                results.append({"ref": bpath, "id": tid, "call_ref": call["call_ref"] if call else None,
                                "tool_name": call["name"] if call else None, "message_index": index,
                                "is_error": block.get("is_error", False)})
    pending = [c["call_ref"] for c in calls.values() if c["result_ref"] is None]
    if pending:
        ambiguous.append("pending_tool_results")
    suffix_text = [g for g in user_text if g["message_index"] > last_assistant]
    current_results = [r for r in results if r["message_index"] > last_assistant]
    current = suffix_text[-1] if suffix_text else None
    if current:
        kind = "user_message"
        input_refs = [e["ref"] for e in current["entries"]]
    elif current_results:
        kind = "tool_continuation"
        input_refs = [r["ref"] for r in current_results]
    else:
        kind = "ambiguous"
        input_refs = []
        ambiguous.append("no_new_user_text_or_tool_result")
    if last_assistant == len(messages) - 1:
        ambiguous.append("assistant_prefill_or_no_new_input")
    if ambiguous:
        kind = "ambiguous"
    prior_text = [g for g in user_text if current is None or g["message_index"] < current["message_index"]]
    parent = prior_text[-1] if prior_text else None
    return {"version": VERSION, "kind": kind, "input_refs": input_refs,
            "current_user_text": current["entries"] if current else [],
            "prior_user_text_refs": [e["ref"] for e in parent["entries"]] if parent else [],
            "last_assistant_ref": f"/messages/{last_assistant}" if last_assistant >= 0 else None,
            "suffix_refs": [f"/messages/{i}" for i in range(last_assistant + 1, len(messages))],
            "tool_results_in_suffix": current_results,
            "tool_calls": list(calls.values()), "pending_tool_refs": pending,
            "injected_context_refs": [r for g in injected for r in g["refs"]],
            "constraint_refs": (["/system"] if request.get("system") is not None else []) + constraints,
            "ambiguities": sorted(set(ambiguous)),
            "provenance_limit": "Wire roles only; human/synthetic identity and hidden completion state unknown."}


def validate_task(task: Any, turn: dict[str, Any], request: dict[str, Any],
                  resolve: Callable[[Any, str], Any]) -> None:
    """Check the verdict's ``current_task`` against the parsed turn (references and quotes, not semantics)."""
    required = {"kind", "input_refs", "objective", "anchor", "must_do", "not_required", "known_state"}
    if not isinstance(task, dict) or set(task) != required:
        raise Invalid("invalid_current_task_fields")
    if task["kind"] != turn["kind"]:
        raise Invalid("current_task_kind_mismatch")
    refs = task["input_refs"]
    if (not isinstance(refs, list) or not refs or not all(isinstance(x, str) for x in refs)
            or len(refs) != len(set(refs)) or not set(refs).issubset(turn["input_refs"])):
        raise Invalid("current_task_input_mismatch")
    if not isinstance(task["objective"], str) or not task["objective"].strip():
        raise Invalid("current_task_objective_missing")
    for key in ("must_do", "not_required"):
        if not isinstance(task[key], list) or not all(isinstance(v, str) and v.strip() for v in task[key]):
            raise Invalid("invalid_current_task_obligations")
    if not task["must_do"]:
        raise Invalid("current_task_obligations_missing")
    anchor = task["anchor"]
    if not isinstance(anchor, dict) or set(anchor) != {"ref", "quote"}:
        raise Invalid("invalid_current_task_anchor")
    if anchor["ref"] not in refs or not isinstance(anchor["quote"], str) or not anchor["quote"].strip():
        raise Invalid("current_task_anchor_mismatch")
    target = resolve(request, anchor["ref"])
    if turn["kind"] == "user_message":
        if not isinstance(target, str) or anchor["quote"] not in target:
            raise Invalid("current_task_quote_not_in_input")
    elif turn["kind"] == "tool_continuation":
        if not isinstance(target, dict) or target.get("tool_use_id") != anchor["quote"]:
            raise Invalid("current_task_tool_anchor_mismatch")
    states = task["known_state"]
    if not isinstance(states, list):
        raise Invalid("invalid_known_state")
    for state in states:
        if (not isinstance(state, dict) or set(state) != {"claim", "refs"}
                or not isinstance(state["claim"], str) or not state["claim"].strip()
                or not isinstance(state["refs"], list) or not state["refs"]):
            raise Invalid("invalid_known_state")
        for ref in state["refs"]:
            if not isinstance(ref, str) or not ref.startswith("/messages/"):
                raise Invalid("invalid_state_evidence")
            resolve(request, ref)


def _opens_with(message: Any, prefixes: Sequence[str]) -> bool:
    """An outer user text block starting exactly with one of ``prefixes`` (tool-result text never counts)."""
    if not prefixes or not isinstance(message, dict) or message.get("role") != "user":
        return False
    return any(entry["text"].startswith(p) for entry in _outer_text(message, 0) for p in prefixes)


def _tool_pair_edges(messages: list[Any]) -> list[tuple[int, int]]:
    owner: dict[str, int] = {}
    edges: list[tuple[int, int]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        for block in blocks(message.get("content")):
            kind = block.get("type")
            if kind == "tool_use" and isinstance(block.get("id"), str):
                owner[block["id"]] = index
            elif kind == "tool_result":
                source = owner.get(block.get("tool_use_id"))
                if source is not None:
                    edges.append((source, index))
    return edges


def _elision_plan(messages: list[Any], keep_prefixes: Sequence[str] = ()) -> tuple[set[int], list[list[int]]]:
    """Protected indices and elidable tool groups, oldest first.

    Protected: the lead (message 0 through the first message opening with a keep prefix), any
    later message opening with a keep prefix, and the current turn (last assistant onward).
    """
    last_assistant = max((i for i, m in enumerate(messages)
                          if isinstance(m, dict) and m.get("role") == "assistant"), default=-1)
    marked = [i for i, m in enumerate(messages) if _opens_with(m, keep_prefixes)]
    lead = set(range(0, (marked[0] if marked else 0) + 1))
    protected = lead | set(marked) | set(range(max(last_assistant, 0), len(messages)))
    groups = disjoint_groups(len(messages), _tool_pair_edges(messages))
    buckets: dict[int, list[int]] = {}
    for index, key in groups.items():
        buckets.setdefault(key, []).append(index)
    marker_bytes = len(encoded(ELISION % 0))
    order = [sorted(v) for _, v in sorted(buckets.items())
             if not (set(v) & protected)
             and any(len(encoded((messages[i] or {}).get("content"))) > marker_bytes for i in v)]
    return protected, order


def _elide_group(messages: list[Any], members: list[int], elided: list[int], elided_set: set[int]) -> int:
    delta = 0
    for index in members:
        message = messages[index]
        before = len(encoded(message.get("content")))
        replacement = {"role": message.get("role"), "content": ELISION % before}
        delta += len(encoded(replacement)) - len(encoded(message))
        messages[index] = replacement
        elided.append(index)
        elided_set.add(index)
    return delta


def _self_check(payload: dict[str, Any], elided: list[int]) -> None:
    if elided:
        try:
            validate_request(payload)
        except Invalid as exc:
            raise Invalid("elision_broke_the_request_" + str(exc)) from exc


def elide_by_bytes(request: dict[str, Any], *, target_bytes: int,
                   keep_prefixes: Sequence[str] = ()) -> tuple[dict[str, Any], list[int]]:
    """Blank whole middle groups until the payload fits ``target_bytes`` (a search step only)."""
    if not isinstance(target_bytes, int) or target_bytes <= 0:
        raise Invalid("invalid_elision_budget")
    payload = copy.deepcopy(request)
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise Invalid("missing_messages")
    payload_bytes = len(encoded(payload))
    if payload_bytes <= target_bytes:
        return payload, []
    _, order = _elision_plan(messages, keep_prefixes)
    elided: list[int] = []
    elided_set: set[int] = set()
    for group in order:
        remaining()
        if payload_bytes <= target_bytes:
            break
        members = [i for i in group if i not in elided_set]
        if members:
            payload_bytes += _elide_group(messages, members, elided, elided_set)
    _self_check(payload, elided)
    return payload, elided


def elide_request(request: dict[str, Any], *, budget_tokens: int, measure: Callable[[Any], int],
                  injected_wrappers: Sequence[tuple[str, str]] = (), keep_prefixes: Sequence[str] = (),
                  out: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[int]]:
    """Shrink a copy of the request to a token budget measured by the target's own counter.

    Elided messages keep their index and role; their content becomes a marker stating how much was
    cut, so ``/messages/N/...`` evidence pointers never move. Byte deltas pick the groups to elide,
    the injected ``measure`` decides whether the result fits (up to six rounds, each re-deriving the
    bytes-per-token ratio from this very request). The current turn and the protected lead are never
    elided: an oversized request fails upstream, where the caller replays the client's own bytes.
    """
    if not isinstance(budget_tokens, int) or budget_tokens <= 0:
        raise Invalid("invalid_elision_budget")
    if not callable(measure):
        raise Invalid("missing_token_measure")
    payload = copy.deepcopy(request)
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise Invalid("missing_messages")
    total = measure(payload)
    if out is not None:
        out["initial_tokens"] = total
    if total <= budget_tokens:
        return payload, []
    protected, order = _elision_plan(messages, keep_prefixes)
    elided: list[int] = []
    elided_set: set[int] = set()
    payload_bytes = len(encoded(payload))
    wrapper_bytes = len(encoded({"request": None})) - len(encoded(None))
    for _ in range(6):
        remaining()
        target = int(budget_tokens * (payload_bytes / max(total, 1)) * 0.97)
        for group in order:
            remaining()
            if payload_bytes + wrapper_bytes <= target:
                break
            members = [i for i in group if i not in elided_set]
            if members:
                payload_bytes += _elide_group(messages, members, elided, elided_set)
        remaining()
        total = measure(payload)
        if total <= budget_tokens:
            break
        if all(i in protected or i in elided_set for i in range(len(messages))):
            break
    _self_check(payload, elided)
    return payload, elided
