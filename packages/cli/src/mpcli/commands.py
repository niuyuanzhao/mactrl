"""macctl machine commands: sync, the `update` dispatcher, leaf-only Homebrew, and plugins."""

from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
from typing import Annotated, Any

import typer

from mpcore.fs import file_lock, write_file_locked
from mpcore.paths import default_cache_dir_str, default_state_dir_str
from mpcore.resource import ManifestError
from mpcli import brew
from mpcli.cli_support import (
    ConfigDirOption,
    DryRunFlag,
    JsonFlag,
    OptionalProfilePath,
    PASSTHROUGH,
    echo_result,
    fail,
    load_or_exit,
    resolve_profile_arg,
    resolve_profile_from_config_dir,
    runner_from,
)
from mpcli.legacy import LEGACY_COMMANDS, LEGACY_NAMES, LegacyCommand
from mpcli.machine import MachineConfigError, update_lock_path
from mpcli.manifest import PlatformProfile, load_profile
from mpcli.phases import PHASES, PhaseSpec, TargetUnavailable, resolve_target, run_phase_spec, run_sync
from mpcli.plugins import (
    ExternalPhaseSpec,
    add_plugin_to_profile,
    discover_manifest,
    expand_argv,
    expand_env,
    is_binary_installed,
    merge_phase_order,
    plan_phase_order,
    remove_plugin_from_profile,
    resolve_profile_plugins,
    run_external_command,
    run_fetch_plugins_phase,
    run_plugin_uninstall,
    set_plugin_enabled_in_profile,
)
from mpcli.runner import succeeded, system_runner

_Names = Annotated[list[str], typer.Option(help="Phase name; repeat for several.")]
_OptionalProfile = OptionalProfilePath


def _try_load_profile(profile_path: Path | None = None, config_dir: Path | None = None) -> PlatformProfile | None:
    target = profile_path
    if target is None and config_dir is not None:
        target = resolve_profile_from_config_dir(config_dir)
        if target is None:
            return None
    if target is None:
        value = os.environ.get("MACTRL_PROFILE") or os.environ.get("MACCTL_PROFILE")
        if value:
            target = Path(value)
        else:
            cfg = (os.environ.get("MACTRL_CONFIG_DIR") or "").strip()
            if cfg:
                target = resolve_profile_from_config_dir(cfg)
    if target is None:
        return None
    try:
        return load_profile(target)
    except (ManifestError, OSError, ValueError):
        return None


def sync_command(ctx: typer.Context, profile: Path, *, dry_run: bool = False, only: list[str] | None = None,
                 skip: list[str] | None = None, keep_going: bool = False, offline: bool = False,
                 json_output: bool = False) -> None:
    """Run the full ordered sync and exit with the summary's code."""
    loaded = load_or_exit(profile, json_output=json_output)
    # Phases that render the shell environment export the profile path for the duration of the run.
    resolved_str = str(profile.expanduser().absolute())
    prev_mactrl = os.environ.get("MACTRL_PROFILE")
    prev_macctl = os.environ.get("MACCTL_PROFILE")
    prev_offline = os.environ.get("MACTRL_OFFLINE")
    os.environ["MACTRL_PROFILE"] = resolved_str
    os.environ["MACCTL_PROFILE"] = resolved_str
    if offline:
        os.environ["MACTRL_OFFLINE"] = "1"
    try:
        # Mutating runs hold the update lock so agents stand back.
        with nullcontext() if dry_run else file_lock(update_lock_path(loaded)):
            report = run_sync(loaded, dry_run=dry_run, runner=runner_from(ctx), only=only or (), skip=skip or (),
                              keep_going=keep_going, reporter=(lambda line: None) if json_output else typer.echo)
    except ValueError as exc:
        fail(str(exc), json_output=json_output)
    finally:
        if prev_mactrl is None:
            os.environ.pop("MACTRL_PROFILE", None)
        else:
            os.environ["MACTRL_PROFILE"] = prev_mactrl
        if prev_macctl is None:
            os.environ.pop("MACCTL_PROFILE", None)
        else:
            os.environ["MACCTL_PROFILE"] = prev_macctl
        if offline:
            if prev_offline is None:
                os.environ.pop("MACTRL_OFFLINE", None)
            else:
                os.environ["MACTRL_OFFLINE"] = prev_offline
    if json_output:
        typer.echo(json.dumps(report.as_dict()))
    elif report.exit_code == 0:
        typer.echo("Machine sync complete." if not dry_run else "Dry run complete.")
    raise typer.Exit(report.exit_code)


