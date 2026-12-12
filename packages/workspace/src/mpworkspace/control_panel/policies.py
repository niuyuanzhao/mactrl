"""Control-panel editors for gateway, search RAG and CPA policy files."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
import re
from typing import Any, Literal

from mpcore.fs import sha256_hex
from mpcore.resource import _deep_merge as deep_merge
from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok
from mpworkspace.control_panel.gateway import _breakers
from mpworkspace.control_panel.policy_io import (
    CorruptDocument,
    CurrentPolicyInvalid,
    ReadbackRestored,
    RoutesFile,
    StaleDocument,
    check_candidate,
    load_validated,
    read_locked,
    rewrite_json_inplace,
)
from mpworkspace.control_panel.settings import PolicySettings
from mpworkspace.control_panel.upstream import AdminClient
from mpworkspace.control_panel.validators import (
    PolicyInvalid,
    PolicyUnavailable,
    Validator,
    agy_safety_guarded_channel,
    agy_safety_policy_metadata,
    agy_safety_policy_validator,
    cpa_overrides_module,
    cpa_overrides_validator,
    gateway_candidate_key,
    gateway_policy_validator,
    searxng_rag_policy_validator,
    searxng_rag_rerank_model_fields,
)

_OVERRIDE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._/-]*$")
_MAX_BUDGET = 100_000_000
_COMPACTION_KEYS = frozenset({"proactive_enabled", "trigger_tokens", "despite"})
_CPA_PAYLOAD = frozenset({"name", "entry", "delete"})
_CPA_ENTRY = frozenset({"upstream_model", "plan_type", "headers", "enabled", "note", "source"})
_ROUTE_ENABLE_FIELDS = frozenset({"route", "model", "enabled"})
# After the in-place write the gateway hot-reloads routes.yaml; follow it this long before reporting.
_ROUTE_ENABLE_FOLLOW_S = 12.0
_ROUTE_ENABLE_POLL_S = 0.5


@dataclass(frozen=True)
class PolicyValidators:
    """Consumer-owned validators per policy file; tests substitute fakes, production uses the real loaders."""

    compaction: Validator
    context_overrides: Validator
    decision: Validator
    subagent: Validator
    searxng_rag: Validator
    cpa_overrides: Validator
    rag_model_fields: Callable[[], dict[str, str]] = searxng_rag_rerank_model_fields
    agy_safety: Validator = agy_safety_policy_validator
    agy_safety_metadata: Callable[[], tuple[dict[str, Any], list[str]]] = agy_safety_policy_metadata
    agy_safety_channel: Callable[[], str | None] = agy_safety_guarded_channel

    @classmethod
    def real(cls) -> PolicyValidators:
        """Return validators backed by the gateway, search sidecar and Claude integration loaders."""
        return cls(
            compaction=gateway_policy_validator("compaction_policy"),
            context_overrides=gateway_policy_validator("context_overrides"),
            decision=gateway_policy_validator("decision_policy"),
            subagent=gateway_policy_validator("subagent_policy"),
            searxng_rag=searxng_rag_policy_validator,
            cpa_overrides=cpa_overrides_validator,
        )


Outcome = Literal["reject", "fatal"]


@dataclass(frozen=True)
class _Card:
    """Legacy reply rules of one policy file: wording, and which failures are 400 versus 500 write_failed."""

    label: str
    module: str
    invalid_key: str | None
    current_invalid: Outcome
    corrupt: Outcome
    readback_key: str


_COMPACTION = _Card("compaction.json", "compaction.py", "policy.invalid_value", "reject", "fatal",
                    "policy.readback_restored")
_CONTEXT = _Card("model-context-overrides.json", "model_context.py", None, "fatal", "fatal",
                 "policy.readback_restored")
_DECISION = _Card("decision-policy.json", "decision_policy.py", "policy.invalid_params", "reject", "fatal",
                  "policy.readback_inode_restored")
_SUBAGENT = _Card("subagent-policy.json", "subagent_policy.py", "policy.invalid_params", "reject", "fatal",
                  "policy.readback_inode_restored")
_AGY_SAFETY = _Card("agy-safety-policy.json", "agy_safety_sentinel.py", "policy.invalid_params", "reject", "fatal",
                    "policy.readback_inode_restored")
_RAG = _Card("searxng-rag-policy.json", "policy_loader.py", "policy.invalid_params", "reject", "reject",
             "policy.readback_inode_restored")
_CPA = _Card("cpa overrides declaration", "cpa_overrides.py", None, "fatal", "fatal", "policy.readback_restored")


def _unavailable(detail: str, status: int = 500) -> PanelReply:
    return fail(status, "unavailable", detail)


def _failure_kind(exc: BaseException) -> str:
    """Name the failure the way the legacy loaders' exception class names read in reply text."""
    if isinstance(exc, PolicyUnavailable):
        return exc.kind
    if isinstance(exc, CorruptDocument):
        return "JSONDecodeError"
    if isinstance(exc, PolicyInvalid):
        return "Invalid"
    return type(exc).__name__


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class PolicyPanel:
    """In-place editors for bind-mounted policy files, each validated by its consumer's own loader."""

    def __init__(
        self,
        settings: PolicySettings,
        admin: AdminClient,
        routes_file: RoutesFile,
        *,
        validators: PolicyValidators,
        status_client: AdminClient | None = None,
        now_iso: Callable[[], str] = _now_iso,
    ) -> None:
        self._settings = settings
        self._admin = admin
        self._routes_file = routes_file
        self._validators = validators
        self._status_client = status_client
        self._now_iso = now_iso
        self._write_lock = asyncio.Lock()
        self._routes_inflight: asyncio.Task[dict[str, Any] | None] | None = None
        self._routes_inflight_loop: asyncio.AbstractEventLoop | None = None

    async def _fetch_routes_doc(self, timeout: float) -> dict[str, Any] | None:
        code, doc = await self._admin.json_request("/__routes", timeout=timeout)
        return doc if code == 200 else None

    async def _routes_doc(self, timeout: float, *, coalesce: bool = True) -> dict[str, Any] | None:
        """Fetch `/__routes`, coalescing concurrent read-only calls into one in-flight upstream request."""
        if not coalesce:
            return await self._fetch_routes_doc(timeout)
        loop = asyncio.get_running_loop()
        task = self._routes_inflight
        if task is None or task.done() or self._routes_inflight_loop is not loop:
            task = asyncio.create_task(self._fetch_routes_doc(timeout))
            self._routes_inflight = task
            self._routes_inflight_loop = loop

            def _clear(done: asyncio.Task[dict[str, Any] | None]) -> None:
                if self._routes_inflight is done:
                    self._routes_inflight = None
                    self._routes_inflight_loop = None
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_clear)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            return None

    def _invalidate_routes_inflight(self) -> None:
        self._routes_inflight = None
        self._routes_inflight_loop = None

    async def _read(self, path: Path | None, validate: Validator, card: _Card,
                    failure: Callable[[BaseException], str]) -> tuple[bytes, Any, Any] | PanelReply:
        """Return `(raw, parsed document, validated value)` or the legacy 500 `unavailable` reply."""
        if path is None:
            return _unavailable(f"{card.label} is not configured", 503)
        try:
            return await asyncio.to_thread(load_validated, path, validate)
        except (OSError, CorruptDocument, PolicyInvalid, PolicyUnavailable) as exc:
            return _unavailable(failure(exc))

    async def _rewrite(
        self, path: Path | None, transform: Callable[[Any], Any], validate: Validator, card: _Card,
    ) -> tuple[str, Any, Any] | PanelReply:
        """Return `(sha256, new document, validated value)` or the legacy failure reply for this card."""
        if path is None:
            return _unavailable(f"{card.label} is not configured", 503)
        async with self._write_lock:
            try:
                result = await asyncio.to_thread(rewrite_json_inplace, path, transform, validate,
                                                 readback_key=card.readback_key)
                self._invalidate_routes_inflight()
                return result
            except PolicyUnavailable as exc:
                return _unavailable(MSG.message("policy.module_unreadable", module=card.module, kind=exc.kind))
            except StaleDocument as exc:
                return fail(409, "stale", str(exc))
            except CorruptDocument as exc:
                if card.corrupt == "reject" and card.invalid_key is not None:
                    return bad_request(MSG.message(card.invalid_key, exc=exc))
                return fail(500, "write_failed", str(exc)[:200])
            except CurrentPolicyInvalid as exc:
                if card.current_invalid == "reject" and card.invalid_key is not None:
                    return bad_request(MSG.message(card.invalid_key, exc=exc))
                return fail(500, "write_failed", str(exc)[:200])
            except PolicyInvalid as exc:
                if card.invalid_key is not None:
                    return bad_request(MSG.message(card.invalid_key, exc=exc))
                return fail(500, "write_failed", str(exc)[:200])
            except (ReadbackRestored, OSError, ValueError) as exc:
                return fail(500, "write_failed", str(exc)[:200])

    # ── compaction ────────────────────────────────────────────────────────

    async def compaction_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the validated compaction config, its on-disk sha256 and the gateway's live compaction state."""
        path = self._settings.compaction_file
        if path is None:
            return _unavailable(f"{_COMPACTION.label} is not configured", 503)
        got, doc = await asyncio.gather(
            self._read(path, self._validators.compaction, _COMPACTION,
                       lambda exc: MSG.message("compaction.unreadable", kind=_failure_kind(exc))),
            self._routes_doc(5),
        )
        if isinstance(got, PanelReply):
            return got
        raw, _doc, cfg = got
        live = (doc or {}).get("compaction")
        live = live if isinstance(live, dict) else {}
        return ok({"ok": True, "config": cfg, "sha256": _sha(raw), "available": live.get("available") is True,
                   "file": live.get("file"), "ledger": live.get("ledger"),
                   "request_classes": live.get("request_classes")})

    async def compaction_post(self, payload: dict[str, Any]) -> PanelReply:
        """Set proactive enabled / trigger tokens / despite-other-failures, preserving routes and comments."""
        if not payload or set(payload) - _COMPACTION_KEYS:
            return bad_request(MSG.message("compaction.keys_only"))

        def transform(doc: Any) -> Any:
            if not isinstance(doc, dict):
                raise PolicyInvalid("compaction.json must be an object")
            pro = dict(doc.get("proactive") or {})
            if "proactive_enabled" in payload:
                pro["enabled"] = payload["proactive_enabled"]
            if "trigger_tokens" in payload:
                pro["trigger_tokens"] = payload["trigger_tokens"]
            if pro:
                doc["proactive"] = pro
            if "despite" in payload:
                doc["too_long_despite_other_failures"] = payload["despite"]
            return doc

        got = await self._rewrite(self._settings.compaction_file, transform, self._validators.compaction, _COMPACTION)
        if isinstance(got, PanelReply):
            return got
        return ok({"ok": True, "sha256": got[0], "config": got[2]})

    # ── context-window overrides ──────────────────────────────────────────

    async def _route_context_override(self, route: str, upstream: str, value: Any) -> PanelReply:
        """Write or clear one candidate's per-route ``input_budget`` inside ``routes.yaml``."""
        if self._routes_file.path is None:
            return _unavailable("routes file is not configured", 503)

        def _format_efforts(raw: Any) -> str:
            if isinstance(raw, dict):
                return "{" + ", ".join(f"{k}: {v}" for k, v in raw.items()) + "}"
            return str(raw or "")

        def _bare_species(up: str) -> str:
            return up.split("(", 1)[0].strip()

        async with self._write_lock:
            routes_map = await asyncio.to_thread(self._routes_file.routes_block)
            raw_list = routes_map.get(route) if isinstance(routes_map, dict) else None
            if not isinstance(raw_list, list) or not raw_list:
                return bad_request(MSG.message("routes.unknown_route", route=route))
            updated: list[dict[str, Any]] = []
            matched = False
            for cand in raw_list:
                if not isinstance(cand, dict) or not cand.get("upstream"):
                    continue
                entry: dict[str, Any] = {
                    "upstream": str(cand["upstream"]),
                    "provider": str(cand.get("provider") or ""),
                    "image": bool(cand.get("image")),
                    "efforts": _format_efforts(cand.get("efforts")),
                }
                existing_b = cand.get("input_budget")
                if isinstance(existing_b, int) and not isinstance(existing_b, bool) and existing_b > 0:
                    entry["input_budget"] = existing_b
                if not matched and (_bare_species(entry["upstream"]) == upstream or entry["upstream"] == upstream):
                    matched = True
                    if value == "clear":
                        entry.pop("input_budget", None)
                    else:
                        entry["input_budget"] = value
                updated.append(entry)
            if not matched:
                return bad_request(MSG.message("context.not_candidate", upstream=upstream))
            try:
                good, detail = await asyncio.to_thread(self._routes_file.set_candidates, route, updated)
            except (OSError, PolicyUnavailable, ValueError) as exc:
                return fail(500, "write_failed", str(exc)[:200])
            if not good:
                return fail(400 if detail.startswith("route ") else 500, "write_failed", detail)
            sha = _sha(await asyncio.to_thread(read_locked, self._routes_file.path))
        self._invalidate_routes_inflight()
        return ok({"ok": True, "route": route, "upstream": upstream,
                   "value": None if value == "clear" else value, "sha256": sha})

    async def context_override(self, payload: dict[str, Any]) -> PanelReply:
        """Write or clear one candidate's input budget (global ``model-context-overrides.json`` or per-route ``routes.yaml``)."""
        route = payload.get("route")
        upstream, value = payload.get("upstream"), payload.get("value")
        note, source = payload.get("note"), payload.get("source")
        if not isinstance(upstream, str) or not _OVERRIDE_KEY.match(upstream):
            return bad_request(MSG.message("context.bad_upstream"))
        if value != "clear" and (type(value) is not int or not 0 < value <= _MAX_BUDGET):
            return bad_request(MSG.message("context.bad_value", limit=_MAX_BUDGET))
        if route is not None:
            if not isinstance(route, str) or not route.strip():
                return bad_request("route must be a non-empty string")
            return await self._route_context_override(route.strip(), upstream, value)
        for name, text, limit in (("note", note, 2000), ("source", source, 200)):
            if text is not None and (not isinstance(text, str) or len(text) > limit):
                return bad_request(MSG.message("context.bad_text", name=name, limit=limit))
        doc = await self._routes_doc(15, coalesce=False)
        if doc is None:
            return _unavailable(MSG.message("context.gateway_unreachable"), 503)
        candidates = (doc.get("context") or {}).get("candidates") or {}
        known = {str((c or {}).get("upstream") or "") for c in candidates.values() if isinstance(c, dict)}
        if upstream not in known:
            return bad_request(MSG.message("context.not_candidate", upstream=upstream))
        clean_note = (note or "").strip() or None
        clean_source = (source or "").strip() or None

        def transform(current: Any) -> Any:
            if not isinstance(current, dict):
                raise PolicyInvalid("model-context-overrides.json must be an object")
            table = current.setdefault("overrides", {})
            if not isinstance(table, dict):
                raise PolicyInvalid("overrides must be an object")
            if value == "clear":
                table.pop(upstream, None)
            else:
                entry: dict[str, Any] = {"input_budget": value, "at": self._now_iso()}
                if clean_source:
                    entry["source"] = clean_source
                if clean_note:
                    entry["note"] = clean_note
                table[upstream] = entry
            return current

        got = await self._rewrite(self._settings.context_overrides_file, transform,
                                  self._validators.context_overrides, _CONTEXT)
        if isinstance(got, PanelReply):
            return got
        sha, new_doc, validated = got
        table = validated.get("overrides") if isinstance(validated, dict) else None
        if not isinstance(table, dict):
            table = new_doc["overrides"]
        return ok({"ok": True, "upstream": upstream, "sha256": sha, "entry": table.get(upstream)})

    # ── Decision, subagent, sentinel and search RAG ──────────────────────

    async def _policy_get(
        self,
        path: Path | None,
        validator: Callable[[dict[str, Any]], dict[str, Any]],
        spec: _PolicySpec,
        live_key: str,
        *,
        include_routes: bool = False,
    ) -> PanelReply:
        if path is None:
            return _unavailable(f"{spec.label} is not configured", 503)
        got, doc = await asyncio.gather(
            self._read(path, validator, spec, lambda exc: MSG.message("policy.read_failed", file=spec.label, exc=exc)),
            self._routes_doc(5),
        )
        if isinstance(got, PanelReply):
            return got
        doc = doc or {}
        body: dict[str, Any] = {"ok": True, "policy": got[2], "sha256": _sha(got[0]), "live_status": doc.get(live_key)}
        if include_routes:
            routes = doc.get("routes")
            body["available_routes"] = sorted(routes) if isinstance(routes, dict) else []
        return ok(body)

    async def decision_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the normalized decision policy with the gateway's live decision status."""
        return await self._policy_get(
            self._settings.decision_policy_file, self._validators.decision, _DECISION, "decision_policy"
        )

    async def decision_post(self, payload: dict[str, Any]) -> PanelReply:
        """Deep-merge a partial decision policy, rewrite it in place and return the normalized policy."""
        return await self._merge_post(payload, self._settings.decision_policy_file, self._validators.decision,
                                      _DECISION, replace_when=None)

    async def subagent_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the normalized subagent policy, the gateway's live status and the live route names."""
        return await self._policy_get(
            self._settings.subagent_policy_file, self._validators.subagent, _SUBAGENT, "subagent_policy",
            include_routes=True,
        )

    async def subagent_post(self, payload: dict[str, Any]) -> PanelReply:
        """Replace the policy when the full mapping is posted, otherwise deep-merge; `_comment` is kept."""
        return await self._merge_post(payload, self._settings.subagent_policy_file, self._validators.subagent,
                                      _SUBAGENT, replace_when=("route_by_main", "mode", "tier_order"))

    async def agy_safety_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the sentinel policy, consumer defaults, live status and shared channel breakers."""
        path = self._settings.agy_safety_policy_file
        if path is None:
            return _unavailable(MSG.message("agy_safety.not_configured"), 503)

        async def _load_channel() -> str | None:
            try:
                return await asyncio.to_thread(self._validators.agy_safety_channel)
            except PolicyUnavailable:
                return None

        async def _load_metadata() -> tuple[dict[str, Any], list[str]] | PanelReply:
            try:
                return await asyncio.to_thread(self._validators.agy_safety_metadata)
            except PolicyUnavailable as exc:
                return _unavailable(MSG.message("policy.read_failed", file=_AGY_SAFETY.label, exc=exc))

        got, meta, doc, channel = await asyncio.gather(
            self._read(path, self._validators.agy_safety, _AGY_SAFETY,
                       lambda exc: MSG.message("policy.read_failed", file=_AGY_SAFETY.label, exc=exc)),
            _load_metadata(),
            self._routes_doc(5),
            _load_channel(),
        )
        if isinstance(got, PanelReply):
            return got
        if isinstance(meta, PanelReply):
            return meta
        defaults, allowed = meta
        doc = doc or {}
        live = doc.get("agy_safety_sentinel")
        # The guarded channel comes from the sentinel module; the live view is only a fallback.
        if not channel and isinstance(live, dict) and isinstance(live.get("channel"), str):
            channel = live["channel"] or None
        return ok({"ok": True, "sha256": _sha(got[0]), "policy": got[2], "defaults": defaults,
                   "allowed_verdicts": allowed, "live": live, "channel": channel,
                   "channel_breakers": _breakers(doc.get("channel_breakers"))})

    async def agy_safety_post(self, payload: dict[str, Any]) -> PanelReply:
        """Deep-merge, verify and save the sentinel policy, then check what the gateway has loaded."""
        path = self._settings.agy_safety_policy_file
        if not payload:
            return bad_request("invalid json object")
        if path is None:
            return _unavailable(MSG.message("agy_safety.not_configured"), 503)
        reply = await self._merge_post(payload, path, self._validators.agy_safety, _AGY_SAFETY, replace_when=None)
        if reply.status != 200:
            return reply
        self._invalidate_routes_inflight()
        live = (await self._routes_doc(3, coalesce=False) or {}).get("agy_safety_sentinel")
        if isinstance(live, dict):
            reply.body["live"] = live
            file = live.get("file")
            if isinstance(file, dict) and file.get("sha256"):
                reply.body["live_matched"] = (file["sha256"] == reply.body["sha256"]
                                              and not file.get("error") and not file.get("serving_last_good"))
        return reply

    async def rag_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return searxng-rag-policy.json with the sidecar's live search status."""
        got = await self._read(self._settings.searxng_rag_policy_file, self._validators.searxng_rag, _RAG,
                               lambda exc: MSG.message("policy.read_failed", file=_RAG.label, exc=exc))
        if isinstance(got, PanelReply):
            return got
        live = None
        if self._status_client is not None:
            raw = await self._status_client.request("", timeout=5, connect_timeout=2)
            if raw.status == 200:
                try:
                    live = json.loads(raw.body)
                except ValueError:
                    live = None
        try:
            model_fields = await asyncio.to_thread(self._validators.rag_model_fields)
        except PolicyUnavailable as exc:
            return _unavailable(MSG.message("policy.read_failed", file=_RAG.label, exc=exc))
        return ok({"ok": True, "policy": got[1], "sha256": _sha(got[0]), "live_status": live,
                   "rerank_model_fields": model_fields})

    async def rag_post(self, payload: dict[str, Any]) -> PanelReply:
        """Deep-merge a partial search RAG policy and rewrite it in place."""
        return await self._merge_post(payload, self._settings.searxng_rag_policy_file, self._validators.searxng_rag,
                                      _RAG, replace_when=None, reply_document=True)

    async def _merge_post(
        self, payload: dict[str, Any], path: Path | None, validate: Validator, card: _Card,
        *, replace_when: tuple[str, ...] | None, reply_document: bool = False,
    ) -> PanelReply:
        if not payload:
            return bad_request("invalid json object")

        def transform(current: Any) -> Any:
            if not isinstance(current, dict):
                raise PolicyInvalid(f"{card.label} must be an object")
            if replace_when is not None and all(key in payload for key in replace_when):
                merged = dict(payload)
                if "_comment" not in merged and "_comment" in current:
                    merged = {"_comment": current["_comment"], **merged}
                return merged
            return deep_merge(current, payload)

        got = await self._rewrite(path, transform, validate, card)
        if isinstance(got, PanelReply):
            return got
        return ok({"ok": True, "sha256": got[0], "policy": got[1] if reply_document else got[2]})

    # ── CPA upstream overrides ────────────────────────────────────────────

    async def cpa_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the declaration, its sha256, the renderer status and the channel table."""
        try:
            module = cpa_overrides_module()
        except PolicyUnavailable as exc:
            return _unavailable(MSG.message("policy.module_unreadable", module=_CPA.module, kind=exc.kind))
        out: dict[str, Any] = {
            "declaration": None, "declaration_sha256": None, "declaration_error": None,
            "status": None, "status_error": None,
            "channels": {name: {"prefix": ch["prefix"], "headers": list(ch["header_allowlist"])}
                         for name, ch in module.CHANNELS.items()},
        }
        path = self._settings.cpa_overrides_file
        if path is None:
            return _unavailable("cpa overrides declaration is not configured", 503)
        try:
            raw, doc, _ = await asyncio.to_thread(load_validated, path, self._validators.cpa_overrides)
            out["declaration_sha256"] = _sha(raw)
            out["declaration"] = doc
        except FileNotFoundError:
            out["declaration"] = {"overrides": {}}
        except PolicyUnavailable as exc:
            return _unavailable(MSG.message("policy.module_unreadable", module=_CPA.module, kind=exc.kind))
        except (OSError, CorruptDocument, PolicyInvalid) as exc:
            out["declaration_error"] = str(exc)[:200]
        status_path = self._settings.cpa_overrides_status_file
        if status_path is not None:
            try:
                out["status"] = json.loads(await asyncio.to_thread(read_locked, status_path))
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                out["status_error"] = type(exc).__name__
        return ok(out)

    async def cpa_post(self, payload: dict[str, Any]) -> PanelReply:
        """Add, change, toggle or delete one override; base URLs, keys and account headers are not accepted."""
        try:
            module = cpa_overrides_module()
        except PolicyUnavailable as exc:
            return _unavailable(MSG.message("policy.module_unreadable", module=_CPA.module, kind=exc.kind))
        name = payload.get("name")
        if set(payload) - _CPA_PAYLOAD or not isinstance(name, str):
            return bad_request(MSG.message("cpa.payload_shape"))
        entry: dict[str, Any] | None
        if payload.get("delete") is True and "entry" not in payload:
            entry = None
        elif "delete" not in payload and isinstance(payload.get("entry"), dict):
            raw = payload["entry"]
            if set(raw) - _CPA_ENTRY:
                return bad_request(MSG.message("cpa.entry_keys", keys=" / ".join(sorted(_CPA_ENTRY))))
            channel = next((ch for ch, spec in module.CHANNELS.items() if name.startswith(spec["prefix"] + "/")), None)
            if channel is None:
                return bad_request(MSG.message("cpa.channel_prefix", prefixes=", ".join(
                    spec["prefix"] + "/" for spec in module.CHANNELS.values())))
            entry = {"channel": channel, "upstream_model": raw.get("upstream_model"),
                     "accounts": {"plan_type": raw.get("plan_type")},
                     "headers": raw.get("headers") if raw.get("headers") is not None else {},
                     "enabled": raw.get("enabled"), "at": self._now_iso()}
            for field_name in ("note", "source"):
                text = raw.get(field_name)
                if isinstance(text, str) and text.strip():
                    entry[field_name] = text.strip()
                elif text is not None and not isinstance(text, str):
                    return bad_request(MSG.message("cpa.field_not_string", field=field_name))
            try:
                module.validate_entry(name, entry)
            except module.Invalid as exc:
                return bad_request(MSG.message("cpa.entry_invalid", exc=exc))
        else:
            return bad_request(MSG.message("cpa.payload_shape"))

        def transform(doc: Any) -> Any:
            if not isinstance(doc, dict):
                raise PolicyInvalid("declaration must be an object")
            table = doc.setdefault("overrides", {})
            if entry is None:
                del table[name]
            else:
                table[name] = entry
            return doc

        try:
            got = await self._rewrite(self._settings.cpa_overrides_file, transform, self._validators.cpa_overrides,
                                      _CPA)
        except KeyError:
            return fail(404, "unavailable", MSG.message("cpa.not_declared", name=name))
        if isinstance(got, PanelReply):
            return got
        return ok({"ok": True, "name": name, "sha256": got[0], "entry": entry})

    # ── route editor ──────────────────────────────────────────────────────

    async def routes_save(self, payload: dict[str, Any]) -> PanelReply:
        """Replace one route's candidates in routes.yaml in place after legacy and gateway validation."""
        route, cands = payload.get("route"), payload.get("models")
        if not isinstance(route, str) or not route:
            return bad_request("route required")
        if not isinstance(cands, list):
            return bad_request("models must be a list")
        if not cands:
            return bad_request("a route needs at least one candidate")
        clean = []
        for index, cand in enumerate(cands):
            item, error = check_candidate(index, cand)
            if error is not None:
                return bad_request(error)
            clean.append(item)
        if self._routes_file.path is None:
            return _unavailable("routes file is not configured", 503)
        async with self._write_lock:
            try:
                good, detail = await asyncio.to_thread(self._routes_file.set_candidates, route, clean)
            except (OSError, PolicyUnavailable, ValueError) as exc:
                return fail(500, "write_failed", str(exc)[:200])
        if not good:
            # Only a request naming a route that does not exist is the client's error (legacy rule).
            return fail(400 if detail.startswith("route ") else 500, "write_failed", detail)
        return ok({"ok": True, "route": route, "count": len(clean)})

    async def routes_enabled(self, payload: dict[str, Any]) -> PanelReply:
        """Skip one candidate of one route until it is turned back on (`enabled: false` in routes.yaml).

        The write is the route editor's comment-preserving in-place rewrite; the reply says whether the
        gateway has already loaded it (`live`), so the page never claims an effect it has not observed.
        """
        route, model, enabled = payload.get("route"), payload.get("model"), payload.get("enabled")
        if set(payload) - _ROUTE_ENABLE_FIELDS:
            return bad_request("unexpected fields")
        if not isinstance(route, str) or not route:
            return bad_request("route required")
        if not isinstance(model, str) or not model:
            return bad_request("model required")
        if not isinstance(enabled, bool):
            return bad_request("enabled must be true or false")
        if self._routes_file.path is None:
            return _unavailable("routes file is not configured", 503)

        def matches(upstream: str) -> bool:
            return gateway_candidate_key(upstream) == model

        async with self._write_lock:
            try:
                good, detail, matched = await asyncio.to_thread(self._routes_file.set_enabled, route, matches, enabled)
            except (OSError, PolicyUnavailable, ValueError) as exc:
                return fail(500, "write_failed", str(exc)[:200])
        if not good:
            client_error = detail.startswith("route ") or detail == "candidate is not in this route"
            return fail(400 if client_error else 500, "write_failed", detail)
        live = await self._follow_enabled(route, model, enabled)
        return ok({"ok": True, "route": route, "model": model, "enabled": enabled, "matched": matched, "live": live})

    async def _follow_enabled(self, route: str, model: str, enabled: bool) -> bool:
        """Poll `/__routes` until the gateway reports the candidate's new state (bounded, no standing poll)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _ROUTE_ENABLE_FOLLOW_S
        while True:
            doc = await self._routes_doc(3.0, coalesce=False)
            rows = ((doc or {}).get("routes") or {}).get(route)
            if isinstance(rows, list):
                states = [row.get("enabled") for row in rows if isinstance(row, dict) and row.get("model") == model]
                if states and all(state is enabled for state in states):
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_ROUTE_ENABLE_POLL_S)


def _sha(raw: bytes) -> str:
    return sha256_hex(raw)
