"""Build the explainer's real runtime, tools server, delivery and persisted UI config from settings."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import secrets
import shutil
from typing import Any
import uuid

from mpcore.credentials import CredentialBroker
from mpcore.fs import write_file_locked
from mpexplainer.runtime import (
    COMPUTE_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT, ClaudeExplainRuntime, ExplainRuntimeConfig,
    IcloudContextFormatter, IcloudMaterializer,
)
from mpexplainer.settings import (
    EXPLAIN_TOOLS_SERVER_NAME, NATIVE_EFFORT_LEVELS, NATIVE_MODEL_ALIASES, ExplainerSettings,
    default_tools_python, resolve_secret_env,
)
from mpexplainer.tools_mcp import ExplainToolsConfig

EventCallback = Callable[[dict[str, Any]], None]

# Persisted user-facing switches (legacy ``explain_config.json`` keys) and their defaults.
UI_CONFIG_DEFAULTS: dict[str, Any] = {
    "search_enabled": True,
    "multi_agent_enabled": True,
    "compaction_enabled": True,
    "lean_auto": "auto",
    "auto_handoff": False,
    "concept_auto_handoff": False,
    "knowledge_mcp": False,
    "peer_inquiry_enabled": False,
}
_RUNTIME_KEYS = ("search_enabled", "multi_agent_enabled", "compaction_enabled", "lean_auto", "knowledge_mcp",
                 "peer_inquiry_enabled")
_HOOK_KEY_MIN_CHARS = 32
# Legacy configs may store the gateway route name instead of the native alias.
ROUTE_ALIASES = {"high-reasoning": "fable", "reasoning": "opus", "general-strong": "sonnet", "general-fast": "haiku"}


def normalize_ui_config(raw: Mapping[str, Any], settings: ExplainerSettings) -> dict[str, Any]:
    """Apply legacy semantics to a persisted config map: unknown or invalid values fall back to defaults."""
    out = dict(UI_CONFIG_DEFAULTS)
    alias = str(raw.get("model_alias") or raw.get("main_route") or "").strip().lower()
    alias = ROUTE_ALIASES.get(alias, alias)
    out["model_alias"] = alias if alias in NATIVE_MODEL_ALIASES else settings.model_alias
    effort = raw.get("main_effort") or raw.get("effort")
    out["main_effort"] = effort if effort in NATIVE_EFFORT_LEVELS else settings.effort
    for key in ("search_enabled", "multi_agent_enabled", "compaction_enabled"):
        out[key] = raw.get(key) is not False
    for key in ("auto_handoff", "concept_auto_handoff", "knowledge_mcp", "peer_inquiry_enabled"):
        out[key] = raw.get(key) is True
    if raw.get("lean_auto") in ("auto", "always", "off"):
        out["lean_auto"] = raw["lean_auto"]
    return out


def load_ui_config(path: Path, settings: ExplainerSettings) -> dict[str, Any]:
    """Read the persisted explainer switches; a missing file yields defaults, a corrupt one raises."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"Explainer config file is unreadable: {type(exc).__name__}") from None
    return normalize_ui_config(raw if isinstance(raw, dict) else {}, settings)


def save_ui_config(path: Path, values: Mapping[str, Any]) -> None:
    """Atomically persist the explainer switches (mode 0600)."""
    payload = {key: values[key] for key in ("model_alias", "main_effort", *UI_CONFIG_DEFAULTS) if key in values}
    write_file_locked(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
                      mode="atomic", file_mode=0o600)


def ui_config_from_runtime(cfg: ExplainRuntimeConfig) -> dict[str, Any]:
    """Derive the switch map from an explicitly constructed runtime configuration."""
    out = dict(UI_CONFIG_DEFAULTS)
    out.update({key: getattr(cfg, key) for key in _RUNTIME_KEYS})
    out["model_alias"] = cfg.model_alias
    out["main_effort"] = cfg.effort
    return out


