"""``bundle_settings.explainer`` schema and the child environment of the native Claude CLI."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator, model_validator

from mpcore.credentials import CredentialBroker, SecretRef

BUNDLE_NAME = "explainer"
EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]

# Non-secret keys forwarded from the Claude settings file ``env`` map into the explainer child, so
# the gateway URL, model routes, timeouts and opt-outs stay in lockstep with interactive sessions.
MANAGED_SETTINGS_ENV_KEYS: tuple[str, ...] = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
    "CLAUDE_CODE_GATEWAY_HINT_HEADERS",
    "API_TIMEOUT_MS",
    "MCP_TOOL_TIMEOUT",
    "CLAUDE_STREAM_IDLE_TIMEOUT_MS",
    "API_FORCE_IDLE_TIMEOUT",
    "DISABLE_AUTOUPDATER",
    "DISABLE_ERROR_REPORTING",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
    "CLAUDE_CODE_AUTO_MODE_SERVER",
    "CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "MACTRL_UCP_EGRESS_PROXY",
    "NODE_EXTRA_CA_CERTS",
)
NATIVE_MODEL_ALIASES: tuple[str, ...] = ("fable", "opus", "sonnet", "haiku")
NATIVE_EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_DEFAULT_ROUTES = {"fable": "high-reasoning", "opus": "reasoning", "sonnet": "general-strong", "haiku": "general-fast"}
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_SECRET_SHAPED_RE = re.compile(r"(TOKEN|SECRET|KEY|PASSWORD|PASSWD|COOKIE|CREDENTIAL)", re.I)
EXTERNAL_MCP_SERVER_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
EXTERNAL_MCP_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
EXPLAIN_TOOLS_SERVER_NAME = "ExplainTools"


class _ChildEnvSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    env: dict[str, str] = Field(default_factory=dict)
    secret_env: dict[str, SecretRef] = Field(default_factory=dict)

    @field_validator("secret_env", "env")
    @classmethod
    def _env_names(cls, value: dict[str, Any]) -> dict[str, Any]:
        for name in value:
            if not _ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"Invalid environment variable name: {name!r}")
        return value

    @field_validator("env")
    @classmethod
    def _no_literal_secrets(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if _SECRET_SHAPED_RE.search(name):
                raise ValueError(f"{name} looks like a secret; declare it under secret_env as a SecretRef.")
        return value


class ExternalMcpServer(_ChildEnvSettings):
    """An opt-in MCP server; environment overrides and references apply only to stdio."""

    type: Literal["stdio", "http", "sse"] = "stdio"
    command: str = ""
    args: list[str] = Field(default_factory=list)
    url: str = ""
    allowed_tools: list[str] = Field(default_factory=lambda: ["*"], min_length=1)
    enabled: bool = True

    @field_validator("allowed_tools")
    @classmethod
    def _tool_names(cls, value: list[str]) -> list[str]:
        if any(tool != "*" and not EXTERNAL_MCP_TOOL_NAME_RE.fullmatch(tool) for tool in value):
            raise ValueError("allowed_tools must contain only '*' or MCP tool identifiers.")
        return value

    @model_validator(mode="after")
    def _validate_transport(self) -> ExternalMcpServer:
        if self.type == "stdio":
            if not self.command.strip():
                raise ValueError("stdio MCP servers require a non-empty command.")
        else:
            try:
                if not self.url.startswith(("http://", "https://")):
                    raise ValueError
                AnyHttpUrl(self.url)
            except ValueError:
                raise ValueError("HTTP and SSE MCP servers require a valid http:// or https:// URL.") from None
            if self.env or self.secret_env:
                raise ValueError("env and secret_env are only supported for stdio MCP servers.")
        return self


class LeanSettings(BaseModel):
    """Lean toolchain used by snippet verification."""

    model_config = ConfigDict(extra="forbid")

    executable: str = "lean"
    sandbox_dir: Path | None = None
    project_roots: list[Path] = Field(default_factory=list)


class ExplainerSettings(_ChildEnvSettings):
    """Typed ``bundle_settings.explainer`` section; secrets appear only as SecretRef declarations."""

    claude_bin: str = "claude"
    claude_config_dir: Path | None = None
    claude_settings_file: Path | None = None
    model_alias: Literal["fable", "opus", "sonnet", "haiku"] = "opus"
    effort: EffortLevel = "xhigh"
    idle_timeout_s: float = Field(default=1800.0, gt=0, allow_inf_nan=False)
    turn_timeout_s: float = Field(default=1800.0, gt=0, allow_inf_nan=False)
    tools_mcp: bool = True
    tools_python: str | None = None
    system_prompt_file: Path | None = None
    reply_language: str = ""
    concept_hook_key_file: Path | None = None
    concept_classifier_url: str = ""
    pin_binary: bool = True
    lean: LeanSettings = Field(default_factory=LeanSettings)
    external_mcp_servers: dict[str, ExternalMcpServer] = Field(default_factory=dict)

    @field_validator("external_mcp_servers")
    @classmethod
    def _mcp_server_names(cls, value: dict[str, ExternalMcpServer]) -> dict[str, ExternalMcpServer]:
        names = {EXPLAIN_TOOLS_SERVER_NAME.casefold()}
        for name in value:
            if not EXTERNAL_MCP_SERVER_NAME_RE.fullmatch(name):
                raise ValueError(f"Invalid external MCP server name: {name!r}")
            folded = name.casefold()
            if folded in names:
                raise ValueError(f"Reserved or duplicate external MCP server name: {name!r}")
            names.add(folded)
        return value


def load_explainer_settings(config: Any) -> ExplainerSettings:
    """Validate ``bundle_settings.explainer`` from a workspace configuration object."""
    raw = (getattr(config, "bundle_settings", None) or {}).get(BUNDLE_NAME, {})
    return ExplainerSettings.model_validate(dict(raw or {}))


def read_managed_settings_env(settings_file: Path | None) -> dict[str, str]:
    """Read the non-secret managed keys from a Claude settings file ``env`` map (missing file: empty)."""
    if settings_file is None:
        return {}
    try:
        data = json.loads(Path(settings_file).expanduser().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"Unreadable Claude settings file: {type(exc).__name__}") from None
    raw_env = data.get("env") if isinstance(data, dict) else None
    if not isinstance(raw_env, dict):
        return {}
    out: dict[str, str] = {}
    for key in MANAGED_SETTINGS_ENV_KEYS:
        value = raw_env.get(key)
        if isinstance(value, (str, int, float, bool)) and str(value) != "":
            out[key] = str(value)
    return out


def resolve_secret_env(refs: Mapping[str, SecretRef], broker: CredentialBroker) -> dict[str, str]:
    """Resolve declared secret environment variables; a missing secret is omitted, never invented."""
    out: dict[str, str] = {}
    for name, ref in refs.items():
        value = broker.resolve(ref)
        if value is not None:
            out[name] = value.reveal()
    return out


def native_model_catalog(managed_env: Mapping[str, str]) -> list[dict[str, str]]:
    """Return the four native model aliases with their gateway route and model names."""
    catalog: list[dict[str, str]] = []
    for alias in NATIVE_MODEL_ALIASES:
        upper = alias.upper()
        route = managed_env.get(f"ANTHROPIC_DEFAULT_{upper}_MODEL_NAME", _DEFAULT_ROUTES[alias])
        model = managed_env.get(f"ANTHROPIC_DEFAULT_{upper}_MODEL", route)
        catalog.append({"alias": alias, "route": route, "model": model, "label": f"{route} ({alias})"})
    return catalog


def alias_route(alias: str, managed_env: Mapping[str, str] | None = None) -> str:
    """Return the gateway route name of a native model alias."""
    env = managed_env or {}
    return env.get(f"ANTHROPIC_DEFAULT_{alias.upper()}_MODEL_NAME", _DEFAULT_ROUTES.get(alias, alias))


def default_tools_python() -> str:
    """Return the interpreter that runs the ExplainTools MCP server child."""
    import sys

    return sys.executable or os.environ.get("PYTHON", "python3")
