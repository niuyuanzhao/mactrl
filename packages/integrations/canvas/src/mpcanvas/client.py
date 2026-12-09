"""Canvas LMS REST client shared by the ``canvas-api`` CLI, the ``canvas`` MCP server and local scripts.

The bearer token is attached only to pinned Canvas hosts (base URL scheme and port,
host in the stored allow list) and is dropped for the rest of a redirect chain as soon
as a hop leaves them (for example presigned storage URLs). Every hop also passes the
shared egress policy (HTTPS, public addresses, DNS-pinned transport). Token-management
and login routes are refused, and every message that may echo upstream text is scrubbed.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit

import httpx

from mpcore.http_guard import EgressDecision, EgressPolicy, ResolverFn, create_pinned_transport, resolve_egress_url
from mpcore.scoped_fs import open_scoped_directory, open_scoped_root

from . import store as _store
from .store import CanvasError, clear_token, token_fingerprint

__all__ = ["CanvasClient", "CanvasError", "clear_token", "save_token", "token_fingerprint"]

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 10
_JSON_LIMIT = 32 * 1024 * 1024
_ERROR_EXCERPT = 800
_USER_AGENT = "canvas-api-managed/1.0"
_PUBLIC_POLICY = EgressPolicy(allowed_schemes=frozenset({"https"}))
_LOOPBACK_POLICY = EgressPolicy(allow_private=True, allowed_schemes=frozenset({"http", "https"}))
_BLOCKED_PATH_RE = re.compile(r"(^|/)(tokens|oauth2?|login|logout|access_tokens)(/|$)", re.IGNORECASE)
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")
# RFC 8288 Link grammar: HTTPX's mapping drops duplicate relations and splits semicolons inside URIs.
_HTTP_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_LINK_PARAM = re.compile(rf';[ \t]*({_HTTP_TOKEN})(?:[ \t]*=[ \t]*("(?:[^"\\]|\\.)*"|{_HTTP_TOKEN}))?[ \t]*')
_LINK_TARGET = re.compile(r"[ \t]*<([^<>]*)>[ \t]*")


def _effective_port(url: str) -> int | None:
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None:
        return port
    return {"https": 443, "http": 80}.get(parts.scheme)


@dataclass(frozen=True)
class _Runtime:
    base_url: str
    hosts: frozenset[str]
    token: str = field(repr=False)

    def pinned(self, url: str) -> bool:
        parts = urlsplit(url)
        base = urlsplit(self.base_url)
        return (parts.scheme == base.scheme and (parts.hostname or "").lower() in self.hosts
                and _effective_port(url) == _effective_port(self.base_url))


def _encode_params(params: dict[str, Any] | None) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for key, value in (params or {}).items():
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            if item is None:
                continue
            pairs.append((str(key), "true" if item is True else "false" if item is False else str(item)))
    return pairs


def _validate_api_path(path: str, *, allow_graphql: bool = False) -> str:
    if not isinstance(path, str) or not path.strip():
        raise CanvasError("API path must be a non-empty string", code="bad_path")
    clean = path.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise CanvasError("API path contains control characters", code="bad_path")
    if "://" in clean or clean.startswith("//"):
        raise CanvasError("pass a relative Canvas API path like /api/v1/courses, not a full URL", code="bad_path")
    if not clean.startswith("/"):
        clean = "/" + clean
    route = urlsplit(clean).path
    if any(seg in (".", "..") for seg in route.split("/") if seg):
        raise CanvasError("API path must not contain dot segments", code="bad_path")
    if allow_graphql and route == "/api/graphql":
        return clean
    if not route.startswith("/api/v1/"):
        raise CanvasError("API path must start with /api/v1/", code="bad_path")
    if _BLOCKED_PATH_RE.search(route):
        raise CanvasError("token/auth management endpoints are blocked by canvas-api policy", code="blocked_path")
    return clean


def _next_link(headers: httpx.Headers) -> str | None:
    targets = []
    for value in headers.get_list("link"):
        cursor = 0
        while cursor < len(value):
            target = _LINK_TARGET.match(value, cursor)
            if target is None:
                raise CanvasError("Canvas returned a malformed pagination link", code="bad_response")
            cursor = target.end()
            params: dict[str, str] = {}
            while cursor < len(value) and value[cursor] == ";":
                param = _LINK_PARAM.match(value, cursor)
                if param is None:
                    raise CanvasError("Canvas returned a malformed pagination parameter", code="bad_response")
                key, raw = param.groups()
                raw = raw or ""
                decoded = re.sub(r"\\(.)", r"\1", raw[1:-1]) if raw.startswith('"') else raw
                params.setdefault(key.lower(), decoded)
                cursor = param.end()
            if "next" in params.get("rel", "").casefold().split() and "anchor" not in params and target.group(1):
                targets.append(target.group(1))
            if cursor == len(value):
                break
            if value[cursor] != ",":
                raise CanvasError("Canvas returned a malformed pagination link list", code="bad_response")
            cursor += 1
    if len(targets) > 1:
        raise CanvasError("Canvas pagination returned ambiguous next links", code="bad_response")
    return targets[0] if targets else None


def _contains_token(url: str, token: str) -> bool:
    text = url
    while True:
        if token in text:
            return True
        decoded = unquote(text)
        if decoded == text:
            return False
        text = decoded


def _check_transfer_url(url: str, label: str) -> None:
    parts = urlsplit(url)
    local = (_store.allow_insecure_localhost() and parts.scheme == "http"
             and (parts.hostname or "").lower() in _store.LOOPBACK_HOSTS)
    if parts.scheme != "https" and not local:
        raise CanvasError(f"{label} must use https://", code="bad_url")


def _json_or_text(raw: bytes, token: str) -> Any:
    text = _store.scrub_secret(raw.decode("utf-8", "replace"), token)
    try:
        return json.loads(text) if text.strip() else None
    except ValueError:
        return text


def _normalize_hosts(hosts: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    for host in hosts or ():
        clean = str(host).strip().lower().rstrip(".")
        if not _HOST_RE.fullmatch(clean):
            raise CanvasError(f"allowed host must be a bare hostname, got {host!r}", code="bad_config")
        if clean not in out:
            out.append(clean)
    return out


class CanvasClient:
    """Canvas REST client reading its token and pinned hosts from the private store."""

    def __init__(
        self, config_dir: Path | None = None, *, transport: httpx.BaseTransport | None = None,
        resolver: ResolverFn | None = None, _token_override: str | None = None,
        _base_url_override: str | None = None, _allowed_hosts_override: list[str] | None = None,
    ) -> None:
        self.config_dir = config_dir or _store.default_config_dir()
        self._transport = transport
        self._resolver = resolver
        self._token_override = _token_override
        self._base_url_override = _base_url_override
        self._allowed_hosts_override = _allowed_hosts_override

    def _runtime(self) -> _Runtime:
        if self._base_url_override is not None:
            base_url = _store.normalize_base_url(self._base_url_override)
            hosts = set(_normalize_hosts(self._allowed_hosts_override))
        else:
            cfg = _store.load_config(self.config_dir)
            if not cfg.get("base_url"):
                raise CanvasError(_store.NOT_CONFIGURED, code="not_configured")
            base_url = cfg["base_url"]
            hosts = {h.lower() for h in cfg.get("allowed_hosts", []) if h}
        hosts.add((urlsplit(base_url).hostname or "").lower())
        token = self._token_override if self._token_override is not None else _store._load_token(self.config_dir)
        return _Runtime(base_url, frozenset(hosts), token)

    def status(self, *, verify: bool = False) -> dict[str, Any]:
        """Describe store configuration and the token fingerprint; ``verify`` calls GET /api/v1/users/self."""
        cfg = _store.load_config(self.config_dir)
        out: dict[str, Any] = {
            "ok": True, "configured": False, "config_dir": str(self.config_dir),
            "base_url": cfg["base_url"], "allowed_hosts": cfg.get("allowed_hosts", []),
        }
        token_path = Path(self.config_dir) / "token"
        if not token_path.exists() and not token_path.is_symlink():
            out["hint"] = _store.SET_TOKEN_HINT
            return out
        token = _store._load_token(self.config_dir)
        out["configured"] = True
        out["token_fingerprint"] = token_fingerprint(token)
        for src, dst in (("user_id", "cached_user_id"), ("user_name", "cached_user_name"), ("updated_at", "updated_at")):
            if cfg.get(src) not in (None, ""):
                out[dst] = cfg[src]
        if verify:
            user = self.request("GET", "/api/v1/users/self", timeout=20).get("data")
            user = user if isinstance(user, dict) else {}
            out.update(verified=True, user_id=user.get("id"), user_name=user.get("name") or user.get("short_name") or "")
        return out

    def request(
        self, method: str, path: str, *, params: dict[str, Any] | None = None, json_body: Any = None,
        form_body: dict[str, Any] | None = None, paginate: bool = False, max_pages: int = 20,
        timeout: float = 60.0, allow_graphql: bool = False,
    ) -> dict[str, Any]:
        """Send one API request (or a bounded rel=next GET walk) and return a scrubbed result envelope."""
        verb = (method or "").strip().upper()
        if verb not in ("GET", "POST", "PUT", "DELETE", "PATCH"):
            raise CanvasError(f"unsupported HTTP method: {method}", code="bad_method")
        clean = _validate_api_path(path, allow_graphql=allow_graphql)
        if json_body is not None and form_body is not None:
            raise CanvasError("cannot specify both json_body and form_body", code="bad_request")
        rt = self._runtime()
        parsed = urlsplit(clean)
        pairs = parse_qsl(parsed.query, keep_blank_values=True) + _encode_params(params)
        if paginate and verb == "GET" and not any(key == "per_page" for key, _ in pairs):
            pairs.append(("per_page", "100"))
        url = rt.base_url + parsed.path + (f"?{urlencode(pairs)}" if pairs else "")
        body: dict[str, Any] = {}
        if json_body is not None:
            body = {"content": json.dumps(json_body, ensure_ascii=False).encode("utf-8"),
                    "headers": {"Content-Type": "application/json"}}
        elif form_body is not None:
            body = {"content": urlencode(_encode_params(form_body)).encode("utf-8"),
                    "headers": {"Content-Type": "application/x-www-form-urlencoded"}}
        if not paginate or verb != "GET":
            status, headers, raw = self._fetch(rt, verb, url, timeout=timeout, **body)
            return {"ok": True, "status": status, "data": _json_or_text(raw, rt.token),
                    "has_next": bool(self._pinned_next(rt, url, headers))}
        return self._paginate(rt, url, max_pages, timeout)

    def _paginate(self, rt: _Runtime, url: str, max_pages: int, timeout: float) -> dict[str, Any]:
        limit = max(1, min(int(max_pages or 20), 200))
        items: list[Any] = []
        pages, status, truncated = 0, 200, False
        visited: set[str] = set()
        current: str | None = url
        while current:
            if pages >= limit:
                truncated = True
                break
            if current in visited:
                raise CanvasError("Canvas pagination returned a loop", code="bad_response")
            visited.add(current)
            status, headers, raw = self._fetch(rt, "GET", current, timeout=timeout)
            pages += 1
            text = _store.scrub_secret(raw.decode("utf-8", "replace"), rt.token)
            try:
                page = json.loads(text) if text.strip() else []
            except ValueError:
                raise CanvasError("paginated endpoint did not return JSON", status=status, code="bad_response") from None
            if not isinstance(page, list):
                return {"ok": True, "status": status, "pages": pages, "data": page, "truncated": False}
            items.extend(page)
            current = self._pinned_next(rt, current, headers)
        return {"ok": True, "status": status, "pages": pages, "count": len(items), "truncated": truncated, "data": items}

    @staticmethod
    def _pinned_next(rt: _Runtime, current: str, headers: httpx.Headers) -> str | None:
        target = _next_link(headers)
        if not target:
            return None
        absolute = urljoin(current, target)
        return absolute if rt.pinned(absolute) else None

    def graphql(self, query: str, variables: dict[str, Any] | None = None, *, timeout: float = 60.0) -> dict[str, Any]:
        """POST a GraphQL query or mutation to /api/graphql."""
        if not isinstance(query, str) or not query.strip():
            raise CanvasError("GraphQL query must be non-empty", code="bad_request")
        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables
        return self.request("POST", "/api/graphql", json_body=payload, timeout=timeout, allow_graphql=True)

    def sessionless_launch(
        self, course_id: int | str, *, tool_id: int | str | None = None, launch_type: str = "course_navigation",
        url: str | None = None, assignment_id: int | str | None = None, timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Request a one-time LTI sessionless launch URL for a course external tool."""
        cid = str(course_id).strip()
        if not cid.isdigit():
            raise CanvasError("course_id must be numeric", code="bad_request")
        params: dict[str, Any] = {}
        if tool_id is not None:
            params["id"] = str(tool_id)
        if launch_type:
            params["launch_type"] = launch_type
        if url:
            params["url"] = url
        if assignment_id is not None:
            params["assignment_id"] = str(assignment_id)
        res = self.request("GET", f"/api/v1/courses/{cid}/external_tools/sessionless_launch", params=params, timeout=timeout)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        return {"ok": True, "status": res["status"], "id": data.get("id"), "name": data.get("name"), "url": data.get("url")}

    def download_file(
        self, dest_path: str | Path, *, file_id: int | str | None = None, course_id: int | str | None = None,
        url: str | None = None, overwrite: bool = False, within: Path | None = None, timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Stream a Canvas file (by id or download URL) to disk; ``within`` confines a relative path to a root."""
        if (file_id is not None) == bool(url):
            raise CanvasError("specify exactly one of file_id or url", code="bad_request")
        parent_fd, leaf, dest = self._open_destination(dest_path, within)
        try:
            if _lexists_at(parent_fd, leaf) and not overwrite:
                raise CanvasError(f"destination already exists: {dest} (set overwrite=True to replace)", code="exists")
            rt = self._runtime()
            meta_filename = ""
            if file_id is not None:
                fid = str(file_id).strip()
                cid = None if course_id is None else str(course_id).strip()
                if not fid.isdigit() or (cid is not None and not cid.isdigit()):
                    raise CanvasError("file_id and course_id must be numeric", code="bad_request")
                meta = self.request("GET", f"/api/v1/courses/{cid}/files/{fid}" if cid else f"/api/v1/files/{fid}",
                                    timeout=timeout).get("data") or {}
                if not isinstance(meta, dict) or not meta.get("url"):
                    raise CanvasError("Canvas file metadata did not include a download url", code="bad_response")
                target = str(meta["url"])
                meta_filename = str(meta.get("filename") or meta.get("display_name") or "")
            else:
                target = str(url).strip()
            _check_transfer_url(target, "download URL")
            total, digest, content_type = self._stream_download(rt, target, parent_fd, leaf, dest, overwrite, timeout)
        finally:
            os.close(parent_fd)
        return {"ok": True, "path": str(dest), "bytes": total, "sha256": digest,
                "filename": meta_filename or dest.name, "content_type": content_type}

    @staticmethod
    def _open_destination(dest_path: str | Path, within: Path | None) -> tuple[int, str, Path]:
        if within is None:
            dest = Path(os.path.expanduser(str(dest_path))).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            return os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY), dest.name, dest
        relative = Path(str(dest_path))
        parts = relative.parts
        if not parts or relative.is_absolute() or any(p in ("", ".", "..") for p in parts) or "\0" in str(dest_path):
            raise CanvasError("destination must be a relative path without '..'", code="bad_dest")
        root = Path(within)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root = root.resolve()
        try:
            root_fd = open_scoped_root(root)
            try:
                parent_fd = open_scoped_directory(tuple(parts[:-1]), dir_fd=root_fd, create=True)
            finally:
                os.close(root_fd)
        except (OSError, ValueError):
            raise CanvasError("destination escapes the downloads folder", code="bad_dest") from None
        return parent_fd, parts[-1], root.joinpath(*parts)

    def _stream_download(
        self, rt: _Runtime, target: str, parent_fd: int, leaf: str, dest: Path, overwrite: bool, timeout: float,
    ) -> tuple[int, str, str]:
        tmp = f".canvas-dl-{uuid.uuid4().hex}"
        hasher, total = hashlib.sha256(), 0
        try:
            with self._exchange(rt, "GET", target, authenticated=True, follow_redirects=True, timeout=timeout) as resp:
                if not 200 <= resp.status_code < 300:
                    raw = self._read(resp, 400, rt, truncate=True).decode("utf-8", "replace")
                    raise CanvasError(_store.scrub_secret(f"download HTTP {resp.status_code}: {raw}", rt.token),
                                      status=resp.status_code, code=f"http_{resp.status_code}")
                content_type = resp.headers.get("content-type", "")
                fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
                with os.fdopen(fd, "wb") as out:
                    for chunk in resp.iter_raw(65536):
                        out.write(chunk)
                        hasher.update(chunk)
                        total += len(chunk)
                    out.flush()
                    os.fsync(out.fileno())
            if overwrite:
                os.replace(tmp, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            else:
                try:
                    os.link(tmp, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                except FileExistsError:
                    raise CanvasError(f"destination already exists: {dest} (set overwrite=True to replace)",
                                      code="exists") from None
            os.fsync(parent_fd)
        except CanvasError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise CanvasError(_store.scrub_secret(f"download failed ({type(exc).__name__}): {exc}", rt.token),
                              code="download_error") from None
        finally:
            try:
                os.unlink(tmp, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        return total, hasher.hexdigest(), content_type

    def upload_file(
        self, endpoint: str, local_path: str | Path, *, name: str | None = None, content_type: str | None = None,
        on_duplicate: str | None = None, parent_folder_id: int | str | None = None,
        extra_params: dict[str, Any] | None = None, expected_sha256: str | None = None, timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Canvas three-step upload: form initiation, unauthenticated multipart transfer, GET confirmation."""
        clean_ep = _validate_api_path(endpoint)
        if not clean_ep.rstrip("/").endswith("/files"):
            raise CanvasError("upload endpoint must end with /files (e.g. /api/v1/courses/:id/files or "
                              ".../submissions/self/files)", code="bad_path")
        src = Path(os.path.expanduser(str(local_path))).resolve()
        if not src.is_file():
            raise CanvasError(f"local file not found: {src}", code="file_not_found")
        file_bytes = src.read_bytes()
        if expected_sha256 is not None:
            actual, wanted = hashlib.sha256(file_bytes).hexdigest(), expected_sha256.strip().lower()
            if actual != wanted:
                raise CanvasError(f"local file sha256 mismatch before upload: expected {wanted}, got {actual}",
                                  code="sha256_mismatch")
        upload_name = (name or src.name).strip()
        ctype = (content_type or mimetypes.guess_type(upload_name)[0] or "application/octet-stream").strip()
        step1: dict[str, Any] = {"name": upload_name, "size": len(file_bytes), "content_type": ctype}
        if on_duplicate:
            step1["on_duplicate"] = on_duplicate
        if parent_folder_id is not None:
            step1["parent_folder_id"] = str(parent_folder_id)
        step1.update({str(k): v for k, v in (extra_params or {}).items() if v is not None})

        setup = self.request("POST", clean_ep, form_body=step1, timeout=timeout).get("data")
        if not isinstance(setup, dict) or not setup.get("upload_url"):
            raise CanvasError("Canvas upload step 1 did not return upload_url", code="upload_failed")
        upload_url = str(setup["upload_url"])
        upload_params = setup.get("upload_params") or {}
        if not isinstance(upload_params, dict):
            raise CanvasError("Canvas upload step 1 returned non-dict upload_params", code="upload_failed")
        _check_transfer_url(upload_url, "Canvas upload_url")

        rt = self._runtime()
        files = {str(setup.get("file_param") or "file"): (upload_name, file_bytes, ctype)}
        fields = {str(k): str(v) for k, v in upload_params.items()}
        with self._exchange(rt, "POST", upload_url, authenticated=False, follow_redirects=False, timeout=timeout,
                            data=fields, files=files) as resp:
            status, location = resp.status_code, resp.headers.get("location")
            raw = self._read(resp, _JSON_LIMIT if 200 <= status < 300 else 600, rt, truncate=not 200 <= status < 300)
        if status in _REDIRECTS and location:
            confirm = urljoin(upload_url, location)
            if not rt.pinned(confirm):
                raise CanvasError("upload step 3 redirect pointed to non-pinned host", code="host_blocked")
            status, _, raw = self._fetch(rt, "GET", confirm, timeout=timeout)
        elif not 200 <= status < 300:
            raise CanvasError(_store.scrub_secret(f"upload step 2 HTTP {status}: {raw.decode('utf-8', 'replace')}", rt.token),
                              status=status, code=f"http_{status}")
        text = _store.scrub_secret(raw.decode("utf-8", "replace"), rt.token)
        try:
            file_obj = json.loads(text) if text.strip() else {}
        except ValueError:
            file_obj = {"raw_text": text[:400]}
        if not isinstance(file_obj, dict):
            file_obj = {"data": file_obj}
        return {
            "ok": True, "status": status, "file_id": file_obj.get("id"),
            "display_name": file_obj.get("display_name") or upload_name,
            "filename": file_obj.get("filename") or upload_name,
            "size": file_obj.get("size", len(file_bytes)),
            "content_type": file_obj.get("content-type") or file_obj.get("content_type") or ctype,
        }

    def _admit(self, rt: _Runtime, url: str) -> EgressDecision:
        if _contains_token(url, rt.token):
            raise CanvasError("refusing a request URL that embeds the Canvas token", code="host_blocked")
        host = (urlsplit(url).hostname or "").lower()
        local = _store.allow_insecure_localhost() and host in _store.LOOPBACK_HOSTS
        decision = resolve_egress_url(url, policy=_LOOPBACK_POLICY if local else _PUBLIC_POLICY, resolver=self._resolver)
        if not decision.allowed:
            raise CanvasError(f"refusing request blocked by egress policy ({decision.reason})", code="host_blocked")
        return decision

    @contextmanager
    def _exchange(
        self, rt: _Runtime, method: str, url: str, *, authenticated: bool, follow_redirects: bool, timeout: float,
        headers: dict[str, str] | None = None, **body: Any,
    ) -> Iterator[httpx.Response]:
        for _hop in range(_MAX_REDIRECTS + 1):
            decision = self._admit(rt, url)
            hdrs = {"Accept": "application/json", "User-Agent": _USER_AGENT, "Accept-Encoding": "identity", **(headers or {})}
            if authenticated and rt.pinned(url):
                hdrs["Authorization"] = f"Bearer {rt.token}"
            transport = self._transport or create_pinned_transport(decision)
            try:
                request = httpx.Request(method, url, headers=hdrs, extensions={"timeout": httpx.Timeout(timeout).as_dict()},
                                        **body)
                response = transport.handle_request(request)
            except Exception as exc:
                if self._transport is None:
                    transport.close()
                raise CanvasError(_store.scrub_secret(f"Canvas network error: {type(exc).__name__}: {exc}", rt.token),
                                  code="network_error") from None
            response.request = request
            status = response.status_code
            follow = follow_redirects and status in _REDIRECTS and (
                method == "GET" or (method == "POST" and status in (301, 302, 303)))
            if not follow:
                try:
                    yield response
                finally:
                    response.close()
                    if self._transport is None:
                        transport.close()
                return
            location = response.headers.get("location")
            response.close()
            if self._transport is None:
                transport.close()
            if not location:
                raise CanvasError(f"Canvas redirect (HTTP {status}) without a Location header", status=status,
                                  code=f"http_{status}")
            next_url = urljoin(url, location)
            authenticated = authenticated and rt.pinned(next_url)
            if method == "POST":
                method, body, headers = "GET", {}, None
            url = next_url
        raise CanvasError("Canvas redirect limit exceeded", code="too_many_redirects")

    @staticmethod
    def _read(response: httpx.Response, limit: int, rt: _Runtime, *, truncate: bool = False) -> bytes:
        body = bytearray()
        try:
            for chunk in response.iter_bytes():
                room = limit - len(body)
                if len(chunk) > room:
                    if not truncate:
                        raise CanvasError("Canvas response exceeds the byte limit", code="response_too_large")
                    body.extend(chunk[:room])
                    break
                body.extend(chunk)
        except httpx.HTTPError as exc:
            raise CanvasError(_store.scrub_secret(f"Canvas network error: {type(exc).__name__}: {exc}", rt.token),
                              code="network_error") from None
        return bytes(body)

    def _fetch(self, rt: _Runtime, method: str, url: str, *, timeout: float, **body: Any) -> tuple[int, httpx.Headers, bytes]:
        if not rt.pinned(url):
            raise CanvasError("refusing authenticated request to non-pinned host", code="host_blocked")
        with self._exchange(rt, method, url, authenticated=True, follow_redirects=True, timeout=timeout, **body) as resp:
            status, headers = resp.status_code, resp.headers
            ok = 200 <= status < 300
            raw = self._read(resp, _JSON_LIMIT if ok else _ERROR_EXCERPT, rt, truncate=not ok)
        if ok:
            return status, headers, raw
        if status == 401:
            message = "Canvas HTTP 401 Unauthorized (token expired or revoked). " + _store.SET_TOKEN_HINT
        else:
            message = _store.scrub_secret(f"Canvas HTTP {status}: {raw.decode('utf-8', 'replace')}", rt.token)
        raise CanvasError(message, status=status, code=f"http_{status}")


def _lexists_at(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def save_token(
    token: str, *, base_url: str | None = None, allowed_hosts: list[str] | None = None,
    config_dir: Path | None = None, verify: bool = True,
) -> dict[str, Any]:
    """Validate, optionally live-verify, and store a token; returns only its fingerprint and identity."""
    tok = (token or "").strip()
    if len(tok) < 16 or any(ch.isspace() for ch in tok):
        raise CanvasError("invalid Canvas API token format (must be non-empty, >=16 chars, no whitespace)", code="bad_token")
    directory = config_dir or _store.default_config_dir()
    current = _store.load_config(directory)
    base = _store.normalize_base_url(base_url or current.get("base_url"))
    inherited = current.get("allowed_hosts", []) if current.get("base_url") == base else []
    hosts = _normalize_hosts([urlsplit(base).hostname or "", *(allowed_hosts or []), *inherited])
    identity: dict[str, Any] = {}
    if verify:
        probe = CanvasClient(config_dir=directory, _token_override=tok, _base_url_override=base,
                             _allowed_hosts_override=hosts)
        data = probe.request("GET", "/api/v1/users/self", timeout=20).get("data")
        if not isinstance(data, dict) or not data.get("id"):
            raise CanvasError("Canvas /api/v1/users/self verification returned unexpected payload", code="verify_failed")
        identity = {"user_id": data.get("id"), "user_name": data.get("name") or data.get("short_name") or ""}
    stored = _store.ensure_private_dir(directory)
    _store._store_token(stored, tok, {"base_url": base, "allowed_hosts": hosts, **identity})
    return {"ok": True, "config_dir": str(stored), "base_url": base, "token_fingerprint": token_fingerprint(tok),
            "verified": verify, **identity}
