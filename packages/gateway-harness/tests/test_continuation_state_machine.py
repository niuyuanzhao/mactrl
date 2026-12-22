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
    assert not eng.state_snapshot()["pending"]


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


def test_persisted_v1_v2_v3_reload_and_changed_page_evidence_resets_without_stale_edit(tmp_path: Path):
    """v1/v2/v3 persisted folds reload cleanly; changed Read page evidence never replays a stale edit."""
    # 1. Reload legacy v1 fold schema (s1/s2/sc)
    v1_path = tmp_path / "v1.json"
    v1_path.write_text(json.dumps({
        "v": 1,
        "folded": {
            "c1__s1": {
                "s1": {"c1__s1": {"type": "tool_use", "id": "c1", "name": "write_to_file",
                                  "input": {"TargetFile": "/x.py", "CodeContent": "z\n", "Append": True}}},
                "s2": {"c1__s2": "c1"},
                "sc": {},
            }
        },
        "fanout": {},
    }), encoding="utf-8")
    eng_v1 = ContinuationEngine(state_path=v1_path)
    folded_v1 = eng_v1.fold_history([
        {"role": "assistant", "content": [{"type": "tool_use", "id": "c1__s1", "name": "Read", "input": {"file_path": "/x.py"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1__s1", "content": "1→a"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "c1__s2", "name": "Edit", "input": {"file_path": "/x.py", "old_string": "a\n", "new_string": "a\nz\n"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1__s2", "content": "ok"}]},
    ])
    assert len(folded_v1) == 2
    assert folded_v1[0]["content"][0]["id"] == "c1"
    assert folded_v1[1]["content"][0]["tool_use_id"] == "c1"

    # 2. Reload v2 recovery fold + fanout + origins
    v2_path = tmp_path / "v2.json"
    v2_path.write_text(json.dumps({
        "v": 2,
        "folded": {
            "rec|e1": {
                "m": "recovery",
                "a": {"e1": {"type": "tool_use", "id": "e1", "name": "replace_file_content",
                             "input": {"TargetFile": "/y.py", "TargetContent": "a", "ReplacementContent": "b"}}},
                "r": {"e1__r1": "e1"},
                "f": {"e1__r2": "e1"},
                "sc": {},
            }
        },
        "fanout": {"f1": {"orig_name": "multi_replace_file_content", "orig_input": {"TargetFile": "/y.py"}}},
        "origins": {"o1": {"orig_name": "read_file", "orig_input": {"Path": "/y.py"}}},
    }), encoding="utf-8")
    eng_v2 = ContinuationEngine(state_path=v2_path)
    assert "f1" in eng_v2.get_meta("fanout")
    assert "o1" in eng_v2.get_meta("origins")
    folded_v2 = eng_v2.fold_history([
        {"role": "assistant", "content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "/y.py", "old_string": "a", "new_string": "b"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e1", "is_error": True, "content": "File has not been read yet."}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "e1__r1", "name": "Read", "input": {"file_path": "/y.py"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e1__r1", "content": "1→a"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "e1__r2", "name": "Edit", "input": {"file_path": "/y.py", "old_string": "a", "new_string": "b"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e1__r2", "content": "ok"}]},
    ])
    assert len(folded_v2) == 2 and folded_v2[1]["content"][0]["content"] == "ok"

    # 3. Reload v3 with in-flight paginated pending turn & verify changed page evidence resets instead of replaying stale Step 2
    v3_path = tmp_path / "v3.json"
    tr = HarnessTranslator.claude_to_agy(state_path=v3_path)
    dec = tr.prepare_request(_req([{"role": "user", "content": "append large"}]))
    fe_s1 = _feed_sse(tr.create_stream_filter(dec.binding), [
        {"id": "big1", "name": "write_to_file", "input": {"TargetFile": "/big.txt", "CodeContent": "TAIL\n", "Append": True}},
    ])
    s1_id = fe_s1["content"][0]["id"]
    page1_lines = "\n".join(f"{i}→line-{i}" for i in range(1, _DEFAULT_READ_LIMIT + 1))
    req_p1 = _req([
        {"role": "user", "content": "append large"},
        {"role": "assistant", "content": fe_s1["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": s1_id, "content": page1_lines}]},
    ])
    d_p2 = tr.prepare_request(req_p1)
    assert d_p2.action == "intercept"
    p2_calls = d_p2.intercept.synthetic_message["content"]
    p2_id = p2_calls[0]["id"]
    req_p2 = _req([
        *req_p1["messages"],
        {"role": "assistant", "content": p2_calls},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": p2_id, "content": f"{_DEFAULT_READ_LIMIT + 1}→last-v1"}]},
    ])
    d_s2 = tr.prepare_request(req_p2)
    assert d_s2.action == "intercept"
    assert d_s2.intercept.synthetic_message["content"][0]["name"] == "Edit"

    # Reload from v3 snapshot on disk
    tr_reloaded = HarnessTranslator.claude_to_agy(state_path=v3_path)
    # Identical page-2 evidence replays exact Step 2
    d_replay = tr_reloaded.prepare_request(req_p2)
    assert d_replay.action == "intercept"
    assert d_replay.intercept.synthetic_message == d_s2.intercept.synthetic_message

    # Negative control: reused page-2 ID with CHANGED Read content MUST reset and MUST NOT replay stale Edit!
    req_p2_changed = deepcopy(req_p2)
    req_p2_changed["messages"][-1]["content"][0]["content"] = f"{_DEFAULT_READ_LIMIT + 1}→DIFFERENT-FILE"
    d_changed = tr_reloaded.prepare_request(req_p2_changed)
    assert d_changed.action == "forward"
    pending, = tr_reloaded.continuations.state_snapshot()["pending"]
    assert pending["tk"] == "big1__s1" and pending["s2m"] is None
    assert p2_id not in tr_reloaded.continuations._turns["pending"][1]


