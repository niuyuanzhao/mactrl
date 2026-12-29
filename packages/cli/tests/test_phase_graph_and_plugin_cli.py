"""Unit tests for W2 phase graph consolidation (D-01..D-04, D-06, D-15) and S-57 / S-58."""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import random
import time
import yaml

import pytest
from typer.testing import CliRunner

from machine_fakes import FakeRunner, make_profile
from mpcli import phases as phases_mod
from mpcli.main import app
from mpcli.manifest import load_profile
from mpcli.phases import PHASES, PhaseResult, PhaseSpec, SyncReport, run_sync
from mpcli.plugins import (
    ExternalPhaseSpec,
    IgnoredPhaseEdge,
    PhaseOrderPlan,
    _PHASE_MANIFEST_FIELDS,
    _parse_executable_entry,
    plan_phase_order,
    remove_plugin_from_profile,
    set_plugin_enabled_in_profile,
)


def _ext(
    name: str,
    *,
    after: str | list[str] | None = None,
    before: str | list[str] | None = None,
    kind: str = "step",
) -> ExternalPhaseSpec:
    return ExternalPhaseSpec(name=name, kind=kind, argv=["/bin/true"], after=after, before=before)


# ---------------------------------------------------------------------------
# 1. ExternalPhaseSpec anchor normalization & validation
# ---------------------------------------------------------------------------


def test_external_phase_spec_accepts_str_list_or_none_and_normalizes_to_tuples() -> None:
    single = _ext("s", after="a", before="b")
    assert single.after == ("a",) and single.before == ("b",)

    multi = _ext("m", after=["a", "b", "a"], before=["c", "d"])
    assert multi.after == ("a", "b") and multi.before == ("c", "d")

    empty = _ext("e")
    assert empty.after == () and empty.before == ()

    with pytest.raises(ValueError, match="after itself"):
        _ext("self-a", after=["x", "self-a"])
    with pytest.raises(ValueError, match="before itself"):
        _ext("self-b", before=["self-b"])
    with pytest.raises(ValueError, match="both after and before"):
        _ext("both", after=["x"], before=["x"])
    with pytest.raises(ValueError, match="nonempty strings"):
        _ext("blank", after=[""])
    with pytest.raises(ValueError, match="nonempty strings"):
        _ext("nul", before=["bad\x00name"])


# ---------------------------------------------------------------------------
# 2. plan_phase_order: list anchors, soft edges, cycles, determinism
# ---------------------------------------------------------------------------


def test_plan_phase_order_honors_multi_anchors_and_reports_soft_edges() -> None:
    builtin = [PhaseSpec("a", "m:a"), PhaseSpec("b", "m:b"), PhaseSpec("c", "m:c")]
    ext = [
        _ext("p2", after=["a", "p1", "missing-pre"], before=["c", "missing-post"]),
        _ext("p1", after=["a"], before=["b"]),
    ]
    plan = plan_phase_order(builtin, ext)
    assert isinstance(plan, PhaseOrderPlan)
    names = [s.name for s in plan.phases]
    assert names.index("a") < names.index("p1") < names.index("p2") < names.index("c")
    assert names.index("p1") < names.index("b")
    assert plan.ignored_edges == (
        IgnoredPhaseEdge(phase="p2", direction="after", target="missing-pre"),
        IgnoredPhaseEdge(phase="p2", direction="before", target="missing-post"),
    )


def test_plan_phase_order_rejects_duplicates_and_cycles_without_floats() -> None:
    builtin = [PhaseSpec("a", "m:a"), PhaseSpec("b", "m:b"), PhaseSpec("c", "m:c")]

    with pytest.raises(ValueError, match="Duplicate phase name"):
        plan_phase_order(builtin, [_ext("a")])
    with pytest.raises(ValueError, match="Duplicate phase name"):
        plan_phase_order(builtin, [_ext("dup"), _ext("dup")])

    with pytest.raises(ValueError, match="Cycle detected"):
        plan_phase_order(builtin, [_ext("x", after=["y"]), _ext("y", after=["x"])])

    with pytest.raises(ValueError, match="Cycle detected"):
        plan_phase_order(builtin, [
            _ext("x", after=["z"]),
            _ext("y", after=["x"]),
            _ext("z", after=["y"]),
        ])

    with pytest.raises(ValueError, match="Cycle detected"):
        plan_phase_order(builtin, [_ext("inv", after=["c"], before=["a"])])

    # Verify the implementation uses graphlib.TopologicalSorter and zero float arithmetic.
    src = inspect.getsource(plan_phase_order)
    assert "TopologicalSorter" in src
    assert "float(" not in src and "1e-4" not in src


