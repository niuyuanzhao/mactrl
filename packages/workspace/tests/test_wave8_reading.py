"""Reading sync: /api/read identity and copy-group CAS, pointer, watch events, sweep, and legacy import."""

from __future__ import annotations

import asyncio
import builtins
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from types import SimpleNamespace

import pytest
from tornado import web
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.httputil import HTTPHeaders
from tornado.netutil import bind_sockets

import mpcore.fs
from mpcore.tmux import TmuxClient, TmuxTarget
from mpcore.watch import SseParser
from mpworkspace import reading as reading_module
from mpworkspace.app import BaseHandler, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.reading import ReadingService
from mpworkspace.reading_routes import handle_legacy_read, legacy_read_body
from mpworkspace.reading_migrate import main as migrate_main, migrate_legacy_reading
from mpworkspace.terminal import TerminalService

_ORIGIN = "https://workspace.example.invalid"
_TIMEOUT = 5
_LEGACY = "/test/legacy-read"


def _config(tmp_path: Path) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN},
        tmux_socket="workspace-test-" + tmp_path.name,
    )


class _Handler:
    """The two handler attributes the protocol reads: settings and request headers."""

    def __init__(self, service: ReadingService, site: str | None = "same-origin") -> None:
        self.settings = {"workspace_reading": service}
        self.request = SimpleNamespace(headers=HTTPHeaders({} if site is None else {"Sec-Fetch-Site": site}))

    async def __call__(self, payload, status=200):
        code, body = await handle_legacy_read(self, payload)
        assert code == status, body
        return json.loads(json.dumps(body))


@asynccontextmanager
async def _service(tmp_path: Path):
    config = _config(tmp_path)
    service = ReadingService(config)
    try:
        yield _Handler(service), service, config.docs_root
    finally:
        service.close()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tokens(path: Path) -> tuple[str, str]:
    st = path.stat()
    return f"{st.st_mtime_ns}-{st.st_size}", f"{st.st_dev}-{st.st_ino}-{st.st_mtime_ns}-{st.st_ctime_ns}-{st.st_size}"


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_legacy_body_detection():
    for body in ({"open": {}}, {"peek": {}}, {"save": {}}, {"trace": "x"}, {"close": True}, {"last": True},
                 {"close": False}):
        assert legacy_read_body(body) is True
    for body in ({"doc_key": "sha256:x", "pos": {}}, {}, [], "open", None, {"opened": True}):
        assert legacy_read_body(body) is False


