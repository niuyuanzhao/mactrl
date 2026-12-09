"""Build records and the skip/rebuild decision for build-policy stacks."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mpcore.fs import write_file_locked

SECONDS_PER_DAY = 86400


class BuildRecord(BaseModel):
    """Inputs fingerprint and image IDs observed right after a successful build."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    image_ids: list[str] = Field(min_length=1)
    built_at: float


class BuildDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    build: bool
    reason: str
    fingerprint_unverified: bool = False


class BuildRecordStore:
    """One JSON record per stack under the data root, written atomically."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def path(self, stack: str) -> Path:
        return self._directory / f"{stack}.json"

    def read(self, stack: str) -> BuildRecord | None:
        try:
            return BuildRecord.model_validate_json(self.path(stack).read_bytes())
        except (FileNotFoundError, ValidationError, ValueError):
            return None

    def write(self, stack: str, record: BuildRecord) -> None:
        write_file_locked(self.path(stack), json.dumps(record.model_dump(), sort_keys=True).encode() + b"\n",
                          file_mode=0o600)


def decide_build(
    record: BuildRecord | None, *, now: float, max_age_days: int,
    images_present: Callable[[Sequence[str]], bool], fingerprint: Callable[[], str | None],
) -> BuildDecision:
    """Age gate and image presence first (always answerable locally), then the inputs fingerprint.

    An unavailable fingerprint keeps the previous decision: the age gate bounds the resulting drift.
    """
    if record is None:
        return BuildDecision(build=True, reason="no build record")
    age = int((now - record.built_at) // SECONDS_PER_DAY)
    if age >= max_age_days:
        return BuildDecision(build=True, reason=f"last build {age} days ago (limit {max_age_days})")
    if not images_present(record.image_ids):
        return BuildDecision(build=True, reason="recorded image is missing")
    current = fingerprint()
    if current is None:
        return BuildDecision(build=False, reason="fingerprint unavailable; treated as unchanged",
                             fingerprint_unverified=True)
    if current != record.fingerprint:
        return BuildDecision(build=True, reason="build inputs changed")
    return BuildDecision(build=False, reason="fingerprint unchanged, including base image digests")