def test_reminder_spans_and_schema_nodes_negative_controls():
    """Verify opaque/fenced/numbered/unclosed spans and bounded schema traversal invariants."""
    from mpgateway_harness.agy_compiler import (
        compile_messages_to_agy_envelopes,
        reminder_spans,
        schema_nodes,
    )

    # 1. Reminder scanner: backtick-quoted, fenced, unclosed fence, and opaque peer tags must not be treated as outer wrappers
    mixed = (
        "```xml\n<system-reminder>in fence</system-reminder>\n```\r\n"
        "`<system-reminder>` literal `</system-reminder>`\r\n"
        "<agent-message><system-reminder>inside peer</system-reminder></agent-message>\r\n"
        "<system-reminder>live body</system-reminder>\r\n"
        "```python\n<system-reminder>after unclosed fence</system-reminder>"
    )
    spans = reminder_spans(mixed, surface="user")
    assert len(spans) == 1
    assert mixed[spans[0].body_start:spans[0].body_end] == "live body"

    # 2. Tool result with numbered cat -n lines keeps numbered <system-reminder> literal while compiling trailing outer wrapper
    numbered_result = (
        "     1→<system-reminder>literal code line</system-reminder>\n"
        "     2→return 42\n"
        "<system-reminder>\nReminder: check tests.\n</system-reminder>"
    )
    compiled = compile_messages_to_agy_envelopes([{
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "t1", "content": numbered_result}],
    }])
    out_text = compiled[0]["content"][0]["content"]
    assert "1→<system-reminder>literal code line</system-reminder>" in out_text
    assert "<SYSTEM_MESSAGE>" in out_text and "Reminder: check tests." in out_text

    # 3. schema_nodes respects depth_limit and does not traverse instance defaults/enums
    deep: dict = {"type": "object", "description": "root", "default": {"properties": {"fake": {"description": "ignored"}}}}
    cur = deep
    for i in range(5):
        nxt: dict = {"type": "object", "description": f"d{i}"}
        cur["properties"] = {"child": nxt}
        cur = nxt
    visited = [path for path, _ in schema_nodes(deep, depth_limit=2, path="root")]
    assert "root" in visited
    assert "root.properties.child" in visited
    assert "root.properties.child.properties.child" in visited
    assert all("fake" not in p for p in visited)
    assert all(p.count(".properties.") <= 2 for p in visited)


