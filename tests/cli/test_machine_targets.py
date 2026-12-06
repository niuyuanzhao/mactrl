"""Every built-in registry target must import and accept its contract."""

from __future__ import annotations

import inspect

import pytest

from mpcli.legacy import LEGACY_COMMANDS
from mpcli.phases import PHASES, resolve_target


def _parameters(function):
    return list(inspect.signature(function).parameters.values())


def _accepts_keyword(function, name: str) -> bool:
    params = inspect.signature(function).parameters
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _positional(function) -> int:
    kinds = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return sum(1 for p in _parameters(function) if p.kind in kinds)


@pytest.mark.parametrize("spec", PHASES, ids=lambda spec: spec.name)
def test_phase_target_resolves_with_the_phase_signature(spec):
    function = resolve_target(spec.target)
    assert _positional(function) >= 1, "run_phase(profile, *, dry_run)"
    assert _accepts_keyword(function, "dry_run")


@pytest.mark.parametrize("command", [c for c in LEGACY_COMMANDS if c.target], ids=lambda c: c.name)
def test_legacy_command_target_resolves_with_the_command_signature(command):
    function = resolve_target(command.target)
    assert _positional(function) >= 3, "macctl_command(profile, name, argv)"
