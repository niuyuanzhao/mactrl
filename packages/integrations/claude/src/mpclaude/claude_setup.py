"""`mpclaude-setup`: install, check and remove the managed Claude Code settings, hooks and imports.

Subcommands:
  apply      reconcile every declaration in :mod:`mpclaude.claude_profile` (``--check`` is read-only)
  remove     remove the owned entries only; foreign hooks, values and rules stay untouched
  status     print each declaration's compliance (``--json`` for machines)
  claude-md  keep an ``@<path>`` import block for the global instructions file in CLAUDE.md

``apply`` also performs the two side effects the opt-outs exist for: removing a native Claude
install that shadows the Homebrew one (``autoupdater``) and an already registered
``claude-cli://`` handler app (``deeplink``).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import shutil
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path

from mpcore.fs import _lock_path_for, file_lock, read_plist_dict, write_file_locked
from mpcore.process import run_argv

from . import explain_hook, migrate_legacy as legacy_migration
from .claude_profile import (
    DEFAULT_GATEWAY_URL,
    DEFAULT_WORKSPACE_URL,
    EXPLAIN_HOOK_COMMAND,
    REQUEST_TIMEOUT_MS,
    SetupContext,
    declarations,
    default_bin_dir,
    load_fragment_file,
    stage_kill_guard_hook,
)
from .integration_settings import resolve_settings
from .settings import SettingsReconciler, config_dir

URL_HANDLER_APP = "Applications/Claude Code URL Handler.app"
URL_HANDLER_BUNDLE_ID = "com.anthropic.claude-code-url-handler"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
              "LaunchServices.framework/Support/lsregister")
BLOCK_NAME = "macos-platform"
RETIRED_AGENT_FILES = ("gpt-auditor.md", "gpt-deep-worker.md", "gpt-worker.md")
RESPAWN_OPTOUT_OWNERS = ("autoupdater", "bg-isolation", "deeplink", "feedback-optout", "artifact-optout")


# ── Side effects of the opt-outs ────────────────────────────────────────

def _libproc_executing(paths: Iterable[str]) -> set[str]:
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    wanted = {os.path.realpath(path) for path in paths}
    found: set[str] = set()
    result = run_argv(["/bin/ps", "-xo", "pid="], timeout=10)
    for line in result.stdout.decode(errors="replace").split():
        if not line.strip().isdigit():
            continue
        buffer = ctypes.create_string_buffer(4096)
        size = lib.proc_pidpath(int(line), buffer, 4096)
        if size > 0:
            path = os.path.realpath(buffer.raw[:size].decode(errors="replace"))
            if path in wanted:
                found.add(path)
    return found


def remove_native_shadow(home: Path, *, check: bool = False,
                         executing: Callable[[Iterable[str]], set[str]] = _libproc_executing) -> list[str]:
    """Remove a native Claude install shadowing Homebrew's; keep binaries a process is executing."""
    link = home / ".local/bin/claude"
    versions = home / ".local/share/claude/versions"
    removed: list[str] = []
    if link.is_symlink() and os.path.realpath(link).startswith(os.path.realpath(versions) + os.sep):
        removed.append(str(link))
        if not check:
            link.unlink()
    if versions.is_dir():
        files = [path for path in versions.iterdir() if path.is_file() and not path.is_symlink()]
        busy = executing([str(path) for path in files]) if files else set()
        for path in files:
            if os.path.realpath(path) in busy:
                continue
            removed.append(str(path))
            if not check:
                path.unlink()
    return removed


def url_handler(home: Path) -> Path | None:
    """The Claude Code URL handler app if its bundle identifier matches; anything else is not ours."""
    app = home / URL_HANDLER_APP
    info = read_plist_dict(app / "Contents/Info.plist")
    if info is None:
        return None
    return app if info.get("CFBundleIdentifier") == URL_HANDLER_BUNDLE_ID else None


def remove_url_handler(home: Path, *, check: bool = False, lsregister: str = LSREGISTER) -> Path | None:
    """Unregister and delete the handler app; return it (or None when absent).

    If ``lsregister -u`` returns non-zero or times out, warn on stderr and still delete the bundle
    (matching legacy ``sync-deeplink.sh``).
    """
    app = url_handler(home)
    if app is None or check:
        return app
    try:
        result = run_argv([lsregister, "-u", str(app)], timeout=60)
    except OSError as exc:
        print(f"warning: lsregister -u failed ({exc}); still deleting {app}", file=sys.stderr)
    else:
        if result.timed_out or result.returncode != 0:
            print(f"warning: lsregister -u failed (exit {result.returncode}); still deleting {app}", file=sys.stderr)
    shutil.rmtree(app)
    return app


