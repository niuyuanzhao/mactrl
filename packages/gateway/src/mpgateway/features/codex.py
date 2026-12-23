"""Extract Codex Guardian review contracts from the installed Codex binary into ``codex-features.json``.

Three anchors are read from the binary bytes (never executed): the ``auto_review``
policy template, the asynchronous ``guardian_v2`` prompt with its default model, and
the strict JSON decision contract. A feature whose anchor fails keeps its previous
definition marked unverified (last-good) and is listed under ``failed``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .record import SyncOutcome, load_revision, publish_record

FEATURES = ("auto_review_policy", "guardian_v2_async", "guardian_json_contract")
DEFAULT_CANDIDATES = (
    Path("/opt/homebrew/bin/codex"),
    Path("/usr/local/bin/codex"),
    Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
)
DEFAULT_COMMENT = ("Maintained by the codex feature sync. The extracted block is read from the installed Codex "
                   "binary; manual edits are overwritten on the next sync.")
_AUTO_REVIEW_ANCHOR = b'"policy_template": "You are judging one planned coding-agent action.'
_GUARDIAN_V2_START = b"You are acting as a first-step asynchronous security reviewer."
_GUARDIAN_V2_END = b"Output that token immediately and nothing else."
_JSON_START = b"You may use read-only tool checks to gather any additional context you need before deciding."
_JSON_LEAD_CLAUSE = b"When you are ready to answer, your final message must be strict JSON.\n\n"
_JSON_LEAD_END = b"strict JSON.\n\n"
_JSON_BODY_START = b"For low-risk actions, give the final answer directly:"
_JSON_BODY_SCHEMA_INTRO = b"use this JSON schema:\n"
_JSON_SCHEMA_START = b'{\n  "risk_level":'
_JSON_END = b'"rationale": string\n}'
_CASK_VERSION_RE = re.compile(r"/Caskroom/codex/([^/]+)/")
_MODEL_ID_RE = re.compile(rb"\A([a-z0-9][a-z0-9._-]{2,48})")


class BinaryNotFound(Exception):
    """No Codex binary could be located."""


def _sha(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def locate_binary(explicit: Path | str | None = None, candidates: Sequence[Path] = DEFAULT_CANDIDATES) -> Path:
    """The explicit path, else ``UCP_CODEX_BINARY``, else the first existing candidate, else ``codex`` on ``PATH``."""
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path.resolve()
        raise BinaryNotFound(f"codex_binary_not_found:{path.name}")
    env_bin = (os.environ.get("UCP_CODEX_BINARY") or "").strip()
    if env_bin:
        path = Path(env_bin).expanduser()
        if path.is_file():
            return path.resolve()
        raise BinaryNotFound(f"codex_binary_not_found:{path.name}")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    found = shutil.which("codex")
    if found and Path(found).is_file():
        return Path(found).resolve()
    raise BinaryNotFound("codex_binary_not_found")


def _json_string_at(data: bytes, quote: int, *, max_len: int = 40_000) -> str | None:
    if quote < 0 or quote >= len(data) or data[quote] != ord('"'):
        return None
    index, end = quote + 1, min(len(data), quote + max_len)
    while index < end:
        if data[index] == ord("\\"):
            index += 2
            continue
        if data[index] == ord('"'):
            try:
                value = json.loads(data[quote:index + 1].decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            return value if isinstance(value, str) else None
        index += 1
    return None


def _opener(text: str, *, max_chars: int = 900) -> str:
    head = text.split("\n\n#", 1)[0].strip()
    if not head or len(head) > max_chars:
        head = text.split("\n\n", 1)[0].strip()
    return head[:max_chars].strip()


def _auto_review(data: bytes) -> tuple[dict[str, Any] | None, str | None]:
    index = data.find(_AUTO_REVIEW_ANCHOR)
    if index < 0:
        return None, "auto_review_policy_anchor_absent"
    quote = data.find(b'"You are judging', index)
    if quote < 0:
        return None, "auto_review_policy_string_malformed"
    template = _json_string_at(data, quote)
    if not template or len(template) < 200 or "# Evidence Handling" not in template:
        return None, "auto_review_policy_unverified_shape"
    opener = _opener(template)
    if not opener.startswith("You are judging one planned coding-agent action."):
        return None, "auto_review_opener_mismatch"
    return {"anchor": "auto_review.policy_template", "opener": opener, "sha256": _sha(template),
            "chars": len(template), "has_tenant_policy_slot": "{{ tenant_policy_config }}" in template,
            "occurrences": data.count(_AUTO_REVIEW_ANCHOR), "verified": True}, None


def _guardian_v2(data: bytes) -> tuple[dict[str, Any] | None, str | None]:
    start = data.find(_GUARDIAN_V2_START)
    if start < 0:
        return None, "guardian_v2_anchor_absent"
    marker = data.find(_GUARDIAN_V2_END, start, start + 30_000)
    if marker < 0:
        return None, "guardian_v2_end_absent"
    end = marker + len(_GUARDIAN_V2_END)
    try:
        text = data[start:end].decode("utf-8")
    except UnicodeDecodeError:
        return None, "guardian_v2_decode_error"
    opener = _opener(text)
    if not opener.startswith("You are acting as a first-step asynchronous security reviewer."):
        return None, "guardian_v2_opener_mismatch"
    model: str | None = None
    match = _MODEL_ID_RE.match(data[end:end + 64])
    if match:
        candidate = match.group(1).decode("ascii", errors="ignore")
        if candidate.startswith(("gpt-", "o1", "o3", "o4", "codex")):
            model = candidate.split("guardian", 1)[0] or None
    return {"anchor": "guardian_v2_async_prompt", "opener": opener, "default_model": model, "sha256": _sha(text),
            "chars": len(text), "has_tenant_policy_slot": "{{ tenant_policy_config }}" in text,
            "verified": True}, None


def _json_contract(data: bytes) -> tuple[dict[str, Any] | None, str | None]:
    start = data.find(_JSON_START)
    if start < 0:
        return None, "guardian_json_contract_anchor_absent"
    marker = data.find(_JSON_END, start, start + 2_000)
    if marker >= 0:
        raw = data[start:marker + len(_JSON_END)]
    else:
        lead_end = data.find(_JSON_LEAD_END, start, start + 512)
        if lead_end >= 0:
            window_lo, window_hi = max(0, start - 16_384), min(len(data), start + 16_384)
            body_start = data.find(_JSON_BODY_START, window_lo, window_hi)
            if body_start < 0:
                return None, "guardian_json_contract_end_absent"
            body_end = data.find(_JSON_END, body_start, min(window_hi, body_start + 2_000))
            if body_end < 0:
                return None, "guardian_json_contract_end_absent"
            raw = data[start:lead_end + len(_JSON_LEAD_END)] + data[body_start:body_end + len(_JSON_END)]
        else:
            # Codex >=0.180.0 splits the lead, body intro, and JSON schema across separate .rodata literals.
            lead_clause = data.find(_JSON_LEAD_CLAUSE)
            body_start = data.find(_JSON_BODY_START)
            if lead_clause < 0 or body_start < 0:
                return None, "guardian_json_contract_end_absent"
            intro_end = data.find(_JSON_BODY_SCHEMA_INTRO, body_start, body_start + 512)
            if intro_end < 0:
                return None, "guardian_json_contract_end_absent"
            schema_lo, schema_hi = max(0, start - 16_384), min(len(data), start + 16_384)
            schema_start = data.find(_JSON_SCHEMA_START, schema_lo, schema_hi)
            if schema_start < 0:
                schema_start = data.find(_JSON_SCHEMA_START)
            if schema_start < 0:
                return None, "guardian_json_contract_end_absent"
            schema_end = data.find(_JSON_END, schema_start, schema_start + 2_000)
            if schema_end < 0:
                return None, "guardian_json_contract_end_absent"
            raw = (
                _JSON_START
                + b" "
                + _JSON_LEAD_CLAUSE
                + data[body_start:intro_end + len(_JSON_BODY_SCHEMA_INTRO)]
                + data[schema_start:schema_end + len(_JSON_END)]
            )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "guardian_json_contract_decode_error"
    if '"outcome":"allow"' not in text or '"risk_level"' not in text or '"user_authorization"' not in text:
        return None, "guardian_json_contract_schema_mismatch"
    return {"anchor": "guardian_json_contract", "text": text, "sha256": _sha(text), "chars": len(text),
            "verified": True}, None


def extract(binary: Path | str | None = None, candidates: Sequence[Path] = DEFAULT_CANDIDATES) -> dict[str, Any]:
    """Read the binary and return ``{"binary", "features", "failed"}``."""
    path = locate_binary(binary, candidates)
    data = path.read_bytes()
    version = _CASK_VERSION_RE.search(str(path))
    meta = {"path": str(path), "sha256": _sha(data), "bytes": len(data), "mtime_ns": path.stat().st_mtime_ns,
            "version": version.group(1) if version else None, "version_source": "install_path" if version else None}
    features: dict[str, Any] = {}
    failed: dict[str, str] = {}
    for name, extractor in zip(FEATURES, (_auto_review, _guardian_v2, _json_contract), strict=True):
        spec, error = extractor(data)
        if spec is not None:
            features[name] = spec
        else:
            failed[name] = error or "extraction_failed"
    return {"binary": meta, "features": features, "failed": failed}


def extracted_block(report: dict[str, Any], *, at: str, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """The ``extracted`` block; failed features keep their previous definition marked unverified."""
    kept_features = (previous or {}).get("features") or {}
    features: dict[str, Any] = {}
    kept: list[str] = []
    for name in FEATURES:
        if name in report["features"]:
            features[name] = report["features"][name]
        elif name in kept_features:
            kept.append(name)
            features[name] = {**kept_features[name], "verified": False}
    out: dict[str, Any] = {"at": at, "binary": report["binary"], "features": features}
    if report.get("failed"):
        out["failed"] = dict(report["failed"])
    if kept:
        out["kept_from_previous"] = sorted(kept)
    return out


def validate_definitions(config: Any) -> dict[str, Any]:
    """Minimal shape check of ``codex-features.json``."""
    if not isinstance(config, dict) or config.get("client") != "codex":
        raise ValueError("codex_features_invalid_client")
    extracted = config.get("extracted")
    if not isinstance(extracted, dict) or not isinstance(extracted.get("features"), dict):
        raise ValueError("codex_features_missing_features")
    return config


def sync(path: Path, *, binary: Path | str | None = None, check: bool = False, today: str | None = None,
         candidates: Sequence[Path] = DEFAULT_CANDIDATES) -> SyncOutcome:
    """Re-extract into ``path``; ``check`` reports without writing."""
    prior, err = load_revision(
        path,
        validate_definitions,
        label="codex definitions",
        default=lambda: {"client": "codex", "_comment": DEFAULT_COMMENT, "extracted": {}},
    )
    if err is not None:
        return err
    assert prior is not None
    config = prior.doc
    try:
        report = extract(binary, candidates)
    except BinaryNotFound:
        return SyncOutcome("skipped", True, "Codex binary not found; definitions unchanged")
    except OSError as exc:
        return SyncOutcome("failed", False, f"Codex extraction failed ({type(exc).__name__}); definitions unchanged",
                           exit_code=1)
    previous = config.get("extracted") or {}
    block = extracted_block(report, at=today or dt.date.today().isoformat(), previous=previous)
    broken = dict(report.get("failed") or {})
    unchanged = (bool(previous) and (previous.get("binary") or {}).get("sha256") == block["binary"]["sha256"]
                 and previous.get("features") == block["features"] and previous.get("failed") == block.get("failed"))
    if unchanged:
        return (SyncOutcome("failed", False, f"anchors failing: {sorted(broken)}", exit_code=1) if broken
                else SyncOutcome("ok", True))
    write_err = publish_record(prior, {**config, "extracted": block}, validate_definitions, check=check)
    if write_err is not None:
        return write_err
    verified = sum(1 for spec in block["features"].values() if spec.get("verified") is True)
    message = f"codex={block['binary'].get('version') or 'unknown'} verified={verified}/{len(block['features'])}"
    if broken:
        return SyncOutcome("failed", False, f"{message}; anchors failing: {sorted(broken)}", changed=not check,
                           exit_code=1, details={"failed": broken})
    return SyncOutcome("changed", True, message, changed=not check, details={"check": check})
