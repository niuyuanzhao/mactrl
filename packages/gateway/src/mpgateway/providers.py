"""Provider-local wire projections and prompt text selectors."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
import re
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from mpgateway.codecs import (
    GeminiSseToAnthropic,
    OpenAIChatSseToAnthropic,
    OpenAIResponsesSseToAnthropic,
    anthropic_to_gemini,
    anthropic_to_openai_chat,
    anthropic_to_openai_responses,
    gemini_to_anthropic,
    openai_chat_to_anthropic,
    openai_responses_to_anthropic,
)
from mpgateway.config import CandidateSpec

TextDialect = Literal["structured_text_only", "permissive_text"]


def _iter_text_blocks(container: Any, dialect: TextDialect) -> Iterator[str]:
    if isinstance(container, str):
        yield container
        return
    if not isinstance(container, Sequence) or isinstance(container, (bytes, bytearray)):
        return
    allowed = ("text",) if dialect == "structured_text_only" else ("text", "input_text", None)
    for block in container:
        if isinstance(block, Mapping) and block.get("type") in allowed:
            text = block.get("text")
            if isinstance(text, str):
                yield text


def extract_text_blocks(container: Any, *, dialect: TextDialect = "structured_text_only") -> list[str]:
    """Return qualifying text in wire order without recursing into other block kinds."""
    return list(_iter_text_blocks(container, dialect))


def contains_casefold(container: Any, needle: str, *, dialect: TextDialect = "structured_text_only") -> bool:
    folded = needle.casefold()
    return not folded or any(folded in text.casefold() for text in _iter_text_blocks(container, dialect))


def first_nonblank_startswith(
    container: Any, prefix: str, *, dialect: TextDialect = "structured_text_only"
) -> bool:
    for text in _iter_text_blocks(container, dialect):
        if stripped := text.lstrip():
            return stripped.startswith(prefix)
    return False


class PromptClauseSpec(BaseModel):
    """Ordered lookup keys and an explicit fallback for one prompt clause."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    section: str
    field: str
    section_aliases: tuple[str, ...] = ()
    field_aliases: tuple[str, ...] = ()
    priority_field: str | None = None
    priority_field_aliases: tuple[str, ...] = ()
    fallback: str = ""


def _first_text(section: Mapping[str, Any], fields: tuple[str, ...]) -> str | None:
    for field in fields:
        text = section.get(field)
        if isinstance(text, str) and text.strip():
            return text
    return None


def load_prompt_clause(spec: PromptClauseSpec, source: Mapping[str, Any]) -> str:
    """Resolve a clause and optional priority suffix from the same source section."""
    for key in (spec.section, *spec.section_aliases):
        section = source.get(key)
        if not isinstance(section, Mapping):
            continue
        text = _first_text(section, (spec.field, *spec.field_aliases))
        if text is not None:
            priority = (
                _first_text(section, (spec.priority_field, *spec.priority_field_aliases))
                if spec.priority_field is not None
                else None
            )
            return f"{text}\n{priority}" if priority is not None else text
    return spec.fallback


class ProviderRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    url: str
    headers: dict[str, str] = Field(default_factory=dict, repr=False, exclude=True)
    body: dict[str, Any] = Field(repr=False)
    dialect: str
    candidate_id: str


class ProviderAdapter(Protocol):
    name: str

    def prepare_request(
        self, candidate: CandidateSpec, dialect: str, payload: Mapping[str, Any], *, secret: str | None = None
    ) -> ProviderRequest: ...

    def decode_json(
        self, client_dialect: str, upstream_body: Mapping[str, Any], model: str
    ) -> dict[str, Any]: ...

    def create_stream_translator(self, client_dialect: str, model: str) -> Any | None: ...


_ENDPOINTS = {"anthropic": "/v1/messages", "openai": "/v1/chat/completions", "responses": "/v1/responses"}
_API_KEY_HEADERS = {"claude_native": "x-api-key", "aistudio": "x-goog-api-key"}
_NESTED_EFFORT = {"anthropic": "output_config", "responses": "reasoning"}
_GEMINI_VERSION_RE = re.compile(r"/v1(?:beta)?(?:/|$)")
_GEMINI_ACTION_RE = re.compile(r":(?:streamGenerateContent|generateContent)$")


def request_url(base_url: str, dialect: str) -> str:
    """Append the dialect endpoint (``/messages``, ``/chat/completions``, ``/responses``) to a base URL."""
    endpoint = _ENDPOINTS.get(dialect)
    if endpoint is None:
        return base_url
    url = urlsplit(base_url)
    path = url.path.rstrip("/")
    if path.endswith(tuple(_ENDPOINTS.values())):
        return base_url
    suffix = endpoint.removeprefix("/v1") if path.endswith("/v1") else endpoint
    return url._replace(path=path + suffix).geturl()


