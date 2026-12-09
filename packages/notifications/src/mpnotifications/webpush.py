"""Web Push message encryption (RFC 8291 / RFC 8188 aes128gcm) and VAPID signing (RFC 8292).

The primitives come from ``cryptography`` (ECDH P-256, HKDF-SHA256, AES-128-GCM,
ECDSA P-256). ``pywebpush``/``py-vapid``/``http_ece`` would add three dependencies
for the same primitives, and their VAPID helpers load keys from paths instead of
the credential broker; the payload and token formats here are fixed by the RFCs
and verified against the RFC 8291 section 5 test vector in the package tests.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mpcore.credentials import SecretValue
from mpcore.fs import write_file_locked
from mpcore.http_guard import EgressDecision, create_pinned_transport

RECORD_SIZE = 4096
DEFAULT_TTL_SECONDS = 86_400
DEFAULT_URGENCY = "high"
VAPID_TOKEN_LIFETIME_S = 12 * 3600
_SALT_BYTES = 16
_URGENCIES = frozenset({"very-low", "low", "normal", "high"})


def b64url_decode(value: str | bytes) -> bytes:
    """Decode unpadded base64url text as used by Web Push keys and JWT segments."""
    raw = value.encode("ascii") if isinstance(value, str) else value
    return base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))


def b64url_encode(data: bytes) -> str:
    """Encode bytes as unpadded base64url text."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _uncompressed_point(public_key: ec.EllipticCurvePublicKey) -> bytes:
    return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt_payload(
    payload: bytes | str,
    ua_public_b64: str,
    auth_secret_b64: str,
    *,
    as_private_key: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """Encrypt one Web Push message into a single aes128gcm record (RFC 8291 section 3.4).

    ``as_private_key`` and ``salt`` exist only for deterministic test vectors; production
    calls must leave them unset so every message uses a fresh key pair and salt.
    """
    ua_public = b64url_decode(ua_public_b64)
    auth_secret = b64url_decode(auth_secret_b64)
    if len(auth_secret) != 16:
        raise ValueError("Web Push auth secret must decode to 16 bytes.")
    if salt is not None and len(salt) != _SALT_BYTES:
        raise ValueError("Web Push salt must be 16 bytes.")
    as_private = as_private_key or ec.generate_private_key(ec.SECP256R1())
    as_public = _uncompressed_point(as_private.public_key())
    shared = as_private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public))
    ikm = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=auth_secret, info=b"WebPush: info\x00" + ua_public + as_public,
    ).derive(shared)
    record_salt = salt if salt is not None else os.urandom(_SALT_BYTES)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=record_salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=record_salt, info=b"Content-Encoding: nonce\x00").derive(ikm)
    plaintext = payload.encode("utf-8") if isinstance(payload, str) else payload
    if len(plaintext) + 1 + 16 > RECORD_SIZE:
        raise ValueError("Web Push payload exceeds one aes128gcm record.")
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    return record_salt + struct.pack("!IB", RECORD_SIZE, len(as_public)) + as_public + ciphertext


@dataclass(frozen=True)
class VapidKey:
    """Parsed VAPID signing key and its base64url uncompressed public point."""

    private_key: ec.EllipticCurvePrivateKey
    public_key_b64: str


def load_vapid_key(secret: SecretValue | bytes) -> VapidKey:
    """Parse a PEM (PKCS#8 or SEC1) P-256 private key into a VapidKey."""
    raw = secret.reveal().encode("utf-8") if isinstance(secret, SecretValue) else secret
    try:
        key = serialization.load_pem_private_key(raw, password=None)
    except (ValueError, TypeError):
        raise ValueError("VAPID key is not a PEM-encoded private key.") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("VAPID key must be an EC P-256 private key.")
    return VapidKey(key, b64url_encode(_uncompressed_point(key.public_key())))


