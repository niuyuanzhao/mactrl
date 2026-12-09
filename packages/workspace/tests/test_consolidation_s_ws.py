"""Consolidation regression tests for workstream S-WS (S-01, S-15, S-19, S-20, S-37, S-39, S-40, S-41, S-42)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import textwrap
import threading
import time
from typing import Any

import pytest
import yaml
from tornado import web
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.http_guard import IngressPolicy
from mpcore.process import ProcessResult
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.auth import (
    encode_password_record,
    load_or_create_cookie_secret,
    read_password_file,
)
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel import ControlPanelBundle, build_control_panel_service
from mpworkspace.control_panel.gcp_credits import GcpCreditReconciler, load_relay_ops
from mpworkspace.control_panel.hosts import HostsService, HostsSettings, migrate_legacy_hosts_file
from mpworkspace.files import UploadSession, _UPLOAD_UMASK
from mpworkspace.origins import (
    TailnetIdentity,
    _cached_tailnet_identity,
    allowed_origins,
    refresh_server_origins,
    reset_tailnet_cache,
    tailnet_identity,
)
from mpworkspace.proxy.code_owner import CodeOwnerService
from mpworkspace.proxy.gate import _check_embed_only, _check_subport_fetch_metadata
from mpworkspace.proxy.settings import SubPortProxySpec
from mpworkspace.reading import ReadingService
from mpworkspace.reading_migrate import migrate_legacy_reading


def _ok_proc(argv: Any, payload: bytes) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=0, stdout=payload, stderr=b"", timed_out=False, duration_ms=1.0)


def _fail_proc(argv: Any, rc: int = 1) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=b"", stderr=b"not ready", timed_out=False, duration_ms=1.0)


def _config(tmp_path: Path, **extra: Any) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        **extra,
    )


# --- S-01 / D-21 (first half): Tailnet origin negative TTL & 443 / IP / [::1] origins ---


def test_s01_tailnet_negative_cache_expires_and_includes_443_ips_ipv6_loopback(tmp_path: Path) -> None:
    """S-01: Failed boot-time tailscale status must not permanently cache None; 443, IPs, and [::1] are included."""
    reset_tailnet_cache()
    now = [100.0]
    calls = [0]
    dns_name = "macbook.example-tailnet.invalid"
    status_ok = json.dumps({
        "Self": {
            "DNSName": f"{dns_name}.",
            "TailscaleIPs": ["100.64.0.10", "fd7a:115c:a1e0::10"],
        }
    }).encode("utf-8")

    def fake_probe() -> TailnetIdentity:
        calls[0] += 1
        if calls[0] == 1:
            return tailnet_identity(tailscale_bin="/fake/tailscale", runner=lambda argv: _fail_proc(argv))
        return tailnet_identity(tailscale_bin="/fake/tailscale", runner=lambda argv: _ok_proc(argv, status_ok))

    try:
        # First probe at boot fails -> empty identity, cached only for short negative TTL.
        first = _cached_tailnet_identity(clock=lambda: now[0], probe=fake_probe, negative_ttl_s=5.0)
        assert first == TailnetIdentity(dns_name=None, tailscale_ips=())
        assert calls[0] == 1

        # Within negative TTL, cached result is reused without re-probing.
        now[0] = 102.0
        still_empty = _cached_tailnet_identity(clock=lambda: now[0], probe=fake_probe, negative_ttl_s=5.0)
        assert still_empty == TailnetIdentity(dns_name=None, tailscale_ips=())
        assert calls[0] == 1

        # After negative TTL expires, re-probe succeeds without restarting workspace.
        now[0] = 106.0
        recovered = _cached_tailnet_identity(clock=lambda: now[0], probe=fake_probe, negative_ttl_s=5.0)
        assert recovered.dns_name == dns_name
        assert recovered.tailscale_ips == ("100.64.0.10", "fd7a:115c:a1e0::10")
        assert calls[0] == 2

        cfg = _config(tmp_path, public_port=8850)
        origins = allowed_origins(cfg, dns_name=recovered.dns_name, tailscale_ips=recovered.tailscale_ips)
        assert f"https://{dns_name}" in origins
        assert f"https://{dns_name}:8850" in origins
        assert f"https://{dns_name}:8851" in origins
        assert "http://[::1]:8850" in origins
        assert "http://127.0.0.1:8850" in origins
        assert "http://localhost:8850" in origins
        assert "https://100.64.0.10" in origins
        assert "https://100.64.0.10:8850" in origins
        assert "http://100.64.0.10:8850" in origins
        assert "https://[fd7a:115c:a1e0::10]" in origins
        assert "https://[fd7a:115c:a1e0::10]:8850" in origins
    finally:
        reset_tailnet_cache()


def test_s01_tailnet_negative_backoff_doubles_to_cap_and_resets_on_success(tmp_path: Path) -> None:
    """S-01: Consecutive Tailscale failures use capped doubling backoff (5->10->20->40->80->160->300s) and reset on success."""
    reset_tailnet_cache()
    now = [1000.0]
    probe_calls = [0]
    succeed = [False]
    dns_name = "mac.backoff-tailnet.invalid"

    def probe() -> TailnetIdentity:
        probe_calls[0] += 1
        if succeed[0]:
            return TailnetIdentity(dns_name=dns_name, tailscale_ips=("100.64.0.7",))
        return TailnetIdentity()

    cfg = _config(tmp_path, public_port=8850)
    cfg.allowed_origins.update(allowed_origins(cfg, dns_name=None, tailscale_ips=None))
    try:
        expected_ttls = [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0]
        for idx, expected_ttl in enumerate(expected_ttls, start=1):
            # Calling refresh_server_origins(force=False) triggers a probe once the previous TTL has expired.
            assert refresh_server_origins(cfg, probe=probe, clock=lambda: now[0], force=False) is False
            assert probe_calls[0] == idx
            # Background ticks while inside the backoff window must stay cheap (zero new probes).
            now[0] += expected_ttl - 0.5
            assert refresh_server_origins(cfg, probe=probe, clock=lambda: now[0], force=False) is False
            assert probe_calls[0] == idx
            # Advancing past the backoff window allows the next probe.
            now[0] += 0.6

        # First success resets the backoff and switches to positive TTL (300s).
        succeed[0] = True
        assert refresh_server_origins(cfg, probe=probe, clock=lambda: now[0], force=False) is True
        success_calls = probe_calls[0]
        assert f"https://{dns_name}" in cfg.allowed_origins
        now[0] += 299.0
        assert refresh_server_origins(cfg, probe=probe, clock=lambda: now[0], force=False) is False
        assert probe_calls[0] == success_calls

        # A subsequent failure after positive TTL expires starts fresh at 5s (not 300s).
        succeed[0] = False
        now[0] += 2.0
        _cached_tailnet_identity(clock=lambda: now[0], probe=probe)
        after_first_fail = probe_calls[0]
        assert after_first_fail == success_calls + 1
        now[0] += 4.5
        _cached_tailnet_identity(clock=lambda: now[0], probe=probe)
        assert probe_calls[0] == after_first_fail
        now[0] += 1.0
        _cached_tailnet_identity(clock=lambda: now[0], probe=probe)
        assert probe_calls[0] == after_first_fail + 1
    finally:
        reset_tailnet_cache()


def test_s01_extra_host_lan_origins_and_ip_before_dnsname_short_backoff(tmp_path: Path) -> None:
    """P1-16 (S-01): --extra-host / LAN IPs populate allowed_origins; missing dns_name with IPs uses short backoff."""
    from mpworkspace.__main__ import build_arg_parser, build_config

    args = build_arg_parser().parse_args([
        "--docs-root", str(tmp_path / "docs"),
        "--state-dir", str(tmp_path / "state"),
        "--cache-dir", str(tmp_path / "cache"),
        "--host", "127.0.0.1",
        "--port", "8850",
        "--extra-host", "192.168.1.42",
        "--extra-host", "fd00::42",
    ])
    cfg = build_config(args)
    cfg.public_port = 8850
    assert "http://192.168.1.42:8850" in cfg.allowed_origins
    assert "http://[fd00::42]:8850" in cfg.allowed_origins
    assert cfg.extra_hosts == ("192.168.1.42", "fd00::42")

    full_origins = allowed_origins(cfg, dns_name=None, tailscale_ips=None)
    assert "http://192.168.1.42:8850" in full_origins
    assert "http://192.168.1.42:8851" in full_origins
    assert "http://[fd00::42]:8850" in full_origins

    # TailscaleIPs populated BEFORE MagicDNS DNSName must NOT be cached for 300s.
    reset_tailnet_cache()
    now = [100.0]
    calls = [0]

    def staggered_probe() -> TailnetIdentity:
        calls[0] += 1
        if calls[0] == 1:
            return TailnetIdentity(dns_name=None, tailscale_ips=("100.64.0.99",))
        return TailnetIdentity(dns_name="mac.magicdns.invalid", tailscale_ips=("100.64.0.99",))

    try:
        first = _cached_tailnet_identity(clock=lambda: now[0], probe=staggered_probe, negative_ttl_s=5.0)
        assert first.dns_name is None and first.tailscale_ips == ("100.64.0.99",)
        assert calls[0] == 1
        # At +4s still within 5s short backoff.
        now[0] += 4.0
        assert _cached_tailnet_identity(clock=lambda: now[0], probe=staggered_probe, negative_ttl_s=5.0).dns_name is None
        assert calls[0] == 1
        # At +6s (NOT 300s!), re-probes and picks up MagicDNS DNSName.
        now[0] += 2.0
        second = _cached_tailnet_identity(clock=lambda: now[0], probe=staggered_probe, negative_ttl_s=5.0)
        assert second.dns_name == "mac.magicdns.invalid"
        assert calls[0] == 2
    finally:
        reset_tailnet_cache()


def test_s01_refresh_server_origins_updates_live_ingress_without_restart(tmp_path: Path) -> None:
    """S-01: refresh_server_origins updates config.allowed_origins and live app workspace_ingress in place."""
    reset_tailnet_cache()
    try:
        cfg = _config(tmp_path, public_port=8850)
        cfg.allowed_origins.update(allowed_origins(cfg, dns_name=None, tailscale_ips=None))
        app = create_workspace_app(cfg)
        try:
            assert "https://phone-host.tailnet.invalid" not in app.settings["workspace_ingress"].allowed_origins
            changed = refresh_server_origins(
                cfg,
                apps=[app],
                probe=lambda: TailnetIdentity(
                    dns_name="phone-host.tailnet.invalid",
                    tailscale_ips=("100.64.0.42",),
                ),
            )
            assert changed is True
            live = app.settings["workspace_ingress"].allowed_origins
            assert "https://phone-host.tailnet.invalid" in live
            assert "https://phone-host.tailnet.invalid:8850" in live
            assert "https://100.64.0.42:8850" in live
            # Idempotent second refresh returns False when no new origins appear.
            assert refresh_server_origins(
                cfg,
                apps=[app],
                probe=lambda: TailnetIdentity(
                    dns_name="phone-host.tailnet.invalid",
                    tailscale_ips=("100.64.0.42",),
                ),
            ) is False
        finally:
            close_workspace_app(app)
    finally:
        reset_tailnet_cache()


# --- S-15: hosts.yaml non-destructive migration ---


def test_s15_migrate_legacy_hosts_file_and_seeding(tmp_path: Path) -> None:
    """S-15: migrate_legacy_hosts_file copies valid aliases once and never overwrites existing state."""
    legacy = tmp_path / "legacy-hosts.yaml"
    legacy.write_text(
        yaml.safe_dump({
            "hosts": [
                {"alias": "local", "label": "This Mac"},
                {"alias": "gpu-node-1", "label": "GPU Box"},
                {"alias": "-bad-option", "label": "Rejected"},
            ]
        }),
        encoding="utf-8",
    )
    target = tmp_path / "state" / "hosts.yaml"

    dry = migrate_legacy_hosts_file(legacy, target, dry_run=True)
    assert dry == {"status": "would_migrate", "count": 2}
    assert not target.exists()

    first = migrate_legacy_hosts_file(legacy, target)
    assert first == {"status": "migrated", "count": 2}
    hosts = HostsService(HostsSettings(hosts_file=target), mux_dir=tmp_path / "mux").load_hosts()
    assert hosts == [{"alias": "local", "label": "This Mac"}, {"alias": "gpu-node-1", "label": "GPU Box"}]

    # Existing target is never overwritten.
    target.write_text(yaml.safe_dump({"hosts": [{"alias": "custom-only", "label": "Mine"}]}), encoding="utf-8")
    second = migrate_legacy_hosts_file(legacy, target)
    assert second == {"status": "exists", "count": 0}
    assert HostsService(HostsSettings(hosts_file=target), mux_dir=tmp_path / "mux").load_hosts() == [
        {"alias": "custom-only", "label": "Mine"}
    ]


# --- S-19: reading_migrate read_ptr -> preview_open seeding and sha256 doc_key ---


_LEGACY_DDL = (
    "CREATE TABLE read_pos (rel TEXT PRIMARY KEY, v TEXT, t INTEGER, h TEXT)",
    "CREATE TABLE read_ptr (k TEXT PRIMARY KEY, v TEXT, t INTEGER)",
    "CREATE TABLE preview_open (id TEXT PRIMARY KEY, rel TEXT UNIQUE NOT NULL, name TEXT NOT NULL, "
    "abs INTEGER NOT NULL DEFAULT 0, ord INTEGER NOT NULL, rev INTEGER NOT NULL DEFAULT 1, "
    "closed INTEGER NOT NULL DEFAULT 0, opened_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    "CREATE TABLE preview_open_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)",
)


def test_s19_reading_migrate_seeds_preview_open_from_read_ptr_and_links_sha256_doc_key(tmp_path: Path) -> None:
    """S-19: (a) read_ptr-only DB seeds preview_open; (b) hashed read_pos links tab doc_key so read_pos joins."""
    # Case (a): read_ptr only, no preview_open rows, no migrated_ptr marker.
    cfg_a = _config(tmp_path / "case_a")
    paper_a = cfg_a.docs_root / "paper.pdf"
    paper_a.write_bytes(b"%PDF-1.7 paper-a")
    digest_a = hashlib.sha256(paper_a.read_bytes()).hexdigest()
    legacy_a = tmp_path / "case_a" / "tr.db"
    conn = sqlite3.connect(legacy_a)
    try:
        for stmt in _LEGACY_DDL:
            conn.execute(stmt)
        with conn:
            conn.execute("INSERT INTO read_pos VALUES (?, ?, ?, ?)", ("paper.pdf", '{"page": 4}', 2000, digest_a))
            conn.execute(
                "INSERT INTO read_ptr VALUES ('last', ?, 2500)",
                (json.dumps({"rel": "paper.pdf", "name": "Paper A"}),),
            )
    finally:
        conn.close()

    res_a = migrate_legacy_reading(legacy_a, cfg_a)
    assert res_a["preview_open"]["imported"] == 1

    async def check_a() -> None:
        svc = ReadingService(cfg_a)
        try:
            listed = await svc.list_open()
            assert len(listed["items"]) == 1
            item = listed["items"][0]
            assert item["rel"] == "paper.pdf"
            assert item["name"] == "Paper A"
            assert item["doc_key"] == f"sha256:{digest_a}"
            assert item["read_pos"] == {"pos": {"page": 4}, "t": 2000, "ver": None}
        finally:
            svc.close()

    asyncio.run(check_a())

    # Case (b): preview_open populated + hashed read_pos -> tab doc_key resolves to sha256:<hex>.
    cfg_b = _config(tmp_path / "case_b")
    paper_b = cfg_b.docs_root / "notes.pdf"
    paper_b.write_bytes(b"%PDF-1.7 notes-b")
    digest_b = hashlib.sha256(paper_b.read_bytes()).hexdigest()
    legacy_b = tmp_path / "case_b" / "tr.db"
    conn = sqlite3.connect(legacy_b)
    try:
        for stmt in _LEGACY_DDL:
            conn.execute(stmt)
        with conn:
            conn.execute("INSERT INTO read_pos VALUES (?, ?, ?, ?)", ("notes.pdf", '{"page": 9}', 3000, digest_b))
            conn.execute(
                "INSERT INTO preview_open VALUES (?, ?, ?, 0, 1, 2, 0, 1000, 1500)",
                (hashlib.sha256(b"notes.pdf").hexdigest()[:16], "notes.pdf", "Notes B"),
            )
            conn.execute("INSERT INTO preview_open_meta VALUES ('migrated_ptr', '1')")
    finally:
        conn.close()

    migrate_legacy_reading(legacy_b, cfg_b)

    async def check_b() -> None:
        svc = ReadingService(cfg_b)
        try:
            listed = await svc.list_open()
            assert len(listed["items"]) == 1
            item = listed["items"][0]
            assert item["doc_key"] == f"sha256:{digest_b}"
            assert item["read_pos"] == {"pos": {"page": 9}, "t": 3000, "ver": None}
        finally:
            svc.close()

    asyncio.run(check_b())


# --- S-20: gcp_credits default discovery & dedicated hydrating thread (no SF_DATALESS refusal) ---


def test_s20_gcp_credits_default_relay_root_and_dedicated_hydrating_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S-20: docs_root/TailscaleGCPRelay is auto-discovered, runs on a dedicated initialized thread, and allows SF_DATALESS."""
    cfg = _config(tmp_path)
    relay_root = cfg.docs_root / "TailscaleGCPRelay"
    pkg = relay_root / "ts_gcp_relay"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "ops.py").write_text(textwrap.dedent("""\
        import threading
        THREADS = []
        def op_reconcile(*, slot='all', headless=True, log=print):
            THREADS.append(threading.current_thread().name)
            return {'slot': slot, 'headless': headless}
    """), encoding="utf-8")

    try:
        # 1. Auto-discovery from docs_root/TailscaleGCPRelay when relay_root is omitted.
        svc = build_control_panel_service(cfg)
        try:
            assert svc.gcp is not None
            assert svc.gcp.relay_root == relay_root
        finally:
            svc.close()

        # 2. Runs on dedicated single-thread executor with thread initializer, and does NOT refuse SF_DATALESS.
        init_threads: list[str] = []
        real_stat = Path.stat
        sf_dataless = getattr(stat, "SF_DATALESS", 0x40000000)

        class _DatalessStat:
            def __init__(self, wrapped: os.stat_result) -> None:
                self._wrapped = wrapped
                self.st_flags = getattr(wrapped, "st_flags", 0) | sf_dataless

            def __getattr__(self, name: str) -> Any:
                return getattr(self._wrapped, name)

        def fake_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
            res = real_stat(self, *args, **kwargs)
            if self == pkg / "__init__.py":
                return _DatalessStat(res)
            return res

        monkeypatch.setattr(Path, "stat", fake_stat)
        reconciler = GcpCreditReconciler(
            relay_root,
            thread_initializer=lambda: init_threads.append(threading.current_thread().name),
        )
        try:
            result = reconciler.run_once()
            assert result == {"slot": "all", "headless": True}
            assert len(init_threads) == 1
            assert init_threads[0].startswith("gcp-reconcile")
            ops = sys.modules["ts_gcp_relay.ops"]
            assert ops.THREADS == [init_threads[0]]
        finally:
            reconciler.close()
    finally:
        for name in [n for n in sys.modules if n == "ts_gcp_relay" or n.startswith("ts_gcp_relay.")]:
            sys.modules.pop(name, None)