def _auth_headers(candidate: CandidateSpec, *, secret: str | None = None) -> dict[str, str]:
    headers = {"content-type": "application/json"}
    if candidate.provider in ("claude_native", "anthropic"):
        headers["anthropic-version"] = "2023-06-01"
    if secret is not None:
        key_header = _API_KEY_HEADERS.get(candidate.provider)
        if key_header is not None:
            headers[key_header] = secret
        else:
            headers["authorization"] = f"Bearer {secret}"
    return headers


def _gemini_request_url(base_url: str, model: str, *, stream: bool) -> str:
    url = urlsplit(base_url)
    path = url.path.rstrip("/")
    action = "streamGenerateContent" if stream else "generateContent"
    clean_model = model.removeprefix("models/")
    quoted_model = quote(clean_model, safe="")

    if _GEMINI_ACTION_RE.search(path):
        new_path = _GEMINI_ACTION_RE.sub(f":{action}", path)
    elif path.endswith("/models"):
        new_path = f"{path}/{quoted_model}:{action}"
    elif _GEMINI_VERSION_RE.search(path):
        new_path = f"{path}/models/{quoted_model}:{action}"
    else:
        new_path = f"{path}/v1beta/models/{quoted_model}:{action}"

    query_items = parse_qsl(url.query, keep_blank_values=True)
    if stream:
        if not any(k == "alt" and v == "sse" for k, v in query_items):
            query_items = [(k, v) for k, v in query_items if k != "alt"]
            query_items.append(("alt", "sse"))
    else:
        query_items = [(k, v) for k, v in query_items if not (k == "alt" and v == "sse")]
    new_query = urlencode(query_items)
    return url._replace(path=new_path, query=new_query).geturl()


class PassthroughAdapter:
    """Set candidate overrides without translating unrelated protocol fields."""

    name = "passthrough"

    def prepare_request(
        self, candidate: CandidateSpec, dialect: str, payload: Mapping[str, Any], *, secret: str | None = None
    ) -> ProviderRequest:
        body = deepcopy(dict(payload))
        body["model"] = candidate.model
        if candidate.effort is not None:
            container = _NESTED_EFFORT.get(dialect)
            if container is None:
                body["reasoning_effort"] = candidate.effort
            else:
                existing = body.get(container)
                if existing is not None and not isinstance(existing, Mapping):
                    raise ValueError(f"{container} must be a mapping to apply the configured effort.")
                body[container] = {**(existing or {}), "effort": candidate.effort}

        return ProviderRequest(
            url=request_url(candidate.base_url, dialect),
            headers=_auth_headers(candidate, secret=secret),
            body=body,
            dialect=dialect,
            candidate_id=candidate.id,
        )

    def decode_json(
        self, client_dialect: str, upstream_body: Mapping[str, Any], model: str
    ) -> dict[str, Any]:
        _ = (client_dialect, model)
        return dict(upstream_body)

    def create_stream_translator(self, client_dialect: str, model: str) -> Any | None:
        _ = (client_dialect, model)
        return None


class _TranslatingAdapter:
    """Shared base for adapters translating Anthropic payloads to another wire dialect."""

    name: str = ""
    _target_dialect: str = ""

    def _translate(self, payload: Mapping[str, Any], candidate: CandidateSpec) -> dict[str, Any]:
        raise NotImplementedError

    def _decode_to_anthropic(self, upstream_body: Mapping[str, Any], model: str) -> dict[str, Any]:
        raise NotImplementedError

    def _new_anthropic_stream_translator(self, model: str) -> Any:
        raise NotImplementedError

    def prepare_request(
        self, candidate: CandidateSpec, dialect: str, payload: Mapping[str, Any], *, secret: str | None = None
    ) -> ProviderRequest:
        if dialect == self._target_dialect:
            return PassthroughAdapter().prepare_request(candidate, dialect, payload, secret=secret)
        return ProviderRequest(
            url=request_url(candidate.base_url, self._target_dialect),
            headers=_auth_headers(candidate, secret=secret),
            body=self._translate(payload, candidate),
            dialect=self._target_dialect,
            candidate_id=candidate.id,
        )

    def decode_json(
        self, client_dialect: str, upstream_body: Mapping[str, Any], model: str
    ) -> dict[str, Any]:
        if client_dialect == "anthropic":
            return self._decode_to_anthropic(upstream_body, model)
        return dict(upstream_body)

    def create_stream_translator(self, client_dialect: str, model: str) -> Any | None:
        if client_dialect == "anthropic":
            return self._new_anthropic_stream_translator(model)
        return None


