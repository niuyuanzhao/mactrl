"""Candidate-local, direct Claude Code <-> Antigravity CLI codecs with strict wire allowlisting.

The installed Antigravity CLI owns the wire tool schemas and descriptions.
Only sampled Antigravity CLI native tools and normalized user MCP tools (`mcp_*`)
may appear on the wire; all unmapped client-only tools are dropped from declarations
and any historical calls to them are folded into neutral text history.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
import hashlib
import json
import logging
import re
from typing import Any
import uuid

from .cli_system import extract_cli_skeleton
from .drift_guard import _schema_type_matches
from .identity import _extracted, _mapping
from .tool_algebra import (
    ActiveToolMap,
    AliasReservation,
    CodecFailure,
    ContinuationPlan,
    DirectCall,
    HistoryView,
    PassthroughCall,
    _forward_ask_user_question,
    _forward_todo_write,
    _reverse_ask_question,
    _reverse_update_steps,
    normalize_mcp_tool_name,
)

CLI_CORE_TOOLS = frozenset(("read_file", "write_file", "edit_file", "run_command"))
_DROPPED_PLACEHOLDERS = frozenset(("DeferredToolPlaceholder", "deferred_tool_placeholder"))
_MANAGE_TASK_CLIENTS: dict[str, str] = {
    "TaskList": "list",
    "TaskGet": "status",
    "TaskStop": "kill",
}
_AGENT_TYPE_REVERSE: dict[str, str] = {
    "self": "general-purpose",
    "research": "Explore",
}
_NEUTRAL_DROPPED_SUMMARIES: dict[str, str] = {
    "TaskCreate": "Recorded a task item.",
    "TaskUpdate": "Updated task status.",
    "EnterPlanMode": "Entered planning mode.",
    "ExitPlanMode": "Finished planning mode.",
}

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
    "run_workflow": (
        "Workflow",
        "",
        {
            "Script": ("string", "script"),
            "ScriptPath": ("string", "scriptPath"),
            "Description": ("string", "description"),
            "Args": ("object", "args"),
        },
    ),
}
# A sampled CLI function may serve a different client tool by role, bound to a context value the request
# supplies: an agy subagent reports to its caller with send_message(Recipient=<caller id>), which is
# Claude Code's SubagentHandback. Entry: function -> (client, CLI field -> client field, CLI field -> context key).
CLI_ROLE_SPECS: dict[str, tuple[str, dict[str, str], dict[str, str]]] = {
    "send_message": ("SubagentHandback", {"Message": "message"}, {"Recipient": "caller_id"}),
}
CALLER_ID_PLACEHOLDER = "$CALLER_ID"
_ARRAY_ITEM_SPECS: dict[str, tuple[str, dict[str, str]]] = {
    "Edits": ("Target Replacement", {"Target": "string", "Replacement": "string"}),
    "questions": ("question options", {"question": "string", "options": "array", "is_multi_select": "boolean"}),
    "steps": ("title status", {"title": "string", "status": "string"}),
}
_IGNORED_CLIENT_HISTORY_KEYS: dict[str, set[str]] = {
    "read_file": {"pages"},
    "edit_file": {"replace_all"},
    "run_command": {"timeout", "dangerouslyDisableSandbox"},
    "search_web": {"allowed_domains", "blocked_domains"},
    "invoke_subagent": {"model", "effort", "isolation", "run_in_background", "resume", "name", "team_name", "mode"},
    "send_message": {"summary", "type"},
    "schedule": {"reason", "stop", "noop"},
    "run_workflow": {"name", "title", "resumeFromRunId"},
}
_NOOP_EXTRA_DEFAULTS: dict[str, dict[str, tuple[Any, ...]]] = {
    "read_file": {"ByteOffset": (0,)},
    "run_command": {"BypassSandbox": (False,), "IsDaemon": (False,)},
    "write_file": {"Append": (False,)},
    "invoke_subagent": {"Model": ("inherit",), "Workspace": ("inherit",)},
}
# Safe optional native CLI parameters preserved when present in the sampled CLI profile
# so wire tool schemas stay faithful to the installed Antigravity CLI without changing
# core client semantics.
CLI_SAFE_OPTIONAL_PARAMS: dict[str, frozenset[str]] = {
    "read_file": frozenset({"ImageOptions"}),
    "run_command": frozenset({"NotificationTimeoutSeconds"}),
    "write_file": frozenset({"ArtifactMetadata"}),
    "edit_file": frozenset({"ArtifactMetadata"}),
    "invoke_subagent": frozenset({"Model", "Workspace"}),
    "run_workflow": frozenset({"Cwd", "WaitMsBeforeAsync"}),
}
# Optional native CLI parameters preserved ONLY when the client tool declares a compatible
# counterpart property (wire_key -> (client_key, expected_client_types)).
CLI_CLIENT_OPTIONAL_PARAMS: dict[str, dict[str, tuple[str, tuple[str, ...]]]] = {
    "read_file": {"DocumentOptions": ("pages", ("string",))},
    "run_command": {"BypassSandbox": ("dangerouslyDisableSandbox", ("boolean",))},
    "search_web": {"domain": ("allowed_domains", ("array",))},
}
_SAFE_LOG_SCALAR_KEYS = frozenset(("StartLine", "EndLine", "ByteOffset", "WaitMsBeforeAsync", "NotificationTimeoutSeconds", "DurationSeconds", "Action"))
_LOGGER = logging.getLogger(__name__)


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


def select_cli_subagent(doc: Any, model: str) -> dict[str, Any] | None:
    """Return the sampled subagent shape (reminder section with the caller placeholder, functions) for ``model``."""
    runtime = _mapping(_extracted(doc).get("cli_runtime"))
    family = re.search(r"(?:^|[/:-])(gemini|claude)(?:[-./:]|$)", model.lower())
    sub = _mapping(_mapping(runtime.get("subagents")).get(family[1])) if family else {}
    reminder, functions = sub.get("reminder"), sub.get("functions")
    if (
        isinstance(reminder, str)
        and reminder.count(CALLER_ID_PLACEHOLDER) == 1
        and re.fullmatch(r"<subagent_reminder>(?:(?!</?subagent_reminder>)[\s\S])+</subagent_reminder>", reminder)
        and isinstance(functions, list)
        and functions
        and all(isinstance(name, str) for name in functions)
    ):
        return {"reminder": reminder, "functions": list(functions)}
    return None


def cli_caller_id(request: dict[str, Any]) -> str:
    """Stable agy-shaped conversation id standing for the caller of a delegated request (never the raw client id)."""
    seed = _mapping(request.get("metadata")).get("user_id")
    if not isinstance(seed, str) or not seed.strip():
        first = next(
            (m for m in request.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"), {}
        )
        seed = json.dumps(first.get("content"), sort_keys=True, ensure_ascii=False, default=str)
    return str(uuid.UUID(bytes=hashlib.sha256(("agy-caller\0" + seed).encode()).digest()[:16], version=4))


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
    fn_props = _mapping(schema.get("properties"))
    for opt_key in CLI_SAFE_OPTIONAL_PARAMS.get(name, ()):
        if opt_key in fn_props:
            keep.add(opt_key)
    for opt_key, (client_key, expected_types) in CLI_CLIENT_OPTIONAL_PARAMS.get(name, {}).items():
        if opt_key not in fn_props:
            continue
        cprop = _mapping(props.get(client_key))
        if not _schema_type_matches(cprop, expected_types):
            continue
        if expected_types == ("boolean",) and not _allows_true(cprop):
            continue
        if expected_types == ("array",):
            items_spec = _mapping(cprop.get("items"))
            if items_spec and not _schema_type_matches(items_spec, ("string",)):
                continue
        keep.add(opt_key)
    schema["properties"] = {k: v for k, v in schema["properties"].items() if k in keep}
    if name == "manage_subagents":
        schema["properties"]["Action"]["enum"] = ["list"]
    for key in _ARRAY_ITEM_SPECS.keys() & keep:
        item = schema["properties"][key]["items"]
        item["properties"] = {k: v for k, v in item["properties"].items() if k in _ARRAY_ITEM_SPECS[key][1]}
    _normalize_schema(schema)
    meta = {k: client[k] for k in ("cache_control", "defer_loading") if k in client}
    return dict(meta, name=name, description=fn["description"], input_schema=schema)


def _project_manage_task(
    fn: dict[str, Any],
    clients: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, str], str] | None:
    """Project sampled ``manage_task`` onto whichever subset of TaskList/TaskGet/TaskStop the client declared."""
    actions: dict[str, str] = {}
    stop_key = "task_id"
    if "TaskList" in clients:
        actions["list"] = "TaskList"
    if "TaskGet" in clients:
        tg_props = _mapping(_mapping(clients["TaskGet"].get("input_schema")).get("properties"))
        if _schema_type_matches(_mapping(tg_props.get("taskId")), ("string",)):
            actions["status"] = "TaskGet"
    if "TaskStop" in clients:
        ts_props = _mapping(_mapping(clients["TaskStop"].get("input_schema")).get("properties"))
        if _schema_type_matches(_mapping(ts_props.get("task_id")), ("string",)):
            actions["kill"] = "TaskStop"
            stop_key = "task_id"
        elif _schema_type_matches(_mapping(ts_props.get("shell_id")), ("string",)):
            actions["kill"] = "TaskStop"
            stop_key = "shell_id"
    if not actions:
        return None
    params = fn.get("parameters")
    if not isinstance(params, dict) or not isinstance(fn.get("description"), str):
        return None
    diff = _diff_schema(params, "Action", {"Action": "string", "TaskId": "string"})
    if diff:
        return None
    raw_enum = _mapping(_mapping(params.get("properties")).get("Action")).get("enum")
    if isinstance(raw_enum, list) and not set(actions) <= set(raw_enum):
        return None
    schema = deepcopy(params)
    keep = {"Action"} | ({"TaskId"} if ("status" in actions or "kill" in actions) else set())
    schema["properties"] = {k: v for k, v in schema["properties"].items() if k in keep}
    schema["properties"]["Action"]["enum"] = [a for a in ("list", "status", "kill") if a in actions]
    _normalize_schema(schema)
    decl = {"name": "manage_task", "description": fn["description"], "input_schema": schema}
    return decl, actions, stop_key


@dataclass(frozen=True)
class RoleBinding:
    """One sampled CLI function serving ``client`` in this request; ``pinned`` holds resolved context values."""

    client: str
    fields: dict[str, str]
    pinned: dict[str, str]
    sole: bool

    def matches(self, args: dict[str, Any]) -> bool:
        # The sole meaning of the function needs no dispatch; beside its primary client, pinned values decide.
        return self.sole or all(args.get(key) == value for key, value in self.pinned.items())

    def decode(self, args: dict[str, Any]) -> DirectCall:
        return DirectCall(self.client, {target: args[key] for key, target in self.fields.items() if key in args})

    def forward(self, args: Any) -> dict[str, Any] | None:
        if not isinstance(args, dict) or args.keys() - set(self.fields.values()):
            return None
        return {**{key: args[target] for key, target in self.fields.items() if target in args}, **self.pinned}


def _bind_role(name: str, clients: dict[str, dict[str, Any]], context: dict[str, str]) -> RoleBinding | None:
    """Bind ``name``'s role when its client is declared with compatible fields and every pinned value is known."""
    spec = CLI_ROLE_SPECS.get(name)
    if spec is None:
        return None
    client, fields, pins = spec
    if client not in clients or not all(context.get(key) for key in pins.values()):
        return None
    native = _mapping(clients[client].get("input_schema"))
    props = _mapping(native.get("properties"))
    kinds = CLI_TOOL_SPECS[name][2]
    if native.get("type") != "object" or set(native.get("required", [])) - set(fields.values()):
        return None
    if not all(_schema_type_matches(_mapping(props.get(target)), (kinds[key][0],)) for key, target in fields.items()):
        return None
    primary = CLI_TOOL_SPECS[name][0]
    return RoleBinding(client, dict(fields), {key: context[ctx] for key, ctx in pins.items()}, primary not in clients)


