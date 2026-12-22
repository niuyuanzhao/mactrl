"""Bidirectional wire codecs and incremental SSE translators (SM25).

Translates Anthropic Messages JSON and SSE streams to and from OpenAI Chat
Completions, OpenAI Responses, and Google Gemini formats while preserving
strict reasoning isolation (Gemini ``thought: true`` parts never leak into
plain ``text`` blocks) and exact first-visible-content / error semantics.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
import json
import math
from typing import Any, Literal

from .shaping import legal_tool_id
from .thought_signatures import is_antigravity_model

DEFAULT_MAX_OUTPUT_TOKENS = 65536

_CHAT_FINISH_TO_ANTHROPIC: dict[str, str] = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}

_GEMINI_FINISH_TO_ANTHROPIC: dict[str, str] = {
    "STOP": "end_turn",
    "MAX_TOKENS": "max_tokens",
    "SAFETY": "refusal",
    "PROHIBITED_CONTENT": "refusal",
    "RECITATION": "refusal",
    "BLOCKLIST": "refusal",
    "SPII": "refusal",
    "IMAGE_SAFETY": "refusal",
}

_GEMINI_UNSUPPORTED_SCHEMA_KEYS = frozenset({"$schema", "additionalProperties"})


class UpstreamProtocolError(ValueError):
    """Raised when an upstream response envelope contains an error or failed status."""

    def __init__(
        self,
        message: str,
        *,
        error_payload: Any = None,
        code: str = "upstream_error",
    ) -> None:
        super().__init__(message)
        self.error_payload = error_payload
        self.code = code


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number.")
    return number


def _strip_gemini_schema(schema: Any) -> Any:
    if isinstance(schema, Mapping):
        return {
            key: _strip_gemini_schema(val)
            for key, val in schema.items()
            if key not in _GEMINI_UNSUPPORTED_SCHEMA_KEYS
        }
    if isinstance(schema, list):
        return [_strip_gemini_schema(item) for item in schema]
    return schema


def _parse_anthropic_image_source(block: Mapping[str, Any]) -> tuple[str, str, str | None] | None:
    source = block.get("source")
    if not isinstance(source, Mapping):
        return None
    stype = source.get("type")
    if stype == "base64":
        media_type, data = source.get("media_type"), source.get("data")
        if isinstance(media_type, str) and media_type and isinstance(data, str) and data:
            return ("base64", data, media_type)
    elif stype == "url":
        url = source.get("url")
        if isinstance(url, str) and url:
            mime = source.get("media_type")
            return ("url", url, mime if isinstance(mime, str) and mime else None)
    return None


def _anthropic_image_to_openai_chat_part(block: Mapping[str, Any]) -> dict[str, Any] | None:
    parsed = _parse_anthropic_image_source(block)
    if parsed is None:
        return None
    kind, primary, mime = parsed
    url = f"data:{mime};base64,{primary}" if kind == "base64" else primary
    return {"type": "image_url", "image_url": {"url": url}}


def _anthropic_image_to_openai_responses_part(block: Mapping[str, Any]) -> dict[str, Any] | None:
    parsed = _parse_anthropic_image_source(block)
    if parsed is None:
        return None
    kind, primary, mime = parsed
    url = f"data:{mime};base64,{primary}" if kind == "base64" else primary
    return {"type": "input_image", "image_url": url}


def _anthropic_image_to_gemini_part(block: Mapping[str, Any]) -> dict[str, Any] | None:
    parsed = _parse_anthropic_image_source(block)
    if parsed is None:
        return None
    kind, primary, mime = parsed
    if kind == "base64":
        return {"inlineData": {"mimeType": mime, "data": primary}}
    file_data: dict[str, Any] = {"fileUri": primary}
    if mime is not None:
        file_data["mimeType"] = mime
    return {"fileData": file_data}


def _document_chat_parts(block: Mapping[str, Any]) -> list[dict[str, Any]]:
    source = block.get("source") if isinstance(block.get("source"), Mapping) else {}
    kind = source.get("type")
    if kind == "base64" and source.get("data"):
        media = source.get("media_type") or "application/pdf"
        name = str(block.get("title") or "document")
        if media == "application/pdf" and not name.lower().endswith(".pdf"):
            name += ".pdf"
        return [{"type": "file", "file": {"filename": name, "file_data": f"data:{media};base64,{source['data']}"}}]
    if kind == "text" and isinstance(source.get("data"), str):
        return [{"type": "text", "text": source["data"]}]
    if kind == "content" and isinstance(source.get("content"), (list, str)):
        return _chat_media_parts(_as_content_blocks(source["content"]), {})
    return []


def _chat_media_parts(blocks: Sequence[Mapping[str, Any]], tool_defs: Mapping[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    references: list[Any] = []

    def flush() -> None:
        if references:
            lines = [f"<function>{json.dumps(spec, ensure_ascii=False)}</function>" for spec in references]
            parts.append({"type": "text", "text": "<functions>\n" + "\n".join(lines) + "\n</functions>"})
            references.clear()

    for block in blocks:
        kind = block.get("type")
        if kind == "tool_reference":
            name = str(block.get("tool_name") or "")
            references.append(tool_defs.get(name) or {"name": name})
            continue
        flush()
        if kind == "text" and isinstance(block.get("text"), str):
            parts.append({"type": "text", "text": block["text"]})
        elif kind == "image":
            image_part = _anthropic_image_to_openai_chat_part(block)
            if image_part is not None:
                parts.append(image_part)
        elif kind == "document":
            parts.extend(_document_chat_parts(block))
    flush()
    return parts


def _tool_result_chat_content(block: Mapping[str, Any], tool_defs: Mapping[str, Any]) -> Any:
    """Tool message content: text, or ordered parts when the result carries images, documents or tool references."""
    inner = block.get("content")
    content: Any
    if isinstance(inner, list) and any(
        isinstance(b, Mapping) and b.get("type") in ("image", "document", "tool_reference") for b in inner
    ):
        blocks = [b for b in inner if isinstance(b, Mapping)]
        parts = _chat_media_parts(blocks, tool_defs)
        if any(b.get("type") in ("image", "document") for b in blocks):
            content = parts
        else:
            content = " ".join(p.get("text", "") for p in parts if p.get("type") == "text")
    else:
        content = _stringify_tool_result(inner)
    if block.get("is_error") is True:
        prefix = "[tool error] "
        if isinstance(content, list):
            for index, part in enumerate(content):
                if part.get("type") == "text":
                    content[index] = {**part, "text": prefix + part["text"]}
                    break
            else:
                content.insert(0, {"type": "text", "text": prefix})
        else:
            content = prefix + content
    return content


def _format_openai_tool_result(block: Mapping[str, Any]) -> str:
    text = _stringify_tool_result(block.get("content"))
    if block.get("is_error") is True:
        return json.dumps({"is_error": True, "content": text}, ensure_ascii=False, separators=(",", ":"))
    return text


def _system_to_text(system: Any) -> str:
    if isinstance(system, str):
        return system
    if isinstance(system, Sequence) and not isinstance(system, (bytes, bytearray)):
        parts: list[str] = []
        for block in system:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _stringify_tool_result(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _decode_json_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"raw_arguments": raw}
        return dict(parsed) if isinstance(parsed, Mapping) else {"value": parsed}
    return {}


def _encode_json_arguments(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value if value is not None else {}, ensure_ascii=False, separators=(",", ":"))


def _nonneg_int(value: Any, default: int = 0) -> int:
    return value if type(value) is int and value >= 0 else default


_ProjectionDialect = Literal["openai", "responses", "gemini"]
_GENERATION_KEYS = {
    "openai": ("max_tokens", "top_p", "stop"),
    "responses": ("max_output_tokens", "top_p", None),
    "gemini": ("maxOutputTokens", "topP", "stopSequences"),
}


def _generation_fields(payload: Mapping[str, Any], dialect: _ProjectionDialect) -> dict[str, Any]:
    max_key, top_key, stop_key = _GENERATION_KEYS[dialect]
    fields: dict[str, Any] = {}
    max_tokens = payload.get("max_tokens")
    if type(max_tokens) is int and max_tokens > 0:
        fields[max_key] = max_tokens if dialect == "gemini" else min(max_tokens, DEFAULT_MAX_OUTPUT_TOKENS)
    for key, target in (("temperature", "temperature"), ("top_p", top_key)):
        if (value := payload.get(key)) is not None:
            fields[target] = _finite_float(value, key)
    if stop_key is not None:
        stop = payload.get("stop_sequences")
        if isinstance(stop, Sequence) and not isinstance(stop, (str, bytes, bytearray)) and stop:
            fields[stop_key] = [str(s) for s in stop]
    if dialect == "gemini":
        return {"generationConfig": fields} if fields else {}
    if isinstance(stream := payload.get("stream"), bool):
        fields["stream"] = stream
        if stream and dialect == "openai":
            fields["stream_options"] = {"include_usage": True}
    return fields


def _function_entry(fields: dict[str, Any], dialect: _ProjectionDialect) -> dict[str, Any]:
    if dialect == "openai":
        return {"type": "function", "function": fields}
    return {"type": "function", **fields}


def _tool_choice_fields(choice: Any, dialect: _ProjectionDialect) -> dict[str, Any]:
    gemini = dialect == "gemini"
    name = None
    if isinstance(choice, str):
        mode = "required" if choice == "any" else choice
    elif isinstance(choice, Mapping):
        kind = choice.get("type")
        if kind == "tool" and isinstance(choice.get("name"), str) and choice["name"]:
            name = choice["name"]
            mode = "required"
        elif kind in ("auto", "any", "none"):
            mode = "required" if kind == "any" else kind
        else:
            return {}
    else:
        return {}
    if not gemini:
        return {"tool_choice": _function_entry({"name": name}, dialect) if name else mode}
    if mode not in ("auto", "required", "none"):
        return {}
    config: dict[str, Any] = {"mode": "ANY" if mode == "required" else mode.upper()}
    if name:
        config["allowedFunctionNames"] = [name]
    return {"toolConfig": {"functionCallingConfig": config}}


def _tool_fields(payload: Mapping[str, Any], dialect: _ProjectionDialect) -> dict[str, Any]:
    gemini = dialect == "gemini"
    schema_transform = _strip_gemini_schema if gemini else dict
    tools: list[dict[str, Any]] = []
    raw_tools = payload.get("tools")
    if isinstance(raw_tools, Sequence) and not isinstance(raw_tools, (str, bytes, bytearray)):
        for tool in raw_tools:
            if not isinstance(tool, Mapping) or not isinstance(name := tool.get("name"), str) or not name:
                continue
            schema = tool.get("input_schema")
            decl = {
                "name": name,
                "parameters": schema_transform(schema) if isinstance(schema, Mapping) else {"type": "object", "properties": {}},
            }
            if isinstance(desc := tool.get("description"), str) and desc:
                decl["description"] = desc
            tools.append(decl if gemini else _function_entry(decl, dialect))
    fields = {"tools": [{"functionDeclarations": tools}] if gemini else tools} if tools else {}
    fields.update(_tool_choice_fields(payload.get("tool_choice"), dialect))
    return fields


def _partition_result_media(
    content: Any, converter: Callable[[Mapping[str, Any]], dict[str, Any] | None],
) -> tuple[Any, list[dict[str, Any]]]:
    """Detach converted images, leaving unconvertible parts in the original result."""
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes, bytearray)):
        return content, []
    remainder: list[Any] = []
    images: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, Mapping) and part.get("type") == "image" and (image := converter(part)) is not None:
            images.append(image)
        else:
            remainder.append(part)
    return (remainder if images else content), images


def _extract_effort(payload: Mapping[str, Any], explicit_effort: str | None) -> str | None:
    if explicit_effort is not None:
        return explicit_effort
    output_cfg = payload.get("output_config")
    if isinstance(output_cfg, Mapping) and isinstance(output_cfg.get("effort"), str) and output_cfg["effort"]:
        return output_cfg["effort"]
    reasoning_cfg = payload.get("reasoning")
    if isinstance(reasoning_cfg, Mapping) and isinstance(reasoning_cfg.get("effort"), str) and reasoning_cfg["effort"]:
        return reasoning_cfg["effort"]
    raw_effort = payload.get("reasoning_effort")
    if isinstance(raw_effort, str) and raw_effort:
        return raw_effort
    return None


def _as_content_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        blocks: list[dict[str, Any]] = []
        for item in content:
            if isinstance(item, str):
                blocks.append({"type": "text", "text": item})
            elif isinstance(item, Mapping):
                blocks.append(dict(item))
        return blocks
    return []


def anthropic_to_openai_chat(
    payload: Mapping[str, Any],
    *,
    model: str,
    effort: str | None = None,
) -> dict[str, Any]:
    """Convert an Anthropic Messages request into an OpenAI Chat Completions request."""
    messages: list[dict[str, Any]] = []
    system_text = _system_to_text(payload.get("system"))
    if system_text:
        messages.append({"role": "system", "content": system_text})

    tool_defs = {
        str(tool["name"]): {"description": tool.get("description", ""), "name": tool["name"],
                            "parameters": tool.get("input_schema") or {}}
        for tool in payload.get("tools") or [] if isinstance(tool, Mapping) and isinstance(tool.get("name"), str)
    }
    raw_messages = payload.get("messages")
    if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, (str, bytes, bytearray)):
        for msg in raw_messages:
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("role") or "user")
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                messages.append({"role": role, "content": raw_content})
                continue
            blocks = _as_content_blocks(raw_content)
            if role == "assistant":
                text_parts: list[str] = []
                tool_calls: list[dict[str, Any]] = []
                for idx, block in enumerate(blocks):
                    btype = block.get("type")
                    if btype == "text" and isinstance(block.get("text"), str):
                        text_parts.append(block["text"])
                    elif btype == "tool_use":
                        call_id = str(block.get("id") or f"call_{idx}")
                        name = str(block.get("name") or "")
                        call = {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": _encode_json_arguments(block.get("input", {})),
                            },
                        }
                        if is_antigravity_model(model):
                            for key in ("extra_content", "thought_signature", "thoughtSignature"):
                                if key in block:
                                    call[key] = deepcopy(block[key])
                        tool_calls.append(call)
                entry: dict[str, Any] = {"role": "assistant"}
                joined = "".join(text_parts)
                entry["content"] = joined if joined or not tool_calls else None
                if tool_calls:
                    entry["tool_calls"] = tool_calls
                messages.append(entry)
            else:
                # OpenAI Chat requires all tool messages immediately after the assistant tool_calls turn.
                tool_msgs: list[dict[str, Any]] = []
                content_parts: list[dict[str, Any]] = []
                has_non_text = False
                for block in blocks:
                    btype = block.get("type")
                    if btype == "tool_result":
                        tool_msgs.append({
                            "role": "tool",
                            "tool_call_id": str(block.get("tool_use_id") or ""),
                            "content": _tool_result_chat_content(block, tool_defs),
                        })
                    elif btype == "text" and isinstance(block.get("text"), str):
                        content_parts.append({"type": "text", "text": block["text"]})
                    elif btype == "image":
                        image_part = _anthropic_image_to_openai_chat_part(block)
                        if image_part is not None:
                            has_non_text = True
                            content_parts.append(image_part)
                    elif btype == "document":
                        doc_parts = _document_chat_parts(block)
                        if doc_parts:
                            has_non_text = has_non_text or any(p.get("type") != "text" for p in doc_parts)
                            content_parts.extend(doc_parts)
                messages.extend(tool_msgs)
                if content_parts:
                    if has_non_text:
                        messages.append({"role": role, "content": content_parts})
                    else:
                        # Keep envelope delimiters at line boundaries after assembling text-only parts.
                        separator = "\n\n" if is_antigravity_model(model) and any(
                            "<SYSTEM_MESSAGE>" in p["text"] or "<USER_REQUEST>" in p["text"] for p in content_parts
                        ) else ""
                        messages.append({"role": role, "content": separator.join(p["text"] for p in content_parts)})

    out: dict[str, Any] = {"model": model, "messages": messages}

    out.update(_generation_fields(payload, "openai"))
    out.update(_tool_fields(payload, "openai"))

    resolved_effort = _extract_effort(payload, effort)
    if resolved_effort is not None:
        out["reasoning_effort"] = resolved_effort

    return out


def openai_chat_to_anthropic(response: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    """Convert an OpenAI Chat Completions JSON response into an Anthropic Messages response."""
    err = response.get("error")
    if err is not None:
        msg = err.get("message") if isinstance(err, Mapping) else str(err)
        code = str(err.get("type") or err.get("code") or "upstream_error") if isinstance(err, Mapping) else "upstream_error"
        raise UpstreamProtocolError(f"OpenAI chat upstream error: {msg}", error_payload=err, code=code)

    choices = response.get("choices")
    choice = choices[0] if isinstance(choices, Sequence) and choices and isinstance(choices[0], Mapping) else {}
    message = choice.get("message") if isinstance(choice.get("message"), Mapping) else {}

    content: list[dict[str, Any]] = []
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        content.append({"type": "thinking", "thinking": reasoning})

    refusal = message.get("refusal")
    text = message.get("content")
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
    if isinstance(refusal, str) and refusal:
        content.append({"type": "text", "text": refusal})

    raw_calls = message.get("tool_calls")
    if isinstance(raw_calls, Sequence) and not isinstance(raw_calls, (str, bytes, bytearray)):
        for idx, call in enumerate(raw_calls):
            if not isinstance(call, Mapping):
                continue
            fn = call.get("function") if isinstance(call.get("function"), Mapping) else {}
            content.append({
                "type": "tool_use",
                "id": legal_tool_id(str(call.get("id") or f"toolu_{idx}")),
                "name": str(fn.get("name") or ""),
                "input": _decode_json_arguments(fn.get("arguments")),
            })

    finish_reason = choice.get("finish_reason")
    if isinstance(refusal, str) and refusal:
        stop_reason: str | None = "refusal"
    elif isinstance(finish_reason, str) and finish_reason in _CHAT_FINISH_TO_ANTHROPIC:
        stop_reason = _CHAT_FINISH_TO_ANTHROPIC[finish_reason]
    elif any(block.get("type") == "tool_use" for block in content):
        stop_reason = "tool_use"
    else:
        stop_reason = "end_turn"

    raw_usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
    usage: dict[str, int] = {
        "input_tokens": _nonneg_int(raw_usage.get("prompt_tokens", raw_usage.get("input_tokens"))),
        "output_tokens": _nonneg_int(raw_usage.get("completion_tokens", raw_usage.get("output_tokens"))),
    }
    prompt_details = raw_usage.get("prompt_tokens_details")
    if isinstance(prompt_details, Mapping):
        cached = _nonneg_int(prompt_details.get("cached_tokens"))
        if cached:
            usage["cache_read_input_tokens"] = cached
            usage["input_tokens"] = max(usage["input_tokens"] - cached, 0)

    resp_id = str(response.get("id") or "msg_openai")
    resp_model = str(response.get("model") or model)
    return {
        "id": resp_id,
        "type": "message",
        "role": "assistant",
        "model": resp_model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }


def anthropic_to_openai_responses(
    payload: Mapping[str, Any],
    *,
    model: str,
    effort: str | None = None,
) -> dict[str, Any]:
    """Convert an Anthropic Messages request into an OpenAI Responses API request."""
    out: dict[str, Any] = {"model": model}
    instructions = _system_to_text(payload.get("system"))
    if instructions:
        out["instructions"] = instructions

    items: list[dict[str, Any]] = []
    raw_messages = payload.get("messages")
    if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, (str, bytes, bytearray)):
        for msg in raw_messages:
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("role") or "user")
            blocks = _as_content_blocks(msg.get("content"))
            text_kind = "output_text" if role == "assistant" else "input_text"
            buffered_parts: list[dict[str, Any]] = []

            def _flush_message() -> None:
                if buffered_parts:
                    items.append({"type": "message", "role": role, "content": list(buffered_parts)})
                    buffered_parts.clear()

            for idx, block in enumerate(blocks):
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    buffered_parts.append({"type": text_kind, "text": block["text"]})
                elif btype == "image" and role != "assistant":
                    image_part = _anthropic_image_to_openai_responses_part(block)
                    if image_part is not None:
                        buffered_parts.append(image_part)
                elif btype == "tool_use":
                    _flush_message()
                    items.append({
                        "type": "function_call",
                        "call_id": str(block.get("id") or f"call_{idx}"),
                        "name": str(block.get("name") or ""),
                        "arguments": _encode_json_arguments(block.get("input", {})),
                    })
                elif btype == "tool_result":
                    _flush_message()
                    remainder, result_images = _partition_result_media(
                        block.get("content"), _anthropic_image_to_openai_responses_part,
                    )
                    text_block = {**block, "content": remainder} if result_images else block
                    items.append({
                        "type": "function_call_output",
                        "call_id": str(block.get("tool_use_id") or ""),
                        "output": _format_openai_tool_result(text_block),
                    })
                    if result_images:
                        buffered_parts.extend(result_images)
            _flush_message()
    out["input"] = items

    out.update(_generation_fields(payload, "responses"))
    out.update(_tool_fields(payload, "responses"))

    resolved_effort = _extract_effort(payload, effort)
    if resolved_effort is not None:
        out["reasoning"] = {"effort": resolved_effort}

    return out


def openai_responses_to_anthropic(response: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    """Convert an OpenAI Responses API JSON response into an Anthropic Messages response.

    Normal Responses completions include ``"error": null``; a non-null ``error`` or a
    ``failed`` / ``cancelled`` status raises :class:`UpstreamProtocolError`.
    """
    err = response.get("error")
    if err is not None:
        msg = err.get("message") if isinstance(err, Mapping) else str(err)
        code = str(err.get("code") or err.get("type") or "upstream_error") if isinstance(err, Mapping) else "upstream_error"
        raise UpstreamProtocolError(f"OpenAI responses upstream error: {msg}", error_payload=err, code=code)

    status = response.get("status")
    if status in ("failed", "cancelled"):
        raise UpstreamProtocolError(
            f"OpenAI responses upstream status: {status}",
            error_payload={"type": "server_error", "status": status},
            code="server_error",
        )

    content: list[dict[str, Any]] = []
    saw_refusal = False
    raw_output = response.get("output")
    if isinstance(raw_output, Sequence) and not isinstance(raw_output, (str, bytes, bytearray)):
        for idx, item in enumerate(raw_output):
            if not isinstance(item, Mapping):
                continue
            itype = item.get("type")
            if itype == "reasoning":
                summary = item.get("summary")
                thought_parts: list[str] = []
                if isinstance(summary, Sequence) and not isinstance(summary, (str, bytes, bytearray)):
                    thought_parts = [
                        part["text"]
                        for part in summary
                        if isinstance(part, Mapping) and isinstance(part.get("text"), str) and part["text"]
                    ]
                if not thought_parts:
                    reasoning_content = item.get("content")
                    if isinstance(reasoning_content, Sequence) and not isinstance(reasoning_content, (str, bytes, bytearray)):
                        thought_parts = [
                            part["text"]
                            for part in reasoning_content
                            if isinstance(part, Mapping) and isinstance(part.get("text"), str) and part["text"]
                        ]
                if thought_parts:
                    content.append({"type": "thinking", "thinking": "\n".join(thought_parts)})
            elif itype == "message":
                parts = item.get("content")
                if isinstance(parts, Sequence) and not isinstance(parts, (str, bytes, bytearray)):
                    for part in parts:
                        if not isinstance(part, Mapping):
                            continue
                        ptype = part.get("type")
                        if ptype == "output_text" and isinstance(part.get("text"), str) and part["text"]:
                            content.append({"type": "text", "text": part["text"]})
                        elif ptype == "refusal":
                            saw_refusal = True
                            refusal_text = part.get("refusal") or part.get("text")
                            if isinstance(refusal_text, str) and refusal_text:
                                content.append({"type": "text", "text": refusal_text})
            elif itype == "function_call":
                content.append({
                    "type": "tool_use",
                    "id": str(item.get("call_id") or item.get("id") or f"toolu_{idx}"),
                    "name": str(item.get("name") or ""),
                    "input": _decode_json_arguments(item.get("arguments")),
                })

    if not content and isinstance(response.get("output_text"), str) and response["output_text"]:
        content.append({"type": "text", "text": response["output_text"]})

    incomplete_details = response.get("incomplete_details")
    incomplete_reason = incomplete_details.get("reason") if isinstance(incomplete_details, Mapping) else None
    if saw_refusal or incomplete_reason == "content_filter":
        stop_reason = "refusal"
    elif status == "incomplete" and incomplete_reason == "max_output_tokens":
        stop_reason = "max_tokens"
    elif any(block.get("type") == "tool_use" for block in content):
        stop_reason = "tool_use"
    else:
        stop_reason = "end_turn"

    raw_usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
    usage: dict[str, int] = {
        "input_tokens": _nonneg_int(raw_usage.get("input_tokens", raw_usage.get("prompt_tokens"))),
        "output_tokens": _nonneg_int(raw_usage.get("output_tokens", raw_usage.get("completion_tokens"))),
    }
    input_details = raw_usage.get("input_tokens_details")
    if isinstance(input_details, Mapping):
        cached = _nonneg_int(input_details.get("cached_tokens"))
        if cached:
            usage["cache_read_input_tokens"] = cached
            usage["input_tokens"] = max(usage["input_tokens"] - cached, 0)

    return {
        "id": str(response.get("id") or "msg_responses"),
        "type": "message",
        "role": "assistant",
        "model": str(response.get("model") or model),
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }


def anthropic_to_gemini(payload: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    """Convert an Anthropic Messages request into a Google Gemini generateContent payload."""
    out: dict[str, Any] = {}
    system_text = _system_to_text(payload.get("system"))
    if system_text:
        out["systemInstruction"] = {"parts": [{"text": system_text}]}

    tool_id_to_name: dict[str, str] = {}
    contents: list[dict[str, Any]] = []
    raw_messages = payload.get("messages")
    if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, (str, bytes, bytearray)):
        for msg in raw_messages:
            if not isinstance(msg, Mapping):
                continue
            role = "model" if msg.get("role") == "assistant" else "user"
            blocks = _as_content_blocks(msg.get("content"))
            parts: list[dict[str, Any]] = []
            for block in blocks:
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    parts.append({"text": block["text"]})
                elif btype == "image":
                    image_part = _anthropic_image_to_gemini_part(block)
                    if image_part is not None:
                        parts.append(image_part)
                elif btype == "thinking" and isinstance(block.get("thinking"), str):
                    thought_part: dict[str, Any] = {"text": block["thinking"], "thought": True}
                    sig = block.get("signature")
                    if isinstance(sig, str) and sig:
                        thought_part["thoughtSignature"] = sig
                    parts.append(thought_part)
                elif btype == "tool_use":
                    name = str(block.get("name") or "")
                    call_id = block.get("id")
                    if isinstance(call_id, str) and call_id and name:
                        tool_id_to_name[call_id] = name
                    raw_args = block.get("input")
                    args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
                    parts.append({"functionCall": {"name": name, "args": args}})
                elif btype == "tool_result":
                    tool_use_id = str(block.get("tool_use_id") or "")
                    fn_name = str(block.get("name") or tool_id_to_name.get(tool_use_id) or tool_use_id or "tool")
                    remainder, result_images = _partition_result_media(
                        block.get("content"), _anthropic_image_to_gemini_part,
                    )
                    result_text = _stringify_tool_result(remainder)
                    resp_obj: dict[str, Any] = (
                        {"error": result_text} if block.get("is_error") is True else {"content": result_text}
                    )
                    parts.append({
                        "functionResponse": {
                            "name": fn_name,
                            "response": resp_obj,
                        }
                    })
                    parts.extend(result_images)
            if parts:
                if contents and contents[-1]["role"] == role:
                    contents[-1]["parts"].extend(parts)
                else:
                    contents.append({"role": role, "parts": parts})
    out["contents"] = contents

    out.update(_tool_fields(payload, "gemini"))
    out.update(_generation_fields(payload, "gemini"))

    # Carry model only as caller metadata via URL; keep payload strictly Gemini-valid.
    _ = model
    return out


def gemini_to_anthropic(response: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    """Convert a Google Gemini generateContent response into an Anthropic Messages response.

    Invariant: any Gemini part with ``thought is True`` is emitted exclusively as a
    ``thinking`` block (preserving ``thoughtSignature`` as ``signature`` when present)
    and is NEVER merged into a plain ``text`` block.
    """
    err = response.get("error")
    if err is not None:
        msg = err.get("message") if isinstance(err, Mapping) else str(err)
        code = str(err.get("status") or err.get("code") or "upstream_error") if isinstance(err, Mapping) else "upstream_error"
        raise UpstreamProtocolError(f"Gemini upstream error: {msg}", error_payload=err, code=code)

    candidates = response.get("candidates")
    candidate = candidates[0] if isinstance(candidates, Sequence) and candidates and isinstance(candidates[0], Mapping) else {}
    raw_content = candidate.get("content") if isinstance(candidate.get("content"), Mapping) else {}
    parts = raw_content.get("parts") if isinstance(raw_content.get("parts"), Sequence) else ()

    content: list[dict[str, Any]] = []
    call_counter = 0

    def _attach_signature(sig: str) -> None:
        for block in reversed(content):
            if block.get("type") == "thinking":
                if not block.get("signature"):
                    block["signature"] = sig
                return
        content.append({"type": "thinking", "thinking": "", "signature": sig})

    for part in parts:
        if not isinstance(part, Mapping):
            continue
        sig = part.get("thoughtSignature")
        sig_str = sig if isinstance(sig, str) and sig else None

        if part.get("thought") is True:
            thought_text = str(part.get("text") or "")
            if not thought_text and sig_str is None:
                continue
            thought_block: dict[str, Any] = {
                "type": "thinking",
                "thinking": thought_text,
            }
            if sig_str is not None:
                thought_block["signature"] = sig_str
            content.append(thought_block)
            continue

        if sig_str is not None:
            _attach_signature(sig_str)

        if "functionCall" in part and isinstance(part["functionCall"], Mapping):
            fc = part["functionCall"]
            call_counter += 1
            raw_args = fc.get("args")
            args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            content.append({
                "type": "tool_use",
                "id": str(fc.get("id") or f"toolu_gemini_{call_counter}"),
                "name": str(fc.get("name") or ""),
                "input": args,
            })
            continue

        text = part.get("text")
        if isinstance(text, str) and text:
            content.append({"type": "text", "text": text})

    finish_reason = candidate.get("finishReason")
    prompt_feedback = response.get("promptFeedback")
    block_reason = prompt_feedback.get("blockReason") if isinstance(prompt_feedback, Mapping) else None
    if isinstance(block_reason, str) and block_reason:
        stop_reason = "refusal"
    elif isinstance(finish_reason, str) and finish_reason in _GEMINI_FINISH_TO_ANTHROPIC:
        mapped = _GEMINI_FINISH_TO_ANTHROPIC[finish_reason]
        if mapped == "end_turn" and any(block.get("type") == "tool_use" for block in content):
            stop_reason = "tool_use"
        else:
            stop_reason = mapped
    elif any(block.get("type") == "tool_use" for block in content):
        stop_reason = "tool_use"
    else:
        stop_reason = "end_turn"

    raw_usage = response.get("usageMetadata") if isinstance(response.get("usageMetadata"), Mapping) else {}
    output_tokens = _nonneg_int(raw_usage.get("candidatesTokenCount")) + _nonneg_int(
        raw_usage.get("thoughtsTokenCount")
    )
    usage: dict[str, int] = {
        "input_tokens": _nonneg_int(raw_usage.get("promptTokenCount")),
        "output_tokens": output_tokens,
    }
    cached = _nonneg_int(raw_usage.get("cachedContentTokenCount"))
    if cached:
        usage["cache_read_input_tokens"] = cached
        usage["input_tokens"] = max(usage["input_tokens"] - cached, 0)

    return {
        "id": str(response.get("responseId") or "msg_gemini"),
        "type": "message",
        "role": "assistant",
        "model": str(response.get("modelVersion") or model),
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }


@dataclass(slots=True)
class _BufferedSlot:
    """Tool identity and pending argument fragments across provider events."""

    call_id: str | None = None
    name: str = ""
    arg_chunks: list[str] = field(default_factory=list)
    phase: Literal["waiting", "open", "closed"] = "waiting"


class _AnthropicStreamBuilder:
    """Shared incremental Anthropic SSE emitter enforcing block lifecycle and error stops."""

    def __init__(self, *, model: str, default_id: str, chat: bool = False) -> None:
        self._model = model
        self._default_id = default_id
        self._started = False
        self._finished = False
        self._failed = False
        self._error_payload: Any = None
        self._next_block_index = 0
        self._open_index: int | None = None
        self._open_kind: str | None = None
        self._active_slot: _BufferedSlot | None = None
        self._tool_slots: defaultdict[int | str, _BufferedSlot] = defaultdict(_BufferedSlot)
        self._chat = chat
        self._has_visible_content = False
        self._has_tool_use = False
        self._stop_reason: str | None = None
        self._input_tokens = 0
        self._output_tokens = 0
        self._cache_read_input_tokens = 0

    @property
    def has_visible_content(self) -> bool:
        return self._has_visible_content

    @property
    def has_error(self) -> bool:
        return self._failed

    @property
    def error_payload(self) -> Any:
        return self._error_payload

    def _ensure_started(
        self,
        events: list[dict[str, Any]],
        *,
        message_id: str | None = None,
        model: str | None = None,
    ) -> None:
        if self._started:
            return
        self._started = True
        usage: dict[str, int] = {
            "input_tokens": max(self._input_tokens - self._cache_read_input_tokens, 0),
            "output_tokens": 0,
        }
        if self._cache_read_input_tokens:
            usage["cache_read_input_tokens"] = self._cache_read_input_tokens
        events.append({
            "type": "message_start",
            "message": {
                "id": message_id or self._default_id,
                "type": "message",
                "role": "assistant",
                "model": model or self._model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": usage,
            },
        })

    def _close_open_block(self, events: list[dict[str, Any]]) -> None:
        if self._open_index is not None:
            events.append({"type": "content_block_stop", "index": self._open_index})
            self._open_index = None
            self._open_kind = None
        if self._active_slot is not None:
            self._active_slot.phase = "closed"
            self._active_slot = None

    def _open_block(self, events: list[dict[str, Any]], kind: str, **fields: Any) -> None:
        self._close_open_block(events)
        self._open_index = self._next_block_index
        self._next_block_index += 1
        self._open_kind = kind
        events.append({
            "type": "content_block_start", "index": self._open_index,
            "content_block": {"type": kind, **fields},
        })

    def _block_delta(self, events: list[dict[str, Any]], kind: str, **fields: str) -> None:
        assert self._open_index is not None
        events.append({
            "type": "content_block_delta", "index": self._open_index,
            "delta": {"type": kind, **fields},
        })

    def _emit_thinking_delta(
        self, events: list[dict[str, Any]], text: str, *, signature: str | None = None,
    ) -> None:
        if not text and not signature:
            return
        if self._open_kind != "thinking":
            self._open_block(events, "thinking", thinking="")
        if text:
            self._block_delta(events, "thinking_delta", thinking=text)
        if signature:
            self._block_delta(events, "signature_delta", signature=signature)

    def _emit_text_delta(self, events: list[dict[str, Any]], text: str) -> None:
        if not text:
            return
        if self._open_kind != "text":
            self._open_block(events, "text", text="")
        self._has_visible_content = True
        self._block_delta(events, "text_delta", text=text)

    def _open_tool_slot(
        self, events: list[dict[str, Any]], slot: _BufferedSlot, *, normalize_id: bool = False,
    ) -> None:
        call_id = slot.call_id or f"toolu_{self._next_block_index}"
        self._open_block(events, "tool_use", id=legal_tool_id(call_id) if normalize_id else call_id,
                         name=slot.name, input={})
        self._active_slot = slot
        slot.phase = "open"
        self._has_tool_use = self._has_visible_content = True
        for chunk in slot.arg_chunks:
            self._block_delta(events, "input_json_delta", partial_json=chunk)
        slot.arg_chunks.clear()

    def _tool_arguments(self, events: list[dict[str, Any]], slot: _BufferedSlot, delta: str) -> None:
        self._has_tool_use = self._has_visible_content = True
        if slot is self._active_slot:
            self._block_delta(events, "input_json_delta", partial_json=delta)
        else:
            slot.arg_chunks.append(delta)

    def _flush_tool_slots(self, events: list[dict[str, Any]]) -> None:
        if self._active_slot is not None:
            self._close_open_block(events)
        keys = sorted(self._tool_slots, key=int) if self._chat else self._tool_slots
        for key in keys:
            slot = self._tool_slots[key]
            # Chat preserves fragments after a block has closed in a new block; Responses does not.
            if slot.phase == "waiting" or (self._chat and slot.arg_chunks):
                self._open_tool_slot(events, slot, normalize_id=self._chat)
                self._close_open_block(events)

    def _update_usage(self, raw_usage: Any) -> None:
        if not isinstance(raw_usage, Mapping):
            return
        in_tok = _nonneg_int(raw_usage.get("prompt_tokens") if self._chat else
                             raw_usage.get("input_tokens", raw_usage.get("prompt_tokens")), -1)
        out_tok = _nonneg_int(raw_usage.get("completion_tokens") if self._chat else
                              raw_usage.get("output_tokens", raw_usage.get("completion_tokens")), -1)
        if in_tok >= 0:
            self._input_tokens = in_tok
        if out_tok >= 0:
            self._output_tokens = out_tok
        details = raw_usage.get("prompt_tokens_details" if self._chat else "input_tokens_details")
        if isinstance(details, Mapping):
            cached = _nonneg_int(details.get("cached_tokens"), -1)
            if cached >= 0:
                self._cache_read_input_tokens = cached

    def _emit_error(self, error_obj: Any) -> list[dict[str, Any]]:
        self._failed = True
        self._finished = True
        self._error_payload = error_obj
        if isinstance(error_obj, Mapping):
            err_type = str(error_obj.get("type") or error_obj.get("code") or error_obj.get("status") or "upstream_error")
            err_msg = str(error_obj.get("message") or "Upstream error.")
        else:
            err_type = "upstream_error"
            err_msg = str(error_obj)
        return [{"type": "error", "error": {"type": err_type, "message": err_msg}}]

    def finish(self) -> list[dict[str, Any]]:
        """Close any open block and emit ``message_delta`` + ``message_stop`` unless an error occurred."""
        if self._failed or self._finished:
            return []
        self._finished = True
        events: list[dict[str, Any]] = []
        self._ensure_started(events)
        self._flush_tool_slots(events)
        self._close_open_block(events)
        stop_reason = self._stop_reason or ("tool_use" if self._has_tool_use else "end_turn")
        usage: dict[str, int] = {"output_tokens": self._output_tokens}
        if self._input_tokens:
            usage["input_tokens"] = max(self._input_tokens - self._cache_read_input_tokens, 0)
        if self._cache_read_input_tokens:
            usage["cache_read_input_tokens"] = self._cache_read_input_tokens
        events.append({
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": usage,
        })
        events.append({"type": "message_stop"})
        return events


class OpenAIChatSseToAnthropic(_AnthropicStreamBuilder):
    """Translate Chat SSE deltas, buffering split names and keeping tool blocks contiguous."""

    def __init__(self, *, model: str) -> None:
        super().__init__(model=model, default_id="msg_openai_stream", chat=True)

    def feed_event(self, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Consume one parsed OpenAI chat chunk JSON object and return ordered Anthropic SSE events."""
        if self._failed or self._finished:
            return []
        if data.get("error") is not None:
            return self._emit_error(data["error"])

        events: list[dict[str, Any]] = []
        self._update_usage(data.get("usage"))

        if data.get("type") == "ping":
            return [{"type": "ping"}]
        msg_id = data.get("id") if isinstance(data.get("id"), str) and data["id"] else None
        resp_model = data.get("model") if isinstance(data.get("model"), str) and data["model"] else None
        self._ensure_started(events, message_id=msg_id, model=resp_model)

        choices = data.get("choices")
        if not isinstance(choices, Sequence) or not choices or not isinstance(choices[0], Mapping):
            events.append({"type": "ping"})
            return events
        choice = choices[0]
        delta = choice.get("delta") if isinstance(choice.get("delta"), Mapping) else {}

        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            self._emit_thinking_delta(events, reasoning)

        text = delta.get("content")
        if isinstance(text, str) and text:
            self._emit_text_delta(events, text)

        refusal = delta.get("refusal")
        if isinstance(refusal, str) and refusal:
            self._stop_reason = "refusal"
            self._emit_text_delta(events, refusal)

        raw_tool_calls = delta.get("tool_calls")
        if isinstance(raw_tool_calls, Sequence) and not isinstance(raw_tool_calls, (str, bytes, bytearray)):
            for raw_call in raw_tool_calls:
                if not isinstance(raw_call, Mapping):
                    continue
                tc_slot = raw_call.get("index")
                slot = tc_slot if type(tc_slot) is int and tc_slot >= 0 else 0
                fn = raw_call.get("function") if isinstance(raw_call.get("function"), Mapping) else {}
                state = self._tool_slots[slot]
                call_id = raw_call.get("id")
                if isinstance(call_id, str) and call_id and state.call_id is None:
                    state.call_id = call_id
                fn_name = fn.get("name")
                if isinstance(fn_name, str) and fn_name and state.phase == "waiting":
                    state.name += fn_name
                args = fn.get("arguments")
                if isinstance(args, str) and args:
                    self._tool_arguments(events, state, args)
                    # Subsequent slots wait for sorted flush to avoid interleaving blocks.
                    if state.phase == "waiting" and state.name and len(self._tool_slots) == 1:
                        self._open_tool_slot(events, state, normalize_id=True)
                elif state.name:
                    self._has_tool_use = self._has_visible_content = True

        finish_reason = choice.get("finish_reason")
        if isinstance(finish_reason, str) and finish_reason:
            if self._stop_reason != "refusal":
                self._stop_reason = _CHAT_FINISH_TO_ANTHROPIC.get(finish_reason, "end_turn")
            self._flush_tool_slots(events)
        elif not delta:
            events.append({"type": "ping"})
        return events


