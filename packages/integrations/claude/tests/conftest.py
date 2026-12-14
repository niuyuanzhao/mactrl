"""Keep the mpclaude suite off the real version-agnostic asset links.

mpclaude resolves its tmux and launcher assets through ``mpcore.paths.package_assets_dir``
(default ``~/.local/share/mactrl/assets``). Every test starts with ``MACTRL_ASSETS_DIR`` pointing
at an empty scratch root, so resolution falls back to the packaged assets of this checkout
unless the test builds its own link.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def empty_assets_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("mactrl-assets-empty")


@pytest.fixture(autouse=True)
def _isolated_assets_root(empty_assets_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MACTRL_ASSETS_DIR", str(empty_assets_root))