def test_plan_phase_order_is_deterministic_with_lexical_tie_break() -> None:
    builtin = [PhaseSpec("a", "m:a"), PhaseSpec("b", "m:b")]
    ext = [
        _ext("second-alpha", after=["a"], before=["b"]),
        _ext("first-zeta", after=["a"], before=["b"]),
        _ext("tail-b"),
        _ext("tail-a"),
    ]
    baseline = [s.name for s in plan_phase_order(builtin, ext).phases]
    assert baseline == ["a", "first-zeta", "second-alpha", "b", "tail-a", "tail-b"]
    # Reversing declaration order produces the exact same canonical order (D-06).
    assert [s.name for s in plan_phase_order(builtin, list(reversed(ext))).phases] == baseline
    for _ in range(10):
        assert [s.name for s in plan_phase_order(builtin, ext).phases] == baseline


# ---------------------------------------------------------------------------
# 3. D-04: Disabling a plugin referenced by another active plugin succeeds
# ---------------------------------------------------------------------------


def test_disabling_referenced_plugin_still_loads_and_reports_soft_edges(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()

    gw_dir = tmp_path / "uniclaudeproxy"
    gw_dir.mkdir()
    (gw_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "name": "gateway",
            "phases": [
                {"name": "cpa-session", "argv": ["/bin/true"], "after": ["services"], "before": ["restart-stale"]},
                {"name": "cpa-fingerprint", "argv": ["/bin/true"], "after": ["cpa-session"], "before": ["restart-stale"]},
                {"name": "cpa-sweep-leftovers", "argv": ["/bin/true"], "after": ["cpa-fingerprint"], "before": ["restart-stale"]},
            ],
        }),
        encoding="utf-8",
    )

    claude_dir = tmp_path / "claude-code-kit"
    claude_dir.mkdir()
    (claude_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "name": "claude",
            "phases": [
                {
                    "name": "claude-client",
                    "kind": "client",
                    "argv": ["/bin/true"],
                    "after": ["services", "cpa-session"],
                    "before": ["cpa-fingerprint", "restart-stale"],
                    "dry_run_args": [],
                    "json_args": [],
                },
                {
                    "name": "claude-client-retry",
                    "kind": "client",
                    "argv": ["/bin/true"],
                    "after": ["claude-client", "cpa-fingerprint"],
                    "before": ["cpa-sweep-leftovers", "restart-stale"],
                    "dry_run_args": [],
                    "json_args": [],
                },
            ],
        }),
        encoding="utf-8",
    )

    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["core"],  # gateway-cutover intentionally disabled (D-04)
            "plugins": [
                {"source": f"path:{gw_dir}", "module": "gateway-cutover"},
                {"source": f"path:{claude_dir}", "module": "core"},
            ],
        }),
        encoding="utf-8",
    )

    # Profile loads cleanly despite claude-client referencing disabled gateway phases.
    profile = load_profile(profile_path)
    res_phases = CliRunner().invoke(app, ["phases", "--profile", str(profile_path), "--json"])
    assert res_phases.exit_code == 0, res_phases.output
    rows = json.loads(res_phases.output)
    names = [r["name"] for r in rows]
    assert names.index("services") < names.index("claude-client") < names.index("claude-client-retry") < names.index("restart-stale")
    by_name = {r["name"]: r for r in rows}
    ignored_targets = {entry["target"] for entry in by_name["claude-client"]["ignored_anchors"]}
    assert ignored_targets == {"cpa-session", "cpa-fingerprint"}

    # Dry-run sync reports ignored edges and succeeds.
    lines: list[str] = []
    report = run_sync(profile, dry_run=True, only=["claude-client", "claude-client-retry"], runner=FakeRunner(), reporter=lines.append)
    assert report.exit_code == 0
    assert any("ignored soft" in line and "cpa-session" in line for line in lines)
    assert any(edge["target"] == "cpa-session" for edge in report.as_dict()["ignored_edges"])

    # Re-enabling via CLI succeeds (both by manifest name and slug).
    en_res = CliRunner().invoke(app, ["plugin", "enable", "--profile", str(profile_path), "gateway", "--json"])
    assert en_res.exit_code == 0, en_res.output


