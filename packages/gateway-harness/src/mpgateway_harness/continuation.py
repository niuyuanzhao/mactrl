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
from collections.abc import Iterable, Mapping, Sequence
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
from typing import TYPE_CHECKING, Any, Callable

from mpcore.cache import CoalescedWriter
from mpcore.fs import write_file_locked
from mpcore.watch import SseEvent, SseFramer

from .tool_algebra import ContinuationPlan, DirectCall, _extract_tool_result_text, _has_edit_bounds, _valid_edit_bounds

if TYPE_CHECKING:
    from .drift_guard import DriftGuard
    from .dynamic_tier import RecentReadIndex

_LOGGER = logging.getLogger(__name__)


def _write_json_snapshot_atomic(path: Path, snapshot: Any) -> None:
    write_file_locked(path, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                      file_mode=0o600)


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
    plan: ContinuationPlan, recent_reads: RecentReadIndex | None,
) -> DirectCall | None:
    """Downgrade only when uninvalidated cached Read evidence covers the operation."""
    if recent_reads is None or plan.kind not in ("write_append", "edit_line_scoped", "multi_edit_line_scoped"):
        return None
    path = plan.orig_input["TargetFile"]
    if plan.kind == "write_append":
        cached = recent_reads.get_full_file(path)
    else:
        scoped = plan.kind == "edit_line_scoped"
        start, end = (plan.meta.get(k) for k in (("start_line", "end_line") if scoped else ("min_start", "max_end")))
        if type(start) is not int or type(end) is not int:
            return None
        cached = (recent_reads.get_full_file(path) if not scoped and plan.meta.get("requires_full_file") else
                  recent_reads.get_covering_range(path, start, end))
    if cached is None:
        return None
    call, _ = compile_operation("", plan, cached.parsed, mode="cached", full_file=cached.is_full_file)
    return call


def synthesize_step2(
    orig_id: str, plan: ContinuationPlan, step1_result: dict[str, Any], *,
    drift_guard: DriftGuard | None = None, external_truncated: bool = False,
    parsed_override: ParsedReadOutput | None = None,
) -> tuple[DirectCall | None, dict[str, Any] | None]:
    """Build Step 2 or a short-circuit result from the matched frontend Read."""
    return compile_operation(orig_id, plan, step1_result, external_truncated=external_truncated,
                             parsed_override=parsed_override, drift_guard=drift_guard)


