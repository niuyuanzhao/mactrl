"""Dynamic tool-tier escalation & downgrade engine.

Eliminates crude static Tier-1 vs Tier-3 locking in BOTH directions:

1. **Dynamic Downgrade (Tier 3 -> Tier 1, zero extra micro-loop)**:
   - ``RecentReadIndex`` scans ``messages[]`` in O(n) on each outbound request,
     recording the latest untruncated native ``Read`` window per canonical file
     path, and conservatively invalidating entries whenever a later ``Edit``,
     ``Write``, or potentially mutating ``Bash`` command occurs.
   - When an upstream call requests a line-scoped edit or ``write_to_file(Append=True)``
     and the exact required lines / full file are ALREADY valid in ``RecentReadIndex``,
     we synthesize the disambiguated native ``Edit`` / ``Write`` directly on Turn k —
     saving an entire frontend round-trip!

2. **Dynamic Optimistic Upgrade (Tier 1 -> Tier 3 on recoverable frontend error)**:
   - When an optimistic single-step ``Edit`` fails on the frontend with a
     recoverable Claude Code precondition error (``"File has not been read yet"``
     or ``"Found N matches ... replace_all is false"`` when line bounds were
     supplied), the proxy intercepts the error locally, runs ``Read`` -> retry
     disambiguated ``Edit`` without wasting an expensive backend model turn, and
     folds the recovery back into one clean success turn!
"""

from __future__ import annotations

from dataclasses import dataclass
import posixpath
import re
from typing import Any

from .continuation import (
    ParsedReadOutput,
    _extract_truncated_read_paths,
    _is_path_externally_truncated,
    _is_system_message,
    parse_claude_read_output,
)
from .tool_algebra import _extract_tool_result_text

# Conservative allowlist of read-only Bash command prefixes that cannot mutate files.
_READONLY_CMD_RE = re.compile(
    r"^\s*(?:ls|pwd|cat|head|tail|wc|grep|rg|find|fd|stat|file|which|echo|printf|"
    r"git\s+(?:status|log|diff|show|branch|rev-parse))\b"
)
_SHELL_MUTATION_OPERATORS = (">", ">>", "| tee", "&& rm", "; rm", "mv ", "cp ", "sed -i", "perl -i")

_UNREAD_ERROR_HINTS = (
    "file has not been read yet",
    "read it first before",
    "must be read before editing",
    "haven't read this file",
)


def _norm_path(path: Any) -> str | None:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    if posixpath.isabs(path):
        return posixpath.normpath(path)
    return path


def _bash_might_mutate_files(command: Any) -> bool:
    if not isinstance(command, str) or not command.strip():
        return True
    if any(op in command for op in _SHELL_MUTATION_OPERATORS):
        return True
    return _READONLY_CMD_RE.match(command) is None


@dataclass(frozen=True)
class CachedReadEntry:
    """Latest valid, un-invalidated Read result observed in conversation history."""

    path: str
    parsed: ParsedReadOutput
    is_full_file: bool
    start_line: int
    end_line: int


