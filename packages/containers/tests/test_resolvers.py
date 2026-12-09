"""External build evidence and Dockerfile cache anchors, with fake processes and HTTP transports."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from mpcore.fs import sha256_hex
from mpcore.process import ProcessResult

from mpcontainers.fingerprint import BuildFingerprintPlanner
from mpcontainers.resolvers import (BaseImageResolver, BuildAnchorResolver, EvidenceCache, build_arg_flags,
                                    copy_sources, dockerfile_arg_defaults, git_clone_refs, go_latest_installs,
                                    inline_pip_requirements, merge_build_args, split_docker_hub_ref)
from mpcontainers.specs import StackSpec

DIGEST = "sha256:" + "d" * 64
SHA = "e" * 40


def result(argv, stdout=b"", *, code=0, stderr=b""):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=stderr, timed_out=False,
                         duration_ms=0)


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_evidence_cache_honours_ttl_and_falls_back_to_stale_values(tmp_path):
    now = [0.0]
    cache = EvidenceCache(tmp_path / "evidence.json", clock=lambda: now[0])
    probes = []

    def probe(value):
        def run():
            probes.append(value)
            return value
        return run

    assert cache.get("k", probe("one")) == "one"
    now[0] = 3599
    assert cache.get("k", probe("two")) == "one" and probes == ["one"]
    now[0] = 3600
    assert cache.get("k", probe("two")) == "two"
    now[0] = 9000
    assert cache.get("k", probe(None)) == "two"  # A failed refresh keeps the last known answer.
    assert cache.get("other", probe(None)) is None
    assert oct((tmp_path / "evidence.json").stat().st_mode & 0o777) == "0o600"


def test_docker_hub_reference_split():
    assert split_docker_hub_ref("python:3.12-slim") == ("library/python", "3.12-slim")
    assert split_docker_hub_ref("falkordb/falkordb:v4.22.2") == ("falkordb/falkordb", "v4.22.2")
    assert split_docker_hub_ref("searxng/searxng") == ("searxng/searxng", "latest")
    assert split_docker_hub_ref("ghcr.io/astral-sh/uv:0.13.4") is None
    assert split_docker_hub_ref("localhost:5000/app:1") is None
    assert split_docker_hub_ref(f"python@{DIGEST}") is None


def test_base_image_resolver_prefers_registry_then_buildx_and_stops_on_rate_limit(tmp_path):
    def registry(request):
        if request.url.host == "auth.docker.io":
            assert request.url.params["scope"] == "repository:library/python:pull"
            return httpx.Response(200, json={"token": "anonymous-token"})
        assert request.method == "HEAD" and request.headers["Authorization"] == "Bearer anonymous-token"
        return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})

    docker_calls = []

    def docker(argv, **kwargs):
        docker_calls.append(argv)
        return result(argv, code=1, stderr=b"toomanyrequests: 429")

    resolver = BaseImageResolver(EvidenceCache(tmp_path / "a.json"), docker=docker, http=client(registry),
                                 sleep=lambda s: None)
    assert resolver("python:3.12-slim") == DIGEST and docker_calls == []

    down = BaseImageResolver(EvidenceCache(tmp_path / "b.json"), docker=docker,
                             http=client(lambda request: httpx.Response(503)), sleep=lambda s: None)
    assert down("ghcr.io/astral-sh/uv:0.13.4") is None
    assert len(docker_calls) == 1  # 429 is quota, not jitter: no retry.

    def buildx(argv, **kwargs):
        return result(argv, DIGEST.encode() + b"\n")

    fallback = BaseImageResolver(EvidenceCache(tmp_path / "c.json"), docker=buildx,
                                 http=client(lambda request: httpx.Response(503)), sleep=lambda s: None)
    assert fallback("ghcr.io/astral-sh/uv:0.13.4") == DIGEST


DOCKERFILE = """FROM python:3.12-slim AS build
ARG PIP_RESOLUTION_FINGERPRINT=""
ENV REPO=https://github.com/example/project.git
ARG PROJECT_UPSTREAM_SHA=""
COPY packages/app/requirements.txt /build/requirements.txt
COPY --from=build /install /usr/local
RUN echo "pip_resolution_fingerprint=${PIP_RESOLUTION_FINGERPRINT}" >/dev/null \\
    && pip install --no-cache-dir --prefix=/install -r /build/requirements.txt