def test_tool_events_sse_framing_and_optimistic_off_policy():
    """Verify tool_events + SseFramer byte contract and aggregate enable_optimistic_recovery=False control."""
    from mpgateway_harness.continuation import format_sse_bytes, tool_events
    from mpgateway_harness.tool_algebra import DirectCall

    # Byte-exact UTF-8 chunking via shared tool_events + SseFramer
    evs = tool_events(0, "c1", DirectCall("Read", {"file_path": "/café/文件.py"}), chunk_size=7)
    raw = format_sse_bytes(evs)
    assert raw.startswith(b'event: content_block_start\ndata: {"type":"content_block_start","index":0,')
    assert b"/caf\xc3\xa9/\xe6\x96\x87\xe4\xbb\xb6.py" in raw.replace(b'"}}\n\nevent: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"', b"")
    assert raw.endswith(b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n')

    # Aggregate with enable_optimistic_recovery=False must NOT register optimistic Edit recovery
    tr_no_opt = HarnessTranslator.claude_to_agy(enable_optimistic_recovery=False)
    dec = tr_no_opt.prepare_request(_req([{"role": "user", "content": "edit"}]))
    tr_no_opt.translate_response(dec.binding, {
        "id": "m1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "e_no_opt", "name": "replace_file_content",
                     "input": {"TargetFile": "/a.py", "TargetContent": "old", "ReplacementContent": "new"}}],
    })
    assert not tr_no_opt.continuations._optimistic


