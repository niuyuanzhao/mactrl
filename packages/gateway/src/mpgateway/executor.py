"""One upstream call per candidate, exposed as a stream of Anthropic Messages events.

Every upstream call is a streaming call: the client-facing JSON answer is aggregated
from the event stream, so a long generation never sits idle on one read. Upstream
dialects other than Anthropic (OpenAI Chat, OpenAI Responses, Gemini) are translated
event by event into Anthropic events. An in-band error event, a non-2xx response, a
transport error or an EOF before the terminal event raises ``CandidateFailure``.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from mpcore.watch import SseEvent, SseFramer, SseParser

from .codecs import UpstreamProtocolError
from .config import CandidateSpec
from .failures import UpstreamFailure, classify_http_failure, classify_transport_error, from_event, from_http, local
from .providers import ProviderRegistry, ProviderRequest
from .responses import anthropic_sse
from .shaping import legal_tool_id
from .thought_signatures import ChatSSECapture, ThoughtSignatureStore, capture_chat_response, inject_chat_request

PREAMBLE_EVENTS = frozenset({"ping", "message_start", "response.created", "response.in_progress"})
_MAX_FRAME_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class UpstreamResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes = b""
    stream: AsyncIterator[bytes] | None = None
    max_body_bytes: int = _MAX_FRAME_BYTES


class UpstreamTransport(Protocol):
    async def send_json(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse: ...
    async def send_stream(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse: ...


class CandidateFailure(Exception):
    """A candidate attempt failed with a classified upstream or local failure."""

    def __init__(self, failure: UpstreamFailure) -> None:
        super().__init__(failure.category)
        self.failure = failure


@dataclass
class AnthropicEvent:
    """One Anthropic SSE event: name, decoded data and the exact frame bytes to relay."""

    name: str
    data: dict[str, Any]
    frame: bytes


def encode_event(data: Mapping[str, Any]) -> bytes:
    """Encode one Anthropic event dict as an SSE frame named by its ``type``."""
    kind = data.get("type")
    return SseFramer.encode(SseEvent(event=kind if isinstance(kind, str) else None,
                                     data=json.dumps(data, ensure_ascii=False, allow_nan=False)))


def is_preamble(event: AnthropicEvent) -> bool:
    """Events that never commit a stream (message_start, ping, keepalives)."""
    return event.name in PREAMBLE_EVENTS or event.name in ("keepalive", "heartbeat")


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


@dataclass
class MessageAggregator:
    """Fold Anthropic events into the final Messages answer (content, stop reason, merged usage)."""

    model: str
    message: dict[str, Any] = field(default_factory=dict)
    blocks: dict[int, dict[str, Any]] = field(default_factory=dict)
    partial_json: dict[int, list[str]] = field(default_factory=dict)
    safeguard_updates: list[Any] = field(default_factory=list)
    terminal: bool = False

    def feed(self, event: AnthropicEvent) -> None:
        """Apply one event."""
        data = event.data
        kind = data.get("type") or event.name
        if kind == "message_start" and isinstance(data.get("message"), Mapping):
            self.message = {k: v for k, v in data["message"].items() if k != "content"}
            self.message.setdefault("usage", {})
        elif kind == "content_block_start" and type(data.get("index")) is int:
            block = data.get("content_block")
            self.blocks[data["index"]] = dict(block) if isinstance(block, Mapping) else {}
        elif kind == "content_block_delta" and type(data.get("index")) is int:
            block = self.blocks.setdefault(data["index"], {})
            delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
            elif dtype == "thinking_delta":
                block["thinking"] = str(block.get("thinking") or "") + str(delta.get("thinking") or "")
            elif dtype == "signature_delta":
                block["signature"] = str(delta.get("signature") or "")
            elif dtype == "input_json_delta":
                self.partial_json.setdefault(data["index"], []).append(str(delta.get("partial_json") or ""))
            elif dtype == "citations_delta" and isinstance(delta.get("citation"), Mapping):
                block.setdefault("citations", []).append(dict(delta["citation"]))
        elif kind == "message_delta":
            delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
            for key in ("stop_reason", "stop_sequence", "stop_details", "container"):
                if key in delta:
                    self.message[key] = delta[key]
            if "safeguard_results" in delta:
                self.safeguard_updates.append(delta["safeguard_results"])
            if isinstance(data.get("usage"), Mapping):
                usage = dict(self.message.get("usage") or {})
                usage.update({k: v for k, v in data["usage"].items() if v is not None})
                self.message["usage"] = usage
        elif kind == "message_stop":
            self.terminal = True

    def result(self) -> dict[str, Any]:
        """The aggregated message with tool inputs decoded from their JSON deltas."""
        content: list[dict[str, Any]] = []
        for index in sorted(self.blocks):
            block = dict(self.blocks[index])
            if index in self.partial_json:
                raw = "".join(self.partial_json[index])
                try:
                    block["input"] = json.loads(raw) if raw.strip() else block.get("input") or {}
                except ValueError:
                    block["input"] = {"_raw": raw}
            content.append(block)
        out = {"id": self.message.get("id") or "", "type": "message", "role": "assistant",
               "model": self.message.get("model") or self.model, **self.message}
        out["content"] = content
        out.setdefault("stop_reason", None)
        out.setdefault("usage", {})
        return out


class CandidateStream:
    """Async iterator of Anthropic events for one upstream streaming response."""

    def __init__(self, response: UpstreamResponse, req: ProviderRequest, translator: Any | None,
                 signature_capture: ChatSSECapture | None = None) -> None:
        self._response = response
        self._stream = response.stream
        self._source = response.stream.__aiter__() if response.stream is not None else None
        self._translator = translator
        self._signature_capture = signature_capture
        self._upstream_dialect = req.dialect
        self._parser = SseParser(max_frame_bytes=_MAX_FRAME_BYTES)
        self._pending: deque[AnthropicEvent] = deque()
        self._ended = False
        self.terminal = False
        self.saw_content = False
        self.headers_at: float = time.monotonic()
        self.upstream_stream: bool = bool(req.body.get("stream", True))

    def __aiter__(self) -> CandidateStream:
        return self

    async def __anext__(self) -> AnthropicEvent:
        while not self._pending:
            if self._ended:
                raise StopAsyncIteration
            await self._fill()
        event = self._pending.popleft()
        if event.name == "message_stop":
            self.terminal = True
        return event

    def _fail(self, failure: UpstreamFailure) -> CandidateFailure:
        return CandidateFailure(failure.at(failure.phase, streamed_content=self.saw_content))

    async def _fill(self) -> None:
        assert self._source is not None
        try:
            chunk = await self._source.__anext__()
        except StopAsyncIteration:
            self._ended = True
            self._finish_translator()
            if not self.terminal and not any(e.name == "message_stop" for e in self._pending):
                raise self._fail(local("stream_closed_before_terminal_event", phase="stream")) from None
            return
        except CandidateFailure:
            raise
        except Exception as exc:
            raise self._fail(classify_transport_error(exc, phase="stream")) from None
        try:
            frames = self._parser.feed_raw(chunk)
        except ValueError:
            raise self._fail(local("invalid_response_envelope", phase="stream")) from None
        for event, frame in frames:
            if self._ended:
                continue
            if event is None:
                if frame.lstrip().startswith(b":"):
                    ping_data = {"type": "ping"}
                    self._pending.append(AnthropicEvent("ping", ping_data, encode_event(ping_data)))
                continue
            raw = event.data.strip()
            if not raw:
                continue
            if self._translator is not None:
                self._feed_translated(event, raw)
            else:
                self._feed_native(event, frame)

    def _feed_native(self, event: SseEvent, frame: bytes) -> None:
        data = _json_object(event.data)
        if data is None:
            if event.event == "error":
                raise self._fail(local("invalid_response_envelope", phase="stream", message=event.data))
            return
        name = event.event or str(data.get("type") or "")
        if name == "error" or data.get("type") == "error" or data.get("error") is not None:
            failure = from_event(data, status=self._response.status_code, force=True)
            raise self._fail(failure or local("invalid_response_envelope", phase="stream"))
        if name in ("content_block_start", "content_block_delta"):
            self.saw_content = True
        self._pending.append(AnthropicEvent(name, data, frame))

    def _emit(self, emitted: list[dict[str, Any]]) -> None:
        for data in emitted:
            kind = str(data.get("type") or "")
            if kind == "error":
                raw = getattr(self._translator, "error_payload", None)
                body = {"error": raw} if isinstance(raw, Mapping) else data
                status = raw.get("code") if isinstance(raw, Mapping) and type(raw.get("code")) is int else 0
                raise self._fail(classify_http_failure(status if 400 <= status <= 599 else 200, {}, body))
            if kind in ("content_block_start", "content_block_delta"):
                self.saw_content = True
            self._pending.append(AnthropicEvent(kind, data, encode_event(data)))

    def _feed_translated(self, event: SseEvent, raw: str) -> None:
        if self._upstream_dialect == "openai" and raw == "[DONE]":
            self._emit(self._translator.finish())
            self._ended = True
            return
        data = _json_object(raw)
        if data is None:
            raise self._fail(local("invalid_response_envelope", phase="stream"))
        if self._signature_capture is not None:
            self._signature_capture.feed_event(data)
        if event.event and "type" not in data:
            data = {**data, "type": event.event}
        try:
            emitted = self._translator.feed_event(data)
        except UpstreamProtocolError as exc:
            payload = {"error": exc.error_payload} if isinstance(exc.error_payload, Mapping) else {
                "type": "error", "error": {"type": exc.code, "message": str(exc)}}
            raise self._fail(classify_http_failure(200, {}, payload)) from None
        if self._translator.has_error:
            raw_error = getattr(self._translator, "error_payload", None)
            body = {"error": raw_error} if isinstance(raw_error, Mapping) else (emitted[0] if emitted else data)
            status = raw_error.get("code") if isinstance(raw_error, Mapping) and type(raw_error.get("code")) is int else 0
            raise self._fail(classify_http_failure(status if 400 <= status <= 599 else 200, {}, body))
        self._emit(emitted)
        if any(e.get("type") == "message_stop" for e in emitted):
            self._ended = True

    def _finish_translator(self) -> None:
        translator = self._translator
        if translator is None or self.terminal or translator.has_error:
            return
        stop_seen = getattr(translator, "_stop_reason", None) is not None
        if (self._upstream_dialect == "gemini" and (stop_seen or translator.has_visible_content)) or (
                self._upstream_dialect == "openai" and stop_seen):
            self._emit(translator.finish())

    async def aclose(self) -> None:
        """Close the upstream response."""
        for target in (self._stream, self._source):
            close = getattr(target, "aclose", None)
            if close is not None:
                await close()
                return


async def _replay(frames: Iterator[bytes]) -> AsyncIterator[bytes]:
    for frame in frames:
        yield frame


def _header_timeout() -> CandidateFailure:
    return CandidateFailure(local("queue_timeout", phase="pre_stream", message="queue_timeout waiting for headers"))


class GatewayExecutor:
    """Prepare and dispatch one candidate call, returning its Anthropic event stream."""

    async def _json_as_stream(self, candidate: CandidateSpec, req: ProviderRequest, response: UpstreamResponse,
                              adapter: Any) -> CandidateStream:
        """An upstream that answered a streaming request with one JSON body: replay it as Anthropic events."""
        body = bytearray(response.body)
        if response.stream is not None:
            try:
                async for chunk in response.stream:
                    if len(body) + len(chunk) > response.max_body_bytes:
                        raise CandidateFailure(local("invalid_response_envelope", phase="aggregate"))
                    body.extend(chunk)
            finally:
                close = getattr(response.stream, "aclose", None)
                if close is not None:
                    await close()
        failure = from_http(response.status_code, bytes(body), response.headers)
        if failure is not None:
            raise CandidateFailure(failure)
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise CandidateFailure(local("non_sse_invalid_json", status=response.status_code,
                                         phase="aggregate")) from None
        self.capture_chat_json(req, data)
        if req.dialect != "anthropic":
            decode = getattr(adapter, "decode_json", None)
            try:
                data = decode("anthropic", data, candidate.model) if callable(decode) else data
            except UpstreamProtocolError as exc:
                payload = {"error": exc.error_payload} if isinstance(exc.error_payload, Mapping) else {
                    "type": "error", "error": {"type": exc.code, "message": str(exc)}}
                raise CandidateFailure(classify_http_failure(200, {}, payload)) from None
        has_safeguard = isinstance(data, Mapping) and "safeguard_results" in data
        frames = anthropic_sse(data, safeguard_updates=[] if has_safeguard else None)
        replay = UpstreamResponse(200, {"content-type": "text/event-stream"}, stream=_replay(frames))
        stream = CandidateStream(replay, req.model_copy(update={"dialect": "anthropic"}), None)
        stream.upstream_stream = False
        return stream

    def __init__(self, *, registry: ProviderRegistry | None = None, max_json_depth: int = 64,
                 thought_signatures: ThoughtSignatureStore | None = None) -> None:
        if type(max_json_depth) is not int or max_json_depth <= 0:
            raise ValueError("max_json_depth must be a positive integer")
        self._registry = registry if registry is not None else ProviderRegistry()
        self._max_json_depth = max_json_depth
        self.thought_signatures = thought_signatures if thought_signatures is not None else ThoughtSignatureStore(None)

    @staticmethod
    def _captures_chat(req: ProviderRequest, data: Any = None) -> bool:
        model = req.body.get("model") or (data.get("model") if isinstance(data, Mapping) else "")
        return req.dialect == "openai" and not str(model or "").strip().lower().startswith(
            ("aistudio/", "aistudio-", "vertex/", "vertex-", "vertex_"))

    @staticmethod
    def _session_scope(req: ProviderRequest) -> str:
        for key, value in req.headers.items():
            if key.lower() in ("x-session-id", "x-claude-code-session-id", "x-request-session-id"):
                cleaned = str(value or "").strip()
                if cleaned:
                    return cleaned
        pck = req.body.get("prompt_cache_key")
        if isinstance(pck, str) and pck.strip():
            return pck.strip()
        return ""

    def chat_sse_capture(self, req: ProviderRequest) -> ChatSSECapture | None:
        """Create a signature observer for an eligible Chat stream."""
        if not self._captures_chat(req):
            return None
        return ChatSSECapture(
            self.thought_signatures,
            id_transform=legal_tool_id,
            request_model=req.body.get("model"),
            session_key=self._session_scope(req),
        )

    def capture_chat_json(self, req: ProviderRequest, data: Any) -> None:
        """Capture signatures before converting or returning a successful Chat JSON reply."""
        if self._captures_chat(req, data):
            capture_chat_response(
                data,
                store=self.thought_signatures,
                id_transform=legal_tool_id,
                request_model=req.body.get("model"),
                session_key=self._session_scope(req),
            )

    def inject_chat_signatures(self, req: ProviderRequest, candidate: CandidateSpec) -> None:
        """Restore signatures and normalize tool IDs on an Antigravity Chat attempt only."""
        if req.dialect == "openai":
            inject_chat_request(
                req.body,
                request_model=candidate.upstream,
                store=self.thought_signatures,
                session_key=self._session_scope(req),
            )

    @property
    def registry(self) -> ProviderRegistry:
        return self._registry

    def accepts_payload(self, payload: Mapping[str, Any]) -> bool:
        """Whether a decoded payload stays within the nesting limit."""
        stack = [iter(payload.values())]
        while stack:
            for value in stack[-1]:
                if isinstance(value, (Mapping, list)):
                    if len(stack) >= self._max_json_depth:
                        return False
                    stack.append(iter(value.values() if isinstance(value, Mapping) else value))
                    break
            else:
                stack.pop()
        return True

    def prepare(self, candidate: CandidateSpec, body: Mapping[str, Any], *, client_dialect: str = "anthropic",
                extra_headers: Mapping[str, str] | None = None,
                extra_body: Mapping[str, Any] | None = None,
                force_stream: bool = True) -> ProviderRequest:
        """Build the provider request for an upstream call (raises ValueError on untranslatable payloads)."""
        prepared_body = {**body, "stream": True} if force_stream else {**body, "stream": bool(body.get("stream"))}
        req = self._registry.prepare(candidate, client_dialect, prepared_body)
        if extra_body and req.dialect != client_dialect:
            req.body.update(extra_body)
        if force_stream and req.dialect in ("openai", "responses"):
            req.body["stream"] = True
        if req.dialect == "openai" and req.body.get("stream"):
            options = dict(req.body.get("stream_options") or {})
            options.setdefault("include_usage", True)
            req.body["stream_options"] = options
        if extra_headers:
            req.headers.update(extra_headers)
        self.inject_chat_signatures(req, candidate)
        return req

    async def dispatch(self, req: ProviderRequest, transport: UpstreamTransport, *,
                       scope: tuple[str, CandidateSpec], deadline: float | None = None,
                       error_policy: Literal["translated", "raw", "json"]) -> UpstreamResponse | CandidateStream:
        """Send a prepared request in its attempt scope under one absolute deadline."""
        route_name, candidate = scope
        bind = getattr(transport, "candidate_scope", None)
        timeout = None if deadline is None else deadline - asyncio.get_running_loop().time()
        if timeout is not None and timeout <= 0:
            raise _header_timeout()
        send = transport.send_json if error_policy == "json" else transport.send_stream
        try:
            async with asyncio.timeout_at(deadline):
                try:
                    with bind(route_name, candidate) if bind is not None else nullcontext():
                        response = await send(req, timeout)
                except TimeoutError as exc:
                    if error_policy == "raw" or (error_policy == "json" and deadline is not None):
                        raise _header_timeout() from None
                    raise self._dispatch_failure(exc, error_policy) from None
                except Exception as exc:
                    raise self._dispatch_failure(exc, error_policy) from None
                if error_policy == "translated":
                    return await self._translated_response(candidate, req, response)
                return response
        except TimeoutError:
            raise _header_timeout() from None
        except CandidateFailure as exc:
            if deadline is not None and exc.failure.local_code in ("idle_timeout", "connect_timeout", "pool_timeout"):
                raise _header_timeout() from None
            raise

    @staticmethod
    def _dispatch_failure(exc: Exception, policy: str) -> CandidateFailure:
        if policy == "translated":
            if isinstance(exc, PermissionError):
                code = "credential_unavailable" if getattr(exc, "credential_unavailable", False) else "egress_denied"
                return CandidateFailure(local(code, phase="headers", message=code))
            if getattr(exc, "retryable", True) is False:
                return CandidateFailure(local("upstream_refused", phase="headers", message=type(exc).__name__))
        return CandidateFailure(classify_transport_error(exc, phase="transport" if policy == "json" else "headers"))

    async def open(self, candidate: CandidateSpec, req: ProviderRequest, transport: UpstreamTransport, *,
                   route_name: str, timeout: float | None = None) -> CandidateStream:
        """Dispatch a prepared request and return its translated event stream."""
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        stream = await self.dispatch(req, transport, scope=(route_name, candidate), deadline=deadline,
                                     error_policy="translated")
        assert isinstance(stream, CandidateStream)
        return stream

    async def _translated_response(self, candidate: CandidateSpec, req: ProviderRequest,
                                   response: UpstreamResponse) -> CandidateStream:
        if not 200 <= response.status_code < 300:
            close = getattr(response.stream, "aclose", None)
            if close is not None:
                await close()
            raise CandidateFailure(classify_http_failure(response.status_code, response.headers, response.body))
        content_type = str(response.headers.get("content-type") or "")
        adapter = self._registry.resolve_adapter(candidate)
        if response.stream is None and not response.body:
            raise CandidateFailure(local("non_sse_invalid_json", status=response.status_code))
        if response.stream is None or ("event-stream" not in content_type and "json" in content_type):
            return await self._json_as_stream(candidate, req, response, adapter)
        try:
            create = getattr(adapter, "create_stream_translator", None)
            translator = create("anthropic", candidate.model) if req.dialect != "anthropic" and callable(create) else None
            return CandidateStream(response, req, translator, self.chat_sse_capture(req))
        except BaseException:
            close = getattr(response.stream, "aclose", None)
            if close is not None:
                await close()
            raise
