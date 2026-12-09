"""Antigravity-native adaptation profiles (Strategy B) for the 5 specialized auxiliary routes.

Identity sentences and auxiliary role clauses are read verbatim from the
tracked ``agy-features.json`` document (passed via ``agy_doc``) with built-in
defaults as fallback:

1. ``im-model`` (IME completion, workspace bell summary, voice fast summary):
   - Uses Antigravity's verbatim ``generic-system-prompt`` identity + priority line
     (no tools added, safe for ``max_tokens: 128/300``).
   - For workspace bell summaries: layers Antigravity's verbatim non-acting observer
     sentence from ``title_generator`` and maps tool labels inside the summary
     prompt to AGY tool names without touching ordinary prose nouns.
2. ``translate`` (academic translation, page OCR/Markdown, layout geometry):
   - Prepends Antigravity's verbatim ``generic-system-prompt`` identity + priority
     line ahead of the system prompt (preserving ``cache_control``, images, and
     protocol anchors).
3. ``web-search`` (Claude Code ``web_search_*`` / ``web_fetch_*`` subdialogs):
   - Uses Antigravity's verbatim ``coding`` identity + verbatim ``search_bot`` core
     or followup role, while preserving server tools, ``cache_control``, and
     stock anti-429 clauses.
4. ``automode-classifier`` (native ``block``/``severity`` & ``yolonot`` classifiers):
   - Uses Antigravity's verbatim ``coding`` identity + ``Runtime Policy Guardian``
     role framing without altering security rules or verdict grammar.
   - Enforces Antigravity's ``flash-lite`` input cap (<=16k tokens ~= 48,000 chars)
     via head-tail middle compaction when targeting ``antigravity/*flash-lite*``.
5. ``offload-classifier`` (capability offload probe wrapping a serialized request):
   - Prepends Antigravity's verbatim ``generic-system-prompt`` identity + verbatim
     ``title_generator`` non-acting observer sentence.
   - Deep-adapts the embedded ``payload["request"]`` JSON inside ``messages[0].content[0]``
     while keeping ``/tools/K`` and ``/system/i`` indices stable and leaving
     ``request.messages``, ``current_turn``, media, and closing text verbatim.
"""

from __future__ import annotations

from copy import deepcopy
import json
import re
from typing import Any

from .identity import (
    ANTIGRAVITY_GENERAL_IDENTITY as AGY_GENERAL_IDENTITY,
    ANTIGRAVITY_IDENTITY as AGY_CODING_IDENTITY,
    antigravity_auxiliary_prompts,
    antigravity_identity_prompts,
    cli_opener_sentences,
    extracted_cli_prefixes,
    extracted_environment_bullets,
    extracted_subagent_prompts,
    text_starts_with_agy_identity,
)
from .prompt_slots import PromptSlotMapper, default_claude_to_agy_slots, rewrite_agy_stock_system
from .tool_algebra import ToolAlgebra, _NATIVE_DECLARATION_MAP

# Antigravity caps flash-lite pre-filter monitoring at 16,000 trajectory tokens.
AGY_FLASH_LITE_MAX_CHARS = 48_000

SPECIALIZED_ROUTES: frozenset[str] = frozenset({
    "im-model",
    "translate",
    "web-search",
    "automode-classifier",
    "offload-classifier",
})

_NATIVE_TO_PRIMARY_NAME: dict[str, str] = {
    native: spec[0] for native, spec in _NATIVE_DECLARATION_MAP.items()
}
_TOOL_ALT = "|".join(re.escape(k) for k in sorted(_NATIVE_TO_PRIMARY_NAME, key=len, reverse=True))
# Matches both localized (zh-Hans) and English bell notification prompt templates.
_BELL_MARKERS: tuple[str, ...] = (
    "[最近的对话]",
    "[它此刻停在这一步等你]",
    "[Recent conversation]",
    "[It is stopped at this step waiting for you]",
)
_BELL_CALL_RE = re.compile(rf"\[(?:调用|called) ({_TOOL_ALT})(?=[\] ])")
_BELL_PENDING_RE = re.compile(rf"(?m)^(?:工具|Tool): ({_TOOL_ALT})\s*$")
_BILLING_HEADER_RE = re.compile(
    r"^﻿?[ \t]*x-anthropic-billing-header:[^\r\n]*(?:\r?\n)?",
    re.IGNORECASE,
)