# --- S-37: UploadSession.publish must not call os.umask ---


def test_s37_upload_publish_never_calls_os_umask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """S-37: UploadSession.publish uses import-time _UPLOAD_UMASK and never mutates process-wide umask."""
    def forbid_umask(_mask: int) -> int:
        raise AssertionError("os.umask must not be called in UploadSession.publish")

    monkeypatch.setattr(os, "umask", forbid_umask)
    session = UploadSession(tmp_path, tmp_path, "report.txt")
    session.write(b"hello world")
    receipt = session.publish()
    assert receipt["ok"] is True
    published = Path(receipt["path"])
    assert published.read_bytes() == b"hello world"
    assert stat.S_IMODE(published.stat().st_mode) == (0o666 & ~_UPLOAD_UMASK)


# --- S-39: CodeOwnerService.claim_with_handover fast-release wakeup ---


def test_s39_code_owner_fast_release_does_not_stall_2_5s(tmp_path: Path) -> None:
    """S-39: Predecessor calling mark_released / save_state(final=True) right on eviction never stalls for handover_wait_s."""
    async def run() -> None:
        # Case 1: mark_released immediately triggered when evicted waiter wakes during claim().
        owner = CodeOwnerService(tmp_path / "owner1.json", handover_wait_s=2.5, handover_settle_s=0.02)
        owner.claim("instaaaaaa")

        real_claim = owner.claim

        def claim_with_immediate_release(inst: str, **kwargs: Any) -> dict[str, Any]:
            res = real_claim(inst, **kwargs)
            # Simulate fast predecessor reacting before claim_with_handover enters _await_handover().
            owner.mark_released("instaaaaaa")
            return res

        owner.claim = claim_with_immediate_release  # type: ignore[method-assign]
        t0 = time.monotonic()
        reply = await owner.claim_with_handover("instbbbbbb")
        elapsed = time.monotonic() - t0
        assert reply["ok"] is True and reply["evicted"] == "instaaaaaa"
        assert elapsed < 0.5, f"lost wakeup caused handover stall: {elapsed:.3f}s"

        # Case 2: save_state(final=True) immediately triggered before _await_handover().
        owner2 = CodeOwnerService(tmp_path / "owner2.json", handover_wait_s=2.5, handover_settle_s=0.02)
        owner2.claim("instcccccc")
        real_claim2 = owner2.claim

        def claim_with_immediate_final_state(inst: str, **kwargs: Any) -> dict[str, Any]:
            res = real_claim2(inst, **kwargs)
            assert owner2.save_state("instcccccc", {"db": "vscode-web-state-db-1", "rows": []}, final=True) is True
            return res

        owner2.claim = claim_with_immediate_final_state  # type: ignore[method-assign]
        t1 = time.monotonic()
        reply2 = await owner2.claim_with_handover("instdddddd")
        elapsed2 = time.monotonic() - t1
        assert reply2["ok"] is True and reply2["snapshot"] is not None
        assert reply2["snapshot"]["db"] == "vscode-web-state-db-1"
        assert elapsed2 < 0.5, f"lost wakeup on final save_state stalled: {elapsed2:.3f}s"

    asyncio.run(run())


