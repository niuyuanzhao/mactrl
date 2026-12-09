"""Unit tests for canonical CcuStore ownership and legacy migration in mpcolab.ccu_history (P-07)."""

from __future__ import annotations

import math
from pathlib import Path
import sqlite3
import sys

import pytest

from mpcolab.ccu_history import CCU_RANGES, CcuStore, main, migrate
from mpcolab.slots import Account, Registry, save_registry


def test_ccu_store_schema_indexes_and_migrations(tmp_path: Path) -> None:
    db_path = tmp_path / "ccu.sqlite3"
    store = CcuStore(db_path)
    try:
        assert store.record("acct-1", 1000, 100.0, 2.0, 1) is True
    finally:
        store.close()

    conn = sqlite3.connect(db_path)
    try:
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "colab_ccu_account_t" in indexes
        assert "colab_ccu_t" in indexes
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "colab_ccu" in tables
        assert "schema_migrations" in tables
    finally:
        conn.close()


def test_ccu_store_rejects_non_finite_and_missing_values(tmp_path: Path) -> None:
    store = CcuStore(tmp_path / "ccu.sqlite3")
    try:
        assert store.record("", 1000, 10.0, 1.0, 1) is False
        assert store.record("acct", 1000, None, 1.0, 1) is False
        assert store.record("acct", 1000, 10.0, None, 1) is False
        assert store.record("acct", 1000, 10.0, 1.0, None) is False
        assert store.record("acct", 1000, math.nan, 1.0, 1) is False
        assert store.record("acct", 1000, math.inf, 1.0, 1) is False
        assert store.record("acct", 1000, 10.0, -math.inf, 1) is False
        assert store.trend("acct", "24h", now_s=1000)["points"] == []
    finally:
        store.close()


def test_ccu_store_heartbeat_change_dedup_trend_and_retention(tmp_path: Path) -> None:
    store = CcuStore(tmp_path / "ccu.sqlite3")
    try:
        assert store.record("acct", 1000, 100.0, 2.0, 1) is True
        # Unchanged within 900s heartbeat window is deduplicated.
        assert store.record("acct", 1100, 100.0, 2.0, 1) is False
        assert store.record("acct", 1899, 100.0, 2.0, 1) is False
        # Unchanged at >= 900s heartbeat is recorded.
        assert store.record("acct", 1900, 100.0, 2.0, 1) is True
        # Non-increasing timestamp with unchanged values is skipped; with change bumps ts = lt + 1.
        assert store.record("acct", 1900, 100.0, 2.0, 1) is False
        assert store.record("acct", 1900, 96.5, 2.0, 1) is True
        # Spend calculation over 24h vs 1h.
        assert store.record("acct", 6000, 95.0, 0.0, 0) is True
        trend = store.trend("acct", "24h", now_s=6000)
        assert trend["range"] == "24h"
        assert trend["spent"]["24h"] == 5.0
        assert trend["spent"]["1h"] == 1.5
        assert set(CCU_RANGES) == {"1h", "6h", "24h", "7d", "30d"}
        # 90-day retention sweep removes old rows.
        assert store.sweep(now_s=6000 + 91 * 86400) == 4
    finally:
        store.close()


def test_ccu_history_main_imports_without_mpworkspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P-07: mpcolab.ccu_history.main operates standalone without importing mpworkspace."""
    # Poison mpworkspace in sys.modules to prove zero reverse dependency.
    monkeypatch.setitem(sys.modules, "mpworkspace", None)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "mpworkspace.control_panel", None)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "mpworkspace.control_panel.colab", None)  # type: ignore[arg-type]

    acct_home = tmp_path / "acct1"
    log_dir = acct_home / ".config" / "colab-cli"
    log_dir.mkdir(parents=True)
    (log_dir / "colab.log").write_text(
        '2026-12-07 10:00:00,000 - colab - Response Body:\n'
        '{"currentBalance": 42.5, "consumptionRateHourly": 1.25, "assignmentsCount": 1}\n',
        encoding="utf-8",
    )

    reg_path = tmp_path / "accounts.json"
    fake_cli = tmp_path / "colab-cli"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    oauth_cfg = tmp_path / "oauth.json"
    oauth_cfg.write_text("{}\n", encoding="utf-8")
    registry = Registry(
        accounts=(
            Account(
                slot=1,
                account_id="acct-one",
                auth="oauth2",
                home=acct_home,
                sessions=tmp_path / "sessions.json",
                keepalive_dir=tmp_path / "keepalive",
                cli=fake_cli,
                oauth_config=oauth_cfg,
            ),
        ),
        default_account="acct-one",
        legacy_account="acct-one",
    )
    save_registry(reg_path, registry)

    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute("CREATE TABLE colab_ccu (account TEXT, t INTEGER, bal REAL, rate REAL, cnt INTEGER)")
        conn.execute("INSERT INTO colab_ccu VALUES ('', 1000, 50.0, 2.0, 1)")
        conn.execute("INSERT INTO colab_ccu VALUES ('', 1100, 50.0, 2.0, 1)")  # deduped
        conn.execute("INSERT INTO colab_ccu VALUES ('', 1200, 48.0, 2.0, 1)")
        conn.commit()
    finally:
        conn.close()

    target = tmp_path / "target.sqlite3"
    rc = main(["--target", str(target), "--legacy-db", str(legacy_db), "--registry", str(reg_path)])
    assert rc == 0

    store = CcuStore(target)
    try:
        trend = store.trend("acct-one", "24h", now_s=1300)
        assert trend["spent"]["24h"] == 2.0
        assert len(trend["points"]) == 2
    finally:
        store.close()
