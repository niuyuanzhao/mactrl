"""Antigravity sentinel validation, tailing and route diagnostics regressions."""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import tempfile
import time
import unittest
from pathlib import Path

from mpgateway import agy_safety_sentinel as AGS
from mpgateway.failures import UpstreamFailure
from mpgateway.health import HealthStore
from wave8_gateway_support import FakeTransport, build, client


def _cpa_line(verdicts: str, *, extra: str = "") -> str:
    tail = f" {extra}" if extra else ""
    return (
        "[2026-01-15 12:00:00] [warn] [antigravity_rpc_error.go:836] "
        f"antigravity executor: safetySignals {verdicts}{tail}\n"
    )


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class SchemaValidationTests(unittest.TestCase):
    def test_defaults_and_repo_policy_file_validate(self):
        self.assertEqual(AGS.validate({}), AGS.DEFAULT_POLICY)
        repo_policy = Path(__file__).resolve().parents[3] / "examples" / "agy-safety-policy.json"
        doc = json.loads(repo_policy.read_text(encoding="utf-8"))
        validated = AGS.validate(doc)
        self.assertEqual(validated, AGS.DEFAULT_POLICY)  # shipped example == decided defaults
        self.assertNotIn("_comment", validated)

    def test_valid_custom_values_and_boundaries(self):
        doc = {
            "_comment": "custom sentinel config",
            "version": 1,
            "enabled": False,
            "log_path": "/var/log/cpa/main.log",
            "poll_interval_s": 0.5,
            "window_seconds": 30,
            "trip_threshold": 1,
            "breaker_ttl_s": 60,
            "latch_breaker": True,
            "verdicts": ["introspectionVerdicts"],
        }
        out = AGS.validate(doc)
        self.assertEqual(out["poll_interval_s"], 0.5)
        self.assertEqual(out["window_seconds"], 30)
        self.assertEqual(out["trip_threshold"], 1)
        self.assertEqual(out["breaker_ttl_s"], 60)
        self.assertTrue(out["latch_breaker"])
        self.assertEqual(out["verdicts"], ["introspectionVerdicts"])

        upper = AGS.validate({
            "poll_interval_s": 60,
            "window_seconds": 86400,
            "trip_threshold": 100,
            "breaker_ttl_s": 604800,
            "verdicts": list(AGS.ALLOWED_VERDICTS),
        })
        self.assertEqual(upper["poll_interval_s"], 60.0)
        self.assertIsInstance(upper["poll_interval_s"], float)
        self.assertEqual(upper["window_seconds"], 86400)
        self.assertEqual(upper["trip_threshold"], 100)
        self.assertEqual(upper["breaker_ttl_s"], 604800)

    def test_invalid_documents_rejected(self):
        cases = [
            None,
            [],
            "str",
            42,
            {"unknown_key": 1},
            {"_comment": 123},
            {"version": 2},
            {"version": 0},
            {"version": True},
            {"version": "1"},
            {"enabled": 1},
            {"enabled": "true"},
            {"enabled": None},
            {"latch_breaker": 0},
            {"latch_breaker": "false"},
            {"log_path": ""},
            {"log_path": "cpa-logs/main.log"},
            {"log_path": "/cpa-logs/main.log\n"},
            {"log_path": "/cpa-logs/main.log\r"},
            {"log_path": "/cpa-logs/main.log\x00"},
            {"log_path": 123},
            {"poll_interval_s": 0.49},
            {"poll_interval_s": 60.1},
            {"poll_interval_s": True},
            {"poll_interval_s": "2.0"},
            {"poll_interval_s": math.nan},
            {"poll_interval_s": math.inf},
            {"window_seconds": 29},
            {"window_seconds": 86401},
            {"window_seconds": True},
            {"window_seconds": 60.0},
            {"trip_threshold": 0},
            {"trip_threshold": 101},
            {"trip_threshold": True},
            {"trip_threshold": 3.0},
            {"breaker_ttl_s": 59},
            {"breaker_ttl_s": 604801},
            {"breaker_ttl_s": False},
            {"breaker_ttl_s": 3600.5},
            {"verdicts": []},
            {"verdicts": "introspectionVerdicts"},
            {"verdicts": ["introspectionVerdicts", "introspectionVerdicts"]},
            {"verdicts": ["unknownVerdict"]},
            {"verdicts": [123]},
        ]
        for bad in cases:
            with self.subTest(bad=bad):
                with self.assertRaises(AGS.Invalid):
                    AGS.validate(bad)


