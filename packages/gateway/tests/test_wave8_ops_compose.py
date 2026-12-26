"""Wave 8 C8/D1: gateway and Bifrost compose wiring, images, and product-repo hygiene of the ops modules."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from mpgateway_offload.review_files import ROOTS

_PLATFORM = Path(__file__).resolve().parents[3]
_COMPOSE = _PLATFORM / "packages" / "containers" / "compose"
_GATEWAY_DOCKERFILE = _PLATFORM / "packages" / "gateway" / "Dockerfile"
_FRONTDOOR_DOCKERFILE = _PLATFORM / "native" / "frontdoor" / "Dockerfile"
_SETTINGS_FILES = ("routes.yaml", "claude-baseline.json", "claude-code-features.json", "agy-features.json", "agy-safety-policy.json",
                   "codex-features.json", "model-context.json", "model-context-overrides.json", "compaction.json",
                   "decision-policy.json", "subagent-policy.json", "bridge-catalogs.json", "pricing-aliases.json",
                   "trusted-remote.json")
_OPS_MODULES = ("perf_pg.py", "perf_api.py", "telemetry.py", "admission.py", "bifrost_logs.py", "pricing.py",
                "hygiene.py", "release.py", "release_api.py")
_FORBIDDEN = [re.compile("/" + "Users/"), re.compile(r"\.nosync\b"), re.compile(r"\.ts" + r"\.net\b"),
              re.compile("Documents/" + "MacOS")]


def _doc(name: str) -> dict:
    return yaml.safe_load((_COMPOSE / name).read_text(encoding="utf-8"))


def _flag(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


def test_frontdoor_publishes_the_legacy_port_with_legacy_limits() -> None:
    front = _doc("gateway.compose.yaml")["services"]["frontdoor"]
    assert front["ports"] == ["127.0.0.1:${GATEWAY_PORT:-9223}:9223"]
    assert front["read_only"] is True and front["user"] == "65532:65532" and front["cap_drop"] == ["ALL"]
    assert front["stop_grace_period"] == "60s" and "depends_on" not in front
    assert front["tmpfs"] == ["/run/ucp-frontdoor:size=${UCP_FRONT_SPOOL_TMPFS_BYTES:-285212672},mode=0700,uid=65532,gid=65532"]
    env = front["environment"]
    assert env["UCP_FRONT_LISTEN"] == ":9223" and env["UCP_FRONT_TARGET"] == "http://gateway:9223"
    assert env["UCP_FRONT_WORKER_BOOT"] == "" and env["UCP_FRONT_CONTROL_SOCKET"] == "/run/ucp-frontdoor/control.sock"
    assert env["UCP_FRONT_EGRESS_CA_DIR"] == "/var/lib/ucp-frontdoor/ca"
    assert front["volumes"] == [
        "${PLATFORM_DATA_ROOT:?Set PLATFORM_DATA_ROOT to your local container data root}/frontdoor-ca:/var/lib/ucp-frontdoor/ca"
    ]
    for name, default in (("MAX_QUEUE", "32"), ("MAX_ACTIVE", "64"), ("MAX_BODY_BYTES", "67108864"),
                          ("MAX_QUEUE_BYTES", "268435456"), ("QUEUE_WAIT_SECONDS", "300"), ("UPLOAD_SECONDS", "120")):
        assert env[f"UCP_FRONT_{name}"] == f"${{UCP_FRONT_{name}:-{default}}}"
    assert set(front["networks"]) == {"frontdoor-ingress", "gateway-internal"}
    raw_ctx = front["build"]["context"]
    default_ctx = raw_ctx.split(":-", 1)[1].rstrip("}") if ":-" in raw_ctx else raw_ctx
    assert (_COMPOSE / default_ctx / "main.go").resolve().is_file() or (_PLATFORM / "native" / "frontdoor" / "main.go").is_file()


def test_worker_is_private_and_wired_to_bifrost_state_pricing_and_settings() -> None:
    doc = _doc("gateway.compose.yaml")
    gateway = doc["services"]["gateway"]
    assert "ports" not in gateway and gateway["expose"] == ["9223"]
    assert gateway["networks"]["gateway-internal"]["aliases"] == ["gateway"]
    assert set(gateway["networks"]) == {"gateway-internal", "gateway-egress", "bifrost"}
    assert doc["networks"]["gateway-internal"]["internal"] is True
    assert doc["networks"]["bifrost"] == {"external": True,
                                          "name": "${BIFROST_NETWORK:-mactrl-bifrost_bifrost-internal}"}
    assert gateway["extra_hosts"] == ["host.docker.internal:host-gateway"]
    assert gateway["stop_grace_period"] == "60s" and gateway["read_only"] is True and gateway["user"] == "65532:65532"
    assert all(entry["required"] is False for entry in gateway["env_file"])
    assert [e["path"].split(":?")[0] for e in gateway["env_file"]] == [
        "${GATEWAY_ENV_FILE", "${GATEWAY_CPA_MANAGEMENT_ENV_FILE", "${GATEWAY_PG_ENV_FILE"]
    env = gateway["environment"]
    assert env["MPGATEWAY_PG_DSN"] == "host=postgres port=5432 dbname=bifrost user=bifrost"
    assert env["TMPDIR"] == "/data/tmp" and env["HOME"] == "/data" and "PGPASSWORD" not in env
    volumes = gateway["volumes"]
    assert volumes[0] == "${PLATFORM_DATA_ROOT:?Set PLATFORM_DATA_ROOT to your local container data root}/gateway:/data"
    binds = {v["target"]: v for v in volumes[1:]}
    # A review gets the scripts of one command in empty in-memory folders; no folder of the machine is mounted for it.
    assert {entry.split(":")[0] for entry in gateway["tmpfs"]} == set(ROOTS) and not set(ROOTS) & set(binds)
    assert all("mode=0700,uid=65532,gid=65532" in entry and "size=16m" in entry for entry in gateway["tmpfs"])
    assert binds["/gateway-pricing"]["read_only"] is True and binds["/gateway-pricing"]["source"].endswith("}/bifrost")
    _overridable = {
        "pricing-aliases.json": "GATEWAY_PRICING_ALIASES_FILE",
        "trusted-remote.json": "GATEWAY_TRUSTED_REMOTE_FILE",
    }
    for name in _SETTINGS_FILES:
        bind = binds[f"/etc/mpgateway/{name}"]
        assert bind["type"] == "bind" and bind["read_only"] is True and bind["bind"]["create_host_path"] is False
        src = bind["source"]
        override_var = _overridable.get(name)
        if override_var:
            assert src.startswith(f"${{{override_var}:-${{GATEWAY_SETTINGS_DIR:?") and src.endswith(f"}}/{name}}}"), src
        else:
            assert src.startswith("${GATEWAY_SETTINGS_DIR:?") and src.endswith(f"}}/{name}"), src
    assert binds["/cpa-logs"]["read_only"] is True
    assert len(binds) == 2 + len(_SETTINGS_FILES)
    command = gateway["command"]
    assert command[:3] == ["python3", "-m", "mpgateway"] and "--allow-private-upstreams" in command
    assert _flag(command, "--routes") == "/etc/mpgateway/routes.yaml"
    assert _flag(command, "--settings-dir") == "/etc/mpgateway" and _flag(command, "--data-dir") == "/data"
    assert _flag(command, "--host") == "0.0.0.0" and _flag(command, "--port") == "9223"
    assert _flag(command, "--upstream-base-url") == "${CPA_API_BASE:-http://host.docker.internal:8317/v1}"
    assert _flag(command, "--upstream-key-env") == "CPA_API_KEY"
    assert _flag(command, "--cpa-management-key-env") == "CPA_MANAGEMENT_KEY"
    assert _flag(command, "--perf-pg-dsn-ref") == _flag(command, "--bifrost-pg-dsn-ref") == "env:MPGATEWAY_PG_DSN"
    assert _flag(command, "--pricing-db") == "/gateway-pricing/config.db"
    assert _flag(command, "--worker-generation") == "${GATEWAY_WORKER_GENERATION:-auto}"
    assert "--enable-harness" in command and "--enable-offload" in command
    assert "127.0.0.1:9223/health" in gateway["healthcheck"]["test"][-1]


def test_bifrost_postgres_answers_to_the_legacy_hostname_and_setup_token_passes_through() -> None:
    doc = _doc("bifrost.compose.yaml")
    postgres = doc["services"]["bifrost-postgres"]
    assert postgres["image"] == "${BIFROST_PG_IMAGE:-postgres:16-alpine}"
    assert postgres["networks"]["bifrost-internal"]["aliases"] == ["postgres"]
    assert doc["networks"]["bifrost-internal"]["internal"] is True
    bifrost = doc["services"]["bifrost"]
    assert bifrost["env_file"] == [{"path": "${BIFROST_ENV_FILE:?Set BIFROST_ENV_FILE to the Bifrost environment file path}",
                                    "required": False}]
    assert "bifrost-housekeeper" in doc["services"]
    assert bifrost["volumes"][0].endswith("}/bifrost:/app/data")


def test_gateway_image_carries_psycopg_plugins_and_yolonot() -> None:
    raw = _GATEWAY_DOCKERFILE.read_text(encoding="utf-8")
    assert 'FROM golang:1.26 AS yolonot' in raw and 'ARG YOLONOT_LATEST_VER=""' in raw
    assert 'echo "yolonot_ver=${YOLONOT_LATEST_VER}"' in raw
    assert "go install github.com/sezaakgun/yolonot@latest" in raw
    assert "COPY --from=yolonot /go/bin/yolonot /usr/local/bin/yolonot" in raw
    assert 'ARG INSTALL_EXTRAS="full"' in raw and '"./packages/gateway[full]"' in raw
    assert "./packages/gateway-harness" in raw and "./packages/gateway-offload" in raw
    assert 'import psycopg, mpgateway_harness, mpgateway_offload' in raw
    assert "EXPOSE 9223" in raw and "USER 65532:65532" in raw and "TMPDIR=/data/tmp" in raw
    cmd = raw[raw.index("CMD ["):]
    for token in ('"--settings-dir", "/etc/mpgateway"', '"--data-dir", "/data"', '"--port", "9223"'):
        assert token in cmd


def test_frontdoor_image_has_a_build_target_and_serves_the_legacy_port() -> None:
    raw = _FRONTDOOR_DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"^FROM golang:\S+ AS build$", raw, re.M)
    assert "COPY go.mod *.go ./" in raw and "go test" not in raw
    assert "EXPOSE 9223" in raw and 'CMD ["serve"]' in raw and "USER nonroot:nonroot" in raw


def test_ops_sources_and_compose_files_are_free_of_personal_data() -> None:
    sources = [_PLATFORM / "packages" / "gateway" / "src" / "mpgateway" / name for name in _OPS_MODULES]
    sources += [_COMPOSE / "gateway.compose.yaml", _COMPOSE / "bifrost.compose.yaml", _GATEWAY_DOCKERFILE,
                _FRONTDOOR_DOCKERFILE, _PLATFORM / "native" / "frontdoor" / "main.go"]
    for path in sources:
        text = path.read_text(encoding="utf-8")
        for pattern in _FORBIDDEN:
            assert pattern.search(text) is None, f"{pattern.pattern} in {path.name}"
        assert not re.search(r"[一-鿿]", text), f"non-English text in {path.name}"
