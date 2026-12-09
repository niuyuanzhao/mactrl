"""``mactrl workspace <verb>``: workspace maintenance verbs over the declared service.

The workspace LaunchAgent is the profile service whose arguments run ``claude-workspace`` or
``-m mpworkspace``. Its flags (port, password file, serve offset) are read from that declaration,
so this module holds no second copy of them. Restarts go through ``LaunchdAdapter.restart``: an
anchored job gets SIGHUP (only the Python child restarts), never ``kickstart -k``.

Verbs: (none) password check + serve map + status, ``passwd`` (then SIGHUP restart), ``status``,
``restart``, ``serve``, ``vendor``, ``uninstall`` (password file kept), ``lean [TAG]`` (Mathlib
into the explainer's Lean sandbox, verified through the explainer's snippet verifier), ``test``
(the workspace and web suites of a platform source checkout), ``codeserver``, ``ios-voice``;
``reload`` reports where that job lives now.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import importlib
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import sys
from types import SimpleNamespace
from typing import Any, TextIO

import yaml

from mpcore.fs import write_file_locked
from mpcore.launchd import LaunchdAdapter, ServiceSpec
from mpcore.paths import brew_prefix as _core_brew_prefix, cache_dir as _core_cache_dir, state_dir as _core_state_dir
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction
from mpworkspace.admin_cli import run_passwd
from mpworkspace.proxy import default_subport_specs
from mpworkspace.serve_map import DEFAULT_SERVE_OFFSET, apply_serve_map, compute_serve_map, resolve_tailscale_bin

# Launchctl and tailscale calls pass argv only; lean and test calls add run_argv keyword arguments.
RunnerFn = Callable[..., ProcessResult]
_DEFAULT_PLIST_DIR = "~/Library/LaunchAgents"
_ANCHOR_SEPARATOR = "--"
_MOVED = {
    "reload": "Replacing the TCC anchor is a host operation: run `mactrl host` (tmux migration) instead.",
}
_LEAN_TAG = re.compile(r"v\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?")
_TOOLCHAIN_PREFIX = "leanprover--lean4---"
_MATHLIB_OLEAN = Path(".lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean")
_MIN_FREE_BYTES = 8_000_000 * 1024
_LAKEFILE = (
    'name = "WorkspaceLeanSandbox"\n\n[[require]]\nname = "mathlib"\n'
    'git = "https://github.com/leanprover-community/mathlib4.git"\nrev = "{tag}"\n'
)
_LEAN_PROBE = (
    "import Mathlib\n\n"
    "example : (11 : ℝ) * Real.log 9 > (10 : ℝ) * Real.log 10 := by\n"
    "  have h : Real.log ((10 : ℝ) ^ 10) < Real.log ((9 : ℝ) ^ 11) := by\n"
    "    exact Real.log_lt_log (by positivity) (by norm_num)\n"
    "  simpa [Real.log_pow] using h\n"
)
_ELAN_TIMEOUT = 1800.0
_LAKE_TIMEOUT = 3600.0
_SUITE_TIMEOUT = 3600.0
_IOS_VOICE_TIMEOUT = 3600.0
_OUTPUT_LIMIT = 8 * 1024 * 1024
_OUTPUT_TAIL = 4000
_IOS_VOICE_SCRIPT_NAME = "build-ios-voice.sh"
_IOS_VOICE_SCRIPT_ENV = "MPWORKSPACE_IOS_VOICE_SCRIPT"
_PROFILE_ENV_VARS = ("MACTRL_PROFILE", "MACCTL_PROFILE")


def _default_brew_prefix(env: Mapping[str, str] | None = None) -> str:
    return str(_core_brew_prefix(env=env))


def _expand_templates(value: Any, variables: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        if "{" not in value:
            return value
        out = value
        for key, replacement in variables.items():
            token = "{" + key + "}"
            if token in out:
                out = out.replace(token, replacement)
        return out
    if isinstance(value, Mapping):
        return {str(k): _expand_templates(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_templates(v, variables) for v in value]
    return value


def _build_host_lite(raw_host: Mapping[str, Any], variables: Mapping[str, str]) -> SimpleNamespace:
    expanded = _expand_templates(dict(raw_host), variables)
    anchor_raw = expanded.get("anchor")
    anchor_ns: SimpleNamespace | None = None
    if isinstance(anchor_raw, Mapping):
        app_path = anchor_raw.get("app_path")
        exe_name = anchor_raw.get("executable_name")
        executable = anchor_raw.get("executable")
        if executable:
            exe_path: Path | None = Path(str(executable)).expanduser()
        elif app_path and exe_name:
            exe_path = Path(str(app_path)).expanduser() / "Contents" / "MacOS" / str(exe_name)
        else:
            exe_path = None
        anchor_fields = dict(anchor_raw)
        anchor_fields["executable"] = exe_path
        anchor_ns = SimpleNamespace(**anchor_fields)
    labels_raw = expanded.get("labels")
    labels_ns = SimpleNamespace(**dict(labels_raw)) if isinstance(labels_raw, Mapping) else None
    host_fields = dict(expanded)
    host_fields["anchor"] = anchor_ns
    host_fields["labels"] = labels_ns
    host_fields.setdefault("codeserver_settings", None)
    return SimpleNamespace(**host_fields)


def _resolve_workspace_plugin_manifest(
    plugin_entry: Mapping[str, Any],
    *,
    cache_dir: str,
    env: Mapping[str, str],
) -> Path | None:
    """Locate the ``claude-workspace`` ``mactrl-plugin.yaml`` when ``mpcore`` did not merge it."""
    candidates: list[Path] = []
    source_dir = (env.get("MACTRL_SOURCE_DIR") or "").strip()
    if source_dir:
        src_root = Path(source_dir).expanduser()
        candidates.append(src_root / "packages" / "workspace" / "mactrl-plugin.yaml")
        candidates.append(src_root / "mactrl-plugin.yaml")
    raw_source = str(plugin_entry.get("source") or "").strip()
    if raw_source:
        base_source, _, subpath = raw_source.partition("#")
        if base_source.startswith("github:"):
            repo_spec = base_source[len("github:") :].split("@", 1)[0].strip("/")
            slug = repo_spec.replace("/", "__")
            if slug and cache_dir:
                cached = Path(cache_dir).expanduser() / "plugins" / slug
                candidates.append((cached / subpath if subpath else cached) / "mactrl-plugin.yaml")
        else:
            local = Path(base_source).expanduser()
            candidates.append((local / subpath if subpath else local) / "mactrl-plugin.yaml")
    here = Path(__file__).resolve()
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "mactrl-plugin.yaml")
    candidates.append(here.parent / "mactrl-plugin.yaml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _merge_workspace_plugin_services(
    doc: Mapping[str, Any],
    *,
    services: list[ServiceSpec],
    service_modules: dict[str, str],
    variables: Mapping[str, str],
    env: Mapping[str, str],
) -> dict[str, Any]:
    """Fallback v2 plugin service merge for ``claude-workspace`` if ``load_service_profile_yaml`` hasn't merged it."""
    plugins_vars: dict[str, dict[str, str]] = {}
    existing_labels = {spec.label for spec in services}
    raw_plugins = doc.get("plugins") or ()
    if not isinstance(raw_plugins, Sequence) or isinstance(raw_plugins, (str, bytes)):
        return plugins_vars
    for entry in raw_plugins:
        if not isinstance(entry, Mapping):
            continue
        pname = str(entry.get("name") or "").strip()
        if not pname:
            continue
        raw_pvars = entry.get("vars")
        expanded_pvars: dict[str, str] = {}
        if isinstance(raw_pvars, Mapping):
            for key, val in raw_pvars.items():
                expanded_pvars[str(key)] = str(_expand_templates(str(val), variables))
        plugins_vars[pname] = expanded_pvars
        if pname != "claude-workspace":
            continue
        manifest_path = _resolve_workspace_plugin_manifest(entry, cache_dir=variables.get("cache_dir", ""), env=env)
        if manifest_path is None:
            continue
        manifest_doc = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest_doc, Mapping):
            continue
        merged_vars: dict[str, str] = {}
        manifest_vars = manifest_doc.get("vars")
        if isinstance(manifest_vars, Mapping):
            for key, val in manifest_vars.items():
                merged_vars[str(key)] = str(_expand_templates(str(val), variables))
        merged_vars.update(expanded_pvars)
        plugins_vars[pname] = merged_vars
        svc_vars = dict(variables)
        for key, val in merged_vars.items():
            svc_vars[f"vars.{key}"] = val
        for raw_svc in manifest_doc.get("services") or ():
            if not isinstance(raw_svc, Mapping):
                continue
            label = str(raw_svc.get("label") or "").strip()
            if not label or label in existing_labels:
                continue
            svc_copy = dict(raw_svc)
            mod = str(svc_copy.pop("module", "") or "").strip()
            expanded_svc = _expand_templates(svc_copy, svc_vars)
            services.append(ServiceSpec.model_validate(expanded_svc))
            existing_labels.add(label)
            if mod and label not in service_modules:
                service_modules[label] = mod
    return plugins_vars