RUN pip install --no-cache-dir ./packages/core "./packages/app[extra]" "httpx>=0.28"
RUN git clone --depth 1 --branch main ${REPO} /src
"""


def anchor_context(tmp_path: Path) -> Path:
    context = tmp_path / "context"
    (context / "packages" / "app").mkdir(parents=True)
    (context / "packages" / "app" / "requirements.txt").write_text("fastapi>=0.115\n")
    (context / "Dockerfile").write_text(DOCKERFILE)
    return context


def test_dockerfile_parsers_follow_the_legacy_rules():
    assert copy_sources(DOCKERFILE) == (["packages/app/requirements.txt"], False)
    assert copy_sources("COPY . /app\n") == ([], True)
    assert git_clone_refs(DOCKERFILE) == [("https://github.com/example/project.git", "main")]
    assert inline_pip_requirements(DOCKERFILE) == ["httpx>=0.28"]
    standalone_df = (
        'FROM python:3.12-slim\nARG MACTRL_CORE_SPEC="mactrl-core>=0.1.0"\n'
        'RUN pip install --no-cache-dir -r requirements.txt "${MACTRL_CORE_SPEC}" .\n'
        'RUN pip install --no-cache-dir "$MACTRL_CORE_SPEC" ".[full]"\n'
    )
    assert inline_pip_requirements(standalone_df) == ["mactrl-core>=0.1.0"]
    assert inline_pip_requirements("RUN pip install $PKG\n") is None
    assert inline_pip_requirements("RUN pip install git+https://example.invalid/org/repo.git@v1.0\n") == [
        "git+https://example.invalid/org/repo.git@v1.0"
    ]
    assert inline_pip_requirements("RUN pip install git+http://insecure.invalid/x\n") is None
    assert merge_build_args({"a": {"X": "1"}, "b": {"X": "1", "Y": "2"}}) == {"X": "1", "Y": "2"}
    with pytest.raises(ValueError, match="differently"):
        merge_build_args({"a": {"X": "1"}, "b": {"X": "2"}})
    assert build_arg_flags({"B": "2", "A": "1"}) == ["--build-arg", "A=1", "--build-arg", "B=2"]


def test_p03_resolvers_honor_compose_build_args_git_https_and_local_pyproject_extras(tmp_path):
    """P-03: inline_pip_requirements & BuildAnchorResolver accept compose_build_args, git+https://, and ./pkg[extra]."""
    (tmp_path / "packages" / "core").mkdir(parents=True)
    (tmp_path / "packages" / "core" / "pyproject.toml").write_text(
        '[project]\nname = "mactrl-core"\ndependencies = ["httpx>=0.27"]\n',
        encoding="utf-8",
    )
    (tmp_path / "packages" / "gateway").mkdir(parents=True)
    (tmp_path / "packages" / "gateway" / "pyproject.toml").write_text(
        '[project]\nname = "uniclaudeproxy"\n'
        'dependencies = ["fastapi>=0.115", "mactrl-core>=0.2.0,<0.3.0"]\n'
        '[project.optional-dependencies]\n'
        'full = ["psycopg[binary]>=3.2", "tiktoken>=0.7"]\n',
        encoding="utf-8",
    )
    df = (
        'FROM python:3.12-slim\n'
        'ARG EXTRA_SPEC="default-pkg>=1.0"\n'
        'RUN pip install --no-cache-dir ./packages/core "./packages/gateway[full]" "$EXTRA_SPEC"\n'
    )
    git_spec = "pkg @ git+https://github.com/example/repo.git@v0.2.0#subdirectory=packages/pkg"
    reqs = inline_pip_requirements(df, context=tmp_path, compose_build_args={"EXTRA_SPEC": git_spec})
    assert reqs == [git_spec, "httpx>=0.27", "fastapi>=0.115", "psycopg[binary]>=3.2", "tiktoken>=0.7"]

    seen: list[str] = []

    def run(argv, **kwargs):
        seen.append(Path(argv[3]).read_text(encoding="utf-8").strip())
        return result(argv, b"fastapi==0.120.0\nhttpx==0.29.0\npsycopg==3.2.4\ntiktoken==0.9.0\n")

    resolver = BuildAnchorResolver(
        EvidenceCache(tmp_path / "ev.json"),
        runner=run,
        http=client(lambda r: None),
        sleep=lambda s: None,
    )
    out = resolver("gateway", tmp_path, df.encode("utf-8"), compose_build_args={"EXTRA_SPEC": git_spec})
    assert out is not None
    assert len(seen) == 1
    assert "psycopg[binary]>=3.2" in seen[0] and "tiktoken>=0.7" in seen[0] and git_spec in seen[0]
    assert "mactrl-core" not in seen[0]


