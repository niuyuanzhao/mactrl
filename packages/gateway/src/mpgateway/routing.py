"""The route loop: ordered candidates, cooldown ladders, too-long handling, and delivery.

For one request the loop walks the route's candidates followed by its fallback routes
(breadth first), healthy candidates before cooling ones. Each candidate is re-checked
when reached (cooldown, open channel breaker, busy source, context budget, forced tool
choice on Gemini chat, antigravity content block, held native refusal); skipped
candidates do not consume one of the ``max_attempts`` dispatch slots.

Per failure category: ``too_long`` moves on without cooldown and records the limit;
``fatal``/``permission``/``refusal`` end the request with the upstream error; a native
Claude reasoning-extraction refusal before any content is held while other candidates
are tried; everything else cools the candidate down (a ``soft``/``rate`` failure may be
retried once after the remaining healthy candidates). When every candidate rejected the
request for context the client receives HTTP 400 ``prompt is too long`` (JSON even for
streaming clients) so it compacts.

The loop is a direct list walk rather than ``mpcore.attempts.AttemptExecutor`` because it
needs reach-time eligibility, slot accounting that excludes skips, dynamic insertion of
transient retries before cooling candidates, and a held refusal outcome.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import importlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import (
    CandidateSpec, GatewayConfigLoader, RouteTable, client_effort_from_body, client_effort_raw,
    bool_setting, EFFORT_DIRECT_VOCAB, resolve_effort, safe_name, species_of, suffix_of, CPA_EFFORT_LEVELS,
)
from .context import (
    CompactionLedger, ContextProbe, HotDocument, client_window, context_budget, effective_compaction,
    over_client_window, tokenizer_family, too_long_message, validate_compaction,
)
from .client_gate import ClientBaseline
from .executor import AnthropicEvent, CandidateFailure, CandidateStream, GatewayExecutor, MessageAggregator, \
    UpstreamTransport
from .failures import UpstreamFailure, as_bridge_failure, classify_transport_error, coerce, from_event, from_http, local
from .health import HealthStore
from .dialects import AnthropicToChatStream, AnthropicToResponsesStream
from .provenance import FallbackMarkers, ThinkingOrigin
from .recovery import AttemptResult, CompactionRecovery, _compaction_directive_index, safe_cuts
from .streams import SourceGate, _Peek, _settle, estimate_tokens, peek_until_commit
from .providers import ProviderRequest, request_url
from .responses import GuardedStream, RouteOutcome, anthropic_sse, error_sse, exhausted_outcome, failure_details, \
    failure_log, fatal_outcome
from .shaping import (
    _CREDENTIAL_HEADERS, REASONING_REFUSAL_CODE, copy_client_headers, demote_mid_system_for_chat,
    has_mid_system_messages, has_server_review, header_value, headers_for_native_claude, invalid_tool_uses,
    is_reasoning_refusal_message, is_safeguard_rejection, is_single_turn_no_thinking, lift_mid_system_messages,
    merge_split_assistant_turns, normalize_tool_ids, prompt_cache_key, raw_session_id, reorder_system_messages,
    repair_generated_tool_ids, request_has_image, sanitize_single_turn_no_thinking, session_key,
    strip_server_review, strip_trailing_post_text_thinking, web_search_tool_kind,
)
from .telemetry import PerfEvent
from .thought_signatures import is_antigravity_model
from .turnguard import LiveEventFilter, strip_fabricated_turn, strip_fabricated_turn_openai
from .usage import structured_usage
from .vision import VisionSettings, assistant_text, collect_text_and_images, image_digest, replace_images, \
    replacement_text
from .websearch import build_responses_request, candidate_runs_server_search, message_from_responses, system_text

_LOGGER = logging.getLogger(__name__)
_MAX_PENDING_FILTER_BYTES = 1024 * 1024
_AGY_SKIP = "agy_fail_closed"
_LOCAL_CANDIDATE_SKIPS = frozenset({_AGY_SKIP, "channel_breaker_open"})
_PERF_SERVING_ROLES = frozenset({"main", "auxiliary", "subagent", "compaction"})
# (max in-flight, first-content seconds) per channel; 0 disables either limit.
# gemini-web uses a wide outer bound: the bridge buffers its reply while the web model runs code,
# so client-visible content can lag minutes behind upstream progress. The bridge fails attempts
# with no upstream event within its own FIRST_EVENT_TIMEOUT; holding the stream uncommitted until
# content keeps that failure before commit, so the route still falls through. Different sessions
# can run in parallel (the bridge serializes turns within one chat), up to the in-flight cap and
# the hard per-minute admission cap below (above which the channel drains while in-flight work finishes).
_SOURCE_GATE_DEFAULTS = {"aistudio": (1, 45.0), "gemini-web": (20, 900.0)}
_SOURCE_RATE_DEFAULTS = {"gemini-web": 60}
# Seconds a request may wait for a busy or draining channel when every other candidate already failed
# or was skipped (0 = fail at once). While a later candidate can still serve, the channel is skipped.
_SOURCE_QUEUE_DEFAULTS = {"aistudio": 300.0, "gemini-web": 300.0}
# Web-session bridges whose upstream failures are mapped status codes: a stalled or canned-reply turn
# (502/504, streamed as overloaded_error) or the bridge's own account cooldown (429 + Retry-After).
# These cool the candidate for the told Retry-After, else this many seconds (the bridge's own
# account cooldown), instead of climbing the hard exponential ladder.
_BRIDGE_FAILURE_COOLDOWN_DEFAULTS = {"gemini-web": 120.0}


def _env_int(environ: Mapping[str, str], keys: tuple[str, ...], default: int) -> int:
    for key in keys:
        raw = environ.get(key)
        if raw is not None and str(raw).strip():
            try:
                return int(str(raw).strip())
            except ValueError:
                pass
    return default


def _env_float(environ: Mapping[str, str], keys: tuple[str, ...], default: float) -> float:
    for key in keys:
        raw = environ.get(key)
        if raw is not None and str(raw).strip():
            try:
                return float(str(raw).strip())
            except ValueError:
                pass
    return default


def _env_bool(environ: Mapping[str, str], keys: tuple[str, ...], default: bool) -> bool:
    for key in keys:
        raw = environ.get(key)
        if raw is not None and str(raw).strip():
            return bool_setting(raw, default)
    return default


@dataclass(frozen=True)
class RouteSettings:
    """Route loop limits; defaults match the operator's deployed values."""

    max_attempts: int = 20
    transient_retries: int = 1
    retry_backoff_s: float = 1.5
    live_peek_seconds: float = 20.0
    live_peek_bytes: int = 64 * 1024
    aistudio_max_inflight: int = _SOURCE_GATE_DEFAULTS["aistudio"][0]
    aistudio_first_content_seconds: float = _SOURCE_GATE_DEFAULTS["aistudio"][1]
    agy_content_block_seconds: int = 3600
    fabricated_turn_guard: bool = True
    effort_routing: bool = True
    agy_fail_closed: bool = field(default_factory=lambda: bool_setting(
        os.environ.get("UNICLAUDE_AGY_FAIL_CLOSED") or os.environ.get("AGY_FAIL_CLOSED"), True))
    automode_retries: int = 1
    automode_share_divisor_cap: int = 3
    automode_timeout_s: float = 90.0
    live_streaming: bool = True
    perf_enabled: bool = True
    classifier_default_budget_tokens: int = 500_000
    source_gate_overrides: Mapping[str, tuple[int, float]] = field(default_factory=dict, kw_only=True)
    source_rate_overrides: Mapping[str, int] = field(default_factory=dict, kw_only=True)
    source_queue_overrides: Mapping[str, float] = field(default_factory=dict, kw_only=True)
    bridge_failure_cooldowns: Mapping[str, float] = field(
        default_factory=lambda: dict(_BRIDGE_FAILURE_COOLDOWN_DEFAULTS), kw_only=True)

    @property
    def source_gate_limits(self) -> dict[str, tuple[int, float]]:
        """Effective channel policies, retaining the legacy AI Studio settings fields."""
        return {**_SOURCE_GATE_DEFAULTS, "aistudio": (self.aistudio_max_inflight, self.aistudio_first_content_seconds),
                **self.source_gate_overrides}

    @property
    def source_gate_rates(self) -> dict[str, int]:
        """Effective per-channel hard admissions-per-minute caps (0 disables draining)."""
        return {**_SOURCE_RATE_DEFAULTS, **self.source_rate_overrides}

    @property
    def source_gate_queues(self) -> dict[str, float]:
        """Effective per-channel capacity queue seconds for requests with no other usable candidate."""
        return {**_SOURCE_QUEUE_DEFAULTS, **self.source_queue_overrides}

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> RouteSettings:
        """Build route settings from ``MPGATEWAY_*`` env vars with legacy ``UNICLAUDE_*`` fallbacks."""
        env = os.environ if environ is None else environ
        source_limits = {}
        for channel, (default_cap, default_seconds) in _SOURCE_GATE_DEFAULTS.items():
            prefix = channel.upper().replace("-", "_")
            prefixes = (f"MPGATEWAY_{prefix}", "UNICLAUDE_AISTUDIO") if channel == "aistudio" else (f"MPGATEWAY_{prefix}",)
            source_limits[channel] = (
                max(0, _env_int(env, tuple(f"{key}_MAX_INFLIGHT" for key in prefixes), default_cap)),
                max(0.0, _env_float(env, tuple(f"{key}_FIRST_CONTENT_SECONDS" for key in prefixes), default_seconds)),
            )
        aistudio_cap, aistudio_seconds = source_limits.pop("aistudio")
        source_rates = {
            channel: max(0, _env_int(env, (f"MPGATEWAY_{channel.upper().replace('-', '_')}_MAX_PER_MINUTE",),
                                     _SOURCE_RATE_DEFAULTS.get(channel, 0)))
            for channel in _SOURCE_GATE_DEFAULTS
        }
        source_queues = {
            channel: max(0.0, _env_float(env, (f"MPGATEWAY_{channel.upper().replace('-', '_')}_QUEUE_SECONDS",),
                                         _SOURCE_QUEUE_DEFAULTS.get(channel, 0.0)))
            for channel in _SOURCE_GATE_DEFAULTS
        }
        bridge_cooldowns = {
            channel: max(1.0, _env_float(
                env, (f"MPGATEWAY_{channel.upper().replace('-', '_')}_FAILURE_COOLDOWN_SECONDS",), default))
            for channel, default in _BRIDGE_FAILURE_COOLDOWN_DEFAULTS.items()
        }
        return cls(
            max_attempts=max(1, _env_int(env, ("MPGATEWAY_ROUTE_MAX_ATTEMPTS", "UNICLAUDE_ROUTE_MAX_ATTEMPTS"), 20)),
            transient_retries=max(0, min(3, _env_int(
                env, ("MPGATEWAY_ROUTE_TRANSIENT_RETRIES", "UNICLAUDE_ROUTE_TRANSIENT_RETRIES"), 1))),
            retry_backoff_s=max(0.0, _env_float(
                env, ("MPGATEWAY_ROUTE_RETRY_BACKOFF_S", "UNICLAUDE_ROUTE_RETRY_BACKOFF_S"), 1.5)),
            live_peek_seconds=max(0.0, _env_float(
                env, ("MPGATEWAY_ROUTE_LIVE_PEEK_SECONDS", "UNICLAUDE_ROUTE_LIVE_PEEK_SECONDS"), 20.0)),
            live_peek_bytes=max(1024, _env_int(
                env, ("MPGATEWAY_ROUTE_LIVE_PEEK_BYTES", "UNICLAUDE_ROUTE_LIVE_PEEK_BYTES"), 64 * 1024)),
            aistudio_max_inflight=aistudio_cap,
            aistudio_first_content_seconds=aistudio_seconds,
            source_gate_overrides=source_limits,
            source_rate_overrides=source_rates,
            source_queue_overrides=source_queues,
            bridge_failure_cooldowns=bridge_cooldowns,
            agy_content_block_seconds=max(0, _env_int(
                env, ("MPGATEWAY_AGY_CONTENT_BLOCK_SECONDS", "UNICLAUDE_AGY_CONTENT_BLOCK_SECONDS"), 3600)),
            fabricated_turn_guard=_env_bool(
                env, ("MPGATEWAY_FABRICATED_TURN_GUARD", "UNICLAUDE_FABRICATED_TURN_GUARD"), True),
            effort_routing=_env_bool(
                env, ("MPGATEWAY_EFFORT_ROUTING", "UNICLAUDE_EFFORT_ROUTING"), True),
            agy_fail_closed=_env_bool(
                env, ("MPGATEWAY_AGY_FAIL_CLOSED", "UNICLAUDE_AGY_FAIL_CLOSED", "AGY_FAIL_CLOSED"), True),
            automode_retries=max(0, min(3, _env_int(env, ("MPGATEWAY_AUTO_MODE_RETRIES", "AUTO_MODE_RETRIES"), 1))),
            automode_share_divisor_cap=max(1, _env_int(
                env, ("MPGATEWAY_AUTO_MODE_SHARE_DIVISOR_CAP", "AUTO_MODE_SHARE_DIVISOR_CAP"), 3)),
            automode_timeout_s=max(1.0, _env_float(
                env, ("MPGATEWAY_AUTO_MODE_LLM_TIMEOUT", "MPGATEWAY_AUTOMODE_TIMEOUT_S", "AUTO_MODE_LLM_TIMEOUT"), 90.0)),
            live_streaming=_env_bool(
                env, ("MPGATEWAY_ROUTE_LIVE_STREAMING", "UNICLAUDE_ROUTE_LIVE_STREAMING"), True),
            perf_enabled=_env_bool(
                env, ("MPGATEWAY_PERF_ENABLED", "UNICLAUDE_PERF_ENABLED"), True),
            classifier_default_budget_tokens=max(0, _env_int(
                env, ("MPGATEWAY_CLASSIFIER_DEFAULT_BUDGET_TOKENS", "OFFLOAD_CLASSIFIER_DEFAULT_BUDGET_TOKENS"),
                500_000)),
        )


@dataclass
class InboundRequest:
    """One client request after dialect normalization to Anthropic Messages."""

    path: str
    payload: dict[str, Any]
    headers: Mapping[str, str]
    body_bytes: int
    client_model: str
    routing_model: str
    stream: bool
    request_class: str = "none"
    raw_request_class: str = "none"
    internal_classifier: bool = False
    automode_protocol: str | None = None
    automode_deadline: float | None = None
    subscription_review_route: bool = False
    log_metadata: dict[str, Any] = field(default_factory=dict)
    client_dialect: str = "anthropic"
    client_payload: dict[str, Any] | None = None
    offload_retrim: Callable[[int | None, dict[str, Any]], Any] | None = None
    original_bytes: int | None = None
    delivery: Any = None


@dataclass
class _TooLong:
    seen: bool = False
    tokens: int | None = None
    limit: int | None = None
    rejected_budget: int | None = None
    upstream_tokens: int | None = None
    upstream_limit: int | None = None
    upstream_pair: tuple[str, int | None, int] | None = None
    family_rejected: dict[str, int] = field(default_factory=dict)

    def note(self, tokens: Any, limit: Any) -> None:
        self.seen = True
        if isinstance(tokens, int):
            self.tokens = max(self.tokens or 0, tokens)
        if isinstance(limit, int):
            self.limit = max(self.limit or 0, limit)


@dataclass
class _RunState:
    request: InboundRequest
    table: RouteTable
    started: float
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    effective_route: str = ""
    errors: list[dict[str, Any]] = field(default_factory=list)
    other_failure: bool = False
    too_long: _TooLong = field(default_factory=_TooLong)
    refusal: tuple[str, dict[str, Any], CandidateSpec] | None = None
    agy_rejected: bool = False
    deferred: dict[str, tuple[UpstreamFailure, CandidateSpec]] = field(default_factory=dict)
    retry_counts: dict[str, int] = field(default_factory=dict)
    # Wall-clock time before which a deferred retry of a candidate must not run (its told Retry-After).
    retry_not_before: dict[str, float] = field(default_factory=dict)
    # Candidates skipped only because their channel was busy or draining: (route, candidate key).
    capacity_skips: list[tuple[str, str]] = field(default_factory=list)
    queue_deadline: float | None = None
    slots_used: int = 0
    primary_candidate_count: int = 0
    image_body: dict[str, Any] | None = None
    image_error: UpstreamFailure | None = None
    log: dict[str, Any] = field(default_factory=dict)
    recovering: bool = False
    recovery: CompactionRecovery | None = None
    flushed_probe_stats: dict[tuple[str, str], int] = field(default_factory=dict)
    last_upstream_latency_ms: float | None = None

    def __post_init__(self) -> None:
        if not self.effective_route:
            self.effective_route = self.request.routing_model