def _load_profile_lite(profile_path: str | Path | None = None) -> SimpleNamespace | None:
    """Load a standalone profile (services, dirs, machine, host, v2 plugins) without ``mpcli``."""
    from mpcore.plugin_manifest import load_service_profile_yaml

    raw_target = str(profile_path).strip() if profile_path is not None else ""
    if not raw_target:
        for env_name in _PROFILE_ENV_VARS:
            candidate = (os.environ.get(env_name) or "").strip()
            if candidate:
                raw_target = candidate
                break
    if not raw_target:
        return None
    resolved = Path(raw_target).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Profile file not found: {resolved}")
    doc = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise ValueError(f"Profile must be a YAML mapping: {resolved}")

    env = os.environ
    home = str(Path.home())
    profile_dir = str(resolved.parent)
    local_bin = str(Path.home() / ".local" / "bin")
    brew_prefix = _default_brew_prefix(env)
    base_vars = {
        "home": home,
        "profile": str(resolved),
        "profile_dir": profile_dir,
        "config_dir": str(resolved.parent.parent),
        "local_bin": local_bin,
        "brew_prefix": brew_prefix,
        "python": str(Path(local_bin) / "python3"),
    }
    raw_state = doc.get("state_dir")
    raw_cache = doc.get("cache_dir")
    state_dir = (
        str(Path(str(_expand_templates(raw_state, base_vars))).expanduser())
        if raw_state
        else str(_core_state_dir())
    )
    cache_dir = (
        str(Path(str(_expand_templates(raw_cache, base_vars))).expanduser())
        if raw_cache
        else str(_core_cache_dir())
    )
    variables = {**base_vars, "state_dir": state_dir, "cache_dir": cache_dir}

    raw_machine = doc.get("machine")
    machine_fields: dict[str, Any] = {}
    host_dir_path: Path | None = None
    if isinstance(raw_machine, Mapping):
        machine_fields = _expand_templates(dict(raw_machine), variables)
        raw_host_dir = machine_fields.get("host_dir")
        if raw_host_dir:
            candidate = Path(str(raw_host_dir)).expanduser()
            host_dir_path = candidate if candidate.is_absolute() else (resolved.parent / candidate).resolve()
            machine_fields["host_dir"] = str(host_dir_path)
    machine_fields.setdefault("host_dir", str(host_dir_path) if host_dir_path is not None else None)
    machine_ns = SimpleNamespace(**machine_fields)

    host_ns: SimpleNamespace | None = None
    raw_host = doc.get("host")
    if isinstance(raw_host, Mapping):
        host_ns = _build_host_lite(raw_host, variables)
    elif host_dir_path is not None:
        host_file = host_dir_path / "host.yaml"
        if host_file.is_file():
            loaded_host = yaml.safe_load(host_file.read_text(encoding="utf-8"))
            if isinstance(loaded_host, Mapping):
                host_ns = _build_host_lite(loaded_host, variables)

    anchor_exe = (
        getattr(getattr(host_ns, "anchor", None), "executable", None)
        if host_ns is not None
        else None
    )
    if anchor_exe is not None:
        variables["anchor"] = str(anchor_exe)

    # Delegate merged v2 plugin service discovery to mpcore.plugin_manifest.load_service_profile_yaml.
    core_profile = load_service_profile_yaml(resolved, env=env)
    services: list[ServiceSpec] = list(getattr(core_profile, "services", ()) or ()) if core_profile is not None else []
    if not services:
        for raw_svc in doc.get("services") or ():
            if not isinstance(raw_svc, Mapping):
                continue
            expanded_svc = _expand_templates(dict(raw_svc), variables)
            services.append(ServiceSpec.model_validate(expanded_svc))

    retired_raw = (
        getattr(core_profile, "service_retired_labels", None)
        if core_profile is not None
        else None
    )
    if not isinstance(retired_raw, Mapping):
        retired_raw = doc.get("service_retired_labels") or {}
    service_retired_labels: dict[str, list[str]] = {}
    if isinstance(retired_raw, Mapping):
        for key, vals in retired_raw.items():
            if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
                service_retired_labels[str(key)] = [str(v) for v in vals if str(v).strip()]

    enabled_raw = (
        getattr(core_profile, "enabled_modules", None)
        if core_profile is not None
        else None
    )
    if enabled_raw is None:
        enabled_raw = doc.get("enabled_modules") or ()
    enabled_modules: list[str] = (
        [str(m).strip() for m in enabled_raw if str(m).strip()]
        if isinstance(enabled_raw, Sequence) and not isinstance(enabled_raw, (str, bytes))
        else []
    )

    service_modules_raw = (
        getattr(core_profile, "service_modules", None)
        if core_profile is not None
        else None
    )
    if not isinstance(service_modules_raw, Mapping):
        service_modules_raw = doc.get("service_modules") or {}
    service_modules: dict[str, str] = (
        {str(k): str(v) for k, v in service_modules_raw.items() if str(k).strip() and str(v).strip()}
        if isinstance(service_modules_raw, Mapping)
        else {}
    )

    plugins_vars_raw = getattr(core_profile, "plugins_vars", None) if core_profile is not None else None
    plugins_vars: dict[str, dict[str, str]] = (
        {
            str(pname): {str(k): str(v) for k, v in pvars.items()}
            for pname, pvars in plugins_vars_raw.items()
            if isinstance(pvars, Mapping)
        }
        if isinstance(plugins_vars_raw, Mapping)
        else {}
    )
    # Fallback while/if core_profile does not include claude-workspace plugin services directly.
    if not any(_runs_workspace(s) for s in services):
        fallback_vars = _merge_workspace_plugin_services(
            doc,
            services=services,
            service_modules=service_modules,
            variables=variables,
            env=env,
        )
        for pname, pvars in fallback_vars.items():
            plugins_vars.setdefault(pname, pvars)

    if core_profile is not None:
        core_anchor = getattr(core_profile, "anchor_executable", None)
        if core_anchor and (host_ns is None or getattr(host_ns, "anchor", None) is None):
            anchor_path = Path(str(core_anchor)).expanduser()
            if host_ns is None:
                host_ns = SimpleNamespace(anchor=SimpleNamespace(executable=anchor_path), labels=None,
                                          codeserver_settings=None)
            else:
                host_ns.anchor = SimpleNamespace(executable=anchor_path)

    ws_vars = plugins_vars.get("claude-workspace") or {}
    if ws_vars.get("codeserver_settings"):
        if host_ns is None:
            host_ns = SimpleNamespace(anchor=None, labels=None, codeserver_settings=ws_vars["codeserver_settings"])
        elif not getattr(host_ns, "codeserver_settings", None):
            host_ns.codeserver_settings = ws_vars["codeserver_settings"]

    return SimpleNamespace(
        profile_path=str(resolved),
        state_dir=getattr(core_profile, "state_dir", None) or state_dir,
        cache_dir=getattr(core_profile, "cache_dir", None) or cache_dir,
        config_dir=getattr(core_profile, "config_dir", None) or str(resolved.parent.parent),
        anchor_executable=getattr(core_profile, "anchor_executable", None) or (str(anchor_exe) if anchor_exe else None),
        services=services,
        enabled_modules=enabled_modules,
        service_modules=service_modules,
        service_retired_labels=service_retired_labels,
        plugins_vars=plugins_vars,
        machine=machine_ns,
        host=host_ns,
    )


