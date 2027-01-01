"""Synthetic CLI contracts exercised through the public harness turn boundary."""

from copy import deepcopy
import re

import pytest

from mpgateway_harness import (
    CommitGatePolicy,
    HarnessTranslator,
    ToolAlgebra,
    cli_codec,
    message_to_sse_events,
    step1_id,
)
from mpgateway_harness.tool_algebra import ContinuationPlan
from test_harness_stream_integrity import _tool
from test_harness_translator import _reassemble_sse, _standard_claude_tools

_PATH = "/project/example.txt"
_TARGETS = {"gemini": "gemini-3-pro", "claude": "claude-opus-4-6-thinking"}
_CORE = {"Read": "read_file", "Edit": "edit_file", "Write": "write_file", "Bash": "run_command"}


def _profile(family):
    def obj(required, **fields):
        props = {k: {"type": v} if isinstance(v, str) else v for k, v in fields.items()}
        return {"type": "OBJECT", "required": required.split(), "properties": props}

    pair = obj("Target Replacement", Target="STRING", Replacement="STRING")
    schemas = {
        "read_file": obj("Path", Path="STRING", ByteOffset="INTEGER", EndLine="INTEGER",
                         StartLine={"type": "INTEGER", "minimum": "1", "description": "First line"}),
        "write_file": obj("Path Content", Path="STRING", Content="STRING", Append="BOOLEAN", Overwrite="BOOLEAN"),
        "edit_file": obj("Path", Path="STRING", Target="STRING", Replacement="STRING",
                         Edits={"type": "ARRAY", "items": pair}),
        "run_command": obj("CommandLine toolSummary WaitMsBeforeAsync", CommandLine="STRING",
                           toolSummary="STRING", IsDaemon="BOOLEAN", WaitMsBeforeAsync="INTEGER",
                           NotificationTimeoutSeconds="INTEGER"),
        "search_web": obj("query", query="STRING", domain="STRING"),
        "manage_subagents": obj("Action", Action={"type": "STRING", "enum": ["list", "kill", "kill_all"]},
                                ConversationIds={"type": "ARRAY", "items": {"type": "STRING"}}),
        "invoke_subagent": obj("TypeName Role Prompt", TypeName="STRING", Role="STRING", Prompt="STRING"),
        "schedule": obj("Prompt", Prompt="STRING", DurationSeconds="INTEGER"),
        "run_workflow": obj("", Script="STRING", ScriptPath="STRING", Description="STRING", Args="OBJECT"),
        "manage_task": obj("Action", Action={"type": "STRING", "enum": ["list", "kill", "status", "send_input"]},
                           TaskId="STRING", Input="STRING"),
    }
    decls = [{"name": n, "description": f"{family}/{n}", "parameters": schema} for n, schema in schemas.items()]
    tags = ("identity", "guidelines", "communication_style", "cli_overrides", "user_information")
    template = "\n\n".join(f"<{s}>\n{family}/{s}\n</{s}>" for s in tags)
    return {"tools": [{"functionDeclarations": decls}], "systemInstruction": {"parts": [{"text": template}]},
            "contents": []}


def _document():
    profiles = {f: _profile(f) for f in _TARGETS}
    runtime = {"version": "1.2.3", "sha256": "a" * 64, "profiles": profiles}
    return {"extracted": {"cli_runtime": runtime}}


def _session():
    doc = _document()
    profiles = doc["extracted"]["cli_runtime"]["profiles"]
    tools = {d["name"]: d for d in _standard_claude_tools()}
    tools["Bash"]["input_schema"]["properties"]["run_in_background"] = {"type": "boolean"}
    query = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
    for name in ("WebSearch", "LocalLookup", "ListAgents"):
        schema = {"type": "object", "properties": {}} if name == "ListAgents" else deepcopy(query)
        tools[name] = {"name": name, "input_schema": schema, "description": f"Client {name}"}
    request = {
        "model": "claude-test", "max_tokens": 1000,
        "system": [{"type": "text", "text": "Preserve the fixture.", "cache_control": {"type": "ephemeral"}}],
        "tools": list(tools.values()), "messages": [{"role": "user", "content": "Check files"}],
    }
    return HarnessTranslator.claude_to_agy(agy_features=lambda: doc), profiles, request


def _prepare(tr, request, family="gemini"):
    decision = tr.prepare_request(request, target_model=_TARGETS[family])
    assert decision.action == "forward"
    return decision


def _translate(tr, binding, calls, stream, *, precommit=False):
    msg = {"id": "msg_example", "role": "assistant", "type": "message", "model": binding.model,
           "stop_reason": "tool_use", "content": calls}
    if not stream:
        return tr.translate_response(binding, msg)
    flt = tr.create_stream_filter(binding, commit_gate_policy=CommitGatePolicy(max_hold_ms=0))
    frames = flt.approve_commit() if precommit else []
    for name, event in message_to_sse_events(msg, json_chunk_size=3):
        frames.extend(flt.feed(name, event))
    frames.extend(flt.finish())
    errors = [obj for name, obj in frames if name == "error"]
    if errors:
        assert len(errors) == 1 and frames[-1][0] == "error"
        assert not any(name == "content_block_start" for name, _ in frames)
        return errors[0]
    assert frames[-1][0] == "message_stop"
    return _reassemble_sse(frames)


def _reply(request, calls, *outputs):
    results = [{"type": "tool_result", "tool_use_id": call["id"], "content": output}
               for call, output in zip(calls, outputs, strict=True)]
    return {**request, "messages": [*request["messages"], {"role": "assistant", "content": calls},
                                   {"role": "user", "content": results}]}


@pytest.mark.parametrize("family", _TARGETS)
def test_selected_template_and_sampled_schema_bypass_desktop(monkeypatch, family):
    tr, profiles, request = _session()
    request["tool_choice"] = {"type": "tool", "name": "Read"}
    read = profiles[family]["tools"][0]["functionDeclarations"][0]
    read["description"] += " revision 2"
    read["parameters"]["properties"]["StartLine"]["maximum"] = "9223372036854775807"
    before = deepcopy((profiles, request))

    def unexpected(*args, **kwargs):
        pytest.fail("CLI request reached the Desktop compiler or declaration projection")

    monkeypatch.setattr(ToolAlgebra, "project_declarations", unexpected)
    monkeypatch.setattr("mpgateway_harness.translator.compile_system_to_agy_xml", unexpected, raising=False)
    decision = _prepare(tr, request, family)
    assert _CORE.items() <= decision.binding.active_tools.native_to_primary.items()
    body = decision.body
    assert body["tool_choice"] == {"type": "tool", "name": "read_file"}
    assert f"{family}/identity" in "\n".join(block["text"] for block in body["system"])
    assert body["system"][0]["cache_control"] == request["system"][0]["cache_control"]
    tools = {t["name"]: t for t in body["tools"]}
    assert len(tools) == len(body["tools"])
    assert tools["read_file"]["description"] == read["description"]
    schema = tools["read_file"]["input_schema"]
    assert schema["required"] == ["Path"]
    assert schema["properties"] == {
        "Path": {"type": "string"}, "EndLine": {"type": "integer"},
        "StartLine": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1, "description": "First line"},
    }
    for forbidden in ("Grep", "Glob", "LocalLookup", "mcp__custom__lookup"):
        assert forbidden not in tools
    assert "mcp_custom_lookup" in tools
    assert decision.binding.active_tools.reverse_call("mcp_custom_lookup", {"query": "x"}).name == "mcp__custom__lookup"
    assert (profiles, request) == before


@pytest.mark.parametrize("stream", [False, True])
def test_mixed_calls_and_exact_history_replay(stream):
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    text = 'λ\n"quoted"\\end'
    calls = [
        _tool("read_file", {"Path": _PATH, "StartLine": 3, "EndLine": 6}, id="r"),
        _tool("write_file", {"Path": _PATH, "Content": text, "Overwrite": True}, id="w"),
        _tool("edit_file", {"Path": _PATH, "Target": "abc", "Replacement": ""}, id="e"),
        _tool("run_command", {"CommandLine": "pwd", "toolSummary": "Inspect", "WaitMsBeforeAsync": 377,
                              "IsDaemon": True}, id="b"),
        _tool("search_web", {"query": "example"}, id="s"),
        _tool("manage_subagents", {"Action": "list"}, id="l"),
        _tool("mcp_custom_lookup", {"query": "tool"}, id="mcp"),
    ]
    expected = [
        _tool("Read", {"file_path": _PATH, "offset": 3, "limit": 4}, id="r"),
        _tool("Write", {"file_path": _PATH, "content": text}, id="w"),
        _tool("Edit", {"file_path": _PATH, "old_string": "abc", "new_string": "", "replace_all": True}, id="e"),
        _tool("Bash", {"command": "pwd", "description": "Inspect", "run_in_background": True}, id="b"),
        _tool("WebSearch", {"query": "example"}, id="s"),
        _tool("ListAgents", {}, id="l"),
        _tool("mcp__custom__lookup", {"query": "tool"}, id="mcp"),
    ]
    out = _translate(tr, binding, deepcopy(calls), stream)
    assert out["content"] == expected and out["stop_reason"] == "tool_use"
    replay = _prepare(tr, _reply(request, out["content"], *(["ok"] * len(calls))))
    assert replay.body["messages"][-2]["content"] == calls
    assert [r["tool_use_id"] for r in replay.body["messages"][-1]["content"]] == [c["id"] for c in calls]