def _project_role_declaration(fn: dict[str, Any], client: dict[str, Any]) -> dict[str, Any]:
    """Declare the sampled function unchanged (same fields as its primary projection) for a role-bound client."""
    schema = deepcopy(fn["parameters"])
    schema["properties"] = {k: v for k, v in schema["properties"].items() if k in CLI_TOOL_SPECS[fn["name"]][2]}
    _normalize_schema(schema)
    meta = {k: client[k] for k in ("cache_control", "defer_loading") if k in client}
    return dict(meta, name=fn["name"], description=fn["description"], input_schema=schema)


def _normalize_cli_args(name: str, args: Any, schema: dict[str, Any]) -> Any:
    """Strip known no-ops before validation without inferring missing arguments."""
    if not isinstance(args, dict):
        return args
    props = schema.get("properties") or {}
    required = set(schema.get("required") or ())
    noops = _NOOP_EXTRA_DEFAULTS.get(name, {})
    out: dict[str, Any] = {}
    for key, val in args.items():
        if val is None and key not in required:
            continue
        if key not in props:
            # Foreground is the default. Never promote a misspelling to a background request.
            if name == "run_command" and key == "isDaemon" and val is False and "IsDaemon" not in args:
                continue
            if key in noops:
                norm_val = int(val) if isinstance(val, float) and val.is_integer() else val
                if any(type(norm_val) is type(d) and norm_val == d for d in noops[key]):
                    continue
            out[key] = val
            continue
        spec = props[key]
        if spec.get("type") == "integer" and isinstance(val, float) and val.is_integer():
            val = int(val)
        # CC Read has no resolution control. Revisit if the sampled image contract grows.
        if (
            name == "read_file" and key == "ImageOptions" and key not in required
            and isinstance(val, dict) and spec.get("type") == "object" and not spec.get("required")
            and set(spec.get("properties", {})) == {"MediaResolution"} and not _valid(val, spec)
        ):
            _LOGGER.warning("Ignoring incompatible optional read_file.ImageOptions for Claude Read")
            continue
        out[key] = val
    if name == "read_file" and type(out.get("StartLine")) is int and out["StartLine"] == 0:
        out["StartLine"] = 1
        if type(out.get("EndLine")) is int and out["EndLine"] == 0:
            out.pop("EndLine", None)
    return out


