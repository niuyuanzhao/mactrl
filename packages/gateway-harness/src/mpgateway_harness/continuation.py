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

_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder\b[^>]*>[\s\S]*?</system-reminder>", re.IGNORECASE)
# Reminders are unnumbered metadata. Never strip a tag from a numbered file line.
_READ_REMINDER_RE = re.compile(
    r"^[ \t]*<system-reminder\b[^>]*>[\s\S]*?</system-reminder>[ \t]*(?:\r?\n|\Z)",
    re.IGNORECASE | re.MULTILINE,
)
_READ_LINE_RE = re.compile(r"^[ \t]*([0-9]{1,10})(?:→|\t)(.*)\Z")
_DEFAULT_READ_LIMIT = 2000
_MAX_READ_PAGES = 16
_COMPACT_EDIT_THRESHOLD_BYTES = 32_768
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
_HARD_TRUNCATION_HINTS = (
    "exceeds maximum",
    "file content too large",
    "binary file",
    "cannot read binary",
)
_TRUNCATION_HINTS = (
    *_HARD_TRUNCATION_HINTS,
    "output was truncated",
    "content truncated",
)
_SYSTEM_MSG_ROLES = frozenset({"system", "developer"})
_SYSTEM_TRUNCATION_BANNER_RE = re.compile(
    r"\[Truncated:\s*PARTIAL\s+view\s*[—–-]\s*(.+?):\s*showing\b[^\n\]]*\]",
    re.IGNORECASE,
)
_SYSTEM_TRUNCATION_FALLBACK_RE = re.compile(
    r"\[Truncated:\s*|\bread\s+output\s+(?:was\s+)?(?:truncated|clipped)\b",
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
    if not isinstance(msg, Mapping):
        return False
    role = msg.get("role")
    return isinstance(role, str) and role in _SYSTEM_MSG_ROLES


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
            if isinstance(block, Mapping)
            and block.get("type") in (None, "text", "input_text")
            and isinstance(block.get("text"), str)
        )
    return ""


def _record_truncated_path(paths: set[str], raw_path: str) -> None:
    norm = _norm_abs_path(raw_path)
    if norm:
        paths.add(norm)
    stripped = raw_path.strip()
    if stripped:
        paths.add(stripped)


def _extract_truncated_read_paths(system_msgs: Sequence[Any]) -> tuple[frozenset[str], bool]:
    """Extract file paths named in out-of-band role=system Read truncation notices."""
    paths: set[str] = set()
    wildcard = False
    for msg in system_msgs:
        text = _extract_message_text(msg)
        if not text:
            continue
        for line in text.splitlines():
            def _capture(match: re.Match[str]) -> str:
                _record_truncated_path(paths, match.group(1))
                return ""

            remainder = _SYSTEM_TRUNCATION_BANNER_RE.sub(_capture, line)
            if _SYSTEM_TRUNCATION_FALLBACK_RE.search(remainder):
                wildcard = True
    return frozenset(paths), wildcard


def _is_path_externally_truncated(path: Any, truncated_paths: frozenset[str], wildcard: bool) -> bool:
    if wildcard:
        return True
    if not truncated_paths or not isinstance(path, str) or not path:
        return False
    norm = _norm_abs_path(path)
    return path in truncated_paths or (norm is not None and norm in truncated_paths)


def _locate_trailing_turn(messages: Sequence[Any]) -> tuple[Any, list[dict[str, Any]], list[Any]] | None:
    """Locate (prior_msg, trailing_user_msgs, attached_system_msgs), tolerating role=system/developer."""
    idx = len(messages) - 1
    attached_system: list[Any] = []
    while idx >= 0 and _is_system_message(messages[idx]):
        attached_system.append(messages[idx])
        idx -= 1
    if idx < 1:
        return None
    user_msgs: list[dict[str, Any]] = []
    while idx >= 0:
        cur = messages[idx]
        if _is_system_message(cur):
            attached_system.append(cur)
            idx -= 1
            continue
        if isinstance(cur, dict) and cur.get("role") == "user":
            user_msgs.append(cur)
            idx -= 1
            continue
        break
    if not user_msgs or idx < 0:
        return None
    user_msgs.reverse()
    attached_system.reverse()
    return messages[idx], user_msgs, attached_system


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
        if cleaned == content:
            return msg
        return {**msg, "content": cleaned} if cleaned else None
    if isinstance(content, list):
        new_blocks: list[Any] = []
        changed = False
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") in (None, "text", "input_text")
                and isinstance(block.get("text"), str)
            ):
                cleaned = _clean_text(block["text"])
                if cleaned != block["text"]:
                    changed = True
                if cleaned or cleaned == block["text"]:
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


def _unique_synth_id(orig_id: str, base_suffix: str, occupied: set[str] | Mapping[str, Any]) -> str:
    """Return ``_synth_id(orig_id, base_suffix)`` if free, else append a collision-free ordinal."""
    cand = _synth_id(orig_id, base_suffix)
    if cand not in occupied:
        return cand
    k = 2
    while True:
        cand = _synth_id(orig_id, f"{base_suffix}_{k}")
        if cand not in occupied:
            return cand
        k += 1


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
    clean_lines: bool = False
    hard_truncated: bool = False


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
    hard_truncated = any(hint in metadata for hint in _HARD_TRUNCATION_HINTS)
    truncated = external_truncated or any(hint in metadata for hint in (*_TRUNCATION_HINTS, "truncated", "more lines"))
    if ordered:
        clean_lines = (
            not non_matching and not mixed_content and ordered[0] >= 1
            and all(num == ordered[0] + i for i, num in enumerate(ordered))
        )
        clean_window = clean_lines and not truncated
        return ParsedReadOutput(
            lines=lines,
            line_numbers=tuple(ordered),
            raw_text="\n".join(ordered_text),
            truncated=truncated,
            used_numbered_format=True,
            unparsed_text="\n".join(non_matching),
            clean_window=clean_window,
            complete_file=clean_window and ordered[0] == 1 and len(ordered) < _DEFAULT_READ_LIMIT,
            clean_lines=clean_lines,
            hard_truncated=hard_truncated,
        )

    notices = [re.sub(r"</?system-reminder\b[^>]*>", "", r, flags=re.IGNORECASE) for r in reminders]
    empty_file = (
        not mixed_content and not truncated
        and (bool(_EMPTY_READ_RE.fullmatch(cleaned)) or (
            not cleaned.strip() and any(_EMPTY_READ_RE.fullmatch(notice) for notice in notices)
        ))
    )
    return ParsedReadOutput(
        {}, (), "", truncated=truncated, empty_file=empty_file,
        unparsed_text=cleaned, no_text=not cleaned.strip() and not empty_file,
        hard_truncated=hard_truncated,
    )


