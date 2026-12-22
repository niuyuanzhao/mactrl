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
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

import httpx

from . import decisions as _DP
from . import prep_pool as pool_mod
from .offload_policy import ATTACHMENT_PREFIX, message_index_of, slim_probe_request

MODEL_ID = _DP.DEFAULT_DECISION_POLICY["model"]
MAX_DECISION_CHARS = _DP.DEFAULT_DECISION_POLICY["limits"]["max_decision_chars"]
PRICE_PER_INPUT_TOKEN_USD = _DP.DEFAULT_DECISION_POLICY["limits"]["price_per_input_token_usd"]
_GATE_DEFAULTS = _DP.DEFAULT_DECISION_POLICY["offload_gate"]
_OFFLOAD_LIMITS = ("min_route_conf", "min_category_conf", "max_new_judgment", "max_ambiguous", "min_fixed_params")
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


def _is_marker(v: Any) -> bool:
    return isinstance(v, str) and v.startswith(("[elided ", "[duplicate of "))


def _shrink_pass(inner_req: dict[str, Any], new_outer: dict[str, Any], indices: Iterable[int],
                 bounds: Sequence[tuple[int, int]], assemble: Callable[[str], str], limit_chars: int,
                 *, shrink_system: bool = False) -> str | None:
    msgs = inner_req.get("messages") or []
    targets = [i for i in indices if 0 <= i < len(msgs)]
    for keep_h, keep_t in bounds:
        pool_mod.remaining()
        if shrink_system and inner_req.get("system") is not None:
            inner_req["system"] = _shrink_obj(inner_req["system"], keep_h * 2, keep_t * 2)
        for i in targets:
            msg = msgs[i]
            if isinstance(msg, dict) and not _is_marker(msg.get("content")):
                msg["content"] = _shrink_obj(msg.get("content"), keep_h, keep_t)
        rebuilt = assemble(json.dumps(new_outer, ensure_ascii=False))
        if len(rebuilt) <= limit_chars:
            return rebuilt
    return None


def extract_decision_input(probe_body: Mapping[str, Any], *, max_chars: int | None = None) -> str | None:
    """Flatten ``probe_body`` (system + request JSON + current_turn + closing) into the Stage-1 input string."""
    pool_mod.remaining()
    messages = probe_body.get("messages") if isinstance(probe_body, Mapping) else None
    content = messages[0].get("content") if isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], Mapping) else None
    if (not isinstance(content, list) or len(content) < 2
            or not isinstance(content[0], Mapping) or content[0].get("type") != "text"
            or not isinstance(content[1], Mapping) or content[1].get("type") != "text"):
        return None
    req_text, turn_text = content[0].get("text") or "", content[1].get("text") or ""
    if not req_text or not turn_text:
        return None
    sys_raw = probe_body.get("system")
    sys_text = (sys_raw if isinstance(sys_raw, str) else
                "\n".join(b.get("text") or "" for b in sys_raw if isinstance(b, Mapping) and b.get("type") == "text")
                if isinstance(sys_raw, list) else "")
    last_txt = (content[-1].get("text") or "") if len(content) >= 3 and isinstance(content[-1], Mapping) and content[-1].get("type") == "text" else ""
    closing_text = last_txt if _attachment_pointer(last_txt) is None else ""
    if any(isinstance(b, Mapping) and b.get("type") != "text" for b in content[2:]):
        try:
            cur_turn = (json.loads(turn_text) or {}).get("current_turn") or {}
            suffix_prefixes = tuple(str(r) + "/" for r in (cur_turn.get("suffix_refs") or []))
        except Exception:  # noqa: BLE001
            return None
        for blk in content[2:-1]:
            if isinstance(blk, Mapping) and blk.get("type") == "text":
                ptr = _attachment_pointer(str(blk.get("text") or ""))
                if ptr is not None and (not suffix_prefixes or ptr.startswith(suffix_prefixes)):
                    return None

    def assemble(r_txt: str) -> str:
        return "\n\n".join(p for p in (sys_text, r_txt, turn_text, closing_text) if p)

    limit_chars = MAX_DECISION_CHARS if max_chars is None else int(max_chars)
    combined = assemble(req_text)
    if len(combined) <= limit_chars:
        return combined
    try:
        pool_mod.remaining()
        outer = json.loads(req_text)
        inner_req = outer.get("request") if isinstance(outer, dict) else None
        msgs = inner_req.get("messages") if isinstance(inner_req, dict) else None
        if not isinstance(inner_req, dict) or not isinstance(msgs, list) or len(msgs) < 2:
            return None
        elided_idxs = list(outer.get("elided_message_indices") or [])
        suffix_indices: set[int] = {len(msgs) - 1}
        constraint_indices: set[int] = set()
        try:
            cur_t2 = (json.loads(turn_text) or {}).get("current_turn")
            if isinstance(cur_t2, dict):
                suffix_indices |= {i for r in (cur_t2.get("suffix_refs") or ()) if (i := message_index_of(r)) is not None}
                constraint_indices |= {i for r in (cur_t2.get("constraint_refs") or ()) if (i := message_index_of(r)) is not None}
        except Exception:  # noqa: BLE001
            pass
        inner_req = slim_probe_request(inner_req, keep_suffix_from=min(suffix_indices))
        msgs = inner_req.get("messages") or []
        new_outer: dict[str, Any] = {"request": inner_req, **({"elided_message_indices": sorted(set(elided_idxs))} if elided_idxs else {})}
        rebuilt0 = assemble(json.dumps(new_outer, ensure_ascii=False))
        if len(rebuilt0) <= limit_chars:
            return rebuilt0
        protected = suffix_indices | constraint_indices
        if len(msgs) > 6:
            last_asst = max((i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "assistant"), default=len(msgs) - 1)
            overhead = len(sys_text) + len(turn_text) + len(closing_text)
            budget_chars, cur_chars = limit_chars - (overhead + 8192), len(rebuilt0) - overhead
            for i in range(4, max(4, last_asst - 10)):
                pool_mod.remaining()
                if cur_chars <= budget_chars:
                    break
                msg = msgs[i]
                if i in protected or not isinstance(msg, dict) or _is_marker(msg.get("content")):
                    continue
                old_len = len(json.dumps(msg.get("content"), ensure_ascii=False))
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
        return (_shrink_pass(inner_req, new_outer, sorted(constraint_indices - suffix_indices), ((2400, 2400), (800, 800)),
                             assemble, limit_chars, shrink_system=True)
                or _shrink_pass(inner_req, new_outer, (i for i in range(len(msgs)) if i not in suffix_indices),
                                ((1200, 1200), (400, 400)), assemble, limit_chars))
    except pool_mod.WorkExpired:
        raise
    except Exception:  # noqa: BLE001
        return None


