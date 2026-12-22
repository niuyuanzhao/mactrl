"""Adaptive 4-mode SSE stream state machine optimizing TTFT and overall frontend wait.

Instead of blindly holding every mapped tool call until ``content_block_stop``,
each content block enters the lightest provably-sound streaming mode:

1. ``PASSTHROUGH`` (0 ms latency, 0 bytes held):
   - ``message_start``, ``ping``, pre-text ``thinking``/``redacted_thinking``,
     ``text``, and unmapped ``tool_use`` blocks emit immediately for optimal TTFT.
2. ``HOLD_POST_TEXT_THINKING`` (conditional hold):
   - ``thinking``/``redacted_thinking`` arriving *after* text is held in memory:
     flushed before the next non-thinking block or when the buffer budget is exceeded.
     Only fully closed trailing thinking is dropped on ``end_turn``.
3. ``EARLY_START_BUFFER_ARGS`` (0 ms tool-header TTFT):
   - Invariant Tier-1 tools whose target Claude name can never fan out or escalate
     (``view_file``, ``grep_search``, ``find_by_name``, ``list_dir``, ``run_command``,
     ``ask_question``, ``update_steps``) emit ``content_block_start(native_name)``
     IMMEDIATELY so the frontend UI activates at 0 ms while only the compact JSON
     arguments buffer until ``content_block_stop``.
4. ``HOLD_DECIDING`` -> ``FLUSH_ON_STOP``:
   - Escalatable tools (``write_to_file``, ``replace_file_content``,
     ``multi_replace_file_content``) hold while the route (Direct vs 1:N Fan-out vs
     Tier-3 Continuation) is still undecidable, emitting ``ping`` keepalives if slow.
   - ``write_to_file`` always buffers until ``content_block_stop`` so the complete
     JSON object—including any trailing ``Append`` or ``Overwrite`` flags appearing
     after ``CodeContent``—is parsed and validated before deciding between direct
     ``Write`` and a Tier-3 read-first continuation.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import json
import secrets
import time
from typing import Any, Callable, Literal

from mpcore.watch import SseParser

from .cli_codec import CliToolMap, record_cli_call_origin
from .commit_gate import CommitGate, CommitGatePolicy
from .continuation import (
    ContinuationEngine,
    OptimisticCallRecord,
    step1_id,
    tool_events,
    tool_start,
    try_downgrade_plan_from_reads,
)
from .dynamic_tier import RecentReadIndex
from .tool_algebra import (
    ActiveToolMap,
    CodecFailure,
    ContinuationPlan,
    DirectCall,
    FanoutCalls,
    PassthroughCall,
    fanout_child_id,
)

FailurePolicy = Literal["fallback_native", "passthrough_raw", "error_event"]

_THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})
_TOOL_TYPES = frozenset({"tool_use", "server_tool_use", "mcp_tool_use"})
_DELTA_BLOCK_TYPES = {
    "text_delta": {"text"},
    "citations_delta": {"text"},
    "thinking_delta": {"thinking"},
    "signature_delta": {"thinking"},
    "input_json_delta": _TOOL_TYPES,
    "compaction_delta": {"compaction"},
}


def _delta_matches_block(delta: Any, block_type: str) -> bool:
    delta_type = delta.get("type") if isinstance(delta, dict) else None
    return isinstance(delta_type, str) and block_type in _DELTA_BLOCK_TYPES.get(delta_type, ())


@dataclass(frozen=True)
class BufferLimits:
    """Explicit, generous, yet OOM-safe stream buffering & release budgets."""

    max_tool_json_bytes: int = 16 * 1024 * 1024       # 16 MiB per mapped tool_use block
    max_total_buffered_bytes: int = 32 * 1024 * 1024  # 32 MiB across all open blocks
    max_concurrent_blocks: int = 128
    emit_json_chunk_bytes: int = 32_768               # 32 KiB per flushed input_json_delta
    keepalive_interval_s: float = 4.0                 # SSE ping while holding slow tool blocks
    early_start_invariant_tools: bool = True          # 0 ms tool-header TTFT for Tier-1 tools
    early_stream_write_content: bool = False          # compatibility no-op; Write requires full JSON
    hold_post_text_thinking: bool = True              # hold post-text thinking while it could be trailing
    failure_policy: FailurePolicy = "fallback_native"
    max_post_text_thinking_bytes: int = 4 * 1024 * 1024


@dataclass
class StreamStats:
    """Live & final telemetry for memory accounting, TTFT optimizations, and observability."""

    passthrough_blocks: int = 0
    early_started_tools: int = 0
    early_streamed_writes: int = 0
    dynamically_downgraded_calls: int = 0
    translated_calls: int = 0
    fanout_parents: int = 0
    fanout_children: int = 0
    continuation_calls: int = 0
    dropped_trailing_thinking: int = 0
    flushed_post_text_thinking: int = 0
    codec_fallbacks: int = 0
    keepalive_pings: int = 0
    peak_buffered_bytes: int = 0
    current_buffered_bytes: int = 0
    truncated_or_aborted_blocks: int = 0


# ── Internal Block State ────────────────────────────────────────────────────


@dataclass
class _BufferedToolBlock:
    upstream_index: int
    call_id: str
    upstream_name: str
    initial_input: Any
    out_index: int | None = None
    json_chunks: list[str] = field(default_factory=list)
    buffered_bytes: int = 0
    overflowed: bool = False


def _new_tool_call_id() -> str:
    return "toolu_ht_" + secrets.token_hex(12)


def _early_start_native_name(limits: BufferLimits, active: ActiveToolMap, name: str) -> str | None:
    if limits.early_start_invariant_tools and not isinstance(active, CliToolMap):
        return active.early_header_name(name)
    return None


def _codec_error_payload(reason: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": "invalid_request_error", "message": reason}}


def _non_object_input_failure(upstream_name: str) -> CodecFailure:
    return CodecFailure(f"Tool '{upstream_name}' JSON input is not an object.", upstream_name, {})


def _fallback_tool_name(
    active: ActiveToolMap, upstream_name: str, policy: FailurePolicy, early_native_name: str | None,
) -> str:
    if early_native_name is not None:
        return early_native_name  # A streamed header cannot be renamed after emission.
    if policy == "fallback_native":
        return active.fallback_native_name(upstream_name) or upstream_name
    return upstream_name


@dataclass
class _TurnEffects:
    plans: dict[str, ContinuationPlan] = field(default_factory=dict)
    step1_ids: dict[str, str] = field(default_factory=dict)
    optimistic: list[OptimisticCallRecord] = field(default_factory=list)
    fanout: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    origins: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def _publish(self, engine: ContinuationEngine | None, model: str, *, complete: bool) -> None:
        if engine is None:
            return
        for partition, entries in (("fanout", self.fanout), ("origins", self.origins)):
            for entry in entries:
                engine.remember_meta(partition, *entry)
            entries.clear()
        if self.optimistic:
            engine.register_optimistic_calls(self.optimistic)
            self.optimistic.clear()
        # Content must be complete before registering a sibling plan.
        if complete and self.plans:
            engine.register_turn_plans(model=model, plans=self.plans, step1_ids=self.step1_ids)
            self.plans.clear()
            self.step1_ids.clear()


@dataclass(frozen=True)
class _ProjectedCall:
    kind: Literal["direct", "downgraded", "fanout", "continuation", "passthrough"]
    calls: list[tuple[str, DirectCall]]


def _decode_call_name(active: ActiveToolMap, name: str) -> bool:
    return active.is_mapped_upstream(name) or (isinstance(active, CliToolMap) and name not in active.allowed_mcp)


def project_call(
    call_id: str, name: str, args: Any, active: ActiveToolMap, effects: _TurnEffects, *,
    engine: ContinuationEngine | None, recent_reads: RecentReadIndex | None, model: str, optimistic: bool,
) -> _ProjectedCall | CodecFailure:
    """Project a complete tool call and stage effects without publishing them."""
    if not isinstance(args, dict) and active.alias_native_name(name) is None:
        return _non_object_input_failure(name)
    args = args if isinstance(args, dict) else {}
    outcome = active.reverse_call(name, args)
    downgraded = False
    orig_name, orig_args = name, args
    if isinstance(outcome, ContinuationPlan):
        direct = try_downgrade_plan_from_reads(outcome, recent_reads)
        if direct is None:
            sid = (engine._allocate_step1_id(call_id, set(effects.step1_ids.values()))
                   if engine is not None else step1_id(call_id))
            effects.plans[call_id], effects.step1_ids[call_id] = outcome, sid
            return _ProjectedCall("continuation", [(sid, outcome.step1)])
        orig_name, orig_args = outcome.orig_name, outcome.orig_input
        effects.origins.append((call_id, orig_name, deepcopy(orig_args)))
        outcome, downgraded = direct, True
    if isinstance(outcome, DirectCall):
        if isinstance(active, CliToolMap) and not downgraded:
            if origin := record_cli_call_origin(call_id, name, args, outcome):
                effects.origins.append(origin)
        elif outcome.name == "Edit" and optimistic and active.can_continue_with_read:
            effects.optimistic.append(OptimisticCallRecord(call_id, model, orig_name, deepcopy(orig_args), outcome))
        return _ProjectedCall("downgraded" if downgraded else "direct", [(call_id, outcome)])
    if isinstance(outcome, FanoutCalls):
        effects.fanout.append((call_id, outcome.orig_name, deepcopy(outcome.orig_input)))
        return _ProjectedCall("fanout", [(fanout_child_id(call_id, i), child) for i, child in enumerate(outcome.calls)])
    if isinstance(outcome, PassthroughCall):
        return _ProjectedCall("passthrough", [(call_id, DirectCall(outcome.name, outcome.input))])
    assert isinstance(outcome, CodecFailure)
    return outcome


class StreamToolFilter:
    """Per-connection adaptive SSE state machine with deterministic buffer eviction."""

    def __init__(
        self,
        active_tools: ActiveToolMap,
        *,
        continuations: ContinuationEngine | None = None,
        recent_reads: RecentReadIndex | None = None,
        commit_gate_policy: CommitGatePolicy | None = None,
        model: str = "",
        limits: BufferLimits | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._active_tools = active_tools
        self._continuations = continuations
        self._recent_reads = recent_reads
        self._model = model
        self._limits = limits or BufferLimits()
        self._clock = clock

        self._out_next_index = 0
        self._seen_text = False
        # upstream_index -> (output_index, block type), only while an emitted passthrough block is open.
        self._passthrough_map: dict[int, tuple[int, str]] = {}
        # upstream_index -> _BufferedToolBlock (ONLY for currently open mapped tool_use blocks)
        self._buffered: dict[int, _BufferedToolBlock] = {}
        # Keep thinking frames in wire order. A None type means the upstream block already stopped.
        self._post_text_thinking: list[tuple[str, dict[str, Any]]] = []
        self._post_text_thinking_blocks: dict[int, str | None] = {}
        self._post_text_thinking_bytes = 0
        self._post_text_thinking_passthrough = False

        self._effects = _TurnEffects()
        self._content_finalized = False
        self._terminal = False
        self._last_emit_at = self._clock()
        self._stats = StreamStats()

        self._abort_uncommitted_on_error = commit_gate_policy is not None and commit_gate_policy.abort_on_upstream_error
        self._gate: CommitGate | None = None  # CommitGate may call back during construction.
        self._gate = (
            CommitGate(
                commit_gate_policy,
                clock=self._clock,
                on_commit=self._commit_side_effects,
                on_abort=self._discard_side_effects,
            )
            if commit_gate_policy is not None
            else None
        )

        # Optional incremental wire-bytes parser for feed_bytes() (UTF-8 safe across chunk splits).
        self._sse_parser = SseParser(max_frame_bytes=self._limits.max_tool_json_bytes)

    @property
    def stats(self) -> StreamStats:
        return self._stats

    @property
    def commit_gate(self) -> CommitGate | None:
        return self._gate

    def approve_commit(self, reason: str = "external_approved") -> list[tuple[str, dict[str, Any]]]:
        """Approve a pending speculative CommitGate and return any held burst events."""
        if self._gate is None:
            return []
        return self._gate.approve_commit(reason)

    def abort(self, reason: str = "aborted_before_commit") -> bool:
        """Abort before CommitGate releases any bytes; returns True if rolled back cleanly."""
        if self._gate is None:
            return False
        return self._gate.abort(reason)

    def _commit_side_effects(self) -> None:
        if self._gate is None or self._gate.is_committed:
            self._effects._publish(self._continuations, self._model, complete=self._content_finalized)

    def _discard_side_effects(self, _reason: str) -> None:
        self._effects = _TurnEffects()
        self._release_all_buffers()

    def _alloc_index(self) -> int:
        idx = self._out_next_index
        self._out_next_index += 1
        return idx

    def _account_bytes(self, delta: int) -> None:
        current = self._stats.current_buffered_bytes = max(0, self._stats.current_buffered_bytes + delta)
        self._stats.peak_buffered_bytes = max(current, self._stats.peak_buffered_bytes)

    def _hold_thinking_frame(
        self, event_name: str, event_obj: dict[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        nbytes = len(json.dumps(event_obj, ensure_ascii=False).encode("utf-8"))
        self._post_text_thinking.append((event_name, deepcopy(event_obj)))
        if (
            self._post_text_thinking_bytes + nbytes > self._limits.max_post_text_thinking_bytes
            or self._stats.current_buffered_bytes + nbytes > self._limits.max_total_buffered_bytes
        ):
            self._post_text_thinking_passthrough = True
            return self._flush_post_text_thinking()
        self._post_text_thinking_bytes += nbytes
        self._account_bytes(nbytes)
        return []

    def _clear_post_text_thinking(self) -> None:
        self._account_bytes(-self._post_text_thinking_bytes)
        self._post_text_thinking.clear()
        self._post_text_thinking_blocks.clear()
        self._post_text_thinking_bytes = 0

    def _flush_post_text_thinking(self) -> list[tuple[str, dict[str, Any]]]:
        if not self._post_text_thinking:
            return []
        indices = {idx: self._alloc_index() for idx in self._post_text_thinking_blocks}
        for idx, btype in self._post_text_thinking_blocks.items():
            if btype is not None:
                self._passthrough_map[idx] = (indices[idx], btype)
        frames = self._post_text_thinking[:]
        for _, event_obj in frames:
            event_obj["index"] = indices[event_obj["index"]]
        self._stats.flushed_post_text_thinking += len(indices)
        self._clear_post_text_thinking()
        self._last_emit_at = self._clock()
        return frames

    def _emit_tool_block(
        self, call_id: str, name: str, arguments: dict[str, Any], *, existing_out_idx: int | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        already_started = existing_out_idx is not None
        out_idx = existing_out_idx if already_started else self._alloc_index()
        return tool_events(out_idx, call_id, DirectCall(name, arguments), max(1024, self._limits.emit_json_chunk_bytes),
                           already_started=already_started)

    def _emit_fallback(
        self,
        blk: _BufferedToolBlock,
        reason: str,
        raw_args: dict[str, Any] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        self._stats.codec_fallbacks += 1
        policy = self._limits.failure_policy
        if policy == "error_event" or isinstance(self._active_tools, CliToolMap):
            return self._terminate_with_error(_codec_error_payload(reason), extra_open_index=blk.out_index)
        args = raw_args if isinstance(raw_args, dict) else {}
        early_native_name = _early_start_native_name(self._limits, self._active_tools, blk.upstream_name) if blk.out_index is not None else None
        name = _fallback_tool_name(self._active_tools, blk.upstream_name, policy, early_native_name)
        return self._emit_tool_block(blk.call_id, name, args, existing_out_idx=blk.out_index)

    def _flush_buffered_block(self, blk: _BufferedToolBlock) -> list[tuple[str, dict[str, Any]]]:
        # Release memory budget BEFORE translation/emission.
        self._account_bytes(-blk.buffered_bytes)
        blk.buffered_bytes = 0

        if blk.overflowed:
            self._stats.truncated_or_aborted_blocks += 1
            return self._emit_fallback(
                blk,
                f"Tool '{blk.upstream_name}' arguments exceeded buffer limit "
                f"({self._limits.max_tool_json_bytes} bytes).",
            )

        raw_text = "".join(blk.json_chunks) if blk.json_chunks else ""
        blk.json_chunks.clear()
        if raw_text.strip():
            try:
                args = json.loads(raw_text)
            except ValueError as exc:
                return self._emit_fallback(blk, f"Malformed JSON for tool '{blk.upstream_name}': {exc}")
        else:
            args = blk.initial_input

        result = project_call(blk.call_id, blk.upstream_name, args, self._active_tools, self._effects,
                              engine=self._continuations, recent_reads=self._recent_reads,
                              model=self._model, optimistic=True)
        if isinstance(result, CodecFailure):
            return self._emit_fallback(blk, result.reason, result.raw_input)
        kind = result.kind
        if kind in ("direct", "downgraded"):
            self._stats.translated_calls += 1
            self._stats.dynamically_downgraded_calls += int(kind == "downgraded")
        elif kind == "continuation":
            self._stats.continuation_calls += 1
        elif kind == "fanout":
            self._stats.fanout_parents += 1
            self._stats.fanout_children += len(result.calls)
        else:
            self._stats.passthrough_blocks += 1
        out_idx = None if kind in ("fanout", "continuation") else blk.out_index
        return [frame for cid, call in result.calls
                for frame in self._emit_tool_block(cid, call.name, call.input, existing_out_idx=out_idx)]

    def _maybe_keepalive(self) -> list[tuple[str, dict[str, Any]]]:
        interval = self._limits.keepalive_interval_s
        if interval <= 0:
            return []
        now = self._clock()
        if (now - self._last_emit_at) >= interval:
            self._last_emit_at = now
            self._stats.keepalive_pings += 1
            return [("ping", {"type": "ping"})]
        return []

    def feed(self, event_name: str | None, event_obj: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Process one decoded upstream Anthropic SSE event; passes through CommitGate if configured."""
        if self._gate is not None and self._gate.is_aborted:
            return []
        raw = self._feed_raw(event_name, event_obj)
        if self._gate is not None:
            if (self._abort_uncommitted_on_error and not self._gate.is_committed
                    and raw and raw[-1][0] == "error"):
                # Synthetic closing frames must not force a pending gate to commit ahead of the error.
                return self._gate.push(raw[-1:])
            return self._gate.push(raw)
        return raw

    def _feed_raw(self, event_name: str | None, event_obj: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        if self._terminal or not isinstance(event_obj, dict):
            return []

        etype = event_obj.get("type") or event_name
        if self._content_finalized and etype in ("content_block_start", "content_block_delta", "content_block_stop"):
            return []
        out: list[tuple[str, dict[str, Any]]] = []

        if etype == "message_start":
            msg = event_obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("model"), str) and not self._model:
                self._model = msg["model"]
            out.append((event_name or "message_start", deepcopy(event_obj)))
            self._last_emit_at = self._clock()
            return out

        if etype == "ping":
            out.append(("ping", deepcopy(event_obj)))
            self._last_emit_at = self._clock()
            return out

        if etype == "content_block_start":
            idx = event_obj.get("index")
            cb = event_obj.get("content_block")
            btype = cb.get("type") if isinstance(cb, dict) else None
            if type(idx) is not int or idx < 0 or not isinstance(btype, str):
                return []
            if idx in self._passthrough_map or idx in self._buffered:
                return []
            if idx in self._post_text_thinking_blocks:
                return []  # Never replace the state associated with a held start.

            # Mode 2: Hold post-text thinking until needed, subject to both buffer budgets.
            if (
                self._limits.hold_post_text_thinking
                and not self._post_text_thinking_passthrough
                and self._seen_text
                and btype in _THINKING_TYPES
            ):
                self._post_text_thinking_blocks[idx] = btype
                return self._hold_thinking_frame(event_name or "content_block_start", event_obj) or self._maybe_keepalive()

            # A subsequent block makes previously held thinking non-trailing.
            out.extend(self._flush_post_text_thinking())
            if btype == "text":
                self._seen_text = True

            if btype == "tool_use" and not cb.get("id"):
                # Normalize once, including alias and raw passthrough paths.
                cb = {**cb, "id": _new_tool_call_id()}
                event_obj = {**event_obj, "content_block": cb}

            # Undeclared CLI calls must also reach the reverse codec, never raw passthrough.
            cli_tools = self._active_tools if isinstance(self._active_tools, CliToolMap) else None
            uname = cb.get("name") if btype == "tool_use" else None
            if btype == "tool_use" and cli_tools is not None and not isinstance(uname, str):
                return out + self._terminate_with_error(_codec_error_payload("Invalid CLI tool name"))
            if isinstance(uname, str) and _decode_call_name(self._active_tools, uname):
                # Bijective 1:1 alias tools (e.g. invoke_subagent -> Agent, read_url_content -> WebFetch):
                # identical JSON Schema -> rename content_block.name in-place at 0 ms & 0 bytes buffered!
                alias_native = self._active_tools.alias_native_name(uname)
                if alias_native is not None:
                    out_idx = self._alloc_index()
                    self._passthrough_map[idx] = (out_idx, btype)
                    self._stats.early_started_tools += 1
                    self._stats.translated_calls += 1
                    ev_copy = deepcopy(event_obj)
                    ev_copy["index"] = out_idx
                    ev_copy["content_block"] = {**ev_copy["content_block"], "name": alias_native}
                    out.append((event_name or "content_block_start", ev_copy))
                    self._last_emit_at = self._clock()
                    return out

                if len(self._buffered) >= self._limits.max_concurrent_blocks:
                    if cli_tools is not None:
                        return out + self._terminate_with_error(_codec_error_payload("CLI tool buffer full"))
                    out_idx = self._alloc_index()
                    self._passthrough_map[idx] = (out_idx, btype)
                    self._stats.truncated_or_aborted_blocks += 1
                    out.append((event_name or "content_block_start", {**deepcopy(event_obj), "index": out_idx}))
                    self._last_emit_at = self._clock()
                    return out

                call_id = str(cb["id"])
                init_in = deepcopy(cb.get("input", {}))

                # Mode 3: Invariant Tier-1 tools emit content_block_start(native_name) at 0 ms!
                native_name = _early_start_native_name(self._limits, self._active_tools, uname)
                if native_name is not None:
                    out_idx = self._alloc_index()
                    self._stats.early_started_tools += 1
                    self._buffered[idx] = _BufferedToolBlock(
                        upstream_index=idx,
                        call_id=call_id,
                        upstream_name=uname,
                        initial_input=init_in,
                        out_index=out_idx,
                    )
                    out.append(tool_start(out_idx, call_id, native_name))
                    self._last_emit_at = self._clock()
                    return out

                # Mode 4: Hold until content_block_stop so the complete JSON object
                # (including any Append/Overwrite flags arriving after CodeContent)
                # is parsed and validated before deciding between Write and Tier-3 continuation.
                self._buffered[idx] = _BufferedToolBlock(
                    upstream_index=idx,
                    call_id=call_id,
                    upstream_name=uname,
                    initial_input=init_in,
                )
                if out:
                    self._last_emit_at = self._clock()
                    return out
                return self._maybe_keepalive()

            # Mode 1: Immediate pass-through for pre-text thinking, text, and unmapped tools!
            out_idx = self._alloc_index()
            self._passthrough_map[idx] = (out_idx, btype)
            self._stats.passthrough_blocks += 1
            out.append((event_name or "content_block_start", {**deepcopy(event_obj), "index": out_idx}))
            self._last_emit_at = self._clock()
            return out

        if etype == "content_block_delta":
            idx = event_obj.get("index")
            if type(idx) is not int:
                return []
            delta = event_obj.get("delta")
            held_type = self._post_text_thinking_blocks.get(idx)
            if held_type is not None:
                if not _delta_matches_block(delta, held_type):
                    return []
                return self._hold_thinking_frame(event_name or "content_block_delta", event_obj) or self._maybe_keepalive()

            if idx in self._buffered:
                blk = self._buffered[idx]
                if isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                    part = delta.get("partial_json")
                    if isinstance(part, str):
                        # Standard bounded buffering (while undecidable or buffering small Tier-1 args)
                        if not blk.overflowed:
                            nbytes = len(part.encode("utf-8"))
                            if (
                                self._post_text_thinking
                                and self._stats.current_buffered_bytes + nbytes > self._limits.max_total_buffered_bytes
                            ):
                                self._post_text_thinking_passthrough = True
                                out.extend(self._flush_post_text_thinking())
                            if (
                                blk.buffered_bytes + nbytes > self._limits.max_tool_json_bytes
                                or self._stats.current_buffered_bytes + nbytes > self._limits.max_total_buffered_bytes
                            ):
                                blk.overflowed = True
                                self._account_bytes(-blk.buffered_bytes)
                                blk.buffered_bytes = 0
                                blk.json_chunks.clear()
                            else:
                                blk.json_chunks.append(part)
                                blk.buffered_bytes += nbytes
                                self._account_bytes(nbytes)
                return out or self._maybe_keepalive()

            # An upstream index is not a fallback downstream index: it can name an unrelated block.
            mapped = self._passthrough_map.get(idx)
            if mapped is None or not _delta_matches_block(delta, mapped[1]):
                return []
            out.append((event_name or "content_block_delta", {**deepcopy(event_obj), "index": mapped[0]}))
            self._last_emit_at = self._clock()
            return out

        if etype == "content_block_stop":
            idx = event_obj.get("index")
            if type(idx) is not int:
                return []
            if self._post_text_thinking_blocks.get(idx) is not None:
                self._post_text_thinking_blocks[idx] = None
                return self._hold_thinking_frame(event_name or "content_block_stop", event_obj)

            if idx in self._buffered:
                blk = self._buffered.pop(idx)
                flushed = self._flush_buffered_block(blk)
                if flushed:
                    self._last_emit_at = self._clock()
                return flushed

            mapped = self._passthrough_map.pop(idx, None)
            if mapped is None:
                return []
            out.append((event_name or "content_block_stop", {**deepcopy(event_obj), "index": mapped[0]}))
            self._last_emit_at = self._clock()
            return out

        if etype == "message_delta":
            delta = event_obj.get("delta")
            stop_reason = delta.get("stop_reason") if isinstance(delta, dict) else None
            has_stop = isinstance(stop_reason, str) and bool(stop_reason)
            if has_stop:
                out.extend(self._close_content(drop_trailing_thinking=stop_reason == "end_turn"))
                self._commit_side_effects()
            out.append((event_name or "message_delta", deepcopy(event_obj)))
            self._last_emit_at = self._clock()
            return out

        if etype == "message_stop":
            out.extend(self._close_content(drop_trailing_thinking=True))
            self._commit_side_effects()
            self._terminal = True
            out.append((event_name or "message_stop", deepcopy(event_obj)))
            self._last_emit_at = self._clock()
            return out

        if etype == "error":
            return self._terminate_with_error(event_obj)

        out.append((event_name or str(etype or "message"), deepcopy(event_obj)))
        self._last_emit_at = self._clock()
        return out

    def feed_bytes(self, chunk: bytes) -> list[tuple[str, dict[str, Any]]]:
        """Incremental raw SSE wire-bytes entry point (UTF-8 safe across chunk splits)."""
        if not chunk:
            return []
        out: list[tuple[str, dict[str, Any]]] = []
        try:
            events = self._sse_parser.feed(chunk)
        except ValueError:
            # An oversized wire frame is dropped like any other malformed frame.
            self._stats.truncated_or_aborted_blocks += 1
            return out
        for event in events:
            try:
                obj = json.loads(event.data)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.extend(self.feed(event.event or None, obj))
        return out

    def _release_all_buffers(self) -> None:
        for blk in self._buffered.values():
            blk.json_chunks.clear()
        self._buffered.clear()
        self._passthrough_map.clear()
        self._clear_post_text_thinking()
        self._stats.current_buffered_bytes = 0

    def _close_content(
        self, *, drop_trailing_thinking: bool = False, extra_open_index: int | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Finish all emitted blocks before the message trailer or abort boundary."""
        self._content_finalized = True
        if drop_trailing_thinking and not any(self._post_text_thinking_blocks.values()):
            self._stats.dropped_trailing_thinking += len(self._post_text_thinking_blocks)
            self._clear_post_text_thinking()
            out = []
        else:
            out = self._flush_post_text_thinking()
        open_indices = [out_idx for out_idx, _ in self._passthrough_map.values()]
        if extra_open_index is not None:
            open_indices.append(extra_open_index)
        for blk in self._buffered.values():
            # No upstream stop: do not translate/execute a potentially incomplete tool call.
            self._stats.truncated_or_aborted_blocks += 1
            if blk.out_index is not None:
                open_indices.append(blk.out_index)
        out.extend(("content_block_stop", {"type": "content_block_stop", "index": idx})
                   for idx in sorted(open_indices))
        self._release_all_buffers()
        return out

    def _terminate_with_error(
        self, event_obj: dict[str, Any], *, extra_open_index: int | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        out = self._close_content(extra_open_index=extra_open_index)
        self._discard_side_effects("stream_error")
        self._terminal = True
        out.append(("error", deepcopy(event_obj)))
        self._last_emit_at = self._clock()
        return out

    def finish(self, *, commit: bool = True) -> list[tuple[str, dict[str, Any]]]:
        """Close content at EOF; an aborted route can close the wire without committing tool state."""
        # A wire frame without the terminating blank line is incomplete: drop it.
        self._sse_parser = SseParser(max_frame_bytes=self._limits.max_tool_json_bytes)
        self._terminal = True
        if self._gate is not None:
            if not commit:
                self._gate.abort("incomplete_stream")  # Never expose an uncommitted candidate on failure.
            if self._gate.is_aborted:
                self._discard_side_effects("aborted")
                return []
        out = self._close_content()
        if self._gate is not None:
            out = self._gate.push(out)
            out.extend(self._gate.flush_on_eof())
        if commit:
            self._commit_side_effects()
        else:
            self._discard_side_effects("incomplete_stream")
        return out