def workspace_service(profile: Any) -> ServiceSpec:
    """Return the single declared service that runs ``claude-workspace`` or ``python -m mpworkspace``."""
    matches = [spec for spec in getattr(profile, "services", []) if _runs_workspace(spec)]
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


def _runs_workspace(spec: ServiceSpec) -> bool:
    return _workspace_arg_start(spec.program_arguments) is not None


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
    if "--enable-proxies" in spec.program_arguments:
        for proxy in default_subport_specs():
            proxy_port = port + proxy.port_offset
            upstream_port = int(proxy.upstream_url.rsplit(":", 1)[-1].split("/", 1)[0])
            if not probe(proxy_port):
                state = f"no (proxy port :{proxy_port} not listening)"
            elif not probe(upstream_port):
                state = f"proxy up, upstream :{upstream_port} down"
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
    proxies = default_subport_specs() if "--enable-proxies" in spec.program_arguments else ()
    mappings = compute_serve_map(int(port_text), proxies, serve_offset=offset)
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


# The optional explainer package is reached through module:attribute plug-in targets (the same
# convention as the bundle factories), so the core package never imports it statically.
_EXPLAINER_SETTINGS = "mpexplainer.settings:load_explainer_settings"
_EXPLAINER_VERIFIER = "mpexplainer.lean_snippet:LeanSnippetVerifier"


