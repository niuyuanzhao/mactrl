"""Orchestrator, built-in phase registry, external plugin protocol, and `update`/`run` dispatcher tests."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import sys
import textwrap

import pytest
from typer.testing import CliRunner

from machine_fakes import FakeRunner, make_profile, result
from mpcli import phases
from mpcli.legacy import LEGACY_NAMES
from mpcli.main import app
from mpcli.phases import PhaseResult, PhaseSpec, coerce_result, run_phase_spec, run_sync
from mpcli.plugins import (
    ExternalCommandSpec, ExternalPhaseSpec, discover_manifest, expand_argv, plan_phase_order, run_external_command,
    run_external_phase,
)

@pytest.fixture(autouse=True)
def isolate_profile_environment(monkeypatch):
    for key in ("MACTRL_PROFILE", "MACCTL_PROFILE", "MACTRL_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)


BUILTIN_ORDER = [
    "plugins-fetch", "brew-upgrade", "unquarantine", "brew-cleanup", "prune-cask-installers",
    "prune-stale-dbus-agent", "python", "node", "rust", "github-apps", "sourceforge-apps", "pake",
    "fonts", "zsh-plugins", "zsh", "hammerspoon", "tmux", "host", "services", "restart-stale",
]


@pytest.fixture()
def plugin(tmp_path, monkeypatch):
    """A throwaway plug-in module whose phases record their calls."""
    source = textwrap.dedent('''
        CALLS = []
        def ok(profile, *, dry_run):
            CALLS.append(("ok", dry_run))
            return {"status": "ok"}
        def changed(profile, *, dry_run, runner=None):
            CALLS.append(("changed", runner))
            return {"status": "changed", "actions": ["did it"]}
        def fail(profile, *, dry_run):
            CALLS.append(("fail", dry_run))
            return {"ok": False, "message": "broken", "exit_code": 7}
        def boom(profile, *, dry_run):
            raise RuntimeError("exploded")
        def weird(profile, *, dry_run):
            return 42
    ''')
    (tmp_path / "mp_fake_phases.py").write_text(source)
    (tmp_path / "mp_broken_phases.py").write_text("import mp_missing_dependency_for_tests\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("mp_fake_phases", None)
    import mp_fake_phases
    yield mp_fake_phases
    sys.modules.pop("mp_fake_phases", None)
    sys.modules.pop("mp_broken_phases", None)


def _specs(*rows):
    return [PhaseSpec(name, f"mp_fake_phases:{target}" if ":" not in target else target, kind)
            for name, target, kind in rows]


def test_registry_contains_only_generic_builtin_phases_in_order():
    assert [spec.name for spec in phases.PHASES] == BUILTIN_ORDER
    kinds = {spec.name: spec.kind for spec in phases.PHASES}
    assert kinds["brew-upgrade"] == kinds["brew-cleanup"] == kinds["python"] == "gate"
    assert {name for name, kind in kinds.items() if kind == "probe"} == {"host"}


def test_step_failures_are_recorded_and_later_phases_still_run(tmp_path, plugin):
    lines = []
    report = run_sync(make_profile(tmp_path), reporter=lines.append, phases=_specs(
        ("a", "fail", "step"), ("b", "boom", "step"), ("c", "ok", "step")))
    assert [r.status for r in report.results] == ["failed", "failed", "ok"]
    assert report.exit_code == 1 and [r.name for r in report.failures] == ["a", "b"]
    assert any("ran to completion" in line for line in lines)
    assert "RuntimeError: exploded" in report.results[1].message


def test_a_failed_gate_skips_later_phases_unless_keep_going(tmp_path, plugin):
    specs = _specs(("gate", "fail", "gate"), ("after", "ok", "step"))
    report = run_sync(make_profile(tmp_path), phases=specs)
    assert [r.status for r in report.results] == ["failed", "skipped"]
    assert ("ok", False) not in plugin.CALLS
    report = run_sync(make_profile(tmp_path), phases=specs, keep_going=True)
    assert [r.status for r in report.results] == ["failed", "ok"]


def test_probe_and_cleanup_failures_only_warn(tmp_path, plugin):
    report = run_sync(make_profile(tmp_path), phases=_specs(("p", "fail", "probe"), ("c", "boom", "cleanup")))
    assert [r.status for r in report.results] == ["failed", "failed"]
    assert report.exit_code == 0 and report.failures == []


def test_client_failure_code_becomes_the_exit_code(tmp_path, plugin):
    report = run_sync(make_profile(tmp_path), phases=_specs(("s", "boom", "step"), ("client", "fail", "client")))
    assert report.exit_code == 7


def test_missing_module_is_not_installed_but_a_broken_dependency_fails(tmp_path, plugin):
    absent = run_phase_spec(PhaseSpec("x", "mp_absent_module_for_tests:run_phase"), make_profile(tmp_path),
                            dry_run=False)
    assert absent.status == "not_installed" and "not installed" in absent.message
    missing_attr = run_phase_spec(PhaseSpec("y", "mp_fake_phases:nope"), make_profile(tmp_path), dry_run=False)
    assert missing_attr.status == "not_installed"
    broken = run_phase_spec(PhaseSpec("z", "mp_broken_phases:run_phase"), make_profile(tmp_path), dry_run=False)
    assert broken.status == "failed" and "mp_missing_dependency_for_tests" in broken.message


def test_runner_and_dry_run_are_passed_only_where_accepted(tmp_path, plugin):
    fake = FakeRunner()
    run_sync(make_profile(tmp_path), dry_run=True, runner=fake, phases=_specs(("a", "ok", "step"),
                                                                             ("b", "changed", "step")))
    assert plugin.CALLS == [("ok", True), ("changed", fake)]


def test_configured_skips_are_not_failures_including_external_phases(tmp_path, plugin):
    profile = make_profile(tmp_path, skip_phases=["fonts"])
    report = run_sync(profile, phases=[PhaseSpec("fonts", "mp_fake_phases:fail", "step")])
    assert report.results[0].status == "skipped" and report.exit_code == 0

    ext = ExternalPhaseSpec(name="custom-tool", argv=["/bin/true"], after="python")
    profile_ext = make_profile(tmp_path, skip_phases=["custom-tool"], external_phases=[ext])
    report_ext = run_sync(profile_ext, only=["custom-tool"])
    assert report_ext.results[0].status == "skipped" and report_ext.exit_code == 0


def test_unknown_phase_names_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="Unknown phase"):
        run_sync(make_profile(tmp_path), only=["not-a-phase"])
    with pytest.raises(ValueError, match="Unknown phase"):
        make_profile(tmp_path, skip_phases=["not-a-phase"])


@pytest.mark.parametrize(("raw", "status", "code"), [
    ({"status": "changed"}, "changed", 0),
    ({"ok": True}, "ok", 0),
    ({"ok": False}, "failed", 1),
    ({"message": "x"}, "failed", 1),
    (42, "failed", 1),
    (PhaseResult(name="other", status="ok"), "ok", 0),
])
def test_coerce_result_normalizes_plugin_returns(raw, status, code):
    result_ = coerce_result("n", raw)
    assert (result_.name, result_.status, result_.exit_code) == ("n", status, code)


def _profile_file(tmp_path, **fields):
    path = tmp_path / "machine.json"
    path.write_text(json.dumps({"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"),
                                **fields}))
    return path


def test_every_builtin_wrapper_command_name_is_a_macctl_command(monkeypatch):
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    names = {info.name for info in app.registered_commands} | {info.name for info in app.registered_groups}
    assert LEGACY_NAMES <= names
    res = CliRunner().invoke(app, ["completion-data", "legacy-names"])
    assert res.exit_code == 0 and LEGACY_NAMES == set(res.output.split())


def test_bare_update_runs_the_full_sync_from_the_environment_profile(tmp_path, plugin, monkeypatch):
    monkeypatch.setattr(phases, "PHASES", tuple(_specs(("a", "changed", "step"), ("b", "fail", "step"))))
    monkeypatch.setattr(phases, "PHASE_NAMES", frozenset({"a", "b"}))
    profile = _profile_file(tmp_path)
    res = CliRunner().invoke(app, ["update"], env={"MACCTL_PROFILE": str(profile)}, obj=FakeRunner())
    assert res.exit_code == 1
    assert "==> [1/2] a" in res.output and "b (failed, rc=7): broken" in res.output


def test_update_without_a_profile_fails_clearly(monkeypatch):
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    res = CliRunner().invoke(app, ["update"])
    assert res.exit_code == 2 and "MACTRL_PROFILE" in res.output


def test_update_forwards_unknown_actions_to_brew(monkeypatch):
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: "/fake/brew")
    fake = FakeRunner()
    res = CliRunner().invoke(app, ["update", "outdated", "--greedy"], obj=fake)
    assert res.exit_code == 0 and fake.argvs() == [["/fake/brew", "outdated", "--greedy"]]
    assert fake.calls[0].capture is False


def test_update_forwards_known_names_with_their_arguments(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr("mpcli.brew.register", lambda profile, action, operands, runner=None:
                        seen.append((action, operands)) or 0)
    profile = _profile_file(tmp_path)
    res = CliRunner().invoke(app, ["update", "install", "--cask", "foo"], env={"MACCTL_PROFILE": str(profile)})
    assert res.exit_code == 0 and seen == [("install", ["--cask", "foo"])]


def test_external_command_dispatch_via_update_and_run(tmp_path, monkeypatch):
    tool = tmp_path / "my-tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    profile = _profile_file(
        tmp_path,
        external_commands={
            "mytool": {
                "argv": [str(tool), "--cfg", "{profile_dir}/my.yaml"],
                "completion_argv": [str(tool), "completions"],
                "description": "Custom tool",
            },
            "missingtool": {
                "argv": ["/nonexistent/bin/missingtool"],
            },
        },
    )
    fake = (FakeRunner()
            .on(str(tool), "--cfg", reply=result([], returncode=5))
            .on(str(tool), "completions", reply="sub-a\nsub-b\n"))
    res_update = CliRunner().invoke(app, ["update", "mytool", "status", "--verbose"],
                                    env={"MACCTL_PROFILE": str(profile)}, obj=fake)
    assert res_update.exit_code == 5
    assert fake.argvs()[0] == [str(tool), "--cfg", f"{tmp_path}/my.yaml", "status", "--verbose"]
    assert fake.calls[0].env["MACCTL_PROFILE"] == str(profile)

    res_run = CliRunner().invoke(app, ["run", "mytool", "check"],
                                 env={"MACCTL_PROFILE": str(profile)}, obj=fake)
    assert res_run.exit_code == 5
    assert fake.argvs()[1] == [str(tool), "--cfg", f"{tmp_path}/my.yaml", "check"]

    res_missing = CliRunner().invoke(app, ["run", "missingtool", "check"],
                                     env={"MACCTL_PROFILE": str(profile)}, obj=fake)
    assert res_missing.exit_code == 3 and "not installed" in res_missing.output

    # Completion data includes external command names and invokes completion_argv.
    comp_names = CliRunner().invoke(app, ["completion-data", "legacy-names"],
                                    env={"MACCTL_PROFILE": str(profile)}, obj=fake)
    assert comp_names.exit_code == 0 and "mytool" in comp_names.output.split()
    comp_subs = CliRunner().invoke(app, ["completion-data", "mytool"],
                                   env={"MACCTL_PROFILE": str(profile)}, obj=fake)
    assert comp_subs.exit_code == 0 and comp_subs.output.split() == ["sub-a", "sub-b"]


def test_sync_json_reports_every_phase(tmp_path, plugin, monkeypatch):
    monkeypatch.setattr(phases, "PHASES", tuple(_specs(("a", "ok", "probe"))))
    monkeypatch.setattr(phases, "PHASE_NAMES", frozenset({"a"}))
    res = CliRunner().invoke(app, ["sync", "--profile", str(_profile_file(tmp_path)), "--json"])
    data = json.loads(res.output)
    assert res.exit_code == 0 and data["ok"] and data["results"][0]["name"] == "a"


def test_phases_command_lists_builtin_and_profile_external_phases(tmp_path, monkeypatch):
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    res = CliRunner().invoke(app, ["phases", "--json"])
    rows = {row["name"]: row for row in json.loads(res.output)}
    assert rows["brew-upgrade"]["module"] == "installed" and rows["zsh"]["module"] == "installed"
    assert set(rows) == set(BUILTIN_ORDER)

    tool = tmp_path / "ext-bin"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    profile = _profile_file(
        tmp_path,
        external_phases=[
            {"name": "ext-present", "argv": [str(tool), "sync"], "after": "python"},
            {"name": "ext-absent", "argv": ["/nonexistent/ext-absent", "sync"], "before": "zsh"},
        ],
    )
    res_ext = CliRunner().invoke(app, ["phases", "--profile", str(profile), "--json"])
    rows_ext = json.loads(res_ext.output)
    names_ext = [row["name"] for row in rows_ext]
    by_name = {row["name"]: row for row in rows_ext}
    assert names_ext.index("python") < names_ext.index("ext-present")
    assert names_ext.index("ext-absent") < names_ext.index("zsh")
    assert by_name["ext-present"]["module"] == "installed" and by_name["ext-present"]["source"] == "external"
    assert by_name["ext-absent"]["module"] == "not installed"


def test_plan_phase_order_honors_before_after_and_detects_cycles():
    builtin = [PhaseSpec("a", "m:a"), PhaseSpec("b", "m:b"), PhaseSpec("c", "m:c")]
    ext = [
        ExternalPhaseSpec(name="after-a", argv=["/bin/true"], after="a"),
        ExternalPhaseSpec(name="before-c", argv=["/bin/true"], before="c"),
        ExternalPhaseSpec(name="tail-1", argv=["/bin/true"]),
        ExternalPhaseSpec(name="tail-2", argv=["/bin/true"]),
    ]
    merged = [s.name for s in plan_phase_order(builtin, ext).phases]
    assert merged.index("a") < merged.index("after-a") < merged.index("b")
    assert merged.index("before-c") < merged.index("c")
    assert merged[-2:] == ["tail-1", "tail-2"]

    with pytest.raises(ValueError, match="Cycle detected"):
        plan_phase_order(builtin, [
            ExternalPhaseSpec(name="x", argv=["/bin/true"], after="y"),
            ExternalPhaseSpec(name="y", argv=["/bin/true"], after="x"),
        ])

    with pytest.raises(ValueError, match="Cycle detected"):
        plan_phase_order(builtin, [
            ExternalPhaseSpec(name="impossible", argv=["/bin/true"], after="c", before="a"),
        ])

    # Unknown anchors are treated as soft edges (ignored rather than raising ValueError).
    from mpcli.plugins import IgnoredPhaseEdge

    soft_plan = plan_phase_order(builtin, [ExternalPhaseSpec(name="x", argv=["/bin/true"], after="nope")])
    assert [s.name for s in soft_plan.phases] == ["a", "b", "c", "x"]
    assert soft_plan.ignored_edges == (IgnoredPhaseEdge(phase="x", direction="after", target="nope"),)


def test_run_external_phase_handles_json_plain_and_missing_binaries(tmp_path):
    tool = tmp_path / "sync-tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    profile = make_profile(tmp_path, profile_path=str(tmp_path / "machine.yaml"))

    spec_opt = ExternalPhaseSpec(name="opt-missing", argv=["/no/such/bin", "sync"], optional=True)
    res_opt = run_external_phase(spec_opt, profile, dry_run=False)
    assert (res_opt.status, res_opt.exit_code) == ("skipped", 0)

    spec_req = ExternalPhaseSpec(name="req-missing", argv=["/no/such/bin", "sync"], optional=False)
    res_req = run_external_phase(spec_req, profile, dry_run=False)
    assert (res_req.status, res_req.exit_code) == ("not_installed", 1)

    spec_json = ExternalPhaseSpec(
        name="json-tool",
        argv=[str(tool), "--cfg", "{profile_dir}/cfg.yaml", "--state", "{state_dir}", "--cache", "{cache_dir}"],
        env={"CUSTOM": "{profile}"},
    )
    fake = FakeRunner().on(
        str(tool),
        reply=json.dumps({"status": "changed", "actions": ["synced 1 item"], "message": "done"}),
    )
    res_json = run_external_phase(spec_json, profile, dry_run=True, runner=fake)
    assert res_json.status == "changed" and res_json.actions == ("synced 1 item",)
    assert fake.argvs()[0] == [
        str(tool), "--cfg", f"{tmp_path}/cfg.yaml",
        "--state", str(tmp_path / "state"), "--cache", str(tmp_path / "cache"),
        "--dry-run", "--json",
    ]
    assert fake.calls[0].env["CUSTOM"] == str(tmp_path / "machine.yaml")
    assert fake.calls[0].env["MACCTL_PROFILE"] == str(tmp_path / "machine.yaml")

    # Plain exit-code fallback when stdout is not JSON.
    fake_plain = FakeRunner().on(str(tool), reply="all good\n")
    res_plain = run_external_phase(ExternalPhaseSpec(name="plain", argv=[str(tool)]), profile, runner=fake_plain)
    assert res_plain.status == "ok" and res_plain.message == "all good"

    fake_fail = FakeRunner().on(str(tool), reply=result([], returncode=2, stderr="boom"))
    res_fail = run_external_phase(ExternalPhaseSpec(name="fail", argv=[str(tool)]), profile, runner=fake_fail)
    assert res_fail.status == "failed" and res_fail.exit_code == 2


def test_plugin_discover_cli_and_manifest_validation(tmp_path):
    valid = {"schema_version": 1, "name": "sample-plugin", "phases": [], "commands": {}}
    fake = FakeRunner().on("sample-bin", "--wrapper-manifest", reply=json.dumps(valid))
    assert discover_manifest("sample-bin", runner=fake) == valid

    res = CliRunner().invoke(app, ["plugin", "discover", "sample-bin", "--json"], obj=fake)
    assert res.exit_code == 0 and json.loads(res.output) == valid

    bad_version = FakeRunner().on("bad-bin", "--wrapper-manifest", reply=json.dumps({"schema_version": 99, "name": "x"}))
    with pytest.raises(ValueError, match="schema_version"):
        discover_manifest("bad-bin", runner=bad_version)


def test_mpcli_has_zero_hardcoded_external_product_imports_or_references():
    import mpcli

    forbidden = re.compile(
        r"\b(mpcontainers|mpgateway|mpworkspace|mpclaude|mpcanvas|mpcolab|mpvoice|mpsearchrag"
        r"|tailscale_lanproxy|rime_rerank|macos_pdf_tools"
        r"|rime|okular|inkscape|vpnbox|codeserver|cpa|agy|codex)\b",
        re.IGNORECASE,
    )
    for source in Path(mpcli.__file__).parent.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else (
                [node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            for name in names:
                assert not forbidden.search(name), f"Forbidden import {name!r} in {source}"
        matches = forbidden.findall(text)
        assert not matches, f"Forbidden reference(s) {matches!r} in {source}"
