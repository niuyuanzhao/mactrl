"""Offline end-to-end probes of the selected Antigravity CLI profiles."""

from __future__ import annotations

import re
from typing import Any

from mpgateway_harness.cli_codec import (
    CLI_CLIENT_OPTIONAL_PARAMS,
    CLI_CORE_TOOLS,
    CLI_SAFE_OPTIONAL_PARAMS,
    CLI_TOOL_SPECS,
    check_cli_profile_drift,
    extract_cli_functions,
    select_cli_profile,
)
from mpgateway_harness.continuation import _same_json_value, message_to_sse_events
from mpgateway_harness.translator import HarnessTranslator

from ..executor import AnthropicEvent, MessageAggregator
from .agy_runtime import CLI_MODELS

# Independent wire examples; native tool names come from CLI_TOOL_SPECS. WebFetch is a client bridge.
_WEBFETCH = "mcp_web_fetch"
_WEBFETCH_ARGS = {"url": "https://example.invalid/release", "prompt": "Extract the version", "offset": 100}
_PATH = "/workspace/probe.txt"
_CALLS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "read_file": (dict(Path=_PATH, StartLine=3, EndLine=6), dict(file_path=_PATH, offset=3, limit=4)),
    "write_file": (dict(Path=_PATH, Content="v1", Overwrite=True), dict(file_path=_PATH, content="v1")),
    "edit_file": (
        dict(Path=_PATH, Target="v1", Replacement="v2"),
        dict(file_path=_PATH, old_string="v1", new_string="v2", replace_all=True),
    ),
    "run_command": (
        dict(CommandLine="pwd", toolSummary="Inspect", IsDaemon=True, WaitMsBeforeAsync=900),
        dict(command="pwd", description="Inspect", run_in_background=True),
    ),
    "ask_question": (
        dict(questions=[dict(question="Color", options=["red", "blue"], is_multi_select=False)]),
        dict(
            questions=[
                dict(
                    question="Color",
                    header="Color",
                    multiSelect=False,
                    options=[dict(label=c, description=c) for c in ("red", "blue")],
                )
            ]
        ),
    ),
    "update_steps": (
        dict(steps=[dict(title="Inspect", status="done")]),
        dict(todos=[dict(content="Inspect", activeForm="Inspect", status="completed")]),
    ),
    "search_web": (dict(query="example"), dict(query="example")),
    "invoke_subagent": (
        dict(TypeName="Explore", Role="Inspect", Prompt="Check docs"),
        dict(subagent_type="Explore", description="Inspect", prompt="Check docs"),
    ),
    "send_message": (dict(Recipient="reader", Message="Report"), dict(to="reader", message="Report")),
    "schedule": (dict(DurationSeconds=60, Prompt="Check"), dict(delaySeconds=60, prompt="Check")),
    "manage_subagents": (dict(Action="list"), {}),
    "run_workflow": (
        dict(Script="print('ok')", Description="Probe workflow"),
        dict(script="print('ok')", description="Probe workflow"),
    ),
}


