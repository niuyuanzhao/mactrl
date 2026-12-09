"""Opt-in fixtures for real Edge tests; existing isolated tests keep their own fixtures."""
from __future__ import annotations

from pathlib import Path

import pytest

from _edge_harness import EdgeWorkspaceHarness, edge_unavailable


@pytest.fixture
def edge_workspace(tmp_path: Path):
    """Return a factory; use its result with ``with`` to check teardown per run."""
    def factory(**options) -> EdgeWorkspaceHarness:
        reason = edge_unavailable(use_tmux=options.get("use_tmux", False))
        if reason:
            pytest.skip(reason)
        return EdgeWorkspaceHarness(tmp_path, **options)

    return factory
