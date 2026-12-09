"""Best-effort accounting rows in Bifrost's ``logs`` table, delivered off the request path.

The table is owned and migrated by Bifrost; this module only upserts rows.
Producers snapshot a record (copying containers, never encoding JSON) and
enqueue it; one consumer thread formats rows and writes batches with bounded
retries. Overflow, retry exhaustion and shutdown expiry lose records, and every
loss is counted in ``stats()`` without payloads or credentials.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from mpcore.batch_queue import SnapshotLimit, snapshot_payload

from .pricing import PricingTable
from .telemetry import BoundedTelemetrySink

_LOGGER = logging.getLogger(__name__)
LOG_TEXT_MAX_CHARS = 64 * 1048576
COLUMNS: tuple[str, ...] = (
    "id", "timestamp", "created_at", "object_type", "provider", "model",
    "number_of_retries", "attempt_trail", "latency", "status", "error_details",
    "input_history", "output_message", "raw_request", "raw_response",
    "token_usage", "stream", "metadata",
    "prompt_tokens", "completion_tokens", "total_tokens", "cached_read_tokens",
    "cache_debug", "cost", "is_large_payload_request", "is_large_payload_response", "has_object",
    "upstream_latency",
)
_UPSERT_SUFFIX = """
ON CONFLICT (id) DO UPDATE SET
    object_type = EXCLUDED.object_type,
    latency = EXCLUDED.latency, upstream_latency = EXCLUDED.upstream_latency,
    status = EXCLUDED.status,
    error_details = EXCLUDED.error_details,
    input_history = EXCLUDED.input_history, output_message = EXCLUDED.output_message,
    raw_request = EXCLUDED.raw_request, raw_response = EXCLUDED.raw_response,
    token_usage = EXCLUDED.token_usage, stream = EXCLUDED.stream,
    metadata = EXCLUDED.metadata,
    prompt_tokens = EXCLUDED.prompt_tokens, completion_tokens = EXCLUDED.completion_tokens,
    total_tokens = EXCLUDED.total_tokens, cached_read_tokens = EXCLUDED.cached_read_tokens,
    cache_debug = EXCLUDED.cache_debug, cost = EXCLUDED.cost,
    number_of_retries = EXCLUDED.number_of_retries,
    attempt_trail = EXCLUDED.attempt_trail, model = EXCLUDED.model
""".strip()
_ONE_COPY = (("input_history", "raw_request"), ("output_message", "raw_response"))
_TEXT_COLUMNS = ("input_history", "output_message", "raw_request", "raw_response")


class BifrostLogRecord(BaseModel):
    """One accounting row; ``request``/``response`` hold raw JSON payloads serialized on the consumer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str | None = None
    timestamp: str | None = None
    provider: str = "cpa"
    object_type: str | None = None
    path: str | None = None
    stream: bool = False
    model: str = ""
    upstream_model: str = ""
    upstream_display: str | None = None
    upstream_model_id: str | None = None
    number_of_retries: int = 0
    attempt_trail: str | list[Any] | None = None
    latency_ms: float | None = None
    latency: float | None = None
    upstream_latency_ms: float | None = None
    status: str = "success"
    error_details: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost: float | None = None
    input_history: str = ""
    output_message: str = ""
    raw_request: str = ""
    raw_response: str = ""
    request: Any = None
    response: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    metadata_effort: dict[str, Any] | None = None
    search_route: str | None = None

    @classmethod
    def from_legacy(cls, record: Mapping[str, Any]) -> BifrostLogRecord:
        """Build a record from a route-handler ``log_record`` dict; producer-only keys are ignored.

        ``_log_request``/``_log_response``/``_log_path``/``_log_upstream`` map to
        ``request``/``response``/``path``/``upstream_display``. A missing ``cost``
        key stays unset so the sink can price the row.
        """
        values = {key: record[key] for key in cls.model_fields if key in record and not key.startswith("_")}
        for legacy, name in _LEGACY_KEYS:
            if legacy in record:
                values[name] = record[legacy]
        if values.get("attempt_trail") is not None and isinstance(values["attempt_trail"], tuple):
            values["attempt_trail"] = list(values["attempt_trail"])
        return cls.model_validate(values)


