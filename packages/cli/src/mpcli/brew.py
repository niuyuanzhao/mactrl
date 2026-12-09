"""Homebrew phases: leaf-only declaration management, plugin merge, bundle sync, and Caskroom upkeep."""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mpcore.fs import read_plist_dict, write_file_locked
from mpcore.resource import ManifestError
from mpcli.machine import MachineConfigError, MachineContext, load_declaration, machine_context, save_declaration
from mpcli.phases import PhaseResult
from mpcli.plugins import (
    PluginRequiresSpec,
    normalize_brew_cask,
    normalize_brew_formula,
    normalize_brew_tap,
    resolve_profile_plugins,
)
from mpcli.quarantine import cask_quarantine_targets, has_quarantine, strip_quarantine
from mpcli.runner import Runner, describe_failure, succeeded, system_runner

DECLARATION_FILE = "homebrew.toml"
BREW_CANDIDATES = ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")
HOMEBREW_INSTALLER_URL = "https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh"
DBUS_LABEL = "org.freedesktop.dbus-session"
DBUS_SOCKET_VAR = "DBUS_LAUNCHD_SESSION_BUS_SOCKET"
LAUNCHCTL = "/bin/launchctl"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+@/-]*")
_DUMP_LINE = re.compile(r'(tap|brew|cask|vscode) "([^"\\]+)"(.*)')
_FOREIGN_KINDS = ("mas", "whalebrew", "go", "cargo", "uv", "flatpak")
_VERBATIM = re.compile(r'(tap|brew|cask|vscode|mas|whalebrew|go|cargo|uv|flatpak) "([^"\\]+)"(.*)')
_CORE_TAPS = frozenset({"homebrew/core", "homebrew/cask"})
_VALUE_FLAGS = frozenset({
    "--appdir",
    "--audio-unit-plugindir",
    "--binarydir",
    "--caskroom",
    "--cc",
    "--colorpickerdir",
    "--dictionarydir",
    "--fontdir",
    "--input-methoddir",
    "--internet-plugindir",
    "--keyboard-layoutdir",
    "--language",
    "--manpagedir",
    "--mdimporterdir",
    "--prefpanedir",
    "--qlplugindir",
    "--screen-saverdir",
    "--servicedir",
    "--vst-plugindir",
    "--vst3-plugindir",
})


class BrewError(RuntimeError):
    """A Homebrew step failed; the message names the step and its cause."""


