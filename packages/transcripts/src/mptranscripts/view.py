"""Paginated chat-style projection of Claude Code transcripts (legacy ``/api/transcript/turns``)."""

from __future__ import annotations

import base64
import binascii
from collections import OrderedDict
import copy
from dataclasses import dataclass, field
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

from mpcore.fs import write_file_locked

from .sessions import SessionLocator, head_cwd
from .tail import TailScanResult, _decode_record, _read_window, _scan_jsonl

MAX_PREVIEW_CHARS = 2000
MAX_TOOL_TEXT_CHARS = 16000
_SCAN_BYTES = 32 * 1024 * 1024
_SCAN_RECORDS = 20000
_SCAN_ROUNDS = 4096
_MAX_CACHED_SESSIONS = 16
_MAX_PAGE = 200
_UNAVAILABLE_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR})
_ASSET_NAME_RE = re.compile(r"^[0-9a-f]{64}\.(png|jpg|jpeg|webp|gif)$")
_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}
_EXT_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
_HINT_KEYS = ("command", "file_path", "pattern", "query", "description", "question")


def sanitize_structured_value(value: Any, depth: int = 0) -> Any:
    """Bound tool inputs for display while preserving their structure."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= MAX_TOOL_TEXT_CHARS else value[:MAX_TOOL_TEXT_CHARS] + "\n…[truncated]"
    if depth >= 5:
        text = json.dumps(value, ensure_ascii=False, default=str)
        return text if len(text) <= MAX_TOOL_TEXT_CHARS else text[:MAX_TOOL_TEXT_CHARS] + "\n…[truncated]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 80:
                out["__truncated_keys__"] = len(value) - 80
                break
            out[str(key)] = sanitize_structured_value(item, depth + 1)
        return out
    if isinstance(value, list):
        items = [sanitize_structured_value(item, depth + 1) for item in value[:80]]
        if len(value) > 80:
            items.append(f"…[{len(value) - 80} more items]")
        return items
    return sanitize_structured_value(str(value), depth)


def preview_flags(record: dict[str, Any]) -> tuple[str, bool, bool, bool, str]:
    """Return the searchable plain-text preview and (image, thinking, tools) flags plus model."""
    message = record.get("message")
    model = ""
    content: Any = None
    if isinstance(message, dict):
        model = str(message.get("model") or "")
        content = message.get("content")
    parts: list[str] = []
    has_image = has_thinking = has_tools = False
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif kind == "thinking" and isinstance(block.get("thinking"), str):
                has_thinking = True
            elif kind == "image":
                has_image = True
                parts.append("[image]")
            elif kind == "tool_use":
                has_tools = True
                arguments = block.get("input")
                hint = ""
                if isinstance(arguments, dict):
                    hint = next(
                        (arguments[k].strip()[:180] for k in _HINT_KEYS
                         if isinstance(arguments.get(k), str) and arguments[k].strip()),
                        "",
                    )
                parts.append(f"[tool:{block.get('name') or ''} {hint}]".strip())
            elif kind == "tool_result":
                has_tools = True
                result = block.get("content")
                if isinstance(result, str) and result.strip():
                    parts.append(result[:320])
                elif isinstance(result, list):
                    for sub in result:
                        if isinstance(sub, dict) and sub.get("type") == "text" and isinstance(sub.get("text"), str):
                            parts.append(sub["text"][:320])
                        elif isinstance(sub, dict) and sub.get("type") == "image":
                            has_image = True
    preview = "\n".join(p.strip() for p in parts if p and p.strip())
    if len(preview) > MAX_PREVIEW_CHARS:
        preview = preview[: MAX_PREVIEW_CHARS - 1] + "…"
    return preview, has_image, has_thinking, has_tools, model


def pair_turns_for_chat(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach tool results to their tool_use blocks, drop pure receipt rows, merge adjacent assistant rows."""
    if not turns:
        return []
    paired = [copy.deepcopy(t) for t in turns]
    tool_use_by_id: dict[str, dict[str, Any]] = {}
    for turn in paired:
        for block in turn.get("blocks") or []:
            if block.get("type") == "tool_use" and block.get("id"):
                tool_use_by_id[block["id"]] = block
    consumed: set[int] = set()
    for index, turn in enumerate(paired):
        if turn.get("role") != "user" or not turn.get("blocks"):
            continue
        remaining: list[dict[str, Any]] = []
        last_paired: dict[str, Any] | None = None
        has_non_tool = False
        for block in turn["blocks"]:
            kind = block.get("type")
            if kind == "tool_result":
                target = tool_use_by_id.get(block.get("tool_use_id") or "")
                if target is not None:
                    target["result"] = {
                        "tool_use_id": block.get("tool_use_id") or "",
                        "is_error": bool(block.get("is_error")),
                        "text": block.get("text") or "",
                        "images": block.get("images") or [],
                    }
                    last_paired = target
                else:
                    remaining.append(block)
            elif kind == "subagent_ref" and last_paired is not None and not last_paired.get("subagent"):
                last_paired["subagent"] = dict(block)
            else:
                remaining.append(block)
                has_non_tool = True
        if not remaining and not has_non_tool:
            consumed.add(index)
        else:
            turn["blocks"] = remaining
    out: list[dict[str, Any]] = []
    for index, turn in enumerate(paired):
        if index in consumed or not turn.get("blocks"):
            continue
        if out and turn.get("role") == "assistant" and out[-1].get("role") == "assistant":
            prev = out[-1]
            prev.setdefault("merged_uuids", [prev.get("uuid") or ""]).append(turn.get("uuid") or "")
            prev["blocks"].extend(turn["blocks"])
            for key in ("model", "stop_reason", "ts"):
                if turn.get(key):
                    prev[key] = turn[key]
            if isinstance(turn.get("usage"), dict):
                usage = prev.get("usage") if isinstance(prev.get("usage"), dict) else {}
                for key, value in turn["usage"].items():
                    if isinstance(value, int):
                        usage[key] = int(usage.get(key) or 0) + value
                prev["usage"] = usage
            continue
        out.append(turn)
    return out


