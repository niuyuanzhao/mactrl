"""Translation gateway client: fixed server-built Messages requests for text, page stages, geometry, and furniture."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping, Sequence
from importlib import resources
import json
import math
import re
from typing import Any

import httpx

from mpcore.http_guard import EgressPolicy, create_pinned_transport, resolve_egress_url
from mpdocuments.live_ops import LiveOpError

DEFAULT_GATEWAY_URL = "http://127.0.0.1:9223/v1/messages"
DEFAULT_MODEL = "translate"
TARGETS = frozenset({"zh-Hans"})
IMAGE_MIME = frozenset({"image/png", "image/jpeg"})
MAX_TEXT_ITEMS = 16
MAX_TEXT_CHARS = 6_000
MAX_IMAGE_B64 = 4 * 1024 * 1024
MAX_PREV_TAIL = 2_000
S2_MAX_BLOCKS = 64
S2_MAX_CHARS = 40_000
S2_MAX_CTX = 1_200
TEXT_CONCURRENCY = 6
PAGE_CONCURRENCY = 6
S2_CONCURRENCY = 3
FURNITURE_CONCURRENCY = 5
PAGE_MAX_TOKENS = 12_000
PAGE_TIMEOUT_S = 150.0
S2_MAX_TOKENS = 12_000
S2_TIMEOUT_S = 150.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_ABBREV_END_RE = re.compile(r"(?:\b[A-Z][a-z]{0,3}|\bet al|\bvs|\bcf|\be\.g|\bi\.e)\.$")
_SENTENCE_END = ".!?\u3002\uff01?\u300d\u300f\u201d\"')]}"


def load_prompt(name: str) -> str:
    """Return a packaged system prompt text file from ``mpdocuments/prompts`` verbatim."""
    if not re.fullmatch(r"[a-z0-9_]+\.txt", name):
        raise ValueError("prompt names are lowercase .txt basenames")
    return resources.files("mpdocuments").joinpath("prompts", name).read_text(encoding="utf-8")


TEXT_SYSTEM = load_prompt("translate_text.txt")
S1_SYSTEM = load_prompt("stage1_transcribe.txt")
S2_SYSTEM = load_prompt("stage2_translate.txt")
GEO_SYSTEM = load_prompt("figure_geometry.txt")
FURN_SYSTEM = load_prompt("furniture_body.txt")
FURN_ASK_SYSTEM = load_prompt("furniture_ask.txt")


def ends_complete(tail: str) -> bool:
    """Return True when the previous page's tail ends a sentence, so no continuation context is sent."""
    stripped = (tail or "").rstrip()
    if not stripped:
        return True
    if stripped[-1] in _SENTENCE_END:
        return not _ABBREV_END_RE.search(stripped)
    return stripped.endswith("$$") or stripped.endswith("|")


def _json_span(raw_text: str | None) -> Any:
    text = (raw_text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


def parse_figure_geometry(raw_text: str | None) -> list[dict[str, float]]:
    """Parse a figure-geometry reply into page-percentage rectangles (scale decided once per reply)."""
    payload = _json_span(raw_text)
    figures = payload.get("figures") if isinstance(payload, dict) else None
    if not isinstance(figures, list):
        return []
    items = [item for item in figures[:12] if isinstance(item, dict)]

    def rect(item: dict[str, Any]) -> list[float] | None:
        try:
            values = [float(item[k]) for k in ("left", "top", "right", "bottom")]
        except (KeyError, TypeError, ValueError):
            return None
        return values if all(math.isfinite(v) for v in values) else None

    rscale = 10.0 if any(v > 100 for item in items for v in (rect(item) or ())) else 1.0
    out: list[dict[str, float]] = []
    for item in items:
        values = rect(item)
        if values is not None:
            left, top, right, bottom = (v / rscale for v in values)
            if not (0 <= left < right <= 100) or not (0 <= top < bottom <= 100):
                continue
            if right - left <= 0.5 or bottom - top <= 0.5:
                continue
            out.append({"top": round(top, 2), "height": round(bottom - top, 2),
                        "left": round(left, 2), "width": round(right - left, 2)})
            continue
        try:
            top, height = float(item.get("top")), float(item.get("height"))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(top) and math.isfinite(height)):
            continue
        if top > 100 or height > 100:
            top, height = top / 10.0, height / 10.0
        if not (0 <= top < 100) or not (0.5 < height <= 100) or top + height > 101:
            continue
        out.append({"top": round(top, 2), "height": round(min(height, 100 - top), 2)})
    return out


