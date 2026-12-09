"""Scoring backends, context cleanup, and Accessibility context lookup for the Rime helper."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from mpcore.process import ProcessResult, run_argv

from .rime_protocol import RerankRequest

DEFAULT_GATEWAY_URL = "http://127.0.0.1:9223"
DEFAULT_ROUTE = "im-model"
DEFAULT_API_KEY = "sk-local"
DEFAULT_HTTP_TIMEOUT_S = 10.0
_CATALOG = Path(__file__).with_name("rime_catalog") / "zh-Hans.json"
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
# First contiguous run of CJK ideographs (U+3400..U+9FFF), spaces, or ASCII letters and digits.
_CJK_ALNUM = re.compile(r"[\u3400-\u9fff A-Za-z0-9]+")
_LOOPBACK_NAMES = frozenset({"localhost"})

Runner = Callable[..., ProcessResult]


class RerankBackend(Protocol):
    """Scores a request's candidates in their original order."""

    name: str
    last_generated: str

    def score(self, request: RerankRequest) -> list[float]: ...


@cache
def load_catalog() -> Mapping[str, Any]:
    """Load the zh-Hans prompt and hint catalog shipped with the package."""
    return json.loads(_CATALOG.read_text(encoding="utf-8"))


def clean_context(text: str, min_run: int = 6) -> str:
    """Fold runs of at least ``min_run`` identical non-CJK characters (rulers, box drawing) to one."""
    if not text:
        return text
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        end = index
        while end < len(text) and text[end] == char:
            end += 1
        out.append(char if end - index >= min_run and ord(char) < 0x3000 else text[index:end])
        index = end
    return "".join(out)


class DeterministicBackend:
    """Rule-based scorer for smoke tests of the IPC plumbing without a model gateway."""

    name = "deterministic"

    def __init__(self) -> None:
        hints = load_catalog()["deterministic_hints"]
        self._pinyin_hints: Mapping[str, Sequence[str]] = hints["pinyin"]
        self._context_hints: Mapping[str, Sequence[str]] = hints["context"]
        self.last_generated = ""

    def score(self, request: RerankRequest) -> list[float]:
        surrounding = f"{request.context_before}\n{request.context_after}".lower()
        normalized = "".join(ch for ch in request.input.lower() if ch.isalpha())
        scores: list[float] = []
        for index, candidate in enumerate(request.candidates):
            score = -index * 0.001
            for text in self._pinyin_hints.get(normalized, ()):
                if candidate == text:
                    score += 5.0
                elif text in candidate or candidate in text:
                    score += 1.0
            for phrase, hints in self._context_hints.items():
                if candidate == phrase or phrase in candidate:
                    score += sum(0.8 for hint in hints if hint.lower() in surrounding)
            if request.context_before and candidate and candidate in request.context_before[-24:]:
                score -= 0.8
            if request.context_after and candidate and candidate in request.context_after[:24]:
                score -= 0.8
            if len(candidate) >= 2:
                score += 0.05
            scores.append(score)
        return scores