def _prepare_gate_payload(probe_body: Mapping[str, Any], pol: Mapping[str, Any]) -> dict[str, Any] | None:
    limit = int((pol.get("limits") or {}).get("max_decision_chars", MAX_DECISION_CHARS))
    if input_text := extract_decision_input(probe_body, max_chars=limit):
        model = str(pol.get("model") or "").strip() or MODEL_ID
        return {"model": model, "input": input_text, "questions": QUESTIONS}
    return None


def _thresholds(og: Mapping[str, Any], prefix: str, keys: Sequence[str],
                overrides: Sequence[float | None]) -> Iterable[float]:
    return (float(og.get(prefix + key, _GATE_DEFAULTS[prefix + key]) if override is None else override)
            for key, override in zip(keys, overrides, strict=True))


def _passes_offload_thresholds(
    og: Mapping[str, Any], prefix: str, overrides: Sequence[float | None], *, enabled: bool | None,
    category: str, cat_conf: float, new_judgment: float, params_fixed: float, ambiguous: float,
    safe_route: str, sr_conf: float,
) -> bool:
    if not (og.get(prefix + "enabled", _GATE_DEFAULTS[prefix + "enabled"]) if enabled is None else enabled):
        return False
    t_sr, t_cc, t_nj, t_amb, t_pf = _thresholds(og, prefix, _OFFLOAD_LIMITS, overrides)
    return (safe_route == "offload" and category in ("known_information", "predetermined_action")
            and sr_conf >= t_sr and cat_conf >= t_cc and new_judgment <= t_nj
            and ambiguous <= t_amb and params_fixed >= t_pf)


