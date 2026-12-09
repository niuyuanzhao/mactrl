"""Zsh startup files, rendered shell assets, completions, and plugin sync."""

from __future__ import annotations

from importlib import resources
import os
from pathlib import Path
import re
import shlex
import shutil
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import typer

from collections.abc import Mapping

from mpcore.fs import ensure_local, file_lock, write_file_locked
from mpcore.paths import CACHE_DIR_ENV, CONFIG_DIR_ENV, STATE_DIR_ENV, profile_env_vars
from mpcore.resource import ManifestError
from mpcli.cli_support import register_phase_command
from mpcli.machine import MachineConfigError, MachineContext, load_declaration, machine_context
from mpcli.phases import PhaseResult
from mpcli.runner import Runner, describe_failure, succeeded

DECLARATION_FILE = "shell.toml"
FUNCTIONS_FILE = "functions.zsh"
STATIC_ASSETS = ("env.zsh", "loader.zsh", "terminal-autoquit.zsh", "completions/_update", "completions/_mactrl")
GENERATED_COMPLETIONS = ("docker", "orb", "orbctl")
SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PLUGIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
ZSHRC_BEGIN, ZSHRC_END = "# >>> mactrl loader >>>", "# <<< mactrl loader <<<"
ZSHENV_BEGIN, ZSHENV_END = "# >>> mactrl env >>>", "# <<< mactrl env <<<"
_LEGACY_ZSHRC_FENCES = (
    ("# >>> macos-platform loader >>>", "# <<< macos-platform loader <<<"),
    ("# >>> MacOSConfigs Loader >>>", "# <<< MacOSConfigs Loader <<<"),
)
_LEGACY_ZSHENV_FENCES = (
    ("# >>> macos-platform env >>>", "# <<< macos-platform env <<<"),
    ("# >>> MacOSConfigs env >>>", "# <<< MacOSConfigs env <<<"),
)


class ZshPlugin(BaseModel):
    """A plugin cloned from `https://github.com/<repo>` into `<plugin dir>/<name>`."""

    model_config = ConfigDict(extra="forbid")

    repo: str
    name: str

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str) -> str:
        if not _REPO.fullmatch(value) or ".." in value:
            raise ValueError("repo must be '<owner>/<name>'.")
        return value

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _PLUGIN.fullmatch(value) or value in (".", ".."):
            raise ValueError("Plugin name must be a plain directory name.")
        return value


