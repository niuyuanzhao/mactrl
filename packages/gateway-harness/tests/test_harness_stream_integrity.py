"""Offline regressions for harness stream/aggregate integrity."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from mpgateway_harness import (
    ActiveToolMap,
    BufferLimits,
    CommitGatePolicy,
    HarnessTranslator,
    RecentReadIndex,
    SlotReport,
    StreamToolFilter,
    ToolAlgebra,
    TurnBinding,
    format_sse_bytes,
)
from mpgateway_harness.drift_guard import DriftVerdict


_ACTIVE = ActiveToolMap(
    {"Read": "view_file", "Write": "write_to_file", "Edit": "replace_file_content", "Agent": "invoke_subagent"},
    frozenset({"view_file", "write_to_file", "replace_file_content", "invoke_subagent"}),
    alias_upstream_to_native={"invoke_subagent": "Agent"},
)
_PATH = "/notes.txt"
_APPEND = {"TargetFile": _PATH, "CodeContent": "next", "Append": True}


def _feed(flt, event_type, **fields):
    return flt.feed(event_type, {"type": event_type, **fields})


def _start(flt, index, block):
    return _feed(flt, "content_block_start", index=index, content_block=block)


def _delta(flt, index, delta):
    return _feed(flt, "content_block_delta", index=index, delta=delta)


def _stop(flt, index):
    return _feed(flt, "content_block_stop", index=index)


def _tool(name, arguments, **metadata):
    return {"type": "tool_use", "name": name, "input": arguments, **metadata}


def _stream_tool(flt, index, tool):
    frames = _start(flt, index, {**tool, "input": {}})
    frames += _delta(flt, index, {"type": "input_json_delta", "partial_json": json.dumps(tool["input"])})
    return frames + _stop(flt, index)


def _tool_starts(frames):
    return [obj["content_block"] for name, obj in frames if name == "content_block_start"]


def _validate_sse(test, frames):
    """Validate message/block lifetimes; return starts and deltas for exact payload assertions."""
    delta_types = {
        "text_delta": {"text"}, "citations_delta": {"text"},
        "thinking_delta": {"thinking"}, "signature_delta": {"thinking"},
        "input_json_delta": {"tool_use", "server_tool_use", "mcp_tool_use"},
        "compaction_delta": {"compaction"},
    }
    starts, deltas, opened = [], [], {}
    started = trailer = terminal = False
    for name, obj in frames:
        test.assertEqual(name, obj["type"])
        test.assertFalse(terminal, f"{name} after terminal event")
        if name == "message_start":
            test.assertFalse(started, "duplicate message_start")
            started = True
        elif name.startswith("content_block_"):
            test.assertTrue(started, "content before message_start")
            test.assertFalse(trailer, "content after message_delta")
            index = obj["index"]
            test.assertIs(type(index), int)
            if name == "content_block_start":
                test.assertEqual(index, len(starts), "non-contiguous start index")
                block = obj["content_block"]
                starts.append(block)
                deltas.append([])
                opened[index] = block["type"]
            else:
                test.assertIn(index, opened, f"{name} on closed or unknown index {index}")
                if name == "content_block_stop":
                    del opened[index]
                else:
                    test.assertEqual(name, "content_block_delta")
                    delta = obj["delta"]
                    test.assertIn(delta["type"], delta_types)
                    test.assertIn(opened[index], delta_types[delta["type"]],
                                  f"{delta['type']} targets {opened[index]} at {index}")
                    deltas[index].append(delta)
        elif name in ("message_delta", "message_stop", "error"):
            test.assertFalse(opened, f"open blocks at {name}: {opened}")
            trailer = True
            terminal = name != "message_delta"
    test.assertFalse(opened, f"open blocks at EOF: {opened}")
    return starts, deltas


def _message_start(flt):
    return _feed(flt, "message_start", message={
        "id": "msg_integrity", "type": "message", "role": "assistant", "model": "test", "content": [],
    })


def _end_turn(flt):
    return (_feed(flt, "message_delta", delta={"stop_reason": "end_turn"})
            + _feed(flt, "message_stop") + flt.finish())


def _aggregate(tr, binding, *tools):
    return tr.translate_response(binding, {"type": "message", "role": "assistant", "content": list(tools)})


def _binding(reads=None):
    return TurnBinding(_ACTIVE, "test", SlotReport(), reads or RecentReadIndex(), DriftVerdict("OK"))


def _recent_reads():
    return RecentReadIndex.from_messages([
        {"role": "assistant", "content": [_tool("Read", {"file_path": _PATH}, id="toolu_read")]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_read", "content": "1→old"}]},
    ])


def _text(flt):
    return _start(flt, 2, {"type": "text", "text": "hello"}) + _stop(flt, 2)


class _OriginRecorder:
    def __init__(self):
        self.records = []
        self.optimistic = []
        self.projection_reads = 0

    def register_optimistic_calls(self, calls):
        self.optimistic.extend(calls)

    def remember_meta(self, partition, call_id, orig_name, orig_input):
        assert partition == "origins"
        self.records.append((call_id, orig_name, orig_input))

    def get_meta(self, partition, keys=None):
        if partition == "fanout":
            return {}
        self.projection_reads += 1
        return {cid: {"orig_name": name, "orig_input": args} for cid, name, args in self.records
                if keys is None or cid in keys}

    def check_intercept(self, request, *, drift_guard):
        return None

    def fold_history(self, messages):
        return messages


class StreamIntegrityTests(unittest.TestCase):
    def test_anonymous_ids_are_unique_across_streams_and_aggregates(self):
        tools = (
            _tool("view_file", {"AbsolutePath": _PATH}),
            _tool("write_to_file", {"TargetFile": _PATH, "CodeContent": "new", "Overwrite": True}),
            _tool("invoke_subagent", {"prompt": "summarize"}),
            _tool("unmapped_tool", {}),
        )
        tr = HarnessTranslator()
        binding = _binding()
        seen = set()
        for _ in range(2):
            flt = tr.create_stream_filter(binding)
            for idx, tool in enumerate(tools):
                block, = _tool_starts(_stream_tool(flt, idx, tool))
                self.assertRegex(block["id"], r"^toolu_ht_[0-9a-f]{24}$")
                seen.add(block["id"])
            for block in _aggregate(tr, binding, *tools)["content"]:
                self.assertRegex(block["id"], r"^toolu_ht_[0-9a-f]{24}$")
                seen.add(block["id"])
        self.assertEqual(len(seen), 4 * len(tools))
        self.assertTrue(all("id" not in tool for tool in tools))

    def test_open_early_tool_keeps_one_start_and_output_index(self):
        flt = StreamToolFilter(_ACTIVE)
        start = _start(flt, 17, _tool("view_file", {}))
        header, = _tool_starts(start)
        self.assertRegex(header["id"], r"^toolu_ht_[0-9a-f]{24}$")
        self.assertEqual(_delta(flt, 17, {"type": "input_json_delta", "partial_json": '{"AbsolutePath":'}), [])
        self.assertEqual(_delta(flt, 17, {"type": "input_json_delta", "partial_json": '"/notes.txt"}'}), [])
        closed = _stop(flt, 17)
        self.assertEqual([name for name, _ in closed], ["content_block_delta", "content_block_stop"])
        self.assertEqual({obj["index"] for _, obj in start + closed}, {0})
        self.assertEqual(json.loads(closed[0][1]["delta"]["partial_json"]), {"file_path": _PATH})

    def test_thinking_budget_flushes_in_wire_order_and_keeps_open_indices(self):
        flt = StreamToolFilter(_ACTIVE, limits=BufferLimits(max_post_text_thinking_bytes=420))
        _text(flt)
        thinking = {"type": "thinking", "thinking": ""}
        part = {"type": "thinking_delta", "thinking": "先想"}
        big = {"type": "thinking_delta", "thinking": "界" * 100}
        self.assertEqual(_start(flt, 10, thinking), [])
        self.assertEqual(_start(flt, 21, thinking), [])
        self.assertEqual(_delta(flt, 10, part), [])
        flushed = _delta(flt, 21, big)
        self.assertEqual([(name, obj["index"]) for name, obj in flushed], [
            ("content_block_start", 1), ("content_block_start", 2),
            ("content_block_delta", 1), ("content_block_delta", 2),
        ])
        self.assertEqual([obj["delta"] for _, obj in flushed[2:]], [part, big])
        self.assertEqual(flt.stats.current_buffered_bytes, 0)
        signature = {"type": "signature_delta", "signature": "unchanged"}
        self.assertEqual(_delta(flt, 10, signature), [
            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": signature}),
        ])
        self.assertEqual(_stop(flt, 10)[0][1]["index"], 1)
        self.assertEqual(_stop(flt, 21)[0][1]["index"], 2)
        self.assertEqual(_start(flt, 22, thinking)[0][1]["index"], 3)
        self.assertEqual(_stop(flt, 22)[0][1]["index"], 3)
        self.assertEqual(flt.stats.flushed_post_text_thinking, 2)
        self.assertEqual(flt.finish(), [])

    def test_combined_budget_flushes_thinking_when_either_kind_grows(self):
        for thinking_first in (True, False):
            with self.subTest(thinking_first=thinking_first):
                flt = StreamToolFilter(_ACTIVE, limits=BufferLimits(
                    max_total_buffered_bytes=230, max_post_text_thinking_bytes=1024,
                ))
                _text(flt)
                self.assertEqual(_start(flt, 3, _tool("write_to_file", {})), [])
                tool_delta = {"type": "input_json_delta", "partial_json": json.dumps({
                    "TargetFile": _PATH, "CodeContent": "a" * 105, "Overwrite": True,
                })}
                thinking = {"type": "thinking", "thinking": ""}
                if thinking_first:
                    self.assertEqual(_start(flt, 12, thinking), [])
                    flushed = _delta(flt, 3, tool_delta)
                else:
                    self.assertEqual(_delta(flt, 3, tool_delta), [])
                    flushed = _start(flt, 12, thinking)
                self.assertEqual(_tool_starts(flushed), [thinking])
                self.assertEqual(_stop(flt, 12)[0][1]["index"], 1)
                self.assertEqual(flt.stats.current_buffered_bytes, len(tool_delta["partial_json"]))
                self.assertEqual(_tool_starts(_stop(flt, 3))[0]["name"], "Write")
                self.assertEqual(flt.stats.codec_fallbacks, 0)
                self.assertEqual(flt.stats.current_buffered_bytes, 0)

    def test_thinking_stop_counts_toward_budget_and_does_not_leave_block_open(self):
        thinking = {"type": "redacted_thinking", "data": "redacted"}
        start_bytes = len(json.dumps({"type": "content_block_start", "index": 11, "content_block": thinking}))
        flt = StreamToolFilter(_ACTIVE, limits=BufferLimits(max_post_text_thinking_bytes=start_bytes))
        _text(flt)
        self.assertEqual(_start(flt, 11, thinking), [])
        self.assertEqual(flt.stats.current_buffered_bytes, start_bytes)
        closed = _stop(flt, 11)
        self.assertEqual([(name, obj["index"]) for name, obj in closed], [
            ("content_block_start", 1), ("content_block_stop", 1),
        ])
        self.assertEqual(flt.stats.current_buffered_bytes, 0)
        self.assertEqual(flt.finish(), [])

    def test_text_start_flushes_open_thinking_with_interleaved_tail(self):
        flt = StreamToolFilter(_ACTIVE)
        frames = _message_start(flt)
        frames += _start(flt, 0, {"type": "text", "text": "first"}) + _stop(flt, 0)
        head = {"type": "thinking_delta", "thinking": "head"}
        tail = {"type": "thinking_delta", "thinking": "tail"}
        signature = {"type": "signature_delta", "signature": "unchanged"}
        text = {"type": "text_delta", "text": "second"}
        self.assertEqual(_start(flt, 1, {"type": "thinking", "thinking": ""}), [])
        self.assertEqual(_delta(flt, 1, head), [])
        frames += _start(flt, 2, {"type": "text", "text": ""})
        frames += _delta(flt, 1, tail) + _delta(flt, 2, text)
        frames += _delta(flt, 1, signature) + _stop(flt, 1) + _stop(flt, 2)
        frames += _end_turn(flt)
        starts, deltas = _validate_sse(self, frames)
        self.assertEqual([block["type"] for block in starts], ["text", "thinking", "text"])
        self.assertEqual(deltas, [[], [head, tail, signature], [text]])

    def test_tool_start_flushes_open_thinking_without_stealing_its_tail(self):
        for name in ("view_file", "write_to_file", "invoke_subagent", "other"):
            with self.subTest(name=name):
                flt = StreamToolFilter(_ACTIVE)
                frames = _message_start(flt) + _text(flt)
                head = {"type": "thinking_delta", "thinking": "checking"}
                sig = {"type": "signature_delta", "signature": "sig"}
                args = {
                    "view_file": {"AbsolutePath": _PATH},
                    "write_to_file": {"TargetFile": _PATH, "Overwrite": True, "CodeContent": "new"},
                }.get(name, {"prompt": "summarize"})
                expected_name, expected_args = {
                    "view_file": ("Read", {"file_path": _PATH}),
                    "write_to_file": ("Write", {"file_path": _PATH, "content": "new"}),
                    "invoke_subagent": ("Agent", args),
                }.get(name, (name, args))
                self.assertEqual(_start(flt, 7, {"type": "thinking", "thinking": ""}), [])
                self.assertEqual(_delta(flt, 7, head), [])
                frames += _start(flt, 11, _tool(name, {}, id="toolu_open"))
                raw = json.dumps(args)
                frames += _delta(flt, 11, {"type": "input_json_delta", "partial_json": raw[:8]})
                frames += _delta(flt, 7, sig)
                frames += _delta(flt, 11, {"type": "input_json_delta", "partial_json": raw[8:]})
                frames += _stop(flt, 11) + _stop(flt, 7)
                frames += _feed(flt, "message_delta", delta={"stop_reason": "tool_use"})
                frames += _feed(flt, "message_stop") + flt.finish()
                starts, deltas = _validate_sse(self, frames)
                self.assertEqual([blk["type"] for blk in starts], ["text", "thinking", "tool_use"])
                self.assertEqual(deltas[1], [head, sig])
                self.assertEqual(starts[2]["name"], expected_name)
                self.assertEqual(json.loads("".join(d["partial_json"] for d in deltas[2])), expected_args)

    def test_terminal_frames_close_open_thinking_with_or_without_budget_flush(self):
        for terminal in ("message_delta", "message_stop", "eof"):
            for forced in (True, False):
                with self.subTest(terminal=terminal, forced=forced):
                    flt = StreamToolFilter(_ACTIVE, limits=BufferLimits(max_post_text_thinking_bytes=256))
                    frames = _message_start(flt) + _text(flt)
                    thinking = {"type": "thinking_delta", "thinking": "界" * (100 if forced else 1)}
                    self.assertEqual(_start(flt, 19, {"type": "thinking", "thinking": ""}), [])
                    body = _delta(flt, 19, thinking)
                    self.assertEqual(bool(body), forced, "fixture must exercise held and flushed states")
                    frames += body
                    if terminal == "message_delta":
                        frames += _feed(flt, terminal, delta={"stop_reason": "end_turn"})
                        # No content, whether a late stop or a new start, belongs after the trailer.
                        frames += _stop(flt, 19) + _start(flt, 27, {"type": "text", "text": "late"})
                    if terminal != "eof":
                        frames += _feed(flt, "message_stop")
                    frames += flt.finish()
                    starts, deltas = _validate_sse(self, frames)
                    self.assertEqual([blk["type"] for blk in starts], ["text", "thinking"])
                    self.assertEqual(deltas[1], [thinking])
                    self.assertEqual(flt.stats.current_buffered_bytes, 0)
                    self.assertEqual(flt.finish(), [])

    def test_direct_message_stop_closes_started_tools_but_does_not_emit_unfinished_held_tool(self):
        flt = StreamToolFilter(_ACTIVE)
        frames = _message_start(flt)
        frames += _start(flt, 6, {"type": "text", "text": "open"})
        frames += _start(flt, 17, _tool("view_file", {}, id="toolu_early"))
        frames += _start(flt, 22, _tool("write_to_file", {}, id="toolu_held"))
        frames += _delta(flt, 17, {"type": "input_json_delta", "partial_json": '{"AbsolutePath":'})
        frames += _delta(flt, 22, {"type": "input_json_delta", "partial_json": '{"TargetFile":'})
        frames += _feed(flt, "message_stop") + flt.finish()
        starts, deltas = _validate_sse(self, frames)
        self.assertEqual([blk.get("name", blk["type"]) for blk in starts], ["text", "Read"])
        self.assertEqual(deltas, [[], []])
        self.assertEqual(flt.stats.truncated_or_aborted_blocks, 2)
        self.assertEqual(flt.stats.current_buffered_bytes, 0)

    def test_closed_trailing_thinking_drops_only_at_clean_end_turn(self):
        for reason in ("end_turn", "max_tokens"):
            with self.subTest(reason=reason):
                flt = StreamToolFilter(_ACTIVE)
                frames = _message_start(flt) + _text(flt)
                thinking = {"type": "redacted_thinking", "data": "redacted"}
                frames += _start(flt, 9, thinking) + _stop(flt, 9)
                frames += _feed(flt, "message_delta", delta={"stop_reason": reason})
                frames += _feed(flt, "message_stop") + flt.finish()
                starts, _ = _validate_sse(self, frames)
                self.assertEqual(starts, [{"type": "text", "text": "hello"}]
                                 + ([] if reason == "end_turn" else [thinking]))
                self.assertEqual(flt.stats.dropped_trailing_thinking, int(reason == "end_turn"))

    def test_unowned_and_wrong_type_frames_never_use_downstream_index_as_fallback(self):
        flt = StreamToolFilter(_ACTIVE)
        frames = _message_start(flt)
        frames += _start(flt, 1, {"type": "text", "text": "first"}) + _stop(flt, 1)
        frames += _start(flt, 10, {"type": "text", "text": ""})
        # Upstream 1 is closed, but downstream 1 is legitimately open for upstream 10.
        frames += _delta(flt, 1, {"type": "text_delta", "text": "wrong owner"}) + _stop(flt, 1)
        frames += _start(flt, 10, {"type": "thinking", "thinking": "duplicate start"})
        frames += _delta(flt, 10, {"type": "thinking_delta", "thinking": "wrong type"})
        text = {"type": "text_delta", "text": "right owner"}
        frames += _delta(flt, 10, text) + _stop(flt, 10) + _end_turn(flt)
        _, deltas = _validate_sse(self, frames)
        self.assertEqual(deltas, [[], [text]])

    def test_error_closes_open_blocks_and_is_terminal(self):
        for cause in ("upstream_held", "upstream_open", "codec_open"):
            with self.subTest(cause=cause):
                flt = StreamToolFilter(_ACTIVE, limits=BufferLimits(failure_policy="error_event"))
                frames = _message_start(flt) + _text(flt)
                frames += _start(flt, 7, {"type": "thinking", "thinking": ""})
                thinking = {"type": "thinking_delta", "thinking": "keep this"}
                frames += _delta(flt, 7, thinking)
                if cause != "upstream_held":
                    frames += _start(flt, 11, _tool("view_file", {}, id="toolu_unfinished"))
                    frames += _delta(flt, 11, {"type": "input_json_delta", "partial_json": "{"})
                if cause == "codec_open":
                    frames += _stop(flt, 11)
                else:
                    frames += _feed(flt, "error", error={"type": "overloaded_error", "message": "test"})
                frames += _stop(flt, 7) + _stop(flt, 11) + _end_turn(flt)
                starts, deltas = _validate_sse(self, frames)
                self.assertEqual([blk["type"] for blk in starts],
                                 ["text", "thinking"] + ([] if cause == "upstream_held" else ["tool_use"]))
                self.assertEqual(deltas[1], [thinking])
                self.assertEqual(frames[-1][0], "error")
                self.assertEqual(flt.stats.current_buffered_bytes, 0)

    def test_write_rejects_malformed_json_after_complete_object(self):
        flt = StreamToolFilter(_ACTIVE, limits=BufferLimits(
            early_stream_write_content=True, failure_policy="error_event", keepalive_interval_s=0,
        ))
        self.assertEqual(_start(flt, 0, _tool("write_to_file", {})), [])
        for part in ('{"TargetFile":"/notes.txt","Overwrite":true,"CodeContent":"new"}', " trailing"):
            self.assertEqual(_delta(flt, 0, {"type": "input_json_delta", "partial_json": part}), [])
        frames = _stop(flt, 0)
        self.assertEqual([name for name, _ in frames], ["error"])
        self.assertIn("Malformed JSON", frames[0][1]["error"]["message"])
        self.assertEqual(flt.stats.early_streamed_writes, 0)

    def test_error_does_not_commit_closures_in_a_pending_gate(self):
        now = [0.0]
        flt = StreamToolFilter(_ACTIVE, clock=lambda: now[0], commit_gate_policy=CommitGatePolicy(max_hold_ms=100))
        self.assertEqual(_message_start(flt), [])
        self.assertEqual(_start(flt, 0, {"type": "text", "text": "partial"}), [])
        now[0] = 0.2  # The next normal event would force commit before the error is inspected.
        self.assertEqual(_feed(flt, "error", error={"type": "overloaded_error", "message": "test"}), [])
        self.assertEqual(flt.commit_gate.state, "ABORTED")
        self.assertEqual(flt.finish(), [])

    def test_stream_downgrade_records_original_call_only_on_commit(self):
        for approve in (True, False):
            with self.subTest(approve=approve):
                origins = _OriginRecorder()
                tr = HarnessTranslator(continuations=origins)
                flt = tr.create_stream_filter(_binding(_recent_reads()), commit_gate_policy=CommitGatePolicy(
                    require_external_approval=True,
                ))
                self.assertEqual(_stream_tool(flt, 0, _tool("write_to_file", _APPEND)), [])
                self.assertEqual(flt.stats.dynamically_downgraded_calls, 1)
                self.assertEqual(origins.records, [])
                if approve:
                    block, = _tool_starts(flt.approve_commit())
                    self.assertEqual(block["name"], "Edit")
                    self.assertRegex(block["id"], r"^toolu_ht_[0-9a-f]{24}$")
                    self.assertEqual(origins.records, [(block["id"], "write_to_file", _APPEND)])
                else:
                    self.assertTrue(flt.abort())
                    self.assertEqual(flt.approve_commit(), [])
                    self.assertEqual(origins.records, [])
                    self.assertEqual(origins.optimistic, [])
                before_finish = list(origins.records)
                flt.finish()
                self.assertEqual(origins.records, before_finish)

    def test_aggregate_downgrade_records_original_call(self):
        origins = _OriginRecorder()
        tr = HarnessTranslator(continuations=origins)
        out = _aggregate(tr, _binding(_recent_reads()), _tool("write_to_file", _APPEND, id="toolu_append"))
        self.assertEqual(out["content"], [
            _tool("Edit", {"file_path": _PATH, "old_string": "old\n", "new_string": "old\nnext"}, id="toolu_append"),
        ])
        self.assertEqual(origins.records, [("toolu_append", "write_to_file", _APPEND)])
        self.assertIsNot(origins.records[0][2], _APPEND)

    def test_prepare_request_passes_origins_only_to_supported_projection(self):
        class ModernAlgebra(ToolAlgebra):
            def project_messages(self, messages, active, *, fanout_meta, call_origins):
                self.seen_origins = call_origins
                return messages

        class LegacyAlgebra(ToolAlgebra):
            def project_messages(self, messages, active, *, fanout_meta):
                return messages

        origins = _OriginRecorder()
        origins.remember_meta("origins", "toolu_append", "write_to_file", _APPEND)
        modern = ModernAlgebra()
        messages = [{"role": "user", "content": "hi"}]
        for algebra in (LegacyAlgebra(), modern):
            tr = HarnessTranslator(tool_algebra=algebra, continuations=origins)
            decision = tr.prepare_request({"messages": messages})
            self.assertEqual(decision.body["messages"], messages)
        self.assertEqual(origins.projection_reads, 1)
        self.assertEqual(modern.seen_origins, {"toolu_append": {"orig_name": "write_to_file", "orig_input": _APPEND}})

    def test_next_turn_restores_original_call_with_result_link_unchanged(self):
        tr = HarnessTranslator()
        binding = _binding(_recent_reads())
        native_call, = _aggregate(tr, binding, _tool("write_to_file", _APPEND))["content"]
        call_id = native_call["id"]
        result = {"type": "tool_result", "tool_use_id": call_id, "content": "ok"}
        decision = tr.prepare_request({"messages": [
            {"role": "assistant", "content": [native_call]},
            {"role": "user", "content": [result]},
        ]})
        self.assertEqual(decision.action, "forward")
        self.assertEqual(decision.body["messages"], [
            {"role": "assistant", "content": [_tool("write_to_file", _APPEND, id=call_id)]},
            {"role": "user", "content": [result]},
        ])

    def test_failure_policy_matches_stream_for_early_and_held_tools(self):
        for policy in ("fallback_native", "passthrough_raw", "error_event"):
            for early in (True, False):
                for native, upstream, raw_input in (
                    ("Read", "view_file", {"StartLine": 3}),
                    ("Write", "write_to_file", {"CodeContent": "new"}),
                    ("Write", "write_to_file", ["not an object"]),
                ):
                    with self.subTest(policy=policy, early=early, upstream=upstream, raw_input=raw_input):
                        tr = HarnessTranslator(buffer_limits=BufferLimits(
                            failure_policy=policy, early_start_invariant_tools=early,
                        ))
                        binding = _binding()
                        tool = _tool(upstream, raw_input, id="toolu_invalid")
                        frames = _stream_tool(tr.create_stream_filter(binding), 0, tool)
                        start_input_filter = tr.create_stream_filter(binding)
                        self.assertEqual(_start(start_input_filter, 0, tool) + _stop(start_input_filter, 0), frames)
                        agg = _aggregate(tr, binding, tool)
                        if policy == "error_event":
                            error, = [obj for name, obj in frames if name == "error"]
                            self.assertEqual(agg, error)
                            self.assertEqual(error["error"]["type"], "invalid_request_error")
                            self.assertTrue(error["error"]["message"])
                            self.assertFalse(any(name == "content_block_delta" for name, _ in frames))
                        else:
                            start, = _tool_starts(frames)
                            args = json.loads("".join(obj["delta"]["partial_json"] for name, obj in frames
                                                      if name == "content_block_delta"))
                            expected_name = native if policy == "fallback_native" or (early and native == "Read") else upstream
                            self.assertEqual(start["name"], expected_name)
                            self.assertEqual(agg["content"], [{**start, "input": args}])
                            self.assertEqual(agg["stop_reason"], "tool_use")

    def test_aggregate_error_does_not_record_an_earlier_downgrade(self):
        origins = _OriginRecorder()
        tr = HarnessTranslator(continuations=origins, buffer_limits=BufferLimits(failure_policy="error_event"))
        out = _aggregate(tr, _binding(_recent_reads()), _tool("write_to_file", _APPEND), _tool("view_file", {}))
        self.assertEqual(out["type"], "error")
        self.assertEqual(origins.records, [])


if __name__ == "__main__":
    unittest.main()
