"""The helper's responses must parse exactly the way the Rime Lua clients parse them.

Two independent proofs: a byte-level Python replica of the Lua field access
(``context_rerank_filter.lua::decode_response/read_response`` and
``generative_processor.lua::extract_field``), and, when a Lua >= 5.3 interpreter exists,
the packaged Lua functions themselves reached through ``debug.getupvalue``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil

import httpx
import pytest

from mpcore.process import run_argv
from rime_rerank.rime_backends import DeterministicBackend, GenerativeBackend
from rime_rerank.rime_daemon import process_rerank_file
from rime_rerank.rime_protocol import (
    MAX_REQUEST_BYTES,
    RerankRequest,
    build_response,
    compute_query_id,
    encode_response,
    fnv1a_hex,
    parse_request,
)

OVERLAY = Path(__file__).resolve().parents[1] / "src" / "rime_rerank" / "rime_overlay"
_LUA_SPACE = rb"[ \t\n\r\f\v]*"


# ---------------------------------------------------------------- Lua replica (bytes in, bytes out)

def _lua_unescape(text: bytes) -> bytes:
    """context_rerank_filter.lua::unescape_json_string (BMP-only \\u, no \\t/\\b/\\f/\\/)."""
    text = text.replace(b"\\n", b"\n").replace(b"\\r", b"\r").replace(b'\\"', b'"').replace(b"\\\\", b"\\")

    def code(match: re.Match[bytes]) -> bytes:
        n = int(match.group(1), 16)
        if n < 0x80:
            return bytes([n])
        if n < 0x800:
            return bytes([0xC0 + (n >> 6), 0x80 + (n & 0x3F)])
        return bytes([0xE0 + (n >> 12), 0x80 + ((n >> 6) & 0x3F), 0x80 + (n & 0x3F)])

    return re.sub(rb"\\u([0-9A-Fa-f]{4})", code, text)


def _lua_string_array(block: bytes | None) -> list[bytes] | None:
    if block is None:
        return None
    # Lua cannot quantify a group: '"((\\.[^"]*)*[^"]*)"' requires a literal '*' after the group.
    out = [_lua_unescape(m.group(1)) for m in re.finditer(rb'"((\\.[^"]*)\*[^"]*)"', block, re.DOTALL)]
    if not out:
        out = [_lua_unescape(m.group(1)) for m in re.finditer(rb'"([^"]*)"', block)]
    return out


def _lua_number_array(block: bytes | None) -> list[float] | None:
    if block is None:
        return None
    out = []
    for token in re.findall(rb"[-0-9.eE]+", block):
        try:
            out.append(float(token))
        except ValueError:
            pass  # tonumber() -> nil leaves no entry
    return out


def lua_filter_read(text: bytes, expected_input: bytes) -> dict[str, object] | None:
    """decode_response + read_response from context_rerank_filter.lua."""
    def field(name: bytes) -> bytes | None:
        match = re.search(b'"' + name + b'"' + _LUA_SPACE + b":" + _LUA_SPACE + b'"([^"]*)"', text)
        return match.group(1) if match else None

    candidates_block = re.search(b'"candidates"' + _LUA_SPACE + b":" + _LUA_SPACE + rb"\[(.*?)\]", text, re.DOTALL)
    scores_block = re.search(b'"scores"' + _LUA_SPACE + b":" + _LUA_SPACE + rb"\[([^\]]*)\]", text)
    query_id, response_input = field(b"query_id"), field(b"input")
    candidates = _lua_string_array(candidates_block.group(1) if candidates_block else None)
    scores = _lua_number_array(scores_block.group(1) if scores_block else None)
    if query_id is None or candidates is None or scores is None or len(candidates) != len(scores):
        return None
    if not response_input or expected_input[: len(response_input)] != response_input:
        return None
    return {"query_id": query_id, "candidates": candidates, "scores": scores, "generated": field(b"generated")}


_SIMPLE = {b'"': b'"', b"\\": b"\\", b"/": b"/", b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t"}


def lua_extract_field(payload: bytes, key: bytes) -> bytes | None:
    """generative_processor.lua::extract_field: literal '"key":"' marker, full JSON string escapes."""
    start = payload.find(b'"' + key + b'":"')
    if start < 0:
        return None
    i = start + len(key) + 4
    out = bytearray()
    while True:
        stops = [pos for pos in (payload.find(b'"', i), payload.find(b"\\", i)) if pos >= 0]
        if not stops:
            return None
        stop = min(stops)
        out += payload[i:stop]
        if payload[stop:stop + 1] == b'"':
            return bytes(out)
        esc = payload[stop + 1:stop + 2]
        if esc == b"u":
            hexdigits = payload[stop + 2:stop + 6]
            if not re.fullmatch(rb"[0-9A-Fa-f]{4}", hexdigits):
                return None
            point, i = int(hexdigits, 16), stop + 6
            if 0xD800 <= point <= 0xDBFF:
                low = re.match(rb"\\u([0-9A-Fa-f]{4})", payload[i:i + 6])
                low_point = int(low.group(1), 16) if low else None
                if low_point is not None and 0xDC00 <= low_point <= 0xDFFF:
                    point, i = 0x10000 + (point - 0xD800) * 0x400 + (low_point - 0xDC00), i + 6
                else:
                    point = 0xFFFD
            elif 0xDC00 <= point <= 0xDFFF:
                point = 0xFFFD
            out += chr(point).encode("utf-8")
        elif esc in _SIMPLE:
            out += _SIMPLE[esc]
            i = stop + 2
        else:
            return None


# ---------------------------------------------------------------- fixtures

_FILTER_REQUEST = {
    "request_id": "3f2a91c0", "query_id": "ignored-by-helper", "input": "shurufa",
    "context_before": '我在用"鼠须管"', "context_after": "的候选",
    "preedit_variants": ["shurufa", "输入法"],
    "candidates": ["输入法", "书如法", "😀", "【注】a\\b", "数"],
}
_GEN_REQUEST = {
    "request_id": "gen-1764900000-7", "query_id": "gen", "input": "nihaoshijie",
    "context_before": "前文", "context_after": "", "preedit_variants": ["nihaoshijie"],
    "candidates": [], "response_timeout_ms": 2000,
}


class _FixedScores:
    name = "fixed"
    last_generated = ""

    def __init__(self, scores):
        self._scores = scores

    def score(self, request):
        return list(self._scores)


def _gateway(text: str):
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"content": [{"type": "text", "text": text}]})
    return httpx.MockTransport(handle)


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------- protocol unit tests

def test_query_id_matches_lua_fnv1a_definition():
    assert fnv1a_hex("") == "811c9dc5"
    assert fnv1a_hex("a") == "e40c292c"
    assert compute_query_id("ni", "前", "后") == fnv1a_hex("ni\x1f前\x1f后")


def test_parse_request_accepts_both_lua_clients_and_converts_timeout():
    gen = parse_request(json.dumps(_GEN_REQUEST))
    assert (gen.request_id, gen.input, gen.candidates, gen.response_timeout) == (
        "gen-1764900000-7", "nihaoshijie", (), 2.0)
    filt = parse_request(json.dumps(_FILTER_REQUEST, ensure_ascii=False).encode())
    assert filt.response_timeout is None and filt.preedit_variants == ("shurufa", "输入法")
    assert parse_request("{}") == RerankRequest("", "", "", "", ())
    for value, expected in ((0, None), (-5, None), (True, None), ("1500", 1.5), (float("inf"), None), ([1], None)):
        assert parse_request(json.dumps({"response_timeout_ms": value})).response_timeout == expected


@pytest.mark.parametrize("raw", [
    "{bad json", "[]", '{"candidates": "x"}', '{"candidates": [1]}', '{"input": 5}',
    '{"candidates": ["bad\\ud800"]}', '{"context_before": "\\udfff"}',
])
def test_parse_request_rejects_malformed(raw):
    with pytest.raises(ValueError):
        parse_request(raw)


def test_parse_request_rejects_oversize_and_invalid_utf8():
    with pytest.raises(ValueError, match="exceeds"):
        parse_request(b" " * (MAX_REQUEST_BYTES + 1))
    with pytest.raises(ValueError, match="UTF-8"):
        parse_request(b'{"input": "\xff"}')


def test_build_response_keeps_wire_order_and_drops_unscorable_candidates():
    request = parse_request(json.dumps(_FILTER_REQUEST, ensure_ascii=False))
    response = build_response(request, scoring_before="b", scoring_after="a",
                              scores=[1.5, float("nan"), None, "2", 3], ax_info={"source": "x"}, generated="")
    assert list(response) == ["request_id", "query_id", "input", "context_before", "context_after",
                              "scoring_context_before", "scoring_context_after", "candidates", "scores",
                              "ax_info", "generated"]
    assert response["candidates"] == ["输入法", "数"] and response["scores"] == [1.5, 3.0]
    assert response["query_id"] == compute_query_id("shurufa", '我在用"鼠须管"', "的候选")
    encoded = encode_response(response)
    assert b'"request_id":"3f2a91c0"' in encoded and "输入法".encode() in encoded and b"NaN" not in encoded


# ---------------------------------------------------------------- end-to-end through the daemon

def test_filter_response_parses_with_lua_replica(tmp_path):
    request = _write(tmp_path / "req", _FILTER_REQUEST)
    out = tmp_path / "resp"
    response = process_rerank_file(request, out, backend=_FixedScores([2.0, -1.0, 0.5, 1e-7, float("inf")]))
    parsed = lua_filter_read(out.read_bytes(), b"shurufaa")
    assert parsed is not None
    assert parsed["query_id"] == response["query_id"].encode()
    assert [c.decode("utf-8") for c in parsed["candidates"]] == ["输入法", "书如法", "😀", "【注】a\\b"]
    assert parsed["scores"] == [2.0, -1.0, 0.5, 1e-7]
    # The filter only accepts a response whose input prefixes the current input.
    assert lua_filter_read(out.read_bytes(), b"shu") is None


def test_generative_response_parses_with_lua_replica(tmp_path):
    request = _write(tmp_path / "req", _GEN_REQUEST)
    out = tmp_path / "resp"
    backend = GenerativeBackend("gen:im-model", transport=_gateway("<think>x</think>答案：你好世界😀。\n解释"))
    response = process_rerank_file(request, out, backend=backend)
    payload = out.read_bytes()
    assert lua_extract_field(payload, b"request_id") == b"gen-1764900000-7"
    assert lua_extract_field(payload, b"generated") == "你好世界".encode()
    assert response["ax_info"] == {"source": "request"}
    assert lua_filter_read(payload, b"nihaoshijie")["candidates"] == []


def test_negative_controls_prove_the_replica_is_not_vacuous():
    request = parse_request(json.dumps(_FILTER_REQUEST, ensure_ascii=False))
    response = build_response(request, scoring_before="", scoring_after="", scores=[1, 2, 3, 4, 5],
                              ax_info={}, generated="生成")
    spaced = json.dumps(response, ensure_ascii=False, separators=(", ", ": ")).encode()
    assert lua_extract_field(spaced, b"request_id") is None
    assert lua_extract_field(spaced, b"generated") is None
    ascii_escaped = json.dumps(response, separators=(",", ":")).encode()
    emoji = lua_filter_read(ascii_escaped, b"shurufa")["candidates"][2]
    assert emoji != "😀".encode()  # surrogate pairs are not recombined by the filter
    mismatched = encode_response({**response, "scores": [1.0]})
    assert lua_filter_read(mismatched, b"shurufa") is None
    assert lua_filter_read(encode_response({**response, "input": ""}), b"shurufa") is None


# ---------------------------------------------------------------- real Lua interpreter

_DRIVER = r"""
local overlay, which, response_path = arg[1], arg[2], arg[3]
package.path = overlay .. '/lua/?.lua;' .. package.path
local function hex(s) return (s:gsub('.', function(c) return string.format('%02x', string.byte(c)) end)) end
local function upvalue(fn, name)
  local i = 1
  while true do
    local n, v = debug.getupvalue(fn, i)
    if not n then return nil end
    if n == name then return v, i end
    i = i + 1
  end
