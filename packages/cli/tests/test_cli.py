import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mpcore.launchd import ServiceSpec, render_plist_bytes
from mpcore.process import ProcessResult
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem
from mpcli.main import app
from mpcli.manifest import PackageListAdapter, build_adapters, load_profile


_READ_BREW = ("brew", "list", "--formula", "--full-name", "-1")


def _result(argv, *, stdout=b"", stderr=b"", returncode=0, timed_out=False):
    return ProcessResult(argv=list(argv), returncode=returncode, stdout=stdout, stderr=stderr,
                         timed_out=timed_out, duration_ms=0)


class FakeHost:
    def __init__(self, *, packages=(), service_running=False, change_packages=True):
        self.packages = set(packages)
        self.service_running = service_running
        self.change_packages = change_packages
        self.calls = []

    def __call__(self, argv):
        command = tuple(argv)
        self.calls.append(command)
        if command == _READ_BREW:
            return _result(argv, stdout="\n".join(sorted(self.packages)).encode())
        if command[:2] == ("/bin/launchctl", "print"):
            if self.service_running:
                return _result(argv, stdout=b"state = running\npid = 123\n")
            return _result(argv, returncode=3, stderr=b"Could not find service")
        if command[:2] == ("/bin/launchctl", "bootstrap"):
            assert Path(argv[-1]).is_file()
            self.service_running = True
        elif command[:2] == ("/bin/launchctl", "bootout"):
            self.service_running = False
        elif command[:4] == ("brew", "install", "--formula", "--"):
            if self.change_packages:
                self.packages.add(argv[-1])
        elif command[:4] == ("brew", "uninstall", "--formula", "--"):
            if self.change_packages:
                self.packages.discard(argv[-1])
        else:
            pytest.fail(f"Unexpected command: {argv!r}")
        return _result(argv)


def _profile(tmp_path, **fields):
    path = tmp_path / "machine.json"
    path.write_text(json.dumps({"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"), **fields}))
    return path


def _invoke(path, command, runner, *flags):
    result = CliRunner().invoke(app, [command, "--profile", str(path), "--json", *flags], obj=runner)
    return result.exit_code, json.loads(result.stdout)


@pytest.mark.parametrize("extension,text", [
    ("json", '{"state_dir":"/state","cache_dir":"/cache"}'),
    ("yaml", "state_dir: /state\ncache_dir: /cache\n"),
    ("toml", 'state_dir="/state"\ncache_dir="/cache"\n'),
])
def test_profile_formats(tmp_path, extension, text):
    path = tmp_path / f"machine.{extension}"
    path.write_text(text)
    assert load_profile(path).state_dir == "/state"
    assert _invoke(path, "check", FakeHost()) == (0, {"converged": True, "has_changes": False, "plans": []})


@pytest.mark.parametrize("content", [None, "", "{not json", '{"state_dir":"/state"}'])
@pytest.mark.parametrize("command", ["plan", "check", "apply", "status", "doctor"])
def test_required_profile_fails_closed(tmp_path, content, command):
    path = tmp_path / "machine.json"
    if content is not None:
        path.write_text(content)
    runner = FakeHost()
    code, payload = _invoke(path, command, runner)
    assert code != 0
    assert payload.get("error") or payload["findings"][0]["ok"] is False
    assert runner.calls == []


