"""macctl phases and commands for generic app installers: GitHub releases, SourceForge releases, Pake."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import typer

from mpcore.fs import write_file_locked
from mpcore.resource import ManifestError
from mpcli.cli_support import (
    ConfigDirOption,
    DryRunFlag,
    JsonFlag,
    OptionalProfilePath,
    echo_result,
    exit_for,
    load_or_exit,
    resolve_profile_arg,
    runner_from,
)
from mpcli.machine import MachineConfigError, MachineContext, load_declaration, machine_context
from mpcli.phases import PhaseResult
from mpcli.runner import Runner

GITHUB_FILE = "github-apps.toml"
SOURCEFORGE_FILE = "sourceforge-apps.toml"
PAKE_FILE = "pake-apps.toml"
SYSTEM_APPLICATIONS = Path("/Applications")
_APP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]*")


def _checked_regex(value: str) -> str:
    try:
        re.compile(value)
    except re.error as exc:
        raise ValueError(f"Invalid asset regex: {exc}") from None
    return value


class _ReleaseApp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    target: str
    asset_regex_arm64: str
    asset_regex_x86_64: str
    archive_type: Literal["zip", "dmg"]
    app_glob: str = "*.app"

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _APP_NAME.fullmatch(value):
            raise ValueError("App names are plain identifiers.")
        return value

    @field_validator("target")
    @classmethod
    def _target(cls, value: str) -> str:
        if not value.startswith("/") or not value.endswith(".app") or ".." in Path(value).parts:
            raise ValueError("target must be an absolute .app path.")
        return value

    @field_validator("asset_regex_arm64", "asset_regex_x86_64")
    @classmethod
    def _regex(cls, value: str) -> str:
        return _checked_regex(value)


class GithubApp(_ReleaseApp):
    repo: str


class SourceforgeApp(_ReleaseApp):
    project: str
    path_scope: str = ""


class _AppList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _unique(self) -> _AppList:
        names = [app.name for app in getattr(self, "apps")]
        if len(set(names)) != len(names):
            raise ValueError("App names must be unique.")
        return self


class GithubApps(_AppList):
    apps: list[GithubApp] = Field(default_factory=list)


class SourceforgeApps(_AppList):
    apps: list[SourceforgeApp] = Field(default_factory=list)


class PakeEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str
    icon: str = ""
    flags: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _APP_NAME.fullmatch(value):
            raise ValueError("Pake app names are plain identifiers.")
        return value


class PakeApps(_AppList):
    apps: list[PakeEntry] = Field(default_factory=list)


def _capture(ctx: MachineContext) -> Callable[[Sequence[str]], Any]:
    def run(argv: Sequence[str]):
        return ctx.runner(list(argv), capture=True, timeout=1800)
    return run


def _installer(ctx: MachineContext, kind: str, fetcher: Any):
    from .app_installer import AppBundleInstaller

    return AppBundleInstaller(ctx.state_dir / kind, fetcher=fetcher, runner=_capture(ctx),
                              staging_root=ctx.cache_dir / "apps")


def _load(ctx: MachineContext, filename: str, schema: type[BaseModel]) -> BaseModel | None:
    path = ctx.package_file(filename)
    return load_declaration(path, schema).value if path.exists() else None


def _release_phase(profile: Any, name: str, source: str, filename: str,
                   schema: type[GithubApps] | type[SourceforgeApps], resolve: Callable[[Any, str, Any], Any], *,
                   dry_run: bool, runner: Runner | None, fetcher: Any, only: Sequence[str]) -> PhaseResult:
    from .app_installer import AppTarget, InstallError, machine_arch

    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    try:
        declaration = _load(ctx, filename, schema)
    except (ManifestError, MachineConfigError) as exc:
        return PhaseResult(name=name, status="failed", message=str(exc), exit_code=1)
    if declaration is None:
        return PhaseResult(
            name=name,
            status="skipped",
            message=f"No {filename}; {source} apps sync skipped.",
        )
    apps = declaration.apps
    if only and not {app.name for app in apps} & set(only):
        return PhaseResult(name=name, status="failed", message=f"Not declared: {', '.join(only)}.", exit_code=1)
    installer = _installer(ctx, name, fetcher)
    actions: list[str] = []
    warnings: list[str] = []
    failures: list[str] = []
    arch = machine_arch(_capture(ctx))
    for app in apps:
        if only and app.name not in only:
            continue
        regex = app.asset_regex_arm64 if arch == "arm64" else app.asset_regex_x86_64
        target = AppTarget(app.name, Path(app.target), app.archive_type, app.app_glob)
        try:
            asset = resolve(app, regex, installer.fetcher)
            if installer.installed_version(target) == asset.version:
                continue
            actions.append(f"install {app.name} {asset.version} -> {app.target}")
            if not ctx.dry_run:
                warnings.extend(installer.install(target, asset).warnings)
        except (InstallError, OSError, ValueError) as exc:
            failures.append(f"{app.name}: {exc}")
    if not only and not failures:
        declared = [Path(app.target) for app in apps]
        if ctx.dry_run:
            for receipt in sorted(installer.receipts.glob("*.json")) if installer.receipts.is_dir() else []:
                recorded = installer.receipt(receipt.stem)
                if recorded is not None and Path(recorded.path) not in declared:
                    actions.append(f"remove undeclared {recorded.path}")
        else:
            removed, more = installer.prune(declared)
            actions += [f"removed undeclared {path}" for path in removed]
            warnings += more
    if failures:
        return PhaseResult(name=name, status="failed", message="; ".join(failures), actions=tuple(actions),
                           warnings=tuple(warnings), exit_code=1)
    return PhaseResult(name=name, status="changed" if actions else "ok", actions=tuple(actions),
                       warnings=tuple(warnings))


def run_github_apps_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None, fetcher: Any = None,
                          only: Sequence[str] = ()) -> PhaseResult:
    """Install or update GitHub-release apps by architecture, verify digests, prune undeclared."""
    from .app_installer import github_latest_asset

    return _release_phase(profile, "github-apps", "GitHub", GITHUB_FILE, GithubApps,
                          lambda app, regex, f: github_latest_asset(app.repo, regex, f),
                          dry_run=dry_run, runner=runner, fetcher=fetcher, only=only)


def run_sourceforge_apps_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None, fetcher: Any = None,
                               only: Sequence[str] = ()) -> PhaseResult:
    """Install or update SourceForge apps from the project RSS with MD5 checks, prune undeclared."""
    from .app_installer import sourceforge_latest_asset

    return _release_phase(profile, "sourceforge-apps", "SourceForge", SOURCEFORGE_FILE, SourceforgeApps,
                          lambda app, regex, f: sourceforge_latest_asset(app.project, app.path_scope, regex, f),
                          dry_run=dry_run, runner=runner, fetcher=fetcher, only=only)


def _pake_paths(ctx: MachineContext) -> tuple[Path, Path]:
    return ctx.user_applications, ctx.state_dir / "pake-apps"


def run_pake_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
                   sync_toolchains: bool = False) -> PhaseResult:
    """Rebuild Pake apps whose signature changed; report undeclared managed apps."""
    from .pake import PakeApp, PakeBuilder, pake_env, signature, tool_version

    from mpcli.toolchains import find_tool

    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    try:
        declaration = _load(ctx, PAKE_FILE, PakeApps)
    except (ManifestError, MachineConfigError) as exc:
        return PhaseResult(name="pake", status="failed", message=str(exc), exit_code=1)
    if declaration is None:
        return PhaseResult(name="pake", status="ok", message=f"No {PAKE_FILE}; Pake sync skipped.")
    if sync_toolchains:
        from mpcli.toolchains import node, rust

        for toolchain in (node, rust):
            result = toolchain.run_phase(profile, dry_run=dry_run, runner=ctx.runner)
            if result.failed:
                return PhaseResult(name="pake", status="failed", message=f"{result.name}: {result.message}", exit_code=1)
    env = pake_env(ctx.local_bin, ctx.npm_prefix, ctx.rust_root)
    pake = find_tool(ctx, "pake", ctx.npm_prefix / "bin")
    if pake is None:
        return PhaseResult(name="pake", status="failed", exit_code=1,
                           message="pake-cli is unavailable; declare it under packages.npm and sync Node.")
    apps_dir, state_dir = _pake_paths(ctx)
    builder = PakeBuilder(apps_dir=apps_dir, state_dir=state_dir, work_root=ctx.cache_dir / "pake-build",
                          pake=pake, runner=ctx.runner, env=env)
    rustc = tool_version(ctx.runner, [str(ctx.local_bin / "rustc"), "--version"], env)
    pake_version = tool_version(ctx.runner, [pake, "--version"], env)
    actions: list[str] = []
    warnings: list[str] = []
    failures: list[str] = []
    for entry in declaration.apps:
        app = PakeApp(entry.name, entry.url, entry.icon, entry.flags)
        sig = signature(app, rustc, pake_version)
        if not builder.needs_build(app, sig):
            continue
        actions.append(f"build {app.name} <- {app.url}")
        if dry_run:
            continue
        try:
            outcome = builder.build(app, sig)
        except OSError as exc:
            failures.append(f"{app.name}: {exc}")  # one broken app never stops the others
            continue
        if outcome.status == "failed":
            failures.append(f"{app.name}: {outcome.detail}")
        elif outcome.detail:
            warnings.append(f"{app.name}: {outcome.detail}")
    warnings += [f"{apps_dir / name}.app is no longer declared; remove it and its record by hand"
                 for name in builder.stale([entry.name for entry in declaration.apps])]
    if failures:
        return PhaseResult(name="pake", status="failed", message="; ".join(failures), actions=tuple(actions),
                           warnings=tuple(warnings), exit_code=2)
    return PhaseResult(name="pake", status="changed" if actions else "ok", actions=tuple(actions),
                       warnings=tuple(warnings))


def pake_inventory(ctx: MachineContext, *, system_applications: Path = SYSTEM_APPLICATIONS
                   ) -> tuple[set[str], set[str], list[str]]:
    """Declared names, managed installed names, and unmanaged com.pake.* app paths (read-only)."""
    from .pake import managed_apps, unmanaged_pake_apps

    declaration = _load(ctx, PAKE_FILE, PakeApps) if ctx.packages_dir else None
    declared = {entry.name for entry in declaration.apps} if declaration else set()
    apps_dir, state_dir = _pake_paths(ctx)
    return (declared, managed_apps(apps_dir, state_dir),
            unmanaged_pake_apps([apps_dir, system_applications], apps_dir, state_dir))


def _key_values(path: Path) -> dict[str, str]:
    """Legacy `key=value` state files; the first occurrence of a key wins."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key not in values:
            values[key] = value
    return values