def compile_operation(
    call_id: str, plan: ContinuationPlan, read_evidence: dict[str, Any] | ParsedReadOutput, *,
    mode: str = "live", full_file: bool = False, external_truncated: bool = False,
    parsed_override: ParsedReadOutput | None = None, drift_guard: DriftGuard | None = None,
) -> tuple[DirectCall | None, dict[str, Any] | None]:
    """Compile a Desktop or CLI operation, keeping cached evidence non-authoritative for Write."""
    kind, args = plan.kind, plan.orig_input
    append = kind in ("write_append", "cli_append")
    create = kind in ("write_no_overwrite", "cli_create")
    scoped = kind in ("edit_line_scoped", "multi_edit_line_scoped")
    cli = kind in ("cli_append", "cli_create", "edit_full_file")
    if not (append or create or scoped or cli):
        return None, _error_result(call_id, f"Unsupported continuation kind: {kind}")
    path = args["Path" if cli else "TargetFile"]
    payload = args["Content" if cli else "CodeContent"] if append or create else ""
    if kind == "write_append" and not payload:
        return None, None if mode == "cached" else {"type": "tool_result", "tool_use_id": call_id,
                                                   "content": "No content to append."}
    if mode == "cached":
        if not isinstance(read_evidence, ParsedReadOutput) or create or not (append or scoped):
            return None, None
        parsed = read_evidence
        if (append and parsed.empty_file) or (scoped and not parsed.used_numbered_format):
            return None, None
    else:
        if not isinstance(read_evidence, dict):
            return None, _error_result(call_id, "Missing Read result.")
        if read_evidence.get("is_error"):
            if (append or create) and _is_enoent_error(read_evidence):
                return DirectCall("Write", {"file_path": path, "content": payload}), None
            return None, {**deepcopy(read_evidence), "tool_use_id": call_id}
        if create:
            msg = "File already exists and Overwrite is false." if cli else (
                f"Refusing to write {path}: file already exists and Overwrite is false.")
            return None, _error_result(call_id, msg)
        parsed = parsed_override if parsed_override is not None else parse_claude_read_output(
            read_evidence.get("content"), external_truncated=external_truncated,
        )
        full_file = plan.meta.get("requires_full_file") is True
    if append:
        call, err = _compile_append(path, payload, parsed)
        if err is not None and not cli:
            err = f"Cannot safely append: {err}"
    elif kind == "edit_full_file":
        if parsed.truncated:
            err = (f"Cannot apply multi-edit to {path}: file Read was truncated and could not be completed. "
                   "Use single-target edit_file(Path, Target, Replacement) calls instead of Edits.")
            return None, _error_result(call_id, err)
        spans = []
        for edit in args["Edits"]:
            located = _locate_chunk_in_window(parsed, edit["Target"], None, None, allow_multiple=True, full_file=True)
            if isinstance(located, str):
                return None, _error_result(call_id, located)
            spans.extend((lo, hi, edit["Replacement"]) for lo, hi in located)
        call, err = _compile_window_edit(path, parsed, spans)
    else:
        if mode != "cached":
            if parsed.truncated:
                return None, _error_result(call_id, f"Cannot apply line-scoped edit to {path}: Read window was truncated.")
            if parsed.no_text:
                return None, _error_result(call_id, "Read returned no readable text for line-scoped edit.")
            if not parsed.used_numbered_format and not parsed.empty_file:
                if drift_guard is not None:
                    drift_guard.trip_runtime_halt(
                        "read_output_format_changed", "parser:claude_read",
                        "Non-empty Read output no longer matches expected '<line>→<text>' format; "
                        "halting to avoid mis-indexed edits.",
                    )
                return None, _error_result(call_id, "Unrecognized Read line-number format; halted safely without editing.")
        if kind == "edit_line_scoped":
            call, err = _compile_single_line_edit(
                path, parsed, args["TargetContent"], args["ReplacementContent"],
                plan.meta.get("start_line"), plan.meta.get("end_line"), allow_multiple=plan.meta.get("allow_multiple") is True,
            )
        else:
            call, err = _compile_multi_line_edit(path, parsed, args.get("ReplacementChunks") or [], full_file=full_file)
    return (call, None) if call is not None or mode == "cached" else (None, _error_result(call_id, err or "Line-scoped edit failed."))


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
class _TurnProgress:
    page_turns: list[dict[str, str]] = field(default_factory=list)
    page_messages: list[dict[str, Any]] = field(default_factory=list)
    accumulators: dict[str, _ReadAccumulator] = field(default_factory=dict)
    first_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    first_truncated: dict[str, bool] = field(default_factory=dict)
    final_ids: dict[str, str] = field(default_factory=dict)
    final_message: dict[str, Any] | None = None
    last_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_truncated: dict[str, bool] = field(default_factory=dict)
    last_wildcard: bool = False
    resolved: dict[str, dict[str, Any]] = field(default_factory=dict)

    def _ids(self):
        for page in self.page_turns:
            yield from page
        yield from self.final_ids

    def _to_json(self, final_prefix: str) -> dict[str, Any]:
        return {
            "pt": [dict(t) for t in self.page_turns], "pm": deepcopy(self.page_messages),
            "pa": {k: v._to_json() for k, v in self.accumulators.items()},
            "cr": deepcopy(self.first_results), "ct": dict(self.first_truncated),
            final_prefix + "o": dict(self.final_ids), final_prefix + "m": deepcopy(self.final_message),
            "rr": deepcopy(self.last_results), "rt": dict(self.last_truncated),
            "rw": self.last_wildcard, "res": deepcopy(self.resolved),
        }

    @classmethod
    def _from_json(cls, data: dict[str, Any], final_prefix: str) -> _TurnProgress | None:
        accumulators = {k: _ReadAccumulator._from_json(v) for k, v in _state_dict(data, "pa").items()}
        if any(acc is None for acc in accumulators.values()):
            return None
        raw_pages, raw_messages = data.get("pt"), data.get("pm")
        pages = [dict(t) for t in raw_pages if isinstance(t, dict)] if isinstance(raw_pages, list) else []
        messages = deepcopy(raw_messages) if isinstance(raw_messages, list) else []
        if len(pages) != len(messages) or any(
            not set(page.values()) <= accumulators.keys() or _message_calls(message, page) is None
            for page, message in zip(pages, messages)
        ):
            return None
        final_ids = _state_dict(data, final_prefix + "o")
        final_message = data.get(final_prefix + "m")
        if final_message is not None and _message_calls(final_message, final_ids) is None:
            return None
        return cls(
            page_turns=pages, page_messages=messages, accumulators=accumulators,
            first_results=deepcopy(_state_dict(data, "cr")),
            first_truncated={k: bool(v) for k, v in _state_dict(data, "ct").items()},
            final_ids=dict(final_ids), final_message=deepcopy(final_message),
            last_results=deepcopy(_state_dict(data, "rr")),
            last_truncated={k: bool(v) for k, v in _state_dict(data, "rt").items()},
            last_wildcard=bool(data.get("rw")), resolved=deepcopy(_state_dict(data, "res")),
        )


