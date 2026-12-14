"""Orchestrator entry points: host check, tmux configuration, and the final stale-restart phase."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from mpcore.fs import read_plist_dict, write_file_locked
from mpcore.launchd import DEFAULT_DAEMON_DIR, LaunchdAdapter, ServiceSpec
from mpcore.paths import default_state_dir_str
from mpcore.process import ProcessResult, run_argv

from mphost.anchor_app import inspect_anchor_app, install_anchor_app, probe_full_disk_access
from mphost.anchors import (
    process_table,
    remove_retired_app,
    reset_full_disk_access,
    summarize_dependents,
    tmux_server_pid,
    tmux_tree_owner,
)
from mphost.rcfiles import strip_marker_blocks
from mphost.restart_stale import count_stale_matching, run_stale_restart, running_executable, stale_executable
from mphost.settings import HostSettings, TmuxAnchorSettings, expand, host_dir, resolve_path

RunnerFn = Callable[[Sequence[str]], ProcessResult]
# The packaged tmux.conf skips its watcher hook on sockets with this suffix.
_CFGCHECK_SUFFIX = "_mpcfgcheck"


class HostPhaseResult(BaseModel):
    """Structured phase outcome for the orchestrator summary."""

    model_config = ConfigDict(frozen=True)

    name: str
    ok: bool
    changed: bool = False
    notes: list[str] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    privileged_runbook: str = ""


def _settings_from(profile: Any, settings: HostSettings | None) -> HostSettings:
    if settings is not None:
        return settings
    return HostSettings.model_validate(getattr(profile, "host", None) or {})


def run_phase(
    profile: Any,
    *,
    dry_run: bool,
    settings: HostSettings | None = None,
    runner: RunnerFn = run_argv,
    adapter_factory: Callable[[Path], LaunchdAdapter] | None = None,
) -> HostPhaseResult:
    """Ensure the anchor app exists (never re-signed), probe its grant, and report tmux and keeper state."""
    host = _settings_from(profile, settings)
    notes: list[str] = []
    failures: list[str] = []
    changed = False
    status = inspect_anchor_app(host.anchor, runner=runner)
    if not status.exists:
        if dry_run:
            notes.append(f"would install {host.anchor.app} from {host.anchor.payload}")
        else:
            outcome = install_anchor_app(host.anchor, runner=runner)
            changed = outcome.changed
            notes.append(outcome.message)
            status = inspect_anchor_app(host.anchor, runner=runner)
    if status.exists and not status.signature_valid:
        failures.append(f"{host.anchor.app} has an invalid signature; rebuild it only deliberately (new grant needed)")
    if status.payload_matches is False:
        notes.append(f"{host.anchor.app} differs from the packaged payload and is intentionally kept (stable identity)")
    if status.usable and not dry_run:
        probe = probe_full_disk_access(host.anchor, adapter_factory=adapter_factory)
        (notes if probe.verdict == "granted" else failures).append(probe.detail)
    if host.tmux is not None:
        agents = (adapter_factory or (lambda directory: LaunchdAdapter(directory, runner=runner)))(
            expand(host.tmux.plist_dir)
        )
        labels = [host.tmux.label, *host.tmux.retired_labels]
        server = tmux_server_pid(host.tmux.tmux_bin, host.tmux.socket, runner)
        retired_pids = {label: agents.running_pid(label) for label in host.tmux.retired_labels}
        need_table = (
            server is not None
            or any(pid is not None for pid in retired_pids.values())
            or (not dry_run and any(expand(raw).is_dir() for raw in host.tmux.retired_apps))
        )
        table = process_table(runner) if need_table else {}
        owner = tmux_tree_owner(
            server,
            [agents.running_pid(host.tmux.label), *retired_pids.values()],
            table=table,
        )
        if owner.state == "anchored":
            notes.append(f"tmux -L {host.tmux.socket} is charged to anchor pid {owner.charged_pid}")
        elif owner.state == "unanchored":
            notes.append(f"tmux -L {host.tmux.socket} is charged to pid {owner.charged_pid} "
                         f"({owner.charged_name or '?'}), not to {host.tmux.label}; run the tmux migration")
        retired_live = False
        for label, pid in retired_pids.items():
            if pid is not None:
                retired_live = True
                summary = summarize_dependents(pid, table)
                notes.append(f"retired anchor {label} (pid {pid}) is kept for {summary.count} dependents")
        if not retired_live and not dry_run:
            applications = host.anchor.app.parent
            active_app = os.path.realpath(host.anchor.app)
            for raw_app in host.tmux.retired_apps:
                candidate = expand(raw_app)
                if candidate.is_dir() and os.path.realpath(candidate) != active_app:
                    outcome = remove_retired_app(
                        candidate,
                        keep=None,
                        applications_dir=applications,
                        table=table,
                        reset=lambda bid: reset_full_disk_access(bid, runner),
                    )
                    notes.append(f"retired app {candidate}: {outcome}")
                    if outcome.startswith("removed"):
                        changed = True
    return HostPhaseResult(name="host", ok=not failures, changed=changed, notes=notes, failures=failures)


def _discovered_prefix_agents(
    profile: Any,
    prefixes: Sequence[str],
    existing_labels: set[str],
) -> list[ServiceSpec]:
    """Scan ~/Library/LaunchAgents for extra plugin-managed LaunchAgents matching scan_prefixes."""
    clean_prefixes = tuple(prefix for prefix in prefixes if prefix)
    if not clean_prefixes:
        return []
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    if not agents_dir.is_dir():
        return []
    declared_labels = {spec.label for spec in getattr(profile, "services", []) or []}
    disabled_labels = declared_labels - existing_labels
    discovered: list[ServiceSpec] = []
    seen = set(existing_labels) | disabled_labels
    for plist_path in sorted(agents_dir.glob("*.plist")):
        if plist_path.is_symlink() or not plist_path.is_file():
            continue
        data = read_plist_dict(plist_path)
        if not isinstance(data, dict):
            continue
        label = data.get("Label")
        if not isinstance(label, str) or label in seen:
            continue
        if not label.startswith(clean_prefixes):
            continue
        raw_args = data.get("ProgramArguments")
        if isinstance(raw_args, list) and raw_args and all(isinstance(arg, str) and arg for arg in raw_args):
            program_args = list(raw_args)
        else:
            raw_program = data.get("Program")
            if not isinstance(raw_program, str) or not raw_program:
                continue
            program_args = [raw_program]
        program = data.get("Program")
        try:
            spec = ServiceSpec(
                label=label,
                program_arguments=program_args,
                program=program if isinstance(program, str) and program else None,
                domain="gui",
                run_at_load=bool(data.get("RunAtLoad", False)),
                keep_alive=data.get("KeepAlive", False),
                plist_dir=str(agents_dir),
            )
        except ValueError:
            continue
        seen.add(label)
        discovered.append(spec)
    return discovered


def run_stale_phase(
    profile: Any,
    *,
    dry_run: bool,
    settings: HostSettings | None = None,
    services: Sequence[ServiceSpec] | None = None,
    adapter_for: Callable[[ServiceSpec], LaunchdAdapter] | None = None,
    runner: RunnerFn | None = None,
) -> HostPhaseResult:
    """Restart (or with dry_run only list) services of enabled modules running replaced executables."""
    host = _settings_from(profile, settings)
    runner = runner or run_argv
    if services is not None:
        specs = list(services)
    else:
        specs = enabled_services(profile)
        specs.extend(_discovered_prefix_agents(profile, host.stale.scan_prefixes, {spec.label for spec in specs}))
    anchors = {str(host.anchor.executable)}
    if adapter_for is None:
        def adapter_for(spec: ServiceSpec) -> LaunchdAdapter:
            return LaunchdAdapter(
                plist_dir_for(profile, spec),
                runner=runner,
                anchor_executables=anchors,
                domain=spec.domain,
            )
    groups: dict[tuple[str, str], tuple[LaunchdAdapter, list[ServiceSpec]]] = {}
    for spec in specs:
        key = (spec.domain, spec.plist_dir or "")
        groups.setdefault(key, (adapter_for(spec), []))[1].append(spec)
    # A tmux server is recognised by its running image (manual_commands), not by its job label: the
    # launcher job's child is a safely restartable Python waiter until it execs the server.
    notes: list[str] = []
    failures: list[str] = []
    runbook: list[str] = []
    for adapter, group in groups.values():
        report = run_stale_restart(
            group,
            adapter=adapter,
            anchors=anchors,
            check_only=dry_run,
            manual_commands=host.stale.manual_commands,
            report_patterns=(),
            wait=host.stale.wait_seconds,
            runner=runner,
        )
        notes += [f"restarted {label}: pid {old} -> {new}" for label, old, new in report.restarted]
        notes += [f"needs restart: {i.label} (pid {i.pid} runs replaced {i.exe})" for i in report.pending]
        notes += [f"deferred: would kill caller ({i.label}, pid {i.pid} runs replaced {i.exe})" for i in report.deferred]
        notes += [f"{i.label}: tmux server pid {i.pid} runs replaced {i.exe}; restarting it would end every pane, "
                  "restart it when convenient" for i in report.manual]
        failures += [f"{i.label}: no fresh process replaced pid {i.pid} ({i.exe})" for i in report.failed]
        runbook += report.privileged
    stale = lambda pid: stale_executable(pid, lambda p: running_executable(p, runner))  # noqa: E731
    for pattern in host.stale.report_patterns:
        count = count_stale_matching(pattern, runner=runner, stale=stale)
        if count:
            notes.append(f"{count} processes matching {pattern!r} run replaced files")
    return HostPhaseResult(name="stale-restart", ok=not failures, changed=any("restarted" in n for n in notes),
                           notes=notes, failures=failures, privileged_runbook="\n".join(runbook))


def enabled_services(profile: Any) -> list[ServiceSpec]:
    """Declared services whose module gate is enabled (ungated services are always enabled)."""
    enabled = {None, *getattr(profile, "enabled_modules", ())}
    gates = getattr(profile, "service_modules", {}) or {}
    return [spec for spec in getattr(profile, "services", []) if gates.get(spec.label) in enabled]


def plist_dir_for(profile: Any, spec: ServiceSpec) -> Path:
    """Where the reconciler keeps a spec's plist: its plist_dir, else <state_dir>/launchd (daemons: /Library)."""
    if spec.plist_dir:
        return expand(spec.plist_dir) if spec.plist_dir.startswith("~/") else Path(spec.plist_dir)
    if spec.domain == "system":
        return Path(DEFAULT_DAEMON_DIR)
    return expand(str(getattr(profile, "state_dir", default_state_dir_str()))) / "launchd"


