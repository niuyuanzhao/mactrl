"""Image-to-text preprocessing for text-only candidates.

When a request carrying images reaches a candidate declared ``image: false``, every
unique image is described once by the configured preprocessing model and replaced in
place by stable text (``A [image] B`` becomes ``A [text] B``); later image-capable
candidates still receive the original body. Descriptions are cached on disk by image
digest, preprocessing model and prompt; raw image data is never written.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mpcore.fs import write_file_locked

from .config import bool_setting
from .shaping import is_image_block

DEFAULT_PROMPT = (
    "You are a vision-to-text preprocessing model for a coding agent. Convert the attached screenshot/image(s) "
    "into faithful text context. Do not solve the user's task. Extract visible text verbatim, including terminal "
    "output, errors, code, paths, filenames, UI labels, selected items, and highlighted regions. Then briefly "
    "describe the UI/layout and any visually important state. Return concise Markdown with sections: Visible "
    "text, UI/layout, Important details."
)


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha_json(value: Any) -> str:
    return _sha_text(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def _hash_base64(data: str) -> str:
    import base64

    raw = data.strip()
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        return hashlib.sha256(base64.b64decode(raw, validate=False)).hexdigest()
    except ValueError:
        return _sha_text(raw)


def image_digest(block: Mapping[str, Any]) -> str:
    """Stable digest of one image block (raw bytes, data URL payload or URL)."""
    media_type = str(block.get("media_type") or block.get("mime_type") or block.get("mime") or "")
    source = block.get("source")
    if isinstance(source, Mapping):
        media_type = str(source.get("media_type") or source.get("mime_type") or media_type or "")
        if isinstance(source.get("data"), str) and source["data"]:
            return _sha_json({"kind": "image-bytes", "media_type": media_type, "sha256": _hash_base64(source["data"])})
        if isinstance(source.get("url"), str) and source["url"]:
            return _sha_json({"kind": "image-url", "url": source["url"]})
    url = block.get("image_url")
    if isinstance(url, Mapping):
        url = url.get("url")
    if isinstance(url, str) and url:
        if url.startswith("data:"):
            return _sha_json({"kind": "image-bytes", "sha256": _hash_base64(url)})
        return _sha_json({"kind": "image-url", "url": url})
    normalized = {k: v for k, v in block.items() if k != "cache_control"}
    return _sha_json(normalized)


def collect_text_and_images(body: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Surrounding text (role-prefixed) and image blocks, including images inside tool results."""
    texts: list[str] = []
    images: list[dict[str, Any]] = []

    def walk(content: Any) -> None:
        if isinstance(content, str):
            if content.strip():
                texts.append(content.strip())
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, Mapping):
                    if is_image_block(block):
                        images.append(copy.deepcopy(dict(block)))
                    elif block.get("type") == "text" and isinstance(block.get("text"), str):
                        if block["text"].strip():
                            texts.append(block["text"].strip())
                    elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                        walk(block["content"])
                    elif isinstance(block.get("content"), str) and block["content"].strip():
                        texts.append(block["content"].strip())
                elif isinstance(block, str) and block.strip():
                    texts.append(block.strip())
        elif isinstance(content, Mapping):
            if is_image_block(content):
                images.append(copy.deepcopy(dict(content)))
            elif isinstance(content.get("text"), str) and content["text"].strip():
                texts.append(content["text"].strip())

    for message in body.get("messages") or []:
        if isinstance(message, Mapping):
            before = len(texts)
            walk(message.get("content"))
            if len(texts) > before:
                texts[before] = f"[{message.get('role') or 'user'}] {texts[before]}"
    return "\n\n".join(texts), images


def replacement_text(digest: str, text: str, cache_hit: bool) -> str:
    """The stable text inserted in place of one image."""
    return ("[Image attachment converted to text by vision preprocessor]\n"
            f"image_sha256: {digest}\nvision_cache: {'hit' if cache_hit else 'miss'}\n\n"
            f"{text.strip()}\n\n[/Image attachment converted to text]")


