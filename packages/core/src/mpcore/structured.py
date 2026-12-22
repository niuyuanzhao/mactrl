"""Read-only helpers for bounded text and provider envelopes."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, NamedTuple


class EnvelopeBlockRef(NamedTuple):
    """Original block and optional text at a wire path (keys and zero-based indices)."""

    path: tuple[str | int, ...]
    role: str
    kind: str
    block: Any
    text: str | None


def head_tail_clip(
    text: str, *, max_chars: int, head_ratio: float = 0.5, marker: str = "\n...\n",
    prefix: str = "", suffix: str = "", min_inner: int = 0,
) -> str | None:
    """Fit affixes and text in a character budget, or decline an undersized window."""
    if max_chars < 0 or min_inner < 0 or not 0 <= head_ratio <= 1:
        raise ValueError("Invalid clipping bounds or head ratio.")
    room = max_chars - len(prefix) - len(suffix)
    if room < min_inner:
        return None
    if len(text) <= room:
        return prefix + text + suffix
    room -= len(marker)
    if room < min_inner:
        return None
    head = int(room * head_ratio)
    tail = room - head
    return prefix + text[:head] + marker + (text[-tail:] if tail else "") + suffix


_DIALECTS = {"anthropic": "anthropic", "chat": "chat", "openai_chat": "chat",
             "responses": "responses", "openai_responses": "responses"}
_ROLES = {
    "anthropic": ("system", "user", "assistant"),
    "chat": ("system", "developer", "user", "assistant", "tool", "function"),
    "responses": ("system", "developer", "user", "assistant"),
}
_TEXT_FIELDS = {"text": "text", "input_text": "text", "output_text": "text", "refusal": "refusal"}


def walk_envelope_blocks(
    payload: Mapping[str, Any], *, dialect: str = "anthropic", strict: bool = False,
) -> Iterator[EnvelopeBlockRef]:
    """Walk recognized wire containers without copying blocks or entering opaque tool inputs.

    Strict mode rejects structural errors at their wire path; validation of known
    kinds, roles in context, signatures and tool arguments remains with callers.
    """
    protocol = _DIALECTS.get(dialect)
    if protocol is None:
        raise ValueError("Unknown envelope dialect.")

    def malformed(path: tuple[str | int, ...]) -> None:
        if strict:
            raise ValueError("Malformed envelope at /" + "/".join(map(str, path)))

    def sequence(value: Any, path: tuple[str | int, ...]) -> Sequence[Any]:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return value
        malformed(path)
        return ()

    def blocks(value: Any, path: tuple[str | int, ...], role: str) -> Iterator[EnvelopeBlockRef]:
        if isinstance(value, str):
            yield EnvelopeBlockRef(path, role, "text", value, value)
            return
        for index, block in enumerate(sequence(value, path)):
            at = (*path, index)
            if isinstance(block, str) and not strict:
                yield EnvelopeBlockRef(at, role, "text", block, block)
            elif isinstance(block, Mapping):
                yield from part(block, at, role)
            else:
                malformed(at)

    def part(block: Mapping[str, Any], path: tuple[str | int, ...], role: str) -> Iterator[EnvelopeBlockRef]:
        kind = block.get("type")
        if not strict and kind is None and isinstance(block.get("text"), str):
            kind = "text"
        if not isinstance(kind, str) or not kind:
            malformed((*path, "type"))
            return
        field = _TEXT_FIELDS.get(kind)
        text = block.get(field) if field else None
        if field and not isinstance(text, str):
            malformed((*path, field))
            text = None
        yield EnvelopeBlockRef(path, role, kind, block, text)
        if protocol == "anthropic" and kind == "tool_result" and "content" in block:
            yield from blocks(block["content"], (*path, "content"), role)
        if protocol == "responses" and kind == "function_call_output":
            yield from blocks(block.get("output"), (*path, "output"), role)

    if not isinstance(payload, Mapping):
        malformed(())
        return
    preamble = {"anthropic": "system", "responses": "instructions"}.get(protocol)
    if preamble is not None and preamble in payload:
        yield from blocks(payload[preamble], (preamble,), "system")
    fields = ("input", "output") if protocol == "responses" else ("messages",)
    for field in fields:
        if field not in payload:
            continue
        items = payload[field]
        if field == "input" and isinstance(items, str):
            yield EnvelopeBlockRef((field,), "user", "text", items, items)
            continue
        for index, item in enumerate(sequence(items, (field,))):
            path = (field, index)
            if not isinstance(item, Mapping):
                malformed(path)
                continue
            kind, role = item.get("type"), item.get("role")
            if protocol == "responses" and kind is not None and kind != "message":
                assumed_role = "tool" if kind == "function_call_output" else (
                    "assistant" if field == "output" or kind == "function_call" else "user")
                yield from part(item, path, assumed_role)
                continue
            if not isinstance(role, str) or not role:
                malformed((*path, "role"))
                continue
            if role not in _ROLES[protocol]:
                malformed((*path, "role"))
            content = item.get("content")
            if not (protocol == "chat" and role == "assistant" and content is None):
                yield from blocks(content, (*path, "content"), role)
            if protocol != "chat":
                continue
            if "tool_calls" in item:
                calls = (*path, "tool_calls")
                for call_index, call in enumerate(sequence(item["tool_calls"], calls)):
                    at = (*calls, call_index)
                    if isinstance(call, Mapping):
                        yield from part(call, at, role)
                    else:
                        malformed(at)
            if "function_call" in item:
                call = item["function_call"]
                at = (*path, "function_call")
                if isinstance(call, Mapping):
                    yield EnvelopeBlockRef(at, role, "function_call", call, None)
                else:
                    malformed(at)
