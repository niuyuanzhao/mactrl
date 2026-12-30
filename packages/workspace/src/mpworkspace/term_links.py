"""Terminal file-link resolution with the legacy wire shape (pure parsing plus metadata checks).

``file://`` URIs accept only an empty or ``localhost`` authority. Paths may carry ``#L10C2`` or
``#L10-L20`` fragments, or ``:10:2`` suffixes (the suffix is stripped only when the full path does not exist
and the stripped one does). Relative links resolve against server-chosen bases (recent session
working directories, the window project, the pane directory), never client-supplied ones.
Results are ``{rel, name, line?, column?}`` inside the docs root or ``{abs, name, ...}`` outside.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat
from collections.abc import Sequence
from urllib.parse import unquote, urlsplit

from mpworkspace.ui_text import ui_text

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+-]*:")
_LINE_REF = re.compile(r"[^:/]+:[0-9]+(?::[0-9]+)?")
_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_FRAGMENT = re.compile(r"L([0-9]+)(?:C([0-9]+))?(?:-L?([0-9]+)(?:C[0-9]+)?)?\Z")
_POSITION_SUFFIX = re.compile(r"(.+?):([0-9]+)(?::([0-9]+))?\Z")


def _position(line: str, column: str | None, end_line: str | None = None) -> dict[str, int]:
    try:
        result = {"line": int(line)}
        if column is not None:
            result["column"] = int(column)
        if end_line is not None:
            result["end_line"] = int(end_line)
    except ValueError:
        raise ValueError(ui_text("term.link.bad_position")) from None
    if any(value < 1 for value in result.values()):
        raise ValueError(ui_text("term.link.position_positive"))
    if "end_line" in result and result["end_line"] < result["line"]:
        raise ValueError(ui_text("term.link.bad_position"))
    return result


def _decode(part: str) -> str:
    try:
        decoded = unquote(part, encoding="utf-8", errors="strict")
    except UnicodeError:
        raise ValueError(ui_text("term.link.bad_encoding")) from None
    if _CONTROL.search(decoded):
        raise ValueError(ui_text("term.link.control_chars"))
    return decoded


def _realpath(path: str) -> str:
    try:
        return os.path.realpath(path, strict=True)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, UnicodeError, RuntimeError):
        raise ValueError(ui_text("term.link.unresolvable")) from None


def resolve_file_uri(uri: str, root: str = "/") -> dict[str, str | int]:
    """Resolve a local absolute file URI to ``{rel, name, line?, column?}`` relative to root."""
    if not isinstance(uri, str):
        raise ValueError(ui_text("term.link.not_string"))
    if _CONTROL.search(uri):
        raise ValueError(ui_text("term.link.control_chars"))
    if _BAD_PERCENT.search(uri):
        raise ValueError(ui_text("term.link.bad_escape"))
    if not re.match(r"file:", uri, re.IGNORECASE):
        raise ValueError(ui_text("term.link.file_uri_only"))
    try:
        uri.encode("utf-8", errors="strict")
        parts = urlsplit(uri)
    except (ValueError, UnicodeError):
        raise ValueError(ui_text("term.link.bad_uri")) from None
    if parts.scheme.lower() != "file":
        raise ValueError(ui_text("term.link.file_uri_only"))
    if parts.netloc.lower() not in ("", "localhost"):
        raise ValueError(ui_text("term.link.remote_host"))
    if "?" in uri.partition("#")[0]:
        raise ValueError(ui_text("term.link.query"))
    if not parts.path.startswith("/"):
        raise ValueError(ui_text("term.link.not_absolute"))
    path = _decode(parts.path)
    if not os.path.isabs(path) or path.startswith("//"):
        raise ValueError(ui_text("term.link.not_local"))
    position: dict[str, int] = {}
    if "#" in uri:
        match = _FRAGMENT.fullmatch(_decode(parts.fragment))
        if match is None:
            raise ValueError(ui_text("term.link.bad_fragment"))
        position = _position(*match.groups())
    root_real = os.path.realpath(root)
    try:
        path_real = _realpath(path)
    except FileNotFoundError:
        try:
            os.lstat(path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, UnicodeError):
            raise ValueError(ui_text("term.link.unreachable")) from None
        else:
            raise ValueError(ui_text("term.link.missing"))
        match = _POSITION_SUFFIX.fullmatch(path)
        if match is None:
            raise ValueError(ui_text("term.link.missing")) from None
        stripped, line, column = match.groups()
        try:
            path_real = _realpath(stripped)
        except FileNotFoundError:
            raise ValueError(ui_text("term.link.missing")) from None
        if position:
            raise ValueError(ui_text("term.link.position_conflict"))
        position = _position(line, column)
    if os.path.commonpath((root_real, path_real)) != root_real:
        raise ValueError(ui_text("term.link.outside_root"))
    try:
        mode = os.stat(path_real).st_mode
    except (OSError, ValueError, UnicodeError):
        raise ValueError(ui_text("term.link.inaccessible")) from None
    if not stat.S_ISREG(mode):
        raise ValueError(ui_text("term.link.not_regular"))
    return {"rel": os.path.relpath(path_real, root_real), "name": os.path.basename(path_real), **position}


def resolve_path_link(target: str, bases: Sequence[str], root: str = "/") -> dict[str, str | int]:
    """Resolve a scheme-less path link against ordered absolute bases (first existing wins)."""
    if not isinstance(target, str) or not target:
        raise ValueError(ui_text("term.link.not_string"))
    if _CONTROL.search(target):
        raise ValueError(ui_text("term.link.control_chars"))
    if not _LINE_REF.fullmatch(target) and _SCHEME.match(target):
        raise ValueError(ui_text("term.link.not_path"))
    path, sep, fragment = target.partition("#")
    if not path:
        raise ValueError(ui_text("term.link.no_path"))
    usable = [base for base in bases if isinstance(base, str) and os.path.isabs(base)]
    spellings = [path]
    if "%" in path:
        try:
            decoded = unquote(path, encoding="utf-8", errors="strict")
        except UnicodeError:
            decoded = path
        if decoded != path and not _CONTROL.search(decoded):
            spellings.append(decoded)
    error: ValueError | None = None
    for spelling in spellings:
        if spelling.startswith("~"):
            spelling = os.path.expanduser(spelling)
        if os.path.isabs(spelling):
            candidates = [spelling]
        elif usable:
            candidates = [os.path.join(base, spelling) for base in usable]
        else:
            raise ValueError(ui_text("term.link.relative_needs_project"))
        for candidate in candidates:
            uri = Path(candidate).as_uri() + (sep + fragment if sep else "")
            try:
                return resolve_file_uri(uri, root)
            except ValueError as exc:
                error = exc
    raise error if error is not None else ValueError(ui_text("term.link.missing"))


def split_docs_root(found: dict[str, str | int], docs_root: str) -> dict[str, str | int]:
    """Turn a machine-root result into ``rel`` (inside docs_root) or ``abs`` (outside)."""
    result = dict(found)
    full = "/" + str(result.pop("rel"))
    root = os.path.realpath(docs_root)
    if full == root or full.startswith(root + os.sep):
        result["rel"] = os.path.relpath(full, root)
    else:
        result["abs"] = full
    return result
