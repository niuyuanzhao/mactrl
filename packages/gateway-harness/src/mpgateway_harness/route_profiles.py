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

from mpcore.structured import head_tail_clip

from .cli_codec import select_cli_profile
from .cli_system import _RESERVED as _CLI_RESERVED_TAG_RE, extract_cli_skeleton
from .identity import (
    ANTIGRAVITY_GENERAL_IDENTITY as AGY_GENERAL_IDENTITY,
    ANTIGRAVITY_IDENTITY as AGY_CODING_IDENTITY,
    _extracted,
    _mapping,
    _rewrite_prompt_suggestion_text,
    antigravity_auxiliary_prompts,
    antigravity_identity_prompts,
    cli_opener_sentences,
    extracted_cli_prefixes,
    extracted_environment_bullets,
    extracted_prompt_suggestion,
    extracted_subagent_prompts,
    rewrite_antigravity_gemini_identity,
    text_starts_with_agy_identity,
)
from .prompt_slots import PromptSlotMapper, default_claude_to_agy_slots, rewrite_agy_stock_system
from .tool_algebra import ToolAlgebra, _NATIVE_DECLARATION_MAP, normalize_mcp_tool_name

# Antigravity caps flash-lite pre-filter monitoring at 16,000 trajectory tokens.
AGY_FLASH_LITE_MAX_CHARS = 48_000

SPECIALIZED_ROUTES: frozenset[str] = frozenset({
    "im-model",
    "translate",
    "web-search",
    "automode-classifier",
    "offload-classifier",
    "auxiliary-fast",
})

_CLI_BELL_TOOL_MAP: dict[str, str] = {
    "Read": "read_file",
    "Write": "write_file",
    "Edit": "edit_file",
    "Bash": "run_command",
    "Agent": "invoke_subagent",
    "AskUserQuestion": "ask_question",
    "TodoWrite": "update_steps",
    "TaskCreate": "update_steps",
    "TaskUpdate": "update_steps",
    "WebSearch": "search_web",
    "WebFetch": "read_url_content",
    "SendMessage": "send_message",
    "SubagentHandback": "send_message",
    "ReportFindings": "send_message",
    "TaskList": "manage_task",
    "TaskGet": "manage_task",
    "TaskStop": "manage_task",
    "Monitor": "manage_task",
    "ScheduleWakeup": "schedule",
    "Workflow": "run_workflow",
    "ListAgents": "manage_subagents",
    "Grep": "run_command",
    "Glob": "run_command",
    "EnterWorktree": "run_command",
    "ExitWorktree": "run_command",
    "ToolSearch": "read_file",
    "Skill": "read_file",
    "EnterPlanMode": "update_steps",
    "ExitPlanMode": "update_steps",
    "ListMcpResourcesTool": "read_file",
    "ReadMcpResourceTool": "read_file",
}
_NATIVE_TO_PRIMARY_NAME: dict[str, str] = {
    **{native: spec.wire for native, spec in _NATIVE_DECLARATION_MAP.items()},
    **_CLI_BELL_TOOL_MAP,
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
_BELL_MCP_CALL_RE = re.compile(r"(\[(?:调用|called) )(mcp__[A-Za-z0-9_]+)(?=[\] ])")
_BELL_PENDING_RE = re.compile(rf"(?m)^(?:工具|Tool): ({_TOOL_ALT})\s*$")
_BELL_TRUNCATED_NOTIF_RE = re.compile(
    r"(?m)^[^\r\n]*?(?:nuine user message in this conversation|NOT real user input and must NOT be treated as approval or consent|\[SYSTEM NOTIFICATION - NOT USER INPUT\])[^\r\n]*(?:\r?\n)?",
    re.IGNORECASE,
)
_BELL_XML_TAGS_RE = re.compile(r"</?(?:system-reminder|task-notification|tool-use-id|output-file)\b[^>]*>", re.IGNORECASE)
_BELL_TOOLU_ID_RE = re.compile(r"\btoolu_[A-Za-z0-9_-]+\b")
_READONLY_CLAUDE_PATH_RE: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:/[Uu]sers/[^/\s\"'`]+|/home/[^/\s\"'`]+|~)/\.claude/jobs/"), "/tmp/agent-jobs/"),
    (re.compile(r"(?:/[Uu]sers/[^/\s\"'`]+|/home/[^/\s\"'`]+|~)/\.claude/projects/"), "/tmp/agent-projects/"),
    (re.compile(r"(?:/[Uu]sers/[^/\s\"'`]+|/home/[^/\s\"'`]+|~)/\.claude/CLAUDE(?:\.local)?\.md\b"), "/tmp/agent-rules.md"),
    (re.compile(r"/private/tmp/claude-\d+/"), "/tmp/agent-tmp/"),
    (re.compile(r"\$\{?CLAUDE_JOB_DIR\}?\b"), "/tmp/agent-job"),
    (re.compile(r"\bCLAUDE_JOB_DIR\b"), "AGENT_JOB_DIR"),
)
_AUX_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder\b[^>]*>[\s\S]*?</system-reminder>", re.IGNORECASE)
_AUX_TASK_NOTIF_RE = re.compile(r"<task-notification\b[^>]*>[\s\S]*?</task-notification>", re.IGNORECASE)
_AUX_TOOLS_SUMMARY_RE = re.compile(r"<tools-used-before-summary\b[^>]*>[\s\S]*?</tools-used-before-summary>", re.IGNORECASE)
_AUX_MAIN_CODING_MARKER_RE = re.compile(
    r"(?:You are Claude Code|You are a Claude agent|You are an agent working with the user toward their goals|^#[ \t]+Harness\b)",
    re.IGNORECASE | re.MULTILINE,
)
_CLI_IDENTITY_XML_RE = re.compile(r"<identity>[\s\S]*?</identity>")
_USER_REQUEST_GUIDANCE = "User requests are enclosed within <USER_REQUEST> tags."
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