# --- S-40: embed_only gate admits requests without Sec-Fetch-* headers ---


def test_s40_embed_only_gate_allows_missing_fetch_metadata_and_blocks_document() -> None:
    """S-40: Absent Sec-Fetch-* headers pass embed_only; browser document navigations still return 403."""
    spec = SubPortProxySpec(name="cpa", port_offset=2, upstream_url="http://127.0.0.1:8317", embed_only=True)
    policy = IngressPolicy(allowed_origins=frozenset({"http://127.0.0.1:8850"}))

    assert _check_embed_only("", "", "") is None
    allowed, code, _ = _check_subport_fetch_metadata("GET", {}, spec=spec, policy=policy)
    assert allowed is True and code == 200

    # Browser top-level document navigation is still refused.
    allowed_doc, code_doc, _ = _check_subport_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
        spec=spec,
        policy=policy,
    )
    assert allowed_doc is False and code_doc == 403

    # Cross-site iframe is still refused.
    allowed_xs, code_xs, _ = _check_subport_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"},
        spec=spec,
        policy=policy,
    )
    assert allowed_xs is False and code_xs == 403

    # Same-site iframe navigation is allowed.
    allowed_if, code_if, _ = _check_subport_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"},
        spec=spec,
        policy=policy,
    )
    assert allowed_if is True and code_if == 200

    # P1-16 (S-40): Older browsers sending POST with allowlisted Origin and absent Sec-Fetch-* pass,
    # while foreign or opaque Origin without Sec-Fetch-* is 403'd.
    ok_post, code_post, _ = _check_subport_fetch_metadata(
        "POST",
        {"Origin": "http://127.0.0.1:8850"},
        spec=spec,
        policy=policy,
    )
    assert ok_post is True and code_post == 200

    bad_post, code_bad, _ = _check_subport_fetch_metadata(
        "POST",
        {"Origin": "https://evil.example.invalid"},
        spec=spec,
        policy=policy,
    )
    assert bad_post is False and code_bad == 403

    null_post, code_null, _ = _check_subport_fetch_metadata(
        "POST",
        {"Origin": "null"},
        spec=spec,
        policy=policy,
    )
    assert null_post is False and code_null == 403