def _is_retired_agent_symlink(link: Path, name: str, managed_dirs: Sequence[Path]) -> bool:
    if not link.is_symlink():
        return False
    try:
        raw = os.readlink(link)
    except OSError:
        return False
    raw_path = Path(raw)
    resolved = (raw_path if raw_path.is_absolute() else (link.parent / raw_path)).resolve()
    for src in managed_dirs:
        src_resolved = src.resolve()
        if raw in (str(src_resolved / name), str(src / name)):
            return True
        if resolved == src_resolved / name or resolved.parent == src_resolved:
            return True
    # Also recognize dangling legacy symlinks ending in /claude/agents/<name>.
    parts = raw_path.parts
    if len(parts) >= 3 and parts[-3:] == ("claude", "agents", name):
        return True
    return False


def remove_retired_agent_symlinks(
    agents_dir: Path, *, check: bool = False, managed_dirs: Sequence[Path] = (),
) -> list[Path]:
    """Remove retired vendor-branded agent symlinks from ``~/.claude/agents/``.

    Regular files, custom agents and symlinks pointing elsewhere are untouched.
    """
    removed: list[Path] = []
    if not agents_dir.is_dir():
        return removed
    for name in RETIRED_AGENT_FILES:
        target = agents_dir / name
        if not _is_retired_agent_symlink(target, name, managed_dirs):
            continue
        removed.append(target)
        if not check:
            target.unlink()
    return removed


def default_tools_dest(env: Mapping[str, str] | None = None) -> Path:
    """User-level ``claude-select-tools.txt`` path checked by ``mpclaude.select_model``."""
    source = os.environ if env is None else env
    home = Path(source.get("HOME") or Path.home())
    config_home = Path(source.get("XDG_CONFIG_HOME") or home / ".config")
    return config_home / "mpclaude" / "claude-select-tools.txt"


def sync_tools_file(source: Path, dest: Path, *, check: bool = False) -> str:
    """Install ``claude-select-tools.txt`` from ``source`` to ``dest`` atomically; return unchanged|changed|would-change."""
    if not source.is_absolute():
        raise ValueError("claude_select_tools_source must be an absolute path.")
    if not source.is_file():
        raise FileNotFoundError(f"claude-select tools source not found: {source}")
    want = source.read_bytes()
    with contextlib.nullcontext() if check else file_lock(_lock_path_for(dest)):
        try:
            current = dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
        except OSError:
            current = None
        if current == want:
            return "unchanged"
        if check:
            return "would-change"
        if dest.is_symlink():
            dest.unlink()
        write_file_locked(dest, want, already_locked=True, file_mode=0o644)
        return "changed"


# ── Global instructions import block ────────────────────────────────────

def _markers(name: str) -> tuple[str, str]:
    return f"# >>> {name} >>>", f"# <<< {name} <<<"


def strip_blocks(text: str, names: Sequence[str]) -> str:
    """Remove every exact-line marker block for ``names``; trim surrounding blank lines."""
    pairs = [_markers(name) for name in names]
    out, skip_until = [], None
    for line in text.split("\n"):
        if skip_until is not None:
            if line == skip_until:
                skip_until = None
            continue
        match = next((end for begin, end in pairs if line == begin), None)
        if match is not None:
            skip_until = match
            continue
        out.append(line)
    return "\n".join(out).strip("\n")


def render_import_block(current: str, source: Path, *, name: str = BLOCK_NAME,
                        legacy_names: Sequence[str] = ()) -> str:
    """Return CLAUDE.md content with our import block first and the rest preserved."""
    begin, end = _markers(name)
    rest = strip_blocks(current, (name, *legacy_names))
    block = f"{begin}\n@{source}\n{end}"
    return (f"{block}\n\n{rest}" if rest else block) + "\n"


def sync_import_block(dest: Path, source: Path, *, name: str = BLOCK_NAME, legacy_names: Sequence[str] = (),
                      check: bool = False, uninstall: bool = False) -> str:
    """Install, verify or remove the import block; return ``unchanged|changed|would-change|removed|absent``."""
    if not source.is_absolute():
        raise ValueError("The global instructions source must be an absolute path.")
    if not uninstall and not source.is_file():
        raise FileNotFoundError(f"Global instructions source not found: {source}")
    with contextlib.nullcontext() if check else file_lock(_lock_path_for(dest)):
        try:
            current = dest.read_text(encoding="utf-8")
        except FileNotFoundError:
            current = None
        if uninstall:
            if current is None:
                return "absent"
            rest = strip_blocks(current, (name, *legacy_names))
            if rest == current.strip("\n"):
                return "absent"
            if check:
                return "would-change"
            if rest:
                write_file_locked(dest, (rest + "\n").encode(), already_locked=True,
                                  file_mode=0o644)
            else:
                dest.unlink()
            return "removed"
        want = render_import_block(current or "", source, name=name, legacy_names=legacy_names)
        if current == want:
            return "unchanged"
        if check:
            return "would-change"
        write_file_locked(dest, want.encode(), already_locked=True, file_mode=0o644)
        return "changed"


