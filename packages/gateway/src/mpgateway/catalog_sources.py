"""Catalog sources beside CPA: the egress-checked JSON fetch and thinking levels from bridge model lists.

``bridge-catalogs.json`` maps a CPA channel prefix to the bridge's own OpenAI-style model list::

    {"catalogs": {"<channel>": {"url": "http://host:port/v1/models", "key": "file:/data/<name>.key",
                                "level_map": {"extra_high": "xhigh"}}}}

Optional fields say where the list and its fields live (``items`` defaults to ``data``, ``id`` to ``id``,
``levels`` to ``thinking_levels``) and which request header carries the key (``key_header``, default
``Authorization`` sent as ``Bearer <key>``; any other header gets the bare key). ``key`` is a reference,
``env:NAME`` or ``file:/absolute/path`` (mode 0600), resolved for each fetch; the secret is never logged,
cached or returned. ``level_map`` renames bridge levels (compared lowercase) to gateway effort ids.

A listed model with an empty level list cannot think; a model without the field, or whose levels are all
outside the gateway vocabulary, stays unknown. Each declaration is fetched through one TTL-coalesced
probe; after a failure the last good reply of that declaration is served and marked stale.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from mpcore.cache import ObservedSource
from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.http_guard import EgressPolicy, resolve_egress_url
from pydantic import RootModel, field_validator
from starlette.concurrency import run_in_threadpool

from .context import HotDocument

BRIDGE_PROBE_TTL_S = 60.0
BRIDGE_FETCH_TIMEOUT_S = 5.0
_CHANNEL_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")
_FIELD_RE = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")
_HEADER_RE = re.compile(r"\A[A-Za-z0-9-]{1,64}\Z")
_ENV_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_LEVEL_RE = re.compile(r"\A[a-z0-9_-]{1,32}\Z")
_DEFAULTS = {"key_header": "Authorization", "items": "data", "id": "id", "levels": "thinking_levels"}
_SPEC_FIELDS = frozenset({"url", "key", "level_map", *_DEFAULTS})

ClientFactory = Callable[[], httpx.AsyncClient]


class CatalogFetchError(Exception):
    """A catalog read failed; ``reason`` is a short code that never contains secret material."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _default_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, follow_redirects=False)


async def get_json(url: str, *, egress: EgressPolicy, headers: Mapping[str, str] | None = None,
                   timeout_s: float = 10.0, client_factory: ClientFactory | None = None) -> Any:
    """Egress-checked GET without redirects; returns the decoded JSON body of a 200 reply."""
    decision = await run_in_threadpool(lambda: resolve_egress_url(url, policy=egress))
    if not decision.allowed:
        raise CatalogFetchError("egress_denied")
    try:
        async with (client_factory or _default_client)() as client:
            response = await client.get(url, headers=dict(headers or {}), timeout=timeout_s)
    except (httpx.HTTPError, ValueError) as exc:
        raise CatalogFetchError(f"transport_{type(exc).__name__}") from None
    if response.status_code != 200:
        raise CatalogFetchError(f"http_{response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise CatalogFetchError("bad_response") from None


def _check_url(value: Any) -> str:
    if not isinstance(value, str) or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError("catalog url must be a printable string")
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise ValueError("catalog url is malformed") from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("catalog url must be http(s) without credentials, query or fragment")
    return value


def _check_key(value: Any) -> str:
    if isinstance(value, str) and value.startswith("env:") and _ENV_RE.fullmatch(value[4:]):
        return value
    if (isinstance(value, str) and value.startswith("file:") and value[5:].startswith("/")
            and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)):
        return value
    raise ValueError("catalog key must be an env:NAME or file:/absolute/path reference")


def validate_bridge_catalogs(doc: Any) -> dict[str, Any]:
    """Normalize a ``bridge-catalogs.json`` document to ``{"catalogs": {channel: spec}}`` with defaults filled."""
    if not isinstance(doc, Mapping) or any(k != "catalogs" and not str(k).startswith("_") for k in doc):
        raise ValueError("document allows only 'catalogs' and '_'-prefixed comment keys")
    catalogs = doc.get("catalogs", {})
    if not isinstance(catalogs, Mapping):
        raise ValueError("catalogs must be an object keyed by channel prefix")
    out: dict[str, dict[str, Any]] = {}
    for channel, spec in catalogs.items():
        if not isinstance(channel, str) or not _CHANNEL_RE.fullmatch(channel):
            raise ValueError("catalog channel must be a lowercase CPA prefix")
        if not isinstance(spec, Mapping) or any(k not in _SPEC_FIELDS and not str(k).startswith("_") for k in spec):
            raise ValueError("catalog entry has unknown fields")
        entry: dict[str, Any] = {"url": _check_url(spec.get("url"))}
        if spec.get("key") is not None:
            entry["key"] = _check_key(spec["key"])
        for name, default in _DEFAULTS.items():
            value = spec.get(name, default)
            if not isinstance(value, str) or not (_HEADER_RE if name == "key_header" else _FIELD_RE).fullmatch(value):
                raise ValueError("catalog field names must be short identifiers")
            entry[name] = value
        level_map = spec.get("level_map", {})
        if not isinstance(level_map, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) and _LEVEL_RE.fullmatch(k.lower()) and _LEVEL_RE.fullmatch(v)
                for k, v in level_map.items()):
            raise ValueError("level_map must map bridge level names to effort ids")
        entry["level_map"] = {k.lower(): v for k, v in level_map.items()}
        out[channel] = entry
    return {"catalogs": out}