end
if which == 'common' then
  local common = require('context_common')
  local history = { latest_text = function() return '' end,
                    to_table = function() return { { text = 'old' }, { text = '\u{4e09}\u{56db}\u{4e94}' } } end }
  print(hex(common.utf8_tail('a\u{4e00}\u{4e8c}\u{4e09}', 2)))
  print(hex(common.latest_commit_only({ commit_history = history }, 2)))
  print(hex(common.escape_json('q"\\\n\1')))
  print(common.utf8_char_count('a\u{4e00}\u{1f600}'))
elseif which == 'filter' then
  local filter = dofile(overlay .. '/lua/context_rerank_filter.lua')
  local read_response = upvalue(filter, 'read_response')
  local _, index = upvalue(read_response, 'response_path')
  debug.setupvalue(read_response, index, response_path)
  local response = read_response(arg[4], arg[5])
  if not response then print('nil') return end
  print('qid ' .. response.query_id)
  for i, text in ipairs(response.candidates) do print('cand ' .. hex(text) .. ' ' .. tostring(response.scores[i])) end
else
  local processor = dofile(overlay .. '/lua/generative_processor.lua')
  local poll = upvalue(processor, 'poll_response')
  local _, index = upvalue(poll, 'response_path')
  debug.setupvalue(poll, index, response_path)
  local generated = poll(arg[4], 0.2)
  print(generated and ('gen ' .. hex(generated)) or 'nil')