def test_inline_pip_requirements_accepts_https_archive_urls_and_rejects_unsafe_forms():
    tarball = "https://github.com/niuyuanzhao/mactrl-core/archive/refs/tags/v0.1.1.tar.gz"
    gateway_df = (
        'FROM python:3.12-slim\n'
        f'ARG MACTRL_CORE_SPEC="{tarball}"\n'
        'RUN case "$INSTALL_EXTRAS" in \\\n'
        '        full) pip install --no-cache-dir "$MACTRL_CORE_SPEC" ".[full]" ;; \\\n'
        '    esac\n'
    )
    assert inline_pip_requirements(gateway_df) == [tarball]

    for url in (
        tarball,
        "https://example.invalid/releases/pkg-1.0.tgz",
        "https://example.invalid/releases/pkg-1.0.zip",
        "https://example.invalid/wheels/pkg-1.0-py3-none-any.whl",
        f"mactrl-core @ {tarball}",
        f"mactrl-core[extra] @ {tarball}",
    ):
        assert inline_pip_requirements(f'RUN pip install --no-cache-dir "{url}"\n') == [url]

    for rejected in (
        "http://github.com/niuyuanzhao/mactrl-core/archive/refs/tags/v0.1.1.tar.gz",
        "file:///tmp/mactrl-core-0.1.1.tar.gz",
        "https://example.invalid/pkg.tar.bz2",
        "https://example.invalid/pkg.tar.gz?token=abc",
        "https://example.invalid/pkg.tar.gz#egg=pkg",
        "https://example.invalid/my pkg.tar.gz",
        "https://example.invalid/$(whoami).tar.gz",
        "https://example.invalid/`id`.tar.gz",
        "mactrl-core @ http://example.invalid/pkg.tar.gz",
        "$UNDECLARED_SPEC",
        "${UNDECLARED_SPEC}",
    ):
        assert inline_pip_requirements(f'RUN pip install --no-cache-dir "{rejected}"\n') is None, rejected

    # ARG declared without a default stays unexpanded and is rejected.
    assert inline_pip_requirements('ARG MACTRL_CORE_SPEC\nRUN pip install "$MACTRL_CORE_SPEC"\n') is None