def _state_dict(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _message_calls(message: Any, ids: Mapping[str, Any]) -> dict[str, DirectCall] | None:
    blocks = message.get("content") if isinstance(message, dict) else None
    if not isinstance(blocks, list) or len(blocks) != len(ids):
        return None
    calls = {}
    for block in blocks:
        if (not isinstance(block, dict) or block.get("type") != "tool_use"
                or not isinstance(block.get("id"), str) or block["id"] not in ids
                or not isinstance(block.get("name"), str) or not isinstance(block.get("input"), dict)):
            return None
        calls[block["id"]] = DirectCall(block["name"], block["input"])
    return calls if calls.keys() == ids.keys() else None


@dataclass
class _RecoverySeed:
    records: dict[str, tuple[OptimisticCallRecord, str]]
    read_message: dict[str, Any]
    edit_errors: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class _PendingTurn:
    turn_key: str
    model: str
    read_ids: dict[str, str]
    read_calls: dict[str, DirectCall]
    plans: dict[str, ContinuationPlan] = field(default_factory=dict)
    recovery: _RecoverySeed | None = None
    progress: _TurnProgress = field(default_factory=_TurnProgress)
    created_wall: float = field(default_factory=time.time)
    created_at: float = field(default_factory=time.monotonic)

    def _ids(self):
        if self.recovery is not None:
            yield from self.recovery.records
        yield from self.read_ids
        yield from self.progress._ids()

    def _to_json(self) -> dict[str, Any]:
        rec = self.recovery
        if rec is None:
            seed = {"pl": {k: _plan_to_json(v) for k, v in self.plans.items()},
                    "s1o": dict(self.read_ids),
                    "s1c": {k: _direct_call_to_json(v) for k, v in self.read_calls.items()}}
        else:
            seed = {"rec": {oid: [opt._to_json(), kind] for oid, (opt, kind) in rec.records.items()},
                    "r1o": dict(self.read_ids), "r1m": deepcopy(rec.read_message),
                    "ee": deepcopy(rec.edit_errors)}
        return {"tk": self.turn_key, "m": self.model, **seed,
                **self.progress._to_json("s2" if rec is None else "r2"), "ts": self.created_wall}

    @classmethod
    def _from_json(cls, data: Any, *, recovery: bool) -> _PendingTurn | None:
        if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("tk", "m")):
            return None
        read_ids = _state_dict(data, "r1o" if recovery else "s1o")
        progress = _TurnProgress._from_json(data, "r2" if recovery else "s2")
        if not read_ids or progress is None or not all(isinstance(v, str) for v in read_ids.values()):
            return None
        plans = {}
        seed = None
        if recovery:
            records = {}
            for oid, pair in _state_dict(data, "rec").items():
                if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[1], str):
                    return None
                opt = OptimisticCallRecord._from_json(pair[0])
                if opt is None:
                    return None
                records[oid] = (opt, pair[1])
            message = deepcopy(data.get("r1m"))
            read_calls = _message_calls(message, read_ids)
            if read_calls is None or not set(read_ids.values()) <= records.keys():
                return None
            seed = _RecoverySeed(records, message, deepcopy(_state_dict(data, "ee")))
        else:
            plans = {oid: _plan_from_json(plan) for oid, plan in _state_dict(data, "pl").items()}
            read_calls = {sid: _direct_call_from_json(call) for sid, call in _state_dict(data, "s1c").items()}
            if (not set(read_ids.values()) <= plans.keys() or not read_ids.keys() <= read_calls.keys()
                    or None in plans.values() or None in read_calls.values()):
                return None
        created_wall = float(data.get("ts") or time.time())
        return cls(data["tk"], data["m"], dict(read_ids), read_calls, plans, seed, progress,
                   created_wall, _wall_to_monotonic(created_wall))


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


