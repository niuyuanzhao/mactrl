"""Wave 8 C2: Bifrost ``logs`` rows, the bounded accounting sink and API-notional pricing."""

from __future__ import annotations

import ast
import datetime as dt
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from mpgateway import bifrost_logs
from mpgateway.bifrost_logs import COLUMNS, BifrostLogRecord, BifrostLogSink, bifrost_log_row, priced
from mpgateway.pricing import PricingRate, PricingTable, PricingTier, pricing_candidates
from mpgateway.usage import structured_usage

NOW = dt.datetime(2026, 12, 5, tzinfo=dt.timezone.utc)
_LEGACY_STATUS_KEYS = {"state", "queued", "in_flight", "outstanding", "retained_bytes", "max_items", "max_bytes",
                       "batch_size", "high_items", "high_bytes", "last_error", "counts", "durable"}


def _pricing_db(path: Path, rows: list[tuple[Any, ...]], *, wal: bool = False) -> None:
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE governance_model_pricing (model TEXT, input_cost_per_token REAL, "
                 "output_cost_per_token REAL, cache_read_input_token_cost REAL, cache_creation_input_token_cost REAL)")
    conn.executemany("INSERT INTO governance_model_pricing VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def test_pricing_candidates_try_served_name_before_tier_and_alias_forms() -> None:
    aliases = {"gemini-pro-agent": "gemini-3.1-pro", "gpt-reserve": "gpt-5.6-luna"}
    assert pricing_candidates("antigravity/gemini-3.8-flash-high", aliases=aliases) == [
        "antigravity/gemini-3.8-flash-high", "gemini-3.8-flash-high", "antigravity/gemini-3.8-flash", "gemini-3.8-flash"]
    assert pricing_candidates("codex/gpt-reserve(xhigh)", aliases=aliases) == [
        "codex/gpt-reserve(xhigh)", "gpt-reserve(xhigh)", "codex/gpt-reserve", "gpt-reserve", "gpt-5.6-luna"]
    # The alias key carries a tier word, so the alias must apply before the suffix strip.
    assert pricing_candidates("gemini-pro-agent", aliases=aliases)[:2] == ["gemini-pro-agent", "gemini-3.1-pro"]
    assert pricing_candidates("") == []


def test_compute_cost_uses_disjoint_buckets_cache_fallback_and_never_fabricates(tmp_path: Path) -> None:
    db = tmp_path / "config.db"
    _pricing_db(db, [("claude-x", 3e-6, 15e-6, 3e-7, 3.75e-6), ("plain-model", 1e-6, 2e-6, None, None),
                     ("plain-model", 9.0, 9.0, None, None), ("o3-mini-high", 5e-6, 5e-6, None, None)])
    table = PricingTable(db)
    assert table.compute_cost({"prompt": 1}, "claude-x") == (None, None), "no table before the first refresh"
    assert table.refresh() is True and table.status()["models"] == 3
    usage = {"prompt": 100, "cache_read": 1000, "cache_creation": 10, "completion": 50}
    cost, key = table.compute_cost(usage, "source/claude-x")
    assert key == "claude-x" and cost == pytest.approx(100 * 3e-6 + 1000 * 3e-7 + 10 * 3.75e-6 + 50 * 15e-6)
    cost, key = table.compute_cost(usage, "plain-model")
    assert key == "plain-model" and cost == pytest.approx((100 + 1000 + 10) * 1e-6 + 50 * 2e-6)
    assert table.compute_cost(usage, "o3-mini-high")[1] == "o3-mini-high", "a real tier-suffixed name is billed as itself"
    assert table.compute_cost(usage, "unknown-model") == (None, None)
    openai_usage = {"prompt_tokens": 1100, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 1000}}
    buckets = structured_usage(openai_usage)
    assert buckets == {"prompt": 100, "cache_read": 1000, "cache_creation": 0, "completion": 50, "total": 1150}
    correct, _ = table.compute_cost(buckets, "claude-x")
    double_counted, _ = table.compute_cost({**buckets, "prompt": 1100}, "claude-x")
    assert correct == pytest.approx(100 * 3e-6 + 1000 * 3e-7 + 50 * 15e-6) and double_counted > correct


