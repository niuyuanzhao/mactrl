"""`docker compose config` acceptance for every shipped stack, with dummy variables only.

The Compose CLI resolves files without contacting a daemon; the environment is minimal and HOME is
a temporary directory, so no user Docker configuration or credential helper is consulted.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from mpcore.process import ProcessResult

from mpcontainers.catalog import CATALOG, build_default_stack_catalog, default_compose_dir
from mpcontainers.datadirs import data_root_bind_sources
from mpcontainers.fingerprint import BuildFingerprintPlanner

COMPOSE_DIR = default_compose_dir()
_REQUIRED = re.compile(r"\$\{([A-Z_][A-Z0-9_]*):\?")


def _compose_binary() -> str | None:
    for candidate in (Path.home() / ".docker" / "cli-plugins" / "docker-compose",
                      Path("/Applications/OrbStack.app/Contents/MacOS/xbin/docker-compose")):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("docker-compose")


def _dummy_env(compose: Path, tmp_path: Path) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home"), "HOST_TZ": "Etc/UTC"}
    (tmp_path / "home").mkdir(exist_ok=True)
    for name in sorted(set(_REQUIRED.findall(compose.read_text(encoding="utf-8")))):
        target = tmp_path / "vars" / name.lower()
        if name.endswith("_FILE"):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("")
        elif name.endswith(("_DIR", "_ROOT")):
            target.mkdir(parents=True, exist_ok=True)
        env[name] = str(target) if name.endswith(("_FILE", "_DIR", "_ROOT")) else "dummy-value"
    return env


def _config(compose: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    binary = _compose_binary()
    if binary is None:
        pytest.skip("Docker Compose CLI is not installed.")
    return subprocess.run([binary, "--file", str(compose), "config", "--format", "json"], env=env,
                          capture_output=True, text=True, timeout=60, cwd=compose.parent)


@pytest.mark.parametrize("entry", CATALOG, ids=lambda entry: entry.name)
def test_compose_config_resolves_every_stack_with_dummy_env(entry, tmp_path):
    compose = COMPOSE_DIR / entry.compose_file
    result = _config(compose, _dummy_env(compose, tmp_path))
    assert result.returncode == 0, result.stderr[-2000:]
    model = json.loads(result.stdout)
    assert model["name"] == entry.project_name
    assert model["services"]


@pytest.mark.parametrize("compose", sorted(COMPOSE_DIR.glob("*.compose.yaml")), ids=lambda p: p.name)
def test_compose_config_fails_closed_without_required_variables(compose, tmp_path):
    required = set(_REQUIRED.findall(compose.read_text(encoding="utf-8")))
    if not required:
        pytest.skip("No required variables.")
    env = _dummy_env(compose, tmp_path)
    for name in required:
        env.pop(name)
    result = _config(compose, env)
    assert result.returncode != 0


def test_catalog_matches_compose_files_and_resolves_data_dirs(tmp_path):
    specs = build_default_stack_catalog(COMPOSE_DIR)
    assert [spec.name for spec in specs] == [entry.name for entry in CATALOG]
    assert all(spec.optional and not spec.enabled for spec in specs)
    for spec in specs:
        doc = yaml.safe_load(spec.compose_file.read_text(encoding="utf-8"))
        assert spec.project_name == doc["name"]
    enabled = build_default_stack_catalog(COMPOSE_DIR, enabled=frozenset({"graphiti"}),
                                          overrides={"graphiti": {"policy": "pull"}})
    graphiti = next(spec for spec in enabled if spec.name == "graphiti")
    assert graphiti.enabled and graphiti.policy == "pull"
    gateway = next(spec for spec in enabled if spec.name == "gateway")
    assert gateway.requires_deploy_hook and gateway.health_url == "http://127.0.0.1:9223/health"
    with pytest.raises(ValueError, match="Unknown catalog stack"):
        build_default_stack_catalog(COMPOSE_DIR, enabled=frozenset({"rag"}))
    with pytest.raises(ValueError, match="Overrides for unknown"):
        build_default_stack_catalog(COMPOSE_DIR, overrides={"nonexistent": {}})

    expected = {
        "search-rag.compose.yaml": ["search-rag/cache", "aistudio2api", "search-rag/cpa-key", "search-rag/vertex-vk"],
        "graphiti.compose.yaml": ["graphiti/data", "graphiti/logs", "projected/graphiti/config"],
        "aistudio2api.compose.yaml": ["aistudio2api", "projected/aistudio2api", "gemini-web2api",
                                     "projected/gemini-web2api"],
        "bifrost.compose.yaml": ["bifrost", "projected/bifrost/bifrost-housekeeping.sh",
                                 "bifrost-snapshots", "bifrost-pg"],
    }
    for name, dirs in expected.items():
        compose = COMPOSE_DIR / name
        env = _dummy_env(compose, tmp_path)
        result = _config(compose, env)
        assert result.returncode == 0, result.stderr[-2000:]
        assert data_root_bind_sources(json.loads(result.stdout), Path(env["PLATFORM_DATA_ROOT"])) == dirs


def test_gemini_web2api_resolved_build_tracks_patch_and_pin(tmp_path):
    spec = next(s for s in build_default_stack_catalog(COMPOSE_DIR, enabled=frozenset({"aistudio2api"}))
                if s.name == "aistudio2api")
    assert spec.enabled and spec.policy == "build"
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    compose = compose_dir / spec.compose_file.name
    shutil.copyfile(spec.compose_file, compose)
    context = tmp_path / "images" / "gemini-web2api"
    shutil.copytree(COMPOSE_DIR.parent / "images" / "gemini-web2api", context)
    env = _dummy_env(compose, tmp_path)
    env.update(DOCKER_DATA_ROOT=str(tmp_path / "projected-root"), GEMINI_WEB2API_PORT="18007",
               GEMINI_WEB2API_IMAGE="local/bridge:test", GEMINI_WEB2API_TZ="Etc/UTC")
    result = _config(compose, env)
    assert result.returncode == 0, result.stderr
    svc = json.loads(result.stdout)["services"]["gemini-web2api"]
    assert svc["build"]["context"] == str(context)
    assert svc["image"] == "local/bridge:test" and svc["environment"]["TZ"] == "Etc/UTC"
    assert svc["ports"][0]["host_ip"] == "127.0.0.1" and str(svc["ports"][0]["published"]) == "18007"
    mounts = {v["target"]: v for v in svc["volumes"]}
    assert mounts["/data"]["source"] == str(Path(env["PLATFORM_DATA_ROOT"]) / "gemini-web2api")
    assert mounts["/opt/gw2a-init"]["source"] == str(Path(env["DOCKER_DATA_ROOT"]) / "projected/gemini-web2api")
    assert mounts["/opt/gw2a-init"]["read_only"] is True

    planner = BuildFingerprintPlanner(
        runner=lambda argv: ProcessResult(argv=list(argv), returncode=0, stdout=result.stdout.encode(),
                                          stderr=b"", timed_out=False, duration_ms=0),
        resolvers={"base": lambda image: "sha256:" + "a" * 64},
    )
    stack = spec.model_copy(update={"compose_file": compose})
    first = planner.compute(stack)
    assert first.status == "verified" and first.digest
    patch = context / "saved-chats.patch"
    patch.write_bytes(patch.read_bytes() + b"\n")
    patched = planner.compute(stack)
    assert patched.status == "verified" and patched.digest != first.digest
    dockerfile = context / "Dockerfile"
    dockerfile.write_text(re.sub(r"(?<=commit=)[0-9a-f]{40}", "0" * 40, dockerfile.read_text()))
    repinned = planner.compute(stack)
    assert repinned.status == "verified" and repinned.digest != patched.digest


def test_default_compose_dir_finds_packaged_wheel_and_source_checkout_layouts(tmp_path, monkeypatch):
    monkeypatch.delenv("MACTRL_COMPOSE_DIR", raising=False)
    # 1. Source checkout layout: <pkg>/src/mpcontainers/catalog.py -> <pkg>/compose/
    source = tmp_path / "src-tree" / "packages" / "containers"
    (source / "compose").mkdir(parents=True)
    (source / "compose" / CATALOG[0].compose_file).write_text("services: {}\n")
    (source / "src" / "mpcontainers").mkdir(parents=True)
    assert default_compose_dir(source / "src" / "mpcontainers" / "catalog.py") == (source / "compose").resolve()

    # 2. Non-editable wheel install layout: site-packages/mpcontainers/catalog.py -> site-packages/mpcontainers/assets/compose/
    site = tmp_path / "venv" / "lib" / "python3.13" / "site-packages" / "mpcontainers"
    bundled = site / "assets" / "compose"
    bundled.mkdir(parents=True)
    (bundled / CATALOG[0].compose_file).write_text("services: {}\n")
    module = site / "catalog.py"
    module.write_text("")
    alias = tmp_path / "site-alias"
    alias.symlink_to(site)
    found = default_compose_dir(alias / "catalog.py")
    assert found == bundled.resolve() and not found.is_symlink()

    # 3. Retired share/macos-platform-gateway layout is no longer used and fails closed.
    keg = tmp_path / "Cellar" / "macos-platform-gateway" / "0.1.0"
    retired = keg / "share" / "macos-platform-gateway" / "platform" / "packages" / "containers" / "compose"
    retired.mkdir(parents=True)
    (retired / CATALOG[0].compose_file).write_text("services: {}\n")
    (keg / "libexec" / "mpcontainers").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="compose_dir"):
        default_compose_dir(keg / "libexec" / "mpcontainers" / "catalog.py")

    with pytest.raises(FileNotFoundError, match="compose_dir"):
        default_compose_dir(tmp_path / "nowhere" / "libexec" / "mpcontainers" / "catalog.py")


def test_profile_compose_dir_symlink_resolves_to_the_real_tree(tmp_path):
    from mpcontainers.settings import ProfileView, resolve_profile

    real = tmp_path / "platform" / "packages" / "containers" / "compose"
    real.mkdir(parents=True)
    alias = tmp_path / "compose-alias"
    alias.symlink_to(real)
    view = ProfileView(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"),
                       enabled_modules=["containers"], containers={"compose_dir": str(alias)})
    resolved = resolve_profile(view, home=tmp_path, environ={}, readlink=lambda path: "/x")
    assert resolved.compose_dir == real.resolve()
    assert resolved.stack("search-rag").compose_file.parent == real.resolve()


def test_p0_04_built_wheel_bundles_compose_and_images_assets_and_resolves_outside_monorepo(tmp_path):
    """P0-04: non-editable .whl build delivers mpcontainers/assets/{compose,images} and resolves cleanly outside the repo."""
    import sys
    import zipfile

    from mpcontainers.catalog import default_assets_dir

    pkg_dir = Path(__file__).resolve().parents[1]
    build_src = tmp_path / "src_pkg"
    shutil.copytree(
        pkg_dir,
        build_src,
        ignore=shutil.ignore_patterns("build", "*.egg-info", "__pycache__", ".pytest_cache", "tests"),
    )
    wheel_dir = tmp_path / "wheelhouse"
    wheel_dir.mkdir()
    built = subprocess.run(
        [sys.executable, "-B", "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", str(wheel_dir), str(build_src)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    wheels = list(wheel_dir.glob("mactrl_docker-*.whl"))
    assert len(wheels) == 1, wheels
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        assert "mpcontainers/assets/compose/gateway.compose.yaml" in names
        assert "mpcontainers/assets/compose/search-rag.compose.yaml" in names
        assert "mpcontainers/assets/images/bifrost-housekeeper/Dockerfile" in names
        assert "mpcontainers/assets/images/graphiti/config/config.yaml" in names
        assert "mpcontainers/assets/images/aistudio2api/init-env.sh" in names
        prefix = "mpcontainers/assets/images/gemini-web2api"
        assert {f"{prefix}/{name}" for name in ("Dockerfile", "init-env.sh", "saved-chats.patch")} <= names
        extract_dir = tmp_path / "site-packages"
        zf.extractall(extract_dir)

    installed_catalog = extract_dir / "mpcontainers" / "catalog.py"
    assert default_compose_dir(installed_catalog) == (extract_dir / "mpcontainers" / "assets" / "compose").resolve()
    assets = default_assets_dir(installed_catalog)
    assert (assets / "compose" / "gateway.compose.yaml").is_file()
    assert (assets / "images" / "bifrost-housekeeper" / "Dockerfile").is_file()

