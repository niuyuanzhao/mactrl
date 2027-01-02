"""Translation: document-scoped cache store and wire protocol, verbatim prompts, and fixed gateway requests."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from documents_testkit import FETCH, make_config, serve_app
from mpdocuments import translate_client as tc
from mpdocuments.bundle import DocumentsBundle
from mpdocuments.translation import TranslationCacheStore, normalize_scope
from mpworkspace.app import create_workspace_app

_PROMPT_SHA256 = {
    "figure_geometry.txt": "7ed3aaa9ee7d88cda0bd37486bad325ed75b7d9bc225336eaa90a33e64efc40e",
    "furniture_ask.txt": "6c4aceeb1cc157fab460700a24f93c61e2c2676a0e2134ee33baeec689ce0487",
    "furniture_body.txt": "877ccacbca99e9a8b6fe6a89ba475aaf175ae66d8f8effeefeb15fd631132be4",
    "stage1_transcribe.txt": "2f1f57589a8d752c749ebda521450e303ad88bffb9766047f779fd23ca77acc4",
    "stage2_translate.txt": "33149a56990cc9ccf226851f6acfe3dd3b4aa8f206d5df2b4dc912e3e8feef16",
    "translate_text.txt": "8df30ceed53f4baa30ce524eddf36613d206d790475e9679acabedd45140a686",
}
_LEGACY_NAMES = {
    "TR_SYSTEM": "translate_text.txt", "TR_GEO_SYSTEM": "figure_geometry.txt", "TR_S1_SYSTEM": "stage1_transcribe.txt",
    "TR_S2_SYSTEM": "stage2_translate.txt", "TR_FURN_SYSTEM": "furniture_body.txt",
    "TR_FURN_ASK_SYSTEM": "furniture_ask.txt",
}


def _env(s2v: int, zh: str = "", en: str = "@@B\nHello world.") -> str:
    return json.dumps({"v": 5, "s2v": s2v, "en": en, "zh": zh, "ov": 0, "ovt": ""})


@pytest.fixture
def store(tmp_path: Path):
    cache = TranslationCacheStore(tmp_path / "translation.sqlite3")
    try:
        yield cache
    finally:
        cache.close()


def test_same_block_ids_in_two_documents_never_share_entries(store: TranslationCacheStore) -> None:
    assert store.put_many([("a/paper.pdf", "p-1", _env(6, "甲文档译文")), ("b/paper.pdf", "p-1", _env(6, "乙文档译文"))]) == (2, 2)
    assert json.loads(store.get_many("a/paper.pdf", ["p-1"])["p-1"])["zh"] == "甲文档译文"
    assert json.loads(store.get_many("b/paper.pdf", ["p-1"])["p-1"])["zh"] == "乙文档译文"
    assert store.get_many("c/fresh.pdf", ["p-1"]) == {}
    # Purging or reconciling one document never touches the other.
    assert store.purge("a/paper.pdf", ["p-1"]) == 1
    assert "p-1" in store.get_many("b/paper.pdf", ["p-1"])
    with pytest.raises(ValueError):
        store.get_many("", ["p-1"])


def test_negative_control_scratch_copy_without_scope_predicate_leaks(tmp_path: Path) -> None:
    """Mutation check on a scratch copy: dropping the scope predicate makes document B read document A."""
    import mpdocuments.translation as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    needle = '"SELECT key, value, t FROM translation_entry WHERE scope=? AND key IN (SELECT value FROM json_each(?))",\n                (canon, json.dumps(wanted)),'
    assert needle in source
    mutated = source.replace(needle, '"SELECT key, value, t FROM translation_entry WHERE ? IS NOT NULL AND key IN (SELECT value FROM json_each(?))",\n                (canon, json.dumps(wanted)),')
    namespace: dict[str, object] = {"__name__": "mutated_translation"}
    exec(compile(mutated, "mutated_translation", "exec"), namespace)
    leaky = namespace["TranslationCacheStore"](tmp_path / "leaky.sqlite3")
    try:
        leaky.put_many([("a.pdf", "p-1", _env(6, "甲"))])
        assert leaky.get_many("b.pdf", ["p-1"]) != {}
    finally:
        leaky.close()


def test_read_back_returns_stage1_then_stage2_and_never_regresses(store: TranslationCacheStore) -> None:
    stage1 = _env(6, "")
    stage2 = _env(6, "你好，世界。")
    assert store.put_many([("doc.pdf", "tp:5:zh-Hans:im-model:abc", stage1)]) == (1, 1)
    assert store.get_many("doc.pdf", ["tp:5:zh-Hans:im-model:abc"]) == {"tp:5:zh-Hans:im-model:abc": stage1}
    assert store.put_many([("doc.pdf", "tp:5:zh-Hans:im-model:abc", stage2)]) == (1, 1)
    assert store.get_many("doc.pdf", ["tp:5:zh-Hans:im-model:abc"])["tp:5:zh-Hans:im-model:abc"] == stage2
    # A late stage-1 checkpoint or an older client's lower version never overwrites the completed result.
    assert store.put_many([("doc.pdf", "tp:5:zh-Hans:im-model:abc", stage1)]) == (1, 0)
    assert store.put_many([("doc.pdf", "tp:5:zh-Hans:im-model:abc", _env(5, "旧版"))]) == (1, 0)
    assert store.get_many("doc.pdf", ["tp:5:zh-Hans:im-model:abc"])["tp:5:zh-Hans:im-model:abc"] == stage2
    # Opaque non-JSON values are stored as-is (legacy text path).
    assert store.put_many([("notes.md", "tp:5:zh-Hans:im-model:t1", "纯文本译文")]) == (1, 1)
    assert store.get_many("notes.md", ["tp:5:zh-Hans:im-model:t1"]) == {"tp:5:zh-Hans:im-model:t1": "纯文本译文"}


def test_reconcile_purge_generation_fence_and_sweep(store: TranslationCacheStore) -> None:
    store.put_many([("d.pdf", "k1", _env(6, "一")), ("d.pdf", "k2", _env(6, "二"))])
    generation = store.source_generation("d.pdf")
    assert generation == 2
    with pytest.raises(ValueError):
        store.reconcile("d.pdf", [])
    assert store.reconcile("d.pdf", ["k1"], expected_generation=generation - 1) == 0
    assert store.reconcile("d.pdf", ["k1"], expected_generation=generation) == 1
    assert set(store.get_many("d.pdf", ["k1", "k2"])) == {"k1"}
    store.put_many([("gone.pdf", "k", _env(6, "三"))])
    assert store.sweep_missing_sources(lambda scope: scope != "gone.pdf") == 1
    assert store.get_many("gone.pdf", ["k"]) == {}
    assert store.purge("d.pdf") == 1


def test_capacity_eviction_drops_oldest_quarter(tmp_path: Path) -> None:
    now = [1_000_000]
    cache = TranslationCacheStore(tmp_path / "small.sqlite3", max_bytes=64 * 1024, clock=lambda: now[0])
    try:
        for batch in range(12):
            now[0] += 10
            cache.put_many([("big.pdf", f"k{batch}-{i}", "x" * 900) for i in range(20)])
        assert cache.get_many("big.pdf", ["k0-0"]) == {}
        assert cache.get_many("big.pdf", ["k11-0"]) != {}
        assert cache.vacuum_if_needed() is True
        assert cache.vacuum_if_needed() is False
    finally:
        cache.close()


def test_import_legacy_flat_database(tmp_path: Path, store: TranslationCacheStore) -> None:
    legacy = tmp_path / "tr.db"
    with closing(sqlite3.connect(legacy)) as conn:
        conn.execute("CREATE TABLE tr (k TEXT PRIMARY KEY, v TEXT, t INTEGER, src TEXT)")
        conn.executemany("INSERT INTO tr VALUES (?, ?, ?, ?)", [
            ("tp:5:a", _env(6, "译"), 1, "papers/x.pdf"), ("tp:5:b", _env(6, "无源"), 1, ""),
        ])
        conn.commit()
    assert store.import_legacy(legacy, dry_run=True) == 2
    assert store.get_many("papers/x.pdf", ["tp:5:a"]) == {}
    assert store.import_legacy(legacy) == 2
    assert "tp:5:a" in store.get_many("papers/x.pdf", ["tp:5:a"])
    assert "tp:5:b" in store.get_many("", ["tp:5:b"], fallback_any_scope=True)
    # Idempotent: re-importing never downgrades and succeeds cleanly.
    assert store.import_legacy(legacy) == 2


def test_documents_bundle_auto_imports_migrated_tr_db_non_destructively(tmp_path: Path) -> None:
    from mpdocuments.bundle import DocumentsBundle
    from mpworkspace.config import WorkspaceConfig

    docs = tmp_path / "docs"
    state = tmp_path / "state"
    cache = tmp_path / "cache"
    docs.mkdir()
    state.mkdir()
    cache.mkdir()
    legacy_tr = state / "tr.db"
    with closing(sqlite3.connect(legacy_tr)) as conn:
        conn.execute("CREATE TABLE tr (k TEXT PRIMARY KEY, v TEXT, t INTEGER, src TEXT)")
        conn.execute("INSERT INTO tr VALUES (?, ?, ?, ?)", ("tp:5:auto", _env(6, "自动导入"), 1, "papers/z.pdf"))
        conn.commit()
    before_bytes = legacy_tr.read_bytes()

    bundle = DocumentsBundle.from_workspace_config(WorkspaceConfig(docs_root=docs, state_dir=state, cache_dir=cache))
    try:
        assert "tp:5:auto" in bundle.cache.get_many("papers/z.pdf", ["tp:5:auto"])
        assert legacy_tr.read_bytes() == before_bytes
    finally:
        bundle.close()


def test_normalize_scope() -> None:
    assert normalize_scope("a//b/./c.pdf") == "a/b/c.pdf"
    assert normalize_scope("/abs/./x.pdf") == "/abs/x.pdf"
    assert normalize_scope("abs:/tmp/./doc.pdf") == "abs:/tmp/doc.pdf"
    assert normalize_scope("", allow_empty=True) == ""
    for bad in ("", "../x", "a/../../x", "a\\b", "a\x00b", "abs:rel.pdf", 3):
        assert normalize_scope(bad) is None


def test_prompts_are_verbatim_data_files() -> None:
    for name, digest in _PROMPT_SHA256.items():
        assert hashlib.sha256(tc.load_prompt(name).encode("utf-8")).hexdigest() == digest, name
    assert "[[FIGURE]]" in tc.S1_SYSTEM and "@@CTX-BEFORE" in tc.S2_SYSTEM
    with pytest.raises(ValueError):
        tc.load_prompt("../secret.txt")


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="MP_PARITY_LEGACY_ROOT not set")
def test_parity_probe_prompts_match_legacy_except_pdf_fence_rules() -> None:
    rules = {  # Added or changed text, and what the legacy prompt has there.
        "stage1_transcribe.txt": [
            ("- Never wrap the output or a table in code fences, including ```markdown.\n"
             "  Fences are only for actual pseudocode and source code.\n",
             ""),
            ("- Use Markdown: #/##/### headings, - lists, | | tables. Keep the emphasis\n"
             "  the page prints, in prose, lists, captions and table cells alike:\n"
             "  **bold**, *italic*, ***bold italic***, `monospace`. Headings and table\n"
             "  headers are bold by themselves, so add no ** there. A math variable is\n"
             "  $x$, never *x*.\n",
             "- Use Markdown: #/##/### headings, - lists, | | tables, **bold**.\n"),
            (",\n  with the | --- | --- | line directly under its first header row. Without\n"
             "  that line it is no table, and | \\midrule | never stands in for it.\n",
             ".\n"),
            ("  Markdown has no form for two things a table may print; write them so:\n"
             "    a cell across N columns:  \\multicolumn{N}{c}{text}, then N-1 empty cells\n"
             "    a rule between body rows: a row of its own, | \\midrule |\n"
             "  Everything else in a cell is plain Markdown: a bold number is **0.28**,\n"
             "  not $\\mathbf{0.28}$, and a printed dash is \u2014, not ---.\n",
             ""),
            ("- A theorem, lemma, definition, assumption or proof is a paragraph, even when it\n"
             "  is printed in italics: **Theorem 1** (Name). *Let $T \\ge 1$ and ...*, one block\n"
             "  with its math in $...$. $$...$$ is only for an equation printed on a line of its\n"
             "  own. Never write a sentence as \\text{...} inside math.\n",
             ""),
        ],
        "stage2_translate.txt": [
            ("- Never wrap the reply or a table in code fences, including ```markdown.\n"
             "  Keep fences only where the source block already has them.\n",
             ""),
            (" Copy | \\midrule | rows and the\n"
             "  \\multicolumn{N}{c}{...} wrapper as they are and translate only the text\n"
             "  inside it. A dash cell stays a dash.\n"
             "- Keep the emphasis on the words it covers, in prose, lists, captions and\n"
             "  table cells alike: **bold**, *italic*, ***bold italic*** and `monospace`\n"
             "  in the source mark the same words in the translation.\n",
             "\n"),
        ],
    }
    server = Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "workspace" / "server.py"
    tree = ast.parse(server.read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in _LEGACY_NAMES:
                found[_LEGACY_NAMES[node.targets[0].id]] = ast.literal_eval(node.value)
    assert set(found) == set(_PROMPT_SHA256)
    for name, text in found.items():
        prompt = tc.load_prompt(name)
        for rule, legacy in rules.get(name, []):
            assert prompt.count(rule) == 1, name
            prompt = prompt.replace(rule, legacy)
        assert prompt == text, name


def test_parsers_follow_legacy_scale_rules() -> None:
    # One coordinate above 100 switches the whole reply to the 0-1000 scale (decided once, not per figure).
    figures = tc.parse_figure_geometry('noise {"figures":[{"left":10,"top":20,"right":50,"bottom":60},'
                                       '{"left":100,"top":200,"right":500,"bottom":600}]} tail')
    assert figures == [{"top": 2.0, "height": 4.0, "left": 1.0, "width": 4.0},
                       {"top": 20.0, "height": 40.0, "left": 10.0, "width": 40.0}]
    assert tc.parse_figure_geometry('{"figures":[{"top":120,"height":300}]}') == [{"top": 12.0, "height": 30.0}]
    assert tc.parse_figure_geometry("no json") == []
    assert tc.parse_body_box('{"body":{"left":50,"top":40,"right":950,"bottom":960},"excluded":[]}') == \
        [0.05, 0.04, 0.9, 0.92]
    assert tc.parse_body_box('{"body":{"left":5,"top":4,"right":95,"bottom":96}}') == [0.05, 0.04, 0.9, 0.92]
    assert tc.parse_body_box('{"body":{"left":0,"top":0,"right":100,"bottom":150}}') is None   # tiny after rescale
    assert tc.parse_body_box('{"body":null}') is None
    assert tc.parse_verdict('{"verdict":"furniture"}') == "furniture"
    assert tc.parse_verdict('{"verdict":"maybe"}') is None


def _gateway(captured: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if body["system"] == tc.S2_SYSTEM:
            text = "@@1\n你好\n@@2\n世界"
        elif body["system"] == tc.GEO_SYSTEM:
            text = '{"figures":[{"left":100,"top":100,"right":900,"bottom":500}]}'
        elif body["system"] == tc.FURN_SYSTEM:
            text = '{"body":{"left":100,"top":80,"right":900,"bottom":920}}'
        elif body["system"] == tc.FURN_ASK_SYSTEM:
            text = '{"verdict":"content"}'
        else:
            text = "译文"
        return httpx.Response(200, json={"content": [{"type": "thinking", "thinking": "secret reasoning"},
                                                     {"type": "text", "text": text}]})
    return httpx.MockTransport(handler)


def test_gateway_requests_are_built_server_side_for_every_stage() -> None:
    captured: list[dict] = []
    client = tc.TranslateGatewayClient(model="translate", transport=_gateway(captured))
    image = "aGVsbG8="

    async def run() -> None:
        status, body = await client.translate({"texts": ["Hello."], "target": "zh-Hans", "model": "opus"})
        assert status == 200 and body == {"results": [{"ok": True, "text": "译文"}]}
        assert captured[-1]["model"] == "translate" and captured[-1]["max_tokens"] == 4000
        assert captured[-1]["system"] == tc.TEXT_SYSTEM

        status, body = await client.translate({"stage": "1", "image": image, "mime": "image/jpeg",
                                               "textlayer": "Layer", "prev_tail": "ends mid"})
        assert status == 200 and body["results"][0]["ok"] is True
        text = captured[-1]["messages"][0]["content"][1]["text"]
        # Stage 1 reads one page: a stale client's previous-page tail is never forwarded.
        assert text == "TEXT LAYER:\n\nLayer\n\nTranscribe this page."
        assert "CONTEXT" not in tc.S1_SYSTEM and "PAGE-CONT" not in tc.S1_SYSTEM
        assert captured[-1]["max_tokens"] == 12000

        status, body = await client.translate({"stage": 2, "blocks": ["Hello", "World"], "ctx_before": "Prev."})
        # Stage 2 returns the raw model text; block parsing and echo checks are the browser's job.
        assert body == {"results": [{"ok": True, "text": "@@1\n你好\n@@2\n世界"}]}
        assert captured[-1]["messages"][0]["content"] == "@@CTX-BEFORE\nPrev.\n\n@@1\nHello\n@@2\nWorld"

        status, body = await client.translate({"stage": 3, "image": image, "mime": "image/png"})
        assert body == {"ok": True, "figures": [{"top": 10.0, "height": 40.0, "left": 10.0, "width": 80.0}]}
        assert await client.probe_body_box(image) == [0.1, 0.08, 0.8, 0.84]
        assert await client.probe_blob(image, [0.1, 0.2, 0.3, 0.4]) == "content"
        assert captured[-1]["messages"][0]["content"][1]["text"] == \
            "Rectangle: left=100, top=200, right=400, bottom=600."

    asyncio.run(run())


@pytest.mark.parametrize("payload, detail", [
    ({"texts": ["x"], "target": "fr"}, "unsupported target"),
    ({"stage": 7}, "stage must be 1, 2 or 3"),
    ({"stage": 1, "texts": ["x"]}, "stage 1 requires an image"),
    ({"image": "aGVsbG8="}, "image requires stage 1 or 3 (legacy stage-0 removed; reload)"),
    ({"stage": 1, "image": "not base64!", "mime": "image/jpeg"}, "image is not valid base64"),
    ({"stage": 2, "blocks": []}, "blocks must be a non-empty list"),
    ({"texts": [""]}, "each text must be 1..6000 chars"),
])
def test_gateway_validation_matches_legacy_details(payload: dict, detail: str) -> None:
    client = tc.TranslateGatewayClient(transport=_gateway([]))
    with pytest.raises(Exception) as caught:
        asyncio.run(client.translate(payload))
    assert caught.value.status_code == 400 and caught.value.detail == detail


def test_transport_failure_maps_to_503() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = tc.TranslateGatewayClient(transport=httpx.MockTransport(refuse))
    assert asyncio.run(client.translate({"texts": ["a", "b"]})) == (503, {"error": "upstream_unreachable"})


@pytest.mark.parametrize("stop_reason, expected_ok", [
    ("max_tokens", False),
    ("length", False),
    ("end_turn", True),
    (None, True),
])
def test_explicit_truncation_stop_reason_fails_while_missing_or_end_turn_succeeds(
    stop_reason: str | None, expected_ok: bool,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        body: dict[str, object] = {"content": [{"type": "text", "text": "@@B\nHalf output $$a+b"}]}
        if stop_reason is not None:
            body["stop_reason"] = stop_reason
        return httpx.Response(200, json=body)

    client = tc.TranslateGatewayClient(transport=httpx.MockTransport(handler))
    status, payload = asyncio.run(client.translate({"stage": 1, "image": "aGVsbG8=", "mime": "image/jpeg"}))
    assert status == 200
    result = payload["results"][0]
    if expected_ok:
        assert result == {"ok": True, "text": "@@B\nHalf output $$a+b"}
    else:
        assert result == {"ok": False, "error": "truncated", "stop_reason": stop_reason}


def test_replace_cas_downgrades_or_evicts_single_bad_entry_without_touching_siblings(
    store: TranslationCacheStore,
) -> None:
    good_a = _env(7, "@@1\n正常译文")
    bad_b = _env(7, "@@1\n坏公式 $$x")
    bare_b = _env(7, "")
    repaired_b = _env(7, "@@1\n已修好 $$x$$")
    store.put_many([("paper.pdf", "k-a", good_a), ("paper.pdf", "k-b", bad_b)])
    gen0 = store.source_generation("paper.pdf")
    # Mismatched expected value refuses to overwrite.
    assert store.replace("paper.pdf", "k-b", bare_b, expected=repaired_b) is False
    assert store.get_many("paper.pdf", ["k-b"])["k-b"] == bad_b
    # Matching expected value downgrades full envelope -> stage-1-only (which put_many rejects).
    assert store.put_many([("paper.pdf", "k-b", bare_b)]) == (1, 0)
    assert store.replace("paper.pdf", "k-b", bare_b, expected=bad_b) is True
    assert store.get_many("paper.pdf", ["k-b"])["k-b"] == bare_b
    # Matching expected value with value=None deletes only that key and bumps generation.
    assert store.replace("paper.pdf", "k-b", None, expected=bad_b) is False
    assert store.replace("paper.pdf", "k-b", None, expected=bare_b) is True
    assert store.get_many("paper.pdf", ["k-a", "k-b"]) == {"k-a": good_a}
    assert store.source_generation("paper.pdf") > gen0


def test_cache_route_wire_protocol_is_document_scoped(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    bundle = DocumentsBundle.from_workspace_config(config)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with serve_app(app) as (http, base):
            async def post(data: dict, expected: int = 200) -> dict:
                resp = await http.fetch(base + "/api/tr/cache", method="POST", body=json.dumps(data).encode(),
                                        headers={**FETCH, "Content-Type": "application/json"}, raise_error=False)
                assert resp.code == expected, (data, resp.code, resp.body)
                return json.loads(resp.body)

            await post({"put": [{"k": "p-1", "v": _env(6, "甲"), "src": "a.pdf"},
                                {"k": "p-1", "v": _env(6, "乙"), "src": "b.pdf"},
                                {"k": "unique-k", "v": _env(6, "唯一"), "src": "b.pdf"},
                                {"k": "unscoped-k", "v": _env(6, "无源"), "src": ""}]})
            hits_a = await post({"get": ["p-1", "p-2"], "src": "a.pdf"})
            assert set(hits_a) == {"hits"} and json.loads(hits_a["hits"]["p-1"])["zh"] == "甲"
            hits_b = await post({"get": ["p-1"], "src": "b.pdf"})
            assert json.loads(hits_b["hits"]["p-1"])["zh"] == "乙"
            # Legacy POST {get:[...]} with omitted/empty src returns 200: unscoped and unique keys hit,
            # while colliding block ids with different values across documents never leak.
            unscoped = await post({"get": ["p-1", "unique-k", "unscoped-k"]})
            assert "p-1" not in unscoped["hits"]
            assert json.loads(unscoped["hits"]["unique-k"])["zh"] == "唯一"
            assert json.loads(unscoped["hits"]["unscoped-k"])["zh"] == "无源"
            empty_src = await post({"get": ["unscoped-k"], "src": ""})
            assert json.loads(empty_src["hits"]["unscoped-k"])["zh"] == "无源"
            assert await post({"reconcile": {"src": "a.pdf", "keys": []}}) == {"ok": False, "skipped": "empty"}
            assert await post({"purge": {"src": "a.pdf", "keys": ["p-1"]}}) == {"ok": True, "dropped": 1, "deleted": 1}
            assert (await post({"get": ["p-1"], "src": "a.pdf"}))["hits"] == {}
            assert (await post({"get": ["p-1"], "src": "b.pdf"}))["hits"] != {}
            got = await http.fetch(base + "/api/tr/cache?keys=%5B%22p-1%22%5D&src=b.pdf", headers=FETCH,
                                   raise_error=False)
            assert got.code == 200 and "p-1" in json.loads(got.body)["hits"]
            # Targeted CAS replace: mismatch leaves value untouched; match downgrades or deletes one key only.
            cur_b = json.loads(got.body)["hits"]["p-1"]
            bare_b = _env(6, "")
            assert await post({"replace": {"k": "p-1", "v": bare_b, "expected": "stale", "src": "b.pdf"}}) == {
                "ok": True, "replaced": False,
            }
            assert await post({"replace": {"k": "p-1", "v": bare_b, "expected": cur_b, "src": "b.pdf"}}) == {
                "ok": True, "replaced": True,
            }
            assert json.loads((await post({"get": ["p-1"], "src": "b.pdf"}))["hits"]["p-1"])["zh"] == ""
            assert await post({"replace": {"k": "p-1", "v": None, "expected": bare_b, "src": "b.pdf"}}) == {
                "ok": True, "replaced": True,
            }
            assert (await post({"get": ["p-1", "unique-k"], "src": "b.pdf"}))["hits"].keys() == {"unique-k"}
            await post({"replace": {"k": "", "v": None, "expected": bare_b, "src": "b.pdf"}}, expected=400)
            await post({"nothing": 1}, expected=400)

    asyncio.run(run())