def vapid_authorization(endpoint: str, key: VapidKey, subject: str, *, now: float) -> str:
    """Return the ``vapid t=<jwt>, k=<public key>`` Authorization value for one push service origin."""
    parts = urlsplit(endpoint)
    if not parts.scheme or not parts.netloc:
        raise ValueError("Push endpoint must be an absolute URL.")
    header = b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(now) + VAPID_TOKEN_LIFETIME_S, "sub": subject}
    signing_input = header + "." + b64url_encode(json.dumps(claims, separators=(",", ":")).encode())
    r, s = decode_dss_signature(key.private_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    token = signing_input + "." + b64url_encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={key.public_key_b64}"


def generate_vapid_key_file(path: Path | str) -> str:
    """Create a new 0600 PEM VAPID key at a path that must not exist; return its public key.

    Rotating the key invalidates every existing browser subscription, so this never
    overwrites an existing file.
    """
    private_key = ec.generate_private_key(ec.SECP256R1())
    pem = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    )
    write_file_locked(Path(path), pem, mode="create_exclusive", file_mode=0o600)
    return b64url_encode(_uncompressed_point(private_key.public_key()))


class WebPushSender:
    """PushSender: encrypt, sign, and POST one message over a transport pinned to vetted IPs.

    Returns ``(status, detail)`` where ``detail`` is at most 200 characters of a non-2xx
    response body (push services explain rejections there); transport failures raise.
    """

    def __init__(
        self,
        *,
        subject: str | Callable[[], str],
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        urgency: str = DEFAULT_URGENCY,
        timeout_s: float = 10.0,
        verify: Any = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if callable(subject):
            self._subject_fn: Callable[[], str] | None = subject
            self._subject_static: str | None = None
        else:
            if not isinstance(subject, str) or not subject.startswith(("mailto:", "https://")):
                raise ValueError("VAPID subject must be a mailto: or https: URI.")
            self._subject_fn = None
            self._subject_static = subject
        if type(ttl_seconds) is not int or ttl_seconds < 0:
            raise ValueError("ttl_seconds must be a nonnegative integer.")
        if urgency not in _URGENCIES:
            raise ValueError("urgency must be one of very-low, low, normal, high.")
        self._ttl = ttl_seconds
        self._urgency = urgency
        self._timeout = float(timeout_s)
        self._verify = verify
        self._clock = clock

    @property
    def subject(self) -> str:
        """Return the VAPID ``sub`` claim this sender signs with (resolving lazily when callable)."""
        if self._subject_fn is None:
            assert self._subject_static is not None
            return self._subject_static
        resolved = self._subject_fn()
        if not isinstance(resolved, str) or not resolved.startswith(("mailto:", "https://")):
            raise ValueError("VAPID subject must be a mailto: or https: URI.")
        return resolved

    def __call__(
        self, sub: Mapping[str, Any], body: bytes, secret: SecretValue, resolved_ips: Sequence[str],
    ) -> tuple[int, str]:
        key = load_vapid_key(secret)
        endpoint = sub["endpoint"]
        keys = sub["keys"]
        content = encrypt_payload(body, keys["p256dh"], keys["auth"])
        headers = {
            "Authorization": vapid_authorization(endpoint, key, self.subject, now=self._clock()),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(self._ttl),
            "Urgency": self._urgency,
        }
        parts = urlsplit(endpoint)
        decision = EgressDecision(
            allowed=True,
            reason="pinned",
            url=endpoint,
            scheme=parts.scheme.lower(),
            hostname=(parts.hostname or "").rstrip(".").lower(),
            port=parts.port or 443,
            resolved_ips=tuple(resolved_ips),
        )
        transport = create_pinned_transport(decision, verify=self._verify)
        with httpx.Client(transport=transport, timeout=self._timeout, follow_redirects=False, trust_env=False) as client:
            response = client.post(endpoint, content=content, headers=headers)
            detail = "" if response.is_success else response.text[:200]
        return response.status_code, detail
