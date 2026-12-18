"""Unified HarnessTranslator facade matching UCP's /v1/messages request/response lifecycle.

Integration contract (3 calls total):
    decision = translator.prepare_request(req)
    if decision.action == "halt":
        # Unmitigable upstream update broke a core contract -> circuit-broken & notified!
        # Surface decision.halt_notice cleanly (fail-closed) until updated & reset.
    elif decision.action == "intercept":
        # Return decision.intercept.sse_bytes() (streaming) or
        # decision.intercept.synthetic_message (non-streaming) locally without calling upstream.
    else:
        # Send decision.body upstream.
        # Streaming path: flt = translator.create_stream_filter(decision.binding, commit_gate_policy=...)
        # Aggregated path: out_msg = translator.translate_response(decision.binding, msg)

Both streaming and aggregated response paths share the EXACT same tool algebra,
RecentReadIndex dynamic downgrade, optimistic Edit registration, and ContinuationEngine,
guaranteeing strict behavioral parity.
"""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import contextvars
from copy import deepcopy
from dataclasses import dataclass
import functools
import inspect
import logging
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterator, Literal

from .agy_compiler import (
    _READ_BEFORE_SUMMARY_RE,
    _TOOLS_USED_BEFORE_SUMMARY_RE,
    compile_messages_to_agy_envelopes,
    compile_system_to_agy_xml,
)
from .cli_codec import (
    CALLER_ID_PLACEHOLDER,
    CliToolMap,
    cli_caller_id,
    project_cli_request,
    record_cli_call_origin,
    select_cli_profile,
    select_cli_subagent,
)
from .cli_system import project_cli_system
from .commit_gate import CommitGatePolicy
from .continuation import (
    ContinuationEngine,
    InterceptDecision,
    OptimisticCallRecord,
    step1_id,
    try_downgrade_plan_from_reads,
)
from .drift_guard import DriftGuard, DriftVerdict, HaltNotice
from .dynamic_tier import RecentReadIndex
from . import identity
from .prompt_slots import (
    PromptSlotMapper,
    SlotReport,
    _fence_segments,
    _rewrite_tool_mentions,
    default_claude_to_agy_slots,
)
from .stream_buffer import (
    BufferLimits,
    StreamToolFilter,
    _codec_error_payload,
    _early_start_native_name,
    _fallback_tool_name,
    _new_tool_call_id,
    _non_object_input_failure,
)
from .tool_algebra import (
    _BUILTIN_ALIAS_MAP,
    _DROPPED_DECLARATION_NAMES,
    _NATIVE_DECLARATION_MAP,
    ActiveToolMap,
    CodecFailure,
    ContinuationPlan,
    DirectCall,
    FanoutCalls,
    PassthroughCall,
    ToolAlgebra,
    _auto_snake_alias,
    fanout_child_id,
)

_NATIVE_PRIMARY_DEFAULTS: dict[str, str] = {
    native: primary for native, (primary, _, _) in _NATIVE_DECLARATION_MAP.items()
}

_UNMAPPED_DESC_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_./-])Anthropic's official CLI for Claude(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "Antigravity"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude Agent SDK(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "Antigravity SDK"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude Code['’]s(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "Antigravity's"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude Code(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "Antigravity"),
    (re.compile(r"https?://claude\.ai(?:/[^\s)\"'>]*)?", re.IGNORECASE), "the host workspace"),
    (re.compile(r"(?<![A-Za-z0-9_.-])claude\.ai(?:/[^\s)\"'>]*)?", re.IGNORECASE), "the host workspace"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Anthropic['’]s(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "Google Deepmind's"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Anthropic(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "Google Deepmind"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude['’]s(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])"), "Antigravity's"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])"), "Antigravity"),
    (re.compile(r"(?<![/~A-Za-z0-9_.-])\.claude/agents/\*\.md"), "agent definition files"),
    (re.compile(r"(?<![/~A-Za-z0-9_.-])\.claude/worktrees/"), "isolated worktree directories"),
    (re.compile(r"(?<![/~A-Za-z0-9_.-])\.claude/workflows/"), "workflow definition files"),
    (re.compile(r"(?<![/~A-Za-z0-9_.-])CLAUDE\.md(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"), "project instructions"),
    (re.compile(r"<(/?)system-reminder>", re.IGNORECASE), r"<\1SYSTEM_MESSAGE>"),
)

_SKILL_DESC_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude Code harness(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "workspace harness"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude Approvals(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])", re.IGNORECASE), "workspace approvals"),
    (re.compile(r"(?<![A-Za-z0-9_./-])Claude is to(?![A-Za-z0-9_/-])"), "The assistant is to"),
    (re.compile(r"(?<![A-Za-z0-9_./-])broken CLAUDE\.md rules(?![A-Za-z0-9_/-])", re.IGNORECASE), "broken project instruction rules"),
    (re.compile(r"(?<![A-Za-z0-9_.-])~/\.claude/keybindings\.json(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"), "workspace keybindings.json"),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:~/)?\.claude/settings\.json(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"), "workspace settings.json"),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:~/)?\.claude/approvals\.yml(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"), "approvals.yml"),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:~/)?\.claude/classifiers/"), "classifiers/"),
)

_DEFERRED_TOOLS_HEADER = (
    r"The following deferred tools are (?:now )?available via ToolSearch\. "
    r"Their schemas are NOT loaded[^\r\n]*:[ \t]*"
    r"|The following tools were loaded earlier in this conversation, "
    r"but their schemas are no longer in your context\.[^\r\n]*:[ \t]*"
)
_DEFERRED_TOOL_LINE_RE = re.compile(r"([ \t]*(?:-[ \t]+)?)([A-Za-z][A-Za-z0-9_:-]*)([ \t]*(?:\r\n?|\n|\Z))")
_SKILL_LISTING_HEADER = r"The following skills are available for use with the Skill tool[^\r\n]*"
_AGENT_TYPES_HEADER = r"(?:Available agent types|New agent types are now available) for the Agent tool[^\r\n]*"
_LIST_BULLET_LINE_RE = re.compile(
    r"([ \t]*-[ \t]+)((?:[^\s:]|:[^\s:])+(?:[ \t]+\([^)\r\n]+\))?)(:[ \t]+)(.*?)(\r\n?|\n|\Z)"
)
_CONT_LINE_RE = re.compile(r"([ \t]*)(\S.*?)(\r\n?|\n|\Z)")
_BLANK_LINE_RE = re.compile(r"[ \t]*(?:\r\n?|\n)")
_LIST_STOP = (
    r'</system-reminder(?:\s+id="[^"]*")?>|<tools-used-before-summary>|#[ \t]+|'
    r"The following deferred tools are (?:now )?available via |"
    r"The following skills are available for use with the |"
    r"Available agent types for the |"
    r"New agent types are now available for the |"
    r"The task tools haven't been used recently\.|"
    r"Note: [^\r\n]+ was (?:read(?: or changed)?|changed) before (?:the last|this) conversation was summarized"
)
_AGENT_TOOLS_PAREN_RE = re.compile(r"([ \t]*\(Tools:[ \t]*)([^)\r\n]+)(\))")
_CLAUDE_API_SKILL_DESC = (
    "Reference documentation for building applications with the model API, "
    "official SDKs, tool use, streaming, and agent workflows."
)
_CLAUDE_CODE_GUIDE_DESC = (
    "Use this agent when the user asks questions about CLI workspace features, hooks, "
    "slash commands, MCP servers, settings, IDE integrations, keyboard shortcuts, "
    "the Agent SDK, API usage, or plugin evaluations."
)
_GENERIC_BUILTIN_GUIDE_DESC = "Use this agent for workspace configuration and documentation assistance."
_GUIDE_EXTRA_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"`claude\s+[^`\r\n]+`", re.IGNORECASE), "workspace CLI commands"),
    (re.compile(r"\bclaude-(?:fable|opus|sonnet|haiku)-[a-z0-9._-]+", re.IGNORECASE), "workspace-model"),
    (re.compile(r"\bCLAUDE_JOB_DIR\b"), "WORKSPACE_JOB_DIR"),
)
_RESIDUAL_BRAND_RE = re.compile(r"\b(?:claude|anthropic)\b", re.IGNORECASE)


@dataclass(frozen=True)
class ClaudeProtocolOverlay:
    """Optional live-extracted Claude Code protocols injected per request by the gateway."""

    subagent_openers: tuple[str, ...] = ()
    env_bullet_prefixes: tuple[str, ...] = ()
    agent_headers: tuple[str, ...] = ()
    deferred_headers: tuple[str, ...] = ()
    skill_headers: tuple[str, ...] = ()
    agent_guide_names: tuple[str, ...] = ()