def test_anchor_resolver_resolves_https_archive_url_deterministically(tmp_path):
    tarball = "https://github.com/niuyuanzhao/mactrl-core/archive/refs/tags/v0.1.1.tar.gz"
    dockerfile = (
        'FROM python:3.12-slim\n'
        'ARG PIP_RESOLUTION_FINGERPRINT=""\n'
        f'ARG MACTRL_CORE_SPEC="{tarball}"\n'
        'RUN pip install --no-cache-dir "$MACTRL_CORE_SPEC" ".[full]"\n'
    ).encode()
    seen_inputs: list[str] = []

    def run(argv, **kwargs):
        assert argv[:3] == ["uv", "pip", "compile"]
        body = Path(argv[3]).read_text(encoding="utf-8").strip()
        seen_inputs.append(body)
        resolved = f"httpx==0.29.0\nmactrl-core @ {tarball}\n"
        return result(argv, f"# autogenerated from {argv[3]}\n{resolved}".encode())

    resolver = BuildAnchorResolver(EvidenceCache(tmp_path / "e.json"), runner=run, http=client(lambda r: None),
                                   sleep=lambda s: None)
    first = resolver("gateway", tmp_path, dockerfile)
    second = resolver("gateway", tmp_path, dockerfile)
    assert seen_inputs == [tarball, tarball]
    assert first is not None and second == first
    expected_pip = json.dumps([["inline", f"httpx==0.29.0\nmactrl-core @ {tarball}"]], sort_keys=True)
    assert first["evidence"] == {"pip": expected_pip}
    assert first["build_args"] == {"PIP_RESOLUTION_FINGERPRINT": sha256_hex(expected_pip.encode())}


def test_anchor_resolver_computes_pip_and_git_anchors(tmp_path):
    context = anchor_context(tmp_path)
    resolutions = {"fastapi>=0.115": "fastapi==0.120.0\nstarlette==0.48.0", "httpx>=0.28": "httpx==0.29.0"}
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[:3] == ["uv", "pip", "compile"]:
            assert argv[-4:] == ["--python-platform", "linux", "--python-version", "3.12"]
            assert kwargs["env"]["UV_PYTHON_DOWNLOADS"] == "never"
            body = Path(argv[3]).read_text().strip()
            return result(argv, f"# via uv {argv[3]}\n{resolutions[body]}\n".encode())
        if argv[:2] == ["git", "ls-remote"]:
            assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
            return result(argv, f"{SHA}\trefs/heads/main\n".encode())
        raise AssertionError(argv)

    resolver = BuildAnchorResolver(EvidenceCache(tmp_path / "e.json"), runner=run, http=client(lambda r: None),
                                   sleep=lambda s: None)
    found = resolver("app", context, (context / "Dockerfile").read_bytes())
    # Requirement files first, then literal inline distributions, as in the legacy fingerprint.
    pip = json.dumps([["packages/app/requirements.txt", "fastapi==0.120.0\nstarlette==0.48.0"],
                      ["inline", "httpx==0.29.0"]], sort_keys=True)
    assert found["build_args"] == {"PIP_RESOLUTION_FINGERPRINT": sha256_hex(pip.encode()),
                                   "PROJECT_UPSTREAM_SHA": SHA}
    assert found["evidence"]["git:https://github.com/example/project.git#main"] == SHA

    resolutions["fastapi>=0.115"] = ""  # An empty resolution of a non-empty input is a failure.
    assert resolver("app", context, (context / "Dockerfile").read_bytes()) is None


def test_go_latest_anchor_uses_the_module_proxy(tmp_path):
    def proxy(request):
        assert request.url.path == "/github.com/!example/tool/@latest"
        return httpx.Response(200, json={"Version": "v1.2.3"})

    resolver = BuildAnchorResolver(EvidenceCache(tmp_path / "g.json"), runner=lambda argv, **kw: result(argv),
                                   http=client(proxy), sleep=lambda s: None)
    text = b"FROM scratch\nARG TOOL_LATEST_VER=\"\"\nRUN go install github.com/Example/tool@latest\n"
    assert resolver("svc", tmp_path, text) == {"evidence": {"go:github.com/Example/tool": "v1.2.3"},
                                               "build_args": {"TOOL_LATEST_VER": "v1.2.3"}}