class HomebrewDeclaration(BaseModel):
    """Declared leaf taps, formulae, casks, and VS Code extensions (rendered into a Brewfile)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    taps: list[str] = Field(default_factory=list)
    formulae: list[str] = Field(default_factory=list)
    restart_service: list[str] = Field(default_factory=list)
    externally_restarted: list[str] = Field(default_factory=list)
    casks: list[str] = Field(default_factory=list)
    vscode: list[str] = Field(default_factory=list)
    trusted: list[str] = Field(default_factory=list)
    extra_lines: list[str] = Field(default_factory=list)

    @field_validator("taps", "formulae", "restart_service", "externally_restarted", "casks", "vscode", "trusted")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Entries must be unique.")
        for name in value:
            if not _NAME.fullmatch(name):
                raise ValueError(f"Invalid Homebrew or VS Code name: {name!r}.")
        return value

    @field_validator("extra_lines")
    @classmethod
    def _extra(cls, value: list[str]) -> list[str]:
        for line in value:
            if "\n" in line or "\0" in line or not _VERBATIM.fullmatch(line):
                raise ValueError(f"Invalid verbatim Brewfile line: {line!r}.")
        return value

    @model_validator(mode="after")
    def _subsets(self) -> HomebrewDeclaration:
        if not set(self.trusted) <= {*self.taps, *self.formulae, *self.casks}:
            raise ValueError("trusted must list declared taps, formulae, or casks.")
        if not set(self.restart_service) <= set(self.formulae):
            raise ValueError("restart_service must be a subset of formulae.")
        return self

    def entry_count(self) -> int:
        """Number of tap, formula, cask, extension, and verbatim entries."""
        return len(self.taps) + len(self.formulae) + len(self.casks) + len(self.vscode) + len(self.extra_lines)

    def names(self, kind: str) -> list[str]:
        """Names of one kind (tap, brew, cask, vscode), including verbatim lines of that kind."""
        listed = {"tap": self.taps, "brew": self.formulae, "cask": self.casks, "vscode": self.vscode}[kind]
        extra = [match[2] for line in self.extra_lines if (match := _VERBATIM.fullmatch(line)) and match[1] == kind]
        return [*listed, *extra]

    def render_brewfile(self) -> str:
        """Render the Brewfile consumed by `brew bundle`, stripping redundant core/cask prefixes."""
        trusted = {normalize_brew_cask(normalize_brew_formula(name)) for name in self.trusted}
        restart = {normalize_brew_formula(name) for name in self.restart_service}

        def entry(kind: str, name: str) -> str:
            options = [", restart_service: :changed"] if kind == "brew" and name in restart else []
            options += [", trusted: true"] if kind != "vscode" and name in trusted else []
            return f'{kind} "{name}"' + "".join(options)

        taps = list(dict.fromkeys(
            norm for name in self.taps if (norm := normalize_brew_tap(name)) not in _CORE_TAPS
        ))
        formulae = list(dict.fromkeys(normalize_brew_formula(name) for name in self.formulae))
        casks = list(dict.fromkeys(normalize_brew_cask(name) for name in self.casks))
        lines = [entry("tap", name) for name in taps]
        lines += [entry("brew", name) for name in formulae]
        lines += [entry("cask", name) for name in casks]
        lines += [entry("vscode", name) for name in self.vscode]
        lines += self.extra_lines
        return "\n".join(lines) + "\n"


def detect_self_homebrew_pin(
    executable: Path | str | None = None,
) -> tuple[str | None, str | None]:
    """Detect `(tap, formula)` when `mactrl` itself is installed in a Homebrew Cellar.

    Reads Homebrew's offline `INSTALL_RECEIPT.json` directly from the Cellar version directory
    so `mactrl sync` (`brew bundle cleanup --force` + `brew autoremove`) can NEVER uninstall
    `mactrl` or untap its owning tap. Returns `(None, None)` outside a Homebrew Cellar install.
    """
    candidates: list[Path] = []
    if executable is not None:
        candidates.append(Path(executable))
    else:
        if sys.prefix:
            candidates.append(Path(sys.prefix))
        candidates.append(Path(__file__))
        for env_key in ("MACTRL_HOMEBREW_SRC", "MACTRL_TCC_ANCHOR_BIN"):
            raw_hint = (os.environ.get(env_key) or "").strip()
            if raw_hint:
                candidates.append(Path(raw_hint).expanduser())
        search_path = os.pathsep.join(
            part for part in (os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin") if part
        )
        for path_arg in (search_path, "/opt/homebrew/bin:/usr/local/bin"):
            try:
                found = shutil.which("mactrl", path=path_arg)
            except TypeError:
                found = shutil.which("mactrl")
            if found:
                candidate = Path(found)
                if candidate not in candidates:
                    candidates.append(candidate)
        if sys.executable:
            candidates.append(Path(sys.executable))
    for candidate in candidates:
        try:
            resolved = Path(os.path.realpath(candidate))
        except OSError:
            continue
        parts = resolved.parts
        if "Cellar" not in parts:
            continue
        idx = parts.index("Cellar")
        if len(parts) <= idx + 2:
            continue
        formula = parts[idx + 1]
        version_dir = Path(*parts[: idx + 3])
        if formula != "mactrl":
            continue
        tap: str | None = None
        receipt_path = version_dir / "INSTALL_RECEIPT.json"
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            raw_tap = ((receipt.get("source") or {}).get("tap") or "").strip() if isinstance(receipt, dict) else ""
            if raw_tap and raw_tap not in _CORE_TAPS:
                tap = normalize_brew_tap(raw_tap)
        except (OSError, ValueError):
            tap = None
        full_formula = f"{tap}/{formula}" if tap else formula
        return tap, full_formula
    return None, None


def detect_running_cellar_formulae(
    paths: Sequence[Path | str] | None = None,
) -> tuple[str, ...]:
    """Return short Homebrew formula names whose Cellar directories host the running process.

    Inspects `sys.prefix`, `sys.executable`, and this module's path (following symlinks to their
    Cellar paths) so `brew upgrade` and `brew cleanup` never delete files the currently running
    `mactrl` process still needs for lazy imports or package resources.
    """
    candidates: list[Path] = []
    if paths is not None:
        candidates.extend(Path(p) for p in paths)
    else:
        for raw in (sys.prefix, sys.executable, __file__):
            if raw:
                candidates.append(Path(raw))
    formulae: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        targets = [candidate]
        try:
            targets.append(Path(os.path.realpath(candidate)))
        except OSError:
            pass
        for path in targets:
            parts = path.parts
            if "Cellar" not in parts:
                continue
            idx = parts.index("Cellar")
            if len(parts) <= idx + 2:
                continue
            name = parts[idx + 1]
            if name and name not in seen:
                seen.add(name)
                formulae.append(name)
    return tuple(formulae)


def _is_brew_item_enabled(profile: Any, kind: str, name: str) -> bool:
    """True when `package_modules` enables a Homebrew tap, formula, or cask."""
    if profile is None:
        return True
    gates = getattr(profile, "package_modules", None) or {}
    if not gates:
        return True
    enabled = {None, *(getattr(profile, "enabled_modules", ()) or ())}
    if gates.get("brew") not in enabled:
        return False
    if kind == "tap":
        if gates.get("brew-tap") not in enabled:
            return False
        norm = normalize_brew_tap(name)
        keys = (f"brew-tap:{norm}", f"tap:{norm}", f"brew:{norm}")
    elif kind == "cask":
        if gates.get("brew-cask") not in enabled:
            return False
        norm = normalize_brew_cask(name)
        short = norm.rsplit("/", 1)[-1]
        keys = (
            f"brew-cask:{norm}", f"brew-cask:{short}",
            f"cask:{norm}", f"cask:{short}",
            f"brew:{norm}", f"brew:{short}",
        )
    else:
        if gates.get("brew-formula") not in enabled:
            return False
        norm = normalize_brew_formula(name)
        short = norm.rsplit("/", 1)[-1]
        keys = (
            f"brew:{norm}", f"brew:{short}",
            f"brew-formula:{norm}", f"brew-formula:{short}",
        )
    for key in keys:
        if key in gates:
            return gates[key] in enabled
    return True


def _is_brew_formula_enabled(profile: Any, name: str) -> bool:
    return _is_brew_item_enabled(profile, "formula", name)


def merge_brew_declaration(
    base: HomebrewDeclaration | None,
    requires: PluginRequiresSpec | None,
    *,
    profile: Any = None,
    self_pins: tuple[str | None, str | None] | None = None,
) -> HomebrewDeclaration:
    """Merge user leaf `HomebrewDeclaration` with active plugins' Homebrew `requires` and self-pin."""
    user = base if base is not None else HomebrewDeclaration()
    pin_tap, pin_formula = self_pins if self_pins is not None else (None, None)
    has_plugins = requires is not None and not requires.is_empty()
    has_gates = bool(getattr(profile, "package_modules", None)) if profile is not None else False
    if not has_plugins and not pin_tap and not pin_formula and not has_gates:
        return user
    plugin_taps = list(requires.brew_taps) if requires is not None else []
    plugin_formulae = list(requires.brew_formulae) if requires is not None else []
    plugin_casks = list(requires.brew_casks) if requires is not None else []
    plugin_trusted = list(requires.brew_trusted) if requires is not None else []
    plugin_restart = list(requires.brew_restart_service) if requires is not None else []

    taps = list(dict.fromkeys([
        *[norm for name in user.taps
          if (norm := normalize_brew_tap(name)) not in _CORE_TAPS and _is_brew_item_enabled(profile, "tap", name)],
        *[norm for name in plugin_taps
          if (norm := normalize_brew_tap(name)) not in _CORE_TAPS and _is_brew_item_enabled(profile, "tap", name)],
        *([normalize_brew_tap(pin_tap)] if pin_tap and normalize_brew_tap(pin_tap) not in _CORE_TAPS else []),
    ]))
    raw_formulae = list(dict.fromkeys([
        *[normalize_brew_formula(name) for name in user.formulae if _is_brew_item_enabled(profile, "formula", name)],
        *[normalize_brew_formula(name) for name in plugin_formulae if _is_brew_item_enabled(profile, "formula", name)],
    ]))
    if pin_formula:
        pin_norm = normalize_brew_formula(pin_formula)
        pin_short = pin_norm.rsplit("/", 1)[-1]
        if not any(f == pin_norm or f.rsplit("/", 1)[-1] == pin_short for f in raw_formulae):
            raw_formulae.append(pin_norm)
    formulae = raw_formulae
    casks = list(dict.fromkeys([
        *[normalize_brew_cask(name) for name in user.casks if _is_brew_item_enabled(profile, "cask", name)],
        *[normalize_brew_cask(name) for name in plugin_casks if _is_brew_item_enabled(profile, "cask", name)],
    ]))
    declared = {*taps, *formulae, *casks}
    formula_set = set(formulae)
    trusted = [
        name for name in dict.fromkeys([
            *[normalize_brew_cask(normalize_brew_formula(item)) for item in user.trusted],
            *[normalize_brew_cask(normalize_brew_formula(item)) for item in plugin_trusted],
        ])
        if name in declared
    ]
    restart = [
        name for name in dict.fromkeys([
            *[normalize_brew_formula(item) for item in user.restart_service],
            *[normalize_brew_formula(item) for item in plugin_restart],
        ])
        if name in formula_set
    ]
    ext_restart = [
        name for name in dict.fromkeys(normalize_brew_formula(item) for item in user.externally_restarted)
        if name in formula_set
    ]
    return HomebrewDeclaration(
        taps=taps,
        formulae=formulae,
        restart_service=restart,
        externally_restarted=ext_restart,
        casks=casks,
        vscode=list(user.vscode),
        trusted=trusted,
        extra_lines=list(user.extra_lines),
    )


