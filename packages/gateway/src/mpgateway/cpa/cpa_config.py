"""Structural edits of the CLIProxyAPI (CPA) configuration file.

The CPA config is co-written by CPA itself (management API saves) and holds upstream tokens. Edits
here go through ``mpcore.resource.owned_yaml_edit`` so only the owned YAML spans are spliced while
every line outside those spans stays byte-identical (which whole-document YAML reserialization
cannot guarantee). Duplicate keys, merge keys, aliases, and unowned semantic drift are refused
before any write, and writes go through the shared locked in-place writer (0600, inode preserved
for watchers, validated and read back, no plaintext backup because the file contains tokens).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from mpcore.fs import sha256_hex, write_file_locked
from mpcore.resource import ManifestError, owned_yaml_edit

_V8 = re.compile(r"(?m)^config-version:[ \t]*[\"']?(\d+)")


class CpaConfigError(ValueError):
    """The CPA config has a shape these editors refuse to change; the message is a fixed code."""


def is_v8(text: str) -> bool:
    """Whether the config declares ``config-version`` 8 or later."""
    match = _V8.search(text)
    return bool(match) and int(match.group(1)) >= 8


def _quote(value: Any) -> str:
    """YAML double-quoted scalar (JSON string escapes are a subset of YAML's)."""
    return json.dumps(str(value), ensure_ascii=True)


def _node_data(node: yaml.Node) -> Any:
    """Construct a plain Python value from a composed PyYAML node without re-parsing."""
    loader = yaml.SafeLoader("")
    try:
        return loader.construct_object(node, deep=True)
    finally:
        loader.dispose()


def _parse_yaml_doc(text: str) -> dict[Any, Any]:
    """Parse ``text`` as a YAML mapping without echoing secret-bearing parser messages."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        raise CpaConfigError("config_not_yaml") from None
    if not isinstance(doc, dict):
        raise CpaConfigError("config_not_a_mapping")
    return doc


def _edit_or_raise(
    text: str,
    key_path: Sequence[str],
    patch_fn: Callable[[Any, int, int], str],
    error_code: str,
    *,
    allow_missing: bool = False,
) -> str:
    try:
        return owned_yaml_edit(text, key_path=key_path, patch_fn=patch_fn, allow_missing=allow_missing).text
    except ManifestError:
        raise CpaConfigError(error_code) from None


def _group_description(group: Any) -> dict[str, Any]:
    """Summarize one parsed provider group into its scalar identity, model names, and api-keys."""
    if not isinstance(group, Mapping):
        return {"models": [], "keys": []}
    out: dict[str, Any] = {
        "models": [m.get("name") for m in group.get("models") or [] if isinstance(m, Mapping) and m.get("name")],
        "keys": [k.get("api-key") for k in group.get("keys") or [] if isinstance(k, Mapping) and k.get("api-key")],
    }
    for field in ("name", "base-url", "prefix"):
        if group.get(field) is not None:
            out[field] = group[field]
    return out


def render_group(group: Mapping[str, Any], dash: int) -> list[str]:
    """Render one owned group in block style with a fixed field order."""
    pad = " " * (dash + 2)
    out = [" " * dash + f"- name: {_quote(group['name'])}"]
    for field in ("prefix", "base-url"):
        if group.get(field):
            out.append(pad + f"{field}: {_quote(group[field])}")
    if isinstance(group.get("disable-cooling"), bool):
        out.append(pad + f"disable-cooling: {'true' if group['disable-cooling'] else 'false'}")
    if type(group.get("request-retry")) is int:
        out.append(pad + f"request-retry: {group['request-retry']}")
    if group.get("headers"):
        out.append(pad + "headers:")
        for name in sorted(group["headers"]):
            out.append(pad + f"  {_quote(name)}: {_quote(group['headers'][name])}")
    if group.get("models"):
        out.append(pad + "models:")
        for model in group["models"]:
            out.append(pad + f"  - name: {_quote(model['name'])}")
            if model.get("alias"):
                out.append(pad + f"    alias: {_quote(model['alias'])}")
            if model.get("thinking_levels"):
                out.append(pad + "    thinking:")
                out.append(pad + "      levels: [" + ", ".join(_quote(x) for x in model["thinking_levels"]) + "]")
    keys = group.get("keys") or []
    if not keys:
        out.append(pad + "keys: []")
    else:
        out.append(pad + "keys:")
        for key in keys:
            out.append(pad + f"  - api-key: {_quote(key['api-key'])}")
            for extra, value in key.items():
                if extra != "api-key" and isinstance(value, bool):
                    out.append(pad + f"    {extra}: {'true' if value else 'false'}")
    return out


def _group_as_json(group: Mapping[str, Any]) -> dict[str, Any]:
    """CPA's JSON form of a group rendered by :func:`render_group` (for flow-style lists)."""
    out: dict[str, Any] = {"name": group["name"]}
    for field in ("prefix", "base-url", "disable-cooling", "request-retry", "headers"):
        if group.get(field) not in (None, "", {}):
            out[field] = group[field]
    if group.get("models"):
        out["models"] = [
            {
                "name": m["name"],
                **({"alias": m["alias"]} if m.get("alias") else {}),
                **({"thinking": {"levels": list(m["thinking_levels"])}} if m.get("thinking_levels") else {}),
            }
            for m in group["models"]
        ]
    out["keys"] = [dict(key) for key in group.get("keys") or []]
    return out


def read_provider_groups(text: str, provider: str) -> list[dict[str, Any]]:
    """Descriptions of every group under ``api-keys.<provider>`` (block or flow style)."""
    api_keys = _parse_yaml_doc(text).get("api-keys")
    if not isinstance(api_keys, Mapping) or api_keys.get(provider) is None:
        return []
    raw = api_keys[provider]
    if not isinstance(raw, list) or not all(isinstance(item, Mapping) for item in raw):
        raise CpaConfigError(f"{provider}_flow_not_object_list")
    return [_group_description(group) for group in raw]


def splice_provider_groups(
    text: str, provider: str, ours: Callable[[Mapping[str, Any]], bool], groups: Sequence[Mapping[str, Any]],
    *, rewrite_flow: bool = False,
) -> str:
    """Replace our groups in ``api-keys.<provider>`` with ``groups``; foreign groups stay byte-identical.

    A flow-style list made only of our groups is converted to block style. With foreign groups it is
    refused, unless ``rewrite_flow`` keeps the flow line and rewrites only our objects in it.
    """
    doc = _parse_yaml_doc(text)
    if "api-keys" not in doc:
        if not groups:
            return text
        body = "\n".join(["api-keys:", f"    {provider}:"] + [ln for g in groups for ln in render_group(g, 8)]) + "\n"
        return _edit_or_raise(
            text, ("api-keys",),
            lambda _n, s, _e: ("\n" if s and text[s - 1] != "\n" else "") + body,
            "api_keys_edit_rejected", allow_missing=True,
        )
    api_keys = doc["api-keys"]
    if api_keys is None or (isinstance(api_keys, Mapping) and not api_keys):
        if not groups:
            return text
        rendered = "\n" + "\n".join([f"    {provider}:"] + [ln for g in groups for ln in render_group(g, 8)])
        return _edit_or_raise(text, ("api-keys",), lambda _n, _s, _e: rendered, "api_keys_edit_rejected")
    if not isinstance(api_keys, Mapping):
        raise CpaConfigError("api_keys_flow_style")

    def _patch_api_keys(node: Any, start: int, end: int) -> str:
        if not isinstance(node, yaml.MappingNode) or node.flow_style:
            raise CpaConfigError("api_keys_flow_style")
        child = node.value[0][0].start_mark.column if node.value else 4
        default_dash = child + max(2, child)
        pair = next(((k, v) for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == provider), None)
        if pair is None:
            return text[start:end]
        _, pnode = pair
        pstart, pend = pnode.start_mark.index, min(end, _value_end(pnode))
        replacement = _splice_provider_node(text, pnode, pstart, pend, provider, ours, groups, default_dash, rewrite_flow)
        if replacement == text[pstart:pend]:
            return text[start:end]
        return text[start:pstart] + replacement + text[pend:end]

    if provider not in api_keys:
        if not groups:
            return text
        child = 4

        def _check_parent(node: Any, start: int, end: int) -> str:
            nonlocal child
            if not isinstance(node, yaml.MappingNode) or node.flow_style:
                raise CpaConfigError("api_keys_flow_style")
            if node.value:
                child = node.value[0][0].start_mark.column
            return text[start:end]

        _edit_or_raise(text, ("api-keys",), _check_parent, "api_keys_edit_rejected")
        dash = child + max(2, child)
        block = "\n".join([" " * child + f"{provider}:"] + [ln for g in groups for ln in render_group(g, dash)]) + "\n"
        return _edit_or_raise(
            text, ("api-keys", provider),
            lambda _n, s, _e: ("\n" if s and text[s - 1] != "\n" else "") + block,
            f"{provider}_edit_rejected", allow_missing=True,
        )

    return _edit_or_raise(text, ("api-keys",), _patch_api_keys, f"{provider}_edit_rejected")


def _value_end(node: yaml.Node) -> int:
    if isinstance(node, yaml.MappingNode) and not node.flow_style and node.value:
        return _value_end(node.value[-1][1])
    if isinstance(node, yaml.SequenceNode) and not node.flow_style and node.value:
        return _value_end(node.value[-1])
    return node.end_mark.index


def _splice_provider_node(
    text: str, node: Any, start: int, end: int, provider: str,
    ours: Callable[[Mapping[str, Any]], bool], groups: Sequence[Mapping[str, Any]],
    default_dash: int, rewrite_flow: bool,
) -> str:
    if isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:null":
        if not groups:
            return text[start:end]
        return "\n" + "\n".join(ln for g in groups for ln in render_group(g, default_dash))
    if not isinstance(node, yaml.SequenceNode):
        raise CpaConfigError(f"{provider}_flow_not_object_list")
    items_data = _node_data(node)
    if not isinstance(items_data, list) or not all(isinstance(item, Mapping) for item in items_data):
        raise CpaConfigError(f"{provider}_flow_not_object_list")
    if node.flow_style:
        if not items_data:
            return text[start:end] if not groups else "\n" + "\n".join(ln for g in groups for ln in render_group(g, default_dash))
        foreign = [group for group in items_data if not ours(_group_description(group))]
        if foreign:
            if not rewrite_flow:
                raise CpaConfigError(f"{provider}_flow_list_has_foreign_groups")
            return json.dumps(foreign + [_group_as_json(group) for group in groups], ensure_ascii=False)
        return "[]" if not groups else "\n" + "\n".join(ln for g in groups for ln in render_group(g, default_dash))
    dash = node.start_mark.column
    starts = [text.rfind("\n", 0, item.start_mark.index) + 1 for item in node.value]
    kept: list[str] = []
    removed = False
    for idx, data in enumerate(items_data):
        s_line, e_line = starts[idx], starts[idx + 1] if idx + 1 < len(node.value) else end
        if ours(_group_description(data)):
            removed = True
        else:
            kept.append(text[s_line:e_line].rstrip("\n"))
    rendered = [ln for g in groups for ln in render_group(g, dash)]
    if not removed and not rendered:
        return text[start:end]
    return "[]" if not (kept or rendered) else "\n".join([*kept, *rendered])[dash:]


# ── Nested scalar block (e.g. upstream.claude.header-defaults) ──────────

def _scalar_value(node: yaml.Node, where: str) -> str:
    if not isinstance(node, yaml.ScalarNode) or node.tag == "tag:yaml.org,2002:null" or node.style in ("|", ">") or "\n" in node.value:
        raise CpaConfigError(f"{where} is not a single-line scalar")
    return str(node.value)


def locate_scalars(text: str, path: Sequence[str], keys: Sequence[str]
                   ) -> tuple[list[str], int, dict[str, str], dict[str, int], int]:
    """Find a nested block mapping and the current values of ``keys`` inside it.

    Returns (lines with endings, child indent, {key: value}, {key: line index}, last content line).
    Raises CpaConfigError when a path segment is missing, duplicated, or not a block mapping.
    """
    current: dict[str, str] = {}
    at: dict[str, int] = {}
    child_indent, last_line = 2, 0

    def _inspect(node: Any, start: int, end: int) -> str:
        nonlocal child_indent, last_line
        if not isinstance(node, yaml.MappingNode) or node.flow_style:
            raise CpaConfigError(f"{'.'.join(path)} is not a block mapping")
        child_indent = node.value[0][0].start_mark.column if node.value else node.start_mark.column + 2
        last_line = node.value[-1][1].end_mark.line if node.value else node.start_mark.line
        pairs = {k.value: (k, v) for k, v in node.value if isinstance(k, yaml.ScalarNode)}
        for key in keys:
            if key in pairs:
                key_node, val_node = pairs[key]
                current[key] = _scalar_value(val_node, ".".join((*path, key)))
                at[key] = key_node.start_mark.line
        return text[start:end]

    try:
        owned_yaml_edit(text, key_path=tuple(path), patch_fn=_inspect)
    except ManifestError as exc:
        msg = str(exc).lower()
        code = "duplicate key" if "duplicate" in msg else ("not found" if "missing" in msg else "is not a block mapping")
        raise CpaConfigError(f"{'.'.join(path)} {code}") from None
    return text.splitlines(keepends=True), child_indent, current, at, last_line


def _render_scalar(value: str | int | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _scalar_matches(node: yaml.Node, value: str | int | bool, where: str) -> bool:
    _scalar_value(node, where)
    if isinstance(value, bool):
        data = _node_data(node)
        return type(data) is bool and data is value
    if isinstance(value, int):
        data = _node_data(node)
        return type(data) is int and data == value
    return _scalar_value(node, where) == value


def _render_nested_scalars(
    keys: Sequence[str],
    want: Sequence[tuple[str, str | int | bool]],
    *,
    base_indent: int,
    step: int = 2,
) -> str:
    lines: list[str] = []
    indent = base_indent
    for key in keys:
        lines.append(f"{' ' * indent}{key}:")
        indent += step
    for key, value in want:
        lines.append(f"{' ' * indent}{key}: {_render_scalar(value)}")
    return "\n".join(lines) + "\n"


def _ensure_parent_and_set(
    text: str,
    path: Sequence[str],
    want: Sequence[tuple[str, str | int | bool]],
) -> str:
    """Create missing or null ancestor block mappings along ``path`` and insert ``want``."""
    doc = _parse_yaml_doc(text)
    cur: Any = doc
    for idx, seg in enumerate(path):
        if seg not in cur:
            prefix = tuple(path[:idx])
            tail_keys = path[idx:]
            if not prefix:
                block = _render_nested_scalars(tail_keys, want, base_indent=0, step=2)
                return _edit_or_raise(
                    text,
                    (seg,),
                    lambda _n, s, _e, blk=block: ("\n" if s and text[s - 1] != "\n" else "") + blk,
                    f"{'.'.join(path)} insert rejected",
                    allow_missing=True,
                )
            child_indent = 2 * idx
            step = 2

            def _measure(node: Any, start: int, end: int) -> str:
                nonlocal child_indent, step
                if not isinstance(node, yaml.MappingNode) or node.flow_style:
                    raise CpaConfigError(f"{'.'.join(prefix)} is not a block mapping")
                child_indent = node.value[0][0].start_mark.column if node.value else node.start_mark.column + 2
                step = max(2, child_indent - node.start_mark.column) if node.value else 2
                return text[start:end]

            _edit_or_raise(text, prefix, _measure, f"{'.'.join(prefix)} edit rejected")
            block = _render_nested_scalars(tail_keys, want, base_indent=child_indent, step=step)
            return _edit_or_raise(
                text,
                (*prefix, seg),
                lambda _n, s, _e, blk=block: ("\n" if s and text[s - 1] != "\n" else "") + blk,
                f"{'.'.join(path)} insert rejected",
                allow_missing=True,
            )
        val = cur[seg]
        if val is None:
            parent_path = tuple(path[:idx])
            target_path = tuple(path[:idx + 1])
            tail_keys = path[idx + 1:]
            key_indent = 2 * idx
            step = 2

            if parent_path:
                def _measure_null_parent(node: Any, start: int, end: int) -> str:
                    nonlocal key_indent, step
                    if not isinstance(node, yaml.MappingNode) or node.flow_style:
                        raise CpaConfigError(f"{'.'.join(parent_path)} is not a block mapping")
                    for k_node, _ in node.value:
                        if isinstance(k_node, yaml.ScalarNode) and k_node.value == seg:
                            key_indent = k_node.start_mark.column
                            step = max(2, key_indent - node.start_mark.column) if node.start_mark.column < key_indent else 2
                            break
                    return text[start:end]

                _edit_or_raise(text, parent_path, _measure_null_parent, f"{'.'.join(parent_path)} edit rejected")
            else:
                key_indent = 0

            def _replace_null(node: Any, start: int, end: int) -> str:
                if not (isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:null"):
                    raise CpaConfigError(f"{'.'.join(target_path)} is not a block mapping")
                block = _render_nested_scalars(tail_keys, want, base_indent=key_indent + step, step=step)
                at_bol = start == 0 or text[start - 1] == "\n"
                if at_bol:
                    return block
                trailing = "" if (end < len(text) and text[end] in "\r\n") else "\n"
                return "\n" + block.rstrip("\n") + trailing

            return _edit_or_raise(text, target_path, _replace_null, f"{'.'.join(target_path)} edit rejected")
        if not isinstance(val, Mapping):
            raise CpaConfigError(f"{'.'.join(path[:idx + 1])} is not a block mapping")
        cur = val
    return text


def set_scalars(
    text: str,
    path: Sequence[str],
    want: Sequence[tuple[str, str | int | bool]],
    *,
    create_missing_parents: bool = False,
) -> str:
    """Rewrite differing scalars (native YAML int/bool, double-quoted str) and append missing keys."""
    if not want:
        return text
    if create_missing_parents:
        doc = _parse_yaml_doc(text)
        cur: Any = doc
        exists = True
        for seg in path:
            if not isinstance(cur, Mapping) or seg not in cur or cur[seg] is None:
                exists = False
                break
            cur = cur[seg]
        if not exists:
            return _ensure_parent_and_set(text, path, want)

    missing_pairs: list[tuple[str, str | int | bool]] = []
    child = 2

    def _patch(node: Any, start: int, end: int) -> str:
        nonlocal child
        if not isinstance(node, yaml.MappingNode) or node.flow_style:
            raise CpaConfigError(f"{'.'.join(path)} is not a block mapping")
        child = node.value[0][0].start_mark.column if node.value else node.start_mark.column + 2
        pairs = {k.value: v for k, v in node.value if isinstance(k, yaml.ScalarNode)}
        edits: list[tuple[int, int, str]] = []
        for key, value in want:
            if key in pairs:
                if not _scalar_matches(pairs[key], value, ".".join((*path, key))):
                    edits.append((pairs[key].start_mark.index - start, pairs[key].end_mark.index - start,
                                  _render_scalar(value)))
            else:
                missing_pairs.append((key, value))
        out = text[start:end]
        for lo, hi, repl in sorted(edits, reverse=True):
            out = out[:lo] + repl + out[hi:]
        return out

    updated = _edit_or_raise(text, tuple(path), _patch, f"{'.'.join(path)} edit rejected")
    for key, value in missing_pairs:
        line = f"{' ' * child}{key}: {_render_scalar(value)}\n"
        updated = _edit_or_raise(
            updated, (*path, key),
            lambda _n, s, _e, ln=line, cur=updated: ("\n" if s and cur[s - 1] != "\n" else "") + ln,
            f"{'.'.join((*path, key))} insert rejected", allow_missing=True,
        )
    return updated


def apply_log_retention(text: str, max_total_size_mb: int) -> str:
    """Set v8 ``observability.logs.logs-max-total-size-mb`` to a native YAML integer without touching other keys."""
    if isinstance(max_total_size_mb, bool) or not isinstance(max_total_size_mb, int) or max_total_size_mb < 0:
        raise CpaConfigError("invalid_logs_max_total_size_mb")
    if not is_v8(text):
        raise CpaConfigError("cpa_config_not_v8")
    doc = _parse_yaml_doc(text)
    if "logs-max-total-size-mb" in doc:
        raise CpaConfigError("legacy_logs_max_total_size_mb_conflict")
    return set_scalars(
        text,
        ("observability", "logs"),
        [("logs-max-total-size-mb", max_total_size_mb)],
        create_missing_parents=True,
    )


# ── Writes ──────────────────────────────────────────────────────────────

def validate_yaml(data: bytes) -> None:
    """Reject unparsable output without echoing parser messages (they may quote tokens)."""
    try:
        doc = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        raise CpaConfigError("rendered_config_not_yaml") from None
    if not isinstance(doc, dict):
        raise CpaConfigError("rendered_config_not_a_mapping")


def write_config(path: Path, original: str, updated: str) -> None:
    """Locked in-place write (0600, inode kept) if the file still holds ``original``; read back verified."""
    write_file_locked(path, updated.encode("utf-8"), mode="bind_mount_inplace", file_mode=0o600,
                      validate=validate_yaml, expected_digest=sha256_hex(original.encode("utf-8")))


def client_key(text: str) -> str | None:
    """First client API key: v8 ``access.api-keys``, older layouts top-level ``api-keys``."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    section = doc.get("access") if isinstance(doc, dict) and is_v8(text) else doc
    keys = section.get("api-keys") if isinstance(section, dict) else None
    first = keys[0] if isinstance(keys, list) and keys else None
    return first if isinstance(first, str) and first else None
