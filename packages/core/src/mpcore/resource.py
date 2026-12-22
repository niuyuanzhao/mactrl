"""Universal structured resource snapshots, locked CAS stores, and owned YAML edits."""

from __future__ import annotations

import copy
import io
import json
import math
import os
import plistlib
import threading
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

import tomlkit
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from mpcore.fs import _lock_path_for, ensure_local, file_lock, sha256_hex, write_file_locked

try:
    from ruamel.yaml import YAML as _RuamelYAML  # type: ignore[import-not-found]
except ImportError:
    _RuamelYAML = None

Codec = Literal["json", "yaml", "toml", "plist", "text"]
WriteMode = Literal["atomic", "bind_mount_inplace"]
ReloadPolicy = Literal["last_good", "current_required"]
MergeMode = Literal["replace", "deep_merge"]
_RESOURCE_WRITE_MODES = ("atomic", "bind_mount_inplace")
_READ_ATTEMPTS = 4


class ResourceError(Exception):
    """Base error for structured resource loading and persistence."""


class ManifestError(ResourceError):
    """Raised when a required resource is missing, empty, malformed, or invalid."""


class CasConflictError(ResourceError):
    """Raised when a locked save encounters a newer on-disk revision."""

    def __init__(self, current_rev: str, current_value: Any) -> None:
        super().__init__(f"Resource revision conflict (current_rev={current_rev!r}).")
        self.current_rev = current_rev
        self.current_value = current_value


