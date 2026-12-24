"""CPA credential-level policy: fields every OAuth credential of a provider type must carry.

Antigravity credentials must not follow CPA's global request retry: a quota 429 would rotate the
same request across accounts within seconds, which the provider treats as automated account
rotation. Credential-level ``request_retry: 0`` and ``disable_cooling: false`` keep each account on
its own per-model cooldown and stop cross-account retries. ``prefix`` is the channel name that routes
put before a model; without it CPA knows none of the account's models by their route names. New logins
lack these fields, so the overrides LaunchAgent (watching the account directory) fills them in.

Writes go through CPA's management API (``PATCH /v0/management/auth-files/fields``); CPA owns the
credential files. After a PATCH the file is read back, so a 200 without a persisted change counts
as failed. Only allow-listed fields are declarable, because the policy file is editable from the
workspace and other fields would redirect tokens or identities. Output never contains tokens,
management keys or e-mail addresses.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from mpcore.credentials import CredentialBroker, SecretRef

FIELDS: dict[str, tuple[type, int | None, int | None]] = {
    "request_retry": (int, 0, 10),
    "disable_cooling": (bool, None, None),
    "prefix": (str, None, None),
}
_PROVIDER = re.compile(r"\A[a-z][a-z0-9-]{0,31}\Z")
PATCH_PATH = "/v0/management/auth-files/fields"


class Invalid(ValueError):
    """Malformed policy document; the message is a stable code."""


def validate(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict) or set(doc) - {"_comment", "providers"}:
        raise Invalid("not_a_policy_document")
    providers = doc.get("providers", {})
    if not isinstance(providers, dict):
        raise Invalid("providers_not_an_object")
    for provider, fields in providers.items():
        if not _PROVIDER.match(str(provider)):
            raise Invalid(f"bad_provider:{provider}")
        if not isinstance(fields, dict) or not fields:
            raise Invalid(f"{provider}:fields_not_an_object")
        for key, value in fields.items():
            if key not in FIELDS:
                raise Invalid(f"{provider}:field_not_allowed:{key}")
            kind, low, high = FIELDS[key]
            if type(value) is not kind:
                raise Invalid(f"{provider}:{key}:wrong_type")
            if kind is str and not _PROVIDER.match(value):
                raise Invalid(f"{provider}:{key}:bad_name")
            if low is not None and high is not None and not low <= value <= high:
                raise Invalid(f"{provider}:{key}:out_of_range")
    return doc


def load_policy(path: Path) -> dict[str, Any]:
    """Missing file means no policy; a malformed file raises Invalid."""
    if not path.exists():
        return {"providers": {}}
    try:
        doc = json.loads(path.read_bytes())
    except ValueError as exc:
        raise Invalid("policy_not_json") from exc
    return validate(doc)


def management_key(env_file: Path | None, *, env: Mapping[str, str] | None = None,
                   broker: CredentialBroker | None = None) -> str | None:
    """``CPA_MANAGEMENT_KEY`` from the environment, else from a 0600 dotenv file; None when absent."""
    broker = broker or CredentialBroker(env=env)
    value = broker.resolve(SecretRef(name="cpa-management-key", source="env", location="CPA_MANAGEMENT_KEY"))
    if value is None and env_file is not None:
        value = broker.resolve(SecretRef(name="cpa-management-key", source="dotenv_key", location=str(env_file),
                                         key="CPA_MANAGEMENT_KEY", require_mode_0600=True))
    return value.reveal() if value is not None else None


def pending(policy: Mapping[str, Any], auth_dir: Path) -> tuple[list[tuple[str, str, dict[str, Any]]], int]:
    """Account files (top level) whose fields differ: [(file name, provider, {field: wanted})], unreadable."""
    want = policy.get("providers", {})
    out: list[tuple[str, str, dict[str, Any]]] = []
    unreadable = 0
    for path in sorted(auth_dir.glob("*.json")) if auth_dir.is_dir() and want else []:
        try:
            doc = json.loads(path.read_bytes())
        except (OSError, ValueError):
            unreadable += 1
            continue
        provider = doc.get("type") if isinstance(doc, dict) else None
        fields = want.get(provider)
        if not fields:
            continue
        diff = {k: v for k, v in fields.items() if k not in doc or type(doc[k]) is not type(v) or doc[k] != v}
        if diff:
            out.append((path.name, provider, diff))
    return out, unreadable


def _patch(base: str, key: str, name: str, fields: Mapping[str, Any],
           transport: httpx.BaseTransport | None) -> int:
    try:
        with httpx.Client(transport=transport, timeout=10.0) as client:
            response = client.patch(base.rstrip("/") + PATCH_PATH, json={"name": name, **fields},
                                    headers={"Authorization": "Bearer " + key})
        return response.status_code
    except httpx.HTTPError:
        return 0


def apply(policy: Mapping[str, Any], *, auth_dir: Path, base: str, key_provider: Any = None,
          readonly: bool = False, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """Fill missing fields; return a secret-free summary {"providers": {p: counts}, "error"}.

    ``key_provider`` is a zero-argument callable returning the management key (resolved lazily so
    read-only runs never touch the secret).
    """
    todo, unreadable = pending(policy, auth_dir)
    summary: dict[str, Any] = {"providers": {p: {"pending": 0, "patched": 0, "failed": 0}
                                             for p in policy.get("providers", {})},
                               "unreadable_auth_files": unreadable, "error": None}
    for _, provider, _ in todo:
        summary["providers"][provider]["pending"] += 1
    if readonly or not todo:
        return summary
    key = key_provider() if key_provider else None
    if not key:
        summary["error"] = "no_management_key"
        return summary
    for name, provider, fields in todo:
        status = _patch(base, key, name, fields, transport)
        ok = 200 <= status < 300
        if ok:
            try:
                doc = json.loads((auth_dir / name).read_bytes())
                ok = all(type(doc.get(k)) is type(v) and doc.get(k) == v for k, v in fields.items())
            except (OSError, ValueError):
                ok = False
        summary["providers"][provider]["patched" if ok else "failed"] += 1
        if not ok and summary["error"] is None:
            summary["error"] = f"patch_failed:{status}"
    return summary


def describe(summary: Mapping[str, Any]) -> str:
    """One-line human summary."""
    parts = []
    for provider, bucket in sorted(summary.get("providers", {}).items()):
        part = f"{provider} pending {bucket['pending']} / patched {bucket['patched']}"
        if bucket["failed"]:
            part += f" / failed {bucket['failed']}"
        parts.append(part)
    text = "Credential policy: " + ("; ".join(parts) or "(none declared)")
    if summary.get("error"):
        text += f" ({summary['error']})"
    return text
