"""Protocol-boundary request and answer shaping for routed Anthropic Messages.

Every function is pure: it returns a new body (or the input object unchanged when
nothing applies) and never mutates its input. Tool IDs follow the documented Messages
patterns (client ``^[a-zA-Z0-9_-]+$``, server ``^srvtoolu_[a-zA-Z0-9_]+$``).
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from typing import Any

from mpcore.batch_queue import disjoint_groups

THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})
REASONING_EXTRACTION = "reasoning_extraction"
REASONING_REFUSAL_CODE = "claude_reasoning_refusal"
REQUEST_CLASS_HEADER = "x-claude-code-request-class"
HINT_HEADERS = frozenset({REQUEST_CLASS_HEADER, "x-claude-code-agent-type"})
SERVER_REVIEW_BETA = "dangerous-tool-use-2026-09-03"
SERVER_REVIEW_BETA_PREFIXES = ("dangerous-tool-use-", "auto-mode-classifier-", "evaluate-safeguards-", "subagent-review-")
_SKIP_CLIENT_HEADERS = frozenset({
    "host", "content-length", "connection", "accept-encoding", "x-ucp-expected-worker", "forwarded", "x-real-ip",
    "transfer-encoding", "keep-alive", "upgrade", "te", "trailer", "proxy-authorization", "proxy-connection",
})
_CREDENTIAL_HEADERS = frozenset({"authorization", "x-api-key", "api-key"})
_CLIENT_ID = re.compile(r"[a-zA-Z0-9_-]+\Z", re.ASCII)
_SERVER_ID = re.compile(r"srvtoolu_[a-zA-Z0-9_]+\Z", re.ASCII)
_CLIENT_PREFIX = "toolu_ucp_"
_SERVER_PREFIX = "srvtoolu_ucp_"
_SERVER_RESULTS = frozenset({
    "web_search_tool_result", "web_fetch_tool_result", "code_execution_tool_result",
    "bash_code_execution_tool_result", "text_editor_code_execution_tool_result", "tool_search_tool_result",
})
_SYSTEM_ROLES = frozenset({"system", "developer"})
_SYSTEM_REMINDER_ENVELOPE = re.compile(r"(<system-reminder>.*?</system-reminder>)", re.DOTALL | re.IGNORECASE)
_SYSTEM_REMINDER_OUTER_OPEN = re.compile(r"\A[ \t]*<system-reminder>[ \t]*\r?\n?", re.IGNORECASE)
_SYSTEM_REMINDER_OUTER_CLOSE = re.compile(r"\r?\n?[ \t]*</system-reminder>[ \t]*\Z", re.IGNORECASE)
_AGY_SYSTEM_MESSAGE_ENVELOPE = re.compile(r"\A<SYSTEM_MESSAGE>[\s\S]*</SYSTEM_MESSAGE>\Z")
_FALLBACK_AGY_SYSMSG_PREAMBLE = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
    "It is provided by the system as important information to pay attention to."
)
_MEDIA_TYPES = frozenset({"image", "document"})


def header_value(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive header lookup."""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value)
    return None


