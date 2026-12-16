"""3-state proxy micro-loop continuation engine & optimistic recovery state machine.

Handles TWO complementary proxy-driven micro-loops without ever touching host disk:

1. **Planned 2-Step Continuations** (when Tier-3 is required and not downgraded by
   ``RecentReadIndex``):
   - Turn k   (Backend -> Proxy -> Frontend): emit Step 1 (``<orig>__s1``, e.g. Read)
   - Turn k+1 (Frontend -> Proxy, INTERCEPT): parse Read output, synthesize Step 2
     (``<orig>__s2``, e.g. Write/Edit), return instant local synthetic SSE turn
   - Turn k+2 (Frontend -> Proxy -> Backend): collapse 4 synthetic messages back
     into 2 canonical Backend messages, keeping Turn k thinking/signatures intact

2. **Optimistic Tier-1 -> Tier-3 On-Demand Recovery** (zero overhead on success!):
   - Turn k   (Backend -> Proxy -> Frontend): emit optimistic single-step ``Edit(orig)``
   - Turn k+1 (Frontend -> Proxy, INTERCEPT ONLY IF recoverable error):
     If Claude Code returns ``"File has not been read yet"`` or ``"Found N matches"``
     (with original ``StartLine``/``EndLine``), intercept locally and emit ``Read(<orig>__r1)``
   - Turn k+2 (Frontend -> Proxy, INTERCEPT): parse Read output, synthesize disambiguated
     retry ``Edit(<orig>__r2)``, return local synthetic SSE turn
   - Turn k+3 (Frontend -> Proxy -> Backend): collapse all 6 synthetic messages back
     into 2 canonical Backend messages — zero wasted LLM turns, zero leaked error noise!

Also checks runtime ``Read`` output format integrity during line-scoped edits and trips
``DriftGuard.trip_runtime_halt()`` if upstream Claude Code mutates its Read format.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import posixpath
import re
from threading import RLock
import time
from typing import TYPE_CHECKING, Any, Callable, Protocol

from mpcore.fs import write_file_locked

from .tool_algebra import ContinuationPlan, DirectCall, _extract_tool_result_text, _has_edit_bounds, _valid_edit_bounds

if TYPE_CHECKING:
    from .drift_guard import DriftGuard
    from .dynamic_tier import RecentReadIndex

_LOGGER = logging.getLogger(__name__)


class StateWriter(Protocol):
    """Persistence hook for the fold/fanout/origin snapshot (e.g. a coalescing background writer)."""

    def changed(self) -> int: ...

    def start(self) -> bool: ...

    def stop(self, timeout: float = 3.0) -> bool: ...

_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.IGNORECASE)
# Reminders are unnumbered metadata. Never strip a tag from a numbered file line.
_READ_REMINDER_RE = re.compile(
    r"^[ \t]*<system-reminder>[\s\S]*?</system-reminder>[ \t]*(?:\r?\n|\Z)",
    re.IGNORECASE | re.MULTILINE,
)
_READ_LINE_RE = re.compile(r"^[ \t]*([0-9]{1,10})(?:→|\t)(.*)\Z")
_DEFAULT_READ_LIMIT = 2000
_EMPTY_READ_RE = re.compile(
    r"\s*(?:warning:\s*)?(?:the\s+)?file\s+(?:is\s+empty|exists but has empty contents)[.!]?\s*",
    re.IGNORECASE,
)
_ENOENT_RE = re.compile(
    r"\A\s*(?:error:\s*)?(?:file does not exist\b|file not found\b|cannot find the file\b"
    r"|no such file or directory\b|enoent(?:\s*[:,]|\b.*?no such file or directory\b)"
    r"|\[errno 2\]\s+no such file or directory\b)",
    re.IGNORECASE,
)
_TRUNCATION_HINTS = (
    "exceeds maximum",
    "output was truncated",
    "content truncated",
    "file content too large",
    "binary file",
    "cannot read binary",
)
_SYSTEM_MSG_ROLES = frozenset({"system", "developer"})
_SYSTEM_TRUNCATION_BANNER_RE = re.compile(
    r"\[Truncated:\s*PARTIAL\s+view\s*[—–-]\s*(.+?):\s*showing\b[^\n\]]*\]",
    re.IGNORECASE,
)
_SYSTEM_TRUNCATION_FALLBACK_RE = re.compile(
    r"\[Truncated:\s*|\bPARTIAL\s+view\b",
    re.IGNORECASE,
)


def _norm_abs_path(path: Any) -> str | None:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    stripped = path.strip()
    if not stripped:
        return None
    return posixpath.normpath(stripped) if posixpath.isabs(stripped) else stripped


def _is_system_message(msg: Any) -> bool:
    return isinstance(msg, Mapping) and msg.get("role") in _SYSTEM_MSG_ROLES


def _extract_message_text(msg: Any) -> str:
    if not isinstance(msg, Mapping):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    return ""


def _extract_truncated_read_paths(system_msgs: Sequence[Any]) -> tuple[frozenset[str], bool]:
    """Extract file paths named in out-of-band role=system Read truncation notices."""
    paths: set[str] = set()
    wildcard = False
    for msg in system_msgs:
        text = _extract_message_text(msg)
        if not text:
            continue
        matched = False
        for raw_path in _SYSTEM_TRUNCATION_BANNER_RE.findall(text):
            matched = True
            norm = _norm_abs_path(raw_path)
            if norm:
                paths.add(norm)
            stripped = raw_path.strip()
            if stripped:
                paths.add(stripped)
        if not matched and _SYSTEM_TRUNCATION_FALLBACK_RE.search(text):
            wildcard = True
    return frozenset(paths), wildcard


def _is_path_externally_truncated(path: Any, truncated_paths: frozenset[str], wildcard: bool) -> bool:
    if wildcard:
        return True
    if not truncated_paths or not isinstance(path, str) or not path:
        return False
    norm = _norm_abs_path(path)
    return path in truncated_paths or (norm is not None and norm in truncated_paths)


def _locate_trailing_turn(messages: Sequence[Any]) -> tuple[Any, dict[str, Any], list[Any]] | None:
    """Locate (prior_msg, trailing_user_msg, trailing_system_msgs), skipping role=system/developer trailers."""
    idx = len(messages) - 1
    trailing_system: list[Any] = []
    while idx >= 0 and _is_system_message(messages[idx]):
        trailing_system.append(messages[idx])
        idx -= 1
    trailing_system.reverse()
    if idx < 1:
        return None
    last = messages[idx]
    if not isinstance(last, dict) or last.get("role") != "user" or not isinstance(last.get("content"), list):
        return None
    prior_idx = idx - 1
    while prior_idx >= 0 and _is_system_message(messages[prior_idx]):
        prior_idx -= 1
    if prior_idx < 0:
        return None
    return messages[prior_idx], last, trailing_system


def _next_non_system(messages: Sequence[Any], start: int) -> tuple[int | None, list[Any]]:
    """Advance past role=system/developer messages from ``start`` and return (next_idx, skipped)."""
    skipped: list[Any] = []
    idx = start
    n = len(messages)
    while idx < n and _is_system_message(messages[idx]):
        skipped.append(messages[idx])
        idx += 1
    return (idx if idx < n else None), skipped


def _strip_folded_truncation_from_system(msg: dict[str, Any], folded_paths: frozenset[str]) -> dict[str, Any] | None:
    """Strip Read truncation banners belonging solely to folded synthetic Step-1 probes."""
    if not folded_paths:
        return msg

    def _clean_text(text: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            return "" if _is_path_externally_truncated(match.group(1), folded_paths, False) else match.group(0)

        cleaned = _SYSTEM_TRUNCATION_BANNER_RE.sub(_repl, text)
        if cleaned == text:
            return text
        return re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    content = msg.get("content")
    if isinstance(content, str):
        cleaned = _clean_text(content)
        return {**msg, "content": cleaned} if cleaned else None
    if isinstance(content, list):
        new_blocks: list[Any] = []
        changed = False
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                cleaned = _clean_text(block["text"])
                if cleaned != block["text"]:
                    changed = True
                if cleaned:
                    new_blocks.append({**block, "text": cleaned} if cleaned != block["text"] else block)
            else:
                new_blocks.append(block)
        if not changed:
            return msg
        return {**msg, "content": new_blocks} if new_blocks else None
    return msg


def _synth_id(orig_id: str, suffix: str) -> str:
    """Create a deterministic, Anthropic-valid (<=64 chars) synthetic tool_use ID."""
    candidate = f"{orig_id}__{suffix}"
    if len(candidate) <= 64 and re.fullmatch(r"[a-zA-Z0-9_-]+", candidate):
        return candidate
    digest = hashlib.sha256(orig_id.encode("utf-8")).hexdigest()[:16]
    return f"toolu_ht_{digest}_{suffix}"


def step1_id(orig_id: str) -> str:
    return _synth_id(orig_id, "s1")


def step2_id(orig_id: str) -> str:
    return _synth_id(orig_id, "s2")


def recovery_read_id(orig_id: str) -> str:
    return _synth_id(orig_id, "r1")


def recovery_retry_id(orig_id: str) -> str:
    return _synth_id(orig_id, "r2")


# ── Claude Code Read Output Parser ──────────────────────────────────────────


@dataclass(frozen=True)
class ParsedReadOutput:
    lines: dict[int, str]
    line_numbers: tuple[int, ...]
    raw_text: str
    truncated: bool = False
    empty_file: bool = False
    used_numbered_format: bool = False
    unparsed_text: str = ""
    no_text: bool = False
    clean_window: bool = False
    complete_file: bool = False


def parse_claude_read_output(content: Any, *, external_truncated: bool = False) -> ParsedReadOutput:
    """Parse line numbering without stripping or splitting bytes inside numbered lines."""
    text = _extract_tool_result_text(content)
    mixed_content = isinstance(content, list) and any(
        not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), str)
        for item in content
    )
    reminders: list[str] = []

    def strip_reminder(match: re.Match[str]) -> str:
        reminders.append(match[0])
        return ""

    cleaned = _READ_REMINDER_RE.sub(strip_reminder, text).removesuffix("\n")
    lines: dict[int, str] = {}
    ordered: list[int] = []
    ordered_text: list[str] = []
    non_matching: list[str] = []
    for raw_line in cleaned.split("\n") if cleaned else ():
        match = _READ_LINE_RE.fullmatch(raw_line)
        if match is None:
            non_matching.append(raw_line)
            continue
        num = int(match[1])
        lines[num] = match[2]
        ordered.append(num)
        ordered_text.append(match[2])

    metadata = "\n".join([*reminders, *non_matching]).casefold()
    truncated = external_truncated or any(hint in metadata for hint in (*_TRUNCATION_HINTS, "truncated", "more lines"))
    if ordered:
        clean_window = (
            not non_matching and not mixed_content and not truncated and ordered[0] >= 1
            and all(num == ordered[0] + i for i, num in enumerate(ordered))
        )
        return ParsedReadOutput(
            lines=lines,
            line_numbers=tuple(ordered),
            raw_text="\n".join(ordered_text),
            truncated=truncated,
            used_numbered_format=True,
            unparsed_text="\n".join(non_matching),
            clean_window=clean_window,
            complete_file=clean_window and ordered[0] == 1 and len(ordered) < _DEFAULT_READ_LIMIT,
        )

    notices = [re.sub(r"</?system-reminder>", "", r, flags=re.IGNORECASE) for r in reminders]
    empty_file = (
        not mixed_content and not truncated
        and (bool(_EMPTY_READ_RE.fullmatch(cleaned)) or (
            not cleaned.strip() and any(_EMPTY_READ_RE.fullmatch(notice) for notice in notices)
        ))
    )
    return ParsedReadOutput(
        {}, (), "", truncated=truncated, empty_file=empty_file,
        unparsed_text=cleaned, no_text=not cleaned.strip() and not empty_file,
    )


def _is_enoent_error(result_block: dict[str, Any]) -> bool:
    if not result_block.get("is_error"):
        return False
    text = _extract_tool_result_text(result_block.get("content"))
    return _ENOENT_RE.match(text) is not None


def _error_result(tool_use_id: str, message: str) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "is_error": True, "content": message}


# ── Shared Line-Window Disambiguation & Dynamic Downgrade ───────────────────


def _locate_chunk_in_window(
    parsed: ParsedReadOutput,
    target_content: str,
    start_line: int | None,
    end_line: int | None,
    *,
    allow_multiple: bool = False,
    full_file: bool = False,
) -> list[tuple[int, int]] | str:
    """Return exact non-overlapping spans in raw_text, or a diagnostic."""
    if not target_content:
        return "TargetContent must be nonempty for line-scoped replacement."
    if not parsed.line_numbers:
        return "Read returned no lines to match against."
    if not parsed.clean_window:
        return "Read did not return a clean, contiguous numbered window."

    window_text = parsed.raw_text
    first, last = parsed.line_numbers[0], parsed.line_numbers[-1]
    offset = 0
    scoped = _valid_edit_bounds(start_line, end_line)
    if scoped:
        if not first <= start_line <= end_line <= last:
            return f"Read window ({first}..{last}) does not cover requested lines {start_line}..{end_line}."
        offset = sum(len(parsed.lines[n]) + 1 for n in range(first, start_line))
        length = sum(len(parsed.lines[n]) + 1 for n in range(start_line, end_line + 1)) - 1
        window_text = window_text[offset:offset + length]
    elif not full_file or not parsed.complete_file:
        return "An unbounded replacement requires a complete full-file Read."
    if not scoped and target_content.endswith("\n") and (window_text + "\n").endswith(target_content):
        return "The final newline may change the whole-file match; Read does not report it."
    scope = f"lines {start_line}..{end_line}" if scoped else "the whole file"
    pos = window_text.find(target_content)
    if pos == -1:
        return f"TargetContent was not found in {scope}."
    size = len(target_content)
    if not allow_multiple and window_text.find(target_content, pos + 1) != -1:
        return f"TargetContent is ambiguous within {scope}; include more surrounding text."

    spans = [(offset + pos, offset + pos + size)]
    if allow_multiple:
        while (pos := window_text.find(target_content, pos + size)) != -1:
            spans.append((offset + pos, offset + pos + size))
    return spans


def _compile_single_line_edit(
    target_file: str,
    parsed: ParsedReadOutput,
    target_content: str,
    replacement_content: str,
    start_line: int | None,
    end_line: int | None,
    *,
    allow_multiple: bool = False,
) -> tuple[DirectCall | None, str | None]:
    if not _valid_edit_bounds(start_line, end_line):
        return None, "Invalid line bounds for line-scoped replacement."
    spans = _locate_chunk_in_window(parsed, target_content, start_line, end_line, allow_multiple=allow_multiple)
    if isinstance(spans, str):
        return None, spans
    return _compile_window_edit(target_file, parsed, [(s, e, replacement_content) for s, e in spans])


def _compile_multi_line_edit(
    target_file: str,
    parsed: ParsedReadOutput,
    chunks: list[dict[str, Any]],
    *,
    full_file: bool,
) -> tuple[DirectCall | None, str | None]:
    spans: list[tuple[int, int, str]] = []
    for idx, chunk in enumerate(chunks):
        start, end = chunk.get("StartLine"), chunk.get("EndLine")
        if _has_edit_bounds(chunk) and not _valid_edit_bounds(start, end):
            return None, f"Chunk {idx + 1}: Invalid line bounds for line-scoped replacement."
        located = _locate_chunk_in_window(
            parsed, chunk["TargetContent"], start, end,
            allow_multiple=chunk.get("AllowMultiple") is True, full_file=full_file,
        )
        if isinstance(located, str):
            return None, f"Chunk {idx + 1}: {located}"
        spans.extend((s, e, chunk["ReplacementContent"]) for s, e in located)
    return _compile_window_edit(target_file, parsed, spans)


def _compile_window_edit(
    target_file: str,
    parsed: ParsedReadOutput,
    spans: list[tuple[int, int, str]],
) -> tuple[DirectCall | None, str | None]:
    spans.sort(key=lambda s: s[0])
    old_window = parsed.raw_text
    pieces: list[str] = []
    cursor = 0
    for s_start, s_end, repl in spans:
        if s_start < cursor:
            return None, "ReplacementChunks overlap within the read window."
        pieces.append(old_window[cursor:s_start])
        pieces.append(repl)
        cursor = s_end
    pieces.append(old_window[cursor:])
    new_window = "".join(pieces)
    if old_window == new_window:
        return None, "Replacement produced no change to file content."
    return DirectCall(
        "Edit", {"file_path": target_file, "old_string": old_window,
                 "new_string": new_window, "replace_all": False},
    ), None


def _compile_append(
    target_file: str, code_content: str, parsed: ParsedReadOutput,
) -> tuple[DirectCall | None, str | None]:
    if parsed.empty_file:
        return DirectCall("Write", {"file_path": target_file, "content": code_content}), None
    if parsed.truncated:
        return None, "file content was truncated by Read."
    if parsed.no_text:
        return None, "Read returned no readable text."
    if not parsed.complete_file or not parsed.raw_text:
        return None, "Read did not return a complete numbered file."

    # Numbered Read output does not prove the last LF exists. Require it in the
    # full-file anchor so a missing LF fails Edit rather than changing the payload.
    # A suffix alone could match an earlier line if the final LF is absent.
    old_string = parsed.raw_text + "\n"
    return DirectCall("Edit", {
        "file_path": target_file, "old_string": old_string, "new_string": old_string + code_content,
    }), None


def try_downgrade_plan_from_reads(
    plan: ContinuationPlan,
    recent_reads: RecentReadIndex | None,
) -> DirectCall | None:
    """Dynamically downgrade a Tier-3 ContinuationPlan to a single-step Tier-1 call
    whenever ``recent_reads`` ALREADY holds the required un-invalidated file content!
    """
    if recent_reads is None:
        return None
    orig_in = plan.orig_input

    if plan.kind == "write_append":
        target_file = orig_in["TargetFile"]
        cached = recent_reads.get_full_file(target_file)
        if cached is None:
            return None
        code_content = orig_in["CodeContent"]
        if not code_content or cached.parsed.empty_file:
            # Empty appends short-circuit; cached emptiness cannot safely authorize a Write.
            return None
        call, _ = _compile_append(target_file, code_content, cached.parsed)
        return call

    if plan.kind == "edit_line_scoped":
        target_file = orig_in["TargetFile"]
        start = plan.meta.get("start_line")
        end = plan.meta.get("end_line")
        if type(start) is not int or type(end) is not int:
            return None
        cached = recent_reads.get_covering_range(target_file, start, end)
        if cached is None or not cached.parsed.used_numbered_format:
            return None
        call, _ = _compile_single_line_edit(
            target_file,
            cached.parsed,
            orig_in["TargetContent"],
            orig_in["ReplacementContent"],
            start,
            end,
            allow_multiple=plan.meta.get("allow_multiple") is True,
        )
        return call

    if plan.kind == "multi_edit_line_scoped":
        target_file = orig_in["TargetFile"]
        min_start = plan.meta.get("min_start")
        max_end = plan.meta.get("max_end")
        if type(min_start) is not int or type(max_end) is not int:
            return None
        if plan.meta.get("requires_full_file"):
            cached = recent_reads.get_full_file(target_file)
        else:
            cached = recent_reads.get_covering_range(target_file, min_start, max_end)
        if cached is None or not cached.parsed.used_numbered_format:
            return None
        call, _ = _compile_multi_line_edit(
            target_file, cached.parsed, orig_in.get("ReplacementChunks") or [], full_file=cached.is_full_file,
        )
        return call

    return None


def synthesize_step2(
    orig_id: str,
    plan: ContinuationPlan,
    step1_result: dict[str, Any],
    *,
    drift_guard: DriftGuard | None = None,
    external_truncated: bool = False,
) -> tuple[DirectCall | None, dict[str, Any] | None]:
    """Given Step 1's frontend tool_result, produce either:
    - (DirectCall, None)  -> execute Step 2 on the frontend
    - (None, tool_result) -> short-circuit directly back to backend with folded result
    """
    kind = plan.kind
    orig_in = plan.orig_input
    is_err = bool(step1_result.get("is_error"))

    if kind in ("edit_full_file", "cli_create", "cli_append"):
        from .cli_codec import synthesize_cli_step2
        return synthesize_cli_step2(orig_id, plan, step1_result, external_truncated=external_truncated)

    if kind == "write_append":
        target_file = orig_in["TargetFile"]
        code_content = orig_in["CodeContent"]
        if not code_content:
            return None, {"type": "tool_result", "tool_use_id": orig_id, "content": "No content to append."}
        if is_err:
            if _is_enoent_error(step1_result):
                return DirectCall("Write", {"file_path": target_file, "content": code_content}), None
            return None, {**deepcopy(step1_result), "tool_use_id": orig_id}
        parsed = parse_claude_read_output(step1_result.get("content"), external_truncated=external_truncated)
        call, err = _compile_append(target_file, code_content, parsed)
        return (call, None) if call is not None else (None, _error_result(orig_id, f"Cannot safely append: {err}"))

    if kind == "write_no_overwrite":
        target_file = orig_in["TargetFile"]
        code_content = orig_in["CodeContent"]
        if not is_err:
            return None, _error_result(
                orig_id,
                f"Refusing to write {target_file}: file already exists and Overwrite is false.",
            )
        if _is_enoent_error(step1_result):
            return DirectCall("Write", {"file_path": target_file, "content": code_content}), None
        return None, {**deepcopy(step1_result), "tool_use_id": orig_id}

    if kind in ("edit_line_scoped", "multi_edit_line_scoped"):
        target_file = orig_in["TargetFile"]
        if is_err:
            return None, {**deepcopy(step1_result), "tool_use_id": orig_id}
        parsed = parse_claude_read_output(step1_result.get("content"), external_truncated=external_truncated)
        if parsed.truncated:
            return None, _error_result(
                orig_id,
                f"Cannot apply line-scoped edit to {target_file}: Read window was truncated.",
            )
        if parsed.no_text:
            return None, _error_result(orig_id, "Read returned no readable text for line-scoped edit.")
        # Runtime drift check: line-scoped edits REQUIRE Claude Code's numbered Read output!
        if not parsed.used_numbered_format and not parsed.empty_file:
            if drift_guard is not None:
                drift_guard.trip_runtime_halt(
                    "read_output_format_changed",
                    "parser:claude_read",
                    "Non-empty Read output no longer matches expected '<line>→<text>' format; "
                    "halting to avoid mis-indexed edits.",
                )
            return None, _error_result(
                orig_id,
                "Unrecognized Read line-number format; halted safely without editing.",
            )
        if kind == "edit_line_scoped":
            call, err = _compile_single_line_edit(
                target_file,
                parsed,
                orig_in["TargetContent"],
                orig_in["ReplacementContent"],
                plan.meta.get("start_line"),
                plan.meta.get("end_line"),
                allow_multiple=plan.meta.get("allow_multiple") is True,
            )
        else:
            call, err = _compile_multi_line_edit(
                target_file, parsed, orig_in.get("ReplacementChunks") or [],
                full_file=plan.meta.get("requires_full_file") is True,
            )
        if call is not None:
            return call, None
        return None, _error_result(orig_id, err or "Line-scoped edit failed.")

    return None, _error_result(orig_id, f"Unsupported continuation kind: {kind}")


# ── State Records & Synthetic Response Builders ─────────────────────────────


@dataclass
class PendingContinuation:
    """In-flight planned 2-step turn awaiting Step 1 or Step 2 results from frontend."""

    turn_key: str
    model: str
    plans: dict[str, ContinuationPlan]
    step1_to_orig: dict[str, str]
    step1_calls: dict[str, DirectCall]
    step2_to_orig: dict[str, str] = field(default_factory=dict)
    step2_message: dict[str, Any] | None = None
    read_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    read_truncated: dict[str, bool] = field(default_factory=dict)
    resolved_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class OptimisticCallRecord:
    """Lightweight record of an optimistic Tier-1 Edit eligible for on-demand recovery."""

    call_id: str
    model: str
    orig_name: str
    orig_input: dict[str, Any]
    emitted_call: DirectCall
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class PendingRecovery:
    """In-flight Tier-1 -> Tier-3 recovery micro-loop (failed Edit -> Read -> retry Edit)."""

    turn_key: str
    model: str
    # orig_id -> (OptimisticCallRecord, recovery_kind: "unread_file" | "ambiguous_match")
    records: dict[str, tuple[OptimisticCallRecord, str]]
    # read_id -> orig_id
    read_to_orig: dict[str, str]
    read_message: dict[str, Any]
    # retry_id -> orig_id
    retry_to_orig: dict[str, str] = field(default_factory=dict)
    retry_message: dict[str, Any] | None = None
    read_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    read_truncated: dict[str, bool] = field(default_factory=dict)
    resolved_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class FoldedTurnRecord:
    """Compact idempotent fold rule for both planned 2-step (4->2) and recovery (6->2) turns."""

    mode: str  # "planned" | "recovery"
    # Anchor IDs in Turn k assistant -> original backend tool_use block
    anchor_to_backend_call: dict[str, dict[str, Any]]
    # Intermediate Read IDs (recovery mode only): read_id -> orig_id
    read_to_orig: dict[str, str] = field(default_factory=dict)
    # Final Step 2 / Retry IDs: final_id -> orig_id (empty if all short-circuited)
    final_to_orig: dict[str, str] = field(default_factory=dict)
    # Short-circuited results keyed by orig_id
    short_circuit_results: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "m": self.mode,
            "a": self.anchor_to_backend_call,
            "r": self.read_to_orig,
            "f": self.final_to_orig,
            "sc": self.short_circuit_results,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> FoldedTurnRecord | None:
        if not isinstance(data, dict):
            return None
        # Backward-compatible with v1 {"s1", "s2", "sc"} format!
        if "s1" in data and "s2" in data:
            return cls(
                mode="planned",
                anchor_to_backend_call=data["s1"],
                final_to_orig=data["s2"],
                short_circuit_results=data.get("sc", {}),
            )
        mode = data.get("m")
        a, f = data.get("a"), data.get("f")
        r, sc = data.get("r", {}), data.get("sc", {})
        if mode not in ("planned", "recovery") or not isinstance(a, dict) or not isinstance(f, dict):
            return None
        return cls(mode=mode, anchor_to_backend_call=a, read_to_orig=r, final_to_orig=f, short_circuit_results=sc)


def build_synthetic_step2_message(
    model: str,
    step2_calls: list[tuple[str, DirectCall]],
    *,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Construct a spec-compliant Anthropic Messages JSON object for a local Step 2 / Recovery turn."""
    mid = message_id or f"msg_ht_s2_{hashlib.sha256(step2_calls[0][0].encode('utf-8')).hexdigest()[:16]}"
    content = [
        {"type": "tool_use", "id": cid, "name": call.name, "input": deepcopy(call.input)}
        for cid, call in step2_calls
    ]
    return {
        "id": mid,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def message_to_sse_events(
    message: dict[str, Any],
    *,
    json_chunk_size: int = 32_768,
) -> list[tuple[str, dict[str, Any]]]:
    """Convert a synthetic Anthropic message into valid chunked Anthropic SSE events."""
    start_msg = {**message, "content": []}
    start_msg["stop_reason"] = None
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": start_msg}),
    ]
    for idx, block in enumerate(message.get("content") or ()):
        if block.get("type") == "tool_use":
            events.append((
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": block["id"],
                        "name": block["name"],
                        "input": {},
                    },
                },
            ))
            encoded = json.dumps(block.get("input", {}), ensure_ascii=False, separators=(",", ":"))
            for off in range(0, len(encoded), json_chunk_size):
                events.append((
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": encoded[off:off + json_chunk_size],
                        },
                    },
                ))
            events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
        else:
            events.append((
                "content_block_start",
                {"type": "content_block_start", "index": idx, "content_block": deepcopy(block)},
            ))
            events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))

    events.append((
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": message.get("stop_reason", "tool_use"),
                "stop_sequence": message.get("stop_sequence"),
            },
            "usage": {"output_tokens": 0},
        },
    ))
    events.append(("message_stop", {"type": "message_stop"}))
    return events