class ResourceRevision(BaseModel):
    """Immutable resource snapshot tagged with its SHA-256 revision digest."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    value: Any
    rev: str
    digest: str
    status: Literal["current", "last_good_degraded", "missing_optional"]
    error: str | None = None


@dataclass(frozen=True)
class ResourceSpec:
    """Declarative specification for a persisted structured resource."""

    path: Path
    codec: Codec
    schema: type[BaseModel] | None = None
    write_mode: WriteMode = "atomic"
    reload_policy: ReloadPolicy = "current_required"
    optional: bool = False
    default_factory: Callable[[], Any] | None = None
    file_mode: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path))
        if self.write_mode not in _RESOURCE_WRITE_MODES:
            raise ValueError(f"Unsupported write_mode: {self.write_mode!r}")


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        loc = ".".join(str(segment) for segment in err.get("loc", ())) or "<root>"
        err_type = str(err.get("type", "validation_error"))
        msg = "invalid field value" if err_type in ("value_error", "assertion_error") else str(err.get("msg", "invalid value"))
        parts.append(f"{loc}: {msg} [{err_type}]")
    return "; ".join(parts) if parts else "validation failed"


def _make_ruamel() -> Any:
    loader = _RuamelYAML(typ="rt")
    loader.preserve_quotes = True
    loader.default_flow_style = False
    return loader


def _parse_bytes(codec: Codec, data: bytes) -> Any:
    if codec == "text":
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ManifestError(f"Invalid UTF-8 text payload: {exc}") from exc

    if not data.strip():
        raise ManifestError(f"Empty {codec} payload is invalid.")

    try:
        if codec == "json":
            return json.loads(data.decode("utf-8"))
        if codec == "yaml":
            if _RuamelYAML is not None:
                parsed = _make_ruamel().load(io.BytesIO(data))
            else:
                parsed = yaml.safe_load(data.decode("utf-8"))
            if parsed is None:
                raise ManifestError("Empty YAML document is invalid.")
            return parsed
        if codec == "toml":
            return tomllib.loads(data.decode("utf-8"))
        if codec == "plist":
            return plistlib.loads(data)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError(f"Failed to parse {codec} payload: {exc}") from exc

    raise ManifestError(f"Unsupported codec: {codec!r}")


def _to_plain_data(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="python")
    if isinstance(value, Mapping):
        return {k: _to_plain_data(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_plain_data(v) for v in value]
    if isinstance(value, tuple):
        return [_to_plain_data(v) for v in value]
    return value


def _serialize_value(codec: Codec, value: Any, *, existing_bytes: bytes | None = None) -> bytes:
    plain = _to_plain_data(value)
    if codec == "text":
        if not isinstance(plain, str):
            raise ResourceError("text codec requires a string value.")
        return plain.encode("utf-8")
    if codec == "json":
        return (json.dumps(plain, indent=2, sort_keys=False) + "\n").encode("utf-8")
    if codec == "yaml":
        if _RuamelYAML is not None:
            rt = _make_ruamel()
            target = plain
            if existing_bytes is not None and isinstance(plain, dict):
                try:
                    loaded = rt.load(io.BytesIO(existing_bytes))
                    if isinstance(loaded, dict):
                        _sync_commented_map(loaded, plain)
                        target = loaded
                except Exception:
                    target = plain
            buf = io.StringIO()
            rt.dump(target, buf)
            return buf.getvalue().encode("utf-8")
        return yaml.safe_dump(plain, sort_keys=False, allow_unicode=True).encode("utf-8")
    if codec == "toml":
        if not isinstance(plain, Mapping):
            raise ResourceError("toml codec requires a mapping value.")
        rendered = tomlkit.dumps(dict(plain))
        if rendered and not rendered.endswith("\n"):
            rendered += "\n"
        return rendered.encode("utf-8")
    if codec == "plist":
        return plistlib.dumps(plain, fmt=plistlib.FMT_XML, sort_keys=False)
    raise ResourceError(f"Unsupported codec: {codec!r}")


def _sync_commented_seq(target: list[Any], source: list[Any]) -> None:
    if _to_plain_data(target) == source:
        return
    if len(target) == len(source):
        for idx, (existing, new_val) in enumerate(zip(target, source)):
            if isinstance(existing, dict) and isinstance(new_val, Mapping):
                _sync_commented_map(existing, new_val)
            elif isinstance(existing, list) and isinstance(new_val, list):
                _sync_commented_seq(existing, new_val)
            elif _to_plain_data(existing) != new_val:
                target[idx] = copy.deepcopy(new_val)
        return
    # Preserve matching dict entries in place (e.g., removing/appending a plugin entry in `plugins:`).
    remaining = list(range(len(target)))
    matched: list[tuple[int | None, Any]] = []
    for new_val in source:
        found_idx: int | None = None
        for idx in remaining:
            if _to_plain_data(target[idx]) == new_val:
                found_idx = idx
                break
        if found_idx is not None:
            remaining.remove(found_idx)
        matched.append((found_idx, new_val))
    # Delete unmatched items from the back, then rebuild preserving existing commented nodes.
    new_items = [target[idx] if idx is not None else copy.deepcopy(val) for idx, val in matched]
    target[:] = new_items


def _sync_commented_map(target: dict[Any, Any], source: Mapping[Any, Any]) -> None:
    for key in list(target.keys()):
        if key not in source:
            del target[key]
    for key, val in source.items():
        if key in target:
            existing = target[key]
            if isinstance(existing, dict) and isinstance(val, Mapping):
                _sync_commented_map(existing, val)
                continue
            if isinstance(existing, list) and isinstance(val, list):
                _sync_commented_seq(existing, val)
                continue
            if _to_plain_data(existing) == val:
                continue
        target[key] = copy.deepcopy(val)


def _validate_value(spec: ResourceSpec, raw_value: Any) -> Any:
    if spec.schema is None:
        return raw_value
    try:
        return spec.schema.model_validate(raw_value)
    except ValidationError as exc:
        summary = _format_validation_error(exc)
        raise ManifestError(f"Schema validation failed for {spec.path}: {summary}") from exc


def _deep_merge(base: Any, patch: Any) -> Any:
    if isinstance(base, Mapping) and isinstance(patch, Mapping):
        merged = {k: copy.deepcopy(v) for k, v in base.items()}
        for key, val in patch.items():
            if key in merged and isinstance(merged[key], Mapping) and isinstance(val, Mapping):
                merged[key] = _deep_merge(merged[key], val)
            else:
                merged[key] = copy.deepcopy(val)
        return merged
    return copy.deepcopy(patch)


def _stat_signature(st: Any) -> tuple[Any, ...]:
    return (
        getattr(st, "st_dev", None),
        getattr(st, "st_ino", None),
        getattr(st, "st_ctime_ns", None),
        getattr(st, "st_mtime_ns", None),
        st.st_size,
    )


def _read_stable_bytes(path: Path, attempts: int = _READ_ATTEMPTS) -> bytes:
    """Read full bytes requiring two consecutive identical (stat, bytes) snapshots."""
    ensure_local(path)
    last_snapshot: tuple[tuple[Any, ...], bytes] | None = None
    for _ in range(max(attempts, 2)):
        with open(path, "rb") as handle:
            data = handle.read()
        try:
            st = os.stat(path)
        except FileNotFoundError:
            raise
        except OSError:
            last_snapshot = None
            continue
        if st.st_size != len(data):
            last_snapshot = None
            continue
        current_snapshot = (_stat_signature(st), data)
        if last_snapshot is not None and current_snapshot == last_snapshot:
            return data
        last_snapshot = current_snapshot
    raise ManifestError(f"Unstable snapshot read for {path}: file changed across {attempts} attempts.")


def _default_missing_revision(spec: ResourceSpec) -> ResourceRevision:
    value = spec.default_factory() if spec.default_factory is not None else None
    if value is not None and spec.schema is not None and not isinstance(value, spec.schema):
        value = _validate_value(spec, value)
    return ResourceRevision(
        value=copy.deepcopy(value),
        rev="",
        digest="",
        status="missing_optional",
        error=None,
    )


def _parse_and_build_revision(spec: ResourceSpec, raw: bytes, *, digest: str | None = None) -> ResourceRevision:
    if len(raw) == 0 and spec.codec != "text":
        raise ManifestError(f"Resource {spec.path} is zero-byte.")
    if len(raw) == 0 and not spec.optional:
        raise ManifestError(f"Required resource {spec.path} is zero-byte.")
    parsed = _parse_bytes(spec.codec, raw)
    validated = _validate_value(spec, parsed)
    if digest is None:
        digest = sha256_hex(raw)
    return ResourceRevision(
        value=validated,
        rev=digest,
        digest=digest,
        status="current",
        error=None,
    )


def _clone_revision(rev: ResourceRevision, **updates: Any) -> ResourceRevision:
    payload = {
        "value": copy.deepcopy(rev.value),
        "rev": rev.rev,
        "digest": rev.digest,
        "status": rev.status,
        "error": rev.error,
    }
    payload.update(updates)
    return ResourceRevision(**payload)


class _SnapshotReadError(ManifestError):
    def __init__(self, code: str, message: str, degraded_message: str) -> None:
        super().__init__(message)
        self.code = code
        self.degraded_message = degraded_message


def _observe_revision(spec: ResourceSpec, previous: ResourceRevision | None) -> ResourceRevision:
    try:
        raw = _read_stable_bytes(spec.path)
    except FileNotFoundError as exc:
        if spec.optional:
            return _default_missing_revision(spec)
        raise _SnapshotReadError("missing", f"Required resource missing: {spec.path}",
                                 f"Resource missing: {exc}") from exc
    except OSError as exc:
        raise _SnapshotReadError("unreadable", f"Failed to read {spec.path}: {exc}",
                                 f"Read error: {exc}") from exc
    digest = sha256_hex(raw)
    if previous is not None and previous.digest == digest:
        return previous
    return _parse_and_build_revision(spec, raw, digest=digest)


class SnapshotLoader:
    """Digest-checked resource loader supporting optional last-good degradation."""

    def __init__(self, spec: ResourceSpec) -> None:
        self._spec = spec
        self._lock = threading.Lock()
        self._last_good: ResourceRevision | None = None
        self._latest: ResourceRevision | None = None

    def cached(self) -> ResourceRevision | None:
        """Return the most recently published revision from memory without disk I/O."""
        with self._lock:
            return _clone_revision(self._latest) if self._latest is not None else None

    def refresh(self) -> ResourceRevision:
        """Read, parse, and validate from disk and publish the latest revision."""
        return self.load()

    def load(self) -> ResourceRevision:
        """Read, parse, and validate the configured resource with stale-stat retry."""
        with self._lock:
            try:
                rev = _observe_revision(self._spec, self._last_good)
            except ManifestError as exc:
                if self._spec.reload_policy != "last_good" or self._last_good is None:
                    raise
                error = exc.degraded_message if isinstance(exc, _SnapshotReadError) else str(exc)
                rev = _clone_revision(self._last_good, status="last_good_degraded", error=error)
            if rev.status == "current":
                self._last_good = rev
            self._latest = rev
            return _clone_revision(rev)


_View = TypeVar("_View")


@dataclass(frozen=True)
class ProjectedSnapshot(Generic[_View]):
    """A single publication of a revision, derived view, and redacted status."""

    revision: ResourceRevision | None
    view: _View | None
    status: Literal["current", "last_good_degraded", "missing_optional", "unavailable"]
    error: str | None = None


class ProjectedSnapshotLoader(Generic[_View]):
    """Serialize refreshes without holding the serving lock during I/O or projection."""

    def __init__(self, spec: ResourceSpec, projector: Callable[[ResourceRevision], _View], *,
                 default_factory: Callable[[], _View] | None = None) -> None:
        self._spec = spec
        self._projector = projector
        self._default = None if default_factory is None else default_factory()
        self._refresh_lock = threading.Lock()
        self._publication_lock = threading.Lock()
        self._last_good: ProjectedSnapshot[_View] | None = None
        self._published = ProjectedSnapshot(None, self._default, "unavailable")

    def cached(self) -> ProjectedSnapshot[_View]:
        """Return the current in-memory epoch, including the cold unavailable default."""
        with self._publication_lock:
            snapshot = self._published
        return copy.deepcopy(snapshot)

    def load(self, *, cached_only: bool = False) -> ProjectedSnapshot[_View]:
        """Refresh synchronously unless the caller explicitly requests memory only."""
        return self.cached() if cached_only else self.refresh()

    def refresh(self) -> ProjectedSnapshot[_View]:
        """Read and project once per digest, then publish one complete epoch."""
        with self._refresh_lock:
            previous = self._last_good
            try:
                revision = _observe_revision(self._spec, previous.revision if previous else None)
            except _SnapshotReadError as exc:
                snapshot = self._failure(exc.code)
            except ManifestError:
                snapshot = self._failure("invalid")
            else:
                if revision.status == "missing_optional":
                    self._last_good = None  # An explicit absence revokes the previous epoch.
                if previous is not None and revision is previous.revision:
                    snapshot = previous
                else:
                    try:
                        view = (self._default if revision.status == "missing_optional" and revision.value is None
                                else self._projector(_clone_revision(revision)))
                        snapshot = ProjectedSnapshot(revision, copy.deepcopy(view), revision.status)
                    except Exception:
                        snapshot = self._failure("projection_failed")
                if snapshot.status == "current":
                    self._last_good = snapshot
            with self._publication_lock:
                self._published = snapshot
        return copy.deepcopy(snapshot)

    def _failure(self, code: str) -> ProjectedSnapshot[_View]:
        previous = self._last_good
        if (self._spec.reload_policy == "last_good" and previous is not None
                and previous.revision is not None):
            revision = _clone_revision(previous.revision, status="last_good_degraded", error=code)
            return ProjectedSnapshot(revision, previous.view, "last_good_degraded", code)
        return ProjectedSnapshot(None, self._default, "unavailable", code)


@dataclass(frozen=True)
class YamlEditResult:
    """Validated source splice with character offsets into the original text."""

    text: str
    start: int
    end: int
    changed: bool


def _owned_yaml_document(text: str) -> tuple[yaml.MappingNode, dict[Any, Any]]:
    # Use the same composer/constructor as safe_load, with a check before any key can collapse.
    try:
        loader = yaml.SafeLoader(text)
        try:
            root = loader.get_single_node()
            if not isinstance(root, yaml.MappingNode):
                raise ManifestError("Owned YAML edits require a mapping document.")
            seen: set[yaml.Node] = set()

            def check(node: yaml.Node) -> None:
                if node in seen:
                    raise ManifestError("Ambiguous YAML alias or recursive node.")
                seen.add(node)
                if isinstance(node, yaml.MappingNode):
                    keys: set[Any] = set()
                    for key, child in node.value:
                        if not isinstance(key, yaml.ScalarNode) or key.tag == "tag:yaml.org,2002:merge":
                            raise ManifestError("Ambiguous YAML mapping key.")
                        key_value = loader.construct_object(key)
                        if key_value in keys:
                            raise ManifestError("Duplicate YAML mapping key.")
                        keys.add(key_value)
                        check(key)
                        check(child)
                elif isinstance(node, yaml.SequenceNode):
                    for child in node.value:
                        check(child)

            check(root)
            return root, loader.construct_document(root)
        finally:
            loader.dispose()
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        raise ManifestError("Invalid YAML document for owned edit.") from None


def _yaml_value_end(node: yaml.Node) -> int:
    """Exclude layout and comments after the last token of a block container."""
    if isinstance(node, yaml.MappingNode) and not node.flow_style and node.value:
        return _yaml_value_end(node.value[-1][1])
    if isinstance(node, yaml.SequenceNode) and not node.flow_style and node.value:
        return _yaml_value_end(node.value[-1])
    return node.end_mark.index


def _yaml_same(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return len(left) == len(right) and all(
            _yaml_same(a, b) and _yaml_same(left[a], right[b]) for a, b in zip(left, right)
        )
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_yaml_same(a, b) for a, b in zip(left, right))
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    return bool(left == right)


def _without_yaml_key(doc: dict[Any, Any], key_path: tuple[str, ...]) -> dict[Any, Any]:
    current = dict(doc)
    key = key_path[0]
    if len(key_path) == 1:
        current.pop(key, None)
    elif isinstance(current.get(key), dict):
        current[key] = _without_yaml_key(current[key], key_path[1:])
    else:
        raise ManifestError("Owned YAML edit changed the parent mapping.")
    return current


def owned_yaml_edit(
    text: str, *, key_path: Sequence[str], patch_fn: Callable[[Any, int, int], str],
    allow_missing: bool = False,
) -> YamlEditResult:
    """Splice only a mapping value, then verify no unowned YAML semantics changed.

    The callback gets the composed value node and its character offsets. For a
    missing leaf it gets None and a zero-width insertion point in its existing
    parent; the callback supplies indentation and delimiters for new entries.
    """
    if isinstance(key_path, str) or not key_path or any(not isinstance(key, str) for key in key_path):
        raise ValueError("key_path must contain one or more string keys.")
    path = tuple(key_path)
    root, before = _owned_yaml_document(text)
    parent = root
    owned: yaml.Node | None = None
    for index, key in enumerate(path):
        owned = next((value for name, value in parent.value
                      if name.tag == "tag:yaml.org,2002:str" and name.value == key), None)
        if index == len(path) - 1:
            break
        if not isinstance(owned, yaml.MappingNode):
            raise ManifestError("Owned YAML parent is missing or is not a mapping.")
        parent = owned

    if owned is not None:
        start, end = owned.start_mark.index, _yaml_value_end(owned)
    elif not allow_missing:
        raise ManifestError("Owned YAML key is missing.")
    elif parent.flow_style:
        start = end = parent.end_mark.index - 1  # Before the closing brace.
    else:
        end = _yaml_value_end(parent)
        if end and text[end - 1] not in "\r\n":
            # Do not steal an inline comment attached to the preceding entry.
            end = text.find("\n", end, parent.end_mark.index) + 1 or parent.end_mark.index
        start = end

    replacement = patch_fn(owned, start, end)
    if not isinstance(replacement, str):
        raise TypeError("Owned YAML patch must return a string.")
    if replacement == text[start:end]:
        return YamlEditResult(text, start, end, False)
    edited = text[:start] + replacement + text[end:]
    _, after = _owned_yaml_document(edited)
    current = after
    for key in path:
        if not isinstance(current, dict) or key not in current:
            raise ManifestError("Owned YAML replacement did not produce the intended key.")
        current = current[key]
    if not _yaml_same(_without_yaml_key(before, path), _without_yaml_key(after, path)):
        raise ManifestError("Owned YAML edit changed unowned values.")
    return YamlEditResult(edited, start, end, True)


class ResourceStore:
    """Locked transactional reader and writer for a structured resource."""

    def __init__(self, spec: ResourceSpec) -> None:
        self._spec = spec

    def _read_unlocked(self) -> tuple[ResourceRevision, bytes | None]:
        ensure_local(self._spec.path)
        try:
            raw = self._spec.path.read_bytes()
        except FileNotFoundError as exc:
            if self._spec.optional:
                return _default_missing_revision(self._spec), None
            raise ManifestError(f"Required resource missing: {self._spec.path}") from exc
        return _parse_and_build_revision(self._spec, raw), raw

    def _write_unlocked(self, data: bytes) -> None:
        if self._spec.write_mode not in _RESOURCE_WRITE_MODES:
            raise ValueError(f"Unsupported write_mode: {self._spec.write_mode!r}")
        write_file_locked(
            self._spec.path,
            data,
            mode=self._spec.write_mode,
            file_mode=self._spec.file_mode,
            already_locked=True,
        )

    def read(self) -> ResourceRevision:
        """Read and validate the resource under its exclusive companion lock."""
        with file_lock(_lock_path_for(self._spec.path)):
            rev, _ = self._read_unlocked()
            return _clone_revision(rev)

    def save(
        self,
        candidate: Any,
        *,
        expected_rev: str | None = None,
        merge_mode: MergeMode = "replace",
        post_verify: Callable[[ResourceRevision], Any] | None = None,
    ) -> ResourceRevision:
        """Validate, check CAS precondition, write, and optionally post-verify under lock."""
        if merge_mode not in ("replace", "deep_merge"):
            raise ValueError(f"Unsupported merge_mode: {merge_mode!r}")

        with file_lock(_lock_path_for(self._spec.path)):
            prior_bytes: bytes | None = None
            current_rev: ResourceRevision | None = None
            if self._spec.path.exists():
                current_rev, prior_bytes = self._read_unlocked()
            elif self._spec.optional:
                current_rev = _default_missing_revision(self._spec)

            observed_rev = "" if current_rev is None else current_rev.rev
            if expected_rev is not None and observed_rev != expected_rev:
                winner_val = None if current_rev is None else copy.deepcopy(current_rev.value)
                raise CasConflictError(observed_rev, winner_val)

            if merge_mode == "deep_merge" and current_rev is not None and current_rev.value is not None:
                base_plain = _to_plain_data(current_rev.value)
                patch_plain = _to_plain_data(candidate)
                if not isinstance(base_plain, Mapping) or not isinstance(patch_plain, Mapping):
                    raise ResourceError("deep_merge requires mapping values.")
                merged = _deep_merge(base_plain, patch_plain)
            else:
                merged = candidate

            validated = _validate_value(self._spec, merged)
            encoded = _serialize_value(self._spec.codec, validated, existing_bytes=prior_bytes)
            new_rev = _parse_and_build_revision(self._spec, encoded)
            self._write_unlocked(encoded)

            if post_verify is not None:
                try:
                    verdict = post_verify(_clone_revision(new_rev))
                    if verdict is False:
                        raise ResourceError("Post-write verification returned False.")
                except BaseException as exc:
                    try:
                        if prior_bytes is not None:
                            self._write_unlocked(prior_bytes)
                        else:
                            self._spec.path.unlink(missing_ok=True)
                    except OSError as rollback_exc:
                        exc.add_note(f"Rollback after post_verify failure failed: {rollback_exc}")
                    raise

            return _clone_revision(new_rev)
