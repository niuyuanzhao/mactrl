"""Extract Claude Code feature definitions into ``claude-code-features.json``.

Runs the vendored ES parser (``vendor/claude_features.mjs`` over ``acorn`` and ``eslint-scope``)
through an injectable argv runner (defaulting to ``mpcore.process.run_argv``) without ever
executing the Claude binary. Rewrites ``claude-code-features.json`` in place (preserving inode
for container bind mounts), keeps last-good definitions for failed rules, and never writes an
empty or invalid record.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mpcore.process import ProcessResult, run_argv

from mpgateway_offload.claude_code_requests import (ABSENT, PROTOCOLS, RULES, VERSION,
                                                    validate_signatures)
from mpgateway_offload.offload_eval import Invalid

from .claude_runtime import extract_bunaot_features, is_bunaot_binary, sync_claude_runtime
from .record import SyncOutcome, read_record, write_record_inplace

VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
EXTRACTOR = VENDOR_DIR / "claude_features.mjs"
VENDOR_LOCK = VENDOR_DIR / "vendor.lock.json"
DEFAULT_NODE_CANDIDATES = (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node"))
DEFAULT_CLAUDE_CANDIDATES = (Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude"))
_VERSION_DIR = re.compile(r"\A\d+(?:\.\d+)+\Z")

ArgvRunner = Callable[..., ProcessResult]


class ExtractorError(Invalid):
    """The parser subprocess or Node binary could not run; definitions are left untouched."""


def locate_client(binary: Path | str | None = None,
                  candidates: Sequence[Path] = DEFAULT_CLAUDE_CANDIDATES) -> dict[str, Any]:
    """Identify the installed Claude Code binary by content hash and stat (never executed)."""
    found: Path | None = None
    if binary is not None:
        candidate = Path(binary).expanduser()
        if not candidate.exists():
            raise Invalid("claude_client_not_found")
        found = Path(os.path.realpath(candidate))
    else:
        for path in candidates:
            if path.is_file():
                found = Path(os.path.realpath(path))
                break
        if found is None:
            on_path = shutil.which("claude")
            if on_path:
                found = Path(os.path.realpath(on_path))
    if found is None:
        raise Invalid("claude_client_not_found")
    if not found.is_file():
        raise Invalid("claude_client_not_a_file")
    digest = hashlib.sha256()
    with found.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    stat = found.stat()
    version = next((part for part in reversed(found.parts) if _VERSION_DIR.match(part)), None)
    return {"path": str(found), "version": version, "version_source": "install_path",
            "sha256": digest.hexdigest(), "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def locate_node(node: Path | str | None = None,
                candidates: Sequence[Path] = DEFAULT_NODE_CANDIDATES) -> Path:
    """Locate the Node executable for running the vendored ES parser."""
    if node is not None:
        path = Path(node).expanduser()
        if path.is_file():
            return path
        raise ExtractorError("node_not_found")
    configured_node = os.environ.get("UCP_NODE")
    if configured_node and (override := Path(configured_node).expanduser()).is_file():
        return override
    for path in candidates:
        if path.is_file():
            return path
    found = shutil.which("node")
    if found and Path(found).is_file():
        return Path(found)
    local_node = Path.home() / ".local" / "bin" / "node"
    if local_node.is_file():
        return local_node
    raise ExtractorError("node_not_found")


def verify_vendor_lock(vendor_dir: Path = VENDOR_DIR) -> dict[str, dict[str, Any]]:
    """Verify vendored parser files exist and match SHA-256 and byte counts in ``vendor.lock.json``."""
    lock = json.loads((vendor_dir / "vendor.lock.json").read_text(encoding="utf-8"))
    for filename, meta in lock.items():
        data = (vendor_dir / filename).read_bytes()
        if len(data) != meta["bytes"] or hashlib.sha256(data).hexdigest() != meta["sha256"]:
            raise ExtractorError(f"vendor_checksum_mismatch:{filename}")
    return lock


def extract(
    binary: Path | str | None = None,
    *,
    client: Mapping[str, Any] | None = None,
    rules: Mapping[str, Mapping[str, Any]] | None = None,
    node: Path | str | None = None,
    runner: ArgvRunner | None = None,
    runtime_sample: Mapping[str, Any] | None = None,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
    """Extract Claude Code features from ``binary`` via the ES AST parser or ``BUNAOT01`` bytecode pool."""
    active_rules = dict(rules) if rules is not None else RULES
    info = dict(client) if client is not None else locate_client(binary)
    if runner is None and is_bunaot_binary(info["path"]):
        try:
            out = extract_bunaot_features(info["path"], rules=active_rules, runtime_sample=runtime_sample)
        except (OSError, ValueError) as exc:
            raise ExtractorError(f"bunaot_extractor_failed: {exc}") from exc
        return {"mechanism": VERSION, "client": info, "features": out["features"], "failed": dict(out["failed"])}
    argv = [str(locate_node(node)) if runner is None or node is not None else "node",
            str(EXTRACTOR), str(info["path"])]
    exec_fn = runner or run_argv
    try:
        result = exec_fn(argv, timeout=timeout_s, max_output_bytes=8 * 1024 * 1024,
                         input_bytes=json.dumps(active_rules).encode("utf-8"))
    except OSError as exc:
        raise ExtractorError(f"extractor_did_not_run: {type(exc).__name__}") from exc
    if result.timed_out:
        raise ExtractorError("extractor_did_not_run: TimeoutExpired")
    if result.returncode != 0:
        err_text = result.stderr.decode("utf-8", errors="replace").strip()
        tail = (err_text.splitlines() or ["?"])[-1][:200]
        raise ExtractorError(f"extractor_failed: {tail}")
    try:
        out = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ExtractorError(f"extractor_invalid_output: {type(exc).__name__}") from exc
    if not isinstance(out, dict) or not isinstance(out.get("features"), dict) or not isinstance(out.get("failed"), dict):
        raise ExtractorError("extractor_invalid_output: missing_keys")
    features = {name: {**spec, "anchor": active_rules[name]["anchor"], "rule": active_rules[name]["rule"]}
                for name, spec in out["features"].items() if name in active_rules}
    return {"mechanism": VERSION, "client": info, "features": features, "failed": dict(out["failed"])}


def extracted_block(report: Mapping[str, Any], *, at: str,
                    previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build the ``extracted`` block, keeping last-good definitions for rules that failed."""
    client = report["client"]
    features = dict((previous or {}).get("features") or {})
    features.update((previous or {}).get("protocols") or {})
    for name, spec in report["features"].items():
        features[name] = spec
    kept = sorted(set(features) - set(report["features"]))
    protocols = {name: spec for name, spec in features.items() if name in PROTOCOLS}
    return {"at": at, "path": client["path"], "sha256": client["sha256"], "bytes": client["bytes"],
            "mtime_ns": client["mtime_ns"], "version": client["version"],
            "version_source": client["version_source"],
            "features": {name: spec for name, spec in features.items() if name not in protocols},
            "protocols": protocols, "failed": dict(report["failed"]), "kept_from_previous": kept}


