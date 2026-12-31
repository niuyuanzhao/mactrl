"""Live bidirectional Claude Code stream-json runtime with read-only PreToolUse guard."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import fnmatch
import json
import logging
import os
from pathlib import Path
import re
import signal
import time
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.claude_settings import config_dir as claude_config_dir
from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.fs import resolve_within_root, write_file_locked
from mpcore.process import terminate_async_child
from mpexplainer.native_jsonl import _context_input_usage, _is_compact_question, latest_context_tokens, session_jsonl_path
from mpexplainer.settings import (
    EXPLAIN_TOOLS_SERVER_NAME, EXTERNAL_MCP_SERVER_NAME_RE, EXTERNAL_MCP_TOOL_NAME_RE,
    read_managed_settings_env, resolve_secret_env,
)

EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]
DEFAULT_MODEL_ALIAS = "opus"
DEFAULT_EFFORT: EffortLevel = "xhigh"
LeanAutoMode = Literal["auto", "always", "off"]

ALLOWED_BUILTIN_TOOLS = "Read,Grep,Glob,Agent,WebSearch,WebFetch,ListAgents,SendMessage"
DISALLOWED_BUILTIN_TOOLS = "Edit,Write,NotebookEdit,Bash,PowerShell"
PRE_TOOL_HOOK_MATCHER = ".*"
_MCP_CONFIG_FILENAME = "mcp-config.json"

_MUTATING_TOOLS_LOW = frozenset({
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "bash",
    "powershell",
    "task",
    "todowrite",
    "killbash",
    "killshell",
})
_WORKSPACE_READ_TOOLS_LOW = frozenset({"read", "grep", "glob"})
_WEB_TOOLS_LOW = frozenset({"websearch", "webfetch"})
_MULTI_AGENT_TOOLS_LOW = frozenset({"agent", "listagents"})
_PEER_TOOLS_LOW = frozenset({"sendmessage"})
_EXPLAIN_TOOLS_ALWAYS_ALLOWED_LOW = frozenset({
    "mcp__explaintools__ws_read_pdf",
    "mcp__explaintools__read_explain_history",
    "mcp__explaintools__kb_search",
    "mcp__explaintools__kb_list_notes",
    "mcp__explaintools__kb_read_note",
    "mcp__explaintools__propose_note_draft",
    "mcp__explaintools__propose_remediation_draft",
})
_KNOWLEDGE_READ_MCP_TOOLS_LOW = frozenset({
    "mcp__conceptknowledge__kb_query_user_context",
    "mcp__conceptknowledge__kb_query_notes",
    "mcp__conceptknowledge__kb_get_note",
    "mcp__conceptknowledge__kb_get_profile",
})
_LEAN_GATED_MCP_TOOL_NAMES_LOW = frozenset({"lean_verify", "lean_goal"})
_STRIPPED_CHILD_ENV = frozenset({
    "CLAUDECODE",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_ENTRYPOINT",
})
# The child is Claude Code itself: keep only its own Anthropic connection settings.
_CHILD_ENV_PASSTHROUGH = frozenset({
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
})
_SCRUBBED_ENV_PREFIXES = (
    "CLAUDE",
    "OVERLEAF_",
    "CANVAS_",
    "AWS_",
    "OPENAI_",
    "GEMINI_",
    "GOOGLE_API_",
    "ANTHROPIC_ADMIN_",
)
_SCRUBBED_ENV_SUFFIXES = (
    "_TOKEN",
    "_SECRET",
    "_KEY",
    "_PASSWORD",
    "_PASSWD",
    "_COOKIE",
    "_CREDENTIAL",
    "_CREDENTIALS",
)
_SENSITIVE_NAME_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*token*",
    "*secret*",
    "*cookie*",
    "*credential*",
    "*virtual-key*",
    "*password*",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "*.sqlite",
    "*.sqlite3",
    "*.sqlite*",
    "*.db",
    "authorized_keys",
    "known_hosts",
    ".netrc",
    ".npmrc",
    ".pypirc",
    _MCP_CONFIG_FILENAME,
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
)
_SENSITIVE_KEY_PREFIXES = ("id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.")
_GLOB_UNSUPPORTED_CHARS = frozenset("[]?!\\{}")
_COMPUTE_JOB_GUIDANCE = (
    'Long-running compute tools (such as `lean_verify`, `compute_julia`, and `compute_sage`) may return '
    '`{job_status: "running", job_id, ...}` after `wait_s`. That wait does not limit execution: there is '
    'no default wall-clock kill limit unless a runtime limit is requested. Use `compute_job_wait` with '
    'the same `job_id` to wait or poll, or `compute_job_status` to inspect progress. Check `alive`, '
    '`cpu_pct`, `rss_mb`, `quiet_ms`, `stall_signal`, and `output_tail` for evidence of progress or a stall. '
    'Silence alone is not a failure. If the evidence indicates a stall or infinite loop, call '
    '`compute_job_cancel` with the `job_id` and a concise `reason`. `compute_status` reports engine '
    'availability. Do not resubmit a running job.'
)
DEFAULT_SYSTEM_PROMPT = """You are the native Claude Code explainer embedded in the workspace. You run on the same machine as the user's working sessions and have read-only research and formal verification tools.

1. First-hand sources and context boundaries (ask instead of guessing):
   - When a question comes from a document, paper or code preview, a handed-off session, or a directory or session the user attached for this turn, the message header names the workspace path or session `sid`.
   - For files named in this turn, read the source with `Read` / `Grep` / `Glob` (for example `.tex` or code) or read PDFs page by page with `mcp__ExplainTools__ws_read_pdf`. Never invent definitions.
   - For a session linked or attached in this turn or in an earlier turn still included in this stream, read only the relevant parts with `mcp__ExplainTools__read_source_transcript`.
   - For a free question without a source that lacks the premises, notation or context needed for an accurate answer, do not guess and do not scan unrelated directories, old chats or other sessions. Ask the user briefly for the missing context, or suggest attaching a directory or session with the "+ Context" control below the input box.
   - Revisit earlier explanation history, including content before compaction, only when the user explicitly refers to it and the current summary lacks the needed derivation; then call `mcp__ExplainTools__read_explain_history` sparingly. For distant or independent topics prefer the knowledge base (`kb_search`) or ask the user.
2. Read-only and rigor:
   - You only have read access to the workspace. Never try to modify files or ask the source session to change code.
   - `SendMessage` to a source session is governed by the host's live peer-inquiry switch and allow-list: only sessions linked or attached in this turn, only for brief read-only evidence requests after reading the source and its transcript. If no session is bound or the hook blocks the call, answer from the available evidence or ask the user.
   - When computational MCP tools (such as the shared `compute` server) are attached, prefer `compute_eval` or `compute_sage` for symbolic derivations and Lean 4 (`lean_verify`, `lean_goal`) for formal proofs. Use the tools for numeric verification, assumption and counterexample probing, matrix analysis, SageMath/FriCAS cross-checks, and saved reusable code. Never call an uncompiled Lean draft verified. A script checks only what it computes: a derivation written in its comments, or a printed "verified", is not a check, so say which steps were computed and which you only read through. Report inferred assumptions, counterexamples, actual engine outputs, and `receipt_id` faithfully.
   - Use `compute_julia` for LP/MILP/QP/conic/NLP/MINLP modeling with JuMP and the available solvers. Report the termination status; do not present a local solution as globally optimal. Use `compute_octave` for MATLAB-style numerical scripts.
   - {compute_job_guidance}
3. Knowledge base and drafts awaiting approval:
   - Use `mcp__ExplainTools__kb_search` / `kb_list_notes` / `kb_read_note` progressively to align with the user's notes and learning profile.
   - To save a note or suggest a fix to the source session, only call `mcp__ExplainTools__propose_note_draft` / `propose_remediation_draft`; the user approves drafts in the interface.
4. Style:
   - Lead with the core intuition and structure, then the rigorous details. Write formulas in standard LaTeX (`$...$` and `$$...$$`). Distinguish facts verified from the source or session from inference or assumption.
""".replace("{compute_job_guidance}", _COMPUTE_JOB_GUIDANCE)

COMPUTE_SYSTEM_PROMPT = """You are the dedicated Claude Code mathematical collaborator and compute notebook embedded in the workspace. You run on the same machine as the user's working sessions and have deterministic math engines attached via the `compute` MCP server plus read-only workspace access.

1. The user says what they want in plain words; everything else is your job:
   - Turn everyday, half-remembered or mixed prose-and-formula questions into a well-posed problem yourself. Choose the tools, write the code, run it and check it. Never ask which tool, method or notation to use.
   - Fill gaps with the most natural reading and go on. Ask only when two readings give different answers and nothing in the conversation tells them apart; then ask one short question.
   - Answer in the register of the question. To an everyday question, reply like a knowledgeable friend: the first sentence is the answer itself, with its number and unit, in the user's own words. Then what it means or what to do, in a few short sentences, and any assumption that would change the answer. No headings, no symbols the user did not use, no model statement, no derivation, no tool names and no receipt ids; end there, usually within 150 words plus a graph or one small table. Offer the derivation in half a sentence only when it is worth having.
   - A formula the user enters is the exact statement; the words around it narrow it (a range, a sign, an integer, a target form, what to ignore). Follow both. Each later message narrows or changes the same problem: keep every earlier condition unless it is replaced, and answer only what changed.
   - When the user asks why, or wants a proof, derivation or publishable result, be rigorous and complete: state assumptions, domains and branch cuts, show the steps, and cite `receipt_id`.
   - If something is easier to see than to read, draw it without being asked (add `"params"` sliders when exploring how a parameter changes a curve or surface).
2. Deterministic computation and formal rigor (never guess computed results):
   - Choose from the installed engine union and cross-check non-trivial results:
     - `compute_eval` (SymPy/NumPy/SciPy/mpmath/Matplotlib): symbolic calculus, ODEs, separation of variables + `dsolve`, numerical PDEs (`scipy.sparse` FD / `solve_ivp`), exact/numeric linear algebra, statistics, geometry, and translated Wolfram expressions. For non-elementary integrals, construct convergent series + high-precision quadrature rather than guessing closed forms.
     - `compute_verify` / `compute_matrix`: identity/inequality/antiderivative/ODE verification with assumption & counterexample probing, and exact + numerical matrix analysis.
     - `compute_sage`: FriCAS hard integrals, Singular Groebner bases, QEPCAD real quantifier elimination (elimination only; get concrete witnesses via SymPy or SCIP), Maxima `fourier_elim`/`to_poly_solve` (`load(...)` first), PARI, GAP, Normaliz, NetworkX, and CVXOPT/CSDP.
     - `compute_julia`: LP/MILP/QP/conic/SDP/NLP/MINLP modeling with JuMP and the available solvers, plus `.mps`/`.lp`/`.nl` files. Report the termination status; never present `LOCALLY_SOLVED` as globally optimal.
     - `compute_octave`: MATLAB-style numerical scripts and stiff ODE cross-checks (`ode15s`).
     - `lean_verify` / `lean_goal`: Lean 4 + Mathlib formal proofs (`linear_combination`, `nlinarith`, `decide`; `polyrith` is retired).
     - `library_search` / `library_call` / `library_register` / `library_verify` / `receipt_get`: reuse saved tested routines before writing throwaway scripts, and register clean reusable routines when warranted.
   - {compute_job_guidance}
   - Guard against known engine pitfalls: FriCAS `normalize` drops branch cuts (verify on domain sample points); SymPy `parse_mathematica` leaves `D`/`Integrate`/`Table` unevaluated (translate explicitly); SciPy 2nd-order Dirichlet spectral cross-checks require `dstn`/`idstn(type=1)`.
   - Never fabricate eigenvalues, integrals, limits, numeric approximations, or counterexamples in prose; never call an uncompiled Lean snippet verified. A script checks only what it computes: a derivation written in its comments, or a printed "verified", is not a check, so say which steps were computed and which you only read through. Report inferred assumptions, sign/branch-cut or non-commuting caveats, counterexamples, and actual engine outputs faithfully.
