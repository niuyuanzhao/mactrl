"""API-notional pricing from Bifrost's synced ``governance_model_pricing`` table.

The cost answers "what would these tokens cost on a metered API": every served
model is priced at its public per-token rate. Rates are read, never maintained
here; an unpriced model yields ``None`` rather than a fabricated zero.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from .hygiene import PeriodicJob

_LOGGER = logging.getLogger(__name__)

EFFORT_TIER_WORDS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
PRICING_TIER_WORDS: tuple[str, ...] = (*EFFORT_TIER_WORDS, "thinking", "agent")
_BASE_COLUMNS: tuple[str, ...] = (
    "model",
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)
_TIER_THRESHOLDS: tuple[tuple[int, str], ...] = (
    (100_000, "above_100k_tokens"),
    (128_000, "above_128k_tokens"),
    (200_000, "above_200k_tokens"),
    (272_000, "above_272k_tokens"),
)
_TIER_PREFIXES: tuple[str, ...] = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)
_CANONICAL_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai", "gemini", "google"})
_CLOUD_PROVIDERS: frozenset[str] = frozenset({"vertex", "bedrock", "azure"})


def _provider_rank(provider: Any) -> int:
    name = str(provider or "").strip().lower()
    if name in _CANONICAL_PROVIDERS:
        return 0
    if name in _CLOUD_PROVIDERS:
        return 1
    return 2


class PricingTier(NamedTuple):
    """Per-token rate overrides applied when total input context exceeds ``threshold``."""

    threshold: int
    input: float | None = None
    output: float | None = None
    cache_read: float | None = None
    cache_creation: float | None = None


class PricingRate(NamedTuple):
    """USD per single token; cache rates are None when the table has no dedicated column value."""

    input: float
    output: float
    cache_read: float | None
    cache_creation: float | None
    tiers: tuple[PricingTier, ...] = ()


def pricing_candidates(
    model: str, *, aliases: Mapping[str, str] | None = None, tier_words: Sequence[str] = PRICING_TIER_WORDS,
) -> list[str]:
    """Price-table keys to try for one served model id, most specific first.

    Order: the id as served, without a ``source/`` prefix, without a trailing
    ``(effort)``, alias images of those, then with one trailing tier sub-suffix
    removed (and its alias image). The untouched name is always tried first,
    so a model whose real name ends in a tier word is never billed as another.
    """
    alias_map = aliases or {}
    words = sorted(set(tier_words), key=len, reverse=True)
    tier_re = re.compile(r"-(" + "|".join(re.escape(w) for w in words) + r")$") if words else None
    out: list[str] = []

    def add(value: str | None) -> None:
        value = (value or "").strip()
        if value and value not in out:
            out.append(value)

    served = (model or "").strip()
    if not served:
        return out
    add(served)
    if "/" in served:
        add(served.split("/", 1)[1])
    for form in list(out):
        add(re.sub(r"\(.*?\)\s*$", "", form))
    for form in list(out):
        add(alias_map.get(form))
    if tier_re is not None:
        for form in list(out):
            bare = tier_re.sub("", form)
            if bare != form:
                add(bare)
                add(alias_map.get(bare))
    return out


class PricingTable:
    """Read-only, mtime-refreshed view of Bifrost's SQLite price table with last-good retention.

    ``refresh`` performs blocking SQLite I/O and belongs on a background thread
    (see ``as_job``); ``compute_cost`` only reads the in-memory snapshot. The
    database and its ``-wal`` file are both watched because synced rows land in
    the WAL first. A missing or unreadable database keeps the previous table.
    """

    def __init__(
        self, db_path: Path | str, *, aliases: Mapping[str, str] | None = None,
        tier_words: Sequence[str] = PRICING_TIER_WORDS, min_reload_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if min_reload_s < 0:
            raise ValueError("min_reload_s must be nonnegative")
        self._path = Path(db_path)
        self._aliases = MappingProxyType(dict(aliases or {}))
        self._tier_words = tuple(tier_words)
        self._min_reload = min_reload_s
        self._clock = clock
        self._lock = threading.Lock()
        self._rates: Mapping[str, PricingRate] | None = None
        self._stamp: tuple[int | None, int | None] | None = None
        self._loaded_at = 0.0
        self._last_error: str | None = None

    def _current_stamp(self) -> tuple[int | None, int | None]:
        stamp: list[int | None] = []
        for suffix in ("", "-wal"):
            try:
                stamp.append(os.stat(f"{self._path}{suffix}").st_mtime_ns)
            except OSError:
                stamp.append(None)
        return stamp[0], stamp[1]

    def _read(self, uri: str) -> dict[str, PricingRate]:
        rows: dict[str, PricingRate] = {}
        best_priority: dict[str, tuple[int, int]] = {}
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(governance_model_pricing)")}
            select_cols: list[str] = list(_BASE_COLUMNS)
            provider_idx: int | None = None
            if "provider" in cols:
                provider_idx = len(select_cols)
                select_cols.append("provider")
            tier_specs: list[tuple[int, tuple[int | None, int | None, int | None, int | None]]] = []
            for threshold, suffix in _TIER_THRESHOLDS:
                indices: list[int | None] = []
                for prefix in _TIER_PREFIXES:
                    col = f"{prefix}_{suffix}"
                    if col in cols:
                        indices.append(len(select_cols))
                        select_cols.append(col)
                    else:
                        indices.append(None)
                if any(idx is not None for idx in indices):
                    tier_specs.append((threshold, (indices[0], indices[1], indices[2], indices[3])))
            query = (
                f"SELECT {', '.join(select_cols)} "
                "FROM governance_model_pricing WHERE input_cost_per_token IS NOT NULL"
            )
            for raw in conn.execute(query):
                model, ci, co, cr, cc = raw[0], raw[1], raw[2], raw[3], raw[4]
                if not model:
                    continue
                if provider_idx is None and model in rows:
                    continue
                tiers: list[PricingTier] = []
                for threshold, (i_idx, o_idx, cr_idx, cc_idx) in tier_specs:
                    ti = float(raw[i_idx]) if i_idx is not None and raw[i_idx] is not None else None
                    to = float(raw[o_idx]) if o_idx is not None and raw[o_idx] is not None else None
                    tcr = float(raw[cr_idx]) if cr_idx is not None and raw[cr_idx] is not None else None
                    tcc = float(raw[cc_idx]) if cc_idx is not None and raw[cc_idx] is not None else None
                    if ti is not None or to is not None or tcr is not None or tcc is not None:
                        tiers.append(PricingTier(threshold, ti, to, tcr, tcc))
                rate = PricingRate(
                    float(ci or 0.0), float(co or 0.0),
                    float(cr) if cr is not None else None, float(cc) if cc is not None else None,
                    tuple(tiers),
                )
                if provider_idx is None:
                    rows[model] = rate
                else:
                    priority = (_provider_rank(raw[provider_idx]), 0 if tiers else 1)
                    if model not in rows or priority < best_priority[model]:
                        rows[model] = rate
                        best_priority[model] = priority
        finally:
            conn.close()
        return rows

    def refresh(self) -> bool:
        """Reload when the database or WAL changed and the reload floor elapsed; return True if reloaded."""
        with self._lock:
            if self._rates is not None and self._clock() - self._loaded_at < self._min_reload:
                return False
            stamp = self._current_stamp()
            if self._rates is not None and stamp == self._stamp:
                self._loaded_at = self._clock()
                return False
        if stamp[0] is None:
            return False
        base = self._path.resolve().as_uri()
        try:
            try:
                table = self._read(f"{base}?mode=ro")
            except sqlite3.Error:
                table = self._read(f"{base}?mode=ro&immutable=1")
        except Exception as exc:
            with self._lock:
                self._last_error = type(exc).__name__
            _LOGGER.warning("Pricing table load failed: %s", type(exc).__name__)
            return False
        with self._lock:
            self._rates = MappingProxyType(table)
            self._stamp = stamp
            self._loaded_at = self._clock()
            self._last_error = None
        _LOGGER.info("Loaded %d model rates from the pricing database.", len(table))
        return True

    def rates(self) -> Mapping[str, PricingRate]:
        with self._lock:
            return self._rates if self._rates is not None else MappingProxyType({})

    def candidates(self, model: str) -> list[str]:
        return pricing_candidates(model, aliases=self._aliases, tier_words=self._tier_words)

    def effective_rate(self, model: str, context_tokens: int = 0) -> tuple[PricingRate | None, str | None]:
        """Return (effective_rate, matched_key) for ``model`` at ``context_tokens``, or (None, None)."""
        table = self.rates()
        if not table:
            return None, None
        for key in self.candidates(model):
            rate = table.get(key)
            if rate is None:
                continue
            applicable = [tier for tier in rate.tiers if context_tokens > tier.threshold]
            if applicable:
                tier = max(applicable, key=lambda item: item.threshold)
                return PricingRate(
                    tier.input if tier.input is not None else rate.input,
                    tier.output if tier.output is not None else rate.output,
                    tier.cache_read if tier.cache_read is not None else rate.cache_read,
                    tier.cache_creation if tier.cache_creation is not None else rate.cache_creation,
                    rate.tiers,
                ), key
            return rate, key
        return None, None

    def low_tier_threshold(self, model: str) -> int | None:
        """Return the lowest context-token threshold at which per-token pricing steps up, or ``None``."""
        table = self.rates()
        if not table:
            return None
        for key in self.candidates(model):
            rate = table.get(key)
            if rate is None:
                continue
            base_cr = rate.cache_read if rate.cache_read is not None else rate.input
            base_cc = rate.cache_creation if rate.cache_creation is not None else rate.input
            step_ups = [
                tier.threshold for tier in rate.tiers
                if (tier.input is not None and tier.input > rate.input)
                or (tier.output is not None and tier.output > rate.output)
                or (tier.cache_read is not None and tier.cache_read > base_cr)
                or (tier.cache_creation is not None and tier.cache_creation > base_cc)
            ]
            return min(step_ups) if step_ups else None
        return None

    def compute_cost(self, usage: Mapping[str, int], model: str) -> tuple[float | None, str | None]:
        """Return (cost_usd, priced_as) for ``usage.structured_usage`` buckets, or (None, None) when unpriced.

        Cache rates fall back to the input rate when the table has no dedicated value.
        ``priced_as`` is the price-table key that actually matched.
        """
        prompt = int(usage.get("prompt", 0))
        cache_read = int(usage.get("cache_read", 0))
        cache_creation = int(usage.get("cache_creation", 0))
        completion = int(usage.get("completion", 0))
        context_tokens = prompt + cache_read + cache_creation
        eff, key = self.effective_rate(model, context_tokens)
        if eff is None:
            return None, None
        cache_read_rate = eff.cache_read if eff.cache_read is not None else eff.input
        cache_creation_rate = eff.cache_creation if eff.cache_creation is not None else eff.input
        cost = (
            prompt * eff.input
            + cache_read * cache_read_rate
            + cache_creation * cache_creation_rate
            + completion * eff.output
        )
        return cost, key

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "loaded": self._rates is not None, "models": len(self._rates or {}),
                "last_error": self._last_error,
            }

    def as_job(self, *, interval_s: float = 5.0) -> PeriodicJob:
        """Wrap ``refresh`` in a PeriodicJob (the reload floor still bounds actual reads)."""
        return PeriodicJob("pricing-refresh", self.refresh, interval_s=interval_s)