def parse_brew_operands(action: str, operands: Sequence[str]) -> tuple[str, list[str]]:
    """Parse `brew install|uninstall|tap|untap` operands into `(mode, leaf_targets)`.

    `mode` is `'formula'`, `'cask'`, or `'auto'`. Known value-taking flags and boolean options
    before `--` are ignored so only explicit leaf package/tap names are recorded.
    """
    mode = "auto"
    targets: list[str] = []
    positional_only = False
    skip_next = False
    for token in operands:
        if skip_next:
            skip_next = False
            continue
        if positional_only:
            targets.append(token)
            continue
        if token == "--":
            positional_only = True
            continue
        if token in ("--formula", "--formulae"):
            mode = "formula"
            continue
        if token in ("--cask", "--casks"):
            mode = "cask"
            continue
        if token in _VALUE_FLAGS:
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        targets.append(token)
    if action == "tap" and len(targets) > 1:
        # `brew tap user/repo [custom-url]` takes an optional URL as the second positional arg.
        targets = targets[:1]
    return mode, targets


def parse_bundle_dump(text: str) -> tuple[HomebrewDeclaration, list[str]]:
    """Read `brew bundle dump` output. Known options map onto fields; entries with other options
    and mas/whalebrew/go/cargo/uv/flatpak lines are kept verbatim (brew has already acted on them)."""
    fields: dict[str, list[str]] = {key: [] for key in HomebrewDeclaration.model_fields}
    warnings: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _DUMP_LINE.fullmatch(line)
        if match is None:
            if _VERBATIM.fullmatch(line):
                fields["extra_lines"].append(line)
                continue
            if line.startswith("npm "):
                warnings.append(f"Ignored npm entry (npm globals belong to the node phase): {line}")
                continue
            raise BrewError(f"Unrecognized Brewfile line {number}: {line}")
        kind, name, options = match.groups()
        parsed = [item.strip() for item in options.split(",")] if options else []
        known = options == "" or (options.startswith(",") and all(
            (item == "trusted: true" and kind != "vscode")
            or (kind == "brew" and item in ("restart_service: :changed", "restart_service: true"))
            for item in parsed[1:]))
        if not known:
            fields["extra_lines"].append(line)
            warnings.append(f"Recorded verbatim (options beyond the typed fields): {line}")
            continue
        fields[{"tap": "taps", "brew": "formulae", "cask": "casks", "vscode": "vscode"}[kind]].append(name)
        for item in parsed[1:]:
            fields["trusted" if item == "trusted: true" else "restart_service"].append(name)
    try:
        return HomebrewDeclaration(**fields), warnings
    except ValueError as exc:
        raise BrewError(f"Brewfile dump does not form a valid declaration: {exc}") from None


def find_brew() -> str | None:
    """Locate the brew executable on PATH or at Homebrew's default prefixes."""
    found = shutil.which("brew")
    if found:
        return found
    return next((candidate for candidate in BREW_CANDIDATES if os.access(candidate, os.X_OK)), None)


def default_brew_prefix() -> Path:
    """Homebrew's default prefix for this CPU architecture."""
    return Path("/opt/homebrew" if platform.machine() == "arm64" else "/usr/local")


def brew_prefix(runner: Runner) -> Path:
    """Ask brew for its prefix; fall back to the architecture default when brew is absent."""
    brew = find_brew()
    if brew is not None:
        result = runner([brew, "--prefix"], capture=True, timeout=60)
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if succeeded(result) and text.startswith("/"):
            return Path(text)
    return default_brew_prefix()


def _step(
    ctx: MachineContext,
    argv: Sequence[str],
    actions: list[str],
    *,
    capture: bool = False,
    env: dict[str, str] | None = None,
) -> Any:
    actions.append(" ".join(argv))
    if ctx.dry_run:
        return None
    kwargs: dict[str, Any] = {"capture": capture, "timeout": None if not capture else 600}
    if env is not None:
        kwargs["env"] = env
    result = ctx.runner(list(argv), **kwargs)
    if not succeeded(result):
        raise BrewError(describe_failure(result))
    return result


def _query_brew_lines(ctx: MachineContext, argv: Sequence[str]) -> list[str] | None:
    result = ctx.runner(list(argv), capture=True, timeout=300)
    if not succeeded(result):
        return None
    return [line.strip() for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]


def ensure_brew(ctx: MachineContext, actions: list[str]) -> str | None:
    """Return the brew path, installing Homebrew with the official installer when missing."""
    brew = find_brew()
    if brew is not None:
        return brew
    actions.append(f"install Homebrew from {HOMEBREW_INSTALLER_URL}")
    if ctx.dry_run:
        return None
    ctx.cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ctx.cache_dir) as staging:
        script = Path(staging) / "install.sh"
        result = ctx.runner(["/usr/bin/curl", "-fsSL", "-o", str(script), HOMEBREW_INSTALLER_URL],
                            capture=True, timeout=300)
        if not succeeded(result):
            raise BrewError(f"Homebrew installer download failed: {describe_failure(result)}")
        result = ctx.runner(["/bin/bash", str(script)], capture=False)
        if not succeeded(result):
            raise BrewError(f"Homebrew installer failed: {describe_failure(result)}")
    brew = find_brew()
    if brew is None:
        raise BrewError("Homebrew installer finished but brew is still not found.")
    return brew


def _require_brew(ctx: MachineContext) -> str:
    brew = ensure_brew(ctx, [])
    if brew is None:
        raise BrewError("Homebrew is not installed.")
    return brew


def declaration_path(ctx: MachineContext) -> Path:
    """Location of the Homebrew declaration in the packages directory."""
    return ctx.package_file(DECLARATION_FILE)


def load_homebrew(ctx: MachineContext) -> tuple[HomebrewDeclaration, str] | None:
    """Load the declaration and its revision; None when the file does not exist."""
    path = declaration_path(ctx)
    if not path.exists():
        return None
    revision = load_declaration(path, HomebrewDeclaration)
    return revision.value, revision.rev


def _result(name: str, actions: list[str], *, changed: bool, message: str = "",
            warnings: Sequence[str] = ()) -> PhaseResult:
    return PhaseResult(name=name, status="changed" if changed and actions else "ok", message=message,
                       actions=tuple(actions), warnings=tuple(warnings))


def _failed(name: str, actions: list[str], message: str, warnings: Sequence[str] = ()) -> PhaseResult:
    return PhaseResult(name=name, status="failed", message=message, actions=tuple(actions),
                       warnings=tuple(warnings), exit_code=1)


def _bundle(ctx: MachineContext, brew: str, declaration: HomebrewDeclaration, actions: list[str]) -> None:
    if declaration.entry_count() == 0:
        # An empty Brewfile tells `bundle cleanup --force` to uninstall everything.
        raise BrewError(f"{declaration_path(ctx)} declares nothing; refusing brew bundle cleanup --force.")
    if ctx.dry_run:
        brewfile = ctx.cache_dir / "Brewfile"
        _step(ctx, [brew, "bundle", "install", f"--file={brewfile}", "--no-upgrade"], actions)
        # npm globals belong to the node phase; cleanup must not remove them.
        _step(ctx, [brew, "bundle", "cleanup", "--no-npm", f"--file={brewfile}", "--force"], actions)
        return
    ctx.cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ctx.cache_dir) as staging:
        brewfile = Path(staging) / "Brewfile"
        write_file_locked(brewfile, declaration.render_brewfile().encode("utf-8"))
        _step(ctx, [brew, "bundle", "install", f"--file={brewfile}", "--no-upgrade"], actions)
        # npm globals belong to the node phase; cleanup must not remove them.
        _step(ctx, [brew, "bundle", "cleanup", "--no-npm", f"--file={brewfile}", "--force"], actions)