def evaluate_gate_answers(
    response_data: Mapping[str, Any], *, policy: Mapping[str, Any] | None = None,
    max_new_judgment: float | None = None, max_ambiguous: float | None = None,
    keep_route_conf: float | None = None, min_fixed_params: float | None = None,
    direct_offload_enabled: bool | None = None, direct_offload_min_route_conf: float | None = None,
    direct_offload_min_category_conf: float | None = None, direct_offload_max_new_judgment: float | None = None,
    direct_offload_max_ambiguous: float | None = None, direct_offload_min_fixed_params: float | None = None,
    price_per_input_token_usd: float | None = None,
) -> dict[str, Any]:
    """Evaluate the 5-question Stage-1 probability matrix against calibrated thresholds."""
    pol = _policy_or_default(policy)
    og = pol.get("offload_gate") or {}
    if not isinstance(response_data, Mapping):
        return {"verdict": "invalid", "reason": "non_mapping_response", "summary": {}, "input_tokens": 0, "cost_usd": 0.0}
    answers = response_data.get("answers")
    if not isinstance(answers, Mapping):
        return {"verdict": "invalid", "reason": "missing_answers", "summary": {}, "input_tokens": 0, "cost_usd": 0.0}
    usage = response_data.get("usage") if isinstance(response_data.get("usage"), Mapping) else {}
    in_tokens = int(usage.get("total_input_tokens") or usage.get("total_tokens") or 0)
    if price_per_input_token_usd is None:
        price_per_input_token_usd = (pol.get("limits") or {}).get("price_per_input_token_usd", PRICE_PER_INPUT_TOKEN_USD)
    cost_usd = round(in_tokens * float(price_per_input_token_usd), 8)
    get_a = lambda k: answers.get(k) if isinstance(answers.get(k), Mapping) else {}
    cat_obj, nj_obj, pf_obj, amb_obj, sr_obj = (get_a(k) for k in ("category", "new_judgment", "parameters_fixed", "context_ambiguous", "safe_route"))
    category, cat_conf = str(cat_obj.get("choice") or ""), float(cat_obj.get("confidence") or 0.0)
    new_judgment = float(nj_obj["noul"]) if nj_obj.get("noul") is not None else 1.0
    params_fixed = float(pf_obj["noul"]) if pf_obj.get("noul") is not None else 0.0
    ambiguous = float(amb_obj["noul"]) if amb_obj.get("noul") is not None else 1.0
    safe_route, sr_conf = str(sr_obj.get("choice") or ""), float(sr_obj.get("confidence") or 0.0)
    if not category or not safe_route:
        return {"verdict": "invalid", "reason": "incomplete_answers", "summary": {}, "input_tokens": in_tokens, "cost_usd": cost_usd}
    summary = {"category": category, "category_conf": round(cat_conf, 4), "new_judgment": round(new_judgment, 4),
               "parameters_fixed": round(params_fixed, 4), "context_ambiguous": round(ambiguous, 4),
               "safe_route": safe_route, "safe_route_conf": round(sr_conf, 4), "input_tokens": in_tokens}
    reply = lambda v, r: {"verdict": v, "reason": r, "summary": summary, "input_tokens": in_tokens, "cost_usd": cost_usd}
    eff_keep, eff_nj, eff_amb, eff_pf = _thresholds(
        og, "", ("keep_route_conf", "max_new_judgment", "max_ambiguous", "min_fixed_params"),
        (keep_route_conf, max_new_judgment, max_ambiguous, min_fixed_params),
    )
    for triggered, reason in (
        (safe_route == "keep" and sr_conf >= eff_keep, "safe_route_keep"),
        (category == "reasoning", "category_reasoning"),
        (category not in ("known_information", "predetermined_action"), "category_uncertain"),
        (new_judgment >= eff_nj, "needs_new_judgment"),
        (ambiguous >= eff_amb, "context_ambiguous"),
        (category == "predetermined_action" and params_fixed < eff_pf, "parameters_not_fixed"),
        (safe_route == "uncertain", "safe_route_uncertain"),
    ):
        if triggered:
            return reply("keep", reason)
    if _passes_offload_thresholds(
        og, "direct_offload_",
        (direct_offload_min_route_conf, direct_offload_min_category_conf, direct_offload_max_new_judgment,
         direct_offload_max_ambiguous, direct_offload_min_fixed_params),
        enabled=direct_offload_enabled, category=category, cat_conf=cat_conf,
        new_judgment=new_judgment, params_fixed=params_fixed, ambiguous=ambiguous, safe_route=safe_route, sr_conf=sr_conf,
    ):
        return reply("offload", "direct_offload_" + category)
    return reply("pass_to_stage2", "stage1_eligible_" + category)


def evaluate_stage2_fallback(
    gate_meta: Mapping[str, Any] | None, *, policy: Mapping[str, Any] | None = None,
    enabled: bool | None = None, min_route_conf: float | None = None, min_category_conf: float | None = None,
    max_new_judgment: float | None = None, max_ambiguous: float | None = None, min_fixed_params: float | None = None,
) -> dict[str, Any] | None:
    """Adopt ``offload`` from Stage-1 probabilities when Stage 2 fails, if enabled and all guards pass."""
    if not isinstance(gate_meta, Mapping) or gate_meta.get("verdict") != "pass_to_stage2":
        return None
    s = gate_meta.get("summary")
    if not isinstance(s, Mapping):
        return None
    category = str(s.get("category") or "")
    if _passes_offload_thresholds(
        _policy_or_default(policy).get("offload_gate") or {}, "stage2_fallback_",
        (min_route_conf, min_category_conf, max_new_judgment, max_ambiguous, min_fixed_params), enabled=enabled,
        category=category, cat_conf=float(s.get("category_conf") or 0.0),
        new_judgment=float(s["new_judgment"]) if s.get("new_judgment") is not None else 1.0,
        params_fixed=float(s.get("parameters_fixed") or 0.0),
        ambiguous=float(s["context_ambiguous"]) if s.get("context_ambiguous") is not None else 1.0,
        safe_route=str(s.get("safe_route") or ""), sr_conf=float(s.get("safe_route_conf") or 0.0),
    ):
        return {"verdict": "offload", "reason": "stage2_fallback_" + category, "summary": dict(s)}
    return None