class OpenAIResponsesSseToAnthropic(_AnthropicStreamBuilder):
    """Incremental translator from OpenAI Responses SSE events to Anthropic SSE events."""

    def __init__(self, *, model: str) -> None:
        super().__init__(model=model, default_id="msg_responses_stream")

    def feed_event(self, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Consume one parsed OpenAI Responses SSE JSON event and return Anthropic SSE events."""
        if self._failed or self._finished:
            return []
        etype = data.get("type")
        if etype == "ping":
            return [{"type": "ping"}]
        if etype == "error" or data.get("error") is not None:
            return self._emit_error(data.get("error") if data.get("error") is not None else data)
        if etype == "response.failed":
            resp_obj = data.get("response")
            err = resp_obj.get("error") if isinstance(resp_obj, Mapping) else None
            return self._emit_error(err if err is not None else {"type": "server_error", "message": "Upstream response failed."})

        events: list[dict[str, Any]] = []
        resp_obj = data.get("response") if isinstance(data.get("response"), Mapping) else None
        if resp_obj is not None:
            self._update_usage(resp_obj.get("usage"))
        else:
            self._update_usage(data.get("usage"))

        msg_id = None
        resp_model = None
        if resp_obj is not None:
            msg_id = resp_obj.get("id") if isinstance(resp_obj.get("id"), str) and resp_obj["id"] else None
            resp_model = resp_obj.get("model") if isinstance(resp_obj.get("model"), str) and resp_obj["model"] else None
        self._ensure_started(events, message_id=msg_id, model=resp_model)

        if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            delta = data.get("delta")
            if isinstance(delta, str) and delta:
                self._emit_thinking_delta(events, delta)
            return events

        if etype == "response.output_text.delta":
            delta = data.get("delta")
            if isinstance(delta, str) and delta:
                self._emit_text_delta(events, delta)
            return events

        if etype == "response.refusal.delta":
            delta = data.get("delta")
            if isinstance(delta, str) and delta:
                self._stop_reason = "refusal"
                self._emit_text_delta(events, delta)
            return events

        if etype == "response.output_item.added":
            item = data.get("item")
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or data.get("output_index") or len(self._tool_slots))
                state = self._tool_slots[key]
                call_id = item.get("call_id") or item.get("id")
                if isinstance(call_id, str) and call_id:
                    state.call_id = call_id
                name = item.get("name")
                if isinstance(name, str) and name:
                    state.name = name
                args = item.get("arguments")
                if isinstance(args, str) and args:
                    state.arg_chunks.append(args)
                if state.name and state.phase == "waiting" and self._active_slot is None:
                    self._open_tool_slot(events, state)
            return events

        if etype == "response.function_call_arguments.delta":
            key = str(data.get("item_id") or data.get("output_index") or "0")
            state = self._tool_slots[key]
            delta = data.get("delta")
            if isinstance(delta, str) and delta:
                self._tool_arguments(events, state, delta)
            return events

        if etype == "response.output_item.done":
            item = data.get("item")
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or data.get("output_index") or "0")
                state = self._tool_slots.get(key)
                if state is not None and state is self._active_slot:
                    self._close_open_block(events)
            return events

        if etype in ("response.completed", "response.incomplete"):
            if resp_obj is not None:
                status = resp_obj.get("status")
                if status in ("failed", "cancelled"):
                    return self._emit_error({"type": "server_error", "message": f"Upstream response {status}."})
                incomplete = resp_obj.get("incomplete_details")
                reason = incomplete.get("reason") if isinstance(incomplete, Mapping) else None
                if self._stop_reason != "refusal":
                    if reason == "content_filter":
                        self._stop_reason = "refusal"
                    elif (etype == "response.incomplete" or status == "incomplete") and reason == "max_output_tokens":
                        self._stop_reason = "max_tokens"
                    elif self._has_tool_use:
                        self._stop_reason = "tool_use"
                    else:
                        self._stop_reason = "end_turn"
            events.extend(self.finish())
            return events

        return events


class GeminiSseToAnthropic(_AnthropicStreamBuilder):
    """Incremental translator from Google Gemini SSE chunks to Anthropic SSE events.

    Enforces strict thought-part isolation: Gemini parts with ``thought: true``
    produce only ``thinking`` / ``thinking_delta`` / ``signature_delta`` events
    and NEVER mark ``has_visible_content`` or emit plain ``text_delta`` events.
    """

    def __init__(self, *, model: str) -> None:
        super().__init__(model=model, default_id="msg_gemini_stream")
        self._call_counter = 0

    def feed_event(self, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Consume one parsed Gemini stream chunk JSON object and return ordered Anthropic SSE events."""
        if self._failed or self._finished:
            return []
        if data.get("error") is not None:
            return self._emit_error(data["error"])

        events: list[dict[str, Any]] = []
        raw_usage = data.get("usageMetadata")
        if isinstance(raw_usage, Mapping):
            prompt_tokens = _nonneg_int(raw_usage.get("promptTokenCount"), -1)
            cand_tokens = _nonneg_int(raw_usage.get("candidatesTokenCount"), -1)
            thought_tokens = _nonneg_int(raw_usage.get("thoughtsTokenCount"), -1)
            if prompt_tokens >= 0:
                self._input_tokens = prompt_tokens
            if cand_tokens >= 0 or thought_tokens >= 0:
                self._output_tokens = max(cand_tokens, 0) + max(thought_tokens, 0)
            cached = _nonneg_int(raw_usage.get("cachedContentTokenCount"), -1)
            if cached >= 0:
                self._cache_read_input_tokens = cached

        msg_id = data.get("responseId") if isinstance(data.get("responseId"), str) and data["responseId"] else None
        resp_model = data.get("modelVersion") if isinstance(data.get("modelVersion"), str) and data["modelVersion"] else None
        self._ensure_started(events, message_id=msg_id, model=resp_model)

        prompt_feedback = data.get("promptFeedback")
        if isinstance(prompt_feedback, Mapping) and isinstance(prompt_feedback.get("blockReason"), str) and prompt_feedback["blockReason"]:
            self._stop_reason = "refusal"

        candidates = data.get("candidates")
        if not isinstance(candidates, Sequence) or not candidates or not isinstance(candidates[0], Mapping):
            return events
        candidate = candidates[0]
        content = candidate.get("content") if isinstance(candidate.get("content"), Mapping) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), Sequence) else ()

        for part in parts:
            if not isinstance(part, Mapping):
                continue
            sig = part.get("thoughtSignature")
            sig_str = sig if isinstance(sig, str) and sig else None

            if part.get("thought") is True:
                thought_text = str(part.get("text") or "")
                if not thought_text and sig_str is None:
                    continue
                self._emit_thinking_delta(events, thought_text, signature=sig_str)
                continue

            if sig_str is not None:
                # Preserve thoughtSignature attached by Gemini to a subsequent non-thought part.
                self._emit_thinking_delta(events, "", signature=sig_str)

            if "functionCall" in part and isinstance(part["functionCall"], Mapping):
                fc = part["functionCall"]
                self._call_counter += 1
                args_json = _encode_json_arguments(fc.get("args", {}))
                self._open_tool_slot(events, _BufferedSlot(
                    call_id=str(fc.get("id") or f"toolu_gemini_{self._call_counter}"),
                    name=str(fc.get("name") or ""),
                    arg_chunks=[args_json] if args_json else [],
                ))
                self._close_open_block(events)
                continue

            text = part.get("text")
            if isinstance(text, str) and text:
                self._emit_text_delta(events, text)

        finish_reason = candidate.get("finishReason")
        if isinstance(finish_reason, str) and finish_reason:
            if self._stop_reason != "refusal":
                mapped = _GEMINI_FINISH_TO_ANTHROPIC.get(finish_reason, "end_turn")
                if mapped == "end_turn" and self._has_tool_use:
                    self._stop_reason = "tool_use"
                else:
                    self._stop_reason = mapped
        return events