def capture_leaf_declaration(
    ctx: MachineContext,
    brew: str,
    *,
    plugin_requires: PluginRequiresSpec | None = None,
) -> tuple[HomebrewDeclaration, list[str]]:
    """Capture ONLY true Homebrew leaves (never transitive formula dependencies).

    Queries `brew tap`, `brew leaves`, and `brew list --cask --full-name -1` (stripping
    `homebrew/cask/` while retaining third-party tap qualifiers). Items already declared by
    active plugins are excluded so initial bootstrap never duplicates plugin requirements
    into the user's `homebrew.toml`.
    """
    raw_taps = _query_brew_lines(ctx, [brew, "tap"])
    raw_leaves = _query_brew_lines(ctx, [brew, "leaves"])
    raw_casks = _query_brew_lines(ctx, [brew, "list", "--cask", "--full-name", "-1"])
    if raw_taps is None and raw_leaves is None and raw_casks is None:
        raise BrewError("Homebrew leaf queries (tap/leaves/cask) all failed.")
    if raw_leaves is None:
        raise BrewError("brew leaves failed; refusing to capture an incomplete leaf declaration.")

    plugin_taps = {normalize_brew_tap(t) for t in (plugin_requires.brew_taps if plugin_requires else ())}
    plugin_formulae = {normalize_brew_formula(f) for f in (plugin_requires.brew_formulae if plugin_requires else ())}
    plugin_casks = {normalize_brew_cask(c) for c in (plugin_requires.brew_casks if plugin_requires else ())}

    taps = list(dict.fromkeys(
        norm for name in (raw_taps or ())
        if (norm := normalize_brew_tap(name)) not in _CORE_TAPS and norm not in plugin_taps
    ))
    formulae = list(dict.fromkeys(
        norm for name in raw_leaves
        if (norm := normalize_brew_formula(name)) not in plugin_formulae
    ))
    casks = list(dict.fromkeys(
        norm for name in (raw_casks or ())
        if (norm := normalize_brew_cask(name)) not in plugin_casks
    ))

    warnings: list[str] = []
    vscode: list[str] = []
    code = shutil.which("code")
    if code:
        exts = _query_brew_lines(ctx, [code, "--list-extensions"])
        if exts:
            vscode = sorted(set(exts))
    declaration = HomebrewDeclaration(taps=taps, formulae=formulae, casks=casks, vscode=vscode)
    return declaration, warnings


def sync_declaration(
    ctx: MachineContext,
    brew: str,
    *,
    plugin_requires: PluginRequiresSpec | None = None,
) -> tuple[list[str], list[str]]:
    """Bootstrap or re-capture a leaf-only `homebrew.toml` from installed leaves (no transitive deps)."""
    actions: list[str] = []
    path = declaration_path(ctx)
    try:
        current = load_homebrew(ctx)
    except ManifestError as exc:
        raise BrewError(f"Cannot read {path}; it stays unchanged: {exc}") from None
    actions.append(f"capture Homebrew leaf declaration into {path}")
    if ctx.dry_run:
        return actions, []
    captured, warnings = capture_leaf_declaration(ctx, brew, plugin_requires=plugin_requires)
    effective_total = captured.entry_count() + (
        len(plugin_requires.brew_taps) + len(plugin_requires.brew_formulae) + len(plugin_requires.brew_casks)
        if plugin_requires
        else 0
    )
    if effective_total == 0:
        raise BrewError(f"Homebrew leaf capture listed no entries; {path} stays unchanged.")
    previous = current[0] if current else None
    if previous is not None and previous.vscode and not captured.vscode:
        raise BrewError(
            f"Leaf capture found no VS Code extensions but {path} declares {len(previous.vscode)}; refusing to "
            "overwrite. To clear them, delete the vscode entries by hand first.")
    if previous is not None:
        declared = {*captured.taps, *captured.formulae, *captured.casks}
        trusted = [name for name in dict.fromkeys(previous.trusted) if name in declared]
        restart = [name for name in captured.formulae if name in set(previous.restart_service)]
        plugin_formulae = {
            normalize_brew_formula(name) for name in (plugin_requires.brew_formulae if plugin_requires else ())
        }
        known_formulae = {normalize_brew_formula(name) for name in captured.formulae} | plugin_formulae
        ext_restart = [
            name for name in dict.fromkeys(previous.externally_restarted)
            if normalize_brew_formula(name) in known_formulae
        ]
        captured = captured.model_copy(update={
            "trusted": trusted,
            "restart_service": restart,
            "externally_restarted": ext_restart,
            "extra_lines": list(previous.extra_lines),
        })
    save_declaration(path, captured, HomebrewDeclaration, expected_rev=current[1] if current else "")
    return actions, warnings


def _installed_reverse_deps(ctx: MachineContext, brew: str) -> dict[str, list[str]]:
    """Map normalized formula name -> sorted installed dependents (`formula` or `cask:<name>`)."""
    res = ctx.runner([brew, "info", "--installed", "--json=v2"], capture=True, timeout=120)
    if not succeeded(res):
        return {}
    try:
        payload = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    reverse: dict[str, set[str]] = {}
    for formula in payload.get("formulae") or ():
        if not isinstance(formula, dict):
            continue
        owner = normalize_brew_formula(str(formula.get("full_name") or formula.get("name") or ""))
        if not owner:
            continue
        for dep in formula.get("dependencies") or ():
            if isinstance(dep, str) and dep:
                reverse.setdefault(normalize_brew_formula(dep), set()).add(owner)
    for cask in payload.get("casks") or ():
        if not isinstance(cask, dict):
            continue
        cask_name = normalize_brew_cask(str(cask.get("full_token") or cask.get("token") or ""))
        if not cask_name:
            continue
        depends = cask.get("depends_on") if isinstance(cask.get("depends_on"), dict) else {}
        for dep in (depends.get("formula") or ()):
            if isinstance(dep, str) and dep:
                reverse.setdefault(normalize_brew_formula(dep), set()).add(f"cask:{cask_name}")
    return {k: sorted(v) for k, v in reverse.items()}