@pytest.mark.parametrize("invalid", [[{}], None, {}, ""])
def test_runtime_requires_explicitly_empty_contents(invalid):
    doc = _document()
    raw = doc["extracted"]["cli_runtime"]["profiles"]["gemini"]
    assert cli_codec.select_cli_profile(doc, _TARGETS["gemini"])
    raw["contents"] = invalid
    assert cli_codec.select_cli_profile(doc, _TARGETS["gemini"]) is None
    del raw["contents"]
    assert cli_codec.select_cli_profile(doc, _TARGETS["gemini"]) is None


@pytest.mark.parametrize("mutation, field", [("required", "scope"), ("type", "query"), ("missing", "missing")])
def test_one_broken_optional_mapping_leaves_siblings_intact(mutation, field):
    tr, profiles, request = _session()
    raw = profiles["gemini"]
    decls = raw["tools"][0]["functionDeclarations"]
    search = next(d for d in decls if d["name"] == "search_web")
    schema = search["parameters"]
    schema["properties"]["scope"] = {"type": "STRING"}
    baseline = cli_codec.check_cli_profile_drift(raw)
    assert "search_web" not in baseline
    if mutation == "required":
        schema["required"].append("scope")
    elif mutation == "type":
        schema["properties"]["query"]["type"] = "BOOLEAN"
    else:
        decls.remove(search)
    errors = cli_codec.check_cli_profile_drift(raw)
    assert errors.keys() == baseline.keys() | {"search_web"}
    assert field in errors["search_web"]
    decision = _prepare(tr, request)
    tools = {t["name"]: t for t in decision.body["tools"]}
    assert "WebSearch" not in tools and "search_web" not in tools
    assert _CORE.items() <= decision.binding.active_tools.native_to_primary.items()
    assert decision.binding.active_tools.drift["search_web"] == errors["search_web"]
    assert _prepare(tr, request, "claude").binding.active_tools.native_to_primary["WebSearch"] == "search_web"


