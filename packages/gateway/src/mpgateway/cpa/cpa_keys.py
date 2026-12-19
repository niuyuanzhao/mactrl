"""`mpclaude-cpa-keys`: manage CPA v8 API-key groups and Vertex route insertion without printing secrets.

One engine manages the groups through their provider, key pattern and rendered fields:

* ``openai``    (`api-keys.codex`, prefix ``openai-api``, ``disable-codex-cloaking: true`` on keys)
* ``claude``    (`api-keys.claude`, prefix ``claude-api``, drops empty ``claude-1`` placeholder)
* ``aistudio`` and ``gemini-web`` (``api-keys.claude``, prefix matches group name,
  key from a 0600 ``.env`` file, models from spec)
* ``vertex``    (`api-keys.claude`, prefix ``vertex-api``, offline, key from stdin, models from spec)

Plus ``wire-vertex-routes``, which prepends each declared ``vertex-api/<alias>`` candidate before
the matching same-model candidate in a gateway ``routes.yaml`` without moving other lines (and
in-place write for bind mounts when ``--write`` is given).

Secrets are never echoed, logged, put in argv or backed up to disk; only 8-hex SHA-256
fingerprints are printed. Config writes go through :func:`mpgateway.cpa.cpa_config.write_config`.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.fs import sha256_hex, write_file_locked

from . import CpaSettings, resolve_cpa_settings
from .cpa_config import CpaConfigError, is_v8, read_provider_groups, splice_provider_groups, write_config
from .cpa_sync import DEFAULT_CONF, DEFAULT_CPA_BASE, cpa_models

OPENAI_KEY_RE = re.compile(r"\Ask-(?!ant-)[A-Za-z0-9_-]{20,512}\Z")
CLAUDE_KEY_RE = re.compile(r"\Ask-ant-[A-Za-z0-9_-]{16,512}\Z")
GENERIC_KEY_RE = re.compile(r"\A[A-Za-z0-9._-]{16,256}\Z")
_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,127}\Z")
_UPSTREAM_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._-]{0,127}\Z")
THINKING_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})
VERTEX_ROUTES = frozenset({"high-reasoning", "reasoning", "general-strong", "general-fast"})


@dataclass(frozen=True)
class _WebBridge:
    spec_filename: str
    env_subdir: str
    env_override: str


_WEB_BRIDGES = {
    "aistudio": _WebBridge("aistudio-group.json", "aistudio2api", "AISTUDIO_ENVFILE"),
    "gemini-web": _WebBridge("gemini-web-group.json", "gemini-web2api", "GEMINI_WEB_ENVFILE"),
}
SPEC_FILENAMES = {**{name: bridge.spec_filename for name, bridge in _WEB_BRIDGES.items()},
                  "vertex": "vertex-api.json", "wire-vertex-routes": "vertex-api.json"}


def key_fingerprint(key: str) -> str:
    """First 8 hex characters of SHA-256(key), safe to display."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


def check_key(key: str, pattern: re.Pattern[str], error_code: str) -> str:
    cleaned = (key or "").strip()
    if not cleaned:
        raise CpaConfigError("empty_api_key")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise CpaConfigError("api_key_contains_whitespace_or_control_chars")
    if not pattern.match(cleaned):
        raise CpaConfigError(error_code)
    return cleaned


def _validate_base_url(value: Any, error_code: str) -> str:
    if not isinstance(value, str):
        raise CpaConfigError(error_code)
    try:
        url = urlsplit(value)
        _ = url.port
    except ValueError:
        raise CpaConfigError(error_code) from None
    if (url.scheme not in ("http", "https") or not url.hostname or url.username or url.password
            or url.query or url.fragment or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in value)):
        raise CpaConfigError(error_code)
    return value.rstrip("/")


