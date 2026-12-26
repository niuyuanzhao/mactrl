"""Tests for mpcore.egress_proxy and the site-level .pth cleanup hook."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys

from mpcore import egress_proxy as ep

_CORE_ROOT = Path(__file__).resolve().parents[1]


def test_egress_ca_path_and_settings_env(tmp_path: Path) -> None:
    env = {"MACTRL_STATE_DIR": str(tmp_path / "state")}
    ca = ep.egress_ca_path(env=env)
    assert ca == tmp_path / "state" / "containers" / "frontdoor-ca" / "ca.pem"

    custom_root = tmp_path / "custom-containers"
    assert ep.egress_ca_path(data_root=custom_root) == custom_root / "frontdoor-ca" / "ca.pem"

    settings_env = ep.egress_settings_env("http://127.0.0.1:9223/", env=env)
    assert settings_env == {
        "HTTP_PROXY": "http://127.0.0.1:9223",
        "HTTPS_PROXY": "http://127.0.0.1:9223",
        "ALL_PROXY": "http://127.0.0.1:9223",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "MACTRL_UCP_EGRESS_PROXY": "http://127.0.0.1:9223",
        "NODE_EXTRA_CA_CERTS": str(ca),
    }


def test_strip_egress_proxy_env_cleans_only_sentinel_matching_values() -> None:
    proxy = "http://127.0.0.1:9223"
    managed = {
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "ALL_PROXY": proxy,
        "http_proxy": proxy,
        "https_proxy": proxy,
        "all_proxy": proxy,
        "NO_PROXY": ep.DEFAULT_NO_PROXY,
        "no_proxy": ep.DEFAULT_NO_PROXY,
        "NODE_EXTRA_CA_CERTS": "/var/lib/mactrl/containers/frontdoor-ca/ca.pem",
        "MACTRL_UCP_EGRESS_PROXY": proxy,
        "PATH": "/usr/bin",
    }
    removed = ep.strip_egress_proxy_env(managed)
    assert set(removed) == {
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "all_proxy",
        "NO_PROXY", "no_proxy", "NODE_EXTRA_CA_CERTS",
        "MACTRL_UCP_EGRESS_PROXY",
    }
    assert managed == {"PATH": "/usr/bin"}

    # User-configured proxy, custom NO_PROXY, and custom CA are preserved even when sentinel is present.
    mixed = {
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "NO_PROXY": "corp.example,127.0.0.1",
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/corp-ca.pem",
        "MACTRL_UCP_EGRESS_PROXY": proxy,
    }
    removed_mixed = ep.strip_egress_proxy_env(mixed)
    assert set(removed_mixed) == {"HTTP_PROXY", "MACTRL_UCP_EGRESS_PROXY"}
    assert mixed == {
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "NO_PROXY": "corp.example,127.0.0.1",
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/corp-ca.pem",
    }

    # Without sentinel, user proxy vars stay untouched.
    user_only = {
        "HTTPS_PROXY": proxy,
        "NO_PROXY": ep.DEFAULT_NO_PROXY,
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/corp-ca.pem",
    }
    assert ep.strip_egress_proxy_env(user_only) == []
    assert user_only == {
        "HTTPS_PROXY": proxy,
        "NO_PROXY": ep.DEFAULT_NO_PROXY,
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/corp-ca.pem",
    }


def test_pth_hook_strips_proxy_at_startup_and_is_inert_without_sentinel(tmp_path: Path) -> None:
    """Real Python startup processes the shipped .pth line via site.addsitedir."""
    # The shipped values come from setup.py itself, read without running setup().
    shipped = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse((_CORE_ROOT / "setup.py").read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }

    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / shipped["PTH_FILENAME"]).write_text(shipped["PTH_CONTENT"], encoding="utf-8")

    core_src = str(_CORE_ROOT / "src")
    probe_code = (
        "import json, os, site, sys\n"
        f"site.addsitedir({str(site_dir)!r})\n"
        "keys = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'NODE_EXTRA_CA_CERTS', 'MACTRL_UCP_EGRESS_PROXY')\n"
        "print(json.dumps({k: os.environ.get(k) for k in keys} | {'loaded': 'mpcore.egress_proxy' in sys.modules}))\n"
    )

    # 1. With sentinel: managed proxy vars are stripped; user HTTPS_PROXY override stays.
    env_active = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": core_src,
        "HTTP_PROXY": "http://127.0.0.1:9223",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "ALL_PROXY": "http://127.0.0.1:9223",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "NODE_EXTRA_CA_CERTS": "/tmp/mactrl/frontdoor-ca/ca.pem",
        "MACTRL_UCP_EGRESS_PROXY": "http://127.0.0.1:9223",
    }
    res1 = subprocess.run([sys.executable, "-S", "-c", probe_code], env=env_active, capture_output=True, text=True, check=True)
    data1 = json.loads(res1.stdout)
    assert data1["HTTP_PROXY"] is None
    assert data1["ALL_PROXY"] is None
    assert data1["NO_PROXY"] is None
    assert data1["NODE_EXTRA_CA_CERTS"] is None
    assert data1["MACTRL_UCP_EGRESS_PROXY"] is None
    assert data1["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert data1["loaded"] is True

    # 2. Without sentinel: zero mpcore import and user proxy untouched.
    env_idle = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": core_src,
        "HTTPS_PROXY": "http://127.0.0.1:9223",
    }
    res2 = subprocess.run([sys.executable, "-S", "-c", probe_code], env=env_idle, capture_output=True, text=True, check=True)
    data2 = json.loads(res2.stdout)
    assert data2["HTTPS_PROXY"] == "http://127.0.0.1:9223"
    assert data2["loaded"] is False