def test_nested_edit_type_drift_names_the_bad_field():
    raw = _profile("gemini")
    edit = next(d for d in raw["tools"][0]["functionDeclarations"] if d["name"] == "edit_file")
    item = edit["parameters"]["properties"]["Edits"]["items"]
    item["properties"]["Replacement"]["type"] = "BOOLEAN"
    reason = cli_codec.check_cli_profile_drift(raw)["edit_file"]
    assert all(key in reason for key in ("Edits", "Replacement", "string", "boolean"))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name,args", [
    ("read_file", {"Path": _PATH, "StartLine": True}),
    ("read_file", {"Path": _PATH, "StartLine": 2, "EndLine": 1}),
    ("read_file", {"Path": _PATH, "ByteOffset": 42}),
    ("edit_file", {"Path": _PATH, "Target": "a"}),
    ("edit_file", {"Path": _PATH, "Edits": [{"Target": "a", "Replacement": "b"}, {"Target": "b"}]}),
    ("edit_file", {"Path": _PATH, "Target": "a", "Replacement": "b", "Edits": []}),
    ("write_file", {"Path": _PATH, "Content": "x", "Overwrite": True, "Append": True}),
    ("manage_subagents", {"Action": "kill_all"}),
    ("run_command", {"CommandLine": "pwd", "toolSummary": "Inspect", "IsDaemon": True, "WaitMsBeforeAsync": 5}),
])
def test_malformed_or_unavailable_call_fails_before_emitting_tool(stream, name, args):
    tr, _, request = _session()
    bash = next(t for t in request["tools"] if t["name"] == "Bash")
    del bash["input_schema"]["properties"]["run_in_background"]
    decision = _prepare(tr, request)
    run = next(t for t in decision.body["tools"] if t["name"] == "run_command")
    assert set(run["input_schema"]["properties"]) == {
        "CommandLine", "toolSummary", "WaitMsBeforeAsync", "NotificationTimeoutSeconds",
    }
    assert decision.binding.active_tools.is_mapped_upstream(name)
    response = _translate(tr, decision.binding, [_tool(name, args, id="invalid")], stream, precommit=True)
    assert response["type"] == "error" and response["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("flags", [{}, {"Overwrite": False}])
def test_create_does_not_overwrite_existing_file(flags, stream):
    tr, _, request = _session()
    call = _tool("write_file", {"Path": _PATH, "Content": "new", **flags}, id="create")
    out = _translate(tr, _prepare(tr, request).binding, [call], stream)
    assert out["content"] == [_tool("Read", {"file_path": _PATH}, id=step1_id("create"))]
    replay = _prepare(tr, _reply(request, out["content"], "1→existing"))
    result, = replay.body["messages"][-1]["content"]
    assert result["tool_use_id"] == "create" and result["is_error"]


@pytest.mark.parametrize("stream", [False, True])
def test_multi_edit_mixed_turn_one_atomic_change_and_fold(stream):
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    edits = [{"Target": "red", "Replacement": "blue"}, {"Target": "blue", "Replacement": "green"}]
    args = {"Path": _PATH, "Edits": edits}
    plan = binding.active_tools.reverse_call("edit_file", args)
    assert isinstance(plan, ContinuationPlan) and plan.kind == "edit_full_file"
    assert plan.orig_name == "edit_file" and plan.orig_input == args
    sibling = _tool("mcp_custom_lookup", {"query": "status"}, id="mcp_s")
    calls = [_tool("search_web", {"query": "colors"}, id="web"), _tool("edit_file", args, id="batch"), sibling]
    out = _translate(tr, binding, deepcopy(calls), stream)
    assert out["content"] == [_tool("WebSearch", {"query": "colors"}, id="web"),
                              _tool("Read", {"file_path": _PATH}, id=step1_id("batch")),
                              _tool("mcp__custom__lookup", {"query": "status"}, id="mcp_s")]
    history = _reply(request, out["content"], "found", "1→red red\n2→blue", "ready")
    turn = tr.prepare_request(history, target_model=_TARGETS["gemini"])
    assert turn.action == "intercept"
    second = turn.intercept.synthetic_message["content"]
    assert second == [_tool("Edit", {"file_path": _PATH, "old_string": "red red\nblue",
                                    "new_string": "blue blue\ngreen", "replace_all": False}, id="batch__s2")]
    replay = _prepare(tr, _reply(history, second, "updated"))
    _, assistant, user = replay.body["messages"]
    assert assistant["content"] == calls
    assert [(b["tool_use_id"], b["content"]) for b in user["content"]] == [
        ("web", "found"), ("batch", "updated"), ("mcp_s", "ready"),
    ]


@pytest.mark.parametrize("read, target", [
    ("1→ab cd", "absent"),
    ("1→ab cd", "b c"),
    ("1→ab cd\nOutput was truncated", "cd"),
    ("2→ab cd", "cd"),
])
def test_failed_multi_edit_folds_one_error_without_partial_write(read, target):
    tr, _, request = _session()
    edits = [{"Target": "ab", "Replacement": "X"}, {"Target": target, "Replacement": "Y"}]
    call = _tool("edit_file", {"Path": _PATH, "Edits": edits}, id="batch")
    out = _translate(tr, _prepare(tr, request).binding, [call], True)
    assert out["content"] == [_tool("Read", {"file_path": _PATH}, id=step1_id("batch"))]
    replay = _prepare(tr, _reply(request, out["content"], read))
    assert replay.body["messages"][-2]["content"] == [call]
    error, = replay.body["messages"][-1]["content"]
    assert error["tool_use_id"] == "batch" and error["is_error"]


def test_stream_registers_sibling_plans_together_and_revalidates_changed_read():
    tr, _, request = _session()
    edits = [{"Target": "a", "Replacement": "A"}, {"Target": "b", "Replacement": "B"}]
    calls = [_tool("edit_file", {"Path": path, "Edits": edits}, id=cid)
             for path, cid in [("/project/one", "first"), ("/project/two", "second")]]
    out = _translate(tr, _prepare(tr, request).binding, calls, True)
    assert [c["id"] for c in out["content"]] == [step1_id("first"), step1_id("second")]
    for texts, expected in [(("1→ab", "1→ba"), ["first", "second"]), (("1→ab", "1→a"), ["first"])]:
        turn = tr.prepare_request(_reply(request, out["content"], *texts), target_model=_TARGETS["gemini"])
        assert turn.action == "intercept"
        writes = turn.intercept.synthetic_message["content"]
        assert [(c["id"], c["name"]) for c in writes] == [(f"{cid}__s2", "Edit") for cid in expected]
    final = _prepare(tr, _reply(_reply(request, out["content"], *texts), writes, "updated"))
    assert final.body["messages"][-2]["content"] == calls
    first, second = final.body["messages"][-1]["content"]
    assert first["content"] == "updated" and second["is_error"]


def test_reused_id_cannot_replay_previous_read_arguments():
    tr, _, request = _session()
    call = _tool("read_file", {"Path": _PATH, "EndLine": 2}, id="reused")
    out = _translate(tr, _prepare(tr, request).binding, [call], True)
    out["content"][0]["input"] = {"file_path": "/other", "offset": 2, "limit": 4}
    replay = _prepare(tr, _reply(request, out["content"], "2→other"))
    assert replay.body["messages"][-2]["content"] == [
        _tool("read_file", {"Path": "/other", "StartLine": 2, "EndLine": 5}, id="reused"),
    ]


def test_client_name_collision_does_not_leak_unmapped_tool():
    tr, _, request = _session()
    custom = dict(request["tools"][-1], name="read_file")
    request["tools"].append(custom)
    decision = _prepare(tr, request)
    tools = decision.body["tools"]
    assert not any(t["name"] == "read_file" for t in tools)
    assert "Read" not in decision.binding.active_tools.native_to_primary
    assert "Edits" not in next(t for t in tools if t["name"] == "edit_file")["input_schema"]["properties"]


@pytest.mark.parametrize("bad_runtime", [None, {}, {"sha256": "bad", "version": "1.2.3"}])
def test_absent_runtime_keeps_legacy_path(bad_runtime):
    _, _, request = _session()
    doc = {"extracted": {"cli_runtime": bad_runtime} if bad_runtime is not None else {}}
    tr = HarnessTranslator.claude_to_agy(agy_features=lambda: doc)
    request.pop("system")
    baseline = HarnessTranslator.claude_to_agy().prepare_request(request)
    assert baseline.action == "forward"
    assert _prepare(tr, request).body == baseline.body


def test_client_with_false_only_controls_cannot_advertise_background_or_replace_all():
    tr, _, request = _session()
    tools = {t["name"]: t["input_schema"]["properties"] for t in request["tools"]}
    tools["Bash"]["run_in_background"]["enum"] = [False]
    tools["Edit"]["replace_all"]["const"] = False
    decision = _prepare(tr, request)
    names = {t["name"]: t for t in decision.body["tools"]}
    assert "Edit" not in names and "edit_file" not in names
    assert "IsDaemon" not in names["run_command"]["input_schema"]["properties"]
    active = decision.binding.active_tools
    assert active.forward_call("Read", {"file_path": "/f"}) == ("read_file", {"Path": "/f"})


@pytest.mark.parametrize("edit_flags", [{}, {"replace_all": False}, {"replace_all": True}])
@pytest.mark.parametrize("bash,summary", [
    ({"command": "git status"}, "git status"),
    ({"command": "  pwd\nls", "timeout": 750}, "pwd"),
    ({"command": "a" * 80, "description": "  "}, "a" * 60),
    ({"command": "pwd", "description": "Show path", "timeout": 7000}, "Show path"),
])
def test_cold_history_keeps_direct_bindings_and_strict_live_calls(edit_flags, bash, summary):
    tr, _, request = _session()
    edit = dict(file_path=_PATH, old_string="a", new_string="b")
    calls = [_tool("Bash", bash, id="b"), _tool("Edit", edit | edit_flags, id="e")]
    history = _reply(request, calls, "ok", "done")
    before = deepcopy(history)
    decision = _prepare(tr, history)
    assert history == before
    assert _CORE.items() <= decision.binding.active_tools.native_to_primary.items()
    command = dict(CommandLine=bash["command"], toolSummary=summary, WaitMsBeforeAsync=5000)
    change = dict(Path=_PATH, Target="a", Replacement="b")
    assert decision.body["messages"][-2]["content"] == [
        _tool("run_command", command, id="b"), _tool("edit_file", change, id="e")]
    new = _translate(tr, decision.binding, [_tool("edit_file", change, id="new")], False)
    assert new["content"] == [_tool("Edit", edit | {"replace_all": True}, id="new")]
    for bad in ({"CommandLine": "pwd"}, command | {"timeout": 1000}):
        assert _translate(tr, decision.binding, [_tool("run_command", bad, id="x")], False)["type"] == "error"


@pytest.mark.parametrize("stream", [True, False])
def test_only_write_requires_explicit_overwrite(stream):
    tr, profiles, request = _session()
    before = deepcopy(profiles)
    request["tools"] = [t for t in request["tools"] if t["name"] == "Write"]
    decision = _prepare(tr, request)
    tool, = decision.body["tools"]
    schema = tool["input_schema"]
    assert tool["name"] == "write_file" and set(schema["required"]) == {"Content", "Path", "Overwrite"}
    assert schema["properties"]["Overwrite"]["enum"] == [True]
    assert "Append" not in schema["properties"]
    args = dict(Path=_PATH, Content="new")
    for extra in ({}, {"Overwrite": False}, {"Overwrite": 1}, {"Append": True}):
        call = _tool("write_file", args | extra, id="bad")
        assert _translate(tr, decision.binding, [call], stream, precommit=True)["type"] == "error"
    call = _tool("write_file", args | {"Overwrite": True}, id="w")
    out = _translate(tr, decision.binding, [call], stream)["content"]
    assert out == [_tool("Write", dict(file_path=_PATH, content="new"), id="w")]
    assert _prepare(tr, _reply(request, out, "ok")).body["messages"][-2]["content"] == [call]
    assert profiles == before


def test_catalog_listings_neutralized_and_user_prose_preserved():
    tr, _, request = _session()
    listing = "Session helpers:\n- local-guide: Ask about Claude Code. (Tools: Read, Edit)"
    request["messages"] = [{"role": "system", "content": listing}, {"role": "user", "content": listing}]
    cc = {"extracted": {"protocols": {"runtime_listings": {
        "agent_headers": ["Session helpers:"], "agent_guides": [{"name": "local-guide"}]}}}}
    decision = tr.prepare_request(request, target_model="gemini-3-pro", claude_doc=cc)
    system, user = decision.body["messages"]
    assert "Claude Code" not in system["content"] and "(Tools: read_file, edit_file)" in system["content"]
    assert listing in user["content"] and request["messages"][0]["content"] == listing


@pytest.mark.parametrize("stream", [False, True])
def test_neon_projects_all_memory_tools_without_exposing_tool_search(tmp_path, stream):
    # This cross-package contract also runs in the monorepo; Claude's MCP
    # integration is optional when testing the gateway package standalone.
    import asyncio

    from mpgateway_harness.agy_compiler import audit_compiled_agy_request

    pytest.importorskip("mcp.server.mcpserver")
    memory_mcp = pytest.importorskip("mpclaude.memory_mcp")
    server = memory_mcp.create_memory_mcp_server(tmp_path, tmp_path, memory_mcp.Source(), transcripts=lambda: None)
    listed = asyncio.run(server.list_tools())
    args = {
        "memory_explore": {"query": "example"},
        "memory_save": {"title": "Example", "summary": "Record this example", "requires": ["project:current"]},
        "memory_except": {"entry": "mem:example", "scope": "project:current"},
        "memory_retire": {"entry": "mem:example"},
        "memory_rollback": {"target": "mem:example"},
        "skills_list": {},
        "skill_view": {"name": "example"},
        "skill_manage": {"action": "patch", "name": "example", "old_string": "old", "new_string": "new"},
        "session_search": {"query": "example"},
    }
    assert {tool.name for tool in listed} == set(args)
    tr, _, request = _session()
    request["tools"].append({
        "name": "ToolSearch", "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
    })
    # Model the observed Claude Code boundary: only tools marked alwaysLoad
    # in tools/list are sent in full here. Deferred names alone are not schemas.
    deferred = ["mcp__other__lookup"]
    candidates = {}
    for tool in listed:
        data = tool.model_dump(by_alias=True)
        name = f"mcp__memory__{tool.name}"
        if (data.get("_meta") or {}).get("anthropic/alwaysLoad") is True:
            candidates[name] = {"name": name, "input_schema": tool.input_schema, "description": tool.description}
        else:
            deferred.append(name)
    request["messages"][0]["content"] = (
        "<system-reminder>\nThe following deferred tools are available via ToolSearch. "
        "Their schemas are NOT loaded. Use ToolSearch to load them:\n"
        + "\n".join(deferred) + "\n</system-reminder>\nCheck the remembered workspace rules."
    )
    target = "antigravity/gemini-4-neon-xhigh"
    baseline = tr.prepare_request(request, target_model=target)
    decision = tr.prepare_request({**request, "tools": [*request["tools"], *candidates.values()]}, target_model=target)
    assert baseline.action == decision.action == "forward"
    active = decision.binding.active_tools
    expected = {f"mcp_memory_{name}" for name in args}
    wire = {tool["name"]: tool for tool in decision.body["tools"]}
    assert set(wire) - {tool["name"] for tool in baseline.body["tools"]} == expected
    assert decision.body["system"] == baseline.body["system"]
    assert "ToolSearch" not in wire and "mcp_other_lookup" not in wire
    assert "ToolSearch" not in decision.body["messages"][0]["content"]
    audit = audit_compiled_agy_request(decision.body, strict=True, check_user_request_tags=True)
    assert active.wire_violations(decision.body, audit.violations) == []
    for name in args:
        assert wire[f"mcp_memory_{name}"]["input_schema"] == candidates[f"mcp__memory__{name}"]["input_schema"]
    calls = [_tool(f"mcp_memory_{name}", value, id=f"toolu_{name}") for name, value in args.items()]
    assert _translate(tr, decision.binding, calls, stream)["content"] == [
        _tool(f"mcp__memory__{name}", value, id=f"toolu_{name}") for name, value in args.items()
    ]


@pytest.mark.parametrize("stream", [False, True])
def test_strict_allowlist_drops_client_only_tools_folds_history_and_maps_workflow_and_tasks(stream):
    tr, _, request = _session()
    request["tools"].extend([
        {
            "name": "ToolSearch",
            "description": "Load deferred tools for Claude Code.",
            "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        },
        {
            "name": "Skill",
            "description": "Load a skill from .claude/workflows/ obeying CLAUDE.md.",
            "input_schema": {"type": "object", "properties": {"skill": {"type": "string"}}, "required": ["skill"]},
        },
        {
            "name": "Agent",
            "description": "Launch agent",
            "input_schema": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "prompt": {"type": "string"},
                    "subagent_type": {"type": "string"},
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                },
                "required": ["description", "prompt"],
            },
        },
        {
            "name": "ScheduleWakeup",
            "description": "Schedule wakeup",
            "input_schema": {
                "type": "object",
                "properties": {
                    "delaySeconds": {"type": "number"},
                    "reason": {"type": "string"},
                    "prompt": {"type": "string"},
                },
            },
        },
        {
            "name": "Workflow",
            "description": "Run workflow",
            "input_schema": {
                "type": "object",
                "properties": {
                    "script": {"type": "string"},
                    "scriptPath": {"type": "string"},
                    "description": {"type": "string"},
                    "args": {"type": "object"},
                },
            },
        },
        {"name": "TaskList", "description": "List tasks", "input_schema": {"type": "object", "properties": {}}},
        {"name": "TaskGet", "description": "Get task", "input_schema": {"type": "object", "properties": {"taskId": {"type": "string"}}}},
        {"name": "TaskStop", "description": "Stop task", "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}}},
        {"name": "TaskCreate", "description": "Create task", "input_schema": {"type": "object", "properties": {"subject": {"type": "string"}}}},
    ])
    request["messages"] = [
        {
            "role": "user",
            "content": (
                "<system-reminder>\n"
                "The following deferred tools are available via ToolSearch. Their schemas are NOT loaded — "
                "calling them directly will fail with InputValidationError. Use ToolSearch with query "
                '"select:<name>[,<name>...]" to load tool schemas before calling them:\n'
                "mcp__kb__search_notes\n\n"
                "The following skills are available for use with the Skill tool:\n"
                "- simplify: Review changed code.\n"
                "</system-reminder>\n"
                "Run checks"
            ),
        },
        {
            "role": "assistant",
            "content": [
                _tool("ToolSearch", {"query": "select:TaskCreate"}, id="ts1"),
                _tool("TaskCreate", {"subject": "Track work"}, id="tc1"),
                _tool("Agent", {"description": "Check repo", "prompt": "Audit", "model": "opus", "effort": "high"}, id="ag1"),
                _tool("ScheduleWakeup", {"delaySeconds": 120, "reason": "wait", "prompt": "Check logs"}, id="sw1"),
                _tool("Workflow", {"script": "print(1)", "description": "Check"}, id="wf1"),
                _tool("TaskList", {}, id="tl1"),
                _tool("TaskGet", {"taskId": "42"}, id="tg1"),
                _tool("TaskStop", {"task_id": "42"}, id="tk1"),
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "ts1", "content": [{"type": "tool_reference", "tool_name": "TaskCreate"}]},
                {"type": "tool_result", "tool_use_id": "tc1", "content": "Task #42 created"},
                {"type": "tool_result", "tool_use_id": "ag1", "content": "ok"},
                {"type": "tool_result", "tool_use_id": "sw1", "content": "scheduled"},
                {"type": "tool_result", "tool_use_id": "wf1", "content": "done"},
                {"type": "tool_result", "tool_use_id": "tl1", "content": "list"},
                {"type": "tool_result", "tool_use_id": "tg1", "content": "details"},
                {"type": "tool_result", "tool_use_id": "tk1", "content": "stopped"},
            ],
        },
    ]
    decision = _prepare(tr, request)
    tools = {t["name"]: t for t in decision.body["tools"]}
    for forbidden in ("ToolSearch", "Skill", "TaskCreate", "Agent", "ScheduleWakeup", "Workflow", "TaskList", "TaskGet", "TaskStop", "Grep", "Glob"):
        assert forbidden not in tools
    for required_cli in ("invoke_subagent", "schedule", "run_workflow", "manage_task"):
        assert required_cli in tools
    assert "ToolSearch" not in decision.body["messages"][0]["content"]
    assert "Skill tool" not in decision.body["messages"][0]["content"]
    hist_names = [b["name"] for b in decision.body["messages"][1]["content"] if b["type"] == "tool_use"]
    assert hist_names == ["invoke_subagent", "schedule", "run_workflow", "manage_task", "manage_task", "manage_task"]
    hist_res_ids = [b["tool_use_id"] for b in decision.body["messages"][2]["content"] if b["type"] == "tool_result"]
    assert hist_res_ids == ["ag1", "sw1", "wf1", "tl1", "tg1", "tk1"]

    # Reverse dispatch round-trip for run_workflow & manage_task
    out = _translate(
        tr,
        decision.binding,
        [
            _tool("run_workflow", {"Script": "print(2)", "Description": "Probe"}, id="rw1"),
            _tool("manage_task", {"Action": "list"}, id="ml1"),
            _tool("manage_task", {"Action": "status", "TaskId": "9"}, id="ms1"),
            _tool("manage_task", {"Action": "kill", "TaskId": "9"}, id="mk1"),
        ],
        stream,
    )
    assert out["content"] == [
        _tool("Workflow", {"script": "print(2)", "description": "Probe"}, id="rw1"),
        _tool("TaskList", {}, id="ml1"),
        _tool("TaskGet", {"taskId": "9"}, id="ms1"),
        _tool("TaskStop", {"task_id": "9"}, id="mk1"),
    ]

    # wire_violations MUST reject any non-CLI / non-MCP tool or fabricated tag (zero backdoor!)
    dirty = deepcopy(decision.body)
    dirty["tools"].append({"name": "Grep", "description": "search", "input_schema": {"type": "object", "properties": {}}})
    viols = decision.binding.active_tools.wire_violations(dirty, [])
    assert any(v["kind"] == "non_cli_tool_on_wire:Grep" for v in viols)