def parse_body_box(raw_text: str | None) -> list[float] | None:
    """Parse a furniture body reply into [x, y, w, h] page fractions, or None when implausible."""
    payload = _json_span(raw_text)
    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        return None
    try:
        values = [float(body.get(k)) for k in ("left", "top", "right", "bottom")]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in values):
        return None
    scale = 1000.0 if max(values) > 100 else 100.0
    left, top, right, bottom = (v / scale for v in values)
    if not (0 <= left < right <= 1.0) or not (0 <= top < bottom <= 1.0):
        return None
    if (right - left) < 0.2 or (bottom - top) < 0.2:
        return None
    return [round(left, 5), round(top, 5), round(right - left, 5), round(bottom - top, 5)]


def parse_verdict(raw_text: str | None) -> str | None:
    """Parse a furniture follow-up reply into "content", "furniture", or None when unreadable."""
    payload = _json_span(raw_text)
    verdict = payload.get("verdict") if isinstance(payload, dict) else None
    return verdict if verdict in ("content", "furniture") else None


def _bad(detail: str) -> LiveOpError:
    return LiveOpError(400, "bad_request", detail)


def _image_block(image_b64: str, mime: str) -> dict[str, Any]:
    return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": image_b64}}


class TranslateGatewayClient:
    """Async Messages-API client whose request bodies are built server-side; clients supply content only."""

    def __init__(
        self,
        base_url: str = DEFAULT_GATEWAY_URL,
        model: str = DEFAULT_MODEL,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        allowed_hosts: Sequence[str] = ("127.0.0.1", "localhost", "::1"),
        text_concurrency: int = TEXT_CONCURRENCY,
        page_concurrency: int = PAGE_CONCURRENCY,
        stage2_concurrency: int = S2_CONCURRENCY,
        furniture_concurrency: int = FURNITURE_CONCURRENCY,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        cleaned = base_url.rstrip("/")
        target = cleaned if cleaned.endswith("/v1/messages") else f"{cleaned}/v1/messages"
        policy = EgressPolicy(
            allow_private=True,
            allowed_hosts=frozenset(allowed_hosts),
            allowed_schemes=frozenset({"http", "https"}),
        )
        decision = resolve_egress_url(target, policy=policy, resolve_dns=False)
        if not decision.allowed:
            raise ValueError(f"Translation gateway URL rejected by egress policy: {decision.reason}")
        self._policy = policy
        self._url = decision.url
        self._model = model.strip()
        self._transport = transport
        self._caps = {
            "text": max(1, int(text_concurrency)),
            "page": max(1, int(page_concurrency)),
            "stage2": max(1, int(stage2_concurrency)),
            "furniture": max(1, int(furniture_concurrency)),
        }
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sems: dict[str, asyncio.Semaphore] = {}

    def _semaphore(self, lane: str) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._sems = {name: asyncio.Semaphore(cap) for name, cap in self._caps.items()}
        return self._sems[lane]

    def _post_pinned_sync(
        self, decision: Any, payload: dict[str, Any], headers: dict[str, str], timeout: float,
    ) -> tuple[int, bytes, bool]:
        pinned = create_pinned_transport(decision)
        try:
            with httpx.Client(transport=pinned, timeout=timeout, trust_env=False, follow_redirects=False) as client:
                with client.stream("POST", decision.url, json=payload, headers=headers) as response:
                    buf = bytearray()
                    for chunk in response.iter_bytes():
                        if len(buf) + len(chunk) > _MAX_RESPONSE_BYTES:
                            return response.status_code, b"", True
                        buf.extend(chunk)
                    return response.status_code, bytes(buf), False
        finally:
            pinned.close()

    async def _post_injected(
        self, url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float,
    ) -> tuple[int, bytes, bool]:
        async with httpx.AsyncClient(
            transport=self._transport, timeout=timeout, trust_env=False, follow_redirects=False,
        ) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(buf) + len(chunk) > _MAX_RESPONSE_BYTES:
                        return response.status_code, b"", True
                    buf.extend(chunk)
                return response.status_code, bytes(buf), False

    async def _message(
        self, *, system: str, content: Any, max_tokens: int, lane: str, timeout: float,
    ) -> dict[str, Any]:
        """Send one request; never raises. Returns {"ok": True, "text"} or {"ok": False, "error", ...}."""
        payload = {
            "model": self._model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": content}],
        }
        headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
        async with self._semaphore(lane):
            decision = await asyncio.to_thread(
                resolve_egress_url, self._url, policy=self._policy, resolve_dns=(self._transport is None),
            )
            if not decision.allowed:
                return {"ok": False, "error": "egress_denied", "detail": decision.reason}
            try:
                if self._transport is not None:
                    status, raw, overflow = await self._post_injected(decision.url, payload, headers, timeout)
                else:
                    status, raw, overflow = await asyncio.to_thread(
                        self._post_pinned_sync, decision, payload, headers, timeout,
                    )
            except httpx.HTTPError as exc:
                return {"ok": False, "error": "transport", "detail": type(exc).__name__}
        if overflow:
            return {"ok": False, "error": "response_too_large"}
        if status != 200:
            return {"ok": False, "error": f"upstream_{status}", "detail": raw[:200].decode("utf-8", "replace")}
        try:
            body = json.loads(raw)
            # Only text blocks: reasoning models may emit thinking blocks that must never become output.
            text = "".join(
                block.get("text", "") for block in body.get("content", [])
                if isinstance(block, Mapping) and block.get("type") == "text"
            ).strip()
        except (ValueError, AttributeError, TypeError):
            return {"ok": False, "error": "bad_response"}
        if not text:
            return {"ok": False, "error": "empty"}
        return {"ok": True, "text": text}

    async def translate(self, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """Dispatch POST /api/translate: texts (stage 0), page image (stage 1), blocks (stage 2), geometry (stage 3)."""
        if not isinstance(payload, Mapping):
            raise _bad("invalid json")
        if payload.get("target", "zh-Hans") not in TARGETS:
            raise _bad("unsupported target")
        try:
            stage = int(payload.get("stage") or 0)
        except (TypeError, ValueError):
            stage = -1
        if stage not in (0, 1, 2, 3):
            raise _bad("stage must be 1, 2 or 3")
        if stage == 2:
            return await self._stage2(payload)
        if payload.get("image") is not None:
            return await self._page(payload, stage)
        if stage in (1, 3):
            raise _bad(f"stage {stage} requires an image")
        return await self._texts(payload)

    async def _texts(self, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        texts = payload.get("texts")
        if not isinstance(texts, list) or not texts or len(texts) > MAX_TEXT_ITEMS:
            raise _bad(f"texts must be 1..{MAX_TEXT_ITEMS} items")
        for text in texts:
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
                raise _bad(f"each text must be 1..{MAX_TEXT_CHARS} chars")
        results = await asyncio.gather(*(
            self._message(system=TEXT_SYSTEM, content=text, max_tokens=4000, lane="text", timeout=90.0)
            for text in texts
        ))
        if all(result.get("error") == "transport" for result in results):
            return 503, {"error": "upstream_unreachable"}
        return 200, {"results": list(results)}

    async def _page(self, payload: Mapping[str, Any], stage: int) -> tuple[int, dict[str, Any]]:
        image = payload.get("image")
        mime = payload.get("mime", "image/jpeg")
        textlayer = payload.get("textlayer") or ""
        prev_tail = payload.get("prev_tail") or ""
        if not isinstance(image, str) or not image:
            raise _bad("image must be base64 str")
        if mime not in IMAGE_MIME:
            raise _bad(f"mime must be one of {sorted(IMAGE_MIME)}")
        if len(image) > MAX_IMAGE_B64:
            raise _bad(f"image too large (>{MAX_IMAGE_B64} b64 chars)")
        try:
            base64.b64decode(image, validate=True)
        except ValueError:
            raise _bad("image is not valid base64") from None
        if not isinstance(textlayer, str) or len(textlayer) > MAX_TEXT_CHARS * 4:
            raise _bad("textlayer too large")
        if not isinstance(prev_tail, str) or len(prev_tail) > MAX_PREV_TAIL:
            raise _bad("prev_tail too large")
        if stage == 3:
            result = await self._message(
                system=GEO_SYSTEM,
                content=[_image_block(image, mime), {"type": "text", "text": "Locate the figures on this page."}],
                max_tokens=500, lane="page", timeout=90.0,
            )
            if result.get("error") == "transport":
                return 503, {"error": "upstream_unreachable"}
            figures = parse_figure_geometry(result["text"]) if result.get("ok") else []
            return 200, {"ok": bool(result.get("ok")), "figures": figures}
        if stage != 1:
            raise _bad("image requires stage 1 or 3 (legacy stage-0 removed; reload)")
        head = f"TEXT LAYER:\n\n{textlayer}\n\n" if textlayer else ""
        if prev_tail and not ends_complete(prev_tail):
            head = f"CONTEXT \u2014 the previous page ended mid-flow with:\n---\n{prev_tail}\n---\n\n" + head
        result = await self._message(
            system=S1_SYSTEM,
            content=[_image_block(image, mime), {"type": "text", "text": head + "Transcribe this page."}],
            max_tokens=PAGE_MAX_TOKENS, lane="page", timeout=PAGE_TIMEOUT_S,
        )
        if result.get("error") == "transport":
            return 503, {"error": "upstream_unreachable"}
        return 200, {"results": [result]}

    async def _stage2(self, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        blocks = payload.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            raise _bad("blocks must be a non-empty list")
        if len(blocks) > S2_MAX_BLOCKS:
            raise _bad(f"too many blocks (>{S2_MAX_BLOCKS})")
        if not all(isinstance(block, str) and block for block in blocks):
            raise _bad("each block must be a non-empty string")
        if sum(len(block) for block in blocks) > S2_MAX_CHARS:
            raise _bad(f"blocks too large (>{S2_MAX_CHARS} chars total)")
        before = payload.get("ctx_before") or ""
        after = payload.get("ctx_after") or ""
        if not isinstance(before, str) or not isinstance(after, str) or len(before) > S2_MAX_CTX \
                or len(after) > S2_MAX_CTX:
            raise _bad(f"ctx too large (>{S2_MAX_CTX} chars)")
        # Ids are assigned here, never by the model, so a dropped block loses only itself.
        numbered = "\n".join(f"@@{index + 1}\n{block}" for index, block in enumerate(blocks))
        if before:
            numbered = f"@@CTX-BEFORE\n{before}\n\n" + numbered
        if after:
            numbered = numbered + f"\n\n@@CTX-AFTER\n{after}"
        result = await self._message(
            system=S2_SYSTEM, content=numbered, max_tokens=S2_MAX_TOKENS, lane="stage2", timeout=S2_TIMEOUT_S,
        )
        if result.get("error") == "transport":
            return 503, {"error": "upstream_unreachable"}
        return 200, {"results": [result]}

    async def probe_body_box(self, image_b64: str) -> list[float] | None:
        """Ask for the page body rectangle of a JPEG page image; returns [x, y, w, h] fractions or None."""
        result = await self._message(
            system=FURN_SYSTEM,
            content=[_image_block(image_b64, "image/jpeg"), {"type": "text", "text": "Find the body rectangle."}],
            max_tokens=400, lane="furniture", timeout=90.0,
        )
        return parse_body_box(result["text"]) if result.get("ok") else None

    async def probe_blob(self, image_b64: str, box: Sequence[float]) -> str | None:
        """Ask whether a rectangle ([x, y, w, h] fractions) of a JPEG page image is content or furniture."""
        x, y, w, h = (float(v) for v in box)
        rect = (f"Rectangle: left={round(x * 1000)}, top={round(y * 1000)}, "
                f"right={round((x + w) * 1000)}, bottom={round((y + h) * 1000)}.")
        result = await self._message(
            system=FURN_ASK_SYSTEM,
            content=[_image_block(image_b64, "image/jpeg"), {"type": "text", "text": rect}],
            max_tokens=100, lane="furniture", timeout=60.0,
        )
        return parse_verdict(result["text"]) if result.get("ok") else None
