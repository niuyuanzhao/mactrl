"""Offload wire validation, media placeholder mapping and deterministic JSON encoding."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any


class Invalid(ValueError):
    """A request, verdict or configuration the offload pipeline refuses (bounded reason code)."""


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise Invalid("duplicate_json_key")
        out[key] = value
    return out


def loads(text: str | bytes) -> Any:
    """Strict JSON: duplicate keys and non-finite constants are refused as ``invalid_json``."""
    def bad_constant(_: str) -> Any:
        raise Invalid("nonfinite_json")
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=bad_constant)
    except (ValueError, TypeError) as exc:
        raise Invalid("invalid_json") from exc


def encoded(obj: Any) -> bytes:
    """Canonical UTF-8 JSON (sorted keys, compact separators, no NaN)."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def digest(obj: Any) -> str:
    """SHA-256 of the canonical encoding."""
    return hashlib.sha256(encoded(obj)).hexdigest()


def blocks(content: Any) -> list[dict[str, Any]]:
    """Content as a block list; a string is one text block, anything else is refused."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list) and all(isinstance(b, dict) for b in content):
        return content
    raise Invalid("invalid_content")


# Images and documents are supported: the classifier copy keeps their positions and
# receives the originals as attachments; the handoff carries the originals only when
# the converter serializes them in place (``carries_tool_result_images``).
MEDIA = ("image", "document")
TOOL_UPDATES = ("tool_addition", "tool_removal")
SUPPORTED_BLOCKS = ({"text", "thinking", "redacted_thinking", "tool_use", "tool_result"} | set(MEDIA)
                    | {"tool_reference", *TOOL_UPDATES})
# Block types the API defines, so an unsupported one can be named in the journal without
# copying a client-supplied string into it. Anything else is "other".
KNOWN_BLOCKS = SUPPORTED_BLOCKS | {
    "image", "document", "search_result", "server_tool_use", "web_search_tool_result",
    "web_fetch_tool_result", "code_execution_tool_result", "bash_code_execution_tool_result",
    "text_editor_code_execution_tool_result", "mcp_tool_use", "mcp_tool_result",
    "container_upload", "tool_reference", *TOOL_UPDATES}


def _check_blocks(content: Any, where: str | None = None) -> None:
    for block in blocks(content):
        kind = block.get("type")
        if kind not in SUPPORTED_BLOCKS:
            raise Invalid("unsupported_content_type")
        if kind == "tool_result":
            _check_blocks(block.get("content", ""), "tool_result")
        if kind == "text" and not isinstance(block.get("text"), str):
            raise Invalid("invalid_text")
        if kind in MEDIA and not isinstance(block.get("source"), dict):
            raise Invalid("invalid_" + kind)
        if kind == "tool_reference" and (where not in (None, "tool_result")
                                         or not isinstance(block.get("tool_name"), str)
                                         or not block["tool_name"].strip()):
            raise Invalid("invalid_tool_reference")
        if kind == "tool_addition":
            tool = block.get("tool")
            defn = tool.get("definition") if isinstance(tool, dict) else None
            if (where not in (None, "system", "user") or not isinstance(tool, dict)
                    or tool.get("type") not in (None, "tool_definition") or not isinstance(defn, dict)
                    or not isinstance(defn.get("name"), str) or not defn["name"].strip()):
                raise Invalid("invalid_tool_addition")
        if kind == "tool_removal":
            tool = block.get("tool")
            removed = (tool.get("name") or tool.get("tool_name")) if isinstance(tool, dict) else None
            if where not in (None, "system", "user") or not isinstance(removed, str) or not removed.strip():
                raise Invalid("invalid_tool_removal")


def _map_media(body: Any, change: Any) -> tuple[Any, dict[str, int]]:
    """Deep copy of ``body`` with ``change(block, pointer)`` applied to every image/document block in
    system, message content and tool-result content; returns ``(copy, {"image": n, "document": m})``."""
    out = copy.deepcopy(body)
    count = {kind: 0 for kind in MEDIA}

    def walk(content: Any, at: str) -> None:
        if not isinstance(content, list):
            return
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            here = "%s/%d" % (at, index)
            if block.get("type") in MEDIA:
                count[block["type"]] += 1
                content[index] = change(block, here)
            elif block.get("type") == "tool_result":
                walk(block.get("content"), here + "/content")

    if isinstance(out, dict):
        walk(out.get("system"), "/system")
        for number, message in enumerate(out.get("messages") or []):
            if isinstance(message, dict):
                walk(message.get("content"), "/messages/%d/content" % number)
    return out, count


def hide_media_data(body: Any) -> tuple[Any, dict[str, int], dict[str, dict[str, Any]]]:
    """The classifier's copy: each image/document stays at its index without data and names its pointer.

    Returns ``(copy, counts, originals)`` where ``originals`` maps pointer to the original block.
    Pointers into ``/messages/N/...`` still resolve against the original request.
    """
    originals: dict[str, dict[str, Any]] = {}

    def omit(block: dict[str, Any], pointer: str) -> dict[str, Any]:
        originals[pointer] = block
        source = block.get("source") if isinstance(block.get("source"), dict) else {}
        data = source.get("data")
        media = source.get("media_type")
        return {"type": block["type"], "source": {
            "type": "omitted", "media_type": media if isinstance(media, str) else None,
            "approx_bytes": len(data) * 3 // 4 if isinstance(data, str) else None},
            "attachment": pointer}
    copied, counts = _map_media(body, omit)
    return copied, counts, originals


def attachments(trimmed: Any, originals: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Originals still visible in ``trimmed`` in reading order; an elided message takes its media with it."""
    found: list[tuple[str, dict[str, Any]]] = []

    def keep(block: dict[str, Any], pointer: str) -> dict[str, Any]:
        if block.get("attachment") == pointer and pointer in originals:
            found.append((pointer, originals[pointer]))
        return block
    _map_media(trimmed, keep)
    return found