def _write_new(target: Path, data: bytes, label: str, actions: list[str], dry_run: bool) -> None:
    if target.exists():
        return  # current state wins; the import never overwrites
    actions.append(f"import {label} -> {target}")
    if not dry_run:
        write_file_locked(target, data)


def import_legacy_state(profile: Any, legacy_root: Path, *, dry_run: bool = False) -> list[str]:
    """Import legacy Pake signatures and GitHub/SourceForge receipts (never deletes)."""
    from .app_installer import Receipt
    from .pake import MANAGED_BY, PakeRecord

    ctx = machine_context(profile, dry_run=dry_run)
    actions: list[str] = []
    for sig in sorted((legacy_root / "pake-apps").glob("*.sig")):
        values = _key_values(sig)
        if values.get("managed-by") != MANAGED_BY or not values.get("sig"):
            continue
        record = PakeRecord(managed_by=MANAGED_BY, sig=values["sig"], name=values.get("name") or sig.stem,
                            url=values.get("url", ""))
        _write_new(ctx.state_dir / "pake-apps" / f"{sig.stem}.json", record.model_dump_json().encode(),
                   f"Pake signature {sig.stem}", actions, dry_run)
    for kind in ("github-apps", "sourceforge-apps"):
        for state in sorted((legacy_root / kind).glob("*.state")):
            values = _key_values(state)
            if not values.get("path"):
                continue
            receipt = Receipt(path=values["path"], version=values.get("version", ""),
                              bundle_id=values.get("bundle_id", ""))
            _write_new(ctx.state_dir / kind / f"{state.stem}.json", receipt.model_dump_json().encode(),
                       f"{kind} receipt {state.stem}", actions, dry_run)
    return actions


