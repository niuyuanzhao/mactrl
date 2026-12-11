"""Tests for workspace UI layout preferences schema, YAML store, CLI resolution, and HTTP/SSR routes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
import re

import pytest
import yaml
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpworkspace.__main__ import build_arg_parser, build_config
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.bundles import RESERVED_CORE_PATHS, BundleContext
from mpworkspace.config import WorkspaceConfig
from mpworkspace.ui_prefs import (
    BOTH_PANES,
    DEFAULT_UI_PREFS,
    MAIN_PANES,
    POP_PANES,
    UiPrefsConflictError,
    UiPrefsStore,
    normalize_ui_prefs,
)

_FETCH = {"Sec-Fetch-Site": "same-origin"}


def _make_config(tmp_path: Path, **kwargs) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        **kwargs,
    )


@asynccontextmanager
async def _serve(app):
    sockets = bind_sockets(0, address="127.0.0.1")
    port = sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    server = HTTPServer(app)
    server.add_sockets(sockets)
    client = AsyncHTTPClient(force_instance=True)
    try:
        yield client, base
    finally:
        client.close()
        server.stop()
        await asyncio.wait_for(server.close_all_connections(), timeout=5.0)
        close_workspace_app(app)


def test_normalize_ui_prefs_strict_valid_and_defaults() -> None:
    assert normalize_ui_prefs({}, strict=True) == DEFAULT_UI_PREFS
    assert normalize_ui_prefs({"schema_version": 1}, strict=True) == DEFAULT_UI_PREFS
    assert normalize_ui_prefs({"layout": {}}, strict=True) == DEFAULT_UI_PREFS

    custom = {
        "schema_version": 1,
        "layout": {
            "main_order": ("preview", "explain", "term", "files"),
            "pop_order": ["preview", "files"],
            "both_order": ["translation", "original"],
            "mobile_tab_order": ["term", "files", "preview", "explain"],
            "default_open": {
                "files": False,
                "explain": True,
                "preview": False,
                "pop_files": False,
            },
        },
    }
    normalized = normalize_ui_prefs(custom, strict=True)
    assert normalized["schema_version"] == 1
    assert normalized["layout"]["main_order"] == ["preview", "explain", "term", "files"]
    assert normalized["layout"]["pop_order"] == ["preview", "files"]
    assert normalized["layout"]["both_order"] == ["translation", "original"]
    assert normalized["layout"]["mobile_tab_order"] == ["term", "files", "preview", "explain"]
    assert normalized["layout"]["default_open"] == {
        "files": False,
        "explain": True,
        "preview": False,
        "pop_files": False,
    }

    # Partial default_open fills missing keys from defaults while preserving provided booleans.
    partial = normalize_ui_prefs({"layout": {"default_open": {"explain": True}}}, strict=True)
    assert partial["layout"]["default_open"] == {
        "files": True,
        "explain": True,
        "preview": True,
        "pop_files": True,
    }
    assert normalize_ui_prefs({"layout": {"mobile_tab_order": "follow"}}, strict=True)["layout"][
        "mobile_tab_order"
    ] == "follow"


@pytest.mark.parametrize(
    "bad_input",
    [
        None,
        "not-a-dict",
        ["files", "term", "explain", "preview"],
        {"schema_version": 2},
        {"schema_version": True},
        {"schema_version": "1"},
        {"schema_version": 1, "extra_top": 123},
        {"layout": "bad"},
        {"layout": {"unknown_layout_key": True}},
        {"layout": {"main_order": ["files", "term", "explain"]}},
        {"layout": {"main_order": ["files", "term", "explain", "explain"]}},
        {"layout": {"main_order": ["files", "term", "explain", "bogus"]}},
        {"layout": {"main_order": "files,term,explain,preview"}},
        {"layout": {"pop_order": ["files", "term"]}},
        {"layout": {"pop_order": ["files"]}},
        {"layout": {"both_order": ["original", "original"]}},
        {"layout": {"both_order": ["original", "summary"]}},
        {"layout": {"mobile_tab_order": "custom"}},
        {"layout": {"mobile_tab_order": ["files", "term"]}},
        {"layout": {"mobile_tab_order": ["files", "term", "explain", "other"]}},
        {"layout": {"default_open": "yes"}},
        {"layout": {"default_open": {"unknown_flag": True}}},
        {"layout": {"default_open": {"files": 1}}},
        {"layout": {"default_open": {"explain": 0}}},
        {"layout": {"default_open": {"preview": "true"}}},
        {"layout": {"default_open": {"pop_files": None}}},
    ],
)
def test_normalize_ui_prefs_strict_rejects_invalid(bad_input) -> None:
    with pytest.raises(ValueError):
        normalize_ui_prefs(bad_input, strict=True)


def test_normalize_ui_prefs_tolerant_recovers_partial_and_malformed() -> None:
    assert normalize_ui_prefs(None, strict=False) == DEFAULT_UI_PREFS
    assert normalize_ui_prefs(["bad"], strict=False) == DEFAULT_UI_PREFS
    assert normalize_ui_prefs({"layout": "corrupt"}, strict=False) == DEFAULT_UI_PREFS

    mixed = {
        "schema_version": 99,
        "extra": "ignored",
        "layout": {
            "main_order": ["preview", "term", "files", "explain"],  # valid
            "pop_order": ["bogus"],  # invalid -> default
            "both_order": ["translation", "original"],  # valid
            "mobile_tab_order": "invalid-mode",  # invalid -> "follow"
            "sys_shell_dock": "top",  # invalid -> "bottom"
            "sys_shell_side": "left",  # valid
            "default_open": {
                "files": False,  # valid
                "explain": "not-a-bool",  # invalid -> False
                "preview": 1,  # invalid -> True
                "pop_files": False,  # valid
                "extra_flag": True,  # ignored
            },
            "ignored_key": 42,
        },
    }
    recovered = normalize_ui_prefs(mixed, strict=False)
    assert recovered == {
        "schema_version": 1,
        "layout": {
            "main_order": ["preview", "term", "files", "explain"],
            "pop_order": list(POP_PANES),
            "both_order": ["translation", "original"],
            "mobile_tab_order": "follow",
            "sys_shell_dock": "bottom",
            "sys_shell_side": "left",
            "default_open": {
                "files": False,
                "explain": False,
                "preview": True,
                "pop_files": False,
            },
        },
    }
    with pytest.raises(ValueError):
        normalize_ui_prefs({"layout": {"sys_shell_dock": "top"}}, strict=True)
    with pytest.raises(ValueError):
        normalize_ui_prefs({"layout": {"sys_shell_side": "bottom"}}, strict=True)
    assert tuple(DEFAULT_UI_PREFS["layout"]["main_order"]) == MAIN_PANES
    assert tuple(DEFAULT_UI_PREFS["layout"]["both_order"]) == BOTH_PANES


def test_ui_prefs_store_read_without_create_save_roundtrip_and_conflict(tmp_path: Path) -> None:
    prefs_path = tmp_path / "nested" / "workspace-ui.yaml"
    store = UiPrefsStore(prefs_path)

    # Read-without-create
    prefs, rev = store.load()
    assert prefs == DEFAULT_UI_PREFS
    assert rev == "default"
    assert not prefs_path.exists()
    assert not prefs_path.parent.exists()
    assert store.file_label == "workspace-ui.yaml"
    assert "/" not in store.file_label

    # Atomic save + YAML header comment + round-trip
    updated = deepcopy(DEFAULT_UI_PREFS)
    updated["layout"]["main_order"] = ["term", "files", "preview", "explain"]
    updated["layout"]["default_open"]["explain"] = True

    saved, rev1 = store.save(updated, expected_rev="default")
    assert saved == updated
    assert rev1 != "default" and len(rev1) == 16
    assert prefs_path.is_file()
    raw_text = prefs_path.read_text(encoding="utf-8")
    assert raw_text.startswith("# Workspace UI layout preferences (managed by claude-workspace; safe to edit or commit).\n")
    assert yaml.safe_load(raw_text) == updated

    loaded, rev_loaded = store.load()
    assert loaded == updated
    assert rev_loaded == rev1

    # Optimistic concurrency conflict leaves disk untouched
    attempt = deepcopy(updated)
    attempt["layout"]["both_order"] = ["translation", "original"]
    with pytest.raises(UiPrefsConflictError) as exc_info:
        store.save(attempt, expected_rev="default")
    assert exc_info.value.prefs == updated
    assert exc_info.value.rev == rev1
    assert store.load() == (updated, rev1)

    # Save with matching expected_rev succeeds
    saved2, rev2 = store.save(attempt, expected_rev=rev1)
    assert saved2 == attempt
    assert rev2 != rev1
    assert store.load() == (attempt, rev2)

    # Malformed YAML on disk recovers gracefully without raising
    prefs_path.write_text(":::not valid yaml::: [\n", encoding="utf-8")
    recovered, rev_corrupt = store.load()
    assert recovered == DEFAULT_UI_PREFS
    assert rev_corrupt != "default" and len(rev_corrupt) == 16

    # Invalid UTF-8 bytes on disk also recover gracefully
    prefs_path.write_bytes(b"\xff\xfe\xfd")
    recovered_bin, rev_bin = store.load()
    assert recovered_bin == DEFAULT_UI_PREFS
    assert len(rev_bin) == 16


def test_config_and_cli_ui_prefs_path_resolution_and_plugin_manifest(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    state = tmp_path / "state"
    cache = tmp_path / "cache"
    docs.mkdir()

    # Validator rejects NUL and '..'
    with pytest.raises(ValueError):
        WorkspaceConfig(docs_root=docs, state_dir=state, cache_dir=cache, ui_prefs_file=Path("/tmp/a\x00b.yaml"))
    with pytest.raises(ValueError):
        WorkspaceConfig(docs_root=docs, state_dir=state, cache_dir=cache, ui_prefs_file=Path("../workspace-ui.yaml"))

    # Default resolved path falls back to state_dir / "workspace-ui.yaml"
    cfg_default = WorkspaceConfig(docs_root=docs, state_dir=state, cache_dir=cache)
    assert cfg_default.resolved_ui_prefs_path() == state / "workspace-ui.yaml"

    parser = build_arg_parser()

    # 1. Neither --ui-prefs-file nor --bundle-settings -> <state-dir>/workspace-ui.yaml
    args_state = parser.parse_args([
        "--docs-root", str(docs),
        "--state-dir", str(state),
        "--cache-dir", str(cache),
        "--no-pty",
    ])
    cfg_state = build_config(args_state)
    assert cfg_state.resolved_ui_prefs_path() == state.resolve() / "workspace-ui.yaml"

    # 2. --bundle-settings without --ui-prefs-file -> sibling workspace-ui.yaml
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    bundles_file = host_dir / "workspace-bundles.yaml"
    bundles_file.write_text("{}\n", encoding="utf-8")
    args_sibling = parser.parse_args([
        "--docs-root", str(docs),
        "--state-dir", str(state),
        "--cache-dir", str(cache),
        "--bundle-settings", str(bundles_file),
        "--no-pty",
    ])
    cfg_sibling = build_config(args_sibling)
    assert cfg_sibling.resolved_ui_prefs_path() == host_dir.resolve() / "workspace-ui.yaml"

    # 3. Explicit --ui-prefs-file overrides --bundle-settings sibling
    explicit_file = tmp_path / "custom" / "my-ui.yaml"
    args_explicit = parser.parse_args([
        "--docs-root", str(docs),
        "--state-dir", str(state),
        "--cache-dir", str(cache),
        "--bundle-settings", str(bundles_file),
        "--ui-prefs-file", str(explicit_file),
        "--no-pty",
    ])
    cfg_explicit = build_config(args_explicit)
    assert cfg_explicit.resolved_ui_prefs_path() == explicit_file.resolve()

    # Plugin manifest declares workspace_ui_prefs var and passes --ui-prefs-file
    plugin_yaml_path = Path(__file__).resolve().parents[1] / "mactrl-plugin.yaml"
    manifest_data = yaml.safe_load(plugin_yaml_path.read_text(encoding="utf-8"))
    assert manifest_data["vars"]["workspace_ui_prefs"] == "{profile_dir}/../host/workspace-ui.yaml"
    ws_service = next(s for s in manifest_data["services"] if s["label"] == "org.macos-platform.workspace")
    prog_args = ws_service["program_arguments"]
    bundle_idx = prog_args.index("--bundle-settings={vars.workspace_bundles}")
    assert prog_args[bundle_idx + 1] == "--ui-prefs-file={vars.workspace_ui_prefs}"


def test_http_ui_prefs_capabilities_ssr_and_reserved_route(tmp_path: Path) -> None:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        "<!doctype html><html><head></head><body><main>ws</main></body></html>",
        encoding="utf-8",
    )
    prefs_path = tmp_path / "private-host-dir" / "workspace-ui.yaml"
    config = _make_config(tmp_path, static_dir=static_dir, ui_prefs_file=prefs_path)

    # RESERVED_CORE_PATHS prevents optional bundles from shadowing /api/ui/prefs
    assert "/api/ui/prefs" in RESERVED_CORE_PATHS
    for forbidden in ("/api/ui/prefs", "/api/ui/prefs/extra"):
        class _ShadowBundle:
            name = "shadow"

            def routes(self, ctx: BundleContext):
                class _H(ctx.base_handler):
                    def get(self):
                        self.write({})

                return [(forbidden, _H)]

            def close(self):
                return None

        with pytest.raises(ValueError, match="shadow"):
            create_workspace_app(config, bundles=[_ShadowBundle()])

    async def run() -> None:
        app = create_workspace_app(config)
        async with _serve(app) as (client, base):
            # 1. GET /api/ui/prefs returns defaults without creating file and never leaks host path
            r_get = await client.fetch(base + "/api/ui/prefs", headers=_FETCH)
            assert r_get.code == 200
            assert r_get.headers["Cache-Control"] == "no-store"
            body = json.loads(r_get.body)
            assert body == {"prefs": DEFAULT_UI_PREFS, "rev": "default", "file": "workspace-ui.yaml"}
            assert str(tmp_path) not in r_get.body.decode("utf-8")
            assert not prefs_path.exists()

            # 2. GET /api/capabilities and SSR GET / both include default ui_prefs + rev
            r_caps = await client.fetch(base + "/api/capabilities", headers=_FETCH)
            assert r_caps.code == 200
            caps = json.loads(r_caps.body)
            assert caps["ui_prefs"] == DEFAULT_UI_PREFS
            assert caps["ui_prefs_rev"] == "default"

            r_home = await client.fetch(base + "/", headers=_FETCH)
            assert r_home.code == 200
            home_html = r_home.body.decode("utf-8")
            match = re.search(r"window\.__CAPABILITIES__=(\{.*?\});", home_html)
            assert match is not None
            ssr_caps = json.loads(match.group(1))
            assert ssr_caps["ui_prefs"] == DEFAULT_UI_PREFS
            assert ssr_caps["ui_prefs_rev"] == "default"

            # 3. POST /api/ui/prefs with valid payload -> 200 and persisted
            new_prefs = deepcopy(DEFAULT_UI_PREFS)
            new_prefs["layout"]["main_order"] = ["preview", "term", "explain", "files"]
            new_prefs["layout"]["mobile_tab_order"] = ["files", "preview", "term", "explain"]
            new_prefs["layout"]["default_open"]["files"] = False
            r_post = await client.fetch(
                base + "/api/ui/prefs",
                method="POST",
                headers={**_FETCH, "Content-Type": "application/json"},
                body=json.dumps({"prefs": new_prefs, "expected_rev": "default"}).encode("utf-8"),
                raise_error=False,
            )
            assert r_post.code == 200, r_post.body
            saved = json.loads(r_post.body)
            assert saved["ok"] is True
            assert saved["prefs"] == new_prefs
            assert saved["file"] == "workspace-ui.yaml"
            assert str(tmp_path) not in r_post.body.decode("utf-8")
            rev1 = saved["rev"]
            assert rev1 != "default" and len(rev1) == 16
            assert prefs_path.is_file()

            # 4. Subsequent GET /api/ui/prefs, /api/capabilities, and SSR / reflect saved state
            r_get2 = await client.fetch(base + "/api/ui/prefs", headers=_FETCH)
            assert json.loads(r_get2.body) == {"prefs": new_prefs, "rev": rev1, "file": "workspace-ui.yaml"}

            r_caps2 = await client.fetch(base + "/api/capabilities", headers=_FETCH)
            caps2 = json.loads(r_caps2.body)
            assert caps2["ui_prefs"] == new_prefs
            assert caps2["ui_prefs_rev"] == rev1

            r_home2 = await client.fetch(base + "/", headers=_FETCH)
            match2 = re.search(r"window\.__CAPABILITIES__=(\{.*?\});", r_home2.body.decode("utf-8"))
            assert match2 is not None
            ssr_caps2 = json.loads(match2.group(1))
            assert ssr_caps2["ui_prefs"] == new_prefs
            assert ssr_caps2["ui_prefs_rev"] == rev1

            # 5. Stale expected_rev -> 409 conflict with current prefs, rev, and safe file label
            r_conflict = await client.fetch(
                base + "/api/ui/prefs",
                method="POST",
                headers={**_FETCH, "Content-Type": "application/json"},
                body=json.dumps({"prefs": DEFAULT_UI_PREFS, "expected_rev": "default"}).encode("utf-8"),
                raise_error=False,
            )
            assert r_conflict.code == 409
            conflict = json.loads(r_conflict.body)
            assert conflict["error"] == "UI preferences changed concurrently."
            assert conflict["prefs"] == new_prefs
            assert conflict["rev"] == rev1
            assert conflict["file"] == "workspace-ui.yaml"
            assert str(tmp_path) not in r_conflict.body.decode("utf-8")

            # 6. Invalid payloads -> 400 with JSON error message
            bad_bodies = [
                b"{not-json",
                b"[]",
                json.dumps({}).encode("utf-8"),
                json.dumps({"prefs": DEFAULT_UI_PREFS, "expected_rev": 123}).encode("utf-8"),
                json.dumps({"prefs": {"schema_version": 2}}).encode("utf-8"),
                json.dumps({"prefs": {"layout": {"main_order": ["files", "term"]}}}).encode("utf-8"),
                json.dumps({"prefs": {"layout": {"default_open": {"files": "yes"}}}}).encode("utf-8"),
                json.dumps({"prefs": {"unknown": True}}).encode("utf-8"),
            ]
            for raw_body in bad_bodies:
                r_bad = await client.fetch(
                    base + "/api/ui/prefs",
                    method="POST",
                    headers={**_FETCH, "Content-Type": "application/json"},
                    body=raw_body,
                    raise_error=False,
                )
                assert r_bad.code == 400, (raw_body, r_bad.code, r_bad.body)
                err_body = json.loads(r_bad.body)
                assert isinstance(err_body.get("error"), str) and err_body["error"]

    asyncio.run(run())