def tool_start(index: int, call_id: str, name: str) -> tuple[str, dict[str, Any]]:
    """Build the empty-input header for an Anthropic tool block."""
    return ("content_block_start", {"type": "content_block_start", "index": index,
            "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}}})


def tool_events(index: int, call_id: str, call: DirectCall, chunk_size: int, *,
                already_started: bool = False) -> list[tuple[str, dict[str, Any]]]:
    """Build a tool's JSON deltas and stop, optionally omitting its emitted header."""
    encoded = json.dumps(call.input, ensure_ascii=False, separators=(",", ":"))
    events = [] if already_started else [tool_start(index, call_id, call.name)]
    events.extend(
        ("content_block_delta", {"type": "content_block_delta", "index": index,
         "delta": {"type": "input_json_delta", "partial_json": encoded[off:off + chunk_size]}})
        for off in range(0, len(encoded), chunk_size)
    )
    events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    return events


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
            events.extend(tool_events(idx, block["id"], DirectCall(block["name"], block.get("input", {})), json_chunk_size))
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
    """Encode named Anthropic events as compact UTF-8 SSE frames."""
    return b"".join(SseFramer.encode(SseEvent(event=name, data=json.dumps(obj, ensure_ascii=False, separators=(",", ":"))))
                    for name, obj in events)


# ── Continuation Engine ─────────────────────────────────────────────────────


@dataclass
class InterceptDecision:
    """Returned when a micro-loop turn is handled locally without calling upstream."""

    synthetic_message: dict[str, Any]
    sse_events: list[tuple[str, dict[str, Any]]]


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


def _recovery_is_append(opt: OptimisticCallRecord) -> bool:
    return opt.orig_name == "write_to_file" and opt.orig_input.get("Append") is True


def _synthesize_recovery(oid: str, opt: OptimisticCallRecord, kind: str, read_result: dict[str, Any],
                         truncated: bool, parsed: ParsedReadOutput | None,
                         drift_guard: DriftGuard | None) -> tuple[DirectCall | None, dict[str, Any] | None]:
    if read_result.get("is_error"):
        return None, {**deepcopy(read_result), "tool_use_id": oid}
    orig = opt.orig_input
    path = opt.emitted_call.input["file_path"]
    is_append = _recovery_is_append(opt)
    if kind == "unread_file" and _recovery_bounds(orig) is None and not is_append:
        return opt.emitted_call, None
    if parsed is None:
        parsed = parse_claude_read_output(read_result.get("content"), external_truncated=truncated)
    if is_append:
        call, err = _compile_append(path, orig["CodeContent"], parsed)
        if call is not None and call != opt.emitted_call:
            call, err = None, "File changed since the cached Read; retry the append."
    elif parsed.truncated or parsed.no_text:
        call, err = None, "Cannot recover edit: Read was truncated or returned no text."
    elif not parsed.used_numbered_format and not parsed.empty_file:
        if drift_guard is not None:
            drift_guard.trip_runtime_halt("read_output_format_changed", "parser:claude_read",
                                          "Unrecognized Read output format during scoped-edit recovery.")
        call, err = None, "Unrecognized Read format; halted."
    elif opt.orig_name == "multi_replace_file_content":
        call, err = _compile_multi_line_edit(path, parsed, orig["ReplacementChunks"],
                                             full_file="limit" not in _recovery_read_call(opt).input)
    else:
        call, err = _compile_single_line_edit(path, parsed, orig["TargetContent"], orig["ReplacementContent"],
                                              orig.get("StartLine"), orig.get("EndLine"),
                                              allow_multiple=orig.get("AllowMultiple") is True)
    return (call, None) if call is not None else (None, _error_result(oid, err or "Could not disambiguate edit."))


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


@dataclass(frozen=True)
class _MatchedReply:
    prior: Any
    results: dict[str, dict[str, Any]]
    interrupted: bool
    trunc_paths: frozenset[str]
    wildcard: bool

    def _matches(self, ids: Mapping[str, Any], calls: dict[str, DirectCall] | None) -> bool:
        return calls is not None and ids.keys() <= self.results.keys() and _matches_emitted_calls(self.prior, calls)

    def _truncated(self, path: Any) -> bool:
        return _is_path_externally_truncated(path, self.trunc_paths, self.wildcard)

    def _same_read(self, progress: _TurnProgress, truncated: dict[str, bool]) -> bool:
        return (bool(progress.last_results) and _same_read_results(self.results, progress.last_results)
                and truncated == progress.last_truncated and self.wildcard == progress.last_wildcard)


class ContinuationEngine:
    """Thread-safe manager for planned 2-step loops, optimistic recoveries, and LRU fold store."""

    def __init__(
        self,
        *,
        max_pending: int = 128,
        max_folded: int = 512,
        pending_ttl_s: float = 1800.0,
        state_path: str | Path | None = None,
        writer_factory: Callable[[Path, Callable[[], Any]], CoalescedWriter] | None = None,
    ) -> None:
        self._lock = RLock()
        self._max_pending = max(1, max_pending)
        self._max_folded = max(1, max_folded)
        self._pending_ttl_s = pending_ttl_s
        self._state_path = Path(state_path) if state_path else None

        # Ordered planned and recovery partitions, each with its own synthetic-ID index.
        self._turns: dict[str, tuple[OrderedDict[str, _PendingTurn], dict[str, list[str]]]] = {
            field: (OrderedDict(), {}) for field in ("pending", "recoveries")
        }

        # Optimistic Tier-1 Edit candidates eligible for on-demand Tier-3 upgrade
        # Keyed by call_id -> bounded list (disambiguated by emitted_call to avoid cross-session collisions)
        self._optimistic: OrderedDict[str, list[OptimisticCallRecord]] = OrderedDict()

        # Bounded LRU completed fold table (planned + recovery)
        self._folded: OrderedDict[str, FoldedTurnRecord] = OrderedDict()
        # Bounded LRU metadata partitions (fanout & call origins share one LRU helper)
        self._fanout_meta: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._call_origins: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._meta_partitions: dict[str, OrderedDict[str, dict[str, Any]]] = {
            "fanout": self._fanout_meta,
            "origins": self._call_origins,
        }
        # Cached anchor_id -> [FoldedTurnRecord] invalidated on fold mutations/evictions.
        self._anchor_index_cache: dict[str, list[FoldedTurnRecord]] | None = None

        self._state_version = 0
        self._writer: CoalescedWriter | None = None
        if (path := self._state_path) is not None:
            self._load_state()
            self._writer = (writer_factory(path, self.state_snapshot) if writer_factory is not None else
                            CoalescedWriter(lambda _version, data: _write_json_snapshot_atomic(path, data),
                                            snapshot=self.state_snapshot, sync_mode=True))

    def state_snapshot(self) -> dict[str, Any]:
        """Versioned persistence snapshot of folds, fanout/origin metadata, and in-flight continuations."""
        with self._lock:
            self._evict_expired_locked()
            return {
                "v": 3,
                "folded": {k: v.to_json() for k, v in self._folded.items()},
                "fanout": deepcopy(dict(self._fanout_meta)),
                "origins": deepcopy(dict(self._call_origins)),
                **{field: [v._to_json() for v in records.values()] for field, (records, _) in self._turns.items()},
                "optimistic": [
                    rec._to_json()
                    for recs in self._optimistic.values()
                    for rec in recs
                ],
            }

    def start(self) -> bool:
        """Start background persistence (no-op with standalone synchronous persistence)."""
        with self._lock:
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
        for _, index in self._turns.values():
            occupied.update(index)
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

    def _keep_turn_locked(self, turn: _PendingTurn) -> None:
        records, index = self._turns["recoveries" if turn.recovery is not None else "pending"]
        key = turn.turn_key
        self._drop_turn_locked(records, index, key)
        records[key] = turn
        for sid in turn._ids():
            self._index_add(index, sid, key)
        if len(records) > self._max_pending:
            self._drop_turn_locked(records, index, next(iter(records)))

    def _drop_turn_locked(self, records, index, key: str) -> None:
        turn = records.pop(key, None)
        if turn is not None:
            for sid in turn._ids():
                self._index_remove(index, sid, key)

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        for records, index in self._turns.values():
            for key in [k for k, v in records.items() if (now - v.created_at) > self._pending_ttl_s]:
                self._drop_turn_locked(records, index, key)
        for cid in list(self._optimistic):
            kept = [r for r in self._optimistic[cid] if (now - r.created_at) <= self._pending_ttl_s]
            if kept:
                self._optimistic[cid] = kept
            else:
                self._optimistic.pop(cid, None)

    def _save_state_locked(self) -> None:
        if self._writer is not None:
            self._state_version += 1
            self._writer.mark_dirty(self._state_version)
            if (error := self._writer.last_error) and not self._writer.stats()["running"]:
                _LOGGER.warning("Continuation fold state write failed: %s", error)

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            doc = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(doc, dict) or doc.get("v") not in (1, 2, 3):
            return
        for k, raw in (doc.get("folded") or {}).items():
            rec = FoldedTurnRecord.from_json(raw)
            if rec is not None:
                self._folded[k] = rec
        self._anchor_index_cache = None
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
        for field in self._turns:
            for raw in doc.get(field) or ():
                item = _PendingTurn._from_json(raw, recovery=field == "recoveries")
                if item is not None and (now_wall - item.created_wall) <= self._pending_ttl_s:
                    self._keep_turn_locked(item)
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

    def remember_meta(self, partition: str, key: str, orig_name: str, orig_input: dict[str, Any]) -> None:
        """Record one LRU-bounded ``orig_name``/``orig_input`` entry in ``partition`` (``fanout`` or ``origins``)."""
        store = self._meta_partitions[partition]
        with self._lock:
            store[key] = {"orig_name": orig_name, "orig_input": deepcopy(orig_input)}
            store.move_to_end(key)
            while len(store) > self._max_folded:
                store.popitem(last=False)
            self._save_state_locked()

    def get_meta(self, partition: str, keys: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
        """Return a deep-copied snapshot of ``partition``, optionally filtered to ``keys``."""
        store = self._meta_partitions[partition]
        with self._lock:
            if keys is None:
                return deepcopy(dict(store))
            return {k: deepcopy(store[k]) for k in keys if k in store}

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
            pending, index = self._turns["pending"]
            new_calls = {sid: plans[oid].step1 for sid, oid in s1_to_orig.items()}
            existing_key = next((key for key in index.get(next(iter(new_calls)), ())
                                 if pending[key].read_calls.keys() == new_calls.keys()
                                 and all(pending[key].read_calls[sid].name == call.name
                                         and _same_json_value(pending[key].read_calls[sid].input, call.input)
                                         for sid, call in new_calls.items())), None)
            turn_key = existing_key if existing_key is not None else base_key
            if existing_key is not None:
                existing = pending[existing_key]
                if (existing.model == model and existing.read_ids == s1_to_orig
                        and existing.plans.keys() == plans.keys()
                        and all(_same_json_value(_plan_to_json(existing.plans[oid]), _plan_to_json(plan))
                                for oid, plan in plans.items())):
                    return orig_to_s1
            else:
                k = 2
                while turn_key in pending:
                    turn_key = f"{base_key}#{k}"
                    k += 1
            self._keep_turn_locked(_PendingTurn(
                turn_key, model, s1_to_orig, deepcopy(new_calls), plans=deepcopy(plans),
            ))
            self._save_state_locked()
        return orig_to_s1

    def _finish_turn_locked(self, turn: _PendingTurn, *, fold: bool = True) -> None:
        recovery = turn.recovery
        key = turn.turn_key
        if fold:
            progress = turn.progress
            anchors = ((oid, oid, opt) for oid, (opt, _) in recovery.records.items()) if recovery else (
                (sid, oid, turn.plans[oid]) for sid, oid in turn.read_ids.items()
            )
            self._folded[key] = FoldedTurnRecord(
                mode="recovery" if recovery else "planned",
                anchor_to_backend_call={
                    sid: {"type": "tool_use", "id": oid, "name": op.orig_name, "input": deepcopy(op.orig_input)}
                    for sid, oid, op in anchors
                },
                read_to_orig=dict(turn.read_ids) if recovery else {},
                page_turns=deepcopy(progress.page_turns), final_to_orig=dict(progress.final_ids),
                short_circuit_results=deepcopy(progress.resolved),
            )
            self._folded.move_to_end(key)
            while len(self._folded) > self._max_folded:
                self._folded.popitem(last=False)
            self._anchor_index_cache = None
        records, index = self._turns["recoveries" if recovery is not None else "pending"]
        self._drop_turn_locked(records, index, key)
        self._save_state_locked()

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

            reply = _MatchedReply(prior, results_by_id, has_user_interrupt_text, trunc_paths, trunc_wildcard)
            for records, index in self._turns.values():
                keys = dict.fromkeys(key for cid in results_by_id for key in index.get(cid, ()))
                for key in keys:
                    if key in records:
                        handled, decision = self._advance_turn_locked(records[key], reply, request, drift_guard)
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
            recoveries, _ = self._turns["recoveries"]
            if turn_key in recoveries or turn_key in self._folded:
                k = 2
                while f"{base_key}#{k}" in recoveries or f"{base_key}#{k}" in self._folded:
                    k += 1
                turn_key = f"{base_key}#{k}"
            model = str(request.get("model") or next(iter(recoverable.values()))[0].model)
            read_message = build_synthetic_step2_message(model, read_calls)
            self._keep_turn_locked(_PendingTurn(
                turn_key, model, read_to_orig, dict(read_calls),
                recovery=_RecoverySeed(recoverable, read_message,
                                       {oid: deepcopy(results_by_id[oid]) for oid in recoverable}),
            ))
            self._save_state_locked()
            return _replay_message(read_message)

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

    def _reset_turn_locked(self, turn: _PendingTurn, index: dict[str, list[str]]) -> None:
        for sid in turn.progress._ids():
            self._index_remove(index, sid, turn.turn_key)
        turn.progress = _TurnProgress()

    def _advance_turn_locked(
        self, turn: _PendingTurn, reply: _MatchedReply, request: dict[str, Any],
        drift_guard: DriftGuard | None,
    ) -> tuple[bool, InterceptDecision | None]:
        """Match and consume a Read, page, or final reply under the engine lock."""
        progress, recovery = turn.progress, turn.recovery
        _, index = self._turns["recoveries" if recovery is not None else "pending"]
        seen = reply.results.keys()
        first = reply._matches(turn.read_ids, turn.read_calls)
        first_truncated = {sid: reply._truncated(turn.read_calls[sid].input.get("file_path")) for sid in turn.read_ids}
        final = progress.final_message
        pages = progress.page_messages
        if final is not None and reply._matches(progress.final_ids, _message_calls(final, progress.final_ids)):
            self._finish_turn_locked(turn)
            return True, None

        if recovery is not None and self._matches_recovery_seed(turn, reply):
            return True, _replay_message(recovery.read_message)

        outstanding = progress.final_ids if final is not None else progress.page_turns[-1] if pages else {}
        if outstanding and not (outstanding.keys() & seen) and not reply.interrupted:
            # Only the immediately preceding Read can replay the outstanding message.
            replay = final if final is not None else pages[-1]
            preceding_page = -1 if final is not None and pages else -2 if len(pages) > 1 else None
            if preceding_page is not None:
                ids = progress.page_turns[preceding_page]
                if reply._matches(ids, _message_calls(pages[preceding_page], ids)):
                    trunc = {pid: reply._truncated(progress.accumulators[oid].path) for pid, oid in ids.items()}
                    if reply._same_read(progress, trunc):
                        return True, _replay_message(replay)
                    self._reset_turn_locked(turn, index)
                    self._save_state_locked()
                    return True, None
            if first:
                if preceding_page is None and reply._same_read(progress, first_truncated):
                    return True, _replay_message(replay)
                if final is not None or preceding_page is None or any(
                    not _same_json_value(reply.results[sid], progress.first_results.get(oid))
                    or first_truncated[sid] != progress.first_truncated.get(oid)
                    for sid, oid in turn.read_ids.items()
                ):
                    self._reset_turn_locked(turn, index)
                    progress = turn.progress
                else:
                    return False, None

        if progress.final_message is not None:
            return False, None
        if progress.page_messages:
            ids = progress.page_turns[-1]
            if not reply._matches(ids, _message_calls(progress.page_messages[-1], ids)):
                return False, None
            truncated = {pid: reply._truncated(progress.accumulators[oid].path) for pid, oid in ids.items()}
        elif first:
            ids, truncated = turn.read_ids, first_truncated
        else:
            return False, None

        if reply.interrupted:
            error = "Recovery interrupted by user." if recovery else "Operation interrupted by user before completion."
            for oid in turn.read_ids.values():
                progress.resolved.setdefault(oid, _error_result(oid, error))
            progress.final_ids.clear()
            progress.final_message = None
            self._finish_turn_locked(turn)
            return True, None

        for sid, oid in ids.items():
            result = reply.results[sid]
            if progress.page_turns:
                acc = progress.accumulators[oid]
                if acc._feed_page(result, external_truncated=truncated[sid], external_wildcard=reply.wildcard,
                                  expected_offset=acc.last_line + 1) == "error":
                    fallback = ("Cannot recover edit: Read was truncated or returned no text." if recovery else
                                f"Cannot complete paginated Read for {acc.path}: output was truncated or malformed.")
                    progress.resolved[oid] = ({**deepcopy(result), "tool_use_id": oid} if result.get("is_error") else
                                              _error_result(oid, acc.error or fallback))
                    acc.done = True
            else:
                progress.first_results[oid] = deepcopy(result)
                progress.first_truncated[oid] = truncated[sid]
                self._seed_read(turn, sid, oid, result, truncated[sid], reply.wildcard)
        progress.last_results = {sid: deepcopy(reply.results[sid]) for sid in ids}
        progress.last_truncated, progress.last_wildcard = truncated, reply.wildcard
        model = str(request.get("model") or turn.model or "assistant")
        return True, self._emit_next_locked(turn, index, model, drift_guard)

    @staticmethod
    def _matches_recovery_seed(turn: _PendingTurn, reply: _MatchedReply) -> bool:
        from .dynamic_tier import classify_recoverable_edit_error

        rec = turn.recovery
        if rec is None or reply.interrupted or (turn.read_ids.keys() | turn.progress.final_ids.keys()) & reply.results.keys():
            return False
        return reply._matches(rec.records, {oid: opt.emitted_call for oid, (opt, _) in rec.records.items()}) and (
            _same_read_results(reply.results, rec.edit_errors) if rec.edit_errors else
            all(classify_recoverable_edit_error(reply.results[oid]) == kind for oid, (_, kind) in rec.records.items())
        )

    def _seed_read(self, turn: _PendingTurn, sid: str, oid: str, result: dict[str, Any],
                   truncated: bool, wildcard: bool) -> None:
        if result.get("is_error"):
            return
        if turn.recovery is None:
            if not self._plan_supports_pagination(turn.plans[oid]):
                return
        else:
            opt, kind = turn.recovery.records[oid]
            if kind == "unread_file" and _recovery_bounds(opt.orig_input) is None and not _recovery_is_append(opt):
                return
        args = turn.read_calls[sid].input
        offset = args.get("offset") if type(args.get("offset")) is int else 1
        limit = args.get("limit")
        acc = _ReadAccumulator(path=str(args.get("file_path") or ""),
                               target_end=offset + limit - 1 if type(limit) is int else None)
        status = acc._feed_page(result, external_truncated=truncated, external_wildcard=wildcard, expected_offset=offset)
        if status == "need_page" or (status == "done" and acc.lines):
            turn.progress.accumulators[oid] = acc
        elif acc.error:
            turn.progress.resolved[oid] = _error_result(oid, acc.error)

    def _emit_next_locked(self, turn: _PendingTurn, index: dict[str, list[str]], model: str,
                          drift_guard: DriftGuard | None) -> InterceptDecision | None:
        p = turn.progress
        orig_ids = [oid for oid in turn.read_ids.values() if oid not in p.resolved]
        page_calls = {}
        for oid in orig_ids:
            acc = p.accumulators.get(oid)
            if acc is not None and not acc.done:
                page_calls[oid] = acc._next_read_call()
        if page_calls:
            ids, message = self._emit_calls_locked(turn, index, model, page_calls, f"p{len(p.page_turns) + 1}")
            p.page_turns.append(ids)
            p.page_messages.append(message)
        else:
            calls = {}
            for oid in orig_ids:
                result = p.first_results[oid]
                truncated = p.first_truncated.get(oid, False)
                acc = p.accumulators.get(oid)
                parsed = acc._to_parsed() if acc is not None and acc.done and acc.lines else None
                if turn.recovery is None:
                    call, error = synthesize_step2(oid, turn.plans[oid], result, drift_guard=drift_guard,
                                                  external_truncated=truncated, parsed_override=parsed)
                else:
                    opt, kind = turn.recovery.records[oid]
                    call, error = _synthesize_recovery(oid, opt, kind, result, truncated, parsed, drift_guard)
                if call is not None:
                    calls[oid] = call
                else:
                    p.resolved[oid] = error or _error_result(oid, "Step 1 failed.")
            if drift_guard is not None and drift_guard.is_halted:
                self._finish_turn_locked(turn, fold=False)
                return None
            if not calls:
                self._finish_turn_locked(turn)
                return None
            p.final_ids, message = self._emit_calls_locked(turn, index, model, calls, "r2" if turn.recovery else "s2")
            p.final_message = message
        self._save_state_locked()
        return _replay_message(message)

    def _emit_calls_locked(self, turn: _PendingTurn, index: dict[str, list[str]], model: str,
                           calls: dict[str, DirectCall], suffix: str) -> tuple[dict[str, str], dict[str, Any]]:
        ids, emitted = {}, []
        occupied = self._occupied_ids_locked()
        for oid, call in calls.items():
            sid = _unique_synth_id(oid, suffix, occupied)
            occupied.add(sid)
            ids[sid] = oid
            self._index_add(index, sid, turn.turn_key)
            emitted.append((sid, call))
        return ids, build_synthetic_step2_message(model, emitted)

    def _anchor_index_snapshot(self) -> dict[str, list[FoldedTurnRecord]] | None:
        with self._lock:
            if not self._folded:
                return None
            if self._anchor_index_cache is None:
                index: dict[str, list[FoldedTurnRecord]] = {}
                for rec in self._folded.values():
                    for aid in rec.anchor_to_backend_call:
                        index.setdefault(aid, []).append(rec)
                self._anchor_index_cache = index
            return self._anchor_index_cache

    def _fold_history_owned(self, src: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fold completed continuation/recovery detours on an already-owned message list."""
        anchor_index = self._anchor_index_snapshot()
        if not anchor_index:
            return src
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

    def fold_history(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Idempotently collapse all completed planned (4+/2) & recovery (6+/2) detours."""
        return self._fold_history_owned(deepcopy(messages))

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
