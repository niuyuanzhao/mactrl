"""Opt-in Tornado workspace bundle exposing live Explainer runtime, /ws/explain, and /api/explain/*."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict
import hashlib
import hmac
import inspect
import ipaddress
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import time
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError
from tornado import web, websocket

from mpcore.credentials import CredentialBroker
from mpcore.evidence import EvidenceStore
from mpcore.fs import DigestMismatchError, resolve_within_root, sha256_hex, write_file_locked
from mpcore.http_guard import check_ws_origin
from mpcore.scoped_fs import open_scoped_root, read_scoped_asset
from mpexplainer.concept_intent import MAX_PROMPT_CHARS, ConceptIntentClassifier
from mpexplainer.composition import (
    ROUTE_ALIASES,
    ReleaseLeaseFactory,
    build_runtime,
    compute_system_prompt_for,
    default_release_lease_factory,
    ensure_hook_key,
    load_ui_config,
    make_inbox_sender,
    normalize_ui_config,
    runtime_updates_from_ui,
    ui_config_from_runtime,
    save_ui_config,
)
from mpexplainer.engine import ExplainerEngine
from mpexplainer.handoff import ConceptHandoffCoordinator, HandoffTicket
from mpexplainer.lean import LeanChecker
from mpexplainer.lean_snippet import LeanSnippetVerifier
from mpexplainer.proposals import ProposalQueue
from mpexplainer.runtime import (
    ClaudeExplainRuntime,
    ExplainRuntimeConfig,
    IcloudContextFormatter,
    IcloudMaterializer,
    _is_sensitive_path,
)
from mpexplainer.settings import (
    NATIVE_EFFORT_LEVELS,
    ExplainerSettings,
    ExternalMcpServer,
    alias_route,
    load_explainer_settings,
    native_model_catalog,
    read_managed_settings_env,
    resolve_secret_env,
)
from mpexplainer.stream import blocks_plain_text, note_event, project_stream, remediation_proposal
from mpexplainer.tools_mcp import ExplainToolsConfig
from mpexplainer.turns import EID_RE, AskRequest, ExplainTurnsMixin
from mptranscripts.attribution import locate_tool_use_prompt
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig

TurnRunner = Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any]]]
RemediateSender = Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]

_ATTEST_REPLAY_PARTITION = "explainer.handoff.attest.replay"
_ATTEST_MAX_SKEW_S = 60.0
_ATTEST_TICKET_TTL_S = 60.0
_ATTEST_TICKET_MAX = 256
_LOOPBACK_BODY_LIMIT = 64 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOOPBACK_FORBIDDEN_HEADERS = (
    "Tailscale-User-Login",
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Real-IP",
    "Forwarded",
    "Origin",
    "Referer",
    "Sec-Fetch-Site",
    "Sec-Fetch-Mode",
    "Sec-Fetch-Dest",
    "Sec-Fetch-User",
)
_INLINE_SAFE_MEDIA_TYPES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
    "image/svg+xml",
    "application/pdf",
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/json",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "video/mp4",
    "video/webm",
})


class _StartJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    turn_id: str


class _CancelJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt_id: str
    generation: StrictInt


class _SwitchAttemptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    turn_id: str
    attempt_id: str
    expected_rev: StrictInt


class _HandoffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    session_id: str
    turn_id: str
    concept: str
    dedup_key: str | None = None


class _LeanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    rel_path: str
    declaration: str
    timeout: float = Field(default=30.0, gt=0, le=120, allow_inf_nan=False)


class _ConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_alias: str | None = None
    main_route: str | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    main_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    search_enabled: StrictBool | None = None
    multi_agent_enabled: StrictBool | None = None
    compaction_enabled: StrictBool | None = None
    lean_auto: Literal["auto", "always", "off"] | None = None
    knowledge_mcp: StrictBool | None = None
    peer_inquiry_enabled: StrictBool | None = None
    auto_handoff: StrictBool | None = None
    concept_auto_handoff: StrictBool | None = None
    idle_timeout_s: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    vault_dir: str | None = None
    embed_backend: str | None = None


class _EventContextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    turn_id: str | None = None
    event_id: str | None = None
    excluded: StrictBool


class _EventDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    turn_id: str | None = None
    event_id: str | None = None


class _PreviewResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["workspace_file"] = "workspace_file"
    rel_path: str


class _StopTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    task_id: str


class _NotePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    event_id: str = ""
    rel_path: str | None = None
    title: str | None = None
    content: str | None = None


class _NoteApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    event_id: str = ""
    rel_path: str
    content: str
    expected_digest: str | None = None
    if_absent: StrictBool | None = None
    mastery_concept: str = ""
    mastery_level: str = ""
    domain: str = ""


class _NoteDismissOrVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    event_id: str
    version: StrictInt | None = None
    dismissed: StrictBool | None = None


class _RemediateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    action: str
    event_id: str = ""
    command: str | None = None
    target_sid: str | None = None
    version: StrictInt | None = None


class _RemediateFoldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eid: str = "main"
    action: str
    event_id: str
    command: str | None = None


def _is_loopback_ip(remote_ip: str | None) -> bool:
    if not remote_ip:
        return False
    try:
        return ipaddress.ip_address(remote_ip).is_loopback
    except ValueError:
        return False


def _parse_loopback_host(raw_host: str | None) -> bool:
    if raw_host is None:
        return False
    host = raw_host.strip()
    if not host or host != raw_host or any(ch in host for ch in "/@ \t,") or any(ord(ch) < 0x21 for ch in host):
        return False
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return False
        name = host[1:end]
        rest = host[end + 1:]
    else:
        if host.count(":") > 1:
            return False
        name, sep, port = host.partition(":")
        rest = f":{port}" if sep else ""
    if rest:
        if not rest.startswith(":") or not rest[1:].isdigit() or not 0 < int(rest[1:]) < 65536:
            return False
    return name.lower() in _LOOPBACK_HOSTS


def _is_direct_loopback_request(handler: web.RequestHandler) -> bool:
    req = handler.request
    if handler.settings.get("serve_entrance"):
        return False
    if not _is_loopback_ip(req.remote_ip):
        return False
    if any(h in req.headers for h in _LOOPBACK_FORBIDDEN_HEADERS):
        return False
    host_values = req.headers.get_list("Host")
    if len(host_values) != 1:
        return False
    return _parse_loopback_host(host_values[0])


def _apply_asset_headers(handler: web.RequestHandler, rel_path: str) -> None:
    media_type = mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
    handler.set_header("Content-Type", media_type)
    handler.set_header("Content-Security-Policy", "sandbox; default-src 'none'")
    handler.set_header("X-Content-Type-Options", "nosniff")
    if media_type not in _INLINE_SAFE_MEDIA_TYPES:
        handler.set_header("Content-Disposition", "attachment")


def _validate_note_draft_rel_path(raw: str) -> str:
    text = raw.strip()
    if not text or "\x00" in text or text != raw:
        raise ValueError("Note path must be a non-empty relative path without NUL.")
    norm = text.replace("\\", "/")
    if norm.startswith("/") or os.path.isabs(text) or norm.startswith("~"):
        raise ValueError("Note path must be relative.")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError("Note path must not traverse parents.")
    joined = "/".join(parts)
    if joined.casefold() == "profile.md":
        raise ValueError("profile.md is not a note draft target.")
    return joined


_CONCEPT_HOOK_TOOL = "mcp__ConceptExplain__handoff_concept_question"
_CONCEPT_HOOK_FIELDS = frozenset({
    "session_id", "tool_use_id", "prompt_id", "transcript_path", "hook_event_name", "tool_name",
})
_CONCEPT_STATUSES = frozenset({
    "accepted", "attested", "disabled", "duplicate", "rejected", "unverified", "classifier_error",
})
_CONCEPT_ATTEST_POLLS = 12
_CONCEPT_ATTEST_POLL_S = 0.25


def _concept_result(status: str, code: str) -> dict[str, Any]:
    """Code-only concept handoff result (legacy shape); never carries prompt text."""
    if status not in _CONCEPT_STATUSES:
        status, code = "unverified", "invalid_result_code"
    return {"ok": status == "accepted", "status": status, "code": code, "retry": False}


def _normalize_turn_id(raw_id: str) -> str:
    """Strip legacy stream event suffixes (``:user`` / ``:assistant``) to recover the turn ID."""
    text = raw_id.strip()
    for suffix in (":user", ":assistant"):
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def _compute_attest_signature(secret: str, timestamp: str, raw_body: bytes) -> str:
    """Hook envelope signature: hex HMAC-SHA256(key, decimal unix seconds + newline + raw body)."""
    msg = timestamp.encode("ascii") + b"\n" + raw_body
    return hmac.new(secret.encode("ascii"), msg, hashlib.sha256).hexdigest()


class ExplainerBundle(ExplainTurnsMixin):
    """OptionalBundle mounting explanation job lifecycle, live Claude runtime, /ws/explain, and Lean."""

    name = "explainer"

    def __init__(
        self,
        engine: ExplainerEngine,
        *,
        handoff: ConceptHandoffCoordinator | None = None,
        transcript_port: Any | None = None,
        lean_checker: LeanChecker | None = None,
        lean_root: Path | None = None,
        owns_engine: bool = True,
        runtime_config: ExplainRuntimeConfig | None = None,
        runtime: ClaudeExplainRuntime | None = None,
        compute_runtime: ClaudeExplainRuntime | None = None,
        compute_runtime_factory: Callable[[], ClaudeExplainRuntime] | None = None,
        turn_runner: TurnRunner | None = None,
        knowledge_vault: Any | None = None,
        asset_root: Path | None = None,
        state_file: Path | None = None,
        attest_secret: str | None = None,
        remediate_sender: RemediateSender | None = None,
        evidence_store: EvidenceStore | None = None,
        settings: ExplainerSettings | None = None,
        snippet_verifier: LeanSnippetVerifier | None = None,
        owns_snippet: bool = True,
        knowledge_services: Any | None = None,
        ui_config_file: Path | None = None,
        proposals: ProposalQueue | None = None,
        owns_knowledge: bool = False,
        concept_classifier: ConceptIntentClassifier | None = None,
    ) -> None:
        self._engine = engine
        self._settings = settings if settings is not None else ExplainerSettings()
        self._snippet = snippet_verifier
        self._owns_snippet = owns_snippet
        self._knowledge_services = knowledge_services
        self._owns_knowledge = owns_knowledge
        self._ui_config_file = ui_config_file
        self._proposals = proposals
        self._concept_classifier = concept_classifier
        self._attest_prior: dict[str, str] = {}
        self._attest_bindings: dict[str, dict[str, str]] = {}
        self._knowledge_mcp_listeners: list[Callable[[bool], Any]] = []
        self._job_meta: dict[str, dict[str, Any]] = {}
        self._running: dict[str, tuple[asyncio.Task[Any], str, int]] = {}
        self._cancel_requested: set[str] = set()
        base_cfg = runtime.config if runtime is not None else runtime_config
        if ui_config_file is not None:
            self._ui_config: dict[str, Any] = load_ui_config(ui_config_file, self._settings)
        elif base_cfg is not None:
            self._ui_config = ui_config_from_runtime(base_cfg)
        else:
            self._ui_config = normalize_ui_config({}, self._settings)
        self._evidence = evidence_store if evidence_store is not None else EvidenceStore()
        self._handoff = handoff if handoff is not None else ConceptHandoffCoordinator(self._evidence)
        self._transcript_port = transcript_port
        self._lean = lean_checker if lean_checker is not None else LeanChecker()
        self._lean_root = lean_root
        self._owns_engine = owns_engine
        self._runtime_config = runtime_config.model_copy(deep=True) if runtime_config is not None else None
        self._runtime = runtime
        self._compute_runtime = compute_runtime
        self._compute_runtime_factory = compute_runtime_factory
        self._turn_runner = turn_runner
        self._knowledge_vault = knowledge_vault
        self._asset_root = asset_root
        self._asset_fd: int | None = None
        if self._asset_root is not None:
            self._asset_root.mkdir(parents=True, exist_ok=True)
            self._asset_fd = open_scoped_root(self._asset_root.resolve())
        self._state_file = state_file
        self._attest_secret = attest_secret
        self._remediate_sender = remediate_sender

        self._sessions: dict[str, list[dict[str, Any]]] = {}
        self._excluded_turns: dict[str, set[str]] = {}
        self._deleted_turns: dict[str, set[str]] = {}
        self._note_drafts: dict[str, dict[str, Any]] = {}
        self._remediation_drafts: dict[str, dict[str, Any]] = {}
        self._runtime_state: dict[str, dict[str, Any]] = {}
        self._attest_tickets: dict[str, tuple[HandoffTicket, float]] = {}
        self._runtime_session_key: tuple[str, str] | None = None
        self._compute_session_key: tuple[str, str] | None = None
        self._eid_locks: dict[str, asyncio.Lock] = {}
        self._active_attempt_by_eid: dict[str, str] = {}
        self._ws_keepalive_s = 25.0
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._load_persisted_state()
        if ui_config_file is not None:
            updates = runtime_updates_from_ui(self._ui_config)
            if self._runtime is not None:
                self._runtime.update_config(updates)
            if self._compute_runtime is not None:
                self._compute_runtime.update_config(updates)
            if self._runtime is None and self._runtime_config is not None:
                self._runtime_config = self._runtime_config.model_copy(update=updates)

    @classmethod
    def from_workspace_config(
        cls,
        config: WorkspaceConfig,
        *,
        db_path: Path | None = None,
        transcript_port: Any | None = None,
        lean_checker: LeanChecker | None = None,
        runtime_config: ExplainRuntimeConfig | None = None,
        runtime: ClaudeExplainRuntime | None = None,
        compute_runtime: ClaudeExplainRuntime | None = None,
        compute_runtime_factory: Callable[[], ClaudeExplainRuntime] | None = None,
        turn_runner: TurnRunner | None = None,
        knowledge_vault: Any | None = None,
        asset_root: Path | None = None,
        attest_secret: str | None = None,
        remediate_sender: RemediateSender | None = None,
        knowledge_services: Any | None = None,
        compute_service: Any | None = None,
        compute_mcp_url: str | None = None,
        icloud_materializer: IcloudMaterializer | None = None,
        icloud_context_formatter: IcloudContextFormatter | None = None,
        release_lease_factory: ReleaseLeaseFactory | None = None,
    ) -> ExplainerBundle:
        """Build the bundle and its real runtime, tools server, Lean, knowledge and delivery from settings.

        ``bundle_settings.explainer`` configures the native CLI; ``bundle_settings.knowledge`` (when
        present) supplies the vault used for note approval and the tools server. Explicit keyword
        arguments replace the corresponding settings-built component (used by tests). iCloud prefetch
        borrows the optional documents provider's fetcher and hook-context formatter.
        """
        settings = load_explainer_settings(config)
        locator = getattr(transcript_port, "locator", None)
        claude_config_dir = settings.claude_config_dir or (locator.config_dir if locator is not None else None)
        settings_file = settings.claude_settings_file or (
            claude_config_dir / "settings.json" if claude_config_dir is not None else None
        )
        resolved_db = db_path if db_path is not None else config.state_dir / "explainer.sqlite3"
        resolved_assets = asset_root if asset_root is not None else config.state_dir / "explainer-assets"
        resolved_state = config.state_dir / "explainer-state.json"
        resolved_rt_cfg = runtime_config if runtime_config is not None else ExplainRuntimeConfig(
            workspace_root=config.docs_root,
            cache_dir=config.cache_dir,
            claude_bin=settings.claude_bin,
            claude_config_dir=claude_config_dir,
            claude_settings_file=settings_file,
            model_alias=settings.model_alias,
            effort=settings.effort,
            idle_timeout_s=settings.idle_timeout_s,
        )
        knowledge_raw = (getattr(config, "bundle_settings", None) or {}).get("knowledge")
        owns_knowledge = False
        if knowledge_services is None and knowledge_vault is None and knowledge_raw is not None:
            owns_knowledge = True
            from mpknowledge.services import KnowledgeServices
            from mpknowledge.settings import KnowledgeSettings

            knowledge_services = KnowledgeServices.build(
                KnowledgeSettings.model_validate(dict(knowledge_raw)),
                state_dir=config.state_dir, cache_dir=config.cache_dir,
            )
        if knowledge_vault is None and knowledge_services is not None:
            knowledge_vault = knowledge_services.vault
        if settings.lean.sandbox_dir is not None:
            lean_sandbox = settings.lean.sandbox_dir
        else:
            state_sandbox = config.state_dir / "lean-sandbox"
            cache_sandbox = config.cache_dir / "lean-sandbox"
            lean_sandbox = cache_sandbox if (not state_sandbox.exists() and cache_sandbox.exists()) else state_sandbox
        shared_lean = getattr(compute_service, "lean", None) if compute_service is not None else None
        owns_snippet = shared_lean is None
        snippet = shared_lean if shared_lean is not None else LeanSnippetVerifier(
            lean_sandbox, executable=settings.lean.executable, project_roots=settings.lean.project_roots,
        )
        effective_settings = settings
        clean_compute_url = str(compute_mcp_url or "").strip()
        if clean_compute_url and not any(name.casefold() == "compute" for name in settings.external_mcp_servers):
            effective_settings = settings.model_copy(
                update={
                    "external_mcp_servers": {
                        **settings.external_mcp_servers,
                        "compute": ExternalMcpServer(
                            type="http",
                            url=clean_compute_url,
                            allowed_tools=["*"],
                            enabled=True,
                        ),
                    }
                }
            )
        if attest_secret is None:
            if settings.concept_hook_key_file is not None:
                hook_key = settings.concept_hook_key_file.expanduser()
            elif os.environ.get("WORKSPACE_CACHE_DIR", "").strip():
                hook_key = Path(os.environ["WORKSPACE_CACHE_DIR"]).expanduser() / "explain-hook.key"
            else:
                hook_key = config.state_dir / "explain-hook.key"
            attest_secret = ensure_hook_key(hook_key).decode("ascii")
        if remediate_sender is None and locator is not None:
            remediate_sender = make_inbox_sender(locator)
        managed = read_managed_settings_env(settings_file)
        classifier_url = settings.concept_classifier_url.strip()
        if not classifier_url:
            base_url = managed.get("ANTHROPIC_BASE_URL", "").strip().rstrip("/")
            if base_url:
                classifier_url = base_url if base_url.endswith("/v1/messages") else f"{base_url}/v1/messages"
            else:
                classifier_url = "http://127.0.0.1:9223/v1/messages"
        token_refs = {k: v for k, v in settings.secret_env.items()
                      if k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")}

        def _token() -> str | None:
            resolved = resolve_secret_env(token_refs, CredentialBroker())
            return resolved.get("ANTHROPIC_AUTH_TOKEN") or resolved.get("ANTHROPIC_API_KEY")

        classifier = ConceptIntentClassifier(
            classifier_url,
            model=managed.get("ANTHROPIC_DEFAULT_HAIKU_MODEL", "general-fast"),
            token_fn=_token,
        )
        tools_knowledge: dict[str, Any] | None = None
        if knowledge_raw is not None:
            tools_knowledge = dict(knowledge_raw)
        elif knowledge_services is not None:
            snap_fn = getattr(knowledge_services, "config_snapshot", None)
            if callable(snap_fn):
                snap = snap_fn()
                tools_knowledge = {k: v for k, v in snap.items() if k in (
                    "vault_dir", "embed_url", "rerank_url", "embed_backend", "graphiti_url"
                ) and v != ""}
        holder: list[ExplainerBundle] = []
        compute_runtime_factory: Callable[[], ClaudeExplainRuntime] | None = None
        if runtime is None and turn_runner is None:
            tools_config = ExplainToolsConfig(
                workspace_root=config.docs_root,
                cache_dir=config.cache_dir,
                state_file=resolved_state,
                sessions_root=locator.sessions_root if locator is not None else None,
                claude_config_dir=claude_config_dir,
                excluded_cwds=[config.cache_dir / "explain-cwd"],
                transcript_asset_root=config.state_dir / "transcript-assets",
                knowledge=tools_knowledge,
                state_dir=config.state_dir,
                lean=settings.lean.model_copy(update={"sandbox_dir": lean_sandbox}),
            )
            lease_factory = (
                release_lease_factory if release_lease_factory is not None else default_release_lease_factory()
            )
            runtime = build_runtime(
                effective_settings, resolved_rt_cfg, tools_config=tools_config,
                eid="main",
                on_event=lambda ev: holder[0]._on_runtime_event(ev, eid="main") if holder else None,
                broker=CredentialBroker(),
                pin_root=config.state_dir / "explain-pinned",
                icloud_materializer=icloud_materializer,
                icloud_context_formatter=icloud_context_formatter,
                release_lease_factory=lease_factory,
            )

            def _build_compute_runtime() -> ClaudeExplainRuntime:
                base_cfg = holder[0]._runtime.config if (holder and holder[0]._runtime is not None) else resolved_rt_cfg
                return build_runtime(
                    effective_settings, base_cfg.model_copy(deep=True), tools_config=tools_config,
                    eid="compute",
                    system_prompt=compute_system_prompt_for(effective_settings),
                    on_event=lambda ev: holder[0]._on_runtime_event(ev, eid="compute") if holder else None,
                    broker=CredentialBroker(),
                    pin_root=config.state_dir / "explain-pinned",
                    icloud_materializer=icloud_materializer,
                    icloud_context_formatter=icloud_context_formatter,
                    release_lease_factory=lease_factory,
                )

            compute_runtime_factory = _build_compute_runtime
        bundle = cls(
            ExplainerEngine(resolved_db),
            transcript_port=transcript_port,
            lean_checker=lean_checker,
            lean_root=config.docs_root,
            owns_engine=True,
            runtime_config=resolved_rt_cfg,
            runtime=runtime,
            compute_runtime_factory=compute_runtime_factory,
            turn_runner=turn_runner,
            knowledge_vault=knowledge_vault,
            asset_root=resolved_assets,
            state_file=resolved_state,
            attest_secret=attest_secret,
            remediate_sender=remediate_sender,
            settings=effective_settings,
            snippet_verifier=snippet,
            owns_snippet=owns_snippet,
            knowledge_services=knowledge_services,
            ui_config_file=config.state_dir / "explain-config.json",
            proposals=ProposalQueue(config.cache_dir),
            owns_knowledge=owns_knowledge,
            concept_classifier=classifier,
        )
        holder.append(bundle)
        return bundle

    def _on_runtime_event(self, event: dict[str, Any], *, eid: str = "main") -> None:
        kind = str(event.get("type") or "")
        data = {k: v for k, v in event.items() if k != "type"}
        event_eid = str(data.get("eid") or eid or "main").strip() or "main"
        data["eid"] = event_eid
        if kind == "explain_runtime_status" and isinstance(data.get("status"), dict):
            data["status"] = {**data["status"], "eid": str(data["status"].get("eid") or event_eid)}
        peer_turn = str(event.get("turn_id") or "").startswith("peer-")
        if kind in ("explain_runtime_status", "explain_peer_reply_arrived", "explain_compact") or (
            kind == "explain_live_delta" and peer_turn
        ):
            self._emit_engine_event(kind, data)
        elif kind == "explain_peer_followup_done":
            task = asyncio.get_running_loop().create_task(self._record_peer_followup(data))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    def set_knowledge_mcp_listener(self, callback: Callable[[bool], Any]) -> None:
        """Register a listener invoked immediately and whenever ``knowledge_mcp`` toggles in config."""
        if not callable(callback):
            raise TypeError("knowledge_mcp listener must be callable.")
        self._knowledge_mcp_listeners.append(callback)
        callback(bool(self._ui_config.get("knowledge_mcp", False)))

    def _notify_knowledge_mcp(self, enabled: bool) -> None:
        for listener in list(self._knowledge_mcp_listeners):
            listener(bool(enabled))

    def _enrich_job(self, job: Any) -> dict[str, Any]:
        """Convert an engine JobState into the legacy job snapshot shape (with job_id, eid, cancellable)."""
        raw = asdict(job)
        aid = str(raw["attempt_id"])
        meta = self._job_meta.get(aid) or {}
        eid = str(meta.get("eid") or "main")
        source_sid = str(meta.get("source_sid") or "")
        kind = str(meta.get("kind") or "ask")
        status = str(meta.get("status") or raw["status"])
        now = time.time()
        out = {
            **raw,
            "job_id": aid,
            "eid": eid,
            "sid": source_sid,
            "source_sid": source_sid,
            "kind": kind,
            "status": status,
            "stage": str(meta.get("stage") or status),
            "created_at": float(meta.get("created_at") or now),
            "updated_at": float(meta.get("updated_at") or now),
            "cancellable": status in ("queued", "running"),
        }
        if meta.get("error"):
            out["error"] = str(meta["error"])
        return out

    @property
    def engine(self) -> ExplainerEngine:
        """Return the underlying ExplainerEngine instance."""
        return self._engine

    @property
    def runtime(self) -> ClaudeExplainRuntime | None:
        """Return the attached main ClaudeExplainRuntime instance, if any."""
        return self._runtime

    @property
    def compute_runtime(self) -> ClaudeExplainRuntime | None:
        """Return the lazily created dedicated compute ClaudeExplainRuntime, if instantiated."""
        return self._compute_runtime

    def _uses_compute_runtime(self, eid: str) -> bool:
        return eid == "compute" and (
            self._compute_runtime is not None or self._compute_runtime_factory is not None
        )

    def _runtime_for(self, eid: str, *, create: bool = False) -> ClaudeExplainRuntime | None:
        if eid == "compute":
            if self._compute_runtime is not None:
                return self._compute_runtime
            if self._compute_runtime_factory is not None:
                if not create:
                    return None
                rt = self._compute_runtime_factory()
                updates = runtime_updates_from_ui(self._ui_config)
                if self._runtime is not None:
                    updates["idle_timeout_s"] = self._runtime.config.idle_timeout_s
                elif self._runtime_config is not None:
                    updates["idle_timeout_s"] = self._runtime_config.idle_timeout_s
                rt.update_config(updates)
                self._compute_runtime = rt
                return rt
        return self._runtime

    def _all_runtimes(self) -> list[ClaudeExplainRuntime]:
        runtimes: list[ClaudeExplainRuntime] = []
        if self._runtime is not None:
            runtimes.append(self._runtime)
        if self._compute_runtime is not None and self._compute_runtime is not self._runtime:
            runtimes.append(self._compute_runtime)
        return runtimes

    def _get_session_key(self, eid: str) -> tuple[str, str] | None:
        return self._compute_session_key if self._uses_compute_runtime(eid) else self._runtime_session_key

    def _set_session_key(self, eid: str, value: tuple[str, str] | None) -> None:
        if self._uses_compute_runtime(eid):
            self._compute_session_key = value
        else:
            self._runtime_session_key = value

    def register_note_draft(
        self,
        event_id: str,
        *,
        rel_path: str,
        content: str,
        eid: str = "main",
        title: str = "",
    ) -> dict[str, Any]:
        """Stage or append a versioned note draft entry for user preview/approval/dismissal."""
        record = self._stage_note_draft(event_id, rel_path=rel_path, content=content, eid=eid, title=title)
        self._persist_state()
        return record

    def _stage_note_draft(
        self,
        event_id: str,
        *,
        rel_path: str,
        content: str,
        eid: str = "main",
        title: str = "",
    ) -> dict[str, Any]:
        key = event_id.strip()
        if not key:
            raise ValueError("event_id is required")
        rel_path = _validate_note_draft_rel_path(rel_path)
        existing = self._note_drafts.get(key)
        if existing is None:
            now = time.time()
            record = {
                "event_id": key,
                "eid": eid,
                "versions": [{"version": 1, "rel_path": rel_path, "title": title, "content": content, "ts": now}],
                "active_version": 1,
                "dismissed": False,
                "approved_rel": None,
                "created_at": now,
                "updated_at": now,
            }
            self._note_drafts[key] = record
        else:
            next_ver = len(existing["versions"]) + 1
            existing["versions"].append({"version": next_ver, "rel_path": rel_path, "title": title,
                                         "content": content, "ts": time.time()})
            existing["active_version"] = next_ver
            existing["dismissed"] = False
            existing["updated_at"] = time.time()
            record = existing
        return json.loads(json.dumps(record))

    def register_remediation_draft(
        self,
        event_id: str,
        *,
        command: str,
        target_sid: str = "",
        eid: str = "main",
        turn_id: str = "",
        summary: str = "",
        evidence: str = "",
        expected_pid: Any = None,
        expected_proc_start: Any = None,
    ) -> dict[str, Any]:
        """Stage a remediation card for explicit user fold/save or action=send dispatch."""
        record = self._stage_remediation_draft(
            event_id, command=command, target_sid=target_sid, eid=eid, turn_id=turn_id, summary=summary,
            evidence=evidence, expected_pid=expected_pid, expected_proc_start=expected_proc_start,
        )
        self._persist_state()
        return record

    def _stage_remediation_draft(
        self,
        event_id: str,
        *,
        command: str,
        target_sid: str = "",
        eid: str = "main",
        turn_id: str = "",
        summary: str = "",
        evidence: str = "",
        expected_pid: Any = None,
        expected_proc_start: Any = None,
    ) -> dict[str, Any]:
        key = event_id.strip()
        if not key:
            raise ValueError("event_id is required")
        record: dict[str, Any] = {
            "event_id": key,
            "proposal_id": key,
            "kind": "remediation_draft",
            "eid": eid,
            "turn_id": turn_id,
            "summary": summary,
            "evidence": evidence,
            "command": command,
            "target_sid": target_sid,
            "status": "pending",
            "version": 1,
            "skipped": False,
            "sent": False,
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        if type(expected_pid) is int and expected_pid > 0 and isinstance(expected_proc_start, str) and expected_proc_start:
            record["expected_pid"] = expected_pid
            record["expected_proc_start"] = expected_proc_start
        self._remediation_drafts[key] = record
        return dict(record)

    def _effective_config(self, context: BundleContext) -> ExplainRuntimeConfig:
        if self._runtime is not None:
            return self._runtime.config
        if self._runtime_config is None:
            self._runtime_config = ExplainRuntimeConfig(
                workspace_root=context.config.docs_root,
                cache_dir=context.config.cache_dir,
            )
        return self._runtime_config.model_copy(deep=True)

    def _load_persisted_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for eid, items in (raw.get("excluded_turns") or {}).items():
            if isinstance(eid, str) and isinstance(items, list):
                self._excluded_turns[eid] = {str(x) for x in items if isinstance(x, str)}
        for eid, items in (raw.get("deleted_turns") or {}).items():
            if isinstance(eid, str) and isinstance(items, list):
                self._deleted_turns[eid] = {str(x) for x in items if isinstance(x, str)}
        for eid, events in (raw.get("sessions") or {}).items():
            if isinstance(eid, str) and isinstance(events, list):
                self._sessions[eid] = [ev for ev in events if isinstance(ev, dict)]
        if isinstance(raw.get("note_drafts"), dict):
            self._note_drafts = {str(k): v for k, v in raw["note_drafts"].items() if isinstance(v, dict)}
        if isinstance(raw.get("remediation_drafts"), dict):
            self._remediation_drafts = {
                str(k): v for k, v in raw["remediation_drafts"].items() if isinstance(v, dict)
            }
        if isinstance(raw.get("runtime_state"), dict):
            self._runtime_state = {
                str(k): dict(v) for k, v in raw["runtime_state"].items() if isinstance(v, dict)
            }

    def _state_payload_bytes(self) -> bytes:
        # Serialize on the event loop so worker threads never iterate live dicts.
        payload = {
            "excluded_turns": {k: sorted(v) for k, v in self._excluded_turns.items()},
            "deleted_turns": {k: sorted(v) for k, v in self._deleted_turns.items()},
            "sessions": self._sessions,
            "note_drafts": self._note_drafts,
            "remediation_drafts": self._remediation_drafts,
            "runtime_state": self._runtime_state,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    def _write_state_bytes(self, data: bytes) -> None:
        if self._state_file is None:
            return
        write_file_locked(self._state_file, data, mode="atomic", file_mode=0o600)

    def _persist_state(self) -> None:
        if self._state_file is None:
            return
        self._write_state_bytes(self._state_payload_bytes())

    def _context_revision(self, eid: str) -> str:
        payload = {
            "eid": eid,
            "excluded": sorted(self._excluded_turns.get(eid, set())),
            "deleted": sorted(self._deleted_turns.get(eid, set())),
        }
        return sha256_hex(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))

    def _claim_runtime_session(self, eid: str) -> tuple[bool, str | None]:
        """Rotate the live CLI session whenever the eid or its exclusion/deletion revision changed."""
        key = (eid, self._context_revision(eid))
        if self._get_session_key(eid) == key:
            return False, None
        self._set_session_key(eid, key)
        return True, uuid4().hex

    def _prune_attest_tickets(self, now: float) -> None:
        expired = [tid for tid, (_, exp) in self._attest_tickets.items() if exp <= now]
        for tid in expired:
            del self._attest_tickets[tid]

    def _store_attest_ticket(self, ticket: HandoffTicket) -> None:
        now = time.monotonic()
        self._prune_attest_tickets(now)
        while len(self._attest_tickets) >= _ATTEST_TICKET_MAX:
            oldest = next(iter(self._attest_tickets))
            del self._attest_tickets[oldest]
        self._attest_tickets[ticket.ticket_id] = (ticket, now + _ATTEST_TICKET_TTL_S)

    def _pop_attest_ticket(self, ticket_id: str) -> HandoffTicket | None:
        now = time.monotonic()
        self._prune_attest_tickets(now)
        entry = self._attest_tickets.pop(ticket_id, None)
        return entry[0] if entry is not None else None

    def _emit_engine_event(self, event: str, data: dict[str, Any]) -> None:
        with self._engine._publish_lock:
            self._engine._emit(event, data)

    def _stream_meta(self, eid: str) -> dict[str, Any]:
        records = [r for r in self._sessions.get(eid, []) if r.get("turn_id") not in self._deleted_turns.get(eid, set())]
        notes = [d for d in self._note_drafts.values() if d.get("eid", "main") == eid]
        return {"eid": eid, "title": "Explanation stream" if eid == "main" else eid,
                "message_count": 2 * len(records) + len(notes), "native_turns_count": len(records)}

    def _note_update(self, eid: str, draft: dict[str, Any]) -> dict[str, Any]:
        """Legacy ``{meta, updated_event}`` for a changed note draft, broadcast as ``explain_update``."""
        event = note_event(json.loads(json.dumps(draft)), excluded_turns=set(self._excluded_turns.get(eid, set())))
        update = {"eid": eid, "meta": self._stream_meta(eid), "updated_event": event}
        self._emit_engine_event("explain_update", update)
        return update

    def _note_preview_from_turn(self, eid: str, event_id: str) -> dict[str, Any]:
        """Build the legacy note draft for one turn (or the recent stream) without calling a model."""
        from mpknowledge.notes import render_frontmatter

        records = [r for r in self._sessions.get(eid, []) if r.get("turn_id") not in self._deleted_turns.get(eid, set())]
        parts: list[str] = []
        source_sid: str | None = None
        title = "StudyNote"
        assets: list[str] = []
        if event_id:
            tid = event_id.split(":", 1)[0]
            record = next((r for r in records if r.get("turn_id") == tid), None)
            if record is None:
                raise ValueError("Explanation turn not found.")
            if tid in self._excluded_turns.get(eid, set()):
                raise ValueError("This turn is excluded from context; restore it before making a note.")
            chosen = [record]
        else:
            chosen = [r for r in records if r.get("turn_id") not in self._excluded_turns.get(eid, set())][-8:]
            if not chosen:
                raise ValueError("The explanation stream has nothing to turn into a note yet.")
        for record in chosen:
            question = str(record.get("question") or "").strip()
            if question:
                parts.append(f"[user]\n{question}")
                title = question.splitlines()[0][:32] or title
            answer = str(record.get("answer") or "").strip()
            if answer:
                parts.append(f"[assistant]\n{answer}")
            source_sid = str(record.get("source_sid") or "") or source_sid
            assets.extend(str(a.get("filename")) for a in record.get("images") or [] if isinstance(a, dict))
        conversation = "\n\n".join(parts)[-24000:]
        suggest = getattr(self._knowledge_services, "suggest_cross_links", None)
        links = suggest(conversation[:2000], limit=8) if callable(suggest) else []
        slug = re.sub(r'[\\/:*?"<>|\s]+', "_", title)[:40] or "StudyNote"
        body = f"# {title}\n\n{conversation}\n"
        if links:
            body += "\n## Related notes\n\n" + "\n".join(f"- {x['wikilink']}" for x in links) + "\n"
        content = render_frontmatter({
            "title": title, "category": "Notes", "domain": "General", "tags": [], "mastery": "solid",
            "lean_verified": False, "source_explain_id": eid, "source_session_id": source_sid,
        }, body)
        version = {"v": 1, "ts": time.time(), "rel_path": f"Notes/{slug}.md", "title": title, "content": content,
                   "cross_links": links, "lean_verified": False, "source": "preview"}
        return {"eid": eid, "rel_path": version["rel_path"], "title": title, "content": content,
                "cross_links": links, "assets": assets, "lean_verified": False, "versions": [version],
                "active_v": 1, "status": "pending"}

    def _collect_context_candidates(self, context: BundleContext, query: str, limit: int) -> list[dict[str, Any]]:
        list_fn = getattr(self._transcript_port, "list_sessions", None)
        if not callable(list_fn):
            return []
        explain_cwd_real = os.path.realpath(context.config.cache_dir / "explain-cwd")
        items: list[dict[str, Any]] = []
        for entry in list_fn(limit=max(limit * 2, 40)):
            if not isinstance(entry, Mapping):
                continue
            sid = str(entry.get("sid") or entry.get("session_id") or entry.get("id") or "").strip()
            cwd = str(entry.get("project_cwd") or entry.get("cwd") or "").strip()
            if not sid or (cwd and os.path.realpath(cwd) == explain_cwd_real):
                continue
            title = str(entry.get("title") or sid[:8]).strip()
            if query and query not in f"{title} {sid} {cwd}".lower():
                continue
            items.append({
                "sid": sid,
                "title": title,
                "cwd": cwd,
                "project_cwd": cwd,
                "project_name": str(entry.get("project_name") or ""),
                "mtime": entry.get("mtime"),
                "live": bool(entry.get("live", False)),
                "status": entry.get("status") or ("online" if entry.get("live") else "offline"),
            })
            if len(items) >= limit:
                break
        return items

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Return authenticated Tornado HTTP and /ws/explain routes subclassing context.base_handler."""
        bundle = self
        engine = self._engine
        handoff = self._handoff
        transcript_port = self._transcript_port
        lean_checker = self._lean
        lean_root = self._lean_root if self._lean_root is not None else context.config.docs_root
        docs_root = context.config.docs_root

        class _JobsHandler(context.base_handler):
            async def get(self) -> None:
                attempt_id = self.get_query_argument("attempt_id", None)
                if attempt_id is not None:
                    job = await self._run(engine.get_job, attempt_id)
                    if job is None:
                        raise web.HTTPError(404)
                    self.write(asdict(job))
                    return
                raw_offset = self.get_query_argument("offset", "0")
                raw_limit = self.get_query_argument("limit", "50")
                try:
                    offset, limit = int(raw_offset), int(raw_limit)
                except ValueError:
                    raise web.HTTPError(400) from None
                jobs = await self._run(lambda: engine.list_jobs(offset=offset, limit=limit))
                turn_ids = list(dict.fromkeys(job.turn_id for job in jobs))

                def _read_turns_and_meta():
                    turns = []
                    for tid in turn_ids:
                        state = engine.get_turn_state(tid)
                        if state is not None:
                            turns.append(asdict(state))
                    return turns, engine._epoch, engine._bus._seq

                turns, bus_epoch, seq = await self._run(_read_turns_and_meta)
                self.write({
                    "bus_epoch": bus_epoch,
                    "seq": seq,
                    "jobs": [asdict(job) for job in jobs],
                    "turns": turns,
                })

            async def post(self) -> None:
                try:
                    req = _StartJobRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                job = await self._run(engine.start_job, req.turn_id)
                self.set_status(201)
                self.write(asdict(job))

        class _CancelHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _CancelJobRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                job = await self._run(engine.cancel_job, req.attempt_id, req.generation)
                if job is None:
                    self.set_status(409)
                    self.write({"canceled": False})
                    return
                self.write({"canceled": True, "job": asdict(job)})

        class _RetryHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _StartJobRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None

                def _retry():
                    try:
                        return engine.start_retry_job(req.turn_id)
                    except LookupError as exc:
                        raise FileNotFoundError(str(exc)) from exc

                job = await self._run(_retry)
                self.set_status(201)
                self.write(asdict(job))

        class _SwitchHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _SwitchAttemptRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                state = await self._run(
                    lambda: engine.switch_attempt(req.turn_id, req.attempt_id, expected_rev=req.expected_rev)
                )
                if state is None:
                    current = await self._run(engine.get_turn_state, req.turn_id)
                    self.set_status(409)
                    self.write({"switched": False, "current": asdict(current) if current is not None else None})
                    return
                self.write({"switched": True, "state": asdict(state)})

        class _HandoffHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _HandoffRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if transcript_port is None:
                    raise web.HTTPError(503)

                def _authorize_and_consume():
                    ticket = handoff.authorize_from_transcript(
                        transcript_port, req.session_id, req.turn_id, req.concept
                    )
                    if ticket is None:
                        return None, None
                    decision = handoff.consume_for_dispatch(ticket.ticket_id, ticket.witness, req.dedup_key)
                    return ticket, decision

                ticket, decision = await self._run(_authorize_and_consume)
                if ticket is None or decision is None:
                    self.set_status(403)
                    self.write({"allowed": False, "reason": "unverified_transcript_witness"})
                    return
                if not decision.allowed:
                    self.set_status(409)
                self.write({"allowed": decision.allowed, "reason": decision.reason, "ticket_id": ticket.ticket_id})

        class _WatchHandler(context.base_handler):
            _subscription = None

            async def get(self) -> None:
                from mpcore.watch import SseEvent, SseFramer
                from tornado import iostream

                raw_id = self.request.headers.get("Last-Event-ID")
                cursor = raw_id if raw_id is not None else self.get_query_argument("after", None)
                after_epoch = self.get_query_argument("epoch", None)
                try:
                    after = int(cursor) if cursor is not None else None
                except ValueError:
                    raise web.HTTPError(400) from None
                sub = engine.subscribe(after_seq=after, after_epoch=after_epoch)
                self._subscription = sub
                self.set_header("Content-Type", "text/event-stream; charset=UTF-8")
                self.set_header("X-Accel-Buffering", "no")
                snapshot_sent = after is not None
                try:
                    self.write(SseFramer.encode_comment("connected"))
                    await self.flush()
                    while True:
                        try:
                            event = await sub.get(timeout=15)
                        except TimeoutError:
                            self.write(SseFramer.encode_comment())
                            await self.flush()
                            continue
                        payload_obj = dict(event.data) if isinstance(event.data, Mapping) else {"value": event.data}
                        if "type" not in payload_obj:
                            payload_obj["type"] = event.event
                        # Emit unnamed SSE data: frames for explain_* UI events (EventSource.onmessage parity);
                        # preserve named WatchHub/engine protocol events (watch_sync/resync/job_*/attempt_switched).
                        sse_event_name = None if event.event.startswith("explain_") else event.event
                        self.write(SseFramer.encode(
                            SseEvent(id=str(event.seq), event=sse_event_name, data=json.dumps(payload_obj, ensure_ascii=False))
                        ))
                        if not snapshot_sent:
                            snapshot_sent = True
                            # Only push active/legacy snapshots after watch_sync when runtime/jobs exist.
                            if bundle._job_meta or bundle._runtime is not None:
                                self.write(SseFramer.encode(SseEvent(
                                    event=None,
                                    data=json.dumps({"type": "explain_stream_refresh", "reason": "watch_sync"},
                                                    ensure_ascii=False),
                                )))
                            if bundle._job_meta:
                                jobs = await asyncio.to_thread(lambda: engine.list_recent_jobs(limit=200))
                                for job in jobs:
                                    if job.attempt_id in bundle._job_meta:
                                        j_snap = bundle._enrich_job(job)
                                        self.write(SseFramer.encode(SseEvent(
                                            event=None,
                                            data=json.dumps({"type": "explain_job", **j_snap}, ensure_ascii=False),
                                        )))
                            for rt in bundle._all_runtimes():
                                snap = rt.status_snapshot()
                                self.write(SseFramer.encode(SseEvent(
                                    event=None,
                                    data=json.dumps({
                                        "type": "explain_runtime_status",
                                        "eid": snap.get("eid", "main"),
                                        "status": snap,
                                    }, ensure_ascii=False),
                                )))
                        await self.flush()
                except (StopAsyncIteration, iostream.StreamClosedError):
                    return
                finally:
                    sub.close()
                    self._subscription = None

            def on_connection_close(self) -> None:
                if self._subscription is not None:
                    self._subscription.close()
                super().on_connection_close()

        class _LeanHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _LeanRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if isinstance(req.timeout, bool) or not math.isfinite(req.timeout) or req.timeout <= 0 or req.timeout > 120:
                    raise web.HTTPError(400)

                def _verify():
                    target = resolve_within_root(lean_root, req.rel_path)
                    return lean_checker.verify(target, req.declaration, timeout=req.timeout)

                result = await self._run(_verify, timeout=min(req.timeout + 5.0, 125.0))
                self.write({"verified": result.verified, "axioms": list(result.axioms), "reason": result.reason})

        class _ConfigHandler(context.base_handler):
            def _payload(self) -> dict[str, Any]:
                cfg = bundle._effective_config(context)
                ui = bundle._ui_config
                managed = read_managed_settings_env(cfg.claude_settings_file)
                catalog = native_model_catalog(managed)
                knowledge_cfg = getattr(bundle._knowledge_services, "config_snapshot", None)
                kb = knowledge_cfg() if callable(knowledge_cfg) else {}
                payload = cfg.model_dump(mode="json")
                payload.update({
                    "backend": "native_claude_code",
                    "model_alias": ui["model_alias"],
                    "main_route": alias_route(ui["model_alias"], managed),
                    "main_effort": ui["main_effort"],
                    "effort": ui["main_effort"],
                    "fast_route": alias_route("haiku", managed),
                    "fast_effort": "low",
                    "native_models": catalog,
                    "available_routes": [m["route"] for m in catalog],
                    "available_direct": [],
                    "efforts": list(NATIVE_EFFORT_LEVELS),
                    **{key: ui[key] for key in (
                        "search_enabled", "lean_auto", "multi_agent_enabled", "compaction_enabled",
                        "auto_handoff", "concept_auto_handoff", "knowledge_mcp", "peer_inquiry_enabled",
                    )},
                    "vault_dir": kb.get("vault_dir", ""),
                    "embed_backend": kb.get("embed_backend", ""),
                    "lean_status": bundle._snippet.status(non_blocking=True) if bundle._snippet is not None else {},
                    "runtime_running": bundle._runtime.is_running() if bundle._runtime is not None else False,
                    "runtime": bundle._runtime.status_snapshot() if bundle._runtime is not None else {},
                })
                return payload

            async def get(self) -> None:
                self.set_header("Cache-Control", "no-store")
                self.finish(await self._run(self._payload))

            async def post(self) -> None:
                try:
                    req = _ConfigUpdateRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                updates = req.model_dump(exclude_none=True)
                knowledge_cfg = getattr(bundle._knowledge_services, "config_snapshot", None)
                kb = knowledge_cfg() if callable(knowledge_cfg) else {}
                for key in ("vault_dir", "embed_backend"):
                    if key in updates and updates.pop(key) != kb.get(key, ""):
                        self.set_status(409)
                        self.finish({"error": "conflict", "detail": f"{key} is set in bundle_settings.knowledge"})
                        return
                alias = updates.pop("model_alias", None) or updates.pop("main_route", None)
                updates.pop("main_route", None)
                effort = updates.pop("main_effort", None) or updates.pop("effort", None)
                updates.pop("effort", None)
                ui = dict(bundle._ui_config)
                if alias is not None:
                    raw_alias = str(alias).strip().lower()
                    clean = ROUTE_ALIASES.get(raw_alias, raw_alias)
                    if clean not in ("fable", "opus", "sonnet", "haiku"):
                        self.set_status(400)
                        self.finish({"error": "bad_request", "detail": "unsupported model"})
                        return
                    ui["model_alias"] = clean
                if effort is not None:
                    ui["main_effort"] = effort
                idle = updates.pop("idle_timeout_s", None)
                ui.update(updates)
                rt_updates = runtime_updates_from_ui(ui)
                if idle is not None:
                    rt_updates["idle_timeout_s"] = idle
                merged = bundle._effective_config(context).model_dump()
                merged.update(rt_updates)
                try:
                    validated = ExplainRuntimeConfig.model_validate(merged)
                except (ValidationError, ValueError):
                    raise web.HTTPError(400) from None
                if bundle._ui_config_file is not None:
                    await self._run(save_ui_config, bundle._ui_config_file, ui)
                bundle._ui_config = ui
                runtimes = bundle._all_runtimes()
                if runtimes:
                    for rt in runtimes:
                        if alias is not None and rt.is_running():
                            await rt.set_model(validated.model_alias)
                        if effort is not None and rt.is_running():
                            await rt.apply_flag_settings({"effortLevel": validated.effort})
                        rt.update_config(rt_updates)
                else:
                    bundle._runtime_config = validated
                if "knowledge_mcp" in updates:
                    bundle._notify_knowledge_mcp(bool(ui["knowledge_mcp"]))
                payload = await self._run(self._payload)
                bundle._emit_engine_event("explain_config", payload)
                self.finish({"ok": True, **payload})

        class _SessionHandler(context.base_handler):
            async def get(self) -> None:
                eid = self.get_query_argument("eid", "main").strip() or "main"
                raw_offset = self.get_query_argument("offset", None)
                raw_limit = self.get_query_argument("limit", "30")
                query = self.get_query_argument("q", "").strip()
                around = self.get_query_argument("around", "").strip()
                try:
                    offset = int(raw_offset) if raw_offset is not None and raw_offset != "" else None
                    limit = max(1, min(int(raw_limit), 200))
                except ValueError:
                    raise web.HTTPError(400) from None
                events_snap = json.loads(json.dumps(bundle._sessions.get(eid, [])))
                excluded_snap = set(bundle._excluded_turns.get(eid, set()))
                deleted_snap = set(bundle._deleted_turns.get(eid, set()))
                rt_obj = bundle._runtime_for(eid, create=False)
                rt_snap = (
                    {**rt_obj.status_snapshot(), "eid": eid}
                    if rt_obj is not None
                    else {
                        "eid": eid,
                        "running": False,
                        "busy": False,
                        "phase": "idle",
                        **bundle._effective_config(context).model_dump(mode="json"),
                    }
                )
                notes_snap = json.loads(json.dumps(
                    [d for d in bundle._note_drafts.values() if d.get("eid", "main") == eid]))
                fixes_snap = json.loads(json.dumps(
                    [d for d in bundle._remediation_drafts.values() if d.get("eid", "main") == eid]))
                payload = await self._run(lambda: project_stream(
                    eid, events_snap, excluded=excluded_snap, deleted=deleted_snap, note_drafts=notes_snap,
                    remediation_drafts=fixes_snap, offset=offset, limit=limit, query=query, around=around,
                    sess_root=bundle._sess_root_path(), explain_cwd=bundle._explain_cwd_real(),
                ))
                persisted_sid = str((bundle._runtime_state.get(eid) or {}).get("active_session_id") or "")
                payload["runtime_state"] = {
                    "eid": eid,
                    "active_session_id": rt_snap.get("session_id") or persisted_sid,
                    "model_alias": bundle._ui_config["model_alias"],
                    "effort": bundle._ui_config["main_effort"],
                    "claude_version": rt_snap.get("claude_version", ""),
                }
                payload["runtime"] = rt_snap
                self.set_header("Cache-Control", "no-store")
                self.write(payload)

        class _AskHandler(context.base_handler):
            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                body = self._json()
                try:
                    if not isinstance(body, dict):
                        raise ValueError("json object required")
                    if "preview_candidate_sid" in body and body["preview_candidate_sid"] is not None and not isinstance(
                        body["preview_candidate_sid"], str
                    ):
                        raise ValueError("preview_candidate_sid must be a string")
                    if "context_refs" in body and body["context_refs"] is not None and not isinstance(
                        body["context_refs"], list
                    ):
                        raise ValueError("context_refs must be a list")
                    req = AskRequest.model_validate(body)
                    question = req.question.strip()
                    if not question:
                        raise ValueError("question required")
                    eid = (req.eid or "").strip() or "main"
                    if not EID_RE.fullmatch(eid):
                        raise ValueError("invalid explain stream id")
                    cand_specified = "preview_candidate_sid" in body and body["preview_candidate_sid"] is not None
                    clean_context_refs = await self._run(bundle._validate_context_refs, body.get("context_refs"))
                    req = req.model_copy(update={"context_refs": clean_context_refs})
                    preview_header, candidate_sid = await self._run(
                        lambda: bundle._preview_section(req, candidate_sid_specified=cand_specified)
                    )
                    image_refs, image_blocks = await self._run(bundle._save_images, req.images)
                except (ValidationError, ValueError) as exc:
                    self.set_status(400)
                    self.finish({"error": "bad_request", "detail": str(exc)[:300]})
                    return
                turn_id = (req.turn_id or f"turn-{uuid4().hex[:10]}").strip()
                job = await self._run(engine.start_job, turn_id)

                def _build_prompt(*, include_prior: bool) -> str | list[dict[str, Any]]:
                    text = bundle._build_native_prompt(
                        eid, req, before_turn=turn_id, preview_header=preview_header, include_prior=include_prior,
                    )
                    return [{"type": "text", "text": text}, *image_blocks] if image_blocks else text

                source_sid = "" if req.preview_ref is not None else req.source_sid.strip()
                model_alias = bundle._ui_config["model_alias"]
                effort = bundle._ui_config["main_effort"]
                event_record: dict[str, Any] = {
                    "event_id": turn_id,
                    "turn_id": turn_id,
                    "attempt_id": job.attempt_id,
                    "question": question,
                    "answer": "",
                    "status": "running",
                    "source_sid": source_sid,
                    "source_agent_id": req.source_agent_id,
                    "turn_uuid": req.turn_uuid,
                    "quoted_claim": req.quoted_claim,
                    "selected_text": req.selected_text,
                    "source_label": req.source_label or (str((req.preview_ref or {}).get("rel_path") or "")),
                    "images": image_refs,
                    "model_alias": model_alias,
                    "effort": effort,
                    "excluded_context_turns": sorted(bundle._excluded_turns.get(eid, set())),
                    "created_at": time.time(),
                    "seq": len(bundle._sessions.get(eid, [])) + 1,
                    "request_snapshot": {
                        "mode": "preview" if req.preview_ref is not None else "chat", "trigger_source": "webui",
                        "question": question, "quoted_claim": req.quoted_claim, "selected_text": req.selected_text,
                        "peer_quote": req.peer_quote,
                        "source_label": req.source_label or str((req.preview_ref or {}).get("rel_path") or ""),
                        "source_sid": source_sid, "source_agent_id": req.source_agent_id, "turn_uuid": req.turn_uuid,
                        "asset_refs": [ref["filename"] for ref in image_refs],
                        "context_refs": list(clean_context_refs),
                        "preview": {"ref": str((req.preview_ref or {}).get("rel_path") or ""),
                                    "candidate_sid_specified": cand_specified,
                                    "candidate_sid": candidate_sid},
                        "model_alias": model_alias, "effort": effort,
                    },
                }
                bundle._open_attempt(event_record, job, model_alias=model_alias, effort=effort)
                bundle._sessions.setdefault(eid, []).append(event_record)
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                allowed = {sid for sid in (source_sid, candidate_sid) if sid}
                allowed.update(
                    str(r["sid"]) for r in clean_context_refs if r.get("kind") == "session" and r.get("sid")
                )
                snapshot = bundle._job_snapshot(job, eid=eid, kind="ask", source_sid=source_sid, status="running")
                bundle._emit_engine_event("explain_job", snapshot)
                task = bundle._start_attempt_task(bundle._run_attempt(
                    eid=eid, turn_id=turn_id, job=job, kind="ask", prompt_builder=_build_prompt,
                    allowed_sids=frozenset(allowed), event_record=event_record,
                    model_alias=model_alias, effort=effort, source_sid=source_sid,
                ), job, eid)
                if req.background:
                    self.finish({"ok": True, "eid": eid, "turn_id": turn_id, "job": snapshot})
                    return
                try:
                    outcome = await asyncio.shield(task)
                except asyncio.CancelledError:
                    outcome = {"ok": False, "eid": eid, "turn_id": turn_id, "attempt_id": job.attempt_id,
                               "error": "Canceled by user.", "result": "", "blocks": [],
                               "job": bundle._job_snapshot(job, eid=eid, kind="ask", status="canceled")}
                self.finish(outcome)

        class _LeanVerifyHandler(context.base_handler):
            """Legacy ``/api/lean/verify``: GET toolchain status, POST ``{code, timeout_s}`` snippet check."""

            async def get(self) -> None:
                if bundle._snippet is None:
                    raise web.HTTPError(503)
                self.set_header("Cache-Control", "no-store")
                self.finish(await self._run(bundle._snippet.status))

            async def post(self) -> None:
                if bundle._snippet is None:
                    raise web.HTTPError(503)
                body = self._json()
                if not isinstance(body, dict):
                    self.set_status(400)
                    self.finish({"error": "bad_request"})
                    return
                code = str(body.get("code") or "")
                try:
                    timeout_s = float(body.get("timeout_s") or 20.0)
                except (TypeError, ValueError):
                    timeout_s = float("nan")
                if not math.isfinite(timeout_s) or timeout_s <= 0:
                    self.set_status(400)
                    self.finish({"error": "bad_request", "detail": "timeout_s must be a positive number"})
                    return
                timeout_s = min(timeout_s, 180.0)
                result = await self._run(lambda: bundle._snippet.verify(code, timeout_s=timeout_s),
                                         timeout=timeout_s * 2 + 10)
                self.set_header("Cache-Control", "no-store")
                self.finish(result)

        class _ContextPickerHandler(context.base_handler):
            async def get(self) -> None:
                query = self.get_query_argument("q", "").strip().lower()
                raw_limit = self.get_query_argument("limit", "40")
                try:
                    limit = max(1, min(int(raw_limit), 100))
                except ValueError:
                    raise web.HTTPError(400) from None
                items = await self._run(lambda: bundle._collect_context_candidates(context, query, limit))
                self.write({"ok": True, "items": items})

        class _PreviewResolveHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _PreviewResolveRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                raw_rel = req.rel_path.strip()
                if not raw_rel or _is_sensitive_path(raw_rel):
                    raise web.HTTPError(400)

                def _resolve():
                    target = resolve_within_root(docs_root, raw_rel)
                    rel_clean = target.relative_to(Path(os.path.realpath(docs_root))).as_posix()
                    if _is_sensitive_path(rel_clean):
                        raise ValueError("Sensitive file cannot be resolved from preview.")
                    if not target.is_file():
                        return {"rel_path": rel_clean, "candidates": [], "complete": True, "recommended_sid": "", "unavailable": "missing"}
                    rich_matcher = getattr(transcript_port, "match_preview_sessions", None)
                    if callable(rich_matcher):
                        matched = rich_matcher(target, workspace_root=docs_root)
                        return {
                            "rel_path": rel_clean,
                            "candidates": list(matched.get("candidates") or []),
                            "complete": bool(matched.get("complete", True)),
                            "recommended_sid": str(matched.get("recommended_sid") or ""),
                        }
                    candidates: list[dict[str, Any]] = []
                    matcher = getattr(transcript_port, "match", None)
                    if callable(matcher):
                        for sid in matcher(target):
                            candidates.append({"sid": sid})
                    else:
                        for cand in bundle._collect_context_candidates(context, "", 40):
                            candidates.append({"sid": cand["sid"], "title": cand.get("title", "")})
                    recommended = candidates[0]["sid"] if len(candidates) == 1 else ""
                    return {
                        "rel_path": rel_clean,
                        "candidates": candidates,
                        "complete": True,
                        "recommended_sid": recommended,
                    }

                result = await self._run(_resolve)
                self.write(result)

        class _EventContextHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _EventContextRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                tid = _normalize_turn_id(req.turn_id or req.event_id or "")
                if not tid:
                    raise web.HTTPError(400)
                eid = req.eid.strip() or "main"
                if any(entry[1] == eid for entry in bundle._running.values()):
                    self.set_status(409)
                    self.write({"ok": False, "error": "busy"})
                    return
                known = any(
                    str(ev.get("turn_id") or ev.get("event_id") or "") == tid
                    for ev in bundle._sessions.get(eid, [])
                ) or (await self._run(engine.get_turn_state, tid)) is not None
                if not known:
                    raise web.HTTPError(404)
                bucket = bundle._excluded_turns.setdefault(eid, set())
                was_excluded = tid in bucket
                if req.excluded:
                    bucket.add(tid)
                else:
                    bucket.discard(tid)
                changed = (tid in bucket) != was_excluded
                if changed:
                    bundle._mark_runtime_dirty(eid)
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                event_ids = [f"{tid}:user", f"{tid}:assistant"]
                payload = {
                    "ok": True,
                    "eid": eid,
                    "turn_id": tid,
                    "context_turn_id": tid,
                    "event_id": tid,
                    "event_ids": event_ids,
                    "excluded": tid in bucket,
                    "changed": changed,
                }
                if changed:
                    bundle._emit_engine_event("explain_context", payload)
                    bundle._emit_engine_event("explain_stream_refresh", {
                        "eid": eid, "turn_id": tid, "reason": "context_toggle",
                    })
                self.write(payload)

        class _EventDeleteHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _EventDeleteRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                tid = _normalize_turn_id(req.turn_id or req.event_id or "")
                if not tid:
                    raise web.HTTPError(400)
                eid = req.eid.strip() or "main"
                rt_obj = bundle._runtime_for(eid, create=False)
                if (rt_obj is not None and rt_obj.is_busy()) or any(
                    entry[1] == eid for entry in bundle._running.values()
                ):
                    self.set_status(409)
                    self.write({"ok": False, "error": "busy"})
                    return
                events = bundle._sessions.get(eid, [])
                target_ev = next(
                    (ev for ev in events if str(ev.get("turn_id") or ev.get("event_id") or "") == tid),
                    None,
                )
                turn_state = await self._run(engine.get_turn_state, tid)
                if target_ev is None and turn_state is None:
                    raise web.HTTPError(404)
                # Legacy safety rule: only failed/canceled turns without any succeeded attempt may be deleted.
                _failed_statuses = frozenset({"failed", "error", "canceled", "cancelled"})
                if target_ev is not None:
                    attempts = target_ev.get("attempts")
                    if isinstance(attempts, list) and attempts:
                        statuses = [str(a.get("status") or "").strip().lower() for a in attempts]
                        if not all(st in _failed_statuses for st in statuses):
                            self.set_status(400)
                            self.write({
                                "ok": False,
                                "error": "bad_request",
                                "detail": "Only failed or canceled turns without a succeeded answer can be deleted.",
                            })
                            return
                    else:
                        st = str(target_ev.get("status") or "").strip().lower()
                        if st not in _failed_statuses:
                            self.set_status(400)
                            self.write({
                                "ok": False,
                                "error": "bad_request",
                                "detail": "Only failed or canceled turns without a succeeded answer can be deleted.",
                            })
                            return
                elif turn_state is not None:
                    job = await self._run(engine.get_job, turn_state.attempt_id)
                    if job is not None and str(job.status).lower() not in _failed_statuses:
                        self.set_status(400)
                        self.write({
                            "ok": False,
                            "error": "bad_request",
                            "detail": "Only failed or canceled turns without a succeeded answer can be deleted.",
                        })
                        return
                bundle._sessions[eid] = [
                    ev for ev in events if str(ev.get("turn_id") or ev.get("event_id") or "") != tid
                ]
                bundle._deleted_turns.setdefault(eid, set()).add(tid)
                bundle._excluded_turns.setdefault(eid, set()).discard(tid)
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                removed_ids = [f"{tid}:user", f"{tid}:assistant", tid]
                bundle._emit_engine_event("explain_event_deleted", {"eid": eid, "turn_id": tid})
                bundle._emit_engine_event("explain_stream_refresh", {
                    "eid": eid, "turn_id": tid, "reason": "delete_failed",
                })
                self.write({
                    "ok": True,
                    "eid": eid,
                    "turn_id": tid,
                    "deleted": True,
                    "event_ids": removed_ids,
                    "deleted_ids": removed_ids,
                })

        class _TurnRetryHandler(context.base_handler):
            """Legacy single-turn retry with the original (same_params) or current model settings."""

            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                body = self._json()
                if not isinstance(body, dict):
                    self.set_status(400)
                    self.finish({"ok": False, "error": "bad_request", "detail": "json object required"})
                    return
                eid = str(body.get("eid") or "main").strip() or "main"
                tid = _normalize_turn_id(str(body.get("turn_id") or body.get("event_id") or ""))
                mode = str(body.get("mode") or "same_params").strip()
                if not tid or not EID_RE.fullmatch(eid) or mode not in ("same_params", "with_current_model"):
                    self.set_status(400)
                    self.finish({"ok": False, "error": "bad_request", "detail": "turn_id and a valid mode required"})
                    return
                record = next((ev for ev in bundle._sessions.get(eid, []) if ev.get("turn_id") == tid), None)
                if record is None or tid in bundle._deleted_turns.get(eid, set()):
                    self.set_status(404)
                    self.finish({"ok": False, "error": "not_found"})
                    return
                if any(entry[1] == eid for entry in bundle._running.values()):
                    self.set_status(409)
                    self.finish({"ok": False, "error": "busy", "detail": "A turn is already running in this stream."})
                    return
                if mode == "same_params":
                    raw_alias = str(record.get("model_alias") or bundle._ui_config["model_alias"]).strip().lower()
                    model_alias = ROUTE_ALIASES.get(raw_alias, raw_alias)
                    effort = str(record.get("effort") or bundle._ui_config["main_effort"])
                else:
                    raw_alias = str(body.get("model_alias") or bundle._ui_config["model_alias"]).strip().lower()
                    model_alias = ROUTE_ALIASES.get(raw_alias, raw_alias)
                    effort = str(body.get("effort") or bundle._ui_config["main_effort"])
                if effort not in NATIVE_EFFORT_LEVELS or model_alias not in ("fable", "opus", "sonnet", "haiku"):
                    self.set_status(400)
                    self.finish({"ok": False, "error": "bad_request", "detail": "unsupported model or effort"})
                    return

                snap_stored = record.get("request_snapshot") if isinstance(record.get("request_snapshot"), dict) else {}
                saved_images = record.get("images") or snap_stored.get("asset_refs") or []
                try:
                    image_blocks = await asyncio.to_thread(bundle._load_saved_images, list(saved_images))
                except FileNotFoundError as exc:
                    self.set_status(409)
                    self.finish({"ok": False, "error": "missing_asset", "detail": str(exc)})
                    return

                prev_info = snap_stored.get("preview") if isinstance(snap_stored.get("preview"), dict) else {}
                prev_rel = str(prev_info.get("ref") or "").strip()
                req_dict: dict[str, Any] = {
                    key: snap_stored.get(key, record.get(key) or "") for key in (
                        "question", "source_sid", "source_agent_id", "turn_uuid", "quoted_claim",
                        "selected_text", "peer_quote", "source_label",
                    )
                }
                raw_ctx_refs = snap_stored.get("context_refs") if snap_stored.get("context_refs") else None
                cand_specified = bool(prev_info.get("candidate_sid_specified"))
                if prev_rel:
                    req_dict["preview_ref"] = {"kind": "workspace_file", "rel_path": prev_rel}
                    if prev_info.get("candidate_sid"):
                        req_dict["preview_candidate_sid"] = str(prev_info["candidate_sid"])
                try:
                    clean_context_refs = await self._run(bundle._validate_context_refs, raw_ctx_refs)
                    req_dict["context_refs"] = clean_context_refs
                    req = AskRequest.model_validate(req_dict)
                    preview_header, candidate_sid = await self._run(
                        lambda: bundle._preview_section(req, candidate_sid_specified=cand_specified)
                    )
                except (ValidationError, ValueError) as exc:
                    self.set_status(400)
                    self.finish({"ok": False, "error": "bad_request", "detail": str(exc)})
                    return

                def _retry():
                    try:
                        return engine.start_retry_job(tid)
                    except LookupError as exc:
                        raise FileNotFoundError(str(exc)) from exc

                job = await self._run(_retry)
                bundle._open_attempt(record, job, model_alias=model_alias, effort=effort)

                def _build_retry_prompt(*, include_prior: bool) -> str | list[dict[str, Any]]:
                    text = bundle._build_native_prompt(
                        eid, req, before_turn=tid, preview_header=preview_header, include_prior=include_prior,
                    )
                    return [{"type": "text", "text": text}, *image_blocks] if image_blocks else text

                source_sid = str(record.get("source_sid") or "")
                allowed = {sid for sid in (source_sid, candidate_sid) if sid}
                allowed.update(
                    str(r["sid"]) for r in clean_context_refs if r.get("kind") == "session" and r.get("sid")
                )
                snapshot = bundle._job_snapshot(job, eid=eid, kind="retry", source_sid=source_sid, status="running")
                bundle._emit_engine_event("explain_job", snapshot)
                task = bundle._start_attempt_task(bundle._run_attempt(
                    eid=eid, turn_id=tid, job=job, kind="retry", prompt_builder=_build_retry_prompt,
                    allowed_sids=frozenset(allowed), event_record=record,
                    model_alias=model_alias, effort=effort, source_sid=source_sid,
                ), job, eid)
                if body.get("background", True) is True:
                    self.finish({"ok": True, "job": snapshot})
                    return
                try:
                    outcome = await asyncio.shield(task)
                except asyncio.CancelledError:
                    outcome = {"ok": False, "eid": eid, "turn_id": tid, "error": "Canceled by user.",
                               "job": bundle._job_snapshot(job, eid=eid, kind="retry", status="canceled")}
                self.finish(outcome)

        class _TurnAttemptHandler(context.base_handler):
            async def post(self) -> None:
                body = self._json()
                if not isinstance(body, dict):
                    raise web.HTTPError(400)
                tid = str(body.get("turn_id") or "").strip()
                attempt_id = str(body.get("attempt_id") or "").strip()
                expected_rev = body.get("expected_rev")
                version = body.get("version")
                if not tid:
                    raise web.HTTPError(400)

                def _switch():
                    current = engine.get_turn_state(tid)
                    if current is None:
                        raise FileNotFoundError("Unknown explanation turn.")
                    target_attempt = attempt_id
                    if not target_attempt:
                        if type(version) is not int or version < 1:
                            raise ValueError("attempt_id or positive integer version required.")
                        jobs = engine.list_turn_attempts(tid)
                        match = next((j for j in jobs if j.generation == version), None)
                        if match is None:
                            raise FileNotFoundError("Unknown attempt version.")
                        target_attempt = match.attempt_id
                    rev = expected_rev if type(expected_rev) is int else current.rev
                    state = engine.switch_attempt(tid, target_attempt, expected_rev=rev)
                    return state, current

                state, current = await self._run(_switch)
                if state is None:
                    self.set_status(409)
                    self.write({"ok": False, "switched": False, "current": asdict(current)})
                    return
                eid = str(body.get("eid") or "main").strip() or "main"
                record = next((ev for ev in bundle._sessions.get(eid, []) if ev.get("turn_id") == tid), None)
                if record is not None:
                    record["active_attempt_id"] = state.attempt_id
                    active = next((a for a in record.get("attempts") or [] if a.get("attempt_id") == state.attempt_id), None)
                    if active is not None:
                        record["answer"] = blocks_plain_text(active.get("blocks") or [])
                    bundle._mark_runtime_dirty(eid)
                    await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                bundle._emit_engine_event("explain_stream_refresh", {"eid": eid, "turn_id": tid, "reason": "attempt_switched"})
                self.write({"ok": True, "switched": True, "state": asdict(state)})

        class _JobSingularHandler(context.base_handler):
            async def get(self) -> None:
                self.set_header("Cache-Control", "no-store")
                job_id = self.get_query_argument("job_id", None) or self.get_query_argument("attempt_id", None)
                eid_filter = self.get_query_argument("eid", "").strip()
                sid_filter = self.get_query_argument("sid", "").strip()
                if job_id is not None:
                    job = await self._run(engine.get_job, job_id)
                    if job is None:
                        raise web.HTTPError(404)
                    self.write({"job": bundle._enrich_job(job)})
                    return
                jobs = await self._run(lambda: engine.list_recent_jobs(limit=200))
                enriched = [bundle._enrich_job(job) for job in jobs]
                if eid_filter:
                    enriched = [j for j in enriched if j.get("eid") == eid_filter]
                if sid_filter:
                    enriched = [j for j in enriched if j.get("sid") == sid_filter]
                self.write({"jobs": enriched})

        class _JobCancelSingularHandler(context.base_handler):
            """Legacy job cancel: interrupt the running turn; finished jobs return their snapshot."""

            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                body = self._json()
                attempt_id = str((body or {}).get("job_id") or (body or {}).get("attempt_id") or "").strip() \
                    if isinstance(body, dict) else ""
                if not attempt_id:
                    self.set_status(400)
                    self.finish({"ok": False, "error": "bad_request", "detail": "job_id required"})
                    return
                existing = await self._run(engine.get_job, attempt_id)
                if existing is None:
                    self.set_status(404)
                    self.finish({"ok": False, "error": "not_found"})
                    return
                eid = bundle._running.get(attempt_id, (None, "main", 0))[1]
                if await bundle.cancel_attempt(attempt_id):
                    snap = bundle._job_snapshot(existing, eid=eid, kind="ask", status="canceled")
                    snap["stage"] = "canceling"
                    self.finish({"ok": True, "canceled": True, "job": snap})
                    return
                if existing.status == "running":
                    job = await self._run(engine.cancel_job, attempt_id, existing.generation)
                    if job is not None:
                        self.finish({"ok": True, "canceled": True,
                                     "job": bundle._job_snapshot(job, eid=eid, kind="ask")})
                        return
                self.finish({"ok": True, "canceled": False, "job": bundle._job_snapshot(existing, eid=eid, kind="ask")})

        class _StopTaskHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _StopTaskRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if not req.task_id.strip():
                    raise web.HTTPError(400)
                stopped = False
                for rt in bundle._all_runtimes():
                    if await rt.stop_task(req.task_id):
                        stopped = True
                        break
                self.write({"ok": stopped, "task_id": req.task_id.strip()})

        class _LoopbackControlHandler(context.base_handler):
            """Loopback-only control route: rejects proxy/browser headers, non-loopback Host, and big bodies."""

            _body_limit = _LOOPBACK_BODY_LIMIT

            def prepare(self) -> None:
                if not _is_direct_loopback_request(self):
                    raise web.HTTPError(403)
                config = self.settings["workspace_config"]
                auth = self.settings["workspace_auth"]
                if config.require_password and not auth.verify_cookie_value(self.get_cookie(auth.cookie_name)):
                    raise web.HTTPError(401)
                self._prepare_body_buffer()

        class _RecycleHandler(_LoopbackControlHandler):

            async def post(self) -> None:
                wait_seconds = 30.0
                if self._body:
                    body = self._json()
                    if not isinstance(body, dict):
                        raise web.HTTPError(400)
                    raw_wait = body.get("wait_seconds")
                    if raw_wait is not None:
                        if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(raw_wait) or raw_wait < 0:
                            raise web.HTTPError(400)
                        wait_seconds = min(float(raw_wait), 120.0)
                self.set_header("Cache-Control", "no-store")
                runtimes = bundle._all_runtimes()
                if not runtimes:
                    self.write({"ok": True, "recycled_count": 0, "runtimes": [], "recycled": False})
                    return
                results = [await rt.recycle(wait_seconds=wait_seconds) for rt in runtimes]
                recycled_count = sum(1 for item in results if item.get("recycled"))
                primary = results[0]
                self.write({
                    "ok": True,
                    "recycled_count": recycled_count,
                    "runtimes": results,
                    **primary,
                    "recycled": recycled_count > 0,
                })

        class _HandoffAttestHandler(_LoopbackControlHandler):
            async def post(self) -> None:
                secret = bundle._attest_secret or self.settings["workspace_config"].cookie_secret
                ts_header = (self.request.headers.get("X-Concept-Hook-Ts") or "").strip()
                sig_header = (self.request.headers.get("X-Concept-Hook-Sig") or "").strip().lower()
                raw_body = bytes(self._body)
                if not (ts_header.isascii() and ts_header.isdigit() and len(ts_header) <= 12) or not (
                    len(sig_header) == 64 and all(c in "0123456789abcdef" for c in sig_header)
                ):
                    self.set_status(403)
                    self.write(_concept_result("unverified", "hook_signature_invalid"))
                    return
                ts_val = int(ts_header)
                if abs(time.time() - ts_val) > _ATTEST_MAX_SKEW_S:
                    self.set_status(403)
                    self.write(_concept_result("unverified", "hook_signature_invalid"))
                    return
                expected_sig = _compute_attest_signature(secret, ts_header, raw_body)
                if not sig_header or not hmac.compare_digest(expected_sig, sig_header):
                    self.set_status(403)
                    self.write(_concept_result("unverified", "hook_signature_invalid"))
                    return
                replay_key = sha256_hex((ts_header + ":" + sig_header).encode("utf-8"))
                recorded = bundle._evidence.record(
                    _ATTEST_REPLAY_PARTITION, replay_key, True, ttl_seconds=_ATTEST_MAX_SKEW_S * 2
                )
                if not recorded:
                    self.set_status(403)
                    self.write(_concept_result("unverified", "hook_envelope_replayed"))
                    return
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except (UnicodeError, ValueError):
                    body = None
                if not isinstance(body, dict) or set(body) != _CONCEPT_HOOK_FIELDS or not all(
                    isinstance(body[k], str) and body[k] for k in _CONCEPT_HOOK_FIELDS
                ):
                    self.set_status(400)
                    self.write(_concept_result("unverified", "hook_body_invalid"))
                    return
                if body["hook_event_name"] != "PreToolUse" or body["tool_name"] != _CONCEPT_HOOK_TOOL:
                    self.set_status(400)
                    self.write(_concept_result("unverified", "hook_event_mismatch"))
                    return
                if not bundle._ui_config.get("concept_auto_handoff"):
                    self.write(_concept_result("disabled", "auto_handoff_disabled"))
                    return
                locator = getattr(transcript_port, "locator", None)
                if transcript_port is None or locator is None:
                    self.write(_concept_result("unverified", "transcript_unavailable"))
                    return
                session_id = body["session_id"]
                expected = locator.find_session_file(session_id)
                claimed = os.path.realpath(body["transcript_path"])
                if expected is None or os.path.realpath(expected) != claimed:
                    self.write(_concept_result("unverified", "transcript_invalid_path"))
                    return
                attribution = None
                for _ in range(_CONCEPT_ATTEST_POLLS):
                    attribution = await self._run(lambda: locate_tool_use_prompt(
                        claimed, body["tool_use_id"], session_id=session_id, prompt_id=body["prompt_id"],
                        tool_name=_CONCEPT_HOOK_TOOL,
                    ))
                    if attribution is not None:
                        break
                    await asyncio.sleep(_CONCEPT_ATTEST_POLL_S)
                if attribution is None:
                    self.write(_concept_result("unverified", "tool_use_not_found"))
                    return
                ticket = await self._run(
                    handoff.authorize_from_transcript, transcript_port, session_id, attribution.turn_uuid,
                    attribution.prompt.strip(),
                )
                if ticket is None:
                    self.write(_concept_result("unverified", "transcript_witness_unverified"))
                    return
                bundle._store_attest_ticket(ticket)
                bundle._attest_prior[ticket.ticket_id] = attribution.prior_context
                bundle._attest_bindings[ticket.ticket_id] = {
                    "session_id": session_id,
                    "transcript_path": claimed,
                    "tool_use_id": body["tool_use_id"],
                    "prompt_id": body["prompt_id"],
                    "turn_uuid": attribution.turn_uuid,
                    "prompt_hash": sha256_hex(attribution.prompt.strip().encode("utf-8")),
                }
                while len(bundle._attest_prior) > _ATTEST_TICKET_MAX:
                    oldest_tid = next(iter(bundle._attest_prior))
                    bundle._attest_prior.pop(oldest_tid, None)
                    bundle._attest_bindings.pop(oldest_tid, None)
                self.write({**_concept_result("attested", "ticket_minted"), "ok": True, "ticket": ticket.ticket_id})

        class _HandoffConceptHandler(_LoopbackControlHandler):
            """ConceptExplain submit: ``{"handoff_ticket"}`` only; the host starts the explain turn itself."""

            async def post(self) -> None:
                body = self._json()
                if not isinstance(body, dict) or set(body) != {"handoff_ticket"} or not isinstance(
                    body.get("handoff_ticket"), str
                ) or not body["handoff_ticket"].strip():
                    self.set_status(400)
                    self.write(_concept_result("unverified", "invalid_request"))
                    return
                if not bundle._ui_config.get("concept_auto_handoff"):
                    self.write(_concept_result("disabled", "auto_handoff_disabled"))
                    return
                raw_ticket = body["handoff_ticket"].strip()
                ticket = bundle._pop_attest_ticket(raw_ticket)
                prior_context = bundle._attest_prior.pop(raw_ticket, "")
                binding = bundle._attest_bindings.pop(raw_ticket, None)
                if ticket is None or binding is None:
                    self.write(_concept_result("unverified", "ticket_invalid"))
                    return
                recheck = await self._run(lambda: locate_tool_use_prompt(
                    binding["transcript_path"], binding["tool_use_id"],
                    session_id=binding["session_id"], prompt_id=binding["prompt_id"],
                    tool_name=_CONCEPT_HOOK_TOOL,
                ))
                if (
                    recheck is None
                    or recheck.turn_uuid != binding["turn_uuid"]
                    or sha256_hex(recheck.prompt.strip().encode("utf-8")) != binding["prompt_hash"]
                ):
                    self.write(_concept_result("unverified", "binding_mismatch"))
                    return
                turns = await self._run(lambda: transcript_port.get_turns(
                    ticket.witness.session_id, turn_id=ticket.witness.turn_id, limit=2,
                ))
                if len(turns) != 1 or not turns[0].verified:
                    self.write(_concept_result("unverified", "transcript_witness_unverified"))
                    return
                if len(turns[0].text.strip()) > MAX_PROMPT_CHARS:
                    self.write(_concept_result("rejected", "prompt_too_long"))
                    return
                if bundle._concept_classifier is None:
                    self.write(_concept_result("classifier_error", "classifier_unavailable"))
                    return
                outcome, verdict = await self._run(lambda: bundle._concept_classifier.classify(
                    turns[0].text.strip(), prior_context=prior_context,
                ))
                if outcome != "ok":
                    self.write(_concept_result("classifier_error", str(verdict)))
                    return
                if not verdict.accepted:
                    self.write(_concept_result("rejected", verdict.reason))
                    return
                decision = await self._run(handoff.consume_for_dispatch, ticket.ticket_id, ticket.witness)
                if not decision.allowed:
                    status = "duplicate" if decision.reason == "duplicate" else "unverified"
                    self.write(_concept_result(status, decision.reason if decision.reason.isidentifier() else "ticket_invalid"))
                    return
                job = await self._run(engine.start_job, f"concept-{uuid4().hex[:10]}")
                question = turns[0].text.strip()
                source_sid = ticket.witness.session_id
                event_record: dict[str, Any] = {
                    "event_id": job.turn_id, "turn_id": job.turn_id, "attempt_id": job.attempt_id,
                    "question": question, "answer": "", "status": "running", "source_sid": source_sid,
                    "turn_uuid": ticket.witness.turn_id, "trigger_source": "concept_auto",
                    "model_alias": bundle._ui_config["model_alias"], "effort": bundle._ui_config["main_effort"],
                    "created_at": time.time(),
                    "seq": len(bundle._sessions.get("main", [])) + 1,
                    "request_snapshot": {
                        "mode": "auto_concept", "trigger_source": "concept_auto", "question": question,
                        "source_sid": source_sid, "turn_uuid": ticket.witness.turn_id,
                        "model_alias": bundle._ui_config["model_alias"], "effort": bundle._ui_config["main_effort"],
                    },
                }
                bundle._open_attempt(event_record, job, model_alias=bundle._ui_config["model_alias"],
                                     effort=bundle._ui_config["main_effort"])
                bundle._sessions.setdefault("main", []).append(event_record)
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                req = AskRequest.model_validate({
                    "question": question, "source_sid": source_sid,
                    "turn_uuid": ticket.witness.turn_id,
                    "prior_context": prior_context or recheck.prior_context,
                })
                bundle._start_attempt_task(bundle._run_attempt(
                    eid="main", turn_id=job.turn_id, job=job, kind="ask",
                    prompt_builder=lambda *, include_prior: bundle._build_native_prompt(
                        "main", req, before_turn=job.turn_id, include_prior=include_prior,
                    ),
                    allowed_sids=frozenset({source_sid}),
                    event_record=event_record, model_alias=bundle._ui_config["model_alias"],
                    effort=bundle._ui_config["main_effort"], source_sid=source_sid,
                ), job, "main")
                bundle._emit_engine_event("explain_handoff", {"code": "accepted", "turn_id": job.turn_id})
                self.write({**_concept_result("accepted", "handed_off"), "job_id": job.attempt_id})

        class _NotePreviewHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _NotePreviewRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if req.rel_path is None and req.content is None and req.event_id.strip() not in bundle._note_drafts:
                    try:
                        preview = await asyncio.to_thread(bundle._note_preview_from_turn, req.eid.strip() or "main",
                                                          req.event_id.strip())
                    except ValueError as exc:
                        self.set_status(400)
                        self.write({"error": "bad_request", "detail": str(exc)})
                        return
                    self.set_header("Cache-Control", "no-store")
                    self.write(preview)
                    return
                event_id = req.event_id.strip() or f"draft-{uuid4().hex[:8]}"
                if req.rel_path is not None:
                    try:
                        _validate_note_draft_rel_path(req.rel_path)
                    except ValueError:
                        raise web.HTTPError(400) from None
                if req.rel_path and req.content is not None:
                    try:
                        record = bundle._stage_note_draft(
                            event_id, rel_path=req.rel_path, content=req.content, eid=req.eid, title=req.title or ""
                        )
                    except ValueError:
                        raise web.HTTPError(400) from None
                    await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                else:
                    live = bundle._note_drafts.get(event_id)
                    if live is None:
                        raise web.HTTPError(404)
                    record = json.loads(json.dumps(live))
                active = next(
                    (v for v in record["versions"] if v["version"] == record["active_version"]),
                    record["versions"][-1],
                )
                self.write({"ok": True, "draft": record, "active": active})

        class _NoteApproveHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _NoteApproveRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                if not req.rel_path.strip() or not req.content.strip():
                    raise web.HTTPError(400)
                if bundle._knowledge_vault is None:
                    self.set_status(503)
                    self.finish({"ok": False, "error": "knowledge_vault_unconfigured"})
                    return

                try:
                    _validate_note_draft_rel_path(req.rel_path)
                except ValueError:
                    raise web.HTTPError(400) from None
                vault = bundle._knowledge_vault

                def _approve():
                    # Copy referenced ![[Assets/...]] session/transcript images into Vault/Assets/ (legacy server.py:16974)
                    save_asset = getattr(bundle._knowledge_services, "save_vault_asset", None)
                    if callable(save_asset):
                        for ref_name in re.findall(r"!\[\[Assets/([^\]|]+)\]\]", req.content):
                            clean_ref = os.path.basename(ref_name.strip())
                            if not clean_ref:
                                continue
                            raw_img: bytes | None = None
                            if bundle._asset_root is not None:
                                cand = bundle._asset_root / clean_ref
                                if cand.is_file():
                                    raw_img = cand.read_bytes()
                            if raw_img is None and transcript_port is not None:
                                try:
                                    raw_img = transcript_port.read_asset(clean_ref)
                                except (OSError, ValueError):
                                    raw_img = None
                            if raw_img is not None:
                                try:
                                    save_asset(clean_ref, raw_img)
                                except ValueError:
                                    pass

                    expected = req.expected_digest
                    use_if_absent = bool(req.if_absent) if req.if_absent is not None else False
                    if expected is None and req.if_absent is None:
                        existing_note = vault.get_note(req.rel_path)
                        if existing_note is None:
                            use_if_absent = True
                        else:
                            expected = sha256_hex(existing_note.content.encode("utf-8"))
                            use_if_absent = False
                    elif expected is not None:
                        use_if_absent = False
                    try:
                        receipt = vault.write_note(
                            req.rel_path,
                            req.content,
                            approved_write=True,
                            expected_digest=expected,
                            if_absent=use_if_absent,
                        )
                    except DigestMismatchError as exc:
                        raise FileExistsError(str(exc)) from exc
                    vault.sync_from_vault()
                    recorder = getattr(bundle._knowledge_services, "record_note_approved", None)
                    if callable(recorder):
                        recorder(
                            req.rel_path, req.content, mastery_concept=req.mastery_concept,
                            mastery_level=req.mastery_level, domain=req.domain,
                        )
                    return receipt

                receipt = await self._run(_approve)
                live_draft = bundle._note_drafts.get(req.event_id.strip()) if req.event_id.strip() else None
                draft = None
                if live_draft is not None:
                    live_draft["approved_rel"] = req.rel_path
                    live_draft["dismissed"] = False
                    draft = json.loads(json.dumps(live_draft))
                    await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                bundle._emit_engine_event("explain_note_approved", {"eid": req.eid, "rel_path": req.rel_path})
                response: dict[str, Any] = {
                    "ok": True,
                    "note": {"rel_path": req.rel_path},
                    "receipt": receipt.model_dump(exclude={"path"}),
                    "draft": draft,
                }
                if live_draft is not None:
                    response.update(bundle._note_update(req.eid.strip() or "main", live_draft))
                self.write(response)

        class _NoteDismissOrVersionHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _NoteDismissOrVersionRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                draft = bundle._note_drafts.get(req.event_id.strip())
                if draft is None:
                    raise web.HTTPError(404)
                is_version_route = self.request.path.rstrip("/").endswith("/version")
                if is_version_route:
                    if req.version is None:
                        raise web.HTTPError(400)
                    if not any(v["version"] == req.version for v in draft["versions"]):
                        raise web.HTTPError(404)
                    draft["active_version"] = req.version
                    draft["dismissed"] = False
                else:
                    draft["dismissed"] = True if req.dismissed is None else req.dismissed
                draft["updated_at"] = time.time()
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                bundle._emit_engine_event("explain_note_updated", {"eid": req.eid, "event_id": req.event_id})
                self.write({"ok": True, "draft": draft, **bundle._note_update(req.eid.strip() or "main", draft)})

        class _RemediateHandler(context.base_handler):
            """Send a user-confirmed remediation draft to its recorded source session (action=send only)."""

            async def post(self) -> None:
                self.set_header("Cache-Control", "no-store")
                try:
                    req = _RemediateRequest.model_validate(self._json())
                except ValidationError:
                    self.set_status(400)
                    self.finish({"error": "bad_request", "detail": "invalid request"})
                    return

                def _reject(detail: str, status: int = 400) -> None:
                    self.set_status(status)
                    self.finish({"error": "bad_request", "detail": detail})

                if req.action.strip().lower() != "send":
                    _reject("Remediation delivery requires action=send.")
                    return
                draft = bundle._remediation_drafts.get(req.event_id.strip()) if req.event_id.strip() else None
                if draft is None:
                    _reject("Remediation draft not found.")
                    return
                if draft.get("status") in ("sending", "sent") or draft.get("sent"):
                    _reject("This remediation draft was already sent or is being sent.")
                    return
                if draft.get("skipped"):
                    _reject("This remediation draft is marked as not to send; restore it first.")
                    return
                recorded_sid = str(draft.get("target_sid") or "").strip()
                if not recorded_sid:
                    _reject("The remediation draft has no target session.")
                    return
                if req.target_sid is not None and req.target_sid.strip() != recorded_sid:
                    _reject("Delivery must target the session recorded in the draft.")
                    return
                if req.version is not None and req.version != int(draft.get("version") or 1):
                    _reject("Delivery must confirm the draft version.")
                    return
                command = (req.command if req.command is not None else str(draft.get("command") or "")).strip()
                if not command:
                    _reject("The remediation command is empty.")
                    return
                if bundle._remediate_sender is None:
                    self.set_status(503)
                    self.finish({"ok": False, "error": "remediation_delivery_unavailable"})
                    return
                eid = (req.eid or "main").strip() or "main"
                notice = (
                    f"[User-confirmed remediation | explain_id:{eid}]\n"
                    "The user reviewed and approved the following remediation request. "
                    "Handle it within scope and report the verification results:\n\n"
                    f"{command}"
                )
                expected = None
                if type(draft.get("expected_pid")) is int and draft.get("expected_proc_start"):
                    expected = (draft["expected_pid"], draft["expected_proc_start"])
                dispatch_payload = {
                    "eid": eid, "event_id": req.event_id, "command": command, "target_sid": recorded_sid,
                    "notice": notice, "expected_identity": expected,
                }
                draft["status"] = "sending"
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                sender = bundle._remediate_sender
                try:
                    if inspect.iscoroutinefunction(sender):
                        result = await sender(dispatch_payload)
                    else:
                        result = await self._run(sender, dispatch_payload)
                except Exception as exc:
                    result = {"ok": False, "status": "deliver_failed", "detail": f"{type(exc).__name__}: {exc}"[:200]}
                if not isinstance(result, Mapping):
                    result = {"ok": False, "status": "deliver_failed", "detail": "invalid sender result"}
                delivered = result.get("ok") is True
                draft["status"] = "sent" if delivered else "failed"
                draft["sent"] = delivered
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                bundle._emit_engine_event("explain_stream_refresh", {"eid": eid, "reason": "remediation_sent"})
                self.finish({"ok": delivered, "status": draft["status"], "result": dict(result)})

        class _RemediateFoldHandler(context.base_handler):
            async def post(self) -> None:
                try:
                    req = _RemediateFoldRequest.model_validate(self._json())
                except ValidationError:
                    raise web.HTTPError(400) from None
                action = req.action.strip().lower()
                if action == "version":
                    self.set_status(400)
                    self.write({"ok": False, "error": "version_unsupported"})
                    return
                if action not in ("skip", "unskip", "save"):
                    raise web.HTTPError(400)
                draft = bundle._remediation_drafts.get(req.event_id.strip())
                if draft is None:
                    raise web.HTTPError(404)
                if action == "skip":
                    draft["skipped"] = True
                elif action == "unskip":
                    draft["skipped"] = False
                elif action == "save":
                    if req.command is None:
                        raise web.HTTPError(400)
                    draft["command"] = req.command
                draft["updated_at"] = time.time()
                await self._run(bundle._write_state_bytes, bundle._state_payload_bytes())
                eid = req.eid.strip() or "main"
                bundle._emit_engine_event("explain_stream_refresh", {"eid": eid, "reason": "remediation_fold"})
                self.set_header("Cache-Control", "no-store")
                self.write({"ok": True, "meta": bundle._stream_meta(eid), "proposal": remediation_proposal(draft)})

        class _AssetHandler(context.base_handler):
            async def get(self, rel_path: str) -> None:
                if bundle._asset_fd is None:
                    raise web.HTTPError(404)
                if not rel_path or "\x00" in rel_path or _is_sensitive_path(rel_path):
                    raise web.HTTPError(404)
                data = await self._run(read_scoped_asset, bundle._asset_fd, rel_path)
                _apply_asset_headers(self, rel_path)
                self.write(data)

        class _ExplainWatchSocket(websocket.WebSocketHandler, context.base_handler):
            """Authenticated WebSocket watch mirroring /api/explain/watch (Origin -> 4403, auth -> 4401)."""

            _ws_reject: tuple[int, str] | None = None
            _subscription = None
            _pump: asyncio.Task[None] | None = None

            def prepare(self) -> None:
                self._ws_reject = None
                try:
                    origin_ok = check_ws_origin(
                        self.request.headers, self.settings["workspace_ingress"].allowed_origins
                    ).allowed
                except ValueError:
                    origin_ok = False
                if not origin_ok:
                    self._ws_reject = (4403, "forbidden_origin")
                    return
                config = self.settings["workspace_config"]
                auth = self.settings["workspace_auth"]
                if config.require_password and not auth.verify_cookie_value(self.get_cookie(auth.cookie_name)):
                    self._ws_reject = (4401, "unauthorized")

            def check_origin(self, origin: str) -> bool:
                return True

            def open(self) -> None:
                if self._ws_reject is not None:
                    self.close(*self._ws_reject)
                    return
                raw_after = self.get_query_argument("after", None)
                after_epoch = self.get_query_argument("epoch", None)
                after: int | None = None
                if raw_after is not None:
                    try:
                        after = int(raw_after)
                    except ValueError:
                        self.close(4400, "invalid_after")
                        return
                self._subscription = engine.subscribe(after_seq=after, after_epoch=after_epoch)
                self._pump = asyncio.create_task(self._run_pump())

            async def _run_pump(self) -> None:
                sub = self._subscription
                if sub is None:
                    return
                initial_sent = False
                try:
                    while True:
                        try:
                            # First frame is watch_sync (or replay/resync); idle waits only produce keepalives.
                            ev = await sub.get(timeout=bundle._ws_keepalive_s)
                        except TimeoutError:
                            await self.write_message(json.dumps({"type": "ping"}))
                            continue
                        data_dict = dict(ev.data) if isinstance(ev.data, Mapping) else {}
                        if ev.event == "watch_sync":
                            frame: dict[str, Any] = {
                                **data_dict,
                                "seq": ev.seq,
                                "event": ev.event,
                                "type": "explain_stream_refresh",
                                "reason": "watch_sync",
                            }
                        else:
                            frame = {
                                **data_dict,
                                "seq": ev.seq,
                                "event": ev.event,
                                "type": ev.event,
                            }
                        await self.write_message(json.dumps(frame, ensure_ascii=False))
                        if not initial_sent:
                            initial_sent = True
                            jobs = await asyncio.to_thread(lambda: engine.list_recent_jobs(limit=200))
                            for job in jobs:
                                j_snap = bundle._enrich_job(job)
                                await self.write_message(json.dumps({"type": "explain_job", **j_snap}, ensure_ascii=False))
                            for rt in bundle._all_runtimes():
                                snap = rt.status_snapshot()
                                await self.write_message(json.dumps({
                                    "type": "explain_runtime_status",
                                    "eid": snap.get("eid", "main"),
                                    "status": snap,
                                }, ensure_ascii=False))
                except (StopAsyncIteration, asyncio.CancelledError, websocket.WebSocketClosedError):
                    return
                finally:
                    sub.close()

            def on_close(self) -> None:
                if self._subscription is not None:
                    self._subscription.close()
                    self._subscription = None
                if self._pump is not None and not self._pump.done():
                    self._pump.cancel()

        return (
            # Existing Wave 5/6 routes (100% preserved, with optional trailing /?)
            (r"/api/explain/jobs/?", _JobsHandler),
            (r"/api/explain/jobs/cancel/?", _CancelHandler),
            (r"/api/explain/jobs/retry/?", _RetryHandler),
            (r"/api/explain/attempts/switch/?", _SwitchHandler),
            (r"/api/explain/handoff/?", _HandoffHandler),
            (r"/api/explain/watch/?", _WatchHandler),
            (r"/api/explain/lean/?", _LeanHandler),
            (r"/api/lean/verify/?", _LeanVerifyHandler),
            # Wave 7b-1 full live-parity routes
            (r"/api/explain/config/?", _ConfigHandler),
            (r"/api/explain/session/?", _SessionHandler),
            (r"/api/explain/ask/?", _AskHandler),
            (r"/api/explain/context-picker/?", _ContextPickerHandler),
            (r"/api/explain/preview/resolve/?", _PreviewResolveHandler),
            (r"/api/explain/event/context/?", _EventContextHandler),
            (r"/api/explain/event/delete/?", _EventDeleteHandler),
            (r"/api/explain/turn/retry/?", _TurnRetryHandler),
            (r"/api/explain/turn/attempt/?", _TurnAttemptHandler),
            (r"/api/explain/job/?", _JobSingularHandler),
            (r"/api/explain/job/cancel/?", _JobCancelSingularHandler),
            (r"/api/explain/runtime/stop-task/?", _StopTaskHandler),
            (r"/api/explain/runtime/recycle/?", _RecycleHandler),
            (r"/api/explain/handoff/attest/?", _HandoffAttestHandler),
            (r"/api/explain/handoff/concept/?", _HandoffConceptHandler),
            (r"/api/explain/note/preview/?", _NotePreviewHandler),
            (r"/api/explain/note/approve/?", _NoteApproveHandler),
            (r"/api/explain/note/dismiss/?", _NoteDismissOrVersionHandler),
            (r"/api/explain/note/version/?", _NoteDismissOrVersionHandler),
            (r"/api/explain/remediate/?", _RemediateHandler),
            (r"/api/explain/remediate/fold/?", _RemediateFoldHandler),
            (r"/api/explain/asset/(.+)", _AssetHandler),
            (r"/ws/explain/?", _ExplainWatchSocket),
        )

    def close(self) -> None:
        """Close owned engine, asset root FD, live runtime child process, and pending background tasks."""
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        for rt in self._all_runtimes():
            rt.close_sync()
        if self._owns_snippet and self._snippet is not None and hasattr(self._snippet, "close"):
            self._snippet.close()
        if self._asset_fd is not None:
            os.close(self._asset_fd)
            self._asset_fd = None
        if self._owns_engine:
            self._engine.close()
        if self._owns_knowledge and self._knowledge_services is not None:
            self._knowledge_services.close()