class ShellDeclaration(BaseModel):
    """`shell.toml`: plugins in load order, interactive aliases, and loader toggles."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    plugins: list[ZshPlugin] = Field(default_factory=list)
    aliases: dict[str, str] = Field(default_factory=dict)
    fastfetch: bool = True
    terminal_autoquit: bool = True

    @field_validator("aliases")
    @classmethod
    def _aliases(cls, value: dict[str, str]) -> dict[str, str]:
        for name, command in value.items():
            if not _ALIAS.fullmatch(name) or not command or "\0" in command or "\n" in command:
                raise ValueError(f"Invalid alias {name!r}.")
        return value

    @model_validator(mode="after")
    def _unique(self) -> ShellDeclaration:
        names = [plugin.name for plugin in self.plugins]
        if len(set(names)) != len(names):
            raise ValueError("Plugin names must be unique.")
        return self


def load_shell(ctx: MachineContext) -> ShellDeclaration:
    """Load and validate the shell declaration."""
    path = ctx.shell_file(DECLARATION_FILE)
    if not path.exists():
        raise MachineConfigError(f"Shell declaration is missing: {path}")
    return load_declaration(path, ShellDeclaration).value


def shell_root(ctx: MachineContext) -> Path:
    """Rendered loader, env, settings, aliases, and completions."""
    return ctx.state_dir / "shell"


def plugin_root(ctx: MachineContext) -> Path:
    """Cloned zsh plugins (outside any synced folder)."""
    return ctx.state_dir / "zsh-plugins"


def _q(value: str | Path) -> str:
    return shlex.quote(str(value))


def render_zshrc(root: Path) -> str:
    """The ~/.zshrc managed block: export the shell root and source the loader."""
    return "\n".join([
        ZSHRC_BEGIN,
        f"export MACTRL_SHELL={_q(root)}",
        'if [[ -f "$MACTRL_SHELL/loader.zsh" ]]; then',
        '    source "$MACTRL_SHELL/loader.zsh"',
        "fi",
        ZSHRC_END,
        "",
    ])


def render_zshenv(
    profile_path: Path,
    root: Path,
    brew_prefix: Path,
    *,
    env_vars: Mapping[str, str] | None = None,
) -> str:
    """The ~/.zshenv managed block, read by every zsh including non-interactive `zsh -c`."""
    # PATH is rebuilt, not prepended: inherited PATHs in nested shells can lack system
    # directories. ~/.local/bin comes first so `python3` resolves to the managed interpreter.
    directories = ['"$HOME/.local/bin"', _q(brew_prefix / "bin"), _q(brew_prefix / "sbin"), *SYSTEM_PATH, "$path"]
    lines = [
        ZSHENV_BEGIN,
        f"export MACTRL_PROFILE={_q(profile_path)}",
        f"export MACTRL_SHELL={_q(root)}",
        f"export MACTRL_BREW_PREFIX={_q(brew_prefix)}",
    ]
    if env_vars:
        for key in (STATE_DIR_ENV, CACHE_DIR_ENV, CONFIG_DIR_ENV):
            val = env_vars.get(key)
            if val:
                lines.append(f"export {key}={_q(val)}")
    lines.extend([
        "typeset -U path PATH",
        f"path=({' '.join(directories)})",
        'export LANG="${LANG:-en_US.UTF-8}"',
        '[[ -f "$MACTRL_SHELL/env.zsh" ]] && source "$MACTRL_SHELL/env.zsh"',
        ZSHENV_END,
        "",
    ])
    return "\n".join(lines)


def _fence_pattern(start_marker: str, end_marker: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?m)^{re.escape(start_marker)}\n.*?^{re.escape(end_marker)}[ \t]*\n?",
        re.DOTALL,
    )


def merge_fenced_block(
    existing: str,
    block: str,
    *,
    begin: str,
    end: str,
    legacy_fences: tuple[tuple[str, str], ...] = (),
) -> str:
    """Replace an existing managed block (or legacy fence) in place, preserving unrelated lines."""
    current_pattern = _fence_pattern(begin, end)
    legacy_patterns = [_fence_pattern(start_marker, end_marker) for start_marker, end_marker in legacy_fences]
    if current_pattern.search(existing):
        replaced = current_pattern.sub(lambda _: block, existing, count=1)
        for pattern in legacy_patterns:
            replaced = pattern.sub("", replaced)
        return replaced if replaced.endswith("\n") else replaced + "\n"
    for index, pattern in enumerate(legacy_patterns):
        if pattern.search(existing):
            replaced = pattern.sub(lambda _: block, existing, count=1)
            for other in legacy_patterns:
                replaced = other.sub("", replaced)
            return replaced if replaced.endswith("\n") else replaced + "\n"
    if not existing.strip():
        return block
    sep = "\n" if existing.endswith("\n") else "\n\n"
    return f"{existing}{sep}{block}"


def render_settings(declaration: ShellDeclaration, plugins_dir: Path) -> str:
    """Generated values the static loader reads."""
    names = " ".join(_q(plugin.name) for plugin in declaration.plugins)
    return "\n".join([
        "# Generated by mactrl; edit shell.toml instead.",
        f"mp_zsh_plugin_dir={_q(plugins_dir)}",
        f"mp_zsh_plugins=({names})",
        f"mp_fastfetch={int(declaration.fastfetch)}",
        f"mp_terminal_autoquit={int(declaration.terminal_autoquit)}",
        "",
    ])


def render_aliases(aliases: dict[str, str]) -> str:
    """Interactive-only aliases (aliases are not expanded in non-interactive shells)."""
    lines = ["# Generated by mactrl; edit shell.toml instead."]
    lines += [f"alias {name}={_q(command)}" for name, command in aliases.items()]
    return "\n".join(lines) + "\n"


def _asset(relative: str) -> bytes:
    return resources.files("mpcli").joinpath("assets", "zsh", *relative.split("/")).read_bytes()


def _which(name: str, brew_prefix: Path) -> str | None:
    search = os.pathsep.join([os.environ.get("PATH", ""), str(brew_prefix / "bin")])
    return shutil.which(name, path=search)


def _resolve_profile_path(profile_path: Path | None) -> Path:
    if profile_path is None:
        value = os.environ.get("MACTRL_PROFILE") or os.environ.get("MACCTL_PROFILE")
        if not value:
            raise MachineConfigError("Set MACTRL_PROFILE or pass --profile so ~/.zshenv can export it.")
        profile_path = Path(value)
    return profile_path.expanduser().absolute()


def _read_existing_text(path: Path) -> str:
    target = path.resolve() if path.is_symlink() else path
    if not target.is_file():
        return ""
    return target.read_text(encoding="utf-8", errors="replace")


def _planned_files(ctx: MachineContext, declaration: ShellDeclaration, profile_path: Path,
                   prefix: Path, warnings: list[str], *,
                   profile_vars: Mapping[str, str] | None = None) -> dict[Path, bytes]:
    root = shell_root(ctx)
    files = {root / relative: _asset(relative) for relative in STATIC_ASSETS}
    files[root / "settings.zsh"] = render_settings(declaration, plugin_root(ctx)).encode()
    files[root / "aliases.zsh"] = render_aliases(declaration.aliases).encode()
    functions = ctx.shell_file(FUNCTIONS_FILE)
    if functions.is_file():
        ensure_local(functions)
        files[root / FUNCTIONS_FILE] = functions.read_bytes()
    for tool in GENERATED_COMPLETIONS:
        binary = _which(tool, prefix)
        if binary is None:
            continue
        result = ctx.runner([binary, "completion", "zsh"], capture=True, timeout=60)
        target = root / "completions" / f"_{tool}"
        if succeeded(result) and result.stdout.strip():
            files[target] = result.stdout
        else:
            warnings.append(f"{tool} completion was not generated: {describe_failure(result)}")
            if target.is_file():
                files[target] = target.read_bytes()  # keep the last good completion
    zshrc = ctx.home / ".zshrc"
    zshenv = ctx.home / ".zshenv"
    env_vars = profile_vars if profile_vars is not None else profile_env_vars(
        state=ctx.state_dir.parent,
        cache=ctx.cache_dir.parent,
        profile_path=profile_path,
        home=ctx.home,
    )
    files[zshrc] = merge_fenced_block(
        _read_existing_text(zshrc),
        render_zshrc(root),
        begin=ZSHRC_BEGIN,
        end=ZSHRC_END,
        legacy_fences=_LEGACY_ZSHRC_FENCES,
    ).encode("utf-8")
    files[zshenv] = merge_fenced_block(
        _read_existing_text(zshenv),
        render_zshenv(profile_path, root, prefix, env_vars=env_vars),
        begin=ZSHENV_BEGIN,
        end=ZSHENV_END,
        legacy_fences=_LEGACY_ZSHENV_FENCES,
    ).encode("utf-8")
    return files


def run_zsh_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
                  profile_path: Path | None = None) -> PhaseResult:
    """Render the shell assets and update only the managed fenced blocks in ~/.zshrc and ~/.zshenv."""
    from mpcli.brew import brew_prefix

    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    try:
        declaration = load_shell(ctx)
        resolved = _resolve_profile_path(profile_path)
    except (MachineConfigError, ManifestError, ValueError) as exc:
        return PhaseResult(name="zsh", status="failed", message=str(exc), exit_code=1)
    warnings: list[str] = []
    profile_vars = profile_env_vars(
        state=getattr(profile, "state_dir", None),
        cache=getattr(profile, "cache_dir", None),
        profile_path=resolved,
        home=ctx.home,
    )
    files = _planned_files(
        ctx, declaration, resolved, brew_prefix(ctx.runner), warnings, profile_vars=profile_vars,
    )
    stubs = {ctx.home / ".zshrc", ctx.home / ".zshenv"}
    changed = [path for path, data in files.items()
               if not path.is_file() or (path.is_symlink() and path not in stubs) or path.read_bytes() != data]
    actions = [f"write {path}" for path in changed]
    stale = sorted(path for path in (shell_root(ctx) / "completions").glob("_*")
                   if path not in files) if (shell_root(ctx) / "completions").is_dir() else []
    actions += [f"remove stale completion {path}" for path in stale]
    if not dry_run and (changed or stale):
        lock = ctx.state_dir / ".shell.lock"
        with file_lock(lock):
            for path in changed:
                # One lock in the state dir guards all files, so no lock files land in $HOME. A
                # symlinked ~/.zshrc or ~/.zshenv is written through, as the legacy redirect did.
                target = path.resolve() if path in stubs and path.is_symlink() else path
                write_file_locked(target, files[path], file_mode=0o644, already_locked=True)
            for path in stale:
                path.unlink(missing_ok=True)
    return PhaseResult(name="zsh", status="changed" if actions else "ok", actions=tuple(actions),
                       warnings=tuple(warnings),
                       message="Restart the terminal or run 'source ~/.zshrc'." if changed and not dry_run else "")


def _installed_plugins(directory: Path) -> set[str]:
    if not directory.is_dir():
        return set()
    return {
        entry.name
        for entry in directory.iterdir()
        if not entry.is_symlink() and entry.is_dir() and not entry.name.startswith(".")
    }


def run_plugins_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None) -> PhaseResult:
    """Clone missing plugins, pull existing ones (declared order), and prune undeclared dirs."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    try:
        declaration = load_shell(ctx)
    except (MachineConfigError, ManifestError, ValueError) as exc:
        return PhaseResult(name="zsh-plugins", status="failed", message=str(exc), exit_code=1)
    base = plugin_root(ctx)
    actions: list[str] = []
    failures: list[str] = []
    if not dry_run:
        base.mkdir(parents=True, exist_ok=True)
    for plugin in declaration.plugins:
        target = base / plugin.name
        if not target.is_symlink() and target.is_dir():
            argv = ["git", "-C", str(target), "pull", "--quiet"]
            actions.append(f"update {plugin.name}")
        else:
            argv = ["git", "clone", "--depth", "1", f"https://github.com/{plugin.repo}", str(target), "--quiet"]
            actions.append(f"clone {plugin.repo}")
        if dry_run:
            continue
        result = ctx.runner(argv, capture=True, timeout=300)
        if not succeeded(result):
            failures.append(f"{plugin.name}: {describe_failure(result)}")
    declared = {plugin.name for plugin in declaration.plugins}
    for name in sorted(_installed_plugins(base) - declared):
        actions.append(f"remove undeclared plugin {name}")
        if not dry_run:
            target = base / name
            if target.is_symlink():
                target.unlink(missing_ok=True)
            else:
                shutil.rmtree(target)
    if failures:
        return PhaseResult(name="zsh-plugins", status="failed", message="; ".join(failures),
                           actions=tuple(actions), exit_code=1)
    return PhaseResult(name="zsh-plugins", status="changed" if actions else "ok", actions=tuple(actions))


