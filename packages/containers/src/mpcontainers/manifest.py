"""Pure-data standalone plugin manifest for `mpcontainers` (`mactrl-docker`).

Nothing in this module performs I/O or imports ``mpcli``. Returns a schema_version=1
JSON-serializable manifest describing the ``docker`` phase, ``docker`` command,
inventory provider, and shell completion provider so any generic wrapper can plug in
``mactrl-docker`` purely via configuration.
"""

from __future__ import annotations

from typing import Any


def wrapper_manifest(config_placeholder: str = "{docker_config}") -> dict[str, Any]:
    """Return the declarative schema_version=1 wrapper manifest for ``mactrl-docker``."""
    return {
        "schema_version": 1,
        "name": "mactrl-docker",
        "package": "mpcontainers",
        "description": "Opt-in container stack reconciliation, build-input fingerprinting, and OrbStack lifecycle CLI.",
        "cli": {
            "binary": "mactrl-docker",
            "module": "mpcontainers.cli",
            "commands": [
                {
                    "name": "docker",
                    "argv": ["mactrl-docker", "--config", config_placeholder],
                    "when_installed": "mactrl-docker",
                    "completion_argv": ["mactrl-docker", "--config", config_placeholder, "completions"],
                    "description": "Container runtime and Compose stack management (completions: subcommands, stacks).",
                }
            ],
        },
        "phases": [
            {
                "name": "docker",
                "kind": "step",
                "title": "Container runtime and stacks",
                "argv": ["mactrl-docker", "--config", config_placeholder, "upgrade"],
                "when_installed": "mactrl-docker",
                "after": ["sourceforge-apps", "okular-launcher", "model-context"],
                "before": ["pake", "services"],
                "dry_run_args": ["--dry-run"],
                "json_args": ["--json"],
                "optional": True,
            }
        ],
        "commands": {
            "docker": {
                "argv": ["mactrl-docker", "--config", config_placeholder],
                "when_installed": "mactrl-docker",
                "completion_argv": ["mactrl-docker", "--config", config_placeholder, "completions"],
                "subcommand_completion_argv": {
                    sub: ["mactrl-docker", "--config", config_placeholder, "completions", "stacks"]
                    for sub in ("build", "pull", "up", "down", "logs", "unlock", "sync", "upgrade")
                },
                "description": "Container runtime and Compose stack management (completions: subcommands, stacks).",
            }
        },
        "inventory": [
            {
                "name": "docker",
                "argv": ["mactrl-docker", "--config", config_placeholder, "inventory", "--json"],
                "when_installed": "mactrl-docker",
            }
        ],
        "requires": {
            "brew_casks": ["orbstack"],
            "python": ["mactrl-docker>=0.1.0"],
        },
        "claude_fragment": None,
    }