class RouteRunner:
    """Execute one inbound request against the published route table."""

    def __init__(
        self, *, config_loader: GatewayConfigLoader, executor: GatewayExecutor, transport: UpstreamTransport,
        health: HealthStore | None = None, thinking: ThinkingOrigin | None = None,
        markers: FallbackMarkers | None = None, ledger: CompactionLedger | None = None,
        compaction: HotDocument | None = None, overrides: HotDocument | None = None,
        client_gate: ClientBaseline | None = None, plugins: Any = None, settings: RouteSettings | None = None,
        data_dir: Path | None = None, telemetry: Any = None, log_sink: Any = None,
        count_tokens: Callable[..., Any] | None = None,
        pricing: Any = None,
    ) -> None:
        self.config_loader = config_loader
        self.executor = executor
        self.transport = transport
        self.health = health or HealthStore()
        self.thinking = thinking or ThinkingOrigin()
        self.markers = markers or FallbackMarkers()
        self.ledger = ledger
        self.compaction = compaction
        self.overrides = overrides
        self.client_gate = client_gate
        self.plugins = plugins
        self.settings = settings or RouteSettings()
        self.data_dir = data_dir
        self.telemetry = telemetry
        self.log_sink = log_sink
        self.count_tokens = count_tokens
        self.pricing = pricing
        self.source_gate = SourceGate(self.settings.source_gate_limits, self.settings.source_gate_rates,
                                      queues=self.settings.source_gate_queues)
        self.request_classes: dict[str, int] = {}
        self.context_stats: dict[str, dict[str, int]] = {}
        self.mid_system = {"demoted": 0, "control_only_dropped": 0}
        self._agy_blocked: dict[str, float] = {}
        self._agy_fail_closed_skips = 0
        self._last_agy_fail_closed: dict[str, Any] | None = None
        self._last_primary_hit: dict[str, tuple[float, str, str]] = {}

    # -- configuration views -------------------------------------------------------------
    def compaction_config(self) -> dict[str, Any]:
        """The effective compaction document (defaults when missing)."""
        value = self.compaction.get() if self.compaction is not None else None
        return value if value is not None else validate_compaction({})

    def budget_for(self, upstream: str) -> int | None:
        """Operator-written context budget for an upstream (``None`` = pass-through)."""
        return context_budget(self.overrides.get() if self.overrides is not None else None, upstream)

    def describe_effective_budget(
        self,
        upstream: str,
        candidate: CandidateSpec | None = None,
        *,
        internal_classifier: bool = False,
    ) -> dict[str, Any]:
        """Single source of truth for per-candidate effective context budget and its winning source."""
        global_budget = self.budget_for(upstream)
        raw_member = candidate.input_budget if candidate is not None else None
        route_budget = (
            raw_member
            if isinstance(raw_member, int) and not isinstance(raw_member, bool) and raw_member > 0
            else None
        )
        low_tier_threshold: int | None = None
        if self.pricing is not None:
            fn = getattr(self.pricing, "low_tier_threshold", None)
            th = fn(upstream) if callable(fn) else None
            if isinstance(th, int) and not isinstance(th, bool) and th > 0:
                low_tier_threshold = th
        low_tier_cap = (
            max(1, int(low_tier_threshold * 0.90))
            if (internal_classifier and low_tier_threshold is not None) else None
        )
        classifier_default = (
            self.settings.classifier_default_budget_tokens
            if (internal_classifier and self.settings.classifier_default_budget_tokens > 0) else None
        )

        effective: int | None = None
        source = "passthrough"
        # Precedence on ties: route > low_tier_cap > override.
        for label, val in (("route", route_budget), ("low_tier_cap", low_tier_cap), ("override", global_budget)):
            if val is not None and (effective is None or val < effective):
                effective = val
                source = label
        if effective is None and classifier_default is not None:
            effective = classifier_default
            source = "classifier_default"
        return {
            "global_budget": global_budget,
            "route_budget": route_budget,
            "low_tier_threshold": low_tier_threshold,
            "low_tier_cap": low_tier_cap,
            "classifier_default": classifier_default,
            "effective_budget": effective,
            "effective_source": source,
        }

    def _effective_budget_for(self, request: InboundRequest, upstream: str,
                              candidate: CandidateSpec | None = None) -> int | None:
        """Effective per-candidate context budget combining route-member, model override, and low-price tier caps."""
        return self.describe_effective_budget(
            upstream, candidate=candidate, internal_classifier=request.internal_classifier,
        )["effective_budget"]

    # -- helpers -----------------------------------------------------------------------
    def _channel_members(self, channel: str = "") -> list[str]:
        try:
            table = self.config_loader.table()
        except Exception:
            return []
        names = list(table.all_route_candidates()) + list(table.direct)
        vision_raw = table.vision.get("preprocess_model")
        if vision_raw:
            names.append(safe_name(str(vision_raw)))
            sp = safe_name(species_of(str(vision_raw)))
            if sp:
                names.append(sp)
        if not channel:
            return names
        return [name for name in names if self._channel_for(table, name) == channel]

    def _channel_of_name(self, name: str) -> str:
        try:
            table = self.config_loader.table()
        except Exception:
            return "antigravity" if name.lower().startswith("antigravity-") else ""
        return self._channel_for(table, name)

    def _bridge_failure(self, candidate: CandidateSpec, failure: UpstreamFailure) -> UpstreamFailure:
        """Apply the channel's web-bridge failure semantics (told short cooldown, no hard ladder)."""
        cooldown = self.settings.bridge_failure_cooldowns.get(candidate.channel)
        return failure if cooldown is None else as_bridge_failure(failure, cooldown)

    def _mark_failure(self, candidate: CandidateSpec, failure: UpstreamFailure) -> None:
        failure = self._bridge_failure(candidate, failure)
        self.health.mark_failure(
            candidate.id, failure, channel=candidate.channel,
            channel_members=lambda ch=candidate.channel: self._channel_members(ch),
            channel_of=self._channel_of_name,
        )
        if failure.category == "rate" and failure.local_code == "queue_timeout":
            self.source_gate.note_queue_timeout(candidate.channel)

    def _settle_deferred(self, state: _RunState, winner: str | None = None) -> None:
        if winner is not None:
            state.deferred.pop(winner, None)
        for _, (failure, candidate) in list(state.deferred.items()):
            self._mark_failure(candidate, failure)
        state.deferred.clear()

    def _agy_block(self, session: str | None) -> None:
        if session and self.settings.agy_content_block_seconds > 0:
            self._agy_blocked[session] = time.time() + self.settings.agy_content_block_seconds
            now = time.time()
            for key in [k for k, until in self._agy_blocked.items() if until <= now]:
                self._agy_blocked.pop(key, None)

    def _agy_blocked_now(self, session: str | None) -> bool:
        return bool(session) and self._agy_blocked.get(session or "", 0) > time.time()

    @staticmethod
    def _is_agy_content_rejection(candidate: CandidateSpec, failure: UpstreamFailure) -> bool:
        return candidate.channel == "antigravity" and failure.google_unexplained_exhausted

    def _apply_effort(self, candidate: CandidateSpec, body: dict[str, Any], client_tier: str | None,
                      route_name: str) -> tuple[dict[str, Any], str, dict[str, Any]]:
        upstream = candidate.upstream or candidate.model
        species = species_of(upstream) or upstream
        member: dict[str, Any] = {"upstream": upstream}
        if candidate.efforts:
            member["efforts"] = candidate.efforts
        if candidate.direct and not candidate.efforts and self.settings.effort_routing:
            raw = client_effort_raw(body)
            legacy = suffix_of(upstream)
            if raw is None:
                effort, source = legacy, "direct_default"
            elif raw in EFFORT_DIRECT_VOCAB:
                effort, source = raw, "direct_passthrough"
            else:
                effort, source = legacy, "direct_default"
            shown: Any = raw if raw is not None else client_tier
        elif not self.settings.effort_routing:
            effort = suffix_of(upstream)
            source = "legacy_suffix" if effort else "none"
            shown = client_tier
        else:
            effort, source = resolve_effort(client_tier, member)
            shown = client_tier
        meta = {"species": species, "client_effort": shown, "upstream_effort": effort, "effort_source": source,
                "degraded": None}
        if candidate.upstream is None:
            return body, candidate.model, meta
        model = f"{species}({effort})" if effort else upstream
        if candidate.native_claude and effort and effort in CPA_EFFORT_LEVELS:
            output_config = body.get("output_config")
            merged = dict(output_config) if isinstance(output_config, Mapping) else {}
            if merged.get("effort") != effort:
                merged["effort"] = effort
                body = {**body, "output_config": merged}
        elif not candidate.native_claude and candidate.wire_dialect != "passthrough":
            body = {k: v for k, v in body.items() if k not in ("output_config", "reasoning_effort")}
        meta["upstream_effort"] = effort or suffix_of(upstream)
        return body, model, meta

    def _upstream_headers(self, candidate: CandidateSpec, request: InboundRequest, body: dict[str, Any],
                          client_headers: dict[str, str], cache: Mapping[str, Any],
                          *, native_search: bool = False) -> tuple[dict[str, Any], dict[str, str]]:
        if candidate.native_claude or native_search:
            headers = headers_for_native_claude(client_headers, channel=candidate.channel)
            if native_search and header_value(headers, "anthropic-version") is None:
                headers["anthropic-version"] = "2023-06-01"
            return body, headers
        if candidate.upstream is None:
            return body, {}
        headers = {}
        key = prompt_cache_key(request.headers, body, cache)
        if candidate.channel == "opencode":
            raw = raw_session_id(request.headers, body) or f"ucp_opencode_{uuid.uuid4().hex}"
            headers["x-opencode-session"] = hashlib.sha256(raw.encode()).hexdigest()
        if key:
            headers["X-Session-ID"] = key
            headers["X-Client-Request-Id"] = key
            if candidate.wire_dialect != "passthrough":
                body = {**body, "prompt_cache_key": key}
        return body, headers

    @staticmethod
    def _extra_body(candidate: CandidateSpec, body: Mapping[str, Any]) -> dict[str, Any]:
        """Fields a translating candidate must receive verbatim (dropped by the dialect codec otherwise)."""
        key = body.get("prompt_cache_key")
        return {"prompt_cache_key": key} if candidate.wire_dialect != "passthrough" and isinstance(key, str) else {}

    def agy_audit_status(self) -> dict[str, Any]:
        """Return the local Antigravity refusal counter and its latest bounded diagnostic."""
        return {"fail_closed_skips": self._agy_fail_closed_skips,
                "last_fail_closed": copy.deepcopy(self._last_agy_fail_closed)}

    @staticmethod
    def _is_agy(candidate: CandidateSpec) -> bool:
        return candidate.channel == "antigravity" or is_antigravity_model(candidate.model, candidate.upstream)

    @staticmethod
    def _agy_compiler() -> Any:
        try:
            return importlib.import_module("mpgateway_harness.agy_compiler")
        except ImportError:
            return None

    def _agy_doc(self) -> Mapping[str, Any] | None:
        doc = getattr(self.plugins, "agy_features", None)
        return doc.get() if doc is not None else None

    def _compile_agy_messages(self, body: dict[str, Any]) -> dict[str, Any]:
        compiler = self._agy_compiler()
        compile_messages = getattr(compiler, "compile_messages_to_agy_envelopes", None)
        if callable(compile_messages) and isinstance(body.get("messages"), list):
            return {**body, "messages": compile_messages(body["messages"], agy_doc=self._agy_doc())}
        return body

    def _audit_agy(self, candidate: CandidateSpec, body: dict[str, Any], *,
                   binding: Any = None, original: Mapping[str, Any] | None = None,
                   check_tools: bool = True) -> None:
        if not self._is_agy(candidate) or not self.settings.agy_fail_closed:
            return
        harness = getattr(self.plugins, "harness", None)
        role = getattr(binding, "specialized_role", None)
        translator = getattr(harness, "translator", None)
        reason = getattr(binding, "fail_closed_reason", None)
        if bool(getattr(getattr(translator, "drift_guard", None), "is_halted", False)):
            reason = "drift_guard_halted"
        if not reason and original is not None and role is None and binding is None and original.get("tools"):
            try:
                from .harness_wiring import has_mappable_tools
            except ImportError:
                reason = "agy_compiler_unavailable"
            else:
                if has_mappable_tools(original):
                    reason = "harness_disabled" if harness is None else "untranslated_coding_tools"
        compiler = self._agy_compiler()
        audit = getattr(compiler, "audit_compiled_agy_request", None)
        violations: list[dict[str, str]] = []
        if not reason:
            if not callable(audit):
                reason = "agy_compiler_unavailable"
            else:
                try:
                    view = {"system": body.get("system")} if role == "offload-classifier" else body
                    result = audit(
                        view,
                        check_tools=check_tools,
                        agy_doc=self._agy_doc(),
                        mask_automode_transcript=(role == "automode-classifier"),
                    )
                    active = getattr(getattr(binding, "turn", None), "active_tools", None)
                    check_cli = getattr(active, "wire_violations", None)
                    violations = check_cli(view, result.violations) if check_cli else list(result.violations)
                    if violations or (not result.ok and not result.violations):
                        first = violations[0].get("kind", "violation") if violations else "violation"
                        reason = f"wire_audit:{first}"
                except Exception as exc:
                    reason = f"wire_audit_error:{type(exc).__name__}"
        if reason:
            if not violations:
                violations = [{"kind": reason, "location": "gateway", "snippet": ""}]
            self._agy_fail_closed_skips += 1
            self._last_agy_fail_closed = {
                "at": time.time(), "candidate": candidate.id, "reason": reason,
                "violations": [{"kind": str(v.get("kind") or "unknown")[:80],
                                "location": str(v.get("location") or "")[:120],
                                "snippet": str(v.get("snippet") or "")[:120]} for v in violations[:20]],
            }
            _LOGGER.warning("Antigravity request skipped: candidate=%s reason=%s", candidate.id, reason)
            raise CandidateFailure(local(_AGY_SKIP, phase="prepare", message=f"{_AGY_SKIP}:{reason}"))

    def _require_open_channel(self, candidate: CandidateSpec) -> None:
        breaker = self.health.channel_breaker(candidate.channel)
        if breaker is not None:
            raise CandidateFailure(local("channel_breaker_open", phase="prepare",
                                         message=f"channel_breaker_open:{candidate.channel}:{breaker['reason']}"))

    @staticmethod
    def _note_local_skip(state: _RunState, candidate: CandidateSpec, failure: UpstreamFailure) -> None:
        state.other_failure = True
        state.slots_used -= 1
        state.errors.append({"model": candidate.id, "skipped": failure.message})
        state.log["attempt_trail"].append(f"SKIP {candidate.id}: {failure.message}")

    # -- per-candidate shaping -----------------------------------------------------------
    def _shape(self, candidate: CandidateSpec, body: dict[str, Any], route_name: str,
               request: InboundRequest, *, review: bool, search_kind: str | None,
               native_search: bool = False, takeover: bool = False) -> tuple[dict[str, Any], Any]:
        if not review:
            body, _ = repair_generated_tool_ids(body)
        if not candidate.native_claude:
            body, _ = self.thinking.without_unframed(body)
        binding = None
        if self.plugins is not None:
            prep_harness = getattr(self.plugins, "prepare_candidate_with_harness", None)
            if callable(prep_harness):
                body, binding = prep_harness(candidate, body, route_name=route_name,
                                             is_search_dialog=search_kind is not None,
                                             internal_classifier=request.internal_classifier,
                                             **({"native_search": True} if native_search else {}))
            else:
                body = self.plugins.prepare_candidate_payload(candidate, body)
        if self._is_agy(candidate) and getattr(self.plugins, "harness", None) is None:
            try:
                from mpgateway_harness.identity import prepend_antigravity_identity_if_missing
            except ImportError:
                pass  # The wire audit rejects attempts when the compiler is unavailable.
            else:
                body, _ = prepend_antigravity_identity_if_missing(body, agy_doc=self._agy_doc(), coding=takeover)
        if candidate.native_claude or (search_kind is not None and candidate_runs_server_search(candidate, search_kind)):
            if not review:
                body, _ = normalize_tool_ids(body)
            if candidate.native_claude:
                body, _ = self.thinking.for_native_claude(body)
            body, _ = merge_split_assistant_turns(body)
            if candidate.native_claude:
                body, _ = self.markers.restore(body)
            body, _ = reorder_system_messages(body)
            return (self._compile_agy_messages(body) if self._is_agy(candidate) else body), binding
        if candidate.channel in ("aistudio", "vertex-api"):
            body, _ = self.thinking.for_signed_source(body, candidate.channel)
        if candidate.uses_antigravity_gemini and not takeover:
            compiler = self._agy_compiler()
            live_preamble = getattr(compiler, "live_system_message_preamble", None)
            body, demoted, dropped = demote_mid_system_for_chat(
                body, antigravity_format=True,
                preamble=live_preamble(self._agy_doc()) if callable(live_preamble) else None)
            self.mid_system["demoted"] += demoted
            self.mid_system["control_only_dropped"] += dropped
        if candidate.wire_dialect == "passthrough":
            body, _ = normalize_tool_ids(body)
            body, _ = merge_split_assistant_turns(body)
            body, _ = reorder_system_messages(body)
        if self._is_agy(candidate) and getattr(binding, "specialized_role", None) != "offload-classifier":
            body = self._compile_agy_messages(body)
        return body, binding

    # -- context ----------------------------------------------------------------------
    def _record_context_stat(self, upstream: str, verdict: str, count: int = 1) -> None:
        key = species_of(upstream) or str(upstream)
        bucket = self.context_stats.setdefault(key, {})
        bucket[verdict] = bucket.get(verdict, 0) + count

    async def _context_skip(self, state: _RunState, probe: ContextProbe, candidate: CandidateSpec) -> str | None:
        upstream = candidate.upstream or candidate.model
        budget = self._effective_budget_for(state.request, upstream, candidate=candidate)
        too_long = state.too_long
        if budget is not None and not state.recovering:
            if too_long.rejected_budget is not None and budget <= too_long.rejected_budget:
                too_long.note(None, budget)
                return f"context_too_long: budget={budget} <= rejected={too_long.rejected_budget}"
            family = tokenizer_family(upstream)
            rejected = too_long.family_rejected.get(family) if family else None
            if rejected is not None and budget <= rejected:
                too_long.note(None, budget)
                return f"context_too_long: budget={budget} <= family_rejected={rejected}"
        if self._is_agy(candidate) and probe.countable and candidate.id not in probe.verdicts:
            # The probe receives raw client context; never send it to Antigravity.
            token_probe = ContextProbe(
                probe.body, probe.raw_len, countable=False,
                budget_for=lambda up, c=candidate: self._effective_budget_for(state.request, up, candidate=c),
                count=None)
            verdict, detail = await token_probe.verdict(candidate.id, upstream)
            probe.verdicts[candidate.id] = (verdict, detail)
            for species, counts in token_probe.stats.items():
                p_bucket = probe.stats.setdefault(species, {})
                for name, value in counts.items():
                    p_bucket[name] = p_bucket.get(name, 0) + value
        else:
            verdict, detail = await probe.verdict(candidate.id, upstream)
        for species, counts in probe.stats.items():
            bucket = self.context_stats.setdefault(species, {})
            for name, value in counts.items():
                seen = state.flushed_probe_stats.get((species, name), 0)
                if value > seen:
                    bucket[name] = bucket.get(name, 0) + (value - seen)
                    state.flushed_probe_stats[(species, name)] = value
        if verdict != "too_long" or state.recovering:
            return None
        too_long.note(detail.get("tokens"), detail.get("budget"))
        return f"context_too_long: tokens={detail.get('tokens')} > budget={detail.get('budget')}"

    def _on_too_long(self, state: _RunState, candidate: CandidateSpec, failure: UpstreamFailure,
                     session: str | None) -> None:
        too_long = state.too_long
        too_long.note(failure.context_tokens, failure.context_limit)
        if isinstance(failure.context_tokens, int):
            too_long.upstream_tokens = max(too_long.upstream_tokens or 0, failure.context_tokens)
        if isinstance(failure.context_limit, int):
            too_long.upstream_limit = max(too_long.upstream_limit or 0, failure.context_limit)
        upstream = candidate.upstream or candidate.model
        limit = failure.context_limit
        tokens = failure.context_tokens
        if isinstance(limit, int) and limit > 0:
            if too_long.upstream_pair is None or limit >= too_long.upstream_pair[2]:
                too_long.upstream_pair = (upstream, tokens if isinstance(tokens, int) and tokens > 0 else None, limit)
        request = state.request
        if (self.ledger is not None and session and request.raw_request_class == "main"
                and request.request_class in ("main", "offload_handoff") and isinstance(tokens, int) and tokens > 0):
            self.ledger.observe(session, tokens, request.original_bytes or request.body_bytes)
        budget = self.budget_for(upstream)
        if budget is not None:
            too_long.rejected_budget = max(too_long.rejected_budget or 0, budget)
        family = tokenizer_family(upstream)
        if family and isinstance(limit, int) and limit > 0:
            too_long.family_rejected[family] = max(too_long.family_rejected.get(family, 0), limit)
        self._record_context_stat(upstream, "rejected")
        state.errors.append({"model": candidate.id, "status": failure.http_status,
                             "error": failure_details(failure), "too_long": True})

    def _too_long_outcome(self, state: _RunState, tokens: int | None, limit: int | None, *,
                          pair: tuple[str, int | None, int] | None = None) -> RouteOutcome:
        request = state.request
        outcome = fatal_outcome(too_long_message(tokens, limit), 400, stream=request.stream, path=request.path,
                                kind="too_long",
                                too_long_tokens=(pair[1] if pair and pair[1] else tokens),
                                too_long_limit=(pair[2] if pair else limit),
                                too_long_model=(pair[0] if pair else None))
        self._log_error(state, outcome, "context_too_long")
        return outcome

    # -- vision ------------------------------------------------------------------------
    async def _images_to_text(self, state: _RunState, body: dict[str, Any]) -> tuple[dict[str, Any] | None,
                                                                                     UpstreamFailure | None]:
        table = state.table
        candidate_key = table.vision_candidate()
        if not candidate_key:
            return None, local("vision_preprocess_failed", phase="preprocess",
                               message="vision.preprocess_model is not configured")
        spec = table.candidate_spec("", candidate_key)
        if spec is None:
            return None, local("vision_preprocess_failed", phase="preprocess", message="vision model unresolvable")
        settings = VisionSettings(table.vision, data_dir=self.data_dir)
        _, images = collect_text_and_images(body)
        if not images:
            return copy.deepcopy(body), None
        unique: dict[str, dict[str, Any]] = {}
        for image in images:
            unique.setdefault(image_digest(image), image)
        replacements: dict[str, str] = {}
        for digest, image in unique.items():
            key = settings.cache_key(digest, candidate_key)
            cached = await asyncio.to_thread(settings.load, key)
            if cached:
                replacements[digest] = replacement_text(digest, cached, True)
                continue
            skip = self.health.skip_reason(spec.id, channel=spec.channel,
                                           species_key=safe_name(spec.species) if spec.upstream else None)
            if skip:
                return None, local("vision_preprocess_unavailable", phase="preprocess", message=skip)
            request_body = settings.request_body(body, image, digest, spec.upstream or spec.model)
            if self.plugins is not None:
                harness = getattr(self.plugins, "harness", None)
                if harness is not None:
                    request_body = harness.ensure_bare_identity(request_body, candidate=spec)
                else:
                    request_body = self.plugins.prepare_candidate_payload(spec, request_body)
            if self._is_agy(spec):
                try:
                    from mpgateway_harness.identity import prepend_antigravity_identity_if_missing
                except ImportError:
                    pass
                else:
                    request_body, _ = prepend_antigravity_identity_if_missing(
                        request_body, agy_doc=self._agy_doc(), coding=False)
                request_body = self._compile_agy_messages(request_body)
            vision_started = time.monotonic()
            # The vision call shares the candidate channel's admission and first-content limits.
            refused = self.source_gate.admit(spec.channel)
            if refused:
                return None, local("vision_preprocess_unavailable", phase="preprocess", message=refused)
            try:
                message, meta = await self._aggregate_call_meta(
                    spec, request_body, {}, route_name="vision",
                    content_deadline=self.source_gate.content_deadline(spec.channel))
            except CandidateFailure as exc:
                self._emit_perf(state, kind="attempt", status="error", candidate=spec,
                                http_status=exc.failure.http_status or None, started=vision_started,
                                role="vision", mode="aggregate", transport=self._transport_label(spec))
                if exc.failure.local_code not in _LOCAL_CANDIDATE_SKIPS:
                    self._mark_failure(spec, exc.failure)
                return None, exc.failure.at("preprocess")
            finally:
                self.source_gate.release(spec.channel)
            self._emit_perf(state, kind="attempt", status="success", candidate=spec, http_status=200,
                            started=vision_started, usage=message.get("usage"), role="vision",
                            headers_at=meta["headers_at"], first_content=meta["first_content_at"],
                            first_text=meta["first_text_at"], last_content=meta["last_content_at"],
                            terminal_at=meta["terminal_at"], mode="aggregate",
                            transport=self._transport_label(spec), upstream_stream=meta["upstream_stream"])
            text = assistant_text(message).strip()
            if not text:
                return None, local("vision_preprocess_empty", phase="preprocess")
            await asyncio.to_thread(settings.save, key, digest, candidate_key, text)
            replacements[digest] = replacement_text(digest, text, False)
        return replace_images(body, replacements), None

    # -- upstream calls -----------------------------------------------------------------
    @staticmethod
    def _transport_label(candidate: CandidateSpec) -> str:
        return "native" if candidate.wire_dialect == "passthrough" else "converter"

    async def _open(self, candidate: CandidateSpec, body: dict[str, Any], headers: dict[str, str], *,
                    route_name: str, binding: Any = None,
                    original: Mapping[str, Any] | None = None,
                    content_deadline: float | None = None,
                    force_stream: bool = True) -> CandidateStream:
        try:
            req = self.executor.prepare(candidate, body, extra_headers=headers,
                                        extra_body=self._extra_body(candidate, body),
                                        force_stream=force_stream)
        except (ValueError, TypeError, RecursionError) as exc:
            raise CandidateFailure(local("request_failed", status=400, phase="prepare",
                                         message=type(exc).__name__)) from None
        except PermissionError:
            raise CandidateFailure(UpstreamFailure(http_status=403, error_type="permission_error",
                                                   message="Candidate refused by harness drift guard.",
                                                   phase="prepare")) from None
        # Offload transcripts embed serialized request data; audit only the framing system.
        if getattr(binding, "specialized_role", None) == "offload-classifier":
            self._audit_agy(candidate, body, binding=binding, original=original)
        else:
            self._audit_agy(candidate, req.body, binding=binding, original=original)
        self._require_open_channel(candidate)
        timeout: float | None = None
        if content_deadline is not None:
            remaining = content_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                             message="queue_timeout waiting for headers"))
            timeout = remaining
        try:
            if timeout is not None:
                return await asyncio.wait_for(
                    self.executor.open(candidate, req, self.transport, route_name=route_name, timeout=timeout),
                    timeout=timeout,
                )
            return await self.executor.open(candidate, req, self.transport, route_name=route_name)
        except (TimeoutError, asyncio.TimeoutError):
            raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                         message="queue_timeout waiting for headers")) from None
        except CandidateFailure as exc:
            if content_deadline is not None and exc.failure.local_code in ("idle_timeout", "connect_timeout", "pool_timeout"):
                raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                             message="queue_timeout waiting for headers")) from None
            raise

    @staticmethod
    def _note_event_timing(event: AnthropicEvent, timings: dict[str, Any]) -> None:
        now = time.monotonic()
        kind = event.data.get("type") or event.name
        if kind in ("content_block_start", "content_block_delta"):
            if timings["first_content_at"] is None:
                timings["first_content_at"] = now
            timings["last_content_at"] = now
            block = event.data.get("content_block") or event.data.get("delta") or {}
            if isinstance(block, Mapping) and block.get("type") in ("text", "text_delta"):
                if timings["first_text_at"] is None:
                    timings["first_text_at"] = now
        elif kind == "message_stop":
            timings["terminal_at"] = now

    async def _aggregate_call_meta(
        self, candidate: CandidateSpec, body: dict[str, Any], headers: dict[str, str], *,
        route_name: str, content_deadline: float | None = None, binding: Any = None,
        original: Mapping[str, Any] | None = None, force_stream: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        stream = await self._open(candidate, body, headers, route_name=route_name, binding=binding,
                                  original=original, content_deadline=content_deadline, force_stream=force_stream)
        aggregator = MessageAggregator(model=candidate.model)
        timings: dict[str, Any] = {
            "headers_at": stream.headers_at,
            "first_content_at": None,
            "first_text_at": None,
            "last_content_at": None,
            "terminal_at": None,
            "upstream_stream": stream.upstream_stream,
            "safeguard_updates": aggregator.safeguard_updates,
        }
        try:
            if content_deadline is not None:
                peek = await peek_until_commit(stream, peek_seconds=0, peek_bytes=self.settings.live_peek_bytes,
                                               content_deadline=content_deadline)
                if peek.failure is not None:
                    raise CandidateFailure(peek.failure)
                for event in peek.prefix:
                    self._note_event_timing(event, timings)
                    aggregator.feed(event)
                if peek.pending is not None:
                    try:
                        event = await peek.pending
                        self._note_event_timing(event, timings)
                        aggregator.feed(event)
                    except StopAsyncIteration:
                        pass
            async for event in stream:
                self._note_event_timing(event, timings)
                aggregator.feed(event)
        finally:
            await stream.aclose()
        if not aggregator.terminal:
            raise CandidateFailure(local("stream_closed_before_terminal_event", phase="stream"))
        return aggregator.result(), timings

    async def _aggregate_call(self, candidate: CandidateSpec, body: dict[str, Any], headers: dict[str, str], *,
                              route_name: str, content_deadline: float | None = None, binding: Any = None,
                              original: Mapping[str, Any] | None = None,
                              force_stream: bool = True) -> dict[str, Any]:
        message, _ = await self._aggregate_call_meta(
            candidate, body, headers, route_name=route_name, content_deadline=content_deadline,
            binding=binding, original=original, force_stream=force_stream,
        )
        return message

    async def _compaction_call(self, state: _RunState, probe: ContextProbe, candidate: CandidateSpec,
                               body: dict[str, Any], headers: dict[str, str], route_name: str,
                               content_deadline: float | None, recovery_cfg: Mapping[str, Any], *,
                               binding: Any = None, original: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """One compaction attempt; a too-long (or splittable rate) failure is recovered by split-and-reattach."""
        recovery = state.recovery
        if recovery is None:
            recovery = CompactionRecovery(max_calls=int(recovery_cfg.get("max_calls", 8)), split_on_rate=True)
            state.recovery = recovery

        async def execute(part: dict[str, Any]) -> AttemptResult:
            try:
                return AttemptResult(message=await self._aggregate_call(candidate, part, headers, route_name=route_name,
                                                                        content_deadline=content_deadline, binding=binding,
                                                                        original=original))
            except CandidateFailure as exc:
                if self._is_agy_content_rejection(candidate, exc.failure):
                    recovery.remaining = 0
                return AttemptResult(failure=exc.failure)

        verdict, detail = probe.verdicts.get(candidate.id, ("", {}))
        if verdict == "too_long":
            first = AttemptResult(failure=UpstreamFailure(
                http_status=400, error_type="invalid_request_error", error_code="context_length_exceeded",
                phase="preflight", context_tokens=detail.get("tokens"), context_limit=detail.get("budget")))
        else:
            first = await execute(body)
        failure = first.failure
        messages = body.get("messages")
        directive_idx = _compaction_directive_index(messages) if isinstance(messages, list) else None
        splittable = failure is not None and (failure.category == "too_long" or (
            failure.category == "rate" and not self._is_agy_content_rejection(candidate, failure)
            and failure.local_code != "queue_timeout" and directive_idx is not None
            and safe_cuts(messages[:directive_idx])))
        result = first
        if splittable:
            remaining = state.started + float(recovery_cfg.get("timeout_seconds", 540)) - time.monotonic()
            if remaining > 0:
                try:
                    result = await asyncio.wait_for(recovery.run(body, first, execute), remaining)
                except (TimeoutError, asyncio.TimeoutError):
                    result = first
            state.log.setdefault("metadata", {})["compaction_recovery"] = recovery.events[-8:]
        if result.failure is not None or result.message is None:
            raise CandidateFailure(result.failure or local("aggregation_returned_none", phase="aggregate"))
        return result.message

    async def _search_call(self, candidate: CandidateSpec, body: dict[str, Any], *, model: str, kind: str,
                           request: InboundRequest, cache: Mapping[str, Any], route_name: str) -> dict[str, Any]:
        instructions = None
        if candidate.channel == "antigravity":
            instructions = system_text(body.get("system"))
        key = prompt_cache_key(request.headers, body, cache)
        responses_body = build_responses_request(body, model=model, instructions=instructions, cache_key=key)
        headers = {"X-Session-ID": key, "X-Client-Request-Id": key} if key else {}
        search_candidate = candidate.model_copy(update={"wire_dialect": "openai_responses", "provider": "openai",
                                                        "model": model, "effort": None})
        req = ProviderRequest(url=request_url(candidate.base_url, "responses"), headers=dict(headers),
                              body=responses_body, dialect="responses", candidate_id=candidate.id)
        response = await self._send_json(search_candidate, req, route_name=route_name)
        try:
            return message_from_responses(response, model=request.client_model, kind=kind, request_body=body)
        except Exception as exc:
            raise CandidateFailure(local("invalid_response_envelope", phase="aggregate",
                                         message=f"parse failed: {type(exc).__name__}: {exc}")) from None

    async def _send_json(self, candidate: CandidateSpec, req: Any, *, route_name: str,
                         timeout: float | None = None) -> dict[str, Any]:
        self._audit_agy(candidate, req.body)
        self._require_open_channel(candidate)
        bind = getattr(self.transport, "candidate_scope", None)
        try:
            if bind is not None:
                with bind(route_name, candidate):
                    response = await self.transport.send_json(req, timeout)
            else:
                response = await self.transport.send_json(req, timeout)
        except Exception as exc:
            raise CandidateFailure(classify_transport_error(exc)) from None
        failure = from_http(response.status_code, response.body, response.headers)
        if failure is not None:
            raise CandidateFailure(failure)
        try:
            data = json.loads(response.body)
        except ValueError as exc:
            raise CandidateFailure(local("non_sse_invalid_json", status=response.status_code,
                                         phase="aggregate", message=type(exc).__name__)) from None
        self.executor.capture_chat_json(req, data)
        return data if isinstance(data, dict) else {}

    # -- observation -------------------------------------------------------------------
    @staticmethod
    def _perf_role(request: InboundRequest, override: str | None = None) -> str:
        if override:
            return override
        if request.automode_protocol or request.internal_classifier:
            return "classifier"
        cls = (request.request_class or "").strip().lower()
        if cls == "offload_handoff":
            return "transfer"
        if cls in _PERF_SERVING_ROLES:
            return cls
        return "main"

    def _emit_perf(self, state: _RunState, *, kind: str, status: str, candidate: CandidateSpec | None,
                   http_status: int | None, started: float, usage: Mapping[str, Any] | None = None,
                   first_content: float | None = None, headers_at: float | None = None,
                   first_text: float | None = None, last_content: float | None = None,
                   terminal_at: float | None = None, role: str | None = None,
                   mode: str | None = None, transport: str | None = None,
                   attempt_no: int | None = None, upstream_stream: bool | None = None) -> None:
        ended = time.monotonic()
        total_ms = (ended - started) * 1000
        if kind == "attempt":
            state.last_upstream_latency_ms = round(max(0.0, total_ms), 3)
        if kind == "request" and state.request.delivery is not None:
            state.request.delivery.emitted = True
        if self.telemetry is None or not self.settings.perf_enabled:
            return
        tokens = structured_usage(usage) if usage is not None else None
        output = tokens["completion"] if tokens is not None else None
        window = ended - first_content if first_content is not None else 0
        try:
            self.telemetry.enqueue(PerfEvent(
                event_id=uuid.uuid4().hex, request_id=state.request_id, kind=kind,
                route=state.effective_route or state.request.routing_model,
                role=self._perf_role(state.request, role), status=status,
                candidate=candidate.id if candidate else None, model=candidate.model if candidate else None,
                channel=candidate.channel if candidate else None, http_status=http_status,
                headers_ms=(headers_at - started) * 1000 if headers_at is not None else None,
                first_content_ms=(first_content - started) * 1000 if first_content is not None else None,
                first_text_ms=(first_text - started) * 1000 if first_text is not None else None,
                last_content_ms=(last_content - started) * 1000 if last_content is not None else None,
                terminal_ms=(terminal_at - started) * 1000 if terminal_at is not None else None,
                total_ms=total_ms, output_tokens=output,
                proxy_observed_tps=output / window if output and window > 0 else None, recorded_at=time.time(),
                path=state.request.path, effort=(state.log.get("metadata_effort") or {}).get("upstream_effort"),
                mode=mode, transport=transport,
                attempt_no=attempt_no if kind == "attempt" else None,
                client_stream=state.request.stream,
                upstream_stream=upstream_stream if upstream_stream is not None else True,
                attempts=state.slots_used or None, failures=len(state.errors) or None,
            ))
        except Exception as exc:
            _LOGGER.warning("Perf event dropped: %s", type(exc).__name__)

    def _log_record(self, state: _RunState) -> dict[str, Any]:
        request = state.request
        if not state.log:
            state.log = {
                "id": uuid.uuid4().hex, "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(), "provider": "cpa",
                "model": request.routing_model if request.log_metadata.get("subagent_requested") else request.client_model,
                "number_of_retries": 0, "attempt_trail": [], "metadata": dict(request.log_metadata),
            }
            if request.automode_protocol:
                state.log["metadata"].update({"automode_protocol": request.automode_protocol,
                                              "classifier_route": request.routing_model})
        return state.log

    def _dispatch_log(self, state: _RunState, record: dict[str, Any]) -> None:
        record["latency_ms"] = (time.monotonic() - state.started) * 1000
        if state.last_upstream_latency_ms is not None and "upstream_latency_ms" not in record:
            record["upstream_latency_ms"] = state.last_upstream_latency_ms
        if self.log_sink is None:
            return
        try:
            self.log_sink.submit(record)
        except Exception as exc:
            _LOGGER.warning("Gateway log record dropped: %s", type(exc).__name__)

    def _log_error(self, state: _RunState, outcome: RouteOutcome, classification: str) -> None:
        record = self._log_record(state)
        record.update(status="error", error_details=str(outcome.body), stream=state.request.stream,
                      _log_request=state.request.client_payload or state.request.payload,
                      _log_response=outcome.body, _log_path=state.request.path)
        record["metadata"]["route_failure_classification"] = classification
        self._dispatch_log(state, record)

    def _record_primary_hit(self, session: str, candidate: CandidateSpec) -> None:
        now = time.monotonic()
        species = species_of(candidate.upstream or candidate.model) or candidate.model
        self._last_primary_hit[session] = (now, species, candidate.channel)
        if len(self._last_primary_hit) > 512:
            cutoff = now - 300.0
            expired = [key for key, (ts, _, _) in self._last_primary_hit.items() if ts < cutoff]
            for key in expired:
                self._last_primary_hit.pop(key, None)
            while len(self._last_primary_hit) > 512:
                oldest = min(self._last_primary_hit, key=lambda key: self._last_primary_hit[key][0])
                self._last_primary_hit.pop(oldest, None)

    def last_primary_served(self, session: str, *, ttl_s: float = 300.0) -> tuple[float, str, str] | None:
        """Return ``(monotonic_ts, upstream_species, channel)`` for a recently served main-class session."""
        if not session:
            return None
        hit = self._last_primary_hit.get(session)
        if hit is None or time.monotonic() - hit[0] > ttl_s:
            return None
        return hit

    def _ledger_success(self, state: _RunState, usage: Mapping[str, Any], candidate: CandidateSpec,
                        session: str | None) -> None:
        request = state.request
        if session and request.request_class == "main":
            self._record_primary_hit(session, candidate)
        if self.ledger is None or not session:
            return
        if request.request_class == "compaction":
            self.ledger.forget(session)
            return
        tokens = structured_usage(usage)
        total = tokens["prompt"] + tokens["cache_read"] + tokens["cache_creation"]
        if request.request_class == "main":
            self.ledger.record(session, total, request.body_bytes, candidate.id)
        elif request.request_class == "offload_handoff" and request.raw_request_class == "main":
            self.ledger.observe(session, total, request.original_bytes or request.body_bytes)

    def _remember(self, message: Mapping[str, Any], candidate: CandidateSpec) -> None:
        try:
            self.markers.remember(message)
            self.thinking.remember(message, channel=candidate.channel, native_claude=candidate.native_claude)
        except Exception as exc:
            _LOGGER.warning("Provenance record failed: %s", type(exc).__name__)

    def _success_record(self, state: _RunState, candidate: CandidateSpec, message: Mapping[str, Any],
                        *, live: bool, effort_meta: Mapping[str, Any] | None) -> dict[str, Any]:
        usage_block = message.get("usage")
        usage = structured_usage(usage_block)
        if isinstance(usage_block, Mapping) and usage["prompt"] == 0 and usage["cache_read"] == 0:
            source = "upstream_reported_zero"
        elif usage_block is None:
            source = "upstream_missing"
        else:
            source = "upstream"
        upstream_id = candidate.upstream or candidate.model
        record = self._log_record(state)
        record.update(
            upstream_model=candidate.id, upstream_model_id=upstream_id, _log_upstream=upstream_id,
            status="success",
            stream=state.request.stream, prompt_tokens=usage["prompt"], completion_tokens=usage["completion"],
            cache_read_tokens=usage["cache_read"], cache_creation_tokens=usage["cache_creation"],
            _log_request=state.request.client_payload or state.request.payload,
            _log_response=dict(message), _log_path=state.request.path,
        )
        record["metadata"].update({"input_tokens_source": source, "pricing_basis": "api_notional"})
        if live:
            record["metadata"]["live_stream"] = True
        if effort_meta:
            record["metadata_effort"] = dict(effort_meta)
        return record

    # -- delivery ----------------------------------------------------------------------
    def _deliver(self, state: _RunState, message: dict[str, Any], candidate: CandidateSpec, *,
                 session: str | None, effort_meta: Mapping[str, Any] | None, refusal: bool = False,
                 search_takeover: bool = False, safeguard_updates: list[Any] | None = None,
                 mode: str = "aggregate", upstream_stream: bool = True,
                 timings: Mapping[str, Any] | None = None) -> RouteOutcome:
        request = state.request
        if not refusal:
            self._settle_deferred(state, candidate.id)
            self.health.mark_success(candidate.id)
        self._remember(message, candidate)
        message = {**message, "model": request.client_model or message.get("model")}
        route_meta: dict[str, Any] = {"requested_model": request.client_model, "selected_model": candidate.id}
        if search_takeover:
            route_meta["search_takeover"] = True
        message["_route"] = route_meta
        if message.get("stop_reason") != "refusal":
            self._ledger_success(state, message.get("usage") or {}, candidate, session)
        record = self._success_record(state, candidate, message, live=False, effort_meta=effort_meta)
        if refusal:
            record["metadata"]["claude_reasoning_refusal"] = True
        t = timings or {}
        if self.settings.fabricated_turn_guard:
            message, cut = strip_fabricated_turn(message)
            if cut:
                if safeguard_updates is not None:
                    outcome = fatal_outcome(local("review_stream_cut", phase="aggregate", status=502,
                                                  message="Upstream stream was cut before review completed"),
                                            502, stream=request.stream, path=request.path)
                    self._log_error(state, outcome, "review_stream_cut")
                    self._emit_perf(state, kind="request", status="error", candidate=candidate,
                                    http_status=outcome.status, started=state.started,
                                    headers_at=t.get("headers_at"), first_content=t.get("first_content_at"),
                                    first_text=t.get("first_text_at"), last_content=t.get("last_content_at"),
                                    terminal_at=t.get("terminal_at"), mode=mode,
                                    transport=self._transport_label(candidate), upstream_stream=upstream_stream)
                    return outcome
                record["metadata"]["fabricated_turn_cut"] = cut
        self._dispatch_log(state, record)
        self._emit_perf(state, kind="request", status="success", candidate=candidate, http_status=200,
                        started=state.started, usage=message.get("usage"),
                        headers_at=t.get("headers_at"), first_content=t.get("first_content_at"),
                        first_text=t.get("first_text_at"), last_content=t.get("last_content_at"),
                        terminal_at=t.get("terminal_at"), mode=mode,
                        transport=self._transport_label(candidate), upstream_stream=upstream_stream)
        if request.stream and request.path == "/v1/messages":
            return RouteOutcome(status=200, body=message,
                                sse=anthropic_sse(message, safeguard_updates=safeguard_updates))
        if safeguard_updates:
            if len(safeguard_updates) == 1 and "safeguard_results" not in message:
                message = {**message, "safeguard_results": safeguard_updates[0]}
            else:
                message = {k: v for k, v in message.items() if k != "safeguard_results"}
        return RouteOutcome(status=200, body=message)

    # -- live relay --------------------------------------------------------------------
    @staticmethod
    def _parse_frame_event(frame: bytes) -> AnthropicEvent | None:
        text = frame.decode("utf-8", errors="replace")
        event_name = ""
        data_lines: list[str] = []
        for line in text.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        raw = "\n".join(data_lines).strip()
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        return AnthropicEvent(event_name or str(obj.get("type") or ""), obj, frame)

    @staticmethod
    def _is_terminal_sse_frame(frame: bytes) -> bool:
        if b"message_delta" not in frame and b"message_stop" not in frame:
            return False
        parsed = RouteRunner._parse_frame_event(frame)
        if parsed is None:
            return False
        kind = str(parsed.data.get("type") or parsed.name or "")
        return kind in ("message_delta", "message_stop")

    @staticmethod
    def _inject_safeguard_into_terminal_frames(frames: list[bytes], safeguard_results: Any) -> list[bytes]:
        out = list(frames)
        last_delta_idx: int | None = None
        first_stop_idx: int | None = None
        for idx, frame in enumerate(out):
            parsed = RouteRunner._parse_frame_event(frame)
            if parsed is None:
                continue
            kind = str(parsed.data.get("type") or parsed.name or "")
            if kind == "message_delta":
                last_delta_idx = idx
            elif kind == "message_stop" and first_stop_idx is None:
                first_stop_idx = idx
        if last_delta_idx is not None:
            parsed = RouteRunner._parse_frame_event(out[last_delta_idx])
            if parsed is not None:
                data = dict(parsed.data)
                delta = dict(data.get("delta")) if isinstance(data.get("delta"), Mapping) else {}
                delta["safeguard_results"] = safeguard_results
                data["delta"] = delta
                encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                out[last_delta_idx] = f"event: message_delta\ndata: {encoded}\n\n".encode("utf-8")
                return out
        extra = json.dumps(
            {"type": "message_delta", "delta": {"safeguard_results": safeguard_results}},
            ensure_ascii=False, separators=(",", ":"),
        )
        frame = f"event: message_delta\ndata: {extra}\n\n".encode("utf-8")
        if first_stop_idx is not None:
            out.insert(first_stop_idx, frame)
        else:
            out.append(frame)
        return out

    def _live_outcome(self, state: _RunState, stream: CandidateStream, peek: _Peek, candidate: CandidateSpec, *,
                      session: str | None, effort_meta: Mapping[str, Any], single_turn: bool,
                      release: Callable[[], None], binding: Any = None,
                      subscription_review: bool = False, needs_safeguard: bool = False,
                      attempt_started: float | None = None, attempt_no: int | None = None) -> RouteOutcome:
        runner = self
        request = state.request
        synth_fn = (getattr(runner.plugins, "synthesize_safeguard_results", None)
                    if needs_safeguard and runner.plugins is not None else None)
        hold_terminal = callable(synth_fn)
        if self.plugins is not None:
            try:
                tool_filter = self.plugins.create_stream_tool_filter(
                    candidate, max_pending_bytes=_MAX_PENDING_FILTER_BYTES, binding=binding)
            except TypeError:
                tool_filter = self.plugins.create_stream_tool_filter(
                    candidate, max_pending_bytes=_MAX_PENDING_FILTER_BYTES)
        else:
            tool_filter = None
        event_filter = LiveEventFilter(
            guard=self.settings.fabricated_turn_guard,
            single_turn_no_thinking=single_turn,
            buffer_post_text_thinking=(tool_filter is None),
            subscription_review=subscription_review,
        )
        aggregator = MessageAggregator(model=candidate.model)
        started_leg = attempt_started if attempt_started is not None else state.started
        timings: dict[str, Any] = {
            "headers_at": stream.headers_at,
            "first_content_at": None,
            "first_text_at": None,
            "last_content_at": None,
            "terminal_at": None,
        }
        self._settle_deferred(state, candidate.id)

        def emit_event(ev: AnthropicEvent) -> list[bytes]:
            runner._note_event_timing(ev, timings)
            aggregator.feed(ev)
            return list(event_filter.feed(ev.name, ev.data, ev.frame))

        def frames_for(event: AnthropicEvent) -> list[bytes]:
            if tool_filter is None:
                return emit_event(event)
            filtered, err = tool_filter.feed_with_status(event.frame)
            if err is not None:
                raise CandidateFailure(local("invalid_response_envelope", phase="stream", streamed_content=True))
            out: list[bytes] = []
            for frame in filtered:
                parsed = runner._parse_frame_event(frame)
                if parsed is not None:
                    out.extend(emit_event(parsed))
                elif not event_filter.finished:
                    out.append(frame)
            return out

        def flush_tool_filter_closures(*, commit: bool | None = None) -> list[bytes]:
            if tool_filter is None:
                return []
            try:
                tail, err = tool_filter.finish(commit=commit)
            except TypeError:
                tail, err = tool_filter.finish()
            if err is not None:
                return []
            out: list[bytes] = []
            for frame in tail:
                parsed = runner._parse_frame_event(frame)
                if parsed is not None:
                    if parsed.name != "error":
                        out.extend(emit_event(parsed))
                elif not event_filter.finished:
                    out.append(frame)
            return out

        async def relay() -> AsyncIterator[bytes]:
            failure: UpstreamFailure | None = None
            committed_tool_filter = False
            finished_tool_filter = False
            cancelled = False
            pending_terminal: list[bytes] = []

            def maybe_hold(frame: bytes) -> bytes | None:
                if hold_terminal and runner._is_terminal_sse_frame(frame):
                    pending_terminal.append(frame)
                    return None
                return frame

            try:
                for event in peek.prefix:
                    for frame in frames_for(event):
                        out_frame = maybe_hold(frame)
                        if out_frame is not None:
                            yield out_frame
                            if tool_filter is not None and not committed_tool_filter:
                                tool_filter.commit()
                                committed_tool_filter = True
                    if event_filter.finished:
                        break
                if peek.pending is not None and not event_filter.finished:
                    try:
                        event = await peek.pending
                    except StopAsyncIteration:
                        event = None
                    if event is not None:
                        for frame in frames_for(event):
                            out_frame = maybe_hold(frame)
                            if out_frame is not None:
                                yield out_frame
                                if tool_filter is not None and not committed_tool_filter:
                                    tool_filter.commit()
                                    committed_tool_filter = True
                if not peek.complete:
                    while not event_filter.finished:
                        try:
                            event = await stream.__anext__()
                        except StopAsyncIteration:
                            break
                        for frame in frames_for(event):
                            out_frame = maybe_hold(frame)
                            if out_frame is not None:
                                yield out_frame
                                if tool_filter is not None and not committed_tool_filter:
                                    tool_filter.commit()
                                    committed_tool_filter = True
                if not aggregator.terminal and not event_filter.finished:
                    failure = local("stream_closed_before_terminal_event", phase="stream", streamed_content=True)
                elif tool_filter is not None and not event_filter.finished:
                    finished_tool_filter = True
                    for frame in flush_tool_filter_closures(commit=True):
                        out_frame = maybe_hold(frame)
                        if out_frame is not None:
                            yield out_frame
            except asyncio.CancelledError:
                cancelled = True
                finalize = getattr(runner.plugins, "finalize_stream_filter", None)
                if callable(finalize) and tool_filter is not None:
                    finalize(tool_filter, commit=False, reason="client_cancelled")
                runner._finish_live_cancelled(state, candidate, started_leg=started_leg, attempt_no=attempt_no,
                                              timings=timings, upstream_stream=stream.upstream_stream)
                raise
            except CandidateFailure as exc:
                failure = exc.failure.at("stream", streamed_content=True)
            finally:
                if peek.pending is not None and not peek.pending.done():
                    await _settle(peek.pending)
                try:
                    await stream.aclose()
                finally:
                    release()
            if cancelled:
                return
            finalize = getattr(runner.plugins, "finalize_stream_filter", None)
            if event_filter.cut is not None:
                if subscription_review or (hold_terminal and event_filter._seen_tool):
                    if callable(finalize) and tool_filter is not None:
                        finalize(tool_filter, commit=False, reason="review_stream_cut")
                    reason = local("review_stream_cut", status=200, phase="stream", streamed_content=True,
                                   message="Upstream stream was cut before review completed")
                    runner._finish_live_failure(state, candidate, reason, started_leg=started_leg,
                                                attempt_no=attempt_no, timings=timings,
                                                upstream_stream=stream.upstream_stream)
                    for frame in error_sse(reason.public(), request.path):
                        yield frame
                    return
                if hold_terminal and pending_terminal:
                    empty_sg = [{"type": "dangerous_tool_use", "status": {"type": "available", "tool_uses": {}}}]
                    for frame in runner._inject_safeguard_into_terminal_frames(pending_terminal, empty_sg):
                        yield frame
                if callable(finalize) and tool_filter is not None:
                    finalize(tool_filter, commit=bool(event_filter._seen_tool), reason="fab_cut")
                message = aggregator.result()
                runner._finish_live_success(state, candidate, message, session=session, effort_meta=effort_meta,
                                            cut=event_filter.cut, started_leg=started_leg, attempt_no=attempt_no,
                                            timings=timings, upstream_stream=stream.upstream_stream)
                return
            if failure is not None:
                if tool_filter is not None and not finished_tool_filter:
                    finished_tool_filter = True
                    for frame in flush_tool_filter_closures(commit=False):
                        if not (hold_terminal and runner._is_terminal_sse_frame(frame)):
                            yield frame
                if callable(finalize) and tool_filter is not None:
                    finalize(tool_filter, commit=False, reason="stream_error")
                runner._finish_live_failure(state, candidate, failure, started_leg=started_leg,
                                            attempt_no=attempt_no, timings=timings,
                                            upstream_stream=stream.upstream_stream)
                for frame in error_sse(failure.public(), request.path):
                    yield frame
                return
            if callable(finalize) and tool_filter is not None:
                finalize(tool_filter, commit=True, reason="committed")
            message = aggregator.result()
            if hold_terminal:
                if aggregator.safeguard_updates:
                    for frame in pending_terminal:
                        yield frame
                else:
                    reason_tag = "synthesized_after_missing" if subscription_review else "synthesized_for"
                    synthesized = await synth_fn(
                        request_payload=request.payload, response_message=message,
                        headers=request.headers, candidate_channel=candidate.channel, reason_tag=reason_tag,
                    )
                    for frame in runner._inject_safeguard_into_terminal_frames(pending_terminal, synthesized):
                        yield frame
            runner._finish_live_success(state, candidate, message, session=session, effort_meta=effort_meta,
                                        cut=None, started_leg=started_leg, attempt_no=attempt_no,
                                        timings=timings, upstream_stream=stream.upstream_stream)

        async def abandon() -> None:
            finalize = getattr(runner.plugins, "finalize_stream_filter", None)
            if callable(finalize) and tool_filter is not None:
                finalize(tool_filter, commit=False, reason="client_cancelled")
            runner._finish_live_cancelled(state, candidate, started_leg=started_leg, attempt_no=attempt_no,
                                          timings=timings, upstream_stream=stream.upstream_stream)
            try:
                if peek.pending is not None and not peek.pending.done():
                    await _settle(peek.pending)
                await stream.aclose()
            finally:
                release()

        return RouteOutcome(status=200, stream=GuardedStream(relay(), abandon), headers={})

    def _finish_live_success(self, state: _RunState, candidate: CandidateSpec, message: dict[str, Any], *,
                             session: str | None, effort_meta: Mapping[str, Any], cut: dict[str, Any] | None,
                             started_leg: float | None = None, attempt_no: int | None = None,
                             timings: Mapping[str, Any] | None = None, upstream_stream: bool = True,
                             mode: str = "live") -> None:
        self.health.mark_success(candidate.id)
        self._remember(message, candidate)
        if message.get("stop_reason") != "refusal":
            self._ledger_success(state, message.get("usage") or {}, candidate, session)
        t = timings or {}
        leg_start = started_leg if started_leg is not None else state.started
        perf_status = "partial" if cut else "success"
        transport_lbl = self._transport_label(candidate)
        self._emit_perf(state, kind="attempt", status=perf_status, candidate=candidate, http_status=200,
                        started=leg_start, usage=message.get("usage"),
                        headers_at=t.get("headers_at"), first_content=t.get("first_content_at"),
                        first_text=t.get("first_text_at"), last_content=t.get("last_content_at"),
                        terminal_at=t.get("terminal_at"), mode=mode, transport=transport_lbl,
                        attempt_no=attempt_no or state.slots_used, upstream_stream=upstream_stream)
        record = self._success_record(state, candidate, message, live=True, effort_meta=effort_meta)
        if cut:
            record["metadata"]["fabricated_turn_cut"] = cut
        self._dispatch_log(state, record)
        self._emit_perf(state, kind="request", status=perf_status, candidate=candidate, http_status=200,
                        started=state.started, usage=message.get("usage"),
                        headers_at=t.get("headers_at"), first_content=t.get("first_content_at"),
                        first_text=t.get("first_text_at"), last_content=t.get("last_content_at"),
                        terminal_at=t.get("terminal_at"), mode=mode, transport=transport_lbl,
                        upstream_stream=upstream_stream)

    def _finish_live_failure(self, state: _RunState, candidate: CandidateSpec, failure: UpstreamFailure, *,
                             started_leg: float | None = None, attempt_no: int | None = None,
                             timings: Mapping[str, Any] | None = None, upstream_stream: bool = True,
                             mode: str = "live") -> None:
        if failure.cools_down:
            self._mark_failure(candidate, failure)
        t = timings or {}
        leg_start = started_leg if started_leg is not None else state.started
        transport_lbl = self._transport_label(candidate)
        self._emit_perf(state, kind="attempt", status="error", candidate=candidate, http_status=200,
                        started=leg_start, headers_at=t.get("headers_at"),
                        first_content=t.get("first_content_at"), first_text=t.get("first_text_at"),
                        last_content=t.get("last_content_at"), terminal_at=t.get("terminal_at"),
                        mode=mode, transport=transport_lbl, attempt_no=attempt_no or state.slots_used,
                        upstream_stream=upstream_stream)
        upstream_id = candidate.upstream or candidate.model
        record = self._log_record(state)
        record.update(status="error", error_details=str(failure), stream=True, upstream_model=candidate.id,
                      upstream_model_id=upstream_id, _log_upstream=upstream_id,
                      _log_request=state.request.client_payload or state.request.payload, _log_path=state.request.path)
        record["metadata"]["upstream_failure"] = failure.metadata()
        self._dispatch_log(state, record)
        self._emit_perf(state, kind="request", status="partial", candidate=candidate, http_status=200,
                        started=state.started, headers_at=t.get("headers_at"),
                        first_content=t.get("first_content_at"), first_text=t.get("first_text_at"),
                        last_content=t.get("last_content_at"), terminal_at=t.get("terminal_at"),
                        mode=mode, transport=transport_lbl, upstream_stream=upstream_stream)

    def _finish_live_cancelled(self, state: _RunState, candidate: CandidateSpec, *,
                               started_leg: float | None = None, attempt_no: int | None = None,
                               timings: Mapping[str, Any] | None = None, upstream_stream: bool = True,
                               mode: str = "live") -> None:
        t = timings or {}
        leg_start = started_leg if started_leg is not None else state.started
        transport_lbl = self._transport_label(candidate)
        self._emit_perf(state, kind="attempt", status="cancelled", candidate=candidate, http_status=200,
                        started=leg_start, headers_at=t.get("headers_at"),
                        first_content=t.get("first_content_at"), first_text=t.get("first_text_at"),
                        last_content=t.get("last_content_at"), terminal_at=t.get("terminal_at"),
                        mode=mode, transport=transport_lbl, attempt_no=attempt_no or state.slots_used,
                        upstream_stream=upstream_stream)
        upstream_id = candidate.upstream or candidate.model
        record = self._log_record(state)
        record.update(status="cancelled", error_details="client_cancelled_live_stream", stream=True,
                      upstream_model=candidate.id, upstream_model_id=upstream_id, _log_upstream=upstream_id,
                      _log_request=state.request.client_payload or state.request.payload, _log_path=state.request.path)
        self._dispatch_log(state, record)
        self._emit_perf(state, kind="request", status="cancelled", candidate=candidate, http_status=200,
                        started=state.started, headers_at=t.get("headers_at"),
                        first_content=t.get("first_content_at"), first_text=t.get("first_text_at"),
                        last_content=t.get("last_content_at"), terminal_at=t.get("terminal_at"),
                        mode=mode, transport=transport_lbl, upstream_stream=upstream_stream)

    def _finish_attempt_cancelled(self, state: _RunState, candidate: CandidateSpec, *,
                                  shaped: Mapping[str, Any] | None = None,
                                  started_leg: float | None = None, attempt_no: int | None = None,
                                  mode: str = "aggregate", transport: str | None = None,
                                  upstream_stream: bool = True) -> None:
        leg_start = started_leg if started_leg is not None else state.started
        transport_lbl = transport if transport is not None else self._transport_label(candidate)
        self._emit_perf(state, kind="attempt", status="cancelled", candidate=candidate, http_status=499,
                        started=leg_start, mode=mode, transport=transport_lbl,
                        attempt_no=attempt_no or state.slots_used, upstream_stream=upstream_stream)
        self._emit_perf(state, kind="request", status="cancelled", candidate=candidate, http_status=499,
                        started=state.started, mode=mode, transport=transport_lbl,
                        upstream_stream=upstream_stream)
        upstream_id = candidate.upstream or candidate.model
        record = self._log_record(state)
        record.update(
            status="cancelled", error_details="request_cancelled_in_flight", stream=state.request.stream,
            upstream_model=candidate.id, upstream_model_id=upstream_id, _log_upstream=upstream_id,
            _log_request=state.request.client_payload or state.request.payload, _log_path=state.request.path,
            cost=None,
        )
        record["metadata"].update({
            "cancelled_in_flight": True,
            "estimated_input_tokens": estimate_tokens(shaped) if shaped is not None else None,
            "elapsed_ms": round(max(0.0, (time.monotonic() - leg_start) * 1000.0), 1),
        })
        self._dispatch_log(state, record)

    # -- the loop ----------------------------------------------------------------------
    def _species_key_for(self, table: RouteTable, candidate: str) -> str | None:
        resolved = table.resolve(candidate)
        if resolved is not None and resolved.upstream:
            sp = safe_name(species_of(resolved.upstream))
            if sp and sp != candidate:
                return sp
        return None

    def _is_cooling_key(self, table: RouteTable, candidate: str) -> bool:
        channel = self._channel_for(table, candidate)
        if self.health.is_cooling(candidate, channel):
            return True
        sp_key = self._species_key_for(table, candidate)
        return bool(sp_key) and self.health.is_cooling(sp_key, channel)

    def _note_automode(self, protocol: str | None, event: str, candidate: str | None = None) -> None:
        if not protocol or self.plugins is None:
            return
        counters = getattr(self.plugins, "counters", None)
        note = getattr(counters, "note", None)
        if callable(note):
            note(protocol, event, candidate)

    async def run(self, request: InboundRequest) -> RouteOutcome:
        """Route one request and return what to send to the client."""
        if request.client_dialect != "anthropic":
            return await self._run_generic(request)
        table = self.config_loader.table()
        state = _RunState(request=request, table=table, started=time.monotonic())
        payload = request.payload
        client_headers = copy_client_headers(request.headers)
        routing_model = request.routing_model
        log = self._log_record(state)
        search_kind = web_search_tool_kind(payload)
        if search_kind is not None and not request.automode_protocol:
            search_route = table.search_route()
            if not search_route:
                return RouteOutcome(status=502, body={"type": "error", "error": {
                    "type": "configuration_error",
                    "message": "routes.yaml `search.route` is missing or names no route; "
                               "web_search subdialogs have nowhere to go."}}, kind="fatal")
            routing_model = search_route
            state.effective_route = search_route
            log["search_route"] = search_route
            if request.delivery is not None:
                request.delivery.route = search_route
        elif search_kind is not None:
            search_kind = None
        pairs = table.ordered(routing_model, lambda c: self._is_cooling_key(table, c))
        session = session_key(request.headers, payload)
        self.request_classes[request.request_class] = self.request_classes.get(request.request_class, 0) + 1
        client_tier = client_effort_from_body(payload)
        compaction_cfg = effective_compaction(self.compaction_config(), request.client_model)
        recovery_cfg = self.compaction_config().get("recovery") or {}
        state.recovering = request.request_class == "compaction" and bool(recovery_cfg.get("enabled", True))
        if state.recovering:
            state.recovery = CompactionRecovery(max_calls=int(recovery_cfg.get("max_calls", 8)), split_on_rate=True)

        specs: list[tuple[str, str, bool]] = [(route, cand, False) for route, cand in pairs]
        state.primary_candidate_count = len(specs)
        if len(specs) == 1 and specs[0][0] == specs[0][1] and table.candidate_spec(specs[0][0], specs[0][1]) is None:
            failure = UpstreamFailure(http_status=400, error_type="invalid_request_error",
                                      message=f"Model '{request.client_model}' not found in config models mapping",
                                      phase="headers")
            outcome = fatal_outcome(failure, 400, stream=request.stream, path=request.path)
            self._log_error(state, outcome, "fatal")
            return outcome

        if self.client_gate is not None and request.path == "/v1/messages":
            channels = [self._channel_for(table, cand) for _, cand, _ in specs[:self.settings.max_attempts]]
            refusal = self.client_gate.refusal(header_value(request.headers, "user-agent"), channels)
            if refusal:
                outcome = fatal_outcome(refusal, 400, stream=request.stream, path=request.path)
                self._log_error(state, outcome, "fatal")
                return outcome

        if (self.ledger is not None and session and request.request_class == "main"
                and compaction_cfg["proactive"] and not request.automode_protocol):
            last = self.ledger.decide(session, request.body_bytes, compaction_cfg["trigger_tokens"])
            if last is not None:
                return self._too_long_outcome(state, last, compaction_cfg["trigger_tokens"])

        if request.request_class == "compaction" and self.ledger is not None and session:
            carrier = self.ledger.carrier(session)
            ids = [c for _, c, _ in specs]
            if carrier in ids[1:]:
                index = ids.index(carrier)
                specs = [specs[index]] + specs[:index] + specs[index + 1:]

        cand_by_upstream: dict[str, CandidateSpec] = {}

        def effective_budget(up: str) -> int | None:
            return self._effective_budget_for(request, up, candidate=cand_by_upstream.get(up))

        probe = ContextProbe(payload, request.body_bytes, countable=request.path == "/v1/messages",
                             budget_for=effective_budget, count=self.count_tokens)
        review = has_server_review(payload, request.headers)
        original_has_image = request_has_image(payload)
        tool_choice = payload.get("tool_choice")
        forced_tool = isinstance(tool_choice, Mapping) and tool_choice.get("type") in ("tool", "any")
        state.agy_rejected = self._agy_blocked_now(session)
        cache = table.cache
        single_turn = is_single_turn_no_thinking(payload)
        automode_deadline = (
            request.automode_deadline if request.automode_deadline is not None
            else (time.monotonic() + self.settings.automode_timeout_s if request.automode_protocol else None)
        )

        index = 0
        while index < len(specs) or await self._await_capacity(state, specs, automode_deadline=automode_deadline):
            route_name, cand_key, is_retry = specs[index]
            current_index = index
            index += 1
            if state.slots_used >= self.settings.max_attempts:
                break
            candidate = table.candidate_spec(route_name, cand_key)
            if candidate is None:
                state.other_failure = True
                state.errors.append({"model": cand_key, "skipped": "unresolvable_candidate"})
                continue
            cand_upstream = candidate.upstream or candidate.model
            cand_by_upstream[cand_upstream] = candidate
            retry_no = state.retry_counts.get(candidate.id, 0) if is_retry else 0
            if forced_tool and search_kind is None and candidate.provider == "gemini" and not candidate.native_claude:
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": "tool_choice_unsupported"})
                continue
            if state.agy_rejected and candidate.channel == "antigravity":
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": "agy_content_rejected"})
                continue
            if state.refusal is not None and candidate.native_claude:
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": "claude_reasoning_refusal"})
                continue
            sp_key = safe_name(candidate.species) if candidate.upstream else None
            skip = self.health.skip_reason(candidate.id, channel=candidate.channel, species_key=sp_key)
            if skip:
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": skip})
                continue
            busy = self.source_gate.busy(candidate.channel)
            if busy:
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": busy})
                self._note_capacity_skip(state, route_name, cand_key)
                continue
            if request.offload_retrim is not None:
                cand_budget = self._effective_budget_for(request, cand_upstream, candidate=candidate)
                try:
                    retrimmed, retrim_err, retrim_counted = await request.offload_retrim(
                        cand_budget, payload, cand_upstream)
                except TypeError:
                    retrimmed, retrim_err, retrim_counted = await request.offload_retrim(cand_budget, payload)
                if retrim_err:
                    state.errors.append({"model": candidate.id, "skipped": retrim_err, "too_long": True})
                    continue
                if retrimmed is not None and retrimmed is not payload:
                    payload = retrimmed
                    probe = ContextProbe(
                        payload, len(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
                        countable=request.path == "/v1/messages", budget_for=effective_budget,
                        count=self.count_tokens)
                    state.flushed_probe_stats.clear()
                    state.image_body, state.image_error = None, None
                if retrim_counted:
                    probe.verdicts[candidate.id] = ("fits", {"budget": cand_budget})
            ctx_skip = await self._context_skip(state, probe, candidate)
            if ctx_skip:
                state.errors.append({"model": candidate.id, "skipped": ctx_skip, "too_long": True})
                continue
            state.slots_used += 1
            if retry_no:
                if request.automode_protocol:
                    left = (automode_deadline or 0.0) - time.monotonic()
                    if left <= 0:
                        break
                    await asyncio.sleep(min(0.1, left * 0.1))
                    log["number_of_retries"] += 1
                    self._note_automode(request.automode_protocol, "retry", candidate.id)
                else:
                    told_wait = state.retry_not_before.pop(candidate.id, 0.0) - time.time()
                    await asyncio.sleep(max(self.settings.retry_backoff_s * retry_no, told_wait))
                    log["number_of_retries"] += 1

            candidate_body: dict[str, Any] = payload
            candidate_headers = client_headers
            needs_safeguard = review and not request.internal_classifier and not request.automode_protocol
            synth_fn = (getattr(self.plugins, "synthesize_safeguard_results", None)
                        if needs_safeguard and self.plugins is not None else None)
            subscription_review = review and candidate.native_claude
            attempt_subscription_review = subscription_review
            if request.subscription_review_route and candidate.channel != "claude":
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": "subscription_review_route_changed"})
                continue
            if review and self.plugins is not None:
                counters = getattr(self.plugins, "counters", None)
                note_review = getattr(counters, "note_provider_review", None)
                if callable(note_review):
                    if subscription_review and not request.internal_classifier:
                        note_review(f"claude_server_review:{candidate.channel or 'claude'}")
                    elif not candidate.native_claude or request.internal_classifier:
                        note_review(f"stripped_for:{candidate.channel or 'unknown'}")
            if not candidate.native_claude or request.internal_classifier:
                candidate_body, candidate_headers, _ = strip_server_review(candidate_body, dict(candidate_headers))
            if original_has_image and not candidate.supports_image and not subscription_review:
                if state.image_body is None and state.image_error is None:
                    state.image_body, state.image_error = await self._images_to_text(state, payload)
                if state.image_body is None:
                    state.other_failure = True
                    reason = coerce(state.image_error or local("vision_preprocess_failed", phase="preprocess"))
                    if reason.category in ("permission", "refusal"):
                        outcome = fatal_outcome(reason, reason.http_status, stream=request.stream, path=request.path)
                        self._log_error(state, outcome, reason.category)
                        return outcome
                    state.errors.append({"model": candidate.id,
                                         "skipped": f"image_to_text_unavailable: {failure_log(reason)}"})
                    continue
                candidate_body = state.image_body
                if not candidate.native_claude:
                    candidate_body = {k: v for k, v in candidate_body.items() if k != "safeguards"}

            takeover = search_kind is not None and not candidate_runs_server_search(candidate, search_kind)
            native_search = search_kind is not None and not takeover and self._is_agy(candidate)
            attempt_started = time.monotonic()
            attempt_no = state.slots_used
            effort_meta: dict[str, Any] = {}
            refused = self.source_gate.admit(candidate.channel)
            if refused:
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": refused})
                self._note_capacity_skip(state, route_name, cand_key)
                continue
            handed_off = False
            try:
                role_route = table.aliases.get(route_name, route_name) if route_name not in table.route_order else route_name
                shaped, harness_binding = self._shape(candidate, dict(candidate_body), role_route, request,
                                                      review=subscription_review, search_kind=search_kind,
                                                      native_search=native_search, takeover=takeover)
                effort_target = candidate.model_copy(update={"provider": "anthropic", "wire_dialect": "passthrough"}) \
                    if native_search else candidate
                shaped, model, effort_meta = self._apply_effort(effort_target, shaped, client_tier, route_name)
                log["metadata_effort"] = effort_meta
                call_candidate = effort_target.model_copy(update={"model": model, "effort": None})
                if takeover:
                    try:
                        message = await self._search_call(candidate, shaped, model=model, kind=search_kind or "web_search",
                                                          request=request, cache=cache, route_name=route_name)
                    except asyncio.CancelledError:
                        self._finish_attempt_cancelled(
                            state, call_candidate, shaped=shaped, started_leg=attempt_started,
                            attempt_no=attempt_no, mode="search_takeover", transport="native",
                            upstream_stream=False,
                        )
                        raise
                    except CandidateFailure as exc:
                        if exc.failure.local_code in _LOCAL_CANDIDATE_SKIPS:
                            self._note_local_skip(state, candidate, exc.failure)
                            continue
                        self._emit_perf(state, kind="attempt", status="error", candidate=candidate,
                                        http_status=exc.failure.http_status or None, started=attempt_started,
                                        mode="search_takeover", transport="native", attempt_no=attempt_no,
                                        upstream_stream=False)
                        outcome = self._handle_failure(state, candidate, exc.failure, session, compaction_cfg,
                                                       index, specs, automode_deadline=automode_deadline)
                        if outcome is not None:
                            return outcome
                        continue
                    self._emit_perf(state, kind="attempt", status="success", candidate=candidate, http_status=200,
                                    started=attempt_started, usage=message.get("usage"), mode="search_takeover",
                                    transport="native", attempt_no=attempt_no, upstream_stream=False)
                    takeover_sg = ([[{"type": "dangerous_tool_use",
                                      "status": {"type": "available", "tool_uses": {}}}]]
                                   if needs_safeguard and callable(synth_fn) else None)
                    return self._deliver(state, message, candidate, session=session, effort_meta=effort_meta,
                                         search_takeover=True, safeguard_updates=takeover_sg,
                                         mode="search_takeover", upstream_stream=False)
                shaped, headers = self._upstream_headers(call_candidate, request, shaped, candidate_headers, cache,
                                                         native_search=native_search)
                content_deadline = self.source_gate.content_deadline(candidate.channel)
                live = (self.settings.live_streaming and request.stream and request.path == "/v1/messages"
                        and not request.automode_protocol and not (state.recovering and not subscription_review))
                force_stream = not (subscription_review and not request.stream)
                agg_meta: dict[str, Any] = {}
                safeguard_updates: list[Any] | None = [] if subscription_review else None
                try:
                    if live:
                        stream = await self._open(call_candidate, shaped, headers, route_name=route_name,
                                                  binding=harness_binding, original=None if native_search else candidate_body,
                                                  content_deadline=content_deadline, force_stream=True)
                        try:
                            peek = await peek_until_commit(
                                stream, peek_seconds=self.settings.live_peek_seconds,
                                peek_bytes=self.settings.live_peek_bytes, content_deadline=content_deadline,
                                detect_refusal=candidate.native_claude and not subscription_review,
                                require_text=single_turn,
                            )
                        except asyncio.CancelledError:
                            try:
                                await stream.aclose()
                            except Exception:
                                pass
                            raise
                        if peek.failure is not None:
                            await stream.aclose()
                            if peek.failure.local_code == REASONING_REFUSAL_CODE:
                                aggregator = MessageAggregator(model=call_candidate.model)
                                for event in peek.prefix:
                                    aggregator.feed(event)
                                self._hold_refusal(state, candidate, aggregator.result(), peek.failure)
                                continue
                            raise CandidateFailure(peek.failure)
                        handed_off = True
                        return self._live_outcome(state, stream, peek, call_candidate, session=session,
                                                  effort_meta=effort_meta, single_turn=single_turn,
                                                  release=lambda c=candidate.channel: self.source_gate.release(c),
                                                  binding=harness_binding, subscription_review=subscription_review,
                                                  needs_safeguard=needs_safeguard,
                                                  attempt_started=attempt_started, attempt_no=attempt_no)
                    if state.recovering and not subscription_review:
                        message = await self._compaction_call(state, probe, call_candidate, shaped, headers,
                                                              route_name, content_deadline, recovery_cfg,
                                                              binding=harness_binding, original=candidate_body)
                    elif request.automode_protocol and automode_deadline is not None:
                        remaining = max(0.01, automode_deadline - time.monotonic())
                        pending_candidates = (
                            specs[current_index:state.primary_candidate_count]
                            if current_index < state.primary_candidate_count
                            else specs[current_index:]
                        )
                        eligible = sum(
                            not self.health.skip_reason(
                                c_key, channel=self._channel_for(table, c_key),
                                species_key=self._species_key_for(table, c_key))
                            for _, c_key, _ in pending_candidates
                        )
                        share = remaining / max(1, min(
                            eligible, self.settings.automode_share_divisor_cap,
                            self.settings.max_attempts - state.slots_used + 1,
                        ))
                        try:
                            message, agg_meta = await asyncio.wait_for(
                                self._aggregate_call_meta(call_candidate, shaped, headers, route_name=route_name,
                                                          content_deadline=content_deadline, binding=harness_binding,
                                                          original=None if native_search else candidate_body,
                                                          force_stream=force_stream),
                                share,
                            )
                        except (TimeoutError, asyncio.TimeoutError):
                            self._note_automode(request.automode_protocol, "candidate_timeout", candidate.id)
                            raise CandidateFailure(local("classifier_candidate_timeout", phase="classify")) from None
                    else:
                        message, agg_meta = await self._aggregate_call_meta(
                            call_candidate, shaped, headers, route_name=route_name,
                            content_deadline=content_deadline, binding=harness_binding,
                            original=None if native_search else candidate_body,
                            force_stream=force_stream,
                        )
                        if safeguard_updates is not None:
                            safeguard_updates.extend(agg_meta.get("safeguard_updates") or [])
                except asyncio.CancelledError:
                    self._finish_attempt_cancelled(
                        state, call_candidate, shaped=shaped, started_leg=attempt_started,
                        attempt_no=attempt_no, mode="live" if live else "aggregate",
                        upstream_stream=force_stream,
                    )
                    raise
                except CandidateFailure as exc:
                    failure = exc.failure
                    if failure.local_code in _LOCAL_CANDIDATE_SKIPS:
                        self._note_local_skip(state, candidate, failure)
                        continue
                    if (subscription_review and not request.automode_protocol and callable(synth_fn)
                            and is_safeguard_rejection(failure)):
                        stripped_body, stripped_headers, stripped = strip_server_review(shaped, dict(headers))
                        if stripped:
                            counters = getattr(self.plugins, "counters", None)
                            note_review = getattr(counters, "note_provider_review", None)
                            if callable(note_review):
                                note_review(f"passthrough_rejected_retry:{candidate.channel or 'claude'}")
                            attempt_subscription_review = False
                            try:
                                if live:
                                    stream = await self._open(call_candidate, stripped_body, stripped_headers,
                                                              route_name=route_name, content_deadline=content_deadline,
                                                              force_stream=True)
                                    try:
                                        peek = await peek_until_commit(
                                            stream, peek_seconds=self.settings.live_peek_seconds,
                                            peek_bytes=self.settings.live_peek_bytes, content_deadline=content_deadline,
                                            detect_refusal=candidate.native_claude,
                                            require_text=single_turn,
                                        )
                                    except asyncio.CancelledError:
                                        try:
                                            await stream.aclose()
                                        except Exception:
                                            pass
                                        raise
                                    if peek.failure is not None:
                                        await stream.aclose()
                                        if peek.failure.local_code == REASONING_REFUSAL_CODE:
                                            aggregator = MessageAggregator(model=call_candidate.model)
                                            for event in peek.prefix:
                                                aggregator.feed(event)
                                            self._hold_refusal(state, candidate, aggregator.result(), peek.failure)
                                            continue
                                        raise CandidateFailure(peek.failure)
                                    handed_off = True
                                    return self._live_outcome(
                                        state, stream, peek, call_candidate, session=session,
                                        effort_meta=effort_meta, single_turn=single_turn,
                                        release=lambda c=candidate.channel: self.source_gate.release(c),
                                        binding=harness_binding, subscription_review=False,
                                        needs_safeguard=needs_safeguard,
                                        attempt_started=attempt_started, attempt_no=attempt_no,
                                    )
                                message, agg_meta = await self._aggregate_call_meta(
                                    call_candidate, stripped_body, stripped_headers, route_name=route_name,
                                    content_deadline=content_deadline, force_stream=force_stream)
                                safeguard_updates = []
                            except asyncio.CancelledError:
                                self._finish_attempt_cancelled(
                                    state, call_candidate, shaped=stripped_body, started_leg=attempt_started,
                                    attempt_no=attempt_no, mode="live" if live else "aggregate",
                                    upstream_stream=force_stream,
                                )
                                raise
                            except CandidateFailure as retry_exc:
                                failure = retry_exc.failure
                            else:
                                failure = None
                    if (failure is not None and candidate.native_claude and not request.automode_protocol
                            and failure.classifier_fallback
                            and not failure.streamed_content and has_mid_system_messages(shaped)):
                        lifted = lift_mid_system_messages(shaped)
                        try:
                            if live:
                                stream = await self._open(call_candidate, lifted, headers, route_name=route_name,
                                                          content_deadline=content_deadline, force_stream=True)
                                try:
                                    peek = await peek_until_commit(
                                        stream, peek_seconds=self.settings.live_peek_seconds,
                                        peek_bytes=self.settings.live_peek_bytes, content_deadline=content_deadline,
                                        detect_refusal=candidate.native_claude and not subscription_review,
                                        require_text=single_turn,
                                    )
                                except asyncio.CancelledError:
                                    try:
                                        await stream.aclose()
                                    except Exception:
                                        pass
                                    raise
                                if peek.failure is not None:
                                    await stream.aclose()
                                    if peek.failure.local_code == REASONING_REFUSAL_CODE:
                                        aggregator = MessageAggregator(model=call_candidate.model)
                                        for event in peek.prefix:
                                            aggregator.feed(event)
                                        self._hold_refusal(state, candidate, aggregator.result(), peek.failure)
                                        continue
                                    raise CandidateFailure(peek.failure)
                                handed_off = True
                                return self._live_outcome(state, stream, peek, call_candidate, session=session,
                                                          effort_meta=effort_meta, single_turn=single_turn,
                                                          release=lambda c=candidate.channel: self.source_gate.release(c),
                                                          binding=harness_binding,
                                                          subscription_review=subscription_review,
                                                          needs_safeguard=needs_safeguard,
                                                          attempt_started=attempt_started, attempt_no=attempt_no)
                            message, agg_meta = await self._aggregate_call_meta(
                                call_candidate, lifted, headers, route_name=route_name,
                                content_deadline=content_deadline, force_stream=force_stream)
                            if safeguard_updates is not None:
                                safeguard_updates.clear()
                                safeguard_updates.extend(agg_meta.get("safeguard_updates") or [])
                        except asyncio.CancelledError:
                            self._finish_attempt_cancelled(
                                state, call_candidate, shaped=lifted, started_leg=attempt_started,
                                attempt_no=attempt_no, mode="live" if live else "aggregate",
                                upstream_stream=force_stream,
                            )
                            raise
                        except CandidateFailure as retry_exc:
                            failure = retry_exc.failure
                        else:
                            failure = None
                    if failure is not None:
                        self._emit_perf(state, kind="attempt", status="error", candidate=candidate,
                                        http_status=failure.http_status or None, started=attempt_started,
                                        mode="live" if live else "aggregate",
                                        transport=self._transport_label(call_candidate),
                                        attempt_no=attempt_no, upstream_stream=force_stream)
                        outcome = self._handle_failure(state, candidate, failure, session, compaction_cfg,
                                                       index, specs, automode_deadline=automode_deadline)
                        if outcome is not None:
                            return outcome
                        continue
                if request.automode_protocol and self.plugins is not None:
                    verdict = self.plugins.validate_classifier_reply(message, request.automode_protocol, candidate.id)
                    if verdict not in ("valid", "refusal"):
                        state.other_failure = True
                        state.errors.append({"model": candidate.id, "error": f"classifier_{verdict}"})
                        continue
                if (candidate.native_claude and not request.automode_protocol and not subscription_review
                        and is_reasoning_refusal_message(message)):
                    self._hold_refusal(state, candidate, message, local(REASONING_REFUSAL_CODE, status=200,
                                                                         phase="aggregate"))
                    continue
                if self.plugins is not None:
                    try:
                        message = self.plugins.rewrite_json_response_tools(
                            message, dialect="anthropic", binding=harness_binding)
                    except TypeError:
                        message = self.plugins.rewrite_json_response_tools(message, dialect="anthropic")
                    if isinstance(message, Mapping) and message.get("type") == "error":
                        state.other_failure = True
                        state.errors.append({"model": candidate.id, "status": 200,
                                             "error": "response_tool_translation_failed"})
                        self._emit_perf(state, kind="attempt", status="error", candidate=candidate, http_status=200,
                                        started=attempt_started, mode="aggregate",
                                        transport=self._transport_label(call_candidate), attempt_no=attempt_no,
                                        upstream_stream=agg_meta.get("upstream_stream", force_stream))
                        continue
                bad = invalid_tool_uses(message, candidate_body)
                if bad:
                    state.other_failure = True
                    state.errors.append({"model": candidate.id, "status": 200,
                                         "error": "invalid tool_use input",
                                         "bad_tools": [{"name": b.get("name"), "input": b.get("input")} for b in bad]})
                    continue
                if single_turn:
                    message, has_text = sanitize_single_turn_no_thinking(message)
                    if not has_text:
                        reason = local("empty_text_response", status=200, phase="aggregate")
                        state.other_failure = True
                        self._mark_failure(candidate, reason)
                        state.errors.append({"model": candidate.id, "status": 200, "error": failure_details(reason)})
                        continue
                else:
                    message = strip_trailing_post_text_thinking(message)
                if needs_safeguard and callable(synth_fn):
                    has_upstream_sg = bool(safeguard_updates) or ("safeguard_results" in message)
                    if not has_upstream_sg:
                        reason_tag = "synthesized_after_missing" if attempt_subscription_review else "synthesized_for"
                        synthesized = await synth_fn(
                            request_payload=payload, response_message=message,
                            headers=request.headers, candidate_channel=candidate.channel, reason_tag=reason_tag,
                        )
                        safeguard_updates = [synthesized]
                up_stream = agg_meta.get("upstream_stream", force_stream)
                self._emit_perf(state, kind="attempt", status="success", candidate=candidate, http_status=200,
                                started=attempt_started, usage=message.get("usage"),
                                headers_at=agg_meta.get("headers_at"),
                                first_content=agg_meta.get("first_content_at"),
                                first_text=agg_meta.get("first_text_at"),
                                last_content=agg_meta.get("last_content_at"),
                                terminal_at=agg_meta.get("terminal_at"),
                                mode="aggregate", transport=self._transport_label(call_candidate),
                                attempt_no=attempt_no, upstream_stream=up_stream)
                return self._deliver(state, message, candidate, session=session, effort_meta=effort_meta,
                                     safeguard_updates=safeguard_updates, mode="aggregate",
                                     upstream_stream=up_stream, timings=agg_meta)
            finally:
                if not handed_off:
                    self.source_gate.release(candidate.channel)

        return self._final(state, compaction_cfg, session)

    # -- chat / responses clients -------------------------------------------------------
    @staticmethod
    def _client_passthrough(candidate: CandidateSpec, dialect: str) -> bool:
        if candidate.wire_dialect == "passthrough":
            return candidate.upstream is None
        if dialect == "openai":
            return candidate.wire_dialect == "openai_chat"
        if dialect == "responses":
            if candidate.wire_dialect == "openai_responses":
                return True
            return candidate.upstream is not None and candidate.provider in ("openai", "gemini")
        return False

    def _apply_agy_generic_framing(self, body: dict[str, Any], *, shaped: dict[str, Any],
                                   dialect: str, route_name: str) -> dict[str, Any]:
        """Preserve AGY identity, bell-summary observer clause, and bell tool-label rewrites on passthrough."""
        system = system_text(shaped.get("system"))
        if dialect == "openai":
            messages = body.get("messages")
            if isinstance(messages, list) and system:
                while messages and isinstance(messages[0], dict) and messages[0].get("role") in ("system", "developer"):
                    messages.pop(0)
                body["messages"] = [{"role": "system", "content": system}, *messages]
            body = self._compile_agy_messages(body)
        else:
            if system:
                body["instructions"] = system
            wire_input = body.get("input")
            if isinstance(wire_input, str):
                entry = self._compile_agy_messages({"messages": [{"role": "user", "content": wire_input}]})
                body["input"] = entry["messages"][0]["content"]
            elif isinstance(wire_input, list):
                body["input"] = self._compile_agy_messages({"messages": wire_input})["messages"]
        try:
            from mpgateway_harness import route_profiles as rp  # noqa: PLC0415
        except ImportError:
            return body
        if (route_name or "").strip().lower() == "im-model":
            if dialect == "openai" and rp._is_bell_summary_request(body):
                rp._rewrite_bell_tool_labels(body)
            elif dialect == "responses":
                wire_in = body.get("input")
                if isinstance(wire_in, str):
                    probe = {"messages": [{"role": "user", "content": wire_in}]}
                    if rp._is_bell_summary_request(probe):
                        rp._rewrite_bell_tool_labels(probe)
                        body["input"] = probe["messages"][0]["content"]
                elif isinstance(wire_in, list):
                    probe = {"messages": wire_in}
                    if rp._is_bell_summary_request(probe):
                        rp._rewrite_bell_tool_labels(probe)
        return body

    @staticmethod
    def _passthrough_is_terminal(dialect: str, event_name: str, raw: str, data: Any) -> bool:
        if dialect == "openai":
            return raw == "[DONE]"
        kind = event_name or (data.get("type") if isinstance(data, Mapping) else "") or ""
        return kind in ("response.completed", "response.failed", "response.incomplete")

    @staticmethod
    def _aggregate_passthrough_events(dialect: str, events: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
        if dialect == "responses":
            last: dict[str, Any] = {}
            for name, obj in events:
                kind = name or str(obj.get("type") or "")
                if kind in ("response.completed", "response.failed", "response.incomplete") and isinstance(
                        obj.get("response"), dict):
                    return dict(obj["response"])
                if isinstance(obj.get("response"), dict):
                    last = dict(obj["response"])
            return last
        role = "assistant"
        content_parts: list[str] = []
        finish_reason: str | None = None
        base_id: str | None = None
        model: str | None = None
        created: int | None = None
        usage: dict[str, Any] = {}
        for _, obj in events:
            base_id = base_id or (obj.get("id") if isinstance(obj.get("id"), str) else None)
            model = model or (obj.get("model") if isinstance(obj.get("model"), str) else None)
            created = created or (obj.get("created") if isinstance(obj.get("created"), int) else None)
            if isinstance(obj.get("usage"), Mapping):
                usage.update(obj["usage"])
            choices = obj.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
                ch0 = choices[0]
                delta = ch0.get("delta")
                if isinstance(delta, Mapping):
                    if isinstance(delta.get("role"), str):
                        role = delta["role"]
                    if isinstance(delta.get("content"), str):
                        content_parts.append(delta["content"])
                if isinstance(ch0.get("finish_reason"), str) and ch0["finish_reason"]:
                    finish_reason = ch0["finish_reason"]
        return {
            "id": base_id or f"chatcmpl_{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": created or int(time.time()),
            "model": model or "",
            "choices": [{"index": 0, "message": {"role": role, "content": "".join(content_parts)},
                         "finish_reason": finish_reason or "stop"}],
            "usage": usage,
        }

    async def _passthrough_call(self, state: _RunState, candidate: CandidateSpec, model: str, route_name: str,
                                *, shaped: dict[str, Any], effort_meta: Mapping[str, Any],
                                role_route: str = "", content_deadline: float | None = None,
                                attempt_started: float | None = None, attempt_no: int | None = None) -> RouteOutcome:
        request = state.request
        dialect = request.client_dialect
        body = copy.deepcopy(request.client_payload or {})
        if self._is_agy(candidate):
            body = self._apply_agy_generic_framing(body, shaped=shaped, dialect=dialect,
                                                   route_name=role_route or route_name)
        body["model"] = model
        headers: dict[str, str] = {}
        if candidate.channel == "opencode":
            raw_sid = raw_session_id(request.headers, body) or f"ucp_opencode_{uuid.uuid4().hex}"
            headers["x-opencode-session"] = hashlib.sha256(raw_sid.encode()).hexdigest()
        key = prompt_cache_key(request.headers, body, state.table.cache)
        if key and candidate.upstream is not None:
            body.setdefault("prompt_cache_key", key)
            headers.update({"X-Session-ID": key, "X-Client-Request-Id": key})
        req = ProviderRequest(url=request_url(candidate.base_url, dialect), headers=headers, body=body,
                              dialect=dialect, candidate_id=candidate.id)
        call_candidate = candidate.model_copy(update={"model": model, "effort": None})
        self.executor.inject_chat_signatures(req, call_candidate)
        started_leg = attempt_started if attempt_started is not None else state.started
        if not request.stream:
            timeout: float | None = None
            if content_deadline is not None:
                remaining = content_deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                                 message="queue_timeout waiting for headers"))
                timeout = remaining
            try:
                if timeout is not None:
                    data = await asyncio.wait_for(
                        self._send_json(call_candidate, req, route_name=route_name, timeout=timeout),
                        timeout=timeout,
                    )
                else:
                    data = await self._send_json(call_candidate, req, route_name=route_name)
            except (TimeoutError, asyncio.TimeoutError):
                raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                             message="queue_timeout waiting for headers")) from None
            except CandidateFailure as exc:
                if content_deadline is not None and exc.failure.local_code in ("idle_timeout", "connect_timeout", "pool_timeout"):
                    raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                                 message="queue_timeout waiting for headers")) from None
                raise
            return RouteOutcome(status=200, body=data, kind="passthrough")
        self._audit_agy(call_candidate, req.body)
        self._require_open_channel(call_candidate)
        capture = self.executor.chat_sse_capture(req)
        bind = getattr(self.transport, "candidate_scope", None)
        open_timeout: float | None = None
        if content_deadline is not None:
            remaining = content_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                             message="queue_timeout waiting for headers"))
            open_timeout = remaining
        try:
            async def _send() -> Any:
                if bind is not None:
                    with bind(route_name, call_candidate):
                        return await self.transport.send_stream(req, open_timeout)
                return await self.transport.send_stream(req, open_timeout)

            response = await (asyncio.wait_for(_send(), timeout=open_timeout) if open_timeout is not None else _send())
        except (TimeoutError, asyncio.TimeoutError):
            raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                         message="queue_timeout waiting for headers")) from None
        except Exception as exc:
            err = classify_transport_error(exc, phase="headers")
            if content_deadline is not None and err.local_code in ("idle_timeout", "connect_timeout", "pool_timeout"):
                raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                             message="queue_timeout waiting for headers")) from None
            raise CandidateFailure(err) from None
        headers_at = time.monotonic()
        if not 200 <= response.status_code < 300 or response.stream is None:
            raise CandidateFailure(from_http(response.status_code, response.body, response.headers)
                                   or local("http_error", status=response.status_code))
        source = response.stream.__aiter__()
        from mpcore.watch import SseParser  # noqa: PLC0415 - SSE framing for passthrough relays
        parser = SseParser(max_frame_bytes=16 * 1024 * 1024)
        held: list[bytes] = []
        loop = asyncio.get_running_loop()
        require_content = content_deadline is not None
        deadline = content_deadline if content_deadline is not None else loop.time() + self.settings.live_peek_seconds
        committed = False
        while not committed and sum(len(c) for c in held) < self.settings.live_peek_bytes:
            remaining = deadline - loop.time()
            if remaining <= 0:
                if require_content:
                    close = getattr(response.stream, "aclose", None)
                    if close is not None:
                        await close()
                    raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                                 message="queue_timeout before first content event"))
                break
            try:
                chunk = await asyncio.wait_for(source.__anext__(), remaining)
            except (TimeoutError, asyncio.TimeoutError):
                if require_content:
                    close = getattr(response.stream, "aclose", None)
                    if close is not None:
                        await close()
                    raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                                 message="queue_timeout before first content event")) from None
                break
            except StopAsyncIteration:
                break
            except Exception as exc:
                close = getattr(response.stream, "aclose", None)
                if close is not None:
                    await close()
                raise CandidateFailure(classify_transport_error(exc, phase="pre_stream")) from None
            held.append(chunk)
            for event, _ in parser.feed_raw(chunk):
                if event is None or not event.data.strip() or event.data.strip() == "[DONE]":
                    continue
                try:
                    data = json.loads(event.data)
                except ValueError:
                    committed = True
                    continue
                failure = from_event(data, status=response.status_code, force=True) if (
                    isinstance(data, dict) and (event.event == "error" or data.get("type") == "error"
                                                or data.get("error") is not None
                                                or data.get("type") == "response.failed")
                ) else None
                if failure is not None:
                    close = getattr(response.stream, "aclose", None)
                    if close is not None:
                        await close()
                    raise CandidateFailure(failure.at("pre_stream"))
                kind = (event.event or (data.get("type") if isinstance(data, dict) else None)) or ""
                if kind not in ("response.created", "response.in_progress") and not (
                        isinstance(data, dict) and data.get("choices") == []):
                    committed = True
        if require_content and not committed:
            close = getattr(response.stream, "aclose", None)
            if close is not None:
                await close()
            raise CandidateFailure(local("queue_timeout", phase="pre_stream",
                                         message="preamble_bytes_exceeded_without_content"))
        runner = self

        async def relay() -> AsyncIterator[bytes]:
            relay_parser = SseParser(max_frame_bytes=16 * 1024 * 1024)
            parsed_events: list[tuple[str, dict[str, Any]]] = []
            saw_terminal = False
            saw_content = False
            stream_failure: UpstreamFailure | None = None
            cancelled = False
            timings: dict[str, Any] = {
                "headers_at": headers_at,
                "first_content_at": None,
                "first_text_at": None,
                "last_content_at": None,
                "terminal_at": None,
            }

            def inspect_chunk(chunk: bytes) -> UpstreamFailure | None:
                nonlocal saw_terminal, saw_content
                now = time.monotonic()
                try:
                    frames = relay_parser.feed_raw(chunk)
                except ValueError:
                    return local("invalid_response_envelope", phase="stream", streamed_content=saw_content)
                for ev, _ in frames:
                    if ev is None:
                        continue
                    raw = ev.data.strip()
                    if not raw:
                        continue
                    if raw == "[DONE]":
                        saw_terminal = True
                        timings["terminal_at"] = now
                        continue
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ev_name = ev.event or str(obj.get("type") or "")
                    if ev_name == "error" or obj.get("type") == "error" or obj.get("error") is not None:
                        fail = from_event(obj, status=response.status_code, force=True)
                        return (fail or local("invalid_response_envelope", phase="stream")).at(
                            "stream", streamed_content=saw_content)
                    if ev_name == "response.failed":
                        resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else obj
                        fail = from_event(resp_obj, status=response.status_code, force=True)
                        return (fail or local("response_failed", phase="stream")).at(
                            "stream", streamed_content=saw_content)
                    parsed_events.append((ev_name, obj))
                    if dialect == "openai":
                        choices = obj.get("choices")
                        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
                            delta = choices[0].get("delta")
                            if isinstance(delta, Mapping) and any(
                                delta.get(k) for k in ("content", "reasoning_content", "tool_calls")
                            ):
                                saw_content = True
                                if timings["first_content_at"] is None:
                                    timings["first_content_at"] = now
                                timings["last_content_at"] = now
                                if delta.get("content") and timings["first_text_at"] is None:
                                    timings["first_text_at"] = now
                    else:
                        if ev_name in ("response.output_text.delta", "response.reasoning_summary_text.delta",
                                       "response.reasoning_text.delta", "response.function_call_arguments.delta",
                                       "response.output_item.added"):
                            saw_content = True
                            if timings["first_content_at"] is None:
                                timings["first_content_at"] = now
                            timings["last_content_at"] = now
                            if ev_name == "response.output_text.delta" and timings["first_text_at"] is None:
                                timings["first_text_at"] = now
                    if runner._passthrough_is_terminal(dialect, ev_name, raw, obj):
                        saw_terminal = True
                        timings["terminal_at"] = now
                return None

            try:
                for chunk in held:
                    if capture is not None:
                        capture.feed_chunk(chunk)
                    yield chunk
                    err = inspect_chunk(chunk)
                    if err is not None:
                        stream_failure = err
                        break
                if stream_failure is None and not saw_terminal:
                    async for chunk in source:
                        if capture is not None:
                            capture.feed_chunk(chunk)
                        yield chunk
                        err = inspect_chunk(chunk)
                        if err is not None:
                            stream_failure = err
                            break
                        if saw_terminal:
                            break
                if capture is not None and stream_failure is None:
                    capture.finish()
            except asyncio.CancelledError:
                cancelled = True
                runner._finish_live_cancelled(state, candidate, started_leg=started_leg, attempt_no=attempt_no,
                                              timings=timings, upstream_stream=True, mode="live")
                raise
            except Exception as exc:
                stream_failure = classify_transport_error(exc, phase="stream").at(
                    "stream", streamed_content=saw_content)
            finally:
                close = getattr(response.stream, "aclose", None)
                try:
                    if close is not None:
                        await close()
                finally:
                    runner.source_gate.release(candidate.channel)

            if cancelled:
                return
            if stream_failure is None and not saw_terminal:
                stream_failure = local("stream_closed_before_terminal_event", phase="stream",
                                       streamed_content=saw_content)
            if stream_failure is not None:
                runner._finish_live_failure(state, candidate, stream_failure, started_leg=started_leg,
                                            attempt_no=attempt_no, timings=timings, upstream_stream=True, mode="live")
                return
            agg_obj = runner._aggregate_passthrough_events(dialect, parsed_events)
            runner._finish_live_success(state, candidate, agg_obj, session=None, effort_meta=effort_meta,
                                        cut=None, started_leg=started_leg, attempt_no=attempt_no,
                                        timings=timings, upstream_stream=True, mode="live")

        async def abandon() -> None:
            runner._finish_live_cancelled(state, candidate, started_leg=started_leg, attempt_no=attempt_no,
                                          timings={"headers_at": headers_at}, upstream_stream=True, mode="live")
            close = getattr(response.stream, "aclose", None)
            try:
                if close is not None:
                    await close()
            finally:
                runner.source_gate.release(candidate.channel)

        return RouteOutcome(status=200, stream=GuardedStream(relay(), abandon), kind="passthrough")

    def _generic_live_outcome(self, state: _RunState, stream: CandidateStream, peek: _Peek,
                              candidate: CandidateSpec, effort_meta: Mapping[str, Any], *,
                              release: Callable[[], None], attempt_started: float | None = None,
                              attempt_no: int | None = None) -> RouteOutcome:
        """Relay an Anthropic event stream to a Chat or Responses client, translated event by event."""
        request = state.request
        translator: Any = (AnthropicToChatStream(model=request.client_model) if request.client_dialect == "openai"
                           else AnthropicToResponsesStream(model=request.client_model))
        aggregator = MessageAggregator(model=candidate.model)
        runner = self
        started_leg = attempt_started if attempt_started is not None else state.started
        timings: dict[str, Any] = {
            "headers_at": stream.headers_at,
            "first_content_at": None,
            "first_text_at": None,
            "last_content_at": None,
            "terminal_at": None,
        }

        async def relay() -> AsyncIterator[bytes]:
            failure: UpstreamFailure | None = None
            cancelled = False
            try:
                for event in peek.prefix:
                    runner._note_event_timing(event, timings)
                    aggregator.feed(event)
                    for frame in translator.feed(event.data.get("type") or event.name, event.data):
                        yield frame
                if peek.pending is not None:
                    try:
                        event = await peek.pending
                    except StopAsyncIteration:
                        event = None
                    if event is not None:
                        runner._note_event_timing(event, timings)
                        aggregator.feed(event)
                        for frame in translator.feed(event.data.get("type") or event.name, event.data):
                            yield frame
                if not peek.complete:
                    async for event in stream:
                        runner._note_event_timing(event, timings)
                        aggregator.feed(event)
                        for frame in translator.feed(event.data.get("type") or event.name, event.data):
                            yield frame
                if not aggregator.terminal:
                    failure = local("stream_closed_before_terminal_event", phase="stream", streamed_content=True)
            except asyncio.CancelledError:
                cancelled = True
                runner._finish_live_cancelled(state, candidate, started_leg=started_leg, attempt_no=attempt_no,
                                              timings=timings, upstream_stream=stream.upstream_stream, mode="live")
                raise
            except CandidateFailure as exc:
                failure = exc.failure.at("stream", streamed_content=True)
            finally:
                if peek.pending is not None and not peek.pending.done():
                    await _settle(peek.pending)
                try:
                    await stream.aclose()
                finally:
                    release()
            if cancelled:
                return
            if failure is not None:
                runner._finish_live_failure(state, candidate, failure, started_leg=started_leg,
                                            attempt_no=attempt_no, timings=timings,
                                            upstream_stream=stream.upstream_stream, mode="live")
                for frame in error_sse(failure.public(), request.path):
                    yield frame
                return
            message = aggregator.result()
            runner._finish_live_success(state, candidate, message, session=None, effort_meta=effort_meta,
                                        cut=None, started_leg=started_leg, attempt_no=attempt_no,
                                        timings=timings, upstream_stream=stream.upstream_stream, mode="live")

        async def abandon() -> None:
            runner._finish_live_cancelled(state, candidate, started_leg=started_leg, attempt_no=attempt_no,
                                          timings=timings, upstream_stream=stream.upstream_stream, mode="live")
            try:
                if peek.pending is not None and not peek.pending.done():
                    await _settle(peek.pending)
                await stream.aclose()
            finally:
                release()

        return RouteOutcome(status=200, stream=GuardedStream(relay(), abandon))

    async def _run_generic(self, request: InboundRequest) -> RouteOutcome:
        table = self.config_loader.table()
        state = _RunState(request=request, table=table, started=time.monotonic())
        log = self._log_record(state)
        pairs = table.ordered(request.routing_model, lambda c: self._is_cooling_key(table, c))
        if len(pairs) == 1 and pairs[0][0] == pairs[0][1] and table.candidate_spec(*pairs[0]) is None:
            failure = UpstreamFailure(http_status=400, error_type="invalid_request_error",
                                      message=f"Model '{request.client_model}' not found in config models mapping")
            outcome = fatal_outcome(failure, 400, stream=request.stream, path=request.path)
            self._log_error(state, outcome, "fatal")
            self._emit_perf(state, kind="request", status="error", candidate=None, http_status=outcome.status,
                            started=state.started)
            return outcome
        session = session_key(request.headers, request.payload)
        state.agy_rejected = self._agy_blocked_now(session)
        client_tier = client_effort_from_body(request.payload)
        specs: list[tuple[str, str, bool]] = [(route, cand, False) for route, cand in pairs]
        index = 0
        while index < len(specs) or await self._await_capacity(state, specs):
            route_name, cand_key, _ = specs[index]
            index += 1
            if state.slots_used >= self.settings.max_attempts:
                break
            candidate = table.candidate_spec(route_name, cand_key)
            if candidate is None:
                state.errors.append({"model": cand_key, "skipped": "unresolvable_candidate"})
                continue
            if state.agy_rejected and candidate.channel == "antigravity":
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": "agy_content_rejected"})
                continue
            sp_key = safe_name(candidate.species) if candidate.upstream else None
            health_skip = self.health.skip_reason(candidate.id, channel=candidate.channel, species_key=sp_key)
            skip = health_skip or self.source_gate.busy(candidate.channel)
            if skip:
                if not health_skip:  # A busy or draining channel is a capacity skip, not a context verdict.
                    state.other_failure = True
                    self._note_capacity_skip(state, route_name, cand_key)
                state.errors.append({"model": candidate.id, "skipped": skip})
                continue
            refused = self.source_gate.admit(candidate.channel)
            if refused:
                state.other_failure = True
                state.errors.append({"model": candidate.id, "skipped": refused})
                self._note_capacity_skip(state, route_name, cand_key)
                continue
            handed_off = False
            state.slots_used += 1
            attempt_started = time.monotonic()
            attempt_no = state.slots_used
            content_deadline = self.source_gate.content_deadline(candidate.channel)
            try:
                role_route = table.aliases.get(route_name, route_name) if route_name not in table.route_order else route_name
                shaped, harness_binding = self._shape(candidate, dict(request.payload), role_route, request,
                                                      review=False, search_kind=None)
                shaped, model, effort_meta = self._apply_effort(candidate, shaped, client_tier, route_name)
                log["metadata_effort"] = effort_meta
                if self._client_passthrough(candidate, request.client_dialect):
                    outcome = await self._passthrough_call(
                        state, candidate, model, route_name, shaped=shaped, effort_meta=effort_meta,
                        role_route=role_route, content_deadline=content_deadline,
                        attempt_started=attempt_started, attempt_no=attempt_no,
                    )
                    handed_off = outcome.stream is not None
                    if outcome.stream is None:
                        self.health.mark_success(candidate.id)
                        raw_body = outcome.body if isinstance(outcome.body, dict) else {}
                        self._emit_perf(state, kind="attempt", status="success", candidate=candidate, http_status=200,
                                        started=attempt_started, usage=raw_body.get("usage"), mode="aggregate",
                                        transport="native", attempt_no=attempt_no, upstream_stream=False)
                        record = self._success_record(state, candidate, raw_body, live=False, effort_meta=effort_meta)
                        if self.settings.fabricated_turn_guard and isinstance(outcome.body, dict):
                            scrubbed, cut = strip_fabricated_turn_openai(outcome.body, request.path)
                            if cut:
                                outcome.body = scrubbed
                                record["metadata"]["fabricated_turn_cut"] = cut
                        if isinstance(outcome.body, dict):
                            outcome.body.setdefault("_route", {"requested_model": request.client_model,
                                                               "selected_model": candidate.id})
                        self._dispatch_log(state, record)
                        self._emit_perf(state, kind="request", status="success", candidate=candidate, http_status=200,
                                        started=state.started, usage=raw_body.get("usage"), mode="aggregate",
                                        transport="native", upstream_stream=False)
                    return outcome
                call_candidate = candidate.model_copy(update={"model": model, "effort": None})
                shaped, headers = self._upstream_headers(call_candidate, request, shaped, {}, table.cache)
                if request.stream and self.settings.live_streaming:
                    stream = await self._open(call_candidate, shaped, headers, route_name=route_name,
                                              binding=harness_binding, content_deadline=content_deadline)
                    peek = await peek_until_commit(stream, peek_seconds=self.settings.live_peek_seconds,
                                                   peek_bytes=self.settings.live_peek_bytes,
                                                   content_deadline=content_deadline)
                    if peek.failure is not None:
                        await stream.aclose()
                        raise CandidateFailure(peek.failure)
                    handed_off = True
                    return self._generic_live_outcome(state, stream, peek, candidate, effort_meta,
                                                      release=lambda c=candidate.channel: self.source_gate.release(c),
                                                      attempt_started=attempt_started, attempt_no=attempt_no)
                message, agg_meta = await self._aggregate_call_meta(call_candidate, shaped, headers,
                                                                    route_name=route_name,
                                                                    content_deadline=content_deadline,
                                                                    binding=harness_binding)
                self._emit_perf(state, kind="attempt", status="success", candidate=candidate, http_status=200,
                                started=attempt_started, usage=message.get("usage"),
                                headers_at=agg_meta.get("headers_at"),
                                first_content=agg_meta.get("first_content_at"),
                                first_text=agg_meta.get("first_text_at"),
                                last_content=agg_meta.get("last_content_at"),
                                terminal_at=agg_meta.get("terminal_at"),
                                mode="aggregate", transport=self._transport_label(call_candidate),
                                attempt_no=attempt_no, upstream_stream=agg_meta.get("upstream_stream", True))
            except CandidateFailure as exc:
                failure = exc.failure
                if failure.local_code in _LOCAL_CANDIDATE_SKIPS:
                    self._note_local_skip(state, candidate, failure)
                    continue
                self._emit_perf(state, kind="attempt", status="error", candidate=candidate,
                                http_status=failure.http_status or None, started=attempt_started,
                                mode="live" if request.stream else "aggregate",
                                transport=self._transport_label(candidate), attempt_no=attempt_no,
                                upstream_stream=request.stream)
                if failure.category == "too_long":
                    state.too_long.note(failure.context_tokens, failure.context_limit)
                    self._record_context_stat(candidate.upstream or candidate.model, "rejected")
                    state.errors.append({"model": candidate.id, "status": failure.http_status,
                                         "error": failure_details(failure), "too_long": True})
                    continue
                if failure.local_code == "credential_unavailable":
                    unavailable = UpstreamFailure(http_status=503, error_type="invalid_request_error",
                                                  message="Upstream credentials are unavailable.", phase="headers")
                    outcome = fatal_outcome(unavailable, 503, stream=request.stream, path=request.path)
                    self._log_error(state, outcome, "credential_unavailable")
                    self._emit_perf(state, kind="request", status="error", candidate=candidate,
                                    http_status=outcome.status, started=state.started)
                    return outcome
                if failure.category in ("fatal", "permission", "refusal"):
                    state.errors.append({"model": candidate.id, "status": failure.http_status,
                                         "error": failure_details(failure)})
                    outcome = fatal_outcome(failure, failure.http_status, stream=request.stream, path=request.path)
                    self._log_error(state, outcome, failure.category)
                    self._emit_perf(state, kind="request", status="error", candidate=candidate,
                                    http_status=outcome.status, started=state.started)
                    return outcome
                state.other_failure = True
                if self._is_agy_content_rejection(candidate, failure):
                    state.agy_rejected = True
                    self._agy_block(session)
                self._mark_failure(candidate, failure)
                state.errors.append({"model": candidate.id, "status": failure.http_status,
                                     "error": failure_details(failure)})
                log["attempt_trail"].append(f"FAILED {candidate.id}: {failure_log(failure)}")
                log["number_of_retries"] += 1
                continue
            finally:
                if not handed_off:
                    self.source_gate.release(candidate.channel)
            return self._deliver(state, message, candidate, session=None, effort_meta=effort_meta,
                                 upstream_stream=agg_meta.get("upstream_stream", True), timings=agg_meta)
        if state.too_long.seen and not state.other_failure:
            return self._too_long_outcome(state, state.too_long.tokens, state.too_long.limit)
        outcome = exhausted_outcome(f"All route candidates failed for model {request.client_model}", state.errors,
                                    stream=request.stream, path=request.path)
        self._log_error(state, outcome, "exhausted")
        self._emit_perf(state, kind="request", status="error", candidate=None, http_status=outcome.status,
                        started=state.started)
        return outcome

    @staticmethod
    def _channel_for(table: RouteTable, candidate: str) -> str:
        resolved = table.resolve(candidate)
        if resolved is not None and "/" in resolved.upstream:
            return resolved.upstream.split("/", 1)[0].strip().lower()
        for specs in table.explicit.values():
            for spec in specs:
                if spec.id == candidate:
                    return spec.channel
        return "antigravity" if candidate.lower().startswith("antigravity-") else ""

    def _hold_refusal(self, state: _RunState, candidate: CandidateSpec, answer: dict[str, Any],
                      failure: UpstreamFailure) -> None:
        state.other_failure = True
        state.deferred.pop(candidate.id, None)
        if state.refusal is None:
            if not answer.get("content") and answer.get("stop_reason") is None:
                answer = {"type": "message", "role": "assistant", "content": [], "stop_reason": "refusal",
                          "stop_details": {"type": "refusal", "category": "reasoning_extraction"}}
            state.refusal = (candidate.id, answer, candidate)
        state.errors.append({"model": candidate.id, "status": failure.http_status, "error": failure_details(failure)})

    def _handle_failure(self, state: _RunState, candidate: CandidateSpec, failure: UpstreamFailure,
                        session: str | None, compaction_cfg: Mapping[str, Any], next_index: int,
                        specs: list[tuple[str, str, bool]], *,
                        automode_deadline: float | None = None) -> RouteOutcome | None:
        failure = self._bridge_failure(candidate, failure)
        request = state.request
        category = failure.category
        log = self._log_record(state)
        log["attempt_trail"].append(f"FAILED {candidate.id}: {failure_log(failure)}")
        if request.automode_protocol and failure.classifier_fallback:
            state.other_failure = True
            state.errors.append({"model": candidate.id, "status": failure.http_status,
                                 "error": "classifier_candidate_request_rejected"})
            self._note_automode(request.automode_protocol, "candidate_request_rejected", candidate.id)
            return None
        if category == "too_long":
            self._on_too_long(state, candidate, failure, session)
            if request.request_class == "main" and compaction_cfg["despite"]:
                self._settle_deferred(state)
                return self._too_long_outcome(state, failure.context_tokens, failure.context_limit)
            return None
        if failure.local_code == "credential_unavailable":
            self._settle_deferred(state)
            state.errors.append({"model": candidate.id, "skipped": "credential_unavailable"})
            unavailable = UpstreamFailure(http_status=503, error_type="invalid_request_error",
                                          message="Upstream credentials are unavailable.", phase="headers")
            outcome = fatal_outcome(unavailable, 503, stream=request.stream, path=request.path)
            self._log_error(state, outcome, "credential_unavailable")
            return outcome
        if category in ("fatal", "permission", "refusal"):
            self._settle_deferred(state)
            state.errors.append({"model": candidate.id, "status": failure.http_status, "error": failure_details(failure)})
            outcome = fatal_outcome(failure, failure.http_status, stream=request.stream, path=request.path)
            self._log_error(state, outcome, category)
            return outcome
        state.other_failure = True
        if self._is_agy_content_rejection(candidate, failure):
            state.agy_rejected = True
            self._agy_block(session)
            state.deferred.pop(candidate.id, None)
            self._mark_failure(candidate, failure)
        elif self._defer_retry(state, candidate, failure, next_index, specs, automode_deadline=automode_deadline):
            state.deferred[candidate.id] = (failure, candidate)
        elif not (request.automode_protocol and failure.local_code == "classifier_candidate_timeout"):
            state.deferred.pop(candidate.id, None)
            self._mark_failure(candidate, failure)
        state.errors.append({"model": candidate.id, "status": failure.http_status, "error": failure_details(failure)})
        return None

    @staticmethod
    def _note_capacity_skip(state: _RunState, route_name: str, cand_key: str) -> None:
        if all(key != cand_key for _, key in state.capacity_skips):
            state.capacity_skips.append((route_name, cand_key))

    async def _await_capacity(self, state: _RunState, specs: list[tuple[str, str, bool]], *,
                              automode_deadline: float | None = None) -> bool:
        """With the chain otherwise spent, wait for a busy or draining candidate's channel and requeue it.

        Returns True after appending the capacity-skipped candidates to ``specs`` (the route loop goes on),
        False when there is nothing to wait for, no attempt budget left, or the queue deadline passed.
        """
        if not state.capacity_skips or state.slots_used >= self.settings.max_attempts:
            return False
        skips, state.capacity_skips = state.capacity_skips, []
        channels = [self._channel_for(state.table, key) for _, key in skips]
        if state.queue_deadline is None:
            wait_s = max(self.source_gate.queue_seconds(channel) for channel in channels)
            state.queue_deadline = time.monotonic() + wait_s
            if automode_deadline is not None:
                state.queue_deadline = min(state.queue_deadline, automode_deadline)
        if state.queue_deadline <= time.monotonic():
            return False
        log = self._log_record(state)
        waited_from = time.monotonic()
        freed = await self.source_gate.wait_for_capacity(channels, state.queue_deadline)
        waited = round(time.monotonic() - waited_from, 3)
        if freed is None:
            for channel in dict.fromkeys(channels):
                state.errors.append({"model": channel, "skipped": f"{channel}_queue_expired", "waited_s": waited})
            log["attempt_trail"].append(f"QUEUE EXPIRED {','.join(dict.fromkeys(channels))} after {waited}s")
            return False
        log["attempt_trail"].append(f"QUEUED {freed} {waited}s")
        specs.extend((route, key, False) for route, key in skips)
        return True

    def _defer_retry(self, state: _RunState, candidate: CandidateSpec, failure: UpstreamFailure, next_index: int,
                     specs: list[tuple[str, str, bool]], *, automode_deadline: float | None = None) -> bool:
        settings = self.settings
        if state.request.automode_protocol:
            if (settings.automode_retries <= 0 or not failure.retryable
                    or state.retry_counts.get(candidate.id, 0) >= settings.automode_retries
                    or state.slots_used + len(specs) - next_index >= settings.max_attempts
                    or (automode_deadline is not None and automode_deadline <= time.monotonic())):
                return False
            state.retry_counts[candidate.id] = state.retry_counts.get(candidate.id, 0) + 1
            route_name = specs[next_index - 1][0] if next_index > 0 else state.request.routing_model
            specs.append((route_name, candidate.id, True))
            self._note_automode(state.request.automode_protocol, "retry_scheduled", candidate.id)
            return True
        if (settings.transient_retries <= 0 or failure.streamed_content
                or failure.local_code == "queue_timeout"
                or state.retry_counts.get(candidate.id, 0) >= settings.transient_retries):
            return False
        if failure.category not in ("soft", "rate"):
            return False
        if failure.category == "rate" and failure.retry_at is not None:
            told = failure.retry_at - time.time()
            if told > max(5.0, settings.retry_backoff_s * 2):
                return False
        table = state.table
        ahead = [entry for entry in specs[next_index:]
                 if not self.health.skip_reason(entry[1], channel=self._channel_for(table, entry[1]),
                                                species_key=self._species_key_for(table, entry[1]))]
        if state.slots_used + len(ahead) >= settings.max_attempts:
            return False
        state.retry_counts[candidate.id] = state.retry_counts.get(candidate.id, 0) + 1
        if failure.category == "rate" and failure.retry_at is not None:
            state.retry_not_before[candidate.id] = failure.retry_at
        insert_at = next((i for i in range(next_index, len(specs))
                          if self.health.skip_reason(specs[i][1], channel=self._channel_for(table, specs[i][1]),
                                                     species_key=self._species_key_for(table, specs[i][1]))),
                         len(specs))
        route_name = specs[next_index - 1][0] if next_index > 0 else state.request.routing_model
        specs.insert(insert_at, (route_name, candidate.id, True))
        return True

    def _final(self, state: _RunState, compaction_cfg: Mapping[str, Any], session: str | None) -> RouteOutcome:
        request = state.request
        too_long = state.too_long
        if too_long.seen and not state.other_failure:
            pair = too_long.upstream_pair
            use_pair = pair is not None and pair[2] == too_long.limit
            self._settle_deferred(state)
            return self._too_long_outcome(state, too_long.tokens, too_long.limit, pair=pair if use_pair else None)
        if (too_long.seen and compaction_cfg["despite"]
                and over_client_window(too_long.upstream_tokens, too_long.upstream_limit,
                                       client_window(header_value(request.headers, "anthropic-beta")))):
            self._settle_deferred(state)
            return self._too_long_outcome(state, too_long.upstream_tokens, too_long.upstream_limit,
                                          pair=too_long.upstream_pair)
        if state.refusal is not None:
            self._settle_deferred(state)
            _, answer, candidate = state.refusal
            return self._deliver(state, answer, candidate, session=session, effort_meta=None, refusal=True)
        self._settle_deferred(state)
        if request.automode_protocol:
            self._note_automode(request.automode_protocol, "exhausted")
        message = ("Auto mode classifier unavailable: no candidate returned a usable verdict"
                   if request.automode_protocol else f"All route candidates failed for model {request.client_model}")
        if any(entry.get("skipped") == "tool_choice_unsupported" for entry in state.errors):
            message += "; tool_choice_unsupported: Gemini Chat candidates cannot honor forced tool_choice"
        outcome = exhausted_outcome(message, state.errors, stream=request.stream, path=request.path,
                                    error_type="classifier_unavailable" if request.automode_protocol else "route_exhausted")
        self._log_error(state, outcome, "exhausted")
        self._emit_perf(state, kind="request", status="error", candidate=None, http_status=outcome.status,
                        started=state.started)
        return outcome

    async def count_request_tokens(self, payload: Mapping[str, Any]) -> int | None:
        """Local ``o200k_base`` estimate of a Messages request (system, messages, tools); ``None`` without tiktoken."""
        return await asyncio.to_thread(estimate_tokens, payload)

    async def forward_upstream(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> Any:
        """Forward a non-routed request to the configured upstream base URL via the transport."""
        table = self.config_loader.table()
        base = (table.base_url or "").rstrip("/")
        if not base:
            return None
        forward_fn = getattr(self.transport, "forward_request", None)
        if not callable(forward_fn):
            return None
        rel = path.lstrip("/")
        if base.endswith("/v1") and rel.startswith("v1/"):
            target_url = f"{base}/{rel[3:]}"
        else:
            target_url = f"{base}/{rel}"
        out_headers = {k: v for k, v in copy_client_headers(headers).items() if k.lower() not in _CREDENTIAL_HEADERS}
        return await forward_fn(method, target_url, out_headers, body, secret_ref_name=table.secret_ref_name)

    def status(self) -> dict[str, Any]:
        """Counters for operator views (request classes, source gate, context verdicts, mid-system)."""
        queue_guard = self.source_gate.status()
        channels = queue_guard.pop("channels")
        return {"request_classes": dict(self.request_classes), "aistudio_queue_guard": queue_guard,
                "source_queue_guard": channels, "mid_system": dict(self.mid_system)}