def plugin_inventory(ctx: MachineContext) -> tuple[set[str], set[str]]:
    """Declared plugin names and installed plugin directory names (read-only)."""
    declaration = load_shell(ctx)
    return {plugin.name for plugin in declaration.plugins}, _installed_plugins(plugin_root(ctx))


def register_commands(app: typer.Typer) -> None:
    """Register the `shell` command group (`zsh`, `plugins`, `hammerspoon`) plus hidden legacy flat aliases."""
    from mpcli.installers.hammerspoon import run_hammerspoon_phase

    shell_app = typer.Typer(
        name="shell",
        no_args_is_help=True,
        help="Manage zsh assets, zsh plugins, and the Hammerspoon loader.",
    )
    register_phase_command(
        shell_app,
        "zsh",
        run_zsh_phase,
        help_text="Render shell assets and rewrite ~/.zshrc and ~/.zshenv.",
        pass_profile_path=True,
    )
    register_phase_command(
        shell_app,
        "plugins",
        run_plugins_phase,
        help_text="Clone, update, and prune zsh plugins.",
    )
    register_phase_command(
        shell_app,
        "hammerspoon",
        run_hammerspoon_phase,
        help_text="Install the Hammerspoon loader stub.",
    )
    app.add_typer(shell_app, name="shell")

    # Hidden legacy top-level aliases.
    register_phase_command(
        app,
        "zsh",
        run_zsh_phase,
        help_text="Render shell assets and rewrite ~/.zshrc and ~/.zshenv.",
        pass_profile_path=True,
        hidden=True,
    )
    register_phase_command(
        app,
        "zsh-plugins",
        run_plugins_phase,
        help_text="Clone, update, and prune zsh plugins.",
        hidden=True,
    )