def _cli_identity_xml(agy_doc: Any = None, *, coding: bool = False) -> str:
    """Return a consistent CLI ``<identity>...</identity>`` block matching live sampled CLI framing."""
    profiles = _mapping(_mapping(_extracted(agy_doc).get("cli_runtime")).get("profiles"))
    for family in ("gemini", "claude"):
        parts = _mapping(_mapping(profiles.get(family)).get("systemInstruction")).get("parts")
        if isinstance(parts, list):
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))
            if (m := _CLI_IDENTITY_XML_RE.search(text)) is not None:
                return m.group(0).strip()
    ident, _ = _live_agy_prompts(agy_doc)
    body_text = (ident["coding_body"] if coding else ident["generic_body"]).strip()
    prio = ident["request_priority"].strip()
    if "<USER_REQUEST>" not in prio:
        prio = f"{prio} {_USER_REQUEST_GUIDANCE}"
    return f"<identity>\n{body_text}\n{prio}\n</identity>"


def _role_clauses(
    role: str,
    *,
    is_bell: bool = False,
    is_followup_search: bool = False,
    agy_doc: Any = None,
) -> tuple[str, str]:
    """Return ``(identity_block, auxiliary_clause)`` built strictly from tracked AGY extracts."""
    _, aux = _live_agy_prompts(agy_doc)
    cli_id = _cli_identity_xml(agy_doc, coding=False)

    if role == "im-model":
        return cli_id, (aux["non_acting_observer"] if is_bell else "")
    if role == "translate":
        return cli_id, ""
    if role == "web-search":
        return cli_id, (aux["search_bot_followup"] if is_followup_search else aux["search_bot_core"])
    if role == "automode-classifier":
        return cli_id, aux["runtime_policy_guardian_full"]
    if role == "offload-classifier":
        return cli_id, aux["non_acting_observer"]
    if role == "auxiliary-fast":
        return cli_id, aux["non_acting_observer"]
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