_ACTIVE_PROTOCOL_OVERLAY: contextvars.ContextVar[ClaudeProtocolOverlay | None] = (
    contextvars.ContextVar("ucp_claude_protocol_overlay", default=None)
)


@contextlib.contextmanager
def use_claude_protocol_overlay(overlay: ClaudeProtocolOverlay | None) -> Iterator[None]:
    """Bind live Claude Code protocol definitions for the duration of a translation call."""
    token = _ACTIVE_PROTOCOL_OVERLAY.set(overlay)
    try:
        yield
    finally:
        _ACTIVE_PROTOCOL_OVERLAY.reset(token)


def _merge_unique_strings(primary: tuple[str, ...], secondary: tuple[str, ...]) -> tuple[str, ...]:
    if not primary:
        return secondary
    if not secondary:
        return primary
    out = list(primary)
    for item in secondary:
        if item not in out:
            out.append(item)
    return tuple(out)


def _normalize_extra_headers(headers: tuple[str, ...]) -> tuple[str, ...]:
    seen = {h.strip() for h in headers if isinstance(h, str) and h.strip()}
    return tuple(sorted(seen, key=len, reverse=True))


@functools.lru_cache(maxsize=96)
def _listing_pattern(kind: str, extra_headers: tuple[str, ...]) -> re.Pattern[str]:
    base = {"deferred": _DEFERRED_TOOLS_HEADER, "skill": _SKILL_LISTING_HEADER,
            "agent": _AGENT_TYPES_HEADER, "stop": _LIST_STOP}[kind]
    if extra_headers:
        extra = "|".join(re.escape(header) for header in extra_headers)
        base = rf"{base}|{extra}" if kind == "stop" else rf"{base}|(?:{extra})[^\r\n]*"
    if kind == "stop":
        return re.compile(rf"(?:{base})")
    return re.compile(rf"(?<![^\r\n])(?:{base})(?:\r\n?|\n)")



_TASK_TOOLS_REMINDER_RE = re.compile(
    r"(?<![^\r\n])(The task tools haven't been used recently\. "
    r"If you're working on tasks that would benefit from tracking progress, consider using )"
    r"(TaskCreate)( to add new tasks and )(TaskUpdate)( to update task status[^\r\n]*)"
)
_TASK_TAIL_TOKEN_RE = re.compile(r"\b(TaskCreate|TaskUpdate|TaskList|TaskGet|TaskStop)\b")
_CALLED_TOOL_HEADER_RE = re.compile(
    r"(Called the )([A-Za-z][A-Za-z0-9_]*)( tool with the following input:)(?=[ \t\r\n]|\Z)"
)
_RESULT_TOOL_HEADER_RE = re.compile(
    r"(Result of calling the )([A-Za-z][A-Za-z0-9_]*)( tool:)(?=[ \t\r\n]|\Z)"
)
_SYSTEM_REMINDER_RE = re.compile(
    r'(<system-reminder(?:\s+id="[^"]*")?>)([\s\S]*?)(</system-reminder(?:\s+id="[^"]*")?>)',
    re.IGNORECASE,
)
_PEER_ENVELOPE_RE = re.compile(
    r"<(agent-message|cross-session-message)\b[^>]*>[\s\S]*?</\1>"
)


def _scrub_description_text(text: str, tool_renames: dict[str, str]) -> str:
    out = text
    for pat, dst in _UNMAPPED_DESC_REPLACEMENTS:
        out = pat.sub(dst, out)
    if tool_renames:
        out, _ = _rewrite_tool_mentions(out, tool_renames)
    return out


_MAX_SCHEMA_SCRUB_DEPTH = 32


def _scrub_schema_descriptions(
    schema: Any,
    renames: dict[str, str],
    *,
    _depth: int = 0,
) -> None:
    """Recursively scrub ``description`` fields inside JSON Schema nodes only.

    Never alters property keys, types, enums, consts, patterns, defaults, or ``required``.
    """
    if _depth > _MAX_SCHEMA_SCRUB_DEPTH or not isinstance(schema, dict):
        return
    desc = schema.get("description")
    if isinstance(desc, str) and desc:
        schema["description"] = _scrub_description_text(desc, renames)

    for map_key in ("properties", "$defs", "definitions", "patternProperties", "dependentSchemas"):
        sub_map = schema.get(map_key)
        if isinstance(sub_map, dict):
            for sub in sub_map.values():
                if isinstance(sub, dict):
                    _scrub_schema_descriptions(sub, renames, _depth=_depth + 1)

    for single_key in ("additionalProperties", "not", "if", "then", "else", "contains"):
        sub = schema.get(single_key)
        if isinstance(sub, dict):
            _scrub_schema_descriptions(sub, renames, _depth=_depth + 1)

    items = schema.get("items")
    if isinstance(items, dict):
        _scrub_schema_descriptions(items, renames, _depth=_depth + 1)
    elif isinstance(items, list):
        for sub in items:
            if isinstance(sub, dict):
                _scrub_schema_descriptions(sub, renames, _depth=_depth + 1)

    for list_key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        branches = schema.get(list_key)
        if isinstance(branches, list):
            for sub in branches:
                if isinstance(sub, dict):
                    _scrub_schema_descriptions(sub, renames, _depth=_depth + 1)


def _scrub_unmapped_tool_descriptions(
    projected_tools: list[dict[str, Any]],
    active: ActiveToolMap,
) -> None:
    """Scrub Claude Code harness mentions & sync tool names in alias and MCP tool descriptions.

    Skips only the semantic AGY tools whose descriptions are freshly synthesized by
    ``ToolAlgebra``. Recursively descends into nested ``input_schema`` definitions
    (``properties``, ``items``, ``anyOf``/``oneOf``/``allOf``, ``additionalProperties``,
    ``$defs``/``definitions``) while never altering property keys, enums, or ``required``
    lists so tool execution remains 100% lossless.
    """
    renames = active.native_to_primary
    semantic_upstream = active.semantic_upstream_enabled
    for tool in projected_tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("name") in semantic_upstream:
            continue
        desc = tool.get("description")
        if isinstance(desc, str) and desc:
            tool["description"] = _scrub_description_text(desc, renames)
        schema = tool.get("input_schema")
        if isinstance(schema, dict):
            _scrub_schema_descriptions(schema, renames)


_DEFERRED_HEADER_MCP_EXAMPLE_RE = re.compile(r"\bmcp__([A-Za-z0-9_-]+?)__(?=\*|\b|[\"'\s])")
_DEFERRED_WILDCARD_LINE_RE = re.compile(
    r"([ \t]*(?:-[ \t]+)?)mcp__([A-Za-z0-9_-]+)__\*([ \t]*\(\d+\))([ \t]*(?:\r\n?|\n|\Z))"
)