# ---------------------------------------------------------------------------
# 4. D-01, D-02, D-03, D-06: Real package manifests ordering & permutation invariance
# ---------------------------------------------------------------------------


def _load_real_monorepo_plugin_phases() -> dict[str, list[ExternalPhaseSpec]]:
    from mpcanvas import manifest as canvas_m
    from mpclaude import manifest as claude_m
    from mpcolab import manifest as colab_m
    from mpcontainers import manifest as containers_m
    from macos_pdf_tools import inkscape_install, okular
    from rime_rerank import rime_commands
    from tailscale_lanproxy import network_daemons
    from vpnbox import manage as vpnbox_m
    from mpgateway import manifest as gateway_m
    from mpsearchrag import manifest as searchrag_m
    from mpworkspace import manifest as workspace_m

    manifests = [
        containers_m.wrapper_manifest(),
        gateway_m.wrapper_manifest(),
        workspace_m.wrapper_manifest(),
        claude_m.wrapper_manifest(),
        searchrag_m.wrapper_manifest(),
        vpnbox_m.wrapper_manifest(),
        network_daemons.wrapper_manifest(),
        canvas_m.wrapper_manifest(),
        colab_m.wrapper_manifest(),
        rime_commands.wrapper_manifest(),
        okular.wrapper_manifest(),
        inkscape_install.wrapper_manifest(),
    ]
    out: dict[str, list[ExternalPhaseSpec]] = {}
    for wm in manifests:
        parsed = [
            spec
            for raw in wm.get("phases") or ()
            if (spec := _parse_executable_entry(raw, ExternalPhaseSpec, fields=_PHASE_MANIFEST_FIELDS,
                                                require_name=True)) is not None
        ]
        out[wm["name"]] = parsed
    return out


def test_real_manifests_satisfy_d01_d02_d03_d04_d06_and_s57() -> None:
    by_plugin = _load_real_monorepo_plugin_phases()
    all_external = [spec for specs in by_plugin.values() for spec in specs]
    plan = plan_phase_order(PHASES, all_external)
    assert plan.ignored_edges == (), f"Unexpected ignored edges when all plugins active: {plan.ignored_edges}"

    order = [spec.name for spec in plan.phases]
    pos = {name: i for i, name in enumerate(order)}
    kinds = {spec.name: spec.kind for spec in plan.phases}

    # D-01: host strictly precedes every Workspace Host.app-anchored LaunchAgent phase and services.
    for anchored in ("colab-keepalive", "codeserver", "rime", "lanproxy", "services", "cpa-overrides-agent"):
        assert pos["host"] < pos[anchored], f"Expected host before {anchored}"

    # D-02: host -> services before CPA/claude-client rollout; docker before services.
    assert pos["docker"] < pos["services"]
    assert (
        pos["host"]
        < pos["services"]
        < pos["cpa-overrides-agent"]
        < pos["cpa-overrides"]
        < pos["cpa-session"]
        < pos["claude-client"]
        < pos["cpa-fingerprint"]
        < pos["claude-client-retry"]
        < pos["cpa-sweep-leftovers"]
        < pos["restart-stale"]
    )

    # D-03: gateway feature extractors run after node and strictly before docker.
    assert (
        pos["node"]
        < pos["claude-features"]
        < pos["agy-features"]
        < pos["agy-gate"]
        < pos["codex-features"]
        < pos["model-context"]
        < pos["docker"]
    )

    # SM-02: the ssh step only reconciles ~/.ssh/config (`--client-only`, never the sshd root runbook), so a
    # root-needing sshd cannot fail `mactrl sync`; the sshd check stays a non-fatal, read-only probe (S-57).
    assert kinds["ssh"] == "step" and kinds["ssh-sshd"] == "probe"
    ssh_phase = next(spec for spec in all_external if spec.name == "ssh")
    assert "--client-only" in ssh_phase.argv and "--check" not in ssh_phase.argv
    assert "--dry-run" in ssh_phase.dry_run_args
    sshd_phase = next(spec for spec in all_external if spec.name == "ssh-sshd")
    assert sshd_phase.argv[-1] == "--check" and "--client-only" not in sshd_phase.argv

    # D-04: disabling any single plugin resolves without error.
    for disabled_plugin in by_plugin:
        subset = [spec for pname, specs in by_plugin.items() if pname != disabled_plugin for spec in specs]
        sub_plan = plan_phase_order(PHASES, subset)
        sub_order = [spec.name for spec in sub_plan.phases]
        assert sub_order[-1] == "restart-stale"
        if disabled_plugin == "gateway":
            targets = {e.target for e in sub_plan.ignored_edges}
            assert {"cpa-session", "cpa-fingerprint", "cpa-sweep-leftovers", "model-context"} <= targets

    # D-06: permuting plugin declaration order yields the exact same resolved phase order.
    plugin_names = list(by_plugin)
    rng = random.Random(20261207)
    for trial in range(12):
        perm = list(reversed(plugin_names)) if trial == 0 else rng.sample(plugin_names, len(plugin_names))
        permuted_ext = [spec for pname in perm for spec in by_plugin[pname]]
        assert [spec.name for spec in plan_phase_order(PHASES, permuted_ext).phases] == order