def test_prepare_request_single_owned_copy_hot_path_and_no_mutation(monkeypatch):
    """prepare_request performs ONE deep copy of the request history on both Desktop and sampled CLI paths."""
    import mpgateway_harness.agy_compiler as agy_mod
    import mpgateway_harness.continuation as cont_mod
    import mpgateway_harness.tool_algebra as alg_mod
    import mpgateway_harness.translator as tr_mod

    counts = {"tr": 0, "cont": 0, "alg": 0, "agy": 0}
    real_deepcopy = deepcopy

    def _wrap(key: str):
        def _tracked(obj, memo=None):
            if isinstance(obj, list) and obj and isinstance(obj[0], dict) and "role" in obj[0]:
                counts[key] += 1
            elif isinstance(obj, dict) and isinstance(obj.get("messages"), list):
                counts[key] += 1
            return real_deepcopy(obj) if memo is None else real_deepcopy(obj, memo)
        return _tracked

    monkeypatch.setattr(tr_mod, "deepcopy", _wrap("tr"))
    monkeypatch.setattr(cont_mod, "deepcopy", _wrap("cont"))
    monkeypatch.setattr(alg_mod, "deepcopy", _wrap("alg"))
    monkeypatch.setattr(agy_mod, "deepcopy", _wrap("agy"))

    # 1. Desktop path: 1 request copy in translator; zero extra message-list copies in fold/project/compile.
    tr = HarnessTranslator.claude_to_agy()
    desktop_req = _req([
        {"role": "user", "content": "<system-reminder>keep</system-reminder>\nrun"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/x.py"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "r1", "content": "1→ok"}]},
    ])
    before_desktop = real_deepcopy(desktop_req)
    dec = tr.prepare_request(desktop_req)
    assert dec.action == "forward"
    assert desktop_req == before_desktop
    assert counts == {"tr": 1, "cont": 0, "alg": 0, "agy": 0}

    # Candidate isolation: mutating returned body does not affect a second prepare_request call.
    dec.body["messages"].append({"role": "user", "content": "mutated"})
    dec2 = tr.prepare_request(desktop_req)
    assert len(dec2.body["messages"]) == 3

    # 2. Sampled CLI path: also 1 request copy in translator; zero extra message-list copies.
    counts.update(tr=0, cont=0, alg=0, agy=0)
    cli_doc = {
        "extracted": {
            "cli_profiles": {
                "gemini": {
                    "model_match": ["gemini-"],
                    "systemInstruction": {"parts": [{"text": "<identity>\nYou are Antigravity.\n</identity>\n# Tools"}]},
                    "tools": [{"functionDeclarations": [
                        {
                            "name": "read_file",
                            "description": "Read file",
                            "parameters": {
                                "type": "object",
                                "properties": {"Path": {"type": "string"}},
                                "required": ["Path"],
                            },
                        }
                    ]}],
                }
            }
        }
    }
    cli_req = {**real_deepcopy(before_desktop), "model": "antigravity/gemini-4-neon"}
    before_cli = real_deepcopy(cli_req)
    dec_cli = tr.prepare_request(cli_req, agy_doc=cli_doc)
    assert dec_cli.action == "forward"
    assert cli_req == before_cli
    assert counts == {"tr": 1, "cont": 0, "alg": 0, "agy": 0}


def test_continuation_coalesced_writer_and_lru_meta_partitions(tmp_path: Path):
    """ContinuationEngine uses the injected core writer and retains standalone sync persistence."""
    from mpcore.cache import CoalescedWriter
    from mpgateway_harness.continuation import _write_json_snapshot_atomic

    # 1. CoalescedWriter injection via writer_factory
    state_file = tmp_path / "cont-coalesced.json"
    eng = ContinuationEngine(
        state_path=state_file,
        max_folded=2,
        writer_factory=lambda p, snap: CoalescedWriter(
            lambda _v, data: _write_json_snapshot_atomic(p, data),
            snapshot=snap,
        ),
    )
    assert eng.start() is True
    eng.remember_meta("fanout", "f1", "multi_replace_file_content", {"TargetFile": "/a.py"})
    eng.remember_meta("fanout", "f2", "multi_replace_file_content", {"TargetFile": "/b.py"})
    eng.remember_meta("fanout", "f3", "multi_replace_file_content", {"TargetFile": "/c.py"})
    eng.remember_meta("origins", "o1", "read_file", {"Path": "/a.py"})
    eng.remember_meta("origins", "o2", "read_file", {"Path": "/b.py"})
    eng.remember_meta("origins", "o3", "read_file", {"Path": "/c.py"})
    assert eng.stop(timeout=3.0) is True

    # Independent LRU partitions capped at max_folded=2 and scoped key reads work
    assert set(eng.get_meta("fanout")) == {"f2", "f3"}
    assert set(eng.get_meta("origins")) == {"o2", "o3"}
    assert set(eng.get_meta("origins", ["o2", "missing"])) == {"o2"}
    assert state_file.is_file()
    assert (state_file.stat().st_mode & 0o777) == 0o600

    reloaded = ContinuationEngine(state_path=state_file, max_folded=2)
    assert reloaded.get_meta("fanout") == eng.get_meta("fanout")
    assert reloaded.get_meta("origins") == eng.get_meta("origins")
    assert not reloaded.start()
    reloaded.remember_meta("origins", "o4", "read_file", {"Path": "/d.py"})
    assert "o4" in ContinuationEngine(state_path=state_file).get_meta("origins")
    assert reloaded.stop()


def test_route_profiles_head_tail_clip_preserves_transcript_and_declines_small_windows():
    """Row K: _compact_text_head_tail uses head_tail_clip, preserves wrapper/suffix, and strictly bounds output."""
    from mpgateway_harness.route_profiles import _compact_text_head_tail

    prefix = "HEADER CONTEXT\n"
    inner = "START " + ("x" * 2000) + " END"
    suffix = "\nSUFFIX RULES: output <block>no</block>"
    full = f"{prefix}<transcript>{inner}</transcript>{suffix}"

    # Normal transcript compaction keeps prefix, tags, head+tail, and suffix
    out = _compact_text_head_tail(full, 600)
    assert len(out) <= 600
    assert out.startswith(prefix + "<transcript>START ")
    assert out.endswith(suffix)
    assert "</transcript>" in out

    # Tight budget where prefix + suffix is large: falls back to preserving transcript tags & tail
    tight = _compact_text_head_tail(full, 120)
    assert len(tight) <= 120
    assert "<transcript>" in tight and "</transcript>" in tight

    # Ultra-small budget declines inner window cleanly and falls back to tail slice
    tiny = _compact_text_head_tail(full, 20)
    assert len(tiny) == 20 and tiny == full[-20:]
    assert _compact_text_head_tail(full, 0) == ""