@pytest.mark.parametrize("stream", [False, True])
def test_run_command_only_strips_unambiguous_foreground_hint(stream):
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    command = {"CommandLine": "pwd", "toolSummary": "Check", "WaitMsBeforeAsync": 5000}
    args = dict(command, isDaemon=False)
    out = _translate(tr, binding, [_tool("run_command", args, id="fg")], stream)
    assert out.get("content") == [_tool("Bash", {"command": "pwd", "description": "Check"}, id="fg")]
    replay = _prepare(tr, _reply(request, out["content"], "ok"))
    assert replay.body["messages"][-2]["content"] == [_tool("run_command", command, id="fg")]
    active = binding.active_tools
    for extra in ({"isDaemon": True}, {"isDaemon": 0}, {"isDaemon": "false"}, {"IsDaemon": True},
                  {"IsDaemon": False}, {"BypassSandbox": True}, {"WaitMsBeforeAsync": None}, {"unknown": False}):
        assert isinstance(active.reverse_call("run_command", dict(args, **extra)), cli_codec.CodecFailure)
    assert active.reverse_call("run_command", dict(command, IsDaemon=True)).input["run_in_background"] is True


def test_benign_cli_arg_normalization_and_diagnostic_rejection():
    tr, _, request = _session()
    bash = next(t for t in request["tools"] if t["name"] == "Bash")
    del bash["input_schema"]["properties"]["run_in_background"]
    request["tools"].append({
        "name": "Agent",
        "description": "Launch agent",
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {"type": "string"},
                "prompt": {"type": "string"},
                "subagent_type": {"type": "string"},
            },
            "required": ["description", "prompt"],
        },
    })
    binding = _prepare(tr, request).binding
    active = binding.active_tools

    # Null optionals, ByteOffset=0, integral floats, and StartLine=0 normalize cleanly.
    r1 = active.reverse_call("read_file", {"Path": _PATH, "StartLine": None, "EndLine": None, "ByteOffset": None})
    assert r1.name == "Read" and r1.input == {"file_path": _PATH}
    r2 = active.reverse_call("read_file", {"Path": _PATH, "ByteOffset": 0, "StartLine": 0, "EndLine": 20.0})
    assert r2.name == "Read" and r2.input == {"file_path": _PATH, "offset": 1, "limit": 20}
    r3 = active.reverse_call("read_file", {"Path": _PATH, "StartLine": 0, "EndLine": 0})
    assert r3.name == "Read" and r3.input == {"file_path": _PATH, "offset": 1}
    r4 = active.reverse_call("read_file", {"Path": _PATH, "StartLine": 3.0, "EndLine": 6.0, "ByteOffset": 0.0})
    assert r4.name == "Read" and r4.input == {"file_path": _PATH, "offset": 3, "limit": 4}
    rc = active.reverse_call(
        "run_command",
        {"CommandLine": "pwd", "toolSummary": "Check", "WaitMsBeforeAsync": 5000.0, "BypassSandbox": False, "IsDaemon": False},
    )
    assert rc.name == "Bash" and rc.input == {"command": "pwd", "description": "Check"}
    ag = active.reverse_call(
        "invoke_subagent",
        {"TypeName": "Explore", "Role": "Auditor", "Prompt": "Inspect", "Model": "inherit", "Workspace": "inherit"},
    )
    assert ag.name == "Agent" and ag.input == {"subagent_type": "Explore", "description": "Auditor", "prompt": "Inspect"}

    # Genuine invalid args still fail closed with payload-free diagnostic detail.
    bad_byte = active.reverse_call("read_file", {"Path": _PATH, "ByteOffset": 42})
    assert "unexpected=ByteOffset" in bad_byte.reason and _PATH not in bad_byte.reason
    bad_float = active.reverse_call("read_file", {"Path": _PATH, "StartLine": 1.5})
    assert "invalid=StartLine:float=1.5" in bad_float.reason
    bad_range = active.reverse_call("read_file", {"Path": _PATH, "StartLine": 5, "EndLine": 2})
    assert "semantic(EndLine=2,StartLine=5)" in bad_range.reason
    bad_sandbox = active.reverse_call(
        "run_command",
        {"CommandLine": "pwd", "toolSummary": "Check", "WaitMsBeforeAsync": 5000, "BypassSandbox": True},
    )
    assert "unexpected=BypassSandbox" in bad_sandbox.reason