def _check_tmux_config(tmux_bin: str, config: Path, runner: RunnerFn) -> str | None:
    """Load the config into a disposable server; None when it loads silently, else the error output.

    tmux exits 0 even when `-f` hits errors, so the config is loaded with an explicit
    source-file whose exit code and output both count.
    """
    socket = f"mp{os.getpid()}{_CFGCHECK_SUFFIX}"
    base = [tmux_bin, "-L", socket]
    try:
        loaded = runner([*base, "-f", "/dev/null", "new-session", "-d", "sleep 30", ";", "source-file", str(config)])
        socket_path = runner([*base, "display-message", "-p", "#{socket_path}"]).stdout.decode().strip()
    finally:
        runner([*base, "kill-server"])
    if socket_path.endswith("/" + socket):
        Path(socket_path).unlink(missing_ok=True)
    output = (loaded.stdout + loaded.stderr).decode("utf-8", "replace").strip()
    if loaded.timed_out or loaded.returncode != 0 or output:
        return output or f"exit {loaded.returncode}"
    return None


def _candidate_source_roots(
    profile: Any,
    *,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> list[Path]:
    source_env = os.environ if env is None else env
    resolved_home = home if home is not None else Path(source_env.get("HOME") or Path.home())
    roots: list[Path] = []
    seen: set[Path] = set()

    def _expand_home(raw: str) -> Path:
        if raw.startswith("~/"):
            return resolved_home / raw[2:]
        return Path(raw)

    def _add(p: Path) -> None:
        try:
            resolved = p.expanduser().resolve()
        except OSError:
            return
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)

    raw_env = (source_env.get("MACTRL_SOURCE_DIR") or "").strip()
    if raw_env:
        _add(_expand_home(raw_env))
    if profile is not None:
        raw_profile_src = getattr(profile, "source_dir", None)
        if raw_profile_src and str(raw_profile_src).strip():
            _add(_expand_home(str(raw_profile_src)))
        raw_cache = getattr(profile, "cache_dir", None) or ""
        if raw_cache:
            cache_base = _expand_home(str(raw_cache))
            for sub in ("plugins", "source"):
                parent = cache_base / sub
                if parent.is_dir():
                    try:
                        for entry in sorted(parent.iterdir(), key=lambda p: p.name, reverse=True):
                            if entry.is_dir():
                                _add(entry)
                    except OSError:
                        pass
    from mpcore.paths import cache_dir as default_cache_dir

    cache_candidates = [default_cache_dir(env=source_env, home=resolved_home)]
    if home is not None:
        home_cache = default_cache_dir(env={}, home=resolved_home)
        if home_cache not in cache_candidates:
            cache_candidates.append(home_cache)
    for default_cache in cache_candidates:
        for sub in ("plugins", "source"):
            parent = default_cache / sub
            if parent.is_dir():
                try:
                    for entry in sorted(parent.iterdir(), key=lambda p: p.name, reverse=True):
                        if entry.is_dir():
                            _add(entry)
                except OSError:
                    pass
    try:
        dev_root = Path(__file__).resolve().parents[4]
        if (dev_root / "packages").is_dir():
            _add(dev_root)
    except IndexError:
        pass
    return roots


