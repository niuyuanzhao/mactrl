"""``mactrl workspace <verb>``: workspace maintenance verbs over the declared service.

The workspace LaunchAgent is the profile service whose arguments run ``claude-workspace`` or
``-m mpworkspace``. Its flags (port, password file, serve offset) are read from that declaration,
so this module holds no second copy of them. Restarts go through ``LaunchdAdapter.restart``: an
anchored job gets SIGHUP (only the Python child restarts), never ``kickstart -k``.

Verbs: (none) password check + serve map + status, ``passwd`` (then SIGHUP restart), ``status``,
``restart``, ``serve``, ``vendor``, ``uninstall`` (password file kept), ``test`` (the workspace and
web suites of a platform source checkout), ``codeserver``, ``ios-voice``; ``lean`` and ``reload``
report where those jobs live now.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import os
from pathlib import Path
import shutil
import socket
import sys
from types import SimpleNamespace
from typing import Any, TextIO
from urllib.parse import urlsplit

from mpcore.launchd import LaunchdAdapter, ServiceSpec
from mpcore.paths import cache_dir as _core_cache_dir, state_dir as _core_state_dir
from mpcore.plugin_manifest import load_service_profile_bundle
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction
from mpworkspace.admin_cli import run_passwd
from mpworkspace.proxy.settings import SubPortProxySpec, all_subport_specs
from mpworkspace.serve_map import DEFAULT_SERVE_OFFSET, apply_serve_map, compute_serve_map, resolve_tailscale_bin
from mpworkspace.web_apps import WebAppsRegistry, resolve_web_apps_path

# Launchctl and tailscale calls pass argv only; test calls add run_argv keyword arguments.
RunnerFn = Callable[..., ProcessResult]
_DEFAULT_PLIST_DIR = "~/Library/LaunchAgents"
_ANCHOR_SEPARATOR = "--"
_MOVED = {
    "lean": "Lean and Mathlib are managed with the other math engines: run `mactrl run compute lean sync` instead.",
    "reload": "Replacing the TCC anchor is a host operation: run `mactrl host` (tmux migration) instead.",
}
_SUITE_TIMEOUT = 3600.0
_IOS_VOICE_TIMEOUT = 3600.0
_OUTPUT_LIMIT = 8 * 1024 * 1024
_OUTPUT_TAIL = 4000
_IOS_VOICE_SCRIPT_NAME = "build-ios-voice.sh"
_IOS_VOICE_SCRIPT_ENV = "MPWORKSPACE_IOS_VOICE_SCRIPT"
_PACKAGED_SOURCES = {"claude-workspace": "mpworkspace"}


def _load_profile_lite(profile_path: str | Path | None = None) -> SimpleNamespace | None:
    """Load a standalone profile (services, dirs, machine, host, v2 plugins) without ``mpcli``."""
    raw = str(profile_path).strip() if profile_path is not None else ""
    bundle = load_service_profile_bundle(
        raw or None,
        env=os.environ,
        packaged_sources=_PACKAGED_SOURCES,
        strict=True,
    )
    if bundle is None:
        return None
    return SimpleNamespace(
        profile_path=bundle.profile_path,
        state_dir=bundle.state_dir or str(_core_state_dir()),
        cache_dir=bundle.cache_dir or str(_core_cache_dir()),
        config_dir=bundle.config_dir,
        anchor_executable=bundle.anchor_executable,
        services=list(bundle.services),
        enabled_modules=list(bundle.enabled_modules),
        service_modules=dict(bundle.service_modules),
        service_retired_labels=dict(bundle.service_retired_labels),
        plugins_vars=dict(bundle.plugins_vars),
        machine=bundle.machine,
        host=bundle.host,
    )


def workspace_service(profile: Any) -> ServiceSpec:
    """Return the single declared service that runs ``claude-workspace`` or ``python -m mpworkspace``."""
    matches = [spec for spec in getattr(profile, "services", [])
               if _workspace_arg_start(spec.program_arguments) is not None]
    if len(matches) != 1:
        raise LookupError(f"Expected exactly one workspace service in the profile, found {len(matches)}.")
    return matches[0]


def _workspace_arg_start(args: Sequence[str]) -> int | None:
    for i, arg in enumerate(args):
        if i + 1 < len(args) and arg == "-m" and args[i + 1] == "mpworkspace":
            return i + 2
        if Path(arg).name == "claude-workspace":
            return i + 1
    return None


def service_flag(spec: ServiceSpec, name: str) -> str | None:
    """Return the value of ``--name=value`` or ``--name value`` in the workspace arguments."""
    args = spec.program_arguments
    start = _workspace_arg_start(args) or 0
    for index in range(start, len(args)):
        arg = args[index]
        if arg.startswith(f"--{name}="):
            return arg.split("=", 1)[1]
        if arg == f"--{name}" and index + 1 < len(args):
            return args[index + 1]
    return None


def _adapter(spec: ServiceSpec, runner: RunnerFn | None) -> LaunchdAdapter:
    anchors = {spec.program_arguments[0]} if _ANCHOR_SEPARATOR in spec.program_arguments[1:] else set()
    plist_dir = Path(os.path.expanduser(spec.plist_dir or _DEFAULT_PLIST_DIR))
    return LaunchdAdapter(plist_dir, runner=runner, managed_labels=[spec.label], anchor_executables=anchors,
                          domain=spec.domain)


def _listening(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _restart(spec: ServiceSpec, runner: RunnerFn | None, out: TextIO) -> int:
    adapter = _adapter(spec, runner)
    if not adapter.is_loaded(spec.label):
        out.write(f"{spec.label} is not loaded; run `mactrl install` to load the LaunchAgent.\n")
        return 1
    method = adapter.restart(spec.label)
    out.write(f"{spec.label}: restarted via {method}.\n")
    return 0


def _service_proxies(spec: ServiceSpec, port: int, serve_offset: int) -> tuple[SubPortProxySpec, ...]:
    if "--enable-proxies" not in spec.program_arguments:
        return ()
    path = resolve_web_apps_path(service_flag(spec, "web-apps-file"), service_flag(spec, "bundle-settings"))
    registry = WebAppsRegistry(path, base_port=port, serve_offset=serve_offset)
    return all_subport_specs(registry.to_subport_specs(port))


def _status(spec: ServiceSpec, runner: RunnerFn | None, out: TextIO, probe: Callable[[int], bool]) -> int:
    adapter = _adapter(spec, runner)
    plist = Path(os.path.expanduser(spec.plist_dir or _DEFAULT_PLIST_DIR)) / f"{spec.label}.plist"
    password = service_flag(spec, "password-file")
    out.write(f"label        : {spec.label}\n")
    out.write(f"plist        : {'installed' if plist.exists() else 'not installed'}\n")
    pid = adapter.running_pid(spec.label)
    loaded = pid is not None or adapter.is_loaded(spec.label)
    out.write(f"launchd      : {'running pid ' + str(pid) if pid else ('loaded' if loaded else 'not loaded')}\n")
    out.write("password     : " + ("not configured" if password is None else
                                   ("set" if Path(os.path.expanduser(password)).exists() else "missing")) + "\n")
    port_text = service_flag(spec, "port")
    if port_text is None or not port_text.isdigit():
        out.write("port         : not declared\n")
        return 0
    port = int(port_text)
    offset_text = service_flag(spec, "serve-offset")
    offset = int(offset_text) if offset_text and offset_text.isdigit() else DEFAULT_SERVE_OFFSET
    out.write(f"local        : {'yes' if probe(port) else 'no'}  http://127.0.0.1:{port}/\n")
    if offset:
        out.write(f"serve entry  : {'yes' if probe(port + offset) else 'no'}  127.0.0.1:{port + offset}\n")
    try:
        proxies = _service_proxies(spec, port, offset)
    except ValueError as exc:
        out.write(f"Invalid WebApp declarations: {exc}\n")
        return 1
    for proxy in proxies:
        proxy_port = port + proxy.port_offset
        upstream = urlsplit(proxy.upstream_url)
        upstream_port = upstream.port or (443 if upstream.scheme == "https" else 80)
        if not probe(proxy_port):
            state = f"no (proxy port :{proxy_port} not listening)"
        elif not probe(upstream_port):
            state = "proxy up, login helper idle" if proxy.transient else f"proxy up, upstream :{upstream_port} down"
        else:
            state = f"yes  :{proxy_port} -> :{upstream_port}"
        out.write(f"{proxy.name:<13}: {state}\n")
    return 0


def _serve(spec: ServiceSpec, argv: Sequence[str], runner: RunnerFn | None, out: TextIO) -> int:
    port_text = service_flag(spec, "port")
    if port_text is None or not port_text.isdigit():
        out.write("The workspace service declares no --port; nothing to map.\n")
        return 1
    offset_text = service_flag(spec, "serve-offset")
    offset = int(offset_text) if offset_text and offset_text.isdigit() else DEFAULT_SERVE_OFFSET
    if offset == 0:
        out.write("The serve entrance is disabled (--serve-offset 0); nothing to map.\n")
        return 1
    try:
        proxies = _service_proxies(spec, int(port_text), offset)
        mappings = compute_serve_map(int(port_text), proxies, serve_offset=offset)
    except ValueError as exc:
        out.write(f"Cannot apply the serve map: {exc}\n")
        return 1
    tailscale = resolve_tailscale_bin(argv[0] if argv else None)
    if tailscale is None:
        out.write("tailscale CLI not found; phones cannot use HTTPS until the serve map is applied.\n")
        return 1
    failed = [m for m, ok, detail in apply_serve_map(mappings, tailscale, runner=runner) if not ok]
    for mapping in failed:
        out.write(f"tailscale serve failed for {mapping.name} ({mapping.public_port} -> {mapping.local_port}).\n")
    out.write(f"tailscale serve: {len(mappings) - len(failed)}/{len(mappings)} HTTPS mappings in place.\n")
    return 0 if not failed else 1


def _vendor(argv: Sequence[str], runner: RunnerFn | None, out: TextIO) -> int:
    script = Path(argv[0]) if argv and argv[0].endswith(".mjs") else None
    if script is None or not script.is_file():
        out.write("Usage: mactrl workspace vendor <path/to/sync-web-vendor.mjs> [args...]\n")
        return 2
    node = shutil.which("node")
    if node is None:
        out.write("node is not installed; run `mactrl sync-node` first.\n")
        return 1
    result = (runner or (lambda a: run_argv(a, timeout=600.0)))([node, str(script), *argv[1:]])
    out.write(result.stdout.decode("utf-8", "replace"))
    return 0 if (not result.timed_out and result.returncode == 0) else 1


def _uninstall(spec: ServiceSpec, runner: RunnerFn | None, out: TextIO) -> int:
    _adapter(spec, runner).apply_action(PlanAction(op="remove", id=spec.label, reason="mactrl workspace uninstall"))
    password = service_flag(spec, "password-file")
    kept = f" (password file kept at {password})" if password else ""
    out.write(f"{spec.label} uninstalled{kept}.\n")
    return 0


def _run_logged(runner: RunnerFn, argv: Sequence[str], *, cwd: Path | None, timeout: float, out: TextIO,
                show_tail: bool) -> str | None:
    """Run argv; print the output tail on failure (always when show_tail); return the failure reason or None."""
    try:
        result = runner(list(argv), timeout=timeout, cwd=cwd, max_output_bytes=_OUTPUT_LIMIT)
    except OSError as exc:
        return f"could not start: {exc}"
    failed = result.timed_out or result.returncode != 0
    text = (result.stdout + result.stderr).decode("utf-8", "replace").strip()
    if text and (failed or show_tail):
        out.write(text[-_OUTPUT_TAIL:] + "\n")
    if result.timed_out:
        return f"timed out after {timeout:.0f}s"
    return f"exit {result.returncode}" if failed else None


def run_regression_suites(
    argv: Sequence[str],
    *,
    runner: RunnerFn | None = None,
    out: TextIO | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> int:
    """Run the workspace pytest suite and the web node suites of a platform checkout; every suite always runs."""
    stream = out if out is not None else sys.stdout
    proc = runner or run_argv
    usage = "Usage: mactrl workspace test --source <platform checkout directory> [--python <interpreter>]\n"
    if any(token in _HELP_FLAGS for token in argv):
        stream.write(usage)
        return 0
    parser = argparse.ArgumentParser(prog="mactrl workspace test", add_help=False, allow_abbrev=False,
                                     exit_on_error=False)
    parser.add_argument("--source")
    parser.add_argument("--python")
    try:
        options, extra = parser.parse_known_args(list(argv))
    except argparse.ArgumentError:
        options, extra = None, []
    if options is None or extra or not options.source:
        stream.write(usage)
        return 2
    source = Path(os.path.expanduser(options.source)).resolve()
    web_tests = sorted(source.glob("packages/web/tests/*.test.mjs"))
    if not (source / "packages" / "workspace" / "tests").is_dir() or not web_tests:
        stream.write(f"{source} is not a platform source checkout "
                     "(needs packages/workspace/tests and packages/web/tests/*.test.mjs).\n")
        return 2
    python = which(options.python or sys.executable)
    if python is None:
        stream.write(f"Python interpreter {options.python or sys.executable!r} is not executable.\n")
        return 2
    if _run_logged(proc, [python, "-c", "import pytest"], cwd=source, timeout=60.0, out=stream,
                   show_tail=False) is not None:
        stream.write(f"pytest is not importable by {python}; pass --python with an interpreter that has pytest "
                     "and the platform dependencies.\n")
        return 2
    node = which("node")
    if node is None:
        stream.write("node is not installed; run `mactrl sync-node` first.\n")
        return 2
    suites = (
        ("workspace (pytest)", [python, "-m", "pytest", "-W", "error", "packages/workspace/tests",
                                "-p", "no:cacheprovider"]),
        ("web (node --test)", [node, "--test", *(p.relative_to(source).as_posix() for p in web_tests)]),
    )
    failures = 0
    for label, args in suites:
        stream.write(f"===> {label}\n")
        reason = _run_logged(proc, args, cwd=source, timeout=_SUITE_TIMEOUT, out=stream, show_tail=True)
        failures += reason is not None
        stream.write(f"PASS  {label}\n" if reason is None else f"FAIL  {label} ({reason})\n")
    stream.write(f"{len(suites) - failures}/{len(suites)} suites passed.\n")
    return 1 if failures else 0


_HELP_FLAGS = frozenset({"-h", "--help"})
_MAIN_USAGE = (
    "usage: workspace-ctl [--wrapper-manifest] [--profile PATH] "
    "{workspace|codeserver|ios-voice} [args...]\n"
)
_IOS_VOICE_USAGE = (
    "Usage: workspace-ctl ios-voice [--script PATH] [--dry-run] "
    "[doctor | status | configure | open | xcodegen | build | install | catalyst-check | help] [args...]\n"
)
_CODESERVER_USAGE = (
    "Usage: workspace-ctl codeserver [install|check|uninstall|purge] "
    "[--profile PATH] [--settings PATH] [--dry-run]\n"
)
_VERB_USAGE: dict[str, str] = {
    "": (
        "Usage: workspace-ctl workspace [--profile PATH] "
        "[passwd | status | restart | serve | vendor | uninstall | test | codeserver | ios-voice]\n"
    ),
    "status": "Usage: workspace-ctl workspace [--profile PATH] status\n",
    "restart": "Usage: workspace-ctl workspace [--profile PATH] restart\n",
    "uninstall": "Usage: workspace-ctl workspace [--profile PATH] uninstall\n",
    "serve": "Usage: workspace-ctl workspace [--profile PATH] serve [TAILSCALE_BIN]\n",
    "vendor": "Usage: workspace-ctl workspace vendor <path/to/sync-web-vendor.mjs> [args...]\n",
    "passwd": "Usage: workspace-ctl workspace [--profile PATH] passwd [--password-stdin]\n",
    "test": "Usage: workspace-ctl workspace test --source <platform checkout directory> [--python <interpreter>]\n",
}


def _extract_profile_flag(argv: Sequence[str]) -> tuple[str | None, list[str]]:
    """Strip ``--profile PATH`` / ``--profile=PATH`` from argv and return (profile_path, remaining_args)."""
    profile_path: str | None = None
    remaining: list[str] = []
    args = list(argv)
    index = 0
    while index < len(args):
        item = args[index]
        if item == "--profile":
            if index + 1 >= len(args):
                raise ValueError("--profile requires a path value.")
            profile_path = args[index + 1]
            index += 2
        elif item.startswith("--profile="):
            profile_path = item.split("=", 1)[1]
            index += 1
        else:
            remaining.append(item)
            index += 1
    return profile_path, remaining


def _wants_verb_help(verb: str, rest: Sequence[str]) -> bool:
    if verb in _HELP_FLAGS:
        return True
    if verb not in _VERB_USAGE or not rest:
        return False
    return rest[0] in _HELP_FLAGS if verb == "vendor" else any(tok in _HELP_FLAGS for tok in rest)


def _resolve_ios_voice_script(explicit: str | None = None) -> Path | None:
    """Locate ``build-ios-voice.sh`` via ``--script``, ``MPWORKSPACE_IOS_VOICE_SCRIPT``, or package-relative paths."""
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None
    env_path = (os.environ.get(_IOS_VOICE_SCRIPT_ENV) or "").strip()
    if env_path:
        candidate = Path(env_path).expanduser()
        return candidate if candidate.is_file() else None
    here = Path(__file__).resolve()
    candidates: list[Path] = [here.parent / _IOS_VOICE_SCRIPT_NAME]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "native" / "ios-voice" / _IOS_VOICE_SCRIPT_NAME)
        candidates.append(here.parents[2] / "ios" / _IOS_VOICE_SCRIPT_NAME)
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "ios" / _IOS_VOICE_SCRIPT_NAME)
    return next((c for c in candidates if c.is_file()), None)


def _ios_voice_command(
    argv: Sequence[str],
    *,
    runner: RunnerFn | None = None,
    out: TextIO | None = None,
) -> int:
    """Locate ``build-ios-voice.sh`` and run it with ``bash``."""
    stream = out if out is not None else sys.stdout
    args = list(argv)
    if any(token in _HELP_FLAGS for token in args):
        stream.write(_IOS_VOICE_USAGE)
        return 0
    parser = argparse.ArgumentParser(prog="workspace-ctl ios-voice", add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--script", default=None)
    parser.add_argument("--dry-run", action="store_true")
    try:
        parsed, passthrough = parser.parse_known_args(args)
    except (argparse.ArgumentError, SystemExit):
        stream.write("Usage: workspace-ctl ios-voice [--script PATH] [--dry-run] [subcommand] [args...]\n")
        return 2
    script = _resolve_ios_voice_script(parsed.script)
    if script is None:
        stream.write(
            f"ios-voice: {_IOS_VOICE_SCRIPT_NAME} not found; pass --script or set {_IOS_VOICE_SCRIPT_ENV}.\n"
        )
        return 1
    bash = shutil.which("bash") or "/bin/bash"
    env = dict(os.environ)
    if parsed.dry_run:
        env["VOICE_DRY_RUN"] = "1"
    proc = runner or run_argv
    try:
        result = proc(
            [bash, str(script), *passthrough],
            timeout=_IOS_VOICE_TIMEOUT,
            max_output_bytes=_OUTPUT_LIMIT,
            env=env,
            cwd=script.parent,
        )
    except OSError as exc:
        stream.write(f"ios-voice: could not start {script}: {exc}\n")
        return 1
    for blob in (result.stdout, result.stderr):
        text = blob.decode("utf-8", "replace")
        if text:
            stream.write(text)
    if result.timed_out:
        stream.write(f"ios-voice: timed out after {int(_IOS_VOICE_TIMEOUT)}s.\n")
        return 1
    return result.returncode if isinstance(result.returncode, int) else 1


def _codeserver_command(
    profile: Any,
    argv: Sequence[str],
    *,
    runner: RunnerFn | None = None,
    out: TextIO | None = None,
    probe: Callable[[int], bool] = _listening,
) -> int:
    """Run ``codeserver [install|check|uninstall|purge] [--profile PATH] [--settings PATH] [--dry-run] [--check]``."""
    from mpworkspace.codeserver import load_codeserver_settings, run_codeserver_action

    stream = out if out is not None else sys.stdout
    if any(token in _HELP_FLAGS for token in argv):
        stream.write(_CODESERVER_USAGE)
        return 0
    parser = argparse.ArgumentParser(prog="workspace-ctl codeserver", add_help=False, exit_on_error=False)
    parser.add_argument("action", nargs="?", default="install")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--settings", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    try:
        parsed = parser.parse_args(list(argv))
    except (argparse.ArgumentError, SystemExit):
        stream.write(_CODESERVER_USAGE)
        return 2
    action = "check" if parsed.check else parsed.action
    resolved_profile = profile
    if parsed.profile is not None or resolved_profile is None:
        try:
            loaded = _load_profile_lite(parsed.profile)
            if loaded is not None:
                resolved_profile = loaded
        except (OSError, ValueError) as exc:
            stream.write(f"codeserver: {exc}\n")
            return 1
    try:
        settings = load_codeserver_settings(parsed.settings) if parsed.settings is not None else None
        result = run_codeserver_action(
            resolved_profile, action, settings=settings, runner=runner, dry_run=parsed.dry_run, port_probe=probe,
        )
    except (OSError, RuntimeError, ValueError, PermissionError) as exc:
        stream.write(f"codeserver: {exc}\n")
        return 1
    for line in result.get("actions", ()):
        stream.write(f"{line}\n")
    for warn in result.get("warnings", ()):
        stream.write(f"warning: {warn}\n")
    if result.get("message"):
        stream.write(f"{result['message']}\n")
    return int(result.get("exit_code", 0))


def _load_service_or_fail(profile: Any, explicit_profile: str | None, label: str, out: TextIO) -> ServiceSpec | None:
    if explicit_profile is not None or profile is None:
        try:
            profile = _load_profile_lite(explicit_profile)
        except (OSError, ValueError) as exc:
            out.write(f"{label}: {exc}\n")
            return None
    try:
        return workspace_service(profile)
    except LookupError as exc:
        out.write(f"{label}: {exc}\n")
        return None


def macctl_command(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    runner: RunnerFn | None = None,
    out: TextIO | None = None,
    probe: Callable[[int], bool] = _listening,
) -> int:
    """Run one ``workspace``, ``codeserver``, or ``ios-voice`` verb against the declared service."""
    import json
    from mpworkspace.manifest import wrapper_manifest

    stream = out if out is not None else sys.stdout
    if name == "--wrapper-manifest" or (argv and argv[0] == "--wrapper-manifest"):
        stream.write(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2) + "\n")
        return 0
    if name == "ios-voice":
        return _ios_voice_command(argv, runner=runner, out=stream)
    if name == "codeserver":
        return _codeserver_command(profile, argv, runner=runner, out=stream, probe=probe)
    try:
        explicit_profile, cleaned_argv = _extract_profile_flag(argv)
    except ValueError as exc:
        stream.write(f"{name}: {exc}\n")
        return 2
    verb, rest = (cleaned_argv[0], list(cleaned_argv[1:])) if cleaned_argv else ("", [])
    if verb == "ios-voice":
        return _ios_voice_command(rest, runner=runner, out=stream)
    if verb == "codeserver":
        cmd_rest = (["--profile", explicit_profile, *rest] if explicit_profile is not None else rest)
        return _codeserver_command(profile, cmd_rest, runner=runner, out=stream, probe=probe)
    if _wants_verb_help(verb, rest):
        stream.write(_VERB_USAGE["" if verb in _HELP_FLAGS else verb])
        return 0
    if verb in _MOVED:
        stream.write(_MOVED[verb] + "\n")
        return 2
    if verb == "test":
        return run_regression_suites(rest, runner=runner, out=stream)
    if verb in ("status", "restart", "uninstall") and rest:
        stream.write(f"{verb}: unexpected arguments: {' '.join(rest)}\n{_VERB_USAGE[verb]}")
        return 2
    if verb == "serve" and (len(rest) > 1 or (rest and rest[0].startswith("-"))):
        stream.write(f"serve: unexpected arguments: {' '.join(rest)}\n{_VERB_USAGE['serve']}")
        return 2
    spec = _load_service_or_fail(profile, explicit_profile, name, stream)
    if spec is None:
        return 1
    handlers: dict[str, Callable[[], int]] = {
        "status": lambda: _status(spec, runner, stream, probe),
        "restart": lambda: _restart(spec, runner, stream),
        "serve": lambda: _serve(spec, rest, runner, stream),
        "vendor": lambda: _vendor(rest, runner, stream),
        "uninstall": lambda: _uninstall(spec, runner, stream),
    }
    if verb in handlers:
        return handlers[verb]()
    password = service_flag(spec, "password-file")
    if verb == "passwd":
        if password is None:
            stream.write("The workspace service declares no --password-file.\n")
            return 1
        try:
            code = run_passwd(["--password-file", os.path.expanduser(password), *rest])
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 2
        return code if code != 0 else _restart(spec, runner, stream)
    if verb == "":
        if password is not None and not Path(os.path.expanduser(password)).exists():
            stream.write("No password set; run `mactrl run workspace passwd` first.\n")
            return 1
        serve_code = _serve(spec, [], runner, stream) if service_flag(spec, "port") else 0
        return _status(spec, runner, stream, probe) or serve_code
    stream.write(f"Unknown workspace verb {verb!r}; expected passwd, status, restart, serve, vendor, uninstall, "
              "test, codeserver, or ios-voice.\n")
    return 2


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: RunnerFn | None = None,
    out: TextIO | None = None,
    probe: Callable[[int], bool] = _listening,
) -> int:
    """Standalone CLI entrypoint for ``workspace-ctl`` / ``python -m mpworkspace.commands``."""
    stream = out if out is not None else sys.stdout
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args[:1] == ["--wrapper-manifest"]:
        return macctl_command(None, "--wrapper-manifest", [], out=stream)
    if not raw_args or raw_args[0] in _HELP_FLAGS:
        stream.write(_MAIN_USAGE)
        return 0 if raw_args else 2
    try:
        profile_path, args = _extract_profile_flag(raw_args)
    except ValueError as exc:
        stream.write(f"workspace-ctl: {exc}\n")
        return 2
    if not args or args[0] in _HELP_FLAGS:
        stream.write(_MAIN_USAGE)
        return 0 if args else 2
    cmd = args[0] if args[0] in ("workspace", "codeserver", "ios-voice") else "workspace"
    cmd_args = args[1:] if args[0] in ("workspace", "codeserver", "ios-voice") else args
    if profile_path is not None and cmd != "ios-voice":
        cmd_args = ["--profile", profile_path, *cmd_args]
    return macctl_command(None, cmd, cmd_args, runner=runner, out=stream, probe=probe)


if __name__ == "__main__":
    raise SystemExit(main())
