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

# Tools whose upstream -> native tool name is 100% invariant (never fan-out, never Tier-3).
_INVARIANT_EARLY_START: dict[str, str] = {
    "view_file": "Read",
    "grep_search": "Grep",
    "find_by_name": "Glob",
    "list_dir": "Glob",
    "run_command": "Bash",
    "ask_question": "AskUserQuestion",
    "update_steps": "TodoWrite",
}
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
    early_stream_write_content: bool = False          # disabled: must parse full JSON (incl. trailing Append/Overwrite) before committing Write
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


# ── Incremental JSON Early-Commit Scanner for write_to_file ─────────────────


class _WriteToFileStreamer:
    """O(n) incremental top-level JSON object scanner for ``write_to_file``.

    Detects when ``TargetFile`` (nonempty string) + ``Overwrite: true`` (and
    ``Append`` not true) are known BEFORE ``"CodeContent": "`` begins. At that
    exact character boundary, transitions into ``STREAMING_CONTENT`` so every
    subsequent escaped JSON string byte streams directly to Claude Code's
    ``Write.content`` without buffering or re-escaping.

    Handles escape sequences (``\\"``, ``\\\\"``, ``\\uXXXX``) arbitrarily split
    across chunk boundaries. If key order or syntax doesn't permit early commit,
    sets ``aborted = True`` so the outer filter falls back cleanly to standard
    full-block decoding on ``content_block_stop``.
    """

    def __init__(self) -> None:
        self.state = "BEFORE_OBJ"
        self.aborted = False
        self.committed = False
        self.content_closed = False

        self._fields: dict[str, Any] = {}
        self._cur_key = ""
        self._buf: list[str] = []
        self._in_str = False
        self._in_escape = False
        self._depth = 0
        self._streaming_escape = False

    def _can_commit_code_content(self) -> bool:
        target = self._fields.get("TargetFile")
        return (
            isinstance(target, str)
            and bool(target)
            and self._fields.get("Overwrite") is True
            and self._fields.get("Append") is not True
        )

    def feed(self, chunk: str) -> tuple[str | None, list[str], bool]:
        """Process one ``partial_json`` chunk.

        Returns ``(committed_target_file_or_None, streamed_content_slices, just_closed_content)``:
        - ``committed_target_file`` is non-None on the exact call that triggers early commit.
        - ``streamed_content_slices`` are raw JSON-escaped string slices belonging to
          ``Write.content`` ready to emit immediately as ``input_json_delta``.
        - ``just_closed_content`` is True on the exact call where the closing quote of
          ``CodeContent`` arrives (caller should emit ``"}`` and close the block).
        """
        if self.aborted or self.state == "DRAINING_REST":
            return None, [], False

        if self.state == "STREAMING_CONTENT":
            return self._feed_streaming(chunk, 0, None)

        committed_target: str | None = None
        i = 0
        n = len(chunk)
        while i < n:
            ch = chunk[i]
            if self.state == "BEFORE_OBJ":
                if ch in " \t\r\n":
                    i += 1
                    continue
                if ch == "{":
                    self.state = "EXPECT_KEY_OR_END"
                    i += 1
                    continue
                self.aborted = True
                return None, [], False

            if self.state == "EXPECT_KEY_OR_END":
                if ch in " \t\r\n":
                    i += 1
                    continue
                if ch == "}":
                    self.state = "DRAINING_REST"
                    return None, [], False
                if ch == '"':
                    self._buf = ['"']
                    self._in_escape = False
                    self.state = "SCAN_KEY"
                    i += 1
                    continue
                self.aborted = True
                return None, [], False

            if self.state == "SCAN_KEY":
                self._buf.append(ch)
                if self._in_escape:
                    self._in_escape = False
                elif ch == "\\":
                    self._in_escape = True
                elif ch == '"':
                    try:
                        self._cur_key = json.loads("".join(self._buf))
                    except ValueError:
                        self.aborted = True
                        return None, [], False
                    self._buf.clear()
                    self.state = "EXPECT_COLON"
                i += 1
                continue

            if self.state == "EXPECT_COLON":
                if ch in " \t\r\n":
                    i += 1
                    continue
                if ch == ":":
                    self.state = "EXPECT_VALUE"
                    i += 1
                    continue
                self.aborted = True
                return None, [], False

            if self.state == "EXPECT_VALUE":
                if ch in " \t\r\n":
                    i += 1
                    continue
                if self._cur_key == "CodeContent":
                    if ch == '"' and self._can_commit_code_content():
                        self.committed = True
                        self.state = "STREAMING_CONTENT"
                        self._streaming_escape = False
                        committed_target = self._fields["TargetFile"]
                        return self._feed_streaming(chunk, i + 1, committed_target)
                    # CodeContent arrived before TargetFile/Overwrite=true -> fall back to hold.
                    self.aborted = True
                    return None, [], False

                if ch == '"':
                    self._buf = ['"']
                    self._in_escape = False
                    self.state = "SCAN_STR_VALUE"
                elif ch in "{[":
                    self._buf = [ch]
                    self._depth = 1
                    self._in_str = False
                    self._in_escape = False
                    self.state = "SCAN_NESTED_VALUE"
                else:
                    self._buf = [ch]
                    self.state = "SCAN_PRIMITIVE_VALUE"
                i += 1
                continue

            if self.state == "SCAN_STR_VALUE":
                self._buf.append(ch)
                if self._in_escape:
                    self._in_escape = False
                elif ch == "\\":
                    self._in_escape = True
                elif ch == '"':
                    if not self._finish_value():
                        return None, [], False
                    self.state = "EXPECT_COMMA_OR_END"
                i += 1
                continue

            if self.state == "SCAN_NESTED_VALUE":
                self._buf.append(ch)
                if self._in_str:
                    if self._in_escape:
                        self._in_escape = False
                    elif ch == "\\":
                        self._in_escape = True
                    elif ch == '"':
                        self._in_str = False
                else:
                    if ch == '"':
                        self._in_str = True
                    elif ch in "{[":
                        self._depth += 1
                    elif ch in "}]":
                        self._depth -= 1
                        if self._depth == 0:
                            if not self._finish_value():
                                return None, [], False
                            self.state = "EXPECT_COMMA_OR_END"
                i += 1
                continue

            if self.state == "SCAN_PRIMITIVE_VALUE":
                if ch in ",} \t\r\n":
                    if not self._finish_value():
                        return None, [], False
                    self.state = "EXPECT_COMMA_OR_END"
                    # Re-process delimiter ch in EXPECT_COMMA_OR_END without advancing i.
                    continue
                self._buf.append(ch)
                i += 1
                continue

            if self.state == "EXPECT_COMMA_OR_END":
                if ch in " \t\r\n":
                    i += 1
                    continue
                if ch == ",":
                    self.state = "EXPECT_KEY_OR_END"
                    i += 1
                    continue
                if ch == "}":
                    self.state = "DRAINING_REST"
                    return None, [], False
                self.aborted = True
                return None, [], False

        return None, [], False

    def _finish_value(self) -> bool:
        try:
            val = json.loads("".join(self._buf))
        except ValueError:
            self.aborted = True
            return False
        self._buf.clear()
        self._fields[self._cur_key] = val
        # Abort early if Append:true or Overwrite:false already proved Tier-3 continuation.
        if (self._cur_key == "Append" and val is True) or (self._cur_key == "Overwrite" and val is False):
            self.aborted = True
            return False
        return True

    def _feed_streaming(
        self,
        chunk: str,
        start_pos: int,
        committed_target: str | None,
    ) -> tuple[str | None, list[str], bool]:
        n = len(chunk)
        i = start_pos
        while i < n:
            ch = chunk[i]
            if self._streaming_escape:
                self._streaming_escape = False
            elif ch == "\\":
                self._streaming_escape = True
            elif ch == '"':
                # Unescaped closing quote of CodeContent!
                piece = chunk[start_pos:i]
                self.content_closed = True
                self.state = "DRAINING_REST"
                return committed_target, ([piece] if piece else []), True
            i += 1
        piece = chunk[start_pos:n]
        return committed_target, ([piece] if piece else []), False