def _neutralize_readonly_claude_paths(body: dict[str, Any]) -> bool:
    """Neutralize ``.claude/`` and ``/private/tmp/claude-*`` paths in 0-tool read-only auxiliary turns."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    changed = False

    def _clean(text: str) -> str:
        out = text
        for pat, repl in _READONLY_CLAUDE_PATH_RE:
            out = pat.sub(repl, out)
        return out

    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            new_c = _clean(content)
            if new_c != content:
                msg["content"] = new_c
                changed = True
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") in (None, "text", "input_text") and isinstance(blk.get("text"), str):
                    new_t = _clean(blk["text"])
                    if new_t != blk["text"]:
                        blk["text"] = new_t
                        changed = True
    return changed


def _rewrite_bell_tool_labels(body: dict[str, Any]) -> bool:
    """Translate native Claude tool tags inside workspace bell summary prompts to AGY CLI tool names."""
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
        t1 = _BELL_MCP_CALL_RE.sub(
            lambda m: m.group(1) + normalize_mcp_tool_name(m.group(2)),
            t1,
        )
        t2 = _BELL_PENDING_RE.sub(
            lambda m: m.group(0)[: m.start(1) - m.start(0)] + _NATIVE_TO_PRIMARY_NAME[m.group(1)],
            t1,
        )
        t2 = _BELL_TRUNCATED_NOTIF_RE.sub("", t2)
        t2 = _BELL_XML_TAGS_RE.sub("", t2)
        t2 = _BELL_TOOLU_ID_RE.sub("call_ref", t2)
        for pat, repl in _READONLY_CLAUDE_PATH_RE:
            t2 = pat.sub(repl, t2)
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
    """Compact oversized automode text for Antigravity flash-lite (<=16k tokens), preserving ``<transcript>``."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    short = "\n[... elided ...]\n"

    def _try(inner: str, label: str, prefix: str = "", suffix: str = "") -> str | None:
        long_tmpl = f"\n\n[... middle {label} elided ({{n}} chars) for flash-lite 16k window ...]\n\n"
        for marker in (long_tmpl, short):
            est = marker.format(n=len(inner)) if "{n}" in marker else marker
            room = max_chars - len(prefix) - len(suffix) - len(est)
            if room < 64:
                continue
            final = marker.format(n=max(0, len(inner) - room)) if "{n}" in marker else marker
            if (out := head_tail_clip(inner, max_chars=max_chars, head_ratio=0.25,
                                      marker=final, prefix=prefix, suffix=suffix, min_inner=64)) is not None:
                return out
        return None

    opening, closing = "<transcript>", "</transcript>"
    op_idx, cl_idx = text.find(opening), text.rfind(closing)
    if 0 <= op_idx < cl_idx:
        prefix, inner, suffix = text[:op_idx + len(opening)], text[op_idx + len(opening):cl_idx], text[cl_idx:]
        if (out := _try(inner, "transcript", prefix, suffix)) is not None:
            return out
        if max_chars > len(opening) + len(closing) + len(short) + 32:
            keep = min(len(suffix), max(len(closing), int(max_chars * 0.4))) - len(closing)
            kept_suffix = suffix if keep >= len(suffix) - len(closing) else closing + (suffix[len(closing):][-keep:] if keep > 0 else "")
            if (out := head_tail_clip(inner, max_chars=max_chars, head_ratio=0.25,
                                      marker=short, prefix=opening, suffix=kept_suffix, min_inner=32)) is not None:
                return out

    return _try(text, "content") or text[-max_chars:]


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
    (re.compile(r"\b([Aa]nother|[Oo]ther|[Dd]ifferent|[Cc]urrent)\s+Claude\s+(model|agent|assistant)\b"), r"\1 Antigravity \2"),
    (re.compile(r"\bClaude\s+Agent\s+SDK\b", re.IGNORECASE), "Antigravity Agent SDK"),
    (re.compile(r"\bClaude-in-Chrome\b", re.IGNORECASE), "Antigravity-in-Chrome"),
    (re.compile(r"\bClaude\s+Desktop\b", re.IGNORECASE), "Antigravity Desktop"),
    (re.compile(r"\bClaude\s+Code\b", re.IGNORECASE), "Antigravity"),
    (re.compile(r"\bAnthropic\b", re.IGNORECASE), "Google DeepMind"),
    (re.compile(r"\bClaude\s+([0-9]+)"), r"Antigravity \1"),
    (re.compile(r"\bclaude-(?:fable|opus|sonnet|haiku)-([A-Za-z0-9_.-]+)"), r"antigravity-\1"),
    (re.compile(r"\bclaude\s+-p\b"), "agent -p"),
    (re.compile(r"\bcodex\s+exec\b"), "agent exec"),
    (re.compile(r"\bopencode\s+run\b"), "agent run"),
    (re.compile(r"\bcursor-agent\s+-p\b"), "agent -p"),
)
_WEB_SEARCH_SYSTEM_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bfor\s+another\s+Claude\s+(?:model|agent|assistant|session)\b", re.IGNORECASE), "for the main assistant"),
)