@pytest.mark.parametrize("sys_as_list", [False, True])
def test_multi_edit_paginates_past_trailing_system_truncation_and_folds(sys_as_list):
    """Regression: trailing role=system PARTIAL view triggers paginated Read(offset=...) so large-file multi-edits SUCCEED and fold cleanly."""
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    p_small = "/project/small.c"
    p_part = "/project/partial.c"
    p_huge = "/project/huge.c"
    calls = [
        _tool("edit_file", {"Path": p_small, "Edits": [{"Target": "old_a", "Replacement": "new_a"}, {"Target": "old_b", "Replacement": "new_b"}]}, id="c_small"),
        _tool("edit_file", {"Path": p_part, "Edits": [{"Target": "foo", "Replacement": "bar"}, {"Target": "tail_old", "Replacement": "tail_new"}]}, id="c_part"),
        _tool("edit_file", {"Path": p_huge, "Edits": [{"Target": "baz", "Replacement": "qux"}]}, id="c_huge"),
    ]
    out = _translate(tr, binding, deepcopy(calls), True)
    assert [(c["name"], c["id"]) for c in out["content"]] == [
        ("Read", step1_id("c_small")),
        ("Read", step1_id("c_part")),
        ("Read", step1_id("c_huge")),
    ]

    trunc_banner = (
        f"[Truncated: PARTIAL view — {p_part}: showing lines 1-2 of 4 total (33288 tokens, cap 25000). "
        "Call Read with offset=3 limit=2 for the next page.]"
    )
    sys_text = f"{trunc_banner}\n\nHere are the existing tasks:\n#1. [in_progress] Finish audit"
    sys_msg = {
        "role": "system",
        "content": [{"type": "text", "text": sys_text}] if sys_as_list else sys_text,
    }
    step1_history = {
        **request,
        "messages": [
            *request["messages"],
            {"role": "assistant", "content": out["content"]},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": step1_id("c_small"), "content": "1→old_a\n2→old_b"},
                    {"type": "tool_result", "tool_use_id": step1_id("c_part"), "content": "1→foo\n2→rest"},
                    {"type": "tool_result", "tool_use_id": step1_id("c_huge"), "is_error": True,
                     "content": "File content (421.7KB) exceeds maximum allowed size (256KB)."},
                ],
            },
            sys_msg,
        ],
    }

    # Turn 1 intercept: automatically fetches Page 2 for p_part (offset=3) while preserving c_small & c_huge results!
    page_turn = tr.prepare_request(step1_history, target_model=_TARGETS["gemini"])
    assert page_turn.action == "intercept"
    page_calls = page_turn.intercept.synthetic_message["content"]
    assert page_calls == [
        _tool("Read", {"file_path": p_part, "offset": 3}, id="c_part__p1")
    ]

    # Turn 2 intercept: Page 2 completes p_part -> BOTH c_small AND c_part get atomic Step-2 Edits!
    page2_history = {
        **step1_history,
        "messages": [
            *step1_history["messages"],
            {"role": "assistant", "content": page_calls},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c_part__p1", "content": "3→mid\n4→tail_old"}]},
        ],
    }
    turn2 = tr.prepare_request(page2_history, target_model=_TARGETS["gemini"])
    assert turn2.action == "intercept"
    second = turn2.intercept.synthetic_message["content"]
    assert second == [
        _tool(
            "Edit",
            {"file_path": p_small, "old_string": "old_a\nold_b", "new_string": "new_a\nnew_b", "replace_all": False},
            id="c_small__s2",
        ),
        _tool(
            "Edit",
            {"file_path": p_part, "old_string": "foo\nrest\nmid\ntail_old", "new_string": "bar\nrest\nmid\ntail_new", "replace_all": False},
            id="c_part__s2",
        ),
    ]

    # Step 2 returns with another trailing role=system task reminder; all 6 messages collapse cleanly to 2!
    step2_history = {
        **page2_history,
        "messages": [
            *page2_history["messages"],
            {"role": "assistant", "content": second},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "c_small__s2", "content": "Updated small.c"},
                    {"type": "tool_result", "tool_use_id": "c_part__s2", "content": "Updated partial.c"},
                ],
            },
            {"role": "system", "content": "Here are the existing tasks:\n#1. [in_progress] Finish audit"},
        ],
    }
    replay = _prepare(tr, step2_history)
    assert replay.action == "forward"
    msgs = replay.body["messages"]
    asst_msgs = [m for m in msgs if m.get("role") == "assistant"]
    assert len(asst_msgs) == 1
    assert asst_msgs[0]["content"] == calls
    user_res_msg = next(m for m in msgs if m.get("role") == "user" and isinstance(m.get("content"), list))
    by_id = {b["tool_use_id"]: b for b in user_res_msg["content"] if b.get("type") == "tool_result"}
    assert by_id["c_small"]["content"] == "Updated small.c" and not by_id["c_small"].get("is_error")
    assert by_id["c_part"]["content"] == "Updated partial.c" and not by_id["c_part"].get("is_error")
    assert by_id["c_huge"]["is_error"] is True and "421.7KB" in by_id["c_huge"]["content"]
    import json
    all_wire = json.dumps(msgs)
    assert "__s1" not in all_wire and "__p1" not in all_wire and "__s2" not in all_wire
    assert "PARTIAL view" not in all_wire
    assert "Finish audit" in all_wire


def test_all_short_circuit_multi_edit_with_trailing_system_folds_without_looping():
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    p_part = "/project/partial.c"
    p_huge = "/project/huge.c"
    calls = [
        _tool("edit_file", {"Path": p_part, "Edits": [{"Target": "foo", "Replacement": "bar"}]}, id="c_part"),
        _tool("edit_file", {"Path": p_huge, "Edits": [{"Target": "baz", "Replacement": "qux"}]}, id="c_huge"),
    ]
    out = _translate(tr, binding, deepcopy(calls), True)
    step1_history = {
        **request,
        "messages": [
            *request["messages"],
            {"role": "assistant", "content": out["content"]},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": step1_id("c_part"), "content": "1→foo\n2→bar"},
                    {"type": "tool_result", "tool_use_id": step1_id("c_huge"), "is_error": True,
                     "content": "File content (421.7KB) exceeds maximum allowed size (256KB)."},
                ],
            },
            {
                "role": "system",
                "content": [{"type": "text", "text": f"[Truncated: PARTIAL view — {p_part}: showing lines 1-2 of 4 total]"}],
            },
        ],
    }
    # Page 2 fails with unrecognized truncation -> all short-circuit and fold cleanly without looping!
    page_turn = tr.prepare_request(step1_history, target_model=_TARGETS["gemini"])
    assert page_turn.action == "intercept"
    page_calls = page_turn.intercept.synthetic_message["content"]
    page2_fail = {
        **step1_history,
        "messages": [
            *step1_history["messages"],
            {"role": "assistant", "content": page_calls},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": page_calls[0]["id"], "content": "3→baz"}]},
            {"role": "system", "content": "[Truncated: output omitted due to token budget]"},
        ],
    }
    replay = _prepare(tr, page2_fail)
    assert replay.action == "forward"
    msgs = replay.body["messages"]
    assert [m["role"] for m in msgs][:3] == ["user", "assistant", "user"]
    assert msgs[1]["content"] == calls
    res = {b["tool_use_id"]: b for b in msgs[2]["content"]}
    assert res["c_part"]["is_error"] is True and "truncated" in res["c_part"]["content"].lower()
    assert res["c_huge"]["is_error"] is True and "421.7KB" in res["c_huge"]["content"]
    import json
    assert "PARTIAL view" not in json.dumps(msgs)


def test_unrecognized_system_truncation_banner_fails_closed():
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    call = _tool("edit_file", {"Path": _PATH, "Edits": [{"Target": "foo", "Replacement": "bar"}]}, id="c_wc")
    out = _translate(tr, binding, [call], True)
    history = {
        **request,
        "messages": [
            *request["messages"],
            {"role": "assistant", "content": out["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": step1_id("c_wc"), "content": "1→foo"}]},
            {"role": "system", "content": "[Truncated: output omitted due to token budget]"},
        ],
    }
    replay = _prepare(tr, history)
    assert replay.action == "forward"
    res = replay.body["messages"][2]["content"][0]
    assert res["tool_use_id"] == "c_wc" and res["is_error"] is True and "truncated" in res["content"].lower()