_EMBEDDED_TOOL_ALGEBRA = ToolAlgebra(enable_continuations=False)
_EMBEDDED_PROMPT_MAPPER = PromptSlotMapper(default_claude_to_agy_slots(), agy_stock=True)


def _live_agy_prompts(agy_doc: Any = None) -> tuple[dict[str, str], dict[str, str]]:
    return antigravity_identity_prompts(agy_doc), antigravity_auxiliary_prompts(agy_doc)


def _text_has_bell_marker(text: str) -> bool:
    return any(marker in text for marker in _BELL_MARKERS)


def _is_bell_summary_request(body: dict[str, Any]) -> bool:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if _text_has_bell_marker(content):
                return True
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    if _text_has_bell_marker(blk["text"]):
                        return True
    return False


def _is_followup_search_turn(body: dict[str, Any]) -> bool:
    """True when a web-search dialog already contains an assistant turn or search results."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            return True
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") in ("web_search_tool_result", "server_tool_use"):
                    return True
    return False


def _role_clauses(
    role: str,
    *,
    is_bell: bool = False,
    is_followup_search: bool = False,
    agy_doc: Any = None,
) -> tuple[str, str]:
    """Return ``(identity_block, auxiliary_clause)`` built strictly from tracked AGY extracts."""
    ident, aux = _live_agy_prompts(agy_doc)
    generic_id = f"{ident['generic_body']}\n{ident['request_priority']}"
    coding_id = f"{ident['coding_body']}\n{ident['request_priority']}"

    if role == "im-model":
        return generic_id, (aux["non_acting_observer"] if is_bell else "")
    if role == "translate":
        return generic_id, ""
    if role == "web-search":
        return coding_id, (aux["search_bot_followup"] if is_followup_search else aux["search_bot_core"])
    if role == "automode-classifier":
        return coding_id, aux["runtime_policy_guardian_opener"]
    if role == "offload-classifier":
        return generic_id, aux["non_acting_observer"]
    return "", ""


def resolve_specialized_role(
    *,
    route_name: str = "",
    automode_protocol: str | None = None,
    internal_classifier: bool = False,
    is_search_dialog: bool = False,
) -> str | None:
    """Resolve one of the 5 specialized auxiliary route roles, or None for ordinary routes."""
    if automode_protocol:
        return "automode-classifier"
    if internal_classifier:
        return "offload-classifier"
    norm = (route_name or "").strip().lower()
    if norm in SPECIALIZED_ROUTES:
        if norm == "web-search" or not is_search_dialog:
            return norm
    return None


def _system_contains(system: Any, needle: str) -> bool:
    if not needle:
        return True
    cf = needle.casefold()
    if isinstance(system, str):
        return cf in system.casefold()
    if isinstance(system, list):
        for blk in system:
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                if cf in blk["text"].casefold():
                    return True
    return False


def _prepend_system_text(body: dict[str, Any], header: str) -> bool:
    """Prepend ``header`` to ``body['system']``, preserving existing blocks & cache_control."""
    if not header:
        return False
    system = body.get("system")
    if system is None or system == "":
        body["system"] = header
        return True
    if isinstance(system, str):
        body["system"] = f"{header}\n\n{system}"
        return True
    if isinstance(system, list):
        body["system"] = [{"type": "text", "text": header}, *system]
        return True
    return False


def _system_starts_with_agy_identity(system: Any) -> bool:
    return text_starts_with_agy_identity(system)


def _insert_after_identity(text: str, clause: str) -> str:
    stripped = text.lstrip()
    close = "</identity>"
    if stripped.casefold().startswith("<identity>"):
        end = text.casefold().find(close)
        if end != -1:
            end += len(close)
            return f"{text[:end]}\n{clause}{text[end:]}"
    nl = text.find("\n")
    if nl == -1:
        return f"{text}\n{clause}"
    return f"{text[:nl]}\n{clause}{text[nl:]}"


def _ensure_role_framing(body: dict[str, Any], *, identity_block: str, aux_clause: str) -> bool:
    """Ensure ``system[0]`` ALWAYS starts with AGY identity, followed by any Strategy B aux clause."""
    system = body.get("system")
    starts_with_id = _system_starts_with_agy_identity(system)
    has_aux = (not aux_clause) or _system_contains(system, aux_clause)

    if starts_with_id:
        if has_aux:
            return False
        if isinstance(system, str):
            body["system"] = _insert_after_identity(system, aux_clause)
            return True
        if isinstance(system, list):
            for idx, blk in enumerate(system):
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    if blk["text"].lstrip():
                        nb = dict(blk)
                        nb["text"] = _insert_after_identity(blk["text"], aux_clause)
                        body["system"] = [*system[:idx], nb, *system[idx + 1 :]]
                        return True
        return False

    parts: list[str] = []
    if identity_block:
        parts.append(identity_block)
    if aux_clause and not has_aux:
        parts.append(aux_clause)
    if not parts:
        return False
    return _prepend_system_text(body, "\n".join(parts))


def ensure_antigravity_identity(
    request: dict[str, Any],
    *,
    coding: bool = False,
    agy_doc: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Ensure an ``antigravity/*`` request's ``system`` starts with tracked AGY identity.

    Used for subagent / custom-prompt coding turns (``coding=True``) and bare
    non-coding / fast-path chat turns (``coding=False``) that omit the stock
    Claude Code opener and would otherwise hit Antigravity completely bare.
    """
    if not isinstance(request, dict):
        return request, False
    if _system_starts_with_agy_identity(request.get("system")):
        return request, False
    ident, _ = _live_agy_prompts(agy_doc)
    body_text = ident["coding_body"] if coding else ident["generic_body"]
    header = f"{body_text}\n{ident['request_priority']}"
    out = deepcopy(request)
    changed = _prepend_system_text(out, header)
    return out, changed