def _explainer_plugin(target: str) -> Any:
    """Resolve an optional explainer attribute; ImportError when the explainer is not installed."""
    module_name, _, attribute = target.partition(":")
    return getattr(importlib.import_module(module_name), attribute)


def _explainer_lean(spec: ServiceSpec) -> tuple[Path, Any]:
    """Return the sandbox directory and LeanSettings the explainer bundle derives from the service flags."""
    from mpworkspace.__main__ import load_bundle_settings

    load_explainer_settings = _explainer_plugin(_EXPLAINER_SETTINGS)

    state_dir = service_flag(spec, "state-dir")
    cache_dir = service_flag(spec, "cache-dir")
    if not state_dir and not cache_dir:
        raise ValueError("the workspace service declares neither --state-dir nor --cache-dir")
    settings_file = service_flag(spec, "bundle-settings")
    bundles = load_bundle_settings(Path(os.path.expanduser(settings_file))) if settings_file else {}
    lean = load_explainer_settings(SimpleNamespace(bundle_settings=bundles)).lean
    if lean.sandbox_dir is not None:
        return lean.sandbox_dir, lean
    if state_dir:
        state_sandbox = Path(os.path.expanduser(state_dir)).resolve() / "lean-sandbox"
        if state_sandbox.exists() or not cache_dir:
            return state_sandbox, lean
        cache_sandbox = Path(os.path.expanduser(cache_dir)).resolve() / "lean-sandbox"
        if cache_sandbox.exists():
            return cache_sandbox, lean
        return state_sandbox, lean
    return Path(os.path.expanduser(cache_dir or "")).resolve() / "lean-sandbox", lean


