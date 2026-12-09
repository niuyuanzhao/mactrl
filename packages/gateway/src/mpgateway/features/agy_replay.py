"""Replay captured request shapes through the offline Antigravity wire audit."""

from __future__ import annotations

import argparse
import collections
from collections.abc import Iterable, Sequence
import json
from pathlib import Path
import re
import sys
from typing import Any

from mpcore.process import run_argv
from mpgateway_harness import agy_compiler as AC

from .. import shaping, thought_signatures as TS
from ..config import CandidateSpec, GatewayConfigLoader
from .agy import load_definitions
from .agy_gate import DEFAULT_AGY_FEATURES, DEFAULT_CLAUDE_FEATURES, OFFLINE_CANDIDATE, _OfflinePipeline

# Stock Claude Code shell/brand signatures that must NEVER appear in compiled system/tools/envelopes!
SYSTEM_AND_TOOL_LEAKS = [
    ("system_reminder_tag", re.compile(r"</?system-reminder\b[^>]*>", re.I)),
    ("claude_code", re.compile(r"\bClaude\s+Code\b", re.I)),
    ("anthropic", re.compile(r"\bAnthropic\b", re.I)),
    ("claude_version", re.compile(r"\bClaude\s+[0-9]", re.I)),
    ("claude_model_id", re.compile(r"\bclaude-(?:fable|opus|sonnet|haiku)-", re.I)),
    ("claude_job_dir", re.compile(r"\bCLAUDE_JOB_DIR\b")),
    ("pasted_content", re.compile(r"</?pasted_content>", re.I)),
    ("cc_harness_heading", re.compile(r"(?m)^#[ \t]+Harness[ \t]*$")),
    ("cc_main_intro", re.compile(r"using your own judgment along the way", re.I)),
    ("cc_mid_turns", re.compile(r"mid-conversation system turns", re.I)),
    ("cc_context_summarized", re.compile(r"Context is summarized automatically when long", re.I)),
    ("cc_bang_shortcut", re.compile(r"`!\s*<command>`")),
    ("cc_via_raw_skill", re.compile(r"invoke it via Skill\b")),
    ("mcp_double_us", re.compile(r"\bmcp__[A-Za-z0-9_-]+")),
]

TOOL_DESC_ONLY_LEAKS = [
    ("cc_slash_loop", re.compile(r"(?:^|[\s(`\"'])/loop\b")),
    ("cc_us_only", re.compile(r"\bUS-only\b")),
    ("cc_command_name_xml", re.compile(r"<command-name>", re.I)),
]

ENVELOPE_SHELL_LEAKS = [
    ("system_reminder_tag", re.compile(r"</?system-reminder\b[^>]*>", re.I)),
    ("override_default", re.compile(r"OVERRIDE any default behavior", re.I)),
    ("claude_md_banner", re.compile(r"Contents of [^\n]*CLAUDE(?:\.local)?\.md[ \t]*\(", re.I)),
    ("context_opener", re.compile(r"As you answer the user['’]s questions,\s*you can use the following context:", re.I)),
    ("context_footer", re.compile(r"It describes the user['’]s own account and workspace", re.I)),
    ("attached_auto", re.compile(r"\bClaude\s+Code\s+attached\s+this\s+context\s+automatically\b", re.I)),
    ("codebase_intro", re.compile(r"Codebase and user instructions are shown below\.", re.I)),
    ("claude_not_you", re.compile(r"Claude Code, not you|delivered by Claude Code|Claude Code added this", re.I)),
    ("another_claude_sess", re.compile(r"\b(?:Another|other|different)\s+Claude\s+session\b", re.I)),
    ("task_notification_xml", re.compile(r"<task-notification\b[^>]*>[\s\S]*?</task-notification>", re.I)),
    ("system_notif_banner", re.compile(r"\[SYSTEM NOTIFICATION - NOT USER INPUT\]")),
]


def _safe_tool_id_prefix(identifier: str) -> str:
    for prefix in ("call_", "toolu_", "tooluse_"):
        if identifier.startswith(prefix):
            return prefix
    return "other"