def format_sse_bytes(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    chunks: list[str] = []
    for name, obj in events:
        chunks.append(f"event: {name}\ndata: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n")
    return "".join(chunks).encode("utf-8")


# ── Continuation Engine ─────────────────────────────────────────────────────


@dataclass
class InterceptDecision:
    """Returned when a micro-loop turn is handled locally without calling upstream."""

    synthetic_message: dict[str, Any]
    sse_events: list[tuple[str, dict[str, Any]]]

    def sse_bytes(self) -> bytes:
        return format_sse_bytes(self.sse_events)


def _recovery_bounds(args: dict[str, Any]) -> tuple[int, int] | None:
    start, end = args.get("StartLine"), args.get("EndLine")
    if _valid_edit_bounds(start, end):
        return start, end
    chunks = args.get("ReplacementChunks")
    if not isinstance(chunks, list):
        return None
    bounds = [(c.get("StartLine"), c.get("EndLine")) for c in chunks if isinstance(c, dict)]
    valid = [(s, e) for s, e in bounds if _valid_edit_bounds(s, e)]
    return (min(s for s, _ in valid), max(e for _, e in valid)) if valid else None


def _recovery_read_call(record: OptimisticCallRecord) -> DirectCall:
    args = {"file_path": record.emitted_call.input["file_path"]}
    bounds = _recovery_bounds(record.orig_input)
    chunks = record.orig_input.get("ReplacementChunks")
    if bounds is not None and not (
        isinstance(chunks, list) and any(isinstance(c, dict) and not _has_edit_bounds(c) for c in chunks)
    ):
        start, end = bounds
        off = max(1, start - 2)
        args.update(offset=off, limit=end - off + 3)
    return DirectCall("Read", args)


def _replay_message(message: dict[str, Any]) -> InterceptDecision:
    copy = deepcopy(message)
    return InterceptDecision(synthetic_message=copy, sse_events=message_to_sse_events(copy))


def _same_json_value(actual: Any, expected: Any) -> bool:
    # Python considers True == 1; the emitted JSON call does not.
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(_same_json_value(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(_same_json_value(a, e) for a, e in zip(actual, expected))
    return actual == expected


def _same_read_results(actual: dict[str, dict[str, Any]], expected: dict[str, dict[str, Any]]) -> bool:
    # Other result blocks are siblings, not inputs to the synthesized mutation.
    return all(_same_json_value(actual.get(cid), block) for cid, block in expected.items())


def _matches_emitted_calls(assistant: Any, calls: dict[str, DirectCall]) -> bool:
    if not isinstance(assistant, dict) or assistant.get("role") != "assistant":
        return False
    content = assistant.get("content")
    if not isinstance(content, list):
        return False
    seen: set[str] = set()
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        cid = block.get("id")
        if not isinstance(cid, str) or cid not in calls:
            continue
        call = calls[cid]
        if cid in seen or block.get("name") != call.name or not _same_json_value(block.get("input"), call.input):
            return False
        seen.add(cid)
    return seen == calls.keys()


def _matches_synthetic_message(assistant: Any, message: dict[str, Any]) -> bool:
    return _matches_emitted_calls(assistant, {
        block["id"]: DirectCall(block["name"], block["input"]) for block in message["content"]
    })


class ContinuationEngine:
    """Thread-safe manager for planned 2-step loops, optimistic recoveries, and LRU fold store."""

    def __init__(
        self,
        *,
        max_pending: int = 128,
        max_folded: int = 512,
        pending_ttl_s: float = 1800.0,
        state_path: str | Path | None = None,
        writer_factory: Callable[[Path, Callable[[], Any]], StateWriter] | None = None,
    ) -> None:
        self._lock = RLock()
        self._max_pending = max(1, max_pending)
        self._max_folded = max(1, max_folded)
        self._pending_ttl_s = pending_ttl_s
        self._state_path = Path(state_path) if state_path else None

        # Planned 2-step pending turns
        self._pending: OrderedDict[str, PendingContinuation] = OrderedDict()
        self._id_to_pending: dict[str, str] = {}

        # Optimistic Tier-1 Edit candidates eligible for on-demand Tier-3 upgrade
        self._optimistic: OrderedDict[str, OptimisticCallRecord] = OrderedDict()

        # In-flight Tier-1 -> Tier-3 recovery loops
        self._recoveries: OrderedDict[str, PendingRecovery] = OrderedDict()
        self._id_to_recovery: dict[str, str] = {}

        # Bounded LRU completed fold table (planned + recovery)
        self._folded: OrderedDict[str, FoldedTurnRecord] = OrderedDict()
        # Bounded LRU fanout metadata
        self._fanout_meta: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._call_origins: OrderedDict[str, dict[str, Any]] = OrderedDict()

        if self._state_path is not None:
            self._load_state()
        self._writer = (writer_factory(self._state_path, self.state_snapshot)
                        if self._state_path is not None and writer_factory is not None else None)

    def state_snapshot(self) -> dict[str, Any]:
        """Versioned persistence snapshot of completed folds, fanout metadata, and call origins."""
        with self._lock:
            return {
                "v": 2,
                "folded": {k: v.to_json() for k, v in self._folded.items()},
                "fanout": deepcopy(dict(self._fanout_meta)),
                "origins": deepcopy(dict(self._call_origins)),
            }

    def start(self) -> bool:
        """Start background persistence (no-op without a writer factory)."""
        return self._writer.start() if self._writer is not None else False

    def stop(self, timeout: float = 3.0) -> bool:
        """Flush and stop background persistence."""
        return self._writer.stop(timeout) if self._writer is not None else True

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        for key in [k for k, v in self._pending.items() if (now - v.created_at) > self._pending_ttl_s]:
            self._drop_pending_locked(key)
        for key in [k for k, v in self._recoveries.items() if (now - v.created_at) > self._pending_ttl_s]:
            self._drop_recovery_locked(key)
        for cid in [k for k, v in self._optimistic.items() if (now - v.created_at) > self._pending_ttl_s]:
            self._optimistic.pop(cid, None)

    def _drop_pending_locked(self, key: str) -> PendingContinuation | None:
        item = self._pending.pop(key, None)
        if item is None:
            return None
        for sid in item.step1_to_orig:
            self._id_to_pending.pop(sid, None)
        for sid in item.step2_to_orig:
            self._id_to_pending.pop(sid, None)
        return item

    def _drop_recovery_locked(self, key: str) -> PendingRecovery | None:
        item = self._recoveries.pop(key, None)
        if item is None:
            return None
        for sid in (*item.records, *item.read_to_orig):
            self._id_to_recovery.pop(sid, None)
        for sid in item.retry_to_orig:
            self._id_to_recovery.pop(sid, None)
        return item

    def _save_state_locked(self) -> None:
        if self._state_path is None:
            return
        if self._writer is not None:
            self._writer.changed()
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(self.state_snapshot(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            write_file_locked(self._state_path, data, mode="atomic", file_mode=0o600)
        except OSError as exc:
            # Fold persistence degrades gracefully: in-memory folds stay authoritative.
            _LOGGER.warning("Continuation fold state write failed: %s", type(exc).__name__)

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            doc = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(doc, dict) or doc.get("v") not in (1, 2):
            return
        for k, raw in (doc.get("folded") or {}).items():
            rec = FoldedTurnRecord.from_json(raw)
            if rec is not None:
                self._folded[k] = rec
        for k, raw in (doc.get("fanout") or {}).items():
            if isinstance(raw, dict):
                self._fanout_meta[k] = raw
        origins = doc.get("origins")
        if isinstance(origins, dict):
            for k, raw in origins.items():
                if isinstance(raw, dict) and isinstance(raw.get("orig_name"), str) and isinstance(raw.get("orig_input"), dict):
                    self._call_origins[k] = raw
                    if len(self._call_origins) > self._max_folded:
                        self._call_origins.popitem(last=False)

    def record_fanout_meta(self, parent_id: str, orig_name: str, orig_input: dict[str, Any]) -> None:
        with self._lock:
            self._fanout_meta[parent_id] = {"orig_name": orig_name, "orig_input": deepcopy(orig_input)}
            self._fanout_meta.move_to_end(parent_id)
            while len(self._fanout_meta) > self._max_folded:
                self._fanout_meta.popitem(last=False)
            self._save_state_locked()

    def get_fanout_meta(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return deepcopy(dict(self._fanout_meta))

    def record_call_origin(self, call_id: str, orig_name: str, orig_input: dict[str, Any]) -> None:
        with self._lock:
            self._call_origins[call_id] = {"orig_name": orig_name, "orig_input": deepcopy(orig_input)}
            self._call_origins.move_to_end(call_id)
            while len(self._call_origins) > self._max_folded:
                self._call_origins.popitem(last=False)
            self._save_state_locked()

    def get_call_origins(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return deepcopy(dict(self._call_origins))

    def register_optimistic_calls(self, records: list[OptimisticCallRecord]) -> None:
        """Record optimistic Tier-1 Edit calls that may upgrade locally if frontend rejects them."""
        if not records:
            return
        with self._lock:
            self._evict_expired_locked()
            for rec in records:
                self._optimistic[rec.call_id] = deepcopy(rec)
                self._optimistic.move_to_end(rec.call_id)
            while len(self._optimistic) > self._max_pending:
                self._optimistic.popitem(last=False)

    def register_turn_plans(
        self,
        *,
        model: str,
        plans: dict[str, ContinuationPlan],
    ) -> dict[str, str]:
        """Register planned 2-step continuations emitted during Turn k; returns {orig_id: step1_id}."""
        if not plans:
            return {}
        orig_to_s1 = {oid: step1_id(oid) for oid in plans}
        s1_to_orig = {s1: oid for oid, s1 in orig_to_s1.items()}
        turn_key = "|".join(sorted(s1_to_orig))
        pending = PendingContinuation(
            turn_key=turn_key,
            model=model,
            plans=deepcopy(plans),
            step1_to_orig=s1_to_orig,
            step1_calls={sid: deepcopy(plans[oid].step1) for sid, oid in s1_to_orig.items()},
        )
        with self._lock:
            self._evict_expired_locked()
            self._drop_pending_locked(turn_key)
            self._pending[turn_key] = pending
            for s1 in s1_to_orig:
                self._id_to_pending[s1] = turn_key
            while len(self._pending) > self._max_pending:
                self._drop_pending_locked(next(iter(self._pending)))
        return orig_to_s1

    def _store_fold_locked(self, key: str, rec: FoldedTurnRecord) -> None:
        self._folded[key] = rec
        self._folded.move_to_end(key)
        while len(self._folded) > self._max_folded:
            self._folded.popitem(last=False)
        self._save_state_locked()

    def _record_planned_fold_locked(self, pending: PendingContinuation) -> None:
        anchor_map = {
            s1: {
                "type": "tool_use",
                "id": oid,
                "name": pending.plans[oid].orig_name,
                "input": deepcopy(pending.plans[oid].orig_input),
            }
            for s1, oid in pending.step1_to_orig.items()
        }
        rec = FoldedTurnRecord(
            mode="planned",
            anchor_to_backend_call=anchor_map,
            final_to_orig=dict(pending.step2_to_orig),
            short_circuit_results=deepcopy(pending.resolved_results),
        )
        self._store_fold_locked(pending.turn_key, rec)

    def _record_recovery_fold_locked(self, recovery: PendingRecovery) -> None:
        anchor_map = {
            oid: {
                "type": "tool_use",
                "id": oid,
                "name": opt_rec.orig_name,
                "input": deepcopy(opt_rec.orig_input),
            }
            for oid, (opt_rec, _) in recovery.records.items()
        }
        rec = FoldedTurnRecord(
            mode="recovery",
            anchor_to_backend_call=anchor_map,
            read_to_orig=dict(recovery.read_to_orig),
            final_to_orig=dict(recovery.retry_to_orig),
            short_circuit_results=deepcopy(recovery.resolved_results),
        )
        self._store_fold_locked(recovery.turn_key, rec)

    def check_intercept(
        self,
        request: dict[str, Any],
        *,
        drift_guard: DriftGuard | None = None,
    ) -> InterceptDecision | None:
        """Inspect incoming frontend request for planned continuations OR optimistic Edit recovery."""
        from .dynamic_tier import classify_recoverable_edit_error

        messages = request.get("messages")
        if not isinstance(messages, list) or len(messages) < 2:
            return None
        located = _locate_trailing_turn(messages)
        if located is None:
            return None
        prior, last, trailing_system = located
        trunc_paths, trunc_wildcard = _extract_truncated_read_paths(trailing_system)

        results_by_id: dict[str, dict[str, Any]] = {}
        has_user_interrupt_text = False
        for block in last["content"]:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_result" and isinstance(block.get("tool_use_id"), str):
                if block["tool_use_id"] in results_by_id:
                    return None
                results_by_id[block["tool_use_id"]] = block
            elif btype == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                stripped = _SYSTEM_REMINDER_RE.sub("", block["text"]).strip()
                if stripped:
                    has_user_interrupt_text = True

        if not results_by_id:
            return None

        with self._lock:
            self._evict_expired_locked()

            # ── 1. Check active planned 2-step continuations ──
            matched_pending = next((self._id_to_pending[t] for t in results_by_id if t in self._id_to_pending), None)
            if matched_pending is not None:
                return self._handle_planned_locked(
                    matched_pending, request, prior, results_by_id,
                    has_user_interrupt_text, drift_guard, trunc_paths, trunc_wildcard,
                )

            # ── 2. Check active Tier-1 -> Tier-3 recovery micro-loops ──
            matched_rec = next((self._id_to_recovery[t] for t in results_by_id if t in self._id_to_recovery), None)
            if matched_rec is not None:
                return self._handle_recovery_locked(
                    matched_rec, request, prior, results_by_id,
                    has_user_interrupt_text, drift_guard, trunc_paths, trunc_wildcard,
                )

            # ── 3. Check optimistic Tier-1 Edit results for recoverable upgrade! ──
            if has_user_interrupt_text:
                for tid in results_by_id:
                    self._optimistic.pop(tid, None)
                return None

            req_tools = request.get("tools")
            client_has_read = (
                not isinstance(req_tools, list)
                or any(isinstance(t, dict) and t.get("name") == "Read" for t in req_tools)
            )
            if not client_has_read:
                for tid in results_by_id:
                    self._optimistic.pop(tid, None)
                return None

            recoverable: dict[str, tuple[OptimisticCallRecord, str]] = {}
            for tid, res_block in results_by_id.items():
                opt_rec = self._optimistic.get(tid)
                if opt_rec is None or not _matches_emitted_calls(prior, {tid: opt_rec.emitted_call}):
                    continue
                self._optimistic.pop(tid)
                err_kind = classify_recoverable_edit_error(res_block)
                if err_kind == "unread_file":
                    recoverable[tid] = (opt_rec, "unread_file")
                elif err_kind == "ambiguous_match":
                    # Only auto-upgrade ambiguous match when we have line bounds to disambiguate!
                    if _recovery_bounds(opt_rec.orig_input) is not None:
                        recoverable[tid] = (opt_rec, "ambiguous_match")

            if not recoverable:
                return None

            read_calls: list[tuple[str, DirectCall]] = []
            read_to_orig: dict[str, str] = {}
            for oid, (opt_rec, _) in recoverable.items():
                r1_id = recovery_read_id(oid)
                read_calls.append((r1_id, _recovery_read_call(opt_rec)))
                read_to_orig[r1_id] = oid

            turn_key = "rec|" + "|".join(sorted(recoverable))
            model = str(request.get("model") or next(iter(recoverable.values()))[0].model)
            rec_state = PendingRecovery(
                turn_key=turn_key,
                model=model,
                records=recoverable,
                read_to_orig=read_to_orig,
                read_message=build_synthetic_step2_message(model, read_calls),
            )
            self._drop_recovery_locked(turn_key)
            self._recoveries[turn_key] = rec_state
            for cid in (*recoverable, *read_to_orig):
                self._id_to_recovery[cid] = turn_key
            while len(self._recoveries) > self._max_pending:
                self._drop_recovery_locked(next(iter(self._recoveries)))

            return _replay_message(rec_state.read_message)

    def _handle_planned_locked(
        self,
        matched_key: str,
        request: dict[str, Any],
        prior: Any,
        results_by_id: dict[str, dict[str, Any]],
        has_user_interrupt_text: bool,
        drift_guard: DriftGuard | None,
        trunc_paths: frozenset[str],
        trunc_wildcard: bool,
    ) -> InterceptDecision | None:
        pending = self._pending[matched_key]
        seen = results_by_id.keys()
        returns_step1 = pending.step1_to_orig.keys() <= seen and _matches_emitted_calls(prior, pending.step1_calls)
        cur_truncated = {
            s1: _is_path_externally_truncated(
                pending.step1_calls[s1].input.get("file_path"), trunc_paths, trunc_wildcard
            )
            for s1 in pending.step1_to_orig
        }
        if pending.step2_message is not None:
            if pending.step2_to_orig.keys() <= seen and _matches_synthetic_message(prior, pending.step2_message):
                self._record_planned_fold_locked(pending)
                self._drop_pending_locked(matched_key)
                return None
            if not returns_step1 or pending.step2_to_orig.keys() & seen or has_user_interrupt_text:
                return None
            if _same_read_results(results_by_id, pending.read_results) and cur_truncated == pending.read_truncated:
                return _replay_message(pending.step2_message)
            # A rerun reused the Read IDs but returned new evidence. Revalidate
            # all plans, including any siblings that previously short-circuited.
            for sid in pending.step2_to_orig:
                self._id_to_pending.pop(sid, None)
            pending.step2_to_orig.clear()
            pending.resolved_results.clear()
            pending.step2_message = None

        if not returns_step1:
            return None

        if has_user_interrupt_text:
            for oid in pending.step1_to_orig.values():
                pending.resolved_results[oid] = _error_result(
                    oid, "Operation interrupted by user before completion."
                )
            pending.step2_to_orig.clear()
            self._record_planned_fold_locked(pending)
            self._drop_pending_locked(matched_key)
            return None

        step2_calls: list[tuple[str, DirectCall]] = []
        for s1, oid in pending.step1_to_orig.items():
            plan = pending.plans[oid]
            s2_call, short_err = synthesize_step2(
                oid, plan, results_by_id[s1], drift_guard=drift_guard, external_truncated=cur_truncated[s1]
            )
            if s2_call is not None:
                s2_id = step2_id(oid)
                pending.step2_to_orig[s2_id] = oid
                self._id_to_pending[s2_id] = matched_key
                step2_calls.append((s2_id, s2_call))
            else:
                pending.resolved_results[oid] = short_err or _error_result(oid, "Step 1 failed.")

        if drift_guard is not None and drift_guard.is_halted:
            self._drop_pending_locked(matched_key)
            return None

        if not step2_calls:
            self._record_planned_fold_locked(pending)
            self._drop_pending_locked(matched_key)
            return None

        req_model = str(request.get("model") or pending.model or "assistant")
        pending.read_results = {sid: deepcopy(results_by_id[sid]) for sid in pending.step1_to_orig}
        pending.read_truncated = cur_truncated
        pending.step2_message = build_synthetic_step2_message(req_model, step2_calls)
        return _replay_message(pending.step2_message)

    def _handle_recovery_locked(
        self,
        matched_key: str,
        request: dict[str, Any],
        prior: Any,
        results_by_id: dict[str, dict[str, Any]],
        has_user_interrupt_text: bool,
        drift_guard: DriftGuard | None,
        trunc_paths: frozenset[str],
        trunc_wildcard: bool,
    ) -> InterceptDecision | None:
        from .dynamic_tier import classify_recoverable_edit_error

        rec = self._recoveries[matched_key]
        seen = results_by_id.keys()
        returns_read = rec.read_to_orig.keys() <= seen and _matches_synthetic_message(prior, rec.read_message)
        cur_truncated = {
            r1_id: _is_path_externally_truncated(
                rec.records[oid][0].emitted_call.input.get("file_path"), trunc_paths, trunc_wildcard
            )
            for r1_id, oid in rec.read_to_orig.items()
        }
        if rec.retry_message is not None:
            if rec.retry_to_orig.keys() <= seen and _matches_synthetic_message(prior, rec.retry_message):
                self._record_recovery_fold_locked(rec)
                self._drop_recovery_locked(matched_key)
                return None
            if returns_read and not (rec.retry_to_orig.keys() & seen) and not has_user_interrupt_text:
                if _same_read_results(results_by_id, rec.read_results) and cur_truncated == rec.read_truncated:
                    return _replay_message(rec.retry_message)
                for sid in rec.retry_to_orig:
                    self._id_to_recovery.pop(sid, None)
                rec.retry_to_orig.clear()
                rec.resolved_results.clear()
                rec.retry_message = None
        if (
            not has_user_interrupt_text
            and not ((rec.read_to_orig.keys() | rec.retry_to_orig.keys()) & seen)
            and rec.records.keys() <= seen
            and _matches_emitted_calls(prior, {oid: record.emitted_call for oid, (record, _) in rec.records.items()})
            and all(classify_recoverable_edit_error(results_by_id[oid]) == kind
                    for oid, (_, kind) in rec.records.items())
        ):
            return _replay_message(rec.read_message)

        if rec.retry_message is not None or not returns_read:
            return None

        if has_user_interrupt_text:
            for oid in rec.read_to_orig.values():
                rec.resolved_results[oid] = _error_result(oid, "Recovery interrupted by user.")
            rec.retry_to_orig.clear()
            self._record_recovery_fold_locked(rec)
            self._drop_recovery_locked(matched_key)
            return None

        retry_calls: list[tuple[str, DirectCall]] = []
        for r1_id, oid in rec.read_to_orig.items():
            opt_rec, err_kind = rec.records[oid]
            read_res = results_by_id[r1_id]
            if read_res.get("is_error"):
                rec.resolved_results[oid] = {**deepcopy(read_res), "tool_use_id": oid}
                continue

            orig = opt_rec.orig_input
            path = opt_rec.emitted_call.input["file_path"]
            bounds = _recovery_bounds(orig)
            is_append = opt_rec.orig_name == "write_to_file" and orig.get("Append") is True
            if err_kind == "unread_file" and bounds is None and not is_append:
                # Unscoped Edit: let Claude Code retry its native uniqueness checks.
                call, err = opt_rec.emitted_call, None
            else:
                parsed = parse_claude_read_output(
                    read_res.get("content"), external_truncated=cur_truncated[r1_id]
                )
                if is_append:
                    # An unread downgraded append may retry only if the fresh Read
                    # still produces the same Edit, never a different Edit or Write.
                    call, err = _compile_append(path, orig["CodeContent"], parsed)
                    if call is not None and call != opt_rec.emitted_call:
                        call, err = None, "File changed since the cached Read; retry the append."
                elif parsed.truncated or parsed.no_text:
                    call, err = None, "Cannot recover edit: Read was truncated or returned no text."
                elif not parsed.used_numbered_format and not parsed.empty_file:
                    if drift_guard is not None:
                        drift_guard.trip_runtime_halt(
                            "read_output_format_changed",
                            "parser:claude_read",
                            "Unrecognized Read output format during scoped-edit recovery.",
                        )
                    call, err = None, "Unrecognized Read format; halted."
                elif opt_rec.orig_name == "multi_replace_file_content":
                    call, err = _compile_multi_line_edit(
                        path, parsed, orig["ReplacementChunks"],
                        full_file="limit" not in _recovery_read_call(opt_rec).input,
                    )
                else:
                    call, err = _compile_single_line_edit(
                        path, parsed, orig["TargetContent"], orig["ReplacementContent"],
                        orig.get("StartLine"), orig.get("EndLine"), allow_multiple=orig.get("AllowMultiple") is True,
                    )
            if call is None:
                rec.resolved_results[oid] = _error_result(oid, err or "Could not disambiguate edit.")
            else:
                r2_id = recovery_retry_id(oid)
                rec.retry_to_orig[r2_id] = oid
                self._id_to_recovery[r2_id] = matched_key
                retry_calls.append((r2_id, call))

        if drift_guard is not None and drift_guard.is_halted:
            self._drop_recovery_locked(matched_key)
            return None

        if not retry_calls:
            self._record_recovery_fold_locked(rec)
            self._drop_recovery_locked(matched_key)
            return None

        req_model = str(request.get("model") or rec.model or "assistant")
        rec.read_results = {sid: deepcopy(results_by_id[sid]) for sid in rec.read_to_orig}
        rec.read_truncated = cur_truncated
        rec.retry_message = build_synthetic_step2_message(req_model, retry_calls)
        return _replay_message(rec.retry_message)

    def fold_history(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Idempotently collapse all completed planned (4->2) & recovery (6->2) detours."""
        with self._lock:
            if not self._folded:
                return deepcopy(messages)
            anchor_index: dict[str, FoldedTurnRecord] = {}
            for rec in self._folded.values():
                for aid in rec.anchor_to_backend_call:
                    anchor_index[aid] = rec

        src = deepcopy(messages)
        out: list[dict[str, Any]] = []
        i = 0
        n = len(src)

        while i < n:
            msg = src[i]
            rec = self._match_anchor_assistant(msg, anchor_index)
            if rec is None:
                out.append(msg)
                i += 1
                continue

            anchor_ids = set(rec.anchor_to_backend_call)
            folded_paths = self._folded_probe_paths(msg, rec)

            if rec.mode == "planned":
                u1, sys_a = _next_non_system(src, i + 1)
                if not rec.final_to_orig:
                    # 2-message short-circuit fold (plus cleaning any trailing synthetic-Read truncation banner)
                    if u1 is not None and self._is_matching_user(src[u1], anchor_ids):
                        out.append(self._rewrite_anchor_assistant(msg, rec))
                        out.append(self._rewrite_user_short_circuit(src[u1], rec))
                        next_idx, sys_tail = _next_non_system(src, u1 + 1)
                        for sys_msg in (*sys_a, *sys_tail):
                            cleaned = _strip_folded_truncation_from_system(sys_msg, folded_paths)
                            if cleaned is not None:
                                out.append(cleaned)
                        i = next_idx if next_idx is not None else n
                        continue
                else:
                    # 4-message standard fold, tolerating interleaved role=system/developer messages
                    a2, sys_b = _next_non_system(src, u1 + 1) if u1 is not None else (None, [])
                    u2, sys_c = _next_non_system(src, a2 + 1) if a2 is not None else (None, [])
                    if (
                        u1 is not None and a2 is not None and u2 is not None
                        and self._is_matching_user(src[u1], anchor_ids)
                        and self._is_matching_assistant_ids(src[a2], set(rec.final_to_orig))
                        and self._is_matching_user(src[u2], set(rec.final_to_orig))
                    ):
                        out.append(self._rewrite_anchor_assistant(msg, rec))
                        out.append(self._merge_folded_users(src[u1], src[u2], rec))
                        for sys_msg in (*sys_a, *sys_b, *sys_c):
                            cleaned = _strip_folded_truncation_from_system(sys_msg, folded_paths)
                            if cleaned is not None:
                                out.append(cleaned)
                        i = u2 + 1
                        continue

            elif rec.mode == "recovery":
                read_ids = set(rec.read_to_orig)
                u1, sys_a = _next_non_system(src, i + 1)
                a2, sys_b = _next_non_system(src, u1 + 1) if u1 is not None else (None, [])
                u2, sys_c = _next_non_system(src, a2 + 1) if a2 is not None else (None, [])
                if not rec.final_to_orig:
                    # 4-message recovery short-circuit (failed Edit + failed Read)
                    if (
                        u1 is not None and a2 is not None and u2 is not None
                        and self._is_matching_user(src[u1], anchor_ids)
                        and self._is_matching_assistant_ids(src[a2], read_ids)
                        and self._is_matching_user(src[u2], read_ids)
                    ):
                        out.append(self._rewrite_anchor_assistant(msg, rec))
                        out.append(self._rewrite_user_short_circuit(src[u1], rec))
                        next_idx, sys_tail = _next_non_system(src, u2 + 1)
                        for sys_msg in (*sys_a, *sys_b, *sys_c, *sys_tail):
                            cleaned = _strip_folded_truncation_from_system(sys_msg, folded_paths)
                            if cleaned is not None:
                                out.append(cleaned)
                        i = next_idx if next_idx is not None else n
                        continue
                else:
                    # 6-message full recovery fold:
                    # assistant(E), user(err_E), assistant(r1), user(R1), assistant(r2), user(ok_R2)
                    a3, sys_d = _next_non_system(src, u2 + 1) if u2 is not None else (None, [])
                    u3, sys_e = _next_non_system(src, a3 + 1) if a3 is not None else (None, [])
                    if (
                        u1 is not None and a2 is not None and u2 is not None
                        and a3 is not None and u3 is not None
                        and self._is_matching_user(src[u1], anchor_ids)
                        and self._is_matching_assistant_ids(src[a2], read_ids)
                        and self._is_matching_user(src[u2], read_ids)
                        and self._is_matching_assistant_ids(src[a3], set(rec.final_to_orig))
                        and self._is_matching_user(src[u3], set(rec.final_to_orig))
                    ):
                        out.append(self._rewrite_anchor_assistant(msg, rec))
                        out.append(self._merge_folded_users(src[u1], src[u3], rec))
                        for sys_msg in (*sys_a, *sys_b, *sys_c, *sys_d, *sys_e):
                            cleaned = _strip_folded_truncation_from_system(sys_msg, folded_paths)
                            if cleaned is not None:
                                out.append(cleaned)
                        i = u3 + 1
                        continue

            # Compaction sliced history -> degrade gracefully without throwing.
            out.append(msg)
            i += 1

        return out

    @staticmethod
    def _folded_probe_paths(anchor_msg: dict[str, Any], rec: FoldedTurnRecord) -> frozenset[str]:
        """Return paths whose synthetic Step-1/recovery Read was folded and not also read by a kept sibling."""
        folded: set[str] = set()
        for call in rec.anchor_to_backend_call.values():
            inp = call.get("input") if isinstance(call, dict) else None
            if not isinstance(inp, dict):
                continue
            for key in ("Path", "TargetFile", "file_path"):
                norm = _norm_abs_path(inp.get(key))
                if norm:
                    folded.add(norm)
        if not folded:
            return frozenset()
        kept_reads: set[str] = set()
        for block in anchor_msg.get("content") or ():
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id") not in rec.anchor_to_backend_call
                and block.get("name") == "Read"
                and isinstance(block.get("input"), dict)
            ):
                norm = _norm_abs_path(block["input"].get("file_path"))
                if norm:
                    kept_reads.add(norm)
        return frozenset(folded - kept_reads)

    @staticmethod
    def _match_anchor_assistant(
        msg: Any,
        anchor_index: dict[str, FoldedTurnRecord],
    ) -> FoldedTurnRecord | None:
        if not isinstance(msg, dict) or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            return None
        tool_ids = {
            b.get("id") for b in msg["content"]
            if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str)
        }
        for tid in tool_ids:
            rec = anchor_index.get(tid)
            if rec is not None and rec.anchor_to_backend_call.keys() <= tool_ids:
                return rec
        return None

    @staticmethod
    def _is_matching_assistant_ids(msg: Any, expected: set[str]) -> bool:
        if not isinstance(msg, dict) or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            return False
        tool_ids = {
            b.get("id") for b in msg["content"]
            if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str)
        }
        return expected <= tool_ids

    @staticmethod
    def _is_matching_user(msg: Any, expected_ids: set[str]) -> bool:
        if not isinstance(msg, dict) or msg.get("role") != "user" or not isinstance(msg.get("content"), list):
            return False
        res_ids = {
            b.get("tool_use_id") for b in msg["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str)
        }
        return expected_ids <= res_ids

    @staticmethod
    def _rewrite_anchor_assistant(msg: dict[str, Any], rec: FoldedTurnRecord) -> dict[str, Any]:
        new_content = []
        for block in msg["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id") in rec.anchor_to_backend_call
            ):
                new_content.append(deepcopy(rec.anchor_to_backend_call[block["id"]]))
            else:
                new_content.append(block)
        return {**msg, "content": new_content}

    @staticmethod
    def _rewrite_user_short_circuit(user_msg: dict[str, Any], rec: FoldedTurnRecord) -> dict[str, Any]:
        new_content = []
        for block in user_msg["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tid = block.get("tool_use_id")
                if tid in rec.anchor_to_backend_call:
                    oid = rec.anchor_to_backend_call[tid]["id"]
                    new_content.append(deepcopy(rec.short_circuit_results.get(oid, {**block, "tool_use_id": oid})))
                    continue
            new_content.append(block)
        return {**user_msg, "content": new_content}

    @staticmethod
    def _merge_folded_users(
        user_anchor: dict[str, Any],
        user_final: dict[str, Any],
        rec: FoldedTurnRecord,
    ) -> dict[str, Any]:
        final_by_orig: dict[str, dict[str, Any]] = deepcopy(rec.short_circuit_results)
        extra_final_blocks: list[Any] = []
        for block in user_final["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tid = block.get("tool_use_id")
                if tid in rec.final_to_orig:
                    oid = rec.final_to_orig[tid]
                    final_by_orig[oid] = {**deepcopy(block), "tool_use_id": oid}
                    continue
            extra_final_blocks.append(block)

        merged_content: list[Any] = []
        for block in user_anchor["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tid = block.get("tool_use_id")
                if tid in rec.anchor_to_backend_call:
                    oid = rec.anchor_to_backend_call[tid]["id"]
                    merged_content.append(final_by_orig.get(oid, {**block, "tool_use_id": oid}))
                    continue
            merged_content.append(block)

        merged_content.extend(extra_final_blocks)
        return {**user_anchor, "content": merged_content}
