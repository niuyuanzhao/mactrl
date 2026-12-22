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


def wraps_whole_text(text: str, wrapper_pairs: Sequence[tuple[str, str]]) -> bool:
    """True when ``text`` consists solely of repeated blocks for one verified ``(open, close)`` pair."""
    body = text.strip()
    for opening, closing in wrapper_pairs or ():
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
                wrapped = [e["ref"] for e in entries if wraps_whole_text(e["text"], injected_wrappers)]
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


class _ElisionCursor:
    def __init__(self, request: dict[str, Any], keep_prefixes: Sequence[str] = ()) -> None:
        self.payload = copy.deepcopy(request)
        messages = self.payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise Invalid("missing_messages")
        self.messages: list[Any] = messages
        self._keep_prefixes = keep_prefixes
        self.protected: set[int] = set()
        self.order: list[list[int]] = []
        self.elided: list[int] = []
        self.elided_set: set[int] = set()
        self._bytes: int | None = None

    @property
    def payload_bytes(self) -> int:
        if self._bytes is None:
            self._bytes = len(encoded(self.payload))
        return self._bytes

    def plan(self) -> None:
        if self.protected:
            return
        last_asst = max((i for i, m in enumerate(self.messages)
                         if isinstance(m, dict) and m.get("role") == "assistant"), default=-1)
        marked = [i for i, m in enumerate(self.messages) if _opens_with(m, self._keep_prefixes)]
        self.protected = set(range(0, (marked[0] if marked else 0) + 1)) | set(marked) | set(
            range(max(last_asst, 0), len(self.messages)))
        buckets: dict[int, list[int]] = {}
        for index, key in disjoint_groups(len(self.messages), _tool_pair_edges(self.messages)).items():
            buckets.setdefault(key, []).append(index)
        marker_bytes = len(encoded(ELISION % 0))
        self.order = [sorted(v) for _, v in sorted(buckets.items())
                      if not (set(v) & self.protected)
                      and any(len(encoded((self.messages[i] or {}).get("content"))) > marker_bytes for i in v)]

    def step(self, target_bytes: int, overhead: int = 0) -> None:
        self.plan()
        cur = self.payload_bytes
        for group in self.order:
            remaining()
            if cur + overhead <= target_bytes:
                break
            for index in group:
                if index in self.elided_set:
                    continue
                msg = self.messages[index]
                repl = {"role": msg.get("role"), "content": ELISION % len(encoded(msg.get("content")))}
                cur += len(encoded(repl)) - len(encoded(msg))
                self.messages[index] = repl
                self.elided.append(index)
                self.elided_set.add(index)
            self._bytes = cur

    def finish(self) -> tuple[dict[str, Any], list[int]]:
        if self.elided:
            try:
                validate_request(self.payload)
            except Invalid as exc:
                raise Invalid("elision_broke_the_request_" + str(exc)) from exc
        return self.payload, self.elided


def elide_by_bytes(request: dict[str, Any], *, target_bytes: int,
                   keep_prefixes: Sequence[str] = ()) -> tuple[dict[str, Any], list[int]]:
    """Blank whole middle groups until the payload fits ``target_bytes`` (a search step only)."""
    if not isinstance(target_bytes, int) or target_bytes <= 0:
        raise Invalid("invalid_elision_budget")
    cur = _ElisionCursor(request, keep_prefixes)
    if cur.payload_bytes > target_bytes:
        cur.step(target_bytes)
    return cur.finish()


def elide_request(request: dict[str, Any], *, budget_tokens: int, measure: Callable[[Any], int],
                  injected_wrappers: Sequence[tuple[str, str]] = (), keep_prefixes: Sequence[str] = (),
                  out: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[int]]:
    """Shrink a copy of the request to ``budget_tokens`` using ``measure``, preserving protected groups."""
    if not isinstance(budget_tokens, int) or budget_tokens <= 0:
        raise Invalid("invalid_elision_budget")
    if not callable(measure):
        raise Invalid("missing_token_measure")
    cur = _ElisionCursor(request, keep_prefixes)
    total = measure(cur.payload)
    if out is not None:
        out["initial_tokens"] = total
    if total <= budget_tokens:
        return cur.payload, []
    overhead = len(encoded({"request": None})) - len(encoded(None))
    for _ in range(6):
        remaining()
        cur.step(int(budget_tokens * (cur.payload_bytes / max(total, 1)) * 0.97), overhead)
        remaining()
        total = measure(cur.payload)
        if total <= budget_tokens or all(i in cur.protected or i in cur.elided_set for i in range(len(cur.messages))):
            break
    return cur.finish()