def copy_client_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Client headers safe to carry upstream: no hop-by-hop, forwarding or gateway hint headers."""
    return {
        str(k): str(v) for k, v in headers.items()
        if str(k).lower() not in _SKIP_CLIENT_HEADERS and str(k).lower() not in HINT_HEADERS
        and not str(k).lower().startswith("x-forwarded-")
    }


def headers_for_native_claude(headers: Mapping[str, str], *, channel: str) -> dict[str, str]:
    """Client headers for a native Claude upstream; console-key channels drop first-party CLI markers.

    Credentials from the client are always removed (the transport injects the upstream
    key). For channels other than OAuth ``claude``, ``user-agent: claude-cli/...`` becomes
    ``Anthropic/JS <sdk version>`` and ``claude-code-*`` beta tokens are dropped while every
    other beta (``context-1m-*``, ``interleaved-thinking-*``, ``effort-*``) is kept.
    """
    scrub = channel != "claude"
    sdk_version = header_value(headers, "x-stainless-package-version") or "0.128.0"
    out: dict[str, str] = {}
    for key, value in headers.items():
        lower = str(key).lower()
        if lower in _CREDENTIAL_HEADERS:
            continue
        if scrub and lower == "user-agent" and "claude-cli" in str(value).lower():
            out[key] = f"Anthropic/JS {sdk_version}"
            continue
        if scrub and lower == "anthropic-beta":
            kept = [tok.strip() for tok in str(value).split(",")
                    if tok.strip() and not tok.strip().lower().startswith("claude-code-")]
            if kept:
                out[key] = ",".join(kept)
            continue
        out[key] = value
    if header_value(out, "content-type") is None:
        out["Content-Type"] = "application/json"
    return out


_SAFEGUARD_REJECT_RE = re.compile(
    r"\bsafeguards\b|dangerous[-_]tool[-_]use|evaluate[-_]safeguards|auto[-_]mode[-_]classifier|subagent[-_]review",
    re.I,
)


def has_server_review(body: Mapping[str, Any], headers: Mapping[str, str]) -> bool:
    """Recognize the Messages server-review envelope (``dangerous-tool-use-*`` beta plus ``safeguards``)."""
    betas = {b.strip().lower() for b in (header_value(headers, "anthropic-beta") or "").split(",") if b.strip()}
    safeguards = body.get("safeguards")
    return (any(b.startswith("dangerous-tool-use-") for b in betas) and isinstance(safeguards, list)
            and any(isinstance(item, Mapping) and item.get("type") == "dangerous_tool_use" for item in safeguards))


def is_safeguard_rejection(failure: Any) -> bool:
    """True when an upstream rejected the server-review ``safeguards`` field or beta with HTTP 400."""
    if getattr(failure, "http_status", 0) != 400 or getattr(failure, "streamed_content", False):
        return False
    message = str(getattr(failure, "message", "") or "")
    if _SAFEGUARD_REJECT_RE.search(message):
        return True
    payload = getattr(failure, "payload", None)
    if isinstance(payload, Mapping):
        err = payload.get("error")
        if isinstance(err, Mapping) and _SAFEGUARD_REJECT_RE.search(str(err.get("message") or "")):
            return True
    return False


def strip_server_review(body: dict[str, Any], headers: dict[str, str]) -> tuple[dict[str, Any], dict[str, str], bool]:
    """Remove the Anthropic-only review envelope (``safeguards`` and review betas) for other upstreams."""
    body_changed = "safeguards" in body
    out_body = {k: v for k, v in body.items() if k != "safeguards"} if body_changed else body
    out_headers: dict[str, str] = {}
    header_changed = False
    for key, value in headers.items():
        if str(key).lower() == "anthropic-beta":
            tokens = [t.strip() for t in str(value).split(",") if t.strip()]
            kept = [t for t in tokens if not t.lower().startswith(SERVER_REVIEW_BETA_PREFIXES)]
            header_changed |= len(kept) != len(tokens)
            if kept:
                out_headers[key] = ",".join(kept)
            continue
        out_headers[key] = value
    return out_body, out_headers, body_changed or header_changed


# -- tool IDs ----------------------------------------------------------------------------
def _digest(identifier: str) -> str:
    return hashlib.sha256(identifier.encode("utf-8", "surrogatepass")).hexdigest()


def _client_digest(digest: str) -> str:
    return base64.urlsafe_b64encode(bytes.fromhex(digest)).decode("ascii").rstrip("=")


def _legacy_client_id(identifier: Any) -> Any:
    if isinstance(identifier, str) and re.fullmatch(r"toolu_ucp_[0-9a-f]{64}", identifier):
        return _CLIENT_PREFIX + _client_digest(identifier[len(_CLIENT_PREFIX):])
    return identifier


def _id_fields(body: Mapping[str, Any]) -> Iterator[tuple[dict[str, Any], str, bool]]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        for block in message["content"]:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "tool_use":
                field, server = "id", False
            elif kind == "tool_result":
                field, server = "tool_use_id", False
            elif kind == "server_tool_use":
                field, server = "id", True
            elif kind in _SERVER_RESULTS:
                field, server = "tool_use_id", True
            else:
                continue
            if isinstance(block.get(field), str):
                yield block, field, server


def repair_generated_tool_ids(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Re-encode over-long gateway-generated client tool IDs (both sides) to the 53-character form."""
    mapping = {}
    for block, field, server in _id_fields(body):
        if not server:
            replacement = _legacy_client_id(block[field])
            if replacement != block[field]:
                mapping[block[field]] = replacement
    if not mapping:
        return body, 0
    result = copy.deepcopy(body)
    for block, field, server in _id_fields(result):
        if not server and block[field] in mapping:
            block[field] = mapping[block[field]]
    return result, len(mapping)