class LineParserTests(unittest.TestCase):
    def test_parse_single_multiple_and_filtered_verdicts(self):
        self.assertEqual(
            AGS.parse_violative_line(_cpa_line("introspectionVerdicts=VIOLATIVE")),
            ["introspectionVerdicts"],
        )
        self.assertEqual(
            AGS.parse_violative_line(_cpa_line("sybillVerdicts=VIOLATIVE")),
            ["sybillVerdicts"],
        )
        self.assertEqual(
            AGS.parse_violative_line(_cpa_line("embeddingVerdicts=VIOLATIVE")),
            ["embeddingVerdicts"],
        )
        self.assertEqual(
            AGS.parse_violative_line(_cpa_line("introspectionVerdicts=VIOLATIVE sybillVerdicts=VIOLATIVE")),
            ["introspectionVerdicts", "sybillVerdicts"],
        )
        self.assertEqual(
            AGS.parse_violative_line(
                _cpa_line("introspectionVerdicts=VIOLATIVE sybillVerdicts=VIOLATIVE"),
                allowed_verdicts=("sybillVerdicts",),
            ),
            ["sybillVerdicts"],
        )

    def test_requires_safety_signals_context_and_never_leaks_raw_text(self):
        self.assertEqual(AGS.parse_violative_line("introspectionVerdicts=VIOLATIVE"), [])
        self.assertEqual(AGS.parse_violative_line(_cpa_line("introspectionVerdicts=BENIGN")), [])
        self.assertEqual(AGS.parse_violative_line(_cpa_line("otherVerdict=VIOLATIVE")), [])
        self.assertEqual(AGS.parse_violative_line(""), [])

        secret = "alice@example.com bearer-tok-998877 /var/lib/fixture/auth.json"
        matched = AGS.parse_violative_line(_cpa_line("embeddingVerdicts=VIOLATIVE", extra=secret))
        self.assertEqual(matched, ["embeddingVerdicts"])
        self.assertNotIn("alice@example.com", repr(matched))
        self.assertNotIn("bearer-tok-998877", repr(matched))


class SentinelBehaviorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="agy-sentinel-")
        self.addCleanup(self._tmp.cleanup)
        self.log_path = Path(self._tmp.name) / "main.log"
        self.clock = FakeClock()
        self.policy = copy.deepcopy(AGS.DEFAULT_POLICY)
        self.policy["log_path"] = str(self.log_path)
        self.policy["trip_threshold"] = 3  # small threshold keeps the window mechanics readable
        self.trips: list[dict] = []
        self.sentinel = AGS.AgySafetySentinel(
            lambda: self.policy,
            self.trips.append,
            clock=self.clock,
        )

    def test_eof_boot_never_replays_historical_lines(self):
        self.log_path.write_text(
            "".join(_cpa_line("introspectionVerdicts=VIOLATIVE") for _ in range(10)),
            encoding="utf-8",
        )
        st = self.sentinel.poll_once()
        self.assertTrue(st["log_readable"])
        self.assertEqual(st["window_hits"], 0)
        self.assertEqual(st["total_hits"], 0)
        self.assertEqual(st["trips"], 0)
        self.assertEqual(self.trips, [])

        # Subsequent poll with no new data stays silent.
        st2 = self.sentinel.poll_once()
        self.assertEqual(st2["total_hits"], 0)
        self.assertEqual(self.trips, [])

    def test_live_detection_all_verdicts_window_expiry_trip_and_debounce(self):
        # Explicitly enable all 3 verdicts to verify mixed-verdict windowing;
        # default observe-only introspectionVerdicts behavior has its own test below.
        self.policy["verdicts"] = list(AGS.ALLOWED_VERDICTS)
        self.log_path.write_text("startup line\n", encoding="utf-8")
        self.sentinel.poll_once()  # boot at EOF

        # 1st hit (introspectionVerdicts) with sensitive text that must never leak.
        secret = "secret-user@example.com token=xyz123"
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(_cpa_line("introspectionVerdicts=VIOLATIVE", extra=secret))
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 1)
        self.assertEqual(st["total_hits"], 1)
        self.assertEqual(st["by_verdict"]["introspectionVerdicts"], 1)
        self.assertEqual(self.trips, [])

        # Advance past window_seconds (600s) -> 1st hit expires!
        self.clock.advance(601.0)
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 0)
        self.assertEqual(st["total_hits"], 1)

        # Partial line split across two writes -> reconstructed without losing bytes.
        full_line = _cpa_line("sybillVerdicts=VIOLATIVE")
        half = len(full_line) // 2
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(full_line[:half])
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 0)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(full_line[half:])
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 1)
        self.assertEqual(st["by_verdict"]["sybillVerdicts"], 1)

        # 2nd and 3rd hits within window (embeddingVerdicts + introspectionVerdicts) -> TRIP!
        self.clock.advance(10.0)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(_cpa_line("embeddingVerdicts=VIOLATIVE"))
            f.write(_cpa_line("introspectionVerdicts=VIOLATIVE"))
        st = self.sentinel.poll_once()
        self.assertEqual(st["trips"], 1)
        self.assertEqual(st["window_hits"], 0)  # cleared after trip to debounce
        self.assertEqual(st["total_hits"], 4)
        self.assertEqual(st["last_trip_at"], self.clock.now)
        self.assertEqual(len(self.trips), 1)
        payload = self.trips[0]
        self.assertEqual(payload["reason"], "safety_signals_violative")
        self.assertEqual(payload["window_hits"], 3)
        self.assertEqual(payload["window_seconds"], 600)
        self.assertEqual(payload["trip_threshold"], 3)
        self.assertEqual(payload["breaker_ttl_s"], 3600)
        self.assertTrue(payload["latch_breaker"])  # latching is the decided default
        self.assertEqual(
            payload["verdicts_seen"],
            ["embeddingVerdicts", "introspectionVerdicts", "sybillVerdicts"],
        )
        # Ensure zero raw log leakage in status or trip payload.
        blob = json.dumps({"status": st, "trip": payload})
        self.assertNotIn("secret-user@example.com", blob)
        self.assertNotIn("token=xyz123", blob)

        # Debounce: 1 more hit right after trip must NOT re-trip.
        self.clock.advance(2.0)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(_cpa_line("sybillVerdicts=VIOLATIVE"))
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 1)
        self.assertEqual(st["trips"], 1)
        self.assertEqual(len(self.trips), 1)

    def test_rotation_and_truncation_reset_offset(self):
        self.log_path.write_text("initial content line 1\ninitial content line 2\n", encoding="utf-8")
        self.sentinel.poll_once()  # boot at EOF

        # Rotation: rename old file, create new file with a fresh inode.
        rotated = self.log_path.with_name("main.log.1")
        self.log_path.rename(rotated)
        self.log_path.write_text(_cpa_line("sybillVerdicts=VIOLATIVE"), encoding="utf-8")
        st = self.sentinel.poll_once()
        self.assertTrue(st["log_readable"])
        self.assertEqual(st["window_hits"], 1)
        self.assertEqual(st["total_hits"], 1)

        # Truncation in-place (same inode, smaller size than previous offset).
        # Pad file first so offset is definitely larger than the post-truncate line.
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write("x" * 2048 + "\n")
        self.sentinel.poll_once()
        with self.log_path.open("w", encoding="utf-8") as f:
            f.write(_cpa_line("sybillVerdicts=VIOLATIVE"))
            f.write(_cpa_line("embeddingVerdicts=VIOLATIVE"))
        st = self.sentinel.poll_once()
        self.assertEqual(st["trips"], 1)
        self.assertEqual(st["total_hits"], 3)
        self.assertEqual(len(self.trips), 1)

    def test_missing_file_at_boot_then_created_later(self):
        st = self.sentinel.poll_once()
        self.assertFalse(st["log_readable"])
        self.assertEqual(st["total_hits"], 0)

        # File appears after boot with 3 live lines -> read from offset 0 and trip.
        self.log_path.write_text(
            "".join(_cpa_line("sybillVerdicts=VIOLATIVE") for _ in range(3)),
            encoding="utf-8",
        )
        st2 = self.sentinel.poll_once()
        self.assertTrue(st2["log_readable"])
        self.assertEqual(st2["trips"], 1)
        self.assertEqual(len(self.trips), 1)

    def test_observe_only_introspection_counts_without_tripping(self):
        self.log_path.write_text("boot\n", encoding="utf-8")
        self.sentinel.poll_once()

        self.assertNotIn("introspectionVerdicts", AGS.DEFAULT_POLICY["verdicts"])
        with self.log_path.open("a", encoding="utf-8") as f:
            for _ in range(5):
                f.write(_cpa_line("introspectionVerdicts=VIOLATIVE"))
        st = self.sentinel.poll_once()
        self.assertEqual(st["total_hits"], 5)
        self.assertEqual(st["by_verdict"]["introspectionVerdicts"], 5)
        self.assertIsNotNone(st["last_hit_at"])
        self.assertEqual(st["window_hits"], 0)
        self.assertEqual(st["trips"], 0)
        self.assertEqual(self.trips, [])

        with self.log_path.open("a", encoding="utf-8") as f:
            for _ in range(3):
                f.write(_cpa_line("embeddingVerdicts=VIOLATIVE"))
        st2 = self.sentinel.poll_once()
        self.assertEqual(st2["total_hits"], 8)
        self.assertEqual(st2["trips"], 1)
        self.assertEqual(self.trips[0]["verdicts_seen"], ["embeddingVerdicts"])

    def test_disabled_advances_offset_without_tripping_on_reenable(self):
        self.log_path.write_text("boot\n", encoding="utf-8")
        self.sentinel.poll_once()

        self.policy["enabled"] = False
        with self.log_path.open("a", encoding="utf-8") as f:
            for _ in range(6):
                f.write(_cpa_line("introspectionVerdicts=VIOLATIVE"))
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 0)
        self.assertEqual(st["total_hits"], 0)
        self.assertEqual(st["trips"], 0)
        self.assertEqual(self.trips, [])

        # Re-enable: stale hits from while disabled must NOT replay or trip.
        self.policy["enabled"] = True
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 0)
        self.assertEqual(st["total_hits"], 0)
        self.assertEqual(st["trips"], 0)

        # New live line after re-enable counts normally.
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(_cpa_line("embeddingVerdicts=VIOLATIVE"))
        st = self.sentinel.poll_once()
        self.assertEqual(st["window_hits"], 1)
        self.assertEqual(st["total_hits"], 1)

    def test_background_thread_start_and_stop(self):
        self.policy["poll_interval_s"] = 0.1
        self.log_path.write_text("boot\n", encoding="utf-8")
        self.assertTrue(self.sentinel.start())
        self.assertFalse(self.sentinel.start())  # idempotent while running
        try:
            self.assertTrue(self.sentinel.status()["running"])
            # Give initial EOF boot a brief moment, then confirm clean stop.
            time.sleep(0.05)
        finally:
            self.assertTrue(self.sentinel.stop(timeout=2.0))
        self.assertFalse(self.sentinel.status()["running"])