def test_pricing_refresh_sees_wal_rows_honours_floor_and_keeps_last_good(tmp_path: Path) -> None:
    db = tmp_path / "config.db"
    _pricing_db(db, [("model-a", 1e-6, 1e-6, None, None)], wal=True)
    clock = [100.0]
    table = PricingTable(db, min_reload_s=60, clock=lambda: clock[0])
    assert table.refresh()
    writer = sqlite3.connect(db)
    writer.execute("INSERT INTO governance_model_pricing VALUES ('model-b', 2e-6, 2e-6, NULL, NULL)")
    writer.commit()
    assert table.refresh() is False and "model-b" not in table.rates(), "reload floor bounds reads"
    clock[0] += 61
    assert table.refresh() is True and "model-b" in table.rates(), "rows still in the WAL are visible"
    writer.close()
    db.rename(tmp_path / "moved.db")
    clock[0] += 61
    assert table.refresh() is False and set(table.rates()) == {"model-a", "model-b"}
    (tmp_path / "config.db").write_bytes(b"not a database")
    clock[0] += 61
    assert table.refresh() is False and table.status()["last_error"] is not None
    assert set(table.rates()) == {"model-a", "model-b"}


def _tiered_pricing_db(path: Path, rows: list[dict[str, Any]]) -> None:
    cols = [
        "model",
        "provider",
        "input_cost_per_token",
        "output_cost_per_token",
        "cache_read_input_token_cost",
        "cache_creation_input_token_cost",
        "input_cost_per_token_above_100k_tokens",
        "output_cost_per_token_above_100k_tokens",
        "cache_read_input_token_cost_above_100k_tokens",
        "cache_creation_input_token_cost_above_100k_tokens",
        "input_cost_per_token_above_200k_tokens",
        "output_cost_per_token_above_200k_tokens",
        "cache_read_input_token_cost_above_200k_tokens",
        "cache_creation_input_token_cost_above_200k_tokens",
        "input_cost_per_token_above_272k_tokens",
        "output_cost_per_token_above_272k_tokens",
        "cache_read_input_token_cost_above_272k_tokens",
        "cache_creation_input_token_cost_above_272k_tokens",
    ]
    ddl = ", ".join(f"{c} TEXT" if c in ("model", "provider") else f"{c} REAL" for c in cols)
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE governance_model_pricing ({ddl})")
    placeholders = ", ".join(["?"] * len(cols))
    conn.executemany(
        f"INSERT INTO governance_model_pricing VALUES ({placeholders})",
        [tuple(row.get(c) for c in cols) for row in rows],
    )
    conn.commit()
    conn.close()