def validate_web_bridge_spec(doc: Any, *, group: str) -> dict[str, Any]:
    """Validate a web-bridge group declaration: ``{base_url, levels, models}``."""
    error_prefix = "invalid_" + group.replace("-", "_")
    if not isinstance(doc, dict) or set(doc) != {"base_url", "levels", "models"}:
        raise CpaConfigError(f"{error_prefix}_spec_fields")
    _validate_base_url(doc["base_url"], f"{error_prefix}_base_url")
    levels = doc["levels"]
    if not isinstance(levels, list) or not levels or not all(isinstance(x, str) and x in THINKING_LEVELS for x in levels):
        raise CpaConfigError(f"{error_prefix}_levels")
    models = doc["models"]
    if not isinstance(models, list) or not models or not all(isinstance(m, str) and _ID_RE.fullmatch(m) for m in models):
        raise CpaConfigError(f"{error_prefix}_models")
    return doc


def validate_aistudio_spec(doc: Any) -> dict[str, Any]:
    return validate_web_bridge_spec(doc, group="aistudio")


def validate_vertex_spec(doc: Any) -> dict[str, Any]:
    """Validate a Vertex group and route declaration: ``{base_url, levels, models, routes}``."""
    if not isinstance(doc, dict) or set(doc) != {"base_url", "levels", "models", "routes"}:
        raise CpaConfigError("invalid_vertex_spec_fields")
    _validate_base_url(doc["base_url"], "invalid_vertex_base_url")
    levels = doc["levels"]
    if (not isinstance(levels, list) or len(levels) != 5 or not all(isinstance(x, str) for x in levels)
            or set(levels) != THINKING_LEVELS):
        raise CpaConfigError("vertex_requires_five_thinking_levels")
    models = doc["models"]
    if not isinstance(models, list) or not models:
        raise CpaConfigError("vertex_models_required")
    aliases, names = set(), set()
    for model in models:
        if not isinstance(model, dict) or set(model) != {"name", "alias", "sources"}:
            raise CpaConfigError("invalid_vertex_model_fields")
        name, alias, sources = model["name"], model["alias"], model["sources"]
        if (not isinstance(name, str) or not _UPSTREAM_RE.fullmatch(name)
                or not isinstance(alias, str) or not _ID_RE.fullmatch(alias)
                or name in names or alias in aliases):
            raise CpaConfigError("invalid_or_duplicate_vertex_model")
        if (not isinstance(sources, list) or not sources
                or not all(isinstance(s, str) and _UPSTREAM_RE.fullmatch(s)
                           and s.split("/", 1)[0] in ("aistudio", "antigravity") for s in sources)
                or len(set(sources)) != len(sources)):
            raise CpaConfigError("invalid_vertex_source_candidates")
        names.add(name)
        aliases.add(alias)
    routes = doc["routes"]
    if (not isinstance(routes, dict) or set(routes) != VERTEX_ROUTES
            or not all(isinstance(a, str) and a in aliases for a in routes.values())):
        raise CpaConfigError("vertex_requires_four_routes_with_registered_models")
    return doc


@dataclass(frozen=True)
class GroupProfile:
    provider: str
    group_name: str
    prefix: str
    key_pattern: re.Pattern[str]
    key_error: str
    build_group: Callable[[str], dict[str, Any]]
    drop_placeholder: Callable[[Mapping[str, Any]], bool] = lambda desc: False
    rewrite_flow: bool = False
    prompt: str = "Enter API key (no echo): "
    default_settle_s: float = 12.0


def _is_claude_placeholder(desc: Mapping[str, Any]) -> bool:
    return (desc.get("name") == "claude-1" and not desc.get("prefix") and not desc.get("base-url")
            and not (desc.get("keys") or []))


def openai_profile() -> GroupProfile:
    return GroupProfile(
        provider="codex", group_name="openai-api", prefix="openai-api",
        key_pattern=OPENAI_KEY_RE, key_error="api_key_must_match_openai_sk_format",
        build_group=lambda key: {"name": "openai-api", "prefix": "openai-api",
                                 "base-url": "https://api.openai.com/v1", "disable-cooling": True,
                                 "keys": [{"api-key": key, "disable-codex-cloaking": True}]},
        prompt="Enter OpenAI API key (sk-..., no echo): ",
    )


def claude_profile() -> GroupProfile:
    return GroupProfile(
        provider="claude", group_name="claude-api", prefix="claude-api",
        key_pattern=CLAUDE_KEY_RE, key_error="api_key_must_match_sk_ant_format",
        build_group=lambda key: {"name": "claude-api", "prefix": "claude-api", "disable-cooling": True,
                                 "keys": [{"api-key": key}]},
        drop_placeholder=_is_claude_placeholder, rewrite_flow=True,
        prompt="Enter your Anthropic Console API key (no echo): ",
    )