def test_policy_hot_reload_trips_and_exposes_generic_breaker_view(tmp_path):
    logfile = tmp_path / "cpa.log"
    logfile.touch()
    policy = tmp_path / "agy-safety-policy.json"
    # Start timed (latch off) to see a countdown, then flip to the latched default below.
    values = {"log_path": str(logfile), "trip_threshold": 1, "breaker_ttl_s": 90, "latch_breaker": False}
    policy.write_text(json.dumps(values))
    app = build(tmp_path, FakeTransport(), settings_dir=tmp_path)
    sentinel = app.state.agy_safety_sentinel
    assert sentinel.poll_once()["channel"] == AGS.GUARDED_CHANNEL
    app.state.health.open_channel_breaker("other", reason="other_test", ttl_s=90, latched=True)
    with logfile.open("a") as f:
        f.write(_cpa_line("sybillVerdicts=VIOLATIVE", extra="secret=private-log-data"))
    assert sentinel.poll_once()["trips"] == 1

    async def routes():
        async with client(app) as c:
            result = await c.get("/__routes")
            assert result.status_code == 200
            return result.json()

    first = asyncio.run(routes())
    def assert_view(view):
        breakers = view["channel_breakers"]
        assert set(breakers) == {AGS.GUARDED_CHANNEL, "other"}
        timed = breakers[AGS.GUARDED_CHANNEL]
        assert timed["latched"] is False and timed["reason"] == "safety_signals_violative"
        assert 1 <= timed["remaining_seconds"] <= 90
        assert timed["window_hits"] == 1 and timed["candidate"] == ""
        assert breakers["other"]["latched"] is True and "remaining_seconds" not in breakers["other"]
        live = view["agy_safety_sentinel"]
        assert live["available"] and live["defaults"] == AGS.DEFAULT_POLICY
        assert live["runtime"]["channel"] == AGS.GUARDED_CHANNEL
        assert live["runtime"]["by_verdict"]["sybillVerdicts"] == 1
        assert "private-log-data" not in json.dumps(view)
    assert_view(first)

    with policy.open("r+") as f:
        f.write(json.dumps({**values, "latch_breaker": True}))
        f.truncate()
    assert asyncio.run(routes())["agy_safety_sentinel"]["config"]["latch_breaker"] is True
    policy.write_text("{broken")
    degraded = asyncio.run(routes())["agy_safety_sentinel"]
    assert degraded["config"]["latch_breaker"] is True
    assert degraded["file"]["status"] != "current"


