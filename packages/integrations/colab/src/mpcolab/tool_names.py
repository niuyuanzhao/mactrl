"""Public MCP vocabulary for the upstream colab_cli_mcp tools.

The tool *set*, schemas and descriptions come from the installed upstream
catalog at runtime; this table only renames upstream identifiers to the stable
public names clients were given. Unlisted upstream tools keep their own name.
"""

from __future__ import annotations

import re

PUBLIC_NAMES = {
    "colab_accounts": "list_slots",
    "colab_sessions": "list_runtimes",
    "colab_status": "get_runtime_status",
    "colab_usage": "get_balance",
    "colab_new": "create_runtime",
    "colab_ensure_session": "ensure_runtime",
    "colab_restart_kernel": "restart_kernel",
    "colab_url": "get_runtime_url",
    "colab_runtime_info": "get_runtime_info",
    "colab_stop": "stop_runtime",
    "colab_install": "install_packages",
    "colab_exec": "execute_code",
    "colab_run": "run_script",
    "colab_job_start": "start_job",
    "colab_job_status": "get_job_status",
    "colab_job_logs": "get_job_logs",
    "colab_job_cancel": "cancel_job",
    "colab_job_list": "list_jobs",
    "colab_notebook_create": "create_notebook",
    "colab_notebook_list": "list_notebooks",
    "colab_notebook_read": "read_notebook",
    "colab_notebook_add_cell": "add_notebook_cell",
    "colab_notebook_edit_cell": "edit_notebook_cell",
    "colab_notebook_delete_cell": "delete_notebook_cell",
    "colab_notebook_move_cell": "move_notebook_cell",
    "colab_notebook_clear_outputs": "clear_notebook_outputs",
    "colab_notebook_run_cell": "run_notebook_cell",
    "colab_notebook_run_all": "run_notebook",
    "colab_notebook_to_script": "export_notebook_script",
    "colab_notebook_delete": "delete_notebook",
    "colab_upload": "upload_file",
    "colab_download": "download_file",
    "colab_upload_dir": "upload_directory",
    "colab_download_dir": "download_directory",
    "colab_ls": "list_files",
    "colab_rm": "delete_files",
    "colab_drive_status": "get_drive_mount_status",
    "colab_drive_mount_start": "start_drive_mount",
    "colab_drive_mount_finish": "finish_drive_mount",
    "colab_drive_project_dir": "create_drive_directory",
    "colab_log": "get_runtime_log",
    "colab_local_footprint": "get_local_storage_usage",
    "colab_local_cleanup": "clean_local_storage",
    "drive_sign_in": "sign_in_drive",
    "drive_project_create": "create_drive_project",
    "drive_project_list": "list_drive_projects",
    "drive_notebook_create": "create_drive_notebook",
    "drive_notebook_list": "list_drive_notebooks",
    "drive_notebook_open": "open_drive_notebook",
    "drive_notebook_save": "save_drive_notebook",
    "drive_notebook_delete": "delete_drive_notebook",
}
if len(set(PUBLIC_NAMES.values())) != len(PUBLIC_NAMES):
    raise ValueError("duplicate public MCP tool name")
UPSTREAM_NAMES = {public: original for original, public in PUBLIC_NAMES.items()}
_PATTERN = re.compile(r"\b(" + "|".join(re.escape(k) for k in PUBLIC_NAMES) + r")\b")


def public_name(name: str) -> str:
    """Return the public tool name for an upstream tool name."""
    return PUBLIC_NAMES.get(name, name)


def upstream_name(name: str) -> str:
    """Return the upstream tool name for a public name; other names pass through unchanged."""
    return UPSTREAM_NAMES.get(name, name)


def public_description(text: str | None) -> str:
    """Rewrite upstream tool identifiers inside a description to their public names."""
    text = (text or "").replace("colab_notebook_*", "notebook tools")
    return _PATTERN.sub(lambda match: PUBLIC_NAMES[match.group(0)], text)
