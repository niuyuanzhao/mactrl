"""Built-in `update <name>` wrapper command names (external tools are declared in the profile)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LegacyCommand:
    """One built-in wrapper name; `target` is `module:callable(profile, name, argv) -> int` or None (native)."""

    name: str
    macctl: str
    target: str | None = None
    forward_help: bool = False


_HOST = "mphost.commands:macctl_command"

# Built-in wrapper commands only. External tools are registered via profile `external_commands`.
LEGACY_COMMANDS: tuple[LegacyCommand, ...] = (
    LegacyCommand("install", "mactrl install"),
    LegacyCommand("uninstall", "mactrl uninstall"),
    LegacyCommand("tap", "mactrl tap"),
    LegacyCommand("untap", "mactrl untap"),
    LegacyCommand("sync-vscode", "mactrl sync-vscode"),
    LegacyCommand("sync-python", "mactrl sync-python"),
    LegacyCommand("sync-node", "mactrl sync-node"),
    LegacyCommand("sync-rust", "mactrl sync-rust"),
    LegacyCommand("sync-pake", "mactrl sync-pake"),
    LegacyCommand("sync-github-apps", "mactrl sync-github-apps"),
    LegacyCommand("sync-sourceforge-apps", "mactrl sync-sourceforge-apps"),
    LegacyCommand("list", "mactrl list"),
    LegacyCommand("unquarantine", "mactrl unquarantine"),
    LegacyCommand("prune-cask-installers", "mactrl prune-cask-installers"),
    LegacyCommand("prune-stale-dbus-agent", "mactrl prune-stale-dbus-agent"),
    LegacyCommand("fonts", "mactrl fonts"),
    LegacyCommand("mactex", "mactrl mactex"),
    LegacyCommand("hammerspoon", "mactrl hammerspoon"),
    LegacyCommand("tmux", "mactrl tmux", _HOST),
    LegacyCommand("host", "mactrl host"),
    LegacyCommand("restart-stale", "mactrl restart-stale"),
)
LEGACY_NAMES = frozenset(command.name for command in LEGACY_COMMANDS)
