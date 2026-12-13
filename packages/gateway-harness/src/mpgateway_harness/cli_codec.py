"""Candidate-local, direct Claude Code <-> Antigravity CLI codecs.

The installed Antigravity CLI owns the wire tool schemas and descriptions.
Unmapped client tools pass through with scrubbed descriptions; Claude Code
``mcp__*`` names normalize bijectively to single-underscore ``mcp_*`` names.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
import hashlib
import json
import re
from typing import Any

from .cli_system import extract_cli_skeleton
from .continuation import (
    _compile_append,
    _compile_window_edit,
    _error_result,
    _is_enoent_error,
    _locate_chunk_in_window,
    parse_claude_read_output,
)
from .drift_guard import _schema_type_matches
from .identity import _extracted, _mapping
from .tool_algebra import (
    ActiveToolMap,
    CodecFailure,
    ContinuationPlan,
    DirectCall,
    PassthroughCall,
    _forward_ask_user_question,
    _forward_todo_write,
    _reverse_ask_question,
    _reverse_update_steps,
    _translate_select_query,
    normalize_mcp_tool_name,
)

CLI_CORE_TOOLS = frozenset(("read_file", "write_file", "edit_file", "run_command"))
_DROPPED_PLACEHOLDERS = frozenset(("DeferredToolPlaceholder", "deferred_tool_placeholder"))

# Wire tool -> (client tool, required wire keys, {wire key: (type, client key or None)}).
CLI_TOOL_SPECS: dict[str, tuple[str, str, dict[str, tuple[str, str | None]]]] = {
    "read_file": (
        "Read",
        "Path",
        {"Path": ("string", "file_path"), "StartLine": ("integer", "offset"), "EndLine": ("integer", "limit")},
    ),
    "write_file": (
        "Write",
        "Path Content",
        {
            "Path": ("string", "file_path"),
            "Content": ("string", "content"),
            "Overwrite": ("boolean", None),
            "Append": ("boolean", None),
        },
    ),
    "edit_file": (
        "Edit",
        "Path",
        {
            "Path": ("string", "file_path"),
            "Target": ("string", "old_string"),
            "Replacement": ("string", "new_string"),
            "Edits": ("array", None),
        },
    ),
    "run_command": (
        "Bash",
        "CommandLine toolSummary WaitMsBeforeAsync",
        {
            "CommandLine": ("string", "command"),
            "toolSummary": ("string", "description"),
            "WaitMsBeforeAsync": ("integer", None),
            "IsDaemon": ("boolean", "run_in_background"),
        },
    ),
    "ask_question": ("AskUserQuestion", "questions", {"questions": ("array", "questions")}),
    "update_steps": ("TodoWrite", "steps", {"steps": ("array", "todos")}),
    "search_web": ("WebSearch", "query", {"query": ("string", "query")}),
    "invoke_subagent": (
        "Agent",
        "TypeName Role Prompt",
        {"TypeName": ("string", "subagent_type"), "Role": ("string", "description"), "Prompt": ("string", "prompt")},
    ),
    "send_message": (
        "SendMessage",
        "Recipient Message",
        {"Recipient": ("string", "to"), "Message": ("string", "message")},
    ),
    "schedule": (
        "ScheduleWakeup",
        "Prompt",
        {"Prompt": ("string", "prompt"), "DurationSeconds": ("integer", "delaySeconds")},
    ),
    "manage_subagents": ("ListAgents", "Action", {"Action": ("string", None)}),
}
_ARRAY_ITEM_SPECS: dict[str, tuple[str, dict[str, str]]] = {
    "Edits": ("Target Replacement", {"Target": "string", "Replacement": "string"}),
    "questions": ("question options", {"question": "string", "options": "array", "is_multi_select": "boolean"}),
    "steps": ("title status", {"title": "string", "status": "string"}),
}


def extract_cli_functions(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all named function declarations present in a sampled CLI profile."""
    return [
        fn
        for group in profile.get("tools", [])
        if isinstance(group, dict)
        for fn in group.get("functionDeclarations", [])
        if isinstance(fn, dict) and isinstance(fn.get("name"), str)
    ]