def _newest_toolchain_tag(toolchains: Path) -> str | None:
    # Reverse name order: the order the explainer's executable discovery uses, so both pick the same toolchain.
    names = sorted((p.name for p in toolchains.glob(f"{_TOOLCHAIN_PREFIX}v*") if p.is_dir()), reverse=True)
    return next((n[len(_TOOLCHAIN_PREFIX):] for n in names if _LEAN_TAG.fullmatch(n[len(_TOOLCHAIN_PREFIX):])), None)


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _populate_sandbox(sandbox: Path, tag: str, lake: Path, runner: RunnerFn, out: TextIO,
                      free_bytes: Callable[[Path], int]) -> int:
    free = free_bytes(sandbox.parent)
    if free < _MIN_FREE_BYTES:
        out.write(f"Only {free / 2**30:.1f} GB free for {sandbox}; Mathlib needs at least 8 GB. Not installing.\n")
        return 1
    try:
        sandbox.mkdir(parents=True, exist_ok=True)
        os.chmod(sandbox, 0o700)
        write_file_locked(sandbox / "lean-toolchain", f"leanprover/lean4:{tag}\n".encode())
        write_file_locked(sandbox / "lakefile.toml", _LAKEFILE.format(tag=tag).encode())
    except OSError as exc:
        out.write(f"Cannot prepare {sandbox}: {exc}\n")
        return 1
    steps = ((f"Fetching mathlib {tag} sources and dependencies", ["update"]),
             ("Downloading the prebuilt Mathlib .olean cache", ["exe", "cache", "get"]))
    for label, args in steps:
        out.write(f"{label} (lake {' '.join(args)}) ...\n")
        reason = _run_logged(runner, [str(lake), *args], cwd=sandbox, timeout=_LAKE_TIMEOUT, out=out, show_tail=False)
        if reason is not None:
            out.write(f"lake {' '.join(args)} failed ({reason}).\n")
            return 1
    return 0