end
"""


def _lua_binary() -> str:
    for candidate in (shutil.which("lua"), shutil.which("lua5.4"), "/opt/homebrew/bin/lua"):
        if candidate and os.access(candidate, os.X_OK):
            version = run_argv([candidate, "-v"], timeout=10)
            match = re.search(rb"Lua (\d+)\.(\d+)", version.stdout + version.stderr)
            if match and (int(match.group(1)), int(match.group(2))) >= (5, 3):
                return candidate
    pytest.skip("A Lua >= 5.3 interpreter is not installed.")


def _run_lua(tmp_path: Path, overlay: Path, *args: str) -> list[str]:
    driver = tmp_path / "driver.lua"
    driver.write_text(_DRIVER, encoding="utf-8")
    result = run_argv([_lua_binary(), str(driver), str(overlay), *args], timeout=20)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout.decode().split("\n")[:-1]


def _check_with_lua(tmp_path: Path, overlay: Path) -> None:
    filter_out, gen_out = tmp_path / "filter.out", tmp_path / "gen.out"
    response = process_rerank_file(_write(tmp_path / "f.in", _FILTER_REQUEST), filter_out,
                                   backend=_FixedScores([2.0, -1.0, 0.5, 1e-7, float("nan")]))
    lines = _run_lua(tmp_path, overlay, "filter", str(filter_out), response["query_id"], "shurufa")
    assert lines[0] == f"qid {response['query_id']}"
    decoded = [(bytes.fromhex(line.split()[1]).decode(), float(line.split()[2])) for line in lines[1:]]
    assert decoded == [("输入法", 2.0), ("书如法", -1.0), ("😀", 0.5), ("【注】a\\b", 1e-7)]
    assert _run_lua(tmp_path, overlay, "filter", str(filter_out), "x", "sh") == ["nil"]
    # Same corner case as the replica: an ASCII quote or ']' inside a candidate makes the filter miss.
    for odd in ('say "hi"', "a]b"):
        odd_out = tmp_path / "odd.out"
        process_rerank_file(_write(tmp_path / "o.in", {**_FILTER_REQUEST, "candidates": ["输入法", odd]}),
                            odd_out, backend=_FixedScores([1.0, 2.0]))
        assert lua_filter_read(odd_out.read_bytes(), b"shurufa") is None
        assert _run_lua(tmp_path, overlay, "filter", str(odd_out), "x", "shurufa") == ["nil"]

    backend = GenerativeBackend("gen:im-model", transport=_gateway("输出: 你好 世界"))
    process_rerank_file(_write(tmp_path / "g.in", _GEN_REQUEST), gen_out, backend=backend)
    assert _run_lua(tmp_path, overlay, "gen", str(gen_out), "gen-1764900000-7") == [
        "gen " + "你好 世界".encode().hex()]
    assert _run_lua(tmp_path, overlay, "gen", str(gen_out), "gen-other") == ["nil"]


def test_packaged_lua_parses_daemon_responses(tmp_path):
    _check_with_lua(tmp_path, OVERLAY)


def test_packaged_shared_lua_helpers(tmp_path):
    lines = _run_lua(tmp_path, OVERLAY, "common", "")
    assert [bytes.fromhex(line).decode() for line in lines[:3]] == [
        "二三", "四五", 'q\\"\\\\\\n\\u0001']
    assert lines[3] == "3"


def test_legacy_lua_parses_daemon_responses(tmp_path):
    root = os.environ.get("MP_PARITY_LEGACY_ROOT")
    if not root:
        pytest.skip("MP_PARITY_LEGACY_ROOT is not set.")
    _check_with_lua(tmp_path, Path(root) / "input-method" / "squirrel" / "rime")


def test_deterministic_backend_matches_legacy_smoke():
    request = RerankRequest("smoke", "shurufa", "我正在测试", "的候选排序", ("输入法", "书", "鼠"))
    scores = DeterministicBackend().score(request)
    assert len(scores) == 3 and scores[0] > scores[1] > scores[2]
