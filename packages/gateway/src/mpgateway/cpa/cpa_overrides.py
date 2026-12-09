"""CPA upstream overrides: entries CPA cannot reach natively, rendered from a secret-free declaration.

Example: a reserve model on the Codex backend is only billed when requested by its own name, which
CPA's OAuth registry does not know. The override renders a ``api-keys.codex`` group whose key is
the matching OAuth account's *current* access token, so the renderer reruns whenever CPA refreshes
tokens (a LaunchAgent watches the account directory).

Security boundary: the declaration is editable from the workspace UI. Everything that decides
where a token goes and under which identity (base URL, prefix, originator and account headers) is
fixed per channel in :data:`CHANNELS`; a declaration naming such a field is rejected. Accounts are
selected by the ``chatgpt_plan_type`` claim of their id token, never by file name. Status output
contains counts, plan types, expiry times and hashed account ids only.

CPA config-version 8 keeps upstream key groups under ``api-keys.<provider>``. Our groups are
claimed by the ``OWNER:`` name prefix (names survive CPA's own saves; comments do not), plus
same-shape groups a CPA save migrated from an older managed region.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .cpa_config import CpaConfigError, is_v8, splice_provider_groups

VERSION = 1
OWNER = "cpa-upstream-overrides"
EXPIRY_MARGIN_S = 300
LEGACY_REGION_BEGIN = "# >>> cpa-upstream-overrides"
LEGACY_REGION_END = "# <<< cpa-upstream-overrides <<<"

CHANNELS: dict[str, dict[str, Any]] = {
    "codex": {
        "v8_provider": "codex",
        "prefix": "codex",
        "base_url": "https://chatgpt.com/backend-api/codex",
        "fixed_headers": {"Originator": "codex-tui"},
        "account_header": "Chatgpt-Account-Id",
        "auth_type": "codex",
        "plan_claim": ("https://api.openai.com/auth", "chatgpt_plan_type"),
        "header_allowlist": ("X-Codex-Routing-Hint",),
    },
}

_NAME = re.compile(r"\A([a-z]+)/([a-z0-9][a-z0-9._-]{0,63})\Z")
_MODEL = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")
_PLAN = re.compile(r"\A[a-z][a-z0-9_-]{0,31}\Z")
_FIELDS = {"channel", "upstream_model", "accounts", "headers", "enabled", "note", "source", "at"}
_REQUIRED = {"channel", "upstream_model", "accounts", "enabled"}
NOTE_MAX, SOURCE_MAX, HEADER_MAX = 2000, 200, 200


class Invalid(ValueError):
    """Declaration or config problem; the message is a stable machine-readable code."""


# ── Declaration ─────────────────────────────────────────────────────────

def validate(doc: Any) -> dict[str, Any]:
    """The single declaration validator shared by the renderer and the workspace editor."""
    if not isinstance(doc, dict) or set(doc) - {"_comment", "overrides"}:
        raise Invalid("not_an_overrides_document")
    overrides = doc.get("overrides", {})
    if not isinstance(overrides, dict):
        raise Invalid("overrides_not_an_object")
    for name, entry in overrides.items():
        validate_entry(name, entry)
    return doc


def validate_entry(name: Any, entry: Any) -> None:
    """Validate one ``<channel-prefix>/<alias>`` entry; destination and identity fields are refused."""
    match = _NAME.match(name) if isinstance(name, str) else None
    if not match:
        raise Invalid("bad_name")
    if not isinstance(entry, dict):
        raise Invalid("entry_not_an_object")
    unknown = set(entry) - _FIELDS
    if unknown:
        raise Invalid("unknown_field:" + sorted(unknown)[0][:40])
    missing = _REQUIRED - set(entry)
    if missing:
        raise Invalid("missing_field:" + sorted(missing)[0])
    channel = CHANNELS.get(entry["channel"])
    if channel is None:
        raise Invalid("unknown_channel")
    if match.group(1) != channel["prefix"]:
        raise Invalid("name_prefix_must_be_" + channel["prefix"])
    if not isinstance(entry["upstream_model"], str) or not _MODEL.match(entry["upstream_model"]):
        raise Invalid("bad_upstream_model")
    accounts = entry["accounts"]
    if not isinstance(accounts, dict) or set(accounts) != {"plan_type"}:
        raise Invalid("accounts_must_select_by_plan_type")
    plans = accounts["plan_type"]
    if (not isinstance(plans, list) or not plans or len(set(plans)) != len(plans)
            or not all(isinstance(p, str) and _PLAN.match(p) for p in plans)):
        raise Invalid("bad_plan_type_list")
    headers = entry.get("headers", {})
    if not isinstance(headers, dict):
        raise Invalid("headers_not_an_object")
    for key, value in headers.items():
        if key not in channel["header_allowlist"]:
            raise Invalid("header_not_allowed")
        if (not isinstance(value, str) or not value or len(value) > HEADER_MAX
                or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)):
            raise Invalid("bad_header_value")
    if type(entry["enabled"]) is not bool:
        raise Invalid("enabled_must_be_bool")
    for field, limit in (("note", NOTE_MAX), ("source", SOURCE_MAX), ("at", 64)):
        if field in entry and (not isinstance(entry[field], str) or len(entry[field]) > limit):
            raise Invalid("bad_" + field)


def load_declaration(path: Path) -> tuple[dict[str, Any], str | None]:
    """Missing file means no overrides; a malformed file raises Invalid. Returns (doc, sha256)."""
    if not path.exists():
        return {"overrides": {}}, None
    raw = path.read_bytes()
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise Invalid("declaration_not_json") from exc
    return validate(doc), hashlib.sha256(raw).hexdigest()


# ── Accounts ────────────────────────────────────────────────────────────

def _jwt_claims(token: str) -> dict[str, Any]:
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(segment))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def short_id(account_id: Any) -> str:
    """Irreversible 8-hex account tag for status output."""
    return hashlib.sha256(str(account_id).encode()).hexdigest()[:8]


def read_accounts(auth_dir: Path) -> tuple[list[dict[str, Any]], int]:
    """CPA account directory (top level only) -> account records and the count of unreadable files.

    The live OAuth access token is read here because the rendered group must carry it; it never
    appears in values used for status.
    """
    out: list[dict[str, Any]] = []
    unreadable = 0
    by_type = {spec["auth_type"]: name for name, spec in CHANNELS.items()}
    for path in sorted(auth_dir.glob("*.json")) if auth_dir.is_dir() else []:
        try:
            doc = json.loads(path.read_bytes())
        except (OSError, ValueError):
            unreadable += 1
            continue
        channel = by_type.get(doc.get("type")) if isinstance(doc, dict) else None
        if channel is None:
            continue
        spec = CHANNELS[channel]
        scope, key = spec["plan_claim"]
        claims = _jwt_claims(doc.get("id_token") or "")
        auth = claims.get(scope) if isinstance(claims.get(scope), dict) else {}
        token = doc.get("access_token") if isinstance(doc.get("access_token"), str) else ""
        out.append({"channel": channel, "account_id": doc.get("account_id") or auth.get("chatgpt_account_id"),
                    "plan_type": auth.get(key) if isinstance(auth.get(key), str) else None,
                    "access_token": token, "exp": _jwt_claims(token).get("exp"),
                    "disabled": bool(doc.get("disabled"))})
    return out, unreadable


# ── Plan and render ─────────────────────────────────────────────────────

def _iso(ts: Any) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def plan(doc: Mapping[str, Any], accounts: Sequence[Mapping[str, Any]], now: float | None = None
         ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Declaration + accounts -> (groups per v8 provider, per-entry state). Pure.

    Each account backs at most one entry (CPA drops a duplicate key silently), and among several
    login files for one account only the freshest token is used.
    """
    now = time.time() if now is None else now
    groups: dict[str, list[dict[str, Any]]] = {}
    items: dict[str, dict[str, Any]] = {}
    taken: dict[tuple[str, Any], str] = {}
    freshest: dict[tuple[str, Any], float] = {}
    for acct in accounts:
        key = (acct["channel"], acct["account_id"])
        exp = acct["exp"] if isinstance(acct["exp"], (int, float)) else float("-inf")
        if acct["account_id"] and not acct["disabled"] and acct["access_token"]:
            if key not in freshest or exp > freshest[key]:
                freshest[key] = exp
    for name in sorted(doc.get("overrides", {})):
        entry = doc["overrides"][name]
        spec = CHANNELS[entry["channel"]]
        alias = _NAME.match(name).group(2)
        state: dict[str, Any] = {"enabled": entry["enabled"], "channel": entry["channel"],
                                 "upstream_model": entry["upstream_model"], "accounts": [], "rendered": 0}
        items[name] = state
        if not entry["enabled"]:
            state["state"] = "disabled"
            continue
        wanted = set(entry["accounts"]["plan_type"])
        for acct in accounts:
            if acct["channel"] != entry["channel"] or acct["plan_type"] not in wanted:
                continue
            ident = (acct["channel"], acct["account_id"])
            row: dict[str, Any] = {"id": short_id(acct["account_id"]), "plan_type": acct["plan_type"],
                                   "expires_at": _iso(acct["exp"])}
            if acct["disabled"]:
                row["skipped"] = "account_disabled"
            elif not acct["access_token"] or not acct["account_id"]:
                row["skipped"] = "no_token"
            elif not isinstance(acct["exp"], (int, float)) or acct["exp"] - now < EXPIRY_MARGIN_S:
                row["skipped"] = "token_expired"
            elif acct["exp"] < freshest.get(ident, acct["exp"]):
                row["skipped"] = "superseded_by_newer_login"
            elif ident in taken:
                row["skipped"] = "account_taken_by:" + taken[ident]
            else:
                taken[ident] = name
                headers = dict(spec["fixed_headers"])
                headers[spec["account_header"]] = str(acct["account_id"])
                headers.update(entry.get("headers", {}))
                groups.setdefault(spec["v8_provider"], []).append({
                    "name": f"{OWNER}:{name}#{short_id(acct['account_id'])}", "prefix": spec["prefix"],
                    "base-url": spec["base_url"], "headers": headers,
                    "models": [{"name": entry["upstream_model"], "alias": alias}],
                    "keys": [{"api-key": acct["access_token"]}]})
                state["rendered"] += 1
            state["accounts"].append(row)
        if state["rendered"]:
            state["state"] = "active"
        elif state["accounts"]:
            state["state"] = "no_usable_account"
        else:
            state["state"] = "no_matching_account"
    return groups, items


