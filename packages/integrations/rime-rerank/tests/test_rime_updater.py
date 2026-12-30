"""Unit tests for Rime conditional asset updater and GitHub commit SHA probe."""

from __future__ import annotations

import io
from pathlib import Path
import socket
import ssl

import httpx
import pytest

from mpcore.fs import sha256_hex
from rime_rerank.rime import ConditionalAssetUpdater, github_commit_sha

_ASSET_URL = "https://assets.example.invalid/dictionary.yaml"
_PUBLIC = "8.8.8.8"


class _RawStream(httpx.SyncByteStream):
    def __init__(self, *chunks):
        self._chunks = chunks

    def __iter__(self):
        yield from self._chunks


def _updater(root: Path, handle, **kwargs) -> ConditionalAssetUpdater:
    return ConditionalAssetUpdater(
        root.resolve(),
        transport=httpx.MockTransport(handle),
        resolver=lambda _: [_PUBLIC],
        **kwargs,
    )


def test_asset_conditional_304_keeps_inode_and_bytes(tmp_path: Path) -> None:
    active = tmp_path / "dictionary.yaml"
    active.write_bytes(b"verified")
    initial = active.stat()

    def respond(request):
        assert request.headers["if-none-match"] == '"v1"'
        return httpx.Response(304, content=b"ignored")

    result = _updater(tmp_path, respond).update(active.name, _ASSET_URL, expected_sha256=sha256_hex(b"verified"), etag='"v1"')
    assert (result.status, result.etag) == ("not_modified", '"v1"')
    assert active.read_bytes() == b"verified"
    assert (active.stat().st_ino, active.stat().st_mtime_ns) == (initial.st_ino, initial.st_mtime_ns)
    assert list(tmp_path.iterdir()) == [active]


@pytest.mark.parametrize("old", [None, b"old"])
def test_asset_verifies_then_publishes(tmp_path: Path, old: bytes | None) -> None:
    active = tmp_path / "dictionary.yaml"
    if old is not None:
        active.write_bytes(old)

    def respond(request):
        assert "if-none-match" not in request.headers
        return httpx.Response(200, headers={"etag": '"v2"'}, stream=_RawStream(b"new"))

    result = _updater(tmp_path, respond).update(active.name, _ASSET_URL, expected_sha256=sha256_hex(b"new"), etag='"v1"')
    assert (result.status, result.etag) == ("updated", '"v2"')
    assert active.read_bytes() == b"new"


@pytest.mark.parametrize(("status", "body", "limit", "reason"), [
    (200, b"tampered", 100, "digest_mismatch"),
    (200, b"over limit", 2, "asset_too_large"),
    (304, b"", 100, "http_304"),
    (302, b"", 100, "http_302"),
])
def test_asset_rejections_leave_no_staging(tmp_path: Path, status: int, body: bytes, limit: int, reason: str) -> None:
    active = tmp_path / "dictionary.yaml"
    active.write_bytes(b"old")
    initial = active.stat()
    calls = []

    def respond(request):
        calls.append(request.url)
        return httpx.Response(status, headers={"Location": "https://other.example.invalid/"}, stream=_RawStream(body))

    result = _updater(tmp_path, respond, max_bytes=limit).update(active.name, _ASSET_URL, expected_sha256=sha256_hex(b"new"))
    assert (result.status, result.reason) == ("rejected", reason)
    assert len(calls) == 1
    assert active.read_bytes() == b"old"
    assert active.stat().st_ino == initial.st_ino
    assert list(tmp_path.iterdir()) == [active]


@pytest.mark.parametrize("start_missing", [False, True])
def test_asset_concurrent_winner_is_not_overwritten(tmp_path: Path, start_missing: bool) -> None:
    active = tmp_path / "dictionary.yaml"
    if not start_missing:
        active.write_bytes(b"old")

    def respond(_):
        active.write_bytes(b"concurrent winner")
        return httpx.Response(200, stream=_RawStream(b"verified"))

    result = _updater(tmp_path, respond).update(active.name, _ASSET_URL, expected_sha256=sha256_hex(b"verified"))
    assert result.reason == "active_asset_changed"
    assert active.read_bytes() == b"concurrent winner"


def test_asset_rejects_path_escape_and_private_egress(tmp_path: Path) -> None:
    root = tmp_path / "assets"
    root.mkdir()
    (root / "escape").symlink_to(tmp_path / "outside")
    updater = _updater(root, lambda _: pytest.fail("No HTTP request expected"))
    digest = sha256_hex(b"verified")
    with pytest.raises(ValueError, match="escapes|symlink"):
        updater.update("escape", _ASSET_URL, expected_sha256=digest)
    with pytest.raises(ValueError, match="egress"):
        updater.update("asset", "https://127.0.0.1/file", expected_sha256=digest)