def _proxy_profile(
    spec: Mapping[str, Any], *, name: str, key_error: str, model_fields: Callable[[Any], dict[str, str]],
    key_header: str | None = None, default_settle_s: float = GroupProfile.default_settle_s,
) -> GroupProfile:
    """Build a Claude-provider proxy profile from a validated spec and its policy."""
    base = spec["base_url"].rstrip("/")
    levels = list(spec["levels"])
    models = [{**model_fields(model), "thinking_levels": levels} for model in spec["models"]]
    return GroupProfile(
        provider="claude", group_name=name, prefix=name, key_pattern=GENERIC_KEY_RE, key_error=key_error,
        build_group=lambda key: {"name": name, "prefix": name, "base-url": base, "disable-cooling": True,
                                 "request-retry": 0, **({"headers": {key_header: key}} if key_header else {}),
                                 "models": models, "keys": [{"api-key": key}]},
        default_settle_s=default_settle_s,
    )


def _web_bridge_profile(spec: Mapping[str, Any], *, group: str) -> GroupProfile:
    return _proxy_profile(validate_web_bridge_spec(spec, group=group), name=group,
                          key_error="proxy_api_key_unexpected_format", model_fields=lambda name: {"name": name})


def aistudio_profile(spec: Mapping[str, Any]) -> GroupProfile:
    return _web_bridge_profile(spec, group="aistudio")


def vertex_profile(spec: Mapping[str, Any]) -> GroupProfile:
    return _proxy_profile(validate_vertex_spec(spec), name="vertex-api", key_error="invalid_virtual_key_format",
                          model_fields=lambda model: {"name": model["name"], "alias": model["alias"]},
                          key_header="x-bf-vk", default_settle_s=0.0)


def _is_ours(profile: GroupProfile, desc: Mapping[str, Any]) -> bool:
    return desc.get("name") == profile.group_name or desc.get("prefix") == profile.prefix


def inspect_group(text: str, profile: GroupProfile) -> dict[str, Any]:
    """Read-only group summary: presence, key count and 8-hex key fingerprints."""
    if not is_v8(text):
        raise CpaConfigError("cpa_config_not_v8")
    ours = [group for group in read_provider_groups(text, profile.provider) if _is_ours(profile, group)]
    if not ours:
        return {"present": False, "key_count": 0, "fingerprints": []}
    fps = [key_fingerprint(key) for group in ours for key in group.get("keys") or [] if isinstance(key, str) and key]
    return {"present": True, "key_count": len(fps), "fingerprints": fps}


def apply_group(text: str, profile: GroupProfile, api_key: str | None) -> str:
    """Insert or update ``profile``'s group for ``api_key``, or remove it when ``api_key`` is None."""
    if not is_v8(text):
        raise CpaConfigError("cpa_config_not_v8")
    groups = [profile.build_group(check_key(api_key, profile.key_pattern, profile.key_error))] \
        if api_key is not None else []
    return splice_provider_groups(
        text, profile.provider,
        lambda desc: _is_ours(profile, desc) or profile.drop_placeholder(desc),
        groups, rewrite_flow=profile.rewrite_flow,
    )


def prefixed_models(text: str, base: str, prefix: str, *,
                    transport: httpx.BaseTransport | None = None) -> list[str] | None:
    ids = cpa_models(text, base, transport=transport)
    return None if ids is None else sorted(name for name in ids if isinstance(name, str) and name.startswith(prefix + "/"))


# ── Vertex route wiring (routes.yaml line edit) ─────────────────────────

_ROUTE_KEY_RE = re.compile(r"^(\s*)([A-Za-z_][\w.-]*):\s*$")
_CAND_ITEM_RE = re.compile(r"^(\s*)-\s+upstream:\s*(.+?)\s*$")
_CAND_ATTR_RE = re.compile(r"^(\s*)(provider|image|efforts):\s*(.+?)\s*$")


