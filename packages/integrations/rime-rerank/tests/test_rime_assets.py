"""Conditional upstream updates, allowlisted extraction, overlay composition, and rollback (temp roots)."""

from __future__ import annotations

import io
import os
from pathlib import Path
import re
import zipfile

import httpx
import pytest

from mpcore.fs import sha256_hex
from rime_rerank.rime_assets import (
    PACKAGED_OVERLAY,
    AssetFetcher,
    Promotion,
    RimeAssetError,
    RimeAssets,
    StepLog,
    check_invariants,
    extract_allowlisted,
)
from rime_rerank.rime_config import RimeSettings, load_rime_settings

_PUBLIC = "8.8.8.8"
ICE_URL = "https://github.com/example/ice/archive/refs/heads/main.zip"
FROST_URL = "https://github.com/example/frost/archive/refs/heads/master.zip"
GRAMMAR_URL = "https://github.com/example/lm/releases/download/LTS/demo.gram"


def _zip(top: str, files: dict[str, bytes], *, stamp=(2026, 11, 1, 8, 0, 0), extra=()) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(zipfile.ZipInfo(f"{top}/", date_time=stamp), b"")
        for name, data in files.items():
            bundle.writestr(zipfile.ZipInfo(f"{top}/{name}", date_time=stamp), data)
        for info, data in extra:
            bundle.writestr(info, data)
    return buffer.getvalue()


ICE_FILES = {
    "cn_dicts/base.dict.yaml": b"ice base 150070\n",
    "cn_dicts/ice_only.dict.yaml": b"ice only\n",
    "en_dicts/en.dict.yaml": b"en\n",
    "opencc/emoji.txt": b"emoji\n",
    "lua/corrector.lua": b"-- upstream corrector\n",
    "lua/lunar.db": b"db",
    "lua/select_extended.lua": b"-- upstream version must lose to the overlay\n",
    "rime_ice.dict.yaml": b"name: rime_ice\n",
    "rime_ice.schema.yaml": b"schema: ice\n",
    "rime.lua": b"-- upstream rime.lua\n",
    "LICENSE": b"GPL-3.0 ice\n",
    "README.md": b"not allowlisted\n",
    "others/skip.yaml": b"not allowlisted\n",
}
FROST_FILES = {
    "cn_dicts/base.dict.yaml": b"frost base 41\n",
    "cn_dicts/41448.dict.yaml": b"frost extra\n",
    "cn_dicts/notes.txt": b"not a table\n",
    "rime_frost.schema.yaml": b"framework stays on ice\n",
    "LICENSE": b"GPL-3.0 frost\n",
}
ICE_ALLOWLIST = ["cn_dicts/*", "en_dicts/*", "opencc/*", "lua/*.lua", "lua/*.db", "rime_ice.dict.yaml",
                 "rime_ice.schema.yaml", "rime.lua", "LICENSE"]


class Upstream:
    """Fake GitHub: commit API, archive redirects to a codeload host, ETags, and a release asset."""

    def __init__(self) -> None:
        self.archives = {"ice": _zip("ice-main", ICE_FILES), "frost": _zip("frost-master", FROST_FILES)}
        self.grammar = b"octagram grammar bytes"
        self.commits = {"ice": "a" * 40, "frost": "b" * 40}
        self.commit_status = 200
        self.requests: list[tuple[str, str | None]] = []

    def etag(self, body: bytes) -> str:
        return f'"{sha256_hex(body)[:16]}"'

    def handle(self, request: httpx.Request) -> httpx.Response:
        url, inm = str(request.url), request.headers.get("if-none-match")
        self.requests.append((url, inm))
        match = re.fullmatch(r"https://api\.github\.com/repos/example/(\w+)/commits/\w+", url)
        if match:
            assert request.headers["accept"] == "application/vnd.github.sha"
            if self.commit_status != 200:
                return httpx.Response(self.commit_status)
            return httpx.Response(200, content=self.commits[match.group(1)].encode())
        for name, source in (("ice", ICE_URL), ("frost", FROST_URL)):
            if url == source:
                return httpx.Response(302, headers={"Location": f"https://codeload.github.com/example/{name}.zip"})
            if url == f"https://codeload.github.com/example/{name}.zip":
                return self._conditional(self.archives[name], inm)
        if url == GRAMMAR_URL:
            return httpx.Response(302, headers={"Location": "https://objects.example.net/demo.gram"})
        if url == "https://objects.example.net/demo.gram":
            return self._conditional(self.grammar, inm)
        return httpx.Response(404)

    def _conditional(self, body: bytes, inm: str | None) -> httpx.Response:
        if inm == self.etag(body):
            return httpx.Response(304, headers={"ETag": inm})
        return httpx.Response(200, headers={"ETag": self.etag(body)}, content=body)

    def downloads(self) -> list[str]:
        return [url for url, _ in self.requests if "codeload" in url or "objects" in url]


