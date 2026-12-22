"""Pure-data plugin manifest, template expansion, and Claude MCP registration helpers for standalone wrappers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from importlib import metadata, resources
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tomllib
from types import SimpleNamespace
from typing import Any, Literal

import yaml

from mpcore.fs import _lock_path_for as _fs_lock_path_for, file_lock, write_file_locked
from mpcore.paths import brew_prefix, cache_dir as default_cache_dir, state_dir as default_state_dir
from mpcore.process import ProcessResult, run_argv

SCHEMA_VERSION = 1
CLAUDE_MCP_OWNERSHIP_FILENAME = "mcp-managed.json"
_DEFAULT_TEMPLATE_RE = re.compile(r"\{([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?)\}")
_GITHUB_SOURCE_RE = re.compile(
    r"^github:([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)(?:@([^#\s]+))?(?:#([A-Za-z0-9._/-]+))?$"
)

__all__ = [
    "CLAUDE_MCP_OWNERSHIP_FILENAME",
    "LoadedServiceProfile",
    "SCHEMA_VERSION",
    "SourceObservation",
    "SourceRoots",
    "build_wrapper_manifest",
    "claude_mcp_lock_path",
    "claude_mcp_ownership_path",
    "claude_settings_lock_path",
    "claude_user_config_path",
    "expand_templates",
    "iter_source_candidates",
    "load_packaged_plugin_yaml",
    "load_service_profile_bundle",
    "load_service_profile_yaml",
    "observe_plugin_source",
    "phase_result_dict",
    "preserve_or_tighten_mode",
    "project_wrapper_manifest",
    "resolve_managed_command",
    "sync_claude_mcp_entry",
    "write_claude_json_locked",
]


def _copy_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): value for key, value in mapping.items()}


def _copy_requires(requires: Mapping[str, Any]) -> dict[str, list[str]]:
    copied: dict[str, list[str]] = {}
    for key, values in requires.items():
        if values is None:
            continue
        items = [str(item) for item in values if str(item)]
        if items:
            copied[str(key)] = items
    return copied


def build_wrapper_manifest(
    *,
    name: str,
    package: str,
    description: str,
    binary: str,
    module: str,
    phases: Sequence[Mapping[str, Any]] = (),
    commands: Mapping[str, Mapping[str, Any]] | None = None,
    cli_commands: Sequence[Mapping[str, Any]] | None = None,
    wrapper_commands: Mapping[str, Mapping[str, Any]] | None = None,
    inventory: Sequence[Mapping[str, Any]] = (),
    requires: Mapping[str, Any] | None = None,
    claude_fragment: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical schema_version 1 standalone wrapper manifest dictionary."""
    if cli_commands is not None:
        resolved_commands = [_copy_mapping(item) for item in cli_commands]
    elif commands is not None:
        resolved_commands = [
            {"name": str(cmd_name), **_copy_mapping(spec)}
            for cmd_name, spec in commands.items()
        ]
    else:
        resolved_commands = []

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "package": package,
        "description": description,
        "cli": {
            "binary": binary,
            "module": module,
            "commands": resolved_commands,
        },
        "phases": [_copy_mapping(item) for item in phases],
    }
    if wrapper_commands is not None:
        manifest["commands"] = {str(cmd_name): _copy_mapping(spec) for cmd_name, spec in wrapper_commands.items()}
    if requires is not None:
        copied_requires = _copy_requires(requires)
        if copied_requires:
            manifest["requires"] = copied_requires
    if inventory:
        manifest["inventory"] = [_copy_mapping(item) for item in inventory]
    if claude_fragment is not None:
        manifest["claude_settings_fragment"] = _copy_mapping(claude_fragment)
    if extra:
        for key, value in extra.items():
            manifest[str(key)] = value
    return manifest


_WRAPPER_REQUIRES = ("brew_formulae", "brew_casks", "python", "python_overrides", "python_checks", "npm", "cargo")
_WRAPPER_INVENTORY = ("name", "argv", "when_installed")
_WRAPPER_COMPLETION = ("completion", "completion_argv", "subcommand_completion_argv")
_WRAPPER_CLI = (*_WRAPPER_INVENTORY, "entrypoint", "usage", "aliases", "description", *_WRAPPER_COMPLETION)
_WRAPPER_PHASE = ("name", "entrypoint", "kind", "title", "description", "argv", "when_installed",
                  "after", "before", "dry_run_args", "json_args", "env", "optional")
_WRAPPER_COMMAND = ("argv", "when_installed", "description", "env", *_WRAPPER_COMPLETION)
_WRAPPER_MCP = ("type", "command", "args", "env", "purpose")
_WRAPPER_FRAGMENT = ("owner", "title", "hooks", "markers", "permissions", "labels", "why", "risk_off", "confirm_off")
_WRAPPER_LAUNCH = ("label", "service_suffix", "domain", "program_arguments", "module", "run_at_load",
                   "start_interval", "throttle_interval", "keep_alive", "staged_files", "control_port")
_WRAPPER_EXTRAS = frozenset(("name", "package", "description", "binary", "module", "cli_commands", "phases",
                            "commands", "command_aliases", "requires", "launch_agents", "launch_daemons", "endpoints"))