def _diff_schema(schema: Any, required: str, fields: dict[str, str], path: str = "") -> list[str]:
    if not isinstance(schema, dict) or str(schema.get("type")).lower() != "object":
        return [path + "expected object"]
    actual = schema.get("required", [])
    if not isinstance(actual, list) or not all(isinstance(k, str) for k in actual):
        return [path + "invalid required"]
    expected = set(required.split())
    errors = [path + "required +" + k for k in sorted(set(actual) - expected)]
    errors += [path + "required -" + k for k in sorted(expected - set(actual))]
    props = _mapping(schema.get("properties"))
    for key, kind in fields.items():
        spec = _mapping(props.get(key))
        found = str(spec.get("type", "missing")).lower()
        if found != kind:
            errors.append(f"{path}{key}: expected {kind}, got {found}")
        elif key in _ARRAY_ITEM_SPECS:
            errors.extend(_diff_schema(spec.get("items"), *_ARRAY_ITEM_SPECS[key], path + key + "[]."))
        elif key == "options" and str(_mapping(spec.get("items")).get("type")).lower() != "string":
            errors.append(path + "options[]: expected string")
        elif key == "Action" and "list" not in spec.get("enum", ["list"]):
            errors.append("Action: list unavailable")
    return errors


def check_cli_profile_drift(profile: dict[str, Any]) -> dict[str, str]:
    """Check each mapped CLI tool independently and return ``{tool_name: reason}`` for drifted items."""
    functions = extract_cli_functions(profile)
    errors: dict[str, str] = {}
    for name, (_, required, fields) in CLI_TOOL_SPECS.items():
        matches = [fn for fn in functions if fn["name"] == name]
        if len(matches) != 1:
            errors[name] = "duplicate declaration" if matches else "missing declaration"
            continue
        fn = matches[0]
        try:
            diff = _diff_schema(fn.get("parameters"), required, {k: v[0] for k, v in fields.items()})
            if not isinstance(fn.get("description"), str):
                diff.append("description: expected string")
            if diff:
                errors[name] = ", ".join(diff)
        except (TypeError, ValueError):
            errors[name] = "invalid schema"
    return errors


def select_cli_profile(doc: Any, model: str) -> tuple[dict[str, Any], str] | None:
    """Return ``(profile, template)`` for ``model`` when ``doc`` carries a valid sampled CLI runtime."""
    runtime = _mapping(_extracted(doc).get("cli_runtime"))
    family = re.search(r"(?:^|[/:-])(gemini|claude)(?:[-./:]|$)", model.lower())
    if (
        not family
        or not isinstance(runtime.get("version"), str)
        or not runtime["version"].strip()
        or not re.fullmatch("[0-9a-f]{64}", str(runtime.get("sha256", "")))
    ):
        return None
    # The sampled pair has its own provenance; a newer installed binary may have failed sync.
    profile = _mapping(runtime.get("profiles")).get(family[1])
    if not isinstance(profile, dict) or profile.get("contents") != []:
        return None
    try:
        template = "".join(p["text"] for p in profile["systemInstruction"]["parts"])
        if extract_cli_skeleton(template, set(), False) and not CLI_CORE_TOOLS.intersection(
            check_cli_profile_drift(profile)
        ):
            return profile, template
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _normalize_schema(spec: dict[str, Any]) -> None:
    spec["type"] = spec["type"].lower()
    for key in (
        "minLength", "maxLength", "minItems", "maxItems",
        "minimum", "maximum", "minProperties", "maxProperties",
    ):
        if isinstance(spec.get(key), str) and re.fullmatch("-?[0-9]{1,20}", spec[key]):
            spec[key] = int(spec[key])
    for prop in spec.get("properties", {}).values():
        _normalize_schema(prop)
    if "items" in spec:
        _normalize_schema(spec["items"])