@pytest.mark.parametrize("extension,text", [
    ("yaml", "state_dir: [private-canary"),
    ("toml", 'state_dir = ["private-canary"'),
])
@pytest.mark.parametrize("command", ["plan", "apply", "doctor"])
def test_malformed_profile_other_formats(tmp_path, extension, text, command):
    path = tmp_path / f"machine.{extension}"
    path.write_text(text)
    runner = FakeHost()
    code, payload = _invoke(path, command, runner)
    message = payload["findings"][0]["message"] if command == "doctor" else payload["error"]
    assert code != 0 and message == f"Malformed {extension.upper()} profile."
    assert "private-canary" not in json.dumps(payload)
    assert runner.calls == [] and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("command,flags,exit_code", [
    ("plan", ("--allow-prune",), 0), ("check", (), 1), ("status", (), 0),
    ("apply", ("--dry-run", "--allow-prune"), 0),
])
def test_read_only_commands(tmp_path, command, flags, exit_code):
    service = ServiceSpec(label="example.worker", program_arguments=["/usr/bin/true"])
    path = _profile(tmp_path, packages={"brew": ["jq"]}, services=[service.model_dump()])
    plists = tmp_path / "state" / "launchd"
    plists.mkdir(parents=True)
    plist = plists / "example.worker.plist"
    before = render_plist_bytes(service)
    plist.write_bytes(before)
    snapshot = plist.stat()
    runner = FakeHost(packages=["unrelated"])
    code, payload = _invoke(path, command, runner, *flags)
    assert code == exit_code
    launchd, brew = runner.calls
    assert launchd[:2] == ("/bin/launchctl", "print") and launchd[-1].endswith("/example.worker")
    assert brew == _READ_BREW
    assert list(plists.iterdir()) == [plist]
    assert (plist.stat().st_ino, plist.stat().st_mtime_ns) == (snapshot.st_ino, snapshot.st_mtime_ns)
    assert plist.read_bytes() == before
    if command == "status":
        assert payload["adapters"][1]["items"] == [{"id": "unrelated", "managed": False, "observed": True}]
        assert payload["adapters"][0]["items"][0]["observed"] is False
    else:
        assert payload["has_changes"] is True
        assert [action["op"] for plan in payload["plans"] for action in plan["actions"]] == ["update", "add"]
        assert payload["plans"][1]["pruned_skipped"] == ["unrelated"]
    assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize("command", ["plan", "apply"])
@pytest.mark.parametrize("failure,detail", [
    ({"timed_out": True, "returncode": None}, "timed out"),
    ({"returncode": 1}, "exit 1"),
])
def test_launchctl_print_failure_does_not_change_plist(tmp_path, command, failure, detail):
    service = ServiceSpec(label="example.worker", program_arguments=["/usr/bin/true"])
    path = _profile(tmp_path, services=[service.model_dump()])
    plists = tmp_path / "state" / "launchd"
    plists.mkdir(parents=True)
    plist = plists / "example.worker.plist"
    before = render_plist_bytes(service)
    plist.write_bytes(before)
    snapshot = plist.stat()
    calls = []

    def runner(argv):
        calls.append(tuple(argv))
        assert argv[:2] == ["/bin/launchctl", "print"]
        return _result(argv, **failure)

    code, payload = _invoke(path, command, runner)
    assert code == 2 and "launchctl print failed" in payload["error"] and detail in payload["error"]
    assert len(calls) == 1 and calls[0][-1].endswith("/example.worker")
    assert list(plists.iterdir()) == [plist]
    assert plist.read_bytes() == before
    assert (plist.stat().st_ino, plist.stat().st_mtime_ns) == (snapshot.st_ino, snapshot.st_mtime_ns)


def test_apply_verifies_and_next_check_converges(tmp_path):
    path = _profile(tmp_path, packages={"brew": ["jq"]}, services=[{
        "label": "example.worker", "program_arguments": ["/usr/bin/true"],
    }])
    runner = FakeHost(packages=["unrelated"])
    code, payload = _invoke(path, "apply", runner, "--allow-prune")
    assert code == 0 and payload["ok"]
    assert runner.packages == {"jq", "unrelated"}
    assert ("brew", "install", "--formula", "--", "jq") in runner.calls
    assert any(argv[:2] == ("/bin/launchctl", "bootstrap") for argv in runner.calls)
    runner.calls.clear()
    code, payload = _invoke(path, "check", runner)
    assert code == 0 and payload["converged"]
    assert len(runner.calls) == 2