def _resolve_pkg_asset(
    module_name: str,
    relpath: str,
    *,
    profile: Any = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
    runner: RunnerFn | None = None,
) -> Path | None:
    """Resolve `pkg:<module>:<relpath>` via sys.path, monorepo/standalone plugin cache, or Layer-2 Python."""
    import importlib.util

    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ModuleNotFoundError, ValueError):
        spec = None
    if spec is not None and spec.origin:
        candidate = Path(spec.origin).resolve().parent / relpath
        if candidate.is_file():
            return candidate

    # Search source_dir / plugin checkouts (`packages/**/src/<module>/<relpath>` or `src/<module>/<relpath>`).
    for root in _candidate_source_roots(profile, env=env, home=home):
        packages_dir = root / "packages"
        if packages_dir.is_dir():
            for match in sorted(packages_dir.glob(f"**/src/{module_name}/{relpath}")):
                if match.is_file():
                    return match.resolve()
        for direct in (root / "src" / module_name / relpath, root / module_name / relpath):
            if direct.is_file():
                return direct.resolve()

    # Fallback: query Layer-2 managed Python (`~/.local/bin/python3`) when running inside Layer-1 Homebrew venv.
    source_env = os.environ if env is None else env
    resolved_home = home if home is not None else Path(source_env.get("HOME") or Path.home())
    layer2_python = resolved_home / ".local" / "bin" / "python3"
    if layer2_python.is_file() and os.access(layer2_python, os.X_OK):
        probe_code = (
            "import importlib.util, pathlib, sys; "
            "s = importlib.util.find_spec(sys.argv[1]); "
            "print(pathlib.Path(s.origin).resolve().parent / sys.argv[2] if s and s.origin else '')"
        )
        run = run_argv if runner is None else runner
        try:
            res = run([str(layer2_python), "-I", "-B", "-c", probe_code, module_name, relpath])
        except OSError:
            res = None
        if res is not None and not res.timed_out and res.returncode == 0:
            line = res.stdout.decode("utf-8", errors="replace").strip().splitlines()
            if line and line[-1]:
                candidate = Path(line[-1])
                if candidate.is_file():
                    return candidate.resolve()
    return None


