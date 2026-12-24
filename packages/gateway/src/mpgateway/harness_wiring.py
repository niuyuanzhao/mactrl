"""Bind ``mpgateway_harness`` to the gateway's ``antigravity/*`` /v1/messages path.

Implements the exact legacy ``harness_wiring.py`` and ``route_shim.py`` harness glue
without global module singletons:
- Coding requests on ``antigravity/*`` Gemini candidates get full tool-algebra,
  prompt-slot, continuation-folding, and anti-429 adaptation under ``DriftGuard``.
- The 5 specialized routes (``im-model``, ``translate``, ``web-search``,
  ``automode-classifier``, ``offload-classifier``) receive Strategy B Antigravity
  profiles while preserving their downstream parser contracts.
- Non-antigravity candidates still get channel-local sanitization (billing-header
  strip and ``claude-api`` CLI opener neutralization) and pass through with
  ``binding=None``.
- ``stream_filter`` wraps ``StreamToolFilter`` behind a byte-level SSE frame
  adapter exposing ``feed_with_status``, ``commit``, ``finish``, and ``abort``.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
from threading import Lock
from typing import Any

from mpcore.watch import SseEvent, SseFramer, SseParser
from mpgateway_harness.cli_codec import CliToolMap, select_cli_profile
from mpgateway_harness import (
    BufferLimits,
    HaltNotice,
    HarnessTranslator,
    StreamToolFilter,
    TurnBinding,
    adapt_specialized_route,
    ensure_antigravity_identity,
    identity as harness_identity,
    resolve_specialized_role,
)
from mpgateway_harness.tool_algebra import (
    _BUILTIN_ALIAS_MAP,
    _NATIVE_DECLARATION_MAP,
    _auto_snake_alias,
)

from .plugins import agy_features_status
from .shaping import is_image_block
from .state import CoalescingJsonWriter

_LOGGER = logging.getLogger(__name__)
VERSION = "harness-wiring-v1"
_MAPPABLE_NATIVE_TOOLS: frozenset[str] = frozenset(_NATIVE_DECLARATION_MAP) | frozenset(_BUILTIN_ALIAS_MAP)
_DEFAULT_STREAM_PENDING_BYTES = 1024 * 1024


@dataclass(frozen=True)
class HarnessBinding:
    """Candidate-local harness binding returned by ``HarnessWiring.adapt_request``."""

    turn: TurnBinding | None
    candidate_id: str
    specialized_role: str | None = None
    fail_closed_reason: str | None = None


def _encode_sse_frame(name: str, obj: Mapping[str, Any]) -> bytes:
    return SseFramer.encode(SseEvent(event=name, data=json.dumps(obj, ensure_ascii=False, separators=(",", ":"))))


class HarnessStreamAdapter:
    """Byte-frame SSE adapter over ``StreamToolFilter`` matching the gateway live-relay contract.

    Exposes ``feed_with_status(frame) -> (frames, err)``, ``commit()``,
    ``finish() -> (frames, err)``, and ``abort()`` while also exposing the underlying
    ``StreamToolFilter`` via ``inner`` for direct event-level inspection or stats.
    """

    def __init__(self, inner: StreamToolFilter, *, max_pending_bytes: int = _DEFAULT_STREAM_PENDING_BYTES) -> None:
        if type(max_pending_bytes) is not int or max_pending_bytes <= 0:
            raise ValueError("max_pending_bytes must be a positive integer")
        self._inner = inner
        self._parser = SseParser(max_frame_bytes=max_pending_bytes)
        self._committed = False
        self._aborted = False
        self._closed = False

    @property
    def inner(self) -> StreamToolFilter:
        """Underlying ``StreamToolFilter`` instance."""
        return self._inner

    def feed_with_status(self, frame: bytes) -> tuple[list[bytes], str | None]:
        """Feed raw Anthropic SSE frame bytes and return ``(translated_frames, error_or_None)``."""
        if self._aborted or self._closed:
            return [], None
        try:
            parsed = self._parser.feed_raw(frame)
        except ValueError as exc:
            self._abort_internal(f"sse_parse_error:{exc}")
            return [], str(exc)

        out: list[bytes] = []
        for event, raw_bytes in parsed:
            if event is None:
                # Comment or keepalive frame: pass through verbatim.
                out.append(raw_bytes)
                continue
            try:
                obj = json.loads(event.data)
            except ValueError:
                out.append(raw_bytes)
                continue
            if not isinstance(obj, dict):
                out.append(raw_bytes)
                continue
            translated = self._inner.feed(event.event, obj)
            for ev_name, ev_obj in translated:
                out.append(_encode_sse_frame(ev_name, ev_obj))
        return out, None

    def commit(self) -> None:
        """Approve visibility commit on the underlying ``CommitGate`` (side effects commit at terminal finish)."""
        if self._aborted:
            return
        self._committed = True
        if self._inner.commit_gate is not None:
            self._inner.approve_commit("stream_committed")

    def finish(self, *, commit: bool | None = None) -> tuple[list[bytes], str | None]:
        """Finalize the stream at EOF, emitting any closing block frames.

        When ``commit`` is explicitly passed (for example ``commit=False`` on premature EOF
        or mid-stream failure), it overrides ``self._committed`` so buffered continuation
        state is not permanently committed on an aborted stream.
        """
        if self._closed:
            return [], None
        self._closed = True
        if self._aborted:
            return [], None
        effective_commit = self._committed if commit is None else bool(commit)
        events = self._inner.finish(commit=effective_commit)
        return [_encode_sse_frame(name, obj) for name, obj in events], None

    def abort(self, reason: str = "aborted") -> None:
        """Discard uncommitted side effects and release all buffered stream state."""
        self._abort_internal(reason)

    def _abort_internal(self, reason: str) -> None:
        if self._aborted:
            return
        self._aborted = True
        self._closed = True
        if self._inner.commit_gate is not None:
            self._inner.abort(reason)
        self._inner._discard_side_effects(reason)


def has_mappable_tools(body: Any) -> bool:
    """True when ``body['tools']`` declares at least one mappable built-in or PascalCase tool."""
    if not isinstance(body, Mapping):
        return False
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        return False
    for tool in tools:
        if (
            isinstance(tool, Mapping)
            and tool.get("type") in (None, "custom")
            and isinstance(tool.get("name"), str)
            and (tool["name"] in _MAPPABLE_NATIVE_TOOLS or _auto_snake_alias(tool["name"]) is not None)
        ):
            return True
    return False


def _trailing_user_messages(body: Any) -> Iterator[Mapping[str, Any]]:
    """Yield the trailing user run newest first, ignoring system/developer notices."""
    messages = body.get("messages") if isinstance(body, Mapping) else None
    if not isinstance(messages, list):
        return
    for message in reversed(messages):
        role = message.get("role") if isinstance(message, Mapping) else None
        if not isinstance(role, str):
            break
        if role in ("system", "developer"):
            continue
        if role != "user":
            break
        yield message


def _trailing_tool_results(body: Any) -> Iterator[Mapping[str, Any]]:
    for message in _trailing_user_messages(body):
        content = message.get("content")
        if isinstance(content, list):
            yield from (block for block in content if isinstance(block, Mapping) and block.get("type") == "tool_result")


def _has_trailing_tool_result(body: Any) -> bool:
    return next(_trailing_tool_results(body), None) is not None


def _candidate_channel(candidate: Any) -> str:
    return str(getattr(candidate, "channel", "") or "").strip().lower()


def _candidate_id(candidate: Any) -> str:
    return str(getattr(candidate, "id", None) or candidate or "")


def _candidate_upstream(candidate: Any) -> str:
    return str(getattr(candidate, "upstream", None) or getattr(candidate, "model", None) or _candidate_id(candidate))


def _uses_antigravity_gemini(candidate: Any) -> bool:
    if hasattr(candidate, "uses_antigravity_gemini"):
        return bool(candidate.uses_antigravity_gemini)
    return _candidate_channel(candidate) == "antigravity" and str(getattr(candidate, "provider", "") or "") == "gemini"


def _document_is_current(getter: Callable[[], Mapping[str, Any] | None]) -> bool:
    """True unless ``getter`` is bound to a HotDocument whose last load was degraded/missing."""
    owner = getattr(getter, "__self__", None)
    status_fn = getattr(owner, "status", None)
    if callable(status_fn):
        st = status_fn()
        if isinstance(st, Mapping):
            return st.get("status") == "current"
    return True



def _messages_have_tool_history(body: Mapping[str, Any]) -> bool:
    """True when message history contains any tool_use/tool_result/tool_calls turns."""
    msgs = body.get("messages")
    return isinstance(msgs, list) and any(
        isinstance(m, Mapping) and (
            m.get("role") == "tool"
            or bool(m.get("tool_calls"))
            or (isinstance(m.get("content"), list) and any(
                isinstance(b, Mapping) and b.get("type") in ("tool_use", "tool_result")
                for b in m["content"]
            ))
        )
        for m in msgs
    )


_FORKED_CODING_SYS_RE = re.compile(
    r"(?:You are Claude Code|You are a Claude agent|You are an agent working with the user toward their goals|^#[ \t]+Harness\b)",
    re.IGNORECASE | re.MULTILINE,
)


def _is_forked_coding_auxiliary(body: Mapping[str, Any]) -> bool:
    """True when an ``auxiliary-fast`` request is forked from a coding session (tools, tool history, or coding prompt)."""
    if not isinstance(body, Mapping):
        return False
    if isinstance(body.get("tools"), list) and bool(body["tools"]):
        return True
    if _messages_have_tool_history(body):
        return True
    sys_val = body.get("system")
    if isinstance(sys_val, str) and _FORKED_CODING_SYS_RE.search(sys_val):
        return True
    if isinstance(sys_val, list):
        for blk in sys_val:
            if isinstance(blk, Mapping) and isinstance(blk.get("text"), str) and _FORKED_CODING_SYS_RE.search(blk["text"]):
                return True
    return False


def _is_readonly_auxiliary_fast_path(body: Mapping[str, Any], *, route_name: str = "") -> bool:
    """True when this request is a recognized read-only auxiliary fast-path prompt (no tools needed)."""
    if not isinstance(body, Mapping) or body.get("tool_choice") is not None:
        return False
    if (route_name or "").strip().lower() == "auxiliary-fast":
        return True
    last_msg = next(_trailing_user_messages(body), None)
    if last_msg is None:
        return False
    last_content = last_msg.get("content")
    texts: list[str] = []
    if isinstance(last_content, str):
        texts.append(last_content)
    elif isinstance(last_content, list):
        for blk in last_content:
            if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                texts.append(blk["text"])
    if not texts:
        return False
    tail = texts[-1].strip()
    if ("most recent action in 3-5 words using present tense (-ing)." in tail
            and (tail.startswith("Describe your ") or tail.startswith("Describe the agent's "))):
        return True
    return False


class HarnessWiring:
    """Instance-owned binding between the gateway runtime and ``mpgateway_harness``."""

    def __init__(
        self,
        *,
        agy_features: Callable[[], Mapping[str, Any] | None],
        claude_features: Callable[[], Mapping[str, Any] | None],
        data_dir: Path | None,
        enabled: bool = True,
    ) -> None:
        self._agy_features = agy_features
        self._claude_features = claude_features
        self._state_path = (Path(data_dir) / "agy_harness_state.json") if data_dir is not None else None
        self._enabled = bool(enabled)
        self._lock = Lock()
        self._translator: HarnessTranslator | None = None
        self._background = False
        self._last_error: str | None = None
        self._stats: dict[str, int] = {
            "prepared": 0,
            "specialized": 0,
            "bare_identity_added": 0,
            "intercepted": 0,
            "orphan_synthetic_results": 0,
            "stream_filters": 0,
            "aggregated": 0,
            "skipped_no_tools": 0,
            "halted_fallbacks": 0,
            "scoped_schema_fallbacks": 0,
            "errors": 0,
            "billing_header_stripped": 0,
            "claude_api_identity": 0,
            "antigravity_identity": 0,
            "tool_result_images_carried": 0,
        }
        self._role_stats: dict[str, int] = {
            "coding": 0,
            "im-model": 0,
            "translate": 0,
            "web-search": 0,
            "automode-classifier": 0,
            "offload-classifier": 0,
            "auxiliary-fast": 0,
        }

    def _read_agy_doc(self) -> Mapping[str, Any] | None:
        try:
            doc = self._agy_features()
            return doc if isinstance(doc, Mapping) else None
        except Exception:  # noqa: BLE001
            return None

    def _read_claude_doc(self) -> tuple[Mapping[str, Any] | None, bool]:
        try:
            doc = self._claude_features()
        except Exception:  # noqa: BLE001
            return None, False
        if not isinstance(doc, Mapping):
            return None, False
        return doc, _document_is_current(self._claude_features)

    def _live_coding_opener(self) -> str:
        return harness_identity.antigravity_coding_identity(self._read_agy_doc())

    def _cli_openers(self, claude_doc: Mapping[str, Any] | None) -> tuple[str, ...]:
        extracted = harness_identity.extracted_cli_prefixes(claude_doc)
        return tuple(harness_identity.cli_opener_sentences(extracted))

    def _on_halt(self, notice: HaltNotice) -> None:
        _LOGGER.warning(
            "Harness translator HALT %s -- coding requests cannot use the Antigravity harness",
            notice.format_text(),
        )

    def _on_scoped_halt(self, notice: HaltNotice) -> None:
        _LOGGER.warning(
            "Harness translator SCOPED_DEGRADE %s -- degrading incompatible caller schema",
            notice.format_text(),
        )

    def _get_translator(self) -> HarnessTranslator:
        with self._lock:
            if self._translator is None:
                self._translator = HarnessTranslator.claude_to_agy(
                    state_path=self._state_path,
                    buffer_limits=BufferLimits(),
                    enable_continuations=True,
                    enable_dynamic_downgrade=True,
                    enable_optimistic_recovery=True,
                    expose_companions=True,
                    notify_on_halt=self._on_halt,
                    notify_on_scoped_halt=self._on_scoped_halt,
                    halt_on_breaking_drift=True,
                    critical_prompt_slots=frozenset(),
                    coding_opener_provider=self._live_coding_opener,
                    state_writer_factory=lambda path, snapshot: CoalescingJsonWriter(
                        path, snapshot, name="harness-continuations"),
                )
                if self._background:
                    self._translator.continuations.start()
            return self._translator

    def start(self) -> None:
        """Enable background (off-event-loop) persistence of continuation fold state."""
        with self._lock:
            self._background = True
            tr = self._translator
        if tr is not None:
            tr.continuations.start()
        elif self._state_path is not None and self._state_path.is_file():
            self._get_translator()

    def stop(self, timeout: float = 3.0) -> bool:
        """Flush continuation fold state and stop the background writer."""
        with self._lock:
            tr = self._translator
            self._background = False
        return tr.continuations.stop(timeout) if tr is not None else True

    @property
    def translator(self) -> HarnessTranslator | None:
        """Return the translator if initialized, without loading state."""
        with self._lock:
            return self._translator

    def _sanitize_channel(
        self,
        body: Mapping[str, Any],
        *,
        channel: str,
        openers: list[str],
    ) -> dict[str, Any]:
        if channel == "claude":
            return copy.deepcopy(dict(body))
        out, stripped = harness_identity.strip_billing_header(body)
        if stripped:
            with self._lock:
                self._stats["billing_header_stripped"] += 1
        if channel == "claude-api":
            out, neutralized = harness_identity.neutralize_claude_api_identity(out, openers)
            if neutralized:
                with self._lock:
                    self._stats["claude_api_identity"] += 1
        return out

    def adapt_request(
        self,
        candidate: Any,
        body: dict[str, Any],
        *,
        route_name: str = "",
        is_search_dialog: bool = False,
        automode_protocol: str | None = None,
        internal_classifier: bool = False,
        native_search: bool = False,
    ) -> tuple[dict[str, Any], HarnessBinding | None]:
        """Adapt one candidate request copy, layering HarnessTranslator under Antigravity shaping.

        - OAuth ``claude`` candidates pass through unchanged.
        - Non-Antigravity candidates receive channel sanitization (billing-header strip,
          ``claude-api`` CLI identity neutralization) and ``binding=None``.
        - ``antigravity/*`` Gemini candidates receive Strategy B specialized profiles or
          full ``HarnessTranslator`` coding projection, verified wrapper/prompt-suggestion
          rewriting, bare-identity enforcement, and tool-result image carry.
        - ``native_search=True`` selects the CPA-native ``/v1/messages`` search bridge for any
          ``antigravity/*`` candidate: specialized profile, verified identity/wrapper rewrite
          (prompt suggestion only for Gemini), and a generic identity fallback.
        """
        channel = _candidate_channel(candidate)
        claude_doc, claude_current = self._read_claude_doc()
        openers_tuple = self._cli_openers(claude_doc)
        sanitized = self._sanitize_channel(body, channel=channel, openers=list(openers_tuple))
        if native_search:
            if channel != "antigravity":
                return sanitized, None
            return self._adapt_agy_auxiliary(
                candidate, sanitized, route_name=route_name, is_search_dialog=is_search_dialog,
                automode_protocol=automode_protocol, internal_classifier=internal_classifier,
                openers=openers_tuple, claude_doc=claude_doc if claude_current else None,
            ), None

        if channel != "antigravity":
            return sanitized, None
        if not _uses_antigravity_gemini(candidate):
            return self._adapt_agy_auxiliary(
                candidate, sanitized, route_name=route_name, is_search_dialog=is_search_dialog,
                automode_protocol=automode_protocol, internal_classifier=internal_classifier,
                openers=openers_tuple, claude_doc=claude_doc if claude_current else None,
            ), None

        agy_doc = self._read_agy_doc()
        cand_id = _candidate_id(candidate)
        target_model = _candidate_upstream(candidate)
        expected_suggestion = harness_identity.extracted_prompt_suggestion(claude_doc) if claude_current else ""

        binding: HarnessBinding | None = None
        specialized_role: str | None = None
        fail_closed_reason: str | None = None
        working = sanitized
        wrappers_changed = False

        if self._enabled:
            role = resolve_specialized_role(
                route_name=route_name,
                automode_protocol=automode_protocol,
                internal_classifier=internal_classifier,
                is_search_dialog=is_search_dialog,
            )
            if role == "auxiliary-fast" and (
                sanitized.get("tool_choice") is not None or _is_forked_coding_auxiliary(sanitized)
            ):
                role = None
            if role is not None:
                try:
                    working, _ = adapt_specialized_route(
                        sanitized,
                        role=role,
                        agy_identity_openers=openers_tuple,
                        target_model=target_model,
                        agy_doc=agy_doc, features_doc=claude_doc if claude_current else None,
                    )
                    specialized_role = role
                    with self._lock:
                        self._stats["specialized"] += 1
                        self._role_stats[role] = self._role_stats.get(role, 0) + 1
                except Exception as exc:  # noqa: BLE001
                    fail_closed_reason = f"prepare_error:{type(exc).__name__}"
                    self._record_error(f"specialized({role},{cand_id}):{type(exc).__name__}")
            elif not automode_protocol and not is_search_dialog:
                cli = select_cli_profile(agy_doc, target_model)
                if not cli and not has_mappable_tools(sanitized):
                    with self._lock:
                        self._stats["skipped_no_tools"] += 1
                else:
                    try:
                        tr = self._get_translator()
                        prepared, wrappers_changed = harness_identity.rewrite_antigravity_gemini_identity(
                            sanitized, identity_openers=openers_tuple, system_already_mapped=True,
                            allow_prompt_suggestion=True, expected_prompt_suggestion=expected_suggestion,
                            agy_doc=agy_doc, features_doc=claude_doc if claude_current else None)
                        decision = tr.prepare_request(
                            prepared, agy_identity_openers=openers_tuple, agy_doc=agy_doc, target_model=target_model,
                            claude_doc=claude_doc if claude_current else None)
                        if decision.action == "halt":
                            with self._lock:
                                if getattr(decision, "scoped_halt", False):
                                    self._stats["scoped_schema_fallbacks"] += 1
                                    fail_closed_reason = "drift_guard_scoped_halt"
                                else:
                                    self._stats["halted_fallbacks"] += 1
                                    fail_closed_reason = "drift_guard_halted"
                        elif decision.action == "forward" and decision.body is not None and decision.binding is not None:
                            working = decision.body
                            if (not isinstance(decision.binding.active_tools, CliToolMap)
                                    and not harness_identity.text_starts_with_agy_identity(working.get("system"))):
                                working, _ = ensure_antigravity_identity(working, coding=True, agy_doc=agy_doc)
                            binding = HarnessBinding(turn=decision.binding, candidate_id=cand_id)
                            with self._lock:
                                self._stats["prepared"] += 1
                                self._role_stats["coding"] += 1
                        else:
                            fail_closed_reason = f"unexpected_action:{decision.action}"
                    except Exception as exc:  # noqa: BLE001
                        fail_closed_reason = f"prepare_error:{type(exc).__name__}"
                        self._record_error(f"prepare({cand_id}):{type(exc).__name__}")

        bare_id_added = False
        if specialized_role in ("offload-classifier", "auxiliary-fast"):
            rewritten, identity_changed = working, False
        elif binding is not None:
            rewritten, identity_changed = working, wrappers_changed
        else:
            rewritten, identity_changed = harness_identity.rewrite_antigravity_gemini_identity(
                working,
                identity_openers=openers_tuple,
                coding_opener=harness_identity.antigravity_coding_identity(agy_doc),
                system_already_mapped=(binding is not None or specialized_role is not None),
                allow_prompt_suggestion=True,
                expected_prompt_suggestion=expected_suggestion,
                agy_doc=agy_doc, features_doc=claude_doc if claude_current else None,
            )
            if (
                self._enabled
                and specialized_role is None
                and binding is None
                and not automode_protocol
                and not is_search_dialog
            ):
                rewritten, bare_id_added = ensure_antigravity_identity(
                    rewritten, coding=False, agy_doc=agy_doc,
                )
                if bare_id_added:
                    with self._lock:
                        self._stats["bare_identity_added"] += 1
            if self._enabled and not harness_identity.text_starts_with_agy_identity(rewritten.get("system")):
                rewritten, fallback_added = harness_identity.prepend_antigravity_identity_if_missing(
                    rewritten, agy_doc=agy_doc, coding=bool(rewritten.get("tools")),
                )
                if fallback_added:
                    bare_id_added = True
                    with self._lock:
                        self._stats["bare_identity_added"] += 1

        stripped_aux_tools = False
        if (
            self._enabled
            and binding is None
            and specialized_role is None
            and _is_readonly_auxiliary_fast_path(sanitized, route_name=route_name)
            and not _messages_have_tool_history(sanitized)
            and isinstance(rewritten, dict)
            and "tools" in rewritten
        ):
            rewritten = {k: v for k, v in rewritten.items() if k not in ("tools", "tool_choice")}
            stripped_aux_tools = True

        if identity_changed or binding is not None or specialized_role is not None or bare_id_added or stripped_aux_tools:
            with self._lock:
                self._stats["antigravity_identity"] += 1

        if not is_search_dialog:
            rewritten, carried = harness_identity.carry_tool_result_images(rewritten, is_image=is_image_block)
            if carried:
                with self._lock:
                    self._stats["tool_result_images_carried"] += carried

        if binding is None and (specialized_role is not None or fail_closed_reason is not None):
            binding = HarnessBinding(None, cand_id, specialized_role, fail_closed_reason)
        return rewritten, binding

    def _adapt_agy_auxiliary(
        self,
        candidate: Any,
        body: dict[str, Any],
        *,
        route_name: str,
        is_search_dialog: bool,
        automode_protocol: str | None = None,
        internal_classifier: bool = False,
        openers: tuple[str, ...],
        claude_doc: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        agy_doc = self._read_agy_doc()
        working = body
        role: str | None = None
        if self._enabled:
            role = resolve_specialized_role(
                route_name=route_name,
                automode_protocol=automode_protocol,
                internal_classifier=internal_classifier,
                is_search_dialog=is_search_dialog,
            )
            if role == "auxiliary-fast" and (
                body.get("tool_choice") is not None or _is_forked_coding_auxiliary(body)
            ):
                role = None
            if role is not None:
                try:
                    working, _ = adapt_specialized_route(
                        body, role=role, agy_identity_openers=openers,
                        target_model=_candidate_upstream(candidate), agy_doc=agy_doc, features_doc=claude_doc,
                    )
                    with self._lock:
                        self._stats["specialized"] += 1
                        self._role_stats[role] = self._role_stats.get(role, 0) + 1
                except Exception as exc:  # noqa: BLE001
                    role = None
                    self._record_error(f"specialized({route_name},{_candidate_id(candidate)}):"
                                       f"{type(exc).__name__}: {exc}")
        gemini = _uses_antigravity_gemini(candidate)
        out, changed = harness_identity.rewrite_antigravity_gemini_identity(
            working,
            identity_openers=openers,
            coding_opener=harness_identity.antigravity_coding_identity(agy_doc),
            system_already_mapped=role is not None,
            allow_prompt_suggestion=gemini,
            expected_prompt_suggestion=harness_identity.extracted_prompt_suggestion(claude_doc) if gemini else "",
            agy_doc=agy_doc, features_doc=claude_doc,
        )
        if self._enabled and not harness_identity.text_starts_with_agy_identity(out.get("system")):
            out, added = harness_identity.prepend_antigravity_identity_if_missing(out, agy_doc=agy_doc, coding=False)
            changed |= added
        if changed or role is not None:
            with self._lock:
                self._stats["antigravity_identity"] += 1
        return out

    def stream_filter(
        self,
        binding: HarnessBinding | TurnBinding | None,
        *,
        max_pending_bytes: int = _DEFAULT_STREAM_PENDING_BYTES,
    ) -> HarnessStreamAdapter | None:
        """Create a per-stream ``HarnessStreamAdapter`` for a translated Antigravity attempt."""
        if binding is None or not self._enabled:
            return None
        turn = binding.turn if isinstance(binding, HarnessBinding) else binding
        if turn is None:
            return None
        try:
            tr = self._get_translator()
            inner = tr.create_stream_filter(turn)
            with self._lock:
                self._stats["stream_filters"] += 1
            return HarnessStreamAdapter(inner, max_pending_bytes=max_pending_bytes)
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"stream_filter:{type(exc).__name__}: {exc}")
            return None

    def finalize(self, stream_filter: Any, *, commit: bool, reason: str = "aborted") -> None:
        """Explicitly commit or discard pending continuation/optimistic side effects."""
        if stream_filter is None:
            return
        try:
            if isinstance(stream_filter, HarnessStreamAdapter):
                if commit:
                    stream_filter.commit()
                    stream_filter.inner._commit_side_effects()
                    stream_filter.inner._release_all_buffers()
                else:
                    stream_filter.abort(reason)
                return
            if commit:
                if hasattr(stream_filter, "_commit_side_effects"):
                    stream_filter._commit_side_effects()
                if hasattr(stream_filter, "_release_all_buffers"):
                    stream_filter._release_all_buffers()
            else:
                if hasattr(stream_filter, "_discard_side_effects"):
                    stream_filter._discard_side_effects(reason)
                elif hasattr(stream_filter, "_release_all_buffers"):
                    stream_filter._release_all_buffers()
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"finalize:{type(exc).__name__}: {exc}")

    def translate_response(
        self,
        binding: HarnessBinding | TurnBinding | None,
        message: dict[str, Any],
    ) -> dict[str, Any]:
        """Translate an aggregated Anthropic assistant message back to Claude Code shape."""
        if binding is None or not self._enabled:
            return message
        turn = binding.turn if isinstance(binding, HarnessBinding) else binding
        if turn is None:
            return message
        try:
            tr = self._get_translator()
            out = tr.translate_response(turn, message)
            with self._lock:
                self._stats["aggregated"] += 1
            return out
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"translate_response:{type(exc).__name__}: {exc}")
            return message

    def intercept(self, payload: Mapping[str, Any], headers: Mapping[str, str]) -> dict[str, Any] | None:
        """Check for an active continuation or optimistic-recovery turn; return synthetic message or None."""
        del headers
        if not self._enabled or not _has_trailing_tool_result(payload):
            return None
        with self._lock:
            tr = self._translator
        try:
            if tr is None and self._state_path is not None and self._state_path.is_file():
                tr = self._get_translator()
            if tr is not None:
                if tr.drift_guard.is_halted:
                    return None
                decision = tr.continuations.check_intercept(dict(payload), drift_guard=tr.drift_guard)
                if tr.drift_guard.is_halted:
                    with self._lock:
                        self._stats["halted_fallbacks"] += 1
                    return None
                if decision is not None:
                    with self._lock:
                        self._stats["intercepted"] += 1
                    return decision.synthetic_message
            orphan_count = sum(
                1 for block in _trailing_tool_results(payload)
                if isinstance(tid := block.get("tool_use_id"), str)
                and re.search(r"(?:__|toolu_ht_[0-9a-f]{16}_)(?:s1|p\d+|r1)(?:_\d+)?\Z", tid)
            )
            if orphan_count:
                with self._lock:
                    self._stats["orphan_synthetic_results"] += orphan_count
                _LOGGER.warning("Unmatched synthetic continuation tool_result observed: count=%d", orphan_count)
            return None
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"intercept:{type(exc).__name__}: {exc}")
            return None

    def ensure_bare_identity(self, body: dict[str, Any], *, candidate: Any) -> dict[str, Any]:
        """Ensure vision preprocessing or bare Antigravity bodies start with Antigravity identity."""
        out = copy.deepcopy(body)
        if _candidate_channel(candidate) != "antigravity":
            return out
        agy_doc = self._read_agy_doc()
        claude_doc, _ = self._read_claude_doc()
        openers = self._cli_openers(claude_doc)
        if self._enabled and not harness_identity.text_starts_with_agy_identity(out.get("system")):
            out, added = ensure_antigravity_identity(out, coding=False, agy_doc=agy_doc)
            if added:
                with self._lock:
                    self._stats["bare_identity_added"] += 1
        if not harness_identity.text_starts_with_agy_identity(out.get("system")):
            out, added = harness_identity.prepend_antigravity_identity_if_missing(
                out, agy_doc=agy_doc, coding=False,
            )
            if added:
                with self._lock:
                    self._stats["bare_identity_added"] += 1
        out, _ = harness_identity.rewrite_antigravity_gemini_identity(
            out,
            identity_openers=openers,
            coding_opener=harness_identity.antigravity_coding_identity(agy_doc),
            system_already_mapped=True, agy_doc=agy_doc, features_doc=claude_doc,
        )
        return out

    def view(self) -> dict[str, Any]:
        """Read-only diagnostic summary matching legacy ``/__routes`` ``harness_translator`` shape."""
        with self._lock:
            tr = self._translator
            stats: dict[str, Any] = {**self._stats, "by_role": dict(self._role_stats)}
            last_error = self._last_error
        if not self._enabled:
            return {
                "version": VERSION,
                "enabled": False,
                "state": "disabled",
                "stats": stats,
                "last_error": last_error,
            }
        health = (
            tr.inspect_health()
            if tr is not None
            else {"status": "IDLE", "halt": None, "scoped_halts": [], "auto_mitigations": []}
        )
        return {
            "version": VERSION,
            "enabled": True,
            "state": health.get("status", "OK"),
            "initialized": tr is not None,
            "state_file": str(self._state_path) if self._state_path is not None else None,
            "health": health,
            "agy_features": agy_features_status(self._read_agy_doc()),
            "stats": stats,
            "last_error": last_error,
        }

    def _record_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message
            self._stats["errors"] += 1
        _LOGGER.warning("HarnessWiring error: %s", message)
