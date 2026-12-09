"""Pure-data plugin manifest, template expansion, and Claude MCP registration helpers for standalone wrappers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any

from mpcore.fs import _lock_path_for as _fs_lock_path_for, file_lock, write_file_locked
from mpcore.paths import cache_dir as default_cache_dir, state_dir as default_state_dir
from mpcore.process import ProcessResult, run_argv

SCHEMA_VERSION = 1
CLAUDE_MCP_OWNERSHIP_FILENAME = "mcp-managed.json"
_DEFAULT_TEMPLATE_RE = re.compile(r"\{([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?)\}")
_GITHUB_SOURCE_RE = re.compile(
    r"^github:([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)(?:@([^#\s]+))?(?:#([A-Za-z0-9._/-]+))?$"
)

__all__ = [
    "CLAUDE_MCP_OWNERSHIP_FILENAME",
    "SCHEMA_VERSION",
    "build_wrapper_manifest",
    "claude_mcp_lock_path",
    "claude_mcp_ownership_path",
    "claude_settings_lock_path",
    "claude_user_config_path",
    "expand_templates",
    "load_service_profile_yaml",
    "phase_result_dict",
    "preserve_or_tighten_mode",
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


def _default_brew_prefix(env: Mapping[str, str]) -> str:
    configured = (env.get("MACTRL_BREW_PREFIX") or env.get("HOMEBREW_PREFIX") or "").strip()
    if configured:
        return configured
    return "/opt/homebrew" if Path("/opt/homebrew").is_dir() else "/usr/local"


def _expand_home_str(value: str, home: Path) -> str:
    if value == "~":
        return str(home)
    if value.startswith("~/"):
        return str(home / value[2:])
    return value


def _discover_anchor_executable(
    doc: Mapping[str, Any],
    *,
    profile_dir: Path,
    base_vars: Mapping[str, str],
    home: Path,
) -> str:
    """Resolve the TCC anchor executable from profile `host` or `<machine.host_dir>/host.yaml`."""
    import yaml

    default_exe = str(home / "Applications" / "Workspace Host.app" / "Contents" / "MacOS" / "workspace-host")
    host_doc: Mapping[str, Any] | None = doc.get("host") if isinstance(doc.get("host"), Mapping) else None
    host_dir_path: Path | None = None
    if host_doc is None:
        machine = doc.get("machine") if isinstance(doc.get("machine"), Mapping) else None
        raw_host_dir = str((machine or {}).get("host_dir") or "").strip()
        if raw_host_dir:
            expanded = _expand_home_str(expand_templates(raw_host_dir, base_vars), home)
            candidate = Path(expanded)
            if not candidate.is_absolute():
                candidate = (profile_dir / candidate).resolve()
            host_dir_path = candidate
            host_yaml = candidate / "host.yaml"
            if host_yaml.is_file():
                try:
                    loaded = yaml.safe_load(host_yaml.read_text(encoding="utf-8"))
                    if isinstance(loaded, Mapping):
                        host_doc = loaded
                except (OSError, ValueError):
                    host_doc = None
    if not isinstance(host_doc, Mapping):
        return default_exe
    anchor_doc = host_doc.get("anchor")
    if not isinstance(anchor_doc, Mapping):
        return default_exe
    app_raw = str(anchor_doc.get("app_path") or "").strip()
    exe_name = str(anchor_doc.get("executable_name") or "workspace-host").strip() or "workspace-host"
    if not app_raw:
        return default_exe
    host_vars = {**base_vars, **({"host_dir": str(host_dir_path)} if host_dir_path is not None else {})}
    app_expanded = _expand_home_str(expand_templates(app_raw, host_vars), home)
    app_path = Path(app_expanded)
    if not app_path.is_absolute() and host_dir_path is not None:
        app_path = (host_dir_path / app_path).resolve()
    return str(app_path / "Contents" / "MacOS" / exe_name)


def _discover_monorepo_source_dir(
    doc: Mapping[str, Any],
    *,
    profile_dir: Path,
    cache_dir_path: Path,
    env: Mapping[str, str],
    home: Path,
) -> Path | None:
    """Discover the MaCtrl monorepo checkout containing `packages/core/pyproject.toml`."""
    raw_env = (env.get("MACTRL_SOURCE_DIR") or "").strip()
    if raw_env:
        cand = Path(_expand_home_str(raw_env, home)).expanduser().resolve()
        if cand.is_dir():
            return cand
    raw_profile = str(doc.get("source_dir") or "").strip()
    if raw_profile:
        cand = Path(_expand_home_str(raw_profile, home)).expanduser()
        if not cand.is_absolute():
            cand = (profile_dir / cand).resolve()
        else:
            cand = cand.resolve()
        if cand.is_dir():
            return cand
    for subdir in ("plugins", "source"):
        root = cache_dir_path / subdir
        if not root.is_dir():
            continue
        try:
            for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
                if entry.is_dir() and (entry / "packages" / "core" / "pyproject.toml").is_file():
                    return entry.resolve()
        except OSError:
            continue
    # Fallback to the live monorepo checkout hosting mpcore when running from editable/source layout.
    try:
        dev_root = Path(__file__).resolve().parents[4]
        if (dev_root / "packages" / "core" / "pyproject.toml").is_file():
            return dev_root
    except IndexError:
        pass
    return None


def _locate_plugin_manifest_file(
    entry: Mapping[str, Any],
    *,
    profile_dir: Path,
    cache_dir_path: Path,
    source_dir: Path | None,
    home: Path,
) -> Path | None:
    """Locate `mactrl-plugin.yaml` for one profile `plugins:` entry."""
    manifest_raw = entry.get("manifest")
    if isinstance(manifest_raw, str) and manifest_raw.strip():
        cand = Path(_expand_home_str(manifest_raw.strip(), home)).expanduser()
        if not cand.is_absolute():
            cand = (profile_dir / cand).resolve()
        if cand.is_file():
            return cand

    source = str(entry.get("source") or "").strip()
    if source.startswith("path:"):
        raw_dir = source[5:].strip()
        cand_dir = Path(_expand_home_str(raw_dir, home)).expanduser()
        if not cand_dir.is_absolute():
            cand_dir = (profile_dir / cand_dir).resolve()
        cand = cand_dir / "mactrl-plugin.yaml"
        if cand.is_file():
            return cand
    elif source.startswith("github:"):
        match = _GITHUB_SOURCE_RE.fullmatch(source)
        if match is not None:
            owner, repo, _ref, subdir = match.groups()
            checkout = cache_dir_path / "plugins" / f"{owner}__{repo}"
            if subdir:
                if source_dir is not None:
                    cand = (source_dir / subdir / "mactrl-plugin.yaml").resolve()
                    if cand.is_file():
                        return cand
                cand = (checkout / subdir / "mactrl-plugin.yaml").resolve()
                if cand.is_file():
                    return cand
            else:
                cand = (checkout / "mactrl-plugin.yaml").resolve()
                if cand.is_file():
                    return cand
    elif source:
        direct = Path(_expand_home_str(source, home)).expanduser()
        if not direct.is_absolute():
            direct = (profile_dir / direct).resolve()
        cand = direct / "mactrl-plugin.yaml" if direct.is_dir() else direct
        if cand.is_file():
            return cand

    name = str(entry.get("name") or "").strip()
    if name and source_dir is not None:
        import yaml

        packages_root = source_dir / "packages"
        if packages_root.is_dir():
            for mf in sorted(packages_root.rglob("mactrl-plugin.yaml")):
                try:
                    data = yaml.safe_load(mf.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, Mapping) and str(data.get("name") or "").strip() == name:
                    return mf
    return None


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


def load_service_profile_yaml(
    profile_path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Any | None:
    """Load and template-expand service declarations from a v1 or v2 profile YAML without importing mpcli."""
    from types import SimpleNamespace
    import yaml

    source = os.environ if env is None else env
    raw = profile_path
    if raw is not None and ("{" in str(raw) and "}" in str(raw)):
        raw = None
    if raw is None:
        raw = source.get("MACTRL_PROFILE") or source.get("MACCTL_PROFILE") or None
    if not raw:
        return None
    home = Path(source.get("HOME") or Path.home())
    path = Path(_expand_home_str(str(raw), home)).expanduser()
    if not path.is_file():
        return None
    resolved_path = path.resolve()
    doc = yaml.safe_load(resolved_path.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        return None

    home_str = str(home)
    profile_dir = resolved_path.parent
    base_vars = {
        "home": home_str,
        "local_bin": str(home / ".local" / "bin"),
        "python": str(home / ".local" / "bin" / "python3"),
        "brew_prefix": _default_brew_prefix(source),
        "profile": str(resolved_path),
        "profile_dir": str(profile_dir),
        "config_dir": str(profile_dir),
    }
    state_raw = str(doc.get("state_dir") or "")
    cache_raw = str(doc.get("cache_dir") or "")
    state_dir = _expand_home_str(expand_templates(state_raw, base_vars), home) if state_raw else ""
    cache_dir = _expand_home_str(expand_templates(cache_raw, base_vars), home) if cache_raw else ""
    cache_dir_path = Path(cache_dir) if cache_dir else default_cache_dir(env=source, home=home)
    anchor_exe = _discover_anchor_executable(doc, profile_dir=profile_dir, base_vars=base_vars, home=home)
    source_dir = _discover_monorepo_source_dir(
        doc,
        profile_dir=profile_dir,
        cache_dir_path=cache_dir_path,
        env=source,
        home=home,
    )
    variables: dict[str, str] = {
        **base_vars,
        "state_dir": state_dir,
        "cache_dir": cache_dir,
        "anchor": anchor_exe,
    }
    if source_dir is not None:
        variables["source_dir"] = str(source_dir)

    gui_default_env: dict[str, str] = {}
    if state_dir:
        gui_default_env["MACTRL_STATE_DIR"] = state_dir
    if cache_dir:
        gui_default_env["MACTRL_CACHE_DIR"] = cache_dir
    gui_default_env["MACTRL_CONFIG_DIR"] = str(profile_dir)
    if source_dir is not None:
        gui_default_env["MACTRL_SOURCE_DIR"] = str(source_dir)

    enabled_modules = [str(m) for m in (doc.get("enabled_modules") or ()) if str(m).strip()]
    enabled_set = set(enabled_modules)
    by_label: dict[str, Any] = {}
    label_order: list[str] = []
    service_modules: dict[str, str] = {}
    plugins_vars: dict[str, dict[str, str]] = {}

    for plugin_entry in doc.get("plugins") or ():
        if not isinstance(plugin_entry, Mapping):
            continue
        if plugin_entry.get("enabled", True) is False:
            continue
        plugin_mod = plugin_entry.get("module")
        if plugin_mod is not None and str(plugin_mod) not in enabled_set:
            continue
        manifest_file = _locate_plugin_manifest_file(
            plugin_entry,
            profile_dir=profile_dir,
            cache_dir_path=cache_dir_path,
            source_dir=source_dir,
            home=home,
        )
        if manifest_file is None:
            continue
        try:
            manifest_doc = yaml.safe_load(manifest_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest_doc, Mapping):
            continue
        plugin_name = str(plugin_entry.get("name") or manifest_doc.get("name") or manifest_file.parent.name).strip()
        raw_vars: dict[str, str] = {}
        for var_src in (manifest_doc.get("vars"), plugin_entry.get("vars")):
            if isinstance(var_src, Mapping):
                for k, v in var_src.items():
                    raw_vars[str(k)] = str(v)
        expanded_vars = {
            k: _expand_home_str(expand_templates(v, variables), home)
            for k, v in raw_vars.items()
        }
        if plugin_name:
            plugins_vars[plugin_name] = expanded_vars
        svc_vars = {
            **variables,
            **expanded_vars,
            **{f"vars.{k}": v for k, v in expanded_vars.items()},
        }
        if plugin_name:
            svc_vars[f"plugin_dir:{plugin_name}"] = str(manifest_file.parent)
        for raw_svc in manifest_doc.get("services") or ():
            if not isinstance(raw_svc, Mapping):
                continue
            spec = _build_service_spec_from_raw(raw_svc, svc_vars, gui_default_env=gui_default_env)
            if spec is None:
                continue
            if spec.label not in by_label:
                label_order.append(spec.label)
            by_label[spec.label] = spec
            svc_mod = raw_svc.get("module")
            eff_mod = str(svc_mod).strip() if isinstance(svc_mod, str) and svc_mod.strip() else (
                str(plugin_mod).strip() if isinstance(plugin_mod, str) and plugin_mod.strip() else ""
            )
            if eff_mod:
                service_modules[spec.label] = eff_mod

    for entry in doc.get("services") or ():
        if isinstance(entry, Mapping):
            spec = _build_service_spec_from_raw(entry, variables, gui_default_env=gui_default_env)
            if spec is None:
                continue
            if spec.label not in by_label:
                label_order.append(spec.label)
            by_label[spec.label] = spec

    for label, mod in (doc.get("service_modules") or {}).items():
        if str(label).strip() and str(mod).strip():
            service_modules[str(label)] = str(mod)

    retired_raw = doc.get("service_retired_labels") or {}
    retired_map: dict[str, list[str]] = {}
    if isinstance(retired_raw, Mapping):
        for key, vals in retired_raw.items():
            if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
                retired_map[str(key)] = [str(v) for v in vals if str(v).strip()]

    return SimpleNamespace(
        state_dir=state_dir or doc.get("state_dir"),
        cache_dir=cache_dir or doc.get("cache_dir"),
        config_dir=str(profile_dir),
        services=[by_label[label] for label in label_order],
        enabled_modules=enabled_modules,
        service_modules=service_modules,
        service_retired_labels=retired_map,
        profile_path=str(resolved_path),
        anchor_executable=anchor_exe,
        plugins_vars=plugins_vars,
    )