def _route_candidates(lines: Sequence[str], route_name: str) -> list[dict[str, Any]]:
    start = next((i + 1 for i, line in enumerate(lines) if re.match(r"^routes:\s*$", line)), None)
    if start is None:
        raise CpaConfigError("missing_routes_block")
    end = next((i for i in range(start, len(lines)) if lines[i].strip() and not lines[i].lstrip().startswith("#")
                and not lines[i][:1].isspace()), len(lines))
    base = next((len(m.group(1)) for i in range(start, end) if (m := _ROUTE_KEY_RE.match(lines[i]))), 2)
    r_start = next((i + 1 for i in range(start, end)
                    if (m := _ROUTE_KEY_RE.match(lines[i])) and len(m.group(1)) == base and m.group(2) == route_name),
                   None)
    if r_start is None:
        raise CpaConfigError("missing_route:" + route_name)
    r_end = next((i for i in range(r_start, end)
                  if (m := _ROUTE_KEY_RE.match(lines[i])) and len(m.group(1)) == base), end)
    out: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for i in range(r_start, r_end):
        line = lines[i]
        match = _CAND_ITEM_RE.match(line)
        if match:
            if current is not None:
                out.append(current)
            current = {"upstream": match.group(2), "provider": None, "image": None, "efforts": None,
                       "lo": i, "indent": len(match.group(1))}
            continue
        if current is None:
            continue
        attr = _CAND_ATTR_RE.match(line)
        if attr and len(attr.group(1)) > current["indent"]:
            current[attr.group(2)] = (attr.group(3).strip().lower() in ("true", "yes", "on", "1")
                                      if attr.group(2) == "image" else attr.group(3))
        elif line.strip() and not line.lstrip().startswith("#"):
            out.append(current)
            current = None
    if current is not None:
        out.append(current)
    return out


def render_vertex_routes(text: str, spec: Mapping[str, Any]) -> str:
    """Prepend ``vertex-api/<alias>`` ahead of each route's same-model source candidate; idempotent."""
    validated = validate_vertex_spec(spec)
    models = {m["alias"]: m for m in validated["models"]}
    lines = text.split("\n")
    inserts: list[tuple[int, list[str]]] = []
    for route, alias in validated["routes"].items():
        model = models[alias]
        members = _route_candidates(lines, route)
        source = next((m for m in members if m["upstream"] in model["sources"]), None)
        if source is None:
            raise CpaConfigError("missing_same_model_source:" + route)
        if source["image"] is None or source["efforts"] is None:
            raise CpaConfigError("source_missing_image_or_efforts:" + route)
        added = {"upstream": "vertex-api/" + alias, "provider": "anthropic",
                 "image": source["image"], "efforts": source["efforts"]}
        existing = [m for m in members if m["upstream"].startswith("vertex-api/")]
        if existing:
            if (len(existing) != 1 or any(existing[0][k] != v for k, v in added.items())
                    or members.index(existing[0]) != members.index(source) - 1):
                raise CpaConfigError("conflicting_vertex_candidate:" + route)
            continue
        pad = " " * source["indent"]
        sub = " " * (source["indent"] + 2)
        block = [f"{pad}- upstream: {added['upstream']}", f"{sub}provider: {added['provider']}",
                 f"{sub}image: {'true' if added['image'] else 'false'}", f"{sub}efforts: {added['efforts']}"]
        inserts.append((source["lo"], block))
    for at, block in sorted(inserts, reverse=True):
        lines[at:at] = block
    return "\n".join(lines)


def write_vertex_routes(path: Path, spec: Mapping[str, Any]) -> bool:
    """In-place update of a bind-mounted ``routes.yaml``; return whether it changed."""
    before = path.read_bytes()
    after = render_vertex_routes(before.decode("utf-8"), spec).encode("utf-8")
    if after == before:
        return False
    write_file_locked(path, after, mode="bind_mount_inplace", expected_digest=sha256_hex(before))
    return True


# ── CLI ─────────────────────────────────────────────────────────────────