def _allows_true(spec: dict[str, Any]) -> bool:
    values = spec.get("enum", [True])
    return (
        isinstance(values, list)
        and any(v is True for v in values)
        and spec.get("const", True) is True
        and _schema_type_matches(spec, ("boolean",))
    )


def _project_declaration(fn: dict[str, Any], client: dict[str, Any], can_edit: bool) -> dict[str, Any] | None:
    name = fn["name"]
    _, required, fields = CLI_TOOL_SPECS[name]
    schema = deepcopy(fn["parameters"])
    native = _mapping(client.get("input_schema"))
    if native.get("type") != "object":
        return None
    props = _mapping(native.get("properties"))
    keep = set(fields)
    supplied: set[str] = set()
    for key, (kind, target) in fields.items():
        if not target:
            continue
        prop = _mapping(props.get(target))
        types = (kind, "number") if kind == "integer" else (kind,)
        if not _schema_type_matches(prop, types) or (kind == "boolean" and not _allows_true(prop)):
            if key in required.split() or name in ("edit_file", "schedule"):
                return None
            keep.remove(key)
        else:
            supplied.add(target)
    if name == "edit_file":
        if not can_edit:
            return None
        supplied.add("replace_all")
    if name == "read_file" and "StartLine" not in keep:
        keep.discard("EndLine")
    if set(native.get("required", [])) - (supplied - {"run_in_background", "offset", "limit"}):
        return None
    schema["properties"] = {k: v for k, v in schema["properties"].items() if k in keep}
    if name == "manage_subagents":
        schema["properties"]["Action"]["enum"] = ["list"]
    for key in _ARRAY_ITEM_SPECS.keys() & keep:
        item = schema["properties"][key]["items"]
        item["properties"] = {k: v for k, v in item["properties"].items() if k in _ARRAY_ITEM_SPECS[key][1]}
    _normalize_schema(schema)
    meta = {k: client[k] for k in ("cache_control", "defer_loading") if k in client}
    return dict(meta, name=name, description=fn["description"], input_schema=schema)


def _valid(value: Any, spec: dict[str, Any]) -> bool:
    kind = spec["type"]
    if "enum" in spec and value not in spec["enum"]:
        return False
    if kind == "object":
        props = spec["properties"]
        return (
            isinstance(value, dict)
            and value.keys() <= props.keys()
            and value.keys() >= set(spec.get("required", []))
            and all(_valid(v, props[k]) for k, v in value.items())
        )
    if kind == "array":
        return (
            isinstance(value, list)
            and spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", len(value))
            and all(_valid(v, spec["items"]) for v in value)
        )
    if kind == "string":
        return isinstance(value, str) and spec.get("minLength", 0) <= len(value) <= spec.get("maxLength", len(value))
    if kind == "integer":
        return type(value) is int and spec.get("minimum", value) <= value <= spec.get("maximum", value)
    return kind == "boolean" and type(value) is bool


