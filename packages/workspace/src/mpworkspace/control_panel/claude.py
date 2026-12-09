"""Claude settings page (hook toggles, allowlisted env, tier/route reconciliation) and MCP management."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from functools import partial
import importlib
import json
import os
from pathlib import Path
import pkgutil
import re
import time
from typing import Any

from mpcore.fs import DigestMismatchError, sha256_hex, write_file_locked
from mpcore.process import ProcessResult, run_argv
from mpcore.cache import ObservedSource
from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok
from mpworkspace.control_panel.policy_io import RoutesFile
from mpworkspace.control_panel.settings import ClaudeSection

CliRunner = Callable[[Sequence[str], Mapping[str, str], float], ProcessResult]

ENV_KEY_ALLOW = re.compile(r"^(ANTHROPIC|CLAUDE_CODE)_[A-Z0-9_]{1,64}$")
_ENV_VAL_MAX = 512
_ENV_SECRET = ("TOKEN", "KEY", "SECRET", "PASSWORD", "AUTH")
_TIER_KEY = re.compile(r"^ANTHROPIC_DEFAULT_([A-Z0-9]+)_MODEL$")
_CTX_SUFFIX = re.compile(r"\[[^\[\]]*\]$")


def _ctx_options() -> list[dict[str, str]]:
    return [{"id": "", "label": MSG.message("claude.ctx_default_label"), "note": MSG.message("claude.ctx_default_note")},
            {"id": "[1M]", "label": "1M", "note": MSG.message("claude.ctx_1m_note")}]

_MCP_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MCP_TRANSPORTS = ("http", "sse")
_MCP_URL_OK = re.compile(r"^https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]{1,400}$")
_HEALTH_LINE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+):\s+(?P<where>.*?)\s+-\s+(?P<st>.+)$")
_HEALTH_TTL = 20.0


def _default_cli_runner(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    *,
    cwd: Path | None = None,
) -> ProcessResult:
    return run_argv(argv, env=env, timeout=timeout, cwd=cwd)


def _settings_module() -> Any:
    return importlib.import_module("mpclaude.settings")


def keydiff(before: Mapping[str, Any], after: Mapping[str, Any], allowed: frozenset[str]) -> list[str]:
    """Return top-level keys outside `allowed` whose presence or JSON value differs between two documents."""
    bad = []
    for key in sorted(set(before) | set(after)):
        if key in allowed:
            continue
        if (key in before) != (key in after):
            bad.append(key)
        elif json.dumps(before[key], sort_keys=True, ensure_ascii=False) != \
                json.dumps(after[key], sort_keys=True, ensure_ascii=False):
            bad.append(key)
    return bad


class ClaudePanel:
    """Edits `settings.json` only through `mpclaude.settings` primitives and MCP only through `claude mcp`."""

    def __init__(
        self,
        settings: ClaudeSection,
        routes_file: RoutesFile,
        *,
        env: Mapping[str, str] | None = None,
        runner: CliRunner = _default_cli_runner,
        clock: Callable[[], float] = time.monotonic,
        declarations: Callable[[], Sequence[Any]] | None = None,
        mcp_wants: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._cfg = settings
        self._declarations_source = declarations or self._entrypoint(settings.hook_declarations)
        self._mcp_wants_source = mcp_wants or self._entrypoint(settings.mcp_declarations)
        self._routes_file = routes_file
        self._env = dict(os.environ if env is None else env)
        self._runner = runner
        self._clock = clock
        self._lock = asyncio.Lock()
        self._declarations: tuple[Any, ...] | None = None
        self._health = ObservedSource(self._probe_health, ttl_seconds=_HEALTH_TTL, clock=clock)

    # ── locations ─────────────────────────────────────────────────────────

    def _explicit_config_dir(self) -> Path | None:
        if self._cfg.config_dir is not None:
            return self._cfg.config_dir
        configured = (self._env.get("CLAUDE_CONFIG_DIR") or "").strip()
        return Path(configured).expanduser() if configured else None

    def settings_path(self) -> Path:
        """Return `settings.json` under `$CLAUDE_CONFIG_DIR` (or the configured dir), else `~/.claude`."""
        explicit = self._explicit_config_dir()
        home = Path(self._env.get("HOME") or Path.home())
        return (explicit if explicit is not None else home / ".claude") / "settings.json"

    def claude_json_dir(self) -> Path:
        """Return the directory holding `.claude.json`: the config dir when set, else the home directory."""
        explicit = self._explicit_config_dir()
        return explicit if explicit is not None else Path(self._env.get("HOME") or Path.home())

    def _backups_dir(self) -> Path:
        return self.settings_path().parent / self._cfg.backups_dirname

    def cli_env(self) -> dict[str, str]:
        """Environment for `claude mcp`: inherited, CLAUDE_CONFIG_DIR only when explicitly configured."""
        env = dict(self._env)
        explicit = self._explicit_config_dir()
        if explicit is None:
            env.pop("CLAUDE_CONFIG_DIR", None)
        else:
            env["CLAUDE_CONFIG_DIR"] = str(explicit)
        return env

    # ── declarations ──────────────────────────────────────────────────────

    @staticmethod
    def _entrypoint(spec: str | None) -> Callable[[], Any] | None:
        if spec is None:
            return None

        def call() -> Any:
            return pkgutil.resolve_name(spec)()

        return call

    def declarations(self) -> tuple[Any, ...]:
        """Load hook declarations from the Claude-integration entrypoint (empty when unavailable)."""
        if self._declarations is not None:
            return self._declarations
        if self._declarations_source is None:
            return ()
        try:
            loaded = tuple(self._declarations_source())
        except (ImportError, AttributeError, ValueError, TypeError):
            return ()
        self._declarations = loaded
        return loaded

    def mcp_declared(self) -> dict[str, str] | None:
        """Return platform-managed MCP names mapped to their purpose, or None when the declaration is unavailable."""
        if self._mcp_wants_source is None:
            return None
        try:
            wants = self._mcp_wants_source()
            return {str(k): str(v or "") for k, v in dict(wants).items()}
        except (ImportError, AttributeError, ValueError, TypeError):
            return None

    def mcp_wants(self) -> dict[str, str]:
        """Return platform-managed MCP names mapped to their description (empty when the declaration is unavailable)."""
        return self.mcp_declared() or {}

    # ── settings.json state ───────────────────────────────────────────────

    def _read(self) -> tuple[bytes, str, float | None, bool]:
        path = self.settings_path()
        try:
            raw = path.read_bytes()
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            return b"", sha256_hex(b""), None, False
        return raw, sha256_hex(raw), mtime, True

    def tiers(self, env: Mapping[str, Any]) -> dict[str, Any]:
        """Reconcile `ANTHROPIC_DEFAULT_<TIER>_MODEL` values with live route names (unknown when unreadable)."""
        names, err = self._routes_file.route_names()
        tiers = []
        for key in sorted(env):
            match = _TIER_KEY.match(key)
            if not match:
                continue
            value = env[key] if isinstance(env[key], str) else ""
            route = _CTX_SUFFIX.sub("", value)
            tiers.append({"key": key, "tier": match.group(1), "value": value, "route": route,
                          "ok": None if names is None else route in names, "ctx": value[len(route):]})
        used = {t["route"] for t in tiers}
        return {"tiers": tiers, "routes": names or [],
                "unbound": [] if names is None else [n for n in names if n not in used],
                "ctx_options": _ctx_options(), "error": err}

    def state(self) -> dict[str, Any]:
        """Project hooks, env (secrets masked server-side), tier bindings and foreign key names."""
        raw, digest, mtime, exists = self._read()
        decls = self.declarations()
        try:
            module = _settings_module()
        except ImportError:
            module = None
        st: dict[str, Any] = {"hash": digest, "mtime": mtime, "exists": exists, "parse_error": None,
                              "hooks": [], "env": [], "other_keys": [],
                              "specs_ok": bool(decls) and module is not None}
        try:
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                raise ValueError(MSG.message("claude.top_level_not_object"))
        except ValueError as exc:
            st["parse_error"] = str(exc)[:200]
            return st
        if st["specs_ok"]:
            for decl in decls:
                got = module.inspect_hooks(data, decl.hooks, decl.markers)
                for event, want in decl.hooks.items():
                    item = got[event]
                    shown = item["actual"] or want
                    inner = (shown.get("hooks") or [{}])[0]
                    st["hooks"].append({
                        "id": f"{decl.owner}:{event}", "owner": decl.owner, "title": decl.title, "event": event,
                        "label": decl.labels.get(event, event), "why": decl.why.get(event, ""),
                        "risk_off": decl.risk_off.get(event, ""), "confirm_off": bool(decl.confirm_off),
                        "on": item["on"], "stale": item["stale"], "foreign": item["foreign"],
                        "matcher": shown.get("matcher"), "command": inner.get("command") or "",
                        "timeout": inner.get("timeout"),
                    })
        env = data.get("env")
        if isinstance(env, dict):
            for key in sorted(env):
                value = env[key] if isinstance(env[key], str) else json.dumps(env[key], ensure_ascii=False)
                secret = any(word in key.upper() for word in _ENV_SECRET)
                st["env"].append({"key": key, "value": None if secret else value, "secret": secret,
                                  "len": len(value), "editable": bool(ENV_KEY_ALLOW.match(key)),
                                  "tier": bool(_TIER_KEY.match(key))})
        elif env is not None:
            st["env_error"] = MSG.message("claude.env_read_only")
        st["models"] = self.tiers(env if isinstance(env, dict) else {})
        st["other_keys"] = sorted(k for k in data if k not in ("hooks", "env"))
        return st

    def _apply(self, data: dict[str, Any], op: Mapping[str, Any], module: Any) -> tuple[bool, str, frozenset[str]]:
        allowed = {"hooks", "env"}
        if "hook" in op:
            hook_id, on = op["hook"]["id"], op["hook"]["on"]
            for decl in self.declarations():
                for event, want in decl.hooks.items():
                    if f"{decl.owner}:{event}" != hook_id:
                        continue
                    allowed |= {rule.path[0] for rule in decl.values}
                    if decl.permissions.items():
                        allowed.add("permissions")
                    if on:
                        for rule in decl.values:
                            try:
                                module.assert_value(data, rule)
                            except module.OutsideKeysError as exc:
                                return False, _explicit_value_message(data, rule, exc), frozenset(allowed)
                            except ValueError as exc:
                                return False, _env_shape_message(data, exc), frozenset(allowed)
                        try:
                            if decl.permissions.items():
                                module.merge_permissions(data, decl.permissions)
                        except ValueError as exc:
                            return False, str(exc)[:200], frozenset(allowed)
                    else:
                        probe = {"hooks": deepcopy(data.get("hooks"))} if "hooks" in data else {}
                        module.merge_hooks(probe, {event: want}, decl.markers, uninstall=True)
                        last_off = all(s["actual"] is None
                                       for s in module.inspect_hooks(probe, decl.hooks, decl.markers).values())
                        if last_off:
                            try:
                                for rule in decl.values:
                                    module.assert_value(data, rule, uninstall=True)
                                if decl.permissions.items():
                                    module.merge_permissions(data, decl.permissions, uninstall=True)
                            except ValueError as exc:
                                return False, _env_shape_message(data, exc), frozenset(allowed)
                    try:
                        module.merge_hooks(data, {event: want}, decl.markers, uninstall=not on)
                    except ValueError as exc:
                        return False, str(exc)[:200], frozenset(allowed)
                    return True, "", frozenset(allowed)
            return False, MSG.message("claude.unknown_hook", hook=hook_id), frozenset(allowed)
        env = data.get("env")
        if env is None:
            env = {}
        if not isinstance(env, dict):
            return False, MSG.message("claude.env_not_object_refused"), frozenset(allowed)
        for key in op["env"].get("unset") or []:
            env.pop(key, None)
        env.update(op["env"].get("set") or {})
        if env:
            data["env"] = env
        else:
            data.pop("env", None)
        return True, "", frozenset(allowed)

    def write(self, base: str, op: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """CAS-guarded write touching only hooks/env (plus the toggled declaration's own keys)."""
        module = _settings_module()
        path = self.settings_path()
        raw, digest, _mtime, exists = self._read()
        if digest != base:
            return 409, {"error": "stale", "detail": MSG.message("claude.stale_before_write")}
        try:
            before = json.loads(raw) if raw.strip() else {}
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                raise ValueError(MSG.message("claude.top_level_not_object"))
        except ValueError as exc:
            return 409, {"error": "parse_error", "detail": MSG.message("claude.parse_error", exc=exc)[:200]}
        good, detail, allowed = self._apply(data, op, module)
        if not good:
            return 400, {"error": "bad_request", "detail": detail}
        bad = keydiff(before, data, allowed)
        if bad:
            return 500, {"error": "keydiff", "detail": MSG.message("claude.keydiff", keys="、".join(bad))}
        if exists and module.render_settings(data) == raw:
            return 200, {"ok": True, "noop": True}
        try:
            module.save_settings(path, data, expected=raw if exists else None, rotate_dir=self._backups_dir())
        except DigestMismatchError:
            return 409, {"error": "stale", "detail": MSG.message("claude.stale_during_write")}
        try:
            back = json.loads(path.read_bytes())
            if keydiff(before, back, allowed):
                raise ValueError(MSG.message("claude.verify_other_keys"))
            for key in sorted(allowed):
                if json.dumps(back.get(key), sort_keys=True) != json.dumps(data.get(key), sort_keys=True):
                    raise ValueError(MSG.message("claude.verify_key_mismatch", name=key))
        except (OSError, ValueError) as exc:
            try:
                if exists:
                    write_file_locked(path, raw, mode="atomic", file_mode=0o600)
                else:
                    path.unlink(missing_ok=True)
                note = MSG.message("claude.verify_restored")
            except OSError as restore_exc:
                note = MSG.message("claude.verify_restore_failed", exc=restore_exc, backups=self._backups_dir())
            return 500, {"error": "verify_failed", "detail": MSG.message("claude.verify_failed", exc=exc, note=note)[:300]}
        return 200, {"ok": True}

    async def settings_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the current settings projection; parse failures are reported in-band with 200."""
        return ok(await asyncio.to_thread(self.state))

    async def settings_save(self, body: dict[str, Any]) -> PanelReply:
        """Toggle one hook (`{base, hook: {id, on}}`) or edit allowlisted env (`{base, env: {set, unset}}`)."""
        if not self.declarations():
            return fail(503, "no_specs", MSG.message("claude.no_specs"))
        base = body.get("base")
        if not isinstance(base, str) or len(base) != 64:
            return bad_request(MSG.message("claude.missing_base"))
        ops = [k for k in ("hook", "env") if k in body]
        if len(ops) != 1:
            return bad_request(MSG.message("claude.one_op"))
        op: dict[str, Any] = {}
        if "hook" in body:
            hook = body["hook"]
            if not isinstance(hook, dict) or not isinstance(hook.get("id"), str) or not isinstance(hook.get("on"), bool):
                return bad_request(MSG.message("claude.hook_shape"))
            op["hook"] = {"id": hook["id"], "on": hook["on"]}
        else:
            env = body["env"]
            if not isinstance(env, dict):
                return bad_request(MSG.message("claude.env_shape"))
            sets, unsets = env.get("set") or {}, env.get("unset") or []
            if not isinstance(sets, dict) or not isinstance(unsets, list):
                return bad_request(MSG.message("claude.env_set_unset"))
            for key, value in list(sets.items()) + [(u, "") for u in unsets]:
                if not isinstance(key, str) or not ENV_KEY_ALLOW.match(key):
                    return bad_request(MSG.message("claude.env_key_not_allowed", name=key))
                if not isinstance(value, str):
                    return bad_request(MSG.message("claude.env_value_not_string", name=key))
                if len(value) > _ENV_VAL_MAX:
                    return bad_request(MSG.message("claude.env_value_too_long", name=key, limit=_ENV_VAL_MAX))
                if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
                    return bad_request(MSG.message("claude.env_value_control", name=key))
            op["env"] = {"set": sets, "unset": [u for u in unsets if isinstance(u, str)]}
        async with self._lock:
            try:
                status, payload = await asyncio.to_thread(self.write, base, op)
            except (OSError, ImportError) as exc:
                return fail(500, "write_failed", str(exc)[:200])
            payload["state"] = await asyncio.to_thread(self.state)
        return PanelReply(status, payload)

    # ── MCP ───────────────────────────────────────────────────────────────

    def mcp_list(self) -> tuple[list[dict[str, Any]], str | None]:
        """List user and project MCP servers from `.claude.json`; env/header values are never read out."""
        wants = self.mcp_wants()
        try:
            doc = json.loads((self.claude_json_dir() / ".claude.json").read_bytes())
            if not isinstance(doc, dict):
                raise ValueError(MSG.message("claude.top_level_not_object"))
        except FileNotFoundError:
            return [], None
        except (OSError, ValueError) as exc:
            return [], MSG.message("mcp.claude_json_unreadable", exc=str(exc)[:120])
        out: list[dict[str, Any]] = []

        def push(name: str, cfg: Any, scope: str, project: str | None = None) -> None:
            if not isinstance(cfg, dict):
                return
            managed = scope == "user" and name in wants
            out.append({"name": name, "type": cfg.get("type") or ("stdio" if cfg.get("command") else "?"),
                        "scope": scope, "project": project, "where": cfg.get("url") or cfg.get("command") or "",
                        "owner": "repo" if managed else "manual", "why": wants.get(name, "") if managed else "",
                        "has_secrets": bool(cfg.get("headers")) or bool(cfg.get("env"))})

        for name, cfg in (doc.get("mcpServers") or {}).items():
            push(name, cfg, "user")
        for project, entry in (doc.get("projects") or {}).items():
            for name, cfg in ((entry or {}).get("mcpServers") or {}).items():
                push(name, cfg, "local", project)
        out.sort(key=lambda item: (item["scope"] != "user", item["name"]))
        return out, None

    async def mcp_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the MCP server list with the repository-managed names."""
        items, err = await asyncio.to_thread(self.mcp_list)
        return ok({"servers": items, "error": err, "repo_managed": sorted(self.mcp_wants())})

    def _trusted_cwd(self) -> Path | None:
        """Pick an existing trusted directory from `.claude.json` so `claude mcp list` actually probes servers.

        Under launchd the workspace inherits `cwd=/`, which Claude Code treats as untrusted and skips
        every connectivity check (`Not checked (folder not trusted; run 'claude' here)`).
        """
        home_raw = self._env.get("HOME")
        home = Path(home_raw).expanduser() if home_raw else Path.home()
        try:
            doc = json.loads((self.claude_json_dir() / ".claude.json").read_bytes())
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, dict) and isinstance(doc.get("projects"), dict):
            candidates: list[tuple[bool, bool, bool, int, str, Path]] = []
            for raw_path, entry in doc["projects"].items():
                if not isinstance(raw_path, str) or not isinstance(entry, dict):
                    continue
                if not entry.get("hasTrustDialogAccepted"):
                    continue
                path = Path(raw_path)
                try:
                    if not path.is_dir():
                        continue
                    has_dot_mcp = (path / ".mcp.json").exists()
                except OSError:
                    continue
                has_proj_mcp = bool(entry.get("mcpServers"))
                not_under_home = path != home and home not in path.parents
                candidates.append((has_proj_mcp, has_dot_mcp, not_under_home, len(path.parts), str(path), path))
            if candidates:
                candidates.sort()
                return candidates[0][5]
        try:
            if home.is_dir():
                return home
        except OSError:
            pass
        return None

    def _cli(self, argv: Sequence[str], timeout: float, *, cwd: Path | None = None) -> ProcessResult:
        if self._runner is _default_cli_runner:
            return _default_cli_runner(list(argv), self.cli_env(), timeout, cwd=cwd)
        return self._runner(list(argv), self.cli_env(), timeout)

    def _registry_op(self, name: str, spec: dict[str, Any], *, remove: bool) -> tuple[int | None, str]:
        """Add (`apply`) or remove (`remove`, with `name` declared owned) through `McpRegistryReconciler`.

        Returns `(returncode, detail)`: None for a missing CLI or a timeout (legacy wording), otherwise
        the last CLI exit status with its output, or the reconciler's errors when no CLI call failed.
        """
        try:
            mcp = importlib.import_module("mpclaude.mcp")
        except ImportError:
            return None, "mpclaude integration is not installed"
        seen: dict[str, Any] = {"missing": False, "result": None}

        def runner(argv: Sequence[str]) -> ProcessResult:
            try:
                result = self._cli(argv, 90.0)
            except FileNotFoundError:
                seen["missing"] = True
                raise
            seen["result"] = result
            return result

        reconciler = mcp.McpRegistryReconciler(
            self._explicit_config_dir(), {name: spec}, managed_names=(name,) if remove else (),
            runner=runner, claude_bin=self._cfg.claude_bin, home=self._env.get("HOME") or None,
        )
        try:
            report = reconciler.remove() if remove else reconciler.apply()
        except FileNotFoundError:
            seen["missing"] = True
            report = None
        if seen["missing"]:
            return None, MSG.message("mcp.cli_missing")
        last: ProcessResult | None = seen["result"]
        if last is not None and last.timed_out:
            return None, MSG.message("mcp.cli_timeout", verb="remove" if remove else "add-json")
        output = (last.stdout + last.stderr).decode("utf-8", "replace") if last is not None else ""
        if report is not None and report.verified:
            return 0, output
        if last is not None and last.returncode != 0:
            return last.returncode, output
        return 1, "; ".join(report.errors) if report is not None else output

    async def mcp_post(self, body: dict[str, Any]) -> PanelReply:
        """Add a remote (http/sse) server, or remove a manual user-scope server the declaration does not own.

        Removal is refused while the platform MCP declaration cannot be read, because a managed
        server could not be told apart from a manual one.
        """
        ops = [k for k in ("add", "remove") if k in body]
        if len(ops) != 1:
            return bad_request(MSG.message("mcp.one_op"))
        op = body[ops[0]]
        if not isinstance(op, dict) or not isinstance(op.get("name"), str) or not _MCP_NAME_OK.match(op["name"]):
            return bad_request(MSG.message("mcp.bad_name"))
        name = op["name"]
        if ops[0] == "remove":
            current, _ = await asyncio.to_thread(self.mcp_list)
            if name not in {i["name"] for i in current if i["scope"] == "user"}:
                return fail(400, "not_found", MSG.message("mcp.not_found", name=name), servers=current)
            declared = self.mcp_declared()
            if declared is None:
                return fail(400, "declarations_unavailable",
                            "the platform MCP declaration is unavailable, so managed servers cannot be told apart "
                            "from manual ones; nothing was removed")
            if name in declared:
                return fail(400, "repo_managed", MSG.message("mcp.repo_managed", name=name))
            action: Callable[[], tuple[int | None, str]] = partial(self._registry_op, name, {}, remove=True)
        else:
            transport, url = op.get("transport"), op.get("url")
            if transport not in _MCP_TRANSPORTS:
                return bad_request(MSG.message("mcp.bad_transport", transports="/".join(_MCP_TRANSPORTS)))
            if not isinstance(url, str) or not _MCP_URL_OK.match(url):
                return bad_request(MSG.message("mcp.bad_url"))
            action = partial(self._registry_op, name, {"type": transport, "url": url}, remove=False)
        async with self._lock:
            try:
                rc, output = await asyncio.to_thread(action)
            except (OSError, ImportError, ValueError, RuntimeError) as exc:
                rc, output = None, str(exc)
            items, err = await asyncio.to_thread(self.mcp_list)
        names = {i["name"] for i in items if i["scope"] == "user"}
        landed = (name not in names) if ops[0] == "remove" else (name in names)
        if not landed:
            return fail(502 if rc is None else 400, "cli_failed", (output or "").strip()[-300:] or f"rc={rc}",
                        servers=items)
        self._health.invalidate()
        return ok({"ok": True, "servers": items, "error": err, "repo_managed": sorted(self.mcp_wants())})

    async def _probe_health(self, _key: str) -> dict[str, Any]:
        try:
            result = await asyncio.to_thread(self._cli, self._cfg.health_argv, 60.0, cwd=self._trusted_cwd())
        except FileNotFoundError:
            raise _HealthProbeFailed({"health": {}, "error": MSG.message("mcp.cli_missing")}) from None
        if result.timed_out:
            raise _HealthProbeFailed({"health": {}, "error": MSG.message("mcp.cli_timeout", verb="list")})
        text = (result.stdout + result.stderr).decode("utf-8", "replace")
        health: dict[str, Any] = {}
        for line in text.splitlines():
            match = _HEALTH_LINE.match(line.strip())
            if not match:
                continue
            status = match.group("st").strip()
            health[match.group("name")] = {"text": status, "ok": status.startswith("\u2714") or "Connected" in status}
        if result.returncode != 0:
            raise _HealthProbeFailed({"health": health, "error": text.strip()[-200:]})
        return {"health": health, "error": None}

    async def mcp_health(self, query: Mapping[str, Sequence[str]]) -> PanelReply:
        """Return per-server connection health from `claude mcp list` (successes cached 20 s unless `force=1`)."""
        force = (query.get("force") or [""])[0] == "1"
        try:
            return ok((await self._health.get(force=force)).value)
        except _HealthProbeFailed as failed:
            return ok(failed.payload)


def _explicit_value_message(data: Mapping[str, Any], rule: Any, exc: Exception) -> str:
    """Legacy wording when a declared env value collides with an explicit one; other keys keep the cause."""
    path = tuple(getattr(rule, "path", ()))
    env = data.get("env")
    if len(path) == 2 and path[0] == "env" and isinstance(env, dict):
        return MSG.message("claude.env_key_explicit", name=path[1], value=env.get(path[1]))
    return str(exc)[:200]


def _env_shape_message(data: Mapping[str, Any], exc: Exception) -> str:
    """Legacy wording when `env` is not an object; other shape errors keep their cause."""
    if "env" in data and not isinstance(data.get("env"), dict):
        return MSG.message("claude.env_not_object_unchanged")
    return str(exc)[:200]


class _HealthProbeFailed(Exception):
    """A failed `claude mcp list` run; its payload is returned but never cached."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__("claude mcp list failed")
        self.payload = payload