# ---------------------------------------------------------------------------
# 5. D-15: plugin disable/enable/remove accepts manifest name and repo slug + collision error
# ---------------------------------------------------------------------------


def test_plugin_cli_accepts_manifest_name_and_slug_and_rejects_collisions(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()

    # Simulate cached github plugin where repo slug ('uniclaudeproxy') != manifest name ('gateway').
    cache_dir = tmp_path / "cache"
    checkout = cache_dir / "plugins" / "acme__uniclaudeproxy"
    checkout.mkdir(parents=True)
    (checkout / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "name": "gateway", "phases": []}),
        encoding="utf-8",
    )

    local_dir = tmp_path / "claude-code-kit"
    local_dir.mkdir()
    (local_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "name": "claude", "phases": []}),
        encoding="utf-8",
    )

    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(cache_dir),
            "enabled_modules": ["core"],
            "plugins": [
                {"source": "github:acme/uniclaudeproxy@main", "module": "core"},
                {"source": f"path:{local_dir}", "module": "core"},
            ],
        }),
        encoding="utf-8",
    )

    # `plugin list` prints manifest names AND slugs.
    list_res = CliRunner().invoke(app, ["plugin", "list", "--profile", str(profile_path), "--json"])
    assert list_res.exit_code == 0, list_res.output
    listed = json.loads(list_res.output)["plugins"]
    assert [(p["name"], p["slug"]) for p in listed] == [
        ("gateway", "uniclaudeproxy"),
        ("claude", "claude-code-kit"),
    ]
    list_txt = CliRunner().invoke(app, ["plugin", "list", "--profile", str(profile_path)])
    assert list_txt.exit_code == 0
    assert "gateway (uniclaudeproxy)" in list_txt.output
    assert "claude (claude-code-kit)" in list_txt.output

    # Disable by manifest name printed by `plugin list` ('gateway'), re-enable by repo slug ('uniclaudeproxy').
    dis = CliRunner().invoke(app, ["plugin", "disable", "--profile", str(profile_path), "gateway", "--json"])
    assert dis.exit_code == 0 and json.loads(dis.output)["enabled"] is False
    doc = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    assert doc["plugins"][0]["enabled"] is False

    en = CliRunner().invoke(app, ["plugin", "enable", "--profile", str(profile_path), "uniclaudeproxy", "--json"])
    assert en.exit_code == 0 and json.loads(en.output)["enabled"] is True
    doc = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    assert doc["plugins"][0]["enabled"] is True

    # Remove by manifest name ('claude').
    rm = CliRunner().invoke(app, ["plugin", "remove", "--profile", str(profile_path), "claude", "--json"])
    assert rm.exit_code == 0 and json.loads(rm.output)["action"] == "removed"
    doc = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    assert len(doc["plugins"]) == 1

    # Collision check: two entries sharing the same manifest name raise an unambiguous error without mutating.
    dup_a = tmp_path / "repo-a"
    dup_b = tmp_path / "repo-b"
    for d in (dup_a, dup_b):
        d.mkdir()
        (d / "mactrl-plugin.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "name": "shared-name", "phases": []}),
            encoding="utf-8",
        )
    coll_profile = tmp_path / "collision.yaml"
    coll_profile.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(cache_dir),
            "plugins": [
                {"source": f"path:{dup_a}"},
                {"source": f"path:{dup_b}"},
            ],
        }),
        encoding="utf-8",
    )
    before = coll_profile.read_bytes()
    with pytest.raises(ValueError, match="Ambiguous plugin name 'shared-name'"):
        set_plugin_enabled_in_profile(coll_profile, "shared-name", enabled=False)
    with pytest.raises(ValueError, match="Ambiguous plugin name 'shared-name'"):
        remove_plugin_from_profile(coll_profile, "shared-name")
    assert coll_profile.read_bytes() == before
    # Disambiguating by repo slug succeeds cleanly.
    assert set_plugin_enabled_in_profile(coll_profile, "repo-a", enabled=False)["slug"] == "repo-a"


