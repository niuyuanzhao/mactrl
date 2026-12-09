"""Account-bound Colab CLI adapter (`python -m mpcolab.account_exec --account ID -- <colab args>`).

A thin process boundary: the installed official CLI still owns every remote
operation. This module loads and validates the selected account, isolates the
process environment, disables interactive sign-in and implicit runtime
creation, and runs the account's CLI in-process with fixed auth and config.
`--mcp-bridge --auth <backend> ...` is the form the upstream MCP worker uses
through COLAB_BIN.
"""

from __future__ import annotations

import argparse
import os
import runpy
import sys

from .plan import cli_plan, replace_upstream, ssh_cli_args
from .slots import AccountError, load_registry

_AUTH_COMMANDS = frozenset({"login", "auth", "signin", "update"})


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--mcp-bridge"]:
        auth = os.environ.get("COLAB_MCP_AUTH")
        if argv[1:3] != ["--auth", auth] or not os.environ.get("COLAB_ACCOUNT"):
            raise AccountError("invalid MCP backend auth prefix")
        argv = ["--account", os.environ["COLAB_ACCOUNT"], "--", *argv[3:]]
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--account", required=True)
    ns, rest = parser.parse_known_args(argv)
    if not rest or rest[0] != "--":
        raise AccountError("account CLI requires `--` before the Colab subcommand")
    command = rest[1:]
    account = load_registry().resolve(ns.account)
    command = ssh_cli_args(account, command)
    _, env = cli_plan(account, command)
    os.umask(0o077)
    # This is an already isolated child, never the multi-account frontend.
    os.environ.clear()
    os.environ.update(env)
    if command[0] in _AUTH_COMMANDS:
        raise AccountError("authentication/update requires a separate explicit action")
    import colab_cli.auth as auth
    if account.auth == "adc":
        from .profiles import load_fixed_credentials
        replace_upstream(auth, "_get_adc_credentials", lambda: load_fixed_credentials(account))

    def no_login(*args, **kwargs):
        raise AccountError("interactive sign-in is disabled; use account auth explicitly")

    replace_upstream(auth, "_run_remote_flow", no_login)
    # Ordinary commands must not delete or migrate a legacy token file.
    replace_upstream(auth, "_remove_legacy_token", lambda: None)
    from colab_cli import auto_update
    replace_upstream(auto_update, "run_background_check", lambda: None)
    if command[0] == "ssh":
        from .runtime_boundary import install_ssh_boundary
        install_ssh_boundary(account, command)
    if command[0] == "unassign":
        from .runtime_boundary import unassign
        return unassign(account, command[1:])
    global_args = ["--auth", account.auth, "--config", str(account.sessions)]
    if account.oauth_config:
        global_args += ["--client-oauth-config", str(account.oauth_config)]
    sys.argv = [str(account.cli), *global_args, *command]
    runpy.run_path(str(account.cli), run_name="__main__")
    return 0


def run() -> int:
    """Run main and map account errors to the legacy `colab account:` message and exit status 2."""
    try:
        return main()
    except AccountError as exc:
        print(f"colab account: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(run())