def test_pricing_tiers_above_100k_and_272k_with_canonical_provider_preference(tmp_path: Path) -> None:
    db = tmp_path / "tiered.db"
    _tiered_pricing_db(db, [
        # Non-canonical provider listed first with no tiers; canonical anthropic row listed second with 5x >100k tier.
        {
            "model": "claude-haiku-5-5", "provider": "opencode-zen",
            "input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
            "cache_read_input_token_cost": 1e-7, "cache_creation_input_token_cost": 1.25e-6,
        },
        {
            "model": "claude-haiku-5-5", "provider": "anthropic",
            "input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
            "cache_read_input_token_cost": 1e-7, "cache_creation_input_token_cost": 1.25e-6,
            "input_cost_per_token_above_100k_tokens": 5e-6,
            "output_cost_per_token_above_100k_tokens": 25e-6,
            "cache_read_input_token_cost_above_100k_tokens": 5e-7,
            "cache_creation_input_token_cost_above_100k_tokens": 6.25e-6,
        },
        # Non-canonical provider listed first with no tiers; cloud azure row has 2x >272k tier.
        {
            "model": "gpt-5.6-luna", "provider": "aihubmix",
            "input_cost_per_token": 2e-6, "output_cost_per_token": 8e-6,
            "cache_read_input_token_cost": 2e-7, "cache_creation_input_token_cost": None,
        },
        {
            "model": "gpt-5.6-luna", "provider": "azure",
            "input_cost_per_token": 2e-6, "output_cost_per_token": 8e-6,
            "cache_read_input_token_cost": 2e-7, "cache_creation_input_token_cost": None,
            "input_cost_per_token_above_272k_tokens": 4e-6,
            "output_cost_per_token_above_272k_tokens": 16e-6,
            "cache_read_input_token_cost_above_272k_tokens": 4e-7,
        },
        # Multi-tier model: both >100k and >200k; highest matching threshold wins.
        {
            "model": "claude-multi", "provider": "anthropic",
            "input_cost_per_token": 3e-6, "output_cost_per_token": 15e-6,
            "cache_read_input_token_cost": 3e-7, "cache_creation_input_token_cost": 3.75e-6,
            "input_cost_per_token_above_100k_tokens": 6e-6,
            "output_cost_per_token_above_100k_tokens": 22.5e-6,
            "input_cost_per_token_above_200k_tokens": 9e-6,
            "output_cost_per_token_above_200k_tokens": 30e-6,
            "cache_read_input_token_cost_above_200k_tokens": 9e-7,
        },
    ])
    table = PricingTable(db)
    assert table.refresh() is True

    # 50k context stays on base rate; 150k context (sum of prompt + cache_read + cache_creation) steps up 5x.
    base_eff, base_key = table.effective_rate("claude-api/claude-haiku-5-5", 50_000)
    assert base_key == "claude-haiku-5-5" and isinstance(base_eff, PricingRate)
    assert (base_eff.input, base_eff.output, base_eff.cache_read, base_eff.cache_creation) == (
        1e-6, 5e-6, 1e-7, 1.25e-6)
    assert base_eff.tiers == (PricingTier(100_000, 5e-6, 25e-6, 5e-7, 6.25e-6),)

    high_eff, high_key = table.effective_rate("claude-api/claude-haiku-5-5", 150_000)
    assert high_key == "claude-haiku-5-5" and high_eff is not None
    assert (high_eff.input, high_eff.output, high_eff.cache_read, high_eff.cache_creation) == (
        5e-6, 25e-6, 5e-7, 6.25e-6)
    assert high_eff.tiers == base_eff.tiers

    # Boundary: exactly 100,000 stays on base tier (strict > threshold).
    at_boundary, _ = table.effective_rate("claude-haiku-5-5", 100_000)
    assert at_boundary is not None and at_boundary.input == 1e-6

    low_usage = {"prompt": 10_000, "cache_read": 35_000, "cache_creation": 5_000, "completion": 1_000}
    low_cost, key = table.compute_cost(low_usage, "claude-haiku-5-5")
    assert key == "claude-haiku-5-5"
    assert low_cost == pytest.approx(10_000 * 1e-6 + 35_000 * 1e-7 + 5_000 * 1.25e-6 + 1_000 * 5e-6)

    high_usage = {"prompt": 20_000, "cache_read": 120_000, "cache_creation": 10_000, "completion": 1_000}
    high_cost, key = table.compute_cost(high_usage, "claude-haiku-5-5")
    assert key == "claude-haiku-5-5"
    assert high_cost == pytest.approx(20_000 * 5e-6 + 120_000 * 5e-7 + 10_000 * 6.25e-6 + 1_000 * 25e-6)

    # 272k tier: azure (rank 1) beats aihubmix (rank 2); 200k uses base, 300k uses 2x tier with cache_creation -> eff.input.
    luna_200, _ = table.compute_cost({"prompt": 50_000, "cache_read": 150_000, "cache_creation": 0, "completion": 500},
                                     "codex/gpt-5.6-luna")
    assert luna_200 == pytest.approx(50_000 * 2e-6 + 150_000 * 2e-7 + 500 * 8e-6)
    luna_300, _ = table.compute_cost({"prompt": 50_000, "cache_read": 240_000, "cache_creation": 10_000, "completion": 500},
                                     "codex/gpt-5.6-luna")
    assert luna_300 == pytest.approx(50_000 * 4e-6 + 240_000 * 4e-7 + 10_000 * 4e-6 + 500 * 16e-6)

    # Multi-tier: 150k picks >100k (inheriting base cache rates); 250k picks >200k (inheriting base cache_creation).
    mid_eff, _ = table.effective_rate("claude-multi", 150_000)
    assert mid_eff is not None and (mid_eff.input, mid_eff.output, mid_eff.cache_read, mid_eff.cache_creation) == (
        6e-6, 22.5e-6, 3e-7, 3.75e-6)
    top_eff, _ = table.effective_rate("claude-multi", 250_000)
    assert top_eff is not None and (top_eff.input, top_eff.output, top_eff.cache_read, top_eff.cache_creation) == (
        9e-6, 30e-6, 9e-7, 3.75e-6)
    assert table.effective_rate("no-such-model", 500_000) == (None, None)