def _decode_call(name: str, args: dict[str, Any], can_read: bool) -> DirectCall | ContinuationPlan:
    client, _, fields = CLI_TOOL_SPECS[name]
    data = {fields[k][1]: v for k, v in args.items() if fields[k][1]}
    if "Path" in args and not args["Path"].strip():
        raise ValueError
    kind = None
    if name == "read_file":
        start = args.get("StartLine", 1)
        if start < 1 or args.get("EndLine", start) < start:
            raise ValueError
        if "EndLine" in args:
            data.update(offset=start, limit=args["EndLine"] - start + 1)
    elif name == "write_file":
        if args.get("Append") and args.get("Overwrite"):
            raise ValueError
        if not args.get("Overwrite"):
            kind = "cli_append" if args.get("Append") else "cli_create"
    elif name == "edit_file":
        if "Edits" in args:
            if (
                "Target" in args
                or "Replacement" in args
                or not args["Edits"]
                or any(not item["Target"] for item in args["Edits"])
            ):
                raise ValueError
            kind = "edit_full_file"
        elif not args.get("Target") or "Replacement" not in args:
            raise ValueError
        else:
            data["replace_all"] = True
    elif name == "run_command":
        # Waiting before returning control is not a process timeout.
        if not args["CommandLine"].strip() or args["WaitMsBeforeAsync"] < 0:
            raise ValueError
    elif name == "ask_question":
        return _reverse_ask_question(args)
    elif name == "update_steps":
        return _reverse_update_steps(args)
    elif name == "schedule" and args.get("DurationSeconds", 0) <= 0:
        raise ValueError
    elif name == "send_message" and args["Recipient"] == "*":
        raise ValueError
    if kind:
        if not can_read:
            raise ValueError
        return ContinuationPlan(kind, DirectCall("Read", {"file_path": args["Path"]}), name, args)
    return DirectCall(client, data)


def synthesize_cli_step2(
    call_id: str,
    plan: ContinuationPlan,
    result: dict[str, Any],
) -> tuple[DirectCall | None, dict[str, Any] | None]:
    """Synthesize step 2 (Write/Edit) or a short-circuit error from the step-1 Read result."""
    args = plan.orig_input
    path = args["Path"]
    if result.get("is_error"):
        if plan.kind != "edit_full_file" and _is_enoent_error(result):
            return DirectCall("Write", {"file_path": path, "content": args["Content"]}), None
        return None, {**result, "tool_use_id": call_id}
    if plan.kind == "cli_create":
        return None, _error_result(call_id, "File already exists and Overwrite is false.")
    parsed = parse_claude_read_output(result.get("content"))
    if plan.kind == "cli_append":
        call, err = _compile_append(path, args["Content"], parsed)
    else:
        spans = []
        for edit in args["Edits"]:
            found = _locate_chunk_in_window(parsed, edit["Target"], None, None, allow_multiple=True, full_file=True)
            if isinstance(found, str):
                return None, _error_result(call_id, found)
            spans.extend((s, e, edit["Replacement"]) for s, e in found)
        call, err = _compile_window_edit(path, parsed, spans)
    return (call, None) if call else (None, _error_result(call_id, err))


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def record_cli_call_origin(
    call_id: str,
    upstream_name: str,
    args: dict[str, Any],
    outcome: DirectCall,
) -> tuple[str, str, dict[str, Any]] | None:
    """Capture minimal non-bijective call hints needed for exact history replay."""
    if upstream_name in ("ask_question", "update_steps") or (
        upstream_name == "read_file" and "EndLine" in args and "StartLine" not in args
    ):
        hints = args
    elif upstream_name == "run_command":
        hints = {"WaitMsBeforeAsync": args["WaitMsBeforeAsync"]}
    else:
        return None
    return "cli:" + call_id, upstream_name, {"digest": _digest(outcome.input), "hints": deepcopy(hints)}


def _forward_call(name: str, args: dict[str, Any], origin: dict[str, Any]) -> dict[str, Any] | None:
    _, _, fields = CLI_TOOL_SPECS[name]
    saved = origin.get("orig_input", {}) if origin.get("orig_name") == name else {}
    hints = saved.get("hints") if saved and saved.get("digest") == _digest(args) else None
    if hints is not None and name != "run_command":
        return hints
    if name == "ask_question":
        return _forward_ask_user_question(args)
    if name == "update_steps":
        return _forward_todo_write(args)
    if name == "manage_subagents":
        return {"Action": "list"} if not args else None
    extra = {"edit_file": {"replace_all"}, "run_command": {"timeout"}}
    if args.keys() - {v[1] for v in fields.values()} - extra.get(name, set()):
        return None
    data = {k: args[target] for k, (_, target) in fields.items() if target and target in args}
    if name == "read_file" and "limit" in args:
        data["EndLine"] = data.get("StartLine", 1) + args["limit"] - 1
    if name == "write_file":
        data["Overwrite"] = True
    if name == "edit_file" and type(args.get("replace_all", False)) is not bool:
        return None
    if name == "run_command":
        data.update(hints or {"WaitMsBeforeAsync": 5000})
        if not hints and not data.get("toolSummary", "").strip():
            data["toolSummary"] = (data["CommandLine"].strip() or "Run command").splitlines()[0][:60]
    return data