def _strip_billing_header_in_place(system: Any) -> Any:
    """Strip x-anthropic-billing-header lines while preserving list block indices."""
    if isinstance(system, str):
        return _BILLING_HEADER_RE.sub("", system, count=1)
    if isinstance(system, list):
        out = []
        for blk in system:
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                cleaned = _BILLING_HEADER_RE.sub("", blk["text"], count=1)
                if cleaned != blk["text"]:
                    nb = dict(blk)
                    nb["text"] = cleaned if cleaned.strip() else " "
                    out.append(nb)
                    continue
            out.append(blk)
        return out
    return system


def _rewrite_bell_tool_labels(body: dict[str, Any]) -> bool:
    """Translate native Claude tool tags inside workspace bell summary prompts to AGY tool names."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    changed = False

    def _sub_text(text: str) -> str:
        if not _text_has_bell_marker(text):
            return text
        t1 = _BELL_CALL_RE.sub(
            lambda m: m.group(0)[: -len(m.group(1))] + _NATIVE_TO_PRIMARY_NAME[m.group(1)],
            text,
        )
        t2 = _BELL_PENDING_RE.sub(
            lambda m: m.group(0)[: m.start(1) - m.start(0)] + _NATIVE_TO_PRIMARY_NAME[m.group(1)],
            t1,
        )
        return t2

    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            new_c = _sub_text(content)
            if new_c != content:
                msg["content"] = new_c
                changed = True
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    new_t = _sub_text(blk["text"])
                    if new_t != blk["text"]:
                        blk["text"] = new_t
                        changed = True
    return changed


def _adapt_embedded_offload_request(
    body: dict[str, Any],
    *,
    agy_doc: Any = None,
    stock_options: dict[str, Any],
) -> bool:
    """Deep-adapt the serialized Claude Code request inside offload-classifier's payload.

    Strictly preserves:
    - ``/messages/N/...`` indices, content text, and ``tool_use_id`` values
    - ``/tools/K`` array length and indices (via ``preserve_indices=True``)
    - ``current_turn``, attached media blocks, and ``CLOSING`` text
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    first = messages[0]
    if not isinstance(first, dict) or first.get("role") != "user":
        return False
    content = first.get("content")
    if not isinstance(content, list) or not content:
        return False
    block0 = content[0]
    if not isinstance(block0, dict) or block0.get("type") != "text" or not isinstance(block0.get("text"), str):
        return False

    try:
        payload = json.loads(block0["text"])
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or not isinstance(payload.get("request"), dict):
        return False

    embedded = payload["request"]
    changed = False

    # 1. Project embedded tools 1:1 to keep every /tools/K pointer valid.
    tool_renames: dict[str, str] = {}
    if isinstance(embedded.get("tools"), list) and embedded["tools"]:
        proj_tools, active = _EMBEDDED_TOOL_ALGEBRA.project_declarations(
            embedded["tools"], agy_doc=agy_doc, preserve_indices=True,
        )
        if active.native_to_primary:
            embedded["tools"] = proj_tools
            tool_renames = dict(active.native_to_primary)
            if "tool_choice" in embedded:
                embedded["tool_choice"] = _EMBEDDED_TOOL_ALGEBRA.project_tool_choice(
                    embedded["tool_choice"], active
                )
            changed = True

    # 2. Scrub embedded system prompt (billing header + prompt slots + tool mentions + anti-429).
    if "system" in embedded and embedded["system"] is not None:
        sys_val = _strip_billing_header_in_place(embedded["system"])
        sys_val, _report = _EMBEDDED_PROMPT_MAPPER.rewrite_system(
            sys_val, tool_renames=tool_renames, **stock_options,
        )
        if sys_val != embedded["system"]:
            embedded["system"] = sys_val
            changed = True

    if changed:
        block0["text"] = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return changed


