"""Per-user mpclaude state location and the version-agnostic asset directory."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from mpcore.paths import package_assets_dir
from mpcore.paths import state_dir as _core_state_dir

ASSETS_PACKAGE = "mpclaude"
PACKAGED_ASSETS = Path(__file__).resolve().parent / "assets"
_REQUIRED_ASSETS: tuple[str, ...] = ("tmux.conf", "tmux-native-selection.conf", "claude-select")


def state_dir(env: Mapping[str, str] | None = None, *, home: Path | str | None = None) -> Path:
    """``$MPCLAUDE_STATE_DIR``, ``$MACTRL_STATE_DIR``, or ``~/Library/Application Support/mactrl``."""
    if env is None and home is not None:
        try:
            if Path(home).expanduser().resolve() != Path.home().resolve():
                env = {}
        except OSError:
            env = {}
    return _core_state_dir(env=env, home=home, override_envs=("MPCLAUDE_STATE_DIR",))


def assets_dir(env: Mapping[str, str] | None = None) -> Path:
    """Directory holding tmux.conf, the native-selection fragments and the claude-select launcher.

    Prefers the version-agnostic link ``mpcore.paths.package_assets_dir("mpclaude")`` (re-pointed
    by the Python toolchain on every interpreter switch) whenever it holds the required assets,
    even when it points at a different package version than the running code. Paths built from it
    stay valid in long-lived tmux options, pane commands and wrappers. Without a usable link
    (source checkout, tests) the packaged directory next to this module is returned.
    """
    linked = package_assets_dir(ASSETS_PACKAGE, env=env)
    if all((linked / name).is_file() for name in _REQUIRED_ASSETS):
        return linked
    return PACKAGED_ASSETS