def _verify_sandbox(verifier: Any, toolchain: Path, elan_home: Path, out: TextIO) -> bool:
    status = verifier.status(force=True)
    result = verifier.verify(_LEAN_PROBE, timeout_s=150.0)
    diagnostics = str(result.get("diagnostics") or "")
    out.write(f"has_mathlib={status['has_mathlib']} status={result['status']} elapsed_ms={result.get('elapsed_ms')}\n")
    for text in (result.get("error"), diagnostics):
        if text:
            out.write(str(text)[:2000] + "\n")
    binary = Path(status["binary"]) if status["binary"] else None
    toolchains = elan_home / "toolchains"
    if binary is not None and binary.is_relative_to(toolchains) and \
            binary.relative_to(toolchains).parts[0] != toolchain.name:
        out.write(f"The explainer runs {binary}, which cannot load Mathlib built for {toolchain.name}; set "
                  f"bundle_settings.explainer.lean.executable to {toolchain / 'bin' / 'lean'}.\n")
        return False
    return bool(status["has_mathlib"]) and result["status"] in ("verified", "failed") and \
        "unknown module" not in diagnostics


def install_lean_sandbox(
    spec: ServiceSpec,
    argv: Sequence[str],
    *,
    runner: RunnerFn | None = None,
    out: TextIO | None = None,
    elan_home: Path | None = None,
    free_bytes: Callable[[Path], int] = _free_bytes,
    which: Callable[[str], str | None] = shutil.which,
) -> int:
    """Install Mathlib for one Lean release into the explainer's sandbox, then verify it the way the explainer does."""
    stream = out if out is not None else sys.stdout
    proc = runner or run_argv
    if any(token in _HELP_FLAGS for token in argv):
        stream.write("Usage: mactrl workspace lean [TAG]   (TAG like v4.15.0; default: newest installed toolchain)\n")
        return 0
    if len(argv) > 1 or (argv and not _LEAN_TAG.fullmatch(argv[0])):
        stream.write("Usage: mactrl workspace lean [TAG]   (TAG like v4.15.0; default: newest installed toolchain)\n")
        return 2
    try:
        LeanSnippetVerifier = _explainer_plugin(_EXPLAINER_VERIFIER)
        sandbox, lean = _explainer_lean(spec)
    except ImportError:
        stream.write("The explainer package (mpexplainer) is not installed; its snippet verifier reads this sandbox.\n")
        return 1
    except (OSError, ValueError) as exc:
        stream.write(f"Cannot locate the explainer Lean sandbox: {exc}\n")
        return 1
    home = elan_home if elan_home is not None else Path(os.environ.get("ELAN_HOME", "~/.elan")).expanduser()
    elan = which("elan") or (str(home / "bin" / "elan") if os.access(home / "bin" / "elan", os.X_OK) else None)
    if elan is None:
        stream.write("elan is not installed; run `mactrl install elan-init` first.\n")
        return 1
    tag = argv[0] if argv else _newest_toolchain_tag(home / "toolchains")
    if tag is None:
        stream.write(f"No Lean release toolchain is installed under {home / 'toolchains'}; "
                     "pass a TAG such as v4.15.0.\n")
        return 1
    toolchain = home / "toolchains" / f"{_TOOLCHAIN_PREFIX}{tag}"
    lake = toolchain / "bin" / "lake"
    if not os.access(lake, os.X_OK):
        stream.write(f"Installing the Lean toolchain leanprover/lean4:{tag} ...\n")
        reason = _run_logged(proc, [elan, "toolchain", "install", f"leanprover/lean4:{tag}"], cwd=None,
                             timeout=_ELAN_TIMEOUT, out=stream, show_tail=False)
        if reason is not None or not os.access(lake, os.X_OK):
            stream.write(f"elan toolchain install failed ({reason or f'no executable {lake}'}).\n")
            return 1
    try:
        pinned = f"leanprover/lean4:{tag}" in (sandbox / "lean-toolchain").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        pinned = False
    if (sandbox / _MATHLIB_OLEAN).is_file() and pinned:
        stream.write(f"Mathlib {tag} is already in {sandbox}; skipping the download and verifying only.\n")
    elif _populate_sandbox(sandbox, tag, lake, proc, stream, free_bytes) != 0:
        return 1
    verifier = LeanSnippetVerifier(sandbox, executable=lean.executable, project_roots=lean.project_roots,
                                   runner=proc, elan_home=home)
    if not _verify_sandbox(verifier, toolchain, home, stream):
        stream.write(f"Lean sandbox verification failed: {sandbox}\n")
        return 1
    stream.write(f"Lean and Mathlib are ready: {sandbox}\n")
    return 0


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