def _all_names(app: typer.Typer) -> list[str]:
    names = [info.name for info in app.registered_commands if info.name]
    names.extend(info.name for info in app.registered_groups if info.name)
    return sorted(set(names))


def _forward(app: typer.Typer, ctx: typer.Context, argv: list[str]) -> int:
    try:
        app(args=argv, prog_name="mactrl", obj=ctx.find_root().obj)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    return 0


def _brew_passthrough(ctx: typer.Context, argv: list[str]) -> int:
    profile = _try_load_profile()
    try:
        return brew.passthrough(argv, runner=runner_from(ctx), profile=profile)
    except brew.BrewError as exc:
        fail(str(exc), code=1)


def completion_names(kind: str, *, profile: PlatformProfile | None = None, runner: Any = None) -> list[str]:
    """Completion candidates: built-in + loaded plugin/profile commands (plus `<cmd>` and `<cmd>:<subcmd>`)."""
    loaded = profile if profile is not None else _try_load_profile()
    ext_commands = resolve_profile_plugins(loaded).commands if loaded is not None else {}
    if kind == "legacy-names":
        return sorted(LEGACY_NAMES | set(ext_commands))
    cmd_name, sep, sub_name = kind.partition(":")
    if cmd_name not in ext_commands or loaded is None:
        return []
    spec = ext_commands[cmd_name]
    raw_argv = spec.subcommand_completion_argv.get(sub_name) if sep else spec.completion_argv
    if not raw_argv:
        return []
    plugin_dirs = resolve_profile_plugins(loaded).plugin_dirs
    extra_vars = {f"plugin_dir:{pname}": pdir for pname, pdir in plugin_dirs.items()}
    if sep:
        extra_vars["subcommand"] = sub_name
    argv = expand_argv(raw_argv, loaded, extra_vars=extra_vars)
    if not is_binary_installed(spec.when_installed or argv[0]):
        return []
    env = expand_env(spec.env, loaded, extra_vars=extra_vars, plugin_dirs=plugin_dirs)
    run = system_runner if runner is None else runner
    try:
        proc = run(argv, env=env, capture=True, timeout=15.0)
    except OSError:
        return []
    if not succeeded(proc):
        return []
    return [line.strip() for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]


def _builtin_target_callback(spec: LegacyCommand):
    def callback(
        ctx: typer.Context,
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
    ) -> None:
        target = resolve_profile_arg(profile, config_dir)
        loaded = load_or_exit(target)
        try:
            function = resolve_target(spec.target or "")
        except TargetUnavailable as exc:
            fail(f"{spec.name}: {exc}", code=3)
        code = function(loaded, spec.name, list(ctx.args))
        raise typer.Exit(code if isinstance(code, int) else 0)
    callback.__doc__ = f"Forward to the module that implements `{spec.name}` ({spec.target})."
    return callback


def _phase_availability(spec: PhaseSpec | ExternalPhaseSpec, profile: PlatformProfile | None) -> tuple[str, str]:
    if isinstance(spec, PhaseSpec):
        try:
            resolve_target(spec.target)
            return "installed", spec.target
        except TargetUnavailable:
            return "not installed", spec.target
        except ImportError as exc:
            return f"broken ({exc})", spec.target
    argv = expand_argv(spec.argv, profile) if profile is not None else list(spec.argv)
    probe = spec.when_installed or argv[0]
    available = "installed" if is_binary_installed(probe) else "not installed"
    return available, " ".join(argv)


class _BrewGroup(typer.core.TyperGroup):
    """Homebrew group: leaf-mutating subcommands plus transparent passthrough for all other brew verbs."""

    def resolve_command(self, ctx: Any, args: list[str]) -> tuple[str | None, Any, list[str]]:
        cmd_name = args[0] if args else None
        if cmd_name is not None and cmd_name in self.commands:
            return super().resolve_command(ctx, args)
        if cmd_name is not None and cmd_name not in ("--help", "-h"):
            return "_passthrough", self.commands["_passthrough"], args
        return super().resolve_command(ctx, args)


