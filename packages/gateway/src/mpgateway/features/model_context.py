"""Extract per-model context declarations from the installed CLIProxyAPI binary into ``model-context.json``.

The proxy embeds its model registry as a JSON object whose top level holds one array
per channel. The object is located by the unique ``"claude"`` channel anchor and walked
back to its enclosing ``{`` start; the binary is only read, never executed. Only the
``extracted`` block of the record is rewritten; operator-maintained sections stay untouched.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ..context import validate_context_record
from .record import SyncOutcome, read_record, write_record_inplace

VERSION = "model-context-v2"
BLOB_ANCHOR = b'\n  "claude": [\n'
_OBJ_START_ANCHOR = b'{\n  "'
_MAX_LOOKBACK_BYTES = 512 * 1024
CELLAR_VERSION = re.compile(r"/Cellar/cliproxyapi/([^/]+)/")
DEFAULT_BINARY = Path("/opt/homebrew/opt/cliproxyapi/bin/cliproxyapi")


class ExtractError(Exception):
    """The registry could not be extracted (code in ``str(exc)``)."""


def _balanced(blob: bytes, start: int) -> bytes:
    depth, in_string, escaped = 0, False, False
    for index in range(start, len(blob)):
        char = blob[index:index + 1]
        if in_string:
            if escaped:
                escaped = False
            elif char == b"\\":
                escaped = True
            elif char == b'"':
                in_string = False
            continue
        if char == b'"':
            in_string = True
        elif char == b"{":
            depth += 1
        elif char == b"}":
            depth -= 1
            if depth == 0:
                return blob[start:index + 1]
    raise ExtractError("embedded_registry_unterminated")


def _find_registry_object(blob: bytes, anchor: int) -> bytes:
    if anchor > 0 and blob[anchor - 1:anchor] == b"{":
        return _balanced(blob, anchor - 1)
    floor, cursor, unterminated = max(0, anchor - _MAX_LOOKBACK_BYTES), anchor, False
    while cursor > floor:
        start = blob.rfind(_OBJ_START_ANCHOR, floor, cursor)
        if start == -1:
            break
        try:
            raw = _balanced(blob, start)
        except ExtractError:
            unterminated, cursor = True, start
            continue
        if start + len(raw) > anchor:
            return raw
        cursor = start
    raise ExtractError("embedded_registry_unterminated" if unterminated else "registry_object_start_not_found")


def version_from_path(path: Path) -> str | None:
    """The ``Cellar/cliproxyapi/<version>/`` segment of the resolved binary path."""
    match = CELLAR_VERSION.search(str(Path(path).resolve()))
    return match.group(1) if match else None


def extract(binary: Path | str | None = None) -> dict[str, Any]:
    """Read the binary and return the declared ``{channel: {model: limits}}`` with provenance."""
    path = Path(binary or DEFAULT_BINARY)
    if not path.is_file():
        raise ExtractError("cpa_binary_not_found")
    blob = path.read_bytes()
    count = blob.count(BLOB_ANCHOR)
    if count != 1:
        raise ExtractError(f"registry_anchor_not_unique_{count}")
    raw = _find_registry_object(blob, blob.find(BLOB_ANCHOR))
    try:
        registry = json.loads(raw)
    except ValueError as exc:
        raise ExtractError("embedded_registry_not_json") from exc
    if not isinstance(registry, dict) or not registry:
        raise ExtractError("embedded_registry_not_a_catalog")
    declared: dict[str, dict[str, Any]] = {}
    for channel, entries in registry.items():
        if not isinstance(entries, list):
            continue
        models = {entry["id"]: {"context_length": entry.get("context_length"),
                                "max_completion_tokens": entry.get("max_completion_tokens")}
                  for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)}
        if models:
            declared[channel] = models
    if not declared:
        raise ExtractError("embedded_registry_has_no_models")
    return {"cpa_version": version_from_path(path), "binary_path": str(path),
            "binary_sha256": hashlib.sha256(blob).hexdigest(), "registry_sha256": hashlib.sha256(raw).hexdigest(),
            "registry_bytes": len(raw), "declared": declared}


def extracted_block(report: dict[str, Any] | None, *, at: str, previous: dict[str, Any] | None = None,
                    failed: dict[str, str] | None = None) -> dict[str, Any]:
    """The ``extracted`` block; a failed extraction keeps the previous declarations (last-good)."""
    previous = previous or {}
    if failed or report is None:
        return {**previous, "at": at, "failed": dict(failed or {}),
                "kept_from_previous": sorted(previous.get("declared") or {})}
    return {"mechanism": VERSION, "at": at, "failed": {}, "kept_from_previous": [],
            "cpa_version": report["cpa_version"], "binary_path": report["binary_path"],
            "binary_sha256": report["binary_sha256"], "registry_sha256": report["registry_sha256"],
            "registry_bytes": report["registry_bytes"], "declared": report["declared"]}


def sync(path: Path, *, binary: Path | str | None = None, check: bool = False,
         today: str | None = None) -> SyncOutcome:
    """Re-extract into ``path``; ``check`` reports without writing."""
    try:
        record = validate_context_record(read_record(path))
    except (OSError, ValueError) as exc:
        return SyncOutcome("failed", False, f"context record unreadable ({type(exc).__name__}: {exc}); nothing changed",
                           exit_code=1)
    previous = record.get("extracted") or {}
    at = today or dt.date.today().isoformat()
    try:
        report = extract(binary)
    except ExtractError as exc:
        if str(exc) == "cpa_binary_not_found":
            return SyncOutcome("skipped", True, "CLIProxyAPI binary not found; record unchanged")
        block = extracted_block(None, at=at, previous=previous, failed={"registry": str(exc)})
        if not check:
            try:
                write_record_inplace(path, {**record, "extracted": block}, validate_context_record)
            except (OSError, ValueError) as write_exc:
                return SyncOutcome("failed", False, f"write failed and was restored ({type(write_exc).__name__})",
                                   exit_code=1)
        return SyncOutcome("failed", False, f"registry extraction failed ({exc}); previous declarations kept",
                           exit_code=1, details={"kept_from_previous": block.get("kept_from_previous", [])})
    block = extracted_block(report, at=at, previous=previous)
    if (previous.get("registry_sha256") == block["registry_sha256"]
            and previous.get("cpa_version") == block["cpa_version"] and not previous.get("failed")):
        return SyncOutcome("ok", True)
    if not check:
        try:
            write_record_inplace(path, {**record, "extracted": block}, validate_context_record)
        except (OSError, ValueError) as exc:
            return SyncOutcome("failed", False, f"write failed and was restored ({type(exc).__name__})", exit_code=1)
    models = sum(len(v) for v in block["declared"].values())
    nulls = sum(1 for v in block["declared"].values() for s in v.values() if s.get("context_length") is None)
    return SyncOutcome("changed", True, f"extracted context declarations from CLIProxyAPI {block['cpa_version']}: "
                       f"{len(block['declared'])} channels / {models} models ({nulls} without context_length)",
                       changed=not check, details={"check": check, "cpa_version": block["cpa_version"]})
