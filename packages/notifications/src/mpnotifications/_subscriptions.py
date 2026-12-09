"""Private subscription schema and atomic JSON snapshots."""

from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from mpcore.credentials import _open_secret_fd, _read_secret_from_fd
from mpcore.fs import write_file_locked

_NonemptyText = Annotated[str, Field(min_length=1, strict=True)]


class _Subscription(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    generation: _NonemptyText
    endpoint: _NonemptyText = Field(repr=False)
    p256dh: _NonemptyText = Field(repr=False)
    auth: _NonemptyText = Field(repr=False)


_Registry = dict[_NonemptyText, dict[_NonemptyText, _Subscription]]
_REGISTRY_CODEC = TypeAdapter(_Registry)


def _read_registry(path: Path) -> _Registry:
    opened = _open_secret_fd(path, require_mode_0600=True, ref_name="push subscriptions")
    if opened is None:
        return {}
    fd, _ = opened
    try:
        return _REGISTRY_CODEC.validate_json(_read_secret_from_fd(fd))
    except ValidationError:
        raise ValueError("Malformed push subscription store.") from None


def _write_registry(path: Path, registry: _Registry) -> None:
    write_file_locked(
        path, _REGISTRY_CODEC.dump_json(registry), mode="atomic", file_mode=0o600, already_locked=True
    )