def legal_tool_id(identifier: Any) -> Any:
    """Keep a legal client tool ID, otherwise map it deterministically into the client pattern."""
    repaired = _legacy_client_id(identifier)
    if repaired != identifier:
        return repaired
    if not isinstance(identifier, str) or _CLIENT_ID.fullmatch(identifier):
        return identifier
    return _CLIENT_PREFIX + _client_digest(_digest(identifier))


def normalize_tool_ids(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Map invalid tool IDs deterministically (order independent, collision free) before a strict upstream."""
    families: dict[str, set[bool]] = {}
    for block, field, server in _id_fields(body):
        families.setdefault(block[field], set()).add(server)

    def valid(value: str, servers: set[bool]) -> bool:
        return all((_SERVER_ID if server else _CLIENT_ID).fullmatch(value) for server in servers)

    invalid = sorted(value for value, servers in families.items() if not valid(value, servers))
    if not invalid:
        return body, 0
    occupied = set(families) - set(invalid)
    mapping: dict[str, str] = {}
    for value in invalid:
        server = True in families[value]
        digest = _digest(value)
        base = (_SERVER_PREFIX + digest) if server else (_CLIENT_PREFIX + _client_digest(digest))
        replacement, suffix = base, 0
        while replacement in occupied:
            suffix += 1
            replacement = f"{base}_{suffix}"
        occupied.add(replacement)
        mapping[value] = replacement
    result = copy.deepcopy(body)
    for block, field, _ in _id_fields(result):
        if block[field] in mapping:
            block[field] = mapping[block[field]]
    return result, len(mapping)


def tool_groups(messages: list[Any]) -> dict[int, int]:
    """Message index -> group id binding each tool_use to the messages carrying its tool_result."""
    owner: dict[str, int] = {}
    edges: list[tuple[int, int]] = []
    for index, message in enumerate(messages):
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, Mapping):
                continue
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                owner[block["id"]] = index
            elif block.get("type") == "tool_result":
                source = owner.get(block.get("tool_use_id"))
                if source is not None:
                    edges.append((source, index))
    return disjoint_groups(len(messages), edges)


# -- message shape -----------------------------------------------------------------------
def _is_system_msg(message: Any) -> bool:
    return isinstance(message, Mapping) and str(message.get("role", "")).lower() in _SYSTEM_ROLES


def _block_types(message: Any) -> set[str]:
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, list):
        return set()
    return {b.get("type") for b in content if isinstance(b, Mapping)}


def is_thinking_only_assistant(message: Any) -> bool:
    """An assistant message carrying only thinking blocks (the first half of a split turn)."""
    if not (isinstance(message, Mapping) and str(message.get("role", "")).lower() == "assistant"):
        return False
    kinds = _block_types(message)
    return bool(kinds) and kinds <= THINKING_BLOCK_TYPES


def merge_split_assistant_turns(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Join a thinking-only assistant message with the assistant message that follows it."""
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) < 2:
        return body, 0
    out: list[Any] = []
    merged = 0
    index = 0
    while index < len(messages):
        current = messages[index]
        following = messages[index + 1] if index + 1 < len(messages) else None
        if (is_thinking_only_assistant(current) and isinstance(following, Mapping)
                and str(following.get("role", "")).lower() == "assistant"):
            tail = following.get("content")
            if isinstance(tail, str):
                tail = [{"type": "text", "text": tail}]
            elif not isinstance(tail, list):
                tail = []
            out.append({**following, "content": list(current.get("content") or []) + list(tail)})
            merged += 1
            index += 2
            continue
        out.append(current)
        index += 1
    return ({**body, "messages": out}, merged) if merged else (body, 0)


def _system_positions_ok(messages: list[Any]) -> bool:
    for index, message in enumerate(messages):
        if not _is_system_msg(message):
            continue
        cursor = index + 1
        while cursor < len(messages) and _is_system_msg(messages[cursor]):
            cursor += 1
        if cursor >= len(messages):
            continue
        following = messages[cursor]
        if (isinstance(following, Mapping) and str(following.get("role", "")).lower() == "assistant"
                and not is_thinking_only_assistant(following)):
            continue
        return False
    return True