@dataclass
class _ReadAccumulator:
    """Multi-page Read accumulator for paginated full-file and bounded-window reads."""

    path: str
    lines: dict[int, str] = field(default_factory=dict)
    first_line: int = 0
    last_line: int = 0
    pages: int = 0
    target_end: int | None = None
    eof_probe: bool = False
    done: bool = False
    complete_file: bool = False
    error: str | None = None

    def _to_parsed(self) -> ParsedReadOutput:
        ordered = tuple(range(self.first_line, self.last_line + 1)) if self.first_line and self.last_line >= self.first_line else ()
        raw_text = "\n".join(self.lines[n] for n in ordered)
        return ParsedReadOutput(
            lines=dict(self.lines),
            line_numbers=ordered,
            raw_text=raw_text,
            truncated=False,
            empty_file=not ordered,
            used_numbered_format=bool(ordered),
            clean_window=bool(ordered),
            complete_file=self.complete_file,
            clean_lines=bool(ordered),
        )

    def _next_read_call(self) -> DirectCall:
        args: dict[str, Any] = {"file_path": self.path, "offset": self.last_line + 1}
        if self.target_end is not None:
            args["limit"] = max(1, self.target_end - self.last_line)
        return DirectCall("Read", args)

    def _feed_page(
        self,
        result_block: dict[str, Any],
        *,
        external_truncated: bool,
        external_wildcard: bool,
        expected_offset: int,
    ) -> str:
        """Merge one Read tool_result page; returns ``'need_page'``, ``'done'``, or ``'error'``."""
        if result_block.get("is_error"):
            return "error"
        parsed = parse_claude_read_output(result_block.get("content"), external_truncated=external_truncated)
        if self.pages == 0 and parsed.empty_file and not external_wildcard:
            self.done = True
            self.complete_file = self.target_end is None
            return "done"
        if external_wildcard or parsed.hard_truncated:
            return "error"
        if (
            self.pages > 0
            and self.eof_probe
            and not parsed.line_numbers
            and not parsed.truncated
            and not parsed.used_numbered_format
            and not external_truncated
        ):
            self.done = True
            self.complete_file = self.first_line == 1 and self.target_end is None
            return "done"
        if not parsed.clean_lines:
            return "error"
        if parsed.line_numbers[0] != expected_offset:
            if self.pages > 0:
                self.error = (
                    f"Paginated Read for {self.path} returned non-contiguous line "
                    f"{parsed.line_numbers[0]} (expected {expected_offset}); file may have changed."
                )
            return "error"

        if self.pages == 0:
            self.first_line = parsed.line_numbers[0]
        self.lines.update(parsed.lines)
        self.last_line = parsed.line_numbers[-1]
        self.pages += 1

        if self.target_end is not None:
            if self.last_line >= self.target_end or (
                not parsed.truncated and len(parsed.line_numbers) < _DEFAULT_READ_LIMIT
            ):
                self.done = True
                self.complete_file = False
                return "done"
            self.eof_probe = not parsed.truncated
        else:
            if parsed.truncated:
                self.eof_probe = False
            elif len(parsed.line_numbers) >= _DEFAULT_READ_LIMIT:
                self.eof_probe = True
            else:
                self.done = True
                self.complete_file = self.first_line == 1
                return "done"

        if self.pages >= _MAX_READ_PAGES:
            self.error = (
                f"Cannot complete Read for {self.path}: file exceeded maximum pagination limit "
                f"({_MAX_READ_PAGES} pages) and was truncated."
            )
            return "error"
        return "need_page"

    def _to_json(self) -> dict[str, Any]:
        ordered = range(self.first_line, self.last_line + 1) if self.first_line and self.last_line >= self.first_line else ()
        return {
            "p": self.path,
            "l": [self.lines[n] for n in ordered],
            "f": self.first_line,
            "e": self.last_line,
            "pg": self.pages,
            "te": self.target_end,
            "ep": self.eof_probe,
            "d": self.done,
            "cf": self.complete_file,
            "err": self.error,
        }

    @classmethod
    def _from_json(cls, data: Any) -> _ReadAccumulator | None:
        if not isinstance(data, dict) or not isinstance(data.get("p"), str):
            return None
        first = data.get("f", 0)
        last = data.get("e", 0)
        raw_lines = data.get("l")
        if type(first) is not int or type(last) is not int or not isinstance(raw_lines, list):
            return None
        lines: dict[int, str] = {}
        if first and last >= first:
            if len(raw_lines) != (last - first + 1) or not all(isinstance(s, str) for s in raw_lines):
                return None
            for idx, text in enumerate(raw_lines):
                lines[first + idx] = text
        te = data.get("te")
        if te is not None and type(te) is not int:
            return None
        return cls(
            path=data["p"],
            lines=lines,
            first_line=first,
            last_line=last,
            pages=int(data.get("pg", 0)),
            target_end=te,
            eof_probe=bool(data.get("ep", False)),
            done=bool(data.get("d", False)),
            complete_file=bool(data.get("cf", False)),
            error=data.get("err") if isinstance(data.get("err"), str) else None,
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


def _minimal_unique_line_window(
    parsed: ParsedReadOutput,
    min_start: int,
    max_end: int,
) -> tuple[int, int] | None:
    """Return (lo, hi) offsets for a compact line-aligned slice provably unique in the file."""
    full = parsed.raw_text
    nums = parsed.line_numbers
    if not nums:
        return None
    starts: list[int] = []
    ends: list[int] = []
    pos = 0
    for n in nums:
        line_len = len(parsed.lines[n])
        starts.append(pos)
        ends.append(pos + line_len)
        pos += line_len + 1
    lo_idx = 0
    while lo_idx + 1 < len(ends) and ends[lo_idx] < min_start:
        lo_idx += 1
    hi_idx = lo_idx
    while hi_idx + 1 < len(ends) and ends[hi_idx] < max_end:
        hi_idx += 1

    full_nl = full + "\n"
    pad = 1
    n_lines = len(nums)
    while True:
        cur_lo = max(0, lo_idx - pad)
        cur_hi = min(n_lines - 1, hi_idx + pad)
        b_lo = starts[cur_lo]
        b_hi = ends[cur_hi]
        candidate = full[b_lo:b_hi]
        if candidate and full.count(candidate) == 1 and full_nl.count(candidate) == 1:
            return b_lo, b_hi
        if cur_lo == 0 and cur_hi == n_lines - 1:
            return None
        pad *= 2


def _compile_window_edit(
    target_file: str,
    parsed: ParsedReadOutput,
    spans: list[tuple[int, int, str]],
) -> tuple[DirectCall | None, str | None]:
    spans.sort(key=lambda s: s[0])
    cursor = 0
    for s_start, s_end, _ in spans:
        if s_start < cursor:
            return None, "ReplacementChunks overlap within the read window."
        cursor = s_end

    slice_lo = 0
    slice_hi = len(parsed.raw_text)
    if spans and parsed.complete_file and len(parsed.raw_text) > _COMPACT_EDIT_THRESHOLD_BYTES:
        compact = _minimal_unique_line_window(parsed, spans[0][0], max(e for _, e, _ in spans))
        if compact is not None:
            slice_lo, slice_hi = compact

    old_window = parsed.raw_text[slice_lo:slice_hi]
    pieces: list[str] = []
    rel_cursor = 0
    for s_start, s_end, repl in spans:
        r_start = s_start - slice_lo
        r_end = s_end - slice_lo
        pieces.append(old_window[rel_cursor:r_start])
        pieces.append(repl)
        rel_cursor = r_end
    pieces.append(old_window[rel_cursor:])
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
    parsed_override: ParsedReadOutput | None = None,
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
        return synthesize_cli_step2(
            orig_id, plan, step1_result,
            external_truncated=external_truncated, parsed_override=parsed_override,
        )

    if kind == "write_append":
        target_file = orig_in["TargetFile"]
        code_content = orig_in["CodeContent"]
        if not code_content:
            return None, {"type": "tool_result", "tool_use_id": orig_id, "content": "No content to append."}
        if is_err:
            if _is_enoent_error(step1_result):
                return DirectCall("Write", {"file_path": target_file, "content": code_content}), None
            return None, {**deepcopy(step1_result), "tool_use_id": orig_id}
        parsed = parsed_override if parsed_override is not None else parse_claude_read_output(
            step1_result.get("content"), external_truncated=external_truncated
        )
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
        parsed = parsed_override if parsed_override is not None else parse_claude_read_output(
            step1_result.get("content"), external_truncated=external_truncated
        )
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


def _direct_call_to_json(call: DirectCall) -> dict[str, Any]:
    return {"n": call.name, "i": deepcopy(call.input)}


def _direct_call_from_json(data: Any) -> DirectCall | None:
    if isinstance(data, dict) and isinstance(data.get("n"), str) and isinstance(data.get("i"), dict):
        return DirectCall(data["n"], deepcopy(data["i"]))
    return None


def _plan_to_json(plan: ContinuationPlan) -> dict[str, Any]:
    return {
        "k": plan.kind,
        "s1": _direct_call_to_json(plan.step1),
        "on": plan.orig_name,
        "oi": deepcopy(plan.orig_input),
        "m": deepcopy(plan.meta),
    }


def _plan_from_json(data: Any) -> ContinuationPlan | None:
    if not isinstance(data, dict):
        return None
    s1 = _direct_call_from_json(data.get("s1"))
    if (
        s1 is None
        or not isinstance(data.get("k"), str)
        or not isinstance(data.get("on"), str)
        or not isinstance(data.get("oi"), dict)
    ):
        return None
    meta = data.get("m")
    return ContinuationPlan(
        kind=data["k"],
        step1=s1,
        orig_name=data["on"],
        orig_input=deepcopy(data["oi"]),
        meta=deepcopy(meta) if isinstance(meta, dict) else {},
    )


def _wall_to_monotonic(created_wall: float) -> float:
    return time.monotonic() - max(0.0, time.time() - created_wall)


@dataclass
class PendingContinuation:
    """In-flight planned multi-step turn awaiting Step 1, paginated Reads, or Step 2 results."""

    turn_key: str
    model: str
    plans: dict[str, ContinuationPlan]
    step1_to_orig: dict[str, str]
    step1_calls: dict[str, DirectCall]
    page_turns: list[dict[str, str]] = field(default_factory=list)
    page_messages: list[dict[str, Any]] = field(default_factory=list)
    page_accum: dict[str, _ReadAccumulator] = field(default_factory=dict)
    completed_step1_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    completed_step1_truncated: dict[str, bool] = field(default_factory=dict)
    completed_step1_wildcard: dict[str, bool] = field(default_factory=dict)
    step2_to_orig: dict[str, str] = field(default_factory=dict)
    step2_message: dict[str, Any] | None = None
    read_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    read_truncated: dict[str, bool] = field(default_factory=dict)
    read_wildcard: bool = False
    resolved_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_wall: float = field(default_factory=time.time)
    created_at: float = field(default_factory=time.monotonic)

    def _to_json(self) -> dict[str, Any]:
        return {
            "tk": self.turn_key,
            "m": self.model,
            "pl": {k: _plan_to_json(v) for k, v in self.plans.items()},
            "s1o": dict(self.step1_to_orig),
            "s1c": {k: _direct_call_to_json(v) for k, v in self.step1_calls.items()},
            "pt": [dict(t) for t in self.page_turns],
            "pm": deepcopy(self.page_messages),
            "pa": {k: v._to_json() for k, v in self.page_accum.items()},
            "cr": deepcopy(self.completed_step1_results),
            "ct": dict(self.completed_step1_truncated),
            "cw": dict(self.completed_step1_wildcard),
            "s2o": dict(self.step2_to_orig),
            "s2m": deepcopy(self.step2_message),
            "rr": deepcopy(self.read_results),
            "rt": dict(self.read_truncated),
            "rw": self.read_wildcard,
            "res": deepcopy(self.resolved_results),
            "ts": self.created_wall,
        }

    @classmethod
    def _from_json(cls, data: Any) -> PendingContinuation | None:
        if not isinstance(data, dict):
            return None
        tk, model = data.get("tk"), data.get("m")
        raw_pl, raw_s1o, raw_s1c = data.get("pl"), data.get("s1o"), data.get("s1c")
        if (
            not isinstance(tk, str)
            or not isinstance(model, str)
            or not isinstance(raw_pl, dict)
            or not isinstance(raw_s1o, dict)
            or not isinstance(raw_s1c, dict)
        ):
            return None
        plans: dict[str, ContinuationPlan] = {}
        for oid, raw_p in raw_pl.items():
            p = _plan_from_json(raw_p)
            if not isinstance(oid, str) or p is None:
                return None
            plans[oid] = p
        s1_calls: dict[str, DirectCall] = {}
        for sid, raw_c in raw_s1c.items():
            c = _direct_call_from_json(raw_c)
            if not isinstance(sid, str) or c is None:
                return None
            s1_calls[sid] = c
        if not all(isinstance(k, str) and isinstance(v, str) and v in plans and k in s1_calls for k, v in raw_s1o.items()):
            return None
        page_accum: dict[str, _ReadAccumulator] = {}
        for oid, raw_a in (data.get("pa") or {}).items():
            acc = _ReadAccumulator._from_json(raw_a)
            if not isinstance(oid, str) or acc is None:
                return None
            page_accum[oid] = acc
        created_wall = float(data.get("ts") or time.time())
        page_turns = [dict(t) for t in (data.get("pt") or ()) if isinstance(t, dict)]
        page_messages = deepcopy(data.get("pm")) if isinstance(data.get("pm"), list) else []
        if len(page_turns) != len(page_messages):
            return None
        return cls(
            turn_key=tk,
            model=model,
            plans=plans,
            step1_to_orig=dict(raw_s1o),
            step1_calls=s1_calls,
            page_turns=page_turns,
            page_messages=page_messages,
            page_accum=page_accum,
            completed_step1_results=deepcopy(data.get("cr")) if isinstance(data.get("cr"), dict) else {},
            completed_step1_truncated={k: bool(v) for k, v in (data.get("ct") or {}).items() if isinstance(k, str)},
            completed_step1_wildcard={k: bool(v) for k, v in (data.get("cw") or {}).items() if isinstance(k, str)},
            step2_to_orig={k: v for k, v in (data.get("s2o") or {}).items() if isinstance(k, str) and isinstance(v, str)},
            step2_message=deepcopy(data.get("s2m")) if isinstance(data.get("s2m"), dict) else None,
            read_results=deepcopy(data.get("rr")) if isinstance(data.get("rr"), dict) else {},
            read_truncated={k: bool(v) for k, v in (data.get("rt") or {}).items() if isinstance(k, str)},
            read_wildcard=bool(data.get("rw", False)),
            resolved_results=deepcopy(data.get("res")) if isinstance(data.get("res"), dict) else {},
            created_wall=created_wall,
            created_at=_wall_to_monotonic(created_wall),
        )


@dataclass
class OptimisticCallRecord:
    """Lightweight record of an optimistic Tier-1 Edit eligible for on-demand recovery."""

    call_id: str
    model: str
    orig_name: str
    orig_input: dict[str, Any]
    emitted_call: DirectCall
    created_wall: float = field(default_factory=time.time)
    created_at: float = field(default_factory=time.monotonic)

    def _to_json(self) -> dict[str, Any]:
        return {
            "id": self.call_id,
            "m": self.model,
            "on": self.orig_name,
            "oi": deepcopy(self.orig_input),
            "ec": _direct_call_to_json(self.emitted_call),
            "ts": self.created_wall,
        }

    @classmethod
    def _from_json(cls, data: Any) -> OptimisticCallRecord | None:
        if not isinstance(data, dict):
            return None
        ec = _direct_call_from_json(data.get("ec"))
        if (
            ec is None
            or not isinstance(data.get("id"), str)
            or not isinstance(data.get("m"), str)
            or not isinstance(data.get("on"), str)
            or not isinstance(data.get("oi"), dict)
        ):
            return None
        created_wall = float(data.get("ts") or time.time())
        return cls(
            call_id=data["id"],
            model=data["m"],
            orig_name=data["on"],
            orig_input=deepcopy(data["oi"]),
            emitted_call=ec,
            created_wall=created_wall,
            created_at=_wall_to_monotonic(created_wall),
        )


@dataclass
class PendingRecovery:
    """In-flight Tier-1 -> Tier-3 recovery micro-loop (failed Edit -> Read[s] -> retry Edit)."""

    turn_key: str
    model: str
    # orig_id -> (OptimisticCallRecord, recovery_kind: "unread_file" | "ambiguous_match")
    records: dict[str, tuple[OptimisticCallRecord, str]]
    # read_id -> orig_id
    read_to_orig: dict[str, str]
    read_message: dict[str, Any]
    page_turns: list[dict[str, str]] = field(default_factory=list)
    page_messages: list[dict[str, Any]] = field(default_factory=list)
    page_accum: dict[str, _ReadAccumulator] = field(default_factory=dict)
    completed_read_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    completed_read_truncated: dict[str, bool] = field(default_factory=dict)
    # retry_id -> orig_id
    retry_to_orig: dict[str, str] = field(default_factory=dict)
    retry_message: dict[str, Any] | None = None
    read_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    read_truncated: dict[str, bool] = field(default_factory=dict)
    read_wildcard: bool = False
    resolved_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_wall: float = field(default_factory=time.time)
    created_at: float = field(default_factory=time.monotonic)

    def _to_json(self) -> dict[str, Any]:
        return {
            "tk": self.turn_key,
            "m": self.model,
            "rec": {oid: [opt._to_json(), kind] for oid, (opt, kind) in self.records.items()},
            "r1o": dict(self.read_to_orig),
            "r1m": deepcopy(self.read_message),
            "pt": [dict(t) for t in self.page_turns],
            "pm": deepcopy(self.page_messages),
            "pa": {k: v._to_json() for k, v in self.page_accum.items()},
            "cr": deepcopy(self.completed_read_results),
            "ct": dict(self.completed_read_truncated),
            "r2o": dict(self.retry_to_orig),
            "r2m": deepcopy(self.retry_message),
            "rr": deepcopy(self.read_results),
            "rt": dict(self.read_truncated),
            "rw": self.read_wildcard,
            "res": deepcopy(self.resolved_results),
            "ts": self.created_wall,
        }

    @classmethod
    def _from_json(cls, data: Any) -> PendingRecovery | None:
        if not isinstance(data, dict):
            return None
        tk, model = data.get("tk"), data.get("m")
        raw_rec, raw_r1o, raw_r1m = data.get("rec"), data.get("r1o"), data.get("r1m")
        if (
            not isinstance(tk, str)
            or not isinstance(model, str)
            or not isinstance(raw_rec, dict)
            or not isinstance(raw_r1o, dict)
            or not isinstance(raw_r1m, dict)
        ):
            return None
        records: dict[str, tuple[OptimisticCallRecord, str]] = {}
        for oid, pair in raw_rec.items():
            if not isinstance(oid, str) or not isinstance(pair, list) or len(pair) != 2:
                return None
            opt = OptimisticCallRecord._from_json(pair[0])
            if opt is None or not isinstance(pair[1], str):
                return None
            records[oid] = (opt, pair[1])
        page_accum: dict[str, _ReadAccumulator] = {}
        for oid, raw_a in (data.get("pa") or {}).items():
            acc = _ReadAccumulator._from_json(raw_a)
            if not isinstance(oid, str) or acc is None:
                return None
            page_accum[oid] = acc
        page_turns = [dict(t) for t in (data.get("pt") or ()) if isinstance(t, dict)]
        page_messages = deepcopy(data.get("pm")) if isinstance(data.get("pm"), list) else []
        if len(page_turns) != len(page_messages):
            return None
        created_wall = float(data.get("ts") or time.time())
        return cls(
            turn_key=tk,
            model=model,
            records=records,
            read_to_orig={k: v for k, v in raw_r1o.items() if isinstance(k, str) and isinstance(v, str)},
            read_message=deepcopy(raw_r1m),
            page_turns=page_turns,
            page_messages=page_messages,
            page_accum=page_accum,
            completed_read_results=deepcopy(data.get("cr")) if isinstance(data.get("cr"), dict) else {},
            completed_read_truncated={k: bool(v) for k, v in (data.get("ct") or {}).items() if isinstance(k, str)},
            retry_to_orig={k: v for k, v in (data.get("r2o") or {}).items() if isinstance(k, str) and isinstance(v, str)},
            retry_message=deepcopy(data.get("r2m")) if isinstance(data.get("r2m"), dict) else None,
            read_results=deepcopy(data.get("rr")) if isinstance(data.get("rr"), dict) else {},
            read_truncated={k: bool(v) for k, v in (data.get("rt") or {}).items() if isinstance(k, str)},
            read_wildcard=bool(data.get("rw", False)),
            resolved_results=deepcopy(data.get("res")) if isinstance(data.get("res"), dict) else {},
            created_wall=created_wall,
            created_at=_wall_to_monotonic(created_wall),
        )


@dataclass
class FoldedTurnRecord:
    """Compact idempotent fold rule for planned (4+/2) and recovery (6+/2) detours."""

    mode: str  # "planned" | "recovery"
    # Anchor IDs in Turn k assistant -> original backend tool_use block
    anchor_to_backend_call: dict[str, dict[str, Any]]
    # Intermediate Read IDs (recovery mode first Read turn): read_id -> orig_id
    read_to_orig: dict[str, str] = field(default_factory=dict)
    # Intermediate paginated Read turns (ordered list of {page_read_id: orig_id})
    page_turns: list[dict[str, str]] = field(default_factory=list)
    # Final Step 2 / Retry IDs: final_id -> orig_id (empty if all short-circuited)
    final_to_orig: dict[str, str] = field(default_factory=dict)
    # Short-circuited results keyed by orig_id
    short_circuit_results: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "m": self.mode,
            "a": self.anchor_to_backend_call,
            "r": self.read_to_orig,
            "f": self.final_to_orig,
            "sc": self.short_circuit_results,
        }
        if self.page_turns:
            out["pt"] = [dict(t) for t in self.page_turns]
        return out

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
        pt = [dict(t) for t in (data.get("pt") or ()) if isinstance(t, dict)]
        if mode not in ("planned", "recovery") or not isinstance(a, dict) or not isinstance(f, dict):
            return None
        return cls(
            mode=mode,
            anchor_to_backend_call=a,
            read_to_orig=r,
            page_turns=pt,
            final_to_orig=f,
            short_circuit_results=sc,
        )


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

        # Planned multi-step pending turns
        self._pending: OrderedDict[str, PendingContinuation] = OrderedDict()
        self._id_to_pending: dict[str, list[str]] = {}

        # Optimistic Tier-1 Edit candidates eligible for on-demand Tier-3 upgrade
        # Keyed by call_id -> bounded list (disambiguated by emitted_call to avoid cross-session collisions)
        self._optimistic: OrderedDict[str, list[OptimisticCallRecord]] = OrderedDict()

        # In-flight Tier-1 -> Tier-3 recovery loops
        self._recoveries: OrderedDict[str, PendingRecovery] = OrderedDict()
        self._id_to_recovery: dict[str, list[str]] = {}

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
        """Versioned persistence snapshot of folds, fanout/origin metadata, and in-flight continuations."""
        with self._lock:
            self._evict_expired_locked()
            return {
                "v": 3,
                "folded": {k: v.to_json() for k, v in self._folded.items()},
                "fanout": deepcopy(dict(self._fanout_meta)),
                "origins": deepcopy(dict(self._call_origins)),
                "pending": [v._to_json() for v in self._pending.values()],
                "recoveries": [v._to_json() for v in self._recoveries.values()],
                "optimistic": [
                    rec._to_json()
                    for recs in self._optimistic.values()
                    for rec in recs
                ],
            }

    def start(self) -> bool:
        """Start background persistence (no-op without a writer factory)."""
        return self._writer.start() if self._writer is not None else False

    def stop(self, timeout: float = 3.0) -> bool:
        """Flush and stop background persistence."""
        return self._writer.stop(timeout) if self._writer is not None else True

    @staticmethod
    def _index_add(index: dict[str, list[str]], sid: str, key: str) -> None:
        bucket = index.setdefault(sid, [])
        if key not in bucket:
            bucket.append(key)

    @staticmethod
    def _index_remove(index: dict[str, list[str]], sid: str, key: str) -> None:
        bucket = index.get(sid)
        if not bucket:
            return
        try:
            bucket.remove(key)
        except ValueError:
            pass
        if not bucket:
            index.pop(sid, None)

    def _occupied_ids_locked(self, extra_used: set[str] | frozenset[str] = frozenset()) -> set[str]:
        occupied: set[str] = set(extra_used)
        occupied.update(self._id_to_pending)
        occupied.update(self._id_to_recovery)
        for rec in self._folded.values():
            occupied.update(rec.anchor_to_backend_call)
            occupied.update(rec.read_to_orig)
            occupied.update(rec.final_to_orig)
            for pt in rec.page_turns:
                occupied.update(pt)
        return occupied

    def _alloc_synth_id_locked(
        self,
        orig_id: str,
        base_suffix: str,
        extra_used: set[str] | frozenset[str] = frozenset(),
    ) -> str:
        return _unique_synth_id(orig_id, base_suffix, self._occupied_ids_locked(extra_used))

    def _allocate_step1_id(self, orig_id: str, extra_used: set[str] | frozenset[str] = frozenset()) -> str:
        """Allocate a collision-free synthetic Step-1 ID (equals ``step1_id(orig_id)`` when unoccupied)."""
        with self._lock:
            self._evict_expired_locked()
            return self._alloc_synth_id_locked(orig_id, "s1", extra_used)

    def _index_pending_locked(self, pending: PendingContinuation) -> None:
        key = pending.turn_key
        for sid in pending.step1_to_orig:
            self._index_add(self._id_to_pending, sid, key)
        for pt in pending.page_turns:
            for sid in pt:
                self._index_add(self._id_to_pending, sid, key)
        for sid in pending.step2_to_orig:
            self._index_add(self._id_to_pending, sid, key)

    def _index_recovery_locked(self, rec: PendingRecovery) -> None:
        key = rec.turn_key
        for sid in (*rec.records, *rec.read_to_orig):
            self._index_add(self._id_to_recovery, sid, key)
        for pt in rec.page_turns:
            for sid in pt:
                self._index_add(self._id_to_recovery, sid, key)
        for sid in rec.retry_to_orig:
            self._index_add(self._id_to_recovery, sid, key)

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        for key in [k for k, v in self._pending.items() if (now - v.created_at) > self._pending_ttl_s]:
            self._drop_pending_locked(key)
        for key in [k for k, v in self._recoveries.items() if (now - v.created_at) > self._pending_ttl_s]:
            self._drop_recovery_locked(key)
        for cid in list(self._optimistic):
            kept = [r for r in self._optimistic[cid] if (now - r.created_at) <= self._pending_ttl_s]
            if kept:
                self._optimistic[cid] = kept
            else:
                self._optimistic.pop(cid, None)

    def _drop_pending_locked(self, key: str) -> PendingContinuation | None:
        item = self._pending.pop(key, None)
        if item is None:
            return None
        for sid in item.step1_to_orig:
            self._index_remove(self._id_to_pending, sid, key)
        for pt in item.page_turns:
            for sid in pt:
                self._index_remove(self._id_to_pending, sid, key)
        for sid in item.step2_to_orig:
            self._index_remove(self._id_to_pending, sid, key)
        return item

    def _drop_recovery_locked(self, key: str) -> PendingRecovery | None:
        item = self._recoveries.pop(key, None)
        if item is None:
            return None
        for sid in (*item.records, *item.read_to_orig):
            self._index_remove(self._id_to_recovery, sid, key)
        for pt in item.page_turns:
            for sid in pt:
                self._index_remove(self._id_to_recovery, sid, key)
        for sid in item.retry_to_orig:
            self._index_remove(self._id_to_recovery, sid, key)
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
        if not isinstance(doc, dict) or doc.get("v") not in (1, 2, 3):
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

        now_wall = time.time()
        for raw in doc.get("pending") or ():
            item = PendingContinuation._from_json(raw)
            if item is not None and (now_wall - item.created_wall) <= self._pending_ttl_s:
                self._pending[item.turn_key] = item
                self._index_pending_locked(item)
                while len(self._pending) > self._max_pending:
                    self._drop_pending_locked(next(iter(self._pending)))
        for raw in doc.get("recoveries") or ():
            item = PendingRecovery._from_json(raw)
            if item is not None and (now_wall - item.created_wall) <= self._pending_ttl_s:
                self._recoveries[item.turn_key] = item
                self._index_recovery_locked(item)
                while len(self._recoveries) > self._max_pending:
                    self._drop_recovery_locked(next(iter(self._recoveries)))
        for raw in doc.get("optimistic") or ():
            opt = OptimisticCallRecord._from_json(raw)
            if opt is not None and (now_wall - opt.created_wall) <= self._pending_ttl_s:
                bucket = self._optimistic.setdefault(opt.call_id, [])
                bucket.append(opt)
                if len(bucket) > 8:
                    del bucket[:-8]
                self._optimistic.move_to_end(opt.call_id)
                while len(self._optimistic) > self._max_pending:
                    self._optimistic.popitem(last=False)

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
                bucket = self._optimistic.setdefault(rec.call_id, [])
                # Replace identical emitted_call re-registrations while preserving distinct concurrent sessions.
                bucket[:] = [
                    existing for existing in bucket
                    if not (existing.emitted_call.name == rec.emitted_call.name
                            and _same_json_value(existing.emitted_call.input, rec.emitted_call.input))
                ]
                bucket.append(deepcopy(rec))
                if len(bucket) > 8:
                    del bucket[:-8]
                self._optimistic.move_to_end(rec.call_id)
            while len(self._optimistic) > self._max_pending:
                self._optimistic.popitem(last=False)
            self._save_state_locked()

    def register_turn_plans(
        self,
        *,
        model: str,
        plans: dict[str, ContinuationPlan],
        step1_ids: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Register planned multi-step continuations emitted during Turn k; returns {orig_id: step1_id}."""
        if not plans:
            return {}
        with self._lock:
            self._evict_expired_locked()
            if step1_ids is not None:
                orig_to_s1 = {oid: step1_ids[oid] for oid in plans}
            else:
                orig_to_s1 = {}
                batch_used: set[str] = set()
                for oid in plans:
                    sid = self._alloc_synth_id_locked(oid, "s1", batch_used)
                    batch_used.add(sid)
                    orig_to_s1[oid] = sid
            s1_to_orig = {s1: oid for oid, s1 in orig_to_s1.items()}
            base_key = "|".join(sorted(s1_to_orig))
            turn_key = base_key
            if turn_key in self._pending:
                existing = self._pending[turn_key]
                new_calls = {sid: plans[oid].step1 for sid, oid in s1_to_orig.items()}
                same_turn = (
                    existing.step1_calls.keys() == new_calls.keys()
                    and all(
                        existing.step1_calls[sid].name == new_calls[sid].name
                        and _same_json_value(existing.step1_calls[sid].input, new_calls[sid].input)
                        for sid in new_calls
                    )
                )
                if same_turn:
                    self._drop_pending_locked(turn_key)
                else:
                    k = 2
                    while f"{base_key}#{k}" in self._pending:
                        k += 1
                    turn_key = f"{base_key}#{k}"
            pending = PendingContinuation(
                turn_key=turn_key,
                model=model,
                plans=deepcopy(plans),
                step1_to_orig=s1_to_orig,
                step1_calls={sid: deepcopy(plans[oid].step1) for sid, oid in s1_to_orig.items()},
            )
            self._pending[turn_key] = pending
            self._index_pending_locked(pending)
            while len(self._pending) > self._max_pending:
                self._drop_pending_locked(next(iter(self._pending)))
            self._save_state_locked()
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
            page_turns=[dict(pt) for pt in pending.page_turns],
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
            page_turns=[dict(pt) for pt in recovery.page_turns],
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
        prior, trailing_users, attached_system = located
        trunc_paths, trunc_wildcard = _extract_truncated_read_paths(attached_system)

        results_by_id: dict[str, dict[str, Any]] = {}
        has_user_interrupt_text = False
        for umsg in trailing_users:
            content = umsg.get("content")
            if isinstance(content, str):
                if _SYSTEM_REMINDER_RE.sub("", content).strip():
                    has_user_interrupt_text = True
                continue
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_result" and isinstance(block.get("tool_use_id"), str):
                    if block["tool_use_id"] in results_by_id:
                        return None
                    results_by_id[block["tool_use_id"]] = block
                elif btype in (None, "text", "input_text") and isinstance(block.get("text"), str) and block["text"].strip():
                    stripped = _SYSTEM_REMINDER_RE.sub("", block["text"]).strip()
                    if stripped:
                        has_user_interrupt_text = True

        if not results_by_id:
            return None

        with self._lock:
            self._evict_expired_locked()

            # ── 1. Check active planned multi-step continuations ──
            candidate_pending: list[str] = []
            for t in results_by_id:
                for key in self._id_to_pending.get(t, ()):
                    if key not in candidate_pending:
                        candidate_pending.append(key)
            for matched_pending in candidate_pending:
                if matched_pending not in self._pending:
                    continue
                handled, decision = self._handle_planned_locked(
                    matched_pending, request, prior, results_by_id,
                    has_user_interrupt_text, drift_guard, trunc_paths, trunc_wildcard,
                )
                if handled:
                    return decision

            # ── 2. Check active Tier-1 -> Tier-3 recovery micro-loops ──
            candidate_rec: list[str] = []
            for t in results_by_id:
                for key in self._id_to_recovery.get(t, ()):
                    if key not in candidate_rec:
                        candidate_rec.append(key)
            for matched_rec in candidate_rec:
                if matched_rec not in self._recoveries:
                    continue
                handled, decision = self._handle_recovery_locked(
                    matched_rec, request, prior, results_by_id,
                    has_user_interrupt_text, drift_guard, trunc_paths, trunc_wildcard,
                )
                if handled:
                    return decision

            # ── 3. Check optimistic Tier-1 Edit results for recoverable upgrade! ──
            if has_user_interrupt_text:
                self._pop_matching_optimistic_locked(prior, results_by_id)
                return None

            req_tools = request.get("tools")
            client_has_read = (
                not isinstance(req_tools, list)
                or any(isinstance(t, dict) and t.get("name") == "Read" for t in req_tools)
            )
            if not client_has_read:
                self._pop_matching_optimistic_locked(prior, results_by_id)
                return None

            recoverable: dict[str, tuple[OptimisticCallRecord, str]] = {}
            mutated_opt = False
            for tid, res_block in results_by_id.items():
                opt_rec = self._pop_one_matching_optimistic_locked(prior, tid)
                if opt_rec is None:
                    continue
                mutated_opt = True
                err_kind = classify_recoverable_edit_error(res_block)
                if err_kind == "unread_file":
                    recoverable[tid] = (opt_rec, "unread_file")
                elif err_kind == "ambiguous_match":
                    # Only auto-upgrade ambiguous match when we have line bounds to disambiguate!
                    if _recovery_bounds(opt_rec.orig_input) is not None:
                        recoverable[tid] = (opt_rec, "ambiguous_match")

            if not recoverable:
                if mutated_opt:
                    self._save_state_locked()
                return None

            read_calls: list[tuple[str, DirectCall]] = []
            read_to_orig: dict[str, str] = {}
            batch_used: set[str] = set()
            for oid, (opt_rec, _) in recoverable.items():
                r1_id = self._alloc_synth_id_locked(oid, "r1", batch_used)
                batch_used.add(r1_id)
                read_calls.append((r1_id, _recovery_read_call(opt_rec)))
                read_to_orig[r1_id] = oid

            base_key = "rec|" + "|".join(sorted(recoverable))
            turn_key = base_key
            if turn_key in self._recoveries or turn_key in self._folded:
                k = 2
                while f"{base_key}#{k}" in self._recoveries or f"{base_key}#{k}" in self._folded:
                    k += 1
                turn_key = f"{base_key}#{k}"
            model = str(request.get("model") or next(iter(recoverable.values()))[0].model)
            rec_state = PendingRecovery(
                turn_key=turn_key,
                model=model,
                records=recoverable,
                read_to_orig=read_to_orig,
                read_message=build_synthetic_step2_message(model, read_calls),
            )
            self._recoveries[turn_key] = rec_state
            self._index_recovery_locked(rec_state)
            while len(self._recoveries) > self._max_pending:
                self._drop_recovery_locked(next(iter(self._recoveries)))
            self._save_state_locked()

            return _replay_message(rec_state.read_message)

    def _pop_one_matching_optimistic_locked(self, prior: Any, tid: str) -> OptimisticCallRecord | None:
        bucket = self._optimistic.get(tid)
        if not bucket:
            return None
        for idx in range(len(bucket) - 1, -1, -1):
            rec = bucket[idx]
            if _matches_emitted_calls(prior, {tid: rec.emitted_call}):
                bucket.pop(idx)
                if not bucket:
                    self._optimistic.pop(tid, None)
                return rec
        return None

    def _pop_matching_optimistic_locked(self, prior: Any, results_by_id: dict[str, dict[str, Any]]) -> None:
        changed = False
        for tid in results_by_id:
            if self._pop_one_matching_optimistic_locked(prior, tid) is not None:
                changed = True
        if changed:
            self._save_state_locked()

    @staticmethod
    def _plan_supports_pagination(plan: ContinuationPlan) -> bool:
        if plan.kind in ("edit_full_file", "cli_append", "edit_line_scoped", "multi_edit_line_scoped"):
            return True
        if plan.kind == "write_append":
            return bool(plan.orig_input.get("CodeContent"))
        return False

    def _reset_planned_progress_locked(self, matched_key: str, pending: PendingContinuation) -> None:
        for pt in pending.page_turns:
            for sid in pt:
                self._index_remove(self._id_to_pending, sid, matched_key)
        for sid in pending.step2_to_orig:
            self._index_remove(self._id_to_pending, sid, matched_key)
        pending.page_turns.clear()
        pending.page_messages.clear()
        pending.page_accum.clear()
        pending.completed_step1_results.clear()
        pending.completed_step1_truncated.clear()
        pending.completed_step1_wildcard.clear()
        pending.step2_to_orig.clear()
        pending.resolved_results.clear()
        pending.step2_message = None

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
    ) -> tuple[bool, InterceptDecision | None]:
        pending = self._pending[matched_key]
        seen = results_by_id.keys()
        returns_step1 = pending.step1_to_orig.keys() <= seen and _matches_emitted_calls(prior, pending.step1_calls)
        s1_truncated = {
            s1: _is_path_externally_truncated(
                pending.step1_calls[s1].input.get("file_path"), trunc_paths, trunc_wildcard
            )
            for s1 in pending.step1_to_orig
        }

        # 1. Step 2 completed -> record fold and forward to backend!
        if pending.step2_message is not None:
            if pending.step2_to_orig.keys() <= seen and _matches_synthetic_message(prior, pending.step2_message):
                self._record_planned_fold_locked(pending)
                self._drop_pending_locked(matched_key)
                self._save_state_locked()
                return True, None
            # Replay of last page Read (when Step 2 was synthesized after pagination).
            if pending.page_messages and not (pending.step2_to_orig.keys() & seen) and not has_user_interrupt_text:
                last_pt = pending.page_turns[-1]
                last_pm = pending.page_messages[-1]
                if last_pt.keys() <= seen and _matches_synthetic_message(prior, last_pm):
                    cur_pt_trunc = {
                        pid: _is_path_externally_truncated(
                            pending.page_accum[oid].path, trunc_paths, trunc_wildcard
                        )
                        for pid, oid in last_pt.items()
                    }
                    if (
                        _same_read_results(results_by_id, pending.read_results)
                        and cur_pt_trunc == pending.read_truncated
                        and trunc_wildcard == pending.read_wildcard
                    ):
                        return True, _replay_message(pending.step2_message)
            # Replay or rerun of Step 1 while Step 2 was already synthesized.
            if returns_step1 and not (pending.step2_to_orig.keys() & seen) and not has_user_interrupt_text:
                if (
                    not pending.page_messages
                    and _same_read_results(results_by_id, pending.read_results)
                    and s1_truncated == pending.read_truncated
                    and trunc_wildcard == pending.read_wildcard
                ):
                    return True, _replay_message(pending.step2_message)
                # Rerun reused Step-1 IDs with new evidence -> revalidate from scratch.
                self._reset_planned_progress_locked(matched_key, pending)
            else:
                return False, None

        # 2. In-flight paginated Read turns (step2_message is None and page_messages non-empty).
        if pending.page_messages:
            active_pt = pending.page_turns[-1]
            active_pm = pending.page_messages[-1]
            # Check idempotent replay of the trigger that produced active_pm.
            if not (active_pt.keys() & seen) and not has_user_interrupt_text:
                if len(pending.page_messages) == 1 and returns_step1:
                    if (
                        _same_read_results(results_by_id, pending.read_results)
                        and s1_truncated == pending.read_truncated
                        and trunc_wildcard == pending.read_wildcard
                    ):
                        return True, _replay_message(active_pm)
                    # Step 1 rerun with new evidence -> revalidate from scratch.
                    self._reset_planned_progress_locked(matched_key, pending)
                elif len(pending.page_messages) >= 2:
                    prev_pt = pending.page_turns[-2]
                    prev_pm = pending.page_messages[-2]
                    if prev_pt.keys() <= seen and _matches_synthetic_message(prior, prev_pm):
                        cur_prev_trunc = {
                            pid: _is_path_externally_truncated(
                                pending.page_accum[oid].path, trunc_paths, trunc_wildcard
                            )
                            for pid, oid in prev_pt.items()
                        }
                        if (
                            _same_read_results(results_by_id, pending.read_results)
                            and cur_prev_trunc == pending.read_truncated
                            and trunc_wildcard == pending.read_wildcard
                        ):
                            return True, _replay_message(active_pm)
                    return False, None
                else:
                    return False, None

        # Still inside pagination after replay check? Handle incoming page result!
        if pending.page_messages:
            active_pt = pending.page_turns[-1]
            active_pm = pending.page_messages[-1]
            if not (active_pt.keys() <= seen and _matches_synthetic_message(prior, active_pm)):
                return False, None
            if has_user_interrupt_text:
                for oid in pending.step1_to_orig.values():
                    if oid not in pending.resolved_results:
                        pending.resolved_results[oid] = _error_result(
                            oid, "Operation interrupted by user before completion."
                        )
                pending.step2_to_orig.clear()
                self._record_planned_fold_locked(pending)
                self._drop_pending_locked(matched_key)
                self._save_state_locked()
                return True, None

            cur_pt_trunc: dict[str, bool] = {}
            for pid, oid in active_pt.items():
                acc = pending.page_accum[oid]
                res = results_by_id[pid]
                ext_trunc = _is_path_externally_truncated(acc.path, trunc_paths, trunc_wildcard)
                cur_pt_trunc[pid] = ext_trunc
                status = acc._feed_page(
                    res,
                    external_truncated=ext_trunc,
                    external_wildcard=trunc_wildcard,
                    expected_offset=acc.last_line + 1,
                )
                if status == "error":
                    if res.get("is_error"):
                        pending.resolved_results[oid] = {**deepcopy(res), "tool_use_id": oid}
                    elif acc.error:
                        pending.resolved_results[oid] = _error_result(oid, acc.error)
                    else:
                        pending.resolved_results[oid] = _error_result(
                            oid, f"Cannot complete paginated Read for {acc.path}: output was truncated or malformed."
                        )
                    acc.done = True
            pending.read_results = {pid: deepcopy(results_by_id[pid]) for pid in active_pt}
            pending.read_truncated = cur_pt_trunc
            pending.read_wildcard = trunc_wildcard
            return True, self._advance_planned_locked(matched_key, pending, request, drift_guard)

        # 3. Fresh Step 1 arrival!
        if not returns_step1:
            return False, None

        if has_user_interrupt_text:
            for oid in pending.step1_to_orig.values():
                pending.resolved_results[oid] = _error_result(
                    oid, "Operation interrupted by user before completion."
                )
            pending.step2_to_orig.clear()
            self._record_planned_fold_locked(pending)
            self._drop_pending_locked(matched_key)
            self._save_state_locked()
            return True, None

        for s1, oid in pending.step1_to_orig.items():
            plan = pending.plans[oid]
            res = results_by_id[s1]
            ext_trunc = s1_truncated[s1]
            pending.completed_step1_results[oid] = deepcopy(res)
            pending.completed_step1_truncated[oid] = ext_trunc
            pending.completed_step1_wildcard[oid] = trunc_wildcard
            if self._plan_supports_pagination(plan) and not res.get("is_error"):
                s1_in = plan.step1.input
                expected_offset = s1_in.get("offset") if type(s1_in.get("offset")) is int else 1
                limit = s1_in.get("limit") if type(s1_in.get("limit")) is int else None
                target_end = (expected_offset + limit - 1) if limit is not None else None
                acc = _ReadAccumulator(path=str(s1_in.get("file_path") or ""), target_end=target_end)
                status = acc._feed_page(
                    res,
                    external_truncated=ext_trunc,
                    external_wildcard=trunc_wildcard,
                    expected_offset=expected_offset,
                )
                if status == "need_page":
                    pending.page_accum[oid] = acc
                elif status == "done" and acc.lines:
                    pending.page_accum[oid] = acc
                elif acc.error:
                    pending.resolved_results[oid] = _error_result(oid, acc.error)

        pending.read_results = {sid: deepcopy(results_by_id[sid]) for sid in pending.step1_to_orig}
        pending.read_truncated = s1_truncated
        pending.read_wildcard = trunc_wildcard
        return True, self._advance_planned_locked(matched_key, pending, request, drift_guard)

    def _advance_planned_locked(
        self,
        matched_key: str,
        pending: PendingContinuation,
        request: dict[str, Any],
        drift_guard: DriftGuard | None,
    ) -> InterceptDecision | None:
        req_model = str(request.get("model") or pending.model or "assistant")
        # Any item still needing another Read page? Emit one synchronized page-Read turn!
        page_calls: list[tuple[str, DirectCall]] = []
        page_map: dict[str, str] = {}
        page_round = len(pending.page_turns) + 1
        batch_used: set[str] = set()
        for oid in pending.step1_to_orig.values():
            acc = pending.page_accum.get(oid)
            if acc is not None and not acc.done and oid not in pending.resolved_results:
                pid = self._alloc_synth_id_locked(oid, f"p{page_round}", batch_used)
                batch_used.add(pid)
                page_map[pid] = oid
                page_calls.append((pid, acc._next_read_call()))

        if page_calls:
            pending.page_turns.append(page_map)
            for pid in page_map:
                self._index_add(self._id_to_pending, pid, matched_key)
            page_msg = build_synthetic_step2_message(req_model, page_calls)
            pending.page_messages.append(page_msg)
            self._save_state_locked()
            return _replay_message(page_msg)

        # All Reads complete -> synthesize Step 2!
        step2_calls: list[tuple[str, DirectCall]] = []
        s2_used: set[str] = set()
        for oid in pending.step1_to_orig.values():
            if oid in pending.resolved_results:
                continue
            plan = pending.plans[oid]
            acc = pending.page_accum.get(oid)
            parsed_override = acc._to_parsed() if (acc is not None and acc.done and acc.lines) else None
            raw_res = pending.completed_step1_results.get(oid) or {
                "type": "tool_result", "tool_use_id": oid, "content": ""
            }
            s2_call, short_err = synthesize_step2(
                oid,
                plan,
                raw_res,
                drift_guard=drift_guard,
                external_truncated=pending.completed_step1_truncated.get(oid, False),
                parsed_override=parsed_override,
            )
            if s2_call is not None:
                s2_id = self._alloc_synth_id_locked(oid, "s2", s2_used)
                s2_used.add(s2_id)
                pending.step2_to_orig[s2_id] = oid
                self._index_add(self._id_to_pending, s2_id, matched_key)
                step2_calls.append((s2_id, s2_call))
            else:
                pending.resolved_results[oid] = short_err or _error_result(oid, "Step 1 failed.")

        if drift_guard is not None and drift_guard.is_halted:
            self._drop_pending_locked(matched_key)
            self._save_state_locked()
            return None

        if not step2_calls:
            self._record_planned_fold_locked(pending)
            self._drop_pending_locked(matched_key)
            self._save_state_locked()
            return None

        pending.step2_message = build_synthetic_step2_message(req_model, step2_calls)
        self._save_state_locked()
        return _replay_message(pending.step2_message)

    def _reset_recovery_progress_locked(self, matched_key: str, rec: PendingRecovery) -> None:
        for pt in rec.page_turns:
            for sid in pt:
                self._index_remove(self._id_to_recovery, sid, matched_key)
        for sid in rec.retry_to_orig:
            self._index_remove(self._id_to_recovery, sid, matched_key)
        rec.page_turns.clear()
        rec.page_messages.clear()
        rec.page_accum.clear()
        rec.completed_read_results.clear()
        rec.completed_read_truncated.clear()
        rec.retry_to_orig.clear()
        rec.resolved_results.clear()
        rec.retry_message = None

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
    ) -> tuple[bool, InterceptDecision | None]:
        from .dynamic_tier import classify_recoverable_edit_error

        rec = self._recoveries[matched_key]
        seen = results_by_id.keys()
        returns_read = rec.read_to_orig.keys() <= seen and _matches_synthetic_message(prior, rec.read_message)
        r1_truncated = {
            r1_id: _is_path_externally_truncated(
                rec.records[oid][0].emitted_call.input.get("file_path"), trunc_paths, trunc_wildcard
            )
            for r1_id, oid in rec.read_to_orig.items()
        }

        if rec.retry_message is not None:
            if rec.retry_to_orig.keys() <= seen and _matches_synthetic_message(prior, rec.retry_message):
                self._record_recovery_fold_locked(rec)
                self._drop_recovery_locked(matched_key)
                self._save_state_locked()
                return True, None
            if rec.page_messages and not (rec.retry_to_orig.keys() & seen) and not has_user_interrupt_text:
                last_pt = rec.page_turns[-1]
                last_pm = rec.page_messages[-1]
                if last_pt.keys() <= seen and _matches_synthetic_message(prior, last_pm):
                    cur_pt_trunc = {
                        pid: _is_path_externally_truncated(rec.page_accum[oid].path, trunc_paths, trunc_wildcard)
                        for pid, oid in last_pt.items()
                    }
                    if (
                        _same_read_results(results_by_id, rec.read_results)
                        and cur_pt_trunc == rec.read_truncated
                        and trunc_wildcard == rec.read_wildcard
                    ):
                        return True, _replay_message(rec.retry_message)
            if returns_read and not (rec.retry_to_orig.keys() & seen) and not has_user_interrupt_text:
                if (
                    not rec.page_messages
                    and _same_read_results(results_by_id, rec.read_results)
                    and r1_truncated == rec.read_truncated
                    and trunc_wildcard == rec.read_wildcard
                ):
                    return True, _replay_message(rec.retry_message)
                self._reset_recovery_progress_locked(matched_key, rec)

        if (
            not has_user_interrupt_text
            and not ((rec.read_to_orig.keys() | rec.retry_to_orig.keys()) & seen)
            and rec.records.keys() <= seen
            and _matches_emitted_calls(prior, {oid: record.emitted_call for oid, (record, _) in rec.records.items()})
            and all(classify_recoverable_edit_error(results_by_id[oid]) == kind
                    for oid, (_, kind) in rec.records.items())
        ):
            return True, _replay_message(rec.read_message)

        if rec.retry_message is not None:
            return False, None

        # Handle paginated recovery Reads if in progress.
        if rec.page_messages:
            active_pt = rec.page_turns[-1]
            active_pm = rec.page_messages[-1]
            if not (active_pt.keys() & seen) and not has_user_interrupt_text:
                if len(rec.page_messages) == 1 and returns_read:
                    if (
                        _same_read_results(results_by_id, rec.read_results)
                        and r1_truncated == rec.read_truncated
                        and trunc_wildcard == rec.read_wildcard
                    ):
                        return True, _replay_message(active_pm)
                    self._reset_recovery_progress_locked(matched_key, rec)
                elif len(rec.page_messages) >= 2:
                    prev_pt = rec.page_turns[-2]
                    prev_pm = rec.page_messages[-2]
                    if prev_pt.keys() <= seen and _matches_synthetic_message(prior, prev_pm):
                        cur_prev_trunc = {
                            pid: _is_path_externally_truncated(rec.page_accum[oid].path, trunc_paths, trunc_wildcard)
                            for pid, oid in prev_pt.items()
                        }
                        if (
                            _same_read_results(results_by_id, rec.read_results)
                            and cur_prev_trunc == rec.read_truncated
                            and trunc_wildcard == rec.read_wildcard
                        ):
                            return True, _replay_message(active_pm)
                    return False, None
                else:
                    return False, None

        if rec.page_messages:
            active_pt = rec.page_turns[-1]
            active_pm = rec.page_messages[-1]
            if not (active_pt.keys() <= seen and _matches_synthetic_message(prior, active_pm)):
                return False, None
            if has_user_interrupt_text:
                for oid in rec.read_to_orig.values():
                    if oid not in rec.resolved_results:
                        rec.resolved_results[oid] = _error_result(oid, "Recovery interrupted by user.")
                rec.retry_to_orig.clear()
                self._record_recovery_fold_locked(rec)
                self._drop_recovery_locked(matched_key)
                self._save_state_locked()
                return True, None
            cur_pt_trunc: dict[str, bool] = {}
            for pid, oid in active_pt.items():
                acc = rec.page_accum[oid]
                res = results_by_id[pid]
                ext_trunc = _is_path_externally_truncated(acc.path, trunc_paths, trunc_wildcard)
                cur_pt_trunc[pid] = ext_trunc
                status = acc._feed_page(
                    res,
                    external_truncated=ext_trunc,
                    external_wildcard=trunc_wildcard,
                    expected_offset=acc.last_line + 1,
                )
                if status == "error":
                    if res.get("is_error"):
                        rec.resolved_results[oid] = {**deepcopy(res), "tool_use_id": oid}
                    elif acc.error:
                        rec.resolved_results[oid] = _error_result(oid, acc.error)
                    else:
                        rec.resolved_results[oid] = _error_result(
                            oid, "Cannot recover edit: Read was truncated or returned no text."
                        )
                    acc.done = True
            rec.read_results = {pid: deepcopy(results_by_id[pid]) for pid in active_pt}
            rec.read_truncated = cur_pt_trunc
            rec.read_wildcard = trunc_wildcard
            return True, self._advance_recovery_locked(matched_key, rec, request, drift_guard)

        if not returns_read:
            return False, None

        if has_user_interrupt_text:
            for oid in rec.read_to_orig.values():
                rec.resolved_results[oid] = _error_result(oid, "Recovery interrupted by user.")
            rec.retry_to_orig.clear()
            self._record_recovery_fold_locked(rec)
            self._drop_recovery_locked(matched_key)
            self._save_state_locked()
            return True, None

        for r1_id, oid in rec.read_to_orig.items():
            opt_rec, err_kind = rec.records[oid]
            read_res = results_by_id[r1_id]
            ext_trunc = r1_truncated[r1_id]
            rec.completed_read_results[oid] = deepcopy(read_res)
            rec.completed_read_truncated[oid] = ext_trunc
            orig = opt_rec.orig_input
            bounds = _recovery_bounds(orig)
            is_append = opt_rec.orig_name == "write_to_file" and orig.get("Append") is True
            needs_parse = not (err_kind == "unread_file" and bounds is None and not is_append)
            if needs_parse and not read_res.get("is_error"):
                rcall = _recovery_read_call(opt_rec)
                expected_offset = rcall.input.get("offset") if type(rcall.input.get("offset")) is int else 1
                limit = rcall.input.get("limit") if type(rcall.input.get("limit")) is int else None
                target_end = (expected_offset + limit - 1) if limit is not None else None
                acc = _ReadAccumulator(path=str(rcall.input["file_path"]), target_end=target_end)
                status = acc._feed_page(
                    read_res,
                    external_truncated=ext_trunc,
                    external_wildcard=trunc_wildcard,
                    expected_offset=expected_offset,
                )
                if status == "need_page":
                    rec.page_accum[oid] = acc
                elif status == "done" and acc.lines:
                    rec.page_accum[oid] = acc
                elif acc.error:
                    rec.resolved_results[oid] = _error_result(oid, acc.error)

        rec.read_results = {sid: deepcopy(results_by_id[sid]) for sid in rec.read_to_orig}
        rec.read_truncated = r1_truncated
        rec.read_wildcard = trunc_wildcard
        return True, self._advance_recovery_locked(matched_key, rec, request, drift_guard)

    def _advance_recovery_locked(
        self,
        matched_key: str,
        rec: PendingRecovery,
        request: dict[str, Any],
        drift_guard: DriftGuard | None,
    ) -> InterceptDecision | None:
        req_model = str(request.get("model") or rec.model or "assistant")
        page_calls: list[tuple[str, DirectCall]] = []
        page_map: dict[str, str] = {}
        page_round = len(rec.page_turns) + 1
        batch_used: set[str] = set()
        for oid in rec.read_to_orig.values():
            acc = rec.page_accum.get(oid)
            if acc is not None and not acc.done and oid not in rec.resolved_results:
                pid = self._alloc_synth_id_locked(oid, f"p{page_round}", batch_used)
                batch_used.add(pid)
                page_map[pid] = oid
                page_calls.append((pid, acc._next_read_call()))

        if page_calls:
            rec.page_turns.append(page_map)
            for pid in page_map:
                self._index_add(self._id_to_recovery, pid, matched_key)
            page_msg = build_synthetic_step2_message(req_model, page_calls)
            rec.page_messages.append(page_msg)
            self._save_state_locked()
            return _replay_message(page_msg)

        retry_calls: list[tuple[str, DirectCall]] = []
        r2_used: set[str] = set()
        for oid in rec.read_to_orig.values():
            if oid in rec.resolved_results:
                continue
            opt_rec, err_kind = rec.records[oid]
            read_res = rec.completed_read_results[oid]
            if read_res.get("is_error"):
                rec.resolved_results[oid] = {**deepcopy(read_res), "tool_use_id": oid}
                continue

            orig = opt_rec.orig_input
            path = opt_rec.emitted_call.input["file_path"]
            bounds = _recovery_bounds(orig)
            is_append = opt_rec.orig_name == "write_to_file" and orig.get("Append") is True
            if err_kind == "unread_file" and bounds is None and not is_append:
                call, err = opt_rec.emitted_call, None
            else:
                acc = rec.page_accum.get(oid)
                parsed = (
                    acc._to_parsed()
                    if (acc is not None and acc.done and acc.lines)
                    else parse_claude_read_output(
                        read_res.get("content"), external_truncated=rec.completed_read_truncated.get(oid, False)
                    )
                )
                if is_append:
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
                r2_id = self._alloc_synth_id_locked(oid, "r2", r2_used)
                r2_used.add(r2_id)
                rec.retry_to_orig[r2_id] = oid
                self._index_add(self._id_to_recovery, r2_id, matched_key)
                retry_calls.append((r2_id, call))

        if drift_guard is not None and drift_guard.is_halted:
            self._drop_recovery_locked(matched_key)
            self._save_state_locked()
            return None

        if not retry_calls:
            self._record_recovery_fold_locked(rec)
            self._drop_recovery_locked(matched_key)
            self._save_state_locked()
            return None

        rec.retry_message = build_synthetic_step2_message(req_model, retry_calls)
        self._save_state_locked()
        return _replay_message(rec.retry_message)

    def fold_history(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Idempotently collapse all completed planned (4+/2) & recovery (6+/2) detours."""
        with self._lock:
            if not self._folded:
                return deepcopy(messages)
            anchor_index: dict[str, list[FoldedTurnRecord]] = {}
            for rec in self._folded.values():
                for aid in rec.anchor_to_backend_call:
                    anchor_index.setdefault(aid, []).append(rec)

        src = deepcopy(messages)
        out: list[dict[str, Any]] = []
        i = 0
        n = len(src)

        while i < n:
            msg = src[i]
            candidates = self._match_anchor_assistants(msg, anchor_index)
            if not candidates:
                out.append(msg)
                i += 1
                continue

            folded = False
            for rec in candidates:
                result = self._try_fold_at(src, i, msg, rec)
                if result is not None:
                    emitted, next_i = result
                    out.extend(emitted)
                    i = next_i
                    folded = True
                    break
            if not folded:
                # Compaction sliced history -> degrade gracefully without throwing.
                out.append(msg)
                i += 1

        return out

    @classmethod
    def _collect_user_group(
        cls,
        src: list[dict[str, Any]],
        start: int,
        expected_ids: set[str],
    ) -> tuple[dict[str, Any], int, list[Any]] | None:
        """Collect one or more contiguous user messages covering ``expected_ids``, returning (merged_user, next_idx, inner_sys)."""
        u_idx, sys_before = _next_non_system(src, start)
        if u_idx is None:
            return None
        first_msg = src[u_idx]
        if not isinstance(first_msg, dict) or first_msg.get("role") != "user" or not isinstance(first_msg.get("content"), list):
            return None
        combined = list(first_msg["content"])
        seen_ids = {
            b.get("tool_use_id") for b in combined
            if isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str)
        }
        cur = u_idx + 1
        inner_sys: list[Any] = []
        while not (expected_ids <= seen_ids):
            if not (seen_ids & expected_ids):
                return None
            nxt_idx, skipped = _next_non_system(src, cur)
            if nxt_idx is None:
                return None
            nxt = src[nxt_idx]
            if not isinstance(nxt, dict) or nxt.get("role") != "user" or not isinstance(nxt.get("content"), list):
                return None
            nxt_ids = {
                b.get("tool_use_id") for b in nxt["content"]
                if isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str)
            }
            if not (nxt_ids & expected_ids):
                return None
            inner_sys.extend(skipped)
            combined.extend(nxt["content"])
            seen_ids.update(nxt_ids)
            cur = nxt_idx + 1
        return {**first_msg, "content": combined}, cur, [*sys_before, *inner_sys]

    @staticmethod
    def _extract_extra_user_blocks(user_msg: dict[str, Any], folded_ids: set[str]) -> list[Any]:
        extras: list[Any] = []
        content = user_msg.get("content")
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("tool_use_id") in folded_ids
                ):
                    continue
                extras.append(block)
        elif isinstance(content, str) and content:
            extras.append({"type": "text", "text": content})
        return extras

    def _try_fold_at(
        self,
        src: list[dict[str, Any]],
        i: int,
        msg: dict[str, Any],
        rec: FoldedTurnRecord,
    ) -> tuple[list[dict[str, Any]], int] | None:
        anchor_ids = set(rec.anchor_to_backend_call)
        folded_paths = self._folded_probe_paths(msg, rec)
        u1_group = self._collect_user_group(src, i + 1, anchor_ids)
        if u1_group is None:
            return None
        user_anchor, cursor, sys_pre = u1_group

        # Keep system messages with a flag indicating whether they directly follow a folded Read turn.
        kept_system: list[tuple[Any, bool]] = [(s, False) for s in sys_pre]
        extra_intermediate_blocks: list[Any] = []

        # Intermediate turns to fold:
        # - planned: page_turns (every anchor u1 and every page_turn IS a folded Read)
        # - recovery: [read_to_orig, *page_turns] (u1 is failed Edit, NOT a Read; r1 and page_turns ARE folded Reads)
        intermediate_turns: list[tuple[set[str], bool]] = []
        if rec.mode == "planned":
            prev_was_read = True
            for pt in rec.page_turns:
                intermediate_turns.append((set(pt), True))
        elif rec.mode == "recovery":
            prev_was_read = False
            intermediate_turns.append((set(rec.read_to_orig), True))
            for pt in rec.page_turns:
                intermediate_turns.append((set(pt), True))
        else:
            return None

        for turn_ids, is_read_turn in intermediate_turns:
            a_idx, sys_before = _next_non_system(src, cursor)
            if a_idx is None or not self._is_matching_assistant_ids(src[a_idx], turn_ids):
                return None
            kept_system.extend((s, prev_was_read) for s in sys_before)
            u_group = self._collect_user_group(src, a_idx + 1, turn_ids)
            if u_group is None:
                return None
            u_inter, cursor, sys_between = u_group
            kept_system.extend((s, False) for s in sys_between)
            extra_intermediate_blocks.extend(self._extract_extra_user_blocks(u_inter, turn_ids))
            prev_was_read = is_read_turn

        emitted: list[dict[str, Any]] = [self._rewrite_anchor_assistant(msg, rec)]
        if rec.final_to_orig:
            final_ids = set(rec.final_to_orig)
            af_idx, sys_before_final = _next_non_system(src, cursor)
            if af_idx is None or not self._is_matching_assistant_ids(src[af_idx], final_ids):
                return None
            kept_system.extend((s, prev_was_read) for s in sys_before_final)
            uf_group = self._collect_user_group(src, af_idx + 1, final_ids)
            if uf_group is None:
                return None
            user_final, cursor, sys_between_f = uf_group
            kept_system.extend((s, False) for s in sys_between_f)
            merged = self._merge_folded_users(user_anchor, user_final, rec)
            if extra_intermediate_blocks:
                merged = {**merged, "content": [*merged["content"], *extra_intermediate_blocks]}
            emitted.append(merged)
            next_i = cursor
        else:
            next_idx, sys_tail = _next_non_system(src, cursor)
            kept_system.extend((s, prev_was_read) for s in sys_tail)
            rewritten = self._rewrite_user_short_circuit(user_anchor, rec)
            if extra_intermediate_blocks:
                rewritten = {**rewritten, "content": [*rewritten["content"], *extra_intermediate_blocks]}
            emitted.append(rewritten)
            next_i = next_idx if next_idx is not None else len(src)

        for sys_msg, strip_trunc in kept_system:
            if strip_trunc:
                cleaned = _strip_folded_truncation_from_system(sys_msg, folded_paths)
                if cleaned is not None:
                    emitted.append(cleaned)
            else:
                emitted.append(sys_msg)
        return emitted, next_i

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
    def _match_anchor_assistants(
        msg: Any,
        anchor_index: dict[str, list[FoldedTurnRecord]],
    ) -> list[FoldedTurnRecord]:
        if not isinstance(msg, dict) or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            return []
        tool_ids = {
            b.get("id") for b in msg["content"]
            if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str)
        }
        matched: list[FoldedTurnRecord] = []
        seen_objs: set[int] = set()
        for tid in tool_ids:
            for rec in reversed(anchor_index.get(tid) or ()):
                oid = id(rec)
                if oid not in seen_objs and rec.anchor_to_backend_call.keys() <= tool_ids:
                    seen_objs.add(oid)
                    matched.append(rec)
        return matched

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