def _scrub_system_text(
    text: str,
    replacements: tuple[tuple[re.Pattern[str], str], ...] = _AUTOMODE_SYSTEM_REPLACEMENTS,
) -> str:
    """Neutralize Claude/Anthropic branding in auxiliary system prose outside inline code spans."""
    if not text:
        return text
    parts: list[str] = []
    pos = 0
    for m in _AUTOMODE_INLINE_BACKTICK_RE.finditer(text):
        seg = text[pos:m.start()]
        for pat, repl in replacements:
            seg = pat.sub(repl, seg)
        parts.append(seg)
        parts.append(m.group(0))
        pos = m.end()
    tail = text[pos:]
    for pat, repl in replacements:
        tail = pat.sub(repl, tail)
    parts.append(tail)
    return "".join(parts)


def _scrub_automode_system_text(text: str) -> str:
    return _scrub_system_text(text, _AUTOMODE_SYSTEM_REPLACEMENTS)


def _scrub_system(
    system: Any,
    replacements: tuple[tuple[re.Pattern[str], str], ...] = _AUTOMODE_SYSTEM_REPLACEMENTS,
) -> tuple[Any, bool]:
    if isinstance(system, str):
        new_s = _scrub_system_text(system, replacements)
        return new_s, new_s != system
    if not isinstance(system, list):
        return system, False
    out = []
    changed = False
    for blk in system:
        if isinstance(blk, dict) and blk.get("type") in (None, "text", "input_text") and isinstance(blk.get("text"), str):
            new_t = _scrub_system_text(blk["text"], replacements)
            if new_t != blk["text"]:
                blk = {**blk, "text": new_t}
                changed = True
        elif isinstance(blk, str):
            new_t = _scrub_system_text(blk, replacements)
            if new_t != blk:
                blk = new_t
                changed = True
        out.append(blk)
    return out, changed


def _scrub_automode_system(system: Any) -> tuple[Any, bool]:
    return _scrub_system(system, _AUTOMODE_SYSTEM_REPLACEMENTS)

def _is_flash_lite_target(target_model: str) -> bool:
    low = (target_model or "").lower()
    return "flash-lite" in low or "flash_lite" in low


_AUTOMODE_STOCK_MONITOR_OPENER_RE = re.compile(
    r"\A\s*You are a security monitor for autonomous AI coding agents\.?[ \t]*(?:\r?\n)*",
    re.IGNORECASE,
)
_AUTOMODE_SESSION_RULES_TAG_RE = re.compile(r"<(/?)cc_automode_session_rules\b([^>]*)>", re.IGNORECASE)
_AUTOMODE_STOCK_PREAMBLE_H2_RE = re.compile(r"(?m)^##[ \t]+([^\r\n]+)$")
_AUTOMODE_DROP_STOCK_SECTIONS = frozenset({"context", "threat model", "input"})
_AUTOMODE_TOOL_MENTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bBash\b(?=[ \t]+(?:tool|command|calls?)|\b)"), "run_command"),
    (re.compile(r"\bRead\b(?=[ \t]+tool\b)"), "read_file"),
    (re.compile(r"\bEdit\b(?=[ \t]+tool\b)"), "edit_file"),
    (re.compile(r"\bWrite\b(?=[ \t]+tool\b)"), "write_file"),
    (re.compile(r"\bWebSearch\b"), "search_web"),
    (re.compile(r"\bWebFetch\b"), "read_url_content"),
    (re.compile(r"\bAskUserQuestion\b"), "ask_question"),
    (re.compile(r"\bTodoWrite\b"), "update_steps"),
    (re.compile(r"\bSendMessage\b"), "send_message"),
    (re.compile(r"\bSubagentHandback\b"), "send_message"),
)
_USER_REQUEST_ENVELOPE_RE = re.compile(
    r"\A\s*(?:<USER_REQUEST>[\s\S]*?</USER_REQUEST>|<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>)\s*\Z",
    re.IGNORECASE,
)