def replay(
    rows: Iterable[str], *, claude_doc: dict[str, Any], agy_doc: dict[str, Any],
    candidate: CandidateSpec = OFFLINE_CANDIDATE,
) -> dict[str, Any]:
    """Return counters and sanitized diagnostics without forwarding or persisting requests."""
    if not candidate.uses_antigravity_gemini:
        raise ValueError("replay requires an Antigravity Gemini candidate")
    pipeline = _OfflinePipeline(agy_doc, claude_doc, TS.ThoughtSignatureStore(None))
    if not pipeline.runner.settings.agy_fail_closed:
        raise RuntimeError("replay requires the production fail-closed guard")
    fetched = 0
    dedup: dict[tuple[str, str, int], tuple[dict[str, Any], int]] = {}
    for line in rows:
        if not line.strip():
            continue
        fetched += 1
        rec = json.loads(line)
        if not isinstance(rec, dict):
            continue
        raw = rec.get("raw")
        try:
            body = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            continue
        tools = body.get("tools")
        sig = (str(rec.get("model", "")), json.dumps(body.get("system"), ensure_ascii=False)[:240],
               len(tools) if isinstance(tools, list) else 0)
        raw_len = len(raw) if isinstance(raw, str) else len(json.dumps(body))
        if sig not in dedup or raw_len > dedup[sig][1]:
            dedup[sig] = body, raw_len

    stats = collections.Counter()
    fc_reasons = collections.Counter()
    wire_leaks = collections.Counter()
    leak_samples = collections.defaultdict(list)
    sys_verifications = collections.Counter()
    tool_id_prefixes = collections.Counter()

    for body, _ in dedup.values():
        stats["total_shapes"] += 1
        search_kind = shaping.web_search_tool_kind(body)
        rewritten, binding, _ = pipeline.shape(candidate, body, "reasoning", search_kind=search_kind)
        oai = pipeline.project(candidate, rewritten)
        reason, _ = pipeline.audit(candidate, rewritten, oai, original=body, binding=binding)
        if reason is not None:
            stats["fail_closed_blocked"] += 1
            fc_reasons[reason] += 1
            continue

        stats["allowed_through_gate"] += 1
        aud = AC.audit_compiled_agy_request(oai, strict=True, agy_doc=agy_doc)
        if not aud.ok:
            for v in aud.violations:
                k = f"post_a2o_audit:{v['kind']}"
                wire_leaks[k] += 1
                if len(leak_samples[k]) < 2:
                    leak_samples[k].append("compiled request")

        # Check synthesized Antigravity system prompt purity (outside verbatim user MEMORY.md & <additional_instructions>)
        for mi, m in enumerate(oai.get("messages") or []):
            r = m.get("role", "")
            content = m.get("content")
            if r == "system" and mi == 0 and isinstance(content, str):
                if "<identity>\nYou are Antigravity" in content:
                    sys_verifications["xml_identity"] += 1
                if "Follow these behavioral guidelines at all times:" in content:
                    sys_verifications["real_agy_guidelines"] += 1
                if "You support batch function calling." in content:
                    sys_verifications["real_agy_batch_calling"] += 1
                if "Keep your responses concise." in content:
                    sys_verifications["real_agy_comm_style"] += 1
                masked = AC._mask_memory_user_content(
                    AC._strip_live_text_masks(
                        content, mask_inline_backticks=False, mask_opaque=True, mask_additional=True
                    )
                )
                for rname, pat in SYSTEM_AND_TOOL_LEAKS:
                    if pat.search(masked):
                        k = f"system:{rname}"
                        wire_leaks[k] += 1
                        if len(leak_samples[k]) < 2:
                            leak_samples[k].append("messages[0](system)")
            elif r == "user":
                texts = [content] if isinstance(content, str) else [
                    p["text"] for p in (content or []) if isinstance(p, dict) and isinstance(p.get("text"), str)
                ]
                for t in texts:
                    live = AC._strip_live_text_masks(t, mask_inline_backticks=True, mask_opaque=True)
                    # Strip <USER_REQUEST> body when checking envelope shells (still check paired reminders via auditor!)
                    outside_ur = AC._mask_span_preserve_newlines(live, AC._USER_REQUEST_BLOCK_RE)
                    for rname, pat in ENVELOPE_SHELL_LEAKS:
                        if pat.search(outside_ur):
                            k = f"user_envelope:{rname}"
                            wire_leaks[k] += 1
                            if len(leak_samples[k]) < 2:
                                leak_samples[k].append(f"messages[{mi}](user)")
            elif r == "tool":
                # Check outer tool_result wrapper reminders only (never flag source code lines)
                if isinstance(content, str) and AC._extract_outer_tool_result_reminder_spans(content):
                    wire_leaks["tool_outer_reminder"] += 1
                tcid = m.get("tool_call_id") or ""
                if tcid:
                    pfx = _safe_tool_id_prefix(tcid)
                    tool_id_prefixes[pfx] += 1
                    if tcid.startswith("toolu_"):
                        wire_leaks["tool_call_id_toolu_prefix"] += 1
                        if len(leak_samples["tool_call_id_toolu_prefix"]) < 2:
                            leak_samples["tool_call_id_toolu_prefix"].append(f"messages[{mi}](tool)")
            elif r == "assistant":
                for tc in m.get("tool_calls") or []:
                    tn = (tc.get("function") or {}).get("name", "")
                    if tn in AC._FORBIDDEN_NATIVE_CLAUDE_TOOLS or "mcp__" in tn:
                        wire_leaks["history_tool:untranslated"] += 1
                    tcid = tc.get("id") or ""
                    if tcid:
                        pfx = _safe_tool_id_prefix(tcid)
                        tool_id_prefixes[pfx] += 1
                        if tcid.startswith("toolu_"):
                            wire_leaks["assistant_tool_call_id_toolu_prefix"] += 1
                            if len(leak_samples["assistant_tool_call_id_toolu_prefix"]) < 2:
                                leak_samples["assistant_tool_call_id_toolu_prefix"].append(f"messages[{mi}](assistant)")

        for ti, t in enumerate(oai.get("tools") or []):
            fn = t.get("function") or {}
            tn = fn.get("name", "")
            if tn in AC._FORBIDDEN_NATIVE_CLAUDE_TOOLS or "mcp__" in tn:
                wire_leaks["decl_tool:untranslated"] += 1
            desc_val = fn.get("description", "")
            for rname, pat in TOOL_DESC_ONLY_LEAKS:
                if pat.search(desc_val):
                    k = f"tool_desc:{rname}"
                    wire_leaks[k] += 1
                    if len(leak_samples[k]) < 2:
                        leak_samples[k].append(f"tools[{ti}]")
            for field_name, val in (("tool_desc", desc_val), ("tool_schema", json.dumps(fn.get("parameters") or {}, ensure_ascii=False))):
                for rname, pat in SYSTEM_AND_TOOL_LEAKS:
                    if pat.search(val):
                        k = f"{field_name}:{rname}"
                        wire_leaks[k] += 1
                        if len(leak_samples[k]) < 2:
                            leak_samples[k].append(f"tools[{ti}]")

    return {
        "fetched_requests": fetched,
        "distinct_shapes": len(dedup),
        "candidate": candidate.id,
        "stats": dict(stats),
        "real_agy_synthesis_counts": dict(sys_verifications),
        "wire_tool_id_prefixes": dict(tool_id_prefixes),
        "fail_closed_blocked_reasons": dict(fc_reasons),
        "wire_leaks": dict(wire_leaks),
        "leak_locations": dict(leak_samples),
    }


