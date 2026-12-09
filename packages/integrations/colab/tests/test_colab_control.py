"""Slot-addressed CLI dispatch for the workspace Colab card: SlotRegistry view, ColabDispatcher, CliWorker."""

from __future__ import annotations

import pytest

from colab_testkit import FAKE_COLAB, acct, authorize_offline, child_env
from mpcolab.dispatch import CliWorker, ColabDispatcher
from mpcolab.slots import Account, AccountError, Registry, SlotRegistry, save_registry
from mpcore.process import ProcessResult


def _registry(tmp_path, *, default="beta"):
    alpha = acct(tmp_path, "alpha", slot=1)
    beta = acct(tmp_path, "beta", slot=3)
    path = tmp_path / "registry.json"
    save_registry(path, Registry((alpha, beta), default))
    return path, alpha, beta


def test_slot_registry_lists_resolves_and_never_falls_back(tmp_path):
    path, alpha, beta = _registry(tmp_path)
    registry = SlotRegistry(path)
    assert registry.list_slots() == ((1, 3), 3)
    assert registry.resolve(None) == (3, "beta") and registry.resolve(1) == (1, "alpha")
    with pytest.raises(AccountError, match="unknown account slot"):
        registry.resolve(2)
    save_registry(path, Registry((alpha, beta)))
    assert registry.list_slots() == ((1, 3), None)
    with pytest.raises(AccountError):
        registry.resolve(None)


def test_cli_plan_operation_binds_the_slot_account_and_registry(tmp_path):
    identity = tmp_path / "id_ed25519"
    identity.touch(mode=0o600)
    home = tmp_path / "gamma"
    home.mkdir(mode=0o700)
    gamma = Account("gamma", "oauth2", home, home / "sessions.json", home / "keepalive", FAKE_COLAB, slot=2,
                    ssh_identity=identity)
    path = tmp_path / "registry.json"
    save_registry(path, Registry((gamma,)))
    dispatcher = ColabDispatcher(SlotRegistry(path), CliWorker, None)
    slot, plan = dispatcher.dispatch_with_slot(2, "cli_plan", {"args": ["ssh", "--proxy-mode", "-s", "train"]})
    assert slot == 2 and plan["ssh_identity"] == str(identity)
    argv, env = plan["argv"], plan["env"]
    assert argv[argv.index("--account") + 1] == "gamma"
    assert argv[argv.index("--") + 1:argv.index("--") + 3] == ["ssh", "--proxy-mode"]
    assert env["COLAB_ACCOUNTS_FILE"] == str(path) and env["HOME"] == str(home)


def test_cli_operation_runs_the_bound_account_and_reports_timeouts(tmp_path, monkeypatch):
    path, alpha, _ = _registry(tmp_path)
    for key, value in child_env().items():
        monkeypatch.setenv(key, value)
    authorize_offline(alpha)
    dispatcher = ColabDispatcher(SlotRegistry(path), CliWorker, None)
    slot, result = dispatcher.dispatch_with_slot(1, "cli", {"args": ["usage"], "timeout": 60})
    assert slot == 1 and result["returncode"] == 0, result["stderr"]
    assert "Current balance: 123.5" in result["stdout"] and "account=alpha" in result["stdout"]

    def timed_out(argv, *, env, timeout):
        return ProcessResult(argv=list(argv), returncode=-9, stdout=b"", stderr=b"", timed_out=True, duration_ms=1)

    worker = CliWorker(alpha, path, runner=timed_out)
    assert worker.run("cli", {"args": ["usage"], "timeout": 1})["returncode"] is None


@pytest.mark.parametrize(("operation", "payload"), [
    ("cli", {"args": []}), ("cli", {"args": ["usage"], "timeout": 0}), ("cli", {"args": ["usage"], "timeout": True}),
    ("cli", {"args": ["--auth=oauth2"]}), ("delete_everything", {"args": ["usage"]}),
])
def test_invalid_operations_are_refused_before_any_process(tmp_path, operation, payload):
    path, alpha, _ = _registry(tmp_path)
    calls = []
    worker = CliWorker(alpha, path, runner=lambda *a, **k: calls.append(a))
    with pytest.raises((ValueError, AccountError)):
        worker.run(operation, payload)
    assert calls == []


def test_ccu_history_migration_binds_legacy_rows_and_backfills_logs(tmp_path):
    import sqlite3
    from contextlib import closing

    from mpcolab import ccu_history

    alpha = acct(tmp_path, "alpha", slot=1)
    beta = acct(tmp_path, "beta", slot=2)
    path = tmp_path / "registry.json"
    save_registry(path, Registry((alpha, beta), None, "alpha"))
    legacy = tmp_path / "tr.db"
    with closing(sqlite3.connect(legacy)) as conn, conn:
        conn.execute("CREATE TABLE colab_ccu (id INTEGER PRIMARY KEY, account TEXT NOT NULL, t INTEGER, "
                     "bal REAL, rate REAL, cnt INTEGER)")
        conn.executemany("INSERT INTO colab_ccu(account, t, bal, rate, cnt) VALUES (?, ?, ?, ?, ?)",
                         [("", 1000, 50.0, 1.0, 1), ("", 5000, 48.0, 1.0, 1)])
    log_dir = beta.home / ".config" / "colab-cli"
    log_dir.mkdir(parents=True)
    (log_dir / "colab.log").write_text(
        "2026-11-01 10:00:00,123 - colab - INFO - Response Body:\n"
        '{"currentBalance": 99.5, "consumptionRateHourly": 0.5, "assignmentsCount": 2}\n'
        "2026-11-01 11:00:00,456 - colab - INFO - Response Body:\n"
        '{"currentBalance": 99.0, "consumptionRateHourly": 0.5, "assignmentsCount": 2}\n')
    target = tmp_path / "state" / "colab-ccu.sqlite3"
    assert ccu_history.main(["--target", str(target), "--legacy-db", str(legacy), "--registry", str(path)]) == 0
    with closing(sqlite3.connect(target)) as conn:
        rows = conn.execute("SELECT account, t, bal, cnt FROM colab_ccu ORDER BY account, t").fetchall()
    assert rows[:2] == [("alpha", 1000, 50.0, 1), ("alpha", 5000, 48.0, 1)]
    assert [(r[0], r[2]) for r in rows[2:]] == [("beta", 99.5), ("beta", 99.0)]
    with closing(sqlite3.connect(legacy)) as conn:
        assert conn.execute("SELECT count(*) FROM colab_ccu WHERE account=''").fetchone() == (2,)
    save_registry(path, Registry((alpha, beta)))
    recorded = []

    class _Sink:
        def record(self, *row):
            recorded.append(row)
            return True

    counts = ccu_history.migrate(load_registry_for(path), legacy, _Sink())
    assert counts == {"database": 0, "log": 2} and all(row[0] == "beta" for row in recorded)


def load_registry_for(path):
    from mpcolab.slots import load_registry

    return load_registry(path)