def _format_brew_item_with_owners(name: str, required_by: dict[str, list[str]]) -> str:
    owners = required_by.get(name) or []
    return f"{name} (required by {', '.join(owners)})" if owners else name


def _run_prune_leaves_cli(
    ctx: typer.Context,
    *,
    profile: Path | None,
    config_dir: Path | None,
    apply_changes: bool,
    strict_leaves: bool,
    drop_plugin_duplicates: bool,
    json_output: bool,
) -> None:
    target = resolve_profile_arg(profile, config_dir, json_output=json_output)
    loaded = load_or_exit(target, json_output=json_output)
    try:
        report = brew.audit_leaf_declaration(
            loaded,
            apply=apply_changes,
            drop_plugin_duplicates=drop_plugin_duplicates,
            strict_leaves=strict_leaves,
            runner=runner_from(ctx),
        )
    except (brew.BrewError, ManifestError, MachineConfigError, ValueError) as exc:
        fail(str(exc), json_output=json_output, code=1)
    if json_output:
        typer.echo(json.dumps(report))
        return
    required_by: dict[str, list[str]] = report.get("required_by") or {}
    typer.echo(
        f"Homebrew leaves audit ({report['declaration']}): "
        f"{report['before_formulae']} -> {report['after_formulae']} formulae "
        f"({len(report['transitive_formulae'])} transitive)."
    )
    if report["transitive_formulae"]:
        typer.echo(
            "  transitive formulae: "
            + ", ".join(_format_brew_item_with_owners(n, required_by) for n in report["transitive_formulae"])
        )
    covered = report.get("covered_by_dependents") or []
    if covered:
        note = "pruned via --strict-leaves" if strict_leaves else "kept, installed on request; pass --strict-leaves to prune"
        typer.echo(
            f"  requested formulae covered by dependents ({note}): "
            + ", ".join(_format_brew_item_with_owners(n, required_by) for n in covered)
        )
    dups = report["duplicated_by_plugins"]
    for label in ("taps", "formulae", "casks"):
        if dups[label]:
            typer.echo(f"  overlapping active plugins ({label}): " + ", ".join(dups[label]))
    if report["applied"]:
        typer.echo("Applied pruned leaf declaration.")
    elif report["changed"]:
        typer.echo("Dry run only; pass --apply to write homebrew.toml.")