def _extract_usage(record: dict[str, Any]) -> dict[str, int] | None:
    message = record.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict):
        return None
    out = {
        key: usage[key]
        for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        if isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool)
    }
    return out or None


def _extract_stop_reason(record: dict[str, Any]) -> str:
    message = record.get("message")
    reason = message.get("stop_reason") if isinstance(message, dict) else None
    return reason if isinstance(reason, str) else ""


@dataclass
class _SessionIndex:
    path: str
    cursor: TailScanResult | None = None
    rows: list[dict[str, Any]] = field(default_factory=list)
    title: str = ""
    custom_title: str = ""
    project_cwd: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)


class TranscriptView:
    """Incrementally indexed, paginated chat projection of main and subagent transcripts."""

    def __init__(self, locator: SessionLocator, asset_root: Path | str) -> None:
        self._locator = locator
        self._asset_root = Path(asset_root)
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, _SessionIndex] = OrderedDict()

    @property
    def locator(self) -> SessionLocator:
        """Return the session locator used to resolve transcript files."""
        return self._locator

    def save_image_asset(self, data_b64: str, media_type: str) -> dict[str, Any] | None:
        """Store a base64 image as a content-addressed asset and return its legacy image block."""
        if not isinstance(data_b64, str) or not data_b64:
            return None
        mime = (media_type or "image/png").split(";")[0].strip().lower()
        ext = _MIME_EXT.get(mime, "png")
        try:
            raw = base64.b64decode(data_b64, validate=False)
        except (binascii.Error, ValueError):
            return None
        if not raw:
            return None
        digest = hashlib.sha256(raw).hexdigest()
        name = f"{digest}.{ext}"
        target = self._asset_root / name
        if not target.exists():
            self._asset_root.mkdir(parents=True, exist_ok=True)
            write_file_locked(target, raw, mode="atomic", file_mode=0o600)
        return {
            "type": "image",
            "sha256": digest,
            "mime": _EXT_MIME.get(ext, "image/png"),
            "bytes": len(raw),
            "url": f"/api/transcript/asset/{name}",
            "filename": name,
        }

    def read_asset(self, name: str) -> tuple[bytes, str] | None:
        """Read a content-addressed transcript image asset by its file name."""
        if not isinstance(name, str) or not _ASSET_NAME_RE.fullmatch(name):
            return None
        path = self._asset_root / name
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            chunks: list[bytes] = []
            while chunk := os.read(fd, 1 << 20):
                chunks.append(chunk)
        finally:
            os.close(fd)
        return b"".join(chunks), _EXT_MIME.get(name.rsplit(".", 1)[-1], "application/octet-stream")

    def project_blocks(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        """Project one JSONL record into display blocks (text, thinking, image, tool_use/result, subagent_ref)."""
        message = record.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        blocks: list[dict[str, Any]] = []
        if isinstance(content, str):
            if content.strip():
                blocks.append({"type": "text", "text": content})
            return blocks
        if not isinstance(content, list):
            return blocks
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                blocks.append({"type": "text", "text": block["text"]})
            elif kind == "thinking" and isinstance(block.get("thinking"), str) and block["thinking"].strip():
                blocks.append({"type": "thinking", "text": block["thinking"], "chars": len(block["thinking"])})
            elif kind == "image":
                blocks.extend(self._image_blocks(block.get("source") or {}))
            elif kind == "tool_use":
                blocks.append({
                    "type": "tool_use",
                    "id": str(block.get("id") or ""),
                    "name": str(block.get("name") or ""),
                    "input": sanitize_structured_value(block.get("input")),
                })
            elif kind == "tool_result":
                blocks.append(self._tool_result_block(block))
        result_meta = record.get("toolUseResult")
        if isinstance(result_meta, dict) and isinstance(result_meta.get("agentId"), str) and result_meta["agentId"]:
            blocks.append({
                "type": "subagent_ref",
                "agent_id": result_meta["agentId"],
                "description": str(result_meta.get("description") or "")[:140],
                "model": str(result_meta.get("resolvedModel") or ""),
                "status": str(result_meta.get("status") or ""),
            })
        return blocks

    def _image_blocks(self, source: dict[str, Any]) -> list[dict[str, Any]]:
        if source.get("type") == "base64":
            asset = self.save_image_asset(source.get("data", ""), source.get("media_type", "image/png"))
            return [asset] if asset else []
        if isinstance(source.get("url"), str):
            return [{"type": "image", "url": source["url"], "mime": source.get("media_type", "")}]
        return []

    def _tool_result_block(self, block: dict[str, Any]) -> dict[str, Any]:
        content = block.get("content")
        texts: list[str] = []
        images: list[dict[str, Any]] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for sub in content:
                if not isinstance(sub, dict):
                    continue
                if sub.get("type") == "text" and isinstance(sub.get("text"), str):
                    texts.append(sub["text"])
                elif sub.get("type") == "image" and (sub.get("source") or {}).get("type") == "base64":
                    images.extend(self._image_blocks(sub["source"]))
        joined = "\n".join(texts)
        if len(joined) > MAX_TOOL_TEXT_CHARS:
            joined = joined[:MAX_TOOL_TEXT_CHARS] + "\n…[truncated]"
        return {
            "type": "tool_result",
            "tool_use_id": str(block.get("tool_use_id") or ""),
            "is_error": bool(block.get("is_error")),
            "text": joined,
            "images": images,
        }

    def _select_page(
        self,
        key: str,
        path: Path,
        *,
        sidechain_ok: bool,
        offset: int | None,
        limit: int,
        around_uuid: str | None,
        query: str | None,
    ) -> tuple[str, list[dict[str, Any]], int, int, str, str, str]:
        """Catch up the session index and select one page slice under ``index.lock`` without copying all rows."""
        source = str(path)
        with self._lock:
            index = self._sessions.get(key)
            if index is None or index.path != source:
                index = _SessionIndex(path=source, project_cwd=head_cwd(path))
            self._sessions[key] = index
            self._sessions.move_to_end(key)
            while len(self._sessions) > _MAX_CACHED_SESSIONS:
                self._sessions.popitem(last=False)
        with index.lock:
            for _ in range(_SCAN_ROUNDS):
                result = _scan_jsonl(
                    source, max_bytes=_SCAN_BYTES, max_records=_SCAN_RECORDS, resume=index.cursor, from_end=False,
                )
                if result.reset:
                    index.rows.clear()
                    index.title = ""
                    index.custom_title = ""
                    index.project_cwd = ""
                for record, (start, length, _digest) in zip(result.records, result._spans, strict=True):
                    self._absorb(index, record, start, length, sidechain_ok=sidechain_ok)
                progressed = index.cursor is None or result.next_offset != index.cursor.next_offset or result.reset
                index.cursor = result
                if result.next_offset >= result.incarnation[2] or not progressed:
                    break
            rows = index.rows
            total = len(rows)
            if query and query.strip():
                needle = query.strip().lower()
                selected = [row for row in rows if needle in row["preview"].lower()][-limit:]
                actual_offset = 0
            else:
                if around_uuid:
                    hit = next((row["idx"] for row in rows if row["uuid"] == around_uuid), None)
                    actual_offset = max(0, hit - limit // 2) if hit is not None else max(0, total - limit)
                elif offset is None:
                    actual_offset = max(0, total - limit)
                else:
                    actual_offset = max(0, min(int(offset), total))
                selected = rows[actual_offset : actual_offset + limit]
            return index.path, selected, total, actual_offset, index.title, index.custom_title, index.project_cwd

    @staticmethod
    def _absorb(index: _SessionIndex, record: dict[str, Any], start: int, length: int, *, sidechain_ok: bool) -> None:
        if not index.project_cwd and isinstance(record.get("cwd"), str) and record["cwd"]:
            index.project_cwd = record["cwd"]
        if isinstance(record.get("customTitle"), str) and record["customTitle"].strip():
            index.custom_title = record["customTitle"].strip()
        if isinstance(record.get("aiTitle"), str) and record["aiTitle"].strip():
            index.title = record["aiTitle"].strip()
        role = record.get("type")
        if role not in ("user", "assistant") or (record.get("isSidechain") and not sidechain_ok):
            return
        preview, has_image, has_thinking, has_tools, model = preview_flags(record)
        if not (preview or has_image or has_thinking or has_tools):
            return
        origin = record.get("origin")
        index.rows.append({
            "idx": len(index.rows),
            "uuid": str(record.get("uuid") or ""),
            "parent_uuid": str(record.get("parentUuid") or ""),
            "prompt_id": str(record.get("promptId") or ""),
            "start": start,
            "length": length,
            "ts": str(record.get("timestamp") or ""),
            "role": role,
            "model": model,
            "origin_kind": origin.get("kind", "") if isinstance(origin, dict) else "",
            "preview": preview,
        })

    def list_subagents(self, sid: str, limit: int = 40) -> list[dict[str, Any]]:
        """List subagent transcripts of a session, newest first, with a first-message preview."""
        parent = self._locator.find_session_file(sid)
        if parent is None:
            return []
        directory = parent.with_suffix("") / "subagents"
        items: list[tuple[float, str, Path, int]] = []
        try:
            names = os.listdir(directory)
        except OSError:
            return []
        for name in names:
            if not (name.startswith("agent-") and name.endswith(".jsonl")):
                continue
            agent_id = name[6:-6]
            path = directory / name
            try:
                info = path.stat()
            except OSError:
                continue
            if self._locator.find_subagent_file(sid, agent_id) is not None:
                items.append((info.st_mtime, agent_id, path, info.st_size))
        items.sort(key=lambda item: item[0], reverse=True)
        out = []
        for mtime, agent_id, path, size in items[:limit]:
            out.append({"agent_id": agent_id, "size": size, "mtime": mtime, "preview": self._first_text(path) or agent_id})
        return out

    @staticmethod
    def _first_text(path: Path) -> str:
        try:
            with open(path, "rb") as handle:
                for line_no, raw in enumerate(handle):
                    if line_no > 20:
                        break
                    record = _decode_record(raw.rstrip(b"\n"))
                    if record is None:
                        continue
                    content = (record.get("message") or {}).get("content") if isinstance(record.get("message"), dict) else None
                    if isinstance(content, str) and content.strip():
                        return content.strip().splitlines()[0][:80]
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                                if block["text"].strip():
                                    return block["text"].strip().splitlines()[0][:80]
        except OSError:
            return ""
        return ""

    def get_turns(
        self,
        sid: str,
        *,
        agent_id: str | None = None,
        offset: int | None = None,
        limit: int = 30,
        around_uuid: str | None = None,
        query: str | None = None,
        include_subagents: bool = True,
    ) -> dict[str, Any] | None:
        """Return one page of projected turns plus session metadata, or None when the session is unknown."""
        path = self._locator.find_subagent_file(sid, agent_id) if agent_id else self._locator.find_session_file(sid)
        if path is None:
            return None
        key = f"{sid}:{agent_id}" if agent_id else sid
        limit = max(1, min(int(limit or 30), _MAX_PAGE))
        try:
            info = path.stat()
            index_path, selected, total, actual_offset, index_title, index_custom_title, index_project_cwd = (
                self._select_page(
                    key, path, sidechain_ok=bool(agent_id),
                    offset=offset, limit=limit, around_uuid=around_uuid, query=query,
                )
            )
        except OSError as exc:
            if exc.errno in _UNAVAILABLE_ERRNOS:
                return None
            raise
        turns_out = self._load_rows(index_path, selected)
        if turns_out is None:
            return None
        if agent_id:
            title = f"Subagent {agent_id}"
        else:
            title = (
                index_custom_title or self._locator.job_name(sid) or index_title
                or os.path.basename(index_project_cwd or sid[:8])
            )
        live = None if agent_id else self._locator.resolve_live_session(sid)
        return {
            "session": {
                "sid": sid,
                "agent_id": agent_id or "",
                "index_key": key,
                "path": index_path,
                "size": info.st_size,
                "turn_count": total,
                "title": title,
                "project_cwd": index_project_cwd,
                "live": bool(live),
                "status": (live or {}).get("status") or "offline",
                "pid": (live or {}).get("pid"),
            },
            "subagents": self.list_subagents(sid) if include_subagents and not agent_id else [],
            "total": total,
            "offset": actual_offset,
            "has_more_before": not query and actual_offset > 0,
            "has_more_after": not query and actual_offset + len(selected) < total,
            "turns": turns_out,
            "paired_turns": pair_turns_for_chat(turns_out),
        }

    def _load_rows(self, path: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        out: list[dict[str, Any]] = []
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            for row in rows:
                raw = _read_window(fd, row["start"], row["start"] + row["length"])
                record = _decode_record(raw.rstrip(b"\n"))
                if record is None:
                    continue
                blocks = self.project_blocks(record)
                if not blocks:
                    continue
                out.append({
                    "idx": row["idx"],
                    "uuid": row["uuid"],
                    "parent_uuid": row["parent_uuid"],
                    "prompt_id": row["prompt_id"],
                    "ts": row["ts"],
                    "role": row["role"],
                    "model": row["model"],
                    "origin_kind": row["origin_kind"],
                    "has_tools": any(b.get("type") in ("tool_use", "tool_result") for b in blocks),
                    "usage": _extract_usage(record),
                    "stop_reason": _extract_stop_reason(record),
                    "blocks": blocks,
                })
        finally:
            os.close(fd)
        return out
