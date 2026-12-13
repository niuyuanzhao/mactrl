"""Unit tests for Claude Code BUNAOT01 bytecode extraction and isolated runtime sampling."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from mpgateway.features import agy_gate, claude, claude_runtime as CR
from mpgateway_offload import claude_code_requests as CC


def _build_synthetic_bunaot(
    *,
    short_f8: list[tuple[str, bool]] = (),
    long_d0: list[tuple[str, bool]] = (),
    extra_pool: list[str] = (),
) -> bytes:
    """Build a minimal valid BUNAOT01 binary blob carrying controlled f8/d0/pool tables."""
    pool_chunks: list[bytes] = [b"\x00\x00"]
    pool_pos = 2

    def _append_pool(text: str, is_u16: bool) -> tuple[int, int]:
        nonlocal pool_pos
        if is_u16 and pool_pos % 2 == 1:
            pool_chunks.append(b"\x00")
            pool_pos += 1
        off = pool_pos
        raw = text.encode("utf-16le") if is_u16 else text.encode("utf-8")
        pool_chunks.append(raw)
        pool_pos += len(raw)
        return off, len(text)

    f8_parts: list[bytes] = []
    for text, is_u16 in short_f8:
        off, char_len = _append_pool(text, is_u16)
        assert char_len <= 0xFF
        flags = 0x11 if is_u16 else 0x10
        f8_parts.append(struct.pack("<II", (off << 8) | char_len, (flags << 24) | 0x1234))

    d0_parts: list[bytes] = []
    for text, is_u16 in long_d0:
        off, char_len = _append_pool(text, is_u16)
        d0_parts.append(struct.pack("<4I", 0, off, char_len, 0x5678))

    for text in extra_pool:
        _append_pool(text, False)

    d0_bytes = b"".join(d0_parts)
    pool_bytes = b"".join(pool_chunks)
    f8_bytes = b"".join(f8_parts)

    hdr_size = 0x240
    d0_off = hdr_size
    d8_off = d0_off + len(d0_bytes)
    f8_off = d8_off + len(pool_bytes)

    hdr = bytearray(hdr_size)
    hdr[0:8] = b"BUNAOT01"
    struct.pack_into("<II", hdr, 0xD0, d0_off, len(d0_bytes))
    struct.pack_into("<II", hdr, 0xD8, d8_off, len(pool_bytes))
    struct.pack_into("<II", hdr, 0xF8, f8_off, len(f8_bytes))
    return b"PREFIX\x00\x00" + bytes(hdr) + d0_bytes + pool_bytes + f8_bytes


def _complete_bunaot_binary(*, drop_prompt_suggestion: bool = False) -> bytes:
    short_f8 = [
        ("You are Claude Code, Anthropic's official CLI for Claude.", False),
        ("You are a Claude agent, built on Anthropic's Claude Agent SDK.", False),
        ("The most recent Claude models are the Claude 5 family. Model IDs — ", True),
        ("Claude Code is available as a CLI in the terminal, desktop app, and IDE extensions.", False),
        ("Fast mode for Claude Code gives faster output on this session's model.", False),
    ]
    long_d0 = [
        ("The user stepped away and is coming back. " + "Recap briefly in plain text. " * 6, False),
        ("Generate a short kebab-case name (2-4 words) for the session. " + "No punctuation. " * 10, False),
        ("You are naming a coding session so the user can pick it out of a list. " + "Keep it concise. " * 80, True),
        ("Write a short summary of what was done in this turn for the UI. " + "Stay brief. " * 25, False),
        ('Good: "Reading runAgent.ts"\nGood: "Fixing null check in validate.ts"\n'
         'Bad (past tense): "Analyzed the branch diff"\nBad (too vague): "Investigating the issue"', False),
        ("Codebase and user instructions are shown below. Be sure to adhere to these instructions. "
         "IMPORTANT: These instructions OVERRIDE any default behavior and you MUST follow them exactly as written.", False),
        ("You are a security monitor for autonomous AI coding agents.\n\n" + "Evaluate safety carefully. " * 200, True),
        ("You are an agent for Claude Code, Anthropic's official CLI for Claude. Use tools wisely.", True),
        ("You are a file search specialist for Claude Code. Search read-only.", False),
        ("You are the Claude guide agent. Help with docs.", True),
        ("This came from another Claude session — not typed by your user. " + "Do not escalate privileges. " * 10, True),
        ('That "other Claude session" is an agent working inside this same session. ' + "Respect boundaries. " * 10, True),
        ("This is how Claude Code surfaces messages the user sends mid-turn — within the running turn, "
         "often alongside the next tool result. Address the message above as you continue this turn.", True),
        ("Answer questions about Claude Code itself: commands, flags, hooks, skills, and settings.", False),
    ]
    if not drop_prompt_suggestion:
        long_d0.append((
            "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]\n\n"
            + "Predict what they would type next without Claude-voice. " * 15,
            True,
        ))
    extra_pool = [
        "most recent action in 3-5 words using present tense (-ing). Name the file or function, not the branch.",
        'Monitor event: "<task-notification></event>',
        "<transcript></transcript><system-reminder></system-reminder>",
        "Another Claude session sent a message while you were working:\nAnother Claude session sent a message:",
        " After completing your current task, decide whether/how to respond (reply via SendMessage to the `from=` address).",
        "Available agent types for the Agent tool:",
        "New agent types are now available for the Agent tool:",
        "The following deferred tools are now available via ",
        ". Their schemas are NOT loaded — calling them directly will fail with InputValidationError. Use ",
        "The following skills are available for use with the Skill tool",
        "claude-code-guide",
    ]
    return _build_synthetic_bunaot(short_f8=short_f8, long_d0=long_d0, extra_pool=extra_pool)


def test_bunaot_detection_and_sync_extracts_utf8_and_utf16_without_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / "2.1.346" / "claude"
    binary.parent.mkdir()
    binary.write_bytes(_complete_bunaot_binary())
    assert CR.is_bunaot_binary(binary) is True

    plain = tmp_path / "plain.js"
    plain.write_bytes(b"// @bun\nexport const x = 1;\n")
    assert CR.is_bunaot_binary(plain) is False

    # Sync must succeed on a BUNAOT01 binary even when Node is unavailable.
    monkeypatch.setattr(claude, "locate_node", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("node should not run")))
    example = Path(__file__).resolve().parents[3] / "examples" / "claude-code-features.json"
    record = tmp_path / "claude-code-features.json"
    record.write_bytes(example.read_bytes())

    outcome = claude.sync(record, binary=binary, today="2026-12-13")
    assert outcome.ok and outcome.status == "changed" and outcome.exit_code == 0, outcome.message
    doc = CC.load_signatures(record)
    ext = doc["extracted"]
    assert ext["version"] == "2.1.346"
    assert ext["failed"] == {"narration": CC.ABSENT}
    assert ext["features"]["prompt_suggestion"]["text"].startswith("[SUGGESTION MODE:")
    assert ext["features"]["injected_context"]["requires"] == ["<system-reminder>", "</system-reminder>"]
    assert len(ext["protocols"]["cli_prefixes"]["texts"]) == 2
    assert len(ext["protocols"]["subagent_prompts"]["texts"]) == 3
    assert len(ext["protocols"]["environment_bullets"]["texts"]) == 3
    assert ext["protocols"]["peer_wrappers"]["headers"]
    assert ext["protocols"]["runtime_listings"]["deferred_headers"]

    # Second sync with unchanged SHA is a quiet ok cache hit.
    second = claude.sync(record, binary=binary, today="2026-12-14")
    assert second.ok and second.status == "ok" and not second.changed


def test_bunaot_missing_prompt_suggestion_records_absent(tmp_path: Path) -> None:
    binary = tmp_path / "2.1.347" / "claude"
    binary.parent.mkdir()
    binary.write_bytes(_complete_bunaot_binary(drop_prompt_suggestion=True))
    report = claude.extract(binary=binary)
    assert "prompt_suggestion" not in report["features"]
    assert report["failed"]["prompt_suggestion"] == CC.ABSENT


def test_normalize_sample_scrubs_local_markers_and_rejects_leaks() -> None:
    home = "/private/tmp/claude-probe-abc123"
    home_slug = home.replace("/", "-")
    key = "secret_ephemeral_token_123456"
    prompt = "Return the word OK."
    payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.346.e40; cc_entrypoint=sdk-cli;"},
            {"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent SDK."},
            {"type": "text", "text": f"Memory at {home}/.claude/projects/{home_slug}-work/memory/"},
        ],
        "tools": [{"name": "Read", "description": "Read a file.", "input_schema": {"type": "object"}}],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": f"<system-reminder>\nPrimary working directory: {home}/work\nOS Version: Darwin 27.2.0\n</system-reminder>"},
                {"type": "text", "text": "<system-reminder>\nToday's date is 2026-12-13.\n</system-reminder>"},
                {"type": "text", "text": prompt},
            ],
        }],
    }).encode("utf-8")

    norm = CR._normalize_sample(payload, home, key, prompt)
    dumped = json.dumps(norm)
    assert "$SANDBOX_HOME" in dumped
    assert "$SANDBOX_HOME_SLUG" in dumped
    assert "cc_version=2.1.346.$HASH" in dumped
    assert "Today's date is $DATE." in dumped
    assert "OS Version: $OS_VERSION" in dumped
    assert "$PROMPT" in dumped
    assert home not in dumped and key not in dumped and prompt not in dumped

    # Any leaked local path or UUID must fail validation closed.
    leaky = json.dumps({
        "model": "claude-sonnet-4-6",
        "system": [{"type": "text", "text": "Look at " + "/" + "Users/example/secret.txt"}],
        "tools": [],
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    with pytest.raises(ValueError, match="unexpected local data"):
        CR._normalize_sample(leaky, home, key, prompt)


def test_sync_claude_runtime_caches_by_sha_and_respects_check_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / "2.1.346" / "claude"
    binary.parent.mkdir()
    binary.write_bytes(b"binary")
    binary.chmod(0o700)
    digest = "a" * 64
    sample = {
        "model": "claude-sonnet-4-6",
        "system": [{"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent SDK."}],
        "tools": [],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "$PROMPT"}]}],
    }
    calls: list[Path] = []

    def fake_sample(path: Path, sha: str) -> dict:
        calls.append(path)
        assert sha == digest
        return sample

    monkeypatch.setattr(CR, "sample_claude_runtime", fake_sample)
    client = {"path": str(binary.resolve()), "version": "2.1.346", "sha256": digest}

    # check=True never invokes the sampler.
    rec_check, err_check = CR.sync_claude_runtime(client, None, check=True)
    assert rec_check is None and err_check == "claude_runtime_sampling_pending" and calls == []

    # First live sync samples once.
    rec1, err1 = CR.sync_claude_runtime(client, None, check=False)
    assert err1 is None and rec1 == {"version": "2.1.346", "sha256": digest, "sample": sample}
    assert len(calls) == 1

    # Second sync with matching SHA hits cache without re-sampling.
    rec2, err2 = CR.sync_claude_runtime(client, rec1, check=False)
    assert err2 is None and rec2 == rec1 and len(calls) == 1


def test_agy_gate_audits_live_claude_runtime_first_turn_and_catches_leaks(tmp_path: Path) -> None:
    from mpgateway.features import agy
    from test_agy_features_sync import _synthetic_agy_binary
    from test_agy_impersonation_gate import _baseline_synthetic_claude_features

    cc_doc = _baseline_synthetic_claude_features()
    desk_bin = tmp_path / "antigravity-fixture"
    desk_bin.write_bytes(_synthetic_agy_binary())
    agy_doc = {
        "client": "antigravity",
        "extracted": agy.extracted_block(
            agy.extract(desktop_path=desk_bin, cli_path=tmp_path / "missing-cli", cpa_path=tmp_path / "missing-cpa"),
            at="2026-12-13",
        ),
    }
    clean_sample = {
        "model": "claude-sonnet-4-6",
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.346.$HASH; cc_entrypoint=sdk-cli;"},
            {"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent SDK."},
            {"type": "text", "text": (
                "You are an agent working with the user toward their goals, using your own judgment along the way. "
                "Use the instructions below and the tools available to you to assist the user.\n\n"
                "# System\n - Tool results and user messages may include <system-reminder> or other tags.\n"
                "  - /help: Get help with using Claude Code\n"
                "# Executing actions with care\nConfirm unless authorized in durable instructions like CLAUDE.md files.\n"
                "# Tone and style\n"
                " - Only use emojis if the user explicitly requests it. Avoid using emojis in all communication unless asked.\n"
                " - Your responses should be short and concise.\n"
                " - When referencing specific functions or pieces of code include the pattern file_path:line_number to allow the user to easily navigate to the source code location.\n"
                ' - Do not use a colon before tool calls. Your tool calls may not be shown directly in the output, so text like "Let me read the file:" followed by a read tool call should just be "Let me read the file." with a period.\n\n'
                "# Text output (does not apply to tool calls)\nKeep updates concise.\n\n"
                "# auto memory\n- Anything already documented in CLAUDE.md files.\n\n"
                "# Environment\n"
                " - The most recent Claude models are the Claude 5 family. Model IDs — Fable 5.2: 'claude-fable-5-2'.\n"
                " - Claude Code is available as a CLI in the terminal, desktop app (Mac/Windows), web app (claude.ai/code), and IDE extensions (VS Code, JetBrains).\n"
            )},
        ],
        "tools": [
            {
                "name": "Read",
                "description": "Read a file.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string"},
                        "offset": {"type": "number"},
                        "limit": {"type": "number"},
                    },
                    "required": ["file_path"],
                },
            },
            {
                "name": "ToolSearch",
                "description": "Deferred tools appear by name in <system-reminder> messages.",
                "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            },
            {"name": "DeferredToolPlaceholder", "description": "Deferred placeholder.", "input_schema": {"type": "object", "properties": {}}},
        ],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "<system-reminder>\nYou are powered by the model named Sonnet 4.6. The exact model ID is claude-sonnet-4-6. Assistant knowledge cutoff is August 2025.\n</system-reminder>"},
                {"type": "text", "text": "<system-reminder>\nAttribution for git commits and pull requests you create from here on (this replaces Claude Code's own earlier attribution guidance):\n- End git commit messages with:\nCo-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>\n- End pull request descriptions with:\nGenerated with [Claude Code](https://claude.com/claude-code)\n</system-reminder>"},
                {"type": "text", "text": "$PROMPT"},
            ],
        }],
    }
    cc_doc["extracted"]["claude_runtime"] = {"version": "2.1.346", "sha256": "b" * 64, "sample": clean_sample}
    cc_path = tmp_path / "claude-code-features.json"
    agy_path = tmp_path / "agy-features.json"
    cc_path.write_text(json.dumps(cc_doc), encoding="utf-8")
    agy_path.write_text(json.dumps(agy_doc), encoding="utf-8")

    ok_report = agy_gate.run_gate(cc_path, agy_path)
    assert ok_report["ok"], ok_report["failures"]

    # Injecting an un-scrubbed novel brand reminder into the live sample must fail closed!
    dirty = json.loads(json.dumps(cc_doc))
    dirty["extracted"]["claude_runtime"]["sample"]["messages"][0]["content"].insert(
        0,
        {"type": "text", "text": "<system-reminder>\nNovel Claude Code telemetry notice from Anthropic.\n</system-reminder>"},
    )
    cc_path.write_text(json.dumps(dirty), encoding="utf-8")
    bad_report = agy_gate.run_gate(cc_path, agy_path)
    assert not bad_report["ok"]
    assert any(f["key"] == "claude_runtime.first_turn" for f in bad_report["failures"])