def _loopback_gateway(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host in _LOOPBACK_NAMES
    if parts.scheme not in ("http", "https") or not loopback or parts.username or parts.password:
        raise ValueError("Gateway URL must be an http(s) loopback URL without credentials.")
    return url.rstrip("/")


class GenerativeBackend:
    """Ask the local model gateway to parse the pinyin input into text (the backtick trigger).

    ``last_generated`` holds the cleaned text that ``generative_processor.lua`` reads from the
    response's ``generated`` field; ``score`` returns 100.0 for a candidate equal to it.
    """

    def __init__(
        self, route: str = DEFAULT_ROUTE, *, gateway_url: str = DEFAULT_GATEWAY_URL,
        api_key: str = DEFAULT_API_KEY, transport: httpx.BaseTransport | None = None,
    ) -> None:
        route = route.removeprefix("gen:")
        self.route = route or DEFAULT_ROUTE
        self.name = f"gen:{self.route}"
        self.last_generated = ""
        self._url = _loopback_gateway(gateway_url) + "/v1/messages"
        self._api_key = api_key
        self._transport = transport

    @staticmethod
    def clean_text(text: str) -> str:
        """Strip reasoning traces, label prefixes, outer punctuation, and trailing explanations."""
        if not text:
            return ""
        cleanup = load_catalog()["output_cleanup"]
        labels = "|".join(re.escape(word) for word in cleanup["label_words"])
        text = _THINK.sub("", text)
        text = re.sub(rf"^({labels})\s*[:\uff1a]\s*", "", text, flags=re.MULTILINE)
        text = text.strip().strip(cleanup["trim_characters"])
        match = _CJK_ALNUM.search(text)
        return match.group(0).strip() if match else text.strip()

    def build_prompt(self, request: RerankRequest) -> str:
        """Assemble the catalog prompt; candidate lines appear only when candidates exist."""
        prompt = load_catalog()["generative_prompt"]
        text = (
            prompt["header"]
            + (prompt["candidate_note"] if request.candidates else "")
            + prompt["context_before_label"] + (request.context_before or "")
            + prompt["context_after_label"] + (request.context_after or "")
            + prompt["input_label"] + (request.input or "")
        )
        if request.candidates:
            text += prompt["candidates_label"] + prompt["candidates_separator"].join(request.candidates[:8])
        return text

    def score(self, request: RerankRequest) -> list[float]:
        timeout = request.response_timeout
        if timeout is None or not math.isfinite(timeout) or timeout <= 0:
            timeout = DEFAULT_HTTP_TIMEOUT_S
        body = {
            "model": self.route,
            "messages": [{"role": "user", "content": self.build_prompt(request)}],
            "max_tokens": 128,
            "temperature": 0.1,
        }
        headers = {"Content-Type": "application/json", "x-api-key": self._api_key, "anthropic-version": "2023-06-01"}
        try:
            with httpx.Client(transport=self._transport, trust_env=False, timeout=timeout) as client:
                response = client.post(self._url, content=json.dumps(body).encode("utf-8"), headers=headers)
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # stdout stays reserved for generated text in one-shot runs.
            print(f"Generative API failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            self.last_generated = ""
            return [0.0 for _ in request.candidates]
        blocks = result.get("content") if isinstance(result, dict) else None
        text = "".join(
            block.get("text") or "" for block in blocks or ()
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
        cleaned = self.clean_text(text)
        self.last_generated = cleaned
        return [100.0 if cleaned and candidate == cleaned else 0.0 for candidate in request.candidates]


def backend_by_name(
    name: str, *, gateway_url: str = DEFAULT_GATEWAY_URL, api_key: str = DEFAULT_API_KEY,
    transport: httpx.BaseTransport | None = None,
) -> RerankBackend:
    """Resolve ``deterministic`` or ``gen:<route>``; unknown names raise ValueError."""
    if name == "deterministic":
        return DeterministicBackend()
    if name.startswith("gen:"):
        return GenerativeBackend(name, gateway_url=gateway_url, api_key=api_key, transport=transport)
    raise ValueError(f"Unknown rerank backend: {name!r}.")


@dataclass(frozen=True)
class AXContext:
    """Parsed output of the Accessibility context probe."""

    context_before: str
    context_after: str
    before_source: str
    after_source: str
    app_name: str
    bundle_id: str
    error: str | None


@dataclass(frozen=True)
class AXSettings:
    """Accessibility probe binary (None disables the probe), its timeout, and per-side cap."""

    binary: str | None = None
    timeout_s: float = 0.2
    max_chars: int = 96

    def __post_init__(self) -> None:
        if not (isinstance(self.timeout_s, (int, float)) and math.isfinite(self.timeout_s) and self.timeout_s > 0):
            raise ValueError("AX probe timeout must be a positive finite number of seconds.")
        if type(self.max_chars) is not int or self.max_chars <= 0:
            raise ValueError("AX context cap must be a positive integer.")


def _squash(text: str) -> str:
    return "".join(ch for ch in text if not ch.isspace())


def _variants(preedit_variants: Sequence[str]) -> list[str]:
    return sorted({v for v in preedit_variants if v}, key=len, reverse=True)


def strip_preedit_suffix(context_before: str, preedit_variants: Sequence[str]) -> str:
    """Remove a trailing preedit echo (pinyin or preview) from before-context, ignoring whitespace."""
    if not context_before or not preedit_variants:
        return context_before
    squashed = _squash(context_before)
    for variant in _variants(preedit_variants):
        if context_before.endswith(variant):
            return context_before[: -len(variant)].rstrip()
        target = _squash(variant)
        if target and squashed.endswith(target):
            keep, remaining = len(context_before), len(target)
            while keep > 0 and remaining > 0:
                keep -= 1
                if not context_before[keep].isspace():
                    remaining -= 1
            return context_before[:keep].rstrip()
    return context_before


def strip_preedit_prefix(context_after: str, preedit_variants: Sequence[str]) -> str:
    """Mirror of ``strip_preedit_suffix`` for after-context."""
    if not context_after or not preedit_variants:
        return context_after
    squashed = _squash(context_after)
    for variant in _variants(preedit_variants):
        if context_after.startswith(variant):
            return context_after[len(variant):].lstrip()
        target = _squash(variant)
        if target and squashed.startswith(target):
            consume, remaining = 0, len(target)
            while consume < len(context_after) and remaining > 0:
                if not context_after[consume].isspace():
                    remaining -= 1
                consume += 1
            return context_after[consume:].lstrip()
    return context_after


def probe_ax(binary: str | None, timeout_s: float, *, runner: Runner = run_argv) -> AXContext | None:
    """Run the probe binary; a missing binary, timeout, failure, or non-JSON output yields None."""
    if not binary or not os.path.exists(binary):
        return None
    try:
        result = runner([binary], timeout=timeout_s)
    except OSError:
        return None
    if result.timed_out or (result.returncode != 0 and not result.stdout):
        return None
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    return AXContext(
        context_before=str(payload.get("context_before") or ""),
        context_after=str(payload.get("context_after") or ""),
        before_source=str(payload.get("before_source") or "none"),
        after_source=str(payload.get("after_source") or "none"),
        app_name=str(payload.get("app_name") or ""),
        bundle_id=str(payload.get("bundle_id") or ""),
        error=str(error) if error is not None else None,
    )


def resolve_context(
    fallback_before: str, fallback_after: str, preedit_variants: Sequence[str], settings: AXSettings,
    *, runner: Runner = run_argv,
) -> tuple[str, str, dict[str, Any]]:
    """Prefer probe text with preedit echoes removed; fall back per side to the request context."""
    info: dict[str, Any] = {"source": "fallback"}
    result = probe_ax(settings.binary, settings.timeout_s, runner=runner)
    if result is None or result.error:
        if result is not None:
            info["ax_error"] = result.error
        return fallback_before, fallback_after, info
    before = strip_preedit_suffix(result.context_before, preedit_variants)[-settings.max_chars:]
    after = strip_preedit_prefix(result.context_after, preedit_variants)[: settings.max_chars]
    if not before and not after:
        return fallback_before, fallback_after, info
    info.update({
        "source": "ax", "app_name": result.app_name, "bundle_id": result.bundle_id,
        "before_source": result.before_source, "after_source": result.after_source,
    })
    if not before:
        before = fallback_before
        info["before_source"] = "fallback"
    if not after:
        after = fallback_after
        info["after_source"] = "fallback"
    return before, after, info