def _schema(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {"type": "object", "properties": {key: _schema(v) for key, v in value.items()}}
    if isinstance(value, list):
        return {"type": "array", "items": _schema(value[0])}
    return {"type": {str: "string", bool: "boolean", int: "integer"}[type(value)]}


def _check_system(profile: dict[str, Any], system: Any) -> str:
    text = system if isinstance(system, str) else "\n".join(p["text"] for p in system)
    if re.search(r"\$(?:SANDBOX_HOME|SESSION_ID)\b|\$\{|\{\{", text.replace("`${VAR}`", "")):
        return "drifted: sample placeholder"
    source = "\n".join(p["text"] for p in profile["systemInstruction"]["parts"])
    last = -1
    if "<cli_overrides>" in text:
        return "drifted: legacy cli_overrides"
    expected_tags = ["identity", "guidelines", "communication_style"]
    for opt in ("work_efficiently", "terminal_sandbox"):
        start, end = f"<{opt}>", f"</{opt}>"
        body = source.partition(start)[2].partition(end)
        checked = body[0].replace("`${VAR}`", "") if opt == "terminal_sandbox" else body[0]
        if body[1] and not re.search(r"\$(?:SANDBOX_HOME|SESSION_ID)|\$\{|\{\{|/private/|/var/folders/|/Users/|/tmp/", checked):
            expected_tags.append(opt)
    for name in sorted(expected_tags, key=lambda n: source.find(f"<{n}>")):
        start, end = f"<{name}>", f"</{name}>"
        section = source.partition(start)[2].partition(end)
        block = start + section[0] + end
        if not section[1] or text.count(start) != 1 or block not in text or text.index(block) <= last:
            return f"drifted: {name} missing, changed or out of order"
        last = text.index(block)
    return "ok"


def _replay(tr: HarnessTranslator, request: dict[str, Any], target: str, call: dict[str, Any], want: list[dict[str, Any]]) -> str | None:
    result = dict(type="tool_result", tool_use_id=call["id"], content="ok")
    history = [*request["messages"], dict(role="assistant", content=want), dict(role="user", content=[result])]
    replay = tr.prepare_request({**request, "messages": history}, target_model=target)
    if replay.action != "forward" or not _same_json_value(replay.body["messages"][-2]["content"], [call]):
        return f"drifted: {want[0]['name']} history"
    if replay.body["messages"][-1]["content"] != [result]:
        return "drifted: result history"
    return None


def _probe_tool(
    tr: HarnessTranslator,
    decision: Any,
    request: dict[str, Any],
    target: str,
    name: str,
    declaration: dict[str, Any],
) -> str:
    client = CLI_TOOL_SPECS[name][0]
    binding = decision.binding
    if binding.active_tools.native_to_primary.get(client) != name:
        reason = getattr(binding.active_tools, "drift", {}).get(name, f"{client} binding")
        return f"drifted: {reason}"
    declared = [t for t in decision.body["tools"] if t["name"] == name]
    if len(declared) != 1 or declared[0].get("description") != declaration.get("description"):
        return "drifted: declaration or description"
    args, expected = _CALLS[name]
    schema = declared[0]["input_schema"]
    props = schema["properties"]
    fields = CLI_TOOL_SPECS[name][2]
    decl_props = set((declaration.get("parameters") or {}).get("properties") or ())
    client_decl = next((t for t in request.get("tools", []) if t.get("name") == client), {})
    client_props = set((client_decl.get("input_schema") or {}).get("properties") or ())
    expected_props = set(fields) | (CLI_SAFE_OPTIONAL_PARAMS.get(name, frozenset()) & decl_props)
    for opt_key, (client_key, _) in CLI_CLIENT_OPTIONAL_PARAMS.get(name, {}).items():
        if opt_key in decl_props and client_key in client_props:
            expected_props.add(opt_key)
    if changed := sorted(set(props) ^ expected_props):
        return "drifted: projected parameter names " + ", ".join(changed)
    for key, (kind, _) in fields.items():
        if props[key]["type"] != kind:
            return f"drifted: projected {key} type, expected {kind}"
    if set(schema.get("required", [])) != set(declaration["parameters"].get("required", [])):
        return "drifted: projected required fields"
    return _probe_round_trip(tr, binding, request, target, name, client, args, expected)


def _probe_round_trip(
    tr: HarnessTranslator, binding: Any, request: dict[str, Any], target: str,
    name: str, client: str, args: dict[str, Any], expected: dict[str, Any], *,
    replay_input: dict[str, Any] | None = None,
) -> str:
    call = dict(type="tool_use", id=f"toolu_{name}", name=name, input=args)
    message = dict(type="message", role="assistant", model=target, content=[call], stop_reason="tool_use")
    want = [{**call, "name": client, "input": expected}]
    if not _same_json_value(tr.translate_response(binding, message).get("content"), want):
        return f"drifted: aggregate {client} call"
    replay_call = {**call, "input": args if replay_input is None else replay_input}
    if error := _replay(tr, request, target, replay_call, want):
        return error
    call = {**call, "id": f"toolu_stream_{name}"}
    message["content"] = [call]
    want = [{**want[0], "id": call["id"]}]
    stream = tr.create_stream_filter(binding)
    agg = MessageAggregator(target)
    events = message_to_sse_events(message, json_chunk_size=5)
    output = [out for kind, obj in events for out in stream.feed(kind, obj)] + stream.finish()
    for kind, obj in output:
        agg.feed(AnthropicEvent(kind, obj, b""))
    if not agg.terminal or not _same_json_value(agg.result()["content"], want):
        return f"drifted: streamed {client} call"
    return _replay(tr, request, target, {**replay_call, "id": call["id"]}, want) or "ok"


def _probe_webfetch(tr: HarnessTranslator, decision: Any, request: dict[str, Any], target: str) -> str:
    binding = decision.binding
    active = binding.active_tools
    declared = [t for t in decision.body["tools"] if t["name"] == _WEBFETCH]
    if (
        active.native_to_primary.get("WebFetch") != _WEBFETCH
        or active.alias_native_name(_WEBFETCH) is not None
        or len(declared) != 1
        or _WEBFETCH not in active.allowed_mcp
    ):
        return "drifted: WebFetch MCP binding"
    schema = declared[0]["input_schema"]
    if (
        schema.get("type") != "object"
        or {k: v.get("type") for k, v in schema["properties"].items()}
        != {"url": "string", "prompt": "string", "offset": "integer"}
        or set(schema.get("required", [])) != {"url", "prompt"}
        or re.search(r"Claude|Anthropic|Haiku|15 minutes|/loop", str(declared[0]), re.I)
    ):
        return "drifted: WebFetch MCP schema"
    return _probe_round_trip(
        tr, binding, request, target, _WEBFETCH, "WebFetch",
        {**_WEBFETCH_ARGS, "offset": 100.0, "discard": "not in schema"}, _WEBFETCH_ARGS,
        replay_input=_WEBFETCH_ARGS,
    )


def _probe_family(doc: dict[str, Any], family: str, profile: dict[str, Any]) -> dict[str, Any]:
    from .agy_gate import OFFLINE_CANDIDATE, TS, _OfflinePipeline

    declared = {d["name"]: d for d in extract_cli_functions(profile)}
    statuses = dict.fromkeys(declared, "unmapped")
    drift = check_cli_profile_drift(profile)
    tools = [
        dict(name=CLI_TOOL_SPECS[k][0], description="Probe", input_schema=_schema(args))
        for k, (_, args) in _CALLS.items()
    ]
    for tool_decl in tools:
        if tool_decl["name"] == "Workflow":
            tool_decl["input_schema"]["properties"].setdefault("scriptPath", {"type": "string"})
            tool_decl["input_schema"]["properties"].setdefault("args", {"type": "object"})
    webfetch = dict(
        name="WebFetch", description="Fetch a URL with Haiku; cached for 15 minutes.",
        input_schema={**_schema(_WEBFETCH_ARGS), "required": ["url", "prompt"]},
    )
    tools.append(webfetch)
    request = dict(
        model="claude",
        max_tokens=1024,
        tools=tools,
        system="You are Claude Code, Anthropic's official CLI for Claude.",
        messages=[dict(role="user", content="Inspect docs.")],
    )
    target = "antigravity/" + CLI_MODELS[family]
    if not select_cli_profile(doc, target):
        for name in CLI_TOOL_SPECS:
            statuses[name] = "drifted: " + drift.get(name, "invalid runtime profile")
        return {"tools": statuses, "system": "drifted: invalid runtime profile"}
    tr = HarnessTranslator.claude_to_agy(agy_features=lambda: doc)
    decision = tr.prepare_request(request, target_model=target)
    system = _check_system(profile, decision.body["system"]) if decision.body else f"drifted: {decision.action}"
    for name in CLI_TOOL_SPECS:
        if name in drift:
            statuses[name] = "drifted: " + drift[name]
            continue
        try:
            statuses[name] = _probe_tool(tr, decision, request, target, name, declared[name])
        except Exception as exc:
            statuses[name] = f"drifted: probe raised {type(exc).__name__}"
    try:
        statuses[_WEBFETCH] = _probe_webfetch(tr, decision, request, target)
    except Exception as exc:
        statuses[_WEBFETCH] = f"drifted: WebFetch probe raised {type(exc).__name__}"
    if "manage_task" in declared:
        mt_tools = [
            dict(name="TaskList", description="List tasks", input_schema=_schema({})),
            dict(name="TaskGet", description="Get task", input_schema=_schema({"taskId": "1"})),
            dict(name="TaskStop", description="Stop task", input_schema=_schema({"task_id": "1"})),
        ]
        mt_req = {**request, "tools": tools + mt_tools}
        mt_dec = tr.prepare_request(mt_req, target_model=target)
        mt_wire = [t for t in (mt_dec.body or {}).get("tools", []) if t["name"] == "manage_task"]
        if len(mt_wire) == 1 and mt_dec.binding is not None:
            r_list = mt_dec.binding.active_tools.reverse_call("manage_task", {"Action": "list"})
            r_get = mt_dec.binding.active_tools.reverse_call("manage_task", {"Action": "status", "TaskId": "7"})
            r_kill = mt_dec.binding.active_tools.reverse_call("manage_task", {"Action": "kill", "TaskId": "7"})
            if (
                getattr(r_list, "name", None) == "TaskList"
                and getattr(r_get, "name", None) == "TaskGet"
                and getattr(r_kill, "name", None) == "TaskStop"
            ):
                statuses["manage_task"] = "ok"
            else:
                statuses["manage_task"] = "drifted: manage_task reverse dispatch"
        else:
            statuses["manage_task"] = "drifted: manage_task declaration"
    if system == "ok":
        pipe = _OfflinePipeline(doc, None, TS.ThoughtSignatureStore(None))
        candidate = OFFLINE_CANDIDATE.model_copy(update={"model": target, "upstream": target})
        extras = [
            dict(name="Grep", description="Search files for Claude Code.", input_schema=_schema({})),
            dict(name="mcp__probe__test", description="Probe MCP tool.", input_schema=_schema({})),
            dict(name="DeferredToolPlaceholder", description="Placeholder.", input_schema=_schema({})),
        ]
        original = {**request, "tools": tools + extras}
        shaped, binding, _ = pipe.shape(candidate, original, "reasoning")
        wire = pipe.project(candidate, shaped)
        reason, _ = pipe.audit(candidate, shaped, wire, original=original, binding=binding)
        wire_tool_list = [t["function"]["name"] for t in wire.get("tools", [])]
        wire_names = set(wire_tool_list)
        expected_names = {t["name"] for t in decision.body["tools"]} | {"mcp_probe_test", _WEBFETCH}
        webfetch_wire = [t["function"] for t in wire.get("tools", []) if t["function"]["name"] == _WEBFETCH]
        if len(webfetch_wire) != 1 or "read_url_content" in wire_names:
            statuses[_WEBFETCH] = "drifted: WebFetch wire declaration"
        profile_order = [d["name"] for d in extract_cli_functions(profile)]
        native_wire_order = [n for n in wire_tool_list if n in declared]
        expected_native_order = [n for n in profile_order if n in native_wire_order]
        rev_mcp = binding.turn.active_tools.reverse_call("mcp_probe_test", {}) if binding and binding.turn else None
        if (
            reason
            or wire_names != expected_names
            or "Grep" in wire_names
            or native_wire_order != expected_native_order
            or getattr(rev_mcp, "name", None) != "mcp__probe__test"
        ):
            system = "drifted: " + (reason or ("wire tool order" if native_wire_order != expected_native_order else "wire declarations"))
        else:
            system = _check_system(profile, wire["messages"][0]["content"])
    return {"tools": statuses, "system": system}


def check_cli_runtime(agy_doc: dict[str, Any]) -> dict[str, Any]:
    """Audit both sampled CLI profiles in memory without launching any external binary."""
    extracted = agy_doc["extracted"]
    runtime = extracted["cli_runtime"]
    drift = extracted.get("cli_runtime_drift") or {}
    profiles: dict[str, Any] = {}
    failures: list[dict[str, str]] = []
    if not isinstance(drift, dict):
        failures.append(dict(side="Antigravity", key="cli_runtime_drift", message="invalid drift record"))
        drift = {}
    for family in CLI_MODELS:
        try:
            result = _probe_family(agy_doc, family, runtime["profiles"][family])
        except Exception as exc:
            result = {"tools": {}, "system": f"drifted: invalid profile ({type(exc).__name__})"}
        profiles[family] = result
        for key, status in [("system", result["system"]), *result["tools"].items()]:
            if status.startswith("drifted:"):
                if key in CLI_TOOL_SPECS.keys() - CLI_CORE_TOOLS and status.removeprefix("drifted: ") == drift.get(
                    f"{family}.{key}"
                ):
                    continue  # A recorded, safely downgraded optional tool cannot block the upgrade.
                failures.append(dict(side="Antigravity", key=f"cli_runtime.{family}.{key}", message=status))
    return dict(
        ok=not failures,
        profiles=profiles,
        failures=failures,
        cli_runtime_drift=drift,
        warnings=[f"CLI refresh {key}: {reason}" for key, reason in drift.items()],
        cases_checked=sum(s == "ok" for p in profiles.values() for s in p["tools"].values()),
        wire_assertions_checked=sum(p["system"] == "ok" for p in profiles.values()),
    )