@pytest.mark.parametrize("status", [200, 304])
def test_asset_pins_parent_before_http(tmp_path: Path, status: int) -> None:
    root = tmp_path.resolve() / "assets"
    parent, moved, outside = root / "nested", root / "moved", tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()
    (parent / "dictionary").write_bytes(b"old")
    outside_bytes = b"old" if status == 200 else b"untouched"
    (outside / "dictionary").write_bytes(outside_bytes)
    received = b"new" if status == 200 else b"old"

    def respond(request):
        assert request.headers.get("if-none-match") == ('"old"' if status == 304 else None)
        parent.rename(moved)
        parent.symlink_to(outside, target_is_directory=True)
        return httpx.Response(status, stream=_RawStream(received))

    result = _updater(root, respond).update(
        "nested/dictionary", _ASSET_URL, expected_sha256=sha256_hex(received), etag='"old"',
    )
    assert result.status == {200: "updated", 304: "not_modified"}[status]
    assert (moved / "dictionary").read_bytes() == received
    assert (outside / "dictionary").read_bytes() == outside_bytes
    assert sorted(entry.name for entry in outside.iterdir()) == ["dictionary"]


def test_asset_rejects_content_encoding_without_consuming_body(tmp_path: Path) -> None:
    class Unreadable(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("Encoded content must be rejected before the body is read.")

    def respond(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=Unreadable())

    result = _updater(tmp_path, respond).update("asset", _ASSET_URL, expected_sha256=sha256_hex(b"verified"))
    assert result.status == "rejected"
    assert not (tmp_path / "asset").exists()


def test_asset_stops_streaming_at_the_raw_byte_limit(tmp_path: Path) -> None:
    class Oversized(httpx.SyncByteStream):
        def __iter__(self):
            yield b"abc"
            yield b"def"
            pytest.fail("No read is allowed after the byte cap is exceeded.")

    def respond(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "Identity"}, stream=Oversized())

    result = _updater(tmp_path, respond, max_bytes=5).update("asset", _ASSET_URL, expected_sha256=sha256_hex(b"abcdef"))
    assert (result.status, result.reason) == ("rejected", "asset_too_large")
    assert not (tmp_path / "asset").exists()


@pytest.mark.parametrize("invalid", [b'"\xff"', b'"whitespace inside"', b'W/"a", "b"', b'"interior"quote"', b'*'])
def test_asset_ignores_non_ascii_or_malformed_etag(tmp_path: Path, invalid: bytes) -> None:
    active = tmp_path / "asset"
    active.write_bytes(b"verified")

    def respond(request):
        assert "if-none-match" not in request.headers
        return httpx.Response(200, headers=[(b"ETag", invalid)], stream=_RawStream(b"verified"))

    result = _updater(tmp_path, respond).update(
        "asset", _ASSET_URL, expected_sha256=sha256_hex(b"verified"), etag=invalid.decode("latin1"),
    )
    assert (result.status, result.etag) == ("updated", None)
    assert active.read_bytes() == b"verified"


def test_asset_invalid_304_etag_is_not_reused(tmp_path: Path) -> None:
    active = tmp_path / "asset"
    active.write_bytes(b"verified")

    def respond(request):
        assert request.headers["if-none-match"] == '"old"'
        return httpx.Response(304, headers=[(b"ETag", b'"\xff"')])

    result = _updater(tmp_path, respond).update(
        "asset", _ASSET_URL, expected_sha256=sha256_hex(b"verified"), etag='"old"',
    )
    assert (result.status, result.etag) == ("not_modified", None)


def test_asset_weak_ascii_etag_can_be_reused(tmp_path: Path) -> None:
    active = tmp_path / "asset"
    active.write_bytes(b"verified")

    def respond(request):
        assert request.headers["if-none-match"] == 'W/"old"'
        return httpx.Response(304, headers={"ETag": 'W/"new"'})

    result = _updater(tmp_path, respond).update(
        "asset", _ASSET_URL, expected_sha256=sha256_hex(b"verified"), etag='W/"old"',
    )
    assert (result.status, result.etag) == ("not_modified", 'W/"new"')


def test_unpinned_asset_ties_etag_to_recorded_digest(tmp_path: Path) -> None:
    active = tmp_path / "archive.zip"
    active.write_bytes(b"v1")
    seen = []

    def respond(request):
        seen.append(request.headers.get("if-none-match"))
        return httpx.Response(304) if seen[-1] == '"e1"' else httpx.Response(
            200, headers={"etag": '"e2"'}, stream=_RawStream(b"v2"))

    updater = _updater(tmp_path, respond)
    result = updater.update(active.name, _ASSET_URL, etag='"e1"', etag_sha256=sha256_hex(b"v1"))
    assert (result.status, result.etag, result.sha256) == ("not_modified", '"e1"', sha256_hex(b"v1"))
    result = updater.update(active.name, _ASSET_URL, etag='"e1"', etag_sha256=sha256_hex(b"other"))
    assert (result.status, result.etag, result.sha256) == ("updated", '"e2"', sha256_hex(b"v2"))
    assert seen == ['"e1"', None] and active.read_bytes() == b"v2"


