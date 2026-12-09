"""One-time cutover import of legacy machine and workspace state into `<state_dir>` (never deletes)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Annotated, Any

import typer
import yaml

from mpcore.fs import ensure_local, write_file_locked
from mpcore.paths import state_dir as _core_state_dir
from mpcore.plugin_manifest import claude_mcp_ownership_path, claude_user_config_path
from mpcli.cli_support import (
    ConfigDirOption,
    DryRunFlag,
    JsonFlag,
    OptionalProfilePath,
    echo_result,
    exit_for,
    load_or_exit,
    resolve_profile_arg,
    runner_from,
)
from mpcli.installers.apps import import_legacy_state
from mpcli.machine import MachineContext, machine_context, read_text_list
from mpcli.phases import PhaseResult
from mpcli.runner import system_runner
from mpcli.toolchains.python import CONSOLE_MANIFEST

LEGACY_STATE_PARTS = (".local", "share", "macosconfigs")
_SQLITE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_DEFAULT_WAL_RECENT_SECONDS = 30.0
_LEGACY_WORKSPACE_LABEL = "com.local.workspace"


class LiveWriterError(RuntimeError):
    """Raised when a legacy SQLite workspace database appears to have an active writer."""


def import_console_scripts(legacy_root: Path, ctx: MachineContext, *, dry_run: bool) -> list[str]:
    """Union the legacy console-script manifest into the current one so those links stay managed."""
    legacy = read_text_list(legacy_root / CONSOLE_MANIFEST, required=False)
    target = ctx.state_dir / CONSOLE_MANIFEST
    current = read_text_list(target, required=False)
    added = [name for name in legacy if name not in current]
    if added and not dry_run:
        merged = current + added
        write_file_locked(target, ("\n".join(merged) + "\n").encode("utf-8"))
    return [f"console-script manifest: add {', '.join(added)}"] if added else []


def _parse_hosts_yaml(source: Path) -> list[dict[str, str]]:
    """Validate a legacy `workspace/hosts.yaml` file using pure YAML."""
    ensure_local(source)
    doc = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("hosts"), list):
        raise ValueError(f"Expected a YAML mapping with a 'hosts' list in {source}.")
    entries: list[dict[str, str]] = []
    for entry in doc["hosts"]:
        if isinstance(entry, dict) and isinstance(entry.get("alias"), str) and entry["alias"].strip():
            item: dict[str, str] = {"alias": entry["alias"].strip()}
            if isinstance(entry.get("label"), str) and entry["label"].strip():
                item["label"] = entry["label"].strip()
            entries.append(item)
    return entries


def import_workspace_hosts(
    legacy_repo: Path,
    platform_state_dir: Path,
    *,
    dry_run: bool,
) -> list[str]:
    """Copy `legacy_repo/workspace/hosts.yaml` to `<state_dir>/workspace/hosts.yaml` if absent."""
    source = legacy_repo / "workspace" / "hosts.yaml"
    if not source.is_file():
        return []
    target = platform_state_dir / "workspace" / "hosts.yaml"
    if target.is_file():
        return []
    entries = _parse_hosts_yaml(source)
    if not entries:
        return []
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(target, source.read_bytes(), mode="atomic", file_mode=0o644)
    return [f"workspace hosts.yaml: imported {len(entries)} host(s) into {target}"]


def _is_sqlite_file(path: Path) -> bool:
    return path.suffix.lower() in _SQLITE_SUFFIXES


def _is_sqlite_sidecar(path: Path) -> bool:
    name = path.name.lower()
    return any(name.endswith(f"{ext}{side}") for ext in _SQLITE_SUFFIXES for side in _SQLITE_SIDECAR_SUFFIXES)


def _detect_live_workspace_writers(
    legacy_workspace_dir: Path,
    *,
    wal_recent_seconds: float = _DEFAULT_WAL_RECENT_SECONDS,
    now: Callable[[], float] = time.time,
    active_check: Callable[[], bool] | None = None,
) -> list[str]:
    """Return human-readable reasons if the legacy workspace state appears actively written."""
    reasons: list[str] = []
    if active_check is not None and active_check():
        reasons.append(f"legacy service {_LEGACY_WORKSPACE_LABEL} is still running")
    current_time = now()
    for path in sorted(legacy_workspace_dir.rglob("*")):
        if not path.is_file() or not _is_sqlite_file(path):
            continue
        wal = Path(f"{path}-wal")
        if wal.is_file():
            try:
                st = wal.stat()
            except OSError:
                continue
            if st.st_size > 0 and (current_time - st.st_mtime) <= wal_recent_seconds:
                rel = path.relative_to(legacy_workspace_dir).as_posix()
                reasons.append(f"{rel}-wal ({st.st_size} bytes, modified {max(0.0, current_time - st.st_mtime):.1f}s ago)")
    return reasons


def _backup_sqlite_database(source: Path, dest: Path) -> None:
    """Create a consistent snapshot of ``source`` (including WAL frames) into ``dest`` atomically."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.backup.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    src_conn = sqlite3.connect(str(source), timeout=5.0)
    try:
        dst_conn = sqlite3.connect(str(tmp), timeout=5.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        src_conn.close()
    os.replace(tmp, dest)
    # Remove any stale destination WAL/SHM sidecars from an earlier copy so the clean snapshot opens cleanly.
    for side in ("-wal", "-shm"):
        Path(f"{dest}{side}").unlink(missing_ok=True)


def _legacy_workspace_running(runner: Any) -> bool:
    if runner is None:
        return False
    uid = os.getuid()
    res = runner(["/bin/launchctl", "print", f"gui/{uid}/{_LEGACY_WORKSPACE_LABEL}"], capture=True, timeout=10)
    if getattr(res, "timed_out", False) or getattr(res, "returncode", 1) != 0:
        return False
    stdout = getattr(res, "stdout", b"")
    text = stdout.decode("utf-8", errors="replace") if isinstance(stdout, (bytes, bytearray)) else str(stdout)
    return "pid =" in text


def import_workspace_state(
    legacy_workspace_dir: Path,
    platform_state_dir: Path,
    *,
    dry_run: bool,
    allow_live: bool = False,
    wal_recent_seconds: float = _DEFAULT_WAL_RECENT_SECONDS,
    now: Callable[[], float] = time.time,
    active_check: Callable[[], bool] | None = None,
) -> list[str]:
    """Migrate legacy workspace SQLite DBs via ``sqlite3.Connection.backup()`` and companion state files.

    Refuses with :class:`LiveWriterError` when an active writer is detected (running legacy
    workspace or recently modified non-empty ``-wal``) unless ``allow_live=True``.
    """
    if not legacy_workspace_dir.is_dir():
        return []
    if not allow_live:
        reasons = _detect_live_workspace_writers(
            legacy_workspace_dir,
            wal_recent_seconds=wal_recent_seconds,
            now=now,
            active_check=active_check,
        )
        if reasons:
            raise LiveWriterError(
                "Refusing to migrate legacy workspace state while a writer is active "
                f"({'; '.join(reasons)}); stop {_LEGACY_WORKSPACE_LABEL} first or pass --allow-live."
            )
    dest_root = platform_state_dir / "workspace"
    actions: list[str] = []
    for source in sorted(legacy_workspace_dir.rglob("*")):
        if not source.is_file() or source.is_symlink():
            continue
        if _is_sqlite_sidecar(source) or source.name.endswith(".lock"):
            continue
        rel = source.relative_to(legacy_workspace_dir)
        dest = dest_root / rel
        if _is_sqlite_file(source):
            actions.append(f"workspace sqlite backup: {rel.as_posix()}")
            if not dry_run:
                _backup_sqlite_database(source, dest)
            continue
        # Companion state files (e.g. exits.jsonl, push-subs.json): copy when absent or legacy is newer.
        if dest.is_file():
            try:
                if dest.stat().st_mtime >= source.stat().st_mtime and dest.stat().st_size == source.stat().st_size:
                    continue
            except OSError:
                pass
        actions.append(f"workspace state file: {rel.as_posix()}")
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f".{dest.name}.copy.{os.getpid()}.tmp")
            shutil.copy2(source, tmp)
            os.replace(tmp, dest)
    # Mirror legacy workspace/explain-hook.key into <state_dir>/explain-hook.key (0o600) if absent.
    legacy_explain_key = legacy_workspace_dir / "explain-hook.key"
    root_explain_key = platform_state_dir / "explain-hook.key"
    if legacy_explain_key.is_file() and not legacy_explain_key.is_symlink() and not root_explain_key.exists():
        actions.append(f"workspace explain-hook.key: mirror into {root_explain_key}")
        if not dry_run:
            write_file_locked(root_explain_key, legacy_explain_key.read_bytes(), mode="atomic", file_mode=0o600)
    return actions