def audit_leaf_declaration(
    profile: Any,
    *,
    apply: bool = False,
    drop_plugin_duplicates: bool = False,
    strict_leaves: bool = False,
    runner: Runner | None = None,
) -> dict[str, Any]:
    """Audit (and optionally prune) transitive formulae and plugin duplicates in `homebrew.toml`.

    Only installed formulae absent from `brew leaves` (and not pinned in `restart_service`)
    that were NOT explicitly installed on request (`installed_on_request == false`) are flagged
    as `transitive_formulae` by default. Explicitly requested formulae that are also depended on
    by another installed formula or cask are reported under `covered_by_dependents` with their
    reverse dependents and preserved unless `strict_leaves=True`.
    """
    ctx = machine_context(profile, runner=runner)
    brew = find_brew()
    if brew is None:
        raise BrewError("Homebrew is not installed.")
    loaded = load_homebrew(ctx)
    if loaded is None:
        raise BrewError(f"Homebrew declaration not found: {declaration_path(ctx)}")
    declaration, revision = loaded
    installed_raw = _query_brew_lines(ctx, [brew, "list", "--formula", "--full-name", "-1"])
    leaves_raw = _query_brew_lines(ctx, [brew, "leaves"])
    if installed_raw is None or leaves_raw is None:
        raise BrewError("Cannot query installed Homebrew formulae and leaves.")
    on_request_raw = _query_brew_lines(
        ctx, [brew, "list", "--formula", "--installed-on-request", "--full-name", "-1"]
    ) or []

    installed_norm = {normalize_brew_formula(name) for name in installed_raw}
    leaves_norm = {normalize_brew_formula(name) for name in leaves_raw}
    on_request_norm = {normalize_brew_formula(name) for name in on_request_raw}
    pinned = {normalize_brew_formula(name) for name in declaration.restart_service}

    non_leaf_installed = [
        name for name in declaration.formulae
        if (norm := normalize_brew_formula(name)) in installed_norm
        and norm not in leaves_norm
        and norm not in pinned
    ]
    transitive_formulae = [
        name for name in non_leaf_installed
        if normalize_brew_formula(name) not in on_request_norm
    ]
    covered_by_dependents = [
        name for name in non_leaf_installed
        if normalize_brew_formula(name) in on_request_norm
    ]
    required_by: dict[str, list[str]] = {}
    if non_leaf_installed:
        rev_map = _installed_reverse_deps(ctx, brew)
        for name in non_leaf_installed:
            norm = normalize_brew_formula(name)
            owners = rev_map.get(norm) or rev_map.get(norm.rsplit("/", 1)[-1]) or []
            if owners:
                required_by[name] = owners

    plugin_req = resolve_profile_plugins(profile).requires
    plugin_formulae = {normalize_brew_formula(name) for name in plugin_req.brew_formulae}
    plugin_casks = {normalize_brew_cask(name) for name in plugin_req.brew_casks}
    plugin_taps = {normalize_brew_tap(name) for name in plugin_req.brew_taps}

    dup_formulae = [name for name in declaration.formulae if normalize_brew_formula(name) in plugin_formulae]
    dup_casks = [name for name in declaration.casks if normalize_brew_cask(name) in plugin_casks]
    dup_taps = [name for name in declaration.taps if normalize_brew_tap(name) in plugin_taps]

    remove_formulae = set(transitive_formulae)
    if strict_leaves:
        remove_formulae.update(covered_by_dependents)
    remove_casks: set[str] = set()
    remove_taps: set[str] = set()
    if drop_plugin_duplicates:
        remove_formulae.update(dup_formulae)
        remove_casks.update(dup_casks)
        remove_taps.update(dup_taps)

    kept_formulae = [name for name in declaration.formulae if name not in remove_formulae]
    kept_casks = [name for name in declaration.casks if name not in remove_casks]
    kept_taps = [name for name in declaration.taps if name not in remove_taps]
    kept_all = {*kept_taps, *kept_formulae, *kept_casks}
    kept_formula_set = set(kept_formulae)

    updated = declaration.model_copy(update={
        "taps": kept_taps,
        "formulae": kept_formulae,
        "casks": kept_casks,
        "trusted": [name for name in declaration.trusted if name in kept_all],
        "restart_service": [name for name in declaration.restart_service if name in kept_formula_set],
        "externally_restarted": [
            name for name in declaration.externally_restarted
            if normalize_brew_formula(name) in (kept_formula_set | plugin_formulae)
        ],
    })
    changed = updated != declaration
    if apply and changed:
        save_declaration(declaration_path(ctx), updated, HomebrewDeclaration, expected_rev=revision)
    return {
        "declaration": str(declaration_path(ctx)),
        "applied": bool(apply and changed),
        "changed": changed,
        "before_formulae": len(declaration.formulae),
        "after_formulae": len(updated.formulae),
        "transitive_formulae": transitive_formulae,
        "covered_by_dependents": covered_by_dependents,
        "required_by": required_by,
        "duplicated_by_plugins": {
            "taps": dup_taps,
            "formulae": dup_formulae,
            "casks": dup_casks,
        },
    }


# Formulae whose post-upgrade service restart is owned by an external phase (configured via declaration
# `externally_restarted` or overridden by callers; default empty so mpcli ships with zero product names).
EXTERNALLY_RESTARTED_SERVICES: frozenset[str] = frozenset()


def cellar_version(prefix: Path, formula: str) -> str | None:
    """Installed Cellar version via `<prefix>/opt/<formula>` symlink target, or None."""
    short = formula.rsplit("/", 1)[-1]
    target = Path(os.path.realpath(prefix / "opt" / short))
    return target.name if target.parent.name == short and target.is_dir() else None


def _restart_upgraded_services(
    ctx: MachineContext, brew: str, services: Sequence[str], before: dict[str, str | None],
    prefix: Path, actions: list[str], warnings: list[str],
) -> None:
    for formula in services:
        if formula in EXTERNALLY_RESTARTED_SERVICES:
            continue
        short = formula.rsplit("/", 1)[-1]
        old = before.get(formula)
        new = cellar_version(prefix, formula)
        if old is None or new is None or old == new:
            continue
        actions.append(f"brew services restart {short} ({old} -> {new})")
        if ctx.dry_run:
            continue
        result = ctx.runner([brew, "services", "restart", short], capture=True, timeout=120)
        if not succeeded(result):
            warnings.append(f"brew services restart {short} failed: {describe_failure(result)}")


def _is_offline(profile: Any, offline: bool | None) -> bool:
    if offline is not None:
        return offline
    if getattr(profile, "offline", False):
        return True
    return os.environ.get("MACTRL_OFFLINE") == "1"


def _upgrade_protecting_running_cellar(
    ctx: MachineContext,
    brew: str,
    protected: Sequence[str],
    actions: list[str],
    warnings: list[str],
) -> None:
    """Upgrade outdated Homebrew packages without upgrading formulae hosting the running process."""
    protected_set = set(protected)
    if not protected_set:
        _step(ctx, [brew, "upgrade"], actions)
        return
    if ctx.dry_run:
        actions.append(f"defer brew upgrade for running Cellar formula(e): {', '.join(protected)}")
        warnings.append(
            f"deferred self-upgrade of running Cellar formula(e): {', '.join(protected)}; "
            f"upgrade them separately after sync"
        )
        return
    outdated = _query_brew_lines(ctx, [brew, "outdated", "--formula", "--quiet"])
    if outdated is None:
        warnings.append(
            f"deferred brew upgrade (could not query outdated formulae while running from Cellar: "
            f"{', '.join(protected)})"
        )
        actions.append(f"defer brew upgrade (running from Cellar: {', '.join(protected)})")
        return
    skipped = [f for f in outdated if f.rsplit("/", 1)[-1] in protected_set]
    safe_formulae = [f for f in outdated if f.rsplit("/", 1)[-1] not in protected_set]
    if not skipped:
        _step(ctx, [brew, "upgrade"], actions)
        return
    warnings.append(
        f"deferred self-upgrade of running Cellar formula(e): {', '.join(skipped)}; "
        f"run `brew upgrade {' '.join(skipped)}` after sync"
    )
    actions.append(f"defer brew upgrade {' '.join(skipped)} (running Cellar)")
    if safe_formulae:
        upgrade_env = {**os.environ, "HOMEBREW_NO_INSTALL_CLEANUP": "1"}
        _step(ctx, [brew, "upgrade", "--formula", *safe_formulae], actions, env=upgrade_env)
    _step(ctx, [brew, "upgrade", "--cask"], actions)