# ── Internal Block State ────────────────────────────────────────────────────


@dataclass
class _BufferedToolBlock:
    upstream_index: int
    call_id: str
    upstream_name: str
    initial_input: Any
    # Mode: "early_start" | "hold_deciding" | "streaming_committed" | "draining_closed"
    mode: str = "hold_deciding"
    out_index: int | None = None
    json_chunks: list[str] = field(default_factory=list)
    buffered_bytes: int = 0
    overflowed: bool = False
    write_streamer: _WriteToFileStreamer | None = None


def _new_tool_call_id() -> str:
    return "toolu_ht_" + secrets.token_hex(12)


def _early_start_native_name(limits: BufferLimits, upstream_name: str) -> str | None:
    return _INVARIANT_EARLY_START.get(upstream_name) if limits.early_start_invariant_tools else None


def _codec_error_payload(reason: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": "invalid_request_error", "message": reason}}


def _non_object_input_failure(upstream_name: str) -> CodecFailure:
    return CodecFailure(f"Tool '{upstream_name}' JSON input is not an object.", upstream_name, {})


def _reverse_primary_native(active: ActiveToolMap, upstream_name: str) -> str | None:
    for native, primary in active.native_to_primary.items():
        if primary == upstream_name:
            return native
    if upstream_name == "multi_replace_file_content" and "Edit" in active.native_to_primary:
        return "Edit"
    if upstream_name == "list_dir" and "Glob" in active.native_to_primary:
        return "Glob"
    return None


def _fallback_tool_name(
    active: ActiveToolMap, upstream_name: str, policy: FailurePolicy, early_native_name: str | None,
) -> str:
    if early_native_name is not None:
        return early_native_name  # A streamed header cannot be renamed after emission.
    if policy == "fallback_native":
        return _reverse_primary_native(active, upstream_name) or upstream_name
    return upstream_name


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

        # Deferred side effects (committed to ContinuationEngine ONLY once stream commits!)
        self._turn_plans: dict[str, ContinuationPlan] = {}
        self._turn_step1_ids: dict[str, str] = {}
        self._optimistic_calls: list[OptimisticCallRecord] = []
        self._fanout_pending: list[tuple[str, str, dict[str, Any]]] = []
        self._call_origins_pending: list[tuple[str, str, dict[str, Any]]] = []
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

    def _can_commit_side_effects(self) -> bool:
        return self._gate is None or self._gate.is_committed

    def _commit_side_effects(self) -> None:
        if self._continuations is None or not self._can_commit_side_effects():
            return
        if self._fanout_pending:
            for cid, oname, oin in self._fanout_pending:
                self._continuations.record_fanout_meta(cid, oname, oin)
            self._fanout_pending.clear()
        if self._call_origins_pending:
            record_origin = getattr(self._continuations, "record_call_origin", None)
            if callable(record_origin):
                for cid, oname, oin in self._call_origins_pending:
                    record_origin(cid, oname, oin)
            self._call_origins_pending.clear()
        if self._optimistic_calls:
            self._continuations.register_optimistic_calls(self._optimistic_calls)
            self._optimistic_calls.clear()
        # A commit may precede sibling calls. Register only the complete turn.
        if self._turn_plans and self._content_finalized:
            self._continuations.register_turn_plans(
                model=self._model, plans=self._turn_plans, step1_ids=self._turn_step1_ids
            )
            self._turn_plans.clear()
            self._turn_step1_ids.clear()

    def _discard_side_effects(self, _reason: str) -> None:
        self._turn_plans.clear()
        self._turn_step1_ids.clear()
        self._optimistic_calls.clear()
        self._fanout_pending.clear()
        self._call_origins_pending.clear()
        self._release_all_buffers()

    def _alloc_index(self) -> int:
        idx = self._out_next_index
        self._out_next_index += 1
        return idx

    def _account_add_bytes(self, nbytes: int) -> None:
        self._stats.current_buffered_bytes += nbytes
        if self._stats.current_buffered_bytes > self._stats.peak_buffered_bytes:
            self._stats.peak_buffered_bytes = self._stats.current_buffered_bytes

    def _account_free_bytes(self, nbytes: int) -> None:
        if nbytes > 0:
            self._stats.current_buffered_bytes = max(0, self._stats.current_buffered_bytes - nbytes)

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
        self._account_add_bytes(nbytes)
        return []

    def _clear_post_text_thinking(self) -> None:
        self._account_free_bytes(self._post_text_thinking_bytes)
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

    def _drop_post_text_thinking(self) -> None:
        self._stats.dropped_trailing_thinking += len(self._post_text_thinking_blocks)
        self._clear_post_text_thinking()

    def _emit_chunked_json_deltas(
        self,
        out_idx: int,
        arguments: dict[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        encoded = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        step = max(1024, self._limits.emit_json_chunk_bytes)
        return [
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": out_idx,
                    "delta": {"type": "input_json_delta", "partial_json": encoded[off:off + step]},
                },
            )
            for off in range(0, len(encoded), step)
        ]

    def _emit_tool_block(
        self,
        call_id: str,
        name: str,
        arguments: dict[str, Any],
        *,
        existing_out_idx: int | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        frames: list[tuple[str, dict[str, Any]]] = []
        if existing_out_idx is not None:
            out_idx = existing_out_idx
        else:
            out_idx = self._alloc_index()
            frames.append((
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": out_idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": call_id,
                        "name": name,
                        "input": {},
                    },
                },
            ))
        frames.extend(self._emit_chunked_json_deltas(out_idx, arguments))
        frames.append(("content_block_stop", {"type": "content_block_stop", "index": out_idx}))
        return frames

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
        early_native_name = _early_start_native_name(self._limits, blk.upstream_name) if blk.out_index is not None else None
        name = _fallback_tool_name(self._active_tools, blk.upstream_name, policy, early_native_name)
        return self._emit_tool_block(blk.call_id, name, args, existing_out_idx=blk.out_index)

    def _flush_buffered_block(self, blk: _BufferedToolBlock) -> list[tuple[str, dict[str, Any]]]:
        # Already streamed live & closed on CodeContent's closing quote -> nothing left to emit!
        if blk.mode == "draining_closed":
            return []

        # Streamed mid-block but upstream stopped before closing quote -> close safely.
        if blk.mode == "streaming_committed":
            assert blk.out_index is not None
            self._stats.truncated_or_aborted_blocks += 1
            return [("content_block_stop", {"type": "content_block_stop", "index": blk.out_index})]

        # Release memory budget BEFORE translation/emission.
        self._account_free_bytes(blk.buffered_bytes)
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

        outcome = (
            self._active_tools.reverse_call(blk.upstream_name, args)
            if isinstance(args, dict) else _non_object_input_failure(blk.upstream_name)
        )

        # Dynamic Downgrade (Tier 3 -> Tier 1): if RecentReadIndex already holds the
        # valid, un-invalidated file content/range, skip the micro-loop completely!
        if isinstance(outcome, ContinuationPlan) and self._recent_reads is not None:
            downgraded = try_downgrade_plan_from_reads(outcome, self._recent_reads)
            if downgraded is not None:
                self._stats.dynamically_downgraded_calls += 1
                self._stats.translated_calls += 1
                if self._continuations is not None:
                    self._call_origins_pending.append((blk.call_id, outcome.orig_name, deepcopy(outcome.orig_input)))
                if downgraded.name == "Edit" and self._active_tools.can_continue_with_read:
                    self._optimistic_calls.append(OptimisticCallRecord(
                        call_id=blk.call_id,
                        model=self._model,
                        orig_name=outcome.orig_name,
                        orig_input=deepcopy(outcome.orig_input),
                        emitted_call=downgraded,
                    ))
                return self._emit_tool_block(
                    blk.call_id, downgraded.name, downgraded.input, existing_out_idx=blk.out_index
                )

        if isinstance(outcome, DirectCall):
            self._stats.translated_calls += 1
            if isinstance(self._active_tools, CliToolMap):
                if origin := record_cli_call_origin(blk.call_id, blk.upstream_name, args, outcome):
                    self._call_origins_pending.append(origin)
            elif outcome.name == "Edit" and self._active_tools.can_continue_with_read:
                self._optimistic_calls.append(OptimisticCallRecord(
                    call_id=blk.call_id,
                    model=self._model,
                    orig_name=blk.upstream_name,
                    orig_input=deepcopy(args),
                    emitted_call=outcome,
                ))
            return self._emit_tool_block(
                blk.call_id, outcome.name, outcome.input, existing_out_idx=blk.out_index
            )

        if isinstance(outcome, FanoutCalls):
            self._stats.fanout_parents += 1
            self._stats.fanout_children += len(outcome.calls)
            self._fanout_pending.append((blk.call_id, outcome.orig_name, deepcopy(outcome.orig_input)))
            frames: list[tuple[str, dict[str, Any]]] = []
            for sub_i, child in enumerate(outcome.calls):
                cid = fanout_child_id(blk.call_id, sub_i)
                frames.extend(self._emit_tool_block(cid, child.name, child.input))
            return frames

        if isinstance(outcome, ContinuationPlan):
            self._stats.continuation_calls += 1
            self._turn_plans[blk.call_id] = outcome
            s1_id = (
                self._continuations._allocate_step1_id(blk.call_id, set(self._turn_step1_ids.values()))
                if self._continuations is not None else step1_id(blk.call_id)
            )
            self._turn_step1_ids[blk.call_id] = s1_id
            return self._emit_tool_block(s1_id, outcome.step1.name, outcome.step1.input)

        if isinstance(outcome, PassthroughCall):
            self._stats.passthrough_blocks += 1
            return self._emit_tool_block(
                blk.call_id, outcome.name, outcome.input, existing_out_idx=blk.out_index
            )

        assert isinstance(outcome, CodecFailure)
        return self._emit_fallback(blk, outcome.reason, outcome.raw_input)

    def _handle_write_streamer_delta(
        self,
        blk: _BufferedToolBlock,
        part: str,
    ) -> list[tuple[str, dict[str, Any]]] | None:
        """Attempt mid-block early commit / live streaming for ``write_to_file``.

        Returns a list of frames if the block has committed to streaming mode,
        or ``None`` if the block should remain in standard buffered holding.
        """
        streamer = blk.write_streamer
        if streamer is None or streamer.aborted:
            return None

        committed_target, slices, just_closed = streamer.feed(part)
        if not streamer.committed:
            return None

        frames: list[tuple[str, dict[str, Any]]] = []
        if committed_target is not None:
            # Exact transition HOLD_DECIDING -> STREAMING_COMMITTED!
            # Free all held prefix chunks immediately — zero RAM held for CodeContent!
            self._account_free_bytes(blk.buffered_bytes)
            blk.buffered_bytes = 0
            blk.json_chunks.clear()
            blk.mode = "streaming_committed"
            self._stats.early_streamed_writes += 1
            self._stats.translated_calls += 1

            # Flush any held post-text thinking right before emitting Write start!
            frames.extend(self._flush_post_text_thinking())

            out_idx = self._alloc_index()
            blk.out_index = out_idx
            frames.append((
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": out_idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": blk.call_id,
                        "name": "Write",
                        "input": {},
                    },
                },
            ))
            header = f'{{"file_path":{json.dumps(committed_target, ensure_ascii=False)},"content":"'
            frames.append((
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": out_idx,
                    "delta": {"type": "input_json_delta", "partial_json": header},
                },
            ))

        assert blk.out_index is not None
        for piece in slices:
            frames.append((
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": blk.out_index,
                    "delta": {"type": "input_json_delta", "partial_json": piece},
                },
            ))

        if just_closed:
            frames.append((
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": blk.out_index,
                    "delta": {"type": "input_json_delta", "partial_json": '"}'},
                },
            ))
            frames.append(("content_block_stop", {"type": "content_block_stop", "index": blk.out_index}))
            blk.mode = "draining_closed"

        return frames

    def _register_turn_plans_once(self) -> None:
        self._commit_side_effects()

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
            if isinstance(uname, str) and (
                self._active_tools.is_mapped_upstream(uname)
                or (cli_tools is not None and uname not in cli_tools.allowed_mcp)
            ):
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
                native_name = None if cli_tools is not None else _early_start_native_name(self._limits, uname)
                if native_name is not None:
                    out_idx = self._alloc_index()
                    self._stats.early_started_tools += 1
                    self._buffered[idx] = _BufferedToolBlock(
                        upstream_index=idx,
                        call_id=call_id,
                        upstream_name=uname,
                        initial_input=init_in,
                        mode="early_start",
                        out_index=out_idx,
                    )
                    out.append((
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": out_idx,
                            "content_block": {
                                "type": "tool_use",
                                "id": call_id,
                                "name": native_name,
                                "input": {},
                            },
                        },
                    ))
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
                    mode="hold_deciding",
                    write_streamer=None,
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
                        # Already finished streaming CodeContent; drain trailing metadata at 0 bytes!
                        if blk.mode == "draining_closed":
                            return []

                        # Try mid-block live streaming for write_to_file!
                        if blk.write_streamer is not None and not blk.overflowed:
                            streamed = self._handle_write_streamer_delta(blk, part)
                            if streamed is not None:
                                if streamed:
                                    self._last_emit_at = self._clock()
                                return streamed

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
                                self._account_free_bytes(blk.buffered_bytes)
                                blk.buffered_bytes = 0
                                blk.json_chunks.clear()
                                if blk.write_streamer is not None:
                                    blk.write_streamer.aborted = True
                            else:
                                blk.json_chunks.append(part)
                                blk.buffered_bytes += nbytes
                                self._account_add_bytes(nbytes)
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
                self._register_turn_plans_once()
            out.append((event_name or "message_delta", deepcopy(event_obj)))
            self._last_emit_at = self._clock()
            return out

        if etype == "message_stop":
            out.extend(self._close_content(drop_trailing_thinking=True))
            self._register_turn_plans_once()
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
            self._drop_post_text_thinking()
            out = []
        else:
            out = self._flush_post_text_thinking()
        open_indices = [out_idx for out_idx, _ in self._passthrough_map.values()]
        if extra_open_index is not None:
            open_indices.append(extra_open_index)
        for blk in self._buffered.values():
            if blk.mode == "draining_closed":
                continue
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
