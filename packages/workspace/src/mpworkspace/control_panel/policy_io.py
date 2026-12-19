"""Locked reads and validated in-place rewrites of bind-mounted policy files, plus the routes.yaml editor."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import io
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

import yaml

from mpcore.fs import DigestMismatchError, _lock_path_for, file_lock, sha256_hex, write_file_locked
from mpworkspace.control_panel.common import MSG
from mpworkspace.control_panel.validators import PolicyInvalid, Validator

try:
    from ruamel.yaml import YAML as _RuamelYAML  # type: ignore[import-not-found]
    from ruamel.yaml.comments import CommentedMap, CommentedSeq  # type: ignore[import-not-found]
except ImportError:
    _RuamelYAML = None

EFFORT_TIERS = ("low", "medium", "high", "xhigh", "max")
_UPSTREAM_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*(\([A-Za-z0-9]+\))?$")
_EFFORTS_OK = re.compile(r"^\{[A-Za-z0-9_.,:\- ]*\}$")
_ENABLED_LINE = re.compile(r"^(?P<indent>\s*)enabled:\s*[A-Za-z0-9]+\s*$")
ROUTE_PROVIDERS = ("gemini", "openai", "anthropic")
# mpcore.fs reports a failed in-place readback (after restoring the prior bytes) with these messages.
_READBACK_ERRORS = frozenset({"In-place write unexpectedly changed target inode.",
                              "In-place readback verification failed."})


class StaleDocument(RuntimeError):
    """The file changed between the locked read and the in-place write."""


class CorruptDocument(RuntimeError):
    """The current file is not parseable JSON, so no field of it may be edited."""


class CurrentPolicyInvalid(PolicyInvalid):
    """The consumer's schema rejects the document as it is on disk (before the edit)."""


class ReadbackRestored(RuntimeError):
    """The in-place write did not read back intact; the previous bytes were restored."""


def read_locked(path: Path) -> bytes:
    """Read the whole file under its companion lock so no in-place rewrite is observed half-written."""
    with file_lock(_lock_path_for(path)):
        return path.read_bytes()


def load_validated(path: Path, validate: Validator) -> tuple[bytes, Any, Any]:
    """Return `(raw bytes, parsed JSON, consumer-validated value)`; FileNotFoundError propagates.

    A file that is not JSON raises CorruptDocument carrying the decoder message.
    """
    raw = read_locked(path)
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise CorruptDocument(str(exc)) from None
    return raw, doc, validate(raw)


def write_inplace_verified(path: Path, data: bytes, expected: bytes, readback_key: str) -> None:
    """In-place (inode-preserving) write guarded by the prior digest; a failed readback raises ReadbackRestored."""
    try:
        write_file_locked(path, data, mode="bind_mount_inplace", expected_digest=sha256_hex(expected))
    except DigestMismatchError:
        raise StaleDocument(f"{path.name} changed while it was being edited; nothing was written") from None
    except OSError as exc:
        if str(exc) in _READBACK_ERRORS:
            raise ReadbackRestored(MSG.message(readback_key)) from None
        raise