def runtime_updates_from_ui(values: Mapping[str, Any]) -> dict[str, Any]:
    """Map persisted switches onto ExplainRuntimeConfig fields."""
    updates = {key: values[key] for key in _RUNTIME_KEYS if key in values}
    if "model_alias" in values:
        updates["model_alias"] = values["model_alias"]
    if "main_effort" in values:
        updates["effort"] = values["main_effort"]
    return updates


def ensure_hook_key(path: Path) -> bytes:
    """Create the concept-hook HMAC key once (0600, 32 random bytes hex) and return its ASCII bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secrets.token_hex(32) + "\n")
    os.chmod(path, 0o600)
    text = path.read_text(encoding="ascii").strip()
    if len(text) < _HOOK_KEY_MIN_CHARS:
        raise ValueError("Concept hook key file is too short.")
    return text.encode("ascii")


def system_prompt_for(settings: ExplainerSettings) -> str:
    """Return the explainer system prompt with the optional reply-language rule."""
    prompt = (
        settings.system_prompt_file.expanduser().read_text(encoding="utf-8")
        if settings.system_prompt_file is not None else DEFAULT_SYSTEM_PROMPT
    )
    if settings.reply_language.strip():
        prompt += f"\n5. Reply in {settings.reply_language.strip()} unless the user writes in another language.\n"
    return prompt


def compute_system_prompt_for(settings: ExplainerSettings) -> str:
    """Return the dedicated compute notebook system prompt with the optional reply-language rule."""
    prompt = COMPUTE_SYSTEM_PROMPT
    if settings.reply_language.strip():
        prompt += f"\n4. Reply in {settings.reply_language.strip()} unless the user writes in another language.\n"
    return prompt


def _package_roots() -> list[str]:
    import mpcompute
    import mpcore
    import mpexplainer
    import mpknowledge
    import mptranscripts

    roots: list[str] = []
    for module in (mpcore, mpexplainer, mptranscripts, mpknowledge, mpcompute):
        root = str(Path(module.__file__).resolve().parent.parent)
        if root not in roots:
            roots.append(root)
    return roots


def tools_server_entry(settings: ExplainerSettings, config_file: Path) -> dict[str, Any]:
    """Return the ``mcpServers.ExplainTools`` entry that launches the tools server child."""
    return {
        "command": settings.tools_python or default_tools_python(),
        "args": ["-m", "mpexplainer.tools_mcp", "--config", str(config_file)],
        "env": {"PYTHONPATH": os.pathsep.join(_package_roots())},
    }


def build_external_mcp_servers(
    settings: ExplainerSettings, broker: CredentialBroker | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[str, ...]]]:
    """Project enabled declarations into native MCP config and tool rules without starting servers."""
    servers: dict[str, dict[str, Any]] = {}
    allowlist: dict[str, tuple[str, ...]] = {}
    for name, server in settings.external_mcp_servers.items():
        if not server.enabled:
            continue
        entry: dict[str, Any] = {"type": server.type}
        if server.type == "stdio":
            entry.update(command=server.command, args=list(server.args))
            env = dict(server.env)
            if broker is not None:
                env.update(resolve_secret_env(server.secret_env, broker))
            if env:
                entry["env"] = env
        else:
            entry["url"] = server.url
        servers[name] = entry
        allowlist[name] = tuple(sorted({tool.strip() for tool in server.allowed_tools if tool.strip()}))
    return servers, allowlist


def write_tools_config(path: Path, tools_config: ExplainToolsConfig) -> None:
    """Persist the tools server configuration (mode 0600, references only, no secret values)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    write_file_locked(path, tools_config.model_dump_json(indent=2).encode("utf-8"), mode="atomic", file_mode=0o600)


ReleaseLeaseFactory = Callable[[str, Path, Path], Any]


def default_release_lease_factory() -> ReleaseLeaseFactory | None:
    """Return a ReleaseLeaseFactory backed by ``mpclaude.session_supervisor_claude.claude_release_lease``."""
    try:
        from mpclaude.session_supervisor_claude import claude_release_lease
    except ImportError:
        return None

    def _factory(source: str, root: Path, cwd: Path) -> Any:
        return claude_release_lease(source, root, cwd=cwd)

    return _factory