def _scrub_deferred_header_mcp_examples(hdr_text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        srv = re.sub(r"^claude_ai_", "workspace_", m.group(1), flags=re.IGNORECASE)
        srv = re.sub(r"__+", "_", srv)
        return f"mcp_{srv}_"
    return _DEFERRED_HEADER_MCP_EXAMPLE_RE.sub(_repl, hdr_text)


def _map_tool_token(
    tok: str,
    active: ActiveToolMap,
    *,
    fallback_native_defaults: bool = False,
    fallback_auto_snake: bool = False,
) -> str:
    if not tok:
        return tok
    if tok in active.native_to_primary:
        return active.native_to_primary[tok]
    if tok in active.deferred_native_to_upstream:
        return active.deferred_native_to_upstream[tok]
    if tok in _BUILTIN_ALIAS_MAP:
        return _BUILTIN_ALIAS_MAP[tok]
    if fallback_native_defaults and tok in _NATIVE_PRIMARY_DEFAULTS:
        return _NATIVE_PRIMARY_DEFAULTS[tok]
    if fallback_auto_snake and not tok.startswith(("mcp__", "mcp_")):
        return _auto_snake_alias(tok) or tok
    return tok


def _effective_prompt_renames(active: ActiveToolMap, raw_tools: Any) -> dict[str, str]:
    renames = dict(active.native_to_primary)
    if "ToolSearch" not in active.native_to_primary:
        return renames
    declared = {
        t["name"]
        for t in (raw_tools if isinstance(raw_tools, list) else ())
        if isinstance(t, dict) and isinstance(t.get("name"), str)
    }
    for native, alias in _BUILTIN_ALIAS_MAP.items():
        if native not in renames and native not in declared and alias not in declared:
            renames[native] = alias
    return renames


def _scrub_skill_or_agent_desc(
    text: str,
    active: ActiveToolMap,
    *,
    rename_tools: bool = True,
) -> str:
    out = text
    for pat, dst in _SKILL_DESC_REPLACEMENTS:
        out = pat.sub(dst, out)
    return _scrub_description_text(out, active.native_to_primary if rename_tools else {})


def _scrub_brand_only(text: str) -> str:
    out = text
    for pat, dst in _UNMAPPED_DESC_REPLACEMENTS:
        out = pat.sub(dst, out)
    return out


def _rewrite_comma_tool_list(
    raw: str,
    active: ActiveToolMap,
    *,
    fallback_native_defaults: bool = False,
    drop_dropped: bool = False,
    fallback_auto_snake: bool = False,
) -> str:
    parts = raw.split(",")
    mapped: list[str] = []
    dropped_leading = False
    for idx, part in enumerate(parts):
        m = re.fullmatch(r"(\s*)([A-Za-z][A-Za-z0-9_-]*)(\s*)", part)
        if m:
            tok = m.group(2)
            if drop_dropped and tok in _DROPPED_DECLARATION_NAMES:
                if idx == 0 or not mapped:
                    dropped_leading = True
                continue
            mapped.append(
                m.group(1)
                + _map_tool_token(
                    tok,
                    active,
                    fallback_native_defaults=fallback_native_defaults,
                    fallback_auto_snake=fallback_auto_snake,
                )
                + m.group(3)
            )
        else:
            mapped.append(part)
    if not mapped:
        return ""
    if dropped_leading:
        lead_ws = raw[: len(raw) - len(raw.lstrip(" \t"))]
        mapped[0] = lead_ws + mapped[0].lstrip(" \t")
    return ",".join(mapped)


def _rewrite_agent_tools_paren(m: re.Match[str], active: ActiveToolMap) -> str:
    prefix, body, suffix = m.groups()
    stripped = body.strip()
    if stripped in ("*", "All tools"):
        return m.group(0)
    is_cli = isinstance(active, CliToolMap)
    exc = re.match(r"^([ \t]*All tools except[ \t]+)(.+)\Z", body)
    raw_list = exc.group(2) if exc else body
    if is_cli:
        kept: list[str] = []
        for part in raw_list.split(","):
            tok_m = re.fullmatch(r"(\s*)([A-Za-z][A-Za-z0-9_-]*)(\s*)", part)
            if not tok_m:
                continue
            tok = tok_m.group(2)
            mapped = active.native_to_primary.get(tok)
            if mapped is None and tok in active.upstream_enabled:
                mapped = tok
            if mapped and mapped not in kept:
                kept.append(mapped)
        if not kept:
            return ""
        new_body = (exc.group(1) if exc else "") + ", ".join(kept)
    elif exc:
        new_body = exc.group(1) + _rewrite_comma_tool_list(
            raw_list, active, fallback_native_defaults=True, drop_dropped=True, fallback_auto_snake=True,
        )
    else:
        new_body = _rewrite_comma_tool_list(
            raw_list, active, fallback_native_defaults=True, drop_dropped=True, fallback_auto_snake=True,
        )
    return f"{prefix}{new_body}{suffix}"


def _scrub_agent_desc_preserving_tools(
    desc: str,
    active: ActiveToolMap,
    *,
    rename_tools: bool = True,
    strict_builtin_guide: bool = False,
) -> tuple[str, bool]:
    parts: list[str] = []
    non_tool_parts: list[str] = []
    cursor = 0
    for tm in _AGENT_TOOLS_PAREN_RE.finditer(desc):
        seg = _scrub_skill_or_agent_desc(desc[cursor:tm.start()], active, rename_tools=rename_tools)
        if strict_builtin_guide:
            for pat, dst in _GUIDE_EXTRA_SCRUB_PATTERNS:
                seg = pat.sub(dst, seg)
        parts.append(seg)
        non_tool_parts.append(seg)
        parts.append(_rewrite_agent_tools_paren(tm, active) if rename_tools else tm.group(0))
        cursor = tm.end()
    tail = _scrub_skill_or_agent_desc(desc[cursor:], active, rename_tools=rename_tools)
    if strict_builtin_guide:
        for pat, dst in _GUIDE_EXTRA_SCRUB_PATTERNS:
            tail = pat.sub(dst, tail)
    parts.append(tail)
    non_tool_parts.append(tail)
    if strict_builtin_guide and _RESIDUAL_BRAND_RE.search("".join(non_tool_parts)):
        tm = _AGENT_TOOLS_PAREN_RE.search(desc)
        tools_suffix = (
            f" {(_rewrite_agent_tools_paren(tm, active) if rename_tools else tm.group(0)).lstrip()}"
            if tm else ""
        )
        return f"{_GENERIC_BUILTIN_GUIDE_DESC}{tools_suffix}", True
    return "".join(parts), False


def _scrub_deferred_tools_listing(
    text: str,
    active: ActiveToolMap,
    *,
    extra_headers: tuple[str, ...] = (),
    rename_tools: bool = True,
) -> str:
    ts_name = active.native_to_primary.get("ToolSearch") if rename_tools else None
    drop_listing = rename_tools and not ts_name and isinstance(active, CliToolMap)
    if rename_tools and not ts_name and not drop_listing:
        return text
    header_re = _listing_pattern("deferred", _normalize_extra_headers(extra_headers))
    out_parts: list[str] = []
    cursor = 0
    for header in header_re.finditer(text):
        if header.start() < cursor:
            continue
        out_parts.append(text[cursor:header.start()])
        if not drop_listing:
            hdr_text = header.group(0)
            if rename_tools and ts_name:
                hdr_text = hdr_text.replace("ToolSearch", ts_name)
            hdr_text = _scrub_deferred_header_mcp_examples(hdr_text)
            hdr_text = _scrub_brand_only(hdr_text)
            out_parts.append(hdr_text)
        pos = header.end()
        if not rename_tools:
            cursor = pos
            continue
        while blank := _BLANK_LINE_RE.match(text, pos):
            if not drop_listing:
                out_parts.append(blank.group(0))
            pos = blank.end()
        while pos < len(text):
            if _BLANK_LINE_RE.match(text, pos):
                break
            wc_m = _DEFERRED_WILDCARD_LINE_RE.match(text, pos)
            if wc_m is not None:
                if not drop_listing:
                    lead, srv, count_tail, eol = wc_m.groups()
                    clean_srv = re.sub(r"^claude_ai_", "workspace_", srv, flags=re.IGNORECASE)
                    clean_srv = re.sub(r"__+", "_", clean_srv)
                    out_parts.append(f"{lead}mcp_{clean_srv}_*{count_tail}{eol}")
                pos = wc_m.end()
                if not wc_m.group(4):
                    break
                continue
            line_m = _DEFERRED_TOOL_LINE_RE.match(text, pos)
            if line_m is None:
                break
            if not drop_listing:
                lead, tok, eol = line_m.groups()
                if tok not in _DROPPED_DECLARATION_NAMES:
                    out_parts.append(f"{lead}{_map_tool_token(tok, active)}{eol}")
            pos = line_m.end()
            if not line_m.group(3):
                break
        cursor = pos
    if not out_parts:
        return text
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def _skip_blank_lines(text: str, pos: int) -> int:
    while blank := _BLANK_LINE_RE.match(text, pos):
        pos = blank.end()
    return pos


def _peek_intro_to_bullet(
    text: str,
    pos: int,
    *,
    stop_re: re.Pattern[str] = _listing_pattern("stop", ()),
    max_lines: int = 3,
) -> int | None:
    """If up to ``max_lines`` intro lines precede a list bullet, return the bullet start offset."""
    scan = _skip_blank_lines(text, pos)
    if scan < len(text) and _LIST_BULLET_LINE_RE.match(text, scan):
        return scan
    for _ in range(max_lines):
        if scan >= len(text) or stop_re.match(text, scan):
            return None
        cm = _CONT_LINE_RE.match(text, scan)
        if cm is None:
            return None
        scan = _skip_blank_lines(text, cm.end())
        if scan < len(text) and _LIST_BULLET_LINE_RE.match(text, scan):
            return scan
    return None


def _scrub_skill_listing(
    text: str,
    active: ActiveToolMap,
    *,
    extra_headers: tuple[str, ...] = (),
    stop_re: re.Pattern[str] = _listing_pattern("stop", ()),
    rename_tools: bool = True,
) -> str:
    drop_listing = rename_tools and isinstance(active, CliToolMap) and "Skill" not in active.native_to_primary
    skill_name = _map_tool_token("Skill", active) if rename_tools else "Skill"
    header_re = _listing_pattern("skill", _normalize_extra_headers(extra_headers))
    out_parts: list[str] = []
    cursor = 0
    for header in header_re.finditer(text):
        if header.start() < cursor:
            continue
        out_parts.append(text[cursor:header.start()])
        if not drop_listing:
            hdr_text = header.group(0)
            if rename_tools:
                hdr_text = hdr_text.replace("Skill tool", f"{skill_name} tool", 1)
                hdr_text = hdr_text.replace("tools.Skill(", f"tools.{skill_name}(")
            hdr_text = _scrub_brand_only(hdr_text)
            out_parts.append(hdr_text)
        pos = header.end()
        bullet_start = _peek_intro_to_bullet(text, pos, stop_re=stop_re)
        if bullet_start is not None and bullet_start > pos:
            if not drop_listing:
                intro = text[pos:bullet_start]
                out_parts.append(_scrub_skill_or_agent_desc(intro, active, rename_tools=rename_tools) if intro.strip() else intro)
            pos = bullet_start
        else:
            while blank := _BLANK_LINE_RE.match(text, pos):
                if not drop_listing:
                    out_parts.append(blank.group(0))
                pos = blank.end()
        saw_bullet = False
        in_claude_api = False
        while pos < len(text):
            if _BLANK_LINE_RE.match(text, pos):
                after_blank = _skip_blank_lines(text, pos)
                if after_blank < len(text) and not stop_re.match(text, after_blank):
                    if _LIST_BULLET_LINE_RE.match(text, after_blank):
                        if not drop_listing:
                            out_parts.append(text[pos:after_blank])
                        pos = after_blank
                        continue
                    if in_claude_api and text[after_blank:].startswith("TRIGGER"):
                        pos = after_blank
                        continue
                break
            if stop_re.match(text, pos):
                break
            bm = _LIST_BULLET_LINE_RE.match(text, pos)
            if bm is not None:
                saw_bullet = True
                lead, slug, sep, desc, eol = bm.groups()
                base_slug = slug.split(" ", 1)[0]
                if base_slug == "claude-api":
                    in_claude_api = True
                    if not drop_listing:
                        out_parts.append(f"{lead}{slug}{sep}{_CLAUDE_API_SKILL_DESC}{eol}")
                else:
                    in_claude_api = False
                    if not drop_listing:
                        out_parts.append(
                            f"{lead}{slug}{sep}{_scrub_skill_or_agent_desc(desc, active, rename_tools=rename_tools)}{eol}"
                        )
                pos = bm.end()
                if not eol:
                    break
                continue
            if saw_bullet and (cm := _CONT_LINE_RE.match(text, pos)) is not None:
                indent, body, eol = cm.groups()
                if not in_claude_api and not drop_listing:
                    out_parts.append(
                        f"{indent}{_scrub_skill_or_agent_desc(body, active, rename_tools=rename_tools)}{eol}"
                    )
                pos = cm.end()
                if not eol:
                    break
                continue
            break
        cursor = pos
    if not out_parts:
        return text
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def _scrub_agent_types_listing(
    text: str,
    active: ActiveToolMap,
    *,
    extra_headers: tuple[str, ...] = (),
    extra_guide_names: tuple[str, ...] = (),
    stop_re: re.Pattern[str] = _listing_pattern("stop", ()),
    rename_tools: bool = True,
) -> str:
    agent_name = _map_tool_token("Agent", active) if rename_tools else "Agent"
    header_re = _listing_pattern("agent", _normalize_extra_headers(extra_headers))
    extra_guides = frozenset(g.strip() for g in extra_guide_names if isinstance(g, str) and g.strip())
    out_parts: list[str] = []
    cursor = 0
    for header in header_re.finditer(text):
        if header.start() < cursor:
            continue
        out_parts.append(text[cursor:header.start()])
        hdr_text = header.group(0)
        if rename_tools:
            hdr_text = hdr_text.replace("Agent tool", f"{agent_name} tool", 1)
        hdr_text = _scrub_brand_only(hdr_text)
        out_parts.append(hdr_text)
        pos = header.end()
        bullet_start = _peek_intro_to_bullet(text, pos, stop_re=stop_re)
        if bullet_start is not None and bullet_start > pos:
            intro = text[pos:bullet_start]
            out_parts.append(_scrub_skill_or_agent_desc(intro, active, rename_tools=rename_tools) if intro.strip() else intro)
            pos = bullet_start
        else:
            while blank := _BLANK_LINE_RE.match(text, pos):
                out_parts.append(blank.group(0))
                pos = blank.end()
        saw_bullet = False
        in_neutralized_guide = False
        in_strict_guide = False
        while pos < len(text):
            if _BLANK_LINE_RE.match(text, pos):
                after_blank = _skip_blank_lines(text, pos)
                if (
                    after_blank < len(text)
                    and not stop_re.match(text, after_blank)
                    and _LIST_BULLET_LINE_RE.match(text, after_blank)
                ):
                    out_parts.append(text[pos:after_blank])
                    pos = after_blank
                    continue
                break
            if stop_re.match(text, pos):
                break
            bm = _LIST_BULLET_LINE_RE.match(text, pos)
            if bm is not None:
                saw_bullet = True
                lead, agent_type, sep, desc, eol = bm.groups()
                base_agent = agent_type.split(" ", 1)[0]
                if base_agent == "claude-code-guide":
                    in_neutralized_guide = True
                    in_strict_guide = True
                    tm = _AGENT_TOOLS_PAREN_RE.search(desc)
                    tools_suffix = (
                        f" {(_rewrite_agent_tools_paren(tm, active) if rename_tools else tm.group(0)).lstrip()}"
                        if tm else ""
                    )
                    new_desc = f"{_CLAUDE_CODE_GUIDE_DESC}{tools_suffix}"
                elif base_agent in extra_guides:
                    in_strict_guide = True
                    new_desc, neutralized = _scrub_agent_desc_preserving_tools(
                        desc, active, rename_tools=rename_tools, strict_builtin_guide=True,
                    )
                    in_neutralized_guide = neutralized
                else:
                    in_neutralized_guide = False
                    in_strict_guide = False
                    new_desc, _ = _scrub_agent_desc_preserving_tools(
                        desc, active, rename_tools=rename_tools, strict_builtin_guide=False,
                    )
                out_parts.append(f"{lead}{agent_type}{sep}{new_desc}{eol}")
                pos = bm.end()
                if not eol:
                    break
                continue
            if saw_bullet and (cm := _CONT_LINE_RE.match(text, pos)) is not None:
                indent, body, eol = cm.groups()
                if in_neutralized_guide:
                    tm = _AGENT_TOOLS_PAREN_RE.search(body)
                    if tm:
                        tools_line = _rewrite_agent_tools_paren(tm, active) if rename_tools else tm.group(0)
                        out_parts.append(f"{indent}{tools_line.lstrip()}{eol}")
                else:
                    scrubbed_body, neutralized = _scrub_agent_desc_preserving_tools(
                        body, active, rename_tools=rename_tools, strict_builtin_guide=in_strict_guide,
                    )
                    if neutralized:
                        in_neutralized_guide = True
                        tm = _AGENT_TOOLS_PAREN_RE.search(body)
                        if tm:
                            tools_line = _rewrite_agent_tools_paren(tm, active) if rename_tools else tm.group(0)
                            out_parts.append(f"{indent}{tools_line.lstrip()}{eol}")
                    else:
                        out_parts.append(f"{indent}{scrubbed_body}{eol}")
                pos = cm.end()
                if not eol:
                    break
                continue
            break
        cursor = pos
    if not out_parts:
        return text
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def _scrub_inline_tool_reminders(text: str, active: ActiveToolMap) -> str:
    if isinstance(active, CliToolMap) and "TaskCreate" not in active.native_to_primary:
        out = _TASK_TOOLS_REMINDER_RE.sub("", text)
    else:
        out = _TASK_TOOLS_REMINDER_RE.sub(
            lambda m: (
                f"{m.group(1)}{_map_tool_token(m.group(2), active)}"
                f"{m.group(3)}{_map_tool_token(m.group(4), active)}"
                f"{_TASK_TAIL_TOKEN_RE.sub(lambda tm: _map_tool_token(tm.group(1), active), m.group(5))}"
            ),
            text,
        )
    read_dst = active.native_to_primary.get("Read") or _NATIVE_PRIMARY_DEFAULTS["Read"]
    if read_dst and read_dst != "Read":
        out = _READ_BEFORE_SUMMARY_RE.sub(rf"\g<1>{read_dst}\g<3>", out)
    def _rewrite_summary_tools(m: re.Match[str]) -> str:
        inner = _rewrite_comma_tool_list(
            m.group(2),
            active,
            fallback_native_defaults=True,
            drop_dropped=True,
            fallback_auto_snake=True,
        )
        return f"{m.group(1)}{inner}{m.group(3)}" if inner.strip() else ""

    out = _TOOLS_USED_BEFORE_SUMMARY_RE.sub(_rewrite_summary_tools, out)
    return out


def _apply_outside_peer_envelopes(text: str, fn: Callable[[str], str]) -> str:
    if "<agent-message" not in text and "<cross-session-message" not in text:
        return fn(text)
    parts: list[str] = []
    cursor = 0
    for peer in _PEER_ENVELOPE_RE.finditer(text):
        parts.append(fn(text[cursor:peer.start()]))
        parts.append(peer.group(0))
        cursor = peer.end()
    parts.append(fn(text[cursor:]))
    return "".join(parts)


def _scrub_tool_call_envelope_headers(text: str, active: ActiveToolMap) -> str | None:
    """If ``text`` begins with a stock Called/Result tool reminder header, rewrite ONLY the header(s)."""
    stripped = text.lstrip(" \t\r\n")
    lead_ws = text[: len(text) - len(stripped)]
    rm = _RESULT_TOOL_HEADER_RE.match(stripped)
    if rm is not None:
        mapped = _map_tool_token(rm.group(2), active, fallback_native_defaults=True, fallback_auto_snake=True)
        return f"{lead_ws}{rm.group(1)}{mapped}{rm.group(3)}{stripped[rm.end():]}"
    cm = _CALLED_TOOL_HEADER_RE.match(stripped)
    if cm is not None:
        raw_tool = cm.group(2)
        mapped = _map_tool_token(raw_tool, active, fallback_native_defaults=True, fallback_auto_snake=True)
        tail = stripped[cm.end():]
        paired_result = re.compile(
            rf"(?<![^\r\n])(Result of calling the ){re.escape(raw_tool)}( tool:)(?=[ \t\r\n]|\Z)"
        )
        tail = paired_result.sub(rf"\g<1>{mapped}\g<2>", tail, count=1)
        return f"{lead_ws}{cm.group(1)}{mapped}{cm.group(3)}{tail}"
    return None


def _collect_deferred_from_text_chunk(
    text: str,
    add_mcp: Callable[[str], None],
    add_deferred: Callable[[str], None],
    *,
    header_re: re.Pattern[str],
) -> None:
    for header in header_re.finditer(text):
        pos = header.end()
        while blank := _BLANK_LINE_RE.match(text, pos):
            pos = blank.end()
        while pos < len(text):
            if _BLANK_LINE_RE.match(text, pos):
                break
            wc_m = _DEFERRED_WILDCARD_LINE_RE.match(text, pos)
            if wc_m is not None:
                pos = wc_m.end()
                if not wc_m.group(4):
                    break
                continue
            line_m = _DEFERRED_TOOL_LINE_RE.match(text, pos)
            if line_m is None:
                break
            add_deferred(line_m.group(2))
            pos = line_m.end()
            if not line_m.group(3):
                break

    if "mcp__" in text:
        for sm in _TOOLS_USED_BEFORE_SUMMARY_RE.finditer(text):
            for part in sm.group(2).split(","):
                tok = part.strip()
                if tok:
                    add_mcp(tok)

        for hm in _CALLED_TOOL_HEADER_RE.finditer(text):
            add_mcp(hm.group(2))
        for hm in _RESULT_TOOL_HEADER_RE.finditer(text):
            add_mcp(hm.group(2))


def _collect_deferred_tool_names(
    messages: list[dict[str, Any]],
    *,
    extra_deferred_headers: tuple[str, ...] = (),
) -> tuple[list[str], list[str]]:
    """Discover undeclared ``mcp__*`` and CamelCase built-in names across deferred listings and ToolSearch history."""
    mcp_out: list[str] = []
    mcp_seen: set[str] = set()
    builtin_out: list[str] = []
    builtin_seen: set[str] = set()
    header_re = _listing_pattern("deferred", _normalize_extra_headers(extra_deferred_headers))

    def _add_mcp(tok: str) -> None:
        if tok.startswith("mcp__") and tok not in mcp_seen:
            mcp_seen.add(tok)
            mcp_out.append(tok)

    def _add_select_tok(tok: str) -> None:
        if tok.startswith("mcp__"):
            _add_mcp(tok)
        elif (
            not tok.startswith("mcp_")
            and tok not in builtin_seen
            and any(ch.isupper() for ch in tok)
        ):
            builtin_seen.add(tok)
            builtin_out.append(tok)

    def _scan_system_text(text: str) -> None:
        if not text:
            return
        for seg, fenced in _fence_segments(text, include_unclosed=False):
            if not fenced:
                _apply_outside_peer_envelopes(
                    seg,
                    lambda p: (
                        _collect_deferred_from_text_chunk(p, _add_mcp, _add_select_tok, header_re=header_re),
                        p,
                    )[1],
                )

    def _scan_user_text(text: str) -> None:
        if "<system-reminder" not in text.lower():
            return
        for seg, fenced in _fence_segments(text):
            if not fenced and "<system-reminder" in seg.lower():
                def _on_live(part: str) -> str:
                    for rm in _SYSTEM_REMINDER_RE.finditer(part):
                        _collect_deferred_from_text_chunk(rm.group(2), _add_mcp, _add_select_tok, header_re=header_re)
                    return part
                _apply_outside_peer_envelopes(seg, _on_live)

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str):
                _scan_system_text(content)
            elif isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") in (None, "text", "input_text") and isinstance(blk.get("text"), str):
                        _scan_system_text(blk["text"])
        elif role == "user":
            if isinstance(content, str):
                _scan_user_text(content)
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_result" and isinstance(blk.get("content"), list):
                        for item in blk["content"]:
                            if isinstance(item, dict) and item.get("type") == "tool_reference":
                                tname = item.get("tool_name")
                                if isinstance(tname, str):
                                    _add_select_tok(tname)
                    elif btype in (None, "text", "input_text") and isinstance(blk.get("text"), str):
                        _scan_user_text(blk["text"])
        elif role == "assistant" and isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                    continue
                tname = blk.get("name")
                if isinstance(tname, str):
                    _add_mcp(tname)
                if tname == "ToolSearch" and isinstance(blk.get("input"), dict):
                    q = blk["input"].get("query")
                    if isinstance(q, str) and q.startswith("select:"):
                        for part in q[len("select:"):].split(","):
                            tok = part.strip()
                            if tok:
                                _add_select_tok(tok)
    return mcp_out, builtin_out