def _discover_tmux_config_from_profile(
    profile: Any,
    tmux: TmuxAnchorSettings,
    *,
    home: Path | None = None,
    runner: RunnerFn | None = None,
) -> Path | None:
    """Inspect the profile's tmux LaunchAgent args (`-f <path>`, `--config=`, or `-m <pkg>...`) and plugin dirs for tmux.conf."""
    if profile is None:
        return None
    resolved_home = home if home is not None else Path.home()
    module_candidates: list[str] = []
    for spec in getattr(profile, "services", ()) or ():
        if getattr(spec, "label", None) != tmux.label:
            continue
        args = list(getattr(spec, "program_arguments", ()) or ())
        for idx, token in enumerate(args):
            if token == "-f" and idx + 1 < len(args):
                raw = args[idx + 1]
                candidate = (resolved_home / raw[2:]) if raw.startswith("~/") else Path(raw)
                if candidate.is_file():
                    return candidate
            elif token.startswith("--config="):
                raw = token.split("=", 1)[1]
                candidate = (resolved_home / raw[2:]) if raw.startswith("~/") else Path(raw)
                if candidate.is_file():
                    return candidate
            elif token == "-m" and idx + 1 < len(args):
                root_mod = args[idx + 1].split(".", 1)[0].strip()
                if root_mod and root_mod not in module_candidates:
                    module_candidates.append(root_mod)
    plugin_dirs = getattr(profile, "_resolved_plugin_dirs", None)
    if isinstance(plugin_dirs, dict):
        for pdir in plugin_dirs.values():
            base = Path(pdir)
            direct = base / "tmux.conf"
            if direct.is_file():
                return direct.resolve()
            src_dir = base / "src"
            if src_dir.is_dir():
                for match in sorted(src_dir.glob("*/assets/tmux.conf")):
                    if match.is_file():
                        return match.resolve()
    for mod in module_candidates:
        found = _resolve_pkg_asset(mod, "assets/tmux.conf", profile=profile, home=home, runner=runner)
        if found is not None:
            return found
    return None