def test_pricing_same_provider_rank_prefers_tiered_row_and_keeps_first_tie(tmp_path: Path) -> None:
    db = tmp_path / "ties.db"
    _tiered_pricing_db(db, [
        # Same provider rank (both canonical), second has tiers -> second wins.
        {
            "model": "model-tiered", "provider": "openai",
            "input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6,
        },
        {
            "model": "model-tiered", "provider": "openai",
            "input_cost_per_token": 1.5e-6, "output_cost_per_token": 3e-6,
            "input_cost_per_token_above_100k_tokens": 3e-6,
        },
        # Equal rank and both untiered -> first row wins.
        {
            "model": "model-first", "provider": "openai",
            "input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6,
        },
        {
            "model": "model-first", "provider": "anthropic",
            "input_cost_per_token": 9e-6, "output_cost_per_token": 9e-6,
        },
    ])
    table = PricingTable(db)
    assert table.refresh() is True
    assert table.rates()["model-tiered"].input == 1.5e-6 and len(table.rates()["model-tiered"].tiers) == 1
    assert table.rates()["model-first"].input == 1e-6
    assert table.low_tier_threshold("claude/model-tiered") == 100_000
    assert table.low_tier_threshold("model-first") is None
    assert table.low_tier_threshold("unknown-model") is None


def _legacy_record(**extra: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": "req-1", "timestamp": "2026-12-05T00:00:00+00:00", "provider": "cpa", "model": "reasoning",
        "upstream_model": "cand-a", "_log_upstream": "claude-api/claude-x", "number_of_retries": 1,
        "attempt_trail": ["cand-b:rate", "cand-a:ok"], "status": "success", "stream": True,
        "latency_ms": 1234.5, "prompt_tokens": 100, "completion_tokens": 50, "cache_read_tokens": 1000,
        "cache_creation_tokens": 10, "error_details": "", "metadata": {"input_tokens_source": "upstream"},
        "metadata_effort": {"client_effort": "high", "upstream_effort": "max", "effort_source": "matrix",
                            "species": "claude", "degraded": "clamped"},
        "search_route": "search", "_log_request": {"messages": [{"role": "user", "content": "hi"}]},
        "_log_response": {"content": [{"type": "text", "text": "hello"}]}, "_log_path": "/v1/messages",
        "upstream_latency_ms": 900.0, "_start_mono": 1.0,
    }
    record.update(extra)
    return record


def test_log_row_matches_legacy_column_mapping() -> None:
    row = bifrost_log_row(BifrostLogRecord.from_legacy(_legacy_record(cost=0.25)), now=NOW)
    assert len(row) == len(COLUMNS) == 28
    values = dict(zip(COLUMNS, row))
    assert values["object_type"] == "chat_completion_stream" and values["model"] == "claude-api/claude-x"
    assert values["latency"] == 1234.5 and values["upstream_latency"] == 900.0 and values["cost"] == 0.25
    assert values["total_tokens"] == 100 + 1000 + 10 + 50 and values["cached_read_tokens"] == 1000
    assert json.loads(values["token_usage"])["total_tokens"] == 1160
    assert json.loads(values["cache_debug"]) == {"prompt_tokens": 100, "cache_read_input_tokens": 1000,
                                                 "cache_creation_input_tokens": 10, "completion_tokens": 50}
    assert values["attempt_trail"] == '["cand-b:rate", "cand-a:ok"]'
    assert values["raw_request"].startswith('{"messages"') and values["input_history"] == ""
    assert values["raw_response"].startswith('{"content"') and values["output_message"] == ""
    assert values["created_at"] == NOW.isoformat() and values["timestamp"] == "2026-12-05T00:00:00+00:00"
    metadata = json.loads(values["metadata"])
    assert metadata["virtual_route"] == "reasoning" and metadata["upstream_model"] == "claude-api/claude-x"
    assert metadata["client_effort"] == "high" and metadata["effort_degraded"] == "clamped"
    assert metadata["search_route"] == "search" and metadata["input_tokens_source"] == "upstream"
    assert values["is_large_payload_request"] is False and values["has_object"] is False
    responses = dict(zip(COLUMNS, bifrost_log_row(BifrostLogRecord(id="r", path="/v1/responses"), now=NOW)))
    assert responses["object_type"] == "responses" and responses["token_usage"] is None
    decision = dict(zip(COLUMNS, bifrost_log_row(BifrostLogRecord(id="d", object_type="decision",
                                                                  output_message="verdict"), now=NOW)))
    assert decision["object_type"] == "decision" and decision["output_message"] == "verdict"