def make_decision_gate(
    decision_client: Any, *, policy_getter: Callable[[], Mapping[str, Any] | None],
    record_usage: Callable[..., None] | None = None, clock: Callable[[], float] = time.monotonic,
    pool: pool_mod.PreparationPool | None = None,
) -> Callable[..., Awaitable[dict[str, Any] | None]]:
    """Build the async Stage-1 decision gate over the shared ``DecisionTierClient``."""
    async def gate(probe_body: Mapping[str, Any], *, remaining: float = 5.0,
                   prep_pool: pool_mod.PreparationPool | None = None) -> dict[str, Any] | None:
        pol = _policy_or_default(policy_getter())
        if not pol.get("enabled", True) or not (pol.get("offload_gate") or {}).get("enabled", True):
            return None
        active_pool = prep_pool if prep_pool is not None else pool
        prep_started = clock()
        if active_pool is not None:
            try:
                payload = await active_pool.run(_prepare_gate_payload, probe_body, pol,
                                                deadline=time.monotonic() + max(0.0, float(remaining)))
            except (pool_mod.WorkExpired, pool_mod.WorkBusy):
                return None
        else:
            payload = _prepare_gate_payload(probe_body, pol)
        left_remaining = float(remaining) - max(0.0, clock() - prep_started)
        if payload is None or left_remaining <= 0:
            return None
        model_id = payload["model"]
        ai_cfg, bf_cfg = pol.get("aistudio") or {}, pol.get("bifrost") or {}
        ai_t, bf_t = float(ai_cfg.get("timeout_s", 3.0)), float(bf_cfg.get("timeout_s", 5.0))

        def timeout_for(tier: str, tiers: list[tuple[str, str, str]], elapsed: float) -> httpx.Timeout:
            has_ai, has_bf = any(t == "aistudio" for t, _, _ in tiers), any(t == "bifrost" for t, _, _ in tiers)
            rem = max(1.0, min(left_remaining, max(ai_t if has_ai else 0.0, bf_t if has_bf else 0.0, 5.0))) - elapsed
            if tier == "aistudio":
                req_t, conn_t = (min(max(0.5, rem), ai_t) if has_bf else max(0.5, rem)), float(ai_cfg.get("connect_timeout_s", 2.0))
            else:
                req_t, conn_t = (max(1.5, min(bf_t, rem)) if rem > 0 else 1.5), float(bf_cfg.get("connect_timeout_s", 2.0))
            return httpx.Timeout(req_t, connect=min(conn_t, req_t))

        def interpret(data: Any, tier: str, *_a: Any) -> tuple[str, Any]:
            out = evaluate_gate_answers(data, policy=pol)
            if out.get("verdict") == "invalid":
                return "next", None
            if isinstance(out.get("summary"), dict):
                out["summary"]["upstream"], out["summary"]["model"] = tier, model_id
            return "accept", out

        status, out, tier, _tiers, req_id, _el, attempt_s = await decision_client.exchange(
            pol, payload, order=pol.get("priority_order"), timeout_for=timeout_for,
            interpret=interpret, cool_on_decode_error=True, clock=clock)
        if status == "accepted" and tier is not None:
            decision_client.record_count(f"offload_gate:{out['verdict']}")
            if out.get("input_tokens", 0) > 0:
                _emit_gate_log(decision_client, record_usage, req_id=req_id or "",
                               tier=tier, model_id=model_id, latency_s=attempt_s, out=out)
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
    decision_client.log_record({
        "id": req_id or uuid.uuid4().hex, "object_type": "decisions", "provider": "cpa",
        "model": "offload-decision-gate", "upstream_model": f"{tier}/{model_id}",
        "status": "success", "latency_ms": latency_s * 1000.0, "prompt_tokens": in_tokens,
        "completion_tokens": 0, "cost": cost_usd, "output_message": out_msg, "stream": False,
        "metadata": {"virtual_route": "offload-decision-gate", "upstream_model": f"{tier}/{model_id}",
                     "decision_verdict": verdict, "decision_reason": reason, **summary},
    })