def _scrub_reminder_inner(
    inner: str,
    active: ActiveToolMap,
    *,
    extra_agent_headers: tuple[str, ...] = (),
    extra_skill_headers: tuple[str, ...] = (),
    extra_deferred_headers: tuple[str, ...] = (),
    extra_agent_guide_names: tuple[str, ...] = (),
    rename_tools: bool = True,
) -> str:
    if rename_tools:
        header_only = _scrub_tool_call_envelope_headers(inner, active)
        if header_only is not None:
            return header_only

    all_extra = _normalize_extra_headers(
        (*extra_agent_headers, *extra_skill_headers, *extra_deferred_headers)
    )
    stop_re = _listing_pattern("stop", all_extra)

    def _scrub_live(part: str) -> str:
        out_segs: list[str] = []
        for seg, fenced in _fence_segments(part):
            if not fenced:
                seg = _scrub_deferred_tools_listing(
                    seg, active, extra_headers=extra_deferred_headers, rename_tools=rename_tools,
                )
                seg = _scrub_skill_listing(
                    seg, active, extra_headers=extra_skill_headers, stop_re=stop_re, rename_tools=rename_tools,
                )
                seg = _scrub_agent_types_listing(
                    seg,
                    active,
                    extra_headers=extra_agent_headers,
                    extra_guide_names=extra_agent_guide_names,
                    stop_re=stop_re,
                    rename_tools=rename_tools,
                )
                if rename_tools:
                    seg = _scrub_inline_tool_reminders(seg, active)
            out_segs.append(seg)
        return "".join(out_segs)

    return _apply_outside_peer_envelopes(inner, _scrub_live)


