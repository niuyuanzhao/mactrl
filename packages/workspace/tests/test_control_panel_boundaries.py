"""Boundary and optional-plugin degradation tests for mpworkspace.control_panel (P-07, P-06, P-05, D-40)."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

import pytest

from mpworkspace.control_panel import claude as cp_claude
from mpworkspace.control_panel import colab as cp_colab
from mpworkspace.control_panel import settings as cp_settings
from mpworkspace.control_panel import validators as cp_validators
from mpworkspace.control_panel import vpn as cp_vpn
from mpworkspace.control_panel.policy_io import RoutesFile


def test_p07_control_panel_colab_reexports_mpcolab_ccu_store_and_degrades_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-07: CcuStore is owned by mpcolab.ccu_history and guarded in mpworkspace.control_panel.colab."""
    from mpcolab.ccu_history import CcuStore as CanonicalCcuStore

    assert cp_colab.CcuStore is CanonicalCcuStore
    opened = cp_colab.open_ccu_store(tmp_path / "ccu.sqlite3")
    assert isinstance(opened, CanonicalCcuStore)
    opened.close()

    # Simulate mpcolab not installed: open_ccu_store returns None and ColabService degrades cleanly.
    monkeypatch.setattr(cp_colab, "CcuStore", None)
    assert cp_colab.open_ccu_store(tmp_path / "absent.sqlite3") is None
    svc = cp_colab.ColabService(
        cp_colab.ColabSettings(),
        registry=None,
        dispatcher=None,
        ccu=None,
        unavailable_reason="colab plugin is not installed",
    )
    assert svc.configured is False
    reply = asyncio.run(svc.status({}))
    assert reply.status == 200
    assert reply.body["state"] == "unconfigured"
    assert "not installed" in (reply.body["detail"] or "")


def test_d40_p06_vpn_uses_standalone_vpnbox_and_degrades_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-40 & P-06: vpn.py imports standalone vpnbox.manage and degrades cleanly when absent."""
    assert cp_vpn._MANAGE_MODULES == ("vpnbox.manage",)
    profiles = tmp_path / "profiles.conf"
    profiles.write_text("", encoding="utf-8")

    # 1. Standalone vpnbox.manage is loaded cleanly when installed.
    fake_vpnbox = ModuleType("vpnbox.manage")
    fake_tunnel = type("Tunnel", (), {"name": "work", "container": "vpn-work", "poke_host": "127.0.0.1", "poke_port": 1})()
    fake_vpnbox.tunnel_profiles = lambda path: {"work": fake_tunnel}  # type: ignore[attr-defined]
    fake_vpnbox.ctrl_dial = lambda name, **kw: f"dialing:{name}"  # type: ignore[attr-defined]

    def import_prefer_vpnbox(name: str) -> Any:
        if name == "vpnbox.manage":
            return fake_vpnbox
        raise AssertionError(f"unexpected import {name}")

    monkeypatch.setattr(cp_vpn.importlib, "import_module", import_prefer_vpnbox)
    svc = cp_vpn.VpnService(cp_vpn.VpnSettings(profiles_file=profiles))
    assert svc.tunnel_names == ["work"]
    assert cp_vpn._default_ctrl_dial("work", port=None, connect_timeout=1.0, timeout=2.0) == "dialing:work"

    # 2. Not installed -> clean degraded empty card and None ctrl_dial (zero crash).
    def import_absent(name: str) -> Any:
        raise ModuleNotFoundError(f"No module named {name!r}")

    monkeypatch.setattr(cp_vpn.importlib, "import_module", import_absent)
    svc_absent = cp_vpn.VpnService(cp_vpn.VpnSettings(profiles_file=profiles))
    assert svc_absent.tunnel_names == []
    status_reply = asyncio.run(svc_absent.status({}))
    assert status_reply.status == 200
    assert status_reply.body["tunnels"] == []
    assert cp_vpn._default_ctrl_dial("work", port=None, connect_timeout=1.0, timeout=2.0) is None


def test_p06_searchrag_validators_degrade_to_policy_unavailable_when_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P-06: missing mpsearchrag.policy raises PolicyUnavailable instead of leaking ImportError."""
    def fail_import(name: str) -> Any:
        if name.startswith("mpsearchrag"):
            raise ModuleNotFoundError("No module named 'mpsearchrag'")
        return importlib.import_module(name)

    monkeypatch.setattr(cp_validators.importlib, "import_module", fail_import)
    with pytest.raises(cp_validators.PolicyUnavailable) as exc1:
        cp_validators.searxng_rag_rerank_model_fields()
    assert exc1.value.kind == "ModuleNotFoundError"
    with pytest.raises(cp_validators.PolicyUnavailable) as exc2:
        cp_validators.searxng_rag_policy_validator(b"{}")
    assert exc2.value.kind == "ModuleNotFoundError"


def test_p06_claude_panel_degrades_when_mpclaude_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-06: ClaudePanel state() and _registry_op() degrade cleanly when mpclaude is not importable."""
    real_import = importlib.import_module

    def fail_mpclaude(name: str) -> Any:
        if name.startswith("mpclaude"):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real_import(name)

    monkeypatch.setattr(cp_claude.importlib, "import_module", fail_mpclaude)
    monkeypatch.setattr(cp_claude.pkgutil, "resolve_name", lambda spec: (_ for _ in ()).throw(ModuleNotFoundError(spec)))

    panel = cp_claude.ClaudePanel(
        cp_settings.ClaudeSection(config_dir=tmp_path),
        RoutesFile(None, lambda data: {}),
        env={"HOME": str(tmp_path)},
    )
    st = panel.state()
    assert st["specs_ok"] is False
    assert st["hooks"] == []
    rc, detail = panel._registry_op("demo", {"type": "http", "url": "http://127.0.0.1:9"}, remove=False)
    assert rc is None
    assert "not installed" in detail


def test_p1_25_gateway_validators_degrade_to_policy_unavailable_when_mpgateway_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-25 (P-05): missing mpgateway raises PolicyUnavailable cleanly without crashing mpworkspace."""
    real_import = importlib.import_module

    def fail_mpgateway(name: str) -> Any:
        if name == "mpgateway" or name.startswith("mpgateway."):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real_import(name)

    monkeypatch.setattr(cp_validators.importlib, "import_module", fail_mpgateway)
    for fn in (
        lambda: cp_validators.gateway_routes_validator(b"routes: {}\n"),
        lambda: cp_validators.gateway_policy_validator("compaction_policy")(b"{}"),
        lambda: cp_validators.gateway_policy_validator("decision_policy")(b"{}"),
        lambda: cp_validators.cpa_overrides_validator(b"{}"),
        lambda: cp_validators.agy_safety_policy_validator(b"{}"),
        lambda: cp_validators.agy_safety_policy_metadata(),
        lambda: cp_validators.agy_safety_guarded_channel(),
    ):
        with pytest.raises(cp_validators.PolicyUnavailable) as exc:
            fn()
        assert exc.value.kind == "ModuleNotFoundError"
