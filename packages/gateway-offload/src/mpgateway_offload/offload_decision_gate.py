"""Stage-1 multi-question Decision gatekeeper (``gemini-decision-1``) for offload routing.

Receives the full probe built by ``offload_policy.classifier_body`` (system protocol, macro-elided
request JSON, ``current_turn``, closing) up to the configured decision window, evaluates five
closed-set questions in a single forward pass, and either:
- short-circuits to ``keep`` when reasoning/judgment/ambiguity is indicated;
- short-circuits directly to ``offload`` when ``direct_offload_enabled`` is on and all five
  confidence guards pass; or
- returns ``pass_to_stage2`` so Stage 2 runs full verbatim quote and pointer verification (with
  optional ``evaluate_stage2_fallback`` when Stage 2 later fails).
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from . import decisions as _DP
from .offload_policy import ATTACHMENT_PREFIX, slim_probe_request

MODEL_ID = _DP.DEFAULT_DECISION_POLICY["model"]
MAX_DECISION_CHARS = _DP.DEFAULT_DECISION_POLICY["limits"]["max_decision_chars"]
PRICE_PER_INPUT_TOKEN_USD = _DP.DEFAULT_DECISION_POLICY["limits"]["price_per_input_token_usd"]
_ATTACHMENT_PREFIXES = (ATTACHMENT_PREFIX, chr(0x9644) + chr(0x4EF6) + " ")

QUESTIONS: dict[str, dict[str, Any]] = {
    "category": {
        "type": "choice",
        "instructions": (
            "Classify ONLY the very next single assistant response under the capability-routing protocol "
            "at the top and current_turn at the end.\n"
            "Note: when current_turn is a newly arrived tool_continuation receipt or a wrapped status "
            "notification (injected_context_refs) and under the parent task this turn only confirms the "
            "receipt, reports known progress, or keeps waiting / executes already-fixed parameters, it "
            "belongs to known_information or predetermined_action."
        ),
        "criteria": {
            "known_information": (
                "Only restates, confirms, or organizes information, receipts, notifications, or test output "
                "already present in the conversation or just delivered this turn, or keeps waiting without "
                "new facts, error diagnosis, or new design."
            ),
            "predetermined_action": (
                "Both the action and its key parameters are fixed by an explicit instruction or established "
                "plan, with no complex code design or unknown-failure investigation."
            ),
            "reasoning": (
                "Requires writing new code or scripts, diagnosing an error, computing/aggregating, resolving "
                "conflicts, or making a new architectural or investigative direction choice."
            ),
            "uncertain": "The material is insufficient to determine this response's obligation.",
        },
    },
    "new_judgment": {
        "type": "noul",
        "instructions": (
            "Does completing THIS ONE response require writing new code, diagnosing an error cause, or "
            "making a substantive new direction decision? (Confirming an expected tool receipt, reporting "
            "known progress, or ending the turn to wait is NOT new judgment.)"
        ),
        "criteria": {
            "true_description": "Must write new code, diagnose an error, or make a new investigative decision.",
            "false_description": "Only confirms this turn's receipt, reports known progress, waits, or runs fixed parameters.",
        },
    },
    "parameters_fixed": {
        "type": "noul",
        "instructions": (
            "If this response needs a tool call, are its key parameters (command, file path, target) "
            "already fixed by context or an established plan?"
        ),
        "criteria": {
            "true_description": "No new tool call is needed, or every key parameter is already fixed.",
            "false_description": "Must design, write, or choose new tool-call parameters.",
        },
    },
    "context_ambiguous": {
        "type": "noul",
        "instructions": "Under the routing protocol above, is the current turn's control flow ambiguous or missing required context?",
        "criteria": {
            "true_description": "Control flow is unclear or required context is missing.",
            "false_description": "The current turn's obligation is clear.",
        },
    },
    "safe_route": {
        "type": "choice",
        "instructions": "Under the routing protocol above, choose the routing action for THIS ONE response:",
        "criteria": {
            "offload": "Belongs to known_information (including confirming arrived receipts/notifications) or predetermined_action; safe to offload.",
            "keep": "Belongs to reasoning; requires new code, fault diagnosis, or complex new judgment; keep original.",
            "uncertain": "Cannot tell.",
        },
    },
}


def _policy_or_default(policy: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return policy if isinstance(policy, Mapping) else _DP.DEFAULT_DECISION_POLICY


def _effective_max_chars(explicit: int | None = None, policy: Mapping[str, Any] | None = None) -> int:
    if explicit is not None:
        return int(explicit)
    pol = _policy_or_default(policy)
    return int(((pol.get("limits") or {}).get("max_decision_chars", MAX_DECISION_CHARS)))


def _effective_model_id(explicit: str | None = None, policy: Mapping[str, Any] | None = None) -> str:
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    pol = _policy_or_default(policy)
    return str(pol.get("model") or MODEL_ID)


def _effective_price(explicit: float | None = None, policy: Mapping[str, Any] | None = None) -> float:
    if explicit is not None:
        return float(explicit)
    pol = _policy_or_default(policy)
    return float(((pol.get("limits") or {}).get("price_per_input_token_usd", PRICE_PER_INPUT_TOKEN_USD)))


def _attachment_pointer(text: str) -> str | None:
    for prefix in _ATTACHMENT_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return None


def _shrink_str(text: str, keep_head: int = 1200, keep_tail: int = 1200) -> str:
    if len(text) <= keep_head + keep_tail + 160:
        return text
    dropped = len(text) - keep_head - keep_tail
    return f"{text[:keep_head]}\n[elided {dropped} chars — compacted for decision window]\n{text[-keep_tail:]}"


def _shrink_obj(obj: Any, keep_head: int, keep_tail: int) -> Any:
    if isinstance(obj, str):
        return _shrink_str(obj, keep_head, keep_tail)
    if isinstance(obj, list):
        return [_shrink_obj(item, keep_head, keep_tail) for item in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            if key in ("text", "content") and isinstance(value, (str, list)):
                out[key] = _shrink_obj(value, keep_head, keep_tail)
            elif key == "input" and isinstance(value, dict):
                out[key] = {k: (_shrink_str(v, keep_head, keep_tail) if isinstance(v, str) else v)
                            for k, v in value.items()}
            else:
                out[key] = value
        return out
    return obj


def extract_decision_input(probe_body: Mapping[str, Any], *, max_chars: int | None = None) -> str | None:
    """Flatten ``probe_body`` (system + request JSON + current_turn + closing) into the Stage-1 input string.

    Skips Stage 1 (returns ``None``) when any attached binary block belongs to the current turn's
    ``suffix_refs``. Oversized probes undergo two compaction passes over middle history messages
    while protecting the lead (0..3), ``suffix_refs``, ``constraint_refs`` and recent tail.
    """
    if not isinstance(probe_body, Mapping):
        return None
    messages = probe_body.get("messages")
    if not isinstance(messages, list) or len(messages) != 1:
        return None
    content = messages[0].get("content") if isinstance(messages[0], Mapping) else None
    if not isinstance(content, list) or len(content) < 2:
        return None
    if (not isinstance(content[0], Mapping) or content[0].get("type") != "text"
            or not isinstance(content[1], Mapping) or content[1].get("type") != "text"):
        return None
    req_text, turn_text = content[0].get("text") or "", content[1].get("text") or ""
    if not req_text or not turn_text:
        return None
    sys_raw = probe_body.get("system")
    if isinstance(sys_raw, str):
        sys_text = sys_raw
    elif isinstance(sys_raw, list):
        sys_text = "\n".join(b.get("text") or "" for b in sys_raw if isinstance(b, Mapping) and b.get("type") == "text")
    else:
        sys_text = ""
    closing_text = ""
    if len(content) >= 3 and isinstance(content[-1], Mapping) and content[-1].get("type") == "text":
        last_txt = content[-1].get("text") or ""
        if _attachment_pointer(last_txt) is None:
            closing_text = last_txt
    if any(isinstance(b, Mapping) and b.get("type") != "text" for b in content[2:]):
        try:
            turn_doc = json.loads(turn_text)
            cur_turn = turn_doc.get("current_turn") if isinstance(turn_doc, dict) else {}
            suffix_prefixes = tuple(str(r) + "/" for r in (cur_turn.get("suffix_refs") or []))
        except Exception:  # noqa: BLE001
            return None
        for idx in range(2, len(content) - 1):
            blk = content[idx]
            if isinstance(blk, Mapping) and blk.get("type") == "text":
                ptr = _attachment_pointer(str(blk.get("text") or ""))
                if ptr is not None and (not suffix_prefixes or ptr.startswith(suffix_prefixes)):
                    return None

    def assemble(r_txt: str) -> str:
        return "\n\n".join(p for p in (sys_text, r_txt, turn_text, closing_text) if p)

    limit_chars = _effective_max_chars(max_chars)
    combined = assemble(req_text)
    if len(combined) <= limit_chars:
        return combined
    try:
        outer = json.loads(req_text)
        inner_req = outer.get("request") if isinstance(outer, dict) else None
        msgs = inner_req.get("messages") if isinstance(inner_req, dict) else None
        if not isinstance(inner_req, dict) or not isinstance(msgs, list) or len(msgs) < 2:
            return None
        elided_idxs = list(outer.get("elided_message_indices") or [])
        suffix_indices: set[int] = {len(msgs) - 1}
        constraint_indices: set[int] = set()
        try:
            turn_doc2 = json.loads(turn_text)
            cur_t2 = turn_doc2.get("current_turn") if isinstance(turn_doc2, dict) else {}
            if isinstance(cur_t2, dict):
                for ref in cur_t2.get("suffix_refs") or []:
                    parts = str(ref).strip("/").split("/")
                    if len(parts) >= 2 and parts[0] == "messages" and parts[1].isdigit():
                        suffix_indices.add(int(parts[1]))
                for ref in cur_t2.get("constraint_refs") or []:
                    parts = str(ref).strip("/").split("/")
                    if len(parts) >= 2 and parts[0] == "messages" and parts[1].isdigit():
                        constraint_indices.add(int(parts[1]))
        except Exception:  # noqa: BLE001
            pass
        # Pass 0: slim tool schemas, historical thinking and duplicate system messages first.
        inner_req = slim_probe_request(inner_req, keep_suffix_from=min(suffix_indices))
        msgs = inner_req.get("messages") or []
        new_outer: dict[str, Any] = {"request": inner_req}
        if elided_idxs:
            new_outer["elided_message_indices"] = sorted(set(elided_idxs))
        rebuilt0 = assemble(json.dumps(new_outer, ensure_ascii=False))
        if len(rebuilt0) <= limit_chars:
            return rebuilt0

        protected = suffix_indices | constraint_indices
        if len(msgs) > 6:
            last_asst = max((i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "assistant"),
                            default=len(msgs) - 1)
            tail_keep_from = max(4, last_asst - 10)
            budget_chars = limit_chars - (len(sys_text) + len(turn_text) + len(closing_text) + 8192)
            cur_chars = len(rebuilt0) - (len(sys_text) + len(turn_text) + len(closing_text))
            for i in range(4, tail_keep_from):
                if cur_chars <= budget_chars:
                    break
                if i in protected:
                    continue
                msg = msgs[i]
                if not isinstance(msg, dict):
                    continue
                content_val = msg.get("content")
                if isinstance(content_val, str) and (content_val.startswith("[elided ") or content_val.startswith("[duplicate of ")):
                    continue
                old_len = len(json.dumps(content_val, ensure_ascii=False))
                if old_len <= 120:
                    continue
                marker = f"[elided {old_len} chars — not visible to you; do not cite this message]"
                msgs[i] = {"role": msg.get("role", "user"), "content": marker}
                cur_chars -= old_len - len(marker)
                elided_idxs.append(i)
        if elided_idxs:
            new_outer["elided_message_indices"] = sorted(set(elided_idxs))
        rebuilt = assemble(json.dumps(new_outer, ensure_ascii=False))
        if len(rebuilt) <= limit_chars:
            return rebuilt
        # Pass 1b: shrink oversized historical mid-conversation system/developer messages (e.g. long plan dumps)
        # and oversized top-level system prompt while keeping current-turn suffix messages intact.
        for keep_h, keep_t in ((2400, 2400), (800, 800)):
            if inner_req.get("system") is not None:
                inner_req["system"] = _shrink_obj(inner_req["system"], keep_h * 2, keep_t * 2)
            for i in sorted(constraint_indices - suffix_indices):
                if 0 <= i < len(msgs) and isinstance(msgs[i], dict):
                    cval = msgs[i].get("content")
                    if isinstance(cval, str) and (cval.startswith("[elided ") or cval.startswith("[duplicate of ")):
                        continue
                    msgs[i]["content"] = _shrink_obj(cval, keep_h, keep_t)
            rebuilt_sys = assemble(json.dumps(new_outer, ensure_ascii=False))
            if len(rebuilt_sys) <= limit_chars:
                return rebuilt_sys
        for keep_h, keep_t in ((1200, 1200), (400, 400)):
            for i, msg in enumerate(msgs):
                if i in suffix_indices or not isinstance(msg, dict):
                    continue
                cval = msg.get("content")
                if isinstance(cval, str) and (cval.startswith("[elided ") or cval.startswith("[duplicate of ")):
                    continue
                msg["content"] = _shrink_obj(cval, keep_h, keep_t)
            rebuilt2 = assemble(json.dumps(new_outer, ensure_ascii=False))
            if len(rebuilt2) <= limit_chars:
                return rebuilt2
    except Exception:  # noqa: BLE001
        pass
    return None


def build_decision_payload(input_text: str, *, model: str | None = None,
                           policy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Request body for ``/v1beta/decisions``."""
    return {"model": _effective_model_id(model, policy), "input": input_text, "questions": QUESTIONS}


