"""Attribute a tool call in a transcript to the interactive human prompt that caused it."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from mpcore.scoped_fs import open_scoped_regular as _open_regular

_MAX_FILE_BYTES = 4 * 1024 * 1024 * 1024
_FAST_TAIL_BYTES = 1 * 1024 * 1024
_DEFAULT_TAIL_BYTES = 16 * 1024 * 1024
_MAX_CHAIN = 512
_PRIOR_CONTEXT_CHARS = 600
_PASSTHROUGH_SYSTEM = frozenset({"turn_duration", "stop_hook_summary"})

_ALLOWED_ORIGIN_KINDS = frozenset({"human"})
_DENIED_ORIGIN_KINDS = frozenset({
    "task-notification",
    "task_notification",
    "cron",
    "session_cron",
    "hook",
    "system",
    "subagent",
    "agent",
    "workflow",
    "monitor",
    "notification",
    "background",
    "internal",
    "mcp",
})
_ALLOWED_INTERNAL_ATTACHMENT_TYPES = frozenset({
    "environment",
    "model",
    "auto_mode",
    "deferred_tools_delta",
    "deferred_tools_record",
    "agent_listing_delta",
    "mcp_instructions_delta",
    "skill_listing",
    "invoked_skills",
    "total_tokens_reminder",
    "session_context",
    "date",
    "date_change",
    "remote_session_change",
    "prompt_snapshot",
    "hook_success",
    "task_reminder",
    "task_status",
    "thinking_drop",
    "plan_mode_exit",
    "instructions",
    "hook_additional_context",
})
_DENIED_PROMPT_SOURCES = frozenset({
    "sdk",
    "system",
    "cron",
    "hook",
    "peer",
    "task-notification",
    "task_notification",
    "notification",
    "background",
    "internal",
    "mcp",
    "subagent",
})
_DENIED_TURN_ORIGINS = _DENIED_PROMPT_SOURCES

_PRIOR_CODE_FENCE_RE = re.compile(r"```.*?```", re.S)
_PRIOR_PATH_RE = re.compile(
    r"(?:~|(?<![A-Za-z0-9]))/(?:Users|private|var|tmp|etc|opt|usr|System|Library|home|root|mnt|srv)"
    r"[^\s`\"'<>()\[\]{}]*"
)
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ToolUseAttribution:
    """The human prompt behind a tool call and the assistant text right before that prompt."""

    turn_uuid: str
    prompt: str
    prior_context: str


def _entry_str(record: dict[str, Any], key: str) -> str:
    raw = record.get(key)
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _origin_is_human(origin: Any) -> bool:
    """Validate an entry's origin field under HUMAN_INTERACTIVE_POLICY (fail-closed)."""
    if isinstance(origin, str):
        kind = origin.strip()
        return bool(kind) and kind not in _DENIED_ORIGIN_KINDS and kind in _ALLOWED_ORIGIN_KINDS
    if isinstance(origin, dict):
        raw_kind = origin.get("kind") if "kind" in origin else origin.get("type")
        if not isinstance(raw_kind, str) or isinstance(raw_kind, bool):
            return False
        kind = raw_kind.strip()
        return bool(kind) and kind not in _DENIED_ORIGIN_KINDS and kind in _ALLOWED_ORIGIN_KINDS
    return False


def _is_internal_attachment(record: dict[str, Any]) -> bool:
    if record.get("type") != "attachment":
        return False
    att = record.get("attachment")
    if not isinstance(att, dict):
        return False
    atype = att.get("type")
    return isinstance(atype, str) and atype in _ALLOWED_INTERNAL_ATTACHMENT_TYPES


def _is_pure_tool_result_user(record: dict[str, Any]) -> bool:
    if record.get("type") != "user":
        return False
    msg = record.get("message")
    if not isinstance(msg, dict):
        return False
    role = msg.get("role")
    if role is not None and role != "user":
        return False
    content = msg.get("content")
    if not isinstance(content, list) or not content:
        return False
    return all(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)


def _extract_plain_user_prompt(record: dict[str, Any]) -> str | None:
    msg = record.get("message")
    if not isinstance(msg, dict):
        return None
    role = msg.get("role")
    if role is not None and role != "user":
        return None
    content = msg.get("content")
    if isinstance(content, str):
        return content if content.strip() else None
    if isinstance(content, list):
        texts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                return None
            if block.get("type") != "text":
                return None
            val = block.get("text")
            if not isinstance(val, str) or isinstance(val, bool):
                return None
            texts.append(val)
        joined = "\n".join(texts)
        return joined if joined.strip() else None
    return None


