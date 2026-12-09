"""Structural edits of the CLIProxyAPI (CPA) configuration file.

The CPA config is co-written by CPA itself (management API saves) and holds upstream tokens. Edits
here touch only line ranges we own: groups in ``api-keys.<provider>`` lists and scalar keys in a
nested block mapping. Lines outside those ranges stay byte-identical, which a whole-document YAML
round-trip (PyYAML or ruamel.yaml re-indentation) cannot guarantee for a file another program
rewrites. The parsed result is still validated with PyYAML before any write, and writes go through
the shared locked in-place writer (inode preserved for watchers, read back, rolled back on error,
no plaintext backup because the file contains tokens).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from mpcore.fs import sha256_hex, write_file_locked

_V8 = re.compile(r"(?m)^config-version:[ \t]*[\"']?(\d+)")
_DQ = re.compile(r'"((?:[^"\\]|\\.)*)"')
_KEY_LINE = re.compile(r"^( *)([A-Za-z0-9_][A-Za-z0-9_.-]*):(.*)$")


class CpaConfigError(ValueError):
    """The CPA config has a shape these editors refuse to change; the message is a fixed code."""


def is_v8(text: str) -> bool:
    """Whether the config declares ``config-version`` 8 or later."""
    match = _V8.search(text)
    return bool(match) and int(match.group(1)) >= 8


def _quote(value: Any) -> str:
    """YAML double-quoted scalar (JSON string escapes are a subset of YAML's)."""
    return json.dumps(str(value), ensure_ascii=True)


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_quiet(line: str) -> bool:
    """Blank or comment-only line: belongs to no key and ends no block."""
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _parse_scalar(raw: str) -> str:
    raw = raw.strip()
    match = _DQ.match(raw)
    if match:
        try:
            return json.loads('"' + match.group(1) + '"')
        except ValueError:
            return match.group(1)
    if raw.startswith("'"):
        end = raw.find("'", 1)
        return raw[1:end] if end > 0 else raw[1:]
    return raw.split(" #", 1)[0].strip()


def _parse_field(line: str) -> tuple[str | None, str | None]:
    """``key: value`` (optionally after ``- ``) -> (key, raw value); other lines -> (None, None)."""
    body = line.strip()
    if body.startswith("- "):
        body = body[2:].lstrip()
    match = re.match(r'("(?:[^"\\]|\\.)*"|[A-Za-z0-9_.-]+):(?:[ \t]+(.*))?\Z', body)
    if not match:
        return None, None
    return _parse_scalar(match.group(1)), (match.group(2) or "")


def _child_block(lines: Sequence[str], start: int, end: int, indent: int) -> tuple[int, int]:
    """Child line range of the key at ``start``; same-indent ``- `` items belong to the child."""
    k = start + 1
    while k < end:
        line = lines[k]
        if not _is_quiet(line):
            ind = _indent_of(line)
            if ind < indent or (ind == indent and not line.lstrip().startswith("- ")):
                break
        k += 1
    while k > start + 1 and _is_quiet(lines[k - 1]):
        k -= 1
    return start + 1, k


def _list_items(lines: Sequence[str], lo: int, hi: int) -> tuple[tuple[int, int], list[tuple[int, int]]]:
    """List range -> (leading comment range, [(start, end)] of the shallowest ``- `` items)."""
    starts = [k for k in range(lo, hi) if lines[k].lstrip().startswith("- ")]
    if not starts:
        return (lo, hi), []
    dash = min(_indent_of(lines[k]) for k in starts)
    starts = [k for k in starts if _indent_of(lines[k]) == dash]
    spans = [(s, starts[i + 1] if i + 1 < len(starts) else hi) for i, s in enumerate(starts)]
    return (lo, starts[0]), spans


def _describe_group(item_lines: Sequence[str]) -> dict[str, Any]:
    """One group -> its ``name``/``base-url``/``prefix`` scalars, ``models`` names and ``keys`` api-keys.

    CPA saves sub-lists compactly: a ``- name:`` under ``models:`` may share the group key indent;
    such lines are list items, not the group's own fields.
    """
    inner = _indent_of(item_lines[0]) + 2
    out: dict[str, Any] = {"models": [], "keys": []}
    section = None
    for index, line in enumerate(item_lines):
        if _is_quiet(line):
            continue
        key, value = _parse_field(line)
        if index == 0 or (_indent_of(line) == inner and not line.lstrip().startswith("- ")):
            section = key
            if key in ("name", "base-url", "prefix") and value:
                out[key] = _parse_scalar(value)
        elif section == "models" and key == "name" and line.lstrip().startswith("- ") and value:
            out["models"].append(_parse_scalar(value))
        elif section == "keys" and key == "api-key" and value:
            out["keys"].append(_parse_scalar(value))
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


def _flow_groups(value: str, provider: str) -> list[dict[str, Any]]:
    try:
        flow = json.loads(value)
    except ValueError as exc:
        raise CpaConfigError(f"{provider}_list_unreadable") from exc
    if not isinstance(flow, list) or not all(isinstance(item, dict) for item in flow):
        raise CpaConfigError(f"{provider}_flow_not_object_list")
    return flow


def _flow_description(group: Mapping[str, Any]) -> dict[str, Any]:
    return {"name": group.get("name"), "base-url": group.get("base-url"), "prefix": group.get("prefix"),
            "models": [m.get("name") for m in group.get("models") or [] if isinstance(m, dict)],
            "keys": [k.get("api-key") for k in group.get("keys") or [] if isinstance(k, dict)]}


def read_provider_groups(text: str, provider: str) -> list[dict[str, Any]]:
    """Descriptions of every group under ``api-keys.<provider>`` (block or flow style)."""
    lines = text.split("\n")
    top = next((i for i, line in enumerate(lines) if re.match(r"api-keys:", line)), None)
    if top is None:
        return []
    lo, hi = _child_block(lines, top, len(lines), 0)
    kids = [k for k in range(lo, hi) if not _is_quiet(lines[k])]
    child = _indent_of(lines[kids[0]]) if kids else 4
    at = next((k for k in kids if _indent_of(lines[k]) == child and _parse_field(lines[k])[0] == provider), None)
    if at is None:
        return []
    value = (_parse_field(lines[at])[1] or "").split(" #", 1)[0].strip()
    if value == "[]":
        return []
    if value:
        return [_flow_description(group) for group in _flow_groups(value, provider)]
    sub_lo, sub_hi = _child_block(lines, at, hi, child)
    _, spans = _list_items(lines, sub_lo, sub_hi)
    return [_describe_group(lines[s:e]) for s, e in spans]


def _group_as_json(group: Mapping[str, Any]) -> dict[str, Any]:
    """CPA's JSON form of a group rendered by :func:`render_group` (for flow-style lists)."""
    out: dict[str, Any] = {"name": group["name"]}
    for field in ("prefix", "base-url", "disable-cooling", "request-retry", "headers"):
        if group.get(field) not in (None, "", {}):
            out[field] = group[field]
    if group.get("models"):
        out["models"] = []
        for model in group["models"]:
            item: dict[str, Any] = {"name": model["name"]}
            if model.get("alias"):
                item["alias"] = model["alias"]
            if model.get("thinking_levels"):
                item["thinking"] = {"levels": list(model["thinking_levels"])}
            out["models"].append(item)
    out["keys"] = [dict(key) for key in group.get("keys") or []]
    return out


def splice_provider_groups(
    text: str, provider: str, ours: Callable[[Mapping[str, Any]], bool], groups: Sequence[Mapping[str, Any]],
    *, rewrite_flow: bool = False,
) -> str:
    """Replace our groups in ``api-keys.<provider>`` with ``groups``; foreign groups stay byte-identical.

    A flow-style list made only of our groups is converted to block style. With foreign groups it is
    refused, unless ``rewrite_flow`` keeps the flow line and rewrites only our objects in it.
    """
    lines = text.split("\n")
    top = next((i for i, line in enumerate(lines) if re.match(r"api-keys:", line)), None)
    if top is None:
        if not groups:
            return text
        body = ["api-keys:", f"    {provider}:"] + [ln for g in groups for ln in render_group(g, 8)]
        return text.rstrip("\n") + "\n" + "\n".join(body) + "\n"
    _, inline = _parse_field(lines[top])
    if (inline or "").split("#", 1)[0].strip() not in ("", "{}"):
        raise CpaConfigError("api_keys_flow_style")
    lo, hi = _child_block(lines, top, len(lines), 0)
    kids = [k for k in range(lo, hi) if not _is_quiet(lines[k])]
    child = _indent_of(lines[kids[0]]) if kids else 4
    at = next((k for k in kids if _indent_of(lines[k]) == child and _parse_field(lines[k])[0] == provider), None)
    dash = child + max(2, child)
    if at is None:
        if not groups:
            return text
        insert = [" " * child + f"{provider}:"] + [ln for g in groups for ln in render_group(g, dash)]
        head = ["api-keys:"] if (inline or "").split("#", 1)[0].strip() == "{}" else [lines[top]]
        return "\n".join(lines[:top] + head + lines[top + 1:hi] + insert + lines[hi:])
    value = (_parse_field(lines[at])[1] or "").split(" #", 1)[0].strip()
    if value and value != "[]":
        flow = _flow_groups(value, provider)
        foreign = [group for group in flow if not ours(_flow_description(group))]
        if foreign:
            if not rewrite_flow:
                raise CpaConfigError(f"{provider}_flow_list_has_foreign_groups")
            line = " " * child + f"{provider}: " + json.dumps(
                foreign + [_group_as_json(group) for group in groups], ensure_ascii=False)
            return "\n".join(lines[:at] + [line] + lines[at + 1:])
        sub_lo = sub_hi = at + 1
    elif value == "[]":
        sub_lo = sub_hi = at + 1
    else:
        sub_lo, sub_hi = _child_block(lines, at, hi, child)
    pre, spans = _list_items(lines, sub_lo, sub_hi)
    kept = list(lines[pre[0]:pre[1]])
    for s, e in spans:
        if not ours(_describe_group(lines[s:e])):
            kept += lines[s:e]
    if spans:
        dash = _indent_of(lines[spans[0][0]])
    new_items = kept + [ln for g in groups for ln in render_group(g, dash)]
    has_items = any(line.lstrip().startswith("- ") for line in new_items)
    key_line = " " * child + f"{provider}:" + ("" if has_items else " []")
    return "\n".join(lines[:at] + [key_line] + new_items + lines[sub_hi:])


# ── Nested scalar block (e.g. upstream.claude.header-defaults) ──────────

def _split_keep(text: str) -> list[str]:
    parts = text.split("\n")
    out = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        out.append(parts[-1])
    return out


def _key_match(line: str) -> re.Match[str] | None:
    return _KEY_LINE.match(line.rstrip("\r\n"))


def _region_end(lines: Sequence[str], i: int) -> int:
    j = i + 1
    while j < len(lines) and (_is_quiet(lines[j]) or _indent_of(lines[j]) > _indent_of(lines[i])):
        j += 1
    return j


def _child_keys(lines: Sequence[str], lo: int, hi: int) -> tuple[int | None, dict[str, list[int]]]:
    child, found = None, {}
    for j in range(lo, hi):
        if _is_quiet(lines[j]):
            continue
        if child is None:
            child = _indent_of(lines[j])
        match = _key_match(lines[j])
        if match and len(match.group(1)) == child:
            found.setdefault(match.group(2), []).append(j)
    return child, found


def _no_value(rest: str) -> bool:
    rest = rest.strip()
    return not rest or rest.startswith("#")


def _block_scalar(rest: str, where: str) -> str:
    value = rest.strip()
    if value[:1] == '"':
        match = re.match(r'"((?:[^"\\]|\\.)*)"\s*(#.*)?$', value)
        if match:
            try:
                return json.loads('"' + match.group(1) + '"')
            except ValueError:
                pass
    elif value[:1] == "'":
        match = re.match(r"'((?:[^']|'')*)'\s*(#.*)?$", value)
        if match:
            return match.group(1).replace("''", "'")
    elif value and value[0] not in "|>{[&*!%@`":
        return re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
    raise CpaConfigError(f"{where} is not a single-line scalar")


def locate_scalars(text: str, path: Sequence[str], keys: Sequence[str]
                   ) -> tuple[list[str], int, dict[str, str], dict[str, int], int]:
    """Find a nested block mapping and the current values of ``keys`` inside it.

    Returns (lines with endings, child indent, {key: value}, {key: line index}, last content line).
    Raises CpaConfigError when a path segment is missing, duplicated, or not a block mapping.
    """
    lines = _split_keep(text)
    lo, hi, i, walked = 0, len(lines), None, []
    for name in path:
        if i is None:
            found: dict[str, list[int]] = {}
            for j, line in enumerate(lines):
                match = _key_match(line)
                if match and match.group(1) == "":
                    found.setdefault(match.group(2), []).append(j)
        else:
            _, found = _child_keys(lines, lo, hi)
        walked.append(name)
        where = ".".join(walked)
        hits = found.get(name, [])
        if not hits:
            raise CpaConfigError(f"{where} not found")
        if len(hits) > 1:
            raise CpaConfigError(f"{where} appears {len(hits)} times")
        i = hits[0]
        if not _no_value(_key_match(lines[i]).group(3)):
            raise CpaConfigError(f"{where} is not a block mapping")
        lo, hi = i + 1, _region_end(lines, i)
    child, found = _child_keys(lines, lo, hi)
    if child is None:
        child = _indent_of(lines[i]) + 2
    current: dict[str, str] = {}
    at: dict[str, int] = {}
    for key in keys:
        where = ".".join((*path, key))
        hits = found.get(key, [])
        if len(hits) > 1:
            raise CpaConfigError(f"{where} appears {len(hits)} times")
        if hits:
            rest = _key_match(lines[hits[0]]).group(3)
            if _no_value(rest):
                raise CpaConfigError(f"{where} is not a single-line scalar")
            current[key] = _block_scalar(rest, where)
            at[key] = hits[0]
    last = max([j for j in range(lo, hi) if not _is_quiet(lines[j])] or [i])
    return lines, child, current, at, last


def set_scalars(text: str, path: Sequence[str], want: Sequence[tuple[str, str]]) -> str:
    """Rewrite differing scalars as double-quoted lines and append missing keys at the block end."""
    lines, child, current, at, last = locate_scalars(text, path, [key for key, _ in want])
    new = list(lines)
    missing = []
    for key, value in want:
        line = f"{' ' * child}{key}: {json.dumps(value, ensure_ascii=False)}\n"
        if key not in at:
            missing.append(line)
        elif current[key] != value:
            new[at[key]] = line
    if missing:
        if not new[last].endswith("\n"):
            new[last] += "\n"
        new[last + 1:last + 1] = missing
    return "".join(new)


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
