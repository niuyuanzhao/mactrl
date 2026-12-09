"""Response body rewrites applied by proxy name: code-server, CPA, Bifrost, service reload."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import functools
import hashlib
import json
import logging
import re
from urllib.parse import unquote

from mpworkspace.proxy import assets

_LOG = logging.getLogger(__name__)
_CODE_WORKBENCH_TAG = re.compile(assets.CODE_WORKBENCH_TAG_PATTERN)
_JS_MIMES = frozenset({"application/javascript", "text/javascript"})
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


def svc_reload_pinned_shell(body: bytes, csp_headers: Iterable[str] = ()) -> bool:
    """Return True for the pinned Bifrost shell bytes served with a framing-only upstream CSP."""
    if hashlib.sha256(body).hexdigest() != assets.BIFROST_DASHBOARD_HTML_SHA256:
        return False
    policies = [p.strip() for p in csp_headers if isinstance(p, str) and p.strip()]
    return all(p.lower() == "frame-ancestors 'none'" for p in policies)


def inject_bifrost_dashboard_boot(body: bytes, csp_headers: Iterable[str] = ()) -> bytes:
    """Map the pinned dashboard chunk to its patched URL via an import map; no-op on other builds."""
    if not svc_reload_pinned_shell(body, csp_headers):
        return body
    if body.count(assets.BIFROST_ENTRY_TAG) != 1 or assets.BIFROST_DASHBOARD_PATCH_URL.encode() in body:
        return body
    if b"importmap" in body:
        return body
    return body.replace(assets.BIFROST_ENTRY_TAG, assets.BIFROST_DASHBOARD_IMPORTMAP + assets.BIFROST_ENTRY_TAG, 1)


def patch_bifrost_dashboard_js(body: bytes) -> bytes:
    """Splice the auto-refresh hook into the pinned dashboard chunk; no-op unless every anchor matches."""
    if hashlib.sha256(body).hexdigest() != assets.BIFROST_DASHBOARD_SHA256:
        return body
    splices = list(assets.BIFROST_DASHBOARD_SPLICES)
    splices.append(assets.BIFROST_DASHBOARD_PROPS_SPLICE)
    # PDF export can activate several panels; poll only the selected tab.
    for tab in assets.BIFROST_DASHBOARD_TABS:
        anchor = b"active:Ie===`" + tab + b"`"
        splices.append((anchor, b"wsRefresh:ne===null&&Ie===`" + tab + b"`," + anchor))
    props_anchor = assets.BIFROST_DASHBOARD_PROPS_SPLICE[0]
    for anchor, _ in splices:
        expected = assets.BIFROST_DASHBOARD_PROPS_COUNT if anchor == props_anchor else 1
        if body.count(anchor) != expected:
            return body
    for anchor, replacement in splices:
        body = body.replace(anchor, replacement)
    return body + b"\n" + assets.BIFROST_DASHBOARD_REFRESH_JS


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

    @property
    def bifrost_shell(self) -> bool:
        """True for a GET of a pinned Bifrost SPA shell route."""
        return (self.name == "bifrost" and self.method == "GET"
                and self.path.rstrip("/") in assets.BIFROST_DASHBOARD_SHELLS)

    @property
    def bifrost_dashboard_js(self) -> bool:
        """True for a GET of the dedicated patched dashboard chunk URL."""
        return self.name == "bifrost" and self.method == "GET" and self.uri == assets.BIFROST_DASHBOARD_PATCH_URL

    def conditional_headers_to_drop(self, accept: str, dest: str) -> tuple[str, ...]:
        """Return request headers to drop so the upstream answers with a full, rewritable body."""
        if self.bifrost_shell or self.bifrost_dashboard_js:
            return _CONDITIONAL_HEADERS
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
        if self.name == "bifrost":
            return mime == "text/html" or (self.bifrost_dashboard_js and mime in _JS_MIMES)
        return self.name in assets.SVC_RELOAD_NAMES and mime == "text/html"

    @property
    def always_no_store(self) -> bool:
        """True when every response of this request must drop validators and send no-store."""
        return bool(self.cpa_seed_key) or self.bifrost_dashboard_js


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
    csp_headers: Iterable[str],
    body: bytes,
) -> RewriteResult:
    """Apply every rewrite selected by proxy name to a fully buffered upstream body."""
    csp = list(csp_headers)
    mime = _mime(content_type)
    no_store = req.always_no_store
    bifrost_rewriting = req.bifrost_dashboard_js
    plain_ok = bool(body) and not content_encoding
    svc_reload = False
    if status == 200 and plain_ok and mime == "text/html":
        if req.name == "bifrost":
            svc_reload = svc_reload_pinned_shell(body, csp)
        elif req.name in assets.SVC_RELOAD_NAMES:
            svc_reload = True
    if req.name == "bifrost" and status == 200 and plain_ok:
        if mime == "text/html":
            if req.bifrost_shell:
                patched = inject_bifrost_dashboard_boot(body, csp)
                bifrost_rewriting = bifrost_rewriting or patched != body
                body = patched
            body = inject_narrow_css(body)
        elif req.bifrost_dashboard_js and mime in _JS_MIMES:
            body = patch_bifrost_dashboard_js(body)
    if svc_reload:
        patched = inject_svc_reload(body)
        if patched != body:
            body = patched
            no_store = True
    if req.name == "cpa" and req.cpa_seed_key and status == 200 and plain_ok and mime == "text/html":
        body = seed_cpa_login(body, req.cpa_seed_key)
    if req.name == "code" and plain_ok and "text/html" in content_type.lower():
        body = inject_code(body)
    return RewriteResult(body=body, no_store=no_store or bifrost_rewriting, drop_integrity=bifrost_rewriting)
