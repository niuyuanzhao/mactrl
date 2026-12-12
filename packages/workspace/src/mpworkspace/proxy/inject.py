"""Response body rewrites applied by proxy name: code-server, CPA, Bifrost, service reload."""

from __future__ import annotations

from dataclasses import dataclass
import functools
import json
import logging
import re
from urllib.parse import unquote

from mpworkspace.proxy import assets

_LOG = logging.getLogger(__name__)
_CODE_WORKBENCH_TAG = re.compile(assets.CODE_WORKBENCH_TAG_PATTERN)
_CONDITIONAL_HEADERS = ("If-None-Match", "If-Modified-Since", "Range", "If-Range")
_HTML_SCRIPT_ESCAPES = {ord("<"): "\\u003c", ord(">"): "\\u003e", ord("&"): "\\u0026",
                        0x2028: "\\u2028", 0x2029: "\\u2029"}


def pop_query_param(uri: str, name: str) -> tuple[str, str]:
    """Remove every occurrence of a query parameter, keeping the rest verbatim; return (value, uri)."""
    path, sep, query = uri.partition("?")
    if not sep:
        return "", uri
    value = ""
    keep: list[str] = []
    for part in query.split("&"):
        key, _, raw = part.partition("=")
        if key == name:
            value = unquote(raw)
        elif part:
            keep.append(part)
    return value, path + ("?" + "&".join(keep) if keep else "")


def _insert_before(body: bytes, marker: bytes, blob: bytes, token: bytes) -> bytes:
    """Insert blob before the first case-insensitive marker unless token is already present."""
    if token in body:
        return body
    index = body.lower().find(marker)
    if index < 0:
        return body
    return body[:index] + blob + body[index:]


def inject_code_close(body: bytes) -> bytes:
    """Insert the code-server title-bar button script before </body> (idempotent)."""
    return _insert_before(body, b"</body>", assets.CODE_CLOSE_JS, b"ws-code-close")


@functools.cache
def _warn_unrecognized_workbench() -> None:
    _LOG.warning("code-server workbench tag not recognized; takeover runs without state seeding gate.")


def inject_code(body: bytes) -> bytes:
    """Gate the workbench module tag, add the takeover script on the workbench page, and add the buttons."""
    match = _CODE_WORKBENCH_TAG.search(body)
    if match:
        body = (body[:match.start()] + b'<script type="module" data-ws-gated="'
                + match.group(1) + b'"></script>' + body[match.end():])
    elif assets.CODE_WORKBENCH_CONFIG_MARKER in body and b"data-ws-gated=" not in body:
        _warn_unrecognized_workbench()
    if match or assets.CODE_WORKBENCH_CONFIG_MARKER in body:
        body = _insert_before(body, b"</body>", assets.CODE_TAKEOVER_JS, b"ws-code-takeover")
    return inject_code_close(body)


def inject_narrow_css(body: bytes) -> bytes:
    """Insert the Bifrost narrow-viewport stylesheet before </head> (idempotent)."""
    return _insert_before(body, b"</head>", assets.BIFROST_NARROW_CSS, b"ws-narrow-fix")


def inject_svc_reload(body: bytes) -> bytes:
    """Insert the service reload bridge script before </head> (idempotent)."""
    return _insert_before(body, b"</head>", assets.SVC_RELOAD_JS + b"\n", assets.SVC_RELOAD_TOKEN)


def inject_bifrost_refresh(body: bytes) -> bytes:
    """Insert the Bifrost dashboard auto-refresh hook before </head> (idempotent, any upstream build)."""
    return _insert_before(body, b"</head>", assets.BIFROST_REFRESH_JS + b"\n", assets.BIFROST_REFRESH_TOKEN)


def seed_cpa_login(body: bytes, key: str) -> bytes:
    """Insert the CPA auto-login script right after <head>; the key is JSON-encoded and script-safe."""
    if not key or b"<head>" not in body:
        return body
    literal = json.dumps(key).translate(_HTML_SCRIPT_ESCAPES).encode("ascii", "backslashreplace")
    seed = assets.CPA_LOGIN_SEED_HEAD + literal + assets.CPA_LOGIN_SEED_TAIL
    return body.replace(b"<head>", b"<head>" + seed, 1)


@dataclass(frozen=True)
class RewriteRequest:
    """Request facts that select response rewrites for one proxied exchange."""

    name: str
    method: str
    path: str
    uri: str
    cpa_seed_key: str | None = None

    def conditional_headers_to_drop(self, accept: str, dest: str) -> tuple[str, ...]:
        """Return request headers to drop so the upstream answers with a full, rewritable body."""
        page = "text/html" in accept.lower() or dest.strip().lower() in ("iframe", "document")
        if self.name in assets.SVC_RELOAD_NAMES and self.method == "GET" and page:
            return _CONDITIONAL_HEADERS
        if self.cpa_seed_key:
            return ("If-None-Match", "If-Modified-Since")
        return ()

    def wants_body(self, status: int, content_type: str, content_encoding: str | None) -> bool:
        """Return True when the response body must be buffered for a rewrite."""
        if content_encoding:
            return False
        mime = _mime(content_type)
        if self.name == "code":
            return "text/html" in content_type.lower()
        if status != 200:
            return False
        return self.name in assets.SVC_RELOAD_NAMES and mime == "text/html"

    @property
    def always_no_store(self) -> bool:
        """True when every response of this request must drop validators and send no-store."""
        return bool(self.cpa_seed_key)


@dataclass(frozen=True)
class RewriteResult:
    """Outcome of a body rewrite: new bytes and the cache-header consequences."""

    body: bytes
    no_store: bool
    drop_integrity: bool


def _mime(content_type: str) -> str:
    return content_type.partition(";")[0].strip().lower()


def rewrite_body(
    req: RewriteRequest,
    status: int,
    content_type: str,
    content_encoding: str | None,
    body: bytes,
) -> RewriteResult:
    """Apply every rewrite selected by proxy name to a fully buffered upstream body.

    Every injection anchors on markup all builds share (``</head>``, ``<head>``), never on hashes
    or minified bytes, so an upstream release can only make an injection redundant, not absent.
    """
    original = body
    mime = _mime(content_type)
    no_store = req.always_no_store
    plain_ok = bool(body) and not content_encoding
    if status == 200 and plain_ok and mime == "text/html" and req.name in assets.SVC_RELOAD_NAMES:
        scripted = body
        if req.name == "bifrost":
            body = inject_narrow_css(body)
            scripted = body
            body = inject_bifrost_refresh(body)
        body = inject_svc_reload(body)
        # A cached copy would keep serving yesterday's injected scripts after a workspace update.
        no_store = no_store or body != scripted
    if req.name == "cpa" and req.cpa_seed_key and status == 200 and plain_ok and mime == "text/html":
        body = seed_cpa_login(body, req.cpa_seed_key)
    if req.name == "code" and plain_ok and "text/html" in content_type.lower():
        body = inject_code(body)
    # Digests and byte ranges describe the upstream bytes; a rewritten body must not carry them.
    return RewriteResult(body=body, no_store=no_store, drop_integrity=body != original)
