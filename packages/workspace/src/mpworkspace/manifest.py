"""Pure-data standalone wrapper manifest for ``mpworkspace`` (Claude Workbench + code-server).

Nothing in this module performs I/O or imports external packages. ``wrapper_manifest()``
returns a JSON-serializable schema_version 1 dictionary so ``mpworkspace`` works standalone
and plugs into any generic wrapper via ``workspace-ctl --wrapper-manifest``.
"""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import build_wrapper_manifest

WORKSPACE_SERVICE_SUFFIX = "workspace"
WORKSPACE_DEFAULT_LABEL = "org.macos-platform.workspace"
CODESERVER_SERVICE_SUFFIX = "codeserver"
CODESERVER_DEFAULT_LABEL = "org.macos-platform.codeserver"

_CLI_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "workspace",
        "entrypoint": "mpworkspace.commands:macctl_command",
        "usage": "workspace [--profile PATH] [passwd | status | restart | serve | vendor | uninstall | test | codeserver | ios-voice | --wrapper-manifest]",
    },
    {
        "name": "codeserver",
        "entrypoint": "mpworkspace.commands:macctl_command",
        "usage": "codeserver [--profile PATH] [install | check | uninstall | purge] [--settings PATH] [--dry-run]",
    },
    {
        "name": "ios-voice",
        "entrypoint": "mpworkspace.commands:macctl_command",
        "usage": "ios-voice [--script PATH] [doctor | status | configure | open | xcodegen | build | install | catalyst-check | help] [args...]",
    },
)

_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "codeserver",
        "entrypoint": "mpworkspace.codeserver:run_codeserver_phase",
        "kind": "step",
        "title": "code-server rolling update",
        "description": "Native code-server rolling update and LaunchAgent reconciliation",
        "argv": ["workspace-ctl", "codeserver", "install", "--profile", "{profile}", "--settings", "{codeserver_settings}"],
        "when_installed": "workspace-ctl",
        "after": ["host", "python", "colab-keepalive"],
        "before": ["services", "restart-stale"],
        "dry_run_args": ["--dry-run"],
        "json_args": [],
    },
)

_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    "workspace": {
        "argv": ["workspace-ctl", "workspace", "--profile", "{profile}"],
        "when_installed": "workspace-ctl",
        "description": "Browser workspace server control",
    },
    "codeserver": {
        "argv": ["workspace-ctl", "codeserver", "--profile", "{profile}", "--settings", "{codeserver_settings}"],
        "when_installed": "workspace-ctl",
        "description": "Native code-server rolling update and LaunchAgent",
    },
    "ios-voice": {
        "argv": ["workspace-ctl", "ios-voice"],
        "when_installed": "workspace-ctl",
        "description": "Build, configure, and install the VoiceCopilot iOS app",
    },
}

_REQUIRES: dict[str, list[str]] = {
    "brew_formulae": ["ffmpeg", "ghostscript", "imagemagick", "ocrmypdf", "poppler", "qpdf", "tesseract", "tmux"],
    "brew_casks": ["libreoffice"],
    "python": ["claude-workspace>=0.1.0", "cryptography", "nbconvert", "nbformat", "pymupdf", "markdown"],
    "python_checks": [
        "from cryptography.hazmat.primitives.asymmetric import ec",
        "from nbconvert.exporters import HTMLExporter",
        "import nbformat",
    ],
}

_LAUNCH_AGENTS: tuple[dict[str, Any], ...] = (
    {
        "label": WORKSPACE_DEFAULT_LABEL,
        "service_suffix": WORKSPACE_SERVICE_SUFFIX,
        "domain": "gui",
        "process_type": "Interactive",
        "program_arguments": ["python3", "-m", "mpworkspace"],
        "keep_alive": True,
        "run_at_load": True,
    },
    {
        "label": CODESERVER_DEFAULT_LABEL,
        "service_suffix": CODESERVER_SERVICE_SUFFIX,
        "domain": "gui",
        "program_arguments": ["python3", "-m", "mpworkspace.codeserver.codeserver_agent"],
        "keep_alive": True,
        "run_at_load": True,
    },
)

_MANIFEST_SPEC: dict[str, Any] = {
    "name": "workspace",
    "package": "mpworkspace",
    "description": "Browser workspace server, control panel, reading/file/terminal surfaces, and native code-server.",
    "binary": "workspace-ctl",
    "module": "mpworkspace.commands",
    "cli_commands": _CLI_COMMANDS,
    "phases": _PHASES,
    "wrapper_commands": _WRAPPER_COMMANDS,
    "requires": _REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return ``mpworkspace``'s declarative standalone wrapper manifest (schema_version: 1)."""
    return build_wrapper_manifest(**_MANIFEST_SPEC, extra={"launch_agents": [dict(a) for a in _LAUNCH_AGENTS]})