def rewrite_json_inplace(
    path: Path,
    transform: Callable[[Any], Any],
    validate: Validator,
    *,
    readback_key: str = "policy.readback_restored",
) -> tuple[str, Any, Any]:
    """Validate current and transformed documents, then rewrite in place (inode kept) with readback rollback.

    Returns `(sha256 of new bytes, new document, consumer-validated value)`. A current file that is
    not JSON raises CorruptDocument; one the consumer rejects raises CurrentPolicyInvalid.
    """
    raw = read_locked(path)
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise CorruptDocument(str(exc)) from None
    try:
        validate(raw)
    except CurrentPolicyInvalid:
        raise
    except PolicyInvalid as exc:
        raise CurrentPolicyInvalid(str(exc)) from None
    new_doc = transform(doc)
    text = (json.dumps(new_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    value = validate(text)
    write_inplace_verified(path, text, raw, readback_key)
    return sha256_hex(text), new_doc, value


def check_candidate(index: int, cand: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one route-editor candidate `{upstream, provider, image?, efforts, input_budget?, enabled?}`.

    Returns (clean, error). `efforts` stays the verbatim one-line flow-mapping text the page sent;
    all five tiers must be keys. Only `enabled: false` is written (enabled is the default).
    """
    if not isinstance(cand, dict):
        return None, f"models[{index}] must be an object"
    upstream, provider, efforts = cand.get("upstream"), cand.get("provider"), cand.get("efforts")
    if not isinstance(upstream, str) or not _UPSTREAM_OK.match(upstream):
        return None, MSG.message("routes.bad_upstream", i=index)
    if provider not in ROUTE_PROVIDERS:
        return None, MSG.message("routes.bad_provider", i=index, providers="/".join(ROUTE_PROVIDERS))
    if efforts in (None, ""):
        return None, MSG.message("routes.no_efforts", i=index)
    if not isinstance(efforts, str) or not _EFFORTS_OK.match(efforts):
        return None, MSG.message("routes.bad_efforts", i=index)
    keys = [part.split(":", 1)[0].strip() for part in efforts.strip("{} ").split(",") if part.strip()]
    missing = [tier for tier in EFFORT_TIERS if tier not in keys]
    if missing:
        return None, MSG.message("routes.missing_tiers", i=index, missing="/".join(missing))
    cleaned: dict[str, Any] = {"upstream": upstream, "provider": provider, "image": bool(cand.get("image")), "efforts": efforts}
    raw_budget = cand.get("input_budget")
    if raw_budget is not None:
        if not isinstance(raw_budget, int) or isinstance(raw_budget, bool) or raw_budget <= 0:
            return None, f"models[{index}].input_budget must be a positive integer"
        cleaned["input_budget"] = raw_budget
    enabled = cand.get("enabled", True)
    if not isinstance(enabled, bool):
        return None, f"models[{index}].enabled must be true or false"
    if not enabled:
        cleaned["enabled"] = False
    return cleaned, None


class RoutesFile:
    """Read-side views of routes.yaml and the comment-preserving candidate rewrite used by the route editor."""

    def __init__(self, path: Path | None, validate: Validator) -> None:
        self._path = path
        self._validate = validate
        self._lock = threading.Lock()
        self._cache: tuple[tuple[int, int], dict[str, Any]] | None = None

    @property
    def path(self) -> Path | None:
        """Return the configured routes.yaml path."""
        return self._path

    def _snapshot(self) -> dict[str, Any] | None:
        if self._path is None:
            return None
        try:
            st = os.stat(self._path)
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            if self._cache is not None and self._cache[0] == key:
                return self._cache[1]
        try:
            doc = yaml.safe_load(read_locked(self._path).decode("utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            return None
        if not isinstance(doc, dict):
            return None
        with self._lock:
            self._cache = (key, doc)
        return doc

    def routes_block(self) -> dict[str, Any]:
        """Return the parsed `routes` mapping (empty when unreadable), cached by (mtime_ns, size)."""
        doc = self._snapshot()
        block = doc.get("routes") if doc is not None else None
        return block if isinstance(block, dict) else {}

    def premium_routes(self) -> tuple[str, ...] | None:
        """Return declared premium routes, or None when the configured document cannot be read."""
        if self._path is None:
            return ()
        doc = self._snapshot()
        names = doc.get("premium_routes", []) if doc is not None else None
        return tuple(names) if isinstance(names, list) and all(isinstance(n, str) and n for n in names) else None

    def route_names(self) -> tuple[list[str] | None, str]:
        """Return `(route names, "")` or `(None, reason)`; an unreadable file is never an empty list."""
        if self._path is None:
            return None, "routes file is not configured"
        try:
            doc = yaml.safe_load(read_locked(self._path).decode("utf-8"))
        except (OSError, ValueError, yaml.YAMLError) as exc:
            return None, MSG.message("routes.names_unreadable", exc=str(exc)[:80])
        routes = doc.get("routes") if isinstance(doc, dict) else None
        if not isinstance(routes, dict) or not routes:
            return None, MSG.message("routes.names_missing_block")
        return list(routes), ""

    def set_candidates(self, route: str, cands: Sequence[Mapping[str, Any]]) -> tuple[bool, str]:
        """Replace one route's candidate list in place; return `(ok, detail)` and never write an invalid file.

        Only the target route's candidate lines change: comments, quoting and every other line keep
        their exact bytes, and the result must parse to the original document with only that route
        replaced before the gateway validator and the digest-guarded in-place write run.
        """
        if self._path is None:
            return False, "routes file is not configured"
        return self._rewrite_route(read_locked(self._path), route, cands)

    def set_enabled(self, route: str, matches: Callable[[str], bool], enabled: bool) -> tuple[bool, str, int]:
        """Turn the route's candidates whose upstream `matches` off (`enabled: false`) or back on, in place.

        A surgical line edit: turning off inserts one `enabled: false` line at the end of each matching
        candidate (or rewrites its existing `enabled:` line), turning on removes that line. No other
        byte of the file moves; the result must parse to the original document with only those
        `enabled` keys changed before the gateway validator and the digest-guarded write run.
        Returns `(ok, detail, matched_count)`.
        """
        if self._path is None:
            return False, "routes file is not configured", 0
        raw = read_locked(self._path)
        text = raw.decode("utf-8")
        try:
            rendered, matched = toggle_enabled_lines(text, route, matches, enabled)
        except KeyError:
            return False, MSG.message("routes.unknown_route", route=route), 0
        except RouteEditRefused as exc:
            return False, str(exc), 0
        if not matched:
            return False, "candidate is not in this route", 0
        if rendered == text:
            return True, "", matched
        try:
            old, new = yaml.safe_load(text), yaml.safe_load(rendered)
        except yaml.YAMLError as exc:
            return False, MSG.message("routes.render_unparsable", exc=exc)[:200], 0
        for item in old["routes"][route]:
            if isinstance(item, dict) and isinstance(item.get("upstream"), str) and matches(item["upstream"]):
                item.pop("enabled", None)
                if not enabled:
                    item["enabled"] = False
        if new != old:
            return False, f"the edit of {route} would change routes.yaml beyond the enabled flag; nothing written", 0
        data = rendered.encode("utf-8")
        try:
            self._validate(data)
        except PolicyInvalid as exc:
            return False, f"the gateway rejects the generated routes document: {exc}"[:300], 0
        try:
            write_inplace_verified(self._path, data, raw, "policy.readback_restored")
        except StaleDocument:
            return False, "routes.yaml changed while it was being edited; nothing written", 0
        except ReadbackRestored as exc:
            return False, str(exc), 0
        return True, "", matched

    def _rewrite_route(self, raw: bytes, route: str, cands: Sequence[Mapping[str, Any]]) -> tuple[bool, str]:
        assert self._path is not None
        text = raw.decode("utf-8")
        try:
            rendered = replace_route_candidates(text, route, cands)
        except KeyError:
            return False, MSG.message("routes.unknown_route", route=route)
        except RouteEditRefused as exc:
            return False, str(exc)
        try:
            doc = yaml.safe_load(rendered)
        except yaml.YAMLError as exc:
            return False, MSG.message("routes.render_unparsable", exc=exc)[:200]
        if not (isinstance(doc, dict) and doc.get("routes")):
            return False, MSG.message("routes.render_empty")
        if route not in doc["routes"] or not doc["routes"][route]:
            return False, MSG.message("routes.render_no_candidates", route=route)
        drift = _outside_edit_drift(text, rendered, route, cands)
        if drift:
            return False, drift
        data = rendered.encode("utf-8")
        try:
            self._validate(data)
        except PolicyInvalid as exc:
            return False, f"the gateway rejects the generated routes document: {exc}"[:300]
        try:
            write_inplace_verified(self._path, data, raw, "policy.readback_restored")
        except StaleDocument:
            return False, "routes.yaml changed while it was being edited; nothing written"
        except ReadbackRestored as exc:
            return False, str(exc)
        return True, ""


class RouteEditRefused(RuntimeError):
    """The routes.yaml edit cannot be made safely; the message is the reply detail."""


def _round_trip() -> Any:
    if _RuamelYAML is None:
        raise RouteEditRefused(
            "routes.yaml editing needs the comment-preserving YAML editor (ruamel.yaml), which is not installed; "
            "nothing written")
    loader = _RuamelYAML(typ="rt")
    loader.preserve_quotes = True
    loader.width = 4096
    loader.indent(mapping=2, sequence=2, offset=0)
    return loader


def _is_comment_or_blank(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _block_end(doc: Any, routes: Any, route: str, line_count: int) -> int:
    """First line after the route's block: the next route key, the next top-level key, or EOF."""
    names = list(routes)
    at = names.index(route)
    if at + 1 < len(names):
        return routes.lc.key(names[at + 1])[0]
    tops = list(doc)
    top_at = tops.index("routes")
    return doc.lc.key(tops[top_at + 1])[0] if top_at + 1 < len(tops) else line_count


def _efforts_map(loader: Any, raw: Any) -> CommentedMap:
    if isinstance(raw, Mapping):
        efforts = CommentedMap(raw)
    elif isinstance(raw, str):
        try:
            efforts = loader.load(raw)
        except Exception as exc:  # ruamel raises several unrelated parser error types
            raise RouteEditRefused(MSG.message("routes.render_unparsable", exc=exc)[:200]) from None
    else:
        raise RouteEditRefused(MSG.message("routes.render_unparsable", exc="efforts is not a mapping")[:200])
    if not isinstance(efforts, CommentedMap):
        raise RouteEditRefused(MSG.message("routes.render_unparsable", exc="efforts is not a mapping")[:200])
    efforts.fa.set_flow_style()
    return efforts


def _render_items(loader: Any, cands: Sequence[Mapping[str, Any]], dash_col: int, inner_step: int) -> list[str]:
    seq = CommentedSeq()
    for cand in cands:
        efforts = _efforts_map(loader, cand["efforts"])
        item = CommentedMap()
        item["upstream"] = cand["upstream"]
        item["provider"] = cand["provider"]
        item["image"] = bool(cand["image"])
        item["efforts"] = efforts
        if "input_budget" in cand and cand["input_budget"] is not None:
            item["input_budget"] = int(cand["input_budget"])
        if cand.get("enabled") is False:
            item["enabled"] = False
        seq.append(item)
    buf = io.StringIO()
    loader.dump(seq, buf)
    out = []
    for line in buf.getvalue().splitlines():
        if line.startswith("- "):
            out.append(" " * dash_col + line)
        else:
            out.append(" " * (dash_col + inner_step) + line[2:])
    return out


def replace_route_candidates(text: str, route: str, cands: Sequence[Mapping[str, Any]]) -> str:
    """Return routes.yaml text with one route's candidate items replaced and every other line byte-identical.

    ruamel.yaml (round-trip mode) locates the route and its items and renders the new items; only
    the old item lines are swapped. Comment lines between, before and after items stay where they
    were (they are anchors, not decoration). KeyError when the route does not exist.
    """
    loader = _round_trip()
    try:
        doc = loader.load(text)
    except Exception as exc:  # ruamel raises several unrelated parser error types
        raise RouteEditRefused(MSG.message("routes.render_unparsable", exc=exc)[:200]) from None
    if not isinstance(doc, CommentedMap) or "routes" not in doc:
        raise RouteEditRefused(MSG.message("routes.no_routes_block"))
    routes = doc["routes"]
    if not isinstance(routes, CommentedMap) or route not in routes:
        raise KeyError(route)
    lines = text.split("\n")
    seq = routes[route]
    end = _block_end(doc, routes, route, len(lines))
    if isinstance(seq, CommentedSeq) and len(seq) > 0:
        starts = [seq.lc.item(i)[0] for i in range(len(seq))]
        dash_col = len(lines[starts[0]]) - len(lines[starts[0]].lstrip(" "))
        if lines[starts[0]][dash_col:dash_col + 1] != "-":
            raise RouteEditRefused(f"route {route} is not a block sequence; edit routes.yaml by hand")
        inner_step = seq.lc.item(0)[1] - dash_col
        drop: set[int] = set()
        for index, start in enumerate(starts):
            stop = starts[index + 1] if index + 1 < len(starts) else end
            while stop > start + 1 and _is_comment_or_blank(lines[stop - 1]):
                stop -= 1
            drop.update(range(start, stop))
        insert_at = starts[0]
    elif seq is None:
        key_line, key_col = routes.lc.key(route)
        if not lines[key_line].rstrip().endswith(":"):
            raise RouteEditRefused(f"route {route} has an inline value; edit routes.yaml by hand")
        dash_col, inner_step, drop, insert_at = key_col, 2, set(), key_line + 1
    else:
        raise RouteEditRefused(f"route {route} is not a block sequence; edit routes.yaml by hand")
    rendered = _render_items(loader, cands, dash_col, inner_step)
    out: list[str] = []
    for number, line in enumerate(lines):
        if number == insert_at:
            out.extend(rendered)
        if number not in drop:
            out.append(line)
    if insert_at >= len(lines):
        out.extend(rendered)
    return "\n".join(out)


def toggle_enabled_lines(text: str, route: str, matches: Callable[[str], bool], enabled: bool) -> tuple[str, int]:
    """Return `(text, matched)` with `enabled: false` set or removed on the route's matching candidates only.

    KeyError when the route does not exist; RouteEditRefused when a matching candidate is not a plain
    block mapping whose `enabled:` (if any) is a one-line scalar.
    """
    loader = _round_trip()
    try:
        doc = loader.load(text)
    except Exception as exc:  # ruamel raises several unrelated parser error types
        raise RouteEditRefused(MSG.message("routes.render_unparsable", exc=exc)[:200]) from None
    if not isinstance(doc, CommentedMap) or "routes" not in doc:
        raise RouteEditRefused(MSG.message("routes.no_routes_block"))
    routes = doc["routes"]
    if not isinstance(routes, CommentedMap) or route not in routes:
        raise KeyError(route)
    seq = routes[route]
    if not isinstance(seq, CommentedSeq):
        raise RouteEditRefused(f"route {route} is not a block sequence; edit routes.yaml by hand")
    lines = text.split("\n")
    end = _block_end(doc, routes, route, len(lines))
    starts = [seq.lc.item(i)[0] for i in range(len(seq))]
    inserts: dict[int, str] = {}
    replaces: dict[int, str] = {}
    drops: set[int] = set()
    matched = 0
    for index, item in enumerate(seq):
        if not (isinstance(item, CommentedMap) and isinstance(item.get("upstream"), str) and matches(item["upstream"])):
            continue
        matched += 1
        keys = list(item)
        if len(keys) < 2:
            raise RouteEditRefused(f"route {route} item {index} is not a block mapping; edit routes.yaml by hand")
        col = item.lc.key(keys[-1])[1]
        if "enabled" in item:
            line_no = item.lc.key("enabled")[0]
            found = _ENABLED_LINE.match(lines[line_no])
            if found is None or len(found.group("indent")) != item.lc.key("enabled")[1]:
                raise RouteEditRefused(f"route {route} item {index} has an unusual enabled line; edit routes.yaml by hand")
            if enabled:
                drops.add(line_no)
            else:
                replaces[line_no] = f"{found.group('indent')}enabled: false"
            continue
        if enabled:
            continue
        stop = starts[index + 1] if index + 1 < len(starts) else end
        while stop > starts[index] + 1 and _is_comment_or_blank(lines[stop - 1]):
            stop -= 1
        inserts[stop - 1] = " " * col + "enabled: false"
    out: list[str] = []
    for number, line in enumerate(lines):
        if number in drops:
            continue
        out.append(replaces.get(number, line))
        if number in inserts:
            out.append(inserts[number])
    return "\n".join(out), matched


def _comment_lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip().startswith("#")]


def _outside_edit_drift(before: str, after: str, route: str, cands: Sequence[Mapping[str, Any]]) -> str:
    """Return a refusal reason when the edit changed anything besides the route's candidates, else ''."""
    if _comment_lines(before) != _comment_lines(after):
        return f"the edit of {route} would move or drop comment lines; nothing written"
    try:
        old = yaml.safe_load(before)
        new = yaml.safe_load(after)
        expected = [
            {
                "upstream": c["upstream"], "provider": c["provider"], "image": bool(c["image"]),
                "efforts": (dict(c["efforts"]) if isinstance(c["efforts"], Mapping) else yaml.safe_load(c["efforts"])),
                **({"input_budget": int(c["input_budget"])} if c.get("input_budget") is not None else {}),
                **({"enabled": False} if c.get("enabled") is False else {}),
            }
            for c in cands
        ]
    except yaml.YAMLError as exc:
        return MSG.message("routes.render_unparsable", exc=exc)[:200]
    if not isinstance(old, dict) or not isinstance(old.get("routes"), dict):
        return MSG.message("routes.render_empty")
    old["routes"][route] = expected
    if new != old:
        return f"the edit of {route} would change routes.yaml outside that route's candidates; nothing written"
    return ""