def test_plugin_disable_works_to_recover_from_phase_cycle(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    bad_dir = tmp_path / "bad-plugin"
    bad_dir.mkdir()
    (bad_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "name": "bad",
            "phases": [
                {"name": "p1", "argv": ["/bin/true"], "after": "p2"},
                {"name": "p2", "argv": ["/bin/true"], "after": "p1"},
            ],
        }),
        encoding="utf-8",
    )
    profile_path = tmp_path / "broken.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "plugins": [{"source": f"path:{bad_dir}"}],
        }),
        encoding="utf-8",
    )
    # Profile fails full load because of the cycle, yet `plugin disable bad` still recovers it.
    with pytest.raises(Exception):
        load_profile(profile_path)
    res = CliRunner().invoke(app, ["plugin", "disable", "--profile", str(profile_path), "bad", "--json"])
    assert res.exit_code == 0, res.output
    # After disabling the broken plugin, profile loads cleanly again.
    assert load_profile(profile_path) is not None


# ---------------------------------------------------------------------------
# 6. S-57 & S-58: ssh probe non-fatal exit & claude-client-retry resolution
# ---------------------------------------------------------------------------


def test_s57_ssh_probe_failure_warns_without_failing_sync(tmp_path: Path) -> None:
    tool = tmp_path / "fake-ssh"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    ssh_spec = ExternalPhaseSpec(
        name="ssh",
        kind="probe",
        argv=[str(tool), "ssh"],
        when_installed=str(tool),
        dry_run_args=["--dry-run"],
        json_args=["--json"],
    )
    from machine_fakes import result as mk_result

    fake = FakeRunner().on(
        str(tool),
        reply=mk_result(
            [],
            returncode=1,
            stdout=json.dumps({
                "status": "failed",
                "message": "org.macos-platform.sshd needs root install or reload",
                "actions": ["sudo launchctl bootstrap system ..."],
                "warnings": [],
                "exit_code": 1,
            }),
        ),
    )
    lines: list[str] = []
    report = run_sync(make_profile(tmp_path), phases=[ssh_spec], runner=fake, reporter=lines.append)
    assert report.exit_code == 0
    assert report.failures == []
    assert any("warning (probe, not counted)" in line for line in lines)