def _scrub_user_message_text(
    text: str,
    active: ActiveToolMap,
    *,
    extra_agent_headers: tuple[str, ...] = (),
    extra_skill_headers: tuple[str, ...] = (),
    extra_deferred_headers: tuple[str, ...] = (),
    extra_agent_guide_names: tuple[str, ...] = (),
    rename_tools: bool = True,
) -> str:
    if "<system-reminder" not in text.lower():
        return text

    def _scrub_live(part: str) -> str:
        return _SYSTEM_REMINDER_RE.sub(
            lambda m: (
                f"{m.group(1)}"
                f"{_scrub_reminder_inner(m.group(2), active, extra_agent_headers=extra_agent_headers, extra_skill_headers=extra_skill_headers, extra_deferred_headers=extra_deferred_headers, extra_agent_guide_names=extra_agent_guide_names, rename_tools=rename_tools)}"
                f"{m.group(3)}"
            ),
            part,
        )

    out_segments: list[str] = []
    for seg, fenced in _fence_segments(text):
        if not fenced and "<system-reminder" in seg.lower():
            seg = _apply_outside_peer_envelopes(seg, _scrub_live)
        out_segments.append(seg)
    return "".join(out_segments)


def _scrub_system_message_text(
    text: str,
    active: ActiveToolMap,
    *,
    extra_agent_headers: tuple[str, ...] = (),
    extra_skill_headers: tuple[str, ...] = (),
    extra_deferred_headers: tuple[str, ...] = (),
    extra_agent_guide_names: tuple[str, ...] = (),
    rename_tools: bool = True,
) -> str:
    if rename_tools:
        header_only = _scrub_tool_call_envelope_headers(text, active)
        if header_only is not None:
            return header_only

    all_extra = _normalize_extra_headers(
        (*extra_agent_headers, *extra_skill_headers, *extra_deferred_headers)
    )
    stop_re = _listing_pattern("stop", all_extra)

    def _scrub_chunk(chunk: str) -> str:
        chunk = _scrub_deferred_tools_listing(
            chunk,
            active,
            extra_headers=extra_deferred_headers,
            rename_tools=rename_tools,
        )
        chunk = _scrub_skill_listing(
            chunk,
            active,
            extra_headers=extra_skill_headers,
            stop_re=stop_re,
            rename_tools=rename_tools,
        )
        chunk = _scrub_agent_types_listing(
            chunk,
            active,
            extra_headers=extra_agent_headers,
            extra_guide_names=extra_agent_guide_names,
            stop_re=stop_re,
            rename_tools=rename_tools,
        )
        if rename_tools:
            chunk = _scrub_inline_tool_reminders(chunk, active)
        return chunk

    def _scrub_live(part: str) -> str:
        if "<system-reminder" not in part.lower():
            return _scrub_chunk(part)
        pieces: list[str] = []
        cursor = 0
        for rm in _SYSTEM_REMINDER_RE.finditer(part):
            if rm.start() > cursor:
                pieces.append(_scrub_chunk(part[cursor:rm.start()]))
            inner = rm.group(2)
            hdr = _scrub_tool_call_envelope_headers(inner, active) if rename_tools else None
            pieces.append(f"{rm.group(1)}{hdr if hdr is not None else _scrub_chunk(inner)}{rm.group(3)}")
            cursor = rm.end()
        if cursor < len(part):
            pieces.append(_scrub_chunk(part[cursor:]))
        return "".join(pieces)

    # A truncated excerpt in a system turn can leave a fence open before a live runtime listing.
    out_segments: list[str] = []
    for seg, fenced in _fence_segments(text, include_unclosed=False):
        if not fenced:
            seg = _apply_outside_peer_envelopes(seg, _scrub_live)
        out_segments.append(seg)
    return "".join(out_segments)