def make_release_lease(
    claude_bin: str,
    root: Path,
    *,
    cwd: Path,
    release_lease_factory: ReleaseLeaseFactory | None = None,
) -> tuple[Any | None, str]:
    """Return ``(lease, "")`` pinning the installed Claude CLI, or ``(None, reason)`` when pinning is unavailable."""
    source = claude_bin if os.path.isabs(claude_bin) else shutil.which(claude_bin)
    if not source:
        return None, "claude_binary_not_found"
    if release_lease_factory is None:
        return None, "release_lease_unavailable"
    return release_lease_factory(source, root, cwd), ""


def build_runtime(
    settings: ExplainerSettings,
    runtime_config: ExplainRuntimeConfig,
    *,
    tools_config: ExplainToolsConfig | None,
    on_event: EventCallback | None,
    eid: str = "main",
    system_prompt: str | None = None,
    broker: CredentialBroker | None = None,
    pin_root: Path | None = None,
    icloud_materializer: IcloudMaterializer | None = None,
    icloud_context_formatter: IcloudContextFormatter | None = None,
    release_lease_factory: ReleaseLeaseFactory | None = None,
) -> ClaudeExplainRuntime:
    """Construct the persistent native Claude CLI runtime with the configured MCP servers attached."""
    external_servers, allowlist = build_external_mcp_servers(settings, broker)
    if allowlist and "external_mcp_allowlist" not in runtime_config.model_fields_set:
        runtime_config = runtime_config.model_copy(update={"external_mcp_allowlist": allowlist})
    mcp_servers = {}
    if settings.tools_mcp and tools_config is not None:
        config_file = Path(os.path.realpath(runtime_config.cache_dir)) / "explain-runtime" / "tools-config.json"
        write_tools_config(config_file, tools_config)
        mcp_servers[EXPLAIN_TOOLS_SERVER_NAME] = tools_server_entry(settings, config_file)
    mcp_servers.update(external_servers)
    lease, unavailable = None, ""
    if settings.pin_binary and pin_root is not None:
        lease, unavailable = make_release_lease(
            runtime_config.claude_bin,
            pin_root,
            cwd=Path(os.path.realpath(runtime_config.cache_dir)) / "explain-cwd",
            release_lease_factory=release_lease_factory,
        )
    return ClaudeExplainRuntime(
        runtime_config,
        eid=eid,
        on_event=on_event,
        mcp_servers=mcp_servers,
        system_prompt=system_prompt if system_prompt is not None else system_prompt_for(settings),
        env_overrides=settings.env,
        secret_env=settings.secret_env,
        broker=broker,
        release_lease=lease,
        pin_unavailable=unavailable,
        icloud_materializer=icloud_materializer,
        icloud_context_formatter=icloud_context_formatter,
    )


def make_inbox_sender(locator: Any) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Return a blocking remediation sender delivering into the target session's verified inbox."""
    from mptranscripts.inbox import InboxError, deliver_inbox_message, verify_inbox_registration

    def send(payload: dict[str, Any]) -> dict[str, Any]:
        sid = str(payload.get("target_sid") or "").strip()
        live = locator.resolve_live_session(sid) if sid else None
        if not live:
            return {"ok": False, "status": "session_offline", "detail": "The source session is offline."}
        expected = payload.get("expected_identity")
        try:
            started = verify_inbox_registration(locator.config_dir, live)
            if expected is not None and (live.get("pid"), started) != tuple(expected):
                return {"ok": False, "status": "receiver_identity_changed",
                        "detail": "The source session process changed; the old draft is not delivered."}
            return deliver_inbox_message(
                locator.config_dir, live, str(payload["notice"]), str(uuid.uuid4()), expected_start=started,
            )
        except InboxError as exc:
            return {"ok": False, "status": "deliver_failed", "detail": str(exc)}

    return send
