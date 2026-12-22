"""Upstream credentials for the bridge, resolved through the core credential broker; never logged."""

from __future__ import annotations

import io
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass

from dotenv import dotenv_values

from mpcore.credentials import CredentialBroker, SecretRef


@dataclass(frozen=True)
class KeySnapshot:
    """Single point-in-time snapshot of all bridge upstream credentials."""

    aistudio_key: str = ""
    cpa_key: str = ""
    vertex_vk: str = ""


class BridgeKeys:
    """AI Studio proxy key, CPA client key and Vertex virtual key from env overrides or mounted files."""

    def __init__(self, environ: Mapping[str, str] | None = None, broker: CredentialBroker | None = None) -> None:
        self._env = dict(os.environ if environ is None else environ)
        self._broker = broker or CredentialBroker(env=self._env)

    def _direct(self, name: str) -> str:
        return (self._env.get(name) or "").strip()

    def aistudio_key(self) -> str:
        """PROXY_API_KEY from the AI Studio bridge env file (cached by mtime), unless AISTUDIO_API_KEY is set."""
        direct = self._direct("AISTUDIO_API_KEY")
        if direct:
            return direct
        location = (self._env.get("AISTUDIO_ENV_FILE") or "/run/aistudio2api/.env").strip()
        if not location:
            return ""
        try:
            secret = self._broker.resolve(SecretRef(name="aistudio-proxy-key", source="dotenv_key", location=location,
                                                    key="PROXY_API_KEY", cache_by_mtime=True))
        except (OSError, ValueError):
            return ""
        return secret.reveal().strip("\"'") if secret is not None else ""

    def cpa_key(self) -> str:
        """CPA_API_KEY from the host projection, re-read on every call so rotations apply immediately.

        The key is parsed from the same bytes whose trailing newline was verified, so a replacement
        between the completeness check and the parse cannot yield a truncated key.
        """
        direct = self._direct("CPA_API_KEY")
        if direct:
            return direct
        location = (self._env.get("UCP_ENV_FILE") or "").strip()
        if not location:
            return ""
        ref = SecretRef(name="cpa-client-key", source="plain_file", location=location, strip=False)
        try:
            text = self._reveal(ref)
            if not text.endswith("\n"):
                # A stale size on a shared mount can truncate the first read; the writer ends with LF.
                text = self._reveal(ref)
        except (OSError, ValueError):
            return ""
        if not text.endswith("\n"):
            return ""
        value = dotenv_values(stream=io.StringIO(text), interpolate=False).get("CPA_API_KEY")
        return (value or "").strip().strip("\"'")

    def _reveal(self, ref: SecretRef) -> str:
        secret = self._broker.resolve(ref)
        return secret.reveal() if secret is not None else ""

    def vertex_vk(self) -> str:
        """Vertex virtual key: a JSON file with a `value` field, or the raw key text."""
        direct = self._direct("VERTEX_VK")
        if direct:
            return direct
        location = (self._env.get("VERTEX_VK_FILE") or "").strip()
        if not location:
            return ""
        try:
            secret = self._broker.resolve(SecretRef(name="vertex-virtual-key", source="plain_file", location=location,
                                                    cache_by_mtime=True))
        except (OSError, ValueError):
            return ""
        raw = secret.reveal().strip() if secret is not None else ""
        if raw.startswith("{"):
            try:
                document = json.loads(raw)
            except ValueError:
                return ""
            return str(document.get("value") or "").strip() if isinstance(document, dict) else ""
        return raw

    def snapshot(self) -> KeySnapshot:
        """Read all upstream credentials once into an immutable snapshot."""
        return KeySnapshot(
            aistudio_key=self.aistudio_key(),
            cpa_key=self.cpa_key(),
            vertex_vk=self.vertex_vk(),
        )
