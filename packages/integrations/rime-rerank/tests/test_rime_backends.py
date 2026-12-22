"""Generative/deterministic backends, Accessibility context lookup, and native helper sources."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys

import httpx
import pytest

from mpcore.process import ProcessResult
from rime_rerank.rime_backends import (
    AXSettings,
    DeterministicBackend,
    GenerativeBackend,
    backend_by_name,
    clean_context,
    load_catalog,
    probe_ax,
    resolve_context,
    _strip_preedit_edge,
)
from rime_rerank.rime_native import (
    ax_probe_build_argv,
    ax_probe_source,
    build_ax_probe,
    check_squirrel_patch,
    squirrel_patch_path,
)
from rime_rerank.rime_protocol import RerankRequest

OVERLAY = Path(__file__).resolve().parents[1] / "src" / "rime_rerank" / "rime_overlay"


def _result(argv, code=0, stdout=b"", stderr=b"", timed_out=False):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=stderr, timed_out=timed_out,
                         duration_ms=0)


def _request(candidates=(), timeout=None, before="前文", after="后文", text="nihao"):
    return RerankRequest("r", text, before, after, tuple(candidates), (text,), timeout)


def test_generative_backend_posts_legacy_body_and_derives_timeout():
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"content": [{"type": "thinking", "thinking": "x"},
                                                     {"type": "text", "text": "答案：你好"}]})

    backend = GenerativeBackend("gen:im-model", transport=httpx.MockTransport(handle))
    assert backend.score(_request(["你好", "拟好"], timeout=2.0)) == [100.0, 0.0]
    assert backend.last_generated == "你好"
    request = seen[0]
    assert str(request.url) == "http://127.0.0.1:9223/v1/messages"
    assert request.headers["x-api-key"] == "sk-local" and request.headers["anthropic-version"] == "2023-06-01"
    assert request.extensions["timeout"]["read"] == 2.0
    body = json.loads(request.content)
    assert (body["model"], body["max_tokens"], body["temperature"]) == ("im-model", 128, 0.1)
    prompt = body["messages"][0]["content"]
    catalog = load_catalog()["generative_prompt"]
    assert prompt.startswith(catalog["header"] + catalog["candidate_note"])
    assert prompt.endswith(catalog["input_label"] + "nihao" + catalog["candidates_label"] + "你好、拟好")

    backend.score(_request())
    no_candidates = json.loads(seen[1].content)["messages"][0]["content"]
    assert catalog["candidate_note"] not in no_candidates and catalog["candidates_label"] not in no_candidates
    assert seen[1].extensions["timeout"]["read"] == 10.0


@pytest.mark.parametrize("failure", ["connect", "status", "json"])
def test_generative_failure_reports_on_stderr_and_scores_zero(failure, capsys):
    def handle(request):
        if failure == "connect":
            raise httpx.ConnectError("refused")
        if failure == "status":
            return httpx.Response(503, json={"content": [{"type": "text", "text": "x"}]})
        return httpx.Response(200, content=b"not json")

    backend = GenerativeBackend(transport=httpx.MockTransport(handle))
    backend.last_generated = "stale"
    assert backend.score(_request(["a", "b"])) == [0.0, 0.0]
    assert backend.last_generated == ""
    captured = capsys.readouterr()
    assert captured.out == "" and "Generative API failed" in captured.err


@pytest.mark.parametrize(("raw", "clean"), [
    ("<think>thinking</think>答案：你好世界。", "你好世界"),
    ("输出: 你好\n这是解释", "你好"),
    ("「“输入法”」", "输入法"),
    ("", ""),
    ("。。。", ""),
    ("use Rime 输入法 now!", "use Rime 输入法 now"),
])
def test_clean_text(raw, clean):
    assert GenerativeBackend.clean_text(raw) == clean


def test_backend_selection_and_gateway_guard():
    assert isinstance(backend_by_name("deterministic"), DeterministicBackend)
    assert backend_by_name("gen:").name == "gen:im-model"
    assert backend_by_name("gen:other", gateway_url="http://localhost:1/").name == "gen:other"
    for bad in ("http://10.0.0.1:9223", "ftp://127.0.0.1", "http://user:pw@127.0.0.1:9223", "http://example.com"):
        with pytest.raises(ValueError, match="loopback"):
            backend_by_name("gen:im-model", gateway_url=bad)
    with pytest.raises(ValueError, match="Unknown"):
        backend_by_name("mlm")


def test_clean_context_folds_only_long_non_cjk_runs():
    assert clean_context("a------b") == "a-b"
    assert clean_context("a-----b") == "a-----b"
    assert clean_context("哈哈哈哈哈哈哈") == "哈哈哈哈哈哈哈"
    assert clean_context("") == ""


def test_preedit_strip_handles_spaced_previews():
    assert _strip_preedit_edge("我用的shurufa", ["shurufa"], from_end=True) == "我用的"
    assert _strip_preedit_edge("我用的 ce shi", ["ceshi"], from_end=True) == "我用的"
    assert _strip_preedit_edge("keep", [], from_end=True) == "keep"
    assert _strip_preedit_edge("ce shi 后面", ["ceshi", "c"], from_end=False) == "后面"
    assert _strip_preedit_edge("输入法后文", ["输入法"], from_end=False) == "后文"


def _probe(tmp_path: Path, payload: dict | str, code: int = 0) -> str:
    script = tmp_path / "context-probe"
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    script.write_text(f"#!/bin/sh\ncat <<'EOF'\n{text}\nEOF\nexit {code}\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def test_resolve_context_prefers_probe_and_falls_back_per_side(tmp_path):
    binary = _probe(tmp_path, {"context_before": "前面的话 shurufa", "context_after": "", "app_name": "Notes",
                               "bundle_id": "com.example.notes", "before_source": "ax_string_for_range"})
    before, after, info = resolve_context("lua-b", "lua-a", ["shurufa"], AXSettings(binary=binary, timeout_s=5,
                                                                                     max_chars=3))
    assert (before, after) == ("面的话", "lua-a")
    assert info == {"source": "ax", "app_name": "Notes", "bundle_id": "com.example.notes",
                    "before_source": "ax_string_for_range", "after_source": "fallback"}


def test_resolve_context_fallbacks(tmp_path):
    settings = AXSettings(binary=_probe(tmp_path, {"error": "accessibility_not_trusted"}), timeout_s=5)
    assert resolve_context("b", "a", [], settings) == ("b", "a", {"source": "fallback",
                                                                   "ax_error": "accessibility_not_trusted"})
    for broken in ("not json", "[1]"):
        assert resolve_context("b", "a", [], AXSettings(binary=_probe(tmp_path, broken), timeout_s=5))[2] == {
            "source": "fallback"}
    assert probe_ax(str(tmp_path / "missing"), 1.0) is None
    assert probe_ax(None, 1.0) is None
    timed_out = probe_ax(_probe(tmp_path, {}), 1.0, runner=lambda argv, timeout: _result(argv, None, timed_out=True))
    assert timed_out is None
    with pytest.raises(ValueError):
        AXSettings(max_chars=0)


def test_ax_probe_build_uses_swiftc_and_reports_failures(tmp_path):
    calls = []

    def runner(argv, timeout):
        calls.append((argv, timeout))
        return _result(argv)

    output = tmp_path / "bin" / "context-probe"
    build_ax_probe(output, runner=runner)
    assert calls == [(ax_probe_build_argv(ax_probe_source(), output), 300.0)]
    assert calls[0][0][:5] == ["xcrun", "-sdk", "macosx", "swiftc", "-O"] and output.parent.is_dir()
    with pytest.raises(RuntimeError, match="exited 1: error: no such module"):
        build_ax_probe(output, runner=lambda argv, timeout: _result(argv, 1, stderr=b"error: no such module"))
    with pytest.raises(ValueError):
        build_ax_probe(Path("relative"), runner=runner)
    source = ax_probe_source().read_text(encoding="utf-8")
    for key in ("context_before", "context_after", "app_name", "bundle_id", "dispatch_strategy",
                "accessibility_not_trusted", "maxContextChars = 96"):
        assert key in source


def test_squirrel_patch_check_clones_into_empty_dir_and_applies(tmp_path):
    calls = []
    workdir = tmp_path / "squirrel"
    check_squirrel_patch(workdir, runner=lambda argv, timeout: calls.append(argv) or _result(argv))
    assert calls == [["git", "clone", "--depth", "1", "https://github.com/rime/squirrel.git", str(workdir)],
                     ["patch", "-d", str(workdir), "-p1", "-i", str(squirrel_patch_path())]]
    workdir.mkdir()
    (workdir / "keep").write_text("x")
    with pytest.raises(ValueError, match="empty"):
        check_squirrel_patch(workdir, runner=lambda argv, timeout: pytest.fail("must not run"))


def test_patch_properties_are_the_ones_the_lua_reads():
    patch = squirrel_patch_path().read_text(encoding="utf-8")
    published = set(re.findall(r'set_property\(session, "([a-z_]+)"', patch))
    read = set()
    for path in (OVERLAY / "lua").glob("*.lua"):
        read |= set(re.findall(r'context_property\(context, "([a-z_]+)"\)', path.read_text(encoding="utf-8")))
    assert published == read == {"surrounding_text_before", "surrounding_text_after"}
    assert "maxContextChars = 96" in patch


def _legacy_package():
    root = os.environ.get("MP_PARITY_LEGACY_ROOT")
    if not root:
        pytest.skip("MP_PARITY_LEGACY_ROOT is not set.")
    package = Path(root) / "input-method" / "squirrel" / "reranker" / "rerank"
    spec = importlib.util.spec_from_file_location("legacy_rerank", package / "__init__.py",
                                                  submodule_search_locations=[str(package)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["legacy_rerank"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("legacy_rerank", None)
        raise
    return module


def test_generative_request_matches_legacy_bytes(monkeypatch):
    legacy = _legacy_package()
    try:
        generative = sys.modules["legacy_rerank.generative_backend"]
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["body"], captured["timeout"] = json.loads(request.data), timeout
            return io.BytesIO(json.dumps({"content": [{"type": "text", "text": "答案：你好"}]}).encode())

        monkeypatch.setattr(generative.urllib.request, "urlopen", fake_urlopen)
        ours = {}

        def handle(request):
            ours["body"], ours["timeout"] = json.loads(request.content), request.extensions["timeout"]["read"]
            return httpx.Response(200, json={"content": [{"type": "text", "text": "答案：你好"}]})

        for candidates, timeout in ((["你好", "拟好"], 2.0), ([], None)):
            old = legacy.RerankRequest("r", "nihao", "前文", "后文", list(candidates), timeout)
            assert legacy.GenerativeBackend("im-model").score(old) == GenerativeBackend(
                transport=httpx.MockTransport(handle)).score(_request(candidates, timeout))
            assert ours["body"] == captured["body"] and ours["timeout"] == captured["timeout"]
        for raw in ("<think>x</think>答案：你好世界。", "输出: 你好\n解释", "「“输入法”」"):
            assert legacy.GenerativeBackend("im-model")._clean(raw) == GenerativeBackend.clean_text(raw)
        smoke = (["输入法", "书", "鼠", "上下文"], "shurufa", "我正在测试 rime", "的候选排序")
        old = legacy.RerankRequest("s", smoke[1], smoke[2], smoke[3], smoke[0])
        assert legacy.DeterministicBackend().score(old) == DeterministicBackend().score(
            RerankRequest("s", smoke[1], smoke[2], smoke[3], tuple(smoke[0])))
    finally:
        for name in [name for name in sys.modules if name.startswith("legacy_rerank")]:
            sys.modules.pop(name)
