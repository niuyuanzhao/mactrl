"""Structure tests for the public, secret-free Compose stacks and images shipped by this package."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

_PACKAGE = Path(__file__).resolve().parents[1]
_COMPOSE_DIR = _PACKAGE / "compose"
_IMAGES = _PACKAGE / "images"
_SEARCH_RAG_COMPOSE = _COMPOSE_DIR / "search-rag.compose.yaml"
_GRAPHITI_COMPOSE = _COMPOSE_DIR / "graphiti.compose.yaml"
_AISTUDIO2API_COMPOSE = _COMPOSE_DIR / "aistudio2api.compose.yaml"
_OWNED_COMPOSE = [_SEARCH_RAG_COMPOSE, _GRAPHITI_COMPOSE, _AISTUDIO2API_COMPOSE]
_ALL_COMPOSE = sorted(_COMPOSE_DIR.glob("*.compose.yaml"))
_BIFROST_HOUSEKEEPING = _COMPOSE_DIR / "bifrost-housekeeping.sh"
_SEARCH_RAG_DOCKERFILE = _PACKAGE.parent / "integrations" / "search-rag" / "Dockerfile"
_GRAPHITI_DOCKERFILE = _IMAGES / "graphiti" / "Dockerfile"
_HOUSEKEEPER_DOCKERFILE = _IMAGES / "bifrost-housekeeper" / "Dockerfile"
_AISTUDIO2API_INIT = _IMAGES / "aistudio2api" / "init-env.sh"
_GEMINI_WEB2API = _IMAGES / "gemini-web2api"

_SECRET_PREFIXES = (
    "sk" + "-ant-",
    "AIza" + "Sy[0-9A-Za-z_-]{20,}",
    "gh" + "p_[0-9A-Za-z]{20,}",
    "ol" + "p_[0-9A-Za-z]{20,}",
)
_PERSONAL_PATTERNS = [
    re.compile("/" + "Users/[A-Za-z0-9._-]+"),
    re.compile("~" + "/Documents/"),
    re.compile(r"\.ts" + r"\.net\b"),
    re.compile(r"\.nosync\b"),
    re.compile(r"\b(?:" + "|".join(_SECRET_PREFIXES) + ")"),
]
_ACCELERATOR = re.compile(r"\b(?:torch|pytorch|cuda|nvidia|cudnn|sentence-transformers)\b", re.IGNORECASE)
# These services retain upstream capabilities. Gemini-Web2API needs chown, setuid and setgid
# during startup, then runs as its unprivileged user.
_UPSTREAM_DEFAULT_CAPS = {"searxng", "graphiti", "aistudio2api", "gemini-web2api", "gemini-web-login"}


def _load_compose(path: Path) -> tuple[str, dict]:
    raw = path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    assert isinstance(doc.get("services"), dict) and doc["services"]
    return raw, doc


def _assert_loopback_port(entry: object) -> None:
    if isinstance(entry, str):
        assert entry.startswith(("127.0.0.1:", "[::1]:")), f"Non-loopback port mapping: {entry!r}"
        return
    if isinstance(entry, dict):
        assert entry.get("host_ip") in ("127.0.0.1", "::1"), f"Non-loopback host_ip: {entry!r}"
        return
    pytest.fail(f"Unexpected port entry format: {entry!r}")


def _bind(service: dict, target: str) -> dict:
    for volume in service.get("volumes") or ():
        if isinstance(volume, dict) and volume.get("target") == target:
            return volume
    pytest.fail(f"No bind mount for {target}")


@pytest.mark.parametrize("compose_path", _ALL_COMPOSE, ids=lambda p: p.name)
def test_every_compose_file_is_secret_free_and_loopback_only(compose_path: Path) -> None:
    raw, doc = _load_compose(compose_path)
    for pattern in _PERSONAL_PATTERNS:
        assert pattern.search(raw) is None, f"Forbidden pattern {pattern.pattern!r} matched in {compose_path.name}"
    for svc in doc["services"].values():
        for port in svc.get("ports") or []:
            _assert_loopback_port(port)


@pytest.mark.parametrize("compose_path", _OWNED_COMPOSE, ids=lambda p: p.name)
def test_owned_compose_files_are_hardened(compose_path: Path) -> None:
    _, doc = _load_compose(compose_path)
    for name, svc in doc["services"].items():
        assert "no-new-privileges:true" in (svc.get("security_opt") or []), name
        if name in _UPSTREAM_DEFAULT_CAPS:
            assert "build" not in svc or name in {"graphiti", "gemini-web2api"}
        else:
            assert "ALL" in (svc.get("cap_drop") or []), f"{name} must drop all capabilities"
            assert svc.get("read_only") is True and svc.get("user") == "65532:65532"
        for volume in svc.get("volumes") or ():
            source = volume["source"] if isinstance(volume, dict) else str(volume).split(":", 1)[0]
            assert not str(source).startswith("${HOME"), "host home paths must come through declared variables"


def test_search_rag_dockerfile_is_nonroot_and_accelerator_free() -> None:
    raw = _SEARCH_RAG_DOCKERFILE.read_text(encoding="utf-8")
    for pattern in [*_PERSONAL_PATTERNS, _ACCELERATOR]:
        assert pattern.search(raw) is None, pattern.pattern
    assert "USER 65532:65532" in raw


def test_graphiti_image_pins_legacy_versions_and_excludes_the_heavy_stack() -> None:
    raw = _GRAPHITI_DOCKERFILE.read_text(encoding="utf-8")
    for pattern in _PERSONAL_PATTERNS:
        assert pattern.search(raw) is None, pattern.pattern
    from_lines = [line.split()[1] for line in raw.splitlines() if line.startswith("FROM ")]
    # FalkorDB stays on the legacy release so the existing data directory loads unchanged.
    assert from_lines == ["falkordb/falkordb:v4.22.2", "falkordb/falkordb:v4.22.2"]
    assert "--branch mcp-v1.1.3" in raw and "9276d2582283212c0a0608f9fa218aa237146ed0" in raw
    assert "--prune sentence-transformers" in raw and "--require-hashes" in raw
    assert "heavy stack leaked in" in raw
    lock = (_IMAGES / "graphiti" / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "graphiti-core"' in lock and 'version = "0.31.2"' in lock
    project = (_IMAGES / "graphiti" / "pyproject.toml").read_text(encoding="utf-8")
    assert '"graphiti-core[falkordb]==0.31.2"' in project and '"anthropic>=0.107.1,<1"' in project
    config = yaml.safe_load((_IMAGES / "graphiti" / "config" / "config.yaml").read_text(encoding="utf-8"))
    assert config["database"]["providers"]["falkordb"]["database"] == "${FALKORDB_DATABASE:knowledge_vault}"
    assert config["graphiti"]["group_id"] == "${GRAPHITI_GROUP_ID:main}"
    assert os.access(_IMAGES / "graphiti" / "start-services.sh", os.X_OK)


def test_bifrost_housekeeper_dockerfile_pins_base_tag_and_installs_sqlite() -> None:
    raw = _HOUSEKEEPER_DOCKERFILE.read_text(encoding="utf-8")
    for pattern in _PERSONAL_PATTERNS:
        assert pattern.search(raw) is None
    from_lines = [line.strip() for line in raw.splitlines() if line.strip().upper().startswith("FROM ")]
    assert len(from_lines) == 1
    assert re.fullmatch(r"FROM postgres:16(?:\.\d+)?-alpine(?:@sha256:[0-9a-f]{64})?", from_lines[0]), from_lines[0]
    assert "apk add --no-cache sqlite" in raw


def test_search_rag_compose_keeps_the_bridge_on_8888_with_legacy_environment() -> None:
    _, doc = _load_compose(_SEARCH_RAG_COMPOSE)
    services = doc["services"]
    assert doc["name"] == "mactrl-search-rag"
    assert set(services) == {"searxng", "searxng-bridge"}
    assert "ports" not in services["searxng"]
    settings = _bind(services["searxng"], "/etc/searxng/settings.yml")
    assert settings["read_only"] is True and "${SEARXNG_SETTINGS_FILE:?" in settings["source"]
    bridge = services["searxng-bridge"]
    assert bridge["ports"] == ["127.0.0.1:${SEARCH_RAG_PORT:-8888}:8000"]
    assert "SEARCH_RAG_BUILD_CONTEXT" in bridge["build"]["context"]
    assert "MACTRL_SOURCE_DIR" in bridge["build"]["context"]
    assert "MACTRL_PLUGIN_DIR_SEARXNG_RAG" not in bridge["build"]["context"]
    assert bridge["build"]["dockerfile"] == "${SEARCH_RAG_DOCKERFILE:-packages/integrations/search-rag/Dockerfile}"
    assert "MACTRL_CORE_SPEC" not in (bridge["build"].get("args") or {})
    env = bridge["environment"]
    assert env["SEARXNG_UPSTREAM"] == "http://searxng:8080"
    assert env["CPA_API_KEY"] == "" and env["UCP_ENV_FILE"] == "/run/cpa-key/cpa.env"
    assert env["VERTEX_VK_FILE"] == "/run/vertex-vk/vertex-api.virtual-key.json"
    assert env["AISTUDIO_ENV_FILE"] == "/run/aistudio2api/.env" and env["GCP_REQUIRE_VK"] == "1"
    assert (env["TOP_K"], env["FETCH_TOP_N"], env["PIPELINE_TIMEOUT_S"], env["CACHE_DIR"]) == ("6", "10", "45", "/data/cache")
    for target in ("/run/cpa-key", "/run/vertex-vk"):
        projection = _bind(bridge, target)
        assert projection["read_only"] is True and projection["bind"]["create_host_path"] is False
    assert _bind(bridge, "/run/aistudio2api")["read_only"] is True
    assert _bind(bridge, "/etc/searxng-rag/policy.json")["read_only"] is True
    assert "/healthz" in " ".join(bridge["healthcheck"]["test"])


def test_graphiti_compose_restores_port_8120_and_data_root_volumes() -> None:
    _, doc = _load_compose(_GRAPHITI_COMPOSE)
    graphiti = doc["services"]["graphiti"]
    assert doc["name"] == "mactrl-graphiti" and set(doc["services"]) == {"graphiti"}
    assert graphiti["ports"] == ["127.0.0.1:${GRAPHITI_PORT:-8120}:8000",
                                 "127.0.0.1:${GRAPHITI_BROWSER_PORT:-13000}:3000"]
    assert (_COMPOSE_DIR / graphiti["build"]["context"]).resolve() == _GRAPHITI_DOCKERFILE.parent.resolve()
    assert _bind(graphiti, "/var/lib/falkordb/data")["source"].endswith("}/graphiti/data")
    assert _bind(graphiti, "/var/log/graphiti")["source"].endswith("}/graphiti/logs")
    config = _bind(graphiti, "/app/mcp/config")
    assert config["read_only"] is True
    assert config["source"].endswith("}/projected/graphiti/config")
    assert "DOCKER_DATA_ROOT" in config["source"]
    env = graphiti["environment"]
    assert env["FALKORDB_DATABASE"] == "${GRAPHITI_DATABASE:-knowledge_vault}"
    assert env["GRAPHITI_GROUP_ID"] == "${GRAPHITI_GROUP_ID:-main}"
    # Legacy model defaults, so `docker compose config` resolves without extra variables.
    assert env["MODEL_NAME"] == "${GRAPHITI_LLM_MODEL:-general-fast}"
    assert env["EMBEDDER_MODEL"] == "${GRAPHITI_EMBEDDER_MODEL:-gemini/gemini-embedding-2}"
    assert "volumes" not in doc


def test_aistudio2api_compose_pins_the_account_time_zone_and_bootstraps_env() -> None:
    raw, doc = _load_compose(_AISTUDIO2API_COMPOSE)
    svc = doc["services"]["aistudio2api"]
    assert svc["image"] == "ghcr.io/mag1cfall/aistudio2api:${AISTUDIO2API_TAG:-latest}"
    assert svc["init"] is True and svc["mem_limit"] == "4g"
    assert svc["ports"] == ["127.0.0.1:${AISTUDIO2API_PORT:-2048}:2048"]
    assert "2050:" not in raw
    # The account fingerprint time zone keeps its legacy default and never follows the host zone.
    assert svc["environment"]["TZ"] == "${AISTUDIO2API_TZ:-America/New_York}"
    assert "HOST_TZ" not in svc["environment"]["TZ"]
    assert svc["entrypoint"] == ["/bin/sh", "/opt/a2a-init/init-env.sh"]
    assert svc["command"] == ["aistudio2api", "-open-ui=false"]
    init = _bind(svc, "/opt/a2a-init")
    assert init["read_only"] is True and init["source"].endswith("}/projected/aistudio2api")
    assert "DOCKER_DATA_ROOT" in init["source"]
    assert _bind(svc, "/data")["source"].endswith("}/aistudio2api")


def test_aistudio2api_init_creates_private_env_once_and_keeps_user_edits(tmp_path: Path) -> None:
    # Run a copy that writes inside tmp_path instead of /data.
    script = tmp_path / "init-env.sh"
    env_file = tmp_path / "data" / ".env"
    env_file.parent.mkdir()
    script.write_text(_AISTUDIO2API_INIT.read_text(encoding="utf-8").replace("/data/.env", str(env_file)))
    done = subprocess.run(["/bin/sh", str(script), "/bin/echo", "started"], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0 and done.stdout.strip().endswith("started")
    body = env_file.read_text()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    keys = dict(line.split("=", 1) for line in body.splitlines() if line and not line.startswith("#"))
    assert re.fullmatch(r"[0-9a-f]{64}", keys["PROXY_API_KEY"]) and re.fullmatch(r"[0-9a-f]{64}", keys["ADMIN_PASSWORD"])
    assert keys["PROXY_API_KEY"] not in done.stdout + done.stderr
    assert (keys["PER_ACCOUNT_CONCURRENCY"], keys["UPSTREAM_CHANNELS"], keys["LISTEN_ADDR"]) == ("1", "playground", "0.0.0.0:2048")
    env_file.write_text(body + "CUSTOM=kept\n")
    env_file.chmod(0o644)
    again = subprocess.run(["/bin/sh", str(script), "/usr/bin/true"], capture_output=True, text=True, timeout=20)
    assert again.returncode == 0 and env_file.read_text().endswith("CUSTOM=kept\n")
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_login_helper_uses_only_its_profile_and_data() -> None:
    _, doc = _load_compose(_AISTUDIO2API_COMPOSE)
    production = doc["services"]["aistudio2api"]
    helper = doc["services"]["gemini-web-login"]
    assert helper["profiles"] == ["gemini-web-login"]
    assert helper["image"] == production["image"]
    assert helper["environment"]["TZ"] == production["environment"]["TZ"]
    assert helper["ports"] == ["127.0.0.1:${GEMINI_WEB_LOGIN_PORT:-12048}:2048"]
    assert len(helper["volumes"]) == 1
    assert _bind(helper, "/data")["source"].endswith("}/gemini-web-login")
    assert not _bind(helper, "/data")["bind"]["create_host_path"]
    assert "restart" not in helper and "depends_on" not in helper


def test_gemini_web2api_compose_builds_and_mounts_the_projected_entrypoint() -> None:
    _, doc = _load_compose(_AISTUDIO2API_COMPOSE)
    assert doc["name"] == "mactrl-aistudio2api"
    assert {name for name, service in doc["services"].items() if not service.get("profiles")} == {
        "aistudio2api", "gemini-web2api",
    }
    svc = doc["services"]["gemini-web2api"]
    assert "build" not in doc["services"]["aistudio2api"]
    assert svc["image"] == "${GEMINI_WEB2API_IMAGE:-mactrl/gemini-web2api:local}"
    assert (_COMPOSE_DIR / svc["build"]["context"]).resolve() == _GEMINI_WEB2API.resolve()
    assert svc["build"]["dockerfile"] == "Dockerfile"
    assert svc["restart"] == "unless-stopped" and svc["init"] is True and svc["mem_limit"] == "768m"
    assert svc["ports"] == ["127.0.0.1:${GEMINI_WEB2API_PORT:-8007}:8007"]
    assert svc["environment"]["TZ"] == "${GEMINI_WEB2API_TZ:-America/New_York}"
    assert _bind(svc, "/data")["source"].endswith("}/gemini-web2api")
    init = _bind(svc, "/opt/gw2a-init")
    assert init["read_only"] is True and init["source"].endswith("}/projected/gemini-web2api")
    assert "DOCKER_DATA_ROOT" in init["source"]
    assert "entrypoint" not in svc and "command" not in svc  # Keep the image's privilege drop and CMD.


def test_gemini_web2api_image_pins_source_and_keeps_upstream_runtime() -> None:
    dockerfile = (_GEMINI_WEB2API / "Dockerfile").read_text(encoding="utf-8")
    for name in ("Dockerfile", "init-env.sh", "saved-chats.patch", "account-email.patch", "frame-trace.patch", "stream-generate.patch", "task-thinking.patch", "webui-status.patch",
                 "localized-names.patch", "auto-served-model.patch",
                 "media-first-event.patch", "claude-turn.patch", "safety-400.patch", "continuation-cache-usage.patch",
                 "history-replay.patch"):
        text = (_GEMINI_WEB2API / name).read_text(encoding="utf-8")
        for pattern in _PERSONAL_PATTERNS:
            assert pattern.search(text) is None, (name, pattern.pattern)
    assert re.search(r"\bcommit=[0-9a-f]{40}\b", dockerfile)
    assert 'test "$(git rev-parse FETCH_HEAD)" = "$commit"' in dockerfile
    assert "RUN git apply /tmp/saved-chats.patch /tmp/account-email.patch /tmp/frame-trace.patch /tmp/stream-generate.patch /tmp/task-thinking.patch /tmp/webui-status.patch /tmp/localized-names.patch /tmp/auto-served-model.patch /tmp/media-first-event.patch /tmp/claude-turn.patch /tmp/safety-400.patch /tmp/continuation-cache-usage.patch /tmp/history-replay.patch" in dockerfile
    assert "--uid 1000 --user-group --home-dir /data" in dockerfile
    assert "/readyz" in dockerfile
    assert 'CMD ["gemini-web2api", "--open-ui=false"]' in dockerfile


@pytest.mark.parametrize("empty_file", [False, True], ids=["missing", "empty"])
def test_gemini_web2api_entrypoint_seeds_private_env_before_privilege_drop(tmp_path, empty_file) -> None:
    # Run the image's entrypoint chain on a scratch copy, stubbing only the root operations.
    data = tmp_path / "data"
    data.mkdir()
    env_file = data / ".env"
    if empty_file:
        env_file.touch()
    script = tmp_path / "init-env.sh"
    script.write_text((_GEMINI_WEB2API / "init-env.sh").read_text().replace("/data/.env", "./data/.env"))
    dockerfile = (_GEMINI_WEB2API / "Dockerfile").read_text()
    entry = json.loads(next(line.removeprefix("ENTRYPOINT ") for line in dockerfile.splitlines()
                            if line.startswith("ENTRYPOINT ")))
    assert entry[1] == "/opt/gw2a-init/init-env.sh"
    entry[1], entry[4] = str(script), entry[4].replace("/data", "./data")
    for name, body in {
        "id": "printf '0\\n'",
        "chown": "test \"$*\" = '-R gemini:gemini ./data' && test -s ./data/.env && printf 'chowned\\n'",
        "setpriv": "test \"$1 $2 $3\" = '--reuid=gemini --regid=gemini --init-groups' || exit 1\n"
                   "test -s ./data/.env || exit 1\nshift 3\nprintf 'dropped\\n'\nexec \"$@\"",
    }.items():
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)

    def run():
        return subprocess.run([*entry, "/bin/echo", "started"], cwd=tmp_path,
                              env={"PATH": f"{tmp_path}{os.pathsep}{os.defpath}"},
                              capture_output=True, text=True, timeout=20)

    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert first.stdout.splitlines()[-3:] == ["chowned", "dropped", "started"]
    body = env_file.read_text()
    keys = dict(line.split("=", 1) for line in body.splitlines() if line and not line.startswith("#"))
    secrets = [keys.pop("PROXY_API_KEY"), keys.pop("ADMIN_PASSWORD")]
    assert secrets[0] != secrets[1]
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) and value not in first.stdout + first.stderr for value in secrets)
    assert keys == {
        "GEMINI_AUTH_STATES": "auth", "LISTEN_ADDR": "0.0.0.0:8007", "ADMIN_AUTH_ENABLED": "true",
        "ADMIN_USERNAME": "admin", "GEMINI_SAVE_HISTORY": "false", "GEMINI_PLAIN_TEMPORARY_CHAT": "false",
        "GEMINI_CONTINUE_SESSION": "true", "PER_ACCOUNT_CONCURRENCY": "20", "FIRST_EVENT_HEDGE": "off", "GEMINI_TASK_THINKING": "open", "FIRST_EVENT_TIMEOUT": "120",
        "LOG_LEVEL": "info", "LOG_FILE": "true", "LOG_MAX_TOTAL_MB": "200", "REQUEST_BODY_LOG": "false",
    }
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    edited = body.replace("PER_ACCOUNT_CONCURRENCY=1", "PER_ACCOUNT_CONCURRENCY=2")
    env_file.write_text(edited)
    env_file.chmod(0o644)
    again = run()
    assert again.returncode == 0 and again.stdout.splitlines() == ["chowned", "dropped", "started"]
    assert env_file.read_text() == edited
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert not list(data.glob(".env.init.*"))

    env_file.unlink()
    unrelated = tmp_path / "unrelated"
    unrelated.touch(mode=0o644)
    env_file.symlink_to(unrelated)
    rejected = run()
    assert rejected.returncode != 0 and "must be a regular file" in rejected.stderr
    assert not rejected.stdout and not unrelated.read_bytes() and env_file.is_symlink()


def test_bifrost_housekeeping_script_guards() -> None:
    hk_raw = _BIFROST_HOUSEKEEPING.read_text(encoding="utf-8")
    for pattern in _PERSONAL_PATTERNS:
        assert pattern.search(hk_raw) is None
    assert "PRAGMA integrity_check;" in hk_raw
    assert "PRAGMA page_count;" in hk_raw
    assert "for candidate in $(ls" not in hk_raw
    assert "while IFS= read -r candidate" in hk_raw
    assert re.search(r'_psql_query\s+"[^"]*"(?:\s*\d?>[^\s|]+)*\s*\|', hk_raw, re.S) is None
    assert "_validate_stamp" in hk_raw and "_validate_safe_path" in hk_raw


def test_bifrost_housekeeping_sqlite_snapshot_wal_ro_corrupt_and_input_validation(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()
    ro_src_dir = tmp_path / "ro_src"
    ro_src_dir.mkdir()
    good_db = ro_src_dir / "config.db"
    conn = sqlite3.connect(good_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE pricing (id INTEGER PRIMARY KEY, rate REAL)")
    conn.execute("INSERT INTO pricing VALUES (1, 0.25)")
    conn.commit()
    # Keep a WAL transaction present and strip -shm on a read-only source directory
    # to confirm staging copy + .backup succeeds where mode=ro fails.
    conn.execute("INSERT INTO pricing VALUES (2, 0.50)")
    conn.commit()
    conn.close()
    # Re-create a WAL file without -shm by opening WAL, writing, and unlinking -shm after close.
    conn2 = sqlite3.connect(good_db)
    conn2.execute("PRAGMA journal_mode=WAL")
    conn2.execute("INSERT INTO pricing VALUES (3, 0.75)")
    conn2.commit()
    wal_bytes = (ro_src_dir / "config.db-wal").read_bytes() if (ro_src_dir / "config.db-wal").exists() else b""
    conn2.close()
    if wal_bytes:
        (ro_src_dir / "config.db-wal").write_bytes(wal_bytes)
    shm_file = ro_src_dir / "config.db-shm"
    if shm_file.exists():
        shm_file.unlink()
    ro_src_dir.chmod(0o555)
    try:
        env_base = {
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "BIFROST_SNAPSHOT_DIR": str(snap_dir),
            "BIFROST_CONFIG_DB": str(good_db),
        }
        ok = subprocess.run(
            ["/bin/sh", str(_BIFROST_HOUSEKEEPING), "snapshot-db", "20261205"],
            env=env_base,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok.returncode == 0, ok.stdout + ok.stderr
        live_snap = snap_dir / "bifrost-config-20261205.db"
        assert live_snap.is_file()
        good_bytes = live_snap.read_bytes()

        check_conn = sqlite3.connect(f"file:{live_snap}?mode=ro&immutable=1", uri=True)
        try:
            assert check_conn.execute("SELECT count(*) FROM pricing").fetchone() == (3,)
        finally:
            check_conn.close()

        # Invalid stamp / unsafe path characters must fail closed.
        bad_stamp = subprocess.run(
            ["/bin/sh", str(_BIFROST_HOUSEKEEPING), "snapshot-db", "2026'bad"],
            env=env_base,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_stamp.returncode != 0

        bad_path = subprocess.run(
            ["/bin/sh", str(_BIFROST_HOUSEKEEPING), "snapshot-db", "20261205"],
            env={**env_base, "BIFROST_SNAPSHOT_DIR": str(snap_dir) + "?mode=rw"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_path.returncode != 0
    finally:
        ro_src_dir.chmod(0o755)

    # Corrupt DB (zeroed pages) must NEVER overwrite the previously validated snapshot.
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"\x00" * 8192)
    bad = subprocess.run(
        ["/bin/sh", str(_BIFROST_HOUSEKEEPING), "snapshot-db", "20261205"],
        env={
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "BIFROST_SNAPSHOT_DIR": str(snap_dir),
            "BIFROST_CONFIG_DB": str(corrupt_db),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert live_snap.read_bytes() == good_bytes
    assert list(snap_dir.glob(".bifrost-config-*.tmp*")) == []


def test_gateway_mounts_hot_safety_policy_and_cpa_logs_read_only() -> None:
    _, doc = _load_compose(_COMPOSE_DIR / "gateway.compose.yaml")
    assert doc["name"] == "mactrl-gateway"
    assert doc["networks"]["bifrost"]["name"] == "${BIFROST_NETWORK:-mactrl-bifrost_bifrost-internal}"
    assert "GATEWAY_BUILD_CONTEXT" in doc["services"]["gateway"]["build"]["context"]
    assert "MACTRL_SOURCE_DIR" in doc["services"]["gateway"]["build"]["context"]
    assert "MACTRL_PLUGIN_DIR_UNICLAUDEPROXY" not in doc["services"]["gateway"]["build"]["context"]
    assert doc["services"]["gateway"]["build"]["dockerfile"] == "${GATEWAY_DOCKERFILE:-packages/gateway/Dockerfile}"
    assert "MACTRL_CORE_SPEC" not in (doc["services"]["gateway"]["build"].get("args") or {})
    assert "FRONTDOOR_BUILD_CONTEXT" in doc["services"]["frontdoor"]["build"]["context"]
    assert "MACTRL_SOURCE_DIR" in doc["services"]["frontdoor"]["build"]["context"]
    assert "MACTRL_PLUGIN_DIR_UNICLAUDEPROXY" not in doc["services"]["frontdoor"]["build"]["context"]
    mounts = {v["target"]: v for v in doc["services"]["gateway"]["volumes"] if isinstance(v, dict)}
    policy = mounts["/etc/mpgateway/agy-safety-policy.json"]
    assert policy["source"].endswith("}/agy-safety-policy.json")
    assert policy["type"] == "bind" and policy["read_only"] is True
    assert policy["bind"]["create_host_path"] is False
    assert mounts["/cpa-logs"] == {"type": "bind", "source": "${CPA_LOGS_DIR:-${HOME}/.cli-proxy-api/logs}",
                                  "target": "/cpa-logs", "read_only": True, "bind": {"create_host_path": False}}


def test_compose_files_have_zero_site_packages_bind_mounts_and_standalone_search_rag_dockerfile() -> None:
    # No Compose bind mount may point back into ../images or ./script inside rolling site-packages.
    for path in _ALL_COMPOSE:
        _, doc = _load_compose(path)
        for svc_name, svc in doc["services"].items():
            for volume in svc.get("volumes") or ():
                source = volume["source"] if isinstance(volume, dict) else str(volume).split(":", 1)[0]
                assert not str(source).startswith(("../", "./")), (
                    f"{path.name}:{svc_name} binds relative package path {source!r}"
                )
    # Single authoritative search-rag Dockerfile builds from monorepo root with same-source mactrl-core (P-02, P-21, P-22).
    assert not (_COMPOSE_DIR / "Dockerfile.search-rag").exists(), "Duplicate compose/Dockerfile.search-rag must not exist"
    assert _SEARCH_RAG_DOCKERFILE.is_file(), f"Missing {_SEARCH_RAG_DOCKERFILE}"
    text = _SEARCH_RAG_DOCKERFILE.read_text(encoding="utf-8")
    assert "MACTRL_CORE_SPEC" not in text
    assert "COPY packages/core/pyproject.toml packages/core/pyproject.toml" in text
    assert "COPY packages/core/src packages/core/src" in text
    assert "COPY packages/integrations/search-rag/src packages/integrations/search-rag/src" in text
    assert "./packages/core ./packages/integrations/search-rag" in text


def test_bifrost_compose_exposes_configurable_snapshots_dir() -> None:
    """S-61: bifrost-housekeeper /snapshots mount honors BIFROST_SNAPSHOTS_DIR with a generic fallback."""
    _, doc = _load_compose(_COMPOSE_DIR / "bifrost.compose.yaml")
    volumes = doc["services"]["bifrost-housekeeper"]["volumes"]
    snap_mount = next(v for v in volumes if isinstance(v, str) and v.endswith(":/snapshots"))
    assert snap_mount.startswith("${BIFROST_SNAPSHOTS_DIR:-${PLATFORM_DATA_ROOT:?")
    assert snap_mount.endswith("/bifrost-snapshots}:/snapshots")