_LEGACY_KEYS = (("_log_request", "request"), ("_log_response", "response"), ("_log_path", "path"),
                ("_log_upstream", "upstream_display"))


def priced(record: BifrostLogRecord, pricing: PricingTable | None) -> BifrostLogRecord:
    """Apply the API-notional cost when the producer did not set ``cost``; never fabricates a price."""
    if pricing is None or "cost" in record.model_fields_set:
        return record
    usage = {"prompt": record.prompt_tokens, "cache_read": record.cache_read_tokens,
             "cache_creation": record.cache_creation_tokens, "completion": record.completion_tokens}
    cost, priced_as = pricing.compute_cost(usage, record.upstream_model_id or record.upstream_model)
    metadata = {**record.metadata, "pricing_basis": "api_notional", "priced_as": priced_as}
    return record.model_copy(update={"cost": cost, "metadata": metadata})


def _cap_text(value: str, column: str, capped: dict[str, int]) -> str:
    if not value:
        return ""
    if len(value) <= LOG_TEXT_MAX_CHARS:
        return value
    capped[column] = len(value)
    _LOGGER.warning("Log column %s exceeded %d characters and was truncated.", column, LOG_TEXT_MAX_CHARS)
    return value[:LOG_TEXT_MAX_CHARS] + f"\n…[truncated {len(value) - LOG_TEXT_MAX_CHARS} chars]"


def bifrost_log_row(record: BifrostLogRecord, *, now: dt.datetime | None = None) -> tuple[Any, ...]:
    """Format one record into the ``logs`` column tuple; runs on the consumer thread only.

    Only one copy of each body is stored: when the raw JSON column is present
    the derived transcript column is written empty. ``total_tokens`` sums the
    disjoint uncached-input, cache-read, cache-creation and output buckets.
    NUL characters are escaped at the database boundary and counted.
    """
    now_iso = (now or dt.datetime.now(dt.timezone.utc)).isoformat()
    texts = {column: getattr(record, column) for column in _TEXT_COLUMNS}
    if record.request is not None:
        texts["raw_request"] = json.dumps(record.request, ensure_ascii=False)
    if record.response is not None:
        texts["raw_response"] = json.dumps(record.response, ensure_ascii=False)
    for derived, raw in _ONE_COPY:
        if texts[raw]:
            texts[derived] = ""
    req_id = record.id or uuid.uuid4().hex
    path = record.path
    if path == "/v1/responses":
        object_type = "responses_stream" if record.stream else "responses"
    elif path in ("/v1/messages", "/v1/chat/completions"):
        object_type = "chat_completion_stream" if record.stream else "chat_completion"
    else:
        default_type = "chat_completion_stream" if record.stream else "chat_completion"
        object_type = record.object_type or (path or "").strip("/").replace("/", ".") or default_type
    upstream_friendly = record.upstream_display or record.upstream_model_id or record.upstream_model
    display_model = upstream_friendly or record.model
    prompt, completion = int(record.prompt_tokens or 0), int(record.completion_tokens or 0)
    cache_read, cache_creation = int(record.cache_read_tokens or 0), int(record.cache_creation_tokens or 0)
    total = prompt + cache_read + cache_creation + completion
    token_usage = json.dumps({
        "prompt_tokens": prompt, "completion_tokens": completion, "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_creation, "total_tokens": total,
    }) if total > 0 else None
    cache_debug = json.dumps({
        "prompt_tokens": prompt, "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_creation, "completion_tokens": completion,
    })
    trail = record.attempt_trail or ""
    if isinstance(trail, list):
        trail = json.dumps(trail, ensure_ascii=False)
    metadata: dict[str, Any] = {"virtual_route": record.model, "upstream_model": upstream_friendly}
    metadata.update(record.metadata)
    effort = record.metadata_effort
    if isinstance(effort, dict):
        metadata.update({key: effort.get(key) for key in ("client_effort", "upstream_effort", "effort_source", "species")})
        if effort.get("degraded"):
            metadata["effort_degraded"] = effort["degraded"]
    if record.search_route:
        metadata["search_route"] = record.search_route
    capped: dict[str, int] = {}
    capped_texts = [_cap_text(texts[column] or "", column, capped) for column in _TEXT_COLUMNS]
    latency = float(record.latency_ms) if record.latency_ms is not None else record.latency
    row = [
        req_id, record.timestamp or now_iso, now_iso, object_type, record.provider, display_model,
        record.number_of_retries, trail, latency, record.status, record.error_details or "",
        *capped_texts, token_usage, record.stream, None,
        prompt, completion, total, cache_read, cache_debug, record.cost,
        bool(capped.keys() & {"input_history", "raw_request"}),
        bool(capped.keys() & {"output_message", "raw_response"}), False, record.upstream_latency_ms,
    ]
    if capped:
        metadata["log_text_capped"] = capped
    nul_count = sum(value.count("\x00") for value in row if isinstance(value, str))
    if nul_count:
        metadata["log_text_nul_escaped"] = nul_count
    row = [value.replace("\x00", "\\u0000") if isinstance(value, str) else value for value in row]
    row[17] = json.dumps(metadata, ensure_ascii=False)
    return tuple(row)