def _migrate_reading(spec: ServiceSpec, argv: Sequence[str], out: TextIO) -> int:
    """Import legacy reading state into the declared service's state dir (idempotent, read-only source)."""
    from mpworkspace.reading_migrate import main as migrate_main

    roots = {flag: service_flag(spec, flag) for flag in ("docs-root", "state-dir", "cache-dir")}
    missing = [flag for flag, value in roots.items() if not value]
    if missing:
        out.write(f"The workspace service declares no {', '.join('--' + m for m in missing)}.\n")
        return 1
    flags = [f"--{flag}={os.path.expanduser(value)}" for flag, value in roots.items()]
    return migrate_main([*flags, *argv])


def _extract_profile_flag(argv: Sequence[str]) -> tuple[str | None, list[str]]:
    """Strip ``--profile PATH`` / ``--profile=PATH`` from argv and return (profile_path, remaining_args)."""
    profile_path: str | None = None
    remaining: list[str] = []
    index = 0
    args = list(argv)
    while index < len(args):
        item = args[index]
        if item == "--profile":
            if index + 1 >= len(args):
                raise ValueError("--profile requires a path value.")
            profile_path = args[index + 1]
            index += 2
            continue
        if item.startswith("--profile="):
            profile_path = item.split("=", 1)[1]
            index += 1
            continue
        remaining.append(item)
        index += 1
    return profile_path, remaining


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
    candidates: list[Path] = [
        here.parent / _IOS_VOICE_SCRIPT_NAME,
    ]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "native" / "ios-voice" / _IOS_VOICE_SCRIPT_NAME)
        candidates.append(here.parents[2] / "ios" / _IOS_VOICE_SCRIPT_NAME)
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "ios" / _IOS_VOICE_SCRIPT_NAME)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


_HELP_FLAGS = frozenset({"-h", "--help"})
_VERB_USAGE: dict[str, str] = {
    "": (
        "Usage: workspace-ctl workspace [--profile PATH] "
        "[passwd | status | restart | serve | vendor | migrate-reading | uninstall | lean | test | codeserver | ios-voice]\n"
    ),
    "status": "Usage: workspace-ctl workspace [--profile PATH] status\n",
    "restart": "Usage: workspace-ctl workspace [--profile PATH] restart\n",
    "uninstall": "Usage: workspace-ctl workspace [--profile PATH] uninstall\n",
    "serve": "Usage: workspace-ctl workspace [--profile PATH] serve [TAILSCALE_BIN]\n",
    "vendor": "Usage: workspace-ctl workspace vendor <path/to/sync-web-vendor.mjs> [args...]\n",
    "migrate-reading": "Usage: workspace-ctl workspace [--profile PATH] migrate-reading --legacy-db PATH [--dry-run]\n",
    "passwd": "Usage: workspace-ctl workspace [--profile PATH] passwd [--password-stdin]\n",
    "lean": "Usage: workspace-ctl workspace [--profile PATH] lean [TAG]\n",
    "test": "Usage: workspace-ctl workspace test --source <platform checkout directory> [--python <interpreter>]\n",
}


