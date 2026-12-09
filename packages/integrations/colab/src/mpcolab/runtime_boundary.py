"""Narrow process-local guards around the official Colab runtime and SSH implementations."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import shlex

from .plan import cli_plan, replace_upstream
from .slots import SESSION_RE, Account, AccountError


def install_ssh_boundary(account: Account, command: list[str]) -> None:
    """Pin `colab ssh` to one explicit existing session, the slot identity and an account-scoped host alias."""
    from colab_cli.commands import ssh
    head = command[1:command.index("--") if "--" in command else len(command)]
    sessions = [head[i + 1] for i, token in enumerate(head[:-1]) if token in {"-s", "--session"}]
    if len(sessions) != 1 or not SESSION_RE.fullmatch(sessions[0]):
        raise AccountError("SSH requires one explicit existing session")
    name = sessions[0]

    def no_create(*args, **kwargs):
        raise AccountError("implicit SSH runtime creation is forbidden")

    def proxy(selected, identity, mode):
        args = ["ssh", "--proxy-mode", "-s", selected.name]
        resolved_identity = identity or account.ssh_identity
        if resolved_identity:
            args += ["--identity", str(Path(resolved_identity).absolute())]
        args += ["--colab-internal-mode", mode]
        argv, _ = cli_plan(account, args)
        return shlex.join(argv).replace("%", "%%")

    replace_upstream(ssh, "_auto_create_session", no_create)
    original_base = ssh._ssh_base_args
    stable_host = "colab-" + hashlib.sha256((account.account_id + "\0" + name).encode()).hexdigest()[:32]

    def base(proxy_command, identity):
        args = original_base(proxy_command, identity or account.ssh_identity)
        args.extend(["-o", f"HostName={stable_host}", "-o", f"HostKeyAlias={stable_host}",
                     "-o", f"ControlPath={account.keepalive_dir / (stable_host + '.sock')}"])
        return args

    replace_upstream(ssh, "_proxy_command", proxy)
    replace_upstream(ssh, "_ssh_base_args", base)
    replace_upstream(ssh, "_SSH_HOST", f"root@{stable_host}")


def unassign(account: Account, args: list[str]) -> int:
    """Release one endpoint that is live in the selected account and verify it is gone."""
    parser = argparse.ArgumentParser(prog="colab unassign")
    parser.add_argument("--endpoint", required=True)
    ns = parser.parse_args(args)
    from colab_cli.auth import AuthProvider
    from colab_cli.common import state
    state.auth_provider = AuthProvider(account.auth)
    state.config_path = str(account.sessions)
    if account.oauth_config:
        state.client_oauth_config = str(account.oauth_config)
    current = state.client.list_assignments()
    if sum(a.endpoint == ns.endpoint for a in current) != 1:
        raise AccountError("endpoint is not in the selected account's live assignments")
    state.client.unassign(ns.endpoint)
    if any(a.endpoint == ns.endpoint for a in state.client.list_assignments()):
        raise AccountError("endpoint remains assigned after stop")
    print("Assignment released.")
    return 0