def _candidate_from_routes(path: Path) -> CandidateSpec:
    table = GatewayConfigLoader(path, upstream_base_url=OFFLINE_CANDIDATE.base_url).table()
    for route in table.route_names():
        for name in table.route_candidate_ids(route):
            candidate = table.candidate_spec(route, name)
            if candidate is not None and candidate.uses_antigravity_gemini and candidate.wire_dialect == "openai_chat":
                return candidate
    raise ValueError("no Antigravity Chat candidate in the local route document")


def _db_rows(container: str, window_hours: int, limits: tuple[int, int, int]) -> list[str]:
    models = ("claude/claude-opus-5-5", "claude/claude-haiku-5-5", "claude/claude-sonnet-5-5")
    queries = [
        "(SELECT json_build_object('id', id, 'model', model, 'raw', raw_request)::text "
        f"FROM logs WHERE model = '{model}' AND raw_request IS NOT NULL AND length(raw_request) > 200 "
        f"AND timestamp >= NOW() - INTERVAL '{window_hours} hours' ORDER BY timestamp DESC LIMIT {limit})"
        for model, limit in zip(models, limits, strict=True)
    ]
    sql = "BEGIN READ ONLY; SET LOCAL statement_timeout = '20s'; " + " UNION ALL ".join(queries) + "; COMMIT;"
    result = run_argv(["docker", "exec", "-i", "--", container, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                       "-U", "bifrost", "-d", "bifrost", "-c", sql], timeout=30, max_output_bytes=64 * 1024 * 1024)
    if result.timed_out or result.returncode != 0:
        raise RuntimeError("read-only database query did not complete")
    if len(result.stdout) >= 64 * 1024 * 1024 or not result.stdout.endswith(b"\n") and result.stdout:
        raise RuntimeError("database output was incomplete")
    return result.stdout.decode("utf-8").splitlines()


def main(argv: Sequence[str] | None = None) -> int:
    """Load explicit JSONL or bounded read-only DB input and print the replay report."""
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--jsonl", type=Path, help="Replay captured requests locally from this file.")
    source.add_argument("--pg-container", help="Explicit Postgres container for a bounded read-only query.")
    parser.add_argument("--routes", type=Path, help="Select the first Antigravity Chat candidate from a local routes file.")
    parser.add_argument("--claude-features", type=Path, default=DEFAULT_CLAUDE_FEATURES)
    parser.add_argument("--agy-features", type=Path, default=DEFAULT_AGY_FEATURES)
    parser.add_argument("--opus-limit", type=int, default=350)
    parser.add_argument("--haiku-limit", type=int, default=120)
    parser.add_argument("--sonnet-limit", type=int, default=30)
    parser.add_argument("--window-hours", type=int, default=24)
    args = parser.parse_args(argv)
    limits = args.opus_limit, args.haiku_limit, args.sonnet_limit
    if not 1 <= args.window_hours <= 168 or any(not 0 <= count <= 1000 for count in limits):
        parser.error("window must be 1–168 hours, and each request limit 0–1000")

    from mpgateway_offload.claude_code_requests import load_signatures

    try:
        docs = {"agy_doc": load_definitions(args.agy_features), "claude_doc": load_signatures(args.claude_features)}
        candidate = _candidate_from_routes(args.routes) if args.routes else OFFLINE_CANDIDATE
        if args.jsonl is not None:
            with args.jsonl.open(encoding="utf-8") as rows:
                report = replay(rows, candidate=candidate, **docs)
        else:
            report = replay(_db_rows(args.pg_container, args.window_hours, limits), candidate=candidate, **docs)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Replay failed ({type(exc).__name__}); check the input records and source.", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["wire_leaks"] or not report["distinct_shapes"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