def has_converter_dropped_media(body: Any) -> bool:
    """Whether the body carries blocks a translating converter drops unless it serializes them in place:
    an image, document or tool_reference inside a tool result, or a document anywhere."""
    def walk(content: Any, inside: bool) -> bool:
        if not isinstance(content, list):
            return False
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "document" or (block.get("type") in ("image", "tool_reference") and inside):
                return True
            if block.get("type") == "tool_result" and walk(block.get("content"), True):
                return True
        return False
    return isinstance(body, dict) and (walk(body.get("system"), False) or any(
        isinstance(m, dict) and walk(m.get("content"), False) for m in body.get("messages") or []))


def unsupported_blocks(body: Any) -> dict[str, int]:
    """``{"<type>@<where>": count}`` for every block ``_check_blocks`` would refuse (never raises).

    Types outside ``KNOWN_BLOCKS`` are reported as ``other`` so the journal never carries a
    client-written string; ``where`` is system / user / assistant / tool_result / other.
    """
    counts: dict[str, int] = {}

    def walk(content: Any, where: str) -> None:
        try:
            found = blocks(content)
        except Invalid:
            return
        for block in found:
            kind = block.get("type")
            if kind == "tool_result":
                walk(block.get("content", ""), "tool_result")
            elif kind not in SUPPORTED_BLOCKS:
                name = kind if isinstance(kind, str) and kind in KNOWN_BLOCKS else "other"
                key = name + "@" + where
                counts[key] = counts.get(key, 0) + 1

    if isinstance(body, dict):
        walk(body.get("system") or "", "system")
        for message in body.get("messages") or []:
            if isinstance(message, dict):
                role = message.get("role")
                walk(message.get("content"), role if role in {"user", "assistant", "system"} else "other")
    return counts


def validate_request(body: Any) -> None:
    """Refuse any Messages request the classifier copy or the handoff could not reproduce faithfully."""
    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
        raise Invalid("invalid_request")
    if type(body.get("max_tokens")) is not int or body["max_tokens"] <= 0:
        raise Invalid("invalid_output_budget")
    if not body.get("system"):
        raise Invalid("missing_system")
    _check_blocks(body["system"], "system")
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        raise Invalid("missing_original_tools")
    names: set[str] = set()
    for tool in tools:
        if (not isinstance(tool, dict) or tool.get("type", "custom") != "custom"
                or not isinstance(tool.get("name"), str) or not isinstance(tool.get("input_schema"), dict)):
            raise Invalid("unsupported_tool_schema")
        if tool["name"] in names:
            raise Invalid("duplicate_tool_name")
        names.add(tool["name"])
    choice = body.get("tool_choice")
    if choice is not None and choice != {"type": "auto"}:
        raise Invalid("tool_choice_not_preserved_by_converter")
    for name in ("mcp_servers", "container", "output_format"):
        if body.get(name):
            raise Invalid("unsupported_request_feature")
    management = body.get("context_management")
    if management and management != {"edits": [{"keep": "all", "type": "clear_thinking_20251015"}]}:
        raise Invalid("unsupported_context_management")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise Invalid("missing_messages")
    pending: set[str] = set()
    seen: set[str] = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "system"}:
            raise Invalid("invalid_message")
        _check_blocks(message.get("content"), message["role"])
        for block in blocks(message["content"]):
            if block["type"] == "tool_use":
                tid, tname = block.get("id"), block.get("name")
                if (message["role"] != "assistant" or not isinstance(tid, str) or not tid
                        or tid in seen or not isinstance(tname, str) or not tname.strip()
                        or not isinstance(block.get("input"), dict)):
                    raise Invalid("invalid_tool_call")
                seen.add(tid)
                pending.add(tid)
            elif block["type"] == "tool_result":
                tid = block.get("tool_use_id")
                if message["role"] != "user" or tid not in pending:
                    raise Invalid("orphan_tool_result")
                pending.remove(tid)
    if pending:
        raise Invalid("unresolved_tool_call")


def validate_response(response: Any, request: Any = None) -> None:
    """A complete, non-error Messages reply with at least one useful text or tool block."""
    if not isinstance(response, dict) or response.get("type") != "message" or response.get("error"):
        raise Invalid("api_error_or_not_message")
    if response.get("stop_reason") not in {"end_turn", "tool_use", "stop_sequence"}:
        raise Invalid("incomplete_response")
    content = blocks(response.get("content"))
    useful = False
    names = {t["name"] for t in request.get("tools", [])} if request else None
    for block in content:
        if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
            useful = True
        if block.get("type") == "tool_use":
            if (not isinstance(block.get("id"), str) or not isinstance(block.get("input"), dict)
                    or not isinstance(block.get("name"), str)
                    or (names is not None and block["name"] not in names)):
                raise Invalid("invalid_response_tool")
            useful = True
    if not useful:
        raise Invalid("empty_or_thinking_only")
