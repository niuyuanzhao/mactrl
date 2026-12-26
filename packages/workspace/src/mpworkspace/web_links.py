"""Terminal http(s) links opened in the read-only preview: fetched by this machine into a cache.

The page cannot read cross-origin PDF or image bytes, so the server fetches them: GET only, no
cookies or credentials, the same request a local browser would make. Private and loopback
targets stay reachable on purpose (a dev server's build output on localhost is exactly what only
this machine can fetch); every hop is still validated by ``mpcore.http_guard`` with DNS
resolution and dialed through a pinned transport, so a name cannot re-resolve between the
check and the connection. Results: ``{abs, name}`` for a previewable file, ``{external, detail}``
when the page should open the link itself; a link that is not an http(s) file link raises
ValueError.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from mpcore.cache import EvictionEntry, select_evictions_under_budget
from mpcore.http_guard import EgressPolicy, create_pinned_transport, resolve_egress_url
from mpworkspace.ui_text import ui_text

WEB_LINK_SUBDIR = "weblinks"
WEB_LINK_MAX_BYTES = 64 * 1024 * 1024
WEB_LINK_KEEP_BYTES = 256 * 1024 * 1024
WEB_LINK_DEADLINE_SECONDS = 60.0
WEB_LINK_SOCKET_TIMEOUT_SECONDS = 15.0
WEB_LINK_MAX_REDIRECTS = 10
WEB_LINK_USER_AGENT = "Mozilla/5.0 (compatible; workspace-preview)"
_TMP_MAX_AGE_SECONDS = 3600.0
_NAME_MAX_BYTES = 180
_HEAD_BYTES = 1024
_CHUNK_BYTES = 1 << 16
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_HTML_HEAD = (b"<!doctype html", b"<html")
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

ResolverFn = Callable[[str], Sequence[str]]


def web_link_name(url: str) -> str:
    """Return the preview file name (last path segment, decoded once) of an http(s) file link."""
    if not isinstance(url, str) or not url:
        raise ValueError(ui_text("term.link.not_string"))
    if _CONTROL.search(url):
        raise ValueError(ui_text("term.link.control_chars"))
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        raise ValueError(ui_text("term.web.bad_url")) from None
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise ValueError(ui_text("term.web.http_only"))
    if parts.username is not None or parts.password is not None:
        raise ValueError(ui_text("term.web.credentials"))
    try:
        name = unquote(parts.path.rpartition("/")[2], encoding="utf-8", errors="strict")
    except UnicodeError:
        raise ValueError(ui_text("term.link.bad_encoding")) from None
    if _CONTROL.search(name):
        raise ValueError(ui_text("term.link.control_chars"))
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError(ui_text("term.web.no_name"))
    if len(name.encode("utf-8")) > _NAME_MAX_BYTES:
        stem, ext = os.path.splitext(name)
        keep = _NAME_MAX_BYTES - len(ext.encode("utf-8"))
        if keep < 1:
            raise ValueError(ui_text("term.web.name_too_long"))
        name = stem.encode("utf-8")[:keep].decode("utf-8", "ignore") + ext
    return name


def web_preview_verdict(name: str, content_type: str, head: bytes) -> str | None:
    """None when the fetched bytes fit the name's preview; otherwise a short reason to open externally."""
    if (content_type or "").lower() in _HTML_TYPES:
        return ui_text("term.web.is_page")
    if head.lstrip(b"\xef\xbb\xbf \t\r\n").lower().startswith(_HTML_HEAD):
        return ui_text("term.web.is_page")
    if name.lower().endswith(".pdf") and b"%PDF-" not in head[:_HEAD_BYTES]:
        return ui_text("term.web.not_pdf")
    return None


def sweep_flat_cache(directory: Path, max_bytes: int, *, tmp_max_age_s: float = _TMP_MAX_AGE_SECONDS,
                     now: float | None = None) -> int:
    """Drop stale ``.tmp-*`` leftovers, then evict least recently used files until under max_bytes."""
    if not directory.is_dir() or directory.is_symlink():
        return 0
    current = time.time() if now is None else now
    entries: list[EvictionEntry] = []
    removed = 0
    for child in directory.iterdir():
        try:
            info = child.lstat()
        except OSError:
            continue
        if child.name.startswith(".tmp-") or child.name.endswith(".tmp"):
            if current - info.st_mtime > tmp_max_age_s:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
            continue
        entries.append(EvictionEntry(path=child, size=info.st_size, last_used=max(info.st_atime, info.st_mtime)))
    for victim in select_evictions_under_budget(entries, max_bytes=max_bytes, now=current):
        try:
            victim.path.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def _external(detail: str) -> dict[str, Any]:
    return {"external": True, "detail": detail}