def reorder_system_messages(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Move misplaced mid-conversation system messages before the next assistant turn (or to the end)."""
    messages = body.get("messages")
    if not isinstance(messages, list) or _system_positions_ok(messages):
        return body, 0
    pending: list[Any] = []
    slots: list[tuple[Any, list[Any]]] = []
    for message in messages:
        if _is_system_msg(message):
            pending.append(message)
        else:
            slots.append((message, pending))
            pending = []
    out: list[Any] = []
    carry: list[Any] = []
    for message, attached in slots:
        carry.extend(attached)
        role = str(message.get("role", "")).lower() if isinstance(message, Mapping) else ""
        if role == "assistant" and not is_thinking_only_assistant(message):
            out.extend(carry)
            carry = []
        out.append(message)
    out.extend(carry)
    out.extend(pending)
    moved = sum(1 for a, b in zip(messages, out) if a is not b)
    return {**body, "messages": out}, moved


def content_to_text(value: Any) -> str:
    """Best-effort text extraction for system/developer content."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    if isinstance(value, Mapping):
        if isinstance(value.get("text"), str):
            return value["text"]
        if isinstance(value.get("content"), str):
            return value["content"]
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def has_mid_system_messages(body: Mapping[str, Any]) -> bool:
    """Whether ``messages`` carries role=system/developer entries."""
    messages = body.get("messages")
    return isinstance(messages, list) and any(_is_system_msg(m) for m in messages)


def lift_mid_system_messages(body: dict[str, Any]) -> dict[str, Any]:
    """Move role=system/developer messages into the top-level ``system`` text (compatibility retry)."""
    out = copy.deepcopy(body)
    messages = out.get("messages")
    if not isinstance(messages, list):
        return out
    lifted: list[str] = []
    kept: list[Any] = []
    for message in messages:
        if _is_system_msg(message):
            text = content_to_text(message.get("content"))
            if text:
                lifted.append(text)
        else:
            kept.append(message)
    if not lifted:
        return out
    existing = content_to_text(out.get("system"))
    out["system"] = "\n\n".join(p for p in ([existing] if existing else []) + lifted if p)
    out["messages"] = kept
    return out


def _strip_outer_system_reminder(text: str) -> str:
    text = text.strip()
    while _SYSTEM_REMINDER_OUTER_OPEN.match(text) and _SYSTEM_REMINDER_OUTER_CLOSE.search(text):
        text = _SYSTEM_REMINDER_OUTER_CLOSE.sub("", _SYSTEM_REMINDER_OUTER_OPEN.sub("", text), count=1).strip()
    return text


def _format_agy_demoted_system_message(part: str, *, include_preamble: bool, preamble: str) -> str:
    cleaned = _strip_outer_system_reminder(part)
    if not cleaned or (cleaned.startswith(preamble) and "<SYSTEM_MESSAGE>" in cleaned):
        return cleaned
    envelope = cleaned if _AGY_SYSTEM_MESSAGE_ENVELOPE.fullmatch(cleaned) else (
        f"<SYSTEM_MESSAGE>\n{cleaned}\n</SYSTEM_MESSAGE>")
    return f"{preamble}\n\n{envelope}" if include_preamble else envelope


def demote_mid_system_for_chat(
    body: dict[str, Any], *, antigravity_format: bool = False, preamble: str | None = None,
) -> tuple[dict[str, Any], int, int]:
    """Fold mid-conversation system text into user turns as reminders without splitting tool exchanges."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not any(_is_system_msg(m) for m in messages):
        return body, 0, 0

    def more_tool_results(index: int, content: Any) -> bool:
        if not isinstance(content, list) or not content or not all(
            isinstance(b, Mapping) and b.get("type") == "tool_result" for b in content
        ):
            return False
        for following in messages[index + 1:]:
            if not _is_system_msg(following):
                return (isinstance(following, Mapping) and following.get("role") == "user"
                        and "tool_result" in _block_types(following))
        return False

    def attach(user: Mapping[str, Any], reminders: list[dict[str, str]], *, at_end: bool = False) -> dict[str, Any]:
        content = user.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}] if content else []
        elif not isinstance(content, list):
            content = []
        position = len(content) if at_end else max(
            (i + 1 for i, b in enumerate(content) if isinstance(b, Mapping) and b.get("type") == "tool_result"),
            default=0,
        )
        return {**user, "content": [*content[:position], *reminders, *content[position:]]}

    out: list[Any] = []
    pending: list[dict[str, str]] = []
    last_user: int | None = None
    first_pending_at = 0
    demoted = dropped = 0
    for index, message in enumerate(messages):
        if _is_system_msg(message):
            content = message.get("content")
            blocks = content if isinstance(content, list) else [content]
            parts = [b.get("text") if isinstance(b, Mapping) and b.get("type") == "text" else b for b in blocks]
            text = "\n".join(p for p in parts if isinstance(p, str) and p.strip())
            if not text:
                dropped += 1
                continue
            if not pending:
                first_pending_at = len(out)
            demoted += 1
            for i, part in enumerate(_SYSTEM_REMINDER_ENVELOPE.split(text)):
                if not part.strip():
                    continue
                if antigravity_format:
                    formatted = _format_agy_demoted_system_message(
                        part, include_preamble=not pending, preamble=preamble or _FALLBACK_AGY_SYSMSG_PREAMBLE)
                else:
                    formatted = part if i % 2 else f"<system-reminder>\n{part}\n</system-reminder>"
                if formatted:
                    pending.append({"type": "text", "text": formatted})
            continue
        if isinstance(message, Mapping) and message.get("role") == "user":
            last_user = len(out)
            if pending and not more_tool_results(index, message.get("content")):
                message = attach(message, pending)
                pending = []
        elif pending and last_user is not None:
            out[last_user] = attach(out[last_user], pending, at_end=True)
            pending = []
        out.append(message)
    if pending:
        if last_user is not None:
            out[last_user] = attach(out[last_user], pending, at_end=True)
        else:
            out.insert(first_pending_at, {"role": "user", "content": pending})
    return {**body, "messages": out}, demoted, dropped


# -- media and request classification ----------------------------------------------------
def is_image_block(value: Any) -> bool:
    """Detect Anthropic/OpenAI image block shapes."""
    if not isinstance(value, Mapping):
        return False
    kind = str(value.get("type") or "").lower()
    if kind in {"image", "image_url", "input_image"}:
        return True
    media = str(value.get("media_type") or value.get("mime_type") or value.get("mime") or "").lower()
    if media.startswith("image/"):
        return True
    source = value.get("source")
    if isinstance(source, Mapping):
        if str(source.get("media_type") or source.get("mime_type") or "").lower().startswith("image/"):
            return True
    return isinstance(value.get("image_url"), (str, Mapping))


def request_has_image(value: Any) -> bool:
    """Whether any nested value is an image block (tool results included)."""
    if is_image_block(value):
        return True
    if isinstance(value, Mapping):
        return any(request_has_image(v) for v in value.values())
    if isinstance(value, list):
        return any(request_has_image(v) for v in value)
    return False


def has_media(value: Any) -> bool:
    """Whether any nested block is an image or document (only string ``type`` values count)."""
    if isinstance(value, Mapping):
        kind = value.get("type")
        if isinstance(kind, str) and kind in _MEDIA_TYPES:
            return True
        return any(has_media(v) for v in value.values() if isinstance(v, (Mapping, list)))
    if isinstance(value, list):
        return any(has_media(v) for v in value)
    return False


def is_single_turn_no_thinking(body: Any) -> bool:
    """Thinking explicitly disabled and no tools declared (e.g. a one-shot fetch summarizer)."""
    if not isinstance(body, Mapping) or body.get("tools"):
        return False
    thinking = body.get("thinking")
    return isinstance(thinking, Mapping) and str(thinking.get("type") or "").strip().lower() == "disabled"


def sanitize_single_turn_no_thinking(message: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Collapse a thinking-disabled answer to its text blocks; returns ``(message, has_usable_content)``."""
    if message.get("stop_reason") == "refusal":
        return message, True
    content = message.get("content")
    if not isinstance(content, list):
        return message, False
    kept: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, Mapping) or block.get("type") in THINKING_BLOCK_TYPES:
            continue
        if block.get("type") == "text" and kept and kept[-1].get("type") == "text":
            kept[-1] = {**kept[-1], "text": str(kept[-1].get("text") or "") + str(block.get("text") or "")}
        else:
            kept.append(dict(block))
    has_text = any(b.get("type") == "text" and str(b.get("text") or "").strip() for b in kept)
    if not has_text and not any(b.get("type") not in ("text", *THINKING_BLOCK_TYPES) for b in kept):
        return message, False
    return {**message, "content": kept}, True