def test_disabled_account_latch_cannot_be_downgraded_and_survives_restart(tmp_path):
    path = tmp_path / "health.json"
    clock = FakeClock()
    health = HealthStore(path, clock=clock)
    health.mark_failure("antigravity-fixture", UpstreamFailure(http_status=429, account_disabled=True),
                        channel=AGS.GUARDED_CHANNEL)
    previous = health.channel_breaker(AGS.GUARDED_CHANNEL)
    assert previous["reason"] == "account_disabled" and previous["latched"] is True
    clock.advance(1)
    assert health.open_channel_breaker(AGS.GUARDED_CHANNEL, reason="safety_signals_violative", ttl_s=60) == previous
    reloaded = HealthStore(path, clock=clock)
    assert reloaded.channel_breakers() == {AGS.GUARDED_CHANNEL: previous}
    assert reloaded.clear([], release_channels=[AGS.GUARDED_CHANNEL])["released_channels"] == [AGS.GUARDED_CHANNEL]
    assert HealthStore(path, clock=clock).channel_breakers() == {}


def test_runtime_starts_and_joins_configured_sentinel(tmp_path):
    logfile = tmp_path / "cpa.log"
    logfile.touch()
    policy = tmp_path / "agy-safety-policy.json"
    policy.write_text(json.dumps({"log_path": str(logfile)}))
    app = build(tmp_path, FakeTransport(), agy_safety_policy_path=policy)
    sentinel = app.state.agy_safety_sentinel

    async def check():
        async with app.router.lifespan_context(app):
            assert sentinel.status()["running"] is True
        assert sentinel.status()["running"] is False

    asyncio.run(check())