def _overlay(root: Path, page_size: int = 20) -> Path:
    files = {
        "context_pinyin.schema.yaml": "translator:\n  dictionary: rime_ice\nengine:\n  - lua_translator@generative_translator\n",
        "default.custom.yaml": f"patch:\n  menu/page_size: {page_size}\n",
        "context_pinyin.custom.yaml": "patch:\n  ascii_composer/switch_key:\n    Shift_L: noop\n    Shift_R: noop\n",
        "dicts/context_terms.dict.yaml": "---\nname: dicts/context_terms\n...\n",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def _settings(tmp_path: Path, *, dictionaries=True, grammar_sha=None, page_size=20) -> RimeSettings:
    overlay = _overlay(tmp_path / "overlay", page_size)
    data = {
        "rime_dir": str(tmp_path / "Rime"), "asset_root": str(tmp_path / "assets"),
        "source_dir": str(tmp_path / "state" / "source"), "overlay_dirs": [str(overlay)],
        "squirrel_app": str(tmp_path / "Squirrel.app"),
        "framework": {"url": ICE_URL, "github": {"repo": "example/ice", "branch": "main"},
                      "cache_name": "ice.zip", "vendor": "rime-ice", "allowlist": ICE_ALLOWLIST,
                      "mirror_dirs": ["cn_dicts", "en_dicts", "opencc"],
                      "copy_files": ["rime_ice.dict.yaml", "rime_ice.schema.yaml", "rime.lua", "LICENSE"],
                      "copy_dir_files": {"lua": ["*.lua", "*.db"]}},
        "grammar": {"url": GRAMMAR_URL, "cache_name": "demo.gram", "install_name": "demo.gram",
                    "sha256": grammar_sha},
        "protected_overlay": ["context_pinyin.schema.yaml", "default.custom.yaml", "context_pinyin.custom.yaml",
                              "lua/select_extended.lua", "lua/generative_processor.lua", "rime.lua"],
        "invariants": [
            {"path": "context_pinyin.schema.yaml",
             "contains": ["dictionary: rime_ice", "lua_translator@generative_translator"]},
            {"path": "default.custom.yaml", "min_int": {"key": "menu/page_size", "minimum": 20}},
            {"path": "context_pinyin.custom.yaml", "contains": ["Shift_L: noop", "Shift_R: noop"]},
        ],
        "deploy": {"managed_dirs": ["cn_dicts", "en_dicts", "opencc", "dicts", "lua"],
                   "managed_files": ["*.yaml", "*.lua", "LICENSE"], "preserve": ["installation.yaml", "user.yaml"]},
    }
    if dictionaries:
        data["dictionaries"] = {"url": FROST_URL, "github": {"repo": "example/frost", "branch": "master"},
                                "cache_name": "frost.zip", "vendor": "rime-frost",
                                "allowlist": ["cn_dicts/*.dict.yaml", "LICENSE"], "license_as": "LICENSE.rime-frost"}
    return RimeSettings.model_validate(data)


def _assets(settings: RimeSettings, upstream: Upstream, **kwargs) -> RimeAssets:
    return RimeAssets(settings, transport=httpx.MockTransport(upstream.handle), resolver=lambda _: [_PUBLIC], **kwargs)


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_first_update_composes_frost_over_ice_with_protected_overlay(tmp_path):
    settings, upstream, log = _settings(tmp_path), Upstream(), StepLog()
    _assets(settings, upstream).update_sources(log, dry_run=False)
    assert not log.failures and log.changed
    source = _tree(Path(settings.source_dir))
    assert source["cn_dicts/base.dict.yaml"] == b"frost base 41\n"  # frost replaces the ice table
    assert source["cn_dicts/ice_only.dict.yaml"] == b"ice only\n"   # ice-only tables are kept
    assert source["cn_dicts/41448.dict.yaml"] == b"frost extra\n"
    assert "cn_dicts/notes.txt" not in source and "README.md" not in source and "others/skip.yaml" not in source
    assert source["LICENSE"] == b"GPL-3.0 ice\n" and source["LICENSE.rime-frost"] == b"GPL-3.0 frost\n"
    assert source["lua/corrector.lua"] == b"-- upstream corrector\n" and source["lua/lunar.db"] == b"db"
    packaged = PACKAGED_OVERLAY
    assert source["rime.lua"] == (packaged / "rime.lua").read_bytes()
    assert source["lua/select_extended.lua"] == (packaged / "lua/select_extended.lua").read_bytes()
    assert source["lua/generative_processor.lua"] == (packaged / "lua/generative_processor.lua").read_bytes()
    assert source["dicts/context_terms.dict.yaml"].startswith(b"---")
    assert "skip protected overlay: rime.lua" in log.actions
    assert "rime_frost.schema.yaml" not in source
    vendor = Path(settings.asset_root) / "vendor"
    assert (vendor / "rime-ice" / "README.md").exists() is False and (vendor / "rime-frost" / "LICENSE").is_file()
    staging = Path(settings.asset_root) / "staging"
    assert (staging / "rime-ice.allowlist").read_text().count("\n") == 11
    assert "ice-main/README.md" in (staging / "rime-ice.entries").read_text()
    cache = Path(settings.asset_root) / "cache"
    assert not (cache / "ice.zip").exists() and not (cache / "frost.zip").exists()
    assert (cache / ".meta" / "ice.zip.json").is_file() and (cache / ".meta" / "frost.zip.json").is_file()


def test_second_update_skips_unchanged_upstream_without_rotation(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    vendor = Path(settings.asset_root) / "vendor" / "rime-ice"
    source = Path(settings.source_dir)
    before = (vendor.stat().st_ino, source.stat().st_ino)
    upstream.requests.clear()
    log = StepLog()
    _assets(settings, upstream).update_sources(log, dry_run=False)
    assert upstream.downloads() == []  # only the 40-byte commit probes went out
    assert [url for url, _ in upstream.requests] == [
        "https://api.github.com/repos/example/ice/commits/main",
        "https://api.github.com/repos/example/frost/commits/master"]
    assert (vendor.stat().st_ino, source.stat().st_ino) == before
    assert not (vendor.parent / "rime-ice.previous").exists()
    assert not log.changed and "source tree unchanged" in log.actions


def test_commit_gate_outage_falls_back_to_etag_revalidation(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    upstream.commit_status, upstream.requests = 403, []
    log = StepLog()
    _assets(settings, upstream).update_sources(log, dry_run=False)
    conditional = [(url, inm) for url, inm in upstream.requests if "codeload" in url]
    assert conditional == [("https://codeload.github.com/example/ice.zip", upstream.etag(upstream.archives["ice"])),
                           ("https://codeload.github.com/example/frost.zip", upstream.etag(upstream.archives["frost"]))]
    assert any("upstream commit unavailable" in warning for warning in log.warnings)
    assert "framework: upstream unchanged (HTTP 304), download skipped" in log.actions
    assert not log.changed
    assert not (Path(settings.asset_root) / "cache" / "ice.zip").exists()


def test_corrupt_cache_or_vendor_is_never_revalidated_or_trusted(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    cache = Path(settings.asset_root) / "cache" / "ice.zip"
    cache.write_bytes(b"truncated")  # stray corrupt download, same commit upstream
    upstream.requests.clear()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    ice = [(url, inm) for url, inm in upstream.requests if "/ice" in url and "commits" not in url]
    assert ice == [(ICE_URL, None), ("https://codeload.github.com/example/ice.zip", None)]
    assert not cache.exists()  # cleaned after extraction and promotion

    # Tampered extracted vendor tree also invalidates commit/ETag skipping.
    (Path(settings.asset_root) / "vendor" / "rime-ice" / "LICENSE").write_bytes(b"tampered\n")
    upstream.requests.clear()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    ice = [(url, inm) for url, inm in upstream.requests if "/ice" in url and "commits" not in url]
    assert ice == [(ICE_URL, None), ("https://codeload.github.com/example/ice.zip", None)]
    assert (Path(settings.asset_root) / "vendor" / "rime-ice" / "LICENSE").read_bytes() == b"GPL-3.0 ice\n"
    assert not cache.exists()


def test_new_upstream_commit_rotates_vendor_and_updates_source(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    upstream.archives["frost"] = _zip("frost-master", {**FROST_FILES, "cn_dicts/base.dict.yaml": b"frost v2\n"},
                                      stamp=(2026, 12, 1, 8, 0, 0))
    upstream.commits["frost"] = "c" * 40
    log = StepLog()
    _assets(settings, upstream).update_sources(log, dry_run=False)
    vendor = Path(settings.asset_root) / "vendor"
    assert (vendor / "rime-frost" / "cn_dicts" / "base.dict.yaml").read_bytes() == b"frost v2\n"
    assert (vendor / "rime-frost.previous" / "cn_dicts" / "base.dict.yaml").read_bytes() == b"frost base 41\n"
    assert not (vendor / "rime-ice.previous").exists()
    assert (Path(settings.source_dir) / "cn_dicts" / "base.dict.yaml").read_bytes() == b"frost v2\n"
    assert log.changed and "dictionaries: vendor rotated (rime-frost.previous kept)" in log.actions


def test_invariant_failure_leaves_vendor_and_source_untouched(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    before_source = _tree(Path(settings.source_dir))
    before_vendor = _tree(Path(settings.asset_root) / "vendor" / "rime-ice")
    upstream.archives["ice"] = _zip("ice-main", {**ICE_FILES, "rime_ice.dict.yaml": b"v2\n"},
                                    stamp=(2026, 12, 2, 8, 0, 0))
    upstream.commits["ice"] = "d" * 40
    (tmp_path / "overlay" / "default.custom.yaml").write_text("patch:\n  menu/page_size: 10\n", encoding="utf-8")
    with pytest.raises(RimeAssetError, match=r"menu/page_size .* must be >= 20 \(found: 10\)"):
        _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    assert _tree(Path(settings.source_dir)) == before_source
    assert _tree(Path(settings.asset_root) / "vendor" / "rime-ice") == before_vendor
    assert not Path(f"{settings.source_dir}.candidate").exists()
    assert not (Path(settings.asset_root) / "cache" / "ice.zip").exists()
    # Metadata was not advanced to the unpromoted commit, so fixing the overlay downloads and promotes v2.
    (tmp_path / "overlay" / "default.custom.yaml").write_text("patch:\n  menu/page_size: 20\n", encoding="utf-8")
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    assert (Path(settings.asset_root) / "vendor" / "rime-ice" / "rime_ice.dict.yaml").read_bytes() == b"v2\n"


class _FailOnSource(Promotion):
    def promote(self, candidate, target):
        if target.name == "source":
            raise OSError(28, "No space left on device")
        super().promote(candidate, target)


def test_failed_promotion_rolls_back_rotated_vendors(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    before_source = _tree(Path(settings.source_dir))
    vendor = Path(settings.asset_root) / "vendor"
    before_vendor = _tree(vendor / "rime-ice")
    upstream.archives["ice"] = _zip("ice-main", {**ICE_FILES, "cn_dicts/ice_only.dict.yaml": b"v2\n"},
                                    stamp=(2026, 12, 3, 8, 0, 0))
    upstream.commits["ice"] = "e" * 40
    with pytest.raises(RimeAssetError, match="promotion failed .*rolled back"):
        _assets(settings, upstream, promotion_factory=_FailOnSource).update_sources(StepLog(), dry_run=False)
    assert _tree(vendor / "rime-ice") == before_vendor
    assert _tree(Path(settings.source_dir)) == before_source
    assert sorted(p.name for p in vendor.iterdir()) == ["rime-frost", "rime-ice"]


def test_without_dictionary_overlay_the_framework_tables_are_used(tmp_path):
    settings, upstream = _settings(tmp_path, dictionaries=False), Upstream()
    log = StepLog()
    _assets(settings, upstream).update_sources(log, dry_run=False)
    source = _tree(Path(settings.source_dir))
    assert source["cn_dicts/base.dict.yaml"] == b"ice base 150070\n" and "LICENSE.rime-frost" not in source
    assert not any("frost" in url for url, _ in upstream.requests)


def test_update_dicts_requires_existing_framework_vendor(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    with pytest.raises(RimeAssetError, match="vendor copy .* is missing"):
        _assets(settings, upstream).update_sources(StepLog(), dry_run=False, fetch_framework=False)
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False)
    upstream.requests.clear()
    _assets(settings, upstream).update_sources(StepLog(), dry_run=False, fetch_framework=False)
    assert all("ice" not in url for url, _ in upstream.requests)


def test_grammar_installs_directly_without_cache_copy_then_skips(tmp_path):
    upstream = Upstream()
    settings = _settings(tmp_path, grammar_sha=sha256_hex(upstream.grammar))
    legacy_cache = Path(settings.asset_root) / "cache" / "demo.gram"
    legacy_cache.parent.mkdir(parents=True)
    legacy_cache.write_bytes(b"stale duplicate")
    log = StepLog()
    _assets(settings, upstream).update_grammar(log, dry_run=False)
    target = Path(settings.rime_dir) / "demo.gram"
    assert target.read_bytes() == upstream.grammar and log.changed
    assert not legacy_cache.exists()  # no duplicate grammar kept in cache_dir
    inode = target.stat().st_ino
    upstream.requests.clear()
    log = StepLog()
    _assets(settings, upstream).update_grammar(log, dry_run=False)
    assert upstream.requests[-1] == ("https://objects.example.net/demo.gram", upstream.etag(upstream.grammar))
    assert target.stat().st_ino == inode and not log.changed
    target.unlink()  # deployed copy missing: re-download unconditionally without If-None-Match
    upstream.requests.clear()
    log = StepLog()
    _assets(settings, upstream).update_grammar(log, dry_run=False)
    assert upstream.requests[-1] == ("https://objects.example.net/demo.gram", None)
    assert target.read_bytes() == upstream.grammar and log.changed
    assert not legacy_cache.exists()


def test_housekeep_removes_legacy_cached_downloads_and_keeps_meta(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    assets = _assets(settings, upstream)
    assets.update_sources(StepLog(), dry_run=False)
    assets.update_grammar(StepLog(), dry_run=False)
    for name in ("ice.zip", "frost.zip", "demo.gram"):
        (assets.cache_dir / name).write_bytes(b"legacy download")
        (assets.cache_dir / f".{name}.lock").write_bytes(b"")
    dry_log = StepLog()
    assets.housekeep(dry_log, dry_run=True)
    assert not dry_log.changed and (assets.cache_dir / "demo.gram").exists()
    assert any("removed cached downloads ice.zip, frost.zip, demo.gram" in a for a in dry_log.actions)

    log = StepLog()
    assets.housekeep(log, dry_run=False)
    assert log.changed
    for name in ("ice.zip", "frost.zip", "demo.gram"):
        assert not (assets.cache_dir / name).exists()
        assert not (assets.cache_dir / f".{name}.lock").exists()
        assert (assets.cache_dir / ".meta" / f"{name}.json").is_file()


def test_grammar_pin_mismatch_is_rejected_and_installed_copy_kept(tmp_path):
    upstream = Upstream()
    settings = _settings(tmp_path, grammar_sha=sha256_hex(b"different"))
    target = Path(settings.rime_dir) / "demo.gram"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"installed")
    with pytest.raises(RimeAssetError, match="digest_mismatch"):
        _assets(settings, upstream).update_grammar(StepLog(), dry_run=False)
    assert target.read_bytes() == b"installed"
    assert not (Path(settings.asset_root) / "cache" / "demo.gram").exists()


def test_dry_run_sends_nothing_and_writes_nothing(tmp_path):
    settings, upstream = _settings(tmp_path), Upstream()
    log = StepLog()
    assets = _assets(settings, upstream)
    assets.update_sources(log, dry_run=True)
    assets.update_grammar(log, dry_run=True)
    assert upstream.requests == [] and not Path(settings.asset_root).exists() and not log.changed
    assert any(action.startswith(f"framework: fetch {ICE_URL}") for action in log.actions)


def test_extraction_rejects_traversal_symlinks_and_empty_allowlist(tmp_path):
    def archive(extra):
        path = tmp_path / "bad.zip"
        path.write_bytes(_zip("top", {"cn_dicts/a.dict.yaml": b"a"}, extra=extra))
        return path

    link = zipfile.ZipInfo("top/cn_dicts/link.dict.yaml")
    link.external_attr = (0o120777 << 16)
    cases = [
        ([(zipfile.ZipInfo("top/cn_dicts/../../escape.dict.yaml"), b"x")], "escapes"),
        ([(link, b"/etc/passwd")], "symlink"),
        ([(zipfile.ZipInfo("other/cn_dicts/b.dict.yaml"), b"x")], "single top-level"),
    ]
    for extra, message in cases:
        with pytest.raises(RimeAssetError, match=message):
            extract_allowlisted(archive(extra), ["cn_dicts/*"], tmp_path / "out", tmp_path / "audit")
        assert not (tmp_path / "escape.dict.yaml").exists()
    with pytest.raises(RimeAssetError, match="did not contain allowlisted"):
        extract_allowlisted(archive([]), ["nothing/*"], tmp_path / "out", tmp_path / "audit")
    (tmp_path / "junk.zip").write_bytes(b"not a zip")
    with pytest.raises(RimeAssetError, match="not a valid zip"):
        extract_allowlisted(tmp_path / "junk.zip", ["*"], tmp_path / "out", tmp_path / "audit")


def test_fetcher_rejects_redirect_to_private_address(tmp_path):
    def handle(request):
        if request.url.host == "github.com":
            return httpx.Response(302, headers={"Location": "https://internal.example/"})
        pytest.fail("A private redirect target must not be contacted.")

    settings = _settings(tmp_path)
    fetcher = AssetFetcher(Path(settings.asset_root) / "cache", transport=httpx.MockTransport(handle),
                           resolver=lambda host: ["10.0.0.5"] if host == "internal.example" else [_PUBLIC])
    with pytest.raises(RimeAssetError, match="redirect_rejected"):
        fetcher.fetch(settings.grammar, "grammar", StepLog(), dry_run=False)


def test_invariants_report_each_failure(tmp_path):
    settings = _settings(tmp_path)
    root = tmp_path / "tree"
    _overlay(root, page_size=8)
    (root / "context_pinyin.custom.yaml").write_text("Shift_L: noop\n", encoding="utf-8")
    assert check_invariants(root, settings.invariants) == [
        "menu/page_size in default.custom.yaml must be >= 20 (found: 8)",
        "context_pinyin.custom.yaml must contain 'Shift_R: noop'",
    ]
    (root / "context_pinyin.schema.yaml").unlink()
    assert check_invariants(root, settings.invariants)[0] == "missing or unreadable: context_pinyin.schema.yaml"


def test_settings_loader_resolves_relative_paths_and_refuses_icloud(tmp_path):
    home = tmp_path / "home"
    config = tmp_path / "cfg" / "rime.yaml"
    config.parent.mkdir()
    base = ("framework: {url: 'https://x.example/a.zip', cache_name: a.zip, vendor: a, allowlist: ['*']}\n"
            "deploy: {managed_dirs: [lua], managed_files: ['*.yaml']}\n")
    config.write_text(f"asset_root: ~/Library/Caches/r\nsource_dir: ~/Library/Application Support/r\n"
                      f"overlay_dirs: [overlay]\n{base}", encoding="utf-8")
    loaded = load_rime_settings(config, home=home)
    assert loaded.overlay_dirs == [str(tmp_path / "cfg" / "overlay")]
    assert loaded.asset_root == os.path.expanduser("~/Library/Caches/r")
    for synced in ("Documents/x", "Desktop/x", "Library/Mobile Documents/com~apple~CloudDocs/x",
                   "Library/Caches/../../Documents/x"):
        config.write_text(f"asset_root: {home / synced}\nsource_dir: /var/empty/s\n{base}", encoding="utf-8")
        with pytest.raises(ValueError, match="iCloud"):
            load_rime_settings(config, home=home)
    config.write_text(f"asset_root: /var/empty/a\nsource_dir: /var/empty/a/s\n{base}", encoding="utf-8")
    with pytest.raises(Exception, match="overlap|validation"):
        load_rime_settings(config, home=home)


def test_config_private_declaration_matches_legacy_control_plane():
    legacy_root, declared = os.environ.get("MP_PARITY_LEGACY_ROOT"), os.environ.get("MP_RIME_SETTINGS")
    if not (legacy_root and declared):
        pytest.skip("MP_PARITY_LEGACY_ROOT and MP_RIME_SETTINGS are not both set.")
    settings = load_rime_settings(Path(declared))
    control = Path(legacy_root) / "input-method" / "squirrel"
    script = (control / "context-pinyinctl.sh").read_text(encoding="utf-8")
    sync = (control / "sync-rime-config.sh").read_text(encoding="utf-8")

    def case_patterns(function: str) -> set[str]:
        body = script[script.index(f"{function}() {{"):]
        return set(re.search(r"case \"\$(?:rel|1)\" in\s+([^)]+)\)", body).group(1).split("|"))

    legacy_protected = case_patterns("is_protected_overlay")
    packaged_only = {p.relative_to(PACKAGED_OVERLAY).as_posix() for p in PACKAGED_OVERLAY.rglob("*") if p.is_file()}
    assert legacy_protected <= set(settings.protected_overlay)
    assert set(settings.protected_overlay) - legacy_protected <= packaged_only
    assert set(settings.framework.allowlist) == case_patterns("update_rime_ice")
    assert set(settings.dictionaries.allowlist) == case_patterns("update_frost_dicts")
    assert settings.framework.url == re.search(r'RIME_ICE_URL="([^"]+)"', script).group(1)
    assert settings.dictionaries.url == re.search(r'RIME_DICT_URL="\$\{RIME_DICT_URL-([^}]+)\}"', script).group(1)
    assert settings.grammar.url == re.search(r'OCTAGRAM_URL="([^"]+)"', script).group(1)
    loop = re.search(r"for rel in \\\n(.*?); do", script, re.DOTALL).group(1).split()
    assert settings.framework.copy_files == [item for item in loop if item != "\\"]
    includes = re.findall(r"--include='/([^/']+)/'", sync)
    assert settings.deploy.managed_dirs == includes
    assert settings.deploy.preserve == re.findall(r"--exclude='/([^']+)'", sync)
    assert settings.deploy.managed_files == re.findall(r"--include='/([^/']+)'(?=\s|\\)", sync)
    overlay = {p.relative_to(Path(settings.overlay_dirs[0])).as_posix()
               for p in Path(settings.overlay_dirs[0]).rglob("*") if p.is_file()}
    packaged = {p.relative_to(PACKAGED_OVERLAY).as_posix() for p in PACKAGED_OVERLAY.rglob("*") if p.is_file()}
    assert overlay | packaged == set(settings.protected_overlay) and not overlay & packaged
    for name in sorted(overlay):
        assert (Path(settings.overlay_dirs[0]) / name).read_bytes() == (control / "rime" / name).read_bytes()