def test_apply_rejects_install_without_live_evidence(tmp_path):
    path = _profile(tmp_path, packages={"brew": ["jq"]})
    code, payload = _invoke(path, "apply", FakeHost(change_packages=False))
    assert code == 1
    assert payload["reports"][0]["verified"] is False
    assert payload["reports"][0]["errors"]


def test_disabled_modules_create_no_adapters_actions_or_probes(tmp_path):
    path = _profile(tmp_path, services=[{"label": "example.worker", "program_arguments": ["/usr/bin/true"]}],
                    packages={"brew": ["jq"], "npm": ["@example/tool"]},
                    service_modules={"example.worker": "feature"},
                    package_modules={"brew": "feature", "npm:@example/tool": "feature"})
    runner = FakeHost()
    assert build_adapters(load_profile(path), runner=runner) == []
    assert _invoke(path, "plan", runner, "--allow-prune") == (0, {"has_changes": False, "plans": []})
    assert _invoke(path, "apply", runner) == (0, {"ok": True, "dry_run": False, "reports": []})
    assert runner.calls == []
    assert not (tmp_path / "state").exists()


def test_allow_prune_preserves_installed_disabled_resources(tmp_path):
    disabled = ServiceSpec(label="example.disabled", program_arguments=["/usr/bin/true"])
    path = _profile(tmp_path, enabled_modules=["active"], packages={"brew": ["jq", "disabled-formula"]},
                    package_modules={"brew:jq": "active", "brew:disabled-formula": "inactive"},
                    services=[{"label": "example.active", "program_arguments": ["/usr/bin/true"]},
                              disabled.model_dump()],
                    service_modules={"example.active": "active", disabled.label: "inactive"})
    plists = tmp_path / "state" / "launchd"
    plists.mkdir(parents=True)
    disabled_plist = plists / f"{disabled.label}.plist"
    before = render_plist_bytes(disabled)
    disabled_plist.write_bytes(before)
    snapshot = disabled_plist.stat()
    runner = FakeHost(packages=["disabled-formula"])
    code, payload = _invoke(path, "plan", runner, "--allow-prune")
    assert code == 0
    assert [(a["id"], a["op"]) for plan in payload["plans"] for a in plan["actions"]] == [
        ("example.active", "add"), ("jq", "add"),
    ]
    assert [plan["pruned_skipped"] for plan in payload["plans"]] == [[disabled.label], ["disabled-formula"]]
    code, payload = _invoke(path, "apply", runner, "--allow-prune")
    assert code == 0 and payload["ok"]
    assert runner.packages == {"jq", "disabled-formula"}
    assert disabled_plist.read_bytes() == before
    assert (disabled_plist.stat().st_ino, disabled_plist.stat().st_mtime_ns) == (snapshot.st_ino, snapshot.st_mtime_ns)
    assert all(not str(argv[-1]).endswith((disabled.label, disabled_plist.name, "disabled-formula"))
               for argv in runner.calls)
    assert all(argv[1] not in {"bootout", "uninstall"} for argv in runner.calls)


@pytest.mark.parametrize("cloud", [
    "Documents", "DOCUMENTS", "Library/Mobile Documents/com~apple~CloudDocs",
    "Library/MOBILE DOCUMENTS", "Library/CloudStorage", "Library/CLOUDSTORAGE",
])
def test_doctor_flags_icloud_roots(tmp_path, monkeypatch, cloud):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = _profile(tmp_path, state_dir=f"~/{cloud}/state")
    runner = FakeHost()
    code, payload = _invoke(path, "doctor", runner)
    assert code == 1 and payload["ok"] is False
    findings = {finding["check"]: finding for finding in payload["findings"]}
    assert not findings["state_dir"]["ok"]
    assert findings["profile"]["ok"] and findings["cache_dir"]["ok"]
    assert runner.calls == []


