"""Shared contract for UCP egress proxy environment variables and child-process cleanup.

Claude Code runs in UCP mode with ``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY`` pointed at the
local UCP frontdoor and ``NODE_EXTRA_CA_CERTS`` pointed at the frontdoor's local CA cert so all
process egress stays filtered through the frontdoor. Child processes that should talk directly
to external services (managed-Python stdio MCP servers and zsh Bash commands) inherit those
variables; they identify and strip only the managed UCP values using ``MACTRL_UCP_EGRESS_PROXY``
as a sentinel so any user-configured proxy or corporate CA remains untouched.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping
from pathlib import Path

from .paths import state_dir

SENTINEL_ENV = "MACTRL_UCP_EGRESS_PROXY"
PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
NO_PROXY_ENV_KEYS: tuple[str, ...] = ("NO_PROXY", "no_proxy")
DEFAULT_NO_PROXY = "127.0.0.1,localhost,::1"
EXTRA_CA_ENV = "NODE_EXTRA_CA_CERTS"
CA_DIR_NAME = "frontdoor-ca"
CA_CERT_FILENAME = "ca.pem"
CA_PATH_SUFFIX = f"/{CA_DIR_NAME}/{CA_CERT_FILENAME}"


def egress_ca_path(
    *,
    data_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> Path:
    """Resolve the host path of the frontdoor's local egress CA certificate (``ca.pem``)."""
    root = (
        Path(os.path.abspath(Path(data_root).expanduser()))
        if data_root is not None
        else state_dir(env=env, home=home) / "containers"
    )
    return root / CA_DIR_NAME / CA_CERT_FILENAME


def egress_settings_env(
    gateway_url: str,
    *,
    ca_cert: Path | str | None = None,
    data_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> dict[str, str]:
    """Return the non-secret ``settings.json`` ``env`` map enabling UCP egress filtering."""
    proxy = gateway_url.strip().rstrip("/")
    cert = (
        Path(os.path.abspath(Path(ca_cert).expanduser()))
        if ca_cert is not None
        else egress_ca_path(data_root=data_root, env=env, home=home)
    )
    return {
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "ALL_PROXY": proxy,
        "NO_PROXY": DEFAULT_NO_PROXY,
        SENTINEL_ENV: proxy,
        EXTRA_CA_ENV: str(cert),
    }


def strip_egress_proxy_env(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Strip managed UCP egress proxy variables from ``environ`` while preserving user proxies.

    Only keys matching the ``MACTRL_UCP_EGRESS_PROXY`` sentinel (plus our default ``NO_PROXY`` and
    ``/frontdoor-ca/ca.pem`` CA path) are removed. Returns the removed variable names in stable order.
    """
    target = os.environ if environ is None else environ
    raw_sentinel = target.get(SENTINEL_ENV)
    sentinel = raw_sentinel.strip() if isinstance(raw_sentinel, str) else ""
    removed: list[str] = []

    if sentinel:
        for key in PROXY_ENV_KEYS:
            val = target.get(key)
            if isinstance(val, str) and val.strip() == sentinel:
                del target[key]
                removed.append(key)
        for key in NO_PROXY_ENV_KEYS:
            val = target.get(key)
            if isinstance(val, str) and val.strip() == DEFAULT_NO_PROXY:
                del target[key]
                removed.append(key)

    ca_val = target.get(EXTRA_CA_ENV)
    if isinstance(ca_val, str) and ca_val.strip().replace("\\", "/").endswith(CA_PATH_SUFFIX):
        del target[EXTRA_CA_ENV]
        removed.append(EXTRA_CA_ENV)

    if SENTINEL_ENV in target:
        del target[SENTINEL_ENV]
        removed.append(SENTINEL_ENV)

    return removed