def test_open_peek_and_last_report_identity_and_pointer(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            data = b"%PDF-1.7 first document"
            paper = _write(docs / "papers" / "a.pdf", data)
            _write(docs / "b.pdf", b"second document")
            _write(docs / "c.pdf", b"third document")
            assert await call({"last": True}) == {"rel": None}
            opened = await call({"open": {"rel": "papers/a.pdf", "name": "Paper A"}})
            ver, meta = _tokens(paper)
            assert opened == {"pos": None, "t": 0, "doc": _sha(data)[:20], "ver": ver, "meta": meta}
            assert await call({"last": True}) == {
                "rel": "papers/a.pdf", "name": "Paper A", "pos": None, "t": 0, "doc": _sha(data)[:20],
            }
            # peek and both no_ptr spellings read without taking over the last-opened pointer.
            assert (await call({"peek": {"rel": "b.pdf"}}))["doc"] == _sha(b"second document")[:20]
            await call({"open": {"rel": "b.pdf", "no_ptr": True}})
            await call({"open": {"rel": "c.pdf"}, "no_ptr": True})
            assert (await call({"last": True}))["rel"] == "papers/a.pdf"
            await call({"open": {"rel": "./b.pdf"}})
            assert await call({"last": True}) == {
                "rel": "b.pdf", "name": "b.pdf", "pos": None, "t": 0, "doc": _sha(b"second document")[:20],
            }
            # A path inside the root that does not exist yet still has a (path-keyed) position.
            missing = await call({"peek": {"rel": "later.pdf"}})
            assert missing == {"pos": None, "t": 0, "doc": None, "ver": None, "meta": None}

    asyncio.run(run())


async def _stale_write_rejected(call, rel: str) -> bool:
    """True when a write based on an older timestamp is refused and the newer position survives."""
    first = await call({"save": {"rel": rel, "pos": {"page": 1}}})
    second = await call({"save": {"rel": rel, "pos": {"page": 2}, "base": first["t"]}})
    stale = await call({"save": {"rel": rel, "pos": {"page": 9}, "base": first["t"]}})
    current = await call({"peek": {"rel": rel}})
    return (
        second.get("stale") is None
        and stale.get("stale") is True
        and stale["t"] == second["t"]
        and stale["pos"] == {"page": 2}
        and current["pos"] == {"page": 2}
        and current["t"] == second["t"]
    )


def test_save_is_server_side_cas_on_base(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            data = b"cas document"
            _write(docs / "cas.pdf", data)
            opened = await call({"open": {"rel": "cas.pdf"}})
            # base 0 (nothing seen yet) cannot be stale when nothing has been written.
            first = await call({"save": {"rel": "cas.pdf", "pos": {"page": 3}, "base": opened["t"]}})
            assert first == {"ok": True, "t": first["t"], "doc": _sha(data)[:20]} and first["t"] > 0
            second = await call({"save": {"rel": "cas.pdf", "pos": {"page": 4}, "base": first["t"]}})
            assert second["ok"] is True and second["t"] > first["t"]
            for base in (first["t"], second["t"] + 5000, 0):
                stale = await call({"save": {"rel": "cas.pdf", "pos": {"page": 1}, "base": base}})
                assert stale == {"ok": True, "stale": True, "t": second["t"], "pos": {"page": 4}, "doc": _sha(data)[:20]}
            # A base that is not a strict integer is ignored, as the wire protocol always did.
            unbased = await call({"save": {"rel": "cas.pdf", "pos": {"page": 5}, "base": True}})
            assert unbased["ok"] is True and "stale" not in unbased
            peek = await call({"peek": {"rel": "cas.pdf"}})
            assert peek["pos"] == {"page": 5} and peek["t"] == unbased["t"]
            _write(docs / "control.pdf", b"control document")
            assert await _stale_write_rejected(call, "control.pdf") is True

    asyncio.run(run())


def test_cas_negative_control_fails_when_base_is_ignored(tmp_path, monkeypatch):
    original = ReadingService.save_document

    async def ignore_base(self, rel, pos, **kwargs):
        kwargs["base"] = None
        return await original(self, rel, pos, **kwargs)

    monkeypatch.setattr(ReadingService, "save_document", ignore_base)

    async def run():
        async with _service(tmp_path) as (call, _, docs):
            _write(docs / "control.pdf", b"control document")
            assert await _stale_write_rejected(call, "control.pdf") is False

    asyncio.run(run())


def test_version_mismatch_by_content_and_by_source_version(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            path = _write(docs / "v.pdf", b"version one")
            opened = await call({"open": {"rel": "v.pdf"}})
            doc1, ver1 = opened["doc"], opened["ver"]
            saved = await call({"save": {"rel": "v.pdf", "pos": {"page": 2}, "base": 0, "doc": doc1, "ver": ver1}})
            assert saved["ok"] is True and "stale" not in saved
            _write(path, b"version two, longer")
            ver2 = _tokens(path)[0]
            doc2 = _sha(b"version two, longer")[:20]
            expected = {"ok": True, "stale": True, "t": saved["t"], "pos": {"page": 2}, "doc": doc2,
                        "version_mismatch": True, "ver": ver2}
            by_doc = await call({"save": {"rel": "v.pdf", "pos": {"page": 7}, "base": saved["t"], "doc": doc1, "ver": ver1}})
            assert by_doc == expected
            by_ver = await call({"save": {"rel": "v.pdf", "pos": {"page": 7}, "base": saved["t"], "ver": ver1}})
            assert by_ver == expected
            # A matching content identity wins over a stale source version (e.g. a touched file).
            accepted = await call({"save": {"rel": "v.pdf", "pos": {"page": 8}, "base": saved["t"], "doc": doc2, "ver": ver1}})
            assert accepted["ok"] is True and "stale" not in accepted and accepted["doc"] == doc2
            # A changed source is refused even when nothing was recorded yet.
            _write(docs / "fresh.pdf", b"fresh")
            fresh = await call({"save": {"rel": "fresh.pdf", "pos": {"page": 1}, "ver": "1-1"}})
            assert fresh == {"ok": True, "stale": True, "t": 0, "pos": None, "doc": _sha(b"fresh")[:20],
                             "version_mismatch": True, "ver": _tokens(docs / "fresh.pdf")[0]}

    asyncio.run(run())


def test_byte_identical_copies_share_one_position_and_split_on_divergence(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            same = b"identical bytes"
            a = _write(docs / "a.pdf", same)
            built = _write(docs / "build" / "a.pdf", same)
            _write(docs / "other.pdf", b"other bytes")
            first = await call({"save": {"rel": "a.pdf", "pos": {"page": 3}, "base": 0}})
            copy = await call({"peek": {"rel": "build/a.pdf"}})
            assert copy["pos"] == {"page": 3} and copy["t"] == first["t"] and copy["doc"] == first["doc"]
            assert (await call({"peek": {"rel": "other.pdf"}}))["pos"] is None
            # One CAS spans the copies: a write on one copy makes the other's old base stale.
            second = await call({"save": {"rel": "build/a.pdf", "pos": {"page": 5}, "base": first["t"]}})
            assert second["ok"] is True and "stale" not in second
            stale = await call({"save": {"rel": "a.pdf", "pos": {"page": 1}, "base": first["t"]}})
            assert stale["stale"] is True and stale["pos"] == {"page": 5} and stale["t"] == second["t"]

            # Rebuilding both copies to new identical content keeps the old shared position.
            rebuilt = b"identical bytes, rebuilt"
            _write(a, rebuilt)
            _write(built, rebuilt)
            for rel in ("a.pdf", "build/a.pdf"):
                peek = await call({"peek": {"rel": rel}})
                assert peek["pos"] == {"page": 5} and peek["t"] == second["t"] and peek["doc"] == _sha(rebuilt)[:20]
            third = await call({"save": {"rel": "a.pdf", "pos": {"page": 6}, "base": second["t"]}})
            assert (await call({"peek": {"rel": "build/a.pdf"}}))["t"] == third["t"]

            # A copy whose content diverges falls back to the position it last wrote itself,
            # and its next write no longer reaches the other copy.
            _write(built, b"diverged content")
            diverged = await call({"peek": {"rel": "build/a.pdf"}})
            assert diverged["pos"] == {"page": 5} and diverged["t"] == second["t"]
            fourth = await call({"save": {"rel": "build/a.pdf", "pos": {"page": 40}, "base": second["t"]}})
            assert fourth["ok"] is True and "stale" not in fourth
            after = await call({"peek": {"rel": "a.pdf"}})
            assert after["pos"] == {"page": 6} and after["t"] == third["t"]

    asyncio.run(run())


def test_dataless_file_is_never_opened_or_hashed(tmp_path, monkeypatch):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            placeholder = _write(docs / "cloud.pdf", b"bytes that must stay in the cloud")
            target = str(placeholder)
            real_stat = mpcore.fs.stat_passive

            def dataless(path):
                info = real_stat(path)
                return info.model_copy(update={"status": "dataless"}) if os.fspath(path) == target else info

            opened_paths = []
            real_os_open, real_open = os.open, builtins.open

            def record_os_open(path, *args, **kwargs):
                opened_paths.append(os.fspath(path))
                return real_os_open(path, *args, **kwargs)

            def record_open(file, *args, **kwargs):
                if isinstance(file, (str, bytes, os.PathLike)):
                    opened_paths.append(os.fsdecode(file))
                return real_open(file, *args, **kwargs)

            monkeypatch.setattr(mpcore.fs, "stat_passive", dataless)
            monkeypatch.setattr(reading_module, "stat_passive", dataless)
            monkeypatch.setattr(os, "open", record_os_open)
            monkeypatch.setattr(builtins, "open", record_open)
            ver, meta = _tokens(placeholder)
            opened = await call({"open": {"rel": "cloud.pdf"}})
            assert opened == {"pos": None, "t": 0, "doc": None, "ver": ver, "meta": meta}
            saved = await call({"save": {"rel": "cloud.pdf", "pos": {"page": 2}, "base": 0, "ver": ver}})
            assert saved["ok"] is True and saved["doc"] is None and "stale" not in saved
            assert (await call({"last": True}))["pos"] == {"page": 2}
            monkeypatch.undo()
            assert target not in opened_paths
            # Control: once hydrated, the same path is hashed and keeps its position under the content key.
            hydrated = await call({"peek": {"rel": "cloud.pdf"}})
            assert hydrated["doc"] == _sha(b"bytes that must stay in the cloud")[:20]
            assert hydrated["pos"] == {"page": 2} and hydrated["t"] == saved["t"]

    asyncio.run(run())


def test_content_hash_is_single_flight_memoized_and_bounded(tmp_path, monkeypatch):
    calls = []
    real_hash = reading_module._hash_regular

    def counting_hash(path, meta):
        calls.append(meta)
        time.sleep(0.2)  # Hold the first hash open so concurrent requests must join it.
        return real_hash(path, meta)

    monkeypatch.setattr(reading_module, "_hash_regular", counting_hash)

    async def run():
        async with _service(tmp_path) as (call, _, docs):
            path = _write(docs / "h.pdf", b"aaaaaaaaaa")
            peeks = await asyncio.gather(*(call({"peek": {"rel": "h.pdf"}}) for _ in range(5)))
            assert len(calls) == 1 and {peek["doc"] for peek in peeks} == {_sha(b"aaaaaaaaaa")[:20]}
            await call({"open": {"rel": "h.pdf"}})
            assert len(calls) == 1
            # In-place rewrite with identical size and mtime: ctime still moves, so it is re-hashed.
            stamp = path.stat().st_mtime_ns
            _write(path, b"bbbbbbbbbb")
            os.utime(path, ns=(stamp, stamp))
            assert (await call({"peek": {"rel": "h.pdf"}}))["doc"] == _sha(b"bbbbbbbbbb")[:20]
            assert len(calls) == 2
            # Atomic replacement with identical size and mtime is a new inode, never the old doc.
            staged = _write(docs / ".h.pdf.tmp", b"cccccccccc")
            os.utime(staged, ns=(stamp, stamp))
            os.replace(staged, path)
            assert (await call({"peek": {"rel": "h.pdf"}}))["doc"] == _sha(b"cccccccccc")[:20]
            assert len(calls) == 3
            _write(docs / "empty.pdf", b"")
            assert (await call({"peek": {"rel": "empty.pdf"}}))["doc"] is None
            monkeypatch.setattr(reading_module, "DOCUMENT_HASH_MAX_BYTES", 4)
            _write(docs / "large.pdf", b"more than four bytes")
            assert (await call({"peek": {"rel": "large.pdf"}}))["doc"] is None
            assert len(calls) == 3

    asyncio.run(run())


def test_close_clears_only_the_pointer_and_honours_if_rel(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            for name in ("a.pdf", "b.pdf"):
                _write(docs / name, name.encode())
            await call({"open": {"rel": "a.pdf"}})
            saved = await call({"save": {"rel": "a.pdf", "pos": {"page": 9}}})
            assert await call({"close": True, "if_rel": "b.pdf"}) == {"ok": True}
            assert (await call({"last": True}))["rel"] == "a.pdf"
            assert await call({"close": True, "if_rel": "./a.pdf"}) == {"ok": True}
            assert await call({"last": True}) == {"rel": None}
            peek = await call({"peek": {"rel": "a.pdf"}})
            assert peek["pos"] == {"page": 9} and peek["t"] == saved["t"]
            await call({"open": {"rel": "b.pdf"}})
            assert await call({"close": True}) == {"ok": True}
            assert await call({"last": True}) == {"rel": None}

    asyncio.run(run())


def test_last_clears_a_pointer_whose_file_vanished(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            path = _write(docs / "gone.pdf", b"soon gone")
            await call({"open": {"rel": "gone.pdf"}})
            path.unlink()
            assert await call({"last": True}) == {"rel": None}
            _write(path, b"soon gone")
            assert await call({"last": True}) == {"rel": None}

    asyncio.run(run())


def test_absolute_paths_follow_the_same_page_policy(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, service, _):
            outside = _write(tmp_path / "outside" / "paper.pdf", b"outside the root")
            (tmp_path / "alias").symlink_to(tmp_path / "outside", target_is_directory=True)
            aliased = f"abs:{tmp_path / 'alias' / 'paper.pdf'}"
            key = f"abs:{outside.resolve()}"
            for site in ("same-origin", "none", None):
                same_page = _Handler(service, site)
                opened = await same_page({"open": {"rel": aliased, "name": "Outside"}})
                assert opened["doc"] == _sha(b"outside the root")[:20]
            saved = await call({"save": {"rel": str(outside), "abs": True, "pos": {"page": 2}}})
            assert saved["ok"] is True
            assert await call({"last": True}) == {
                "rel": key, "name": "Outside", "pos": {"page": 2}, "t": saved["t"], "doc": opened["doc"],
            }
            # Defence in depth behind the ingress gate: other sites never resolve absolute paths.
            foreign = _Handler(service, "cross-site")
            assert await foreign({"peek": {"rel": aliased}}, status=400) == {"error": "bad_request", "detail": "rel"}
            assert await foreign({"save": {"rel": key, "pos": {"page": 1}}}, status=400) == {
                "error": "bad_request", "detail": "rel",
            }
            assert await foreign({"last": True}) == {"rel": None}
            assert (await call({"last": True}))["rel"] == key  # Not cleared by the refused reader.
            for missing in (f"abs:{tmp_path / 'outside' / 'none.pdf'}", f"abs:{tmp_path / 'outside'}", "abs:relative"):
                assert await call({"open": {"rel": missing}}, status=400) == {"error": "bad_request", "detail": "rel"}
            await call({"close": True, "if_rel": aliased})
            assert await call({"last": True}) == {"rel": None}
            await call({"open": {"rel": aliased}})
            outside.unlink()
            assert await call({"last": True}) == {"rel": None}

    asyncio.run(run())


def test_malformed_bodies_return_bad_request_details(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, _, docs):
            _write(docs / "a.pdf", b"a")
            (tmp_path / "outside.pdf").write_bytes(b"x")
            cases = [
                ({"open": {"rel": ""}}, "rel"),
                ({"open": {"rel": 5}}, "rel"),
                ({"peek": {"rel": "../outside.pdf"}}, "rel"),
                ({"open": {"rel": "bad\u0000name"}}, "rel"),
                ({"open": "a.pdf"}, "need open|save|close|last"),
                ({"save": {"pos": {}}}, "rel"),
                ({"save": {"rel": "a.pdf"}}, "pos"),
                ({"save": {"rel": "a.pdf", "pos": [1]}}, "pos"),
                ({"save": {"rel": "a.pdf", "pos": {"x": float("nan")}}}, "pos"),
                ({"save": {"rel": "a.pdf", "pos": {"blob": "x" * 4096}}}, "too_big"),
                ({"save": {"rel": "../outside.pdf", "pos": {}}}, "rel"),
                ({"close": True, "if_rel": ""}, "if_rel"),
                ({"close": True, "if_rel": 3}, "if_rel"),
                ({"close": True, "if_rel": None}, "if_rel"),
                ({"close": True, "if_rel": "nul\u0000"}, "if_rel"),
                ({"close": "true"}, "need open|save|close|last"),
                ({"last": 1}, "need open|save|close|last"),
                ({"trace": 5}, "need open|save|close|last"),
            ]
            for body, detail in cases:
                assert await call(body, status=400) == {"error": "bad_request", "detail": detail}, body
            # The size limit counts the default JSON separators, so a compact-fitting position can still be too big.
            spaced = {f"k{i}": i for i in range(360)}
            assert len(json.dumps(spaced, separators=(",", ":"))) <= 4096 < len(json.dumps(spaced))
            assert await call({"save": {"rel": "a.pdf", "pos": spaced}}, status=400) == {
                "error": "bad_request", "detail": "too_big",
            }
            assert (await call({"peek": {"rel": "a.pdf"}}))["pos"] is None

    asyncio.run(run())


def test_trace_logs_one_bounded_line(tmp_path, capsys):
    async def run():
        async with _service(tmp_path) as (call, _, _):
            assert await call({"trace": "restore ok\nforged line " + "x" * 400}) == {"ok": True}

    asyncio.run(run())
    lines = [line for line in capsys.readouterr().err.splitlines() if "readtrace" in line]
    assert len(lines) == 1
    assert lines[0].startswith("[workspace] readtrace restore ok\\nforged line ")
    assert lines[0].count("x") == 300 - len("restore ok\nforged line ")


def _rows(db: Path, sql: str) -> set:
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
    try:
        return set(conn.execute(sql).fetchall())
    finally:
        conn.close()


def test_sweep_drops_state_of_deleted_files_only(tmp_path, monkeypatch):
    async def run():
        async with _service(tmp_path) as (call, service, docs):
            same = b"identical copy bytes"
            keep = _write(docs / "keep.pdf", b"keep me")
            gone = _write(docs / "gone.pdf", b"soon deleted")
            copy1 = _write(docs / "copy1.pdf", same)
            _write(docs / "copy2.pdf", same)
            cloud = _write(docs / "cloud.pdf", b"bytes that stay in the cloud")
            outside = _write(tmp_path / "outside" / "abs.pdf", b"absolute document")
            for rel in ("keep.pdf", "gone.pdf", "copy1.pdf", "copy2.pdf", "never.pdf", f"abs:{outside}"):
                assert (await call({"save": {"rel": rel, "pos": {"rel": rel}}}))["ok"] is True
            await call({"open": {"rel": "gone.pdf"}})
            real_stat, target = mpcore.fs.stat_passive, str(cloud)

            def dataless(path):
                info = real_stat(path)
                return info.model_copy(update={"status": "dataless"}) if os.fspath(path) == target else info

            monkeypatch.setattr(mpcore.fs, "stat_passive", dataless)
            monkeypatch.setattr(reading_module, "stat_passive", dataless)
            assert (await call({"save": {"rel": "cloud.pdf", "pos": {"page": 1}}}))["doc"] is None
            db = docs.parent / "state" / "reading.sqlite3"
            conn = sqlite3.connect(db)
            try:
                with conn:
                    conn.execute("INSERT INTO reading_doc_link VALUES ('../escape.pdf', 'sha256:escape', 1)")
            finally:
                conn.close()
            gone.unlink()
            copy1.unlink()
            outside.unlink()
            opened_paths = []
            real_os_open, real_open = os.open, builtins.open

            def record_os_open(path, *args, **kwargs):
                opened_paths.append(os.fspath(path))
                return real_os_open(path, *args, **kwargs)

            def record_open(file, *args, **kwargs):
                if isinstance(file, (str, bytes, os.PathLike)):
                    opened_paths.append(os.fsdecode(file))
                return real_open(file, *args, **kwargs)

            monkeypatch.setattr(os, "open", record_os_open)
            monkeypatch.setattr(builtins, "open", record_open)
            dropped = await asyncio.to_thread(service.sweep_missing)
            monkeypatch.undo()
            assert target not in opened_paths
            # gone.pdf, copy1.pdf, never.pdf (path key), the absolute file, and the unresolvable link.
            assert dropped == 5
            links = {rel for (rel,) in _rows(db, "SELECT rel FROM reading_doc_link")}
            assert links == {"keep.pdf", "copy2.pdf", "cloud.pdf"}
            keys = {key for (key,) in _rows(db, "SELECT doc_key FROM reading_progress")}
            assert keys == {f"sha256:{_sha(b'keep me')}", f"sha256:{_sha(same)}", "cloud.pdf"}
            assert (await call({"peek": {"rel": "keep.pdf"}}))["pos"] == {"rel": "keep.pdf"}
            assert (await call({"peek": {"rel": "copy2.pdf"}}))["pos"] == {"rel": "copy2.pdf"}
            assert _rows(db, "SELECT rel FROM reading_pointer") == set()
            assert await asyncio.to_thread(service.sweep_missing) == 0
            assert keep.exists()

    asyncio.run(run())


def test_sweep_is_fenced_protects_open_tabs_and_spares_a_missing_root(tmp_path, monkeypatch):
    async def run():
        async with _service(tmp_path) as (call, service, docs):
            for name in ("raced.pdf", "tabbed.pdf", "kept.pdf"):
                _write(docs / name, name.encode())
            for name in ("raced.pdf", "tabbed.pdf", "kept.pdf"):
                await call({"save": {"rel": name, "pos": {"page": 1}}})
            tab_key = f"sha256:{_sha(b'tabbed.pdf')}"
            status, _ = await service.change_open_list({"action": "open", "rel": "tabbed.pdf", "doc_key": tab_key})
            assert status == 200
            (docs / "raced.pdf").unlink()
            (docs / "tabbed.pdf").unlink()
            original = ReadingService._vanished

            def racing(self, key, *, root_present):
                if key == "raced.pdf":
                    # A save lands between the sweep's observation and its delete.
                    self._store.transaction(lambda conn: conn.execute(
                        "UPDATE reading_doc_link SET t = t + 1 WHERE rel = 'raced.pdf'"))
                return original(self, key, root_present=root_present)

            monkeypatch.setattr(ReadingService, "_vanished", racing)
            assert await asyncio.to_thread(service.sweep_missing) == 1
            monkeypatch.undo()
            db = docs.parent / "state" / "reading.sqlite3"
            assert {rel for (rel,) in _rows(db, "SELECT rel FROM reading_doc_link")} == {"raced.pdf", "kept.pdf"}
            keys = {key for (key,) in _rows(db, "SELECT doc_key FROM reading_progress")}
            assert tab_key in keys  # An open tab still refers to the position of its vanished file.
            assert await asyncio.to_thread(service.sweep_missing) == 1  # The raced row goes on the next pass.

            # While the document root itself is unavailable nothing relative is judged missing.
            docs.rename(docs.parent / "docs-offline")
            assert await asyncio.to_thread(service.sweep_missing) == 0
            assert {rel for (rel,) in _rows(db, "SELECT rel FROM reading_doc_link")} == {"kept.pdf"}

    asyncio.run(run())


def test_watch_receives_successful_saves_only(tmp_path):
    async def run():
        async with _service(tmp_path) as (call, service, docs):
            data = b"watched"
            _write(docs / "w.pdf", data)
            subscription = service.subscribe_watch()
            try:
                first = await call({"save": {"rel": "w.pdf", "pos": {"page": 1}}})
                event = await subscription.get(timeout=_TIMEOUT)
                assert event.event == "pos"
                assert event.data == {"kind": "pos", "rel": "w.pdf", "t": first["t"], "doc": _sha(data)[:20],
                                      "pos": {"page": 1}}
                assert (await call({"save": {"rel": "w.pdf", "pos": {"page": 0}, "base": 1}}))["stale"] is True
                second = await call({"save": {"rel": "w.pdf", "pos": {"page": 2}, "base": first["t"]}})
                following = await subscription.get(timeout=_TIMEOUT)
                assert following.seq == event.seq + 1 and following.data["t"] == second["t"]
            finally:
                subscription.close()

    asyncio.run(run())


def _no_tmux(argv):
    pytest.fail(f"Unexpected tmux call in reading test: {argv!r}")


class _LegacyReadHandler(BaseHandler):
    """The wiring the composition root applies to POST /api/read for multiplexed bodies."""

    async def post(self) -> None:
        payload = self._json()
        if not legacy_read_body(payload):
            raise web.HTTPError(400)
        status, result = await handle_legacy_read(self, payload)
        self.set_status(status)
        self.write(result)


def test_http_gate_and_watch_stream_follow_saves(tmp_path):
    async def run():
        config = _config(tmp_path)
        terminal = TerminalService(config, tmux_client=TmuxClient(TmuxTarget(socket=config.tmux_socket), runner=_no_tmux))
        app = create_workspace_app(config, terminal_service=terminal)
        app.add_handlers(r".*", [(_LEGACY, _LegacyReadHandler)])
        sockets = bind_sockets(0, address="127.0.0.1")
        server = HTTPServer(app)
        server.add_sockets(sockets)
        http = AsyncHTTPClient(force_instance=True)
        base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        stream = None

        async def post(body, site="same-origin"):
            response = await http.fetch(
                base + _LEGACY, method="POST", body=json.dumps(body), raise_error=False, request_timeout=_TIMEOUT,
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": site},
            )
            return response.code, json.loads(response.body)

        try:
            data = b"served over http"
            _write(config.docs_root / "s.pdf", data)
            for site in ("cross-site", "same-site"):
                code, body = await post({"open": {"rel": "s.pdf"}}, site=site)
                assert code == 403 and body == 403  # The legacy plain-text body "403\n".
            assert await post({"last": True}) == (200, {"rel": None})
            events = asyncio.Queue()
            parser = SseParser()

            def collect(chunk):
                for event in parser.feed(chunk):
                    events.put_nowait(event)

            stream = http.fetch(HTTPRequest(
                base + "/api/read/watch?after=0", headers={"Sec-Fetch-Site": "same-origin"},
                streaming_callback=collect, request_timeout=30,
            ), raise_error=False)
            code, opened = await post({"open": {"rel": "s.pdf", "name": "Served"}})
            assert code == 200 and opened["doc"] == _sha(data)[:20]
            code, saved = await post({"save": {"rel": "s.pdf", "pos": {"page": 12}, "base": opened["t"],
                                               "doc": opened["doc"], "ver": opened["ver"]}})
            assert code == 200 and saved == {"ok": True, "t": saved["t"], "doc": opened["doc"]}
            event = await asyncio.wait_for(events.get(), _TIMEOUT)
            # Unnamed frame: browsers deliver it to EventSource.onmessage, which dispatches on kind.
            assert event.event is None and event.id == "1"
            assert json.loads(event.data) == {"kind": "pos", "rel": "s.pdf", "t": saved["t"], "doc": opened["doc"],
                                              "pos": {"page": 12}, "seq": 1}
            assert await post({"last": True}) == (200, {
                "rel": "s.pdf", "name": "Served", "pos": {"page": 12}, "t": saved["t"], "doc": opened["doc"],
            })
        finally:
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
            if stream is not None:
                await asyncio.gather(stream, return_exceptions=True)
            http.close()
            app.settings["workspace_pool"].shutdown()
            app.settings["workspace_files"].close()
            app.settings["workspace_reading"].close()

    asyncio.run(run())


# The legacy tr.db reading schema, verbatim from the legacy server's db() (tr is the translation cache).
_LEGACY_DDL = (
    "PRAGMA journal_mode=WAL",
    "CREATE TABLE IF NOT EXISTS tr (k TEXT PRIMARY KEY, v TEXT, t INTEGER, src TEXT)",
    "CREATE TABLE IF NOT EXISTS read_pos (rel TEXT PRIMARY KEY, v TEXT, t INTEGER)",
    "ALTER TABLE read_pos ADD COLUMN h TEXT",
    "CREATE INDEX IF NOT EXISTS read_pos_h ON read_pos(h)",
    "CREATE INDEX IF NOT EXISTS read_pos_t ON read_pos(t)",
    "CREATE TABLE IF NOT EXISTS read_ptr (k TEXT PRIMARY KEY, v TEXT, t INTEGER)",
    "CREATE TABLE IF NOT EXISTS preview_open (id TEXT PRIMARY KEY, rel TEXT UNIQUE NOT NULL, name TEXT NOT NULL, "
    "abs INTEGER NOT NULL DEFAULT 0, ord INTEGER NOT NULL, rev INTEGER NOT NULL DEFAULT 1, "
    "closed INTEGER NOT NULL DEFAULT 0, opened_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS preview_open_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)",
)
_SAME = b"shared paper bytes"
_FUTURE = int(time.time() * 1000) + 10**9


def _legacy_fixture(tmp_path: Path, *, b_t: int = 1500, abs_t: int = _FUTURE) -> tuple[Path, WorkspaceConfig, Path]:
    config = _config(tmp_path)
    docs = config.docs_root
    for rel, data in (("a.pdf", _SAME), ("build/a.pdf", _SAME), ("b.pdf", b"b bytes")):
        _write(docs / rel, data)
    outside = _write(tmp_path / "outside" / "o.pdf", b"outside bytes").resolve()
    legacy = tmp_path / "legacy" / "tr.db"
    legacy.parent.mkdir()
    conn = sqlite3.connect(legacy)
    try:
        for statement in _LEGACY_DDL:
            conn.execute(statement)
        with conn:
            conn.executemany("INSERT INTO read_pos(rel, v, t, h) VALUES (?, ?, ?, ?)", [
                ("a.pdf", '{"page": 3}', 1000, _sha(_SAME)),
                ("build/a.pdf", '{"page": 5}', 2000, _sha(_SAME)),
                ("./b.pdf", '{"page": 7}', b_t, None),
                ("../escape.pdf", '{"page": 1}', 1100, None),
                ("bad.pdf", "not json", 1200, None),
                (f"abs:{outside}", '{"page": 9}', abs_t, _sha(b"outside bytes")),
            ])
            pointer = json.dumps({"rel": "./b.pdf", "name": "B"})
            conn.execute("INSERT INTO read_ptr VALUES ('last', ?, 1600)", (pointer,))
            conn.executemany("INSERT INTO preview_open VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                (_sha(b"a.pdf")[:16], "a.pdf", "Paper A", 0, 1, 2, 0, 900, 1900),
                (_sha(f"abs:{outside}".encode())[:16], f"abs:{outside}", "Outside", 1, 2, 1, 0, 950, 950),
                (_sha(b"old.pdf")[:16], "old.pdf", "Old", 0, 3, 3, 1, 800, 1700),
            ])
            conn.executemany("INSERT INTO preview_open_meta VALUES (?, ?)", [("rev", "7"), ("migrated_ptr", "1")])
    finally:
        conn.close()
    return legacy, config, outside


def _dump(config: WorkspaceConfig) -> list[str]:
    conn = sqlite3.connect((config.state_dir / "reading.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        return [line for line in conn.iterdump() if "schema_migrations" not in line]
    finally:
        conn.close()


def _counts(read_pos, read_ptr, preview_open, *, dry_run=False):
    keys = ("rows", "imported", "unchanged", "skipped")
    return {"dry_run": dry_run, "read_pos": dict(zip(keys, read_pos)), "read_ptr": dict(zip(keys, read_ptr)),
            "preview_open": dict(zip(keys, preview_open))}


def test_migration_imports_legacy_state_once_and_reads_the_source_read_only(tmp_path):
    legacy, config, outside = _legacy_fixture(tmp_path)
    legacy.chmod(0o444)
    source = hashlib.sha256(legacy.read_bytes()).hexdigest()
    first = migrate_legacy_reading(legacy, config)
    assert first == _counts((6, 4, 0, 2), (1, 1, 0, 0), (3, 3, 0, 0))
    snapshot = _dump(config)
    again = migrate_legacy_reading(legacy, config)
    assert again == _counts((6, 0, 4, 2), (1, 0, 1, 0), (3, 0, 3, 0))
    assert _dump(config) == snapshot
    assert hashlib.sha256(legacy.read_bytes()).hexdigest() == source

    async def run():
        async with _service(tmp_path) as (call, service, _):
            for rel in ("a.pdf", "build/a.pdf"):
                peek = await call({"peek": {"rel": rel}})
                assert (peek["pos"], peek["t"]) == ({"page": 5}, 2000)
            assert (await call({"peek": {"rel": "b.pdf"}}))["pos"] == {"page": 7}
            assert (await call({"peek": {"rel": f"abs:{outside}"}}))["t"] == _FUTURE
            assert await call({"last": True}) == {
                "rel": "b.pdf", "name": "B", "pos": {"page": 7}, "t": 1500, "doc": _sha(b"b bytes")[:20],
            }
            listed = await service.list_open()
            assert [(item["id"], item["rel"], item["name"], item["ord"], item["abs"]) for item in listed["items"]] == [
                (_sha(b"a.pdf")[:16], "a.pdf", "Paper A", 1, False),
                (_sha(f"abs:{outside}".encode())[:16], f"abs:{outside}", "Outside", 2, True),
            ]
            assert listed["rev"] == 8 and listed["last_active_id"] == _sha(f"abs:{outside}".encode())[:16]
            _write(config.docs_root / "new.pdf", b"new")
            status, opened = await service.change_open_list({"action": "open", "rel": "new.pdf"})
            assert status == 200 and opened["item"]["ord"] == 4 and opened["rev"] == 9
            # The server clock continues strictly after every imported timestamp.
            assert (await call({"save": {"rel": "new.pdf", "pos": {"page": 1}}}))["t"] > _FUTURE

    asyncio.run(run())


def test_migration_never_overwrites_newer_rewrite_state(tmp_path):
    legacy, config, _ = _legacy_fixture(tmp_path, b_t=_FUTURE, abs_t=3000)

    async def prepare():
        async with _service(tmp_path) as (call, service, _):
            assert (await call({"save": {"rel": "a.pdf", "pos": {"page": 42}}}))["ok"] is True
            assert (await call({"save": {"rel": "b.pdf", "pos": {"page": 1}}}))["ok"] is True
            status, _ = await service.change_open_list({"action": "open", "rel": "a.pdf", "name": "Rewrite name"})
            assert status == 200

    asyncio.run(prepare())
    counts = migrate_legacy_reading(legacy, config)
    # a.pdf's link and the shared content row are newer in the rewrite; the a.pdf tab too.
    assert counts == _counts((6, 3, 1, 2), (1, 1, 0, 0), (3, 2, 1, 0))
    assert migrate_legacy_reading(legacy, config) == _counts((6, 0, 4, 2), (1, 0, 1, 0), (3, 0, 3, 0))

    async def check():
        async with _service(tmp_path) as (call, service, _):
            for rel in ("a.pdf", "build/a.pdf"):
                assert (await call({"peek": {"rel": rel}}))["pos"] == {"page": 42}
            # The legacy b.pdf position is newer than the rewrite's, so it wins.
            peek = await call({"peek": {"rel": "b.pdf"}})
            assert (peek["pos"], peek["t"]) == ({"page": 7}, _FUTURE)
            names = {item["rel"]: item["name"] for item in (await service.list_open())["items"]}
            assert names["a.pdf"] == "Rewrite name"

    asyncio.run(check())


def test_migration_dry_run_reports_without_writing(tmp_path):
    legacy, config, _ = _legacy_fixture(tmp_path)
    db = config.state_dir / "reading.sqlite3"
    rehearsal = migrate_legacy_reading(legacy, config, dry_run=True)
    assert not db.exists()
    assert rehearsal == {**migrate_legacy_reading(legacy, config), "dry_run": True}
    snapshot = _dump(config)
    assert migrate_legacy_reading(legacy, config, dry_run=True) == _counts(
        (6, 0, 4, 2), (1, 0, 1, 0), (3, 0, 3, 0), dry_run=True,
    )
    (tmp_path / "fresh").mkdir()
    other = _config(tmp_path / "fresh")
    ReadingService(other).close()
    before = _dump(other)
    assert migrate_legacy_reading(legacy, other, dry_run=True)["read_pos"]["imported"] == 4
    assert _dump(other) == before and _dump(config) == snapshot


def test_migration_cli_prints_counts_and_refuses_a_missing_source(tmp_path, capsys):
    legacy, config, _ = _legacy_fixture(tmp_path)
    args = ["--legacy-db", str(legacy), "--docs-root", str(config.docs_root), "--state-dir", str(config.state_dir),
            "--cache-dir", str(config.cache_dir)]
    assert migrate_main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == _counts((6, 4, 0, 2), (1, 1, 0, 0), (3, 3, 0, 0), dry_run=True)
    assert migrate_main(args) == 0
    assert json.loads(capsys.readouterr().out)["read_pos"]["imported"] == 4
    missing = ["--legacy-db", str(tmp_path / "absent.db"), *args[2:]]
    assert migrate_main(missing) == 2
    assert "legacy database not found" in capsys.readouterr().err


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="MP_PARITY_LEGACY_ROOT not set")
def test_migration_parity_probe_against_a_copy_of_the_legacy_database(tmp_path):
    source = Path(os.environ.get("MP_PARITY_LEGACY_READING_DB")
                  or Path.home() / "Library" / "Application Support" / "workspace" / "tr.db")
    if not source.is_file():
        pytest.skip(f"no legacy reading database at {source}")
    copy = tmp_path / "legacy" / "tr.db"
    copy.parent.mkdir()
    for suffix in ("", "-wal", "-shm"):
        if Path(f"{source}{suffix}").exists():
            shutil.copyfile(f"{source}{suffix}", f"{copy}{suffix}")
    conn = sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)
    try:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        expected = {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if table in tables else 0
                    for table in ("read_pos", "preview_open")}
        positions = []
        if "read_pos" in tables:
            positions = conn.execute("SELECT v, t, h FROM read_pos WHERE h IS NOT NULL").fetchall()
    finally:
        conn.close()
    config = _config(tmp_path)
    counts = migrate_legacy_reading(copy, config)
    for table, rows in expected.items():
        tally = counts[table]
        assert tally["rows"] == rows
        assert tally["imported"] + tally["unchanged"] + tally["skipped"] == rows
    again = migrate_legacy_reading(copy, config)
    assert all(again[table]["imported"] == 0 for table in ("read_pos", "read_ptr", "preview_open"))
    stored = {key: (pos, t) for key, pos, t in _rows(
        config.state_dir / "reading.sqlite3", "SELECT doc_key, pos, t FROM reading_progress")}
    for value, t, digest in positions:
        try:
            json.loads(value)
        except (TypeError, ValueError):
            continue
        if len(value.encode()) <= 4096 and type(t) is int and t > 0:
            assert stored[f"sha256:{digest}"][1] >= t
