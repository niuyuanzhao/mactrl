"""Standalone v1 projection of the packaged container plugin declaration."""

import re
from typing import Any

from mpcore.plugin_manifest import expand_templates, load_packaged_plugin_yaml, project_wrapper_manifest

_DOCKER_CONFIG = re.compile(r"\{(vars\.docker_config)\}")


def wrapper_manifest(config_placeholder: str = "{docker_config}") -> dict[str, Any]:
    """Return the declarative schema_version=1 wrapper manifest for ``mactrl-docker``."""
    doc = load_packaged_plugin_yaml("mpcontainers")
    doc.pop("mcp_servers", None)  # The standalone v1 contract does not advertise MCP servers.
    manifest = project_wrapper_manifest(doc, extras={"requires": {"python": ["mactrl-docker>=0.1.0"]}})
    manifest["claude_fragment"] = None
    return expand_templates(manifest, {"vars.docker_config": config_placeholder}, pattern=_DOCKER_CONFIG)
