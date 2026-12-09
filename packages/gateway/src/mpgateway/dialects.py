"""Client dialect hub: OpenAI Chat and Responses requests routed through the Messages pipeline.

Chat Completions and Responses clients reach every candidate by converting their
request into an Anthropic Messages request, running the normal route loop, and
converting the final Anthropic answer back into the client's object shape.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from typing import Any

_DEFAULT_MAX_TOKENS = 8192
_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls",
           "refusal": "content_filter", "pause_turn": "stop"}


def _image_block(url: Any) -> dict[str, Any] | None:
    if isinstance(url, Mapping):
        url = url.get("url")
    if not isinstance(url, str) or not url:
        return None
    if url.startswith("data:") and ";base64," in url:
        media, data = url[5:].split(";base64,", 1)
        return {"type": "image", "source": {"type": "base64", "media_type": media or "image/png", "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content
                       if isinstance(p, Mapping) and p.get("type") in ("text", "input_text", "output_text"))
    return ""


def _user_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, Mapping):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
            blocks.append({"type": "text", "text": part["text"]})
        elif kind in ("image_url", "input_image"):
            image = _image_block(part.get("image_url"))
            if image is not None:
                blocks.append(image)
        elif kind == "input_file" and isinstance(part.get("file_data"), str) and ";base64," in part["file_data"]:
            media, data = part["file_data"][5:].split(";base64,", 1)
            blocks.append({"type": "document", "source": {"type": "base64", "media_type": media, "data": data}})
    return blocks


def _arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
    except ValueError:
        return {"_raw": raw}
    return value if isinstance(value, dict) else {"value": value}


def _append(messages: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].extend(blocks)
    else:
        messages.append({"role": role, "content": list(blocks)})


def _tool_choice(choice: Any) -> dict[str, Any] | None:
    if choice in (None, "auto"):
        return {"type": "auto"} if choice == "auto" else None
    if choice == "none":
        return {"type": "none"}
    if choice == "required":
        return {"type": "any"}
    if isinstance(choice, Mapping):
        function = choice.get("function") if isinstance(choice.get("function"), Mapping) else choice
        name = function.get("name")
        if isinstance(name, str) and name:
            return {"type": "tool", "name": name}
    return None


def _common_fields(payload: Mapping[str, Any], out: dict[str, Any]) -> None:
    for key in ("temperature", "top_p", "metadata"):
        if key in payload:
            out[key] = payload[key]
    effort = payload.get("reasoning_effort")
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, Mapping) and isinstance(reasoning.get("effort"), str):
        effort = reasoning["effort"]
    if isinstance(effort, str) and effort:
        out["output_config"] = {"effort": effort}
        out["reasoning_effort"] = effort


def chat_request_to_anthropic(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Convert an OpenAI Chat Completions request into an Anthropic Messages request."""
    system: list[str] = []
    messages: list[dict[str, Any]] = []
    for message in payload.get("messages") or []:
        if not isinstance(message, Mapping):
            continue
        role = message.get("role")
        if role in ("system", "developer"):
            text = _text_of(message.get("content"))
            if text:
                system.append(text)
        elif role == "user":
            _append(messages, "user", _user_blocks(message.get("content")))
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = _text_of(message.get("content"))
            if text:
                blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                if isinstance(call, Mapping) and isinstance(call.get("function"), Mapping):
                    blocks.append({"type": "tool_use", "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex}"),
                                   "name": str(call["function"].get("name") or ""),
                                   "input": _arguments(call["function"].get("arguments"))})
            _append(messages, "assistant", blocks)
        elif role == "tool":
            _append(messages, "user", [{"type": "tool_result", "tool_use_id": str(message.get("tool_call_id") or ""),
                                        "content": _text_of(message.get("content")) or ""}])
    out: dict[str, Any] = {
        "model": payload.get("model"), "messages": messages,
        "max_tokens": payload.get("max_completion_tokens") or payload.get("max_tokens") or _DEFAULT_MAX_TOKENS,
        "stream": False,
    }
    if system:
        out["system"] = "\n\n".join(system)
    tools = [
        {"name": t["function"].get("name"), "description": t["function"].get("description") or "",
         "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
        for t in payload.get("tools") or []
        if isinstance(t, Mapping) and isinstance(t.get("function"), Mapping)
    ]
    if tools:
        out["tools"] = tools
    choice = _tool_choice(payload.get("tool_choice"))
    if choice is not None:
        out["tool_choice"] = choice
    stop = payload.get("stop")
    if isinstance(stop, str):
        out["stop_sequences"] = [stop]
    elif isinstance(stop, list):
        out["stop_sequences"] = [s for s in stop if isinstance(s, str)]
    _common_fields(payload, out)
    return out


def responses_request_to_anthropic(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Convert an OpenAI Responses request into an Anthropic Messages request."""
    messages: list[dict[str, Any]] = []
    system: list[str] = []
    if isinstance(payload.get("instructions"), str) and payload["instructions"]:
        system.append(payload["instructions"])
    items = payload.get("input")
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("type")
        role = item.get("role")
        if kind == "function_call":
            _append(messages, "assistant", [{"type": "tool_use", "id": str(item.get("call_id") or item.get("id") or ""),
                                             "name": str(item.get("name") or ""),
                                             "input": _arguments(item.get("arguments"))}])
        elif kind == "function_call_output":
            output = item.get("output")
            _append(messages, "user", [{"type": "tool_result", "tool_use_id": str(item.get("call_id") or ""),
                                        "content": output if isinstance(output, str) else json.dumps(output)}])
        elif role in ("system", "developer"):
            text = _text_of(item.get("content"))
            if text:
                system.append(text)
        elif role == "assistant":
            text = _text_of(item.get("content"))
            _append(messages, "assistant", [{"type": "text", "text": text}] if text else [])
        elif role == "user" or kind == "message":
            _append(messages, "user", _user_blocks(item.get("content")))
    out: dict[str, Any] = {
        "model": payload.get("model"), "messages": messages,
        "max_tokens": payload.get("max_output_tokens") or _DEFAULT_MAX_TOKENS, "stream": False,
    }
    if system:
        out["system"] = "\n\n".join(system)
    tools = [
        {"name": t.get("name"), "description": t.get("description") or "",
         "input_schema": t.get("parameters") or {"type": "object", "properties": {}}}
        for t in payload.get("tools") or [] if isinstance(t, Mapping) and t.get("type") == "function"
    ]
    if tools:
        out["tools"] = tools
    choice = _tool_choice(payload.get("tool_choice"))
    if choice is not None:
        out["tool_choice"] = choice
    _common_fields(payload, out)
    return out


def _usage_totals(message: Mapping[str, Any]) -> tuple[int, int, int]:
    usage = message.get("usage") if isinstance(message.get("usage"), Mapping) else {}

    def number(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    cached = number("cache_read_input_tokens")
    prompt = number("input_tokens") + cached + number("cache_creation_input_tokens")
    return prompt, number("output_tokens"), cached


def anthropic_to_chat_completion(message: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    """Convert a final Anthropic answer into a Chat Completions object."""
    content = [b for b in message.get("content") or [] if isinstance(b, Mapping)]
    text = "".join(str(b.get("text") or "") for b in content if b.get("type") == "text")
    reasoning = "".join(str(b.get("thinking") or "") for b in content if b.get("type") == "thinking")
    calls = [{"id": b.get("id"), "type": "function",
              "function": {"name": b.get("name"), "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}}
             for b in content if b.get("type") == "tool_use"]
    reply: dict[str, Any] = {"role": "assistant", "content": text or (None if calls else "")}
    if reasoning:
        reply["reasoning_content"] = reasoning
    if calls:
        reply["tool_calls"] = calls
    prompt, completion, cached = _usage_totals(message)
    return {
        "id": f"chatcmpl_{str(message.get('id') or uuid.uuid4().hex).removeprefix('msg_')}",
        "object": "chat.completion", "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": reply,
                     "finish_reason": _FINISH.get(str(message.get("stop_reason")), "stop")}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                  "prompt_tokens_details": {"cached_tokens": cached}},
    }


def anthropic_to_responses(message: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    """Convert a final Anthropic answer into a Responses object."""
    content = [b for b in message.get("content") or [] if isinstance(b, Mapping)]
    output: list[dict[str, Any]] = []
    text = "".join(str(b.get("text") or "") for b in content if b.get("type") == "text")
    if text:
        output.append({"id": f"msg_{uuid.uuid4().hex}", "type": "message", "status": "completed",
                       "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]})
    for block in content:
        if block.get("type") == "tool_use":
            output.append({"id": f"fc_{uuid.uuid4().hex}", "type": "function_call", "status": "completed",
                           "call_id": block.get("id"), "name": block.get("name"),
                           "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False)})
    prompt, completion, cached = _usage_totals(message)
    incomplete = message.get("stop_reason") == "max_tokens"
    out: dict[str, Any] = {
        "id": f"resp_{str(message.get('id') or uuid.uuid4().hex).removeprefix('msg_')}", "object": "response",
        "created_at": int(time.time()), "model": model, "status": "incomplete" if incomplete else "completed",
        "output": output, "output_text": text,
        "usage": {"input_tokens": prompt, "output_tokens": completion, "total_tokens": prompt + completion,
                  "input_tokens_details": {"cached_tokens": cached}},
    }
    if incomplete:
        out["incomplete_details"] = {"reason": "max_output_tokens"}
    return out


def _sse_frame(event: str | None, data: Mapping[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (f"event: {event}\n" if event else "").encode() + f"data: {payload}\n\n".encode()


class AnthropicToChatStream:
    """Translate Anthropic stream events into Chat Completions chunks as they arrive."""

    def __init__(self, *, model: str) -> None:
        self.model = model
        self.chunk_id = f"chatcmpl_{uuid.uuid4().hex}"
        self.created = int(time.time())
        self._tools: dict[int, int] = {}
        self._usage: dict[str, int] = {}
        self.finished = False

    def _chunk(self, delta: Mapping[str, Any], finish: str | None = None, **extra: Any) -> bytes:
        return _sse_frame(None, {"id": self.chunk_id, "object": "chat.completion.chunk", "created": self.created,
                                 "model": self.model, "choices": [{"index": 0, "delta": dict(delta),
                                                                   "finish_reason": finish}], **extra})

    def feed(self, kind: str, data: Mapping[str, Any]) -> list[bytes]:
        """Chunks for one Anthropic event."""
        index = data.get("index")
        if kind == "message_start":
            usage = (data.get("message") or {}).get("usage") if isinstance(data.get("message"), Mapping) else None
            self._usage.update({k: v for k, v in (usage or {}).items() if isinstance(v, int)})
            return [self._chunk({"role": "assistant"})]
        if kind == "content_block_start" and isinstance(data.get("content_block"), Mapping):
            block = data["content_block"]
            if block.get("type") == "tool_use" and type(index) is int:
                position = len(self._tools)
                self._tools[index] = position
                return [self._chunk({"tool_calls": [{"index": position, "id": block.get("id"), "type": "function",
                                                     "function": {"name": block.get("name"), "arguments": ""}}]})]
            if block.get("type") == "text" and block.get("text"):
                return [self._chunk({"content": block["text"]})]
            return []
        if kind == "content_block_delta" and isinstance(data.get("delta"), Mapping):
            delta = data["delta"]
            if delta.get("type") == "text_delta":
                return [self._chunk({"content": delta.get("text") or ""})]
            if delta.get("type") == "thinking_delta":
                return [self._chunk({"reasoning_content": delta.get("thinking") or ""})]
            if delta.get("type") == "input_json_delta" and index in self._tools:
                return [self._chunk({"tool_calls": [{"index": self._tools[index],
                                                     "function": {"arguments": delta.get("partial_json") or ""}}]})]
            return []
        if kind == "message_delta":
            usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
            self._usage.update({k: v for k, v in usage.items() if isinstance(v, int)})
            stop = (data.get("delta") or {}).get("stop_reason") if isinstance(data.get("delta"), Mapping) else None
            cached = self._usage.get("cache_read_input_tokens", 0)
            prompt = self._usage.get("input_tokens", 0) + cached + self._usage.get("cache_creation_input_tokens", 0)
            completion = self._usage.get("output_tokens", 0)
            return [self._chunk({}, _FINISH.get(str(stop), "stop"), usage={
                "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                "prompt_tokens_details": {"cached_tokens": cached}})]
        if kind == "message_stop":
            self.finished = True
            return [b"data: [DONE]\n\n"]
        return []


class AnthropicToResponsesStream:
    """Translate Anthropic stream events into OpenAI Responses events as they arrive."""

    def __init__(self, *, model: str) -> None:
        self.response = {"id": f"resp_{uuid.uuid4().hex}", "object": "response", "created_at": int(time.time()),
                         "model": model, "status": "in_progress", "output": []}
        self._seq = 0
        self._items: dict[int, dict[str, Any]] = {}
        self._usage: dict[str, int] = {}
        self.finished = False

    def _event(self, name: str, data: Mapping[str, Any]) -> bytes:
        self._seq += 1
        return _sse_frame(name, {"type": name, "sequence_number": self._seq, **data})

    def feed(self, kind: str, data: Mapping[str, Any]) -> list[bytes]:
        """Events for one Anthropic event."""
        index = data.get("index")
        if kind == "message_start":
            usage = (data.get("message") or {}).get("usage") if isinstance(data.get("message"), Mapping) else None
            self._usage.update({k: v for k, v in (usage or {}).items() if isinstance(v, int)})
            return [self._event("response.created", {"response": dict(self.response)}),
                    self._event("response.in_progress", {"response": dict(self.response)})]
        if kind == "content_block_start" and type(index) is int and isinstance(data.get("content_block"), Mapping):
            block = data["content_block"]
            position = len(self.response["output"])
            if block.get("type") == "text":
                item = {"id": f"msg_{uuid.uuid4().hex}", "type": "message", "status": "in_progress",
                        "role": "assistant", "content": [], "_text": ""}
            elif block.get("type") == "tool_use":
                item = {"id": f"fc_{uuid.uuid4().hex}", "type": "function_call", "status": "in_progress",
                        "call_id": block.get("id"), "name": block.get("name"), "arguments": ""}
            else:
                return []
            item["_position"] = position
            self._items[index] = item
            self.response["output"].append(item)
            public = {k: v for k, v in item.items() if not k.startswith("_")}
            out = [self._event("response.output_item.added", {"output_index": position, "item": public})]
            if item["type"] == "message":
                out.append(self._event("response.content_part.added", {
                    "item_id": item["id"], "output_index": position, "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []}}))
            return out
        if kind == "content_block_delta" and index in self._items and isinstance(data.get("delta"), Mapping):
            item, delta = self._items[index], data["delta"]
            if item["type"] == "message" and delta.get("type") == "text_delta":
                item["_text"] += delta.get("text") or ""
                return [self._event("response.output_text.delta", {
                    "item_id": item["id"], "output_index": item["_position"], "content_index": 0,
                    "delta": delta.get("text") or ""})]
            if item["type"] == "function_call" and delta.get("type") == "input_json_delta":
                item["arguments"] += delta.get("partial_json") or ""
                return [self._event("response.function_call_arguments.delta", {
                    "item_id": item["id"], "output_index": item["_position"], "delta": delta.get("partial_json") or ""})]
            return []
        if kind == "content_block_stop" and index in self._items:
            item = self._items[index]
            item["status"] = "completed"
            where = {"item_id": item["id"], "output_index": item["_position"]}
            out: list[bytes] = []
            if item["type"] == "message":
                part = {"type": "output_text", "text": item["_text"], "annotations": []}
                item["content"] = [part]
                out += [self._event("response.output_text.done", {**where, "content_index": 0, "text": item["_text"]}),
                        self._event("response.content_part.done", {**where, "content_index": 0, "part": part})]
            else:
                out.append(self._event("response.function_call_arguments.done", {**where, "arguments": item["arguments"]}))
            public = {k: v for k, v in item.items() if not k.startswith("_")}
            out.append(self._event("response.output_item.done", {"output_index": item["_position"], "item": public}))
            return out
        if kind == "message_delta":
            usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
            self._usage.update({k: v for k, v in usage.items() if isinstance(v, int)})
            stop = (data.get("delta") or {}).get("stop_reason") if isinstance(data.get("delta"), Mapping) else None
            if stop == "max_tokens":
                self.response["status"] = "incomplete"
                self.response["incomplete_details"] = {"reason": "max_output_tokens"}
            return []
        if kind == "message_stop":
            self.finished = True
            cached = self._usage.get("cache_read_input_tokens", 0)
            prompt = self._usage.get("input_tokens", 0) + cached + self._usage.get("cache_creation_input_tokens", 0)
            completion = self._usage.get("output_tokens", 0)
            if self.response["status"] == "in_progress":
                self.response["status"] = "completed"
            final = {**self.response, "output": [{k: v for k, v in item.items() if not k.startswith("_")}
                                                 for item in self.response["output"]],
                     "usage": {"input_tokens": prompt, "output_tokens": completion, "total_tokens": prompt + completion,
                               "input_tokens_details": {"cached_tokens": cached}}}
            return [self._event("response.completed", {"response": final})]
        return []