def test_go_install_version_forms_follow_floating_and_pinned_declarations():
    assert dockerfile_arg_defaults('ARG A\nARG B=""\nARG C=latest D=v1\nARG E="v 2"\n') == {
        "A": None, "B": "", "C": "latest", "D": "v1", "E": "v 2"}
    floating = ("FROM golang AS tool\nARG TOOL_VERSION=latest\n"
                "RUN go install -trimpath example.com/tool@${TOOL_VERSION}\n")
    assert go_latest_installs(floating) == [("example.com/tool", "TOOL_VERSION")]
    assert go_latest_installs("ARG V\nRUN go install example.com/tool@$V\n") == [("example.com/tool", "V")]
    assert go_latest_installs("RUN go install example.com/tool@latest\n") == [("example.com/tool", None)]
    assert go_latest_installs("ARG V=v1.4.0\nRUN go install example.com/tool@${V}\n") == []
    assert go_latest_installs("ENV V=latest\nRUN go install example.com/tool@${V}\n") == [("example.com/tool", None)]
    with pytest.raises(ValueError, match="not declared"):
        go_latest_installs("RUN go install example.com/tool@${UNSET}\n")


@pytest.mark.parametrize("form", ["latest", "arg"])
def test_go_install_is_tracked_and_pinned_through_the_build_argument(tmp_path, form):
    """The legacy yolonot tracking: each new upstream version changes evidence and the cache-anchor argument."""
    versions = iter(["v1.2.3", "v1.2.4"])

    def proxy(request):
        return httpx.Response(200, json={"Version": next(versions)})

    def resolver():
        # A fresh cache per call: the evidence TTL would otherwise hide the new release for an hour.
        return BuildAnchorResolver(EvidenceCache(tmp_path / f"{next(names)}.json"), runner=lambda argv, **kw: result(argv),
                                   http=client(proxy), sleep=lambda s: None)

    names = iter(range(10))
    if form == "latest":
        text = (b"FROM golang AS yolonot\nARG YOLONOT_LATEST_VER=\"\"\n"
                b"RUN echo \"v=${YOLONOT_LATEST_VER}\" && go install github.com/example/yolonot@latest\n")
        key = "YOLONOT_LATEST_VER"
    else:
        text = (b"FROM golang AS yolonot\nARG YOLONOT_VERSION=latest\n"
                b"RUN go install github.com/example/yolonot@${YOLONOT_VERSION}\n")
        key = "YOLONOT_VERSION"
    first = resolver()("gateway", tmp_path, text)
    second = resolver()("gateway", tmp_path, text)
    assert first["build_args"] == {key: "v1.2.3"} and second["build_args"] == {key: "v1.2.4"}
    assert first["evidence"] != second["evidence"]


def test_undeclared_go_version_variable_blocks_the_anchor(tmp_path):
    resolver = BuildAnchorResolver(EvidenceCache(tmp_path / "u.json"), runner=lambda argv, **kw: result(argv),
                                   http=client(lambda r: httpx.Response(200, json={"Version": "v1"})),
                                   sleep=lambda s: None)
    with pytest.raises(ValueError):
        resolver("gateway", tmp_path, b"FROM golang\nRUN go install example.com/tool@${MISSING}\n")


def test_planner_hashes_anchor_evidence_and_reports_unresolved_anchors(tmp_path):
    tmp_path = tmp_path.resolve()
    context = tmp_path / "context"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM scratch\n")
    stack = StackSpec(name="demo", compose_file=tmp_path / "compose.yaml", project_name="demo")
    document = yaml.safe_dump({"services": {"demo": {"build": {"context": "./context"}}}}).encode()
    evidence = {"value": "one"}

    def anchors(service, path, dockerfile):
        assert service == "demo" and path == context and dockerfile == b"FROM scratch\n"
        if evidence["value"] is None:
            return None
        return {"evidence": {"pip": evidence["value"]}, "build_args": {"PIP_RESOLUTION_FINGERPRINT": "x"}}

    planner = BuildFingerprintPlanner(runner=lambda argv: result(argv, document), anchor_resolver=anchors)
    first = planner.compute(stack)
    assert first.status == "verified" and first.build_args == {"demo": {"PIP_RESOLUTION_FINGERPRINT": "x"}}
    evidence["value"] = "two"
    assert planner.compute(stack).digest != first.digest
    evidence["value"] = None
    missing = planner.compute(stack)
    assert missing.digest is None and missing.unresolved == ["anchors:demo"]