def sync(
    path: Path | str,
    *,
    binary: Path | str | None = None,
    check: bool = False,
    today: str | None = None,
    node: Path | str | None = None,
    runner: ArgvRunner | None = None,
    rules: Mapping[str, Mapping[str, Any]] | None = None,
    candidates: Sequence[Path] = DEFAULT_CLAUDE_CANDIDATES,
) -> SyncOutcome:
    """Re-extract Claude Code features into ``path`` in place (``check=True`` never writes)."""
    target = Path(path)
    try:
        config = validate_signatures(read_record(target))
    except (Invalid, OSError, ValueError) as exc:
        return SyncOutcome("failed", False,
                           f"claude definitions unreadable ({type(exc).__name__}: {exc}); nothing changed",
                           exit_code=1)
    previous = config.get("extracted") or {}
    runtime_record: dict[str, Any] | None = None
    runtime_err: str | None = None
    try:
        info = locate_client(binary, candidates)
        if runner is None and is_bunaot_binary(info["path"]):
            runtime_record, runtime_err = sync_claude_runtime(info, previous.get("claude_runtime"), check=check)
        report = extract(
            client=info,
            rules=rules,
            node=node,
            runner=runner,
            runtime_sample=(runtime_record or {}).get("sample"),
        )
    except ExtractorError as exc:
        return SyncOutcome("failed", False, f"claude extractor failed ({exc}); definitions unchanged", exit_code=1)
    except Invalid as exc:
        return SyncOutcome("skipped", True, f"claude binary unavailable ({exc}); definitions unchanged")

    client = report["client"]
    block = extracted_block(report, at=today or dt.date.today().isoformat(), previous=previous)
    if runtime_record is not None:
        block["claude_runtime"] = runtime_record
    if runtime_err and not (check and runtime_err == "claude_runtime_sampling_pending"):
        block["claude_runtime_error"] = runtime_err
    broken = {name: why for name, why in report["failed"].items() if why != ABSENT}
    gone = sorted(name for name, why in report["failed"].items() if why == ABSENT)
    newly_gone = [name for name in gone if (previous.get("failed") or {}).get(name) != ABSENT]

    if not block["features"]:
        return SyncOutcome("failed", False, "extraction produced zero features; definitions unchanged",
                           exit_code=1, details={"failed": dict(report["failed"])})

    unchanged = (previous.get("sha256") == client["sha256"]
                 and previous.get("features") == block["features"]
                 and (previous.get("protocols") or {}) == block["protocols"]
                 and previous.get("failed") == block["failed"]
                 and previous.get("claude_runtime") == block.get("claude_runtime")
                 and previous.get("claude_runtime_error") == block.get("claude_runtime_error"))
    if unchanged:
        return (SyncOutcome("failed", False, f"rules mismatched: {sorted(broken)}", exit_code=1,
                            details={"failed": broken})
                if broken else SyncOutcome("ok", True))

    updated = {**config, "extracted": block}
    try:
        validate_signatures(updated)
    except Invalid as exc:
        return SyncOutcome("failed", False, f"extracted record invalid ({exc}); definitions unchanged", exit_code=1)

    if not check:
        try:
            write_record_inplace(target, updated, validate_signatures)
        except BaseException as exc:  # noqa: BLE001
            return SyncOutcome("failed", False, f"write failed and was restored ({type(exc).__name__}: {exc})",
                               exit_code=1)

    version = client.get("version") or "unknown"
    details: dict[str, Any] = {"version": version, "features": sorted(report["features"]),
                               "protocols": sorted(block["protocols"]),
                               "absent": gone, "newly_absent": newly_gone, "kept": block["kept_from_previous"],
                               "check": check}
    if broken:
        details["failed"] = broken
        return SyncOutcome("failed", False,
                           f"claude={version} rules mismatched: {sorted(broken)} (kept last-good: {block['kept_from_previous']})",
                           changed=not check, exit_code=1, details=details)
    summary = f"claude={version} extracted={len(report['features'])}"
    if newly_gone:
        summary += f" newly_absent={','.join(newly_gone)}"
    return SyncOutcome("changed", True, summary, changed=not check, details=details)