def test_large_2723_line_file_paginated_multi_edit_uses_compact_unique_window():
    """Models the exact 2723-line packages.c scenario: 2-page Read -> compact atomic Edit -> 2-message fold."""
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    big_path = "/project/packages.c"
    lines = [f"static int item_{n:04d}(void) {{ return {n} * 3 + 1; }}" for n in range(1, 2724)]
    lines[1999] = "static int target_one(void) { return OLD_VAL_ONE; }"
    lines[2005] = "static int target_two(void) { return OLD_VAL_TWO; }"
    call = _tool(
        "edit_file",
        {
            "Path": big_path,
            "Edits": [
                {"Target": "OLD_VAL_ONE", "Replacement": "NEW_VAL_ONE"},
                {"Target": "OLD_VAL_TWO", "Replacement": "NEW_VAL_TWO"},
            ],
        },
        id="c_pkg",
    )
    out = _translate(tr, binding, [call], True)
    page1_content = "\n".join(f"{i}→{lines[i - 1]}" for i in range(1, 1739))
    page2_content = "\n".join(f"{i}→{lines[i - 1]}" for i in range(1739, 2724))

    hist1 = {
        **request,
        "messages": [
            *request["messages"],
            {"role": "assistant", "content": out["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": step1_id("c_pkg"), "content": page1_content}]},
            {"role": "system", "content": f"[Truncated: PARTIAL view — {big_path}: showing lines 1-1738 of 2723 total]"},
        ],
    }
    t1 = tr.prepare_request(hist1, target_model=_TARGETS["gemini"])
    assert t1.action == "intercept"
    p1 = t1.intercept.synthetic_message["content"]
    assert p1 == [_tool("Read", {"file_path": big_path, "offset": 1739}, id="c_pkg__p1")]

    hist2 = {
        **hist1,
        "messages": [
            *hist1["messages"],
            {"role": "assistant", "content": p1},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c_pkg__p1", "content": page2_content}]},
        ],
    }
    t2 = tr.prepare_request(hist2, target_model=_TARGETS["gemini"])
    assert t2.action == "intercept"
    s2 = t2.intercept.synthetic_message["content"]
    assert len(s2) == 1 and s2[0]["name"] == "Edit"
    old_s = s2[0]["input"]["old_string"]
    new_s = s2[0]["input"]["new_string"]
    full_text = "\n".join(lines)
    # Compact unique slice instead of all 2723 lines, and applying it yields the exact multi-edit result!
    assert len(old_s) < 2000
    assert full_text.count(old_s) == 1
    assert full_text.replace(old_s, new_s, 1) == full_text.replace("OLD_VAL_ONE", "NEW_VAL_ONE").replace("OLD_VAL_TWO", "NEW_VAL_TWO")

    hist3 = {
        **hist2,
        "messages": [
            *hist2["messages"],
            {"role": "assistant", "content": s2},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": s2[0]["id"], "content": "Updated packages.c"}]},
        ],
    }
    final = _prepare(tr, hist3)
    assert final.action == "forward"
    assert [m["role"] for m in final.body["messages"]] == ["user", "assistant", "user"]
    assert final.body["messages"][1]["content"] == [call]
    assert final.body["messages"][2]["content"][0]["tool_use_id"] == "c_pkg"
    assert final.body["messages"][2]["content"][0]["content"] == "Updated packages.c"