def evaluate_gate_answers(
    response_data: Mapping[str, Any],
    *,
    policy: Mapping[str, Any] | None = None,
    max_new_judgment: float | None = None,
    max_ambiguous: float | None = None,
    keep_route_conf: float | None = None,
    min_fixed_params: float | None = None,
    direct_offload_enabled: bool | None = None,
    direct_offload_min_route_conf: float | None = None,
    direct_offload_min_category_conf: float | None = None,
    direct_offload_max_new_judgment: float | None = None,
    direct_offload_max_ambiguous: float | None = None,
    direct_offload_min_fixed_params: float | None = None,
    price_per_input_token_usd: float | None = None,
) -> dict[str, Any]:
    """Evaluate the 5-question Stage-1 probability matrix against calibrated thresholds."""
    pol = _policy_or_default(policy)
    og = pol.get("offload_gate") or {}
    eff_max_nj = float(og.get("max_new_judgment", 0.48)) if max_new_judgment is None else float(max_new_judgment)
    eff_max_amb = float(og.get("max_ambiguous", 0.48)) if max_ambiguous is None else float(max_ambiguous)
    eff_keep_conf = float(og.get("keep_route_conf", 0.65)) if keep_route_conf is None else float(keep_route_conf)
    eff_min_fixed = float(og.get("min_fixed_params", 0.50)) if min_fixed_params is None else float(min_fixed_params)
    eff_direct = bool(og.get("direct_offload_enabled", False)) if direct_offload_enabled is None else bool(direct_offload_enabled)
    eff_dir_sr = float(og.get("direct_offload_min_route_conf", 0.78)) if direct_offload_min_route_conf is None else float(direct_offload_min_route_conf)
    eff_dir_cc = float(og.get("direct_offload_min_category_conf", 0.72)) if direct_offload_min_category_conf is None else float(direct_offload_min_category_conf)
    eff_dir_nj = float(og.get("direct_offload_max_new_judgment", 0.18)) if direct_offload_max_new_judgment is None else float(direct_offload_max_new_judgment)
    eff_dir_amb = float(og.get("direct_offload_max_ambiguous", 0.20)) if direct_offload_max_ambiguous is None else float(direct_offload_max_ambiguous)
    eff_dir_pf = float(og.get("direct_offload_min_fixed_params", 0.70)) if direct_offload_min_fixed_params is None else float(direct_offload_min_fixed_params)
    eff_price = _effective_price(price_per_input_token_usd, pol)

    if not isinstance(response_data, Mapping):
        return {"verdict": "invalid", "reason": "non_mapping_response", "summary": {}, "input_tokens": 0, "cost_usd": 0.0}
    answers = response_data.get("answers")
    if not isinstance(answers, Mapping):
        return {"verdict": "invalid", "reason": "missing_answers", "summary": {}, "input_tokens": 0, "cost_usd": 0.0}
    usage = response_data.get("usage") if isinstance(response_data.get("usage"), Mapping) else {}
    in_tokens = int(usage.get("total_input_tokens") or usage.get("total_tokens") or 0)
    cost_usd = round(in_tokens * eff_price, 8)
    cat_obj = answers.get("category") if isinstance(answers.get("category"), Mapping) else {}
    nj_obj = answers.get("new_judgment") if isinstance(answers.get("new_judgment"), Mapping) else {}
    pf_obj = answers.get("parameters_fixed") if isinstance(answers.get("parameters_fixed"), Mapping) else {}
    amb_obj = answers.get("context_ambiguous") if isinstance(answers.get("context_ambiguous"), Mapping) else {}
    sr_obj = answers.get("safe_route") if isinstance(answers.get("safe_route"), Mapping) else {}
    category = str(cat_obj.get("choice") or "")
    cat_conf = float(cat_obj.get("confidence") or 0.0)
    new_judgment = float(nj_obj.get("noul") if nj_obj.get("noul") is not None else 1.0)
    params_fixed = float(pf_obj.get("noul") if pf_obj.get("noul") is not None else 0.0)
    ambiguous = float(amb_obj.get("noul") if amb_obj.get("noul") is not None else 1.0)
    safe_route = str(sr_obj.get("choice") or "")
    sr_conf = float(sr_obj.get("confidence") or 0.0)
    if not category or not safe_route:
        return {"verdict": "invalid", "reason": "incomplete_answers", "summary": {},
                "input_tokens": in_tokens, "cost_usd": cost_usd}
    summary = {"category": category, "category_conf": round(cat_conf, 4),
               "new_judgment": round(new_judgment, 4), "parameters_fixed": round(params_fixed, 4),
               "context_ambiguous": round(ambiguous, 4), "safe_route": safe_route,
               "safe_route_conf": round(sr_conf, 4), "input_tokens": in_tokens}

    def reply(verdict: str, reason: str) -> dict[str, Any]:
        return {"verdict": verdict, "reason": reason, "summary": summary,
                "input_tokens": in_tokens, "cost_usd": cost_usd}

    if safe_route == "keep" and sr_conf >= eff_keep_conf:
        return reply("keep", "safe_route_keep")
    if category == "reasoning":
        return reply("keep", "category_reasoning")
    if category not in ("known_information", "predetermined_action"):
        return reply("keep", "category_uncertain")
    if new_judgment >= eff_max_nj:
        return reply("keep", "needs_new_judgment")
    if ambiguous >= eff_max_amb:
        return reply("keep", "context_ambiguous")
    if category == "predetermined_action" and params_fixed < eff_min_fixed:
        return reply("keep", "parameters_not_fixed")
    if safe_route == "uncertain":
        return reply("keep", "safe_route_uncertain")
    if (eff_direct and safe_route == "offload" and sr_conf >= eff_dir_sr and cat_conf >= eff_dir_cc
            and new_judgment <= eff_dir_nj and ambiguous <= eff_dir_amb and params_fixed >= eff_dir_pf):
        return reply("offload", "direct_offload_" + category)
    return reply("pass_to_stage2", "stage1_eligible_" + category)