def run_upgrade_phase(
    profile: Any,
    *,
    dry_run: bool,
    runner: Runner | None = None,
    prefix: Path | None = None,
    offline: bool | None = None,
) -> PhaseResult:
    """brew update, bundle install --no-upgrade, bundle cleanup --force (user leaves U plugins),
    brew upgrade, then restart any `restart_service` formulae whose Cellar version changed."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    offline_mode = _is_offline(profile, offline)
    actions: list[str] = []
    warnings: list[str] = []
    try:
        resolved_plugins = resolve_profile_plugins(profile)
        uncached = [item.name for item in resolved_plugins.plugins if item.status == "uncached"]
        if uncached:
            raise BrewError(
                f"Active plugin(s) are not cached yet ({', '.join(uncached)}); "
                "run `mactrl sync --only plugins-fetch` (or `mactrl plugin update`) first so "
                "Homebrew cleanup cannot strip plugin-owned packages."
            )
        plugin_requires = resolved_plugins.requires
        brew = ensure_brew(ctx, actions)
        if brew is None:
            return _result("brew-upgrade", actions, changed=True, message="Homebrew is not installed.")
        if offline_mode:
            warnings.append("offline mode: skipped `brew update` and remote `brew upgrade`")
            actions.append("skip brew update (offline mode)")
            return _result("brew-upgrade", actions, changed=False, message="Offline mode: skipped Homebrew network update.",
                           warnings=warnings)
        _step(ctx, [brew, "update"], actions)
        self_pins = detect_self_homebrew_pin()
        running_cellar = detect_running_cellar_formulae()
        loaded = load_homebrew(ctx)
        if loaded is None:
            # No declaration yet: capture only true leaves (never transitive dependencies).
            more, warnings = sync_declaration(ctx, brew, plugin_requires=plugin_requires)
            actions.extend(more)
            loaded = load_homebrew(ctx) if not dry_run else None
            effective = merge_brew_declaration(
                loaded[0] if loaded else None, plugin_requires, profile=profile, self_pins=self_pins
            )
        else:
            effective = merge_brew_declaration(loaded[0], plugin_requires, profile=profile, self_pins=self_pins)
            _bundle(ctx, brew, effective, actions)
        skip_restarts = EXTERNALLY_RESTARTED_SERVICES | set(effective.externally_restarted)
        restart_list = [f for f in effective.restart_service if f not in skip_restarts]
        resolved_prefix = (prefix or brew_prefix(ctx.runner)) if restart_list else None
        before = {formula: cellar_version(resolved_prefix, formula) for formula in restart_list} if resolved_prefix else {}
        _upgrade_protecting_running_cellar(ctx, brew, running_cellar, actions, warnings)
        if resolved_prefix is not None:
            _restart_upgraded_services(ctx, brew, restart_list, before, resolved_prefix, actions, warnings)
    except (BrewError, ManifestError, MachineConfigError, ValueError) as exc:
        return _failed("brew-upgrade", actions, str(exc), warnings)
    return _result("brew-upgrade", actions, changed=True, warnings=warnings)


def run_cleanup_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None) -> PhaseResult:
    """brew autoremove, then cleanup -s --prune=all (deferred when running from a Homebrew Cellar)."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    actions: list[str] = []
    warnings: list[str] = []
    brew = find_brew()
    if brew is None:
        return _failed("brew-cleanup", actions, "Homebrew is not installed.")
    running_cellar = detect_running_cellar_formulae()
    try:
        _step(ctx, [brew, "autoremove"], actions)
        if running_cellar:
            note = (
                f"deferred `brew cleanup -s --prune=all` while running from Homebrew Cellar "
                f"({', '.join(running_cellar)}); run `brew cleanup` outside sync"
            )
            warnings.append(note)
            actions.append(f"defer brew cleanup (running Cellar: {', '.join(running_cellar)})")
        else:
            _step(ctx, [brew, "cleanup", "-s", "--prune=all"], actions)
    except BrewError as exc:
        return _failed("brew-cleanup", actions, str(exc), warnings)
    return _result("brew-cleanup", actions, changed=True, warnings=warnings)


def _capture_runner(ctx: MachineContext):
    def run(argv: Sequence[str]):
        return ctx.runner(list(argv), capture=True, timeout=120)
    return run


def run_unquarantine_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
                           caskroom: Path | None = None) -> PhaseResult:
    """Strip com.apple.quarantine from every cask version dir and its linked targets."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    if caskroom is None:
        if find_brew() is None:
            return _result("unquarantine", [], changed=False, message="Homebrew is not installed.")
        caskroom = brew_prefix(ctx.runner) / "Caskroom"
    run = _capture_runner(ctx)
    actions: list[str] = []
    failures: list[str] = []
    for target in cask_quarantine_targets(caskroom):
        if dry_run:
            if has_quarantine(target, runner=run):
                actions.append(f"strip quarantine from {target}")
            continue
        outcome = strip_quarantine(target, runner=run)
        if outcome.status == "stripped":
            actions.append(f"stripped quarantine from {target}")
        elif outcome.status == "failed":
            failures.append(f"{target}: {outcome.detail}")
    if failures:
        return _failed("unquarantine", actions, f"{len(failures)} target(s) kept quarantine.", failures)
    return _result("unquarantine", actions, changed=True)


def _cask_installers(data: Any) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for cask in data.get("casks", []) if isinstance(data, dict) else []:
        version = cask.get("installed") if isinstance(cask, dict) else None
        token = cask.get("token") if isinstance(cask, dict) else None
        if not isinstance(version, str) or not version or not isinstance(token, str):
            continue
        for artifact in cask.get("artifacts", []):
            if not isinstance(artifact, dict) or "pkg" not in artifact:
                continue
            for entry in artifact["pkg"]:
                relative = entry[0] if isinstance(entry, list) and entry else entry
                if isinstance(relative, str) and relative:
                    found.append((token, version, relative))
    return found


def _contained(relative: str, token: str, version: str) -> bool:
    parts = Path(relative).parts
    return (not relative.startswith("/") and ".." not in parts
            and "/" not in token and "/" not in version and token not in ("", ".", ".."))


def run_prune_installers_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
                               caskroom: Path | None = None) -> PhaseResult:
    """Delete the pkg artifacts that installed casks declare, only inside their version dirs."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    brew = find_brew()
    if brew is None:
        return _result("prune-cask-installers", [], changed=False, message="Homebrew is not installed.")
    caskroom = caskroom or brew_prefix(ctx.runner) / "Caskroom"
    if not caskroom.is_dir():
        return _result("prune-cask-installers", [], changed=False)
    result = ctx.runner([brew, "info", "--cask", "--installed", "--json=v2"], capture=True, timeout=300)
    if not succeeded(result):
        return _failed("prune-cask-installers", [], describe_failure(result))
    try:
        entries = _cask_installers(json.loads(result.stdout))
    except ValueError:
        return _failed("prune-cask-installers", [], "Could not parse brew info output; nothing was deleted.")
    actions: list[str] = []
    failures: list[str] = []
    freed = 0
    for token, version, relative in entries:
        if not _contained(relative, token, version):
            continue
        target = caskroom / token / version / relative
        if not target.is_file() or target.is_symlink():
            continue
        size = target.stat().st_size
        actions.append(f"delete installer {token}/{version}/{relative}")
        if dry_run:
            continue
        try:
            target.unlink()
            freed += size
        except OSError as exc:
            failures.append(f"{target}: {exc.strerror}")
    if failures:
        return _failed("prune-cask-installers", actions, f"{len(failures)} installer(s) not deleted.", failures)
    message = f"Freed {freed / 1e9:.2f} GB." if freed else ""
    return _result("prune-cask-installers", actions, changed=True, message=message)