class _BridgeCatalogsDoc(RootModel[dict[str, Any]]):
    @field_validator("root", mode="before")
    @classmethod
    def _validate(cls, value: Any) -> dict[str, Any]:
        return validate_bridge_catalogs(value)


def bridge_catalogs_document(path: Path | str | None) -> HotDocument:
    """Hot-reloaded ``bridge-catalogs.json``."""
    return HotDocument(path, _BridgeCatalogsDoc, label="bridge-catalogs.json")


def _items(raw: Any, spec: Mapping[str, Any]) -> list[Any]:
    items = raw.get(spec["items"]) if isinstance(raw, Mapping) else None
    if not isinstance(items, list):
        raise CatalogFetchError("bad_response")
    return items


def bridge_thinking_caps(raw: Any, spec: Mapping[str, Any],
                         vocabulary: Sequence[str]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Caps per model id from one bridge reply, plus the bridge levels outside ``vocabulary`` (dropped)."""
    order = {level: index for index, level in enumerate(vocabulary)}
    caps: dict[str, dict[str, Any]] = {}
    unmapped: set[str] = set()
    for item in _items(raw, spec):
        if not isinstance(item, Mapping):
            continue
        model_id = item.get(spec["id"])
        reported = item.get(spec["levels"])
        if not isinstance(model_id, str) or not model_id.strip() or not isinstance(reported, list):
            continue
        level_map = spec["level_map"]
        names = {level_map.get(lv.strip().lower(), lv.strip().lower()) for lv in reported if isinstance(lv, str)}
        known = sorted((name for name in names if name in order), key=order.__getitem__)
        unmapped.update(names.difference(order))
        if not reported:
            caps[model_id.strip()] = {"thinking": False, "src": "bridge"}
        elif known:
            caps[model_id.strip()] = {"thinking": True, "levels": known, "min": None, "max": None, "src": "bridge"}
    return caps, sorted(unmapped)


class BridgeCatalogs:
    """Read the declared bridge model lists concurrently and project their thinking levels per channel."""

    def __init__(self, document: HotDocument, *, broker: CredentialBroker, egress: EgressPolicy,
                 reserved_names: frozenset[str] = frozenset(), client_factory: ClientFactory | None = None,
                 timeout_s: float = BRIDGE_FETCH_TIMEOUT_S, ttl_s: float = BRIDGE_PROBE_TTL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._document = document
        self._broker = broker
        self._egress = egress
        self._reserved = reserved_names
        self._client_factory = client_factory
        self._timeout_s = timeout_s
        self._last_good: dict[str, Any] = {}
        self._probe = ObservedSource(self._observe, ttl_seconds=ttl_s, clock=clock)

    def _headers(self, channel: str, spec: Mapping[str, Any]) -> dict[str, str]:
        reference = spec.get("key")
        if reference is None:
            return {}
        source, location = reference.split(":", 1)
        if source == "env" and location in self._reserved:
            raise CatalogFetchError("key_reserved")
        ref = (SecretRef(name=f"bridge_catalog_{channel}", source="env", location=location) if source == "env" else
               SecretRef(name=f"bridge_catalog_{channel}", source="plain_file", location=location,
                         require_mode_0600=True))
        try:
            secret = self._broker.resolve(ref)
        except (OSError, ValueError):
            raise CatalogFetchError("key_unreadable") from None
        if secret is None:
            raise CatalogFetchError("key_missing")
        header = spec["key_header"]
        return {header: f"Bearer {secret.reveal()}" if header.lower() == "authorization" else secret.reveal()}

    async def _observe(self, probe_key: str) -> dict[str, Any]:
        declared = json.loads(probe_key)
        channel, spec = declared["channel"], declared["spec"]
        try:
            headers = await run_in_threadpool(self._headers, channel, spec)
            raw = await get_json(spec["url"], egress=self._egress, headers=headers, timeout_s=self._timeout_s,
                                 client_factory=self._client_factory)
            _items(raw, spec)
        except CatalogFetchError as exc:
            last = self._last_good.get(probe_key)
            return {"raw": last, "error": exc.reason, "stale": last is not None}
        self._last_good[probe_key] = raw
        return {"raw": raw, "error": None, "stale": False}

    async def caps(self, vocabulary: Sequence[str]) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, Any]]:
        """``({(channel, model): caps}, status)``; status covers the document and every declared channel."""
        doc = await run_in_threadpool(self._document.get)
        doc_status = self._document.status()
        catalogs = (doc or {}).get("catalogs") or {}
        keys = {channel: json.dumps({"channel": channel, "spec": spec}, sort_keys=True)
                for channel, spec in catalogs.items()}
        stale = set(self._last_good) - set(keys.values())
        for key in stale:
            self._last_good.pop(key, None)
        observed = await asyncio.gather(*(self._probe.get(key) for key in keys.values()), return_exceptions=True)
        out: dict[tuple[str, str], dict[str, Any]] = {}
        rows: list[dict[str, Any]] = []
        for (channel, spec), result in zip(catalogs.items(), observed, strict=True):
            value = ({"raw": None, "error": f"internal_{type(result).__name__}", "stale": False}
                     if isinstance(result, BaseException) else result.value)
            found: dict[str, dict[str, Any]] = {}
            unmapped: list[str] = []
            if value["raw"] is not None:
                found, unmapped = bridge_thinking_caps(value["raw"], spec, vocabulary)
            for model_id, model_caps in found.items():
                out[(channel, model_id)] = model_caps
            rows.append({"channel": channel, "ok": value["error"] is None, "error": value["error"],
                         "stale": value["stale"], "models": len(found), "unmapped": unmapped})
        return out, {"status": doc_status.get("status"), "error": doc_status.get("error"), "channels": rows}
