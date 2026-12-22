"""Tests for mpgateway.features.claude (vendored AST extraction, last-good, inode-preserving in-place write)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from mpcore.process import ProcessResult, run_argv
from mpgateway.features import claude as CF
from mpgateway_offload import claude_code_requests as CC

PROMPT = ("FIXTURE: the user stepped away and is coming back. Recap in under 40 words, "
          "1-2 plain sentences, no markdown, and nothing else at all whatsoever.")


def _filler(n: int) -> str:
    return ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do " * 60)[:n]


def _fixture_bundle(prompt: str = PROMPT, *, away: bool = True, broken: bool = False) -> bytes:
    """Synthetic ES bundle carrying every anchor in CC.RULES (mirrors legacy test-claude-features-sync)."""
    parts: list[bytes] = []
    for name, rule in CC.RULES.items():
        if rule["rule"] != "module_string_constant":
            continue
        if name == "recap":
            if not away:
                continue
            text = prompt
        else:
            text = f"FIXTURE {name}: " + _filler(rule["min_chars"] + 40)
        const = b"S_" + name.encode()
        if not (name == "recap" and broken):
            parts.append(b"var " + const + b'="' + text.encode() + b'";')
        if rule["anchor"].startswith("case"):
            parts.append(b"function zr(e){switch(e.kind){" + rule["anchor"].encode() + b"}}"
                         b"function Ge(e){return Oke(zr(e))}"
                         b"function Oke(e){return`${" + const + b"}\n\n${e}`}")
        else:
            parts.append(b"tw({promptMessages:[Ce({content:" + const + b"})],"
                         + rule["anchor"].encode() + b",maxTurns:1});")
    policy = "FIXTURE classifier policy: " + "synthetic long security policy template " * 800
    parts.append(b'function nativePolicy(){return`' + policy.encode() + b'${rules}`} '
                 b'function classify(model,split,prelude,input){let s=nativePolicy(),'
                 b'seq=[{type:"text",text:"<transcript>\\n"},...input,'
                 b'{type:"text",text:"</transcript>\\n"}],build=(instruction)=>{'
                 b'let tail=instruction?[{type:"text",text:instruction}]:[];'
                 b'if(!split)return[...prelude,{role:"user",content:[...seq,...tail]}];'
                 b'return[...prelude,...seq.map(block=>({role:"user",content:[block]})),'
                 b'...tail.length>0?[{role:"user",content:tail}]:[]]};'
                 b'let messages=build("fixture instruction");'
                 b'return call({model,system:s,messages,querySource:"auto_mode"})}')
    parts.append(b'function N(e,t=!1){let n=!t&&cue()?`\nsend a ${N0}.`:"";'
                 b'return`\n<event>${Wt(e)}</event>${n}`}function eU(e,t,n,o){Qi({value:'
                 b'ki({summary:`Monitor event: "${Wt(e)}"`,body:N(t,o?.isHousekeeping)}),'
                 b'mode:"task-notification"})}')
    parts.append(b'var EH="<system-reminder>",GEe="</system-reminder>";'
                 b'function Ua(e){return`${EH}\n${e}\n${GEe}`}')
    parts.append(b'var Pa="FIXTURE prefix interactive opener sentence.",'
                 b'Pb="FIXTURE prefix sdk opener sentence with append.",'
                 b'Pc="FIXTURE prefix sdk agent opener sentence.";'
                 b'function Sel(e){if(e?.recorded!==void 0)return e.recorded;'
                 b'if(e?.isNonInteractive){if(e.hasAppendSystemPrompt)return Pb;return Pc}return Pa}')
    return b"".join(parts)


def _seed_record(path: Path) -> None:
    path.write_text(json.dumps({"client": "claude-code", "fast_path": ["recap"]}, indent=2) + "\n", encoding="utf-8")


def _fake_runner(features: dict[str, Any], failed: dict[str, str] | None = None,
                 *, returncode: int = 0, timed_out: bool = False, stderr: bytes = b"") -> Any:
    def run(argv: list[str], *, timeout: float = 30.0, max_output_bytes: int = 1024,
            input_bytes: bytes | None = None) -> ProcessResult:
        stdout = json.dumps({"features": features, "failed": dict(failed or {})}).encode("utf-8")
        return ProcessResult(argv=list(argv), returncode=returncode, stdout=stdout,
                             stderr=stderr, timed_out=timed_out, duration_ms=1.0)
    return run


def test_vendor_lock_and_licenses_intact() -> None:
    lock = json.loads((CF.VENDOR_DIR / "vendor.lock.json").read_text(encoding="utf-8"))
    assert set(lock) == {"acorn.mjs", "eslint-scope.mjs"}
    for filename, meta in lock.items():
        data = (CF.VENDOR_DIR / filename).read_bytes()
        assert len(data) == meta["bytes"], filename
        assert hashlib.sha256(data).hexdigest() == meta["sha256"], filename
    assert (CF.VENDOR_DIR / "acorn.LICENSE").is_file()
    assert (CF.VENDOR_DIR / "eslint-scope.LICENSE").is_file()
    src = CF.EXTRACTOR.read_text(encoding="utf-8")
    # Extractor imports only node:fs and the two vendored modules.
    imports = [line for line in src.splitlines() if line.startswith("import ")]
    assert imports == [
        'import { readFileSync } from "node:fs";',
        'import * as acorn from "./acorn.mjs";',
        'import { analyze } from "./eslint-scope.mjs";',
    ]


def test_sync_with_real_node_on_fixture_bundle_preserves_inode_and_last_good(tmp_path: Path) -> None:
    try:
        node = CF.locate_node()
    except CF.ExtractorError:
        pytest.skip("node not installed")

    defs = tmp_path / "claude-code-features.json"
    _seed_record(defs)
    inode_before = os.stat(defs).st_ino
    bin_dir = tmp_path / "Caskroom" / "2.1.334"
    bin_dir.mkdir(parents=True)
    binary = bin_dir / "claude"
    binary.write_bytes(_fixture_bundle())

    # 1) First extraction writes all features and preserves inode.
    out1 = CF.sync(defs, binary=binary, today="2026-12-05", node=node, runner=run_argv)
    assert out1.ok is True and out1.status == "changed" and out1.changed is True
    assert os.stat(defs).st_ino == inode_before, "bind-mount in-place write must preserve inode"
    doc1 = json.loads(defs.read_text(encoding="utf-8"))
    assert doc1["extracted"]["version"] == "2.1.334"
    assert doc1["extracted"]["features"]["recap"]["text"] == PROMPT
    assert doc1["extracted"]["features"]["injected_context"]["requires"] == ["<system-reminder>", "</system-reminder>"]
    assert "auto_mode" in doc1["extracted"]["protocols"]
    assert "cli_prefixes" in doc1["extracted"]["protocols"]
    # Request-time view reads every feature as verified.
    rec = CC.recorded(path=defs, check_install=True)
    assert rec["stale"] == [] and rec["features"]["recap"]["verified"] is True

    # 2) Second identical run is a silent no-op (status=ok, changed=False).
    mtime_before = os.stat(defs).st_mtime_ns
    out2 = CF.sync(defs, binary=binary, today="2026-12-05", node=node, runner=run_argv)
    assert out2.ok is True and out2.status == "ok" and out2.changed is False
    assert os.stat(defs).st_mtime_ns == mtime_before

    # 3) Check mode reports change without writing.
    binary.write_bytes(_fixture_bundle(prompt="REWORDED " + PROMPT))
    out_check = CF.sync(defs, binary=binary, check=True, today="2026-12-05", node=node, runner=run_argv)
    assert out_check.ok is True and out_check.changed is False
    assert json.loads(defs.read_text(encoding="utf-8"))["extracted"]["features"]["recap"]["text"] == PROMPT

    # 4) Broken rule keeps last-good definition, marks failed, and fails closed (exit_code=1).
    binary.write_bytes(_fixture_bundle(broken=True))
    out_broken = CF.sync(defs, binary=binary, today="2026-12-05", node=node, runner=run_argv)
    assert out_broken.ok is False and out_broken.exit_code == 1
    doc_broken = json.loads(defs.read_text(encoding="utf-8"))
    assert doc_broken["extracted"]["features"]["recap"]["text"] == PROMPT, "last-good definition must survive"
    assert "recap" in doc_broken["extracted"]["failed"]
    assert "recap" in doc_broken["extracted"]["kept_from_previous"]
    rec_broken = CC.recorded(path=defs, check_install=True)
    assert rec_broken["features"]["recap"]["verified"] is False

    # 5) Feature removed upstream (ABSENT) records newly_absent once and succeeds (ok=True, exit_code=0).
    binary.write_bytes(_fixture_bundle(away=False))
    out_absent = CF.sync(defs, binary=binary, today="2026-12-05", node=node, runner=run_argv)
    assert out_absent.ok is True and out_absent.exit_code == 0
    assert out_absent.details["newly_absent"] == ["recap"]
    assert os.stat(defs).st_ino == inode_before


def test_sync_refuses_empty_or_invalid_extraction_and_fake_runner_errors(tmp_path: Path) -> None:
    defs = tmp_path / "claude-code-features.json"
    _seed_record(defs)
    original = defs.read_text(encoding="utf-8")
    binary = tmp_path / "claude"
    binary.write_bytes(b"fake")

    # Empty extraction (zero features, no previous) must NEVER overwrite file.
    out_empty = CF.sync(defs, binary=binary, runner=_fake_runner({}, {"recap": "no_match"}))
    assert out_empty.ok is False and out_empty.exit_code == 1 and out_empty.changed is False
    assert defs.read_text(encoding="utf-8") == original

    # Invalid feature shape refused before writing.
    out_invalid = CF.sync(defs, binary=binary,
                          runner=_fake_runner({"recap": {"match": "bogus", "text": "x"}}))
    assert out_invalid.ok is False and defs.read_text(encoding="utf-8") == original

    # Runner non-zero exit / timeout leaves file untouched.
    out_err = CF.sync(defs, binary=binary, runner=_fake_runner({}, returncode=1, stderr=b"boom"))
    assert out_err.ok is False and "boom" in out_err.message
    out_to = CF.sync(defs, binary=binary, runner=_fake_runner({}, timed_out=True))
    assert out_to.ok is False and "TimeoutExpired" in out_to.message
    assert defs.read_text(encoding="utf-8") == original

    # Missing client binary skips cleanly without modifying file.
    out_miss = CF.sync(defs, binary=tmp_path / "no-such-claude", runner=_fake_runner({}))
    assert out_miss.ok is True and out_miss.status == "skipped"
    assert defs.read_text(encoding="utf-8") == original


def test_parity_probe_reads_live_legacy_claude_features_when_env_set() -> None:
    legacy_root = os.environ.get("MP_PARITY_LEGACY_ROOT")
    if not legacy_root:
        pytest.skip("MP_PARITY_LEGACY_ROOT not set")
    features_file = Path(legacy_root) / "docker" / "settings" / "claude-code-features.json"
    if not features_file.is_file():
        pytest.skip("legacy claude-code-features.json not present")
    rec = CC.recorded(path=features_file, check_install=False)
    assert rec["mechanism"] == CC.VERSION
    assert "injected_context" in rec["features"] and "instructions_header" in rec["features"]
