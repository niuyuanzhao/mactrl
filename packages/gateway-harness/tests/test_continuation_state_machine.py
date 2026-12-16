"""Regression tests for continuation pagination, trailing-turn parsing, persistence, ID isolation, and cache/codec invariants."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

import pytest

from mpgateway_harness.continuation import (
    ContinuationEngine,
    _DEFAULT_READ_LIMIT,
    _MAX_READ_PAGES,
    _extract_truncated_read_paths,
    _is_system_message,
    step1_id,
)
from mpgateway_harness.dynamic_tier import RecentReadIndex
from mpgateway_harness.tool_algebra import CodecFailure, ToolAlgebra
from mpgateway_harness.translator import HarnessTranslator

_TOOLS = [
    {"name": "Read", "description": "Read", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["file_path"]}},
    {"name": "Write", "description": "Write", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}}, "required": ["file_path", "content"]}},
    {"name": "Edit", "description": "Edit", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}}, "required": ["file_path", "old_string", "new_string"]}},
    {"name": "Bash", "description": "Bash", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
]


def _req(messages: list[dict]) -> dict:
    return {
        "model": "claude-sonnet",
        "max_tokens": 1024,
        "system": "You are Claude Code, Anthropic's official CLI for Claude.",
        "tools": deepcopy(_TOOLS),
        "messages": messages,
    }


def _feed_sse(flt, blocks: list[dict]) -> dict:
    events = [("message_start", {"type": "message_start", "message": {"id": "m_s", "type": "message", "role": "assistant", "model": "m", "content": []}})]
    for idx, blk in enumerate(blocks):
        events.append(("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "tool_use", "id": blk["id"], "name": blk["name"], "input": {}}}))
        events.append(("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": json.dumps(blk["input"])}}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
    events.append(("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}))
    events.append(("message_stop", {"type": "message_stop"}))
    out = []
    for name, obj in events:
        out.extend(flt.feed(name, obj))
    out.extend(flt.finish())
    by_idx: dict[int, dict] = {}
    chunks: dict[int, list[str]] = {}
    for _, obj in out:
        t = obj.get("type")
        if t == "content_block_start":
            by_idx[obj["index"]] = deepcopy(obj["content_block"])
            chunks[obj["index"]] = []
        elif t == "content_block_delta" and obj["delta"].get("type") == "input_json_delta":
            chunks[obj["index"]].append(obj["delta"]["partial_json"])
        elif t == "content_block_stop" and obj["index"] in chunks and chunks[obj["index"]]:
            by_idx[obj["index"]]["input"] = json.loads("".join(chunks[obj["index"]]))
    return {"role": "assistant", "content": [by_idx[k] for k in sorted(by_idx)]}


def test_paginated_append_and_exact_2000_line_eof_probe():
    tr = HarnessTranslator.claude_to_agy()
    path = "/repo/big.log"
    dec = tr.prepare_request(_req([{"role": "user", "content": "Append line"}]))
    fe = tr.translate_response(dec.binding, {
        "id": "m1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "ap_2000", "name": "write_to_file",
                     "input": {"TargetFile": path, "CodeContent": "tail\n", "Append": True}}],
    })
    # Page 1 returns exact _DEFAULT_READ_LIMIT (2000) lines with NO external banner -> EOF probe at offset 2001!
    p1_text = "\n".join(f"{i}→line_{i}" for i in range(1, _DEFAULT_READ_LIMIT + 1))
    hist1 = _req([
        {"role": "user", "content": "Append line"},
        {"role": "assistant", "content": fe["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": fe["content"][0]["id"], "content": p1_text}]},
    ])
    t1 = tr.prepare_request(hist1)
    assert t1.action == "intercept"
    p1_calls = t1.intercept.synthetic_message["content"]
    assert p1_calls == [{"type": "tool_use", "id": "ap_2000__p1", "name": "Read", "input": {"file_path": path, "offset": _DEFAULT_READ_LIMIT + 1}}]

    # Page 2 returns beyond-EOF empty reminder -> proves file has exactly 2000 lines -> Step 2 Edit succeeds!
    hist2 = _req([
        *hist1["messages"],
        {"role": "assistant", "content": p1_calls},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "ap_2000__p1",
                                      "content": "<system-reminder id=\"eof\">Offset exceeds file length.</system-reminder>"}]},
    ])
    t2 = tr.prepare_request(hist2)
    assert t2.action == "intercept"
    s2 = t2.intercept.synthetic_message["content"]
    assert len(s2) == 1 and s2[0]["name"] == "Edit"
    expected_old = "\n".join(f"line_{i}" for i in range(1, _DEFAULT_READ_LIMIT + 1)) + "\n"
    assert s2[0]["input"] == {"file_path": path, "old_string": expected_old, "new_string": expected_old + "tail\n"}


def test_bounded_line_scoped_edit_paginates_mid_window_and_folds():
    tr = HarnessTranslator.claude_to_agy()
    path = "/repo/mod.py"
    dec = tr.prepare_request(_req([{"role": "user", "content": "Edit lines 10..20"}]))
    fe = tr.translate_response(dec.binding, {
        "id": "m1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "sc_1", "name": "replace_file_content",
                     "input": {"TargetFile": path, "StartLine": 10, "EndLine": 20,
                               "TargetContent": "old_18", "ReplacementContent": "new_18"}}],
    })
    s1 = fe["content"][0]
    assert s1["name"] == "Read" and s1["input"]["offset"] == 8 and s1["input"]["limit"] == 15
    # Page 1 returns lines 8..14 truncated by PARTIAL view -> Page 2 requests offset=15, limit=8 (covering up to 22).
    p1 = "\n".join(f"{i}→line_{i}" for i in range(8, 15))
    hist1 = _req([
        {"role": "user", "content": "Edit lines 10..20"},
        {"role": "assistant", "content": fe["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": s1["id"], "content": p1}]},
        {"role": "system", "content": f"[Truncated: PARTIAL view — {path}: showing lines 8-14 of 50 total]"},
    ])
    t1 = tr.prepare_request(hist1)
    assert t1.action == "intercept"
    p_calls = t1.intercept.synthetic_message["content"]
    assert p_calls == [{"type": "tool_use", "id": "sc_1__p1", "name": "Read", "input": {"file_path": path, "offset": 15, "limit": 8}}]

    # Idempotent replay of Page 1 returns identical Page 2 without advancing page count.
    t1_replay = tr.prepare_request(hist1)
    assert t1_replay.action == "intercept"
    assert t1_replay.intercept.synthetic_message["content"] == p_calls

    p2 = "\n".join(f"{i}→{'old_18' if i == 18 else f'line_{i}'}" for i in range(15, 23))
    hist2 = _req([
        *hist1["messages"],
        {"role": "assistant", "content": p_calls},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "sc_1__p1", "content": p2}]},
    ])
    t2 = tr.prepare_request(hist2)
    assert t2.action == "intercept"
    s2 = t2.intercept.synthetic_message["content"]
    assert s2[0]["name"] == "Edit" and "new_18" in s2[0]["input"]["new_string"] and "old_18" in s2[0]["input"]["old_string"]


def test_max_pagination_cap_stops_cleanly_and_folds():
    tr = HarnessTranslator.claude_to_agy()
    path = "/repo/endless.log"
    dec = tr.prepare_request(_req([{"role": "user", "content": "Append"}]))
    fe = tr.translate_response(dec.binding, {
        "id": "m1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "cap1", "name": "write_to_file",
                     "input": {"TargetFile": path, "CodeContent": "x\n", "Append": True}}],
    })
    msgs = [
        {"role": "user", "content": "Append"},
        {"role": "assistant", "content": fe["content"]},
    ]
    next_id = fe["content"][0]["id"]
    for page in range(_MAX_READ_PAGES):
        line_no = page + 1
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": next_id, "content": f"{line_no}→row_{line_no}"}]})
        msgs.append({"role": "system", "content": f"[Truncated: PARTIAL view — {path}: showing lines {line_no}-{line_no} of 99999 total]"})
        turn = tr.prepare_request(_req(deepcopy(msgs)))
        if page < _MAX_READ_PAGES - 1:
            assert turn.action == "intercept"
            p_calls = turn.intercept.synthetic_message["content"]
            next_id = p_calls[0]["id"]
            msgs.append({"role": "assistant", "content": p_calls})
        else:
            # Page 16 hits _MAX_READ_PAGES -> stops paginating cleanly and folds all 16 Read turns back into 2 messages!
            assert turn.action == "forward"
            out_msgs = turn.body["messages"]
            asst_msgs = [m for m in out_msgs if m.get("role") == "assistant"]
            assert len(asst_msgs) == 1
            res = out_msgs[2]["content"][0]
            assert res["tool_use_id"] == "cap1" and res["is_error"] is True
            assert "pagination limit" in res["content"] and "truncated" in res["content"]
            assert "PARTIAL view" not in json.dumps(out_msgs)


def test_attribute_system_reminder_split_users_and_line_by_line_truncation():
    # 1. Line-by-line truncation: valid banner on line 1 + unrecognized banner on line 2 MUST still fail closed.
    paths, wc = _extract_truncated_read_paths([
        {"role": "system", "content": "[Truncated: PARTIAL view — /a.c: showing lines 1-2 of 4]\n[Truncated: omitted]"},
    ])
    assert "/a.c" in paths and wc is True
    # Reminder mentioning "partial view" in prose must NOT false-positive.
    paths2, wc2 = _extract_truncated_read_paths([
        {"role": "system", "content": "Check the partial view rendering in the preview pane."},
    ])
    assert paths2 == frozenset() and wc2 is False
    # Malformed non-string role never raises TypeError.
    assert _is_system_message({"role": ["system"], "content": "x"}) is False

    # 2. <system-reminder id="r1"> attribute tag does NOT trip user interrupt, and split consecutive user messages intercept + fold!
    tr = HarnessTranslator.claude_to_agy()
    dec = tr.prepare_request(_req([{"role": "user", "content": "Append two"}]))
    fe = tr.translate_response(dec.binding, {
        "id": "m1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [
            {"type": "tool_use", "id": "a1", "name": "write_to_file", "input": {"TargetFile": "/a.txt", "CodeContent": "x\n", "Append": True}},
            {"type": "tool_use", "id": "a2", "name": "write_to_file", "input": {"TargetFile": "/b.txt", "CodeContent": "y\n", "Append": True}},
        ],
    })
    split_hist = _req([
        {"role": "user", "content": "Append two"},
        {"role": "assistant", "content": fe["content"]},
        {"role": "system", "content": ""},  # Unchanged empty control message must survive fold!
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": fe["content"][0]["id"], "content": "1→aa"},
            {"type": "text", "text": '<system-reminder id="cc-346">Automated reminder</system-reminder>'},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": fe["content"][1]["id"], "content": "1→bb"},
        ]},
    ])
    t1 = tr.prepare_request(split_hist)
    assert t1.action == "intercept"
    s2 = t1.intercept.synthetic_message["content"]
    assert len(s2) == 2

    done_hist = _req([
        *split_hist["messages"],
        {"role": "assistant", "content": s2},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": s2[0]["id"], "content": "ok a"},
            {"type": "tool_result", "tool_use_id": s2[1]["id"], "content": "ok b"},
        ]},
    ])
    final = tr.prepare_request(done_hist)
    assert final.action == "forward"
    roles = [m["role"] for m in final.body["messages"]]
    assert roles.count("assistant") == 1
    assert any(m.get("role") == "system" and m.get("content") == "" for m in final.body["messages"])


def test_recovery_and_paginated_short_circuit_preserve_user_interrupt_text():
    tr = HarnessTranslator.claude_to_agy()
    dec = tr.prepare_request(_req([{"role": "user", "content": "Fix foo"}]))
    # Optimistic Tier-1 Edit fails unread -> triggers r1 Read -> user interrupts during r1 -> interrupt text MUST survive fold!
    fe = tr.translate_response(dec.binding, {
        "id": "m1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "rec_int", "name": "replace_file_content",
                     "input": {"TargetFile": "/x.py", "TargetContent": "foo", "ReplacementContent": "bar"}}],
    })
    h1 = _req([
        {"role": "user", "content": "Fix foo"},
        {"role": "assistant", "content": fe["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "rec_int", "is_error": True, "content": "File has not been read yet."}]},
    ])
    t1 = tr.prepare_request(h1)
    assert t1.action == "intercept"
    r1 = t1.intercept.synthetic_message["content"]
    h2 = _req([
        *h1["messages"],
        {"role": "assistant", "content": r1},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r1[0]["id"], "content": "1→foo"},
            {"type": "text", "text": "STOP! Do not edit /x.py."},
        ]},
    ])
    final = tr.prepare_request(h2)
    assert final.action == "forward"
    user_blocks = final.body["messages"][2]["content"]
    assert any(b.get("type") == "text" and "STOP! Do not edit /x.py." in b.get("text", "") for b in user_blocks)


def test_inflight_continuation_persists_across_restart_and_evicts_expired(tmp_path: Path):
    state_file = tmp_path / "agy_harness_state.json"
    path = "/repo/restart.c"
    tr1 = HarnessTranslator.claude_to_agy(state_path=state_file)
    dec = tr1.prepare_request(_req([{"role": "user", "content": "Append"}]))
    fe = tr1.translate_response(dec.binding, {
        "id": "m1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "r_surv", "name": "write_to_file",
                     "input": {"TargetFile": path, "CodeContent": "end\n", "Append": True}}],
    })
    # Restart #1: right after Step 1 emitted (before Page 1 result arrives)!
    tr2 = HarnessTranslator.claude_to_agy(state_path=state_file)
    h1 = _req([
        {"role": "user", "content": "Append"},
        {"role": "assistant", "content": fe["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": fe["content"][0]["id"], "content": "1→alpha\n2→beta"}]},
        {"role": "system", "content": f"[Truncated: PARTIAL view — {path}: showing lines 1-2 of 4 total]"},
    ])
    t1 = tr2.prepare_request(h1)
    assert t1.action == "intercept"
    p1 = t1.intercept.synthetic_message["content"]
    assert p1[0]["name"] == "Read" and p1[0]["input"] == {"file_path": path, "offset": 3}

    # Restart #2: mid-pagination (between Page 1 and Page 2)!
    tr3 = HarnessTranslator.claude_to_agy(state_path=state_file)
    h2 = _req([
        *h1["messages"],
        {"role": "assistant", "content": p1},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": p1[0]["id"], "content": "3→gamma\n4→delta"}]},
    ])
    t2 = tr3.prepare_request(h2)
    assert t2.action == "intercept"
    s2 = t2.intercept.synthetic_message["content"]
    assert s2[0]["name"] == "Edit" and s2[0]["input"]["old_string"] == "alpha\nbeta\ngamma\ndelta\n"

    # Restart #3: between Step 2 and final fold!
    tr4 = HarnessTranslator.claude_to_agy(state_path=state_file)
    h3 = _req([
        *h2["messages"],
        {"role": "assistant", "content": s2},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": s2[0]["id"], "content": "Updated"}]},
    ])
    final = tr4.prepare_request(h3)
    assert final.action == "forward"
    assert [m["role"] for m in final.body["messages"]] == ["user", "assistant", "user"]
    assert final.body["messages"][2]["content"][0]["tool_use_id"] == "r_surv"

    # Expired in-flight records (stale created_wall) are evicted on load.
    doc = json.loads(state_file.read_text(encoding="utf-8"))
    doc["pending"] = [{
        "tk": "old__s1", "m": "m",
        "pl": {"old": {"k": "write_append", "s1": {"n": "Read", "i": {"file_path": "/old"}}, "on": "write_to_file", "oi": {"TargetFile": "/old", "CodeContent": "z", "Append": True}, "m": {}}},
        "s1o": {"old__s1": "old"}, "s1c": {"old__s1": {"n": "Read", "i": {"file_path": "/old"}}},
        "ts": time.time() - 99999.0,
    }]
    state_file.write_text(json.dumps(doc), encoding="utf-8")
    eng = ContinuationEngine(state_path=state_file, pending_ttl_s=60.0)
    assert "old__s1" not in eng._id_to_pending


def test_cross_session_toolu_gemini_1_never_collides_for_planned_stream_or_recovery():
    tr = HarnessTranslator.claude_to_agy()
    dec = tr.prepare_request(_req([{"role": "user", "content": "Concurrent"}]))

    # Two concurrent sessions BOTH emit orig_id="toolu_gemini_1" on the EXACT same file path (one aggregate, one SSE)!
    fe_a = tr.translate_response(dec.binding, {
        "id": "ma", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "toolu_gemini_1", "name": "write_to_file",
                     "input": {"TargetFile": "/shared.txt", "CodeContent": "from_A\n", "Append": True}}],
    })
    flt_b = tr.create_stream_filter(dec.binding)
    fe_b = _feed_sse(flt_b, [
        {"id": "toolu_gemini_1", "name": "write_to_file",
         "input": {"TargetFile": "/shared.txt", "CodeContent": "from_B\n", "Append": True}},
    ])
    id_a = fe_a["content"][0]["id"]
    id_b = fe_b["content"][0]["id"]
    assert id_a == step1_id("toolu_gemini_1")
    assert id_b != id_a

    # Complete Session B FIRST, then Session A — neither clobbers the other!
    hb1 = _req([{"role": "user", "content": "B"}, {"role": "assistant", "content": fe_b["content"]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": id_b, "content": "1→base"}]}])
    tb1 = tr.prepare_request(hb1)
    assert tb1.action == "intercept"
    assert tb1.intercept.synthetic_message["content"][0]["input"]["new_string"] == "base\nfrom_B\n"

    ha1 = _req([{"role": "user", "content": "A"}, {"role": "assistant", "content": fe_a["content"]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": id_a, "content": "1→base"}]}])
    ta1 = tr.prepare_request(ha1)
    assert ta1.action == "intercept"
    assert ta1.intercept.synthetic_message["content"][0]["input"]["new_string"] == "base\nfrom_A\n"

    # Two concurrent optimistic Edits with identical toolu_gemini_1 on different files both recover & fold cleanly!
    opt_a = tr.translate_response(dec.binding, {
        "id": "oa", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "toolu_gemini_1", "name": "replace_file_content",
                     "input": {"TargetFile": "/a.py", "TargetContent": "old_a", "ReplacementContent": "new_a"}}],
    })
    opt_b = tr.translate_response(dec.binding, {
        "id": "ob", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "toolu_gemini_1", "name": "replace_file_content",
                     "input": {"TargetFile": "/b.py", "TargetContent": "old_b", "ReplacementContent": "new_b"}}],
    })
    for fe_opt, target, old_s, new_s in ((opt_a, "/a.py", "old_a", "new_a"), (opt_b, "/b.py", "old_b", "new_b")):
        r1_req = _req([
            {"role": "user", "content": "edit"},
            {"role": "assistant", "content": fe_opt["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_gemini_1", "is_error": True, "content": "File has not been read yet."}]},
        ])
        rt1 = tr.prepare_request(r1_req)
        assert rt1.action == "intercept"
        r1_calls = rt1.intercept.synthetic_message["content"]
        assert r1_calls[0]["input"]["file_path"] == target
        r2_req = _req([
            *r1_req["messages"],
            {"role": "assistant", "content": r1_calls},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": r1_calls[0]["id"], "content": f"1→{old_s}"}]},
        ])
        rt2 = tr.prepare_request(r2_req)
        assert rt2.action == "intercept"
        r2_calls = rt2.intercept.synthetic_message["content"]
        assert r2_calls[0]["name"] == "Edit" and r2_calls[0]["input"]["new_string"] == new_s


def test_dynamic_tier_taints_parallel_read_plus_mutation_and_write_rejects_non_bool():
    # 1. Parallel Read(f) + Edit(f) in the SAME assistant turn must NOT cache stale pre-Edit content!
    idx1 = RecentReadIndex.from_messages([
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/a.py"}},
            {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "/a.py", "old_string": "a", "new_string": "b"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r1", "content": "1→a"},
            {"type": "tool_result", "tool_use_id": "e1", "content": "ok"},
        ]},
    ])
    assert idx1.get_full_file("/a.py") is None

    # 2. Parallel read_file + edit_file (CLI names) AND Read + mutating Bash also taint!
    idx2 = RecentReadIndex.from_messages([
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r2", "name": "read_file", "input": {"Path": "/b.py"}},
            {"type": "tool_use", "id": "e2", "name": "edit_file", "input": {"Path": "/b.py", "Target": "a", "Replacement": "b"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r2", "content": "1→a"},
            {"type": "tool_result", "tool_use_id": "e2", "content": "ok"},
        ]},
    ])
    assert idx2.get_full_file("/b.py") is None

    idx3 = RecentReadIndex.from_messages([
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r3", "name": "Read", "input": {"file_path": "/c.py"}},
            {"type": "tool_use", "id": "b3", "name": "Bash", "input": {"command": "echo hi > /c.py"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r3", "content": "1→old"},
            {"type": "tool_result", "tool_use_id": "b3", "content": ""},
        ]},
    ])
    assert idx3.get_full_file("/c.py") is None

    # 3. tool_algebra._reverse_write_to_file rejects non-boolean Overwrite/Append instead of silently overwriting!
    alg = ToolAlgebra()
    _, active = alg.project_declarations(_TOOLS)
    assert isinstance(active.reverse_call("write_to_file", {"TargetFile": "/x", "CodeContent": "hi", "Overwrite": "false"}), CodecFailure)
    assert isinstance(active.reverse_call("write_to_file", {"TargetFile": "/x", "CodeContent": "hi", "Append": "true"}), CodecFailure)
    assert isinstance(active.reverse_call("write_to_file", {"TargetFile": "/x", "CodeContent": "hi", "Overwrite": 0}), CodecFailure)

    # 4. project_messages tolerates malformed non-string role without TypeError.
    projected = alg.project_messages([{"role": ["system"], "content": "ignored"}, {"role": "user", "content": "hi"}], active)
    assert len(projected) == 2