# --- S-41: trailing /? on /api/files and /__ws/code/*, plus StaticHandler HEAD ---


def test_s41_api_files_accepts_optional_trailing_slash(tmp_path: Path) -> None:
    """S-41: /api/files/ matches with optional trailing slash like all other file routes."""
    cfg = _config(tmp_path, allowed_origins={"http://127.0.0.1:8850"})
    (cfg.docs_root / "hello.txt").write_text("hi", encoding="utf-8")

    async def run() -> None:
        app = create_workspace_app(cfg)
        sockets = bind_sockets(0, address="127.0.0.1")
        server = HTTPServer(app)
        server.add_sockets(sockets)
        port = sockets[0].getsockname()[1]
        client = AsyncHTTPClient(force_instance=True)
        try:
            for path in ("/api/files", "/api/files/"):
                resp = await client.fetch(f"http://127.0.0.1:{port}{path}", raise_error=False)
                assert resp.code == 200, (path, resp.code)
                payload = json.loads(resp.body)
                assert any(item["name"] == "hello.txt" for item in payload["items"])
        finally:
            server.stop()
            await server.close_all_connections()
            client.close()
            close_workspace_app(app)

    asyncio.run(run())


def test_s41_static_handler_head_and_code_control_trailing_slash(tmp_path: Path) -> None:
    """S-41: HEAD /static/* returns 200 with matching ETag/Content-Length/headers and empty body; /__ws/code/*/? works."""
    from mpworkspace.proxy.app import close_subport_proxy_app, create_subport_proxy_app

    static_dir = tmp_path / "static"
    static_dir.mkdir()
    sw_body = b"self.addEventListener('fetch', () => {});\n"
    (static_dir / "sw.js").write_bytes(sw_body)
    cfg = _config(tmp_path, static_dir=static_dir, allowed_origins={"http://127.0.0.1:8850"})

    async def run() -> None:
        app = create_workspace_app(cfg)
        sockets = bind_sockets(0, address="127.0.0.1")
        server = HTTPServer(app)
        server.add_sockets(sockets)
        port = sockets[0].getsockname()[1]

        code_spec = SubPortProxySpec(name="code", port_offset=6, upstream_url="http://127.0.0.1:1", serve_offset=9)
        proxy_app = create_subport_proxy_app(cfg, code_spec, main_origin="http://127.0.0.1:8850")
        proxy_socks = bind_sockets(0, address="127.0.0.1")
        proxy_server = HTTPServer(proxy_app)
        proxy_server.add_sockets(proxy_socks)
        proxy_port = proxy_socks[0].getsockname()[1]

        client = AsyncHTTPClient(force_instance=True)
        try:
            get_resp = await client.fetch(f"http://127.0.0.1:{port}/static/sw.js", raise_error=False)
            head_resp = await client.fetch(f"http://127.0.0.1:{port}/static/sw.js", method="HEAD", raise_error=False)
            assert get_resp.code == 200 and head_resp.code == 200
            assert head_resp.body == b""
            assert head_resp.headers["ETag"] == get_resp.headers["ETag"]
            assert head_resp.headers["Content-Type"] == get_resp.headers["Content-Type"]
            assert head_resp.headers["Content-Length"] == str(len(sw_body))
            assert head_resp.headers["Service-Worker-Allowed"] == "/"

            # Conditional HEAD with matching ETag returns 304 and empty body.
            head_304 = await client.fetch(
                f"http://127.0.0.1:{port}/static/sw.js",
                method="HEAD",
                headers={"If-None-Match": get_resp.headers["ETag"]},
                raise_error=False,
            )
            assert head_304.code == 304 and head_304.body == b""

            # /__ws/code/owner and /__ws/code/owner/ both match _CodeControlHandler (not 404/upstream proxy).
            for path in ("/__ws/code/owner?inst=inst1234&now=1", "/__ws/code/owner/?inst=inst1234&now=1"):
                resp = await client.fetch(
                    f"http://127.0.0.1:{proxy_port}{path}",
                    headers={"Sec-Fetch-Site": "same-origin"},
                    raise_error=False,
                )
                assert resp.code == 200, (path, resp.code)
                assert json.loads(resp.body)["owner"] is True
        finally:
            proxy_server.stop()
            await proxy_server.close_all_connections()
            await close_subport_proxy_app(proxy_app)
            server.stop()
            await server.close_all_connections()
            client.close()
            close_workspace_app(app)

    asyncio.run(run())