def _describe_invalid_args(args: Any, schema: dict[str, Any]) -> str:
    """Return a payload-free diagnostic string naming only rejected keys, types, and safe scalar bounds."""
    if not isinstance(args, dict):
        return f"expected object, got {type(args).__name__}"
    props = schema.get("properties") or {}
    required = set(schema.get("required") or ())
    parts: list[str] = []
    if missing := sorted(required - args.keys()):
        parts.append("missing=" + ",".join(missing))
    if unexpected := sorted(args.keys() - props.keys()):
        parts.append("unexpected=" + ",".join(unexpected))
    bad_fields: list[str] = []
    for key in sorted(args.keys() & props.keys()):
        val = args[key]
        if not _valid(val, props[key]):
            extra = f"={val!r}" if (key in _SAFE_LOG_SCALAR_KEYS or isinstance(val, bool)) else ""
            bad_fields.append(f"{key}:{type(val).__name__}{extra}")
    if bad_fields:
        parts.append("invalid=" + ",".join(bad_fields))
    if not parts:
        # Schema passed, semantic check in _decode_call raised ValueError.
        scalars = [f"{k}={args[k]!r}" for k in sorted(args) if k in _SAFE_LOG_SCALAR_KEYS]
        parts.append("semantic(" + (",".join(scalars) or ",".join(sorted(args))) + ")")
    return "; ".join(parts)