def _copy_if_newer(source: Path, dest: Path, *, dry_run: bool, file_mode: int = 0o600) -> bool:
    """Copy ``source`` atomically to ``dest`` (preserving mtime) when ``dest`` is absent or older."""
    if not source.is_file() or source.is_symlink():
        return False
    src_st = source.stat()
    if dest.is_file():
        try:
            if dest.stat().st_mtime >= src_st.st_mtime:
                return False
        except OSError:
            pass
    if not dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(dest, source.read_bytes(), mode="atomic", file_mode=file_mode)
        os.utime(dest, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
    return True


def import_claude_supervisor_state(
    legacy_root: Path,
    platform_state_dir: Path,
    *,
    dry_run: bool,
) -> list[str]:
    """Copy legacy Claude supervisor attestations and ``job-names.json`` into ``<state_dir>`` (never deletes)."""
    claude_dir = legacy_root / "claude"
    if not claude_dir.is_dir():
        return []
    actions: list[str] = []
    attested_src = claude_dir / "inventory-attested"
    attested_dst = platform_state_dir / "supervisor" / "inventory-attested"
    if attested_src.is_dir():
        for src in sorted(attested_src.glob("*.json")):
            dst = attested_dst / src.name
            if _copy_if_newer(src, dst, dry_run=dry_run, file_mode=0o600):
                actions.append(f"claude supervisor attestation: {src.name} -> {dst}")
    job_names_src = claude_dir / "job-names.json"
    if job_names_src.is_file() and not job_names_src.is_symlink():
        for dst in (platform_state_dir / "supervisor" / "job-names.json", platform_state_dir / "job-names.json"):
            if _copy_if_newer(job_names_src, dst, dry_run=dry_run, file_mode=0o600):
                actions.append(f"claude job-names.json: {dst}")
    return actions


def _command_in_retired_roots(
    command: str,
    ctx: MachineContext,
    retired_roots: Sequence[Path],
) -> bool:
    if not retired_roots:
        return False
    from mpcli.plugins import _is_under_any, effective_search_path

    expanded = os.path.expanduser(command)
    candidates: list[Path] = []
    if "/" in expanded:
        candidates.append(Path(expanded))
    else:
        local_link = ctx.local_bin / expanded
        if local_link.exists() or local_link.is_symlink():
            candidates.append(local_link)
        found = shutil.which(expanded, path=effective_search_path())
        if found:
            found_path = Path(found)
            if found_path not in candidates:
                candidates.append(found_path)
    for candidate in candidates:
        if candidate.is_symlink():
            raw = os.readlink(candidate)
            target = Path(raw) if Path(raw).is_absolute() else candidate.parent / raw
            if _is_under_any(target, retired_roots):
                return True
        if _is_under_any(candidate, retired_roots):
            return True
    return False


def _mcp_entry_matches_declared(
    existing: Mapping[str, Any],
    declared: Mapping[str, Any],
    *,
    ctx: MachineContext,
    retired_roots: Sequence[Path],
) -> bool:
    existing_cmd = existing.get("command")
    declared_cmd = declared.get("command")
    if isinstance(existing_cmd, str) and existing_cmd.strip() and isinstance(declared_cmd, str) and declared_cmd.strip():
        if Path(os.path.expanduser(existing_cmd.strip())).name == Path(os.path.expanduser(declared_cmd.strip())).name:
            return True
        if _command_in_retired_roots(existing_cmd.strip(), ctx, retired_roots):
            return True
        return False
    existing_url = existing.get("url")
    declared_url = declared.get("url")
    if isinstance(existing_url, str) and existing_url.strip() and isinstance(declared_url, str) and declared_url.strip():
        return existing_url.strip() == declared_url.strip()
    return False


def import_legacy_mcp_ownership(
    profile: Any,
    ctx: MachineContext,
    platform_state_dir: Path,
    *,
    dry_run: bool,
    extra_retired_roots: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], Path | None]:
    """Adopt legacy user-scope Claude MCP entries that match enabled profile plugins into ``mcp-managed.json``."""
    from mpcli.plugins import _resolved_plugins_for, _retired_roots_for

    resolved = _resolved_plugins_for(profile)
    declared_servers = resolved.mcp_servers if resolved is not None else {}
    if not declared_servers:
        return [], None

    source_env = os.environ if env is None else env
    claude_json = claude_user_config_path(home=ctx.home, env=source_env)
    if not claude_json.is_file():
        return [], None
    try:
        doc = json.loads(claude_json.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return [], None
    existing_servers = doc.get("mcpServers") if isinstance(doc, Mapping) else None
    if not isinstance(existing_servers, Mapping) or not existing_servers:
        return [], None

    ledger_path = claude_mcp_ownership_path(state_dir=platform_state_dir, home=ctx.home, env=source_env)
    owned: set[str] = set()
    if ledger_path.is_file():
        parsed = json.loads(ledger_path.read_bytes().decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(f"Invalid MCP ownership ledger at {ledger_path}: expected JSON object.")
        raw_managed = parsed.get("managed", [])
        if not isinstance(raw_managed, list) or any(not isinstance(item, str) or not item for item in raw_managed):
            raise ValueError(f"Invalid MCP ownership ledger at {ledger_path}: 'managed' must be a list of strings.")
        owned = set(raw_managed)

    retired_roots = list(_retired_roots_for(profile))
    for extra in extra_retired_roots:
        norm = Path(os.path.normpath(str(extra.expanduser())))
        if norm not in retired_roots:
            retired_roots.append(norm)

    adopted: list[str] = []
    for name in sorted(declared_servers):
        if name in owned:
            continue
        existing = existing_servers.get(name)
        declared = declared_servers[name]
        if not isinstance(existing, Mapping) or not isinstance(declared, Mapping):
            continue
        if _mcp_entry_matches_declared(existing, declared, ctx=ctx, retired_roots=retired_roots):
            adopted.append(name)

    if not adopted:
        return [], None
    if not dry_run:
        merged = sorted(owned | set(adopted))
        payload = (json.dumps({"managed": merged}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        write_file_locked(ledger_path, payload, mode="atomic", file_mode=0o600)
    return [f"mcp ownership ledger: adopt {', '.join(adopted)} into {ledger_path}"], claude_json


def default_legacy_workspace_dir(home: Path | None = None) -> Path:
    """Resolve the legacy `workspace` state directory beside the default platform state root."""
    return _core_state_dir(env={}, home=home).parent / "workspace"


def migrate_legacy_state(
    profile: Any,
    *,
    dry_run: bool,
    runner: Any = None,
    legacy_root: Path | None = None,
    legacy_repo: Path | None = None,
    legacy_workspace_dir: Path | None = None,
    allow_live: bool = False,
    active_check: Callable[[], bool] | None = None,
    wal_recent_seconds: float = _DEFAULT_WAL_RECENT_SECONDS,
) -> PhaseResult:
    """Import legacy receipts, console scripts, Claude supervisor/MCP state, workspace hosts.yaml, and WAL-safe DBs."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    root = legacy_root or ctx.home.joinpath(*LEGACY_STATE_PARTS)
    platform_state = Path(str(getattr(profile, "state_dir", ""))).expanduser() if getattr(profile, "state_dir", None) else ctx.state_dir.parent
    actions: list[str] = []
    sources_seen: list[str] = []

    if root.is_dir():
        sources_seen.append(str(root))
        actions += import_console_scripts(root, ctx, dry_run=dry_run)
        actions += import_legacy_state(profile, root, dry_run=dry_run)
        actions += import_claude_supervisor_state(root, platform_state, dry_run=dry_run)

    effective_legacy_repo = legacy_repo
    default_repo = ctx.home / "Documents" / "MacOSConfigs"
    if effective_legacy_repo is None and (default_repo / "workspace" / "hosts.yaml").is_file():
        effective_legacy_repo = default_repo

    extra_retired_roots: list[Path] = []
    if effective_legacy_repo is not None and effective_legacy_repo.is_dir():
        extra_retired_roots.append(effective_legacy_repo)
    elif default_repo.is_dir():
        extra_retired_roots.append(default_repo)

    try:
        mcp_actions, mcp_source = import_legacy_mcp_ownership(
            profile,
            ctx,
            platform_state,
            dry_run=dry_run,
            extra_retired_roots=extra_retired_roots,
        )
    except (OSError, ValueError) as exc:
        return PhaseResult(
            name="migrate-legacy-state",
            status="failed",
            message=str(exc),
            actions=tuple(actions),
            exit_code=1,
        )
    if mcp_actions:
        actions += mcp_actions
        if mcp_source is not None:
            sources_seen.append(str(mcp_source))

    if effective_legacy_repo is not None and effective_legacy_repo.is_dir():
        sources_seen.append(str(effective_legacy_repo))
        try:
            actions += import_workspace_hosts(effective_legacy_repo, platform_state, dry_run=dry_run)
        except (OSError, ValueError) as exc:
            return PhaseResult(
                name="migrate-legacy-state",
                status="failed",
                message=str(exc),
                actions=tuple(actions),
                exit_code=1,
            )

    effective_legacy_workspace = legacy_workspace_dir
    if effective_legacy_workspace is None:
        candidate_ws = default_legacy_workspace_dir(home=ctx.home)
        if candidate_ws.is_dir():
            try:
                same_dir = candidate_ws.resolve() == (platform_state / "workspace").resolve()
            except OSError:
                same_dir = False
            if not same_dir:
                effective_legacy_workspace = candidate_ws

    if effective_legacy_workspace is not None and effective_legacy_workspace.is_dir():
        sources_seen.append(str(effective_legacy_workspace))
        checker = active_check if active_check is not None else (lambda: _legacy_workspace_running(runner))
        try:
            actions += import_workspace_state(
                effective_legacy_workspace,
                platform_state,
                dry_run=dry_run,
                allow_live=allow_live,
                wal_recent_seconds=wal_recent_seconds,
                active_check=checker,
            )
        except (LiveWriterError, OSError, sqlite3.Error) as exc:
            return PhaseResult(
                name="migrate-legacy-state",
                status="failed",
                message=str(exc),
                actions=tuple(actions),
                exit_code=1,
            )

    if not sources_seen:
        return PhaseResult(name="migrate-legacy-state", status="ok", message=f"No legacy state at {root}.")
    return PhaseResult(
        name="migrate-legacy-state",
        status="changed" if actions else "ok",
        actions=tuple(actions),
        message=f"Legacy files under {', '.join(sources_seen)} were left in place.",
    )


_Root = Annotated[Path | None, typer.Option("--legacy-root", help="Legacy state dir (default ~/.local/share/macosconfigs).")]
_Repo = Annotated[Path | None, typer.Option("--legacy-repo", help="Legacy checkout dir containing workspace/hosts.yaml.")]
_WorkspaceDir = Annotated[Path | None, typer.Option("--legacy-workspace-dir", help="Legacy workspace SQLite state dir to snapshot.")]
_AllowLive = Annotated[bool, typer.Option("--allow-live", help="Allow SQLite snapshot even if a live writer or recent WAL is detected.")]


def register_commands(app: typer.Typer) -> None:
    """Add `migrate-legacy-state`."""

    @app.command("migrate-legacy-state")
    def _migrate(
        ctx: typer.Context,
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        legacy_root: _Root = None,
        legacy_repo: _Repo = None,
        legacy_workspace_dir: _WorkspaceDir = None,
        allow_live: _AllowLive = False,
        dry_run: DryRunFlag = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Import legacy receipts, console-script manifest, workspace hosts.yaml, and WAL-safe workspace DBs."""
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        loaded = load_or_exit(target, json_output=json_output)
        result = migrate_legacy_state(
            loaded,
            dry_run=dry_run,
            runner=runner_from(ctx) or system_runner,
            legacy_root=legacy_root,
            legacy_repo=legacy_repo,
            legacy_workspace_dir=legacy_workspace_dir,
            allow_live=allow_live,
        )
        echo_result(result, json_output=json_output, dry_run=dry_run)
        exit_for(result)
