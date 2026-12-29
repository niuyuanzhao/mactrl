"""Docker prune command boundaries, exercised without a daemon."""

import pytest

from mpcontainers.prune import prune_unused

from test_lifecycle import result


@pytest.mark.parametrize("mode, commands", [
    ("light", [
        ["image", "prune", "--force"],
        ["builder", "prune", "--force", "--filter", "until=72h"],
    ]),
    ("deep", [
        ["system", "prune", "--force"],
        ["volume", "prune", "--force"],
        ["builder", "prune", "--all", "--force"],
    ]),
])
def test_prune_unused_keeps_light_safe_and_reports_failures_without_aborting(mode, commands):
    calls = []

    def docker(argv, timeout):
        calls.append((argv, timeout))
        return result(argv, code=1 if len(calls) == 1 else 0)

    assert prune_unused(docker, "test-context", mode) == [" ".join(commands[0])]
    assert calls == [(["docker", "--context", "test-context", *command], 600) for command in commands]