def _sanitize_prior_context(text: str) -> str:
    cleaned = _PRIOR_CODE_FENCE_RE.sub(" ", text)
    cleaned = _PRIOR_PATH_RE.sub("[path]", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ""
    if len(cleaned) <= _PRIOR_CONTEXT_CHARS:
        return cleaned
    return cleaned[-_PRIOR_CONTEXT_CHARS:].lstrip()


def _prior_assistant_text(
    user: dict[str, Any], entries_by_uuid: dict[str, list[dict[str, Any]]],
) -> str:
    uid = _entry_str(user, "uuid")
    seen = {uid} if uid else set()
    current = user
    for _ in range(32):
        parent = _entry_str(current, "parentUuid")
        if not parent or parent in seen:
            return ""
        candidates = entries_by_uuid.get(parent)
        if not candidates or len(candidates) != 1:
            return ""
        node = candidates[0]
        seen.add(parent)
        if any(bool(node.get(flag)) for flag in ("isSidechain", "isMeta", "isCompactSummary")):
            return ""
        ntype = node.get("type")
        if ntype == "attachment":
            if _is_internal_attachment(node):
                current = node
                continue
            return ""
        if ntype == "system" and node.get("subtype") in _PASSTHROUGH_SYSTEM:
            current = node
            continue
        if ntype != "assistant":
            return ""
        msg = node.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        texts: list[str] = []
        if isinstance(content, str) and content.strip():
            texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    val = block.get("text")
                    if isinstance(val, str) and val.strip():
                        texts.append(val)
        if texts:
            return _sanitize_prior_context("\n".join(texts))
        current = node
    return ""


def _read_entries(path: Path | str, *, tail_bytes: int) -> tuple[list[dict[str, Any]] | None, bool]:
    try:
        fd = _open_regular(path)
    except (OSError, ValueError):
        return None, False
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FILE_BYTES:
                return None, False
            truncated = bool(tail_bytes > 0 and info.st_size > tail_bytes)
            if truncated:
                handle.seek(info.st_size - tail_bytes)
                raw = handle.read(tail_bytes + 1)
                nl = raw.find(b"\n")
                raw = raw[nl + 1:] if nl >= 0 else b""
            else:
                raw = handle.read(_MAX_FILE_BYTES + 1)
                if len(raw) > _MAX_FILE_BYTES:
                    return None, False
    except OSError:
        return None, False

    entries: list[dict[str, Any]] = []
    for raw_line in raw.splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries, truncated


def _attribute_entries(
    entries: list[dict[str, Any]],
    tool_use_id: str,
    *,
    session_id: str,
    prompt_id: str,
    tool_name: str,
) -> tuple[ToolUseAttribution | None, bool]:
    """Return ``(attribution, escalatable)`` over parsed entries under HUMAN_INTERACTIVE_POLICY."""
    entries_by_uuid: dict[str, list[dict[str, Any]]] = {}
    assistant_matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    non_assistant_matches = 0

    for entry in entries:
        uid = _entry_str(entry, "uuid")
        if uid:
            entries_by_uuid.setdefault(uid, []).append(entry)
        msg = entry.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            if block.get("id") != tool_use_id:
                continue
            role_ok = entry.get("type") == "assistant" and msg.get("role") in (None, "assistant")
            if role_ok:
                assistant_matches.append((entry, block))
            else:
                non_assistant_matches += 1

    if not assistant_matches:
        return None, non_assistant_matches == 0
    if len(assistant_matches) > 1 or non_assistant_matches > 0:
        return None, False

    caller, tool_block = assistant_matches[0]
    if tool_block.get("name") != tool_name:
        return None, False
    if any(bool(caller.get(flag)) for flag in (
        "isSidechain", "agentId", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly",
    )):
        return None, False

    assistant_uuid = _entry_str(caller, "uuid")
    if not assistant_uuid:
        return None, True
    if len(entries_by_uuid.get(assistant_uuid, ())) != 1:
        return None, False

    seen_uuids: set[str] = {assistant_uuid}
    seen_prompt_ids: set[str] = set()
    seen_session_ids: set[str] = set()
    for val, target in ((_entry_str(caller, "promptId"), seen_prompt_ids),
                        (_entry_str(caller, "sessionId"), seen_session_ids)):
        if val:
            target.add(val)

    expected_sid = session_id.strip() if isinstance(session_id, str) else ""
    if expected_sid and seen_session_ids and expected_sid not in seen_session_ids:
        return None, False

    current = caller
    user_entry: dict[str, Any] | None = None

    for _ in range(_MAX_CHAIN):
        parent_uuid = _entry_str(current, "parentUuid")
        if not parent_uuid:
            return None, True
        if parent_uuid in seen_uuids:
            return None, False
        candidates = entries_by_uuid.get(parent_uuid)
        if not candidates:
            return None, True
        if len(candidates) > 1:
            return None, False

        parent = candidates[0]
        seen_uuids.add(parent_uuid)
        p_sid = _entry_str(parent, "sessionId")
        if p_sid:
            seen_session_ids.add(p_sid)
        p_pid = _entry_str(parent, "promptId")
        if p_pid:
            seen_prompt_ids.add(p_pid)

        if any(bool(parent.get(flag)) for flag in (
            "isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly",
        )):
            return None, False

        ptype = parent.get("type")
        if ptype == "assistant":
            pmsg = parent.get("message")
            if isinstance(pmsg, dict) and pmsg.get("role") not in (None, "assistant"):
                return None, False
            current = parent
            continue
        if ptype == "attachment":
            if _is_internal_attachment(parent):
                current = parent
                continue
            return None, False
        if ptype == "user":
            if _is_pure_tool_result_user(parent):
                if parent.get("origin") is not None and not _origin_is_human(parent.get("origin")):
                    return None, False
                current = parent
                continue
            user_entry = parent
            break
        return None, False
    else:
        return None, False

    if user_entry is None:
        return None, False

    if len(seen_session_ids) > 1 or (expected_sid and seen_session_ids and expected_sid not in seen_session_ids):
        return None, False
    if expected_sid and not seen_session_ids:
        return None, False

    user_prompt_id = _entry_str(user_entry, "promptId")
    if not user_prompt_id or len(seen_prompt_ids) > 1:
        return None, False

    if bool(user_entry.get("agentId")):
        return None, False

    raw_prompt_src = user_entry.get("promptSource")
    if isinstance(raw_prompt_src, str) and raw_prompt_src.strip().lower() in _DENIED_PROMPT_SOURCES:
        return None, False
    raw_turn_origin = user_entry.get("turnOrigin")
    if isinstance(raw_turn_origin, str) and raw_turn_origin.strip().lower() in _DENIED_TURN_ORIGINS:
        return None, False

    if not _origin_is_human(user_entry.get("origin")):
        return None, False

    prompt_text = _extract_plain_user_prompt(user_entry)
    if prompt_text is None:
        return None, False

    expected_pid = prompt_id.strip() if isinstance(prompt_id, str) else ""
    if expected_pid and user_prompt_id != expected_pid:
        return None, False

    user_uuid = _entry_str(user_entry, "uuid")
    if not user_uuid:
        return None, False

    return ToolUseAttribution(user_uuid, prompt_text, _prior_assistant_text(user_entry, entries_by_uuid)), False


def locate_tool_use_prompt(
    path: Path | str, tool_use_id: str, *, session_id: str, prompt_id: str, tool_name: str,
) -> ToolUseAttribution | None:
    """Return the interactive human prompt behind one tool call, or None (fail-closed).

    Enforces HUMAN_INTERACTIVE_POLICY: exact unique assistant ``tool_use`` match, unique
    non-cyclic ``parentUuid`` chain through only assistant, allowlisted internal attachment,
    or pure ``tool_result`` user relays, terminating at a plain-text user entry with
    ``origin.kind == "human"``, no ``agentId`` or denied ``promptSource``/``turnOrigin``,
    consistent ``sessionId``, and exact non-empty ``promptId`` match.
    """
    if not isinstance(tool_use_id, str) or not tool_use_id.strip():
        return None
    if not isinstance(tool_name, str) or not tool_name.strip():
        return None

    for tail_bytes in (_FAST_TAIL_BYTES, _DEFAULT_TAIL_BYTES, 0):
        entries, truncated = _read_entries(path, tail_bytes=tail_bytes)
        if entries is None:
            return None
        result, escalatable = _attribute_entries(
            entries, tool_use_id, session_id=session_id, prompt_id=prompt_id, tool_name=tool_name,
        )
        if result is not None or not truncated or not escalatable:
            return result
    return None
