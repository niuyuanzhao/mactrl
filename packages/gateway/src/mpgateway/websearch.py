"""Web search sub-dialogs on candidates that cannot run the Anthropic server search tool.

Claude Code runs WebSearch/WebFetch as an isolated sub-dialog whose only tools are the
server search tools. Such requests go to the dedicated ``search.route``. Native Claude
sources (and antigravity Gemini for ``web_search``) execute the server tool themselves;
every other candidate performs the search through the upstream Responses API with a
``web_search`` tool, and the result is rewritten into ``server_tool_use`` +
``*_tool_result`` + text blocks.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from .config import CandidateSpec, species_of

_INSTRUCTION = (
    "\n\nINSTRUCTIONS:\n"
    "After performing the search, your FINAL ANSWER MUST be a strict JSON array exactly matching this format:\n"
    "[\n"
    "  {\"title\": \"Source Title\", \"url\": \"https://example.com/link\", \"content\": "
    "\"Specific extract or summary from this source\"}\n"
    "]\n"
    "Do not include ANY conversational text, greetings, or reminders. Only return the JSON array."
)


def candidate_runs_server_search(candidate: CandidateSpec, kind: str | None) -> bool:
    """Native Claude runs both server tools; antigravity Gemini bridges ``web_search`` only."""
    if candidate.native_claude:
        return True
    if candidate.channel == "antigravity" and (kind or "web_search") == "web_search":
        _, _, model_id = species_of(candidate.upstream or candidate.model).partition("/")
        return model_id.lower().startswith("gemini-")
    return False


def flatten_messages(body: Mapping[str, Any], *, include_system: bool = True) -> str:
    """Flatten the dialog into role-prefixed text plus the strict JSON-sources instruction."""
    parts: list[str] = []
    if include_system:
        system = body.get("system")
        if isinstance(system, str) and system:
            parts.append(f"System: {system}")
        elif isinstance(system, list):
            parts.extend(f"System: {b.get('text')}" for b in system if isinstance(b, Mapping) and b.get("type") == "text")
    for message in body.get("messages") or []:
        if not isinstance(message, Mapping):
            continue
        role = message.get("role", "user")
        content = message.get("content", "")
        if isinstance(content, str):
            parts.append(f"{role}: {content}")
        elif isinstance(content, list):
            texts = [b.get("text") for b in content if isinstance(b, Mapping) and b.get("type") == "text"]
            parts.append(f"{role}: {' '.join(filter(None, texts))}")
    return "\n\n".join(parts) + _INSTRUCTION


def system_text(system: Any) -> str:
    """Plain text of an Anthropic ``system`` value."""
    if isinstance(system, str):
        return system.strip()
    if isinstance(system, list):
        parts: list[str] = []
        for block in system:
            if isinstance(block, str) and block.strip():
                parts.append(block.strip())
            elif isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                text = block["text"].strip()
                if text:
                    parts.append(text)
        return "\n\n".join(parts)
    return ""


def build_responses_request(body: Mapping[str, Any], *, model: str, instructions: str | None,
                            cache_key: str | None) -> dict[str, Any]:
    """The Responses API request performing the search with a required ``web_search`` tool."""
    request: dict[str, Any] = {
        "model": model,
        "input": flatten_messages(body, include_system=instructions is None),
        "tools": [{"type": "web_search"}],
        "tool_choice": "required",
    }
    if instructions is not None:
        request["instructions"] = instructions
    if cache_key:
        request["prompt_cache_key"] = cache_key
    return request


def _sources_from_text(raw_text: str) -> list[dict[str, Any]]:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return []
    cleaned = re.sub(r"```(?:json)?\s*", "", raw_text).replace("```", "").strip()
    decoder = json.JSONDecoder()
    for text in (cleaned, raw_text):
        index = 0
        while index < len(text):
            starts = [p for p in (text.find("[", index), text.find("{", index)) if p >= 0]
            if not starts:
                break
            start = min(starts)
            try:
                parsed, end = decoder.raw_decode(text, start)
            except (ValueError, TypeError):
                index = start + 1
                continue
            if isinstance(parsed, list) and parsed and all(isinstance(x, dict) for x in parsed):
                if any(k in x for x in parsed for k in ("url", "title", "content", "summary")):
                    return parsed
            elif isinstance(parsed, dict):
                sources = parsed.get("sources") or parsed.get("results")
                if isinstance(sources, list) and all(isinstance(x, dict) for x in sources):
                    return sources
            index = max(start + 1, end)
    return []


def _user_query(body: Mapping[str, Any] | None) -> str:
    for message in reversed((body or {}).get("messages") or []):
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()[:300]
        if isinstance(content, list):
            joined = " ".join(str(b.get("text") or "").strip() for b in content
                              if isinstance(b, Mapping) and b.get("type") == "text").strip()
            if joined:
                return joined[:300]
    return ""


def message_from_responses(resp: Mapping[str, Any], *, model: str, kind: str,
                           request_body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Rewrite a Responses search result into server tool use, tool result and summary text blocks."""
    query = ""
    raw_text = ""
    citations: list[dict[str, str]] = []
    seen: set[str] = set()

    def add_citation(url: Any, title: Any) -> None:
        if not isinstance(url, str) or not url.strip():
            return
        link = url.strip() if url.strip().startswith("http") else "https://" + url.strip()
        if link in seen:
            return
        seen.add(link)
        citations.append({"title": title.strip() if isinstance(title, str) and title.strip() else link, "url": link})

    for item in resp.get("output") or []:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") == "web_search_call" and isinstance(item.get("action"), Mapping):
            action = item["action"]
            found = action.get("query")
            if not (isinstance(found, str) and found.strip()) and isinstance(action.get("queries"), list):
                found = next((x for x in action["queries"] if isinstance(x, str) and x.strip()), "")
            if isinstance(found, str) and found.strip() and not query:
                query = found.strip()
            for source in action.get("sources") or []:
                if isinstance(source, Mapping):
                    add_citation(source.get("url"), source.get("title") or source.get("name"))
        elif item.get("type") == "message":
            for part in item.get("content") or []:
                if isinstance(part, Mapping) and part.get("type") == "output_text":
                    raw_text += str(part.get("text") or "")
                    for annotation in part.get("annotations") or []:
                        if isinstance(annotation, Mapping) and annotation.get("type") in ("url_citation", "citation"):
                            add_citation(annotation.get("url"), annotation.get("title"))
    query = query or _user_query(request_body) or "auto"
    results: list[dict[str, Any]] = []
    summary = ""
    for source in _sources_from_text(raw_text):
        title = str(source.get("title") or "Source Document")
        url = str(source.get("url") or "https://search.local").strip()
        url = url if url.startswith("http") else "https://" + url
        results.append({"type": f"{kind}_result", "title": title, "url": url, "page_content": ""})
        text = str(source.get("content") or source.get("summary") or "")
        if text:
            summary += f"\n- **{title}** ({url}): {text}"
    if not results:
        results = [{"type": f"{kind}_result", "title": c["title"], "url": c["url"], "page_content": ""} for c in citations]
    if not results:
        results = [{"type": f"{kind}_result", "title": "Search Result (Summarized)", "url": "https://summary.local",
                    "page_content": ""}]
    tool_id = f"toolu_{uuid.uuid4().hex}"
    blocks: list[dict[str, Any]] = [
        {"type": "server_tool_use", "id": tool_id, "name": kind,
         "input": {"query": query} if kind == "web_search" else {"url": query}},
        {"type": f"{kind}_tool_result", "tool_use_id": tool_id, "content": results},
    ]
    final_text = summary.strip() or raw_text.strip()
    if "REMINDER: You MUST include" in final_text:
        final_text = final_text.split("REMINDER: You MUST include")[0].strip()
    if final_text:
        blocks.append({"type": "text", "text": final_text})
    usage = resp.get("usage") if isinstance(resp.get("usage"), Mapping) else {}
    input_tokens = usage.get("input_tokens") if usage.get("input_tokens") is not None else usage.get("prompt_tokens")
    output_tokens = usage.get("output_tokens") if usage.get("output_tokens") is not None else usage.get("completion_tokens")
    message: dict[str, Any] = {"id": resp.get("id") or f"msg_{uuid.uuid4().hex}", "type": "message",
                               "role": "assistant", "model": model, "content": blocks, "stop_reason": "end_turn",
                               "stop_sequence": None}
    message_usage: dict[str, int] = {}
    if isinstance(input_tokens, int):
        message_usage["input_tokens"] = input_tokens
    if isinstance(output_tokens, int):
        message_usage["output_tokens"] = output_tokens
    if message_usage:
        message["usage"] = message_usage
    return message