def _load_json_spec(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CpaConfigError("invalid_spec_file") from None


def _run_group(
    args: argparse.Namespace, profile: GroupProfile, *, api_key: str | None,
    transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep,
) -> int:
    conf = Path(args.conf)
    if not conf.is_file():
        print(f"CPA config not found: {conf}", file=sys.stderr)
        return 2
    before = conf.read_text(encoding="utf-8")
    if args.status:
        state = inspect_group(before, profile)
        if args.json:
            print(json.dumps(state, ensure_ascii=False))
            return 0
        label = "configured" if state["present"] and state["key_count"] else "unconfigured"
        print(f"{profile.group_name}: {label} (keys={state['key_count']}, sha256_8={state['fingerprints']})")
        if not args.offline:
            models = prefixed_models(before, args.cpa_base, profile.prefix, transport=transport)
            if models is not None:
                eg = f" (e.g. {', '.join(models[:4])})" if models else ""
                print(f"CPA /v1/models lists {len(models)} {profile.prefix}/* models{eg}")
        return 0
    try:
        after = apply_group(before, profile, api_key)
    except CpaConfigError as exc:
        print(f"Validation failed: {exc}", file=sys.stderr)
        return 2
    if not is_v8(after):
        print("Refusing to write: config-version 8 was lost.", file=sys.stderr)
        return 1
    if after == before:
        state = inspect_group(after, profile)
        print(f"Unchanged (keys={state['key_count']}, sha256_8={state['fingerprints']})")
        return 0
    write_config(conf, before, after)
    state = inspect_group(after, profile)
    if api_key is None:
        print(f"Removed {profile.group_name} from CPA (inode preserved).")
    else:
        print(f"Wrote {profile.group_name} (keys={state['key_count']}, sha256_8={state['fingerprints']}, mode=0600).")
    settle = 0.0 if args.offline else args.settle
    if settle > 0:
        deadline = time.monotonic() + settle
        want_nonempty = api_key is not None
        models = None
        while time.monotonic() < deadline:
            models = prefixed_models(after, args.cpa_base, profile.prefix, transport=transport)
            if models is not None and (bool(models) == want_nonempty):
                print(f"CPA hot reload ready: {len(models)} {profile.prefix}/* models.")
                return 0
            sleep(0.5)
        detail = "unreachable" if models is None else f"{len(models)} {profile.prefix}/* models"
        print(f"CPA hot reload not confirmed within {settle:g}s (last: {detail}).", file=sys.stderr)
        return 3
    return 0


def default_spec_path(
    command: str,
    env: Mapping[str, str] | None = None,
    *,
    settings: CpaSettings | None = None,
) -> Path | None:
    """Default spec JSON path from CPA settings (sibling ``cpa/`` dir), or None."""
    filename = SPEC_FILENAMES.get(command)
    if filename is None:
        return None
    resolved = settings if settings is not None else resolve_cpa_settings(env=env)
    if resolved.cpa_specs_dir is None:
        return None
    return resolved.cpa_specs_dir / filename


def default_web_bridge_env_file(
    group: str,
    env: Mapping[str, str] | None = None,
    *,
    settings: CpaSettings | None = None,
) -> Path | None:
    """Resolve the registered bridge's dotenv path without opening the credentials file."""
    bridge = _WEB_BRIDGES[group]
    source = os.environ if env is None else env
    explicit = (source.get(bridge.env_override) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    resolved = settings if settings is not None else resolve_cpa_settings(env=source)
    root = resolved.docker_data_root
    if root is None:
        raw_root = (source.get("DOCKER_DATA_ROOT") or "").strip()
        root = Path(raw_root).expanduser() if raw_root else None
    return (root / bridge.env_subdir / ".env") if root is not None else None


def default_aistudio_env_file(
    env: Mapping[str, str] | None = None,
    *,
    settings: CpaSettings | None = None,
) -> Path | None:
    return default_web_bridge_env_file("aistudio", env, settings=settings)


def _resolve_spec(args: argparse.Namespace, *, settings: CpaSettings | None = None) -> Path:
    spec = args.spec if args.spec is not None else default_spec_path(args.command, settings=settings)
    if spec is None:
        raise CpaConfigError("missing_spec_path")
    return Path(spec)


def _read_key_for(
    args: argparse.Namespace,
    profile: GroupProfile,
    *,
    settings: CpaSettings | None = None,
) -> str | None:
    if args.status or args.clear:
        return None
    if args.command in _WEB_BRIDGES:
        env_file = args.env_file or default_web_bridge_env_file(args.command, settings=settings)
        if env_file is None:
            raise CpaConfigError(f"missing_{args.command.replace('-', '_')}_env_file")
        secret = CredentialBroker().resolve(SecretRef(
            name=f"{args.command}-proxy-key", source="dotenv_key", location=str(env_file),
            key="PROXY_API_KEY", require_mode_0600=not args.allow_relaxed_mode))
        if secret is None:
            raise CpaConfigError("proxy_api_key_missing_in_env")
        return secret.reveal()
    if args.stdin:
        return sys.stdin.readline().strip()
    return getpass.getpass(profile.prompt).strip()


def _build_parser(*, default_conf: str | None = None) -> argparse.ArgumentParser:
    conf_default = default_conf or DEFAULT_CONF
    parser = argparse.ArgumentParser(prog="mpclaude-cpa-keys", description="Manage CPA API-key groups and Vertex routes.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("openai", "claude", *_WEB_BRIDGES, "vertex"):
        bridge = _WEB_BRIDGES.get(name)
        cmd = sub.add_parser(name)
        mode = cmd.add_mutually_exclusive_group(required=(name == "vertex"))
        mode.add_argument("--status", action="store_true")
        mode.add_argument("--clear", action="store_true")
        if bridge is None:
            mode.add_argument("--stdin", action="store_true")
        cmd.add_argument("--conf", default=conf_default if name != "vertex" else default_conf,
                         required=(name == "vertex" and default_conf is None))
        cmd.add_argument("--cpa-base", default=DEFAULT_CPA_BASE)
        cmd.add_argument("--settle", type=float, default=0.0 if name == "vertex" else 12.0)
        cmd.add_argument("--offline", action="store_true", default=(name == "vertex"))
        cmd.add_argument("--json", action="store_true", default=(name == "vertex"))
        if name in SPEC_FILENAMES:
            cmd.add_argument("--spec", type=Path, default=None,
                             help=f"group spec JSON (defaults to cpa/{SPEC_FILENAMES[name]})")
        if bridge is not None:
            cmd.add_argument("--env-file", type=Path, default=None,
                             help=f"0600 dotenv file holding PROXY_API_KEY (defaults to {bridge.env_override} "
                                  f"or <docker_data_root>/{bridge.env_subdir}/.env)")
            cmd.add_argument("--allow-relaxed-mode", action="store_true", help="tests only")
    wire = sub.add_parser("wire-vertex-routes")
    wire.add_argument("--spec", type=Path, default=None,
                      help="vertex spec JSON (defaults to cpa/vertex-api.json next to integration.yaml)")
    wire.add_argument("--routes", type=Path, required=True)
    wire.add_argument("--write", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None, *, settings: CpaSettings | None = None) -> int:
    default_conf = str(settings.cpa_conf) if settings is not None and settings.cpa_conf is not None else None
    args = _build_parser(default_conf=default_conf).parse_args(argv)
    try:
        if args.command == "wire-vertex-routes":
            spec = _load_json_spec(_resolve_spec(args, settings=settings))
            if args.write:
                changed = write_vertex_routes(args.routes, spec)
                print("vertex-api routes: " + ("written in place" if changed else "unchanged"))
            else:
                sys.stdout.write(render_vertex_routes(args.routes.read_text(encoding="utf-8"), spec))
            return 0
        profiles = {
            "openai": openai_profile,
            "claude": claude_profile,
            "vertex": lambda: vertex_profile(_load_json_spec(_resolve_spec(args, settings=settings))),
        }
        if args.command in _WEB_BRIDGES:
            spec = _load_json_spec(_resolve_spec(args, settings=settings))
            profile = _web_bridge_profile(spec, group=args.command)
        else:
            profile = profiles[args.command]()
        return _run_group(args, profile, api_key=_read_key_for(args, profile, settings=settings))
    except (OSError, ValueError, CpaConfigError) as exc:
        code = str(exc) if isinstance(exc, CpaConfigError) else type(exc).__name__
        print(f"mpclaude-cpa-keys: {code}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
