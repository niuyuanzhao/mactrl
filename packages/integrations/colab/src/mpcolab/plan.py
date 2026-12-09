"""Process-bound child plans: one fixed account HOME, auth backend and credential per Colab CLI call.

Plans are built, never logged or executed here. Children never inherit caller
identity, cloud SDK discovery, XDG state or PYTHONPATH; they receive exactly the
import roots of the platform and upstream Colab packages.
"""

from __future__ import annotations

from collections.abc import Mapping
import importlib.util
import os
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

from .slots import COMMAND_RE, Account, AccountError, default_registry_path

ADAPTER_MODULE = "mpcolab.account_exec"
# -P keeps the child's working directory (an arbitrary user workdir) off sys.path.
PYTHON_FLAGS = ("-B", "-P")
_CHILD_PACKAGES = ("mpcolab", "mpcore", "pydantic", "mcp", "colab_cli_mcp", "colab_cli")
_DROP_PREFIXES = ("GOOGLE_", "GCLOUD_", "CLOUDSDK_", "GCE_", "XDG_")
_DENIED = frozenset({"HOME", "COLAB_MCP_AUTH", "COLAB_BIN", "COLAB_MCP_ENV_FILE", "COLAB_ACCOUNTS_FILE",
                     "COLAB_MCP_DRIVE", "COLAB_MCP_DRIVE_DIR", "PYTHONHOME", "PYTHONPATH"})
_OVERRIDES = frozenset({"--auth", "--config", "--client-oauth-config"})


def replace_upstream(module: ModuleType, name: str, value: Any) -> None:
    """Replace one private attribute of an installed upstream module, refusing if it was renamed.

    Assigning a renamed attribute would only add a new one and leave the original
    code path (sign-in, token removal, implicit runtime creation) active.
    """
    if not hasattr(module, name):
        raise AccountError(f"upstream {module.__name__}.{name} not found; refusing to run without this guard")
    setattr(module, name, value)


def child_pythonpath() -> str:
    """Return the import roots of the platform and upstream Colab packages for child interpreters."""
    roots: list[str] = []
    for name in _CHILD_PACKAGES:
        spec = importlib.util.find_spec(name)
        if spec is None or not spec.origin or not spec.submodule_search_locations:
            continue
        root = str(Path(spec.origin).absolute().parent.parent)
        if root not in roots:
            roots.append(root)
    return os.pathsep.join(roots)


def _safe_env(inherited: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in inherited.items() if k not in _DENIED and not k.startswith(_DROP_PREFIXES)}


def discover_ssh_identity(home: Path) -> Path | None:
    """Find the host SSH private-key path (with its .pub sibling) by existence only, never reading it."""
    from colab_cli.commands.ssh import _KEY_TYPES
    for public_name in _KEY_TYPES:
        public = home / ".ssh" / public_name
        private = public.with_suffix("")
        if public.is_file() and private.is_file():
            return private.absolute()
    return None


def ssh_cli_args(account: Account, args: list[str]) -> list[str]:
    """Bind the official Colab bridge and OpenSSH to one explicit identity.

    Only SSH option heads are inspected; command data after '--' is never parsed.
    An explicit CLI identity takes precedence and must be absolute.
    """
    args = list(args)
    if not args or args[0] != "ssh":
        return args
    boundary = args.index("--") if "--" in args else len(args)
    head = args[1:boundary]
    identities = []
    for i, token in enumerate(head):
        if token in {"-i", "--identity"}:
            if i + 1 == len(head):
                raise AccountError("SSH identity value is missing")
            identities.append(head[i + 1])
        elif token.startswith("--identity="):
            identities.append(token.split("=", 1)[1])
        elif token.startswith("-i") and token != "-i":
            identities.append(token[2:])
    if identities:
        if len(identities) != 1 or not Path(identities[0]).is_absolute():
            raise AccountError("SSH requires one absolute identity path")
        return args
    if account.ssh_identity is None:
        return args
    return [*args[:boundary], "--identity", str(account.ssh_identity), *args[boundary:]]


def cli_plan(account: Account, args: list[str],
             inherited: Mapping[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    """Build the fixed-auth account adapter command and its isolated environment."""
    if not isinstance(account, Account) or not isinstance(args, list) or not args:
        raise AccountError("account and CLI args are required")
    if args[0].startswith("-") or not COMMAND_RE.fullmatch(str(args[0])):
        raise AccountError("CLI subcommand must be explicit")
    inherited = os.environ if inherited is None else inherited
    head = args[1:args.index("--") if "--" in args else len(args)]
    if any(str(x).split("=", 1)[0] in _OVERRIDES or str(x).startswith("-c") for x in head):
        raise AccountError("auth/config overrides are forbidden")
    # The adapter must reload the same registry without guessing.
    registry_file = str(default_registry_path(inherited))
    if not Path(registry_file).is_absolute():
        raise AccountError("absolute registry file is required by child CLI")
    env = _safe_env(inherited)
    env.update({"HOME": str(account.home), "XDG_CONFIG_HOME": str(account.home / ".config"),
                "XDG_CACHE_HOME": str(account.home / ".cache"), "XDG_DATA_HOME": str(account.home / ".local/share"),
                "COLAB_ACCOUNTS_FILE": registry_file, "COLAB_ACCOUNT": account.account_id,
                "COLAB_MCP_AUTH": account.auth, "COLAB_BIN": str(account.cli),
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": child_pythonpath()})
    if account.auth == "adc":
        env["GOOGLE_APPLICATION_CREDENTIALS"] = str(account.adc)
    else:
        env.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    python = os.environ.get("COLAB_ACCOUNT_PYTHON") or sys.executable
    if not Path(python).is_absolute() or not Path(python).is_file():
        raise AccountError("managed Python interpreter is unavailable")
    argv = [python, *PYTHON_FLAGS, "-m", ADAPTER_MODULE, "--account", account.account_id, "--",
            *ssh_cli_args(account, args)]
    return argv, env
