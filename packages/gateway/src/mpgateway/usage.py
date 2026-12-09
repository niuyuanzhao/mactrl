"""Usage normalization into disjoint token buckets."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def structured_usage(usage: Any) -> dict[str, int]:
    """Normalize Anthropic or OpenAI usage into ``{prompt, cache_read, cache_creation, completion, total}``.

    ``prompt`` is uncached input only. Anthropic ``input_tokens`` already excludes the
    cache buckets; OpenAI ``prompt_tokens`` includes ``*_tokens_details.cached_tokens``,
    which is subtracted so cached tokens are never counted twice.
    """
    if not isinstance(usage, Mapping):
        return {"prompt": 0, "cache_read": 0, "cache_creation": 0, "completion": 0, "total": 0}
    cache_read = _as_int(usage.get("cache_read_input_tokens"))
    cache_creation = _as_int(usage.get("cache_creation_input_tokens"))
    if not cache_read:
        for details_key in ("prompt_tokens_details", "input_tokens_details"):
            details = usage.get(details_key)
            if isinstance(details, Mapping):
                nested = _as_int(details.get("cached_tokens"))
                if nested:
                    cache_read = nested
                    break
    raw_input = _as_int(usage.get("input_tokens"))
    raw_prompt = _as_int(usage.get("prompt_tokens"))
    if raw_input:
        prompt = raw_input
    elif raw_prompt:
        prompt = max(raw_prompt - cache_read, 0)
    else:
        prompt = 0
    completion = _as_int(usage.get("completion_tokens")) or _as_int(usage.get("output_tokens"))
    return {
        "prompt": prompt, "cache_read": cache_read, "cache_creation": cache_creation, "completion": completion,
        "total": prompt + cache_read + cache_creation + completion,
    }
