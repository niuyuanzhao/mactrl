"""Shared sync engine for extracted feature records (``model-context.json``, ``codex-features.json``, ...).

Each record is read by the running gateway through a single-file bind mount, so it is
rewritten in place (inode preserved) under the shared file lock, re-read and validated,
and restored byte-for-byte when validation fails. An unchanged extraction writes nothing.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mpcore.fs import write_file_locked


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


def encode_record(doc: Any) -> bytes:
    """Canonical on-disk encoding (two-space JSON, UTF-8, trailing newline)."""
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def read_record(path: Path) -> Any:
    """Parse a record file; raises ``OSError`` or ``ValueError``."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_record_inplace(path: Path, doc: Any, validate: Callable[[Any], Any]) -> None:
    """Write ``doc`` in place (or create it), re-read and validate, restoring the old bytes on failure."""
    target = Path(path)
    data = encode_record(doc)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(target, data, mode="atomic", file_mode=0o644)
        validate(read_record(target))
        return
    previous = target.read_bytes()
    write_file_locked(target, data, mode="bind_mount_inplace")
    try:
        validate(read_record(target))
    except BaseException:
        write_file_locked(target, previous, mode="bind_mount_inplace")
        raise