class OpenAIChatAdapter(_TranslatingAdapter):
    """Translate Anthropic Messages payloads into OpenAI Chat Completions requests."""

    name = "openai_chat"
    _target_dialect = "openai"

    def _translate(self, payload: Mapping[str, Any], candidate: CandidateSpec) -> dict[str, Any]:
        body = anthropic_to_openai_chat(payload, model=candidate.model, effort=candidate.effort)
        if candidate.provider == "gemini":
            body.pop("tool_choice", None)
        return body

    def _decode_to_anthropic(self, upstream_body: Mapping[str, Any], model: str) -> dict[str, Any]:
        return openai_chat_to_anthropic(upstream_body, model=model)

    def _new_anthropic_stream_translator(self, model: str) -> OpenAIChatSseToAnthropic:
        return OpenAIChatSseToAnthropic(model=model)


class OpenAIResponsesAdapter(_TranslatingAdapter):
    """Translate Anthropic Messages payloads into OpenAI Responses API requests."""

    name = "openai_responses"
    _target_dialect = "responses"

    def _translate(self, payload: Mapping[str, Any], candidate: CandidateSpec) -> dict[str, Any]:
        return anthropic_to_openai_responses(payload, model=candidate.model, effort=candidate.effort)

    def _decode_to_anthropic(self, upstream_body: Mapping[str, Any], model: str) -> dict[str, Any]:
        return openai_responses_to_anthropic(upstream_body, model=model)

    def _new_anthropic_stream_translator(self, model: str) -> OpenAIResponsesSseToAnthropic:
        return OpenAIResponsesSseToAnthropic(model=model)


class GeminiAdapter:
    """Translate Anthropic Messages payloads into Google Gemini generateContent requests."""

    name = "gemini"

    def prepare_request(
        self, candidate: CandidateSpec, dialect: str, payload: Mapping[str, Any], *, secret: str | None = None
    ) -> ProviderRequest:
        if dialect == "gemini":
            body = deepcopy(dict(payload))
        else:
            body = anthropic_to_gemini(payload, model=candidate.model)
        stream = bool(payload.get("stream", False))
        return ProviderRequest(
            url=_gemini_request_url(candidate.base_url, candidate.model, stream=stream),
            headers=_auth_headers(candidate, secret=secret),
            body=body,
            dialect="gemini",
            candidate_id=candidate.id,
        )

    def decode_json(
        self, client_dialect: str, upstream_body: Mapping[str, Any], model: str
    ) -> dict[str, Any]:
        if client_dialect == "anthropic":
            return gemini_to_anthropic(upstream_body, model=model)
        return dict(upstream_body)

    def create_stream_translator(self, client_dialect: str, model: str) -> GeminiSseToAnthropic | None:
        if client_dialect == "anthropic":
            return GeminiSseToAnthropic(model=model)
        return None


class ProviderRegistry:
    """Dispatch a request to one named adapter, or to lossless passthrough."""

    def __init__(self) -> None:
        self._adapters: dict[str, ProviderAdapter] = {}
        self._default = PassthroughAdapter()

    def register(self, adapter: ProviderAdapter) -> None:
        if not isinstance(adapter.name, str) or not adapter.name:
            raise ValueError("Adapter name must be a nonempty string.")
        self._adapters[adapter.name] = adapter

    def get(self, provider: str) -> ProviderAdapter:
        return self._adapters.get(provider, self._default)

    def resolve_adapter(self, candidate: CandidateSpec) -> ProviderAdapter:
        """Select adapter by explicit candidate wire_dialect first, then candidate provider."""
        if candidate.wire_dialect != "passthrough":
            adapter = self._adapters.get(candidate.wire_dialect)
            if adapter is not None:
                return adapter
        return self.get(candidate.provider)

    def prepare(
        self, candidate: CandidateSpec, dialect: str, payload: Mapping[str, Any], *, secret: str | None = None
    ) -> ProviderRequest:
        return self.resolve_adapter(candidate).prepare_request(candidate, dialect, payload, secret=secret)


def build_default_provider_registry() -> ProviderRegistry:
    """Return a ProviderRegistry populated with translating adapters while keeping claude_native lossless."""
    registry = ProviderRegistry()
    registry.register(OpenAIChatAdapter())
    registry.register(OpenAIResponsesAdapter())
    registry.register(GeminiAdapter())
    return registry