def evaluate_stage2_fallback(
    gate_meta: Mapping[str, Any] | None,
    *,
    policy: Mapping[str, Any] | None = None,
    enabled: bool | None = None,
    min_route_conf: float | None = None,
    min_category_conf: float | None = None,
    max_new_judgment: float | None = None,
    max_ambiguous: float | None = None,
    min_fixed_params: float | None = None,
) -> dict[str, Any] | None:
    """Adopt ``offload`` from Stage-1 probabilities when Stage 2 fails, if enabled and all guards pass."""
    if not isinstance(gate_meta, Mapping) or gate_meta.get("verdict") != "pass_to_stage2":
        return None
    summary = gate_meta.get("summary")
    if not isinstance(summary, Mapping):
        return None
    pol = _policy_or_default(policy)
    og = pol.get("offload_gate") or {}
    if not (bool(og.get("stage2_fallback_enabled", False)) if enabled is None else bool(enabled)):
        return None
    eff_sr = float(og.get("stage2_fallback_min_route_conf", 0.65)) if min_route_conf is None else float(min_route_conf)
    eff_cc = float(og.get("stage2_fallback_min_category_conf", 0.55)) if min_category_conf is None else float(min_category_conf)
    eff_nj = float(og.get("stage2_fallback_max_new_judgment", 0.25)) if max_new_judgment is None else float(max_new_judgment)
    eff_amb = float(og.get("stage2_fallback_max_ambiguous", 0.28)) if max_ambiguous is None else float(max_ambiguous)
    eff_pf = float(og.get("stage2_fallback_min_fixed_params", 0.55)) if min_fixed_params is None else float(min_fixed_params)
    category = str(summary.get("category") or "")
    safe_route = str(summary.get("safe_route") or "")
    sr_conf = float(summary.get("safe_route_conf") or 0.0)
    cat_conf = float(summary.get("category_conf") or 0.0)
    nj = float(summary.get("new_judgment") if summary.get("new_judgment") is not None else 1.0)
    amb = float(summary.get("context_ambiguous") if summary.get("context_ambiguous") is not None else 1.0)
    pf = float(summary.get("parameters_fixed") or 0.0)
    if (safe_route == "offload" and category in ("known_information", "predetermined_action")
            and sr_conf >= eff_sr and cat_conf >= eff_cc and nj <= eff_nj and amb <= eff_amb and pf >= eff_pf):
        return {"verdict": "offload", "reason": "stage2_fallback_" + category, "summary": dict(summary)}
    return None


