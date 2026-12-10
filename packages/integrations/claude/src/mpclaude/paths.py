"""Per-user mpclaude state location."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from mpcore.paths import state_dir as _core_state_dir


def state_dir(env: Mapping[str, str] | None = None, *, home: Path | str | None = None) -> Path:
    """``$MPCLAUDE_STATE_DIR``, ``$MACTRL_STATE_DIR``, or ``~/Library/Application Support/mactrl``."""
    if env is None and home is not None:
        try:
            if Path(home).expanduser().resolve() != Path.home().resolve():
                env = {}
        except OSError:
            env = {}
    return _core_state_dir(env=env, home=home, override_envs=("MPCLAUDE_STATE_DIR",))
