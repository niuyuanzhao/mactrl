"""Well-behaved homomorphic tool algebra between Claude Code and Antigravity shapes.

Covers four algebraic modes over *standard, unmodified* Claude Code schemas:
1. Tier 1 (1:1 stateless): Read<->view_file, Grep<->grep_search, Glob<->find_by_name,
   Edit<->replace_file_content, Write(overwrite)<->write_to_file, Bash<->run_command,
   AskUserQuestion<->ask_question, TodoWrite<->update_steps.
2. Tier 2 (N:1 folding & 1:N parallel fan-out):
   - list_dir -> Glob(pattern="*")
   - multi_replace_file_content (no line bounds, k>1 chunks) -> k parallel Edit calls
     with deterministic child IDs ``<orig_id>__sub0..k-1`` so next-turn N->1 history
     folding works even without a warm sidecar cache.
3. Tier 3 (2-step sequential continuation plans, executed via proxy micro-loop):
   - write_to_file(Append=True) -> Step 1 Read, Step 2 Edit (Write only for empty/missing files)
   - write_to_file(Overwrite=False, Append=False) -> Step 1 Read(1 line), Step 2 Write or exists error
   - replace_file_content / multi_replace_file_content with StartLine/EndLine
     -> Step 1 Read(range + context), Step 2 disambiguated Edit
4. Passthrough: all unrecognized, MCP, Agent, PlanMode, and Web tools stay intact.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
import re
import shlex
from typing import Any

from .identity import antigravity_tool_descriptions


_BINARY_NATIVE_ALIAS_DESCS: frozenset[str] = frozenset({
    "invoke_subagent",
    "send_message",
    "read_url_content",
    "search_web",
    "schedule",
})

_FANOUT_RE = re.compile(r"^(.+)__sub(\d+)\Z")
_CD_PREFIX_RE = re.compile(r"^cd\s+((?:'[^']*'|\"[^\"]*\"|\S+))\s*&&\s*(.+)\Z", re.DOTALL)
_UINT32_MAX = (1 << 32) - 1


def fanout_child_id(parent_id: str, index: int) -> str:
    return f"{parent_id}__sub{index}"


def parse_fanout_child_id(call_id: str) -> tuple[str, int] | None:
    m = _FANOUT_RE.match(call_id)
    if not m:
        return None
    # Child IDs were generated with canonical decimal indices; reject malformed lookalikes.
    raw_index = m.group(2)
    if not raw_index.isascii() or len(raw_index) > 10 or (len(raw_index) > 1 and raw_index[0] == "0"):
        return None
    return m.group(1), int(raw_index)


# ── Algebraic Reverse-Mapping Outcomes ──────────────────────────────────────


@dataclass(frozen=True)
class DirectCall:
    """Single 1:1 or N:1 native Claude Code tool call."""

    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class FanoutCalls:
    """1:N parallel fan-out onto multiple native tool calls in the same turn."""

    calls: tuple[DirectCall, ...]
    orig_name: str
    orig_input: dict[str, Any]


@dataclass(frozen=True)
class ContinuationPlan:
    """2-step sequential proxy micro-loop plan (Step 1 executed by frontend first)."""

    kind: str  # "write_append" | "write_no_overwrite" | "edit_line_scoped" | "multi_edit_line_scoped"
    step1: DirectCall
    orig_name: str
    orig_input: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PassthroughCall:
    """Tool is not mapped; pass through verbatim."""

    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class CodecFailure:
    """Malformed upstream call arguments; handled gracefully without stalling SSE."""

    reason: str
    raw_name: str
    raw_input: dict[str, Any]


ReverseOutcome = DirectCall | FanoutCalls | ContinuationPlan | PassthroughCall | CodecFailure


# ── Target (AGY-shaped) Tool Declarations ───────────────────────────────────


# Static declarations share one factory; only Edit and Write need capability-dependent properties.
_STATIC_SCHEMA_SPECS: dict[str, tuple[list[str], dict[str, Any]]] = {
    "view_file": (['AbsolutePath'], {
        "AbsolutePath": {"type": "string", "description": "Path to file to view."},
        "StartLine": {"type": "integer", "minimum": 1, "description": "Optional 1-based start line (inclusive)."},
        "EndLine": {"type": "integer", "minimum": 1, "description": "Optional 1-based end line (inclusive)."},
        "Pages": {"type": "string", "description": "Optional page range for PDF documents (e.g. '1-5')."},
    }),
    "grep_search": (['SearchPath', 'Query'], {
        "SearchPath": {"type": "string", "description": "Directory or file path to search."},
        "Query": {"type": "string", "description": "Search pattern or literal string."},
        "IsRegex": {"type": "boolean", "description": "Treat Query as a regular expression when true."},
        "MatchPerLine": {"type": "boolean", "description": "Return matching lines when true, file paths when false."},
        "CaseInsensitive": {"type": "boolean", "description": "Perform case-insensitive matching."},
        "Includes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional glob patterns to filter searched files.",
        },
    }),
    "find_by_name": (['SearchDirectory'], {
        "SearchDirectory": {"type": "string", "description": "Directory to search within."},
        "Pattern": {"type": "string", "description": "Glob pattern to match file paths."},
        "Extensions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional list of file extensions without leading dots.",
        },
    }),
    "list_dir": (['DirectoryPath'], {
        "DirectoryPath": {"type": "string", "description": "Absolute or workspace path of directory to list."},
    }),
    "run_command": (['CommandLine'], {
        "CommandLine": {"type": "string", "description": "Exact shell command to run."},
        "Cwd": {"type": "string", "description": "Optional working directory for the command."},
        "WaitMsBeforeAsync": {"type": "integer", "minimum": 0, "description": "Milliseconds to wait before backgrounding or timing out."},
        "toolSummary": {"type": "string", "description": "Brief summary of the command."},
    }),
    "ask_question": (['questions'], {
        "questions": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                    "is_multi_select": {"type": "boolean"},
                },
                "required": ["question", "options"],
            },
        },
    }),
    "update_steps": (['steps'], {
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "done", "skipped", "failed"],
                    },
                },
                "required": ["title", "status"],
            },
        },
    }),
}


def _schema_decl(name: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"name": name, "description": "", "input_schema": {"type": "object", "properties": props, "required": required}}


def _static_schema(name: str) -> dict[str, Any]:
    required, props = _STATIC_SCHEMA_SPECS[name]
    return _schema_decl(name, deepcopy(props), list(required))


def _schema_replace_file_content(*, allow_read_continuations: bool = True) -> dict[str, Any]:
    props: dict[str, Any] = {
        "TargetFile": {"type": "string", "description": "Path to the file to modify."},
        "TargetContent": {"type": "string", "description": "Exact text to replace."},
        "ReplacementContent": {"type": "string", "description": "Replacement text."},
        "AllowMultiple": {"type": "boolean", "description": "Replace every occurrence when true."},
    }
    if allow_read_continuations:
        props["StartLine"] = {"type": "integer", "minimum": 1, "description": "Optional 1-based inclusive start line."}
        props["EndLine"] = {"type": "integer", "minimum": 1, "description": "Optional 1-based inclusive end line."}
    props["Instruction"] = {"type": "string", "description": "Short summary of the change."}
    return _schema_decl("replace_file_content", props, ["TargetFile", "TargetContent", "ReplacementContent"])


def _schema_multi_replace_file_content(*, allow_read_continuations: bool = True) -> dict[str, Any]:
    chunk_props: dict[str, Any] = {
        "TargetContent": {"type": "string"},
        "ReplacementContent": {"type": "string"},
        "AllowMultiple": {"type": "boolean"},
    }
    if allow_read_continuations:
        chunk_props["StartLine"] = {"type": "integer", "minimum": 1}
        chunk_props["EndLine"] = {"type": "integer", "minimum": 1}
    return _schema_decl("multi_replace_file_content", {
    "TargetFile": {"type": "string", "description": "Path to the file to modify."},
    "Instruction": {"type": "string", "description": "Short summary of the edits."},
    "ReplacementChunks": {
        "type": "array",
        "minItems": 1,
        "items": {
            "type": "object",
            "properties": chunk_props,
            "required": ["TargetContent", "ReplacementContent"],
        },
    },
    }, ["TargetFile", "ReplacementChunks"])


def _schema_write_to_file(*, allow_read_continuations: bool = True, allow_append: bool = True) -> dict[str, Any]:
    props: dict[str, Any] = {
        "TargetFile": {"type": "string", "description": "Path to the file to write."},
        "CodeContent": {"type": "string", "description": "Content to write or append." if allow_append else "Content to write."},
    }
    if allow_read_continuations:
        props["Overwrite"] = {"type": "boolean", "description": "Overwrite existing file when true."}
    if allow_append:
        props["Append"] = {"type": "boolean", "description": "Append to existing file when true."}
    props["Description"] = {"type": "string", "description": "Short description of the write."}
    return _schema_decl("write_to_file", props, ["TargetFile", "CodeContent"])


# ── Individual Bidirectional Codecs ─────────────────────────────────────────


def _pos_int(val: Any) -> int | None:
    if type(val) is int and 1 <= val <= _UINT32_MAX:
        return val
    return None


def _valid_edit_bounds(start: Any, end: Any) -> bool:
    return type(start) is int and type(end) is int and end >= start >= 1


def _has_edit_bounds(args: dict[str, Any]) -> bool:
    return "StartLine" in args or "EndLine" in args


def _refuse_unsafe_mutation(reason: str, upstream_name: str) -> CodecFailure:
    # The configured fallback may use a native tool name. Never let refused AGY
    # input supply extra native write/edit keys to that fallback.
    return CodecFailure(reason, upstream_name, {})


def _forward_read(args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"AbsolutePath": str(args.get("file_path", ""))}
    offset = args.get("offset")
    limit = args.get("limit")
    if type(offset) is int and offset == 0:
        offset = 1
    off_i = _pos_int(offset)
    lim_i = _pos_int(limit)
    if off_i is not None and lim_i is not None:
        out["StartLine"] = off_i
        out["EndLine"] = min(_UINT32_MAX, off_i + lim_i - 1)
    elif off_i is not None:
        out["StartLine"] = off_i
    elif lim_i is not None:
        out["StartLine"] = 1
        out["EndLine"] = lim_i
    if isinstance(args.get("pages"), str) and args["pages"]:
        out["Pages"] = args["pages"]
    return out


def _reverse_view_file(args: dict[str, Any]) -> ReverseOutcome:
    path = args.get("AbsolutePath")
    if not isinstance(path, str) or not path:
        return CodecFailure("view_file requires nonempty AbsolutePath", "view_file", args)
    out: dict[str, Any] = {"file_path": path}
    start = args.get("StartLine")
    end = args.get("EndLine")
    if start is not None and end is not None:
        s_i, e_i = _pos_int(start), _pos_int(end)
        if s_i is None or e_i is None:
            return CodecFailure("view_file StartLine/EndLine must be positive integers", "view_file", args)
        if e_i < s_i:
            s_i, e_i = e_i, s_i  # well-behaved clamping instead of breaking stream
        out["offset"] = s_i
        out["limit"] = e_i - s_i + 1
    elif start is not None:
        s_i = _pos_int(start)
        if s_i is None:
            return CodecFailure("view_file StartLine must be a positive integer", "view_file", args)
        out["offset"] = s_i
    elif end is not None:
        e_i = _pos_int(end)
        if e_i is None:
            return CodecFailure("view_file EndLine must be a positive integer", "view_file", args)
        out["offset"] = 1
        out["limit"] = e_i
    if isinstance(args.get("Pages"), str) and args["Pages"]:
        out["pages"] = args["Pages"]
    return DirectCall("Read", out)


def _forward_grep(args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "SearchPath": str(args.get("path") or "."),
        "Query": str(args.get("pattern", "")),
        "IsRegex": True,
        "MatchPerLine": args.get("output_mode") == "content",
    }
    if isinstance(args.get("-i"), bool):
        out["CaseInsensitive"] = args["-i"]
    if isinstance(args.get("glob"), str) and args["glob"]:
        out["Includes"] = [args["glob"]]
    return out


def _reverse_grep_search(args: dict[str, Any]) -> ReverseOutcome:
    query = args.get("Query")
    if not isinstance(query, str) or not query:
        return CodecFailure("grep_search requires nonempty Query", "grep_search", args)
    is_regex = args.get("IsRegex", False)
    pattern = query if is_regex is True else re.escape(query)
    out: dict[str, Any] = {"pattern": pattern}
    path = args.get("SearchPath")
    if isinstance(path, str) and path and path != ".":
        out["path"] = path
    if args.get("MatchPerLine") is True:
        out["output_mode"] = "content"
    elif args.get("MatchPerLine") is False:
        out["output_mode"] = "files_with_matches"
    if isinstance(args.get("CaseInsensitive"), bool):
        out["-i"] = args["CaseInsensitive"]
    includes = args.get("Includes")
    if isinstance(includes, list):
        clean = [s for s in includes if isinstance(s, str) and s]
        if len(clean) == 1:
            out["glob"] = clean[0]
        elif len(clean) > 1:
            out["glob"] = "{" + ",".join(clean) + "}"
    elif isinstance(includes, str) and includes:
        out["glob"] = includes
    return DirectCall("Grep", out)


def _forward_glob(args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"SearchDirectory": str(args.get("path") or ".")}
    if isinstance(args.get("pattern"), str) and args["pattern"]:
        out["Pattern"] = args["pattern"]
    return out


def _reverse_find_by_name(args: dict[str, Any]) -> ReverseOutcome:
    directory = args.get("SearchDirectory")
    pattern = args.get("Pattern")
    extensions = args.get("Extensions")
    if isinstance(pattern, str) and pattern:
        glob_pat = pattern
    elif isinstance(extensions, list) and extensions:
        exts = [str(e).lstrip(".") for e in extensions if isinstance(e, str) and e.strip()]
        if len(exts) == 1:
            glob_pat = f"**/*.{exts[0]}"
        elif len(exts) > 1:
            glob_pat = "**/*.{" + ",".join(exts) + "}"
        else:
            glob_pat = "**/*"
    else:
        glob_pat = "**/*"
    out: dict[str, Any] = {"pattern": glob_pat}
    if isinstance(directory, str) and directory and directory != ".":
        out["path"] = directory
    return DirectCall("Glob", out)


def _reverse_list_dir(args: dict[str, Any]) -> ReverseOutcome:
    directory = args.get("DirectoryPath")
    if not isinstance(directory, str) or not directory:
        return CodecFailure("list_dir requires DirectoryPath", "list_dir", args)
    return DirectCall("Glob", {"path": directory, "pattern": "*"})


def _forward_edit(args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "TargetFile": str(args.get("file_path", "")),
        "TargetContent": str(args.get("old_string", "")),
        "ReplacementContent": str(args.get("new_string", "")),
    }
    if isinstance(args.get("replace_all"), bool):
        out["AllowMultiple"] = args["replace_all"]
    return out


def _reverse_replace_file_content(
    args: dict[str, Any],
    *,
    enable_continuations: bool,
    context_lines: int = 2,
) -> ReverseOutcome:
    target_file = args.get("TargetFile")
    old = args.get("TargetContent")
    new = args.get("ReplacementContent")
    if not isinstance(target_file, str) or not target_file:
        return CodecFailure("replace_file_content requires TargetFile", "replace_file_content", args)
    if not isinstance(old, str) or not isinstance(new, str):
        return CodecFailure("replace_file_content requires string TargetContent and ReplacementContent",
                            "replace_file_content", args)

    start, end = args.get("StartLine"), args.get("EndLine")
    allow_multiple = args.get("AllowMultiple") is True

    # Supplying either bound constrains the edit; never widen an invalid range.
    if _has_edit_bounds(args):
        if not _valid_edit_bounds(start, end):
            return _refuse_unsafe_mutation(
                "StartLine and EndLine must be supplied together with 1 <= StartLine <= EndLine",
                "replace_file_content",
            )
        if not enable_continuations:
            return _refuse_unsafe_mutation("line-scoped replacement requires Read continuation support", "replace_file_content")
        read_offset = max(1, start - context_lines)
        read_limit = min(_UINT32_MAX, end - read_offset + 1 + context_lines)
        if read_offset > _UINT32_MAX or end - read_offset + 1 > read_limit:
            return _refuse_unsafe_mutation("line-scoped replacement exceeds the native Read range", "replace_file_content")
        return ContinuationPlan(
            kind="edit_line_scoped",
            step1=DirectCall("Read", {"file_path": target_file, "offset": read_offset, "limit": read_limit}),
            orig_name="replace_file_content",
            orig_input=deepcopy(args),
            meta={"read_offset": read_offset, "start_line": start, "end_line": end,
                  "allow_multiple": allow_multiple},
        )

    out: dict[str, Any] = {
        "file_path": target_file,
        "old_string": old,
        "new_string": new,
    }
    if allow_multiple:
        out["replace_all"] = True
    return DirectCall("Edit", out)


def _reverse_multi_replace_file_content(
    args: dict[str, Any],
    *,
    enable_continuations: bool,
    context_lines: int = 2,
) -> ReverseOutcome:
    target_file = args.get("TargetFile")
    chunks = args.get("ReplacementChunks")
    if not isinstance(target_file, str) or not target_file:
        return CodecFailure("multi_replace_file_content requires TargetFile", "multi_replace_file_content", args)
    if not isinstance(chunks, list) or not chunks:
        return CodecFailure("multi_replace_file_content requires nonempty ReplacementChunks",
                            "multi_replace_file_content", args)

    line_bounds: list[tuple[int, int]] = []
    parsed_calls: list[DirectCall] = []
    for chunk in chunks:
        if not isinstance(chunk, dict):
            return CodecFailure("chunk must be an object", "multi_replace_file_content", args)
        old = chunk.get("TargetContent")
        new = chunk.get("ReplacementContent")
        if not isinstance(old, str) or not isinstance(new, str):
            return CodecFailure("chunk requires string TargetContent and ReplacementContent",
                                "multi_replace_file_content", args)
        s_i, e_i = chunk.get("StartLine"), chunk.get("EndLine")
        if _has_edit_bounds(chunk):
            if not _valid_edit_bounds(s_i, e_i):
                return _refuse_unsafe_mutation(
                    f"Chunk {len(parsed_calls) + 1}: StartLine and EndLine must be supplied together "
                    "with 1 <= StartLine <= EndLine",
                    "multi_replace_file_content",
                )
            line_bounds.append((s_i, e_i))
        edit_in: dict[str, Any] = {"file_path": target_file, "old_string": old, "new_string": new}
        if chunk.get("AllowMultiple") is True:
            edit_in["replace_all"] = True
        parsed_calls.append(DirectCall("Edit", edit_in))

    # Tier 3: unbounded chunks need a full-file match even when other chunks are scoped.
    if line_bounds:
        if not enable_continuations:
            return _refuse_unsafe_mutation("line-scoped replacement requires Read continuation support", "multi_replace_file_content")
        min_start = min(s for s, _ in line_bounds)
        max_end = max(e for _, e in line_bounds)
        read_offset = max(1, min_start - context_lines)
        read_limit = min(_UINT32_MAX, max_end - read_offset + 1 + context_lines)
        if read_offset > _UINT32_MAX or max_end - read_offset + 1 > read_limit:
            return _refuse_unsafe_mutation("line-scoped replacement exceeds the native Read range", "multi_replace_file_content")
        requires_full_file = len(line_bounds) != len(chunks)
        read_input = {"file_path": target_file}
        if not requires_full_file:
            read_input.update(offset=read_offset, limit=read_limit)
        return ContinuationPlan(
            kind="multi_edit_line_scoped",
            step1=DirectCall("Read", read_input),
            orig_name="multi_replace_file_content",
            orig_input=deepcopy(args),
            meta={"min_start": min_start, "max_end": max_end, "requires_full_file": requires_full_file},
        )

    # Single chunk collapses directly to 1:1 Edit (no fan-out overhead).
    if len(parsed_calls) == 1:
        return parsed_calls[0]

    # Tier 2: stateless-reconstructible 1:N parallel fan-out!
    return FanoutCalls(
        calls=tuple(parsed_calls),
        orig_name="multi_replace_file_content",
        orig_input=deepcopy(args),
    )


def _forward_write(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "TargetFile": str(args.get("file_path", "")),
        "CodeContent": str(args.get("content", "")),
        "Overwrite": True,
        "Description": "Write file content",
    }


def _reverse_write_to_file(
    args: dict[str, Any], *, enable_continuations: bool, enable_append: bool,
) -> ReverseOutcome:
    target_file = args.get("TargetFile")
    content = args.get("CodeContent")
    if not isinstance(target_file, str) or not target_file:
        return CodecFailure("write_to_file requires TargetFile", "write_to_file", args)
    if not isinstance(content, str):
        return CodecFailure("write_to_file requires string CodeContent", "write_to_file", args)

    raw_append = args.get("Append")
    raw_overwrite = args.get("Overwrite")
    if raw_append is not None and type(raw_append) is not bool:
        return CodecFailure("write_to_file Append must be a boolean", "write_to_file", args)
    if raw_overwrite is not None and type(raw_overwrite) is not bool:
        return CodecFailure("write_to_file Overwrite must be a boolean", "write_to_file", args)
    append = raw_append is True
    overwrite = raw_overwrite

    # Tier 3a: Append -> Step 1 Read(file_path), Step 2 Edit (or Write if empty/missing).
    if append:
        if enable_append:
            return ContinuationPlan(
                kind="write_append",
                step1=DirectCall("Read", {"file_path": target_file}),
                orig_name="write_to_file",
                orig_input=deepcopy(args),
            )
        return _refuse_unsafe_mutation("write_to_file Append=true requires Read continuation support and Edit", "write_to_file")

    # Tier 3b: Explicit Overwrite=False create-only guard -> Step 1 Read 1 line probe
    if overwrite is False:
        if enable_continuations:
            return ContinuationPlan(
                kind="write_no_overwrite",
                step1=DirectCall("Read", {"file_path": target_file, "offset": 1, "limit": 1}),
                orig_name="write_to_file",
                orig_input=deepcopy(args),
            )
        return _refuse_unsafe_mutation("write_to_file Overwrite=false requires Read continuation support", "write_to_file")

    return DirectCall("Write", {"file_path": target_file, "content": content})


def _forward_bash(args: dict[str, Any]) -> dict[str, Any]:
    cmd = str(args.get("command", ""))
    out: dict[str, Any] = {}
    m = _CD_PREFIX_RE.match(cmd)
    if m:
        raw_cwd, rest = m.group(1), m.group(2)
        try:
            cwd = shlex.split(raw_cwd)[0]
        except ValueError:
            cwd = raw_cwd
        out["Cwd"] = cwd
        out["CommandLine"] = rest
    else:
        out["CommandLine"] = cmd
    if isinstance(args.get("timeout"), (int, float)) and args["timeout"] >= 0:
        out["WaitMsBeforeAsync"] = int(args["timeout"])
    if isinstance(args.get("description"), str) and args["description"]:
        out["toolSummary"] = args["description"]
    return out


def _reverse_run_command(args: dict[str, Any]) -> ReverseOutcome:
    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or not cmd:
        return CodecFailure("run_command requires nonempty CommandLine", "run_command", args)
    cwd = args.get("Cwd")
    full_cmd = f"cd {shlex.quote(cwd)} && {cmd}" if isinstance(cwd, str) and cwd else cmd
    out: dict[str, Any] = {"command": full_cmd}
    wait_ms = args.get("WaitMsBeforeAsync")
    if type(wait_ms) is int and wait_ms > 0:
        out["timeout"] = wait_ms
    summary = args.get("toolSummary")
    if isinstance(summary, str) and summary:
        out["description"] = summary
    return DirectCall("Bash", out)


def _forward_ask_user_question(args: dict[str, Any]) -> dict[str, Any]:
    qs = args.get("questions")
    if not isinstance(qs, list):
        return {"questions": []}
    out_qs = []
    for q in qs:
        if not isinstance(q, dict):
            continue
        opts = []
        for opt in q.get("options") or ():
            if isinstance(opt, dict):
                label = str(opt.get("label", ""))
                desc = str(opt.get("description", ""))
                opts.append(f"{label} — {desc}" if desc and desc != label else label)
            elif isinstance(opt, str):
                opts.append(opt)
        item: dict[str, Any] = {"question": str(q.get("question", "")), "options": opts}
        if isinstance(q.get("multiSelect"), bool):
            item["is_multi_select"] = q["multiSelect"]
        out_qs.append(item)
    return {"questions": out_qs}


def _reverse_ask_question(args: dict[str, Any]) -> ReverseOutcome:
    qs = args.get("questions")
    if not isinstance(qs, list) or not qs:
        return CodecFailure("ask_question requires nonempty questions", "ask_question", args)
    out_qs = []
    for i, q in enumerate(qs):
        if not isinstance(q, dict) or not isinstance(q.get("question"), str):
            return CodecFailure("invalid question entry", "ask_question", args)
        raw_opts = q.get("options")
        if not isinstance(raw_opts, list) or not raw_opts:
            return CodecFailure("question requires nonempty options", "ask_question", args)
        opts = []
        for raw in raw_opts:
            if not isinstance(raw, str) or not raw:
                return CodecFailure("option must be a nonempty string", "ask_question", args)
            if " — " in raw:
                label, desc = raw.split(" — ", 1)
            else:
                label, desc = raw, raw
            opts.append({"label": label, "description": desc})
        words = q["question"].strip().split()
        header = (" ".join(words[:2])[:12]).strip() or f"Q{i + 1}"
        out_qs.append({
            "question": q["question"],
            "header": header,
            "multiSelect": bool(q.get("is_multi_select", False)),
            "options": opts,
        })
    return DirectCall("AskUserQuestion", {"questions": out_qs})


def _forward_todo_write(args: dict[str, Any]) -> dict[str, Any]:
    todos = args.get("todos")
    if not isinstance(todos, list):
        return {"steps": []}
    steps = []
    for t in todos:
        if not isinstance(t, dict):
            continue
        content = str(t.get("content", ""))
        raw_status = str(t.get("status", "pending"))
        if raw_status == "completed":
            if content.startswith("[skipped] "):
                status, title = "skipped", content[len("[skipped] "):]
            elif content.startswith("[failed] "):
                status, title = "failed", content[len("[failed] "):]
            else:
                status, title = "done", content
        elif raw_status in ("pending", "in_progress"):
            status, title = raw_status, content
        else:
            status, title = "pending", content
        steps.append({"title": title, "status": status})
    return {"steps": steps}


def _reverse_update_steps(args: dict[str, Any]) -> ReverseOutcome:
    steps = args.get("steps")
    if not isinstance(steps, list):
        return CodecFailure("update_steps requires steps array", "update_steps", args)
    todos = []
    for s in steps:
        if not isinstance(s, dict) or not isinstance(s.get("title"), str):
            return CodecFailure("invalid step entry", "update_steps", args)
        title = s["title"]
        st = s.get("status", "pending")
        if st == "done":
            c_status, content = "completed", title
        elif st == "skipped":
            c_status, content = "completed", f"[skipped] {title}"
        elif st == "failed":
            c_status, content = "completed", f"[failed] {title}"
        elif st in ("pending", "in_progress"):
            c_status, content = st, title
        else:
            c_status, content = "pending", title
        todos.append({"content": content, "status": c_status, "activeForm": title})
    return DirectCall("TodoWrite", {"todos": todos})


# ── Active Mapping & Algebra Engine ─────────────────────────────────────────


@dataclass(frozen=True)
class ActiveToolMap:
    """Per-request active mapping derived solely from the request's declared tools."""

    # native tool name -> primary upstream tool name (used for prompt syncing & tool_choice)
    native_to_primary: dict[str, str]
    # upstream tool name -> enabled for reverse translation (semantic codecs + bijective aliases)
    upstream_enabled: frozenset[str]
    enable_continuations: bool = True
    # bijective 1:1 alias upstream_name -> native_name (lossless schema passthrough)
    alias_upstream_to_native: dict[str, str] = field(default_factory=dict)
    native_edit_declared: bool = False
    # bijective 1:1 mapping for undeclared deferred tools (e.g. mcp__*__* seen in ToolSearch/listings)
    deferred_native_to_upstream: dict[str, str] = field(default_factory=dict)
    deferred_upstream_to_native: dict[str, str] = field(default_factory=dict)

    def _with_deferred_aliases(
        self,
        native_names: Iterable[str],
        alias_for: Callable[[str, set[str]], str | None],
        *,
        extra_reserved: Iterable[str] = (),
    ) -> ActiveToolMap:
        used = (
            set(self.upstream_enabled)
            | set(self.native_to_primary)
            | set(self.deferred_upstream_to_native)
            | set(extra_reserved)
        )
        fwd = dict(self.deferred_native_to_upstream)
        rev = dict(self.deferred_upstream_to_native)
        changed = False
        for raw in native_names:
            if not isinstance(raw, str) or raw in self.native_to_primary or raw in fwd:
                continue
            alias = alias_for(raw, used)
            if alias and alias != raw and alias not in used:
                fwd[raw] = alias
                rev[alias] = raw
                used.add(alias)
                changed = True
        if not changed:
            return self
        return ActiveToolMap(
            native_to_primary=self.native_to_primary,
            upstream_enabled=self.upstream_enabled,
            enable_continuations=self.enable_continuations,
            alias_upstream_to_native=self.alias_upstream_to_native,
            native_edit_declared=self.native_edit_declared,
            deferred_native_to_upstream=fwd,
            deferred_upstream_to_native=rev,
        )

    def with_deferred_mcp_names(self, native_mcp_names: Iterable[str]) -> ActiveToolMap:
        """Return an ActiveToolMap augmented with collision-free mappings for undeclared ``mcp__*`` names."""
        return self._with_deferred_aliases(
            native_mcp_names,
            lambda raw, used: normalize_mcp_tool_name(raw, used) if raw.startswith("mcp__") else None,
        )

    def with_deferred_builtin_names(self, native_names: Iterable[str]) -> ActiveToolMap:
        """Return an ActiveToolMap augmented with bijective snake_case aliases for undeclared CamelCase built-ins."""
        def _alias(raw: str, _used: set[str]) -> str | None:
            if raw.startswith(("mcp__", "mcp_")) or raw in _RESERVED_DEFERRED_BUILTINS:
                return None
            return _auto_snake_alias(raw)

        return self._with_deferred_aliases(
            native_names,
            _alias,
            extra_reserved=_RESERVED_DEFERRED_UPSTREAM,
        )

    def is_mapped_upstream(self, upstream_name: str) -> bool:
        return upstream_name in self.upstream_enabled

    def alias_native_name(self, upstream_name: str) -> str | None:
        """Return the native name for aliases safe to stream without inspecting input."""
        native_name = self.alias_upstream_to_native.get(upstream_name)
        return None if native_name == "ToolSearch" else native_name

    @property
    def semantic_upstream_enabled(self) -> frozenset[str]:
        """Upstream tool names whose declarations are generated from AGY semantic schemas."""
        if not self.alias_upstream_to_native:
            return self.upstream_enabled
        return self.upstream_enabled - frozenset(self.alias_upstream_to_native)

    @property
    def semantic_native_names(self) -> frozenset[str]:
        """Native tool names backed by semantic parameter codecs (verified by DriftGuard)."""
        alias_natives = frozenset(self.alias_upstream_to_native.values())
        return frozenset(n for n in self.native_to_primary if n not in alias_natives)

    @property
    def can_continue_with_read(self) -> bool:
        """True only when continuations are enabled AND the client declared ``Read``."""
        return self.enable_continuations and ("Read" in self.native_to_primary)

    def reverse_call(self, upstream_name: str, args: dict[str, Any]) -> ReverseOutcome:
        """Translate one complete upstream tool call into Direct / Fanout / Continuation / Passthrough."""
        if upstream_name not in self.upstream_enabled:
            return PassthroughCall(upstream_name, args)
        if not isinstance(args, dict):
            return CodecFailure("tool arguments must be a JSON object", upstream_name, {})

        alias_native = self.alias_upstream_to_native.get(upstream_name)
        if alias_native is not None:
            if alias_native == "ToolSearch":
                args = _translate_select_query(args, self._native_selected_name)
            return DirectCall(alias_native, args)

        allow_read_cont = self.can_continue_with_read

        if upstream_name == "view_file":
            return _reverse_view_file(args)
        if upstream_name == "grep_search":
            return _reverse_grep_search(args)
        if upstream_name == "find_by_name":
            return _reverse_find_by_name(args)
        if upstream_name == "list_dir":
            return _reverse_list_dir(args)
        if upstream_name == "replace_file_content":
            return _reverse_replace_file_content(args, enable_continuations=allow_read_cont)
        if upstream_name == "multi_replace_file_content":
            return _reverse_multi_replace_file_content(args, enable_continuations=allow_read_cont)
        if upstream_name == "write_to_file":
            return _reverse_write_to_file(
                args, enable_continuations=allow_read_cont,
                enable_append=allow_read_cont and (self.native_edit_declared or "Edit" in self.native_to_primary),
            )
        if upstream_name == "run_command":
            return _reverse_run_command(args)
        if upstream_name == "ask_question":
            return _reverse_ask_question(args)
        if upstream_name == "update_steps":
            return _reverse_update_steps(args)
        return PassthroughCall(upstream_name, args)

    def forward_call(self, native_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Statelessly project one native Claude Code historical call to AGY shape."""
        if not isinstance(args, dict):
            return native_name, args
        if native_name not in self.native_to_primary:
            if native_name in self.deferred_native_to_upstream:
                return self.deferred_native_to_upstream[native_name], args
            return native_name, args
        if native_name == "Read":
            return "view_file", _forward_read(args)
        if native_name == "Grep":
            return "grep_search", _forward_grep(args)
        if native_name == "Glob":
            return "find_by_name", _forward_glob(args)
        if native_name == "Edit":
            return "replace_file_content", _forward_edit(args)
        if native_name == "Write":
            return "write_to_file", _forward_write(args)
        if native_name == "Bash":
            return "run_command", _forward_bash(args)
        if native_name == "AskUserQuestion":
            return "ask_question", _forward_ask_user_question(args)
        if native_name == "TodoWrite":
            return "update_steps", _forward_todo_write(args)
        primary = self.native_to_primary[native_name]
        if self.alias_upstream_to_native.get(primary) == native_name:
            if native_name == "ToolSearch":
                args = _translate_select_query(args, self._upstream_selected_name)
            return primary, args
        return native_name, args

    def _upstream_selected_name(self, name: str) -> str:
        if name in self.native_to_primary:
            return self.native_to_primary[name]
        if name in self.deferred_native_to_upstream:
            return self.deferred_native_to_upstream[name]
        alias = _BUILTIN_ALIAS_MAP.get(name)
        if alias is not None and alias not in self.upstream_enabled and alias not in self.native_to_primary:
            return alias
        return name

    def _native_selected_name(self, name: str) -> str:
        if name in self.upstream_enabled:
            if name in self.alias_upstream_to_native:
                return self.alias_upstream_to_native[name]
            for native, (primary, _, companions) in _NATIVE_DECLARATION_MAP.items():
                if native in self.native_to_primary and (name == primary or any(name == c for c, _ in companions)):
                    return native
            return name
        if name in self.deferred_upstream_to_native:
            return self.deferred_upstream_to_native[name]
        if name not in self.native_to_primary:
            return _BUILTIN_ALIAS_REVERSE.get(name, name)
        return name


def _translate_select_query(args: dict[str, Any], map_name: Callable[[str], str]) -> dict[str, Any]:
    query = args.get("query")
    if not isinstance(query, str) or not query.startswith("select:"):
        return args
    names = query[len("select:"):].split(",")
    # Preserve whitespace and unknown names; only exact name tokens in select mode are aliases.
    translated = []
    for name in names:
        match = re.fullmatch(r"(\s*)(\S+)(\s*)", name)
        translated.append(match[1] + map_name(match[2]) + match[3] if match else name)
    return {**args, "query": "select:" + ",".join(translated)}


_NATIVE_DECLARATION_MAP: dict[str, tuple[str, Any, tuple[tuple[str, Any], ...]]] = {
    # native_name: (primary_upstream_name, primary_schema_fn, companion_declarations)
    "Read": ("view_file", partial(_static_schema, "view_file"), ()),
    "Grep": ("grep_search", partial(_static_schema, "grep_search"), ()),
    "Glob": ("find_by_name", partial(_static_schema, "find_by_name"), (("list_dir", partial(_static_schema, "list_dir")),)),
    "Edit": ("replace_file_content", _schema_replace_file_content,
             (("multi_replace_file_content", _schema_multi_replace_file_content),)),
    "Write": ("write_to_file", _schema_write_to_file, ()),
    "Bash": ("run_command", partial(_static_schema, "run_command"), ()),
    "AskUserQuestion": ("ask_question", partial(_static_schema, "ask_question"), ()),
    "TodoWrite": ("update_steps", partial(_static_schema, "update_steps"), ()),
}

# Complete bijective 1:1 AGY-style snake_case aliases for all non-semantic Claude Code
# built-in tools (lossless JSON Schema + 0 ms streaming rename; never collides with MCP).
_BUILTIN_ALIAS_MAP: dict[str, str] = {
    # Direct AGY-native names matching Antigravity 2.37.0 toolset
    "WebFetch": "read_url_content",
    "WebSearch": "search_web",
    "Agent": "invoke_subagent",
    "SendMessage": "send_message",
    "ListAgents": "manage_subagents",
    "ScheduleWakeup": "schedule",
    "Workflow": "run_workflow",
    # Clean AGY-style snake_case names for all remaining Claude Code built-in tools
    "TaskCreate": "create_task",
    "TaskGet": "get_task",
    "TaskList": "list_tasks",
    "TaskUpdate": "update_task",
    "TaskStop": "stop_task",
    "TaskOutput": "get_task_output",
    "BashOutput": "command_status",
    "KillShell": "kill_command",
    "EnterPlanMode": "enter_plan_mode",
    "ExitPlanMode": "exit_plan_mode",
    "EnterWorktree": "enter_worktree",
    "ExitWorktree": "exit_worktree",
    "Monitor": "watch_process",
    "ReportFindings": "report_findings",
    "Skill": "load_skill",
    "ToolSearch": "search_tools",
    "ListMcpResourcesTool": "list_mcp_resources",
    "ReadMcpResourceTool": "read_mcp_resource",
    "ReadMcpResourceDirTool": "read_mcp_resource_dir",
    "NotebookEdit": "edit_notebook",
    "Artifact": "publish_artifact",
    "ArtifactComments": "artifact_comments",
    "ArtifactData": "artifact_data",
    "ArtifactCheck": "artifact_check",
    "DesignSync": "design_sync",
    "LSP": "code_intelligence",
    "CronCreate": "create_schedule",
    "CronDelete": "delete_schedule",
    "CronList": "list_schedules",
    "RemoteTrigger": "remote_trigger",
    "PushNotification": "send_notification",
    "SendFeedback": "submit_feedback",
    "SubagentHandback": "subagent_handback",
    "CrossSessionMessage": "cross_session_message",
}
_BUILTIN_ALIAS_REVERSE: dict[str, str] = {alias: native for native, alias in _BUILTIN_ALIAS_MAP.items()}

# Deterministic Antigravity-native descriptions for ALL built-in alias tools (never copy CC prose/markup).
_BUILTIN_ALIAS_DESCRIPTIONS: dict[str, str] = {
    "read_url_content": "Fetch content from a URL and answer the given prompt against the retrieved page.",
    "search_web": "Perform a web search for a given query and return relevant results with URL citations.",
    "invoke_subagent": "Launch a subagent to handle a delegated, multi-step task in its own context and return a concise report.",
    "send_message": "Send a message to another agent (parent, subagent, or peer) by recipient identifier.",
    "manage_subagents": "List active agents and subagents available for messaging or management.",
    "schedule": "Schedule a wakeup or delayed resume to continue monitoring or periodic work.",
    "run_workflow": "Execute a workflow script that orchestrates multiple subagents and tool calls deterministically.",
    "create_task": "Create a tracked task item for the current coding session.",
    "get_task": "Retrieve the details and current status of a tracked task by ID.",
    "list_tasks": "List all tracked tasks and their current statuses.",
    "update_task": "Update a tracked task's status, description, or metadata.",
    "stop_task": "Stop a running background task by its task ID.",
    "get_task_output": "Retrieve output from a background or completed task by ID.",
    "command_status": "Check the live status and recent output of a running background command.",
    "kill_command": "Terminate a running background shell command by ID.",
    "enter_plan_mode": "Enter planning mode to inspect the workspace and design an implementation plan before editing files.",
    "exit_plan_mode": "Exit planning mode and present the completed implementation plan for user review.",
    "enter_worktree": "Create and switch into an isolated git worktree for scoped work.",
    "exit_worktree": "Exit the current isolated git worktree and return to the primary workspace.",
    "watch_process": "Start a background watcher that streams stdout events from a long-running command or script.",
    "report_findings": "Report structured code-review findings as a typed list.",
    "load_skill": "Load and execute a named skill's instructions for the current task.",
    "search_tools": (
        "Fetch full schema definitions for deferred tools so they can be invoked. "
        'Use "select:<name>[,<name>...]" to load specific tools by name, or pass keywords to search.'
    ),
    "list_mcp_resources": "List available resources exposed by connected MCP servers.",
    "read_mcp_resource": "Read a specific resource from a connected MCP server by URI.",
    "read_mcp_resource_dir": "List entries in a resource directory exposed by a connected MCP server.",
    "edit_notebook": "Edit, insert, or delete a cell in a Jupyter notebook (.ipynb) file.",
    "publish_artifact": "Create or update a structured markdown artifact document.",
    "artifact_comments": "Read or manage review comments attached to a workspace artifact.",
    "artifact_data": "Read or update structured data payloads backing a workspace artifact.",
    "artifact_check": "Validate a workspace artifact for formatting or structural issues.",
    "design_sync": "Synchronize design specifications or UI assets with the current workspace.",
    "code_intelligence": "Query language-server code intelligence (definitions, references, hover, symbols) for a file location.",
    "create_schedule": "Create a recurring or one-shot scheduled job.",
    "delete_schedule": "Delete an existing scheduled job by ID.",
    "list_schedules": "List active scheduled jobs.",
    "remote_trigger": "Manage or invoke a remote automation trigger.",
    "send_notification": "Send a short status notification to the user.",
    "submit_feedback": "Submit structured diagnostic feedback.",
    "subagent_handback": "Deliver the final structured report from a delegated subagent back to its caller.",
    "cross_session_message": "Send a message to another active session.",
}

_DROPPED_DECLARATION_NAMES: frozenset[str] = frozenset({"DeferredToolPlaceholder"})
_RESERVED_DEFERRED_BUILTINS: frozenset[str] = (
    frozenset(_NATIVE_DECLARATION_MAP)
    | frozenset(_BUILTIN_ALIAS_MAP)
    | _DROPPED_DECLARATION_NAMES
)
_RESERVED_DEFERRED_UPSTREAM: frozenset[str] = (
    frozenset(primary for primary, _, _ in _NATIVE_DECLARATION_MAP.values())
    | frozenset(comp for _, _, comps in _NATIVE_DECLARATION_MAP.values() for comp, _ in comps)
    | frozenset(_BUILTIN_ALIAS_REVERSE)
)
_CAMEL_BOUNDARY_1 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")
_VALID_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_MCP_DOUBLE_UNDERSCORE_RE = re.compile(r"__+")


def normalize_mcp_tool_name(
    name: str,
    used_names: set[str] | frozenset[str] = frozenset(),
) -> str | None:
    """Normalize Claude Code ``mcp__<server>__<tool>`` to collision-free ``mcp_<server>_<tool>``."""
    if not isinstance(name, str) or not name.startswith("mcp__"):
        return None
    base = _MCP_DOUBLE_UNDERSCORE_RE.sub("_", name)
    if base == name:
        return None
    cand = base
    suffix = 2
    while cand in used_names:
        cand = f"{base}_{suffix}"
        suffix += 1
    return cand


def _auto_snake_alias(name: str) -> str | None:
    """Convert any future PascalCase/camelCase built-in tool name to AGY-style snake_case.

    Returns None for already-snake_case names or MCP tools (``mcp__*``).
    """
    if not name or name.startswith("mcp__") or not any(ch.isupper() for ch in name):
        return None
    s = _CAMEL_BOUNDARY_1.sub(r"\1_\2", name)
    s = _CAMEL_BOUNDARY_2.sub(r"\1_\2", s).lower()
    if s.endswith("_tool") and len(s) > 5:
        s = s[:-5]
    if s != name and _VALID_TOOL_NAME_RE.match(s):
        return s
    return None


_READ_CONTINUATION_SCHEMA_FNS = frozenset({
    _schema_replace_file_content,
    _schema_multi_replace_file_content,
})


def _build_schema(schema_fn: Any, *, allow_read_continuations: bool, allow_append: bool = False) -> dict[str, Any]:
    if schema_fn is _schema_write_to_file:
        return schema_fn(allow_read_continuations=allow_read_continuations, allow_append=allow_append)
    if schema_fn in _READ_CONTINUATION_SCHEMA_FNS:
        return schema_fn(allow_read_continuations=allow_read_continuations)
    return schema_fn()


def _copy_tool_metadata(src: dict[str, Any], dst: dict[str, Any]) -> dict[str, Any]:
    for key in ("cache_control", "defer_loading"):
        if key in src:
            dst[key] = deepcopy(src[key])
    return dst


class ToolAlgebra:
    """Stateless declaration and message projector between Claude Code and AGY tool sets."""

    def __init__(
        self,
        *,
        enabled_native_tools: frozenset[str] | None = None,
        expose_companions: bool = True,
        enable_continuations: bool = True,
        map_builtin_aliases: bool | None = None,
    ) -> None:
        self._enabled = (
            frozenset(_NATIVE_DECLARATION_MAP)
            if enabled_native_tools is None
            else frozenset(enabled_native_tools) & frozenset(_NATIVE_DECLARATION_MAP)
        )
        self._expose_companions = expose_companions
        self._enable_continuations = enable_continuations
        self._map_builtin_aliases = (
            enabled_native_tools is None if map_builtin_aliases is None else bool(map_builtin_aliases)
        )

    def project_declarations(
        self,
        tools: list[dict[str, Any]] | None,
        *,
        agy_doc: Mapping[str, Any] | None = None,
        preserve_indices: bool = False,
    ) -> tuple[list[dict[str, Any]], ActiveToolMap]:
        """Project standard Claude Code tool declarations to AGY declarations."""
        if not isinstance(tools, list):
            return [], ActiveToolMap({}, frozenset(), self._enable_continuations)

        descriptions = antigravity_tool_descriptions(agy_doc)
        raw_names = {t.get("name") for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}
        # Continuations (Append/Overwrite=false and line-scoped Edit) require the client to
        # declare Read so Step-1 Read calls never emit an undeclared native tool.
        will_map_read = (
            "Read" in self._enabled
            and "view_file" not in raw_names
            and any(
                isinstance(t, dict)
                and t.get("name") == "Read"
                and t.get("type") in (None, "custom")
                for t in tools
            )
        )
        allow_read_cont = self._enable_continuations and will_map_read
        edit_declared = any(
            isinstance(t, dict) and t.get("name") == "Edit" and t.get("type") in (None, "custom")
            for t in tools
        )

        projected: list[dict[str, Any]] = []
        native_to_primary: dict[str, str] = {}
        upstream_enabled: set[str] = set()
        alias_upstream_to_native: dict[str, str] = {}
        emitted_names: set[str] = set()

        for tool in tools:
            if not isinstance(tool, dict):
                projected.append(deepcopy(tool))
                continue
            name = tool.get("name")
            if not isinstance(name, str) or tool.get("type") not in (None, "custom"):
                projected.append(deepcopy(tool))
                if isinstance(name, str):
                    emitted_names.add(name)
                continue

            if name in _DROPPED_DECLARATION_NAMES:
                if preserve_indices:
                    projected.append(deepcopy(tool))
                continue

            if name in self._enabled:
                primary_name, primary_fn, companions = _NATIVE_DECLARATION_MAP[name]
                # Avoid colliding with any existing unrelated tool declaration.
                if primary_name in raw_names or primary_name in emitted_names:
                    projected.append(deepcopy(tool))
                    emitted_names.add(name)
                    continue

                allow_append = allow_read_cont and edit_declared
                decl = _copy_tool_metadata(tool, _build_schema(
                    primary_fn, allow_read_continuations=allow_read_cont,
                    allow_append=allow_append,
                ))
                if primary_name in descriptions:
                    desc = descriptions[primary_name]
                    if primary_name == "write_to_file" and not allow_append:
                        desc = desc.replace(", or append to an existing file when Append is true", "").replace(" or Append", "")
                    decl["description"] = desc
                elif primary_name == "write_to_file" and not allow_append and isinstance(decl.get("description"), str):
                    decl["description"] = decl["description"].replace(
                        ", or append to an existing file when Append is true", "",
                    ).replace(" or Append", "")
                projected.append(decl)
                emitted_names.add(primary_name)
                native_to_primary[name] = primary_name
                upstream_enabled.add(primary_name)

                if self._expose_companions and not preserve_indices:
                    for comp_name, comp_fn in companions:
                        if comp_name not in raw_names and comp_name not in emitted_names:
                            comp_decl = _build_schema(comp_fn, allow_read_continuations=allow_read_cont)
                            if comp_name in descriptions:
                                comp_decl["description"] = descriptions[comp_name]
                            if "defer_loading" in tool:
                                comp_decl["defer_loading"] = tool["defer_loading"]
                            projected.append(comp_decl)
                            emitted_names.add(comp_name)
                            upstream_enabled.add(comp_name)
                continue

            if self._map_builtin_aliases:
                if name.startswith("mcp__"):
                    mcp_alias = normalize_mcp_tool_name(name, raw_names | emitted_names)
                    if mcp_alias and mcp_alias != name:
                        decl = deepcopy(tool)
                        decl["name"] = mcp_alias
                        projected.append(decl)
                        emitted_names.add(mcp_alias)
                        native_to_primary[name] = mcp_alias
                        upstream_enabled.add(mcp_alias)
                        alias_upstream_to_native[mcp_alias] = name
                        continue
                alias = _BUILTIN_ALIAS_MAP.get(name) or _auto_snake_alias(name)
                if alias and alias != name and alias not in raw_names and alias not in emitted_names:
                    decl = deepcopy(tool)
                    decl["name"] = alias
                    fallback_desc = _BUILTIN_ALIAS_DESCRIPTIONS.get(alias)
                    if alias in _BINARY_NATIVE_ALIAS_DESCS:
                        decl["description"] = descriptions.get(alias, fallback_desc or "")
                    elif fallback_desc:
                        decl["description"] = fallback_desc
                    projected.append(decl)
                    emitted_names.add(alias)
                    native_to_primary[name] = alias
                    upstream_enabled.add(alias)
                    alias_upstream_to_native[alias] = name
                    continue

            projected.append(deepcopy(tool))
            emitted_names.add(name)

        return projected, ActiveToolMap(
            native_to_primary=native_to_primary,
            upstream_enabled=frozenset(upstream_enabled),
            enable_continuations=self._enable_continuations and ("Read" in native_to_primary),
            alias_upstream_to_native=alias_upstream_to_native,
            native_edit_declared=edit_declared,
        )

    def project_tool_choice(self, tool_choice: Any, active: ActiveToolMap) -> Any:
        out = deepcopy(tool_choice)
        if isinstance(out, dict) and out.get("type") == "tool":
            name = out.get("name")
            if isinstance(name, str) and name in active.native_to_primary:
                out["name"] = active.native_to_primary[name]
        return out

    def project_messages(
        self,
        messages: list[dict[str, Any]],
        active: ActiveToolMap,
        *,
        fanout_meta: dict[str, dict[str, Any]] | None = None,
        call_origins: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Project historical assistant tool_use + user tool_result + tool_reference blocks.

        Also deterministically folds 1:N parallel fan-out child blocks (``<orig>__sub0..k-1``)
        back into a single ``multi_replace_file_content`` call and merged ``tool_result``.
        Works both with warm ``fanout_meta`` and completely stateless when cache is cold.
        """
        meta = fanout_meta or {}
        origins = call_origins or {}
        out_messages = deepcopy(messages)
        previous_folds: dict[str, set[str]] = {}
        # Reserve IDs across the whole history, not only in the adjacent pair.
        history_ids: Counter[str] = Counter()
        if "multi_replace_file_content" in active.upstream_enabled:
            for msg in out_messages:
                if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                    continue
                role = msg.get("role")
                if role not in ("assistant", "user"):
                    continue
                block_type, id_key = ("tool_use", "id") if role == "assistant" else ("tool_result", "tool_use_id")
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == block_type:
                        cid = block.get(id_key)
                        if isinstance(cid, str):
                            history_ids[cid] += 1

        for i, msg in enumerate(out_messages):
            if not isinstance(msg, dict):
                previous_folds = {}
                continue
            role = msg.get("role")
            if isinstance(role, str) and role in ("system", "developer"):
                continue
            folds = previous_folds
            previous_folds = {}
            if not isinstance(msg.get("content"), list):
                continue
            if role == "assistant":
                j = i + 1
                while (
                    j < len(out_messages)
                    and isinstance(out_messages[j], dict)
                    and isinstance(out_messages[j].get("role"), str)
                    and out_messages[j].get("role") in ("system", "developer")
                ):
                    j += 1
                next_msg = out_messages[j] if j < len(out_messages) else None
                adjacent_results = (
                    self._group_fanout_blocks(next_msg["content"], "tool_result", "tool_use_id")
                    if history_ids and isinstance(next_msg, dict) and next_msg.get("role") == "user"
                    and isinstance(next_msg.get("content"), list) else {}
                )
                msg["content"], previous_folds = self._project_assistant_blocks(
                    msg["content"], active, meta, origins, adjacent_results, history_ids,
                )
            elif role == "user":
                msg["content"] = self._project_user_blocks(msg["content"], active, folds)

        return out_messages

    @staticmethod
    def _group_fanout_blocks(
        blocks: list[Any], block_type: str, id_key: str,
    ) -> dict[str, list[tuple[int, int, dict[str, Any]]]]:
        groups: dict[str, list[tuple[int, int, dict[str, Any]]]] = {}
        for pos, block in enumerate(blocks):
            if not isinstance(block, dict) or block.get("type") != block_type:
                continue
            cid = block.get(id_key)
            parsed = parse_fanout_child_id(cid) if isinstance(cid, str) else None
            if parsed is not None:
                parent, sub_idx = parsed
                groups.setdefault(parent, []).append((sub_idx, pos, block))
        return groups

    def _project_assistant_blocks(
        self,
        blocks: list[Any],
        active: ActiveToolMap,
        fanout_meta: dict[str, dict[str, Any]],
        call_origins: dict[str, dict[str, Any]],
        adjacent_results: dict[str, list[tuple[int, int, dict[str, Any]]]],
        history_ids: Counter[str],
    ) -> tuple[list[Any], dict[str, set[str]]]:
        foldable: dict[str, list[tuple[int, int, dict[str, Any]]]] = {}
        folded_child_ids: dict[str, set[str]] = {}
        if "multi_replace_file_content" in active.upstream_enabled:
            for pid, entries in self._group_fanout_blocks(blocks, "tool_use", "id").items():
                ordered = sorted(entries, key=lambda e: e[0])
                if len(ordered) < 2 or any(idx != i for i, (idx, _, _) in enumerate(ordered)):
                    continue
                children = [child for _, _, child in ordered]
                if any(
                    child.get("name") != "Edit" or child["id"] in call_origins
                    or not isinstance(child.get("input"), dict)
                    or not all(isinstance(child["input"].get(k), str) for k in ("file_path", "old_string", "new_string"))
                    for child in children
                ):
                    continue
                if len({child["input"]["file_path"] for child in children}) != 1:
                    continue
                child_ids = {child["id"] for child in children}
                returned = adjacent_results.get(pid, [])
                if len(returned) != len(child_ids) or {b["tool_use_id"] for _, _, b in returned} != child_ids:
                    # Fold only a complete, adjacent call/result pair.
                    continue
                if history_ids[pid] or any(history_ids[cid] != 2 for cid in child_ids):
                    # Do not collide with an existing parent or consume children
                    # whose IDs also occur outside this call/result pair.
                    continue
                foldable[pid] = ordered
                folded_child_ids[pid] = child_ids
        consumed_positions: set[int] = set()
        first_pos_map: dict[int, str] = {}
        for pid, entries in foldable.items():
            positions = [pos for _, pos, _ in entries]
            first_pos_map[min(positions)] = pid
            consumed_positions.update(positions)

        result: list[Any] = []
        for pos, block in enumerate(blocks):
            if pos in first_pos_map:
                pid = first_pos_map[pos]
                entries = foldable[pid]
                cached = fanout_meta.get(pid)
                if isinstance(cached, dict) and cached.get("orig_name") and isinstance(cached.get("orig_input"), dict):
                    result.append({
                        "type": "tool_use",
                        "id": pid,
                        "name": cached["orig_name"],
                        "input": deepcopy(cached["orig_input"]),
                    })
                else:
                    # Pure stateless reconstruction from the Edit children themselves!
                    chunks = []
                    target_file = ""
                    for _, _, child in entries:
                        cin = child.get("input") or {}
                        target_file = target_file or str(cin.get("file_path", ""))
                        chunk: dict[str, Any] = {
                            "TargetContent": str(cin.get("old_string", "")),
                            "ReplacementContent": str(cin.get("new_string", "")),
                        }
                        if isinstance(cin.get("replace_all"), bool):
                            chunk["AllowMultiple"] = cin["replace_all"]
                        chunks.append(chunk)
                    result.append({
                        "type": "tool_use",
                        "id": pid,
                        "name": "multi_replace_file_content",
                        "input": {
                            "TargetFile": target_file,
                            "Instruction": "Apply multiple replacements",
                            "ReplacementChunks": chunks,
                        },
                    })
                continue

            if pos in consumed_positions:
                continue

            if isinstance(block, dict) and block.get("type") == "tool_use":
                cid = block.get("id")
                origin = call_origins.get(cid) if isinstance(cid, str) else None
                name, args = block.get("name"), block.get("input")
                if isinstance(origin, dict) and isinstance(origin.get("orig_name"), str) and isinstance(origin.get("orig_input"), dict):
                    block = {**block, "name": origin["orig_name"], "input": deepcopy(origin["orig_input"])}
                elif isinstance(name, str) and isinstance(args, dict):
                    new_name, new_args = active.forward_call(name, args)
                    block = {**block, "name": new_name, "input": new_args}
            result.append(block)
        return result, folded_child_ids

    def _project_user_blocks(
        self, blocks: list[Any], active: ActiveToolMap, previous_folds: dict[str, set[str]],
    ) -> list[Any]:
        fanout_results = self._group_fanout_blocks(blocks, "tool_result", "tool_use_id") if previous_folds else {}
        foldable = {
            pid: sorted(entries, key=lambda e: e[0])
            for pid, entries in fanout_results.items()
            if pid in previous_folds and len(entries) == len(previous_folds[pid])
            and {b["tool_use_id"] for _, _, b in entries} == previous_folds[pid]
        }
        consumed: set[int] = set()
        first_pos: dict[int, str] = {}
        for pid, entries in foldable.items():
            positions = [pos for _, pos, _ in entries]
            first_pos[min(positions)] = pid
            consumed.update(positions)

        out: list[Any] = []
        for pos, block in enumerate(blocks):
            if pos in first_pos:
                pid = first_pos[pos]
                entries = foldable[pid]
                any_error = any(bool(b.get("is_error")) for _, _, b in entries)
                parts: list[Any] = []
                for sub_i, _, b in entries:
                    status_tag = "ERROR" if b.get("is_error") else "OK"
                    parts.append({"type": "text", "text": f"[chunk {sub_i + 1}: {status_tag}]"})
                    parts.extend(_project_result_content(b.get("content"), active))
                merged: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": pid,
                    "content": parts,
                }
                if any_error:
                    merged["is_error"] = True
                out.append(merged)
                continue

            if pos in consumed:
                continue

            # Rewrite deferred-tool tool_reference entries inside tool_result content lists.
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and isinstance(block.get("content"), list)
            ):
                block = {**block, "content": _project_result_content(block["content"], active)}
            out.append(block)
        return out


def _project_result_content(content: Any, active: ActiveToolMap) -> list[Any]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    out = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "tool_reference":
            name = item.get("tool_name")
            if isinstance(name, str):
                mapped = active.native_to_primary.get(name) or active.deferred_native_to_upstream.get(name)
                if mapped:
                    item = {**item, "tool_name": mapped}
        out.append(item)
    return out


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                chunks.append(item["text"])
        return "\n".join(chunks)
    return ""