def _is_link_local_ip(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_link_local or addr.is_unspecified or addr.is_multicast


def _is_loopback_ip(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def _is_public_ip(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not (addr.is_private or addr.is_loopback or addr.is_link_local)


def fetch_web_link(
    url: str,
    cache_dir: Path,
    *,
    resolver: ResolverFn | None = None,
    allow_private: bool = True,
    blocked_loopback_ports: Collection[int] = (),
    max_bytes: int = WEB_LINK_MAX_BYTES,
    keep_bytes: int = WEB_LINK_KEEP_BYTES,
    deadline_s: float = WEB_LINK_DEADLINE_SECONDS,
    socket_timeout_s: float = WEB_LINK_SOCKET_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Fetch a terminal http(s) link into ``cache_dir/weblinks`` for the read-only preview (blocking)."""
    name = web_link_name(url)
    target_dir = Path(cache_dir) / WEB_LINK_SUBDIR
    blocked_ports = frozenset(int(p) for p in blocked_loopback_ports if isinstance(p, int) and p > 0)
    hop_allow_private = allow_private
    headers = {"User-Agent": WEB_LINK_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    deadline = clock() + deadline_s
    temp: Path | None = None
    current = url
    try:
        for hop in range(WEB_LINK_MAX_REDIRECTS + 1):
            policy = EgressPolicy(allow_private=hop_allow_private, allowed_schemes=frozenset({"http", "https"}))
            decision = resolve_egress_url(current, policy=policy, resolver=resolver, resolve_dns=True)
            if not decision.allowed or not decision.resolved_ips:
                return _external(ui_text("term.web.unreachable"))
            if any(_is_link_local_ip(ip) for ip in decision.resolved_ips):
                return _external(ui_text("term.web.unreachable"))
            if blocked_ports and decision.port in blocked_ports and any(_is_loopback_ip(ip) for ip in decision.resolved_ips):
                return _external(ui_text("term.web.unreachable"))
            if hop == 0 and all(_is_public_ip(ip) for ip in decision.resolved_ips):
                # Public URLs must never redirect into loopback or private LAN addresses (SSRF).
                hop_allow_private = False
            with httpx.Client(transport=create_pinned_transport(decision), follow_redirects=False,
                              timeout=httpx.Timeout(socket_timeout_s), trust_env=False) as client:
                with client.stream("GET", decision.url, headers=headers) as response:
                    if response.status_code in _REDIRECT_CODES and response.headers.get("location"):
                        current = urljoin(current, response.headers["location"])
                        continue
                    if not 200 <= response.status_code < 300:
                        return _external(ui_text("term.web.http_error", code=response.status_code))
                    declared = response.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > max_bytes:
                        return _external(ui_text("term.web.too_large"))
                    chunks = response.iter_bytes(_CHUNK_BYTES)
                    head = b""
                    for chunk in chunks:
                        head += chunk
                        if len(head) >= _HEAD_BYTES:
                            break
                    pending, head = head, head[:_HEAD_BYTES]
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    reason = web_preview_verdict(name, content_type, head)
                    if reason:
                        return _external(reason)
                    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    fd, temp_name = tempfile.mkstemp(prefix=".tmp-", dir=target_dir)
                    temp = Path(temp_name)
                    total = 0
                    with os.fdopen(fd, "wb") as handle:
                        for chunk in _chain(pending, chunks):
                            total += len(chunk)
                            if total > max_bytes:
                                return _external(ui_text("term.web.too_large"))
                            if clock() > deadline:
                                return _external(ui_text("term.web.timeout"))
                            handle.write(chunk)
                    break
        else:
            return _external(ui_text("term.web.unreachable"))
        final = target_dir / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]}-{name}"
        os.replace(temp, final)
        temp = None
    except (httpx.HTTPError, OSError, ValueError):
        return _external(ui_text("term.web.unreachable"))
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    sweep_flat_cache(target_dir, keep_bytes)
    return {"abs": str(final), "name": name}


def _chain(first: bytes, rest: Any) -> Any:
    """Yield the already-read head bytes, then the remaining response chunks."""
    if first:
        yield first
    yield from rest