def _wants_verb_help(verb: str, rest: Sequence[str]) -> bool:
    if verb in _HELP_FLAGS:
        return True
    if verb not in _VERB_USAGE or not rest:
        return False
    if verb == "vendor":
        return rest[0] in _HELP_FLAGS
    return any(token in _HELP_FLAGS for token in rest)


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
        stream.write(
            "Usage: workspace-ctl ios-voice [--script PATH] [--dry-run] "
            "[doctor | status | configure | open | xcodegen | build | install | catalyst-check | help] [args...]\n"
        )
        return 0
    explicit_script: str | None = None
    dry_run = False
    passthrough: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        if item == "--script":
            if index + 1 >= len(args):
                stream.write("Usage: workspace-ctl ios-voice [--script PATH] [--dry-run] [subcommand] [args...]\n")
                return 2
            explicit_script = args[index + 1]
            index += 2
            continue
        if item.startswith("--script="):
            explicit_script = item.split("=", 1)[1]
            index += 1
            continue
        if item == "--dry-run":
            dry_run = True
            index += 1
            continue
        passthrough.append(item)
        index += 1

    script = _resolve_ios_voice_script(explicit_script)
    if script is None:
        stream.write(
            f"ios-voice: {_IOS_VOICE_SCRIPT_NAME} not found; pass --script or set {_IOS_VOICE_SCRIPT_ENV}.\n"
        )
        return 1
    bash = shutil.which("bash") or "/bin/bash"
    env = dict(os.environ)
    if dry_run:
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
    stdout_text = result.stdout.decode("utf-8", "replace")
    stderr_text = result.stderr.decode("utf-8", "replace")
    if stdout_text:
        stream.write(stdout_text)
    if stderr_text:
        stream.write(stderr_text)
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
        stream.write(
            "Usage: workspace-ctl codeserver [install|check|uninstall|purge] "
            "[--profile PATH] [--settings PATH] [--dry-run]\n"
        )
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
        stream.write(
            "Usage: workspace-ctl codeserver [install|check|uninstall|purge] "
            "[--profile PATH] [--settings PATH] [--dry-run]\n"
        )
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
            resolved_profile,
            action,
            settings=settings,
            runner=runner,
            dry_run=parsed.dry_run,
            port_probe=probe,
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
        return _codeserver_command(profile, rest, runner=runner, out=stream, probe=probe)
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
    if explicit_profile is not None:
        try:
            profile = _load_profile_lite(explicit_profile)
        except (OSError, ValueError) as exc:
            stream.write(f"{name}: {exc}\n")
            return 1
    if profile is None:
        try:
            profile = _load_profile_lite(None)
        except (OSError, ValueError) as exc:
            stream.write(f"{name}: {exc}\n")
            return 1
    try:
        spec = workspace_service(profile)
    except LookupError as exc:
        stream.write(f"{name}: {exc}\n")
        return 1
    if verb == "lean":
        return install_lean_sandbox(spec, rest, runner=runner, out=stream)
    if verb == "status":
        return _status(spec, runner, stream, probe)
    if verb == "restart":
        return _restart(spec, runner, stream)
    if verb == "serve":
        return _serve(spec, rest, runner, stream)
    if verb == "vendor":
        return _vendor(rest, runner, stream)
    if verb == "migrate-reading":
        try:
            return _migrate_reading(spec, rest, stream)
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 2
    if verb == "uninstall":
        return _uninstall(spec, runner, stream)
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
        # Refresh: refuse without a password (the server would refuse too), apply the serve map,
        # and report. Loading or replacing the LaunchAgent itself is `mactrl install`.
        if password is not None and not Path(os.path.expanduser(password)).exists():
            stream.write("No password set; run `mactrl workspace passwd` first.\n")
            return 1
        serve_code = _serve(spec, [], runner, stream) if service_flag(spec, "port") else 0
        return _status(spec, runner, stream, probe) or serve_code
    stream.write(f"Unknown workspace verb {verb!r}; expected passwd, status, restart, serve, vendor, uninstall, "
                 "lean, test, codeserver, or ios-voice.\n")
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
    if not raw_args or raw_args[0] in ("-h", "--help"):
        stream.write(
            "usage: workspace-ctl [--wrapper-manifest] [--profile PATH] "
            "{workspace|codeserver|ios-voice} [args...]\n"
        )
        return 0 if raw_args else 2
    try:
        profile_path, args = _extract_profile_flag(raw_args)
    except ValueError as exc:
        stream.write(f"workspace-ctl: {exc}\n")
        return 2
    if not args or args[0] in ("-h", "--help"):
        stream.write(
            "usage: workspace-ctl [--wrapper-manifest] [--profile PATH] "
            "{workspace|codeserver|ios-voice} [args...]\n"
        )
        return 0 if args else 2
    cmd = args[0] if args[0] in ("workspace", "codeserver", "ios-voice") else "workspace"
    cmd_args = args[1:] if args[0] in ("workspace", "codeserver", "ios-voice") else args
    sub_verb = cmd_args[0] if cmd_args else ""
    sub_rest = cmd_args[1:] if cmd_args else []
    wants_help = (
        (cmd == "ios-voice" and any(tok in _HELP_FLAGS for tok in cmd_args))
        or (cmd == "codeserver" and any(tok in _HELP_FLAGS for tok in cmd_args))
        or (cmd == "workspace" and (
            _wants_verb_help(sub_verb, sub_rest)
            or (sub_verb in ("codeserver", "ios-voice") and any(tok in _HELP_FLAGS for tok in sub_rest))
        ))
    )
    profile: Any = None
    if cmd != "ios-voice" and not wants_help:
        try:
            profile = _load_profile_lite(profile_path)
        except (OSError, ValueError) as exc:
            stream.write(f"{cmd}: {exc}\n")
            return 1
    return macctl_command(profile, cmd, cmd_args, runner=runner, out=stream, probe=probe)


if __name__ == "__main__":
    raise SystemExit(main())