def _register_brew(app: typer.Typer) -> None:
    brew_app = typer.Typer(
        name="brew",
        cls=_BrewGroup,
        no_args_is_help=True,
        context_settings={**PASSTHROUGH, "allow_interspersed_args": False},
        help="Manage Homebrew leaf declarations (install/uninstall/tap/untap/prune-leaves/sync-vscode); other verbs pass through.",
    )

    def _make_leaf_mutator(action: str):
        def callback(
            ctx: typer.Context,
            profile: OptionalProfilePath = None,
            config_dir: ConfigDirOption = None,
        ) -> None:
            target = resolve_profile_arg(profile, config_dir)
            loaded = load_or_exit(target)
            typer.echo(f"brew {action} {' '.join(ctx.args)}".rstrip())
            try:
                code = brew.register(loaded, action, list(ctx.args), runner=runner_from(ctx))
            except (brew.BrewError, ManifestError, MachineConfigError) as exc:
                fail(str(exc), code=1)
            if code == 0:
                typer.echo("Done and updated leaf entries in the Homebrew declaration.")
            raise typer.Exit(code)
        callback.__doc__ = f"Run `brew {action}` and update explicit leaf entries in homebrew.toml."
        return callback

    for action in ("install", "uninstall", "tap", "untap"):
        brew_app.command(action, context_settings=PASSTHROUGH)(_make_leaf_mutator(action))
        # Hidden top-level compatibility alias for `update <action>` and legacy scripts.
        app.command(action, context_settings=PASSTHROUGH, hidden=True)(_make_leaf_mutator(action))

    def _make_prune_leaves():
        def callback(
            ctx: typer.Context,
            profile: OptionalProfilePath = None,
            config_dir: ConfigDirOption = None,
            apply_changes: Annotated[bool, typer.Option("--apply", help="Rewrite homebrew.toml after pruning.")] = False,
            strict_leaves: Annotated[
                bool,
                typer.Option(
                    "--strict-leaves",
                    help="Also prune explicitly requested formulae that are currently depended on by another installed package.",
                ),
            ] = False,
            drop_plugin_duplicates: Annotated[
                bool,
                typer.Option("--drop-plugin-duplicates", help="Also drop items already provided by active plugins."),
            ] = False,
            json_output: JsonFlag = False,
        ) -> None:
            """Audit (or with --apply, prune) transitive formulae from homebrew.toml."""
            _run_prune_leaves_cli(
                ctx,
                profile=profile,
                config_dir=config_dir,
                apply_changes=apply_changes,
                strict_leaves=strict_leaves,
                drop_plugin_duplicates=drop_plugin_duplicates,
                json_output=json_output,
            )
        return callback

    brew_app.command("prune-leaves")(_make_prune_leaves())
    app.command("brew-prune-leaves", hidden=True)(_make_prune_leaves())

    def _make_sync_vscode():
        def callback(
            ctx: typer.Context,
            profile: OptionalProfilePath = None,
            config_dir: ConfigDirOption = None,
        ) -> None:
            """Record installed VS Code extensions into homebrew.toml."""
            target = resolve_profile_arg(profile, config_dir)
            loaded = load_or_exit(target)
            try:
                count = brew.sync_vscode(loaded, runner=runner_from(ctx))
            except (brew.BrewError, ManifestError, MachineConfigError) as exc:
                fail(str(exc), code=1)
            typer.echo(f"VS Code extensions recorded: {count}.")
        return callback

    brew_app.command("sync-vscode")(_make_sync_vscode())
    app.command("sync-vscode", hidden=True)(_make_sync_vscode())

    @brew_app.command("_passthrough", hidden=True, context_settings={**PASSTHROUGH, "help_option_names": []})
    def _brew_passthrough_cmd(ctx: typer.Context) -> None:
        """Pass any non-mutating brew subcommand straight through to Homebrew."""
        raise typer.Exit(_brew_passthrough(ctx, list(ctx.args)))

    app.add_typer(brew_app, name="brew")

    # Internal cleanup phases remain callable via `update <name>` or `mactrl sync --only <name>`, hidden from top-level help.
    for name in ("unquarantine", "prune-cask-installers", "prune-stale-dbus-agent"):
        def make_cleanup(name: str):
            def callback(
                ctx: typer.Context,
                profile: OptionalProfilePath = None,
                config_dir: ConfigDirOption = None,
                dry_run: DryRunFlag = False,
                json_output: JsonFlag = False,
            ) -> None:
                target = resolve_profile_arg(profile, config_dir, json_output=json_output)
                loaded = load_or_exit(target, json_output=json_output)
                spec = next(spec for spec in PHASES if spec.name == name)
                echo_result(run_phase_spec(spec, loaded, dry_run=dry_run, runner=runner_from(ctx)),
                            json_output=json_output, dry_run=dry_run)
            callback.__doc__ = next(spec.title for spec in PHASES if spec.name == name) + " (always exits 0)."
            return callback
        app.command(name, hidden=True)(make_cleanup(name))