def _dbus_program(plist: Path) -> str:
    data = read_plist_dict(plist)
    if data is None:
        return ""
    arguments = data.get("ProgramArguments") or []
    program = data.get("Program") or (arguments[0] if arguments else "")
    return program if isinstance(program, str) else ""


def _dead_dbus(program: str) -> bool:
    return Path(program).name == "dbus-daemon" and not os.access(program, os.X_OK)


def run_prune_dbus_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
                         uid: int | None = None) -> PhaseResult:
    """Remove the session-bus LaunchAgent only when its dbus-daemon executable is gone."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    domain = f"gui/{os.getuid() if uid is None else uid}/{DBUS_LABEL}"
    plist = ctx.home / "Library" / "LaunchAgents" / f"{DBUS_LABEL}.plist"
    actions: list[str] = []
    if plist.is_file():
        program = _dbus_program(plist)
        if not program:
            return _failed("prune-stale-dbus-agent", [], f"Cannot read Program from {plist}; skipped.")
        if not _dead_dbus(program):
            return _result("prune-stale-dbus-agent", [], changed=False)
        actions += [f"launchctl bootout {domain}", f"launchctl unsetenv {DBUS_SOCKET_VAR}", f"remove {plist}"]
        if not dry_run:
            # bootout closes the socket so shells that inherited the variable fail fast.
            ctx.runner([LAUNCHCTL, "bootout", domain], capture=True, timeout=30)
            ctx.runner([LAUNCHCTL, "unsetenv", DBUS_SOCKET_VAR], capture=True, timeout=30)
            plist.unlink(missing_ok=True)
        return _result("prune-stale-dbus-agent", actions, changed=True, message=f"Removed stale agent for {program}.")
    socket = ctx.runner([LAUNCHCTL, "getenv", DBUS_SOCKET_VAR], capture=True, timeout=30)
    if not succeeded(socket) or not socket.stdout.strip():
        return _result("prune-stale-dbus-agent", [], changed=False)
    printed = ctx.runner([LAUNCHCTL, "print", domain], capture=True, timeout=30)
    match = re.search(r"^\s*program\s*=\s*(\S.*)$", printed.stdout.decode("utf-8", errors="replace"), re.M)
    if not succeeded(printed) or match is None or not _dead_dbus(match[1].strip()):
        return _result("prune-stale-dbus-agent", [], changed=False)
    actions += [f"launchctl bootout {domain}", f"launchctl unsetenv {DBUS_SOCKET_VAR}"]
    if not dry_run:
        ctx.runner([LAUNCHCTL, "bootout", domain], capture=True, timeout=30)
        ctx.runner([LAUNCHCTL, "unsetenv", DBUS_SOCKET_VAR], capture=True, timeout=30)
    return _result("prune-stale-dbus-agent", actions, changed=True, message="Unloaded a stale session bus.")


def exit_status(result: Any) -> int:
    """Shell-style exit status: the child's code, 128+N when killed by signal N, 124 on timeout."""
    if result.timed_out:
        return 124
    if result.returncode is None:
        return 1
    return 128 - result.returncode if result.returncode < 0 else result.returncode


def _lookup_canonical(target: str, installed: Sequence[str], *, normalizer) -> str | None:
    norm_target = normalizer(target)
    short_target = norm_target.rsplit("/", 1)[-1]
    by_full = {normalizer(item): normalizer(item) for item in installed}
    if norm_target in by_full:
        return by_full[norm_target]
    short_matches = [norm for norm in by_full.values() if norm.rsplit("/", 1)[-1] == short_target]
    if len(short_matches) == 1:
        return short_matches[0]
    return None


def _matches_target(existing: str, target: str, *, normalizer) -> bool:
    norm_existing = normalizer(existing)
    norm_target = normalizer(target)
    if norm_existing == norm_target:
        return True
    if "/" not in norm_target and norm_existing.rsplit("/", 1)[-1] == norm_target:
        return True
    return False