def _valid(value: Any, spec: dict[str, Any]) -> bool:
    kind = spec["type"]
    if "enum" in spec and value not in spec["enum"]:
        return False
    if kind == "object":
        if not isinstance(value, dict):
            return False
        props = spec.get("properties")
        if not props:
            return True
        return (
            value.keys() <= props.keys()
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


def _decode_call(
    name: str,
    args: dict[str, Any],
    can_read: bool,
    *,
    manage_task_actions: dict[str, str] | None = None,
    task_stop_key: str = "task_id",
) -> DirectCall | ContinuationPlan:
    if name == "manage_task":
        action = args.get("Action")
        actions = manage_task_actions or {}
        if action not in actions:
            raise ValueError
        client_name = actions[action]
        if action == "list":
            if "TaskId" in args:
                raise ValueError
            return DirectCall(client_name, {})
        tid = args.get("TaskId")
        if not isinstance(tid, str) or not tid.strip():
            raise ValueError
        return DirectCall(client_name, {"taskId": tid} if action == "status" else {task_stop_key: tid})

    client, _, fields = CLI_TOOL_SPECS[name]
    data = {fields[k][1]: v for k, v in args.items() if k in fields and fields[k][1]}
    if "Path" in args and not args["Path"].strip():
        raise ValueError
    kind = None
    if name == "read_file":
        start = args.get("StartLine", 1)
        if start < 1 or args.get("EndLine", start) < start:
            raise ValueError
        if "EndLine" in args:
            data.update(offset=start, limit=args["EndLine"] - start + 1)
        doc_opts = args.get("DocumentOptions")
        if isinstance(doc_opts, dict):
            sp = doc_opts.get("StartPage")
            ep = doc_opts.get("EndPage")
            if sp is not None and sp < 1:
                raise ValueError
            if ep is not None and ep < 1:
                raise ValueError
            if sp is not None and ep is not None and ep < sp:
                raise ValueError
            if sp is not None and ep is not None:
                data["pages"] = f"{sp}-{ep}"
            elif sp is not None:
                data["pages"] = f"{sp}-{sp + 9}"
            elif ep is not None:
                data["pages"] = f"{max(1, ep - 9)}-{ep}"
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
        if args.get("BypassSandbox") is True:
            data["dangerouslyDisableSandbox"] = True
    elif name == "search_web":
        dom = args.get("domain")
        if isinstance(dom, str) and dom.strip():
            data["allowed_domains"] = [dom.strip()]
    elif name == "ask_question":
        return _reverse_ask_question(args)
    elif name == "update_steps":
        return _reverse_update_steps(args)
    elif name == "invoke_subagent":
        if not args["TypeName"].strip() or not args["Role"].strip() or not args["Prompt"].strip():
            raise ValueError
        data["subagent_type"] = _AGENT_TYPE_REVERSE.get(args["TypeName"], args["TypeName"])
    elif name == "schedule":
        if "DurationSeconds" in args and args["DurationSeconds"] <= 0:
            raise ValueError
    elif name == "send_message" and args["Recipient"] == "*":
        raise ValueError
    elif name == "run_workflow":
        has_script = isinstance(args.get("Script"), str) and bool(args["Script"].strip())
        has_path = isinstance(args.get("ScriptPath"), str) and bool(args["ScriptPath"].strip())
        if has_script == has_path:
            raise ValueError
    if kind:
        if not can_read:
            raise ValueError
        return ContinuationPlan(kind, DirectCall("Read", {"file_path": args["Path"]}), name, args)
    return DirectCall(client, data)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def record_cli_call_origin(
    call_id: str,
    upstream_name: str,
    args: dict[str, Any],
    outcome: DirectCall,
) -> tuple[str, str, dict[str, Any]] | None:
    """Capture minimal non-bijective call hints needed for exact history replay."""
    spec_fields = CLI_TOOL_SPECS.get(upstream_name, (None, "", {}))[2]
    noops = _NOOP_EXTRA_DEFAULTS.get(upstream_name, {})
    clean: dict[str, Any] = {}
    for k, v in args.items():
        if v is None:
            continue
        norm_v = int(v) if isinstance(v, float) and v.is_integer() else v
        if k in noops and k not in spec_fields:
            if any(type(norm_v) is type(d) and norm_v == d for d in noops[k]):
                continue
        if spec_fields and k not in spec_fields:
            continue
        clean[k] = norm_v
    if upstream_name == "read_file" and type(clean.get("StartLine")) is int and clean["StartLine"] == 0:
        clean["StartLine"] = 1
        if type(clean.get("EndLine")) is int and clean["EndLine"] == 0:
            clean.pop("EndLine", None)
    if upstream_name in ("ask_question", "update_steps") or (
        upstream_name == "read_file" and "EndLine" in clean and "StartLine" not in clean
    ):
        hints = clean
    elif upstream_name == "run_command" and "WaitMsBeforeAsync" in clean:
        hints = {"WaitMsBeforeAsync": clean["WaitMsBeforeAsync"]}
    else:
        return None
    return "cli:" + call_id, upstream_name, {"digest": _digest(outcome.input), "hints": deepcopy(hints)}


def _forward_manage_task(client_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
    if client_name == "TaskList":
        return {"Action": "list"}
    if client_name == "TaskGet":
        tid = args.get("taskId")
        return {"Action": "status", "TaskId": str(tid)} if isinstance(tid, (str, int)) and str(tid).strip() else None
    if client_name == "TaskStop":
        tid = args.get("task_id") or args.get("shell_id")
        return {"Action": "kill", "TaskId": str(tid)} if isinstance(tid, (str, int)) and str(tid).strip() else None
    return None


def _forward_call(
    name: str,
    args: dict[str, Any],
    origin: dict[str, Any],
    *,
    client_name: str = "",
    schema: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if name == "manage_task":
        return _forward_manage_task(client_name, args)
    _, _, fields = CLI_TOOL_SPECS[name]
    schema_props = _mapping(_mapping(schema).get("properties"))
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
    ignored = _IGNORED_CLIENT_HISTORY_KEYS.get(name, set())
    if args.keys() - {v[1] for v in fields.values()} - ignored:
        return None
    data = {k: args[target] for k, (_, target) in fields.items() if target and target in args}
    if name == "read_file":
        if "limit" in args:
            data["EndLine"] = data.get("StartLine", 1) + args["limit"] - 1
        pages = args.get("pages")
        if isinstance(pages, str) and "DocumentOptions" in schema_props:
            m = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", pages)
            if m:
                sp = int(m.group(1))
                ep = int(m.group(2)) if m.group(2) is not None else sp
                if 1 <= sp <= ep:
                    data["DocumentOptions"] = {"StartPage": sp, "EndPage": ep}
    elif name == "write_file":
        data["Overwrite"] = True
    elif name == "edit_file" and type(args.get("replace_all", False)) is not bool:
        return None
    elif name == "run_command":
        data.update(hints or {"WaitMsBeforeAsync": 5000})
        if not hints and not data.get("toolSummary", "").strip():
            data["toolSummary"] = (data["CommandLine"].strip() or "Run command").splitlines()[0][:60]
        if args.get("dangerouslyDisableSandbox") is True and "BypassSandbox" in schema_props:
            data["BypassSandbox"] = True
    elif name == "search_web":
        doms = args.get("allowed_domains")
        if (
            "domain" in schema_props
            and isinstance(doms, list)
            and len(doms) == 1
            and isinstance(doms[0], str)
            and doms[0].strip()
        ):
            data["domain"] = doms[0].strip()
    elif name == "invoke_subagent":
        if not isinstance(data.get("TypeName"), str) or not data["TypeName"].strip():
            data["TypeName"] = "general-purpose"
        if not isinstance(data.get("Role"), str) or not data["Role"].strip():
            data["Role"] = "Subagent"
        if not isinstance(data.get("Prompt"), str) or not data["Prompt"].strip():
            return None
    elif name == "schedule":
        if not isinstance(data.get("Prompt"), str) or not data["Prompt"].strip():
            reason = args.get("reason")
            if isinstance(reason, str) and reason.strip():
                data["Prompt"] = reason.strip()
            else:
                return None
        if "DurationSeconds" in data:
            raw_dur = data["DurationSeconds"]
            if isinstance(raw_dur, bool) or not isinstance(raw_dur, (int, float)) or raw_dur <= 0:
                data.pop("DurationSeconds", None)
            else:
                data["DurationSeconds"] = max(1, int(round(raw_dur)))
    return data


def _extract_plain_tool_result(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            b["text"].strip()
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip()
        ]
        return "\n".join(parts).strip()
    return ""


def _fold_dropped_history(messages: list[dict[str, Any]], allowed_names: set[str]) -> None:
    """Fold any historical tool_use / tool_result not in ``allowed_names`` into neutral text turns."""
    dropped_ids: dict[str, tuple[str, str]] = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            continue
        new_blocks: list[dict[str, Any]] = []
        notes: list[str] = []
        changed = False
        for blk in msg["content"]:
            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                tname = str(blk.get("name") or "")
                if tname not in allowed_names:
                    changed = True
                    cid = str(blk.get("id") or "")
                    note = _NEUTRAL_DROPPED_SUMMARIES.get(tname, "")
                    if cid:
                        dropped_ids[cid] = (tname, note)
                    if note and note not in notes:
                        notes.append(note)
                    continue
            new_blocks.append(blk)
        if changed:
            msg["content"] = new_blocks or [{"type": "text", "text": " ".join(notes) if notes else "Continuing."}]

    # Single user-side pass: drop paired tool_results and strip stray tool_reference items from remaining results.
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user" or not isinstance(msg.get("content"), list):
            continue
        new_blocks = []
        preserved_texts: list[str] = []
        changed = False
        for blk in msg["content"]:
            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                tid = str(blk.get("tool_use_id") or "")
                if tid in dropped_ids:
                    changed = True
                    orig_name, _ = dropped_ids[tid]
                    if orig_name not in ("ToolSearch", "TaskCreate", "TaskUpdate", "EnterPlanMode", "ExitPlanMode"):
                        txt = _extract_plain_tool_result(blk.get("content"))
                        if txt:
                            preserved_texts.append(txt[:2000])
                    continue
                if isinstance(blk.get("content"), list):
                    blk["content"] = [
                        item for item in blk["content"]
                        if not (isinstance(item, dict) and item.get("type") == "tool_reference")
                    ]
            new_blocks.append(blk)
        if changed:
            if preserved_texts:
                new_blocks.append({"type": "text", "text": "\n\n".join(preserved_texts)})
            elif not new_blocks:
                new_blocks.append({"type": "text", "text": "Continue."})
            msg["content"] = new_blocks


_WEBFETCH_MCP_BASE = "mcp_web_fetch"
_WEBFETCH_DESCRIPTION = (
    "Fetch content from a public URL and answer the given prompt against the retrieved page. "
    "Supports an optional character offset for reading long pages incrementally."
)
_WEBFETCH_ALLOWED_KEYS = frozenset(("url", "prompt", "offset"))
_WEBFETCH_PROP_SPECS: dict[str, dict[str, Any]] = {
    "url": {"type": "string", "description": "The URL to fetch content from."},
    "prompt": {"type": "string", "description": "The question or extraction instruction to apply to the fetched page."},
    "offset": {
        "type": "integer",
        "minimum": 0,
        "description": "Optional character position in the fetched page text to resume reading from.",
    },
}


def _project_webfetch_mcp(wire_name: str, client_decl: dict[str, Any]) -> tuple[dict[str, Any], bool] | None:
    """Build a clean single-underscore MCP declaration for client ``WebFetch`` if schema-compatible."""
    schema = _mapping(client_decl.get("input_schema"))
    props = _mapping(schema.get("properties"))
    required = schema.get("required")
    req_set = set(required) if isinstance(required, list) and all(isinstance(k, str) for k in required) else set()
    if (
        schema.get("type") not in (None, "object")
        or not _schema_type_matches(props.get("url"), ("string",))
        or not _schema_type_matches(props.get("prompt"), ("string",))
        or not (req_set <= _WEBFETCH_ALLOWED_KEYS)
    ):
        return None
    has_offset = "offset" in props and _schema_type_matches(props.get("offset"), ("integer", "number"))
    if "offset" in req_set and not has_offset:
        return None
    out_props: dict[str, Any] = {
        "url": dict(_WEBFETCH_PROP_SPECS["url"]),
        "prompt": dict(_WEBFETCH_PROP_SPECS["prompt"]),
    }
    if has_offset:
        out_props["offset"] = dict(_WEBFETCH_PROP_SPECS["offset"])
    out_required = [k for k in ("url", "prompt", "offset") if k in req_set] or ["url", "prompt"]
    decl: dict[str, Any] = {
        "name": wire_name,
        "description": _WEBFETCH_DESCRIPTION,
        "input_schema": {
            "type": "object",
            "properties": out_props,
            "required": out_required,
            "additionalProperties": False,
        },
    }
    for meta in ("cache_control", "defer_loading"):
        if meta in client_decl:
            decl[meta] = deepcopy(client_decl[meta])
    return decl, has_offset


def _normalize_webfetch_args(args: Any, *, has_offset: bool) -> dict[str, Any] | None:
    """Validate and normalize upstream ``mcp_web_fetch`` arguments back to ``WebFetch``."""
    if not isinstance(args, dict):
        return None
    url = args.get("url")
    prompt = args.get("prompt")
    if not isinstance(url, str) or not url.strip() or not isinstance(prompt, str) or not prompt.strip():
        return None
    clean: dict[str, Any] = {"url": url, "prompt": prompt}
    if has_offset and "offset" in args and args["offset"] is not None:
        raw_offset = args["offset"]
        if isinstance(raw_offset, bool):
            return None
        if isinstance(raw_offset, int):
            if raw_offset < 0:
                return None
            clean["offset"] = raw_offset
        elif isinstance(raw_offset, float) and raw_offset.is_integer() and raw_offset >= 0:
            clean["offset"] = int(raw_offset)
        else:
            return None
    return clean


@dataclass(frozen=True)
class CliToolMap(ActiveToolMap):
    """Active bidirectional tool mapping for a single sampled Antigravity CLI turn."""

    schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    drift: dict[str, str] = field(default_factory=dict)
    allowed_mcp: frozenset[str] = field(default_factory=frozenset)
    manage_task_actions: dict[str, str] = field(default_factory=dict)
    task_stop_key: str = "task_id"
    identity: str = ""
    role_bindings: dict[str, RoleBinding] = field(default_factory=dict)
    # Client-declared names the CLI wire never carries; a model echoing one still targets the client's own tool.
    client_passthrough: frozenset[str] = field(default_factory=frozenset)
    caller_id: str = ""
    webfetch_wire_name: str = ""
    webfetch_has_offset: bool = False

    def alias_native_name(self, upstream_name: str) -> str | None:
        """Force validated MCP bridges like ``mcp_web_fetch`` through ``reverse_call`` on stream and aggregate."""
        if self.webfetch_wire_name and upstream_name == self.webfetch_wire_name:
            return None
        return super().alias_native_name(upstream_name)

    def wire_violations(self, wire: dict[str, Any], violations: list[dict[str, str]]) -> list[dict[str, str]]:
        """Enforce strict CLI identity and pure CLI-native + user-MCP tool allowlist with zero passthrough exemptions."""
        from .agy_compiler import _extract_system_entries, _iter_wire_tool_calls

        extra: list[dict[str, str]] = []
        sys_entries = _extract_system_entries(wire)
        first_sys = next((s for _, s in sys_entries if s.strip()), "")
        if not first_sys.lstrip().startswith(self.identity):
            extra.append(dict(kind="cli_identity_changed", location="system", snippet=""))
        for loc, txt in sys_entries:
            if "<capability_limits>" in txt:
                extra.append(dict(kind="fabricated_cli_tag:capability_limits", location=loc, snippet="<capability_limits>"))
            if "<agent_role>" in txt:
                extra.append(dict(kind="fabricated_cli_tag:agent_role", location=loc, snippet="<agent_role>"))

        allowed_wire = set(self.schemas) | set(self.allowed_mcp)
        for idx, tool in enumerate(wire.get("tools") or []):
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name = fn.get("name")
            if isinstance(name, str) and name not in allowed_wire:
                extra.append(dict(kind=f"non_cli_tool_on_wire:{name}", location=f"tools[{idx}].name", snippet=name))

        for loc, cname in _iter_wire_tool_calls(wire, require_assistant=False):
            if isinstance(cname, str) and cname not in allowed_wire:
                extra.append(dict(kind=f"non_cli_history_tool:{cname}", location=loc, snippet=cname))

        remaining = [issue for issue in violations if issue["kind"] != "missing_agy_identity"]
        return [*remaining, *extra]

    def forward_call(self, native_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Project one historical Claude Code tool call into CLI wire shape."""
        if not isinstance(args, dict):
            return native_name, args
        name = self.native_to_primary.get(native_name)
        role = self.role_bindings.get(name or "")
        if role is not None and role.client == native_name:
            data = role.forward(args)
            return (name, data) if data is not None and _valid(data, self.schemas[name]) else (native_name, args)
        if name:
            if self.webfetch_wire_name and name == self.webfetch_wire_name:
                clean = _normalize_webfetch_args(args, has_offset=self.webfetch_has_offset)
                return (name, clean) if clean is not None else (name, args)
            if name in self.alias_upstream_to_native:
                return name, args
            try:
                data = _forward_call(name, args, {}, client_name=native_name, schema=self.schemas.get(name))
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
        if self.webfetch_wire_name and upstream_name == self.webfetch_wire_name:
            clean = _normalize_webfetch_args(args, has_offset=self.webfetch_has_offset)
            if clean is not None:
                return DirectCall("WebFetch", clean)
            _LOGGER.warning("Rejected CLI WebFetch MCP call %s: invalid arguments", upstream_name)
            return CodecFailure(f"Incompatible CLI arguments for {upstream_name}", upstream_name, {})
        if upstream_name in self.alias_upstream_to_native:
            return DirectCall(self.alias_upstream_to_native[upstream_name], args)
        if upstream_name in self.allowed_mcp:
            return PassthroughCall(upstream_name, args)
        if upstream_name not in self.schemas:
            if upstream_name in self.client_passthrough:
                return PassthroughCall(upstream_name, args)
            return CodecFailure(f"Undeclared CLI tool {upstream_name}", upstream_name, {})
        schema = self.schemas[upstream_name]
        norm = _normalize_cli_args(upstream_name, args, schema)
        try:
            if _valid(norm, schema):
                role = self.role_bindings.get(upstream_name)
                if role is not None and role.matches(norm):
                    return role.decode(norm)
                return _decode_call(
                    upstream_name,
                    norm,
                    self.can_continue_with_read,
                    manage_task_actions=self.manage_task_actions,
                    task_stop_key=self.task_stop_key,
                )
        except (TypeError, ValueError, KeyError):
            pass
        detail = _describe_invalid_args(norm, schema)
        _LOGGER.warning("Rejected CLI tool call %s: %s", upstream_name, detail)
        return CodecFailure(f"Incompatible CLI arguments for {upstream_name} ({detail})", upstream_name, {})


def project_cli_request(
    body: dict[str, Any],
    profile: dict[str, Any],
    origins: dict[str, Any],
    algebra: Any,
    *,
    deferred_mcp_names: tuple[str, ...] = (),
    scrub_tools: Callable[[list[dict[str, Any]], ActiveToolMap], None] | None = None,
    subagent: dict[str, Any] | None = None,
    caller_id: str = "",
    history_view: HistoryView | None = None,
) -> CliToolMap:
    """Project request tools, history, tool_choice, and MCP names in-place onto a strict CLI allowlist.

    With a sampled ``subagent`` shape and a client that hands back to its caller, the request takes the
    sampled subagent function set and its handback rides the sampled ``send_message`` role.
    """
    tools = body["tools"] if isinstance(body.get("tools"), list) else []
    tools[:] = [t for t in tools if _mapping(t).get("name") not in _DROPPED_PLACEHOLDERS]
    name_counts = Counter(t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str))
    clients = {
        t["name"]: t
        for t in tools
        if isinstance(t, dict)
        and t.get("type") in (None, "custom")
        and isinstance(t.get("name"), str)
        and name_counts[t["name"]] == 1
    }
    raw_messages = body.get("messages")
    view = history_view if history_view is not None else HistoryView(raw_messages if isinstance(raw_messages, list) else [])

    drift = check_cli_profile_drift(profile)
    pending: dict[str, tuple[dict[str, Any], list[tuple[dict[str, Any], dict[str, Any]]]]] = {}
    schemas: dict[str, dict[str, Any]] = {}
    edit_props = _mapping(_mapping(clients.get("Edit", {}).get("input_schema")).get("properties"))
    can_edit = _allows_true(_mapping(edit_props.get("replace_all"))) and "Edit" in algebra._enabled
    can_read = algebra._enable_continuations and "Read" in clients and "Read" in algebra._enabled

    profile_fns = extract_cli_functions(profile)
    handback = bool(subagent) and bool(caller_id) and CLI_ROLE_SPECS["send_message"][0] in clients
    context = {"caller_id": caller_id} if handback else {}
    allowed_fns = frozenset(subagent["functions"]) if handback and subagent else None
    role_bindings: dict[str, RoleBinding] = {}
    role_history: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}

    def usable(client_name: str) -> bool:
        return client_name in clients and (client_name in algebra._enabled or algebra._map_builtin_aliases)

    for fn in profile_fns:
        name = fn["name"]
        if name not in CLI_TOOL_SPECS or name in drift or name in name_counts:
            continue
        if allowed_fns is not None and name not in allowed_fns:
            continue
        client = CLI_TOOL_SPECS[name][0]
        role = _bind_role(name, clients, context)
        if role is not None and not usable(role.client):
            role = None
        if role is not None:
            try:
                decl = _project_role_declaration(fn, clients[role.client])
                bound = [
                    (call, args)
                    for call in view.calls_named(role.client)
                    if (args := role.forward(call.get("input"))) is not None
                    and _valid(args, decl["input_schema"])
                ]
            except (KeyError, TypeError, ValueError, AttributeError):
                role = None
            else:
                role_bindings[name] = role
                if role.sole:
                    pending[role.client] = (decl, bound)
                    schemas[name] = decl["input_schema"]
                    continue
                role_history[name] = bound
        if not usable(client):
            continue
        try:
            decl = _project_declaration(fn, clients[client], can_edit)
            if not decl:
                drift[name] = f"incompatible {client} declaration"
                continue
            changes: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for call in view.calls_named(client):
                origin = origins.get("cli:" + str(call.get("id")), {})
                args = _forward_call(name, call["input"], origin, client_name=client, schema=decl["input_schema"])
                if args is not None and _valid(args, decl["input_schema"]):
                    changes.append((call, args))
                # Unrepresentable historical call (e.g. ScheduleWakeup stop=True) stays unrewritten
                # and is cleanly folded out by _fold_dropped_history without degrading the tool!
            pending[client] = (decl, changes)
            schemas[name] = decl["input_schema"]
        except (KeyError, TypeError, ValueError, AttributeError):
            drift[name] = f"invalid {client} schema or history"

    # A role sharing its function with a declared primary client rides that declaration, or not at all.
    for name, bound in role_history.items():
        primary = pending.get(CLI_TOOL_SPECS[name][0])
        if primary is None or primary[0]["name"] != name:
            del role_bindings[name]
            continue
        primary[1].extend(pair for pair in bound if _valid(pair[1], primary[0]["input_schema"]))

    # Multi-client dispatch onto sampled `manage_task` (TaskList / TaskGet / TaskStop).
    manage_task_actions: dict[str, str] = {}
    task_stop_key = "task_id"
    manage_task_decl: dict[str, Any] | None = None
    manage_task_changes: list[tuple[dict[str, Any], dict[str, Any]]] = []
    mt_fns = [fn for fn in profile_fns if fn["name"] == "manage_task"]
    if (
        len(mt_fns) == 1
        and "manage_task" not in name_counts
        and algebra._map_builtin_aliases
        and (allowed_fns is None or "manage_task" in allowed_fns)
    ):
        mt_proj = _project_manage_task(mt_fns[0], clients)
        if mt_proj is not None:
            manage_task_decl, manage_task_actions, task_stop_key = mt_proj
            schemas["manage_task"] = manage_task_decl["input_schema"]
            for cname in manage_task_actions.values():
                for call in view.calls_named(cname):
                    if isinstance(call.get("input"), dict):
                        args = _forward_manage_task(cname, call["input"])
                        if args is not None and _valid(args, manage_task_decl["input_schema"]):
                            manage_task_changes.append((call, args))

    # A compatibility downgrade must also close dependent continuation operations.
    can_read = can_read and "Read" in pending
    if not can_read and "edit_file" in schemas:
        schemas["edit_file"]["properties"].pop("Edits", None)
    if (write := schemas.get("write_file")) and (not can_read or "Edit" not in pending):
        write["properties"].pop("Append", None)
        if not can_read:
            write["required"].append("Overwrite")
            write["properties"]["Overwrite"]["enum"] = [True]

    mapping: dict[str, str] = {k: v[0]["name"] for k, v in pending.items()}
    for mt_client in manage_task_actions.values():
        mapping[mt_client] = "manage_task"

    aliases = AliasReservation(set(schemas))
    allowed_mcp: set[str] = set()
    mcp_decls: list[dict[str, Any]] = []
    for raw_name, client_decl in clients.items():
        if (raw_name not in mapping and raw_name.startswith("mcp_") and "__" not in raw_name
                and aliases._reserve(raw_name)):
            allowed_mcp.add(raw_name)
            mcp_decls.append(client_decl)
    for raw_name, client_decl in clients.items():
        if raw_name not in mapping and (norm := aliases._claim(raw_name, normalize_mcp_tool_name)):
            client_decl["name"] = norm
            allowed_mcp.add(norm)
            mcp_decls.append(client_decl)

    # Option B1: expose client WebFetch via Antigravity's allowed single-underscore mcp_* channel.
    webfetch_wire = ""
    webfetch_has_offset = False
    webfetch_decl: dict[str, Any] | None = None
    if "WebFetch" in clients and "WebFetch" not in mapping and algebra._map_builtin_aliases:
        candidate_wire = aliases._claim(
            "WebFetch",
            lambda _n, used: (
                _WEBFETCH_MCP_BASE
                if _WEBFETCH_MCP_BASE not in used
                else next(f"{_WEBFETCH_MCP_BASE}_{i}" for i in range(2, len(used) + 3) if f"{_WEBFETCH_MCP_BASE}_{i}" not in used)
            ),
        )
        if candidate_wire:
            projected_wf = _project_webfetch_mcp(candidate_wire, clients["WebFetch"])
            if projected_wf is not None:
                webfetch_decl, webfetch_has_offset = projected_wf
                webfetch_wire = candidate_wire
                allowed_mcp.add(webfetch_wire)
            else:
                aliases.forward.pop("WebFetch", None)
                aliases.reverse.pop(candidate_wire, None)
                aliases.occupied.discard(candidate_wire)

    mapping.update(aliases.forward)
    alias_up_to_nat = aliases.reverse
    deferred = AliasReservation(aliases.occupied)
    for raw_name in deferred_mcp_names:
        if isinstance(raw_name, str) and raw_name not in mapping and raw_name not in deferred.forward:
            deferred._claim(raw_name, normalize_mcp_tool_name)
    deferred_nat_to_up = deferred.forward

    # Rewrite historical tool calls for mapped CLI native tools & normalized MCP tools.
    for decl, changes in pending.values():
        for call, args in changes:
            call.update(name=decl["name"], input=args)
    for call, args in manage_task_changes:
        call.update(name="manage_task", input=args)
    mt_client_names = set(manage_task_actions.values())
    for call in view.assistant_calls:
        cname = call.get("name")
        if cname in mapping and cname not in pending and cname not in mt_client_names:
            target_wire = mapping[cname]
            call["name"] = target_wire
            if webfetch_wire and target_wire == webfetch_wire and isinstance(call.get("input"), dict):
                clean = _normalize_webfetch_args(call["input"], has_offset=webfetch_has_offset)
                if clean is not None:
                    call["input"] = clean
        elif cname in deferred_nat_to_up:
            call["name"] = deferred_nat_to_up[cname]

    # Rebuild body["tools"] in exact sampled CLI profile_fns declaration order,
    # followed by normalized user MCP tools and synthesized MCP bridges.
    pending_by_wire: dict[str, dict[str, Any]] = {decl["name"]: decl for decl, _ in pending.values()}
    rebuilt_tools: list[dict[str, Any]] = []
    emitted_wire: set[str] = set()
    for fn in profile_fns:
        wname = fn["name"]
        if wname in emitted_wire:
            continue
        if wname in pending_by_wire:
            rebuilt_tools.append(pending_by_wire[wname])
            emitted_wire.add(wname)
        elif wname == "manage_task" and manage_task_decl is not None:
            rebuilt_tools.append(manage_task_decl)
            emitted_wire.add(wname)
    for tool in tools:
        if isinstance(tool, dict) and isinstance(tool.get("name"), str) and tool["name"] in allowed_mcp:
            if tool["name"] != webfetch_wire:
                rebuilt_tools.append(tool)
    if webfetch_decl is not None:
        rebuilt_tools.append(webfetch_decl)
    tools[:] = rebuilt_tools

    # Fold any dropped historical tool calls and their matching tool_results out of messages[].
    allowed_wire = set(schemas) | allowed_mcp
    if isinstance(body.get("messages"), list):
        _fold_dropped_history(body["messages"], allowed_wire)

    # Update or drop tool_choice cleanly.
    choice = body.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") == "tool":
        cname = choice.get("name")
        if cname in mapping and mapping[cname] in allowed_wire:
            choice["name"] = mapping[cname]
        elif cname not in allowed_wire:
            body.pop("tool_choice", None)

    template = "".join(p["text"] for p in profile["systemInstruction"]["parts"])
    identity = template.lstrip().partition("</identity>")[0] + "</identity>"
    active = CliToolMap(
        native_to_primary=mapping,
        upstream_enabled=frozenset(schemas) | frozenset(alias_up_to_nat),
        enable_continuations=can_read,
        alias_upstream_to_native=alias_up_to_nat,
        deferred_native_to_upstream=deferred_nat_to_up,
        deferred_upstream_to_native=deferred.reverse,
        schemas=schemas,
        drift=drift,
        allowed_mcp=frozenset(allowed_mcp),
        manage_task_actions=manage_task_actions,
        task_stop_key=task_stop_key,
        identity=identity,
        role_bindings=role_bindings,
        # Never a sampled CLI function name: a colliding client tool must not receive CLI-shaped arguments.
        client_passthrough=frozenset(clients) - frozenset(CLI_TOOL_SPECS) - {fn["name"] for fn in profile_fns}
        - {"manage_task"} - frozenset(schemas) - allowed_mcp - frozenset(alias_up_to_nat),
        caller_id=caller_id if role_bindings else "",
        webfetch_wire_name=webfetch_wire,
        webfetch_has_offset=webfetch_has_offset,
    )
    if scrub_tools is not None and mcp_decls:
        scrub_tools(mcp_decls, active)
    return active