def _resolve_tmux_config(
    profile: Any,
    tmux: TmuxAnchorSettings,
    config_path: Path | None,
    *,
    home: Path | None = None,
    runner: RunnerFn | None = None,
) -> Path | None:
    if config_path is not None:
        return config_path
    if tmux.config_path:
        raw = tmux.config_path
        if raw.startswith("pkg:"):
            # Explicit package-relative asset reference: pkg:<module>:<relpath> (fail-closed if unresolved).
            parts = raw.split(":", 2)
            if len(parts) != 3 or not parts[1] or not parts[2]:
                raise FileNotFoundError(
                    f"invalid package-relative tmux config_path: {raw!r} (expected pkg:<module>:<relpath>)"
                )
            found = _resolve_pkg_asset(parts[1], parts[2], profile=profile, home=home, runner=runner)
            if found is not None:
                return found
            raise FileNotFoundError(f"configured tmux.conf asset could not be resolved: {raw}")
        base = host_dir(profile)
        if base is not None:
            return resolve_path(raw, base)
        if home is not None and raw.startswith("~/"):
            return home / raw[2:]
        return expand(raw)
    return _discover_tmux_config_from_profile(profile, tmux, home=home, runner=runner)


def _strip_retired_tmux_rc(tmux: TmuxAnchorSettings, *, home: Path | None, dry_run: bool, notes: list[str]) -> tuple[bool, str | None]:
    rc = (home or Path.home()) / ".tmux.conf"
    if not tmux.retired_rc_markers or not rc.is_file():
        return False, None
    text = rc.read_text(encoding="utf-8")
    try:
        stripped = strip_marker_blocks(text, tmux.retired_rc_markers)
    except ValueError:
        return False, f"{rc} has an unterminated managed block; fix it by hand"
    if stripped == text:
        return False, None
    empty = not stripped.strip()
    notes.append(
        f"{'would remove' if dry_run else 'removed'} the retired stub from {rc}"
        + (" (file deleted: nothing else in it)" if empty else "")
    )
    if not dry_run:
        if empty:
            rc.unlink()
        else:
            write_file_locked(rc, stripped.encode("utf-8"), file_mode=rc.stat().st_mode & 0o777)
    return True, None


def run_tmux_phase(
    profile: Any,
    *,
    dry_run: bool,
    runner: RunnerFn | None = None,
    settings: HostSettings | None = None,
    config_path: Path | None = None,
    home: Path | None = None,
) -> HostPhaseResult:
    """Check that the configured tmux.conf loads, then strip retired stubs from ~/.tmux.conf.

    The dedicated server loads its config with `-f` only; the default tmux stays untouched,
    and a running server is never reloaded.
    """
    host = _settings_from(profile, settings)
    tmux = host.tmux or TmuxAnchorSettings()
    runner = runner or run_argv
    if not os.access(tmux.tmux_bin, os.X_OK):
        return HostPhaseResult(name="tmux", ok=False, failures=[f"{tmux.tmux_bin} is missing; declare brew:tmux"])
    try:
        config = _resolve_tmux_config(profile, tmux, config_path, home=home, runner=runner)
    except FileNotFoundError as exc:
        return HostPhaseResult(name="tmux", ok=False, failures=[str(exc)])
    notes: list[str] = []
    if config is None:
        notes.append("no tmux config_path configured (set host.tmux.config_path or pass config_path)")
        changed, rc_err = _strip_retired_tmux_rc(tmux, home=home, dry_run=dry_run, notes=notes)
        if rc_err is not None:
            return HostPhaseResult(name="tmux", ok=False, notes=notes, failures=[rc_err])
        return HostPhaseResult(name="tmux", ok=True, changed=changed, notes=notes)
    if not config.is_file():
        return HostPhaseResult(name="tmux", ok=False, failures=[f"configured tmux.conf does not exist: {config}"])
    problem = _check_tmux_config(tmux.tmux_bin, config, runner)
    if problem is not None:
        return HostPhaseResult(name="tmux", ok=False, failures=[f"{config} does not load: {problem}"])
    notes.append(f"{config} loads cleanly")
    changed, rc_err = _strip_retired_tmux_rc(tmux, home=home, dry_run=dry_run, notes=notes)
    if rc_err is not None:
        return HostPhaseResult(name="tmux", ok=False, notes=notes, failures=[rc_err])
    notes.append(f"a running server is not reloaded; apply now with: {tmux.tmux_bin} -L {tmux.socket} source-file {config}")
    return HostPhaseResult(name="tmux", ok=True, changed=changed, notes=notes)