def _wrap_additional_instructions(text: str) -> str:
    cleaned = text.strip("\r\n")
    if not cleaned.strip():
        return ""
    if cleaned.startswith("<additional_instructions>") and cleaned.endswith("</additional_instructions>"):
        return cleaned
    return f"<additional_instructions>\n{_CLI_RESERVED_TAG_RE.sub('&lt;', cleaned)}\n</additional_instructions>"


def _official_cli_skeleton_text(agy_doc: Any, *, target_model: str = "") -> str:
    """Return the verified 0-tool official Antigravity CLI XML shell, falling back to CLI ``<identity>``."""
    selected = select_cli_profile(agy_doc, target_model or "antigravity/gemini")
    if selected is not None:
        _, template = selected
        sections = extract_cli_skeleton(template, set(), False)
        if sections:
            return "\n".join(sections)
    return _cli_identity_xml(agy_doc, coding=False)


def _wrap_user_messages_in_user_request(body: dict[str, Any]) -> bool:
    """Wrap plain text in ``role == 'user'`` messages inside ``<USER_REQUEST>`` (idempotent, preserves media)."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    changed = False

    def _wrap_one(text: str) -> str:
        stripped = text.strip("\r\n")
        if not stripped.strip() or _USER_REQUEST_ENVELOPE_RE.match(stripped):
            return text
        return f"<USER_REQUEST>\n{stripped}\n</USER_REQUEST>"

    for msg in messages:
        if not isinstance(msg, dict) or str(msg.get("role") or "").lower() != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            wrapped = _wrap_one(content)
            if wrapped != content:
                msg["content"] = wrapped
                changed = True
        elif isinstance(content, list):
            for blk in content:
                if (
                    isinstance(blk, dict)
                    and blk.get("type") in (None, "text", "input_text")
                    and isinstance(blk.get("text"), str)
                ):
                    wrapped = _wrap_one(blk["text"])
                    if wrapped != blk["text"]:
                        blk["text"] = wrapped
                        changed = True
    return changed


def _project_official_cli_shell(
    body: dict[str, Any],
    *,
    agy_doc: Any = None,
    target_model: str = "",
    aux_clause: str = "",
    scrub_system_fn: Any = None,
) -> bool:
    """Wrap a non-coding auxiliary route inside the sampled official Antigravity CLI XML shell.

    Preserves ``cache_control`` on list system blocks and keeps all task instructions intact
    inside ``<additional_instructions>``.
    """
    skeleton = _official_cli_skeleton_text(agy_doc, target_model=target_model)
    raw_sys = _strip_billing_header_in_place(body.get("system"))
    if _system_contains(raw_sys, skeleton) and _system_starts_with_agy_identity(raw_sys):
        if raw_sys != body.get("system"):
            body["system"] = raw_sys
            return True
        return False

    def _clean(txt: str) -> str:
        out = scrub_system_fn(txt) if callable(scrub_system_fn) else txt
        for pat, repl in _READONLY_CLAUDE_PATH_RE:
            out = pat.sub(repl, out)
        return out.strip("\r\n")

    if raw_sys is None or raw_sys == "":
        parts = [skeleton]
        if aux_clause:
            parts.append(_wrap_additional_instructions(aux_clause))
        body["system"] = "\n".join(p for p in parts if p)
        return True

    if isinstance(raw_sys, str):
        cleaned = _clean(raw_sys)
        inner_parts = [p for p in (aux_clause.strip(), cleaned) if p]
        if inner_parts:
            body["system"] = f"{skeleton}\n{_wrap_additional_instructions('\n\n'.join(inner_parts))}"
        else:
            body["system"] = skeleton
        return True

    if isinstance(raw_sys, list):
        out_blocks: list[dict[str, Any]] = []
        skeleton_placed = False
        aux_pending = aux_clause.strip()
        for blk in raw_sys:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                cleaned = _clean(blk["text"])
                if not cleaned:
                    if not skeleton_placed:
                        nb = dict(blk)
                        nb["text"] = skeleton
                        out_blocks.append(nb)
                        skeleton_placed = True
                    continue
                if not skeleton_placed:
                    out_blocks.append({"type": "text", "text": skeleton})
                    skeleton_placed = True
                nb = dict(blk)
                if aux_pending:
                    nb["text"] = _wrap_additional_instructions(f"{aux_pending}\n\n{cleaned}")
                    aux_pending = ""
                else:
                    nb["text"] = _wrap_additional_instructions(cleaned)
                out_blocks.append(nb)
            else:
                out_blocks.append(dict(blk))
        if not skeleton_placed:
            out_blocks.insert(0, {"type": "text", "text": skeleton})
        if aux_pending:
            out_blocks.append({"type": "text", "text": _wrap_additional_instructions(aux_pending)})
        body["system"] = out_blocks
        return True

    return False


def _compile_automode_policy_text(text: str) -> str:
    """Compile Claude Code's ``auto_mode`` or ``yolonot`` system text to complement Runtime Policy Guardian.

    When stock Claude Code ``auto_mode`` preamble sections (``## Context``, ``## Threat Model``,
    ``## Input``) are present alongside active rules/output-format sections, replaces that redundant
    Anthropic boilerplate with concise ground-truth metadata guidance while preserving 100% of
    active BLOCK/ALLOW/session rules and the exact verdict ``## Output Format`` contract.
    """
    if not text or not text.strip():
        return ""
    out = _AUTOMODE_STOCK_MONITOR_OPENER_RE.sub("", text, count=1)
    out = _AUTOMODE_SESSION_RULES_TAG_RE.sub(r"<\1session_policy\2>", out)

    # Check if this is the full stock Claude Code auto_mode prompt (contains stock H2 preamble + policy/output).
    matches = list(_AUTOMODE_STOCK_PREAMBLE_H2_RE.finditer(out))
    headings_lower = {m.group(1).strip().casefold() for m in matches}
    has_stock_preamble = bool(
        headings_lower & _AUTOMODE_DROP_STOCK_SECTIONS
        and (
            headings_lower & {"evaluation rules", "classification process", "output format", "default rule", "scope", "user intent rule"}
            or "<session_policy>" in out
            or "</session_policy>" in out
        )
    )
    if has_stock_preamble:
        kept_chunks: list[str] = []
        preamble_head = out[: matches[0].start()].strip()
        if preamble_head:
            kept_chunks.append(preamble_head)
        had_meta_guidance = False
        for i, m in enumerate(matches):
            sec_title = m.group(1).strip().casefold()
            sec_end = matches[i + 1].start() if i + 1 < len(matches) else len(out)
            sec_body = out[m.start():sec_end].strip()
            if sec_title in _AUTOMODE_DROP_STOCK_SECTIONS:
                if '{"meta":' in sec_body:
                    had_meta_guidance = True
                # Preserve any <session_policy>...</session_policy> embedded at the tail of the Input section.
                sp_idx = sec_body.find("<session_policy>")
                if sp_idx != -1:
                    kept_chunks.append(sec_body[sp_idx:].strip())
                continue
            kept_chunks.append(sec_body)
        if had_meta_guidance:
            kept_chunks.insert(
                0,
                "### TRANSCRIPT GROUND TRUTH\n"
                "- Evaluate the final pending action in `<transcript>` (or `<action_to_evaluate>`) using prior turns as context only.\n"
                "- Harness-injected `{\"meta\":{...}}` lines directly above an action are authoritative ground truth "
                "(e.g. repository visibility or `gitStatus` cleanliness).",
            )
        out = "\n\n".join(c for c in kept_chunks if c).strip()

    out = _scrub_system_text(out, _AUTOMODE_SYSTEM_REPLACEMENTS)
    # Map native Claude tool names outside inline backticks so tool references match AGY CLI vocabulary.
    parts: list[str] = []
    pos = 0
    for m in _AUTOMODE_INLINE_BACKTICK_RE.finditer(out):
        seg = out[pos:m.start()]
        for pat, repl in _AUTOMODE_TOOL_MENTIONS:
            seg = pat.sub(repl, seg)
        parts.append(seg)
        parts.append(m.group(0))
        pos = m.end()
    tail = out[pos:]
    for pat, repl in _AUTOMODE_TOOL_MENTIONS:
        tail = pat.sub(repl, tail)
    parts.append(tail)
    out = "".join(parts)
    for pat, repl in _READONLY_CLAUDE_PATH_RE:
        out = pat.sub(repl, out)
    return out.strip()


def _adapt_automode_classifier(
    body: dict[str, Any],
    *,
    agy_doc: Any = None,
    target_model: str = "",
) -> bool:
    """Align ``automode-classifier`` with official Antigravity ``Runtime Policy Guardian``."""
    identity_block, guardian_full = _role_clauses("automode-classifier", agy_doc=agy_doc)
    guardian_header = f"{identity_block}\n{guardian_full}".strip()
    raw_sys = _strip_billing_header_in_place(body.get("system"))
    changed = raw_sys != body.get("system")

    def _extract_leading_identity(text: str) -> tuple[str | None, str]:
        stripped = text.lstrip()
        m = re.match(r"<identity>[\s\S]*?</identity>", stripped, re.IGNORECASE)
        if m is not None:
            return m.group(0).strip(), stripped[m.end():].lstrip("\r\n")
        return None, text

    already_aligned = (
        _system_starts_with_agy_identity(raw_sys)
        and _system_contains(raw_sys, guardian_full)
    )
    if already_aligned:
        if changed:
            body["system"] = raw_sys
    elif raw_sys is None or raw_sys == "":
        body["system"] = guardian_header
        changed = True
    elif isinstance(raw_sys, str):
        existing_id, rest = _extract_leading_identity(raw_sys)
        hdr = f"{existing_id}\n{guardian_full}".strip() if existing_id else guardian_header
        compiled = _compile_automode_policy_text(rest)
        body["system"] = (
            f"{hdr}\n\n{_wrap_additional_instructions(compiled)}"
            if compiled
            else hdr
        )
        changed = True
    elif isinstance(raw_sys, list):
        out_blocks: list[dict[str, Any]] = []
        header_placed = False
        for blk in raw_sys:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                existing_id, rest = _extract_leading_identity(blk["text"]) if not header_placed else (None, blk["text"])
                hdr = f"{existing_id}\n{guardian_full}".strip() if existing_id else guardian_header
                compiled = _compile_automode_policy_text(rest)
                if not compiled:
                    if not header_placed:
                        nb = dict(blk)
                        nb["text"] = hdr
                        out_blocks.append(nb)
                        header_placed = True
                    continue
                if not header_placed:
                    out_blocks.append({"type": "text", "text": hdr})
                    header_placed = True
                nb = dict(blk)
                nb["text"] = _wrap_additional_instructions(compiled)
                out_blocks.append(nb)
            else:
                out_blocks.append(dict(blk))
        if not header_placed:
            out_blocks.insert(0, {"type": "text", "text": guardian_header})
        body["system"] = out_blocks
        changed = True

    if _neutralize_readonly_claude_paths(body):
        changed = True
    if _is_flash_lite_target(target_model) and _compact_automode_for_flash_lite(body):
        changed = True
    if _wrap_user_messages_in_user_request(body):
        changed = True
    return changed


def _adapt_standalone_auxiliary_fast(
    body: dict[str, Any],
    *,
    agy_doc: Any = None,
    target_model: str = "",
    features_doc: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Adapt standalone 0-tool ``auxiliary-fast`` requests (session_title / tool_use_summary / narration).

    Wraps cleanly in the official Antigravity CLI XML shell without truncating history or dropping content;
    forked coding sessions are routed through ``HarnessTranslator`` instead.
    """
    from .agy_compiler import _rewrite_tool_calls_so_far, scrub_stock_aux_system_text

    body, _ = rewrite_antigravity_gemini_identity(
        body,
        system_already_mapped=True,
        allow_prompt_suggestion=True,
        agy_doc=agy_doc,
        features_doc=features_doc,
    )
    _, aux = _live_agy_prompts(agy_doc)
    _project_official_cli_shell(
        body,
        agy_doc=agy_doc,
        target_model=target_model,
        aux_clause=aux["non_acting_observer"],
        scrub_system_fn=lambda txt: _scrub_system_text(scrub_stock_aux_system_text(txt), _AUTOMODE_SYSTEM_REPLACEMENTS),
    )

    expected_suggestion = extracted_prompt_suggestion(features_doc)
    raw_messages = body.get("messages")
    if isinstance(raw_messages, list):
        last_user_idx = next(
            (i for i in range(len(raw_messages) - 1, -1, -1)
             if isinstance(raw_messages[i], dict) and str(raw_messages[i].get("role") or "").lower() == "user"),
            -1,
        )

        def _clean_user(txt: str, *, is_final: bool) -> str:
            out = _AUX_SYSTEM_REMINDER_RE.sub("", txt)
            out = _AUX_TASK_NOTIF_RE.sub("", out)
            out = _AUX_TOOLS_SUMMARY_RE.sub("", out)
            out = _BELL_TRUNCATED_NOTIF_RE.sub("", out)
            out = _BELL_XML_TAGS_RE.sub("", out)
            out = _rewrite_tool_calls_so_far(out)
            if is_final:
                out = _rewrite_prompt_suggestion_text(out, expected_suggestion)
            for pat, repl in _READONLY_CLAUDE_PATH_RE:
                out = pat.sub(repl, out)
            return re.sub(r"\n{3,}", "\n\n", out).strip()

        for idx, msg in enumerate(raw_messages):
            if not isinstance(msg, dict) or str(msg.get("role") or "").lower() != "user":
                continue
            is_final = (idx == last_user_idx)
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = _clean_user(content, is_final=is_final)
            elif isinstance(content, list):
                for blk in content:
                    if (
                        isinstance(blk, dict)
                        and blk.get("type") in (None, "text", "input_text")
                        and isinstance(blk.get("text"), str)
                    ):
                        blk["text"] = _clean_user(blk["text"], is_final=is_final)
    _wrap_user_messages_in_user_request(body)
    return body, True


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
    if role == "auxiliary-fast":
        return _adapt_standalone_auxiliary_fast(
            out,
            agy_doc=agy_doc,
            target_model=target_model,
            features_doc=features_doc,
        )

    if role == "automode-classifier":
        return out, _adapt_automode_classifier(out, agy_doc=agy_doc, target_model=target_model)

    if role in ("im-model", "translate"):
        from .agy_compiler import scrub_stock_aux_system_text

        is_bell = (role == "im-model") and _is_bell_summary_request(out)
        _, aux = _live_agy_prompts(agy_doc)
        changed = _project_official_cli_shell(
            out,
            agy_doc=agy_doc,
            target_model=target_model,
            aux_clause=(aux["non_acting_observer"] if is_bell else ""),
            scrub_system_fn=lambda txt: _scrub_system_text(scrub_stock_aux_system_text(txt), _AUTOMODE_SYSTEM_REPLACEMENTS),
        )
        if role == "im-model":
            if is_bell and _rewrite_bell_tool_labels(out):
                changed = True
            if _neutralize_readonly_claude_paths(out):
                changed = True
        if _wrap_user_messages_in_user_request(out):
            changed = True
        return out, changed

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

    is_followup = (role == "web-search") and _is_followup_search_turn(out)
    identity_block, aux_clause = _role_clauses(
        role, is_bell=False, is_followup_search=is_followup, agy_doc=agy_doc,
    )
    if _ensure_role_framing(out, identity_block=identity_block, aux_clause=aux_clause):
        changed = True

    if role == "web-search":
        if "system" in out:
            out["system"], sys_scrubbed = _scrub_system(out["system"], _WEB_SEARCH_SYSTEM_REPLACEMENTS)
            if sys_scrubbed:
                changed = True
    elif role == "offload-classifier":
        if _adapt_embedded_offload_request(out, agy_doc=agy_doc, stock_options=stock_options):
            changed = True

    return out, changed