# ── CLI ─────────────────────────────────────────────────────────────────

def _resolve_integration_settings(args: argparse.Namespace) -> Any:
    explicit = getattr(args, "integration_settings", None)
    return resolve_settings(settings_path=explicit)


def _context(args: argparse.Namespace, *, integration: Any | None = None) -> SetupContext:
    cfg = _resolve_integration_settings(args) if integration is None else integration
    bin_dir = Path(args.bin_dir) if getattr(args, "bin_dir", None) else default_bin_dir()
    markers: dict[str, tuple[str, ...]] = {k: tuple(v) for k, v in cfg.legacy_markers.items()}
    for item in getattr(args, "legacy_marker", None) or ():
        owner, _, marker = item.partition("=")
        if not owner or not marker:
            raise SystemExit("--legacy-marker expects OWNER=MARKER.")
        markers[owner] = tuple(dict.fromkeys((*markers.get(owner, ()), marker)))
    fragments = tuple(load_fragment_file(Path(p)) for p in (getattr(args, "fragment", None) or ()))
    frag_dirs = tuple(Path(p) for p in (getattr(args, "fragment_dir", None) or ()))
    workspace_url = getattr(args, "workspace_url", None) or cfg.workspace_url or DEFAULT_WORKSPACE_URL
    gateway_url = getattr(args, "gateway_url", None) or cfg.gateway_url or DEFAULT_GATEWAY_URL
    timeout_ms = getattr(args, "timeout_ms", None)
    if timeout_ms is None:
        timeout_ms = REQUEST_TIMEOUT_MS
    return SetupContext(
        bin_dir=bin_dir.absolute(),
        workspace_url=workspace_url,
        gateway_url=gateway_url,
        request_timeout_ms=timeout_ms,
        extra_markers=markers,
        external_fragments=fragments,
        fragment_dirs=frag_dirs,
    )


def _reconciler(args: argparse.Namespace, *, integration: Any | None = None) -> tuple[SettingsReconciler, list[str]]:
    ctx = _context(args, integration=integration)
    decls = declarations(ctx, only=getattr(args, "only", None) or (), skip=getattr(args, "skip", None) or ())
    settings_arg = getattr(args, "settings", None)
    settings = Path(settings_arg) if settings_arg else config_dir() / "settings.json"
    rotate_arg = getattr(args, "rotate_dir", None)
    rotate = Path(rotate_arg) if rotate_arg else settings.parent / "mp-settings-backups"
    return SettingsReconciler(settings, decls, rotate_dir=rotate, replace=bool(getattr(args, "replace", False))), [d.owner for d in decls]