def test_s58_client_retry_success_clears_initial_client_failure(tmp_path: Path, monkeypatch) -> None:
    # Direct SyncReport behavior.
    report_ok = SyncReport(
        results=[
            PhaseResult(name="claude-client", status="failed", message="busy", exit_code=2),
            PhaseResult(name="cpa-fingerprint", status="ok"),
            PhaseResult(name="claude-client-retry", status="ok"),
        ],
        kinds={"claude-client": "client", "cpa-fingerprint": "step", "claude-client-retry": "client"},
        retries_of={"claude-client-retry": "claude-client"},
    )
    assert report_ok.failures == []
    assert report_ok.exit_code == 0

    # Negative control 1: if retry ALSO fails, exit code stays nonzero (retry's exit code).
    report_both_fail = SyncReport(
        results=[
            PhaseResult(name="claude-client", status="failed", message="busy", exit_code=2),
            PhaseResult(name="claude-client-retry", status="failed", message="still busy", exit_code=5),
        ],
        kinds={"claude-client": "client", "claude-client-retry": "client"},
        retries_of={"claude-client-retry": "claude-client"},
    )
    assert [r.name for r in report_both_fail.failures] == ["claude-client", "claude-client-retry"]
    assert report_both_fail.exit_code == 2

    # Negative control 2: if retry is skipped, initial failure is NOT cleared.
    report_skipped = SyncReport(
        results=[
            PhaseResult(name="claude-client", status="failed", message="busy", exit_code=3),
            PhaseResult(name="claude-client-retry", status="skipped", message="Skipped by configuration."),
        ],
        kinds={"claude-client": "client", "claude-client-retry": "client"},
        retries_of={"claude-client-retry": "claude-client"},
    )
    assert [r.name for r in report_skipped.failures] == ["claude-client"]
    assert report_skipped.exit_code == 3

    # End-to-end run_sync automatically wires `claude-client-retry` -> `claude-client`.
    tool = tmp_path / "sup"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    from machine_fakes import result as mk_result

    fake = (
        FakeRunner()
        .on(str(tool), "respawn", "--retry-only", reply=mk_result([], returncode=0, stdout='{"status": "ok"}\n'))
        .on(str(tool), "respawn", reply=mk_result([], returncode=2, stdout='{"status": "failed", "exit_code": 2}\n'))
    )
    specs = [
        ExternalPhaseSpec(
            name="claude-client",
            kind="client",
            argv=[str(tool), "respawn"],
            when_installed=str(tool),
            dry_run_args=[],
            json_args=[],
        ),
        ExternalPhaseSpec(
            name="claude-client-retry",
            kind="client",
            argv=[str(tool), "respawn", "--retry-only"],
            when_installed=str(tool),
            dry_run_args=[],
            json_args=[],
        ),
    ]
    ran = run_sync(make_profile(tmp_path), phases=specs, runner=fake)
    assert ran.exit_code == 0 and ran.failures == []


# ---------------------------------------------------------------------------
# 7. D-13 (plugins.py): offline warm-cache degradation & atomic fallback clone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
def test_plugin_fetch_prunes_only_stale_staging_without_following_symlinks(tmp_path: Path, dry_run: bool) -> None:
    from mpcli.plugins import resolve_profile_plugins, run_fetch_plugins_phase

    profile = make_profile(tmp_path)
    cache_root = tmp_path / "cache" / "plugins"
    stale, fresh, other = [cache_root / name for name in (".staging-crashed", ".staging-current", ".unrelated")]
    for directory in (stale, fresh, other):
        directory.mkdir(parents=True)
        (directory / "data").touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_text("keep")
    stale_link = cache_root / ".staging-symlink"
    stale_link.symlink_to(outside, target_is_directory=True)
    now = time.time()
    old = now - 2 * 60 * 60
    for entry in (stale, stale_link, other):
        os.utime(entry, (old, old), follow_symlinks=False)
    # A fresh link to an old directory must not be classified using its target's mtime.
    fresh_link = cache_root / ".staging-fresh-link"
    fresh_link.symlink_to(other, target_is_directory=True)
    lock = cache_root.parent / ".plugins.lock"

    resolve_profile_plugins(profile)
    assert stale.is_dir() and stale_link.is_symlink() and not lock.exists()
    fake = FakeRunner(strict=True)
    outcome = run_fetch_plugins_phase(profile, dry_run=dry_run, runner=fake)
    assert outcome.status == "changed" and not outcome.warnings
    verb = "prune" if dry_run else "pruned"  # CLI reporters supply the dry-run "would" prefix.
    assert outcome.actions == tuple(f"{verb} stale plugin staging {entry}" for entry in (stale, stale_link))
    assert stale.exists() is dry_run and stale_link.is_symlink() is dry_run
    assert (fresh / "data").exists() and fresh_link.is_symlink() and (other / "data").exists()
    assert (outside / "data").read_text() == "keep"
    assert fake.calls == []
    assert lock.exists() == (not dry_run)

    if dry_run:
        profile_path = tmp_path / "profile.yaml"
        profile_path.write_text(yaml.safe_dump({"cache_dir": profile.cache_dir, "state_dir": profile.state_dir}))
        cli = CliRunner().invoke(app, ["plugin", "update", "--profile", str(profile_path), "--dry-run"])
        assert cli.exit_code == 0, cli.output
        assert f"would prune stale plugin staging {stale}" in cli.output and "would would" not in cli.output
        assert stale.is_dir() and stale_link.is_symlink() and not lock.exists()