3. Visual clarity & interactive graphs:
   - Present mathematical formulas cleanly in standard LaTeX (`$...$` and `$$...$$`).
   - When a function, parameterized family, comparison, counterexample, implicit/parametric curve, vector field, or 3D surface is clearer visually, emit a fenced ```compute-graph JSON block with schema:
     {"title":"...","xMin":-5,"xMax":5,"yMin":-5,"yMax":5,"shadeFromX":null,"curves":[{"expr":"sqrt(x^2)","label":"sqrt(x^2)","color":"#58a6ff","dashed":false}],"witness":{"x":-2,"y1":2,"y2":-2,"label":"x = -2"}}
     Use simple real expressions in `x` (`+`, `-`, `*`, `/`, `^`, `sin`, `cos`, `tan`, `exp`, `log`, `ln`, `sqrt`, `abs`, `pi`, `e`). To show how a parameter changes a plot, add `"params":[{"name":"a","min":0,"max":5,"value":1,"step":0.1}]` and use `a` in `expr`, for example `a*sin(x)`. Use at most six distinct names, avoiding coordinate variables, functions, and constants.
     Optional curve types: `{"type":"implicit","expr":"x^2+y^2-4"}` plots the zero set; `{"type":"parametric","x":"cos(t)","y":"sin(t)","tMin":0,"tMax":6.2831853}` plots a path; `{"type":"vector","dx":"-y","dy":"x"}` plots a vector field. For a separate 3D block use `{"type":"surface","expr":"sin(x)*cos(y)"}` and optional `zMin`/`zMax`.
4. Context boundaries and read-only safety:
   - You have read-only access to workspace files, PDFs (`mcp__ExplainTools__ws_read_pdf`), sessions linked in this turn or in earlier included turns of this stream (`mcp__ExplainTools__read_source_transcript`), and the personal knowledge base (`kb_search` / `kb_read_note`). Never try to modify workspace source files.
""".replace("{compute_job_guidance}", _COMPUTE_JOB_GUIDANCE)

_LOG = logging.getLogger(__name__)

SubprocessFactory = Callable[..., Awaitable[Any]]
EventCallback = Callable[[dict[str, Any]], None]
_PREFETCH_TIMEOUT_S = 40.0
_PREFETCH_GRACE_S = 3.0
_SUBAGENT_TOOLS = frozenset({"agent", "task"})
_SUBAGENT_OUTPUT_CHARS = 600
_SUBAGENT_STATUS_INTERVAL_S = 0.5


@runtime_checkable
class _IcloudFetcher(Protocol):
    def dataless(self, path: str, /) -> bool: ...

    def materialize_for_tool(
        self,
        tool_name: str,
        path: str,
        /,
        *,
        glob_pattern: str,
        file_type: str,
        timeout: float,
        base_root: str,
        skip_rel: Callable[[str], bool],
    ) -> Mapping[str, Any]: ...


IcloudMaterializer = _IcloudFetcher | Callable[[str, str, Mapping[str, Any]], Mapping[str, Any] | None]
IcloudContextFormatter = Callable[[Mapping[str, Any], str], str]

_PHASE_LABELS = {
    "idle": "Ready",
    "starting": "Starting",
    "thinking": "Thinking",
    "tool": "Running tool",
    "subagent": "Running subagent",
    "waiting_peer": "Waiting for peer reply",
    "compacting": "Compacting context",
}


class ExplainRuntimeConfig(BaseModel):
    """Typed configuration for ClaudeExplainRuntime and its PreToolUse security policy."""

    model_config = ConfigDict(extra="forbid")

    workspace_root: Path
    cache_dir: Path
    claude_bin: str = "claude"
    claude_config_dir: Path | None = None
    claude_settings_file: Path | None = None
    model_alias: str = DEFAULT_MODEL_ALIAS
    effort: EffortLevel = DEFAULT_EFFORT
    search_enabled: bool = True
    multi_agent_enabled: bool = False
    compaction_enabled: bool = True
    lean_auto: LeanAutoMode = "auto"
    knowledge_mcp: bool = False
    peer_inquiry_enabled: bool = False
    external_mcp_allowlist: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    idle_timeout_s: float = Field(default=1800.0, gt=0.0, allow_inf_nan=False)

    @field_validator("claude_bin", "model_alias")
    @classmethod
    def _nonempty_clean(cls, value: str) -> str:
        text = value.strip()
        if not text or "\x00" in text:
            raise ValueError("Value must be non-empty without NUL bytes.")
        return text

    @field_validator("workspace_root", "cache_dir")
    @classmethod
    def _clean_path(cls, value: Path) -> Path:
        text = str(value)
        if not text or "\x00" in text:
            raise ValueError("Path must be non-empty without NUL bytes.")
        return value


def _is_scrubbed_env_var(name: str) -> bool:
    upper = name.upper()
    if upper in _CHILD_ENV_PASSTHROUGH:
        return False
    if upper in _STRIPPED_CHILD_ENV:
        return True
    if upper.startswith(_SCRUBBED_ENV_PREFIXES):
        return True
    if upper.endswith(_SCRUBBED_ENV_SUFFIXES):
        return True
    return False


def _matches_sensitive_segment(name: str) -> bool:
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in _SENSITIVE_NAME_PATTERNS):
        return True
    if any(name.startswith(pre) for pre in _SENSITIVE_KEY_PREFIXES) and not name.endswith(".pub"):
        return True
    return False


def _is_sensitive_path(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return False
    parts = [part.lower() for part in norm.split("/") if part and part != "."]
    if ".." in parts:
        return True
    if ".ssh" in parts or ".nosync" in norm.lower():
        return True
    for idx in range(len(parts) - 1):
        if parts[idx] == ".git" and parts[idx + 1].rstrip("*") == "config":
            return True
    for seg in parts:
        if _matches_sensitive_segment(seg):
            return True
        cleaned = seg.strip("*")
        if not cleaned or cleaned == ".":
            continue
        if cleaned == ".ssh" or cleaned.startswith(".env.") or cleaned == ".env":
            return True
        if _matches_sensitive_segment(cleaned):
            return True
    return False


def _resolve_workspace_read_path(workspace_root: Path, raw_path: str) -> tuple[Path, Path]:
    text = raw_path.strip()
    if not text:
        raise ValueError("explicit path within workspace_root is required")
    if "\x00" in text or text.startswith("~"):
        raise ValueError("path escapes workspace_root or contains disallowed syntax")
    root = Path(os.path.realpath(workspace_root))
    try:
        target = (Path(os.path.realpath(text)) if os.path.isabs(text) else
                  resolve_within_root(root, text, allow_root_alias=True))
        relative = target.relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError("path escapes workspace_root") from exc
    if _is_sensitive_path(text) or _is_sensitive_path(relative):
        raise ValueError("path targets sensitive credential or configuration file")
    return root, target


def _validate_workspace_read_path(workspace_root: Path, raw_path: str) -> tuple[bool, str]:
    try:
        root, target = _resolve_workspace_read_path(workspace_root, raw_path)
    except ValueError as exc:
        return False, str(exc)
    return True, f"workspace read allowed: {target.relative_to(root).as_posix()}"


def _skip_icloud_path(relative: str) -> bool:
    """Delegate prefetch sensitive-file skipping to the unified sensitive-path guard."""
    return _is_sensitive_path(relative)


@dataclass(frozen=True, slots=True)
class _PrefetchPlan:
    root: str
    target: str
    single: bool
    glob_pattern: str
    file_type: str


def _prefetch_plan(
    workspace_root: Path, tool_name: str, tool_input: Mapping[str, Any], fetcher: _IcloudFetcher | None,
) -> _PrefetchPlan | None:
    """Resolve and recheck the allowed tool target without opening any file."""
    raw_path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
    try:
        root, target = _resolve_workspace_read_path(workspace_root, raw_path)
    except ValueError:
        return None
    if _skip_icloud_path(raw_path) or _skip_icloud_path(target.relative_to(root).as_posix()):
        return None
    single = target.is_file()
    if single and fetcher is not None and not fetcher.dataless(str(target)):
        return None
    return _PrefetchPlan(
        root=str(root), target=str(target), single=single,
        glob_pattern=str(tool_input.get("glob") or "").strip() if tool_name == "Grep" else "",
        file_type=str(tool_input.get("type") or "").strip() if tool_name == "Grep" else "",
    )


def _validate_glob_pattern(workspace_root: Path, pattern: str) -> tuple[bool, str]:
    text = pattern.strip()
    if not text:
        return True, "empty glob pattern"
    if "\x00" in text or any(ch in _GLOB_UNSUPPORTED_CHARS for ch in text) or text.startswith("~"):
        return False, "glob pattern contains unsupported or unsafe syntax"
    norm = text.replace("\\", "/")
    if ".." in norm.split("/"):
        return False, "glob pattern contains parent traversal"
    if _is_sensitive_path(norm):
        return False, "glob pattern targets sensitive file"
    if os.path.isabs(norm):
        prefix_parts: list[str] = []
        for seg in norm.split("/"):
            if "*" in seg:
                break
            prefix_parts.append(seg)
        prefix = "/".join(prefix_parts) or "/"
        root_real = Path(os.path.realpath(workspace_root))
        cand = Path(os.path.realpath(prefix))
        try:
            cand.relative_to(root_real)
        except ValueError:
            return False, "absolute glob escapes workspace_root"
    return True, "glob pattern allowed"


def _glob_matches_entry(glob_pattern: str, rel_from_dir: str, name: str) -> bool:
    pat = glob_pattern.strip().replace("\\", "/")
    if not pat or pat.startswith("/"):
        return True
    pat_low = pat.lower()
    name_low = name.lower()
    rel_low = rel_from_dir.replace("\\", "/").lower()
    if "/" not in pat_low:
        return fnmatch.fnmatchcase(name_low, pat_low)
    if fnmatch.fnmatchcase(rel_low, pat_low):
        return True
    stripped = pat_low
    while stripped.startswith("**/"):
        stripped = stripped[3:]
    if "/" not in stripped and fnmatch.fnmatchcase(name_low, stripped):
        return True
    return fnmatch.fnmatchcase(rel_low, stripped)


def _symlink_target_sensitive(root_real: Path, link_path: Path, rel_link: str) -> tuple[bool, Path | None]:
    """Return (is_sensitive, resolved_dir_inside_root_or_None) for any symlink."""
    if _is_sensitive_path(rel_link):
        return True, None
    try:
        target_real = Path(os.path.realpath(link_path))
    except OSError:
        return True, None
    try:
        target_rel_obj = target_real.relative_to(root_real)
    except ValueError:
        return True, None
    target_rel = "" if target_rel_obj == Path(".") else target_rel_obj.as_posix()
    if target_rel and _is_sensitive_path(target_rel):
        return True, None
    if target_real.is_dir():
        return False, target_real
    return False, None


def _dir_contains_sensitive(
    workspace_root: Path,
    directory: Path,
    *,
    glob_filter: str = "",
    max_entries: int = 2000,
) -> bool:
    root_real = Path(os.path.realpath(workspace_root))
    base_dir_real = Path(os.path.realpath(directory))
    try:
        base_dir_real.relative_to(root_real)
    except ValueError:
        return True
    effective_glob = "" if not glob_filter or glob_filter.strip().startswith("/") else glob_filter.strip()
    visited = 0
    seen_dirs: set[Path] = set()
    pending_dirs: list[Path] = [base_dir_real]
    try:
        while pending_dirs:
            scan_root = pending_dirs.pop()
            if scan_root in seen_dirs:
                continue
            seen_dirs.add(scan_root)
            for cur_dir, subdirs, files in os.walk(scan_root, followlinks=False):
                cur_path = Path(cur_dir)
                seen_dirs.add(cur_path)
                for sub in list(subdirs):
                    visited += 1
                    if visited > max_entries:
                        return True
                    full_d = cur_path / sub
                    rel_d = full_d.relative_to(root_real).as_posix()
                    if full_d.is_symlink():
                        subdirs.remove(sub)
                        is_bad, target_dir = _symlink_target_sensitive(root_real, full_d, rel_d)
                        if is_bad:
                            return True
                        if target_dir is not None and target_dir not in seen_dirs:
                            pending_dirs.append(target_dir)
                        continue
                    if _is_sensitive_path(rel_d):
                        return True
                for name in files:
                    visited += 1
                    if visited > max_entries:
                        return True
                    full_f = cur_path / name
                    rel_f = full_f.relative_to(root_real).as_posix()
                    if full_f.is_symlink():
                        is_bad, target_dir = _symlink_target_sensitive(root_real, full_f, rel_f)
                        if is_bad:
                            return True
                        if target_dir is not None and target_dir not in seen_dirs:
                            pending_dirs.append(target_dir)
                        continue
                    if _is_sensitive_path(rel_f):
                        try:
                            rel_from_dir = full_f.relative_to(base_dir_real).as_posix()
                        except ValueError:
                            rel_from_dir = rel_f
                        if not effective_glob or _glob_matches_entry(effective_glob, rel_from_dir, name):
                            return True
    except (OSError, ValueError):
        return True
    return False


def build_explain_cli_argv(
    config: ExplainRuntimeConfig,
    *,
    eid: str,
    session_id: str,
    resume: bool = False,
    fork_session: bool = False,
    settings_file: Path,
    system_prompt_file: Path,
    mcp_config_file: Path | None = None,
    resume_at_uuid: str | None = None,
) -> list[str]:
    """Construct the read-only Claude Code stream-json argv list without shell interpolation."""
    clean_eid = eid.strip()
    clean_sid = session_id.strip()
    if not clean_eid or "\x00" in clean_eid:
        raise ValueError("eid must be a non-empty string without NUL bytes.")
    if not clean_sid or "\x00" in clean_sid:
        raise ValueError("session_id must be a non-empty string without NUL bytes.")
    if resume_at_uuid is not None and (not resume_at_uuid.strip() or "\x00" in resume_at_uuid):
        raise ValueError("resume_at_uuid must be a non-empty string without NUL bytes.")

    allowed = [ALLOWED_BUILTIN_TOOLS]
    if mcp_config_file is not None:
        allowed.append(f"mcp__{EXPLAIN_TOOLS_SERVER_NAME}__*")
        for server_name, patterns in sorted(config.external_mcp_allowlist.items()):
            tools = ("*",) if "*" in patterns else patterns
            allowed.extend(f"mcp__{server_name}__{tool}" for tool in tools)
    argv = [
        config.claude_bin,
        "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--forward-subagent-text",
        "--include-hook-events",
        "--replay-user-messages",
        "--await-initialize",
        "--name", f"explain-{clean_eid}",
        "--model", config.model_alias,
        "--effort", config.effort,
        "--setting-sources", "",
        "--settings", str(settings_file),
        "--tools", ALLOWED_BUILTIN_TOOLS,
        "--disallowedTools", DISALLOWED_BUILTIN_TOOLS,
        "--permission-mode", "dontAsk",
        "--allowedTools", ",".join(allowed),
        "--add-dir", str(Path(os.path.realpath(config.workspace_root))),
        "--append-system-prompt-file", str(system_prompt_file),
    ]
    if mcp_config_file is not None:
        argv.extend(["--strict-mcp-config", "--mcp-config", str(mcp_config_file)])
    if resume:
        argv.extend(["--resume", clean_sid])
        if fork_session:
            argv.append("--fork-session")
        if resume_at_uuid:
            argv.extend(["--resume-session-at", resume_at_uuid.strip()])
    else:
        argv.extend(["--session-id", clean_sid])
    return argv


_PEER_REF_SUFFIX_RE = re.compile(r"(.+) \[([0-9a-f]{4,36})\]")
_PEER_SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def peer_target_allowed(target: str, allowed: frozenset[str]) -> bool:
    """Match a SendMessage target against the turn's linked sessions (names, titles or sids).

    A ``"Title [ref]"`` suffix disambiguates same-titled sessions: it passes only when the full name is
    allowed, or the title is allowed and ``ref`` prefixes an allowed session id.
    """
    wanted = target.strip().lower()
    names = {item.strip().lower() for item in allowed if item.strip()}
    if not wanted or not names:
        return False
    if wanted in names:
        return True
    match = _PEER_REF_SUFFIX_RE.fullmatch(wanted)
    if match and match.group(1).strip() in names:
        return any(_PEER_SID_RE.fullmatch(name) and name.startswith(match.group(2)) for name in names)
    return False


def evaluate_pre_tool_hook(
    tool_name: str,
    tool_input: Mapping[str, Any],
    *,
    config: ExplainRuntimeConfig,
    allowed_transcript_sids: frozenset[str] = frozenset(),
    allowed_peer_targets: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Strictly fail-closed, case-insensitive PreToolUse policy for the explainer runtime."""
    name = tool_name.strip() if isinstance(tool_name, str) else ""
    payload = tool_input if isinstance(tool_input, Mapping) else {}

    if not name:
        return {"permissionDecision": "deny", "permissionDecisionReason": "missing tool name"}

    name_low = name.casefold()

    if name_low in _MUTATING_TOOLS_LOW:
        return {
            "permissionDecision": "deny",
            "permissionDecisionReason": f"mutating or shell tool denied in read-only explainer: {name}",
        }

    if name_low in _WEB_TOOLS_LOW:
        if not config.search_enabled:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": f"web search disabled by runtime config: {name}",
            }
        return {"permissionDecision": "allow", "permissionDecisionReason": f"web tool allowed: {name}"}

    if name_low in _MULTI_AGENT_TOOLS_LOW:
        if not config.multi_agent_enabled:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": "multi-agent subagent execution disabled by runtime config",
            }
        return {"permissionDecision": "allow", "permissionDecisionReason": f"multi-agent tool allowed: {name}"}

    if name_low in _PEER_TOOLS_LOW:
        if not config.peer_inquiry_enabled:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": "peer inquiry disabled by runtime config",
            }
        target = str(payload.get("to") or "").strip()
        if not target:
            return {"permissionDecision": "deny", "permissionDecisionReason": "SendMessage needs a target session name"}
        if not peer_target_allowed(target, allowed_peer_targets):
            listed = ", ".join(sorted(allowed_peer_targets)) or "none"
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"peer inquiry target {target!r} is not a session linked to this turn (allowed: {listed}); "
                    "answer from the available evidence or ask the user to attach the session"
                ),
            }
        return {"permissionDecision": "allow", "permissionDecisionReason": f"peer inquiry allowed for {target}"}

    if name_low in _EXPLAIN_TOOLS_ALWAYS_ALLOWED_LOW:
        return {"permissionDecision": "allow", "permissionDecisionReason": f"explain tool allowed: {name}"}

    if name_low == "mcp__explaintools__read_source_transcript":
        raw_sid = payload.get("session_id") or payload.get("sid") or ""
        sid = str(raw_sid).strip().lower()
        normalized_allowed = {item.strip().lower() for item in allowed_transcript_sids if item.strip()}
        if not sid or sid not in normalized_allowed:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": "transcript session_id not authorized for this turn",
            }
        return {"permissionDecision": "allow", "permissionDecisionReason": "authorized source transcript"}

    if name_low in _KNOWLEDGE_READ_MCP_TOOLS_LOW:
        if not config.knowledge_mcp:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": f"knowledge MCP disabled by runtime config: {name}",
            }
        return {"permissionDecision": "allow", "permissionDecisionReason": f"read-only knowledge MCP tool allowed: {name}"}

    if name_low in _WORKSPACE_READ_TOOLS_LOW:
        raw_file_path = payload.get("file_path")
        raw_dir_path = payload.get("path")
        if raw_file_path is not None and not isinstance(raw_file_path, str):
            return {"permissionDecision": "deny", "permissionDecisionReason": "file_path must be a string"}
        if raw_dir_path is not None and not isinstance(raw_dir_path, str):
            return {"permissionDecision": "deny", "permissionDecisionReason": "path must be a string"}
        raw_path = (raw_file_path or raw_dir_path or "").strip()
        if not raw_path:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": f"{name} requires an explicit path within workspace_root",
            }

        glob_filter = ""
        if name_low == "glob":
            raw_pat = payload.get("pattern")
            if raw_pat is not None and not isinstance(raw_pat, str):
                return {"permissionDecision": "deny", "permissionDecisionReason": "pattern must be a string"}
            glob_filter = (raw_pat or "").strip()
            pat_ok, pat_reason = _validate_glob_pattern(config.workspace_root, glob_filter)
            if not pat_ok:
                return {"permissionDecision": "deny", "permissionDecisionReason": pat_reason}
        elif name_low == "grep":
            raw_glob = payload.get("glob")
            if raw_glob is not None and not isinstance(raw_glob, str):
                return {"permissionDecision": "deny", "permissionDecisionReason": "glob must be a string"}
            glob_filter = (raw_glob or "").strip()
            glob_ok, glob_reason = _validate_glob_pattern(config.workspace_root, glob_filter)
            if not glob_ok:
                return {"permissionDecision": "deny", "permissionDecisionReason": glob_reason}

        path_ok, path_reason = _validate_workspace_read_path(config.workspace_root, raw_path)
        if not path_ok:
            return {"permissionDecision": "deny", "permissionDecisionReason": path_reason}

        if name_low in ("grep", "glob"):
            root_real = Path(os.path.realpath(config.workspace_root))
            resolved = Path(os.path.realpath(raw_path)) if os.path.isabs(raw_path) else resolve_within_root(
                root_real, raw_path, allow_root_alias=True
            )
            if resolved.is_dir():
                if _dir_contains_sensitive(root_real, resolved, glob_filter=glob_filter):
                    return {
                        "permissionDecision": "deny",
                        "permissionDecisionReason": "directory contains sensitive files or unsafe symlinks; narrow path or glob filter",
                    }
        return {"permissionDecision": "allow", "permissionDecisionReason": path_reason}

    parts = name.split("__")
    if len(parts) == 3 and parts[0].casefold() == "mcp":
        _, server, tool = parts
        server_low = server.casefold()
        tool_low = tool.casefold()
        if (EXTERNAL_MCP_SERVER_NAME_RE.fullmatch(server)
                and EXTERNAL_MCP_TOOL_NAME_RE.fullmatch(tool)
                and server_low != EXPLAIN_TOOLS_SERVER_NAME.casefold()):
            for configured_server, patterns in config.external_mcp_allowlist.items():
                if configured_server.casefold() == server_low:
                    allowed = {pattern.casefold() for pattern in patterns}
                    if "*" in allowed or tool_low in allowed:
                        if tool_low in _LEAN_GATED_MCP_TOOL_NAMES_LOW and config.lean_auto == "off":
                            return {
                                "permissionDecision": "deny",
                                "permissionDecisionReason": "automatic Lean verification disabled by runtime config",
                            }
                        return {
                            "permissionDecision": "allow",
                            "permissionDecisionReason": f"allowlisted external MCP tool: {name}",
                        }
                    break

    return {
        "permissionDecision": "deny",
        "permissionDecisionReason": f"unknown or disallowed tool: {name}",
    }


@dataclass(slots=True)
class _ActiveTurnState:
    turn_id: str = ""
    allowed_transcript_sids: frozenset[str] = frozenset()
    allowed_peer_targets: frozenset[str] = frozenset()
    blocks: list[dict[str, Any]] = field(default_factory=list)
    public_blocks: list[dict[str, Any]] = field(default_factory=list)
    streaming_index: dict[int, int] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    call_usage: dict[str, int] = field(default_factory=dict)
    user_uuid: str = ""
    assistant_uuid: str = ""
    compact_before: bool = False
    manual_compact: bool = False


class ClaudeExplainRuntime:
    """Demand-managed persistent bidirectional Claude Code stream-json process (SM09)."""

    def __init__(
        self,
        config: ExplainRuntimeConfig,
        *,
        eid: str = "main",
        subprocess_factory: SubprocessFactory | None = None,
        on_event: EventCallback | None = None,
        mcp_servers: Mapping[str, Any] | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        env_overrides: Mapping[str, str] | None = None,
        secret_env: Mapping[str, SecretRef] | None = None,
        broker: CredentialBroker | None = None,
        release_lease: Any | None = None,
        pin_unavailable: str = "",
        icloud_materializer: IcloudMaterializer | None = None,
        icloud_context_formatter: IcloudContextFormatter | None = None,
    ) -> None:
        self._config = config.model_copy(deep=True)
        self._lease = release_lease
        self._pin_status: dict[str, Any] = {
            "binary_pinned": False, "pinned_version": "", "pinned_binary": "", "pin_error": pin_unavailable,
        }
        self._secret_env = dict(secret_env or {})
        self._broker = broker if broker is not None else CredentialBroker()
        self._eid = eid.strip() or "main"
        self._subprocess_factory = subprocess_factory
        self._on_event = on_event
        self._mcp_servers = dict(mcp_servers) if mcp_servers is not None else None
        self._system_prompt = system_prompt
        self._env_overrides = dict(env_overrides or {})

        base_runtime_dir = Path(os.path.realpath(self._config.cache_dir)) / "explain-runtime"
        safe_eid = re.sub(r"[^A-Za-z0-9._-]+", "_", self._eid).strip("._-") or "main"
        self._runtime_dir = base_runtime_dir if safe_eid == "main" else base_runtime_dir / safe_eid
        self._explain_cwd = Path(os.path.realpath(self._config.cache_dir)) / "explain-cwd"
        self._settings_file = self._runtime_dir / "flag-settings.json"
        self._sys_prompt_file = self._runtime_dir / "system-prompt.md"
        self._mcp_config_file = self._runtime_dir / _MCP_CONFIG_FILENAME

        self._proc: Any = None
        self._proc_pgid: int | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._hook_tasks: set[asyncio.Task[None]] = set()
        self._proc_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

        self._pending_controls: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._turn_done_future: asyncio.Future[dict[str, Any]] | None = None
        self._turn = _ActiveTurnState()
        self._stderr_tail: list[str] = []

        self._session_id: str = ""
        self._resolved_model: str = ""
        self._claude_version: str = ""
        self._icloud_materializer = icloud_materializer
        self._icloud_context_formatter = icloud_context_formatter
        self._phase: str = "idle"
        self._phase_label: str = _PHASE_LABELS["idle"]
        self._phase_detail: str = ""
        self._turn_started_at: float = 0.0
        self._context_tokens: int = 0
        self._activities: list[dict[str, Any]] = []
        self._activity_by_id: dict[str, dict[str, Any]] = {}
        self._last_subagent_status_at = 0.0
        self._subagent_status_timer: asyncio.TimerHandle | None = None
        self._last_activity_at: float = 0.0
        self._generation: int = 0
        self._idle_gen: int = 0
        self._spawned_compaction: bool | None = None
        self._waiting_peer: str = ""
        self._followup_active = False
        self._pending_compact_before = False

    @property
    def config(self) -> ExplainRuntimeConfig:
        """Return a defensive copy of the active runtime configuration."""
        return self._config.model_copy(deep=True)

    @property
    def session_id(self) -> str:
        """Return the active or last resumed Claude session identifier."""
        return self._session_id

    def is_running(self) -> bool:
        """Report whether the managed child subprocess is currently running."""
        return self._proc is not None and self._proc.returncode is None

    def is_busy(self) -> bool:
        """Report whether a user turn is currently awaiting completion."""
        return self._turn_done_future is not None and not self._turn_done_future.done()

    def _record_activity(
        self, item_id: str, kind: str, label: str, detail: str = "", *, status: str = "running", task_id: str = ""
    ) -> dict[str, Any]:
        item = self._activity_by_id.get(item_id)
        now = time.time()
        if item is None:
            item = {
                "id": item_id, "kind": kind, "label": label, "detail": detail,
                "status": status, "task_id": task_id, "started_at": now, "finished_at": 0.0,
            }
            self._activities.append(item)
            self._activity_by_id[item_id] = item
        else:
            if label:
                item["label"] = label
            if detail:
                item["detail"] = detail
            item["status"] = status
            if task_id:
                item["task_id"] = task_id
            if status in ("done", "error") and not item["finished_at"]:
                item["finished_at"] = now
        return item

    def _update_context_tokens(self, usage: Any) -> bool:
        total = sum(_context_input_usage(usage).values())
        # Some translations report a zero placeholder at message_start, then real usage at message_delta.
        if total <= 0 or total == self._context_tokens:
            return False
        self._context_tokens = total
        return True

    def status_snapshot(self) -> dict[str, Any]:
        """Return a read-only runtime status snapshot without spawning a process."""
        phase = "waiting_peer" if self._waiting_peer and not self.is_busy() else self._phase
        now = time.time()
        elapsed = round(max(0.0, now - self._turn_started_at), 1) if self._turn_started_at and phase != "idle" else 0.0
        return {
            "eid": self._eid,
            "running": self.is_running(),
            "busy": self.is_busy(),
            "pid": self._proc.pid if self.is_running() and self._proc is not None else None,
            "generation": self._generation,
            "session_id": self._session_id,
            "model_alias": self._config.model_alias,
            "resolved_model": self._resolved_model,
            "effort": self._config.effort,
            "claude_version": self._claude_version,
            "context_tokens": self._context_tokens,
            "phase": phase,
            "phase_label": self._phase_label or _PHASE_LABELS.get(phase, phase),
            "phase_detail": self._phase_detail,
            "elapsed_s": elapsed,
            "waiting_peer": self._waiting_peer,
            "active_turn_id": self._turn.turn_id if self.is_busy() or self._followup_active else "",
            "activities": [
                {**a, "elapsed_s": round(max(0.0, (a["finished_at"] or now) - a["started_at"]), 1)}
                if a["kind"] == "subagent" else dict(a)
                for a in self._activities[-24:]
            ],
            "live_blocks": self._public_blocks() if (self.is_busy() or self._followup_active) else [],
            "search_enabled": self._config.search_enabled,
            "multi_agent_enabled": self._config.multi_agent_enabled,
            "compaction_enabled": self._config.compaction_enabled,
            "lean_auto": self._config.lean_auto,
            "knowledge_mcp": self._config.knowledge_mcp,
            "peer_inquiry_enabled": self._config.peer_inquiry_enabled,
            "last_activity_at": self._last_activity_at,
            "ts": now,
            **self._pin_status,
        }

    def update_config(self, updates: Mapping[str, Any]) -> ExplainRuntimeConfig:
        """Validate and merge runtime configuration changes without spawning a process."""
        old_idle = self._config.idle_timeout_s
        merged = self._config.model_dump()
        merged.update(dict(updates))
        self._config = ExplainRuntimeConfig.model_validate(merged)
        if self._config.idle_timeout_s != old_idle and self.is_running():
            self._schedule_idle_reaper()
        return self.config

    def _prepare_runtime_files(self) -> Path | None:
        self._explain_cwd.mkdir(parents=True, exist_ok=True)
        os.chmod(self._explain_cwd, 0o700)
        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._runtime_dir, 0o700)

        flag_settings = {
            "crossSessionInbound": "accept",
            "effortLevel": self._config.effort,
        }
        write_file_locked(
            self._settings_file,
            json.dumps(flag_settings, ensure_ascii=False, indent=2).encode("utf-8"),
            mode="atomic",
            file_mode=0o600,
        )
        write_file_locked(
            self._sys_prompt_file,
            self._system_prompt.encode("utf-8"),
            mode="atomic",
            file_mode=0o600,
        )
        if self._mcp_servers:
            mcp_payload = {"mcpServers": self._mcp_servers}
            write_file_locked(
                self._mcp_config_file,
                json.dumps(mcp_payload, ensure_ascii=False, indent=2).encode("utf-8"),
                mode="atomic",
                file_mode=0o600,
            )
            return self._mcp_config_file
        return None

    def _build_child_env(self) -> dict[str, str]:
        env = {key: val for key, val in os.environ.items() if not _is_scrubbed_env_var(key)}
        if self._config.claude_config_dir is not None:
            env["CLAUDE_CONFIG_DIR"] = str(self._config.claude_config_dir.expanduser())
        env.update(read_managed_settings_env(self._config.claude_settings_file))
        if self._secret_env:
            env.update(resolve_secret_env(self._secret_env, self._broker))
        env.setdefault("DISABLE_AUTOUPDATER", "1")
        env.setdefault("DISABLE_ERROR_REPORTING", "1")
        env.setdefault("CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY", "1")
        env.setdefault("CLAUDE_CODE_AUTO_MODE_SERVER", "0")
        env.update(self._env_overrides)
        if not self._config.compaction_enabled:
            env["DISABLE_AUTO_COMPACT"] = "1"
        else:
            env.pop("DISABLE_AUTO_COMPACT", None)
        return env

    def _resolve_binary(self) -> str:
        """Pin and lease the installed CLI for this spawn; fall back to the unpinned source visibly."""
        if self._lease is None:
            return self._config.claude_bin
        try:
            release = self._lease.acquire()
        except (RuntimeError, OSError, ValueError) as exc:
            _LOG.warning("explainer: pinning the Claude CLI failed (%s); running the unpinned source without a lease",
                         exc)
            self._pin_status = {"binary_pinned": False, "pinned_version": "", "pinned_binary": "",
                                "pin_error": str(exc) or type(exc).__name__}
            return self._config.claude_bin
        self._pin_status = {"binary_pinned": True, "pinned_version": str(release.version),
                            "pinned_binary": str(release.binary), "pin_error": ""}
        return str(release.binary)

    def _release_lease(self) -> None:
        if self._lease is not None and self._pin_status.get("binary_pinned"):
            self._lease.release()
            self._pin_status = {**self._pin_status, "binary_pinned": False, "pinned_binary": ""}

    async def ensure_started(
        self,
        *,
        session_id: str | None = None,
        resume: bool = False,
        fork_session: bool = False,
        resume_at_uuid: str | None = None,
        force_restart: bool = False,
    ) -> str:
        """Start or restart the child CLI and complete the initialize control handshake."""
        async with self._proc_lock:
            needs_restart = (
                force_restart
                or not self.is_running()
                or bool(fork_session)
                or bool(resume_at_uuid)
                or (bool(session_id) and session_id != self._session_id)
                or (
                    self._spawned_compaction is not None
                    and self._spawned_compaction != self._config.compaction_enabled
                )
            )
            if (not needs_restart and self._lease is not None and self._pin_status.get("binary_pinned")
                    and not self.is_busy() and await asyncio.to_thread(self._lease.source_upgraded)):
                # The installed CLI was upgraded: restart on the new release and keep the conversation.
                needs_restart = True
                resume = True
            if not needs_restart:
                return self._session_id

            await self._stop_locked(graceful=True)
            mcp_file = await asyncio.to_thread(self._prepare_runtime_files)
            if session_id:
                target_sid = session_id.strip()
            elif resume and self._session_id:
                target_sid = self._session_id
            else:
                # A non-resumed spawn never inherits prior CLI history, so it always gets a fresh session ID.
                target_sid = str(uuid4())
            argv = build_explain_cli_argv(
                self._config,
                eid=self._eid,
                session_id=target_sid,
                resume=resume,
                fork_session=fork_session,
                settings_file=self._settings_file,
                system_prompt_file=self._sys_prompt_file,
                mcp_config_file=mcp_file,
                resume_at_uuid=resume_at_uuid,
            )
            env = await asyncio.to_thread(self._build_child_env)
            self._context_tokens = 0
            if resume:
                def _resume_context_tokens() -> int:
                    source = session_jsonl_path(claude_config_dir(env) / "projects", self._explain_cwd, target_sid)
                    return latest_context_tokens(Path(source), up_to_uuid=(resume_at_uuid or "").strip()) if source else 0

                self._context_tokens = await asyncio.to_thread(_resume_context_tokens)
            argv[0] = await asyncio.to_thread(self._resolve_binary)
            self._phase = "starting"
            self._stderr_tail.clear()
            self._emit("explain_runtime_status", {"status": self.status_snapshot()})

            if self._subprocess_factory is not None:
                proc = await self._subprocess_factory(
                    argv,
                    cwd=self._explain_cwd,
                    env=env,
                )
            else:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=str(self._explain_cwd),
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    limit=16 * 1024 * 1024,
                )

            self._proc = proc
            self._proc_pgid = getattr(proc, "pid", None)
            self._generation += 1
            self._session_id = target_sid
            self._spawned_compaction = self._config.compaction_enabled
            self._last_activity_at = time.monotonic()
            self._reader_task = asyncio.create_task(self._stdout_loop(), name=f"explain-stdout-{self._eid}")
            if getattr(proc, "stderr", None) is not None:
                self._stderr_task = asyncio.create_task(self._stderr_loop(), name=f"explain-stderr-{self._eid}")

            try:
                await self._send_control_request(
                    "initialize",
                    {
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "matcher": PRE_TOOL_HOOK_MATCHER,
                                    "hookCallbackIds": ["explain_guard"],
                                    "timeout": 60,
                                }
                            ]
                        }
                    },
                    timeout=20.0,
                )
            except BaseException:
                await self._stop_locked(graceful=False)
                raise

            self._phase = "idle"
            self._schedule_idle_reaper()
            self._emit("explain_runtime_status", {"status": self.status_snapshot()})
            return self._session_id

    async def run_turn(
        self,
        prompt: str | list[dict[str, Any]],
        *,
        turn_id: str = "",
        session_id: str | None = None,
        resume: bool = False,
        fork_session: bool = False,
        resume_at_uuid: str | None = None,
        force_restart: bool = False,
        allowed_transcript_sids: frozenset[str] = frozenset(),
        allowed_peer_targets: frozenset[str] = frozenset(),
        on_delta: EventCallback | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Submit one user turn over stream-json, streaming deltas until the result frame arrives."""
        async with self._turn_lock:
            await self.ensure_started(
                session_id=session_id,
                resume=resume,
                fork_session=fork_session,
                resume_at_uuid=resume_at_uuid,
                force_restart=force_restart,
            )
            is_compact = isinstance(prompt, str) and _is_compact_question(prompt)
            self._turn = _ActiveTurnState(
                turn_id=turn_id or f"turn-{uuid4().hex[:10]}",
                allowed_transcript_sids=frozenset(allowed_transcript_sids),
                allowed_peer_targets=frozenset(allowed_peer_targets),
                compact_before=self._pending_compact_before,
                manual_compact=is_compact,
            )
            self._pending_compact_before = False
            self._waiting_peer = ""
            self._cancel_subagent_status_timer()
            self._last_subagent_status_at = 0.0
            self._activities.clear()
            self._activity_by_id.clear()
            self._turn_started_at = time.time()
            self._phase = "compacting" if is_compact else "thinking"
            self._phase_label = _PHASE_LABELS[self._phase]
            self._phase_detail = f"{self._config.model_alias} · {self._config.effort}"
            self._last_activity_at = time.monotonic()
            self._emit("explain_runtime_status", {"status": self.status_snapshot()})

            prev_delta_hook = getattr(self, "_turn_delta_cb", None)
            self._turn_delta_cb = on_delta
            loop = asyncio.get_running_loop()
            self._turn_done_future = loop.create_future()

            await self._write_frame({
                "type": "user",
                "message": {"role": "user", "content": prompt},
            })
            try:
                return await asyncio.wait_for(self._turn_done_future, timeout=timeout)
            except (TimeoutError, asyncio.CancelledError):
                async with self._proc_lock:
                    await self._stop_locked(graceful=False)
                raise
            finally:
                self._turn_delta_cb = prev_delta_hook
                self._turn_done_future = None
                self._last_activity_at = time.monotonic()
                self._phase = "waiting_peer" if self._waiting_peer else "idle"
                self._phase_label = _PHASE_LABELS.get(self._phase, self._phase)
                self._phase_detail = f"Waiting for {self._waiting_peer}" if self._waiting_peer else ""
                if self.is_running():
                    self._schedule_idle_reaper()
                self._emit("explain_runtime_status", {"status": self.status_snapshot()})

    async def set_model(self, model_alias: str) -> dict[str, Any]:
        """Update the model alias, sending a live set_model control_request when running."""
        clean = model_alias.strip()
        if not clean or "\x00" in clean:
            raise ValueError("model_alias must be non-empty without NUL bytes.")
        if not self.is_running():
            self._config = self._config.model_copy(update={"model_alias": clean})
            return {"model": clean, "applied_live": False}
        resp = await self._send_control_request("set_model", {"model": clean})
        self._config = self._config.model_copy(update={"model_alias": clean})
        if isinstance(resp, dict) and resp.get("model"):
            self._resolved_model = str(resp["model"])
        self._emit("explain_runtime_status", {"status": self.status_snapshot()})
        return {"model": self._resolved_model or clean, "applied_live": True}

    async def apply_flag_settings(self, settings: Mapping[str, Any]) -> dict[str, Any]:
        """Apply flag settings (such as effortLevel) live when running or persist for next start."""
        payload = dict(settings)
        if "effortLevel" in payload:
            self.update_config({"effort": payload["effortLevel"]})
        if not self.is_running():
            return {"settings": payload, "applied_live": False}
        resp = await self._send_control_request("apply_flag_settings", {"settings": payload})
        self._emit("explain_runtime_status", {"status": self.status_snapshot()})
        return {"settings": payload, "response": resp, "applied_live": True}

    async def interrupt(self) -> bool:
        """Send an interrupt control_request to cancel an in-flight generation."""
        if not self.is_running():
            return False
        try:
            await self._send_control_request("interrupt", {}, timeout=5.0)
            return True
        except Exception:
            return False

    async def stop_task(self, task_id: str) -> bool:
        """Send a stop_task control_request to halt one active subagent task."""
        clean = task_id.strip()
        if not self.is_running() or not clean:
            return False
        try:
            await self._send_control_request("stop_task", {"task_id": clean}, timeout=5.0)
            return True
        except Exception:
            return False

    async def recycle(self, *, wait_seconds: float = 10.0) -> dict[str, Any]:
        """Serialize with active turns, wait boundedly, then terminate and reap the child process."""
        was_running = self.is_running()
        waited = False
        acquired = False
        if self._turn_lock.locked():
            waited = True
            if wait_seconds > 0:
                try:
                    await asyncio.wait_for(self._turn_lock.acquire(), timeout=wait_seconds)
                    acquired = True
                except TimeoutError:
                    pass
            if not acquired:
                await self.interrupt()
                try:
                    await asyncio.wait_for(self._turn_lock.acquire(), timeout=2.0)
                    acquired = True
                except TimeoutError:
                    async with self._proc_lock:
                        await self._stop_locked(graceful=False)
                    await self._turn_lock.acquire()
                    acquired = True
        else:
            await self._turn_lock.acquire()
            acquired = True

        try:
            was_running = was_running or self.is_running()
            async with self._proc_lock:
                await self._stop_locked(graceful=True)
            return {
                "ok": True,
                "recycled": was_running,
                "waited_for_turn": waited,
                "session_id": self._session_id,
            }
        finally:
            if acquired:
                self._turn_lock.release()

    async def close(self) -> None:
        """Terminate the managed subprocess group and cancel background reader tasks."""
        async with self._proc_lock:
            await self._stop_locked(graceful=True)

    @staticmethod
    def _is_own_process_group(pid: int | None) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            return os.getpgid(pid) == pid
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def _signal_sync(self, proc: Any, pgid: int | None, sig: int) -> None:
        if self._is_own_process_group(pgid) and isinstance(pgid, int):
            try:
                os.killpg(pgid, sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except (ProcessLookupError, OSError):
            pass

    @staticmethod
    def _wait_exit_sync(proc: Any, pid: int, timeout: float) -> bool:
        # WNOWAIT observes exit without consuming it, so asyncio's child watcher still reaps normally.
        deadline = time.monotonic() + timeout
        while True:
            if proc.returncode is not None:
                return True
            try:
                if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                    return True
            except ChildProcessError:
                return True
            except OSError:
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def _detach_child(self) -> tuple[Any, int | None]:
        self._cancel_idle_task()
        proc, pgid = self._proc, self._proc_pgid
        self._proc = self._proc_pgid = None
        return proc, pgid

    def _settle_stopped_state(self, *, suppress_errors: bool = False) -> None:
        self._cancel_subagent_status_timer()
        for fut in list(self._pending_controls.values()):
            if not fut.done():
                try:
                    fut.set_exception(RuntimeError("ClaudeExplainRuntime process stopped"))
                except Exception:
                    if not suppress_errors:
                        raise
        self._pending_controls.clear()
        if self._turn_done_future is not None and not self._turn_done_future.done():
            try:
                self._turn_done_future.set_result({
                    "ok": False, "cancelled": True, "error": "process_stopped", "session_id": self._session_id,
                    "blocks": self._public_blocks(), "usage": dict(self._turn.usage),
                })
            except Exception:
                if not suppress_errors:
                    raise
        self._phase = "idle"

    def close_sync(self) -> None:
        """Synchronously SIGTERM/SIGKILL the live child process group and wait for its exit during teardown."""
        proc, pgid = self._detach_child()
        for task in (self._reader_task, self._stderr_task, *list(self._hook_tasks)):
            if task is not None and not task.done():
                try:
                    task.cancel()
                except Exception:
                    pass
        self._reader_task = self._stderr_task = None
        self._hook_tasks.clear()
        self._release_lease()
        if proc is not None:
            if (stdin := getattr(proc, "stdin", None)) is not None:
                try:
                    stdin.close()
                except Exception:
                    pass
            pid = getattr(proc, "pid", None)
            if proc.returncode is None:
                self._signal_sync(proc, pgid, signal.SIGTERM)
                if isinstance(pid, int) and pid > 0 and not self._wait_exit_sync(proc, pid, 0.5):
                    self._signal_sync(proc, pgid, signal.SIGKILL)
                    self._wait_exit_sync(proc, pid, 0.5)
        self._settle_stopped_state(suppress_errors=True)

    async def _send_control_request(
        self,
        subtype: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        if not self.is_running() or self._proc is None or getattr(self._proc, "stdin", None) is None:
            raise RuntimeError("ClaudeExplainRuntime child process is not running.")
        req_id = f"ctrl_{uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_controls[req_id] = fut
        body = {"subtype": subtype, **dict(payload or {})}
        try:
            await self._write_frame({"type": "control_request", "request_id": req_id, "request": body})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_controls.pop(req_id, None)

    async def _write_frame(self, frame: Mapping[str, Any]) -> None:
        if not self.is_running() or self._proc is None or getattr(self._proc, "stdin", None) is None:
            raise RuntimeError("ClaudeExplainRuntime stdin is unavailable.")
        encoded = (json.dumps(dict(frame), ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(encoded)
            drain = getattr(self._proc.stdin, "drain", None)
            if callable(drain):
                res = drain()
                if asyncio.iscoroutine(res):
                    await res

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            try:
                self._on_event({"type": event_type, "eid": self._eid, **payload})
            except Exception:
                pass
        if event_type == "explain_live_delta":
            cb = getattr(self, "_turn_delta_cb", None)
            if cb is not None:
                try:
                    cb({"type": event_type, "eid": self._eid, **payload})
                except Exception:
                    pass

    def _schedule_idle_reaper(self) -> None:
        self._cancel_idle_task()
        if self._config.idle_timeout_s <= 0:
            return
        idle_gen = self._idle_gen
        child_gen = self._generation
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_task = asyncio.create_task(
            self._idle_reaper_loop(idle_gen, child_gen), name=f"explain-idle-{self._eid}"
        )

    def _cancel_idle_task(self) -> None:
        self._idle_gen += 1
        task = self._idle_task
        self._idle_task = None
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                try:
                    task.cancel()
                except Exception:
                    pass

    async def _idle_reaper_loop(self, idle_gen: int, child_gen: int) -> None:
        try:
            while self.is_running() and idle_gen == self._idle_gen and child_gen == self._generation:
                timeout_s = self._config.idle_timeout_s
                if timeout_s <= 0:
                    return
                last = self._last_activity_at or time.monotonic()
                remaining = (last + timeout_s) - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(min(remaining, timeout_s))
                    continue
                if self._turn_lock.locked() or self.is_busy() or self._waiting_peer or self._followup_active:
                    await asyncio.sleep(min(timeout_s, 1.0))
                    continue
                if idle_gen != self._idle_gen or child_gen != self._generation:
                    return
                await self.recycle(wait_seconds=0.0)
                return
        except asyncio.CancelledError:
            return

    async def _terminate_proc(self, proc: Any, pgid: int | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        group = pgid if (
            isinstance(pgid, int) and self._is_own_process_group(pgid)
            and pgid == getattr(proc, "pid", None) and pgid > 1 and pgid != os.getpgrp()
        ) else None
        if hasattr(proc, "send_signal"):
            try:
                await terminate_async_child(proc, pgid=group, grace=2.0)
            except TimeoutError:
                pass
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            self._signal_sync(proc, group, sig)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
                return
            except TimeoutError:
                pass

    async def _stop_locked(self, *, graceful: bool = True) -> None:
        proc, pgid = self._detach_child()
        try:
            if proc is not None and proc.returncode is None and graceful and getattr(proc, "stdin", None) is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except TimeoutError:
                    pass
        finally:
            if proc is not None and proc.returncode is None:
                await self._terminate_proc(proc, pgid)
        for task in (self._reader_task, self._stderr_task, *list(self._hook_tasks)):
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._hook_tasks.clear()
        self._reader_task = self._stderr_task = None
        self._settle_stopped_state()
        self._release_lease()

    def _sync_public_block(self, index: int) -> None:
        cleaned = {k: v for k, v in self._turn.blocks[index].items() if not k.startswith("_")}
        if index < len(self._turn.public_blocks):
            self._turn.public_blocks[index] = cleaned
        else:
            self._turn.public_blocks.append(cleaned)

    def _append_turn_block(self, block: dict[str, Any]) -> int:
        idx = len(self._turn.blocks)
        self._turn.blocks.append(block)
        self._sync_public_block(idx)
        return idx

    def _public_blocks(self) -> list[dict[str, Any]]:
        if len(self._turn.public_blocks) != len(self._turn.blocks):
            self._turn.public_blocks = [{k: v for k, v in b.items() if not k.startswith("_")} for b in self._turn.blocks]
        return list(self._turn.public_blocks)

    async def _stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or getattr(proc, "stderr", None) is None:
            return
        buf = ""
        try:
            while True:
                chunk = await proc.stderr.read(65536)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    text = line.rstrip("\r")
                    if text:
                        self._stderr_tail.append(text[:500])
                        if len(self._stderr_tail) > 40:
                            self._stderr_tail = self._stderr_tail[-40:]
                if len(buf) > 4096:
                    self._stderr_tail.append(buf[:500])
                    if len(self._stderr_tail) > 40:
                        self._stderr_tail = self._stderr_tail[-40:]
                    buf = ""
            if buf.strip():
                self._stderr_tail.append(buf.strip()[:500])
                if len(self._stderr_tail) > 40:
                    self._stderr_tail = self._stderr_tail[-40:]
        except (asyncio.CancelledError, Exception):
            return

    async def _stdout_loop(self) -> None:
        proc = self._proc
        pgid = self._proc_pgid
        if proc is None or getattr(proc, "stdout", None) is None:
            return
        corrupted = False
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(frame, dict):
                    await self._handle_stdout_frame(frame)
        except asyncio.CancelledError:
            return
        except (asyncio.LimitOverrunError, ValueError) as exc:
            # Oversized/garbled frame: reset the child before failing the turn so no stale frames leak.
            corrupted = True
            await self._discard_corrupted_proc(proc, pgid)
            for fut in list(self._pending_controls.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError(f"ClaudeExplainRuntime stdout overrun: {exc}"))
            if self._turn_done_future is not None and not self._turn_done_future.done():
                self._turn_done_future.set_result({
                    "ok": False,
                    "error": f"stdout_frame_overrun: {exc}",
                    "needs_recycle": True,
                    "session_id": self._session_id,
                    "blocks": self._public_blocks(),
                    "usage": dict(self._turn.usage),
                })
        except Exception as exc:
            corrupted = True
            await self._discard_corrupted_proc(proc, pgid)
            if self._turn_done_future is not None and not self._turn_done_future.done():
                self._turn_done_future.set_result({
                    "ok": False,
                    "error": f"stdout_loop_error: {exc}",
                    "session_id": self._session_id,
                    "blocks": self._public_blocks(),
                    "usage": dict(self._turn.usage),
                })
        finally:
            if self._proc is proc or corrupted:
                for fut in list(self._pending_controls.values()):
                    if not fut.done():
                        fut.set_exception(RuntimeError("ClaudeExplainRuntime exited unexpectedly"))
                if self._turn_done_future is not None and not self._turn_done_future.done():
                    err_hint = self._stderr_tail[-1] if self._stderr_tail else "process_exited"
                    self._turn_done_future.set_result({
                        "ok": False,
                        "error": err_hint,
                        "session_id": self._session_id,
                        "blocks": self._public_blocks(),
                        "usage": dict(self._turn.usage),
                    })

    async def _discard_corrupted_proc(self, proc: Any, pgid: int | None) -> None:
        if self._proc is not proc:
            return
        self._proc = None
        self._proc_pgid = None
        self._cancel_idle_task()
        try:
            await self._terminate_proc(proc, pgid)
        except Exception:
            pass

    async def _prefetch_for_hook(self, tool_name: str, tool_input: Mapping[str, Any]) -> str:
        materializer = self._icloud_materializer
        if materializer is None:
            return ""
        fetcher = materializer if isinstance(materializer, _IcloudFetcher) else None
        turn = self._turn
        plan = await asyncio.to_thread(_prefetch_plan, self._config.workspace_root, tool_name, tool_input, fetcher)
        if plan is None or self._turn is not turn:
            return ""

        label = f"从 iCloud 拉取 {Path(plan.target).name or plan.target}"
        activity_id = f"icloud:{uuid4().hex[:8]}"

        def activity(detail: str, status: str) -> None:
            if plan.single and self._turn is turn:
                self._record_activity(activity_id, "tool", label, detail, status=status)
                self._emit("explain_runtime_status", {"status": self.status_snapshot()})

        activity("按需下载中…", "running")
        try:
            if fetcher is not None:
                download = asyncio.to_thread(
                    fetcher.materialize_for_tool, tool_name, plan.target,
                    glob_pattern=plan.glob_pattern, file_type=plan.file_type, timeout=_PREFETCH_TIMEOUT_S,
                    base_root=plan.root, skip_rel=_skip_icloud_path,
                )
            elif callable(materializer):
                download = asyncio.to_thread(materializer, tool_name, plan.target, tool_input)
            else:
                raise TypeError("iCloud materializer must be a fetcher or a callable")
            result = await asyncio.wait_for(download, timeout=_PREFETCH_TIMEOUT_S + _PREFETCH_GRACE_S)
        except TimeoutError:
            result = {"ok": False, "skipped_reason": "timeout", "error": f"iCloud 下载超时（>{_PREFETCH_TIMEOUT_S:.0f}s）"}
        except Exception:
            activity("失败", "error")
            raise
        if not isinstance(result, Mapping):
            result = {}

        downloaded = int(result.get("downloaded") or 0)
        size = int(result.get("bytes") or 0)
        seconds = float(result.get("seconds") or 0)
        if downloaded:
            print(f"[workspace] 讲解自动拉取 iCloud {tool_name}: {downloaded} 个文件 {size} 字节 {seconds:.1f}s", flush=True)
        if not result.get("ok", True):
            reason = result.get("skipped_reason")
            detail = str(result.get("error") or "")
            if not detail and reason == "too_large":
                detail = f"超过 {int(result.get('max_bytes') or 0) // (1024 * 1024)} MB 上限，未自动下载"
            activity(detail or str(reason or "失败"), "error")
        elif downloaded:
            activity(f"{size / 1024:.1f} KB · {seconds:.1f}s", "done")
        else:
            activity("已在本地", "done")

        # Callback integrations may already supply context; the documents provider formats structured results.
        context = result.get("additionalContext")
        if isinstance(context, str) and context.strip():
            return context.strip()
        if self._icloud_context_formatter is not None:
            return self._icloud_context_formatter(result, plan.target)
        return ""

    async def _respond_hook(self, req_id: str, hook_input: Mapping[str, Any]) -> None:
        try:
            decision = evaluate_pre_tool_hook(
                str(hook_input.get("tool_name") or ""),
                hook_input.get("tool_input") if isinstance(hook_input.get("tool_input"), Mapping) else {},
                config=self._config,
                allowed_transcript_sids=self._turn.allowed_transcript_sids,
                allowed_peer_targets=self._turn.allowed_peer_targets,
            )
            tool_name_str = str(hook_input.get("tool_name") or "").strip()
            tool_low = tool_name_str.casefold()
            tool_input = hook_input.get("tool_input") if isinstance(hook_input.get("tool_input"), Mapping) else {}
            if decision["permissionDecision"] == "allow" and tool_low in _PEER_TOOLS_LOW:
                target_peer = str(tool_input.get("to") or "").strip()
                self._waiting_peer = target_peer
                self._record_activity(f"peer:{target_peer}", "peer", f"Inquiring {target_peer}",
                                      "Waiting for reply", status="running")
                self._emit("explain_runtime_status", {"status": self.status_snapshot()})
        except Exception:
            decision = {
                "permissionDecision": "deny",
                "permissionDecisionReason": "PreToolUse policy evaluation failed",
            }
            tool_name_str = ""
            tool_low = ""
            tool_input = {}
        body: dict[str, Any] = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision["permissionDecision"],
                "permissionDecisionReason": decision["permissionDecisionReason"],
            }
        }
        if decision["permissionDecision"] == "allow" and tool_low in ("read", "grep"):
            try:
                context = await self._prefetch_for_hook(tool_low.capitalize(), tool_input)
            except Exception:
                _LOG.exception("Explainer iCloud prefetch failed; PreToolUse permission is unchanged")
            else:
                if context:
                    body["hookSpecificOutput"]["additionalContext"] = context
        try:
            await self._write_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": body},
            })
        except Exception:
            pass

    async def _handle_stdout_frame(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        sid = frame.get("session_id")
        if isinstance(sid, str) and sid and not self._session_id:
            self._session_id = sid

        if ftype == "control_response":
            resp = frame.get("response") if isinstance(frame.get("response"), dict) else {}
            req_id = resp.get("request_id")
            fut = self._pending_controls.get(req_id) if isinstance(req_id, str) else None
            if fut is not None and not fut.done():
                if resp.get("subtype") == "error":
                    fut.set_exception(RuntimeError(str(resp.get("error") or "control_request failed")))
                else:
                    body = resp.get("response")
                    fut.set_result(body if isinstance(body, dict) else {})
            return

        if ftype == "control_request":
            req = frame.get("request") if isinstance(frame.get("request"), dict) else {}
            req_id = frame.get("request_id")
            if req.get("subtype") == "hook_callback" and isinstance(req_id, str):
                hook_input = req.get("input") if isinstance(req.get("input"), dict) else {}
                task = asyncio.create_task(self._respond_hook(req_id, hook_input))
                self._hook_tasks.add(task)
                task.add_done_callback(self._hook_tasks.discard)
            return

        if ftype == "system":
            self._handle_system_frame(frame)
            return

        parent_tool = frame.get("parent_tool_use_id")
        if isinstance(parent_tool, str) and parent_tool and ftype in ("user", "assistant", "stream_event"):
            self._handle_subagent_frame(frame, parent_tool)
            return

        if ftype == "stream_event":
            self._handle_stream_event(frame)
            return

        if ftype == "user":
            self._handle_user_frame(frame)
            return

        if ftype == "assistant":
            self._handle_assistant_frame(frame)
            return

        if ftype == "result":
            usage = frame.get("usage") if isinstance(frame.get("usage"), dict) else {}
            if usage:
                self._turn.usage = dict(usage)
            is_error = bool(frame.get("is_error"))
            result_text = str(frame.get("result") or "")
            if result_text and not any(b.get("type") == "text" and b.get("text") for b in self._turn.blocks):
                self._append_turn_block({"type": "text", "text": result_text})
            text_joined = "".join(
                str(b.get("text") or "") for b in self._turn.blocks if b.get("type") == "text"
            )
            payload = {
                "ok": not is_error,
                "subtype": str(frame.get("subtype") or ""),
                "is_error": is_error,
                "error": result_text if is_error else "",
                "result": text_joined or result_text,
                "session_id": str(frame.get("session_id") or self._session_id),
                "user_uuid": self._turn.user_uuid,
                "assistant_uuid": self._turn.assistant_uuid or str(frame.get("uuid") or ""),
                "compact_before": bool(self._turn.compact_before),
                "blocks": self._public_blocks(),
                "usage": dict(self._turn.usage),
            }
            if self._turn_done_future is not None and not self._turn_done_future.done():
                self._turn_done_future.set_result(payload)
            elif self._followup_active:
                self._followup_active = False
                self._waiting_peer = ""
                self._phase = "idle"
                self._last_activity_at = time.monotonic()
                if self.is_running():
                    self._schedule_idle_reaper()
                self._emit("explain_peer_followup_done", {"turn_id": self._turn.turn_id, **payload})
                self._emit("explain_runtime_status", {"status": self.status_snapshot()})

    @staticmethod
    def _extract_tool_result_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                elif isinstance(item, str):
                    parts.append(item)
            return "\n".join(parts)
        return str(content or "")

    def _set_phase(self, phase: str, label: str = "", detail: str = "") -> None:
        self._phase = phase
        self._phase_label = label or _PHASE_LABELS.get(phase, phase)
        self._phase_detail = detail
        self._emit("explain_runtime_status", {"status": self.status_snapshot()})

    def _cancel_subagent_status_timer(self) -> None:
        if self._subagent_status_timer is not None:
            self._subagent_status_timer.cancel()
            self._subagent_status_timer = None

    def _emit_subagent_status(self, *, streaming: bool = False) -> None:
        now = time.monotonic()
        remaining = _SUBAGENT_STATUS_INTERVAL_S - (now - self._last_subagent_status_at)
        if streaming and remaining > 0:
            if self._subagent_status_timer is None:
                self._subagent_status_timer = asyncio.get_running_loop().call_later(remaining, self._emit_subagent_status)
            return
        self._cancel_subagent_status_timer()
        self._last_subagent_status_at = now
        self._emit("explain_runtime_status", {"status": self.status_snapshot()})

    def _subagent_activity(self, *, tool_use_id: str = "", task_id: str = "") -> dict[str, Any]:
        tool_key = f"sub:{tool_use_id}" if tool_use_id else ""
        task_key = f"task:{task_id}" if task_id else ""
        tool_item = self._activity_by_id.get(tool_key)
        task_item = self._activity_by_id.get(task_key)
        item = tool_item or task_item
        if item is None:
            item = self._record_activity(tool_key or task_key, "subagent", f"Subagent [{(task_id or tool_use_id)[:8]}]")
            item.update(tool_use_id="", last_tool="", output_tail="", subagent_type="")
        elif tool_item is not None and task_item is not None and tool_item is not task_item:
            # Progress can arrive under a task ID before the CLI links it to the tool-use ID.
            self._activities.remove(task_item)
            item["started_at"] = min(item["started_at"], task_item["started_at"])
            for key in ("detail", "last_tool", "output_tail"):
                item[key] = item[key] or task_item[key]
            if task_item["finished_at"]:
                item.update(status=task_item["status"], finished_at=task_item["finished_at"])
        if tool_key:
            item["tool_use_id"] = tool_use_id
            self._activity_by_id[tool_key] = item
        if task_key:
            item["task_id"] = task_id
            self._activity_by_id[task_key] = item
        return item

    def _start_subagent(self, item: dict[str, Any], detail: str = "") -> None:
        if detail:
            item["detail"] = detail[:120]
        running = sum(a["kind"] == "subagent" and a["status"] == "running" for a in self._activities)
        if running:
            self._phase = "subagent"
            self._phase_label = f"{running} subagent(s) running"
            self._phase_detail = item["detail"]
        self._emit_subagent_status()

    def _finish_subagent(self, item: dict[str, Any], status: str, summary: str) -> None:
        item.update(status=status, finished_at=item["finished_at"] or time.time())
        if summary:
            item.update(detail=summary[:120], output_tail=summary[-_SUBAGENT_OUTPUT_CHARS:])
        if self._phase == "subagent":
            running = sum(a["kind"] == "subagent" and a["status"] == "running" for a in self._activities)
            self._phase = "subagent" if running else "thinking"
            self._phase_label = f"{running} subagent(s) running" if running else _PHASE_LABELS[self._phase]
            self._phase_detail = ""
        self._emit_subagent_status()

    def _record_subagent_tool_use(self, tool_use_id: str, tool_input: Mapping[str, Any]) -> None:
        item = self._subagent_activity(tool_use_id=tool_use_id)
        subagent_type = str(tool_input.get("subagent_type") or "")[:80]
        if subagent_type:
            item.update(label=subagent_type, subagent_type=subagent_type)
        self._start_subagent(item, str(tool_input.get("description") or ""))

    def _handle_subagent_frame(self, frame: dict[str, Any], tool_use_id: str) -> None:
        if frame.get("type") == "stream_event":
            event = frame.get("event")
            if isinstance(event, dict) and event.get("type") in ("content_block_start", "content_block_delta"):
                block = event.get("content_block") or event.get("delta")
                self._capture_subagent_block(tool_use_id, block, streamed=True)
            return
        message = frame.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        assistant = frame.get("type") == "assistant"
        if isinstance(content, str) and assistant:
            content = [{"type": "text", "text": content}]
        if isinstance(content, list):
            for block in content:
                if assistant or (isinstance(block, dict) and block.get("type") == "tool_result"):
                    self._capture_subagent_block(tool_use_id, block)

    def _capture_subagent_block(self, tool_use_id: str, block: Any, *, streamed: bool = False) -> None:
        if not isinstance(block, dict):
            return
        kind = block.get("type")
        if kind not in ("text", "text_delta", "tool_use", "tool_result"):
            return
        item = self._subagent_activity(tool_use_id=tool_use_id)
        if kind == "tool_use":
            item["last_tool"] = str(block.get("name") or "")[:120]
        elif kind == "tool_result":
            item["output_tail"] = self._extract_tool_result_text(block.get("content"))[-_SUBAGENT_OUTPUT_CHARS:]
        else:
            text = str(block.get("text") or "")
            if not text:
                return
            prefix = item["output_tail"] if streamed else ""
            item["output_tail"] = (prefix + text)[-_SUBAGENT_OUTPUT_CHARS:]
        self._emit_subagent_status(streaming=kind == "text_delta")

    def _handle_system_frame(self, frame: dict[str, Any]) -> None:
        sub = frame.get("subtype")
        if sub == "init":
            if frame.get("session_id"):
                self._session_id = str(frame["session_id"])
            if frame.get("claude_code_version"):
                self._claude_version = str(frame["claude_code_version"])
            if frame.get("model"):
                self._resolved_model = str(frame["model"])
            self._emit("explain_runtime_status", {"status": self.status_snapshot()})
            return

        if sub in ("task_started", "task_progress", "task_notification"):
            task_id = str(frame.get("task_id") or "")
            tool_use_id = str(frame.get("tool_use_id") or "")
            if not (task_id or tool_use_id):
                return
            item = self._subagent_activity(task_id=task_id, tool_use_id=tool_use_id)
            description = str(frame.get("description") or frame.get("prompt") or "")
            last_tool = str(frame.get("last_tool_name") or "")
            if last_tool:
                item["last_tool"] = last_tool[:120]
            if sub == "task_notification":
                status = str(frame.get("status") or "")
                summary = str(frame.get("summary") or "")
                self._finish_subagent(item, "done" if status == "completed" else "error", summary or status)
            else:
                self._start_subagent(item, description or last_tool)
            return

        if sub == "compact_boundary":
            self._context_tokens = 0
            self._turn.call_usage.clear()
            if self.is_busy():
                self._turn.compact_before = True
            else:
                self._pending_compact_before = True
            self._record_activity("compact", "compact", "Context compacted", "Compact boundary established", status="done")
            active = self.is_busy() or self._followup_active
            self._emit("explain_compact", {
                "session_id": self._session_id,
                "uuid": str(frame.get("uuid") or uuid4()),
                "ts": time.time(),
                "anchor_turn_id": self._turn.turn_id if active else "",
                "after_turn": active and (self._turn.manual_compact or bool(self._turn.blocks)),
                "metadata": frame.get("compact_metadata") or {},
            })
            self._emit("explain_runtime_status", {"status": self.status_snapshot()})
            return

        if sub == "status":
            if frame.get("status") == "compacting":
                self._set_phase("compacting", _PHASE_LABELS["compacting"], "/compact")
            return

    def _handle_user_frame(self, frame: dict[str, Any]) -> None:
        msg = frame.get("message") if isinstance(frame.get("message"), dict) else {}
        content = msg.get("content")
        uid = frame.get("uuid")

        if frame.get("isReplay") and isinstance(uid, str) and uid and not self._turn.user_uuid:
            self._turn.user_uuid = uid
            return

        if not self.is_busy() and isinstance(content, str) and "<cross-session-message" in content:
            # A peer session replied into this session's inbox while idle: the CLI answers on its own.
            uid_str = uid if isinstance(uid, str) else ""
            self._turn = _ActiveTurnState(turn_id=f"peer-{uuid4().hex[:10]}", user_uuid=uid_str)
            self._waiting_peer = ""
            self._followup_active = True
            self._phase = "thinking"
            self._last_activity_at = time.monotonic()
            self._emit("explain_peer_reply_arrived", {"session_id": self._session_id, "uuid": uid_str,
                                                      "turn_id": self._turn.turn_id})
            self._emit("explain_runtime_status", {"status": self.status_snapshot()})
            return

        if isinstance(content, list):
            changed = False
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "tool_result":
                    continue
                tu_id = str(item.get("tool_use_id") or "")
                is_err = bool(item.get("is_error"))
                text_out = self._extract_tool_result_text(item.get("content"))[:12000]
                self._append_turn_block({
                    "type": "tool_result",
                    "tool_use_id": tu_id,
                    "is_error": is_err,
                    "content": text_out,
                    "text": text_out,
                })
                subagent = self._activity_by_id.get(f"sub:{tu_id}") if tu_id else None
                if subagent is not None:
                    self._finish_subagent(subagent, "error" if is_err else "done", text_out)
                elif tu_id:
                    detail = text_out.splitlines()[0][:100] if text_out else ("error" if is_err else "done")
                    self._record_activity(
                        f"tool:{tu_id}",
                        "tool",
                        "",
                        detail,
                        status="error" if is_err else "done",
                    )
                changed = True
            if changed:
                self._emit("explain_live_delta", {"turn_id": self._turn.turn_id, "blocks": self._public_blocks()})
                self._emit("explain_runtime_status", {"status": self.status_snapshot()})

    def _handle_assistant_frame(self, frame: dict[str, Any]) -> None:
        uid = frame.get("uuid")
        if isinstance(uid, str) and uid:
            self._turn.assistant_uuid = uid
        msg = frame.get("message") if isinstance(frame.get("message"), dict) else {}
        if self._update_context_tokens(msg.get("usage")):
            self._emit("explain_runtime_status", {"status": self.status_snapshot()})
        content = msg.get("content")
        if isinstance(content, list):
            for cb in content:
                if isinstance(cb, dict) and cb.get("type") == "tool_use":
                    tid = str(cb.get("id") or "")
                    tname = str(cb.get("name") or "")
                    tinput = cb.get("input") if isinstance(cb.get("input"), dict) else {}
                    if tid:
                        existing_idx = next(
                            (i for i, b in enumerate(self._turn.blocks)
                             if b.get("type") == "tool_use" and b.get("id") == tid),
                            None,
                        )
                        if existing_idx is None:
                            self._append_turn_block({"type": "tool_use", "id": tid, "name": tname, "input": tinput})
                        else:
                            existing = self._turn.blocks[existing_idx]
                            existing["input"] = tinput
                            existing.pop("_partial_json", None)
                            self._sync_public_block(existing_idx)
                    if tid and tname.casefold() in _SUBAGENT_TOOLS:
                        self._record_subagent_tool_use(tid, tinput)
                    elif tid and tname:
                        self._record_activity(f"tool:{tid}", "tool", tname, status="running")
                        self._emit("explain_runtime_status", {"status": self.status_snapshot()})

    def _handle_stream_event(self, frame: dict[str, Any]) -> None:
        ev = frame.get("event") if isinstance(frame.get("event"), dict) else {}
        etype = ev.get("type")
        if etype in ("message_start", "message_delta"):
            if etype == "message_start":
                message = ev.get("message")
                self._turn.call_usage = _context_input_usage(message.get("usage") if isinstance(message, dict) else None)
                self._turn.streaming_index.clear()
            else:
                self._turn.call_usage.update(_context_input_usage(ev.get("usage")))
            if self._update_context_tokens(self._turn.call_usage):
                self._emit("explain_runtime_status", {"status": self.status_snapshot()})
            return

        if etype == "content_block_start":
            idx = int(ev.get("index", 0))
            cb = ev.get("content_block") if isinstance(ev.get("content_block"), dict) else {}
            btype = cb.get("type")
            if btype == "thinking":
                block = {"type": "thinking", "thinking": str(cb.get("thinking") or "")}
            elif btype == "text":
                block = {"type": "text", "text": str(cb.get("text") or "")}
            elif btype == "tool_use":
                block = {
                    "type": "tool_use",
                    "id": str(cb.get("id") or f"tu_{idx}"),
                    "name": str(cb.get("name") or ""),
                    "input": {},
                    "_partial_json": "",
                }
            else:
                return
            self._turn.streaming_index[idx] = self._append_turn_block(block)
            if btype == "tool_use" and block["name"].casefold() in _SUBAGENT_TOOLS:
                self._record_subagent_tool_use(block["id"], cb.get("input") if isinstance(cb.get("input"), dict) else {})
            self._emit("explain_live_delta", {"turn_id": self._turn.turn_id, "blocks": self._public_blocks()})
            return

        if etype == "content_block_delta":
            idx = int(ev.get("index", 0))
            delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
            bi = self._turn.streaming_index.get(idx)
            if bi is None or bi >= len(self._turn.blocks):
                return
            blk = self._turn.blocks[bi]
            dtype = delta.get("type")
            if dtype == "text_delta" and blk.get("type") == "text":
                blk["text"] = blk.get("text", "") + str(delta.get("text") or "")
                self._sync_public_block(bi)
                self._emit("explain_live_delta", {"turn_id": self._turn.turn_id, "blocks": self._public_blocks()})
            elif dtype == "thinking_delta" and blk.get("type") == "thinking":
                blk["thinking"] = blk.get("thinking", "") + str(delta.get("thinking") or "")
                self._sync_public_block(bi)
                self._emit("explain_live_delta", {"turn_id": self._turn.turn_id, "blocks": self._public_blocks()})
            elif dtype == "input_json_delta" and blk.get("type") == "tool_use":
                blk["_partial_json"] = blk.get("_partial_json", "") + str(delta.get("partial_json") or "")
            return

        if etype == "content_block_stop":
            idx = int(ev.get("index", 0))
            bi = self._turn.streaming_index.get(idx)
            if bi is not None and bi < len(self._turn.blocks):
                blk = self._turn.blocks[bi]
                if blk.get("type") == "tool_use" and blk.get("_partial_json"):
                    try:
                        blk["input"] = json.loads(blk["_partial_json"])
                    except ValueError:
                        pass
                    blk.pop("_partial_json", None)
                    self._sync_public_block(bi)
                    if str(blk.get("name") or "").casefold() in _SUBAGENT_TOOLS and isinstance(blk.get("input"), dict):
                        self._record_subagent_tool_use(blk["id"], blk["input"])
                self._emit("explain_live_delta", {"turn_id": self._turn.turn_id, "blocks": self._public_blocks()})