def _wrapper_fields(row: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    result = {key: deepcopy(row[key]) for key in fields if key in row}
    if "env" in result:
        env = result["env"]
        # Standalone manifests advertise references, never resolved environment values.
        result["env"] = {k: v for k, v in env.items() if isinstance(k, str) and isinstance(v, str)
                         and _DEFAULT_TEMPLATE_RE.fullmatch(v)} if isinstance(env, Mapping) else {}
    return result


def project_wrapper_manifest(
    v2_doc: Mapping[str, Any], *, view: str | None = None, extras: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project public v2 declarations into v1, without expanding templates or probing.

    A view selects matching command, phase, and inventory names (``view`` or ``view-*``).
    Extras may supply legacy identity/CLI metadata, per-name field patches,
    command aliases, legacy requirements, and standalone launch/endpoints facts.
    """
    if v2_doc.get("schema_version") != 2:
        raise ValueError("Wrapper projection requires a schema_version 2 manifest.")
    compat = {} if extras is None else extras
    if compat.keys() - _WRAPPER_EXTRAS:
        raise ValueError("Unsupported standalone wrapper compatibility field.")
    cli = v2_doc.get("cli") or {}

    def matches(name: str) -> bool:
        return view is None or name == view or name.startswith(view + "-")

    def row(kind: str, name: str, item: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
        patch = (compat.get(kind) or {}).get(name, {})
        if patch.keys() - (set(fields) - {"name"}):
            raise ValueError("Unsupported standalone wrapper compatibility row field.")
        return _wrapper_fields({**item, **patch}, fields)

    all_cli = cli.get("commands") or ()
    cli_commands = [row("cli_commands", item["name"], item, _WRAPPER_CLI)
                    for item in all_cli if matches(item["name"])]
    phases = [row("phases", item["name"], item, _WRAPPER_PHASE)
              for item in v2_doc.get("phases") or () if matches(item["name"])]
    commands = {name: row("commands", name, item, _WRAPPER_COMMAND)
                for name, item in (v2_doc.get("commands") or {}).items() if matches(name)}
    inventory = [_wrapper_fields(item, _WRAPPER_INVENTORY) for item in v2_doc.get("inventory") or ()
                 if matches(item["name"])]
    if view is not None and not (cli_commands or phases or commands or inventory):
        raise ValueError("Unknown standalone wrapper view.")
    for alias, target in (compat.get("command_aliases") or {}).items():
        if alias in commands or target not in commands:
            raise ValueError("Invalid standalone wrapper command alias.")
        commands[alias] = deepcopy(commands[target])

    selected_cli = cli_commands[0] if view is not None and cli_commands else {}
    binary = cli.get("binary", "")
    module = cli.get("module", "")
    view_module = selected_cli.get("entrypoint", "").partition(":")[0]
    if view_module and view_module != module:
        binary = (commands.get(selected_cli["name"], {}).get("argv") or [binary])[0]
        module = view_module
    fragment = v2_doc.get("claude_settings_fragment")
    public: dict[str, Any] = {}
    servers = v2_doc.get("mcp_servers")
    if servers:
        public["mcp_servers"] = {name: _wrapper_fields(item, _WRAPPER_MCP) for name, item in servers.items()}
    for section in ("launch_agents", "launch_daemons"):
        if section in compat:
            public[section] = [_wrapper_fields(item, _WRAPPER_LAUNCH) for item in compat[section]]
    if "endpoints" in compat:
        public["endpoints"] = list(compat["endpoints"])
    return build_wrapper_manifest(
        name=compat.get("name", v2_doc["name"]), package=compat.get("package", v2_doc["package"]),
        description=compat.get("description", v2_doc.get("description", "")),
        binary=compat.get("binary", binary), module=compat.get("module", module), cli_commands=cli_commands,
        phases=phases, wrapper_commands=commands or None, inventory=inventory,
        requires=_wrapper_fields({**(v2_doc.get("requires") or {}), **(compat.get("requires") or {})}, _WRAPPER_REQUIRES),
        claude_fragment=_wrapper_fields(fragment, _WRAPPER_FRAGMENT) if fragment else None,
        extra=public,
    )


def load_packaged_plugin_yaml(package: str, resource: str = "mactrl-plugin.yaml") -> dict[str, Any]:
    """Read an unexpanded v2 manifest from an installed package's resources."""
    if Path(resource).name != resource or resource in ("", ".", ".."):
        raise ValueError("Plugin resource must be a package-local file name.")
    data = yaml.safe_load(resources.files(package).joinpath(resource).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 2:
        raise ValueError("Packaged plugin resource must be a schema_version 2 mapping.")
    return data


def phase_result_dict(
    name: str | None = None,
    status: str = "ok",
    *,
    message: str = "",
    actions: Sequence[str] = (),
    warnings: Sequence[str] = (),
    exit_code: int | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical JSON-serializable phase result dictionary.

    ``name`` is optional: when provided as a non-empty string, ``"name"`` is
    included in the result; when ``None``, the compact 5-key shape used by
    phase runners (``status``, ``message``, ``actions``, ``warnings``,
    ``exit_code``) is returned. If ``status == "failed"`` and ``exit_code`` is
    ``None`` or ``0``, ``exit_code`` is normalized to ``1``.
    """
    if exit_code is None:
        code = 1 if status == "failed" else 0
    elif status == "failed" and exit_code == 0:
        code = 1
    else:
        code = int(exit_code)

    result: dict[str, Any] = {}
    if name is not None:
        result["name"] = name
    result.update(
        {
            "status": status,
            "message": message,
            "actions": list(actions),
            "warnings": list(warnings),
            "exit_code": code,
        }
    )
    if details is not None:
        result["details"] = _copy_mapping(details)
    return result


def expand_templates(
    value: Any,
    variables: Mapping[str, str],
    *,
    pattern: re.Pattern[str] | None = None,
) -> Any:
    """Recursively expand ``{name}`` placeholders across strings, lists, tuples, and mappings."""
    regex = _DEFAULT_TEMPLATE_RE if pattern is None else pattern
    if isinstance(value, str):
        if "{" not in value:
            return value
        return regex.sub(lambda match: variables.get(match.group(1), match.group(0)), value)
    if isinstance(value, list):
        return [expand_templates(item, variables, pattern=regex) for item in value]
    if isinstance(value, tuple):
        return tuple(expand_templates(item, variables, pattern=regex) for item in value)
    if isinstance(value, Mapping):
        return {key: expand_templates(item, variables, pattern=regex) for key, item in value.items()}
    return value


def resolve_managed_command(command_name: str, *, env: Mapping[str, str] | None = None) -> str:
    """Resolve a managed Layer-2 CLI path (preferring ``~/.local/bin/<name>`` then ``PATH``)."""
    source = os.environ if env is None else env
    home = Path(source.get("HOME") or Path.home())
    local_candidate = home / ".local" / "bin" / command_name
    if local_candidate.exists():
        return str(local_candidate)
    found = shutil.which(command_name, path=source.get("PATH"))
    if found:
        return str(Path(found).absolute())
    return str(local_candidate)


def claude_user_config_path(
    *,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the user-scope Claude registry path (``<CLAUDE_CONFIG_DIR>/.claude.json`` or ``<home>/.claude.json``)."""
    if config_dir is not None and str(config_dir).strip():
        return Path(config_dir).expanduser().absolute() / ".claude.json"
    source = os.environ if env is None else env
    configured = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser().absolute() / ".claude.json"
    resolved_home = Path(home) if home is not None else Path(source.get("HOME") or Path.home())
    return resolved_home.expanduser().absolute() / ".claude.json"


def _claude_json_path(env: Mapping[str, str] | None = None) -> Path:
    return claude_user_config_path(env=env)


def claude_settings_lock_path(path: Path | str) -> Path:
    """Return the canonical companion lock file path for a Claude settings file."""
    return _fs_lock_path_for(Path(path))


def claude_mcp_lock_path(
    *,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the canonical advisory lock path shared by every writer of ``.claude.json``.

    When ``config_dir`` (or ``CLAUDE_CONFIG_DIR`` in ``env``) is set, the lock lives at
    ``<config_dir>/.mp-mcp.lock``; otherwise it lives at ``<home>/.claude/.mp-mcp.lock``.
    """
    if config_dir is not None:
        return Path(config_dir).expanduser().absolute() / ".mp-mcp.lock"
    source = os.environ if env is None else env
    configured = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser().absolute() / ".mp-mcp.lock"
    resolved_home = Path(home) if home is not None else Path(source.get("HOME") or Path.home())
    return resolved_home.expanduser().absolute() / ".claude" / ".mp-mcp.lock"


def claude_mcp_ownership_path(
    *,
    config_dir: Path | str | None = None,
    state_dir: Path | str | None = None,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the canonical MCP ownership ledger path (``mcp-managed.json``) shared by CLI migration and sync."""
    if config_dir is not None and str(config_dir).strip():
        return Path(config_dir).expanduser().absolute() / CLAUDE_MCP_OWNERSHIP_FILENAME
    source = os.environ if env is None else env
    configured = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser().absolute() / CLAUDE_MCP_OWNERSHIP_FILENAME
    base = default_state_dir(
        explicit=state_dir,
        env=source,
        override_envs=("MPCLAUDE_STATE_DIR",),
        home=home,
    )
    return base.expanduser().absolute() / CLAUDE_MCP_OWNERSHIP_FILENAME


def preserve_or_tighten_mode(
    path: Path | str,
    *,
    default_mode: int = 0o600,
    max_mode: int = 0o600,
) -> int:
    """Compute a write mode that never loosens an existing file and uses ``default_mode`` for new files."""
    target = Path(path)
    try:
        st = target.stat()
    except FileNotFoundError:
        return default_mode
    return stat.S_IMODE(st.st_mode) & max_mode


def write_claude_json_locked(
    path: Path | str,
    doc: Mapping[str, Any],
    *,
    expected_digest: str | None = None,
    already_locked: bool = False,
    default_mode: int = 0o600,
    max_mode: int = 0o600,
    backup: bool = False,
) -> None:
    """Write a Claude JSON document atomically under ``claude_settings_lock_path`` while preserving/tightening mode."""
    target = Path(path)
    payload = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    def _commit() -> None:
        mode = preserve_or_tighten_mode(target, default_mode=default_mode, max_mode=max_mode)
        if backup and target.exists():
            shutil.copy2(target, target.with_name(target.name + ".bak"))
        write_file_locked(
            target,
            payload,
            mode="atomic",
            file_mode=mode,
            expected_digest=expected_digest,
            already_locked=True,
        )

    if already_locked:
        _commit()
    else:
        with file_lock(claude_settings_lock_path(target)):
            _commit()


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return parsed


def sync_claude_mcp_entry(
    *,
    server_name: str,
    mcp_spec: Mapping[str, Any],
    check: bool = False,
    uninstall: bool = False,
    claude_bin: str = "claude",
    command: str | None = None,
    runner: Callable[[Sequence[str]], ProcessResult] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Reconcile one user-scope Claude Code stdio MCP entry via ``claude mcp`` or locked JSON fallback."""
    reg_path = _claude_json_path(env)
    desired = dict(mcp_spec)
    if command:
        desired["command"] = command
    try:
        doc = _read_json_object(reg_path)
        servers = doc.get("mcpServers", {})
    except (OSError, ValueError) as exc:
        return "failed", [f"cannot read {reg_path}: {exc}"]
    if not isinstance(servers, dict):
        return "failed", [f"invalid mcpServers in {reg_path}"]

    current = servers.get(server_name)
    if check:
        if uninstall:
            return ("changed", [f"would remove {server_name}"]) if current is not None else ("ok", [])
        if current == desired:
            return "ok", []
        return "changed", [f"user-scope MCP entry {server_name} is missing or differs"]

    lock_path = claude_mcp_lock_path(env=env)
    use_cli = runner is not None or shutil.which(claude_bin) is not None
    try:
        with file_lock(lock_path):
            locked_doc = _read_json_object(reg_path)
            locked_servers = locked_doc.get("mcpServers")
            if locked_servers is None:
                locked_servers = {}
            if not isinstance(locked_servers, dict):
                return "failed", [f"invalid mcpServers in {reg_path}"]
            cur = locked_servers.get(server_name)

            if not use_cli:
                if uninstall:
                    if cur is None:
                        return "ok", []
                    locked_servers.pop(server_name, None)
                    locked_doc["mcpServers"] = locked_servers
                    write_claude_json_locked(reg_path, locked_doc, already_locked=True)
                    return "changed", [f"removed user-scope MCP entry {server_name}"]
                if cur == desired:
                    return "ok", []
                locked_servers[server_name] = desired
                locked_doc["mcpServers"] = locked_servers
                write_claude_json_locked(reg_path, locked_doc, already_locked=True)
                return "changed", [f"registered user-scope MCP entry {server_name}"]

            exec_fn = run_argv if runner is None else runner
            if uninstall:
                if cur is None:
                    return "ok", []
                res = exec_fn([claude_bin, "mcp", "remove", server_name, "--scope", "user"])
                if res.timed_out or res.returncode != 0:
                    return "failed", [f"claude mcp remove {server_name} failed"]
                return "changed", [f"removed user-scope MCP entry {server_name}"]

            if cur == desired:
                return "ok", []
            if cur is not None:
                rm = exec_fn([claude_bin, "mcp", "remove", server_name, "--scope", "user"])
                if rm.timed_out or rm.returncode != 0:
                    return "failed", [f"claude mcp remove {server_name} failed before update"]
            add = exec_fn([claude_bin, "mcp", "add-json", server_name, json.dumps(desired), "--scope", "user"])
            if add.timed_out or add.returncode != 0:
                return "failed", [f"claude mcp add-json {server_name} failed"]
            return "changed", [f"registered user-scope MCP entry {server_name}"]
    except (OSError, ValueError) as exc:
        return "failed", [f"cannot update {reg_path}: {exc}"]


def _expand_home_str(value: str, home: Path) -> str:
    if value == "~":
        return str(home)
    if value.startswith("~/"):
        return str(home / value[2:])
    return value


def _service_host_context(
    doc: Mapping[str, Any], *, profile_dir: Path, variables: Mapping[str, str], home: Path, strict: bool,
) -> tuple[SimpleNamespace, SimpleNamespace, str]:
    default_exe = home / "Applications/Workspace Host.app/Contents/MacOS/workspace-host"
    machine_raw = doc.get("machine")
    machine = expand_templates(machine_raw, variables) if isinstance(machine_raw, Mapping) else {}
    raw_host_dir = str(machine.get("host_dir") or "").strip()
    host_dir = (profile_dir / _expand_home_str(raw_host_dir, home)).resolve() if raw_host_dir else None
    machine["host_dir"] = str(host_dir) if host_dir is not None else None

    raw_host = doc.get("host")
    host_base = None
    if not isinstance(raw_host, Mapping) and host_dir is not None:
        try:
            raw_host = yaml.safe_load((host_dir / "host.yaml").read_text(encoding="utf-8"))
            host_base = host_dir
        except FileNotFoundError:
            raw_host = None
        except (OSError, ValueError, yaml.YAMLError):
            if strict:
                raise
            raw_host = None
    host_vars = {**variables, **({"host_dir": str(host_base)} if host_base is not None else {})}
    fields = expand_templates(raw_host, host_vars) if isinstance(raw_host, Mapping) else {}
    raw_anchor, raw_labels = fields.get("anchor"), fields.get("labels")
    anchor = dict(raw_anchor) if isinstance(raw_anchor, Mapping) else {}
    app = str(anchor.get("app_path") or "").strip()
    exe = str(anchor.get("executable") or "").strip()
    executable = Path(_expand_home_str(exe, home)) if exe else None
    if executable is None and app:
        exe_name = str(anchor.get("executable_name") or "workspace-host").strip() or "workspace-host"
        executable = Path(_expand_home_str(app, home)) / "Contents" / "MacOS" / exe_name
    if executable is not None and host_base is not None and not executable.is_absolute():
        executable = (host_base / executable).resolve()
    anchor["executable"] = executable or default_exe
    fields["anchor"] = SimpleNamespace(**anchor)
    fields["labels"] = SimpleNamespace(**raw_labels) if isinstance(raw_labels, Mapping) else None
    fields.setdefault("codeserver_settings", None)
    return SimpleNamespace(**machine), SimpleNamespace(**fields), str(anchor["executable"])


def iter_source_candidates(
    *, env: Mapping[str, str] | None = None, profile_source: Path | str | None = None,
    profile_dir: Path | None = None, cache_dirs: Sequence[Path | str] = (), home: Path | None = None,
    fallbacks: Sequence[Path | str] | None = None, include_default_cache: bool = True,
    accept: Callable[[Path], bool] | None = None,
) -> Iterator[Path]:
    """Yield unique accepted directories: env, profile, ordered caches, then fallbacks.

    Each cache contributes ``plugins/`` before ``source/``, newest names first.
    Default caches and the editable checkout may be opted out of independently.
    """
    source = os.environ if env is None else env
    resolved_home = home if home is not None else Path(source.get("HOME") or Path.home())

    def as_path(raw: Path | str) -> Path:
        return Path(_expand_home_str(str(raw).strip(), resolved_home)).expanduser()

    def candidates() -> Iterator[Path]:
        raw_env = (source.get("MACTRL_SOURCE_DIR") or "").strip()
        if raw_env:
            yield as_path(raw_env)
        if profile_source is not None and str(profile_source).strip():
            candidate = as_path(profile_source)
            yield profile_dir / candidate if profile_dir is not None else candidate
        bases = [as_path(p) for p in cache_dirs if str(p).strip()]
        if include_default_cache:
            bases.append(default_cache_dir(env=source, home=resolved_home))
            if home is not None:
                bases.append(default_cache_dir(env={}, home=resolved_home))
        for base in dict.fromkeys(bases):
            for subdir in ("plugins", "source"):
                try:
                    yield from sorted((base / subdir).iterdir(), key=lambda p: p.name, reverse=True)
                except OSError:
                    continue
        if fallbacks is None:
            parents = Path(__file__).resolve().parents
            if len(parents) > 4 and (parents[4] / "packages").is_dir():
                yield parents[4]
        else:
            yield from (as_path(p) for p in fallbacks)

    seen: set[Path] = set()
    for candidate in candidates():
        try:
            resolved = candidate.resolve()
            if resolved in seen or not resolved.is_dir():
                continue
            seen.add(resolved)
            if accept is None or accept(resolved):
                yield resolved
        except (OSError, RuntimeError):
            continue


def _discover_monorepo_source_dir(
    doc: Mapping[str, Any], *, profile_dir: Path, cache_dir_path: Path, env: Mapping[str, str], home: Path,
) -> Path | None:
    # The legacy service-profile loader accepts explicitly configured roots even without core assets.
    explicit = next(iter_source_candidates(env=env, profile_source=doc.get("source_dir"), profile_dir=profile_dir,
                                           home=home, fallbacks=(), include_default_cache=False), None)
    if explicit is not None:
        return explicit
    return next(iter_source_candidates(env={}, cache_dirs=(cache_dir_path,), home=home, include_default_cache=False,
                                       accept=lambda p: (p / "packages/core/pyproject.toml").is_file()), None)


@dataclass(frozen=True)
class SourceRoots:
    """Local path bases, module gates, and explicitly declared packaged fallbacks."""

    profile_dir: Path
    cache_dir: Path
    source_dir: Path | None = None
    home: Path | None = None
    enabled_modules: frozenset[str] | None = None
    packaged_sources: Mapping[str, str] | None = None


@dataclass(frozen=True)
class SourceObservation:
    """Local source status and reusable manifest or distribution identity evidence."""

    status: Literal["ready", "uncached", "disabled", "invalid"]
    name: str = ""
    manifest: dict[str, Any] | None = None
    manifest_path: Path | None = None
    plugin_dir: Path | None = None
    checkout: Path | None = None
    distribution: str | None = None
    uri: str | None = None
    error: str | None = None


_MANIFEST_FILES = ("mactrl-plugin.yaml", "mactrl-plugin.yml", "mactrl-plugin.json")
_DIST_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


def _distribution_key(name: str) -> str:
    # PyPA distribution-name normalization (also used by importlib.metadata).
    return re.sub(r"[-_.]+", "-", name).lower()


def _pypi_distribution(requirement: str) -> str:
    try:
        from packaging.requirements import Requirement
    except ImportError:
        # Minimal core installs can observe a plain distribution name without packaging.
        if not _DIST_NAME.fullmatch(requirement):
            raise ValueError("Requirement parser unavailable.") from None
        return _distribution_key(requirement)
    return _distribution_key(Requirement(requirement).name)


def _read_source_manifest(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix not in (".json", ".yaml", ".yml"):
        raise ValueError("Unsupported plugin manifest format.")
    doc = json.loads(text) if suffix == ".json" else yaml.safe_load(text)
    if not isinstance(doc, dict):
        raise ValueError("Plugin manifest must be a mapping.")
    return doc


def _locate_plugin_manifest_file(directory: Path) -> Path | None:
    return next((directory / name for name in _MANIFEST_FILES if (directory / name).is_file()), None)


def observe_plugin_source(
    declaration: Mapping[str, Any], roots: SourceRoots, purpose: Literal["load", "identity"] = "load", *,
    manifest_loader: Callable[[Path], dict[str, Any]] | None = None,
) -> SourceObservation:
    """Observe local source metadata without installing, importing plugins, or running probes.

    Disabled loads perform no I/O; identity lookups can inspect them but return
    redacted invalid observations. A caller can supply its own ABI-aware loader.
    """
    if purpose not in ("load", "identity"):
        raise ValueError("Unknown plugin source observation purpose.")
    name = str(declaration.get("name") or "").strip()
    source = str(declaration.get("source") or "").strip()
    manifest = str(declaration.get("manifest") or "").strip()
    module = declaration.get("module")
    inactive = (declaration.get("enabled", True) is False or
                (module is not None and roots.enabled_modules is not None and str(module) not in roots.enabled_modules))
    if inactive and purpose == "load":
        return SourceObservation("disabled", name)
    home = roots.home if roots.home is not None else Path.home()
    loader = _read_source_manifest if manifest_loader is None else manifest_loader

    def local(raw: str) -> Path:
        candidate = Path(_expand_home_str(raw, home)).expanduser()
        return (roots.profile_dir / candidate).resolve()

    def from_manifest(path: Path, *, checkout: Path | None = None,
                      dist: str | None = None) -> SourceObservation:
        data = loader(path)
        identity = str(data.get("name") or "").strip()
        if not identity or data.get("schema_version") not in (1, 2):
            raise ValueError("Invalid plugin manifest identity or schema version.")
        return SourceObservation("ready", identity, data, path, path.parent, checkout,
                                 dist or data.get("distribution"), None if dist else path.parent.as_uri())

    def from_directory(directory: Path, *, checkout: Path | None = None) -> SourceObservation | None:
        path = _locate_plugin_manifest_file(directory)
        if path is not None:
            return from_manifest(path, checkout=checkout)
        pyproject = directory / "pyproject.toml"
        if not pyproject.is_file():
            return None
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        project = data.get("project") or {}
        dist = project.get("name") if isinstance(project, Mapping) else None
        if not isinstance(dist, str) or not _DIST_NAME.fullmatch(dist):
            dist = directory.name
        return SourceObservation("ready", dist, {"schema_version": 1, "name": dist, "distribution": dist},
                                 plugin_dir=directory, checkout=checkout, distribution=dist, uri=directory.as_uri())

    def from_package() -> SourceObservation | None:
        package = (roots.packaged_sources or {}).get(name)
        if package is None:
            return None
        try:
            doc = load_packaged_plugin_yaml(package)
        except (ModuleNotFoundError, FileNotFoundError):
            return None
        if doc.get("name") != name:
            raise ValueError("Packaged plugin identity differs from declaration.")
        return SourceObservation("ready", name, doc)

    def from_monorepo() -> SourceObservation | None:
        if not name or roots.source_dir is None:
            return None
        if not _DIST_NAME.fullmatch(name):
            raise ValueError("Invalid plugin name.")
        packages = roots.source_dir.resolve() / "packages"
        for directory in (packages / name, packages / "integrations" / name):
            found = from_directory(directory)
            if found is not None:
                return found
        for directory in sorted(set(packages.glob("*")) | set((packages / "integrations").glob("*"))):
            try:
                found = from_directory(directory)
            except (OSError, ValueError, yaml.YAMLError):
                continue  # An unrelated package cannot invalidate the requested source.
            if found is not None and (found.name == name or (found.distribution and
                    _distribution_key(found.distribution) == _distribution_key(name))):
                return found
        return None

    try:
        if any(char in source or char in manifest for char in ("\0", "\n", "\r")):
            raise ValueError("Invalid plugin source characters.")
        if manifest:
            return from_manifest(local(manifest))
        if source.startswith("github:"):
            match = _GITHUB_SOURCE_RE.fullmatch(source)
            if match is None or ".." in source:
                raise ValueError("Invalid GitHub plugin source.")
            owner, repo, ref, subdir = match.groups()
            if subdir and (subdir.strip("/") != subdir or "//" in subdir or "." in subdir.split("/")):
                raise ValueError("Invalid GitHub plugin subdirectory.")
            checkout = roots.cache_dir.resolve() / "plugins" / f"{owner}__{repo}"
            if subdir and roots.source_dir is not None:
                found = from_directory((roots.source_dir / subdir).resolve())
                if found is not None:
                    return found
            found = from_directory((checkout / (subdir or "")).resolve(), checkout=checkout)
            uri = f"git+https://github.com/{owner}/{repo}.git@{ref or 'main'}"
            if subdir:
                uri += f"#subdirectory={subdir}"
            return (found or from_monorepo() or from_package() or
                    SourceObservation("uncached", name or (Path(subdir).name if subdir else repo), uri=uri))
        if source.startswith("pypi:"):
            dist_name = _pypi_distribution(source[5:].strip())
            try:
                dist = metadata.distribution(dist_name)
            except metadata.PackageNotFoundError:
                dist = None
            if dist is not None:
                for entry in dist.files or ():
                    if entry.name in _MANIFEST_FILES:
                        path = Path(dist.locate_file(entry)).resolve()
                        if path.is_file():
                            return from_manifest(path, dist=dist_name)
            return from_package() or SourceObservation("uncached", name or dist_name, distribution=dist_name)
        if source:
            raw = source[5:].strip() if source.startswith("path:") else source
            if not raw:
                raise ValueError("Empty plugin source path.")
            path = local(raw)
            found = from_directory(path) if source.startswith("path:") or path.is_dir() else (
                from_manifest(path) if path.is_file() else None)
            return found or from_package() or SourceObservation("invalid", name or path.name, error="missing_local_source")
        return from_monorepo() or from_package() or SourceObservation("uncached", name)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError, ImportError):
        return SourceObservation("invalid", name, error="invalid_source")


def _build_service_spec_from_raw(
    raw_entry: Mapping[str, Any],
    variables: Mapping[str, str],
    *,
    gui_default_env: Mapping[str, str],
) -> Any | None:
    """Validate and template-expand a single raw service mapping into a `ServiceSpec`."""
    from mpcore.launchd import ServiceSpec

    cleaned = {
        key: val
        for key, val in raw_entry.items()
        if key not in ("module", "anchored", "require_paths")
    }
    expanded_entry = expand_templates(cleaned, variables)
    if not isinstance(expanded_entry, dict):
        return None
    domain = str(expanded_entry.get("domain") or "gui")
    if domain == "gui" and gui_default_env:
        existing_env = expanded_entry.get("environment_variables")
        env_map = dict(existing_env) if isinstance(existing_env, Mapping) else {}
        for k, v in gui_default_env.items():
            env_map.setdefault(k, v)
        expanded_entry["environment_variables"] = env_map
    try:
        return ServiceSpec.model_validate(expanded_entry)
    except Exception:
        return None


@dataclass(frozen=True)
class LoadedServiceProfile:
    """Single-pass service profile with resolved directories, machine/host context, and raw data."""

    raw: dict[str, Any]
    profile_path: str
    state_dir: str | None
    cache_dir: str | None
    config_dir: str
    anchor_executable: str
    source_dir: str | None
    services: tuple[Any, ...]
    enabled_modules: tuple[str, ...]
    service_modules: dict[str, str]
    service_retired_labels: dict[str, list[str]]
    plugins_vars: dict[str, dict[str, str]]
    variables: dict[str, str]
    machine: SimpleNamespace
    host: SimpleNamespace


def load_service_profile_bundle(
    profile_path: Path | str | None = None, *, env: Mapping[str, str] | None = None,
    packaged_sources: Mapping[str, str] | None = None, strict: bool = False,
    raw: Mapping[str, Any] | None = None,
) -> LoadedServiceProfile | None:
    """Expand a YAML/JSON/TOML profile or use its already parsed ``raw`` mapping.

    The selected profile path anchors relative paths even if ``raw`` bypasses
    reading that file. No selected path or a non-strict missing/non-mapping file
    returns ``None``. Enabled plugins contribute inline variables without a
    manifest; services still require a locally ready manifest.
    """
    source = os.environ if env is None else env
    raw_target = None if (profile_path is not None and "{" in str(profile_path) and "}" in str(profile_path)) else profile_path
    if raw_target is None:
        raw_target = (source.get("MACTRL_PROFILE") or source.get("MACCTL_PROFILE") or "").strip() or None
    if not raw_target:
        return None
    home = Path(source.get("HOME") or Path.home())
    path = Path(_expand_home_str(str(raw_target), home)).expanduser()
    resolved_path = path.resolve()
    if raw is None:
        if not resolved_path.is_file():
            if strict:
                raise FileNotFoundError(f"Profile file not found: {path}")
            return None
        parser = {".json": json.loads, ".toml": tomllib.loads}.get(path.suffix.lower(), yaml.safe_load)
        raw = parser(resolved_path.read_text(encoding="utf-8"))
        if raw is None and not strict:
            raw = {}
    if not isinstance(raw, Mapping):
        if strict:
            raise ValueError(f"Profile must be a mapping: {resolved_path}")
        return None
    doc = dict(raw)
    profile_dir = resolved_path.parent
    base_vars = {
        "home": str(home), "local_bin": str(home / ".local" / "bin"), "python": str(home / ".local" / "bin" / "python3"),
        "brew_prefix": str(brew_prefix(env=source)), "profile": str(resolved_path),
        "profile_dir": str(profile_dir), "config_dir": str(profile_dir),
    }
    state_raw = str(doc.get("state_dir") or "")
    cache_raw = str(doc.get("cache_dir") or "")
    state_dir = _expand_home_str(expand_templates(state_raw, base_vars), home) if state_raw else ""
    cache_dir = _expand_home_str(expand_templates(cache_raw, base_vars), home) if cache_raw else ""
    cache_dir_path = Path(cache_dir) if cache_dir else default_cache_dir(env=source, home=home)
    source_dir = _discover_monorepo_source_dir(doc, profile_dir=profile_dir, cache_dir_path=cache_dir_path,
                                               env=source, home=home)
    variables = {**base_vars, "state_dir": state_dir, "cache_dir": cache_dir}
    if source_dir is not None:
        variables["source_dir"] = str(source_dir)
    machine, host, anchor_exe = _service_host_context(doc, profile_dir=profile_dir, variables=variables,
                                                      home=home, strict=strict)
    variables["anchor"] = anchor_exe

    gui_default_env = {"MACTRL_CONFIG_DIR": str(profile_dir)}
    if state_dir:
        gui_default_env["MACTRL_STATE_DIR"] = state_dir
    if cache_dir:
        gui_default_env["MACTRL_CACHE_DIR"] = cache_dir
    if source_dir is not None:
        gui_default_env["MACTRL_SOURCE_DIR"] = str(source_dir)

    enabled_modules = [str(m) for m in (doc.get("enabled_modules") or ()) if str(m).strip()]
    roots = SourceRoots(profile_dir=profile_dir, cache_dir=cache_dir_path, source_dir=source_dir, home=home,
                        enabled_modules=frozenset(enabled_modules), packaged_sources=packaged_sources)
    by_label: dict[str, Any] = {}
    service_modules: dict[str, str] = {}
    plugins_vars: dict[str, dict[str, str]] = {}

    for plugin_entry in doc.get("plugins") or ():
        if not isinstance(plugin_entry, Mapping):
            continue
        observed = observe_plugin_source(plugin_entry, roots, purpose="load")
        if observed.status == "disabled":
            continue
        manifest = observed.manifest if observed.status == "ready" else None
        plugin_name = str(plugin_entry.get("name") or observed.name).strip()
        raw_vars = {str(k): str(v) for src in ((manifest or {}).get("vars"), plugin_entry.get("vars"))
                    if isinstance(src, Mapping) for k, v in src.items()}
        expanded_vars = {k: _expand_home_str(expand_templates(v, variables), home) for k, v in raw_vars.items()}
        if plugin_name and (manifest is not None or expanded_vars):
            plugins_vars[plugin_name] = expanded_vars
        if manifest is None:
            continue
        svc_vars = {**variables, **expanded_vars, **{f"vars.{k}": v for k, v in expanded_vars.items()}}
        if plugin_name and observed.plugin_dir is not None:
            svc_vars[f"plugin_dir:{plugin_name}"] = str(observed.plugin_dir)
        plugin_mod = plugin_entry.get("module")
        for raw_svc in manifest.get("services") or ():
            if not isinstance(raw_svc, Mapping):
                continue
            spec = _build_service_spec_from_raw(raw_svc, svc_vars, gui_default_env=gui_default_env)
            if spec is None:
                continue
            by_label[spec.label] = spec
            svc_mod = raw_svc.get("module")
            eff_mod = (str(svc_mod).strip() if isinstance(svc_mod, str) and svc_mod.strip() else
                       str(plugin_mod).strip() if isinstance(plugin_mod, str) and plugin_mod.strip() else "")
            if eff_mod:
                service_modules[spec.label] = eff_mod

    for entry in doc.get("services") or ():
        if isinstance(entry, Mapping):
            spec = _build_service_spec_from_raw(entry, variables, gui_default_env=gui_default_env)
            if spec is not None:
                by_label[spec.label] = spec

    for label, mod in (doc.get("service_modules") or {}).items():
        if str(label).strip() and str(mod).strip():
            service_modules[str(label)] = str(mod)
    retired_raw = doc.get("service_retired_labels") or {}
    retired_map = {str(key): [str(v) for v in vals if str(v).strip()]
                   for key, vals in (retired_raw.items() if isinstance(retired_raw, Mapping) else ())
                   if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes))}
    ws_settings = (plugins_vars.get("claude-workspace") or {}).get("codeserver_settings")
    if ws_settings and not host.codeserver_settings:
        host.codeserver_settings = ws_settings
    return LoadedServiceProfile(
        raw=doc, profile_path=str(resolved_path), state_dir=state_dir or doc.get("state_dir"),
        cache_dir=cache_dir or doc.get("cache_dir"), config_dir=str(profile_dir), anchor_executable=anchor_exe,
        source_dir=str(source_dir) if source_dir is not None else None, services=tuple(by_label.values()),
        enabled_modules=tuple(enabled_modules), service_modules=service_modules,
        service_retired_labels=retired_map, plugins_vars=plugins_vars, variables=variables,
        machine=machine, host=host,
    )


def load_service_profile_yaml(
    profile_path: Path | str | None = None, *, env: Mapping[str, str] | None = None,
) -> Any | None:
    """Load and template-expand service declarations from a v1 or v2 profile YAML without importing mpcli."""
    bundle = load_service_profile_bundle(profile_path, env=env)
    if bundle is None:
        return None
    return SimpleNamespace(
        state_dir=bundle.state_dir, cache_dir=bundle.cache_dir, config_dir=bundle.config_dir,
        services=list(bundle.services), enabled_modules=list(bundle.enabled_modules),
        service_modules=bundle.service_modules, service_retired_labels=bundle.service_retired_labels,
        profile_path=bundle.profile_path, anchor_executable=bundle.anchor_executable,
        plugins_vars=bundle.plugins_vars,
    )