def test_revalidate_absent_allows_304_only_when_target_stays_absent(tmp_path: Path) -> None:
    seen = []

    def respond_304(request):
        seen.append(request.headers.get("if-none-match"))
        return httpx.Response(304)

    updater = _updater(tmp_path, respond_304)
    digest = sha256_hex(b"archive-v1")
    result = updater.update("archive.zip", _ASSET_URL, etag='"e1"', etag_sha256=digest, revalidate_absent=True)
    assert (result.status, result.etag, result.sha256) == ("not_modified", '"e1"', digest)
    assert seen == ['"e1"'] and not (tmp_path / "archive.zip").exists()

    # Corrupt file on disk must never send If-None-Match even with revalidate_absent=True.
    (tmp_path / "archive.zip").write_bytes(b"corrupt")
    seen.clear()
    result = _updater(tmp_path, lambda req: (seen.append(req.headers.get("if-none-match")),
                                             httpx.Response(200, headers={"etag": '"e2"'}, stream=_RawStream(b"fresh")))[1]
                      ).update("archive.zip", _ASSET_URL, etag='"e1"', etag_sha256=digest, revalidate_absent=True)
    assert (result.status, result.etag, seen) == ("updated", '"e2"', [None])
    assert (tmp_path / "archive.zip").read_bytes() == b"fresh"


def test_unpinned_asset_rejects_empty_body(tmp_path: Path) -> None:
    result = _updater(tmp_path, lambda _: httpx.Response(200, stream=_RawStream(b""))).update("a", _ASSET_URL)
    assert (result.status, result.reason) == ("rejected", "empty_asset")
    assert list(tmp_path.iterdir()) == []


def test_asset_redirects_are_reapproved_and_keep_validators(tmp_path: Path) -> None:
    active = tmp_path / "asset"
    active.write_bytes(b"old")
    seen = []

    def respond(request):
        seen.append((request.url.host, request.headers.get("if-none-match")))
        if request.url.host == "assets.example.invalid":
            return httpx.Response(302, headers={"Location": "https://cdn.example.invalid/blob"})
        return httpx.Response(304)

    result = _updater(tmp_path, respond, max_redirects=2).update(
        "asset", _ASSET_URL, etag='"old"', etag_sha256=sha256_hex(b"old"))
    assert result.status == "not_modified"
    assert seen == [("assets.example.invalid", '"old"'), ("cdn.example.invalid", '"old"')]

    def loop(request):
        return httpx.Response(302, headers={"Location": "/again"})

    assert _updater(tmp_path, loop, max_redirects=2).update("asset", _ASSET_URL).reason == "redirect_limit"
    with pytest.raises(ValueError):
        ConditionalAssetUpdater(tmp_path, max_redirects=11)


def test_github_commit_sha_accepts_only_a_commit_id() -> None:
    def respond(body, status=200):
        def handle(request):
            assert request.url.path == "/repos/owner/repo/commits/main"
            assert request.headers["accept"] == "application/vnd.github.sha"
            return httpx.Response(status, content=body)
        return httpx.MockTransport(handle)

    resolver = lambda _: [_PUBLIC]  # noqa: E731
    assert github_commit_sha("owner/repo", "main", transport=respond(b"a" * 40 + b"\n"), resolver=resolver) == "a" * 40
    for body, status in ((b"a" * 39, 200), (b"<html>", 200), (b"a" * 40, 403), (b"x" * 300, 200)):
        assert github_commit_sha("owner/repo", "main", transport=respond(body, status), resolver=resolver) is None


def test_rime_default_transport_dials_only_validated_ip_and_keeps_tls_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    expected = "assets.example.invalid"
    body = b"verified"
    dns_queries, dials, tls_names = [], [], []
    sent = bytearray()
    raw = io.BytesIO(
        b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )

    def resolve(host, port, **kwargs):
        assert host == expected
        dns_queries.append(host)
        ip = _PUBLIC if len(dns_queries) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 0))]

    class Wire:
        def settimeout(self, timeout):
            pass

        def setsockopt(self, *option):
            pass

        def recv(self, count):
            return raw.read(count)

        def send(self, data):
            sent.extend(data)
            return len(data)

        def close(self):
            pass

    def dial(address, timeout, *, source_address):
        host, port = address
        if host == expected:
            host = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0]
        dials.append((host, port))
        assert host != "127.0.0.1", "Connection attempted to use a rebound address."
        return Wire()

    def wrap(context, sock, *, server_hostname):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        tls_names.append(server_hostname)
        return sock

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", dial)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    result = ConditionalAssetUpdater(tmp_path.resolve()).update("asset", _ASSET_URL, expected_sha256=sha256_hex(body))
    assert result.status == "updated"
    assert dns_queries == [expected]
    assert dials == [(_PUBLIC, 443)]
    assert tls_names == [expected]
    assert f"\r\nHost: {expected}\r\n".encode().lower() in sent.lower()