def test_doctor_accepts_local_library_sibling(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cloud = tmp_path / "Library" / "CloudStorage"
    cloud.mkdir(parents=True)
    runner = FakeHost()
    path = _profile(tmp_path, state_dir="~/Library/Application Support/macos-platform",
                    cache_dir="~/Library/CloudStorage-local/cache")
    code, payload = _invoke(path, "doctor", runner)
    assert code == 0 and payload["ok"]
    assert runner.calls == []
    assert list(cloud.parent.iterdir()) == [cloud]


def test_doctor_follows_directory_aliases_without_writing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "Documents")
    path = _profile(tmp_path, cache_dir=str(alias / "cache"))
    assert _invoke(path, "doctor", FakeHost())[0] == 1
    assert not (tmp_path / "Documents").exists()


def test_doctor_matches_cloud_ancestor_by_device_and_inode(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cloud = tmp_path / "Documents"
    alias = tmp_path / "mount-alias"
    cloud.mkdir()
    alias.mkdir()
    stat = Path.stat

    def aliased_stat(self, *args, **kwargs):
        # Give the ancestor a second filesystem name without relying on APFS aliases.
        return stat(cloud if self == alias else self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", aliased_stat)
    path = _profile(tmp_path, state_dir=str(alias / "missing" / "state"))
    code, payload = _invoke(path, "doctor", FakeHost())
    assert code == 1
    assert "CloudStorage" in next(row["message"] for row in payload["findings"] if row["check"] == "state_dir")
    assert not (alias / "missing").exists()


def test_prune_requires_explicit_ownership_and_opt_in():
    runner = FakeHost(packages=["jq", "retired", "foreign"])
    adapter = PackageListAdapter("brew", runner=runner, managed_packages=["jq", "retired"])
    reconciler = Reconciler()
    desired = [ResourceItem(id="jq", desired_state="present")]
    assert not reconciler.plan(adapter, desired).has_changes
    assert [(action.op, action.id) for action in reconciler.plan(adapter, desired, allow_prune=True).actions] == [
        ("noop", "jq"), ("remove", "retired"),
    ]
    with pytest.raises(PermissionError):
        adapter.apply_action(PlanAction(op="remove", id="foreign", reason="unowned"))
    assert reconciler.apply(adapter, desired, allow_prune=True).verified
    assert runner.packages == {"jq", "foreign"}


@pytest.mark.parametrize("manager,name", [
    ("brew", "--force"), ("brew", "./formula.rb"), ("brew", "https://example.invalid/package"),
    ("brew", "pkg;touch sentinel"), ("brew", "pkg-1.0.arm64_sonoma.bottle.tar.gz"),
    ("brew", "foo.rb"), ("brew", "org/tap/FOO.RB"), ("brew", "foo.TGZ"), ("brew", "foo.tar.gz"),
    ("npm", "foo.tgz"), ("npm", "foo.tar.gz"), ("npm", "FOO.TAR"), ("npm", "@scope/foo.TGZ"),
    ("npm", "./foo"), ("npm", "../foo"), ("npm", "relative/foo"), ("npm", "file:foo"), ("npm", "@../foo"),
])
def test_package_rejects_flags_local_files_paths_urls_and_shell_syntax(tmp_path, manager, name):
    runner = FakeHost()
    code, payload = _invoke(_profile(tmp_path, packages={manager: [name]}), "apply", runner)
    assert code == 2 and "Profile schema validation failed" in payload["error"]
    with pytest.raises(ValueError, match="installed package name"):
        PackageListAdapter(manager, runner=runner, managed_packages=[name])
    with pytest.raises(ValueError, match="installed package name"):
        PackageListAdapter(manager, runner=runner).apply_action(PlanAction(op="add", id=name, reason="missing"))
    assert runner.calls == []


@pytest.mark.parametrize("manager,stdout,name", [
    ("uv", b"ruff v0.1.0\n- ruff\n", "ruff"),
    ("cargo", b"ripgrep v1.2.3:\n    rg\n", "ripgrep"),
])
def test_manager_list_formats(manager, stdout, name):
    adapter = PackageListAdapter(manager, runner=lambda argv: _result(argv, stdout=stdout), managed_packages=[name])
    assert adapter.inspect() == [ResourceItem(id=name, desired_state="present")]


@pytest.mark.parametrize("kwargs", [{"returncode": 1}, {"timed_out": True}, {"stdout": b"not a tool row"}])
def test_inventory_failure_is_not_empty_inventory(tmp_path, kwargs):
    path = _profile(tmp_path, packages={"uv": ["sample"]})
    result, payload = _invoke(path, "plan", lambda argv: _result(argv, **kwargs))
    assert result != 0 and payload["error"]


@pytest.mark.parametrize("explicit_root", [True, False])
def test_npm_inventory_does_not_create_cache_or_other_files(tmp_path, monkeypatch, explicit_root):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    prefix = tmp_path / "prefix"
    root = prefix / "lib" / "node_modules"
    cache = tmp_path / "cache"
    monkeypatch.setenv("npm_config_cache", str(cache))
    monkeypatch.setenv("npm_config_prefix", str(prefix))
    for location, name in [("@example/tool", "@example/tool"), ("local-alias", "upstream"), ("other", "other")]:
        package = root / location
        package.mkdir(parents=True)
        (package / "package.json").write_text(json.dumps({"name": name, "version": "1.2.3"}))
    (root / "incomplete").mkdir()
    (root / ".cache").mkdir()
    before = sorted(tmp_path.rglob("*"))
    adapter = PackageListAdapter("npm", npm_root=root if explicit_root else None,
                                 managed_packages=["@example/tool", "local-alias"])
    assert adapter.inspect() == [
        ResourceItem(id="@example/tool", desired_state="present"),
        ResourceItem(id="local-alias", desired_state="present"),
        ResourceItem(id="other", desired_state="present", managed=False),
    ]
    assert sorted(tmp_path.rglob("*")) == before and not cache.exists()


def test_npm_mutations_use_runner_and_verification_reads_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("npm_config_prefix", raising=False)
    monkeypatch.delenv("NPM_CONFIG_PREFIX", raising=False)
    prefix = tmp_path / ".local" / "share" / "node" / "npm-global"
    root = prefix / "lib" / "node_modules"
    npm = str(tmp_path / ".local" / "bin" / "npm")
    calls = []
    package = root / "tool"
    manifest = package / "package.json"

    def runner(argv):
        calls.append(tuple(argv))
        assert argv[:3] == [npm, "--prefix", str(prefix)] and argv[4:] == ["-g", "--", "tool"]
        if argv[3] == "install":
            package.mkdir(parents=True)
            manifest.write_text('{"name":"tool"}')
        else:
            assert argv[3] == "uninstall"
            manifest.unlink()
            package.rmdir()
        return _result(argv)

    # The default root is the managed user prefix, not Homebrew's lib/node_modules.
    adapter = PackageListAdapter("npm", runner=runner, managed_packages=["tool"])
    reconciler = Reconciler()
    assert reconciler.apply(adapter, [ResourceItem(id="tool", desired_state="present")]).verified
    assert reconciler.apply(adapter, [], allow_prune=True).verified
    assert calls == [(npm, "--prefix", str(prefix), "install", "-g", "--", "tool"),
                     (npm, "--prefix", str(prefix), "uninstall", "-g", "--", "tool")]


def test_npm_invalid_manifest_fails_observation(tmp_path):
    package = tmp_path / "node_modules" / "tool"
    package.mkdir(parents=True)
    (package / "package.json").write_text("invalid JSON")
    adapter = PackageListAdapter("npm", runner=FakeHost(), npm_root=package.parent)
    with pytest.raises(RuntimeError, match="invalid inventory"):
        adapter.inspect()


def test_example_profile_passes_doctor(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    example = Path(__file__).resolve().parents[3] / "examples" / "profile.yaml"
    runner = FakeHost()
    code, payload = _invoke(example, "doctor", runner)
    assert code == 0 and payload["ok"] is True
    assert runner.calls == []


def _service_profile(tmp_path, *, enabled, **service_fields):
    service = {"label": "org.example.svc", "program_arguments": ["/opt/tool"], **service_fields}
    return _profile(
        tmp_path,
        enabled_modules=enabled,
        services=[service],
        service_modules={"org.example.svc": "gateway"},
    )


@pytest.mark.parametrize("field,value", [("state_dir", "relative/state"), ("cache_dir", "Library/cache")])
def test_profile_rejects_relative_runtime_roots(tmp_path, monkeypatch, field, value):
    monkeypatch.setenv("HOME", str(tmp_path))
    runner = FakeHost()
    code, payload = _invoke(_profile(tmp_path, **{field: value}), "doctor", runner)
    assert code == 1 and payload["ok"] is False
    assert payload["findings"][0]["check"] == "profile" and not payload["findings"][0]["ok"]
    assert runner.calls == []


def test_profile_rejects_removed_claude_patches_field(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    code, payload = _invoke(_profile(tmp_path, claude_patches=[{"id": "unused"}]), "doctor", FakeHost())
    assert code == 1 and payload["ok"] is False
    assert payload["findings"][0]["check"] == "profile"


def test_doctor_flags_desktop_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    runner = FakeHost()
    code, payload = _invoke(_profile(tmp_path, state_dir="~/Desktop/state"), "doctor", runner)
    assert code == 1
    assert not next(row["ok"] for row in payload["findings"] if row["check"] == "state_dir")
    assert runner.calls == []


@pytest.mark.parametrize("field,value", [
    ("stdout_path", "~/Library/Logs/service.out.log"),
    ("stderr_path", "$HOME/Library/Logs/service.err.log"),
    ("working_directory", "$HOME/work"),
    ("plist_dir", "~/Documents/launchd"),
])
def test_doctor_rejects_enabled_service_paths_launchd_cannot_expand(tmp_path, monkeypatch, field, value):
    monkeypatch.setenv("HOME", str(tmp_path))
    code, payload = _invoke(_service_profile(tmp_path, enabled=["gateway"], **{field: value}), "doctor", FakeHost())
    assert code == 1 and payload["ok"] is False
    assert any(row["check"].endswith(f":{field}") and not row["ok"] for row in payload["findings"])


def test_doctor_rejects_unexpanded_home_in_enabled_service_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    runner = FakeHost()
    path = _service_profile(
        tmp_path, enabled=["gateway"],
        program_arguments=["/opt/tool", "-control-socket=~/Library/Application Support/macos-platform/x.sock"],
    )
    code, payload = _invoke(path, "doctor", runner)
    assert code == 1 and payload["ok"] is False
    assert any(row["check"] == "service:org.example.svc:program_arguments" and not row["ok"]
               for row in payload["findings"])
    assert runner.calls == []


def test_doctor_requires_absolute_executable_for_enabled_service(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    code, payload = _invoke(_service_profile(tmp_path, enabled=["gateway"], program_arguments=["tool"]),
                            "doctor", FakeHost())
    assert code == 1
    assert any(row["check"] == "service:org.example.svc:program" and not row["ok"] for row in payload["findings"])


def test_doctor_ignores_service_paths_of_disabled_modules(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = _service_profile(
        tmp_path, enabled=[],
        program_arguments=["/opt/tool", "-control-socket=$HOME/x.sock"],
        stdout_path="~/Library/Logs/service.out.log",
        watch_paths=["~/Documents/watched.yaml"],
    )
    code, payload = _invoke(path, "doctor", FakeHost())
    assert code == 0 and payload["ok"] is True


@pytest.mark.parametrize("watch_path", [
    "~/Library/Application Support/macos-platform/config.yaml",
    "$HOME/Library/Application Support/macos-platform/config.yaml",
    "relative/config.yaml",
    "Documents",
    "Library/CloudStorage/sync/config.yaml",
])
def test_doctor_rejects_invalid_watch_paths_on_enabled_service(tmp_path, monkeypatch, watch_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    # For cloud root cases without ~/$HOME, construct absolute path under fake HOME.
    candidate = str(tmp_path / watch_path) if watch_path in {"Documents", "Library/CloudStorage/sync/config.yaml"} else watch_path
    runner = FakeHost()
    path = _service_profile(tmp_path, enabled=["gateway"], watch_paths=[candidate])
    code, payload = _invoke(path, "doctor", runner)
    assert code == 1 and payload["ok"] is False
    assert any(row["check"] == "service:org.example.svc:watch_paths[0]" and not row["ok"] for row in payload["findings"])
    assert runner.calls == []


def test_doctor_accepts_valid_local_absolute_watch_paths_file_and_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    watch_dir = tmp_path / "local" / "cfg"
    watch_dir.mkdir(parents=True)
    watch_file = watch_dir / "config.yaml"
    watch_file.write_text("mode: ok\n", encoding="utf-8")
    missing_file = watch_dir / "future.yaml"
    runner = FakeHost()
    path = _service_profile(
        tmp_path,
        enabled=["gateway"],
        watch_paths=[str(watch_file), str(watch_dir), str(missing_file)],
        process_type="Background",
    )
    code, payload = _invoke(path, "doctor", runner)
    assert code == 0 and payload["ok"] is True
    assert runner.calls == []


def test_load_profile_exports_mactrl_dirs_and_injects_user_agent_env_not_system(tmp_path, monkeypatch):
    import os
    import plistlib

    for key in ("MACTRL_STATE_DIR", "MACTRL_CACHE_DIR", "MACTRL_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)

    state = tmp_path / "mactrl-state"
    cache = tmp_path / "mactrl-cache"
    cfg_dir = tmp_path / "user-config"
    cfg_dir.mkdir()
    profile_path = cfg_dir / "workstation.yaml"
    profile_path.write_text(
        f"state_dir: {state}\n"
        f"cache_dir: {cache}\n"
        "services:\n"
        "  - label: org.example.user-agent\n"
        "    program_arguments: [/usr/bin/true]\n"
        "    environment_variables:\n"
        "      CUSTOM_VAR: keep\n"
        "  - label: org.example.user-override\n"
        "    program_arguments: [/usr/bin/true]\n"
        "    environment_variables:\n"
        "      MACTRL_STATE_DIR: /explicit/override\n"
        "  - label: org.example.sys-daemon\n"
        "    domain: system\n"
        "    program_arguments: [/usr/bin/true]\n"
        "    environment_variables:\n"
        "      SYS_ONLY: '1'\n",
        encoding="utf-8",
    )

    loaded = load_profile(profile_path)
    assert os.environ["MACTRL_STATE_DIR"] == str(state)
    assert os.environ["MACTRL_CACHE_DIR"] == str(cache)
    assert os.environ["MACTRL_CONFIG_DIR"] == str(cfg_dir)

    pairs = build_adapters(loaded, runner=FakeHost())
    by_label = {item.id: item.desired_state for _, items in pairs for item in items}

    user_plist = plistlib.loads(render_plist_bytes(by_label["org.example.user-agent"]))
    assert user_plist["EnvironmentVariables"] == {
        "CUSTOM_VAR": "keep",
        "MACTRL_STATE_DIR": str(state),
        "MACTRL_CACHE_DIR": str(cache),
        "MACTRL_CONFIG_DIR": str(cfg_dir),
    }

    override_plist = plistlib.loads(render_plist_bytes(by_label["org.example.user-override"]))
    assert override_plist["EnvironmentVariables"]["MACTRL_STATE_DIR"] == "/explicit/override"
    assert override_plist["EnvironmentVariables"]["MACTRL_CACHE_DIR"] == str(cache)

    sys_plist = plistlib.loads(render_plist_bytes(by_label["org.example.sys-daemon"]))
    assert sys_plist["EnvironmentVariables"] == {"SYS_ONLY": "1"}