def _cmd_apply(args: argparse.Namespace, *, uninstall: bool) -> int:
    integration = _resolve_integration_settings(args)
    reconciler, owners = _reconciler(args, integration=integration)
    hook_dir = Path(args.bin_dir) if args.bin_dir else default_bin_dir()
    check = bool(getattr(args, "check", False) or getattr(args, "dry_run", False))
    emit_json = bool(getattr(args, "json", False))
    actions: list[str] = []
    warnings: list[str] = []
    if not uninstall and "concept-explain" in owners and not (hook_dir / EXPLAIN_HOOK_COMMAND).exists():
        msg = (f"hook commands point at {hook_dir}, which has no {EXPLAIN_HOOK_COMMAND}; "
               "install claude-code-kit or pass --bin-dir.")
        warnings.append(msg)
        if not emit_json:
            print(f"warning: {msg}", file=sys.stderr)
    if not uninstall and "concept-explain" in owners and not check:
        key = Path(args.explain_key) if args.explain_key else explain_hook.key_path(for_create=True)
        if explain_hook.ensure_key(key):
            actions.append(f"Created the concept handoff key {key}.")
            if not emit_json:
                print(f"Created the concept handoff key {key}.")
    staged_kill_guard_changed = False
    if not uninstall and "kill-guard" in owners:
        staged_script, staged_kill_guard_changed = stage_kill_guard_hook(check=check)
        if staged_kill_guard_changed:
            msg = f"kill-guard: {'would stage' if check else 'staged'} standalone hook at {staged_script}."
            actions.append(msg)
            if not emit_json:
                print(msg)
    report = reconciler.remove(check=check) if uninstall else reconciler.apply(check=check)
    for owner, events in report.stale_events.items():
        msg = f"{owner}: replaced outdated hook entries for {', '.join(events)}."
        actions.append(msg)
        if not emit_json:
            print(msg)
    for owner, error in report.errors.items():
        if not emit_json:
            print(f"{owner}: settings unchanged: {error}", file=sys.stderr)
    verb = "remove" if uninstall else "apply"
    if report.changed:
        msg = (("Would " + verb if check else ("Removed" if uninstall else "Applied"))
               + f" settings for: {', '.join(report.owners_changed)} ({report.path}).")
        actions.append(msg)
        if not emit_json:
            print(msg)
    status = 1 if report.errors or (check and (report.changed or staged_kill_guard_changed)) else 0
    if uninstall:
        if emit_json:
            payload = {
                "status": "failed" if report.errors else ("changed" if report.changed else "ok"),
                "message": "; ".join(f"{o}: {e}" for o, e in report.errors.items()),
                "actions": actions,
                "warnings": warnings,
            }
            print(json.dumps(payload, ensure_ascii=False))
            return 1 if report.errors else (1 if check and report.changed else 0)
        return status
    home = Path(args.home) if args.home else Path.home()
    settings_file = Path(args.settings) if args.settings else config_dir() / "settings.json"
    side_changed = staged_kill_guard_changed
    try:
        if "autoupdater" in owners:
            shadow = remove_native_shadow(home, check=check)
            if shadow:
                side_changed = True
                msg = (f"Native Claude install shadowing Homebrew: {'would remove' if check else 'removed'} "
                       + ", ".join(shadow))
                actions.append(msg)
                if not emit_json:
                    print(msg)
                status = status or int(check)
        if "deeplink" in owners:
            app = remove_url_handler(home, check=check, lsregister=args.lsregister)
            if app is not None:
                side_changed = True
                msg = f"Claude Code URL handler: {'would remove' if check else 'removed'} {app}"
                actions.append(msg)
                if not emit_json:
                    print(msg)
                status = status or int(check)
        if "subagent-routing" in owners:
            retired = remove_retired_agent_symlinks(settings_file.parent / "agents", check=check)
            if retired:
                side_changed = True
                names = ", ".join(path.name for path in retired)
                msg = f"Retired subagent symlinks: {'would remove' if check else 'removed'} {names}"
                actions.append(msg)
                if not emit_json:
                    print(msg)
                status = status or int(check)
        tools_src = Path(args.tools_source) if args.tools_source else integration.claude_select_tools_source
        if tools_src is not None and not args.only:
            tools_dest = default_tools_dest({**os.environ, "HOME": str(home)}) if args.home else default_tools_dest()
            outcome = sync_tools_file(tools_src, tools_dest, check=check)
            if outcome != "unchanged":
                side_changed = True
                msg = f"claude-select tools ({tools_dest}): {outcome}"
                actions.append(msg)
                if not emit_json:
                    print(msg)
                status = status or int(check)
    except OSError as exc:
        if emit_json:
            print(json.dumps({"status": "failed", "message": f"Opt-out cleanup failed: {exc}",
                              "actions": actions, "warnings": warnings}, ensure_ascii=False))
        else:
            print(f"Opt-out cleanup failed: {exc}", file=sys.stderr)
        return 1
    if emit_json:
        changed = bool(report.changed or side_changed)
        payload = {
            "status": "failed" if report.errors else ("changed" if changed else "ok"),
            "message": "; ".join(f"{o}: {e}" for o, e in report.errors.items()),
            "actions": actions,
            "warnings": warnings,
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 1 if report.errors else (0 if getattr(args, "dry_run", False) else status)
    return status


def sync_respawn_optouts(
    *,
    settings_file: Path | None = None,
    home: Path | None = None,
    check: bool = False,
    lsregister: str = LSREGISTER,
) -> int:
    """Re-assert the five legacy respawn opt-outs (autoupdater, bg-isolation, deeplink, feedback, artifact).

    Mirrors legacy ``respawn-sessions.sh``: each opt-out is applied (or checked in dry-run mode)
    along with the native shadow and URL handler cleanups. Failures are reported on stderr and do
    not abort the rollout.
    """
    target_settings = settings_file or config_dir() / "settings.json"
    target_home = home or Path.home()
    ctx = SetupContext(bin_dir=default_bin_dir())
    reconciler = SettingsReconciler(
        target_settings,
        declarations(ctx, only=RESPAWN_OPTOUT_OWNERS),
        rotate_dir=target_settings.parent / "mp-settings-backups",
    )
    report = reconciler.apply(check=check)
    for owner, error in report.errors.items():
        print(f"{owner}: settings unchanged: {error}", file=sys.stderr)
    status = 1 if report.errors or (check and report.changed) else 0
    try:
        shadow = remove_native_shadow(target_home, check=check)
        if shadow:
            print(f"Native Claude install shadowing Homebrew: {'would remove' if check else 'removed'} "
                  + ", ".join(shadow))
            status = status or int(check)
        app = remove_url_handler(target_home, check=check, lsregister=lsregister)
        if app is not None:
            print(f"Claude Code URL handler: {'would remove' if check else 'removed'} {app}")
            status = status or int(check)
    except OSError as exc:
        print(f"Opt-out cleanup failed: {exc}", file=sys.stderr)
        status = 1
    return status


def _cmd_status(args: argparse.Namespace) -> int:
    reconciler, _ = _reconciler(args)
    rows = reconciler.inspect()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
    else:
        for row in rows:
            print(f"  {'on ' if row['on'] else 'off'}  {row['owner']}  {row['title']}")
    return 0 if all(row["on"] for row in rows) else 1


def _cmd_claude_md(args: argparse.Namespace) -> int:
    integration = _resolve_integration_settings(args)
    emit_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    check_flag = bool(getattr(args, "check", False))
    check = check_flag or dry_run
    raw_source = args.source
    if raw_source and "{" in raw_source and "}" in raw_source:
        raw_source = None
    source_path = Path(raw_source) if raw_source else integration.global_claude_md
    if source_path is None:
        msg = "global_claude_md is not configured; pass --source or set MPCLAUDE_SETTINGS."
        if emit_json:
            print(json.dumps({"status": "failed", "message": msg, "actions": [], "warnings": []}, ensure_ascii=False))
        else:
            print(msg, file=sys.stderr)
        return 1
    dest = Path(args.dest) if args.dest else config_dir() / "CLAUDE.md"
    legacy_names = tuple(dict.fromkeys((*(args.legacy_block_name or ()), *integration.legacy_block_names)))
    try:
        result = sync_import_block(
            dest,
            source_path,
            name=args.block_name,
            legacy_names=legacy_names,
            check=check,
            uninstall=args.uninstall,
        )
    except (ValueError, OSError) as exc:
        if emit_json:
            print(json.dumps({"status": "failed", "message": str(exc), "actions": [], "warnings": []}, ensure_ascii=False))
            return 1
        raise
    messages = {
        "changed": f"Injected the global instructions import: {dest} -> {source_path}",
        "removed": f"Removed the {args.block_name} block from {dest}.",
        "would-change": f"{dest} lacks the current import block.",
        "unchanged": "The global CLAUDE.md import is current.",
        "absent": f"No managed block in {dest}.",
    }
    actions: list[str] = []
    changed = result in ("changed", "removed", "would-change")
    if changed:
        actions.append(messages[result])
    if not emit_json:
        print(messages[result], file=sys.stderr if result == "would-change" else sys.stdout)
    rc = 1 if (result == "would-change" and not dry_run) else 0

    if not args.uninstall:
        tools_src: Path | None = None
        if getattr(args, "tools_source", None):
            tools_src = Path(args.tools_source)
        elif integration.claude_select_tools_source is not None:
            tools_src = integration.claude_select_tools_source
        else:
            sibling = source_path.parent / "claude-select-tools.txt"
            if sibling.is_file():
                tools_src = sibling
        if tools_src is not None:
            tools_dest = Path(args.tools_dest) if getattr(args, "tools_dest", None) else default_tools_dest()
            try:
                tools_outcome = sync_tools_file(tools_src, tools_dest, check=check)
            except (ValueError, OSError) as exc:
                if emit_json:
                    print(json.dumps(
                        {"status": "failed", "message": str(exc), "actions": actions, "warnings": []},
                        ensure_ascii=False,
                    ))
                    return 1
                raise
            if tools_outcome != "unchanged":
                changed = True
                tmsg = {
                    "changed": f"Installed claude-select tools: {tools_dest} <- {tools_src}",
                    "would-change": f"{tools_dest} does not match {tools_src}.",
                }[tools_outcome]
                actions.append(tmsg)
                if not emit_json:
                    print(tmsg, file=sys.stderr if tools_outcome == "would-change" else sys.stdout)
                if tools_outcome == "would-change" and not dry_run:
                    rc = 1
    if emit_json:
        print(json.dumps(
            {
                "status": "changed" if changed else "ok",
                "message": "" if changed else messages[result],
                "actions": actions,
                "warnings": [],
            },
            ensure_ascii=False,
        ))
    return rc


def _cmd_tools(args: argparse.Namespace) -> int:
    integration = _resolve_integration_settings(args)
    source = Path(args.source) if args.source else integration.claude_select_tools_source
    if source is None:
        print("claude_select_tools_source is not configured; pass --source.", file=sys.stderr)
        return 2
    dest = Path(args.dest) if args.dest else default_tools_dest()
    outcome = sync_tools_file(source, dest, check=args.check)
    messages = {"changed": f"Installed claude-select tools: {dest} <- {source}",
                "would-change": f"{dest} does not match {source}.",
                "unchanged": f"claude-select tools at {dest} are current."}
    print(messages[outcome], file=sys.stderr if outcome == "would-change" else sys.stdout)
    return 1 if outcome == "would-change" else 0


def _cmd_knowledge(args: argparse.Namespace) -> int:
    from . import knowledge_location

    settings_arg = getattr(args, "settings", None)
    integration = resolve_settings(settings_path=settings_arg)
    check = bool(getattr(args, "dry_run", False) or getattr(args, "check", False))
    if integration.knowledge_vault is None:
        result = {
            "status": "skipped",
            "message": "knowledge_vault is not configured in the Claude integration settings",
            "actions": [],
            "warnings": [],
        }
    else:
        changes, problems = knowledge_location.sync_vault_location(
            integration.knowledge_vault,
            bundle_settings=integration.workspace_bundle_settings,
            check=check,
        )
        raw = knowledge_location.describe(changes, problems)
        result = {
            "status": raw["status"],
            "message": raw.get("message", ""),
            "actions": list(raw.get("actions", ())),
            "warnings": list(raw.get("warnings", ())),
        }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for line in result["actions"]:
            print(line)
        if result["message"]:
            print(result["message"], file=sys.stderr if result["status"] == "failed" else sys.stdout)
    if result["status"] == "failed":
        return 1
    if getattr(args, "check", False) and not getattr(args, "dry_run", False) and result["status"] == "changed":
        return 1
    return 0


def _cmd_manage(args: argparse.Namespace) -> int:
    action = args.action or "apply"
    args.only = [args.owner]
    args.skip = []
    if action == "status":
        return _cmd_status(args)
    if action == "uninstall":
        return _cmd_apply(args, uninstall=True)
    return _cmd_apply(args, uninstall=False)


def _load_profile_for_service(profile_path: Path | None) -> Any | None:
    """Load and template-expand service declarations from a profile YAML (or ``$MACTRL_PROFILE`` / ``$MACCTL_PROFILE``)."""
    from mpcore.plugin_manifest import load_service_profile_yaml

    return load_service_profile_yaml(profile_path)


def _default_yolonot_profile(integration: Any, *, plist_dir: Path | None = None) -> Any:
    """Build a fallback profile declaring the yolonot-keep-approvals LaunchAgent when no profile YAML is provided."""
    from types import SimpleNamespace
    from mpcore.launchd import ServiceSpec
    from .manifest import YOLONOT_DEFAULT_LABEL

    home = Path.home()
    data_root = integration.yolonot_data_root or (home / "Documents" / "DockerData")
    watch_dir: Path | None = None
    if data_root.is_dir():
        for child in sorted(data_root.iterdir()):
            cand = child / ".yolonot" / "sessions"
            if cand.is_dir():
                watch_dir = cand
                break
    if watch_dir is None:
        watch_dir = data_root / "gateway" / ".yolonot" / "sessions"
    bin_dir = default_bin_dir()
    tool_bin = shutil.which("mpclaude-yolonot-approvals") or str(bin_dir / "mpclaude-yolonot-approvals")
    anchor = home / "Applications" / "Workspace Host.app" / "Contents" / "MacOS" / "workspace-host"
    if anchor.is_file() and os.access(anchor, os.X_OK):
        prog_args = [str(anchor), "--once", "--", tool_bin]
    else:
        prog_args = [tool_bin]
    target_dir = plist_dir or (home / "Library" / "LaunchAgents")
    spec = ServiceSpec(
        label=YOLONOT_DEFAULT_LABEL,
        program_arguments=prog_args,
        environment_variables={"DOCKER_DATA_ROOT": str(data_root)},
        watch_paths=[str(watch_dir)],
        run_at_load=True,
        throttle_interval=1,
        plist_dir=str(target_dir),
    )
    return SimpleNamespace(
        state_dir=None,
        services=[spec],
        enabled_modules=[],
        service_modules={},
    )


def _cmd_yolonot(args: argparse.Namespace) -> int:
    from . import services, yolonot_approvals
    from .manifest import YOLONOT_SERVICE_SUFFIX

    integration = _resolve_integration_settings(args)
    action = args.action or "install"
    check = bool(getattr(args, "dry_run", False) or getattr(args, "check", False))
    emit_json = bool(getattr(args, "json", False))

    if action == "run":
        root = args.data_root or (str(integration.yolonot_data_root) if integration.yolonot_data_root else None)
        run_args: list[str] = []
        if root:
            run_args.extend(["--data-root", root])
        if emit_json:
            run_args.append("--json")
        return yolonot_approvals.main(run_args)

    raw_profile = getattr(args, "profile", None)
    if raw_profile and "{" in str(raw_profile) and "}" in str(raw_profile):
        raw_profile = None
    profile_path = Path(raw_profile).expanduser() if raw_profile else None
    plist_dir = Path(args.plist_dir).expanduser() if getattr(args, "plist_dir", None) else None
    profile = _load_profile_for_service(profile_path)
    if profile is None or services.declared_label(profile, YOLONOT_SERVICE_SUFFIX) is None:
        if action == "uninstall" and profile is not None:
            pass
        else:
            profile = _default_yolonot_profile(integration, plist_dir=plist_dir)

    if action == "uninstall":
        if check:
            from mpcore.launchd import LaunchdAdapter
            label = services.declared_label(profile, YOLONOT_SERVICE_SUFFIX) or "org.macos-platform.yolonot-keep-approvals"
            target = plist_dir or Path.home() / "Library" / "LaunchAgents"
            exists = (target / f"{label}.plist").is_file()
            status = "changed" if exists else "ok"
            message = f"{label} would be removed" if exists else f"{label} is not installed"
        else:
            status, message = services.uninstall_service(profile, YOLONOT_SERVICE_SUFFIX, plist_dir=plist_dir)
    elif action == "status":
        try:
            status, message = services.install_service(profile, YOLONOT_SERVICE_SUFFIX, check=True, plist_dir=plist_dir)
        except LookupError as exc:
            status, message = "failed", str(exc)
    else:
        # install: ensure WatchPaths exist before loading so launchd actually fires
        if not check:
            for spec in getattr(profile, "services", ()) or ():
                if getattr(spec, "label", "").endswith(YOLONOT_SERVICE_SUFFIX):
                    for wp in getattr(spec, "watch_paths", ()) or ():
                        Path(wp).mkdir(parents=True, exist_ok=True)
        try:
            status, message = services.install_service(profile, YOLONOT_SERVICE_SUFFIX, check=check, plist_dir=plist_dir)
        except LookupError as exc:
            status, message = "failed", str(exc)

    if emit_json:
        print(json.dumps({
            "status": status,
            "message": message,
            "actions": [message] if status == "changed" else [],
            "warnings": [],
        }, ensure_ascii=False))
    else:
        print(message, file=sys.stderr if status in ("failed", "missing") else sys.stdout)

    if status == "failed":
        return 1
    if status == "missing":
        return 2
    if (action == "status" or getattr(args, "check", False)) and not getattr(args, "dry_run", False) and status == "changed":
        return 1
    return 0


def _cmd_migrate_legacy(args: argparse.Namespace) -> int:
    report = legacy_migration.migrate_legacy(
        home=Path(args.home) if args.home else None,
        legacy_root=Path(args.legacy_root) if args.legacy_root else None,
        target_state_dir=Path(args.state_dir) if args.state_dir else None,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps({
            "dry_run": report.dry_run,
            "copied": list(report.copied),
            "skipped_existing": list(report.skipped_existing),
            "missing_sources": list(report.missing_sources),
        }, ensure_ascii=False, indent=2))
        return 0
    verb = "Would copy" if report.dry_run else "Copied"
    for item in report.copied:
        print(f"{verb}: {item}")
    for item in report.skipped_existing:
        print(f"Kept existing: {item}")
    if not report.copied:
        print("Legacy cutover migration: nothing to copy.")
    return 0


def _add_settings_flags(cmd: argparse.ArgumentParser, *, include_filter: bool = True) -> None:
    cmd.add_argument("--settings", help="settings.json path (default: $CLAUDE_CONFIG_DIR or ~/.claude)")
    cmd.add_argument("--integration-settings", help="path to integration.yaml (default: $MPCLAUDE_SETTINGS)")
    cmd.add_argument("--bin-dir", help="directory holding the hook console scripts")
    cmd.add_argument("--workspace-url", default=None)
    cmd.add_argument("--gateway-url", default=None)
    cmd.add_argument("--timeout-ms", type=int, default=None)
    if include_filter:
        cmd.add_argument("--only", action="append", help="limit to an owner (repeatable)")
        cmd.add_argument("--skip", action="append", help="skip an owner (repeatable)")
    cmd.add_argument("--fragment", action="append", help="external JSON/TOML settings fragment file (repeatable)")
    cmd.add_argument("--fragment-dir", action="append", help="directory of external JSON/TOML settings fragments (repeatable)")
    cmd.add_argument("--legacy-marker", action="append", help="OWNER=MARKER claimed as a retired hook entry")
    cmd.add_argument("--rotate-dir", help="timestamped backup directory")
    cmd.add_argument("--replace", action="store_true", help="replace explicit conflicting values")
    cmd.add_argument("--home", help="home directory for opt-out cleanup")
    cmd.add_argument("--explain-key", help="concept handoff HMAC key path")
    cmd.add_argument("--tools-source", help="claude-select-tools.txt source to install to ~/.config/mpclaude/")
    cmd.add_argument("--lsregister", default=LSREGISTER)
    cmd.add_argument("--check", action="store_true", help="report without writing (exit 1 if changes needed)")
    cmd.add_argument("--dry-run", action="store_true", help="report planned changes without writing")
    cmd.add_argument("--json", action="store_true")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mpclaude-setup", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("apply", "remove", "status"):
        cmd = sub.add_parser(name)
        _add_settings_flags(cmd, include_filter=True)

    manage = sub.add_parser("manage", help="apply, check, or uninstall a single settings owner")
    manage.add_argument("owner", help="settings declaration owner name")
    manage.add_argument("action", nargs="?", choices=("apply", "install", "status", "uninstall"), default="apply")
    _add_settings_flags(manage, include_filter=False)

    md = sub.add_parser("claude-md")
    md.add_argument("--source", default=None, help="absolute path of the global instructions file (default from MPCLAUDE_SETTINGS)")
    md.add_argument("--dest", help="CLAUDE.md path (default: $CLAUDE_CONFIG_DIR or ~/.claude)")
    md.add_argument("--tools-source", help="optional claude-select-tools.txt source override")
    md.add_argument("--tools-dest", help="optional claude-select-tools.txt destination override")
    md.add_argument("--integration-settings", help="path to integration.yaml (default: $MPCLAUDE_SETTINGS)")
    md.add_argument("--block-name", default=BLOCK_NAME)
    md.add_argument("--legacy-block-name", action="append", help="retired block name to replace")
    md.add_argument("--check", action="store_true")
    md.add_argument("--dry-run", action="store_true")
    md.add_argument("--json", action="store_true")
    md.add_argument("--uninstall", action="store_true")

    know = sub.add_parser("knowledge", help="check/pin the KnowledgeVault location")
    know.add_argument("--settings", help="path to integration.yaml (default: $MPCLAUDE_SETTINGS)")
    know.add_argument("--dry-run", action="store_true")
    know.add_argument("--check", action="store_true")
    know.add_argument("--json", action="store_true")

    yolo = sub.add_parser("yolonot", help="manage yolonot-keep-approvals LaunchAgent or prune denied markers")
    yolo.add_argument("action", nargs="?", choices=("install", "uninstall", "status", "run"), default="install")
    yolo.add_argument("--profile", help="machine profile YAML path")
    yolo.add_argument("--plist-dir", help="override LaunchAgents directory (tests)")
    yolo.add_argument("--data-root", help="override DOCKER_DATA_ROOT for run")
    yolo.add_argument("--integration-settings", help="path to integration.yaml (default: $MPCLAUDE_SETTINGS)")
    yolo.add_argument("--dry-run", action="store_true")
    yolo.add_argument("--check", action="store_true")
    yolo.add_argument("--json", action="store_true")

    tools = sub.add_parser("tools")
    tools.add_argument("--source", help="absolute path of claude-select-tools.txt (default from integration.yaml)")
    tools.add_argument("--dest", help="destination path (default ~/.config/mpclaude/claude-select-tools.txt)")
    tools.add_argument("--integration-settings", help="path to integration.yaml (default: $MPCLAUDE_SETTINGS)")
    tools.add_argument("--check", action="store_true")

    mig = sub.add_parser("migrate-legacy")
    mig.add_argument("--legacy-root", help="optional path to the frozen legacy repository")
    mig.add_argument("--home", help="home directory override (tests)")
    mig.add_argument("--state-dir", help="mpclaude state dir override (tests)")
    mig.add_argument("--dry-run", action="store_true", help="report what would be copied without writing")
    mig.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["--wrapper-manifest"]:
        from .manifest import wrapper_manifest

        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    args = _build_parser().parse_args(raw)
    try:
        if args.command == "claude-md":
            return _cmd_claude_md(args)
        if args.command == "tools":
            return _cmd_tools(args)
        if args.command == "knowledge":
            return _cmd_knowledge(args)
        if args.command == "manage":
            return _cmd_manage(args)
        if args.command == "yolonot":
            return _cmd_yolonot(args)
        if args.command == "migrate-legacy":
            return _cmd_migrate_legacy(args)
        if args.command == "status":
            return _cmd_status(args)
        return _cmd_apply(args, uninstall=args.command == "remove")
    except (ValueError, OSError) as exc:
        print(f"mpclaude-setup: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