def _apply_leaf_mutation(
    declaration: HomebrewDeclaration,
    action: str,
    mode: str,
    targets: Sequence[str],
    *,
    installed_formulae: Sequence[str] = (),
    installed_casks: Sequence[str] = (),
) -> HomebrewDeclaration:
    taps = list(declaration.taps)
    formulae = list(declaration.formulae)
    casks = list(declaration.casks)
    trusted = list(declaration.trusted)
    restart_service = list(declaration.restart_service)
    externally_restarted = list(declaration.externally_restarted)
    extra_lines = list(declaration.extra_lines)

    if action == "tap":
        for raw in targets:
            norm = normalize_brew_tap(raw)
            if norm not in _CORE_TAPS and norm not in taps:
                taps.append(norm)
    elif action == "untap":
        removed_taps = {normalize_brew_tap(raw) for raw in targets}
        taps = [item for item in taps if normalize_brew_tap(item) not in removed_taps]
        trusted = [item for item in trusted if normalize_brew_tap(item) not in removed_taps]
    elif action == "install":
        formula_norms = {normalize_brew_formula(item) for item in formulae}
        cask_norms = {normalize_brew_cask(item) for item in casks}
        for raw in targets:
            if mode == "cask":
                canon = _lookup_canonical(raw, installed_casks, normalizer=normalize_brew_cask) or normalize_brew_cask(raw)
                if canon not in cask_norms:
                    casks.append(canon)
                    cask_norms.add(canon)
            elif mode == "formula":
                canon = (
                    _lookup_canonical(raw, installed_formulae, normalizer=normalize_brew_formula)
                    or normalize_brew_formula(raw)
                )
                if canon not in formula_norms:
                    formulae.append(canon)
                    formula_norms.add(canon)
            else:
                matched_formula = _lookup_canonical(raw, installed_formulae, normalizer=normalize_brew_formula)
                matched_cask = _lookup_canonical(raw, installed_casks, normalizer=normalize_brew_cask)
                if matched_formula is not None:
                    if matched_formula not in formula_norms:
                        formulae.append(matched_formula)
                        formula_norms.add(matched_formula)
                elif matched_cask is not None:
                    if matched_cask not in cask_norms:
                        casks.append(matched_cask)
                        cask_norms.add(matched_cask)
                else:
                    fallback = normalize_brew_formula(raw)
                    if fallback not in formula_norms:
                        formulae.append(fallback)
                        formula_norms.add(fallback)
    elif action == "uninstall":
        if mode in ("auto", "formula"):
            formulae = [
                item for item in formulae
                if not any(_matches_target(item, raw, normalizer=normalize_brew_formula) for raw in targets)
            ]
        if mode in ("auto", "cask"):
            casks = [
                item for item in casks
                if not any(_matches_target(item, raw, normalizer=normalize_brew_cask) for raw in targets)
            ]
        extra_lines = [
            line for line in extra_lines
            if not (
                (m := _VERBATIM.fullmatch(line)) is not None
                and (
                    (m[1] == "brew" and mode in ("auto", "formula")
                     and any(_matches_target(m[2], raw, normalizer=normalize_brew_formula) for raw in targets))
                    or (m[1] == "cask" and mode in ("auto", "cask")
                        and any(_matches_target(m[2], raw, normalizer=normalize_brew_cask) for raw in targets))
                )
            )
        ]
        declared = {*taps, *formulae, *casks}
        formula_set = set(formulae)
        trusted = [item for item in trusted if item in declared]
        restart_service = [item for item in restart_service if item in formula_set]
        if mode in ("auto", "formula"):
            externally_restarted = [
                item for item in externally_restarted
                if not any(_matches_target(item, raw, normalizer=normalize_brew_formula) for raw in targets)
            ]

    try:
        return HomebrewDeclaration(
            taps=taps,
            formulae=formulae,
            restart_service=restart_service,
            externally_restarted=externally_restarted,
            casks=casks,
            vscode=list(declaration.vscode),
            trusted=trusted,
            extra_lines=extra_lines,
        )
    except ValueError as exc:
        raise BrewError(f"Leaf declaration update produced an invalid Homebrew declaration: {exc}") from None


def register(profile: Any, action: str, operands: Sequence[str], *, runner: Runner | None = None) -> int:
    """`brew install|uninstall|tap|untap ...`, then record ONLY the explicit leaf operands in `homebrew.toml`.

    Never invokes `brew bundle dump`, so transitive formula dependencies and plugin-contributed
    dependencies never pollute the user's leaf declaration.
    """
    if action not in ("install", "uninstall", "tap", "untap"):
        raise ValueError(f"Unsupported registration action {action!r}.")
    ctx = machine_context(profile, runner=runner)
    brew = _require_brew(ctx)
    result = ctx.runner([brew, action, *operands], capture=False)
    if not succeeded(result):
        return exit_status(result)
    mode, targets = parse_brew_operands(action, operands)
    if not targets:
        return 0
    path = declaration_path(ctx)
    try:
        loaded = load_homebrew(ctx)
    except ManifestError as exc:
        raise BrewError(f"Cannot read {path}; it stays unchanged: {exc}") from None
    current = loaded[0] if loaded is not None else HomebrewDeclaration()
    expected_rev = loaded[1] if loaded is not None else ""

    installed_formulae: list[str] = []
    installed_casks: list[str] = []
    if action == "install":
        if mode in ("auto", "formula"):
            installed_formulae = _query_brew_lines(ctx, [brew, "list", "--formula", "--full-name", "-1"]) or []
        if mode in ("auto", "cask"):
            installed_casks = _query_brew_lines(ctx, [brew, "list", "--cask", "--full-name", "-1"]) or []

    updated = _apply_leaf_mutation(
        current,
        action,
        mode,
        targets,
        installed_formulae=installed_formulae,
        installed_casks=installed_casks,
    )
    save_declaration(path, updated, HomebrewDeclaration, expected_rev=expected_rev)
    if action in ("uninstall", "untap"):
        _warn_plugin_owned_removal(profile, action, mode, targets)
    return 0


def _warn_plugin_owned_removal(profile: Any, action: str, mode: str, targets: Sequence[str]) -> None:
    try:
        resolved = resolve_profile_plugins(profile)
    except (OSError, ValueError):
        return
    sources = resolved.sources_by_item
    groups: list[tuple[str, Any]] = []
    if action == "untap":
        groups.append(("brew/tap", normalize_brew_tap))
    else:
        if mode in ("auto", "formula"):
            groups.append(("brew/formula", normalize_brew_formula))
        if mode in ("auto", "cask"):
            groups.append(("brew/cask", normalize_brew_cask))
    for target in targets:
        for group, normalizer in groups:
            for item, owners in (sources.get(group) or {}).items():
                if _matches_target(item, target, normalizer=normalizer):
                    import typer

                    typer.echo(
                        f"warning: {item!r} is required by active plugin(s): {', '.join(owners)}; "
                        "the next `mactrl sync` will reinstall it unless those plugins/modules are disabled.",
                        err=True,
                    )


def sync_vscode(profile: Any, *, runner: Runner | None = None) -> int:
    """Record `code --list-extensions` into the declaration's vscode list (empty-list guard)."""
    ctx = machine_context(profile, runner=runner)
    code = shutil.which("code")
    if code is None:
        raise BrewError("VS Code CLI 'code' not found. In VS Code run "
                        "'Shell Command: Install \"code\" command in PATH'.")
    loaded = load_homebrew(ctx)
    if loaded is None:
        raise BrewError(f"Homebrew declaration not found: {declaration_path(ctx)}")
    declaration, revision = loaded
    result = ctx.runner([code, "--list-extensions"], capture=True, timeout=120)
    if not succeeded(result):
        raise BrewError(describe_failure(result))
    extensions = sorted({line.strip() for line in result.stdout.decode("utf-8", errors="replace").splitlines()
                         if line.strip()})
    if not extensions and declaration.vscode:
        raise BrewError(
            f"code --list-extensions printed nothing but the declaration lists {len(declaration.vscode)}; "
            "refusing to overwrite. To clear them, delete the vscode entries by hand first.")
    save_declaration(declaration_path(ctx), declaration.model_copy(update={"vscode": extensions}),
                     HomebrewDeclaration, expected_rev=revision)
    return len(extensions)


def passthrough(argv: Sequence[str], *, runner: Runner | None = None, profile: Any = None) -> int:
    """Run any other brew subcommand unchanged (installing Homebrew first if missing, as legacy did)."""
    if profile is not None:
        ctx = machine_context(profile, runner=runner)
    else:
        ctx = MachineContext(home=Path.home(), packages_dir=None, shell_dir=None,
                             state_dir=Path(tempfile.gettempdir()) / "mactrl" / "state",
                             cache_dir=Path(tempfile.gettempdir()) / "mactrl" / "cache",
                             runner=system_runner if runner is None else runner, dry_run=False)
    brew = _require_brew(ctx)
    return exit_status(ctx.runner([brew, *argv], capture=False))