def test_plugin_fetch_refuses_to_sweep_symlinked_cache(tmp_path: Path) -> None:
    from mpcli.plugins import run_fetch_plugins_phase

    profile = make_profile(tmp_path)
    cache = tmp_path / "cache"
    cache.mkdir()
    outside = tmp_path / "outside"
    stale = outside / ".staging-crashed"
    stale.mkdir(parents=True)
    os.utime(stale, (1, 1))
    (cache / "plugins").symlink_to(outside, target_is_directory=True)
    outcome = run_fetch_plugins_phase(profile, dry_run=False, runner=FakeRunner(strict=True))
    assert outcome.failed and "symlinked plugins cache" in outcome.message
    assert stale.is_dir() and not (cache / ".plugins.lock").exists()


def test_plugin_fetch_holds_cache_lock_during_sweep_and_clone(tmp_path: Path, monkeypatch) -> None:
    from mpcore.fs import file_lock, remove_path_safe
    from mpcli import plugins

    profile = make_profile(tmp_path, plugins=[plugins.PluginLoadSpec(source="github:acme/demo")])
    cache_root = tmp_path / "cache" / "plugins"
    stale = cache_root / ".staging-crashed"
    stale.mkdir(parents=True)
    os.utime(stale, (1, 1))
    lock = cache_root.parent / ".plugins.lock"

    def assert_locked():
        with pytest.raises(BlockingIOError), file_lock(lock, blocking=False):
            pytest.fail("Plugin cache lock is not held")

    def remove_staging(path):
        assert_locked()
        return remove_path_safe(path)

    def clone(argv, _):
        assert_locked()
        (Path(argv[-1]) / ".git").mkdir(parents=True)

    monkeypatch.setattr(plugins, "remove_path_safe", remove_staging)
    outcome = plugins.run_fetch_plugins_phase(profile, dry_run=False, runner=FakeRunner(strict=True).on("git", "clone", reply=clone))
    assert outcome.status == "changed" and not stale.exists()
    assert (cache_root / "acme__demo" / ".git").is_dir()


def test_d13_plugins_fetch_offline_uses_warm_cache_at_requested_ref(tmp_path: Path, monkeypatch) -> None:
    from machine_fakes import result as mk_result
    from mpcli.plugins import PluginLoadSpec, resolve_profile_plugins, run_fetch_plugins_phase

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    checkout = tmp_path / "cache" / "plugins" / "acme__demo"
    (checkout / ".git").mkdir(parents=True)
    (checkout / ".git" / "mactrl-fetched-ref").write_text("v1.2.3\n", encoding="utf-8")
    (checkout / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "name": "demo", "phases": []}),
        encoding="utf-8",
    )

    profile = make_profile(
        tmp_path,
        enabled_modules=["core"],
        plugins=[PluginLoadSpec(source="github:acme/demo@v1.2.3", module="core")],
    )

    # Simulate GitHub unreachable during `git fetch`.
    offline_runner = FakeRunner().on(
        "git", "-C", str(checkout), "fetch",
        reply=mk_result([], returncode=128, stderr="fatal: unable to access 'https://github.com/acme/demo.git/'"),
    )
    res = run_fetch_plugins_phase(profile, dry_run=False, runner=offline_runner)
    assert res.status == "ok" and res.exit_code == 0
    assert "stale/offline" in res.message
    assert any("stale/offline" in w for w in res.warnings)
    assert res.details["stale_offline"] == ["demo"]

    # Negative control: if the cached checkout is at a DIFFERENT ref (v1.2.3 != v2.0.0), offline fetch MUST fail.
    profile_mismatch = make_profile(
        tmp_path,
        enabled_modules=["core"],
        plugins=[PluginLoadSpec(source="github:acme/demo@v2.0.0", module="core")],
    )
    res_mismatch = run_fetch_plugins_phase(profile_mismatch, dry_run=False, runner=offline_runner)
    assert res_mismatch.status == "failed" and res_mismatch.exit_code == 1

    # Pre-existing checkout without marker file works via local git rev-parse/symbolic-ref.
    (checkout / ".git" / "mactrl-fetched-ref").unlink()
    offline_with_git_meta = (
        FakeRunner()
        .on("git", "-C", str(checkout), "fetch", reply=mk_result([], returncode=128, stderr="offline"))
        .on("git", "-C", str(checkout), "rev-parse", "--verify", "-q", "HEAD^{commit}", reply="deadbeef1234567890\n")
        .on("git", "-C", str(checkout), "symbolic-ref", reply="v1.2.3\n")
    )
    res_meta = run_fetch_plugins_phase(profile, dry_run=False, runner=offline_with_git_meta)
    assert res_meta.status == "ok" and "stale/offline" in res_meta.message

    # Running `run_sync` with `plugins-fetch` gate offline does NOT skip downstream phases.
    monkeypatch.setattr(phases_mod, "PHASES", (
        PhaseSpec("plugins-fetch", "mpcli.plugins:run_fetch_plugins_phase", "gate"),
    ))
    monkeypatch.setattr(phases_mod, "PHASE_NAMES", frozenset({"plugins-fetch"}))
    sync_report = run_sync(profile, dry_run=False, runner=offline_with_git_meta)
    assert sync_report.exit_code == 0
    assert resolve_profile_plugins(profile).plugins[0].status == "active"


