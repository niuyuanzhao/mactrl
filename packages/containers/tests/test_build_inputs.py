"""Build-input scope of the fingerprint: COPY/ADD sources, .dockerignore rules and the platform-wide contexts."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mpcore.process import ProcessResult

from mpcontainers.catalog import default_compose_dir
from mpcontainers.fingerprint import BuildFingerprintPlanner, build_context_sources, dockerignore_matcher
from mpcontainers.specs import StackSpec


def _result(argv, stdout=b""):
    return ProcessResult(argv=list(argv), returncode=0, stdout=stdout, stderr=b"", timed_out=False, duration_ms=0)


def _planner(tmp_path: Path, build: dict) -> tuple[BuildFingerprintPlanner, StackSpec]:
    document = yaml.safe_dump({"services": {"app": {"build": build}}}).encode()
    stack = StackSpec(name="app", compose_file=tmp_path / "compose.yaml", project_name="app")
    return BuildFingerprintPlanner(runner=lambda argv: _result(argv, document)), stack


@pytest.fixture
def context(tmp_path):
    root = tmp_path.resolve() / "ctx"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "Dockerfile").write_text("FROM scratch\nCOPY requirements.txt /r.txt\nCOPY src /src\n")
    (root / "requirements.txt").write_text("httpx\n")
    (root / "src" / "pkg" / "mod.py").write_text("x = 1\n")
    (root / "docs" / "notes.md").write_text("draft\n")
    (root / "unrelated.txt").write_text("a\n")
    return root


def test_only_copied_sources_and_the_dockerfile_change_the_digest(context):
    planner, stack = _planner(context.parent, {"context": "./ctx"})
    first = planner.compute(stack)
    assert first.status == "verified"
    (context / "unrelated.txt").write_text("b\n")
    (context / "docs" / "notes.md").write_text("edited\n")
    (context / "loose-link").symlink_to(context / "unrelated.txt")  # Never sent: not refused.
    assert planner.compute(stack).digest == first.digest
    (context / "src" / "pkg" / "mod.py").write_text("x = 2\n")
    second = planner.compute(stack)
    assert second.digest != first.digest
    (context / "Dockerfile").write_text("FROM scratch\nCOPY requirements.txt /r.txt\nCOPY src /src\n# note\n")
    assert planner.compute(stack).digest != second.digest


def test_symlink_inside_a_copied_source_is_refused(context):
    planner, stack = _planner(context.parent, {"context": "./ctx"})
    (context / "src" / "escape").symlink_to(context.parent)
    assert planner.compute(stack).status == "error"


def test_missing_copy_source_is_recorded_and_its_appearance_changes_the_digest(context):
    (context / "Dockerfile").write_text("FROM scratch\nCOPY generated.json /g.json\n")
    planner, stack = _planner(context.parent, {"context": "./ctx"})
    absent = planner.compute(stack)
    assert absent.status == "verified"
    (context / "generated.json").write_text("{}\n")
    assert planner.compute(stack).digest != absent.digest


def test_dockerignore_excludes_whole_context_inputs_with_exceptions(context):
    (context / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n")
    (context / ".dockerignore").write_text("# comment\ndocs/\n*.txt\n!requirements.txt\n")
    planner, stack = _planner(context.parent, {"context": "./ctx"})
    first = planner.compute(stack)
    (context / "docs" / "notes.md").write_text("ignored\n")
    (context / "unrelated.txt").write_text("ignored\n")
    assert planner.compute(stack).digest == first.digest
    (context / "requirements.txt").write_text("httpx>=1\n")  # Re-included by the exception rule.
    second = planner.compute(stack)
    assert second.digest != first.digest
    (context / ".dockerignore").write_text("docs/\n*.txt\n")  # The ignore file itself is an input.
    assert planner.compute(stack).digest != second.digest


def test_dockerfile_specific_ignore_file_takes_precedence(context):
    (context / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n")
    (context / ".dockerignore").write_text("unrelated.txt\n")
    (context / "Dockerfile.dockerignore").write_text("docs\n")
    planner, stack = _planner(context.parent, {"context": "./ctx", "dockerfile": "Dockerfile"})
    first = planner.compute(stack)
    (context / "docs" / "notes.md").write_text("ignored by the specific file\n")
    assert planner.compute(stack).digest == first.digest
    (context / "unrelated.txt").write_text("not ignored: the root file is not consulted\n")
    assert planner.compute(stack).digest != first.digest


@pytest.mark.parametrize(("rules", "path", "ignored"), [
    ("config/\n", "config/config.yaml", True),
    ("*.pyc\n", "x.pyc", True),
    ("*.pyc\n", "pkg/x.pyc", False),  # Docker's `*` stays within one path component.
    ("**/*.pyc\n", "pkg/sub/x.pyc", True),
    ("**/*.pyc\n", "x.pyc", True),
    ("a/**/b\n", "a/b", True),
    ("a/**/b\n", "a/x/y/b/c", True),
    ("docs\n!docs/keep.md\n", "docs/keep.md", False),
    ("docs\n!docs/keep.md\n", "docs/drop.md", True),
    ("/abs\n", "abs/file", True),
    ("fi?e\n", "file", True),
    ("fi?e\n", "fi/e", False),
    ("[ab].txt\n", "b.txt", True),
    ("a.b\n", "axb", False),
])
def test_dockerignore_matcher_follows_docker_semantics(rules, path, ignored):
    assert dockerignore_matcher(rules)[0](path) is ignored


def test_undecidable_sources_select_the_whole_context():
    assert build_context_sources(b"FROM x\nCOPY --chmod=755 a.sh ./b/ /dst/\n") == (["a.sh", "b"], False)
    assert build_context_sources(b"FROM x\nCOPY --from=builder /x /y\n") == ([], False)
    assert build_context_sources(b"FROM x\nCOPY *.go ./\n")[1] is True


def test_pf07_absolute_context_with_symlink_prefix_succeeds_while_interior_symlinks_fail(context, tmp_path):
    """PF-07: absolute context root behind a symlinked prefix (e.g. /tmp -> /private/tmp) succeeds while interior symlinks still fail."""
    baseline_planner, baseline_stack = _planner(context.parent, {"context": "./ctx"})
    baseline = baseline_planner.compute(baseline_stack)
    assert baseline.status == "verified"

    # Symlinked ancestor prefix (analogous to macOS /tmp -> /private/tmp or MACTRL_SOURCE_DIR=/tmp/stage).
    link_prefix = tmp_path / "sym-prefix"
    link_prefix.symlink_to(context.parent, target_is_directory=True)
    planner_prefix, stack_prefix = _planner(tmp_path, {"context": str(link_prefix / "ctx")})
    via_prefix = planner_prefix.compute(stack_prefix)
    assert via_prefix.status == "verified"
    assert via_prefix.inputs["context:app"] == baseline.inputs["context:app"]

    # Direct absolute symlink to context root (analogous to MACTRL_SOURCE_DIR=/tmp/link-to-repo).
    link_root = tmp_path / "sym-ctx"
    link_root.symlink_to(context, target_is_directory=True)
    planner_root, stack_root = _planner(tmp_path, {"context": str(link_root)})
    via_root = planner_root.compute(stack_root)
    assert via_root.status == "verified"
    assert via_root.inputs["context:app"] == baseline.inputs["context:app"]

    # Interior symlinks inside the context remain strictly rejected by O_NOFOLLOW.
    (context / "src" / "escape").symlink_to(context.parent)
    assert planner_prefix.compute(stack_prefix).status == "error"
    assert planner_root.compute(stack_root).status == "error"

    assert build_context_sources(b'FROM x\nCOPY ["a b", "/dst/"]\n')[1] is True
    assert build_context_sources(b"FROM x\nRUN --mount=type=bind,source=req.txt,target=/r pip install -r /r\n")[1]
    assert build_context_sources(b"FROM x\nRUN --mount=type=bind,from=builder,target=/b true\n") == ([], False)
    assert build_context_sources(b"FROM x\nCOPY ./ /app\n")[1] is True
    with pytest.raises(ValueError, match="leaves the build context"):
        build_context_sources(b"FROM x\nCOPY ../secret /x\n")


def test_monorepo_search_rag_context_ignores_unrelated_files(tmp_path):
    """The monorepo search-rag Dockerfile copies packages/core and packages/integrations/search-rag; unrelated files are ignored."""
    root = tmp_path.resolve() / "monorepo"
    root.mkdir(parents=True)
    real_df = Path(__file__).resolve().parents[2] / "integrations" / "search-rag" / "Dockerfile"
    df_rel = "packages/integrations/search-rag/Dockerfile"
    (root / df_rel).parent.mkdir(parents=True, exist_ok=True)
    (root / df_rel).write_text(real_df.read_text(encoding="utf-8"), encoding="utf-8")
    for relative in (
        "packages/core/pyproject.toml",
        "packages/core/src/mpcore/__init__.py",
        "packages/integrations/search-rag/pyproject.toml",
        "packages/integrations/search-rag/requirements.txt",
        "packages/integrations/search-rag/src/mpsearchrag/server.py",
        "docs/notes.md",
        "README.md",
    ):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text("original\n")
    document = yaml.safe_dump({"services": {"searxng-bridge": {"build": {
        "context": "./monorepo", "dockerfile": df_rel}}}}).encode()
    stack = StackSpec(name="search-rag", compose_file=tmp_path.resolve() / "search-rag.compose.yaml",
                      project_name="search-rag")
    planner = BuildFingerprintPlanner(runner=lambda argv: _result(argv, document), resolvers={"base": lambda key: "x"})
    first = planner.compute(stack)
    assert first.status == "verified", first
    (root / "docs/notes.md").write_text("docs change\n")
    (root / "README.md").write_text("readme change\n")
    assert planner.compute(stack).digest == first.digest
    (root / "packages/integrations/search-rag/src/mpsearchrag/server.py").write_text("bridge change\n")
    assert planner.compute(stack).digest != first.digest


def test_fingerprint_forwards_compose_build_args_to_anchor_resolver(tmp_path):
    """S-60 / P-03: Compose build.args override Dockerfile ARG defaults during anchor resolution."""
    from mpcontainers.resolvers import BuildAnchorResolver, EvidenceCache
    import httpx

    root = tmp_path.resolve() / "service"
    root.mkdir(parents=True)
    dockerfile = (
        'FROM python:3.12-slim\n'
        'ARG PIP_RESOLUTION_FINGERPRINT=""\n'
        'ARG EXTRA_SPEC="demo-pkg>=0.1.0"\n'
        'COPY requirements.txt ./\n'
        'RUN pip install --no-cache-dir -r requirements.txt "${EXTRA_SPEC}" .\n'
    )
    (root / "Dockerfile").write_text(dockerfile)
    (root / "pyproject.toml").write_text("[project]\nname='demo-svc'\n")
    (root / "requirements.txt").write_text("fastapi>=0.115\n")

    tarball_url = "https://github.com/example/mactrl-core/archive/refs/tags/v0.1.1.tar.gz"
    document = yaml.safe_dump({
        "services": {
            "searxng-bridge": {
                "build": {
                    "context": "./service",
                    "dockerfile": "Dockerfile",
                    "args": {"EXTRA_SPEC": tarball_url},
                }
            }
        }
    }).encode()
    stack = StackSpec(
        name="search-rag",
        compose_file=tmp_path.resolve() / "search-rag.compose.yaml",
        project_name="search-rag",
    )

    seen_requirements: list[str] = []

    def fake_uv(argv, **kwargs):
        if argv[:3] == ["uv", "pip", "compile"]:
            req_path = Path(argv[3])
            seen_requirements.append(req_path.read_text(encoding="utf-8").strip())
            return _result(argv, stdout=b"mactrl-core==0.1.1\n")
        return _result(argv, stdout=document)

    resolver = BuildAnchorResolver(
        EvidenceCache(tmp_path / "evidence.json"),
        runner=fake_uv,
        http=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503))),
        sleep=lambda _: None,
    )
    planner = BuildFingerprintPlanner(
        runner=lambda argv: _result(argv, document),
        resolvers={"base": lambda key: "sha256:" + "a" * 64},
        anchor_resolver=resolver,
    )
    computed = planner.compute(stack)
    assert computed.status == "verified", computed
    assert tarball_url in seen_requirements
    assert "mactrl-core>=0.1.0" not in seen_requirements