class RecentReadIndex:
    """Per-request index of clean, un-invalidated ``Read`` outputs from ``messages[]``."""

    def __init__(self, entries: dict[str, CachedReadEntry] | None = None) -> None:
        self._entries: dict[str, CachedReadEntry] = dict(entries or {})

    @classmethod
    def from_messages(cls, messages: list[dict[str, Any]] | None) -> RecentReadIndex:
        """Build a conservative read cache by walking native/projected ``messages[]`` in order."""
        if not isinstance(messages, list):
            return cls()

        # Map tool_use_id -> (kind, path_or_cmd, full_file_flag)
        pending_calls: dict[str, tuple[str, str | None, bool]] = {}
        entries: dict[str, CachedReadEntry] = {}

        for msg_idx, msg in enumerate(messages):
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                continue
            role = msg.get("role")
            if role == "assistant":
                turn_mutated_paths: set[str] = set()
                turn_mutated_all = False
                for block in msg["content"]:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    cid = block.get("id")
                    name = block.get("name")
                    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                    if not isinstance(cid, str) or not isinstance(name, str):
                        continue

                    if name == "Read":
                        p = _norm_path(inp.get("file_path"))
                        is_full = inp.get("offset") is None and inp.get("limit") is None and not inp.get("pages")
                        pending_calls[cid] = ("read", p, is_full)
                    elif name == "view_file":
                        p = _norm_path(inp.get("AbsolutePath"))
                        is_full = inp.get("StartLine") is None and inp.get("EndLine") is None and not inp.get("Pages")
                        pending_calls[cid] = ("read", p, is_full)
                    elif name == "read_file":
                        p = _norm_path(inp.get("Path"))
                        is_full = inp.get("StartLine") is None and inp.get("EndLine") is None
                        pending_calls[cid] = ("read", p, is_full)
                    elif name in ("Edit", "Write"):
                        p = _norm_path(inp.get("file_path"))
                        if p:
                            turn_mutated_paths.add(p)
                    elif name in ("replace_file_content", "multi_replace_file_content", "write_to_file"):
                        p = _norm_path(inp.get("TargetFile"))
                        if p:
                            turn_mutated_paths.add(p)
                    elif name in ("edit_file", "write_file"):
                        p = _norm_path(inp.get("Path"))
                        if p:
                            turn_mutated_paths.add(p)
                    elif name in ("Bash", "run_command"):
                        cmd = inp.get("command") if name == "Bash" else inp.get("CommandLine")
                        if _bash_might_mutate_files(cmd):
                            # Conservative: shell command could have modified any file on disk.
                            turn_mutated_all = True

                if turn_mutated_all:
                    entries.clear()
                    for pcid, (_, ppath, _) in list(pending_calls.items()):
                        pending_calls[pcid] = ("tainted", ppath, False)
                elif turn_mutated_paths:
                    for p in turn_mutated_paths:
                        entries.pop(p, None)
                    for pcid, (_, ppath, _) in list(pending_calls.items()):
                        if ppath in turn_mutated_paths:
                            pending_calls[pcid] = ("tainted", ppath, False)

            elif role == "user":
                attached_system: list[Any] = []
                prev_idx = msg_idx - 1
                while prev_idx >= 0 and _is_system_message(messages[prev_idx]):
                    attached_system.append(messages[prev_idx])
                    prev_idx -= 1
                attached_system.reverse()
                scan_idx = msg_idx + 1
                while scan_idx < len(messages):
                    nxt = messages[scan_idx]
                    if _is_system_message(nxt):
                        attached_system.append(nxt)
                        scan_idx += 1
                    elif (
                        isinstance(nxt, dict)
                        and nxt.get("role") == "user"
                        and isinstance(nxt.get("content"), list)
                        and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in nxt["content"])
                    ):
                        scan_idx += 1
                    else:
                        break
                trunc_paths, trunc_wildcard = _extract_truncated_read_paths(attached_system)
                for block in msg["content"]:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tid = block.get("tool_use_id")
                    if not isinstance(tid, str) or tid not in pending_calls:
                        continue
                    kind, path, is_full = pending_calls.pop(tid)
                    if not path:
                        continue
                    # A newer unreadable or tainted result must not leave a stale snapshot usable.
                    entries.pop(path, None)
                    if kind != "read":
                        continue
                    if block.get("is_error"):
                        continue
                    ext_trunc = _is_path_externally_truncated(path, trunc_paths, trunc_wildcard)
                    parsed = parse_claude_read_output(block.get("content"), external_truncated=ext_trunc)
                    if parsed.empty_file:
                        entries[path] = CachedReadEntry(
                            path=path, parsed=parsed, is_full_file=is_full, start_line=1, end_line=0
                        )
                    elif parsed.clean_window:
                        entries[path] = CachedReadEntry(
                            path=path,
                            parsed=parsed,
                            is_full_file=is_full and parsed.complete_file,
                            start_line=parsed.line_numbers[0],
                            end_line=parsed.line_numbers[-1],
                        )

        return cls(entries)

    def get_full_file(self, path: str) -> CachedReadEntry | None:
        norm = _norm_path(path)
        if not norm:
            return None
        entry = self._entries.get(norm)
        if entry is not None and entry.is_full_file:
            return entry
        return None

    def get_covering_range(self, path: str, start_line: int, end_line: int) -> CachedReadEntry | None:
        norm = _norm_path(path)
        if not norm:
            return None
        entry = self._entries.get(norm)
        if entry is None or not entry.parsed.clean_window:
            return None
        if entry.start_line <= start_line and end_line <= entry.end_line:
            return entry
        return None


def classify_recoverable_edit_error(result_block: dict[str, Any]) -> str | None:
    """Return 'unread_file' or 'ambiguous_match' if a failed native Edit can be auto-upgraded."""
    if not isinstance(result_block, dict) or not result_block.get("is_error"):
        return None
    low = _extract_tool_result_text(result_block.get("content")).casefold()
    if any(hint in low for hint in _UNREAD_ERROR_HINTS):
        return "unread_file"
    if ("matches" in low and "replace_all" in low) or (
        "not unique" in low and "edit" in low
    ) or ("found " in low and "matches of the string" in low):
        return "ambiguous_match"
    return None