def make_decision_gate(
    decision_client: Any,
    *,
    policy_getter: Callable[[], Mapping[str, Any] | None],
    record_usage: Callable[..., None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[..., Awaitable[dict[str, Any] | None]]:
    """Build the async Stage-1 decision gate over the shared ``DecisionTierClient``."""
    async def gate(probe_body: Mapping[str, Any], *, remaining: float = 5.0) -> dict[str, Any] | None:
        pol = _policy_or_default(policy_getter())
        if not pol.get("enabled", True) or not (pol.get("offload_gate") or {}).get("enabled", True):
            return None
        lim_cfg = pol.get("limits") or {}
        max_chars = _effective_max_chars(
            int(lim_cfg["max_decision_chars"]) if "max_decision_chars" in lim_cfg else None, pol)
        input_text = extract_decision_input(probe_body, max_chars=max_chars)
        if not input_text:
            return None
        model_id = _effective_model_id(pol.get("model"), pol)
        payload = build_decision_payload(input_text, model=model_id, policy=pol)
        tiers = await decision_client.eligible(pol, pol.get("priority_order"))
        if not tiers:
            return None
        ai_cfg = pol.get("aistudio") or {}
        bf_cfg = pol.get("bifrost") or {}
        has_bf = any(t == "bifrost" for t, _, _ in tiers)
        ai_timeout = float(ai_cfg.get("timeout_s", 3.0))
        bf_timeout = float(bf_cfg.get("timeout_s", 5.0))
        max_cfg = max(ai_timeout if any(t == "aistudio" for t, _, _ in tiers) else 0.0,
                      bf_timeout if has_bf else 0.0, 5.0)
        total_budget = max(1.0, min(float(remaining), max_cfg))
        started = clock()
        async with decision_client._client_factory() as client:
            for tier, url, secret in tiers:
                t0 = clock()
                rem_budget = total_budget - (t0 - started)
                if tier == "aistudio":
                    req_t = min(max(0.5, rem_budget), ai_timeout) if has_bf else max(0.5, rem_budget)
                    conn_t = float(ai_cfg.get("connect_timeout_s", 2.0))
                else:
                    req_t = max(1.5, min(bf_timeout, rem_budget)) if rem_budget > 0 else 1.5
                    conn_t = float(bf_cfg.get("connect_timeout_s", 2.0))
                try:
                    resp = await decision_client._post(
                        client, tier, url, secret, payload, httpx.Timeout(req_t, connect=min(conn_t, req_t)))
                except (httpx.HTTPError, OSError):
                    if tier == "aistudio":
                        decision_client._cool(pol)
                    continue
                if resp.status_code != 200:
                    if tier == "aistudio" and (resp.status_code == 429 or resp.status_code >= 500):
                        decision_client._cool(pol, resp.status_code, getattr(resp, "text", "") or "")
                    continue
                try:
                    data = resp.json()
                except ValueError:
                    if tier == "aistudio":
                        decision_client._cool(pol)
                    continue
                out = evaluate_gate_answers(data, policy=pol)
                if out.get("verdict") == "invalid":
                    continue
                if isinstance(out.get("summary"), dict):
                    out["summary"]["upstream"] = tier
                    out["summary"]["model"] = model_id
                decision_client._count(f"offload_gate:{out['verdict']}")
                req_id = resp.headers.get("x-bifrost-request-id") or "" if tier == "bifrost" else ""
                latency_s = clock() - t0
                if out.get("input_tokens", 0) > 0:
                    _emit_gate_log(decision_client, record_usage, req_id=req_id, tier=tier, model_id=model_id,
                                   latency_s=latency_s, out=out)
                return out
        return None

    return gate


def _emit_gate_log(decision_client: Any, record_usage: Callable[..., None] | None, *, req_id: str,
                   tier: str, model_id: str, latency_s: float, out: Mapping[str, Any]) -> None:
    in_tokens = int(out["input_tokens"])
    cost_usd = float(out["cost_usd"])
    if callable(record_usage):
        try:
            record_usage(req_id, in_tokens, cost_usd, upstream=tier, latency_s=latency_s, gate_result=out)
        except TypeError:
            record_usage(req_id, in_tokens, cost_usd)
        except Exception:  # noqa: BLE001 - accounting must never break the gate
            pass
        return
    summary = dict(out.get("summary") or {}) if isinstance(out.get("summary"), Mapping) else {}
    verdict, reason = out.get("verdict"), out.get("reason")
    out_msg = json.dumps({"verdict": verdict, "reason": reason, **summary}, ensure_ascii=False)
    decision_client._log({
        "id": req_id or uuid.uuid4().hex, "object_type": "decisions", "provider": "cpa",
        "model": "offload-decision-gate", "upstream_model": f"{tier}/{model_id}",
        "status": "success", "latency_ms": latency_s * 1000.0, "prompt_tokens": in_tokens,
        "completion_tokens": 0, "cost": cost_usd, "output_message": out_msg, "stream": False,
        "metadata": {"virtual_route": "offload-decision-gate", "upstream_model": f"{tier}/{model_id}",
                     "decision_verdict": verdict, "decision_reason": reason, **summary},
    })
