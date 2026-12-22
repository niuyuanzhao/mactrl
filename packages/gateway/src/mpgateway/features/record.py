"""Shared sync engine for extracted feature records (``model-context.json``, ``codex-features.json``, ...).

Each record is read by the running gateway through a single-file bind mount, so existing
records are rewritten in place (inode preserved) under the shared file lock with digest
CAS against the bytes observed during derivation, same-fd readback verification, and
rollback on failure. An unchanged extraction or dry-run writes nothing.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mpcore.fs import sha256_hex, write_file_locked


@dataclass(frozen=True)
class SyncOutcome:
    """Result of one record sync, also the phase result handed to ``macctl``."""

    status: str
    ok: bool
    message: str = ""
    changed: bool = False
    exit_code: int = 0
    details: dict[str, Any] = field(default_factory=dict)

    def as_phase(self) -> dict[str, Any]:
        """Mapping accepted by ``macctl`` phase coercion."""
        return {"status": self.status, "ok": self.ok, "message": self.message, "changed": self.changed,
                "exit_code": self.exit_code, "details": dict(self.details)}


@dataclass(frozen=True)
class RecordRevision:
    """Observed on-disk feature record paired with the SHA-256 digest of its raw bytes."""

    path: Path
    doc: Any
    digest: str | None


def encode_record(doc: Any) -> bytes:
    """Canonical on-disk encoding (two-space JSON, UTF-8, trailing newline)."""
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def read_record(path: Path) -> Any:
    """Parse a record file; raises ``OSError`` or ``ValueError``."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_revision(
    path: Path | str, validate: Callable[[Any], Any], *, label: str,
    default: Callable[[], dict[str, Any]] | None = None, include_detail: bool = False,
) -> tuple[RecordRevision | None, SyncOutcome | None]:
    """Read and validate a record once, returning ``(revision, None)`` or ``(None, failure_outcome)``."""
    target = Path(path)
    try:
        raw = target.read_bytes()
        doc = validate(json.loads(raw.decode("utf-8")))
    except FileNotFoundError as exc:
        if default is not None:
            return RecordRevision(target, default(), None), None
        detail = f"{type(exc).__name__}: {exc}" if include_detail else type(exc).__name__
        return None, SyncOutcome("failed", False, f"{label} unreadable ({detail}); nothing changed", exit_code=1)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        detail = f"{type(exc).__name__}: {exc}" if include_detail else type(exc).__name__
        return None, SyncOutcome("failed", False, f"{label} unreadable ({detail}); nothing changed", exit_code=1)
    return RecordRevision(target, doc, sha256_hex(raw)), None


def publish_record(
    prior: RecordRevision, candidate: Any, validate: Callable[[Any], Any], *,
    check: bool = False, include_detail: bool = False,
) -> SyncOutcome | None:
    """Publish ``candidate`` using CAS against ``prior.digest``; returns a failure ``SyncOutcome`` or ``None``."""
    if check:
        return None
    try:
        write_record_inplace(prior.path, candidate, validate, expected_digest=prior.digest,
                             create_exclusive=prior.digest is None)
    except (OSError, ValueError) as exc:
        detail = f"{type(exc).__name__}: {exc}" if include_detail else type(exc).__name__
        return SyncOutcome("failed", False, f"write failed and was restored ({detail})", exit_code=1)
    return None


def write_record_inplace(
    path: Path, doc: Any, validate: Callable[[Any], Any], *,
    expected_digest: str | None = None, create_exclusive: bool = False,
) -> None:
    """Write ``doc`` in place (or create exclusively), validating encoded bytes with same-fd verify/rollback."""
    target, data = Path(path), encode_record(doc)
    validator = lambda raw: validate(json.loads(raw.decode("utf-8")))
    if create_exclusive or (expected_digest is None and not target.exists()):
        write_file_locked(target, data, mode="create_exclusive", file_mode=0o644, validate=validator)
        return
    write_file_locked(target, data, mode="bind_mount_inplace", expected_digest=expected_digest, validate=validator)