# --- S-42: legacy password & cookie-secret permissions ---


def test_s42_auth_accepts_and_tightens_legacy_mode_files_and_rejects_world_writable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """S-42: Existing 0640/0644 password & cookie-secret files load and tighten to 0600; 0666 fails closed."""
    record = encode_password_record("legacy-pass-123")
    pw_file = tmp_path / "workspace-password"
    pw_file.write_text(record + "\n", encoding="utf-8")
    pw_file.chmod(0o640)

    loaded_pw = read_password_file(pw_file)
    assert loaded_pw == record
    assert stat.S_IMODE(pw_file.stat().st_mode) == 0o600
    stderr_out = capsys.readouterr().err
    assert "0o640" in stderr_out
    assert "legacy-pass-123" not in stderr_out
    assert record not in stderr_out

    secret_val = "s" * 48
    cookie_file = tmp_path / "workspace-cookie-secret"
    cookie_file.write_text(secret_val + "\n", encoding="utf-8")
    cookie_file.chmod(0o644)

    loaded_secret = load_or_create_cookie_secret(cookie_file)
    assert loaded_secret == secret_val
    assert stat.S_IMODE(cookie_file.stat().st_mode) == 0o600
    assert secret_val not in capsys.readouterr().err

    # World-writable still fails closed.
    bad_pw = tmp_path / "world-writable-pw"
    bad_pw.write_text(record + "\n", encoding="utf-8")
    bad_pw.chmod(0o666)
    with pytest.raises(PermissionError):
        read_password_file(bad_pw)

    bad_cookie = tmp_path / "world-writable-cookie"
    bad_cookie.write_text(secret_val + "\n", encoding="utf-8")
    bad_cookie.chmod(0o666)
    with pytest.raises(PermissionError):
        load_or_create_cookie_secret(bad_cookie)

    # Default CredentialBroker without tighten_mode_0600 remains strict.
    strict_file = tmp_path / "strict.secret"
    strict_file.write_text("strict-secret\n", encoding="utf-8")
    strict_file.chmod(0o640)
    with pytest.raises(PermissionError):
        CredentialBroker().resolve(
            SecretRef(name="strict", source="plain_file", location=str(strict_file), require_mode_0600=True)
        )