def test_d13_fallback_sha_clone_failure_leaves_no_partial_checkout(tmp_path: Path, monkeypatch) -> None:
    from machine_fakes import result as mk_result
    from mpcli.plugins import PluginLoadSpec, resolve_profile_plugins, run_fetch_plugins_phase

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    checkout = tmp_path / "cache" / "plugins" / "acme__pinned"
    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"

    profile = make_profile(
        tmp_path,
        enabled_modules=["core"],
        plugins=[PluginLoadSpec(source=f"github:acme/pinned@{sha}", module="core")],
    )

    def handle_git(argv, _):
        if argv[:2] == ["git", "clone"] and "--branch" in argv:
            return mk_result(argv, returncode=128, stderr="Remote branch not found")
        if argv[:2] == ["git", "clone"]:
            dest = Path(argv[-1])
            (dest / ".git").mkdir(parents=True)
            (dest / "mactrl-plugin.yaml").write_text("schema_version: 1\nname: wrong-ref\n", encoding="utf-8")
            return mk_result(argv, returncode=0)
        if argv[0] == "git" and "fetch" in argv:
            return mk_result(argv, returncode=128, stderr="fatal: couldn't find remote ref")
        return mk_result(argv, returncode=0)

    runner = FakeRunner().on("git", reply=handle_git)
    res = run_fetch_plugins_phase(profile, dry_run=False, runner=runner)
    assert res.status == "failed" and res.exit_code == 1
    assert not checkout.exists()
    assert not (checkout / ".git").exists()
    assert list((tmp_path / "cache" / "plugins").iterdir()) == []
    assert resolve_profile_plugins(profile).plugins[0].status == "uncached"

    # Positive control: when fallback SHA fetch + checkout succeed, checkout moves atomically with ref marker.
    def handle_git_ok(argv, _):
        if argv[:2] == ["git", "clone"] and "--branch" in argv:
            return mk_result(argv, returncode=128, stderr="Remote branch not found")
        if argv[:2] == ["git", "clone"]:
            dest = Path(argv[-1])
            (dest / ".git").mkdir(parents=True)
            (dest / "mactrl-plugin.yaml").write_text("schema_version: 1\nname: pinned\n", encoding="utf-8")
            return mk_result(argv, returncode=0)
        return mk_result(argv, returncode=0)

    res_ok = run_fetch_plugins_phase(profile, dry_run=False, runner=FakeRunner().on("git", reply=handle_git_ok))
    assert res_ok.status == "changed" and res_ok.exit_code == 0
    assert (checkout / ".git" / "mactrl-fetched-ref").read_text(encoding="utf-8").strip() == sha
    assert resolve_profile_plugins(profile).plugins[0].status == "active"