@dataclass(frozen=True)
class CliToolMap(ActiveToolMap):
    """Active bidirectional tool mapping for a single sampled Antigravity CLI turn."""

    schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    drift: dict[str, str] = field(default_factory=dict)
    passthrough: dict[str, str] = field(default_factory=dict)
    identity: str = ""

    def wire_violations(self, wire: dict[str, Any], violations: list[dict[str, str]]) -> list[dict[str, str]]:
        """Verify CLI identity and passthrough integrity; exempt only verified unmapped tool names."""
        from .agy_compiler import _extract_system_entries

        system = next((s for _, s in _extract_system_entries(wire) if s.strip()), "")
        if not system.lstrip().startswith(self.identity):
            return [*violations, dict(kind="cli_identity_changed", location="system", snippet="")]
        allowed: set[str] = set()
        for tool in wire.get("tools") or []:
            fn = tool.get("function", tool)
            name = fn.get("name")
            if name in self.passthrough:
                schema = fn.get("parameters", fn.get("input_schema"))
                if self.passthrough[name] != _digest([fn.get("description") or "", schema]):
                    return [*violations, dict(kind="passthrough_changed", location="tools", snippet="")]
                allowed.add(name)
        remaining = []
        for issue in violations:
            kind = issue["kind"]
            if kind == "missing_agy_identity":
                continue
            if kind.startswith("untranslated_tool_name:") and issue["snippet"] in allowed:
                continue
            remaining.append(issue)
        return remaining

    def _select_upstream(self, name: str) -> str:
        if name in self.native_to_primary:
            return self.native_to_primary[name]
        if name in self.deferred_native_to_upstream:
            return self.deferred_native_to_upstream[name]
        return name

    def _select_native(self, name: str) -> str:
        if name in self.alias_upstream_to_native:
            return self.alias_upstream_to_native[name]
        if name in self.deferred_upstream_to_native:
            return self.deferred_upstream_to_native[name]
        for native, upstream in self.native_to_primary.items():
            if upstream == name:
                return native
        return name

    def forward_call(self, native_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Project one historical Claude Code tool call into CLI wire shape."""
        if not isinstance(args, dict):
            return native_name, args
        if native_name == "ToolSearch":
            return native_name, _translate_select_query(args, self._select_upstream)
        name = self.native_to_primary.get(native_name)
        if name:
            if name in self.alias_upstream_to_native:
                return name, args
            try:
                data = _forward_call(name, args, {})
                if data is not None and _valid(data, self.schemas[name]):
                    return name, data
            except (TypeError, ValueError, KeyError):
                pass
        elif native_name in self.deferred_native_to_upstream:
            return self.deferred_native_to_upstream[native_name], args
        return native_name, args

    def reverse_call(
        self,
        upstream_name: str,
        args: dict[str, Any],
    ) -> DirectCall | ContinuationPlan | PassthroughCall | CodecFailure:
        """Translate one CLI tool call back into a native Claude Code call or continuation plan."""
        if upstream_name == "ToolSearch" and isinstance(args, dict):
            translated = _translate_select_query(args, self._select_native)
            return DirectCall("ToolSearch", translated) if translated != args else PassthroughCall("ToolSearch", args)
        if upstream_name in self.alias_upstream_to_native:
            return DirectCall(self.alias_upstream_to_native[upstream_name], args)
        if upstream_name not in self.schemas:
            return PassthroughCall(upstream_name, args)
        try:
            if _valid(args, self.schemas[upstream_name]):
                return _decode_call(upstream_name, args, self.can_continue_with_read)
        except (TypeError, ValueError, KeyError):
            pass
        return CodecFailure(f"Incompatible CLI arguments for {upstream_name}", upstream_name, {})


def project_cli_request(
    body: dict[str, Any],
    profile: dict[str, Any],
    origins: dict[str, Any],
    algebra: Any,
    *,
    deferred_mcp_names: tuple[str, ...] = (),
    scrub_tools: Callable[[list[dict[str, Any]], ActiveToolMap], None] | None = None,
) -> CliToolMap:
    """Project request tools, history, tool_choice, and MCP names in-place for a sampled CLI profile."""
    tools = body["tools"] if isinstance(body.get("tools"), list) else []
    tools[:] = [t for t in tools if _mapping(t).get("name") not in _DROPPED_PLACEHOLDERS]
    names = [t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]
    clients = {
        t["name"]: t
        for t in tools
        if isinstance(t, dict)
        and t.get("type") in (None, "custom")
        and isinstance(t.get("name"), str)
        and names.count(t["name"]) == 1
    }
    history, refs = [], []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for block in msg["content"]:
            if not isinstance(block, dict):
                continue
            if msg.get("role") == "assistant" and block.get("type") == "tool_use":
                history.append(block)
            elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                refs.extend(r for r in block["content"] if isinstance(r, dict) and r.get("type") == "tool_reference")

    drift = check_cli_profile_drift(profile)
    pending: dict[str, tuple[dict[str, Any], list[tuple[dict[str, Any], dict[str, Any]]]]] = {}
    schemas: dict[str, dict[str, Any]] = {}
    edit_props = _mapping(_mapping(clients.get("Edit", {}).get("input_schema")).get("properties"))
    can_edit = _allows_true(_mapping(edit_props.get("replace_all"))) and "Edit" in algebra._enabled
    can_read = algebra._enable_continuations and "Read" in clients and "Read" in algebra._enabled
    for fn in extract_cli_functions(profile):
        name = fn["name"]
        if name not in CLI_TOOL_SPECS or name in drift or name in names:
            continue
        client = CLI_TOOL_SPECS[name][0]
        if client not in clients or (client not in algebra._enabled and not algebra._map_builtin_aliases):
            continue
        try:
            decl = _project_declaration(fn, clients[client], can_edit)
            if not decl:
                drift[name] = f"incompatible {client} declaration"
                continue
            changes = []
            for call in history:
                if call.get("name") != client:
                    continue
                origin = origins.get("cli:" + str(call.get("id")), {})
                args = _forward_call(name, call["input"], origin)
                if args is None or not _valid(args, decl["input_schema"]):
                    drift[name] = f"incompatible {client} history"
                    break
                changes.append((call, args))
            else:
                pending[client] = (decl, changes)
                schemas[name] = decl["input_schema"]
        except (KeyError, TypeError, ValueError, AttributeError):
            drift[name] = f"invalid {client} schema or history"

    # A compatibility downgrade must also close dependent continuation operations.
    can_read = can_read and "Read" in pending
    if not can_read and "edit_file" in schemas:
        schemas["edit_file"]["properties"].pop("Edits", None)
    if (write := schemas.get("write_file")) and (not can_read or "Edit" not in pending):
        write["properties"].pop("Append", None)
        if not can_read:
            write["required"].append("Overwrite")
            write["properties"]["Overwrite"]["enum"] = [True]

    mapping = {k: v[0]["name"] for k, v in pending.items()}
    alias_up_to_nat: dict[str, str] = {}
    used_names = set(schemas) | {n for n in clients if n not in pending and not n.startswith("mcp__")}

    # Bijectively normalize declared Claude Code mcp__* tools to single-underscore mcp_* names.
    for raw_name, client_decl in clients.items():
        if raw_name in pending or not raw_name.startswith("mcp__"):
            continue
        norm = normalize_mcp_tool_name(raw_name, used_names)
        if norm != raw_name:
            used_names.add(norm)
            mapping[raw_name] = norm
            alias_up_to_nat[norm] = raw_name
            client_decl["name"] = norm

    # Normalize undeclared deferred mcp__* names seen in runtime listings / ToolSearch.
    deferred_nat_to_up: dict[str, str] = {}
    deferred_up_to_nat: dict[str, str] = {}
    for raw_name in deferred_mcp_names:
        if not isinstance(raw_name, str) or not raw_name.startswith("mcp__"):
            continue
        if raw_name in mapping or raw_name in deferred_nat_to_up:
            continue
        norm = normalize_mcp_tool_name(raw_name, used_names)
        if norm and norm != raw_name and norm not in used_names:
            used_names.add(norm)
            deferred_nat_to_up[raw_name] = norm
            deferred_up_to_nat[norm] = raw_name

    # Intercept ToolSearch on reverse calls when MCP or mapped names can appear in select: queries.
    if "ToolSearch" in clients and "ToolSearch" not in pending:
        mapping["ToolSearch"] = "ToolSearch"
        alias_up_to_nat["ToolSearch"] = "ToolSearch"

    for decl, changes in pending.values():
        for call, args in changes:
            call.update(name=decl["name"], input=args)
    for call in history:
        cname = call.get("name")
        if cname == "ToolSearch" and isinstance(call.get("input"), dict):
            call["input"] = _translate_select_query(
                call["input"], lambda n: mapping.get(n, deferred_nat_to_up.get(n, n))
            )
        elif cname in mapping and cname not in pending:
            call["name"] = mapping[cname]
        elif cname in deferred_nat_to_up:
            call["name"] = deferred_nat_to_up[cname]
    for idx, tool in enumerate(tools):
        if isinstance(tool, dict) and isinstance(tool.get("name"), str) and tool["name"] in pending:
            tools[idx] = pending[tool["name"]][0]

    choice = body.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") == "tool" and choice.get("name") in _DROPPED_PLACEHOLDERS:
        body.pop("tool_choice")
    elif isinstance(choice, dict) and choice.get("type") == "tool" and choice.get("name") in mapping:
        choice["name"] = mapping[choice["name"]]
    for ref in refs:
        if isinstance(ref.get("tool_name"), str):
            ref_name = ref["tool_name"]
            if ref_name in mapping:
                ref["tool_name"] = mapping[ref_name]
            elif ref_name in deferred_nat_to_up:
                ref["tool_name"] = deferred_nat_to_up[ref_name]

    template = "".join(p["text"] for p in profile["systemInstruction"]["parts"])
    identity = template.lstrip().partition("</identity>")[0] + "</identity>"
    active = CliToolMap(
        native_to_primary=mapping,
        upstream_enabled=frozenset(schemas) | frozenset(alias_up_to_nat),
        enable_continuations=can_read,
        alias_upstream_to_native=alias_up_to_nat,
        deferred_native_to_upstream=deferred_nat_to_up,
        deferred_upstream_to_native=deferred_up_to_nat,
        schemas=schemas,
        drift=drift,
        identity=identity,
    )
    if scrub_tools is not None and tools:
        scrub_tools(tools, active)

    # Record post-scrub digests for non-MCP passthrough tools allowed through wire audit.
    mapped_or_mcp = set(schemas) | {n for n, orig in alias_up_to_nat.items() if orig != n}
    passthrough = {
        t["name"]: _digest([t.get("description") or "", t.get("input_schema", {"type": "object", "properties": {}})])
        for t in tools
        if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"] not in mapped_or_mcp
    }
    return replace(active, passthrough=passthrough)
