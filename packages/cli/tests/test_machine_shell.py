"""Zsh startup-file rendering and plugin sync tests against a temp HOME (real zsh, no network)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from machine_fakes import FakeRunner, make_profile, result
from mpcli import shell

SHELL_TOML = '''fastfetch = false
[[plugins]]
repo = "zsh-users/zsh-completions"
name = "zsh-completions"
[[plugins]]
repo = "zsh-users/zsh-syntax-highlighting"
name = "zsh-syntax-highlighting"
[aliases]
vi = "vim"
say = "echo 'it''s'"
'''


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    (shell_dir / "shell.toml").write_text(SHELL_TOML)
    (shell_dir / "functions.zsh").write_text("mp_personal() { echo personal; }\n")
    profile_file = tmp_path / "machine.yaml"
    profile_file.write_text("state_dir: x\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MACTRL_PROFILE", str(profile_file))
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    monkeypatch.setenv("MACTRL_BREW_PREFIX", "/opt/prefix")
    return {"home": home, "profile": make_profile(tmp_path, shell_dir=shell_dir), "profile_file": profile_file,
            "tmp": tmp_path}


def test_zsh_phase_writes_stubs_and_assets(env):
    outcome = shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner(strict=True))
    assert outcome.status == "changed"
    zshrc = (env["home"] / ".zshrc").read_text()
    zshenv = (env["home"] / ".zshenv").read_text()
    root = env["tmp"] / "state" / "machine" / "shell"
    assert f"export MACTRL_SHELL={root}" in zshrc and "loader.zsh" in zshrc
    assert f"export MACTRL_PROFILE={env['profile_file']}" in zshenv
    assert 'path=("$HOME/.local/bin" /opt/prefix/bin /opt/prefix/sbin' in zshenv
    assert 'export LANG="${LANG:-en_US.UTF-8}"' in zshenv
    for name in ("env.zsh", "loader.zsh", "terminal-autoquit.zsh", "settings.zsh", "aliases.zsh", "functions.zsh",
                 "completions/_mactrl", "completions/_update"):
        assert (root / name).is_file(), name
    assert "mp_zsh_plugins=(zsh-completions zsh-syntax-highlighting)" in (root / "settings.zsh").read_text()
    assert shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner(strict=True)).status == "ok"


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is required")
def test_non_interactive_zsh_gets_local_bin_first_and_the_update_function(env):
    shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner())
    root = env["tmp"] / "state" / "machine" / "shell"
    for name in ("env.zsh", "loader.zsh", "settings.zsh", "aliases.zsh",
                 "completions/_mactrl", "completions/_update"):
        assert subprocess.run(["zsh", "-n", str(root / name)]).returncode == 0
    script = 'print -r -- $path[1]; whence -w update brew mp_personal; print -r -- $MACTRL_PROFILE'
    probe = subprocess.run(["/bin/zsh", "-c", script], env={"HOME": str(env["home"]), "PATH": "/usr/bin:/bin"},
                           capture_output=True, text=True, timeout=30)
    lines = probe.stdout.splitlines()
    assert lines[0] == f"{env['home']}/.local/bin"
    assert lines[1:4] == ["update: function", "brew: function", "mp_personal: function"]
    assert lines[4] == str(env["profile_file"])


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is required")
def test_env_zsh_exports_managed_rust_and_shared_lean_when_present_and_respects_overrides(env):
    shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner())
    probe_cmd = (
        'print -r -- "RUSTUP=${RUSTUP_HOME:-}"; '
        'print -r -- "CARGO=${CARGO_HOME:-}"; '
        'print -r -- "LEAN_SB=${MACTRL_LEAN_SANDBOX:-}"; '
        'print -r -- "LEAN_PKGS=${MACTRL_LEAN_PACKAGES:-}"'
    )
    # Neither directory exists yet: nothing is exported.
    absent = subprocess.run(
        ["/bin/zsh", "-c", probe_cmd],
        env={"HOME": str(env["home"]), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.splitlines()
    assert absent == ["RUSTUP=", "CARGO=", "LEAN_SB=", "LEAN_PKGS="]

    # Create managed Rust and shared Lean sandbox dirs: env.zsh exposes both.
    rustup = env["home"] / ".local" / "share" / "rust" / "rustup"
    cargo = env["home"] / ".local" / "share" / "rust" / "cargo"
    lean_pkgs = env["tmp"] / "state" / "workspace" / "lean-sandbox" / ".lake" / "packages"
    for directory in (rustup, cargo, lean_pkgs):
        directory.mkdir(parents=True)
    present = subprocess.run(
        ["/bin/zsh", "-c", probe_cmd],
        env={"HOME": str(env["home"]), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.splitlines()
    assert present == [
        f"RUSTUP={rustup}",
        f"CARGO={cargo}",
        f"LEAN_SB={lean_pkgs.parents[1]}",
        f"LEAN_PKGS={lean_pkgs}",
    ]

    # Explicit user overrides are preserved.
    overridden = subprocess.run(
        ["/bin/zsh", "-c", probe_cmd],
        env={
            "HOME": str(env["home"]),
            "PATH": "/usr/bin:/bin",
            "RUSTUP_HOME": "/custom/rustup",
            "MACTRL_LEAN_SANDBOX": "/custom/lean",
        },
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.splitlines()
    assert overridden == [
        "RUSTUP=/custom/rustup",
        f"CARGO={cargo}",
        "LEAN_SB=/custom/lean",
        "LEAN_PKGS=",
    ]


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is required")
def test_env_zsh_exposes_shared_math_engines_directly_to_standard_commands(env, monkeypatch):
    brew = env["tmp"] / "brew"
    monkeypatch.setenv("MACTRL_BREW_PREFIX", str(brew))
    shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner())
    names = ("JULIAUP_DEPOT_PATH", "JULIA_DEPOT_PATH", "JULIA_LOAD_PATH", "LEAN_PATH",
             "MACTRL_JULIA_SANDBOX", "MACTRL_JULIA_DEPOT", "MACTRL_JULIA_BIN",
             "MACTRL_FRICAS_BIN", "MACTRL_OCTAVE_BIN", "MACTRL_MINIZINC_BIN")

    def exported(**extra: str) -> dict[str, str]:
        output = subprocess.run(
            ["/bin/zsh", "-c", "env"], capture_output=True, text=True, timeout=30, check=True,
            env={"HOME": str(env["home"]), "PATH": "/usr/bin:/bin", **extra}).stdout
        found = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        assert "JULIA_PROJECT" not in found
        assert not [name for name in found if name.startswith("_mactrl")]
        return {name: found[name] for name in names if name in found}

    assert exported() == {}
    root = env["tmp"] / "state" / "compute" / "julia"
    for directory in (root / "juliaup", root / "depot", root / "envs" / "a"):
        directory.mkdir(parents=True)
    (root / "current").symlink_to(root / "envs" / "a")
    lean_lib = env["tmp"] / "state" / "workspace" / "lean-sandbox" / ".lake" / "packages" / "mathlib" / ".lake" / "build" / "lib" / "lean"
    lean_lib.mkdir(parents=True)
    for binary in (root / "current-bin", brew / "bin" / "fricas", brew / "bin" / "octave-cli", brew / "bin" / "minizinc"):
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("")
        binary.chmod(0o755)
    assert exported() == {
        "JULIAUP_DEPOT_PATH": str(root),
        "JULIA_DEPOT_PATH": f"{env['home']}/.julia:{root / 'depot'}:",
        "JULIA_LOAD_PATH": f"@:@v#.#: {root / 'current'}:@stdlib".replace(" ", ""),
        "LEAN_PATH": str(lean_lib),
        "MACTRL_JULIA_SANDBOX": str(root / "current"),
        "MACTRL_JULIA_DEPOT": str(root / "depot"),
        "MACTRL_JULIA_BIN": str(root / "current-bin"),
        "MACTRL_FRICAS_BIN": str(brew / "bin" / "fricas"),
        "MACTRL_OCTAVE_BIN": str(brew / "bin" / "octave-cli"),
        "MACTRL_MINIZINC_BIN": str(brew / "bin" / "minizinc"),
    }
    own = exported(
        JULIAUP_DEPOT_PATH="/own/juliaup",
        JULIA_DEPOT_PATH="/own/depot:",
        JULIA_LOAD_PATH="@:@stdlib",
        LEAN_PATH="/own/lean",
        MACTRL_OCTAVE_BIN="/own/octave",
    )
    assert own["JULIAUP_DEPOT_PATH"] == "/own/juliaup"
    assert own["JULIA_DEPOT_PATH"] == "/own/depot:"
    assert own["JULIA_LOAD_PATH"] == "@:@stdlib"
    assert own["LEAN_PATH"] == "/own/lean"
    assert own["MACTRL_OCTAVE_BIN"] == "/own/octave"
    if Path("/Library/TeX/texbin").is_dir():
        non_login_path = subprocess.run(
            ["/bin/zsh", "-c", "printf '%s' \"$PATH\""], capture_output=True, text=True, timeout=30, check=True,
            env={"HOME": str(env["home"]), "PATH": "/usr/bin:/bin"},
        ).stdout.split(":")
        assert non_login_path.count("/Library/TeX/texbin") == 1


def test_aliases_are_quoted_for_zsh(env):
    rendered = shell.render_aliases({"vi": "vim", "say": "echo 'x'"})
    assert "alias vi=vim" in rendered and "alias say='echo '\"'\"'x'\"'\"''" in rendered


def test_zsh_phase_requires_a_profile_path(env, monkeypatch):
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    outcome = shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner(strict=True))
    assert outcome.status == "failed" and not (env["home"] / ".zshenv").exists()


def test_dry_run_writes_nothing(env):
    outcome = shell.run_zsh_phase(env["profile"], dry_run=True, runner=FakeRunner(strict=True))
    assert outcome.status == "changed" and not (env["home"] / ".zshrc").exists()


def test_tool_completions_are_generated_and_stale_ones_removed(env, monkeypatch):
    bin_dir = env["tmp"] / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("#!/bin/sh\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    fake = FakeRunner(strict=True).on(str(docker), "completion", "zsh", reply="#compdef docker\n_docker() {}\n")
    shell.run_zsh_phase(env["profile"], dry_run=False, runner=fake)
    completions = env["tmp"] / "state" / "machine" / "shell" / "completions"
    assert (completions / "_docker").read_text().startswith("#compdef docker")
    docker.unlink()
    outcome = shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner(strict=True))
    assert not (completions / "_docker").exists() and any("stale" in action for action in outcome.actions)


def test_plugins_clone_pull_and_prune_only_undeclared_dirs(env):
    base = env["tmp"] / "state" / "machine" / "zsh-plugins"
    (base / "zsh-completions").mkdir(parents=True)
    (base / "retired").mkdir()
    (base / ".cache").mkdir()
    fake = FakeRunner().on("git")
    outcome = shell.run_plugins_phase(env["profile"], dry_run=False, runner=fake)
    assert fake.argvs() == [
        ["git", "-C", str(base / "zsh-completions"), "pull", "--quiet"],
        ["git", "clone", "--depth", "1", "https://github.com/zsh-users/zsh-syntax-highlighting",
         str(base / "zsh-syntax-highlighting"), "--quiet"],
    ]
    assert not (base / "retired").exists() and (base / ".cache").exists() and (base / "zsh-completions").exists()
    assert outcome.status == "changed"
    assert shell.plugin_inventory(shell.machine_context(env["profile"])) == (
        {"zsh-completions", "zsh-syntax-highlighting"}, {"zsh-completions"})


def test_plugin_failures_are_reported(env):
    fake = FakeRunner().on("git", reply=result([], returncode=128, stderr="fatal: network"))
    outcome = shell.run_plugins_phase(env["profile"], dry_run=False, runner=fake)
    assert outcome.status == "failed" and "network" in outcome.message


def test_invalid_plugin_declarations_are_rejected(env):
    (env["tmp"] / "shell" / "shell.toml").write_text('[[plugins]]\nrepo = "../evil"\nname = "x"\n')
    outcome = shell.run_plugins_phase(env["profile"], dry_run=False, runner=FakeRunner(strict=True))
    assert outcome.status == "failed"


def test_zshenv_exports_profile_dir_vars_and_calls_ensure_local_on_functions(env, monkeypatch):
    """S-44 & S-59: render_zshenv exports MACTRL_{STATE,CACHE,CONFIG}_DIR and hydrates functions.zsh."""
    monkeypatch.delenv("MACTRL_CONFIG_DIR", raising=False)
    monkeypatch.delenv("MACTRL_STATE_DIR", raising=False)
    monkeypatch.delenv("MACTRL_CACHE_DIR", raising=False)
    hydrated: list[Path] = []
    monkeypatch.setattr(shell, "ensure_local", lambda path: hydrated.append(Path(path)) or False)
    outcome = shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner(strict=True))
    assert outcome.status == "changed"
    assert env["tmp"] / "shell" / "functions.zsh" in hydrated
    zshenv = (env["home"] / ".zshenv").read_text()
    assert f"export MACTRL_STATE_DIR={env['tmp'] / 'state'}" in zshenv
    assert f"export MACTRL_CACHE_DIR={env['tmp'] / 'cache'}" in zshenv
    assert f"export MACTRL_CONFIG_DIR={env['profile_file'].parent}" in zshenv


def test_python_module_entrypoint_uses_mactrl_prog_name_and_zsh_completion() -> None:
    import sys

    src_roots = [
        str(Path(__file__).resolve().parents[1] / "src"),
        str(Path(__file__).resolve().parents[2] / "core" / "src"),
        str(Path(__file__).resolve().parents[2] / "host" / "src"),
    ]
    base_env = {**os.environ, "PYTHONPATH": os.pathsep.join(src_roots)}
    help_run = subprocess.run(
        [sys.executable, "-m", "mpcli", "--help"],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert help_run.returncode == 0, help_run.stderr
    assert "Usage: mactrl" in help_run.stdout
    assert "Usage: python -m mpcli" not in help_run.stdout
    # Top-level help keeps `update` and clean domain groups (`brew`, `plugin`, `shell`, `host`)
    # without legacy migration commands or flat internal cleanup steps.
    for visible in ("update", "sync", "brew", "plugin", "shell", "host"):
        assert visible in help_run.stdout
    for hidden_or_removed in ("migrate-legacy-state", "unquarantine", "prune-cask-installers", "brew-prune-leaves"):
        assert hidden_or_removed not in help_run.stdout

    comp_top = subprocess.run(
        [sys.executable, "-m", "mpcli"],
        env={
            **base_env,
            "_TYPER_COMPLETE_ARGS": "mactrl up",
            "_MACTRL_COMPLETE": "complete_zsh",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert comp_top.returncode == 0, comp_top.stderr
    assert comp_top.stdout.startswith("_arguments ")
    assert "update" in comp_top.stdout
    assert "Usage:" not in comp_top.stdout

    comp_brew = subprocess.run(
        [sys.executable, "-m", "mpcli"],
        env={
            **base_env,
            "_TYPER_COMPLETE_ARGS": "mactrl brew pr",
            "_MACTRL_COMPLETE": "complete_zsh",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert comp_brew.returncode == 0, comp_brew.stderr
    assert comp_brew.stdout.startswith("_arguments ")
    assert "prune-leaves" in comp_brew.stdout
    assert "Usage:" not in comp_brew.stdout


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is required")
def test_mactrl_completion_guards_eval_against_non_completion_output(tmp_path: Path) -> None:
    comp_file = Path(__file__).resolve().parents[1] / "src" / "mpcli" / "assets" / "zsh" / "completions" / "_mactrl"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_mactrl = fake_bin / "mactrl"
    fake_mactrl.write_text("#!/bin/sh\necho 'Usage: broken else brew.'\n")
    fake_mactrl.chmod(0o755)
    probe = subprocess.run(
        [
            "/bin/zsh",
            "-c",
            f'path=({fake_bin} /usr/bin /bin); words=(mactrl brew-pr); CURRENT=2; '
            f'_arguments() {{ print -r -- "BAD:$*"; }}; source "{comp_file}"',
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stderr == ""
    assert probe.stdout == ""


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is required")
def test_env_zsh_strips_ucp_egress_proxy_for_bash_children_and_keeps_user_proxy(env):
    shell.run_zsh_phase(env["profile"], dry_run=False, runner=FakeRunner())
    script = (
        'for v in HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy '
        'NO_PROXY no_proxy NODE_EXTRA_CA_CERTS MACTRL_UCP_EGRESS_PROXY; do '
        'print -r -- "$v=${(P)v:-<unset>}"; done'
    )
    proxy = "http://127.0.0.1:9223"
    # 1. All managed UCP proxy values are stripped in non-interactive zsh children.
    probe = subprocess.run(
        ["/bin/zsh", "-c", script],
        env={
            "HOME": str(env["home"]),
            "PATH": "/usr/bin:/bin",
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "ALL_PROXY": proxy,
            "http_proxy": proxy,
            "https_proxy": proxy,
            "all_proxy": proxy,
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "no_proxy": "127.0.0.1,localhost,::1",
            "NODE_EXTRA_CA_CERTS": "/tmp/mactrl/frontdoor-ca/ca.pem",
            "MACTRL_UCP_EGRESS_PROXY": proxy,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    observed = dict(line.split("=", 1) for line in probe.stdout.splitlines())
    assert all(val == "<unset>" for val in observed.values()), observed

    # 2. User-configured proxy, custom NO_PROXY, and custom CA stay intact even with sentinel.
    probe2 = subprocess.run(
        ["/bin/zsh", "-c", script],
        env={
            "HOME": str(env["home"]),
            "PATH": "/usr/bin:/bin",
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "NO_PROXY": "corp.local,127.0.0.1",
            "NODE_EXTRA_CA_CERTS": "/etc/ssl/corp.pem",
            "MACTRL_UCP_EGRESS_PROXY": proxy,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert probe2.returncode == 0, probe2.stderr
    observed2 = dict(line.split("=", 1) for line in probe2.stdout.splitlines())
    assert observed2["HTTP_PROXY"] == "<unset>"
    assert observed2["MACTRL_UCP_EGRESS_PROXY"] == "<unset>"
    assert observed2["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert observed2["NO_PROXY"] == "corp.local,127.0.0.1"
    assert observed2["NODE_EXTRA_CA_CERTS"] == "/etc/ssl/corp.pem"