def _system_text_len(system: Any) -> int:
    if isinstance(system, str):
        return len(system)
    if isinstance(system, list):
        return sum(
            len(blk["text"])
            for blk in system
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str)
        )
    return 0


def _compact_text_head_tail(text: str, max_chars: int) -> str:
    """Compact oversized automode text for Antigravity flash-lite (<=16k tokens).

    When ``<transcript>...</transcript>`` is present, compacts only the middle inside
    the transcript tags so prefix, tags, head 25% (initial user intent/boundaries),
    tail 75% (recent turns + pending tool call), and trailing output rules stay intact.
    Strictly guarantees ``len(result) <= max_chars`` for all ``max_chars >= 0``.
    """
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    opening, closing = "<transcript>", "</transcript>"
    op_idx = text.find(opening)
    cl_idx = text.rfind(closing)
    if 0 <= op_idx < cl_idx:
        prefix = text[:op_idx + len(opening)]
        inner = text[op_idx + len(opening):cl_idx]
        suffix = text[cl_idx:]
        long_marker = "\n\n[... middle transcript elided ({dropped} chars) for flash-lite 16k window ...]\n\n"
        short_marker = "\n[... elided ...]\n"
        for tmpl, is_fmt in ((long_marker, True), (short_marker, False)):
            m_len = len(tmpl.format(dropped=len(inner))) if is_fmt else len(tmpl)
            inner_budget = max_chars - len(prefix) - len(suffix) - m_len
            if inner_budget >= 64 and inner_budget < len(inner):
                head_b = min(max(16, int(inner_budget * 0.25)), inner_budget - 32)
                tail_b = inner_budget - head_b
                dropped = len(inner) - head_b - tail_b
                marker = tmpl.format(dropped=dropped) if is_fmt else tmpl
                out = f"{prefix}{inner[:head_b]}{marker}{inner[-tail_b:]}{suffix}"
                if len(out) <= max_chars:
                    return out
        # Tight budget where prefix + suffix alone is large: still preserve transcript tags & tail!
        if max_chars > len(opening) + len(closing) + len(short_marker) + 32:
            max_suffix = min(len(suffix), max(len(closing), int(max_chars * 0.4)))
            if max_suffix >= len(suffix):
                kept_suffix = suffix
            else:
                after_close = suffix[len(closing):]
                keep_after = max_suffix - len(closing)
                kept_suffix = closing + (after_close[-keep_after:] if keep_after > 0 else "")
            avail_inner = max_chars - len(opening) - len(kept_suffix) - len(short_marker)
            if avail_inner >= 32:
                head_b = min(max(8, avail_inner // 4), avail_inner - 16)
                tail_b = avail_inner - head_b
                out = f"{opening}{inner[:head_b]}{short_marker}{inner[-tail_b:]}{kept_suffix}"
                if len(out) <= max_chars:
                    return out

    long_marker = "\n\n[... middle content elided ({dropped} chars) for flash-lite 16k window ...]\n\n"
    short_marker = "\n[... elided ...]\n"
    for tmpl, is_fmt in ((long_marker, True), (short_marker, False)):
        m_len = len(tmpl.format(dropped=len(text))) if is_fmt else len(tmpl)
        avail = max_chars - m_len
        if avail >= 64:
            head_b = min(max(16, int(avail * 0.25)), avail - 32)
            tail_b = avail - head_b
            dropped = len(text) - head_b - tail_b
            marker = tmpl.format(dropped=dropped) if is_fmt else tmpl
            out = f"{text[:head_b]}{marker}{text[-tail_b:]}"
            if len(out) <= max_chars:
                return out
    return text[-max_chars:]


def _compact_automode_for_flash_lite(
    body: dict[str, Any],
    *,
    max_chars: int = AGY_FLASH_LITE_MAX_CHARS,
) -> bool:
    """Enforce AGY's <=16k token cap cumulatively across ALL user messages and text blocks.

    Accounts for system prompt size while keeping a safe minimum floor for user content,
    and uses water-filling allocation so short framing/tail-action blocks stay untouched
    while oversized transcript blocks compact cleanly within their combined ceiling.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or max_chars <= 0:
        return False

    slots: list[tuple[int, int | None, str]] = []
    for mi, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            slots.append((mi, None, content))
        elif isinstance(content, list):
            for bi, blk in enumerate(content):
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    slots.append((mi, bi, blk["text"]))
    if not slots:
        return False

    system_chars = _system_text_len(body.get("system"))
    min_user_floor = min(max_chars, 4_000)
    user_budget = max(min_user_floor, max_chars - system_chars)
    total_user = sum(len(t) for _, _, t in slots)
    if total_user <= user_budget:
        return False

    allocs: dict[int, int] = {}
    remaining_indices = list(range(len(slots)))
    remaining_budget = user_budget
    while remaining_indices:
        fair_share = remaining_budget // len(remaining_indices)
        fit = [i for i in remaining_indices if len(slots[i][2]) <= fair_share]
        if not fit:
            base = remaining_budget // len(remaining_indices)
            rem = remaining_budget - base * len(remaining_indices)
            tail_start = len(remaining_indices) - rem
            for pos, idx in enumerate(remaining_indices):
                allocs[idx] = base + (1 if pos >= tail_start else 0)
            break
        for idx in fit:
            length = len(slots[idx][2])
            allocs[idx] = length
            remaining_budget -= length
        remaining_indices = [i for i in remaining_indices if i not in allocs]

    changed = False
    for idx, (mi, bi, text) in enumerate(slots):
        limit = allocs[idx]
        if len(text) > limit:
            compacted = _compact_text_head_tail(text, limit)
            if compacted != text:
                if bi is None:
                    messages[mi]["content"] = compacted
                else:
                    messages[mi]["content"][bi]["text"] = compacted
                changed = True
    return changed



_AUTOMODE_INLINE_BACKTICK_RE = re.compile(r"`[^`\r\n]+`")
_AUTOMODE_SYSTEM_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAnother\s+Claude\s+session\b", re.IGNORECASE), "Another Antigravity session"),
    (re.compile(r"\b([Oo]ther|[Dd]ifferent|[Cc]urrent)\s+Claude\s+session\b"), r"\1 Antigravity session"),
    (re.compile(r"\b([Dd]ifferent|[Cc]urrent)\s+Claude\s+agent\b"), r"\1 Antigravity agent"),
    (re.compile(r"\bClaude\s+Agent\s+SDK\b", re.IGNORECASE), "Antigravity Agent SDK"),
    (re.compile(r"\bClaude-in-Chrome\b", re.IGNORECASE), "Antigravity-in-Chrome"),
    (re.compile(r"\bClaude\s+Desktop\b", re.IGNORECASE), "Antigravity Desktop"),
    (re.compile(r"\bClaude\s+Code\b", re.IGNORECASE), "Antigravity"),
    (re.compile(r"\bAnthropic\b", re.IGNORECASE), "Google DeepMind"),
    (re.compile(r"\bClaude\s+([0-9]+)"), r"Antigravity \1"),
    (re.compile(r"\bclaude-(?:fable|opus|sonnet|haiku)-([A-Za-z0-9_.-]+)"), r"antigravity-\1"),
)


def _scrub_automode_system_text(text: str) -> str:
    """Neutralize Claude/Anthropic branding in classifier system prose outside inline code spans."""
    if not text:
        return text
    parts: list[str] = []
    pos = 0
    for m in _AUTOMODE_INLINE_BACKTICK_RE.finditer(text):
        seg = text[pos:m.start()]
        for pat, repl in _AUTOMODE_SYSTEM_REPLACEMENTS:
            seg = pat.sub(repl, seg)
        parts.append(seg)
        parts.append(m.group(0))
        pos = m.end()
    tail = text[pos:]
    for pat, repl in _AUTOMODE_SYSTEM_REPLACEMENTS:
        tail = pat.sub(repl, tail)
    parts.append(tail)
    return "".join(parts)


def _scrub_automode_system(system: Any) -> tuple[Any, bool]:
    if isinstance(system, str):
        new_s = _scrub_automode_system_text(system)
        return new_s, new_s != system
    if not isinstance(system, list):
        return system, False
    out = []
    changed = False
    for blk in system:
        if isinstance(blk, dict) and blk.get("type") in (None, "text", "input_text") and isinstance(blk.get("text"), str):
            new_t = _scrub_automode_system_text(blk["text"])
            if new_t != blk["text"]:
                blk = {**blk, "text": new_t}
                changed = True
        elif isinstance(blk, str):
            new_t = _scrub_automode_system_text(blk)
            if new_t != blk:
                blk = new_t
                changed = True
        out.append(blk)
    return out, changed

def _is_flash_lite_target(target_model: str) -> bool:
    low = (target_model or "").lower()
    return "flash-lite" in low or "flash_lite" in low


def adapt_specialized_route(
    request: dict[str, Any],
    *,
    role: str,
    agy_identity_openers: tuple[str, ...] = (),
    target_model: str = "",
    agy_doc: Any = None,
    features_doc: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Return a candidate-local Antigravity-adapted copy (Strategy B) for one specialized role."""
    if role not in SPECIALIZED_ROUTES or not isinstance(request, dict):
        return request, False

    out = deepcopy(request)
    changed = False
    stock_options = {
        "identity_openers": agy_identity_openers or tuple(cli_opener_sentences(extracted_cli_prefixes(features_doc))),
        "agy_doc": agy_doc,
        "extra_subagent_openers": extracted_subagent_prompts(features_doc),
        "extra_env_bullet_prefixes": extracted_environment_bullets(features_doc),
    }

    # Identify the raw stock region before role framing inserts its own opener.
    if "system" in out:
        out["system"], changed = rewrite_agy_stock_system(out["system"], **stock_options)

    is_bell = (role == "im-model") and _is_bell_summary_request(out)
    is_followup = (role == "web-search") and _is_followup_search_turn(out)
    identity_block, aux_clause = _role_clauses(
        role, is_bell=is_bell, is_followup_search=is_followup, agy_doc=agy_doc,
    )
    if _ensure_role_framing(out, identity_block=identity_block, aux_clause=aux_clause):
        changed = True

    if role == "im-model" and is_bell:
        if _rewrite_bell_tool_labels(out):
            changed = True
    elif role == "automode-classifier":
        if "system" in out:
            out["system"], sys_scrubbed = _scrub_automode_system(out["system"])
            if sys_scrubbed:
                changed = True
        if _is_flash_lite_target(target_model) and _compact_automode_for_flash_lite(out):
            changed = True
    elif role == "offload-classifier":
        if _adapt_embedded_offload_request(out, agy_doc=agy_doc, stock_options=stock_options):
            changed = True

    return out, changed
