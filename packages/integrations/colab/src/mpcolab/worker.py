"""One isolated upstream colab_cli_mcp worker (`python -m mpcolab.worker`); only its parent dispatches.

The parent's plan fixes this process's HOME, auth backend, credentials and
COLAB_BIN. Google authorization is always a separate explicit account
operation, so the upstream Drive sign-in hook is replaced with a refusal.
"""

from __future__ import annotations

from .plan import replace_upstream
from .upstream import upstream_server


def main() -> None:
    server = upstream_server()
    from colab_cli_mcp import drive, mount
    from colab_cli_mcp.core import ToolError

    def no_login() -> str:
        raise ToolError("Drive authorization is required; use explicit account auth")

    # Existing Drive tokens and pending state stay in this worker's private HOME.
    replace_upstream(drive, "begin_login", no_login)
    try:
        server.main()
    finally:
        # Upstream mount spawns process groups. Reap only this worker's own pending
        # children, never generic Colab/SSH processes or another worker's.
        with mount._LOCK:
            pending = list(mount._PENDING.values())
            mount._PENDING.clear()
        for item in pending:
            item.kill()


if __name__ == "__main__":
    main()