def _emit(result: PhaseResult, json_output: bool, dry_run: bool) -> None:
    echo_result(result, json_output=json_output, dry_run=dry_run)
    exit_for(result)


_Only = Annotated[list[str] | None, typer.Argument(help="Limit to these app names (no pruning).")]


def register_commands(app: typer.Typer) -> None:
    """Add `sync-pake`, `sync-github-apps`, and `sync-sourceforge-apps`."""

    @app.command("sync-pake")
    def _pake(
        ctx: typer.Context,
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        dry_run: DryRunFlag = False,
        json_output: JsonFlag = False,
        skip_toolchain_sync: Annotated[bool, typer.Option(
            "--skip-toolchain-sync", help="Do not run the Node and Rust syncs first.")] = False,
    ) -> None:
        """Build declared Pake apps whose signature changed."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        loaded = load_or_exit(target, json_output=json_output)
        _emit(run_pake_phase(loaded, dry_run=dry_run, runner=runner_from(ctx),
                             sync_toolchains=not skip_toolchain_sync), json_output, dry_run)

    for cmd_name, phase_fn, doc in (
        ("sync-github-apps", run_github_apps_phase, "Install or update GitHub-release apps."),
        ("sync-sourceforge-apps", run_sourceforge_apps_phase, "Install or update SourceForge apps."),
    ):
        def make_release_cmd(fn):
            def callback(
                ctx: typer.Context,
                names: _Only = None,
                profile: OptionalProfilePath = None,
                config_dir: ConfigDirOption = None,
                dry_run: DryRunFlag = False,
                json_output: JsonFlag = False,
            ) -> None:
                target = resolve_profile_arg(profile, config_dir, json_output=json_output)
                loaded = load_or_exit(target, json_output=json_output)
                _emit(fn(loaded, dry_run=dry_run, runner=runner_from(ctx), only=names or ()), json_output, dry_run)
            return callback
        cb = make_release_cmd(phase_fn)
        cb.__doc__ = doc
        app.command(cmd_name)(cb)