def replace_images(body: Mapping[str, Any], replacements: Mapping[str, str]) -> dict[str, Any]:
    """Deep-copy the body replacing each described image in place (appending to the first user turn if none matched)."""
    out = copy.deepcopy(dict(body))
    inserted = False

    def replace(content: Any) -> Any:
        nonlocal inserted
        if isinstance(content, list):
            new: list[Any] = []
            for block in content:
                if isinstance(block, Mapping) and is_image_block(block):
                    text = replacements.get(image_digest(block))
                    if text:
                        new.append({"type": "text", "text": text})
                        inserted = True
                    else:
                        new.append(block)
                elif isinstance(block, Mapping) and block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                    new.append({**block, "content": replace(block["content"])})
                else:
                    new.append(block)
            return new
        if isinstance(content, Mapping) and is_image_block(content):
            text = replacements.get(image_digest(content))
            if text:
                inserted = True
                return [{"type": "text", "text": text}]
        return content

    for message in out.get("messages") or []:
        if isinstance(message, dict):
            message["content"] = replace(message.get("content"))
    if not inserted and replacements:
        joined = "\n\n".join(replacements.values())
        messages = out.setdefault("messages", [])
        target = next((m for m in messages if isinstance(m, dict) and m.get("role") == "user"), None)
        if target is None:
            target = {"role": "user", "content": []}
            messages.insert(0, target)
        content = target.get("content")
        if isinstance(content, str):
            target["content"] = content + "\n\n" + joined
        elif isinstance(content, list):
            content.append({"type": "text", "text": joined})
        else:
            target["content"] = [{"type": "text", "text": joined}]
    return out


class VisionSettings:
    """The ``vision`` block of the route document."""

    def __init__(self, vision: Mapping[str, Any], *, data_dir: Path | None) -> None:
        self.raw = dict(vision)
        cache = vision.get("cache") or vision.get("preprocess_cache") or {}
        self.cache = dict(cache) if isinstance(cache, Mapping) else {}
        self.data_dir = data_dir

    @property
    def prompt(self) -> str:
        value = self.raw.get("preprocess_prompt")
        return value.strip() if isinstance(value, str) and value.strip() else DEFAULT_PROMPT

    @property
    def max_tokens(self) -> int:
        try:
            return int(self.raw.get("preprocess_max_tokens") or 2048)
        except (TypeError, ValueError):
            return 2048

    @property
    def cache_enabled(self) -> bool:
        return bool_setting(self.cache.get("enabled"), True) and self.cache_dir is not None

    @property
    def cache_dir(self) -> Path | None:
        configured = self.cache.get("dir") or self.cache.get("path")
        if configured:
            return Path(str(configured))
        return self.data_dir / "cache" / "vision_text" if self.data_dir is not None else None

    @property
    def prompt_version(self) -> str:
        return str(self.cache.get("prompt_version") or self.cache.get("version") or "v1")

    def cache_key(self, digest: str, candidate: str) -> str:
        """Cache key over image digest, preprocessing candidate, prompt hash and prompt version."""
        return _sha_json({"schema": 1, "image_digest": digest, "preprocess_candidate": candidate,
                          "prompt_sha256": _sha_text(self.prompt), "prompt_version": self.prompt_version})

    def load(self, key: str) -> str | None:
        """Cached description text, or ``None``."""
        if not self.cache_enabled or self.cache_dir is None:
            return None
        try:
            obj = json.loads((self.cache_dir / f"{key}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        text = obj.get("text") if isinstance(obj, Mapping) else None
        return text if isinstance(text, str) and text.strip() else None

    def save(self, key: str, digest: str, candidate: str, text: str) -> None:
        """Atomically store one description (best effort; failures leave the cache unchanged)."""
        if not self.cache_enabled or self.cache_dir is None:
            return
        record = {"schema": 1, "cache_key": key, "image_sha256": digest, "preprocess_candidate": candidate,
                  "prompt_sha256": _sha_text(self.prompt), "prompt_version": self.prompt_version,
                  "created_at": datetime.now(timezone.utc).isoformat(), "text": text}
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            write_file_locked(self.cache_dir / f"{key}.json",
                              json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8"),
                              mode="atomic", file_mode=0o600)
        except OSError:
            return

    def request_body(self, body: Mapping[str, Any], image: Mapping[str, Any], digest: str, model: str) -> dict[str, Any]:
        """The preprocessing request for one image with the surrounding text as context."""
        context, _ = collect_text_and_images(body)
        return {
            "model": model, "max_tokens": self.max_tokens, "stream": True,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": (f"{self.prompt}\n\nImage digest: {digest}\n"
                                          f"Original user/text context:\n{context or '[no surrounding text]'}\n\n"
                                          "Extract only the attached image into deterministic text. "
                                          "Use stable wording and do not solve the user's task.")},
                copy.deepcopy(dict(image)),
            ]}],
        }


def assistant_text(message: Mapping[str, Any]) -> str:
    """Concatenated text blocks of an answer."""
    return "".join(str(b.get("text") or "") for b in message.get("content") or []
                   if isinstance(b, Mapping) and b.get("type") == "text")