@dataclass
class _BatchWriter:
    """One connection owned by the consumer thread; reconnect after any failure."""

    _connect: Callable[[], Any]
    _pricing: PricingTable | None
    _connection: Any = None

    def _write(self, records: list[BifrostLogRecord]) -> None:
        distinct: OrderedDict[Any, BifrostLogRecord] = OrderedDict()
        for index, record in enumerate(records):
            distinct[record.id or ("missing", index)] = record
        rows = [bifrost_log_row(priced(record, self._pricing)) for record in distinct.values()]
        placeholders = "(" + ", ".join(["%s"] * len(COLUMNS)) + ")"
        sql = (f"INSERT INTO logs ({', '.join(COLUMNS)}) VALUES " + ", ".join([placeholders] * len(rows))
               + " " + _UPSERT_SUFFIX)
        params = tuple(value for row in rows for value in row)
        try:
            if self._connection is None or getattr(self._connection, "closed", False):
                self._connection = self._connect()
            cursor = self._connection.cursor()
            try:
                cursor.execute(sql, params)
                self._connection.commit()
            finally:
                cursor.close()
        except Exception:
            self._close()
            raise

    def _close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except Exception as exc:
                _LOGGER.debug("Closing the accounting connection failed: %s", type(exc).__name__)


def _compact(record: BifrostLogRecord) -> BifrostLogRecord:
    return record.model_copy(update={
        "request": None, "response": None, "input_history": "", "output_message": "",
        "raw_request": "", "raw_response": "",
        "metadata": {**record.metadata, "log_payload_omitted": "queue_record_byte_limit"},
    })


