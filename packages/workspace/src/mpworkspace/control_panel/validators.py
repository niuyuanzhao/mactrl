"""Validate policy documents with the consuming service's own public loaders, never a local schema copy."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
import importlib
import json
from pathlib import Path
import tempfile
from typing import Any

from pydantic import ValidationError

from mpcore.resource import ResourceError

Validator = Callable[[bytes], Any]

GATEWAY_POLICY_KINDS = frozenset({"compaction_policy", "context_overrides", "decision_policy", "subagent_policy"})


class PolicyInvalid(ValueError):
    """The consumer's schema rejected the document."""


class PolicyUnavailable(RuntimeError):
    """The consumer's validator could not be loaded, so nothing may be written.

    ``kind`` names the underlying failure (an exception class name) for the legacy reply text.
    """

    def __init__(self, message: str, *, kind: str = "RuntimeError") -> None:
        super().__init__(message)
        self.kind = kind


def _import(module: str) -> Any:
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise PolicyUnavailable(f"validator module {module} is not importable: {exc}",
                                kind=type(exc).__name__) from None


def legacy_shape(value: Any) -> Any:
    """Return a consumer-validated policy as the legacy normalized dictionary (defaults filled, no `_comment`)."""
    to_config = getattr(value, "to_config", None)
    if callable(to_config):
        return to_config()
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(by_alias=True, exclude_none=False)
    return value


def _with_temp_file(data: bytes, suffix: str, check: Callable[[Path], Any]) -> Any:
    with tempfile.TemporaryDirectory(prefix="mp-policy-check-") as tmp:
        path = Path(tmp) / f"candidate{suffix}"
        path.write_bytes(data)
        try:
            return check(path)
        except (ResourceError, ValidationError, ValueError, TypeError) as exc:
            raise PolicyInvalid(str(exc).replace(str(path), "<candidate>")[:300]) from None


_CONTEXT_DOCUMENTS = {"compaction_policy": "compaction_document", "context_overrides": "overrides_document"}


def gateway_policy_validator(kind: str) -> Validator:
    """Return a validator using the gateway's own hot loader for the kind; it returns the legacy-shape value.

    Compaction and context overrides load through `mpgateway.context` (the documents the route
    loop reads); decision and subagent policies load through `mpgateway.plugins.load_plugin_bundle`
    and their underlying SnapshotLoader. The value is the normalized dictionary the legacy validators returned.
    """
    if kind not in GATEWAY_POLICY_KINDS:
        raise ValueError(f"unknown gateway policy kind {kind!r}")

    def validate(data: bytes) -> Any:
        if kind in _CONTEXT_DOCUMENTS:
            context = _import("mpgateway.context")

            def check_document(path: Path) -> Any:
                document = getattr(context, _CONTEXT_DOCUMENTS[kind])(path)
                value = document.get()
                if value is None:
                    raise ValueError(document.status().get("error") or f"{kind} rejected")
                return legacy_shape(value)

            return _with_temp_file(data, ".json", check_document)
        plugins = _import("mpgateway.plugins")

        def check(path: Path) -> Any:
            bundle = plugins.load_plugin_bundle(**{f"{kind}_path": path})
            loader = getattr(getattr(bundle, kind, None), "loader", None)
            if loader is None:
                raise PolicyUnavailable(f"gateway plugin bundle exposes no loader for {kind}", kind="AttributeError")
            return legacy_shape(loader.load().value)

        return _with_temp_file(data, ".json", check)

    return validate


def gateway_routes_validator(data: bytes) -> Any:
    """Load a routes document through the gateway's public `GatewayConfigLoader`."""
    config = _import("mpgateway.config")
    return _with_temp_file(data, ".yaml", lambda path: config.GatewayConfigLoader(path).load().value)


def gateway_candidate_key(upstream: str) -> str:
    """The gateway's candidate key for an upstream id (effort suffix dropped, separators folded)."""
    config = _import("mpgateway.config")
    return config.safe_name(config.species_of(upstream))


def cpa_overrides_module() -> Any:
    """Return `mpgateway.cpa.cpa_overrides`, the single owner of the declaration schema and channel table."""
    return _import("mpgateway.cpa.cpa_overrides")


def _validate_json(data: bytes, module: Any, label: str) -> Any:
    try:
        doc = json.loads(data)
    except ValueError as exc:
        raise PolicyInvalid(f"{label} is not JSON: {exc}") from None
    try:
        return module.validate(doc)
    except module.Invalid as exc:
        raise PolicyInvalid(str(exc)[:300]) from None


def cpa_overrides_validator(data: bytes) -> Any:
    """Validate a CPA override declaration with `mpgateway.cpa.cpa_overrides.validate`."""
    return _validate_json(data, cpa_overrides_module(), "declaration")


def agy_safety_policy_validator(data: bytes) -> Any:
    """Validate the sentinel policy with `mpgateway.agy_safety_sentinel.validate`."""
    return _validate_json(data, _import("mpgateway.agy_safety_sentinel"), "policy")


def agy_safety_policy_metadata() -> tuple[dict[str, Any], list[str]]:
    """Return the sentinel's defaults and allowed verdicts for the policy editor."""
    module = _import("mpgateway.agy_safety_sentinel")
    return deepcopy(module.DEFAULT_POLICY), list(module.ALLOWED_VERDICTS)


def agy_safety_guarded_channel() -> str | None:
    """Return the channel the sentinel guards, as declared by the sentinel module itself."""
    channel = getattr(_import("mpgateway.agy_safety_sentinel"), "GUARDED_CHANNEL", None)
    return channel if isinstance(channel, str) and channel else None


def _import_optional_searchrag() -> Any:
    """Import optional ``mpsearchrag.policy``, raising ``PolicyUnavailable`` when the plugin is absent."""
    try:
        return importlib.import_module("mpsearchrag.policy")
    except ImportError as exc:
        raise PolicyUnavailable(
            f"validator module mpsearchrag.policy is not importable: {exc}",
            kind=type(exc).__name__,
        ) from None


def searxng_rag_rerank_model_fields() -> dict[str, str]:
    """Expose the sidecar's provider model-list keys without a browser copy of the policy schema."""
    policy = _import_optional_searchrag().DEFAULT_POLICY["rerank"]
    return {name.removesuffix("_models"): name for name in policy if name.endswith("_models")}


def searxng_rag_policy_validator(data: bytes) -> Any:
    """Validate with the search sidecar's `mpsearchrag.policy.validate_policy(doc) -> (ok, error)`."""
    module = _import_optional_searchrag()
    check = getattr(module, "validate_policy", None)
    if not callable(check):
        raise PolicyUnavailable("mpsearchrag.policy.validate_policy is not available", kind="AttributeError")
    try:
        doc = json.loads(data)
    except ValueError as exc:
        raise PolicyInvalid(f"policy is not JSON: {exc}") from None
    good, error = check(doc)
    if not good:
        raise PolicyInvalid(str(error or "invalid_policy")[:300])
    return doc