def strip_trailing_post_text_thinking(message: dict[str, Any]) -> dict[str, Any]:
    """Drop thinking blocks emitted after the last text block of a non-tool answer."""
    if message.get("stop_reason") == "tool_use":
        return message
    content = message.get("content")
    if not isinstance(content, list) or not any(isinstance(b, Mapping) and b.get("type") == "text" for b in content):
        return message
    cut = len(content)
    while cut > 0 and isinstance(content[cut - 1], Mapping) and content[cut - 1].get("type") in THINKING_BLOCK_TYPES:
        cut -= 1
    if cut in (0, len(content)):
        return message
    return {**message, "content": list(content[:cut])}


def invalid_tool_uses(message: Mapping[str, Any], body: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``tool_use`` blocks whose input is not an object or misses a required schema field."""
    tools = {str(t["name"]): t for t in body.get("tools") or [] if isinstance(t, Mapping) and t.get("name")}
    bad: list[dict[str, Any]] = []
    for block in message.get("content") or []:
        if not isinstance(block, Mapping) or block.get("type") != "tool_use":
            continue
        schema = (tools.get(str(block.get("name"))) or {}).get("input_schema") or {}
        value = block.get("input")
        if not isinstance(value, Mapping) or any(key not in value for key in schema.get("required") or []):
            bad.append(dict(block))
    return bad


def is_reasoning_refusal_message(message: Any) -> bool:
    """An answer refused for reasoning extraction before any content block."""
    if not isinstance(message, Mapping) or message.get("content"):
        return False
    details = message.get("stop_details")
    return (message.get("stop_reason") == "refusal" and isinstance(details, Mapping)
            and details.get("category") == REASONING_EXTRACTION)


def is_reasoning_refusal_delta(data: Mapping[str, Any]) -> bool:
    """A ``message_delta`` event carrying a reasoning-extraction refusal stop."""
    if data.get("type") != "message_delta":
        return False
    delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
    details = delta.get("stop_details", data.get("stop_details"))
    return (delta.get("stop_reason") == "refusal" and isinstance(details, Mapping)
            and details.get("category") == REASONING_EXTRACTION)


def web_search_tool_kind(body: Mapping[str, Any]) -> str | None:
    """``web_search``/``web_fetch`` when the tools are exactly the isolated server search tools, else None."""
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        return None
    kinds: set[str] = set()
    for tool in tools:
        if not isinstance(tool, Mapping):
            return None
        function = tool.get("function")
        name = tool.get("name") or (function.get("name") if isinstance(function, Mapping) else "") or ""
        kind = str(tool.get("type") or "")
        if name == "web_search" or kind.startswith("web_search"):
            kinds.add("web_search")
        elif name == "web_fetch" or kind.startswith("web_fetch"):
            kinds.add("web_fetch")
        else:
            return None
    if not kinds:
        return None
    return "web_search" if "web_search" in kinds else "web_fetch"


def raw_session_id(headers: Mapping[str, str], body: Mapping[str, Any]) -> str | None:
    """Client session identity for cache affinity and per-session ledgers."""
    for name in ("x-claude-code-session-id", "x-session-id", "x-request-session-id"):
        value = header_value(headers, name)
        if value:
            return value.strip()
    metadata = body.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("session_id", "conversation_id", "thread_id"):
            value = metadata.get(key)
            if value:
                return str(value).strip()
    return None


def session_key(headers: Mapping[str, str], body: Mapping[str, Any]) -> str | None:
    """SHA-256 prefix (32 hex) of the raw session identity, never the raw value."""
    raw = raw_session_id(headers, body)
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:32] if raw else None


def prompt_cache_key(headers: Mapping[str, str], body: Mapping[str, Any], cache: Mapping[str, Any]) -> str | None:
    """Hashed per-session prompt cache key (``<prefix>_<sha256[:32]>``) when the cache bridge is enabled."""
    if cache.get("enabled", True) in (False, "false", "False", "0", 0):
        return None
    raw = raw_session_id(headers, body)
    if not raw:
        return None
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:32]
    return f"{cache.get('key_prefix', 'ucp_cc')}_{digest}"