def test_cli_origin_strips_noop_defaults_and_mcp_reserves_single_underscore_names():
    tr, _, request = _session()
    # 1. MCP normalization must preserve existing single-underscore mcp_foo_bar even when mcp__foo__bar appears first.
    req_mcp = deepcopy(request)
    req_mcp["tools"].extend([
        {"name": "mcp__foo__bar", "description": "double", "input_schema": {"type": "object", "properties": {}}},
        {"name": "mcp_foo_bar", "description": "single", "input_schema": {"type": "object", "properties": {}}},
    ])
    dec = _prepare(tr, req_mcp)
    wire_names = [t["name"] for t in dec.body["tools"]]
    assert "mcp_foo_bar" in wire_names
    assert dec.binding.active_tools.native_to_primary["mcp__foo__bar"] != "mcp_foo_bar"
    assert dec.binding.active_tools.native_to_primary["mcp__foo__bar"] in wire_names
    assert len(wire_names) == len(set(wire_names))

    # 2. record_cli_call_origin strips _NOOP_EXTRA_DEFAULTS (ByteOffset=0) so history replay passes _valid().
    out = _translate(
        tr, dec.binding,
        [_tool("read_file", {"Path": _PATH, "EndLine": 10, "ByteOffset": 0}, id="rf_noop")],
        False,
    )
    assert out["content"] == [_tool("Read", {"file_path": _PATH, "offset": 1, "limit": 10}, id="rf_noop")]
    replay_req = {
        **req_mcp,
        "messages": [
            *req_mcp["messages"],
            {"role": "assistant", "content": out["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "rf_noop", "content": "1→hi"}]},
        ],
    }
    rep = _prepare(tr, replay_req)
    asst_call = rep.body["messages"][1]["content"][0]
    assert asst_call["name"] == "read_file"
    assert asst_call["input"] == {"Path": _PATH, "EndLine": 10}


def test_cli_aggregate_rejects_undeclared_tool_matching_stream_filter():
    tr, _, request = _session()
    binding = _prepare(tr, request).binding
    bad_msg = {
        "id": "m_bad", "type": "message", "role": "assistant", "model": "m",
        "stop_reason": "tool_use",
        "content": [_tool("hallucinated_tool", {"x": 1}, id="u1")],
    }
    res = tr.translate_response(binding, bad_msg)
    assert res["type"] == "error"
    assert "hallucinated_tool" in res["error"]["message"]


_REMINDER = (
    "<subagent_reminder>\n"
    'You are running as a subagent, invoked by a caller agent (name: "parent", id: "$CALLER_ID"). '
    "You MUST use send_message to communicate all results back to the caller.\n"
    "</subagent_reminder>"
)
_HANDBACK = {
    "name": "SubagentHandback",
    "description": "Deliver your final report to your caller.",
    "input_schema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
}
_SEND = {
    "name": "SendMessage",
    "description": "Message a peer.",
    "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "message": {"type": "string"}},
                     "required": ["to", "message"]},
}


def _subagent_session(*, sampled=True, client_tools=(_HANDBACK,)):
    """A CLI runtime whose profiles carry the sampled send_message and (optionally) the sampled subagent shape."""
    tr, profiles, request = _session()
    send = {"name": "send_message", "description": "Send a message to another agent (parent, subagent, or peer).",
            "parameters": {"type": "OBJECT", "required": ["Recipient", "Message"], "properties": {
                "Message": {"type": "STRING", "minLength": "1"}, "Recipient": {"type": "STRING", "minLength": "1"}}}}
    for profile in profiles.values():
        profile["tools"][0]["functionDeclarations"].append(deepcopy(send))
    names = [fn["name"] for fn in profiles["gemini"]["tools"][0]["functionDeclarations"]]
    doc = {"extracted": {"cli_runtime": {"version": "1.2.3", "sha256": "a" * 64, "profiles": profiles}}}
    if sampled:
        # The sampled subagent set omits search_web here, standing in for the CLI's ask_question/update_steps.
        doc["extracted"]["cli_runtime"]["subagents"] = {
            family: {"reminder": _REMINDER, "functions": [n for n in names if n != "search_web"]} for family in _TARGETS
        }
    request["tools"].extend(deepcopy(list(client_tools)))
    request["metadata"] = {"user_id": "fixture-session"}
    return HarnessTranslator.claude_to_agy(agy_features=lambda: doc), request


@pytest.mark.parametrize("family", _TARGETS)
@pytest.mark.parametrize("stream", [False, True])
def test_subagent_handback_rides_sampled_send_message(stream, family):
    tr, request = _subagent_session()
    decision = _prepare(tr, request, family)
    caller = cli_codec.cli_caller_id(request)
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", caller)
    tools = {t["name"]: t for t in decision.body["tools"]}
    assert tools["send_message"]["input_schema"] == {"type": "object", "required": ["Recipient", "Message"],
        "properties": {"Message": {"type": "string", "minLength": 1}, "Recipient": {"type": "string", "minLength": 1}}}
    assert "search_web" not in tools and "SubagentHandback" not in tools and "read_file" in tools
    system = "\n".join(block["text"] for block in decision.body["system"])
    assert system.rstrip().endswith(_REMINDER.replace("$CALLER_ID", caller)) and "$CALLER_ID" not in system

    binding = decision.binding
    out = _translate(tr, binding, [
        _tool("send_message", {"Recipient": caller, "Message": "Final report"}, id="h1"),
    ], stream)
    assert out["content"] == [_tool("SubagentHandback", {"message": "Final report"}, id="h1")]
    # The client has no peers: send_message has one meaning, whatever the model put in Recipient.
    out = _translate(tr, binding, [_tool("send_message", {"Recipient": "parent", "Message": "R"}, id="h2")], stream)
    assert out["content"] == [_tool("SubagentHandback", {"message": "R"}, id="h2")]
    # Echoing the client's own name from its prose still reaches the client's tool.
    out = _translate(tr, binding, [_tool("SubagentHandback", {"message": "R"}, id="h3")], stream)
    assert out["content"] == [_tool("SubagentHandback", {"message": "R"}, id="h3")]
    assert _translate(tr, binding, [_tool("hallucinated_tool", {}, id="h4")], stream, precommit=True)["type"] == "error"

    replay = _prepare(tr, _reply(request, [_tool("SubagentHandback", {"message": "Earlier"}, id="old")], "ok"), family)
    assert replay.body["messages"][-2]["content"] == [
        _tool("send_message", {"Message": "Earlier", "Recipient": caller}, id="old")]


def test_main_session_wire_is_unchanged_by_the_subagent_sample():
    with_sample, request = _subagent_session(client_tools=())
    without_sample, _ = _subagent_session(sampled=False, client_tools=())
    assert _prepare(with_sample, deepcopy(request)).body == _prepare(without_sample, deepcopy(request)).body
    assert "send_message" not in {t["name"] for t in _prepare(with_sample, deepcopy(request)).body["tools"]}


@pytest.mark.parametrize("stream", [False, True])
def test_without_sample_wire_is_unchanged_and_declared_names_pass_through(stream):
    skill = {"name": "Skill", "description": "Load a skill.",
             "input_schema": {"type": "object", "properties": {"skill": {"type": "string"}}}}
    tr, request = _subagent_session(sampled=False, client_tools=(_HANDBACK, skill))
    decision = _prepare(tr, request)
    names = {t["name"] for t in decision.body["tools"]}
    assert not names & {"send_message", "SubagentHandback", "Skill"}
    assert "<subagent_reminder>" not in "\n".join(block["text"] for block in decision.body["system"])
    calls = [_tool("SubagentHandback", {"message": "R"}, id="a"), _tool("Skill", {"skill": "x"}, id="b")]
    assert _translate(tr, decision.binding, deepcopy(calls), stream)["content"] == calls


@pytest.mark.parametrize("stream", [False, True])
def test_role_dispatches_on_caller_beside_a_declared_primary(stream):
    tr, request = _subagent_session(client_tools=(_HANDBACK, _SEND))
    decision = _prepare(tr, request)
    caller = cli_codec.cli_caller_id(request)
    assert [t["name"] for t in decision.body["tools"]].count("send_message") == 1
    out = _translate(tr, decision.binding, [
        _tool("send_message", {"Recipient": caller, "Message": "done"}, id="c"),
        _tool("send_message", {"Recipient": "peer-7", "Message": "hi"}, id="p"),
    ], stream)
    assert out["content"] == [
        _tool("SubagentHandback", {"message": "done"}, id="c"),
        _tool("SendMessage", {"to": "peer-7", "message": "hi"}, id="p"),
    ]


def test_colliding_cli_name_is_never_a_client_passthrough():
    tr, request = _subagent_session(sampled=False, client_tools=())
    request["tools"].append(dict(request["tools"][-1], name="read_file"))
    binding = _prepare(tr, request).binding
    assert "read_file" not in binding.active_tools.client_passthrough
    assert binding.active_tools.reverse_call("read_file", {"Path": _PATH}).__class__.__name__ == "CodecFailure"


def test_cli_prose_names_tools_as_the_cli_wire_does():
    """Rewritten reminders must use CLI wire names (never Desktop-only aliases) and pass strict wire audit."""
    from mpgateway_harness import agy_compiler

    tr, request = _subagent_session(sampled=False, client_tools=())
    request["messages"] = [{"role": "user", "content": (
        "<system-reminder>\nPlan mode is active. Use the Read tool to inspect files, then call ExitPlanMode.\n"
        "### Phase 5: Call ExitPlanMode\n"
        "</system-reminder>\n<system-reminder>\nNote: /p/a.txt was read before the last conversation was summarized. "
        "Its contents are not included here; use the Read tool if you need to access it.\n</system-reminder>\n"
        "<system-reminder>\nBackground agent is still running; or send it a message with SendMessage.\n"
        "After completing your task, reply via SendMessage to the `from=` address.\n</system-reminder>\n"
        "<task-notification><task-id>t1</task-id><status>completed</status><summary>done</summary>"
        "<result>This agent's report was delivered to you as a message from \"t1\" (its SubagentHandback call). "
        "Read it there; it is not repeated here.</result></task-notification>\n"
        "Continue"
    )}]
    cli_decision = _prepare(tr, request)
    cli_text = str(cli_decision.body["messages"])
    assert "read_file tool" in cli_text
    assert "(its send_message call)" in cli_text
    assert "or send it a message with send_message" in cli_text
    assert "reply via send_message to the `from=` address" in cli_text
    assert "Phase 5: Finalize the plan" in cli_text
    assert "SubagentHandback" not in cli_text
    assert "SendMessage" not in cli_text
    assert "ExitPlanMode" not in cli_text
    for desktop in ("view_file", "exit_plan_mode", "subagent_handback"):
        assert desktop not in cli_text
    audit = agy_compiler.audit_compiled_agy_request(cli_decision.body, strict=True)
    cli_violations = cli_decision.binding.active_tools.wire_violations(cli_decision.body, audit.violations)
    assert not cli_violations, f"CLI compiled reminder failed wire audit: {cli_violations}"

    desktop_request = deepcopy(request)
    desktop_request.pop("system")
    desktop = HarnessTranslator.claude_to_agy().prepare_request(desktop_request)
    assert desktop.action == "forward"
    desktop_text = str(desktop.body["messages"])
    assert "view_file tool" in desktop_text and "exit_plan_mode" in desktop_text and "subagent_handback" in desktop_text
    desktop_audit = agy_compiler.audit_compiled_agy_request(
        {"system": agy_compiler.live_agy_coding_full(), "messages": desktop.body["messages"]},
        strict=True,
        check_tools=False,
    )
    assert desktop_audit.ok, f"Desktop compiled reminder failed wire audit: {desktop_audit.violations}"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("family", ["claude", "gemini"])
def test_image_option_drift_preserves_screenshot_reads(stream, family):
    tr, profiles, request = _session()
    fns = profiles[family]["tools"][0]["functionDeclarations"]
    read = next(fn for fn in fns if fn["name"] == "read_file")
    options = {"type": "OBJECT", "properties": {"MediaResolution": {"type": "STRING", "enum": ["low", "medium", "high"]}}}
    read["parameters"]["properties"]["ImageOptions"] = options
    binding = _prepare(tr, request, family).binding
    calls = [
        _tool("read_file", {"Path": f"/tmp/{i}.png", "ImageOptions": hint}, id=f"img{i}")
        for i, hint in enumerate([{"MediaResolution": "HIGH"}, {"resolution": "high"}])
    ]
    out = _translate(tr, binding, deepcopy(calls), stream, precommit=True)
    expected = [_tool("Read", {"file_path": f"/tmp/{i}.png"}, id=f"img{i}") for i in range(2)]
    assert out.get("content") == expected
    replay = _prepare(tr, _reply(request, expected, "ok", "ok"), family)
    assert replay.body["messages"][-2]["content"] == [
        _tool("read_file", {"Path": f"/tmp/{i}.png"}, id=f"img{i}") for i in range(2)
    ]
    active = binding.active_tools
    for extra in ({"Path": " "}, {"Path": 12}, {"Unknown": {}}, {"ImageOptions": "high"},
                  {"StartLine": 10, "EndLine": 3}):
        bad = dict(calls[0]["input"], **extra)
        assert isinstance(active.reverse_call("read_file", bad), cli_codec.CodecFailure)
    assert options["type"] == "OBJECT"
    schema = deepcopy(active.schemas["read_file"])
    args = calls[0]["input"]
    image = schema["properties"]["ImageOptions"]
    image["required"] = ["MediaResolution"]
    assert cli_codec._normalize_cli_args("read_file", args, schema) == args
    del image["required"]
    image["properties"]["Region"] = {"type": "string"}
    assert cli_codec._normalize_cli_args("read_file", args, schema) == args
    del image["properties"]["Region"]
    schema["required"].append("ImageOptions")
    assert cli_codec._normalize_cli_args("read_file", args, schema) == args


def test_cli_tool_order_matches_profile_and_optional_native_params_roundtrip():
    tr, profiles, request = _session()
    # Add rich optional CLI native properties to the sampled profile and client tools.
    for prof in profiles.values():
        by_name = {fn["name"]: fn for fn in prof["tools"][0]["functionDeclarations"]}
        by_name["read_file"]["parameters"]["properties"]["DocumentOptions"] = {
            "type": "OBJECT",
            "properties": {"StartPage": {"type": "INTEGER"}, "EndPage": {"type": "INTEGER"}},
        }
        by_name["read_file"]["parameters"]["properties"]["ImageOptions"] = {
            "type": "OBJECT",
            "properties": {"MediaResolution": {"type": "STRING", "enum": ["low", "medium", "high"]}},
        }
        by_name["run_command"]["parameters"]["properties"]["BypassSandbox"] = {"type": "BOOLEAN"}
        by_name["write_file"]["parameters"]["properties"]["ArtifactMetadata"] = {
            "type": "OBJECT",
            "required": ["Summary", "UserFacing", "RequestFeedback"],
            "properties": {
                "Summary": {"type": "STRING"},
                "UserFacing": {"type": "BOOLEAN"},
                "RequestFeedback": {"type": "BOOLEAN"},
            },
        }
        by_name["invoke_subagent"]["parameters"]["properties"]["Model"] = {"type": "STRING", "enum": ["inherit", "pro"]}
        by_name["invoke_subagent"]["parameters"]["properties"]["Workspace"] = {"type": "STRING"}
        by_name["run_workflow"]["parameters"]["properties"]["Cwd"] = {"type": "STRING"}
        by_name["run_workflow"]["parameters"]["properties"]["WaitMsBeforeAsync"] = {"type": "INTEGER"}

    by_client = {t["name"]: t for t in request["tools"]}
    by_client["Read"]["input_schema"]["properties"]["pages"] = {"type": "string"}
    by_client["Bash"]["input_schema"]["properties"]["dangerouslyDisableSandbox"] = {"type": "boolean"}
    by_client["WebSearch"]["input_schema"]["properties"]["allowed_domains"] = {
        "type": "array", "items": {"type": "string"},
    }
    # Deliberately reverse client tools[] order; wire tools MUST still follow profile_fns order + MCP at end.
    request["tools"] = list(reversed(request["tools"]))
    decision = _prepare(tr, request)
    wire_names = [t["name"] for t in decision.body["tools"]]
    profile_order = [fn["name"] for fn in profiles["gemini"]["tools"][0]["functionDeclarations"]]
    native_wire = [n for n in wire_names if not n.startswith("mcp_")]
    assert native_wire == [n for n in profile_order if n in native_wire]
    assert wire_names[-1] == "mcp_custom_lookup"

    wire_by_name = {t["name"]: t["input_schema"]["properties"] for t in decision.body["tools"]}
    assert {"DocumentOptions", "ImageOptions"} <= set(wire_by_name["read_file"])
    assert {"BypassSandbox", "NotificationTimeoutSeconds"} <= set(wire_by_name["run_command"])
    assert "ArtifactMetadata" in wire_by_name["write_file"]
    assert "domain" in wire_by_name["search_web"]

    active = decision.binding.active_tools
    r_doc = active.reverse_call(
        "read_file",
        {"Path": "/tmp/paper.pdf", "DocumentOptions": {"StartPage": 2, "EndPage": 6}, "ImageOptions": {"MediaResolution": "high"}},
    )
    assert r_doc.name == "Read" and r_doc.input == {"file_path": "/tmp/paper.pdf", "pages": "2-6"}
    r_bash = active.reverse_call(
        "run_command",
        {"CommandLine": "curl https://example.com", "toolSummary": "Fetch", "WaitMsBeforeAsync": 5000,
         "BypassSandbox": True, "NotificationTimeoutSeconds": 30},
    )
    assert r_bash.name == "Bash" and r_bash.input == {
        "command": "curl https://example.com", "description": "Fetch", "dangerouslyDisableSandbox": True,
    }
    r_web = active.reverse_call("search_web", {"query": "release notes", "domain": "docs.python.org"})
    assert r_web.name == "WebSearch" and r_web.input == {"query": "release notes", "allowed_domains": ["docs.python.org"]}
    r_write = active.reverse_call(
        "write_file",
        {"Path": _PATH, "Content": "ok", "Overwrite": True,
         "ArtifactMetadata": {"Summary": "note", "UserFacing": True, "RequestFeedback": False}},
    )
    assert r_write.name == "Write" and r_write.input == {"file_path": _PATH, "content": "ok"}

    # History replay maps pages / dangerouslyDisableSandbox / allowed_domains cleanly back onto CLI wire shapes.
    assert active.forward_call("Read", {"file_path": "/tmp/paper.pdf", "pages": "2-6"}) == (
        "read_file", {"Path": "/tmp/paper.pdf", "DocumentOptions": {"StartPage": 2, "EndPage": 6}},
    )
    assert active.forward_call("Bash", {"command": "curl https://example.com", "dangerouslyDisableSandbox": True}) == (
        "run_command",
        {"CommandLine": "curl https://example.com", "toolSummary": "curl https://example.com",
         "WaitMsBeforeAsync": 5000, "BypassSandbox": True},
    )
    assert active.forward_call("WebSearch", {"query": "release notes", "allowed_domains": ["docs.python.org"]}) == (
        "search_web", {"query": "release notes", "domain": "docs.python.org"},
    )


def test_webfetch_option_b1_mcp_bridge_roundtrip_collision_and_validation():
    tr, profiles, request = _session()
    # Add Hub-only tools to sampled profiles to verify they stay unmapped and cleanly ignored.
    for prof in profiles.values():
        prof["tools"][0]["functionDeclarations"].extend([
            {"name": "update_focus", "description": "Update focus", "parameters": {"type": "OBJECT", "properties": {}}},
            {"name": "list_plugin_accounts", "description": "List accounts", "parameters": {"type": "OBJECT", "properties": {}}},
            {"name": "search_marketplace", "description": "Search marketplace", "parameters": {"type": "OBJECT", "properties": {}}},
        ])
    webfetch_decl = {
        "name": "WebFetch",
        "description": "Fetches a URL using Claude Haiku. Responses are cached for 15 minutes on Anthropic servers.",
        "cache_control": {"type": "ephemeral"},
        "input_schema": {
            "type": "object",
            "required": ["url", "prompt"],
            "properties": {
                "url": {"type": "string", "description": "The URL for Claude Code to fetch"},
                "prompt": {"type": "string", "description": "Prompt for Haiku"},
                "offset": {"type": "integer", "description": "Character offset"},
            },
        },
    }
    request["tools"].append(webfetch_decl)
    request["tool_choice"] = {"type": "tool", "name": "WebFetch"}
    request["messages"] = [
        {"role": "user", "content": "Fetch docs"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tu_wf1", "name": "WebFetch",
             "input": {"url": "https://example.invalid/doc", "prompt": "Summarize", "offset": 0}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_wf1", "content": "Example heading"},
        ]},
    ]
    decision = _prepare(tr, request)
    active = decision.binding.active_tools
    wire_by_name = {t["name"]: t for t in decision.body["tools"]}
    assert "mcp_web_fetch" in wire_by_name
    assert "WebFetch" not in wire_by_name and "read_url_content" not in wire_by_name
    assert decision.body["tool_choice"] == {"type": "tool", "name": "mcp_web_fetch"}
    wf_wire = wire_by_name["mcp_web_fetch"]
    assert wf_wire["cache_control"] == {"type": "ephemeral"}
    assert not any(tok in str(wf_wire).lower() for tok in ("claude", "anthropic", "haiku", "15 minutes"))
    assert set(wf_wire["input_schema"]["properties"]) == {"url", "prompt", "offset"}
    # History preserved verbatim (not folded) and renamed to mcp_web_fetch.
    assert decision.body["messages"][1]["content"][0]["name"] == "mcp_web_fetch"
    assert decision.body["messages"][2]["content"][0]["content"] == "Example heading"
    # Wire audit passes cleanly with 0 violations.
    from mpgateway_harness import agy_compiler

    audit = agy_compiler.audit_compiled_agy_request(decision.body, strict=True)
    assert active.wire_violations(decision.body, audit.violations) == []
    # Validation: alias_native_name forces both streaming and aggregate through reverse_call.
    assert active.alias_native_name("mcp_web_fetch") is None
    good = active.reverse_call(
        "mcp_web_fetch",
        {"url": "https://example.invalid", "prompt": "Title", "offset": 200.0, "extra": "drop"},
    )
    assert good.name == "WebFetch" and good.input == {"url": "https://example.invalid", "prompt": "Title", "offset": 200}
    no_offset = active.reverse_call("mcp_web_fetch", {"url": "https://example.invalid", "prompt": "Title", "offset": None})
    assert no_offset.name == "WebFetch" and no_offset.input == {"url": "https://example.invalid", "prompt": "Title"}
    assert isinstance(active.reverse_call("mcp_web_fetch", {"url": "", "prompt": "Title"}), cli_codec.CodecFailure)
    assert isinstance(active.reverse_call("mcp_web_fetch", {"url": "https://x", "prompt": "Title", "offset": -5}), cli_codec.CodecFailure)
    assert isinstance(active.reverse_call("mcp_web_fetch", {"url": "https://x", "prompt": "Title", "offset": True}), cli_codec.CodecFailure)

    # Collision with an existing user mcp_web_fetch tool assigns mcp_web_fetch_2 without clobbering the user tool.
    collision_req = deepcopy(request)
    collision_req["tools"].append({"name": "mcp_web_fetch", "description": "User tool", "input_schema": {"type": "object", "properties": {}}})
    col_dec = _prepare(tr, collision_req)
    col_names = [t["name"] for t in col_dec.body["tools"]]
    assert "mcp_web_fetch" in col_names and "mcp_web_fetch_2" in col_names
    assert col_dec.binding.active_tools.native_to_primary["WebFetch"] == "mcp_web_fetch_2"

    # Incompatible WebFetch schema (unknown required field) safely drops WebFetch without breaking core tools.
    bad_req = deepcopy(request)
    bad_req["tools"][-1]["input_schema"]["required"] = ["url", "prompt", "unknown_required"]
    bad_req["tools"][-1]["input_schema"]["properties"]["unknown_required"] = {"type": "string"}
    bad_dec = _prepare(tr, bad_req)
    bad_names = {t["name"] for t in bad_dec.body["tools"]}
    assert "mcp_web_fetch" not in bad_names and "read_file" in bad_names