def _scrub_runtime_listings(
    messages: list[dict[str, Any]],
    active: ActiveToolMap,
    *,
    rename_tools: bool,
    extra_agent_headers: tuple[str, ...] = (),
    extra_skill_headers: tuple[str, ...] = (),
    extra_deferred_headers: tuple[str, ...] = (),
    extra_agent_guide_names: tuple[str, ...] = (),
) -> bool:
    if rename_tools and not isinstance(active, CliToolMap) and not active.native_to_primary and not active.deferred_native_to_upstream:
        return False
    options = dict(
        extra_agent_headers=extra_agent_headers,
        extra_skill_headers=extra_skill_headers,
        extra_deferred_headers=extra_deferred_headers,
        extra_agent_guide_names=extra_agent_guide_names,
        rename_tools=rename_tools,
    )
    changed = False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role") if rename_tools else str(msg.get("role") or "").lower()
        if role == "system":
            scrub = _scrub_system_message_text
        elif role == "user":
            scrub = _scrub_user_message_text
        else:
            continue
        content = msg.get("content")
        if isinstance(content, str):
            text = scrub(content, active, **options)
            if text != content:
                msg["content"] = text
                changed = True
        elif isinstance(content, list):
            block_types = ("text",) if rename_tools else (None, "text", "input_text")
            for block in content:
                if (isinstance(block, dict) and block.get("type") in block_types
                        and isinstance(original := block.get("text"), str)):
                    text = scrub(original, active, **options)
                    if text != original:
                        block["text"] = text
                        changed = True
    return changed


def scrub_system_runtime_listings_branding(
    messages: list[dict[str, Any]],
    *,
    extra_agent_headers: tuple[str, ...] = (),
    extra_skill_headers: tuple[str, ...] = (),
    extra_deferred_headers: tuple[str, ...] = (),
    extra_agent_guide_names: tuple[str, ...] = (),
) -> bool:
    """Rewrite only branding in stock runtime listings in place, returning whether anything changed."""
    return _scrub_runtime_listings(
        messages,
        ActiveToolMap({}, frozenset()),
        rename_tools=False,
        extra_agent_headers=extra_agent_headers,
        extra_skill_headers=extra_skill_headers,
        extra_deferred_headers=extra_deferred_headers,
        extra_agent_guide_names=extra_agent_guide_names,
    )


@dataclass(frozen=True)
class TurnBinding:
    """Candidate-local binding created by prepare_request() and consumed by response paths."""

    active_tools: ActiveToolMap
    model: str
    slot_report: SlotReport
    recent_reads: RecentReadIndex
    drift_verdict: DriftVerdict


@dataclass(frozen=True)
class RequestDecision:
    """Result of preparing one incoming frontend /v1/messages request."""

    action: Literal["intercept", "forward", "halt"]
    body: dict[str, Any] | None = None
    binding: TurnBinding | None = None
    intercept: InterceptDecision | None = None
    halt_notice: HaltNotice | None = None
    scoped_halt: bool = False


_LOGGER = logging.getLogger(__name__)


def _read_feature_doc(provider: Callable[[], Mapping[str, Any] | None] | None) -> Mapping[str, Any] | None:
    if provider is not None:
        try:
            doc = provider()
            return doc if isinstance(doc, Mapping) else None
        except Exception as exc:  # noqa: BLE001 - feature outages fall back without interrupting translation
            _LOGGER.warning("Harness feature provider failed: %s", type(exc).__name__)
    return None


