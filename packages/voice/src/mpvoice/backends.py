"""Upstream voice backends: AIStudio2API speech (TTS/STT), the gateway Messages API, and credential lookup."""

from __future__ import annotations

from collections.abc import Callable
import io
from typing import Any, Literal
import wave

import httpx
import yaml

from mpcore.credentials import CredentialBroker, SecretRef, SecretValue

SAMPLE_RATE_HZ = 24_000
_HOTWORD_LIMIT = 24


class SpeechKeyMissing(RuntimeError):
    """The AIStudio2API key is not configured or not readable; no request is sent."""


def pcm24k_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE_HZ) -> bytes:
    """Wrap mono PCM16 little-endian samples in a WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(pcm)
    return buf.getvalue()


def cpa_client_key(config_text: str) -> str:
    """Return the first CPA client key: ``access.api-keys`` for config-version >= 8, else top-level ``api-keys``."""
    try:
        doc = yaml.safe_load(config_text)
    except yaml.YAMLError:
        return ""
    if not isinstance(doc, dict):
        return ""
    try:
        version = int(doc.get("config-version") or 0)
    except (TypeError, ValueError):
        version = 0
    if version >= 8:
        access = doc.get("access")
        keys = access.get("api-keys") if isinstance(access, dict) else None
    else:
        keys = doc.get("api-keys")
    if isinstance(keys, list):
        for key in keys:
            if isinstance(key, (str, int)) and str(key).strip():
                return str(key).strip()
    return ""


class SecretSource:
    """Resolve one SecretRef on demand; ``cpa_config`` extracts the client key from a CPA YAML file."""

    def __init__(
        self,
        broker: CredentialBroker,
        ref: SecretRef | None,
        *,
        fmt: Literal["raw", "cpa_config"] = "raw",
    ) -> None:
        self._broker = broker
        self._ref = ref
        self._fmt = fmt

    @property
    def configured(self) -> bool:
        """Report whether a reference is declared (not whether it currently resolves)."""
        return self._ref is not None

    def get(self) -> SecretValue | None:
        """Return the secret, or None when unconfigured, missing, empty, or unreadable."""
        if self._ref is None:
            return None
        try:
            value = self._broker.resolve(self._ref)
        except (OSError, ValueError):
            return None
        if value is None or self._fmt == "raw":
            return value
        key = cpa_client_key(value.reveal())
        return SecretValue(key) if key else None


class SpeechBackend:
    """AIStudio2API OpenAI-compatible speech endpoints: 24 kHz PCM TTS and WAV transcription."""

    def __init__(
        self,
        *,
        base_url: str,
        tts_model: str,
        tts_voice: str,
        stt_model: str,
        api_key: Callable[[], SecretValue | None],
        hotword_hint: str = "{words}",
        missing_key_message: str = "Speech API key is not configured.",
        tts_timeout_s: float = 20.0,
        stt_timeout_s: float = 25.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._tts_model = tts_model
        self._tts_voice = tts_voice
        self._stt_model = stt_model
        self._api_key = api_key
        self._hint = hotword_hint
        self._missing = missing_key_message
        self._tts_timeout = tts_timeout_s
        self._stt_timeout = stt_timeout_s
        self._transport = transport

    def _bearer(self) -> dict[str, str]:
        key = self._api_key()
        if key is None:
            raise SpeechKeyMissing(self._missing)
        return {"Authorization": f"Bearer {key.reveal()}"}

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False, transport=self._transport)

    def synthesize(self, text: str) -> bytes:
        """Return raw 24 kHz mono PCM16 for already-sanitized speech text (empty text returns b"")."""
        if not text:
            return b""
        body = {"model": self._tts_model, "input": text, "voice": self._tts_voice, "response_format": "pcm"}
        with self._client(self._tts_timeout) as client:
            response = client.post(f"{self._base}/v1/audio/speech", json=body, headers=self._bearer())
            response.raise_for_status()
            return response.content

    def transcribe(self, pcm: bytes, hotwords: list[str] | None = None) -> str:
        """Transcribe 24 kHz PCM16 with an optional hot-word prompt; return stripped text."""
        if not pcm:
            return ""
        data = {"model": self._stt_model}
        if hotwords:
            data["prompt"] = self._hint.format(words=", ".join(hotwords[:_HOTWORD_LIMIT]))
        files = {"file": ("speech.wav", pcm24k_to_wav(pcm), "audio/wav")}
        with self._client(self._stt_timeout) as client:
            response = client.post(
                f"{self._base}/v1/audio/transcriptions", data=data, files=files, headers=self._bearer(),
            )
            response.raise_for_status()
            payload = response.json()
        return str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""


class GatewayClient:
    """Anthropic Messages API client for the local gateway (front desk brain, recap, headlines)."""

    def __init__(
        self,
        url: str,
        *,
        client_label: str = "workspace",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = url
        self._label = client_label
        self._transport = transport

    def complete(self, body: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """POST one Messages request and return the decoded JSON response."""
        headers = {"x-api-key": self._label, "anthropic-version": "2023-06-01"}
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False, transport=self._transport) as client:
            response = client.post(self._url, json=body, headers=headers)
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Gateway returned a non-object response.")
        return data

    def text(self, prompt: str, *, model: str, max_tokens: int, timeout: float) -> str:
        """Send one user prompt and return the concatenated text blocks."""
        data = self.complete(
            {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]},
            timeout=timeout,
        )
        return "".join(
            block.get("text", "") for block in data.get("content") or []
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