class BifrostLogSink:
    """Bounded, non-blocking producer for Bifrost accounting rows with one background writer."""

    def __init__(
        self, connect_fn: Callable[[], Any], *, max_items: int = 128, max_bytes: int = 128 * 1048576,
        batch_size: int = 16, flush_interval: float = 0.2, max_retries: int = 3, retry_delay: float = 0.25,
        skip_upstream_prefixes: Sequence[str] = (), pricing: PricingTable | None = None,
        warn_interval: float = 30.0, warning: Callable[[str, int, str], None] | None = None,
    ) -> None:
        if not callable(connect_fn):
            raise TypeError("connect_fn must be callable.")
        if warn_interval < 0:
            raise ValueError("warn_interval must be nonnegative.")
        self._max_bytes = max_bytes
        self._skip = tuple(prefix for prefix in skip_upstream_prefixes if prefix)
        self._writer = _BatchWriter(connect_fn, pricing)
        self._warn_interval = float(warn_interval)
        self._warning_cb = warning or self._default_warning
        self._warn_lock = threading.Lock()
        self._last_warn: dict[str, float] = {}
        self._queue: BoundedTelemetrySink[BifrostLogRecord] = BoundedTelemetrySink(
            max_items=max_items, max_bytes=max_bytes, batch_callback=self._write_batch, batch_size=batch_size,
            flush_interval=flush_interval, max_retries=max_retries, retry_delay=retry_delay,
            retain_delivered=False, dedupe=False,
        )
        self._close_lock = threading.Lock()

    @staticmethod
    def _default_warning(kind: str, count: int, error: str) -> None:
        detail = f" error={error}" if error else ""
        _LOGGER.warning("[LOGQUEUE] %s count=%d%s", kind, count, detail)

    def _warn(self, kind: str, count: int = 1, error: str = "") -> None:
        now = time.monotonic()
        with self._warn_lock:
            if now - self._last_warn.get(kind, float("-inf")) < self._warn_interval:
                return
            self._last_warn[kind] = now
        try:
            self._warning_cb(kind, count, error)
        except Exception:  # noqa: BLE001
            pass

    def _write_batch(self, records: list[BifrostLogRecord]) -> None:
        try:
            self._writer._write(records)
        except Exception as exc:
            self._warn("write_failed", len(records), type(exc).__name__)
            raise

    def submit(self, record: BifrostLogRecord | Mapping[str, Any]) -> bool:
        """Snapshot and enqueue without blocking; False when skipped, rejected, closed or over capacity.

        Accepts a record or a route-handler ``log_record`` dict. Records whose
        upstream starts with a configured native-logging prefix are skipped (the
        upstream already logs them). An oversized payload is retried once
        without bodies and counted as ``payload_omitted``. When ``cost`` is unset
        the consumer prices the row from the configured table.
        """
        if not isinstance(record, BifrostLogRecord):
            try:
                record = BifrostLogRecord.from_legacy(record)
            except (ValueError, TypeError) as exc:
                self._queue.note("dropped")
                self._queue.note("invalid_or_oversized")
                self._warn("record_rejected", int(self._queue.queue_view()["counts"].get("invalid_or_oversized", 1)),
                           type(exc).__name__)
                return False
        upstream = record.upstream_model or ""
        display = record.upstream_display or ""
        if self._skip and record.object_type != "decisions" and any(
            display.startswith(p) or upstream.startswith(p) for p in self._skip
        ):
            return False
        record = record if record.id else record.model_copy(update={"id": uuid.uuid4().hex})
        try:
            copied, charge = self._snapshot(record)
        except SnapshotLimit as exc:
            try:
                copied, charge = self._snapshot(_compact(record))
            except SnapshotLimit as compact_exc:
                self._queue.note("dropped")
                self._queue.note("invalid_or_oversized")
                self._warn("record_rejected", int(self._queue.queue_view()["counts"].get("invalid_or_oversized", 1)),
                           type(compact_exc).__name__)
                return False
            self._queue.note("payload_omitted")
            self._warn("payload_omitted", int(self._queue.queue_view()["counts"].get("payload_omitted", 1)),
                       type(exc).__name__)
        accepted = self._queue.enqueue(copied, size=charge)
        if not accepted:
            counts = self._queue.queue_view()["counts"]
            if counts.get("closed"):
                self._warn("closed", int(counts["closed"]))
            elif counts.get("overflow"):
                self._warn("overflow", int(counts["overflow"]))
            else:
                self._warn("dropped", int(counts.get("dropped", 1)))
        return accepted

    def _snapshot(self, record: BifrostLogRecord) -> tuple[BifrostLogRecord, int]:
        fields = {name: getattr(record, name) for name in BifrostLogRecord.model_fields}
        copied, charge = snapshot_payload(fields, self._max_bytes)
        return record.model_copy(update={
            "request": copied["request"], "response": copied["response"], "metadata": copied["metadata"],
            "metadata_effort": copied["metadata_effort"], "attempt_trail": copied["attempt_trail"],
        }), charge

    def record_decision_usage(
        self,
        req_id: str,
        input_tokens: int,
        cost_usd: float,
        *,
        upstream: str = "bifrost",
        latency_s: float = 0.0,
        gate_result: Mapping[str, Any] | None = None,
        backfill_delays: Sequence[float] = (0.5, 1.0, 2.0, 3.0, 4.0, 4.0),
        background: bool = True,
    ) -> None:
        """Record a Stage-1 ``gemini-decision-1`` call in Bifrost ``logs`` (``object_type='decisions'``)."""
        summary = dict(gate_result.get("summary") or {}) if isinstance(gate_result, Mapping) else {}
        model_id = str(summary.get("model") or "").strip() or "gemini-decision-1"
        verdict = gate_result.get("verdict") if isinstance(gate_result, Mapping) else None
        reason = gate_result.get("reason") if isinstance(gate_result, Mapping) else None
        out_msg = json.dumps({"verdict": verdict, "reason": reason, **summary}, ensure_ascii=False) if (
            verdict or summary
        ) else ""
        tokens = int(input_tokens)
        cost = float(cost_usd)
        meta = {
            "virtual_route": "offload-decision-gate",
            "upstream_model": f"{'aistudio' if upstream == 'aistudio' or not req_id else 'gemini'}/{model_id}",
            "decision_verdict": verdict,
            "decision_reason": reason,
            **summary,
        }
        if upstream == "aistudio" or not req_id:
            try:
                self.submit({
                    "id": req_id or str(uuid.uuid4()),
                    "object_type": "decisions",
                    "provider": "cpa",
                    "model": "offload-decision-gate",
                    "upstream_model": f"aistudio/{model_id}",
                    "status": "success",
                    "latency_ms": float(latency_s or 0.0) * 1000.0,
                    "prompt_tokens": tokens,
                    "completion_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "cost": cost,
                    "output_message": out_msg,
                    "stream": False,
                    "metadata": meta,
                })
            except Exception:  # noqa: BLE001
                pass
            return

        usage_json = json.dumps({"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens})
        meta_json = json.dumps(meta, ensure_ascii=False)
        connect_fn = self._writer._connect

        def _backfill() -> None:
            for delay in backfill_delays:
                if delay > 0:
                    time.sleep(delay)
                try:
                    conn = connect_fn()
                    try:
                        cur = conn.cursor()
                        try:
                            cur.execute(
                                "UPDATE logs SET object_type = 'decisions', prompt_tokens = %s, total_tokens = %s, "
                                "token_usage = %s, cost = %s, input_cost = %s, output_message = %s, metadata = %s "
                                "WHERE id = %s AND (object_type IS DISTINCT FROM 'decisions' OR metadata IS NULL)",
                                (tokens, tokens, usage_json, cost, cost, out_msg, meta_json, req_id),
                            )
                            conn.commit()
                        finally:
                            cur.close()
                    finally:
                        conn.close()
                except Exception:  # noqa: BLE001
                    pass

        if background:
            threading.Thread(target=_backfill, daemon=True).start()
        else:
            _backfill()

    def stats(self) -> dict[str, Any]:
        """Queue view with ``state, queued, in_flight, outstanding, retained_bytes, counts, last_error``."""
        return self._queue.queue_view()

    def close(self, timeout: float = 3.0) -> bool:
        """Stop accepting, deliver for at most ``timeout`` seconds, then drop and close the connection."""
        with self._close_lock:
            drained = self._queue.close(timeout)
            if drained:
                self._writer._close()
            return drained
