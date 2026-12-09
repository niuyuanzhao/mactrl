"""Read-only audits: model/route drift against a rolling baseline, keybinding warnings via a pty."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import httpx

from mpclaude import claude_audit


def _catalog(ids: list[str] | None, status: int = 200) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, json={"models": [{"id": i} for i in ids or []]}))


def _files(tmp_path: Path) -> tuple[Path, Path, Path]:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "reasoning[1M]",
                                            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "gone-route"}}))
    routes = tmp_path / "routes.yaml"
    routes.write_text("routes:\n  reasoning:\n    - cpa/model-a(high)\n    - {upstream: cpa/ghost}\n  spare:\n    - cpa/model-b\n")
    return settings, routes, tmp_path / "state" / "model-baseline.json"


def test_first_run_only_creates_the_baseline_and_unchanged_runs_do_not_write(tmp_path):
    settings, routes, baseline = _files(tmp_path)
    findings, notes = claude_audit.model_drift(settings, routes, baseline, "http://gw/__catalog",
                                               transport=_catalog(["cpa/model-a", "cpa/model-b"]))
    assert any("gone-route" in line for line in findings) and any("cpa/ghost" in line for line in findings)
    assert not any("added" in line for line in findings) and any("created the model baseline" in n for n in notes)
    assert json.loads(baseline.read_text()) == {"models": ["cpa/model-a", "cpa/model-b"]}
    mtime = baseline.stat().st_mtime_ns
    claude_audit.model_drift(settings, routes, baseline, "http://gw/__catalog",
                             transport=_catalog(["cpa/model-b", "cpa/model-a"]))
    assert baseline.stat().st_mtime_ns == mtime


def test_added_and_removed_models_are_reported_and_baseline_rolls(tmp_path):
    settings, routes, baseline = _files(tmp_path)
    baseline.parent.mkdir()
    baseline.write_text(json.dumps({"models": ["cpa/model-a", "cpa/old"]}))
    findings, _ = claude_audit.model_drift(settings, routes, baseline, "http://gw/__catalog",
                                           transport=_catalog(["cpa/model-a", "cpa/new"]))
    assert any(line.startswith("upstream added 1 models: cpa/new") for line in findings)
    assert any(line.startswith("upstream removed 1 models: cpa/old") for line in findings)
    assert json.loads(baseline.read_text())["models"] == ["cpa/model-a", "cpa/new"]


def test_unreachable_or_empty_catalog_never_touches_the_baseline(tmp_path):
    settings, routes, baseline = _files(tmp_path)
    baseline.parent.mkdir()
    baseline.write_text(json.dumps({"models": ["cpa/model-a"]}))
    before = baseline.read_bytes()
    for transport in (_catalog([]), _catalog(["x"], status=503)):
        findings, notes = claude_audit.model_drift(settings, routes, baseline, "http://gw/__catalog", transport=transport)
        assert not any("removed" in line for line in findings)
        assert any("not checked" in note for note in notes)
    assert baseline.read_bytes() == before


def test_keybinding_warnings_come_from_the_debug_log_of_a_pty_session(tmp_path):
    debug = tmp_path / "debug"
    debug.mkdir()
    fake = tmp_path / "claude"
    fake.write_text(f"""#!{sys.executable}
import sys, time, pathlib
assert sys.stdin.isatty() and sys.argv[1:] == ["--debug"]
pathlib.Path({str(debug)!r}, "session.txt").write_text(
    "2026 [DEBUG] [keybindings] KeybindingSetup initialized\\n"
    "2026 [WARN] [keybindings] Unknown action confirm:toggleExplanation\\n"
    "2026 [DEBUG] [other] ignored\\n")
time.sleep(60)
""")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    assert claude_audit.keybinding_warnings(str(fake), debug, timeout=20) == ["Unknown action confirm:toggleExplanation"]
    silent = tmp_path / "silent"
    silent.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    silent.chmod(silent.stat().st_mode | stat.S_IXUSR)
    assert claude_audit.keybinding_warnings(str(silent), debug, timeout=1.0) is None
    assert claude_audit.keybinding_warnings(str(tmp_path / "missing"), debug, timeout=1.0) is None


def test_model_drift_dry_run_never_creates_or_updates_baseline(tmp_path, monkeypatch, capsys):
    settings, routes, baseline = _files(tmp_path)
    findings, notes = claude_audit.model_drift(
        settings, routes, baseline, "http://gw/__catalog",
        transport=_catalog(["cpa/model-a", "cpa/model-b"]),
        dry_run=True,
    )
    assert any("gone-route" in line for line in findings)
    assert any("would create the model baseline" in note for note in notes)
    assert not baseline.exists()

    # Existing baseline is not overwritten on drift when dry_run=True.
    baseline.parent.mkdir(parents=True, exist_ok=True)
    original = json.dumps({"models": ["cpa/model-a", "cpa/old"]})
    baseline.write_text(original, encoding="utf-8")
    findings2, _ = claude_audit.model_drift(
        settings, routes, baseline, "http://gw/__catalog",
        transport=_catalog(["cpa/model-a", "cpa/new"]),
        dry_run=True,
    )
    assert any("cpa/new" in line for line in findings2)
    assert any("cpa/old" in line for line in findings2)
    assert baseline.read_text(encoding="utf-8") == original

    # CLI accepts --dry-run and passes dry_run=True.
    seen: list[bool] = []

    def fake_drift(s, r, b, url, *, transport=None, dry_run=False):
        seen.append(dry_run)
        return [], []

    monkeypatch.setattr(claude_audit, "model_drift", fake_drift)
    rc = claude_audit.main([
        "model-drift", "--settings", str(settings), "--routes", str(routes),
        "--baseline", str(baseline), "--catalog-url", "http://gw/__catalog",
        "--dry-run", "--json",
    ])
    assert rc == 0 and seen == [True]
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