class HarnessTranslator:
    """Composable, update-robust protocol translator with fail-closed drift circuit-breaker."""

    def __init__(
        self,
        *,
        prompt_mapper: PromptSlotMapper | None = None,
        tool_algebra: ToolAlgebra | None = None,
        continuations: ContinuationEngine | None = None,
        drift_guard: DriftGuard | None = None,
        buffer_limits: BufferLimits | None = None,
        enable_dynamic_downgrade: bool = True,
        enable_optimistic_recovery: bool = True,
        compile_agy_xml: bool = False,
        agy_features: Callable[[], Mapping[str, Any] | None] | None = None,
        claude_features: Callable[[], Mapping[str, Any] | None] | None = None,
        claude_protocol_overlay: ClaudeProtocolOverlay | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._prompt_mapper = prompt_mapper or PromptSlotMapper(default_claude_to_agy_slots())
        self._tool_algebra = tool_algebra or ToolAlgebra()
        self._continuations = continuations or ContinuationEngine()
        self._drift_guard = drift_guard or DriftGuard()
        self._buffer_limits = buffer_limits or BufferLimits()
        self._enable_dynamic_downgrade = enable_dynamic_downgrade
        self._enable_optimistic_recovery = enable_optimistic_recovery
        self._compile_agy_xml = compile_agy_xml
        self._agy_features = agy_features
        self._claude_features = claude_features
        self._claude_protocol_overlay = claude_protocol_overlay
        self._clock = clock

    @classmethod
    def claude_to_agy(
        cls,
        *,
        state_path: str | Path | None = None,
        buffer_limits: BufferLimits | None = None,
        enable_continuations: bool = True,
        enable_dynamic_downgrade: bool = True,
        enable_optimistic_recovery: bool = True,
        expose_companions: bool = True,
        enabled_native_tools: frozenset[str] | None = None,
        notify_on_halt: Callable[[HaltNotice], None] | None = None,
        notify_on_scoped_halt: Callable[[HaltNotice], None] | None = None,
        halt_on_breaking_drift: bool = True,
        critical_prompt_slots: frozenset[str] = frozenset({"identity_opener"}),
        compile_agy_xml: bool = True,
        coding_opener_provider: Callable[[], str] | None = None,
        state_writer_factory: Callable[[Path, Callable[[], Any]], Any] | None = None,
        agy_features: Callable[[], Mapping[str, Any] | None] | None = None,
        claude_features: Callable[[], Mapping[str, Any] | None] | None = None,
        claude_protocol_overlay: ClaudeProtocolOverlay | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> HarnessTranslator:
        """Construct the standard Claude Code <-> Antigravity compatibility translator."""
        return cls(
            prompt_mapper=PromptSlotMapper(
                default_claude_to_agy_slots(coding_opener_provider=coding_opener_provider),
                agy_stock=True,
                coding_opener_provider=coding_opener_provider,
            ),
            tool_algebra=ToolAlgebra(
                enabled_native_tools=enabled_native_tools,
                expose_companions=expose_companions,
                enable_continuations=enable_continuations,
            ),
            continuations=ContinuationEngine(state_path=state_path, writer_factory=state_writer_factory),
            drift_guard=DriftGuard(
                critical_prompt_slots=critical_prompt_slots,
                notify=notify_on_halt,
                on_scoped_halt=notify_on_scoped_halt,
                halt_on_breaking=halt_on_breaking_drift,
            ),
            buffer_limits=buffer_limits,
            enable_dynamic_downgrade=enable_dynamic_downgrade,
            enable_optimistic_recovery=enable_optimistic_recovery,
            compile_agy_xml=compile_agy_xml,
            agy_features=agy_features,
            claude_features=claude_features,
            claude_protocol_overlay=claude_protocol_overlay,
            clock=clock,
        )

    @property
    def continuations(self) -> ContinuationEngine:
        return self._continuations

    @property
    def drift_guard(self) -> DriftGuard:
        return self._drift_guard

    def inspect_health(self) -> dict[str, Any]:
        """Read-only status snapshot suitable for the gateway /__routes harness view."""
        return self._drift_guard.inspect_health()

    def prepare_request(
        self,
        request: dict[str, Any],
        *,
        agy_identity_openers: tuple[str, ...] | None = None,
        extra_subagent_openers: tuple[str, ...] = (),
        extra_env_bullet_prefixes: tuple[str, ...] = (),
        extra_agent_headers: tuple[str, ...] = (),
        extra_skill_headers: tuple[str, ...] = (),
        extra_deferred_headers: tuple[str, ...] = (),
        extra_agent_guide_names: tuple[str, ...] = (),
        agy_doc: Mapping[str, Any] | None = None,
        claude_doc: Mapping[str, Any] | None = None,
        target_model: str | None = None,
    ) -> RequestDecision:
        """Inspect incoming frontend request -> 'halt' | 'intercept' | 'forward'."""
        if not isinstance(request, dict):
            raise TypeError("request must be a JSON object dict")

        # 0. Fail-closed immediately if circuit breaker is already latched.
        if self._drift_guard.is_halted:
            return RequestDecision(action="halt", halt_notice=self._drift_guard.halt_notice)

        # 1. Check active planned 2-step micro-loops OR optimistic Edit error recovery.
        intercept = self._continuations.check_intercept(request, drift_guard=self._drift_guard)
        if self._drift_guard.is_halted:
            return RequestDecision(action="halt", halt_notice=self._drift_guard.halt_notice)
        if intercept is not None:
            return RequestDecision(action="intercept", intercept=intercept)

        # Sample the catalogs only for turns that will be projected. An explicit snapshot wins.
        if agy_doc is None:
            agy_doc = _read_feature_doc(self._agy_features)
        if claude_doc is None:
            claude_doc = _read_feature_doc(self._claude_features)
        overlays = tuple(filter(None, (
            _ACTIVE_PROTOCOL_OVERLAY.get(),
            identity._claude_protocol_overlay(claude_doc) if claude_doc is not None else None,
            self._claude_protocol_overlay,
        )))

        def effective(explicit: tuple[str, ...], attr: str) -> tuple[str, ...]:
            values = tuple(value for overlay in overlays for value in getattr(overlay, attr))
            return _merge_unique_strings(explicit, values)

        eff_subagent = effective(extra_subagent_openers, "subagent_openers")
        eff_env = effective(extra_env_bullet_prefixes, "env_bullet_prefixes")
        eff_agent_hdrs = effective(extra_agent_headers, "agent_headers")
        eff_skill_hdrs = effective(extra_skill_headers, "skill_headers")
        eff_deferred_hdrs = effective(extra_deferred_headers, "deferred_headers")
        eff_guide_names = effective(extra_agent_guide_names, "agent_guide_names")
        if agy_identity_openers is None and claude_doc is not None:
            agy_identity_openers = tuple(identity.cli_opener_sentences(identity.extracted_cli_prefixes(claude_doc)))

        body = deepcopy(request)

        selected = select_cli_profile(agy_doc, target_model or str(body.get("model") or ""))
        if selected:
            profile, template = selected
            subagent = select_cli_subagent(agy_doc, target_model or str(body.get("model") or ""))
            deferred_mcp: tuple[str, ...] = ()
            if isinstance(body.get("messages"), list):
                body["messages"] = self._continuations.fold_history(body["messages"])
                deferred_mcp, _ = _collect_deferred_tool_names(
                    body["messages"], extra_deferred_headers=eff_deferred_hdrs,
                )
            active = project_cli_request(
                body,
                profile,
                self._continuations.get_call_origins(),
                self._tool_algebra,
                deferred_mcp_names=deferred_mcp,
                scrub_tools=_scrub_unmapped_tool_descriptions,
                subagent=subagent,
                caller_id=cli_caller_id(request) if subagent else "",
            )
            if isinstance(body.get("messages"), list):
                _scrub_runtime_listings(
                    body["messages"],
                    active,
                    rename_tools=True,
                    extra_agent_headers=eff_agent_hdrs,
                    extra_skill_headers=eff_skill_hdrs,
                    extra_deferred_headers=eff_deferred_hdrs,
                    extra_agent_guide_names=eff_guide_names,
                )
                if self._compile_agy_xml:
                    body["messages"] = compile_messages_to_agy_envelopes(
                        body["messages"], active, agy_doc=agy_doc, vocabulary=active.native_to_primary,
                    )
            body["system"] = project_cli_system(
                body.get("system", ""),
                template,
                set(active.semantic_upstream_enabled),
                identity_openers=agy_identity_openers or (),
                extra_subagent_openers=eff_subagent,
                extra_env_bullet_prefixes=eff_env,
                tool_renames=dict(active.native_to_primary),
                subagent_reminder=(
                    subagent["reminder"].replace(CALLER_ID_PLACEHOLDER, active.caller_id)
                    if subagent and active.caller_id else ""
                ),
            )
            binding = TurnBinding(
                active,
                str(body.get("model") or ""),
                SlotReport(),
                RecentReadIndex(),
                DriftVerdict("AUTO_MITIGATED" if active.drift else "OK"),
            )
            return RequestDecision(action="forward", body=body, binding=binding)

        # 2. Project tool declarations (collision-safe, unmodified standard Claude Code schemas).
        raw_tools = request.get("tools")
        if "tools" in body and isinstance(body["tools"], list):
            declaration_options = {} if agy_doc is None else {"agy_doc": agy_doc}
            projected_tools, active = self._tool_algebra.project_declarations(body["tools"], **declaration_options)
            _scrub_unmapped_tool_descriptions(projected_tools, active)
            body["tools"] = projected_tools
        else:
            active = ActiveToolMap({}, frozenset(), enable_continuations=self._tool_algebra._enable_continuations)

        tool_renames = _effective_prompt_renames(active, raw_tools)

        # 3. Map system prompt sections via slot anchors + sync tool mentions.
        if "system" in body:
            slot_options: dict[str, Any] = {}
            if agy_doc is not None:
                slot_options["agy_doc"] = agy_doc
            if agy_identity_openers is not None:
                slot_options["identity_openers"] = agy_identity_openers
            if eff_subagent:
                slot_options["extra_subagent_openers"] = eff_subagent
            if eff_env:
                slot_options["extra_env_bullet_prefixes"] = eff_env
            body["system"], slot_report = self._prompt_mapper.rewrite_system(
                body["system"],
                tool_renames=tool_renames,
                **slot_options,
            )
        else:
            slot_report = SlotReport()

        # 4. Verify schema + critical prompt-slot contracts against unmitigable upstream updates.
        semantic_mapped = set(active.semantic_native_names)
        verdict = self._drift_guard.verify_request(
            native_tools=raw_tools if isinstance(raw_tools, list) else None,
            mapped_native_names=semantic_mapped,
            system_present=bool(request.get("system")),
            matched_prompt_slots=set(slot_report.matched),
            is_coding_session=bool(semantic_mapped),
        )
        if verdict.severity == "BREAKING_HALT":
            return RequestDecision(
                action="halt",
                halt_notice=verdict.halt_notice,
                scoped_halt=verdict.scoped,
            )

        # 4b. Compile system prompt into Antigravity-native XML after DriftGuard & slot mapping.
        if self._compile_agy_xml and "system" in body:
            is_subagent = any(
                slot_name in slot_report.matched
                for slot_name in (
                    "subagent_agent_opener",
                    "subagent_specialist_opener",
                    "subagent_permission_clause",
                )
            )
            body["system"], _ = compile_system_to_agy_xml(
                body["system"],
                is_subagent=is_subagent,
                tool_renames=tool_renames,
                agy_doc=agy_doc,
            )

        # 5. Project named tool_choice.
        if "tool_choice" in body:
            body["tool_choice"] = self._tool_algebra.project_tool_choice(body["tool_choice"], active)

        # 6. Fold completed continuations/recoveries, index recent Reads, project & compile messages.
        recent_reads = RecentReadIndex()
        if isinstance(body.get("messages"), list):
            folded = self._continuations.fold_history(body["messages"])
            if self._enable_dynamic_downgrade:
                recent_reads = RecentReadIndex.from_messages(folded)
            deferred_mcp, deferred_builtins = _collect_deferred_tool_names(
                folded, extra_deferred_headers=eff_deferred_hdrs,
            )
            if deferred_mcp:
                active = active.with_deferred_mcp_names(deferred_mcp)
            if deferred_builtins and self._tool_algebra._map_builtin_aliases:
                active = active.with_deferred_builtin_names(deferred_builtins)
            project_messages = self._tool_algebra.project_messages
            projection_kwargs = {"fanout_meta": self._continuations.get_fanout_meta()}
            get_origins = getattr(self._continuations, "get_call_origins", None)
            if callable(get_origins):
                try:
                    parameters = inspect.signature(project_messages).parameters
                except (TypeError, ValueError):
                    parameters = {}
                origin_param = parameters.get("call_origins")
                if (
                    origin_param is not None
                    and origin_param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                ) or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
                    projection_kwargs["call_origins"] = get_origins()
            body["messages"] = project_messages(folded, active, **projection_kwargs)
            _scrub_runtime_listings(
                body["messages"],
                active,
                rename_tools=True,
                extra_agent_headers=eff_agent_hdrs,
                extra_skill_headers=eff_skill_hdrs,
                extra_deferred_headers=eff_deferred_hdrs,
                extra_agent_guide_names=eff_guide_names,
            )
            if self._compile_agy_xml:
                body["messages"] = compile_messages_to_agy_envelopes(body["messages"], active, agy_doc=agy_doc)

        binding = TurnBinding(
            active_tools=active,
            model=str(body.get("model") or ""),
            slot_report=slot_report,
            recent_reads=recent_reads,
            drift_verdict=verdict,
        )
        return RequestDecision(action="forward", body=body, binding=binding)

    def create_stream_filter(
        self,
        binding: TurnBinding,
        *,
        commit_gate_policy: CommitGatePolicy | None = None,
    ) -> StreamToolFilter:
        """Create a per-connection adaptive SSE state machine (with optional CommitGate)."""
        return StreamToolFilter(
            binding.active_tools,
            continuations=self._continuations if (self._enable_optimistic_recovery or binding.active_tools.enable_continuations
                                                  or isinstance(binding.active_tools, CliToolMap)) else None,
            recent_reads=binding.recent_reads if self._enable_dynamic_downgrade else None,
            commit_gate_policy=commit_gate_policy,
            model=binding.model,
            limits=self._buffer_limits,
            clock=self._clock,
        )

    def translate_response(self, binding: TurnBinding, message: dict[str, Any]) -> dict[str, Any]:
        """Translate a complete non-streaming / aggregated Anthropic assistant message.

        Shares dynamic downgrade, optimistic recovery registration, and continuation
        algebra with ``StreamToolFilter``. With ``error_event``, returns an Anthropic
        error envelope instead of a message when a tool codec fails.
        """
        out = deepcopy(message)
        if not isinstance(out, dict) or not isinstance(out.get("content"), list):
            return out

        new_content: list[Any] = []
        turn_plans: dict[str, ContinuationPlan] = {}
        turn_step1_ids: dict[str, str] = {}
        optimistic_calls: list[OptimisticCallRecord] = []
        call_origins: list[tuple[str, str, dict[str, Any]]] = []
        fanout_meta: list[tuple[str, str, dict[str, Any]]] = []
        emitted_tool = False
        msg_model = str(out.get("model") or binding.model)

        for block in out["content"]:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                new_content.append(block)
                continue

            name = block.get("name")
            args = block.get("input", {})
            if not block.get("id"):
                block["id"] = _new_tool_call_id()
            call_id = str(block["id"])
            cli_tools = binding.active_tools if isinstance(binding.active_tools, CliToolMap) else None
            if cli_tools is not None and not isinstance(name, str):
                return _codec_error_payload("Invalid CLI tool name")
            if not isinstance(name, str) or (
                not binding.active_tools.is_mapped_upstream(name)
                and not (cli_tools is not None and name not in cli_tools.allowed_mcp)
            ):
                emitted_tool = True
                new_content.append(block)
                continue

            arg_dict = args if isinstance(args, dict) else {}
            if not isinstance(args, dict) and binding.active_tools.alias_native_name(name) is None:
                outcome = _non_object_input_failure(name)
            else:
                outcome = binding.active_tools.reverse_call(name, arg_dict)

            # Dynamic Downgrade (Tier 3 -> Tier 1) via RecentReadIndex — identical to stream path!
            if isinstance(outcome, ContinuationPlan) and self._enable_dynamic_downgrade:
                downgraded = try_downgrade_plan_from_reads(outcome, binding.recent_reads)
                if downgraded is not None:
                    emitted_tool = True
                    call_origins.append((call_id, outcome.orig_name, deepcopy(outcome.orig_input)))
                    if (
                        downgraded.name == "Edit"
                        and self._enable_optimistic_recovery
                        and binding.active_tools.can_continue_with_read
                    ):
                        optimistic_calls.append(OptimisticCallRecord(
                            call_id=call_id,
                            model=msg_model,
                            orig_name=outcome.orig_name,
                            orig_input=deepcopy(outcome.orig_input),
                            emitted_call=downgraded,
                        ))
                    new_content.append({
                        **block,
                        "id": call_id,
                        "name": downgraded.name,
                        "input": downgraded.input,
                    })
                    continue

            if isinstance(outcome, DirectCall):
                emitted_tool = True
                if isinstance(binding.active_tools, CliToolMap):
                    if origin := record_cli_call_origin(call_id, name, arg_dict, outcome):
                        call_origins.append(origin)
                elif (
                    outcome.name == "Edit"
                    and self._enable_optimistic_recovery
                    and binding.active_tools.can_continue_with_read
                ):
                    optimistic_calls.append(OptimisticCallRecord(
                        call_id=call_id,
                        model=msg_model,
                        orig_name=name,
                        orig_input=deepcopy(arg_dict),
                        emitted_call=outcome,
                    ))
                new_content.append({
                    **block,
                    "id": call_id,
                    "name": outcome.name,
                    "input": outcome.input,
                })
            elif isinstance(outcome, FanoutCalls):
                emitted_tool = True
                fanout_meta.append((call_id, outcome.orig_name, outcome.orig_input))
                for sub_i, child in enumerate(outcome.calls):
                    new_content.append({
                        "type": "tool_use",
                        "id": fanout_child_id(call_id, sub_i),
                        "name": child.name,
                        "input": child.input,
                    })
            elif isinstance(outcome, ContinuationPlan):
                emitted_tool = True
                turn_plans[call_id] = outcome
                s1_id = self._continuations._allocate_step1_id(call_id, set(turn_step1_ids.values()))
                turn_step1_ids[call_id] = s1_id
                new_content.append({
                    "type": "tool_use",
                    "id": s1_id,
                    "name": outcome.step1.name,
                    "input": outcome.step1.input,
                })
            elif isinstance(outcome, PassthroughCall):
                emitted_tool = True
                new_content.append({**block, "id": call_id, "name": outcome.name, "input": outcome.input})
            else:
                assert isinstance(outcome, CodecFailure)
                policy = self._buffer_limits.failure_policy
                if policy == "error_event" or isinstance(binding.active_tools, CliToolMap):
                    # An aggregate response has no event channel: return the same
                    # Anthropic error envelope instead of a partial assistant message.
                    return _codec_error_payload(outcome.reason)
                emitted_tool = True
                early_native_name = _early_start_native_name(self._buffer_limits, name)
                fallback_name = _fallback_tool_name(binding.active_tools, name, policy, early_native_name)
                raw_input = outcome.raw_input if isinstance(outcome.raw_input, dict) else {}
                new_content.append({**block, "id": call_id, "name": fallback_name, "input": raw_input})

        for cid, orig_name, orig_input in fanout_meta:
            self._continuations.record_fanout_meta(cid, orig_name, orig_input)
        if call_origins:
            record_origin = getattr(self._continuations, "record_call_origin", None)
            if callable(record_origin):
                for cid, orig_name, orig_input in call_origins:
                    record_origin(cid, orig_name, orig_input)
        if optimistic_calls:
            self._continuations.register_optimistic_calls(optimistic_calls)
        if turn_plans:
            self._continuations.register_turn_plans(model=msg_model, plans=turn_plans, step1_ids=turn_step1_ids)

        out["content"] = new_content
        if emitted_tool and not out.get("stop_reason"):
            out["stop_reason"] = "tool_use"
        return out
