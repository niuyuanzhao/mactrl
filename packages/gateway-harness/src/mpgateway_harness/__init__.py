"""Composable Claude Code <-> Antigravity protocol compatibility translator.

Architecture:
- prompt_slots: Section/slot-based system prompt mapping with drift reporting.
- tool_algebra: Tier-1 (1:1), Tier-2 (N:1 folding & deterministic 1:N fan-out),
  and Tier-3 (2-step sequential plan) tool codec over standard Claude Code schemas.
- dynamic_tier: RecentReadIndex (history-aware Tier-3 -> Tier-1 downgrade) and
  recoverable Edit error classifier (optimistic Tier-1 -> Tier-3 upgrade).
- continuation: 3-state planned micro-loop & optimistic recovery engine with
  Read-output parsing and gracefully degrading bounded LRU fold persistence.
- commit_gate: Rollbackable pre-commit gate for speculative routing & TTFT tuning.
- stream_buffer: Adaptive 4-mode non-stalling, memory-bounded SSE state machine.
- drift_guard: Update-robust contract verifier with fail-closed halt & notify.
- route_profiles: Antigravity-native adaptation profiles for UCP's 5 specialized auxiliary routes.
- agy_compiler: Full-request Antigravity XML upload compiler and fail-closed wire auditor.
- translator: Unified 3-method HarnessTranslator facade with stream/aggregate parity.
"""

from .agy_compiler import (
    DEFAULT_AGY_CODING_FULL,
    DEFAULT_SYSTEM_MESSAGE_PREAMBLE,
    AuditResult,
    audit_compiled_agy_request,
    compile_messages_to_agy_envelopes,
    compile_system_to_agy_xml,
    format_system_message,
    live_agy_coding_full,
    live_system_message_preamble,
    system_starts_with_agy_identity,
)
from .commit_gate import CommitGate, CommitGatePolicy, CommitGateStats
from .continuation import (
    ContinuationEngine,
    FoldedTurnRecord,
    InterceptDecision,
    OptimisticCallRecord,
    ParsedReadOutput,
    format_sse_bytes,
    message_to_sse_events,
    parse_claude_read_output,
    recovery_read_id,
    recovery_retry_id,
    step1_id,
    step2_id,
    try_downgrade_plan_from_reads,
)
from .drift_guard import (
    DriftFinding,
    DriftGuard,
    DriftVerdict,
    HaltNotice,
    ToolContract,
    default_claude_tool_contracts,
)
from .dynamic_tier import CachedReadEntry, RecentReadIndex, classify_recoverable_edit_error
from . import identity
from .prompt_slots import (
    PromptSlot, PromptSlotMapper, SlotReport, default_claude_to_agy_slots, rewrite_agy_stock_system,
)
from .route_profiles import (
    AGY_CODING_IDENTITY,
    AGY_GENERAL_IDENTITY,
    SPECIALIZED_ROUTES,
    adapt_specialized_route,
    ensure_antigravity_identity,
    resolve_specialized_role,
)
from .stream_buffer import BufferLimits, StreamStats, StreamToolFilter
from .tool_algebra import (
    ActiveToolMap,
    CodecFailure,
    ContinuationPlan,
    DirectCall,
    FanoutCalls,
    PassthroughCall,
    ToolAlgebra,
    fanout_child_id,
    normalize_mcp_tool_name,
    parse_fanout_child_id,
)
from .translator import (
    ClaudeProtocolOverlay,
    HarnessTranslator,
    RequestDecision,
    TurnBinding,
    scrub_system_runtime_listings_branding,
    use_claude_protocol_overlay,
)

__all__ = [
    "AGY_CODING_IDENTITY",
    "AGY_GENERAL_IDENTITY",
    "ActiveToolMap",
    "AuditResult",
    "BufferLimits",
    "CachedReadEntry",
    "ClaudeProtocolOverlay",
    "CodecFailure",
    "CommitGate",
    "CommitGatePolicy",
    "CommitGateStats",
    "ContinuationEngine",
    "ContinuationPlan",
    "DEFAULT_AGY_CODING_FULL",
    "DEFAULT_SYSTEM_MESSAGE_PREAMBLE",
    "DirectCall",
    "DriftFinding",
    "DriftGuard",
    "DriftVerdict",
    "FanoutCalls",
    "FoldedTurnRecord",
    "HaltNotice",
    "HarnessTranslator",
    "InterceptDecision",
    "OptimisticCallRecord",
    "ParsedReadOutput",
    "PassthroughCall",
    "PromptSlot",
    "PromptSlotMapper",
    "RecentReadIndex",
    "RequestDecision",
    "SPECIALIZED_ROUTES",
    "SlotReport",
    "StreamStats",
    "StreamToolFilter",
    "ToolAlgebra",
    "ToolContract",
    "TurnBinding",
    "adapt_specialized_route",
    "audit_compiled_agy_request",
    "classify_recoverable_edit_error",
    "compile_messages_to_agy_envelopes",
    "compile_system_to_agy_xml",
    "default_claude_to_agy_slots",
    "default_claude_tool_contracts",
    "ensure_antigravity_identity",
    "fanout_child_id",
    "format_sse_bytes",
    "format_system_message",
    "identity",
    "live_agy_coding_full",
    "live_system_message_preamble",
    "message_to_sse_events",
    "normalize_mcp_tool_name",
    "parse_claude_read_output",
    "parse_fanout_child_id",
    "recovery_read_id",
    "recovery_retry_id",
    "resolve_specialized_role",
    "rewrite_agy_stock_system",
    "scrub_system_runtime_listings_branding",
    "step1_id",
    "step2_id",
    "system_starts_with_agy_identity",
    "try_downgrade_plan_from_reads",
    "use_claude_protocol_overlay",
]