def _register_plugin_group(app: typer.Typer) -> None:
    plugin_app = typer.Typer(name="plugin", no_args_is_help=True, help="Manage and inspect external tool plugins.")

    @plugin_app.command("discover")
    def _discover(
        ctx: typer.Context,
        executable: Annotated[str, typer.Argument(help="Executable supporting `--wrapper-manifest`.")],
        json_output: JsonFlag = False,
    ) -> None:
        """Query `<bin> --wrapper-manifest` and validate its schema_version=1 manifest."""
        try:
            manifest = discover_manifest(executable, runner=runner_from(ctx))
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            fail(str(exc), json_output=json_output, code=1)
        if json_output:
            typer.echo(json.dumps(manifest))
            return
        typer.echo(json.dumps(manifest, indent=2))

    @plugin_app.command("list")
    def _list_plugins(
        profile: _OptionalProfile = None,
        config_dir: ConfigDirOption = None,
        json_output: JsonFlag = False,
    ) -> None:
        """List profile plugins, active/uncached status, deduplicated multi-manager requires, and hooks."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        loaded = load_or_exit(target, json_output=json_output)
        try:
            resolved = resolve_profile_plugins(loaded)
        except (OSError, ValueError) as exc:
            fail(str(exc), json_output=json_output, code=1)
        payload = {
            "plugins": [
                {
                    "name": item.name,
                    "slug": item.slug or item.name,
                    "active": item.active,
                    "status": item.status,
                    "module": item.module,
                    "source": item.source,
                    "plugin_dir": item.plugin_dir,
                    "requires": item.requires.model_dump(mode="json"),
                    "phases": [phase.name for phase in item.phases],
                    "commands": sorted(item.commands),
                    "inventory": [inv.name for inv in item.inventory],
                    "services": [svc.spec.label for svc in item.services],
                    "mcp_servers": sorted(item.mcp_servers),
                }
                for item in resolved.plugins
            ],
            "merged_requires": resolved.requires.model_dump(mode="json"),
            "missing_plugin_deps": {k: list(v) for k, v in sorted(resolved.missing_plugin_deps.items())},
            "sources_by_item": {
                group: {name: list(owners) for name, owners in sorted(items.items())}
                for group, items in sorted(resolved.sources_by_item.items())
            },
        }
        if json_output:
            typer.echo(json.dumps(payload))
            return
        if not resolved.plugins:
            typer.echo("No plugins declared in profile.")
            return
        for item in resolved.plugins:
            if not item.active:
                state = f"inactive (module={item.module or 'disabled'})"
            elif item.status == "uncached":
                state = "uncached (sync needed)"
            else:
                state = "active"
            req = item.requires
            counts = (
                f"brew={len(req.brew_formulae)}f/{len(req.brew_casks)}c/{len(req.brew_taps)}t "
                f"py={len(req.python)} npm={len(req.npm)} cargo={len(req.cargo)}"
            )
            label = f"{item.name} ({item.slug})" if item.slug and item.slug != item.name else item.name
            typer.echo(
                f"{label:<36} {state:<22} {counts} "
                f"phases={len(item.phases)} cmds={len(item.commands)}"
            )
        for plugin_name, missing in sorted(resolved.missing_plugin_deps.items()):
            typer.echo(f"warning: plugin {plugin_name!r} requires missing/disabled plugin(s): {', '.join(missing)}")

    @plugin_app.command("add")
    def _add_plugin(
        source: Annotated[
            str,
            typer.Argument(
                help="Plugin name (monorepo) or source: path:<dir>, github:<owner>/<repo>[@<ref>][#<subdir>], or pypi:<spec>."
            ),
        ],
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        module: Annotated[str | None, typer.Option("--module", help="Optional module gate name.")] = None,
        name: Annotated[str | None, typer.Option("--name", help="Optional explicit plugin name.")] = None,
        json_output: JsonFlag = False,
    ) -> None:
        """Add a single-source or monorepo plugin entry to the profile."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        try:
            outcome = add_plugin_to_profile(target, source, name=name, module=module)
        except (ManifestError, OSError, ValueError) as exc:
            fail(str(exc), json_output=json_output, code=1)
        if json_output:
            typer.echo(json.dumps(outcome))
            return
        typer.echo(f"Added plugin {outcome['name']} ({outcome['source']}); run `mactrl sync` to install.")

    @plugin_app.command("remove")
    def _remove_plugin(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help="Plugin manifest name or repo slug to remove from the profile.")],
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        dry_run: DryRunFlag = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Remove a plugin entry from the profile and run its uninstall steps (reclaim deps on next `mactrl sync`)."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        loaded = _try_load_profile(target)
        uninstall_result: dict[str, Any] | None = None
        try:
            if dry_run:
                outcome: dict[str, Any] = {"action": "would-remove", "name": name, "dry_run": True}
            else:
                outcome = remove_plugin_from_profile(target, name)
            if loaded is not None:
                uninstall_result = run_plugin_uninstall(
                    loaded, name, dry_run=dry_run, runner=runner_from(ctx), prune_cache=True
                )
            if uninstall_result is not None:
                outcome["uninstall"] = uninstall_result
        except (ManifestError, OSError, ValueError) as exc:
            fail(str(exc), json_output=json_output, code=1)
        if json_output:
            typer.echo(json.dumps(outcome))
            return
        prefix = "Would remove" if dry_run else "Removed"
        typer.echo(f"{prefix} plugin {outcome['name']}; run `mactrl sync` to prune unused dependencies.")

    def _toggle_plugin(
        ctx: typer.Context,
        profile: Path,
        name: str,
        *,
        enabled: bool,
        dry_run: bool = False,
        json_output: bool = False,
    ) -> None:
        loaded = _try_load_profile(profile) if not enabled else None
        uninstall_result: dict[str, Any] | None = None
        try:
            if dry_run:
                outcome: dict[str, Any] = {
                    "action": "would-enable" if enabled else "would-disable",
                    "name": name,
                    "enabled": enabled,
                    "dry_run": True,
                }
            else:
                outcome = set_plugin_enabled_in_profile(profile, name, enabled=enabled)
            if not enabled and loaded is not None:
                uninstall_result = run_plugin_uninstall(
                    loaded, name, dry_run=dry_run, runner=runner_from(ctx), prune_cache=True
                )
            if uninstall_result is not None:
                outcome["uninstall"] = uninstall_result
        except (ManifestError, OSError, ValueError) as exc:
            fail(str(exc), json_output=json_output, code=1)
        if json_output:
            typer.echo(json.dumps(outcome))
            return
        verb = ("Would enable" if dry_run else "Enabled") if enabled else ("Would disable" if dry_run else "Disabled")
        tail = "to converge" if enabled else "to reclaim exclusive deps"
        typer.echo(f"{verb} plugin {outcome['name']}; run `mactrl sync` {tail}.")

    @plugin_app.command("enable")
    def _enable_plugin(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help="Plugin manifest name or repo slug to enable.")],
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        json_output: JsonFlag = False,
    ) -> None:
        """Set `enabled: true` on a declared plugin."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        _toggle_plugin(ctx, target, name, enabled=True, json_output=json_output)

    @plugin_app.command("disable")
    def _disable_plugin(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help="Plugin manifest name or repo slug to disable.")],
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        dry_run: DryRunFlag = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Set `enabled: false` on a declared plugin and run its uninstall steps."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        _toggle_plugin(ctx, target, name, enabled=False, dry_run=dry_run, json_output=json_output)

    @plugin_app.command("update")
    def _update_plugin(
        ctx: typer.Context,
        name: Annotated[str | None, typer.Argument(help="Optional plugin name (default: all active GitHub plugins).")] = None,
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        dry_run: DryRunFlag = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Clone or update cached `github:` plugin repositories."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        loaded = load_or_exit(target, json_output=json_output)
        result = run_fetch_plugins_phase(loaded, dry_run=dry_run, runner=runner_from(ctx), only=(name,) if name else ())
        echo_result(result, json_output=json_output, dry_run=dry_run)
        if result.failed:
            raise typer.Exit(result.exit_code or 1)

    app.add_typer(plugin_app, name="plugin")


def _scaffold_config(
    target_dir: Path,
    *,
    profile_name: str = "profile.yaml",
    force: bool = False,
) -> dict[str, Any]:
    target = target_dir.expanduser().resolve()
    packages_dir = target / "packages"
    shell_dir = target / "shell"
    profile_path = target / profile_name
    created: list[str] = []
    files = {
        profile_path: (
            f'state_dir: "{default_state_dir_str()}"\n'
            f'cache_dir: "{default_cache_dir_str()}"\n\n'
            "machine:\n"
            "  packages_dir: ./packages\n"
            "  shell_dir: ./shell\n\n"
            "enabled_modules: []\n\n"
            "# Add tools with: mactrl plugin add github:<owner>/<repo>@main\n"
            "plugins: []\n"
        ),
        packages_dir / "homebrew.toml": (
            "# Leaf-only Homebrew declarations managed by `mactrl brew install|uninstall|tap|untap`.\n"
            "taps = []\n"
            "formulae = []\n"
            "casks = []\n"
            "vscode = []\n"
        ),
        shell_dir / "shell.toml": (
            "fastfetch = false\n"
            "terminal_autoquit = true\n"
            "plugins = []\n"
        ),
    }
    if not force:
        existing = [str(p) for p in files if p.exists()]
        if existing:
            raise FileExistsError(f"Refusing to overwrite existing config file(s): {', '.join(existing)} (pass --force).")
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(path, content.encode("utf-8"), file_mode=0o644)
        created.append(str(path))
    return {"profile": str(profile_path), "created": created}


def _has_profile_flag(args: list[str]) -> bool:
    return any(
        item in ("--profile", "--config")
        or item.startswith("--profile=")
        or item.startswith("--config=")
        for item in args
    )


def _extract_profile_options(args: list[str]) -> tuple[Path | None, Path | None]:
    explicit_profile: Path | None = None
    explicit_config: Path | None = None
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--":
            break
        if token == "--profile" and idx + 1 < len(args):
            explicit_profile = Path(args[idx + 1])
            idx += 2
            continue
        if token.startswith("--profile="):
            explicit_profile = Path(token.split("=", 1)[1])
        elif token == "--config" and idx + 1 < len(args):
            explicit_config = Path(args[idx + 1])
            idx += 2
            continue
        elif token.startswith("--config="):
            explicit_config = Path(token.split("=", 1)[1])
        idx += 1
    return explicit_profile, explicit_config


def register_commands(app: typer.Typer) -> None:
    """Add init, sync, update, run, plugin, phases, Homebrew, list, and built-in wrapper commands."""

    @app.command("init")
    def _init(
        config_dir: Annotated[
            Path,
            typer.Option("--config", "--dir", help="Directory to initialize declarative config in."),
        ] = Path("~/.config/mactrl"),
        profile_name: Annotated[str, typer.Option("--profile-name", help="Filename for the generated profile.")] = "profile.yaml",
        force: Annotated[bool, typer.Option("--force", help="Overwrite existing scaffold files.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Scaffold a portable minimal MaCtrl configuration (`profile.yaml`, `homebrew.toml`, `shell.toml`)."""
        try:
            outcome = _scaffold_config(config_dir, profile_name=profile_name, force=force)
        except (FileExistsError, OSError, ValueError) as exc:
            fail(str(exc), json_output=json_output, code=1)
        if json_output:
            typer.echo(json.dumps(outcome))
            return
        typer.echo(f"Initialized MaCtrl config at {outcome['profile']}")
        typer.echo("Next steps:")
        typer.echo(f"  export MACTRL_PROFILE={outcome['profile']}")
        typer.echo(f"  mactrl sync --profile {outcome['profile']} --dry-run")

    @app.command("sync")
    def _sync(
        ctx: typer.Context,
        profile: _OptionalProfile = None,
        config_dir: ConfigDirOption = None,
        dry_run: DryRunFlag = False,
        only: _Names = [],  # noqa: B006 - Typer reads the default list, never mutates it
        skip: _Names = [],  # noqa: B006
        keep_going: Annotated[bool, typer.Option("--keep-going", help="Run later phases after a failed gate.")] = False,
        offline: Annotated[bool, typer.Option("--offline", help="Use cached plugins/packages without network fetches.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Run every machine phase in order; failures are summarized at the end."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        sync_command(ctx, target, dry_run=dry_run, only=only, skip=skip, keep_going=keep_going,
                     offline=offline, json_output=json_output)

    @app.command("phases")
    def _phases(
        ctx: typer.Context,
        profile: _OptionalProfile = None,
        config_dir: ConfigDirOption = None,
        json_output: JsonFlag = False,
    ) -> None:
        """List sync phases (built-in + loaded plugins + external_phases) in order with availability."""
        if profile is not None or config_dir is not None:
            loaded = load_or_exit(
                resolve_profile_arg(profile, config_dir, json_output=json_output),
                json_output=json_output,
            )
        else:
            loaded = _try_load_profile()
        resolved = resolve_profile_plugins(loaded) if loaded is not None else None
        plan = plan_phase_order(PHASES, resolved.phases) if resolved and resolved.phases else None
        combined: list[PhaseSpec | ExternalPhaseSpec] = list(plan.phases) if plan is not None else list(PHASES)
        ignored_by_phase: dict[str, list[dict[str, str]]] = {}
        if plan is not None:
            for edge in plan.ignored_edges:
                ignored_by_phase.setdefault(edge.phase, []).append(
                    {"direction": edge.direction, "target": edge.target}
                )
        rows = []
        for spec in combined:
            available, target = _phase_availability(spec, loaded)
            if isinstance(spec, PhaseSpec):
                source = "builtin"
            else:
                source = resolved.phase_sources.get(spec.name, "external") if resolved else "external"
            row: dict[str, Any] = {
                "name": spec.name,
                "kind": spec.kind,
                "source": source,
                "target": target,
                "module": available,
            }
            if spec.name in ignored_by_phase:
                row["ignored_anchors"] = ignored_by_phase[spec.name]
            rows.append(row)
        if json_output:
            typer.echo(json.dumps(rows))
            return
        for row in rows:
            typer.echo(f"{row['name']:<24} {row['kind']:<8} {row['module']:<14} {row['target']}")
        if plan is not None and plan.ignored_edges:
            for edge in plan.ignored_edges:
                typer.echo(
                    f"note: ignored soft {edge.direction} anchor on {edge.phase!r} "
                    f"(target {edge.target!r} is not loaded)"
                )

    @app.command("run", context_settings={**PASSTHROUGH, "allow_interspersed_args": False,
                                          "help_option_names": []})
    def _run(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help="Built-in, loaded plugin, or profile `external_commands` name.")],
        profile: _OptionalProfile = None,
        config_dir: ConfigDirOption = None,
    ) -> None:
        """Run a built-in command or a plugin/external command by name."""
        extra = list(ctx.args)
        if name in LEGACY_NAMES:
            forward_argv = [name, *extra]
            if not _has_profile_flag(extra):
                if profile is not None:
                    forward_argv.extend(["--profile", str(profile)])
                elif config_dir is not None:
                    forward_argv.extend(["--profile", str(resolve_profile_arg(None, config_dir))])
            raise typer.Exit(_forward(app, ctx, forward_argv))
        target_profile = resolve_profile_arg(profile, config_dir)
        loaded = load_or_exit(target_profile)
        commands = resolve_profile_plugins(loaded).commands
        spec = commands.get(name)
        if spec is None:
            fail(f"Unknown command {name!r}; load a plugin or declare it under `external_commands`.", code=2)
        raise typer.Exit(run_external_command(name, spec, loaded, extra, runner=runner_from(ctx)))

    @app.command("update", context_settings={**PASSTHROUGH, "allow_interspersed_args": False,
                                             "help_option_names": []})
    def _update(ctx: typer.Context) -> None:
        """Run full ordered machine sync (default), dispatch a built-in/plugin command, or fall back to brew."""
        argv = list(ctx.args)
        if not argv or argv[0].startswith("-"):
            if argv and argv[0] in ("-h", "--help"):
                typer.echo(ctx.get_help())
                raise typer.Exit(0)
            raise typer.Exit(_forward(app, ctx, ["sync", *argv]))
        if argv[0] in LEGACY_NAMES:
            raise typer.Exit(_forward(app, ctx, argv))
        explicit_profile, explicit_config = _extract_profile_options(argv[1:])
        loaded = _try_load_profile(explicit_profile, explicit_config)
        if loaded is not None:
            commands = resolve_profile_plugins(loaded).commands
            if argv[0] in commands:
                spec = commands[argv[0]]
                raise typer.Exit(run_external_command(argv[0], spec, loaded, argv[1:], runner=runner_from(ctx)))
        raise typer.Exit(_brew_passthrough(ctx, argv))

    @app.command("completion-data", hidden=True)
    def _completion_data(ctx: typer.Context, kind: str) -> None:
        """Names for shell completion (`legacy-names`, `<cmd>`, or `<cmd>:<subcmd>`)."""
        typer.echo("\n".join(completion_names(kind, runner=runner_from(ctx))))

    @app.command("list", context_settings=PASSTHROUGH)
    def _list(
        ctx: typer.Context,
        profile: _OptionalProfile = None,
        config_dir: ConfigDirOption = None,
        json_output: JsonFlag = False,
    ) -> None:
        """Show selected, dependency, pending-deletion, and missing items per group."""
        from mpcli.inventory import collect_inventory, render_inventory

        if ctx.args:
            # Legacy `update list ...` ignored its arguments too; Homebrew's own list stays reachable.
            typer.echo(f"note: ignored {' '.join(ctx.args)}; use `command brew list ...` for Homebrew's list.",
                       err=True)
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        loaded = load_or_exit(target, json_output=json_output)
        inventory = collect_inventory(loaded, runner=runner_from(ctx))
        typer.echo(json.dumps(inventory.as_dict()) if json_output else render_inventory(inventory))

    _register_brew(app)
    _register_plugin_group(app)
    native = {name for name in _all_names(app)}
    for spec in LEGACY_COMMANDS:
        if spec.target is not None and spec.name not in native:
            settings = {**PASSTHROUGH, "help_option_names": []} if spec.forward_help else PASSTHROUGH
            app.command(spec.name, context_settings=settings, hidden=True)(_builtin_target_callback(spec))