def _strip_legacy_region(text: str) -> str:
    begins = [m.start() for m in re.finditer(r"(?m)^" + re.escape(LEGACY_REGION_BEGIN), text)]
    ends = [m.start() for m in re.finditer(r"(?m)^" + re.escape(LEGACY_REGION_END), text)]
    if not begins and not ends:
        return text
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise Invalid("managed_region_corrupt")
    stop = text.find("\n", ends[0])
    stop = len(text) if stop == -1 else stop + 1
    tail = text[stop:]
    return (text[:begins[0]] + tail) if tail.strip() else text[:begins[0]].rstrip("\n") + "\n"


def apply_v8(text: str, groups: Mapping[str, Sequence[Mapping[str, Any]]], doc: Mapping[str, Any]) -> str:
    """Rewrite our groups in each channel's provider list; foreign groups stay byte-identical.

    A pre-v8 managed region left in the file is removed. Non-v8 configs are refused.
    """
    if not is_v8(text):
        raise Invalid("cpa_config_not_v8")
    text = _strip_legacy_region(text)
    for channel, spec in CHANNELS.items():
        declared = {entry["upstream_model"] for entry in doc.get("overrides", {}).values()
                    if entry["channel"] == channel}

        def ours(desc: Mapping[str, Any], spec: Mapping[str, Any] = spec, declared: set[str] = declared) -> bool:
            if str(desc.get("name", "")).startswith(OWNER + ":"):
                return True
            return (desc.get("base-url") == spec["base_url"] and desc.get("prefix") == spec["prefix"]
                    and bool(desc["models"]) and set(desc["models"]) <= declared)

        mine = sorted(groups.get(spec["v8_provider"], []), key=lambda group: group["name"])
        try:
            text = splice_provider_groups(text, spec["v8_provider"], ours, mine)
        except CpaConfigError as exc:
            raise Invalid(str(exc)) from None
    return text


def status_doc(items: Mapping[str, Mapping[str, Any]], *, declaration_sha: str | None,
               accounts: Sequence[Mapping[str, Any]], unreadable: int,
               cpa_lists: Mapping[str, bool | None], error: str | None) -> dict[str, Any]:
    """Status file content: no tokens, no e-mail addresses, no raw account ids."""
    plans: dict[str, dict[str, int]] = {}
    for acct in accounts:
        bucket = plans.setdefault(acct["channel"], {})
        bucket[acct["plan_type"] or "unknown"] = bucket.get(acct["plan_type"] or "unknown", 0) + 1
    return {"version": VERSION, "declaration_sha256": declaration_sha,
            "overrides": {name: {**state, "cpa_lists": cpa_lists.get(name)} for name, state in items.items()},
            "plan_types": plans, "unreadable_auth_files": unreadable, "error": error}
