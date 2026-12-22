"""Tests for Wave 1B primitives: manifest projection, source discovery, snapshots, YAML edits, structured helpers."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import tomllib
import threading
from types import MappingProxyType, SimpleNamespace
from typing import Any

from pydantic import BaseModel
import pytest
import yaml

from mpcore.plugin_manifest import (
    SourceRoots,
    iter_source_candidates,
    load_packaged_plugin_yaml,
    load_service_profile_bundle,
    load_service_profile_yaml,
    observe_plugin_source,
    project_wrapper_manifest,
)
from mpcore.resource import (
    ManifestError,
    ProjectedSnapshotLoader,
    ResourceRevision,
    ResourceSpec,
    owned_yaml_edit,
)
from mpcore.structured import EnvelopeBlockRef, head_tail_clip, walk_envelope_blocks

INTEGRATIONS_DIR = Path(__file__).resolve().parents[2] / "integrations"


class _PolicyModel(BaseModel):
    version: int
    items: list[str] = []


# ---------------------------------------------------------------------------
# 1. Manifest projection & packaged YAML loader
# ---------------------------------------------------------------------------


def test_project_wrapper_manifest_matches_real_integrations_and_filtered_views() -> None:
    canvas_v2 = yaml.safe_load((INTEGRATIONS_DIR / "canvas" / "mactrl-plugin.yaml").read_text(encoding="utf-8"))
    canvas_proj = project_wrapper_manifest(
        canvas_v2,
        extras={
            "name": "canvas",
            "cli_commands": {
                "canvas": {
                    "usage": "canvas [sync | --check | status [--verify] | set-token | clear-token | uninstall]"
                }
            },
            "phases": {
                "canvas": {
                    "argv": ["canvas-api", "sync", "--no-mcp", "--site-config", "{canvas_site}"],
                    "before": "node",
                }
            },
            "requires": {"python": ["canvas-lms-mcp>=0.1.0"]},
        },
    )
    assert canvas_proj == importlib.import_module("mpcanvas.manifest").wrapper_manifest()

    search_v2 = yaml.safe_load((INTEGRATIONS_DIR / "search-rag" / "mactrl-plugin.yaml").read_text(encoding="utf-8"))
    search_proj = project_wrapper_manifest(
        search_v2,
        extras={
            "name": "searchrag",
            "description": "SearXNG-protocol bridge: grounded search, RAG chunking/embeddings, and listwise rerank.",
            "cli_commands": {"searchrag": {"usage": "searxng-rag [--wrapper-manifest] [--host HOST] [--port PORT]"}},
            "requires": {"python": ["searxng-rag>=0.1.0"]},
            "endpoints": ["/search", "/healthz", "/search/status", "/v1/embeddings", "/v1/rerank", "/v1/models"],
        },
    )
    assert search_proj == importlib.import_module("mpsearchrag.manifest").wrapper_manifest()

    vpn_v2 = yaml.safe_load((INTEGRATIONS_DIR / "vpnbox" / "mactrl-plugin.yaml").read_text(encoding="utf-8"))
    vpn_proj = project_wrapper_manifest(
        vpn_v2,
        extras={
            "cli_commands": {
                "vpnbox": {
                    "usage": "vpnbox [--wrapper-manifest] [--profiles PATH] "
                             "[check|status|build|install|uninstall|set-credential ...]"
                }
            },
            "phases": {"vpnbox-check": {"argv": ["vpnbox", "--profiles", "{vpnbox_profiles}", "check"]}},
            "commands": {"vpnbox": {"argv": ["vpnbox", "--profiles", "{vpnbox_profiles}"]}},
            "requires": {"python": ["vpnbox>=0.1.0"]},
            "launch_daemons": [{
                "label": "org.macos-platform.vpnbox",
                "domain": "system",
                "keep_alive": True,
                "staged_files": ["daemon.py", "forward.py", "profiles.conf"],
                "control_port": 15354,
            }],
        },
    )
    assert vpn_proj == importlib.import_module("vpnbox.manage").wrapper_manifest()

    rime_v2 = yaml.safe_load((INTEGRATIONS_DIR / "rime-rerank" / "mactrl-plugin.yaml").read_text(encoding="utf-8"))
    rime_proj = project_wrapper_manifest(
        rime_v2,
        extras={
            "name": "rime",
            "cli_commands": {
                "rime": {
                    "aliases": ["input-method", "context-pinyin", "squirrel"],
                    "usage": "rime [<command>] [--config PATH] [--dry-run] [--root PATH] [--json] [--wrapper-manifest]",
                }
            },
            "phases": {"rime": {"argv": ["rime-rerank", "update", "--config", "{rime_config}"]}},
            "commands": {
                "rime": {"argv": ["rime-rerank", "--config", "{rime_config}"]},
                "squirrel": {"argv": ["rime-rerank", "--config", "{rime_config}"]},
                "input-method": {"argv": ["rime-rerank", "--config", "{rime_config}"]},
            },
            "command_aliases": {"context-pinyin": "rime"},
            "requires": {"python": ["rime-context-rerank>=0.1.0"]},
            "launch_agents": [{"label": "org.macos-platform.rime-rerank", "domain": "gui",
                               "module": "rime_rerank.rime_daemon"}],
        },
    )
    assert rime_proj == importlib.import_module("rime_rerank.rime_commands").wrapper_manifest()

    pdf_v2 = yaml.safe_load((INTEGRATIONS_DIR / "macos-pdf-tools" / "mactrl-plugin.yaml").read_text(encoding="utf-8"))
    okular_proj = project_wrapper_manifest(
        pdf_v2,
        view="okular",
        extras={
            "name": "okular-launcher",
            "package": "macos_pdf_tools.okular",
            "description": "Okular macOS nightly updater, Objective-C PDF launcher builder, "
                           "and Ghostscript/CUPS lpr shim.",
            "cli_commands": {
                "okular-update": {
                    "usage": "okular-launcher update [--config PATH] [--target PATH] "
                             "[--index-url URL] [--state-dir PATH] [--receipt PATH] [--dry-run] [--json]"
                },
                "okular-launcher": {
                    "usage": "okular-launcher launcher [--config PATH] [--app PATH] [--okular-bin PATH] "
                             "[--ghostscript PATH] [--python PATH] [--dry-run] [--json]"
                },
            },
            "phases": {
                "okular-update": {
                    "argv": ["okular-launcher", "update", "--config", "{okular_config}"],
                    "after": "rust",
                    "before": "github-apps",
                },
                "okular-launcher": {
                    "argv": ["okular-launcher", "launcher", "--config", "{okular_config}"],
                    "after": "sourceforge-apps",
                },
            },
            "commands": {
                "okular": {"argv": ["okular-launcher", "--config", "{okular_config}"]},
                "okular-update": {"argv": ["okular-launcher", "update", "--config", "{okular_config}"]},
                "okular-launcher": {"argv": ["okular-launcher", "launcher", "--config", "{okular_config}"]},
            },
            "requires": {"brew_formulae": ["ghostscript"], "brew_casks": [], "python": ["macos-pdf-tools>=0.1.0"],
                         "python_checks": []},
        },
    )
    assert okular_proj == importlib.import_module("macos_pdf_tools.okular").wrapper_manifest()

    inkscape_proj = project_wrapper_manifest(
        pdf_v2,
        view="inkscape",
        extras={
            "name": "inkscape-fast-pdf",
            "package": "macos_pdf_tools.inkscape_install",
            "description": "Fast PDF (cairosvg) Inkscape output extension installer, SVG path folder, and lockout repair.",
            "cli_commands": {
                "inkscape": {
                    "usage": "inkscape-fast-pdf [--wrapper-manifest | sync [--config PATH] [--app PATH] "
                             "[--extensions-dir DIR] [--managed-python PATH] [--platform-python PATH] "
                             "[--library-path PATH] [--cli PATH] [--caskroom DIR] [--extension-id ID] "
                             "[--dry-run] [--json]]"
                }
            },
            "phases": {"inkscape": {"argv": ["inkscape-fast-pdf", "sync"], "after": "fonts", "before": "zsh-plugins"}},
            "commands": {"inkscape": {"argv": ["inkscape-fast-pdf", "sync"]}},
            "requires": {"brew_formulae": ["cairo"], "brew_casks": ["inkscape"],
                         "python": ["macos-pdf-tools>=0.1.0", "cairosvg", "lxml", "cssselect"]},
        },
    )
    assert inkscape_proj == importlib.import_module("macos_pdf_tools.inkscape_install").wrapper_manifest()


def test_project_wrapper_manifest_strips_literal_env_and_rejects_bad_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    doc = {
        "schema_version": 2,
        "name": "demo",
        "package": "demo_pkg",
        "vars": {"secret_token": "DO_NOT_LEAK"},
        "cli": {"binary": "demo", "module": "demo_pkg", "commands": [{"name": "demo", "entrypoint": "demo_pkg:main"}]},
        "phases": [{"name": "demo", "argv": ["demo"], "env": {"SAFE": "{state_dir}", "RAW": "secret-value"}}],
        "commands": {"demo": {"argv": ["demo"], "env": {"SAFE": "{vars.cfg}", "LITERAL": "/private/secret"}}},
    }
    projected = project_wrapper_manifest(doc)
    assert projected["phases"][0]["env"] == {"SAFE": "{state_dir}"}
    assert projected["commands"]["demo"]["env"] == {"SAFE": "{vars.cfg}"}
    assert "vars" not in projected
    assert "DO_NOT_LEAK" not in str(projected)

    with pytest.raises(ValueError):
        project_wrapper_manifest({"schema_version": 1, "name": "old", "package": "p"})
    with pytest.raises(ValueError):
        project_wrapper_manifest(doc, view="missing")
    with pytest.raises(ValueError):
        project_wrapper_manifest(doc, extras={"vars": {"x": "1"}})
    with pytest.raises(ValueError):
        project_wrapper_manifest(doc, extras={"command_aliases": {"bad": "nonexistent"}})

    pkg_dir = tmp_path / "fake_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "mactrl-plugin.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    monkeypatch.setattr("mpcore.plugin_manifest.resources.files", lambda name: pkg_dir)
    assert load_packaged_plugin_yaml("fake_pkg")["name"] == "demo"
    with pytest.raises(ValueError):
        load_packaged_plugin_yaml("fake_pkg", "../secret.yaml")


def test_project_wrapper_manifest_keeps_optional_completion_and_inventory() -> None:
    manifest = yaml.safe_load(
        (INTEGRATIONS_DIR.parent / "containers" / "mactrl-plugin.yaml").read_text(encoding="utf-8")
    )
    manifest["commands"]["docker"]["completion"] = {"kind": "dynamic"}
    manifest["inventory"][0]["private"] = "not public"
    projected = project_wrapper_manifest(manifest, view="docker")
    assert projected["cli"] == manifest["cli"]
    assert projected["phases"] == manifest["phases"]
    assert projected["commands"] == manifest["commands"]
    assert projected["inventory"] == [
        {key: manifest["inventory"][0][key] for key in ("name", "argv", "when_installed")}
    ]
    projected["commands"]["docker"]["completion_argv"].append("new")
    projected["inventory"][0]["argv"].append("new")
    assert manifest["commands"]["docker"]["completion_argv"][-1] == "completions"
    assert manifest["inventory"][0]["argv"][-1] == "--json"


# ---------------------------------------------------------------------------
# 2. Source candidate iteration, source observation, and single-pass profile
# ---------------------------------------------------------------------------


def test_iter_source_candidates_preserves_precedence_dedup_and_predicate(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env_dir = tmp_path / "env-src"
    prof_dir = tmp_path / "profiles"
    rel_src = tmp_path / "profile-src"
    cache_a = tmp_path / "cache-a"
    cache_p1 = cache_a / "plugins" / "b-checkout"
    cache_p2 = cache_a / "plugins" / "a-checkout"
    cache_s1 = cache_a / "source" / "z-source"
    fallback = tmp_path / "fallback-src"
    for d in (home, env_dir, prof_dir, rel_src, cache_p1, cache_p2, cache_s1, fallback):
        d.mkdir(parents=True)
    alias_link = tmp_path / "alias-env"
    alias_link.symlink_to(env_dir)

    all_found = list(
        iter_source_candidates(
            env={"MACTRL_SOURCE_DIR": str(alias_link)},
            profile_source="../profile-src",
            profile_dir=prof_dir,
            cache_dirs=(cache_a, cache_a),
            home=home,
            fallbacks=(env_dir, fallback),
            include_default_cache=False,
        )
    )
    assert all_found == [
        env_dir.resolve(),
        rel_src.resolve(),
        cache_p1.resolve(),
        cache_p2.resolve(),
        cache_s1.resolve(),
        fallback.resolve(),
    ]

    (cache_p2 / "marker.txt").write_text("ok", encoding="utf-8")
    filtered = list(
        iter_source_candidates(
            env={"MACTRL_SOURCE_DIR": str(env_dir)},
            cache_dirs=(cache_a,),
            home=home,
            fallbacks=(fallback,),
            include_default_cache=False,
            accept=lambda p: (p / "marker.txt").is_file(),
        )
    )
    assert filtered == [cache_p2.resolve()]


def test_observe_plugin_source_states_and_no_disk_on_disabled_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_dir = tmp_path / "profiles"
    cache_dir = tmp_path / "cache"
    source_dir = tmp_path / "monorepo"
    for d in (profile_dir, cache_dir, source_dir / "packages" / "demo"):
        d.mkdir(parents=True)

    roots = SourceRoots(
        profile_dir=profile_dir,
        cache_dir=cache_dir,
        source_dir=source_dir,
        home=tmp_path,
        enabled_modules=frozenset({"alpha"}),
    )

    # Disabled load must not touch disk at all.
    called = False

    def fail_loader(_path: Path) -> dict[str, Any]:
        nonlocal called
        called = True
        raise AssertionError("loader called for disabled plugin")

    disabled = observe_plugin_source(
        {"name": "demo", "source": "path:../monorepo/packages/demo", "enabled": False},
        roots,
        purpose="load",
        manifest_loader=fail_loader,
    )
    assert disabled.status == "disabled" and not called

    gated = observe_plugin_source(
        {"name": "demo", "source": "path:../monorepo/packages/demo", "module": "beta"},
        roots,
        purpose="load",
        manifest_loader=fail_loader,
    )
    assert gated.status == "disabled" and not called

    # pyproject-only directory resolves as ready with file URI.
    (source_dir / "packages" / "demo" / "pyproject.toml").write_text(
        '[project]\nname = "demo-pkg"\n', encoding="utf-8"
    )
    ready_py = observe_plugin_source({"source": "path:../monorepo/packages/demo"}, roots)
    assert ready_py.status == "ready"
    assert ready_py.name == "demo-pkg"
    assert ready_py.uri == (source_dir / "packages" / "demo").resolve().as_uri()

    # Identity lookup tolerates disabled plugins and reads metadata; broken manifest returns invalid.
    ident = observe_plugin_source(
        {"source": "path:../monorepo/packages/demo", "enabled": False},
        roots,
        purpose="identity",
    )
    assert ident.status == "ready" and ident.name == "demo-pkg"

    bad_dir = tmp_path / "broken"
    bad_dir.mkdir()
    (bad_dir / "mactrl-plugin.yaml").write_text("not: [valid\n", encoding="utf-8")
    broken = observe_plugin_source({"source": f"path:{bad_dir}"}, roots, purpose="identity")
    assert broken.status == "invalid" and broken.error == "invalid_source"

    # Uncached github & pypi stay distinct from invalid.
    uncached_gh = observe_plugin_source({"source": "github:org/repo@v1#packages/missing"}, roots)
    assert uncached_gh.status == "uncached"
    assert uncached_gh.uri == "git+https://github.com/org/repo.git@v1#subdirectory=packages/missing"

    uncached_pypi = observe_plugin_source({"source": "pypi:never-installed-pkg>=1.0"}, roots)
    assert uncached_pypi.status == "uncached" and uncached_pypi.distribution == "never-installed-pkg"

    # Installed distribution manifest discovery via importlib.metadata.
    dist_manifest = tmp_path / "site-pkg" / "mactrl-plugin.yaml"
    dist_manifest.parent.mkdir()
    dist_manifest.write_text("schema_version: 2\nname: installed-demo\n", encoding="utf-8")
    fake_dist = SimpleNamespace(
        files=[Path("mactrl-plugin.yaml")],
        locate_file=lambda _rel: dist_manifest,
    )
    monkeypatch.setattr("mpcore.plugin_manifest.metadata.distribution", lambda _n: fake_dist)
    installed = observe_plugin_source({"source": "pypi:installed-demo>=1.0"}, roots)
    assert installed.status == "ready" and installed.name == "installed-demo"

    # Traversal in github subdir is rejected as invalid.
    assert observe_plugin_source({"source": "github:org/repo#../escape"}, roots).status == "invalid"


def test_load_service_profile_bundle_single_pass_and_never_revives_disabled_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    (host_dir / "host.yaml").write_text(
        "anchor:\n  app_path: ~/Applications/Anchor.app\n  executable_name: anchor-bin\n"
        "labels:\n  primary: org.macos-platform.workspace\n",
        encoding="utf-8",
    )
    packaged_dir = tmp_path / "pkg-ws"
    packaged_dir.mkdir()
    (packaged_dir / "mactrl-plugin.yaml").write_text(
        "schema_version: 2\n"
        "name: claude-workspace\n"
        "vars:\n"
        '  codeserver_settings: "{state_dir}/cs.json"\n'
        "services:\n"
        "  - label: org.macos-platform.workspace\n"
        '    program_arguments: ["{anchor}", "--", "{local_bin}/ws"]\n'
        "    module: workspace-cutover\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("mpcore.plugin_manifest.resources.files", lambda pkg: packaged_dir)

    profile = tmp_path / "profiles" / "workstation.yaml"
    profile.parent.mkdir()
    profile.write_text(
        'state_dir: "~/state"\n'
        'cache_dir: "~/cache"\n'
        f'source_dir: "{tmp_path / "empty-src"}"\n'
        "machine:\n"
        "  host_dir: ../host\n"
        "enabled_modules: [workspace-cutover]\n"
        "plugins:\n"
        "  - name: claude-workspace\n"
        "    module: workspace-cutover\n",
        encoding="utf-8",
    )
    (tmp_path / "empty-src").mkdir()

    real_safe_load = yaml.safe_load
    profile_parses = 0

    def counting_load(stream: Any) -> Any:
        nonlocal profile_parses
        if isinstance(stream, str) and "enabled_modules:" in stream:
            profile_parses += 1
        return real_safe_load(stream)

    monkeypatch.setattr("mpcore.plugin_manifest.yaml.safe_load", counting_load)

    bundle = load_service_profile_bundle(
        profile,
        env={"HOME": str(home)},
        packaged_sources={"claude-workspace": "fake_ws_pkg"},
        strict=True,
    )
    assert bundle is not None
    assert profile_parses == 1
    assert bundle.raw["enabled_modules"] == ["workspace-cutover"]
    assert bundle.machine.host_dir == str(host_dir.resolve())
    assert bundle.host.labels.primary == "org.macos-platform.workspace"
    assert bundle.host.codeserver_settings == str(home / "state" / "cs.json")
    assert bundle.anchor_executable == str(home / "Applications/Anchor.app/Contents/MacOS/anchor-bin")
    assert [svc.label for svc in bundle.services] == ["org.macos-platform.workspace"]

    # Negative control: module-disabled plugin is NOT revived even when packaged_sources declares it.
    profile.write_text(
        'state_dir: "~/state"\n'
        "enabled_modules: []\n"
        "plugins:\n"
        "  - name: claude-workspace\n"
        "    module: workspace-cutover\n",
        encoding="utf-8",
    )
    disabled_bundle = load_service_profile_bundle(
        profile,
        env={"HOME": str(home)},
        packaged_sources={"claude-workspace": "fake_ws_pkg"},
    )
    assert disabled_bundle is not None and disabled_bundle.services == ()

    # Backward compatibility: legacy load_service_profile_yaml keeps exact attribute contract.
    legacy = load_service_profile_yaml(profile, env={"HOME": str(home)})
    assert legacy is not None and legacy.services == [] and legacy.config_dir == str(profile.parent.resolve())

    # Strict distinguishes missing/invalid files from unconfigured None.
    assert load_service_profile_bundle(None, env={}, strict=True) is None
    with pytest.raises(FileNotFoundError):
        load_service_profile_bundle(tmp_path / "absent.yaml", env={"HOME": str(home)}, strict=True)
    bad_profile = tmp_path / "bad.yaml"
    bad_profile.write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_service_profile_bundle(bad_profile, env={"HOME": str(home)}, strict=True)


@pytest.mark.parametrize(("suffix", "source", "parse"), [
    ("yaml", 'state_dir: "~/state"\n', yaml.safe_load),
    ("json", '{"state_dir": "~/state"}', json.loads),
    ("toml", 'state_dir = "~/state"\n', tomllib.loads),
])
def test_service_profile_parsed_mapping_matches_file_without_rereading(
    tmp_path: Path, suffix: str, source: str, parse: Any,
) -> None:
    path = tmp_path / f"machine.{suffix}"
    path.write_text(source, encoding="utf-8")
    env = {"HOME": str(tmp_path), "MACOS_PLATFORM_BREW_PREFIX": "~/brew", "HOMEBREW_PREFIX": "/other"}
    loaded = load_service_profile_bundle(path, env=env, strict=True)
    assert loaded is not None
    assert loaded.state_dir == str(tmp_path / "state")
    assert loaded.variables["brew_prefix"] == str(tmp_path / "brew")
    path.unlink()
    assert load_service_profile_bundle(path, env=env, strict=True, raw=MappingProxyType(parse(source))) == loaded
    empty = load_service_profile_bundle(path, env=env, strict=True, raw={})
    assert empty is not None and empty.raw == {}


def test_service_profile_keeps_inline_vars_for_enabled_unready_plugins(tmp_path: Path) -> None:
    path = tmp_path / "machine.yaml"
    raw = {
        "enabled_modules": ["tools"],
        "plugins": [
            {"name": "uncached", "module": "tools", "source": "github:example/project@v1",
             "vars": {"config": "{profile_dir}/tools.yaml", "port": 1000}},
            {"name": "invalid", "source": "invalid:example", "vars": {"config": "~/fallback.yaml"}},
            {"name": "disabled", "enabled": False, "vars": {"config": "must-not-load"}},
            {"name": "gated", "module": "off", "vars": {"config": "must-not-load"}},
        ],
    }
    loaded = load_service_profile_bundle(path, raw=raw, env={"HOME": str(tmp_path)}, strict=True)
    assert loaded is not None and loaded.services == ()
    assert loaded.plugins_vars == {
        "uncached": {"config": str(tmp_path.resolve() / "tools.yaml"), "port": "1000"},
        "invalid": {"config": str(tmp_path / "fallback.yaml")},
    }
    assert raw["plugins"][0]["vars"]["port"] == 1000
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# 3. ProjectedSnapshotLoader & owned_yaml_edit
# ---------------------------------------------------------------------------


def test_projected_snapshot_loader_atomic_epochs_cold_read_and_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "policy.json"
    cfg.write_text('{"version": 1, "items": ["a"]}\n', encoding="utf-8")

    # Cold non-blocking read must never touch disk.
    loader = ProjectedSnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_PolicyModel, reload_policy="last_good"),
        projector=lambda rev: {"v": rev.value.version, "count": len(rev.value.items)},
        default_factory=lambda: {"v": 0, "count": 0},
    )
    called_open = False
    real_open = open

    def trap_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal called_open
        if args and Path(str(args[0])) == cfg:
            called_open = True
        return real_open(*args, **kwargs)

    monkeypatch.setattr("builtins.open", trap_open)
    cold = loader.load(cached_only=True)
    assert not called_open
    assert cold.status == "unavailable" and cold.revision is None and cold.view == {"v": 0, "count": 0}
    monkeypatch.setattr("builtins.open", real_open)

    # First refresh publishes revision + derived view together; unchanged digest skips re-projection.
    projected_calls = 0

    def counting_projector(rev: ResourceRevision) -> dict[str, int]:
        nonlocal projected_calls
        projected_calls += 1
        return {"v": rev.value.version, "count": len(rev.value.items)}

    loader = ProjectedSnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_PolicyModel, reload_policy="last_good"),
        projector=counting_projector,
        default_factory=lambda: {"v": 0, "count": 0},
    )
    first = loader.refresh()
    second = loader.refresh()
    assert projected_calls == 1
    assert first.status == "current" and first.view == {"v": 1, "count": 1}
    assert second.revision is not None and first.revision is not None
    assert second.revision.digest == first.revision.digest

    # Concurrent reader during slow refresh never blocks on I/O and never observes split epochs.
    entered = threading.Event()
    release = threading.Event()

    def slow_projector(rev: ResourceRevision) -> dict[str, int]:
        if rev.value.version == 2:
            entered.set()
            assert release.wait(timeout=2.0)
        return {"v": rev.value.version, "count": len(rev.value.items)}

    conc = ProjectedSnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_PolicyModel, reload_policy="last_good"),
        projector=slow_projector,
    )
    assert conc.refresh().view == {"v": 1, "count": 1}
    cfg.write_text('{"version": 2, "items": ["a", "b"]}\n', encoding="utf-8")
    worker = threading.Thread(target=conc.refresh)
    worker.start()
    assert entered.wait(timeout=2.0)
    mid = conc.load(cached_only=True)
    assert mid.revision is not None and mid.revision.value.version == 1 and mid.view == {"v": 1, "count": 1}
    release.set()
    worker.join(timeout=2.0)
    after = conc.cached()
    assert after.revision is not None and after.revision.value.version == 2 and after.view == {"v": 2, "count": 2}

    # Degraded last_good retains previous view with redacted code (never echoing secrets).
    secret = "TOP_SECRET_VALUE_999"
    cfg.write_text(f'{{"version": "{secret}"}}\n', encoding="utf-8")
    degraded = conc.refresh()
    assert degraded.status == "last_good_degraded"
    assert degraded.view == {"v": 2, "count": 2}
    assert degraded.error == "invalid" and secret not in (degraded.error or "")

    # Strict default drops stale refusal/authority on failure; optional absence clears prior epoch.
    strict_loader = ProjectedSnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_PolicyModel, reload_policy="current_required", optional=True),
        projector=lambda rev: {"v": rev.value.version},
        default_factory=lambda: None,
    )
    cfg.write_text('{"version": 3, "items": []}\n', encoding="utf-8")
    assert strict_loader.refresh().view == {"v": 3}
    cfg.write_text("{broken", encoding="utf-8")
    bad_strict = strict_loader.refresh()
    assert bad_strict.status == "unavailable" and bad_strict.view is None and bad_strict.revision is None
    cfg.unlink()
    absent = strict_loader.refresh()
    assert absent.status == "missing_optional" and absent.view is None


def test_owned_yaml_edit_preserves_surrounding_bytes_and_rejects_ambiguity() -> None:
    original = (
        "# header comment\n"
        "providers:\n"
        "  # keep this comment\n"
        "  alpha: 1  # inline comment\n"
        "  beta: [one, two]\n"
        "tail: keep\n"
    )
    res = owned_yaml_edit(
        original,
        key_path=("providers", "alpha"),
        patch_fn=lambda node, _s, _e: "42" if node.value == "1" else "0",
    )
    assert res.changed is True
    assert res.text == original.replace("alpha: 1  # inline comment", "alpha: 42  # inline comment")
    assert res.text[:res.start] == original[:res.start]
    assert res.text[res.start + len("42"):] == original[res.end:]

    # No-op edit reports changed=False.
    noop = owned_yaml_edit(original, key_path=("providers", "alpha"), patch_fn=lambda _n, s, e: original[s:e])
    assert noop.changed is False and noop.text == original

    # Missing leaf insertion when allow_missing=True preserves inline comments on preceding sibling.
    added = owned_yaml_edit(
        original,
        key_path=("providers", "gamma"),
        allow_missing=True,
        patch_fn=lambda node, _s, _e: "  gamma: true\n" if node is None else "",
    )
    assert added.changed is True
    assert "# inline comment\n" in added.text
    assert yaml.safe_load(added.text)["providers"]["gamma"] is True

    # Negative controls: duplicate keys, merge keys, missing key without allow_missing, and unowned spill.
    with pytest.raises(ManifestError):
        owned_yaml_edit("a: 1\na: 2\n", key_path=("a",), patch_fn=lambda *_: "3")
    with pytest.raises(ManifestError):
        owned_yaml_edit("base: &b\n  x: 1\nchild:\n  <<: *b\n  y: 2\n", key_path=("child", "y"), patch_fn=lambda *_: "3")
    with pytest.raises(ManifestError):
        owned_yaml_edit(original, key_path=("providers", "missing"), patch_fn=lambda *_: "1")
    with pytest.raises(ManifestError):
        owned_yaml_edit(original, key_path=("providers", "alpha"), patch_fn=lambda *_: "99\n  beta: hijacked")


# ---------------------------------------------------------------------------
# 4. Structured helpers: head_tail_clip & walk_envelope_blocks
# ---------------------------------------------------------------------------


def test_head_tail_clip_bounds_and_min_inner() -> None:
    assert head_tail_clip("hello", max_chars=20, prefix="<t>", suffix="</t>") == "<t>hello</t>"
    clipped = head_tail_clip(
        "0123456789abcdefghij",
        max_chars=20,
        head_ratio=0.25,
        marker="..",
        prefix="<t>",
        suffix="</t>",
        min_inner=6,
    )
    assert clipped is not None
    assert len(clipped) <= 20
    assert clipped.startswith("<t>01..") and clipped.endswith("</t>")

    # Undersized inner window returns None instead of silently overrunning or clipping below min_inner.
    assert head_tail_clip("x" * 100, max_chars=20, marker="...", prefix="<t>", suffix="</t>", min_inner=12) is None
    assert head_tail_clip("short", max_chars=5, prefix="<t>", suffix="</t>", min_inner=1) is None

    with pytest.raises(ValueError):
        head_tail_clip("abc", max_chars=10, head_ratio=1.5)


def test_walk_envelope_blocks_dialects_identity_and_strict_mode() -> None:
    media_block = {"type": "image", "source": {"type": "base64", "data": "AAAA"}}
    tool_block = {"type": "tool_use", "id": "t1", "name": "read", "input": {"text": "opaque"}}
    anthropic = {
        "system": [{"type": "text", "text": "sys"}],
        "messages": [
            {"role": "assistant", "content": [tool_block]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [media_block]}]},
        ],
    }
    refs = list(walk_envelope_blocks(anthropic, dialect="anthropic", strict=True))
    assert [(r.path, r.role, r.kind, r.text) for r in refs] == [
        (("system", 0), "system", "text", "sys"),
        (("messages", 0, "content", 0), "assistant", "tool_use", None),
        (("messages", 1, "content", 0), "user", "tool_result", None),
        (("messages", 1, "content", 0, "content", 0), "user", "image", None),
    ]
    # Zero copy: exact original dict objects preserved and tool_use.input not traversed.
    assert refs[1].block is tool_block
    assert refs[3].block is media_block

    chat = {
        "messages": [
            {"role": "developer", "content": "dev"},
            {"role": "assistant", "content": None, "tool_calls": [{"type": "function", "id": "c1", "function": {"name": "f"}}]},
            {"role": "tool", "content": [{"type": "text", "text": "out"}]},
        ]
    }
    chat_refs = list(walk_envelope_blocks(chat, dialect="openai_chat", strict=True))
    assert [(r.path, r.role, r.kind, r.text) for r in chat_refs] == [
        (("messages", 0, "content"), "developer", "text", "dev"),
        (("messages", 1, "tool_calls", 0), "assistant", "function", None),
        (("messages", 2, "content", 0), "tool", "text", "out"),
    ]

    responses = {
        "instructions": "be brief",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            {"type": "function_call", "name": "f", "call_id": "1"},
            {"type": "function_call_output", "call_id": "1", "output": "done"},
        ],
    }
    resp_refs = list(walk_envelope_blocks(responses, dialect="responses", strict=True))
    assert [(r.path, r.role, r.kind, r.text) for r in resp_refs] == [
        (("instructions",), "system", "text", "be brief"),
        (("input", 0, "content", 0), "user", "input_text", "hi"),
        (("input", 1), "assistant", "function_call", None),
        (("input", 2), "tool", "function_call_output", None),
        (("input", 2, "output"), "tool", "text", "done"),
    ]

    # Strict mode rejects malformed shapes; permissive mode skips them without crashing.
    bad_payload = {"messages": [{"role": "user", "content": [{"type": "text", "text": 123}]}]}
    with pytest.raises(ValueError, match="/messages/0/content/0/text"):
        list(walk_envelope_blocks(bad_payload, dialect="anthropic", strict=True))
    permissive = list(walk_envelope_blocks(bad_payload, dialect="anthropic", strict=False))
    assert permissive == [EnvelopeBlockRef(("messages", 0, "content", 0), "user", "text", bad_payload["messages"][0]["content"][0], None)]
    with pytest.raises(ValueError):
        list(walk_envelope_blocks({}, dialect="unknown"))