def test_log_row_escapes_nul_and_caps_oversized_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bifrost_logs, "LOG_TEXT_MAX_CHARS", 8)
    record = BifrostLogRecord(id="n", output_message="ab\x00cd", raw_request="x" * 20)
    values = dict(zip(COLUMNS, bifrost_log_row(record, now=NOW)))
    assert "\x00" not in values["output_message"] and "\\u0000" in values["output_message"]
    assert values["raw_request"].startswith("x" * 8) and "truncated 12 chars" in values["raw_request"]
    metadata = json.loads(values["metadata"])
    assert metadata["log_text_nul_escaped"] == 1 and metadata["log_text_capped"] == {"raw_request": 20}
    assert values["is_large_payload_request"] is True and values["is_large_payload_response"] is False


class FakeLogsDb:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.statements: list[str] = []
        self.connects = 0
        self.fail_next = 0

    def connect(self) -> Any:
        self.connects += 1
        db = self

        class Cursor:
            def execute(self, sql: str, params: tuple[Any, ...]) -> None:
                if db.fail_next:
                    db.fail_next -= 1
                    raise ConnectionError("server closed the connection")
                db.statements.append(" ".join(sql.split()))
                assert "ON CONFLICT (id) DO UPDATE SET" in sql
                for start in range(0, len(params), len(COLUMNS)):
                    row = dict(zip(COLUMNS, params[start:start + len(COLUMNS)]))
                    db.rows[row["id"]] = row

            def close(self) -> None:
                pass

        class Conn:
            closed = False

            def cursor(self) -> Cursor:
                return Cursor()

            def commit(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True

        return Conn()


def _wait(predicate: Any) -> None:
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


def test_sink_writes_coalesces_retries_and_reports_legacy_status() -> None:
    db = FakeLogsDb()
    sink = BifrostLogSink(db.connect, flush_interval=0.05, retry_delay=0.01)
    original = _legacy_record()
    assert sink.submit(original)
    original["_log_request"]["messages"].append({"role": "user", "content": "mutated later"})
    assert sink.submit(_legacy_record(status="error", error_details="late update"))
    _wait(lambda: sink.stats()["counts"].get("written") == 2)
    assert len(db.statements) == 1, "updates to one id in a batch become one row"
    assert db.rows["req-1"]["status"] == "error" and "mutated later" not in db.rows["req-1"]["raw_request"]
    db.fail_next = 1
    assert sink.submit(BifrostLogRecord(id="req-2"))
    _wait(lambda: "req-2" in db.rows)
    stats = sink.stats()
    assert set(stats) == _LEGACY_STATUS_KEYS and stats["counts"]["retries"] == 1 and db.connects == 2
    assert stats["outstanding"] == 0 and stats["retained_bytes"] == 0 and stats["durable"] is False
    assert sink.close(1) is True and not sink.submit(BifrostLogRecord(id="late"))
    assert sink.stats()["state"] == "stopped" and sink.stats()["counts"]["closed"] == 1


def test_sink_skips_native_upstreams_omits_oversized_payloads_and_rejects_garbage() -> None:
    db = FakeLogsDb()
    sink = BifrostLogSink(db.connect, max_bytes=64 * 1024, flush_interval=0.0,
                          skip_upstream_prefixes=("native-a/", "native-a-"))
    assert not sink.submit(_legacy_record(_log_upstream="native-a/model"))
    assert not sink.submit(_legacy_record(upstream_model="native-a-model", _log_upstream=None))
    huge = _legacy_record(id="big", _log_request={"text": "x" * 200_000})
    assert sink.submit(huge)
    _wait(lambda: "big" in db.rows)
    assert json.loads(db.rows["big"]["metadata"])["log_payload_omitted"] == "queue_record_byte_limit"
    assert db.rows["big"]["raw_request"] == "" and db.rows["big"]["prompt_tokens"] == 100
    assert not sink.submit({"number_of_retries": "not-an-int"})
    counts = sink.stats()["counts"]
    assert counts["payload_omitted"] == 1 and counts["invalid_or_oversized"] == 1
    assert sink.close(1)


def test_bridge_alias_prices_direct_usage_without_renaming_or_crossing_sources(tmp_path: Path) -> None:
    db = tmp_path / "config.db"
    _pricing_db(db, [("gemini-4-neon", 3e-6, 15e-6, None, None), ("gemini-exact", 5e-6, 6e-6, None, None)])
    table = PricingTable(db, aliases={"gemini-web/gemini-neon-task": "gemini-4-neon",
                                     "gemini-web/gemini-exact": "gemini-4-neon"})
    assert table.refresh()
    served = "gemini-web/gemini-neon-task(high)"
    record = _legacy_record(upstream_model_id=served, _log_upstream=served, cache_read_tokens=0,
                            cache_creation_tokens=0, prompt_tokens=300000, completion_tokens=100)
    row = dict(zip(COLUMNS, bifrost_log_row(priced(BifrostLogRecord.from_legacy(record), table))))
    assert row["model"] == served and row["cost"] == pytest.approx(0.9015)
    assert json.loads(row["metadata"])["priced_as"] == "gemini-4-neon"
    assert table.effective_rate("gemini-web/gemini-exact")[1] == "gemini-exact"
    assert table.effective_rate("other/gemini-neon-task") == (None, None)


def test_sink_prices_rows_only_when_the_producer_left_cost_unset(tmp_path: Path) -> None:
    db_path = tmp_path / "config.db"
    _pricing_db(db_path, [("claude-x", 1e-6, 2e-6, 1e-7, None)])
    table = PricingTable(db_path)
    table.refresh()
    unset = priced(BifrostLogRecord.from_legacy(_legacy_record(upstream_model_id="src/claude-x")), table)
    assert unset.cost == pytest.approx(100e-6 + 1000e-7 + 10e-6 + 100e-6)
    assert unset.metadata["priced_as"] == "claude-x" and unset.metadata["pricing_basis"] == "api_notional"
    explicit = priced(BifrostLogRecord.from_legacy(_legacy_record(cost=None)), table)
    assert explicit.cost is None and "priced_as" not in explicit.metadata
    unknown = priced(BifrostLogRecord.from_legacy(_legacy_record(upstream_model="mystery")), table)
    assert unknown.cost is None and unknown.metadata["priced_as"] is None
    logs = FakeLogsDb()
    sink = BifrostLogSink(logs.connect, flush_interval=0.0, pricing=table)
    assert sink.submit(_legacy_record(upstream_model_id="claude-x"))
    _wait(lambda: "req-1" in logs.rows)
    assert logs.rows["req-1"]["cost"] == pytest.approx(unset.cost)
    assert sink.close(1)


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="MP_PARITY_LEGACY_ROOT not set")
def test_parity_insert_statement_matches_legacy() -> None:
    source = (Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "docker" / "uniclaudeproxy" / "route_shim.py").read_text("utf-8")
    tree = ast.parse(source)
    statement = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                     and getattr(node.targets[0], "id", None) == "_BIFROST_INSERT")
    columns = re.search(r"INSERT INTO logs \((.*?)\) VALUES", statement, re.S).group(1)
    assert tuple(c.strip() for c in columns.replace("\n", " ").split(",")) == COLUMNS
    legacy_update = " ".join(statement.split("ON CONFLICT", 1)[1].split())
    assert " ".join(bifrost_logs._UPSERT_SUFFIX.split()).removeprefix("ON CONFLICT ") == legacy_update
