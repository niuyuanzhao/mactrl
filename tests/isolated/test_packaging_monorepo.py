"""Monorepo packaging, split-package, Layer-3 build, Homebrew tap, and privacy-scanner gates (W0a)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

import pytest
import yaml

_PLATFORM_ROOT = Path(__file__).resolve().parents[2]
_REWRITE_ROOT = _PLATFORM_ROOT.parent
_PACKAGES_ROOT = _PLATFORM_ROOT / "packages"
_TAP_ROOT = _REWRITE_ROOT / "homebrew-tap"
_FORMULA_PATH = _TAP_ROOT / "Formula" / "mactrl.rb"
_STAMP_SCRIPT = _TAP_ROOT / "scripts" / "stamp-tap.py"
_PRIVACY_SCAN = _PLATFORM_ROOT / "scripts" / "privacy_scan.py"

EXPECTED_DIST_NAMES: dict[str, str] = {
    "core": "mactrl-core",
    "host": "mactrl-host",
    "cli": "mactrl",
    "containers": "mactrl-docker",
    "gateway": "uniclaudeproxy",
    "gateway-harness": "mactrl-gateway-harness",
    "gateway-offload": "mactrl-gateway-offload",
    "workspace": "claude-workspace",
    "documents": "mactrl-documents",
    "compute": "mactrl-compute",
    "explainer": "mactrl-explainer",
    "knowledge": "mactrl-knowledge",
    "notifications": "mactrl-notifications",
    "transcripts": "mactrl-transcripts",
    "voice": "mactrl-voice",
    "integrations/claude": "claude-code-kit",
    "integrations/canvas": "canvas-lms-mcp",
    "integrations/colab": "colab-multi-mcp",
    "integrations/search-rag": "searxng-rag",
    "integrations/vpnbox": "vpnbox",
    "integrations/tailscale-lanproxy": "tailscale-lanproxy",
    "integrations/rime-rerank": "rime-context-rerank",
    "integrations/macos-pdf-tools": "macos-pdf-tools",
}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _dep_names(pyproject_path: Path, *, include_extras: bool = False) -> set[str]:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data["project"]
    reqs = list(project.get("dependencies") or [])
    if include_extras:
        for extra_reqs in (project.get("optional-dependencies") or {}).values():
            reqs.extend(extra_reqs)
    return {re.split(r"[\s\[<>=!~;@]", r.strip(), maxsplit=1)[0].lower().replace("_", "-") for r in reqs}


def test_p01_p08_p09_all_22_packages_share_version_python_floor_and_manifest_v2_dist_names() -> None:
    """P-01, P-08, P-09: All 22 Python packages share 0.2.0, >=3.12, and MANIFEST-V2 dist names."""
    assert not (_PACKAGES_ROOT / "integrations" / "desktop").exists()
    assert not (_PACKAGES_ROOT / "integrations" / ("gemini" + "-tui")).exists()
    actual_integrations = {p.name for p in (_PACKAGES_ROOT / "integrations").iterdir() if p.is_dir()}
    assert actual_integrations == {
        "canvas",
        "claude",
        "colab",
        "macos-pdf-tools",
        "rime-rerank",
        "search-rag",
        "tailscale-lanproxy",
        "vpnbox",
    }
    for rel_dir, expected_dist in EXPECTED_DIST_NAMES.items():
        pyproject = _PACKAGES_ROOT / rel_dir / "pyproject.toml"
        assert pyproject.is_file(), f"Missing {pyproject}"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        project = data["project"]
        assert project["name"] == expected_dist, f"{rel_dir}: expected {expected_dist}, got {project['name']}"
        assert project["version"] == "0.2.0"
        assert project["requires-python"] == ">=3.12"


def test_p10_p14_p15_p16_p17_p18_truthful_runtime_dependencies() -> None:
    """P-10, P-11, P-14..P-18: Every previously missing direct runtime dep is declared truthfully."""
    # P-10: cli requires mactrl-core[yaml-roundtrip]
    cli_deps = tomllib.loads((_PACKAGES_ROOT / "cli" / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    assert any(d.startswith("mactrl-core[yaml-roundtrip]>=0.2.0,<0.3.0") for d in cli_deps), cli_deps

    # P-14: macos-pdf-tools declares cairosvg, cssselect, lxml, pypdf
    pdf_deps = _dep_names(_PACKAGES_ROOT / "integrations" / "macos-pdf-tools" / "pyproject.toml")
    assert {"cairosvg", "cssselect", "lxml", "pypdf", "mactrl-core"} <= pdf_deps

    # P-15 / P-05: claude-workspace declares nbconvert, nbformat, ptyprocess, bundles, and optional extras
    # (uniclaudeproxy is optional so disabling gateway never breaks claude-workspace).
    ws_path = _PACKAGES_ROOT / "workspace" / "pyproject.toml"
    ws_data = tomllib.loads(ws_path.read_text(encoding="utf-8"))["project"]
    ws_deps = _dep_names(ws_path)
    assert {
        "nbconvert",
        "nbformat",
        "ptyprocess",
        "mactrl-compute",
        "mactrl-documents",
        "mactrl-explainer",
        "mactrl-knowledge",
        "mactrl-notifications",
        "mactrl-transcripts",
        "mactrl-voice",
        "claude-code-kit",
    } <= ws_deps
    assert "uniclaudeproxy" not in ws_deps
    ws_extras = ws_data["optional-dependencies"]
    assert {"colab", "gateway", "search-rag", "vpnbox"} <= set(ws_extras)

    # P-17: colab-multi-mcp declares PyYAML and documents P-11 overrides
    colab_path = _PACKAGES_ROOT / "integrations" / "colab" / "pyproject.toml"
    colab_raw = colab_path.read_text(encoding="utf-8")
    assert {"pyyaml", "mcp", "mactrl-core"} <= _dep_names(colab_path)
    assert "--overrides" in colab_raw

    # P-18: searxng-rag pyproject.toml AND requirements.txt declare python-dotenv and httpcore
    rag_path = _PACKAGES_ROOT / "integrations" / "search-rag" / "pyproject.toml"
    assert {"python-dotenv", "httpcore", "mactrl-core"} <= _dep_names(rag_path)
    rag_reqs = (_PACKAGES_ROOT / "integrations" / "search-rag" / "requirements.txt").read_text(encoding="utf-8")
    assert "python-dotenv" in rag_reqs and "httpcore" in rag_reqs


def test_p02_p13_p21_p22_same_source_docker_and_compose() -> None:
    """P-02, P-13, P-21, P-22: Monorepo-root Dockerfiles and compose files have zero MACTRL_CORE_SPEC or duplicates."""
    assert not (_PACKAGES_ROOT / "containers" / "compose" / "Dockerfile.search-rag").exists()
    for df in (
        _PACKAGES_ROOT / "gateway" / "Dockerfile",
        _PACKAGES_ROOT / "integrations" / "search-rag" / "Dockerfile",
    ):
        text = df.read_text(encoding="utf-8")
        assert "MACTRL_CORE_SPEC" not in text
        assert "COPY packages/core/pyproject.toml" in text
        assert "./packages/core" in text

    for compose_name in ("gateway.compose.yaml", "search-rag.compose.yaml"):
        raw = (_PACKAGES_ROOT / "containers" / "compose" / compose_name).read_text(encoding="utf-8")
        assert "MACTRL_CORE_SPEC" not in raw
        assert "MACTRL_PLUGIN_DIR_UNICLAUDEPROXY" not in raw
        assert "MACTRL_PLUGIN_DIR_SEARXNG_RAG" not in raw
        assert "MACTRL_SOURCE_DIR" in raw
        doc = yaml.safe_load(raw)
        assert isinstance(doc, dict) and doc.get("services")


def test_p12_p19_p20_p23_p24_p27_p33_retired_generators_and_stale_paths_removed() -> None:
    """P-12, P-19, P-20, P-23, P-24, P-27, P-33: Obsolete generators deleted; stale macos-platform paths absent."""
    assert not (_REWRITE_ROOT / "scripts" / "build-multi-repo.py").exists()
    assert not (_PLATFORM_ROOT / "scripts" / "build-release.py").exists()
    assert (_PLATFORM_ROOT / "tests" / "isolated" / "test_package_dag.py").is_file()
    assert (_PLATFORM_ROOT / "tests" / "mutation" / "mut_integrations_host_ops.py").is_file()

    vpn_manage = (_PACKAGES_ROOT / "integrations" / "vpnbox" / "src" / "vpnbox" / "manage.py").read_text(encoding="utf-8")
    assert "/opt/homebrew/opt/macos-platform" not in vpn_manage
    assert not (_PACKAGES_ROOT / "integrations" / "claude" / "src" / "mpclaude" / "assets" / "claude-select").exists()
    assert (_PLATFORM_ROOT / "native" / "claude-select" / "Makefile").is_file()


def test_p30_p31_single_monorepo_homebrew_tap_and_stamp_script(tmp_path: Path) -> None:
    """P-30, P-31, P-10, P-21: Zero-venv single-rolling-uv-Python Formula/mactrl.rb and --fetch-only stamp-tap.py."""
    formula_dir = _TAP_ROOT / "Formula"
    assert [p.name for p in sorted(formula_dir.glob("*.rb"))] == ["mactrl.rb"]
    formula_text = _FORMULA_PATH.read_text(encoding="utf-8")
    readme_text = (_TAP_ROOT / "README.md").read_text(encoding="utf-8")

    assert "<OWNER>" not in formula_text and "<OWNER>" not in readme_text
    assert 'resource "' not in formula_text
    assert re.search(
        r'url "https://github\.com/[A-Za-z0-9-]+/mactrl/archive/refs/tags/v\d+\.\d+\.\d+\.tar\.gz"',
        formula_text,
    )
    assert 'depends_on :macos' in formula_text
    assert 'depends_on arch: :arm64' in formula_text
    assert 'depends_on "go" => :build' in formula_text
    assert 'depends_on "uv"' in formula_text
    assert 'depends_on "python' not in formula_text
    assert "python@3.13" not in formula_text and "python@3.13" not in readme_text
    assert '"venv"' not in formula_text
    assert "libexec/bin/python" not in formula_text
    assert "MACTRL_WHEELHOUSE" not in formula_text

    # Builds native tcc-anchor and Go claude-select, and stages minimal core/host/cli sources into libexec/src.
    assert 'make", "-C", "native/tcc-anchor"' in formula_text
    assert 'libexec/"tcc-anchor"' in formula_text
    assert 'make", "-C", "native/claude-select", "BUILD_DIR=#{bin}"' in formula_text
    assert 'bin/"claude-select"' in formula_text
    assert "%w[core host cli].each" in formula_text
    assert 'libexec/"src/packages/#{pkg}"' in formula_text
    assert "packages/core[yaml-roundtrip]" in formula_text
    assert "packages/host" in formula_text
    assert "packages/cli" in formula_text
    assert "--break-system-packages" in formula_text
    assert "MACTRL_TCC_ANCHOR_BIN" in formula_text
    assert "MACTRL_HOMEBREW_SRC" in formula_text
    assert 'exec "${PY}" -I -B -m mpcli "$@"' in formula_text

    # claude-code-kit ships zero Python claude-select/Textual code or deps.
    claude_pyproject = tomllib.loads(
        (_PACKAGES_ROOT / "integrations" / "claude" / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert "claude-select" not in (claude_pyproject["project"].get("scripts") or {})
    claude_deps = _dep_names(_PACKAGES_ROOT / "integrations" / "claude" / "pyproject.toml")
    assert "textual" not in claude_deps and "rich" not in claude_deps

    if shutil.which("ruby"):
        proc = subprocess.run(["ruby", "-c", str(_FORMULA_PATH)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    # stamp-tap.py rejects --repos-root (P-31) and --refresh-resources, and stamps via HTTPS fetcher cleanly.
    stamp = _load_module("mactrl_stamp_tap_test", _STAMP_SCRIPT)
    stamp_src = _STAMP_SCRIPT.read_text(encoding="utf-8")
    assert "git archive" not in stamp_src and "--repos-root" not in stamp_src and "--refresh-resources" not in stamp_src

    formula_copy = tmp_path / "mactrl.rb"
    formula_copy.write_text(formula_text, encoding="utf-8")
    for forbidden_flag in ("--repos-root", "--refresh-resources"):
        with pytest.raises(SystemExit) as exc:
            stamp.main(
                ["--owner", "niuyuanzhao", "--version", "0.2.0", "--fetch", forbidden_flag, str(tmp_path), "--formula", str(formula_copy)]
            )
        assert exc.value.code == 2

    fake_sha = "b" * 64
    fetched_urls: list[str] = []

    def fake_fetch(url: str) -> str:
        fetched_urls.append(url)
        return fake_sha

    rc = stamp.main(
        ["--owner", "example-org", "--version", "0.2.0", "--fetch", "--formula", str(formula_copy)],
        fetcher=fake_fetch,
    )
    assert rc == 0
    assert fetched_urls == ["https://github.com/example-org/mactrl/archive/refs/tags/v0.2.0.tar.gz"]
    updated = formula_copy.read_text(encoding="utf-8")
    assert 'homepage "https://github.com/example-org/mactrl"' in updated
    assert f'sha256 "{fake_sha}"' in updated


def test_p33_privacy_scanner_catches_pii_secrets_placeholders_and_unexpected_cjk(tmp_path: Path) -> None:
    """P-33: Tracked privacy_scan.py replaces ephemeral /tmp scan_diff.py and catches every forbidden pattern."""
    scanner = _load_module("mactrl_privacy_scan_test", _PRIVACY_SCAN)

    (tmp_path / "clean.py").write_text("x = 'hello world'\nowner = 'niuyuanzhao'\n", encoding="utf-8")
    (tmp_path / "bad_pii.py").write_text(
        'PATH = "/' + 'Users/alice/secret"\n'
        'KEY = "sk-' + 'ant-abcdefghijklmnopqrstuv"\n'
        'OWNER = "<OWNER>"\n'
        'LABEL = "中文注释"\n'
        'NET = "acme-priv-net"\n'
        'BUNDLE = "com.acmepriv.agent"\n',
        encoding="utf-8",
    )
    (tmp_path / "locales").mkdir()
    (tmp_path / "locales" / "zh-Hans.json").write_text('{"ok": "确定"}\n', encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_cjk.py").write_text('sample = "测试"\n', encoding="utf-8")

    findings = scanner.scan_tree(tmp_path, forbid_identifiers=("acme-priv-net", "com.acmepriv."))
    rules_by_file = {(f.path, f.rule) for f in findings}
    assert ("bad_pii.py", "personal_home_path") in rules_by_file
    assert ("bad_pii.py", "anthropic_key") in rules_by_file
    assert ("bad_pii.py", "owner_placeholder") in rules_by_file
    assert ("bad_pii.py", "unexpected_cjk") in rules_by_file
    assert ("bad_pii.py", "personal_identifier") in rules_by_file
    assert not any(f.path in {"clean.py", "locales/zh-Hans.json", "tests/test_cjk.py"} for f in findings)
    assert scanner.main([str(tmp_path), "--forbid-identifier", "acme-priv-net"]) == 1
    assert scanner.main([str(tmp_path / "locales")]) == 0


def test_p03_all_22_packages_project_scripts_import_and_resolve_callable() -> None:
    """P0-03 / P1-26: Every [project.scripts] entrypoint across all 22 packages resolves to a real callable."""
    import importlib

    checked = 0
    for rel_dir in sorted(EXPECTED_DIST_NAMES):
        pyproject = _PACKAGES_ROOT / rel_dir / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        scripts = (data.get("project") or {}).get("scripts") or {}
        for script_name, target in sorted(scripts.items()):
            assert ":" in target, f"{pyproject}: malformed script target {script_name} = {target!r}"
            mod_name, attr_path = target.split(":", 1)
            mod = importlib.import_module(mod_name)
            obj: object = mod
            for part in attr_path.split("."):
                assert hasattr(obj, part), (
                    f"{pyproject}: script {script_name!r} -> {target!r} missing attribute {part!r}"
                )
                obj = getattr(obj, part)
            assert callable(obj), f"{pyproject}: script {script_name!r} -> {target!r} is not callable"
            checked += 1

    # Explicitly assert the previously broken MCP console scripts were validated.
    assert checked >= 35, f"Expected >= 35 console scripts across 22 packages, checked {checked}"


def test_p04_p05_non_editable_wheel_builds_bundle_assets_and_run_isolated(tmp_path: Path) -> None:
    """P0-04 / P0-05 / P1-26: Real non-editable .whl builds resolve assets and runtime deps outside the monorepo.

    Builds real wheels from clean temporary copies (zero in-tree build/ or *.egg-info pollution),
    extracts them into an isolated site directory outside the monorepo, and executes a clean
    ``python3 -I`` subprocess (with monorepo ``packages/*/src`` stripped from ``sys.path``) proving:
      1. ``mactrl-docker`` bundles and resolves ``compose/`` + ``images/`` from the wheel.
      2. ``claude-workspace`` bundles and resolves ``packages/web/`` (``index.html``, ``main-entry.js``)
         from the wheel.
      3. ``uniclaudeproxy`` wheel ``METADATA`` requires ``mactrl-gateway-harness`` & ``mactrl-gateway-offload``,
         and ``mpgateway.features.agy_gate`` imports cleanly from extracted wheels with zero ``ModuleNotFoundError``.
      4. ``mactrl-explainer`` wheel exports callable ``explain_main`` and ``knowledge_main`` responding to ``--help``.
    """
    import site
    import zipfile

    stage_pkgs = tmp_path / "stage_pkgs"
    wheel_dir = tmp_path / "wheels"
    wheel_site = tmp_path / "wheel_site"
    stage_pkgs.mkdir()
    wheel_dir.mkdir()
    wheel_site.mkdir()

    ignore = shutil.ignore_patterns("build", "*.egg-info", "__pycache__", ".pytest_cache", "tests", "node_modules")
    # Stage packages/web alongside packages/workspace so workspace/setup.py bundles ../web cleanly.
    shutil.copytree(_PACKAGES_ROOT / "web", stage_pkgs / "web", ignore=ignore)

    target_pkgs = (
        "core",
        "compute",
        "containers",
        "workspace",
        "gateway-harness",
        "gateway-offload",
        "gateway",
        "explainer",
    )
    for rel in target_pkgs:
        shutil.copytree(_PACKAGES_ROOT / rel, stage_pkgs / rel, ignore=ignore)
        built = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "-w",
                str(wheel_dir),
                str(stage_pkgs / rel),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert built.returncode == 0, f"pip wheel failed for {rel}:\n{built.stdout}\n{built.stderr}"

    built_wheels = {p.name.split("-", 1)[0]: p for p in sorted(wheel_dir.glob("*.whl"))}
    assert {
        "mactrl_core",
        "mactrl_compute",
        "mactrl_docker",
        "claude_workspace",
        "mactrl_gateway_harness",
        "mactrl_gateway_offload",
        "uniclaudeproxy",
        "mactrl_explainer",
    } <= set(built_wheels), built_wheels

    # Inspect wheel metadata & archive contents directly.
    with zipfile.ZipFile(built_wheels["uniclaudeproxy"]) as zf:
        meta_name = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        meta_text = zf.read(meta_name).decode("utf-8")
    req_lines = [ln for ln in meta_text.splitlines() if ln.startswith("Requires-Dist:") and "; extra ==" not in ln]
    req_joined = "\n".join(req_lines)
    assert "mactrl-gateway-harness" in req_joined, req_lines
    assert "mactrl-gateway-offload" in req_joined, req_lines

    gw_plugin = yaml.safe_load((_PACKAGES_ROOT / "gateway" / "mactrl-plugin.yaml").read_text(encoding="utf-8"))
    assert any("uniclaudeproxy[full]" in str(req) for req in gw_plugin["requires"]["python"])

    # Extract all built wheels into isolated wheel_site outside the monorepo.
    for whl in built_wheels.values():
        with zipfile.ZipFile(whl) as zf:
            zf.extractall(wheel_site)

    # Probe inside an isolated python3 -I subprocess whose sys.path puts wheel_site FIRST and
    # removes any monorepo checkout path so every import MUST come from the built non-editable wheels.
    third_party_sites = [p for p in (*site.getsitepackages(), site.getusersitepackages()) if Path(p).is_dir()]
    probe_code = """
import json, pathlib, sys
wheel_site = pathlib.Path(sys.argv[1]).resolve()
repo_root = pathlib.Path(sys.argv[2]).resolve()
extra_sites = sys.argv[3:]
sys.path = [str(wheel_site), *[p for p in sys.path if not pathlib.Path(p).resolve().is_relative_to(repo_root)], *extra_sites]

import mpcontainers.catalog as cat
import mpworkspace.__main__ as ws_main
import mpgateway.features.agy_gate as agy_gate
import mpgateway_harness
import mpcompute.bundle as cmp_bundle
import mpcompute.mcp_server as cmp_mcp
import mpexplainer.mcp_server as exp_mcp

for mod in (cat, ws_main, agy_gate, mpgateway_harness, cmp_bundle, cmp_mcp, exp_mcp):
    mf = pathlib.Path(mod.__file__).resolve()
    assert mf.is_relative_to(wheel_site), f"{mod.__name__} loaded from {mf}, not {wheel_site}"

compose_dir = cat.default_compose_dir()
assert compose_dir.is_relative_to(wheel_site), compose_dir
assert (compose_dir / "gateway.compose.yaml").is_file()
assert (compose_dir / "search-rag.compose.yaml").is_file()
assets_dir = cat.default_assets_dir()
assert (assets_dir / "images" / "bifrost-housekeeper" / "Dockerfile").is_file()

static_dir = ws_main.packaged_static_dir(env={})
assert static_dir is not None and static_dir.is_relative_to(wheel_site), static_dir
assert (static_dir / "index.html").is_file()
assert (static_dir / "entries" / "main-entry.js").is_file()

assert callable(agy_gate.run_gate)
assert callable(cmp_mcp.main)
assert callable(exp_mcp.explain_main)
assert callable(exp_mcp.knowledge_main)
try:
    cmp_mcp.main(["--help"])
except SystemExit as exc:
    assert exc.code == 0
assert exp_mcp.explain_main(["--help"]) == 0
assert exp_mcp.knowledge_main(["--help"]) == 0

print(json.dumps({
    "compose_dir": str(compose_dir),
    "static_dir": str(static_dir),
    "agy_gate": str(agy_gate.__file__),
    "explainer_mcp": str(exp_mcp.__file__),
}))
"""
    probe = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe_code, str(wheel_site), str(_PLATFORM_ROOT), *third_party_sites],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert probe.returncode == 0, f"Isolated wheel probe failed:\nSTDOUT:\n{probe.stdout}\nSTDERR:\n{probe.stderr}"

